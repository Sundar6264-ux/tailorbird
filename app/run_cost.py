"""The whole cost of one tailoring run, for its results email and the ledger.

usage_report.fetch_actual_usage (vendored) prices only the Batches API
results, so the emailed "Actual cost" left out three things the same run paid
for (owner report, 2026-09-24):

* instant mode: every call is an ordinary streamed request, there are no
  batches, so the email had no cost section at all;
* the up-front fast-model fit read (worker._fit_verdicts), one direct call per job
  when skip-poor-fit or smart effort is on;
* fit verification (app/intelligence/verify.py), which writes its own
  fit_review ledger rows.

The first two go through the run's own API client, so `metered()` wraps that
client and tallies the usage the LLM provider reports on every direct response. Batch
calls (messages.batches.*) pass straight through and are still priced from
their results, so nothing is counted twice. Fit verification builds its own
client, so its ledger rows are collected instead (`collect_fit_rows`).
"""

from __future__ import annotations

import contextvars
import re
import threading

import cost_model  # vendored, flat import

# Ledger row ids of fit verification reservations made while a run is being
# prepared. budget.reserve appends to the list when one is set; asyncio.to_thread
# copies the context, so the verification thread sees the run's list.
fit_rows: contextvars.ContextVar[list | None] = contextvars.ContextVar("run_fit_rows", default=None)


def _family(model: str | None) -> str:
    return "fast" if "haiku" in (model or "").lower() else "main"


# A 5-minute cache write costs 1.25x base input, a 1-hour one 2x (the LLM provider's
# published rates). cost_model.CACHE_WRITE_MULTIPLIER is the 1-hour rate, right
# for the batches (keyword match and tailoring always write with ttl "1h"), but
# the direct fit read (llm_service.match_keywords) writes with the 5-minute
# default and was priced at 2x (found 2026-10-01). Direct responses report the
# split in usage.cache_creation, so each part is priced at its own rate.
CACHE_WRITE_5M_MULTIPLIER = 1.25


def _price(totals: dict, family: str) -> float:
    """Full (non batch) price, the same formula as usage_report._cost without its discount."""
    inp = cost_model.FAST_INPUT if family == "fast" else cost_model.MAIN_INPUT
    out = cost_model.FAST_OUTPUT if family == "fast" else cost_model.MAIN_OUTPUT
    write_5m = totals.get("cache_write_5m", 0)
    return (totals["input"] * inp + totals["output"] * out
            + (totals["cache_write"] - write_5m) * cost_model.CACHE_WRITE_MULTIPLIER * inp
            + write_5m * CACHE_WRITE_5M_MULTIPLIER * inp
            + totals["cache_read"] * cost_model.CACHE_READ_MULTIPLIER * inp) / 1e6


class Meter:
    """Token totals of every direct (non batch) response, per model family."""

    def __init__(self):
        self._lock = threading.Lock()
        self.totals = {f: {"input": 0, "output": 0, "cache_write": 0, "cache_read": 0, "cache_write_5m": 0}
                       for f in ("fast", "main")}
        self.calls = 0

    def add(self, message) -> None:
        u = getattr(message, "usage", None)
        if u is None:
            return
        with self._lock:
            t = self.totals[_family(getattr(message, "model", None))]
            t["input"] += getattr(u, "input_tokens", 0) or 0
            t["output"] += getattr(u, "output_tokens", 0) or 0
            t["cache_write"] += getattr(u, "cache_creation_input_tokens", 0) or 0
            t["cache_read"] += getattr(u, "cache_read_input_tokens", 0) or 0
            # The TTL split; without it every write keeps the 1-hour price.
            t["cache_write_5m"] += getattr(getattr(u, "cache_creation", None), "ephemeral_5m_input_tokens", 0) or 0
            self.calls += 1

    def cost(self, family: str) -> float:
        return _price(self.totals[family], family)


class _Stream:
    def __init__(self, inner, meter: Meter):
        self._inner, self._meter, self._stream = inner, meter, None

    def __enter__(self):
        self._stream = self._inner.__enter__()
        return self

    def __exit__(self, *exc):
        return self._inner.__exit__(*exc)

    def get_final_message(self):
        message = self._stream.get_final_message()
        self._meter.add(message)
        return message

    def __getattr__(self, name):
        return getattr(self._stream, name)


