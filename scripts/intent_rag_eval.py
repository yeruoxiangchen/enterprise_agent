"""Paired Pro Git/ITSM evaluation with task-owned services and frozen data."""
from __future__ import annotations

import argparse
import asyncio
import fcntl
import hashlib
import json
import os
from pathlib import Path
import random
import shutil
import signal
import subprocess
import sys
import time

import httpx

from crm_bench_control import RUNTIME, identity, write

PROJECT = Path(__file__).resolve().parents[1]
DEFAULT_OUTPUT = RUNTIME/'artifacts/intent_rag_20261122_r3'
QA_ARMS = ['fixed-rerank', 'fixed-intent-rerank']
RETRIEVAL_ARMS = ['retrieval-bm25', 'retrieval-rerank', 'retrieval-intent-rerank']


def read(path, default=None):
    return json.loads(path.read_text()) if path.exists() else default


def report(root):
    from kb.benchmark.sources import read_jsonl
    from kb.benchmark.scoring import paired_difference
    result = {'retrieval': {}, 'qa': {}, 'itsm': read(root/'itsm/summary.json'),
              'historical_references': {'bm25_recall_at_5': .8333333333333334,
                  'bm25_recall_at_10': .9226190476190477, 'fixed_qa_correct': 93,
                  'itsm_correct': 53, 'itsm_total': 66}}
    lines = ['# 意图融合与多查询检索同口径评测', '',
             '复用原 Pro Git 100 道开发题、原文证据、v4.1 自动评分与公开 ITSM66 任务。',
             '当前 Agent 为新运行对照，历史 93/100 和 53/66 单独列示。',
             '原 BM25 的 92.26% 对应 Recall@10，Recall@5 为 83.33%。', '',
             '## 检索', '', '| 策略 | 记录 | Recall@5 | Recall@10 | Hit@5 | MRR@10 |',
             '|---|---:|---:|---:|---:|---:|']
    reuse=read(root/'reuse_manifest.json')
    if reuse:
        result['reuse']=reuse
        lines[2:2]=['本轮修复独立意图分类接口，检索、问答及66条有效原版ITSM对照复用前轮冻结记录。',
                    '复用来源和逐文件摘要保存在 reuse_manifest.json，修复后候选重新执行全部66项任务。','']
    for arm in RETRIEVAL_ARMS:
        value = read(root/'retrieval'/arm/'report.json')
        if not value:
            continue
        result['retrieval'][arm] = value
        def metric(name):
            score = value['metrics'].get(name)
            return f"{100*score['mean']:.2f}%" if score else '—'
        lines.append(f"| {arm} | {value['records']}/{value['expected']} | {metric('evidence_recall_at_5')} | {metric('evidence_recall_at_10')} | {metric('any_evidence_at_5')} | {metric('mrr_at_10')} |")
    lines += ['', '## 100题问答自动评分', '', '| 策略 | 已评分 | 正确 | 评分缺失 |', '|---|---:|---:|---:|']
    scored = {}
    for arm in QA_ARMS:
        value = read(root/'grades'/arm/'graded_report.json')
        if not value:
            continue
        rows = read_jsonl(root/'grades'/arm/'scored_predictions.jsonl')
        scored[arm] = rows
        count = sum(row['metrics'].get('semantic_correctness') == 1 for row in rows)
        value['correct_count'] = count
        result['qa'][arm] = value
        scores = value['semantic_scores']
        lines.append(f"| {arm} | {scores['graded']}/{scores['expected']} | {count}/{scores['expected']} | {scores['judge_errors']} |")
    if len(scored) == 2 and all(row['metrics'].get('semantic_correctness') is not None
                              for rows in scored.values() for row in rows):
        pairs = paired_difference(scored[QA_ARMS[0]], scored[QA_ARMS[1]], 'semantic_correctness')
        result['qa_paired'] = pairs
        lines += ['', '配对差异保留于 summary.json，失败样本保留在原分母中。']
    lines += ['', '## ITSM66', '', '同一轮对比原主管与新增意图融合主管，工具、模拟用户、评分器及预算一致。']
    if result['itsm']:
        lines += ['', (root/'itsm/report.md').read_text()]
    lines += ['', '## 记录', '',
              '意图融合权重为预先设定的门控权重，分数按融合支持度解释；评测集不用于选择权重。',
              'ITSM 使用其公开工具目录做专业分工，未向任务注入 Pro Git 知识或测试标准答案。',
              '意图识别原始输出、三路分数、展开查询、检索证据、模型用量及失败原因均保存在逐题轨迹。']
    write(root/'summary.json', result)
    (root/'report.md').write_text('\n'.join(lines)+'\n')
    return result


