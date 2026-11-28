# Accounts, auth, and the API key flow

## Accounts and auth

Every login needs a real username-or-email + password (the old shared-password
tier is retired here, kept alive in the old app). `is_admin` on `accounts` is
what replaced that shared tier's privileges: full resume visibility, billing the
server's own key. Sessions are signed cookies (`itsdangerous`), 5-hour sliding
inactivity timeout enforced by `main.py`'s `session_middleware` - see
`auth.py`'s module docstring for why route handlers never write the session
cookie directly (`auth.set_session()`/`clear_session()` stage an action on
`request.state`, the middleware is the one place that actually calls
`Response.set_cookie`).

Self-serve signup: `POST /create-account` -> `account_requests` row (password
already hashed, resume attached raw) -> an admin reviews it at
`/admin/requests/{id}`, either building the resume JSON by hand or clicking
"Auto-fill from resume" (calls `resume_parser.py`, billed to the admin's own
key if typed, else the server's) -> approve creates the live account + resume +
grant together.

### Real security bugs found by ultrareview and fixed (2026-08-30)

A second ultrareview pass (a curated branch of the remaining app-owned and
vendored code not covered by the first two passes - see below) found four
real, exploitable security bugs, all fixed the same day:

- **API key theft via the resume `identity` parameter.** `/api-key/unlock`,
  `/api-key/save`, and `/api-key/forget` (`app/routes.py`) all took
  `identity` (a resume slug) straight from the POST body with no check that
  it belonged to the signed-in account - any logged-in account could
  unlock, overwrite, or delete the saved API key for ANY OTHER account's
  resume, reading a real Anthropic API key straight out of their own
  session. Fixed with `_identity_allowed()`, the same allow-list
  `_resume_dependent_context` already trusted for the "resume" form field,
  now checked first in all three routes. Verified with a real two-account
  test: an attacker account was blocked from unlocking, overwriting, AND
  deleting a victim account's key, and the victim's key was confirmed
  byte-unchanged afterward; the victim's own legitimate unlock still works.
- **Reflected XSS on the dashboard via `?section=`.** `account_dashboard`
  passed the raw query param straight into
  `account_dashboard.html`'s `x-data="{ section: '{{ initial_section }}' }"`
  with no validation. Jinja escapes a literal `'` to `&#39;`, but the
  browser DOM-decodes an attribute's value BEFORE Alpine evaluates it as
  JS, so an HTML-entity-encoded quote in the URL could still break out of
  that JS string and run arbitrary script in a signed-in victim's session -
  a real account-takeover path given this app has no CSRF protection
  anywhere. Since every real value here is one of a small fixed set of tab
  names anyway, fixed with a plain allowlist (`_VALID_SECTIONS`) rather
  than trying to out-escape the browser's own decoding. Verified: a
  malicious `?section=` payload now renders `section: 'overview'`, a
  legitimate one (`billing`) still works.
- **Password-reset tokens stayed valid for their full hour even after
  being used.** `auth.make_reset_token`/`verify_reset_token` only ever
  encoded the account slug - nothing tracked that a token had already been
  consumed, so a reset link seen once (a referrer leak, a screenshot, a
  glance at an open mailbox) still worked for the rest of its lifetime
  even after the real owner had already reset their password with it.
  Fixed with no schema change: the token now also carries
  `accounts.password_generation()` (the account's current `salt_b64`,
  which `set_password()` already rotates on every real password change) at
  issuance time, and verification rejects the token if that no longer
  matches - the moment the password is actually changed once, every other
  outstanding token for that account stops working too, not just at the
  1-hour mark. Verified: the same token that worked once was confirmed
  rejected immediately after a password change.
- **Session cookie missing the `Secure` attribute.** The cookie (which
  carries `unlocked_keys` - real Anthropic API keys, signed but not
  encrypted) could be sent over a plain `http://` request, not just
  `https://`. This app is only ever reached over HTTPS in real use
  (Tailscale Funnel terminates TLS for both routes - see "Deployment" in
  `/home/sundar/flockara-infra/CLAUDE.md`), so `secure=True` closes a real gap with no legitimate real-user
  path affected. Verified local `127.0.0.1` testing (curl/browsers treat
  localhost as a trusted context regardless) still works unaffected.

### Resume ownership and edit permission (2026-09-11)

**Verified issue, from a Claude-reviewed reliability plan:** `account_resumes`
was a flat grant table with no owner concept - `resumes.save_resume()`
unconditionally overwrote the shared `resumes.data_json` for any account
holding ANY grant, and `admin_routes.py`'s "Granted resumes" checkboxes are a
real, actively-used feature for sharing one resume across accounts (the real
data had `demo-account`'s resume also granted to `qa-playwright`, and
`soma` holding several resumes under different slugs). A mere viewer -
someone granted a resume only so they could select it for their own
tailoring runs - could silently overwrite or delete it for everyone else who
used it, or unlock/replace/delete its resume-scoped API key via the legacy
`/api-key/{save,forget}` routes (see "The API key flow" below - dead by UI,
still directly POST-able).

**Model:** `resumes.owner_account_slug` (add-only column, nullable - NULL
means admin-owned/unowned) plus `account_resumes.permission` (`'use'` by
default, `'edit'` for the owner's own grant and the optional non-owner
"editor" role). `resumes.can_edit(slug, account_slug, is_admin=...)` is the
one function every write path calls - the owner, an admin, or an account with
an explicit `'edit'` grant may edit; anyone else, including any other
grantee, may not. Selecting a resume for a run (`view_helpers.resume_options`,
`list_for_account`) stays grant-only on purpose - sharing a resume so someone
can use it is the point; only *mutating* it needs `can_edit`.

**Enforced in the storage layer, not just the routes** (`save_resume`,
`delete_resume`), so nothing bypasses it by calling the module functions
directly. A brand-new slug always succeeds and makes its creator the owner.
`delete_resume` splits "ungrant myself" (always allowed, never affects
anyone else) from "actually destroy the resumes row" (only when the account
ungranting is the owner or an admin, AND no grant remains at all) - a
non-owner viewer's self-service "Remove" can empty a resume of viewers but
can never be the trigger that deletes its content for whoever else it's
shared with, while an admin can still garbage-collect a genuinely orphaned,
zero-grant resume. `/api-key/save` and `/api-key/forget` (`app/routes.py`)
now check a new `_identity_editable()` (wraps `can_edit`); `/api-key/unlock`
deliberately stays on the looser `_identity_allowed` (any grant) since
reading the key to actually bill a shared run is exactly what sharing a
resume is for.

**Admin ownership assignment** (`/admin/accounts/{slug}` - "Owner" checkbox
next to each granted resume, `admin_account_update`): moving ownership
downgrades the previous owner's grant back to plain `'use'` rather than
silently leaving them with full edit rights as an unlabeled editor nobody
chose to grant, and writes an `audit_log` row either way (reassigned or
cleared back to unowned) - the plan's "admin: may manage access under an
explicit audited action."

**Backfill** (`db._backfill_resume_ownership`, idempotent): a resume whose
slug is itself a real account's slug is that account's personal resume
(`account_requests.approve()` creates them that way) - checked first even
if the resume has other viewers, which is what correctly assigned
`demo-account`'s resume to `demo-account` and not `qa-playwright` despite
`qa-playwright` holding a grant on it too. Otherwise, a resume granted to
exactly one account has an unambiguous owner. Anything else (zero grants,
or multiple grants with no slug match) is left unowned rather than guessed.

Also fixed along the way: `partials/account_resumes.html`'s "Review before
saving" card referenced `parse_cost` with `is not none`, which is `True` for
a genuinely undefined Jinja variable (not just `None`) - any direct "Edit
JSON" save that failed validation (invalid JSON, or a `check_master_resume`
error) crashed with a 500, since that error path sets `review_json` without
`parse_cost`. Guarded with `is defined and is not none`.

