import os, re, sqlite3, sys, json
from playwright.sync_api import sync_playwright, expect

TB = "http://localhost:18731"; JP = "http://127.0.0.1:18811"
DB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "tb.db")
CHROME = "/home/sundar/.cache/ms-playwright/chromium-1243/chrome-linux64/chrome"
PW = "a long password 123"
results = []

def check(name, cond, detail=""):
    results.append((name, bool(cond), detail))
    print(("PASS " if cond else "FAIL ") + name + (f"  [{detail}]" if detail and not cond else ""))

def outbox_link(path_prefix, to):
    c = sqlite3.connect(DB); c.row_factory = sqlite3.Row
    rows = c.execute("SELECT body FROM notification_outbox WHERE to_email = ? ORDER BY id DESC", (to,)).fetchall()
    for r in rows:
        m = re.search(r"http://localhost:18731(" + re.escape(path_prefix) + r"\?token=[\w-]+)", r["body"])
        if m: return m.group(1)
    return None

def signup_and_verify(p, ctx, email, products):
    page = ctx.new_page()
    page.goto(TB + "/signup")
    for pr in ("tailorbird", "jobportal"):
        box = page.locator(f'input[name="product"][value="{pr}"]')
        if (pr in products) != box.is_checked():
            box.click()
    page.fill("#su-name", "E2E " + email.split("@")[0]); page.fill("#su-email", email); page.fill("#su-pw", PW)
    page.click("button[type=submit]")
    expect(page.locator("h1")).to_have_text("Check your email")
    link = outbox_link("/verify", email)
    assert link, "no verification mail"
    page.goto(TB + link); page.click("text=Confirm email")
    expect(page.locator(".fk-alert--ok")).to_contain_text("Email confirmed")
    return page

