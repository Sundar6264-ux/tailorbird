"""Bulk overnight run via the Batch API: process a day's queued job postings
(dropped as .txt files under queue/) and write tailored resumes + PDFs.

Three batch phases, because each depends on the previous one's output:
  1. The fast model scores the master resume against each job (one request per queue file).
  2. The main model tailors the resume for every job that cleared PRE_TAILOR_FLOOR.
     Each result is then validated, repaired, and fitted to one page locally
     (free — no API call) before anything else happens to it.
  3. The fast model re-scores the FITTED resume, so the reported score describes the
     document that actually got rendered rather than a longer draft of it.

Only one gate can stop a job from producing a PDF: PRE_TAILOR_FLOOR, checked
before any main-model call is paid for. Past that point every job yields a tailored
JSON and a PDF on disk. MATCH_SCORE_THRESHOLD only marks a result for review —
a paid tailoring call is never thrown away for scoring below a number.

Queue-file handling: jobs that produced a PDF move to queue/done/; jobs rejected
below the floor move to queue/rejected/ (a permanent decision, not retried);
duplicate job descriptions move to queue/duplicate/ before anything is paid for;
anything that failed for a transient reason is left in place for the next run.
Intended to run via cron.
"""

import argparse
import hashlib
import json
import re
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from anthropic.types.message_create_params import MessageCreateParamsNonStreaming
from anthropic.types.messages.batch_create_params import Request

import llm_service
import config
import jd_index
import cost_model
import pdf_renderer
import resume_store
from config import RESUME_JSON_PATH, BASE_DIR, OUTPUT_DIR

QUEUE_DIR = BASE_DIR / "queue"  # one .txt file per job description, dropped in during the day
QUEUE_DIR.mkdir(exist_ok=True)

POLL_INTERVAL_SECONDS = 30

# Below this many jobs, a cache write costs more than the reads save - see the
# reasoning in process_queue where use_cache is set.
CACHE_MIN_BATCH_JOBS = 3


def _format_elapsed(seconds: float) -> str:
    """Compact elapsed time: 45s, 6m12s, 1h04m."""
    total = int(seconds)
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours}h{minutes:02d}m"
    if minutes:
        return f"{minutes}m{secs:02d}s"
    return f"{secs}s"


def _run_batch(requests: list[Request], label: str, status_cb=None, api_client=None) -> dict[str, object]:
    """Submit a batch, poll until it ends, and return {custom_id: result}.

    status_cb, if given, is called with a human-readable string on every
    status change instead of (in addition to) printing to stdout — lets
    callers like the Streamlit batch tab show live progress in the UI.

    api_client overrides which LLM client (and API key) the batch bills
    to — defaults to llm_service.client (the server's .env key).
    """
    api_client = api_client or llm_service.client

    # flush=True because stdout is block-buffered when it is redirected to a file
    # (nohup, cron, start_app.sh's streamlit.log). Without it the progress lines
    # sit in a 4KB buffer for the whole run, and a batch that is working normally
    # looks frozen to anyone tailing the log.
    def emit(message: str) -> None:
        print(message, flush=True)
        if status_cb is not None:
            status_cb(message)

    # Batch queue time is unpredictable and size-independent, so the counts alone
    # can repeat unchanged for many minutes. Stamping the start clock time and an
    # elapsed counter on every line is what distinguishes "still queued, 6 minutes
    # in" from "the poller has stopped updating".
    started_at = time.monotonic()
    batch = api_client.messages.batches.create(requests=requests)
    emit(f"[{label}] started {datetime.now():%H:%M:%S} - submitted batch {batch.id} "
         f"with {len(requests)} requests")

    while True:
        batch = api_client.messages.batches.retrieve(batch.id)
        if batch.processing_status == "ended":
            break
        counts = batch.request_counts
        emit(f"[{label}] {_format_elapsed(time.monotonic() - started_at)} elapsed - "
             f"{batch.processing_status}: {counts.processing} processing, "
             f"{counts.succeeded} succeeded, {counts.errored} errored")
        time.sleep(POLL_INTERVAL_SECONDS)

    emit(f"[{label}] ended after {_format_elapsed(time.monotonic() - started_at)} "
         f"({datetime.now():%H:%M:%S}): {batch.request_counts.succeeded} succeeded, "
         f"{batch.request_counts.errored} errored, {batch.request_counts.expired} expired")
    return {r.custom_id: r.result for r in api_client.messages.batches.results(batch.id)}


