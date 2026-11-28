"""The authorization server: Authorization Code with PKCE for Job Portal, and the
link flow where Flockara is the client."""

import base64
import hashlib
import re
import unittest
from urllib.parse import parse_qs, urlencode, urlparse

from app import db, settings
from app.identity import oauth, service, store
from tests.base import AppCase

IPW = "correct horse 42"
REDIRECT = "https://jobs.flockara.com/auth/flockara/callback"


def challenge(v):
    return base64.urlsafe_b64encode(hashlib.sha256(v.encode()).digest()).rstrip(b"=").decode()


class Authorize(AppCase):
    verifier = "v" * 64

    def setUp(self):
        super().setUp()
        self.ident = self.make_identity()
        self.secret = oauth.derive_secret("client:jobportal")

    def params(self, **over):
        p = {"response_type": "code", "client_id": "jobportal", "redirect_uri": REDIRECT, "scope": "openid jobportal",
             "state": "st-1234567890", "nonce": "nonce-1234567890", "code_challenge": challenge(self.verifier),
             "code_challenge_method": "S256"}
        p.update(over)
        return p

    def authorize(self, client=None, **over):
        return (client or self.client).get("/oauth/authorize?" + urlencode(self.params(**over)))

    def signed_in_with_access(self, status="active"):
        self.sign_in(self.client)
        if status == "active":
            service.approve_access(self.ident["id"], "jobportal", actor="t")
        elif status != "not_requested":
            store.set_access(self.ident["id"], "jobportal", status)

    def token(self, code, **over):
        data = {"grant_type": "authorization_code", "code": code, "redirect_uri": REDIRECT, "client_id": "jobportal",
                "client_secret": self.secret, "code_verifier": self.verifier}
        data.update(over)
        return self.client.post("/oauth/token", data=data)

    def code_from(self, r):
        return parse_qs(urlparse(r.headers["location"]).query)["code"][0]

    # -- authorize -----------------------------------------------------------
    def test_unauthenticated_user_is_sent_to_sign_in_and_returns(self):
        r = self.authorize()
        self.assertEqual(r.status_code, 303)
        self.assertTrue(r.headers["location"].startswith("/signin?next=%2Foauth%2Fauthorize"))
        r2 = self.sign_in(self.client, next_=r.headers["location"].split("next=")[1].replace("%2F", "/").replace("%3F", "?"))
        self.assertEqual(r2.status_code, 303)

    def test_exact_redirect_uri_only_and_never_redirected_to_when_wrong(self):
        self.signed_in_with_access()
        for bad in ("https://evil.example/cb", REDIRECT + "/", REDIRECT + "?x=1", "http://jobs.flockara.com/auth/flockara/callback",
                    "https://jobs.flockara.com.evil.example/auth/flockara/callback", ""):
            r = self.authorize(redirect_uri=bad)
            self.assertEqual(r.status_code, 400, bad)
            self.assertNotIn("location", r.headers)

    def test_unknown_client_rejected(self):
        self.signed_in_with_access()
        self.assertEqual(self.authorize(client_id="other").status_code, 400)

    def test_pkce_required_and_only_s256(self):
        self.signed_in_with_access()
        for over in ({"code_challenge_method": "plain"}, {"code_challenge": ""}, {"code_challenge": "short"},
                     {"response_type": "token"}, {"state": ""}, {"nonce": ""}):
            r = self.authorize(**over)
            self.assertEqual(r.status_code, 303, over)
            self.assertIn("error=invalid_request", r.headers["location"], over)
            self.assertNotIn("code=", r.headers["location"])

    def test_access_states_block_the_code(self):
        for status in ("not_requested", "pending", "denied", "suspended"):
            with self.subTest(status=status):
                self.setUp()
                self.signed_in_with_access(status)
                r = self.authorize()
                self.assertEqual(r.status_code, 200)
                self.assertNotIn("code=", r.text)
                self.assertNotIn("location", r.headers)

    def test_active_access_returns_code_and_state(self):
        self.signed_in_with_access()
        r = self.authorize()
        self.assertEqual(r.status_code, 303)
        q = parse_qs(urlparse(r.headers["location"]).query)
        self.assertEqual(q["state"], ["st-1234567890"])
        self.assertTrue(q["code"][0])
        self.assertTrue(r.headers["location"].startswith(REDIRECT))

    def test_code_is_stored_hashed(self):
        self.signed_in_with_access()
        code = self.code_from(self.authorize())
        conn = db.get_connection()
        stored = [r[0] for r in conn.execute("SELECT code_hash FROM oauth_code")]
        conn.close()
        self.assertNotIn(code, stored)

    # -- token ---------------------------------------------------------------
    def test_full_exchange_returns_identity_claims_and_no_store_headers(self):
        self.signed_in_with_access()
        r = self.token(self.code_from(self.authorize()))
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.headers["cache-control"], "no-store")
        body = r.json()
        self.assertEqual(body["sub"], self.ident["id"])
        self.assertEqual(body["nonce"], "nonce-1234567890")
        self.assertEqual(body["product"], "jobportal")
        self.assertTrue(body["legacy_user_id"].startswith("fk-"))
        self.assertTrue(body["email_verified"])

    def test_code_is_single_use_and_reuse_is_audited(self):
        self.signed_in_with_access()
        code = self.code_from(self.authorize())
        self.assertEqual(self.token(code).status_code, 200)
        self.assertEqual(self.token(code).status_code, 400)
        self.assertTrue(self.audit_events("oauth_code_reused"))

    def test_expired_code_is_rejected(self):
        self.signed_in_with_access()
        code = self.code_from(self.authorize())
        conn = db.get_connection()
        conn.execute("UPDATE oauth_code SET expires_at = '2020-01-01T00:00:00Z'")
        conn.commit(); conn.close()
        self.assertEqual(self.token(code).status_code, 400)

    def test_wrong_verifier_wrong_redirect_wrong_secret(self):
        self.signed_in_with_access()
        code = self.code_from(self.authorize())
        self.assertEqual(self.token(code, code_verifier="w" * 64).status_code, 400)
        # a failed attempt burned the code: even the right verifier cannot use it now
        self.assertEqual(self.token(code).status_code, 400)
        code = self.code_from(self.authorize())
        self.assertEqual(self.token(code, redirect_uri="https://evil.example/cb").status_code, 400)
        code = self.code_from(self.authorize())
        self.assertEqual(self.token(code, client_secret="nope").status_code, 401)

    def test_access_revoked_between_authorize_and_token(self):
        self.signed_in_with_access()
        code = self.code_from(self.authorize())
        service.suspend_access(self.ident["id"], "jobportal", actor="a")
        self.assertEqual(self.token(code).status_code, 403)

    def test_grant_types_other_than_authorization_code_are_refused(self):
        self.signed_in_with_access()
        for gt in ("password", "implicit", "refresh_token", "client_credentials"):
            self.assertEqual(self.token("x", grant_type=gt).status_code, 400, gt)

    def test_missing_shared_secret_disables_the_provider_safely(self):
        settings.FLOCKARA_SHARED_SECRET = ""
        self.assertEqual(oauth.clients(), {})
        self.signed_in_with_access()
        self.assertEqual(self.authorize().status_code, 400)

    def test_token_endpoint_is_rate_limited(self):
        for _ in range(60):
            self.token("x")
        self.assertEqual(self.token("x").status_code, 429)

    def test_derived_secrets_differ_per_purpose(self):
        a, b, c = (oauth.derive_secret(p) for p in ("client:jobportal", "client:flockara-link", "backchannel"))
        self.assertEqual(len({a, b, c}), 3)

    def test_token_endpoint_404_when_flag_off(self):
        import os
        os.environ["FLOCKARA_FLAGS"] = ""
        self.assertEqual(self.token("x").status_code, 404)


