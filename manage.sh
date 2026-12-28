#!/usr/bin/env bash
# Start/stop/restart the web server and the arq background worker.
# Usage: ./manage.sh {start|stop|restart|status|boot} [web|worker|fitworker]
# No target = both.

set -euo pipefail
cd "$(dirname "$0")"

HOST="${TAILORBIRD_HOST:-127.0.0.1}"   # localhost only since 2026-10-25: Cloudflare and Job Portal connect locally
PORT="${TAILORBIRD_PORT:-8731}"

RUN_DIR=.run
LOG_DIR=logs
mkdir -p "$RUN_DIR" "$LOG_DIR"

WEB_PID_FILE="$RUN_DIR/web.pid"
WORKER_PID_FILE="$RUN_DIR/worker.pid"
WEB_LOG="$LOG_DIR/web.log"
WORKER_LOG="$LOG_DIR/worker.log"
# The fit verification worker (app.worker.FitWorkerSettings, its own arq queue,
# see docs/fit-intelligence.md). OPT IN: it only ever starts from an explicit
# `start fitworker`, which writes FITWORKER_ENABLED; `boot` brings it back only
# when that marker exists, so a reboot or the hourly boot cron never starts it
# on a server that has not chosen to run it.
FITWORKER_PID_FILE="$RUN_DIR/fitworker.pid"
FITWORKER_LOG="$LOG_DIR/fitworker.log"
FITWORKER_ENABLED="$RUN_DIR/fitworker.enabled"
FITWORKER_DISABLED="$RUN_DIR/fitworker.disabled"
# Records that a target was stopped ON PURPOSE (written by `stop`, cleared by
# `start`). `boot` is the only command that reads these - see its own
# comment below - so a reboot or a crash brings the app back automatically,
# but a deliberate `./manage.sh stop` stays stopped until you `start` it
# again, even across a reboot.
WEB_DISABLED="$RUN_DIR/web.disabled"
WORKER_DISABLED="$RUN_DIR/worker.disabled"

UVICORN=./venv/bin/uvicorn
ARQ=./venv/bin/arq

usage() {
    cat <<EOF
Usage: $0 {start|stop|restart|status|boot} [web|worker|fitworker]

No target affects both the web server and the worker.
  start    Launch the FastAPI app (uvicorn) and/or the arq worker, backgrounded.
           Also clears that target's "stopped by hand" marker (see stop, boot).
  stop     Stop them. Also marks the target as stopped ON PURPOSE, so boot
           (below) leaves it down until you start it again.
  restart  Stop then start. With no target, the fit worker too when enabled.
  status   Show whether each is running, whether it's marked stopped-by-hand,
           plus whether Redis is reachable.
  boot     Start whatever isn't already running AND isn't marked
           stopped-by-hand. Meant for cron (@reboot and a short interval),
           not interactive use - see the crontab entries this app installs.
           A crash gets restarted automatically; a deliberate "stop" does not
           come back until you "start" it, even across a reboot. Also
           restarts a fit worker running an older commit, prompt or model.

Env vars: TAILORBIRD_HOST (default 127.0.0.1), TAILORBIRD_PORT (default 8731).
EOF
    exit 1
}

_pid_running() {
    [ -f "$1" ] && kill -0 "$(cat "$1")" 2>/dev/null
}

_redis_check() {
    if command -v redis-cli >/dev/null 2>&1 && redis-cli ping >/dev/null 2>&1; then
        echo "redis:   up"
    else
        echo "redis:   NOT reachable - the worker needs it. Try: sudo systemctl start redis-server"
    fi
}

start_web() {
    rm -f "$WEB_DISABLED"  # an explicit start always means "I want this running"
    if _pid_running "$WEB_PID_FILE"; then
        echo "web:     already running (pid $(cat "$WEB_PID_FILE"))"
        return
    fi
    _rotate "$WEB_LOG"
    nohup "$UVICORN" app.main:fastapi_app --host "$HOST" --port "$PORT" >>"$WEB_LOG" 2>&1 &
    echo $! >"$WEB_PID_FILE"
    sleep 1
    if _pid_running "$WEB_PID_FILE"; then
        echo "web:     started (pid $(cat "$WEB_PID_FILE")) - http://$HOST:$PORT (log: $WEB_LOG)"
    else
        echo "web:     failed to start - check $WEB_LOG"
        rm -f "$WEB_PID_FILE"
        exit 1
    fi
}

