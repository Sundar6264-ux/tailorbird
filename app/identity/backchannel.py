"""Signed server to server notices to Job Portal: kill its Flockara sessions for
one account, or delete an account Flockara created. Best effort with a retry
queue, because a product being briefly down must not block an admin action."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import time

import httpx

from app import settings
from app.identity import oauth, store

_log = logging.getLogger("tailorbird.identity.backchannel")


def sign(secret: str, timestamp: str, body: bytes) -> str:
    return hmac.new(secret.encode(), timestamp.encode() + b"." + body, hashlib.sha256).hexdigest()


def _post(url: str, headers: dict, body: bytes) -> int:
    r = httpx.post(url, content=body, headers=headers, timeout=5.0, follow_redirects=False)
    return r.status_code


def _send(action: str, legacy_user_id) -> bool:
    secret = oauth.derive_secret("backchannel")
    if not secret:
        return False
    body = json.dumps({"action": action, "user": legacy_user_id}, sort_keys=True).encode()
    ts = str(int(time.time()))
    headers = {"content-type": "application/json", "x-flockara-timestamp": ts,
               "x-flockara-signature": sign(secret, ts, body)}
    try:
        return _post(f"{settings.JOBPORTAL_INTERNAL_URL}/flockara/backchannel", headers, body) == 200
    except Exception:  # noqa: BLE001
        _log.warning("job portal back channel %s failed", action)
        return False


def notify_jobportal(action: str, legacy_user_id) -> None:
    """action: 'revoke' (drop Flockara sessions), 'delete' (remove a provisioned account),
    'job_status' (app/workspace/jp_sync.py) or 'fit_enrichment' (app/intelligence/enrich.py),
    the last two carrying a JSON payload in place of the account id."""
    if not _send(action, legacy_user_id):
        store.queue_cleanup("jobportal", action, json.dumps(legacy_user_id) if isinstance(legacy_user_id, dict) else legacy_user_id)


def sweep_cleanup() -> int:
    """Retry queued notices. Returns how many completed."""
    done = 0
    for row in store.pending_cleanup():
        user = json.loads(row["legacy_user_id"]) if row["action"] in ("job_status", "fit_enrichment") else row["legacy_user_id"]
        ok = _send(row["action"], user) if row["product"] == "jobportal" else True
        store.finish_cleanup(row["id"], ok)
        done += int(ok)
    return done
