"""Lazy Catalog API pagination and per-attempt telemetry through the public facade."""

import json
from dataclasses import FrozenInstanceError, fields
from unittest.mock import Mock

import pytest
import requests

from ab import ABConnectAPI, RequestError, RequestTelemetry
from ab.api.models.catalog import CatalogWithLotsDto
from ab.api.models.lots import LotDto
from ab.api.models.platforms import PlatformDto
from ab.api.models.sellers import SellerExpandedDto
from ab.api.models.shared import PaginatedList
from ab.api.route import Route
from ab.auth import MemoryTokenStorage, Token
from ab.config import ABConnectSettings
from tests.conftest import load_fixture


def response(status, body=None):
    result = requests.Response()
    result.status_code = status
    result._content = json.dumps(body or {"message": "fixture error"}).encode()
    return result


@pytest.fixture
def observer():
    return Mock()


@pytest.fixture
def api(observer):
    return ABConnectAPI(
        settings=ABConnectSettings(
            environment="staging", client_id="test", client_secret="hidden",
            require_credentials=False, max_attempts=2,
        ),
        token_storage=MemoryTokenStorage(Token("secret-token", expires_at=float("inf"))),
        on_response=observer,
    )


@pytest.fixture
def send(monkeypatch):
    request = Mock()
    monkeypatch.setattr(requests.Session, "request", request)
    monkeypatch.setattr("time.sleep", lambda *_: None)
    return request


@pytest.mark.parametrize("name,model", [
    ("catalog", CatalogWithLotsDto), ("lots", LotDto), ("sellers", SellerExpandedDto), ("platforms", PlatformDto),
])
def test_iter_all_preserves_filters_and_models_without_prefetch(api, send, name, model):
    item = load_fixture(model.__name__)
    if "items" in item:
        item = item["items"][0]
    send.side_effect = [
        response(200, {"items": [item], "hasNextPage": True}),
        response(200, {"items": [item], "hasNextPage": False}),
    ]
    stream = getattr(api, name).iter_all(id=item["id"], page_number=3, max_pages=2)
    send.assert_not_called()
    assert isinstance(next(stream), model)
    assert send.call_count == 1
    assert isinstance(next(stream), model)
    assert list(stream) == []
    assert [call.kwargs["params"] for call in send.call_args_list] == [
        {"Id": item["id"], "PageSize": 100, "PageNumber": number} for number in (3, 4)
    ]


def test_empty_page_is_still_a_page(api, send, observer):
    send.return_value = response(200, {"items": [], "hasNextPage": False})
    page, = api.lots.iter_pages(page_size=8)
    assert isinstance(page, PaginatedList)
    assert page.items == []
    assert send.call_args.kwargs["params"] == {"PageNumber": 1, "PageSize": 8}
    assert observer.call_args.args[0].route_template == "/Lot"
    assert list(api.lots.iter_all()) == []


def test_guard_reports_incomplete_walk_without_an_extra_call(api, send):
    send.return_value = response(200, {"items": [], "hasNextPage": True})
    with pytest.raises(RuntimeError, match="max_pages=2"):
        list(api.catalog.iter_all(max_pages=2))
    assert send.call_count == 2


@pytest.mark.parametrize("options", [{"page_size": 0}, {"page_number": -1}, {"max_pages": 0}, {"max_pages": 1.5}])
def test_invalid_bounds_fail_before_sending(api, send, options):
    with pytest.raises(ValueError):
        next(api.catalog.iter_pages(**options))
    send.assert_not_called()


def test_attempt_events_are_redacted_and_frozen(api, send, observer):
    send.side_effect = [response(503), response(200, load_fixture("LotDto"))]
    api.lots.get(987654321)
    first, second = [call.args[0] for call in observer.call_args_list]
    assert (first.status_code, first.attempt) == (503, 1)
    assert (second.status_code, second.attempt) == (200, 2)
    assert {f.name for f in fields(RequestTelemetry)} == {
        "method", "route_template", "status_code", "duration_ms", "attempt", "retries_exhausted",
    }
    for event in (first, second):
        assert event.method == "GET"
        assert event.route_template == "/Lot/{id}"
        assert event.duration_ms >= 0
        assert event.retries_exhausted is False
        assert "secret-token" not in repr(event)
        assert "Authorization" not in repr(event)
        with pytest.raises(FrozenInstanceError):
            event.attempt = 3


@pytest.mark.parametrize("status,count,exhausted", [(404, 1, False), (500, 1, False), (502, 2, True), (0, 2, True)])
def test_failure_events_include_final_attempt(api, send, observer, status, count, exhausted):
    if status:
        send.return_value = response(status)
    else:
        send.side_effect = requests.ReadTimeout("hidden")
    with pytest.raises(RequestError):
        api.catalog.get(1)
    assert send.call_count == observer.call_count == count
    event = observer.call_args.args[0]
    assert event.status_code == status
    assert event.retries_exhausted is exhausted
    assert "hidden" not in repr(event)


def test_hook_failure_does_not_replay_write_or_leak_observer_error(api, send, observer, caplog):
    observer.side_effect = RuntimeError("secret-token")
    send.return_value = response(204)
    api.lots.delete(42)
    assert send.call_count == observer.call_count == 1
    assert "secret-token" not in caplog.text


def test_raw_paths_are_opaque_and_double_binding_keeps_original_template(api, send, observer):
    route = Route("GET", "/a/{one}/{two}")
    assert route.bind(one="secret").bind(two="secret").template == route.path
    send.return_value = response(204)
    for client in (api._acportal, api._abc, api._catalog):
        client.request("GET", "/private/token?secret=hidden", params={"token": "secret-token"})
        assert observer.call_args.args[0].route_template == "<untemplated>"
    assert observer.call_count == 3
