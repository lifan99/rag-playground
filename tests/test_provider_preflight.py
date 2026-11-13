"""Offline fixed-evidence contract checks, never live provider acceptance."""
import asyncio
from contextlib import redirect_stdout, redirect_stderr
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import httpx

from evaluation import provider_preflight as preflight


def read_output(directory):
    manifest = json.loads((directory / 'manifest.json').read_text())
    attempts = [json.loads(line) for line in (directory / 'attempts.jsonl').read_text().splitlines()]
    summary = json.loads((directory / 'summary.json').read_text())
    return manifest, attempts, summary


class ProviderPreflightTests(unittest.IsolatedAsyncioTestCase):
    async def test_full_demo_preserves_expected_failures_usage_and_product_validation(self):
        with tempfile.TemporaryDirectory() as temporary:
            out = Path(temporary) / 'new'
            with patch.object(httpx.AsyncHTTPTransport, 'handle_async_request', side_effect=AssertionError('Live HTTP forbidden')):
                summary = await preflight.run_preflight(out, offline_demo=True)
            manifest, attempts, stored = read_output(out)
            self.assertEqual(summary, stored)
            self.assertEqual(summary['status'], 'passed')
            self.assertEqual(summary['attempted'], 27)
            self.assertEqual(summary['mock_requests'], 27)
            self.assertEqual(summary['expected_cases_matched'], 27)
            self.assertEqual(len(attempts), 54)
            self.assertFalse(summary['retrieval_validated'])
            self.assertFalse(summary['quality_validated'])
            self.assertFalse(summary['live_provider_compatibility_validated'])
            self.assertEqual(summary['outcomes'], {'answered': 6, 'needs_clarification': 3, 'insufficient_evidence': 3})
            self.assertEqual(summary['error_codes']['GENERATION_TRUNCATED'], 3)
            self.assertEqual(summary['error_codes']['GENERATION_INVALID_OUTPUT'], 6)
            rows = [row for row in attempts if row['event'] == 'finished']
            for row in rows:
                self.assertEqual(row['call']['execution_kind'], 'mock_or_custom_transport')
                self.assertTrue(row['call']['attempted'])
                self.assertEqual(row['attempt_no'], 1)
                self.assertGreaterEqual(row['elapsed_ms'], 0)
                self.assertIsNone(row['call']['cost'])
                self.assertEqual(row['call']['cost_status'], 'unknown')
                if row['case'] == 'usage_unknown':
                    self.assertEqual(row['call']['usage_status'], 'unknown')
                    self.assertIsNone(row['call']['usage'])
                elif row['case'] not in ('timeout', 'transport_failure'):
                    self.assertEqual(row['call']['usage'], {'input_tokens': 100, 'output_tokens': 40})
                    self.assertEqual(row['call']['usage_details']['cache_read_input_tokens'], 20)
                    self.assertEqual(row['call']['usage_details']['reasoning_output_tokens'], 5)
                if row['case'] == 'invalid_citation':
                    self.assertEqual(row['validation_reason'], 'possible_causes.citation_ids_invalid')
            for case in preflight.CASES:
                self.assertEqual(len({sample['input_hash'] for sample in manifest['samples'] if sample['case'] == case}), 1)
                self.assertEqual(len({sample['prompt_hash'] for sample in manifest['samples'] if sample['case'] == case}), 1)
            self.assertEqual(manifest['prompt_version'], 'technical-support/1')
            encoded = ''.join(file.read_text() for file in out.iterdir())
            for forbidden in ('synthetic-offline-only-key', 'Authorization', 'api_key', 'messages', 'ZX9137'):
                self.assertNotIn(forbidden, encoded)

    async def test_same_messages_named_options_and_synthetic_destinations(self):
        captured = []
        original = preflight._mock_response
        def observe(case, request):
            captured.append((case, request.url.host, json.loads(request.content)))
            return original(case, request)
        with tempfile.TemporaryDirectory() as temporary, patch.object(preflight, '_mock_response', side_effect=observe):
            await preflight.run_preflight(Path(temporary) / 'new', offline_demo=True)
        self.assertEqual(len(captured), 27)
        for case in preflight.CASES:
            group = [item for item in captured if item[0] == case]
            self.assertEqual(len(group), 3)
            self.assertTrue(all(item[2]['messages'] == group[0][2]['messages'] for item in group))
        for case, host, body in captured:
            self.assertTrue(host.endswith('.invalid'))
            self.assertFalse(body['stream'])
            self.assertEqual(body['response_format'], {'type': 'json_object'})
            if host == 'qwen.invalid':
                self.assertIs(body['enable_thinking'], False)
                self.assertNotIn('thinking', body)
            elif host == 'kimi.invalid':
                self.assertEqual(body['reasoning_effort'], 'low')
                self.assertNotIn('enable_thinking', body)
            else:
                self.assertEqual(body['thinking'], {'type': 'disabled'})
                self.assertNotIn('reasoning_effort', body)
            output_field = 'max_completion_tokens' if host == 'kimi.invalid' else 'max_tokens'
            self.assertEqual(body[output_field], 1024)
            self.assertNotIn('max_tokens' if host == 'kimi.invalid' else 'max_completion_tokens', body)

    async def test_lower_attempt_cap_is_incomplete_and_upper_cap_does_not_add_retries(self):
        with tempfile.TemporaryDirectory() as temporary:
            for cap in (1, 26, 39):
                with self.subTest(cap=cap):
                    result = await preflight.run_preflight(Path(temporary) / str(cap), offline_demo=True, max_attempts=cap)
                    self.assertEqual(result['attempted'], min(cap, 27))
                    self.assertEqual(result['status'], 'passed' if cap >= 27 else 'bounded_incomplete')
                    self.assertEqual(result['not_run'], max(0, 27 - cap))

    async def test_admission_requires_explicit_offline_and_bounded_integer(self):
        with tempfile.TemporaryDirectory() as temporary:
            out = Path(temporary) / 'new'
            for offline in (False, None, 1, 'true'):
                with self.subTest(offline=offline), self.assertRaisesRegex(ValueError, 'OFFLINE_DEMO_REQUIRED'):
                    await preflight.run_preflight(out, offline_demo=offline)
            for cap in (0, -1, 40, True, 1.5, '27'):
                with self.subTest(cap=cap), self.assertRaisesRegex(ValueError, 'INVALID_MAX_ATTEMPTS'):
                    await preflight.run_preflight(out, offline_demo=True, max_attempts=cap)
            self.assertFalse(out.exists())

    async def test_existing_output_is_never_resumed_overwritten_or_cleaned(self):
        with tempfile.TemporaryDirectory() as temporary:
            out = Path(temporary) / 'new'
            await preflight.run_preflight(out, offline_demo=True, max_attempts=1)
            before = {file.name: file.read_bytes() for file in out.iterdir()}
            with self.assertRaises(FileExistsError):
                await preflight.run_preflight(out, offline_demo=True)
            self.assertEqual(before, {file.name: file.read_bytes() for file in out.iterdir()})

    async def test_unexpected_failure_retained_without_leaking_exception_or_retry(self):
        original = preflight._mock_response
        calls = []
        def fail_once(case, request):
            calls.append((case, request.url.host))
            if len(calls) == 1:
                raise RuntimeError('private-marker-from-unexpected-exception')
            return original(case, request)
        with tempfile.TemporaryDirectory() as temporary, patch.object(preflight, '_mock_response', side_effect=fail_once):
            out = Path(temporary) / 'new'
            result = await preflight.run_preflight(out, offline_demo=True)
            self.assertEqual(result['status'], 'failed')
            self.assertEqual(result['unexpected_results'], 1)
            self.assertEqual(len(calls), 27)
            _, attempts, _ = read_output(out)
            first = attempts[1]
            self.assertEqual(first['status'], 'outcome_unknown')
            self.assertEqual(first['error_code'], 'UNEXPECTED_ERROR')
            self.assertNotIn('private-marker', ''.join(file.read_text() for file in out.iterdir()))

    async def test_cancellation_keeps_attempt_and_nonpassing_summary(self):
        async def cancel(*args, **kwargs):
            raise asyncio.CancelledError()
        with tempfile.TemporaryDirectory() as temporary, patch.object(preflight.ModelClient, 'call', side_effect=cancel):
            out = Path(temporary) / 'new'
            with self.assertRaises(asyncio.CancelledError):
                await preflight.run_preflight(out, offline_demo=True)
            _, attempts, summary = read_output(out)
            self.assertEqual(len(attempts), 2)
            self.assertEqual(attempts[-1]['status'], 'outcome_unknown')
            self.assertEqual(summary['status'], 'failed')
            self.assertEqual(summary['attempted'], 1)
            self.assertEqual(summary['mock_requests'], 0)


