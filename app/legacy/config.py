"""Shared constants for the resume pipeline. No logic here — just config."""

import os
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY")

# Passwords for the app itself — asked once per browser session, before anything
# else renders. This is the outer door (nobody who reaches the tailnet gets in
# uninvited); SHARED_KEY_PASSWORDS below is the inner one (who may spend the
# owner's credits). Several are accepted so different groups can be handed
# different ones: whichever password opened the door is what login_log.py
# records, so the log says which group a session came from. Override in .env
# with APP_PASSWORDS=one,two (comma-separated, no spaces around the commas).
APP_PASSWORDS = tuple(
    p
    for p in os.environ.get(
        "APP_PASSWORDS", "#TeamHiredAnt2026,Thoughts#2027,sundar@1998"
    ).split(",")
    if p
)

# Passwords that let a Streamlit session spend the server's default key. This
# gates billing, not access: anyone who pastes their own API key never sees the
# prompt, since their run costs the server owner nothing. Override in .env with
# SHARED_KEY_PASSWORDS=one,two (comma-separated, no spaces around the commas).
SHARED_KEY_PASSWORDS = tuple(
    p for p in os.environ.get("SHARED_KEY_PASSWORDS", "#1Dev.2027,prod2027!@").split(",") if p
)

# Model split: cheapest model for keyword extraction/matching (classification-style
# task), mid-tier for the actual resume rewrite (wording quality matters there).
FAST_MODEL = "claude-haiku-4-5"
MAIN_MODEL = "claude-sonnet-5"

# Pre-tailoring fit score below which a job is rejected before any main-model call.
# Set from measured data rather than intuition: across 62 scored jobs, a floor
# of 50 rejected 13% and 60 rejected 24%, while 65 rejected 42% — the scores
# cluster hard at 62 and 68, so 65 starts throwing away viable applications.
# 60 catches the 52/56/58 band and stops short of that cliff. Each rejection
# saves a ~$0.047 tailoring call. Override per-run in the sidebar, or set a new
# default here with PRE_TAILOR_FLOOR=... in .env.
PRE_TAILOR_FLOOR = int(os.environ.get("PRE_TAILOR_FLOOR", "60"))

# Whether to re-score the finished resume by default (an extra fast-model call per
# job, ~4% of a run). The pre-tailoring score cannot be turned off the same
# way: it gates spending AND feeds missing_keywords into the rewrite, so it is
# an input, not a duplicate measurement. See app.py's Scoring control.
SCORE_AFTER_TAILORING = os.environ.get("SCORE_AFTER_TAILORING", "1") not in ("0", "false", "False")

# Thinking depth for the main-model tailoring call. Unset means "send no effort
# field", which is the API default of "high" and the behaviour every run before
# 2026-08-16 had. Set it to low/medium/high/xhigh/max to override.
#
# This is the only real cost lever left. Measured on the Aug 16 batch: of the
# 15,270 output tokens an average two-page resume costs, ~1,959 are the resume
# JSON and ~13,300 are thinking. Resume length is therefore a weak lever and
# thinking is a strong one - halving it roughly halves the bill without
# touching the model or the page budget. Left unset by default because lower
# effort may also mean shallower bullet selection; measure before adopting.
TAILOR_EFFORT = os.environ.get("TAILOR_EFFORT", "").strip() or None

# Outgoing mail for the Bulk & Email tab: plain SMTP, so any provider that
# speaks it (a Gmail app password, SES, SendGrid, Mailgun, Resend...) works
# without adding a dependency. Unset by default — email_service.is_configured()
# tells the UI whether to offer the feature. Set all four in .env:
#   SMTP_HOST=smtp.example.com
#   SMTP_PORT=587
#   SMTP_USER=you@example.com
#   SMTP_PASSWORD=...
#   SMTP_FROM=you@example.com          (optional, defaults to SMTP_USER)
#   SMTP_USE_TLS=1                     (optional, default on; set 0 for a
#                                        connection that is already encrypted,
#                                        e.g. port 465 implicit TLS)
SMTP_HOST = os.environ.get("SMTP_HOST", "").strip()
SMTP_PORT = int(os.environ.get("SMTP_PORT", "587"))
SMTP_USER = os.environ.get("SMTP_USER", "").strip()
SMTP_PASSWORD = os.environ.get("SMTP_PASSWORD", "")
SMTP_FROM = os.environ.get("SMTP_FROM", "").strip() or SMTP_USER
SMTP_USE_TLS = os.environ.get("SMTP_USE_TLS", "1") not in ("0", "false", "False")

