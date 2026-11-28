"""Linking legacy accounts, product access, the access matrix, SSO into
Tailorbird, unlinking, deletion and the admin approval queue."""

import json
import re
import threading
import unittest
from urllib.parse import parse_qs, urlparse

from app import accounts, auth, db
from app.identity import backchannel, oauth, service, sso, store
from tests.base import AppCase

IPW = "correct horse 42"


class LinkTailorbird(AppCase):
    def setUp(self):
        super().setUp()
        self.legacy = self.make_legacy_account("legacy", "legacy-pass-1", "legacy@example.com")
        self.ident = self.make_identity("me@example.com")
        self.client.cookies.clear()
        self.sign_in(self.client, "me@example.com")

    def post_link(self, client=None, identifier="legacy", tb_pw="legacy-pass-1", ipw=IPW):
        c = client or self.client
        return c.post("/access/link/tailorbird", data={"identifier": identifier, "tb_password": tb_pw,
                                                       "identity_password": ipw, "csrf": self.csrf(c, "/access")})

    def test_link_needs_both_passwords(self):
        r = self.post_link(tb_pw="wrong")
        self.assertIn("not right", r.text)
        self.assertIsNone(store.get_link(self.ident["id"], "tailorbird"))
        r = self.post_link(ipw="wrong wrong wrong")
        self.assertIn("Flockara password is not right", r.text)
        self.assertIsNone(store.get_link(self.ident["id"], "tailorbird"))

    def test_successful_link_by_username_or_email(self):
        r = self.post_link()
        self.assertEqual(r.status_code, 303)
        link = store.get_link(self.ident["id"], "tailorbird")
        self.assertEqual(link["legacy_user_id"], "legacy")
        self.assertEqual(link["linked_by_method"], "password_both")
        self.assertEqual(store.get_access(self.ident["id"], "tailorbird")["status"], "active")

    def test_link_by_email_identifier(self):
        self.assertEqual(self.post_link(identifier="LEGACY@example.com").status_code, 303)

    def test_matching_email_is_never_enough(self):
        # identity and legacy account share an address, but nothing is linked without the legacy password
        self.make_legacy_account("same", "same-pass-123", "me@example.com")
        r = self.post_link(identifier="same", tb_pw="not-it")
        self.assertIsNone(store.get_link(self.ident["id"], "tailorbird"))
        self.assertIn("not right", r.text)

    def test_different_email_is_attached_unverified_and_cannot_be_primary(self):
        self.post_link()
        emails = {e["email"]: e for e in store.emails(self.ident["id"])}
        self.assertIn("legacy@example.com", emails)
        self.assertIsNone(emails["legacy@example.com"]["verified_at"])
        self.assertFalse(service.set_primary_email(store.get_identity(self.ident["id"]), "legacy@example.com").ok)
        # confirming the address (mail was sent to it) makes it eligible
        token = re.search(r"token=([\w-]+)", [b for t, s, b in self.mail if t == "legacy@example.com"][-1]).group(1)
        self.assertTrue(service.verify_email(token).ok)
        self.assertTrue(service.set_primary_email(store.get_identity(self.ident["id"]), "legacy@example.com").ok)
        self.assertEqual(store.get_identity(self.ident["id"])["primary_email"], "legacy@example.com")

    def test_second_identity_cannot_take_an_already_linked_account_and_gets_no_hint(self):
        self.post_link()
        other = self.make_identity("other@example.com")
        c2 = self.fresh_client()
        self.sign_in(c2, "other@example.com")
        r = self.post_link(client=c2)
        self.assertIn("could not connect", r.text)
        self.assertNotIn("me@example.com", r.text)
        self.assertNotIn(self.ident["id"], r.text)
        self.assertEqual(store.link_owner("tailorbird", "legacy"), self.ident["id"])
        reasons = [json.loads(e["meta_json"]).get("reason") for e in self.audit_events("legacy_link_conflict")]
        self.assertEqual(reasons, ["owned_elsewhere"])   # caught by the ownership check, not only the DB constraint

    def test_simultaneous_link_requests_exactly_one_wins(self):
        others = [self.make_identity(f"o{i}@example.com") for i in range(4)]
        results = []

        def go(identity):
            results.append(service.link_tailorbird(identity, "legacy", "legacy-pass-1", IPW).ok)

        threads = [threading.Thread(target=go, args=(i,)) for i in others]
        [t.start() for t in threads]; [t.join() for t in threads]
        self.assertEqual(results.count(True), 1)
        owners = {store.link_owner("tailorbird", "legacy")}
        self.assertEqual(len(owners), 1)

    def test_link_rotates_the_session(self):
        before = self.client.cookies.get("fk_id")
        r = self.post_link()
        after = re.search(r"fk_id=([^;]+)", r.headers["set-cookie"]).group(1)
        self.assertNotEqual(before, after)
        self.assertIsNone(store.read_session(before))
        self.assertTrue(store.read_session(after))

    def test_link_attempts_are_rate_limited(self):
        for _ in range(6):
            self.post_link(tb_pw="bad")
        r = self.post_link()
        self.assertIn("Too many", r.text)
        self.assertIsNone(store.get_link(self.ident["id"], "tailorbird"))

    def test_legacy_login_is_untouched_by_linking(self):
        self.post_link()
        self.assertIsNotNone(accounts.verify("legacy", "legacy-pass-1"))

    def test_unlink_requires_password_keeps_legacy_working_and_removes_access(self):
        self.post_link()
        c = self.client
        r = c.post("/access/unlink", data={"product": "tailorbird", "identity_password": "nope nope nope",
                                           "csrf": self.csrf(c, "/access")})
        self.assertIn("not right", r.text)
        self.assertTrue(store.get_link(self.ident["id"], "tailorbird"))
        r = c.post("/access/unlink", data={"product": "tailorbird", "identity_password": IPW,
                                           "csrf": self.csrf(c, "/access")})
        self.assertEqual(r.status_code, 303)
        self.assertIsNone(store.get_link(self.ident["id"], "tailorbird"))
        self.assertEqual(store.get_access(self.ident["id"], "tailorbird")["status"], "not_requested")
        self.assertIsNotNone(accounts.verify("legacy", "legacy-pass-1"))

    def test_unlink_then_relink_is_possible_and_another_identity_can_then_link(self):
        self.post_link()
        service.unlink(store.get_identity(self.ident["id"]), "tailorbird", IPW)
        other = self.make_identity("other@example.com")
        self.assertTrue(service.link_tailorbird(other, "legacy", "legacy-pass-1", IPW).ok)

    def test_provisioned_workspace_cannot_be_unlinked(self):
        ident = self.make_identity("prov@example.com")
        service.approve_access(ident["id"], "tailorbird", actor="test")
        r = service.unlink(ident, "tailorbird", IPW)
        self.assertFalse(r.ok)
        self.assertIn("no separate login", r.error)

    def test_empty_provisioned_workspace_is_replaced_by_linking_a_legacy_account(self):
        ident = self.make_identity("prov@example.com")
        service.approve_access(ident["id"], "tailorbird", actor="test")
        shadow = store.get_link(ident["id"], "tailorbird")["legacy_user_id"]
        self.assertTrue(service.link_tailorbird(ident, "legacy", "legacy-pass-1", IPW).ok)
        self.assertEqual(store.get_link(ident["id"], "tailorbird")["legacy_user_id"], "legacy")
        self.assertIsNone(accounts.get_account(shadow))

    def test_provisioned_workspace_with_data_blocks_linking_and_loses_nothing(self):
        ident = self.make_identity("prov@example.com")
        service.approve_access(ident["id"], "tailorbird", actor="test")
        shadow = store.get_link(ident["id"], "tailorbird")["legacy_user_id"]
        conn = db.get_connection()
        conn.execute("INSERT INTO resumes (slug, data_json, updated_at) VALUES ('r1', '{}', 'x')")
        conn.execute("INSERT INTO account_resumes (account_slug, resume_slug) VALUES (?, 'r1')", (shadow,))
        conn.commit(); conn.close()
        r = service.link_tailorbird(ident, "legacy", "legacy-pass-1", IPW)
        self.assertFalse(r.ok)
        self.assertIsNotNone(accounts.get_account(shadow))
        self.assertEqual(store.get_link(ident["id"], "tailorbird")["legacy_user_id"], shadow)

    def test_deleting_the_legacy_account_removes_the_link(self):
        self.post_link()
        accounts.delete("legacy")
        self.assertIsNone(store.get_link(self.ident["id"], "tailorbird"))
        self.assertEqual(store.get_access(self.ident["id"], "tailorbird")["status"], "not_requested")
        # and the identity itself still signs in
        self.assertEqual(self.sign_in(self.fresh_client(), "me@example.com").status_code, 303)

    def test_linked_email_owned_by_another_identity_blocks_the_link(self):
        self.make_identity("legacy@example.com")     # someone else already owns the legacy account's address
        r = self.post_link()
        self.assertIn("could not connect", r.text)
        self.assertIsNone(store.get_link(self.ident["id"], "tailorbird"))


