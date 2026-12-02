//
//  InterfaceDetailsSheet.swift
//  ColumbaApp
//
//  Bottom sheet shown when a discovered-interface map pin is tapped
//  (issue #203). Mirrors Android Columba's FocusInterfaceContent minus the
//  RNode-wizard shortcut: category icon + name/type/status, announced
//  location, LoRa radio parameters with a Copy-LoRa-Params button, TCP
//  host/port, and first-seen / last-heard / hops. No distance line —
//  Android's map sheet has none.
//

import SwiftUI
import RNSAPI
#if canImport(UIKit)
import UIKit
#endif

@available(iOS 17.0, macOS 14.0, *)
struct InterfaceDetailsSheet: View {
    let iface: DiscoveredInterface

    /// Brief checkmark state for the Copy LoRa Params button.
    @State private var copied = false

    private var category: InterfaceMarkerCategory {
        InterfaceMarkerCategory(type: iface.type, host: iface.reachableOn)
    }

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 14) {
                header

                if iface.hasLocation {
                    Label {
                        Text(verbatim: locationText)
                    } icon: {
                        Image(systemName: "location")
                    }
                    .font(.subheadline)
                    .foregroundStyle(Theme.textPrimary)
                }

                if iface.isRadioInterface && !radioParts.isEmpty {
                    radioSection
                }

                if iface.isTcpInterface, let host = iface.reachableOn, !host.isEmpty {
                    HStack(spacing: 4) {
                        Text(String(localized: "Host:"))
                            .font(.caption)
                            .foregroundStyle(Theme.textSecondary)
                        Text(verbatim: iface.port != nil ? "\(host):\(iface.port!)" : host)
                            .font(.caption.monospaced())
                            .foregroundStyle(Theme.textPrimary)
                    }
                }

                VStack(alignment: .leading, spacing: 4) {
                    Text(String(format: String(localized: "Last heard: %@"), formatLastHeard(iface.lastHeard)))
                    if let discoveredAt = iface.discoveredAt {
                        Text(String(format: String(localized: "First seen: %@"), formatLastHeard(discoveredAt)))
                    }
                    if let hops = iface.hops {
                        Text(String(format: String(localized: "%lld hops"), Int64(hops)))
                    }
                }
                .font(.caption)
                .foregroundStyle(Theme.textSecondary)
            }
            .padding(20)
            .frame(maxWidth: .infinity, alignment: .leading)
        }
    }

    // MARK: - Sections

    private var header: some View {
        HStack(spacing: 12) {
            Image(systemName: category.symbolName)
                .font(.system(size: 20))
                .foregroundStyle(Color(hex: category.colorHex))
                .frame(width: 40, height: 40)
                .background(Color(hex: category.colorHex).opacity(0.15))
                .clipShape(RoundedRectangle(cornerRadius: 8))

            VStack(alignment: .leading, spacing: 2) {
                Text(verbatim: iface.name)
                    .font(.headline)
                    .foregroundStyle(Theme.textPrimary)
                    .lineLimit(1)
                Text(formatInterfaceType(iface.type))
                    .font(.caption)
                    .foregroundStyle(Theme.textSecondary)
            }

            Spacer()

            Text(iface.status.capitalized)
                .font(.caption.weight(.semibold))
                .foregroundStyle(statusColor)
                .padding(.horizontal, 8)
                .padding(.vertical, 4)
                .background(statusColor.opacity(0.15))
                .clipShape(Capsule())
        }
        .accessibilityIdentifier("interface_sheet_header")
    }

    private var radioSection: some View {
        VStack(alignment: .leading, spacing: 6) {
            Text(String(localized: "Radio"))
                .font(.caption.weight(.semibold))
                .foregroundStyle(Theme.textSecondary)
            Text(verbatim: radioParts.joined(separator: " · "))
                .font(.subheadline)
                .foregroundStyle(Theme.textPrimary)
            Button {
                copyLoRaParams()
            } label: {
                Label(
                    copied ? String(localized: "Copied") : String(localized: "Copy LoRa Params"),
                    systemImage: copied ? "checkmark" : "doc.on.doc"
                )
                .font(.caption.weight(.semibold))
            }
            .buttonStyle(.bordered)
            .controlSize(.small)
            .accessibilityIdentifier("interface_sheet_copy_params")
        }
    }

    // MARK: - Formatting

    private var statusColor: Color {
        switch iface.status {
        case "available": return Theme.success
        case "stale": return .gray
        default: return .orange
        }
    }

    private var locationText: String {
        guard let lat = iface.latitude, let lon = iface.longitude else { return "" }
        var text = String(format: "%.4f, %.4f", lat, lon)
        // Announce data is untrusted: a huge/NaN height must not trap the
        // Int conversion when the sheet renders.
        if let height = iface.height, let roundedHeight = Int(exactly: height.rounded()) {
            text += " (\(roundedHeight) m)"
        }
        return text
    }

    /// Same part list as the discovery card's radio details; frequency uses
    /// Android's 3-decimal MHz format for the map sheet.
    private var radioParts: [String] {
        var result: [String] = []
        if let frequency = iface.frequency {
            result.append(String(format: "%.3f MHz", frequency / 1_000_000.0))
        }
        if let bandwidth = iface.bandwidth {
            result.append("\(bandwidth / 1000) kHz")
        }
        if let sf = iface.spreadingFactor {
            result.append("SF\(sf)")
        }
        if let cr = iface.codingRate {
            result.append("CR 4/\(cr)")
        }
        if let modulation = iface.modulation, !modulation.isEmpty {
            result.append(modulation)
        }
        if let channel = iface.channel {
            result.append("CH\(channel)")
        }
        return result
    }

    private func copyLoRaParams() {
        #if canImport(UIKit)
        UIPasteboard.general.string = formatLoraParamsForClipboard(iface)
        #endif
        copied = true
        DispatchQueue.main.asyncAfter(deadline: .now() + 2) {
            copied = false
        }
    }
}
