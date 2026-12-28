"""arq background task that runs a submitted batch - the FastAPI/HTMX
equivalent of bulk_runner.py's background thread, minus the file-based
status (see app/runs.py). Reuses batch_runner.process_queue, email_service,
recover_batch and usage_report exactly as the old app does; only the
persistence layer around them changed.

Run with:  arq app.worker.WorkerSettings
"""

import asyncio
import json
import logging
import re
import shutil
import time
from datetime import datetime, timedelta
from email.utils import formataddr
from pathlib import Path

import anthropic
import app  # noqa: F401 - runs the sys.path bootstrap for app/legacy/
import batch_runner
import llm_service
import cost_model
import email_service
import recover_batch
import usage_report
from arq import cron
from arq.worker import func
from arq.connections import RedisSettings

from app import idempotency, jd_similarity, job_naming, legacy_patches, mailer, outbox, panel, run_cost, runs, settings, usage
from app.intelligence import config as _fit_config, gate as fit_gate, guidance as fit_guidance, tailor as fit_tailor
from app import queue as queue_mod
from app.db import get_connection
from app.jd_sync import sync_jd_index_to_db

logger = logging.getLogger("arq.worker")

# email_service.send_bulk_results (vendored, never edited) joins its body
# lines with a single "\n" - the Drive-link line and the very next
# "(report.txt is also attached...)" line have no blank line between them.
# Several email clients (Gmail included) re-flow single-newline-separated
# lines into one paragraph for display, and their auto-linker then greedily
# extends the URL to swallow the following "(report.txt" text - a broken
# link the recipient has to manually trim back to the real folder id to use.
# Can't fix the wording in the vendored file itself, so this wraps the one
# seam where the fully-composed message crosses out of send_bulk_results
# (email_service._send, right before the real SMTP send) and inserts the
# missing blank line directly in the message body - same "wrap/post-process
# a vendored function's result" pattern as the PDF-renaming step below,
# just applied to the outgoing message instead of the rendered PDFs.
#
# The same seam also adds a display name to the From header - send_bulk_results
# and send_failure_notice both set msg["From"] = config.SMTP_FROM (a bare
# address, no name), same gap app/mailer.py's own send() had until it started
# passing a formataddr()-wrapped From instead - and appends the same "Powered
# by Flockara" line app/mailer.py's own send() appends to every email, since
# these vendored emails have no other seam to add it at (plain text only, no
# HTML alternative, so it can't be centered the way mailer.py's HTML version
# is - a plain trailing line is the closest equivalent here). Also copies the
# sent message into the IMAP Sent folder afterward, via app/mailer.py's own
# _append_to_sent - iCloud does not do this automatically for a raw smtplib
# send (verified directly, see that function's docstring), so without this
# a bulk-results email would never show up in Sent the way Gmail always did.
_DRIVE_LINK_RUN_ON = re.compile(r"(https?://\S+)\n(\()")
_original_send = email_service._send
_VENDORED_SIGN_OFF = re.compile(r"\u2014 Tailorbird\s*$")


def _send_with_body_fix(msg):
    for part in msg.walk():
        if part.get_content_type() != "text/plain" or part.get_filename() is not None:
            continue
        try:
            text = part.get_content()
        except Exception:
            continue
        fixed = _DRIVE_LINK_RUN_ON.sub(r"\1\n\n\2", text)
        # The vendored bodies sign off with a bare dash and "Tailorbird"; use the
        # same signature app/mailer.py puts on every other email instead.
        fixed = _VENDORED_SIGN_OFF.sub(mailer._SIGNATURES["tailorbird"].lstrip("\n"), fixed.rstrip())
        fixed += "\n\nPowered by Flockara"
        part.set_content(fixed)
        break
    _add_results_cc(msg)
    from_addr = msg["From"]
    if from_addr and "<" not in from_addr:
        del msg["From"]
        msg["From"] = formataddr(("Tailorbird", from_addr))
    result = _original_send(msg)
    mailer._append_to_sent(msg.as_bytes())
    return result


def _add_results_cc(msg):
    """Cc the addresses saved in results_email_cc for this recipient, on the results email only (the failure
    notice has its own fixed subject and is left alone). smtplib's send_message delivers to Cc as well."""
    to = (msg["To"] or "").strip().lower()
    if not to or msg["Cc"] or (msg["Subject"] or "").startswith("Tailorbird: bulk run failed"):
        return
    try:
        from app.db import get_connection
        conn = get_connection()
        try:
            row = conn.execute("SELECT cc FROM results_email_cc WHERE lower(to_email) = ?", (to,)).fetchone()
        finally:
            conn.close()
    except Exception:
        logger.exception("results cc lookup failed; sending without cc")
        return
    cc = [a.strip() for a in (row[0] if row else "").split(",") if "@" in a and a.strip().lower() != to]
    if cc:
        msg["Cc"] = ", ".join(cc)


email_service._send = _send_with_body_fix
# The report's cost section covers the whole run, not only the batches (see
# app/run_cost.py). Same wrap-the-vendored-function pattern as _send above.
email_service._build_report = run_cost.report_with_run_total(email_service._build_report)


def _resolve_pages(run: dict, resume_json: dict) -> int:
    """The page count this run actually tailored at - needed to estimate
    what a skipped duplicate would have cost (see cost_model.estimate's
    pages argument). Mirrors panel.compute's own resolution."""
    if run["c2c_enabled"]:
        return run["c2c_pages"] or llm_service.C2C_DEFAULT_PAGES
    explicit = panel.PAGE_CHOICES.get(run["page_mode"])
    return explicit or llm_service.auto_pages_for(resume_json)

_CACHE_LABEL_TO_CACHE = {"auto": None, "always": True, "fast": True, "never": False}


def _resolve_cache(run: dict) -> tuple[bool | None, bool]:
    if run["processing_mode"] == "instant":
        return None, True
    return _CACHE_LABEL_TO_CACHE.get(run["cache_choice"]), bool(run["cache_split"])


# "Smart effort" (Run Settings checkbox, added 2026-09-02): strong/good-fit
# jobs tailor at panel.smart_effort_tier()'s cheaper tier automatically;
# stretch/poor-fit jobs (and anything the grouping call below couldn't
# classify) keep exactly the effort selected in Run Settings - unchanged
# from what a run gets with the checkbox off.
_SMART_EFFORT_EASY_VERDICTS = {"strong fit", "good fit"}


_POOR_FIT_VERDICT = "poor fit"


def _fit_verdicts(resume_json: dict, jobs: list[dict], api_client) -> dict[str, str]:
    """One up-front fast-model fit read per job, keyed by stem.

    Uses llm_service.match_keywords - the SAME prompt/schema
    batch_runner.process_queue's own phase-1 scoring runs internally a moment
    later for the very same resume+JD, so (at temperature 0, see
    keyword_match_params) it reproduces the identical fit_verdict. There is no
    seam inside process_queue to reuse its result, so this genuinely is a
    second fast-model scoring pass (~$0.01/job) - the Run Settings copy says so.

    Computed ONCE here and shared by both features that need it (smart effort
    and skip-poor-fit) rather than once each, so ticking both boxes costs the
    same as ticking one.

    Any failure leaves the job out of the returned map entirely, and both
    callers treat "absent" as the safe answer: tailor it, at the harder tier.
    A scoring blip must never silently drop a real job.
    """
    verdicts: dict[str, str] = {}
    for job in jobs:
        try:
            result = llm_service.match_keywords(
                resume_json, job["jd"], api_client=api_client, cache=True
            )
            verdicts[job["stem"]] = (result.get("fit_verdict") or "").strip().lower()
        except Exception:  # noqa: BLE001 - a scoring failure must not drop the job
            continue
    return verdicts


