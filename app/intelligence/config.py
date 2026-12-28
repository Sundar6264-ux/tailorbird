"""Every threshold and switch for fit intelligence, in one place.

Each value reads an environment variable (set in .env) on every call, so a
change needs a restart and nothing else, and tests can override one without
reloading modules. Nothing else in the codebase should hardcode any of these.

Rollout is the `fit_intelligence` flag in FLOCKARA_FLAGS (app/flags.py), not a
setting here; with it off nothing in app/intelligence runs.
"""

from __future__ import annotations

import os


def _int(name: str, default: int, lo: int = 0, hi: int = 10_000) -> int:
    try:
        return max(lo, min(hi, int(os.environ.get(name, default))))
    except (TypeError, ValueError):
        return default


def _bool(name: str, default: bool) -> bool:
    v = os.environ.get(name)
    return default if v is None else v.strip().lower() not in ("0", "false", "no", "off", "")


def _list(name: str, default: tuple[str, ...]) -> tuple[str, ...]:
    v = os.environ.get(name)
    if v is None:
        return default
    return tuple(x.strip() for x in v.split(",") if x.strip())


# --- which pairs are worth an AI review ------------------------------------------

def enrich_top_n() -> int:
    """Only this many of a search's top results are verified during ordinary
    search (ranks below are verified only when the person opens or sends one).
    Measured 2026-09-22: top 20 cost about 4x top 5 on real searches."""
    return _int("FIT_ENRICH_TOP_N", 5, 0, 50)


def enrich_verdicts() -> tuple[str, ...]:  # kept for configuration compatibility; no longer consulted
    """Canonical verdicts that make a pair eligible. A clear good_fit or not_fit
    stays local: the rules already settled it."""
    return _list("FIT_ENRICH_VERDICTS", ("stretch", "needs_clarification"))


def enrich_min_unresolved() -> int:
    """At least this many requirements the rules could not settle (required and
    not shown, only transferable, or unclear) before a review can add anything."""
    return _int("FIT_ENRICH_MIN_UNRESOLVED", 1, 0, 50)


def enrich_min_relative_score() -> int:
    """A search result must reach this relative fit score (0 to 100 against the
    best result of that search, Job Portal's own ranking) to be reviewed. 40 is
    Job Portal's "fair" band. Measured 2026-09-21: every rule verdict on 15 real
    jobs was needs_clarification, obvious non-fits included, so the verdict
    alone cannot keep a nurse or driver job away from the model; its search
    standing can (non-fits scored 22 to 29, real matches 40 and up)."""
    return _int("FIT_ENRICH_MIN_RELATIVE_SCORE", 0, 0, 100)


def enrich_triggers() -> tuple[str, ...]:
    """Moments allowed to start a review: search (top N results), detail (a job
    opened), tailor (a job sent to Tailorbird)."""
    return _list("FIT_ENRICH_TRIGGERS", ("search", "detail", "tailor"))


def speculative_triggers() -> tuple[str, ...]:
    """Triggers that spend money the person did not directly ask to spend, so they
    need the account's automatic analysis setting and count against the daily cap.
    'tailor' is not here: it rides on a tailoring run the person started."""
    return _list("FIT_ENRICH_SPECULATIVE", ("search", "detail"))


def auto_default() -> bool:
    """The account setting's value until the person changes it."""
    return _bool("FIT_ENRICH_AUTO_DEFAULT", False)


def daily_cap() -> int:
    """Superseded by account_daily_usd_cap (USD, reserved up front); kept so old
    .env files still parse. Not consulted."""
    return _int("FIT_ENRICH_DAILY_CAP", 40, 0, 1000)


def enrich_on_tailor() -> bool:
    """Run a missing review for eligible jobs inside a tailoring run, before the
    tailoring call, so the tailoring can use it."""
    return _bool("FIT_ENRICH_ON_TAILOR", True)


def guidance_on() -> bool:
    """Give the tailoring call the canonical fit evidence as guidance."""
    return _bool("FIT_TAILOR_GUIDANCE", True)


