"""Print the form captures people sent with "Send this page's questions to Flockara" (read only).

    ./venv/bin/python scripts/export_captures.py [--host workday] [--since 2026-10-01] [--json]

A capture holds the employer's question wording, the choices, the element and how its label is attached,
Workday-style attributes and the page's path and heading: what a matching rule needs, never an answer
(app/assist.py sanitises it; the extension scrubs the person's details before sending). Used to write
rules from real, account-gated forms such as Workday steps 2 to 7 (research/ats in career-central).
"""
import argparse, json, sqlite3, pathlib

DB = pathlib.Path(__file__).resolve().parent.parent / "tailorbird.db"
p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
p.add_argument("--host", default="", help="only hosts containing this text")
p.add_argument("--since", default="", help="only captures on or after this date (YYYY-MM-DD)")
p.add_argument("--json", action="store_true", help="one JSON object per capture instead of a summary")
a = p.parse_args()
c = sqlite3.connect(f"file:{DB}?mode=ro", uri=True); c.row_factory = sqlite3.Row
rows = c.execute("SELECT occurred_at, host, detail_json FROM assist_event WHERE kind = 'page_outline' AND host LIKE ? AND occurred_at >= ? "
                 "ORDER BY occurred_at", (f"%{a.host}%", a.since)).fetchall()
for r in rows:
    d = json.loads(r["detail_json"])
    if a.json:
        print(json.dumps({"at": r["occurred_at"], "host": r["host"], **d})); continue
    page = d.get("page") or {}
    print(f"\n== {r['occurred_at']} {r['host']}{page.get('path', '')}  [{page.get('heading', '')}] frames={page.get('frames', 0)} shadow={page.get('shadow_roots', 0)}")
    for q in d.get("questions", []):
        if q.get("kind") == "skipped":
            print(f"   (skipped: {q.get('reason')})"); continue
        extra = " ".join(f"{k}={q[k]}" for k in ("tag", "role", "label_via", "automation_id", "name") if q.get(k))
        print(f"   {q.get('kind', ''):9} {q.get('label', '')[:90]!r} {extra}")
        if q.get("option_texts"):
            print(f"             choices: {q['option_texts'][:8]}")
print(f"\n{len(rows)} capture(s)")
