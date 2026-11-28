# Browser assisted apply (Phase 4)

For employers Flockara cannot submit to directly, an optional Chrome extension fills the employer's own
page with what the person prepared and reviewed in Flockara. Direct submission (Phase 3) and this are
separate: the person always presses the employer's Submit button here, and tells Flockara what happened.
Flag: `browser_assist` (`off | internal | pct:N | on`). Rollback: flag off, remove the extension;
`scripts/rollback_assist.sql` drops the data. Extension source and test notes: `extension/README.md`.

## Flow

1. The application is `reviewed` (or `external_completion_required`). On its page: Apply on the employer
   site, Continue on the employer site (optionally naming the employer's real page address).
2. `assist.start` mints a token (an hour from last use, at most four hours since 1.0) bound to that one application and to the hosts allowed for it: the
   job's own host, the ATS's application hosts, and the one address the person typed. Only its SHA-256 is stored.
   Starting again ends the earlier session.
3. The Flockara page hands the session to the extension with `chrome.runtime.sendMessage(extensionId, ...)`
   (allowed only for `https://flockara.com`). No extension answering means the session is ended at once and the
   application package page is offered.
4. On the employer page the person presses the toolbar button. The background worker checks the page host
   against the session, asks for that one site's permission if needed, fetches `GET /api/assist/package`, and injects
   the matcher and content script. The token stays in the worker.
5. The script fills only high or medium confidence matches, marks them, lists the rest, attaches the resume when the
   file input allows it (otherwise a Download link), and reports counts. The person checks the page and presses the
   employer's own Submit.
6. "Check for a confirmation" reports a confirmation only when the page text and a known provider's address agree;
   a URL change alone is never enough. Even then Flockara only adds a timeline note and asks the person to confirm.

## API (Bearer token, JSON, CORS only for `FLOCKARA_EXTENSION_IDS`)

`GET /api/assist/package?host=`, `GET /api/assist/resume?host=`, `POST /api/assist/report?host=`. Every call
rechecks: token live and unrevoked, person active with Tailorbird access, application still ready, host allowed, rate
(300 per IP per hour). Reports accept a fixed set of kinds and keep only keys, confidence buckets and counts.

## Matching

Score 4 a correction the person saved for this host and question, 3 autocomplete or input type or a label that is
the whole expected phrase, 2 a phrase inside a longer label, 1 name or placeholder only. 3 and 4 are high, 2 is
medium (filled and flagged), 1 is left empty. A field that fits two answers equally, or an answer that fits two fields
equally, is not filled: the person picks, and the choice is saved for that host and normalised question as a hash.
Stable and role specific answers fill; review-required answers (salary, dates) are offered as one press suggestions.
Sensitive answers are never included in the package.

## Failure handling

Prepared resume and answers always stay in Flockara, so any failure is recoverable. Permission denied: still works on
the current page via `activeTab`. Permission revoked: reported. Expired or revoked token: the panel says so and nothing is
filled. Extension updated or browser closed: the in-memory session is gone, start again from Flockara. Cross-origin iframe:
announced, and a second toolbar press asks permission for that form's origin. Login required, captcha, unsupported site:
the package page. Site changed: fields it cannot match are listed, never guessed. Multi-step forms: press "Fill this step
again" on each step.

## Verified

Server: `tests/test_assist.py` (33). Page script: `extension/test/run_content_tests.py` (75 checks in a real browser).
Whole flow with the real unpacked extension, a local Flockara and a local employer page: 15 checks, including token
handoff, package fetch, fill, real PDF attach, refusal on a different host, revoked session, and confirmation only by the
person.

## Not verified / limits

* Chrome only (Manifest V3). Firefox and Safari are not built.
* The toolbar click in the automated run was driven by calling the same handler, because automation cannot click the
  browser toolbar or accept the permission prompt; the real permission prompt and `activeTab` grant were not exercised.
* Not published: needs a Chrome Web Store developer account and review. Until then it is loaded unpacked.
* Closed shadow roots, cross-origin iframes without permission, custom widgets that are not real inputs, and file inputs a
  site blocks cannot be filled; they fall back to the package page.
* Radios and checkboxes are left to the person on purpose.
* Employer pages that redirect to another host need that host named on the start form.

## Version 1.0: any site, updatable without a release (2026-09-21)

Rebuilt to work on any application page and to keep working for a year or two without a store update.

**Research first.** Real application forms were loaded read-only from Greenhouse, Lever, Ashby and Workable job
postings in Job Portal (no filling or submitting on real sites; a live fill trial was stopped at the permission layer's
request and replaced by local replicas). What they actually use: Greenhouse renders most questions as react-select
dropdowns (`role=combobox`) with an `aria-hidden` twin input and the label rendered twice; its dropdowns open only on
mouseup; companies embed its form in a cross-origin iframe; Lever uses radio groups labelled only "Yes"/"No" with the
question in a sibling block and a "✱" marker; Ashby uses statement checkboxes ("I am authorized to work...") and
search-as-you-type location boxes; Workable phone fields carry a country list inside the label; cookie banners add
checkboxes to every page. SmartRecruiters blocks headless browsers (DataDome) and iCIMS and Workday need an applicant
account, so those were not captured. Sanitized captures live in `extension/test/fixtures/real/`.

**Engine (`matcher.js`).** Builds questions from standards, not site lists: `aria-labelledby`, `label[for]`, wrapping
labels, fieldset legends, `role=group/radiogroup`, then the nearest question-sized container. Radios become one
question per group; a checkbox is a question only when it stands alone. Kinds: text, email, tel, url, number, date,
textarea, select, combobox (react-select, Downshift, MUI, Workday listbox buttons), radio, checkbox, file. Skips:
passwords, captchas, payment, honeypots (`hp_`, off-screen), `aria-hidden` twins, consent boxes, cookie banners,
multi-choice checkbox groups, and sensitive questions. Fills: native setter plus input/change and focus events;
dropdowns are pressed open with the full pointer sequence, the option that means the answer is chosen (exact, yes/no
polarity, country aliases with dial codes stripped, or a single containing match), and the choice is confirmed by
seeing its text appear. Never overwrites a value, never truncates to a `maxlength`, never guesses between equal fits.
`activate()` is the only function that presses anything, and `allowed()` refuses submit buttons, links and anything
that is not a radio, a checkbox, an option or a dropdown trigger (`tests/test_assist.py` enforces this).

**Rules as data (`extension/rules.json`).** Every wording pattern, alias, skip list, question container and
confirmation detector. The extension ships a copy; `GET /api/assist/config` serves the repo's copy (public, re-read when
the file changes); the worker caches it for six hours and falls back to the shipped copy. Chrome Web Store policy
allows remote data, not remote code: rules are compiled as regular expressions and nothing else. To teach every
installed extension a new phrasing, edit `rules.json` on the server. Inverted questions ("eligible to work without the
need for sponsorship") are excluded on purpose: both answers are left to the person.

**Page script (`content.js`).** Attaches the resume first (many forms parse it and fill fields), then re-reads the
page; closed shadow root panel whose buttons ignore untrusted clicks; minimize and move; a MutationObserver offers to
fill new questions on the next step; "Send this page's questions to Flockara" (opt in, wording and field kinds only,
emails and phone numbers stripped server side); a clear message after an extension update ("reload this page").

**Worker (`background.js`).** Talks only to the first host permission (flockara.com); exact sender origin check for
hand-overs (`https://flockara.com`, `https://www.flockara.com`); timeouts, one retry, `redirect: 'error'`, the
`X-Flockara-Extension` version header; injects into all frames it may; asks Chrome's permission for an embedded form's
origin synchronously inside the click (the prompt needs the user gesture); honours the server's `disabled` switch and
`min_version`.

**Server additions.** Sessions last an hour from their last use, at most four hours (`expires_in` in every package).
`POST /api/assist/hosts` adds the current page to the application after the person presses "Use this page" (web hosts
only, eight per session). Profile mode: `/workspace/extension` connects a browser (`assist_device`, 30 days, revocable,
hashed token); `GET /api/assist/profile` returns stable answers only (no review-required, role or sensitive answers, no
resume); reports go to `assist_profile_event`. `page_outline` reports keep question wording, never values.

**Server fields (2026-09-24).** When Flockara has read the employer's own form from their public board API, the
package carries that form's exact field ids as `server_fields`, and the page script fills by id instead of by reading
the page. A server field is used only when its id matches the element's `id` or `name` and its label matches the
wording the page shows, and only on the board host that published the form: a redirect to a different career site
falls back to ordinary label matching. The server withholds voluntary, consent, demographic and file fields, and the
page script's own sensitive list still wins over anything the package asks for, so a pinned age or demographic
question is refused anyway. Reports name these fields by an opaque `employer_field_<hash>` key, never by value.

**Tests.** `tests/test_assist.py` (33) and `tests/test_assist_anywhere.py` (17); `extension/test/run_content_tests.py`
(75: edge cases, widget replicas in `fixtures/widgets.html`, `fixtures/server_fields.html` for the server field path,
the real captures, engine units); `scripts/e2e/run_ext.py`
with `run_ext_stack.sh` (24, the real unpacked extension end to end, including "Use this page", profile mode and the
replica widgets). The panel is read and pressed through DevTools there, because a closed shadow root is invisible to
normal automation.

**Publishing.** `python3 extension/build.py` builds the store zip (no development key, checks icons and origins);
`extension/store/LISTING.md` has every dashboard field, justification and privacy answer; `extension/store/shoot.py`
regenerates the screenshot and promo tile.

**Not verified.** Real SmartRecruiters, iCIMS and Workday forms (bot protection or an applicant account needed); the
real permission prompt and `activeTab` grant (automation cannot press the toolbar); Chrome on a real desktop with GPU
compositing (all runs were headless).

## Version 1.0.1: more real questions, trap fields, form structure capture (2026-10-01)

**Research.** 237 public application forms were read (145 Greenhouse through the public Job Board API, 56 Lever apply
pages, 36 Ashby pages rendered in a browser), 3,358 question records. Tooling, raw evidence and `FINDINGS.md` live in
`/home/sundar/career-central/research/ats/`. Nothing was filled or submitted. The questions most forms ask that the
extension did not know: on-site or hybrid willingness (19% of forms), previously employed here (17%), Twitter/X (15%),
relatives at the company (8%), plus postal code, background check willingness, government employment, "is the posted
salary range acceptable" and certifications. Matched questions went from 1,432 to 1,601 of 3,311; the skipped
(sensitive) count did not change.

**New keys** (rules.json, `app/ats/mapping.py`, `app/workspace/screening.py`): `twitter`, `postal_code`,
`certifications`, `background_check_willing`, `government_employment` are stable; `previously_employed_here`,
`relatives_at_company`, `onsite_hybrid_willing`, `salary_range_ok` are review required. Existing keys were tightened
from wrong matches seen in the real data ("Total Years of Relevant Experience" was a project question, "Major Accounts"
was field of study, a TN visa question was a start date, a government work program question was work authorization, a
yes/no salary range question was a salary figure). A relatives question whose definition mentions sexual partners is
skipped by the extension's sensitive list even though the server mapping would name it; the extension's list wins.

**Workday trap field.** Workday's sign in step carries `<input data-automation-id="beecatcher" name="website">` labelled
"Enter website. This input is for robots only, do not enter if you're human." Version 1.0 offered it as a choice for
Portfolio. Now `beecatcher` is a skipped attribute and `skip.honeypot_labels` skips any field whose label says it is
for robots, reported as `protected`, never filled and never offered.

**Workday, iCIMS and the rest.** Workday postings open a dialog (autofill with resume, apply manually, use my last
application) and then require an applicant account at step 1 of 6 or 7 (seen on two tenants); iCIMS needs an account;
SmartRecruiters blocks automated browsers; Jobvite, SuccessFactors, Taleo, UKG and ADP had no postings to inspect. No
selectors were guessed for any of them. Instead, "Send this page's questions to Flockara" now records the form's
structure from the person's own real use: label, kind, option texts (up to 25), tag, input type, role, how the label
was found, Workday `data-automation-id`, field name, and the page path (query string and fragment dropped server side),
heading, frame count and shadow roots. The person's own details (name, contact, links, employer, title, salary) are
scrubbed in the page before sending and emails and phone numbers again on the server. `scripts/export_captures.py`
(`--host`, `--since`, `--json`) prints the captures read-only so they can be turned into rules.

**Tests.** `extension/test/phrasings.json` holds 160 real phrasings, each with its source URL, provider and expected
outcome (a key, nothing, or skip). `extension/test/label_harness.js` runs the shipped matcher.js and rules.json in Node
and `tests/test_extension_phrasings.py` checks every phrasing. The browser suite (82) adds the real trap markup
(`fixtures/workday_trap.html`), a review step (`fixtures/review_step.html`) and capture checks (no personal details,
option texts, structure, page facts).

**Not verified.** Real Workday and iCIMS question steps (waiting on captures), combined work authorization questions
whose options mix citizenship, OPT and sponsorship (left to the person).

## Version 1.0.2: tested on 32 live application forms (2026-10-01)

**Method.** `career-central/research/ats/phase4_live.py` opens open US engineering postings from Job Portal (8 per
provider: Greenhouse, Lever, Ashby, Workable) in Firefox, injects the shipped matcher.js and rules.json into every
frame, and runs the same collect, match and fill steps as content.js with obviously fake answers. Every request that
is not GET, HEAD or OPTIONS is aborted, except Ashby's read-only GraphQL queries that load the form (never a
mutation). Nothing is submitted, no file is attached, and every page's address was unchanged afterwards.

