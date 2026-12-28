#!/usr/bin/env python3
"""Interactive helper to re-mint the shared Google Drive OAuth refresh token.

Why this exists: both Tailorbird and the old resume-pipeline app share one
Google Cloud OAuth client, and that client's consent screen is stuck in
"Testing" publishing status (moving to "In production" needs a Google-
verified homepage, which a Tailscale Funnel *.ts.net URL cannot satisfy -
see docs/DEVELOPMENT.md's "Public legal pages" section and the 2026-08-27 investigation
in project history). Testing status hard-caps every refresh token at 7 days
regardless of use, so DRIVE_REFRESH_TOKEN in both apps' .env dies on a fixed
schedule and needs re-minting by hand. This script is the whole manual dance
(build a consent URL, exchange the code, write both .env files, restart both
apps, verify) reduced to one command.

Usage:
    ./venv/bin/python3 scripts/refresh_drive_auth.py

Needs to run somewhere you can open a browser (or copy a URL into one) and
paste text back into the terminal. Requires DRIVE_CLIENT_ID/DRIVE_CLIENT_SECRET
already set in this app's .env (they don't change, only the refresh token does).
"""

from __future__ import annotations

import re
import subprocess
import sys
import urllib.parse
import urllib.request
import json
from pathlib import Path

TAILORBIRD_ENV = Path(__file__).resolve().parent.parent / ".env"
OLD_APP_ENV = Path("/home/sundar/resume-pipeline/.env")
TOKEN_URI = "https://oauth2.googleapis.com/token"
AUTH_URI = "https://accounts.google.com/o/oauth2/v2/auth"
SCOPE = "https://www.googleapis.com/auth/drive.file"
REDIRECT_URI = "http://localhost"


def _read_env_value(env_path: Path, key: str) -> str:
    for line in env_path.read_text().splitlines():
        if line.strip().startswith(f"{key}="):
            return line.split("=", 1)[1].strip()
    return ""


def _write_env_value(env_path: Path, key: str, new_value: str) -> None:
    lines = env_path.read_text().splitlines(keepends=True)
    out = []
    found = False
    for line in lines:
        if line.strip().startswith(f"{key}="):
            out.append(f"{key}={new_value}\n")
            found = True
        else:
            out.append(line)
    if not found:
        out.append(f"{key}={new_value}\n")
    env_path.write_text("".join(out))


def _extract_code(pasted: str) -> str:
    pasted = pasted.strip()
    if "code=" in pasted:
        parsed = urllib.parse.urlparse(pasted)
        qs = urllib.parse.parse_qs(parsed.query)
        if "code" in qs:
            return qs["code"][0]
        match = re.search(r"code=([^&\s]+)", pasted)
        if match:
            return urllib.parse.unquote(match.group(1))
    return pasted


def main() -> int:
    client_id = _read_env_value(TAILORBIRD_ENV, "DRIVE_CLIENT_ID")
    client_secret = _read_env_value(TAILORBIRD_ENV, "DRIVE_CLIENT_SECRET")
    if not client_id or not client_secret:
        print("DRIVE_CLIENT_ID / DRIVE_CLIENT_SECRET missing from .env - can't continue.")
        return 1

    auth_url = (
        f"{AUTH_URI}?"
        + urllib.parse.urlencode(
            {
                "client_id": client_id,
                "redirect_uri": REDIRECT_URI,
                "response_type": "code",
                "scope": SCOPE,
                "access_type": "offline",
                "prompt": "consent",
            }
        )
    )
    print("1. Open this URL, sign in with the Google account Drive results should land in,")
    print("   and click Allow:\n")
    print(f"   {auth_url}\n")
    print("2. The page will fail to load afterward (that's expected) - the address bar")
    print("   will show something like http://localhost/?code=...&scope=...")
    print("3. Paste that whole URL (or just the code=... value) below.\n")
    pasted = input("Paste here: ").strip()
    code = _extract_code(pasted)
    if not code:
        print("No code found in what was pasted.")
        return 1

    print("\nExchanging code for a refresh token...")
    data = urllib.parse.urlencode(
        {
            "code": code,
            "client_id": client_id,
            "client_secret": client_secret,
            "redirect_uri": REDIRECT_URI,
            "grant_type": "authorization_code",
        }
    ).encode()
    req = urllib.request.Request(TOKEN_URI, data=data, method="POST")
    try:
        with urllib.request.urlopen(req) as resp:
            payload = json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        print(f"Token exchange failed: {exc.read().decode()}")
        return 1

    refresh_token = payload.get("refresh_token")
    if not refresh_token:
        print(
            "Google didn't return a refresh token. This usually means the account "
            "still has a live grant from before - revoke Tailorbird's access at "
            "https://myaccount.google.com/permissions and run this script again."
        )
        return 1

    print("Got a new refresh token. Writing it to both apps' .env files...")
    _write_env_value(TAILORBIRD_ENV, "DRIVE_REFRESH_TOKEN", refresh_token)
    if OLD_APP_ENV.exists():
        _write_env_value(OLD_APP_ENV, "DRIVE_REFRESH_TOKEN", refresh_token)
        print(f"  wrote {TAILORBIRD_ENV}")
        print(f"  wrote {OLD_APP_ENV}")
    else:
        print(f"  wrote {TAILORBIRD_ENV}")
        print(f"  {OLD_APP_ENV} not found, skipped (old app may have moved)")

    print("\nRestarting both apps...")
    subprocess.run(
        ["./manage.sh", "restart", "web"],
        cwd=str(TAILORBIRD_ENV.parent),
        check=False,
    )
    if OLD_APP_ENV.exists():
        subprocess.run(
            ["./start_app.sh", "restart"],
            cwd=str(OLD_APP_ENV.parent),
            check=False,
        )

    print("\nVerifying the new token actually works...")
    sys.path.insert(0, str(TAILORBIRD_ENV.parent / "app" / "legacy"))
    import config  # noqa: E402
    import importlib

    importlib.reload(config)
    import drive_service  # noqa: E402

    try:
        drive = drive_service._client()
        drive.files().list(pageSize=1, fields="files(id)").execute()
    except Exception as exc:  # noqa: BLE001
        print(f"Verification call failed: {exc}")
        return 1

    print("Verified: the new Drive token works. Good for another ~7 days (Testing status).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
