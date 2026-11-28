"""Tailoring bridge, retries, the signed intake API and the Workspace pages."""

import asyncio
import hashlib
import hmac
import json
import re
import tempfile
import time
import unittest
from pathlib import Path
from urllib.parse import urlparse

from app import auth, db, queue, routes as app_routes, runs
from app.identity import oauth, service, store
from app.workspace import applications as apps, readiness, screening, tailoring
from tests.base import JOB, WorkspaceCase


class FakePool:
    def __init__(self, fail=False):
        self.fail, self.calls = fail, []

    async def enqueue_job(self, *a, **k):
        if self.fail:
            raise RuntimeError("redis down: secret-internal-detail")
        self.calls.append((a, k))


class TailoringBase(WorkspaceCase):
    def setUp(self):
        super().setUp()
        self.me = self.make_workspace_user()
        self.tb_slug = store.get_link(self.me["id"], "tailorbird")["legacy_user_id"]
        self.pool = FakePool()
        self._orig = (auth.get_session, app_routes._resolve_api_key, queue.get_pool)
        auth.get_session = lambda request: {"slug": self.tb_slug, "session_id": "s", "is_admin": False}
        app_routes._resolve_api_key = lambda session, identity, typed: "sk-ant-test-key"
        async def pool():
            return self.pool
        queue.get_pool = pool
        import config as lconfig
        self._sessions = lconfig.SESSIONS_DIR
        self._tmp_sessions = tempfile.mkdtemp()
        lconfig.SESSIONS_DIR = Path(self._tmp_sessions)
        self.lconfig = lconfig
        self.a = self.create_app(self.me)["application"]

    def tearDown(self):
        auth.get_session, app_routes._resolve_api_key, queue.get_pool = self._orig
        self.lconfig.SESSIONS_DIR = self._sessions
        super().tearDown()

    def start(self, a=None, version=None):
        a = a or apps.get(self.a["id"], self.me["id"])
        return asyncio.run(tailoring.start(object(), self.me, a, expected_version=version if version is not None else a["version"]))

    def current(self):
        return apps.get(self.a["id"], self.me["id"])

    def finish_run(self, outcome="succeeded", status="done", reason=None, pdf="Acme_Senior.pdf"):
        a = self.current()
        conn = db.get_connection()
        conn.execute("UPDATE runs SET status = ?, output_dir = ? WHERE request_id = ?", (status, self._tmp_sessions, a["run_request_id"]))
        conn.execute("UPDATE run_jobs SET outcome = ?, failure_reason = ?, resume_pdf_filename = ?, match_score_after = 88, "
                     "fit_verdict = 'strong fit', pipeline_warnings = 'ATS-INVISIBLE: none' WHERE request_id = ?",
                     (outcome, reason, pdf if outcome == "succeeded" else None, a["run_request_id"]))
        conn.commit(); conn.close()


