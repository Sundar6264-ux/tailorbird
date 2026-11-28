"""Admin migration: give every existing Tailorbird and Job Portal account a Flockara
identity and link it (linked_by_method = 'admin').

Dry run by default. Nothing is emailed unless --send-invites is given.

    ./venv/bin/python scripts/migrate_legacy_to_identities.py                    # report only
    ./venv/bin/python scripts/migrate_legacy_to_identities.py --apply
    ./venv/bin/python scripts/migrate_legacy_to_identities.py --apply --merge soma=sundar
    ./venv/bin/python scripts/migrate_legacy_to_identities.py --send-invites     # mail set password links

Rules:
* Accounts that share an email address (case blind) become one identity with both
  products. --merge TB_SLUG=JP_SLUG joins two accounts with different emails; the
  Tailorbird account's email becomes primary, the other is attached unconfirmed.
* Accounts with no email, or an .invalid address, or listed with --skip, are reported
  and left alone (an identity needs a mailbox to sign in through).
* The identity gets a random password nobody knows. The person chooses one through the
  invitation link, which also confirms their email. Legacy logins are not touched.
* Idempotent: an account that is already linked is skipped.
"""

import argparse
import secrets
import sqlite3
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import db  # noqa: E402
from app.identity import events, service, store  # noqa: E402
from app.identity import security as sec  # noqa: E402

JP_DB = "/home/sundar/job-portal/data/job_portal.db"


def load(jp_path: str):
    tb = db.get_connection()
    tb_rows = [dict(r) for r in tb.execute(
        "SELECT slug, label, email FROM accounts WHERE flockara_managed = 0")]
    tb.close()
    jc = sqlite3.connect(f"file:{jp_path}?mode=ro", uri=True)
    jc.row_factory = sqlite3.Row
    jp_rows = [dict(r) for r in jc.execute("SELECT slug, label, email FROM users WHERE flockara_managed = 0")]
    jc.close()
    return tb_rows, jp_rows


def plan(tb_rows, jp_rows, merges, skips):
    groups = defaultdict(lambda: {"tailorbird": None, "jobportal": None, "emails": [], "label": ""})
    skipped = []
    by_slug = {("tailorbird", r["slug"]): r for r in tb_rows} | {("jobportal", r["slug"]): r for r in jp_rows}
    merged_jp = {jp: tb for tb, jp in merges}
    for product, rows in (("tailorbird", tb_rows), ("jobportal", jp_rows)):
        for r in rows:
            email = (r["email"] or "").strip().lower()
            if r["slug"] in skips or not email or email.endswith(".invalid") or "@" not in email:
                skipped.append((product, r["slug"], "no usable email or skipped"))
                continue
            key = email
            if product == "jobportal" and r["slug"] in merged_jp:
                tb = by_slug.get(("tailorbird", merged_jp[r["slug"]]))
                key = (tb["email"] or "").strip().lower() if tb else email
            g = groups[key]
            g[product] = r["slug"]
            g["label"] = g["label"] or r["label"]
            if email not in g["emails"]:
                g["emails"].append(email)
    return groups, skipped


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--merge", action="append", default=[], help="TB_SLUG=JP_SLUG")
    ap.add_argument("--skip", action="append", default=[], help="account slug to leave alone")
    ap.add_argument("--send-invites", action="store_true")
    ap.add_argument("--only", action="append", default=[], help="with --send-invites: only this email")
    ap.add_argument("--jp-db", default=JP_DB)
    a = ap.parse_args()
    db.init_db()

    if a.send_invites:
        conn = db.get_connection()
        ids = [r["identity_id"] for r in conn.execute(
            "SELECT DISTINCT identity_id FROM legacy_account_link WHERE linked_by_method = 'admin'")]
        conn.close()
        n = 0
        for iid in ids:
            ident = store.get_identity(iid)
            if ident and not ident["email_verified_at"] and (not a.only or ident["primary_email"] in a.only):
                service.send_invitation(ident); n += 1
                print("invited", ident["primary_email"])
        # Wait for every background send to finish. A fixed 6 s sleep used to end the
        # process mid send: 3 of 7 real invitations (2026-09-21) were delivered but left
        # marked 'sending', which the outbox retry would have sent a second time.
        import threading
        for t in threading.enumerate():
            if t is not threading.current_thread():
                t.join(timeout=120)
        print(f"{n} invitation(s) queued")
        return

    merges = [tuple(m.split("=", 1)) for m in a.merge]
    tb_rows, jp_rows = load(a.jp_db)
    groups, skipped = plan(tb_rows, jp_rows, merges, set(a.skip))
    for key, g in sorted(groups.items()):
        print(f"{key:<36} tailorbird={g['tailorbird'] or '-':<22} jobportal={g['jobportal'] or '-'}")
    for s in skipped:
        print("SKIP", *s)
    if not a.apply:
        print("\ndry run: nothing written. Add --apply.")
        return
    made = linked = 0
    for email, g in groups.items():
        ident = store.find_by_email(email)
        if ident is None:
            iid = store.create_identity(email, secrets.token_urlsafe(24), g["label"] or email.split("@")[0], "migration")
            events.record(events.IDENTITY_CREATED, identity_id=iid, method="migration")
            ident = store.get_identity(iid)
            made += 1
        for extra in g["emails"]:
            if extra != email:
                store.add_email(ident["id"], extra, "migration")
        for product in store.PRODUCTS:
            slug = g[product]
            if not slug:
                continue
            owner = store.link_owner(product, slug)
            if owner is not None or store.get_link(ident["id"], product):
                continue
            store.create_link(ident["id"], product, slug, "admin")
            store.set_access(ident["id"], product, "active", actor="migration")
            events.record(events.LEGACY_LINKED, identity_id=ident["id"], product=product, method="admin")
            events.record(events.ACCESS_GRANTED, identity_id=ident["id"], product=product, actor="migration")
            linked += 1
    print(f"\napplied: {made} identities created, {linked} accounts linked. No email sent.")


if __name__ == "__main__":
    main()
