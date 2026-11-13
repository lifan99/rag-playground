"""SQLite connection lifetime. Data mutations belong to their calling transaction."""
import sqlite3
from contextlib import contextmanager


@contextmanager
def connect(path):
    if path.is_symlink():
        raise sqlite3.DatabaseError('Main database symlink not allowed')
    connection = sqlite3.connect(path, timeout=15)
    connection.row_factory = sqlite3.Row
    try:
        connection.execute('PRAGMA foreign_keys=ON')
        connection.execute('PRAGMA synchronous=FULL')
        # 事务上下文负责提交/回滚，finally 只负责关闭；失败继续交给调用方。
        with connection:
            yield connection
    finally:
        connection.close()