**Result of the final run** (before the last three fixes, which were then checked live one by one). 1,020 questions read on 31 forms (one Ashby posting showed no form), 266 answers filled,
7 not filled. Of those 7: 3 were right to refuse ("LinkedIn" fits both "Job board" and "Social media"; a salary
dropdown of ranges; an export control "U.S. persons" question, now excluded from work authorization), 3 are fixed
(below) and 1 is a known limit (Workable's MM/DD/YYYY box). Per provider: Greenhouse 84 filled, Lever 90, Ashby 39,
Workable 53. Raw results: `career-central/research/ats/phase4/`.

**Fixed from what the live forms did** (each has a replica in `extension/test/fixtures/live_widgets.html` or
`lever_location.html`, checks L1 to L9):
* Phone and money fields that reformat what is typed ("(555) 010-0199", "120,000") counted as failures and told the
  person to fill them; the same digits now count as filled.
* Greenhouse's phone "Country" shows only "+ 1" once chosen, so the choice was made and then reported as failed; the
  dial code newly shown after the press now confirms it. A country list with a dial code ("united states +1") is also
  confirmed when the widget shows the name alone.
* City lists with several places of the same name (six "San Francisco" on Greenhouse, two on Ashby): the one whose
  state or country is the person's own is chosen, flagged for checking; otherwise it is left.
* Lever's location box (its `/js/retrieveLocations.js`): searches on keydown, keeps a place only when a result is
  pressed, and empties itself when left with results showing. The engine now types, sends one keydown with no real
  key (`nudgeSearch`, only on that box, never Enter; `tests/test_assist.py` holds it to that), waits for the results
  and presses one. Hidden text inside a label ("No location found") is no longer read as part of the question.
* State lists of short forms ("CA"): `region_aliases` in rules.json maps US state names both ways.
* Search boxes that call a server and first show stale results (Ashby): one more look after a short wait.
* A date box that shows "MM/DD/YYYY" or "DD/MM/YYYY" gets the date in that format.
* "None" for a clearance answers a yes/no clearance question with No and picks "N/A" on a level question. The same
  fact asked twice as a choice (radio, select, dropdown) is answered in both; typed answers still pick one field.
* New wordings: "full legal first and last name", "your preferred first name", "available to join", "type of work
  desired", "list any certifications or licenses", LinkedIn asked in a text area, "level of clearance".

**Known limits found live.** Workable's MM/DD/YYYY box accepts no scripted value at all (whole value, character by
character, any format): the panel says "Fill this one yourself". Career sites that embed the Greenhouse form behind
their own Apply button (ripple.com, coinbase.com) show no form until the person presses it. Many required custom
questions (street address, "headline", employer-specific yes/no questions) have no saved answer and are listed for
the person, as intended.

