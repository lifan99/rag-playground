"""第四阶段单进程评测：传输共用，产品/官方任务的提示词和解析分开。"""
from __future__ import annotations

import argparse
import asyncio
from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import importlib
import json
import math
from pathlib import Path
import time
import sys

from rag_app.errors import ServiceError

TASKS = {
    'qa1': ('questions', 'answers', 'quest_answer.txt'),
    'qa2': ('questions', 'answers', 'quest_answer.txt'),
    'qa3': ('questions', 'answers', 'quest_answer.txt'),
    'continuation': ('beginning', 'continuing', 'continue_writing.txt'),
    'correction': ('newsBeginning', 'hallucinatedMod', 'hallu_mod.txt'),
    'summary': ('event', 'summary', 'summary.txt'),
}
BLEU = ('bleu-avg','bleu-1','bleu-2','bleu-3','bleu-4')
METRICS = (*BLEU, 'rouge-L', 'bertScore', 'QA_avg_F1', 'QA_recall', 'length')
BUSINESS = {'success', 'insufficient_evidence', 'needs_clarification'}
ERROR_STATES = {'UPSTREAM_TIMEOUT':'timeout', 'UPSTREAM_AUTH_FAILED':'auth_error',
    'UPSTREAM_RATE_LIMITED':'rate_limited', 'GENERATION_INVALID_OUTPUT':'invalid_output',
    'GENERATION_TRUNCATED':'truncated', 'MODEL_CALL_CANCELLED':'cancelled'}


class EvaluationInputError(ValueError):
    """受控输入错误只含稳定原因码，不带样本正文。"""
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def load_official_tasks(checkout, lock):
    """显式选择的独立官方 checkout；不安装包、不下载模型、不启用 judge。"""
    checkout = Path(checkout).resolve()
    for filename, expected in lock['files'].items():
        path = (checkout/filename).resolve()
        if not path.is_relative_to(checkout) or hashlib.sha256(path.read_bytes()).hexdigest()!=expected:
            raise EvaluationInputError('OFFICIAL_SOURCE_MISMATCH')
    if not lock.get('commit') or not lock['files']:
        raise EvaluationInputError('OFFICIAL_SOURCE_NOT_FROZEN')
    mappings = {'qa1':('quest_answer','QuestAnswer1Doc'),'qa2':('quest_answer','QuestAnswer2Docs'),
                'qa3':('quest_answer','QuestAnswer3Docs'),'continuation':('continue_writing','ContinueWriting'),
                'correction':('hallucinated_modified','HalluModified'),'summary':('summary','Summary')}
    sys.path.insert(0,str(checkout))
    try:
        tasks={}
        for name,(module,cls) in mappings.items():
            loaded=importlib.import_module('src.tasks.'+module)
            if not Path(loaded.__file__).resolve().is_relative_to(checkout):
                raise EvaluationInputError('OFFICIAL_MODULE_CONFLICT')
            tasks[name]=getattr(loaded,cls)(use_quest_eval=False,use_bert_score=False)
        return tasks
    except ImportError:
        raise EvaluationInputError('OFFICIAL_DEPENDENCIES_UNAVAILABLE') from None
    finally:
        sys.path.remove(str(checkout))


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def official_messages(sample, context, templates):
    """字段映射只给官方任务输入，reference 永远不进入提示词。"""
    task = sample['task']
    field, reference, filename = TASKS[task]
    data = sample['data']
    if not isinstance(data.get(field), str) or not isinstance(data.get(reference), str):
        raise EvaluationInputError('TASK_INPUT_INVALID')
    values = {'search_documents': context}
    if task.startswith('qa'):
        values['question'] = data[field]
    elif task == 'continuation':
        values['beginning_text'] = data[field]
    elif task == 'correction':
        if not isinstance(data.get('hallucinatedContinuation'), str):
            raise EvaluationInputError('TASK_INPUT_INVALID')
        values.update(begin=data[field], hallu_continue=data['hallucinatedContinuation'])
    else:
        values['event'] = data[field]
    template = templates[filename]
    if not template.strip():
        raise EvaluationInputError('OFFICIAL_TEMPLATE_MISSING')
    return [{'role':'user', 'content':template.format(**values)}]


