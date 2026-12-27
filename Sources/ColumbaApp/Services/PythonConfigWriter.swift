//
//  PythonConfigWriter.swift
//  ColumbaApp
//
//  Writes the RNS config file consumed by the embedded Python stack, based on
//  the user's `InterfaceEntity` records from `InterfaceRepository`. Mirrors the
//  config-from-UI flow Columba Android already uses with Chaquopy.
//
//  RNS's config format is ConfigObj-style (nested `[[section]]` brackets for
//  subsections, two-space indentation). Not quite TOML.
//

import Foundation
import RNSAPI

/// Serializes Columba's interface entities to an RNS config file.
///
/// Lifecycle:
/// 1. AppServices.initialize collects enabled `InterfaceEntity` records from
///    `InterfaceRepository`.
/// 2. Calls `PythonConfigWriter.write(...)` to produce the RNS config string.
/// 3. Writes the string to `<configDir>/config` so the Python `RNS.Reticulum`
///    instance picks it up on init.
///
/// When the user adds, removes, or edits an interface in Settings, the
/// InterfaceRepository observes the change, AppServices re-runs the writer,
/// and Python is restarted to pick up the new config. (Hot-reload isn't a
/// thing in RNS — Mark Qvist noted this in upstream issue threads.)
enum PythonConfigWriter {
    /// Build the RNS config text from a set of enabled interfaces.
    ///
    /// - Parameters:
    ///   - interfaces: enabled `InterfaceEntity` records (typically from
    ///     `InterfaceRepository.getEnabledInterfaces()`). Disabled rows
    ///     should be filtered before this call.
    ///   - enableTransport: whether the local RNS instance should act as a
    ///     transport node. Phones usually want `false` (terminal device);
    ///     desktop relays want `true`. Set from the Settings "Transport
    ///     Mode" toggle (stored in App Group UserDefaults under
    ///     `transport_enabled`). Changing this requires an Apply &
    ///     Restart since RNS reads it at `Reticulum.__init__` time.
    ///   - discoverInterfaces: whether RNS should enable interface discovery
    ///     (RNS 1.1.x `discover_interfaces`). Restart-gated: RNS reads it at
    ///     `Reticulum.__init__` time, so a change only takes effect on the
    ///     next Apply & Restart.
    ///   - autoconnectDiscoveredCount: max number of discovered interfaces
    ///     RNS should auto-connect to (0-10; 0 = discovery without
    ///     autoconnect). Also restart-gated.
    ///   - announceFilterEnabled: RNS 1.6.1 `[filter] required_only` gate —
    ///     announces for destination types outside `allowed_types` are dropped
    ///     before ed25519 verification, path-table insertion, and handler
    ///     dispatch. Set from the Settings "Announce Filtering" master toggle
    ///     (App Group UserDefaults `announce_filter_enabled`). Restart-gated:
    ///     RNS reads `[filter]` at `Reticulum.__init__` time, like the
    ///     options above.
    ///   - announceAllowNodes / announceAllowCalls: add `nomadnetwork.node` /
    ///     `lxst.telephony` to `allowed_types`. `lxmf.delivery` and
    ///     `lxmf.propagation` are always allowed (load-bearing for messaging
    ///     and relay sync). Restart-gated.
    ///   - announceMaxHops: `[filter] hop_limiter` — announces heard beyond
    ///     this many hops are dropped (0 = unlimited → line omitted so RNS
    ///     keeps its default; RNS clamps to PATHFINDER_M = 128).
    ///     Restart-gated.
    ///   - lowMemoryResourceReceive: RNS `[reticulum] low_memory_resource_receive`
    ///     opt-in mode. Set for the Network Extension host so incoming resources
    ///     are decrypted and assembled incrementally instead of holding all parts
    ///     in memory. Restart-gated.
    /// - Returns: ConfigObj-format text suitable for writing to
    ///   `<configDir>/config`.
    static func write(
        interfaces: [InterfaceEntity],
        enableTransport: Bool = false,
        discoverInterfaces: Bool = false,
        autoconnectDiscoveredCount: Int = 0,
        announceFilterEnabled: Bool = false,
        announceAllowNodes: Bool = true,
        announceAllowCalls: Bool = true,
        announceMaxHops: Int = 0,
        lowMemoryResourceReceive: Bool = false
    ) -> String {
        var lines: [String] = []

        lines.append("[reticulum]")
        lines.append("  enable_transport = \(enableTransport ? "yes" : "no")")
        lines.append("  share_instance = no")
        lines.append("  panic_on_interface_error = no")
        // RNS low-memory incoming resource receive mode. Restart-gated: RNS
        // reads this at Reticulum.__init__. The NE host enables it to stay
        // under its iOS memory budget; foreground hosting leaves it disabled.
        lines.append("  low_memory_resource_receive = \(lowMemoryResourceReceive ? "yes" : "no")")
        // RNS 1.1.x interface discovery. Restart-gated: RNS reads these at
        // Reticulum.__init__. discover_interfaces lists announced interfaces;
        // autoconnect_discovered_interfaces auto-connects up to N discovered
        // interfaces (0 = discovery without autoconnect).
        lines.append("  discover_interfaces = \(discoverInterfaces ? "yes" : "no")")
        lines.append("  autoconnect_discovered_interfaces = \(autoconnectDiscoveredCount)")
        lines.append("")
        lines.append("[logging]")
        lines.append("  loglevel = 4")
        lines.append("")
        // RNS 1.6.1 announce ingress filter (issue #253). Emitted BEFORE the
        // empty-interface early return so the offline/no-interface config
        // still carries the user's filter. lxmf.delivery/lxmf.propagation are
        // always allowed; the discovery aspect is forced on with interface
        // discovery (RNS's Discovery self-registers it — emitted explicitly
        // to match Android's forced behavior).
        if announceFilterEnabled {
            lines.append("[filter]")
            lines.append("  required_only = yes")
            var allowedTypes = ["lxmf.delivery", "lxmf.propagation"]
            if announceAllowNodes { allowedTypes.append("nomadnetwork.node") }
            if announceAllowCalls { allowedTypes.append("lxst.telephony") }
            if discoverInterfaces { allowedTypes.append("rnstransport.discovery.interface") }
            lines.append("  allowed_types = \(allowedTypes.joined(separator: ", "))")
            // 0 = unlimited: omit the line so RNS keeps its own default.
            if announceMaxHops > 0 {
                lines.append("  hop_limiter = \(announceMaxHops)")
            }
            lines.append("")
        }

        // Section appenders leave a trailing empty element, so joining already
        // provides the single terminal newline expected by the Python fixture.
        if interfaces.isEmpty {
            // No interfaces configured yet — the app starts in an offline
            // state. The Settings UI is the user's path to add some.
            return lines.joined(separator: "\n")
        }

        lines.append("[interfaces]")
        for iface in interfaces {
            appendInterface(iface, to: &lines)
        }
        return lines.joined(separator: "\n")
    }

