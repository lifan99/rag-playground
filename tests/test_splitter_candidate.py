"""Optional candidate checks; run explicitly in the isolated candidate environment."""
import os
import tempfile
import unittest
from pathlib import Path

from rag_app.documents.evidence import canonical_json, decode_profile, make_chunking_id, make_revision, text_sha256
from rag_app.errors import ServiceError
from rag_app.retrieval.splitting import RecursivePageSplitter, candidate_spec, local_token_splitter


class SplitterProfileTests(unittest.TestCase):
    def test_new_splitter_keeps_old_evidence_readable_and_has_a_distinct_identity(self):
        source = text_sha256('example')
        parser = {'library': 'synthetic'}
        manifest = [[1, source]]
        revision = make_revision('sample', source, parser, manifest)
        row = dict(document_id='sample', evidence_document_id='sample', revision_id=revision,
                   identity_version=1, source_sha256=source, parser_spec_json=canonical_json(parser),
                   page_manifest_json=canonical_json(manifest))
        original = {**candidate_spec(), 'algorithm': 'recursive-page-token/1'}
        self.assertEqual(candidate_spec()['algorithm'], 'recursive-page-token/2')
        self.assertNotEqual(make_chunking_id(original), make_chunking_id(candidate_spec()))
        for spec in (original, candidate_spec()):
            profile = decode_profile(dict(row, chunking_spec_json=canonical_json(spec)))
            self.assertEqual((profile.status, profile.revision_id, profile.chunking_id),
                             ('recorded', revision, make_chunking_id(spec)))
        for change in ({'algorithm': 'recursive-page-token/3'}, {'tokenizer_sha256': 'unknown'}):
            invalid = decode_profile(dict(row, chunking_spec_json=canonical_json({**original, **change})))
            self.assertEqual(invalid.reason, 'invalid_chunking_spec')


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

    def test_nonempty_zero_token_fragments_are_never_repeated_at_a_boundary(self):
        splitter = local_token_splitter()
        for sep in (' ', '  ', '   ', '  \t', '\n' * 4, '\u3000' * 3):
            with self.subTest(separator=repr(sep)):
                text = '甲' * 128 + sep + '乙' * 129
                pieces = list(splitter.split(text))
                self.assertEqual(''.join(splitter.splitter.split_text(text)), text)
                self.assertEqual(''.join(p for _, _, p in pieces), text)
                cursor = 0
                for start, end, piece in pieces:
                    self.assertGreaterEqual(start, cursor)
                    self.assertFalse(text[cursor:start].strip())
                    self.assertEqual(text[start:end], piece)
                    self.assertLessEqual(splitter.length(piece), 256)
                    cursor = end
                self.assertFalse(text[cursor:].strip())

    def test_explicit_model_directory_does_not_fall_back_to_another_tokenizer(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / 'tokenizer.json'
            with self.assertRaises(ServiceError) as error:
                local_token_splitter(directory)
            self.assertEqual(error.exception.code, 'SPLITTER_TOKENIZER_UNAVAILABLE')
            target.write_bytes(b'{}')
            with self.assertRaises(ServiceError) as error:
                local_token_splitter(directory)
            self.assertEqual(error.exception.code, 'SPLITTER_TOKENIZER_INVALID')
            asset = Path(__file__).resolve().parents[1] / 'evaluation/assets/bge-tokenizer.json'
            target.write_bytes(asset.read_bytes())
            self.assertEqual(local_token_splitter(directory).spec, candidate_spec())

    def test_modified_tokenizer_is_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            file = Path(d) / 'wrong.json'
            file.write_text('{}')
            with self.assertRaisesRegex(ValueError, 'hash mismatch'):
                RecursivePageSplitter(file)
if __name__ == '__main__':
    unittest.main()
