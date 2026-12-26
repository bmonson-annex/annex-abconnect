"""Credential-free metadata for individual API request attempts."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class RequestTelemetry:
    """One HTTP attempt, with status 0 when no response was received."""

    method: str
    route_template: str
    status_code: int
    duration_ms: float
    attempt: int
    retries_exhausted: bool


ResponseHook = Callable[[RequestTelemetry], None]


def emit_response(
    on_response: ResponseHook | None,
    method: str,
    route_template: str,
    status_code: int,
    started: float,
    attempt: int,
    retries_exhausted: bool,
) -> None:
    """Notify an observer without allowing its failure to change request behavior."""
    if on_response is None:
        return
    event = RequestTelemetry(
        method.upper(),
        route_template.partition("?")[0].partition("#")[0],
        status_code,
        (time.perf_counter() - started) * 1000,
        attempt,
        retries_exhausted,
    )
    try:
        on_response(event)
    except Exception:
        # Observer exceptions can contain private context. Omit their messages.
        logger.warning("Ignoring exception from on_response hook")
