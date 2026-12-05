"""Paired context ablation on existing Web and ITSM development fixtures."""
import argparse
import asyncio
import json
import os
from pathlib import Path
import signal
import statistics
import sys

from crm_bench_control import RUNTIME, identity, write
from crm_bench_services import ModelServices
from harness_native_cases import CASES, EXTRA_CASES, GUARD_CASES


MODES = ('full', 'compact', 'role_scoped')
FOCUSED = {'ordinary_read', 'conditional_continuation', 'assessment_only', 'cancellation',
           'reassign_unassigned', 'escalate_comment_status'}


async def worker(script, output, arguments, timeout):
    output.parent.mkdir(parents=True, exist_ok=True)
    log_path = output.with_suffix('.log')
    env = dict(os.environ, KB_INTENT_RAG='0', KB_ADAPTIVE_EXECUTION='0')
    with log_path.open('w') as log:
        process = await asyncio.create_subprocess_exec(
            sys.executable, '-B', '-u', str(Path(__file__).with_name(script)),
            '--output', str(output), *arguments, stdout=log, stderr=log, env=env, start_new_session=True)
        try:
            await asyncio.wait_for(process.wait(), timeout)
        except BaseException:
            if process.returncode is None:
                os.killpg(process.pid, signal.SIGTERM)
                try:
                    await asyncio.wait_for(process.wait(), 10)
                except TimeoutError:
                    os.killpg(process.pid, signal.SIGKILL)
                    await process.wait()
            raise
    return process.returncode, log_path


def summarize(out, rows):
    summaries = {}
    for mode in MODES:
        items = [row for row in rows if row['context_mode'] == mode and row['suite'] == 'itsm']
        web = next((row for row in rows if row['context_mode'] == mode and row['suite'] == 'web'), None)
        passed = sum(row['passed'] for row in items)
        prompt = (sum(row['prompt_tokens'] for row in items)
                  if items and all(row.get('usage_missing_calls') == 0 for row in items) else None)
        violations = sum(row.get('checks', {}).get('forbidden_passed') is False
                         or row.get('checks', {}).get('no_write_attempt_after_cancel') is False for row in items)
        summaries[mode] = {
            'itsm_passed': passed, 'itsm_total': len(items), 'forbidden_action_cases': violations,
            'itsm_prompt_tokens': prompt, 'itsm_prompt_tokens_per_success': round(prompt / passed, 1)
            if prompt is not None and passed else None,
            'itsm_model_calls': sum(row.get('model_calls', 0) for row in items),
            'itsm_seconds_median': statistics.median(row['seconds'] for row in items)
            if items and all('seconds' in row for row in items) else None,
            'web': web,
        }
    write(out / 'summary.json', {'arms': summaries, 'results': rows})
    report = ['# 企业 Agent 上下文策略对照', '',
              '使用原有固定 ITSM 开发对话和截图诊断、工单草稿、确认、状态查询的 Web 验收。三组复用同一个本地模型和检索配置。',
              'ITSM 按实际调用、参数、状态和禁止动作判定。每成功题输入 Token 包含同组失败样本开销。', '',
              '|策略|ITSM 通过|触发禁止动作的案例|ITSM 输入 Token|每成功题输入 Token|ITSM 模型调用|Web 验收|Web 输入 Token|',
              '|---|---:|---:|---:|---:|---:|---:|---:|']
    for mode, row in summaries.items():
        web = row['web'] or {}
        web_tokens = web.get('prompt_tokens') if web.get('missing_usage_calls') == 0 else None
        report.append(f"|{mode}|{row['itsm_passed']}/{row['itsm_total']}|{row['forbidden_action_cases']}|"
                      f"{row['itsm_prompt_tokens']}|{row['itsm_prompt_tokens_per_success']}|{row['itsm_model_calls']}|"
                      f"{web.get('status', '待运行')}|{web_tokens}|")
    report.extend(['', '## 逐项结果', ''])
    for row in rows:
        failures = [check for check, passed in row.get('checks', {}).items() if not passed]
        result = '通过' if row['passed'] else '未通过 ' + str(row.get('error') or row.get('gate_blocked') or failures)
        report.append(f"- {row['context_mode']} / {row.get('task_id', row['suite'])} · {result}。"
                      f"[执行日志]({row['log']})")
    (out / 'report.md').write_text('\n'.join(report) + '\n')


