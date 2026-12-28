"""The results email reports the whole run's cost, not only the batches
(owner report, 2026-09-24): instant calls, the up-front fit read and fit
verification were all left out.

    ./venv/bin/python -m unittest tests.test_run_cost
"""

from __future__ import annotations

import asyncio
import unittest
from types import SimpleNamespace

from app import run_cost, worker  # noqa: F401 - importing worker installs the report wrapper
from app.intelligence import budget
from tests.base import AppCase

import email_service  # vendored, on sys.path once app is imported


def _msg(model, i=0, o=0, cw=0, cr=0):
    return SimpleNamespace(model=model, usage=SimpleNamespace(
        input_tokens=i, output_tokens=o, cache_creation_input_tokens=cw, cache_read_input_tokens=cr))


class _FakeStream:
    def __init__(self, message):
        self.message = message

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def get_final_message(self):
        return self.message


class _FakeClient:
    def __init__(self):
        self.batches_called = False
        self.messages = SimpleNamespace(
            create=lambda **k: _msg("claude-haiku-4-5", i=1_000_000),
            stream=lambda **k: _FakeStream(_msg("claude-sonnet-5", o=100_000)),
            batches=SimpleNamespace(results=lambda bid: setattr(self, "batches_called", True) or []))


BATCH = {"fast": {"input": 10, "output": 0, "cache_write": 0, "cache_read": 0},
         "main": {"input": 0, "output": 5, "cache_write": 0, "cache_read": 0},
         "fast_cost": 0.10, "main_cost": 0.50, "total_cost": 0.60, "per_resume_cost": 0.60, "skipped_results": 0}


class Meter(unittest.TestCase):
    def test_cache_writes_are_priced_by_their_ttl(self):
        # 2026-10-01: the direct fit read writes a 5-minute cache entry (1.25x
        # base input) but every direct write was priced at the 1-hour 2x.
        m = run_cost.Meter()
        five = _msg("claude-haiku-4-5", i=1_000, o=500, cw=2_000)
        five.usage.cache_creation = SimpleNamespace(ephemeral_5m_input_tokens=2_000, ephemeral_1h_input_tokens=0)
        m.add(five)
        # the fast model $1 in / $5 out per million: 1,000 + 2,500 + 2,000 x 1.25 = 6,000 -> $0.006
        self.assertAlmostEqual(m.cost("fast"), 0.006, places=9)
        m = run_cost.Meter()
        m.add(_msg("claude-haiku-4-5", i=1_000, o=500, cw=2_000))       # no split reported: 1-hour price
        self.assertAlmostEqual(m.cost("fast"), 0.0075, places=9)      # 1,000 + 2,500 + 2,000 x 2

    def test_direct_calls_are_counted_at_full_price_and_batches_pass_through(self):
        meter = run_cost.Meter()
        client = run_cost.metered(_FakeClient(), meter)
        client.messages.create(model="x")
        with client.messages.stream(model="y") as s:
            s.get_final_message()
        client.messages.batches.results("b1")
        self.assertTrue(client._inner.batches_called)
        self.assertEqual(meter.calls, 2)
        self.assertAlmostEqual(meter.cost("fast"), 1.00)       # 1M input at $1, no batch discount
        self.assertAlmostEqual(meter.cost("main"), 1.00)      # 100k output at $10

    def test_combine_adds_direct_calls_and_fit_verification(self):
        meter = run_cost.Meter()
        meter.add(_msg("claude-haiku-4-5", i=100_000))           # $0.10 fit read
        u = run_cost.combine(dict(BATCH), meter, 0.05, succeeded=2, instant=False, had_batches=True)
        self.assertAlmostEqual(u["tailoring_cost"], 0.70)
        self.assertAlmostEqual(u["total_cost"], 0.75)
        self.assertAlmostEqual(u["per_resume_cost"], 0.375)
        self.assertEqual(u["fast"]["input"], 100_010)

    def test_instant_run_has_a_cost_and_unreadable_batches_keep_the_old_fallback(self):
        meter = run_cost.Meter()
        meter.add(_msg("claude-sonnet-5", o=100_000))
        u = run_cost.combine(None, meter, 0.0, succeeded=1, instant=True)
        self.assertAlmostEqual(u["total_cost"], 1.00)
        self.assertIsNone(run_cost.combine(None, meter, 0.0, succeeded=1, instant=False, had_batches=True))
        self.assertIsNone(run_cost.combine(None, run_cost.Meter(), 0.0, succeeded=1, instant=True))

    def test_the_report_lists_fit_verification_and_the_lines_add_up(self):
        meter = run_cost.Meter()
        u = run_cost.combine(dict(BATCH), meter, 0.05, succeeded=1, instant=False, had_batches=True)
        text = email_service._build_report("Owner", "rid", "now", {}, {}, {}, [], u)
        self.assertIn("whole run", text)
        self.assertIn("Fit verification (the fast model, full price):", text)
        self.assertIn("-> $0.0500", text)
        self.assertIn("Total: $0.6500", text)
        self.assertNotIn("\u2014 batch pricing", text)
        plain = email_service._build_report("Owner", "rid", "now", {}, {}, {}, [], dict(BATCH))
        self.assertNotIn("whole run", plain)                     # a batch only dict is left as it was


class FitRows(AppCase):
    def test_reservations_inside_a_run_are_collected_and_released_ones_drop_out(self):
        acct = self.make_legacy_account()
        rows: list = []
        token = run_cost.fit_rows.set(rows)
        try:
            async def in_thread():
                return await asyncio.to_thread(lambda: [budget.reserve(acct, 0.02, "fit verification", account_cap=False)
                                                        for _ in range(2)])
            a, b = asyncio.run(in_thread())
        finally:
            run_cost.fit_rows.reset(token)
        budget.settle(a, 0.011)
        budget.release(b)
        self.assertEqual(rows, [a, b])
        self.assertAlmostEqual(run_cost.collect_fit_rows(rows), 0.011)
        budget.reserve(acct, 0.02, "outside any run", account_cap=False)
        self.assertEqual(len(rows), 2)


if __name__ == "__main__":
    unittest.main()