def _run_cached_batch(
    requests: list[Request], label: str, use_cache: bool, split: bool = True,
    status_cb=None, api_client=None,
) -> dict[str, object]:
    """Run a batch whose requests share a cached prefix, warming the cache first.

    All requests in a phase send the SAME cached prefix (master resume + system
    prompt). A cache read costs 0.1x a base input token; a 1h cache write costs
    2x — a 20x spread. Which one a request gets is decided purely by whether a
    sibling finished writing the prefix before that request started.

    Submitted as one batch, that is a race the scheduler decides, and it is not
    stable. Two consecutive real runs of the tailoring phase:

        Aug 4, 7 jobs, batch took 9m30s:  1 write,  6 reads  -> $0.055
        Aug 5, 6 jobs, batch took 2m41s:  5 writes, 1 read   -> $0.214

    Same prompts, same model, fewer jobs, 4x the cache cost. The slow run was
    cheap BECAUSE it was slow: a contended queue trickled the requests through
    one at a time, so each one after the first found a warm prefix. The fast run
    dispatched everything at once and five requests each wrote their own copy.

    So by default (split=True) the first request goes out as its own batch and
    we wait for it to land. That write is one we pay for regardless; what it
    buys is that every request in the second batch is guaranteed a read. Costs
    roughly one extra batch turnaround (~1-2 min) and saved ~$0.16 on a 6-job run.

    split=False skips that wait and submits everything as ONE batch instead —
    caching is still attempted (cache_control is still on every request; that's
    controlled by whether the caller built them with use_cache in the first
    place, not by this flag), but which requests end up as the Aug-4-style
    lucky reads versus the Aug-5-style unlucky duplicate writes is left to
    the LLM provider's own scheduling, exactly as it was before this split existed.
    Trades a predictable, usually-cheaper outcome for starting the real work
    immediately instead of waiting on a 1-request batch to fully finish first —
    see bulk_form.render_cache_choice's "Fast (single batch)" option.

    This CANNOT affect resume quality. Batch requests are independent — no
    request sees another's input or output — and the params here are byte for
    byte what a single-batch submit would have sent. Only the grouping changes.

    If the warm-up request fails, its failure is merged into the results like any
    other and the remaining jobs still run; they just write their own cache as
    before. Skipped entirely when caching is off (phase 3), split is off, or
    there is nothing to warm the cache FOR (a single request), where the split
    would be pure latency.
    """
    if not use_cache or not split or len(requests) < 2:
        return _run_batch(requests, label, status_cb, api_client)

    warmup = _run_batch(requests[:1], f"{label} cache warm-up", status_cb, api_client)
    remaining = _run_batch(
        requests[1:], f"{label} {len(requests) - 1} remaining", status_cb, api_client
    )
    return {**warmup, **remaining}


def _run_instant(
    requests: list[Request], label: str, status_cb=None, api_client=None
) -> dict[str, object]:
    """Sequential, interactive equivalent of _run_batch: no queue wait, full price.

    Built for process_queue(..., instant=True) — see its docstring. Each
    request becomes a synchronous, STREAMED messages.create call. Streamed,
    not .create(), for the same reason llm_service.tailor_resume already
    streams: tailor_params' max_tokens=24,000 sits above the SDK's
    non-streaming long-request cliff (it refuses a plain create() whose
    max_tokens implies over 10 minutes of generation). Streaming has no such
    limit and works identically for the much smaller fast-model requests too, so
    every request here — whichever phase it's from — takes the same code path.

    Sequential, not concurrent, on purpose: nothing in this pipeline backs off
    on a 429 from the interactive endpoint, and running one at a time is also
    what makes every request AFTER the first read a warm prompt cache for
    free — there is no "N simultaneous writes" race here the way
    _run_cached_batch exists to avoid, so caching just works with no split.

    Wraps each response in the same shape a Batches API result already has
    (.type + .message on success, .type + .error on failure) purely by duck
    typing (SimpleNamespace, not a real SDK type) — so every downstream
    consumer (_result_json, _salvage_result, the truncation-retry check)
    accepts either source with no changes at all.
    """
    api_client = api_client or llm_service.client

    def emit(message: str) -> None:
        print(message, flush=True)
        if status_cb is not None:
            status_cb(message)

    started_at = time.monotonic()
    emit(
        f"[{label}] started {datetime.now():%H:%M:%S} - running {len(requests)} "
        "request(s) immediately (instant mode: full price, no batch queue)"
    )
    results: dict[str, object] = {}
    for i, request in enumerate(requests, 1):
        try:
            with api_client.messages.stream(**request["params"]) as stream:
                message = stream.get_final_message()
            results[request["custom_id"]] = SimpleNamespace(type="succeeded", message=message)
        except Exception as e:  # noqa: BLE001 - one bad request must not stop the rest
            results[request["custom_id"]] = SimpleNamespace(
                type="errored", error=str(e), message=None
            )
        emit(
            f"[{label}] {i}/{len(requests)} done - "
            f"{_format_elapsed(time.monotonic() - started_at)} elapsed"
        )
    return results


def _retry_effort(active_effort: str | None) -> str | None:
    """One tier below the effort actually used, or None if already at the floor.

    "high" is what an unset effort resolves to (see _output_config) so that is
    the fallback here too. Stepping down rather than jumping straight to "low"
    keeps the cost drop proportional to how far this job actually needed to go
    — most truncations clear at the very next tier down.
    """
    levels = cost_model.EFFORT_LEVELS  # ("low", "medium", "high", "xhigh", "max")
    current = active_effort if active_effort in levels else "high"
    idx = levels.index(current)
    return levels[idx - 1] if idx > 0 else None


_CUSTOM_ID_MAX = 64


def _custom_id(stem: str, taken: set[str]) -> str:
    """Turn a queue filename stem into a valid Batch API custom_id.

    The API requires ^[a-zA-Z0-9_-]{1,64}$ and rejects the ENTIRE batch if any
    single request violates it — so one file saved as "Job Description (1).txt"
    used to kill an overnight run of fifty before a single job was scored.
    Everything outside the allowed set collapses to a hyphen, and collisions get
    a numeric suffix so two files can't silently overwrite each other's PDF.
    """
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "-", stem).strip("-")[:_CUSTOM_ID_MAX]
    candidate = cleaned or "job"

    n = 2
    while candidate in taken:
        suffix = f"-{n}"
        candidate = (cleaned or "job")[: _CUSTOM_ID_MAX - len(suffix)] + suffix
        n += 1

    taken.add(candidate)
    return candidate


