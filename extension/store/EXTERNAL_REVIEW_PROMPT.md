# Independent review request: Flockara Apply Assistant (Chrome extension)

Please read this whole file, then answer the questions at the end.

I'm building a Chrome extension (Manifest V3) and I want an independent review before I publish it to the Chrome Web Store as an Unlisted item under an individual developer account. Please act as a senior engineer with experience in Chrome extensions, Chrome Web Store review policy, browser automation of web forms, and privacy/security. Tell me plainly whether we're on the right track, what's risky, what will likely get rejected in store review, and what would break within 1 to 2 years. I want the extension to keep working for 1 to 2 years without code updates, and to work on job application forms anywhere on the internet, not just a few applicant tracking systems (ATS).

## Product context

- Flockara (flockara.com) is a small web platform with two apps: Tailorbird (AI resume tailoring; the model tailors a resume PDF for each job) and Job Portal (a job search engine that aggregates about 75,000 open postings from Greenhouse, Lever, Ashby, Workable, SmartRecruiters, iCIMS and Workday public job boards).
- The flow: the user finds a job in Job Portal, sends it to Tailorbird, gets a tailored resume, and stores screening answers (name, email, phone, city, country, LinkedIn, portfolio, work authorization, visa sponsorship, relocation, remote preference, salary, start date, notice period, "why this company/role" essays). Answers are categorized: stable (safe to reuse), review required (salary, dates), role specific (essays), and sensitive (gender, race, disability, veteran status; never sent to the extension). All are stored encrypted on the server.
- The extension, "Flockara Apply Assistant", fills the employer's application form with those reviewed answers and attaches the tailored resume. The user always checks the page and presses the employer's own Submit button. The extension never submits.
- Users: a small group (under 10 people now), mostly US job seekers, some on F-1 OPT/STEM OPT visas.

## Architecture (current, version 1.0.0)

Manifest V3. Permissions: activeTab, scripting, storage. host_permissions: only https://flockara.com/*. optional_host_permissions: https://*/* (requested only for one embedded-frame origin at a time). No content_scripts are registered; nothing runs until the user clicks the toolbar button. externally_connectable: flockara.com and www.flockara.com. minimum_chrome_version 116. CSP script-src 'self'.

### Extension files

- **background.js** (service worker): holds a per-application bearer token in chrome.storage.session, and an optional "connected browser" token (profile mode, 30 days, revocable) in chrome.storage.local. It talks only to flockara.com with fetch (credentials omit, redirect error, 20 second timeout, one retry on a network error or 5xx, and an X-Flockara-Extension version header). It checks the exact sender origin on onMessageExternal. On the toolbar click it calls chrome.permissions.request for pending embedded-frame origins synchronously, before any await, to keep the user gesture. It then injects matcher.js and content.js into all frames with chrome.scripting.executeScript, falling back to the top frame only.
- **matcher.js** (form engine):
  - It finds questions using web standards rather than a site list: aria-labelledby, label[for], wrapping labels, fieldset/legend, role=group/radiogroup, then the nearest question-sized container.
  - Radios are grouped into one question per group. A checkbox is treated as a question only when it stands alone.
  - Kinds: text, email, tel, url, number, date, textarea, select, combobox (react-select, Downshift, MUI, Workday listbox buttons), radio, checkbox, file.
  - It skips passwords, captchas, payment fields, honeypots, aria-hidden twin inputs, consent checkboxes, cookie banners, multi-choice checkbox groups and sensitive questions.
  - It scores each question against each answer key. An autocomplete attribute, input type or whole-label match is high confidence; a phrase inside the label is medium; a name or placeholder match alone is low, and those fields are left empty. It never guesses between equal fits, never overwrites an existing value, and never truncates to maxlength.
  - It fills text with the native value setter plus input/change/focus/blur events, so React, Vue and Angular see the change.
  - It opens custom dropdowns with a full synthetic pointerdown, mousedown, pointerup, mouseup, click sequence (some libraries open on mouseup). It picks the option by exact text, yes/no polarity, or country aliases (with dial codes stripped), and verifies the choice by seeing the option text appear near the widget.
  - Only one function, activate(), dispatches pointer events or clicks. An allowed() check refuses submit buttons, links, and anything that isn't a radio or checkbox input, an option in a listbox, or a dropdown trigger.
  - It also detects a submission confirmation page. That's reported as reliable only for known providers, and the user still confirms in Flockara.
