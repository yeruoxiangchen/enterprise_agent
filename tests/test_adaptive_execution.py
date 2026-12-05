"""Regression checks through the authenticated web path and actual tool journal."""

import json

import pytest
from langchain_core.messages import HumanMessage, ToolMessage

from kb.harness.adaptive_execution import search_stalled, select_route
from test_application import login, upload
from test_deep_harness import ScriptModel, call
from test_native_application import ask, configure
from test_native_harness import answer

PROCESSING = '0123456789abcdef0123456789abcdef'


def ticket_fixture(db, user, ident=PROCESSING):
    db.execute('INSERT INTO conversations VALUES(?,?,?,0)', (ident, user['id'], 'fixture'))
    db.execute(
        "INSERT INTO runs(id,conversation_id,user_id,question,base_ids,mode,status,created_at,updated_at) VALUES(?,?,?,'fixture','[]','agent','answered',0,0)",
        (ident, ident, user['id']),
    )
    db.execute(
        "INSERT INTO service_tickets VALUES(?,?,?,'工单','描述','processing','内部备注',2,0,0)",
        (ident, user['id'], ident),
    )


@pytest.mark.parametrize(
    ('text', 'expected'),
    [
        (f'请问工单 {PROCESSING} 处理到哪一步了？', 'ticket_status'),
        (f'查一下工单 {PROCESSING} 当前状态。', 'ticket_status'),
        (f'查一下工单 {PROCESSING} 当前状态，顺便建工单。', 'native'),
        (f'不要查询工单 {PROCESSING} 的状态。', 'native'),
        (f'工单 {PROCESSING} 的处理备注呢？', 'native'),
        ('请帮我处理一下这些逾期工单。', 'clarify_action'),
        ('请创建 VPN 故障草稿。', 'native'),
    ],
)
def test_admission_has_an_explicit_scope(text, expected):
    assert select_route(text, True, False)[0] == expected
    assert select_route(text, False, False)[0] == 'native'
    assert select_route(text, True, True)[0] == 'evidence'


def test_ordered_request_reads_the_ticket_and_keeps_the_full_objective(system, monkeypatch):
    cfg, db, client, base, _, _, member = system
    ticket_fixture(db, member)
    upload(system, '住宿报销上限为每晚600元。', '差旅.md')
    query = f'先查工单 {PROCESSING} 的状态，再根据差旅制度告诉我住宿报销上限。'

    def continue_with_knowledge(messages):
        assert any(isinstance(m, HumanMessage) and query in str(m.content) for m in messages)
        assert any(
            isinstance(m, ToolMessage) and m.name == 'get_my_ticket' and 'processing' in m.content
            for m in messages
        )
        return call('search_documents', {'query': '住宿报销'}, 'search')

    configure(
        cfg,
        monkeypatch,
        ScriptModel(replies=[continue_with_knowledge, answer('根据差旅制度，住宿上限600元。')]),
    )
    cfg.adaptive_execution = True
    login(client)
    run = ask(client, db, cfg, base, query, knowledge_grounded=True)
    assert run['status'] == 'answered' and run['citations'], run
    assert run['answer'].startswith(f'工单 {PROCESSING} 当前状态为处理中。\n\n根据差旅制度')
    tools = [e['payload']['name'] for e in run['events'] if e['kind'] == 'tool_effect']
    assert tools == ['get_my_ticket', 'search_documents']
    assert select_route(query, False, True)[0] == 'evidence'
    assert select_route(query, True, True, True)[0] == 'evidence'
    assert select_route(f'先查工单 {PROCESSING} 的状态，再说吧，算了不用查。', True, False)[0] == 'native'


def test_denied_first_step_keeps_the_authorized_cited_answer(system, monkeypatch):
    cfg, db, client, base, _, admin, _ = system
    ticket_fixture(db, admin)
    upload(system, '住宿报销上限为每晚600元。', '差旅.md')
    configure(
        cfg,
        monkeypatch,
        ScriptModel(
            replies=[
                call('search_documents', {'query': '住宿报销'}, 'search'),
                answer('住宿报销上限为600元。'),
            ]
        ),
    )
    cfg.adaptive_execution = True
    login(client)
    run = ask(
        client,
        db,
        cfg,
        base,
        f'先查工单 {PROCESSING} 的状态，再告诉我住宿费报销上限。',
        knowledge_grounded=True,
    )
    assert run['status'] == 'partial_success' and run['citations'], run
    assert '访问权限' in run['answer'] and '600元' in run['answer'] and '内部备注' not in str(run)


def test_direct_status_has_actual_acl_receipt_and_persistent_conversation(system, monkeypatch):
    cfg, db, client, base, _, _, member = system
    model = ScriptModel(replies=[answer('请说明需要对这张工单做什么操作？')])
    configure(cfg, monkeypatch, model)
    cfg.adaptive_execution = True
    ticket_fixture(db, member)
    login(client)
    first = ask(client, db, cfg, base, f'查询工单 {PROCESSING} 的状态。')
    assert first['status'] == 'answered' and '处理中' in first['answer'], first
    stats = json.loads(db.one('SELECT state FROM runs WHERE id=?', (first['id'],))['state'])['business']
    assert (stats['calls'], stats['tools']) == (0, 1)
    assert any(r['action'] == 'read' and r['ticket']['id'] == PROCESSING for r in stats['receipts'])
    second = ask(client, db, cfg, base, '帮我处理一下。', conversation_id=first['conversation_id'])
    assert [e['payload']['route'] for e in second['events'] if e['kind'] == 'adaptive_execution_route'] == [
        'native'
    ]
    assert any(e['kind'] == 'model_response' for e in second['events'])


