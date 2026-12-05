from dataclasses import replace
import asyncio
import json
from types import SimpleNamespace
import threading

import pytest

from kb.config import Settings
from kb.ingestion import register_document, ingest
from kb.intent_rag import AdaptiveRetriever, Entity, IntentPlanner, QueryPlan, RankedIndex, Ranking


def test_fusion_preserves_multiple_requested_intents_and_negation(monkeypatch):
    from kb import intent_rag
    monkeypatch.setattr(intent_rag,'embedding_vectors',lambda cfg,texts:[[1.,0.] for _ in texts])
    monkeypatch.setattr(intent_rag,'catalog_embeddings',lambda *args:[[1.,0.],[0.,1.],[0.,1.],[0.,1.],[0.,1.]])
    events=[]
    client=SimpleNamespace(structured=lambda *args:QueryPlan(
        intents=['technical','policy'],entities=[Entity(kind='error_code',value='403')],
        queries=['HTTPS 403 排查','报障所需资料'],needs_clarification=False),
        event=lambda kind,value:events.append((kind,value)))
    result=IntentPlanner(Settings(),client).plan('HTTPS 报 403，怎么排查？报障要什么资料？先别建单')
    assert set(result['intents'])=={'technical','policy'}
    assert 'ticket_create' not in result['rule_votes']
    assert result['entities']==[{'kind':'error_code','value':'403'}]
    assert sum(result['method_weights'].values())==pytest.approx(1.)


def test_invented_entity_is_excluded_and_recorded_before_it_can_reach_tools(monkeypatch):
    from kb import intent_rag
    monkeypatch.setattr(intent_rag,'embedding_vectors',lambda cfg,texts:[[1.,0.] for _ in texts])
    monkeypatch.setattr(intent_rag,'catalog_embeddings',lambda *args:[[1.,0.]]*5)
    client=SimpleNamespace(structured=lambda *args:QueryPlan(intents=['technical'],
        entities=[Entity(kind='ticket_id',value='TCK-9999')],queries=[],needs_clarification=False),
        event=lambda *args:None)
    result=IntentPlanner(Settings(),client).plan('帮我排查连接失败')
    assert result['entities']==[]
    assert result['discarded_entities']==[{'kind':'ticket_id','value':'TCK-9999'}]


def test_parallel_rag_keeps_authorized_sources_and_chunk_identity(system):
    cfg,db,_,public,private,_,member=system
    for base,text in [(public,'Git HTTPS 403 访问失败。检查用户和远程仓库权限。'),
                      (public,'Git 故障报障资料包括错误码和运行环境。'),
                      (private,'Git HTTPS 403 访问失败。管理员内部密钥。')]:
        row,_=register_document(db,cfg,base,text[:5]+str(len(text))+'.txt',text.encode())
        ingest(db,cfg,row['id'])
    retriever=AdaptiveRetriever(db,cfg)
    retriever.planner.plan=lambda query:{'queries':['Git HTTPS 403','Git 故障报障资料']}
    ranked=[]
    def rank(system,payload,schema,name):
        ranked.append(payload['request'])
        # The upstream ranker accepts relevant subsets, and discards out-of-range
        # indices. Host-side ID deduplication preserves one actual source each.
        return Ranking(documents=[RankedIndex(index=1),RankedIndex(index=1),RankedIndex(index=20)])
    retriever.client.structured=rank
    rows,warnings=retriever.search(member,'Git HTTPS 403，报障资料是什么？',[public],limit=5)
    assert len(rows)==2 and not warnings
    assert len({r['id'] for r in rows})==2
    assert all(r['base_id']==public and '内部密钥' not in r['text'] for r in rows)
    assert ranked and 'Document 1' in ranked[0] and '内部密钥' not in ranked[0]
    for row in rows:
        assert retriever.chunk(member,row['id'],[public])['text']==row['text']


def test_empty_authorized_scope_does_not_call_model(system):
    cfg,db,_,public,_,_,member=system
    db.execute('DELETE FROM bases WHERE id=?',(public,))
    retriever=AdaptiveRetriever(db,cfg)
    def unexpected(*args):
        pytest.fail('Empty scope must not invoke a planner')
    retriever.planner.plan=unexpected
    assert retriever.search(member,'Git',[])==([],[])


