"""Assisted apply (Phase 4): sessions and tokens, the extension API, the fallback package, and
static checks that the extension asks for the least it can and never presses Submit."""

import asyncio
import json
import re
import tempfile
import unittest
from pathlib import Path

from app import db, settings
from app.assist import allowed_hosts_for
from app import assist
from app.identity import service, store
from app.workspace import applications as apps, readiness, screening
from tests.base import JOB, WorkspaceCase

EXT = "abcdefghijklmnopabcdefghijklmnop"
ENV = "unified_identity=on,workspace_navigation=on,application_queue=on,screening_profile=on,browser_assist=on"
GH_JOB = {**JOB, "source_url": "https://boards.greenhouse.io/acme/jobs/123", "ats_provider": "greenhouse", "ats_job_id": "123"}
ROOT = Path(__file__).resolve().parent.parent / "extension"


class AssistBase(WorkspaceCase):
    flags_env = ENV

    def setUp(self):
        super().setUp()
        self._ext = settings.EXTENSION_IDS
        settings.EXTENSION_IDS = [EXT]
        self.me = self.make_workspace_user()
        self.tmp = tempfile.mkdtemp()
        Path(self.tmp, "Acme_Senior.pdf").write_bytes(b"%PDF-1.4 assist resume")
        for k, v in (("legal_name", "Ada Test"), ("email", "ada@example.com"), ("phone", "555 0100"), ("country", "US"), ("city", "Austin"),
                     ("work_authorization", "Yes"), ("sponsorship_required", "No"), ("salary_expectation", "150000 USD"), ("start_date", "Now")):
            screening.set_answer(self.me["id"], k, v)
        self.appl = self.make_reviewed()

    def tearDown(self):
        settings.EXTENSION_IDS = self._ext
        super().tearDown()

    def make_reviewed(self, job=None):
        a = self.create_app(self.me, job=job or GH_JOB)["application"]
        rid = "rq" + a["id"][-6:]
        conn = db.get_connection()
        conn.execute("INSERT INTO runs (request_id, created_at, updated_at, login_kind, account_slug, resume_slug, resume_snapshot_json, to_email, processing_mode, "
                     "fit_floor, rescore, thinking_effort, api_key_source, session_dir, status, output_dir) VALUES (?, 'x', 'x', 'account', NULL, 'ws-resume', '{}', "
                     "'a@b.c', 'batch', 60, 0, 'high', 'own', ?, 'done', ?)", (rid, self.tmp, self.tmp))
        conn.commit(); conn.close()
        a = apps.transition(a["id"], "tailoring_queued", expected_version=a["version"], run_request_id=rid, run_job_stem="x", artifact_generation=1)
        a = apps.transition(a["id"], "resume_ready", expected_version=a["version"], tailored_pdf="Acme_Senior.pdf", fit_score=90)
        screening.set_application_answer(a["id"], "why_company", "Payments at scale")
        screening.set_application_answer(a["id"], "why_role", "Backend fit")
        a = readiness.refresh(a)
        return readiness.mark_reviewed(a, expected_version=a["version"])

    def start(self, extra="", app=None):
        a = apps.get((app or self.appl)["id"], self.me["id"])
        return assist.start(a, self.me, extra)

    def get(self, token, path="/api/assist/package", host="boards.greenhouse.io", origin=f"chrome-extension://{EXT}"):
        h = {"origin": origin} if origin else {}
        if token:
            h["authorization"] = f"Bearer {token}"
        return self.client.get(f"{path}?host={host}", headers=h)

    def post_report(self, token, body, host="boards.greenhouse.io"):
        return self.client.post(f"/api/assist/report?host={host}", content=json.dumps(body).encode(),
                                headers={"authorization": f"Bearer {token}", "origin": f"chrome-extension://{EXT}", "content-type": "application/json"})


