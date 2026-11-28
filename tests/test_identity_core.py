"""Sign up, email verification, sign in, sessions, CSRF, rate limits, flags."""

import re
import sqlite3
import unittest

from app import db
from app.identity import security as sec
from app.identity import service, store
from tests.base import AppCase


def link_from(mail, path):
    for _to, _subj, body in reversed(mail):
        m = re.search(r"http://testserver(" + re.escape(path) + r"\?token=[\w-]+)", body)
        if m:
            return m.group(1)
    raise AssertionError("no link in mail")


class SignupAndVerify(AppCase):
    def signup(self, client=None, email="new@example.com", password="a long enough password", products=("tailorbird",)):
        client = client or self.client
        token = self.csrf(client, "/signup")
        return client.post("/signup", data={"email": email, "password": password, "name": "New Person",
                                            "product": list(products), "csrf": token})

    def test_signup_creates_pending_identity_and_sends_verification(self):
        r = self.signup(products=("tailorbird", "jobportal"))
        self.assertEqual(r.status_code, 200)
        self.assertIn("Check your email", r.text)
        ident = store.find_by_email("new@example.com")
        self.assertIsNone(ident["email_verified_at"])
        self.assertEqual(store.get_access(ident["id"], "tailorbird")["status"], "pending")
        self.assertEqual(store.get_access(ident["id"], "jobportal")["status"], "pending")
        self.assertEqual(len(self.mail), 1)

    def test_cannot_sign_in_before_verifying(self):
        self.signup()
        r = self.sign_in(self.client, "new@example.com", "a long enough password")
        self.assertEqual(r.status_code, 200)
        self.assertIn("Confirm your email first", r.text)
        self.assertNotIn("fk_id", r.cookies)

    def test_verify_activates_tailorbird_but_jobportal_waits_for_admin(self):
        self.signup(products=("tailorbird", "jobportal"))
        path = link_from(self.mail, "/verify")
        token = path.split("token=")[1]
        c = self.fresh_client()
        page = c.get(path)
        self.assertIn("Confirm email", page.text)
        r = c.post("/verify", data={"token": token, "csrf": self.csrf(c, "/verify?token=" + token)})
        self.assertEqual(r.status_code, 303)
        ident = store.find_by_email("new@example.com")
        self.assertEqual(store.get_access(ident["id"], "tailorbird")["status"], "active")
        self.assertEqual(store.get_access(ident["id"], "jobportal")["status"], "pending")
        # a provisioned Tailorbird workspace exists and cannot be used to sign in the legacy way
        link = store.get_link(ident["id"], "tailorbird")
        self.assertEqual(link["linked_by_method"], "provisioned")
        from app import accounts
        self.assertIsNone(accounts.verify(link["legacy_user_id"], "anything"))
        self.assertIsNone(accounts.verify("new@example.com", "anything"))

    def test_get_of_verify_link_does_not_consume_it(self):
        self.signup()
        path = link_from(self.mail, "/verify")
        for _ in range(3):
            self.fresh_client().get(path)
        c = self.fresh_client()
        r = c.post("/verify", data={"token": path.split("token=")[1], "csrf": self.csrf(c, path)})
        self.assertEqual(r.status_code, 303)

    def test_verify_token_single_use_and_expiry(self):
        self.signup()
        token = link_from(self.mail, "/verify").split("token=")[1]
        self.assertTrue(service.verify_email(token).ok)
        self.assertFalse(service.verify_email(token).ok)  # reused
        ident = store.find_by_email("new@example.com")
        expired = store.create_token(ident["id"], "verify_email", -5, "new@example.com")
        self.assertFalse(service.verify_email(expired).ok)

    def test_reset_token_cannot_verify_email_and_vice_versa(self):
        ident = self.make_identity(verified=False)
        t = store.create_token(ident["id"], "reset_password", 3600, ident["primary_email"])
        self.assertFalse(service.verify_email(t).ok)

    def test_duplicate_signup_looks_identical_and_notifies_owner(self):
        self.make_identity("owner@example.com")
        r1 = self.signup(email="owner@example.com")
        r2 = self.signup(email="fresh@example.com")
        self.assertEqual(r1.status_code, r2.status_code)
        self.assertIn("Check your email", r1.text)
        self.assertTrue(any("already" in b for _t, _s, b in self.mail))

    def test_signup_validation(self):
        for kwargs, expect in [
            (dict(email="nope"), "valid email"),
            (dict(password="short"), "10 characters"),
            (dict(password="password1"), "10 characters"),
            (dict(products=()), "Choose Tailorbird"),
        ]:
            r = self.signup(**kwargs)
            self.assertIn(expect, r.text, kwargs)

    def test_signup_rate_limited_per_ip(self):
        for i in range(10):
            self.signup(email=f"u{i}@example.com")
        r = self.signup(email="late@example.com")
        self.assertIn("Too many", r.text)
        self.assertIsNone(store.find_by_email("late@example.com"))

    def test_tailorbird_auto_approve_can_be_turned_off(self):
        from app import settings
        settings.TAILORBIRD_AUTO_APPROVE = False
        self.signup()
        service.verify_email(link_from(self.mail, "/verify").split("token=")[1])
        ident = store.find_by_email("new@example.com")
        self.assertEqual(store.get_access(ident["id"], "tailorbird")["status"], "pending")


