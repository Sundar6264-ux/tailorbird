"""Saved master resumes, backed by the `resumes` table instead of
resume-pipeline's resumes/*.json files. Validation (check_master_resume) and
slugify are pure functions with no file I/O, so those are reused directly
from app/legacy/resume_store.py rather than re-implemented here.
"""

from __future__ import annotations

import json
from datetime import datetime

from app.db import get_connection

# The operator's own single unnamed resume (config.RESUME_JSON_PATH in the old
# app) - public_intake.py offers it as "My default resume", only on the
# shared-password path, and it's excluded from the plain saved-resumes list.
DEFAULT_SLUG = "default"
DEFAULT_LABEL = "My default resume"


def list_saved_resumes() -> list[str]:
    conn = get_connection()
    try:
        return [
            r["slug"] for r in
            conn.execute("SELECT slug FROM resumes WHERE slug != ? ORDER BY slug", (DEFAULT_SLUG,))
        ]
    finally:
        conn.close()


def existing_slugs(slugs: list[str]) -> list[str]:
    """Which of these slugs actually have a saved resume - includes "default",
    unlike list_saved_resumes(). Used for an account's granted-resumes list,
    where "default" is a perfectly normal grant, just not a generically
    listed one."""
    if not slugs:
        return []
    conn = get_connection()
    try:
        placeholders = ",".join("?" * len(slugs))
        rows = conn.execute(f"SELECT slug FROM resumes WHERE slug IN ({placeholders})", slugs)
        found = {r["slug"] for r in rows}
        return [s for s in slugs if s in found]
    finally:
        conn.close()


def list_all() -> list[str]:
    """Every resume slug, "default" included - for admin UI (Manage Accounts'
    resume-grant checkboxes), where hiding the operator's own resume from a
    generic list would be the wrong call, unlike list_saved_resumes()."""
    conn = get_connection()
    try:
        return [r["slug"] for r in conn.execute("SELECT slug FROM resumes ORDER BY slug")]
    finally:
        conn.close()


def has_default_resume() -> bool:
    conn = get_connection()
    try:
        return conn.execute(
            "SELECT 1 FROM resumes WHERE slug = ?", (DEFAULT_SLUG,)
        ).fetchone() is not None
    finally:
        conn.close()


def load_resume(slug: str) -> dict:
    conn = get_connection()
    try:
        row = conn.execute("SELECT data_json FROM resumes WHERE slug = ?", (slug,)).fetchone()
        if not row:
            raise KeyError(f"No saved resume '{slug}'")
        return json.loads(row["data_json"])
    finally:
        conn.close()


# --- self-serve dashboard (app/account_routes.py) -------------------------

def list_for_account(account_slug: str) -> list[dict]:
    """This account's resumes - [{'slug', 'label', 'updated_at', 'is_owner',
    'can_edit'}], label being the resume's own contact.name (falling back to
    the slug if that's missing or the JSON is somehow unparseable).

    is_owner/can_edit are for the Resumes tab template to decide whether to
    show Edit/Save controls at all - the actual enforcement (what happens if
    someone posts to account_resume_save regardless) lives in can_edit()
    below and save_resume()/delete_resume(), not here. This function stays a
    read-only listing; an admin session's blanket edit rights are layered on
    in the template (`r.can_edit or is_admin`), since is_admin isn't a
    property of any one resume."""
    conn = get_connection()
    try:
        rows = conn.execute(
            "SELECT r.slug, r.data_json, r.updated_at, r.owner_account_slug, ar.permission "
            "FROM resumes r JOIN account_resumes ar ON ar.resume_slug = r.slug "
            "WHERE ar.account_slug = ? ORDER BY r.updated_at DESC",
            (account_slug,),
        ).fetchall()
        out = []
        for r in rows:
            try:
                parsed = json.loads(r["data_json"])
                name = (parsed.get("contact") or {}).get("name")
                pretty = json.dumps(parsed, indent=2)
            except (json.JSONDecodeError, AttributeError):
                name, pretty = None, r["data_json"]
            is_owner = r["owner_account_slug"] == account_slug
            out.append({
                "slug": r["slug"], "label": name or r["slug"],
                "updated_at": r["updated_at"], "json_pretty": pretty,
                "is_owner": is_owner,
                "can_edit": is_owner or r["permission"] == "edit",
            })
        return out
    finally:
        conn.close()


def unique_slug(base_label: str) -> str:
    """A resume slug derived from base_label, auto-suffixed against the
    global resumes table so a self-serve save never has to ask the user to
    pick a different name because one's already taken (the class of error
    account_requests.approve()'s manual-slug flow can hit)."""
    import resume_store  # slugify() only - pure function, no file I/O

    base = resume_store.slugify(base_label)
    conn = get_connection()
    try:
        existing = {r["slug"] for r in conn.execute("SELECT slug FROM resumes")}
    finally:
        conn.close()
    if base not in existing:
        return base
    n = 2
    while f"{base}-{n}" in existing:
        n += 1
    return f"{base}-{n}"


