"""Outreach logged against an application (2026-11-03): who was contacted, the one
follow-up due 6 days later, and the reminders on Home, the list and the nav badge.

    ./venv/bin/python -m unittest tests.test_workspace_outreach
"""

import re
from datetime import timedelta

from app.db import get_connection
from app.workspace import outreach
from tests import test_workspace_flow as wf


class Outreach(wf.TailoringBase):
    def setUp(self):
        super().setUp()
        self.client.cookies.clear()
        self.sign_in(self.client, "ws@example.com", next_="")
        self.url = f"/workspace/applications/{self.a['id']}"

    def post(self, path="/outreach", **data):
        token = self.csrf(self.client, self.url)
        return self.client.post(self.url + path, data={"csrf": token, **data})

    def rows(self):
        return outreach.for_application(self.a["id"])

    def test_logging_sets_the_follow_up_six_days_out_and_writes_the_timeline(self):
        r = self.post(person="Rishi Pankhaniya", channel="linkedin", note="connection request")
        self.assertEqual(r.status_code, 303)
        self.assertIn("#outreach", r.headers["location"])
        (o,) = self.rows()
        self.assertEqual((o["person"], o["channel"], o["note"]), ("Rishi Pankhaniya", "linkedin", "connection request"))
        self.assertEqual(o["follow_up_due"], (outreach.today() + timedelta(days=6)).isoformat())
        self.assertFalse(o["due_now"])
        page = self.client.get(self.url).text
        self.assertIn("Rishi Pankhaniya", page)
        self.assertIn("outreach sent", page)                     # on the timeline
        self.assertIn("LinkedIn to Rishi Pankhaniya", page)

    def test_a_week_old_message_is_due_on_home_the_list_and_the_badge(self):
        self.post(person="Kurt Ruppel", channel="email", sent_on=(outreach.today() - timedelta(days=7)).isoformat())
        self.assertEqual(outreach.due_count(self.me["id"]), 1)
        home = self.client.get("/workspace").text
        self.assertIn("1 follow-up is due", home)
        listing = self.client.get("/workspace/applications").text
        self.assertIn("Follow-up due", listing)
        due_only = self.client.get("/workspace/applications?state=followup").text
        self.assertIn(self.a["title"], due_only)
        badge = re.search(r'class="ws-badge"[^>]*>(\d+)<', home)
        self.assertIsNotNone(badge)

    def test_follow_up_then_reply_each_end_the_reminder_once(self):
        self.post(person="Kurt Ruppel", channel="email", sent_on=(outreach.today() - timedelta(days=7)).isoformat())
        (o,) = self.rows()
        self.assertEqual(self.post(f"/outreach/{o['id']}/followed-up").status_code, 303)
        (o,) = self.rows()
        self.assertEqual((o["follow_up_due"], o["followed_up_on"]), (None, outreach.today().isoformat()))
        self.assertEqual(outreach.due_count(self.me["id"]), 0)
        self.post(f"/outreach/{o['id']}/followed-up")             # a double tap records nothing new
        self.post(f"/outreach/{o['id']}/replied")
        (o,) = self.rows()
        self.assertEqual(o["replied_on"], outreach.today().isoformat())
        conn = get_connection()
        try:
            kinds = [k for (k,) in conn.execute("SELECT kind FROM application_event WHERE application_id = ? "
                                                "AND kind IN ('outreach sent', 'follow-up sent', 'reply received')",
                                                (self.a["id"],))]
        finally:
            conn.close()
        self.assertEqual(kinds, ["outreach sent", "follow-up sent", "reply received"])

    def test_bad_input_keeps_the_page_and_saves_nothing(self):
        for data in ({"person": "", "channel": "linkedin"}, {"person": "A", "channel": "fax"},
                     {"person": "A", "channel": "email", "sent_on": "not a date"},
                     {"person": "A", "channel": "email", "sent_on": (outreach.today() + timedelta(days=2)).isoformat()}):
            self.assertEqual(self.post(**data).status_code, 400, data)
        self.assertEqual(self.rows(), [])

    def test_csrf_and_ownership(self):
        r = self.client.post(self.url + "/outreach", data={"csrf": "wrong", "person": "A", "channel": "email"})
        self.assertEqual(r.status_code, 403)
        self.post(person="A", channel="email")
        (o,) = self.rows()
        other = self.fresh_client()
        self.make_workspace_user("other@example.com", resume_slug="other-resume")
        self.sign_in(other, "other@example.com", next_="")
        token = self.csrf(other, "/workspace/applications/new")
        self.assertEqual(other.post(self.url + "/outreach", data={"csrf": token, "person": "B", "channel": "email"}).status_code, 404)
        self.assertEqual(other.post(self.url + f"/outreach/{o['id']}/replied", data={"csrf": token}).status_code, 404)
        self.assertIsNone(self.rows()[0]["replied_on"])

    def test_the_form_prefills_from_the_address(self):
        page = self.client.get(self.url + "?person=Semih%20Gultekin&channel=email").text
        self.assertIn('value="Semih Gultekin"', page)
        self.assertRegex(page, r'<option value="email" selected>Email</option>')

    def test_deleting_the_application_removes_its_outreach(self):
        self.post(person="A", channel="email")
        token = self.csrf(self.client, self.url)
        self.assertEqual(self.client.post(self.url + "/delete", data={"csrf": token, "confirm_text": "delete"}).status_code, 303)
        conn = get_connection()
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM application_outreach").fetchone()[0], 0)
        finally:
            conn.close()


if __name__ == "__main__":
    import unittest
    unittest.main()
