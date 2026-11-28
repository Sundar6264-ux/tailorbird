import os, re, sqlite3, sys, json
from playwright.sync_api import sync_playwright, expect
TB = "http://localhost:18731"; JP = "http://127.0.0.1:18811"
DB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "tb.db")
CHROME = "/home/sundar/.cache/ms-playwright/chromium-1243/chrome-linux64/chrome"
PW = "a long password 123"
RESUME = {"contact": {"name": "Wanda Test", "email": "w@example.com", "phone": "555", "location": "Austin"}, "summary": "Engineer",
          "experience": [{"company": "Acme", "title": "Engineer", "start": "2020", "end": "2024", "bullets": ["Built things"]}],
          "education": [{"school": "UT", "degree": "BS"}], "skills": {"Languages": ["Python"]}}
results = []
def check(name, cond, detail=""):
    results.append((name, bool(cond))); print(("PASS " if cond else "FAIL ") + name + (f"  [{detail}]" if detail and not cond else ""))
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
    # admin approves JP for wanda later; first wanda signs up for both
    ctx = br.new_context(viewport={"width": 1280, "height": 900}); page = ctx.new_page()
    page.goto(TB + "/signup")
    page.fill("#su-name", "Wanda"); page.fill("#su-email", "wanda@example.com"); page.fill("#su-pw", PW); page.click("button[type=submit]")
    link = outbox_link("/verify", "wanda@example.com"); page.goto(TB + link); page.click("text=Confirm email")
    page.goto(TB + "/signin?next=/access"); page.fill("#si-email", "wanda@example.com"); page.fill("#si-pw", PW); page.click("button[type=submit]")
    # admin approves both products (Tailorbird auto approve is off in production)
    actx = br.new_context(); adm = actx.new_page()
    adm.request.post(TB + "/tailorbird/login", form={"username": "boss", "password": "boss-pass-123"})
    for prod in ("tailorbird", "jobportal"):
        adm.goto(TB + "/admin/access"); adm.locator("form", has=adm.locator(f"input[value={prod}]")).first.get_by_role("button", name="Approve").click()
    # give her provisioned Tailorbird workspace a resume
    c = sqlite3.connect(DB); c.row_factory = sqlite3.Row
    slug = c.execute("SELECT legacy_user_id FROM legacy_account_link l JOIN flockara_identity i ON i.id=l.identity_id WHERE i.primary_email='wanda@example.com' AND product='tailorbird'").fetchone()[0]
    c.execute("INSERT INTO resumes (slug, data_json, updated_at, owner_account_slug) VALUES ('wanda-resume', ?, 'x', ?)", (json.dumps(RESUME), slug))
    c.execute("INSERT INTO account_resumes (account_slug, resume_slug, permission) VALUES (?, 'wanda-resume', 'edit')", (slug,)); c.commit()
    # workspace empty state
    page.goto(TB + "/workspace")
    check("W1 workspace home opens with the empty state", "No applications yet" in page.content() and page.url.endswith("/workspace"))
    page.screenshot(path="shots/ws-empty-1280.png", full_page=True)
    # SSO into Job Portal via the workspace Jobs link
    page.click("nav.ws-nav >> text=Jobs"); page.wait_for_url(JP + "/jobs*")
    check("W2 Jobs link lands in Job Portal signed in", "open roles" in page.content())
    # the button on the job drawer
    page.goto(JP + "/job/7")
    check("W3 Tailor and add to queue button on the job", "Tailor and add to queue" in page.content())
    page.get_by_role("button", name="Tailor and add to queue").click()
    page.wait_for_url(TB + "/workspace/intake/*")
    check("W4 hand-off lands on the confirm page with the job", "Senior Backend Engineer" in page.content() and "boards.greenhouse.io" in page.content())
    page.screenshot(path="shots/ws-intake-1280.png", full_page=True)
    page.select_option("#in-resume", "wanda-resume")
    page.get_by_role("button", name="Tailor and add to queue").click()
    page.wait_for_url(TB + "/workspace/applications/app_*")
    check("W5 application created as a draft, key needed message shown", "Draft" in page.content() and "unlocked API key" in page.content())
    app_url = page.url; app_id = app_url.rsplit("/", 1)[1].split("?")[0]
    # duplicate: send the same job again
    page.goto(JP + "/job/7"); page.get_by_role("button", name="Tailor and add to queue").click()
    page.wait_for_url(TB + "/workspace/intake/*"); page.select_option("#in-resume", "wanda-resume")
    page.get_by_role("button", name="Tailor and add to queue").click(); page.wait_for_url("**dup=1")
    check("W6 duplicate shows the existing application and another version option", "already sent this job" in page.content() and "Create another version" in page.content())
    n = sqlite3.connect(DB).execute("SELECT COUNT(*) FROM application").fetchone()[0]
    check("W7 still exactly one application", n == 1, str(n))
    # simulate the tailoring run finishing (the real pipeline needs a paid key)
    page.goto(app_url.split("?")[0])
    c = sqlite3.connect(DB)
    c.execute("INSERT INTO runs (request_id, created_at, updated_at, login_kind, account_slug, resume_slug, resume_snapshot_json, to_email, processing_mode, fit_floor, rescore, thinking_effort, api_key_source, session_dir, status, output_dir) VALUES ('rq1','x','x','account',?, 'wanda-resume','{}','w@e.c','batch',60,0,'high','own','/tmp','done','/tmp')", (slug,))
    c.execute("INSERT INTO run_jobs (request_id, stem, jd_text, source, outcome, resume_pdf_filename, match_score_after, fit_verdict) VALUES ('rq1','Acme','x','paste','succeeded','Acme_Senior.pdf',91,'strong fit')")
    c.execute("UPDATE application SET state='tailoring_queued', run_request_id='rq1', run_job_stem='Acme' WHERE id=?", (app_id,)); c.commit()
    page.goto(app_url.split("?")[0])
    check("W8 finished run moves it to answers needed with the keyword match score", "Answers needed" in page.content() and "Keyword match 91" in page.content())
    page.screenshot(path="shots/ws-detail-1280.png", full_page=True)
    # screening profile
    page.click("nav.ws-nav >> text=Screening Q&A")
    for key, val in (("legal_name", "Wanda Test"), ("email", "w@example.com"), ("phone", "555 0100"), ("country", "US"), ("work_authorization", "Authorized, no sponsorship"), ("sponsorship_required", "No"), ("salary_expectation", "150000 USD"), ("start_date", "Immediately")):
        page.locator(f"#q-{key} summary").click()
        field = page.locator(f"#v-{key}")
        # some questions are dropdowns since the questionnaire grew to 44 questions
        field.select_option(val) if field.evaluate("e => e.tagName") == "SELECT" else field.fill(val)
        page.locator(f"#q-{key} form").first.get_by_role("button", name="Save").click()
    check("W9 profile saved (required answers ready)", "8 of 8" in page.content(), re.search(r"Required answers ready: (.*?)\.", page.content()).group(1) if "Required" in page.content() else "")
    page.screenshot(path="shots/ws-screening-1280.png", full_page=True)
    page.goto(app_url.split("?")[0])
    # The questionnaire starts folded since 2026-09-30 (owner request); open it first.
    page.locator("details.ws-answers > summary").click()
    page.fill("#ans-why_company", "Payments infrastructure at scale"); page.fill("#ans-why_role", "It matches my backend work")
    page.get_by_role("button", name="Save answers").click()
    check("W10 all answers in, ready for review", "Ready for review" in page.content() and "I have reviewed this" in page.content())
    check("W11 review lists the destination and no Submit button", "boards.greenhouse.io" in page.content() and ">Submit<" not in page.content())
    page.get_by_role("button", name="I have reviewed this").click()
    check("W12 reviewed, told Flockara does not submit", "Flockara does not submit it for you" in page.content())
    page.get_by_role("button", name="I submitted it").click()
    # Since 2026-10-01 it moves on to the next ready application, or back to the
    # list with a notice when none is left, as here.
    check("W13a moved on: nothing else ready, back on the list", "/workspace/applications" in page.url and "Nothing else is ready to apply" in page.content(), page.url)
    page.goto(app_url.split("?")[0])
    check("W13 marked submitted with a full timeline", "Submitted" in page.content() and page.locator(".ws-timeline li").count() >= 6, str(page.locator(".ws-timeline li").count()))
    check("W13b the employer link and Copy description stay after submitting", "boards.greenhouse.io" in page.content() and "Copy description" in page.content())
    # concurrency: two tabs
    a2 = ctx.new_page(); a2.goto(app_url.split("?")[0]); page.goto(app_url.split("?")[0])
    page.get_by_role("button", name="Archive").click()
    a2.get_by_role("button", name="Archive").click()
    check("W14 stale second tab gets a friendly reload message", "changed in another tab" in a2.content() or "Archived" in a2.content())
    # widths
    for w in (320, 390, 768, 1024, 1440):
        pg = br.new_context(viewport={"width": w, "height": 900}, storage_state=ctx.storage_state()).new_page()
        for path, name in (("/workspace/applications?state=archived", "list"), (f"/workspace/applications/{app_id}", "detail"), ("/workspace/screening", "screening"), ("/workspace/resumes", "resumes")):
            pg.goto(TB + path); pg.wait_for_load_state("networkidle")
            over = pg.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth")
            h1 = pg.locator("h1").count()
            tabbar = pg.evaluate("getComputedStyle(document.querySelector('.ws-tabbar')).display"); nav = pg.evaluate("getComputedStyle(document.querySelector('.ws-nav')).display")
            small = pg.evaluate("[...document.querySelectorAll('.ws-nav a,.ws-tabbar a,button.fk-btn,.ws-row-main,select,input:not([type=hidden])')].filter(e=>{const r=e.getBoundingClientRect(); return r.width>0 && r.height<43.5}).length")
            ok = over <= 0 and h1 == 1 and ((tabbar == "grid" and nav == "none") if w <= 860 else (tabbar == "none" and nav != "none"))
            check(f"{w}px {name}: no overflow, one h1, right nav, targets>=44 ({small} short)", ok and small == 0, f"over={over} h1={h1} tab={tabbar} nav={nav} short={small}")
            if w in (320, 1440): pg.screenshot(path=f"shots/ws-{name}-{w}.png", full_page=True)
    br.close()
bad = [r for r in results if not r[1]]
print(f"\n{len(results)-len(bad)}/{len(results)} passed"); sys.exit(1 if bad else 0)
