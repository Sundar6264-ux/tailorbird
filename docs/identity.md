# Flockara unified identity (Phase 1)

One Flockara sign in that can front Tailorbird and Job Portal, alongside both
legacy logins, which are untouched. Design and decisions: `docs/workspace.md`.
Everything is behind the `unified_identity` flag and 404s when it is off.

## Turning it on

In `tailorbird-web/.env` and `job-portal/.env` (same values in both):

```
FLOCKARA_SHARED_SECRET=<40+ random characters, identical in both apps>
FLOCKARA_FLAGS=unified_identity=internal      # off | internal | pct:N | on
FLOCKARA_INTERNAL_EMAILS=you@example.com      # optional, identities that see it in internal mode
FLOCKARA_PREVIEW_KEY=<random>                 # optional, see below
```

Tailorbird only: `FLOCKARA_JOBPORTAL_INTERNAL_URL=http://127.0.0.1:8811` (keeps
server to server calls on the box), `FLOCKARA_TAILORBIRD_AUTO_APPROVE=1` (default),
`FLOCKARA_SSO_ALLOW_ADMIN=0` (default). Job Portal only: `FLOCKARA_INTERNAL_URL=http://127.0.0.1:8731`,
`FLOCKARA_SSO_ALLOW_ADMIN=0`. Restart both apps.

Staged rollout: `internal` shows the new sign in only to browsers that visited
`https://flockara.com/flockara/preview?key=<FLOCKARA_PREVIEW_KEY>` (and
`https://jobs.flockara.com/flockara/preview?key=...`) or to identities listed in
`FLOCKARA_INTERNAL_EMAILS`. Then `pct:10`, `pct:50`, `on`. The percentage applies
to signed in identities; anonymous visitors only see it at `pct:100` or `on`.

### Approved internal users (2026-09-26)

`FLOCKARA_INTERNAL_IDS` (comma separated identity ids) is the primary list for "internal" flags;
`FLOCKARA_INTERNAL_EMAILS` still works but only for a verified primary email, and is the temporary
route (an email can change hands, an id cannot). `flags.for_identity(name, identity)` is the check
to use wherever an identity row is at hand. The OAuth token response to Job Portal includes `flags`,
the flags on for that identity, so Job Portal never maps an email to an authorization; it keeps the
list in its signed one hour session. The tailoring side (`intelligence.access.enabled_for_account`)
counts an administrator account, or an account linked to an approved identity, and no longer the
Tailorbird account's own email field.

## Rollback

1. Set `FLOCKARA_FLAGS=unified_identity=off` in both `.env` files and restart both
   apps. Every Flockara page 404s, the "Continue with Flockara" buttons and banners
   disappear, Flockara minted product sessions stop being honoured on their next
   request. Legacy logins are unaffected because they never depended on this.
2. Only if the tables must go: `sqlite3 tailorbird.db < scripts/rollback_identity.sql`.
   It keeps every legacy account, and keeps any Flockara created account that holds
   resumes or runs. Job Portal has no down script: its two extra columns and one
   table are harmless and unused when the flag is off.

## Data model (tailorbird.db, additive)

`flockara_identity`, `identity_email`, `product_access`, `legacy_account_link`,
`identity_session`, `identity_token`, `oauth_code`, `link_flow`, `auth_attempt`,
`identity_audit`, `identity_cleanup`, plus `accounts.flockara_managed`. Job Portal:
`users.flockara_managed`, `users.flockara_sso_epoch`, table `flockara_link_code`.
Timestamps are UTC ISO strings. Uniqueness makes double linking impossible:
`(product, legacy_user_id)` and `(identity_id, product)` on `legacy_account_link`.

## Routes (flockara.com, root level)

`/signin /signup /signout /verify /forgot /reset /connect /access` (product access,
linking, password, delete), `/sso/tailorbird`, `/oauth/authorize`, `/oauth/token`,
`/admin/access` (administrator queue), `/flockara/preview`, `/flockara/banner/dismiss`.
Job Portal: `/auth/flockara/start`, `/auth/flockara/callback`,
`/flockara/link/authorize`, `/flockara/link/token`, `/flockara/backchannel`.

