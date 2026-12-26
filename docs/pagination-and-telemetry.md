# Stream Catalog records and measure API attempts

Use `iter_pages()` on `api.catalog`, `api.lots`, `api.sellers` or
`api.platforms` for page metadata. Use `iter_all()` for individual typed
records. Both accept the filters from the endpoint's `list()` method.

```python
from ab import ABConnectAPI, RequestTelemetry


def observe(event: RequestTelemetry) -> None:
    print(event.method, event.route_template, event.status_code,
          event.attempt, round(event.duration_ms, 2), event.retries_exhausted)


api = ABConnectAPI(env="staging", on_response=observe)
for page in api.catalog.iter_pages(is_completed=False, page_size=50):
    print(page.page_number, page.total_pages, len(page.items))

for lot in api.lots.iter_all(lot_number="001"):
    print(lot.id)
```

## Control the amount of work

Iteration starts at `page_number=1`, fetches `page_size=100` by default,
and follows `has_next_page`. The first request happens when you consume
the first element. Stopping early avoids further calls. Memory use scales
with the page size as long as you process and release the results.

The default safety limit is `max_pages=10_000` pages per iteration. If
the last allowed page still signals more results, the next advance raises
`RuntimeError` before another request. Treat this as an incomplete scan.
For example, to cover two million lots at 100 per page, allow at least
20,000 pages. The three pagination controls must be positive integers.

## Interpret request telemetry

The optional `on_response` hook receives one immutable `RequestTelemetry`
per API HTTP attempt, including failures and retries. Count these events
to measure request volume. Attempts start at 1 for each request.
`duration_ms` measures the individual HTTP call, excluding authentication,
retry delays, callback time and SDK response validation. `status_code` is
zero if the attempt received no response. `retries_exhausted` signals
a retryable failure at the end of the retry budget.

A call to `api.lots.get(42)` reports `/Lot/{id}`. Raw calls with no route
template report `<untemplated>`. Keep any custom template static and free
of secrets. Events omit headers, query parameters, payloads and exception
text. Identity token requests do not generate events.

Callbacks run inline and can run concurrently on shared clients. Use a
thread-safe counter or queue and keep callbacks short. If an observer
raises an exception, the SDK logs a generic warning and continues processing
the API result.
