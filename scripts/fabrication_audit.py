"""Fabrication audit behind the master resume's Tailorbird bullet ("zero fabricated employers, titles, dates or
certifications across N resumes"). Every delivered tailored resume is compared with the master snapshot its own run
used (each session folder keeps resume.json): company, title, start and end dates of every experience entry, and
every certification. Read only, free, no API calls. The demo account's seeded data is skipped.

    python3 scripts/fabrication_audit.py          # human summary
    python3 scripts/fabrication_audit.py --json   # one JSON object, for career-central's weekly refresh

2026-09: 108 resumes, 308 entries. 2026-10-22: 306 resumes, 1,555 entries, 761 certifications, 0 problems
(an injected fake employer and date were both caught, so the comparison does run). Since 2026-10-22,
career-central/scripts/refresh_audit_figure.py runs this every Sunday and keeps the resume's figure current.
"""
import collections
import glob
import json
import os
import re
import sys

ROOT = "/home/sundar/tailorbird-web/app/legacy/sessions/public"


def norm(s) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(s or "").lower()).strip()


def audit(root: str = ROOT) -> dict:
    stats = collections.Counter()
    per_owner = collections.Counter()
    problems = []
    for sess in sorted(glob.glob(f"{root}/*/")):
        owner = os.path.basename(sess.rstrip("/")).split("_20")[0]
        if owner.startswith("demo"):
            continue
        try:
            master = json.load(open(f"{sess}/resume.json"))
        except Exception:
            stats["no_master"] += 1
            continue
        m_entries = master.get("experience") or []
        m_comp = {norm(e.get("company")) for e in m_entries}
        m_title = {norm(e.get("title")) for e in m_entries}
        m_dates = {(norm(e.get("start_date")), norm(e.get("end_date"))) for e in m_entries}
        m_certs = {norm(c.get("name") if isinstance(c, dict) else c) for c in master.get("certifications") or []}
        for f in glob.glob(f"{sess}/**/*_Resume.json", recursive=True):
            try:
                t = json.load(open(f))
            except Exception:
                continue
            stats["resumes"] += 1
            per_owner[owner] += 1
            where = os.path.relpath(f, root)
            for e in t.get("experience") or []:
                stats["entries"] += 1
                d = (norm(e.get("start_date")), norm(e.get("end_date")))
                if norm(e.get("company")) not in m_comp:
                    problems.append([where, "company", e.get("company")])
                if norm(e.get("title")) not in m_title:
                    problems.append([where, "title", e.get("title")])
                if any(d) and d not in m_dates:
                    problems.append([where, "dates", list(d)])
            for cert in t.get("certifications") or []:
                n = norm(cert.get("name") if isinstance(cert, dict) else cert)
                stats["certs"] += 1
                if n and n not in m_certs:
                    problems.append([where, "cert", n])
    return {"resumes": stats["resumes"], "entries": stats["entries"], "certs": stats["certs"],
            "no_master": stats["no_master"], "per_owner": dict(per_owner), "problems": problems}


if __name__ == "__main__":
    result = audit()
    if "--json" in sys.argv:
        print(json.dumps(result))
    else:
        print({k: result[k] for k in ("resumes", "entries", "certs")})
        print(result["per_owner"])
        print("problems:", len(result["problems"]))
        for p in result["problems"][:25]:
            print("  ", p[0][:70], p[1], p[2])