def _coverage_recheck(fitted: dict, before_scores: dict) -> list[str]:
    """Re-run the keyword-coverage check against the resume that was actually
    RENDERED, not the pre-trim draft.

    batch_runner calls llm_service.validate_tailored BEFORE
    pdf_renderer.render_fitted_resume trims the document to fit its page
    budget, so a keyword whose only supporting bullet was cut for space is
    still reported to the user as "covered in the bullet". The report and the
    delivered PDF can disagree, and the report is what gets trusted.

    Cheap and local - no API call, the fitted resume is already on disk next
    to its PDF. Returns only warnings that are NEW relative to the pre-trim
    pass, so the user sees "this was true before trimming and is not now"
    rather than the same advisory twice.
    """
    try:
        return llm_service._keyword_coverage_warnings(fitted, before_scores)
    except Exception:  # noqa: BLE001 - a diagnostic must never break a paid result
        return []


def _page_fill_warning(pdf_path: Path, target_pages: int) -> str | None:
    """Warn when a multi-page target renders mostly empty on its last page.

    prompts/length/two_page_tail.md is explicit that this is the one failure
    the pipeline cannot repair ("the fitter can only cut, never extend"), and
    nothing measured it: batch_runner warns only when the resume runs LONG.
    A two-page resume whose second page is a third full reads worse than a
    tight one-pager.

    Free: the PDF is already written, and pypdf is already a dependency (see
    pdf_renderer.unextractable_skills). Character count per page is a proxy,
    not a layout measurement, so the threshold is deliberately generous - this
    should fire on an obviously thin page, never on a merely short one.
    """
    if target_pages < 2:
        return None
    try:
        from pypdf import PdfReader

        pages = PdfReader(pdf_path).pages
        if len(pages) < target_pages:
            return (
                f"Rendered {len(pages)} page(s) against a {target_pages}-page target - "
                "the resume came out short. The page fitter can only trim, never extend, "
                "so add material to the master resume or drop to a 1-page target."
            )
        counts = [len((p.extract_text() or "").strip()) for p in pages[:target_pages]]
        if len(counts) < 2 or not counts[0]:
            return None
        fill = counts[-1] / counts[0]
        if fill < 0.35:
            return (
                f"Page {len(counts)} looks close to empty (roughly {fill * 100:.0f}% of "
                f"page 1's text). A part-filled final page reads as padding - consider a "
                "1-page target for this job, or more master-resume material."
            )
    except Exception:  # noqa: BLE001 - a diagnostic must never break a paid result
        return None
    return None


def _merge_smart_queue_dirs(queue_dir: Path, sub_dirs: list[Path]) -> None:
    """Move done/rejected/duplicate from each smart-effort sub-queue back up
    into queue_dir's own done/rejected/duplicate - restores the exact
    directory shape a single process_queue() call would have left.

    Needed because email_service (vendored, never edited) reads two
    different views of queue_dir: _build_results_zip globs it recursively
    (rglob), which would find the split subdirectories fine on its own, but
    _drive_files looks specifically at queue_dir/"done" - a direct,
    non-recursive lookup - and would silently see it as empty (no Drive
    attachments) if "done" only ever existed under the two sub-queue dirs.
    Same "wrap/post-process a vendored function's result" pattern as the
    PDF-renaming step and the Drive-link body fix above, just applied to a
    directory tree instead of file contents.
    """
    for sub in sub_dirs:
        for name in ("done", "rejected", "duplicate"):
            src = sub / name
            if not src.exists():
                continue
            dest = queue_dir / name
            dest.mkdir(exist_ok=True)
            for f in src.iterdir():
                target = dest / f.name
                if target.exists():
                    # Two jobs from different tiers landing on the identical
                    # filename would require the identical original stem -
                    # shouldn't happen, since run_jobs.stem already has to be
                    # unique per run for the tracker's own lookups to work -
                    # but never silently drop a real JD/PDF over it.
                    target = dest / f"{f.stem}-dup{f.suffix}"
                shutil.move(str(f), str(target))