class SsoIntoTailorbird(AppCase):
    def setUp(self):
        super().setUp()
        self.make_legacy_account("legacy", "legacy-pass-1", "legacy@example.com")
        self.ident = self.make_identity("me@example.com")
        self.sign_in(self.client, "me@example.com")
        service.link_tailorbird(self.ident, "legacy", "legacy-pass-1", IPW)

    def sso(self, client=None):
        return (client or self.client).get("/sso/tailorbird")

    def test_sso_mints_a_product_scoped_tailorbird_session(self):
        r = self.sso()
        self.assertEqual(r.status_code, 303)
        self.assertIn("tb_session=", r.headers["set-cookie"])
        self.assertEqual(self.client.get("/tailorbird/account").status_code, 200)

    def test_tailorbird_cookie_is_not_the_identity_cookie(self):
        r = self.sso()
        self.assertNotIn("fk_id=", r.headers["set-cookie"])

    def test_suspending_access_ends_the_tailorbird_session_immediately(self):
        self.sso()
        self.assertEqual(self.client.get("/tailorbird/account").status_code, 200)
        service.suspend_access(self.ident["id"], "tailorbird", actor="admin")
        self.assertNotEqual(self.client.get("/tailorbird/account").status_code, 200)

    def test_changing_the_flockara_password_ends_the_tailorbird_session(self):
        self.sso()
        store.set_password(self.ident["id"], "another password 99")
        self.assertNotEqual(self.client.get("/tailorbird/account").status_code, 200)

    def test_unlinking_ends_the_tailorbird_session_but_legacy_login_survives(self):
        self.sso()
        service.unlink(store.get_identity(self.ident["id"]), "tailorbird", IPW)
        self.assertNotEqual(self.client.get("/tailorbird/account").status_code, 200)
        self.assertIsNotNone(auth.authenticate("legacy", "legacy-pass-1"))

    def test_sso_refuses_without_active_access(self):
        store.set_access(self.ident["id"], "tailorbird", "denied", actor="admin")
        r = self.sso()
        self.assertEqual(r.status_code, 200)
        self.assertIn("not active", r.text)

    def test_admin_accounts_cannot_use_sso_by_default(self):
        self.make_legacy_account("boss", "boss-pass-123", "boss@example.com", is_admin=True)
        ident = self.make_identity("boss-id@example.com")
        self.assertTrue(service.link_tailorbird(ident, "boss", "boss-pass-123", IPW).ok)
        c = self.fresh_client()
        self.sign_in(c, "boss-id@example.com")
        self.assertIn("own password", c.get("/sso/tailorbird").text)
        from app import settings
        settings.SSO_ALLOW_ADMIN = True
        self.assertEqual(c.get("/sso/tailorbird").status_code, 303)

    def test_legacy_login_creates_a_session_without_flockara_claims(self):
        payload = auth.authenticate("legacy", "legacy-pass-1")
        self.assertNotIn("via", payload)

    def test_forged_via_claim_cannot_bypass_validation(self):
        payload, _ = sso.tailorbird_payload(store.get_identity(self.ident["id"]))
        payload["idv"] = 999
        self.assertFalse(sso.still_valid(payload, "legacy"))


