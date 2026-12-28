# The help chatbot (`app/faq_bot.py`)

## The "ask about Tailorbird" chatbot (app/faq_bot.py, added 2026-08-30)

A rule-based FAQ matcher, deliberately NOT an LLM - it never calls the model or
any paid API, so there is zero ongoing cost and, just as importantly, zero
risk of it hallucinating a plausible-sounding wrong answer about billing or
data handling. Every answer is a real, pre-written string about actual app
behavior; the matcher's only job is picking which one, if any, fits the
question asked.

`KNOWLEDGE_BASE` is a list of entries (category, several real phrasings of
the same question, one answer) covering the corners of the app users
actually ask about: a "Getting started" overview (what the app does, how to
sign up, that there's no subscription fee - added after real testing showed
"how does it work" had no match at all, a genuine gap in the first pass),
resume selection, upload naming, duplicate detection (exact and fuzzy),
fit-floor rejections, the two success-rate stats, tracker search/filter/
export, needs-attention, billing basis (estimated vs actual, the per-job
denominator), cover letter/interview prep billing (own key only, no admin
bypass), batch vs instant, effort level, fit floor as a cost gate not a
quality dial, password reset, session timeout, profile editing, Drive
delivery fallback, and the chatbot's own zero-cost nature (a real
anticipated question, given the feature's own selling point). Built from a
first pass over every `##`/`###` section of this documentation, so it's
grounded in
the same real behavior documented here, not a fresh guess.

Matching is word-overlap (Jaccard) similarity, the same underlying
technique as `app/jd_similarity.py`'s near-duplicate JD detection, but
re-tuned for much shorter text - a typical question is 5-15 words, not a
multi-paragraph JD, so neither that module's 200-character minimum length
nor its 0.90 threshold transfer as-is. Real testing against plausible
questions found the naive version (score on every word) kept matching the
wrong entry - "why is my job marked as duplicate" pulled toward an
unrelated entry because both happened to share "why"/"is"/"my"/"job" - a
short question's common words dominate the overlap count and drown out the
two or three words that actually carry the topic. Fixed with a stopword
list filtered out before scoring; thresholds are 0.40 (confident, answered
plainly) and 0.20 (weak, answered but visibly hedged as "not fully sure
this is what you meant"). Below 0.20, it says plainly that it doesn't know
rather than guessing - matches this app's standing anti-fabrication ethos
(see `billing.md`) rather than being a UX nicety.

`GET /help/ask` (`app/routes.py`, deliberately on the PUBLIC router, not
`account_routes.py`) takes a `question` query param and re-renders
`partials/faq_answer.html` - no DB write, no session check at all, since
answers never touch account-specific data and the widget below needs to
work for a visitor who hasn't signed in yet.

A floating chat bubble (`.faq-fab`/`.faq-panel`, `app/templates/base.html`)
shows in the bottom-right corner on every single page, pre-login and
post-login alike - added after real user feedback that the original
placement (a box embedded only in the signed-in Help tab) wasn't
discoverable and didn't match the "chat bubble" mental model expected.
Lives in `base.html` itself (one definition, not duplicated per page) as a
direct sibling of `.page`, so it's outside the section any given template
renders into `{% block content %}` - a plain Alpine `x-data="{ open: false
}"` toggle, no server round trip to open/close it. Since `hx-boost`'s body
swap replaces everything inside `<body>` on every boosted navigation (see
"Page-to-page navigation" in `ui.md`), the widget is redrawn fresh - closed -
on each new page, and Alpine's own MutationObserver re-initializes it
automatically with no extra JS needed. The Help tab itself
(`partials/account_help.html`) no longer embeds its own copy of the ask
box - now just a one-line pointer to the floating bubble, since having the
identical control live in two places on the same page would be redundant,
not extra-helpful. On mobile, `.faq-fab`/`.faq-panel` sit above the fixed
bottom sidenav bar (same reasoning, and the same `.page`-bottom-padding
value, as the sidenav's own mobile fix in `ui.md`) rather than overlapping it.

**Real bug hit shipping this**: a tab that was already open (or had been
navigating in-app) before this feature's CSS landed showed the widget
unstyled at the literal bottom-left of the page, scrolling away with the
rest of the content instead of floating - looked exactly like a wrong
`position` value, but the server was already confirmed serving the correct
`position: fixed; right: ...` rule the whole time. Root cause: `hx-boost`
(see "Page-to-page navigation" in `ui.md`) swaps only `<body>` on every in-app
click, so `<head>`'s `<link rel="stylesheet">` is fetched exactly once per
tab and never re-requested again for that tab's lifetime, no matter how
many server restarts happen later - any tab open since before a CSS change
keeps rendering with the stylesheet from before that change. Fixed by
appending `?v=<style.css's own mtime>` to the stylesheet link
(`STATIC_VERSION`, computed once in `app/routes.py` and imported into
`admin_routes.py`/`account_routes.py` since each keeps its own
`Jinja2Templates` instance) - this doesn't fix an already-open tab (only a
genuine reload does, since hx-boost still won't touch `<head>` either way),
but guarantees any FRESH page load always gets the current CSS instead of
whatever a browser's own heuristic caching happened to keep around.

**The same gap existed for the default favicon (found 2026-09-05)**:
`base.html`'s `{% block favicon %}` default (used on every page that
doesn't override it, i.e. every Tailorbird page - `portal.html`'s own
override already had this) served `/static/favicon.svg` with no `?v=`
at all, so editing that file would have had no reliable way to actually
reach a browser that had ever loaded a Tailorbird page before. Fixed to
match the pattern already used everywhere else:
`?v={{ static_version }}`. Caught while making an unrelated, modest
favicon change (font-size 24 -> 28 within both favicon SVGs' 32x32
viewBox, a bit more fill without risking clipping) - a change this
environment cannot actually preview, since color-emoji `<text>` glyphs
render as an empty "tofu" box under this server's own `cairosvg` (no
color-emoji font installed here), real browsers being the only accurate
way to check it.

