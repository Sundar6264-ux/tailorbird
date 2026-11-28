"""Encryption at rest for screening answers.

A Fernet key held on the server (FLOCKARA_DATA_KEY, or generated once into
.data_key with mode 0600, gitignored, and carried to a new server like
.session_secret; see docs/operations.md). The database alone, a backup or a
stolen copy of tailorbird.db therefore reveals no answer. Unlike the BYOK API
keys this key is not passphrase protected, because the server has to read
answers to show and reuse them.
"""

from __future__ import annotations

import os
import stat
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken

from app import settings

_KEY_FILE = settings.BASE_DIR / ".data_key"
_fernet: Fernet | None = None


def _load() -> Fernet:
    global _fernet
    if _fernet is None:
        env = os.environ.get("FLOCKARA_DATA_KEY", "").strip()
        if env:
            key = env.encode()
        elif _KEY_FILE.exists():
            key = _KEY_FILE.read_text().strip().encode()
        else:
            key = Fernet.generate_key()
            _KEY_FILE.write_text(key.decode())
            _KEY_FILE.chmod(stat.S_IRUSR | stat.S_IWUSR)
        _fernet = Fernet(key)
    return _fernet


def use_key_for_tests(key: bytes | None) -> None:
    global _fernet
    _fernet = Fernet(key) if key else None


def encrypt(text: str) -> str:
    return _load().encrypt((text or "").encode()).decode()


def decrypt(token: str) -> str:
    try:
        return _load().decrypt(token.encode()).decode()
    except InvalidToken:
        return ""
