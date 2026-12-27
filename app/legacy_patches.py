"""Runtime patches to vendored app/legacy/* behavior - never edits the
vendored files themselves (that rule has no exception), instead replaces
specific module-level functions on the already-imported vendored modules
with corrected versions, applied once at startup via apply() (called from
app/__init__.py, right after the sys.path bridge that makes `import
batch_runner`/`import claude_service`/`import jd_index`/`import config`
resolve at all).

This is the same pattern already used for app/worker.py's monkeypatch of
email_service._send (fixing the missing-blank-line bug) and its read of
batch_runner._custom_id - "never edited" means the vendored file's own
contents, not what app-owned code is allowed to call into or override.
Patching a plain module-level function this way works even for callers
INSIDE the vendored module itself: an unqualified call like
`_retry_effort(effort)` inside batch_runner.py resolves that name from
batch_runner's own module globals at call time, not at the point the
calling function was defined - so replacing the attribute on the module
object (`batch_runner._retry_effort = fixed_fn`) is enough to redirect every
caller, not just ones reached through `batch_runner.foo(...)` from outside.

Each patch below was found by a real ultrareview pass (2026-08-30) against a
scratch branch of just the tailoring/rescore/cost/duplicate-detection
pipeline, verified against the vendored source before being applied here,
and re-verified against the fixed version afterward - see each function's
own docstring for the specific bug and how it was confirmed.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import threading
import time
from datetime import datetime
from contextlib import contextmanager
from pathlib import Path

import anthropic

import batch_runner
import claude_service
import config
import cost_model
import jd_index
import pdf_renderer
import usage_report


def _fixed_score_summary(scores: dict) -> str:
    """Fixes batch_runner.score_summary's "not tailored" mislabel.

    The original's non-C2C branch says "job fit N, not tailored" any time
    there's no after-score, without checking WHY - but that branch is only
    ever reached for jobs that DID get tailored and DO have a PDF (this
    function is only called from print_summary/job_report_lines, which only
    ever iterate `succeeded`). --no-rescore (or SCORE_AFTER_TAILORING=0,
    this app's own default - see CLAUDE.md's "Cost-saving defaults") leaves
    every succeeded job's after-score empty, so a normal, working, tailored
    resume gets reported as "not tailored" in both the CLI summary and the
    emailed batch report - self-contradicting the PDF path and page count
    printed on the very same line. Mirrors the C2C branch immediately above
    it in the original, which already gets this right ("tailored (fit score
    off)" instead of "not tailored" when hidden=True).
    """
    hidden = bool(scores.get("before_hidden"))
    ats = (scores.get("after") or {}).get("match_score")
    if hidden:
        return f"ATS {ats}" if ats is not None else "tailored (fit score off)"
    fit = (scores.get("before") or {}).get("match_score", "?")
    if ats is None:
        return f"tailored (job fit {fit}, rescore skipped)"
    return f"ATS {ats} (job fit {fit})"


def _fixed_retry_effort(active_effort: str | None) -> str | None:
    """Fixes batch_runner._retry_effort ignoring config.TAILOR_EFFORT.

    The original resolves an unrecognized/None active_effort to "high"
    unconditionally - correct only when TAILOR_EFFORT is genuinely unset.
    When an operator sets TAILOR_EFFORT=low or =medium in .env (a real,
    documented cost lever - see CLAUDE.md's "Cost-saving defaults"),
    process_queue still passes the raw, unresolved effort=None into this
    function, so a truncation retry silently steps UP in effort (low ->
    medium) instead of down, burning MORE thinking tokens on the same
    max_tokens ceiling that just truncated - the opposite of what a
    truncation retry exists to do. Resolves through config.TAILOR_EFFORT
    first, the same fallback claude_service._output_config itself already
    uses, so the step-down reflects the effort actually sent to the API.
    """
    levels = cost_model.EFFORT_LEVELS  # ("low", "medium", "high", "xhigh", "max")
    resolved = active_effort if active_effort is not None else config.TAILOR_EFFORT
    current = resolved if resolved in levels else "high"
    idx = levels.index(current)
    return levels[idx - 1] if idx > 0 else None


def _fixed_response_json(response) -> dict:
    """Fixes claude_service._response_json's uncaught StopIteration.

    `next(b.text for b in response.content if b.type == "text")` with no
    default raises StopIteration (not caught by batch_runner._result_json's
    `except (RuntimeError, json.JSONDecodeError)`) if a succeeded response
    has no text block at all (empty content, or thinking/tool_use blocks
    only - possible on stop_reasons other than the two already handled
    above). An uncaught StopIteration inside process_queue's per-job loop
    aborts the ENTIRE batch, discarding every remaining already-paid job
    rather than failing just that one job - exactly the failure mode the
    max_tokens/refusal branches immediately above already guard against, and
    the same shape batch_runner._salvage_result already defends with its own
    try/except a few dozen lines away. Raising a real RuntimeError instead
    lets it flow through the existing salvage/per-job-failure path.
    """
    if response.stop_reason == "max_tokens":
        raise RuntimeError(
            "Claude response was truncated (hit max_tokens), raise the limit."
        )
    if response.stop_reason == "refusal":
        raise RuntimeError("Claude declined the request (stop_reason: refusal).")
    text = next((b.text for b in response.content if b.type == "text"), None)
    if text is None:
        raise RuntimeError(f"Claude response had no text block (stop_reason: {response.stop_reason}).")
    return json.loads(text)


def _fixed_keyword_coverage_warnings(tailored: dict, keyword_match_result: dict | None) -> list[str]:
    """Fixes claude_service._keyword_coverage_warnings being defeated for
    short symbolic keywords (C, C++, C#, Go, R, .NET, F#, ...).

    _normalize_for_search collapses every non-alphanumeric character to a
    space, so "C++"/"C#"/"Go"/".NET" normalize to bare "c"/"c"/"go"/"net" -
    single letters or two-letter fragments that trivially substring-match
    almost any real resume body ("c" inside "created"/"code", "go" inside
    "going"/"algorithm", "net" inside "kubernetes"). The advisory check this
    function exists for (catching the model falsely claiming a keyword is
    covered when it isn't) silently never fires for exactly the short,
    symbolic tech names most likely to be missing verbatim - and most likely
    to be flagged by a real ATS doing literal matching. Refuses to run the
    substring check at all for a keyword whose normalized form is 2
    characters or fewer, reporting it as unverifiable instead of always
    covered - the safer of the two fixes ultrareview suggested (a
    word-boundary regex on raw text was the other, riskier since a keyword
    can contain regex metacharacters).
    """
    warnings: list[str] = []
    entries = claude_service.coverage_entries(tailored)
    expected = []
    if keyword_match_result:
        # De-duplicated (added 2026-09-02). prompts/haiku_keyword_match.md
        # defines missing_must_haves as "the subset of missing_keywords you
        # classified as must-have", so concatenating the two lists counted
        # every must-have twice and overstated the "gap analysis listed N
        # missing keyword(s)" figure shown to a human. dict.fromkeys keeps
        # first-seen order while removing the duplicates.
        expected = list(dict.fromkeys(
            list(keyword_match_result.get("missing_keywords") or [])
            + list(keyword_match_result.get("missing_must_haves") or [])
        ))

    if not entries:
        if expected:
            warnings.append(
                f"The tailored resume reported no keyword coverage at all, but the gap "
                f"analysis listed {len(expected)} missing keyword(s), check the resume "
                "against the JD by hand before sending."
            )
        return warnings

    for entry in entries:
        placement = (entry.get("placement") or "").strip().lower()
        keyword = (entry.get("keyword") or "?").strip()
        if placement not in claude_service._COVERAGE_PLACEMENTS:
            warnings.append(
                f"Keyword '{keyword}' reported an unrecognized placement "
                f"'{entry.get('placement')}', verify where it actually landed."
            )
        elif placement != "not_covered" and not (entry.get("evidence") or "").strip():
            warnings.append(
                f"Keyword '{keyword}' is reported as covered in the {placement} but "
                "cites no master-resume evidence, verify it before sending."
            )

    body = claude_service._searchable_text(tailored)
    for entry in entries:
        placement = (entry.get("placement") or "").strip().lower()
        keyword = (entry.get("keyword") or "").strip()
        if not keyword or placement in ("", "not_covered"):
            continue
        normalized = claude_service._normalize_for_search(keyword)
        if len(normalized) <= 2:
            warnings.append(
                f"Keyword '{keyword}' is too short/symbolic to verify automatically "
                f"(reported as covered in the {placement}), check it by hand."
            )
        elif normalized not in body:
            warnings.append(
                f"Keyword '{keyword}' is reported as covered in the {placement}, but "
                "the term does not appear in the resume text, it may have been "
                "paraphrased, or the report may be wrong."
            )
    return warnings


def _fixed_timeline_gap_warnings(master: dict, tailored: dict) -> list[str]:
    """Fixes claude_service._timeline_gap_warnings' false positives when a
    kept role overlaps the interval between two other kept roles.

    The original pairs kept entries by start-date order (zip(kept,
    kept[1:])) and treats every pair's end-to-start distance as a real gap -
    but a third kept entry with a longer span (a main role running through
    both, a concurrent side/volunteer stint) can already cover that
    interval on the rendered page, even though the pairwise loop still
    computes a large gap between the two shorter entries. Fixed by merging
    overlapping/adjacent kept intervals first - the same union-sweep
    claude_service.experience_months already uses for total-career-length -
    before scanning for real gaps between the merged spans, so a genuinely
    continuous timeline never gets flagged just because it happens to be
    covered by more than one kept entry.
    """
    kept = [
        (claude_service._date_key(j.get("start_date")), claude_service._date_key(j.get("end_date")), j)
        for j in tailored.get("experience") or []
        if claude_service._date_key(j.get("start_date")) != (0, 0)
    ]
    if len(kept) < 2:
        return []

    kept_names = {
        (claude_service._normalize_name(j.get("company")), claude_service._normalize_name(j.get("title")))
        for _, _, j in kept
    }
    dropped = [
        j for j in master.get("experience") or []
        if isinstance(j, dict)
        and (claude_service._normalize_name(j.get("company")), claude_service._normalize_name(j.get("title"))) not in kept_names
        and claude_service._date_key(j.get("start_date")) != (0, 0)
    ]
    if not dropped:
        return []

    kept.sort(key=lambda item: claude_service._month_index(item[0]))

    # Merge overlapping/adjacent kept spans (same sweep as experience_months)
    # so a role covered by more than one kept entry is treated as one
    # continuous block, not scanned for gaps against itself.
    merged: list[tuple[int, int, dict, dict]] = []  # (start, end, earliest_entry, latest_entry)
    cur_start, cur_end = claude_service._month_index(kept[0][0]), claude_service._month_index(kept[0][1])
    cur_first_job, cur_last_job = kept[0][2], kept[0][2]
    for start_key, end_key, job in kept[1:]:
        s, e = claude_service._month_index(start_key), claude_service._month_index(end_key)
        if s <= cur_end + 1:
            if e > cur_end:
                cur_end = e
                cur_last_job = job
        else:
            merged.append((cur_start, cur_end, cur_first_job, cur_last_job))
            cur_start, cur_end, cur_first_job, cur_last_job = s, e, job, job
    merged.append((cur_start, cur_end, cur_first_job, cur_last_job))

    warnings = []
    for (_, earlier_end, _, earlier), (later_start, _, later, _) in zip(merged, merged[1:]):
        gap_start, gap_end = earlier_end, later_start
        gap = gap_end - gap_start
        if gap <= claude_service.GAP_MONTHS_THRESHOLD:
            continue

        best, best_remaining = None, gap
        for role in dropped:
            start = claude_service._month_index(claude_service._date_key(role.get("start_date")))
            end = claude_service._month_index(claude_service._date_key(role.get("end_date")))
            if end <= gap_start or start >= gap_end:
                continue
            remaining = max(max(start, gap_start) - gap_start, gap_end - min(end, gap_end))
            if remaining < best_remaining:
                best, best_remaining = role, remaining

        if best is None or (gap - best_remaining) < claude_service.GAP_MATERIAL_MONTHS:
            continue

        warnings.append(
            f"Dropping '{best.get('title')} @ {best.get('company')}' "
            f"({best.get('start_date')} - {best.get('end_date')}) opens a "
            f"{gap}-month gap between '{earlier.get('title')}' and "
            f"'{later.get('title')}', keeping it would cut that to "
            f"{best_remaining} months. Consider adding it back with one bullet."
        )
    return warnings


def _fixed_jd_dirs(session: Path) -> list[Path]:
    """Fixes jd_index._jd_dirs only ever looking under session/batch/ -
    see _fixed_backfill's docstring for the full bug."""
    dirs = [session / "batch" / "queue" / "done", session / "bulk" / "queue" / "done"]
    try:
        records = json.loads((session / "batch" / "batches.json").read_text())
        for run in records if isinstance(records, list) else []:
            if run.get("queue_dir"):
                dirs.append(Path(run["queue_dir"]) / "done")
    except (OSError, json.JSONDecodeError, AttributeError):
        pass
    dirs += [jd_index.BASE_DIR / "queue" / "done", jd_index.BASE_DIR / "incoming" / "done"]
    return [d for d in dirs if d.is_dir()]


def _fixed_backfill(dry_run: bool = False) -> dict:
    """Fixes jd_index.backfill silently skipping every session app/worker.py
    creates.

    The original hardcodes session/batch/output for its PDF glob (and
    _jd_dirs hardcodes session/batch/queue/done) - the legacy Streamlit
    layout. app/worker.py writes every new session under session/bulk/
    instead (queue_dir = session_dir / "bulk" / "queue", output_dir =
    session_dir / "bulk" / "output"), so `if not pdfs: continue` fires for
    every bulk/-format session and it's skipped with NO warning (added/
    skipped/unmatched all stay unchanged for that session, indistinguishable
    from "genuinely nothing to index"). Normal operation is unaffected -
    jd_index.record() is called synchronously at PDF-creation time by
    batch_runner - but this is exactly the disaster-recovery tool you'd
    reach for if jd_index.json were ever lost or corrupted, and running it
    in that state would silently make every already-delivered bulk/ job
    re-tailorable (re-billed) as if it were new. Checks both batch/output
    and bulk/output for PDFs.
    """
    data = jd_index.load()
    added = skipped = unmatched = 0
    for session in sorted(jd_index.SESSIONS_DIR.iterdir()):
        pdfs = sorted((session / "batch" / "output").glob("*.pdf")) + sorted((session / "bulk" / "output").glob("*.pdf"))
        if not pdfs:
            continue
        try:
            owner = jd_index.owner_of(json.loads((session / "resume.json").read_text()))
        except (OSError, json.JSONDecodeError):
            continue
        jd_dirs = _fixed_jd_dirs(session)
        for pdf in pdfs:
            parts = pdf.stem.split("_")
            if len(parts) < 3:
                unmatched += 1
                continue
            wanted = parts[1]
            match = next(
                (f for d in jd_dirs for f in sorted(d.glob("*.txt"))
                 if jd_index._slug(f.stem) == wanted),
                None,
            )
            if match is None:
                unmatched += 1
                continue
            fp = jd_index.fingerprint(match.read_text())
            bucket = data.setdefault("owners", {}).setdefault(owner, {})
            if fp in bucket:
                skipped += 1
                continue
            bucket[fp] = {
                "job_id": match.stem,
                "pdf": str(pdf),
                "delivered": jd_index.datetime.fromtimestamp(
                    pdf.stat().st_mtime
                ).isoformat(timespec="seconds"),
            }
            added += 1
    if not dry_run:
        jd_index._save(data)
    return {"added": added, "already_indexed": skipped, "no_jd_found": unmatched,
            "owners": {o: len(v) for o, v in data.get("owners", {}).items()}}


def _fixed_model_for_label(label: str) -> str:
    """Fixes usage_report._model_for_label defaulting a missing/empty label
    to Haiku instead of Sonnet.

    The real label vocabulary batch_runner.py actually uses is "tailor"
    (and its variants like "tailor retry (lower effort)") for Sonnet calls,
    "keyword-match" and "rescore" for Haiku ones - the original's `"tailor"
    in label.lower()` check is correct for all of those. The bug is what
    happens when label is missing or empty entirely (usage_report.py's own
    docstring notes this happens for "runs recorded before labels
    existed"): the original falls through to "haiku", silently pricing a
    real Sonnet tailoring batch's (much larger) token counts at Haiku
    rates and understating the actual spend shown in the Billing tab and
    the emailed cost report. An unlabeled batch is genuinely ambiguous, not
    known-cheap - defaulting to the MORE expensive model when we can't
    tell is the safer direction for a real cost figure (this app's
    standing anti-fabrication rule already treats overstating a cost as
    far less harmful than silently understating one - see CLAUDE.md's
    Billing section).
    """
    return "haiku" if ("keyword" in label.lower() or "rescore" in label.lower()) else "sonnet"


# --- Not a bug fix: a deliberate, narrow output-quality tweak (2026-09-01) ---
#
# sonnet_tailor.md already tells the model the `languages` line is "only
# skills relevant to this job (not the full master list)", but in practice
# the model keeps a low-level/systems core (C, C++, C#, ...) on every resume
# regardless of the role - so a data or pure-Python posting still shows C and
# C++, which reads as an un-tailored, keyword-padded list.
#
# This wraps claude_service.validate_tailored (the shared interactive+batch
# repair pass) with one extra step: after all the vendored checks, drop a
# languages[] entry ONLY IF ALL of:
#   1. its base name is in _PRUNABLE_LANGUAGE_BASES (the systems / low-level /
#      legacy family - the ones that look like padding on a non-systems role).
#      Python, SQL, Bash, Go, JavaScript, R, etc. are NEVER touched.
#   2. it is not named in the job's own keyword set (matched_keywords +
#      missing_keywords from the Haiku gap analysis), AND
#   3. it is not used anywhere in the tailored resume's own summary /
#      experience bullets / project text / other skill groups.
# A language the JD asks for, or the resume itself demonstrates, is always
# kept. Every drop is reported as an advisory warning.
#
# Measured on a real 19-job run: 98 language entries -> 82, ~1 fewer per
# resume, mostly a redundant "C++" next to a kept "C"; 6 of 19 resumes
# unchanged; nothing else about any resume touched. Residual risk: the Haiku
# extractor is weak on short symbolic names - if a JD centres on C++ but that
# term was missed AND no kept bullet mentions it, the prune drops it; the
# warning is the backstop. Boundary matching keeps "C" out of "created" and
# "C++" distinct from "C" and "C#".

_ORIG_VALIDATE_TAILORED = claude_service.validate_tailored

# Base names (lowercased, parenthetical qualifiers stripped) eligible for the
# prune. Everything not in here is always kept.
_PRUNABLE_LANGUAGE_BASES = {
    "c", "c++", "c#", "embedded c", "objective-c", "objective c",
    "assembly", "verilog", "verilog hdl", "vhdl",
    "fortran", "cobol", "pascal", "ada",
}


def _language_probes(language: str) -> list[str]:
    """Lowercased match tokens for one languages[] entry:
    'Python (Pandas, NumPy)' -> ['python']; 'Bash/Shell Scripting' ->
    ['bash', 'shell scripting']; 'C++' -> ['c++']; 'Assembly (NOP)' ->
    ['assembly']."""
    base = language.split("(")[0].strip().lower()
    parts = [p.strip() for p in base.split("/") if p.strip()]
    return parts or ([base] if base else [])


def _probe_regex(probe: str) -> "re.Pattern[str]":
    """Boundary-aware. Symbolic / very short names (c, c++, c#) must not match
    inside another token; longer alpha names get a plain word boundary."""
    pat = re.escape(probe)
    if len(probe) <= 2 or "+" in probe or "#" in probe:
        return re.compile(r"(?<![a-z0-9+#.])" + pat + r"(?![a-z0-9+#.])", re.I)
    return re.compile(r"(?<![a-z0-9])" + pat + r"(?![a-z0-9])", re.I)


def _prune_unreferenced_languages(tailored: dict, keyword_match_result: dict | None) -> list[str]:
    skills = tailored.get("skills")
    if not isinstance(skills, dict):
        return []
    langs = skills.get("languages")
    if not isinstance(langs, list) or len(langs) <= 1:
        return []

    kmr = keyword_match_result or {}
    jd_terms = " ".join(
        str(k) for k in
        (list(kmr.get("matched_keywords") or []) + list(kmr.get("missing_keywords") or []))
    )

    prose = [str(tailored.get("summary") or "")]
    for job in tailored.get("experience") or []:
        prose += [str(job.get("title") or ""), str(job.get("company") or "")]
        prose += [str(b) for b in (job.get("bullets") or [])]
    for proj in tailored.get("projects") or []:
        prose += [str(proj.get("name") or proj.get("title") or ""), str(proj.get("description") or "")]
        prose += [str(b) for b in (proj.get("bullets") or [])]
    prose += [str(t) for t in (skills.get("tools") or [])]
    for cat in skills.get("dynamic_categories") or []:
        prose += [str(e) for e in (cat.get("entries") or [])]

    haystack = (jd_terms + " \n " + " ".join(prose)).lower()

    kept, dropped = [], []
    for lang in langs:
        probes = _language_probes(str(lang))
        base = str(lang).split("(")[0].strip().lower()
        prunable = base in _PRUNABLE_LANGUAGE_BASES or any(p in _PRUNABLE_LANGUAGE_BASES for p in probes)
        referenced = probes and any(_probe_regex(p).search(haystack) for p in probes)
        if not prunable or referenced:
            kept.append(lang)
        else:
            dropped.append(lang)

    if not dropped or not kept:  # never blank the line out; if unsure, keep all
        return []
    skills["languages"] = kept
    return [
        "Languages line: dropped " + ", ".join(str(d) for d in dropped)
        + " - not in this job's keywords and not used in any kept bullet or the summary."
    ]


# --- Years-of-experience inflation (added 2026-09-30) ----------------------
#
# The tailor turns the master's "~5 years" into "5+ years" in some summaries
# (2 of 13 resumes in run faCSTwrffkU, 4 of 8 in WvWYN9bHYFM), despite the
# prompt's rule against unsupported claims. "5+" reads as "more than five",
# which the master never says, and a recruiter screening for a 5+ year role
# takes it literally. So any "N+ years" the master itself does not contain is
# rewritten to "~N years", keeping N. A master that genuinely says "5+ years"
# is left alone.
_YEARS_PLUS = re.compile(r"\b(\d+)\s*\+\s*(years?)\b", re.I)
_YEARS_ANY = re.compile(r"\s?(?P<approx>~\s*|about |around |roughly |nearly |almost |over )?(?<![\d.])(?P<num>\d+(?:\.\d+)?)\s*(?P<plus>\+)?\s*years?\b", re.I)
# what makes "N years" a career claim rather than a span of something else ("20 years of market data")
_CAREER_TAIL = re.compile(r"\s+(?:of\s+(?:[\w/-]+\s+){0,3}experience|(?:of\s+)?(?:building|shipping|developing|designing|"
                          r"engineering|working|writing|programming|delivering|leading)\b|in\s+(?:software|engineering|"
                          r"backend|production|the industry|industry|tech)\b)", re.I)
_MASTER_YEARS = re.compile(r"(?P<approx>~\s*|about |around |roughly |nearly )?(?P<num>\d+(?:\.\d+)?)\s*(?P<plus>\+)?\s*years?(?= of)", re.I)
# A flat "5 years" where the master only ever says "~5 years" is the same drift, one step smaller (run
# OhTXt6XOKoc, 2026-10-03, Clarium: "Software engineer with 5 years of production experience"). Rewritten
# to "~5 years" only when the master has "~N years" and never states a flat "N years" itself.
_YEARS_FLAT = re.compile(r"(?<![~\d+.\-])\b(\d+)\s+(years?)\b", re.I)


def _fix_inflated_years(tailored: dict, master: dict) -> list[str]:
    """Any total-years claim above what the master states becomes the master's own phrase. The master's claim is
    read from its summary (else anywhere in it): "~5 years", "4.5+ years" (2026-10-06, Soma chose the exact figure
    including the internship) or a flat "5 years". A tailored figure above it ("5+ years", "~5 years", "5 years")
    is replaced; one equal to it with a stronger form ("5+" or a flat "5" for a master "~5") is replaced too;
    smaller figures ("2 years at the exchange") and spans that are not experience ("20 years of market data") are
    left alone."""
    claim = _MASTER_YEARS.search(str((master or {}).get("summary") or "")) or _MASTER_YEARS.search(json.dumps(master or {}))
    if not claim:
        return []
    m_num, m_approx, m_plus = float(claim.group("num")), bool(claim.group("approx")), bool(claim.group("plus"))
    m_phrase = claim.group(0).strip()
    fixed: list[str] = []

    def repl(m: "re.Match[str]") -> str:
        num, approx, plus = float(m.group("num")), bool(m.group("approx")), bool(m.group("plus"))
        phrase = m.group(0)
        stronger = num > m_num or (num == m_num and ((plus and not m_plus) or (m_approx and not approx and not plus)))
        if not stronger or phrase.strip().lower() == m_phrase.lower() or not _CAREER_TAIL.match(m.string, m.end()):
            return phrase
        lead = phrase[: len(phrase) - len(phrase.lstrip())]
        fixed.append(f"'{phrase.strip()}' -> '{m_phrase}'")
        return lead + m_phrase

    def fix(text):
        return _YEARS_ANY.sub(repl, text) if isinstance(text, str) else text

    tailored["summary"] = fix(tailored.get("summary"))
    for entry in (tailored.get("experience") or []) + (tailored.get("projects") or []):
        if isinstance(entry.get("bullets"), list):
            entry["bullets"] = [fix(b) for b in entry["bullets"]]
    if not fixed:
        return []
    return ["Years claim rewritten to match the master resume: " + ", ".join(fixed) + "."]


# --- Invented scale (added 2026-10-06) ---------------------------------------
#
# Run muPMr_bCcQU, Telnyx: "SQL-backed data pipelines processing hundreds of thousands of records". The master
# gives no such figure. The number check cannot see it (there is no digit), so a scale phrase whose wording the
# master never uses is cut, together with the verb that introduces it. "millions of transactions" stays when the
# master says "million"; "thousands of users" stays when the master says "thousands of".
_SCALE = re.compile(
    r"(?P<intro>,?\s+(?:processing|handling|serving|covering|spanning|across|over|for|with|of)\s+)?"
    r"\b(?P<scale>(?:hundreds|tens) of (?:thousands|millions|billions)|thousands|millions|billions) of "
    r"(?P<noun>[\w-]+)(?:\s+(?:daily|a day|per day|monthly|a month|per month))?", re.I)


def _scale_supported(scale: str, master_text: str) -> bool:
    scale = scale.lower()
    if scale.startswith(("hundreds of", "tens of")):
        return scale in master_text
    return scale[:-1] in master_text           # "millions" -> "million", "thousands" -> "thousand"


def _fix_invented_scale(tailored: dict, master: dict) -> list[str]:
    master_text = json.dumps(master or {}).lower()
    removed: list[str] = []

    def repl(m: "re.Match[str]") -> str:
        if _scale_supported(m.group("scale"), master_text):
            return m.group(0)
        removed.append(m.group(0).strip(" ,"))
        # "pipelines processing hundreds of thousands of records" -> "pipelines"; with no introducing word the
        # scale is the object itself, so the noun stays: "served tens of millions of users" -> "served users".
        return "" if m.group("intro") else m.group("noun")

    def fix(text):
        if not isinstance(text, str):
            return text
        out = _SCALE.sub(repl, text)
        return re.sub(r"\s+([.,;])", r"\1", out)

    tailored["summary"] = fix(tailored.get("summary"))
    for entry in (tailored.get("experience") or []) + (tailored.get("projects") or []):
        if isinstance(entry.get("bullets"), list):
            entry["bullets"] = [fix(b) for b in entry["bullets"]]
    if not removed:
        return []
    return ["Scale claim the master resume does not make, removed: " + "; ".join(f"'{r}'" for r in removed) + "."]


# --- Adjacent skills policy (added 2026-10-07) -----------------------------
#
# sonnet_tailor.md lets the model add up to 5 "adjacent" skills the master
# resume never names, and its own examples approve C# from C++ and PostgreSQL
# from SQL. Run 8u188xg5Blw shows what that does in practice: 5 of 6 resumes
# listed the posting's own core stack as plain skills (C#, TypeScript, MQTT,
# PostgreSQL, Express, Railway, "OpenAI and Gemini APIs"), indistinguishable
# from real ones, and applyapply also got "JavaScript" in Languages without
# declaring it at all. An interviewer asks about exactly those first.
#
# The prompt is vendored, so the rule is enforced here, after the model and
# before the page fitter, the PDF and the re-score. TAILOR_ADJACENT_SKILLS in
# .env picks the policy, read on every call (a worker restart applies it):
#   remove (default)  every declared adjacent skill, and any Languages entry
#                     the master resume never mentions, is taken off the page.
#   label             the same entries move into one "Familiar with" category.
#   keep              the model's output is left as it was.
# A declared "adjacent" skill the master actually contains is a real skill and
# is never touched. adjacent_skills_added stays in the JSON with an `action`
# per entry, so the list is still there as interview preparation.
ADJACENT_POLICIES = ("remove", "label", "keep")
ADJACENT_LABEL_CATEGORY = "Familiar with"


def adjacent_policy() -> str:
    value = os.environ.get("TAILOR_ADJACENT_SKILLS", "").strip().lower()
    return value if value in ADJACENT_POLICIES else "remove"


def _skill_key(value: str) -> str:
    """'AWS (Lambda, S3)' -> 'aws'; whitespace and case folded."""
    return re.sub(r"\s+", " ", str(value).split("(")[0]).strip().lower()


def _in_text(term: str, text: str) -> bool:
    return bool(term) and bool(_probe_regex(term).search(text))


def _apply_adjacent_policy(tailored: dict, master: dict) -> list[str]:
    policy = adjacent_policy()
    skills = tailored.get("skills")
    if policy == "keep" or not isinstance(skills, dict):
        return []
    master_text = json.dumps(claude_service._for_model(master), ensure_ascii=False).lower()
    declared = [a for a in (tailored.get("adjacent_skills_added") or []) if isinstance(a, dict)]

    targets: dict[str, str] = {}             # skill key -> reason
    for entry in declared:
        key = _skill_key(entry.get("skill") or "")
        if not key:
            continue
        if _in_text(key, master_text):
            entry["action"] = "kept: the master resume already names it"
            continue
        targets[key] = "adjacent"
    for lang in skills.get("languages") or []:
        key = _skill_key(lang)
        probes = _language_probes(str(lang))
        if key and key not in targets and not any(_in_text(p, master_text) for p in probes):
            targets[key] = "undeclared"
    others = list(skills.get("tools") or []) + [
        e for c in skills.get("dynamic_categories") or [] if c.get("category") != ADJACENT_LABEL_CATEGORY
        for e in c.get("entries") or []]
    for entry in others:
        key = _skill_key(entry)
        if key and key not in targets and unsupported_claims(str(entry), master_text):
            targets[key] = "undeclared"
    if not targets:
        return []

    moved: list[str] = []

    def strip(entries):
        kept = []
        for item in entries or []:
            if _skill_key(item) in targets:
                if item not in moved:
                    moved.append(item)
            else:
                kept.append(item)
        return kept

    skills["languages"] = strip(skills.get("languages"))
    skills["tools"] = strip(skills.get("tools"))
    categories = []
    for cat in skills.get("dynamic_categories") or []:
        cat["entries"] = strip(cat.get("entries"))
        if cat["entries"]:
            categories.append(cat)
    if policy == "label" and moved:
        label = next((c for c in categories if c.get("category") == ADJACENT_LABEL_CATEGORY), None)
        if label is None:
            categories.append({"category": ADJACENT_LABEL_CATEGORY, "entries": list(moved)})
        else:   # one "Familiar with" line, also when _trim_skill_subitems started it
            label["entries"] = list(label["entries"]) + [m for m in moved if m not in label["entries"]]
    skills["dynamic_categories"] = categories

    action = "labelled 'Familiar with'" if policy == "label" else "removed from the resume"
    for entry in declared:
        if "action" not in entry and _skill_key(entry.get("skill") or "") in targets:
            entry["action"] = action if any(_skill_key(m) == _skill_key(entry["skill"]) for m in moved) \
                else "not on the page"
    undeclared = [m for m in moved if targets.get(_skill_key(m)) == "undeclared"]
    for m in undeclared:
        declared.append({"skill": m, "basis": "not declared by the model; not in the master resume", "action": action})
    tailored["adjacent_skills_added"] = declared

    if policy == "remove":
        rewritten = []
        for line in tailored.get("keyword_coverage") or []:
            parts = [p.strip() for p in str(line).split("|")]
            if len(parts) >= 3 and parts[1].lower() == "adjacent_skill":
                line = f"{parts[0]} | not_covered | adjacent skill removed by policy ({' | '.join(parts[2:])})"
            rewritten.append(line)
        if "keyword_coverage" in tailored:
            tailored["keyword_coverage"] = rewritten

    if not moved:
        return []
    note = "Adjacent skills (not in the master resume) " + action + ": " + ", ".join(moved)
    if undeclared:
        note += ". Not declared by the model: " + ", ".join(undeclared)
    return [note + f". Policy TAILOR_ADJACENT_SKILLS={policy}."]


# --- Claims the master cannot back, and leadership wording (added 2026-10-08) ---
#
# Run ug9WW1U_qZM needed a human review to catch three things the checks above
# miss: "Retrieval-Augmented Generation" in a skills category (never declared,
# never in the master), the same claim inside a bullet and a summary, and "led
# peer code reviews" where the master says "Reviewed peers' code". A skills entry
# is a list item, so _apply_adjacent_policy now moves one that names a technology
# below the master never mentions, exactly like a declared adjacent skill. A
# sentence cannot be rewritten safely by a rule, so prose only gets a "REVIEW:"
# warning, which marks the job as needing review (runs.record_job_scores).
#
# CLAIM_TERMS is deliberately a list of named technologies and methods, not every
# word: the skills that tailoring adds most often (207 saved resumes) plus the
# ones interviewers probe. A term the master contains is never flagged.
CLAIM_TERMS = {
    "RAG": r"retrieval[- ]augmented|\bRAG\b",
    "vector databases": r"vector (?:database|db|store|search)s?|\bpinecone\b|\bweaviate\b|\bchroma(?:db)?\b|\bfaiss\b|\bpgvector\b",
    "embeddings": r"\bembeddings\b|\b(?:vector|text|semantic|sentence|openai) embedding",
    "LLM fine-tuning": r"fine-?tun(?:e|ed|ing) (?:an? )?(?:llm|large language|language model|gpt|claude|llama)",
    "Kubernetes": r"\bkubernetes\b|\bk8s\b|\b(?:eks|aks|gke)\b|\bhelm\b",
    "Terraform": r"\bterraform\b",
    "CloudFormation": r"\bcloudformation\b",
    "TypeScript": r"\btypescript\b",
    "Node.js": r"\bnode(?:\.js|js)\b",
    "Go": r"\bgolang\b",
    "Java": r"\bjava\b(?!\s*script)",
    "C#/.NET": r"(?<![\w+])c#|\.net\b",
    "Rust": r"\brust\b",
    "Ruby": r"\bruby\b|(?-i:\bRails\b)",   # not "write-path safety rails" (run Hi4U8dLABV0, Spherecast)
    "Scala": r"\bscala\b",
    "Kotlin": r"\bkotlin\b",
    "PostgreSQL": r"\bpostgres(?:ql)?\b",
    "MySQL": r"\bmysql\b",
    "MongoDB": r"\bmongo(?:db)?\b",
    "DynamoDB": r"\bdynamodb\b",
    "Cassandra": r"\bcassandra\b",
    "Snowflake": r"\bsnowflake\b",
    "BigQuery": r"\bbigquery\b",
    "Redshift": r"\bredshift\b",
    "Databricks": r"\bdatabricks\b",
    "Spark": r"\b(?:apache )?spark\b|\bpyspark\b",
    "Kafka": r"\bkafka\b",
    "RabbitMQ": r"\brabbitmq\b",
    "Airflow": r"\bairflow\b",
    "dbt": r"\bdbt\b",
    "GraphQL": r"\bgraphql\b",
    "gRPC": r"\bgrpc\b",
    "Next.js": r"\bnext\.?js\b",
    "Vue": r"\bvue(?:\.js)?\b",
    "Angular": r"\bangular\b",
    "Google Cloud": r"\bgcp\b|google cloud",
    "Vertex AI": r"\bvertex\b",
    "Bedrock": r"\bbedrock\b",
    "SageMaker": r"\bsagemaker\b",
    "Datadog": r"\bdatadog\b",
    "Prometheus": r"\bprometheus\b",
    "Grafana": r"\bgrafana\b",
    "Splunk": r"\bsplunk\b",
    "LangGraph": r"\blanggraph\b",
    "LlamaIndex": r"\bllama ?index\b",
    "OpenAI API": r"\bopenai\b|\bgpt-?\d",
    "Gemini": r"\bgemini\b",
    "MLOps": r"\bmlops\b",
    "HL7/FHIR": r"\bhl7\b|\bfhir\b",
    "Salesforce": r"\bsalesforce\b",
    "Tableau": r"\btableau\b",
    "Power BI": r"\bpower ?bi\b",
    # Run eKsYZphMmTc (2026-11-04): "9-layer distributed C matching engine" (Voleon), "Shipped microservices for
    # ExampleERP" (Cuboid). The master's only "distributed" is the 15-person distributed team.
    "distributed systems": r"\bdistributed\b(?!\s+(?:engineering\s+)?teams?\b)",
    "microservices": r"\bmicro-?services?\b",
    # AWS services beyond the master's own list, slipped inside "AWS (...)" in skills (run npLxnnQZ4qM, Re:Build)
    "AWS EC2": r"\bec2\b",
    "AWS RDS": r"\brds\b|\baurora\b",
    "AWS ECS/Fargate": r"\becs\b|\bfargate\b",
    "AWS SQS/SNS": r"\bsqs\b|\bsns\b",
    "AWS Kinesis": r"\bkinesis\b",
    "AWS Step Functions": r"\bstep functions\b",
    "AWS EventBridge": r"\beventbridge\b",
    "AWS ElastiCache": r"\belasticache\b",
    "AWS CloudFront": r"\bcloudfront\b",
    "AWS Cognito": r"\bcognito\b",
}
_CLAIM_RX = {name: re.compile(rx, re.I) for name, rx in CLAIM_TERMS.items()}


def unsupported_claims(text: str, master_text: str) -> list[str]:
    """CLAIM_TERMS named in text that the master never mentions."""
    return [name for name, rx in _CLAIM_RX.items() if rx.search(text) and not rx.search(master_text)]


_LEAD_RX = re.compile(r"\b(?:led|leads|leading|spearhead(?:ed|ing)?|headed|mentor(?:ed|ing)?|"
                      r"managed|(?<!-)supervised|oversaw|owned the team)\b", re.I)  # not "self-supervised"
_STOP = set("with that this from into their across using used while which where within over under about after "
            "before through including built made each every more most other than then them they were have been "
            "also only same such very real".split())


def _words(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9][a-z0-9+#.-]{3,}", text.lower()) if w not in _STOP}


def _prose(tailored: dict) -> list[tuple[str, str]]:
    out = [("summary", s.strip()) for s in re.split(r"(?<=[.!?])\s+", str(tailored.get("summary") or "")) if s.strip()]
    for sec in ("experience", "projects"):
        for e in tailored.get(sec) or []:
            where = str(e.get("company") or e.get("name") or e.get("title") or sec)
            out += [(where, str(b)) for b in e.get("bullets") or []]
    return out


def _master_items(master: dict) -> list[str]:
    items = [str(master.get("summary") or "")]
    for sec in ("experience", "projects"):
        for e in master.get(sec) or []:
            items += [str(e.get("description") or ""), str(e.get("title") or "")]
            items += [str(b) for b in e.get("bullets") or []]
    return [i for i in items if i.strip()]


def _led_objects(text: str) -> list[set[str]]:
    """The words right after each leadership verb: what was led ("40-50 disaster-recovery drills")."""
    return [_words(re.split(r"[.;:]", text[m.end():m.end() + 90])[0]) for m in _LEAD_RX.finditer(text)]


def _claim_review_flags(tailored: dict, master: dict) -> list[str]:
    master_text = json.dumps(claude_service._for_model(master), ensure_ascii=False)
    items = [(i, _words(i)) for i in _master_items(master)]
    # What the master itself says was led. A tailored sentence often joins two master
    # bullets ("Wrote 50+ pages of specs ... and led 40-50 disaster-recovery drills"),
    # so the closest master items by whole-sentence overlap can miss the one that
    # carries the verb (run Ixo8bIk8Hew, Column). Matching what follows the verb
    # catches that case, while "Led a team of five" with no master basis still flags.
    master_led = [obj for i, _ in items for obj in _led_objects(i) if obj]
    flags = []
    for where, text in _prose(tailored):
        for name in unsupported_claims(text, master_text):
            flags.append(f"REVIEW: {where} claims {name}, which the master resume never mentions: \"{text[:180]}\"")
        if _LEAD_RX.search(text):
            mine = _words(text)
            ranked = sorted(items, key=lambda it: len(mine & it[1]) / (len(mine | it[1]) or 1), reverse=True)[:2]
            same_object = any(len(obj & m) >= 2 for obj in _led_objects(text) for m in master_led)
            if not same_object and not any(_LEAD_RX.search(i) for i, _ in ranked):
                verb = _LEAD_RX.search(text).group(0)
                flags.append(f"REVIEW: {where} says \"{verb}\", but the closest master text does not: \"{text[:180]}\"")
    return flags


# --- Every number must come from the master (added 2026-10-10) -------------
#
# The model sometimes derives a figure the master never states: "1,100+ tests"
# summed from "300+ backend and 800+ app tests" (runs qYNNHOEMWHg and earlier).
# An interviewer asks where a number came from, so any number in the summary or
# a bullet that does not appear in the master is flagged for review, never
# rewritten. Measured over 225 saved resumes: 1 flagged, and it was that sum.
# Idea from honestapply's immutable-facts validator, turned around.
_NUM = re.compile(r"(?<![\w.])\d[\d,]*(?:\.\d+)?")


def _num_key(value: str) -> str:
    return value.replace(",", "").rstrip(".")


def _number_review_flags(tailored: dict, master: dict) -> list[str]:
    have = {_num_key(n) for n in _NUM.findall(json.dumps(claude_service._for_model(master), ensure_ascii=False))}
    flags = []
    for where, text in _prose(tailored):
        new = sorted({n for n in _NUM.findall(text) if _num_key(n) not in have})
        if new:
            flags.append(f"REVIEW: {where} states {', '.join(new)}, which the master resume never does: \"{text[:180]}\"")
    return flags


# --- Overreaches every review still found (added 2026-10-21) ----------------
#
# Soma's 2026-10-21 review of eight runs: the same slips in nearly every batch, none caught above.
# - The career total attached to one skill: "4.5+ years of Python development experience" (BlackRock), "4.5+
#   years building and shipping production AI systems" (Fanatics). The years fixer only compares the number.
# (A fourth check, KloudC's FinTech clients written as his own, was removed the same day: Soma confirmed some of
#  the clients he was embedded with are FinTech, so those sentences are true.)
# - "enterprise clients" or "enterprise customers", which the master never says.
# - A percentage that its own from/to figures contradict: "cutting deployment time 90% from 5-10 minutes to
#   under 5 minutes" (Fastino, Beacon); the master's 90% is against the up-to-1-hour fresh setup.
# All three are prose, so they are flagged for review, never rewritten.
# Widened 2026-11-04 (run eKsYZphMmTc), forms the first version missed: "4.5+ years building production-grade
# Python services" (Cuboid), "4.5+ years designing distributed, high-availability systems" (Voleon), "4.5+ years of
# software engineering experience building Claude Code-driven systems" (VDart), and the skill before the number,
# "Full-stack engineer with 4.5+ years" (Stacksync). "Experience" counts as filler only when a verb follows, so
# "4.5+ years of experience in Python backend services and low-latency C systems" (a mix, which is true) passes.
_NARROW = (r"python|java|typescript|javascript|golang|c\+\+|ai|ml|machine learning|llms?|genai|generative ai|"
           r"agentic|ai agents?|agents|deep learning|cloud|aws|azure|gcp|data engineering|data science|devops|"
           r"front-?end|full-?stack|react|fastapi|django|customer-facing|client-facing|consulting|"
           r"forward[- ]deployed|solutions engineering|fintech|payments|distributed(?:\s+systems?)?|"
           r"claude(?:\s+code|\s+api)?")
_YEARS_NARROW = re.compile(r"(?P<num>\d+(?:\.\d+)?)\s*\+?\s*years?\s+(?:of\s+)?"
                           r"(?:(?:software\s+)?(?:engineering\s+)?experience\s+"
                           r"(?=(?:building|shipping|developing|designing|delivering|deploying)\b))?"
                           r"(?:(?:hands-on|professional|production|production-grade|high-availability|"
                           r"building|shipping|developing|designing|delivering|deploying|and|with|in)\s+){0,4}"
                           r"(?P<skill>" + _NARROW + r")\b", re.I)
_TITLE_YEARS = re.compile(r"\b(?P<skill>" + _NARROW + r")\s+(?:software\s+)?(?:engineer|developer)\s+with\s+"
                          r"(?P<num>\d+(?:\.\d+)?)\s*\+?\s*years?\b", re.I)
_ENTERPRISE_CLIENTS = re.compile(r"\benterprise\s+(?:[\w-]+\s+){0,2}(?:clients?|customers?)\b", re.I)
_PCT = re.compile(r"(?<![\d.])(\d+(?:\.\d+)?)\s*(?:%|percent\b)", re.I)
_UNIT = r"(?P<{0}>min(?:ute)?s?|hours?|hrs?|seconds?|secs?)"
_FROM_TO = re.compile(r"(?:\bfrom\s+|\()(?:up to\s+)?(?P<a1>\d+(?:\.\d+)?|an?)(?:\s*-\s*(?P<a2>\d+(?:\.\d+)?))?\s*"
                      + _UNIT.format("ua") + r"?(?:\s+for\s+(?:\w+\s+){0,2}\w+)?\s+to\s+(?:under\s+|about\s+|roughly\s+|just\s+)?(?P<b>\d+(?:\.\d+)?)\s*"
                      + _UNIT.format("ub") + r"\b", re.I)
_SECONDS = {"s": 1, "m": 60, "h": 3600}


def _seconds(value: str, unit: str | None) -> float:
    n = 1.0 if value.lower() in ("a", "an") else float(value)
    return n * _SECONDS[(unit or "m")[0].lower()]


def _broken_percent(text: str) -> str | None:
    """The stated percentage when the sentence's own from/to figures give a different one (over 15 points off)."""
    spans = list(_FROM_TO.finditer(text))
    if len(spans) != 1:
        return None
    m = spans[0]
    # only a percentage next to the span is about it: "60% (20 to 8 minutes) ... at 99.9% accuracy" (Campfire)
    pcts = [p.group(1) for p in _PCT.finditer(text) if -60 <= m.start() - p.end() <= 60 or 0 <= p.start() - m.end() <= 25]
    if len(pcts) != 1:
        return None
    before = max(_seconds(m.group("a1"), m.group("ua") or m.group("ub")),
                 _seconds(m.group("a2"), m.group("ua") or m.group("ub")) if m.group("a2") else 0)
    after = _seconds(m.group("b"), m.group("ub"))
    if before <= after:
        return None
    actual = 100 * (before - after) / before
    return pcts[0] if abs(actual - float(pcts[0])) > 15 else None


def _overreach_review_flags(tailored: dict, master: dict) -> list[str]:
    master_text = json.dumps(claude_service._for_model(master), ensure_ascii=False)
    claim = _MASTER_YEARS.search(str((master or {}).get("summary") or ""))
    flags = []
    for where, text in _prose(tailored):
        quote = text[:180]
        for m in [*_YEARS_NARROW.finditer(text), *_TITLE_YEARS.finditer(text)]:
            if claim and float(m.group("num")) == float(claim.group("num")):
                flags.append(f"REVIEW: {where} attaches the whole career ({claim.group(0).strip()}) to "
                             f"{m.group('skill')}: \"{quote}\"")
                break
        if _ENTERPRISE_CLIENTS.search(text) and not re.search(r"\benterprise\b", master_text, re.I):
            flags.append(f"REVIEW: {where} says enterprise clients, which the master never does: \"{quote}\"")
        pct = _broken_percent(text)
        if pct:
            flags.append(f"REVIEW: {where} says {pct}%, but its own from/to figures give a different number: \"{quote}\"")
    return flags


def _trim_skill_subitems(tailored: dict, master: dict) -> list[str]:
    """'AWS (Lambda, S3, IAM, EC2, RDS)' keeps the services the master names. The rest go where the adjacent
    policy sends skills, before that policy runs: it moves a whole entry, and would otherwise take AWS with them."""
    policy = adjacent_policy()
    skills = tailored.get("skills")
    if policy == "keep" or not isinstance(skills, dict):
        return []
    master_text = json.dumps(claude_service._for_model(master), ensure_ascii=False).lower()
    moved: list[str] = []

    def trim(entries):
        out = []
        for entry in entries or []:
            m = re.fullmatch(r"\s*(?P<head>[^()]+?)\s*\((?P<inner>[^()]+)\)\s*", str(entry))
            if not m:
                out.append(entry)
                continue
            items = [i.strip() for i in m.group("inner").split(",") if i.strip()]
            keep = [i for i in items if not unsupported_claims(i, master_text)]
            if len(keep) == len(items):
                out.append(entry)
                continue
            moved.extend(f"{m.group('head')} {i}" for i in items if i not in keep)
            if keep:
                out.append(f"{m.group('head')} ({', '.join(keep)})")
        return out

    skills["tools"] = trim(skills.get("tools"))
    for cat in skills.get("dynamic_categories") or []:
        if cat.get("category") != ADJACENT_LABEL_CATEGORY:
            cat["entries"] = trim(cat.get("entries"))
    if not moved:
        return []
    if policy == "label":
        label = next((c for c in skills.get("dynamic_categories") or [] if c.get("category") == ADJACENT_LABEL_CATEGORY), None)
        if label is None:
            label = {"category": ADJACENT_LABEL_CATEGORY, "entries": []}
            skills.setdefault("dynamic_categories", []).append(label)
        label["entries"] = list(label.get("entries") or []) + moved
    action = "labelled 'Familiar with'" if policy == "label" else "removed from the resume"
    return ["Skill list items the master resume does not name, " + action + ": " + ", ".join(moved) + "."]


def _fix_dashes(tailored: dict) -> list[str]:
    """The renderer folds an em dash to a bare hyphen, so "end to end" plus an em dash plus "from" printed as
    "end to end-from". Ranges between digits keep a hyphen; any other dash becomes a comma."""
    changed = 0

    def fix(text: str) -> str:
        nonlocal changed
        # figure dash, horizontal bar and minus sign too, and a spaced hyphen between words: ascii_fold turns
        # them all into a bare hyphen later (run npLxnnQZ4qM, Vitol: "end to end-requirements")
        new = re.sub(r"(?<=\d)\s*[\u2012\u2013\u2014\u2015\u2212]\s*(?=\d)", "-", text)
        new = re.sub(r"\s*[\u2012\u2013\u2014\u2015\u2212]\s*|(?<=[A-Za-z]) - (?=[A-Za-z])", ", ", new)
        changed += new != text
        return new

    if isinstance(tailored.get("summary"), str):
        tailored["summary"] = fix(tailored["summary"])
    for sec in ("experience", "projects"):
        for e in tailored.get(sec) or []:
            e["bullets"] = [fix(b) if isinstance(b, str) else b for b in e.get("bullets") or []]
    return [f"Dashes rewritten as commas in {changed} sentence(s)."] if changed else []


def _fixed_validate_tailored(tailored: dict, master: dict, keyword_match_result: dict | None = None) -> list[str]:
    warnings = list(_ORIG_VALIDATE_TAILORED(tailored, master, keyword_match_result))
    try:
        warnings += _trim_skill_subitems(tailored, master)
    except Exception:  # noqa: BLE001 - never break a paid tailoring result
        pass
    try:
        warnings += _apply_adjacent_policy(tailored, master)
    except Exception:  # noqa: BLE001 - never break a paid tailoring result
        pass
    try:
        warnings += _fix_dashes(tailored)
    except Exception:  # noqa: BLE001 - never break a paid tailoring result
        pass
    try:
        warnings += _claim_review_flags(tailored, master)
    except Exception:  # noqa: BLE001 - never break a paid tailoring result
        pass
    try:
        warnings += _number_review_flags(tailored, master)
    except Exception:  # noqa: BLE001 - never break a paid tailoring result
        pass
    try:
        warnings += _overreach_review_flags(tailored, master)
    except Exception:  # noqa: BLE001 - never break a paid tailoring result
        pass
    try:
        warnings += _prune_unreferenced_languages(tailored, keyword_match_result)
    except Exception:  # noqa: BLE001 - a prune failure must never break a paid tailoring result
        pass
    try:
        warnings += _fix_invented_scale(tailored, master)
    except Exception:  # noqa: BLE001 - never break a paid tailoring result
        pass
    try:
        warnings += _fix_inflated_years(tailored, master)
    except Exception:  # noqa: BLE001 - same rule: never break a paid result
        pass
    # REVIEW lines first: the Workspace keeps only the first 2,000 characters of
    # these, and the routine coverage notes can fill that on their own.
    return [w for w in warnings if str(w).startswith("REVIEW:")] + [w for w in warnings if not str(w).startswith("REVIEW:")]


# --- Tailoring output ceiling (added 2026-09-02) --------------------------
#
# claude_service.tailor_params hardcodes max_tokens=24000. Claude Sonnet 5
# supports up to 128,000 output tokens, and cost_model.MEASURED_THINKING puts
# high-effort two-page thinking at 18,204 tokens - so 24,000 sits only ~30%
# above the measured average, which is a ceiling set inside the working range
# rather than a guard against runaway thinking.
#
# What that cost, measured across every high-effort run on the soma-master
# resume in this database: 6 of 14 jobs (43%) hit stop_reason=max_tokens.
# Each one is billed in full for 24,000 output tokens ($0.1200 at batch
# pricing), the resume is discarded, and batch_runner's truncation retry then
# re-runs the job one effort tier DOWN. So the user pays a high-effort premium
# plus a wasted call and receives a medium-effort resume. Medium-effort runs
# truncated 0 of 4 times.
#
# Raising the ceiling is CHEAPER, because you are billed for tokens generated
# and never for the ceiling:
#     today   24,000 burned + discarded            $0.1200
#           + retry at medium (12,302 output)      $0.0615
#           = $0.1815, and the delivered resume is MEDIUM
#     raised  completes at 26,000 output           $0.1300   28% cheaper
#             completes at 32,000 output           $0.1600   12% cheaper
#             and the delivered resume is the HIGH one that was asked for
#
# Safe on both execution paths: claude_service.tailor_resume and
# batch_runner._run_instant both stream (so the SDK's non-streaming
# long-request cliff does not apply), and the Batches API has no such check
# at all - the vendored comment in tailor_params already says so.
#
# The truncation retry is deliberately left in place as a backstop; it should
# simply stop firing. If it does not, the thinking genuinely is runaway and
# the master resume is the problem, not this number.
TAILOR_MAX_TOKENS = 48_000

_ORIG_TAILOR_PARAMS = claude_service.tailor_params


def _fixed_tailor_params(*args, **kwargs) -> dict:
    params = _ORIG_TAILOR_PARAMS(*args, **kwargs)
    params["max_tokens"] = TAILOR_MAX_TOKENS
    _fence_job_description(params, kwargs.get("job_description", args[1] if len(args) > 1 else None))
    _append_fit_guidance(params, *args, **kwargs)
    return params


# --- Job text fenced as untrusted (added 2026-10-10) -----------------------
#
# The vendored prompts paste the posting straight in after "Job description:".
# app/untrusted.fence() wraps it in markers with a standing "data, not
# instructions" note. The posting sits in the LAST content block (the per-job
# dynamic part, or the single block when caching is off), so the cached prefix
# stays byte identical. Both the tailoring call and the keyword match (which
# also does the post-tailoring re-score) go through here.

def _fence_job_description(params: dict, job_description) -> None:
    try:
        from app import untrusted
        if not job_description:
            return
        content = params["messages"][0]["content"]
        if isinstance(content, str):
            if job_description in content:
                params["messages"][0]["content"] = content.replace(job_description, untrusted.fence(job_description), 1)
            return
        last = content[-1]
        if job_description in last.get("text", ""):
            content[-1] = {**last, "text": last["text"].replace(job_description, untrusted.fence(job_description), 1)}
    except Exception:  # noqa: BLE001 - a fencing failure leaves the call exactly as the vendored code built it
        pass


_ORIG_KEYWORD_MATCH_PARAMS = claude_service.keyword_match_params


def _fixed_keyword_match_params(*args, **kwargs) -> dict:
    params = _ORIG_KEYWORD_MATCH_PARAMS(*args, **kwargs)
    _fence_job_description(params, kwargs.get("job_description", args[1] if len(args) > 1 else None))
    return params


# --- Canonical fit evidence as tailoring guidance (added 2026-09-21) --------
#
# app/intelligence/guidance.py builds a short "what the master resume supports,
# what it does not" block from Job Portal's canonical fit, and app/worker.py
# registers it per (resume, job description) before a run. It is appended to
# the LAST content block, which is the per-job dynamic text (or the single
# uncached block when caching is off), so the cached static prefix stays byte
# identical and the vendored prompt's own rules keep full force. Nothing
# registered means nothing appended: the call is exactly what it was.

def _append_fit_guidance(params: dict, resume_json=None, job_description=None, *args, **kwargs) -> None:
    try:
        from app.intelligence import guidance
        resume_json = kwargs.get("resume_json", resume_json)
        job_description = kwargs.get("job_description", job_description)
        text = guidance.lookup(resume_json, job_description) if resume_json is not None and job_description else None
        if not text:
            return
        content = params["messages"][0]["content"]
        last = content[-1]
        content[-1] = {**last, "text": last["text"] + "\n" + text}
    except Exception:  # noqa: BLE001 - guidance is an extra; a failure leaves the call untouched
        pass


# --- Which jobs were retried at a lower effort (added 2026-09-02) ---------
#
# batch_runner's truncation retry silently re-runs a job one effort tier down
# and says so only through status_cb, which app/worker.py's callback discards
# unless the message parses as a batch record. Nothing reaches the per-job
# record, the email, or the Applications tracker - so a resume the user
# believes was produced at "high" can actually be a "medium" one with no
# indication anywhere.
#
# _run_batch receives both the label and the requests (each carrying its
# custom_id), so wrapping it captures exactly which jobs were retried, with no
# guessing. Keyed per queue directory is unnecessary: worker.py reads and
# clears this between runs.
# Keyed per calling thread, not a single process-global set. app/worker.py
# runs each batch in its own thread (asyncio.to_thread), so with more than one
# run in flight a plain global would let run B's reset wipe run A's flags and
# mix the two runs' retried job ids together - silently, with no error.
#
# CRITICAL: because _record_retried fires deep inside process_queue, it writes
# on the WORKER thread. Anything reading this back from the event loop sees an
# empty set. Both the reset and the read therefore have to happen inside the
# worker thread - see app/worker.py's _process, which does both and returns
# the ids to the caller. Getting this wrong is silent: effort_used simply
# comes out as the run's configured effort for every job, forever.
_RETRIED = threading.local()


def _retried_set() -> set[str]:
    """This thread's retried-custom_id set, created on first use."""
    existing = getattr(_RETRIED, "ids", None)
    if existing is None:
        existing = set()
        _RETRIED.ids = existing
    return existing


def reset_retried() -> set[str]:
    """Clear and return the CALLING thread's set.

    Must be called on the same thread that will run process_queue, i.e. inside
    the asyncio.to_thread worker, not on the event loop. app/worker.py's
    _process does exactly that and returns the set back to the caller.

    Resetting at the start of every process_queue call also matters because
    asyncio.to_thread reuses executor threads: without it, retried ids would
    accumulate across every run that thread ever serves.
    """
    ids = _retried_set()
    ids.clear()
    return ids


_ORIG_RUN_BATCH = batch_runner._run_batch
_ORIG_RUN_INSTANT = batch_runner._run_instant


def _record_retried(requests, label) -> None:
    if "retry" not in (label or "").lower():
        return
    ids = _retried_set()
    for request in requests:
        try:
            ids.add(request["custom_id"])
        except (TypeError, KeyError):
            pass


# --- Surviving a network drop mid-run (added 2026-09-02) -----------------
#
# batch_runner._run_batch polls messages.batches.retrieve() every 30 seconds
# for the whole life of a batch, which is minutes to HOURS. The SDK retries a
# connection error twice and then raises, the exception unwinds out of
# process_queue, and app/worker.py's _fail_run marks the run errored. With
# max_tries=1 (correctly - a paid batch must never auto-retry) nothing picks
# it up again.
#
# The problem is what that abandons: the batch is still running on Anthropic's
# side and WILL be billed. So a few seconds of lost connectivity during an
# hours-long run threw away a paid batch and delivered nothing - no PDFs, no
# email, no tracker rows. Observed for real on 2026-09-02: a run died with
# error_message "Connection error." while its batch carried on.
#
# The fix is to keep polling through transient failures instead of dying on
# the first one. Three rules make this safe:
#
#   1. batches.create is NEVER retried here. Retrying a create would submit a
#      SECOND batch and bill twice - the exact failure the rest of this file
#      exists to prevent. If create fails, no batch exists and the error is
#      allowed to propagate.
#   2. Only transient faults are tolerated: connection errors, timeouts, 429
#      and 5xx. An auth error or a 400 is permanent, so it still raises
#      immediately rather than spinning for an hour.
#   3. The tolerance is bounded. After TRANSIENT_GRACE_SECONDS of CONTINUOUS
#      failure the run gives up, because at that point something is genuinely
#      broken rather than blipping. Any success resets the budget.
TRANSIENT_GRACE_SECONDS = 60 * 60

_TRANSIENT = (
    anthropic.APIConnectionError,   # includes APITimeoutError
    anthropic.RateLimitError,
    anthropic.InternalServerError,
)


def _is_transient(exc: Exception) -> bool:
    if isinstance(exc, _TRANSIENT):
        return True
    status = getattr(exc, "status_code", None)
    return isinstance(status, int) and (status >= 500 or status in (408, 409, 429))


def _with_retry(call, what: str, emit, deadline_seconds: int | None = None):
    """Run `call`, riding out transient network faults for up to
    deadline_seconds of continuous failure. Returns the call's result.

    deadline_seconds defaults to TRANSIENT_GRACE_SECONDS read at CALL time,
    not bound as a default argument at definition time - otherwise the module
    constant is frozen at import and changing it (to tune it, or to make a
    test finish in seconds) silently has no effect.
    """
    if deadline_seconds is None:
        deadline_seconds = TRANSIENT_GRACE_SECONDS
    first_failure = None
    attempt = 0
    while True:
        try:
            result = call()
            if first_failure is not None:
                emit(f"    ...{what} recovered after "
                     f"{time.monotonic() - first_failure:.0f}s of network trouble")
            return result
        except Exception as exc:  # noqa: BLE001 - re-raised below unless transient
            if not _is_transient(exc):
                raise
            now = time.monotonic()
            if first_failure is None:
                first_failure = now
                emit(f"    !! {what} failed ({type(exc).__name__}: {exc}). The batch is "
                     f"still running on Anthropic's side and will be billed, so this keeps "
                     f"retrying for up to {deadline_seconds // 60} minutes rather than "
                     f"abandoning it.")
            elif now - first_failure > deadline_seconds:
                emit(f"    !! {what} still failing after "
                     f"{(now - first_failure) / 60:.0f} minutes, giving up")
                raise
            attempt += 1
            time.sleep(min(30, 2 ** min(attempt, 5)))


def _resilient_run_batch(requests, label, status_cb=None, api_client=None):
    """batch_runner._run_batch with a poll loop that survives a network drop.

    Byte-for-byte the same submission, the same emitted lines and the same
    return shape; only the retrieve/results calls gained tolerance.
    """
    api_client = api_client or claude_service.client

    def emit(message: str) -> None:
        print(message, flush=True)
        if status_cb is not None:
            status_cb(message)

    started_at = time.monotonic()
    # Deliberately NOT wrapped: a retried create would submit a second batch.
    batch = api_client.messages.batches.create(requests=requests)
    batch_id = batch.id
    emit(f"[{label}] started {datetime.now():%H:%M:%S} - submitted batch {batch_id} "
         f"with {len(requests)} requests")

    while True:
        batch = _with_retry(lambda: api_client.messages.batches.retrieve(batch_id),
                            f"[{label}] status check", emit)
        if batch.processing_status == "ended":
            break
        counts = batch.request_counts
        emit(f"[{label}] {batch_runner._format_elapsed(time.monotonic() - started_at)} elapsed - "
             f"{batch.processing_status}: {counts.processing} processing, "
             f"{counts.succeeded} succeeded, {counts.errored} errored")
        time.sleep(batch_runner.POLL_INTERVAL_SECONDS)

    emit(f"[{label}] ended after {batch_runner._format_elapsed(time.monotonic() - started_at)} "
         f"({datetime.now():%H:%M:%S}): {batch.request_counts.succeeded} succeeded, "
         f"{batch.request_counts.errored} errored, {batch.request_counts.expired} expired")
    # The batch has ended and is already billed, so getting the results back
    # matters more here than anywhere else in the run.
    results = _with_retry(lambda: list(api_client.messages.batches.results(batch_id)),
                          f"[{label}] result fetch", emit)
    return {r.custom_id: r.result for r in results}


def _fixed_run_batch(requests, label, status_cb=None, api_client=None):
    _record_retried(requests, label)
    return _resilient_run_batch(requests, label, status_cb, api_client)


def _fixed_run_instant(requests, label, status_cb=None, api_client=None):
    _record_retried(requests, label)
    return _ORIG_RUN_INSTANT(requests, label, status_cb, api_client)


# --- Concurrency-safe duplicate index (added 2026-09-02) ------------------
#
# jd_index.record() is a read-modify-write over one shared JSON file with no
# lock at all. Its own docstring accepts the consequence ("a genuine
# simultaneous write can still drop an entry"), which was tolerable when the
# worker ran one job at a time. It is not tolerable with concurrent runs: a
# dropped entry means an already-DELIVERED job description is no longer
# recognised, so the next time it is queued it gets tailored again and billed
# again - the exact class of double-spend the rest of this file exists to
# stop.
#
# Two layers, because there are two kinds of racer:
#   - threading.Lock covers threads inside one worker process, which is how
#     app/worker.py runs concurrent batches (asyncio.to_thread).
#   - fcntl.flock covers separate processes: a second worker, the vendored
#     CLI (batch_runner.main), or the old Streamlit app if it is ever pointed
#     at the same output directory.
# flock is advisory and per open-file-description, so both layers are needed;
# neither subsumes the other.
_JD_THREAD_LOCK = threading.Lock()
_JD_LOCK_PATH = Path(jd_index.INDEX_PATH).with_suffix(".lock")


@contextmanager
def jd_index_lock():
    """Serialize every read-modify-write of jd_index.json.

    Also exported for app/jd_sync.py, which mirrors the file into SQL: its
    prune step deletes rows absent from the snapshot it loaded, so without
    holding this same lock it could delete an entry another run had just
    written between the load and the delete.
    """
    with _JD_THREAD_LOCK:
        handle = None
        try:
            _JD_LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
            handle = open(_JD_LOCK_PATH, "w")
            fcntl.flock(handle, fcntl.LOCK_EX)
        except OSError:
            handle = None  # a lock we cannot take must not stop a paid run
        try:
            yield
        finally:
            if handle is not None:
                try:
                    fcntl.flock(handle, fcntl.LOCK_UN)
                finally:
                    handle.close()


_ORIG_JD_RECORD = jd_index.record


def _fixed_jd_record(owner, jd_text, job_id, pdf_path) -> None:
    """jd_index.record under the lock above. Behaviour is otherwise the
    vendored one, delegated to rather than reimplemented so the entry shape
    cannot drift."""
    with jd_index_lock():
        _ORIG_JD_RECORD(owner, jd_text, job_id, pdf_path)


# --- PDF rendering is not thread-safe (added 2026-09-02) ------------------
#
# WeasyPrint sits on Pango/cairo/GObject, which are C libraries with process
# global state. app/worker.py now runs each batch in its own thread
# (asyncio.to_thread) so that concurrent runs are possible, and that put
# concurrent WeasyPrint calls in the same process for the first time.
#
# Measured, not assumed: 10 concurrent renders across 5 real master resumes
# **segfaulted the interpreter** (SIGSEGV, core dumped). That is not an
# exception a caller can catch - it kills the whole worker process and takes
# every in-flight run down with it, mid-batch, after their Sonnet calls have
# already been paid for.
#
# The fix is a plain global lock rather than anything clever, because
# rendering is nowhere near the bottleneck: a resume renders in well under a
# second, while the batch it belongs to spends minutes to hours waiting on
# Anthropic's queue. Serialising the render step costs approximately nothing
# and leaves the part that actually benefits from concurrency (the network
# wait) fully parallel.
#
# Reentrant because render_resume_to_pdf calls _render_document while already
# holding the lock. Both are wrapped: _render_document covers page_count and
# the fit_to_pages trim loop, and render_resume_to_pdf additionally covers
# Document.write_pdf, which is cairo work happening outside _render_document.
_RENDER_LOCK = threading.RLock()

_ORIG_RENDER_DOCUMENT = pdf_renderer._render_document
_ORIG_RENDER_TO_PDF = pdf_renderer.render_resume_to_pdf


def _fixed_render_document(resume_data, c2c: bool = False):
    with _RENDER_LOCK:
        return _ORIG_RENDER_DOCUMENT(resume_data, c2c)


def _fixed_render_resume_to_pdf(resume_data, output_path, c2c: bool = False):
    with _RENDER_LOCK:
        return _ORIG_RENDER_TO_PDF(resume_data, output_path, c2c)


def apply() -> None:
    """Install every patch above. Called once from app/__init__.py, after
    the sys.path bridge that makes the vendored flat imports resolve."""
    batch_runner.score_summary = _fixed_score_summary
    batch_runner._retry_effort = _fixed_retry_effort
    claude_service._response_json = _fixed_response_json
    claude_service._keyword_coverage_warnings = _fixed_keyword_coverage_warnings
    claude_service._timeline_gap_warnings = _fixed_timeline_gap_warnings
    claude_service.validate_tailored = _fixed_validate_tailored
    jd_index._jd_dirs = _fixed_jd_dirs
    jd_index.backfill = _fixed_backfill
    usage_report._model_for_label = _fixed_model_for_label
    claude_service.tailor_params = _fixed_tailor_params
    claude_service.keyword_match_params = _fixed_keyword_match_params
    batch_runner._run_batch = _fixed_run_batch
    batch_runner._run_instant = _fixed_run_instant
    jd_index.record = _fixed_jd_record
    pdf_renderer._render_document = _fixed_render_document
    pdf_renderer.render_resume_to_pdf = _fixed_render_resume_to_pdf