async def work(root, gpus, itsm_only=False):
    from crm_bench_services import ModelServices, gpu_snapshot, gpu_has_room
    from kb.benchmark.dataset import verify_freeze
    from kb.benchmark.runner import source_fingerprint
    import crm_benchmark as crm

    state = {'status': 'running', 'stage': 'initializing', 'pid': os.getpid(),
             'start_ticks': identity(os.getpid()), 'started_at': time.time(), 'updated_at': time.time()}
    def progress(stage, **extra):
        state.update(stage=stage, updated_at=time.time(), **extra)
        write(root/'status.json', state)
    services = ModelServices(root, progress)
    embedding = None
    child = None

    async def command(name, arguments):
        nonlocal child
        progress(name, child_pid=None)
        with (root/(name+'.log')).open('a') as log:
            child = await asyncio.create_subprocess_exec(*arguments, cwd=PROJECT,
                stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
            progress(name, child_pid=child.pid)
            code = await child.wait()
        child = None
        if code:
            raise RuntimeError(f'{name} exited {code}; inspect {root/(name+".log")}')
        report(root)

    try:
        protocol = {'source_fingerprint': source_fingerprint(),
                    'dataset': verify_freeze(RUNTIME/'datasets/git_support_zh_v1'),
                    'retrieval_arms': RETRIEVAL_ARMS, 'qa_arms': QA_ARMS, 'qa_split': 'dev',
                    'qa_rubric': 'v41', 'itsm_arms': ['multi_v6', 'multi_v6_intent'],
                    'intents': 'keyword patterns, BGE prototype similarity, structured LLM classification',
                    'query_retrieval': 'original plus at most three expansions, parallel ACL-filtered retrieval, RRF, BGE, LLM ranking',
                    'baseline': str(root/'baseline_source'), 'same_data_no_new_dataset': True}
        protocol['itsm_only']=itsm_only
        protocol['reuse']=read(root/'reuse_manifest.json')
        write(root/'protocol.json', protocol)
        indices = gpus.split(',')
        if len(indices) != 2 or len(set(indices)) != 2:
            raise ValueError('Use two distinct candidate GPUs for actor and independent evaluator')
        snapshots = gpu_snapshot()
        for gpu in indices:
            if gpu not in snapshots or not gpu_has_room(snapshots[gpu]):
                raise RuntimeError(f'GPU {gpu} is not available under the existing service budget')
        progress('loading_models', physical_gpus=indices)
        services.start('actor', indices[0], max_model_len=8192)
        services.start('auxiliary', indices[1], memory_fraction=.75)
        model_path = RUNTIME/'models/bge-small-zh-v1.5'
        with (root/'embedding.log').open('a') as log:
            environment = dict(os.environ, CUDA_VISIBLE_DEVICES='')
            environment.pop('PYTHONPATH', None)
            embedding = subprocess.Popen(['/data/zjr/deepsearch_rl/venv/bin/python', '-B', '-u',
                str(PROJECT/'scripts/intent_embedding_service.py'), '--model', str(model_path), '--port', '18881'],
                env=environment, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
        write(root/'embedding.json', {'pid':embedding.pid,'start_ticks':identity(embedding.pid),
                                    'device':'cpu','port':18881,'model':str(model_path)})
        await services.ready()
        deadline = time.monotonic()+120
        async with httpx.AsyncClient(timeout=3, trust_env=False) as client:
            while True:
                if embedding.poll() is not None:
                    raise RuntimeError('CPU embedding service exited; inspect embedding.log')
                try:
                    response=await client.get('http://127.0.0.1:18881/health')
                    if response.status_code == 200 and response.json().get('pid')==embedding.pid:
                        break
                except httpx.HTTPError:
                    pass
                if time.monotonic()>deadline:
                    raise TimeoutError('CPU embedding service failed to become ready')
                await asyncio.sleep(2)
        actor, auxiliary = services.owned['actor'], services.owned['auxiliary']
        os.environ.update(KB_LLM_BASE_URL=actor['url']+'/v1', KB_LLM_MODEL=actor['model'],
            KB_TOKENIZE_URL=actor['url']+'/tokenize', KB_CONTEXT_TOKENS='8192',
            KB_JUDGE_BASE_URL=auxiliary['url']+'/v1', KB_JUDGE_MODEL=auxiliary['model'],
            KB_JUDGE_TOKENIZE_URL=auxiliary['url']+'/tokenize', KB_JUDGE_CONTEXT_TOKENS='12288',
            KB_LLM_TIMEOUT_SECONDS='120', KB_INTENT_RAG='0')
        receipts = root/'service_receipts'
        for name, lease in [('model_service.json', actor), ('judge_service.json', auxiliary)]:
            write(receipts/name, {'url':lease['url'],'model':lease['model'],
                                 'model_physical_path':lease['model_path']})
        for arm in ([] if itsm_only else [RETRIEVAL_ARMS[0], RETRIEVAL_ARMS[2], RETRIEVAL_ARMS[1]]):
            await command(arm, [sys.executable, '-B', '-m', 'kb.benchmark', 'run', '--arm', arm,
                               '--output', str(root/'retrieval'/arm)])
        for arm in ([] if itsm_only else QA_ARMS):
            await command(arm, [sys.executable, '-B', '-m', 'kb.benchmark', 'run', '--arm', arm,
                               '--output', str(root/'qa'/arm)])
            await command('grade-'+arm,[sys.executable,'-B',str(PROJECT/'scripts/intent_rag_eval.py'),
                                       'grade','--output',str(root),'--arm',arm])
        crm.HARNESS_VERSION, crm.EXECUTION_ADAPTER = 'v6', 'v4'
        crm.ARMS, crm.RUN_TRIALS, crm.FULL_ITSM = ('multi_v6', 'multi_v6_intent'), 1, True
        crm.USER_STRATEGY, crm.MAX_RUN_HOURS = 'contextual-react', 8
        target = root/'itsm'
        target.mkdir(exist_ok=True)
        (target/'rows').mkdir(exist_ok=True)
        progress('itsm-preflight', child_pid=None)
        itsm_protocol = await crm.preflight(target, gpus)
        crm.archive_sources(target, itsm_protocol)
        from harness.bench_runner import load_tasks
        tasks = load_tasks(str(crm.UPSTREAM/'src/tasks/itsm.yaml'))
        random.Random(itsm_protocol['base_seed']).shuffle(tasks)
        consecutive_ungraded=0
        for index, task in enumerate(tasks):
            arms = list(crm.ARMS)
            if index%2:
                arms.reverse()
            for arm in arms:
                if (target/'rows'/f'{task.id}__0__{arm}.json').exists():
                    continue
                crm.verify_sources(itsm_protocol)
                progress('itsm', current=task.id, arm=arm,
                         completed=len(list((target/'rows').glob('*.json'))), total=132)
                row = await crm.evaluate_trial(target, itsm_protocol, services, task, 0, arm)
                consecutive_ungraded=consecutive_ungraded+1 if row['local_verdict'] is None else 0
                crm.update_report(target, itsm_protocol)
                report(root)
                if consecutive_ungraded>=3:
                    raise RuntimeError('Three consecutive ungradeable ITSM trials; inspect execution errors')
        completed=crm.update_report(target,itsm_protocol)
        review_needed=any(value['unknown'] for value in completed['arms'].values())
        progress(None, status='complete_with_review_items' if review_needed else 'complete',
                 current=None, arm=None, completed=132, total=132)
    except asyncio.CancelledError:
        progress(state.get('stage'), status='cancelled')
        raise
    except BaseException as exc:
        progress(state.get('stage'), status='failed', error=f'{type(exc).__name__}: {exc}')
        raise
    finally:
        if child is not None and child.returncode is None:
            os.killpg(child.pid, signal.SIGTERM)
            await child.wait()
        if embedding is not None and embedding.poll() is None:
            os.killpg(embedding.pid, signal.SIGTERM)
            try:
                embedding.wait(timeout=10)
            except subprocess.TimeoutExpired:
                os.killpg(embedding.pid, signal.SIGKILL)
                embedding.wait()
        await services.close()
        state['resources_released']=True
        write(root/'status.json', state)
        report(root)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=['launch','work','status','stop','report','grade'])
    parser.add_argument('--output', type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument('--gpus', default='0,1')
    parser.add_argument('--arm',choices=QA_ARMS)
    parser.add_argument('--itsm-only',action='store_true')
    parser.add_argument('--reuse-from',type=Path)
    args = parser.parse_args()
    root = args.output.resolve()
    root.mkdir(parents=True, exist_ok=True)
    if args.action=='grade':
        if args.arm is None:
            parser.error('grade requires --arm')
        from kb.benchmark.semantic import evaluate_run
        evaluate_run(root/'qa'/args.arm,root/'grades'/args.arm,root/'service_receipts',
            RUNTIME/'artifacts/git_support_v1/dev_ablation_v3_20261028/label_review','v41')
        return
    owner = read(root/'launch.json', {})
    alive = bool(owner) and identity(owner['pid']) == owner['start_ticks']
    if args.action == 'status':
        state = read(root/'status.json', {})
        print(json.dumps({**state,'controller_alive':alive,'report':str(root/'report.md')},ensure_ascii=False,indent=2))
        for category, arms in [('retrieval',RETRIEVAL_ARMS),('qa',QA_ARMS),('grades',QA_ARMS)]:
            for arm in arms:
                state=read(root/category/arm/'status.json', {})
                print(category,arm,state.get('status','pending'),str(state.get('completed',0))+'/'+str(state.get('total',100)),state.get('current'))
        return
    if args.action == 'stop':
        if alive:
            command = Path(f"/proc/{owner['pid']}/cmdline").read_bytes()
            if b'intent_rag_eval.py' not in command:
                raise RuntimeError('Queue process identity changed')
            os.kill(owner['pid'],signal.SIGTERM)
        print(json.dumps({'stop_requested':alive}))
        return
    if args.action == 'report':
        if alive:
            raise RuntimeError('The running queue owns report writes')
        report(root)
        return
    with (root/'queue.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        if args.action == 'launch':
            if alive:
                raise RuntimeError('This queue is already running')
            if (root/'status.json').exists():
                raise RuntimeError('This output already has a run; preserve its records and choose a new output')
            if args.itsm_only:
                if args.reuse_from is None:
                    parser.error('--itsm-only requires --reuse-from')
                parent=args.reuse_from.resolve()
                baseline_files=sorted((parent/'itsm/rows').glob('*__multi_v6.json'))
                baseline=[read(path) for path in baseline_files]
                if len(baseline)!=66 or len({r['task_id']for r in baseline})!=66 or any(
                        r['local_verdict'] is None for r in baseline):
                    raise ValueError('Reuse needs all 66 graded baseline tasks')
                origins={}
                for path in baseline_files:
                    dest=root/'itsm/rows'/path.name
                    dest.parent.mkdir(parents=True,exist_ok=True)
                    shutil.copyfile(path,dest)
                    origins[path.name]={'source':str(path),'sha256':hashlib.sha256(path.read_bytes()).hexdigest()}
                for name in ['qa','grades','retrieval','baseline_source']:
                    dest=root/name
                    if not dest.exists():
                        dest.symlink_to(parent/name,target_is_directory=True)
                write(root/'reuse_manifest.json',{'source':str(parent),'reused_baseline_tasks':66,
                    'reused_sections':['qa','grades','retrieval'],'baseline_rows':origins,
                    'reason':'repair classifier transport and finite route schema; retain validated baseline outputs'})
            snapshot=root/'candidate_source'
            for name in ['kb','scripts']:
                shutil.copytree(PROJECT/name,snapshot/name,ignore=shutil.ignore_patterns('__pycache__','*.pyc'),dirs_exist_ok=True)
            env=dict(os.environ,PYTHONPATH=str(snapshot)+':'+str(snapshot/'scripts')+':'+str(RUNTIME/'benchmarks/crm-agent-bench/src'))
            with (root/'queue.log').open('a') as log:
                command=[sys.executable,'-B','-u',str(snapshot/'scripts/intent_rag_eval.py'),
                         'work','--output',str(root),'--gpus',args.gpus]
                if args.itsm_only:
                    command.append('--itsm-only')
                proc=subprocess.Popen(command,cwd=snapshot,env=env,
                    stdout=log,stderr=subprocess.STDOUT,start_new_session=True)
            write(root/'launch.json',{'pid':proc.pid,'start_ticks':identity(proc.pid),'time':time.time()})
            print(json.dumps({'pid':proc.pid,'output':str(root),'log':str(root/'queue.log')}))
            return
        async def guarded():
            loop=asyncio.get_running_loop()
            task=asyncio.current_task()
            loop.add_signal_handler(signal.SIGTERM,task.cancel)
            loop.add_signal_handler(signal.SIGINT,task.cancel)
            async with asyncio.timeout(8*3600):
                await work(root,args.gpus,args.itsm_only)
        asyncio.run(guarded())


if __name__ == '__main__':
    main()