# --- the review call -------------------------------------------------------------

def model() -> str:
    import config as legacy_config            # vendored, flat import (app/__init__.py)
    return os.environ.get("FIT_ENRICH_MODEL", "").strip() or legacy_config.FAST_MODEL


def max_tokens() -> int:
    return _int("FIT_ENRICH_MAX_TOKENS", 4000, 1000, 16000)


def max_parallel() -> int:
    """Reviews run at once inside one background job."""
    return _int("FIT_ENRICH_PARALLEL", 3, 1, 8)


def max_attempts() -> int:
    """Paid attempts per verification, in total: the first request and at most one
    paid retry (timeout, rate limit, provider error, truncation, or one compact
    JSON correction). Re-offers of a failed pair count against the same limit."""
    return _int("FIT_ENRICH_MAX_ATTEMPTS", 2, 1, 5)


def job_timeout_seconds() -> int:
    return _int("FIT_ENRICH_JOB_TIMEOUT", 600, 60, 3600)


def fit_timeout_seconds() -> int:
    """How long to wait for Job Portal's canonical fit before carrying on without it."""
    return _int("FIT_CLIENT_TIMEOUT", 10, 1, 60)


def keep_days() -> int:
    """Cached reviews older than this are pruned."""
    return _int("FIT_ENRICH_KEEP_DAYS", 90, 1, 3650)


# --- budgets (USD), token limits, batching (2026-09-22) ---------------------------

def _float(name: str, default: float, lo: float = 0.0, hi: float = 1000.0) -> float:
    try:
        return max(lo, min(hi, float(os.environ.get(name, default))))
    except (TypeError, ValueError):
        return default


def account_daily_usd_cap() -> float:
    """Most an account's verifications may cost per local day, reserved up front."""
    return _float("FIT_ENRICH_ACCOUNT_DAILY_USD_CAP", 0.25)


def global_daily_usd_cap() -> float:
    """Most all verifications together may cost per local day on this server.
    Environment specific: set it in .env; the default is deliberately small."""
    return _float("FIT_ENRICH_GLOBAL_DAILY_USD_CAP", 2.00)


def max_input_tokens() -> int:
    """Input budget per verification request; uncited evidence is trimmed to fit
    (evidence the rules cited is never trimmed). Measured on real postings and a
    real 142 line resume (2026-09-22): an untrimmed batch of five is about 11,000
    estimated tokens, so 12,000 keeps the evidence whole. A lower value silently
    starves the verifier of evidence: at 4,000 a batch kept 12 of 142 lines."""
    return _int("FIT_ENRICH_MAX_INPUT_TOKENS", 12000, 1500, 60000)


def max_output_tokens() -> int:
    """Output ceiling per verification request (compact JSON only). Measured: about
    90 tokens a job with the fast model, so a batch of five needs about 450."""
    return _int("FIT_ENRICH_MAX_OUTPUT_TOKENS", 1200, 300, 16000)


def batch_size() -> int:
    """Uncached jobs verified in one request."""
    return _int("FIT_ENRICH_BATCH_SIZE", 5, 1, 10)


def prompt_version() -> str:
    """Part of the cache key: a new verification prompt re-verifies. v2.2
    (2026-09-22): evidence the rules cited is never trimmed from the prompt."""
    return "v2.2"


def fit_queue_name() -> str:
    """Verification runs on its own arq queue and worker, so it can never take a
    tailoring run's worker slot (tailoring stays on the default queue)."""
    return os.environ.get("FIT_QUEUE_NAME", "arq:fit").strip() or "arq:fit"


def fit_worker_concurrency() -> int:
    return _int("FIT_WORKER_CONCURRENCY", 2, 1, 8)


def provider_failure_window_minutes() -> int:
    return _int("FIT_PROVIDER_WINDOW_MINUTES", 15, 1, 240)


def provider_failure_threshold() -> int:
    """Consecutive provider failures in the window that pause verification."""
    return _int("FIT_PROVIDER_FAILURES", 3, 1, 50)
