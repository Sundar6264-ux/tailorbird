"""The administrator's Flockara accounts page, the counterpart of Tailorbird's
Manage accounts and Job Portal's admin users (owner request, 2026-09-24).

    ./venv/bin/python -m unittest tests.test_identity_admin
"""

from __future__ import annotations

import unittest

from app.identity import service, store
from tests.base import AppCase


class FlockaraAccounts(AppCase):
    def setUp(self):
        super().setUp()
        self.make_legacy_account("boss", "boss-pass-123", "boss@example.com", is_admin=True)
        self.user = self.make_identity("person@example.com")
        self.admin = self.fresh_client()
        self.admin.post("/tailorbird/login", data={"username": "boss", "password": "boss-pass-123"})

    def act(self, action, identity_id=None, **data):
        csrf = self.csrf(self.admin, "/admin/flockara-accounts")
        return self.admin.post(f"/admin/flockara-accounts/{identity_id or self.user['id']}/{action}",
                               data={"csrf": csrf, **data})

    def test_only_admins_and_csrf(self):
        self.assertEqual(self.client.get("/admin/flockara-accounts").status_code, 404)
        c = self.fresh_client()
        self.sign_in(c, "person@example.com")
        self.assertEqual(c.get("/admin/flockara-accounts").status_code, 404)
        r = self.admin.post(f"/admin/flockara-accounts/{self.user['id']}/suspend", data={"csrf": "wrong"})
        self.assertEqual(r.status_code, 403)
        self.assertEqual(store.get_identity(self.user["id"])["status"], "active")

    def test_list_and_search(self):
        self.make_identity("other@example.com")
        page = self.admin.get("/admin/flockara-accounts")
        self.assertEqual(page.status_code, 200, page.text[:300])
        self.assertIn("person@example.com", page.text)
        self.assertIn("other@example.com", page.text)
        found = self.admin.get("/admin/flockara-accounts?q=PERSON").text
        self.assertIn("person@example.com", found)
        self.assertNotIn("other@example.com", found)
        self.assertIn("0 accounts matching", self.admin.get("/admin/flockara-accounts?q=%25").text)   # a literal %, not a wildcard

    def test_pause_ends_sessions_and_restore(self):
        c = self.fresh_client()
        self.sign_in(c, "person@example.com")
        self.assertEqual(c.get("/access").status_code, 200)
        r = self.act("suspend")
        self.assertEqual(r.status_code, 303)
        self.assertIn("notice=", r.headers["location"])
        self.assertEqual(store.get_identity(self.user["id"])["status"], "suspended")
        self.assertEqual(c.get("/access").status_code, 303)                 # signed out
        self.assertFalse(service.sign_in("person@example.com", "correct horse 42", "1.2.3.4").ok)
        self.act("reinstate")
        self.assertEqual(store.get_identity(self.user["id"])["status"], "active")
        self.assertTrue(service.sign_in("person@example.com", "correct horse 42", "1.2.3.5").ok)

    def test_sign_in_link_is_an_invitation_until_first_sign_in_then_a_reset(self):
        self.act("send-link")
        self.assertIn("Set up your Flockara sign in", self.mail[-1][1])
        store.touch_login(self.user["id"])
        self.act("send-link")
        self.assertEqual(self.mail[-1][0], "person@example.com")
        self.assertIn("Reset your Flockara password", self.mail[-1][1])
        self.assertIn("/reset?token=", self.mail[-1][2])

    def test_rename_and_sign_out_everywhere(self):
        self.act("rename", display_name="  New   Name ")
        self.assertEqual(store.get_identity(self.user["id"])["display_name"], "New Name")
        c = self.fresh_client()
        self.sign_in(c, "person@example.com")
        self.act("sign-out")
        self.assertEqual(c.get("/access").status_code, 303)

    def test_delete_needs_the_exact_email(self):
        r = self.act("delete", confirm_email="nope@example.com")
        self.assertIn("error=", r.headers["location"])
        self.assertIsNotNone(store.get_identity(self.user["id"]))
        self.act("delete", confirm_email="Person@Example.com")
        self.assertIsNone(store.get_identity(self.user["id"]))

    def test_the_admin_cannot_pause_or_delete_their_own_flockara_account(self):
        mine = self.make_identity("boss@example.com")
        store.create_link(mine["id"], "tailorbird", "boss", "admin")
        self.act("suspend", mine["id"])
        self.act("delete", mine["id"], confirm_email="boss@example.com")
        self.assertEqual(store.get_identity(mine["id"])["status"], "active")
        page = self.admin.get("/admin/flockara-accounts").text
        self.assertIn(">You<", page)

    def test_linked_from_the_tailorbird_admin_pages(self):
        self.assertIn("/admin/flockara-accounts", self.admin.get("/tailorbird/account").text)
        self.assertIn("/admin/flockara-accounts", self.admin.get("/tailorbird/admin/accounts").text)


if __name__ == "__main__":
    unittest.main()
