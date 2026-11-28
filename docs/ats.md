# ATS adapters and direct submission (Phase 3)

Direct submission exists only where an authorized adapter and an employer issued credential
exist. Everything else keeps the Phase 2 path: open the employer page, apply, tell us.
Public access to a job listing does not imply permission to submit an application, so
**nothing is enabled by default**: every provider needs its own flag and every employer needs
an administrator to store that employer's key.

Flags: `direct_apply` (master) and `direct_apply_greenhouse`, `direct_apply_lever`,
`direct_apply_ashby`. Both the master and the provider flag must be on for a viewer
(`off | internal | pct:N | on`, same rules as `docs/workspace.md`). One provider can be switched off
without touching another. Rollback: turn the flags off; `scripts/rollback_ats.sql` drops the data.

## Inventory (Job Portal, 2026-09-20) and the first provider

| ATS | Active boards | Open postings | Public form discovery | Submit needs |
|---|---|---|---|---|
| SmartRecruiters | 447 | 35,844 | not evaluated | not evaluated |
| Greenhouse | 402 | 13,044 | complete (`?questions=true`) | employer's Job Board API key |
| Workable | 1,565 | 8,852 | not evaluated | not evaluated |
| Ashby | 506 | 7,497 | `jobPosting.info` typed fields | unspecified in public docs |
| Lever | 301 | 4,965 | posting only, custom questions not exposed | employer's API key (Super Admin) |
| iCIMS / Workday | 114 / 1 | 4,932 / 635 | not evaluated | not evaluated |

**Greenhouse goes first**, judged in the order the brief gives: (1) authorized access: an explicit
credential model, the employer's key, so authorization is unambiguous; (2) official documentation:
docs.greenhouse.io/job-board.html; (3) stable form discovery: the complete question set including
compliance and data consent; (4) reliable resume upload: one multipart call with the file; (5) clear
confirmation: the weakest point, the docs do not specify the success body, so success is taken from
the HTTP status and any unexpected shape is an unknown outcome; (6) testability: plain HTTP,
fully mockable; (7) real coverage: the largest supported set (13k postings), though it was not
chosen for listing count alone. Lever has the clearest confirmation (`applicationId`) but hides
custom questions, so a person could not review everything that is sent; it is implemented, off,
and needs an administrator attestation per employer. Ashby's request body and authorization are not
specified publicly; read and normalisation exist, submit is deliberately not implemented.

## Flow

1. `registry.detect(url)` parses a job link into `(provider, employer key, job id)`. It never
   fetches anything; requests are built on a fixed provider host (`net.assert_allowed`: https only,
   exact host, no credentials, no port, private resolution refused, redirects never followed).
2. `submission.prepare` refetches the employer's form, compares it with the last one shown, clears
   approvals for fields that changed (fingerprints), maps fields (`mapping.py`) and builds the exact
   payload with a hash over provider, employer, job, form version, every value, the resume file
   digest and the artifact generation.
3. The review page shows every value, mapping confidence, the resume file and a PDF preview link,
   the destination, and the consent text. Only `exact` mappings and `high_confidence` ones the person
   ticked are used; salary, dates, sensitive and voluntary questions are never filled in for the person.
4. Sending needs CSRF, the consent boxes, the confirm box and the unchanged payload hash. Flockara
   refetches the form once more; if anything moved it refuses. It then creates a **single use
   authorization** (10 minutes, consumed atomically) and an attempt row keyed by an idempotency key
   **before** any network call, moves reviewed to submission_queued to submission_in_progress, and sends.
5. Outcome mapping: success or duplicate at the provider go to `submitted`; captcha, blocked, or an
   extra survey go to `external_completion_required` (never marked complete); validation, auth,
   rate limit, unavailable, file, form changed return to `reviewed` with a safe message and nothing sent;
   a timeout after sending, a 500, 502, 504 or any unexpected reply is `submission_uncertain`.
6. **Uncertain is never retried automatically.** The person says whether it arrived. "Did not arrive"
   allows one fresh attempt with a new idempotency key. A worker sweep turns an attempt left `sent` by
   a crash into uncertain after five minutes.
7. A provider rejecting the key (401) disables that credential immediately and records an alert event.

## Credentials

`/admin/ats` (administrators): add or rotate a key per provider and employer key, optional webhook
secret, revoke. Encrypted with the workspace data key, bound to exactly one employer, never returned to
a page or a log, never used for another employer. Lever also needs the attestation checkbox.

## Webhooks

`POST /api/ats/webhook/{provider}/{employer}` verifies an HMAC over timestamp and body with the stored
secret (5 minute window) and deduplicates by event id. This is the documented contract, tested with a
mock. Each provider's real signature scheme must be added to its adapter when an authorized account
exists; events do not yet change application state.

## External requirements still open

* An employer authorized Greenhouse Job Board API key (and a board to test on) to validate the real
  submit call, its success body, and the consent field encoding (`data_compliance[...]` is best effort).
* An employer Lever API key and written confirmation that the form has no hidden required questions.
* Written confirmation from Ashby or an employer on `applicationForm.submit` authorization and body, plus
  a sandbox. Until then Ashby stays read only and off.
* Provider webhook signing details.
No adapter has been exercised against a real employer submit endpoint. Only the public read of Greenhouse
was sanity checked; all submission behaviour is tested against a scripted fake.

## Known limitations

* Demographic (EEOC and survey) questions are voluntary and left to the employer site or answered by the
  person; Greenhouse `demographic_answers` encoding is not sent.
* Extra file uploads (cover letter) are unsupported and finish on the employer site.
* Greenhouse EU boards, custom career pages (`gh_jid` on a company domain), Workable, SmartRecruiters,
  iCIMS and Workday are not supported and always finish on the employer site.
* Greenhouse has no submission status endpoint, so an unclear result is resolved by the person.
* The employer's own confirmation email remains the source of truth for a success without an id.
