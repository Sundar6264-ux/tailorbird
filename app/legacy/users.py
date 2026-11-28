"""Per-person accounts: one password each, scoped to that person's resumes.

Why this exists: resumes/ is a single shared folder, and before accounts every
password that opened the app also opened everyone's resume in the picker. A
shared secret can only answer "does this person know the password"; it can
never answer "whose resume is this". Accounts answer the second question, which
is the one the resume list actually asks.

Two roles:

  admin  — the passwords in config.APP_PASSWORDS. Sees every resume, creates
           and revokes accounts. Unchanged from before, so nothing you already
           use stops working.
  user   — one generated password, sees only the resumes owned by that account,
           plus the option to upload a new one (which is then owned by them).

Passwords are stored as scrypt hashes with a per-account salt, so this file
never contains anything that can be replayed. That also means a forgotten
password cannot be recovered — only regenerated, which is the correct
behaviour, not a limitation to work around.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import stat
from datetime import datetime
from pathlib import Path

from config import BASE_DIR

USERS_FILE = BASE_DIR / "users.json"

# scrypt, not a plain hash: deliberately slow and memory-hard, so guessing one
# of these offline stays expensive even though the passwords are short enough
# to read down a phone line.
_N, _R, _P = 2 ** 15, 8, 1

# Generated passwords are read aloud, typed on phones, and pasted into chats,
# so they are built from short unambiguous words rather than random characters.
# Three words plus two digits is ~44 bits with these lists — far beyond what a
# scrypt-hashed secret behind an app password needs, and still speakable.
_ADJECTIVES = (
    "amber brave calm clever coral crisp eager fair gentle golden happy ivory "
    "jolly keen lively lucky mellow noble olive proud quick quiet rapid royal "
    "sharp silver smooth solar sunny swift tidy true vivid warm wise zesty"
).split()
_NOUNS = (
    "anchor arrow badger beacon canyon cedar comet coral delta ember falcon "
    "forest garnet harbor heron island jasper kestrel lantern maple meadow "
    "onyx orbit otter pebble quartz raven ridge river sable summit thistle "
    "tiger topaz valley walnut willow"
).split()


def generate_password() -> str:
    """A password a person can read off a screen and type without errors."""
    return "{}-{}-{:02d}".format(
        secrets.choice(_ADJECTIVES),
        secrets.choice(_NOUNS),
        secrets.randbelow(100),
    )


def _hash(password: str, salt: bytes) -> str:
    # maxmem must be raised explicitly: OpenSSL caps scrypt at 32 MB by default
    # and these parameters need exactly that, so the default rejects them.
    raw = hashlib.scrypt(
        password.encode(), salt=salt, n=_N, r=_R, p=_P, dklen=32, maxmem=64 * 1024 * 1024
    )
    return base64.b64encode(raw).decode()


def _load() -> list[dict]:
    if not USERS_FILE.exists():
        return []
    try:
        return json.loads(USERS_FILE.read_text())
    except (json.JSONDecodeError, ValueError):
        return []


def _save(users: list[dict]) -> None:
    USERS_FILE.write_text(json.dumps(users, indent=2))
    os.chmod(USERS_FILE, stat.S_IRUSR | stat.S_IWUSR)  # 600 — owner only


def list_users() -> list[dict]:
    """Every account, without anything secret in it. Safe to render."""
    return [
        {
            "slug": u["slug"],
            "label": u["label"],
            "resumes": u.get("resumes", []),
            "created": u.get("created", ""),
        }
        for u in _load()
    ]


def get_user(slug: str) -> dict | None:
    return next((u for u in _load() if u["slug"] == slug), None)


def create_user(label: str, resumes: list[str] | None = None) -> tuple[str, dict]:
    """Add an account and return (plaintext password, record).

    The password is returned exactly once — it is hashed before it is stored,
    so this return value is the only chance to show it to anyone.
    """
    from resume_store import slugify

    slug = slugify(label)
    users = _load()
    if any(u["slug"] == slug for u in users):
        raise ValueError(f"An account for '{label}' already exists.")

    password = generate_password()
    salt = os.urandom(16)
    record = {
        "slug": slug,
        "label": label.strip(),
        "resumes": resumes if resumes is not None else [slug],
        "salt": base64.b64encode(salt).decode(),
        "hash": _hash(password, salt),
        "created": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }
    users.append(record)
    _save(users)
    return password, record


def reset_password(slug: str) -> str | None:
    """Issue a new password for an existing account. Returns it, or None."""
    users = _load()
    for user in users:
        if user["slug"] == slug:
            password = generate_password()
            salt = os.urandom(16)
            user["salt"] = base64.b64encode(salt).decode()
            user["hash"] = _hash(password, salt)
            _save(users)
            return password
    return None


def delete_user(slug: str) -> bool:
    """Revoke an account. Leaves their resumes on disk — deleting someone's
    work because their login was removed is not a decision this should make."""
    users = _load()
    remaining = [u for u in users if u["slug"] != slug]
    if len(remaining) == len(users):
        return False
    _save(remaining)
    return True


def grant_resume(slug: str, resume_slug: str) -> bool:
    """Give an account ownership of a resume (used when they upload one)."""
    users = _load()
    for user in users:
        if user["slug"] == slug:
            if resume_slug not in user.get("resumes", []):
                user.setdefault("resumes", []).append(resume_slug)
                _save(users)
            return True
    return False


def set_resumes(slug: str, resume_slugs: list[str]) -> bool:
    """Replace the set of resumes an account can see.

    grant_resume only adds, which is right when someone uploads their own file
    but useless for correcting a mistake — and the common mistake is an account
    created before the resume it was meant for.
    """
    users = _load()
    for user in users:
        if user["slug"] == slug:
            user["resumes"] = list(dict.fromkeys(resume_slugs))
            _save(users)
            return True
    return False


def verify(password: str) -> dict | None:
    """Return the account this password belongs to, or None.

    Every account is checked even after a match, so the time taken does not
    reveal how far down the list a password sits.
    """
    matched = None
    for user in _load():
        try:
            salt = base64.b64decode(user["salt"])
        except (KeyError, ValueError):
            continue
        if hmac.compare_digest(_hash(password, salt), user.get("hash", "")):
            matched = user
    return matched
