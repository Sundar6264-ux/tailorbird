"""Rescue a batch whose run died before it could collect its own results.

The Batch API runs on Anthropic's servers; the code that COLLECTS the results
runs in whatever process submitted them. Those two facts come apart whenever the
process dies mid-run — a closed browser tab, a dropped websocket, a laptop that
slept, an ssh session that timed out. The batch finishes anyway and bills in
full, and nobody ever calls .results() on it.

Nothing is lost at that point, only orphaned. Results stay retrievable for 29
days, and batch_runner prints every batch id as it submits it, so the ids
survive in output/streamlit.log. This script takes it from there: fetch the
results, then run the same validate -> fit -> render pipeline process_queue
would have run, and write the PDFs.

  # which sessions have recoverable batches?
  venv/bin/python recover_batch.py --list

  # recover a whole run by its session name — the normal way
  venv/bin/python recover_batch.py --session sessions/a10-b_20260813-014143

  # recover one specific batch, when you know which one you want
  venv/bin/python recover_batch.py --batch msgbatch_XXXX --session sessions/a10-b_20260813-014143

  # last resort: everything the log knows about, from any session
  venv/bin/python recover_batch.py --from-log --session sessions/a10-b_20260813-014143

Prefer --session. The app records each batch id under the session that
submitted it, so the session name — which you chose and can recognise — is a
complete handle on the run. Batch ids remain available for runs recorded before
that, and for anything you dig out of a log.

Read-only with respect to anything still running: it never cancels, never
resubmits, and never touches queue/. Recovering a batch that is still in
progress just reports that and exits, so it is safe to point at a live run.

What it does NOT do: re-score (phase 3). A recovered PDF has its job-fit score
from phase 1 but no after-score — that costs another API call and the PDF is
already correct without it.
"""

import argparse
import json
import re
import sys
from pathlib import Path
from typing import NamedTuple

import anthropic

import batch_runner
import claude_service
import jd_index
import pdf_renderer
from config import (
    ANTHROPIC_API_KEY,
    BASE_DIR,
    OUTPUT_DIR,
    RESUME_JSON_PATH,
    SESSIONS_DIR,
)

# batch_runner.emit prints "[label] started HH:MM:SS - submitted batch <id> with N requests".
# Parsing the log is what makes recovery possible at all: batch.id lives in a
# local variable inside _run_batch and is never written anywhere else.
_SUBMIT_LINE = re.compile(
    r"\[(?P<label>[^\]]+)\] started (?P<time>[\d:]+) - submitted batch (?P<id>msgbatch_\w+) "
    r"with (?P<n>\d+) requests"
)

LOG_PATH = BASE_DIR / "output" / "streamlit.log"


def _log_files(log_path: Path) -> list[Path]:
    """The named log plus any .bak siblings, oldest first.

    start_app.sh truncates output/streamlit.log on every start, so the ids from
    the run you actually want are frequently in a backup rather than the live
    file. Globbing the backups in is the difference between a recoverable run
    and a lost one.
    """
    return sorted(log_path.parent.glob(f"{log_path.name}*"))


def find_batches(log_path: Path = LOG_PATH) -> list[dict]:
    """Every batch submission the logs remember, oldest first, deduped by id."""
    found: dict[str, dict] = {}
    for path in _log_files(log_path):
        for line in path.read_text(errors="replace").splitlines():
            m = _SUBMIT_LINE.search(line)
            if m:
                found[m["id"]] = {
                    "id": m["id"],
                    "label": m["label"],
                    "time": m["time"],
                    "requests": int(m["n"]),
                    "log": path.name,
                }
    return list(found.values())


BATCH_IDS_FILE = "batches.json"  # written into <session>/batch/ by every runner

_SUBMITTED_BATCH = re.compile(
    r"\[(?P<label>[^\]]+)\] started [\d:]+ - submitted batch (?P<id>msgbatch_\w+) "
    r"with (?P<n>\d+) requests"
)


def batch_record(message: str) -> dict | None:
    """Turn a batch_runner submission line into a recordable entry, or None.

    Captures the phase label and request count alongside the id, because an id
    alone is unreadable: "msgbatch_01M8o1..." tells you nothing, while "tailor
    cache warm-up - 1 request" tells you whether recovering it will produce a
    resume. Recovery is chosen by humans under stress, so the record has to say
    what the thing IS.

    Lives here rather than in app.py because both front ends (Streamlit and
    interactive_batch) record the same lines from the same emitter. Two copies
    of this regex would drift the moment batch_runner's wording changed, and the
    symptom would be silent: runs that look recorded but resolve to nothing.
    """
    found = _SUBMITTED_BATCH.search(message)
    if not found:
        return None
    return {
        "id": found["id"],
        "label": found["label"],
        "requests": int(found["n"]),
    }


