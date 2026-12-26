"""Typed awaitable operations reusing Catalog routes and DTOs."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import AsyncIterator
from typing import TYPE_CHECKING, Any, Generic, TypeVar

from ab.api.base import EndpointCodec
from ab.api.endpoints import catalog, lots, platforms, sellers
from ab.api.models.catalog import CatalogWithLotsDto
from ab.api.models.lots import LotDto
from ab.api.models.platforms import PlatformDto
from ab.api.models.sellers import SellerExpandedDto
from ab.api.models.shared import PaginatedList
from ab.api.route import Route

if TYPE_CHECKING:
    from ab.api.models.catalog import AddCatalogRequest, BulkUpsertRequest, CatalogExpandedDto, UpdateCatalogRequest
    from ab.api.models.lots import (
        AddLotClientItemDataRequest,
        AddLotRequest,
        GetLotsItemDataQuery,
        LotClientItemDataDto,
        LotItemDataDto,
        UpdateLotRequest,
    )
    from ab.api.models.platforms import AddPlatformRequest, UpdatePlatformRequest
    from ab.api.models.sellers import AddSellerRequest, SellerDto, UpdateSellerRequest
    from ab.async_client import AsyncABConnectAPI

T = TypeVar("T")


class _AsyncEndpoint(EndpointCodec, ABC, Generic[T]):
    def __init__(self, client: AsyncABConnectAPI) -> None:
        self._client = client

    async def _request(self, route: Route, **kwargs: Any) -> Any:
        self._prepare_request(route, kwargs)
        response = await self._client._request(route, **kwargs)
        return self._cast_response(route, response)

    async def _page(self, route: Route, item_model: str, **params: Any) -> Any:
        kwargs = {"params": {key: value for key, value in params.items() if value is not None}}
        self._prepare_request(route, kwargs)
        response = await self._client._request(route, **kwargs)
        return self._cast_page(item_model, response)

    @abstractmethod
    async def list(self, **kwargs: Any) -> PaginatedList[T]:
        """Fetch one page."""

    async def iter_pages(
        self,
        *,
        page_size: int = 100,
        page_number: int = 1,
        max_pages: int = 10_000,
        **filters: Any,
    ) -> AsyncIterator[PaginatedList[T]]:
        """Yield successive pages, failing if more results remain at the limit."""
        for name, value in (("page_size", page_size), ("page_number", page_number), ("max_pages", max_pages)):
            if type(value) is not int or value < 1:
                raise ValueError(f"{name} must be a positive integer")
        for index in range(max_pages):
            page = await self.list(page_size=page_size, page_number=page_number + index, **filters)
            if page is None:
                return
            yield page
            if not page.has_next_page:
                return
        raise RuntimeError(f"Pagination reached max_pages={max_pages} with more pages available")

    async def iter_all(self, **kwargs: Any) -> AsyncIterator[T]:
        """Yield individual items in page order."""
        async for page in self.iter_pages(**kwargs):
            for item in page.items:
                yield item


class AsyncCatalogEndpoint(_AsyncEndpoint[CatalogWithLotsDto]):
    async def create(self, *, data: AddCatalogRequest | dict) -> CatalogExpandedDto:
        return await self._request(catalog._CREATE, json=data)

    async def list(
        self,
        *,
        id: int | None = None,
        agent_company_id: str | None = None,
        platform_catalog_id: str | None = None,
        title: str | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
        is_completed: bool | None = None,
        seller_ids: list[int] | None = None,
        page_size: int = 25,
        page_number: int = 1,
    ) -> PaginatedList[CatalogWithLotsDto]:
        return await self._page(
            catalog._LIST,
            "CatalogWithLotsDto",
            id=id,
            agent_company_id=agent_company_id,
            platform_catalog_id=platform_catalog_id,
            title=title,
            start_date=start_date,
            end_date=end_date,
            is_completed=is_completed,
            seller_ids=seller_ids,
            page_size=page_size,
            page_number=page_number,
        )

    async def get(self, catalog_id: int) -> CatalogWithLotsDto:
        return await self._request(catalog._GET.bind(id=catalog_id))

    async def update(self, catalog_id: int, *, data: UpdateCatalogRequest | dict) -> CatalogExpandedDto:
        return await self._request(catalog._UPDATE.bind(id=catalog_id), json=data)

    async def delete(self, catalog_id: int) -> None:
        await self._request(catalog._DELETE.bind(id=catalog_id))

    async def merge(self, target_id: int, source_id: int) -> CatalogWithLotsDto:
        return await self._request(catalog._MERGE.bind(targetId=target_id, sourceId=source_id))

    async def bulk_upsert(self, *, data: BulkUpsertRequest | dict) -> list[CatalogWithLotsDto]:
        return await self._request(catalog._BULK_UPSERT, json=data)


class AsyncLotsEndpoint(_AsyncEndpoint[LotDto]):
    async def create(self, *, data: AddLotRequest | dict) -> LotDto:
        return await self._request(lots._CREATE, json=data)

    async def list(
        self,
        *,
        id: int | None = None,
        lot_number: str | None = None,
        platform_item_id: str | None = None,
        page_size: int = 25,
        page_number: int = 1,
    ) -> PaginatedList[LotDto]:
        return await self._page(
            lots._LIST,
            "LotDto",
            id=id,
            lot_number=lot_number,
            platform_item_id=platform_item_id,
            page_size=page_size,
            page_number=page_number,
        )

    async def get(self, lot_id: int) -> LotDto:
        return await self._request(lots._GET.bind(id=lot_id))

    async def update(self, lot_id: int, *, data: UpdateLotRequest | dict) -> LotDto:
        return await self._request(lots._UPDATE.bind(id=lot_id), json=data)

    async def delete(self, lot_id: int) -> None:
        await self._request(lots._DELETE.bind(id=lot_id))

    async def merge(self, target_id: int, source_id: int) -> LotDto:
        return await self._request(lots._MERGE.bind(targetId=target_id, sourceId=source_id))

    async def item_data(self, *, data: GetLotsItemDataQuery | dict) -> list[LotItemDataDto]:
        if isinstance(data, dict) and "partner_id" not in data and "partnerId" not in data:
            data = {**data, "partnerId": await self._client.resolve_partner_id()}
        return await self._request(lots._ITEM_DATA, json=data)

    async def create_client_item_data(
        self,
        lot_id: int,
        *,
        data: AddLotClientItemDataRequest | dict,
    ) -> LotClientItemDataDto:
        return await self._request(lots._CLIENT_ITEM_DATA_CREATE.bind(id=lot_id), json=data)

    async def list_client_item_data(
        self,
        lot_id: int,
        *,
        page_size: int = 25,
        page_number: int = 1,
    ) -> PaginatedList[LotClientItemDataDto]:
        return await self._page(
            lots._CLIENT_ITEM_DATA_LIST.bind(id=lot_id),
            "LotClientItemDataDto",
            page_size=page_size,
            page_number=page_number,
        )

    async def delete_client_item_data(self, lot_id: int, client_item_data_id: int) -> None:
        await self._request(
            lots._CLIENT_ITEM_DATA_DELETE.bind(lotId=lot_id, clientItemDataId=client_item_data_id),
        )


class AsyncSellersEndpoint(_AsyncEndpoint[SellerExpandedDto]):
    async def create(self, *, data: AddSellerRequest | dict) -> SellerDto:
        return await self._request(sellers._CREATE, json=data)

    async def list(
        self,
        *,
        id: int | None = None,
        name: str | None = None,
        customer_display_id: int | None = None,
        is_active: bool | None = None,
        page_size: int = 25,
        page_number: int = 1,
    ) -> PaginatedList[SellerExpandedDto]:
        return await self._page(
            sellers._LIST,
            "SellerExpandedDto",
            id=id,
            name=name,
            customer_display_id=customer_display_id,
            is_active=is_active,
            page_size=page_size,
            page_number=page_number,
        )

    async def get(self, seller_id: int) -> SellerExpandedDto:
        return await self._request(sellers._GET.bind(id=seller_id))

    async def update(self, seller_id: int, *, data: UpdateSellerRequest | dict) -> SellerDto:
        return await self._request(sellers._UPDATE.bind(id=seller_id), json=data)

    async def delete(self, seller_id: int) -> None:
        await self._request(sellers._DELETE.bind(id=seller_id))


class AsyncPlatformsEndpoint(_AsyncEndpoint[PlatformDto]):
    async def create(self, *, data: AddPlatformRequest | dict) -> PlatformDto:
        return await self._request(platforms._CREATE, json=data)

    async def list(
        self,
        *,
        id: int | None = None,
        name: str | None = None,
        partner_id: int | None = None,
        is_active: bool | None = None,
        page_size: int = 25,
        page_number: int = 1,
    ) -> PaginatedList[PlatformDto]:
        return await self._page(
            platforms._LIST,
            "PlatformDto",
            id=id,
            name=name,
            partner_id=partner_id,
            is_active=is_active,
            page_size=page_size,
            page_number=page_number,
        )

    async def get(self, platform_id: int) -> PlatformDto:
        return await self._request(platforms._GET.bind(id=platform_id))

    async def update(self, platform_id: int, *, data: UpdatePlatformRequest | dict) -> PlatformDto:
        return await self._request(platforms._UPDATE.bind(id=platform_id), json=data)

    async def delete(self, platform_id: int) -> None:
        await self._request(platforms._DELETE.bind(id=platform_id))
