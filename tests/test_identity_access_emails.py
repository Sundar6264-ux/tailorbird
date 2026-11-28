"""One email per decision, not one per product (2026-11-04): signing up for both apps sent
the admins two request emails, and approving or denying both sent the person two.

    ./venv/bin/python -m unittest tests.test_identity_access_emails
"""

from app import settings
from app.identity import service, store
from tests.base import AppCase
from tests.test_identity_core import link_from


class AccessEmails(AppCase):
    def setUp(self):
        super().setUp()
        settings.TAILORBIRD_AUTO_APPROVE = False          # both apps wait for an admin
        self.make_legacy_account("boss", email="boss@example.com", is_admin=True)

    def signup_both(self):
        token = self.csrf(self.client, "/signup")
        self.client.post("/signup", data={"email": "new@example.com", "password": "a long enough password",
                                          "name": "New Person", "product": ["tailorbird", "jobportal"], "csrf": token})
        token = link_from(self.mail, "/verify").split("token=")[1]
        self.assertTrue(service.verify_email(token).ok)       # the confirm button calls this
        return store.find_by_email("new@example.com")

    def to(self, addr):
        return [(s, b) for t, s, b in self.mail if t == addr]

    def test_admins_get_one_request_email_naming_both_apps(self):
        self.signup_both()
        (subject, body), = self.to("boss@example.com")
        self.assertEqual(subject, "Flockara: Tailorbird and Job Portal access request")
        self.assertIn("Tailorbird and Job Portal access", body)

    def test_approve_all_sends_one_email_and_opens_both(self):
        ident = self.signup_both()
        before = len(self.to("new@example.com"))
        res = service.approve_all(ident["id"], actor="boss")
        self.assertTrue(res.ok)
        self.assertEqual(sorted(res.data["products"]), ["jobportal", "tailorbird"])
        for p in ("tailorbird", "jobportal"):
            self.assertEqual(store.get_access(ident["id"], p)["status"], "active")
        sent = self.to("new@example.com")[before:]
        self.assertEqual([s for s, _b in sent], ["Your Tailorbird and Job Portal access is ready"])

    def test_deny_all_sends_one_email(self):
        ident = self.signup_both()
        before = len(self.to("new@example.com"))
        self.assertTrue(service.deny_all(ident["id"], actor="boss").ok)
        sent = self.to("new@example.com")[before:]
        self.assertEqual([s for s, _b in sent], ["Your Tailorbird and Job Portal access request"])
        self.assertEqual(store.get_access(ident["id"], "jobportal")["status"], "denied")

    def test_one_app_at_a_time_still_sends_its_own_email(self):
        ident = self.signup_both()
        before = len(self.to("new@example.com"))
        service.approve_access(ident["id"], "jobportal", actor="boss")
        self.assertEqual([s for s, _b in self.to("new@example.com")[before:]], ["Your Job Portal access is ready"])

    def test_nothing_waiting_sends_nothing(self):
        ident = self.signup_both()
        service.approve_all(ident["id"], actor="boss")
        before = len(self.mail)
        self.assertFalse(service.approve_all(ident["id"], actor="boss").ok)
        self.assertFalse(service.deny_all(ident["id"], actor="boss").ok)
        self.assertEqual(len(self.mail), before)


class AdminPageApproveAll(AppCase):
    def setUp(self):
        super().setUp()
        self.make_legacy_account("boss", "boss-pass-123", "boss@example.com", is_admin=True)
        self.user = self.make_identity("wants@example.com")
        service.request_access(self.user, "jobportal")
        settings.TAILORBIRD_AUTO_APPROVE = False
        service.request_access(self.user, "tailorbird")
        self.admin = self.fresh_client()
        self.admin.post("/tailorbird/login", data={"username": "boss", "password": "boss-pass-123"})

    def test_one_row_with_approve_all_and_one_email(self):
        page = self.admin.get("/admin/access").text
        self.assertIn("asked for Tailorbird and Job Portal", page)
        self.assertIn('action="/admin/access/approve-all"', page)
        before = len([1 for t, _s, _b in self.mail if t == "wants@example.com"])
        r = self.admin.post("/admin/access/approve-all", data={"identity_id": self.user["id"],
                                                              "csrf": self.csrf(self.admin, "/admin/access")})
        self.assertEqual(r.status_code, 303)
        sent = [s for t, s, _b in self.mail if t == "wants@example.com"][before:]
        self.assertEqual(sent, ["Your Tailorbird and Job Portal access is ready"])
        self.assertNotIn("approve-all", self.admin.get("/admin/access").text)     # nothing waiting now


if __name__ == "__main__":
    import unittest
    unittest.main()