class _Messages:
    def __init__(self, inner, meter: Meter):
        self._inner, self._meter = inner, meter

    def create(self, *a, **k):
        message = self._inner.create(*a, **k)
        self._meter.add(message)
        return message

    def stream(self, *a, **k):
        return _Stream(self._inner.stream(*a, **k), self._meter)

    def __getattr__(self, name):             # batches, count_tokens, ...
        return getattr(self._inner, name)


class _Client:
    def __init__(self, inner, meter: Meter):
        self._inner, self.messages = inner, _Messages(inner.messages, meter)

    def __getattr__(self, name):
        return getattr(self._inner, name)


def metered(client, meter: Meter):
    return _Client(client, meter)


def collect_fit_rows(row_ids: list) -> float:
    """What the run's fit verification cost, from its own ledger rows (released ones are gone)."""
    if not row_ids:
        return 0.0
    from app.db import get_connection
    conn = get_connection()
    try:
        marks = ",".join("?" * len(row_ids))
        return float(conn.execute(f"SELECT COALESCE(SUM(cost_usd), 0) FROM usage_events WHERE id IN ({marks})",
                                  list(row_ids)).fetchone()[0])
    finally:
        conn.close()


def combine(batch_usage: dict | None, meter: Meter, fit_cost: float, succeeded: int, instant: bool,
            had_batches: bool = False) -> dict | None:
    """One usage dict in usage_report's shape, covering the whole run.

    fast/main token counts and costs add the batch results and the direct
    calls; total_cost adds fit verification on top. `tailoring_cost` is the part
    the tailor_run ledger line records (fit verification has its own rows).
    The extra keys are read by `report_with_run_total` and ignored by the
    vendored email code. None when nothing at all was measured, and when the
    run had batches whose results could not be read: a total without them
    would understate the run, so the caller keeps its old fallback."""
    if batch_usage is None and (had_batches or (not meter.calls and not fit_cost)):
        return None
    zero = {"input": 0, "output": 0, "cache_write": 0, "cache_read": 0}
    out = {"skipped_results": (batch_usage or {}).get("skipped_results", 0)}
    for f in ("fast", "main"):
        b = (batch_usage or {}).get(f) or zero
        out[f] = {k: b.get(k, 0) + meter.totals[f][k] for k in zero}
        out[f"{f}_cost"] = (batch_usage or {}).get(f"{f}_cost", 0.0) + meter.cost(f)
    out["tailoring_cost"] = out["fast_cost"] + out["main_cost"]
    out["fit_verification_cost"] = fit_cost
    out["total_cost"] = out["tailoring_cost"] + fit_cost
    out["per_resume_cost"] = out["total_cost"] / succeeded if succeeded else None
    out["run_instant"] = instant
    out["run_mixed"] = bool(meter.calls) and batch_usage is not None
    out["run_measured"] = True
    return out


_VENDORED_HEADING = re.compile(r"^Cost & token usage \(actual, from the LLM provider.*\):$", re.M)
_VENDORED_TOTAL = re.compile(r"^  Total: ", re.M)


def report_with_run_total(original):
    """Wrap email_service._build_report: when the usage dict came from
    combine(), say what the prices include and list fit verification, so the
    lines add up to the Total the vendored code prints."""
    def _build_report(*args, **kwargs):
        text = original(*args, **kwargs)
        usage = kwargs.get("usage") if "usage" in kwargs else (args[7] if len(args) > 7 else None)
        if not usage or not usage.get("run_measured"):
            return text
        if usage.get("run_instant"):
            heading = "Cost & token usage for the whole run (actual, from the LLM provider's reported usage, instant mode at full price):"
        elif usage.get("run_mixed"):
            heading = ("Cost & token usage for the whole run (actual, from the LLM provider's reported usage; batch calls at batch "
                       "price, the up-front fit read at full price):")
        else:
            heading = "Cost & token usage for the whole run (actual, from the LLM provider's reported usage, batch price):"
        text = _VENDORED_HEADING.sub(lambda _m: heading, text, count=1)
        if usage.get("fit_verification_cost"):
            text = _VENDORED_TOTAL.sub(
                lambda _m: f"  Fit verification (the fast model, full price):                    -> ${usage['fit_verification_cost']:.4f}\n"
                           "  Total: ", text, count=1)
        return text
    return _build_report