Verified: a 45-assertion test against a copy of the live database (the real
backfill produces the exact ownership map above; `can_edit` for every
owner/admin/viewer/editor/unowned combination; `save_resume`/`delete_resume`
enforce it and leave content byte-identical on a refused write; an
admin-bypass edit never silently grants the admin access; ownership
reassignment downgrades the old owner and grants the new one) and a
20-assertion route-level test via `TestClient` with forged sessions (the
real `qa-playwright` viewer genuinely cannot overwrite `demo-account`'s
resume through `/account/resumes/save`, the real owner still can, the
Resumes tab shows a "view only" badge and hides the edit form for a
non-editor, `/api-key/save` and `/api-key/forget` refuse while `/api-key/unlock`
still answers, the admin reassignment flow writes exactly one audit row per
change and the permission split takes effect immediately). Live: migration
applied with the same ownership map, `qa-playwright`'s real Resumes tab
confirmed showing "view only" on the real `demo-account` resume, dashboards
for all real accounts still render.

Admin-only navigation ("Pending requests", "Manage accounts") lives on the
account dashboard's top action row (`account_dashboard.html`), not on the
intake page - moved there deliberately so it's grouped with the rest of an
admin's own account tools rather than cluttering the page everyone submits
runs from. "Pending requests" carries a solid red count badge
(`account_requests.count_pending()`, `.badge-alert` in `style.css`) whenever
there's at least one, so it reads as needing attention rather than blending
into the rest of the nav.

