"""ID-only retrieval metrics; explicit reference and pinned LlamaIndex backends."""
import argparse
from hashlib import sha256
from importlib.metadata import version
import json
import math
from pathlib import Path
from unittest.mock import patch

from .fixture import load_fixture, require, read_json, FixtureError
from .guard import install_offline_guard
from .fixture import failure_details


def covered(alternative, chunks):
    intervals = sorted((chunk['start'],chunk['end']) for chunk in chunks
                       if all(chunk[key]==alternative[key] for key in ['source_id','revision_id','page_number','page_sha256']))
    cursor = alternative['start']
    for start,end in intervals:
        if start > cursor:
            break
        cursor = max(cursor,end)
        if cursor >= alternative['end']:
            return True
    return False


def score_ranking(ids, gold, groups, catalog, k, backend, library_metrics=None):
    """The metrics boundary validates IDs and truncates once. No silent dedup/fallback."""
    require(type(k) is int and k>0, 'K must be a positive integer')
    require(len(ids)==len(set(ids)) and all(uid in catalog for uid in ids), 'Duplicate or unknown retrieved UID')
    require(bool(gold) and len(gold)==len(set(gold)) and all(uid in catalog for uid in gold), 'Empty/duplicate/unknown gold UID')
    require(bool(groups), 'No required evidence groups')
    selected = ids[:k]
    if backend == 'llamaindex':
        if not selected:
            hit,rr,origin = 0.0,0.0,'project_empty_result_rule'
        else:
            require(library_metrics is not None, 'LlamaIndex backend was not initialized')
            hit = library_metrics[0].compute(expected_ids=gold,retrieved_ids=selected).score
            rr = library_metrics[1].compute(expected_ids=gold,retrieved_ids=selected).score
            origin = 'llamaindex_0.14.25'
    elif backend == 'reference':
        first = next((rank for rank,uid in enumerate(selected,1) if uid in gold),None)
        hit,rr,origin = float(first is not None),(1.0/first if first else 0.0),'reference_not_llamaindex'
    else:
        raise FixtureError('Unknown metric backend')
    chunks = [catalog[uid] for uid in selected]
    count = sum(any(covered(span,chunks) for span in group['alternatives']) for group in groups)
    return {'k':k,'hit_rate':hit,'rr':rr,'needed_span_coverage':count/len(groups),
            'all_required':int(count==len(groups)),'score_origin':origin}


def jsonl(path):
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def validate_run(root):
    """Run records are a separate disk boundary, not trusted because a prior command wrote them."""
    run = read_json(root/'run.json')
    require(run['schema_version']=='rag-offline-run/1' and run['status'] in ['completed','partial'], 'Run did not finish retrieval')
    require(not run['network_attempts'], 'Run attempted network access')
    fixture = load_fixture(root/'fixture')
    require(sha256((root/'fixture/manifest.json').read_bytes()).hexdigest()==run['fixture_manifest_sha256'], 'Run fixture mismatch')
    require(set(run['output_hashes'])=={'questions.jsonl','candidates.jsonl'}, 'Run output hash manifest is incomplete')
    for name,digest in run['output_hashes'].items():
        require(name in ['questions.jsonl','candidates.jsonl'], 'Unknown output name')
        require(sha256((root/name).read_bytes()).hexdigest()==digest, 'Run output hash mismatch')
    questions,candidates = jsonl(root/'questions.jsonl'),jsonl(root/'candidates.jsonl')
    labels = fixture['questions']
    require([q['question_id'] for q in questions]==[q['question_id'] for q in labels], 'Missing/duplicate/reordered run questions')
    ok_count = sum(q['status']=='ok' for q in questions)
    require(run['planned']==run['attempted']==len(labels) and run['ok']==ok_count and run['failed']==len(labels)-ok_count,
            'Run counts disagree with question records')
    require((run['status']=='completed') == (ok_count==len(labels)), 'Run terminal state disagrees with questions')
    grouped = {q['question_id']:[] for q in questions}
    catalog = fixture['chunks']
    for candidate in candidates:
        require(candidate['question_id'] in grouped, 'Unknown candidate question')
        identity = candidate['identity'];uid = identity['chunk_uid']
        require(identity['identity_status']=='recorded' and uid in catalog, 'Candidate identity is not trusted')
        chunk = catalog[uid]
        require(all(identity[key]==chunk[key] for key in ['source_id','revision_id','span_id']), 'Candidate identity differs from fixture')
        require((candidate['document_id'],candidate['page_number'],candidate['page_sha256'],candidate['start_offset'],candidate['end_offset'],candidate['chunk_text'])
                == (chunk['source_id'],chunk['page_number'],chunk['page_sha256'],chunk['start'],chunk['end'],chunk['text']), 'Candidate content/span mismatch')
        require(type(candidate['chunk_id']) is int and candidate['chunk_id']>0 and math.isfinite(candidate['bm25_score']), 'Invalid candidate rank/score')
        require(candidate['span_status']=='verified_stored_offsets', 'Unverified candidate coordinates')
        require(candidate['decision'] in ['selected','duplicate_document_page','insufficient_term_overlap','not_evaluated_after_limit'], 'Unknown candidate decision')
        require((type(candidate['citation_id']) is int and candidate['citation_id']>0) if candidate['decision']=='selected' else candidate['citation_id'] is None,
                'Candidate selection/ordinal mismatch')
        grouped[candidate['question_id']].append(candidate)
    for record,label in zip(questions,labels):
        require(record['run_id']==run['run_id'], 'Question belongs to a different run')
        require(all(record[key]==label[key] for key in ['query','scope_source_ids','expected_kind']), 'Question differs from frozen label')
        require(record['status'] in ['ok','retrieval_failed','invalid_fixture'], 'Unknown question state')
        if record['status']!='ok':
            require(bool(record['error_code']), 'Failure has no error code')
            continue
        require(record['retrieval_status']=='completed' and record['error_code'] is None, 'Trace did not complete')
        rows = grouped[record['question_id']]
        require([c['candidate_rank'] for c in rows]==list(range(1,len(rows)+1)), 'Candidate ranks are not contiguous')
        ids = [c['identity']['chunk_uid'] for c in rows]
        require(ids==record['candidate_uids'] and len(ids)==len(set(ids)), 'Candidate IDs disagree or repeat')
        choices = sorted((c for c in rows if c['decision']=='selected'),key=lambda c:c['citation_id'])
        require([c['citation_id'] for c in choices]==list(range(1,len(choices)+1)), 'Selected ranking is not contiguous')
        require([c['identity']['chunk_uid'] for c in choices]==record['selected_uids'], 'Selected IDs disagree')
    return run,fixture,questions


