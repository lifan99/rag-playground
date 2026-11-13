"""Opt-in real local BGE comparison using a frozen public PDF and current APIs.

Historical development/holdout questions are reused diagnostics, not a new holdout.
No user data, generation calls, network, dependency installation, or default changes.
"""
import argparse
from dataclasses import replace
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import resource
import statistics
import tempfile
import time
from unittest.mock import patch
from uuid import UUID


def span_coverage(spans, gold):
    if not gold:
        return None
    amounts = []
    for target in gold:
        intervals = sorted((max(target['start'], span['start_offset']),
                            min(target['end'], span['end_offset']))
                           for span in spans if span['page_number'] == target['page_number']
                           and span['start_offset'] < target['end']
                           and target['start'] < span['end_offset'])
        covered, end = 0, target['start']
        for begin, finish in intervals:
            covered += max(0, finish - max(end, begin))
            end = max(end, finish)
        amounts.append(covered / (target['end'] - target['start']))
    return {'mean_character_coverage': statistics.mean(amounts),
            'all_required': all(value == 1 for value in amounts),
            'per_required_span': amounts}


def checked_fixture(root):
    freeze = json.loads((root/'data-freeze.json').read_text())
    for name, digest in freeze['files'].items():
        path = (root/name).resolve()
        if not path.is_relative_to(root.resolve()) or sha256(path.read_bytes()).hexdigest() != digest:
            raise ValueError('Public fixture hash mismatch')
    pages = json.loads((root/'pages.json').read_text())
    questions = []
    for split in ('development', 'holdout'):
        questions.extend(dict(question, historical_split=split)
                         for question in json.loads((root/(split+'.json')).read_text()))
    if len({q['id'] for q in questions}) != len(questions):
        raise ValueError('Duplicate question ID')
    page_map = {page['page_number']: page['text'] for page in pages['pages']}
    for page in pages['pages']:
        if sha256(page['text'].encode()).hexdigest() != page['sha256']:
            raise ValueError('Public page hash mismatch')
    for question in questions:
        if bool(question['gold']) != question['answerable']:
            raise ValueError('Answerability label mismatch')
        for span in question['gold']:
            text = page_map[span['page_number']]
            if not (0 <= span['start'] < span['end'] <= len(text)
                    and text[span['start']:span['end']] == span['quote']
                    and sha256(text.encode()).hexdigest() == span['page_sha256']
                    and span['source_id'] == pages['source_id']):
                raise ValueError('Public gold span mismatch')
    return freeze, pages, questions


def summarize(records, questions, splitter, mode):
    rows = [row for row in records if row['splitter'] == splitter and row['mode'] == mode]
    eligible = [row for row in rows if row['status'] == 'ok'
                and row.get('validation_status') == 'passed'
                and row.get('trace', {}).get('status') == 'completed']
    complete = len(rows) == len(questions) and len(eligible) == len(rows)
    scored = [row for row in eligible if row.get('returned_quote') is not None]
    return {'splitter': splitter, 'mode': mode, 'status': 'complete' if complete else 'incomplete',
            'planned': len(questions), 'ok': len(eligible),
            'answerable_denominator': sum(q['answerable'] for q in questions),
            'answerable_scored': len(scored),
            'mean_returned_quote_coverage': statistics.mean(row['returned_quote']['mean_character_coverage'] for row in scored) if complete else None,
            'all_required': sum(row['returned_quote']['all_required'] for row in scored) if complete else None,
            'no_answer_denominator': sum(not q['answerable'] for q in questions),
            'no_answer_false_evidence': sum(row.get('no_answer_false_evidence') is True for row in rows) if complete else None,
            'median_query_ms': statistics.median(row['latency_ms'] for row in rows) if complete else None}


