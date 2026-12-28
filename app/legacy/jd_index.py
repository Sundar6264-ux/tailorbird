"""A record of which job descriptions have already been turned into a resume.

batch_runner deduplicates within a single run by comparing the text of the
queued files. That catches the common mistake — the same posting saved twice
under two names — but it cannot see last week. This module is the other half:
a small on-disk index of every JD that has actually produced a PDF, so a
posting queued again next month is recognised and skipped before it costs
another fast-model score and another main-model tailoring call.

Two design choices matter more than the code:

  1. The index is keyed by OWNER as well as fingerprint. The tool is shared, and
     the same job description tailored for two different people is two different
     pieces of work, not a duplicate. Owner is the name on the master resume —
     see owner_of, and recover_batch.batch_owner for why the session label is
     not a usable identity.

  2. Only DELIVERED jobs are indexed. A job that was queued and failed leaves no
     entry, so it re-runs normally on the next attempt. This is the whole reason
     the index is written at PDF time rather than at submission time: the two
     resumes that truncated on 2026-08-17 must be retryable, while the ones that
     rendered must not be paid for twice.

Nothing here is authoritative about money already spent — it is a convenience
guard, and skip_delivered=False turns it off for a run that genuinely should
redo work (a master resume that has since been rewritten, for instance).
"""

from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime
from pathlib import Path

from config import OUTPUT_DIR

INDEX_PATH = OUTPUT_DIR / "jd_index.json"
VERSION = 1


def fingerprint(text: str) -> str:
    """Content hash of a job description, with formatting differences ignored.

    Case and whitespace are normalised away so the same posting re-pasted with
    different line wrapping still matches. Deliberately NOT fuzzy: two genuinely
    different roles at the same company share most of their boilerplate, and a
    similarity threshold that caught those would eventually skip a job the user
    wanted. Identical text is the only claim this makes.
    """
    return hashlib.sha256(" ".join(text.lower().split()).encode()).hexdigest()


def owner_of(resume_json: dict) -> str:
    """Whose resume this is — the name on it, not the session label."""
    return (resume_json.get("contact", {}) or {}).get("name", "") or "unknown"


def load() -> dict:
    """The index, or an empty one. A corrupt file is treated as empty rather
    than raised: this is a cost guard, and refusing to run a batch because a
    cache file got truncated would be a worse failure than paying twice."""
    try:
        data = json.loads(INDEX_PATH.read_text())
    except (OSError, json.JSONDecodeError):
        return {"version": VERSION, "owners": {}}
    if not isinstance(data, dict) or "owners" not in data:
        return {"version": VERSION, "owners": {}}
    return data


def _save(data: dict) -> None:
    """Write atomically, so an interrupted run cannot leave a half-written index
    that the next run would silently read as empty."""
    tmp = INDEX_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True))
    os.replace(tmp, INDEX_PATH)


def lookup(owner: str, fp: str) -> dict | None:
    return load().get("owners", {}).get(owner, {}).get(fp)


def record(owner: str, jd_text: str, job_id: str, pdf_path: Path) -> None:
    """Note that this JD produced a PDF for this owner.

    Re-read, merge, write: two Streamlit sessions can finish a job at the same
    moment, and a read-modify-write held across a whole batch would lose one of
    them. This is not a lock — a genuine simultaneous write can still drop an
    entry — but the cost of that is one duplicate resume later, not corruption.
    """
    data = load()
    data.setdefault("owners", {}).setdefault(owner, {})[fingerprint(jd_text)] = {
        "job_id": job_id,
        "pdf": str(pdf_path),
        "delivered": datetime.now().isoformat(timespec="seconds"),
    }
    _save(data)


def describe(entry: dict) -> str:
    """One-line 'you already have this' for a failure message."""
    when = (entry.get("delivered") or "")[:10]
    name = Path(entry.get("pdf") or "").name or "a previous run"
    return f"{name}{f' on {when}' if when else ''}"


# --- backfill -------------------------------------------------------------
#
# The guard is worthless on the day it ships unless it already knows what has
# been delivered. Reconstructing that from the audit trail is possible because
# every run leaves three things behind: the master resume it used (owner), the
# PDFs it wrote, and the queue files it consumed. The PDF filename carries the
# job id, so a JD file can be tied back to the PDF it produced.

import re  # noqa: E402 - used only by the backfill below

from config import BASE_DIR, SESSIONS_DIR  # noqa: E402


def _slug(value: str) -> str:
    """Same transform pdf_renderer.default_output_path applies to build a
    filename, duplicated here rather than imported so backfilling cannot drag
    WeasyPrint into a plain bookkeeping script."""
    return re.sub(r"[^A-Za-z0-9]+", "", value) or "Unknown"


def _jd_dirs(session: Path) -> list[Path]:
    """Where this session's consumed queue files might be, most specific first.

    Session-local first: a shared folder like incoming/done can hold another
    person's posting for the same company, and preferring the local copy keeps
    that from being attributed to the wrong owner.
    """
    dirs = [session / "batch" / "queue" / "done"]
    try:
        records = json.loads((session / "batch" / "batches.json").read_text())
        for run in records if isinstance(records, list) else []:
            if run.get("queue_dir"):
                dirs.append(Path(run["queue_dir"]) / "done")
    except (OSError, json.JSONDecodeError, AttributeError):
        pass
    dirs += [BASE_DIR / "queue" / "done", BASE_DIR / "incoming" / "done"]
    return [d for d in dirs if d.is_dir()]


def backfill(dry_run: bool = False) -> dict:
    """Index every JD that a past run turned into a PDF. Safe to re-run."""
    data = load()
    added = skipped = unmatched = 0
    for session in sorted(SESSIONS_DIR.iterdir()):
        pdfs = sorted((session / "batch" / "output").glob("*.pdf"))
        if not pdfs:
            continue
        try:
            owner = owner_of(json.loads((session / "resume.json").read_text()))
        except (OSError, json.JSONDecodeError):
            continue
        jd_dirs = _jd_dirs(session)
        for pdf in pdfs:
            parts = pdf.stem.split("_")
            if len(parts) < 3:
                unmatched += 1
                continue
            wanted = parts[1]
            match = next(
                (f for d in jd_dirs for f in sorted(d.glob("*.txt"))
                 if _slug(f.stem) == wanted),
                None,
            )
            if match is None:
                unmatched += 1
                continue
            fp = fingerprint(match.read_text())
            bucket = data.setdefault("owners", {}).setdefault(owner, {})
            if fp in bucket:
                skipped += 1
                continue
            bucket[fp] = {
                "job_id": match.stem,
                "pdf": str(pdf),
                "delivered": datetime.fromtimestamp(
                    pdf.stat().st_mtime
                ).isoformat(timespec="seconds"),
            }
            added += 1
    if not dry_run:
        _save(data)
    return {"added": added, "already_indexed": skipped, "no_jd_found": unmatched,
            "owners": {o: len(v) for o, v in data.get("owners", {}).items()}}


if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser(description="Rebuild the delivered-JD index.")
    ap.add_argument("--dry-run", action="store_true", help="report, write nothing")
    args = ap.parse_args()
    print(json.dumps(backfill(args.dry_run), indent=2))
    print(f"\nindex: {INDEX_PATH}" + ("  (dry run — not written)" if args.dry_run else ""))
