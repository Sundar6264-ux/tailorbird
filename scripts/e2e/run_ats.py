import json, re, sqlite3, sys
from playwright.sync_api import sync_playwright, expect
TB = "http://localhost:18731"
CHROME = "/home/sundar/.cache/ms-playwright/chromium-1243/chrome-linux64/chrome"
PW = "a long password 123"
IDS = json.load(open("ids.json")); MODE = open("mode_path.txt").read().strip()
results = []
def check(name, cond, detail=""):
    results.append((name, bool(cond))); print(("PASS " if cond else "FAIL ") + name + (f"  [{detail}]" if detail and not cond else ""))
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
    ctx = br.new_context(viewport={"width": 1280, "height": 900}); page = ctx.new_page()
    page.goto(TB + "/signin?next=/workspace/applications"); page.fill("#si-email", "ats@example.com"); page.fill("#si-pw", PW); page.click("button[type=submit]")
    a1, a2 = IDS
    page.goto(f"{TB}/workspace/applications/{a1}")
    check("A1 reviewed application offers review and send, with the promise", "Review and send" in page.content() and "Nothing is sent until you do" in page.content())
    page.get_by_role("link", name="Review and send").click()
    page.wait_for_url("**/submit")
    body = page.content()
    check("A2 review page shows destination, resume, questions and consent", all(t in body for t in ("Acme Corp", "Acme_Senior.pdf", "Are you legally authorized", "I authorize Flockara to send this application")))
    check("A3 send is disabled until required answers are approved", page.get_by_role("button", name="Send application to Acme Corp").is_disabled())
    page.screenshot(path="shots/ats-review-1280.png", full_page=True)
    for cb in page.locator("input[type=checkbox][name^=approve_]").all(): cb.check()
    page.select_option("select[name=val_question_6]", "10")
    page.get_by_role("button", name="Save my choices").click()
    page.wait_for_url("**notice=**")
    check("A4 after approving, send is enabled", page.get_by_role("button", name="Send application to Acme Corp").is_enabled())
    check("A5 salary is suggested but not approved automatically", "Suggested" in page.content() and "150000 USD" in page.content())
    check("A6 voluntary demographic questions are labelled and blank", "Voluntary" in page.content() and page.locator("select[name=val_gender]").input_value() == "")
    page.screenshot(path="shots/ats-approved-1280.png", full_page=True)
    page.locator("input[name=consent_data_compliance]").check(); page.locator("input[name=confirm]").check()
    page.get_by_role("button", name="Send application to Acme Corp").click()
    page.wait_for_url(f"**/workspace/applications/{a1}*")
    check("A7 submitted with a clear message", "Submitted" in page.content() and "accepted" in page.content())
    c = sqlite3.connect(open("db_path.txt").read().strip())
    check("A8 exactly one attempt recorded as success", c.execute("SELECT COUNT(*), MIN(status) FROM submission_attempt WHERE application_id=?", (a1,)).fetchone() == (1, "success"))
    page.goto(f"{TB}/workspace/applications/{a1}/submit")
    check("A9 no second send is offered", "Send application to" not in page.content())
    # uncertain path
    open(MODE, "w").write("uncertain")
    page.goto(f"{TB}/workspace/applications/{a2}/submit")
    for cb in page.locator("input[type=checkbox][name^=approve_]").all(): cb.check()
    page.select_option("select[name=val_question_6]", "11"); page.get_by_role("button", name="Save my choices").click(); page.wait_for_url("**notice=**")
    page.locator("input[name=consent_data_compliance]").check(); page.locator("input[name=confirm]").check()
    page.get_by_role("button", name="Send application to Acme Corp").click(); page.wait_for_url(f"**/workspace/applications/{a2}*")
    check("B1 unclear result is shown as unclear, not success", "could not confirm" in page.content().lower() and "Submitted" not in page.locator("h1 + p").first.inner_text())
    page.goto(f"{TB}/workspace/applications/{a2}/submit")
    check("B2 no resend button, resolution offered", "Send application to" not in page.content() and "It arrived" in page.content())
    page.screenshot(path="shots/ats-uncertain-1280.png", full_page=True)
    open(MODE, "w").write("")
    page.get_by_role("button", name="It did not arrive").click(); page.wait_for_url(f"**/workspace/applications/{a2}*")
    check("B3 after 'did not arrive' it is back to reviewed", "Reviewed" in page.content())
    page.goto(f"{TB}/workspace/applications/{a2}/submit"); page.locator("input[name=consent_data_compliance]").check(); page.locator("input[name=confirm]").check()
    page.get_by_role("button", name="Send application to Acme Corp").click(); page.wait_for_url(f"**/workspace/applications/{a2}*")
    n = c.execute("SELECT COUNT(*) FROM submission_attempt WHERE application_id=?", (a2,)).fetchone()[0]
    check("B4 one fresh attempt succeeded (2 attempts total)", n == 2 and "Submitted" in page.content(), str(n))
    # widths
    for w in (320, 390, 768, 1024, 1440):
        pg = br.new_context(viewport={"width": w, "height": 900}, storage_state=ctx.storage_state()).new_page()
        pg.goto(f"{TB}/workspace/applications/{a1}/submit"); pg.wait_for_load_state("networkidle")
        over = pg.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth")
        short = pg.evaluate("[...document.querySelectorAll('.ws-main button,.ws-main select,.ws-main input:not([type=hidden]):not([type=checkbox]),.ws-main a.fk-btn')].filter(e=>{const r=e.getBoundingClientRect(); return r.width>0 && r.height<43.5}).length")
        check(f"{w}px review page: no overflow, one h1, targets >= 44 ({short} short)", over <= 0 and pg.locator("h1").count() == 1 and short == 0, f"over={over} short={short}")
        if w in (320, 1440): pg.screenshot(path=f"shots/ats-submitted-{w}.png", full_page=True)
    br.close()
bad = [r for r in results if not r[1]]
print(f"\n{len(results)-len(bad)}/{len(results)} passed"); sys.exit(1 if bad else 0)