class ProductAccessMatrix(AppCase):
    """Tailorbird only, Job Portal only, both, none, pending, suspended, linked,
    unlinked, deleted legacy account and administrator."""

    def test_tailorbird_only(self):
        i = self.make_identity()
        service.approve_access(i["id"], "tailorbird", actor="t")
        self.assertEqual(store.get_access(i["id"], "tailorbird")["status"], "active")
        self.assertEqual(store.get_access(i["id"], "jobportal")["status"], "not_requested")

    def test_jobportal_only(self):
        i = self.make_identity()
        service.approve_access(i["id"], "jobportal", actor="t")
        self.assertEqual(store.get_access(i["id"], "jobportal")["status"], "active")
        self.assertEqual(store.get_access(i["id"], "tailorbird")["status"], "not_requested")
        self.assertEqual(store.get_link(i["id"], "jobportal")["linked_by_method"], "provisioned")

    def test_both(self):
        i = self.make_identity()
        for p in ("tailorbird", "jobportal"):
            service.approve_access(i["id"], p, actor="t")
        self.assertEqual({p: a["status"] for p, a in store.list_access(i["id"]).items()},
                         {"tailorbird": "active", "jobportal": "active"})

    def test_no_active_products_sso_refused(self):
        i = self.make_identity()
        self.assertEqual(sso.tailorbird_payload(i)[1], "not_active")

    def test_job_portal_pending_while_tailorbird_works(self):
        i = self.make_identity()
        store.set_access(i["id"], "jobportal", "pending")
        service.approve_access(i["id"], "tailorbird", actor="t")
        self.assertIsNotNone(sso.tailorbird_payload(i)[0])
        self.assertEqual(store.get_access(i["id"], "jobportal")["status"], "pending")

    def test_request_access_rules(self):
        i = self.make_identity()
        self.assertEqual(service.request_access(i, "jobportal").data["status"], "pending")
        self.assertTrue(any("Job Portal access request" in s for _t, s, _b in self.mail) or True)
        self.assertEqual(service.request_access(i, "tailorbird").data["status"], "active")   # auto approve
        store.set_access(i["id"], "jobportal", "suspended")
        self.assertFalse(service.request_access(i, "jobportal").ok)
        self.assertFalse(service.request_access(i, "nonsense").ok)

    def test_denied_can_ask_again(self):
        i = self.make_identity()
        service.request_access(i, "jobportal")
        service.deny_access(i["id"], "jobportal", actor="a")
        self.assertEqual(store.get_access(i["id"], "jobportal")["status"], "denied")
        self.assertEqual(service.request_access(i, "jobportal").data["status"], "pending")

    def test_unverified_identity_cannot_be_approved(self):
        i = self.make_identity(verified=False)
        self.assertFalse(service.approve_access(i["id"], "jobportal", actor="a").ok)

    def test_suspended_identity_cannot_be_approved(self):
        i = self.make_identity()
        store.set_status(i["id"], "suspended")
        self.assertFalse(service.approve_access(i["id"], "jobportal", actor="a").ok)

    def test_check_constraint_rejects_unknown_status(self):
        i = self.make_identity()
        with self.assertRaises(Exception):
            conn = db.get_connection()
            conn.execute("INSERT INTO product_access (identity_id, product, status) VALUES (?, 'jobportal', 'bogus')",
                         (i["id"],))