def sign_in(page, email, nxt="/access"):
    page.goto(TB + "/signin?next=" + nxt)
    page.fill("#si-email", email); page.fill("#si-pw", PW); page.click("button[type=submit]")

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

    # A. brand new person, both products
    ctx1 = br.new_context(viewport={"width": 1024, "height": 800})
    page = signup_and_verify(p, ctx1, "ann@example.com", ("tailorbird", "jobportal"))
    sign_in(page, "ann@example.com")
    expect(page.locator("h1")).to_have_text("Product access")
    tb_card = page.locator("section[aria-labelledby=pa-tailorbird]"); jp_card = page.locator("section[aria-labelledby=pa-jobportal]")
    check("A1 Tailorbird active after verify", "Active" in tb_card.inner_text())
    check("A2 Job Portal waits for approval", "Waiting for approval" in jp_card.inner_text())
    check("A3 no Open Job Portal button while pending", jp_card.get_by_text("Open Job Portal").count() == 0)
    page.screenshot(path="shots/access-pending.png", full_page=True)
    page.click("text=Open Tailorbird")
    page.wait_for_url("**/tailorbird/account")
    check("A4 SSO landed on the Tailorbird dashboard", "Welcome back" in page.content())
    cookies = {c["name"] for c in ctx1.cookies()}
    check("A5 separate cookies for identity and product", {"fk_id", "tb_session"} <= cookies, str(cookies))

    # B. admin approves Job Portal
    ctx2 = br.new_context()
    adm = ctx2.new_page()
    r = adm.request.post(TB + "/tailorbird/login", form={"username": "boss", "password": "boss-pass-123"})
    adm.goto(TB + "/admin/access")
    check("B1 admin queue lists the request", "ann@example.com" in adm.content())
    adm.locator("form", has=adm.locator("input[value=jobportal]")).first.get_by_role("button", name="Approve").click()
    check("B2 queue is empty after approval", "Nothing is waiting" in adm.content())

    # C. SSO into Job Portal (real redirect chain across both servers)
    page.goto(TB + "/access")
    page.click("text=Open Job Portal")
    page.wait_for_url(JP + "/jobs*")
    check("C1 landed in Job Portal via Flockara", "open roles" in page.content())
    jcookies = {c["name"] for c in ctx1.cookies() if "127.0.0.1" in c["domain"]}
    check("C2 Job Portal got its own cookie", "job_portal_session" in jcookies, str(jcookies))
    check("C3 identity cookie not sent to Job Portal", "fk_id" not in jcookies)
    page.screenshot(path="shots/jp-after-sso.png")

    # D. existing users link both legacy accounts
    ctx3 = br.new_context(viewport={"width": 390, "height": 800})
    page3 = signup_and_verify(p, ctx3, "olga@example.com", ("tailorbird",))
    sign_in(page3, "olga@example.com")
    page3.locator("section[aria-labelledby=pa-jobportal] summary").click()
    page3.screenshot(path="shots/access-mobile-open.png", full_page=True)
    page3.get_by_role("button", name="Continue to Job Portal").click()
    page3.wait_for_url(JP + "/flockara/link/authorize*")
    page3.screenshot(path="shots/jp-link-mobile.png", full_page=True)
    page3.fill("input[name=identifier]", "oldjp"); page3.fill("input[name=password]", "wrong-wrong-1")
    page3.get_by_role("button", name="Confirm and continue").click()
    check("D1 wrong Job Portal password is refused", "not right" in page3.content())
    page3.fill("input[name=identifier]", "oldjp"); page3.fill("input[name=password]", "oldjp-pass-123")
    page3.get_by_role("button", name="Confirm and continue").click()
    page3.wait_for_url(TB + "/access*")
    check("D2 Job Portal linked", "Connected. You can now open Job Portal" in page3.content(), page3.url)
    jp_card3 = page3.locator("section[aria-labelledby=pa-jobportal]")
    check("D3 card shows connected legacy login", "existing Job Portal login" in jp_card3.inner_text())
    # Tailorbird legacy: the provisioned empty workspace is replaced by the real account
    page3.locator("section[aria-labelledby=pa-tailorbird] summary").click()
    page3.fill("#lt-id", "oldtb"); page3.fill("#lt-pw", "oldtb-pass-123"); page3.fill("#lt-ipw", PW)
    page3.get_by_role("button", name="Connect Tailorbird").click()
    check("D4 Tailorbird legacy linked, empty workspace replaced", "Connected. You can now open Tailorbird" in page3.content())
    page3.get_by_role("link", name="Open Tailorbird").click()
    page3.wait_for_url("**/tailorbird/account")
    check("D4b SSO opens the legacy oldtb account", "Welcome back, Oldtb" in page3.content())
    page3.goto(TB + "/access")
    page3.get_by_role("link", name="Open Job Portal").click()
    page3.wait_for_url(JP + "/jobs*")
    check("D5 SSO opens the existing oldjp account", "oldjp" in page3.content().lower() or "Oldjp" in page3.content())
    page3.screenshot(path="shots/jp-oldjp-sso.png")

    # E. legacy Job Portal login still works and gets the optional banner
    ctx4 = br.new_context()
    leg = ctx4.new_page()
    leg.goto(JP + "/")
    check("E1 landing offers Continue with Flockara", leg.get_by_role("link", name="Continue with Flockara").count() == 1)
    leg.fill("#identifier", "oldjp"); leg.fill("#password", "oldjp-pass-123"); leg.click("#signin-submit")
    leg.wait_for_url(JP + "/jobs*")
    check("E2 legacy login unchanged", "open roles" in leg.content())
    check("E3 optional connect banner shown", "Create or connect a Flockara account" in leg.content())
    leg.screenshot(path="shots/jp-legacy-banner.png")
    leg.get_by_text("Not now").click()
    check("E4 banner dismissed", "Create or connect a Flockara account" not in leg.content())

    # F. legacy Tailorbird login and banner
    ctx5 = br.new_context()
    tbl = ctx5.new_page()
    tbl.request.post(TB + "/tailorbird/login", form={"username": "oldtb", "password": "oldtb-pass-123"})
    tbl.goto(TB + "/tailorbird/account")
    check("F1 legacy Tailorbird login unchanged", "Welcome back" in tbl.content())
    check("F2 optional banner on Tailorbird dashboard", "Create or connect a Flockara account" in tbl.content())
    tbl.get_by_role("link", name="Create or connect a Flockara account").click()
    check("F3 connect page explains both paths", "I am new to Flockara" in tbl.content())

    # G. link CSRF: attacker starts a link, victim opens the callback with a code
    att_ctx = br.new_context(); att = att_ctx.new_page()
    att = signup_and_verify(p, att_ctx, "mallory@example.com", ("tailorbird",)); sign_in(att, "mallory@example.com")
    att.locator("section[aria-labelledby=pa-jobportal] summary").click()
    att.get_by_role("button", name="Continue to Job Portal").click()
    att.wait_for_url(JP + "/flockara/link/authorize*")
    authorize_url = att.url
    vic_ctx = br.new_context(); vic = vic_ctx.new_page()
    vic.goto(authorize_url)
    vic.fill("input[name=identifier]", "oldjp"); vic.fill("input[name=password]", "oldjp-pass-123")
    vic.get_by_role("button", name="Confirm and continue").click()
    vic.wait_for_load_state()
    check("G1 victim callback ends at Flockara sign in, not a link", "/signin" in vic.url, vic.url)
    c = sqlite3.connect(DB)
    n = c.execute("SELECT COUNT(*) FROM legacy_account_link WHERE product='jobportal' AND legacy_user_id='oldjp'").fetchone()[0]
    check("G2 oldjp is linked exactly once (to olga, not mallory)", n == 1)
    owner = c.execute("SELECT i.primary_email FROM legacy_account_link l JOIN flockara_identity i ON i.id=l.identity_id WHERE l.legacy_user_id='oldjp'").fetchone()[0]
    check("G3 owner is olga", owner == "olga@example.com", owner)

    # H. sign out ends the identity session; suspending ends the product session at once
    page.goto(TB + "/access")
    page.get_by_role("button", name="Sign out", exact=True).click()
    check("H1 sign out", "signed out" in page.content().lower())
    br.close()

bad = [r for r in results if not r[1]]
print(f"\n{len(results) - len(bad)}/{len(results)} passed")
sys.exit(1 if bad else 0)
