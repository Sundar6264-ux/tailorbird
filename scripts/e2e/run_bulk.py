import os, re, sqlite3, sys, json
from playwright.sync_api import sync_playwright, expect
TB = "http://localhost:18731"; JP = "http://127.0.0.1:18811"
DB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "tb.db")
JPDB = DB.replace("tb.db", "jp.db")
CHROME = "/home/sundar/.cache/ms-playwright/chromium-1243/chrome-linux64/chrome"; PW = "a long password 123"
RESUME = {"contact": {"name": "Wanda Test", "email": "w@example.com", "phone": "555", "location": "Austin"}, "summary": "Engineer",
          "experience": [{"company": "Acme", "title": "Engineer", "start": "2020", "end": "2024", "bullets": ["Built things"]}], "education": [{"school": "UT", "degree": "BS"}], "skills": {"Languages": ["Python"]}}
results = []
def check(n, c, d=""):
    results.append(bool(c)); print(("PASS " if c else "FAIL ") + n + (f"  [{d}]" if d and not c else ""))
def outbox_link(prefix, to):
    c = sqlite3.connect(DB); c.row_factory = sqlite3.Row
    for r in c.execute("SELECT body FROM notification_outbox WHERE to_email = ? ORDER BY id DESC", (to,)):
        m = re.search(r"http://localhost:18731(" + re.escape(prefix) + r"\?token=[\w-]+)", r["body"])
        if m: return m.group(1)