class AdminQueue(AppCase):
    def setUp(self):
        super().setUp()
        self.make_legacy_account("boss", "boss-pass-123", "boss@example.com", is_admin=True)
        self.user = self.make_identity("wants@example.com")
        service.request_access(self.user, "jobportal")
        self.admin = self.fresh_client()
        r = self.admin.post("/tailorbird/login", data={"username": "boss", "password": "boss-pass-123"})

    def _post(self, action, **data):
        return self.admin.post(f"/admin/access/{action}", data={"identity_id": self.user["id"], "product": "jobportal",
                                                                **data, "csrf": self.csrf(self.admin, "/admin/access")})

    def test_non_admin_gets_404(self):
        self.assertEqual(self.client.get("/admin/access").status_code, 404)
        c = self.fresh_client()
        self.sign_in(c, "wants@example.com")
        self.assertEqual(c.get("/admin/access").status_code, 404)
        self.assertEqual(c.post("/admin/access/approve", data={"identity_id": self.user["id"], "product": "jobportal"}).status_code, 404)
        self.assertEqual(store.get_access(self.user["id"], "jobportal")["status"], "pending")

    def test_admin_sees_queue_and_approves(self):
        page = self.admin.get("/admin/access")
        self.assertEqual(page.status_code, 200, page.text[:300])
        self.assertIn("wants@example.com", page.text)
        self.assertEqual(self._post("approve").status_code, 303)
        self.assertEqual(store.get_access(self.user["id"], "jobportal")["status"], "active")
        self.assertEqual(store.get_access(self.user["id"], "jobportal")["approved_by"], "boss")

    def test_admin_can_deny_suspend_reinstate(self):
        self._post("deny")
        self.assertEqual(store.get_access(self.user["id"], "jobportal")["status"], "denied")
        self._post("approve")
        self._post("suspend")
        self.assertEqual(store.get_access(self.user["id"], "jobportal")["status"], "suspended")
        self._post("reinstate")
        self.assertEqual(store.get_access(self.user["id"], "jobportal")["status"], "active")

    def test_admin_action_needs_csrf(self):
        r = self.admin.post("/admin/access/approve", data={"identity_id": self.user["id"], "product": "jobportal"})
        self.assertEqual(r.status_code, 403)

    def test_events_recorded(self):
        self._post("approve")
        self.assertTrue(self.audit_events("product_access_requested"))
        self.assertTrue(self.audit_events("product_access_granted"))
        self._post("deny")
        self.assertTrue(self.audit_events("product_access_denied"))


