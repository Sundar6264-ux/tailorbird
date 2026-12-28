"""Marks when a live (non-batch) LLM call is in flight, so start_app.sh can
refuse to stop/restart mid-tailor instead of silently killing it.

Batch API runs don't need this: they survive a process restart on the LLM provider's
own side and are already tracked on disk via bulk_runner.start()'s
bulk_status.json (see start_app.sh's bulk-run check). This covers the OTHER
case, which has no such survival and no existing status file at all: the
interactive single-job path (llm_service.tailor_resume, match_keywords),
which dies outright if the process it's running in goes down — see
tailor_resume's own docstring on why the interactive path can't use the
Batches API's longer timeout tolerance.
"""

import os
import uuid
from contextlib import contextmanager
from pathlib import Path

_DIR = Path(__file__).parent / "output" / ".active_ops"


@contextmanager
def mark(label: str):
    """Create a marker file for the duration of the wrapped call.

    Named by this process's pid, so a stale marker left behind by a killed
    process (SIGKILL skips the `finally` below) is distinguishable from a
    genuinely in-flight one — start_app.sh checks `kill -0 <pid>` before
    treating a marker as live, rather than trusting the file's mere
    existence forever.
    """
    _DIR.mkdir(parents=True, exist_ok=True)
    marker = _DIR / f"{os.getpid()}-{uuid.uuid4().hex[:8]}.json"
    marker.write_text(label)
    try:
        yield
    finally:
        marker.unlink(missing_ok=True)