def test_strategy_budget_is_shared_with_native_model_calls():
    from kb.harness.native import NativeHarness,NativeBudgetExceeded
    engine=NativeHarness.__new__(NativeHarness)
    engine.lock=threading.RLock()
    engine.cancelled=lambda:None
    engine.context_budget=None
    engine.max_calls=2
    engine.calls=engine.turn_calls=1
    engine.prompt_tokens=engine.completion_tokens=engine.missing_usage=0
    engine.llm_seconds=0.
    engine._save_usage=lambda:None
    engine.reserve_strategy_call([{'role':'user','content':'q'}])
    engine.record_strategy_usage({'prompt_tokens':12,'completion_tokens':4},.5)
    assert engine.turn_calls==2 and engine.calls==2
    assert (engine.prompt_tokens,engine.completion_tokens,engine.llm_seconds)==(12,4,.5)
    with pytest.raises(NativeBudgetExceeded):
        engine.reserve_strategy_call([])


def test_baseline_configuration_keeps_strategy_disabled():
    assert Settings().intent_rag is False
    assert replace(Settings(),intent_rag=True).intent_rag is True


def test_itsm_candidate_uses_fused_route_and_accounts_for_classifier(tmp_path,monkeypatch):
    from kb import intent_rag
    from test_crm_supervisor import setup,delegate,text
    from test_crm_benchmark import reply
    owner,_=setup(tmp_path,monkeypatch,[delegate('service'),
        reply('get_ticket',{'ticket_id':'TCK-1001'},'lookup'),
        text('TCK-1001 is Open.'),text('TCK-1001 is Open.')])
    owner.settings=replace(owner.settings,intent_rag=True)
    monkeypatch.setattr(intent_rag,'embedding_vectors',lambda cfg,texts:[[1.,0.] for _ in texts])
    monkeypatch.setattr(intent_rag,'catalog_embeddings',lambda *args:[[1.,0.],[0.,1.],[0.,1.]])
    plan=QueryPlan(intents=['service'],entities=[Entity(kind='ticket_id',value='TCK-1001')],
                   queries=[],needs_clarification=False)
    requests=[]
    class Client:
        def __enter__(self):
            return self
        def __exit__(self,*args):
            return False
        def post(self,*args,**kwargs):
            requests.append(kwargs['json'])
            return SimpleNamespace(raise_for_status=lambda:None,json=lambda:{
                'usage':{'prompt_tokens':11,'completion_tokens':4},
                'choices':[{'message':{'content':None,'tool_calls':[{'id':'route',
                    'function':{'name':'classify_intent','arguments':plan.model_dump_json(exclude={'queries'})}}]},
                    'finish_reason':'tool_calls'}]})
    monkeypatch.setattr(intent_rag.httpx,'Client',lambda **kwargs:Client())
    result=asyncio.run(owner.run('What is the status of TCK-1001?',[]))
    assert result.content=='TCK-1001 is Open.'
    assert owner.model_calls==5 and owner.prompt_tokens==55 and owner.completion_tokens==20
    assert owner.usage_missing_calls==0
    assert [c['name']for c in owner.tool_calls]==['get_ticket']
    events=[json.loads(line)for line in (tmp_path/'events.jsonl').read_text().splitlines()]
    assert any(e['kind']=='intent_fusion' for e in events)
    assert requests[0]['tool_choice']['function']['name']=='classify_intent'
    assert 'response_format' not in requests[0]
    parameters=requests[0]['tools'][0]['function']['parameters']
    assert set(parameters['properties']['intents']['items']['enum'])=={'service','policy','technical'}
    assert 'queries' not in parameters['properties']


def test_classifier_format_failure_returns_complete_native_route(monkeypatch):
    events=[]
    def invalid(*args,**kwargs):
        raise ValueError('unfinished classifier output')
    client=SimpleNamespace(structured=invalid,event=lambda kind,value:events.append((kind,value)))
    result=IntentPlanner(Settings(),client,profile='itsm').plan('Close TCK-1001.',expand=False)
    assert result['fallback']=='native_supervisor'
    assert set(result['intents'])=={'service','policy','technical'}
    assert max(result['scores'].values())==0
    assert result['needs_clarification'] is False
    assert events[0][0]=='intent_fusion_fallback'


