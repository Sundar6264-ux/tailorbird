"""The Workspace Settings page: the account's API key (save, unlock, remove) and
automatic fit checks, in the Workspace rather than only on Tailorbird's dashboard.

    ./venv/bin/python -m unittest tests.test_workspace_settings
"""

from __future__ import annotations

import json
import unittest

from app import account_keys, db, session_store
from app.identity import store as id_store
from app.intelligence import access as fit_access
from app.workspace import settings_routes
from tests.base import WorkspaceCase

KEY = "sk-ant-api03-" + "x" * 32


class SettingsPage(WorkspaceCase):
    flags_env = "unified_identity=on,workspace_navigation=on,application_queue=on,screening_profile=on,fit_intelligence=on"

    def setUp(self):
        super().setUp()
        self.me = self.make_workspace_user()
        self.slug = id_store.get_link(self.me["id"], "tailorbird")["legacy_user_id"]
        self.sign_in(self.client, "ws@example.com", next_="/workspace")
        self._verify = account_keys.verify
        account_keys.verify = lambda key: None if key.startswith("sk-ant-") else "That does not look like an Anthropic key."

    def tearDown(self):
        account_keys.verify = self._verify
        super().tearDown()

    def post(self, path, **data):
        page = self.client.get("/workspace/settings")
        csrf = page.text.split('name="csrf" value="')[1].split('"')[0]
        return self.client.post(path, data={"csrf": csrf, **data})

    def test_the_page_is_in_the_workspace_nav_and_explains_what_the_key_pays_for(self):
        r = self.client.get("/workspace/settings")
        self.assertEqual(r.status_code, 200)
        self.assertIn("Your API key", r.text)
        self.assertIn("/workspace/settings", self.client.get("/workspace/screening").text)   # nav links to it
        self.assertIn("No key saved", r.text)
        self.assertIn("Screening Q&amp;A", r.text)

    def test_a_key_is_saved_encrypted_unlocked_for_the_session_and_removable(self):
        r = self.post("/workspace/settings/key", api_key=KEY, passphrase="a good passphrase")
        self.assertEqual(r.status_code, 303)
        self.assertEqual(account_keys.status(self.slug), "locked")
        conn = db.get_connection()
        raw = json.dumps([tuple(x) for x in conn.execute("SELECT * FROM account_api_keys")])
        conn.close()
        self.assertNotIn(KEY, raw)                                    # encrypted at rest
        self.assertEqual(session_store.find_account_key(self.slug), KEY)
        page = self.client.get("/workspace/settings").text
        self.assertIn("Unlocked", page)
        self.assertIn(KEY[-4:], page)
        self.post("/workspace/settings/key/forget")
        self.assertEqual(account_keys.status(self.slug), "none")
        self.assertIsNone(session_store.find_account_key(self.slug))

    def test_a_bad_key_or_a_short_passphrase_is_refused(self):
        self.post("/workspace/settings/key", api_key="nope", passphrase="a good passphrase")
        self.assertEqual(account_keys.status(self.slug), "none")
        self.post("/workspace/settings/key", api_key=KEY, passphrase="short")
        self.assertEqual(account_keys.status(self.slug), "none")
        self.assertIn("error=", self.post("/workspace/settings/key", api_key=KEY, passphrase="short").headers["location"])

    def test_unlocking_needs_the_passphrase(self):
        self.post("/workspace/settings/key", api_key=KEY, passphrase="a good passphrase")
        session_store.clear_session(settings_routes._session_key_id(self.client.cookies.get("fk_id", "")))
        for sid in list(session_store._STORE):
            session_store.clear_session(sid)
        self.assertIsNone(session_store.find_account_key(self.slug))
        r = self.post("/workspace/settings/key/unlock", passphrase="wrong one")
        self.assertIn("error=", r.headers["location"])
        self.assertIsNone(session_store.find_account_key(self.slug))
        self.post("/workspace/settings/key/unlock", passphrase="a good passphrase")
        self.assertEqual(session_store.find_account_key(self.slug), KEY)

    def test_fit_checks_need_an_unlocked_key_and_store_it_with_consent(self):
        r = self.post("/workspace/settings/fit", enabled="1")
        self.assertIn("Unlock+your+API+key+first", r.headers["location"].replace("%20", "+"))
        self.assertFalse(fit_access.auto_on(self.slug))
        self.post("/workspace/settings/key", api_key=KEY, passphrase="a good passphrase")
        self.post("/workspace/settings/fit", enabled="1")
        self.assertTrue(fit_access.auto_on(self.slug))
        self.assertEqual(fit_access.background_key(self.slug), KEY)   # stored only on this explicit press
        page = self.client.get("/workspace/settings").text
        self.assertIn("Automatic job fit checks", page)
        self.assertIn("a day", page)
        self.post("/workspace/settings/fit", enabled="0")
        self.assertFalse(fit_access.auto_on(self.slug))
        self.assertIsNone(fit_access.background_key(self.slug))       # the copy goes with it

    def test_signed_out_and_csrf(self):
        c = self.fresh_client()
        self.assertEqual(c.get("/workspace/settings").status_code, 303)
        r = self.client.post("/workspace/settings/key", data={"csrf": "wrong", "api_key": KEY, "passphrase": "aaaaaaaa"})
        self.assertEqual(r.status_code, 403)
        self.assertEqual(account_keys.status(self.slug), "none")


