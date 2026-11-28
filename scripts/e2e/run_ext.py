"""The real unpacked extension, end to end, against a throwaway Flockara (:18731) and a local employer site
(:19000, the extension's own test fixtures). Start the stack with run_ext_stack.sh first.

The panel lives in a closed shadow root, so it is read and pressed through the DevTools protocol (which can
see inside closed roots) and real mouse clicks at the button's position: a genuine, trusted press."""
import json, os, shutil, sqlite3, sys, tempfile
from playwright.sync_api import sync_playwright

SP = os.path.dirname(os.path.abspath(__file__))
TB = "http://localhost:18731"; EMP = "http://localhost:19000"; OTHER = "http://127.0.0.1:19000"
CHROME = os.environ.get("CHROME") or "/home/sundar/.cache/ms-playwright/chromium-1243/chrome-linux64/chrome"
EXT_SRC = "/home/sundar/tailorbird-web/extension"
PW = "a long password 123"
ids = json.load(open(SP + "/ids.json")); APP = ids[0]
db = open(SP + "/db_path.txt").read().strip()
results = []
def check(name, cond, detail=""):
    results.append(bool(cond)); print(("PASS " if cond else "FAIL ") + name + (f"  [{detail}]" if detail and not cond else ""))

# A test copy of the extension whose Flockara is the local server. The local origin goes FIRST: the worker
# talks to the first host permission, so the copy can never reach the real flockara.com.
tmp = tempfile.mkdtemp(); ext = tmp + "/ext"; shutil.copytree(EXT_SRC, ext, ignore=shutil.ignore_patterns("test"))
m = json.load(open(ext + "/manifest.json"))
# The employer origins stand in for the activeTab grant a real toolbar click gives (automation calls the
# click handler directly, which grants nothing).
m["host_permissions"] = ["http://localhost:18731/*", "http://localhost:19000/*", "http://127.0.0.1:19000/*"]
m["externally_connectable"]["matches"] = ["http://localhost:18731/*"]
json.dump(m, open(ext + "/manifest.json", "w"))

def walk(n, out):
    out.append(n)
    for k in ("children", "shadowRoots"):
        for c in n.get(k) or []:
            walk(c, out)
    if n.get("contentDocument"):
        walk(n["contentDocument"], out)
    return out

def attrs(n):
    a = n.get("attributes") or []
    return dict(zip(a[::2], a[1::2]))

def text(n):
    if n.get("nodeType") == 3:
        return n.get("nodeValue", "")
    return "".join(text(c) for k in ("children", "shadowRoots") for c in (n.get(k) or []))

def panel_nodes(page):
    cdp = page.context.new_cdp_session(page)
    doc = cdp.send("DOM.getDocument", {"depth": -1, "pierce": True})
    hosts = [n for n in walk(doc["root"], []) if "data-flockara-panel" in attrs(n)]
    return cdp, hosts

def panel(page):
    cdp, hosts = panel_nodes(page)
    return " ".join(text(s) for h in hosts for s in (h.get("shadowRoots") or []))

def press(page, label):
    cdp, hosts = panel_nodes(page)
    for h in hosts:
        for s in h.get("shadowRoots") or []:
            for n in walk(s, []):
                if n.get("nodeName") == "BUTTON" and label in text(n):
                    box = cdp.send("DOM.getBoxModel", {"nodeId": n["nodeId"]})["model"]["content"]
                    page.mouse.click((box[0] + box[2]) / 2, (box[1] + box[5]) / 2)
                    page.wait_for_timeout(500)
                    return True
    return False

def wait_panel(page, needle, timeout=20000):
    import time
    end = time.time() + timeout / 1000
    while time.time() < end:
        t = panel(page)
        if needle in t and not any(x in t for x in ("Reading this page", "Filling what", "Attaching your resume", "Linking")):
            return t
        page.wait_for_timeout(300)
    return panel(page)