- **content.js** (page script):
  - The panel lives in a closed shadow root, and its buttons ignore untrusted (script-generated) clicks.
  - It attaches the resume first (DataTransfer on the file input, with a download-link fallback when the site blocks it), waits for ATS resume parsing, re-reads the page, then fills.
  - It shows what was filled, what to check yourself, what already had a value, and suggestions. Review-required answers are never auto-filled; they're only offered one per click.
  - A MutationObserver offers to fill new questions on the next step of multi-step forms.
  - "Use this page" links an unlisted host to the application after the user confirms.
  - A "Send this page's questions to Flockara" button (opt-in) sends the employer's question wording and field kinds, never the user's values.
  - It detects when the extension was reloaded or updated under the page ("reload this page").
- **rules.json**:
  - All matching knowledge lives here as data: regex strings, aliases, skip lists, question-container selectors, confirmation patterns and known ATS embed hosts.
  - It's shipped in the extension and also served publicly at https://flockara.com/api/assist/config. The extension caches the served copy for 6 hours and falls back to the shipped copy.
  - The regexes are compiled with new RegExp() only. There's no eval and no remote code.
  - The server can also send disabled: true, or a min_version, to pause old versions with a message.

### Server (FastAPI + SQLite)

- A per-application session token, SHA-256 hashed at rest, bound to allowed hosts: the job's host, the ATS hosts, and pages the user added (max 8 extra). Expiry slides to 1 hour from last use, capped at 4 hours in total.
- Endpoints:
  - GET /api/assist/package: answers for that application, minus sensitive ones.
  - GET /api/assist/resume: the tailored PDF.
  - POST /api/assist/report: only counts, answer keys and confidence buckets; values are never stored.
  - POST /api/assist/hosts: add a page.
  - GET /api/assist/profile: profile mode, stable answers only, no resume.
  - POST /api/assist/profile/report.
- CORS allows only the configured extension IDs. Everything is rate limited and behind a feature flag. There's also a no-extension fallback page (the "application package") with copy buttons.

## Research I did (real forms, read-only, no submissions)

I loaded real public application forms from Greenhouse, Lever, Ashby and Workable job postings in a headless browser and ran the engine against them. Findings:

- **Greenhouse** (the new job-boards.greenhouse.io):
  - Most questions, including work authorization and sponsorship, are react-select comboboxes (input role=combobox).
  - Each has an aria-hidden "requiredInput" twin carrying the same label, and the label is exposed twice (label[for] and aria-labelledby).
  - The dropdown opens only after mouseup (a wrapper component), not on mousedown or keyboard events. Script-set values plus an input event do NOT open it.
  - Companies also embed the Greenhouse form in a cross-origin iframe on their own career site.
  - The phone field has a separate intl-tel country listbox, and invisible reCAPTCHA Enterprise is present.
- **Lever**:
  - Plain inputs, native selects, and radio groups labelled only "Yes"/"No", with the question in a sibling div. A "✱" required marker and hCaptcha.
  - An embedded "Apply with LinkedIn" iframe that sends a POST on page load.
  - One question read "Are you eligible to work in the U.S. without the need for sponsorship?" That's inverted polarity, and we deliberately leave that kind of question for the user.