class SignIn(AppCase):
    def setUp(self):
        super().setUp()
        self.ident = self.make_identity()

    def test_success_sets_hardened_cookie_and_redirects_safely(self):
        r = self.sign_in(self.client, next_="/access")
        self.assertEqual(r.status_code, 303)
        self.assertEqual(r.headers["location"], "/access")
        cookie = r.headers["set-cookie"].lower()
        self.assertIn("httponly", cookie)
        self.assertIn("samesite=lax", cookie)
        self.assertEqual(self.client.get("/access").status_code, 200)

    def test_open_redirect_is_blocked(self):
        for bad in ("//evil.example", "https://evil.example", "/\\evil.example", "javascript:alert(1)"):
            c = self.fresh_client()
            r = self.sign_in(c, next_=bad)
            self.assertEqual(r.headers["location"], "/access", bad)

    def test_unknown_user_and_wrong_password_look_the_same(self):
        a = self.sign_in(self.fresh_client(), "user@example.com", "wrong wrong wrong")
        b = self.sign_in(self.fresh_client(), "ghost@example.com", "wrong wrong wrong")
        self.assertIn("not right", a.text)
        self.assertIn("not right", b.text)
        self.assertEqual(a.status_code, b.status_code)

    def test_brute_force_lock_after_five_failures_even_with_right_password(self):
        for _ in range(5):
            self.sign_in(self.fresh_client(), password="bad bad bad bad")
        r = self.sign_in(self.fresh_client())
        self.assertIn("Too many attempts", r.text)
        self.assertNotIn("fk_id", r.headers.get("set-cookie", ""))

    def test_success_clears_failure_counter(self):
        for _ in range(3):
            self.sign_in(self.fresh_client(), password="bad bad bad bad")
        self.assertEqual(self.sign_in(self.fresh_client()).status_code, 303)
        for _ in range(3):
            self.sign_in(self.fresh_client(), password="bad bad bad bad")
        self.assertEqual(self.sign_in(self.fresh_client()).status_code, 303)

    def test_suspended_identity_cannot_sign_in(self):
        store.set_status(self.ident["id"], "suspended")
        r = self.sign_in(self.fresh_client())
        self.assertIn("not available", r.text)

    def test_session_fixation_old_session_is_revoked_on_login(self):
        c = self.fresh_client()
        self.sign_in(c)
        old = c.cookies.get("fk_id")
        self.assertTrue(store.read_session(old))
        # signing in again with the old cookie present must kill it and mint a new one
        c2 = self.fresh_client()
        field = self.csrf(c2)
        c2.cookies.set("fk_id", old)
        r2 = c2.post("/signin", data={"email": "user@example.com", "password": "correct horse 42", "csrf": field})
        new = re.search(r"fk_id=([^;]+)", r2.headers["set-cookie"]).group(1)
        self.assertFalse(store.read_session(old))
        self.assertNotEqual(new, old)
        self.assertTrue(store.read_session(new))

    def test_forged_and_unknown_session_cookies_are_rejected(self):
        c = self.fresh_client()
        c.cookies.set("fk_id", "x" * 43)
        self.assertEqual(c.get("/access").status_code, 303)

    def test_session_expires_absolute_and_idle(self):
        self.sign_in(self.client)
        token = self.client.cookies.get("fk_id")
        conn = db.get_connection()
        conn.execute("UPDATE identity_session SET last_seen_at = ?", (sec.iso(sec.now().replace(year=2020)),))
        conn.commit(); conn.close()
        self.assertIsNone(store.read_session(token))
        self.assertEqual(self.client.get("/access").status_code, 303)

    def test_logout_revokes_server_side(self):
        self.sign_in(self.client)
        token = self.client.cookies.get("fk_id")
        r = self.client.post("/signout", data={"csrf": self.csrf(self.client, "/access")})
        self.assertEqual(r.status_code, 303)
        self.assertIsNone(store.read_session(token))

    def test_session_stores_only_a_hash_of_the_token(self):
        self.sign_in(self.client)
        token = self.client.cookies.get("fk_id")
        conn = db.get_connection()
        ids = [r[0] for r in conn.execute("SELECT id FROM identity_session")]
        conn.close()
        self.assertNotIn(token, ids)
        self.assertIn(sec.sha256(token), ids)

    def test_password_is_stored_scrypt_not_plain(self):
        row = store.get_identity(self.ident["id"])
        self.assertNotIn("correct horse", str(row))
        self.assertTrue(row["password_hash_b64"])


