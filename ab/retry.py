"""Retry policy shared by the blocking and async transports."""

from __future__ import annotations

import random
import time
from datetime import timezone
from email.utils import parsedate_to_datetime

SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
AMBIGUOUS_STATUS_CODES = frozenset({502, 503, 504})
RETRYABLE_STATUS_CODES = AMBIGUOUS_STATUS_CODES | {429}


def can_retry(method: str, idempotent: bool | None, retry_non_idempotent: bool) -> bool:
    """An explicit per-call decision takes priority over the client default."""
    if idempotent is not None:
        return idempotent
    return method.upper() in SAFE_METHODS or retry_non_idempotent


def retry_delay(attempt: int, retry_after: str | None = None) -> float:
    """Honor a server delay or HTTP date, falling back to full jitter."""
    if isinstance(retry_after, str):
        value = retry_after.strip()
        try:
            if value.isascii() and value.isdigit():
                return float(int(value))
            date = parsedate_to_datetime(value)
            if date.tzinfo is None:
                date = date.replace(tzinfo=timezone.utc)
            return max(0.0, date.timestamp() - time.time())
        except (TypeError, ValueError, OverflowError, OSError):
            pass
    return random.uniform(0, min(2 ** min(attempt, 5), 30))