async def generate_official(sample, context, templates, gateway, config, deadline):
    if sample['task'] == 'correction' and sample['data']['hallucinatedMod'] == '\",\"msg\":\"request openai failed\"':
        raise EvaluationInputError('OFFICIAL_SOURCE_ERROR_SENTINEL')
    messages = official_messages(sample, context, templates)
    result = await gateway.call(messages, 'text', config, deadline)
    # 原官方 parser 的 response 标签规则；不借用产品的三段 JSON 校验。
    text = result.content.split('<response>')[-1].split('</response>')[0].strip()
    if not text:
        raise ServiceError(502, 'GENERATION_INVALID_OUTPUT', '官方任务未取得非空文本。')
    return {'text':text, 'generation_status':'success', 'call':result.metadata,
            'prompt_hash':digest(messages), 'output_hash':digest(text)}


def error_code(exc):
    # 批处理边界不导出异常原文、完整本地路径、输入或 Key。
    return exc.code if isinstance(exc, (ServiceError, EvaluationInputError)) else type(exc).__name__


def measured(value):
    return type(value) in (int,float) and math.isfinite(value)


def validate_price_snapshot(price):
    """静态配置在批次调用前验证，不能把计价配置错误算成生成失败。"""
    if price is None:
        return
    required = ('provider_id', 'model', 'currency', 'date', 'input_per_million', 'output_per_million')
    if not isinstance(price, dict) or any(name not in price for name in required):
        raise EvaluationInputError('PRICE_SNAPSHOT_INVALID')
    rates = (price['input_per_million'], price['output_per_million'])
    if (any(not measured(rate) or rate < 0 for rate in rates)
            or any(not isinstance(price[key], str) or not price[key] for key in required[:4])):
        raise EvaluationInputError('PRICE_SNAPSHOT_INVALID')


def price_call(call, price):
    """使用批次已验证价格；缓存等规则未核实时保留 unknown。"""
    result = dict(call, cost=None, cost_status='unknown')
    if price is None:
        return result
    rates = (price['input_per_million'], price['output_per_million'])
    usage = call.get('usage')
    matches = all(price[name] == call.get(name) for name in ('provider_id', 'model'))
    if not matches or price.get('billing_rule') != 'simple_input_output' or call.get('usage_status') != 'reported' or not isinstance(usage, dict):
        return result
    counts = (usage.get('input_tokens'), usage.get('output_tokens'))
    if any(type(count) is not int or count < 0 for count in counts):
        return result
    result.update(cost=(counts[0]*rates[0]+counts[1]*rates[1])/1_000_000,
                  cost_status='estimated_from_reported_usage', currency=price['currency'],
                  price_date=price['date'], price_snapshot_hash=digest(price))
    return result


@contextmanager
def observe_metrics(task, states):
    """在官方 None→0 之前观测；函数调用一次，原返回/异常不变。仅顺序 runner 使用。"""
    namespace = task.scoring.__func__.__globals__
    mappings = {'bleu_score':BLEU, 'rougeL_score':('rouge-L',), 'bert_score':('bertScore',)}
    saved = {}

    def wrap(original, names):
        def observed(*args, **kwargs):
            try:
                raw = original(*args, **kwargs)
            except Exception as exc:
                for name in names:
                    states[name].update(status='failed', raw_value=None, error_code=error_code(exc))
                raise
            values = raw if len(names)>1 and isinstance(raw,(list,tuple)) and len(raw)==len(names) else [raw] if len(names)==1 else [None]*len(names)
            for name, value in zip(names, values):
                good = measured(value)
                states[name].update(status='completed' if good else 'failed', raw_value=value if good else None,
                                    error_code=None if good else 'METRIC_RETURN_INVALID')
            return raw
        return observed

    try:
        for function, names in mappings.items():
            if any(states[n]['enabled'] for n in names) and function in namespace:
                saved[function] = namespace[function]
                namespace[function] = wrap(namespace[function], names)
        yield
    finally:
        namespace.update(saved)


def score_sample(task, data):
    flags = {'bertScore':bool(getattr(task,'use_bert_score',False)),
             'QA_avg_F1':bool(getattr(task,'use_quest_eval',False)), 'QA_recall':bool(getattr(task,'use_quest_eval',False))}
    states = {name:{'enabled':flags.get(name,True),'status':'not_run','raw_value':None,'error_code':None} for name in METRICS}
    raw, failure = None, None
    try:
        with observe_metrics(task, states):
            raw = task.scoring(dict(data))
        # length 是官方输出的直接计数，不属于被包装的模型型指标。
        length = raw['metrics']['length']
        if measured(length):
            states['length'].update(status='completed',raw_value=length)
    except Exception as exc:
        failure = error_code(exc)
    for state in states.values():
        if state['enabled'] and state['status']=='not_run':
            state.update(status='failed',error_code='METRIC_OBSERVATION_UNAVAILABLE')
    enabled = [x for x in states.values() if x['enabled']]
    completed = sum(x['status']=='completed' for x in enabled)
    status = 'completed' if completed==len(enabled) and failure is None else 'partial_failed' if completed else 'failed'
    return {'official_result':raw, 'official_valid':raw.get('valid') if isinstance(raw,dict) else None,
            'metrics':states, 'scoring_status':status,'scoring_error':failure}