class PasswordReset(AppCase):
    def setUp(self):
        super().setUp()
        self.ident = self.make_identity()

    def test_reset_flow_kills_all_sessions(self):
        c = self.fresh_client()
        self.sign_in(c)
        old = c.cookies.get("fk_id")
        c2 = self.fresh_client()
        t = self.csrf(c2, "/forgot")
        c2.post("/forgot", data={"email": "user@example.com", "csrf": t})
        path = link_from(self.mail, "/reset")
        token = path.split("token=")[1]
        r = c2.post("/reset", data={"token": token, "password": "brand new password 1", "confirm": "brand new password 1",
                                    "csrf": self.csrf(c2, path)})
        self.assertEqual(r.status_code, 303)
        self.assertIsNone(store.read_session(old))          # session invalidation after credential change
        self.assertEqual(self.sign_in(self.fresh_client(), password="brand new password 1").status_code, 303)
        self.assertIn("not right", self.sign_in(self.fresh_client(), password="correct horse 42").text)

    def test_reset_token_is_single_use(self):
        c = self.fresh_client()
        c.post("/forgot", data={"email": "user@example.com", "csrf": self.csrf(c, "/forgot")})
        token = link_from(self.mail, "/reset").split("token=")[1]
        self.assertTrue(service.complete_reset(token, "first new password 1").ok)
        self.assertFalse(service.complete_reset(token, "second new password 2").ok)

    def test_weak_password_does_not_burn_the_link(self):
        c = self.fresh_client()
        c.post("/forgot", data={"email": "user@example.com", "csrf": self.csrf(c, "/forgot")})
        token = link_from(self.mail, "/reset").split("token=")[1]
        self.assertFalse(service.complete_reset(token, "short").ok)
        self.assertTrue(service.complete_reset(token, "a much better password").ok)

    def test_forgot_does_not_reveal_whether_account_exists(self):
        c = self.fresh_client()
        a = c.post("/forgot", data={"email": "user@example.com", "csrf": self.csrf(c, "/forgot")})
        b = c.post("/forgot", data={"email": "ghost@example.com", "csrf": self.csrf(c, "/forgot")})
        self.assertEqual(a.text, b.text)
        self.assertEqual(len(self.mail), 1)

    def test_forgot_is_rate_limited_per_address(self):
        c = self.fresh_client()
        for _ in range(6):
            c.post("/forgot", data={"email": "user@example.com", "csrf": self.csrf(c, "/forgot")})
        self.assertEqual(len(self.mail), 3)

    def test_change_password_revokes_other_sessions_keeps_current(self):
        a, b = self.fresh_client(), self.fresh_client()
        self.sign_in(a); self.sign_in(b)
        r = a.post("/access/password", data={"current": "correct horse 42", "password": "changed password 77",
                                             "confirm": "changed password 77", "csrf": self.csrf(a, "/access")})
        self.assertEqual(r.status_code, 303)
        self.assertEqual(a.get("/access").status_code, 200)   # the current device carries on
        self.assertEqual(b.get("/access").status_code, 303)   # every other device is signed out


