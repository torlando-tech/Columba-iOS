# Tests guidance

Read [../AGENTS.md](../AGENTS.md) for invariants and [../Makefile](../Makefile) for commands.

- Register every new Python test in [../support/python_test_discovery.py](../support/python_test_discovery.py) with exactly one existing lane/runner. Use `make check` to catch discovery drift.
- Keep `Tests/__init__.py`: it anchors Python imports to this checkout on case-insensitive filesystems even when an installed package is named `tests`.
- `Tests/static` contains host-runnable source, wire, persistence, memory, and privacy contracts. `Tests/ColumbaAppTests` contains hosted app/extension tests; `Tests/RNSAPITests`, `Tests/ColumbaNodeTests`, and `Tests/SwiftBLEBridgeTests` are SwiftPM suites.
- `Tests/host-contracts/main.swift` compiles production Foundation-only files directly. Run `make test-contracts` on Linux or macOS; it requires `swiftc` but no iOS simulator.
- `make test-memory` uses the `startup-memory` lane. `make test-python` uses static, reference, and function-style lanes; reference tests need the prepared pinned RNS/LXMF environment.
- `make test-ios` needs macOS, Xcode 26+, provisioned Python/wheels, and a simulator. `make test-interop` additionally needs Sideband, a running `lxmd`, Maestro, ffmpeg, and the prepared app; see [interop/README.md](interop/README.md). Interop is not part of `make verify`.
- Tests must be deterministic, isolated, and safe for the full suite. Cover consumer-visible behavior and regressions, not source-text echoes or incidental implementation details. New Swift test files also need the correct Xcode test-target membership.