def find_by_contact_email(account_slug: str, email: str) -> dict | None:
    """The account's own existing resume whose contact.email matches, case-
    insensitively - used to warn about likely duplicates on upload rather
    than silently piling up near-identical copies. None if no match or no
    email to match on."""
    email = (email or "").strip().lower()
    if not email:
        return None
    for r in list_for_account(account_slug):
        try:
            data = load_resume(r["slug"])
        except KeyError:
            continue
        # Real bug fixed 2026-08-30 (found by ultrareview): .get("email", "")
        # only falls back to "" when the key is MISSING - a resume whose
        # JSON has the key present but null ({"contact": {"email": null}})
        # still returns None here, and .strip() on None raises
        # AttributeError -> a 500 on the next auto-fill upload for that
        # account. `or ""` after the .get() catches both shapes.
        stored_email = (data.get("contact") or {}).get("email") or ""
        if stored_email.strip().lower() == email:
            return r
    return None


# --- ownership / permission (reliability plan Priority 0) -----------------
#
# resumes.owner_account_slug + account_resumes.permission replace the old
# model, where ANY account holding a grant on a shared resume - even one
# only meant to let them select it for their own tailoring runs - could
# overwrite its JSON, delete it, or manage its API key. Selecting a resume
# for a run (view_helpers.resume_options, list_for_account above) stays
# grant-only on purpose: sharing a resume so someone can use it is the whole
# point. Only mutating it (save/delete/API-key) requires can_edit().


def can_edit(slug: str, account_slug: str, *, is_admin: bool = False) -> bool:
    """True if account_slug may edit, delete, or manage the API key of this
    resume: it's the recorded owner, an admin, or has been explicitly
    granted 'edit' (the optional non-owner "editor" role). A resume with no
    recorded owner (legacy data, or one an admin hasn't assigned) is
    editable only by an admin until it is. Enforced here so any future
    caller - not only the routes that happen to check first - gets the same
    answer; save_resume/delete_resume call this internally too."""
    conn = get_connection()
    try:
        row = conn.execute(
            "SELECT owner_account_slug FROM resumes WHERE slug = ?", (slug,)
        ).fetchone()
        if row is None:
            return False
        owner = row["owner_account_slug"]
        if is_admin or (owner is not None and owner == account_slug):
            return True
        perm = conn.execute(
            "SELECT permission FROM account_resumes WHERE account_slug = ? AND resume_slug = ?",
            (account_slug, slug),
        ).fetchone()
        return bool(perm) and perm["permission"] == "edit"
    finally:
        conn.close()


def get_owner(slug: str) -> str | None:
    conn = get_connection()
    try:
        row = conn.execute(
            "SELECT owner_account_slug FROM resumes WHERE slug = ?", (slug,)
        ).fetchone()
        return row["owner_account_slug"] if row else None
    finally:
        conn.close()


def owners_map() -> dict[str, str | None]:
    """slug -> owner_account_slug (or None) for every resume - the admin
    account-detail page's "who owns what" column, and admin_account_update's
    before/after diff for deciding which audit rows to write."""
    conn = get_connection()
    try:
        return {
            r["slug"]: r["owner_account_slug"]
            for r in conn.execute("SELECT slug, owner_account_slug FROM resumes")
        }
    finally:
        conn.close()


def set_owner(slug: str, account_slug: str) -> bool:
    """Admin-only ownership assignment - the plan's "admin: may manage
    access under an explicit audited action." Also grants account_slug
    'edit' on their own row (owning something you hold no grant on at all
    is nonsensical), inserting the grant first if it doesn't exist yet, and
    downgrades the PREVIOUS owner's grant (if any) back to plain 'use' -
    ownership moving away must not silently leave them with full edit
    rights as an unlabeled "editor" nobody deliberately chose to grant.
    Returns True if ownership actually changed, so the caller
    (admin_account_update) knows whether to write an audit row."""
    conn = get_connection()
    try:
        row = conn.execute(
            "SELECT owner_account_slug FROM resumes WHERE slug = ?", (slug,)
        ).fetchone()
        if row is None or row["owner_account_slug"] == account_slug:
            return False
        previous_owner = row["owner_account_slug"]
        conn.execute("UPDATE resumes SET owner_account_slug = ? WHERE slug = ?", (account_slug, slug))
        conn.execute(
            "INSERT OR IGNORE INTO account_resumes (account_slug, resume_slug, permission) "
            "VALUES (?, ?, 'edit')",
            (account_slug, slug),
        )
        conn.execute(
            "UPDATE account_resumes SET permission = 'edit' WHERE account_slug = ? AND resume_slug = ?",
            (account_slug, slug),
        )
        if previous_owner is not None:
            conn.execute(
                "UPDATE account_resumes SET permission = 'use' WHERE account_slug = ? AND resume_slug = ?",
                (previous_owner, slug),
            )
        conn.commit()
        return True
    finally:
        conn.close()