def evaluate(root,backend):
    network = install_offline_guard()
    root = Path(root).resolve()
    output,summary_path = root/f'metrics-{backend}.jsonl',root/f'summary-{backend}.json'
    require(not output.exists() and not summary_path.exists(), 'Metric outputs already exist; do not overwrite')
    run,fixture,questions = validate_run(root)
    library_metrics,dependency = None,None
    if backend=='llamaindex':
        dependency = version('llama-index-core')
        require(dependency=='0.14.25', 'Expected llama-index-core==0.14.25')
        # urllib3 probes IPv6 with bind(::1, 0) while LlamaIndex imports requests.
        # Avoid that unnecessary capability probe inside this offline worker;
        # the network guard stays active, and socket.has_ipv6 is then restored.
        with patch('socket.has_ipv6',False):
            from llama_index.core.evaluation.retrieval.metrics import HitRate, MRR
        library_metrics = (HitRate(),MRR())
    records = []
    for record,label in zip(questions,fixture['questions']):
        item = {'question_id':record['question_id'],'status':record['status'],'expected_kind':record['expected_kind'],
                'outcome':record['outcome'],'metrics':None,'not_scored_reason':None,'outcome_pass':None}
        if record['status']!='ok':
            item.update(not_scored_reason='execution_failed',error_code=record['error_code'])
        elif label['expected_kind']!='answerable':
            expected = 'needs_clarification' if label['expected_kind']=='clarification' else 'insufficient_evidence'
            item.update(not_scored_reason=label['expected_kind'],outcome_pass=record['outcome']==expected)
        else:
            dimensions = [('candidate@5',record['candidate_uids'],5),('candidate@30',record['candidate_uids'],30),('selected@5',record['selected_uids'],5)]
            item['metrics'] = {name:score_ranking(ids,label['relevant_chunk_uids'],label['required_groups'],fixture['chunks'],k,backend,library_metrics)
                               for name,ids,k in dimensions}
        records.append(item)
    ok = sum(q['status']=='ok' for q in questions)
    answerable = [item for item in records if item['expected_kind']=='answerable']
    complete = ok==len(questions)
    means = None
    if complete:
        means = {dimension:{name:sum(item['metrics'][dimension][name] for item in answerable)/len(answerable)
                            for name in ['hit_rate','rr','needed_span_coverage','all_required']}
                 for dimension in ['candidate@5','candidate@30','selected@5']}
        for values in means.values():
            values['mrr'] = values.pop('rr')
    require(not network,'Metrics attempted network access')
    summary = {'schema_version':'rag-offline-metrics/1','run_id':run['run_id'],'backend':backend,
               'backend_version':dependency,'input_run_sha256':sha256((root/'run.json').read_bytes()).hexdigest(),
               'fixture_manifest_sha256':run['fixture_manifest_sha256'],
               'metric_code_sha256':sha256(Path(__file__).read_bytes()).hexdigest(),'python':__import__('sys').version.split()[0],
               'status':'complete' if complete else 'partial','planned':len(fixture['questions']),
               'attempted':run['attempted'],'ok':ok,'failed':len(questions)-ok,'answerable_denominator':len(answerable),
               'answerable_ok':sum(item['status']=='ok' for item in answerable),'means':means,
               'unscored':{kind:sum(item['expected_kind']==kind for item in records) for kind in ['out_of_corpus','clarification']},
               'outcome_checks_passed':sum(item['outcome_pass'] is True for item in records),
               'network_attempts':network,'generated_answer_scores':None,'diagnostic_not_heldout':True}
    with output.open('x') as stream:
        for item in records:
            stream.write(json.dumps(item,ensure_ascii=False,allow_nan=False)+'\n')
    with summary_path.open('x') as stream:
        stream.write(json.dumps(summary,ensure_ascii=False,indent=2))
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run',type=Path,required=True)
    parser.add_argument('--backend',choices=['reference','llamaindex'],required=True)
    args = parser.parse_args()
    try:
        result = evaluate(args.run,args.backend)
    except Exception as exc:
        # CLI owns failure reporting; no fallback backend and no zero score on bad input.
        print(json.dumps({'status':'failed',**failure_details(exc),'backend':args.backend}))
        return 1
    print(json.dumps(result))
    return 0 if result['status']=='complete' else 1


if __name__=='__main__':
    raise SystemExit(main())
