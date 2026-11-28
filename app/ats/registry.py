from __future__ import annotations

from app import flags
from app.ats.ashby import AshbyAdapter
from app.ats.greenhouse import GreenhouseAdapter
from app.ats.lever import LeverAdapter
from app.ats.model import JobRef, ProviderAdapter

ADAPTERS: dict[str, ProviderAdapter] = {a.provider: a for a in (GreenhouseAdapter(), LeverAdapter(), AshbyAdapter())}


def detect(url: str) -> JobRef | None:
    """Recognise a job link. Parses only; nothing is fetched."""
    for adapter in ADAPTERS.values():
        ref = type(adapter).detect_provider(url)
        if ref:
            return ref
    return None


def adapter_for(provider: str) -> ProviderAdapter | None:
    return ADAPTERS.get(provider)


def flags_on(provider: str, *, email: str | None, identity_id: str, preview: bool) -> bool:
    """direct_apply and direct_apply_<provider> must both be on for this viewer, so one
    provider can be switched off without touching the others."""
    kw = {"email": email, "identity_id": identity_id, "preview": preview}
    return flags.enabled("direct_apply", **kw) and flags.enabled(flags.provider_flag(provider), **kw)