async def run_batch(ctx, request_id: str, api_key=None) -> None:
    # api_key arrives wrapped so it never reaches arq's argument logging - see
    # app/queue.py's Secret. reveal() also accepts a plain string, for a job
    # enqueued by an older build and still queued across a deploy.
    api_key = queue_mod.reveal(api_key)
    run = runs.get_run(request_id)
    if run is None:
        return
    try:
        # Metric: how long a confirmed tailoring waited for a worker slot. With
        # verification on its own queue this should never include search checks.
        from app.intelligence import store as _fit_store
        _fit_store.event("tailor_wait", account_slug=run.get("account_slug"), trigger="tailor",
                         value=(datetime.now() - datetime.strptime(run["created_at"], "%Y-%m-%d %H:%M:%S")).total_seconds())
    except Exception:  # noqa: BLE001 - a metric never touches a run
        pass
    jobs = runs.get_jobs(request_id)
    resume_json = json.loads(run["resume_snapshot_json"])
    owner = recover_batch.batch_owner(resume_json)

    # Free, local near-duplicate check (app/jd_similarity.py) - extends the
    # vendored exact-match duplicate skip (batch_runner calling into
    # jd_index.py's whitespace/case-normalized hash) to also catch the same
    # job reposted across different job boards with different surrounding
    # boilerplate, which an exact hash treats as unrelated jobs. Runs BEFORE
    # anything is written to queue_dir, so a caught near-duplicate never
    # reaches batch_runner at all - never billed, same as an exact
    # duplicate, just caught one step earlier. Compares each job against
    # this account's own recent history plus every job already accepted
    # earlier in this same batch, in order.
    account_slug = run.get("account_slug")
    allow_duplicates = bool(run.get("allow_duplicates"))
    history = ([] if allow_duplicates
               else runs.recent_jd_texts_for_account(account_slug, request_id) if account_slug else [])
    fuzzy_duplicate_stems: dict[str, str] = {}
    accepted_jobs: list[dict] = []
    for job in jobs:
        candidates = history + [(j["stem"], j["jd"]) for j in accepted_jobs]
        match = None if allow_duplicates else jd_similarity.find_near_duplicate(job["jd"], candidates)
        if match:
            fuzzy_duplicate_stems[job["stem"]] = match
        else:
            accepted_jobs.append(job)

    session_dir = Path(run["session_dir"])
    queue_dir = session_dir / "bulk" / "queue"
    output_dir = session_dir / "bulk" / "output"
    queue_dir.mkdir(parents=True, exist_ok=True)

    # Metered so the direct calls this run makes (instant mode, the up-front fit
    # read) are in its emailed cost, not only the batches (app/run_cost.py).
    run_meter = run_cost.Meter()
    api_client = run_cost.metered(llm_service.build_client(api_key), run_meter)
    fit_row_ids: list = []
    cache, cache_split = _resolve_cache(run)
    target_pages_for_run = _resolve_pages(run, resume_json)


    def status_cb(message: str) -> None:
        record = recover_batch.batch_record(message)
        if record:
            runs.add_batch_record(request_id, record)

    # Guidance registered for this run's tailoring calls (see fit_tailor below),
    # cleared once they are done or the run fails.
    fit_guidance_keys: list[str] = []

    def _fail_run(message: str) -> None:
        fit_guidance.clear(fit_guidance_keys)
        runs.update_status(request_id, status="error", error_message=message)
        try:
            email_service.send_failure_notice(run["to_email"], owner, message)
        except Exception:
            pass

    def _timeout_message() -> str:
        # Real incident, 2026-09-08 (request _RVBFuuHwvw): arq's job_timeout
        # cancels THIS coroutine, but process_queue is running synchronously
        # in a background thread (see _process below) that Python cannot
        # forcibly interrupt - it keeps running, unaware it was cancelled,
        # and can genuinely finish (including writing real PDFs) hours later
        # with nothing left to collect the result. Before this fix that left
        # the run stuck at status='running' forever: nothing ever called
        # runs.update_status or sent an email, because the only code that
        # does either sits after the now-abandoned await. Catching the
        # cancellation here at least makes the failure immediate and honest
        # instead of a silent, permanent "running". It cannot stop the
        # orphaned thread - if it later finishes, recover_batch.py (or a
        # manual pass over this run's session_dir/bulk/output) is the way to
        # actually collect whatever it produced.
        hours = WorkerSettings.job_timeout // 3600
        return (
            f"Hit the {hours}-hour safety timeout while still tailoring. The "
            "tailoring work may still be running in the background and could "
            "finish anyway - if so, check this run's session directory "
            f"({session_dir}) for output before assuming nothing was produced."
        )

    # Job ids that batch_runner re-ran at a lower effort tier, accumulated
    # across however many process_queue calls this run makes (smart effort
    # makes two). Populated by _process, which is the only place that can read
    # them - see below.
    retried_ids: set[str] = set()

    async def _process(**kwargs):
        """batch_runner.process_queue is fully synchronous - it polls the
        Batches API in a `while True: ... time.sleep(30)` loop for the whole
        life of the run. Called directly from this async function it blocked
        the arq event loop for hours, which meant no other run could start,
        arq's own health check and Redis keepalive never ran (the connection
        was dropped by the server), and asyncio cancellation could never be
        delivered - so a graceful SIGTERM shutdown could never complete and
        `manage.sh stop` left the worker alive. Off the loop it goes.

        The truncation-retry tracking is reset and read INSIDE the worker
        thread, because legacy_patches records those ids on whichever thread
        process_queue runs on. Resetting or reading from the event loop always
        yields an empty set, which would silently make run_jobs.effort_used
        wrong for every job.
        """
        def _run():
            legacy_patches.reset_retried()
            result = batch_runner.process_queue(**kwargs)
            return result, set(legacy_patches._retried_set())

        result, retried = await asyncio.to_thread(_run)
        retried_ids.update(retried)
        return result

    # One shared fit-verdict pass when either feature that needs it is on
    # (see _fit_verdicts) - never two.
    skip_poor_fit = bool(run.get("skip_poor_fit"))
    easier_effort = panel.smart_effort_tier(run["thinking_effort"]) if run.get("smart_effort") else None
    verdicts: dict[str, str] = {}
    if skip_poor_fit or easier_effort is not None:
        # Off the event loop for the same reason _process exists: this makes
        # one sequential fast-model call per job, so on a 20-job batch it would
        # block every other concurrent run, arq's health check and its Redis
        # keepalive for the whole scoring pass.
        verdicts = await asyncio.to_thread(
            _fit_verdicts, resume_json, accepted_jobs, api_client
        )

    # Reject the jobs the fit read says are not worth a main-model call at all.
    # llm_service.match_keywords already produces this verdict on every job
    # and prompts/keyword_match_prompt.md is explicit that it is a judgement
    # about the PERSON versus the ROLE, not a restatement of the keyword score
    # ("a resume can score 90 on keywords and still be a stretch"). Until now
    # it gated nothing, so a poor-fit job cost a full tailoring call and was
    # never going to produce a screening call.
    poor_fit_stems: dict[str, str] = {}
    if skip_poor_fit:
        still_accepted = []
        for job in accepted_jobs:
            if verdicts.get(job["stem"]) == _POOR_FIT_VERDICT:
                poor_fit_stems[job["stem"]] = "poor fit"
            else:
                still_accepted.append(job)
        accepted_jobs = still_accepted

    # Shared fit intelligence (docs/fit-intelligence.md): Job Portal's canonical
    # fit for every job, a missing AI review for the eligible ones on this run's
    # own key, and per-job guidance that legacy_patches appends to each
    # tailoring call. Off the event loop (network and model calls). Best effort
    # and flag gated: with the flag off, or Job Portal unreachable, this returns
    # [] and the run is exactly what it was.
    fit_rows_token = run_cost.fit_rows.set(fit_row_ids)     # its verification cost goes in this run's email
    try:
        fit_guidance_keys += await asyncio.to_thread(
            fit_tailor.prepare_run, request_id, account_slug, resume_json, accepted_jobs, api_key,
            [j for j in jobs if j["stem"] in poor_fit_stems],
        )
    finally:
        run_cost.fit_rows.reset(fit_rows_token)

    # The fit gate (app/intelligence/gate.py). Engine v2 recorded a verdict for
    # every job just above; when it is in charge it skips only the jobs it can
    # prove are not a fit, and the vendored keyword-match floor is handed 0 so it
    # cannot reject anything on its own score. Two systems judged the same pair
    # before this and disagreed on 5 of 8 rejections in run v4du--b6cjY.
    gate_on = fit_gate.in_charge(account_slug)
    tailor_floor = run["fit_floor"]
    if gate_on:
        tailor_floor = 0
        rejected = await asyncio.to_thread(fit_gate.decide, request_id, [j["stem"] for j in accepted_jobs])
        if rejected:
            poor_fit_stems.update(rejected)
            accepted_jobs = [j for j in accepted_jobs if j["stem"] not in rejected]

    if easier_effort is None:
        # Checkbox off, or nothing left to downgrade to (already at/below
        # "medium") - byte-identical to the original single-queue behavior.
        for job in accepted_jobs:
            (queue_dir / f"{job['stem']}.txt").write_text(job["jd"])

        # batch_runner sanitizes each queue filename's stem into a
        # Batch-API-safe custom_id (spaces/special characters -> hyphens,
        # collisions suffixed - see batch_runner._custom_id's docstring), and
        # succeeded/failures/match_results below are keyed by THAT, not the
        # original stem. Snapshot the same mapping process_queue will
        # produce - calling the vendored function itself rather than
        # reimplementing its sanitization, so this can never drift out of
        # sync with it - before process_queue moves the queue files around.
        _taken: set[str] = set()
        stem_to_custom_id = {
            f.stem: batch_runner._custom_id(f.stem, _taken)
            for f in sorted(queue_dir.glob("*.txt"))
        }

        try:
            succeeded, failures, match_results = await _process(
                queue_dir=queue_dir,
                status_cb=status_cb,
                output_dir=output_dir,
                resume_json=resume_json,
                api_client=api_client,
                floor=tailor_floor,
                score_after=bool(run["rescore"]),
                effort=run["thinking_effort"],
                skip_duplicates=not run.get("allow_duplicates"),
                cache=cache,
                cache_split=cache_split,
                instant=run["processing_mode"] == "instant",
            )
        except asyncio.CancelledError:
            _fail_run(_timeout_message())
            raise
        except Exception as e:
            _fail_run(str(e))
            return
    else:
        # Smart effort: bucket every job by its own fit_verdict (see
        # _fit_verdicts), then run TWO independent process_queue()
        # calls - one per effort tier - rather than threading a per-job
        # effort into the vendored function itself (which has no seam for
        # that; its tailoring phase is inline in one function body, not
        # split into callable halves). Each call gets its own sub-queue
        # directory so duplicate detection, the fit floor, and everything
        # else about process_queue's own behavior is completely unchanged -
        # just applied twice instead of once.
        easy_dir = queue_dir / "smart_easy"
        hard_dir = queue_dir / "smart_hard"
        tiers = [(easier_effort, easy_dir), (run["thinking_effort"], hard_dir)]
        for _, sub_dir in tiers:
            sub_dir.mkdir(parents=True, exist_ok=True)
        for job in accepted_jobs:
            # Absent verdict (a scoring blip) means the harder tier, never a
            # dropped job - see _fit_verdicts.
            is_easy = verdicts.get(job["stem"]) in _SMART_EFFORT_EASY_VERDICTS
            target_dir = easy_dir if is_easy else hard_dir
            (target_dir / f"{job['stem']}.txt").write_text(job["jd"])

        stem_to_custom_id: dict[str, str] = {}
        succeeded, failures, match_results = {}, {}, {}
        tier_errors: list[str] = []
        for tier_effort, sub_dir in tiers:
            taken: set[str] = set()
            stem_to_custom_id.update({
                f.stem: batch_runner._custom_id(f.stem, taken)
                for f in sorted(sub_dir.glob("*.txt"))
            })
            try:
                tier_succeeded, tier_failures, tier_matches = await _process(
                    queue_dir=sub_dir,
                    status_cb=status_cb,
                    output_dir=output_dir,
                    resume_json=resume_json,
                    api_client=api_client,
                    floor=tailor_floor,
                    score_after=bool(run["rescore"]),
                    effort=tier_effort,
                    skip_duplicates=not run.get("allow_duplicates"),
                    cache=cache,
                    cache_split=cache_split,
                    instant=run["processing_mode"] == "instant",
                )
            except asyncio.CancelledError:
                _fail_run(_timeout_message())
                raise
            except Exception as e:
                # Never discard an already-tailored, already-billed tier's
                # real results just because the OTHER tier's call failed -
                # fold in whatever succeeded below and keep going. Only a
                # total loss (nothing from either tier) takes the same hard
                # failure path a single process_queue() call takes today.
                tier_errors.append(f"{tier_effort} effort: {e}")
                continue
            succeeded.update(tier_succeeded)
            failures.update(tier_failures)
            match_results.update(tier_matches)

        _merge_smart_queue_dirs(queue_dir, [easy_dir, hard_dir])

        if tier_errors and not succeeded and not failures:
            _fail_run("; ".join(tier_errors))
            return
        if tier_errors:
            # Partial failure - one tier came back empty-handed while the
            # other produced real results. Recorded for later debugging;
            # the run still completes and emails whatever DID succeed
            # rather than losing it, per the same reasoning as above.
            runs.update_status(request_id, error_message="; ".join(tier_errors))

    fit_guidance.clear(fit_guidance_keys)

    # Application tracker: record each job's outcome, and give succeeded PDFs
    # a clean "Company_Role.pdf" name (app/job_naming.py's free heuristic on
    # the stem) - copied alongside the original, vendor-named file rather
    # than replacing it, so nothing already on disk is touched. Runs
    # regardless of whether email delivery below succeeds, so the tracker
    # and download link work even on a mail_failed run.
    renamed_succeeded: dict[str, Path] = {}
    used_filenames: set[str] = set()
    duplicate_count = 0
    # A job that came from the Workspace already knows its employer and title;
    # only a pasted one needs the heuristic (runs.snapshot_names).
    snapshot_names = runs.snapshot_names(request_id)
    for job in jobs:
        stem = job["stem"]
        custom_id = stem_to_custom_id.get(stem, stem)
        company, role = snapshot_names.get(stem) or job_naming.parse_company_role(stem)
        if stem in poor_fit_stems:
            # 'skipped', NOT 'failed'. This job was never queued and never
            # billed - the same situation as a duplicate, which this codebase
            # deliberately tags 'duplicate' rather than 'failed' so an
            # intentional cost saving does not read as something breaking.
            # Calling it a failure would also drag down the Resume success
            # rate KPI (jobs_succeeded / (jobs_succeeded + jobs_failed)),
            # penalising the user for switching the checkbox on.
            runs.update_job_outcome(
                request_id, stem, "skipped", company, role,
                failure_reason=("Skipped before tailoring: the pre-tailoring fit read judged this "
                                "a poor fit for the role, and 'Skip poor-fit jobs' was on. "
                                "No tailoring call was made, so this cost nothing."),
            )
            # These jobs have no match_results entry (never queued), so the
            # verdict that caused the skip would otherwise be missing from the
            # Fit column of the very rows it explains.
            try:
                runs.record_job_scores(
                    request_id, stem,
                    {"before": {"fit_verdict": verdicts.get(stem, _POOR_FIT_VERDICT)},
                     "after": {}, "needs_review": False, "warnings": []},
                    None,
                )
            except Exception:  # noqa: BLE001 - bookkeeping must never lose a run
                pass
        elif stem in fuzzy_duplicate_stems:
            # Caught by jd_similarity before ever reaching batch_runner - no
            # custom_id, no succeeded/failures entry, since it was never
            # queued. Same tracker treatment as an exact duplicate below.
            runs.update_job_outcome(request_id, stem, "duplicate", company, role)
            duplicate_count += 1
        elif custom_id in succeeded:
            pdf_path = succeeded[custom_id]
            base = job_naming.nice_pdf_filename(owner, company, role)[:-4]
            candidate, n = f"{base}.pdf", 2
            while candidate in used_filenames:
                candidate = f"{base}-{n}.pdf"
                n += 1
            used_filenames.add(candidate)
            try:
                new_path = output_dir / candidate
                shutil.copy2(pdf_path, new_path)
                renamed_succeeded[custom_id] = new_path
            except OSError:
                renamed_succeeded[custom_id] = pdf_path
                candidate = pdf_path.name
            runs.update_job_outcome(request_id, stem, "succeeded", company, role, resume_pdf_filename=candidate)
        elif custom_id in failures:
            reason = failures[custom_id]
            # batch_runner reports a duplicate (byte-identical to another job
            # in this same batch, or to one already tailored for this resume
            # owner - see jd_index.py) as a "failure" whose message names
            # exactly where it was moved (queue/duplicate/), never billed -
            # matching on that marker rather than treating it as a real
            # tailoring failure, so the tracker doesn't show a scary "Failed"
            # for something that cost nothing and was skipped on purpose.
            if "moved to queue/duplicate/" in reason:
                runs.update_job_outcome(request_id, stem, "duplicate", company, role)
                duplicate_count += 1
            else:
                runs.update_job_outcome(request_id, stem, "failed", company, role, failure_reason=reason)
    for custom_id, pdf_path in succeeded.items():
        renamed_succeeded.setdefault(custom_id, pdf_path)

    # Persist what the pipeline judged about each job (added 2026-09-02).
    # process_queue returns all of this and it used to go into the results
    # email and nowhere else, so it could never be compared against the real
    # application outcome recorded on the very same row. Also folds in two
    # checks the vendored pipeline cannot do for itself, both free and local:
    # the coverage report re-checked against the resume that was actually
    # RENDERED rather than the pre-trim draft, and a warning when a two-page
    # target came out mostly empty on its last page.
    retried = retried_ids
    retry_tier = batch_runner._retry_effort(run["thinking_effort"]) or run["thinking_effort"]
    for job in jobs:
        stem = job["stem"]
        custom_id = stem_to_custom_id.get(stem, stem)
        scores = match_results.get(custom_id)
        if scores is None:
            continue
        if custom_id in succeeded:
            pdf_path = renamed_succeeded.get(custom_id, succeeded[custom_id])
            fitted_json = succeeded[custom_id].with_suffix(".json")
            if fitted_json.exists():
                try:
                    fitted = json.loads(fitted_json.read_text())
                except (OSError, json.JSONDecodeError):
                    fitted = None
                if fitted is not None:
                    stale = set(_coverage_recheck(fitted, scores.get("before"))) - set(scores.get("warnings") or [])
                    if stale:
                        scores.setdefault("warnings", []).extend(sorted(stale))
            fill = _page_fill_warning(pdf_path, target_pages_for_run)
            if fill:
                scores.setdefault("warnings", []).append(fill)
        # A job whose tailoring truncated was silently re-run one effort tier
        # DOWN (batch_runner's truncation retry), so the delivered resume is
        # not the effort that was asked for. Nothing surfaced that before.
        effort_used = retry_tier if custom_id in retried else run["thinking_effort"]
        if custom_id in retried:
            scores.setdefault("warnings", []).append(
                f"This resume hit the thinking budget at '{run['thinking_effort']}' effort and was "
                f"re-run at '{retry_tier}', so it was produced at the lower tier."
            )
        try:
            runs.record_job_scores(request_id, stem, scores, effort_used)
        except Exception:  # noqa: BLE001 - bookkeeping must never lose a paid run
            pass

    # Merge the fuzzy duplicates into the emailed report's "Not tailored"
    # section too - they were never queued at all, so they're not in
    # batch_runner's own failures dict, and would otherwise be invisible in
    # the email even though the Applications tracker already shows them
    # correctly as Duplicate.
    failures_for_email = dict(failures)
    for stem, why in poor_fit_stems.items():
        failures_for_email[stem] = why if why != "poor fit" else (
            "poor fit for this role per the pre-tailoring fit read - not tailored, never billed "
            "(turn off 'Skip poor-fit jobs' in Run Settings to tailor these anyway)"
        )
    for stem, matched_label in fuzzy_duplicate_stems.items():
        failures_for_email[stem] = (
            f"near-duplicate of {matched_label} (same job, different wording/formatting) "
            "- skipped before tailoring, never billed"
        )

    if duplicate_count and run.get("account_slug"):
        # jobs=duplicate_count, not jobs=1 multiplied by duplicate_count - the
        # prefix cache-write premium (2.0x) is a one-time cost, amortized by
        # cost_model.estimate's own formula across every job after the first
        # (0.1x reads). Multiplying a single job's total by N instead charges
        # that write premium N times, overstating "saved by skipping
        # duplicates" by ~20-25% at a real 10-duplicate batch - real bug,
        # verified: cost_model.estimate('high', jobs=1, ...)['total'] * 10
        # came to $1.50 against the correctly-amortized
        # cost_model.estimate('high', jobs=10, ...)['total'] of $1.20 for the
        # same batch. This is what the counterfactual "had they actually been
        # tailored" batch would really have cost, matching
        # record_duplicate_saved's own docstring.
        saved_cost = cost_model.estimate(
            run["thinking_effort"], jobs=duplicate_count, batched=(run["processing_mode"] != "instant"),
            rescore=bool(run["rescore"]), pages=_resolve_pages(run, resume_json),
        )["total"]
        usage.record_duplicate_saved(
            run["account_slug"], duplicate_count, saved_cost,
            detail=f"{duplicate_count} duplicate job(s) skipped",
            request_id=request_id,
        )

    try:
        usage_stats = usage_report.fetch_actual_usage(runs.get_batches(request_id), api_client, len(succeeded))
    except Exception:
        usage_stats = None
    # The whole run: batches, direct calls, fit verification (app/run_cost.py).
    try:
        usage_stats = run_cost.combine(usage_stats, run_meter, run_cost.collect_fit_rows(fit_row_ids),
                                       len(succeeded), instant=run["processing_mode"] == "instant",
                                       had_batches=bool(runs.get_batches(request_id)))
    except Exception:  # noqa: BLE001 - the email still goes, with the batch-only figure
        pass

    if usage_stats:
        # Whether the cache_split warm-up actually bought anything is decided
        # by the LLM provider's queue latency, not by the setting - a prefix write is
        # only cheap if later requests READ it back, and the 1h TTL (the
        # maximum available) can expire while a batch sits queued. These two
        # numbers are already collected by fetch_actual_usage and were being
        # thrown away; logging them turns "always vs fast" into a measurable
        # choice instead of a guess.
        for model in ("main", "fast"):
            totals = usage_stats.get(model) or {}
            written, read = totals.get("cache_write", 0), totals.get("cache_read", 0)
            if written or read:
                print(f"[cache] {model}: {written} tokens written, {read} read "
                      f"(cache_choice={run['cache_choice']}, split={bool(run['cache_split'])})",
                      flush=True)

    # Record the tailoring cost now that the run has finished, and only if it
    # actually produced resumes - a run where every job fell below the fit
    # floor cost only the cheap fast-model scoring calls and leaves no tailor_run
    # line (Option B, 2026-08-31; there is no longer a submit-time estimate).
    if run.get("account_slug") and succeeded:
        if usage_stats:
            # tailoring_cost, not total_cost: fit verification is already in
            # the ledger as its own fit_review rows.
            usage.record_tailor_run(run["account_slug"], request_id, len(succeeded),
                                    usage_stats.get("tailoring_cost", usage_stats["total_cost"]), actual=True)
        else:
            est = cost_model.estimate(
                run["thinking_effort"], jobs=len(succeeded),
                batched=(run["processing_mode"] != "instant"),
                rescore=bool(run["rescore"]), pages=_resolve_pages(run, resume_json),
            )["total"]
            usage.record_tailor_run(run["account_slug"], request_id, len(succeeded),
                                    est, actual=False)

    try:
        email_service.send_bulk_results(
            run["to_email"], owner, renamed_succeeded, failures_for_email, match_results,
            queue_dir, output_dir, request_id, run["created_at"],
            runs.get_batches(request_id), usage_stats,
        )
        mail_error = None
    except Exception as e:
        mail_error = str(e)

    runs.update_status(
        request_id,
        status="mail_failed" if mail_error else "done",
        jobs_succeeded=len(succeeded),
        # A fuzzy duplicate never reached batch_runner, so it's in neither
        # succeeded nor failures - added here so it still counts toward this
        # run's own totals instead of vanishing, same convention as an exact
        # duplicate (already inside failures, see the classification loop
        # above and docs/DEVELOPMENT.md's note on this wrinkle).
        # Genuine failures only. batch_runner reports a skipped duplicate
        # inside `failures` (that is how it signals "moved to
        # queue/duplicate/"), and duplicate_count counts both those and the
        # fuzzy ones caught before queueing - so subtracting it leaves exactly
        # the jobs that really tried to tailor and could not. poor_fit_stems
        # are excluded for the same reason: a deliberate, free, unbilled skip
        # is not a failure, and counting one made the Tailoring success rate
        # on the dashboard read far worse than the truth.
        jobs_failed=max(0, len(failures) + len(fuzzy_duplicate_stems) - duplicate_count),
        output_dir=str(output_dir),
        mail_error=mail_error,
    )
    try:
        sync_jd_index_to_db()
    except Exception:  # noqa: BLE001
        # This is the LAST statement of the run, after the resumes are
        # delivered, the email is sent and the cost is recorded. It only
        # mirrors jd_index.json into a browsable SQL table. Letting it raise
        # made arq treat an already-finished, already-billed run as failed and
        # retry the whole thing - re-scoring and re-tailoring every job. Same
        # defensive shape as app/audit.py's record().
        pass


