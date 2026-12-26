"""Native asyncio client for the Catalog API."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from typing import Any, Self

import httpx

from ab.api.async_endpoints import (
    AsyncCatalogEndpoint,
    AsyncLotsEndpoint,
    AsyncPlatformsEndpoint,
    AsyncSellersEndpoint,
)
from ab.api.route import Route
from ab.auth.base import Token, TokenStorage
from ab.auth.claims import BearerClaims, resolve_partner_id
from ab.auth.memory import MemoryTokenStorage
from ab.config import ABConnectSettings, load_settings
from ab.exceptions import AmbiguousMutationError, AuthenticationError, RequestError
from ab.http import _TOKEN_EXPIRY_BUFFER, HttpClient
from ab.retry import AMBIGUOUS_STATUS_CODES, RETRYABLE_STATUS_CODES, SAFE_METHODS, can_retry, retry_delay
from ab.telemetry import ResponseHook, emit_response


class AsyncABConnectAPI:
    """Share one client across tasks on one event loop, per operator.

    Use as an async context manager or call :meth:`aclose` explicitly.
    Tokens are kept in memory unless a storage implementation is supplied.
    """

    def __init__(
        self,
        *,
        env: str | None = None,
        env_file: str | None = None,
        settings: ABConnectSettings | None = None,
        token_storage: TokenStorage | None = None,
        allow_password_fallback: bool = True,
        partner_id: int | None = None,
        extra_headers: dict[str, str] | Callable[[], dict[str, str]] | None = None,
        on_response: ResponseHook | None = None,
    ) -> None:
        if settings is not None and (env is not None or env_file is not None):
            raise ValueError("Pass either settings= or env=/env_file=, not both.")
        self._settings = settings or load_settings(
            env=env, env_file=env_file, require_credentials=token_storage is None
        )
        self.partner_id = self._settings.partner_id if partner_id is None else int(partner_id)
        self._storage = token_storage if token_storage is not None else MemoryTokenStorage()
        self._allow_password_fallback = allow_password_fallback
        self._lock = asyncio.Lock()
        self._extra_headers = extra_headers
        self._on_response = on_response
        pool_size = self._settings.pool_maxsize
        self._session = httpx.AsyncClient(
            http2=True,
            timeout=self._settings.timeout,
            limits=httpx.Limits(max_connections=pool_size, max_keepalive_connections=pool_size),
        )
        self.catalog = AsyncCatalogEndpoint(self)
        self.lots = AsyncLotsEndpoint(self)
        self.sellers = AsyncSellersEndpoint(self)
        self.platforms = AsyncPlatformsEndpoint(self)

    async def __aenter__(self) -> Self:
        await self._session.__aenter__()
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self._session.__aexit__(*exc)

    async def aclose(self) -> None:
        """Close pooled connections."""
        await self._session.aclose()

    async def _storage_call(self, operation: Callable[..., Any], *args: Any) -> Any:
        # External storage may perform blocking filesystem or database I/O.
        if type(self._storage) is MemoryTokenStorage:
            return operation(*args)
        return await asyncio.to_thread(operation, *args)

    async def _grant(self, **fields: str) -> Token:
        settings = self._settings
        try:
            response = await self._session.post(
                settings.identity_url,
                data=dict(fields, client_id=settings.client_id, client_secret=settings.client_secret),
            )
            response.raise_for_status()
            payload = response.json()
            token = Token(
                access_token=payload["access_token"],
                refresh_token=payload.get("refresh_token"),
                expires_at=time.time() + payload.get("expires_in", 3600) - _TOKEN_EXPIRY_BUFFER,
                token_type=payload.get("token_type", "Bearer"),
            )
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
            raise AuthenticationError("Identity token grant failed") from exc
        await self._storage_call(self._storage.save_token, token)
        return token

    async def _ensure_token(self, *, force: bool = False) -> Token:
        async with self._lock:
            token = await self._storage_call(self._storage.get_token)
            if not force and token and not token.expired:
                return token
            if token and token.refresh_token:
                try:
                    return await self._grant(grant_type="refresh_token", refresh_token=token.refresh_token)
                except AuthenticationError:
                    if not self._allow_password_fallback:
                        await self._storage_call(self._storage.clear_token)
                        raise
            if not self._allow_password_fallback:
                if token is not None:
                    await self._storage_call(self._storage.clear_token)
                raise AuthenticationError("No valid ABConnect token is available for this session")
            return await self._password_grant(self._settings.username, self._settings.password)

    async def _password_grant(self, username: str, password: str) -> Token:
        if not username or not password:
            raise AuthenticationError("Password grant requires username and password")
        return await self._grant(
            grant_type="password", username=username, password=password, scope=self._settings.oauth_scopes
        )

    async def login(self, username: str, password: str) -> Token:
        """Authenticate with caller-supplied credentials."""
        async with self._lock:
            return await self._password_grant(username, password)

    async def refresh_token(self) -> Token:
        """Force a token exchange."""
        return await self._ensure_token(force=True)

    async def resolve_partner_id(self) -> int:
        """Resolve the partner for Catalog calls such as lot item data."""
        token = await self._ensure_token()
        return resolve_partner_id(self.partner_id, BearerClaims.from_token(token.access_token))

    async def _request(self, route: Route, *, idempotent: bool | None = None, **kwargs: Any) -> Any:
        settings = self._settings
        method = route.method
        url = settings.catalog_base_url + route.path
        retry = can_retry(method, idempotent, settings.retry_non_idempotent)
        mutation = method not in SAFE_METHODS
        token = await self._ensure_token()
        headers = {"Authorization": f"Bearer {token.access_token}"}
        extra = self._extra_headers
        if extra is not None:
            headers.update(extra() if callable(extra) else extra)

        for attempt in range(1, settings.max_attempts + 1):
            started = time.perf_counter()
            exhausted = retry and attempt == settings.max_attempts
            try:
                response = await self._session.request(method, url, headers=headers, **kwargs)
            except httpx.RequestError as exc:
                emit_response(self._on_response, method, route.template, 0, started, attempt, exhausted)
                if retry and not exhausted:
                    await asyncio.sleep(retry_delay(attempt))
                    continue
                before_send = isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout))
                if mutation and not before_send:
                    raise AmbiguousMutationError(method, route.path) from exc
                raise RequestError(0, str(exc)) from exc

            status = response.status_code
            transient = status in RETRYABLE_STATUS_CODES
            emit_response(self._on_response, method, route.template, status, started, attempt, transient and exhausted)
            if transient and retry and not exhausted:
                retry_after = response.headers.get("Retry-After") if status in (429, 503) else None
                await asyncio.sleep(retry_delay(attempt, retry_after))
                continue
            if mutation and status in AMBIGUOUS_STATUS_CODES:
                raise AmbiguousMutationError(method, route.path, status)
            return HttpClient._handle_response(response)
        raise RequestError(0, "No request attempts configured")