## Behaviours worth knowing

* **Approval.** Job Portal access stays `pending` until an administrator approves
  it at `/admin/access` (admins are emailed). Tailorbird access activates on email
  confirmation. A person can use Tailorbird while Job Portal is pending.
* **Linking never trusts an email match.** Tailorbird accounts: legacy password plus
  the Flockara password. Job Portal accounts: an OAuth round trip in which Job Portal
  checks the password, bound to the browser that started it (defeats link CSRF).
  A legacy account already linked to another identity is refused with a neutral
  message and an audit event; recovery is administrator assisted.
* **Emails.** A legacy account's address joins the identity unconfirmed and is
  mailed a confirmation link. Only a confirmed address can become primary.
* **Flockara created workspaces** (`flockara_managed`, `linked_by_method=provisioned`)
  have no password. They are skipped by the legacy login lookup and by the "email
  already used" checks, so they cannot shadow a real account. An empty Tailorbird one
  is replaced when the person links a real account; one holding data is never merged.
* **Sessions.** Identity: opaque token in `fk_id` (only its SHA-256 is stored), 12 h
  absolute, 4 h idle, rotated at sign in and after linking, all revoked on password
  change or reset. Tailorbird: `tb_session` with `via=flockara`, revalidated on every
  request against identity status, `auth_version`, access and link. Job Portal: 1 hour
  absolute plus an epoch that Flockara bumps over the signed back channel.
* **Administrators** cannot enter either product through single sign on unless
  `FLOCKARA_SSO_ALLOW_ADMIN=1`.
* **Rate limits** (SQLite, survive restarts): sign in 5 per address and 30 per IP per
  15 min, sign up 10 per IP per hour, reset 3 per address per hour, link 6 per identity
  per 15 min, token endpoint 60 per IP per minute. Job Portal's link form: 5 per
  username and 30 per IP per 15 min (in process).
* **Audit.** `identity_audit` stores event, identity id, product, outcome and a
  whitelisted `meta_json` (no emails, no secrets, no content). Phase 2 to 4 event
  names are already declared in `app/identity/events.py`.
* **Deleting an identity** removes it and its connections. Connected legacy accounts
  keep working. Flockara created workspaces are deleted (Job Portal is told over the
  back channel, with retries every 20 minutes by the worker if it is down).

## Testing

`./venv/bin/python -m unittest discover -s tests -t .` (Tailorbird, 112 tests) and
`./venv/bin/python -m unittest discover -s job_portal/tests -t .` (Job Portal, 101 including
the existing ones). No new dependencies. A two server browser run (Playwright) covers
sign up, verify, approval, single sign on into both products, both linking flows, the
link CSRF attack, legacy logins and banners.

## Known limitations

* A Flockara created Job Portal workspace cannot be merged with a legacy Job Portal
  account afterwards (Flockara cannot see whether it holds data); an administrator
  handles it.
* Changing a primary email updates the Tailorbird workspace's email but not Job
  Portal's.
* Legacy logins have no new lockout; only the new Flockara surfaces are rate limited.
* Job Portal's session cookie is not `Secure` unless `JOBPORTAL_COOKIE_SECURE=1`
  (existing setting, tailnet http access). New Job Portal cookies add `Secure` when
  the request arrived over https.

## One email per decision (2026-11-04)

Access emails used to go out once per product, so a person asking for Job Portal and Tailorbird
produced two request emails to the admins and, later, two "access is ready" (or two denial) emails.
Now:

- **Sign up for both:** after the email is confirmed, the admins get one "Flockara: Tailorbird and
  Job Portal access request" email (Tailorbird is left out when it auto-approves).
- **/admin/access** shows one row per person. With more than one app waiting it offers **Approve
  all** and **Deny all** (`POST /admin/access/approve-all` and `deny-all`, `service.approve_all` and
  `deny_all`), which send one email naming every app. The per-app buttons still work and send one
  email for that app.
- `approve_access` and `deny_access` take `notify=False` so the batch functions can send their own
  single email. Tests: `tests/test_identity_access_emails.py`.
