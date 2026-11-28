"""Save/load named master resumes (and, optionally, an API key per identity)
under RESUMES_DIR, one file per person.

Resumes: the prompt itself tolerates any shape (claude_service dumps the JSON in
as context), but two downstream checks read specific keys, so check_master_resume()
validates those before a run starts rather than letting it fail mid-batch. See
resume.json for the reference shape.

API keys: stored in plaintext at <slug>.key with permissions restricted to
the owning OS user (chmod 600). This is a real exposure — anyone with
filesystem or backup access to this machine can read them — accepted here
because persistence was explicitly requested over the safer session-only
default.
"""

import base64
import json
import os
import re
import stat
from pathlib import Path

from config import RESUMES_DIR


def slugify(name: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9]+", "-", name.strip()).strip("-").lower()
    return slug or "resume"


def check_master_resume(resume_json) -> tuple[list[str], list[str]]:
    """Validate a master resume's shape. Returns (errors, warnings).

    Errors mean a run would fail or silently produce something wrong, so the
    caller should refuse to start. Warnings mean it will work but produce a
    weaker resume.

    The important one is `experience[].company`. The anti-fabrication check
    compares employer names in the tailored output against this key — if a
    resume uses "employer" or "organization" instead, the master contributes
    ZERO known employers, every real company reads as invented, and every job in
    the batch dies with a confusing "contains employer(s) not present in the
    master resume" error after the tailoring has already been paid for. Catching
    that here costs nothing; catching it mid-batch costs the whole run.
    """
    errors: list[str] = []
    warnings: list[str] = []

    if not isinstance(resume_json, dict):
        return ["Resume JSON must be a top-level object, not a list or string."], []

    contact = resume_json.get("contact")
    if not isinstance(contact, dict) or not (contact.get("name") or "").strip():
        errors.append("Missing contact.name — needed for the resume heading and PDF filename.")
    elif not ((contact.get("email") or "").strip() or (contact.get("phone") or "").strip()):
        errors.append("Missing both contact.email and contact.phone — a recruiter can't reply.")
    if isinstance(contact, dict) and not (contact.get("location") or "").strip():
        warnings.append(
            "contact.location is empty. Many ATS and most recruiters filter on "
            "location; leaving it blank can drop you from search results."
        )

    experience = resume_json.get("experience")
    if not isinstance(experience, list) or not experience:
        errors.append("Missing or empty `experience` array.")
    else:
        for i, entry in enumerate(experience):
            if not isinstance(entry, dict):
                errors.append(f"experience[{i}] is not an object.")
                continue
            for key in ("company", "title"):
                if not (entry.get(key) or "").strip():
                    errors.append(f"experience[{i}] is missing `{key}`.")
            if not entry.get("bullets"):
                warnings.append(f"experience[{i}] has no bullets — nothing to tailor from.")

    for i, cert in enumerate(resume_json.get("certifications") or []):
        if not isinstance(cert, dict) or not (cert.get("name") or "").strip():
            errors.append(f"certifications[{i}] is missing `name`.")

    if not resume_json.get("skills"):
        warnings.append("No `skills` section — the strongest source of ATS keywords.")
    if not resume_json.get("education"):
        warnings.append("No `education` section.")

    return errors, warnings


def list_saved_resumes() -> list[str]:
    return sorted(f.stem for f in RESUMES_DIR.glob("*.json"))


def load_resume(name: str) -> dict:
    with open(RESUMES_DIR / f"{slugify(name)}.json") as f:
        return json.load(f)


def save_resume(name: str, resume_json: dict) -> Path:
    path = RESUMES_DIR / f"{slugify(name)}.json"
    with open(path, "w") as f:
        json.dump(resume_json, f, indent=2)
    return path


