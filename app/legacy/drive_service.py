"""Uploads bulk-run results to Google Drive instead of emailing them as a zip
attachment — see email_service.send_bulk_results, which tries this first and
falls back to a direct zip attachment (or the oversized-report-only path) if
Drive isn't configured or the upload fails.

Results land as real folders, not a zip: <top>/<date>/<run>/, with the
tailored PDFs, the successful job descriptions, and report.txt loose inside —
grouped by day, one subfolder per run, so several runs on the same day land
as siblings instead of scattering flat files across one folder.

OAuth (Desktop app credentials + a refresh token), not a service account key:
this project's Cloud organization blocks service-account key creation by
policy, and OAuth sidesteps that by authenticating as the real Google account
rather than as a service account. The refresh token is minted once via an
interactive consent flow and does not expire on its own (only if access is
revoked, the password changes, or it goes 6 months unused) — config.py
documents where it lives.

Scope is drive.file (least privilege: this app can only see files/folders IT
creates, never anything already in the account) rather than the full drive
scope. That has one real consequence: it CANNOT be pointed at a folder you
create by hand in the Drive UI and hand it the ID — the API returns 404 for
anything the app didn't create itself, account ownership notwithstanding (a
real Drive quirk, confirmed 2026-08-20: permissions.list on a manually
created, ID-only folder 404'd even though creating a file INTO it via
parents= silently succeeded — that file just wasn't actually placed there,
since the parent was invisible to the app's own scope). So the top-level
folder is one this module creates and finds by name on every subsequent run
(_TOP_FOLDER_NAME, under "root") instead of a configured id — see
_top_folder_id.
"""

import io

from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseUpload

import config

_TOKEN_URI = "https://oauth2.googleapis.com/token"
_SCOPES = ["https://www.googleapis.com/auth/drive.file"]
_FOLDER_MIME = "application/vnd.google-apps.folder"
_TOP_FOLDER_NAME = "Tailorbird Results"


def is_configured() -> bool:
    return bool(
        config.DRIVE_CLIENT_ID and config.DRIVE_CLIENT_SECRET and config.DRIVE_REFRESH_TOKEN
    )


def _client():
    # token=None is fine here even though Credentials normally wants an
    # access token: googleapiclient's request path calls creds.before_request
    # before every call, which refreshes automatically whenever there's no
    # valid access token yet — exactly the case on a fresh Credentials object.
    creds = Credentials(
        None,
        refresh_token=config.DRIVE_REFRESH_TOKEN,
        client_id=config.DRIVE_CLIENT_ID,
        client_secret=config.DRIVE_CLIENT_SECRET,
        token_uri=_TOKEN_URI,
        scopes=_SCOPES,
    )
    return build("drive", "v3", credentials=creds, cache_discovery=False)


def _escape_query_value(value: str) -> str:
    """Escape a string for use inside a Drive `files.list` query's quotes."""
    return value.replace("\\", "\\\\").replace("'", "\\'")


def _find_or_create_folder(drive, name: str, parent_id: str) -> str:
    """The id of the folder named `name` directly under parent_id, creating
    it if it doesn't exist yet.

    Found by name+parent rather than tracked separately, so re-running (or
    two runs landing the same day) reuses the existing folder instead of
    spawning duplicates — Drive has no unique-name constraint of its own, so
    nothing enforces that except checking first.
    """
    safe_name = _escape_query_value(name)
    query = (
        f"name = '{safe_name}' and '{parent_id}' in parents "
        f"and mimeType = '{_FOLDER_MIME}' and trashed = false"
    )
    existing = drive.files().list(q=query, fields="files(id)", pageSize=1).execute()
    found = existing.get("files", [])
    if found:
        return found[0]["id"]

    created = drive.files().create(
        body={"name": name, "mimeType": _FOLDER_MIME, "parents": [parent_id]},
        fields="id",
    ).execute()
    return created["id"]


