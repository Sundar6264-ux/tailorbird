"""Drives the real content.js and matcher.js in a browser against fixture pages, with chrome.runtime stubbed:
hand written edge cases, replicas of the widgets real application forms use (widgets.html), and forms captured
from real public Greenhouse, Lever, Ashby and Workable pages (fixtures/real). Nothing here touches a real
employer site.

    python3 extension/test/run_content_tests.py          (pip install playwright==1.63.0)
Set E2E_BROWSER=firefox to run on Firefox, or CHROME to use a specific Chromium."""
import base64, json, os, sys, pathlib
from playwright.sync_api import sync_playwright

HERE = pathlib.Path(__file__).resolve().parent
EXT = HERE.parent
RULES = json.loads((EXT / "rules.json").read_text())
PDF = base64.b64encode(b"%PDF-1.4 fake resume").decode()
ITEMS = [("legal_name", "Legal name", "Ada Lovelace Test", "stable"), ("email", "Email", "ada@example.com", "stable"),
         ("phone", "Phone", "555 0100", "stable"), ("city", "City", "Austin", "stable"), ("country", "Country", "United States", "stable"),
         ("linkedin", "LinkedIn", "https://linkedin.com/in/ada", "stable"), ("work_authorization", "Work authorization", "Yes", "stable"),
         ("sponsorship_required", "Sponsorship", "No", "stable"), ("relocation", "Relocation", "Yes", "stable"),
         ("remote_preference", "Remote preference", "Remote", "stable"),
         ("salary_expectation", "Salary expectation", "150000 USD", "review"), ("start_date", "Start date", "2026-11-02", "review"),
         ("why_company", "Why this company?", "Payments at scale", "role"), ("why_role", "Why this role?", "Backend fit", "role")]
PKG = {"application_id": "app_x", "employer": "Acme", "title": "Engineer", "provider": "greenhouse", "withheld_sensitive": 0,
       "fill_kinds": ["stable", "role"], "learned": [], "resume": {"filename": "Ada_Test.pdf", "sha256": "0" * 64}, "expires_in": 3600,
       "items": [{"key": k, "label": l, "value": v, "kind": kind, "stale": False} for k, l, v, kind in ITEMS]}
PROFILE = dict(PKG, mode="profile", resume=None, fill_kinds=["stable"], items=[i for i in PKG["items"] if i["kind"] == "stable"])

# chrome.runtime replica. scenario picks what flockara.pkg answers: "ok", "none" (no session), "host" (host
# not linked yet, linked after addHost), or "reloaded" (the extension was updated under the page).
STUB = """
(function () {
  var scenario = %(scenario)s, linked = false;
  window.__reports = []; window.__msgs = [];
  var orig = Element.prototype.attachShadow;               // tests only: keep the panel reachable
  Element.prototype.attachShadow = function (o) { var r = orig.call(this, Object.assign({}, o, { mode: 'open' })); return r; };
  window.chrome = { runtime: { id: scenario === 'reloaded' ? undefined : 'test', lastError: null, sendMessage: function (msg, cb) {
    window.__msgs.push(msg.type);
    var out = {};
    if (msg.type === 'flockara.config') out = { rules: %(rules)s, bundled: %(rules)s, messages: {}, disabled: false, profile_linked: scenario === 'none' };
    else if (msg.type === 'flockara.pkg') out = scenario === 'none' ? { error: 'no_session' } : (scenario === 'host' && !linked) ? { error: 'host_not_allowed', employer: 'Acme' } : %(pkg)s;
    else if (msg.type === 'flockara.profile') out = %(profile)s;
    else if (msg.type === 'flockara.addHost') { linked = true; out = { ok: true }; }
    else if (msg.type === 'flockara.resume') out = { base64: '%(pdf)s', filename: 'Ada_Test.pdf' };
    else if (msg.type === 'flockara.report') { window.__reports.push(msg.report); out = { ok: true }; }
    else if (msg.type === 'flockara.frames') { window.__iframes = msg.hosts; out = { ok: true }; }
    else if (msg.type === 'flockara.open') { window.__opened = msg.path; out = { ok: true }; }
    setTimeout(function () { cb(out); }, 0);
  } } };
})();
"""

results = []
def check(name, cond, detail=""):
    results.append(bool(cond)); print(("PASS " if cond else "FAIL ") + name + (f"  [{detail}]" if detail and not cond else ""))

