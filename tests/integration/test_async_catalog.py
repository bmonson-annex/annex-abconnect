"""Read-only check against the staging Catalog API."""

import pytest

from ab import AsyncABConnectAPI
from ab.api.models.catalog import CatalogWithLotsDto
from ab.api.models.shared import PaginatedList


@pytest.mark.live
@pytest.mark.asyncio
async def test_async_list_catalogs(api):
    async with AsyncABConnectAPI(settings=api._settings) as client:
        page = await client.catalog.list(page_size=1)
        assert isinstance(page, PaginatedList)
        assert all(isinstance(item, CatalogWithLotsDto) for item in page.items)
