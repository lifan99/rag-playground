"""Controlled retrieval comparisons; no network, models or judge. All attempts retained."""
import argparse
import json
import resource
import tempfile
import time
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch
from uuid import UUID
from .guard import install_offline_guard
from .fixture import load_fixture,require
from .metrics import covered
from rag_app.core import Store
from rag_app.evidence import make_revision,text_sha256
from rag_app.splitting import RecursivePageSplitter


def load(root):
    manifest=json.loads((root/'manifest.json').read_text())
    for name,digest in manifest['files'].items():
        require(sha256((root/name).read_bytes()).hexdigest()==digest,'Fixture hash mismatch')
    if manifest['schema_version']=='sqlite-technical-diagnostic/1':
        return load_fixture(root)
    require(manifest['schema_version']=='sqlite-longpage-diagnostic/1','Invalid fixture schema')
    pages={};docs={}
    for d in manifest['documents']:
        stored=json.loads((root/d['pages']).read_text());docs[d['source_id']]=d
        pm=[[n,text_sha256(t)] for n,t in stored]
        require(pm==d['page_manifest'],'Page manifest mismatch')
        require(make_revision(d['source_id'],d['pdf_sha256'],d['parser_spec'],pm)==d['revision_id'],'Revision mismatch')
        pages.update({(d['source_id'],n):t for n,t in stored})
    questions=json.loads((root/'questions.json').read_text())
    require(len(questions)==16,'Missing questions')
    for q in questions:
        for g in q['required_groups']:
            for s in g['alternatives']:
                require(pages[(s['source_id'],s['page_number'])][s['start']:s['end']]==s['quote'],'Span quote mismatch')
                require(s['revision_id']==docs[s['source_id']]['revision_id'],'Span revision mismatch')
    return {'root':root,'manifest':manifest,'questions':questions,'documents':docs,'pages':pages}


def score(candidates,groups):
    chunks=[{'source_id':c['document_id'],'revision_id':c['identity']['revision_id'],
             'page_number':c['page_number'],'page_sha256':c['page_sha256'],
             'start':c['start_offset'],'end':c['end_offset']} for c in candidates]
    hits=[any(covered(a,chunks) for a in g['alternatives']) for g in groups]
    return {'groups':len(hits),'covered':sum(hits),'coverage':sum(hits)/len(hits),'all_required':all(hits)}


def provided_candidates(result,selected):
    """Account only for text actually returned by /search's business response.

    The current contract returns the whole chunk. A prefix-only quote is also
    measurable without string searching; other rewrites fail instead of guessing.
    """
    by_id={c['citation_id']:c for c in selected};provided=[]
    for citation in result['citations']:
        c=by_id[citation['citation_id']];quote=citation['quote']
        require(bool(quote) and c['chunk_text'].startswith(quote),'Returned quote is not a verifiable source prefix')
        require((citation['document_id'],citation['page_number'])==(c['document_id'],c['page_number']),'Returned citation source mismatch')
        provided.append({**c,'chunk_text':quote,'end_offset':c['start_offset']+len(quote)})
    return provided


