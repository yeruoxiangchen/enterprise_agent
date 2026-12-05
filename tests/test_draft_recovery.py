"""Exercise draft recovery at the real SQLite commit boundaries."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
import multiprocessing
import os
import sqlite3
import time
from threading import Barrier, Event
from unittest.mock import patch

import pytest

from kb import incidents, tickets
from kb.agent import Harness
from kb.context import ContextBudget
from kb.db import Database
from kb.harness.journal import Journal
from kb.harness.ports import ApplicationPort
from kb.worker import Workers
from test_application import login
from test_deep_harness import ScriptModel, call
from test_native_application import configure
from test_native_harness import answer


TOOL = 'prepare_ticket_draft'
ARGS = {'title':'VPN 访问失败', 'description':'请检查账号权限。'}


def enqueue(system, **options):
    cfg, _, client, base, *_ = system
    cfg.agent_policy = 'business_native_v1'
    login(client)
    response = client.post('/api/chat', json={'question':'请准备故障工单草稿。', 'base_ids':[base], **options})
    assert response.status_code == 202, response.text
    return response.json()


@contextmanager
def gateway(system, run, path=None):
    cfg, db, _, base, _, _, member = system
    port = ApplicationPort(db, cfg, member, [base], run['run_id'])
    journal = Journal(path or cfg.root/'effects.sqlite3', run['conversation_id'])
    port.bind_journal(journal)
    try:
        yield journal, port
    finally:
        journal.close()


def invoke(journal, port, name=TOOL, arguments=None):
    spec = next(tool for tool in port.tools() if tool.name == name)
    return journal.invoke(spec, ARGS if arguments is None else arguments, port.run_id, port, lambda *_:None)


def register_pending(journal, port):
    with patch.object(port, 'save_prepared_draft', side_effect=sqlite3.OperationalError('interrupted write')):
        with pytest.raises(sqlite3.OperationalError):
            invoke(journal, port)
    effect, = journal.pending_drafts(port.run_id, port)
    return effect


def stop_worker_at_write(cfg, run_id, incident_id, committed):
    # Independent process and connections. os._exit deliberately bypasses cleanup/exception handlers.
    save = ApplicationPort.save_prepared_draft

    def stop(port, intent, effect_id):
        if committed:
            save(port, intent, effect_id)
        os._exit(73)

    model = ScriptModel(replies=[
        call('task', {'subagent_type':'evidence','description':'读取故障材料。'}, 'evidence'),
        call('read_incident', {'incident_id':incident_id}, 'read'), answer('材料已读取。'),
        call('task', {'subagent_type':'service','description':'准备草稿。','allowed_write_tools':[TOOL]}, 'service'),
        call(TOOL, ARGS, 'write')])
    with patch('kb.harness.native_application.ChatOpenAI', return_value=model), \
         patch.object(ContextBudget, 'count', return_value=(100, 'test')), \
         patch.object(ApplicationPort, 'save_prepared_draft', stop):
        Harness(Database(cfg.db_path), cfg).execute(run_id)


@pytest.mark.parametrize('committed', [False, True], ids=['before-business-commit', 'after-business-commit'])
def test_worker_death_and_automatic_recovery_before_next_model_call(system, monkeypatch, committed):
    cfg, db, client, _, _, _, member = system
    incident = incidents.analyze(db, cfg, member, 'vpn.log', b'Windows 11\nVPN HTTP 403')
    model = ScriptModel(replies=[])
    configure(cfg, monkeypatch, model)
    run = enqueue(system, incident_ids=[incident['id']])
    run_id = run['run_id']
    child = multiprocessing.get_context('spawn').Process(
        target=stop_worker_at_write, args=(cfg, run_id, incident['id'], committed))
    child.start()
    try:
        child.join(60)
        assert child.exitcode == 73
    finally:
        if child.is_alive():
            child.terminate()
            child.join(5)
    assert db.one('SELECT status FROM runs WHERE id=?', (run_id,))['status'] == 'running'
    path, = (cfg.root/'harness/native_application'/run['conversation_id']).glob('*/effects.sqlite3')
    with gateway(system, run, path) as (journal, port):
        effect_id, = journal.pending_drafts(run_id, port)
        intent = journal.draft_intent(effect_id)
    assert intent['attachments'] == intent['proofs'] == {incident['id']: incident['digest']}
    assert 'HTTP 403' in intent['description']
    original = db.one('SELECT id FROM service_tickets WHERE source_run=?', (run_id,))
    assert bool(original) == committed

    def reply_from_receipt(messages):
        # The resumed model only answers; it never delegates or asks to reconcile.
        with gateway(system, run, path) as (journal, port):
            row, = [r for r in journal.records() if r['name'] == TOOL]
            assert row['id'] == effect_id and row['status'] == 'committed'
            assert row['result']['id'] in str(messages)
            return answer('草稿已保存，请确认工单 ' + row['result']['id'])

    model.replies.extend([reply_from_receipt] * 3)
    finished = Event()
    execute = Harness.execute

    def notify_finished(harness, ident):
        try:
            return execute(harness, ident)
        finally:
            finished.set()

    monkeypatch.setattr(Harness, 'execute', notify_finished)
    workers = Workers(db, cfg)
    workers.start()
    try:
        assert finished.wait(40)
    finally:
        workers.stop()
    result = client.get('/api/runs/'+run_id).json()
    assert result['status'] == 'answered', result
    ticket, = client.get('/api/tickets').json()
    assert ticket['status'] == 'draft' and ticket['version'] == 1 and ticket['id'] in result['answer']
    assert ticket['title'] == intent['title'] and ticket['description'] == intent['description']
    assert original is None or ticket['id'] == original['id']
    repairs = [event['payload'] for event in result['events'] if event['kind'] == 'operation_reconciled']
    assert [(r['evidence_id'],r['value']['id']) for r in repairs] == [(effect_id,ticket['id'])]
    state = json.loads(db.one('SELECT state FROM runs WHERE id=?', (run_id,))['state'])['business']
    assert [r['ticket_id'] for r in state['receipts'] if r['action'] == 'draft'] == [ticket['id']]
    assert not state['remaining_work'] and db.all('SELECT * FROM ticket_events') == []


@pytest.mark.parametrize('pending', [False, True], ids=['first-call','retry'])
def test_concurrent_tool_calls_share_operation_and_draft(system, pending):
    run = enqueue(system)
    original = None
    if pending:
        with gateway(system, run) as (journal, port):
            original = register_pending(journal, port)
    barrier = Barrier(2)

    def retry():
        with gateway(system, run) as (journal, port):
            barrier.wait(timeout=10)
            return invoke(journal, port)

    with ThreadPoolExecutor(2) as executor:
        futures = [executor.submit(retry) for _ in range(2)]
        receipts = [future.result() for future in futures]
    assert {r['status'] for r in receipts} == {'committed'}
    assert len({r['value']['id'] for r in receipts}) == len({r['evidence_id'] for r in receipts}) == 1
    assert original is None or original == receipts[0]['evidence_id']
    with gateway(system, run) as (journal, port):
        assert invoke(journal, port)['reused']
        assert len(journal.records()) == len(port.db.all('SELECT * FROM service_tickets')) == 1


def test_changed_retry_reports_conflict_and_only_original_arguments_can_recover(system):
    run = enqueue(system)
    with gateway(system, run) as (journal, port):
        original = register_pending(journal, port)
        result = invoke(journal, port, arguments={**ARGS, 'description':'另一项请求'})
        assert result['status'] == 'refused' and result['value']['original_operation_id'] == original
        assert journal.pending_drafts(port.run_id, port) == [original]
        assert port.db.all('SELECT * FROM service_tickets') == []
        assert invoke(journal, port)['status'] == 'committed'
        assert invoke(journal, port, arguments={**ARGS, 'title':'更改标题'})['status'] == 'refused'
        row, = port.db.all('SELECT * FROM service_tickets')
        assert row['description'] == ARGS['description'] and row['version'] == 1
        effect, = journal.records()
        assert effect['id'] == original and effect['status'] == 'committed'


@pytest.mark.parametrize('condition', ['conflicting-row','cancelled','ended','read-only','changed-attachment'])
def test_recovery_rechecks_business_state_before_inserting(system, condition):
    cfg, db, _, _, _, _, member = system
    incident = incidents.analyze(db, cfg, member, 'vpn.log', b'HTTP 403')
    run = enqueue(system, incident_ids=[incident['id']])
    with gateway(system, run) as (journal, port):
        invoke(journal, port, 'read_incident', {'incident_id':incident['id']})
        effect_id = register_pending(journal, port)
        if condition == 'conflicting-row':
            original = tickets.draft_ticket(db, member, port.run_id, '已有标题', '已有描述')
        elif condition == 'cancelled':
            db.execute('UPDATE runs SET cancel_requested=1 WHERE id=?', (port.run_id,))
        elif condition == 'ended':
            db.execute("UPDATE runs SET status='answered' WHERE id=?", (port.run_id,))
        elif condition == 'read-only':
            db.event(port.run_id, 'incident_request', {})
        else:
            db.execute("UPDATE run_incidents SET digest='changed' WHERE run_id=?", (port.run_id,))
        settled = journal.settle_draft(effect_id, port, lambda *_:None)
        assert settled['status'] == 'refused' and settled['evidence_id'] == effect_id
        retried = invoke(journal, port)
        assert retried['reused'] and (retried['status'], retried['evidence_id']) == ('refused', effect_id)
        rows = db.all('SELECT * FROM service_tickets')
        assert rows == ([original] if condition == 'conflicting-row' else [])


def test_unreadable_business_table_stays_unknown_then_can_retry(system):
    run = enqueue(system)
    with gateway(system, run) as (journal, port):
        effect_id = register_pending(journal, port)
        port.db.execute('ALTER TABLE service_tickets RENAME TO unavailable_tickets')
        with pytest.raises(sqlite3.OperationalError):
            invoke(journal, port)
        assert journal.pending_drafts(port.run_id, port) == [effect_id]
        assert port.db.all('SELECT * FROM unavailable_tickets') == []
        port.db.execute('ALTER TABLE unavailable_tickets RENAME TO service_tickets')
        repaired = invoke(journal, port)
        assert (repaired['evidence_id'], repaired['status']) == (effect_id, 'committed')


def test_new_run_skips_pending_draft_until_original_run_resumes(system, monkeypatch):
    cfg, db, client, base, _, admin, _ = system
    model = ScriptModel(replies=[
        call('task', {'subagent_type':'service','description':'准备草稿。','allowed_write_tools':[TOOL]}, 'service'),
        call(TOOL, ARGS, 'write'), answer('暂未取得回执。'), answer('暂未取得回执。')])
    configure(cfg, monkeypatch, model)
    first = enqueue(system)
    with patch.object(ApplicationPort, 'save_prepared_draft', side_effect=sqlite3.OperationalError('temporarily unavailable')):
        Harness(db, cfg).execute(first['run_id'])
    result = client.get('/api/runs/'+first['run_id']).json()
    assert result['status'] == 'error' and result['can_resume'], result
    path, = (cfg.root/'harness/native_application'/first['conversation_id']).glob('*/effects.sqlite3')
    with gateway(system, first, path) as (journal, port):
        pending, = journal.pending_drafts(port.run_id, port)
        # Older workers could cache a partial answer before recording the terminal run state.
        with journal.db:
            journal.db.execute('UPDATE native_requests SET answer=? WHERE id=?', ('尚未取得工单号。', port.run_id))
    with pytest.raises(PermissionError):
        ApplicationPort(db, cfg, admin, [base], first['run_id'])
    second = enqueue(system, question='查看我的工单。', conversation_id=first['conversation_id'])
    with gateway(system, second, path) as (journal, port):
        assert journal.pending_drafts(port.run_id, port) == []
        with pytest.raises(PermissionError):
            journal.settle_draft(pending, port, lambda *_:None)
        with pytest.raises(PermissionError):
            journal.reconcile(pending, port, lambda *_:None)
    model.replies[:] = [call('list_my_tickets', {}, 'list'), answer('目前没有工单。')]
    Harness(db, cfg).execute(second['run_id'])
    second_result = client.get('/api/runs/'+second['run_id']).json()
    assert second_result['status'] == 'answered', second_result
    assert db.all('SELECT * FROM service_tickets') == []
    with gateway(system, first, path) as (journal, port):
        assert journal.pending_drafts(port.run_id, port) == [pending]
    model.replies[:] = [answer('草稿已保存，请在工单页面确认。')] * 3
    assert client.post('/api/runs/'+first['run_id']+'/resume').status_code == 200
    Harness(db, cfg).execute(first['run_id'])
    resumed = client.get('/api/runs/'+first['run_id']).json()
    assert resumed['status'] == 'answered' and '草稿已保存' in resumed['answer']
    ticket, = db.all('SELECT * FROM service_tickets')
    assert ticket['source_run'] == first['run_id']


@pytest.mark.parametrize('trace_complete', [True, False], ids=['original-evidence','only-later-evidence'])
def test_legacy_pending_entry_uses_only_preceding_attachment_reads(system, trace_complete):
    cfg, db, _, _, _, _, member = system
    incident = incidents.analyze(db, cfg, member, 'vpn.log', b'VPN HTTP 403')
    run = enqueue(system, incident_ids=[incident['id']])
    with gateway(system, run) as (journal, port):
        if trace_complete:
            invoke(journal, port, 'read_incident', {'incident_id':incident['id']})
        with journal.db:
            journal.db.execute('INSERT INTO effects VALUES(?,?,?,?,?,?,?,?,?,?)', (
                'legacy',journal.namespace,port.run_id,TOOL,json.dumps(ARGS),1,'unknown','{"pending":true}',
                port.version(),time.time()))
        if not trace_complete:
            invoke(journal, port, 'read_incident', {'incident_id':incident['id']})
        result = invoke(journal, port)
        assert result['evidence_id'] == 'legacy'
        if trace_complete:
            assert result['status'] == 'committed' and incident['digest'] in result['value']['description']
            assert journal.draft_intent('legacy')['proofs'] == {incident['id']:incident['digest']}
        else:
            assert result['status'] == 'refused' and db.all('SELECT * FROM service_tickets') == []


def test_read_only_delegation_cannot_register_a_write_for_recovery(system, monkeypatch):
    cfg, db, client, *_ = system
    configure(cfg, monkeypatch, ScriptModel(replies=[
        call('task', {'subagent_type':'service','description':'只检查状态。','allowed_write_tools':[]}, 'check'),
        call(TOOL, ARGS, 'wrong-write'), answer('已查询。'), answer('请检查账号权限。')]))
    run = enqueue(system, question='VPN 403，怎么处理？')
    Harness(db, cfg).execute(run['run_id'])
    result = client.get('/api/runs/'+run['run_id']).json()
    assert any(event['kind'] == 'delegation_scope_refused' for event in result['events'])
    path, = (cfg.root/'harness/native_application'/run['conversation_id']).glob('*/effects.sqlite3')
    with gateway(system, run, path) as (journal, port):
        assert not any(effect['name'] == TOOL for effect in journal.records())
        assert journal.pending_drafts(port.run_id, port) == []
    assert client.get('/api/tickets').json() == []


def test_identical_arguments_on_two_runs_are_two_separate_operations(system):
    _, db, *_ = system
    first = enqueue(system)
    with gateway(system, first) as (journal, port):
        original = register_pending(journal, port)
    db.execute("UPDATE runs SET status='error' WHERE id=?", (first['run_id'],))
    second = enqueue(system, conversation_id=first['conversation_id'])
    with gateway(system, second) as (journal, port):
        next_receipt = invoke(journal, port)
        assert next_receipt['status'] == 'committed' and next_receipt['evidence_id'] != original
        assert next_receipt['value']['source_run'] == second['run_id']
    with gateway(system, first) as (journal, port):
        assert journal.pending_drafts(port.run_id, port) == [original]
    assert db.one('SELECT count(*) AS n FROM service_tickets')['n'] == 1
