"""Sends the results of a bulk tailoring run to the requester's inbox.

Plain SMTP (stdlib smtplib + email), not a provider SDK: every transactional
mail service (SES, SendGrid, Mailgun, Resend, a plain Gmail app password)
speaks SMTP, so one code path covers all of them and requirements.txt gains no
new dependency.
"""

import io
import smtplib
import zipfile
from email.message import EmailMessage
from pathlib import Path

import config
import drive_service


def _build_report(
    owner_label: str,
    request_id: str,
    started: str,
    succeeded: dict[str, Path],
    failures: dict[str, str],
    match_results: dict[str, dict],
    batches: list[dict],
    usage: dict | None = None,
) -> str:
    """The full per-job log: every score, warning, and batch id from this run.

    This is deliberately more than the email body carries — the body is a
    glance, this is the record you'd actually want if a resume needs a second
    look or a job needs re-running.

    usage, when given, is usage_report.fetch_actual_usage's return: real
    token counts and dollar cost pulled from the LLM provider's API for this run's
    batches, not cost_model.py's pre-run estimate. None if fetching it
    failed entirely (see bulk_runner._run) — the section is just omitted
    rather than shown as a misleading all-zero cost.
    """
    lines = [
        "Tailorbird bulk run report",
        f"Request ID: {request_id}",
        f"Owner: {owner_label}",
        f"Started: {started}",
        f"Jobs submitted: {len(succeeded) + len(failures)}",
        "",
    ]
    if batches:
        lines.append("Batches:")
        for b in batches:
            lines.append(f"  - {b.get('label')} ({b.get('id')}): {b.get('requests')} request(s)")
        lines.append("")

    if usage:
        lines.append("Cost & token usage (actual, from the LLM provider — batch pricing already applied):")
        h, s = usage["fast"], usage["main"]
        lines.append(
            f"  the fast model (scoring + rescoring):  input={h['input']} output={h['output']} "
            f"cache_write={h['cache_write']} cache_read={h['cache_read']} "
            f"-> ${usage['fast_cost']:.4f}"
        )
        lines.append(
            f"  the main model (tailoring):           input={s['input']} output={s['output']} "
            f"cache_write={s['cache_write']} cache_read={s['cache_read']} "
            f"-> ${usage['main_cost']:.4f}"
        )
        per_resume = usage.get("per_resume_cost")
        per_resume_note = f" (~${per_resume:.4f} per resume)" if per_resume else ""
        lines.append(f"  Total: ${usage['total_cost']:.4f}{per_resume_note}")
        if usage.get("skipped_results"):
            lines.append(
                f"  ({usage['skipped_results']} batch result(s) were errored/expired and "
                "excluded from this total.)"
            )
        lines.append("")

    lines.append(f"=== Tailored ({len(succeeded)}) ===")
    for job_id, pdf_path in succeeded.items():
        record = match_results.get(job_id, {}) or {}
        before = record.get("before") or {}
        after = record.get("after") or {}
        lines.append(f"[{job_id}]")
        lines.append(f"  resume file: {pdf_path.name}")
        lines.append(f"  fit score before tailoring: {before.get('match_score', '?')}")
        lines.append(
            f"  fit score after tailoring:  {after.get('match_score', 'not re-scored')}"
        )
        lines.append(f"  pages: {record.get('pages', '?')}")
        lines.append(f"  needs review: {record.get('needs_review', False)}")
        if after.get("missing_must_haves"):
            lines.append(f"  unmet must-haves: {', '.join(after['missing_must_haves'])}")
        for w in record.get("warnings") or []:
            lines.append(f"  warning: {w}")
        for t in record.get("trimmed") or []:
            lines.append(f"  trimmed: {t}")
        lines.append("")

    lines.append(f"=== Not tailored ({len(failures)}) ===")
    for job_id, reason in failures.items():
        lines.append(f"[{job_id}] {reason}")
    lines.append("")
    lines.append("— Tailorbird")
    return "\n".join(lines)