class CsrfAndFlags(AppCase):
    def test_post_without_csrf_is_refused(self):
        self.make_identity()
        r = self.client.post("/signin", data={"email": "user@example.com", "password": "correct horse 42"})
        self.assertEqual(r.status_code, 403)
        self.assertNotIn("Traceback", r.text)

    def test_post_with_csrf_for_another_browser_is_refused(self):
        self.make_identity()
        other = self.fresh_client()
        token = self.csrf(other)
        self.csrf(self.client)          # this browser has its own CSRF cookie, just not the one the token was minted for
        r = self.client.post("/signin", data={"email": "user@example.com", "password": "correct horse 42",
                                              "csrf": token})
        self.assertEqual(r.status_code, 403)

    def test_cross_origin_post_is_refused_even_with_valid_token(self):
        self.make_identity()
        token = self.csrf(self.client)
        r = self.client.post("/signin", data={"email": "user@example.com", "password": "correct horse 42",
                                              "csrf": token}, headers={"origin": "https://evil.example"})
        self.assertEqual(r.status_code, 403)

    def test_every_state_changing_identity_route_needs_csrf(self):
        ident = self.make_identity()
        self.sign_in(self.client)
        for path, data in [("/access/request", {"product": "jobportal"}), ("/access/unlink", {"product": "tailorbird"}),
                           ("/access/link/jobportal", {}), ("/access/password", {}), ("/access/signout-all", {}),
                           ("/access/delete", {}), ("/access/primary-email", {}), ("/signout", {}),
                           ("/access/link/tailorbird", {})]:
            r = self.client.post(path, data=data)
            self.assertEqual(r.status_code, 403, path)
        self.assertTrue(store.get_identity(ident["id"]))

    def test_flag_off_hides_everything_and_legacy_login_still_renders(self):
        import os
        os.environ["FLOCKARA_FLAGS"] = ""
        for path in ("/signin", "/signup", "/access", "/forgot", "/connect", "/oauth/authorize"):
            self.assertEqual(self.client.get(path).status_code, 404, path)
        self.assertEqual(self.client.post("/oauth/token", data={}).status_code, 404)
        self.assertEqual(self.client.get("/tailorbird/login").status_code, 200)
        self.assertEqual(self.client.get("/").status_code, 200)

    def test_internal_mode_needs_preview_cookie_or_listed_email(self):
        import os
        os.environ["FLOCKARA_FLAGS"] = "unified_identity=internal"
        os.environ["FLOCKARA_PREVIEW_KEY"] = "letmein-preview-key"
        self.assertEqual(self.client.get("/signin").status_code, 404)
        self.assertEqual(self.client.get("/flockara/preview?key=wrong").status_code, 404)
        r = self.client.get("/flockara/preview?key=letmein-preview-key")
        self.assertEqual(r.status_code, 303)
        self.assertEqual(self.client.get("/signin").status_code, 200)

    def test_emailed_links_open_in_a_browser_without_the_preview_cookie(self):
        import os
        os.environ["FLOCKARA_FLAGS"] = "unified_identity=internal"
        os.environ["FLOCKARA_PREVIEW_KEY"] = "letmein-preview-key"
        ident = self.make_identity(verified=False)
        reset = store.create_token(ident["id"], "reset_password", 3600, ident["primary_email"])
        verify = store.create_token(ident["id"], "verify_email", 3600, ident["primary_email"])
        self.assertEqual(self.client.get("/signin").status_code, 404)              # the sign in page itself stays hidden
        self.assertEqual(self.client.get("/reset?token=" + reset).status_code, 200)
        self.assertEqual(self.client.get("/verify?token=" + verify).status_code, 200)
        for path in ("/reset?token=bogus", "/reset", "/verify?token=" + reset, "/reset?token=" + verify):
            self.assertEqual(self.client.get(path).status_code, 404, path)          # unknown, wrong purpose: still hidden
        c = self.fresh_client()
        tok = self.csrf_for(c, "/reset?token=" + reset)
        r = c.post("/reset", data={"token": reset, "password": "a brand new password 9", "confirm": "a brand new password 9", "csrf": tok})
        self.assertEqual(r.status_code, 303)
        self.assertIn("fk_preview=", r.headers["set-cookie"])                       # now this browser can sign in
        self.assertEqual(c.get("/signin").status_code, 200)
        self.assertEqual(self.client.post("/reset", data={"token": reset, "password": "another password 99", "confirm": "another password 99", "csrf": tok}).status_code, 404)   # a used link is gone

    def test_links_stay_hidden_when_the_feature_is_off(self):
        import os
        os.environ["FLOCKARA_FLAGS"] = ""
        ident = self.make_identity()
        reset = store.create_token(ident["id"], "reset_password", 3600, ident["primary_email"])
        self.assertEqual(self.client.get("/reset?token=" + reset).status_code, 404)

    def test_percentage_flag_is_stable_per_identity(self):
        from app import flags
        import os
        os.environ["FLOCKARA_FLAGS"] = "unified_identity=pct:50"
        results = {flags.enabled("unified_identity", identity_id=f"fid_{i}") for i in range(40)}
        self.assertEqual(results, {True, False})
        self.assertEqual(flags.enabled("unified_identity", identity_id="fid_7"),
                         flags.enabled("unified_identity", identity_id="fid_7"))

    def test_direct_apply_provider_flag_names(self):
        from app import flags
        import os
        os.environ["FLOCKARA_FLAGS"] = "direct_apply=on,direct_apply_greenhouse=off,direct_apply_lever=on"
        self.assertTrue(flags.enabled("direct_apply"))
        self.assertFalse(flags.enabled(flags.provider_flag("greenhouse")))
        self.assertTrue(flags.enabled(flags.provider_flag("Lever")))
        self.assertFalse(flags.enabled("browser_assist"))


if __name__ == "__main__":
    unittest.main()
