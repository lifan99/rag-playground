"""One public-only configuration per process; development/holdout explicit."""
import argparse,json,os,resource,tempfile,time,shutil
from pathlib import Path
from hashlib import sha256
from uuid import UUID
from unittest.mock import patch

FIXTURE=Path(__file__).parent/'fixtures/phase_three'
CONFIGS={
 'fixed-lexical':{'cut':'900/120','mode':'lexical'},
 'fixed-dense':{'cut':'900/120','mode':'dense'},
 'fixed-hybrid':{'cut':'900/120','mode':'hybrid'},
 'token-lexical':{'cut':'recursive256/0','mode':'lexical'},
 'token-dense':{'cut':'recursive256/0','mode':'dense'},
 'token-hybrid':{'cut':'recursive256/0','mode':'hybrid'},
 'token-lexical-gate':{'cut':'recursive256/0','mode':'lexical','lexical_gate':True},
 'token-hybrid-noinstruction':{'cut':'recursive256/0','mode':'hybrid','query_instruction':''},
}

def validate_fixture():
    frozen=json.loads((FIXTURE/'data-freeze.json').read_text())
    for name,digest in frozen['files'].items():
        assert sha256((FIXTURE/name).read_bytes()).hexdigest()==digest,name
    return frozen

def populate(store):
    from rag_app.processing import ParsedPDF
    from rag_app.evidence import make_parser_spec
    data=json.loads((FIXTURE/'pages.json').read_text());selected={p['page_number']:p['text'] for p in data['pages']}
    # Explicit evaluation-only page mask preserves physical numbering and source
    # identity. Unselected pages are empty, not renumbered/retypeset PDF pages.
    pages=[(n,selected.get(n,'')) for n in range(1,162)]
    parser={**make_parser_spec(),'evaluation_page_mask':data['selected_physical_pages'],'masked_page_text':''}
    parsed=ParsedPDF(pages,'\n\n'.join(t for _,t in pages).strip(),'Python 3.12.11 Tutorial','Python Software Foundation',parser)
    with patch('rag_app.core.parse_pdf',return_value=parsed),patch('rag_app.core.uuid4',return_value=UUID('13121100-0000-4000-8000-000000000001')):
        ident=store.ingest((FIXTURE/'python-3.12.11-tutorial.pdf').read_bytes(),'python-3.12.11-tutorial.pdf')['document_id']
    return ident,selected

def metric(spans,gold):
    if not gold:return None
    amounts=[]
    for target in gold:
        pieces=sorted((max(target['start'],s['start_offset']),min(target['end'],s['end_offset'])) for s in spans if s['page_number']==target['page_number'] and s['start_offset']<target['end'] and target['start']<s['end_offset'])
        total=0;end=target['start']
        for a,b in pieces:
            total+=max(0,b-max(end,a));end=max(end,b)
        amounts.append(total/(target['end']-target['start']))
    return {'span_character_coverage':sum(amounts)/len(amounts),'all_required':all(x==1 for x in amounts),'per_required_span':amounts}

def code_hashes():
    root=Path(__file__).parents[1]
    return {str(p.relative_to(root)):sha256(p.read_bytes()).hexdigest() for folder in ('rag_app','evaluation') for p in sorted((root/folder).glob('*.py'))}

