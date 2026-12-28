"""Config for the new app itself - distinct from app/legacy/config.py, which
is the vendored resume-pipeline config and stays untouched so it's a verbatim
copy. Anything the FastAPI/HTMX layer needs that the old app never had
(session signing, Redis) lives here instead of being mixed into that file.
"""

import os
import secrets
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

BASE_DIR = Path(__file__).resolve().parent.parent

REDIS_URL = os.environ.get("REDIS_URL", "redis://localhost:6379/0")

# Signs the session cookie. Generated once and cached to disk rather than
# regenerated per process start, so restarting the server doesn't invalidate
# every open session. Not committed (see .gitignore).
_SECRET_FILE = BASE_DIR / ".session_secret"


def _session_secret() -> str:
    env_value = os.environ.get("SESSION_SECRET", "").strip()
    if env_value:
        return env_value
    if _SECRET_FILE.exists():
        return _SECRET_FILE.read_text().strip()
    value = secrets.token_urlsafe(32)
    _SECRET_FILE.write_text(value)
    return value


SESSION_SECRET = _session_secret()
SESSION_COOKIE_NAME = "tb_session"

# How many tailoring runs the worker will execute at once (arq's max_jobs).
#
# Was effectively 1 before 2026-09-02, not by policy but because
# batch_runner.process_queue blocked the event loop; it now runs off the loop
# (app/worker.py's _process) so real concurrency is possible. A run is almost
# entirely network wait on the LLM provider's batch queue rather than local work -
# measured at ~119MB RSS and thousands of poll lines per run - so the ceiling
# here is about shared state, not about CPU or memory.
#
# The shared state that made concurrency unsafe is fixed: jd_index.json's
# read-modify-write is locked (app/legacy_patches.jd_index_lock), the
# truncation-retry tracking is thread-local, SQLite is in WAL mode with a 30s
# busy timeout, and session directories now carry the request_id so two runs
# of the same resume cannot collide.
#
# Override with TAILORBIRD_MAX_CONCURRENT_RUNS in .env. Keep it modest: every
# concurrent run holds an LLM batch open, and they all share whatever
# rate limit the API key they bill to has.
try:
    MAX_CONCURRENT_RUNS = max(1, int(os.environ.get("TAILORBIRD_MAX_CONCURRENT_RUNS", "5")))
except ValueError:
    MAX_CONCURRENT_RUNS = 5


# --- Flockara unified identity (see docs/workspace.md) ---------------------

# Whether cookies carry the Secure attribute. True in production (everything is
# HTTPS behind the tunnel); tests and plain http local runs turn it off.
COOKIE_SECURE = os.environ.get("FLOCKARA_COOKIE_SECURE", "1").strip() not in ("0", "false", "no")

# One shared secret between Flockara and Job Portal. Per purpose secrets are
# derived from it (identity.oauth.derive_secret) so no purpose reuses another's.
FLOCKARA_SHARED_SECRET = os.environ.get("FLOCKARA_SHARED_SECRET", "").strip()

# Public origins, used to build exact redirect URIs. Never taken from a request.
FLOCKARA_ORIGIN = os.environ.get("FLOCKARA_ORIGIN", "https://flockara.com").rstrip("/")
JOBPORTAL_ORIGIN = os.environ.get("FLOCKARA_JOBPORTAL_ORIGIN", "https://jobs.flockara.com").rstrip("/")
# Where the server itself reaches Job Portal for back channel calls. Defaults to
# the public origin; set to http://127.0.0.1:8811 to stay on the box.
JOBPORTAL_INTERNAL_URL = os.environ.get("FLOCKARA_JOBPORTAL_INTERNAL_URL", "").rstrip("/") or JOBPORTAL_ORIGIN

# Tailorbird is bring your own key only, so serving an extra account costs
# nothing. Job Portal access always waits for an administrator.
TAILORBIRD_AUTO_APPROVE = os.environ.get("FLOCKARA_TAILORBIRD_AUTO_APPROVE", "1").strip() not in ("0", "false", "no")
# Administrator accounts stay behind their legacy password.
SSO_ALLOW_ADMIN = os.environ.get("FLOCKARA_SSO_ALLOW_ADMIN", "0").strip() in ("1", "true", "yes")


# Chrome extension ids allowed to call /api/assist and to receive a session from the
# Flockara page (comma separated). Empty means the extension API answers no origin.
EXTENSION_IDS = [e.strip() for e in os.environ.get("FLOCKARA_EXTENSION_IDS", "").split(",") if e.strip()]
# Tests and local development only: allow localhost employer pages.
ASSIST_ALLOW_LOCAL = os.environ.get("FLOCKARA_ASSIST_ALLOW_LOCAL", "0").strip() in ("1", "true", "yes")
