# Operations: running it, Drive auth, backups, server migration

Box-level infrastructure shared with the other apps on this server
(domain, Cloudflare Tunnel, SSH, email, reboot autostart) lives in
`/home/sundar/flockara-infra/CLAUDE.md`.

The `./manage.sh` invocations themselves are in `../CLAUDE.md`, and the
reboot-autostart behaviour behind `manage.sh boot` is in the shared infra file
above.


## Keeping the Drive OAuth token alive under Testing status

Testing status hard-caps `DRIVE_REFRESH_TOKEN` at 7 days regardless of use
(both apps share one Google Cloud OAuth client and therefore one token,
written to both `.env` files). Two scripts make this routine instead of a
repeat of the 2026-08-27 outage (a batch finished, Drive delivery silently
fell back to a zip attachment - `email_service.py` swallows that failure -
and it went unnoticed until checked by hand):

- `scripts/check_drive_auth.py` - makes one real Drive API call. Installed
  as a real system cron job (`crontab -l`, not a Claude-session cron, which
  doesn't persist), daily at 9:13am, absolute paths throughout so it doesn't
  depend on any particular working directory. On failure it emails
  owner@example.com via `app/mailer.py` with the exact fix command, so
  the break is a same-day email instead of a silent, delayed discovery.
- `scripts/refresh_drive_auth.py` - the whole manual re-auth flow (build a
  consent URL, exchange the code, write `DRIVE_REFRESH_TOKEN` into both
  apps' `.env`, restart both apps, verify with a real API call) reduced to
  one command: run it, open the printed URL, click Allow, paste the code
  back. Uses `prompt=consent` so Google always returns a fresh refresh token
  rather than sometimes omitting one on a repeat grant.


## Backups and server migration

`scripts/backup_data.sh` runs daily via real system cron (3:17am, absolute
paths, same pattern as the Drive-auth check and weekly digest), tarring up
everything that's real per-server DATA and can't be recreated from git plus
a fresh install: `.env`, `.session_secret`, `tailorbird.db`, and the
vendored legacy app's `sessions`/`output`/`resumes` directories (uploaded
JDs, generated PDFs, the operator's own default resume). Source code is
deliberately excluded - it lives in git. Archives land in
`~/tailorbird-backups/` (`700`/`600` permissions - real secrets inside),
with anything older than 7 days pruned on every run.

`scripts/migrate_to_new_server.sh` is the counterpart, run on a NEW server
from inside a fresh `git clone` of this repo, given the latest backup
archive as its one argument: restores the data, builds the virtualenv,
applies the database schema, re-registers all three cron jobs with
absolute paths computed from wherever this particular clone actually lives
(never hardcoded, so the same script works regardless of username or
directory), and starts the app. Refuses to run the data-restore step twice
against the same directory unless `FORCE=1` is set, so a re-run after a
partial failure can't silently clobber a real restore. `SKIP_CRON=1`/
`SKIP_START=1` support a dry-run validation pass without committing to
cron/app-start yet - this is exactly how the whole script was tested
end-to-end before being trusted: a full isolated `git clone` into a temp
directory, restored against a real backup archive with both skips set,
confirmed the restored `.env` was byte-identical and the restored
`tailorbird.db` had all 14 tables with real data intact, then confirmed
the safety guard correctly refused a second run without `FORCE=1`.

**Two real bugs found by ultrareview, both fixed 2026-08-30** (neither was
caught by the isolated dry-run test above, since `SKIP_CRON=1` was set for
that exact run - the untested code path is precisely where both bugs were):

- **The file itself wasn't executable** (`100644` in the git index, its
  sibling scripts all `100755`) - `git clone` faithfully preserves that
  mode, so the exact invocation this script's own header comment and
  `MIGRATION_SOP.md` document (`./scripts/migrate_to_new_server.sh
  <archive>`) failed with a plain `Permission denied` on a truly fresh
  clone, before a single line ran. Fixed with `git update-index
  --chmod=+x`.
- **The cron-install step aborted the whole migration on a fresh server.**
  Under this script's own `set -euo pipefail`, `crontab -l 2>/dev/null |
  grep -vF "$REPO_DIR/scripts/"` exits non-zero when there's no existing
  crontab yet (`crontab -l` itself fails, or the grep finds nothing to
  filter) - exactly the state a genuinely fresh server is in. `pipefail` +
  `set -e` then kill the subshell before its three `echo` lines run, so
  none of the three cron jobs get installed and the script dies silently,
  never reaching the final `manage.sh start`. Reproduced for real in
  isolation before trusting the fix. Fixed with `|| true` on both halves
  of the pipeline - real crontab entries still get filtered/replaced
  correctly when they DO already exist, this only stops the "nothing to
  filter yet" case from being treated as a hard failure.

Deliberately NOT automated, in both scripts: any Tailscale/Funnel/DNS/URL
configuration, and system package installs the prerequisite check might
flag as missing (both would need either sudo or judgment calls that belong
to a human, not a script) - see `MIGRATION_SOP.md` for the full human
checklist around these two scripts, including the pre-migration checklist,
post-migration verification steps, and decommissioning the old server.



## Service versions and the fit worker (2026-09-26)

Every Tailorbird process records what it loaded at start in `.run/<service>.version.json` (commit,
fit prompt version, model, start time). `/tailorbird/admin/versions` (and `.json`) compares web,
worker and fit worker with the commit on disk and asks Job Portal (`POST /flockara/version`, signed)
for its commit and fit engine version; "Everything matches" or the service to restart. From the
shell: `./venv/bin/python -m app.versions`.

`./manage.sh restart` with no target now restarts the fit worker too when it is enabled (it used to
be left out and ran week old code). The hourly `manage.sh boot` restarts a running fit worker whose
commit, prompt version or model no longer match (`python -m app.versions stale-fitworker`); fit jobs
are short and never retried automatically, so this is safe. The tailoring worker is never restarted
automatically: a batch may be in flight, and `manage.sh stop` refuses while one is.