The widget's icon was originally 🙋 (a deliberate choice over an earlier
💬/❓), then briefly the literal Flockara flamingo (🦩) once the bot started
answering Job Portal questions too, then a proper speech-bubble SVG on the
Flockara pink accent (see "Mobile layout gotchas" in `ui.md` for the two real
bugs hit shipping that last change) once the flamingo swap read as a stray
bird icon rather than a chat control. Beyond the free-text box, a "Browse topics" button
drills down through `app/faq_bot.py`'s own categories without going through
the fuzzy matcher at all: `GET /help/topics` (no `category`) lists
categories as chips, `GET /help/topics?category=X` lists that category's
questions, `GET /help/entry/{id}` shows one exact answer by a stable id -
deterministic on purpose, so a question you deliberately clicked always
shows exactly that answer, never a fuzzy near-miss. Each entry's `id` is
derived once at import time from its category plus its own first phrase
(`app/faq_bot.py`'s own `_slugify`), not hand-typed, with an assertion that
fails loudly on startup if two entries ever collide - avoids ~30 ids
drifting out of sync as entries get added or reworded by hand.

The topic list itself differs signed-in vs not: `categories(signed_in=...)`
trims to `PRE_LOGIN_CATEGORIES` (Getting started, Billing, Account & login,
This chatbot) for a visitor who hasn't signed in yet, since categories like
the tracker, cover letters, or batch settings only make sense once you've
actually started using the app - `help_topics`/`help_ask` both check
`auth.get_session(request)` (without requiring one) purely to decide which
list to show, same "public but session-aware" pattern as the rest of this
route.

"Still need help?" (a small, tucked-away link, not front-and-center - the
bot's free answers are meant to be tried first) reveals your real contact
email (`owner@example.com`, the same address already used on
`privacy.html`/`terms.html`/`login.html`, for consistency) plus a short
contact form. `POST /help/contact` (`app/routes.py`) sends the message via
`app/mailer.py`'s `send()`, extended with an optional `reply_to` param so
replying in your own mail client goes straight to the visitor, not the
app's own SMTP sender - deliberately NOT a new database table or admin
page (a real, larger feature that would need its own schema, route, and
template): the email itself, landing in a real inbox, IS the ticket, same
as every other transactional email this app already sends.

**Real bug hit shipping this**: a genuinely empty `message` field submitted
as `message=` (no characters at all) crashed with a raw FastAPI 422 -
`Form(...)` (required) treats a truly-empty form field as missing entirely,
not as an empty string, so my own friendly "please include a message"
validation code never even ran. Same bug CLASS already documented
in `DEVELOPMENT.md`'s style rules: a non-2xx response doesn't get swapped into the
target by htmx, so this would have silently done nothing for a real user
who clicked Send with an empty box. Fixed by switching `email`/`message` to
`Form("")` (optional at the FastAPI layer) with the actual required-ness
enforced by this route's own explicit check instead - the same pattern
`account_profile_update` already uses for its own optional-but-validated
`email` field.

**A second, related bug caught by ultrareview, fixed the same day**: the
form's `hx-on::after-request="if (event.detail.successful) this.reset()"`
cleared the typed email AND message on every response, not just success -
`event.detail.successful` is true for any 2xx, and `help_contact` returns
200 for its error branches too (on purpose, per the non-2xx-doesn't-swap
rule above), so a rejected email or an SMTP hiccup showed the error while
silently wiping the message the visitor would otherwise want to copy
elsewhere or fix and resend. Concretely: HTML5's own `type="email"` is
looser than the server's real `_EMAIL_RE` check - `sundar@gmail` (missing
the `.com`) passes the browser's validation but fails the server's, so
this was a real, easy-to-hit case, not just a theoretical one. Fixed by
checking the swapped response body for the success alert specifically
(`event.detail.xhr.responseText.includes('alert-success')`) instead of the
HTTP status alone - the same idiom the intake page's own submit button
already uses for its `submitted` flag.

### The chatbot now also answers about Job Portal (added 2026-09-05)

The widget renders on every page including `portal.html` (the Flockara
umbrella homepage, `flockara.com/`), which represents both Tailorbird and
Job Portal - but until now every entry in `KNOWLEDGE_BASE` was Tailorbird-
specific, so a question about Job Portal asked right there on the homepage
got an honest "not sure" instead of a real answer. A new "Job Portal"
category (what it does, self-serve signup, refresh being admin-only,
search/export) covers the same real behavior documented in job-scrape's
own `DEVELOPMENT.md`, plus a "what is flockara" entry in "Getting started"
explaining the umbrella relationship between the two apps. "Job Portal" is
also added to `PRE_LOGIN_CATEGORIES` so it's browsable from the homepage
without an account. Job Portal itself deliberately does NOT get its own
copy of this bot - see that project's own `DEVELOPMENT.md` for why a plain
static Help page was built there instead.


## Workspace era answers (2026-09-21)

Rewritten because they had become wrong: sign up (one Flockara account at flockara.com/signup,
admin approval per product), the Job Portal account path, password reset (Flockara vs older
Tailorbird logins), and "what is Flockara" (it said the apps had separate sign ins). New
"Flockara workspace" category: what the workspace is, sending jobs from Job Portal (single and
bulk), avoiding duplicate applications and the Job Portal badges, whether it applies for you
(never without review), Screening Q&A, and switching between apps. New Job Portal answers: the
US work authorization filter and F-1 OPT preset, and keyword syntax (whole words, quotes, OR).
The category is shown before sign in. The Tailorbird Help tab has a matching "Job Portal and the
Flockara workspace" section.
