"""Wire-level failure and concurrency tests without upstream traffic."""

from concurrent.futures import ThreadPoolExecutor
from email.utils import formatdate
from io import BytesIO
from pathlib import Path
from threading import Barrier
from time import time
from unittest.mock import Mock, patch

import pytest
import requests
from urllib3 import HTTPResponse
from urllib3.connectionpool import HTTPSConnectionPool

from ab import ABConnectAPI, AmbiguousMutationError, AuthenticationError, RequestError
from ab.auth.base import Token
from ab.auth.memory import MemoryTokenStorage
from ab.config import ABConnectSettings
from ab.retry import retry_delay


def _api(**settings):
    return ABConnectAPI(
        settings=ABConnectSettings.explicit(
            environment="staging", username="u", password="p", client_id="c", client_secret="s", **settings
        ),
        token_storage=MemoryTokenStorage(Token("old", "refresh", time() + 3600)),
        allow_password_fallback=False,
    )


def _response(code, retry_after=None):
    response = requests.Response()
    response.status_code = code
    response._content = b""
    if retry_after is not None:
        response.headers["Retry-After"] = retry_after
    return response


@pytest.mark.parametrize("failure", [requests.ReadTimeout(), requests.ConnectionError(), 502, 503, 504])
@pytest.mark.parametrize(
    "endpoint,method,path",
    [("create_client_item_data", "POST", "/Lot/7/ClientItemData"), ("update", "PUT", "/Lot/7")],
)
def test_lot_write_is_never_replayed(endpoint, method, path, failure):
    api = _api()
    outcome = _response(failure) if isinstance(failure, int) else failure
    with patch.object(api._catalog._session, "request", side_effect=[outcome]) as send:
        with pytest.raises(AmbiguousMutationError) as raised:
            getattr(api.lots, endpoint)(7, data={})
    send.assert_called_once()
    assert send.call_args.kwargs["allow_redirects"] is False
    error = raised.value
    assert isinstance(error, RequestError)
    assert error.may_have_committed
    assert (error.method, error.path) == (method, path)
    assert error.status_code == (failure if isinstance(failure, int) else 0)


@pytest.mark.parametrize("status,header,delay", [(429, "1", 1), (503, "4", 4), (502, None, 0.7), (504, None, 0.7)])
def test_catalog_get_honors_server_or_jitter(status, header, delay):
    api = _api()
    success = _response(200)
    success._content = (Path(__file__).parents[1] / "fixtures" / "CatalogWithLotsDto.json").read_bytes()
    with (
        patch.object(api._catalog._session, "request", side_effect=[_response(status, header), success]) as send,
        patch("ab.http.time.sleep") as sleep,
        patch("ab.retry.random.uniform", return_value=0.7),
    ):
        assert api.catalog.get(1).id == 1
    assert send.call_count == 2
    sleep.assert_called_once_with(delay)


def test_retry_dates_and_invalid_headers():
    with patch("ab.retry.time.time", return_value=10000):
        assert retry_delay(1, formatdate(10012, usegmt=True)) == 12
        assert retry_delay(1, formatdate(9999, usegmt=True)) == 0
    with patch("ab.retry.random.uniform") as jitter:
        retry_delay(1, "not a date")
        jitter.assert_called_once_with(0, 2)
        retry_delay(8)
        jitter.assert_called_with(0, 30)


@pytest.mark.parametrize("method", ["POST", "DELETE", "PUT", "PATCH"])
def test_explicit_retry_decisions(method):
    for setting, override in [(False, True), (True, None), (True, False), (False, None)]:
        client = _api(retry_non_idempotent=setting)._catalog
        with (
            patch.object(client._session, "request", side_effect=[_response(429), _response(204)]) as send,
            patch("ab.http.time.sleep"),
        ):
            if override is True or (override is None and setting):
                assert client.request(method, "/test", idempotent=override) is None
                assert send.call_count == 2
            else:
                with pytest.raises(RequestError) as raised:
                    client.request(method, "/test", idempotent=override)
                assert not isinstance(raised.value, AmbiguousMutationError)
                send.assert_called_once()


def test_concurrent_expiry_rotates_once_and_reuses_connections():
    api = _api()
    api._catalog._session.trust_env = False
    barrier = Barrier(16, timeout=15)
    observed = []

    def respond(pool, conn, method, url, **kwargs):
        # Exercise real requests and urllib3 pooling, replacing only the wire.
        observed.append((conn, kwargs["headers"]["Authorization"]))
        response = HTTPResponse(status=204, body=BytesIO(), preload_content=False, pool=pool, connection=conn)
        response.release_conn()
        return response

    def worker(index):
        for call in range(50):
            if call == 25:
                barrier.wait()
                if index == 0:
                    api._token_storage.save_token(Token("old", "refresh", 0))
                barrier.wait()
            api._catalog.request("GET", "/test")

    grant = Mock(ok=True)
    grant.json.return_value = {"access_token": "new", "expires_in": 3600}
    with (
        patch("ab.http.requests.post", return_value=grant) as post,
        patch.object(HTTPSConnectionPool, "_make_request", respond),
        ThreadPoolExecutor(max_workers=16) as executor,
    ):
        list(executor.map(worker, range(16)))
    post.assert_called_once()
    assert post.call_args.kwargs["data"]["grant_type"] == "refresh_token"
    assert [header for _, header in observed] == ["Bearer old"] * 400 + ["Bearer new"] * 400
    assert len({conn for conn, _ in observed}) <= 16


def test_delegated_refresh_failure_clears_once_across_all_surfaces():
    api = _api()
    api._token_storage.save_token(Token("old", "revoked", 0))
    clients = [api._catalog, api._acportal, api._abc]
    barrier = Barrier(16, timeout=15)

    def worker(index):
        barrier.wait()
        with pytest.raises(AuthenticationError):
            clients[index % 3].request("GET", "/test")

    with patch("ab.http.requests.post", return_value=_response(400)) as post, ThreadPoolExecutor(16) as executor:
        list(executor.map(worker, range(16)))
    post.assert_called_once()
    assert post.call_args.kwargs["data"]["grant_type"] == "refresh_token"
    assert api._token_storage.get_token() is None


@pytest.mark.parametrize(
    "settings,connections,size", [({}, 16, 32), ({"pool_connections": 8, "pool_maxsize": 64}, 8, 64)]
)
def test_pool_sizes(settings, connections, size):
    api = _api(**settings)
    for client in (api._catalog, api._acportal, api._abc):
        for scheme in ("http://", "https://"):
            adapter = client._session.get_adapter(scheme)
            assert (adapter._pool_connections, adapter._pool_maxsize) == (connections, size)
            assert adapter.max_retries.total == 0