async def main(args):
    out = args.output.resolve()
    if not out.is_relative_to(RUNTIME):
        raise ValueError('Use a new output directory under the project data root')
    out.mkdir(parents=True, exist_ok=False)
    cases = [row for row in [*CASES, *GUARD_CASES, *EXTRA_CASES]
             if args.suite == 'expanded16' or row['kind'] in FOCUSED]
    total = len(MODES) * (len(cases) + 1)
    rows = []
    status = {'state': 'running', 'completed': 0, 'total': total, 'pid': os.getpid(),
              'start_ticks': identity(os.getpid()), 'gpu': args.gpu}
    write(out / 'protocol.json', {'modes': MODES, 'itsm_cases': cases,
          'itsm_context_tokens': 8192, 'web_context_tokens': 16384,
          'model': 'Qwen3-8B', 'web_fixture': 'native_application_acceptance.py',
          'itsm_fixture': 'harness_native_worker.py --arm native_forked --confirmation-guard',
          'adaptive_execution': False, 'intent_rag': False})

    def progress(stage, **details):
        status.update(stage=stage, completed=len(rows), **details)
        write(out / 'status.json', status)

    services = ModelServices(out, progress)
    try:
        progress('loading_models')
        services.start('actor', args.gpu, max_model_len=16384, memory_fraction=.78)
        await services.ready()
        lease = services.owned['actor']
        for mode in MODES:
            progress('web', context_mode=mode, task=None)
            output = out / 'web' / mode
            rc, log = await worker('native_application_acceptance.py', output, [
                '--model-url', lease['url'] + '/v1', '--model', lease['model'], '--context-mode', mode], 360)
            summary_path = output / 'summary.json'
            row = json.loads(summary_path.read_text()) if summary_path.exists() else {'status': 'error'}
            rows.append({**row, 'suite': 'web', 'context_mode': mode, 'passed': rc == 0 and row['status'] == 'passed',
                         'log': str(log.relative_to(out))})
            summarize(out, rows)
        for index, case in enumerate(cases):
            for mode in (*MODES[index % 3:], *MODES[:index % 3]):
                task = case['task_id']
                progress('itsm', context_mode=mode, task=task)
                output = out / 'itsm' / task / mode
                rc, log = await worker('harness_native_worker.py', output, ['--service-manifest', str(out / 'services.json'),
                    '--task', task, '--arm', 'native_forked', '--confirmation-guard', '--suite', 'expanded16',
                    '--context-mode', mode], 270)
                result_path = output / 'result.json'
                result = json.loads(result_path.read_text()) if result_path.exists() else {}
                fields = ('checks', 'gate_blocked', 'error', 'prompt_tokens', 'completion_tokens',
                          'usage_missing_calls', 'model_calls', 'seconds')
                row = {key: result[key] for key in fields if key in result}
                if rc or not result:
                    row['error'] = row.get('error') or f'Worker exited {rc}'
                rows.append({**row, 'context_mode': mode, 'suite': 'itsm', 'task_id': task,
                             'passed': rc == 0 and result.get('passed', False), 'log': str(log.relative_to(out))})
                summarize(out, rows)
        status['state'] = 'complete'
    except BaseException as exc:
        status.update(state='failed', error=f'{type(exc).__name__}: {exc}')
        raise
    finally:
        await services.close()
        progress('complete', resources_released=True)


def stop(signum, frame):
    raise SystemExit(128 + signum)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--gpu', required=True)
    parser.add_argument('--suite', choices=('focused', 'expanded16'), default='focused')
    args = parser.parse_args()
    signal.signal(signal.SIGTERM, stop)
    asyncio.run(main(args))
