"""Shared harness: every test class gets a fresh temporary database, the real app
and a TestClient, with mail captured instead of sent. Stdlib unittest, no new
dependencies. Run from the repo root:

    ./venv/bin/python -m unittest discover -s tests -t .
"""

from __future__ import annotations

import os
import re
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("FLOCKARA_COOKIE_SECURE", "0")

from fastapi.testclient import TestClient  # noqa: E402

from app import accounts, db, flags, settings  # noqa: E402
from app.identity import security as sec  # noqa: E402
from app.identity import service  # noqa: E402
from app.identity import store  # noqa: E402

SHARED = "s" * 48


RESUME = {"contact": {"name": "Test Person", "email": "t@example.com", "phone": "555", "location": "Austin"},
          "summary": "Engineer", "experience": [{"company": "Acme", "title": "Engineer", "start": "2020", "end": "2024",
                                                 "bullets": ["Built things"]}],
          "education": [{"school": "UT", "degree": "BS"}], "skills": {"Languages": ["Python"]}}
JOB = {"source_url": "https://boards.greenhouse.io/acme/jobs/123", "ats_provider": "greenhouse", "ats_job_id": "123",
       "employer": "Acme Corp", "title": "Senior Backend Engineer", "location": "Remote, US", "workplace_type": "remote",
       "description": "<p>We build <b>payment systems</b>. " + "You will design services and own reliability. " * 12 + "</p>"}


class AppCase(unittest.TestCase):
    flags_env = "unified_identity=on"

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._orig_db = db.DB_PATH
        db.DB_PATH = Path(self._tmp.name) / "test.db"
        db.init_db()
        self._env = {k: os.environ.get(k) for k in ("FLOCKARA_FLAGS", "FLOCKARA_INTERNAL_EMAILS", "FLOCKARA_PREVIEW_KEY")}
        os.environ["FLOCKARA_FLAGS"] = self.flags_env
        self._settings = {k: getattr(settings, k) for k in (
            "COOKIE_SECURE", "FLOCKARA_SHARED_SECRET", "TAILORBIRD_AUTO_APPROVE", "SSO_ALLOW_ADMIN",
            "JOBPORTAL_ORIGIN", "JOBPORTAL_INTERNAL_URL", "FLOCKARA_ORIGIN")}
        settings.COOKIE_SECURE = False
        settings.FLOCKARA_SHARED_SECRET = SHARED
        settings.TAILORBIRD_AUTO_APPROVE = True
        settings.SSO_ALLOW_ADMIN = False
        settings.FLOCKARA_ORIGIN = "http://testserver"
        self.mail: list[tuple[str, str, str]] = []
        self._orig_mail = service._mail
        service._mail = lambda to, subject, body: self.mail.append((to, subject, body))
        from cryptography.fernet import Fernet
        from app.workspace import crypto
        crypto.use_key_for_tests(Fernet.generate_key())
        from app.main import fastapi_app
        self.app = fastapi_app
        self.client = TestClient(fastapi_app, base_url="https://testserver", follow_redirects=False)

    def tearDown(self):
        service._mail = self._orig_mail
        db.DB_PATH = self._orig_db
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        for k, v in self._settings.items():
            setattr(settings, k, v)
        self._tmp.cleanup()

    # -- helpers ------------------------------------------------------------
    def fresh_client(self) -> TestClient:
        return TestClient(self.app, base_url="https://testserver", follow_redirects=False)

    def csrf(self, client: TestClient, path: str = "/signin") -> str:
        r = client.get(path)
        m = re.search(r'name="csrf" value="([0-9a-f]+)"', r.text)
        assert m, f"no csrf field on {path}: {r.status_code}"
        return m.group(1)

    def csrf_for(self, client, path: str) -> str:
        return self.csrf(client, path)

    def make_legacy_account(self, username="legacy", password="legacy-pass-1", email="legacy@example.com",
                            is_admin=False) -> str:
        salt, hashed = accounts.hash_password(password)
        conn = db.get_connection()
        try:
            conn.execute("INSERT INTO accounts (slug, label, username, salt_b64, password_hash_b64, created_at, "
                         "email, is_admin) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                         (username, username.title(), username, salt, hashed, "2026-01-01 00:00:00", email,
                          int(is_admin)))
            conn.commit()
        finally:
            conn.close()
        return username

    def make_identity(self, email="user@example.com", password="correct horse 42", verified=True,
                      products=()) -> dict:
        iid = store.create_identity(email, password, "Test User")
        if verified:
            store.mark_email_verified(iid, email)
        for p in products:
            store.set_access(iid, p, "pending")
        return store.get_identity(iid)

    def sign_in(self, client: TestClient, email="user@example.com", password="correct horse 42", next_="/access"):
        token = self.csrf(client)
        r = client.post("/signin", data={"email": email, "password": password, "csrf": token, "next": next_})
        return r

    def audit_events(self, event: str | None = None) -> list[dict]:
        conn = db.get_connection()
        try:
            q = "SELECT * FROM identity_audit" + (" WHERE event = ?" if event else "") + " ORDER BY id"
            return [dict(r) for r in conn.execute(q, (event,) if event else ())]
        finally:
            conn.close()


class WorkspaceCase(AppCase):
    flags_env = "unified_identity=on,workspace_navigation=on,application_queue=on,screening_profile=on"

    def make_workspace_user(self, email="ws@example.com", resume_slug="ws-resume", provision=True):
        """A verified identity with an active Tailorbird workspace and one resume."""
        ident = self.make_identity(email)
        if provision:
            service.approve_access(ident["id"], "tailorbird", actor="test")
            slug = store.get_link(ident["id"], "tailorbird")["legacy_user_id"]
            conn = db.get_connection()
            conn.execute("INSERT OR REPLACE INTO resumes (slug, data_json, updated_at, owner_account_slug) VALUES (?, ?, 'x', ?)",
                         (resume_slug, __import__("json").dumps(RESUME), slug))
            conn.execute("INSERT OR IGNORE INTO account_resumes (account_slug, resume_slug, permission) VALUES (?, ?, 'edit')",
                         (slug, resume_slug))
            conn.commit(); conn.close()
        return ident

    def stage(self, identity, job=None):
        from app.workspace import applications as apps
        return apps.stage_intake(identity["id"], "jobportal", dict(job or JOB))

    def create_app(self, identity, resume_slug="ws-resume", job=None, force_new=False):
        from app.workspace import applications as apps
        return apps.create_from_intake(identity["id"], self.stage(identity, job), resume_slug, "My resume", force_new=force_new)
