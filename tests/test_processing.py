from rag_app.retrieval.index import rebuild
from rag_app.retrieval.search import search as search_index
"""Responsibility changes preserve parsing and reject invalid execution config."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from pypdf import PdfReader
from rag_app.documents import records as core, processing
from rag_app.config import ChunkingSpec, retrieval_spec
from rag_app.errors import ServiceError
from rag_app.tracing import fingerprint
from tests.fixtures import pdf_bytes

class ProcessingTests(unittest.TestCase):

    def test_parser_preserves_pages_text_metadata_and_actual_version(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'fixture.pdf'
            path.write_bytes(pdf_bytes(['  alpha beta  ', '', 'gamma']))
            parsed = processing.parse_pdf(path)
            reader = PdfReader(path)
            pages = [(i + 1, (page.extract_text() or '').strip()) for i, page in enumerate(reader.pages)]
            self.assertEqual(parsed.pages, pages)
            self.assertEqual(parsed.text, '\n\n'.join((text for _, text in pages)).strip())
            self.assertEqual(parsed.title, reader.metadata.title)
            self.assertIsNone(parsed.author)
            self.assertEqual(parsed.parser_spec, processing.make_parser_spec())
            self.assertEqual(fingerprint(parsed.parser_spec), fingerprint(processing.make_parser_spec()))

    def test_invalid_chunking_fails_before_index_state_and_public_helper_loop(self):
        for size, overlap in [(0, 0), (5, 5), (4, -1), (1.5, 0), (True, 0)]:
            with self.subTest(size=size, overlap=overlap), self.assertRaises(ValueError):
                ChunkingSpec(size, overlap)
            with self.subTest(size=size, overlap=overlap), self.assertRaises(ValueError):
                list(processing.page_chunks('abc', size, overlap))
        spec = ChunkingSpec(8, 2)
        self.assertEqual((retrieval_spec(spec)['active_build_chunking']['size'], retrieval_spec(spec)['active_build_chunking']['overlap']), (8, 2))
        self.assertIs(core.ServiceError, ServiceError)

    def test_converted_parser_error_is_logged_once_without_private_message(self):
        with tempfile.TemporaryDirectory() as directory:
            store = core.Store(Path(directory))
            store.initialize()
            with patch('rag_app.documents.processing.PdfReader', side_effect=ValueError('private sentinel')):
                with self.assertLogs('rag_app.documents.records', level='ERROR') as logs:
                    with self.assertRaises(ServiceError) as caught:
                        store.ingest(pdf_bytes(), 'fixture.pdf')
            self.assertEqual(caught.exception.code, 'PARSE_FAILED')
            self.assertEqual(len(logs.output), 1)
            self.assertIn('ingest_parse', logs.output[0])
            self.assertNotIn('private sentinel', logs.output[0])
