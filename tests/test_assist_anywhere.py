"""The extension on any site (2026-09-21): matching rules served by Flockara, "Use this page" for hosts the
session did not name, sessions that stay open while used, profile mode through a connected browser, and the
opt-in page outline. Builds on tests/test_assist.py's fixtures."""

import json
from datetime import datetime, timedelta, timezone

from app import assist, db, settings
from app.identity import security as sec
from app.workspace import screening
from tests.test_assist import EXT, ROOT, AssistBase


def iso(dt):
    return dt.replace(microsecond=0).isoformat().replace("+00:00", "Z")


class Rules(AssistBase):
    def test_config_is_public_and_serves_the_same_rules_the_extension_ships(self):
        r = self.client.get("/api/assist/config?ext=1.0.0", headers={"origin": f"chrome-extension://{EXT}"})
        self.assertEqual(r.status_code, 200)
        c = r.json()
        self.assertEqual(c["rules"], json.loads((ROOT / "rules.json").read_text()))
        self.assertEqual(c["rules"]["schema"], 1)
        self.assertFalse(c["disabled"]); self.assertEqual(c["min_version"], assist.EXTENSION_MIN_VERSION)
        self.assertEqual(r.headers["access-control-allow-origin"], f"chrome-extension://{EXT}")
        self.assertIn("max-age", r.headers["cache-control"])

    def test_config_says_disabled_when_the_flag_is_off(self):
        import os
        os.environ["FLOCKARA_FLAGS"] = "unified_identity=on,workspace_navigation=on,application_queue=on,screening_profile=on"
        self.assertTrue(self.client.get("/api/assist/config").json()["disabled"])

    def test_rules_file_is_valid_and_every_pattern_compiles(self):
        import re
        rules = json.loads((ROOT / "rules.json").read_text())
        for key, r in rules["keys"].items():
            for field in ("exact", "label", "not", "name"):
                for p in r.get(field, []):
                    re.compile(p, re.I)
                    self.assertLessEqual(len(p), 300, key)
        for c in rules["confirm"]:
            re.compile(c["host"]); re.compile(c["text"])
        # every answer key the rules know is one Flockara can actually hold
        known = set(screening.CATALOG) | {"first_name", "last_name"}
        composed = {k for k, r in rules["keys"].items() if r.get("compose") and k not in known}
        self.assertLessEqual(set(rules["keys"]) - composed, known)
        # an answer built from saved ones ("location" from city and state) is built only from real answers
        for k in composed:
            self.assertLessEqual(set(re.findall(r"\{([a-z0-9_]+)\}", " ".join(rules["keys"][k]["compose"]))), known, k)
        # sensitive questions are never matched: no rule key is a sensitive catalog entry
        self.assertFalse({k for k in rules["keys"] if k in screening.CATALOG and screening.CATALOG[k]["category"] == "sensitive"})


class UseThisPage(AssistBase):
    def add(self, token, host):
        return self.client.post(f"/api/assist/hosts?host={host}", content=b"{}", headers={"authorization": f"Bearer {token}", "origin": f"chrome-extension://{EXT}"})

    def test_a_named_host_is_added_and_then_works(self):
        t, hosts = self.start()
        self.assertEqual(self.get(t, host="careers.acme.com").json()["error"], "host_not_allowed")
        r = self.add(t, "careers.acme.com")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.get(t, host="careers.acme.com").status_code, 200)
        conn = db.get_connection(); ev = conn.execute("SELECT host FROM assist_event WHERE kind = 'host_added'").fetchall(); conn.close()
        self.assertEqual([e["host"] for e in ev], ["careers.acme.com"])

    def test_blocked_hosts_ip_addresses_and_junk_are_refused(self):
        t, _ = self.start()
        for bad in ("flockara.com", "localhost", "10.0.0.5", "bad host", "", "-x.com", "a" * 300):
            with self.subTest(bad=bad):
                self.assertEqual(self.add(t, bad).status_code, 400)

    def test_a_session_can_add_only_a_few_hosts(self):
        t, _ = self.start()
        for i in range(assist.MAX_EXTRA_HOSTS):
            self.assertEqual(self.add(t, f"h{i}.example.com").status_code, 200)
        self.assertEqual(self.add(t, "one-more.example.com").json()["error"], "too_many_hosts")

    def test_an_ended_session_cannot_add_hosts(self):
        t, _ = self.start()
        assist.revoke(self.appl["id"], self.me["id"])
        self.assertEqual(self.add(t, "careers.acme.com").status_code, 401)
        self.assertEqual(self.add("x" * 40, "careers.acme.com").status_code, 401)


