# Columba agent guide

Start with [ARCHITECTURE.md](ARCHITECTURE.md) for the process model. This file is the short operational checklist; directory-specific guides apply when working in those directories.

## Non-negotiable invariants

- **Background hosting is the default.** `networkExtension` is the default host; a foreground choice takes effect on a fresh app launch, not by moving live interfaces between interpreters. See [NodeHostingMode.swift](Sources/Shared/NodeHostingMode.swift), [BackendFactory.swift](Sources/ColumbaApp/Services/BackendFactory.swift), and [host contracts](Tests/host-contracts/main.swift).
- **Respect the NE memory budget.** The Network Extension has an approximately 50 MB jetsam budget. Live attachment fields are capped and streamed in bounded chunks; never materialize unbounded attachment collections in the NE. Incoming resources use bounded receive state and release completed-segment state. See [NodeCommandDispatcher.swift](Sources/RNSHost/NodeCommandDispatcher.swift), [rns_bridge.py](app/rns_bridge.py), [memory tests](Tests/static/test_rns_memory_limits.py), and [bounded receive tests](Tests/static/test_low_memory_resource_receive.py).
- **Both hosts share command and message paths.** Foreground and background modes use the same framed `ProxyRequest`/`ProxyResponse`, dispatcher, field mapping, fallback, and inbound replay. UI code must not bypass the backend facade or access Python directly. See [ProxyRnsBackend.swift](Sources/RNSBackendProxy/ProxyRnsBackend.swift), [NodeInboundReplay.swift](Sources/ColumbaApp/Services/NodeInboundReplay.swift), and [NodeHostContractTests.swift](Tests/ColumbaAppTests/NodeHostContractTests.swift).
- **Durable state survives restarts and interrupted work.** Messages, inbox events, and outbox entries must survive process death, database suspension/failures, and interrupted writes. Acknowledge events only after consumption; preserve stable send IDs and fallback method across replay. Never report an interrupted/suspended write as successful or silently retry it while suspension prevents access. See [OutboxQueue.swift](Sources/Shared/OutboxQueue.swift), [MessageStore.swift](Sources/ColumbaApp/Services/MessageStore/MessageStore.swift), [persistence tests](Tests/static/test_rns_bridge_persistence.py), and [OutboxReplayDedupTests.swift](Tests/ColumbaAppTests/OutboxReplayDedupTests.swift).
- **Processing is idempotent.** Replay and event consumption must be safe to repeat using stable message/send IDs and the sent-ID store. See [OutboxReplayCoordinator.swift](Sources/Shared/OutboxReplayCoordinator.swift), [SentIdStore.swift](Sources/Shared/SentIdStore.swift), and [OutboxReplayDedupTests.swift](Tests/ColumbaAppTests/OutboxReplayDedupTests.swift).
- **App Group data is identity-isolated.** LXMF/RNS state uses the per-identity App Group layout keyed by the raw identity hash, with the shared keychain identity. Do not replace shared paths with process-local fallbacks or mix identities. The node-service store remains the shared store implemented by `AppGroupPaths`. See [AppGroupPaths.swift](Sources/Shared/AppGroupPaths.swift) and [persistence tests](Tests/static/test_rns_bridge_persistence.py).
- **Diagnostics contain no message or attachment contents.** Logs and diagnostics may contain metadata, counts, hashes, and sanitized buckets, but not plaintext, attachment bytes, raw payloads, or raw paths. See [test_no_message_content_in_logs.py](Tests/static/test_no_message_content_in_logs.py), [ExtensionDiagLog.swift](Sources/Shared/ExtensionDiagLog.swift), and [DiagLogRotationTests.swift](Tests/ColumbaAppTests/DiagLogRotationTests.swift).
- **Wire formats and persisted records remain backward compatible.** Add optional fields with defaults or explicit migrations; preserve legacy outbox decoding, schema vocabulary, and SQLite/WAL behavior. See [OutboxEntry.swift](Sources/Shared/OutboxEntry.swift), [MessageStoreTests.swift](Tests/ColumbaAppTests/MessageStoreTests.swift), and [test_outbox_wire.py](Tests/static/test_outbox_wire.py).
- **New Swift files need correct Xcode memberships.** Add file references and the appropriate app, extension, and test build-phase entries. Files in `Sources/RNSHost` and `Sources/Shared` commonly compile into both hosts; do not create alternate app targets or flavors. Use [configure-unified-hosting.rb](support/configure-unified-hosting.rb) for source-graph reconciliation and check [RuntimeFlavorTests.swift](Tests/ColumbaAppTests/RuntimeFlavorTests.swift).

