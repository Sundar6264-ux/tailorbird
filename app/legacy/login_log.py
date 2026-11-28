"""Append-only record of who opened the app, when, with which password.

One line per successful login, written to config.LOGIN_LOG_PATH as CSV:

    time,session_name,password_used,location

The row is written once the session name is known, not at the moment the
password is accepted — the name is typed a step later, and a row without it
answers none of the questions this log exists to answer. The timestamp is
still the unlock time, captured when the password was accepted.

Nothing here is allowed to break the app: a failure to log is swallowed, since
losing an audit line is much cheaper than blocking someone's login on it.
"""

from __future__ import annotations

import csv
import datetime as _dt
from pathlib import Path

from config import LOGIN_LOG_PATH

HEADER = ("time", "session_name", "password_used", "location")


def now_stamp() -> str:
    """Local wall-clock time, seconds resolution. Read by humans, not parsers."""
    return _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def describe_location() -> str:
    """Best available answer to "where from?", or "" when there is none.

    Streamlit exposes the client IP, browser timezone and locale via
    st.context. There is no geo lookup: these are tailnet addresses, which no
    IP database can place, and calling an external service on every login would
    leak the visit off the box. Timezone is the field that actually says
    something about location.
    """
    try:
        import streamlit as st

        # isinstance(str), not truthiness: outside a real browser session
        # (AppTest, bare mode) st.context hands back mock objects whose repr
        # would otherwise be written into the log as if it were an address.
        parts = [
            value
            for value in (
                getattr(st.context, "ip_address", None),
                getattr(st.context, "timezone", None),
                getattr(st.context, "locale", None),
            )
            if isinstance(value, str) and value
        ]
        return " | ".join(parts)
    except Exception:  # never let context sniffing break a login
        return ""


def record_login(
    session_name: str,
    password_used: str,
    location: str = "",
    when: str | None = None,
    path: Path | None = None,
) -> bool:
    """Append one login row. Returns True if it was written.

    Creates the file with a header row the first time. Opened in append mode
    per call rather than held open, so concurrent Streamlit sessions cannot
    interleave partial lines.
    """
    target = Path(path) if path else LOGIN_LOG_PATH
    try:
        is_new = not target.exists() or target.stat().st_size == 0
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("a", newline="", encoding="utf-8") as fh:
            writer = csv.writer(fh)
            if is_new:
                writer.writerow(HEADER)
            writer.writerow(
                [when or now_stamp(), session_name, password_used, location]
            )
        return True
    except Exception:
        return False


def read_logins(path: Path | None = None) -> list[dict]:
    """Every logged login, oldest first. Convenience for eyeballing the file."""
    target = Path(path) if path else LOGIN_LOG_PATH
    if not target.exists():
        return []
    with target.open(newline="", encoding="utf-8") as fh:
        return list(csv.DictReader(fh))