class Sliding(AssistBase):
    def test_use_extends_the_session_but_never_past_four_hours(self):
        t, _ = self.start()
        conn = db.get_connection()
        soon = iso(datetime.now(timezone.utc) + timedelta(minutes=2))
        conn.execute("UPDATE assist_session SET expires_at = ?", (soon,)); conn.commit()
        r = self.get(t)
        self.assertEqual(r.status_code, 200)
        self.assertGreater(r.json()["expires_in"], 50 * 60)
        # started almost four hours ago: extended only up to the cap
        old = iso(datetime.now(timezone.utc) - timedelta(hours=3, minutes=55))
        conn.execute("UPDATE assist_session SET created_at = ?, expires_at = ?", (old, soon)); conn.commit(); conn.close()
        r = self.get(t)
        self.assertLessEqual(r.json()["expires_in"], 5 * 60 + 5)

    def test_an_expired_session_is_not_revived(self):
        t, _ = self.start()
        conn = db.get_connection()
        conn.execute("UPDATE assist_session SET expires_at = ?", (iso(datetime.now(timezone.utc) - timedelta(seconds=1)),)); conn.commit(); conn.close()
        self.assertEqual(self.get(t).status_code, 401)


class ProfileMode(AssistBase):
    def device(self):
        token, days = assist.connect_device(self.me, "Test browser")
        return token

    def test_profile_package_has_only_stable_answers_and_no_resume(self):
        screening.set_application_answer(self.appl["id"], "gender", "Private")   # sensitive answers cannot even be saved to the profile
        t = self.device()
        r = self.get(t, path="/api/assist/profile", host="jobs.anywhere.example")
        self.assertEqual(r.status_code, 200, r.text)
        p = r.json()
        keys = {i["key"] for i in p["items"]}
        self.assertIn("email", keys); self.assertIn("work_authorization", keys)
        for never in ("salary_expectation", "start_date", "why_company", "why_role", "gender"):
            self.assertNotIn(never, keys)
        self.assertIsNone(p["resume"]); self.assertEqual(p["fill_kinds"], ["stable"]); self.assertEqual(p["mode"], "profile")
        self.assertNotIn("Private", json.dumps(p))

    def test_revoked_expired_or_unknown_devices_get_nothing(self):
        t = self.device()
        conn = db.get_connection(); did = conn.execute("SELECT id FROM assist_device").fetchone()["id"]; conn.close()
        self.assertEqual(assist.revoke_device(self.me["id"], did), 1)
        self.assertEqual(self.get(t, path="/api/assist/profile", host="x.example").status_code, 401)
        t2 = self.device()
        conn = db.get_connection(); conn.execute("UPDATE assist_device SET expires_at = ? WHERE revoked_at IS NULL", (iso(datetime.now(timezone.utc) - timedelta(seconds=1)),)); conn.commit(); conn.close()
        self.assertEqual(self.get(t2, path="/api/assist/profile", host="x.example").status_code, 401)
        self.assertEqual(self.get("y" * 40, path="/api/assist/profile", host="x.example").status_code, 401)

    def test_an_application_token_is_not_a_device_token_and_back(self):
        t_app, _ = self.start()
        self.assertEqual(self.get(t_app, path="/api/assist/profile", host="x.example").status_code, 401)
        t_dev = self.device()
        self.assertEqual(self.get(t_dev).status_code, 401)

    def test_profile_reports_keep_no_values(self):
        t = self.device()
        r = self.client.post("/api/assist/profile/report?host=x.example", content=json.dumps({"kind": "fill_report", "filled": [{"key": "email", "confidence": "high", "value": "ada@example.com"}], "values": {"email": "ada@example.com"}}).encode(),
                             headers={"authorization": f"Bearer {t}", "origin": f"chrome-extension://{EXT}"})
        self.assertEqual(r.status_code, 200)
        conn = db.get_connection(); rows = [dict(x) for x in conn.execute("SELECT * FROM assist_profile_event")]; conn.close()
        self.assertEqual(len(rows), 1); self.assertNotIn("ada@example.com", json.dumps(rows))
        # kinds that only make sense for an application are refused
        r2 = self.client.post("/api/assist/profile/report?host=x.example", content=b'{"kind": "confirmation_detected"}', headers={"authorization": f"Bearer {t}"})
        self.assertEqual(r2.status_code, 400)

    def test_connect_page_needs_csrf_and_lists_and_revokes_browsers(self):
        self.sign_in(self.client, "ws@example.com", next_="/workspace")
        page = self.client.get("/workspace/extension")
        self.assertEqual(page.status_code, 200)
        self.assertIn("Browser extension", page.text)
        self.assertEqual(self.client.post("/workspace/extension/connect", data={"label": "Laptop"}).status_code, 403)
        r = self.client.post("/workspace/extension/connect", data={"label": "Laptop", "csrf": self.csrf(self.client, "/workspace/extension")})
        self.assertEqual(r.status_code, 200); self.assertIn("device-data", r.text); self.assertEqual(r.headers["cache-control"], "no-store")
        self.assertEqual(len(assist.devices(self.me["id"])), 1)
        did = assist.devices(self.me["id"])[0]["id"]
        page = self.client.get("/workspace/extension")
        self.assertIn("Laptop", page.text)
        r = self.client.post("/workspace/extension/revoke", data={"device": did, "csrf": self.csrf(self.client, "/workspace/extension")}, follow_redirects=False)
        self.assertEqual(r.status_code, 303); self.assertEqual(assist.devices(self.me["id"]), [])

    def test_update_download_is_signed_in_only_and_keeps_the_extension_id(self):
        import io, zipfile
        self.assertNotEqual(self.client.get("/workspace/extension/download", follow_redirects=False).status_code, 200)
        self.sign_in(self.client, "ws@example.com", next_="/workspace")
        page = self.client.get("/workspace/extension")
        version = json.loads((settings.BASE_DIR / "extension" / "manifest.json").read_text())["version"]
        self.assertIn(f"Download version {version}", page.text)
        r = self.client.get("/workspace/extension/download")
        self.assertEqual(r.status_code, 200); self.assertEqual(r.headers["content-type"], "application/zip")
        z = zipfile.ZipFile(io.BytesIO(r.content))
        self.assertIn("flockara-apply-assistant/matcher.js", z.namelist())
        manifest = json.loads(z.read("flockara-apply-assistant/manifest.json"))
        self.assertEqual(manifest["version"], version); self.assertIn("key", manifest)   # same ID as the copy already loaded


