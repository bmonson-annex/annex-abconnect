# Async Catalog client

Use `AsyncABConnectAPI` for the Catalog API in asyncio applications. The
`catalog`, `lots`, `sellers` and `platforms` groups accept the same parameters
and return the same Pydantic models as the synchronous client. Await each
operation, including deletes. Use `async for` for page and item iterators.

```python
import asyncio

from ab import AsyncABConnectAPI


async def read_catalog(catalog_id: int) -> None:
    async with AsyncABConnectAPI(env="staging") as api:
        catalog, sellers = await asyncio.gather(
            api.catalog.get(catalog_id),
            api.sellers.list(page_size=10),
        )
        print(catalog.title, sellers.total_items)
        async for platform in api.platforms.iter_all(is_active=True):
            print(platform.name)


asyncio.run(read_catalog(1))
```

## Pool and token lifetime

Create one client per operator and event loop. Reuse it across tasks and
close it at shutdown with the context manager or `await api.aclose()`.
HTTPX negotiates HTTP/2 when available and supports HTTP/1.1 keep-alive.
`settings.pool_maxsize` bounds the client's connection pool. Grant requests
and retry delays use async I/O. Response validation and `on_response` callbacks
run on the event loop, so keep page sizes manageable and callbacks quick.

The default token store lives in memory for the client lifetime. To use a
delegated session, supply a separate `token_storage` for that operator and
set `allow_password_fallback=False`. An asyncio lock serializes token refresh
within each client. The SDK runs custom synchronous storage methods on
worker threads, so choose a backend that supports that access pattern.
Configure credentials with `env`, `env_file` or an explicit `settings` object.

## Writes and retries

Automatic retries default to GET, HEAD and OPTIONS. Catch
`ab.exceptions.AmbiguousMutationError` when a write may have committed.
Read the affected record to reconcile state before deciding whether to
resubmit. A cancelled task can also leave an in-flight write unresolved.
