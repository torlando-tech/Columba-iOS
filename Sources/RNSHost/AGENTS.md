# RNSHost guidance

This directory contains the engine/dispatcher code shared by the app and Network Extension. Read [../AGENTS.md](../../AGENTS.md) and [../../ARCHITECTURE.md](../../ARCHITECTURE.md) first.

- Keep command semantics in `NodeCommandDispatcher.swift`; both `LocalNodeAdapter` and the proxy path must return the same response contract.
- The NE has an approximately 50 MB memory budget. Keep live fields bounded and file-backed/streamed; do not introduce unbounded attachment arrays, hex/base64 copies, or payload-sized staging buffers.
- Preserve stable send IDs, fallback methods, replay acknowledgment, process lease ownership, and idempotent startup/shutdown. Saving a hosting preference does not move a live node between processes.
- Native BLE/RNode and key-stamp work must use the existing host seams; do not create a competing app-owned radio relay.
- Add regression coverage near [../../Tests/ColumbaAppTests](../../Tests/ColumbaAppTests), especially `NodeHostContractTests.swift`, `KeyStampSeamTests.swift`, and `OutboxReplayDedupTests.swift`. New Swift files also need app and extension Xcode memberships.
