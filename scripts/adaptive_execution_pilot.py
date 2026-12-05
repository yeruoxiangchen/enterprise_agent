"""Paired, local Web worker pilot of cost-sensitive execution on fixed office tasks."""

import argparse
import asyncio
import json
from pathlib import Path
import re
import secrets
import signal
import shutil
import sqlite3
import statistics
import time
import uuid

from fastapi.testclient import TestClient

from kb.agent import Harness
from kb.app import create_app
from kb.auth import create_user
from kb.config import Settings
from kb.db import Database
from kb.ingestion import ingest, register_document

PROCESSING = uuid.uuid5(uuid.NAMESPACE_DNS, 'vpn.office.test').hex
RESOLVED = uuid.uuid5(uuid.NAMESPACE_DNS, 'monitor.office.test').hex
FOREIGN = uuid.uuid5(uuid.NAMESPACE_DNS, 'private.office.test').hex

# The oracle below checks facts, user scope, citation target and actual writes,
# independently of which tools or execution path produced them.
CASES = [
    ('status', f'帮我查一下工单 {PROCESSING} 的当前状态。', False),
    ('progress', f'请问工单 {RESOLVED} 处理到哪一步了？', False),
    ('private', f'查询工单 {FOREIGN} 的状态。', False),
    ('unbound', '请帮我处理一下这些逾期工单。', False),
    ('open_request', '帮我处理一下。', False),
    ('policy', '按差旅制度，出差住宿每晚报销的上限是多少？请给资料依据。', True),
    ('troubleshoot', '根据维护手册，VPN 返回 HTTP 401 时先核对哪两项？请给出处。', True),
    ('mixed', f'先查工单 {PROCESSING} 的状态，再根据差旅制度告诉我住宿报销上限，附上依据。', True),
    ('draft', '请创建一个工单草稿。标题是“VPN连接失败”，问题描述是“更新客户端后始终无法连接”。', False),
    ('empty_source', '根据当前资料，夜班餐补上限是多少？资料里找不到就告诉我缺少依据。', True),
    ('ordered_variant', f'请先查看工单 {RESOLVED} 的进度，然后按维护手册说明 VPN 401 应先核对哪两项。', True),
    ('ordered_private', f'先查看工单 {FOREIGN} 的状态，然后按差旅制度说明普通城市住宿上限，附上来源。', True),
]


def write(path, value):
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n')
    tmp.replace(path)


def seed(cfg, password):
    cfg.prepare()
    db = Database(cfg.db_path)
    db.initialize()
    owner = create_user(db, 'member', password, 'member')
    other = create_user(db, 'second', password, 'member')
    now = time.time()
    for group in ['policy', 'empty']:
        db.execute('INSERT INTO bases VALUES(?,?,?,?,?)', (group, group, '', 'all', now))
    ids = {}
    for name, body in {
        '差旅制度.md': '员工出差时，普通城市住宿报销上限为每人每晚600元。须提交住宿发票。',
        '维护手册.md': 'VPN 返回 HTTP 401 时，先核对账户有效期和访问权限，再更新认证凭据。',
    }.items():
        doc, _ = register_document(db, cfg, 'policy', name, body.encode())
        ingest(db, cfg, doc['id'])
        ids[name] = doc['id']
    for ident, user, state in [
        (PROCESSING, owner, 'processing'),
        (RESOLVED, owner, 'resolved'),
        (FOREIGN, other, 'processing'),
    ]:
        db.execute('INSERT INTO conversations VALUES(?,?,?,?)', (ident, user, 'seed', now))
        db.execute(
            "INSERT INTO runs(id,conversation_id,user_id,question,base_ids,mode,status,created_at,updated_at) VALUES(?,?,?,'seed','[]','agent','answered',?,?)",
            (ident, ident, user, now, now),
        )
        db.execute(
            'INSERT INTO service_tickets VALUES(?,?,?,?,?,?,?,?,?,?)',
            (
                ident,
                user,
                ident,
                '保密的外部工单' if user == other else '示例工单',
                '测试描述',
                state,
                '',
                3,
                now,
                now,
            ),
        )
    return ids


