"""Cost reservation for fit verification.

Before any paid call the worst case (estimated input tokens plus the output
ceiling, at the model's full price) is RESERVED as a fit_review ledger row with
cost_basis 'reserved', inside one write transaction that first checks the
account's and the server's spend for today against their caps. A call that
would exceed either cap is refused before anything is sent. After the call the
row is settled to 'actual' from the response's real usage, or, when the
provider never reported usage (a timeout), to 'unknown_reserved' at the
reserved amount: a timed out request may still have been billed, so it is never
recorded as free. The caps count reserved, unknown and actual rows alike.
"""

from __future__ import annotations

from datetime import datetime

from app.db import get_connection
from app.intelligence import config


class CapReached(RuntimeError):
    def __init__(self, which: str):
        super().__init__(which)
        self.which = which          # "daily_cap_reached" | "globally_capped"


def rates(model: str) -> tuple[float, float]:
    import cost_model                 # vendored, flat import
    if "haiku" in model:
        return cost_model.HAIKU_INPUT, cost_model.HAIKU_OUTPUT
    if "opus" in model:
        return getattr(cost_model, "OPUS_INPUT", cost_model.SONNET_INPUT * 2.5), getattr(cost_model, "OPUS_OUTPUT", cost_model.SONNET_OUTPUT * 2.5)
    return cost_model.SONNET_INPUT, cost_model.SONNET_OUTPUT


def estimate_tokens(text: str) -> int:
    """A conservative token estimate (3.2 characters a token for this mix of
    English, code words and JSON; real tokenization is usually lower)."""
    return int(len(text) / 3.2) + 50


def cost(model: str, input_tokens: int, output_tokens: int) -> float:
    i, o = rates(model)
    return (input_tokens * i + output_tokens * o) / 1e6


def _today() -> str:
    return datetime.now().strftime("%Y-%m-%d 00:00:00")      # usage_events.occurred_at is local time


def spent_today(account_slug: str | None = None) -> float:
    conn = get_connection()
    try:
        q = "SELECT COALESCE(SUM(cost_usd), 0) FROM usage_events WHERE kind = 'fit_review' AND occurred_at >= ?"
        args: list = [_today()]
        if account_slug:
            q += " AND account_slug = ?"
            args.append(account_slug)
        return float(conn.execute(q, args).fetchone()[0])
    finally:
        conn.close()


def headroom(account_slug: str) -> tuple[float, float]:
    """(account, global) USD left today."""
    return (config.account_daily_usd_cap() - spent_today(account_slug), config.global_daily_usd_cap() - spent_today())


def reserve(account_slug: str, amount: float, detail: str, *, account_cap: bool = True) -> int:
    """Reserve `amount` or raise CapReached. Returns the ledger row id.
    account_cap=False (verification inside a tailoring run the person started)
    checks only the global cap."""
    conn = get_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")      # serialise concurrent reservations
        mine, everyone = (float(conn.execute(
            "SELECT COALESCE(SUM(cost_usd), 0) FROM usage_events WHERE kind = 'fit_review' AND occurred_at >= ?"
            + (" AND account_slug = ?" if who else ""), [_today()] + ([who] if who else [])).fetchone()[0])
            for who in (account_slug, None))
        if everyone + amount > config.global_daily_usd_cap():
            conn.execute("ROLLBACK")
            raise CapReached("globally_capped")
        if account_cap and mine + amount > config.account_daily_usd_cap():
            conn.execute("ROLLBACK")
            raise CapReached("daily_cap_reached")
        cur = conn.execute("INSERT INTO usage_events (account_slug, occurred_at, kind, request_id, cost_usd, cost_basis, "
                           "jobs_count, detail) VALUES (?, ?, 'fit_review', NULL, ?, 'reserved', NULL, ?)",
                           (account_slug, datetime.now().strftime("%Y-%m-%d %H:%M:%S"), round(amount, 6), detail[:200]))
        conn.commit()
        from app import run_cost
        rows = run_cost.fit_rows.get()
        if rows is not None:              # inside a tailoring run: its email counts this row
            rows.append(cur.lastrowid)
        return cur.lastrowid
    finally:
        conn.close()


def settle(row_id: int, actual: float | None, *, jobs: int | None = None, detail: str | None = None) -> None:
    """actual=None: usage never came back; keep the reserved amount as 'unknown_reserved'."""
    conn = get_connection()
    try:
        if actual is None:
            conn.execute("UPDATE usage_events SET cost_basis = 'unknown_reserved', jobs_count = COALESCE(?, jobs_count), "
                         "detail = COALESCE(?, detail) WHERE id = ?", (jobs, detail, row_id))
        else:
            conn.execute("UPDATE usage_events SET cost_usd = ?, cost_basis = 'actual', jobs_count = COALESCE(?, jobs_count), "
                         "detail = COALESCE(?, detail) WHERE id = ?", (round(actual, 6), jobs, detail, row_id))
        conn.commit()
    finally:
        conn.close()


def release(row_id: int) -> None:
    """Nothing was sent (refused before the network): the reservation goes away."""
    conn = get_connection()
    try:
        conn.execute("DELETE FROM usage_events WHERE id = ? AND cost_basis = 'reserved'", (row_id,))
        conn.commit()
    finally:
        conn.close()