def clear_owner(slug: str) -> bool:
    """Admin-only ownership removal - the resume falls back to admin-owned
    (editable only by an admin) until reassigned. Existing grants (use or
    edit) are left alone; only the recorded owner changes. Returns True if
    it actually had an owner to clear."""
    conn = get_connection()
    try:
        row = conn.execute(
            "SELECT owner_account_slug FROM resumes WHERE slug = ?", (slug,)
        ).fetchone()
        if row is None or row["owner_account_slug"] is None:
            return False
        conn.execute("UPDATE resumes SET owner_account_slug = NULL WHERE slug = ?", (slug,))
        conn.commit()
        return True
    finally:
        conn.close()


def save_resume(slug: str, data: dict, account_slug: str, *, is_admin: bool = False) -> bool:
    """Insert-or-update the resumes row and make sure account_slug holds a
    grant on it - the same account_resumes row the admin approval path
    writes, so it shows up in view_helpers.resume_options() with no further
    changes needed there.

    A brand-new slug always succeeds and makes account_slug its owner - you
    can't already be unauthorized for something that doesn't exist yet, and
    self-serve resume creation should just work. Overwriting an EXISTING
    slug requires can_edit(); returns False (no write at all) otherwise -
    the Priority 0 fix, enforced here rather than only at the route so nothing
    can reach this function and bypass it."""
    conn = get_connection()
    try:
        existing = conn.execute("SELECT 1 FROM resumes WHERE slug = ?", (slug,)).fetchone()
        if existing is not None and not can_edit(slug, account_slug, is_admin=is_admin):
            return False
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        conn.execute(
            """INSERT INTO resumes (slug, data_json, updated_at, owner_account_slug) VALUES (?, ?, ?, ?)
               ON CONFLICT(slug) DO UPDATE SET data_json = excluded.data_json, updated_at = excluded.updated_at""",
            # owner_account_slug is only used on the INSERT branch (a brand
            # new resume) - the ON CONFLICT clause deliberately does not
            # touch it, so re-saving an existing resume never changes who
            # owns it, even for the owner's own save.
            (slug, json.dumps(data, indent=2), now, account_slug),
        )
        # Ensure a grant for the account doing the save ONLY when it's a
        # natural stakeholder: the creator of a brand-new resume, or an
        # account that already has some relationship to an existing one
        # (the owner's own save, or an explicitly edit-granted "editor").
        # An admin using the bypass to fix someone else's resume should not
        # silently become a grantee of it just by editing it once.
        already_related = existing is not None and conn.execute(
            "SELECT 1 FROM account_resumes WHERE account_slug = ? AND resume_slug = ?",
            (account_slug, slug),
        ).fetchone() is not None
        if existing is None or already_related:
            conn.execute(
                "INSERT INTO account_resumes (account_slug, resume_slug, permission) VALUES (?, ?, ?) "
                "ON CONFLICT(account_slug, resume_slug) DO NOTHING",
                (account_slug, slug, "edit" if existing is None else "use"),
            )
        conn.commit()
        return True
    finally:
        conn.close()


def delete_resume(slug: str, account_slug: str, *, is_admin: bool = False) -> None:
    """Ungrants this account's access to slug - always allowed; removing
    your OWN access never affects anyone else's, whether you're the owner or
    a viewer. The underlying resumes row is only actually destroyed (once no
    account holds a grant on it) when the account doing the ungranting is
    the owner or an admin - a non-owner viewer's self-service "Remove" can
    empty a resume of viewers but can never be the trigger that deletes its
    content out from under whoever it's shared with. The operator's own
    DEFAULT_SLUG resume is never deleted this way, only ungranted, since
    it's not something a self-serve account owns."""
    conn = get_connection()
    try:
        conn.execute(
            "DELETE FROM account_resumes WHERE account_slug = ? AND resume_slug = ?",
            (account_slug, slug),
        )
        owner_row = conn.execute(
            "SELECT owner_account_slug FROM resumes WHERE slug = ?", (slug,)
        ).fetchone()
        owner = owner_row["owner_account_slug"] if owner_row else None
        may_destroy = is_admin or (owner is not None and owner == account_slug)
        if slug != DEFAULT_SLUG and may_destroy:
            still_granted = conn.execute(
                "SELECT 1 FROM account_resumes WHERE resume_slug = ?", (slug,)
            ).fetchone()
            if not still_granted:
                conn.execute("DELETE FROM resumes WHERE slug = ?", (slug,))
        conn.commit()
    finally:
        conn.close()