class Sessions(AssistBase):
    def test_hosts_are_the_job_host_the_ats_hosts_and_one_page_the_person_names(self):
        a = apps.get(self.appl["id"], self.me["id"])
        self.assertEqual(allowed_hosts_for(a), ["boards.greenhouse.io", "job-boards.greenhouse.io"])
        self.assertIn("careers.acme.com", allowed_hosts_for(a, "https://careers.acme.com/apply/1"))
        for bad in ("https://flockara.com/x", "http://localhost:8731/", "https://127.0.0.1/", "https://10.0.0.5/", "javascript:alert(1)", "ftp://x.com/", "https://a b.com/"):
            self.assertEqual(allowed_hosts_for(a, bad), ["boards.greenhouse.io", "job-boards.greenhouse.io"], bad)

    def test_token_is_random_hashed_and_replaced_by_a_newer_session(self):
        t1, _ = self.start(); t2, _ = self.start()
        self.assertNotEqual(t1, t2)
        conn = db.get_connection(); rows = [tuple(r) for r in conn.execute("SELECT * FROM assist_session")]; conn.close()
        self.assertNotIn(t1, json.dumps(rows)); self.assertNotIn(t2, json.dumps(rows))
        self.assertEqual(self.get(t1).status_code, 401)          # the older session was ended
        self.assertEqual(self.get(t2).status_code, 200)

    def test_only_a_reviewed_application_can_start(self):
        b = self.create_app(self.me, job={**GH_JOB, "ats_job_id": "9", "source_url": "https://boards.greenhouse.io/acme/jobs/9"})["application"]
        with self.assertRaises(assist.AssistError) as cm:
            assist.start(b, self.me)
        self.assertEqual(cm.exception.status, 409)

    def test_revoke_and_expiry_end_access(self):
        t, _ = self.start()
        self.assertEqual(self.get(t).status_code, 200)
        self.assertEqual(assist.revoke(self.appl["id"], self.me["id"]), 1)
        self.assertEqual(self.get(t).status_code, 401)
        t, _ = self.start()
        conn = db.get_connection(); conn.execute("UPDATE assist_session SET expires_at = '2020-01-01T00:00:00Z'"); conn.commit(); conn.close()
        self.assertEqual(self.get(t).status_code, 401)


