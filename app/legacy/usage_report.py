"""Real, post-hoc token usage and cost for a finished bulk run — pulled
directly from each batch's actual results, not cost_model.py's pre-run
estimate. Used by bulk_runner to attach a cost breakdown to the email report
(see email_service._build_report).

Reuses cost_model.py's pricing constants (SONNET_INPUT/OUTPUT, HAIKU_INPUT/
OUTPUT, CACHE_WRITE_MULTIPLIER, CACHE_READ_MULTIPLIER, BATCH_DISCOUNT) rather
than duplicating them, so a price change only has to happen in one place.
"""

import cost_model

# batch_runner.py's own label strings determine which model a batch used:
# every tailoring-phase label contains "tailor" ("tailor cache warm-up",
# "tailor N remaining", "tailor retry (lower effort)"); every other phase
# (keyword-match, rescore) is Haiku. See batch_runner.process_queue.
_PRICES = {
    "haiku": {"input": cost_model.HAIKU_INPUT, "output": cost_model.HAIKU_OUTPUT},
    "sonnet": {"input": cost_model.SONNET_INPUT, "output": cost_model.SONNET_OUTPUT},
}


def _model_for_label(label: str) -> str:
    return "sonnet" if "tailor" in label.lower() else "haiku"


def _empty_totals() -> dict:
    return {"input": 0, "output": 0, "cache_write": 0, "cache_read": 0}


def _cost(totals: dict, model: str) -> float:
    p = _PRICES[model]
    full_price = (
        totals["input"] * p["input"] / 1e6
        + totals["output"] * p["output"] / 1e6
        + totals["cache_write"] * (cost_model.CACHE_WRITE_MULTIPLIER * p["input"]) / 1e6
        + totals["cache_read"] * (cost_model.CACHE_READ_MULTIPLIER * p["input"]) / 1e6
    )
    return full_price * cost_model.BATCH_DISCOUNT


def fetch_actual_usage(batches: list[dict], api_client, succeeded_jobs: int) -> dict | None:
    """Real usage/cost for every batch in a finished run's batch list.

    batches is state["batches"] from bulk_runner — [{"id", "label",
    "requests"}, ...], already recorded during the run via
    recover_batch.batch_record. Returns None (rather than a zeroed dict) if
    NOTHING could be fetched at all, so the caller can omit the section
    entirely instead of showing a misleading all-zero cost.

    Best-effort per batch: one batch's results failing to fetch (network
    blip, or a batch old enough to have been purged) doesn't lose the
    others — see the try/except per batch below.
    """
    per_model: dict[str, dict] = {"haiku": _empty_totals(), "sonnet": _empty_totals()}
    fetched_any = False
    skipped = 0

    for b in batches:
        model = _model_for_label(b.get("label", ""))
        try:
            results = api_client.messages.batches.results(b["id"])
        except Exception:
            continue
        for r in results:
            fetched_any = True
            if r.result.type != "succeeded":
                skipped += 1
                continue
            u = r.result.message.usage
            t = per_model[model]
            t["input"] += u.input_tokens
            t["output"] += u.output_tokens
            t["cache_write"] += getattr(u, "cache_creation_input_tokens", 0) or 0
            t["cache_read"] += getattr(u, "cache_read_input_tokens", 0) or 0

    if not fetched_any:
        return None

    haiku_cost = _cost(per_model["haiku"], "haiku")
    sonnet_cost = _cost(per_model["sonnet"], "sonnet")
    total_cost = haiku_cost + sonnet_cost

    return {
        "haiku": per_model["haiku"],
        "sonnet": per_model["sonnet"],
        "haiku_cost": haiku_cost,
        "sonnet_cost": sonnet_cost,
        "total_cost": total_cost,
        "per_resume_cost": total_cost / succeeded_jobs if succeeded_jobs else None,
        "skipped_results": skipped,
    }
