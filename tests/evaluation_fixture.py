"""Generated contract fixture; invented facts, never a public benchmark corpus.

Only the caller's temporary directory is written. The fixed questions and labels
exercise the evaluator's existing schema, hashes, source spans and denominators.
"""
from hashlib import sha256
import json

from rag_app.config import ChunkingSpec
from rag_app.documents.processing import parse_pdf, page_chunks
from rag_app.documents.evidence import (
    make_revision, make_span_id, make_chunking_id, make_chunk_uid, text_sha256,
)
from tests.fixtures import pdf_bytes


def build_evaluation_fixture(root):
    root.mkdir()
    chunking = ChunkingSpec().as_dict()
    documents, chunks, pages_by_source = [], [], {}
    texts = {
        'transaction': [
            'Synthetic transaction guide. COMMIT ends a transaction and saves changes. '
            'ROLLBACK ends a transaction and discards changes. BEGIN starts a transaction.',
            'Synthetic transaction guide. SAVEPOINT names a checkpoint. '
            'RELEASE removes a savepoint. ROLLBACK TO restores a savepoint.',
        ],
        'wal': [
            'Synthetic WAL guide. A writer appends a log record. A reader uses a snapshot. '
            'A checkpoint copies log records into the main database. '
            'WAL permits concurrent readers but one writer.',
        ],
        'foreignkeys': [
            'Synthetic foreign key guide. A parent key identifies a parent row. '
            'A child key references a parent key. DELETE CASCADE removes matching child rows.',
        ],
    }
    for number, (name, pages) in enumerate(texts.items(), 1):
        source = f'10000000-0000-4000-8000-{number:012}'
        pdf = name + '.pdf'
        payload = pdf_bytes(pages)
        (root / pdf).write_bytes(payload)
        parsed = parse_pdf(root / pdf)
        assert [text for _, text in parsed.pages] == pages
        digest = sha256(payload).hexdigest()
        page_manifest = [[page, text_sha256(text)] for page, text in parsed.pages]
        revision = make_revision(source, digest, parsed.parser_spec, page_manifest)
        pages_file = name + '-pages.json'
        (root / pages_file).write_text(json.dumps(parsed.pages))
        documents.append({
            'source_id': source, 'pdf': pdf, 'pages': pages_file,
            'pdf_sha256': digest, 'parser_spec': parsed.parser_spec,
            'page_manifest': page_manifest, 'revision_id': revision,
            'chunking_spec': chunking,
        })
        pages_by_source[name] = (source, revision, dict(parsed.pages))
        for page, text in parsed.pages:
            for start, end, piece in page_chunks(text):
                page_hash = text_sha256(text)
                span = make_span_id(revision, page, page_hash, start, end)
                chunks.append({
                    'source_id': source, 'revision_id': revision, 'page_number': page,
                    'page_sha256': page_hash, 'start': start, 'end': end, 'text': piece,
                    'span_id': span, 'chunk_uid': make_chunk_uid(revision, make_chunking_id(chunking), span),
                })

    # Quotes are specified independently of retrieval output, not derived from
    # whatever the search happens to return.
    cases = [
        ('T01', 'transaction', 'Which commands end a transaction?', 1,
         ['COMMIT ends a transaction and saves changes.', 'ROLLBACK ends a transaction and discards changes.']),
        ('T02', 'transaction', 'What does COMMIT save?', 1, ['COMMIT ends a transaction and saves changes.']),
        ('T03', 'transaction', 'What does ROLLBACK discard?', 1, ['ROLLBACK ends a transaction and discards changes.']),
        ('T04', 'transaction', 'How does BEGIN start a transaction?', 1, ['BEGIN starts a transaction.']),
        ('T05', 'transaction', 'What does SAVEPOINT name?', 2, ['SAVEPOINT names a checkpoint.']),
        ('T06', 'transaction', 'What does RELEASE remove?', 2, ['RELEASE removes a savepoint.']),
        ('W01', 'wal', 'How do WAL writer and reader work?', 1,
         ['A writer appends a log record.', 'A reader uses a snapshot.']),
        ('W02', 'wal', 'What does a WAL checkpoint copy?', 1,
         ['A checkpoint copies log records into the main database.']),
        ('W03', 'wal', 'What are WAL reader and writer limits?', 1,
         ['A reader uses a snapshot.', 'WAL permits concurrent readers but one writer.']),
        ('W04', 'wal', 'How does the WAL writer append records?', 1, ['A writer appends a log record.']),
        ('F01', 'foreignkeys', 'What does a parent key identify?', 1, ['A parent key identifies a parent row.']),
        ('F02', 'foreignkeys', 'What does DELETE CASCADE remove?', 1, ['DELETE CASCADE removes matching child rows.']),
    ]
    questions = []
    for ident, name, query, page, quotes in cases:
        source, revision, pages = pages_by_source[name]
        groups = []
        for index, quote in enumerate(quotes, 1):
            start = pages[page].index(quote)
            groups.append({'group_id': f'G{index}', 'alternatives': [{
                'source_id': source, 'revision_id': revision, 'page_number': page,
                'page_sha256': text_sha256(pages[page]), 'start': start,
                'end': start + len(quote), 'quote': quote,
            }]})
        spans = [span for group in groups for span in group['alternatives']]
        gold = [chunk['chunk_uid'] for chunk in chunks if any(
            chunk['source_id'] == span['source_id'] and chunk['page_number'] == span['page_number']
            and chunk['start'] <= span['start'] < span['end'] <= chunk['end'] for span in spans)]
        questions.append({'question_id': ident, 'query': query, 'scope_source_ids': [source],
                          'expected_kind': 'answerable', 'annotation_status': 'ai_authored_source_checked',
                          'required_groups': groups, 'relevant_chunk_uids': gold})
    for ident, query, kind in [('N01', 'astronomy telescope', 'out_of_corpus'),
                               ('N02', 'volcano geology', 'out_of_corpus'),
                               ('C01', 'please help', 'clarification'),
                               ('C02', 'what is the issue', 'clarification')]:
        questions.append({'question_id': ident, 'query': query, 'scope_source_ids': None,
                          'expected_kind': kind, 'annotation_status': 'ai_authored_source_checked',
                          'required_groups': [], 'relevant_chunk_uids': []})
    for name, value in [('chunks.json', chunks), ('questions.json', questions),
                        ('excerpts.json', [group for q in questions for group in q['required_groups']])]:
        (root / name).write_text(json.dumps(value, sort_keys=True))
    manifest = {
        'schema_version': 'sqlite-technical-diagnostic/1',
        'qrels_version': 'synthetic-contract/1', 'annotation_status': 'ai_authored_source_checked',
        'fixture_origin': 'generated_invented_text_not_public_benchmark',
        'documents': documents,
        'files': {path.name: sha256(path.read_bytes()).hexdigest() for path in sorted(root.iterdir())},
    }
    (root / 'manifest.json').write_text(json.dumps(manifest, sort_keys=True))
    return root
