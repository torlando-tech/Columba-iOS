SHELL := /bin/sh

PYTHON ?= python3
RUFF ?= ruff
SHELLCHECK ?= shellcheck
ACTIONLINT ?= actionlint
SWIFTLINT ?= swiftlint
SWIFTLINT_COMPILER_LOG ?=
SWIFTLINT_COMPILE_COMMANDS ?= $(SWIFTLINT_COMPILER_LOG).compile-commands.json
DEVICE_UDID ?=
DEVICE_BUNDLE_ID ?= network.columba.Columba
DEVICE_APP_GROUP ?= group.network.columba.Columba
DEVICE_TRAFFIC_COMMAND ?=
DEVICE_WORKLOAD ?= attachments
DEVICE_SIZE ?= 33554432
DEVICE_STRESS_TIMEOUT ?= 120
SWIFT ?= swift
SWIFTC ?= swiftc
XCODEBUILD ?= xcodebuild
IOS_DESTINATION ?= platform=iOS Simulator
SWIFT_CONCURRENCY_BASELINE ?= support/lint-baselines/swift-concurrency.json
SWIFT_CONCURRENCY_LOG ?= swift-concurrency-warnings.log
SWIFT_CONCURRENCY_DERIVED_DATA ?= DerivedData-SwiftConcurrency
SWIFT_CONCURRENCY_XCODE_ARGS ?=
SWIFT_CONCURRENCY_ACTION ?= check
SWIFT_CONCURRENCY_CLEAN ?= 1
SWIFT_CONCURRENCY_FAIL_STALE ?= 0
SIDEBAND_SRC ?= $(HOME)/repos/Sideband

# The Linux SwiftLint binary may not have a loadable SourceKit. Keep the
# sourcekit-independent correctness rules runnable; macOS CI runs the full set
# and analyzer rules with lint-swift-analyze and a clean xcodebuild log.
ifeq ($(shell uname -s),Linux)
SWIFTLINT_FLAGS += --disable-sourcekit
endif

DISCOVERY := $(PYTHON) support/python_test_discovery.py

.PHONY: help check lint lint-tools lint-swift lint-swift-analyze lint-columba test-python test-swift test-memory test-contracts test-ios test-interop verify

help:
	@printf '%s\n' \
	  'make check          Validate Python test registration' \
	  'make lint           Check registration and Python syntax' \
	  'make swift-concurrency     Build and check Swift concurrency warnings' \
	  'make swift-concurrency-check  Check an existing warning log' \
	  'make swift-concurrency-capture  Rebaseline from a fresh build log' \
	  'make lint-swift-analyze  Analyze Swift with a clean xcodebuild build-for-testing log' \
	  'make test-python    Run static, reference, and pytest Python lanes' \
	  'make test-swift     Run SwiftPM tests (macOS)' \
	  'make test-memory    Run startup-memory, SQLite, and scaling Python tests' \
	  'make test-memory-device  Run real peer-driven NE footprint stress on a device' \
	  'make test-contracts Run production host contracts (Linux/macOS)' \
	  'make test-cross-language Run shared Swift/Python fixture and round-trip tests' \
	  'make test-ios       Run hosted app tests on an iOS simulator' \
	  'make test-interop   Run Sideband/lxmd/Maestro interoperability tests' \
	  'make verify         Run all checks except external interop'

check:
	@command -v "$(PYTHON)" >/dev/null 2>&1 || { echo "error: Python is required (set PYTHON)" >&2; exit 1; }
	$(DISCOVERY) check

lint: check lint-tools lint-swift lint-columba
	@$(PYTHON) -B -c 'import ast, pathlib; roots = ("app", "engine", "Tests/static"); files = [p for root in roots for p in pathlib.Path(root).rglob("*.py")]; [ast.parse(p.read_text(encoding="utf-8"), filename=str(p)) for p in files]; print(f"Python syntax OK: {len(files)} files")'

lint-tools:
	$(PYTHON) support/lint.py \
	  --ruff "$(RUFF)" \
	  --shellcheck "$(SHELLCHECK)" \
	  --actionlint "$(ACTIONLINT)"