    /// The ConfigObj section name written for an interface. This is also the
    /// `iface.name` RNS assigns once the section is synthesized, so it's the
    /// key the Python status snapshot and the hot-add / hot-remove bridge
    /// calls (`AppServices.applyInterfaceChanges`) use to match a live
    /// interface back to its `InterfaceEntity`. Single source of truth — do
    /// not recompute this elsewhere.
    ///
    /// RNS interface names show up in `rnstatus`; use Columba's human-readable
    /// name (sanitized) plus the entity id so we can round-trip if multiple
    /// have the same display name.
    static func sectionName(for iface: InterfaceEntity) -> String {
        sanitize(iface.name).isEmpty
            ? iface.id
            : "\(sanitize(iface.name))-\(iface.id.prefix(6))"
    }

    private static func appendInterface(_ iface: InterfaceEntity, to lines: inout [String]) {
        lines.append("  [[\(sectionName(for: iface))]]")
        // Multipeer is still an inert placeholder on the Python backend, so it
        // must be written disabled. RNode is real: IOSRNodeInterface owns the
        // Python RNS/KISS side and bridges NUS bytes to native Swift BLE.
        // Emit `enabled` exactly ONCE here: appending a second
        // `enabled` inside the per-type block produces a duplicate keyword, which
        // RNS's configobj rejects with a DuplicateError — the whole config fails
        // to parse and the Python backend crashes on launch.
        let isInertPlaceholder: Bool
        switch iface.config {
        case .multipeer: isInertPlaceholder = true
        default: isInertPlaceholder = false
        }
        lines.append("    enabled = \(isInertPlaceholder ? "no" : "yes")")
        lines.append("    interface_enabled = yes")
        appendMode(iface.mode, to: &lines)

        switch iface.config {
        case .tcpClient(let cfg):
            lines.append("    type = TCPClientInterface")
            appendValue("target_host", cfg.targetHost, to: &lines)
            lines.append("    target_port = \(cfg.targetPort)")
            appendIFAC(networkName: cfg.networkName, passphrase: cfg.passphrase, to: &lines)
            if cfg.bootstrapOnly {
                lines.append("    bootstrap_only = yes")
            }
        case .tcpServer(let cfg):
            lines.append("    type = TCPServerInterface")
            lines.append("    listen_ip = \(cfg.listenIp)")
            lines.append("    listen_port = \(cfg.listenPort)")
        case .autoInterface(let cfg):
            lines.append("    type = AutoInterface")
            if let group = cfg.groupId, !group.isEmpty {
                appendValue("group_id", group, to: &lines)
            }
            lines.append("    discovery_scope = \(cfg.discoveryScope)")
            if let port = cfg.discoveryPort { lines.append("    discovery_port = \(port)") }
            if let port = cfg.dataPort { lines.append("    data_port = \(port)") }
        case .ble:
            // Loaded from <configDir>/interfaces/IOSBLEInterface.py — the
            // file is copied there at startup by AppServices.startBLEInterface()
            // from the app bundle. The Python `IOSBLEDriver` calls into Swift
            // via ctypes-bound `columba_ble_*` C-ABI shims (see
            // Sources/SwiftBLEBridge/BleNativeBindings.swift).
            lines.append("    type = IOSBLEInterface")
            // Optional power preset — currently informational on iOS (the
            // OS auto-manages duty cycle). Surfaced for parity with
            // Android's BleConnections settings.
            lines.append("    ble_power_preset = balanced")
        case .rnode(let cfg):
            // Loaded from <configDir>/interfaces/IOSRNodeInterface.py. Python
            // owns KISS/RNode framing; IOSRNodeDriver calls the host's
            // PythonRNodeBLEBridge C ABI, which owns the native CoreBluetooth/NUS transport.
            lines.append("    type = IOSRNodeInterface")
            lines.append("    connection_mode = ble")
            appendValue("target_device_name", cfg.deviceName, to: &lines)
            if let identifier = cfg.deviceIdentifier {
                appendValue("target_device_identifier", identifier.uuidString, to: &lines)
            }
            lines.append("    frequency = \(cfg.frequency)")
            lines.append("    bandwidth = \(cfg.bandwidth)")
            lines.append("    txpower = \(cfg.txPower)")
            lines.append("    spreadingfactor = \(cfg.spreadingFactor)")
            lines.append("    codingrate = \(cfg.codingRate)")
            if let value = cfg.stAlock { lines.append("    st_alock = \(value)") }
            if let value = cfg.ltAlock { lines.append("    lt_alock = \(value)") }
        case .multipeer:
            // MultipeerConnectivity bridge not yet wired (separate effort, its
            // own branch — see rnode_interface_port_plan.md). Emit a disabled
            // placeholder so the rest of the config stays valid; the UI still
            // gates this type out (InterfaceTypeSelector).
            lines.append("    type = TCPClientInterface  # placeholder; \(iface.type) bridged from Swift not yet wired")
            lines.append("    target_host = 127.0.0.1")
            lines.append("    target_port = 65535")
            // `enabled = no` already emitted once in the section header above.
        }
        lines.append("")
    }

