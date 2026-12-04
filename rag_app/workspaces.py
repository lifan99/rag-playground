"""Server-owned registration and current membership for the workspace entry point."""
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

from .errors import ServiceError


class WorkspaceRegistry:
    def __init__(self, root: Path):
        self.root = Path(root).resolve()

    @classmethod
    def create(cls, root):
        registry = cls(root)
        registry.root.mkdir(mode=0o700, exist_ok=False)
        (registry.root / "spaces").mkdir(mode=0o700)
        with registry._connection(create=True) as db:
            db.executescript("""
                CREATE TABLE workspaces (id TEXT PRIMARY KEY, name TEXT NOT NULL);
                CREATE TABLE subjects (id TEXT PRIMARY KEY);
                CREATE TABLE members (
                    workspace TEXT NOT NULL REFERENCES workspaces(id),
                    subject TEXT NOT NULL REFERENCES subjects(id),
                    role TEXT NOT NULL CHECK(role IN ('admin','member')),
                    PRIMARY KEY(workspace, subject)
                );
            """)
        return registry

    @classmethod
    def open(cls, root):
        registry = cls(root)
        if not (registry.root / "registry.sqlite3").is_file():
            raise FileNotFoundError("Workspace registry has not been provisioned")
        return registry

    @contextmanager
    def _connection(self, *, create=False):
        uri = (self.root / "registry.sqlite3").as_uri()
        db = sqlite3.connect(uri + ("?mode=rwc" if create else "?mode=rw"), uri=True)
        try:
            db.execute("PRAGMA foreign_keys=ON")
            with db:
                yield db
        finally:
            db.close()

    def register(self, name):
        if not isinstance(name, str) or not name.strip():
            raise ValueError("Workspace name is required")
        workspace = uuid4().hex
        directory = self.root / "spaces" / workspace
        directory.mkdir(mode=0o700)
        try:
            with self._connection() as db:
                db.execute("INSERT INTO workspaces VALUES (?, ?)", (workspace, name.strip()))
        except sqlite3.Error:
            directory.rmdir()
            raise
        return workspace

    def grant(self, workspace, subject, role):
        if not isinstance(subject, str) or not subject.strip():
            raise ValueError("Subject is required")
        with self._connection() as db:
            db.execute("INSERT INTO subjects VALUES (?) ON CONFLICT(id) DO NOTHING", (subject,))
            db.execute("""INSERT INTO members VALUES (?, ?, ?)
                          ON CONFLICT(workspace, subject) DO UPDATE SET role=excluded.role""",
                       (workspace, subject, role))

    def revoke(self, workspace, subject):
        with self._connection() as db:
            db.execute("DELETE FROM members WHERE workspace=? AND subject=?", (workspace, subject))

    def enter(self, subject, workspace):
        with self._connection() as db:
            record = db.execute("""SELECT w.id, w.name, m.role FROM members m
                                   JOIN workspaces w ON w.id=m.workspace
                                   WHERE m.subject=? AND w.id=?""", (subject, workspace)).fetchone()
        if record is None:
            raise ServiceError(403, "WORKSPACE_ACCESS_DENIED", "当前成员关系不允许进入所选工作区。")
        return {"workspace_id": record[0], "name": record[1], "role": record[2]}