def aggregate_official(task, results):
    # 沿用官方 evaluator 对空/失败/invalid 的过滤，再交回原 compute_overall。
    valid = [r for r in results if r is not None and r.get('valid')]
    if not valid:
        return {'aggregate_status':'not_run','official_denominator':0,'official_overall':None}
    try:
        overall = task.compute_overall(valid)
        return {'aggregate_status':'completed','official_denominator':len(valid),'official_overall':overall}
    except Exception as exc:
        return {'aggregate_status':'failed','official_denominator':len(valid),'official_overall':None,'error_code':error_code(exc)}


class AttemptLedger:
    def __init__(self, directory, manifest):
        self.root = Path(directory)
        self.root.mkdir(parents=True, exist_ok=True)
        path = self.root/'manifest.json'
        encoded = json.dumps(manifest, ensure_ascii=False, sort_keys=True, indent=2)
        if path.exists():
            if path.read_text()!=encoded:
                raise EvaluationInputError('MANIFEST_CONFLICT')
        else:
            with path.open('x') as stream: stream.write(encoded)
        self.path = self.root/'attempts.jsonl'
        # 两个事件属于一次尝试；started 未完成也必须计入分母，不能自动重发。
        self.records = {}
        if self.path.exists():
            for line in self.path.read_text().splitlines():
                record = json.loads(line)
                self.records[(record['sample_id'], record['attempt_no'])] = record

    def append(self, record):
        with self.path.open('a') as stream:
            stream.write(json.dumps(record,ensure_ascii=False,allow_nan=False)+'\n')
            stream.flush()
        self.records[(record['sample_id'], record['attempt_no'])] = dict(record)


def summarize(plan, records):
    attempted = {x['sample_id'] for x in records}
    first, last = {}, {}
    for r in records:
        first.setdefault(r['sample_id'],r); last[r['sample_id']]=r
    unique_success = lambda rows: sum(r['generation_status']=='success' for r in rows.values())
    metrics={name:{'N_enabled':0,'N_completed':0,'N_failed':0} for name in METRICS}
    for r in records:
        for name,state in r.get('metrics',{}).items():
            metrics[name]['N_enabled']+=int(state['enabled'])
            metrics[name]['N_completed']+=int(state['status']=='completed')
            metrics[name]['N_failed']+=int(state['status']=='failed')
    failed=sum(r['generation_status'] not in BUSINESS for r in records)
    def latency(status):
        values=sorted(r['elapsed_ms'] for r in records
                      if measured(r.get('elapsed_ms')) and (r['generation_status']=='success')==status)
        return {'n':len(values),'p50':values[math.ceil(.5*len(values))-1] if values else None,
                'p95':values[math.ceil(.95*len(values))-1] if values else None}
    known_costs = {}
    for record in records:
        call = record.get('call', {})
        if call.get('cost') is not None:
            currency = call['currency']
            known_costs[currency] = known_costs.get(currency, 0) + call['cost']
    return {'N_planned':len(plan),'N_attempted_unique':len(attempted),'N_attempts_total':len(records),
            'N_success_first':unique_success(first),'N_success_final':unique_success(last),
            'N_official_valid':sum(r.get('official_valid') is True for r in records),
            'attempt_coverage':len(attempted)/len(plan) if plan else None,
            'success_rate_first':unique_success(first)/len(attempted) if attempted else None,
            'success_rate_final':unique_success(last)/len(attempted) if attempted else None,
            'technical_failure_rate':failed/len(records) if records else None,
            'timeout_rate':sum(r['generation_status']=='timeout' for r in records)/len(records) if records else None,
            'generation_states':dict(Counter(r['generation_status'] for r in records)), 'metrics':metrics,
            'latency_success':latency(True),'latency_failure':latency(False),
            'known_cost_by_currency':known_costs,
            'unknown_cost_attempts':sum(r.get('call',{}).get('cost') is None for r in records)}


