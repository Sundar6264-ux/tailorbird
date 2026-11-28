"""The Tailorbird dashboard's Applications tab: paged on the server, 20 to a
page, searched across every application (owner request, 2026-10-01), and a
page whose markup the browser can actually parse (2026-09-30: a double quote
inside the tab's x-data attribute cut it short and broke the whole tab)."""

import csv
import io
import re
import unittest
from html.parser import HTMLParser

from app import db
from tests.base import AppCase

LIST = "/tailorbird/account/applications/list"


class _Attrs(HTMLParser):
    """Attribute names a browser would see. A quote that ends an attribute
    early leaves fragments of its value behind as junk attribute names."""

    def __init__(self):
        super().__init__()
        self.junk = []

    def handle_starttag(self, tag, attrs):
        self.junk += [k for k, _ in attrs if not re.fullmatch(r"[a-z@:][a-z0-9_.:@\-]*", k)]


def junk_attributes(html: str) -> list[str]:
    p = _Attrs()
    p.feed(html)
    return p.junk


class ApplicationsTab(AppCase):
    def setUp(self):
        super().setUp()
        self.make_legacy_account(username="tracker")
        conn = db.get_connection()
        try:
            conn.execute(
                "INSERT INTO runs (request_id, created_at, updated_at, login_kind, account_slug, resume_slug, "
                "resume_snapshot_json, to_email, processing_mode, fit_floor, rescore, thinking_effort, "
                "api_key_source, session_dir, status) VALUES ('rq1', '2026-09-01 00:00:00', '2026-09-01 00:00:00', "
                "'account', 'tracker', 'r', '{}', 'x@example.com', 'batch', 0, 0, 'high', 'own', '/nonexistent', 'done')")
            for i in range(45):
                company, role = (("Acme Robotics", "Forward Deployed Engineer") if i == 3
                                 else (f"Company {i:02d}", "Backend Engineer, AI" if i % 2 else "Data Analyst"))
                conn.execute(
                    "INSERT INTO run_jobs (request_id, stem, jd_text, source, company, role, outcome, "
                    "application_status) VALUES ('rq1', ?, ?, 'paste', ?, ?, 'succeeded', ?)",
                    (f"stem{i}", "We use Kubernetes daily." if i == 40 else "A job \"with quotes\" here.",
                     company, role, "applied" if i < 10 else "not_applied"))
            conn.commit()
        finally:
            conn.close()
        self.c = self.fresh_client()
        self.c.post("/tailorbird/login", data={"username": "tracker", "password": "legacy-pass-1"})

    def rows(self, html):
        return html.count('<tr id="app-row-')

    def test_the_dashboard_shows_twenty_and_parses_cleanly(self):
        page = self.c.get("/tailorbird/account?section=applications").text
        self.assertEqual(self.rows(page), 20)
        self.assertIn("of <b>45</b>", page)
        self.assertEqual(junk_attributes(page), [])

    def test_pages_and_the_last_partial_page(self):
        self.assertEqual(self.rows(self.c.get(f"{LIST}?page=2").text), 20)
        last = self.c.get(f"{LIST}?page=3").text
        self.assertEqual(self.rows(last), 5)
        self.assertIn("Page 3 of 3", last)
        self.assertEqual(self.rows(self.c.get(f"{LIST}?page=999").text), 5)    # clamped, not empty

    def test_search_reaches_every_page_word_by_word(self):
        found = self.c.get(f"{LIST}?q=deployed+forward").text      # row 3, any word order
        self.assertEqual(self.rows(found), 1)
        self.assertIn("Acme Robotics", found)
        self.assertIn("of <b>21</b> matching", self.c.get(f"{LIST}?q=ai").text)   # odd rows but 3 (Acme), never "Data Analyst"

    def test_job_descriptions_only_when_asked(self):
        self.assertEqual(self.rows(self.c.get(f"{LIST}?q=kubernetes").text), 0)
        self.assertEqual(self.rows(self.c.get(f"{LIST}?q=kubernetes&jd=1").text), 1)

    def test_filters_and_bad_values(self):
        self.assertIn("of <b>10</b> matching", self.c.get(f"{LIST}?status=applied").text)
        self.assertEqual(self.rows(self.c.get(f"{LIST}?status=bogus&sort=evil&page=abc").text), 20)

    def test_export_has_every_match_not_just_the_page(self):
        text = self.c.get("/tailorbird/account/applications/export.csv?status=not_applied").text.lstrip("﻿")
        lines = list(csv.reader(io.StringIO(text)))
        self.assertEqual(lines[0], ["Date", "Company", "Role", "Fit", "Result", "Status"])
        self.assertEqual(len(lines) - 1, 35)
        self.assertEqual({l[5] for l in lines[1:]}, {"Not yet applied"})

    def test_needs_a_session(self):
        self.assertNotEqual(self.fresh_client().get(LIST, follow_redirects=False).status_code, 200)


if __name__ == "__main__":
    unittest.main()
