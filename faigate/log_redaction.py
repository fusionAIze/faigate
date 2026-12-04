"""Redact credentials from log output.

httpx logs full request URLs at INFO, and some upstreams (Gemini) carry the
API key in the query string. The filter rewrites those values before any
handler formats the record.
"""

from __future__ import annotations

import logging
import re

_SECRET_PARAMS = ("key", "api_key", "apikey", "access_token", "token", "auth", "authorization", "secret", "signature")
_QUERY_SECRET_RE = re.compile(
    r"(?i)([?&;\s](?:" + "|".join(_SECRET_PARAMS) + r")=)[^&\s\"'#]+",
)
REDACTED = "REDACTED"


def redact_secrets(text: str) -> str:
    """Replace credential query-parameter values in ``text`` with a marker."""
    return _QUERY_SECRET_RE.sub(lambda m: f"{m.group(1)}{REDACTED}", text)


class SecretRedactionFilter(logging.Filter):
    """Logging filter that scrubs credential query parameters from records."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:  # noqa: BLE001 - never break logging
            return True
        redacted = redact_secrets(message)
        if redacted != message:
            record.msg = redacted
            record.args = None
        return True


def install_secret_redaction() -> None:
    """Attach the filter to every root handler (idempotent)."""
    for handler in logging.getLogger().handlers:
        if not any(isinstance(f, SecretRedactionFilter) for f in handler.filters):
            handler.addFilter(SecretRedactionFilter())
