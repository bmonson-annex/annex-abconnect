"""Unified HTTP client for all ABConnect API surfaces.

Wraps :class:`requests.Session` with connection pooling, Bearer JWT
injection, timeout enforcement, and retry with exponential backoff for
transient errors on safe methods (429, 502, 503, 504).
"""

from __future__ import annotations

import logging
import time
from threading import RLock
from typing import Any, Callable, Dict, Mapping, Optional, Union
from urllib.parse import urlsplit

import requests

from ab.auth.base import Token, TokenStorage
from ab.auth.claims import BearerClaims, resolve_partner_id
from ab.config import ABConnectSettings
from ab.exceptions import (
    AmbiguousMutationError,
    AuthenticationError,
    JobModifiedConflictError,
    RequestError,
)
from ab.retry import AMBIGUOUS_STATUS_CODES, RETRYABLE_STATUS_CODES, SAFE_METHODS, can_retry, retry_delay
from ab.telemetry import ResponseHook, emit_response

logger = logging.getLogger(__name__)

_TOKEN_EXPIRY_BUFFER = 300  # seconds


class HttpClient:
    """Low-level HTTP transport shared by all endpoint classes.

    A single :class:`HttpClient` is created per API surface (ACPortal,
    Catalog, ABC) and owns a :class:`requests.Session` for connection
    pooling.
    """

    def __init__(
        self,
        base_url: str,
        settings: ABConnectSettings,
        token_storage: TokenStorage,
        *,
        on_response: ResponseHook | None = None,
        auth_lock: RLock | None = None,
        allow_password_fallback: bool = True,
        extra_headers: Optional[Union[Dict[str, str], Callable[[], Dict[str, str]]]] = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._settings = settings
        self._token_storage = token_storage
        self._auth_lock = auth_lock if auth_lock is not None else RLock()
        self._session = requests.Session()
        for prefix in ("https://", "http://"):
            self._session.mount(
                prefix,
                requests.adapters.HTTPAdapter(
                    pool_connections=settings.pool_connections, pool_maxsize=settings.pool_maxsize,
                ),
            )
        self._allow_password_fallback = allow_password_fallback
        self._on_response = on_response
        self._extra_headers = extra_headers
        self._claims_cache: Optional[tuple[str, BearerClaims]] = None

    @property
    def telemetry_enabled(self) -> bool:
        """Whether to forward endpoint route templates to the observer."""
        return self._on_response is not None

    @property
    def environment(self) -> str:
        """The environment this client targets (``"staging"`` or ``"production"``)."""
        return self._settings.environment

    # ------------------------------------------------------------------
    # Authentication
    # ------------------------------------------------------------------

    def _ensure_token(self) -> Token:
        """Return a valid access token, authenticating or refreshing as needed."""
        # Read storage *after* acquiring the shared lock. Even a read may
        # require serialization (e.g. a custom database-backed store).
        with self._auth_lock:
            token = self._token_storage.get_token()
            if token and not token.expired:
                return token
            return self._renew(token)

    def refresh(self) -> Token:
        """Force a new token even if the stored one is still valid."""
        with self._auth_lock:
            return self._renew(self._token_storage.get_token())

    def _renew(self, token: Token | None) -> Token:
        """Rotate credentials while holding the shared auth lock."""
        if token and token.refresh_token:
            refreshed = self._refresh_token(token.refresh_token)
            if refreshed:
                return refreshed
        if not self._allow_password_fallback:
            if token is not None:
                self._token_storage.clear_token()
            raise AuthenticationError("No valid ABConnect token is available for this session")
        return self._password_grant()

    def _password_grant(self) -> Token:
        return self._password_grant_with(
            username=self._settings.username,
            password=self._settings.password,
        )

    def _password_grant_with(self, *, username: str, password: str) -> Token:
        """Password grant using caller-supplied credentials."""
        with self._auth_lock:
            if not username or not password:
                raise AuthenticationError("Password grant requires username and password")
            scope = self._settings.oauth_scopes
            data = {
                "grant_type": "password",
                "username": username,
                "password": password,
                "client_id": self._settings.client_id,
                "client_secret": self._settings.client_secret,
                "scope": scope,
            }
            resp = requests.post(self._settings.identity_url, data=data, timeout=self._settings.timeout)
            if not resp.ok:
                raise AuthenticationError(self._login_failure_message(username, resp, scope))
            return self._store_token(resp.json())

    def _login_failure_message(self, username: str, resp: "requests.Response", scope: str) -> str:
        """Explain a failed grant, spelling out scope rejections.

        The server rejects the *whole* grant with a bare ``invalid_scope`` when
        any single requested scope is not provisioned for the client, without
        saying which one -- so name the set that was asked for and where to
        change it.
        """
        base = f"Login failed for {username}: {resp.status_code} {resp.text}"
        try:
            error = resp.json().get("error")
        except ValueError:
            error = None
        if error != "invalid_scope":
            return base
        return (
            f"{base}\nRequested scopes: {scope!r}. The server rejects the entire "
            "grant when any one scope is not provisioned for client "
            f"{self._settings.client_id!r} on {self._settings.environment}. Set "
            "ABCONNECT_SCOPES (or ABConnectSettings.scopes) to the subset your "
            "client allows."
        )

    def _refresh_token(self, refresh_token: str) -> Optional[Token]:
        """Exchange a refresh token for a fresh access token.

        Deliberately sends **no** ``scope``: the refresh token already carries
        the scopes granted to it, and the server replays them in full (verified
        against staging on 2026-08-23). Passing a scope here could only narrow
        the result, and passing a *wider* set than was originally granted is an
        error.

        One consequence: changing :attr:`~ab.config.ABConnectSettings.scopes`
        takes effect at the next password grant, not the next refresh. Clear the
        stored token to apply a scope change immediately.
        """
        data = {
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": self._settings.client_id,
            "client_secret": self._settings.client_secret,
        }
        try:
            resp = requests.post(self._settings.identity_url, data=data, timeout=self._settings.timeout)
            if resp.ok:
                return self._store_token(resp.json())
        except Exception:
            logger.info("Refresh token failed")
        return None

    def _store_token(self, payload: dict) -> Token:
        token = Token(
            access_token=payload["access_token"],
            refresh_token=payload.get("refresh_token"),
            expires_at=time.time() + payload.get("expires_in", 3600) - _TOKEN_EXPIRY_BUFFER,
            token_type=payload.get("token_type", "Bearer"),
        )
        self._token_storage.save_token(token)
        return token

    def resolve_partner_id(self) -> int:
        """The partner this client acts for, from the bearer token or from configuration.

        - A token that names partners (a partner login): the configured
          ``partner_id`` when it is one of them, otherwise the token's single
          partner. A configured partner the token does not carry is an error --
          the server would act for the token's partner, not the configured one.
        - A token that names none (a corporate login, or a token issued without
          the ``catalog`` scope): the configured ``partner_id`` is required.

        Raises:
            ConfigurationError: No partner can be determined, or the configured
                partner contradicts the token.
        """
        return resolve_partner_id(self._settings.partner_id, self.bearer_claims())

    def bearer_claims(self) -> Optional[BearerClaims]:
        """Return the claims carried by the bearer this client would send.

        Obtains a token exactly the way :meth:`request` does — so calling this
        before a request only moves the grant a few milliseconds earlier — and
        decodes it. The result is cached against the access token itself, so a
        refresh or a re-login invalidates it without any extra bookkeeping.

        Returns ``None`` when no token can be obtained (an ``anonymous``
        client, or storage with nothing in it and no password fallback).
        Callers must read that as *unknown*, not as any particular role.
        """
        with self._auth_lock:
            try:
                token = self._ensure_token()
            except AuthenticationError:
                return None
            if self._claims_cache is not None and self._claims_cache[0] == token.access_token:
                return self._claims_cache[1]
            claims = BearerClaims.from_token(token.access_token)
            self._claims_cache = (token.access_token, claims)
            return claims

    # ------------------------------------------------------------------
    # Request helpers
    # ------------------------------------------------------------------

    def request(
        self,
        method: str,
        path: str,
        *,
        params: Optional[Dict[str, Any]] = None,
        json: Any = None,
        data: Any = None,
        files: Optional[Mapping[str, Any]] = None,
        headers: Optional[Dict[str, str]] = None,
        raw: bool = False,
        auth_optional: bool = False,
        text_ok: bool = False,
        route_template: str = "<untemplated>",
        idempotent: bool | None = None,
    ) -> Any:
        """Send an HTTP request with auth, timeout, and retry logic.

        Only GET, HEAD and OPTIONS are automatically retried by default.
        Set *idempotent* to override the retry policy for this call. Only
        opt in if the operation is safe to repeat with a replayable body.

        When *auth_optional* is ``True`` and no token can be obtained, the
        request proceeds **without** an ``Authorization`` header (endpoints
        that accept body-level credentials such as an autoprice AccessKey).
        A token is still attached whenever one is available.

        Returns parsed JSON, raw bytes, ``None`` (for 204), or the raw
        :class:`requests.Response` when *raw* is ``True``.

        When *text_ok* is ``True`` a successful body that is not JSON is
        returned as text instead of raising. Routes whose response model is
        ``str`` set it: some answer ``200 text/plain`` with a bare message
        such as ``Saved successfully.``.
        """
        if auth_optional:
            try:
                token = self._ensure_token()
            except AuthenticationError:
                token = None
        else:
            token = self._ensure_token()
        url = f"{self._base_url}{path}"

        req_headers: Dict[str, str] = {}
        if token is not None:
            req_headers["Authorization"] = f"Bearer {token.access_token}"
        if self._extra_headers is not None:
            client_headers = (
                self._extra_headers() if callable(self._extra_headers) else self._extra_headers
            )
            req_headers.update(client_headers or {})
        if headers:
            req_headers.update(headers)

        method = method.upper()
        mutation = method not in SAFE_METHODS
        retryable = can_retry(method, idempotent, self._settings.retry_non_idempotent)
        for attempt in range(1, self._settings.max_attempts + 1):
            logger.debug("%s %s (attempt %d)", method, url, attempt)

            started = time.perf_counter()
            exhausted = retryable and attempt == self._settings.max_attempts
            try:
                resp = self._session.request(
                    method=method,
                    url=url,
                    headers=req_headers,
                    params=params,
                    json=json,
                    data=data,
                    files=files,
                    timeout=self._settings.timeout,
                    # requests can silently replay a body on 307/308.
                    allow_redirects=not mutation,
                )
            except requests.RequestException as exc:
                emit_response(self._on_response, method, route_template, 0, started, attempt, exhausted)
                if retryable and not exhausted:
                    self._backoff(attempt)
                    continue
                # ConnectTimeout precedes transmission. A generic connection
                # failure can equally indicate that the response was lost.
                if mutation and not isinstance(exc, requests.ConnectTimeout) and isinstance(
                    exc, (requests.Timeout, requests.ConnectionError, requests.exceptions.ChunkedEncodingError)
                ):
                    raise AmbiguousMutationError(method, path) from exc
                raise RequestError(0, str(exc)) from exc

            transient = resp.status_code in RETRYABLE_STATUS_CODES
            emit_response(
                self._on_response, method, route_template, resp.status_code, started, attempt, transient and exhausted,
            )
            if retryable and transient and not exhausted:
                retry_after = resp.headers.get("Retry-After") if resp.status_code in (429, 503) else None
                self._backoff(attempt, retry_after)
                continue

            if mutation and resp.status_code in AMBIGUOUS_STATUS_CODES:
                raise AmbiguousMutationError(method, path, resp.status_code)

            if raw:
                return resp

            return self._handle_response(resp, text_ok=text_ok)

        # Should not reach here, but just in case
        raise RequestError(0, f"Request failed after {self._settings.max_attempts} attempts")

    @staticmethod
    def _backoff(attempt: int, retry_after: str | None = None) -> None:
        delay = retry_delay(attempt, retry_after)
        logger.info("Retrying in %.3fs…", delay)
        time.sleep(delay)

    @staticmethod
    def _handle_response(resp: requests.Response, *, text_ok: bool = False) -> Any:
        if resp.status_code == 204:
            return None

        if not (200 <= resp.status_code < 300):
            error_info = None
            try:
                error_info = resp.json()
                message = error_info.get("message", resp.text)
            except Exception:
                message = resp.text
            if (
                resp.status_code == 400
                and isinstance(error_info, dict)
                and (error_info.get("refreshRequired") is True or error_info.get("forceUpdateRequired") is True)
            ):
                raise JobModifiedConflictError(
                    resp.status_code,
                    message,
                    modified_by=error_info.get("modifiedBy"),
                    modified_by_system=error_info.get("modifiedBySystem"),
                    refresh_required=error_info.get("refreshRequired") is True,
                    force_update_required=error_info.get("forceUpdateRequired") is True,
                )
            if not (message or "").strip():
                # Some server failures (an unhandled 500, for one) carry no body.
                # Name the call so the error is not just "HTTP 500: ".
                method = getattr(resp.request, "method", None) or "request"
                path = urlsplit(str(getattr(resp, "url", "") or "")).path
                message = f"empty response body from {method} {path}".rstrip()
            raise RequestError(resp.status_code, message)

        content_type = resp.headers.get("Content-Type", "").lower()
        binary_types = ("application/pdf", "application/octet-stream", "image/", "application/zip")
        if any(bt in content_type for bt in binary_types):
            return resp.content

        # A 2xx with an empty body (common for DELETE and replace-all save
        # endpoints that return 200 + no content) is success, not a JSON error.
        if not resp.content or not resp.text.strip():
            return None

        try:
            return resp.json()
        except Exception:
            if text_ok:
                return resp.text
            raise RequestError(resp.status_code, "Response was not valid JSON")