def _build_results_zip(
    report_text: str, queue_dir: Path, succeeded: dict[str, Path]
) -> bytes:
    """One archive with the report, every original JD, and every tailored PDF.

    Sent instead of loose PDF attachments — a batch of any size becomes one
    file to save rather than N separate downloads. JDs are pulled from
    queue_dir by globbing rather than re-deriving job_id -> filename, because
    process_queue moves a finished job's .txt into queue/done/, a rejected
    one into queue/rejected/, a duplicate into queue/duplicate/, and leaves
    anything else (a truncated tailoring call, a render failure) sitting in
    queue_dir itself — rglob catches all four without needing to know which.
    """
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("report.txt", report_text)
        for jd_path in sorted(queue_dir.rglob("*.txt")):
            zf.write(jd_path, arcname=f"job_descriptions/{jd_path.name}")
        for pdf_path in succeeded.values():
            zf.write(pdf_path, arcname=f"resumes/{pdf_path.name}")
    return buf.getvalue()


def is_configured() -> bool:
    return bool(config.SMTP_HOST and config.SMTP_USER and config.SMTP_PASSWORD)


def _drive_folder_labels(owner_label: str, started: str) -> tuple[str, str]:
    """(date_label, run_label) for drive_service.upload_run.

    started is "YYYY-MM-DD HH:MM:SS" (see bulk_runner._run). date_label
    groups every run from the same day together; run_label identifies this
    one run within that day without relying on the opaque request_id — a
    human skimming Drive wants "05:35 - Soma Sundar", not a token.
    """
    date_label, _, time_label = started.partition(" ")
    return date_label, f"{time_label[:5]} - {owner_label}"


def _drive_files(report_text: str, queue_dir: Path, succeeded: dict[str, Path]) -> list:
    """[(filename, bytes, mimetype), ...] for drive_service.upload_run.

    Only the SUCCESSFUL job descriptions, unlike _build_results_zip's fallback
    zip (which intentionally keeps rejected/duplicate JDs too, for audit —
    see its docstring). batch_runner.process_queue only moves a job's
    original .txt into queue_dir/done/ once it fully succeeds, so globbing
    that one subdirectory IS "the successful JDs", no job_id/stem mapping
    needed.
    """
    files = [("report.txt", report_text.encode(), "text/plain")]
    for pdf_path in succeeded.values():
        files.append((pdf_path.name, pdf_path.read_bytes(), "application/pdf"))
    done_dir = queue_dir / "done"
    if done_dir.exists():
        for jd_path in sorted(done_dir.glob("*.txt")):
            files.append((jd_path.name, jd_path.read_bytes(), "text/plain"))
    return files


def _send(msg: EmailMessage) -> None:
    with smtplib.SMTP(config.SMTP_HOST, config.SMTP_PORT, timeout=30) as server:
        server.ehlo()
        if config.SMTP_USE_TLS:
            server.starttls()
            server.ehlo()
        server.login(config.SMTP_USER, config.SMTP_PASSWORD)
        server.send_message(msg)


# Gmail's hard cap is 25MB for the whole MIME message. Attachments travel
# base64-encoded, which inflates size by 4/3 - and headers, the report, and
# the JD text files add a bit more on top of that. 18MB of raw zip bytes
# encodes to ~24MB, leaving headroom for everything else without measuring it
# precisely. Conservative on purpose: better to fall back a little early than
# have Gmail bounce the send.
MAX_ATTACHMENT_BYTES = 18 * 1024 * 1024