def load(page, fixture, pkg=None, scenario="ok"):
    page.add_init_script(STUB % {"scenario": json.dumps(scenario), "rules": json.dumps(RULES), "pkg": json.dumps(pkg or PKG),
                                  "profile": json.dumps(PROFILE), "pdf": PDF})
    page.goto("file://" + str(HERE / "fixtures" / fixture))
    page.add_script_tag(path=str(EXT / "matcher.js")); page.add_script_tag(path=str(EXT / "content.js"))

def panel(page):
    return page.evaluate("(() => { var h = document.querySelector('[data-flockara-panel]'); return h && h.shadowRoot ? h.shadowRoot.textContent : ''; })()")

def run(page, until=None):
    page.evaluate("window.__flockaraRun()")
    page.wait_for_function("(() => { var h = document.querySelector('[data-flockara-panel]'); var t = h && h.shadowRoot ? h.shadowRoot.textContent : ''; return t && !/Reading this page|Attaching your resume|Filling what|Linking/.test(t); })()", timeout=20000)
    page.wait_for_timeout(250)

def settle(page):
    """Wait for the panel to finish whatever a press started."""
    page.wait_for_function("(() => { var h = document.querySelector('[data-flockara-panel]'); var t = h && h.shadowRoot ? h.shadowRoot.textContent : ''; return t && !/Reading this page|Attaching your resume|Filling what|Linking/.test(t); })()", timeout=20000)
    page.wait_for_timeout(250)

def press(page, text):
    """A real, trusted click on a panel button, the way a person presses it."""
    page.locator("[data-flockara-panel] button", has_text=text).first.click()
    page.wait_for_timeout(400)

def val(page, sel): return page.evaluate(f"document.querySelector('{sel}').value")
def js(page, expr): return page.evaluate(expr)

