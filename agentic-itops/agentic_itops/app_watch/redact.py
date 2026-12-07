"""Scrub secrets and personal data before anything is stored or shown to a model."""
from __future__ import annotations

import re
from typing import Any

MAX_TEXT = 300
_RULES = (
    (re.compile(r"eyJ[\w-]{5,}\.[\w-]{5,}\.[\w-]+"), "<jwt>"),
    (re.compile(r"(?i)\bbearer\s+[\w\-.~+/]+=*"), "Bearer <token>"),
    (re.compile(r"(?i)\b([\w-]*(?:accountkey|sharedaccesskey|sharedaccesssignature|sig|password|passwd|pwd|"
                r"secret|token|apikey|api_key|key))\s*[=:]\s*[^;&\s\"',]+"), r"\1=<redacted>"),
    (re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+"), "<email>"),
    (re.compile(r"(?i)\b(?:[0-9a-f]{1,4}:){3,7}[0-9a-f]{1,4}\b"), "<ipv6>"),
    (re.compile(r"\b(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.\d{1,3}\b"), r"\1.\2.\3.x"),
    (re.compile(r"(https?://[^\s?\"']+)\?[^\s\"']*"), r"\1?<query>"),
)


def text(value: str, limit: int = MAX_TEXT) -> str:
    for pattern, replacement in _RULES:
        value = pattern.sub(replacement, value)
    return value if len(value) <= limit else value[:limit] + "…"


def scrub(value: Any, limit: int = MAX_TEXT) -> Any:
    if isinstance(value, str):
        return text(value, limit)
    if isinstance(value, dict):
        return {str(k): scrub(v, limit) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [scrub(v, limit) for v in value]
    return value
