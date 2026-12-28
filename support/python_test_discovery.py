#!/usr/bin/env python3
"""Keep Python test discovery explicit and fail on registration drift.

The workflow selects tests from REGISTRY instead of maintaining another list of
module names.  Every discovered test module must have exactly one lane and
runner.  Top-level Python suites live under Tests/.  A regular package marker
keeps imports anchored to this checkout on case-insensitive filesystems, even
when an installed distribution provides a lowercase test package.  The engine
package has a separate package-local suite.
"""
from __future__ import annotations

import argparse
from pathlib import Path, PurePosixPath
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[1]

# Each entry is (CI lane, test runner).  The lanes have distinct environments:
#   startup-memory: Ubuntu host Python and SQLite.
#   static: macOS host source/native contracts; pytest is needed for the one
#           function-style contract module.
#   reference: macOS venv with pinned RNS/LXMF, cryptography, and pyserial.
#   interop: manual/nightly self-hosted macOS runner with a simulator,
#            Sideband, lxmd, Maestro, ffmpeg, and the RNS/LXMF Python environment.
# Keep new modules here until their environment is known; check fails otherwise.
REGISTRY = {
    "Tests/device/test_ne_memory_stress.py": ("startup-memory", "unittest"),
    "Tests/static/test_announce_filter_rns_contract.py": ("static", "unittest"),
    "Tests/static/test_async_propagation_fallback.py": ("static", "unittest"),
    "Tests/static/test_auto_selected_relay_display.py": ("static", "pytest"),
    "Tests/static/test_backend_factory_contract.py": ("static", "unittest"),
    "Tests/static/test_background_refresh_wiring.py": ("static", "unittest"),
    "Tests/static/test_ci_artifact_isolation.py": ("static", "unittest"),
    "Tests/static/test_collect_maestro_screenshots.py": ("static", "unittest"),
    "Tests/static/test_columba_lint.py": ("static", "unittest"),
    "Tests/static/test_contacts_network_performance.py": ("static", "unittest"),
    "Tests/static/test_discovered_interfaces_contract.py": ("static", "unittest"),
    "Tests/static/test_explicit_destination_aspects.py": ("static", "unittest"),
    "Tests/static/test_fetch_python_resilience.py": ("static", "unittest"),
    "Tests/static/test_fetch_wheels_pip_bootstrap.py": ("static", "unittest"),
    "Tests/static/test_host_entitlements_contract.py": ("static", "unittest"),
    "Tests/static/test_image_quality_sheet_dynamic_size.py": ("static", "unittest"),
    "Tests/static/test_inbound_delivery_method.py": ("static", "unittest"),
    "Tests/static/test_inbound_signal_metrics.py": ("static", "unittest"),
    "Tests/static/test_ingress_retry.py": ("startup-memory", "unittest"),
    "Tests/static/test_interface_connectivity_banner.py": ("static", "unittest"),
    "Tests/static/test_ios_ble_bridge_contract.py": ("static", "unittest"),
    "Tests/static/test_ios_ble_driver_callbacks.py": ("static", "unittest"),
    "Tests/static/test_ios_rnode_driver.py": ("static", "unittest"),
    "Tests/static/test_ios_rnode_stale_bond_contract.py": ("static", "unittest"),
    "Tests/static/test_ios_stamp_runtime_hardening.py": ("static", "unittest"),
    "Tests/static/test_ios_voice_call_history_contract.py": ("static", "unittest"),
    "Tests/static/test_lint_baselines.py": ("static", "unittest"),
    "Tests/static/test_low_memory_resource_receive.py": ("reference", "unittest"),
    "Tests/static/test_lxma_deep_link_lifecycle.py": ("static", "unittest"),
    "Tests/static/test_lxst_voice_call_routing.py": ("static", "unittest"),
    "Tests/static/test_map_interface_layer.py": ("static", "unittest"),
    "Tests/static/test_map_peer_pin_tap.py": ("static", "unittest"),
    "Tests/static/test_memory_attribution.py": ("static", "unittest"),
    "Tests/static/test_memory_scaling.py": ("startup-memory", "unittest"),
    "Tests/static/test_migration_export_flow.py": ("static", "unittest"),
    "Tests/static/test_native_stamp_reference.py": ("reference", "unittest"),
    "Tests/static/test_ne_sampler_retention.py": ("static", "unittest"),
    "Tests/static/test_network_card_interface_list.py": ("static", "unittest"),
    "Tests/static/test_no_message_content_in_logs.py": ("static", "unittest"),
    "Tests/static/test_nomadnet_request_payload.py": ("static", "unittest"),
    "Tests/static/test_nomadnet_text_selection.py": ("static", "unittest"),
    "Tests/static/test_onboarding_interface_selection.py": ("static", "unittest"),
    "Tests/static/test_outbox_memory.py": ("static", "unittest"),
    "Tests/static/test_outbox_wire.py": ("reference", "unittest"),
    "Tests/static/test_privacy_settings_contract.py": ("static", "unittest"),
    "Tests/static/test_propagation_sync_cancellation.py": ("static", "unittest"),
    "Tests/static/test_python_inbound_persistence_contract.py": ("static", "unittest"),
    "Tests/static/test_python_rnode_bridge_contract.py": ("static", "unittest"),
    "Tests/static/test_qr_contact_send_path_contract.py": ("reference", "unittest"),
    "Tests/static/test_reported_runtime_bugs.py": ("static", "unittest"),
    "Tests/static/test_rnode_esp32_pairing_recovery.py": ("static", "unittest"),
    "Tests/static/test_rnode_restore_identifier_contract.py": ("static", "unittest"),
    "Tests/static/test_rnode_wizard_sheet_transition.py": ("static", "unittest"),
    "Tests/static/test_rns_bridge_announce_rates.py": ("static", "unittest"),
    "Tests/static/test_rns_bridge_hot_interface_ops.py": ("static", "unittest"),
    "Tests/static/test_rns_bridge_inbox.py": ("startup-memory", "unittest"),
    "Tests/static/test_rns_bridge_persistence.py": ("startup-memory", "unittest"),
    "Tests/static/test_rns_memory_limits.py": ("static", "unittest"),
    "Tests/static/test_rns_startup_storage.py": ("reference", "unittest"),
    "Tests/static/test_runtime_thermal_instrumentation.py": ("static", "unittest"),
    "Tests/static/test_sqlite_memory_budget.py": ("startup-memory", "unittest"),
    "Tests/static/test_startup_memory_device.py": ("startup-memory", "unittest"),
    "Tests/static/test_streaming_validation_pin.py": ("reference", "unittest"),
    "Tests/static/test_swift_concurrency_warnings.py": ("static", "unittest"),
    "Tests/static/test_swift_python_compatibility.py": ("static", "unittest"),
    "Tests/static/test_synthetic_user_state.py": ("startup-memory", "unittest"),
    "Tests/static/test_tag_version_stamp.py": ("static", "unittest"),
    "Tests/static/test_theme_selection_navigation_contract.py": ("static", "unittest"),
    "Tests/static/test_ui_screenshotter_readiness.py": ("static", "unittest"),
    "Tests/static/test_unified_hosting.py": ("static", "unittest"),
    "Tests/static/test_voice_messages.py": ("static", "unittest"),
    "Tests/static/test_wheel_cache_freshness.py": ("static", "unittest"),
    "Tests/static/test_rns_bridge_discovery.py": ("static", "unittest"),
    "engine/columba_node/tests/test_canonical.py": ("startup-memory", "unittest"),
    "engine/columba_node/tests/test_control.py": ("startup-memory", "unittest"),
    "engine/columba_node/tests/test_engine.py": ("startup-memory", "unittest"),
    "Tests/interop/test_attachments.py": ("interop", "pytest"),
    "Tests/interop/test_bug1_network_render.py": ("interop", "pytest"),
    "Tests/interop/test_telemetry.py": ("interop", "pytest"),
    "Tests/interop/test_voice.py": ("interop", "pytest"),
    "Tests/interop/test_voice_call_history.py": ("interop", "pytest"),
    "support/startup_memory_device_test.py": ("startup-memory", "unittest"),
}