# Where bulk results get uploaded instead of emailed as a zip attachment (see
# drive_service.py) — removes Gmail's 25MB ceiling and gives a permanent,
# re-downloadable link. OAuth (Desktop app credentials + a long-lived refresh
# token), not a service account key: this Google Cloud project's organization
# policy blocks service-account key creation, and OAuth sidesteps that
# entirely since it authenticates as a real user, not a service account.
# DRIVE_REFRESH_TOKEN comes from the one-time interactive consent flow (see
# the project's setup notes) — it does not expire on its own. Unset by
# default — drive_service.is_configured() tells email_service whether to
# attempt the Drive path or fall back to the zip attachment.
#
# No DRIVE_FOLDER_ID: the OAuth scope is drive.file (least privilege — only
# files/folders this app creates itself are visible to it), which means it
# can't be pointed at a folder created by hand in the Drive UI — the API
# 404s on anything the app didn't create, regardless of account ownership.
# drive_service.py creates and finds its own top-level results folder by
# name instead (see _top_folder_id).
DRIVE_CLIENT_ID = os.environ.get("DRIVE_CLIENT_ID", "").strip()
DRIVE_CLIENT_SECRET = os.environ.get("DRIVE_CLIENT_SECRET", "").strip()
DRIVE_REFRESH_TOKEN = os.environ.get("DRIVE_REFRESH_TOKEN", "").strip()

# Gate public_intake.py — the ONE surface in this project meant to be reached
# from the open internet (via Tailscale Funnel) rather than the tailnet. Two
# DIFFERENT secrets, checked at two different moments: PUBLIC_FORM_PASSWORD to
# see the form at all, PUBLIC_SUBMIT_PASSWORD again immediately before the
# button that spends real API credits. Separate on purpose — someone who only
# needs to hand out "can look at the form" access (or whose password leaks
# from being typed on a shared screen) does not thereby also get "can spend
# money" access. Neither is APP_PASSWORDS/SHARED_KEY_PASSWORDS above — those
# are handed out freely to people already on the tailnet; these are the only
# things standing between the public internet and your LLM provider bill, so
# both must be long and random, not memorable. No default for either: unset
# means the form (or the send button) refuses rather than falling back to
# something guessable. Set both in .env.
PUBLIC_FORM_PASSWORD = os.environ.get("PUBLIC_FORM_PASSWORD", "").strip()
PUBLIC_SUBMIT_PASSWORD = os.environ.get("PUBLIC_SUBMIT_PASSWORD", "").strip()

BASE_DIR = Path(__file__).resolve().parent
RESUME_JSON_PATH = BASE_DIR / "resume.json"
PROMPTS_DIR = BASE_DIR / "prompts"
OUTPUT_DIR = BASE_DIR / "output"
RESUMES_DIR = BASE_DIR / "resumes"  # saved master resumes, one JSON file per person
SESSIONS_DIR = BASE_DIR / "sessions"  # per-session audit trail: name_timestamp folders

# Append-only CSV of successful app logins: when, who, which password, where.
# Lives outside sessions/ because it spans sessions and must survive their
# deletion.
LOGIN_LOG_PATH = BASE_DIR / "logins.csv"

OUTPUT_DIR.mkdir(exist_ok=True)
RESUMES_DIR.mkdir(exist_ok=True)
SESSIONS_DIR.mkdir(exist_ok=True)
