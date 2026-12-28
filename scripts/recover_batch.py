"""Thin, app-owned wrapper around the vendored app/legacy/recover_batch.py.

The vendored script is a flat-import CLI (`import batch_runner`, not
`from app.legacy import batch_runner`) - it only resolves correctly once
app/__init__.py's sys.path bridge has run, which happens as a side effect of
`import app`. Running `app/legacy/recover_batch.py` directly skips that
bridge entirely and fails with ModuleNotFoundError. This wrapper is the
"exact command" the admin Batch Recovery tab (app/admin_routes.py) prints
for a stuck run - it does nothing itself beyond making that import order
correct, and never edits app/legacy/recover_batch.py.

Usage (same flags as the vendored script itself - see its own docstring):

    venv/bin/python3 scripts/recover_batch.py --list
    venv/bin/python3 scripts/recover_batch.py --session <the run's session_dir>
    venv/bin/python3 scripts/recover_batch.py --batch <id> --session <session_dir>

Read-only with respect to anything still running (recover_batch.py's own
guarantee, unchanged here). Recovering a finished batch writes real PDFs to
disk but does NOT create run_jobs tracker rows, send the results email, or
record a billing line - those are Tailorbird-specific and this script
predates them. Reconcile the tracker/billing by hand afterward if you use
this; see docs/DEVELOPMENT.md's "Batch Recovery tab" section.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import app  # noqa: F401 - import side effect only: runs the sys.path bridge
import recover_batch

if __name__ == "__main__":
    recover_batch.main()