LANES = {
    "startup-memory": {"unittest"},
    "static": {"unittest", "pytest"},
    "reference": {"unittest"},
    "interop": {"pytest"},
}


def _is_python_test(path: str) -> bool:
    candidate = PurePosixPath(path)
    return candidate.suffix == ".py" and (
        candidate.name.startswith("test") or candidate.name.endswith("_test.py")
    )


def _git_tests() -> set[str]:
    result = subprocess.run(
        ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    files = set()
    for path in result.stdout.split("\0"):
        if not path or not _is_python_test(path):
            continue
        candidate = PurePosixPath(path)
        if path.startswith((".build/", ".git/", ".worktrees/")):
            continue
        if any(part in {"__pycache__", ".pytest_cache"} for part in candidate.parts):
            continue
        files.add(path)
    return files


def discover() -> set[str]:
    """Return tracked and new, non-ignored Python test modules."""
    return _git_tests()


def validation_errors() -> list[str]:
    discovered = discover()
    registered = set(REGISTRY)
    errors = [
        f"unregistered Python test module: {path}"
        for path in sorted(discovered - registered)
    ]
    errors.extend(
        f"registry entry has no Python test module: {path}"
        for path in sorted(registered - discovered)
    )
    for path, (lane, runner) in REGISTRY.items():
        if lane not in LANES:
            errors.append(f"unknown CI lane for {path}: {lane}")
        elif runner not in LANES[lane]:
            errors.append(f"runner {runner} is not valid for lane {lane}: {path}")
    return errors


def _selected(lane: str, runner: str) -> list[str]:
    errors = validation_errors()
    if errors:
        raise SystemExit("\n".join(errors))
    selected = [
        path
        for path in sorted(REGISTRY)
        if REGISTRY[path] == (lane, runner)
    ]
    if not selected:
        raise SystemExit(f"no Python tests registered for lane={lane} runner={runner}")
    return selected


def _module_name(path: str) -> str:
    return ".".join(PurePosixPath(path).with_suffix("").parts)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("check", help="validate discovery and registration")
    for command in ("modules", "paths"):
        select = commands.add_parser(command, help=f"print registered {command}")
        select.add_argument("--lane", required=True, choices=sorted(LANES))
        select.add_argument(
            "--runner",
            required=True,
            choices=sorted({runner for runners in LANES.values() for runner in runners}),
        )
    args = parser.parse_args()

    if args.command == "check":
        errors = validation_errors()
        if errors:
            print("\n".join(errors), file=sys.stderr)
            return 1
        counts = {
            lane: sum(1 for entry in REGISTRY.values() if entry[0] == lane)
            for lane in sorted(LANES)
        }
        print(f"Python test registration OK: {len(REGISTRY)} modules")
        for lane, count in counts.items():
            print(f"  {lane}: {count}")
        return 0

    selected = _selected(args.lane, args.runner)
    for path in selected:
        print(_module_name(path) if args.command == "modules" else path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
