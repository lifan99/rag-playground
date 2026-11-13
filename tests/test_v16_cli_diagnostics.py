"""CLI failures retain their code and identify a safe, fixed phase."""
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from rag_app.cli import main


class CLIDiagnosticTests(unittest.TestCase):
    def test_same_private_os_error_is_distinguished_by_phase(self):
        marker = 'Authorization: Bearer synthetic-secret /private/synthetic-path'
        cases = (
            ('rag_app.retrieval.embedding.BGEEmbedder', ['--vectors', '--model-dir', 'unused-model'], 'load_embedding_model'),
            ('rag_app.retrieval.splitting.RecursivePageSplitter', ['--token-split'], 'load_splitter'),
        )
        outputs = []
        with tempfile.TemporaryDirectory(prefix='rag-cli-diagnostics-') as directory:
            for target, options, expected_stage in cases:
                with self.subTest(stage=expected_stage):
                    output = io.StringIO()
                    with patch(target, side_effect=FileNotFoundError(marker)) as load, redirect_stdout(output):
                        code = main(['--root', str(Path(directory) / expected_stage), 'rebuild', *options])
                    load.assert_called_once()
                    self.assertEqual(code, 1)
                    value = json.loads(output.getvalue())
                    self.assertEqual(value['status'], 'failed')
                    self.assertEqual(value['error_code'], 'FileNotFoundError')
                    self.assertEqual(value['stage'], expected_stage)
                    self.assertTrue(value['message'])
                    self.assertNotIn(marker, output.getvalue())
                    self.assertNotIn('Authorization', output.getvalue())
                    self.assertNotIn('/private/', output.getvalue())
                    outputs.append(value)
        self.assertNotEqual(outputs[0]['message'], outputs[1]['message'])

    def test_invalid_id_keeps_service_error_code_before_creating_store(self):
        with tempfile.TemporaryDirectory(prefix='rag-cli-invalid-id-') as directory:
            root = Path(directory) / 'not-created'
            output = io.StringIO()
            with redirect_stdout(output):
                code = main(['--root', str(root), 'rebuild', '--document', 'invalid'])
            self.assertEqual(code, 1)
            value = json.loads(output.getvalue())
            self.assertEqual(value['error_code'], 'INVALID_REQUEST')
            self.assertEqual(value['stage'], 'validate_document_ids')
            self.assertFalse(root.exists())