lint-swift:
	@if command -v "$(SWIFTLINT)" >/dev/null 2>&1; then \
		$(SWIFTLINT) lint --quiet --strict --no-cache $(SWIFTLINT_FLAGS) \
		  --reporter json \
		  --baseline support/lint-baselines/swiftlint.json \
		  Sources Tests Package.swift; \
	elif [ "$$(uname -s)" = Darwin ]; then \
		echo "error: SwiftLint is required on macOS (set SWIFTLINT)" >&2; exit 1; \
	else \
		echo "SKIP SwiftLint: not installed (set SWIFTLINT to run it on Linux)"; \
	fi

lint-columba:
	$(PYTHON) support/lint.py --columba-only
	$(PYTHON) -B -m unittest Tests.static.test_columba_lint Tests.static.test_lint_baselines Tests.static.test_no_message_content_in_logs

lint-swift-analyze:
	@test "$$(uname -s)" = Darwin || { echo "error: SwiftLint analysis requires macOS" >&2; exit 1; }
	@test -n "$(SWIFTLINT_COMPILER_LOG)" || { echo "error: set SWIFTLINT_COMPILER_LOG to a clean xcodebuild log" >&2; exit 1; }
	# Expand Xcode response files and select one target context per shared file;
	# SwiftLint's log parser otherwise skips files or analyzes app files as the NE.
	$(PYTHON) support/swiftlint_compile_commands.py \
	  --log "$(SWIFTLINT_COMPILER_LOG)" \
	  --output "$(SWIFTLINT_COMPILE_COMMANDS)"
	$(SWIFTLINT) analyze --quiet --strict \
	  --compile-commands "$(SWIFTLINT_COMPILE_COMMANDS)" \
	  --reporter json \
	  --baseline support/lint-baselines/swiftlint.json \
	  Sources Tests

# The reference lane needs the host-compatible pinned RNS/LXMF environment;
# use PYTHON to select the prepared virtual environment.
test-python:
	@command -v "$(PYTHON)" >/dev/null 2>&1 || { echo "error: Python is required (set PYTHON)" >&2; exit 1; }
	@$(PYTHON) -c 'import cryptography, pytest, serial, RNS, LXMF' >/dev/null 2>&1 || { echo "error: test-python requires pytest, cryptography, pyserial, and pinned RNS/LXMF; set PYTHON to the prepared environment" >&2; exit 1; }
	@modules="$$($(DISCOVERY) modules --lane static --runner unittest)" || exit $$?; \
	$(PYTHON) -B -m unittest -v $$modules
	@modules="$$($(DISCOVERY) modules --lane reference --runner unittest)" || exit $$?; \
	$(PYTHON) -B -m unittest -v $$modules
	@paths="$$($(DISCOVERY) paths --lane static --runner pytest)" || exit $$?; \
	$(PYTHON) -B -m pytest -q $$paths

test-swift:
	@test "$$(uname -s)" = Darwin || { echo "error: test-swift requires macOS and the Apple SwiftPM targets" >&2; exit 1; }
	@command -v "$(SWIFT)" >/dev/null 2>&1 || { echo "error: Swift is required (set SWIFT)" >&2; exit 1; }
	$(SWIFT) test

test-memory:
	@command -v "$(PYTHON)" >/dev/null 2>&1 || { echo "error: Python is required (set PYTHON)" >&2; exit 1; }
	@modules="$$($(DISCOVERY) modules --lane startup-memory --runner unittest)" || exit $$?; \
	$(PYTHON) -B -m unittest -v $$modules

.PHONY: test-memory-device

# Manual physical-device lane.  The traffic command must drive a real peer/app
# workload; this target never substitutes a simulator or a synthetic pass.
test-memory-device:
	@test "$$(uname -s)" = Darwin || { echo "error: test-memory-device requires macOS and devicectl" >&2; exit 1; }
	@command -v xcrun >/dev/null 2>&1 || { echo "error: xcrun/devicectl is required" >&2; exit 1; }
	@test -n "$(DEVICE_UDID)" || { echo "error: set DEVICE_UDID to a physical device" >&2; exit 1; }
	@test -n "$(DEVICE_TRAFFIC_COMMAND)" || { echo "error: set DEVICE_TRAFFIC_COMMAND to a real traffic driver" >&2; exit 1; }
	$(PYTHON) Tests/device/ne_memory_stress.py \
	  --device "$(DEVICE_UDID)" \
	  --bundle-id "$(DEVICE_BUNDLE_ID)" \
	  --app-group "$(DEVICE_APP_GROUP)" \
	  --traffic-command "$(DEVICE_TRAFFIC_COMMAND)" \
	  --workload "$(DEVICE_WORKLOAD)" \
	  --size "$(DEVICE_SIZE)" \
	  --timeout "$(DEVICE_STRESS_TIMEOUT)"

