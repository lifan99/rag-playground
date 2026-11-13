"""Bounded crash injection child. Only synthetic data under parent TMPDIR."""
from contextlib import contextmanager
import os
from pathlib import Path
import socket
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tests.sqlite_isolation import install_sqlite_guard

target = Path(sys.argv[2]).resolve()
temporary_root = Path(os.environ["TMPDIR"]).resolve()
if target == temporary_root or not target.is_relative_to(temporary_root):
    raise RuntimeError("Crash probe target outside isolated temporary directory")
install_sqlite_guard(target)

def guard(event, args):
    if event == "socket.getaddrinfo" or (event in ("socket.connect", "socket.bind", "socket.sendto")
            and args[0].family in (socket.AF_INET, socket.AF_INET6)):
        raise RuntimeError("No network in jobs crash probe")
    if event == "subprocess.Popen":
        raise RuntimeError("No grandchildren in jobs crash probe")
sys.addaudithook(guard)

import rag_app.jobs as jobs
from rag_app.documents.records import Store

queue = jobs.JobQueue(target)
queue.initialize()
mode = sys.argv[1]
if mode == "before_commit":
    store = Store(target)
    store.initialize()
    with store.connection() as connection:
        connection.execute("CREATE TRIGGER crash_job_before_commit BEFORE INSERT ON chunks BEGIN SELECT crash_job(); END")
    real_rebuild = jobs.rebuild
    def crashing_rebuild(store, *args, **kwargs):
        original_connection = store.connection
        @contextmanager
        def connection():
            with original_connection() as connection:
                connection.create_function("crash_job", 0, lambda: os._exit(71))
                yield connection
        store.connection = connection
        return real_rebuild(store, *args, **kwargs)
    jobs.rebuild = crashing_rebuild
elif mode == "after_commit":
    queue._finish = lambda *args, **kwargs: os._exit(72)
else:
    raise ValueError("Unknown crash mode")
jobs.work(queue)
raise RuntimeError("Crash injection did not execute")