def _ensure_public_access(drive, file_id: str) -> None:
    """Grant "anyone with the link can view" on file_id, unless already set.

    Applied to the RUN folder specifically (see upload_run), not the
    top-level results folder or the date folder above it — those stay
    private (owner-only), so someone with one run's link can only ever see
    that run: they cannot navigate up to siblings or to every run ever
    produced, and a leak of the top-level folder's own link (which the app
    never hands out anyway) would expose nothing. The cost is one extra
    permissions call per run instead of one ever, which the same free quota
    this whole integration runs under absorbs without noticing. Checked
    first rather than blindly created, since Drive doesn't dedupe identical
    permissions on its own — re-sharing an already-shared run folder would
    otherwise pile up redundant "anyone: reader" grants.

    Must be a DIRECT grant, not merely an inherited one — permissions.list
    returns both, and an inherited "anyone" (e.g. dynamically flowing down
    from a parent that happens to be public) would make this skip creating
    the run folder's OWN grant. That was a real bug here, caught 2026-08-20:
    tested with the top-level folder's now-removed public grant still in
    place, this saw the run folder's INHERITED "anyone" access, decided
    nothing was needed, and the run folder silently lost all access the
    moment that stale top-level grant was revoked afterward.
    """
    existing = drive.permissions().list(
        fileId=file_id, fields="permissions(type,role,permissionDetails)"
    ).execute()
    for p in existing.get("permissions", []):
        if p.get("type") != "anyone":
            continue
        details = p.get("permissionDetails", [])
        if not details or any(not d.get("inherited") for d in details):
            return
    drive.permissions().create(
        fileId=file_id, body={"type": "anyone", "role": "reader"}
    ).execute()


def _upload_file(drive, parent_id: str, filename: str, data: bytes, mimetype: str) -> None:
    media = MediaIoBaseUpload(io.BytesIO(data), mimetype=mimetype, resumable=False)
    drive.files().create(
        body={"name": filename, "parents": [parent_id]}, media_body=media, fields="id"
    ).execute()


def _top_folder_id(drive) -> str:
    """The app's own top-level results folder, creating it under "root" the
    first time this ever runs.

    "root" is Drive's alias for the account's actual My Drive root — valid as
    a parent id without needing to know the real id in advance. Once created,
    this folder was made BY the app, so drive.file scope covers it on every
    later call too, and _find_or_create_folder's name+parent lookup finds the
    same one again rather than creating a second "Tailorbird Results" folder.
    """
    return _find_or_create_folder(drive, _TOP_FOLDER_NAME, "root")


def upload_run(date_label: str, run_label: str, files: list[tuple[str, bytes, str]]) -> str:
    """Upload one run's files into <top>/<date_label>/<run_label>/.

    files: [(filename, data, mimetype), ...] — the caller (email_service)
    decides exactly what goes in (report.txt, the tailored PDFs, the
    successful job descriptions); this function only knows how to get bytes
    into a Drive folder, not what a "run" contains.

    Returns the RUN folder's own link, not the date folder's — the recipient
    lands directly on their run's files, not a mixed listing of every run
    that landed on the same day. Only the run folder is made link-readable
    (see _ensure_public_access) — the top-level and date folders above it
    stay private, so a recipient's link can never be used to browse any
    other run.

    Raises on any failure (auth, network, quota) — the caller decides the
    fallback rather than this function silently returning nothing useful.
    """
    drive = _client()
    top_folder_id = _top_folder_id(drive)

    date_folder_id = _find_or_create_folder(drive, date_label, top_folder_id)
    run_folder_id = _find_or_create_folder(drive, run_label, date_folder_id)
    _ensure_public_access(drive, run_folder_id)

    for filename, data, mimetype in files:
        _upload_file(drive, run_folder_id, filename, data, mimetype)

    run_folder = drive.files().get(fileId=run_folder_id, fields="webViewLink").execute()
    return run_folder["webViewLink"]
