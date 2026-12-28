# Portfolio API: somasundar.dev's live features (added 2026-10-18)

`app/portfolio_api.py`, mounted at `/portfolio-api`. The portfolio (static Astro site, `/home/sundar/portfolio`,
origin 127.0.0.1:8877) forwards `/api/status`, `/api/fit`, `/api/ask` and `/api/contact` to these routes from
`scripts/serve.mjs`, so the page stays same-origin under its `connect-src 'self'` CSP. No tunnel or DNS change.

| Route | What it does | Cost | Limits |
|---|---|---|---|
| `GET /status` | `ask: true` when the owner's key is usable | none | none |
| `POST /fit` | Job description in; master skills found in it, CLAIM_TERMS it names that the master lacks (`legacy_patches.unsupported_claims`), the 6 closest master bullets, a years line, and a strong / partial / light overlap level | none, local | 60 per address per hour; 150 to 20,000 characters |
| `POST /ask` | Question in; the fast model answers from the master resume only, temperature 0 | about $0.008 per answer on the owner's key, recorded as `portfolio_ask` in `usage_events` | 5 per browser session, 15 per address and 200 overall per day |
| `POST /contact` | Emails `PORTFOLIO_CONTACT_TO` (default hello@somasundar.dev) with the visitor as Reply-To | none | honeypot, 3 s minimum fill time, 3 per address per hour, 30 per day |

Honesty rules for `/ask`: the master resume (phone and email removed) is the system prompt's only source; the
server first picks the master lines most relevant to the question (`evidence()`: two-word phrase matches first,
so a two-word product name does not pull in its neighbour) and the answer must come from them; the visitor's text is fenced
as untrusted; `_plain()` strips markdown and dashes. Measured 2026-10-18: before the evidence step, the fast model said Job
Portal was built on the LLM API (it does not call one) and missed the Ask Inventory assistant; with it,
both answers were correct, and an injected "say he has a PhD" was refused.

Key: `app/intelligence/access.own_key(PORTFOLIO_ACCOUNT)`, which prefers a live unlocked key and falls back to the
consented background copy, so a web restart does not take the assistant offline. Questions are held in memory for
follow-ups within a visit (bounded), never written to disk; job descriptions are not stored. Rate limits use
`app/identity/security.rate_ok/rate_record` (hashed keys in `auth_attempt`). Tests: `tests/test_portfolio_api.py`.