## Version 1.0.3: framed forms behind a cookie banner, update download (2026-10-01)

**iCIMS capture was empty.** The 2026-09-30 "Send this page's questions" press on careers-ice.icims.com stored 30
cookie preference checkboxes and no questions: the top page's only fields were the cookie banner, so it counted as
the form and the real form in the frame was never read. Now a top page whose fields are all skipped (cookie, consent)
and which holds a frame is treated as an embedded form: the panel points to the frame, whose own panel fills and
sends (`fixtures/embedded_consent.html`, check E2).

**Updating an unpacked copy.** `/workspace/extension` shows the current version and a signed-in download
(`/workspace/extension/download`) of the files the extension runs, as a folder named `flockara-apply-assistant`.
Unlike the store package from `build.py` it keeps the manifest's development `key`, so copying it over the folder
Chrome already loads and pressing reload keeps the same extension ID and the browser's connection to Flockara.

## Version 1.0.4: answers built from saved ones, and related questions (2026-10-01)

Owner request: a question worded differently from the saved answers should still be answered when a saved
answer covers it, for example "Location" from the saved city and state.

**Composed answers.** A rule key may carry `compose`, templates over saved answers tried in order:
`location` is `{city}, {state_region}`, then `{city}, {country}`, then `{city}`, and so on; `preferred_name`
falls back to `{first_name}`. The "location" phrasings ("Location", "Current location", "Where are you based",
"Where do you live? (city and state)") moved from `city` to `location`; "City" and "Location (City)" stay `city`.
A typed box gets "San Francisco, California"; a search box or list (Greenhouse, Ashby, Lever) is searched by the
city and the option is picked with the state and country as context (live: Ashby picked "San Francisco,
California, United States", Lever "San Francisco, CA, USA" and recorded it). A composed answer takes the least
shareable kind of its parts, so a part kept for review is never filled through it. The server's Greenhouse
`location` field uses the same city and state. Composed keys are not saved questions; the tests accept a
composed key only when every part is one.

**Related questions.** A question no rule matches is compared with each key's `topic` words (rules.json, matched
as phrases with small words kept, so "in person" is not "person"). When one saved answer's topic clearly wins
it is offered in the panel ("... looks like your location"), with Show it and Fill this field, and never filled
by itself. Left alone: a question touching two topics (all topics compete, saved or not, so "home metro and
visa" is not read as location because no visa answer is saved), a weak match in a long question (two topic
words needed beyond four content words), and anything a key's `not` excludes. A question naming exactly one
part of a composed answer gets that part ("The state I reside in" is the state, "current country of residence"
the country). Pressing Fill saves the wording for that site, as "Use" does. Over the 964 distinct real questions
from the research set that no rule matches, 93 get an offer; 14 real ones (offers and refusals) are pinned in
`phrasings.json` under `related` and checked by `tests/test_extension_phrasings.py`. Browser checks R2 to R6.

## Version 1.0.5: open it without the extensions menu (2026-10-01)

Owner request: the toolbar button sat behind the extensions menu on every application. Chrome lets no extension
open its own toolbar popup, so three ways in: the `_execute_action` command (Alt+Shift+F, changeable at
chrome://extensions/shortcuts), pinning, and an opt-in setting on the new options page (`options.html`,
`options.js`, "Show Flockara on job application sites"). Turning it on asks Chrome, during that click, for the
application-system origins only (`https://*.greenhouse.io/*` and the rest of the list in options.js, a subset of
the existing optional `https://*/*`) and registers `matcher.js`, `content.js` and `autostart.js` there with
`chrome.scripting.registerContentScripts` (all frames, kept across restarts). `autostart.js` calls the page
script's `offer()`, which shows the panel with "Fill this application" once the page has at least three form
fields (waiting up to a minute for forms drawn after load), and nothing else: no request to Flockara and no fill
until that button gets a real press (checks AO1 to AO5; a page script's fake click does nothing). The panel has
"Open by itself on application sites" to reach the setting. Checked in Chromium with the unpacked extension:
it loads, the shortcut registers, the options page reads and lists the registration. The permission prompt itself
cannot be accepted by automation.