`GET /login` (`login_page`) redirects straight to the dashboard if the
request already carries a valid, non-expired session cookie - fixed
2026-08-29 after landing on `/login` (or clicking "Sign in") with an
already-active session still unconditionally showed the credentials form
instead of recognizing you're already signed in. `index()` (`GET /`)
already had the equivalent check; `login_page` never did. Skipped for the
password-reset link flow (`view=reset&token=...`) specifically - that's
tied to whatever account the token names, not whoever's currently signed in
in this browser, so a reset email's link must never get silently redirected
away just because the browser happens to have an unrelated active session.

## The API key flow (redesigned 2026-09-02)

Two stores, unchanged: `account_keys.py` is the account-scoped one every
dashboard/intake action bills to (`account_api_keys` table, scrypt N=2^15 +
Fernet, passphrase never stored); `api_keys.py` is the older resume-scoped
one and is now **effectively dead** - the `api_keys` table is empty, no
template references its routes any more, but the module and its
`/api-key/{unlock,save,forget}` routes in `routes.py` are left in place
(untouched, per the legacy-ish caution) rather than deleted.

**Dashboard API Key tab (`partials/account_apikey_panel.html`,
`account_routes.py`):** one action per state. No key saved -> a single save
form (key + passphrase + a note that the passphrase is never stored and
cannot be changed on its own later, only by re-entering the key). Key saved
-> an unlock form if still locked this session, then a collapsed "Replace
this key" and a "Remove this key" button. **Replace and Remove no longer
ask for the old passphrase** - `account_key_save` dropped its
`current_passphrase` check and `account_key_forget` dropped its `passphrase`
param entirely. Rationale: the caller is already authenticated, and the
passphrase only ever gated *reading* the stored key, not the owner's right
to swap or drop their own key. Saving still requires a new passphrase (the
key is encrypted under it at rest); unlocking to read it still requires the
correct one. Accepted tradeoff: a hijacked session can now overwrite or
delete the saved key without the passphrase, but still cannot read it.

**Intake page API Key step (`partials/api_key_box.html`):** exactly one
control on screen, driven by `account_key_state` ("ready" | "locked" |
"none" from `routes._account_key_state`). `ready` -> green "using your
saved account key" plus a collapsed one-time-key override; the branch fires
`$dispatch('account-key-ready')` from an `x-init`, which `intake.html`'s
`.layout` catches (`@account-key-ready="accountKeyReady = true"`) to hide
the admin submit-password field. `locked` -> only the passphrase field
(posts to `account_key_unlock_inline`, `hx-target="#api-key-box"`), with a
collapsed "forgot it? use a one-time key" fallback. `none` -> the
paste-a-key field plus a pointer to save it on the dashboard. The old
box showed a resume-scoped passphrase field and a key field side by side
and gated the whole account-key branch behind `{% if not is_admin %}`;
both are gone. For a non-admin with no key, the "no key saved" notice
(dashboard) and the "cannot send this run" notice (intake) render in red
bold (`var(--color-error)`) because it is genuinely blocking - a non-admin
has no server-key fallback. Admins keep muted "optional" wording since
their `submit()` branch still allows the submit-password -> server-key
path. Commits `fa2d657` (flow) and `0aa181c` (red notices).

Batch status "running" message (`partials/status_result.html`) also
reworded 2026-09-02: dropped the internal "Batches submitted so far: N"
line (and the now-unused `batch_count` / `runs.get_batches` call in
`status_lookup`) for a plain note that it runs in the background, can take
minutes to hours, and emails results when done.

Reworded again 2026-09-03, at the account owner's request, to say WHICH
phase the run is actually in rather than a generic "still working on it."
`runs.get_batches` is back in `status_lookup` for this - not the same use
as before (that was a raw "N batches submitted" count), this reads the
LATEST batch's label to name the phase in progress. Free: `recover_batch.
batch_record` already writes that label to `run_batches` the moment
`batch_runner` submits each phase, so this is a read of data already being
collected, not a new API call.

`_run_phase()` (`app/routes.py`) maps the label to plain text, most specific
first since a retry or warm-up label also starts with the plain phase name:

| label starts with | phase shown |
|---|---|
| `keyword-match` + `warm-up` | "warming up the cache, checking job fit" |
| `tailor retry` | "redoing a couple at a lighter setting" |
| `tailor` + `warm-up` | "warming up the cache, tailoring" |
| `keyword-match` (otherwise) | "checking job fit" |
| `tailor` (otherwise) | "tailoring your resume(s)" |
| `rescore` | "scoring the finished resumes" |
| nothing recorded yet | "getting started" |

Full message: `Still running (N job(s), started HH:MM) - {phase}. Good
things take a queue - no need to keep this open, you'll get an email when
it's done.` Verified against every real label this pipeline emits, plus the
empty case, and through a real request against the running app.