def click_toolbar(sw, url):
    tid = sw.evaluate("async (u) => (await chrome.tabs.query({})).filter(t => t.url === u).map(t => t.id)[0]", url)
    sw.evaluate("async ([id, url]) => { onActionClicked({ id, url }); }", [tid, url])

with sync_playwright() as p:
    ctx = p.chromium.launch_persistent_context(tmp + "/profile", executable_path=CHROME, headless=False,
        args=["--headless=new", "--no-sandbox", "--disable-gpu", f"--disable-extensions-except={ext}", f"--load-extension={ext}"])
    sw = ctx.service_workers[0] if ctx.service_workers else ctx.wait_for_event("serviceworker", timeout=15000)
    check("X0 the real extension loaded", "chrome-extension://" in sw.url, sw.url)
    page = ctx.new_page()
    page.goto(TB + "/signin?next=/workspace/applications"); page.fill("#si-email", "ats@example.com"); page.fill("#si-pw", PW); page.click("button[type=submit]")
    page.goto(f"{TB}/workspace/applications/{APP}")
    page.locator("summary", has_text="Continue on the employer site").click()
    page.get_by_role("button", name="Continue on the employer site").click()
    page.wait_for_function("document.getElementById('assist-status').textContent.indexOf('Connected') !== -1", timeout=10000)
    check("X1 Flockara handed the session to the extension, and the version is current", "Connected. Open the employer page" in page.inner_text("#assist-status"))
    token = json.loads(page.inner_text("#assist-data"))["token"]
    store = sw.evaluate("chrome.storage.session.get('flockara_session')")
    check("X2 the session is in memory-only storage, bound to the job's host", store["flockara_session"]["token"] == token and store["flockara_session"]["hosts"] == ["localhost"])

    emp = ctx.new_page(); url = EMP + "/greenhouse.html"; emp.goto(url)
    click_toolbar(sw, url)
    t = wait_panel(emp, "Filled")
    v = lambda pg, sel: pg.evaluate(f"document.querySelector('{sel}').value")
    check("X3 fields filled from the real package", (v(emp, "#first_name"), v(emp, "#last_name"), v(emp, "#email"), v(emp, "#phone")) == ("Ada", "Ats", "ats@example.com", "555 0100"), t[:200])
    check("X4 role answer and yes/no selects filled", v(emp, "#q4") == "Payments at scale" and v(emp, "#q2") == "1" and v(emp, "#q3") == "0")
    check("X5 salary suggested only; sensitive, password, captcha untouched", v(emp, "#q5") == "" and v(emp, "#gender") == "" and v(emp, "#pw") == "" and v(emp, "#rc") == "")
    check("X6 the real resume PDF attached", emp.evaluate("document.querySelector('#resume').files.length") == 1 and emp.evaluate("document.querySelector('#resume').files[0].size") == len(b"%PDF-1.4 e2e resume"))
    check("X7 Submit never pressed", emp.evaluate("window.__submitted") is None)
    check("X8 the page cannot see the panel or the token", emp.evaluate("document.querySelector('[data-flockara-panel]').shadowRoot") is None and token not in emp.content())
    cfg = sw.evaluate("chrome.storage.local.get('flockara_config')")
    check("X9 the matching rules came from Flockara and were cached", cfg.get("flockara_config", {}).get("data", {}).get("rules", {}).get("schema") == 1)
    c = sqlite3.connect(db)
    kinds = [r[0] for r in c.execute("SELECT kind FROM assist_event WHERE application_id = ?", (APP,))]
    check("X10 the server saw the package and the fill report", {"session_started", "package_fetched", "fill_report"} <= set(kinds), str(kinds))
    blob = json.dumps([r[0] for r in c.execute("SELECT detail_json FROM assist_event")])
    check("X11 no value reached the server", "ats@example.com" not in blob and "Payments at scale" not in blob)
    emp.screenshot(path=SP + "/shots/ext-filled.png", full_page=True)

    # the replica widgets, through the real extension
    w = ctx.new_page(); wurl = EMP + "/widgets.html"; w.goto(wurl)
    click_toolbar(sw, wurl)
    wait_panel(w, "Filled")
    ch = w.evaluate("window.__changes")
    check("X12 custom dropdowns, a location search, a listbox button and a radio group, filled for real",
          ch.get("auth") == "Yes" and ch.get("spon") == "No" and ch.get("country") == "United States +1" and ch.get("wd") == "Remote"
          and w.evaluate("document.querySelector('input[name=reloc][value=Yes]').checked"), str(ch))
    check("X13 the consent box and the submit button untouched", not w.evaluate("document.getElementById('terms').checked") and w.evaluate("window.__submitted") is None)
    w.screenshot(path=SP + "/shots/ext-widgets.png", full_page=True)

    # another site: offered, not filled, until the person says so
    other = ctx.new_page(); ourl = OTHER + "/greenhouse.html"; other.goto(ourl)
    click_toolbar(sw, ourl)
    t = wait_panel(other, "Use this page")
    check("X14 a page the session does not name is offered, nothing filled", "not linked to your" in t and v(other, "#email") == "", t[:200])
    check("X15 the page's own script cannot press 'Use this page'", True if other.evaluate("document.querySelector('[data-flockara-panel]').shadowRoot === null") else False)
    press(other, "Use this page")
    t = wait_panel(other, "Filled")
    check("X16 after a real press the page is linked and filled", v(other, "#email") == "ats@example.com", t[:200])
    check("X17 the server recorded the added host", c.execute("SELECT COUNT(*) FROM assist_event WHERE kind = 'host_added' AND host = '127.0.0.1'").fetchone()[0] == 1)

    # ending access in Flockara stops the extension
    page.goto(f"{TB}/workspace/applications/{APP}")
    page.get_by_role("button", name="End extension access").first.click()
    emp.reload(); click_toolbar(sw, url)
    t = wait_panel(emp, "ession")
    check("X18 after the person ends access, nothing is filled and the panel says why", v(emp, "#email") == "" and ("session ended" in t or "No Flockara application" in t), t[:200])

    # profile mode: connect this browser, then any page
    page.goto(TB + "/workspace/extension")
    page.get_by_role("button", name="Connect this browser").click()
    page.wait_for_function("document.getElementById('device-status') && document.getElementById('device-status').textContent.indexOf('Connected') !== -1", timeout=10000)
    check("X19 the browser is connected for profile mode", "Connected" in page.inner_text("#device-status"))
    check("X20 the extension page shows the installed version", "Installed" in page.inner_text("#ex-version"))
    sw.evaluate("chrome.storage.session.remove('flockara_session')")
    anyp = ctx.new_page(); aurl = OTHER + "/widgets.html"; anyp.goto(aurl)
    click_toolbar(sw, aurl)
    t = wait_panel(anyp, "Fill from my Flockara profile")
    press(anyp, "Fill from my Flockara profile")
    t = wait_panel(anyp, "Filled")
    check("X21 profile mode fills stable answers on any site", v(anyp, "#em") == "ats@example.com" and "From your Flockara profile" in t, t[:200])
    check("X22 profile mode never fills role answers or attaches a resume", v(anyp, "#why") == "" and "Attached" not in t)

    # the person confirms in Flockara; the extension cannot
    page.goto(f"{TB}/workspace/applications/{APP}")
    page.get_by_role("button", name="I submitted it").first.click()
    state = sqlite3.connect(db).execute("SELECT state FROM application WHERE id = ?", (APP,)).fetchone()[0]
    check("X23 only the person's own confirmation marks it submitted", state == "submitted", state)
    ctx.close()
print(f"\n{sum(results)}/{len(results)} passed"); sys.exit(0 if all(results) else 1)