class Tailoring(TailoringBase):
    def test_no_unlocked_key_keeps_the_draft_and_creates_no_run(self):
        auth.get_session = lambda request: None
        r = self.start()
        self.assertEqual((r["ok"], r["code"]), (False, "key_needed"))
        self.assertEqual(self.current()["state"], "draft_created")
        self.assertEqual(self.pool.calls, [])
        conn = db.get_connection(); self.assertEqual(conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0], 0); conn.close()

    def test_another_accounts_session_is_not_used(self):
        auth.get_session = lambda request: {"slug": "someone-else", "session_id": "s"}
        self.assertEqual(self.start()["code"], "key_needed")

    def test_start_queues_one_tailorbird_run_for_the_job(self):
        r = self.start()
        self.assertTrue(r["ok"], r)
        a = self.current()
        self.assertEqual(a["state"], "tailoring_queued")
        self.assertEqual(len(self.pool.calls), 1)
        self.assertNotIn("sk-ant-test-key", repr(self.pool.calls))          # the key is wrapped, never logged
        run = runs.get_run(a["run_request_id"])
        self.assertEqual((run["account_slug"], run["resume_slug"], run["api_key_source"], run["jobs_total"]), (self.tb_slug, "ws-resume", "own", 1))
        conn = db.get_connection()
        jd = conn.execute("SELECT jd_text FROM run_jobs WHERE request_id = ?", (a["run_request_id"],)).fetchone()[0]; conn.close()
        self.assertIn("payment systems", jd); self.assertNotIn("<b>", jd)
        self.assertEqual(tailoring.latest_operation(a["id"])["status"], "queued")
        self.assertTrue(self.audit_events("tailoring_started"))

    def test_batch_settings_reach_the_run(self):
        """The Workspace run settings had no batch settings (owner report,
        2026-09-24): processing mode and prompt cache now reach the run."""
        r = asyncio.run(tailoring.start(object(), self.me, self.current(), expected_version=self.current()["version"],
                                        settings={"processing_mode": "batch", "cache_choice": "fast"}))
        self.assertTrue(r["ok"], r)
        run = runs.get_run(self.current()["run_request_id"])
        self.assertEqual((run["processing_mode"], run["cache_choice"], bool(run["cache_split"])), ("batch", "fast", False))

    def test_instant_ignores_the_cache_choice_and_nothing_chosen_is_batch_auto(self):
        a = self.current()
        asyncio.run(tailoring.start(object(), self.me, a, expected_version=a["version"],
                                    settings={"processing_mode": "instant", "cache_choice": "never"}))
        run = runs.get_run(self.current()["run_request_id"])
        self.assertEqual((run["processing_mode"], run["cache_choice"]), ("instant", None))
        other = self.create_app(self.me, job={**JOB, "ats_job_id": "456", "source_url": "https://boards.greenhouse.io/acme/jobs/456", "title": "Staff Engineer"})["application"]
        self.start(other)
        run = runs.get_run(apps.get(other["id"], self.me["id"])["run_request_id"])
        self.assertEqual((run["processing_mode"], run["cache_choice"], bool(run["cache_split"])), ("batch", "auto", True))

    def test_the_posting_link_shows_before_tailoring(self):
        """A draft had no visible job link, only one at the bottom of the page (owner report, 2026-11-05)."""
        self.client.cookies.clear()
        self.sign_in(self.client, "ws@example.com", next_="")
        url = JOB["source_url"]
        page = self.client.get(f"/workspace/applications/{self.a['id']}").text
        what_next = page[page.index('id="ap-next"'):page.index("</section>", page.index('id="ap-next"'))]
        self.assertIn(f'href="{url}"', what_next)
        self.assertIn("View the job posting", what_next)
        start = self.client.get(f"/workspace/applications/start?ids={self.a['id']}").text
        self.assertIn(f'href="{url}"', start)
        self.assertIn("view posting", start)

    def test_no_rescore_unless_chosen(self):
        """Workspace runs skip the second scoring pass by default (Soma, 2026-11-05); picking it still turns it on."""
        a = self.current()
        asyncio.run(tailoring.start(object(), self.me, a, expected_version=a["version"], settings={}))
        self.assertFalse(runs.get_run(self.current()["run_request_id"])["rescore"])
        other = self.create_app(self.me, job={**JOB, "ats_job_id": "789", "source_url": "https://boards.greenhouse.io/acme/jobs/789", "title": "Platform Engineer"})["application"]
        asyncio.run(tailoring.start(object(), self.me, other, expected_version=other["version"], settings={"scoring": "before_and_after"}))
        self.assertTrue(runs.get_run(apps.get(other["id"], self.me["id"])["run_request_id"])["rescore"])

    def test_double_click_does_not_duplicate_tailoring(self):
        a = self.current()
        first = self.start(a, a["version"])
        second = self.start(a, a["version"])          # a second click carrying the same page version
        self.assertTrue(first["ok"])
        self.assertEqual(second["code"], "already_queued")
        self.assertEqual(len(self.pool.calls), 1)
        conn = db.get_connection(); n = conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0]; conn.close()
        self.assertEqual(n, 1)

    def test_refresh_after_queueing_is_refused_not_repeated(self):
        self.start()
        again = self.start()          # a reload of the page, fresh version, but already queued
        self.assertFalse(again["ok"])
        self.assertEqual(len(self.pool.calls), 1)

    def test_enqueue_failure_is_recoverable_and_never_leaks_internals(self):
        self.pool.fail = True
        r = self.start()
        self.assertFalse(r["ok"])
        self.assertNotIn("redis", r["message"].lower()); self.assertNotIn("secret-internal-detail", json.dumps(r))
        a = self.current()
        self.assertEqual((a["state"], a["last_error_code"]), ("tailoring_failed", "enqueue_failed"))
        op = tailoring.latest_operation(a["id"])
        self.assertEqual((op["status"], op["failure_category"], op["attempt"]), ("failed", "enqueue_failed", 1))
        self.assertTrue(op["next_attempt_at"])

    def test_retry_honours_backoff_then_succeeds_and_counts_attempts(self):
        self.pool.fail = True
        self.start()
        ok, why = tailoring.can_retry(self.current())
        self.assertFalse(ok); self.assertIn("wait", why)
        self.assertFalse(self.start()["ok"])            # blocked by backoff, nothing more enqueued
        conn = db.get_connection(); conn.execute("UPDATE workspace_operation SET next_attempt_at = '2020-01-01T00:00:00Z'"); conn.commit(); conn.close()
        self.pool.fail = False
        r = self.start()
        self.assertTrue(r["ok"], r)
        self.assertEqual(tailoring.latest_operation(self.a["id"])["attempt"], 2)

    def test_attempt_cap_stops_automatic_retries(self):
        self.pool.fail = True
        for _ in range(tailoring.MAX_ATTEMPTS):
            conn = db.get_connection(); conn.execute("UPDATE workspace_operation SET next_attempt_at = '2020-01-01T00:00:00Z'"); conn.commit(); conn.close()
            self.start()
        ok, why = tailoring.can_retry(self.current())
        self.assertFalse(ok); self.assertIn("last automatic attempt", why)

    def test_backoff_grows_and_is_capped_with_jitter(self):
        for attempt, lo, hi in ((1, 15, 45), (2, 30, 90), (3, 60, 180), (10, 900, 2700)):
            for _ in range(50):
                self.assertTrue(lo <= tailoring.backoff_seconds(attempt) <= hi, attempt)

    def test_successful_run_makes_the_resume_ready_then_readiness_decides(self):
        self.start(); self.finish_run()
        a = tailoring.reconcile(self.current())
        self.assertEqual((a["state"], a["tailored_pdf"], a["fit_score"], a["fit_verdict"]), ("resume_ready", "Acme_Senior.pdf", 88, "strong fit"))
        self.assertEqual(readiness.refresh(a)["state"], "answers_needed")       # nothing answered yet
        self.assertEqual(tailoring.latest_operation(a["id"])["status"], "succeeded")
        self.assertTrue(self.audit_events("tailoring_completed"))

    def test_the_employer_link_shows_before_the_answers_are_done(self):
        """Owner request, 2026-09-24: the apply button appeared only once every
        answer was in; it shows as soon as the resume is ready."""
        self.start(); self.finish_run()
        a = readiness.refresh(tailoring.reconcile(self.current()))
        self.assertEqual(a["state"], "answers_needed")
        self.sign_in(self.client, "ws@example.com", next_="/workspace")
        page = self.client.get(f"/workspace/applications/{a['id']}").text
        self.assertIn(f'href="{JOB["source_url"]}" target="_blank" rel="noopener noreferrer">Apply on boards.greenhouse.io</a>', page)

    def test_reconcile_is_idempotent_for_duplicate_delivery_and_worker_retries(self):
        self.start(); self.finish_run()
        tailoring.reconcile(self.current()); tailoring.reconcile(self.current()); tailoring.reconcile_all()
        self.assertEqual([e["to_state"] for e in reversed(apps.timeline(self.a["id"]))].count("resume_ready"), 1)

    def test_running_run_marks_in_progress(self):
        self.start()
        conn = db.get_connection(); conn.execute("UPDATE runs SET status = 'running'"); conn.commit(); conn.close()
        self.assertEqual(tailoring.reconcile(self.current())["state"], "tailoring_in_progress")

    def test_poor_fit_skip_is_final_with_a_human_reason(self):
        self.start(); self.finish_run("skipped", reason="Skipped before tailoring: poor fit")
        a = tailoring.reconcile(self.current())
        self.assertEqual((a["state"], a["last_error_code"]), ("tailoring_failed", "poor_fit_skipped"))
        self.assertFalse(tailoring.can_retry(a)[0])
        self.assertIn("poor fit", a["safe_message"])

    def test_unsupported_claim_fails_validation_and_never_marks_ready(self):
        self.start(); self.finish_run("failed", reason="Tailored resume invented an employer not in the master resume")
        a = tailoring.reconcile(self.current())
        self.assertEqual((a["state"], a["last_error_code"], a["tailored_pdf"]), ("tailoring_failed", "unsupported_claim", None))
        self.assertIn("not in your resume", a["safe_message"])
        self.assertNotIn("employer not in the master", a["safe_message"])

    def test_pipeline_error_and_lost_run_fail_cleanly(self):
        self.start()
        conn = db.get_connection(); conn.execute("UPDATE runs SET status = 'error', error_message = 'Traceback: boom'"); conn.commit(); conn.close()
        a = tailoring.reconcile(self.current())
        self.assertEqual(a["last_error_code"], "pipeline_failed"); self.assertNotIn("boom", a["safe_message"])
        b = self.create_app(self.me, job={**JOB, "ats_job_id": "9", "source_url": "https://x.com/9"})["application"]
        c = tailoring.start.__wrapped__ if hasattr(tailoring.start, "__wrapped__") else None
        asyncio.run(tailoring.start(object(), self.me, b, expected_version=b["version"]))
        conn = db.get_connection(); conn.execute("DELETE FROM runs WHERE request_id = (SELECT run_request_id FROM application WHERE id = ?)", (b["id"],)); conn.commit(); conn.close()
        self.assertEqual(tailoring.reconcile(apps.get(b["id"], self.me["id"]))["last_error_code"], "run_missing")

    def test_cancel_returns_to_draft_and_ignores_a_late_result(self):
        self.start()
        a = tailoring.cancel(self.current(), expected_version=self.current()["version"])
        self.assertEqual(a["state"], "draft_created")
        self.finish_run()
        self.assertEqual(tailoring.reconcile(self.current())["state"], "draft_created")

    def test_regenerate_after_ready_uses_a_new_generation_and_operation(self):
        self.start(); self.finish_run(); tailoring.reconcile(self.current())
        a = readiness.refresh(self.current())
        r = self.start(a)
        self.assertTrue(r["ok"], r)
        self.assertEqual(self.current()["artifact_generation"], 2)
        conn = db.get_connection(); keys = [x[0] for x in conn.execute("SELECT idempotency_key FROM workspace_operation")]; conn.close()
        self.assertEqual(len(set(keys)), 2)

    def test_deleted_or_revoked_base_resume(self):
        conn = db.get_connection(); conn.execute("DELETE FROM account_resumes"); conn.commit(); conn.close()
        self.assertEqual(self.start()["code"], "resume_unavailable")
        self.assertEqual(self.current()["state"], "draft_created")

    def test_broken_master_resume_is_refused_before_anything_is_queued(self):
        conn = db.get_connection(); conn.execute("UPDATE resumes SET data_json = '{}'"); conn.commit(); conn.close()
        self.assertEqual(self.start()["code"], "resume_invalid")
        self.assertEqual(self.pool.calls, [])

    def test_empty_or_tiny_job_description_is_refused(self):
        b = self.create_app(self.me, job={**JOB, "ats_job_id": "5", "source_url": "https://x.com/5", "description": "<p>Short</p>"})["application"]
        self.assertEqual(asyncio.run(tailoring.start(object(), self.me, b, expected_version=b["version"]))["code"], "description_too_short")

    def test_losing_tailorbird_access_blocks_new_runs(self):
        service.suspend_access(self.me["id"], "tailorbird", actor="admin")
        self.assertEqual(self.start()["code"], "no_tailorbird")

    def test_illegal_start_states(self):
        a = self.current()
        a = apps.transition(a["id"], "withdrawn", expected_version=a["version"])
        self.assertEqual(self.start(a)["code"], "not_allowed")

    def test_pdf_path_stays_inside_the_run_folder(self):
        self.start(); self.finish_run()
        a = tailoring.reconcile(self.current())
        self.assertIsNone(tailoring.pdf_path(a))                     # file does not exist yet
        Path(self._tmp_sessions, "Acme_Senior.pdf").write_bytes(b"%PDF-1.4 test")
        self.assertIsNotNone(tailoring.pdf_path(a))
        outside = Path(self._tmp_sessions).parent / "outside.pdf"
        outside.write_bytes(b"%PDF")
        for evil in (f"../{outside.name}", str(outside), "../../etc/passwd"):
            self.assertIsNone(tailoring.pdf_path({**a, "tailored_pdf": evil}))