def evaluate_case(store, question, *, splitter, mode, document_id, selected_pages,
                  expected_index_id, encoder=None):
    """Export one case; trace status covers retrieval, not later verification."""
    from rag_app.retrieval.search import search, citations as make_citations

    trace, spans = {}, []
    answer = None
    record = {'splitter': splitter, 'mode': mode, 'question_id': question['id'],
              'historical_split': question['historical_split'], 'query': question['question'],
              'answerable': question['answerable'], 'status': 'running', 'trace': trace,
              'validation_status': 'not_run', 'index_snapshot_validated': False,
              'error_stage': None, 'error_code': None, 'latency_ms': None,
              'returned_quote': None, 'candidate_union': None, 'no_answer_false_evidence': None}

    def capture_citations(rows):
        # Observe the final rows without changing ranking or text.
        spans.extend({key: row[key] for key in
                      ('document_id', 'page_number', 'start_offset', 'end_offset')}
                     for row in rows)
        return make_citations(rows)

    def source_slice(span):
        page, start, end = span['page_number'], span['start_offset'], span['end_offset']
        if (span['document_id'] != document_id or type(page) is not int
                or page not in selected_pages or type(start) is not int or type(end) is not int
                or not 0 <= start < end <= len(selected_pages[page])):
            raise ValueError('Invalid physical PDF page coordinates')
        return selected_pages[page][start:end]

    stage = 'search'
    clock = time.perf_counter()
    try:
        with patch('rag_app.retrieval.search.citations', side_effect=capture_citations):
            answer = search(store, question['question'], [document_id], mode=mode,
                            encoder=encoder, trace=trace)
        record['latency_ms'] = (time.perf_counter()-clock)*1000
        trace.update(status='completed', error_code=None)

        stage = 'source_validation'
        record['validation_status'] = 'failed'
        candidates = trace['candidates']
        if not isinstance(candidates, list):
            raise ValueError('Candidate list is missing or malformed')
        early_clarification = (not question['question'].strip()
                               and answer['outcome'] == 'needs_clarification'
                               and candidates == [] and answer.get('citations') == []
                               and spans == [])
        if trace.get('index_id') != expected_index_id:
            if not (early_clarification and 'index_id' not in trace):
                raise ValueError('Modes did not use the same index')
        else:
            record['index_snapshot_validated'] = True
        for candidate in candidates:
            if (candidate['identity']['identity_status'] != 'recorded'
                    or source_slice(candidate) != candidate['chunk_text']):
                raise ValueError('Candidate source identity/span mismatch')

        stage = 'citation_validation'
        citations = answer['citations']
        if not isinstance(citations, list) or len(spans) != len(citations):
            raise ValueError('Citation coordinate count mismatch')
        # Dense/hybrid may merge spans, so check actual emitted quotes.
        for citation, span in zip(citations, spans):
            if (citation['document_id'] != document_id
                    or type(citation['page_number']) is not int
                    or citation['page_number'] != span['page_number']
                    or citation['quote'] != source_slice(span)):
                raise ValueError('Citation does not match physical PDF page slice')
        record['validation_status'] = 'passed'

        stage = 'scoring'
        returned_quote = span_coverage(spans, question['gold'])
        candidate_union = span_coverage(candidates, question['gold'])
        record.update(status='ok', outcome=answer['outcome'], citations=citations,
                      provided_spans=spans, returned_quote=returned_quote,
                      candidate_union=candidate_union,
                      no_answer_false_evidence=bool(citations) if not question['answerable'] else None)
    except Exception as error:
        error_code = getattr(error, 'code', type(error).__name__)
        if stage == 'search':
            trace.update(status='failed', error_code=error_code)
            record['latency_ms'] = (time.perf_counter()-clock)*1000
        record.update(status='failed', error_stage=stage, error_code=error_code,
                      unverified_result={'answer': answer, 'provided_spans': spans})
    return record


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--model-dir', type=Path, required=True)
    parser.add_argument('--out', type=Path, required=True)
    args = parser.parse_args(argv)
    project = Path(__file__).resolve().parents[1]
    out = args.out.resolve()
    if out.is_relative_to(project/'data') or out.exists():
        parser.error('Output must be a new directory outside user data')
    out.mkdir(parents=True, exist_ok=False)
    os.environ.update(HF_HUB_OFFLINE='1', TRANSFORMERS_OFFLINE='1', HF_HUB_DISABLE_TELEMETRY='1',
                      TOKENIZERS_PARALLELISM='false', RAG_ENABLE_GENERATION='0')
    from .guard import install_offline_guard
    network = install_offline_guard()
    report = {'schema': 'current-public-retrieval/2', 'trace_status_scope': 'retrieval_call',
              'started_at': datetime.now(timezone.utc).isoformat(),
              'status': 'running', 'public_data_only': True, 'live_generation': False,
              'labels': 'AI authored, pending human review', 'new_holdout': False,
              'historical_splits_reused_as_diagnostics': ['development', 'holdout'],
              'latency_scope': 'single process; model load excluded; no benchmark claim',
              'code_sha256': {str(p.relative_to(project)): sha256(p.read_bytes()).hexdigest()
                              for folder in ('rag_app', 'evaluation') for p in sorted((project/folder).rglob('*.py'))},
              'configurations': [], 'records': [], 'summaries': []}
    started = time.perf_counter()
    try:
        from rag_app.documents.processing import parse_pdf
        from rag_app.documents.records import Store
        from rag_app.retrieval.index import rebuild, status
        from rag_app.retrieval.embedding import BGEEmbedder
        from rag_app.retrieval.splitting import RecursivePageSplitter
        fixture = project/'evaluation/fixtures/phase_three'
        freeze, page_data, questions = checked_fixture(fixture)
        report['fixture_sha256'] = freeze['files']
        parsed = parse_pdf(fixture/'python-3.12.11-tutorial.pdf')
        actual = dict(parsed.pages)
        selected = {page['page_number']: page['text'] for page in page_data['pages']}
        if any(actual.get(number) != text for number, text in selected.items()):
            raise ValueError('Actual PDF parsing differs from frozen pages')
        report.update(original_physical_pages=len(parsed.pages), verified_selected_pages=sorted(selected),
                      actual_pdf_parse_verified=True, questions=len(questions))
        # Keep the historical corpus boundary; no-answer labels apply to these pages.
        masked = replace(parsed, pages=[(n, selected.get(n, '')) for n, _ in parsed.pages],
                         text='\n\n'.join(selected.values()),
                         parser_spec={**parsed.parser_spec, 'evaluation_page_mask': sorted(selected), 'masked_page_text': ''})
        with patch('socket.has_ipv6', False):
            encoder = BGEEmbedder(args.model_dir)
            token_splitter = RecursivePageSplitter(project/'evaluation/assets/bge-tokenizer.json')
        report['embedding_fingerprint'] = encoder.fingerprint
        report['embedding_contract'] = encoder.contract
        report['setup_seconds'] = time.perf_counter()-started
        with tempfile.TemporaryDirectory(prefix='rag-public-current-') as directory:
            os.environ['TMPDIR'] = directory
            tempfile.tempdir = directory
            from tests.sqlite_isolation import install_sqlite_guard
            install_sqlite_guard(Path(directory))
            for label, splitter in [('fixed900-overlap120', None), ('recursive256-overlap0', token_splitter)]:
                config = {'splitter': label, 'status': 'running'}
                report['configurations'].append(config)
                try:
                    store = Store(Path(directory)/label)
                    store.initialize()
                    with patch('rag_app.documents.records.parse_pdf', return_value=masked), \
                         patch('rag_app.documents.records.uuid4', return_value=UUID('13121100-0000-4000-8000-000000000001')):
                        doc = store.ingest((fixture/'python-3.12.11-tutorial.pdf').read_bytes(), 'python-3.12.11-tutorial.pdf')['document_id']
                    before_build = time.perf_counter()
                    built = rebuild(store, encoder=encoder, splitter=splitter)
                    config.update(index=built, build_seconds=time.perf_counter()-before_build)
                    reopened = Store(store.root)
                    reopened.initialize()
                    if status(reopened, encoder)['vector']['state'] != 'ready':
                        raise ValueError('Reopened vector index is not ready')
                    for mode in ('lexical', 'dense', 'hybrid'):
                        for question in questions:
                            report['records'].append(evaluate_case(
                                reopened, question, splitter=label, mode=mode, document_id=doc,
                                selected_pages=selected, expected_index_id=built['index_id'], encoder=encoder))
                    config['status'] = 'complete'
                except Exception as error:
                    config.update(status='failed', error_code=getattr(error, 'code', type(error).__name__))
                for mode in ('lexical', 'dense', 'hybrid'):
                    report['summaries'].append(summarize(report['records'], questions, label, mode))
        report['status'] = 'complete' if all(s['status'] == 'complete' for s in report['summaries']) and not network else 'incomplete'
    except Exception as error:
        report.update(status='failed', error_code=getattr(error, 'code', type(error).__name__))
    report.update(network_attempts=network, elapsed_seconds=time.perf_counter()-started,
                  peak_rss_kib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
                  finished_at=datetime.now(timezone.utc).isoformat())
    (out/'report.json').write_text(json.dumps(report, ensure_ascii=False, indent=2)+'\n')
    print(json.dumps({key: report[key] for key in ('status', 'summaries', 'network_attempts', 'elapsed_seconds')}, ensure_ascii=False))
    return 0 if report['status'] == 'complete' else 1


if __name__ == '__main__':
    raise SystemExit(main())