with sync_playwright() as p:
    # On this box Chromium's compositor hits a CHECK (kernel log: "Compositor ...
    # trap int3") partway through the longer runs, with or without app changes, so
    # E2E_BROWSER=firefox is the reliable choice. CHROME forces a Chromium binary
    # (default: Playwright's own headless shell); E2E_CHROME_ARGS adds flags.
    _os = __import__("os")
    if _os.environ.get("E2E_BROWSER") == "firefox":
        br = p.firefox.launch()
    else:
        br = p.chromium.launch(executable_path=_os.environ.get("CHROME") or None,
                               args=["--no-sandbox", "--disable-gpu", *_os.environ.get("E2E_CHROME_ARGS", "").split()])
    # restart.sh seeds one posting with placeholder dates; this run needs several
    # recent ones (the dashboard's default window is 30 days).
    jc = sqlite3.connect(JPDB)
    body = "We build payment systems. " + "You will design services and own reliability. " * 12
    for i, title in enumerate(("Platform Engineer", "Data Engineer"), start=8):
        jc.execute("INSERT OR IGNORE INTO postings (id, source_ats, board_token, external_id, title, company_name, locations, "
                   "description_text, apply_url, posted_at, first_seen_at, last_seen_at, content_hash, status) VALUES "
                   "(?, 'greenhouse', 'acme', ?, ?, 'Acme Corp', '[\"Remote, US\"]', ?, "
                   "?, datetime('now'), datetime('now'), datetime('now'), ?, 'open')",
                   (i, f"bulk-{i}", title, body, f"https://boards.greenhouse.io/acme/jobs/{i}", f"h{i}"))
    jc.execute("UPDATE postings SET posted_at = datetime('now'), first_seen_at = datetime('now') WHERE id = 7")
    jc.commit(); jc.close()
    ctx = br.new_context(viewport={"width": 1280, "height": 900}); page = ctx.new_page()
    page.goto(TB + "/signup"); page.fill("#su-name", "Bea"); page.fill("#su-email", "bea@example.com"); page.fill("#su-pw", PW); page.click("button[type=submit]")
    page.goto(TB + outbox_link("/verify", "bea@example.com")); page.click("text=Confirm email")
    adm = br.new_context().new_page(); adm.request.post(TB + "/tailorbird/login", form={"username": "boss", "password": "boss-pass-123"})
    for prod in ("tailorbird", "jobportal"):
        adm.goto(TB + "/admin/access"); adm.locator("form", has=adm.locator(f"input[value={prod}]")).first.get_by_role("button", name="Approve").click()
    page.goto(TB + "/signin"); page.fill("#si-email", "bea@example.com"); page.fill("#si-pw", PW); page.click("button[type=submit]")
    c = sqlite3.connect(DB); c.row_factory = sqlite3.Row
    slug = c.execute("SELECT legacy_user_id FROM legacy_account_link l JOIN flockara_identity i ON i.id=l.identity_id WHERE i.primary_email='bea@example.com' AND product='tailorbird'").fetchone()[0]
    c.execute("INSERT INTO resumes (slug, data_json, updated_at, owner_account_slug) VALUES ('bea-resume', ?, 'x', ?)", (json.dumps(RESUME), slug))
    c.execute("INSERT INTO account_resumes (account_slug, resume_slug, permission) VALUES (?, 'bea-resume', 'edit')", (slug,)); c.commit()
    check("B0 signing in lands on the workspace home", page.url.endswith("/workspace"), page.url)
    page.click("a:has-text('Open Job Portal')"); page.wait_for_url(JP + "/jobs*")
    page.click("button:has-text('Find jobs')"); page.wait_for_selector(".jobcheck")
    n = page.locator(".jobcheck").count()
    check("B1 the results list shows the postings", n >= 3, str(n))
    btn = page.locator("#tailor-selected-btn")
    check("B2 the bulk button is there and disabled until something is selected", btn.is_visible() and btn.is_disabled())
    page.locator("#select-all").check()
    check("B3 selecting jobs updates the button label", "selected in Tailorbird" in btn.inner_text() and btn.is_enabled(), btn.inner_text())
    page.screenshot(path="shots/bulk-jp-select.png")
    btn.click(); page.wait_for_url(TB + "/workspace/intake/bulk*")
    check("B4 Flockara shows one page for all the jobs", "Tailor 3 jobs in Tailorbird" in page.content() and "Data Engineer" in page.content())
    page.screenshot(path="shots/bulk-flockara-confirm.png", full_page=True)
    page.select_option("#bk-resume", "bea-resume"); page.get_by_role("button", name="Tailor and add to queue").click()
    page.wait_for_url(TB + "/workspace/applications*")
    check("B5 all three land in Applications with a clear message", page.locator(".ws-row").count() == 3 and "3 added" in page.content(), page.inner_text("main")[:200].replace("\n", " "))
    check("B6 no key unlocked: told why, and a Start tailoring for all button is offered", "has not started" in page.content() and "Start tailoring for 3 drafts" in page.content())
    page.screenshot(path="shots/bulk-applications.png", full_page=True)
    jp = sqlite3.connect(JPDB).execute("SELECT posting_id, status FROM job_flockara_status ORDER BY posting_id").fetchall()
    check("B7 Job Portal recorded every job as sent, then in queue", sorted(x[0] for x in jp) == [7, 8, 9] and {x[1] for x in jp} == {"queued"}, str(jp))
    dl = sqlite3.connect(JPDB).execute("SELECT COUNT(*) FROM downloads").fetchone()[0]
    check("B8 the three jobs are also marked downloaded", dl == 3, str(dl))
    page.goto(JP + "/jobs"); page.click("button:has-text('Find jobs')"); page.wait_for_selector(".jobcheck")
    check("B9 back in Job Portal each card shows its Tailorbird status", page.locator(".fk-status").count() == 3 and "In queue" in page.locator(".fk-status").first.inner_text(), str(page.locator(".fk-status").count()))
    page.screenshot(path="shots/bulk-jp-badges.png")
    # simulate the run finishing for one, and see the badge change
    c2 = sqlite3.connect(DB)
    aid = c2.execute("SELECT id FROM application ORDER BY created_at LIMIT 1").fetchone()[0]
    c2.execute("INSERT INTO runs (request_id, created_at, updated_at, login_kind, account_slug, resume_slug, resume_snapshot_json, to_email, processing_mode, fit_floor, rescore, thinking_effort, api_key_source, session_dir, status, output_dir) VALUES ('rqb','x','x','account',NULL,'bea-resume','{}','a@b.c','batch',60,0,'high','own','/tmp','done','/tmp')")
    c2.execute("INSERT INTO run_jobs (request_id, stem, jd_text, source, outcome, resume_pdf_filename, match_score_after) VALUES ('rqb','s','x','paste','succeeded','r.pdf',88)")
    c2.execute("UPDATE application SET state='tailoring_queued', run_request_id='rqb', run_job_stem='s' WHERE id=?", (aid,)); c2.commit()
    page.goto(TB + f"/workspace/applications/{aid}"); page.wait_for_timeout(1500)
    page.goto(JP + "/jobs"); page.click("button:has-text('Find jobs')"); page.wait_for_selector(".jobcheck")
    labels = [t.strip() for t in page.locator(".fk-status").all_inner_texts()]
    check("B10 finishing tailoring changes that job's badge to Tailored in Job Portal", "Tailored" in labels, str(labels))
    br.close()
print(f"\n{sum(results)}/{len(results)} passed"); sys.exit(0 if all(results) else 1)
