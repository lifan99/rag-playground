"""Real Milvus Lite write/filter/reopen/delete parity against NumPy exact."""
import argparse,json,resource,tempfile,time
from pathlib import Path

def main():
    p=argparse.ArgumentParser();p.add_argument('--out',type=Path,required=True);p.add_argument('--artifact',type=Path);a=p.parse_args()
    from .guard import install_offline_guard
    network=install_offline_guard()
    import numpy as np
    from rag_app.milvus_adapter import MilvusAdapter
    from rag_app.vectors import exact_search
    start=time.perf_counter();rng=np.random.default_rng(711)
    if a.artifact:
        matrix=np.load(a.artifact/'vectors.npy',allow_pickle=False);ids=json.loads((a.artifact/'ids.json').read_text());manifest=json.loads((a.artifact/'manifest.json').read_text())
        generation=manifest['generation_id'];spec=manifest['embedding_spec_sha256']
    else:
        matrix=rng.normal(size=(40,512)).astype(np.float32);matrix/=np.linalg.norm(matrix,axis=1,keepdims=True)
        matrix[1]=matrix[0]
        ids=[{'chunk_id':i+1,'document_id':'allowed' if i%2 else 'excluded'} for i in range(40)]
        generation='a'*32;spec='synthetic'
    documents={r['document_id'] for r in ids};checks=[]
    with tempfile.TemporaryDirectory(prefix='milvus-contract-') as folder:
        path=Path(folder)/'comparison.db';adapter=MilvusAdapter(path,generation,spec)
        try:adapter.build(ids,matrix)
        finally:adapter.close()
        adapter=MilvusAdapter(path,generation,spec)
        try:
            for allowed in [documents,{sorted(documents)[0]},set()]:
                for query in (matrix[:1],matrix[-1:]):
                    expected=exact_search(matrix,ids,query,allowed,7);actual=adapter.search(query,allowed,7)
                    assert [i for i,_ in expected]==[i for i,_ in actual],(expected,actual)
                    assert np.allclose([s for _,s in expected],[s for _,s in actual],atol=2e-6)
                    checks.append({'scope_size':len(allowed),'hits':len(actual),'ids_equal':True})
            deleted=sorted(documents)[0];adapter.delete(deleted)
        finally:adapter.close()
        adapter=MilvusAdapter(path,generation,spec)
        try:
            assert adapter.search(matrix[:1],{deleted},30)==[]
            actual=adapter.search(matrix[:1],documents,7);expected=exact_search(matrix,ids,matrix[:1],documents-{deleted},7)
            assert [i for i,_ in actual]==[i for i,_ in expected]
        finally:adapter.close()
    report={'checks':checks,'delete_persisted':True,'input_rows':len(ids),'actual_local_milvus':True,'network_attempts':network,
            'elapsed_s':time.perf_counter()-start,'process_peak_rss_kib':resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
            'child_peak_rss_kib':resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss,
            'rss_scope':'Separate Python parent and waited Milvus child high-water marks; sum is conservative, not simultaneous observed peak',
            'reopen_scope':'Each close explicitly stops the owned local server; next client reopens disk persistence'}
    a.out.write_text(json.dumps(report,indent=2));assert not network;print(json.dumps(report));return 0

if __name__=='__main__':raise SystemExit(main())
