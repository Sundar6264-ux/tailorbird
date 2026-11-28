#!/usr/bin/env bash
# Daily data backup, meant to run from a real system cron job (see
# check_drive_auth.py's docstring for why cron and not a Claude-session job,
# which doesn't persist).
#
# Backs up everything that's real, per-server DATA and can't be recreated
# from git + a fresh install: the SQLite database, both secret files, and
# the vendored legacy app's session/output/resume directories (uploaded job
# descriptions, generated PDFs, the operator's own default resume). Source
# code deliberately is NOT included here - it lives in git - so a migration
# restores code via `git clone` and data via this tar, kept as two separate
# concerns (see scripts/migrate_to_new_server.sh and MIGRATION_SOP.md).
#
# Retains the last N days of archives (7 by default) and prunes anything
# older on every run, so this never grows unbounded unattended.
set -euo pipefail
cd "$(dirname "$0")/.."   # repo root, regardless of where this is invoked from

BACKUP_DIR="$HOME/tailorbird-backups"
RETENTION_DAYS=7
TIMESTAMP=$(date +%Y%m%d-%H%M%S)
ARCHIVE="$BACKUP_DIR/tailorbird-data-$TIMESTAMP.tar.gz"

mkdir -p "$BACKUP_DIR"
chmod 700 "$BACKUP_DIR"   # contains real secrets (.env) - owner-only

# Fold the write-ahead log back into the database file before archiving it.
# The database runs in WAL mode (see app/db.py's get_connection), so while the
# app is live a committed transaction can still be sitting in tailorbird.db-wal
# rather than in tailorbird.db itself. Tarring only the .db, as this script
# does, would silently drop those commits - a backup that looks fine and is
# quietly stale. TRUNCATE checkpoints everything into the main file and empties
# the WAL. Best effort: a checkpoint that cannot run (busy database) must not
# abort the backup, since a slightly-behind backup still beats no backup.
if [ -x ./venv/bin/python3 ]; then
    ./venv/bin/python3 - <<'CHECKPOINT' || echo "warning: WAL checkpoint skipped (database busy); archive may lag by recent writes"
import sqlite3, sys
try:
    conn = sqlite3.connect("tailorbird.db", timeout=30.0)
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn.close()
except Exception as e:
    print(f"  checkpoint failed: {e}", file=sys.stderr)
    sys.exit(1)
CHECKPOINT
fi

# Include the WAL sidecars only if the checkpoint above could not remove them
# (a busy database). Normally they are gone by now, and naming them
# unconditionally makes tar warn on every clean run, which is noise in the
# cron log.
WAL_FILES=()
for f in tailorbird.db-wal tailorbird.db-shm; do
    [ -f "$f" ] && WAL_FILES+=("$f")
done

# --ignore-failed-read: don't abort the whole backup if one of these happens
# to be missing (e.g. a fresh install that hasn't generated app/legacy/output
# yet) - back up whatever actually exists rather than failing entirely.
tar -czf "$ARCHIVE" \
    --ignore-failed-read \
    .env \
    .session_secret \
    tailorbird.db \
    "${WAL_FILES[@]}" \
    app/legacy/sessions \
    app/legacy/output \
    app/legacy/resumes

chmod 600 "$ARCHIVE"   # real secrets inside - owner-only, matches .env's own handling

echo "$(date '+%Y-%m-%d %H:%M:%S') - backed up to $ARCHIVE ($(du -h "$ARCHIVE" | cut -f1))"

# Prune anything older than RETENTION_DAYS - keeps this unattended-safe
# instead of growing forever.
find "$BACKUP_DIR" -maxdepth 1 -name "tailorbird-data-*.tar.gz" -mtime "+$RETENTION_DAYS" -print -delete
