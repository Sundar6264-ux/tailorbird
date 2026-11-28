"""Mirrors jd_index.py's on-disk JSON index (the operational source of truth
batch_runner.py reads/writes directly, verbatim) into the `jd_index` SQL
table, so the table stays browsable without touching that vendored module's
own file-based logic. Called after every run finishes.
"""

import jd_index

from app.db import get_connection
from app.legacy_patches import jd_index_lock


def sync_jd_index_to_db() -> None:
    # Held across load + reconcile, not just the load: the prune below deletes
    # rows that are absent from `data`, so a concurrent run recording a new
    # entry between the two would have it deleted again immediately. Same lock
    # jd_index.record takes (app/legacy_patches.py).
    with jd_index_lock():
        _sync_locked()


def _sync_locked() -> None:
    data = jd_index.load()
    conn = get_connection()
    try:
        # Delete rows the JSON no longer has. This upserted but never removed,
        # so the SQL table only ever grew and could disagree with the file it
        # claims to mirror.
        live = {
            (owner, fingerprint)
            for owner, entries in data.get("owners", {}).items()
            for fingerprint in entries
        }
        existing = {(r["owner"], r["fingerprint"])
                    for r in conn.execute("SELECT owner, fingerprint FROM jd_index")}
        # Never prune from an empty load. jd_index.load() deliberately returns
        # an empty index for BOTH a missing file and a corrupt one ("a corrupt
        # file is treated as empty rather than raised" - it is a cost guard,
        # not authoritative). Pruning on that would delete every row here,
        # destroying the only surviving copy at exactly the moment it would be
        # needed to rebuild the JSON. An empty file with a non-empty table is
        # a loss signal, not an instruction to catch up.
        if live:
            stale = existing - live
            if stale:
                conn.executemany("DELETE FROM jd_index WHERE owner = ? AND fingerprint = ?", sorted(stale))
        elif existing:
            print(f"[jd_sync] jd_index.json is empty or unreadable but the SQL mirror holds "
                  f"{len(existing)} row(s); leaving them alone. Rebuild with "
                  f"'python -m jd_index' if the file was really lost.", flush=True)
        for owner, entries in data.get("owners", {}).items():
            for fingerprint, entry in entries.items():
                conn.execute(
                    """INSERT INTO jd_index (owner, fingerprint, job_id, pdf_path, delivered_at)
                       VALUES (?, ?, ?, ?, ?)
                       ON CONFLICT(owner, fingerprint) DO UPDATE SET
                           job_id=excluded.job_id, pdf_path=excluded.pdf_path,
                           delivered_at=excluded.delivered_at""",
                    (owner, fingerprint, entry["job_id"], entry["pdf"], entry["delivered"]),
                )
        conn.commit()
    finally:
        conn.close()