def send_bulk_results(
    to_email: str,
    owner_label: str,
    succeeded: dict[str, Path],
    failures: dict[str, str],
    match_results: dict[str, dict],
    queue_dir: Path,
    output_dir: Path,
    request_id: str,
    started: str,
    batches: list[dict],
    usage: dict | None = None,
) -> None:
    """Email the results — a Drive link if Drive is set up, else a zip.

    The body stays a quick glance — one line per job. Everything else (per-job
    warnings, trimmed content, which batch each job ran in, the original JDs)
    is in report.txt, not the body, so the body doesn't grow unreadable on a
    large batch.

    Three ways this can end up, tried in order:

      1. Drive configured and the upload succeeds: report.txt is attached
         (always tiny) and the body links to a Drive folder (successful JDs +
         tailored PDFs + report.txt, grouped by date and run — see
         drive_service.upload_run) instead of attaching a zip — no size
         ceiling, and the link keeps working after this email is long gone.
      2. Drive not configured, or the upload raised: falls back to attaching
         the zip directly, exactly as before Drive existed.
      3. That zip would be too large for Gmail to accept (see
         MAX_ATTACHMENT_BYTES): not attached at all — sending anyway would
         just bounce, landing the run in the SAME "mail_failed, nothing in
         the inbox" state as any other SMTP error, except predictably
         instead of by accident. report.txt goes out on its own instead, so
         the scores at least arrive, and the body says where the PDFs are
         actually waiting on the server.

    Raises whatever smtplib raises. The caller (bulk_runner) is responsible for
    catching it and recording the failure — jobs that were actually tailored
    and billed must never just vanish because the mail step broke.
    """
    report_text = _build_report(
        owner_label, request_id, started, succeeded, failures, match_results, batches, usage
    )
    zip_bytes = _build_results_zip(report_text, queue_dir, succeeded)

    drive_link = None
    if drive_service.is_configured():
        try:
            date_label, run_label = _drive_folder_labels(owner_label, started)
            files = _drive_files(report_text, queue_dir, succeeded)
            drive_link = drive_service.upload_run(date_label, run_label, files)
        except Exception:
            drive_link = None  # falls through to the zip/oversized path below

    oversized = drive_link is None and len(zip_bytes) > MAX_ATTACHMENT_BYTES

    msg = EmailMessage()
    msg["Subject"] = (
        f"Tailorbird: {len(succeeded)} resume(s) ready"
        + (f", {len(failures)} skipped/failed" if failures else "")
        + (" (too large to email — see server)" if oversized else "")
    )
    msg["From"] = config.SMTP_FROM
    msg["To"] = to_email

    lines = [f"Bulk tailoring run for {owner_label} is done.", ""]
    if succeeded:
        lines.append(f"{len(succeeded)} tailored resume(s).")
        lines.append("")
        for job_id, pdf_path in succeeded.items():
            record = match_results.get(job_id, {}) or {}
            after = record.get("after") or {}
            before = record.get("before") or {}
            score = after.get("match_score", before.get("match_score", "?"))
            review = " (flagged for review)" if record.get("needs_review") else ""
            lines.append(f"- {job_id}: fit score {score}{review} — {pdf_path.name}")
        lines.append("")
    if failures:
        lines.append(f"Not tailored ({len(failures)}):")
        for job_id, reason in failures.items():
            lines.append(f"- {job_id}: {reason}")
        lines.append("")

    if usage:
        per_resume = usage.get("per_resume_cost")
        per_resume_note = f", ~${per_resume:.4f}/resume" if per_resume else ""
        lines.append(f"Actual cost: ${usage['total_cost']:.4f}{per_resume_note} (full breakdown below).")
        lines.append("")

    if drive_link:
        lines.append(
            "Job descriptions, tailored PDFs, and the full report (every "
            f"score, warning, and batch id) are here: {drive_link}"
        )
        lines.append(
            "(report.txt is also attached to this email directly, if you just "
            "want the scores without opening the link.)"
        )
    elif oversized:
        lines.append(
            f"The results zip is {len(zip_bytes) / 1e6:.1f}MB — too large for "
            "Gmail (25MB limit), so it was NOT attached. The report below "
            "(every score, warning, and batch id) is attached on its own as "
            "report.txt. The tailored PDFs are sitting on the server at:"
        )
        lines.append(f"  {output_dir}")
        lines.append(
            f"Contact whoever runs Tailorbird, quoting request ID {request_id}, "
            "to have them sent another way."
        )
    else:
        lines.append(
            "Full report (every score, warning, and batch id) is report.txt "
            "inside the attached zip, alongside the job descriptions and PDFs."
        )
    lines.append("— Tailorbird")
    msg.set_content("\n".join(lines))

    if drive_link or oversized:
        msg.add_attachment(
            report_text.encode(), maintype="text", subtype="plain", filename="report.txt"
        )
    else:
        msg.add_attachment(
            zip_bytes,
            maintype="application",
            subtype="zip",
            filename=f"tailorbird_{request_id}.zip",
        )

    _send(msg)


def send_failure_notice(to_email: str, owner_label: str, error: str) -> None:
    """Best-effort notice when the run blew up before producing anything.

    Called from an except block in a background thread with nothing else
    watching it, so this must never raise — a second failure here would leave
    the user with no idea anything went wrong at all.
    """
    try:
        msg = EmailMessage()
        msg["Subject"] = "Tailorbird: bulk run failed"
        msg["From"] = config.SMTP_FROM
        msg["To"] = to_email
        msg.set_content(
            f"The bulk tailoring run for {owner_label} did not finish:\n\n{error}\n\n"
            "Nothing was charged for jobs that never reached the tailoring "
            "step; anything already queued is still on disk and can be "
            "re-run.\n\n— Tailorbird"
        )
        _send(msg)
    except Exception:
        pass