    private static func appendMode(_ mode: InterfaceMode, to lines: inout [String]) {
        switch mode {
        case .full: lines.append("    mode = full")
        case .gateway: lines.append("    mode = gateway")
        case .accessPoint: lines.append("    mode = access_point")
        case .roaming: lines.append("    mode = roaming")
        case .boundary: lines.append("    mode = boundary")
        }
    }

    private static func appendIFAC(networkName: String?, passphrase: String?, to lines: inout [String]) {
        if let name = networkName, !name.isEmpty {
            appendValue("networkname", name, to: &lines)
        }
        if let pass = passphrase, !pass.isEmpty {
            appendValue("passphrase", pass, to: &lines)
        }
    }

    /// Strip characters ConfigObj doesn't like in section names (brackets,
    /// equals, whitespace runs).
    private static func sanitize(_ raw: String) -> String {
        let trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        let bad: Set<Character> = ["[", "]", "=", "#", "\n", "\r"]
        var out = ""
        for ch in trimmed {
            if bad.contains(ch) { out.append("_") }
            else if ch.isWhitespace { out.append("_") }
            else { out.append(ch) }
        }
        return out
    }

    /// Encode a user-supplied value so it survives a ConfigObj read round-trip.
    /// RNS parses the config with RNS.vendor.configobj (list_values=True).
    /// Unquoted, a `#` begins an inline comment — silently truncating the value
    /// (e.g. a passphrase `s3cr#t` is read as `s3cr`, joining the network with
    /// the wrong IFAC key) — a comma is parsed as a list, and a newline injects
    /// arbitrary config lines. Mirror ConfigObj's own quoting (`_quote` /
    /// `_get_single_quote` / `_get_triple_quote`, default settings): quote when
    /// the value contains `#`, a comma, a quote char, or leading/trailing
    /// whitespace, picking the quote the value lacks and falling back to triple
    /// quotes when it contains both. CR/LF are stripped first — these fields are
    /// single-line, so a newline can only be an injection attempt.
    private static func configValue(_ raw: String) -> String? {
        let value = raw.replacingOccurrences(of: "\r", with: "")
                       .replacingOccurrences(of: "\n", with: "")
        if value.isEmpty { return "\"\"" }
        let hasSingle = value.contains("'")
        let hasDouble = value.contains("\"")
        let edgeWS = value.first == " " || value.first == "\t"
                  || value.last == " " || value.last == "\t"
        guard value.contains("#") || value.contains(",")
              || hasSingle || hasDouble || edgeWS else {
            return value
        }
        if !(hasSingle && hasDouble) {
            return hasDouble ? "'\(value)'" : "\"\(value)\""
        }
        // Both quote types present — ConfigObj requires triple quotes (prefer """).
        if !value.contains("\"\"\"") { return "\"\"\"\(value)\"\"\"" }
        if !value.contains("'''") { return "'''\(value)'''" }
        // Pathological: the value contains both """ and ''', so ConfigObj can't
        // quote it on any delimiter. Return nil so the caller omits the field
        // rather than silently corrupting it — a mangled IFAC passphrase would
        // otherwise join the network with the wrong key. (Absurdly rare; a
        // missing field fails the connection loudly instead.)
        return nil
    }

    /// Append `key = <ConfigObj-encoded value>` for a user-supplied value, or —
    /// when the value can't be safely encoded — a visible omission comment
    /// instead of a silently-corrupted value.
    private static func appendValue(_ key: String, _ raw: String, to lines: inout [String]) {
        if let encoded = configValue(raw) {
            lines.append("    \(key) = \(encoded)")
        } else {
            lines.append("    # \(key) omitted — value cannot be encoded for ConfigObj")
        }
    }
}