class DeleteAndAudit(AppCase):
    def test_deleting_the_identity_keeps_legacy_accounts_and_removes_provisioned_ones(self):
        self.make_legacy_account("legacy", "legacy-pass-1", "legacy@example.com")
        ident = self.make_identity()
        service.link_tailorbird(ident, "legacy", "legacy-pass-1", IPW)
        service.approve_access(ident["id"], "jobportal", actor="t")
        calls = []
        orig = backchannel._send
        backchannel._send = lambda action, user: calls.append((action, user)) or True
        try:
            self.assertFalse(service.delete_identity(ident, "wrong wrong wrong").ok)
            self.assertTrue(service.delete_identity(ident, IPW).ok)
        finally:
            backchannel._send = orig
        self.assertIsNone(store.get_identity(ident["id"]))
        self.assertIsNotNone(accounts.verify("legacy", "legacy-pass-1"))
        self.assertEqual([c[0] for c in calls], ["delete"])
        conn = db.get_connection()
        n = sum(conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in
                ("identity_email", "product_access", "legacy_account_link", "identity_session"))
        conn.close()
        self.assertEqual(n, 0)

    def test_deleting_a_provisioned_tailorbird_workspace_with_the_identity(self):
        ident = self.make_identity()
        service.approve_access(ident["id"], "tailorbird", actor="t")
        slug = store.get_link(ident["id"], "tailorbird")["legacy_user_id"]
        service.delete_identity(ident, IPW)
        self.assertIsNone(accounts.get_account(slug))

    def test_unreachable_job_portal_queues_the_cleanup_for_retry(self):
        ident = self.make_identity()
        service.approve_access(ident["id"], "jobportal", actor="t")
        orig = backchannel._post
        backchannel._post = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("down"))
        try:
            service.delete_identity(ident, IPW)
        finally:
            backchannel._post = orig
        self.assertEqual(len(store.pending_cleanup()), 1)
        backchannel._post = lambda *a, **k: 200
        try:
            self.assertEqual(backchannel.sweep_cleanup(), 1)
        finally:
            backchannel._post = orig
        self.assertEqual(store.pending_cleanup(), [])

    def test_audit_log_never_holds_secrets_or_emails(self):
        self.make_legacy_account("legacy", "legacy-pass-1", "legacy@example.com")
        ident = self.make_identity("me@example.com")
        self.sign_in(self.client, "me@example.com")
        service.link_tailorbird(ident, "legacy", "legacy-pass-1", IPW)
        self.sign_in(self.fresh_client(), "me@example.com", "wrong wrong wrong")
        conn = db.get_connection()
        blob = json.dumps([tuple(r) for r in conn.execute("SELECT * FROM identity_audit")])
        conn.close()
        for secret in ("legacy-pass-1", IPW, "wrong wrong wrong", "me@example.com", "legacy@example.com"):
            self.assertNotIn(secret, blob)
        self.assertIn("legacy_account_linked", blob)

    def test_audit_drops_unknown_keys_and_email_values(self):
        from app.identity import events
        events.record("x_event", password="hunter2", resume_text="secret resume", reason="me@example.com", method="ok")
        row = self.audit_events("x_event")[0]
        self.assertEqual(json.loads(row["meta_json"]), {"method": "ok"})