start_worker() {
    rm -f "$WORKER_DISABLED"  # an explicit start always means "I want this running"
    if _pid_running "$WORKER_PID_FILE"; then
        echo "worker:  already running (pid $(cat "$WORKER_PID_FILE"))"
        return
    fi
    local strays; strays="$(_stray_workers | tr '\n' ' ')"
    if [ -n "${strays// /}" ]; then
        echo "worker:  REFUSING to start - an untracked arq worker is already running (pid(s): ${strays% })."
        echo "         Two workers against one Redis both claim jobs, which double-bills a run."
        echo "         Check it with: ps -fp ${strays%% *}   then kill it once its batch has finished."
        exit 1
    fi
    _rotate "$WORKER_LOG"
    _redis_check
    nohup "$ARQ" app.worker.WorkerSettings >>"$WORKER_LOG" 2>&1 &
    echo $! >"$WORKER_PID_FILE"
    sleep 1
    if _pid_running "$WORKER_PID_FILE"; then
        echo "worker:  started (pid $(cat "$WORKER_PID_FILE")) (log: $WORKER_LOG)"
    else
        echo "worker:  failed to start - check $WORKER_LOG"
        rm -f "$WORKER_PID_FILE"
        exit 1
    fi
}

# Wait for a pid to actually exit, escalating to SIGKILL. arq treats SIGTERM
# as a GRACEFUL shutdown and waits for ongoing jobs, so a worker mid-batch can
# take a long time - or, before app/worker.py moved process_queue off the
# event loop, never exit at all. The old version killed, deleted the pid file
# and printed "stopped" unconditionally, so a still-running worker was
# forgotten and the next start launched a SECOND one alongside it. That really
# happened on 2026-09-02 and is how one paid run got executed twice.
# Seconds to wait for a graceful exit before SIGKILL. Deliberately generous:
# arq's SIGTERM waits for in-flight jobs, a tailoring batch legitimately runs
# for HOURS, and WorkerSettings sets max_tries=1 - so a SIGKILL mid-batch
# destroys a paid run that will never be retried and leaves runs.status stuck
# at 'running' with no email and no billing row. Override for an urgent stop:
#   TAILORBIRD_STOP_GRACE=10 ./manage.sh stop worker
STOP_GRACE="${TAILORBIRD_STOP_GRACE:-120}"

_kill_and_wait() {
    local pid="$1" name="$2" waited=0
    kill "$pid" 2>/dev/null || return 0
    while kill -0 "$pid" 2>/dev/null; do
        if [ "$waited" -ge "$STOP_GRACE" ]; then
            echo "$name: still alive after ${waited}s, sending SIGKILL (pid $pid)"
            echo "         WARNING: if a batch was in flight it is now lost - max_tries=1 means"
            echo "         arq will not retry it, and its run stays 'running' with no email."
            kill -9 "$pid" 2>/dev/null || true
            sleep 1
            return 0
        fi
        if [ "$waited" = 0 ]; then
            echo "$name: waiting up to ${STOP_GRACE}s for pid $pid to finish its work"
            echo "         (a tailoring batch can run for hours; check for in-flight runs first)"
        fi
        sleep 1
        waited=$((waited + 1))
    done
}

# Real, paid runs currently in the middle of tailoring - checked before ever
# stopping the worker, so a stop/restart cannot silently kill money mid-batch.
# One row per line: request_id, account_slug, created_at, tab-separated.
# Never checked for "web": the FastAPI process never runs a batch itself
# (arq does), so restarting web is always safe regardless of what the worker
# is doing.
_active_runs() {
    [ -x ./venv/bin/python3 ] || return 0
    ./venv/bin/python3 - <<'PY' 2>/dev/null
import sys
sys.path.insert(0, ".")
try:
    from app.db import get_connection
    conn = get_connection()
    for r in conn.execute(
        "SELECT request_id, account_slug, created_at FROM runs WHERE status = 'running'"
    ):
        print(f"{r['request_id']}\t{r['account_slug'] or '-'}\t{r['created_at']}")
    conn.close()
except Exception:
    pass  # a check that cannot run must not be mistaken for "nothing running"
PY
}

start_fitworker() {
    rm -f "$FITWORKER_DISABLED"
    echo "enabled on $(date '+%Y-%m-%d %H:%M:%S')" >"$FITWORKER_ENABLED"
    if _pid_running "$FITWORKER_PID_FILE"; then
        echo "fitworker: already running (pid $(cat "$FITWORKER_PID_FILE"))"
        return
    fi
    _rotate "$FITWORKER_LOG"
    nohup "$ARQ" app.worker.FitWorkerSettings >>"$FITWORKER_LOG" 2>&1 &
    echo $! >"$FITWORKER_PID_FILE"
    sleep 1
    if _pid_running "$FITWORKER_PID_FILE"; then
        echo "fitworker: started (pid $(cat "$FITWORKER_PID_FILE")) (log: $FITWORKER_LOG)"
    else
        echo "fitworker: failed to start - check $FITWORKER_LOG"
        rm -f "$FITWORKER_PID_FILE"
        exit 1
    fi
}

