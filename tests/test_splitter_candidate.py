from rag_app.retrieval.index import rebuild
from rag_app.retrieval.search import search as search_index
"""Optional candidate checks; run explicitly in the isolated candidate environment."""
import importlib.util
import os
import unittest
from pathlib import Path
from unittest.mock import patch
from rag_app.retrieval.splitting import RecursivePageSplitter

@unittest.skipUnless(os.environ.get('RAG_TEST_SPLITTER') == '1', 'run explicitly in the isolated splitter environment')
class SplitterTests(unittest.TestCase):

    def test_exact_offsets_repeated_code_tables_chinese_blank_and_budget(self):
        asset = Path(__file__).resolve().parents[1] / 'evaluation/assets/bge-tokenizer.json'
        splitter = RecursivePageSplitter(asset, size=64)
        cases = ['', ' ' * 100, 'Repeated sentence.\n' * 100, 'def f():\n    return 123\n' * 80, 'key | value\nitem | enabled\n' * 60, '中文技术资料。错误码ZX768需要检查；然后重试！' * 100]
        for text in cases:
            with self.subTest(kind=text[:20]):
                first = list(splitter.split(text))
                self.assertEqual(first, list(splitter.split(text)))
                for start, end, piece in first:
                    self.assertEqual(text[start:end], piece)
                    self.assertLessEqual(splitter.length(piece), 64)
                self.assertEqual(len({(start, end) for start, end, _ in first}), len(first))
                self.assertTrue(all((a[1] <= b[0] for a, b in zip(first, first[1:]))))

    def test_modified_tokenizer_is_rejected(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            file = Path(d) / 'wrong.json'
            file.write_text('{}')
            with self.assertRaisesRegex(ValueError, 'hash mismatch'):
                RecursivePageSplitter(file)
if __name__ == '__main__':
    unittest.main()