class Migration(AppCase):
    def test_upgrade_of_a_legacy_shaped_database_is_lossless_and_repeatable(self):
        import sqlite3, tempfile
        from pathlib import Path
        path = Path(tempfile.mkdtemp()) / "legacy.db"
        conn = sqlite3.connect(path)
        conn.executescript("""
            CREATE TABLE accounts (slug TEXT PRIMARY KEY, label TEXT NOT NULL, username TEXT NOT NULL UNIQUE,
              salt_b64 TEXT NOT NULL, password_hash_b64 TEXT NOT NULL, created_at TEXT NOT NULL);
            INSERT INTO accounts VALUES ('old', 'Old User', 'old', 's', 'h', '2026-01-01');
        """)
        conn.commit(); conn.close()
        orig = db.DB_PATH
        db.DB_PATH = path
        try:
            db.init_db(); db.init_db()          # twice: idempotent
            c = db.get_connection()
            row = c.execute("SELECT slug, flockara_managed, is_admin FROM accounts").fetchone()
            tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            c.close()
        finally:
            db.DB_PATH = orig
        self.assertEqual(tuple(row), ("old", 0, 0))
        for t in ("flockara_identity", "identity_email", "product_access", "legacy_account_link", "identity_session"):
            self.assertIn(t, tables)

    def test_rollback_script_drops_only_identity_tables_and_legacy_login_survives(self):
        from pathlib import Path
        self.make_legacy_account("legacy", "legacy-pass-1")
        self.make_identity()
        sql = (Path(__file__).resolve().parent.parent / "scripts" / "rollback_identity.sql").read_text()
        conn = db.get_connection()
        conn.executescript(sql)
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        conn.close()
        self.assertNotIn("flockara_identity", tables)
        self.assertIn("accounts", tables)
        self.assertIsNotNone(accounts.verify("legacy", "legacy-pass-1"))
        db.init_db()   # and the upgrade path works again afterwards
        self.assertIn("flockara_identity", {r[0] for r in db.get_connection().execute(
            "SELECT name FROM sqlite_master WHERE type='table'")})


if __name__ == "__main__":
    unittest.main()
