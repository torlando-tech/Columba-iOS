# Shared guidance

These Foundation-oriented types define the app/extension IPC and durable-state contracts. Read [../AGENTS.md](../../AGENTS.md) first.

- `ProxyIPC`, `OutboxEntry`, and `OutboxQueue` are wire/persistence contracts. Preserve decoding of legacy records and complete fields across replay; use bounded streaming for large values.
- `AppGroupPaths` is the canonical identity-isolated App Group layout. Do not compute a second path or silently fall back to process-local storage for shared state.
- `NodeHostingMode` keeps background hosting as the default and applies saved choices only at fresh launch.
- Diagnostics in this directory must exclude message/attachment contents and raw PII; use metadata and bounded logs.
- Shared files may compile into both app and extension targets. Check Xcode memberships and run [../../Tests/host-contracts/main.swift](../../Tests/host-contracts/main.swift) through `make test-contracts` when changing the seam. Hosted coverage includes `OutboxReplayDedupTests.swift`, `NodeHostContractTests.swift`, and `MessageStoreTests.swift` under [../../Tests/ColumbaAppTests](../../Tests/ColumbaAppTests).