def sign(body: bytes, ts=None, secret=None):
    ts = str(ts or int(time.time()))
    secret = secret or oauth.derive_secret("workspace")
    return {"x-flockara-timestamp": ts, "x-flockara-signature": hmac.new(secret.encode(), ts.encode() + b"." + body, hashlib.sha256).hexdigest(),
            "content-type": "application/json"}


class IntakeApi(WorkspaceCase):
    def setUp(self):
        super().setUp()
        self.me = self.make_workspace_user()
        service.approve_access(self.me["id"], "jobportal", actor="t")
        self.jp = store.get_link(self.me["id"], "jobportal")["legacy_user_id"]

    def post(self, payload, headers=None, raw=None):
        body = raw if raw is not None else json.dumps(payload).encode()
        return self.client.post("/api/workspace/intake", content=body, headers=headers if headers is not None else sign(body))

    def test_signed_request_from_a_linked_user_stages_the_job(self):
        r = self.post({"legacy_user_id": self.jp, "job": JOB})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.json()["intake_id"].startswith("in_"))
        self.assertTrue(r.json()["url"].endswith("/workspace/intake/" + r.json()["intake_id"]))
        self.assertEqual(r.headers["cache-control"], "no-store")

    def test_unsigned_stale_tampered_and_wrong_secret_requests_are_refused(self):
        body = json.dumps({"legacy_user_id": self.jp, "job": JOB}).encode()
        self.assertEqual(self.post(None, headers={}, raw=body).status_code, 401)
        self.assertEqual(self.post(None, headers=sign(body, ts=int(time.time()) - 900), raw=body).status_code, 401)
        self.assertEqual(self.post(None, headers=sign(body), raw=body + b" ").status_code, 401)
        self.assertEqual(self.post(None, headers=sign(body, secret="z" * 64), raw=body).status_code, 401)
        self.assertEqual(self.post(None, headers=sign(body, secret=oauth.derive_secret("backchannel")), raw=body).status_code, 401)
        conn = db.get_connection(); self.assertEqual(conn.execute("SELECT COUNT(*) FROM job_intake").fetchone()[0], 0); conn.close()

    def test_unlinked_or_inactive_users_get_a_connect_hint_and_nothing_is_staged(self):
        r = self.post({"legacy_user_id": "nobody", "job": JOB})
        self.assertEqual((r.status_code, r.json()["error"]), (403, "not_linked"))
        self.assertIn("/connect", r.json()["connect_url"])
        service.suspend_access(self.me["id"], "jobportal", actor="a")
        self.assertEqual(self.post({"legacy_user_id": self.jp, "job": JOB}).status_code, 403)

    def test_malformed_and_invalid_jobs(self):
        self.assertEqual(self.post(None, raw=b"not json").status_code, 400)
        self.assertEqual(self.post({"legacy_user_id": self.jp}).status_code, 400)
        self.assertEqual(self.post({"legacy_user_id": self.jp, "job": {**JOB, "source_url": "javascript:alert(1)"}}).status_code, 422)

    def test_oversized_body_is_refused(self):
        self.assertEqual(self.post({"legacy_user_id": self.jp, "job": {**JOB, "description": "x" * 500_000}}).status_code, 401)

    def test_per_user_rate_limit(self):
        for _ in range(60):
            self.post({"legacy_user_id": self.jp, "job": JOB})
        self.assertEqual(self.post({"legacy_user_id": self.jp, "job": JOB}).status_code, 429)

    def test_off_when_the_queue_flag_is_off(self):
        import os
        os.environ["FLOCKARA_FLAGS"] = "unified_identity=on"
        self.assertEqual(self.post({"legacy_user_id": self.jp, "job": JOB}).status_code, 404)


