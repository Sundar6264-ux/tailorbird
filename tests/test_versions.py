"""Every service says what it runs, and a stale fit worker is caught (2026-09-26:
the fit worker had run week old code because `manage.sh restart` skipped it).

    ./venv/bin/python -m unittest tests.test_versions
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path

from app import versions
from app.intelligence import fit_client
from tests.base import AppCase


class Versions(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self._run, self._jp = versions.RUN, fit_client.version
        versions.RUN = self.tmp
        fit_client.version = lambda: {"commit": "jp123", "engine_version": "v2.canon1.idx3", "problems": []}

    def tearDown(self):
        versions.RUN, fit_client.version = self._run, self._jp
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write(self, service, **over):
        info = {"service": service, "pid": os.getpid(), "commit": versions.disk_commit(),
                "started_at": "2026-09-26T10:00:00Z", **versions.fit_settings()}
        info.update(over)
        (self.tmp / f"{service}.version.json").write_text(json.dumps(info))

    def test_all_match_when_every_service_runs_the_disk_commit(self):
        for s in versions.SERVICES:
            self.write(s)
        r = versions.report()
        self.assertTrue(r["all_match"], r)
        self.assertEqual(r["jobportal"]["engine_version"], "v2.canon1.idx3")
        self.assertIn("current_prompt_version", r)

    def test_an_old_commit_a_changed_model_or_a_dead_process_is_flagged(self):
        self.write("web")
        self.write("worker", commit="0" * 40)
        self.write("fitworker", model="some-other-model")
        r = versions.report()
        self.assertFalse(r["all_match"])
        problems = {s["service"]: s["problems"] for s in r["services"]}
        self.assertEqual(problems["web"], [])
        self.assertIn("older commit", problems["worker"][0])
        self.assertIn("model changed", problems["fitworker"][0])
        self.write("worker", pid=999999999)
        self.assertIn("not running", {s["service"]: s["problems"] for s in versions.report()["services"]}["worker"])

    def test_stale_fitworker_drives_the_boot_restart(self):
        self.assertFalse(versions.stale_fitworker())                 # none recorded: nothing to restart
        self.write("fitworker")
        self.assertFalse(versions.stale_fitworker())
        self.write("fitworker", commit="0" * 40)
        self.assertTrue(versions.stale_fitworker())
        self.write("fitworker", prompt_version="old")
        self.assertTrue(versions.stale_fitworker())

    def test_job_portal_unreachable_is_not_all_match(self):
        for s in versions.SERVICES:
            self.write(s)
        fit_client.version = lambda: None
        r = versions.report()
        self.assertFalse(r["all_match"])
        self.assertEqual(r["jobportal"]["problems"], ["not reachable"])

    def test_job_portal_running_an_older_commit_is_not_all_match(self):
        for s in versions.SERVICES:
            self.write(s)
        fit_client.version = lambda: {"commit": "jp1", "engine_version": "v2", "problems": ["running an older commit; restart it"]}
        self.assertFalse(versions.report()["all_match"])

    def test_record_writes_what_the_process_runs(self):
        info = versions.record("fitworker")
        saved = json.loads((self.tmp / "fitworker.version.json").read_text())
        self.assertEqual(saved["commit"], versions.disk_commit())
        self.assertEqual(saved["pid"], os.getpid())
        self.assertEqual(saved["model"], info["model"])


class AdminPage(AppCase):
    def test_admins_only(self):
        self.assertIn(self.client.get("/tailorbird/admin/versions").status_code, (303, 307))
        self.assertEqual(self.client.get("/tailorbird/admin/versions.json").status_code, 401)
        self.make_legacy_account("boss", "boss-pass-123", "boss@example.com", is_admin=True)
        c = self.fresh_client()
        c.post("/tailorbird/login", data={"username": "boss", "password": "boss-pass-123"})
        orig = fit_client.version
        fit_client.version = lambda: None
        try:
            page = c.get("/tailorbird/admin/versions")
            self.assertEqual(page.status_code, 200)
            self.assertIn("fitworker", page.text)
            self.assertIn("services", c.get("/tailorbird/admin/versions.json").json())
        finally:
            fit_client.version = orig


if __name__ == "__main__":
    unittest.main()