class Outline(AssistBase):
    def test_outline_keeps_question_wording_but_strips_emails_phones_and_values(self):
        t, _ = self.start()
        body = {"kind": "page_outline", "rules_version": "2026.09.21.1", "outline": [
            {"kind": "text", "label": "Email us at ada@example.com or call +1 (512) 555-0100", "options": 0, "required": True, "value": "SECRET VALUE"},
            {"kind": "radio", "label": "Are you legally authorized to work in the US", "options": 2, "required": True},
            {"kind": "<script>", "label": "x" * 500}]}
        self.assertEqual(self.post_report(t, body).status_code, 200)
        conn = db.get_connection(); d = json.loads(conn.execute("SELECT detail_json FROM assist_event WHERE kind = 'page_outline'").fetchone()[0]); conn.close()
        blob = json.dumps(d)
        for leak in ("ada@example.com", "555-0100", "SECRET VALUE", "<script>"):
            self.assertNotIn(leak, blob)
        self.assertEqual(d["questions"][1]["label"], "Are you legally authorized to work in the US")
        self.assertLessEqual(len(d["questions"][2]["label"]), 160)

    def test_a_huge_outline_is_stored_as_valid_json(self):
        t, _ = self.start()
        body = {"kind": "page_outline", "outline": [{"kind": "text", "label": "Question number %d " % i + "long wording " * 10, "options": 0} for i in range(150)]}
        r = self.post_report(t, body)
        self.assertEqual(r.status_code, 200)
        conn = db.get_connection(); raw = conn.execute("SELECT detail_json FROM assist_event WHERE kind = 'page_outline'").fetchone()[0]; conn.close()
        self.assertLessEqual(len(raw), 48000); json.loads(raw)

    def test_capture_keeps_form_structure_and_sanitises_it(self):
        """2026-10-01: the outline carries the choices' wording, the element, how its label is attached and
        Workday-style attributes, so rules can be written from evidence; every field is cleaned on the way in."""
        t, _ = self.start()
        body = {"kind": "page_outline", "rules_version": "2026.10.01.1",
                "page": {"path": "/en-US/careers/job/x/apply/applyManually?token=abc", "heading": "My Information for ada@example.com",
                         "frames": 1, "shadow_roots": "2"},
                "outline": [{"kind": "select", "label": "Will you require sponsorship?", "options": 3,
                             "option_texts": ["Yes", "No, call +1 (512) 555-0100", 42, "<b>Maybe</b>"],
                             "tag": "select", "type": "", "role": "combobox<script>", "label_via": "label_for",
                             "automation_id": "formField-sponsorship\"onload=x", "name": "q_12[answer]", "value": "SECRET"}]}
        self.assertEqual(self.post_report(t, body).status_code, 200)
        conn = db.get_connection(); d = json.loads(conn.execute("SELECT detail_json FROM assist_event WHERE kind = 'page_outline'").fetchone()[0]); conn.close()
        q = d["questions"][0]; blob = json.dumps(d)
        self.assertEqual(q["option_texts"][0], "Yes"); self.assertEqual(len(q["option_texts"]), 3)   # the number is dropped
        for leak in ("555-0100", "ada@example.com", "SECRET", "<script>", "onload=x\"", "?token"):
            self.assertNotIn(leak, blob)
        self.assertEqual((q["tag"], q["label_via"], q["name"]), ("select", "label_for", "q_12[answer]"))
        self.assertEqual(q["automation_id"], "formField-sponsorshiponloadx")
        self.assertEqual(d["page"]["path"], "/en-US/careers/job/x/apply/applyManually")       # never a query string
        self.assertEqual((d["page"]["frames"], d["page"]["shadow_roots"]), (1, 2))
        self.assertNotIn("ada@example.com", d["page"]["heading"])

    def test_derived_name_keys_are_reported(self):
        t, _ = self.start()
        self.post_report(t, {"kind": "fill_report", "filled": [{"key": "first_name", "confidence": "high"}, {"key": "last_name", "confidence": "high"}], "resume": "has_value"})
        conn = db.get_connection(); d = json.loads(conn.execute("SELECT detail_json FROM assist_event WHERE kind = 'fill_report'").fetchone()[0]); conn.close()
        self.assertEqual([f["key"] for f in d["filled"]], ["first_name", "last_name"]); self.assertEqual(d["resume"], "has_value")