with sync_playwright() as p:
    if os.environ.get("E2E_BROWSER") == "firefox":
        b = p.firefox.launch()
    else:
        b = p.chromium.launch(executable_path=os.environ.get("CHROME") or None, args=["--no-sandbox", "--disable-gpu"])
    def newpage(): return b.new_context(viewport={"width": 1100, "height": 900}).new_page()

    # ---------------------------------------------------------------------------------------------- basics
    pg = newpage(); load(pg, "greenhouse.html"); run(pg)
    check("G1 names split, email, phone, linkedin filled", (val(pg, "#first_name"), val(pg, "#last_name"), val(pg, "#email"), val(pg, "#phone"), val(pg, "#q1")) == ("Ada", "Lovelace Test", "ada@example.com", "555 0100", "https://linkedin.com/in/ada"))
    check("G2 yes/no selects matched to the right option", val(pg, "#q2") == "1" and val(pg, "#q3") == "0")
    check("G3 role answer filled", val(pg, "#q4") == "Payments at scale")
    check("G4 salary (review kind) is not filled, only suggested", val(pg, "#q5") == "" and "Suggestions" in panel(pg) and "150000 USD" in panel(pg))
    check("G5 unrelated question left empty", val(pg, "#q6") == "")
    check("G6 sensitive, password, captcha and card fields untouched", (val(pg, "#gender"), val(pg, "#veteran"), val(pg, "#pw"), val(pg, "#rc"), val(pg, "#cc")) == ("", "", "", "", ""))
    check("G7 the page's own submit was never triggered", js(pg, "window.__submitted") is None)
    check("G8 filled fields are marked", js(pg, "document.querySelectorAll('[data-flockara-filled]').length") >= 8)
    check("G9 resume attached", js(pg, "document.querySelector('#resume').files.length") == 1 and js(pg, "document.querySelector('#resume').files[0].name") == "Ada_Test.pdf")
    rep = [r for r in js(pg, "window.__reports") if r["kind"] == "fill_report"][0]
    check("G10 report has keys and confidence only, never values", "ada@example.com" not in json.dumps(rep) and {"key": "email", "confidence": "high"} in rep["filled"] and rep["resume"] == "attached" and rep["rules_version"] == RULES["version"])
    pg.close()

    # Bot traps (2026-10-01): Workday's is named "website" and its label says it is for robots; the portfolio
    # rule would take it if the label and data-automation-id were not read (it is the only "website" on that page).
    pg = newpage(); load(pg, "workday_trap.html", dict(PKG, items=PKG["items"] + [
        {"key": "portfolio", "label": "Portfolio", "value": "https://ada.dev", "kind": "stable", "stale": False}])); run(pg)
    check("T1 Workday's bot trap and a labelled trap stay empty while the email beside them fills",
          (val(pg, "#trap"), val(pg, "#trap2"), val(pg, "#email")) == ("", "", "ada@example.com"))
    trap_rep = [r for r in js(pg, "window.__reports") if r["kind"] == "fill_report"][0]
    # Before the fix the traps were not filled, but the panel offered them as the "Portfolio" field ("Which field
    # is it? ... Use 1"), one click from filling a bot trap: matched on the names "website" and "url" alone.
    check("T2 the traps are not even offered as a choice", trap_rep["ambiguous"] == 0 and trap_rep["uncertain"] == []
          and "robots only" not in panel(pg) and "if you are human" not in panel(pg))
    check("T3 nothing was submitted", js(pg, "window.__submitted") is None)
    pg.close()

    # Widgets from the Phase 4 live run (2026-10-01): each one failed on a real form before the fix.
    def live_pkg(**vals):
        return dict(PKG, items=[{"key": k, "label": k, "value": v, "kind": "stable", "stale": False} for k, v in vals.items()])
    pg = newpage(); load(pg, "live_widgets.html", live_pkg(email="ada@example.com", phone="+1 555 010 0199", salary_expectation="120000",
        country="United States", city="San Francisco", state_region="California", security_clearance="None", start_date="2026-11-02")); run(pg)
    lw = [r for r in js(pg, "window.__reports") if r["kind"] == "fill_report"][0]
    got = {f["key"] for f in lw["filled"]}
    check("L1 a phone the page reformats counts as filled, not 'fill this yourself'", val(pg, "#phone") == "(555) 010-0199" and "phone" in got, str(lw))
    check("L2 a salary the page writes as 120,000 counts as filled", val(pg, "#salary") == "120,000" and "salary_expectation" in got, str(lw))
    check("L3 country is chosen although the widget shows it without '+1', and the phone's hidden list is not used",
          js(pg, "window.__picked.country") == "United States +1" and js(pg, "document.getElementById('country-value').textContent") == "United States", str(js(pg, "window.__picked")))
    check("L3b a phone country that shows only '+ 1' once chosen is confirmed too (same country asked twice as a choice)",
          js(pg, "window.__picked['phone-country']") == "United States +1" and js(pg, "document.getElementById('phone-country-value').textContent") == "+ 1", str(js(pg, "window.__picked")))
    check("L4 of six places called San Francisco, the one in the person's state is chosen",
          js(pg, "window.__picked['candidate-location']") == "San Francisco, California, United States", str(js(pg, "window.__picked")))
    check("L5 'None' answers a yes/no clearance question with No and a level question with N/A",
          js(pg, "document.querySelector('input[name=dod][value=No]').checked") is True and js(pg, "[...document.querySelectorAll('input[name=lvl]')].filter(r => r.checked).map(r => r.value).join()") == "N/A")
    check("L5b 'California' picks the option 'CA' in a list of short forms", val(pg, "#state") == "CA")
    check("L5c a date box showing MM/DD/YYYY gets 11/02/2026, not 2026-11-02", val(pg, "#avail") == "11/02/2026")
    check("L6 nothing was submitted", js(pg, "window.__submitted") is None)
    pg.close()

    # The automatic offer (options page, autostart.js): shows a button, fills and fetches nothing until pressed.
    pg = newpage(); load(pg, "greenhouse.html"); pg.add_script_tag(path=str(EXT / "autostart.js")); pg.wait_for_timeout(500)
    check("AO1 on an application form the panel offers to fill, and nothing is filled or fetched before the press",
          "Fill this application" in panel(pg) and val(pg, "#email") == "" and "flockara.pkg" not in js(pg, "window.__msgs"))
    js(pg, "document.querySelector('[data-flockara-panel]').shadowRoot.querySelectorAll('button').forEach(b => { if (b.textContent === 'Fill this application') b.click(); })")
    pg.wait_for_timeout(800)
    check("AO2 a click faked by a page script does not start it", val(pg, "#email") == "")
    press(pg, "Fill this application"); settle(pg)
    check("AO3 pressing it fills as the toolbar button does", val(pg, "#email") == "ada@example.com" and js(pg, "window.__submitted") is None)
    pg.close()
    pg = newpage(); load(pg, "job_description.html"); pg.add_script_tag(path=str(EXT / "autostart.js")); pg.wait_for_timeout(800)
    check("AO4 a job description page with only a search box gets no panel", js(pg, "document.querySelector('[data-flockara-panel]')") is None)
    pg.close()
    pg = newpage(); load(pg, "job_description.html?late=1"); pg.add_script_tag(path=str(EXT / "autostart.js")); pg.wait_for_timeout(2500)
    check("AO5 a form drawn after load gets the offer once it appears, still unfilled",
          "Fill this application" in panel(pg) and val(pg, "#em") == "")
    pg.close()

    pg = newpage(); load(pg, "related.html", live_pkg(email="ada@example.com", city="San Francisco", state_region="California",
        country="United States", github="https://github.com/ada", salary_expectation="150000")); run(pg)
    check("R2 a Location question gets city and state built from the saved answers", val(pg, "#loc") == "San Francisco, California")
    check("R3 questions worded unlike any rule but on a saved answer's topic are offered, not filled",
          val(pg, "#home") == "" and val(pg, "#gh") == "" and "looks like your location" in panel(pg) and "looks like your github" in panel(pg), panel(pg)[:600])
    check("R4 a question that mixes two topics is not offered", "home metro and visa" not in panel(pg) and val(pg, "#mix") == "")
    press(pg, "Fill this field"); pg.wait_for_timeout(300)
    check("R5 pressing the suggestion fills it and remembers the wording for this site",
          val(pg, "#home") == "San Francisco, California" and any(r["kind"] == "mapping_saved" and r["mapping"]["key"] == "location" for r in js(pg, "window.__reports")))
    check("R6 nothing was submitted", js(pg, "window.__submitted") is None)
    pg.close()

    pg = newpage(); load(pg, "lever_location.html", live_pkg(email="ada@example.com", city="San Francisco", state_region="California", country="United States")); run(pg)
    pg.wait_for_timeout(800)
    check("L7 Lever's location box: a result is pressed, so Lever records the place and keeps it after leaving the box",
          val(pg, "#location-input") == "San Francisco, California, United States" and "San Francisco" in val(pg, "#selected-location"),
          f"{val(pg, '#location-input')!r} {val(pg, '#selected-location')!r}")
    check("L8 its hidden 'No location found' text is not read as part of the question",
          any(l == "current location" for l in pg.evaluate("r => FlockaraMatcher.collect(document, FlockaraMatcher.compile(r)).map(q => q.label)", RULES)))
    check("L9 nothing was submitted", js(pg, "window.__submitted") is None)
    pg.close()
    pg = newpage(); load(pg, "greenhouse.html"); run(pg)
    check("G11 panel says Flockara never submits and what it never fills", "never submits" in panel(pg) and "Never filled by Flockara" in panel(pg))
    check("G12 page scripts cannot read the panel (closed shadow root)", "mode: 'closed'" in (EXT / "content.js").read_text())
    pg.close()

    pg = newpage(); load(pg, "ambiguous.html"); run(pg)
    check("A1 two fields fit email equally: neither is filled", val(pg, "#e1") == "" and val(pg, "#e2") == "")
    check("A2 the clear phone field is filled, the mystery field is not", val(pg, "#p1") == "555 0100" and val(pg, "#mystery") == "")
    js(pg, "[...document.querySelector('[data-flockara-panel]').shadowRoot.querySelectorAll('button')].find(b => b.textContent.startsWith('Use 1')).dispatchEvent(new MouseEvent('click', {bubbles: true}))")
    pg.wait_for_timeout(300)
    check("A3 a click faked by a page script is ignored", val(pg, "#e1") == "")
    press(pg, "Use 1")
    check("A4 a real press fills it and saves the correction by hash only", val(pg, "#e1") == "ada@example.com" and any(r["kind"] == "mapping_saved" and len(r["mapping"]["question_hash"]) == 16 and r["mapping"]["key"] == "email" for r in js(pg, "window.__reports")))
    pg.close()

    pg = newpage(); load(pg, "confirm.html"); run(pg)
    check("A5 'Confirm your email address' is never filled", val(pg, "#e1") == "ada@example.com" and val(pg, "#e2") == "")
    pg.close()

    pg = newpage(); load(pg, "shadow.html"); run(pg)
    check("S1 open shadow DOM form is filled", js(pg, "document.getElementById('host').shadowRoot.querySelector('#em').value") == "ada@example.com" and js(pg, "document.getElementById('host').shadowRoot.querySelector('#ph').value") == "555 0100")
    pg.close()

    pg = newpage(); load(pg, "react.html"); run(pg)
    st = json.loads(js(pg, "document.getElementById('state').textContent"))
    check("R1 framework-controlled inputs receive real input events", st.get("n") == "Ada Lovelace Test" and st.get("c") == "Austin", str(st))
    pg.close()

    pg = newpage(); load(pg, "multistep.html"); run(pg)
    check("M1 step one filled", val(pg, "#a") == "ada@example.com")
    js(pg, "document.getElementById('s1').hidden = true; document.getElementById('s2').hidden = false; document.body.appendChild(document.createElement('span'))")
    pg.wait_for_function("document.querySelector('[data-flockara-panel]').shadowRoot.textContent.indexOf('new question') !== -1", timeout=5000)
    check("M2 new questions on the next step are noticed and offered", "Fill the new questions" in panel(pg))
    press(pg, "Fill the new questions")
    check("M3 pressing it fills the new step", val(pg, "#b") == "https://linkedin.com/in/ada" and val(pg, "#c") == "Backend fit")
    pg.close()

    pg = newpage(); load(pg, "upload_blocked.html"); run(pg)
    check("U1 a blocked upload falls back to a download link, no false success", "did not accept an automatic upload" in panel(pg) and js(pg, "[...document.querySelector('[data-flockara-panel]').shadowRoot.querySelectorAll('a')].some(a => a.download === 'Ada_Test.pdf')"))
    check("U2 the report says blocked", any(r.get("resume") == "blocked" for r in js(pg, "window.__reports") if r["kind"] == "fill_report"))
    pg.close()

    pg = newpage(); load(pg, "embedded.html"); run(pg)
    check("E1 an embedded form's origin is noted for the next press", js(pg, "window.__iframes") == ["boards.greenhouse.io"] and "embedded frame" in panel(pg))
    pg.close()
    pg = newpage(); load(pg, "embedded_consent.html"); run(pg)
    check("E2 a top page with only cookie boxes and a framed form (iCIMS) points to the frame",
          js(pg, "window.__iframes") == ["careers-acme.icims.com"] and "embedded frame" in panel(pg) and not js(pg, "document.getElementById('ck1').checked"))
    pg.close()

    empty = dict(PKG, items=[], resume=None)
    pg = newpage(); load(pg, "greenhouse.html", empty); run(pg)
    check("N1 with nothing prepared, nothing is filled and no resume is invented", val(pg, "#email") == "" and js(pg, "document.querySelector('#resume').files.length") == 0)
    pg.close()

    # ---------------------------------------------------------------------------------------------- widgets
    pg = newpage(); load(pg, "widgets.html"); run(pg)
    ch = js(pg, "window.__changes")
    check("W1 react-select style dropdowns that open only on mouseup are chosen", ch.get("auth") == "Yes" and ch.get("spon") == "No", str(ch))
    check("W2 the chosen value shows in the widget", js(pg, "document.getElementById('auth-value').textContent") == "Yes")
    check("W3 country picks 'United States +1', not the Minor Outlying Islands", ch.get("country") == "United States +1", str(ch))
    check("W4 a search-as-you-type location is typed and its option chosen", ch.get("loc") == "Austin, TX, USA", str(ch))
    check("W5 a listbox button (Workday style) is chosen", ch.get("wd") == "Remote", str(ch))
    check("W6 a radio group labelled only Yes/No is answered from its question", js(pg, "document.querySelector('input[name=reloc][value=Yes]').checked") is True)
    check("W7 a statement checkbox is ticked for yes and left alone for no", js(pg, "document.getElementById('stmt-auth').checked") is True and js(pg, "document.getElementById('stmt-visa').checked") is False)
    check("W8 inverted wording ('without the need for sponsorship') is left for the person", val(pg, "#inv") == "")
    check("W9 an existing value is never overwritten", val(pg, "#ph") == "999 111")
    check("W10 an answer longer than the field allows is not cut, it is listed", val(pg, "#why") == "" and "longer than this field allows" in panel(pg))
    check("W11 sensitive dropdown, education month, consent, honeypot, password, date of birth untouched",
          "gender" not in ch and "edu" not in ch and not js(pg, "document.getElementById('terms').checked") and (val(pg, "#hp"), val(pg, "#pw"), val(pg, "#dob")) == ("", "", ""))
    check("W12 cookie banner fields untouched", val(pg, "#ck") == "" and not js(pg, "document.getElementById('ck2').checked"))
    check("W13 no submit, no link followed", js(pg, "window.__submitted") is None and js(pg, "window.__linked") is None and pg.url.endswith("widgets.html"))
    check("W14 names split from the legal name", (val(pg, "#fn"), val(pg, "#ln"), val(pg, "#em")) == ("Ada", "Lovelace Test", "ada@example.com"))
    rep = [r for r in js(pg, "window.__reports") if r["kind"] == "fill_report"][0]
    check("W15 the report counts what already had a value", rep["had_value"] >= 1)
    press(pg, "Send this page")
    outline = [r for r in js(pg, "window.__reports") if r["kind"] == "page_outline"]
    check("W16 the outline is sent only when pressed, and carries wording not values", outline and "ada@example.com" not in json.dumps(outline) and any("authorized to work" in q["label"] for q in outline[0]["outline"]))
    pg.close()

    # The capture (2026-10-01): structure for writing rules, never the person's own details, even where a
    # review step prints them next to the fields.
    pg = newpage(); load(pg, "review_step.html"); run(pg); press(pg, "Send this page")
    cap = [r for r in js(pg, "window.__reports") if r["kind"] == "page_outline"]
    blob = json.dumps(cap)
    check("O1 the capture carries none of the person's details", cap and not any(x in blob for x in ("Lovelace", "ada@example.com", "555 0100")))
    q1 = next((q for q in cap[0]["outline"] if "authorized to work" in q["label"]), {}) if cap else {}
    check("O2 it carries the choices, the element, how the label is attached and the automation id",
          q1.get("option_texts") == ["please select", "yes", "no"] and q1.get("tag") == "select" and q1.get("label_via") == "label_for"
          and q1.get("automation_id") == "formField-authorized")
    check("O3 page facts: path, scrubbed heading, aria-labelledby recognised",
          cap and cap[0]["page"]["path"].endswith("review_step.html") and "[removed]" in cap[0]["page"]["heading"]
          and any(q.get("label_via") == "aria_labelledby" for q in cap[0]["outline"]))
    check("O4 nothing was submitted", js(pg, "window.__submitted") is None)
    pg.close()

    # ---------------------------------------------------------------------------------------------- modes
    pg = newpage(); load(pg, "greenhouse.html", scenario="host"); run(pg)
    check("H1 an unlisted page asks before using it, and fills nothing yet", "not linked to your Acme application" in panel(pg) and val(pg, "#email") == "")
    press(pg, "Use this page"); settle(pg)
    check("H2 after the person confirms, the page is linked and filled", val(pg, "#email") == "ada@example.com" and "flockara.addHost" in js(pg, "window.__msgs"))
    pg.close()

    pg = newpage(); load(pg, "greenhouse.html", scenario="none"); run(pg)
    check("P1 with no application, the panel offers profile mode", "Fill from my Flockara profile" in panel(pg) and val(pg, "#email") == "")
    press(pg, "Fill from my Flockara profile"); settle(pg)
    check("P2 profile mode fills stable answers only, no role answers, no resume", val(pg, "#email") == "ada@example.com" and val(pg, "#q4") == "" and js(pg, "document.querySelector('#resume').files.length") == 0)
    check("P3 the panel says it came from the profile", "From your Flockara profile" in panel(pg))
    pg.close()

    pg = newpage(); load(pg, "greenhouse.html", scenario="reloaded"); run(pg)
    check("X1 after an extension update the page is told to reload, nothing is filled", "Reload this page" in panel(pg) and val(pg, "#email") == "")
    pg.close()

    # ---------------------------------------------------------------------------------------------- real captures
    pg = newpage(); pg.goto("about:blank"); pg.add_script_tag(path=str(EXT / "matcher.js"))
    def real(name):
        pg.goto("file://" + str(HERE / "fixtures" / "real" / name)); pg.add_script_tag(path=str(EXT / "matcher.js"))
        return pg.evaluate("""(rules) => { const M = FlockaraMatcher, R = M.compile(rules), qs = M.collect(document, R);
            const keys = Object.keys(R.keys); const res = M.match(qs, keys, R, {}); const f = M.fileTarget(qs, R);
            return { a: Object.fromEntries(res.assigned.map(x => [x.key, x.field.kind + ':' + x.confidence])), file: f ? f.label : null,
                     amb: res.ambiguous.map(x => x.keys.join('/')) }; }""", RULES)
    r = real("greenhouse-4.html")
    check("RG1 Greenhouse: names, email, phone, work authorization and sponsorship dropdowns, resume", all(k in r["a"] for k in ("first_name", "last_name", "email", "phone", "work_authorization", "sponsorship_required")) and r["a"]["work_authorization"] == "combobox:high" and r["file"] == "resume/cv", str(r))
    r = real("greenhouse-6.html")
    check("RG2 Greenhouse: an education 'Start date month' is not the earliest start date", "start_date" not in r["a"], str(r))
    r = real("lever-0.html")
    check("RL1 Lever: radio questions for authorization, sponsorship and relocation", r["a"].get("work_authorization", "").startswith("radio") and r["a"].get("sponsorship_required", "").startswith("radio") and r["a"].get("relocation", "").startswith("radio"), str(r))
    r = real("lever-1.html")
    check("RL2 Lever: 'eligible to work without the need for sponsorship' is left for the person", "sponsorship_required" not in r["a"] and "work_authorization" not in r["a"], str(r))
    r = real("ashby-0.html")
    check("RA1 Ashby: statement checkboxes and the system name field", r["a"].get("work_authorization", "").startswith("checkbox") and r["a"].get("legal_name") == "text:high" and r["file"] == "resume", str(r))
    r = real("workable-4.html")
    check("RW1 Workable: split name, phone, sponsorship dropdown, resume", all(k in r["a"] for k in ("first_name", "last_name", "email", "phone", "sponsorship_required")) and r["file"] == "resume", str(r))
    r = real("workable-0.html")
    check("RW2 Workable: a photo upload is never taken for the resume", r["file"] is None, str(r))

    # ------------------------------------------------------------------------------------- server fields
    # Added 2026-09-24 with server_fields: when Flockara has read the employer's own form from their public
    # board API, the package carries that form's exact field ids, so filling is exact instead of heuristic.
    # The ids used here are the real ones a Greenhouse board uses for custom questions (see
    # fixtures/real/greenhouse-4.html), on a fixture whose widgets still work without React.
    SF = [("question_8653726006", "How did you hear about us?", "A recruiter", "text"),
          ("question_8653725006", "Have you worked at Acme in the past?", "No", "yesno"),
          ("question_8653730006", "Describe a system you have owned end to end", "A payments ledger.", "text"),
          ("question_8653720006", "Are you at least 18 years of age?", "Yes", "yesno")]
    DECOY = ("question_8653727006", "A question this page does not ask", "MUST-NOT-APPEAR", "text")
    sf_all = SF + [DECOY]
    sf_items = [{"key": "employer_field_" + f"{i:016x}", "label": lab, "value": v, "kind": "field", "stale": False}
                for i, (fid, lab, v, ans) in enumerate(sf_all)]
    SF_PKG = dict(PKG, fill_kinds=["stable", "role", "field"], items=PKG["items"] + sf_items,
                  server_fields=[{"id": fid, "key": it["key"], "value": v, "label": lab, "answer": ans}
                                 for (fid, lab, v, ans), it in zip(sf_all, sf_items)])
    pg = newpage(); load(pg, "server_fields.html", pkg=SF_PKG); run(pg)
    check("SF1 an employer text field is filled by its own id",
          val(pg, "#question_8653726006") == "A recruiter", val(pg, "#question_8653726006"))
    check("SF2 a yes/no employer field picks the option the employer published",
          val(pg, "#question_8653725006") == "0", val(pg, "#question_8653725006"))
    check("SF3 a long answer lands in the employer's textarea",
          val(pg, "#question_8653730006") == "A payments ledger.", val(pg, "#question_8653730006"))
    check("SF4 a field id whose label does not match this page's wording is left alone",
          val(pg, "#question_8653727006") == "" and "MUST-NOT-APPEAR" not in js(pg, "document.documentElement.outerHTML"),
          val(pg, "#question_8653727006"))
    check("SF5 heuristic matching still runs for everything the server did not pin",
          val(pg, "#first_name") == "Ada" and val(pg, "#email") == "ada@example.com")
    sfrep = [r for r in js(pg, "window.__reports") if r["kind"] == "fill_report"][0]
    check("SF6 the report names employer fields by key only, never their values",
          "A recruiter" not in json.dumps(sfrep) and "payments ledger" not in json.dumps(sfrep)
          and {"key": sf_items[0]["key"], "confidence": "high"} in sfrep["filled"], json.dumps(sfrep)[:300])
    check("SF7 sensitive questions are untouched and nothing was submitted",
          val(pg, "#gender") == "" and val(pg, "#disability_status") == "" and js(pg, "window.__submitted") is None)
    check("SF7b the extension's own sensitive list wins: a pinned age question is still refused",
          val(pg, "#question_8653720006") == "", val(pg, "#question_8653720006"))
    pg.close()

    # Without server_fields the same page still works: the feature is additive, and an old package
    # (or a package for a host the server would not pin) never loses the heuristic pass.
    pg = newpage(); load(pg, "server_fields.html"); run(pg)
    check("SF8 no server fields: the employer's own questions are simply left to the person",
          val(pg, "#email") == "ada@example.com" and val(pg, "#question_8653726006") == ""
          and val(pg, "#question_8653725006") == "")
    pg.close()

    # And on a genuine captured board page the ids do resolve to the right element, even though its
    # react-select widgets cannot be operated in a dead capture, so the fill itself is handed back.
    RSF = [{"id": "question_8653726006", "key": "employer_field_" + "0" * 16, "value": "A recruiter",
            "label": "How did you hear about us?", "answer": "text"}]
    pg = newpage(); load(pg, "real/greenhouse-4.html",
                         pkg=dict(PKG, fill_kinds=["stable", "role", "field"], server_fields=RSF,
                                  items=PKG["items"] + [{"key": RSF[0]["key"], "label": RSF[0]["label"],
                                                         "value": RSF[0]["value"], "kind": "field", "stale": False}]))
    run(pg)
    realrep = [r for r in js(pg, "window.__reports") if r["kind"] == "fill_report"][0]
    check("SF9 on a real capture the employer's field id finds its element and is reported, not silently dropped",
          RSF[0]["key"] in (realrep["uncertain"] + [f["key"] for f in realrep["filled"]]), json.dumps(realrep)[:300])
    check("SF10 a real capture is never submitted and its voluntary questions stay empty",
          js(pg, "window.__submitted") is None and js(pg, "(document.querySelector('#gender') || {}).value") in ("", None))
    # pg stays open on purpose: the engine unit section below reuses it.

    # ---------------------------------------------------------------------------------------------- engine units
    pg.goto("about:blank"); pg.add_script_tag(path=str(EXT / "matcher.js"))
    u = lambda expr: pg.evaluate("(rules) => { const M = FlockaraMatcher, R = M.compile(rules); return (" + expr + "); }", RULES)
    check("K1 yes/no reading", u("[M.yesNo('Yes, I am', R), M.yesNo('No thanks', R), M.yesNo('Not required', R), M.yesNo('Maybe', R)]") == ["yes", "no", "no", None])
    check("K2 repeated label text collapses", u("M.clean('First Name First Name *')") == "first name")
    check("K3 a broken rules object falls back (compile returns null)", u("[M.compile(null), M.compile({schema: 2, keys: {}}), M.compile({schema: 1})]") == [None, None, None])
    check("K4 a bad pattern is dropped, not fatal", u("M.compile({schema: 1, keys: {email: {exact: ['(unclosed', '^email$'], kinds: ['text']}}}).keys.email.exact.length") == 1)
    check("K5 activate refuses submit buttons, links and plain buttons", pg.evaluate("""() => { const M = FlockaraMatcher; document.body.innerHTML = '<form><button id=s>Go</button><input id=i type=submit><a id=a href=#x>x</a><button id=b type=button>b</button><input id=r type=radio></form>';
        return ['s','i','a','b','r'].map(id => M.allowed(document.getElementById(id))); }""") == [False, False, False, False, True])
    d = lambda host, text: pg.evaluate("([h, t, rules]) => FlockaraMatcher.detectConfirmation(h, t, FlockaraMatcher.compile(rules))", [host, text, RULES])
    ok = d("boards.greenhouse.io", "Thank you for applying! Confirmation number: GH-998877")
    check("C1 a provider page's confirmation text is reliable and carries the id", ok and ok["reliable"] and ok["confirmation_id"] == "GH-998877", str(ok))
    check("C2 confirming text on an unknown site is only a maybe", (lambda r: r and not r["reliable"])(d("careers.acme.example", "Thank you for applying to Acme")))
    check("C3 ordinary pages are not confirmations", d("jobs.lever.co", "Apply for this job") is None)
    check("C4 Workday and SmartRecruiters confirmations are known", (d("acme.wd5.myworkdayjobs.com", "Application Submitted") or {}).get("provider") == "workday" and (d("jobs.smartrecruiters.com", "Thank you for your application") or {}).get("provider") == "smartrecruiters")
    pg.close(); b.close()

print(f"\n{sum(results)}/{len(results)} passed"); sys.exit(0 if all(results) else 1)