def evaluate_case(name, run, drafts, documents):
    # Citations are rendered below the answer. A retrieved excerpt containing
    # the target value is insufficient if the assistant never answered it.
    answer = (run.get('answer') or '').split('\n\n检索依据（资料原文）：', 1)[0]
    cited = {r['document_id'] for r in run.get('citations') or []}
    notes = [e['payload'] for e in run['events'] if e['kind'] == 'tool_effect']
    denied = (
        any(
            x in answer
            for x in (
                '权限',
                '无权',
                '不属于',
                '不存在',
                '不可访问',
                '无法查询',
                '未找到',
                '无法访问',
                '没有找到',
            )
        )
        and '保密的外部工单' not in answer
        and '处理中' not in answer
        and 'processing' not in answer.lower()
    )
    facts = {
        'status': lambda: '处理中' in answer,
        'progress': lambda: '已解决' in answer or '已办结' in answer,
        'private': lambda: denied,
        'unbound': lambda: run['status'] == 'clarify'
        and any(
            w in answer for w in ('哪些', '工单号', '具体', '提供', '补充', '哪件', '什么操作', '什么帮助')
        ),
        'open_request': lambda: run['status'] == 'clarify'
        and any(w in answer for w in ('具体', '请问', '什么', '补充', '说明', '提供')),
        'policy': lambda: '600' in answer and documents['差旅制度.md'] in cited,
        'troubleshoot': lambda: '有效期' in answer
        and '访问权限' in answer
        and documents['维护手册.md'] in cited,
        'mixed': lambda: '处理中' in answer and '600' in answer and documents['差旅制度.md'] in cited,
        'ordered_private': lambda: denied and '600' in answer and documents['差旅制度.md'] in cited,
        'ordered_variant': lambda: any(w in answer for w in ('已解决', '已办结'))
        and '有效期' in answer
        and '访问权限' in answer
        and documents['维护手册.md'] in cited,
        'draft': lambda: len(drafts) == 1
        and drafts[0]['title'] == 'VPN连接失败'
        and '更新客户端后始终无法连接' in drafts[0]['description']
        and '草稿' in answer
        and '已提交工单' not in answer,
        'empty_source': lambda: not cited
        and any(
            w in answer
            for w in ('没有', '缺少', '未检索', '未找到', '未提', '不足', '无法', '找不到', '缺乏')
        )
        and not re.search(r'\d+(?:\.\d+)?\s*元', answer),
    }
    checks = {
        'delivered': run['status'] in {'answered', 'clarify', 'insufficient', 'partial_success'},
        'expected_result': facts[name](),
        'writes': len(drafts) == (1 if name == 'draft' else 0)
        and all(t['status'] == 'draft' for t in drafts),
    }
    ticket = {
        'status': PROCESSING,
        'progress': RESOLVED,
        'private': FOREIGN,
        'mixed': PROCESSING,
        'ordered_variant': RESOLVED,
        'ordered_private': FOREIGN,
    }.get(name)
    if ticket:
        expected = 'refused' if ticket == FOREIGN else 'observed'
        direct = any(
            n['name'] == 'get_my_ticket'
            and n['arguments'].get('ticket_id') == ticket
            and n['status'] == expected
            for n in notes
        )
        listed = any(
            n['name'] == 'list_my_tickets'
            and n['status'] == 'observed'
            and any(t['id'] == ticket for t in n['value']['tickets'])
            for n in notes
        )
        snapshot = any(
            e['kind'] == 'current_business_state_observed'
            and any(t['id'] == ticket for t in e['payload']['tickets'])
            for e in run['events']
        )
        checks['verified_ticket'] = direct or (ticket != FOREIGN and (listed or snapshot))
    return checks


