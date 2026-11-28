"""What each running service is actually running (2026-09-26).

On 2026-09-25 the fit worker was found still running code from before a week of
changes, because `manage.sh restart` did not include it. A stale worker is
invisible until results look wrong, so every Tailorbird process now records, at
start, the Git commit it loaded, the verification prompt version, the model and
its start time (`.run/<service>.version.json`). `report()` compares those with
the code on disk now and with Job Portal's engine, and says whether everything
matches. Shown at /admin/versions (administrators) and as JSON at
/admin/versions.json; `manage.sh boot` restarts a fit worker whose commit or
model no longer matches (fit jobs are short and a verification is never retried
automatically, so a restart costs nothing).
"""

from __future__ import annotations

import json
import os
import subprocess
from datetime import datetime, timezone
from pathlib import Path

from app import settings  # noqa: F401 - loads .env, so a fresh process sees the configured model

ROOT = Path(__file__).resolve().parent.parent
RUN = ROOT / ".run"
SERVICES = ("web", "worker", "fitworker")


def _git(*args: str, cwd: Path = ROOT) -> str:
    try:
        return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, timeout=5).stdout.strip()
    except Exception:  # noqa: BLE001 - a missing git must never stop a service starting
        return ""


def disk_commit() -> str:
    """The commit checked out on disk right now."""
    return _git("rev-parse", "HEAD")


def disk_dirty() -> bool:
    """Tracked files changed since that commit (the running code may differ from it)."""
    return bool(_git("status", "--porcelain", "--untracked-files=no"))


def fit_settings() -> dict:
    from app.intelligence import config
    return {"prompt_version": config.prompt_version(), "model": config.model()}


def record(service: str) -> dict:
    """Called once when a service starts. Never raises."""
    info = {"service": service, "pid": os.getpid(), "commit": disk_commit(), "dirty": disk_dirty(),
            "started_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
    try:
        info.update(fit_settings())
    except Exception:  # noqa: BLE001
        pass
    try:
        RUN.mkdir(exist_ok=True)
        tmp = RUN / f"{service}.version.json.tmp"
        tmp.write_text(json.dumps(info))
        tmp.replace(RUN / f"{service}.version.json")
    except OSError:
        pass
    return info


def _alive(pid) -> bool:
    try:
        os.kill(int(pid), 0)
        return True
    except (OSError, TypeError, ValueError):
        return False


def _read(service: str) -> dict | None:
    try:
        info = json.loads((RUN / f"{service}.version.json").read_text())
    except (OSError, ValueError):
        return None
    info["running"] = _alive(info.get("pid"))
    return info


def jobportal_version() -> dict | None:
    """Job Portal's commit and fit engine version, over the signed fit channel."""
    from app.intelligence import fit_client
    return fit_client.version()


def report(*, jobportal: bool = True) -> dict:
    """Every service, what it runs, and whether it all agrees with the code on disk."""
    head = disk_commit()
    want = {}
    try:
        want = fit_settings()
    except Exception:  # noqa: BLE001
        pass
    services = []
    for name in SERVICES:
        info = _read(name) or {"service": name, "running": False}
        problems = []
        if not info.get("running"):
            problems.append("not running")
        elif info.get("commit") != head:
            problems.append("running an older commit; restart it")
        if info.get("running") and name in ("worker", "fitworker"):
            for key in ("prompt_version", "model"):
                if want.get(key) and info.get(key) != want[key]:
                    problems.append(f"{key.replace('_', ' ')} changed since it started; restart it")
        info["problems"] = problems
        services.append(info)
    out = {"disk_commit": head, "disk_dirty": disk_dirty(), "services": services, **{f"current_{k}": v for k, v in want.items()}}
    if jobportal:
        jp = jobportal_version()
        out["jobportal"] = jp or {"problems": ["not reachable"]}
    jp = out.get("jobportal") or {}
    # Job Portal counts too: it reports its own problems (an older commit than on
    # its disk); before 2026-09-29 only a missing answer was noticed.
    out["all_match"] = all(not s["problems"] for s in services) and not (
        jobportal and (not jp.get("commit") or jp.get("problems")))
    return out


def stale_fitworker() -> bool:
    """True when the fit worker should be restarted: its code, prompt version or
    model no longer matches what is on disk and configured. Used by manage.sh."""
    info = _read("fitworker")
    if not info or not info.get("running"):
        return False
    if info.get("commit") != disk_commit():
        return True
    want = fit_settings()
    return any(info.get(k) != want.get(k) for k in ("prompt_version", "model"))


if __name__ == "__main__":
    import sys
    if sys.argv[1:] == ["stale-fitworker"]:
        sys.exit(0 if stale_fitworker() else 1)
    print(json.dumps(report(), indent=2))
