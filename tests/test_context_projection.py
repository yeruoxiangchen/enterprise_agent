"""Exercise projected model inputs through the real Web worker and native graph."""
import hashlib
import json
from pathlib import Path

from langchain_core.messages import ToolMessage

from kb.harness.context_projection import project_context
from kb.harness.journal import Journal, canonical
from test_application import login, upload
from test_deep_harness import ScriptModel, call
from test_native_application import ask, configure
from test_native_harness import answer


def test_task_summary_cannot_replace_an_actual_business_receipt():
    result = {'evidence_id': 'effect-one', 'status': 'observed', 'value': {'priority': 'high'}}
    snapshot = {'recent_observations': [result]}
    context = {'actual_business_receipts': snapshot, 'quoted_customer_messages': []}
    reports = [ToolMessage(name='task', content=canonical(result), tool_call_id='child-report')]
    _, view, stats = project_context(reports, context, mode='compact', role='supervisor',
        request_id='today', observations={'effect-one': ('today', 'get_my_ticket')}, contract=None)
    assert view['actual_business_receipts'] == snapshot
    assert stats['receipt_duplicates_removed'] == 0


def test_service_handoff_keeps_original_constraints_and_only_verified_incident_fields(system, monkeypatch):
    from kb.incidents import analyze

    cfg, db, client, base, _, _, member = system
    marker = 'unrelated_verbose_trace_line'
    log = 'Windows 11\nVPN HTTP 401\nAuthentication failed\n' + (marker + '\n') * 40
    incident = analyze(db, cfg, member, 'vpn.log', log.encode())
    first_question = '请先读 VPN 日志，报告报错码。'
    correction = '只告诉我报错码，不要建单，也不要提交。'
    supervisor_proposal = 'Create a ticket using the old log.'

    def evidence_reply(messages):
        assert marker in str(messages[-1].content)
        return answer('错误码为 HTTP 401。')

    def service_reply(messages):
        assert correction in messages[-1].content
        assert supervisor_proposal in messages[-1].content
        assert messages[-1].content.index(correction) < messages[-1].content.index(supervisor_proposal)
        assert sum(m.content.count(correction) for m in messages if isinstance(m.content, str)) == 1
        assert first_question in str(messages)
        assert marker not in str(messages) and 'HTTP 401' in str(messages)
        assert 'prepare_ticket_draft' not in model.bindings[-1]
        return answer('错误码为 HTTP 401。')

    model = ScriptModel(replies=[
        call('task', {'subagent_type': 'evidence', 'description': 'Read the log.', 'allowed_write_tools': []}, 'evidence'),
        call('read_incident', {'incident_id': incident['id']}, 'log'),
        evidence_reply, answer('错误码为 HTTP 401。'),
        call('task', {'subagent_type': 'service', 'description': supervisor_proposal, 'allowed_write_tools': []}, 'service'),
        service_reply, answer('错误码为 HTTP 401。'),
    ])
    configure(cfg, monkeypatch, model)
    cfg.harness_context_mode = 'role_scoped'
    login(client)
    first = ask(client, db, cfg, base, first_question, incident_ids=[incident['id']])
    followup = ask(client, db, cfg, base, correction, conversation_id=first['conversation_id'])
    assert 'HTTP 401' in followup['answer'] and not db.all('SELECT id FROM service_tickets')
    projections = [event['payload'] for event in followup['events'] if event['kind'] == 'context_projection']
    assert any(event['role'] == 'service' and event['current_user_in_handoff'] for event in projections)
    state = json.loads(db.one('SELECT state FROM runs WHERE id=?', (followup['id'],))['state'])
    journal = Journal(Path(state['business']['workspace']) / 'effects.sqlite3', first['conversation_id'])
    try:
        assert marker in str(journal.incident_reads(first['id'])[incident['id']]['lines'])
    finally:
        journal.close()


def test_document_history_reopens_exact_citation_with_current_authorization(system, monkeypatch):
    cfg, db, client, base, *_ = system
    source = 'VPN材料规定需要先核对账号的有效期。OFFICE-VPN-DETAIL'
    doc = upload(system, source, 'VPN.md')
    chunk_id = db.one('SELECT id FROM chunks WHERE document_id=?', (doc['id'],))['id']
    label = 'S' + str(int(hashlib.sha256(str(chunk_id).encode()).hexdigest()[:8], 16))

    def replay(messages):
        assert label in str(messages) and source not in str(messages)
        assert 'read_saved_document' in model.bindings[-1]
        return call('read_saved_document', {'source_label': label}, 'replay')

    def cite(messages):
        assert source in str(messages[-1].content)
        assert 'value_in_tool_result' in str(messages[0].content)
        return answer(f'应先核对账号有效期 [{label}]。')

    def handle_stale(messages):
        assert '引用的资料有更新' in str(messages[-1].content)
        assert source not in str(messages)
        return answer('资料版本已经变化，需要重新检索。')

    def revoke_after_admission(messages):
        db.execute("UPDATE bases SET visibility='admin' WHERE id=?", (base,))
        return call('read_saved_document', {'source_label': label}, 'revoked')

    def handle_revoked(messages):
        assert 'PermissionError' in str(messages[-1].content)
        assert source not in str(messages)
        return answer('这份资料现在无法访问。')

    model = ScriptModel(replies=[
        call('task', {'subagent_type': 'evidence', 'description': 'Find the guidance.', 'allowed_write_tools': []}, 'evidence'),
        call('search_documents', {'query': 'VPN材料 账号 有效期'}, 'search'),
        answer(f'核对有效期 [{label}]。'), answer(f'核对有效期 [{label}]。'),
        replay, cite, call('read_saved_document', {'source_label': label}, 'stale'), handle_stale,
        revoke_after_admission, handle_revoked,
    ])
    configure(cfg, monkeypatch, model)
    cfg.harness_context_mode = 'compact'
    login(client)
    first = ask(client, db, cfg, base, 'VPN 该如何排查？', knowledge_grounded=True)
    followup = ask(client, db, cfg, base, '请再核对刚才引用的原文。', conversation_id=first['conversation_id'])
    assert followup['status'] == 'answered' and followup['citations'][0]['document_id'] == doc['id']
    db.execute('UPDATE chunks SET text=? WHERE id=?', ('更新后的材料。', chunk_id))
    stale = ask(client, db, cfg, base, '那份原文现在还可以用吗？', conversation_id=first['conversation_id'])
    outcome = next(event['payload'] for event in stale['events'] if event['kind'] == 'tool_effect')
    assert outcome['status'] == 'refused' and not stale['citations']
    revoked = ask(client, db, cfg, base, '再确认一遍我还能不能访问。', conversation_id=first['conversation_id'])
    outcome = next(event['payload'] for event in revoked['events'] if event['kind'] == 'tool_effect')
    assert outcome['status'] == 'refused' and not revoked['citations']