stop_one() {
    local name="$1" pid_file="$2" disabled_file="$3"
    # Refuses by default rather than the old behaviour of waiting STOP_GRACE
    # seconds and SIGKILLing anyway - a real batch can run for hours, so a
    # 120s grace period was never actually protection, just a warning right
    # before the kill. WorkerSettings sets max_tries=1, so a killed batch is
    # never retried: it stays 'running' forever with no PDFs, no email and no
    # billing row, after its main-model calls are already paid for.
    if [ "$name" = "worker" ] && [ "${FORCE_STOP:-0}" != "1" ]; then
        local active; active="$(_active_runs)"
        if [ -n "$active" ]; then
            echo "worker: REFUSING to stop - a paid run is in progress:"
            echo "$active" | while IFS=$'\t' read -r rid acct created; do
                echo "    $rid   account=$acct   started=$created"
            done
            echo "        A tailoring run can take hours, and a killed one is never retried and"
            echo "        never billed correctly. Wait for it to finish (check the Applications tab"
            echo "        or 'select status from runs where status=\"running\"'), or if you accept"
            echo "        losing it, override with: FORCE_STOP=1 $0 $CMD $TARGET"
            exit 1
        fi
    fi
    # Past the safety guard above, so this is a real, intentional stop -
    # record it so `boot` (see below) leaves this target down across a
    # reboot instead of bringing it back, until the next explicit `start`.
    # Written whether or not the process was actually running, same as
    # job-scrape's manage.sh does for its own dashboard.
    echo "stopped by hand on $(date '+%Y-%m-%d %H:%M:%S')" >"$disabled_file"
    if _pid_running "$pid_file"; then
        local pid; pid="$(cat "$pid_file")"
        _kill_and_wait "$pid" "$name"
        # Liveness check BEFORE removing the pid file. In the one case this
        # guard exists for (survived SIGTERM and SIGKILL), deleting it first
        # threw away the only record of a process that is still consuming
        # jobs, so `status` would then report "not running" while it ran on -
        # the same blind spot that let two workers double-execute a paid run.
        if kill -0 "$pid" 2>/dev/null; then
            echo "$name: FAILED to stop (pid $pid still alive) - pid file kept so status still sees it"
            exit 1
        fi
        rm -f "$pid_file"
        echo "$name: stopped"
    else
        echo "$name: not running"
        rm -f "$pid_file"
    fi
}

# Any worker for THIS repo that manage.sh has lost track of. Two arq workers
# against one Redis both claim jobs, which is how a run gets executed twice.
#
# Deliberately NOT `pgrep -f "arq app.worker.WorkerSettings"`: -f matches the
# whole command line of every process, including the shell that is running the
# pgrep itself, so it reports a phantom worker every time. Matching the real
# interpreter path and requiring "arq" as its own argument is exact.
_stray_workers() {
    ps -eo pid=,args= 2>/dev/null | awk -v venv="$PWD/venv/bin/" '
        $2 ~ "^" venv && index($0, "arq") && index($0, "app.worker.WorkerSettings") { print $1 }
    '
}

# Keep a log from growing without bound. No logrotate/sudo needed.
_rotate() {
    local f="$1" max=$((20 * 1024 * 1024))
    [ -f "$f" ] || return 0
    local size; size=$(stat -c %s "$f" 2>/dev/null || echo 0)
    if [ "$size" -gt "$max" ]; then
        mv "$f" "$f.1"
        echo "rotated $(basename "$f") ($((size / 1024 / 1024))MB) to $(basename "$f").1"
    fi
}

status_one() {
    local name="$1" pid_file="$2" disabled_file="$3"
    if _pid_running "$pid_file"; then
        printf '%-8s running (pid %s)\n' "$name:" "$(cat "$pid_file")"
    else
        printf '%-8s stopped\n' "$name:"
    fi
    if [ -f "$disabled_file" ]; then
        printf '         autostart OFF - %s (./manage.sh start %s clears this)\n' \
            "$(cat "$disabled_file" 2>/dev/null || echo 'stopped by hand')" "$name"
    fi
}

