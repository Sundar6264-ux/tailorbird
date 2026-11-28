"""Which (resume, job) pairs get a paid verification. Pure and deterministic:
every number comes from app/intelligence/config.py.

Engine v2's preliminary verdict is not trusted to decide this (it is what
verification checks), so eligibility is about the moment, not the verdict:

  tailor   every job sent to Tailorbird is verified before tailoring (unless cached)
  detail   a job the person opened (selected) is verified on demand
  search   only the top FIT_ENRICH_TOP_N results of a search (5 by default);
           ranks below are never verified during ordinary search

Speculative triggers (search, detail) also need the account's automatic setting,
and every paid call needs room under the USD caps (checked at reservation).
"""

from __future__ import annotations

from dataclasses import dataclass

from app.intelligence import config


@dataclass
class Decision:
    eligible: bool
    reason: str


def decide(fit: dict | None, trigger: str, *, rank: int | None = None, auto_on: bool = False,
           used_today: int = 0, has_key: bool = True, relative_score: int | None = None) -> Decision:
    if trigger not in config.enrich_triggers():
        return Decision(False, "trigger_off")
    if not fit:
        return Decision(False, "no_fit")
    if trigger == "search" and (rank is None or rank > config.enrich_top_n()):
        return Decision(False, "outside_top_n")
    if trigger == "search" and config.enrich_min_relative_score() and (
            relative_score is None or relative_score < config.enrich_min_relative_score()):
        return Decision(False, "weak_match")
    if trigger in config.speculative_triggers() and not auto_on:
        return Decision(False, "not_opted_in")
    if not has_key:
        return Decision(False, "no_key")
    return Decision(True, "eligible")