def batch_owner(resume_json: dict) -> str:
    """Who a run's batches belong to: the name on the resume being tailored.

    NOT the session label. Session folders are named from whatever you typed in
    the name box, and people label them by date ("aug11", "aug12") as readily as
    by name — so a slug match finds nothing across runs. The resume's own name is
    stable across every session that tailors it, and still separates people on a
    shared instance.

    Delegates to jd_index.owner_of so the batch record and the duplicate index
    can never disagree about who a run belongs to.
    """
    return jd_index.owner_of(resume_json)


def record_batch_ids(session_dir: Path, info: dict) -> None:
    """Append this run's batch ids to <session>/batch/batches.json.

    Written on every submission rather than at the end, because the whole point
    is to survive a run that never reaches its end. In-memory state covers a
    stopped run; only a file covers a closed tab or a killed ssh session, and
    those are the cases where the ids are hardest to get back.

    Runs are keyed by their "started" clock time so repeated calls during one
    run rewrite that run's entry instead of appending a new one per batch.

    info may carry "queue_dir": where this run's job files actually live. The
    Streamlit tab always queues inside the session, but a terminal run points at
    any directory the user names, and completion is judged by whether that queue
    has drained. Recording it is what lets a terminal run ever read as finished;
    omit it and readers fall back to the in-session default.
    """
    path = session_dir / "batch" / BATCH_IDS_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        runs = json.loads(path.read_text()) if path.exists() else []
    except (json.JSONDecodeError, OSError):
        runs = []
    runs = [r for r in runs if r.get("started") != info["started"]]
    record = {
        "started": info["started"],
        "owner": info["owner"],
        "batches": info["batches"],
    }
    if info.get("queue_dir"):
        record["queue_dir"] = str(info["queue_dir"])
    runs.append(record)
    path.write_text(json.dumps(runs, indent=2))


def queue_dir_for(session_dir: Path, run: dict) -> Path:
    """Where a recorded run's job files live.

    Falls back to the in-session queue, which is both where the Streamlit tab
    always puts them and what every run recorded before queue_dir existed used.
    A stored relative path stays relative to the project root, matching how it
    was typed at the prompt.
    """
    recorded = run.get("queue_dir")
    if not recorded:
        return session_dir / "batch" / "queue"
    path = Path(recorded).expanduser()
    return path if path.is_absolute() else BASE_DIR / path


def batches_for_session(session: Path) -> list[dict]:
    """Every batch a session recorded, oldest first, as {id, label, requests}.

    The app writes this file as it submits, so it is a far better source than
    the log: it survives start_app.sh truncating streamlit.log, and it says
    WHICH session a batch belonged to — something the log never recorded, and
    the reason recovery used to mean squinting at msgbatch ids.

    Tolerates bare id strings, which is what runs recorded before labels
    existed (and the backfilled ones) contain.
    """
    path = session / "batch" / BATCH_IDS_FILE
    if not path.exists():
        return []
    try:
        runs = json.loads(path.read_text())
    except (json.JSONDecodeError, OSError):
        return []

    found: list[dict] = []
    seen: set[str] = set()
    for run in runs:
        for batch in run.get("batches") or []:
            entry = (
                {"id": batch, "label": "", "requests": None}
                if isinstance(batch, str)
                else {
                    "id": batch.get("id", ""),
                    "label": batch.get("label", ""),
                    "requests": batch.get("requests"),
                }
            )
            if entry["id"] and entry["id"] not in seen:
                seen.add(entry["id"])
                entry["started"] = run.get("started", "")
                found.append(entry)
    return found


def _session_stamp(session: Path) -> str:
    """The YYYYMMDD-HHMMSS suffix of a session folder, or '' if it has none.

    Sorted on rather than the whole folder name: names sort alphabetically, so
    "aug12" outranks "a10-b" and the newest run lands in the middle of the list
    — the one place nobody looks for it.
    """
    _, _, stamp = session.name.rpartition("_")
    return stamp if re.fullmatch(r"\d{8}-\d{6}", stamp) else ""


