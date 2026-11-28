"""Store screenshots (1280x800) and the small promo tile (440x280), made with the real extension scripts on a
demo page. Run with a Python that has playwright: python3 extension/store/shoot.py"""
import base64, json, pathlib
from playwright.sync_api import sync_playwright

HERE = pathlib.Path(__file__).resolve().parent; EXT = HERE.parent
RULES = (EXT / "rules.json").read_text()
ITEMS = [("legal_name", "Legal name", "Jordan Rivera", "stable"), ("email", "Email", "jordan.rivera@example.com", "stable"),
         ("phone", "Phone", "(512) 555 0147", "stable"), ("linkedin", "LinkedIn", "https://www.linkedin.com/in/jordan-rivera", "stable"),
         ("work_authorization", "Work authorization", "Yes", "stable"), ("sponsorship_required", "Sponsorship", "No", "stable"),
         ("why_company", "Why this company?", "Northwind's payments platform is exactly the scale problem I have spent five years on.", "role"),
         ("salary_expectation", "Salary expectation", "165000 USD", "review")]
PKG = {"application_id": "app_demo", "employer": "Northwind Labs", "title": "Senior Backend Engineer", "fill_kinds": ["stable", "role"], "learned": [],
       "resume": {"filename": "Jordan_Rivera_Northwind.pdf"}, "items": [{"key": k, "label": l, "value": v, "kind": kind, "stale": False} for k, l, v, kind in ITEMS]}
PDF = base64.b64encode(b"%PDF-1.4 demo").decode()
STUB = """window.chrome = { runtime: { id: 'demo', lastError: null, sendMessage: function (m, cb) { var o = {};
  if (m.type === 'flockara.config') o = { rules: %s, bundled: null, messages: {}, disabled: false };
  else if (m.type === 'flockara.pkg') o = %s; else if (m.type === 'flockara.resume') o = { base64: '%s', filename: 'Jordan_Rivera_Northwind.pdf' };
  else o = { ok: true }; setTimeout(function () { cb(o); }, 0); } } };""" % (RULES, json.dumps(PKG), PDF)

with sync_playwright() as p:
    b = p.chromium.launch()
    pg = b.new_page(viewport={"width": 1280, "height": 800})
    pg.add_init_script(STUB); pg.goto("file://" + str(HERE / "demo.html"))
    pg.add_script_tag(path=str(EXT / "matcher.js")); pg.add_script_tag(path=str(EXT / "content.js"))
    pg.evaluate("window.__flockaraRun()"); pg.wait_for_timeout(2500)
    pg.screenshot(path=str(HERE / "screenshot-1-filled.png"))
    tile = b.new_page(viewport={"width": 440, "height": 280}); tile.goto("file://" + str(HERE / "promo.html"))
    tile.screenshot(path=str(HERE / "promo-440x280.png"))
    b.close()
print("ok")