# Brings a target back up after a reboot or a crash, but does nothing while
# its .disabled marker exists - see stop_one's comment for how that marker
# gets written (an intentional `stop`) and start_web/start_worker's for how
# it gets cleared (an intentional `start`). Meant to be run from cron, both
# @reboot and on a short interval so a crash self-heals too - see the cron
# entries this file's own header block documents. Quiet when there is
# nothing to do, so a healthy cron run doesn't mail anything.
boot_one() {
    local name="$1" pid_file="$2" disabled_file="$3" start_fn="$4"
    if [ -f "$disabled_file" ]; then
        echo "$name: not starting - $(cat "$disabled_file" 2>/dev/null || echo 'stopped by hand') (./manage.sh start $name clears this)"
        return 0
    fi
    if _pid_running "$pid_file"; then
        return 0  # already up - stay quiet so a healthy cron run mails nothing
    fi
    echo "$name: down and not disabled - starting it"
    # Subshelled so a real startup failure (start_worker's stray-worker guard,
    # or start_web's own failure path, both call `exit 1`) reports and moves
    # on to the other target instead of killing this whole boot pass under
    # set -e - a dead web process is still worth bringing back even if the
    # worker's stray-worker guard trips, and vice versa.
    ( "$start_fn" ) || echo "$name: boot failed - check its log"
}

CMD="${1:-}"
TARGET="${2:-}"
[ -z "$CMD" ] && usage
if [ -n "$TARGET" ] && [ "$TARGET" != "web" ] && [ "$TARGET" != "worker" ] && [ "$TARGET" != "fitworker" ]; then
    usage
fi

case "$CMD" in
    start)
        case "$TARGET" in
            web) start_web ;;
            worker) start_worker ;;
            fitworker) start_fitworker ;;
            "") start_web; start_worker ;;
        esac
        ;;
    stop)
        case "$TARGET" in
            web) stop_one web "$WEB_PID_FILE" "$WEB_DISABLED" ;;
            worker) stop_one worker "$WORKER_PID_FILE" "$WORKER_DISABLED" ;;
            fitworker) stop_one fitworker "$FITWORKER_PID_FILE" "$FITWORKER_DISABLED"; rm -f "$FITWORKER_ENABLED" ;;
            # worker first: if it refuses because a batch is in progress, web
            # is left untouched too, instead of stopping web and then failing
            # halfway through on worker.
            "") stop_one worker "$WORKER_PID_FILE" "$WORKER_DISABLED"; stop_one web "$WEB_PID_FILE" "$WEB_DISABLED" ;;
        esac
        ;;
    restart)
        "$0" stop "$TARGET"
        "$0" start "$TARGET"
        # No target means "everything": the fit worker too when it is in use.
        # It used to be left out, and ran week old code (2026-09-25).
        if [ -z "$TARGET" ] && [ -f "$FITWORKER_ENABLED" ]; then
            "$0" stop fitworker
            "$0" start fitworker
        fi
        ;;
    boot)
        case "$TARGET" in
            web) boot_one web "$WEB_PID_FILE" "$WEB_DISABLED" start_web ;;
            worker) boot_one worker "$WORKER_PID_FILE" "$WORKER_DISABLED" start_worker ;;
            fitworker) [ -f "$FITWORKER_ENABLED" ] && boot_one fitworker "$FITWORKER_PID_FILE" "$FITWORKER_DISABLED" start_fitworker ;;
            "") boot_one web "$WEB_PID_FILE" "$WEB_DISABLED" start_web
                boot_one worker "$WORKER_PID_FILE" "$WORKER_DISABLED" start_worker
                # opt in only: never started here unless `start fitworker` was run
                if [ -f "$FITWORKER_ENABLED" ]; then boot_one fitworker "$FITWORKER_PID_FILE" "$FITWORKER_DISABLED" start_fitworker; fi ;;
        esac
        # A running fit worker whose commit, prompt version or model no longer
        # matches what is on disk and configured is restarted (app/versions.py).
        # Fit jobs are short and never retried automatically, so this is safe; the
        # tailoring worker is never restarted here, a batch may be mid-flight.
        if [ -f "$FITWORKER_ENABLED" ] && _pid_running "$FITWORKER_PID_FILE" \
                && ./venv/bin/python3 -m app.versions stale-fitworker 2>/dev/null; then
            echo "fitworker: code, prompt or model changed since it started - restarting"
            "$0" stop fitworker
            "$0" start fitworker
        fi
        ;;
    status)
        status_one web "$WEB_PID_FILE" "$WEB_DISABLED"
        status_one worker "$WORKER_PID_FILE" "$WORKER_DISABLED"
        if [ -f "$FITWORKER_ENABLED" ] || _pid_running "$FITWORKER_PID_FILE"; then
            status_one fitworker "$FITWORKER_PID_FILE" "$FITWORKER_DISABLED"
        fi
        tracked="$( [ -f "$WORKER_PID_FILE" ] && cat "$WORKER_PID_FILE" || echo "" )"
        for p in $(_stray_workers); do
            [ "$p" = "$tracked" ] || echo "WARNING: untracked arq worker running (pid $p) - see manage.sh _stray_workers"
        done
        _redis_check
        ;;
    *) usage ;;
esac
