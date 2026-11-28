"""Free, local near-duplicate detection for job descriptions - no API calls,
extends the vendored duplicate skip (batch_runner.py calling into
jd_index.py's fingerprint(), which is only whitespace/case-normalized exact
matching) to also catch the same job reposted across different job boards
with different surrounding boilerplate - a LinkedIn listing and the same
role on the company's own careers page often share the entire real JD but
wrap it in different headers/footers/disclaimer text, which an exact hash
treats as two unrelated jobs.

Deliberately NOT calling any API for this - word-overlap similarity is
free and instant, which matters since this is a cost-SAVING feature; an
API call to judge whether two jobs are duplicates would eat into the very
savings it's trying to create.
"""

from __future__ import annotations

import re

_WORD_RE = re.compile(r"[a-z0-9]+")

# Word-overlap similarity (Jaccard: shared words / all distinct words across
# both texts) rather than a straight sequence/character diff - robust to two
# postings having the same real content in a different order, or wrapped in
# boilerplate of different length, which shifts everything out of alignment
# for a position-sensitive diff but barely moves a pure word-overlap score.
SIMILARITY_THRESHOLD = 0.90

# Below this many characters, word overlap stops being meaningful - a short
# JD is mostly a handful of common words anyway ("senior", "engineer",
# "remote"), so two genuinely different short postings can easily clear a
# 90% overlap by accident. Skipping comparison entirely below this length is
# safer than a false positive, which would silently drop a real job from a
# run with no easy way to notice.
MIN_COMPARABLE_LENGTH = 200


def _token_set(text: str) -> set[str]:
    return set(_WORD_RE.findall(text.lower()))


def similarity(a: str, b: str) -> float:
    """Jaccard similarity of the two texts' word sets, 0.0 (nothing shared)
    to 1.0 (identical vocabulary)."""
    tokens_a, tokens_b = _token_set(a), _token_set(b)
    if not tokens_a or not tokens_b:
        return 0.0
    return len(tokens_a & tokens_b) / len(tokens_a | tokens_b)


def find_near_duplicate(jd_text: str, candidates: list[tuple[str, str]]) -> str | None:
    """candidates is [(label, jd_text), ...] - already-seen jobs to compare
    against (earlier jobs in the same batch, or this account's own prior
    history). Returns the label of the first candidate `jd_text` is a near-
    duplicate of, or None if it looks like a genuinely different job.

    Both texts have to individually clear MIN_COMPARABLE_LENGTH - a long new
    JD compared against a short stored one (or vice versa) is skipped rather
    than risking a false positive on too little real content.
    """
    if len(jd_text) < MIN_COMPARABLE_LENGTH:
        return None
    for label, other_text in candidates:
        if len(other_text) < MIN_COMPARABLE_LENGTH:
            continue
        if similarity(jd_text, other_text) >= SIMILARITY_THRESHOLD:
            return label
    return None
