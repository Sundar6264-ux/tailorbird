"""Shared helpers for adapters. Everything from a provider is untrusted: text is
reduced to plain single lines, counts and lengths are capped, and nothing is ever
treated as HTML or as an instruction."""

from __future__ import annotations

import base64
import re

from app.ats.model import FieldType, FormDefinition
from app.workspace import snapshots

MAX_FIELDS = 200
MAX_OPTIONS = 300
TOKEN = re.compile(r"^[A-Za-z0-9_\-]{1,80}$")
NUMERIC_ID = re.compile(r"^\d{1,20}$")
UUID = re.compile(r"^[0-9a-fA-F\-]{8,64}$")
EMAIL = re.compile(r"^[^@\s]{1,64}@[^@\s]+\.[^@\s]{2,}$")
MAX_TEXT = 10_000


def clean(value, limit: int = 300) -> str:
    # 0 and False are real provider values (an option "No" is often value 0); only None is empty.
    return snapshots.clean_line("" if value is None else str(value), limit)


def clean_block(value, limit: int = 2000) -> str:
    return snapshots.to_plain_text(str(value or ""))[:limit]


def basic_auth(api_key: str) -> str:
    return "Basic " + base64.b64encode(f"{api_key}:".encode()).decode()


def validate_common(form: FormDefinition, values: dict, resume: dict | None) -> list[str]:
    """Checks every provider shares. Returns human readable problems (empty is fine)."""
    problems = []
    for f in form.fields:
        v = values.get(f.id)
        present = v not in (None, "", [], False) if f.type != FieldType.CONSENT else bool(v)
        if f.type == FieldType.FILE:
            present = bool(resume) if f.id == "resume" else bool(v)
        if f.required and not present:
            problems.append(f"{f.label} is required.")
            continue
        if not present:
            continue
        if f.type == FieldType.EMAIL and not EMAIL.match(str(v)):
            problems.append(f"{f.label} is not a valid email address.")
        if f.type in (FieldType.SINGLE_SELECT, FieldType.VOLUNTARY_DEMOGRAPHIC) and f.options:
            if str(v) not in {str(o[1]) for o in f.options}:
                problems.append(f"{f.label} has a value the employer does not offer.")
        if f.type == FieldType.MULTI_SELECT and f.options:
            allowed = {str(o[1]) for o in f.options}
            if any(str(x) not in allowed for x in (v if isinstance(v, list) else [v])):
                problems.append(f"{f.label} has a value the employer does not offer.")
        if isinstance(v, str) and len(v) > MAX_TEXT:
            problems.append(f"{f.label} is too long.")
    return problems