## Change-impact checklist

| Change | Update both sides and persisted/wire contracts | Regression coverage |
| --- | --- | --- |
| Message fields | Update [RNSAPI](Sources/RNSAPI), [Python bridge](app/rns_bridge.py), Swift mappers, and any persisted row together. | [LxmfWireCodecTests.swift](Tests/RNSAPITests/LxmfWireCodecTests.swift), [AttachmentFieldRoundTripTests.swift](Tests/RNSAPITests/AttachmentFieldRoundTripTests.swift), [MessageStoreTests.swift](Tests/ColumbaAppTests/MessageStoreTests.swift) |
| Database schema | Update [MessageStore](Sources/ColumbaApp/Services/MessageStore), GRDB vocabulary/migrations, and the Python inbound writer atomically; retain old records. | [MessageStoreTests.swift](Tests/ColumbaAppTests/MessageStoreTests.swift), [MigrationRoundTripTests.swift](Tests/ColumbaAppTests/MigrationRoundTripTests.swift), [persistence tests](Tests/static/test_rns_bridge_persistence.py) |
| Outbox | Update [OutboxEntry](Sources/Shared/OutboxEntry.swift), [OutboxQueue](Sources/Shared/OutboxQueue.swift), replay coordinator, and [outbox_wire.py](app/outbox_wire.py) together. | [OutboxReplayDedupTests.swift](Tests/ColumbaAppTests/OutboxReplayDedupTests.swift), [test_outbox_wire.py](Tests/static/test_outbox_wire.py), [test_outbox_memory.py](Tests/static/test_outbox_memory.py) |
| Hosting | Update host selection, both adapters, dispatcher, and tunnel lifecycle together; background remains default. | [RuntimeFlavorTests.swift](Tests/ColumbaAppTests/RuntimeFlavorTests.swift), [NodeHostContractTests.swift](Tests/ColumbaAppTests/NodeHostContractTests.swift), [test_unified_hosting.py](Tests/static/test_unified_hosting.py) |
| Python dependencies | Change pins in [fetch-python.sh](support/fetch-python.sh)/[fetch-wheels.sh](support/fetch-wheels.sh), refresh both platform payloads, and preserve the no-`msgpack` convention. | [test_wheel_cache_freshness.py](Tests/static/test_wheel_cache_freshness.py), [test_streaming_validation_pin.py](Tests/static/test_streaming_validation_pin.py) |
| UI settings | Update settings repository, Settings bundle plist/strings, and app/extension synchronization together. | [PythonConfigWriterTests.swift](Tests/ColumbaAppTests/PythonConfigWriterTests.swift), [test_unified_hosting.py](Tests/static/test_unified_hosting.py), [test_privacy_settings_contract.py](Tests/static/test_privacy_settings_contract.py) |
| BLE/RNode | Update Python drivers, shared seams, and native bridge together; keep radio ownership in the selected host. | [test_ios_ble_bridge_contract.py](Tests/static/test_ios_ble_bridge_contract.py), [test_python_rnode_bridge_contract.py](Tests/static/test_python_rnode_bridge_contract.py), [BLESeamDriverTests.swift](Tests/ColumbaAppTests/BLESeamDriverTests.swift), [RNodeSeamTests.swift](Tests/ColumbaAppTests/RNodeSeamTests.swift) |

## Commands

Run from the repository root. See [Makefile](Makefile) for prerequisites and overrides.

| Command | Purpose |
| --- | --- |
| `make check` | Validate Python test discovery/registration. |
| `make lint` | Run registration plus targeted Ruff, ShellCheck, Actionlint, and SwiftLint checks with checked-in baselines. |
| `make test-python` | Run static unittest, pinned reference unittest, and function-style pytest lanes; not interop. |
| `make test-swift` | Run the SwiftPM suite on macOS. |
| `make test-memory` | Run the startup-memory/SQLite Python lane. |
| `make test-contracts` | Execute the production Foundation-only host contract on Linux or macOS. |
| `make test-ios` | Build and run hosted `ColumbaAppTests` on an iOS simulator. |
| `make test-interop` | Run the external Sideband/lxmd/Maestro suite; requires its own prepared environment. |
| `make verify` | Run check, lint, Python, SwiftPM, memory, host-contract, and simulator checks; interop is intentionally separate. |

For a fresh clone, provision generated Python prerequisites with `support/fetch-python.sh` and `support/fetch-wheels.sh` before `test-ios` or reference tests. Use `PYTHON=/path/to/venv/bin/python` for a prepared host environment and `IOS_DESTINATION='id=<simulator-udid>'` to select a simulator.
