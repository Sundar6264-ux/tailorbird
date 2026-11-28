"""Build the Chrome Web Store upload: dist/flockara-apply-assistant-<version>.zip.

    python3 extension/build.py

Takes the files the extension runs (manifest, scripts, rules, icons), removes the development "key" from the
manifest (the store assigns the permanent id), and checks the result before writing it."""
import json, pathlib, re, struct, sys, zipfile

HERE = pathlib.Path(__file__).resolve().parent
FILES = ["manifest.json", "background.js", "content.js", "matcher.js", "rules.json", "autostart.js", "options.html", "options.js",
         "icons/icon16.png", "icons/icon32.png", "icons/icon48.png", "icons/icon128.png"]


def png_size(path):
    data = path.read_bytes()[:24]
    return struct.unpack(">II", data[16:24])


def main():
    m = json.loads((HERE / "manifest.json").read_text())
    m.pop("key", None)
    problems = []
    if m.get("host_permissions") != ["https://flockara.com/*"]:
        problems.append("host_permissions must be exactly https://flockara.com/* for the store build")
    if any(u.startswith("http://") for u in m.get("optional_host_permissions", []) + m["externally_connectable"]["matches"]):
        problems.append("no http:// origins in a store build")
    for size, rel in m["icons"].items():
        if png_size(HERE / rel) != (int(size), int(size)):
            problems.append(f"{rel} is {png_size(HERE / rel)}, must be {size}x{size}")
    referenced = set(m["icons"].values()) | {m["background"]["service_worker"]} | set(m["action"]["default_icon"].values()) | {m["options_ui"]["page"]}
    missing = [f for f in referenced if f not in FILES]
    if missing:
        problems.append(f"manifest references files not in the build: {missing}")
    for f in FILES:
        if f.endswith((".js", ".json", ".html")) and re.search("[\u2013\u2014]", (HERE / f).read_text(encoding="utf-8")):
            problems.append(f"{f} contains an en or em dash")
    rules = json.loads((HERE / "rules.json").read_text())
    if rules.get("schema") != 1:
        problems.append("rules.json schema must be 1")
    if problems:
        print("\n".join("PROBLEM: " + p for p in problems)); sys.exit(1)
    out = HERE / "dist" / f"flockara-apply-assistant-{m['version']}.zip"
    out.parent.mkdir(exist_ok=True)
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("manifest.json", json.dumps(m, indent=2) + "\n")
        for f in FILES[1:]:
            z.write(HERE / f, f)
    print(f"wrote {out} ({out.stat().st_size // 1024} KB), version {m['version']}, rules {rules['version']}")


if __name__ == "__main__":
    main()
