"""Sending several jobs at once, one Tailorbird run for all, and reporting each job's status back to Job Portal."""

import asyncio
import json
import unittest

from app import db, runs
from app.identity import backchannel, service, store
from app.workspace import applications as apps, jp_sync, tailoring
from tests import test_workspace_flow as wf
from tests.base import JOB, WorkspaceCase


def job(n, **over):
    return {**JOB, "source_url": f"https://boards.greenhouse.io/acme/jobs/{n}", "ats_job_id": str(n), "title": f"Engineer {n}",
            "source_ref": str(1000 + n), **over}


class BulkIntake(wf.TailoringBase):
    def setUp(self):
        super().setUp()
        service.approve_access(self.me["id"], "jobportal", actor="t")
        self.jp = store.get_link(self.me["id"], "jobportal")["legacy_user_id"]
        self.sent = []
        self._send = backchannel._send
        backchannel._send = lambda action, user: self.sent.append((action, user)) or True
        jp_sync.ASYNC = False
        apps.delete(self.a["id"], self.me["id"])                    # this suite starts with no applications
        conn = db.get_connection(); conn.execute("DELETE FROM job_intake"); conn.commit(); conn.close()
        self.sent.clear()
        self.client.cookies.clear()
        self.sign_in(self.client, "ws@example.com", next_="")

    def tearDown(self):
        backchannel._send = self._send
        jp_sync.ASYNC = True
        super().tearDown()

    def api(self, jobs, key="jobs"):
        body = json.dumps({"legacy_user_id": self.jp, key: jobs}).encode()
        return self.client.post("/api/workspace/intake", content=body, headers=wf.sign(body))

    def csrf_tok(self):
        return self.csrf(self.client, "/workspace/screening")

    def test_api_accepts_many_jobs_and_returns_one_bulk_page(self):
        r = self.api([job(1), job(2), job(3)])
        self.assertEqual(r.status_code, 200, r.text)
        d = r.json()
        self.assertEqual(len(d["intake_ids"]), 3)
        self.assertIn("/workspace/intake/bulk?ids=", d["url"])
        self.assertEqual(self.api(job(9), key="job").json()["url"].count("/bulk"), 0)          # a single job keeps the single page

    def test_api_limits_and_validates_a_bulk_request(self):
        self.assertEqual(self.api([job(i) for i in range(tailoring.MAX_BULK + 1)]).status_code, 400)
        self.assertEqual(self.api([]).status_code, 400)
        self.assertEqual(self.api([job(1), {**job(2), "source_url": "javascript:alert(1)"}]).status_code, 422)
        conn = db.get_connection(); self.assertEqual(conn.execute("SELECT COUNT(*) FROM job_intake").fetchone()[0], 0); conn.close()

    def test_bulk_page_lists_the_jobs_and_belongs_to_one_person(self):
        d = self.api([job(1), job(2)]).json()
        page = self.client.get(d["url"].replace("http://testserver", ""))
        self.assertEqual(page.status_code, 200)
        for t in ("Tailor 2 jobs in Tailorbird", "Engineer 1", "Engineer 2", "Base resume for all of them"):
            self.assertIn(t, page.text)
        other = self.make_workspace_user("other@example.com", "o-resume")
        c2 = self.fresh_client(); self.sign_in(c2, "other@example.com")
        self.assertEqual(c2.get(d["url"].replace("http://testserver", "")).status_code, 404)

    def confirm(self, d, resume="ws-resume", picks=None):
        ids = d["intake_ids"]
        return self.client.post("/workspace/intake/bulk/confirm", data={"csrf": self.csrf_tok(), "resume": resume, "ids": ",".join(ids), "pick": picks if picks is not None else ids})

    def test_confirm_creates_every_application_and_one_run_for_all(self):
        d = self.api([job(1), job(2), job(3)]).json()
        r = self.confirm(d)
        self.assertEqual(r.status_code, 303)
        loc = r.headers["location"].replace("%20", " ")
        self.assertIn("3 added", loc); self.assertIn("working", loc)
        rows = apps.list_for(self.me["id"], sort="newest")
        self.assertEqual(len(rows), 3)
        self.assertEqual({a["state"] for a in rows}, {"tailoring_queued"})
        self.assertEqual(len(self.pool.calls), 1)                                    # one Tailorbird run, one enqueue
        self.assertEqual(len({a["run_request_id"] for a in rows}), 1)
        self.assertEqual(len({a["run_job_stem"] for a in rows}), 3)                  # each keeps its own job in the run
        run = runs.get_run(rows[0]["run_request_id"])
        self.assertEqual(run["jobs_total"], 3)
        self.assertEqual(len(runs.get_jobs(run["request_id"])), 3)

    def test_duplicates_are_skipped_and_unpicked_jobs_are_left_alone(self):
        self.create_app(self.me, job=job(1))
        d = self.api([job(1), job(2), job(3)]).json()
        r = self.confirm(d, picks=d["intake_ids"][:2])
        loc = r.headers["location"].replace("%20", " ")
        self.assertIn("1 added", loc); self.assertIn("1 already in your applications", loc)
        self.assertEqual(len(apps.list_for(self.me["id"])), 2)

    def test_without_an_unlocked_key_the_drafts_wait_with_a_clear_reason_and_start_all_works_later(self):
        import app.auth as auth
        good = auth.get_session
        auth.get_session = lambda request: None
        try:
            d = self.api([job(1), job(2)]).json()
            r = self.confirm(d)
        finally:
            auth.get_session = good
        loc = r.headers["location"].replace("%20", " ")
        self.assertIn("2 added", loc); self.assertIn("has not started", loc)
        self.assertEqual({a["state"] for a in apps.list_for(self.me["id"])}, {"draft_created"})
        page = self.client.get("/workspace/applications").text
        self.assertIn("Start tailoring for 2 drafts", page)
        self.assertIn('/workspace/applications/start">Start tailoring for 2 drafts', page)   # a confirm page, not a one-click paid run
        # Owner report 2026-10-01: starting drafts must show the run settings first.
        confirm = self.client.get("/workspace/applications/start").text
        self.assertIn("Start tailoring 2 drafts", confirm)
        self.assertIn('<details class="fk-details" style="margin: 12px 0;" open>', confirm)
        self.assertIn('name="effort"', confirm); self.assertIn('name="processing_mode"', confirm)
        drafts = [a["id"] for a in apps.list_for(self.me["id"])]
        # Owner report 2026-10-02: the key was locked by a server restart, the run was refused after Start, and the
        # refusal sat in the green success box. Now the start page says so before the press, and a refusal is red.
        auth.get_session = lambda request: None
        try:
            locked = self.client.get("/workspace/applications/start").text
            self.assertIn("Tailorbird is not signed in in this browser", locked)
            self.assertIn('class="fk-btn fk-btn--primary" disabled>Start tailoring', locked)
            r = self.client.post("/workspace/applications/start-all", data={"csrf": self.csrf_tok(), "pick": drafts})
            self.assertIn("tone=error", r.headers["location"])
            shown = self.client.get(r.headers["location"]).text
            self.assertIn('fk-alert--error" role="alert"', shown); self.assertIn("Nothing started.", shown)
            self.assertEqual(len(self.pool.calls), 0)
        finally:
            auth.get_session = good
        self.assertNotIn("disabled>Start tailoring", self.client.get("/workspace/applications/start").text)
        r = self.client.post("/workspace/applications/start-all", data={"csrf": self.csrf_tok()})     # nothing ticked
        self.assertIn("nothing started", r.headers["location"].replace("%20", " ").replace("+", " "))
        self.assertEqual(len(self.pool.calls), 0)
        r = self.client.post("/workspace/applications/start-all", data={
            "csrf": self.csrf_tok(), "pick": drafts, "effort": "medium", "processing_mode": "instant"})
        self.assertIn("started for 2", r.headers["location"].replace("%20", " ").replace("+", " "))
        self.assertEqual({a["state"] for a in apps.list_for(self.me["id"])}, {"tailoring_queued"})
        self.assertEqual(len(self.pool.calls), 1)
        from app import db as _db
        run = _db.get_connection().execute("SELECT thinking_effort, processing_mode FROM runs ORDER BY created_at DESC LIMIT 1").fetchone()
        self.assertEqual((run["thinking_effort"], run["processing_mode"]), ("medium", "instant"))   # the choices reached the run

    def test_bulk_actions_need_csrf_and_a_resume(self):
        d = self.api([job(1)]).json()
        self.assertEqual(self.client.post("/workspace/intake/bulk/confirm", data={"resume": "ws-resume", "ids": d["intake_ids"][0], "pick": d["intake_ids"]}).status_code, 403)
        r = self.client.post("/workspace/intake/bulk/confirm", data={"csrf": self.csrf_tok(), "resume": "not-mine", "ids": d["intake_ids"][0], "pick": d["intake_ids"]})
        self.assertEqual(r.status_code, 200); self.assertIn("Choose a resume", r.text)
        self.assertEqual(apps.list_for(self.me["id"]), [])
        self.assertEqual(self.client.post("/workspace/applications/start-all", data={}).status_code, 403)

    def test_start_many_gives_repeated_titles_their_own_stems(self):
        d = self.api([job(1, title="Same Title", employer="Same Co") | {"ats_job_id": "1"}, job(2, title="Same Title", employer="Same Co") | {"ats_job_id": "2"}]).json()
        self.confirm(d)
        stems = [a["run_job_stem"] for a in apps.list_for(self.me["id"])]
        self.assertEqual(len(set(stems)), 2)

    def test_start_many_reports_each_application_separately(self):
        a = self.create_app(self.me, job=job(1))["application"]
        b = self.create_app(self.me, job=job(2, description="<p>Short</p>"))["application"]
        res = asyncio.run(tailoring.start_many(object(), self.me, [a, b]))
        self.assertTrue(res[a["id"]]["ok"]); self.assertEqual(res[b["id"]]["code"], "description_too_short")
        self.assertEqual(len(self.pool.calls), 1)

    # -- status back to Job Portal -----------------------------------------------------------------------
    def statuses(self):
        return [(u["posting"], u["status"]) for a, u in self.sent if a == "job_status"]

    def test_each_step_is_reported_to_job_portal(self):
        d = self.api([job(1)]).json()
        self.confirm(d)
        self.assertEqual(self.statuses()[0], (1001, "queued"))
        a = apps.list_for(self.me["id"])[0]
        self.assertIn((1001, "tailoring"), self.statuses())
        conn = db.get_connection()
        conn.execute("UPDATE runs SET status = 'done', output_dir = ? WHERE request_id = ?", (self._tmp_sessions, a["run_request_id"]))
        conn.execute("UPDATE run_jobs SET outcome = 'succeeded', resume_pdf_filename = 'x.pdf', match_score_after = 90 WHERE request_id = ?", (a["run_request_id"],))
        conn.commit(); conn.close()
        tailoring.reconcile(apps.get(a["id"], self.me["id"]))
        self.assertIn((1001, "ready"), self.statuses())
        apps.delete(a["id"], self.me["id"])
        self.assertEqual(self.statuses()[-1], (1001, "removed"))

    def test_the_first_report_is_in_queue_and_failures_are_reported(self):
        d = self.api([job(1)]).json()
        self.confirm(d)
        self.assertEqual(self.statuses()[0], (1001, "queued"))
        a = apps.list_for(self.me["id"])[0]
        conn = db.get_connection(); conn.execute("UPDATE runs SET status = 'error'"); conn.commit(); conn.close()
        tailoring.reconcile(apps.get(a["id"], self.me["id"]))
        self.assertIn((1001, "failed"), self.statuses())

    def test_a_job_without_a_reference_or_a_forged_one_reports_nothing(self):
        self.create_app(self.me, job={**job(5), "source_ref": None})
        self.create_app(self.me, job={**job(6), "source_ref": "12; DROP TABLE users"})
        self.assertEqual(self.sent, [])

    def test_unreachable_job_portal_is_queued_for_retry_never_blocking(self):
        backchannel._send = lambda action, user: False
        d = self.api([job(1)]).json()
        r = self.confirm(d)
        self.assertEqual(r.status_code, 303)
        pending = store.pending_cleanup()
        self.assertTrue(pending and pending[0]["action"] == "job_status")
        got = []
        backchannel._send = lambda action, user: got.append((action, user)) or True
        self.assertGreaterEqual(backchannel.sweep_cleanup(), 1)
        self.assertEqual(got[0][1]["posting"], 1001)

    def test_status_mapping_covers_every_state(self):
        from app.workspace import states
        for s in states.STATES:
            if s != "saved":                        # 'saved' is not used by the Workspace flow
                self.assertIn(s, jp_sync.STATE_TO_STATUS)


if __name__ == "__main__":
    unittest.main()
