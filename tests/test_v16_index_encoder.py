"""Focused contract checks using temporary manifests and model-free doubles."""
from dataclasses import replace
import importlib.util
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from rag_app.errors import ServiceError
from rag_app.retrieval.embedding import BGEEmbedder, EmbeddingSpec, QUERY_PREFIX
from rag_app.retrieval.splitting import RecursivePageSplitter


class EncoderReadabilityTests(unittest.TestCase):
    def test_equal_numeric_contract_reaches_unchanged_manifest_boundary(self):
        # The previous tuple comparison accepted equal numeric values, not only ints.
        spec = replace(EmbeddingSpec(), dimension=512.0, max_length=512.0)
        with tempfile.TemporaryDirectory(prefix='rag-v16-contract-') as folder:
            with self.assertRaises(ServiceError) as failure:
                BGEEmbedder(Path(folder), spec=spec)
        self.assertEqual(failure.exception.code, 'MODEL_MANIFEST_INVALID')

    def test_unsupported_contract_fields_fail_before_manifest_or_model_loading(self):
        changes = {
            'model_id': 'different', 'revision': 'different',
            'tokenizer_revision': 'different', 'pooling': 'mean',
            'normalize': 'none', 'dtype': 'float64', 'dimension': 256,
            'max_length': 256, 'document_prefix': 'prefix',
        }
        with tempfile.TemporaryDirectory(prefix='rag-v16-contract-') as folder:
            for field, value in changes.items():
                with self.subTest(field=field), self.assertRaisesRegex(ValueError, 'Unsupported BGE encoding contract'):
                    BGEEmbedder(Path(folder), spec=replace(EmbeddingSpec(), **{field: value}))

    def test_complete_input_budget_includes_query_prefix_and_special_tokens(self):
        encoder = BGEEmbedder.__new__(BGEEmbedder)
        encoder.spec = EmbeddingSpec()
        tokenizer = Mock(side_effect=lambda text, **kwargs: {'input_ids': [0] * (len(text) + 2)})
        encoder.model = SimpleNamespace(tokenizer=tokenizer)
        text = 'x' * 510
        inputs, counts = encoder.prepare([text], 'document')
        self.assertEqual((inputs, counts), ([text], [512]))
        with self.assertRaises(ServiceError) as failure:
            encoder.prepare([text], 'query')
        self.assertEqual(failure.exception.code, 'EMBEDDING_INPUT_TOO_LONG')
        tokenizer.assert_called_with(QUERY_PREFIX + text, add_special_tokens=True, truncation=False)

    @unittest.skipUnless(importlib.util.find_spec('numpy'), 'Execution test requires the existing NumPy environment')
    def test_execution_failure_preserves_encoder_error_without_storage_claim(self):
        encoder = BGEEmbedder.__new__(BGEEmbedder)
        encoder.spec = EmbeddingSpec()
        encoder.batch_size = 8
        encoder.calls = 0
        cause = RuntimeError('synthetic model failure')
        encoder.model = SimpleNamespace(
            tokenizer=Mock(return_value={'input_ids': [1, 2, 3]}),
            encode=Mock(side_effect=cause),
        )
        with self.assertRaises(ServiceError) as failure:
            encoder.encode(['synthetic text'], 'document')
        self.assertEqual(failure.exception.code, 'EMBEDDING_EXECUTION_FAILED')
        self.assertEqual(str(failure.exception), 'Local embedding execution failed; no automatic retry')
        self.assertIs(failure.exception.__cause__, cause)
        self.assertEqual(encoder.calls, 0)
        encoder.model.encode.assert_called_once()

    def test_whitespace_pieces_advance_source_cursor_without_yielding_chunks(self):
        splitter = RecursivePageSplitter.__new__(RecursivePageSplitter)
        splitter.spec = {'size': 10}
        splitter.length = len
        splitter.splitter = SimpleNamespace(split_text=lambda text: ['  ', 'same', ' ', 'same', ' '])
        self.assertEqual(list(splitter.split('  same same ')), [(2, 6, 'same'), (7, 11, 'same')])
