#if COLUMBA_ONBOARDING_ENABLED
//
//  BackgroundDeliveryPage.swift
//  ColumbaApp
//
//  Onboarding step 5 (background hosting): enable background delivery by bringing up the
//  on-device VPN / Network Extension that owns the Reticulum/LXMF node.
//
//  This is a real step IN the flow (before the Complete page): the app creates +
//  shares the identity and installs/starts the tunnel here, so by the time the user
//  finishes onboarding the node is already up. `onEnable` returns whether the tunnel
//  connected (iOS shows its "Allow" VPN prompt during it); on failure the page shows
//  an error and lets the user retry rather than advancing.
//
//  The "Not a commercial VPN" + "VPN badge" explainer cards reuse the shared
//  `VPNNotCommercialExplainer` / `VPNBadgeExplainer` content (see
//  BackgroundVPNExplainer.swift) — the same copy shown on the settings Background
//  Transport screen — so users understand up front that this isn't a traditional /
//  commercial VPN, just Apple's VPN mechanism hosting the on-device mesh node.
//

import SwiftUI

@available(iOS 17.0, macOS 14.0, *)
struct BackgroundDeliveryPage: View {
    /// Setup review is educational only and must not install or restart the tunnel.
    let isReadOnly: Bool
    /// Performs the enable (create+share identity, install+start tunnel, wait for
    /// connect). Returns success; advancing to the next page is the caller's job on
    /// `true`.
    let onEnable: () async -> Bool
    let onBack: () -> Void
    var onForeground: (() -> Void)? = nil

    @State private var isWorking = false
    @State private var errorMessage: String?

    var body: some View {
        VStack(spacing: 0) {
            ScrollView {
                VStack(spacing: 0) {
                    Spacer(minLength: 32)

                    ZStack {
                        Circle()
                            .fill(Theme.accentColor.opacity(0.15))
                            .frame(width: 110, height: 110)
                        Image(systemName: "bolt.horizontal.circle.fill")
                            .font(.system(size: 52))
                            .foregroundStyle(Theme.accentColor)
                    }
                    .padding(.bottom, 24)

                    Text("Background Delivery")
                        .font(.system(size: 28, weight: .bold))
                        .foregroundStyle(.white)
                        .padding(.bottom, 8)

                    Text("iOS uses its VPN system to let Columba's network component continue running when the app is not open. Only traffic from Columba and Reticulum uses this component; your other apps and web traffic are not routed through Columba.")
                        .font(.subheadline)
                        .foregroundStyle(Theme.textSecondary)
                        .multilineTextAlignment(.center)
                        .fixedSize(horizontal: false, vertical: true)
                        .padding(.horizontal, 28)
                        .padding(.bottom, 16)

                    privacyCard
                    badgeCard

                    if let errorMessage {
                        Text(errorMessage)
                            .font(.footnote)
                            .foregroundStyle(Theme.error)
                            .multilineTextAlignment(.center)
                            .padding(.horizontal, 28)
                            .padding(.bottom, 8)
                    }

                    Text("iOS will ask you to allow the configuration and will show a VPN indicator while Background Delivery is enabled. Delivery still depends on available Reticulum connections.")
                        .font(.caption2)
                        .foregroundStyle(Theme.textSecondary)
                        .multilineTextAlignment(.center)
                        .padding(.horizontal, 32)
                        .padding(.bottom, 16)
                }
            }

            if !isReadOnly, let onForeground {
                Button("Use Foreground Only", action: onForeground)
                    .padding(.vertical, 12)
                Text("Background delivery is recommended. Foreground connections stop working while iOS suspends Columba.")
                    .font(.footnote).foregroundStyle(Theme.textSecondary)
                    .padding(.horizontal, 24)
            }
            // Navigation buttons
            HStack(spacing: 16) {
                Button(action: onBack) {
                    HStack(spacing: 6) {
                        Image(systemName: "chevron.left")
                        Text("Back")
                    }
                    .font(.headline)
                    .foregroundStyle(Theme.textSecondary)
                    .frame(maxWidth: .infinity)
                    .padding(.vertical, 16)
                    .background(Theme.backgroundSecondary)
                    .clipShape(RoundedRectangle(cornerRadius: 14))
                }
                .disabled(isWorking)

                Button {
                    enable()
                } label: {
                    HStack(spacing: 8) {
                        if isWorking {
                            ProgressView()
                                .progressViewStyle(CircularProgressViewStyle(tint: .white))
                        }
                        if isReadOnly {
                            Text("Continue")
                        } else if isWorking {
                            Text("Connecting…")
                        } else if errorMessage == nil {
                            Text("Enable")
                        } else {
                            Text("Try Again")
                        }
                    }
                    .font(.headline)
                    .foregroundStyle(.white)
                    .frame(maxWidth: .infinity)
                    .padding(.vertical, 16)
                    .background(Theme.accentGradient)
                    .clipShape(RoundedRectangle(cornerRadius: 14))
                }
                .disabled(isWorking)
            }
            .padding(.horizontal, 24)
            .padding(.bottom, 16)
        }
    }

    private func enable() {
        guard !isWorking else { return }
        isWorking = true
        errorMessage = nil
        Task {
            let ok = await onEnable()
            isWorking = false
            if !ok {
                errorMessage = "Couldn't enable background delivery. Make sure you tapped “Allow” on the VPN prompt, then try again."
            }
            // On success the caller advances to the next page.
        }
    }

    // MARK: - Explainer Cards

    /// "Not a commercial VPN" reassurance — the core message that this isn't a
    /// traditional VPN. Content is shared with the settings Background Transport
    /// screen via `VPNNotCommercialExplainer`; only the card chrome differs (onboarding
    /// `explainerCardStyle` here vs the settings `glassCard()`).
    private var privacyCard: some View {
        VPNNotCommercialExplainer()
            .explainerCardStyle()
    }

    /// "The VPN badge" note, shared with settings via `VPNBadgeExplainer`. The
    /// indicator text reads "…while Reticulum is running" (the badge is tied to
    /// the in-NE Reticulum runtime on every surface).
    private var badgeCard: some View {
        VPNBadgeExplainer()
            .explainerCardStyle()
    }
}

/// Shared card chrome for the onboarding explainer cards — matches the
/// `Theme.backgroundSecondary` card style used elsewhere in onboarding
/// (e.g. `PermissionsPage`) rather than the settings `glassCard()`.
@available(iOS 17.0, macOS 14.0, *)
private extension View {
    func explainerCardStyle() -> some View {
        self
            .padding(16)
            .frame(maxWidth: .infinity, alignment: .leading)
            .background(Theme.backgroundSecondary)
            .clipShape(RoundedRectangle(cornerRadius: 12))
            .overlay(
                RoundedRectangle(cornerRadius: 12)
                    .stroke(Theme.divider, lineWidth: 1)
            )
            .padding(.horizontal, 24)
            .padding(.bottom, 12)
    }
}
#endif
