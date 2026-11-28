import sys, re
from playwright.sync_api import sync_playwright
TB = "http://localhost:18731"; JP = "http://127.0.0.1:18811"
CHROME = "/home/sundar/.cache/ms-playwright/chromium-1243/chrome-linux64/chrome"
PAGES = [(TB + "/signin", "signin"), (TB + "/signup", "signup"), (TB + "/connect?source=tailorbird", "connect"),
         (TB + "/forgot", "forgot"), (TB + "/tailorbird/login", "tb-login"), (JP + "/", "jp-landing"),
         (JP + "/flockara/link/authorize?response_type=code&client_id=flockara&redirect_uri=http%3A%2F%2Flocalhost%3A18731%2Flink%2Fjobportal%2Fcallback&state=abc123&code_challenge=" + "A"*43 + "&code_challenge_method=S256", "jp-link")]
bad = 0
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
    for w in (320, 390, 768, 1024, 1440):
        ctx = br.new_context(viewport={"width": w, "height": 900}); page = ctx.new_page()
        for url, name in PAGES:
            page.goto(url); page.wait_for_load_state("networkidle")
            over = page.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth")
            small = page.evaluate("""[...document.querySelectorAll('a,button,input,select,summary')].filter(e => {const r=e.getBoundingClientRect(); const s=getComputedStyle(e); return r.width>0 && s.visibility!=='hidden' && e.type!=='hidden' && e.type!=='checkbox' && (r.height<43.5)}).map(e=>e.tagName+':'+(e.textContent||e.name||'').trim().slice(0,20)).slice(0,6)""")
            h1 = page.locator("h1").count()
            ok = over <= 0 and h1 == 1
            if not ok: bad += 1
            print(f"{w:>4} {name:<11} overflow={over:<3} h1={h1} short_targets={small}")
            if w in (320, 1440): page.screenshot(path=f"shots/{name}-{w}.png", full_page=True)
        ctx.close()
    br.close()
print("problems:", bad)