- **Ashby**: yes/no questions asked as single statement checkboxes ("I am authorized to work in the United States."), radio groups, search-as-you-type location comboboxes, and a strict CSP (the extension's isolated world is unaffected).
- **Workable**: split name fields, a phone field with an embedded country list, and an avatar photo upload that must not be mistaken for the resume.
- **SmartRecruiters** returns 403 to headless browsers (DataDome bot protection). **iCIMS and Workday** require creating an applicant account first, so I couldn't capture those.

Sanitized captures are kept as regression fixtures. The research surfaced several issues, which I fixed: duplicated labels, companion inputs, inverted wording, an education "Start date month" mistaken for availability, a GitHub vs portfolio tie, and country options that carry dial codes. The engine now correctly identifies names, email, phone, work authorization, sponsorship, relocation, LinkedIn and the resume field on all captured forms.

## Testing done

- **64 in-browser checks** (Chromium and Firefox) against three sets of pages:
  - Hand-written edge cases.
  - Local replicas of the widgets above: a react-select replica that opens only on mouseup, an async location search, a Workday-style listbox button, Lever radios, Ashby statement checkboxes, an inverted question, a consent box, a cookie banner, a honeypot, a prefilled field, a maxlength field, a password and a date of birth.
  - The real captures.
- **24 checks with the real unpacked extension** in headless Chrome against a local server: session handoff, rules fetch and cache, fill, resume attach, "Use this page", ending access, profile mode, no values reaching the server, and the page being unable to read the panel or the token.
- **48 server tests** for the assist API, plus the app's full 373-test suite.
- **Not verified:**
  - The real toolbar click and Chrome's permission prompt (automation can't press them).
  - Non-headless desktop Chrome.
  - Real SmartRecruiters, iCIMS and Workday forms.
  - A live fill on real employer pages (without submitting) was stopped. Combobox behavior is proven on local replicas and on one live probe of Greenhouse's widget behavior.

## Questions for you

1. Overall: is this the right architecture for "works on any application site and survives 1 to 2 years without code updates"? What would you change?
2. Chrome Web Store review: will anything here likely be rejected or flagged? In particular: the optional https://*/* host permission, activeTab plus scripting, fetching rules JSON from my server and compiling regexes, synthetic mouse events on dropdowns, file input DataTransfer, storing a 30-day token in storage.local, and externally_connectable. How should I word the justifications? Are there any Limited Use or user data policy requirements I'm missing?
3. Durability: which Chrome platform changes could break this, and how should I defend against them? For example: MV3 service worker lifetime, user gesture rules for permissions.request, activeTab behavior on navigation, storage.session, the scripting API, third-party cookie changes, and Privacy Sandbox.
4. Form filling robustness: is dispatching synthetic pointer and mouse events the right approach for react-select, MUI and Workday-style widgets, or is there a more reliable approach that doesn't need the debugger permission? How do Simplify, Jobright, Teal or Huntr handle Workday, iCIMS, SmartRecruiters, Taleo, SuccessFactors, and iframes?
5. Security: are there holes in the token flow? Consider the externally_connectable handoff, bearer tokens, host binding, "Use this page" adding hosts, the closed shadow root panel with isTrusted checks, and the page's ability to spoof events. Could a malicious employer page extract answers?
6. Legal and terms of service: are there issues with automated filling on ATS sites (Workday or Greenhouse terms), or with users on F-1/OPT relying on our work-authorization answers?
7. What should I test manually before publishing? Please give me a concrete checklist, including edge cases I may have missed: multi-page Workday wizards, iCIMS iframes, file upload widgets that use drag and drop only, date pickers, phone inputs with country selectors, required-field validation that fires on blur, localization, very long forms, forms that reset fields after resume parsing, and SPA route changes.
8. Is there an existing open-source library or standard for this that I should adopt instead of hand-written regex rules? For example an autofill field classifier, something like Chrome's own autofill heuristics, or a dataset of ATS form structures.

Please be specific and critical. Where you're unsure, say so rather than guessing.