def execute(out):
    network=install_offline_guard();base=Path(__file__).parent
    protocol=json.loads((base/'phase-two-protocol.json').read_text())
    out.mkdir(exist_ok=False)
    provenance={'protocol_sha256':sha256((base/'phase-two-protocol.json').read_bytes()).hexdigest(),
                'code_sha256':{str(p.relative_to(base.parent)):sha256(p.read_bytes()).hexdigest()
                               for folder in ['rag_app','evaluation'] for p in sorted((base.parent/folder).glob('*.py'))},
                'fixture_hashes':{},'network_attempts':network,'diagnostic_not_heldout':True,
                'generation':None,'judge':None,'records':[]}
    splitter=None
    for dataset in protocol['datasets']:
        fixture=load(base/'fixtures'/dataset)
        provenance['fixture_hashes'][dataset]=sha256((fixture['root']/'manifest.json').read_bytes()).hexdigest()
        for config in protocol['configs']:
            run={'dataset':dataset,**config,'status':'running','planned':16,'attempted':0,'ok':0,'failed':0}
            records=[];start=time.perf_counter()
            try:
                with tempfile.TemporaryDirectory(prefix='rag-compare-') as directory:
                    store=Store(Path(directory),lexical=config['lexical'],selection=config['selection']);store.initialize()
                    for d in fixture['manifest']['documents']:
                        with patch('rag_app.core.uuid4',return_value=UUID(d['source_id'])):
                            store.ingest((fixture['root']/d['pdf']).read_bytes(),d['pdf'])
                    if config['splitter']=='recursive256/0' and splitter is None:
                        with patch('socket.has_ipv6',False):
                            splitter=RecursivePageSplitter(base/'assets/bge-tokenizer.json')
                    generation=store.build_index(splitter=splitter if config['splitter']=='recursive256/0' else None)
                    manifest=store.verify_index(generation);store.publish_index(generation)
                    run['chunk_count']=manifest['chunk_count'];run['generation_manifest']=manifest
                    with store.connection() as c:
                        inventory=[dict(r) for r in c.execute('SELECT * FROM chunks ORDER BY chunk_id')]
                    run['inventory_sha256']=sha256(json.dumps(inventory,sort_keys=True).encode()).hexdigest()
                    lengths=[splitter.length(r['text']) for r in inventory] if splitter and config['splitter']=='recursive256/0' else None
                    run['candidate_token_lengths']=lengths
                    for q in fixture['questions']:
                        run['attempted']+=1;trace={};r={'question_id':q['question_id'],'query':q['query'],'status':'running'}
                        try:
                            before=time.perf_counter();result=store.search(q['query'],q['scope_source_ids'],trace=trace)
                            candidates=trace['candidates'];selected=[x for x in candidates if x['decision']=='selected']
                            provided=provided_candidates(result,selected)
                            require(all(x['identity']['identity_status']=='recorded' for x in candidates),'Untrusted identities')
                            for candidate in candidates:
                                page=fixture['pages'][(candidate['document_id'],candidate['page_number'])]
                                require(page[candidate['start_offset']:candidate['end_offset']]==candidate['chunk_text'],'Candidate span mismatch')
                            r.update(status='ok',outcome=result['outcome'],latency_ms=(time.perf_counter()-before)*1000,
                                     candidates=candidates,selected_uids=[x['identity']['chunk_uid'] for x in selected],
                                     returned_citations=result['citations'],
                                     provided_spans=[{'document_id':x['document_id'],'page_number':x['page_number'],
                                                      'start':x['start_offset'],'end':x['end_offset'],'quote':x['chunk_text']} for x in provided],
                                     index_generation=trace.get('index_generation'),index_epoch=trace.get('index_epoch'))
                            if q['expected_kind']=='answerable':
                                r['metrics']={name:score(items,q['required_groups']) for name,items in [('candidate@5',candidates[:5]),('candidate@30',candidates),('selected@5',selected),('returned_quote@5',provided)]}
                            else:
                                r['outcome_pass']=result['outcome']==('needs_clarification' if q['expected_kind']=='clarification' else 'insufficient_evidence')
                            run['ok']+=1
                        except Exception as exc:
                            r.update(status='failed',error_code=getattr(exc,'code',type(exc).__name__));run['failed']+=1
                        records.append(r)
                    run['status']='complete' if not run['failed'] else 'partial'
            except Exception as exc:
                run.update(status='setup_failed',error_code=getattr(exc,'code',type(exc).__name__))
                # Preserve every intended question, including those never attempted.
                existing={r['question_id'] for r in records}
                records.extend({'question_id':q['question_id'],'query':q['query'],'status':'not_attempted','error_code':run['error_code']} for q in fixture['questions'] if q['question_id'] not in existing)
            run['elapsed_s']=time.perf_counter()-start;run['process_peak_rss_kib']=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
            answerable=[r for r in records if r.get('metrics')]
            run['answerable_expected']=12;run['answerable_scored']=len(answerable)
            run['mean_selected_span_coverage']=sum(r['metrics']['selected@5']['coverage'] for r in answerable)/12 if len(answerable)==12 else None
            run['all_required_selected']=sum(r['metrics']['selected@5']['all_required'] for r in answerable)
            run['mean_returned_quote_coverage']=sum(r['metrics']['returned_quote@5']['coverage'] for r in answerable)/12 if len(answerable)==12 else None
            run['returned_quote_equals_selected_span']=all(r['metrics']['returned_quote@5']==r['metrics']['selected@5'] for r in answerable)
            path=out/(dataset+'--'+config['name']+'.json')
            path.write_text(json.dumps({'run':run,'questions':records},ensure_ascii=False,indent=2))
            provenance['records'].append({**run,'output':path.name,'sha256':sha256(path.read_bytes()).hexdigest()})
    require(not network,'Offline comparison attempted network access')
    (out/'comparison.json').write_text(json.dumps(provenance,ensure_ascii=False,indent=2))
    print(json.dumps([{k:r.get(k) for k in ['dataset','name','status','attempted','ok','failed','chunk_count','mean_selected_span_coverage','all_required_selected','error_code']} for r in provenance['records']],indent=2))
    return all(r['status']=='complete' for r in provenance['records'])


if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('--out',type=Path,required=True)
    raise SystemExit(0 if execute(p.parse_args().out) else 1)
