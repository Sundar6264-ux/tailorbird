# Flockara Apply Assistant (Chrome, Manifest V3)

An optional extension that fills an employer's application page with answers you prepared and
reviewed in Flockara. It is a separate, opt-in tool: Flockara works without it, and the application
package page covers every site the extension cannot.

## What it will and will not do

* Runs only after you press its toolbar button. No content script is registered; there is no
  always-on access to any site.
* Install time access: `activeTab`, `scripting`, `storage`, and Flockara's own API
  (`https://flockara.com/*`). The page you press it on is reached through `activeTab`. Another site's permission
  is asked for only when the form sits in an embedded frame from that site, one site at a time.
* Never presses Submit or any other button on the employer's page, never fills passwords, captchas,
  payment or voluntary demographic fields, never guesses when two fields fit equally well.
* Holds a single application, revocable token in memory only (`storage.session`), open while used (up to four
  hours). An optional profile link (stable answers only, 30 days, revocable) is kept in `storage.local`. Neither
  ever reaches a web page or the page script.
* Reports only counts, field keys and confidence levels back to Flockara. Never values. The employer's question
  wording is sent only when the person presses "Send this page's questions to Flockara".
* When Flockara has the exact public form definition for the job, answers you saved for that employer field can
  be matched by its field id and label. They are used only on the original board host. Voluntary, consent, and
  sensitive questions are excluded; all other questions keep the normal cautious label matching.

## Load it (development)

1. `chrome://extensions`, turn on Developer mode, Load unpacked, choose this `extension/` folder.
   The manifest carries a fixed development `key`, so the extension id is always
   `goejikajbfbfggnfanaeekidojldafpl`.
2. On the Flockara server set `FLOCKARA_EXTENSION_IDS=goejikajbfbfggnfanaeekidojldafpl` and turn on the
   `browser_assist` flag.
3. Open a reviewed application in Flockara, press Continue on the employer site, open the employer page,
   press the toolbar button.

## Publishing

`python3 extension/build.py` writes the store zip to `extension/dist/` (the development `key` removed, icons and
origins checked). Everything the dashboard asks for is in `store/LISTING.md`. After the first upload, add the store's
item id to `FLOCKARA_EXTENSION_IDS` (comma separated, keep the development id) and restart the web app.

## Updating it without a new version

Wording, aliases, skip lists and confirmation detection live in `rules.json`. The server serves the repo copy at
`/api/assist/config`, installed extensions refresh it every six hours, and the shipped copy is the fallback. A store
update is needed only for code changes; `EXTENSION_MIN_VERSION` in `app/assist.py` can require one.

## Tests

* `python3 test/run_content_tests.py`: the real page script against hand written edge cases, replicas of the
  widgets real forms use (`fixtures/widgets.html`) and forms captured from real Greenhouse, Lever, Ashby and
  Workable postings (`fixtures/real/`). Needs `pip install playwright==1.63.0`.
* `tests/test_assist.py` (repo root) checks the manifest asks for the minimum, no remote code, no clicking or
  submitting, and that the token stays in the background worker.
* A full run with the real unpacked extension, a local Flockara and a local employer page was done with
  Playwright (`launch_persistent_context` and `--load-extension`); see docs/browser-assist.md.
