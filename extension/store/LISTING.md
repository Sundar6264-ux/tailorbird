# Chrome Web Store listing: Flockara Apply Assistant

Everything the developer dashboard asks for, ready to paste. Build the upload with `python3 extension/build.py`
(it writes `extension/dist/flockara-apply-assistant-<version>.zip`, without the development key).

## Upload steps

1. Chrome Web Store Developer Dashboard, New item, upload the zip.
2. Before publishing, copy the **Item ID** shown on the dashboard (32 letters). Add it to `FLOCKARA_EXTENSION_IDS`
   in the tailorbird-web `.env` (comma separated, keep the development id too), then `./manage.sh restart web`.
   Without this, flockara.com cannot hand a session to the published extension.
3. Fill in the sections below, set **Visibility: Unlisted**, submit for review.
4. When it is approved, share the store link with the people who should have it. Unlisted items are
   installable by anyone who has the link and do not show up in search.

## Store listing tab

**Name**: Flockara Apply Assistant

**Summary** (132 characters max):
Fill job applications on any site with the answers you reviewed in Flockara. Runs only when you click it. Never presses Submit.

**Description**:
Flockara Apply Assistant fills job application forms with the answers you prepared and reviewed in Flockara, so
you stop retyping the same details on every employer's site.

How it works
1. In Flockara, open an application and press Continue on the employer site.
2. On the employer's application page, press the Flockara button in your toolbar.
3. It fills the fields it is sure about (name, contact details, links, work authorization, the answers you
   approved) and attaches your tailored resume. Each filled field is highlighted.
4. You check the page and press the employer's own Submit button. Flockara never submits for you.

Works on any application form
It reads the web's own form standards rather than a list of sites, so it works on company career sites and
applicant tracking systems alike, including custom dropdowns, yes or no questions, multi step forms and embedded
application frames. When a page is new to it, it fills what it is sure of and tells you what is left.

Careful by design
* Runs only when you press it. It has no access to any site until then.
* Never presses Submit, never follows links, never fills passwords, captchas, payment fields or consent boxes.
* Never fills demographic, disability or veteran questions. Those answers are never even sent to it.
* Never overwrites something you typed, and never guesses: when a field is unclear, it asks you.
* Sends Flockara only counts of what it filled, never your answers.

Requires a Flockara account (flockara.com).

**Category**: Productivity (Workflow and planning)
**Language**: English
**Homepage URL**: https://flockara.com
**Support URL**: https://flockara.com/contact

**Graphics**:
* Store icon 128x128: `extension/icons/icon128.png`
* Screenshot 1280x800: `extension/store/screenshot-1-filled.png` (regenerate with `extension/store/shoot.py`)
* Small promo tile 440x280: `extension/store/promo-440x280.png`

## Privacy practices tab

**Single purpose description**:
Fill the job application form on the page the user is on with answers the user prepared and reviewed in their
Flockara account, when the user presses the toolbar button.

**Permission justifications**:
* `activeTab`: to read and fill the application form on the current tab, only after the user presses the toolbar
  button, and only on that tab.
* `scripting`: to run the form filling script on the current page at the moment the user presses the button. No
  script runs on any page otherwise; the extension registers no content scripts.
* `storage`: to keep the short session for the current application in memory (session storage), the matching
  rules cached from flockara.com, and the optional "connected browser" link the user creates in Flockara.
* Host permission `https://flockara.com/*`: to fetch the user's prepared answers and tailored resume from their
  own Flockara account, and to report which kinds of fields were filled (never the values).
* Optional host permission `https://*/*`: requested for one specific site at a time, only when the application
  form is inside an embedded frame from another site (for example a company careers page that embeds its
  Greenhouse form). The user sees Chrome's prompt naming that site and can decline.

**Remote code**: No, I am not using remote code. (The extension downloads matching rules from flockara.com as
JSON data: lists of words and patterns. It never downloads or runs code.)

**Data usage**, check:
* Personally identifiable information (name, email, phone: filled into forms the user chooses)
* Authentication information: No (the extension never reads or fills passwords)
* Website content: Yes (reads the questions on the application page the user pressed it on, to know what to fill)
Leave everything else unchecked (no health, financial, location tracking, web history, user activity, or
personal communications).

**Certify**:
* I do not sell or transfer user data to third parties, outside of the approved use cases.
* I do not use or transfer user data for purposes that are unrelated to my item's single purpose.
* I do not use or transfer user data to determine creditworthiness or for lending purposes.

**Privacy policy URL**: https://flockara.com/privacy#extension

## Distribution tab

* Visibility: **Unlisted**
* Regions: All regions (or United States only, if preferred)

## After it is live

* Install it from the store link on your own Chrome, open an application in Flockara, press Continue on the
  employer site, and fill one real application without submitting it.
* `/workspace/extension` in Flockara shows whether the extension is installed and current.
* Matching improvements go in `extension/rules.json` on the server (restart not needed: it is re-read when it
  changes). Installed extensions pick them up within six hours. A new store version is needed only for code
  changes, and the server can require one with `EXTENSION_MIN_VERSION` in `app/assist.py`.