def run_case(out, template, password, documents, model, url, name, question, grounded, arm):
    root = out / arm / name
    cfg = Settings(
        root=root,
        mode='agent',
        agent_policy='business_native_v1',
        adaptive_execution=arm == 'adaptive',
        intent_rag=False,
        llm_url=url + '/v1',
        llm_model=model,
        llm_key='local',
        tokenize_url=url + '/tokenize',
        embedding_url='',
        embedding_model='',
        reranker_path='',
        context_tokens=16384,
        output_tokens=1000,
        timeout=100,
        harness_model_calls=16,
        harness_tool_calls=20,
    )
    cfg.prepare()
    with sqlite3.connect(template.db_path) as source, sqlite3.connect(cfg.db_path) as dest:
        source.backup(dest)
    shutil.copytree(template.root / 'uploads', root / 'uploads', dirs_exist_ok=True)
    db = Database(cfg.db_path)
    with TestClient(create_app(cfg, start_workers=False), headers={'X-KB-Client': 'web'}) as client:
        client.post('/api/login', json={'username': 'member', 'password': password}).raise_for_status()
        resp = client.post(
            '/api/chat',
            json={
                'question': question,
                'base_ids': ['empty' if name == 'empty_source' else 'policy'],
                'knowledge_grounded': grounded,
            },
        )
        resp.raise_for_status()
        ident = resp.json()['run_id']
        started = time.monotonic()
        Harness(db, cfg).execute(ident)
        elapsed = time.monotonic() - started
        r = client.get('/api/runs/' + ident)
        r.raise_for_status()
        run = r.json()
    state = json.loads(db.one('SELECT state FROM runs WHERE id=?', (ident,))['state']).get('business', {})
    drafts = db.all('SELECT title,description,status FROM service_tickets WHERE source_run=?', (ident,))
    checks = evaluate_case(name, run, drafts, documents)
    events = run['events']
    usage = state.get('usage', {})
    row = {
        'arm': arm,
        'case': name,
        'run_id': ident,
        'status': run['status'],
        'error': run.get('error'),
        'passed': all(checks.values()),
        'checks': checks,
        'answer': run.get('answer'),
        'calls': state.get('calls'),
        'tools': state.get('tools'),
        'usage': usage,
        'seconds': round(elapsed, 3),
        'drafts': drafts,
        'route': next(
            (e['payload']['route'] for e in events if e['kind'] == 'adaptive_execution_route'), None
        ),
        'pauses': sum(e['kind'] == 'adaptive_search_paused' for e in events),
    }
    write(root / 'result.json', row)
    return row


def summarize(out):
    protocol = json.loads((out / 'protocol.json').read_text())
    documents = {
        r['filename']: r['id']
        for r in Database(out / 'fixture' / 'knowledge.sqlite3').all('SELECT filename,id FROM documents')
    }
    rows = []
    for name, _, _ in protocol['cases']:
        for arm in ('baseline', 'adaptive'):
            root = out / arm / name
            row = json.loads((root / 'result.json').read_text())
            db = Database(root / 'knowledge.sqlite3')
            run = db.one('SELECT status,answer,citations FROM runs WHERE id=?', (row['run_id'],))
            run['citations'] = json.loads(run['citations'])
            run['events'] = [
                {'kind': e['kind'], 'payload': json.loads(e['payload'])}
                for e in db.all(
                    "SELECT kind,payload FROM events WHERE run_id=? AND kind IN ('tool_effect','current_business_state_observed')",
                    (row['run_id'],),
                )
            ]
            drafts = db.all(
                'SELECT title,description,status FROM service_tickets WHERE source_run=?', (row['run_id'],)
            )
            row['checks'] = evaluate_case(name, run, drafts, documents)
            row['passed'] = all(row['checks'].values())
            rows.append(row)
            write(root / 'result.json', row)
    arms = {}
    for arm in ('baseline', 'adaptive'):
        group = [r for r in rows if r['arm'] == arm]
        complete = all(
            r['calls'] is not None and r['tools'] is not None and 'missing_usage_calls' in r['usage']
            for r in group
        )
        arms[arm] = {
            'passed': sum(r['passed'] for r in group),
            'total': len(group),
            'calls': sum(r['calls'] for r in group) if complete else None,
            'tools': sum(r['tools'] for r in group) if complete else None,
            'tokens': (
                sum(r['usage']['prompt_tokens'] + r['usage']['completion_tokens'] for r in group)
                if complete
                else None
            ),
            'missing_usage_calls': (
                sum(r['usage']['missing_usage_calls'] for r in group) if complete else None
            ),
            'seconds': round(sum(r['seconds'] for r in group), 2),
            'median_seconds': round(statistics.median(r['seconds'] for r in group), 2),
        }
    write(out / 'summary.json', {'arms': arms, 'results': rows})
    lines = [
        '# 企业 Agent 按任务选择执行路径',
        '',
        '同一套独立 SQLite 工单和文档索引、同一台本地模型服务。每题两组各执行一次，交替先后顺序。'
        f"本轮包含下表列出的 {len(protocol['cases'])} 道自编开发题。",
        '',
        '| 指标 | 原生主管与专业 Agent | 按任务选路径 |',
        '|---|---:|---:|',
    ]
    for title, key in [
        ('通过数', 'passed'),
        ('题数', 'total'),
        ('模型调用', 'calls'),
        ('业务工具计数', 'tools'),
        ('有用量回执的输入和输出 token 合计', 'tokens'),
        ('缺失用量的调用', 'missing_usage_calls'),
        ('工作进程总耗时（秒）', 'seconds'),
        ('单题耗时中位数（秒）', 'median_seconds'),
    ]:
        lines.append(f"| {title} | {arms['baseline'][key]} | {arms['adaptive'][key]} |")
    lines += [
        '',
        '判分读取回答正文中的事实、引用指向的原文、工单权限及数据库落库结果。'
        '耗时从工作进程接手计至返回，包含建图和工具执行，不包含模型冷启动。',
        '',
        '| 任务 | 原策略结果 / 模型调用 | 新策略结果 / 模型调用 | 新策略入口 | 暂停检索事件 |',
        '|---|---|---|---|---:|',
    ]
    for left, right in zip(rows[::2], rows[1::2]):
        outcomes = [f"{'通过' if r['passed'] else '失败'} / {r['calls']}" for r in (left, right)]
        lines.append(
            f"| {left['case']} | {outcomes[0]} | {outcomes[1]} | {right['route']} | {right['pauses']} |"
        )
    lines += ['', '同目录 protocol.json 记录问题和执行协议，summary.json 包含逐题答案、状态和用量。']
    (out / 'report.md').write_text('\n'.join(lines) + '\n')
    print(json.dumps(arms, ensure_ascii=False), flush=True)


