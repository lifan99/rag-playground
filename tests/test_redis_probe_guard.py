"""Isolated guard smoke tests: fake audit events, temporary SQLite, no listeners.

Each child installs the irreversible Python audit hook in its own process. Socket
objects stay unconnected; manually emitted audit events test policy decisions
without opening a connection, binding a socket, resolving DNS, or reading data.
"""
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest

import evaluation.redis_cache_experiment as experiment
import rag_app


CHILD = r'''
import importlib.util
import json
import os
from pathlib import Path
import socket
import sqlite3
import sys
import tempfile

module_path, project_root, case = sys.argv[1:]
sys.path.insert(0, project_root)
spec = importlib.util.spec_from_file_location('guard_probe_subject', module_path)
module = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = module
spec.loader.exec_module(module)


def require(condition, message):
    if not condition:
        raise AssertionError(message)


def denied(callback, label):
    try:
        callback()
    except (PermissionError, RuntimeError):
        return
    raise AssertionError('guard allowed forbidden audit operation: ' + label)


actual_project = Path(sys.modules[module.Store.__module__].__file__).resolve().parents[2]
staged_project = Path(module.__file__).resolve().parents[1]
production_files = [root / 'data' / 'guard-test-nonexistent.sqlite3'
                    for root in {actual_project, staged_project}]

with tempfile.TemporaryDirectory(prefix='rag-redis-guard-smoke-') as directory:
    outer = Path(directory).resolve()
    synthetic = outer / 'synthetic'
    synthetic.mkdir()
    selected = outer / 'selected-redis.sock'
    missing = synthetic / 'absent-redis.sock'
    other_socket = outer / 'unselected.sock'
    outside_sqlite = outer / 'outside synthetic.sqlite3'
    extra_protected = outer / 'extra-protected'
    second_protected = outer / 'second-protected'
    later_unprotected = outer / 'later-unprotected'
    symlink = synthetic / 'outside-link'
    symlink.symlink_to(outer, target_is_directory=True)

    if case == 'root_boundary':
        # No production I/O: only validate that the configured isolation root
        # cannot contain production data or be placed inside it.
        count = 0
        for production in {path.parent for path in production_files}:
            for candidate in (production, production / 'nested', production.parent):
                denied(lambda candidate=candidate: module.install_probe_guard(selected, candidate),
                       'synthetic root overlapping production data')
                count += 1
        report = {'case': case, 'socket_audit_events_only': True, 'denials': count}
    elif case == 'extra_root_boundary':
        # Extra protected paths remain synthetic and nonexistent: validation
        # does not read or create any files in these directories.
        count = 0
        for candidate in (extra_protected, extra_protected / 'nested', outer):
            denied(lambda candidate=candidate: module.install_probe_guard(
                selected, candidate, protected_data_roots=[extra_protected]),
                'synthetic root overlapping extra protected root')
            count += 1
        report = {'case': case, 'socket_audit_events_only': True, 'denials': count}
    elif case == 'cli_passthrough':
        observed = {}

        def fake_run(unix_socket, ttl=2, protected_data_roots=()):
            observed['socket'] = unix_socket
            observed['roots'] = {Path(path).resolve() for path in protected_data_roots}
            return {'mode': 'contract_only', 'note': 'fake runner; no Redis connection'}

        module.run_real = fake_run
        module.main(['--run', '--unix-socket', str(selected),
                     '--protect-data-root', str(extra_protected),
                     '--protect-data-root', str(second_protected)])
        require(observed.get('socket') == str(selected), 'CLI changed selected socket')
        require(observed.get('roots') == {extra_protected, second_protected},
                'CLI did not preserve repeatable additive protected roots')
        report = {'case': case, 'socket_audit_events_only': True, 'denials': 0}
    elif case == 'runner_order':
        # The fake client factory emits audit events only. It never imports
        # redis-py or opens a socket, even if the runtime guard is missing.
        observed = {}
        original_install = module.install_probe_guard

        def install(selected_socket, synthetic_root, protected_data_roots=(), **kwargs):
            attempts = original_install(selected_socket, synthetic_root,
                                        protected_data_roots=protected_data_roots, **kwargs)
            observed['root'] = Path(synthetic_root).resolve()
            observed['protected_roots'] = {Path(path).resolve() for path in protected_data_roots}
            observed['attempts'] = attempts
            return attempts

        def fake_client(*args, **kwargs):
            observed['factory_called'] = True
            require('root' in observed, 'client factory ran before guard installation')
            require(observed['root'] != actual_project / 'data', 'production root selected')
            require(extra_protected in observed['protected_roots'],
                    'runner did not pass extra protected roots into guard')
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                denied(lambda: sys.audit('socket.connect', sock, ('127.0.0.1', 9)),
                       'import-time IPv4 connect')
                denied(lambda: sys.audit('socket.getaddrinfo', 'example.invalid', 443, 0, 0, 0),
                       'import-time DNS')
                for path in production_files:
                    denied(lambda path=path: sys.audit('open', str(path), 'r', os.O_RDONLY),
                           'import-time production open')
                denied(lambda: sys.audit('open', str(extra_protected / 'private.txt'), 'r', os.O_RDONLY),
                       'import-time extra protected open')
                denied(lambda: sys.audit('sqlite3.connect', str(outside_sqlite)),
                       'import-time outside SQLite')
                require(len(observed['attempts']) >= 3 + len(production_files),
                        'guard did not report import-time network/open denials')
            finally:
                sock.close()
            raise RuntimeError('synthetic factory stopped before any Redis import')

        module.install_probe_guard = install
        module._redis_client = fake_client
        try:
            module.run_real(str(selected), ttl=1, protected_data_roots=[extra_protected])
        except RuntimeError:
            pass
        require(observed.get('factory_called'), 'runner never reached guarded client factory')
        report = {'case': case, 'socket_audit_events_only': True,
                  'denials': len(observed['attempts'])}
    else:
        # Create unconnected objects before hook installation so this checks
        # connect/bind/sendto policy rather than socket-constructor policy.
        ipv4 = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        ipv6 = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
        unix = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        extra_roots = [extra_protected] if case == 'extra_roots' else []
        attempts = module.install_probe_guard(selected, synthetic, protected_data_roots=extra_roots)
        require(isinstance(attempts, list), 'guard must return blocked-attempt list')
        try:
            if case == 'network':
                count = 0
                for sock, address in ((ipv4, ('127.0.0.1', 9)),
                                      (ipv6, ('::1', 9, 0, 0))):
                    for event in ('socket.connect', 'socket.bind', 'socket.sendto'):
                        denied(lambda event=event, sock=sock, address=address:
                               sys.audit(event, sock, address), event)
                        count += 1
                denied(lambda: sys.audit('socket.getaddrinfo', 'example.invalid', 443, 0, 0, 0),
                       'DNS getaddrinfo')
                count += 1
                for address in (str(other_socket), str(synthetic / 'another.sock'),
                                b'\0abstract-redis-socket'):
                    denied(lambda address=address: sys.audit('socket.connect', unix, address),
                           'unselected UNIX connect')
                    count += 1
                for event in ('socket.bind', 'socket.sendto'):
                    denied(lambda event=event: sys.audit(event, unix, str(selected)), event)
                    count += 1
                for path in (selected, missing):
                    for address in (str(path), os.fsencode(path)):
                        sys.audit('socket.connect', unix, address)
                require(len(attempts) >= count, 'network denials were not recorded')

            elif case == 'extra_roots':
                # Mutating the caller's list cannot remove previously installed
                # protection or change its frozen set after installation.
                extra_roots.clear()
                extra_roots.append(later_unprotected)
                count = 0
                for protected in [extra_protected, *{path.parent for path in production_files}]:
                    denied(lambda protected=protected:
                           sys.audit('open', str(protected / 'private.txt'), 'r', os.O_RDONLY),
                           'additive protected open after caller list mutation')
                    count += 1
                    for event in ('os.listdir', 'os.scandir'):
                        denied(lambda event=event, protected=protected:
                               sys.audit(event, str(protected)),
                               'additive protected directory listing')
                        count += 1
                    denied(lambda protected=protected:
                           sys.audit('sqlite3.connect', str(protected / 'private.sqlite3')),
                           'additive protected SQLite audit')
                require(len(attempts) >= count, 'additive open/list denials were not recorded')
                sys.audit('open', str(later_unprotected / 'safe.txt'), 'r', os.O_RDONLY)
                sys.audit('os.listdir', str(later_unprotected))
                sys.audit('os.scandir', str(later_unprotected))

            elif case == 'production_open':
                before = Path.cwd()
                try:
                    os.chdir(synthetic)
                    count = 0
                    for path in production_files:
                        relative = os.path.relpath(path, synthetic)
                        for candidate in (str(path), os.fsencode(path), relative):
                            denied(lambda candidate=candidate:
                                   sys.audit('open', candidate, 'r', os.O_RDONLY),
                                   'production data read')
                            count += 1
                    require(len(attempts) >= count, 'production open denials were not recorded')
                    safe = synthetic / 'synthetic.txt'
                    safe.write_text('synthetic sentinel', encoding='utf-8')
                    require(safe.read_text(encoding='utf-8') == 'synthetic sentinel',
                            'synthetic file access unexpectedly blocked')
                finally:
                    os.chdir(before)

            elif case == 'sqlite':
                database = synthetic / 'synthetic data.sqlite3'
                with sqlite3.connect(database) as connection:
                    connection.execute('CREATE TABLE sentinel (value TEXT)')
                    connection.execute('INSERT INTO sentinel VALUES (?)', ('synthetic',))
                connection.close()
                uri = database.as_uri() + '?mode=ro'
                with sqlite3.connect(uri, uri=True) as connection:
                    require(connection.execute('SELECT value FROM sentinel').fetchone()[0]
                            == 'synthetic', 'allowed encoded SQLite URI failed')
                connection.close()
                with sqlite3.connect(':memory:') as connection:
                    require(connection.execute('SELECT 1').fetchone()[0] == 1,
                            'isolated memory SQLite should remain allowed')
                connection.close()

                denied(lambda: sqlite3.connect(outside_sqlite), 'absolute outside SQLite')
                denied(lambda: sqlite3.connect(outside_sqlite.as_uri() + '?mode=rwc', uri=True),
                       'percent-encoded outside SQLite URI')
                denied(lambda: sqlite3.connect(symlink / 'escape.sqlite3'),
                       'SQLite symlink escaping synthetic root')
                denied(lambda: sqlite3.connect('relative.sqlite3'), 'relative SQLite')
                denied(lambda: sqlite3.connect('file:relative.sqlite3?mode=rwc', uri=True),
                       'relative SQLite URI')
                denied(lambda: sqlite3.connect(uri, uri=False), 'file URI without uri=True')
                denied(lambda: sys.audit('sqlite3.connect', uri),
                       'unverified raw SQLite URI event')
                for path in production_files:
                    # Audit events only: no real production database is opened,
                    # even if an implementation accidentally misses the deny.
                    denied(lambda path=path: sys.audit('sqlite3.connect', str(path)),
                           'production SQLite audit')
                require(not outside_sqlite.exists(), 'outside SQLite unexpectedly created')

            elif case == 'store_pipeline':
                from tests.fixtures import pdf_bytes

                class TinyContractCache:
                    # Protocol double solely for guarded Store compatibility.
                    # No Redis behavior, expiry, or latency is being claimed.
                    def __init__(self):
                        self.values = {}

                    def get(self, key):
                        return self.values.get(key)

                    def set(self, key, value, ttl):
                        self.values[key] = value

                    def delete(self, key):
                        self.values.pop(key, None)

                store = module.Store(synthetic / 'store')
                store.initialize()
                ident = store.ingest(pdf_bytes(['ZX768 synthetic guard compatibility evidence.']),
                                     'synthetic.pdf')['document_id']
                module.rebuild(store)
                cache = TinyContractCache()
                retriever = module.CacheAsideRetrieval(store, cache, namespace='guard-smoke')
                cold = retriever.search('ZX768')
                warm = retriever.search('ZX768')
                require(cold['cache'] == 'miss' and bool(cold['result']['citations']),
                        'guarded Store cold retrieval failed')
                require(warm['cache'] == 'hit' and warm['result'] == cold['result']
                        and retriever.retrieval_calls == 1, 'guarded Store warm retrieval failed')
                require(store.has_deleted_documents({ident}) is False,
                        'guarded Store read-only URI should allow live source check')
                store.delete(ident, lambda _: None)
                require(store.has_deleted_documents({ident}) is True,
                        'guarded Store read-only URI should allow tombstone check')
                require(retriever.search('ZX768')['result']['citations'] == [],
                        'guarded Store deletion left stale evidence')
                require(retriever.cleanup() == [] and cache.values == {},
                        'guarded synthetic cache cleanup failed')
            else:
                raise AssertionError('unknown smoke case')
            report = {'case': case, 'socket_audit_events_only': True, 'denials': len(attempts)}
        finally:
            ipv4.close()
            ipv6.close()
            unix.close()

print(json.dumps(report))
'''


