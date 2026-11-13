"""Child process uses only the parent test's synthetic temporary database."""
import os
import sys
from contextlib import contextmanager
from pathlib import Path
from tests.sqlite_isolation import install_sqlite_guard
from rag_app.documents.records import Store
from rag_app.retrieval.index import rebuild
root=Path(sys.argv[1]).resolve()
if not root.name.startswith('rag-atomic-index-'):
    raise SystemExit('Expected synthetic test directory')
install_sqlite_guard(root)
store=Store(root);original=store.connection
@contextmanager
def connection():
    with original() as c:
        c.create_function('crash_now',0,lambda:os._exit(87))
        yield c
store.connection=connection
with store.connection() as c:c.execute('CREATE TRIGGER crash_rebuild BEFORE INSERT ON chunks BEGIN SELECT crash_now(); END')
rebuild(store)