def _custom_id_matches(queue_file: Path, job_id: str) -> bool:
    """Is this queue .txt the file that produced job_id?

    Reuses batch_runner's own derivation rather than re-implementing it, so the
    two can't drift — the mapping is filename stem -> sanitised custom_id, and
    guessing it independently is how you end up retiring the wrong job.

    Deliberately compares against the collision-free form: _custom_id appends a
    numeric suffix when two stems sanitise alike, and without the original
    `taken` set that suffix is unknowable. A collided pair therefore matches
    neither, which leaves both files queued — the safe way to be wrong, since
    the cost is re-tailoring rather than silently dropping a job.
    """
    return batch_runner._custom_id(queue_file.stem, set()) == job_id


def is_complete(session: Path) -> bool:
    """Did this session's batch run reach the end of its queue?

    A job's .txt leaves queue/ only once the run is done with it — to done/ if
    it produced a PDF, rejected/ if it scored too low. An empty queue therefore
    means the run finished; leftovers mean it died holding them. Counting PDFs
    would be worse: it cannot tell a run that rejected every job from one that
    crashed before writing anything.
    """
    queue = session / "batch" / "queue"
    if not queue.exists() or any(queue.glob("*.txt")):
        return False
    return bool(list((queue / "done").glob("*.txt"))
                or list((queue / "rejected").glob("*.txt")))


def list_sessions(sessions_dir: Path = SESSIONS_DIR) -> list[tuple[Path, list[dict]]]:
    """Sessions that recorded batches, newest first."""
    found = [
        (path.parent.parent, batches_for_session(path.parent.parent))
        for path in sessions_dir.glob(f"*/batch/{BATCH_IDS_FILE}")
    ]
    found = [(session, batches) for session, batches in found if batches]
    return sorted(found, key=lambda pair: _session_stamp(pair[0]), reverse=True)


def _phase_of(parsed: dict) -> str:
    """Which pipeline phase produced this result, judged by its shape.

    Cheaper and more reliable than trusting the log label: the label is free
    text written by whoever called _run_batch, while the shape is dictated by
    the prompt's output schema.
    """
    if "match_score" in parsed:
        return "score"
    if "experience" in parsed or "contact" in parsed:
        return "tailor"
    return "unknown"


def fetch(
    client: anthropic.Anthropic, batch_id: str, emit=print
) -> dict[str, object] | None:
    """Return {custom_id: result} for an ended batch, or None if it isn't ready.

    Never waits. A batch that is still processing belongs to a run that may well
    still be alive and collecting it — polling here would just race that run.
    """
    batch = client.messages.batches.retrieve(batch_id)
    if batch.processing_status != "ended":
        counts = batch.request_counts
        emit(f"  {batch_id}: still {batch.processing_status} "
             f"({counts.processing} processing, {counts.succeeded} succeeded). "
             f"Nothing to recover yet — results appear only once it ends.")
        return None
    return {r.custom_id: r.result for r in client.messages.batches.results(batch_id)}


class Recovered(NamedTuple):
    """Everything a recovery pass found, separated by what the caller can do.

    Four outcomes rather than two, because "nothing recovered" was being
    reported for three very different situations: results that are genuinely
    lost, scores that came back fine but aren't documents, and batches that
    simply have not finished yet. Only the first is bad news, and collapsing
    them told people to give up when the right advice was "check back later".
    """

    resumes: dict[str, Path]     # job_id -> rendered PDF
    failures: dict[str, str]     # job_id -> why it can never be recovered
    scores: dict[str, dict]      # job_id -> keyword-match result (no PDF exists)
    pending: list[str]           # batch ids still processing; retry later