class Api(AssistBase):
    def test_package_has_reviewed_answers_and_no_sensitive_ones(self):
        screening.set_application_answer(self.appl["id"], "gender", "SENSITIVE-VALUE")
        t, _ = self.start()
        j = self.get(t).json()
        items = {i["key"]: i for i in j["items"]}
        self.assertEqual((items["email"]["value"], items["email"]["kind"]), ("ada@example.com", "stable"))
        self.assertEqual(items["why_company"]["kind"], "role")
        self.assertEqual(items["salary_expectation"]["kind"], "review")
        self.assertNotIn("gender", items); self.assertNotIn("SENSITIVE-VALUE", json.dumps(j))
        self.assertEqual(j["withheld_sensitive"], 1)
        self.assertEqual((j["employer"], j["provider"], j["resume"]["filename"]), ("Acme Corp", "greenhouse", "Acme_Senior.pdf"))
        self.assertEqual(j["fill_kinds"], ["stable", "role"])

    def test_server_fields_are_offered_only_for_the_board_that_published_them(self):
        """Added with the server field package (2026-09-24). Exact ids from the
        employer's own form make filling exact instead of heuristic, so they must
        never travel to a host that did not publish that form."""
        from app.ats import net, submission
        from tests.ats_fakes import FakeTransport
        orig = net._transport
        net.set_transport(FakeTransport())
        try:
            a = apps.get(self.appl["id"], self.me["id"])
            asyncio.run(submission.employer_questions(a, self.me))         # caches the real form
            form = submission._load_form(a["id"])[0].by_id()
            submission.save_value(a["id"], "question_3", "Payments at scale", source="user",
                                  fingerprint=form["question_3"].fingerprint())
            submission.save_value(a["id"], "gender", "SENSITIVE-VALUE", source="user",
                                  fingerprint=form["gender"].fingerprint())
            t, _ = self.start()
            j = self.get(t, host="boards.greenhouse.io").json()
            fields = {f["id"]: f for f in j["server_fields"]}
            self.assertEqual(fields["question_3"]["value"], "Payments at scale")
            self.assertNotIn("gender", fields)                              # voluntary, never offered
            self.assertNotIn("resume", fields)                              # a file is never filled
            self.assertNotIn("SENSITIVE-VALUE", json.dumps(j))
            self.assertIn("field", j["fill_kinds"])
            elsewhere = self.get(t, host="jobs.lever.co")
            self.assertEqual(elsewhere.status_code, 403)                    # not an allowed host at all
        finally:
            net._transport = orig

    def test_stale_review_answers_are_flagged(self):
        conn = db.get_connection(); conn.execute("UPDATE screening_answer SET last_reviewed_at = '2024-01-01T00:00:00Z' WHERE question_key='salary_expectation'"); conn.commit(); conn.close()
        t, _ = self.start()
        self.assertTrue({i["key"]: i for i in self.get(t).json()["items"]}["salary_expectation"]["stale"])

    def test_bad_or_missing_tokens_and_wrong_hosts(self):
        t, _ = self.start()
        self.assertEqual(self.get(None).status_code, 401)
        self.assertEqual(self.get("x" * 43).status_code, 401)
        r = self.get(t, host="evil.example")
        self.assertEqual((r.status_code, r.json()["error"]), (403, "host_not_allowed"))
        self.assertEqual(self.get(t, host="").status_code, 403)
        self.assertEqual(self.get(t, host="BOARDS.GREENHOUSE.IO").status_code, 200)

    def test_token_reads_only_its_own_application(self):
        t, _ = self.start()
        b = self.make_reviewed(job={**GH_JOB, "ats_job_id": "77", "source_url": "https://boards.greenhouse.io/acme/jobs/77", "title": "Other Role"})
        self.assertEqual(self.get(t).json()["application_id"], self.appl["id"])
        self.assertNotEqual(self.get(t).json()["title"], "Other Role")

    def test_access_changes_end_the_session_at_once(self):
        t, _ = self.start()
        service.suspend_access(self.me["id"], "tailorbird", actor="admin")
        self.assertEqual(self.get(t).status_code, 403)
        service.reinstate_access(self.me["id"], "tailorbird", actor="admin")
        self.assertEqual(self.get(t).status_code, 200)
        store.set_status(self.me["id"], "suspended")
        self.assertEqual(self.get(t).status_code, 403)

    def test_application_no_longer_ready_stops_the_extension(self):
        t, _ = self.start()
        a = apps.get(self.appl["id"], self.me["id"])
        apps.archive(a["id"], self.me["id"], a["version"])
        self.assertEqual(self.get(t).status_code, 409)

    def test_cors_answers_only_the_configured_extension_and_never_credentials(self):
        t, _ = self.start()
        ok = self.get(t)
        self.assertEqual(ok.headers["access-control-allow-origin"], f"chrome-extension://{EXT}")
        self.assertNotIn("access-control-allow-credentials", ok.headers)
        for origin in ("chrome-extension://" + "z" * 32, "https://evil.example", "https://flockara.com", "null"):
            r = self.get(t, origin=origin)
            self.assertNotIn("access-control-allow-origin", r.headers, origin)
        pre = self.client.options("/api/assist/package", headers={"origin": f"chrome-extension://{EXT}", "access-control-request-method": "GET"})
        self.assertEqual(pre.status_code, 204); self.assertEqual(pre.headers["access-control-allow-origin"], f"chrome-extension://{EXT}")
        self.assertEqual(self.client.options("/api/assist/package", headers={"origin": "https://evil.example"}).headers.get("access-control-allow-origin"), None)
        self.assertEqual(ok.headers["cache-control"], "no-store")

    def test_learned_mappings_apply_only_to_the_same_person_and_host(self):
        t, _ = self.start()
        qh = "0123456789abcdef"
        self.assertEqual(self.post_report(t, {"kind": "mapping_saved", "mapping": {"question_hash": qh, "key": "linkedin"}}).status_code, 200)
        self.assertEqual([m["answer_key"] for m in self.get(t).json()["learned"]], ["linkedin"])
        t2, _ = self.start(extra="https://careers.acme.com/x")
        self.assertEqual(self.get(t2, host="careers.acme.com").json()["learned"], [])         # a different site is a different question
        other = self.make_workspace_user("other@example.com", "o-resume")
        conn = db.get_connection(); n = conn.execute("SELECT COUNT(*) FROM assist_mapping WHERE identity_id = ?", (other["id"],)).fetchone()[0]; conn.close()
        self.assertEqual(n, 0)

    def test_resume_download_is_the_reviewed_pdf_only_for_the_session_host(self):
        t, _ = self.start()
        r = self.get(t, "/api/assist/resume")
        self.assertEqual((r.status_code, r.headers["content-type"]), (200, "application/pdf"))
        self.assertTrue(r.content.startswith(b"%PDF"))
        self.assertEqual(self.get(t, "/api/assist/resume", host="evil.example").status_code, 403)
        Path(self.tmp, "Acme_Senior.pdf").unlink()
        self.assertEqual(self.get(t, "/api/assist/resume").status_code, 404)

    def test_reports_keep_counts_and_keys_never_values(self):
        t, _ = self.start()
        r = self.post_report(t, {"kind": "fill_report", "filled": [{"key": "email", "confidence": "high", "value": "ada@example.com"}, {"key": "bogus", "confidence": "high"}],
                                 "uncertain": ["phone", "not_a_key"], "unmatched": 3, "resume": "attached", "ambiguous": 1,
                                 "pageText": "SECRET PAGE TEXT", "values": {"email": "ada@example.com"}})
        self.assertEqual(r.status_code, 200)
        conn = db.get_connection(); rows = [dict(x) for x in conn.execute("SELECT * FROM assist_event WHERE kind = 'fill_report'")]; conn.close()
        blob = json.dumps(rows)
        for leak in ("ada@example.com", "SECRET PAGE TEXT", "bogus", "not_a_key"):
            self.assertNotIn(leak, blob)
        d = json.loads(rows[0]["detail_json"])
        self.assertEqual(d["filled"], [{"key": "email", "confidence": "high"}]); self.assertEqual((d["uncertain"], d["resume"], d["ambiguous"]), (["phone"], "attached", 1))

    def test_report_validation(self):
        t, _ = self.start()
        self.assertEqual(self.post_report(t, {"kind": "steal_data"}).status_code, 400)
        self.assertEqual(self.post_report(t, {"kind": "mapping_saved", "mapping": {"question_hash": "zz", "key": "email"}}).status_code, 400)
        self.assertEqual(self.post_report(t, {"kind": "mapping_saved", "mapping": {"question_hash": "0123456789abcdef", "key": "gender"}}).status_code, 400)   # sensitive never learned
        big = self.client.post("/api/assist/report?host=boards.greenhouse.io", content=b"x" * (assist.MAX_BODY + 1), headers={"authorization": f"Bearer {t}", "origin": f"chrome-extension://{EXT}"})
        self.assertEqual(big.status_code, 413)
        bad = self.client.post("/api/assist/report?host=boards.greenhouse.io", content=b"not json", headers={"authorization": f"Bearer {t}", "origin": f"chrome-extension://{EXT}"})
        self.assertEqual(bad.status_code, 400)
        self.assertEqual(self.post_report(t, {"kind": "fill_report"}, host="evil.example").status_code, 403)

    def test_a_reliable_confirmation_marks_it_submitted_by_itself(self):
        # Until 2026-09-24 this only left a note asking the person to confirm
        # what the extension had already seen. The owner asked for the
        # submission to be tracked automatically, so a reliable confirmation
        # now moves the application itself, along a legal path.
        t, _ = self.start()
        self.post_report(t, {"kind": "confirmation_detected", "confirmation": {"provider": "greenhouse", "reliable": True, "confirmation_id": "ABC-12345<script>"}})
        a = apps.get(self.appl["id"], self.me["id"])
        self.assertEqual(a["state"], "submitted")
        note = [e for e in apps.timeline(a["id"]) if e["kind"] == "confirmation_detected"][0]
        self.assertNotIn("<script>", note["note"]); self.assertEqual(note["actor"], "extension")
        moved = [e for e in apps.timeline(a["id"]) if e["to_state"] == "submitted"][0]
        self.assertEqual(moved["actor"], "extension")
        self.assertIn("confirmation", moved["note"])

    def test_an_unreliable_hint_changes_nothing(self):
        t, _ = self.start()
        self.post_report(t, {"kind": "confirmation_detected", "confirmation": {"provider": "", "reliable": False}})
        a = apps.get(self.appl["id"], self.me["id"])
        self.assertEqual(a["state"], "reviewed")
        self.assertEqual(len([e for e in apps.timeline(a["id"]) if e["kind"] == "confirmation_detected"]), 0)

    def test_permission_events_are_counted(self):
        t, _ = self.start()
        for k in ("permission_denied", "permission_granted", "permission_revoked"):
            self.assertEqual(self.post_report(t, {"kind": k}).status_code, 200)
        from app import metrics
        e = metrics.snapshot()["extension"]
        self.assertEqual((e["permission_denied"], e["permission_granted"]), (1, 1))

    def test_api_is_off_when_the_flag_is_off_and_rate_limited(self):
        t, _ = self.start()
        import os
        os.environ["FLOCKARA_FLAGS"] = "unified_identity=on"
        self.assertEqual(self.get(t).status_code, 404)
        os.environ["FLOCKARA_FLAGS"] = ENV
        for _ in range(300):
            self.get(t)
        self.assertEqual(self.get(t).status_code, 429)

    def test_no_value_reaches_the_audit_log(self):
        t, _ = self.start(); self.get(t); self.get(t, "/api/assist/resume")
        conn = db.get_connection(); blob = json.dumps([tuple(r) for r in conn.execute("SELECT * FROM identity_audit")] + [tuple(r) for r in conn.execute("SELECT * FROM assist_event")]); conn.close()
        for v in ("ada@example.com", "555 0100", "Payments at scale"):
            self.assertNotIn(v, blob)