def test_other_account_receipt_is_neutral(system, monkeypatch):
    cfg, db, client, base, _, admin, _ = system
    configure(cfg, monkeypatch, ScriptModel(replies=[]))
    cfg.adaptive_execution = True
    ticket_fixture(db, admin)
    login(client)
    run = ask(client, db, cfg, base, f'查询工单 {PROCESSING} 的状态。')
    assert run['status'] == 'insufficient' and '权限' in run['answer'] and '内部备注' not in str(run)
    stats = json.loads(db.one('SELECT state FROM runs WHERE id=?', (run['id'],))['state'])['business']
    assert stats['calls'] == 0 and stats['tools'] == 1


def test_unbound_first_turn_clarifies_without_writing(system, monkeypatch):
    cfg, db, client, base, *_ = system
    configure(cfg, monkeypatch, ScriptModel(replies=[]))
    cfg.adaptive_execution = True
    login(client)
    run = ask(client, db, cfg, base, '请帮我处理一下这些逾期工单。')
    assert run['status'] == 'clarify' and '工单号' in run['answer']
    assert not db.all('SELECT * FROM service_tickets')
    stats = json.loads(db.one('SELECT state FROM runs WHERE id=?', (run['id'],))['state'])['business']
    assert (stats['calls'], stats['tools']) == (0, 0)


def test_free_text_question_can_read_real_sources_without_a_handoff(system, monkeypatch):
    cfg, db, client, base, *_ = system
    upload(system, '住宿报销每人每晚600元。', '差旅.md')
    configure(
        cfg,
        monkeypatch,
        ScriptModel(
            replies=[
                call('search_documents', {'query': '住宿报销'}, 'lookup'),
                answer('住宿报销上限为每晚600元。'),
            ]
        ),
    )
    cfg.adaptive_execution = True
    login(client)
    run = ask(client, db, cfg, base, '住宿报销上限是多少？')
    assert run['status'] == 'answered' and run['citations'] and '600元' in run['answer']
    assert not any(e['kind'] == 'delegation_bound' for e in run['events'])


@pytest.mark.parametrize('candidate', [False, True])
def test_empty_searches_force_a_change_of_strategy(system, monkeypatch, candidate):
    cfg, db, client, base, *_ = system
    replies = [
        call('search_documents', {'query': word}, f'search_{i}')
        for i, word in enumerate(['餐补', '夜班补贴', '夜宵费用'])
    ]
    if not candidate:
        replies = [
            call(
                'task',
                {'subagent_type': 'evidence', 'description': '查询夜班餐费依据', 'allowed_write_tools': []},
                'delegate',
            ),
            *replies,
        ]
    replies.append(answer('缺少夜班餐费的资料。'))
    if not candidate:
        replies.append(answer('请提供夜班报销制度。'))
    configure(cfg, monkeypatch, ScriptModel(replies=replies))
    cfg.adaptive_execution = candidate
    login(client)
    run = ask(client, db, cfg, base, '请查夜班餐补依据。', knowledge_grounded=True)
    assert run['status'] in ('insufficient', 'answered') and not run['citations'], run
    if candidate:
        assert run['status'] == 'insufficient' and '未检索到' in run['answer']
    calls = [
        e for e in run['events'] if e['kind'] == 'tool_effect' and e['payload']['name'] == 'search_documents'
    ]
    assert len(calls) == (2 if candidate else 3), run
    assert bool([e for e in run['events'] if e['kind'] == 'adaptive_search_paused']) == candidate


def test_a_new_source_or_objective_reopens_search():
    def receipt(i, rows):
        return {
            'id': str(i),
            'request_id': 'r',
            'name': 'search_documents',
            'status': 'observed',
            'result': {'evidence': [{'id': x, 'text': x} for x in rows]},
        }

    records = [receipt(1, ['A']), receipt(2, ['A']), receipt(3, ['A']), receipt(4, ['B'])]
    messages = [
        ToolMessage(
            content=json.dumps({'evidence_id': r['id']}), tool_call_id=r['id'], name='search_documents'
        )
        for r in records
    ]
    assert search_stalled(messages[:3], records, 'r')
    assert not search_stalled(messages, records, 'r')
    assert not search_stalled(messages[:3] + [HumanMessage(content='核对另一条规则')], records, 'r')
    assert not search_stalled(messages[:3], records, 'another')
    assert not search_stalled([messages[0], messages[1], messages[1]], records, 'r')
    assert search_stalled(
        [*messages[:3], HumanMessage(name='application_validation', content='重试')], records, 'r'
    )
