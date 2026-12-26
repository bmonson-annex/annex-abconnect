"""Hermetic Catalog client tests against captured response and request models."""

import asyncio
import json
import time
from urllib.parse import parse_qs

import httpx
import pytest
from pydantic import ValidationError

from ab import AsyncABConnectAPI, AuthenticationError
from ab.api import models
from ab.auth.base import Token
from ab.auth.memory import MemoryTokenStorage
from ab.config import ABConnectSettings
from ab.exceptions import AmbiguousMutationError, RequestError
from tests.conftest import load_fixture, load_request_fixture

pytestmark = pytest.mark.asyncio


@pytest.fixture
def settings():
    return ABConnectSettings.explicit(
        environment="staging",
        username="test",
        password="password",
        client_id="client",
        client_secret="secret",
    )


@pytest.fixture
def storage():
    return MemoryTokenStorage(Token("bearer", expires_at=time.time() + 3600))


@pytest.mark.parametrize(
    ("group", "path", "fixture", "model"),
    [
        ("catalog", "Catalog", "CatalogWithLotsDto", models.CatalogWithLotsDto),
        ("lots", "Lot", "LotDto", models.LotDto),
        ("sellers", "Seller", "SellerExpandedDto_detail", models.SellerExpandedDto),
        ("platforms", "Platform", "PlatformDto", models.PlatformDto),
    ],
)
async def test_fixture_parity(respx_mock, settings, storage, group, path, fixture, model):
    record = load_fixture(fixture)
    expected = model.model_validate(record)
    url = f"{settings.catalog_base_url}/{path}"
    respx_mock.get(url + "/1").respond(json=record)
    listing = respx_mock.get(url).respond(json={"items": [record]})
    async with AsyncABConnectAPI(settings=settings, token_storage=storage) as api:
        endpoint = getattr(api, group)
        assert await endpoint.get(1) == expected
        page = await endpoint.list(page_size=4)
        assert page.items == [expected]
        assert listing.calls.last.request.url.params["PageSize"] == "4"
    assert api._session.is_closed


async def test_concurrent_grant(respx_mock, settings):
    storage = MemoryTokenStorage(Token("expired", refresh_token="refresh"))

    async def refresh(request):
        fields = parse_qs(request.content.decode())
        assert fields["grant_type"] == ["refresh_token"]
        assert "scope" not in fields
        await asyncio.sleep(0)
        return httpx.Response(200, json={"access_token": "fresh", "refresh_token": "next"})

    grant = respx_mock.post(settings.identity_url).mock(side_effect=refresh)
    calls = respx_mock.get(settings.catalog_base_url + "/Lot/1").respond(json=load_fixture("LotDto"))
    async with AsyncABConnectAPI(settings=settings, token_storage=storage, allow_password_fallback=False) as api:
        await asyncio.gather(*(api.lots.get(1) for _ in range(25)))
    assert grant.call_count == 1
    assert calls.call_count == 25
    assert storage.get_token().refresh_token == "next"
    assert all(call.request.headers["Authorization"] == "Bearer fresh" for call in calls.calls)


async def test_delegated_auth_no_password_fallback(respx_mock, settings):
    storage = MemoryTokenStorage(Token("expired", refresh_token="revoked"))
    grant = respx_mock.post(settings.identity_url).respond(400)
    async with AsyncABConnectAPI(settings=settings, token_storage=storage, allow_password_fallback=False) as api:
        results = await asyncio.gather(*(api.lots.get(1) for _ in range(20)), return_exceptions=True)
    assert all(isinstance(result, AuthenticationError) for result in results)
    assert grant.call_count == 1
    assert storage.get_token() is None


async def test_backoff_yields_to_other_requests(monkeypatch, respx_mock, settings, storage):
    events = []
    started = asyncio.Event()
    resume = asyncio.Event()

    async def sleep(seconds):
        assert seconds == 1
        started.set()
        await asyncio.wait_for(resume.wait(), timeout=2)

    monkeypatch.setattr(asyncio, "sleep", sleep)
    respx_mock.get(settings.catalog_base_url + "/Catalog/1").mock(
        side_effect=[
            httpx.Response(429, headers={"Retry-After": "1"}),
            httpx.Response(200, json=load_fixture("CatalogWithLotsDto")),
        ]
    )
    respx_mock.get(settings.catalog_base_url + "/Lot/2").respond(json=load_fixture("LotDto"))
    async with AsyncABConnectAPI(settings=settings, token_storage=storage, on_response=events.append) as api:
        pending = asyncio.create_task(api.catalog.get(1))
        await asyncio.wait_for(started.wait(), timeout=2)
        assert isinstance(await api.lots.get(2), models.LotDto)
        assert not pending.done()
        resume.set()
        assert isinstance(await pending, models.CatalogWithLotsDto)
    assert [(e.route_template, e.attempt, e.status_code) for e in events] == [
        ("/Catalog/{id}", 1, 429),
        ("/Lot/{id}", 1, 200),
        ("/Catalog/{id}", 2, 200),
    ]


@pytest.mark.parametrize("failure", [httpx.ReadTimeout("lost"), httpx.Response(502)])
async def test_ambiguous_mutation(respx_mock, settings, storage, failure):
    route = respx_mock.post(settings.catalog_base_url + "/Lot/1/ClientItemData").mock(side_effect=[failure])
    async with AsyncABConnectAPI(settings=settings, token_storage=storage) as api:
        with pytest.raises(AmbiguousMutationError) as error:
            await api.lots.create_client_item_data(1, data=load_request_fixture("AddLotClientItemDataRequest"))
    assert error.value.path == "/Lot/1/ClientItemData"
    assert route.call_count == 1


async def test_pagination_bound_and_query_aliases(respx_mock, settings, storage):
    paged = respx_mock.get(settings.catalog_base_url + "/Lot").respond(
        json={"items": [load_fixture("LotDto")], "hasNextPage": True}
    )
    async with AsyncABConnectAPI(settings=settings, token_storage=storage) as api:
        with pytest.raises(RuntimeError, match="max_pages=2"):
            async for lot in api.lots.iter_all(lot_number="001", max_pages=2):
                assert isinstance(lot, models.LotDto)
    assert [c.request.url.params["PageNumber"] for c in paged.calls] == ["1", "2"]
    assert paged.calls.last.request.url.params["LotNumber"] == "001"


async def test_validation_auth_and_partner(respx_mock, settings):
    grant = respx_mock.post(settings.identity_url).respond(json={"access_token": "test.e30.token"})
    lookup = respx_mock.post(settings.catalog_base_url + "/Lot/ItemData").respond(json=[])
    respx_mock.delete(settings.catalog_base_url + "/Lot/1/ClientItemData/2").respond(204)
    respx_mock.get(settings.catalog_base_url + "/Lot/1").respond(404)
    async with AsyncABConnectAPI(settings=settings, partner_id=77) as api:
        with pytest.raises(ValidationError):
            await api.catalog.bulk_upsert(data={"unknown": True})
        assert not grant.called
        assert await api.lots.item_data(data={}) == []
        assert await api.lots.delete_client_item_data(1, 2) is None
        with pytest.raises(RequestError, match="/api/Lot/1"):
            await api.lots.get(1)
    assert parse_qs(grant.calls.last.request.content.decode())["scope"] == [settings.oauth_scopes]
    assert json.loads(lookup.calls.last.request.content)["partnerId"] == 77
