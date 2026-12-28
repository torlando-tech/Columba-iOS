# Python bridge guidance

Read [../AGENTS.md](../AGENTS.md) before editing the embedded engine.

- `rns_bridge.py` is the common Python implementation behind both hosts. Keep wire fields, fallback, event mapping, replay acknowledgment, and durable persistence aligned with Swift.
- The NE has an approximately 50 MB budget. Keep live attachment input bounded/file-backed and incoming resource receive within bounded windows; never build an unbounded in-memory attachment collection.
- Durable inbox/outbox processing must be idempotent and survive process death, database failures/suspension, and interrupted writes. Acknowledge only after consumption and retain stable send IDs.
- Rebind durable connections on identity switches; App Group state is isolated by raw identity hash. Do not log plaintext, attachment bytes, raw payloads, or raw paths.
- Keep Python dependencies pinned through [../support/fetch-python.sh](../support/fetch-python.sh) and [../support/fetch-wheels.sh](../support/fetch-wheels.sh); do not add binary `msgpack` or bypass the iOS wheel payloads.
- Run the relevant registered tests through `make test-python`, `make test-memory`, or `make test-contracts` from the repository root. See [../Tests/static](../Tests/static) for persistence, memory, wire, and privacy contracts.