if __name__ == "__main__":
    unittest.main()


class RunSettingsOnTheConfirmPage(WorkspaceCase):
    """The Workspace confirm page had no run settings at all, so every run used
    the server defaults (high effort, a rescore pass) and the person could
    neither see nor change them (owner report, 2026-09-24)."""

    flags_env = "unified_identity=on,workspace_navigation=on,application_queue=on,screening_profile=on"

    def setUp(self):
        super().setUp()
        self.me = self.make_workspace_user()
        self.sign_in(self.client, "ws@example.com", next_="/workspace")

    def test_the_panel_is_collapsed_and_says_what_the_defaults_are(self):
        from tests.base import JOB
        iid = self.stage(self.me, JOB)
        page = self.client.get(f"/workspace/intake/{iid}").text
        self.assertIn("Run settings", page)
        self.assertIn("effort: high", page)              # the default, stated in the summary
        self.assertIn("second opinion: off", page)       # off by default in Workspace since 2026-11-05
        self.assertIn('<option value="before_only" selected>', page)
        self.assertIn("<details", page[page.index("Run settings") - 200:page.index("Run settings")])
        self.assertIn("about half the cost of high", page)

    def test_what_the_person_picks_reaches_the_run(self):
        from app import db
        from app.workspace import routes as ws
        self.assertEqual(ws._run_settings({"effort": "medium", "scoring": "before_only"}),
                         {"effort": "medium", "scoring": "before_only"})
        self.assertEqual(ws._run_settings({"effort": "", "scoring": ""}), {})    # nothing chosen keeps the defaults
        from app import routes as _routes
        chosen = _routes._panel_values_from_form({"effort": "medium", "scoring": "before_only"})
        self.assertEqual(chosen["effort"], "medium")
        self.assertEqual(chosen["scoring"], "before_only")
        default = _routes._panel_values_from_form({})
        self.assertEqual(default["effort"], "high")

    def test_the_defaults_shown_are_the_ones_actually_used(self):
        from app import panel, routes as _routes
        from app.workspace import routes as ws
        from app.workspace import tailoring
        shown = ws._run_defaults()
        used = _routes._panel_values_from_form({"scoring": tailoring.WORKSPACE_SCORING_DEFAULT})
        self.assertEqual(shown["effort"], used["effort"])
        self.assertEqual(shown["rescore"], used["scoring"] == panel.SCORE_BOTH)


class FlockaraLinkOpensTheWorkspace(WorkspaceCase):
    """The Flockara link in Tailorbird and Job Portal always opened the public
    home page, even for someone signed in (owner report, 2026-09-24)."""

    flags_env = "unified_identity=on,workspace_navigation=on,application_queue=on"

    def test_signed_in_goes_to_the_workspace_signed_out_to_the_home_page(self):
        self.make_workspace_user()
        anon = self.fresh_client()
        r = anon.get("/flockara", follow_redirects=False)
        self.assertEqual((r.status_code, r.headers["location"]), (303, "/"))
        self.sign_in(self.client, "ws@example.com", next_="/workspace")
        r = self.client.get("/flockara", follow_redirects=False)
        self.assertEqual((r.status_code, r.headers["location"]), (303, "/workspace"))

    def test_the_run_settings_panel_offers_batch_settings(self):
        from tests.base import JOB
        me = self.make_workspace_user()
        self.sign_in(self.client, "ws@example.com", next_="/workspace")
        page = self.client.get(f"/workspace/intake/{self.stage(me, JOB)}").text
        self.assertIn('name="processing_mode"', page)
        self.assertIn('name="cache_choice"', page)
        self.assertIn("processing: batch", page)