class RedisProbeGuardSmokeTests(unittest.TestCase):
    def run_case(self, case, *, optimized=False):
        command = [sys.executable, '-B']
        if optimized:
            command.append('-O')
        command.extend(['-c', CHILD, str(Path(experiment.__file__).resolve()),
                        str(Path(rag_app.__file__).resolve().parent.parent), case])
        environment = dict(os.environ, PYTHONDONTWRITEBYTECODE='1')
        process = subprocess.run(command, capture_output=True, text=True,
                                 encoding='utf-8', timeout=25, env=environment)
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
        report = json.loads(process.stdout.strip().splitlines()[-1])
        self.assertEqual(report['case'], case)
        self.assertTrue(report['socket_audit_events_only'])
        return report

    def test_network_policy_with_fake_audit_events_and_no_connections(self):
        self.assertGreater(self.run_case('network')['denials'], 0)

    def test_production_data_reads_blocked_for_both_derived_roots(self):
        self.assertGreater(self.run_case('production_open')['denials'], 0)

    def test_sqlite_allows_only_temp_paths_validated_uris_and_memory(self):
        self.run_case('sqlite')

    def test_guard_is_installed_before_optional_client_factory(self):
        self.assertGreater(self.run_case('runner_order')['denials'], 0)

    def test_synthetic_root_cannot_overlap_production_in_either_direction(self):
        self.assertGreater(self.run_case('root_boundary')['denials'], 0)

    def test_extra_protected_roots_are_additive_and_frozen(self):
        self.assertGreater(self.run_case('extra_roots')['denials'], 0)

    def test_synthetic_root_cannot_overlap_extra_protected_roots(self):
        self.assertGreater(self.run_case('extra_root_boundary')['denials'], 0)

    def test_cli_passes_repeatable_extra_roots_to_runner(self):
        self.run_case('cli_passthrough')

    def test_guard_allows_synthetic_store_cache_and_deletion_pipeline(self):
        self.run_case('store_pipeline')

    def test_network_guard_remains_active_under_python_optimization(self):
        self.assertGreater(self.run_case('network', optimized=True)['denials'], 0)


if __name__ == '__main__':
    unittest.main()
