#!/usr/bin/env python3
"""Daily health check for the shared Google Drive OAuth token, meant to run
from a real system cron job (not an LLM session, which doesn't persist) so
the ~7-day Testing-status expiry (see scripts/refresh_drive_auth.py's
docstring) gets caught within a day instead of silently, the way the
2026-08-27 outage was discovered - a batch finished, delivery quietly fell
back to a plain zip attachment (email_service.py swallows the Drive upload
failure and falls back), and nobody noticed until checking the email by hand.

Makes one real, lightweight Drive API call. If it fails with an auth error,
emails a plain alert to the owner via app/mailer.py so this is a same-day
notice instead of a surprise days later. Exits 0 either way (this is a
notifier, not something that should fail a cron run loudly in its own logs).
"""

from __future__ import annotations

import sys
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(APP_DIR))
sys.path.insert(0, str(APP_DIR / "app" / "legacy"))

ALERT_TO = "owner@example.com"


def main() -> int:
    import config  # app/legacy/config.py
    import drive_service  # app/legacy/drive_service.py

    if not drive_service.is_configured():
        print("Drive not configured, nothing to check.")
        return 0

    try:
        drive = drive_service._client()
        drive.files().list(pageSize=1, fields="files(id)").execute()
    except Exception as exc:  # noqa: BLE001
        print(f"Drive auth check failed: {exc}")
        _send_alert(str(exc))
        return 0

    print("Drive auth OK.")
    return 0


def _send_alert(error_text: str) -> None:
    try:
        from app import mailer

        if not mailer.is_configured():
            print("mailer not configured, can't send alert email.")
            return
        mailer.send(
            ALERT_TO,
            "Tailorbird: Google Drive auth needs re-authorizing",
            (
                "The Drive results-delivery token has expired or been revoked "
                "(expected roughly every 7 days while the OAuth app is stuck in "
                "Testing status - see docs/DEVELOPMENT.md's Public legal pages section for why).\n\n"
                "Delivery still works by email/zip, but Drive links will silently stop "
                "showing up until this is fixed.\n\n"
                "To fix: on the server, run\n"
                "  cd /home/sundar/tailorbird-web && ./venv/bin/python3 scripts/refresh_drive_auth.py\n"
                "and follow the prompts (one Google consent click, paste one code back).\n\n"
                f"Underlying error:\n{error_text}"
            ),
        )
        print(f"Alert email sent to {ALERT_TO}.")
    except Exception as exc:  # noqa: BLE001
        print(f"Failed to send alert email: {exc}")


if __name__ == "__main__":
    raise SystemExit(main())
