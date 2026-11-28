#!/usr/bin/env bash
# One-shot migration onto a NEW server. Run this FROM INSIDE a fresh
# `git clone` of this repo on the new machine, with the latest data backup
# (see scripts/backup_data.sh) already copied somewhere reachable.
#
# Usage:
#   ./scripts/migrate_to_new_server.sh /path/to/tailorbird-data-YYYYMMDD-HHMMSS.tar.gz
#
# What this does NOT touch, on purpose - see MIGRATION_SOP.md for the full
# checklist: Tailscale/Funnel/DNS/any networking or URL configuration. That
# stays entirely in your hands, same standing rule this project has always
# had about never changing that without asking - a migration is exactly the
# moment that rule matters most, since a mistake here affects a live public
# URL.
set -euo pipefail
cd "$(dirname "$0")/.."   # repo root, wherever this clone actually lives
REPO_DIR="$(pwd)"

if [ $# -ne 1 ]; then
    echo "Usage: $0 /path/to/tailorbird-data-*.tar.gz"
    exit 1
fi
ARCHIVE="$1"
if [ ! -f "$ARCHIVE" ]; then
    echo "Backup archive not found: $ARCHIVE"
    exit 1
fi

echo "== Tailorbird migration: $REPO_DIR =="
echo ""

# --- 1. Restore data - refuse to clobber an existing real install by
#        accident (e.g. re-running this against a server that already has
#        live data), unless explicitly forced.
if [ -f "$REPO_DIR/.env" ] || [ -f "$REPO_DIR/tailorbird.db" ]; then
    if [ "${FORCE:-}" != "1" ]; then
        echo "ERROR: .env or tailorbird.db already exists in $REPO_DIR - this looks like"
        echo "it's not a fresh clone. Refusing to overwrite real data."
        echo "If you're SURE you want to restore over it anyway, re-run as:"
        echo "  FORCE=1 $0 $ARCHIVE"
        exit 1
    fi
    echo "FORCE=1 set - restoring over existing files as requested."
fi

echo "-- Restoring data from $ARCHIVE --"
tar -xzf "$ARCHIVE" -C "$REPO_DIR"
chmod 600 "$REPO_DIR/.env" "$REPO_DIR/.session_secret" 2>/dev/null || true
echo "Restored: .env, .session_secret, tailorbird.db, app/legacy/{sessions,output,resumes}"
echo ""

# --- 2. Prerequisite checks - report, don't silently sudo-install (that
#        needs an interactive password, which doesn't belong in a script
#        meant to run unattended-ish).
echo "-- Checking prerequisites --"
MISSING=0
command -v python3 >/dev/null 2>&1 || { echo "MISSING: python3"; MISSING=1; }
command -v redis-server >/dev/null 2>&1 || { echo "MISSING: redis-server (needed by the arq worker) - install with: sudo apt install redis-server"; MISSING=1; }
if [ "$MISSING" = "1" ]; then
    echo "Install whatever's missing above, then re-run this script (data restore"
    echo "is safe to skip a second time - re-run with FORCE=1 if it complains)."
    exit 1
fi
echo "python3 and redis-server both present."
echo ""

# --- 3. Python venv + dependencies ---
echo "-- Setting up the virtualenv --"
if [ ! -d "$REPO_DIR/venv" ]; then
    python3 -m venv "$REPO_DIR/venv"
fi
"$REPO_DIR/venv/bin/pip" install --quiet --upgrade pip
"$REPO_DIR/venv/bin/pip" install --quiet -r "$REPO_DIR/requirements.txt"
echo "Virtualenv ready."
echo ""

# --- 4. Redis must actually be running before the worker can start ---
echo "-- Checking Redis is running --"
if ! redis-cli ping >/dev/null 2>&1; then
    echo "Redis isn't running - attempting to start it (systemd)..."
    sudo systemctl start redis-server || {
        echo "Couldn't start Redis automatically - start it yourself, then re-run"
        echo "(this script is safe to re-run; use FORCE=1 to skip the data-restore guard)."
        exit 1
    }
fi
redis-cli ping
echo ""

# --- 5. Apply the database schema/migrations (same init_db() main.py calls
#        at startup, run explicitly here so migration failures surface now,
#        not buried in the first real request's logs). ---
echo "-- Applying database schema/migrations --"
"$REPO_DIR/venv/bin/python3" -c "
import app
from app.db import init_db
init_db()
print('Schema OK.')
"
echo ""

# --- 6. Re-register the cron jobs. Crontab is per-machine - it doesn't
#        travel via git or the data backup, so this has to happen explicitly
#        on every new server. Absolute paths computed from THIS clone's real
#        location, not hardcoded, so this works regardless of the username
#        or directory this ends up cloned into.
#        SKIP_CRON=1 skips this - e.g. for a dry-run validation pass on a
#        machine that isn't the real target yet, so it doesn't leave cron
#        entries pointed at a throwaway location. ---
if [ "${SKIP_CRON:-}" = "1" ]; then
    echo "-- SKIP_CRON=1 set - not touching crontab --"
else
    echo "-- Registering cron jobs (Drive-auth check, weekly digest, daily backup) --"
    CRON_DRIVE="13 9 * * * $REPO_DIR/venv/bin/python3 $REPO_DIR/scripts/check_drive_auth.py >> $REPO_DIR/logs/drive_auth_check.log 2>&1"
    CRON_DIGEST="47 18 * * 0 $REPO_DIR/venv/bin/python3 $REPO_DIR/scripts/send_weekly_digest.py >> $REPO_DIR/logs/weekly_digest.log 2>&1"
    CRON_BACKUP="17 3 * * * $REPO_DIR/scripts/backup_data.sh >> $REPO_DIR/logs/backup.log 2>&1"
    mkdir -p "$REPO_DIR/logs"
    # A fresh server - the exact scenario this script exists for - typically
    # has no crontab yet, and both "crontab -l" itself and the grep that
    # filters it can legitimately exit non-zero in that case (no crontab, or
    # nothing left to match after filtering). Under this script's own
    # set -euo pipefail that would otherwise abort the whole migration
    # mid-way through this step, before any cron job gets installed and
    # before the final manage.sh start - reproduced for real: a pipeline
    # shaped exactly like this one dies silently under -e/pipefail with no
    # error message, which is what was actually happening here.
    (
        (crontab -l 2>/dev/null || true) | grep -vF "$REPO_DIR/scripts/" || true
        echo "$CRON_DRIVE"
        echo "$CRON_DIGEST"
        echo "$CRON_BACKUP"
    ) | crontab -
    echo "Cron jobs installed:"
    crontab -l | grep -F "$REPO_DIR/scripts/"
fi
echo ""

# --- 7. Start the app itself (web + worker) - NOT networking/Funnel/DNS,
#        that's explicitly your own step, see MIGRATION_SOP.md.
#        SKIP_START=1 skips this - useful on the same box as an existing
#        live instance (port/Redis-queue would collide), or for a dry-run
#        that only wants to validate the restore/venv/schema steps above. ---
if [ "${SKIP_START:-}" = "1" ]; then
    echo "-- SKIP_START=1 set - not starting the app - run \"$REPO_DIR/manage.sh start\" yourself when ready --"
else
    echo "-- Starting Tailorbird (web + worker) --"
    "$REPO_DIR/manage.sh" start
    echo ""
    "$REPO_DIR/manage.sh" status
fi
echo ""

echo "== Migration steps complete. =="
echo ""
echo "Still needed, deliberately NOT done by this script:"
echo "  1. Point your networking/Funnel/DNS at this new server - see MIGRATION_SOP.md."
echo "  2. Re-run scripts/refresh_drive_auth.py if the Drive OAuth token is close to"
echo "     its 7-day Testing-status expiry by the time you cut over."
echo "  3. Confirm the app is reachable, submit one real throwaway test run, then"
echo "     decommission the old server once you're confident."