async def run_plan(manifest, generate, scorers, directory, *, max_attempts, retry_ids=()):
    """生成/评分两种失败分开落账；无自动重试，无隐式真实模型配置。"""
    plan=manifest['samples']
    ids=[x['sample_id'] for x in plan]
    if len(set(ids))!=len(ids) or any(x['task'] not in TASKS for x in plan):
        raise EvaluationInputError('PLAN_ID_OR_TASK_INVALID')
    validate_price_snapshot(manifest.get('price_snapshot'))
    ledger=AttemptLedger(directory,manifest)
    previous=Counter(r['sample_id'] for r in ledger.records.values())
    skipped=[]
    try:
        for sample in plan:
            ident=sample['sample_id']
            if previous[ident] and ident not in retry_ids:
                continue
            if len(ledger.records)>=max_attempts:
                skipped.append({'sample_id':ident,'reason':'not_run_budget'})
                continue
            row={'run_id':manifest['run_id'],'sample_id':ident,'task':sample['task'],
                 'attempt_no':previous[ident]+1,'condition':sample.get('condition','end_to_end'),
                 'manifest_hash':digest(manifest),'input_hash':digest(sample['data']),
                 'started_at':datetime.now(timezone.utc).isoformat(),'scoring_status':'not_run','metrics':{},
                 'generation_status':'outcome_unknown','elapsed_ms':None,
                 'call':{'cost':None,'cost_status':'unknown'}}
            ledger.append({**row,'event':'started'})
            started=time.monotonic()
            try:
                try:
                    generated=await generate(sample)
                    if not isinstance(generated, dict) or generated.get('generation_status') not in BUSINESS:
                        raise EvaluationInputError('GENERATION_RESULT_INVALID')
                    if generated['generation_status']=='success' and not isinstance(generated.get('text'), str):
                        raise EvaluationInputError('GENERATION_RESULT_INVALID')
                    generated['call'] = price_call(generated.get('call', {}), manifest.get('price_snapshot'))
                    row.update(generated)
                except Exception as exc:
                    code=error_code(exc)
                    row.update(generation_status=ERROR_STATES.get(code,'outcome_unknown'),error_code=code,
                               call={'cost':None,'cost_status':'unknown'})
                if row.get('generation_status')=='success' and sample['task'] in scorers:
                    row.update(score_sample(scorers[sample['task']],{**sample['data'],'generated_text':row['text']}))
            except asyncio.CancelledError:
                row.update(generation_status='cancelled',error_code='EVALUATION_CANCELLED',
                           call={'cost':None,'cost_status':'unknown'})
                raise
            finally:
                # 正常结束和取消都追加同一 attempt；不吞掉取消，不覆盖 started。
                row.update(finished_at=datetime.now(timezone.utc).isoformat(),
                           elapsed_ms=round((time.monotonic()-started)*1000,3))
                ledger.append({**row,'event':'finished'})
    finally:
        aggregates={}
        for task,scorer in scorers.items():
            # 首尝试按官方 valid 规则聚合，取消后的摘要也不能留下旧分母。
            results=[r.get('official_result') for r in ledger.records.values() if r['task']==task and r['attempt_no']==1]
            aggregates[task]=aggregate_official(scorer,results)
        summary={**summarize(plan,list(ledger.records.values())),'not_run':skipped,'official_aggregates':aggregates}
        (ledger.root/'summary.json').write_text(json.dumps(summary,ensure_ascii=False,indent=2,allow_nan=False))
    return summary


def main():
    parser=argparse.ArgumentParser(description='离线台账示例，不执行官方指标或真实模型调用。')
    parser.add_argument('--offline-demo',action='store_true',required=True)
    parser.add_argument('--output',type=Path,required=True)
    args=parser.parse_args()
    samples=[{'sample_id':name,'task':name,'data':{TASKS[name][0]:'公开合成输入',TASKS[name][1]:'合成参考'},'condition':'synthetic_contract'} for name in TASKS]
    async def generated(sample):
        return {'generation_status':'success','text':'合成输出，不是正式成绩','call':{'execution_kind':'synthetic','cost':None,'cost_status':'unknown'}}
    manifest={'run_id':'offline-contract-demo/1','official_commit':None,'quality_claim':False,'samples':samples}
    result=asyncio.run(run_plan(manifest,generated,{},args.output,max_attempts=6))
    print(json.dumps(result,ensure_ascii=False))
    return 0


if __name__=='__main__':
    raise SystemExit(main())
