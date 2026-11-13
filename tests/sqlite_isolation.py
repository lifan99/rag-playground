from rag_app.retrieval.index import rebuild
from rag_app.retrieval.search import search as search_index
"""Task-only SQLite isolation; not imported by the product.

Audit events omit the uri flag. A connect wrapper validates it and supplies a
context-local authorization for that exact URI. Unwrapped URI calls fail closed.
"""
import contextvars
import functools
import os
from pathlib import Path
import re
import sqlite3
import sys
from urllib.parse import parse_qsl, unquote_to_bytes, urlsplit

def database_target(database, *, uri, allowed_root):
    value = os.fspath(database)
    if isinstance(value, bytes):
        value = value.decode('utf-8', errors='strict')
    if not isinstance(value, str) or not value or '\x00' in value:
        raise RuntimeError('Unknown SQLite database target')
    if value == ':memory:':
        return None
    if value.startswith('file:'):
        if not uri:
            raise RuntimeError('SQLite URI flag is required for file: targets')
        if re.search('%(?![0-9a-fA-F]{2})', value):
            raise RuntimeError('Malformed SQLite URI escaping')
        parts = urlsplit(value)
        if parts.scheme != 'file' or parts.netloc not in ('', 'localhost') or parts.fragment:
            raise RuntimeError('Unknown SQLite URI authority or fragment')
        pairs = parse_qsl(parts.query, keep_blank_values=True, strict_parsing=True, encoding='utf-8', errors='strict')
        options = dict(pairs)
        if len(options) != len(pairs) or set(options) - {'mode', 'cache', 'immutable'}:
            raise RuntimeError('Unknown or repeated SQLite URI option')
        if 'mode' in options and options['mode'] not in {'ro', 'rw', 'rwc', 'memory'} or ('cache' in options and options['cache'] not in {'private', 'shared'}) or ('immutable' in options and options['immutable'] not in {'0', '1'}):
            raise RuntimeError('Invalid SQLite URI option')
        value = unquote_to_bytes(parts.path).decode('utf-8', errors='strict')
        if not value or '\x00' in value:
            raise RuntimeError('Empty or NUL SQLite URI path')
        if value == ':memory:':
            if options.get('mode', 'memory') != 'memory' or 'immutable' in options:
                raise RuntimeError('Ambiguous memory URI')
            return None
        if options.get('mode') == 'memory':
            if not re.fullmatch('[A-Za-z0-9_-]+', value) or parts.netloc or 'immutable' in options:
                raise RuntimeError('Unknown named memory URI')
            return None
    target = Path(value)
    if not target.is_absolute():
        raise RuntimeError('Relative SQLite database target is ambiguous')
    target = target.resolve()
    if not target.is_relative_to(Path(allowed_root).resolve()):
        raise RuntimeError('Database access outside isolated task directory disabled')
    return target

def install_sqlite_guard(allowed_root):
    allowed_root = Path(allowed_root).resolve()
    approved_uri = contextvars.ContextVar('approved_sqlite_uri', default=None)
    original_connect = sqlite3.connect

    def audit(event, args):
        if event != 'sqlite3.connect':
            return
        value = os.fspath(args[0])
        if isinstance(value, bytes):
            value = value.decode('utf-8', errors='strict')
        is_uri = value.startswith('file:')
        if is_uri and approved_uri.get() != value:
            raise RuntimeError('SQLite URI has no verified connect context')
        database_target(value, uri=is_uri, allowed_root=allowed_root)

    @functools.wraps(original_connect)
    def connect(*args, **kwargs):
        value = args[0] if args else kwargs.get('database')
        uri = kwargs.get('uri', args[7] if len(args) > 7 else False)
        database_target(value, uri=bool(uri), allowed_root=allowed_root)
        raw = os.fspath(value)
        if isinstance(raw, bytes):
            raw = raw.decode('utf-8', errors='strict')
        token = approved_uri.set(raw if uri and raw.startswith('file:') else None)
        try:
            return original_connect(*args, **kwargs)
        finally:
            approved_uri.reset(token)
    sys.addaudithook(audit)
    sqlite3.connect = connect
