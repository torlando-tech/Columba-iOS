//
//  AboutCard.swift
//  ColumbaApp
//
//  Expandable "About" settings card — Android parity (issue #212).
//  App/device/protocol version info, identity, links, legal, attribution,
//  and a copy-system-info action.
//

import SwiftUI
import RNSAPI
#if canImport(UIKit)
import UIKit
#elseif canImport(AppKit)
import AppKit
#endif

// MARK: - About metadata

/// Version/metadata helpers for the About card.
enum AboutInfo {
    static var appVersion: String {
        Bundle.main.object(forInfoDictionaryKey: "CFBundleShortVersionString") as? String ?? "unknown"
    }

    static var buildNumber: String {
        Bundle.main.object(forInfoDictionaryKey: "CFBundleVersion") as? String ?? "unknown"
    }

    static var buildType: String {
        #if DEBUG
        return "Debug"
        #else
        return "Release"
        #endif
    }

    /// Read a bundled wheel's version from its `<package>-<version>.dist-info`
    /// directory name (staged into `app_packages` by support/fetch-wheels.sh).
    /// Works without the Python node running. Returns nil when the directory
    /// is absent or the version segment is empty.
    static func wheelVersion(
        package: String,
        in dir: URL = Bundle.main.bundleURL.appendingPathComponent("app_packages")
    ) -> String? {
        guard let entries = try? FileManager.default.contentsOfDirectory(atPath: dir.path) else {
            return nil
        }
        let prefix = package.lowercased() + "-"
        let suffix = ".dist-info"
        for name in entries where name.hasPrefix(prefix) && name.hasSuffix(suffix) {
            let version = name.dropFirst(prefix.count).dropLast(suffix.count)
            return version.isEmpty ? nil : String(version)
        }
        return nil
    }

    /// Reticulum version from the bundled `rns-<version>.dist-info`.
    static var reticulumVersion: String? { wheelVersion(package: "rns") }

    /// LXMF version from the bundled `lxmf-<version>.dist-info`.
    static var lxmfVersion: String? { wheelVersion(package: "lxmf") }
}

// MARK: - About card

/// About card with app info, device info, protocol versions, identity,
/// links, legal, attribution, and a copy-system-info button.
@available(iOS 17.0, macOS 14.0, *)
struct AboutCard: View {
    @Binding var isExpanded: Bool
    let identityHash: String

    @Environment(\.openURL) private var openURL

    private static let githubURL = "https://github.com/torlando-tech/Columba-iOS"
    private static let issuesURL = "https://github.com/torlando-tech/Columba-iOS/issues"
    private static let reticulumURL = "https://reticulum.network/"
    private static let licenseURL = "https://github.com/torlando-tech/Columba-iOS/blob/main/LICENSE.md"

    var body: some View {
        ExpandableSettingsCard(
            icon: "info.circle",
            title: String(localized: "About"),
            isExpanded: $isExpanded
        ) {
            header
            Divider()
            appInformationSection
            Divider()
            deviceInformationSection
            Divider()
            protocolVersionsSection
            if !identityHash.isEmpty {
                Divider()
                identitySection
            }
            Divider()
            linksSection
            Divider()
            legalSection
            Divider()
            attributionSection
            Divider()
            copySystemInfoButton
        }
        .accessibilityIdentifier("about_card")
    }

    // MARK: - Header

    private var header: some View {
        VStack(spacing: 8) {
            Image(systemName: "bubble.left.and.bubble.right.fill")
                .font(.system(size: 52))
                .foregroundStyle(Theme.accentColor)
            Text(String(localized: "Columba"))
                .font(.headline)
                .fontWeight(.bold)
                .foregroundStyle(Theme.textPrimary)
            Text(String(localized: "iOS messaging app using Bluetooth LE, TCP, or RNode (LoRa) over LXMF and Reticulum"))
                .font(.caption)
                .foregroundStyle(Theme.textSecondary)
                .multilineTextAlignment(.center)
        }
        .frame(maxWidth: .infinity)
    }

    // MARK: - Sections

    private var appInformationSection: some View {
        InfoSection(title: String(localized: "App Information")) {
            InfoRow(label: String(localized: "Version"), value: AboutInfo.appVersion, accessibilityId: "about_version")
            InfoRow(label: String(localized: "Build Number"), value: AboutInfo.buildNumber)
            InfoRow(label: String(localized: "Build Type"), value: AboutInfo.buildType)
        }
    }

    @ViewBuilder
    private var deviceInformationSection: some View {
        #if canImport(UIKit)
        InfoSection(title: String(localized: "Device Information")) {
            InfoRow(label: String(localized: "iOS Version"), value: UIDevice.current.systemVersion)
            InfoRow(label: String(localized: "Device"), value: UIDevice.current.name)
        }
        #endif
    }

    private var protocolVersionsSection: some View {
        InfoSection(title: String(localized: "Protocol Versions")) {
            if let reticulum = AboutInfo.reticulumVersion {
                InfoRow(label: String(localized: "Reticulum"), value: reticulum)
            }
            if let lxmf = AboutInfo.lxmfVersion {
                InfoRow(label: String(localized: "LXMF"), value: lxmf)
            }
        }
    }

    private var identitySection: some View {
        InfoSection(title: String(localized: "Identity")) {
            InfoRow(label: String(localized: "Identity Hash"), value: identityHash, accessibilityId: "about_identity_hash")
        }
    }