### API keys taken out of the session cookie (2026-09-11)

Priority 0 fix from the end-to-end reliability review. Unlocking either key
store (typing a passphrase for a locked key) used to write the real,
plaintext Anthropic key straight into the session payload -
`unlocked_account_key` for `account_keys.py`, `unlocked_keys[identity]` for
the legacy `api_keys.py` - which `app/auth.py`'s `_serializer.dumps()` only
**signs** (`itsdangerous`), never **encrypts**. A signed cookie is tamper-
evident, not secret: its payload is plain base64, one `base64 -d` away from
readable by anyone who gets hold of the raw cookie value - an XSS payload, a
rogue browser extension, a shared or public computer, a saved HAR file, an
intermediary's access log. Unlocking a key specifically so it does not have
to be retyped meant it then sat in cleartext in the browser's own cookie
jar for up to 5 hours (the session's sliding expiry), for a credential whose
whole purpose is to authorize real, billed API spend.

**Fix:** `app/session_store.py`, a new in-memory (never written to disk)
server-side store keyed by an opaque `session_id` that `auth.authenticate()`
now mints (`secrets.token_urlsafe(18)`) and puts in the signed payload
instead of the key itself; `auth.get_session()` backfills a `session_id` for
any cookie issued before this fix, and the existing sliding-refresh
mechanism in `app/main.py`'s middleware persists it on the very next
response with no extra plumbing. Every read/write site for both key stores
(`_key_box_context`, `_resolve_api_key`, `_account_own_key`,
`api_key_unlock`, `account_key_unlock_inline` in `routes.py`;
`_dashboard_context`, `_resumes_partial_context`, `_apikey_panel`,
`_resolve_own_key`, `account_key_save`, `account_key_unlock`,
`account_key_forget` in `account_routes.py`) now goes through
`session_store.get_identity_key`/`get_account_key`/`set_*` instead of the
session dict. Logout (`/logout`) also calls `session_store.clear_session()`
so a signed-out browser's unlocked keys don't linger in server memory for
the rest of the idle window; the store separately self-prunes any entry
past 5 hours idle on its own next write, so an abandoned session (closed
tab, no explicit logout) is still bounded.

Deliberate tradeoff, matching the existing "unlock" semantics exactly: a
process restart (a deploy) loses every unlocked key, same as it always
required re-entering a passphrase after 5 hours of inactivity - this is
strictly better than the alternative of persisting keys to disk (SQLite)
just to survive a restart, since that would leave plaintext keys at rest
server-side instead of merely in-memory for a live process.

Verified with an 18-assertion module-level test of `session_store.py` alone
(set/get/clear per session_id, cross-session isolation, empty-id always
fails safe, idle-entry pruning) and a 26-assertion route-level test against
a copy of the live database: real `/account/api-key/unlock`,
`/api-key/unlock`, `/account/api-key/forget` and `/logout` routes via
`TestClient`, decoding the ACTUAL signed cookie payload after each call to
confirm neither raw key ever appears in it (nor as a substring of the
opaque cookie token itself), while `app.session_store`'s in-process dict
(same process as the test, since `TestClient` runs the real app in-thread)
confirms the key really did land server-side and really is cleared by
forget/logout. Reran the resume-ownership and submission-idempotency
regression suites afterward with no failures. Live: restarted with no
active runs, confirmed the login page and dashboard still render.

### Durable notification outbox (2026-09-11)

Priority 0 fix from the end-to-end reliability review. Every
account-lifecycle email - the signup receipt, the admin new-request alert,
the approve/reject notice, both password-reset paths - went through
`mailer.send_soon()`: a plain daemon thread with zero persistence. A brief
SMTP outage, a mistyped credential, or the web process restarting a moment
after the request returned all silently lost the notification for good,
with only a log line (if the thread got that far) to show it was ever
attempted - the request or approval itself still succeeded, so every screen
the applicant or admin saw implied the email had gone out when it hadn't.
The plan's own framing: "a request or approval can succeed while the
interface implies email was sent."

**Fix:** `app/outbox.py` plus a new `notification_outbox` table. Every
call site above now calls `outbox.enqueue_and_send_soon(...)` - a drop-in
replacement for `mailer.send_soon(...)` with the identical signature - which
writes a `'pending'` row FIRST, before anything attempts delivery, then
fires the same kind of background thread for the same instant, no-wait
feel the old call had. The difference is that losing that thread (or the
process dying, or SMTP being briefly down) no longer loses the
notification: `app/worker.py`'s `retry_failed_notifications` cron (every 10
minutes) finds anything still `'pending'` whose backoff has elapsed and
tries again.

