"""Offline provider/product contract demonstration; no live configuration or retrieval.

The fixed synthetic replies test the shared product generation path, including its
JSON and citation validation. They do not measure provider compatibility or answer
quality. No credentials, endpoint, messages, or transport can be supplied by users.
"""
from __future__ import annotations

import argparse
import asyncio
from collections import Counter
from datetime import datetime, timezone
import json
from pathlib import Path
import time

import httpx

from evaluation.phase_four import AttemptLedger, digest
from rag_app.answering import _generate_answer
from rag_app.errors import ServiceError
from rag_app.model_session import ModelSettings, validated_config
from rag_app.retrieval.context import PROMPT_VERSION, messages_for
from rag_app.retrieval.model_call import ModelClient

PROVIDERS = ('qwen', 'kimi', 'deepseek')
CASES = ('answered', 'clarification', 'insufficient_evidence', 'usage_unknown',
         'invalid_json', 'invalid_citation', 'truncated', 'timeout', 'transport_failure')
MAX_ATTEMPTS = 39
PLANNED_ATTEMPTS = len(PROVIDERS) * len(CASES)
EXPECTED = {
    'answered': ('answered', None), 'clarification': ('needs_clarification', None),
    'insufficient_evidence': ('insufficient_evidence', None),
    'usage_unknown': ('answered', None),
    'invalid_json': (None, 'GENERATION_INVALID_OUTPUT'),
    'invalid_citation': (None, 'GENERATION_INVALID_OUTPUT'),
    'truncated': (None, 'GENERATION_TRUNCATED'),
    'timeout': (None, 'UPSTREAM_TIMEOUT'),
    'transport_failure': (None, 'GENERATION_UNAVAILABLE'),
}


def _stamp():
    return datetime.now(timezone.utc).isoformat()


def _fixture(case):
    question = 'Synthetic ZX9137 pump pressure is low after restart. What should I check?'
    quote = ('Synthetic ZX9137: a blocked inlet can cause low pressure after restart. '
             'Disconnect power and inspect the inlet filter. After reassembly, '
             'verify pressure reaches the marked operating range.')
    if case == 'clarification':
        question = 'Which replacement adapter does the synthetic ZX9137 pump need?'
        quote = ('Synthetic ZX9137 revision A needs a 5 V adapter; revision B needs '
                 'a 12 V adapter. Read the revision plate before choosing an adapter.')
    elif case == 'insufficient_evidence':
        question = 'What is the synthetic company travel reimbursement limit?'
    citations = [{'citation_id': 1, 'document_id': '00000000-0000-4000-8000-000000000001',
        'document_title': 'Synthetic public-like pump manual', 'page_number': 1,
        'document_version': 'fixture-v1', 'section': None, 'source_url': None, 'quote': quote}]
    return question, citations


def _config(provider):
    capability = {'qwen': {'enable_thinking': False}, 'kimi': {'reasoning_effort': 'low'},
                  'deepseek': {'thinking': 'disabled'}}[provider]
    settings = ModelSettings(provider_id=provider, protocol='openai',
        model='synthetic-' + provider + '-fixture-v1', endpoint='https://' + provider + '.invalid/v1',
        api_key='synthetic-offline-only-key', context_window=16384,
        timeout_seconds=10, max_output_tokens=1024, supports_json_mode=True,
        output_limit_field='max_completion_tokens' if provider == 'kimi' else 'max_tokens', **capability)
    return validated_config(settings, None)


def _payload(case):
    if case in ('clarification', 'insufficient_evidence'):
        return {'outcome': EXPECTED[case][0], 'message': 'Synthetic protocol-state fixture.',
            'follow_up_questions': ['What revision is printed on the pump plate?'] if case == 'clarification' else [],
            'possible_causes': [], 'steps': [], 'verification': []}
    return {'outcome': 'answered', 'message': 'Synthetic answer fixture.', 'follow_up_questions': [],
        'possible_causes': [{'text': 'The inlet filter may be blocked.', 'citation_ids': [99 if case == 'invalid_citation' else 1]}],
        'steps': [{'text': 'Disconnect power and inspect the inlet filter.', 'citation_ids': [1]}],
        'verification': [{'text': 'Check the marked operating pressure after reassembly.', 'citation_ids': [1]}]}