def _salvage_result(message, salvage_dir: Path | None, custom_id: str,
                    phase: str, error: str) -> str:
    """Write an unparseable-but-billed response to <custom_id>.<phase>.failed.json.

    A result that succeeded on the LLM provider's side but can't be parsed here was
    paid for in full. Truncation is the usual reason: on 2026-08-17 two jobs
    spent 21k of their 24k output budget on thinking, leaving too little for the
    resume body, and the partial JSON was discarded with only an error string
    kept — which then vanished with the terminal that printed it. Whatever the
    model did produce is worth more on disk than in a traceback.

    Deliberately NOT a resume: the file carries the raw text plus the token
    counts that explain the failure, so the next reader can tell a truncation
    from a refusal without re-querying the API. Returns a sentence to append to
    the failure message, or "" if nothing could be written.
    """
    if salvage_dir is None:
        return ""
    text = ""
    try:
        text = next(b.text for b in message.content if b.type == "text")
    except (StopIteration, AttributeError):
        pass
    usage = getattr(message, "usage", None)
    details = getattr(usage, "output_tokens_details", None)
    record = {
        "custom_id": custom_id,
        "phase": phase,
        "error": error,
        "stop_reason": getattr(message, "stop_reason", None),
        "output_tokens": getattr(usage, "output_tokens", None),
        "thinking_tokens": getattr(details, "thinking_tokens", None),
        "raw_text": text,
    }
    path = salvage_dir / f"{custom_id}.{phase}.failed.json"
    try:
        path.write_text(json.dumps(record, indent=2))
    except OSError as e:  # a salvage that raises would mask the real failure
        return f" Could not save the raw response ({e})."
    return f" Raw response saved to {path.name}."


def _result_json(result, failures: dict[str, str], custom_id: str,
                 salvage_dir: Path | None = None, phase: str = "result") -> dict | None:
    """Extract parsed JSON from a batch result, or record a failure and return None.

    salvage_dir, when given, is where an unparseable response is archived — see
    _salvage_result. Nothing is written for a request that errored on
    the LLM provider's side, since there is no response to keep.
    """
    if result.type != "succeeded":
        if result.type == "errored":
            failures[custom_id] = f"batch request errored: {result.error}"
        else:
            failures[custom_id] = f"batch request {result.type}"
        return None
    try:
        return llm_service._response_json(result.message)
    except (RuntimeError, json.JSONDecodeError) as e:
        note = _salvage_result(result.message, salvage_dir, custom_id, phase, str(e))
        failures[custom_id] = f"{e}{note}"
        return None