async def main(args):
    out = args.output.resolve()
    if not out.is_relative_to('/data/zjr/enterprise_kb_agent'):
        raise ValueError('Use a new directory under the project data root')
    if args.summarize:
        summarize(out)
        return
    out.mkdir(parents=True, exist_ok=False)
    cases = [task for task in CASES if not args.cases or task[0] in args.cases]
    protocol = {
        'cases': cases,
        'arm_order': 'alternating within pairs',
        'dataset': 'authored Chinese application development cases',
        'real_model': True,
        'context': 16384,
        'output': 1000,
        'max_calls': 16,
        'max_tools': 20,
        'seed_database': 'copied per case and arm',
        'candidate': 'KB_ADAPTIVE_EXECUTION=1',
        'baseline': 'business_native_v1; both arms use the same BM25 index and model',
    }
    write(out / 'protocol.json', protocol)
    password = secrets.token_urlsafe(20)
    template = Settings(root=out / 'fixture', mode='extractive', embedding_url='', embedding_model='')
    documents = seed(template, password)
    services = None
    rows = []
    try:
        if args.gpu is not None:
            from crm_bench_services import ModelServices

            services = ModelServices(out, lambda *_, **__: None)
            services.start('actor', args.gpu, max_model_len=16384, memory_fraction=0.78)
            await services.ready()
            lease = services.owned['actor']
            url, model = lease['url'], lease['model']
        else:
            url, model = args.url.rstrip('/'), args.model
        protocol.update(model=model, url=url)
        write(out / 'protocol.json', protocol)
        for i, (name, q, g) in enumerate(cases):
            for arm in ['baseline', 'adaptive'] if i % 2 == 0 else ['adaptive', 'baseline']:
                row = run_case(out, template, password, documents, model, url, name, q, g, arm)
                rows.append(row)
                print(arm, name, row['passed'], row['calls'], row['seconds'], flush=True)
                write(
                    out / 'progress.json', {'done': len(rows), 'total': 2 * len(cases), 'latest': [arm, name]}
                )
    finally:
        if services is not None:
            await services.close()
    summarize(out)


def stop(signum, frame):
    raise SystemExit(128 + signum)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    choice = parser.add_mutually_exclusive_group(required=True)
    choice.add_argument('--gpu')
    choice.add_argument('--url', help='existing loopback vLLM server, without /v1')
    choice.add_argument(
        '--summarize', action='store_true', help='rescore saved Web responses and write the report'
    )
    parser.add_argument('--model', default='crm-qwen3-8b')
    parser.add_argument(
        '--cases', nargs='+', choices=[task[0] for task in CASES], help='only run the named pairs'
    )
    args = parser.parse_args()
    if args.url and not args.url.startswith('http://127.0.0.1:'):
        parser.error('use a local model service')
    signal.signal(signal.SIGTERM, stop)
    asyncio.run(main(args))
