"""URL and text safety helpers for data that comes from outside (emails, pasted text)."""

from __future__ import annotations

import re
from urllib.parse import urlsplit

_CONTROL = re.compile(r"[\x00-\x20\x7f]")
_MD_SPECIAL = re.compile(r"([\\`*_{}\[\]()<>#+!|~])")


def safe_http_url(value: str | None, max_len: int = 1000) -> str | None:
    """Return the URL if it is a plain http(s) link, else None.

    Rejects javascript:, data:, file: and anything with spaces/control characters, so an
    untrusted link can never be rendered as a clickable script.
    """
    if not value:
        return None
    value = value.strip()
    if len(value) > max_len or _CONTROL.search(value):
        return None
    try:
        parts = urlsplit(value)
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return None
    return value


def md_escape(text: str) -> str:
    """Escape Markdown so untrusted text cannot create links, images or formatting."""
    return _MD_SPECIAL.sub(r"\\\1", text or "")