# --- orphaned-run recovery sweep ----------------------------------------
#
# arq's job_timeout (WorkerSettings.job_timeout) cancels run_batch's
# coroutine, but batch_runner.process_queue keeps polling on a background
# thread Python cannot interrupt (see _timeout_message). During an LLM provider
# Batch API backlog that thread can genuinely finish - writing every
# tailored PDF into the session dir - well after the run was already marked
# 'error' and with nothing left to send the results email or record the
# cost (request zlmevahFd4Q, 2026-09-09: 8 PDFs rendered, billed, never
# delivered). recover_batch.py collects such output but knows nothing about
# run_jobs / usage_events / the results email.
#
# This sweep runs on a cron (see WorkerSettings.cron_jobs). It finds a batch
# run stuck at 'error' or a long-quiet 'running', whose tailored PDFs are
# sitting undelivered in the session dir, confirms every LLM batch has
# actually ended (whenever the server key can see them), then runs the same
# tracker + billing + email reconciliation the normal finish tail does. It
# only ever advances a run from error/running to done/mail_failed, so a run
# it has already handled is skipped next tick, and it never touches a run
# that is still legitimately in progress.

_RECOVERY_LOOKBACK_DAYS = 4
_RECOVERY_RUNNING_MIN_AGE_H = 27   # past the 26h job_timeout: no live task can still own it
_RECOVERY_OWNKEY_MIN_AGE_H = 27    # own-key batches are invisible to the server key; require age instead
_RECOVERY_OUTPUT_QUIET_MIN = 20    # the orphaned thread must have stopped writing PDFs
_RECOVERY_MAX_PER_TICK = 5