**Idempotent by construction**, addressing the plan's explicit "must be
idempotent so a retried request cannot send duplicate admin alerts": `
_claim()` is the same atomic `UPDATE ... WHERE status = 'pending'` +
rowcount-check idiom as `app/idempotency.py`'s `claim()` - whichever caller
(the immediate background thread, or a cron tick landing in the same
window) wins the claim is the only one that calls `mailer.send()`; the
loser sees `rowcount == 0` and does nothing. A row stuck in `'sending'`
(the process died mid-send, between the claim and recording the result) is
reclaimed back to `'pending'` after 15 minutes rather than stuck forever.
Backoff on failure is 2, 4, 8... minutes, capped at 3 hours; after 8 failed
attempts (roughly 4 hours of retrying) a row is marked `'dead'` rather than
retried indefinitely, with the real exception text kept in `last_error` for
whoever looks at the table.

Each admin's new-request alert is its own outbox row rather than one row
fanned out to N addresses, so one admin's stale/mistyped email address
retries and eventually dies on its own without ever affecting delivery to
the others.

**Deliberately out of scope**, since this fix is specifically the
notification-durability piece of a larger plan section: email verification
of the requester, a rate limit on signup/login, an admin-facing retry
button or outbox status page, and the "cannot act on the same request
twice" concurrency guard for two admins approving in parallel (a separate,
account-request-specific race, not a notification-delivery one). The
`admin_request_approve`/`reject` transaction boundary (create the
account/resume/grant, then separately try to notify) is also unchanged -
notification delivery is now durable and retried, but still happens after,
not atomically with, the underlying account mutation.

One accepted tradeoff specific to password resets: `auth.make_reset_token`
issues a token valid for exactly 1 hour, and a badly-delayed retry (SMTP
down for hours) could in principle deliver a reset link after its own
token has expired. This is strictly no worse than before (the email was
simply never going to arrive at all), and the common case - a
transient blip retried within minutes - still delivers well inside the
window; a user who hits the rare exhausted-token case just requests
another reset.

Also fixed along the way, found while writing this fix's route-level test
(a genuine pre-existing bug, unrelated to the outbox itself):
`admin_account_reset_password`'s `TemplateResponse` never passed
`resume_owners` to `admin_account_detail.html`, which the 2026-09-11 resume-
ownership fix's "Owner" checkbox column requires - so clicking "Reset
password" on ANY real account crashed with a 500
(`jinja2.exceptions.UndefinedError: 'resume_owners' is undefined`) instead
of showing the generated password or "reset email sent" confirmation. Fixed
by adding the missing `resume_owners: resumes.owners_map()` to that
response, matching the other two places that render the same template.

Verified with a 27-assertion module-level test of `app/outbox.py` alone
(`mailer.send` monkeypatched, no real SMTP): enqueue is durable before any
send is attempted, a successful send is marked `'sent'` and never re-sent,
a failing send records the real error with backoff and eventually goes
`'dead'` after `MAX_ATTEMPTS`, a due row is picked up by `sweep_pending()`
and a not-yet-due one is left alone, two concurrent claims on the same row
never both succeed, a stale `'sending'` row is reclaimed, and
`enqueue_and_send_soon()` delivers via its background thread exactly once.
This test caught a real bug before it shipped: `_finish()`'s success branch
never called `conn.commit()`, so a "sent" row's status update was silently
rolled back on connection close - fixed immediately, confirmed by the same
test. A 22-assertion route-level test then drove the real
`/create-account`, `/admin/requests/{id}/{approve,reject}`,
`/forgot-password`, and `/admin/accounts/{slug}/reset-password` routes
against a copy of the live database, confirming each one durably enqueues
the right outbox row(s) (including the newly-fixed reset-password crash)
addressed to the right recipient with the right subject, and that the
background thread actually delivers them. Reran every prior regression
suite (resume ownership, submission idempotency, API keys out of the
cookie, delete-jobs) afterward with no failures. Live: restarted with no
active runs, confirmed the `notification_outbox` table exists, the worker
picked up the fifth cron function, and the login page still renders.