def _mock_response(case, request):
    if case == 'timeout':
        raise httpx.ReadTimeout('synthetic timeout', request=request)
    if case == 'transport_failure':
        raise httpx.ConnectError('synthetic connection failure', request=request)
    content = '{invalid' if case == 'invalid_json' else json.dumps(_payload(case))
    body = {'choices': [{'message': {'content': content}, 'finish_reason': 'length' if case == 'truncated' else 'stop'}]}
    if case != 'usage_unknown':
        body['usage'] = {'prompt_tokens': 100, 'completion_tokens': 40,
            'prompt_tokens_details': {'cached_tokens': 20},
            'completion_tokens_details': {'reasoning_tokens': 5}}
    return httpx.Response(200, json=body, headers={'x-request-id': 'synthetic-preflight'})


def _summary(manifest, rows):
    finished = [row for row in rows if row['event'] == 'finished']
    mismatches = sum(not row['expectation_matched'] for row in finished)
    complete = len(finished) == PLANNED_ATTEMPTS
    status = 'passed' if complete and not mismatches else 'failed' if mismatches else 'bounded_incomplete'
    return {'schema_version': 'provider-preflight/1', 'status': status,
        'offline_demo': True, 'execution_kind': 'mock_or_custom_transport',
        'retrieval_validated': False, 'live_provider_compatibility_validated': False,
        'quality_validated': False, 'planned_attempts': PLANNED_ATTEMPTS,
        'max_attempts': manifest['max_attempts'], 'attempted': len(rows), 'finished': len(finished),
        'expected_cases_matched': len(finished) - mismatches, 'unexpected_results': mismatches,
        'not_run': PLANNED_ATTEMPTS - len(rows),
        'outcomes': dict(Counter(row['outcome'] for row in finished if row['outcome'])),
        'error_codes': dict(Counter(row['error_code'] for row in finished if row['error_code'])),
        'usage_statuses': dict(Counter(row['call']['usage_status'] for row in finished)),
        'cost': None, 'cost_status': 'unknown', 'unknown_cost_attempts': len(rows),
        'actual_spending_measured': False, 'hard_money_budget_enforced': False,
        'finished_at': _stamp()}