test-contracts:
	@command -v "$(PYTHON)" >/dev/null 2>&1 || { echo "error: Python is required (set PYTHON)" >&2; exit 1; }
	@command -v "$(SWIFTC)" >/dev/null 2>&1 || { echo "error: test-contracts requires swiftc (set SWIFTC)" >&2; exit 1; }
	@SWIFTC="$(SWIFTC)" $(PYTHON) -B -m unittest -v Tests.static.test_unified_hosting.UnifiedHostingContracts.test_production_command_storage_and_ownership_contracts

test-ios:
	@test "$$(uname -s)" = Darwin || { echo "error: test-ios requires macOS, Xcode, and an iOS simulator" >&2; exit 1; }
	@command -v "$(XCODEBUILD)" >/dev/null 2>&1 || { echo "error: xcodebuild is required (set XCODEBUILD)" >&2; exit 1; }
	@command -v xcrun >/dev/null 2>&1 || { echo "error: xcrun/simctl is required for test-ios" >&2; exit 1; }
	@test -d Frameworks/Python.xcframework || { echo "error: missing Python.xcframework; run support/fetch-python.sh" >&2; exit 1; }
	@test -d wheels-iphoneos && test -d wheels-iphonesimulator || { echo "error: missing iOS wheels; run support/fetch-wheels.sh" >&2; exit 1; }
	$(XCODEBUILD) test -project Columba.xcodeproj -scheme Columba -configuration Debug -sdk iphonesimulator -destination "$(IOS_DESTINATION)" -only-testing:ColumbaAppTests

# This suite is deliberately not part of verify: it needs external peers and a
# prepared simulator, just like the manual and nightly CI interop lanes.
test-interop:
	@test "$$(uname -s)" = Darwin || { echo "error: test-interop requires macOS and an iOS simulator" >&2; exit 1; }
	@command -v "$(PYTHON)" >/dev/null 2>&1 || { echo "error: Python is required for test-interop (set PYTHON)" >&2; exit 1; }
	@for tool in xcrun maestro lxmd ffmpeg; do command -v "$$tool" >/dev/null 2>&1 || { echo "error: test-interop requires $$tool" >&2; exit 1; }; done
	@test -d "$(SIDEBAND_SRC)" || { echo "error: Sideband checkout not found at $(SIDEBAND_SRC); set SIDEBAND_SRC" >&2; exit 1; }
	@$(PYTHON) -c 'import pytest, RNS, LXMF' >/dev/null 2>&1 || { echo "error: test-interop requires pytest, RNS, and LXMF; set PYTHON to the prepared environment" >&2; exit 1; }
	@lxmd --status >/dev/null 2>&1 || { echo "error: lxmd is not running with the required transport status; see Tests/interop/README.md" >&2; exit 1; }
	@xcrun simctl list devices booted | grep -q Booted || { echo "error: boot an iOS simulator and install the Debug app before test-interop" >&2; exit 1; }
	@paths="$$($(DISCOVERY) paths --lane interop --runner pytest)" || exit $$?; \
	$(PYTHON) -m pytest -v -c Tests/interop/pytest.ini $$paths

.PHONY: swift-concurrency swift-concurrency-check swift-concurrency-capture

# Compare a saved log without invoking Xcode. This is the inexpensive local
# check; CI uses swift-concurrency so the build and gate cannot drift apart.
swift-concurrency-check:
	@stale_flag=""; \
	if [ "$(SWIFT_CONCURRENCY_FAIL_STALE)" = "1" ]; then stale_flag="--fail-stale"; fi; \
	$(PYTHON) support/swift_concurrency_warnings.py check \
	  --log "$(SWIFT_CONCURRENCY_LOG)" \
	  --baseline "$(SWIFT_CONCURRENCY_BASELINE)" $$stale_flag

