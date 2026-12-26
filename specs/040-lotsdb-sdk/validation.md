# 0.3.3 pre-publication checks

Run on 2026-12-26 against the combined SDK changes.

| Check | Result |
|---|---|
| Ruff and generated progress | Clean, report current |
| Python 3.14, pytest -m "not live" | 1,698 passed, 39 skipped, 77 deselected |
| Staging reads | All five passed. First page of all four collections and async Catalog list |
| Distribution build and strict Twine checks | Wheel and source archive passed |
| Mutation safety | Simulated failures only. No live write tests |
| Sync expiry | 16 workers × 50 reads, one refresh after forced expiry |
| Async expiry | 25 concurrent reads shared one refresh |
| Local TLS reuse | 16 connections after warm-up, zero additional handshakes over 800 GETs |
| Pool checkout | 0.066 ms P95, 11.917 ms maximum. The 1 ms threshold did not hold for every sample |
| Async memory | 7.6 MB peak Python allocations including client setup with 25 overlapping mocked reads |
| Telemetry | About 2.23 µs per attempt with a no-op observer |

The TLS check used a loopback HTTP/1.1 keep-alive server and timed urllib3 pool checkout.
The memory measurement used tracemalloc with a simulated 100 ms upstream delay.
It excludes native allocations and does not establish a production RSS bound.
The async retry test verified other requests made progress while a retry waited.
These measurements do not guarantee production latency or zero event-loop lag.