class Pages(AssistBase):
    def setUp(self):
        super().setUp()
        self.sign_in(self.client, "ws@example.com", next_="/workspace")

    def tok(self):
        return self.csrf(self.client, "/workspace/screening")

    def test_start_needs_csrf_flag_and_a_reviewed_application(self):
        url = f"/workspace/applications/{self.appl['id']}/assist/start"
        self.assertEqual(self.client.post(url, data={}).status_code, 403)
        r = self.client.post(url, data={"csrf": self.tok()})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.headers["cache-control"], "no-store")
        m = re.search(r'id="assist-data">(.+?)</script>', r.text, re.S)
        data = json.loads(m.group(1))
        self.assertEqual((data["extension_id"], data["application_id"]), (EXT, self.appl["id"]))
        self.assertEqual(self.get(data["token"]).status_code, 200)               # the token in the page works
        self.assertIn("never presses", r.text.replace("\n", " ").lower() if False else "never presses" if "Flockara never presses" in r.text else "")
        import os
        os.environ["FLOCKARA_FLAGS"] = ENV.replace(",browser_assist=on", "")
        self.assertEqual(self.client.post(url, data={"csrf": self.tok()}).status_code, 404)
        os.environ["FLOCKARA_FLAGS"] = ENV
        b = self.create_app(self.me, job={**GH_JOB, "ats_job_id": "9", "source_url": "https://boards.greenhouse.io/acme/jobs/9"})["application"]
        r = self.client.post(f"/workspace/applications/{b['id']}/assist/start", data={"csrf": self.tok()})
        self.assertEqual(r.status_code, 409); self.assertIn("Review the application", r.text)

    def test_other_person_cannot_start_or_read_it(self):
        self.make_workspace_user("other@example.com", "o-resume")
        c2 = self.fresh_client(); self.sign_in(c2, "other@example.com")
        tok = self.csrf(c2, "/workspace/screening")
        self.assertEqual(c2.post(f"/workspace/applications/{self.appl['id']}/assist/start", data={"csrf": tok}).status_code, 404)
        self.assertEqual(c2.get(f"/workspace/applications/{self.appl['id']}/package").status_code, 404)

    def test_optional_address_must_be_a_web_address(self):
        r = self.client.post(f"/workspace/applications/{self.appl['id']}/assist/start", data={"csrf": self.tok(), "apply_url": "javascript:alert(1)"})
        self.assertEqual(r.status_code, 400)
        r = self.client.post(f"/workspace/applications/{self.appl['id']}/assist/start", data={"csrf": self.tok(), "apply_url": "https://careers.acme.com/apply"})
        self.assertIn("careers.acme.com", r.text)

    def test_revoke_from_the_page(self):
        t, _ = self.start()
        r = self.client.post(f"/workspace/applications/{self.appl['id']}/assist/revoke", data={"csrf": self.tok()})
        self.assertEqual(r.status_code, 303)
        self.assertEqual(self.get(t).status_code, 401)
        self.assertEqual(self.client.post(f"/workspace/applications/{self.appl['id']}/assist/revoke", data={}).status_code, 403)

    def test_package_page_is_the_no_extension_fallback_and_hides_sensitive_answers(self):
        screening.set_application_answer(self.appl["id"], "gender", "SENSITIVE-VALUE")
        page = self.client.get(f"/workspace/applications/{self.appl['id']}/package")
        self.assertEqual(page.status_code, 200)
        for t in ("ada@example.com", "Payments at scale", "Download resume", "Copy", "Acme_Senior.pdf", "Flockara does not submit"):
            self.assertIn(t, page.text)
        self.assertNotIn("SENSITIVE-VALUE", page.text); self.assertIn("Answer those questions yourself", page.text)
        self.assertEqual(page.text.count("<h1"), 1)

    def test_application_page_offers_the_extension_and_the_package(self):
        page = self.client.get(f"/workspace/applications/{self.appl['id']}").text
        for t in ("Apply on the employer site", "Application package", "Continue on the employer site"):
            self.assertIn(t, page)
        import os
        os.environ["FLOCKARA_FLAGS"] = ENV.replace(",browser_assist=on", "")
        page = self.client.get(f"/workspace/applications/{self.appl['id']}").text
        self.assertIn("Application package", page); self.assertNotIn(">Continue on the employer site<", page.replace("<summary>", ">").replace("</summary>", "<"))