def process_queue(
    queue_dir: Path,
    status_cb=None,
    output_dir: Path | None = None,
    resume_json: dict | None = None,
    api_client=None,
    floor: int | None = None,
    score_after: bool = True,
    effort: str | None = None,
    skip_duplicates: bool = True,
    cache: bool | None = None,
    cache_split: bool = True,
    instant: bool = False,
) -> tuple[dict[str, Path], dict[str, str], dict[str, dict]]:
    """Run both batch phases for every *.txt file in queue_dir.

    Shared by the CLI (main, below) and the Streamlit batch tab, so there's
    one code path for "process whatever's in this queue dir" regardless of
    how it's triggered.

    queue_dir and output_dir should both be per-caller-scoped (e.g. a unique
    subdirectory per Streamlit session) when multiple users can run batches
    concurrently — otherwise one user's queued files get swept into another
    user's batch, and PDFs can collide. output_dir defaults to the shared
    OUTPUT_DIR for single-operator use (CLI/cron).

    skip_duplicates covers both duplicate guards: identical files within this
    queue, and job descriptions that have already produced a PDF for this master
    resume's owner (see jd_index). False forces every queued job to run and
    reports each duplicate through status_cb instead of dropping it.

    False is not a strange thing to want. Identical text does turn up under two
    genuinely different companies — Epam_DevOps and JPMorgan_SWE3 in this repo's
    own history are byte-identical — and collapsing those means one employer
    never gets a resume, under a PDF named for the other.

    floor overrides llm_service.PRE_TAILOR_FLOOR for this run only, so the
    sidebar can tune it without editing code. score_after=False skips phase 3
    entirely: the PDFs are identical, only the after-score is missing. The
    pre-tailoring score has no such switch — it gates spending and feeds the
    rewrite's keyword gaps, so removing it would change the resume itself.

    The one exception: resume_json carrying llm_service.c2c_gate_optional
    (C2C only) skips the floor REJECTION below — every job still gets scored
    and that score still feeds the rewrite, but none gets rejected for it, and
    the score is left out of match_results' report fields (before_hidden).

    instant=True runs every request through _run_instant (sequential,
    interactive, streamed) instead of the Batches API — full price (no
    BATCH_DISCOUNT), but no queue wait, so an N-job run takes roughly N times
    one interactive tailoring call instead of an unpredictable LLM provider-side
    queue delay. Every other guarantee of this function (dedup, floor
    gating, validation, truncation retry, salvage, reporting) is completely
    unaffected — only how the underlying requests get executed changes;
    _run_instant returns results in the exact same shape _run_batch does.
    cache/cache_split are ignored when instant=True: sequential execution has
    no simultaneous-write race to avoid, so caching (governed by the same
    CACHE_MIN_BATCH_JOBS threshold as always) just works without a split.

    effort sets the thinking depth of the tailoring call for this run only,
    overriding config.TAILOR_EFFORT. None keeps whatever the config says, which
    by default sends no effort field at all and so gets the API default of
    "high". This is the largest single cost lever in the pipeline: thinking was
    82% of output tokens on the 2026-08-16 batch. See cost_model.py.

    resume_json overrides the master resume (defaults to RESUME_JSON_PATH on
    disk); api_client overrides which LLM client/API key the batch
    bills to (defaults to llm_service.client) — both let a session-scoped
    caller (e.g. a friend using their own resume/key) run independently of
    the server's defaults.

    Returns (succeeded, failures, match_results): succeeded maps job_id ->
    rendered PDF path; failures maps job_id -> error reason; match_results maps
    job_id -> a per-job record:

        {"before": <fast result>,          # master resume vs JD
         "after":  <fast result or None>,  # fitted tailored resume vs JD
         "pages":  <int or None>,           # measured page count of the PDF
         "needs_review": <bool>,            # after-score below the advisory bar
         "warnings": [str, ...],            # repairs and advisories
         "trimmed":  [str, ...]}            # content the page fitter cut

    job_id is the queue filename stem sanitized into a valid Batch API
    custom_id, so it may differ slightly from the original filename.

    Only PRE_TAILOR_FLOOR can stop a job before it costs money; past that point
    every job that returns valid output gets a tailored JSON and a PDF written
    to output_dir. MATCH_SCORE_THRESHOLD sets needs_review and nothing more.

    cache overrides the automatic CACHE_MIN_BATCH_JOBS threshold below for
    this run only. None (default) keeps the automatic by-job-count decision.
    True forces caching on even for a small run — worth it if a recent run
    already warmed the cache for this same resume, since the 1h TTL outlives
    any single call to this function. False forces it off, so no request in
    this run ever attempts to read or write the cache at all, at full price.

    cache_split (only meaningful when caching ends up on) chooses HOW: True
    (default) is the deliberate warm-up-then-batch split in
    _run_cached_batch — guarantees only one cache write no matter the job
    count, at the cost of one extra batch turnaround (~1-2 min) waiting for
    that lone warm-up request to finish before the rest are even submitted.
    False submits every request as a single batch immediately instead —
    caching is still attempted on each one, but whether a given request
    lands as a cheap read or an expensive duplicate write is left to
    the LLM provider's own scheduling, same as it was before the split existed (see
    _run_cached_batch's docstring for real before/after numbers). Faster to
    start, unpredictable savings.
    """
    output_dir = output_dir or OUTPUT_DIR
    output_dir.mkdir(parents=True, exist_ok=True)

    done_dir = queue_dir / "done"
    rejected_dir = queue_dir / "rejected"
    duplicate_dir = queue_dir / "duplicate"

    if resume_json is None:
        with open(RESUME_JSON_PATH) as f:
            resume_json = json.load(f)

    job_files = sorted(queue_dir.glob("*.txt"))
    if not job_files:
        return {}, {}, {}

    taken: set[str] = set()
    files_by_id = {_custom_id(f.stem, taken): f for f in job_files}
    jobs = {job_id: f.read_text() for job_id, f in files_by_id.items()}
    failures: dict[str, str] = {}

    # Drop duplicate job descriptions BEFORE the first paid call. Two queue
    # files holding the same text are the same job however they are named, and
    # each one costs a full fast-model score plus a full main-model tailoring call — on
    # 2026-08-17 Bluelight_DE.txt and Snowflake_SWE_BE.txt were byte-identical
    # and both were billed, for one usable resume.
    #
    # The first file in sorted order wins, so which copy survives is
    # deterministic rather than filesystem-dependent. Copies move to
    # queue/duplicate/ and not to queue/rejected/, which means "scored below the
    # floor" — a judgement about fit. Mixing the two would make that folder
    # impossible to read.
    seen: dict[str, str] = {}
    for job_id in list(jobs):
        fingerprint = jd_index.fingerprint(jobs[job_id])
        original = seen.setdefault(fingerprint, job_id)
        if original == job_id:
            continue
        if not skip_duplicates:
            # Forced: say so rather than proceeding quietly. A user who ticked
            # the box still wants to know which files were identical, because
            # the usual cause is a mis-saved paste rather than a real repost.
            if status_cb is not None:
                status_cb(
                    f"note: {job_id} is identical to {original} — tailoring "
                    f"both, duplicates were forced"
                )
            continue
        failures[job_id] = (
            f"identical job description to {original} — skipped before any API "
            f"call, so it cost nothing (moved to queue/duplicate/)"
        )
        duplicate_dir.mkdir(exist_ok=True)
        files_by_id[job_id].rename(duplicate_dir / files_by_id[job_id].name)
        del jobs[job_id]

    # The same guard across runs. Within-run dedup only sees this queue; the
    # index sees every JD that has already produced a PDF for this person, so a
    # posting re-queued next month is caught too. Only DELIVERED jobs are
    # indexed, so anything that failed last time still re-runs — see jd_index.
    if skip_duplicates:
        owner = jd_index.owner_of(resume_json)
        for job_id in list(jobs):
            prior = jd_index.lookup(owner, jd_index.fingerprint(jobs[job_id]))
            if prior is None:
                continue
            failures[job_id] = (
                f"already tailored for {owner} — {jd_index.describe(prior)}. "
                f"Skipped before any API call, so it cost nothing (moved to "
                f"queue/duplicate/). Tick 'Run duplicate job descriptions anyway' "
                f"— or answer y to the same question in the terminal — to redo it."
            )
            duplicate_dir.mkdir(exist_ok=True)
            files_by_id[job_id].rename(duplicate_dir / files_by_id[job_id].name)
            del jobs[job_id]

    # Every queued job was a duplicate. Returning here keeps an empty batch from
    # being submitted, which the API rejects outright.
    if not jobs:
        return {}, failures, {}

    # The user's explicit page choice if they made one, otherwise derived from
    # career length — read off the master resume so the same setting drives both
    # the tailoring prompt's bullet budget and the page fitter. They must agree:
    # a prompt writing to two pages against a fitter enforcing one produces a
    # resume trimmed from the end rather than selected.
    target_pages = llm_service.target_pages_for(resume_json)
    # From the master resume, same as target_pages above — c2c_mode never
    # appears on resume_json AFTER tailoring (it's a pipeline key, stripped
    # before the model sees it — see llm_service._for_model), so this is
    # the only point that can still read it.
    is_c2c = llm_service.is_c2c(resume_json)
    # C2C-only, see llm_service.c2c_gate_optional: skips floor rejection
    # below and hides the fit score from this run's report. The fast-model call
    # itself and its missing_keywords feed into tailoring are unaffected.
    c2c_skip_gate = llm_service.c2c_gate_optional(resume_json)

    # Prompt caching only pays off if the cached prefix is actually READ BACK.
    # Two things decide that:
    #
    #  - Batch size. A 1h cache write costs about 2x a normal input token, and a
    #    cache read about 0.1x. Writing once and reading N-1 times beats paying
    #    full price N times only from roughly 3 jobs up. Below that, caching is
    #    switched off entirely rather than sold as an optimisation.
    #
    #  - TTL. Not for the reason this comment used to give: the clock starts when
    #    the prefix is WRITTEN (when a request is processed), not when the batch
    #    is submitted, and every read refreshes it — so queue time never eats the
    #    window, and the old "small batch waited out the 5 minutes" story was
    #    wrong. The 1h TTL earns its higher write premium by surviving BETWEEN
    #    runs instead: an interactive single-job run earlier in the evening
    #    leaves a warm prefix the overnight batch reads for free. Measured on the
    #    Aug 4 run, where all 7 keyword-match requests read a prefix that no
    #    request in that batch had written.
    #
    # Whether a read happens WITHIN one batch is a separate problem that the TTL
    # cannot fix — see _run_cached_batch. `cache` (the parameter) overrides this
    # automatic call when the caller has a reason to know better than the job
    # count alone — see process_queue's docstring.
    use_cache = (len(jobs) >= CACHE_MIN_BATCH_JOBS) if cache is None else cache
    ttl = "1h" if use_cache else None

    # Phase 1: the fast model keyword matching for every queued job.
    match_requests = [
        Request(
            custom_id=job_id,
            params=MessageCreateParamsNonStreaming(
                **llm_service.keyword_match_params(resume_json, jd, ttl, use_cache)
            ),
        )
        for job_id, jd in jobs.items()
    ]
    match_results = (
        _run_instant(match_requests, "keyword-match", status_cb, api_client)
        if instant else
        _run_cached_batch(match_requests, "keyword-match", use_cache, cache_split, status_cb, api_client)
    )

    # match_results_by_job[job_id] = {"before": ..., "after": ...} — "after"
    # stays None for anything that never reaches the re-scoring phase.
    match_results_by_job: dict[str, dict] = {}
    for job_id in jobs:
        result = match_results.get(job_id)
        if result is None:
            failures[job_id] = "no result returned for this custom_id"
            continue
        parsed = _result_json(result, failures, job_id, output_dir, "keyword-match")
        if parsed is not None:
            match_results_by_job[job_id] = {
                "before": parsed,
                "after": None,
                "pages": None,
                "needs_review": False,
                "warnings": [],
                "trimmed": [],
                # Report surfaces (score_summary, job_report_fields) blank the
                # fit score/verdict/rationale when this is set — see
                # llm_service.c2c_gate_optional.
                "before_hidden": c2c_skip_gate,
            }

    if not match_results_by_job:
        return {}, failures, {}

    def reject(job_id: str, reason: str) -> None:
        failures[job_id] = f"{reason} (moved to queue/rejected/, won't be retried automatically)"
        rejected_dir.mkdir(exist_ok=True)
        files_by_id[job_id].rename(rejected_dir / files_by_id[job_id].name)

    active_floor = llm_service.PRE_TAILOR_FLOOR if floor is None else floor
    matches: dict[str, dict] = {}
    for job_id, scores in match_results_by_job.items():
        before = scores["before"]
        score = before["match_score"]
        if not c2c_skip_gate and score < active_floor:
            # Include the fit rationale: for a rejected job that assessment is the
            # only output the user gets, and it's the part worth reading.
            rationale = before.get("fit_rationale") or ""
            reject(
                job_id,
                f"job fit {score} is below the {active_floor} "
                f"floor — not tailored. {rationale}".strip(),
            )
        else:
            matches[job_id] = scores["before"]

    if not matches:
        return {}, failures, match_results_by_job

    # Phase 2: the main model tailoring for every job that cleared the floor.
    tailor_requests = [
        Request(
            custom_id=job_id,
            params=MessageCreateParamsNonStreaming(
                **llm_service.tailor_params(
                    resume_json, jobs[job_id], matches[job_id], ttl, use_cache, effort
                )
            ),
        )
        for job_id in matches
    ]
    tailor_results = (
        _run_instant(tailor_requests, "tailor", status_cb, api_client)
        if instant else
        _run_cached_batch(tailor_requests, "tailor", use_cache, cache_split, status_cb, api_client)
    )

    # Truncation retry: stop_reason "max_tokens" here almost always means the
    # model spent the ENTIRE budget deliberating and never got to write the
    # resume (measured 2026-08-19: 6 jobs in one batch hit 23.4k-24.0k
    # thinking tokens against a 24k cap, with 0-1.4k chars of actual output).
    # Raising max_tokens doesn't fix that - it only raises the ceiling the
    # runaway thinking eventually hits, and bills for however much further it
    # goes. A lower effort tier caps the thinking budget itself, which is the
    # actual lever. One retry only: a second truncation is a real failure, not
    # bad luck. Reuses ttl/use_cache so a warm prefix from the first attempt
    # is read, not rewritten.
    truncated = [
        job_id for job_id, result in tailor_results.items()
        if getattr(result, "type", None) == "succeeded"
        and getattr(result.message, "stop_reason", None) == "max_tokens"
    ]
    retry_effort = _retry_effort(effort)
    if truncated and retry_effort is not None:
        if status_cb:
            status_cb(
                f"[tailor] {len(truncated)} job(s) hit the thinking budget at "
                f"'{effort or 'high'}' effort - retrying at '{retry_effort}'"
            )
        retry_requests = [
            Request(
                custom_id=job_id,
                params=MessageCreateParamsNonStreaming(
                    **llm_service.tailor_params(
                        resume_json, jobs[job_id], matches[job_id], ttl, use_cache, retry_effort
                    )
                ),
            )
            for job_id in truncated
        ]
        retry_results = (
            _run_instant(retry_requests, "tailor retry (lower effort)", status_cb, api_client)
            if instant else
            _run_batch(retry_requests, "tailor retry (lower effort)", status_cb, api_client)
        )
        tailor_results.update(retry_results)

    # Validate/repair, then fit to one page and render — all local and free, and
    # all BEFORE re-scoring, so the score describes the PDF that actually exists
    # rather than a longer draft that got trimmed afterwards.
    succeeded: dict[str, Path] = {}
    tailored_by_job: dict[str, dict] = {}
    for job_id in matches:
        result = tailor_results.get(job_id)
        if result is None:
            failures[job_id] = "no result returned for this custom_id"
            continue
        tailored = _result_json(result, failures, job_id, output_dir, "tailor")
        if tailored is None:
            continue
        try:
            warnings = llm_service.validate_tailored(
                tailored, resume_json, matches.get(job_id)
            )
        except RuntimeError as e:
            failures[job_id] = str(e)
            continue

        candidate_name = tailored.get("contact", {}).get("name", "Unknown")
        pdf_path = pdf_renderer.default_output_path(candidate_name, job_id, output_dir)
        # Per-job try/except: a rendering failure on ONE resume must not abort the
        # batch. Without this, a single malformed result loses every job still
        # queued behind it, after their tailoring calls were already paid for.
        try:
            fitted, pdf_path, pages, trimmed = pdf_renderer.render_fitted_resume(
                tailored, pdf_path, target_pages, is_c2c
            )
        except Exception as e:  # noqa: BLE001 - any render failure is per-job, not fatal
            # The tailored JSON still has value even with no PDF - archive it so
            # the main-model call isn't a total loss.
            fallback = pdf_path.with_suffix(".failed.json")
            fallback.write_text(json.dumps(tailored, indent=2))
            failures[job_id] = (
                f"PDF rendering failed: {type(e).__name__}: {e}. Tailored JSON "
                f"saved to {fallback.name}."
            )
            continue
        pdf_path.with_suffix(".json").write_text(json.dumps(fitted, indent=2))

        # Free, local check that the skills actually survive into the PDF's text
        # layer - what an ATS reads. See pdf_renderer.unextractable_skills.
        unextractable = pdf_renderer.unextractable_skills(fitted, pdf_path)
        if unextractable:
            warnings.append(
                "ATS-INVISIBLE: these skills are in the resume but cannot be "
                "extracted from the PDF text: " + ", ".join(unextractable)
            )

        if pages > target_pages:
            warnings.append(
                f"Could not fit to {target_pages} page(s) — rendered {pages}. "
                "Bullets are too long, or too many entries were kept."
            )

        record = match_results_by_job[job_id]
        record["pages"] = pages
        record["warnings"] = warnings
        record["trimmed"] = trimmed

        tailored_by_job[job_id] = fitted
        succeeded[job_id] = pdf_path
        # Indexed only now, with a PDF on disk — see jd_index for why delivery
        # rather than submission is the moment that counts.
        jd_index.record(jd_index.owner_of(resume_json), jobs[job_id], job_id, pdf_path)

        done_dir.mkdir(exist_ok=True)
        files_by_id[job_id].rename(done_dir / files_by_id[job_id].name)

    if not tailored_by_job:
        return succeeded, failures, match_results_by_job

    if not score_after:
        # Asked for one scoring pass, not two. The PDFs are already written and
        # unaffected; what is skipped is the QA number, not any resume content.
        if status_cb:
            status_cb("skipping the post-tailoring re-score (scoring set to before only)")
        return succeeded, failures, match_results_by_job

    # Phase 3: re-score the fitted resumes. Caching is off — every tailored
    # resume is unique, so a cache write would cost extra and never be read.
    # A failure here costs the score, not the resume: the PDF is already written.
    rescore_requests = [
        Request(
            custom_id=job_id,
            params=MessageCreateParamsNonStreaming(
                **llm_service.keyword_match_params(
                    llm_service.scoreable_resume(fitted), jobs[job_id], cache=False
                )
            ),
        )
        for job_id, fitted in tailored_by_job.items()
    ]
    rescore_results = (
        _run_instant(rescore_requests, "rescore", status_cb, api_client)
        if instant else
        _run_batch(rescore_requests, "rescore", status_cb, api_client)
    )

    for job_id in tailored_by_job:
        record = match_results_by_job[job_id]
        result = rescore_results.get(job_id)
        after = (
            _result_json(result, {}, job_id, output_dir, "rescore")
            if result is not None
            else None
        )
        if after is None:
            record["warnings"].append(
                "Re-scoring failed for this job — the PDF is fine, only the "
                "after-score is missing."
            )
            continue

        record["after"] = after
        if after["match_score"] < llm_service.MATCH_SCORE_THRESHOLD:
            record["needs_review"] = True
            record["warnings"].append(
                f"ATS score {after['match_score']} is below the advisory "
                f"{llm_service.MATCH_SCORE_THRESHOLD} bar — review before sending."
            )
        # The actionable part of a low score: requirements nothing in the master
        # resume can support. No amount of rewording adds these.
        if after.get("missing_must_haves"):
            record["warnings"].append(
                "Unmet must-haves: " + ", ".join(after["missing_must_haves"])
            )

    return succeeded, failures, match_results_by_job


