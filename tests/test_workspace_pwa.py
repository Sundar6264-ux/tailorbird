"""Workspace as an installed iPhone app (2026-10-27): its own manifest, the phone tab
bar, tailored PDFs on the Resumes page, add-a-job prefill from the address, and a
service worker that never caches a page.

    ./venv/bin/python -m unittest tests.test_workspace_pwa
"""

import re
from pathlib import Path

from app.workspace import tailoring
from tests import test_workspace_flow as wf


class InstalledApp(wf.TailoringBase):
    def setUp(self):
        super().setUp()
        self.client.cookies.clear()
        self.sign_in(self.client, "ws@example.com", next_="")

    def ready_with_pdf(self):
        self.start(); self.finish_run()
        a = tailoring.reconcile(self.current())
        Path(self._tmp_sessions, "Acme_Senior.pdf").write_bytes(b"%PDF-1.4 test")
        return a

    def test_workspace_manifest_opens_workspace(self):
        r = self.client.get("/manifest-workspace.webmanifest")
        self.assertEqual(r.status_code, 200)
        m = r.json()
        self.assertEqual((m["start_url"], m["scope"], m["display"]), ("/workspace", "/", "standalone"))
        self.assertTrue(all("?v=" in i["src"] for i in m["icons"]))

    def test_workspace_pages_use_it_and_fill_the_screen(self):
        page = self.client.get("/workspace/applications").text
        self.assertRegex(page, r'rel="manifest" href="[^"]*/manifest-workspace\.webmanifest"')
        self.assertIn("viewport-fit=cover", page)
        self.assertIn('name="apple-mobile-web-app-status-bar-style" content="black"', page)
        public = self.fresh_client().get("/signin").text
        self.assertNotIn("manifest-workspace", public)
        self.assertNotIn("viewport-fit=cover", public)

    def test_tab_bar_has_add_job_and_marks_the_current_tab(self):
        page = self.client.get("/workspace/applications/new").text
        bar = page[page.index('class="ws-tabbar"'):]
        bar = bar[:bar.index("</nav>")]
        self.assertEqual(re.findall(r">([A-Z][a-z]+(?: job)?)</a>", bar), ["Home", "Applications", "Add job", "Resumes", "Settings"])
        current = re.findall(r'<a href="([^"]+)" hx-boost="false" aria-current="page"', bar)
        self.assertEqual([c.split("testserver")[-1] for c in current], ["/workspace/applications/new"])

    def test_add_page_prefills_from_the_address(self):
        r = self.client.get("/workspace/applications/new", params={"url": "https://jobs.example.com/r/9", "title": "Backend Engineer",
                                                                    "employer": "Acme"})
        self.assertEqual(r.status_code, 200)
        for v in ('value="https://jobs.example.com/r/9"', 'value="Backend Engineer"', 'value="Acme"'):
            self.assertIn(v, r.text)
        r = self.client.get("/workspace/applications/new", params={"url": "javascript:alert(1)"})
        self.assertNotIn("javascript:", r.text.split('id="add-jobs"')[1].split("</form>")[0])

    def test_pdf_downloads(self):
        a = self.ready_with_pdf()
        r = self.client.get(f"/workspace/applications/{a['id']}/resume.pdf")
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.headers["content-disposition"].startswith("attachment"))

    def test_ready_page_offers_save_to_phone_in_apply_order(self):
        a = self.ready_with_pdf()
        page = self.client.get(f"/workspace/applications/{a['id']}").text
        self.assertIn('class="fk-btn fk-btn--secondary fk-btn--sm ws-share-pdf" hidden', page)   # shown by script only
        self.assertIn(f'data-src="/workspace/applications/{a["id"]}/resume.pdf"', page)
        self.assertRegex(page, r'data-name="[^"]*Resume\.pdf"')
        # Save the resume, open the employer page, then mark it submitted.
        block = page[page.index("ws-share-pdf"):]
        self.assertLess(block.index("Apply on"), block.index("I submitted it"))
        self.assertIn("Download resume (PDF)", block)
        css = Path("app/static/style.css").read_text()
        self.assertIn("html body .fk-btn.fk-btn[hidden] { display: none; }", css)   # the attribute beats the button display

    def test_resumes_page_lists_tailored_pdfs(self):
        empty = self.client.get("/workspace/resumes").text
        self.assertIn("None yet", empty)
        a = self.ready_with_pdf()
        page = self.client.get("/workspace/resumes").text
        self.assertIn(f'/workspace/applications/{a["id"]}/resume.pdf', page)
        self.assertIn("Senior Backend Engineer", page)

    def test_service_worker_and_offline_page(self):
        r = self.client.get("/service-worker.js")
        self.assertEqual(r.status_code, 200)
        self.assertIn("/static/offline.html", r.text)
        self.assertNotIn("put(req", r.text.split('req.mode === "navigate"')[1].split("return;")[0])   # pages never cached
        self.assertEqual(self.client.get("/static/offline.html").status_code, 200)


if __name__ == "__main__":
    import unittest
    unittest.main()