    private var linksSection: some View {
        InfoSection(title: String(localized: "Links & Resources")) {
            linkButton(String(localized: "GitHub Repository"), Self.githubURL)
            linkButton(String(localized: "Report an Issue"), Self.issuesURL)
            linkButton(String(localized: "About Reticulum"), Self.reticulumURL)
        }
    }

    private var legalSection: some View {
        VStack(alignment: .leading, spacing: 4) {
            Text(String(localized: "MPL 2.0"))
                .font(.caption)
                .foregroundStyle(Theme.textSecondary)
            Text(String(localized: "© 2025–\(Calendar.current.component(.year, from: Date())) Columba Contributors"))
                .font(.caption)
                .foregroundStyle(Theme.textSecondary)
            Button {
                if let url = URL(string: Self.licenseURL) { openURL(url) }
            } label: {
                Text(String(localized: "View License"))
                    .font(.caption)
                    .foregroundStyle(Theme.accentColor)
            }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
    }

    private var attributionSection: some View {
        VStack(alignment: .leading, spacing: 4) {
            Text(String(localized: "Built With"))
                .font(.system(size: 13, weight: .bold))
                .foregroundStyle(Theme.textPrimary)
            Text(String(localized: "Reticulum by Mark Qvist"))
                .font(.caption)
                .foregroundStyle(Theme.textSecondary)
            Text(String(localized: "LXMF by Mark Qvist"))
                .font(.caption)
                .foregroundStyle(Theme.textSecondary)
            Text(String(localized: "SwiftUI"))
                .font(.caption)
                .foregroundStyle(Theme.textSecondary)
        }
        .frame(maxWidth: .infinity, alignment: .leading)
    }

    // MARK: - Links

    private func linkButton(_ label: String, _ urlString: String) -> some View {
        Button {
            if let url = URL(string: urlString) { openURL(url) }
        } label: {
            Text(label)
                .font(.subheadline)
                .foregroundStyle(Theme.accentColor)
                .frame(maxWidth: .infinity, alignment: .leading)
                .contentShape(Rectangle())
        }
    }

    // MARK: - Copy System Info

    /// Multiline `Name: value` blob of every displayed row; nil/empty rows
    /// are skipped.
    private var systemInfoBlob: String {
        var lines: [String] = []
        func add(_ label: String, _ value: String?) {
            guard let value, !value.isEmpty else { return }
            lines.append("\(label): \(value)")
        }
        add("App Version", AboutInfo.appVersion)
        add("Build Number", AboutInfo.buildNumber)
        add("Build Type", AboutInfo.buildType)
        #if canImport(UIKit)
        add("iOS Version", UIDevice.current.systemVersion)
        add("Device", UIDevice.current.name)
        #endif
        add("Reticulum", AboutInfo.reticulumVersion)
        add("LXMF", AboutInfo.lxmfVersion)
        add("Identity Hash", identityHash)
        return lines.joined(separator: "\n")
    }

    private func copySystemInfo() {
        #if canImport(UIKit)
        UIPasteboard.general.string = systemInfoBlob
        #elseif canImport(AppKit)
        NSPasteboard.general.clearContents()
        NSPasteboard.general.setString(systemInfoBlob, forType: .string)
        #endif
    }

    private var copySystemInfoButton: some View {
        Button(action: copySystemInfo) {
            Label(String(localized: "Copy System Info"), systemImage: "doc.on.doc")
                .frame(maxWidth: .infinity)
        }
        .buttonStyle(.bordered)
        .tint(Theme.accentColor)
    }
}

// MARK: - Local subviews

/// Section header + rows, mirroring Android's private InfoSection composable.
@available(iOS 17.0, macOS 14.0, *)
private struct InfoSection<Content: View>: View {
    let title: String
    @ViewBuilder let content: () -> Content

    var body: some View {
        VStack(alignment: .leading, spacing: 6) {
            Text(title)
                .font(.system(size: 13, weight: .bold))
                .foregroundStyle(Theme.textPrimary)
            content()
        }
        .frame(maxWidth: .infinity, alignment: .leading)
    }
}

/// Label → value row; the value takes the remaining width and is
/// trailing-aligned, wrapping instead of crowding (Android InfoRow parity).
@available(iOS 17.0, macOS 14.0, *)
private struct InfoRow: View {
    let label: String
    let value: String
    var accessibilityId: String? = nil

    var body: some View {
        HStack(alignment: .top, spacing: 16) {
            Text(label)
                .font(.subheadline)
                .foregroundStyle(Theme.textSecondary)
            Spacer(minLength: 16)
            Text(value)
                .font(.subheadline.weight(.medium))
                .foregroundStyle(Theme.textPrimary)
                .multilineTextAlignment(.trailing)
        }
        // One element per row: an identifier on a multi-Text container never
        // reaches the accessibility tree, so the row must be a real element
        // before the id is applied (Maestro `about_version` matcher).
        .accessibilityElement(children: .combine)
        .modifier(OptionalAccessibilityId(id: accessibilityId))
    }
}

/// Applies `.accessibilityIdentifier` only when an id is provided.
@available(iOS 17.0, macOS 14.0, *)
private struct OptionalAccessibilityId: ViewModifier {
    let id: String?

    func body(content: Content) -> some View {
        if let id {
            content.accessibilityIdentifier(id)
        } else {
            content
        }
    }
}
