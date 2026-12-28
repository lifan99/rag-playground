from rag_app.retrieval.index import rebuild
from rag_app.retrieval.search import search as search_index
"""Run the fixed diagnostic questions through the real Store in a fresh temp DB."""
import argparse
from datetime import datetime, timezone
from hashlib import sha256
from importlib.metadata import version
import json
from pathlib import Path
import shutil
import sqlite3
import sys
import tempfile
from unittest.mock import patch
from uuid import uuid4, UUID
from .guard import install_offline_guard
from .fixture import failure_details

def code_manifest():
    project = Path(__file__).resolve().parents[1]
    return {str(path.relative_to(project)): sha256(path.read_bytes()).hexdigest() for folder in ['rag_app', 'evaluation'] for path in sorted((project / folder).rglob('*.py'))}

def write_jsonl(path, records):
    with path.open('x', encoding='utf-8') as output:
        for record in records:
            output.write(json.dumps(record, ensure_ascii=False, allow_nan=False) + '\n')

def execute(fixture_path, out):
    network = install_offline_guard()
    from .fixture import load_fixture, require
    from rag_app.documents.records import Store
    from rag_app.config import retrieval_spec
    from rag_app.documents.evidence import decode_profile
    from rag_app.documents.processing import make_parser_spec
    from rag_app.tracing import QueryTrace
    from rag_app.documents.evidence import candidate_record
    out = Path(out).resolve()
    out.mkdir(parents=True, exist_ok=False)
    manifest = {'schema_version': 'rag-offline-run/1', 'run_id': str(uuid4()), 'created_at': datetime.now(timezone.utc).isoformat(), 'status': 'running', 'planned': 16, 'attempted': 0, 'ok': 0, 'failed': 0, 'generation': None, 'python': sys.version.split()[0], 'pypdf': version('pypdf'), 'sqlite': sqlite3.sqlite_version, 'code_hashes': code_manifest(), 'network_attempts': network}
    questions, all_candidates = ([], [])
    stage = 'load_fixture'
    try:
        fixture = load_fixture(fixture_path)
        shutil.copytree(fixture['root'], out / 'fixture')
        manifest.update(fixture_version=fixture['manifest']['schema_version'], qrels_version=fixture['manifest']['qrels_version'], fixture_manifest_sha256=sha256((out / 'fixture/manifest.json').read_bytes()).hexdigest(), annotation_status=fixture['manifest']['annotation_status'], diagnostic_not_heldout=True, fixture_files=fixture['manifest']['files'])
        with tempfile.TemporaryDirectory(prefix='rag-eval-') as directory:
            stage = 'import_fixture'
            store = Store(Path(directory))
            store.initialize()
            for doc in fixture['manifest']['documents']:
                require(doc['parser_spec'] == make_parser_spec(), 'Frozen parser version/config mismatch')
                require(doc['chunking_spec'] == store.chunking.as_dict(), 'Frozen chunking config mismatch')
                with patch('rag_app.documents.ingestion.uuid4', return_value=UUID(doc['source_id'])) as frozen_uuid:
                    uploaded = store.ingest((fixture['root'] / doc['pdf']).read_bytes(), doc['pdf'])
                require(frozen_uuid.call_count == 1 and uploaded['document_id'] == doc['source_id'], 'Fixture upload ID mapping mismatch')
                rebuild(store, [doc['source_id']])
            stage = 'verify_full_inventory'
            with store.connection() as conn:
                rows = conn.execute('SELECT ch.*, p.text AS page_text, 0.0 AS rank,\n                    e.document_id AS evidence_document_id,e.identity_version,e.source_sha256,\n                    e.parser_spec_json,e.page_manifest_json,e.revision_id,e.chunking_spec_json\n                    FROM chunks ch JOIN pages p ON p.document_id=ch.document_id AND p.page_number=ch.page_number\n                    LEFT JOIN document_evidence e ON e.document_id=ch.document_id ORDER BY ch.chunk_id').fetchall()
            profiles, inventory = ({}, {})
            for row in rows:
                ident = row['document_id']
                if ident not in profiles:
                    profiles[ident] = decode_profile(row)
                candidate = candidate_record(row, 0, profiles[ident])
                identity = candidate['identity']
                require(identity['identity_status'] == 'recorded', 'Invalid imported fixture identity')
                inventory[identity['chunk_uid']] = {'source_id': ident, 'revision_id': identity['revision_id'], 'page_number': row['page_number'], 'page_sha256': candidate['page_sha256'], 'start': row['start_offset'], 'end': row['end_offset'], 'text': row['text'], 'chunk_uid': identity['chunk_uid'], 'span_id': identity['span_id']}
            require(inventory == fixture['chunks'], 'Actual full chunk inventory differs from frozen fixture')
            manifest.update(parser=make_parser_spec(), chunking=store.chunking.as_dict(), retrieval=retrieval_spec(store.chunking, selection=store.selection, lexical=store.lexical))
            stage = 'queries'
            for question in fixture['questions']:
                manifest['attempted'] += 1
                record = {'run_id': manifest['run_id'], 'question_id': question['question_id'], 'query': question['query'], 'scope_source_ids': question['scope_source_ids'], 'expected_kind': question['expected_kind'], 'status': 'ok', 'outcome': None, 'candidate_uids': [], 'selected_uids': [], 'retrieval_status': 'not_started', 'metrics': None, 'error_code': None}
                trace = QueryTrace('/search')
                trace.bind(question['query'], question['scope_source_ids'])
                try:
                    result = search_index(store, question['query'], question['scope_source_ids'], trace=trace.record['retrieval'])
                    candidates = trace.record['retrieval']['candidates']
                    require(all((c['identity']['identity_status'] == 'recorded' for c in candidates)), 'Untrusted candidate identity')
                    record.update(outcome=result['outcome'], retrieval_status='completed', candidate_uids=[c['identity']['chunk_uid'] for c in candidates], selected_uids=[c['identity']['chunk_uid'] for c in sorted(candidates, key=lambda c: c['citation_id'] or 999) if c['decision'] == 'selected'])
                    for candidate in candidates:
                        all_candidates.append({'question_id': question['question_id'], **candidate})
                    manifest['ok'] += 1
                except Exception as exc:
                    record.update(status='retrieval_failed', retrieval_status='failed', **failure_details(exc))
                    manifest['failed'] += 1
                questions.append(record)
        require(not network, 'Evaluation attempted network access')
        manifest['status'] = 'completed' if not manifest['failed'] else 'partial'
    except Exception as exc:
        manifest.update(status='invalid_fixture', failure_stage=stage, **failure_details(exc))
    write_jsonl(out / 'questions.jsonl', questions)
    write_jsonl(out / 'candidates.jsonl', all_candidates)
    manifest['output_hashes'] = {name: sha256((out / name).read_bytes()).hexdigest() for name in ['questions.jsonl', 'candidates.jsonl']}
    manifest['completed_at'] = datetime.now(timezone.utc).isoformat()
    (out / 'run.json').write_text(json.dumps(manifest, ensure_ascii=False, indent=2))
    return manifest

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--fixture', type=Path, required=True)
    parser.add_argument('--out', type=Path, required=True)
    args = parser.parse_args()
    manifest = execute(args.fixture, args.out)
    print(json.dumps({key: manifest.get(key) for key in ['run_id', 'status', 'planned', 'attempted', 'ok', 'failed', 'error_code', 'error_reason', 'failure_stage']}))
    return 0 if manifest['status'] == 'completed' else 1
if __name__ == '__main__':
    raise SystemExit(main())