async def run_preflight(out, *, offline_demo=False, max_attempts=PLANNED_ATTEMPTS):
    """Write a new offline demonstration; refusing live execution is not optional.

    An existing directory is never resumed or overwritten. Abrupt interruptions
    can leave a started-only ledger entry; retained files are not a passed run.
    """
    if offline_demo is not True:
        raise ValueError('OFFLINE_DEMO_REQUIRED')
    if type(max_attempts) is not int or not 1 <= max_attempts <= MAX_ATTEMPTS:
        raise ValueError('INVALID_MAX_ATTEMPTS')
    configs = {provider: _config(provider) for provider in PROVIDERS}
    plan = [{'sample_id': provider + '/' + case, 'provider_id': provider, 'case': case,
             'input_hash': digest(_fixture(case)), 'prompt_hash': digest(messages_for(*_fixture(case))),
             'expected_outcome': EXPECTED[case][0],
             'expected_error_code': EXPECTED[case][1]} for provider in PROVIDERS for case in CASES]
    manifest = {'schema_version': 'provider-preflight/1', 'run_id': 'offline-product-contract-v1',
        'created_at': _stamp(), 'offline_demo': True, 'execution_kind': 'mock_or_custom_transport',
        'scope': 'fixed_synthetic_evidence_product_generation_only', 'max_attempts': max_attempts,
        'prompt_version': PROMPT_VERSION,
        'samples': plan, 'providers': {provider: {
            'model': config.model, 'protocol': config.protocol, 'context_window': config.context_window,
            'max_output_tokens': config.max_output_tokens, 'timeout_seconds': config.timeout_seconds,
            'supports_json_mode': config.supports_json_mode, 'output_limit_field': config.output_limit_field,
            'enable_thinking': config.enable_thinking, 'thinking': config.thinking,
            'reasoning_effort': config.reasoning_effort} for provider, config in configs.items()},
        'limitations': ['All replies and usage counts are synthetic; no model quality or live compatibility result.',
            'No retrieval, session/API, end-to-end, or official benchmark evaluation.',
            'Latency is local mock execution time; no actual spending or monetary budget is measured.',
            'No retries, live transport, environment credentials, or user-provided input files.']}
    directory = Path(out)
    directory.mkdir(exist_ok=False)
    ledger = AttemptLedger(directory, manifest)
    current_case = None
    request_count = 0

    def respond(request):
        nonlocal request_count
        request_count += 1
        return _mock_response(current_case, request)

    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond), trust_env=False,
                                     follow_redirects=False) as client:
            model = ModelClient(client)
            for sample in plan[:max_attempts]:
                current_case = sample['case']
                config = configs[sample['provider_id']]
                row = {**sample, 'run_id': manifest['run_id'], 'attempt_no': 1, 'event': 'started',
                    'started_at': _stamp(), 'outcome': None, 'error_code': None,
                    'validation_reason': None, 'status': 'outcome_unknown', 'expectation_matched': False,
                    'call': {'attempted': False, 'execution_kind': 'not_called', 'usage': None,
                             'usage_status': 'unknown', 'usage_details': {}, 'cost': None, 'cost_status': 'unknown'}}
                ledger.append(row)
                trace = dict(row['call'])
                started = time.monotonic()
                try:
                    question, evidence = _fixture(current_case)
                    # Existing shared product helper: budget -> ModelClient ->
                    # JSON -> grounded_response. Fixed evidence bypasses retrieval.
                    result = await _generate_answer(question, evidence, config=config,
                        cancel_event=asyncio.Event(), model_client=model, generation_trace=trace,
                        started=started, deadline=started + config.timeout_seconds,
                        retrieval_ms=0, is_disconnected=None)
                    row.update(status='completed', outcome=result['outcome'])
                except ServiceError as error:
                    row.update(status='failed', error_code=error.code,
                               validation_reason=getattr(error, 'reason', None))
                except Exception:
                    row.update(status='outcome_unknown', error_code='UNEXPECTED_ERROR')
                finally:
                    row['call'] = {key: trace.get(key, default) for key, default in (
                        ('attempted', False), ('execution_kind', 'not_called'), ('usage', None),
                        ('usage_status', 'unknown'), ('usage_details', {}), ('finish_reason', None),
                        ('latency_ms', None))}
                    row['call'].update(cost=None, cost_status='unknown')
                    row['expectation_matched'] = (
                        (row['outcome'], row['error_code']) == EXPECTED[current_case]
                        and row['call']['execution_kind'] == 'mock_or_custom_transport'
                        and row['call']['attempted'] is True
                        and (current_case != 'invalid_citation' or row['validation_reason'] == 'possible_causes.citation_ids_invalid'))
                    row.update(event='finished', finished_at=_stamp(),
                               elapsed_ms=round((time.monotonic() - started) * 1000, 3))
                    ledger.append(row)
    finally:
        summary = _summary(manifest, list(ledger.records.values()))
        summary['mock_requests'] = request_count
        if request_count != summary['attempted']:
            summary['status'] = 'failed'
        with (directory / 'summary.json').open('x', encoding='utf-8') as stream:
            json.dump(summary, stream, ensure_ascii=False, allow_nan=False, indent=2)
            stream.write('\n')
    return summary


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, epilog=(
        'Live calls are blocked in this entry point. It cannot load credentials or real model '
        'configuration. Results are synthetic protocol checks, not provider or retrieval acceptance.'))
    parser.add_argument('--offline-demo', action='store_true', required=True)
    parser.add_argument('--out', type=Path, required=True, help='New output directory; parent must already exist')
    parser.add_argument('--max-attempts', type=int, default=PLANNED_ATTEMPTS,
                        help='Serial attempt limit 1..39; fewer than 27 produces bounded_incomplete and exit 1')
    args = parser.parse_args(argv)
    if not 1 <= args.max_attempts <= MAX_ATTEMPTS:
        parser.error('--max-attempts must be between 1 and 39')
    try:
        summary = asyncio.run(run_preflight(args.out, offline_demo=True, max_attempts=args.max_attempts))
    except FileExistsError:
        print(json.dumps({'status': 'refused', 'error_code': 'OUTPUT_EXISTS'}))
        return 2
    except (OSError, ValueError, ServiceError):
        print(json.dumps({'status': 'unavailable', 'error_code': 'PREFLIGHT_SETUP_OR_OUTPUT_FAILED'}))
        return 2
    print(json.dumps(summary, ensure_ascii=False, allow_nan=False))
    return 0 if summary['status'] == 'passed' else 1


if __name__ == '__main__':
    raise SystemExit(main())