class LinkJobPortal(AppCase):
    """Flockara as the OAuth client. The Job Portal side is stubbed here and
    exercised for real in job-portal's own tests."""

    def setUp(self):
        super().setUp()
        self.ident = self.make_identity()
        self.sign_in(self.client)
        self.calls = []
        self._orig = service._jp_token_post
        service._jp_token_post = self._fake_exchange
        self.answer = {"legacy_user_id": "jp-user", "email": "jp@example.com", "verified": True}

    def tearDown(self):
        service._jp_token_post = self._orig
        super().tearDown()

    def _fake_exchange(self, data):
        self.calls.append(data)
        return self.answer

    def start(self, client=None):
        c = client or self.client
        return c.post("/access/link/jobportal", data={"csrf": self.csrf(c, "/access")})

    def test_start_redirects_to_job_portal_with_pkce_and_binds_the_browser(self):
        r = self.start()
        self.assertEqual(r.status_code, 303)
        u = urlparse(r.headers["location"])
        self.assertEqual(f"{u.scheme}://{u.netloc}{u.path}", "https://jobs.flockara.com/flockara/link/authorize")
        q = parse_qs(u.query)
        self.assertEqual(q["code_challenge_method"], ["S256"])
        self.assertEqual(q["client_id"], ["flockara"])
        self.assertIn("fk_link=", r.headers["set-cookie"])
        self.assertNotIn("code_verifier", u.query)

    def callback(self, client, r_start, state=None, code="abc"):
        q = parse_qs(urlparse(r_start.headers["location"]).query)
        return client.get("/link/jobportal/callback?" + urlencode({"code": code, "state": state or q["state"][0]}))

    def test_happy_path_links_and_activates_and_rotates_session(self):
        r = self.start()
        before = self.client.cookies.get("fk_id")
        cb = self.callback(self.client, r)
        self.assertEqual(cb.status_code, 303, cb.text[:200])
        link = store.get_link(self.ident["id"], "jobportal")
        self.assertEqual((link["legacy_user_id"], link["linked_by_method"]), ("jp-user", "password_both"))
        self.assertEqual(store.get_access(self.ident["id"], "jobportal")["status"], "active")
        self.assertIsNone(store.read_session(before))
        self.assertEqual(self.calls[0]["client_id"], "flockara")
        self.assertEqual(len(self.calls[0]["code_verifier"]), 64)   # 48 bytes urlsafe

    def test_callback_from_a_different_browser_is_refused_link_csrf(self):
        """The attack: attacker starts a link and feeds the callback URL to a victim."""
        r = self.start()
        victim = self.fresh_client()
        self.make_identity("victim@example.com")
        self.sign_in(victim, "victim@example.com")
        cb = self.callback(victim, r)            # victim has no fk_link cookie
        self.assertEqual(cb.status_code, 200)
        self.assertIsNone(store.get_link(self.ident["id"], "jobportal"))
        self.assertEqual(self.calls, [])
        # and a victim carrying the attacker's flow cookie but their own session is refused too
        victim.cookies.set("fk_link", re.search(r"fk_link=([^;]+)", r.headers["set-cookie"]).group(1))
        cb = self.callback(victim, r)
        self.assertEqual(self.calls, [])
        self.assertIsNone(store.link_owner("jobportal", "jp-user"))

    def test_state_mismatch_replay_and_missing_cookie(self):
        r = self.start()
        self.assertEqual(self.callback(self.client, r, state="forged").status_code, 200)
        self.assertEqual(self.calls, [])
        # the flow is one use: a correct callback after a bad one still needs a fresh start
        r = self.start()
        self.assertEqual(self.callback(self.client, r).status_code, 303)
        again = self.callback(self.client, r)
        self.assertEqual(again.status_code, 200)
        self.assertEqual(len(self.calls), 1)

    def test_expired_flow_is_refused(self):
        r = self.start()
        conn = db.get_connection()
        conn.execute("UPDATE link_flow SET expires_at = '2020-01-01T00:00:00Z'")
        conn.commit(); conn.close()
        self.assertEqual(self.callback(self.client, r).status_code, 200)
        self.assertIsNone(store.get_link(self.ident["id"], "jobportal"))

    def test_conflicting_owner_is_blocked_without_disclosure(self):
        other = self.make_identity("other@example.com")
        store.create_link(other["id"], "jobportal", "jp-user", "password_both")
        r = self.start()
        cb = self.callback(self.client, r)
        self.assertEqual(cb.status_code, 200)
        self.assertIn("could not connect", cb.text)
        self.assertNotIn("other@example.com", cb.text)
        self.assertEqual(store.link_owner("jobportal", "jp-user"), other["id"])

    def test_job_portal_failure_is_reported_humanely(self):
        self.answer = None
        r = self.start()
        cb = self.callback(self.client, r)
        self.assertIn("could not confirm", cb.text)
        self.assertNotIn("Traceback", cb.text)

    def test_user_cancelled_at_job_portal(self):
        r = self.start()
        cb = self.client.get("/link/jobportal/callback?error=access_denied&state=x")
        self.assertIn("cancelled", cb.text)
        self.assertIsNone(store.get_link(self.ident["id"], "jobportal"))

    def test_callback_requires_flockara_session(self):
        r = self.start()
        anon = self.fresh_client()
        cb = anon.get("/link/jobportal/callback?code=a&state=b")
        self.assertEqual(cb.status_code, 303)
        self.assertTrue(cb.headers["location"].startswith("/signin"))

    def test_unlink_jobportal_revokes_via_backchannel(self):
        from app.identity import backchannel
        r = self.start(); self.callback(self.client, r)
        sent = []
        orig = backchannel._send
        backchannel._send = lambda action, user: sent.append((action, user)) or True
        try:
            self.assertTrue(service.unlink(store.get_identity(self.ident["id"]), "jobportal", IPW).ok)
        finally:
            backchannel._send = orig
        self.assertEqual(sent, [("revoke", "jp-user")])

    def test_backchannel_signature_is_a_keyed_hmac_over_timestamp_and_body(self):
        from app.identity import backchannel
        secret = oauth.derive_secret("backchannel")
        a = backchannel.sign(secret, "100", b'{"a":1}')
        self.assertNotEqual(a, backchannel.sign(secret, "101", b'{"a":1}'))
        self.assertNotEqual(a, backchannel.sign(secret, "100", b'{"a":2}'))
        self.assertNotEqual(a, backchannel.sign("x" * 64, "100", b'{"a":1}'))


if __name__ == "__main__":
    unittest.main()
