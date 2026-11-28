"""Browser checks for the 2026-09-24 changes: the Flockara link opens the workspace,
the redundant dashboard banner is gone, batch settings on the confirm page, the
apply button before the answers are done, the Flockara accounts admin page and
the portfolio link. Run after restart.sh; E2E_BROWSER=firefox on this box."""
import json, os, re, sqlite3, sys
from playwright.sync_api import sync_playwright
TB = "http://localhost:18731"; JP = "http://127.0.0.1:18811"
DB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "tb.db")
PW = "a long password 123"
RESUME = {"contact": {"name": "Cara Test", "email": "c@example.com", "phone": "555", "location": "Austin"}, "summary": "Engineer",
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
def layout(pg, label):
    over = pg.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth")
    return over <= 0, f"{label} overflow={over}"

with sync_playwright() as p:
    br = p.firefox.launch() if os.environ.get("E2E_BROWSER") == "firefox" else p.chromium.launch(args=["--no-sandbox", "--disable-gpu"])
    ctx = br.new_context(viewport={"width": 1280, "height": 900}); page = ctx.new_page()
    # a Flockara user with both products approved and a resume
    page.goto(TB + "/signup"); page.fill("#su-name", "Cara"); page.fill("#su-email", "cara@example.com"); page.fill("#su-pw", PW)
    page.click("button[type=submit]"); page.goto(TB + outbox_link("/verify", "cara@example.com")); page.click("text=Confirm email")
    page.goto(TB + "/signin?next=/access"); page.fill("#si-email", "cara@example.com"); page.fill("#si-pw", PW); page.click("button[type=submit]")
    actx = br.new_context(viewport={"width": 1280, "height": 900}); adm = actx.new_page()
    adm.request.post(TB + "/tailorbird/login", form={"username": "boss", "password": "boss-pass-123"})
    for prod in ("tailorbird", "jobportal"):
        adm.goto(TB + "/admin/access"); adm.locator("form", has=adm.locator(f"input[value={prod}]")).first.get_by_role("button", name="Approve").click()
    c = sqlite3.connect(DB)
    slug = c.execute("SELECT legacy_user_id FROM legacy_account_link l JOIN flockara_identity i ON i.id=l.identity_id "
                     "WHERE i.primary_email='cara@example.com' AND product='tailorbird'").fetchone()[0]
    c.execute("INSERT INTO resumes (slug, data_json, updated_at, owner_account_slug) VALUES ('cara-resume', ?, 'x', ?)", (json.dumps(RESUME), slug))
    c.execute("INSERT INTO account_resumes (account_slug, resume_slug, permission) VALUES (?, 'cara-resume', 'edit')", (slug,)); c.commit()

    # 1. Flockara link and the dashboard banner
    page.goto(TB + "/sso/tailorbird"); page.wait_for_url("**/tailorbird/account*")
    html = page.content()
    check("C1 dashboard no longer repeats the workspace banner", "Send jobs from Job Portal to Tailorbird" not in html)
    check("C2 the header still has the Flockara workspace button", page.get_by_role("link", name="Flockara workspace").count() == 1)
    page.screenshot(path="shots/chg-dashboard-1280.png")
    page.locator("a.flockara-text-link").click(); page.wait_for_url("**/workspace")
    check("C3 Tailorbird's Flockara link opens the workspace when signed in", page.url.endswith("/workspace"), page.url)
    page.goto(JP + "/auth/flockara/start?next=/jobs"); page.wait_for_url(JP + "/jobs*")
    page.locator("a.fk-by").first.click(); page.wait_for_url("**/workspace")
    check("C4 Job Portal's by Flockara link opens the workspace when signed in", page.url.endswith("/workspace"), page.url)
    anon = br.new_context().new_page(); anon.goto(TB + "/flockara")
    check("C5 signed out, the same link opens the home page", anon.url.rstrip("/") == TB, anon.url)

    # 2. run settings on the confirm page
    page.goto(JP + "/job/7"); page.get_by_role("button", name="Tailor and add to queue").click(); page.wait_for_url(TB + "/workspace/intake/*")
    page.locator("summary", has_text="Run settings").click()
    check("C6 run settings show processing mode and prompt cache",
          page.locator("#rs-mode").is_visible() and page.locator("#rs-cache").is_visible() and "processing: batch" in page.content())
    check("C7 batch is the default, instant is offered", page.locator("#rs-mode").input_value() == "batch"
          and page.locator("#rs-mode option[value=instant]").count() == 1)
    page.screenshot(path="shots/chg-confirm-1280.png", full_page=True)
    for w in (320, 390):
        page.set_viewport_size({"width": w, "height": 900}); ok, d = layout(page, f"confirm {w}")
        check(f"C8 confirm page with settings open fits at {w}px", ok, d)
        page.screenshot(path=f"shots/chg-confirm-{w}.png", full_page=True)
    page.set_viewport_size({"width": 1280, "height": 900})
    page.select_option("#in-resume", "cara-resume"); page.select_option("#rs-mode", "instant")
    page.get_by_role("button", name="Tailor and add to queue").click(); page.wait_for_url(TB + "/workspace/applications/app_*")
    app_url = page.url.split("?")[0]; app_id = app_url.rsplit("/", 1)[1]

    # 3. apply button before the answers are done (simulate a finished run, as run_ws.py does)
    c = sqlite3.connect(DB)
    c.execute("INSERT INTO runs (request_id, created_at, updated_at, login_kind, account_slug, resume_slug, resume_snapshot_json, to_email, processing_mode, fit_floor, rescore, thinking_effort, api_key_source, session_dir, status, output_dir) VALUES ('rqc','x','x','account',?, 'cara-resume','{}','c@e.c','batch',60,0,'high','own','/tmp','done','/tmp')", (slug,))
    c.execute("INSERT INTO run_jobs (request_id, stem, jd_text, source, outcome, resume_pdf_filename, match_score_after, fit_verdict) VALUES ('rqc','Acme','x','paste','succeeded','Acme_Senior.pdf',91,'strong fit')")
    c.execute("UPDATE application SET state='tailoring_queued', run_request_id='rqc', run_job_stem='Acme' WHERE id=?", (app_id,)); c.commit()
    page.goto(app_url)
    apply = page.get_by_role("link", name=re.compile(r"^Apply on "))
    check("C9 answers still needed, and the apply button is already there",
          "Answers needed" in page.content() and apply.count() == 1 and apply.get_attribute("target") == "_blank")
    check("C10 it points at the employer posting", (apply.get_attribute("href") or "").startswith("https://boards.greenhouse.io/"))
    page.screenshot(path="shots/chg-apply-1280.png")
    page.set_viewport_size({"width": 390, "height": 900}); ok, d = layout(page, "application 390")
    check("C11 application page fits at 390px", ok, d); page.screenshot(path="shots/chg-apply-390.png")
    page.set_viewport_size({"width": 1280, "height": 900})

    # 4. Flockara accounts admin page
    adm.goto(TB + "/tailorbird/account")
    adm.get_by_role("link", name=re.compile("Flockara accounts")).click(); adm.wait_for_url("**/admin/flockara-accounts")
    check("C12 admin reaches Flockara accounts from the dashboard", "cara@example.com" in adm.content())
    adm.fill("#fa-q", "cara"); adm.get_by_role("button", name="Search").click()
    check("C13 search narrows the list", "1 account matching" in adm.content(), re.search(r"\d+ accounts? matching", adm.content()).group(0) if "matching" in adm.content() else "")
    adm.screenshot(path="shots/chg-admin-1280.png", full_page=True)
    card = adm.locator("section.fk-card", has_text="cara@example.com")
    card.locator("summary", has_text="Manage").click()
    adm.screenshot(path="shots/chg-admin-open-1280.png", full_page=True)
    card.get_by_role("button", name="Pause account").click()
    check("C14 pausing shows a notice and the Paused chip", "Account paused." in adm.content() and "Paused" in adm.content())
    page.goto(TB + "/workspace")
    check("C15 the paused person is signed out", "/signin" in page.url, page.url)
    card = adm.locator("section.fk-card", has_text="cara@example.com"); card.locator("summary", has_text="Manage").click()
    card.get_by_role("button", name="Restore account").click()
    check("C16 restore works", "Account restored." in adm.content())
    card = adm.locator("section.fk-card", has_text="cara@example.com"); card.locator("summary", has_text="Manage").click()
    card.locator("input[name=confirm_email]").fill("wrong@example.com"); card.get_by_role("button", name="Delete account").click()
    check("C17 delete refuses a wrong confirmation", "Type the account" in adm.content()
          and sqlite3.connect(DB).execute("SELECT COUNT(*) FROM flockara_identity WHERE primary_email='cara@example.com'").fetchone()[0] == 1)
    for w in (320, 390):
        adm.set_viewport_size({"width": w, "height": 900}); adm.goto(TB + "/admin/flockara-accounts")
        adm.locator("section.fk-card summary", has_text="Manage").first.click()
        ok, d = layout(adm, f"admin {w}"); check(f"C18 Flockara accounts page fits at {w}px", ok, d)
        adm.screenshot(path=f"shots/chg-admin-{w}.png", full_page=True)

    # 5. portfolio link
    anon.goto(TB + "/contact")
    check("C19 contact page links the portfolio", anon.locator("main a[href='https://somasundar.dev']").count() >= 1)
    foot = anon.locator("footer a[href='https://somasundar.dev']")
    check("C20 footer portfolio link is a 44px target", foot.count() == 1 and foot.bounding_box()["height"] >= 44,
          str(foot.bounding_box()) if foot.count() else "missing")
    anon.goto(JP + "/")
    jp = anon.locator("a[href='https://somasundar.dev']")
    check("C21 Job Portal landing links the portfolio", jp.count() == 1 and jp.bounding_box()["height"] >= 44)
    anon.screenshot(path="shots/chg-jp-footer.png", full_page=True)
    br.close()
bad = [r for r in results if not r[1]]
print(f"\n{len(results)-len(bad)}/{len(results)} passed"); sys.exit(1 if bad else 0)
