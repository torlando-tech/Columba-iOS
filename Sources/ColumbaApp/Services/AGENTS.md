# App services guidance

Read [../../AGENTS.md](../../../AGENTS.md) and [../../../ARCHITECTURE.md](../../../ARCHITECTURE.md) before changing services.

- Route commands through `BackendFactory` and the shared dispatcher; do not access Python or a concrete backend from UI code.
- `NodeInboundReplay` and `MessageRepository` must preserve durable ordering, reactions/replies/telemetry, idempotent replay, and identity-specific stores. Save before nonessential enrichment where the existing flow requires it.
- Database suspension and interrupted writes must retain GRDB error semantics. Acquire database-access grants before writes and never report a denied/interrupted write as successful.
- Settings changes must synchronize the app and Settings bundle without activating a new host mid-run. App Group paths and keychain identity must not cross identities.
- Diagnostics must not contain message plaintext, attachment payloads, raw status payloads, or raw paths.
- Use [../../../Tests/ColumbaAppTests](../../../Tests/ColumbaAppTests) for hosted regression coverage, including `MessageStoreTests.swift`, `NodeInboundReplayDiagTests.swift`, `OutboxReplayDedupTests.swift`, and `NodeHostContractTests.swift`. New Swift files require the correct Xcode target membership.