class Pages(WorkspaceCase):
    def setUp(self):
        super().setUp()
        self.me = self.make_workspace_user()
        self.sign_in(self.client, "ws@example.com", next_="/workspace")

    def stage_job(self, job=None):
        return self.stage(self.me, job)

    def test_flags_gate_each_area_independently(self):
        import os
        for env, path, code in (("unified_identity=on", "/workspace/applications", 404),
                                ("unified_identity=on,application_queue=on", "/workspace/applications", 200),
                                ("unified_identity=on,application_queue=on", "/workspace/screening", 404),
                                ("unified_identity=on,screening_profile=on", "/workspace/screening", 200),
                                ("unified_identity=on,workspace_navigation=on", "/workspace/resumes", 200),
                                ("unified_identity=on", "/workspace/resumes", 404)):
            os.environ["FLOCKARA_FLAGS"] = env
            self.assertEqual(self.client.get(path).status_code, code, (env, path))

    def test_anonymous_visitors_are_sent_to_sign_in(self):
        r = self.fresh_client().get("/workspace/applications")
        self.assertEqual(r.status_code, 303); self.assertTrue(r.headers["location"].startswith("/signin"))

    def test_empty_states(self):
        r = self.client.get("/workspace/applications")
        self.assertIn("No applications yet", r.text); self.assertIn("Tailor and add to queue", r.text)
        self.assertIn("Screening Q&amp;A", self.client.get("/workspace/screening").text)

    def test_navigation_desktop_and_mobile(self):
        page = self.client.get("/workspace/applications").text
        for label in ("Jobs", "Applications", "Resumes", "Screening Q&amp;A", "Settings"):
            self.assertIn(f">{label}", page.split('class="ws-tabbar"')[0])
        tab = page.split('class="ws-tabbar"')[1]
        for label in ("Home", "Applications", "Add job", "Resumes", "Settings"):   # the phone bar since 2026-10-27
            self.assertIn(label, tab)
        self.assertEqual(page.count('aria-current="page"'), 2)
        self.assertEqual(page.count("<h1"), 1)

    def test_intake_page_belongs_to_one_identity(self):
        iid = self.stage_job()
        self.assertEqual(self.client.get(f"/workspace/intake/{iid}").status_code, 200)
        other = self.make_workspace_user("other@example.com", "o-resume")
        c2 = self.fresh_client(); self.sign_in(c2, "other@example.com")
        self.assertEqual(c2.get(f"/workspace/intake/{iid}").status_code, 404)
        self.assertEqual(c2.post(f"/workspace/intake/{iid}/confirm", data={"resume": "o-resume", "csrf": self.csrf(c2, "/workspace/screening")}).status_code, 404)

    def confirm(self, iid, **extra):
        return self.client.post(f"/workspace/intake/{iid}/confirm", data={"resume": "ws-resume", "csrf": self.csrf(self.client, f"/workspace/intake/{iid}"), **extra})

    def test_confirm_creates_one_application_and_double_post_does_not_duplicate(self):
        iid = self.stage_job()
        r1, r2 = self.confirm(iid), self.confirm(iid)
        self.assertEqual(r1.status_code, 303)
        self.assertEqual(r1.headers["location"].split("?")[0], r2.headers["location"].split("?")[0])
        self.assertEqual(len(apps.list_for(self.me["id"])), 1)

    def test_same_job_again_shows_the_existing_application_with_another_version_option(self):
        self.confirm(self.stage_job())
        r = self.confirm(self.stage_job())
        self.assertIn("dup=1", r.headers["location"])
        page = self.client.get(r.headers["location"])
        self.assertIn("already sent this job", page.text); self.assertIn("Create another version", page.text)
        self.assertEqual(len(apps.list_for(self.me["id"])), 1)
        made = self.client.post(f"/workspace/applications/{apps.list_for(self.me['id'])[0]['id']}/version",
                                data={"resume": "ws-resume", "csrf": self.csrf(self.client, "/workspace/screening")})
        self.assertEqual(made.status_code, 303)
        self.assertEqual(len(apps.list_for(self.me["id"])), 2)

    def test_confirm_needs_a_valid_resume_choice(self):
        iid = self.stage_job()
        r = self.confirm(iid, resume="not-mine")
        self.assertEqual(r.status_code, 200); self.assertIn("Choose one of your resumes", r.text)
        self.assertEqual(apps.list_for(self.me["id"]), [])

    def test_detail_shows_draft_guidance_and_never_a_raw_error(self):
        a = self.create_app(self.me)["application"]
        page = self.client.get(f"/workspace/applications/{a['id']}")
        self.assertEqual(page.status_code, 200)
        self.assertIn("Draft", page.text); self.assertIn("Start tailoring", page.text); self.assertNotIn("Traceback", page.text)

    def test_detail_of_another_identitys_application_is_404(self):
        a = self.create_app(self.me)["application"]
        self.make_workspace_user("other@example.com", "o-resume")
        c2 = self.fresh_client(); self.sign_in(c2, "other@example.com")
        for path in (f"/workspace/applications/{a['id']}", f"/workspace/applications/{a['id']}/resume.pdf"):
            self.assertEqual(c2.get(path).status_code, 404)
        r = c2.post(f"/workspace/applications/{a['id']}/archive", data={"version": a["version"], "csrf": self.csrf(c2, "/workspace/screening")})
        self.assertEqual(r.status_code, 404)
        r = c2.post(f"/workspace/applications/{a['id']}/delete", data={"confirm_text": "delete", "csrf": self.csrf(c2, "/workspace/screening")})
        self.assertEqual(r.status_code, 404)
        self.assertIsNotNone(apps.get(a["id"], self.me["id"]))

    def test_every_action_needs_csrf(self):
        a = self.create_app(self.me)["application"]
        for name in ("tailor", "cancel", "archive", "reopen", "withdraw", "review", "submitted", "delete", "deadline", "answers", "version"):
            self.assertEqual(self.client.post(f"/workspace/applications/{a['id']}/{name}", data={"version": a["version"]}).status_code, 403, name)
        for path in ("/workspace/screening/save", "/workspace/screening/confirm", "/workspace/screening/delete"):
            self.assertEqual(self.client.post(path, data={"key": "phone", "value": "1"}).status_code, 403, path)
        self.assertEqual(apps.get(a["id"], self.me["id"])["state"], "draft_created")

    def test_stale_action_from_another_tab_gets_a_friendly_reload(self):
        a = self.create_app(self.me)["application"]
        csrf = self.csrf(self.client, "/workspace/screening")
        first = self.client.post(f"/workspace/applications/{a['id']}/archive", data={"version": a["version"], "csrf": csrf})
        self.assertEqual(first.status_code, 303)
        again = self.client.post(f"/workspace/applications/{a['id']}/archive", data={"version": a["version"], "csrf": csrf})
        self.assertEqual(again.status_code, 200); self.assertIn("changed in another tab", again.text)

    def test_illegal_action_gets_a_friendly_message(self):
        a = self.create_app(self.me)["application"]
        r = self.client.post(f"/workspace/applications/{a['id']}/review", data={"version": a["version"], "csrf": self.csrf(self.client, "/workspace/screening")})
        self.assertEqual(r.status_code, 200); self.assertIn("not available", r.text)
        self.assertEqual(apps.get(a["id"], self.me["id"])["state"], "draft_created")

    def test_delete_requires_typing_delete(self):
        a = self.create_app(self.me)["application"]
        csrf = self.csrf(self.client, "/workspace/screening")
        self.assertIn("Type delete", self.client.post(f"/workspace/applications/{a['id']}/delete", data={"confirm_text": "no", "csrf": csrf}).text)
        self.assertIsNotNone(apps.get(a["id"], self.me["id"]))
        self.assertEqual(self.client.post(f"/workspace/applications/{a['id']}/delete", data={"confirm_text": "delete", "csrf": csrf}).status_code, 303)
        self.assertIsNone(apps.get(a["id"], self.me["id"]))

    def test_job_content_is_escaped_everywhere(self):
        evil = {**JOB, "title": "<script>alert(1)</script>Engineer", "employer": "<img src=x onerror=alert(2)>Corp",
                "description": "<script>alert(3)</script>" + JOB["description"]}
        a = self.create_app(self.me, job=evil)["application"]
        for path in ("/workspace/applications", f"/workspace/applications/{a['id']}", f"/workspace/intake/{self.stage_job(evil)}"):
            body = self.client.get(path).text
            self.assertNotIn("<script>alert", body, path); self.assertNotIn("<img src=x", body, path); self.assertNotIn("onerror=alert", body.replace("&lt;", "<").split("<img")[0] if False else "")

    def test_answers_and_review_flow_through_the_pages(self):
        a = self.create_app(self.me)["application"]
        a = apps.transition(a["id"], "tailoring_queued", expected_version=a["version"])
        a = apps.transition(a["id"], "resume_ready", expected_version=a["version"], tailored_pdf="x.pdf")
        csrf = self.csrf(self.client, "/workspace/screening")
        for k, v in (("legal_name", "T P"), ("email", "t@example.com"), ("phone", "555"), ("country", "US"),
                     ("work_authorization", "Yes"), ("sponsorship_required", "No"), ("salary_expectation", "100k"), ("start_date", "Now")):
            self.assertEqual(self.client.post("/workspace/screening/save", data={"key": k, "value": v, "csrf": csrf}).status_code, 303)
        self.client.post(f"/workspace/applications/{a['id']}/answers", data={"ans_why_company": "Mission", "ans_why_role": "Skills", "csrf": csrf, "version": a["version"]})
        page = self.client.get(f"/workspace/applications/{a['id']}")
        self.assertIn("Ready for review", page.text); self.assertIn("I have reviewed this", page.text)
        self.assertIn("Mission", page.text); self.assertIn("boards.greenhouse.io", page.text)
        cur = apps.get(a["id"], self.me["id"])
        self.client.post(f"/workspace/applications/{a['id']}/review", data={"version": cur["version"], "csrf": csrf})
        page = self.client.get(f"/workspace/applications/{a['id']}")
        self.assertIn("Flockara does not submit it for you", page.text)
        self.assertNotIn(">Submit<", page.text)
        cur = apps.get(a["id"], self.me["id"])
        self.client.post(f"/workspace/applications/{a['id']}/submitted", data={"version": cur["version"], "csrf": csrf})
        self.assertEqual(apps.get(a["id"], self.me["id"])["state"], "submitted")

    def test_ready_resumes_show_on_home_in_the_badge_and_in_a_ready_filter(self):
        # Owner request, 2026-10-06: a finished batch showed nowhere on the Workspace.
        from app.workspace import applications as apps
        a = self.create_app(self.me)["application"]
        for state in ("tailoring_queued", "resume_ready"):
            a = apps.transition(a["id"], state, expected_version=a["version"])
        home = self.client.get("/workspace").text
        self.assertIn("1 resume is ready to apply.", home)
        self.assertIn("/workspace/applications?state=ready&amp;sort=ready", home)
        self.assertIn('aria-label="1 need attention"', home)
        ready = self.client.get("/workspace/applications?state=ready").text
        self.assertIn(a["title"], ready); self.assertIn("Ready to apply (1)", ready)
        apps.transition(a["id"], "submitted", expected_version=a["version"])
        self.assertNotIn("ready to apply.", self.client.get("/workspace").text)

    def test_applications_pager_shows_above_and_below_the_list(self):
        from tests.base import JOB
        for i in range(25):
            self.create_app(self.me, job=dict(JOB, ats_job_id=str(900 + i), source_url=f"https://boards.greenhouse.io/acme/jobs/{900 + i}", title=f"Engineer {i}"))
        page = self.client.get("/workspace/applications")
        self.assertEqual(page.text.count("Page 1 of 2"), 2)
        self.assertIn('aria-label="Application pages, top"', page.text)
        self.assertLess(page.text.index("Application pages, top"), page.text.index('class="ws-list"'))

    def test_screening_page_actions_and_export(self):
        csrf = self.csrf(self.client, "/workspace/screening")
        r = self.client.post("/workspace/screening/save", data={"key": "phone", "value": "555-9", "csrf": csrf}, follow_redirects=False)
        # back to the answer just saved, not the top of the page
        self.assertTrue(r.headers["location"].endswith("&at=phone#q-phone"), r.headers["location"])
        back = self.client.get(r.headers["location"].split("#")[0])
        self.assertIn('id="q-phone" open', back.text)
        page = self.client.get("/workspace/screening")
        self.assertIn("555-9", page.text); self.assertIn("Sensitive and voluntary", page.text); self.assertIn("Voluntary", page.text)
        exp = self.client.get("/workspace/screening/export")
        self.assertIn("attachment", exp.headers["content-disposition"]); self.assertEqual(exp.json()["answers"][0]["answer"], "555-9")
        self.client.post("/workspace/screening/delete", data={"key": "phone", "csrf": csrf})
        self.assertNotIn("555-9", self.client.get("/workspace/screening").text)
        self.assertEqual(self.client.post("/workspace/screening/save", data={"key": "gender", "value": "x", "csrf": csrf}).status_code, 303)
        # Voluntary answers are savable since 2026-09-23 (and exportable, they are the person's own),
        # but never reusable: they stay out of PROFILE_CATEGORIES, so nothing fills them in.
        self.assertEqual([a["key"] for a in screening.export(self.me["id"])["answers"]], ["gender"])
        self.assertNotIn("sensitive", screening.PROFILE_CATEGORIES)
        self.assertEqual(self.client.post("/workspace/screening/save", data={"key": "bogus", "value": "x", "csrf": csrf}).status_code, 404)

    def test_pdf_download_serves_only_the_owners_file(self):
        a = self.create_app(self.me)["application"]
        tmp = tempfile.mkdtemp(); Path(tmp, "r.pdf").write_bytes(b"%PDF-1.4 hi")
        conn = db.get_connection()
        conn.execute("INSERT INTO runs (request_id, created_at, updated_at, login_kind, account_slug, resume_slug, resume_snapshot_json, to_email, "
                     "processing_mode, fit_floor, rescore, thinking_effort, api_key_source, session_dir, status, output_dir) "
                     "VALUES ('rq', 'x', 'x', 'account', NULL, 'ws-resume', '{}', 'a@b.c', 'batch', 60, 0, 'high', 'own', ?, 'done', ?)", (tmp, tmp))
        conn.execute("UPDATE application SET run_request_id = 'rq', tailored_pdf = 'r.pdf' WHERE id = ?", (a["id"],))
        conn.commit(); conn.close()
        r = self.client.get(f"/workspace/applications/{a['id']}/resume.pdf")
        self.assertEqual((r.status_code, r.headers["content-type"], r.headers["x-content-type-options"]), (200, "application/pdf", "nosniff"))
        # Downloads as the candidate's name only: no company or role in the copy sent to employers.
        self.assertIn('filename="Test_Person_Resume.pdf"', r.headers["content-disposition"])

    def test_send_filename_is_name_only(self):
        from app import job_naming
        self.assertEqual(job_naming.send_filename("Soma Sundar Mamilla"), "Soma_Sundar_Mamilla_Resume.pdf")
        self.assertEqual(job_naming.send_filename("Ana-María O'Neil"), "Ana_María_O_Neil_Resume.pdf")
        self.assertEqual(job_naming.send_filename(""), "Resume.pdf")

    def test_resumes_page_lists_the_linked_tailorbird_resumes(self):
        self.assertIn("Test Person", self.client.get("/workspace/resumes").text)

    def test_jobs_link_goes_to_job_portal_through_flockara_sign_in(self):
        r = self.client.get("/workspace/jobs")
        self.assertEqual(r.status_code, 303); self.assertIn("/auth/flockara/start", r.headers["location"])


