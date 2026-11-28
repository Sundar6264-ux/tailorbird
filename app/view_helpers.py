"""Resume-picker restriction logic, shared by the index page and /submit's
server-side re-validation of whatever the client posted."""

from __future__ import annotations

import config

from app import resumes


def resume_options(session: dict) -> tuple[list[dict], str | None]:
    """Returns (options, blocking_reason). options is [{'slug', 'label'}].

    An admin account sees every resume (the same full access the retired
    shared-password login used to grant); a regular account sees only what
    it's been granted - ordered most-recently-updated first (via
    resumes.list_for_account, the same ordering and contact-name labeling
    the dashboard's Resumes tab already uses) so the option the "Whose
    resume" dropdown pre-selects, when someone has more than one, is a
    sensible one rather than an arbitrary grant order.
    """
    if session.get("is_admin"):
        if not config.PUBLIC_SUBMIT_PASSWORD:
            return [], (
                "This form isn't fully configured yet (PUBLIC_SUBMIT_PASSWORD is "
                "unset in .env) - it can't accept a submission without it."
            )
        # Admin sees every resume; label each by its slug so they stay
        # distinguishable (several can share a contact.name). Order: this
        # admin's OWN granted resumes first, most-recently-updated first, so
        # the dropdown pre-selects the one they last worked on rather than
        # whatever sorts first alphabetically across all accounts.
        own = [r["slug"] for r in resumes.list_for_account(session["slug"])]
        own_set = set(own)
        options = [{"slug": s, "label": s} for s in own]
        if resumes.has_default_resume() and resumes.DEFAULT_SLUG not in own_set:
            options.append({"slug": resumes.DEFAULT_SLUG, "label": resumes.DEFAULT_LABEL})
        options += [{"slug": s, "label": s} for s in resumes.list_saved_resumes()
                    if s not in own_set]
        return options, None

    listing = resumes.list_for_account(session["slug"])
    if not listing:
        label = session.get("label", session["slug"])
        return [], (
            f"Your account ({label}) has no resume assigned yet - "
            "contact whoever set this account up."
        )
    return [
        {"slug": r["slug"], "label": resumes.DEFAULT_LABEL if r["slug"] == resumes.DEFAULT_SLUG else r["label"]}
        for r in listing
    ], None