class ExtensionPackage(unittest.TestCase):
    """Static guarantees about the extension itself."""

    def manifest(self):
        return json.loads((ROOT / "manifest.json").read_text())

    def test_manifest_asks_for_the_minimum(self):
        m = self.manifest()
        self.assertEqual(m["manifest_version"], 3)
        self.assertEqual(sorted(m["permissions"]), ["activeTab", "scripting", "storage"])
        self.assertEqual(m["host_permissions"], ["https://flockara.com/*"])                 # only Flockara itself, at install
        self.assertNotIn("content_scripts", m)                                               # nothing runs on any site until asked
        self.assertNotIn("<all_urls>", json.dumps(m).replace("optional_host_permissions", ""))
        self.assertEqual(m["externally_connectable"], {"matches": ["https://flockara.com/*", "https://www.flockara.com/*"]})
        self.assertEqual(m.get("optional_host_permissions"), ["https://*/*"])              # asked per site, https only
        for banned in ("tabs", "history", "cookies", "webRequest", "webNavigation", "declarativeNetRequest", "downloads", "clipboardRead", "nativeMessaging", "identity", "debugger"):
            self.assertNotIn(banned, m["permissions"] + m.get("optional_permissions", []))
        self.assertIn("script-src 'self'", m["content_security_policy"]["extension_pages"])
        self.assertNotIn("unsafe-eval", json.dumps(m)); self.assertNotIn("unsafe-inline", json.dumps(m))
        self.assertEqual(m["background"], {"service_worker": "background.js"})

    def sources(self):
        return {f.name: f.read_text() for f in ROOT.glob("*.js")}

    def test_no_remote_code_and_no_dynamic_evaluation(self):
        for name, src in self.sources().items():
            for pat in (r"\beval\s*\(", r"new Function", r"importScripts\s*\(\s*['\"]https?:", r"createElement\(['\"]script", r"\.innerHTML\s*=", r"document\.write"):
                self.assertIsNone(re.search(pat, src), f"{name}: {pat}")

    def test_the_content_script_never_submits_or_clicks_the_employers_page(self):
        # The page script never presses anything. The engine presses only inside activate(), which runs
        # allowed() first: a radio or checkbox input, an option in a listbox, or a dropdown's own trigger.
        content, matcher = self.sources()["content.js"], self.sources()["matcher.js"]
        for pat in (r"\.click\s*\(", r"\.submit\s*\(", r"requestSubmit", r"MouseEvent", r"KeyboardEvent", r"PointerEvent", r"form\.submit", r"type\s*=\s*['\"]submit"):
            self.assertIsNone(re.search(pat, content), pat)
        start = matcher.index("function activate(el)"); end = matcher.index("\n  }\n", start)
        activate, outside = matcher[start:end], matcher[:start] + matcher[end:]
        # The one keyboard event: Lever's location box searches on keydown. Only there, only with no real key.
        ns = outside.index("function nudgeSearch(el)"); ne = outside.index("\n  }\n", ns)
        nudge, outside = outside[ns:ne], outside[:ns] + outside[ne:]
        self.assertIn("if (!leverLocation(el)", nudge)
        self.assertEqual(re.findall(r"KeyboardEvent\('(\w+)', \{ bubbles: true, key: '(\w+)' \}\)", nudge), [("keydown", "Unidentified")])
        self.assertNotIn("Enter", nudge)
        self.assertIn("if (!allowed(el)) return false;", activate)
        for pat in (r"\.click\s*\(", r"MouseEvent\(", r"PointerEvent\(", r"KeyboardEvent", r"\.submit\s*\(", r"requestSubmit"):
            self.assertIsNone(re.search(pat, outside), pat)
        allowed = matcher[matcher.index("function allowed(el)"):start]
        for refusal in ("tag === 'A' && el.hasAttribute('href')", "type === 'submit'", "tag === 'BUTTON' && type !== 'button' && el.form"):
            self.assertIn(refusal, allowed)

    def test_secrets_and_forbidden_inputs_are_never_touched(self):
        matcher = self.sources()["matcher.js"] + (ROOT / "rules.json").read_text()
        for token in ("password", "captcha", "recaptcha", "hcaptcha", "cvv", "sensitive", "honeypot", "consent", "disabilit", "veteran"):
            self.assertIn(token, matcher.lower())          # they are explicitly skipped, not merely unhandled
        content = self.sources()["content.js"]
        for banned in ("localStorage", "sessionStorage", "document.cookie", "indexedDB", "fetch(", "XMLHttpRequest", "WebSocket"):
            self.assertNotIn(banned, content)               # the page script holds no token and does no network

    def test_the_token_never_leaves_the_background_worker(self):
        content, matcher = self.sources()["content.js"], self.sources()["matcher.js"]
        self.assertNotIn("token", content.lower()); self.assertNotIn("Authorization", content); self.assertNotIn("token", matcher.lower())
        bg = self.sources()["background.js"]
        self.assertIn("credentials: 'omit'", bg)
        self.assertIn("sender.origin", bg)                  # the hand over is checked against the manifest's origins
        # The application token lives only in storage.session (gone when the browser closes, unreadable by
        # page scripts). storage.local holds the cached rules and the optional profile link, never sync.
        self.assertIn("chrome.storage.session.set({ [SESSION]", bg); self.assertNotIn("storage.local.set({ [SESSION]", bg)
        self.assertNotIn("storage.sync", bg)
        self.assertIn("redirect: 'error'", bg)              # a redirect can never carry the token elsewhere

    def test_extension_files_referenced_by_the_manifest_exist(self):
        m = self.manifest()
        for f in list(m["icons"].values()) + [m["background"]["service_worker"], "matcher.js", "content.js"]:
            self.assertTrue((ROOT / f).is_file(), f)


if __name__ == "__main__":
    unittest.main()