def main():
    p=argparse.ArgumentParser();p.add_argument('--model-dir',type=Path,required=True);p.add_argument('--config',choices=CONFIGS,required=True)
    p.add_argument('--split',choices=['development','holdout'],required=True);p.add_argument('--out',type=Path,required=True);p.add_argument('--seal',type=Path)
    p.add_argument('--export-artifact',type=Path);a=p.parse_args()
    validate_fixture()
    if a.split=='holdout':
        if not a.seal:p.error('Holdout requires a pre-result code/config seal')
        seal=json.loads(a.seal.read_text());assert seal['code_sha256']==code_hashes();assert seal['configs']==CONFIGS
        assert seal['data_freeze_sha256']==sha256((FIXTURE/'data-freeze.json').read_bytes()).hexdigest()
    if a.out.exists():raise SystemExit('Do not overwrite evaluation history')
    os.environ.update(HF_HUB_OFFLINE='1',TRANSFORMERS_OFFLINE='1',HF_HUB_DISABLE_TELEMETRY='1',TOKENIZERS_PARALLELISM='false')
    from .guard import install_offline_guard
    network=install_offline_guard()
    from rag_app.embedding import BGEEmbedder,EmbeddingSpec
    from rag_app.core import Store
    from rag_app.hybrid import HybridRetriever
    from rag_app import vectors
    from rag_app.splitting import RecursivePageSplitter
    config=CONFIGS[a.config];start=time.perf_counter()
    questions=json.loads((FIXTURE/(a.split+'.json')).read_text())
    report={'configuration':a.config,'config':config,'split':a.split,'label_status':'AI draft, pending human','records':[],
            'code_sha256':code_hashes(),'holdout_seal_sha256':sha256(a.seal.read_bytes()).hexdigest() if a.seal else None}
    try:
        with patch('socket.has_ipv6',False):
            encoder=BGEEmbedder(a.model_dir,spec=EmbeddingSpec(**({'query_instruction':config['query_instruction']} if 'query_instruction' in config else {})))
            splitter=RecursivePageSplitter(a.model_dir/'tokenizer.json') if config['cut']=='recursive256/0' else None
        report['model_load_s']=time.perf_counter()-start;report['embedding_spec_sha256']=encoder.fingerprint
        with tempfile.TemporaryDirectory(prefix='phase-three-public-') as folder:
            store=Store(Path(folder));store.initialize();ident,pages=populate(store)
            generation=store.build_index(splitter=splitter)
            with store.connection() as c:
                texts=[r[0] for r in c.execute('SELECT text FROM generation_chunks WHERE generation_id=? ORDER BY chunk_id',(generation,))]
            lengths=[encoder.token_count(t) for t in texts]
            report['chunk_count']=len(texts);report['embedding_input_tokens']={'maximum':max(lengths),'over_512':sum(n>512 for n in lengths),'all':lengths}
            if config['mode']!='lexical':
                before=time.perf_counter();built=vectors.build_vectors(store,generation,encoder)
                report['document_encoding_and_artifact_s']=time.perf_counter()-before;report['cache']=built['cache']
            store.verify_index(generation);store.publish_index(generation)
            if a.export_artifact and config['mode']!='lexical':shutil.copytree(vectors.directory(store,generation),a.export_artifact)
            store.retriever=HybridRetriever(encoder,mode=config['mode'],lexical_gate=config.get('lexical_gate',False))
            for q in questions:
                record={'id':q['id'],'query':q['question'],'answerable':q['answerable']};trace={}
                before=time.perf_counter()
                try:
                    result=store.search(q['question'],[ident],trace=trace)
                    assert len(result['citations'])==len(trace['provided_spans'])<=5
                    for citation,span in zip(result['citations'],trace['provided_spans']):
                        assert citation['quote']==pages[span['page_number']][span['start_offset']:span['end_offset']]
                    assert all(c['identity']['identity_status']=='recorded' for c in trace['candidates'])
                    record.update(status='ok',result=result,trace=trace,latency_ms=(time.perf_counter()-before)*1000,
                        returned_quote=metric(trace['provided_spans'],q['gold']),candidate_union=metric(trace['candidates'],q['gold']),
                        no_answer_false_evidence=bool(result['citations']) if not q['answerable'] else None)
                except Exception as error:
                    record.update(status='failed',error_code=getattr(error,'code',type(error).__name__),error=str(error))
                report['records'].append(record)
    except Exception as error:
        report.update(setup_status='failed',error_code=getattr(error,'code',type(error).__name__),error=str(error))
        done={r['id'] for r in report['records']}
        report['records'].extend({'id':q['id'],'status':'not_attempted','error_code':report['error_code']} for q in questions if q['id'] not in done)
    report.update(elapsed_s=time.perf_counter()-start,process_peak_rss_kib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
                  rss_scope='fresh independent Python process for this one configuration',network_attempts=network)
    scored=[r for r in report['records'] if r.get('returned_quote')]
    report['summary']={'planned':len(questions),'ok':sum(r['status']=='ok' for r in report['records']),'failed':sum(r['status']=='failed' for r in report['records']),
       'not_attempted':sum(r['status']=='not_attempted' for r in report['records']),'answerable_denominator':sum(q['answerable'] for q in questions),
       'answerable_scored':len(scored),'mean_returned_quote_coverage':sum(r['returned_quote']['span_character_coverage'] for r in scored)/len(scored) if scored else None,
       'all_required':sum(r['returned_quote']['all_required'] for r in scored),'no_answer_false_evidence':sum(r.get('no_answer_false_evidence') is True for r in report['records'])}
    a.out.parent.mkdir(parents=True,exist_ok=True);a.out.write_text(json.dumps(report,ensure_ascii=False,indent=2))
    print(json.dumps({'configuration':a.config,'split':a.split,**report['summary'],'error_code':report.get('error_code')}))
    return 0 if not network and not report['summary']['failed'] and not report['summary']['not_attempted'] else 1

if __name__=='__main__':raise SystemExit(main())
