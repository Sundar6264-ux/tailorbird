# Flockara Workspace: plan, phase status, rollout

This is the living record for the unified Flockara Workspace project. Phase 1
(unified identity) is the first of four phases. Nothing here replaces the
standalone Tailorbird or Job Portal logins; every new surface is behind a feature
flag that defaults to off.

## Baseline (2026-09-20, before Phase 1)

| Measure | Value |
|---|---|
| Lighthouse (local, compressed) Flockara home, contact, Job Portal landing | 100 / 100 / 100 / 100 |
| LCP / CLS | 1.2 to 1.3 s / 0 |
| Public JS (gzip) | 31.8 KB (self hosted htmx + Alpine, deferred) |
| Public CSS (gzip) | about 19 KB |
| Job Portal tests | 57 passing (stdlib unittest) |
| Tailorbird tests | none existed; Phase 1 adds a stdlib unittest suite in `tests/` |
| Auth model | Tailorbird: signed cookie `tb_session` (slug), scrypt, 5 h sliding. Job Portal: signed cookie `job_portal_session` (slug + auth_version), scrypt, 12 h |
| Databases | Two separate SQLite files, `tailorbird.db` and `job_portal.db` |
| Migrations | Tailorbird: `schema.sql` (IF NOT EXISTS) plus `_MIGRATIONS` list. Job Portal: `schema.sql` plus `_ADDED_COLUMNS` |

## Architecture decisions

1. **The identity provider lives in tailorbird-web.** It already serves
   `flockara.com`, so the Flockara identity, product access and link tables sit
   in `tailorbird.db`. Job Portal is a relying party on `jobs.flockara.com`.
2. **No shared cookie.** The identity session cookie (`fk_id`) is host only on
   `flockara.com`. Job Portal's cookie is host only on `jobs.flockara.com`.
   Central sign in issues app specific sessions: `tb_session` for Tailorbird and
   `job_portal_session` for Job Portal.
3. **Job Portal sign in is OAuth 2.0 Authorization Code with PKCE (S256).**
   Exact redirect URI match, `state` bound to the initiating browser by a cookie,
   `nonce` echoed and checked, 60 second single use codes, confidential client
   with a secret on the back channel. No implicit grant, no password grant.
   Refresh tokens are not issued: each product mints its own short session, so
   there is nothing to rotate.
4. **Linking a Job Portal account uses the same protocol in reverse.** Flockara
   is the client, Job Portal is the authorization server whose only job is to
   prove "this browser just typed the password for this Job Portal account".
   State is bound to the browser that started the link, which defeats
   link CSRF (an attacker cannot make a victim's account link to the
   attacker's identity).
5. **Legacy logins are untouched.** Legacy accounts keep their own credentials
   and sessions. Flockara only adds a row in `legacy_account_link`. Accounts
   created through Flockara ("provisioned") get a marker column
   (`flockara_managed`) and are excluded from the legacy login lookup so they can
   never shadow or lock out a real legacy account that shares an email.
6. **Product sessions stay product scoped.** A Tailorbird session minted by
   Flockara sign in carries `via`, the identity id and the identity's
   `auth_version`, and is revalidated on every request against identity status,
   product access and the link. Job Portal single sign on sessions carry an
   absolute expiry of one hour so revoked access takes effect quickly without a
   back channel poll.
7. **Approval rules are preserved.** Job Portal access from Flockara stays
   `pending` until an administrator approves it in `/admin/access`.
   Tailorbird access is granted on email verification (it is bring your own key
   only, so it costs nothing to serve), controlled by
   `FLOCKARA_TAILORBIRD_AUTO_APPROVE` (default on).
8. **Administrator accounts cannot be entered through single sign on** unless
   `FLOCKARA_SSO_ALLOW_ADMIN=1`. Admin power stays behind the legacy password.

## Feature flags

Set with `FLOCKARA_FLAGS` in `.env`, for example
`unified_identity=on,workspace_navigation=off`. Each flag is `off` (default),
`internal` (visible to identities listed in `FLOCKARA_INTERNAL_EMAILS`, and to
browsers holding the preview cookie from `/flockara/preview?key=...`), `pct:N`
(stable percentage of identities) or `on`.

Flags: `unified_identity`, `workspace_navigation`, `application_queue`,
`screening_profile`, `direct_apply`, `direct_apply_<provider>`, `browser_assist`.
Only `unified_identity` does anything in Phase 1.

## Phases

| Phase | Scope | Status |
|---|---|---|
| 1 | Unified identity, product access, optional account linking | built and tested, deployed with the flag off |
| 2 | Shared workspace, application queue, screening profile | built and tested, internal rollout. See `docs/workspace-applications.md` |
| 3 | ATS adapters and supported direct submission | built and tested against a scripted fake, every provider flag off. See `docs/ats.md` |
| 4 | Optional browser extension | built and tested (real unpacked extension), internal rollout, not published. See `docs/browser-assist.md` |

Details for each phase are appended below as the phase completes.


## Observability

`/admin/metrics` (administrators) shows, from existing tables and with no personal content: sign in
success and failure, account link success, failure and conflicts, queue wait, tailoring duration and
failure rate, resume validation failures, answers needed rate, review completion, submissions by
provider, unknown result rate and external completion rate. `app/metrics.py` also computes the alert
conditions shown at the top of that page: queue backlog, repeated provider failures, a rejected employer
credential, unusual link activity, duplicate submissions, a high unknown result rate and a stuck
submission. Nothing pages anyone yet; the worker logs the alerts and the page shows them.
Extension metrics (permission denial, field match confidence) arrive with Phase 4.