# Clean DerivedData by default so the log contains the complete warning
# inventory and a retry cannot hide a warning by reusing compiled files.
# Local incremental checks can reuse swift-concurrency-check with a saved log;
# set SWIFT_CONCURRENCY_CLEAN=0 only for an explicit incremental capture.
# Stale entries are allowed by default for Xcode-version subsets and
# progressive fixes; set SWIFT_CONCURRENCY_FAIL_STALE=1 for an exact inventory.
# The optional Xcode arguments carry the same signing overrides as the shipping
# build.
swift-concurrency:
	@test "$$(uname -s)" = Darwin || { echo "error: swift-concurrency requires macOS and xcodebuild" >&2; exit 1; }
	@command -v "$(XCODEBUILD)" >/dev/null 2>&1 || { echo "error: xcodebuild is required (set XCODEBUILD)" >&2; exit 1; }
	@log="$(SWIFT_CONCURRENCY_LOG)"; derived="$(SWIFT_CONCURRENCY_DERIVED_DATA)"; \
	mkdir -p "$$(dirname "$$log")"; \
	if [ "$(SWIFT_CONCURRENCY_CLEAN)" != "0" ]; then \
	  $(XCODEBUILD) clean -project Columba.xcodeproj -scheme Columba \
	    -derivedDataPath "$$derived" || exit $$?; \
	fi; \
	$(XCODEBUILD) build -project Columba.xcodeproj -scheme Columba \
	  -configuration Debug -sdk iphonesimulator -destination "$(IOS_DESTINATION)" \
	  -derivedDataPath "$$derived" $(SWIFT_CONCURRENCY_XCODE_ARGS) > "$$log" 2>&1; \
	build_status=$$?; cat "$$log"; \
	if [ $$build_status -ne 0 ]; then exit $$build_status; fi; \
	if [ "$(SWIFT_CONCURRENCY_ACTION)" = "capture" ]; then \
	  $(PYTHON) support/swift_concurrency_warnings.py capture \
	    --log "$$log" --output "$(SWIFT_CONCURRENCY_BASELINE)"; \
	else \
	  stale_flag=""; \
	  if [ "$(SWIFT_CONCURRENCY_FAIL_STALE)" = "1" ]; then stale_flag="--fail-stale"; fi; \
	  $(PYTHON) support/swift_concurrency_warnings.py check \
	    --log "$$log" --baseline "$(SWIFT_CONCURRENCY_BASELINE)" $$stale_flag; \
	fi

swift-concurrency-capture: SWIFT_CONCURRENCY_CLEAN = 1
swift-concurrency-capture: SWIFT_CONCURRENCY_ACTION = capture
swift-concurrency-capture: swift-concurrency

.PHONY: test-cross-language

test-cross-language:
	@command -v "$(PYTHON)" >/dev/null 2>&1 || { echo "error: Python is required (set PYTHON)" >&2; exit 1; }
	@$(PYTHON) -B -m unittest -v Tests.static.test_swift_python_compatibility
	@if [ "$$(uname -s)" = Darwin ]; then \
	  command -v "$(XCODEBUILD)" >/dev/null 2>&1 || { echo "error: xcodebuild is required (set XCODEBUILD)" >&2; exit 1; }; \
	  command -v xcrun >/dev/null 2>&1 || { echo "error: xcrun/simctl is required for test-cross-language" >&2; exit 1; }; \
	  test -d Frameworks/Python.xcframework || { echo "error: missing Python.xcframework; run support/fetch-python.sh" >&2; exit 1; }; \
	  test -d wheels-iphoneos && test -d wheels-iphonesimulator || { echo "error: missing iOS wheels; run support/fetch-wheels.sh" >&2; exit 1; }; \
	  $(XCODEBUILD) test -project Columba.xcodeproj -scheme Columba -configuration Debug -sdk iphonesimulator -destination "$(IOS_DESTINATION)" -only-testing:ColumbaAppTests/SwiftPythonCompatibilityTests; \
	else \
	  echo "SKIP hosted SwiftPythonCompatibilityTests: requires macOS (run make test-ios on macOS)"; \
	fi

verify: check lint test-python test-swift test-memory test-contracts test-ios
