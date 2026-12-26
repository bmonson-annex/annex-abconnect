# 040 — Concurrent Catalog access for LotsDB V3

Target one release of annex-abconnect 0.3.3 from v0.3.2, compatible with Python 3.11–3.14 and ABConnect 8_01.
This specification consolidates LotsDB V3 handoffs UP-SDK-01, UP-SDK-02 and UP-SDK-03.
UP-SDK-01 gates M2 external mutation testing. The other two workstreams share the same release gate.

## User outcomes and acceptance criteria

### 1. Reconcile uncertain writes and share one login across workers (P0)

A worker that loses a write response must be able to check the resulting record before deciding to resubmit.
Across all synchronous surfaces and async Catalog, retry GET, HEAD and OPTIONS by default. A per-call
`idempotent` override takes precedence over settings. Default `retry_non_idempotent` to false.
Document that opt-in requires a replayable body and a server guarantee. Preserve the total attempt limit.

- On a read timeout, possible post-send connection failure, or 502/503/504 after a mutation,
  raise `AmbiguousMutationError(RequestError)` with method, path, status_code and may_have_committed.
  Send a normal mutation once. Verify both client item data creation and lot updates.
- For eligible requests retry transient transport failures and 429/502/503/504. Respect integer
  and HTTP-date Retry-After on 429/503. Apply full jitter to capped exponential backoff.
- Configure HTTP and HTTPS adapters with pool_connections=16 and pool_maxsize=32 by default.
  Protect refresh, token changes and cached claims for a shared client. Keep separate operator
  sessions isolated. Revoked delegated credentials must never fall back to a password.
- Test 16 threads making 50 reads each, one expiry, exactly one refresh and no exceptions.
  Verify connection reuse with a local keep-alive server. Measure warm pool checkout against
  1 ms and check for new TLS handshakes after warm-up in a controlled environment.

### 2. Await Catalog requests without blocking the ASGI event loop (P2)

Expose `AsyncABConnectAPI` as an async context manager with pooled HTTPX HTTP/2 support,
async refresh serialization and cancellable sleeps. Reuse route definitions and Pydantic validation.
Match the four Catalog V2 groups (catalog, lots, sellers, platforms), including merges, bulk upsert
and client item data operations. Close connections on context exit, including exceptions.

- Compare request payloads and fixture-backed response types with synchronous calls.
  Use pytest-asyncio and respx to prove a single refresh under 20 simultaneous requests,
  continued event-loop progress during backoff and the same ambiguous-write handling.
- Exercise 25 concurrent reads. Target less than 20 MB incremental memory and no synchronous
  network waits on the event loop. Separate local measurements from server latency.

### 3. Stream pages and observe attempts without exposing data (P2)

Provide lazy `iter_pages` and `iter_all` for the four Catalog groups. Preserve list filters and
start page. Default to 100 records and 10,000 pages. Stop on has_next_page=false. If more pages
remain at the limit, raise an explicit error before another request. Memory scales with page size.
Test empty, single, multiple, early exit, and runaway pages.

An optional `on_response` callback receives frozen RequestTelemetry for each attempt.
Allow only method, route_template, status_code (0 for transport failure), duration_ms,
attempt and retries_exhausted. Never include concrete URL parameters, bodies, credentials
or headers. Callback failure must not change the request result or replay writes.
Test success, 4xx, 5xx, retries, exhaustion and sensitive inputs. Target under 0.1 ms per event.

## Delivery plan

1. Implement each handoff in an isolated worktree. Share retry policy between transports.
   Integrate the authentication lock and pool configuration before combining telemetry and async code.
2. Check the public facade, route templates, CLI discovery, lockfile and CI dependencies.
   Add read-only staging smoke coverage. Use deterministic failures for mutation tests.
   No Catalog API changes, live writes, consumer changes or new wire formats are in scope.
3. Validate lint, non-live suite, generated progress, strict Sphinx build and distributions.
   Run read-only staging checks separately. Record any unmet performance targets explicitly.
4. Follow the release runbook. Synchronize both main branches and publish one v0.3.3 tag
   through origin, verify the PyPI wheel and sdist and install in a fresh environment.
   Mirror the same tag for Read the Docs and verify exact, stable and latest versions.
5. LotsDB can adopt the release within its existing version constraint by updating its lockfile. If a regression occurs,
   pause rollout, keep consumers on 0.3.2 with mutation testing disabled, and issue a corrective
   release. Never move a published tag or blindly repeat an uncertain mutation.