def test_candidate_web_routes_initial_delegation_and_keeps_ticket_lookup_real(system,monkeypatch):
    from test_native_application import configure,ask
    from test_application import login
    from test_deep_harness import ScriptModel,call
    from test_native_harness import answer
    cfg,db,client,public,*_=system
    model=ScriptModel(replies=[call('task',{'subagent_type':'service',
        'description':'查询当前用户的工单进度。','allowed_write_tools':[]},'delegate'),
        call('list_my_tickets',{},'tickets'),answer('当前没有工单。'),answer('当前没有工单。')])
    configure(cfg,monkeypatch,model)
    cfg.intent_rag=True
    monkeypatch.setattr(IntentPlanner,'plan',lambda *args,**kwargs:{
        'intents':['ticket_query'],'scores':{'ticket_query':.9},
        'needs_clarification':False,'entities':[],'queries':[]})
    login(client)
    result=ask(client,db,cfg,public,'帮我查询工单进度。')
    assert result['status']=='answered',result
    assert not db.all('SELECT * FROM service_tickets')
    routes=[e['payload']for e in result['events']if e['kind']=='initial_intent_routing']
    assert routes==[{'specialists':['service']}]


def test_web_combines_intent_retrieval_adaptive_execution_and_compact_context(system, monkeypatch):
    import hashlib

    from kb.intent_rag import StrategyClient
    from test_application import login, upload
    from test_deep_harness import ScriptModel, call
    from test_native_application import ask, configure
    from test_native_harness import answer

    cfg, db, client, base, *_ = system
    query = 'VPN HTTP 401 排查'
    source_text = '遇到 VPN HTTP 401 时，先核对账户有效期和访问权限。'
    doc = upload(system, source_text, 'VPN.md')
    chunk = db.one('SELECT id FROM chunks WHERE document_id=?', (doc['id'],))['id']
    label = 'S' + str(int(hashlib.sha256(str(chunk).encode()).hexdigest()[:8], 16))
    plans = []

    def plan(self, question, history=(), expand=True):
        plans.append((question, tuple(history), expand))
        return {'intents': ['technical'], 'scores': {'technical': .9}, 'needs_clarification': False,
                'entities': [], 'queries': ['VPN 认证错误'] if expand else []}

    def rank(self, system_prompt, payload, schema, name):
        assert name == 'evidence_reranking' and source_text in payload['request']
        return Ranking(documents=[RankedIndex(index=1)])

    def replay(messages):
        assert 'read_saved_document' in model.bindings[-1]
        assert source_text not in str(messages) and label in str(messages)
        return call('read_saved_document', {'source_label': label}, 'reopen')

    model = ScriptModel(replies=[call('search_documents', {'query': query}, 'search'),
                                answer(f'请核对账户有效期和访问权限 [{label}]。'), replay,
                                answer(f'原文要求核对账户有效期和访问权限 [{label}]。')])
    configure(cfg, monkeypatch, model)
    cfg.intent_rag = cfg.adaptive_execution = True
    cfg.harness_context_mode = 'compact'
    monkeypatch.setattr(IntentPlanner, 'plan', plan)
    monkeypatch.setattr(StrategyClient, 'structured', rank)
    assert login(client).status_code == 200

    first = ask(client, db, cfg, base, '根据手册，VPN HTTP 401 要怎么排查？', knowledge_grounded=True)
    assert first['status'] == 'answered' and first['citations'][0]['document_id'] == doc['id']
    events = [(event['kind'], event['payload']) for event in first['events']]
    assert ('adaptive_execution_route', {'route': 'evidence'}) in events
    retrieval = next(payload for kind, payload in events if kind == 'adaptive_retrieval')
    assert retrieval['queries'] == [query, 'VPN 认证错误']
    assert retrieval['llm_reranking']['selected_ids'] == [str(chunk)]
    assert any(not expand for _, _, expand in plans)

    second = ask(client, db, cfg, base, '核对一下你刚才引用的原文。', conversation_id=first['conversation_id'])
    assert second['status'] == 'answered' and second['citations'][0]['label'] == label
    assert any(event['payload']['tool_results_compacted'] for event in second['events']
               if event['kind'] == 'context_projection')
