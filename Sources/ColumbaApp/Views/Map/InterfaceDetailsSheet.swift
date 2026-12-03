//
//  InterfaceDetailsSheet.swift
//  ColumbaApp
//
//  Bottom sheet shown when a discovered-interface map pin is tapped
//  (issue #203). Mirrors Android Columba's FocusInterfaceContent minus the
//  RNode-wizard shortcut: name/type header with a status pill, then
//  divider-separated label→value sections (Location/Altitude, Radio
//  Parameters with a Copy-LoRa-Params button, Network host/port, Status
//  first-seen/last-heard/hops). No distance line — Android's map sheet has
//  none.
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

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 14) {
                header

                if iface.hasLocation {
                    Divider()
                    detailRow(String(localized: "Location"), value: locationText)
                    if let altitudeText {
                        detailRow(String(localized: "Altitude"), value: altitudeText)
                    }
                }

                // Android gates the radio block on frequency presence, not
                // on the interface type string.
                if let frequency = iface.frequency {
                    Divider()
                    sectionTitle(String(localized: "Radio Parameters"))
                    detailRow(
                        String(localized: "Frequency"),
                        value: String(format: "%.3f MHz", frequency / 1_000_000.0)
                    )
                    if let bandwidth = iface.bandwidth {
                        detailRow(String(localized: "Bandwidth"), value: "\(bandwidth / 1000) kHz")
                    }
                    if let sf = iface.spreadingFactor {
                        detailRow(String(localized: "Spreading Factor"), value: "SF\(sf)")
                    }
                    if let cr = iface.codingRate {
                        detailRow(String(localized: "Coding Rate"), value: "4/\(cr)")
                    }
                    if let modulation = iface.modulation, !modulation.isEmpty {
                        detailRow(String(localized: "Modulation"), value: modulation)
                    }
                    Button {
                        copyLoRaParams()
                    } label: {
                        Label(
                            copied ? String(localized: "Copied") : String(localized: "Copy LoRa Params"),
                            systemImage: copied ? "checkmark" : "doc.on.doc"
                        )
                        .frame(maxWidth: .infinity)
                    }
                    .buttonStyle(.bordered)
                    .controlSize(.large)
                    .padding(.top, 2)
                    .accessibilityIdentifier("interface_sheet_copy_params")
                }

                if iface.isTcpInterface, let host = iface.reachableOn, !host.isEmpty {
                    Divider()
                    sectionTitle(String(localized: "Network"))
                    detailRow(String(localized: "Host"), value: host, monospaced: true)
                    if let port = iface.port {
                        detailRow(String(localized: "Port"), value: "\(port)", monospaced: true)
                    }
                }

                Divider()
                sectionTitle(String(localized: "Status"))
                if let discoveredAt = iface.discoveredAt {
                    detailRow(String(localized: "First Seen"), value: formatLastHeard(discoveredAt))
                }
                detailRow(String(localized: "Last Heard"), value: formatLastHeard(iface.lastHeard))
                if let hops = iface.hops {
                    detailRow(String(localized: "Hops"), value: "\(hops)")
                }
            }
            .padding(.horizontal, 20)
            .padding(.top, 8)
            .padding(.bottom, 28)
            .frame(maxWidth: .infinity, alignment: .leading)
        }
        // Clear the sheet grabber; content hugging the top edge reads
        // cramped on iOS (Android's ModalBottomSheet insets it already).
        .padding(.top, 20)
        .scrollBounceBehavior(.basedOnSize)
    }

    // MARK: - Sections

    private var header: some View {
        HStack(alignment: .top, spacing: 12) {
            VStack(alignment: .leading, spacing: 2) {
                Text(verbatim: iface.name)
                    .font(.title3.weight(.bold))
                    .foregroundStyle(Theme.textPrimary)
                Text(formatInterfaceType(iface.type))
                    .font(.subheadline)
                    .foregroundStyle(Theme.textSecondary)
            }
            Spacer(minLength: 12)
            Text(iface.status.capitalized)
                .font(.footnote.weight(.medium))
                .foregroundStyle(statusColor)
                .padding(.horizontal, 12)
                .padding(.vertical, 5)
                .background(statusColor.opacity(0.15), in: Capsule())
        }
        .accessibilityIdentifier("interface_sheet_header")
    }

    // MARK: - Rows

    /// Android `InterfaceDetailRow`: label left (secondary), value right
    /// (medium weight), on one baseline.
    private func detailRow(_ label: String, value: String, monospaced: Bool = false) -> some View {
        HStack(alignment: .firstTextBaseline) {
            Text(label)
                .foregroundStyle(Theme.textSecondary)
            Spacer(minLength: 16)
            valueText(value, monospaced: monospaced)
        }
        .accessibilityElement(children: .combine)
    }

    @ViewBuilder
    private func valueText(_ value: String, monospaced: Bool) -> some View {
        if monospaced {
            Text(verbatim: value)
                .font(.body.monospaced())
                .fontWeight(.medium)
                .foregroundStyle(Theme.textPrimary)
                .multilineTextAlignment(.trailing)
        } else {
            Text(verbatim: value)
                .fontWeight(.medium)
                .foregroundStyle(Theme.textPrimary)
                .multilineTextAlignment(.trailing)
        }
    }

    private func sectionTitle(_ text: String) -> some View {
        Text(text)
            .font(.subheadline.weight(.semibold))
            .foregroundStyle(Theme.textPrimary)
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
        return String(format: "%.4f, %.4f", lat, lon)
    }

    /// Announce data is untrusted: a huge/NaN height must not trap the Int
    /// conversion; the Altitude row is simply omitted when unusable.
    private var altitudeText: String? {
        guard let height = iface.height, let roundedHeight = Int(exactly: height.rounded()) else { return nil }
        return "\(roundedHeight) m"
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