def main():
    parser = argparse.ArgumentParser(description="Batch-tailor resumes for queued job descriptions.")
    parser.add_argument("--queue-dir", default=str(QUEUE_DIR))
    # Same knobs the Streamlit sidebar offers, so a terminal run and a browser
    # run can be given identical settings. Defaults come from config, which is
    # also what .env overrides — leaving them unset here reproduces exactly
    # what the app does out of the box.
    parser.add_argument(
        "--floor",
        type=int,
        default=None,
        help=f"reject jobs scoring below this before tailoring "
             f"(default {llm_service.PRE_TAILOR_FLOOR})",
    )
    parser.add_argument(
        "--no-rescore",
        action="store_true",
        help="skip the post-tailoring re-score; PDFs are identical, only the "
             "ATS score is missing",
    )
    parser.add_argument(
        "--effort",
        choices=cost_model.EFFORT_LEVELS,
        default=None,
        help="thinking depth for tailoring — the main cost lever "
             f"(default {config.TAILOR_EFFORT or 'high, the API default'}). "
             "Run `python cost_model.py` to see what each level costs.",
    )
    parser.add_argument(
        "--cache",
        choices=["auto", "always", "fast", "never"],
        default="auto",
        # Same four one-liners as bulk_form._CACHE_ONE_LINERS (the Streamlit
        # surfaces' canonical wording) — restated here rather than imported
        # so this CLI has no Streamlit import just for four sentences, but
        # kept as close to word-for-word as argparse's plain-text help allows.
        help=f"prompt caching for this run: 'auto' (default) caches "
             f"automatically once the queue has {CACHE_MIN_BATCH_JOBS}+ jobs "
             "to make it worth it — the safe default. 'always' forces "
             "caching on with a guaranteed-cheap warm-up wait, even for a "
             "small run. 'fast' forces caching on with no wait — savings "
             "depend on the LLM provider's own timing, not guaranteed. 'never' "
             "skips caching entirely — full price every time, but nothing "
             "to wait for.",
    )
    args = parser.parse_args()
    cache, cache_split = {
        "auto": (None, True),
        "always": (True, True),
        "fast": (True, False),
        "never": (False, True),
    }[args.cache]

    queue_dir = Path(args.queue_dir)
    if not any(queue_dir.glob("*.txt")):
        print(f"No queued job descriptions found in {queue_dir}")
        return

    # Same pre-flight the Streamlit sidebar and interactive_batch run. Without
    # it this path used to submit the batch first and only discover a malformed
    # master resume after every fast model AND the main model call had already been paid for.
    with open(RESUME_JSON_PATH) as f:
        resume_json = json.load(f)
    errors, warnings = resume_store.check_master_resume(resume_json)
    for warning in warnings:
        print(f"  warning: {warning}")
    if errors:
        print(f"\n{RESUME_JSON_PATH} can't be used yet:")
        for problem in errors:
            print(f"  - {problem}")
        print("Queued job files are untouched — nothing was submitted.")
        return

    try:
        succeeded, failures, match_results = process_queue(
            queue_dir,
            resume_json=resume_json,
            floor=args.floor,
            score_after=not args.no_rescore,
            effort=args.effort,
            cache=cache,
            cache_split=cache_split,
        )
    except llm_service.CREDENTIAL_ERRORS as e:
        print(llm_service.credential_error_message(e))
        print("Queued job files are untouched — rerun once the key/account issue is fixed.")
        return
    print_summary(succeeded, failures, match_results)


