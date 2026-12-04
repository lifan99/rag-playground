"""Workspace entry contract with synthetic server-bound sessions and empty workspaces."""
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from rag_app.api import create_app
from tests.fixtures import pdf_bytes


class WorkspaceEntryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.legacy = self.root / "single-user"

    def test_unbound_identity_is_rejected_at_enabled_entry(self):
        # No identity adapter is installed and membership lookup must not run.
        app = create_app(self.legacy, workspace_registry=object())
        with TestClient(app) as client:
            response = client.get("/workspaces/synthetic")
            self.assertEqual(response.status_code, 401)
            self.assertEqual(response.json()["error"]["code"], "WORKSPACE_IDENTITY_REQUIRED")

    def test_default_single_user_mode_has_no_workspace_route(self):
        with TestClient(create_app(self.legacy)) as client:
            self.assertEqual(client.get("/workspaces/synthetic").status_code, 404)

    def test_roles_and_revocation_with_unchanged_server_session(self):
        from rag_app.workspaces import WorkspaceRegistry

        registry = WorkspaceRegistry.create(self.root / "registry")
        a, b = registry.register("甲"), registry.register("乙")
        registry.grant(a, "person-1", "admin")
        registry.grant(a, "person-2", "member")
        registry.grant(b, "person-3", "member")
        app = create_app(self.legacy, workspace_registry=WorkspaceRegistry.open(registry.root))
        sessions = {"session-a": "person-1", "session-b": "person-2", "session-c": "person-3"}

        @app.middleware("http")
        async def bind_test_session(request, call_next):
            request.state.workspace_subject = sessions.get(request.cookies.get("session"))
            return await call_next(request)

        with TestClient(app) as client:
            def enter(session, workspace, status, name=None, role=None):
                client.cookies.set("session", session)
                response = client.get(f"/workspaces/{workspace}")
                self.assertEqual(response.status_code, status, response.text)
                if status == 200:
                    self.assertEqual(response.json(), {"workspace_id": workspace, "name": name, "role": role})
                else:
                    self.assertEqual(response.json()["error"]["code"], "WORKSPACE_ACCESS_DENIED")

            enter("session-a", a, 200, "甲", "admin")
            enter("session-c", b, 200, "乙", "member")
            enter("session-c", a, 403)
            enter("session-b", b, 403)
            enter("session-b", a, 200, "甲", "member")
            registry.revoke(a, "person-2")
            self.assertEqual(client.cookies.get("session"), "session-b")
            denied = client.get(f"/workspaces/{a}")
            self.assertEqual(denied.status_code, 403)
            self.assertEqual(denied.json()["error"]["code"], "WORKSPACE_ACCESS_DENIED")
            enter("session-a", a, 200, "甲", "admin")
            enter("session-c", b, 200, "乙", "member")
            enter("session-a", "old-unowned", 403)

    def test_existing_library_is_never_adopted(self):
        from rag_app.workspaces import WorkspaceRegistry

        with TestClient(create_app(self.legacy)) as client:
            response = client.post("/documents", files={"file": ("legacy.pdf", pdf_bytes(["Legacy only"]), "application/pdf")})
            self.assertEqual(response.status_code, 201)
            document = response.json()["document_id"]
        with self.assertRaises(FileExistsError):
            WorkspaceRegistry.create(self.legacy)
        with self.assertRaises(FileNotFoundError):
            WorkspaceRegistry.open(self.legacy)
        registry = WorkspaceRegistry.create(self.root / "registry")
        ids = [registry.register(name) for name in ("甲", "乙")]
        spaces = registry.root / "spaces"
        self.assertEqual(set(p.name for p in spaces.iterdir()), set(ids))
        self.assertTrue(all(not any((spaces / i).iterdir()) for i in ids))
        with TestClient(create_app(self.legacy, workspace_registry=registry)) as client:
            self.assertEqual(client.get(f"/documents/{document}/pages/1").json()["text"].strip(), "Legacy only")
        self.assertFalse((self.legacy / "registry.sqlite3").exists())
