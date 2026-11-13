"""Actual approved BGE weights, offline. Run explicitly with --model-dir."""
import argparse,json,os,resource,time,unittest,tempfile
from pathlib import Path
from unittest.mock import patch

def main():
    parser=argparse.ArgumentParser();parser.add_argument('--model-dir',type=Path,required=True);parser.add_argument('--out',type=Path,required=True)
    args=parser.parse_args()
    os.environ.update(HF_HUB_OFFLINE='1',TRANSFORMERS_OFFLINE='1',HF_HUB_DISABLE_TELEMETRY='1',TOKENIZERS_PARALLELISM='false')
    from .guard import install_offline_guard
    network=install_offline_guard()
    from rag_app.embedding import BGEEmbedder,EmbeddingSpec,validate_vectors
    from rag_app.errors import ServiceError
    import numpy as np
    import torch
    start=time.perf_counter()
    with patch('socket.has_ipv6',False):encoder=BGEEmbedder(args.model_dir)
    report={'load_s':time.perf_counter()-start,'contract':encoder.contract,'fingerprint':encoder.fingerprint}
    class ActualBGE(unittest.TestCase):
        def test_sentence_transformers_equals_direct_transformers_cls_l2(self):
            texts=['数据库事务失败如何恢复？','Python ExceptionGroup except*','中文接口 C++ --cache 3.12.11']
            for role in ('document','query'):
                actual,counts=encoder.encode(texts,role)
                inputs,_=encoder.prepare(texts,role)
                encoded=encoder.model.tokenizer(inputs,padding=True,truncation=False,return_tensors='pt')
                with torch.inference_mode():
                    last=encoder.model[0].auto_model(**encoded).last_hidden_state[:,0]
                    expected=torch.nn.functional.normalize(last,p=2,dim=1).numpy()
                delta=float(np.max(np.abs(expected-actual)))
                report[role+'_reference_max_abs_error']=delta
                self.assertTrue(np.allclose(actual,expected,atol=2e-6,rtol=2e-5));self.assertEqual(counts,encoded['attention_mask'].sum(1).tolist())
        def test_bounded_batch_count_alignment(self):
            before=encoder.calls;texts=['测试编号 '+str(i) for i in range(9)]
            result,counts=encoder.encode(texts,'document')
            self.assertEqual(encoder.calls-before,2);self.assertEqual(result.shape,(9,512));self.assertEqual(len(counts),9)
            for i in (0,8):self.assertTrue(np.allclose(result[i],encoder.encode([texts[i]],'document')[0][0],atol=2e-6))
        def test_full_512_budget_and_query_instruction_no_silent_truncation(self):
            text='中'*510
            self.assertEqual(encoder.prepare([text],'document')[1],[512])
            result,_=encoder.encode([text],'document');validate_vectors(result,1)
            for role,value in [('document',text+'中'),('query',text)]:
                before=encoder.calls
                with self.assertRaises(ServiceError) as e:encoder.encode([value],role)
                self.assertEqual(e.exception.code,'EMBEDDING_INPUT_TOO_LONG');self.assertEqual(before,encoder.calls)
            report['document_boundary_tokens']=512;report['query_prefix_tokens']=encoder.token_count(encoder.complete_input('中','query'))-encoder.token_count('中')
        def test_empty_batch_and_invalid_role(self):
            self.assertEqual(encoder.encode([],'document')[0].shape,(0,512))
            with self.assertRaises(ValueError):encoder.encode(['x'],'unknown')
        def test_nonfinite_zero_and_count_rejected(self):
            for matrix in [np.zeros((1,512),dtype=np.float32),np.full((1,512),np.nan,dtype=np.float32),np.ones((2,512),dtype=np.float32)]:
                with self.assertRaises(ServiceError):validate_vectors(matrix,1)
        def test_900_120_chinese_generation_fails_without_changing_old_index(self):
            from rag_app.core import Store
            from rag_app.processing import ParsedPDF
            from rag_app import vectors
            from rag_app.splitting import RecursivePageSplitter
            from tests.fixtures import pdf_bytes
            text='中文技术资料数据库恢复。'*80
            parsed=ParsedPDF([(1,text)],text,'Synthetic Chinese fixture',None,{'library':'synthetic-test','version':'1'})
            with tempfile.TemporaryDirectory(prefix='bge-budget-') as folder:
                store=Store(Path(folder));store.initialize()
                with patch('rag_app.core.parse_pdf',return_value=parsed):ident=store.ingest(pdf_bytes(['synthetic']),'synthetic.pdf')['document_id']
                store.index(ident);old=store.index_generation_status()['active_generation'];before=store.search('数据库')
                staged=store.build_index()
                with self.assertRaises(ServiceError) as error:vectors.build_vectors(store,staged,encoder)
                self.assertEqual(error.exception.code,'EMBEDDING_INPUT_TOO_LONG')
                self.assertEqual(store.index_generation_status()['active_generation'],old);self.assertEqual(store.search('数据库'),before)
                with patch('socket.has_ipv6',False):splitter=RecursivePageSplitter(args.model_dir/'tokenizer.json')
                candidate=store.build_index(splitter=splitter);built=vectors.build_vectors(store,candidate,encoder)
                self.assertLessEqual(max(built['manifest']['token_counts']),258)
                store.verify_index(candidate);store.publish_index(candidate)
                self.assertEqual(store.page(ident,1)['text'],text)
                report['chinese_900_120_failure']='EMBEDDING_INPUT_TOO_LONG';report['explicit_token_candidate_chunks']=built['manifest']['shape'][0]
    result=unittest.TextTestRunner(verbosity=2).run(unittest.defaultTestLoader.loadTestsFromTestCase(ActualBGE))
    report.update(tests=result.testsRun,skipped=len(result.skipped),failures=len(result.failures),errors=len(result.errors),network_attempts=network,
                  process_peak_rss_kib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,elapsed_s=time.perf_counter()-start)
    args.out.write_text(json.dumps(report,ensure_ascii=False,indent=2))
    return 0 if result.wasSuccessful() and not network else 1

if __name__=='__main__':raise SystemExit(main())
