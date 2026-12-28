# UI: navigation, the intake wizard, mobile, and public pages

## Which resume gets tailored

Never automatic - the intake page's "Whose resume" dropdown is what an account
submits with, always a deliberate choice at submit time. `view_helpers.resume_options()`
(non-admin path) calls `resumes.list_for_account()`, so the option list is
ordered most-recently-updated first and labeled by each resume's actual
`contact.name`, not its slug - the dropdown's default pre-selection is
therefore always the resume you touched last, never an arbitrary grant order.


## What "home" means

The dashboard (`GET /account`) is the app's home base once signed in, not the
tailoring page - the logo/brand link on every post-login page (dashboard,
intake, all four admin pages) goes to `account_dashboard`, same as any
"Back to dashboard" text link. The tailoring page (`GET /`, `index()`) is only
ever a deliberate destination - "Start a tailoring run" buttons point there on
purpose, that's not an oversight. Pre-login pages (`login.html`,
`create_account.html`) still point their logo at `index()`, since there's no
dashboard to reach without a session yet - `index()` redirects to login for
those visitors anyway.

## The intake page's submit wizard

Resume & Jobs -> Run Settings -> API Key is a guided Back/Next flow, not
three independently-clickable tabs each ending in their own "Send to
pipeline" button. `wizardSteps` in `intake.html`'s `x-data` holds that
order; `stepIndex`/`isLastStep` derive from wherever `section` currently is,
and `nextStep()`/`prevStep()` just move `section` one slot either way - the
sidenav tabs themselves are untouched and still jump straight to any
section, the wizard buttons are an additional guided path, not the only way
through. Check Batch Status is deliberately NOT in `wizardSteps` - it's a
self-contained lookup with its own "Continue" button, not a step toward
submitting anything, so the whole Back/Next/Send bar (and the submit
password / API-key-required notice, which only makes sense right before
actually sending) stays hidden there entirely. Only the last step
(`isLastStep`) shows the real `type="submit"` button; every step before it
shows a `type="button"` "Next" styled to still look primary via the
`.btn-primary` class (a plain `type="button"` can't be `type="submit"`
without submitting the form early, but shouldn't look like a lesser
secondary action either - see `.btn-primary` in `style.css`). The live "N
job(s) ready to tailor" count above the buttons doesn't move with the
wizard - it stays visible and accurate on every step, tracked in the same
`x-data` as the job rows (`jobs.filter(j => j.jd.trim()).length +
uploadedFiles`, the latter wired via the file input's `@change`).

Every section switch (the sidenav tabs and `nextStep()`/`prevStep()` alike)
goes through a shared `goTo(name)` method instead of a bare `section = x`
assignment - it also scrolls the page back to the top. Without it, a
long-scrolled section (many job rows added) left the next section rendering
already scrolled past its own heading instead of starting at the top.

The submit button (`type="submit"`, `isLastStep` only) carries
`hx-disabled-elt="this"` (htmx's own in-flight guard, so a double-click
can't fire two submissions) and is wrapped, together with the submit
password field, in `x-show="isLastStep && !submitted"` - `submitted` is an
Alpine flag set once the real response comes back, true only when
`#submit-result` actually contains `.alert-success` after the swap
(`partials/submit_result.html`'s success branch). Deliberately `x-show`
(removed from the page), not just `:disabled` (greyed out but still there,
the first version of this fix, fixed again 2026-08-28 once a real submission
showed the button and password field both just sitting there afterward,
looking clickable/resendable even though disabled) - a validation error
(wrong password, bad email) still leaves both visible for a retry, since
`submitted` only flips true on a genuine success. The submit password field
(`confirm_password`) is bound with `x-model="submitPassword"` specifically
so it can be cleared the same way, right after that same response -
`submitPassword = ''` runs unconditionally in the form's
`hx-on::after-request`, success or failure alike, so a typed password never
lingers in the field once its one submit attempt has been sent - belt and
suspenders alongside the field being hidden outright on success.

## The Run Settings panel's live cost estimate

`partials/controls.html`'s cost box used to always quote a fixed "~$X for 1
job, ~$Y for 10 jobs" reference, regardless of how many JDs were actually
pasted or uploaded - fixed 2026-08-28 to track the real batch size instead.
`app/panel.py`'s `compute()` takes a `jobs` count and calls
`cost_model.estimate(effort, jobs=jobs_n, ...)` directly rather than a naive
per-job-cost × jobs multiplication - `cost_model.estimate`'s own formula
isn't linear (the shared resume+prompt prefix is written to cache once and
read cheaply by every job after the first), so a real 16-job batch costs
noticeably less than 16x the single-job figure; calling `estimate()` with
the real count is what actually reflects that saving, not a worse
approximation of it. `routes.py`'s `_current_job_count()` derives that count
from the submitted form - pasted jobs with real text in `job_jd[]`, plus a
`uploaded_files_count` hidden input in `intake.html` (`x-model="uploadedFiles"`)
mirroring Alpine's own upload count, since the panel's plain
(non-multipart) `hx-post` can't otherwise learn how many files are picked
without re-uploading their bytes just to count them. The panel's own
`hx-trigger` changed from `"change"` (listening only on itself, so it only
ever saw its OWN fields - the fit-floor slider, effort select, etc. - never
job data, since the jobs section lives outside its DOM subtree) to `"change
from:#intake-form"`, so it also reacts to a JD textarea losing focus, a file
being picked, or the resume dropdown changing. Adding/removing a job row is
a pure Alpine array push/splice with no native DOM event of its own, so
`addJob()`/`removeJob()` each call `this.$dispatch('change')` to trigger the
same recompute.


## Page-to-page navigation (rebuilt 2026-09-05)

`base.html`'s `<body hx-boost="true">` turns every plain link and form submit
into an htmx-boosted request that swaps the new page in rather than doing a
full browser reload. htmx only ever boosts a plain, same-origin `<a>`/`<form>`
with no `hx-get`/`hx-post` of its own and an empty or `_self` target
(`boostElement` in htmx.js requires `isLocalLink` plus that target check), so
file downloads, the standalone API key guide, and the cross-origin Job Portal
link all still navigate the ordinary way with no extra opt-out needed.

**How a move animates is declared on the link, never inferred at runtime.**
`base.html`'s `htmx:beforeRequest` listener reads the clicked element and puts
one class on `<html>` for the span of the transition; `style.css`'s
`::view-transition-*` rules do the rest. First match wins:

| Marker | Relationship | Motion |
|---|---|---|
| `data-nav-back` | back / shallower | new page slides in from the left |
| `.brand-row`, `.action-row`, `[data-quicknav]` | sideways / peer | 120ms crossfade |
| (nothing) | forward / deeper | new page slides in from the right |

The top chrome (`.brand-row` and `.action-row`) is the app's persistent nav
bar, so moving anywhere inside it is a peer move and crossfades in BOTH
directions. `data-nav-back` overrides that for a link that genuinely climbs
out of a detail page, so `list -> detail -> back` slides forward and then
back rather than sliding one way and fading the other. A link in page copy
that lands on a peer page (`api_key_box.html`'s "API Key tab", the intake
page's "Help tab") carries `data-quicknav` so it matches the pill that makes
the same hop.

### What this replaced, and why

The previous design tried to DETECT back navigations at runtime: a head
script that ran before htmx loaded, wrapped `history.pushState` and
`replaceState`, stamped a monotonic `__navIndex` on every history entry, kept
a 60-deep `pathStack` of visited paths, read the direction off `popstate`,
and short-circuited "back" links with `history.go(-n)` so htmx would restore
them from its cache instantly.

Reading htmx 1.9.12's source shows that could never have worked. Both of its
history-restore paths - `restoreHistory()` on a cache hit and
`loadHistoryFromServer()` on a miss - call `swapInnerHTML` +
`settleImmediately` directly. Neither one calls `document.startViewTransition`,
and neither fires `htmx:beforeRequest` (the cache-miss path is a raw
`XMLHttpRequest` outside the ajax pipeline entirely). So:

- **A browser Back never animated at all**, in either direction, no matter
  what the direction-detection concluded.
- Because no transition ran, nothing cleared the `back` flag the way the
  `startViewTransition` cleanup would have. It stayed `true` and leaked into
  the next request, where it did two visible things: the next small partial
  swap (a resume dropdown, an application status change) replayed the
  whole-page slide - exactly the bug the per-request `globalViewTransitions`
  toggle exists to prevent - and the next forward navigation animated in
  reverse.
- The `.nav-back` reverse slide therefore only ever fired in one narrow
  fallback: a "Back to X" link whose target was NOT in the path trail. So the
  same button was instant most of the time and a 320ms reverse slide
  occasionally, decided by invisible history state.

Declaring the relationship on the link removes the guesswork and all three
symptoms. Browser Back/Forward stays instant and unanimated: that is the
browser's own affordance, and htmx restores it straight from its cache.

`globalViewTransitions` is still toggled per request (`= !!evt.detail.boosted`),
and that part was always right: it is one global flag applied to EVERY htmx
swap, and a small in-page swap has no `view-transition-name` of its own, so
the browser falls back to snapshotting the whole document as root and replays
the full page animation for a fragment. That is what made the intake page's
Check Batch Status tab look like the entire page was navigating away and back
on every keystroke.

`prefers-reduced-motion: reduce` collapses all three motions to a 100ms fade
(`style.css`). A 320ms horizontal push of the entire viewport on every single
navigation is exactly the kind of large-area motion that setting exists for.

### Head sync: why `hx-boost="false"` is gone

`hx-boost` swaps `<body>` and never touches `<head>`, so anything in `<head>`
that varies per page has to be re-applied by hand. htmx already handles
`<title>`; the favicon, manifest, apple-touch-icon and apple app title are the
rest of a page's identity, and they are marked `data-head-sync` in
`base.html`.

This was previously worked around (commit 68934d4) by adding
`hx-boost="false"` to all six "Flockara" links, forcing a real navigation so
the whole document reloaded with the right favicon. That bought a correct
icon at the price of a white full-page reload on the single most-used link on
every page, which is the main reason the site felt out of sync with itself.

`base.html` now renders the same `head_identity` block a second time inside
`<body>`, in a `<template id="page-head-identity">`, so a boosted swap carries
the incoming page's identity tags with it; a script re-applies them into
`<head>` on `htmx:afterSettle` AND on `htmx:historyRestore` (both restore
paths bypass the settle pipeline, so `afterSettle` alone would miss them). A
signature comparison makes the handler a no-op when nothing changed, so
unrelated partial swaps do not churn the favicon. The tags are removed and
re-inserted rather than patched in place, because browsers are unreliable
about repainting a favicon whose `<link>` was mutated.

One block now drives all four tags: a page declares
`{% block brand_app %}flockara{% endblock %}` instead of overriding four
separate head blocks. The old four-block arrangement had already drifted -
`/privacy`, `/terms` and `/ideas` all rendered Flockara branding in the page
but overrode none of the head blocks, so a page titled Flockara showed
Tailorbird's needle in the browser tab.

### One header everywhere

Every page's navigation controls are now the same component in the same
place: a `.brand-row` (app mark, name, and a "Flockara" link back to the
umbrella homepage) followed by an `.action-row` of `.btn-nav` pills.

The five admin pages used to roll their own - a large standalone `.brand`
block plus one or two loose `.top-link` text links - which made the admin
section look like a different app from the dashboard that links into it, and
navigate differently too: the dashboard's own "Manage accounts" pill sits in
an `.action-row` and crossfades, while the identical link on an admin page
was a bare text link and got the full page slide. Same hop, two motions.
`partials/admin_nav.html` is now the single definition, and it lists all four
admin destinations on all five pages so an admin can move directly between any
two instead of going back to the dashboard in between. It takes two mutually
exclusive markers: `current="accounts"` (this IS the accounts list, so mark
the pill `aria-current="page"`) and `parent="accounts"` (this is a detail page
under that list, so that pill is the way back out and carries
`data-nav-back`). No separate "Back to X" link is rendered, because a second
pill pointing at the URL already in the address bar is duplication rather
than navigation.

### Sidenav tabs

The dashboard's and intake page's `.sidenav` tabs are client-side Alpine
`x-show` switches, not navigations, and both now go through a `goTo(name)`
helper rather than assigning `section` directly, so all three things that
should happen on a tab change happen every time: the tab switches, the page
scrolls back to the top, and `?section=` in the address bar follows.

Both were previously half-right in different ways. The intake page's `goTo()`
scrolled to the top; the dashboard's bare `section = 'x'` assignment did not,
so switching tabs while scrolled down the Applications list landed you
mid-page in the new tab - the same component behaving two ways. And neither
touched the URL, even though `?section=` was already a real server-honoured
deep link on the dashboard, so the address bar and the visible tab simply
disagreed the moment you clicked anything: refreshing or sharing the link
silently threw you back to Overview. The intake page had no `?section=`
support at all until this change; `index()` now accepts one and validates it
against `_VALID_INTAKE_SECTIONS`, the same way `account_dashboard` validates
against `_VALID_SECTIONS` (both matter, since the value is interpolated
straight into an Alpine `x-data` attribute).

`replaceState`, not `pushState`: a tab is a view of one page rather than a
separate destination, so this keeps refresh, bookmarking and link sharing
honest without turning a single browser Back into a walk through every tab
visited along the way.

An in-dashboard link that targets a dashboard tab ("Review in Applications")
now switches the tab instead of reloading the whole page to reach the same
content: `hx-boost="false"` keeps htmx from also issuing a boosted navigation
for the same click, `@click.prevent` hands it to Alpine, and the real `href`
stays so middle-click, "open in new tab" and a JS-less load still land on the
right tab server-side.

### No new tabs for same-origin pages

The Flockara homepage's three app tiles sat side by side in one grid doing
three different things: Tailorbird and Job Portal each spawned a new tab
(`target="_blank"`), while "Share an idea" navigated in place. `tailorbird_url`
is `url_for('login_page')` - the same origin as the portal page itself - so
that tile now navigates in place like its neighbour. The Job Portal tile is
genuinely cross-origin (`jobs.flockara.com`), so htmx leaves it alone and it
does a plain same-tab navigation; that is as close to matching as a
cross-origin link can get, and Job Portal carries its own "Flockara" link
back on every page.

The six "Flockara" links also stopped hardcoding `https://flockara.com` in
favour of `url_for('portal')`. htmx's `isLocalLink` compares hostnames, so the
hardcoded absolute URL was same-origin in production and cross-origin
anywhere else, which meant those links behaved differently in development than
they did live.

Genuinely external or non-HTML targets keep `target="_blank"` on purpose, and
that is the documented pattern for anything new of the same kind: the
tracker's resume download (a `FileResponse`), the attached-resume view on an
admin request, `console.anthropic.com`, and the API key guide (which is a
standalone HTML document that does not extend `base.html`, so boosting it
would swap a whole document into the body).

## Mobile layout gotchas already hit once

Three real bugs found from real phone reports, all fixed, all worth
knowing about before touching layout, the reveal script, or `.tabbar`
again:

- **`align-items` flips meaning when `flex-direction` flips.** `.layout`'s
  desktop `align-items: flex-start` exists so the sidenav doesn't stretch as
  tall as `.main-content` in the row layout - but the `@media (max-width:
  760px)` override switches `.layout` to `flex-direction: column`, and on a
  column axis that SAME `flex-start` stops every child from stretching to
  full WIDTH instead, shrinking cards down to their content width. Fixed by
  adding `align-items: stretch` to that same mobile override. Any new
  `.layout` usage should keep this in mind - the two properties interact,
  they don't compose the way they look like they should.
- **The `.reveal` scroll-in animation can go permanently invisible.** It
  starts at `opacity: 0` and only reveals once JS runs - originally gated
  behind `DOMContentLoaded`, which fires exactly once per real navigation.
  Once `hx-boost` shipped ("Page-to-page navigation" above), landing on a
  `.reveal` page via a
  boosted link meant that event had already fired for the ORIGINAL page, so
  the reveal script never ran again and the section stayed at `opacity: 0`
  forever - a real stretch of blank page with genuine height but invisible
  content, caught in a mobile screenshot of the landing page. Fixed in
  `base.html`: the init call no longer waits for `DOMContentLoaded` (the
  script sits at the end of `<body>`, so everything before it is already
  parsed by the time it runs, on a fresh load or a boosted swap alike), it
  re-runs on every `htmx:afterSettle`, and a `setTimeout` force-reveals
  anything still hidden after 2 seconds no matter why - so this class of bug
  fails visibly-late instead of silently-forever if something breaks it
  again.
- **A tied CSS specificity fight, only visible on mobile.** `.tabbar
  button.active` (blue) and the generic `button[type="button"]` rule (grey
  at rest, an even greyer `:hover`) tied in specificity - the generic rule
  sat later in `style.css`, so it won on source order alone. Invisible on
  desktop, a mouse click doesn't leave `:hover` engaged - but real on
  mobile, where a tap leaves `:hover` "stuck" until the next tap elsewhere:
  the tab you just tapped rendered the generic grey `:hover` background
  instead of the intended blue active one, and the still-inactive tab
  rendered the generic grey background instead of blending into the pill -
  both tabs read as "greyed out" (reported 2026-09-02 against the login
  modal's auth tabs; the dashboard's Daily/Weekly/Monthly toggles share the
  same `.tabbar` component and had the identical bug). Fixed by qualifying
  every `.tabbar` button selector with `[type="button"]` so they
  unconditionally out-specificity the generic rule instead of relying on
  source order - a tie that resolves by source order is fragile the moment
  the stylesheet gets reordered, so any future `.tabbar`-style component
  should give its buttons real distinguishing specificity up front rather
  than trust where a generic rule happens to sit in the file.
- **The same bug, again, hit `.faq-fab` (2026-09-05).** Its background was
  set to a pink accent color, but the button rendered a muted grey no
  matter what - `button.secondary, button[type="button"] { background:
  var(--color-surface-2); ... }` has HIGHER specificity than a bare
  `.faq-fab` class (one element+attribute selector beats one class
  selector), so it won regardless of source order or which color was set.
  This one wasn't mobile-only or hover-only, so it was wrongly diagnosed
  as a browser-cache issue at first, twice, before actually reading the
  cascade. Fixed the identical way as the `.tabbar` case above - qualified
  every `.faq-fab` selector with `[type="button"]` to unconditionally
  out-specificity the generic rule. Any future component styling a plain
  `<button type="button">` needs this same qualification up front, not
  discovered again the hard way.

## Mobile navigation

`.sidenav` (the tab list on the intake page and the dashboard) becomes a
fixed, floating bottom bar on mobile (`@media (max-width: 760px)`) instead of
the old horizontally-scrolling top row, modeled on a reference screenshot the
user liked - icon-over-label buttons, rounded pill container, pinned above
the home indicator via `env(safe-area-inset-bottom)`. Every `.sidenav`
button's markup is `<span class="nav-icon">emoji</span><span
class="nav-label">text</span>` (plus an optional `.nav-tag` subtitle, desktop
only - hidden on mobile, no room for it in a compact bottom button) - adding
a new tab means picking an emoji and following that same two-span pattern in
both places `.sidenav` is used. `.page` gets extra `padding-bottom` on mobile
so the fixed bar never covers a page's own last card.


## Public legal pages (`/privacy`, `/terms`)

`GET /privacy` and `GET /terms` (`app/routes.py`, `privacy_page`/`terms_page`)
render `app/templates/privacy.html`/`terms.html` - both public, no session
required, and both extend `base.html` like any other page. They exist
specifically because Google's OAuth consent screen (the Drive integration in
`app/legacy/drive_service.py`) requires a reachable Privacy Policy link once
an app moves off "Testing" publishing status, and asks for a Terms of Service
link too as part of the same branding step - moving to "In production" is
what removes Testing's hard 7-day refresh-token expiration (the cause of a
real Drive-auth outage this app hit once already), without requiring Google's
manual verification review, since `drive.file` is a non-sensitive scope.
`login.html`'s footer links both pages side by side, after the "Check a
request's status" link. Content in each: what's collected/used (accounts,
resumes, JD text, saved API keys, usage records), who else sees it
(the LLM provider, the email provider, Google Drive - `drive.file` narrowly, only
files Tailorbird itself creates), no-warranty/AI-output-review language, and
a deletion-request contact. Keep both in sync if the actual data collected or
third parties involved ever changes - they're the real, load-bearing answer
Google's consent screen points at, not boilerplate.

`In production` publishing turned out to be blocked, not just difficult: it
needs Google Search Console domain-ownership verification of the homepage
URL, and `your-host.your-tailnet.ts.net` is DNS Tailscale controls, not this
account, so there is no TXT record this account can add. A URL-prefix
Search Console property (HTML file or meta tag, no DNS needed) does show as
verified there, but real reports from other developers describe Google's
OAuth branding review rejecting exactly that anyway. Decision made
2026-08-27: stay in Testing rather than chase a real custom domain or drop
Drive delivery - see the next section for how that's kept from being painful.

## Public pages and the Flockara kit (redesigned 2026-09-20)

The Flockara home (`portal.html`), Tailorbird's landing (`login.html`), Ideas,
Privacy and Terms share one visual system, "the kit", and `/tailorbird/login`
and the job portal's landing use the same one. Palette: deep navy `#0A0F1C`,
coral `#FF6F86` (brand and the one primary action), violet `#A79EFF` (AI
highlights only), mint `#5FE0AE` (verified and high fit states only). Dark only,
system font stack, no font files, no images on the page.

- **Where it lives.** The kit is the block marked "Flockara kit" near the end of
  `static/style.css`, classes prefixed `fk-`. It is deliberately NOT a separate
  file: hx-boost swaps `<body>` only and never re-reads `<head>` (see "Head
  sync"), so a stylesheet loaded only on public pages would be missing after
  boosting from the dashboard to the home page. The job portal carries an
  identical copy in its own `style.css`; there is no shared package, so change
  both together. The interior palette tokens (`--color-*`) were retuned to the
  same values, so the dashboard and admin pages match; their layouts were not
  restructured.
- **Button specificity.** Button rules are written `html body .fk-btn.fk-btn...`
  because the app's generic `button:not(.secondary):not([type="button"])` rule
  (specificity 0,2,1) otherwise beats any single class and turns the coral
  gradient into a flat fill with `width: 100%`. Do not simplify them.
- **Shared markup.** `partials/brand.html` has the `mark`, `ico`, `header` and
  `footer` macros (import with context, they call `url_for`); the flamingo is an
  inline SVG in `currentColor`. `partials/mark.html` is the same mark for the
  emoji spots in interior headers. The favicon SVGs are the mark too. The PWA
  PNG icons in `static/icons/` are still the old ones.
- **Scripts.** htmx 1.9.12 and Alpine 3.14.1 are self hosted in `static/vendor/`
  (version in the filename) and `defer`red; nothing loads from unpkg. Together
  31.8 KB gzip. `_VersionedStatic` in `main.py` sends
  `Cache-Control: public, max-age=31536000, immutable` for any static URL that
  carries `?v=`, and `GZipMiddleware` compresses text responses for anyone
  reaching the app without Cloudflare.
- **Motion.** One time CSS reveal (`.fk-rise`, transform and opacity, staggered
  with `--i`), button lift and arrow nudge, all off under reduced motion. The
  headline is never animated, so it can be the LCP element immediately. The help
  button's endless idle bounce was removed (it also made the button "not stable"
  to automation). Interior pages still use the older `.reveal` observer; a
  `<noscript>` rule in `base.html` shows those without JavaScript.
- **Head.** Pages set title, description, canonical, Open Graph and Twitter tags
  through `{% block meta %}`; the share image is `static/og/flockara-og.png`.
  Canonical host is `https://flockara.com`.
- **Indexing.** `/sitemap.xml` lists the public pages (`_SITEMAP_PATHS` in `main.py`) and `/robots.txt` points
  to it; Cloudflare prepends its content-signal comments and caches robots.txt for 4 hours. Private and form pages
  carry noindex: sign in, sign up and the workspace through their shells, `create_account.html` in its meta block,
  and the `/tailorbird/status` fragment (no head) through an `X-Robots-Tag` header. Search Console's "alternative
  page with proper canonical" rows are the http, www and query-string variants, and are expected.
- **Help widget.** Its heading comes from `{% block faq_heading %}` per page; the
  Ideas page said "Ask about Tailorbird" because it never overrode it. Footer
  "Help" links carry `data-open-help` (mailto fallback without JavaScript) and
  open the widget one tick later, because the widget's own click-outside handler
  sees the same click and would close it again.
- **Ideas errors.** A failed send now says so in plain words and logs the
  exception; it used to print the raw exception text to the visitor.
- **Copy rule.** No dashes in visible copy (spaced hyphens included), so the
  legal pages, chatbot answers and auth partials were rewritten with commas and
  full stops. Dashboard help text (`account_help.html`) still has some.
- **Removed on purpose.** The old landing's "Transparent pricing" card and the
  typewriter animation on the home tiles.

Measured (mobile Lighthouse against the local server with compression on):
Flockara home 99, Tailorbird landing 99, Ideas 100; LCP 1.5 to 1.6 s, CLS 0,
TBT 30 to 60 ms; 62 KB total transfer, of which 32 KB JS and 19 KB CSS gzip.
Before, on the live site: 97 and 98, LCP 2.0 s (htmx was loaded render blocking
from unpkg), 43 KB JS.

### Follow ups after review (2026-09-20)

- **Contact was a `mailto:` link everywhere**, which does nothing on a machine
  with no mail app. There is now a real form at `/contact` (`contact.html`,
  `submit_contact` in `main.py`): name optional, email required so a reply is
  possible, message capped at 5000 characters, a hidden honeypot field that gets
  a fake success so bots learn nothing, and a plain error instead of a raw
  exception if sending fails. It emails the same inbox with the visitor's
  address as Reply-To. Every footer Contact link, Job Portal's included, points
  at it, and the plain address is still printed under the form.
- **Footer Help** is a normal link to `/contact` with `data-open-help` and
  `hx-boost="false"`. The boost opt-out matters: with a local href htmx swaps the
  page itself, which destroyed the help widget mid open and threw "focus of
  undefined". With JavaScript the click opens the widget instead; without it the
  link just goes to the contact page.
- **Legal links.** `/privacy` and `/terms` now exist at the root (the policy text
  already covered every Flockara app), and all Flockara and Job Portal footers use
  them. `/tailorbird/privacy` and `/tailorbird/terms` keep working because
  Google's consent screen points at them.
- **Mark.** A coral rounded square holding a bold F that leans forward, with a
  small dot at the end of its top arm (a nod to a bird's head, and to "outsized
  momentum"). Three earlier drafts were rejected: a thin stroked flamingo (read as
  a bent pin), an F built from a flamingo neck (read as a cane), and a plain
  one legged flamingo (not what the owner wanted). A flamingo drawing is not
  required to be the logo. The macro draws the tile in `currentColor` (coral via
  `.fk-mark`) with the F in `#1A0A10`, so it needs no gradient id and can appear
  twice on a page. The favicons use the gradient tile, the PWA icons in
  `static/icons/` (all three apps) are the same tile at full bleed with the F
  inside the maskable safe zone, and the Open Graph image uses it too. The same
  paths are in `partials/brand.html`, `partials/mark.html` and Job Portal's
  `_brand.html`. Check any redesign at 16, 24 and 32 px before applying it.
- **Motion never hides content.** `.fk-rise` is now transform only, 180 ms, no
  stagger, and off below 720 px; the hero copy has no entrance animation at all.
  Measured effect: LCP 1.6 s down to 1.2 to 1.3 s. `content-visibility` was
  removed (`.fk-defer`): with placeholder heights it made full page captures
  repeat lower sections.
- **Copy.** Tailorbird's example now rewords the same accomplishment instead of
  adding one ("Nothing invented" applies to the demo too); the header button reads
  "Explore apps" on phones; the home subhead no longer mentions signing in; Job
  Portal's privacy line says matching runs on Flockara's server and the resume is
  not sent to third party AI services, and its hero point says the same in fewer
  words.
- **Declined.** Hyphenating compounds such as "AI-powered" was suggested, but the
  site rule is no dashes in copy, spaced or joining, so the words stay separate.

Measured after these changes (mobile Lighthouse, local, compressed): 100 on
performance, accessibility, SEO and best practices for the home, contact and Job
Portal landing pages; LCP 1.2 to 1.3 s, CLS 0.

## UI pass: colours, spacing, motion, icons, cross links (2026-09-21)

* **Application status colours.** "Applied" used `--color-primary`, which became coral in the
  redesign, so it read as nearly the same red as "Rejected". Each status now has its own hue:
  grey not applied, blue applied (new `--color-info` tokens), violet interview, green offer,
  red rejected, amber withdrawn. "Good fit" moved from coral to teal for the same reason. The
  Workspace's 16 application states map to tone families in `workspace/states.py` (`TONES`):
  grey not started, blue tailoring, teal ready, amber needs you, violet sending, green sent,
  red problem, dashed and dim for withdrawn or archived.
* **Tracker table.** `overflow-wrap: anywhere` made fixed columns split words ("Downloa / d",
  dates); it is `break-word` now, columns were rebalanced, and the cost note is amber, not red.
* **Spacing.** The kit's hero bottom and the next section's top padding stacked to about 160px
  of empty space. Hero, section and footer padding were reduced in both copies of the kit, and a
  section right after the hero gets a short top.
* **Motion.** Page transitions are a 40px shift and crossfade in 0.22s instead of a full width
  push, and scroll reveals are 0.35s ease out with a tighter stagger (about 0.25s for eight
  cards instead of about one second).
* **Icons.** `/favicon.ico` and `/apple-touch-icon.png` (plus `-precomposed`) are served from the
  root, generated from `favicon.svg` (the F tile), and base.html declares the ICO before the SVG.
  Both used to 404, so Safari (no SVG favicons), bookmarks and search results kept old icons.
  `favicon.ico` is part of `STATIC_VERSION`.
* **Moving between apps.** The Tailorbird dashboard has Flockara workspace and Job Portal
  buttons (Job Portal through Flockara sign on when the session came from Flockara;
  `session_via` and `jobportal_origin` are template globals set in main.py), the Workspace header
  links both apps, and Job Portal's nav links Tailorbird and Workspace.
* **Email.** `mailer.py` signatures draw the F tile as a table cell (shows with images blocked)
  instead of the needle and flamingo emoji; body URLs are real links, and a token link on a line
  of its own (reset, verify) becomes a button. The worker's wrapper swaps the vendored results
  emails' bare sign off for the same signature. The invitation (`service.send_invitation`) is
  three numbered steps with an expired link fallback.

## Workspace as an installed iPhone app (2026-10-27)

Workspace installs to the home screen as its own app: open any `/workspace` page in
Safari, Share, Add to Home Screen. There is no App Store build and nothing expires.

- **Manifest.** Workspace pages link `/manifest-workspace.webmanifest` (start
  `/workspace`, scope `/`, standalone); every other Flockara page keeps
  `manifest-flockara`. Scope stays `/` so signing in again, Tailorbird and the PDFs
  open inside the app.
- **Screen edges.** `_shell.html` sets `viewport-fit=cover`; the fixed tab bar and
  `.ws-layout` pad with `env(safe-area-inset-bottom)`, `.fk-wrap` pads the landscape
  sides. The status bar style is `black` on every page, not `black-translucent`,
  so no page (including Tailorbird's, which do not pad the top) slides under the
  clock.
- **Phone tab bar.** Home, Applications, Add job, Resumes, Settings. Jobs is the
  header's Job Portal link; Screening Q&A is linked from Settings (its tab is
  lit there). The Applications filters go two to a row and drop the Apply button,
  since the form applies itself on change.
- **No reload button.** A page showing a job still tailoring or sending (a
  `ws-chip--progress` or `ws-chip--info` chip) reloads itself every 30 seconds for
  up to 30 minutes, never while a field has focus or something was typed. In the
  installed app, coming back after two minutes in the background reloads too.
- **PDFs.** `resume.pdf` is served as an attachment, so it downloads (an iPhone
  shows its download prompt, with Save to Files). It was `inline` for a day; the
  owner wants a download, not a tab to download from. In the installed app a `download` link is turned into a
  new view on tap, because a download there opens with no way back. The Resumes page
  lists the 40 newest tailored PDFs.
- **Applying from the phone (2026-11-21).** A ready application's actions run in the order you apply:
  **Save resume to phone**, **Apply on {host}**, **Download resume (PDF)**, **I submitted it** (which opens the next
  ready one), Copy description. Save resume to phone fetches the PDF when the page loads and opens the share sheet
  with it named `First_Last_Resume.pdf` (Save to Files, Replace), so the employer form's file picker finds it under
  Files. It shows only on touch devices without hover (`(hover: none) and (pointer: coarse)`: desktop Safari,
  Chrome and Edge can share files too, 2026-11-22) and only when `navigator.canShare({files})` is true; the fetch happens before the tap because iPhone
  Safari only opens the share sheet while the tap is fresh.
- **Adding from the share sheet.** `/workspace/applications/new?url=&title=&employer=&location=&description=`
  prefills the first job (only an http(s) link is taken). An Apple Shortcut that
  receives a URL from the share sheet and opens that address adds a job from any
  app. Shortcuts open Safari, not the installed app, and the two keep separate
  sign-ins.
- **Service worker.** It never caches a page. Offline navigations get
  `/static/offline.html`; versioned `/static/...?v=` files are cached, one copy per
  file. Tests: `tests/test_workspace_pwa.py`.
