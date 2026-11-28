"""Jobs added by hand in Workspace (2026-10-19): paste a description and an apply link,
add several, save them as drafts. Nothing is tailored on save."""

from app import db
from app.workspace import applications as apps, tailoring
from tests import test_workspace_flow as wf

JD = "We build payment systems. " + "You will design Python services, own reliability and work with customers. " * 6


def row(n, **over):
    r = {"url": f"https://jobs.example.com/roles/{n}", "employer": f"Acme {n}", "title": f"Backend Engineer {n}",
         "location": "Remote", "description": JD}
    r.update(over)
    return r


class AddJobsByHand(wf.TailoringBase):
    def setUp(self):
        super().setUp()
        apps.delete(self.a["id"], self.me["id"])          # start with no applications
        self.client.cookies.clear()
        self.sign_in(self.client, "ws@example.com", next_="")
        self.resume = tailoring.resume_options(self.me["id"])[0]["slug"]

    def post(self, rows, resume=None):
        token = self.csrf(self.client, "/workspace/applications/new")
        data = {"csrf": token, "resume": self.resume if resume is None else resume}
        for k in ("url", "employer", "title", "location", "description"):
            data[k] = [r[k] for r in rows]
        return self.client.post("/workspace/applications/new", data=data)

    def drafts(self):
        return apps.list_for(self.me["id"], state="draft_created", limit=50)

    def test_page_renders_and_is_not_read_as_an_application_id(self):
        r = self.client.get("/workspace/applications/new")
        self.assertEqual(r.status_code, 200)
        self.assertIn("Add jobs as drafts", r.text)
        self.assertIn("Save as drafts", r.text)

    def test_several_jobs_become_drafts_and_nothing_is_tailored(self):
        r = self.post([row(1), row(2), row(3)])
        self.assertEqual(r.status_code, 303)
        self.assertIn("3%20drafts%20saved", r.headers["location"])
        drafts = self.drafts()
        self.assertEqual(sorted(d["title"] for d in drafts), ["Backend Engineer 1", "Backend Engineer 2", "Backend Engineer 3"])
        self.assertEqual(self.pool.jobs if hasattr(self.pool, "jobs") else [], [])
        conn = db.get_connection()
        try:
            notes = [n for (n,) in conn.execute("SELECT note FROM application_event WHERE kind = 'created'")]
            self.assertEqual(notes, ["Added by hand in Workspace"] * 3)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0], 0)
        finally:
            conn.close()

    def test_a_bad_job_saves_nothing_and_keeps_what_was_typed(self):
        r = self.post([row(1), row(2, description="too short"), row(3, url="not a link")])
        self.assertEqual(r.status_code, 400)
        self.assertIn("Fix the highlighted jobs", r.text)
        self.assertIn("Paste the full job description", r.text)
        self.assertIn("not a valid web address", r.text)
        self.assertIn("Acme 1", r.text)                     # typed values survive
        self.assertEqual(self.drafts(), [])

    def test_blank_cards_are_ignored_and_a_resume_is_required(self):
        blank = {k: "" for k in row(0)}
        self.assertEqual(self.post([blank]).status_code, 400)
        self.assertEqual(self.post([row(1)], resume="nope").status_code, 400)
        self.assertEqual(self.post([row(1), blank]).status_code, 303)
        self.assertEqual(len(self.drafts()), 1)

    def test_the_same_job_twice_is_reported_not_duplicated(self):
        self.post([row(1)])
        r = self.post([row(1), row(2)])
        self.assertIn("1%20draft%20saved", r.headers["location"])
        self.assertIn("already%20in%20your%20applications", r.headers["location"])
        self.assertEqual(len(self.drafts()), 2)

    def test_more_than_the_bulk_limit_is_refused(self):
        r = self.post([row(n) for n in range(tailoring.MAX_BULK + 1)])
        self.assertEqual(r.status_code, 400)
        self.assertEqual(self.drafts(), [])