def _parse_ts(value: str) -> datetime:
    return datetime.strptime(value, "%Y-%m-%d %H:%M:%S")


def _recovery_candidates() -> list[dict]:
    now = datetime.now()
    lookback = (now - timedelta(days=_RECOVERY_LOOKBACK_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
    running_cut = (now - timedelta(hours=_RECOVERY_RUNNING_MIN_AGE_H)).strftime("%Y-%m-%d %H:%M:%S")
    conn = get_connection()
    try:
        rows = conn.execute(
            "SELECT * FROM runs "
            "WHERE processing_mode = 'batch' AND created_at >= ? "
            "  AND (status = 'error' "
            "       OR (status = 'running' AND COALESCE(updated_at, created_at) <= ?)) "
            "ORDER BY created_at ASC",
            (lookback, running_cut),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def _batches_all_ended(api_client, batches: list[dict]) -> tuple[bool, bool]:
    """(all_ended, could_check). could_check is False when the batches are
    not visible to the server key (an own-key run) or the LLM provider could not be
    reached at all - the caller then falls back to an age heuristic instead
    of a status check."""
    if not batches:
        return (False, False)
    for b in batches:
        try:
            meta = api_client.messages.batches.retrieve(b["id"])
        except (anthropic.NotFoundError, anthropic.PermissionDeniedError,
                anthropic.AuthenticationError):
            return (False, False)
        except Exception:  # noqa: BLE001 - network blip, rate limit: retry next tick
            return (False, False)
        if getattr(meta, "processing_status", None) != "ended":
            return (False, True)
    return (True, True)


def _reconcile_orphaned_run(run: dict, session_dir: Path, vendor_pdfs: list[Path],
                            api_client, *, can_fetch_usage: bool, dry_run: bool) -> dict:
    """The same reconciliation the normal finish tail does, applied after the
    fact: rename each tailored PDF to its Company_Role name and mark the
    tracker row succeeded, mark the rest failed (fit-floor skip or no output),
    record the cost, and send the results email with a Drive link + report.
    Per-job fit scores are not recoverable post hoc (they lived only in the
    keyword-phase batch results, which expire), so match_results is empty and
    the report shows '?' for those - everything else is real."""
    rid = run["request_id"]
    out_dir = session_dir / "bulk" / "output"
    queue_dir = session_dir / "bulk" / "queue"
    resume_json = json.loads((session_dir / "resume.json").read_text())
    owner = recover_batch.batch_owner(resume_json)
    rejected = {p.stem for p in (queue_dir / "rejected").glob("*.txt")}

    def squash(s: str) -> str:
        return "".join(c for c in s.lower() if c.isalnum())

    succeeded: dict[str, Path] = {}
    failures: dict[str, str] = {}
    used_names: set[str] = set()
    actions: list[str] = []
    snapshot_names = runs.snapshot_names(rid)
    for job in runs.get_jobs(rid):
        stem = job["stem"]
        company, role = snapshot_names.get(stem) or job_naming.parse_company_role(stem)
        label = f"{company} / {role}"
        match = next((p for p in vendor_pdfs if squash(stem) in squash(p.name)), None)
        if match is not None:
            base = job_naming.nice_pdf_filename(owner, company, role)[:-4]
            nice, n = f"{base}.pdf", 2
            while nice in used_names:
                nice, n = f"{base}-{n}.pdf", n + 1
            used_names.add(nice)
            dest = out_dir / nice
            if not dry_run and not dest.exists():
                try:
                    shutil.copy2(match, dest)
                except OSError:
                    dest, nice = match, match.name
            succeeded[label] = dest
            if not dry_run:
                runs.update_job_outcome(rid, stem, "succeeded", company, role,
                                        resume_pdf_filename=nice)
            actions.append(f"deliver {stem} -> {nice}")
        elif stem in rejected:
            reason = ("Scored below the run's fit floor in the pre-tailoring read, so no "
                      "tailoring call was made (this job cost nothing).")
            failures[label] = reason
            if not dry_run:
                runs.update_job_outcome(rid, stem, "failed", company, role, failure_reason=reason)
            actions.append(f"floor-skip {stem}")
        else:
            reason = "No tailored resume was produced for this job before the run was interrupted."
            failures[label] = reason
            if not dry_run:
                runs.update_job_outcome(rid, stem, "failed", company, role, failure_reason=reason)
            actions.append(f"no-output {stem}")

    usage_stats = None
    if can_fetch_usage:
        try:
            usage_stats = usage_report.fetch_actual_usage(
                runs.get_batches(rid), api_client, len(succeeded)
            )
        except Exception:  # noqa: BLE001 - fall back to an estimate below
            usage_stats = None
    if usage_stats and usage_stats.get("total_cost"):
        cost, actual = usage_stats["total_cost"], True
    else:
        cost = cost_model.estimate("high", jobs=max(1, len(succeeded)), batched=True,
                                   rescore=bool(run.get("rescore")), pages=2)["total"]
        actual = False
    if not dry_run and succeeded:
        usage.record_tailor_run(run["account_slug"], rid, len(succeeded), cost, actual=actual)

    note = ("Recovered by the orphaned-run sweep: the run hit the safety timeout while a "
            "batch was still queued at the LLM provider; the batch finished afterward and the "
            "resumes rendered, but nothing was left to deliver them.")
    mail_error = None
    if not dry_run:
        try:
            email_service.send_bulk_results(
                to_email=run["to_email"], owner_label=owner, succeeded=succeeded,
                failures=failures, match_results={}, queue_dir=queue_dir, output_dir=out_dir,
                request_id=rid, started=run["created_at"], batches=runs.get_batches(rid),
                usage=usage_stats,
            )
        except Exception as e:  # noqa: BLE001 - record it, don't loop resending every tick
            mail_error = str(e)
        runs.update_status(
            rid,
            status="mail_failed" if mail_error else "done",
            jobs_succeeded=len(succeeded),
            jobs_failed=len(failures),
            output_dir=str(out_dir.resolve()),
            mail_error=mail_error,
            error_message=note + (f" Results email failed: {mail_error}" if mail_error else ""),
        )

    return {"succeeded": len(succeeded), "failed": len(failures),
            "cost": f"${cost:.4f} ({'actual' if actual else 'estimated'})",
            "mail_error": mail_error, "dry_run": dry_run, "actions": actions}


async def recover_orphaned_runs(ctx, *, dry_run: bool = False) -> dict:
    result: dict = {"checked": 0, "recovered": [], "skipped": {}}
    api_client = llm_service.client
    for run in _recovery_candidates():
        if len(result["recovered"]) >= _RECOVERY_MAX_PER_TICK:
            break
        rid = run["request_id"]
        result["checked"] += 1
        session_dir = Path(run["session_dir"] or "")
        out_dir = session_dir / "bulk" / "output"
        vendor_pdfs = sorted(out_dir.glob("*_Resume.pdf")) if out_dir.is_dir() else []
        if not vendor_pdfs:
            result["skipped"][rid] = "no tailored PDFs on disk"
            continue
        newest = max((p.stat().st_mtime for p in out_dir.iterdir() if p.is_file()), default=0.0)
        if time.time() - newest < _RECOVERY_OUTPUT_QUIET_MIN * 60:
            result["skipped"][rid] = "output dir still being written"
            continue

        all_ended, could_check = _batches_all_ended(api_client, runs.get_batches(rid))
        if could_check and not all_ended:
            result["skipped"][rid] = "a batch has not ended at the LLM provider yet"
            continue
        if not could_check:
            ref = run.get("updated_at") or run["created_at"]
            try:
                age_h = (datetime.now() - _parse_ts(ref)).total_seconds() / 3600
            except (TypeError, ValueError):
                age_h = 0.0
            if age_h < _RECOVERY_OWNKEY_MIN_AGE_H:
                result["skipped"][rid] = "batches not visible (own key) and run not old enough"
                continue

        try:
            plan = _reconcile_orphaned_run(run, session_dir, vendor_pdfs, api_client,
                                           can_fetch_usage=could_check, dry_run=dry_run)
            result["recovered"].append({rid: plan})
        except Exception as e:  # noqa: BLE001 - one bad run must not stall the sweep
            result["skipped"][rid] = f"recovery raised: {e!r}"

    if result["checked"]:
        logger.info("orphaned-run sweep: %s", result)
    return result


async def purge_deleted_jobs(ctx) -> dict:
    """Hard-delete tracker rows that have sat in the "Recently deleted" window
    (runs.DELETED_RETENTION_DAYS, 7) past their grace period, and unlink each
    one's tailored PDF. Billing rows in usage_events are untouched. Cheap read
    + a handful of deletes; safe to run often."""
    result = runs.purge_expired_deleted()
    if result["rows"]:
        logger.info("purge_deleted_jobs: %s", result)
    return result


async def retry_failed_notifications(ctx) -> dict:
    """Retry any account-lifecycle email still sitting in the durable outbox
    (app/outbox.py) - a signup receipt, an admin new-request alert, an
    approve/reject notice, or a password reset that didn't go out on its
    first, immediate attempt (a transient SMTP failure, or the process
    restarting before that attempt finished)."""
    result = outbox.sweep_pending()
    if result["checked"] or result["reclaimed"]:
        logger.info("retry_failed_notifications: %s", result)
    return result


async def retry_identity_cleanup(ctx) -> dict:
    """Retry signed notices to Job Portal (drop a person's Flockara sessions,
    delete an account Flockara created) that could not be delivered at the time.
    See app/identity/backchannel.py."""
    import asyncio
    from app.identity import backchannel
    done = await asyncio.to_thread(backchannel.sweep_cleanup)
    if done:
        logger.info("retry_identity_cleanup: %s completed", done)
    return {"completed": done}


async def reconcile_workspace(ctx) -> dict:
    """Move Workspace applications forward when their Tailorbird run finishes
    (app/workspace/tailoring.py). Also done on every page view; this covers the
    person who never comes back to the page."""
    import asyncio
    from app.workspace import tailoring
    moved = await asyncio.to_thread(tailoring.reconcile_all)
    if moved:
        logger.info("reconcile_workspace: %s application(s) advanced", moved)
    return {"moved": moved}


async def reconcile_submissions(ctx) -> dict:
    """An application sent to an employer whose result was never recorded (the process
    died mid request) becomes 'submission uncertain', never a silent retry."""
    import asyncio
    from app.ats import submission
    n = await asyncio.to_thread(submission.reconcile_stale_attempts)
    if n:
        logger.warning("reconcile_submissions: %s attempt(s) left uncertain", n)
    return {"uncertain": n}


async def log_workspace_alerts(ctx) -> dict:
    """Write the Workspace alert conditions (app/metrics.py) to the worker log so a
    log watcher can see them. The admin metrics page shows the same list."""
    import asyncio
    from app import metrics
    found = await asyncio.to_thread(metrics.alerts)
    for a in found:
        logger.warning("workspace alert %s (%s): %s", a["code"], a["severity"], a["message"])
    return {"alerts": len(found)}


async def purge_submission_tokens(ctx) -> dict:
    """Bound app/idempotency.py's submission_tokens table - a token is only
    ever needed for the few seconds between one page's submit attempts, so
    anything older than a week is dead weight."""
    deleted = idempotency.purge_old()
    if deleted:
        logger.info("purge_submission_tokens: deleted %s", deleted)
    return {"deleted": deleted}


async def verify_fits(ctx, keys: list[str], api_key=None) -> dict:
    """Fit verification (engine v2), on the FIT queue only (FitWorkerSettings), so
    it can never occupy a tailoring slot. Claims each key atomically (a duplicate
    task does nothing), groups by candidate, and verifies in batches (verify.py).
    The key is the account's own: a live session key if one travelled with the
    task, else the consented background key, never the server's."""
    from app.intelligence import access, store as fit_store, verify
    session_key = queue_mod.reveal(api_key) if api_key else None
    rows = [r for r in (fit_store.claim(k) for k in keys) if r]
    groups: dict[tuple, list] = {}
    for r in rows:
        waited = (datetime.utcnow() - datetime.strptime(r["created_at"], "%Y-%m-%dT%H:%M:%SZ")).total_seconds()
        fit_store.event("wait", account_slug=r["account_slug"], trigger=r["trigger"], value=waited)
        groups.setdefault((r["account_slug"], r["resume_version"]), []).append(r)
    outcomes: dict[str, str] = {}
    for (account, _rv), group in groups.items():
        key = session_key or access.own_key(account)
        if not key:
            for r in group:
                verify._fail(r, "key_locked", attempt_used=False)
                fit_store.event("skipped_key", account_slug=account, trigger=r["trigger"])
                outcomes[r["cache_key"]] = "deferred"
            continue
        outcomes.update(await asyncio.to_thread(verify.run_batch, group, key))
    return {s: list(outcomes.values()).count(s) for s in set(outcomes.values())}


async def fit_review_upkeep(ctx) -> dict:
    """Fail reviews a dead worker left running (never re-run: they may be billed;
    the next request for the same inputs re-arms them) and prune old cached ones."""
    from app.intelligence import config as fit_config, store as fit_store
    stuck = fit_store.fail_stuck(fit_config.job_timeout_seconds() + 300)
    pruned = fit_store.prune(fit_config.keep_days())
    return {"stuck": stuck, "pruned": pruned}


async def _record_worker(ctx) -> None:
    from app import versions
    versions.record("worker")


async def _record_fitworker(ctx) -> None:
    from app import versions
    versions.record("fitworker")


class WorkerSettings:
    """arq worker configuration.

    Every value below is load-bearing; the defaults are actively dangerous for
    this workload:

      job_timeout - arq's default is 300s and it also sets the TTL on the
        Redis "this job is running" key (in_progress_timeout_s = job_timeout +
        10). A tailoring run takes hours, so after five minutes the guard
        expired and ANY worker could re-claim and re-execute the same run,
        re-submitting every fast-model and main-model request. That really happened:
        one run was billed twice on 2026-09-02, visible as two full sets of
        phase batches under one request_id in run_batches.

      max_tries - arq's default is 5, so a paid batch could run up to five
        times. A tailoring run must never be retried automatically: it is not
        idempotent and every attempt spends real money. A run that fails is
        surfaced to the user instead (see _fail_run).

      max_jobs - how many runs execute at once, from
        settings.MAX_CONCURRENT_RUNS (default 5, TAILORBIRD_MAX_CONCURRENT_RUNS
        in .env). This is a single semaphore over the whole worker, NOT a
        per-account or per-API-key limit: every run in the app shares it.
        process_queue runs off the event loop (see _process), and the shared
        state that made concurrency unsafe is locked or thread-local now - see
        settings.MAX_CONCURRENT_RUNS for the full list.

      job_timeout was 12h until 2026-09-10. The LLM provider's Batch API SLA is
        "within 24h" PER batch, and a cache-split run fires up to four
        sequential batches, so during a queue backlog a run that is still
        making real progress can easily pass 12h: request zlmevahFd4Q was
        killed at 12h while its third batch was still queued, then finished
        cleanly at ~13.5h with 8 rendered PDFs nobody collected. 26h clears a
        single batch sitting at its full 24h SLA while the other three run
        normally, without pinning a worker slot for the 4 days a literal
        4x24h ceiling would allow. A run that is genuinely wedged (not just
        slow) is still caught early by runs.stuck_runs() and the admin
        recovery page; this only moves the point at which a SLOW run is
        declared dead. The polling loop that waits out those hours is a plain
        await-sleep, so a longer ceiling costs nothing while it holds.
    """

    functions = [run_batch]
    on_startup = _record_worker        # app/versions.py: what this worker runs
    redis_settings = RedisSettings.from_dsn(settings.REDIS_URL)
    job_timeout = 60 * 60 * 26
    max_tries = 1
    max_jobs = settings.MAX_CONCURRENT_RUNS
    keep_result = 60

    # Every 20 minutes, deliver any run whose tailored PDFs finished after
    # the safety timeout already gave up on it (see recover_orphaned_runs).
    # unique=True so a slow tick never overlaps the next; max_tries=1 because
    # the sweep is the retry - a run it could not finish is simply picked up
    # again next tick.
    cron_jobs = [
        cron(recover_orphaned_runs, minute={7, 27, 47}, run_at_startup=False,
             unique=True, max_tries=1, timeout=60 * 15),
        # Sweep the 7-day "Recently deleted" tracker window once an hour, on a
        # minute the recovery sweep never uses.
        cron(purge_deleted_jobs, minute=37, run_at_startup=False,
             unique=True, max_tries=1, timeout=60 * 5),
        # Same idea, a different minute, for the idempotency-token table.
        cron(purge_submission_tokens, minute=17, run_at_startup=False,
             unique=True, max_tries=1, timeout=60 * 5),
        # Every 10 minutes: retry any account-lifecycle email still sitting
        # in the durable outbox. Frequent because the backoff delays
        # themselves (app/outbox.py) are what actually paces retries - this
        # just needs to check often enough that a delay of a couple of
        # minutes doesn't turn into an hour of extra wait.
        cron(retry_failed_notifications, minute={3, 13, 23, 33, 43, 53}, run_at_startup=False,
             unique=True, max_tries=1, timeout=60 * 5),
        cron(reconcile_workspace, minute=set(range(1, 60, 3)), run_at_startup=False,
             unique=True, max_tries=1, timeout=60 * 2),
        cron(log_workspace_alerts, minute={4, 34}, run_at_startup=False,
             unique=True, max_tries=1, timeout=60 * 2),
        cron(reconcile_submissions, minute={2, 12, 22, 32, 42, 52}, run_at_startup=False,
             unique=True, max_tries=1, timeout=60 * 2),
        cron(retry_identity_cleanup, minute={8, 28, 48}, run_at_startup=False,
             unique=True, max_tries=1, timeout=60 * 2),
    ]


class FitWorkerSettings:
    """The fit verification worker: its own arq queue (config.fit_queue_name())
    and its own process, so search and selected job verification can never take a
    tailoring run's slot. Run it as a second worker:

        ./venv/bin/arq app.worker.FitWorkerSettings

    (manage.sh's `fitworker` target). Priority within this queue: a job the
    person opened is scored an hour earlier than a search check (see
    intelligence/routes.enqueue_reviews), so it is taken first. max_tries=1: a
    verification may already be billed; verify.py does its own bounded retry.
    """

    functions = [func(verify_fits, timeout=_fit_config.job_timeout_seconds(), max_tries=1)]
    on_startup = _record_fitworker     # app/versions.py: commit, prompt version, model
    queue_name = _fit_config.fit_queue_name()
    redis_settings = RedisSettings.from_dsn(settings.REDIS_URL)
    max_jobs = _fit_config.fit_worker_concurrency()
    job_timeout = _fit_config.job_timeout_seconds()
    max_tries = 1
    keep_result = 60
    cron_jobs = [
        cron(fit_review_upkeep, minute=41, run_at_startup=False, unique=True, max_tries=1, timeout=60 * 5),
    ]
