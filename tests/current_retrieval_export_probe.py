"""One guarded synthetic run of the actual current-retrieval JSON exporter."""
from contextlib import redirect_stdout
from hashlib import sha256
import importlib
import io
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import threading
from urllib.parse import unquote, urlsplit
from uuid import UUID

PRIVATE = 'PRIVATE_EXPORT_EXCEPTION_628491'


def require(condition):
    if not condition:
        raise RuntimeError('Invalid isolated export probe input')


def main():
    require(len(sys.argv) == 4)
    raw_root, scenario, nonce = sys.argv[1:]
    require(scenario in ('success', 'failures') and UUID(nonce).hex == nonce)
    root = Path(raw_root)
    temporary = Path(os.environ['TMPDIR']).resolve(strict=True)
    require(root.is_absolute() and not root.is_symlink())
    root = root.resolve(strict=True)
    require(root != temporary and root.is_relative_to(temporary))
    descriptor = os.open(root / '.export-probe', os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        require(stat.S_ISREG(os.fstat(descriptor).st_mode) and os.read(descriptor, 33) == nonce.encode())
    finally:
        os.close(descriptor)
    os.environ['TMPDIR'] = str(root)
    tempfile.tempdir = str(root)
    watchdog = threading.Timer(35, lambda: os._exit(94))
    watchdog.daemon = True
    watchdog.start()
    project = Path(__file__).resolve().parents[1]
    protected = (project / 'data', (Path.home() / 'projects/rag-playground/data'))
    network, violations = [], []
    writes = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND

    def location(value, dir_fd=None):
        if isinstance(value, int):
            value = os.readlink('/proc/self/fd/' + str(value))
        value = os.fsdecode(value)
        if value.startswith('file:'):
            value = unquote(urlsplit(value).path)
        path = Path(value)
        if not path.is_absolute():
            parent = Path(os.readlink('/proc/self/fd/' + str(dir_fd))) if dir_fd not in (None, -1) else Path.cwd()
            path = parent / path
        return path.resolve(strict=False)

    def deny():
        violations.append('source_or_write_boundary')
        raise RuntimeError('Export probe source/write boundary denied')

    def check_write(value, dir_fd=None):
        if not location(value, dir_fd).is_relative_to(root):
            deny()

    def guard(event, args):
        if event.startswith('socket.') or event in ('subprocess.Popen', 'os.fork', 'os.forkpty', 'os.posix_spawn'):
            network.append(event)
            raise RuntimeError('Export probe network/descendant forbidden')
        if event == 'open':
            path = location(args[0])
            if any(path.is_relative_to(item) for item in protected):
                deny()
            if args[2] & writes and not path.is_relative_to(root):
                deny()
        elif event == 'sqlite3.connect' and args[0] != ':memory:':
            check_write(args[0])
        elif event in ('os.remove', 'os.rmdir'):
            check_write(args[0], args[1])
        elif event in ('os.mkdir', 'os.chmod'):
            check_write(args[0], args[2])
        elif event in ('os.chown', 'os.utime'):
            check_write(args[0], args[3])
        elif event == 'os.truncate':
            check_write(args[0])
        elif event in ('os.rename', 'os.link'):
            check_write(args[0], args[2])
            check_write(args[1], args[3])
        elif event == 'os.symlink':
            check_write(args[1], args[2])

    sys.addaudithook(guard)
    sys.path.insert(0, str(project))
    from tests.sqlite_isolation import install_sqlite_guard
    install_sqlite_guard(root)
    # Product imports happen only after both process-local guards are active.
    from unittest.mock import patch
    import numpy as np
    from evaluation import current_retrieval as exporter
    from rag_app.config import ChunkingSpec
    from rag_app.documents import processing
    from rag_app.errors import ServiceError
    from rag_app.retrieval import embedding, splitting
    from tests.fixtures import pdf_bytes
    search_module = importlib.import_module('rag_app.retrieval.search')

    fixture = root / 'fixture'
    fixture.mkdir()
    payload = pdf_bytes(['ZX768 alpha repair uses a local restart.'])
    pdf = fixture / 'python-3.12.11-tutorial.pdf'
    pdf.write_bytes(payload)
    parsed = processing.parse_pdf(pdf)
    text = parsed.pages[0][1]
    page_hash = sha256(text.encode()).hexdigest()
    gold = {'page_number': 1, 'start': 0, 'end': len(text), 'quote': text,
            'page_sha256': page_hash, 'source_id': 'synthetic-export-fixture'}
    questions = [{'id': 'evidence', 'question': 'ZX768', 'answerable': True, 'gold': [gold]},
                 {'id': 'insufficient', 'question': 'UNSEEN999', 'answerable': False, 'gold': []},
                 {'id': 'clarification', 'question': '   ', 'answerable': False, 'gold': []}]
    if scenario == 'failures':
        for name in ('searchfail', 'sourcefail', 'citationfail', 'scoringfail'):
            span = dict(gold)
            if name == 'scoringfail':
                span['synthetic_scoring_failure'] = True
            questions.append({'id': name, 'question': 'ZX768 ' + name, 'answerable': True, 'gold': [span]})
    (fixture / 'pages.json').write_text(json.dumps({'source_id': 'synthetic-export-fixture',
        'pages': [{'page_number': 1, 'text': text, 'sha256': page_hash}]}))
    (fixture / 'development.json').write_text(json.dumps(questions[:2]))
    (fixture / 'holdout.json').write_text(json.dumps(questions[2:]))
    (fixture / 'data-freeze.json').write_text(json.dumps({'files': {
        name: sha256((fixture / name).read_bytes()).hexdigest() for name in
        ('python-3.12.11-tutorial.pdf', 'pages.json', 'development.json', 'holdout.json')}}))

    class Encoder:
        contract = {'synthetic': True, 'dimension': 512}
        fingerprint = sha256(json.dumps(contract, sort_keys=True).encode()).hexdigest()

        def __init__(self, _directory):
            pass

        def token_count(self, value):
            return len(value.split()) + 2

        def encode(self, texts, role):
            result = np.zeros((len(texts), 512), dtype=np.float32)
            result[:, 0] = 1
            return result, [self.token_count(value) for value in texts]

    class Splitter:
        def __init__(self, _path):
            self.spec = ChunkingSpec(size=256, overlap=0).as_dict()

        def split(self, value):
            yield from processing.page_chunks(value, size=256, overlap=0)

    original_checked = exporter.checked_fixture
    original_parse = processing.parse_pdf
    original_read = Path.read_bytes
    original_search = search_module.search
    original_score = exporter.span_coverage
    real_pdf_path = project / 'evaluation/fixtures/phase_three/python-3.12.11-tutorial.pdf'
    search_calls = []

    def read_bytes(path):
        return payload if path == real_pdf_path else original_read(path)

    def parse(path):
        return original_parse(pdf if path == real_pdf_path else path)

    def search(store, question, *args, **kwargs):
        answer = original_search(store, question, *args, **kwargs)
        search_calls.append(question)
        if 'searchfail' in question:
            raise ServiceError(503, 'SYNTHETIC_SEARCH_FAILURE', PRIVATE)
        if 'sourcefail' in question:
            kwargs['trace']['candidates'][0]['start_offset'] = -1
        if 'citationfail' in question:
            answer['citations'][0]['quote'] = 'synthetic invalid quote'
        return answer

    def score(spans, expected):
        result = original_score(spans, expected)
        if any(span.get('synthetic_scoring_failure') for span in expected):
            raise ValueError(PRIVATE)
        return result

    exit_code = 97
    try:
        with patch.object(exporter, 'checked_fixture', side_effect=lambda _path: original_checked(fixture)), \
                patch.object(processing, 'parse_pdf', side_effect=parse), \
                patch.object(Path, 'read_bytes', read_bytes), \
                patch.object(embedding, 'BGEEmbedder', Encoder), \
                patch.object(splitting, 'RecursivePageSplitter', Splitter), \
                patch.object(search_module, 'search', side_effect=search), \
                patch.object(exporter, 'span_coverage', side_effect=score):
            with redirect_stdout(io.StringIO()):
                exit_code = exporter.main(['--model-dir', str(root / 'never-loaded-model'), '--out', str(root / 'export')])
    finally:
        record = {'version': 1, 'nonce': nonce, 'scenario': scenario, 'exit_code': exit_code,
                  'network_attempts': len(network), 'source_violations': len(violations),
                  'actual_search_calls': len(search_calls),
                  'guard_scope': 'SQLite inside fixture; data-root reads denied; filesystem writes confined by audit events; ordinary code/library reads allowed'}
        (root / 'guard.json').write_text(json.dumps(record, sort_keys=True) + '\n')
        watchdog.cancel()
    print(json.dumps(record, sort_keys=True), flush=True)
    return exit_code


if __name__ == '__main__':
    raise SystemExit(main())
