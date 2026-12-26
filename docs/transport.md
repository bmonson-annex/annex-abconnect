# Retries and shared clients

## Recovering from a failed write

By default the SDK sends a POST, PUT, PATCH or DELETE once. It also disables
automatic redirects for these methods because a redirect can repeat a write.
A lost response can mean the server already applied the change. Catch
`AmbiguousMutationError` before `RequestError` and read the resource back.

```python
from ab import AmbiguousMutationError

try:
    api.lots.update(lot_id, data=changes)
except AmbiguousMutationError:
    current = api.lots.get(lot_id)
    # Compare current with the intended change before deciding how to proceed.
    raise
```

The exception carries `method`, `path`, `may_have_committed=True` and
`status_code` (502, 503, 504 or zero when a response was unavailable).
A dropped connection may be indistinguishable from a lost reply. A known
connect timeout is an ordinary `RequestError`.

GET, HEAD and OPTIONS retry transport errors and HTTP 429, 502, 503 and 504
up to `max_attempts` total attempts (default 3). A valid `Retry-After`
on 429 or 503 sets the wait in seconds or by HTTP date. Otherwise the SDK
chooses a random delay from zero to an exponential ceiling of 30 seconds.

For a repeatable operation with replayable input, the low-level
`HttpClient.request` accepts `idempotent=True`. Use this only with a server
contract that makes replays safe. Passing `False` disables retries for the
call. The broad `retry_non_idempotent=True` setting enables retries across
the client and risks duplicate writes. Keep it disabled for general use.

## Sharing a synchronous client

Share one `ABConnectAPI` per operator within a process. The three API surfaces
share a lock for token reads, refresh, login, storage updates and claims
caching. Concurrent requests that encounter expiry reuse the newly stored
token. Explicit `refresh_token()` calls each force a grant. Ordinary endpoint
network calls run outside the lock.

* Use a separate `MemoryTokenStorage` and `allow_password_fallback=False`
  for each delegated operator. An unsuccessful refresh clears the stored
  token and raises `AuthenticationError` on authenticated calls.
* Keep one owner for a file-backed token. Separate client instances and
  processes have independent locks. Coordinate access externally if needed.
* A database connection must allow use by the worker threads. The default
  SQLite connection created by `DbTokenStorage.from_path` is thread-bound.
  Keep Django session storage scoped to its request.
* Custom stores must support serialized access from different threads.
  Manipulating storage directly bypasses the client's lock. Avoid changing
  credentials, settings, session state or headers during active requests.
  A dynamic header callback must itself be safe under concurrent calls.

Each HTTP and HTTPS adapter caches up to `pool_connections` origin pools
(default 16) with `pool_maxsize` reusable connections per pool (default 32).
These settings govern connection reuse. They do not cap worker concurrency
or guarantee that a remote host will keep a socket open.