class ProviderPreflightCliTests(unittest.TestCase):
    def test_cli_requires_offline_and_rejects_live_and_key_arguments(self):
        for args in ([], ['--out', 'unused'], ['--offline-demo', '--out', 'unused', '--live'],
                     ['--offline-demo', '--out', 'unused', '--api-key', 'never-read'],
                     ['--offline-demo', '--out', 'unused', '--max-attempts', '40']):
            with self.subTest(args=args), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as error:
                preflight.main(args)
            self.assertEqual(error.exception.code, 2)

    def test_cli_partial_exit_existing_refusal_and_environment_keys_ignored(self):
        with tempfile.TemporaryDirectory() as temporary:
            out = Path(temporary) / 'new'
            with patch.dict(os.environ, {'RAG_MODEL_API_KEY': 'DO-NOT-READ-KEY', 'OPENAI_API_KEY': 'DO-NOT-READ-KEY'}), redirect_stdout(io.StringIO()) as capture:
                result = preflight.main(['--offline-demo', '--out', str(out), '--max-attempts', '1'])
            self.assertEqual(result, 1)
            self.assertEqual(json.loads(capture.getvalue())['status'], 'bounded_incomplete')
            self.assertNotIn('DO-NOT-READ-KEY', ''.join(file.read_text() for file in out.iterdir()))
            with redirect_stdout(io.StringIO()) as capture:
                result = preflight.main(['--offline-demo', '--out', str(out)])
            self.assertEqual(result, 2)
            self.assertEqual(json.loads(capture.getvalue())['error_code'], 'OUTPUT_EXISTS')


if __name__ == '__main__':
    unittest.main()
