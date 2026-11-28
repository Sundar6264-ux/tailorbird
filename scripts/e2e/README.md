# Two server browser tests

Real browser runs (Playwright, Chromium) against a throwaway Flockara (tailorbird-web on :18731), a throwaway
Job Portal (:18811) and, for the extension, a fixture employer page (:19000). Temporary databases only; nothing
here touches production. These are not part of `unittest`; they exist because the flows cross two apps, two origins
and a browser extension, which unit tests cannot cover.

## Setup once

```
python3 -m venv ~/.pw && ~/.pw/bin/pip install playwright        # a Chromium must already exist
export CHROME=/path/to/chrome                                     # the scripts default to ~/.cache/ms-playwright/chromium-1243/chrome-linux64/chrome
```
Edit the `CHROME = ...` line in a script if your path differs. Run everything from this folder.

## Scripts

| Script | What it proves | Needs |
|---|---|---|
| `E2E_AUTO_APPROVE=1 restart.sh` then `run_e2e.py` | sign up, verify, admin approval, single sign on into both apps, both link flows, link CSRF attack blocked, legacy logins and banners (27 checks) | `restart.sh` |
| `restart.sh` then `run_ws.py` | Job Portal button, confirm page, application, answers, review, submitted, stale tab, widths 320 to 1440 (34) | `restart.sh` |
| `restart.sh` then `run_bulk.py` | select several jobs, one confirm page, one run, badges back in Job Portal (11) | `restart.sh` |
| `restart.sh` then `run_changes.py` | the 2026-09-24 changes: Flockara link opens the workspace, no repeated dashboard banner, batch settings on the confirm page, apply button before the answers, Flockara accounts admin page, portfolio link, widths 320 and 390 (23) | `restart.sh` |
| `widths.py` | overflow, one h1, 44px targets on the public and identity pages at five widths | `restart.sh` |
| `run_ats.py` | review and send, unclear result, resolve, widths (18) | see below |
| `run_ext.py` | the real unpacked extension end to end (15) | see below |

`restart.sh` kills any earlier stack, recreates `data/`, seeds accounts (`boss` admin, `oldtb`, `oldjp`) and a job posting,
and starts both apps with all Workspace flags on and outbound mail disabled (`SMTP_HOST=`). It writes `secret.txt`
(the shared secret for the temp stack) on first use.

### ATS run (`run_ats.py`)
```
export E2E_TB_DB=$PWD/data/tb.db E2E_PDF_DIR=$PWD/pdf E2E_MODE_FILE=$PWD/mode.txt
echo $PWD/data/tb.db > db_path.txt; echo $PWD/mode.txt > mode_path.txt; : > mode.txt
../../venv/bin/python seed_ats.py > ids.json
# start tb_launch_ats.py with FLOCKARA_FLAGS including direct_apply=on,direct_apply_greenhouse=on, same env as restart.sh
```
`tb_launch_ats.py` swaps in the scripted fake provider from `tests/ats_fakes.py`. Write `uncertain` into `mode.txt` to make the next send time out after sending.

### Extension run (`run_ext.py`)
`seed_ext.py` with `JOB_URL=http://localhost:19000/greenhouse.html`, `tb_launch_ext.py` with `FLOCKARA_EXTENSION_IDS=goejikajbfbfggnfanaeekidojldafpl`
and `FLOCKARA_ASSIST_ALLOW_LOCAL=1`, and `python3 -m http.server 19000 --bind 127.0.0.1` inside `extension/test/fixtures`.
The script copies the extension, widens only the copy's manifest to localhost, loads it with `--load-extension`, and calls the same
`onActionClicked` handler the toolbar button uses (automation cannot click the toolbar or accept the permission prompt).

## Gotchas
* Kill servers by port (`ss -ltnp | grep :18731`), not `pkill -f`, which matches your own shell.
* A stale server on 18731 or 18811 makes a run test old code; `restart.sh` frees the ports first.
* The temp stack loads the repo's real `.env` through python-dotenv (existing env vars win). That is why
  `FLOCKARA_TAILORBIRD_AUTO_APPROVE=0` from production applies here, and why the scripts approve Tailorbird as admin.
* Chromium's compositor on this box hits a CHECK partway through the longer runs (kernel log:
  `Compositor ... trap int3`, "Target crashed"), with the old code too. Run with
  `E2E_BROWSER=firefox` (Playwright's Firefox is installed); every script supports it. The
  Python Playwright venv lives outside the repo: `python3 -m venv <dir> && <dir>/bin/pip install
  playwright==1.63.0` matches the installed browser builds.
* `run_bulk.py` seeds its own two extra postings (ids 8 and 9); `run_e2e.py` needs
  `E2E_AUTO_APPROVE=1 restart.sh` because the real `.env` has Tailorbird auto approval off.