def score_summary(scores: dict) -> str:
    """Render a job's scores for display. Shared by every display surface.

    Deliberately NOT "before -> after". The two numbers measure different
    documents: "before" scores the full master resume (a fit screen - is this
    job worth applying to), "after" scores the one-page PDF that gets submitted.
    An arrow between them reads as an improvement or a regression, and it is
    neither. The ATS number leads because it is the only one describing what a
    recruiter's system will actually receive.

    before_hidden (C2C-only, see llm_service.c2c_gate_optional) means the
    job was tailored regardless of its fit score, so that score is left out
    here — it never gated anything and would misleadingly read as a filter
    result. The after-score, when there is one, is unaffected: it's a
    separate, still-optional pass, not tied to before_hidden.
    """
    hidden = bool(scores.get("before_hidden"))
    ats = (scores.get("after") or {}).get("match_score")
    if hidden:
        return f"ATS {ats}" if ats is not None else "tailored (fit score off)"
    fit = (scores.get("before") or {}).get("match_score", "?")
    if ats is None:
        return f"job fit {fit}, not tailored"
    return f"ATS {ats} (job fit {fit})"


def job_report_fields(job_id: str, scores: dict) -> dict:
    """The single source of truth for WHICH fields a finished job reports.

    Both display surfaces build their output from this dict: the plain-text
    summary below (used by the CLI and interactive_batch) and the Streamlit
    batch tab. Add a field here and it appears in both.

    They used to select fields independently, and drifted: missing_keywords and
    the biggest-gap note existed in the data all along but were rendered by only
    one of the two surfaces, which nobody noticed until they were compared side
    by side. Rendering still belongs to each surface — Streamlit needs download
    buttons and expanders, the terminal needs indented text — but the selection
    is no longer duplicated.
    """
    before = scores.get("before") or {}
    hidden = bool(scores.get("before_hidden"))
    # Keyword lists come from the after-score where there is one, so "matched"
    # and "missing" describe the same single document rather than two different
    # ones. Falls back to the before-score when re-scoring failed.
    after = scores.get("after") or before

    return {
        "job_id": job_id,
        "summary": score_summary(scores),
        "pages": scores.get("pages"),
        "needs_review": bool(scores.get("needs_review")),
        # Blanked when before_hidden (C2C "tailor every job" mode, see
        # llm_service.c2c_gate_optional) — the fit verdict/rationale/gap
        # describe a score that never gated this job, so surfacing them here
        # would read as a filter result that didn't happen.
        "fit_verdict": "" if hidden else (before.get("fit_verdict") or ""),
        "fit_rationale": "" if hidden else (before.get("fit_rationale") or ""),
        "matched_keywords": after.get("matched_keywords") or [],
        "missing_keywords": after.get("missing_keywords") or [],
        # The biggest gap is a fact about the candidate's background ("is this
        # job worth applying to"), not about the rendered page — so it always
        # comes from the before-score, even when an after-score exists.
        "notes": "" if hidden else (before.get("notes") or ""),
        "warnings": scores.get("warnings") or [],
        "trimmed": scores.get("trimmed") or [],
    }