# Saved keys are encrypted with a passphrase their owner chooses. Before this,
# they sat in plaintext and were loaded by whoever selected that resume — and
# since the resume list is shared, that meant anyone using the app could spend
# anyone else's credits. A passphrase makes the key unusable without it, which
# is enforced by the cipher rather than by the UI hiding a field.
#
# scrypt over a plain hash: it is deliberately slow and memory-hard, so guessing
# a short passphrase offline stays expensive. Parameters are stored beside the
# ciphertext so they can be raised later without stranding existing files.
_SCRYPT_N = 2 ** 15
_SCRYPT_R = 8
_SCRYPT_P = 1


def _key_path(name: str) -> Path:
    """Legacy plaintext key. Still read, never written — see save_api_key."""
    return RESUMES_DIR / f"{slugify(name)}.key"


def _locked_key_path(name: str) -> Path:
    return RESUMES_DIR / f"{slugify(name)}.key.enc"


def _derive(passphrase: str, salt: bytes) -> bytes:
    from cryptography.fernet import Fernet
    from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

    raw = Scrypt(salt=salt, length=32, n=_SCRYPT_N, r=_SCRYPT_R, p=_SCRYPT_P).derive(
        passphrase.encode()
    )
    return base64.urlsafe_b64encode(raw)


def api_key_status(name: str | None) -> str:
    """One of "none", "locked" (passphrase-protected) or "plain" (legacy).

    Callers branch on this instead of on file existence, so the plaintext
    leftovers from before encryption keep working while being reported as what
    they are: unprotected.
    """
    if not name:
        return "none"
    if _locked_key_path(name).exists():
        return "locked"
    if _key_path(name).exists():
        return "plain"
    return "none"


def load_api_key(name: str, passphrase: str | None = None) -> str | None:
    """Return the saved key, or None.

    A locked key needs the right passphrase; a wrong one returns None rather
    than raising, because the only caller is a login-shaped form where "that
    didn't work" is the whole message. Legacy plaintext keys load without one.
    """
    if not name:
        return None

    locked = _locked_key_path(name)
    if locked.exists():
        if not passphrase:
            return None
        from cryptography.fernet import Fernet, InvalidToken

        blob = json.loads(locked.read_text())
        try:
            token = Fernet(_derive(passphrase, base64.b64decode(blob["salt"])))
            return token.decrypt(base64.b64decode(blob["ciphertext"])).decode()
        except (InvalidToken, KeyError, ValueError):
            return None

    path = _key_path(name)
    return path.read_text().strip() if path.exists() else None


def forget_api_key(name: str) -> bool:
    """Delete a saved key, locked or plaintext. True if there was one.

    The counterpart to save_api_key: a key that can be stored and not removed
    is one people stop storing at all.
    """
    removed = False
    for path in (_locked_key_path(name), _key_path(name)):
        if path.exists():
            path.unlink()
            removed = True
    return removed


def save_api_key(name: str, api_key: str, passphrase: str) -> Path:
    """Encrypt a key under a passphrase and store it.

    The passphrase is never written anywhere — not even hashed. Losing it means
    re-pasting the key, which is the correct trade: a recoverable passphrase is
    one the server could use on your behalf, and the whole point is that it
    cannot.
    """
    if not passphrase:
        raise ValueError("A passphrase is required to save an API key.")

    from cryptography.fernet import Fernet

    salt = os.urandom(16)
    ciphertext = Fernet(_derive(passphrase, salt)).encrypt(api_key.strip().encode())
    path = _locked_key_path(name)
    path.write_text(
        json.dumps(
            {
                "salt": base64.b64encode(salt).decode(),
                "ciphertext": base64.b64encode(ciphertext).decode(),
                "scrypt": {"n": _SCRYPT_N, "r": _SCRYPT_R, "p": _SCRYPT_P},
            }
        )
    )
    os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)  # 600 — owner read/write only

    # Drop any plaintext predecessor, or the unprotected copy would keep working
    # and the passphrase would be theatre.
    _key_path(name).unlink(missing_ok=True)
    return path


