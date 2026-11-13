"""Validate the frozen diagnostic corpus and labels at their disk boundary."""
from hashlib import sha256
import json
from pathlib import Path
from rag_app.documents.evidence import make_revision, make_span_id, make_chunking_id, make_chunk_uid, text_sha256

class FixtureError(ValueError):
    pass

def require(condition, message):
    if not condition:
        raise FixtureError(message)

def read_json(path):
    return json.loads(path.read_text(encoding='utf-8'))

def contains(chunk, span):
    return all((chunk[key] == span[key] for key in ['source_id', 'revision_id', 'page_number', 'page_sha256'])) and chunk['start'] <= span['start'] < span['end'] <= chunk['end']

def load_fixture(root):
    root = Path(root).resolve()
    manifest = read_json(root / 'manifest.json')
    require(manifest['schema_version'] == 'sqlite-technical-diagnostic/1', 'Unsupported fixture version')
    require({'questions.json', 'chunks.json', 'excerpts.json'}.issubset(manifest['files']), 'Required fixture files are not hashed')
    for name, digest in manifest['files'].items():
        file = (root / name).resolve()
        require(file.is_relative_to(root) and file.is_file(), 'Fixture file outside declared root or missing')
        require(sha256(file.read_bytes()).hexdigest() == digest, 'Fixture hash mismatch')
    pages, documents = ({}, {})
    for doc in manifest['documents']:
        source = doc['source_id']
        require(source not in documents, 'Duplicate source UUID')
        require(doc['pdf'] in manifest['files'] and doc['pages'] in manifest['files'], 'Undeclared document path')
        require(sha256((root / doc['pdf']).read_bytes()).hexdigest() == doc['pdf_sha256'], 'PDF hash mismatch')
        stored = read_json(root / doc['pages'])
        require([n for n, _ in stored] == list(range(1, len(stored) + 1)), 'Non-sequential physical pages')
        page_manifest = [[number, text_sha256(text)] for number, text in stored]
        require(page_manifest == doc['page_manifest'], 'Page manifest mismatch')
        require(make_revision(source, doc['pdf_sha256'], doc['parser_spec'], page_manifest) == doc['revision_id'], 'Revision mismatch')
        documents[source] = doc
        for number, text in stored:
            pages[source, number] = text

    def validate_span(span, text_field):
        source, number = (span['source_id'], span['page_number'])
        require(source in documents and (source, number) in pages, 'Unknown span page')
        page = pages[source, number]
        start, end = (span['start'], span['end'])
        require(type(start) is int and type(end) is int and (0 <= start < end <= len(page)), 'Invalid span bounds')
        require(span['revision_id'] == documents[source]['revision_id'] and span['page_sha256'] == text_sha256(page), 'Span revision/hash mismatch')
        require(page[start:end] == span[text_field], 'Span text does not match stored page slice')
    catalog = {}
    for chunk in read_json(root / 'chunks.json'):
        validate_span(chunk, 'text')
        doc = documents[chunk['source_id']]
        span = make_span_id(doc['revision_id'], chunk['page_number'], chunk['page_sha256'], chunk['start'], chunk['end'])
        uid = make_chunk_uid(doc['revision_id'], make_chunking_id(doc['chunking_spec']), span)
        require(chunk['span_id'] == span and chunk['chunk_uid'] == uid, 'Chunk stable ID mismatch')
        require(uid not in catalog, 'Duplicate catalog UID')
        catalog[uid] = chunk
    questions = read_json(root / 'questions.json')
    expected_ids = [f'T{i:02}' for i in range(1, 7)] + [f'W{i:02}' for i in range(1, 5)] + ['F01', 'F02', 'N01', 'N02', 'C01', 'C02']
    require([q['question_id'] for q in questions] == expected_ids, 'Missing/reordered/duplicate diagnostic questions')
    for question in questions:
        require(isinstance(question['query'], str) and bool(question['query'].strip()), 'Empty query')
        require(question['annotation_status'] == 'ai_authored_source_checked', 'Unreviewed AI labels')
        scope = question['scope_source_ids']
        require(scope is None or (isinstance(scope, list) and bool(scope) and (len(set(scope)) == len(scope)) and all((s in documents for s in scope))), 'Invalid source scope')
        kind = question['expected_kind']
        require(kind in ['answerable', 'out_of_corpus', 'clarification'], 'Unknown question kind')
        groups = question['required_groups']
        gold = question['relevant_chunk_uids']
        if kind != 'answerable':
            require(not groups and (not gold), 'Unscored question must have empty gold')
            continue
        require(bool(groups) and bool(gold), 'Answerable question has empty gold')
        require(len({g['group_id'] for g in groups}) == len(groups), 'Duplicate fact group')
        for group in groups:
            require(bool(group['alternatives']), 'Empty alternative group')
            for alternative in group['alternatives']:
                validate_span(alternative, 'quote')
                require(any((contains(chunk, alternative) for chunk in catalog.values())), 'Atomic gold span has no fully containing chunk')
        expected_gold = [uid for uid, chunk in catalog.items() if any((contains(chunk, span) for group in groups for span in group['alternatives']))]
        require(gold == expected_gold, 'Qrels do not equal full-catalog containment labels')
    return {'root': root, 'manifest': manifest, 'documents': documents, 'pages': pages, 'chunks': catalog, 'questions': questions}


def failure_details(error):
    """Report once at the batch/CLI boundary without copying untrusted exceptions."""
    import sys
    import traceback
    details = {'error_code': getattr(error, 'code', type(error).__name__)}
    if isinstance(error, FixtureError):
        details['error_reason'] = str(error)
    else:
        project = Path(__file__).resolve().parents[1]
        frames = []
        for frame, line in traceback.walk_tb(error.__traceback__):
            path = Path(frame.f_code.co_filename).resolve()
            if path.is_relative_to(project):
                frames.append(str(path.relative_to(project)) + ':' + str(line))
        # No exception message, source line, locals, absolute path, or chained payload.
        print(json.dumps({'error_code': details['error_code'], 'project_frames': frames}), file=sys.stderr)
    return details