def recover(
    batch_ids: list[str],
    resume_json: dict,
    output_dir: Path,
    client: anthropic.Anthropic,
    emit=print,
) -> Recovered:
    """Render PDFs from already-paid-for batch results.

    Mirrors the phase-2 half of batch_runner.process_queue deliberately: same
    validate_tailored, same render_fitted_resume, same unextractable_skills
    check, so a recovered resume is byte-for-byte what the live run would have
    produced. What it drops is everything that would cost money again.

    emit takes each progress line; defaults to print for the CLI, while the
    Streamlit recover panel passes a callback that draws them in the page.
    """
    output_dir.mkdir(parents=True, exist_ok=True)
    target_pages = claude_service.target_pages_for(resume_json)
    is_c2c = claude_service.is_c2c(resume_json)

    succeeded: dict[str, Path] = {}
    failures: dict[str, str] = {}
    scores: dict[str, dict] = {}
    pending: list[str] = []

    for batch_id in batch_ids:
        emit(f"Batch {batch_id}")
        results = fetch(client, batch_id, emit)
        if results is None:
            pending.append(batch_id)
            continue

        for job_id, result in results.items():
            if result.type != "succeeded":
                failures[job_id] = f"batch request {result.type}"
                emit(f"  {job_id}: {result.type} — nothing to recover")
                continue

            try:
                parsed = claude_service._response_json(result.message)
            except (RuntimeError, json.JSONDecodeError) as e:
                failures[job_id] = str(e)
                emit(f"  {job_id}: unusable response — {e}")
                continue

            phase = _phase_of(parsed)
            if phase == "score":
                # Scores are phase 1 or 3 output. No document to rebuild from
                # them, but they are a real result the run already paid for —
                # returned, not just printed, so the caller can show them.
                scores[job_id] = parsed
                emit(f"  {job_id}: score {parsed.get('match_score')} "
                      f"({parsed.get('fit_verdict', '?')}) — scoring only, no PDF")
                continue
            if phase == "unknown":
                failures[job_id] = "unrecognised result shape"
                emit(f"  {job_id}: unrecognised result shape — skipped")
                continue

            try:
                warnings = claude_service.validate_tailored(parsed, resume_json)
            except RuntimeError as e:
                failures[job_id] = str(e)
                emit(f"  {job_id}: failed validation — {e}")
                continue

            name = parsed.get("contact", {}).get("name", "Unknown")
            pdf_path = pdf_renderer.default_output_path(name, job_id, output_dir)
            try:
                fitted, pdf_path, pages, trimmed = pdf_renderer.render_fitted_resume(
                    parsed, pdf_path, target_pages, is_c2c
                )
            except Exception as e:  # noqa: BLE001 - per-job, never fatal to the rest
                fallback = pdf_path.with_suffix(".failed.json")
                fallback.write_text(json.dumps(parsed, indent=2))
                failures[job_id] = f"render failed: {type(e).__name__}: {e}"
                emit(f"  {job_id}: render failed ({e}) — JSON saved to {fallback.name}")
                continue

            pdf_path.with_suffix(".json").write_text(json.dumps(fitted, indent=2))

            unextractable = pdf_renderer.unextractable_skills(fitted, pdf_path)
            if unextractable:
                warnings.append("ATS-INVISIBLE: " + ", ".join(unextractable))
            if pages > target_pages:
                warnings.append(f"Could not fit to {target_pages} page(s) — rendered {pages}.")
            if trimmed:
                warnings.append(f"trimmed {len(trimmed)} item(s) to fit")

            succeeded[job_id] = pdf_path
            emit(f"  {job_id}: recovered -> {pdf_path.name} ({pages} page(s))")
            for warning in warnings:
                emit(f"      ! {warning}")

    return Recovered(succeeded, failures, scores, pending)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Recover results from a batch whose run died before collecting them."
    )
    parser.add_argument("--session", metavar="DIR",
                        help="session folder to recover: every batch it submitted, "
                             "validated against its resume.json, PDFs written there")
    parser.add_argument("--batch", action="append", default=[], metavar="ID",
                        help="recover only these batch ids; repeatable. Overrides "
                             "the session's own list when combined with --session")
    parser.add_argument("--from-log", action="store_true",
                        help="also recover every batch id found in the logs")
    parser.add_argument("--list", action="store_true",
                        help="list unfinished sessions with recoverable batches, and exit")
    parser.add_argument("--all", action="store_true",
                        help="with --list, include sessions that already completed")
    parser.add_argument("--resume", metavar="PATH", help="master resume JSON (overrides --session)")
    parser.add_argument("--output-dir", metavar="DIR", help="where to write PDFs (overrides --session)")
    parser.add_argument("--log", default=str(LOG_PATH), help="log file to scan for batch ids")
    args = parser.parse_args()

    log_path = Path(args.log)

    session = Path(args.session) if args.session else None

    if args.list:
        # Sessions first: this is the listing people actually act on, because a
        # session name is something they recognise and can pass straight back in
        # as --session. The log listing below is the fallback for runs recorded
        # before sessions tracked their own batches.
        sessions = list_sessions()
        hidden = 0
        if not args.all:
            complete = [s for s, _ in sessions if is_complete(s)]
            hidden = len(complete)
            sessions = [(s, b) for s, b in sessions if s not in complete]

        if sessions:
            scope = "session(s)" if args.all else "unfinished session(s)"
            print(f"{len(sessions)} {scope} with recoverable batches, newest first:\n")
            for path, batches in sessions:
                print(f"  {path.name}  ({len(batches)} batch(es))")
                for b in batches:
                    detail = b["label"] or "batch"
                    if b["requests"]:
                        detail += f", {b['requests']} req"
                    print(f"      {b['id']}  [{detail}]")
                print(f"      -> recover_batch.py --session {path}\n")
        elif hidden:
            print("No unfinished sessions — nothing is waiting to be recovered.\n")
        else:
            print("No sessions have recorded batches yet.\n")

        if hidden:
            print(f"({hidden} completed session(s) hidden; --all shows them.)\n")

        batches = find_batches(log_path)
        if batches:
            print(f"{len(batches)} batch(es) in the logs (any session):\n")
            for b in batches:
                print(f"  {b['id']}  {b['time']}  {b['requests']:>2} req  "
                      f"[{b['label']}]  ({b['log']})")
        elif not sessions:
            print(f"No batch ids found in {log_path} or its .bak siblings.")
        print("\nOnly 'tailor' batches produce PDFs; the rest are scoring calls.")
        return

    batch_ids = list(args.batch)
    # A bare --session recovers everything that session submitted. This is the
    # intended path: the ids are an implementation detail of a run, and asking
    # someone to name them is asking them to do a lookup the session already did.
    # Explicit --batch wins, so "--session S --batch X" still means only X —
    # naming a batch is a deliberate narrowing, not an addition to the run.
    if session and not args.batch:
        batch_ids += [
            b["id"] for b in batches_for_session(session) if b["id"] not in batch_ids
        ]
    if args.from_log:
        batch_ids += [b["id"] for b in find_batches(log_path) if b["id"] not in batch_ids]
    if not batch_ids:
        if session:
            parser.error(
                f"{session} recorded no batches. Add --batch ID or --from-log, "
                "or run --list to see which sessions did."
            )
        parser.error("give --session DIR, or --batch ID, or --from-log, or --list")

    # The session's own resume.json, not the server default: this tool is shared,
    # and validating someone else's tailored resume against Soma's master would
    # reject every bullet in it.
    if args.resume:
        resume_path = Path(args.resume)
    elif session and (session / "resume.json").exists():
        resume_path = session / "resume.json"
    else:
        resume_path = RESUME_JSON_PATH
    print(f"Master resume: {resume_path}")

    with open(resume_path) as f:
        resume_json = json.load(f)

    # batch/output, matching where a live run would have written them and where
    # the app's recover panel writes — recovered files should be indistinguishable
    # from ones the run produced itself, not parked one level up.
    if args.output_dir:
        output_dir = Path(args.output_dir)
    elif session:
        output_dir = session / "batch" / "output"
    else:
        output_dir = OUTPUT_DIR
    print(f"Output dir:    {output_dir}")

    client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)

    result = recover(batch_ids, resume_json, output_dir, client)

    print(f"\nRecovered {len(result.resumes)} resume(s), "
          f"{len(result.failures)} unrecoverable.")
    for job_id, path in result.resumes.items():
        print(f"  OK   {job_id}: {path}")
    for job_id, reason in result.failures.items():
        print(f"  FAIL {job_id}: {reason}")

    # Same exclusion the app makes: a job recovered as a PDF in this very pass
    # is not a job that "never got tailored", and listing it as one contradicts
    # the OK line printed above.
    untailored = {
        job_id: parsed
        for job_id, parsed in result.scores.items()
        if job_id not in result.resumes
    }
    if untailored:
        print(f"\n{len(untailored)} job(s) had scores but no tailored resume "
              "(the tailoring never ran, or was cancelled):")
        for job_id, parsed in sorted(
            untailored.items(),
            key=lambda kv: kv[1].get("match_score") or 0,
            reverse=True,
        ):
            print(f"  {parsed.get('match_score')!s:>3}  {parsed.get('fit_verdict','?'):<12} {job_id}")

    if result.pending:
        print(f"\n{len(result.pending)} batch(es) still processing. Nothing is "
              "lost — re-run this command later and they will be collected:")
        for batch_id in result.pending:
            print(f"  {batch_id}")

    # Exit non-zero only when there is genuinely nothing to show. Pending
    # batches used to trip this, which reads as failure to any script wrapping
    # it — when in fact the correct action is simply to wait.
    if not (result.resumes or result.failures or result.scores or result.pending):
        print("Nothing found for those batch ids.")
        sys.exit(1)


if __name__ == "__main__":
    main()