def job_report_lines(job_id: str, pdf_path: Path, scores: dict) -> list[str]:
    """Render one finished job as plain text lines, for the CLI and
    interactive_batch. Field selection comes from job_report_fields, so this
    cannot drift from the Streamlit batch tab."""
    fields = job_report_fields(job_id, scores)
    flag = "REVIEW" if fields["needs_review"] else "OK"
    pages = fields["pages"]

    lines = [
        f"  {flag:6} {job_id} ({fields['summary']}"
        + (f", {pages} page{'s' if pages != 1 else ''}" if pages else "")
        + f"): {pdf_path}",
    ]
    if fields["fit_verdict"]:
        lines.append(f"         fit: {fields['fit_verdict'].upper()} — "
                     f"{fields['fit_rationale']}")
    lines.append(
        f"         matched keywords: {', '.join(fields['matched_keywords']) or 'none'}"
    )
    if fields["missing_keywords"]:
        lines.append(
            f"         missing keywords: {', '.join(fields['missing_keywords'])}"
        )
    if fields["notes"]:
        lines.append(f"         biggest gap: {fields['notes']}")
    for warning in fields["warnings"]:
        lines.append(f"         ! {warning}")
    if fields["trimmed"]:
        lines.append(
            f"         trimmed {len(fields['trimmed'])} item(s) to fit the page limit"
        )
    return lines


def print_summary(
    succeeded: dict[str, Path], failures: dict[str, str], match_results: dict[str, dict]
) -> None:
    review = sum(1 for j in succeeded if match_results.get(j, {}).get("needs_review"))
    print(
        f"\nDone: {len(succeeded)} resume(s) generated"
        + (f" ({review} flagged for review)" if review else "")
        + f", {len(failures)} failed."
    )
    for job_id, pdf_path in succeeded.items():
        for line in job_report_lines(job_id, pdf_path, match_results.get(job_id, {})):
            print(line)
    for job_id, reason in failures.items():
        print(f"  FAIL {job_id}: {reason}")
    if failures:
        print(
            "Jobs rejected below the pre-tailoring floor moved to queue/rejected/ "
            "(won't auto-retry); duplicates moved to queue/duplicate/ unpaid; "
            "other failed queue files were left in place and will be retried on "
            "the next run."
        )


if __name__ == "__main__":
    main()