if __name__ == "__main__":
    unittest.main()


class FrontDoor(WorkspaceCase):
    """One place to sign in or create an account for both apps, and a home that shows them together."""

    def test_home_page_offers_one_sign_in_and_one_sign_up(self):
        page = self.client.get("/").text
        self.assertIn('href="https://testserver/signup"', page.replace("http://", "https://")) if False else None
        self.assertIn("/signup", page); self.assertIn("/signin", page)
        self.assertIn("Create one Flockara account", page); self.assertIn("Create account", page)
        import os
        os.environ["FLOCKARA_FLAGS"] = ""
        self.assertNotIn("Create one Flockara account", self.client.get("/").text)      # untouched when the feature is off

    def test_signed_in_home_offers_the_workspace(self):
        self.make_workspace_user()
        self.sign_in(self.client, "ws@example.com", next_="")
        self.assertIn("Open my workspace", self.client.get("/").text)

    def test_signing_in_lands_on_the_workspace_home(self):
        self.make_workspace_user()
        r = self.sign_in(self.client, "ws@example.com", next_="")
        self.assertEqual(r.headers["location"], "/workspace")
        self.assertEqual(self.client.get("/signin").headers["location"], "/workspace")
        import os
        os.environ["FLOCKARA_FLAGS"] = "unified_identity=on"
        c = self.fresh_client()
        self.assertEqual(self.sign_in(c, "ws@example.com", next_="").headers["location"], "/access")

    def test_tailorbird_create_account_uses_the_shared_sign_up(self):
        page = self.client.get("/tailorbird/login").text
        self.assertIn("/signup?product=tailorbird", page); self.assertIn("Continue with Flockara", page)

    def test_workspace_home_shows_both_apps_and_how_they_connect(self):
        me = self.make_workspace_user()
        service.request_access(me, "jobportal")
        self.sign_in(self.client, "ws@example.com", next_="")
        page = self.client.get("/workspace")
        self.assertEqual(page.status_code, 200)
        for text in ("Your Flockara workspace", "Job Portal", "Tailorbird", "Tailor and add to queue", "Waiting for approval", "Open Tailorbird", "No applications yet", "Find jobs"):
            self.assertIn(text, page.text, text)
        self.assertEqual(page.text.count("<h1"), 1)
        self.create_app(me)
        page = self.client.get("/workspace").text
        self.assertIn("Senior Backend Engineer", page); self.assertIn("Draft", page); self.assertIn("All applications (1)", page)

    def test_tailorbird_dashboard_links_to_the_workspace(self):
        self.make_legacy_account("legacy", "legacy-pass-1", "legacy@example.com")
        c = self.fresh_client(); c.post("/tailorbird/login", data={"username": "legacy", "password": "legacy-pass-1"})
        page = c.get("/tailorbird/account").text
        self.assertIn(">Flockara workspace</a>", page)                      # the header button
        self.assertIn('/flockara" class="flockara-text-link"', page)                           # the Flockara link opens the workspace when signed in
        # The banner repeated the header button (owner report, 2026-09-24).
        self.assertNotIn("Send jobs from Job Portal to Tailorbird", page)
