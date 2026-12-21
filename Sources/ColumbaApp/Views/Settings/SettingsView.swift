//
//  SettingsView.swift
//  Columba-iOS
//
//  Main settings screen with expandable cards for each category.
//  Matches Android Columba design with glass material styling.
//

import SwiftUI
import RNSAPI
#if os(iOS)
import CoreLocation
import UIKit
#endif
// For NEVPNStatus, used by the background-transport status helpers below.
import NetworkExtension

/// Main settings screen view.
///
/// Displays expandable cards for each settings category:
/// - Network
/// - Identity (with View My Identity and Manage Identities buttons)
/// - Privacy (with toggle)
/// - Notifications (with toggle, default on)
/// - Auto Announce (with toggle, default on)
/// - Location Sharing (with toggle)
/// - Map Sources
@available(iOS 17.0, macOS 14.0, *)
struct SettingsView: View {
    // MARK: - Dependencies

    let appServices: AppServices
    let settingsRepository: SettingsRepository
    let identityManager: IdentityManager
    var onIdentitySwitch: (() -> Void)?
    /// Session-scoped flag from MainTabView requesting the RNode wizard.
    /// Cleared by SettingsView only after the wizard has actually been triggered.
    @Binding var shouldOpenRNodeWizard: Bool
    /// Session-scoped request from the app shell to push Network Interfaces.
    @Binding var shouldOpenInterfaceManagement: Bool
    /// Cross-tab route (issue #203): the discovered-interfaces screen asks
    /// to show an interface on the Map tab; MainTabView owns the route.
    var onOpenMapInterface: ((DiscoveredInterface) -> Void)? = nil

    // MARK: - State

    @Environment(\.scenePhase) private var scenePhase
    @State private var viewModel: SettingsViewModel?
    @State private var showMyIdentity = false
    @State private var transportChangeNotice: String?
    @State private var showHopDialog = false
    @State private var hopDraft = ""
    @State private var showManageIdentities = false
    @State private var showInterfaceManagement = false
    @State private var showDiscoveredInterfaces = false
    @State private var showNetworkStatus = false
    @State private var showBLEConnections = false
    @State private var showDataMigration = false
    @State private var onboardingReviewIdentity: LocalIdentity?
    @State private var onboardingReviewError: String?
    @State private var isMessagingExpanded = false
    /// Expanded state for the About card (Settings).
    @State private var isAboutExpanded = false
    @AppStorage(ComposerKeyboardPreference.key)
    private var sendsOnReturn = ComposerKeyboardPreference.defaultValue
    /// Expanded state for the Reticulum Network card (Settings).
    @State private var isReticulumExpanded = false
    /// Transient busy state for the card's Start/Stop action.
    @State private var isReticulumActionWorking = false
    /// Presents the Reticulum Network explainer / first-time consent sheet.
    @State private var showReticulumExplainer = false
    @State private var interfaceRepository: InterfaceRepository?
    /// Persisted across body re-evaluations so showRNodeWizard=true is not lost
    /// when SettingsView re-renders due to connection status polling changes.
    @State private var interfaceViewModel: InterfaceManagementViewModel?

    // MARK: - Body

    var body: some View {
        NavigationStack {
            if let vm = viewModel {
                ScrollView {
                    VStack(spacing: 12) {
                        // Network
                        networkCard(vm)

                        // Reticulum Network — hosting status and mode chooser.
                        // Visible in both modes: foreground-only hosting keeps this
                        // card's mode chooser, but hides the tunnel status and
                        // Start/Stop controls.
                        reticulumNetworkCard()

                        // Delivery & Retrieval
                        deliveryRetrievalCard(vm)

                        // Appearance
                        AppearanceCard(
                            isExpanded: Binding(get: { vm.isAppearanceExpanded }, set: { vm.isAppearanceExpanded = $0 })
                        )

                        // Messaging
                        messagingCard

                        // Identity
                        identityCard(vm)

                        // Privacy
                        privacyCard(vm)

                        // Notifications
                        notificationsCard(vm)

                        // Auto Announce
                        autoAnnounceCard(vm)

                        // Location Sharing — shown only when the active
                        // backend implements telemetry/location (the Python
                        // backend stubs it; the native backend supports it).
                        // Honest capability gate, not a silent dead-end toggle.
                        if appServices.capabilities.telemetry.storeOwnTelemetry != .unsupported {
                            locationSharingCard(vm)
                        }

                        // Map Sources
                        mapSourcesCard(vm)

                        // Data Migration
                        dataMigrationCard(vm)

                        // Safe, non-destructive entry point for reviewing onboarding.
                        #if COLUMBA_ONBOARDING_ENABLED
                        onboardingReviewCard
                        #endif

                        // Advanced section anchor — separates Transport
                        // Mode (and future advanced settings) from the
                        // common day-to-day toggles above. Mirrors the
                        // grouping introduced in Columba Android.
                        advancedSectionHeader

                        // Transport Mode (advanced)
                        transportModeCard(vm)

                        // Announce Filtering (advanced)
                        announceFilterCard(vm)

                        // About — app/device/protocol info, links, legal,
                        // attribution. Android parity (issue #212); last card
                        // in the list.
                        AboutCard(
                            isExpanded: $isAboutExpanded,
                            identityHash: vm.identity.identityHash
                        )

                        #if os(iOS)
                        DiagnosticsShareButton()
                            .buttonStyle(.bordered)
                            .tint(Theme.accentColor)
                            .padding(.vertical, 8)
                        #endif
                    }
                    .padding(.horizontal, 16)
                    .padding(.vertical, 12)
                }
                .accessibilityIdentifier("screen_settings")
                .background(Theme.backgroundPrimary)
                .navigationTitle("Settings")
                #if os(iOS)
                .navigationBarTitleDisplayMode(.large)
                .toolbarBackground(Theme.backgroundPrimary, for: .navigationBar)
                .toolbarBackground(.visible, for: .navigationBar)
                #endif
                .navigationDestination(isPresented: $showMyIdentity) {
                    MyIdentityView(viewModel: vm)
                }
                .navigationDestination(isPresented: $showInterfaceManagement) {
                    if let vm = interfaceViewModel {
                        InterfaceManagementScreen(
                            viewModel: vm,
                            appServices: appServices,
                            onOpenDiscoveredInterfaces: { showDiscoveredInterfaces = true }
                        )
                    }
                }
                .navigationDestination(isPresented: $showDiscoveredInterfaces) {
                    DiscoveredInterfacesScreen(
                        viewModel: DiscoveredInterfacesViewModel(
                            appServices: appServices,
                            settings: settingsRepository
                        ),
                        appServices: appServices,
                        // Shared repo (issue #193): sheet saves append to the
                        // same observable array the IMS list reads, so the
                        // Interfaces list stays fresh after "Add to Config".
                        interfaceRepository: interfaceRepository,
                        onOpenOnMap: { iface in onOpenMapInterface?(iface) }
                    )
                }
                .navigationDestination(isPresented: $showNetworkStatus) {
                    NetworkStatusView(appServices: appServices)
                }
                .navigationDestination(isPresented: $showBLEConnections) {
                    BLEConnectionsView(appServices: appServices)
                }
                .navigationDestination(isPresented: $showManageIdentities) {
                    IdentityManagerView(
                        identityManager: identityManager,
                        appServices: appServices,
                        settingsRepository: settingsRepository,
                        onIdentitySwitch: onIdentitySwitch
                    )
                }
                .navigationDestination(isPresented: $showDataMigration) {
                    #if COLUMBA_MIGRATION_ENABLED
                    MigrationScreen(
                        identityManager: identityManager,
                        settingsRepository: settingsRepository,
                        appServices: appServices
                    )
                    #else
                    Text("Data migration unavailable in this build")
                    #endif
                }
            } else {
                ProgressView()
                    .frame(maxWidth: .infinity, maxHeight: .infinity)
            }
        }
        // RNode wizard fullScreenCover is anchored HERE (on NavigationStack root) rather
        // than on InterfaceManagementScreen.  This prevents the wizard from being
        // dismissed when SettingsView re-renders due to connection-status polling:
        // previously, the viewModel was created inline in .navigationDestination, so
        // each re-render produced a fresh InterfaceManagementViewModel with
        // showRNodeWizard=false, which immediately dismissed the fullScreenCover.
        #if os(iOS) && COLUMBA_RNODE_ENABLED
        .fullScreenCover(isPresented: Binding(
            get: { interfaceViewModel?.showRNodeWizard ?? false },
            set: { interfaceViewModel?.showRNodeWizard = $0 }
        ), onDismiss: {
            // SwiftUI only clears the presentation binding on a swipe/cancel.
            // Clear the edit target and form too, otherwise the next Add RNode
            // flow reopens the deleted interface in edit mode until relaunch.
            interfaceViewModel?.dismissConfigSheet()
        }) {
            if let vm = interfaceViewModel {
                RNodeWizardView(viewModel: vm)
            }
        }
        #endif
        .onAppear {
            viewModel?.refreshSyncState()
        }
        .onChange(of: scenePhase) { _, phase in
            if phase == .active { viewModel?.refreshSyncState() }
        }
        .onReceive(NotificationCenter.default.publisher(
            for: NotificationObserver.propagationSyncStateChangedInApp
        ).receive(on: RunLoop.main)) { _ in
            viewModel?.refreshSyncState()
        }
        .alert("Transport Mode", isPresented: Binding(
            get: { transportChangeNotice != nil },
            set: { if !$0 { transportChangeNotice = nil } }
        )) {
            Button("OK") { transportChangeNotice = nil }
        } message: {
            Text(transportChangeNotice ?? "")
        }
        .alert("Max Announce Hops", isPresented: $showHopDialog) {
            TextField("Hops (0 = unlimited)", text: $hopDraft)
                .keyboardType(.numberPad)
            Button("Save") { commitHopDraft() }
            Button("Cancel", role: .cancel) { }
        }
        .fullScreenCover(item: $onboardingReviewIdentity) { existingIdentity in
            #if COLUMBA_ONBOARDING_ENABLED
            OnboardingView(
                identityManager: identityManager,
                settingsRepository: settingsRepository,
                appServices: appServices,
                existingIdentity: existingIdentity,
                onCancel: { onboardingReviewIdentity = nil },
                onComplete: {
                    onboardingReviewIdentity = nil
                    Task { await appServices.restartPythonBackend() }
                }
            )
            #else
            EmptyView()
            #endif
        }
        .alert(
            "Unable to Open Setup",
            isPresented: Binding(
                get: { onboardingReviewError != nil },
                set: { if !$0 { onboardingReviewError = nil } }
            )
        ) {
            Button("OK", role: .cancel) { onboardingReviewError = nil }
        } message: {
            Text(onboardingReviewError ?? "Please try again.")
        }
        .onChange(of: shouldOpenRNodeWizard) { _, requested in
            if requested {
                openRequestedRNodeWizard()
            }
        }
        .onChange(of: shouldOpenInterfaceManagement) { _, requested in
            if requested {
                openRequestedInterfaceManagement()
            }
        }
        .task {
            if viewModel == nil {
                viewModel = SettingsViewModel(
                    appServices: appServices,
                    settingsRepository: settingsRepository,
                    identityManager: identityManager
                )
            }
            await viewModel?.loadSettings()

            openRequestedRNodeWizard()
            openRequestedInterfaceManagement()

            // Poll connection state every 2s so the card stays live
            while !Task.isCancelled {
                try? await Task.sleep(for: .seconds(2))
                await viewModel?.refreshConnectionState()
            }
        }
    }

    private var messagingCard: some View {
        ExpandableSettingsCard(
            icon: "message.fill",
            title: String(localized: "Messaging"),
            isExpanded: $isMessagingExpanded
        ) {
            VStack(alignment: .leading, spacing: 12) {
                Toggle(String(localized: "Enter Key Sends Message"), isOn: $sendsOnReturn)
                    .font(.subheadline)
                    .foregroundStyle(Theme.textSecondary)
                    .toggleStyle(AccentToggleStyle())
                    .accessibilityIdentifier("setting_send_message_on_return")

                Text(sendsOnReturn
                    ? String(localized: "Press Enter to send. Turn this off when you want Enter to insert new lines.")
                    : String(localized: "Press Enter to insert a new line. Use the send button to send the message."))
                    .font(.caption)
                    .foregroundStyle(Theme.textSecondary)
            }
        }
    }

    /// Consume a shell-level onboarding request whether it arrives before this
    /// view's task starts or while the already-mounted Settings tab is polling.
    private func openRequestedRNodeWizard() {
        guard shouldOpenRNodeWizard else { return }
        #if os(iOS) && COLUMBA_RNODE_ENABLED
        if interfaceViewModel == nil {
            let repo = interfaceRepository ?? InterfaceRepository()
            interfaceRepository = repo
            interfaceViewModel = InterfaceManagementViewModel(
                repository: repo,
                appServices: appServices
            )
        }
        if let vm = interfaceViewModel {
            // Use selectInterfaceType so configType is set before validation runs
            // when the user taps Configure RNode at the end of the wizard.
            vm.selectInterfaceType(.rnode)
            shouldOpenRNodeWizard = false
        }
        #endif
    }

    /// Consume a root-level route request after Settings has mounted. The same
    /// helper owns direct taps inside Settings so both paths build identical state.
    private func openRequestedInterfaceManagement() {
        guard shouldOpenInterfaceManagement else { return }
        openInterfaceManagement()
        shouldOpenInterfaceManagement = false
    }

    private func openInterfaceManagement() {
        if interfaceRepository == nil {
            let repo = InterfaceRepository()
            interfaceRepository = repo
            interfaceViewModel = InterfaceManagementViewModel(
                repository: repo,
                appServices: appServices
            )
        }
        showInterfaceManagement = true
    }

    // MARK: - Network Card

    private func networkCard(_ vm: SettingsViewModel) -> some View {
        ExpandableSettingsCard(
            icon: "antenna.radiowaves.left.and.right",
            title: String(localized: "Network Connectivity"),
            isExpanded: Binding(get: { vm.isNetworkExpanded }, set: { vm.isNetworkExpanded = $0 })
        ) {
            VStack(alignment: .leading, spacing: 12) {
                Text("Configure network interfaces and connection settings for Reticulum.")
                    .font(.caption)
                    .foregroundStyle(Theme.textSecondary)

                HStack {
                    Text("Status:")
                        .font(.subheadline)
                        .foregroundStyle(Theme.textSecondary)

                    Circle()
                        .fill(vm.isConnected ? Theme.success : Theme.error)
                        .frame(width: 8, height: 8)

                    Text(vm.isConnected ? "Connected" : "Disconnected")
                        .font(.subheadline)
                        .foregroundStyle(vm.isConnected ? Theme.success : Theme.error)
                }

                if vm.isConnected {
                    HStack(alignment: .top) {
                        Text("Interfaces:")
                            .font(.subheadline)
                            .foregroundStyle(Theme.textSecondary)

                        Text(vm.connectedInterface)
                            .font(.subheadline)
                            .foregroundStyle(Theme.textPrimary)
                            .fixedSize(horizontal: false, vertical: true)
                    }
                }

                Divider()
                    .padding(.vertical, 4)

                // View Network Status Button
                Button(action: {
                    showNetworkStatus = true
                }) {
                    HStack(spacing: 8) {
                        Image(systemName: "chart.bar.xaxis")
                            .font(.system(size: 14, weight: .medium))
                        Text("View Network Status")
                            .font(.system(size: 15, weight: .medium))
                    }
                    .foregroundStyle(.white)
                    .frame(maxWidth: .infinity)
                    .padding(.vertical, 12)
                    .background(Theme.accentColor)
                    .clipShape(RoundedRectangle(cornerRadius: Theme.cornerRadiusMedium))
                }
                .accessibilityIdentifier("settings_network_status")

                // Manage Interfaces Button
                Button(action: {
                    openInterfaceManagement()
                }) {
                    HStack(spacing: 8) {
                        Image(systemName: "gearshape")
                            .font(.system(size: 14, weight: .medium))
                        Text("Manage Interfaces")
                            .font(.system(size: 15, weight: .medium))
                    }
                    .foregroundStyle(Theme.textPrimary)
                    .frame(maxWidth: .infinity)
                    .padding(.vertical, 12)
                    .background(Theme.backgroundTertiary)
                    .clipShape(RoundedRectangle(cornerRadius: Theme.cornerRadiusMedium))
                }
                .accessibilityIdentifier("settings_manage_interfaces")

                // BLE Connections Button
                Button(action: {
                    showBLEConnections = true
                }) {
                    HStack(spacing: 8) {
                        if let ch = MaterialDesignIcons.character(for: "bluetooth") {
                            Text(String(ch))
                                .font(.custom(MaterialDesignIcons.fontName, size: 14))
                        } else {
                            Image(systemName: "antenna.radiowaves.left.and.right")
                                .font(.system(size: 14, weight: .medium))
                        }
                        Text("BLE Connections")
                            .font(.system(size: 15, weight: .medium))
                    }
                    .foregroundStyle(Theme.textPrimary)
                    .frame(maxWidth: .infinity)
                    .padding(.vertical, 12)
                    .background(Theme.backgroundTertiary)
                    .clipShape(RoundedRectangle(cornerRadius: Theme.cornerRadiusMedium))
                }

            }
        }
    }

    // MARK: - Advanced Section

    /// Section header above the Advanced cards (Transport Mode for now).
    /// Pure visual grouping — the cards below it are still independent
    /// `ExpandableSettingsCard`s, this just signals "you are leaving the
    /// common-toggles area".
    private var advancedSectionHeader: some View {
        HStack {
            Text("ADVANCED")
                .font(.caption)
                .fontWeight(.semibold)
                .foregroundStyle(Theme.textSecondary)
                .tracking(0.5)
            Spacer()
        }
        .padding(.top, 16)
        .padding(.horizontal, 4)
    }

    // MARK: - Transport Mode Card

    private func transportModeCard(_ vm: SettingsViewModel) -> some View {
        ExpandableSettingsCard(
            icon: "point.3.connected.trianglepath.dotted",
            title: "Transport Mode",
            isExpanded: Binding(get: { vm.isTransportExpanded }, set: { vm.isTransportExpanded = $0 }),
            toggle: Binding(get: { vm.isTransportEnabled }, set: { newValue in
                vm.isTransportEnabled = newValue
                vm.saveSettings()
                Task {
                    let outcome = await appServices.restartPythonBackend()
                    switch outcome {
                    case .applied: break
                    case .skipped:
                        transportChangeNotice = "Transport Mode is saved and will apply when Reticulum starts."
                    case .failed:
                        transportChangeNotice = "Transport Mode is saved, but Reticulum could not restart. Close and reopen Columba to retry."
                    }
                }
            })
        ) {
            // Copy kept verbatim with Columba Android's AdvancedCard so the
            // two clients describe Transport Node identically. Update both
            // sides together if either changes.
            Text("Forward traffic for the mesh network. When disabled, this device will only handle its own traffic and won't relay messages for other peers. It's generally not recommended for mobile devices to be transport nodes. They are less likely to maintain a fixed position in the network, and thus can negatively impact multihop routing. Enabling this will increase data usage and battery drain. However, in a BLE-only mesh, it's required for multi-hop messaging.")
                .font(.caption)
                .foregroundStyle(Theme.textSecondary)
                .fixedSize(horizontal: false, vertical: true)

            Text("Toggling restarts Reticulum (~1-2s offline).")
                .font(.caption2)
                .foregroundStyle(Theme.textSecondary.opacity(0.7))
        }
    }

    // MARK: - Announce Filtering Card

    /// Save + restart for a restart-gated announce-filter change. RNS reads
    /// `[filter]` at `Reticulum.__init__`, so every control on this card
    /// rewrites the config and bounces the backend — same contract as the
    /// Transport Mode master above, reusing its notice alert state.
    private func applyAnnounceFilterChange(_ vm: SettingsViewModel, label: String) {
        vm.saveSettings()
        Task {
            let outcome = await appServices.restartPythonBackend()
            switch outcome {
            case .applied: break
            case .skipped:
                transportChangeNotice = "\(label) is saved and will apply when Reticulum starts."
            case .failed:
                transportChangeNotice = "\(label) is saved, but Reticulum could not restart. Close and reopen Columba to retry."
            }
        }
    }

    /// Validate + persist the hop dialog draft. Invalid or out-of-range input
    /// discards the change (old value kept, no restart) — mirrors Android's
    /// HopLimitDialog. Bound outside the `if let vm` body scope, so the view
    /// model is re-unwrapped here.
    private func commitHopDraft() {
        guard let hops = Int(hopDraft), (0...128).contains(hops),
              let vm = viewModel, hops != vm.announceFilterMaxHops else { return }
        vm.announceFilterMaxHops = hops
        applyAnnounceFilterChange(vm, label: "Max Announce Hops")
    }

    private func announceFilterCard(_ vm: SettingsViewModel) -> some View {
        ExpandableSettingsCard(
            icon: "line.3.horizontal.decrease.circle",
            title: "Announce Filtering",
            isExpanded: Binding(get: { vm.isAnnounceFilterExpanded }, set: { vm.isAnnounceFilterExpanded = $0 }),
            toggle: Binding(get: { vm.isAnnounceFilterEnabled }, set: { newValue in
                vm.isAnnounceFilterEnabled = newValue
                applyAnnounceFilterChange(vm, label: "Announce Filtering")
            })
        ) {
            // Copy mirrors Columba Android's announce-filter strings
            // (settings_announce_filter_*) so both clients describe the RNS
            // ingress filter identically. Update both sides together.
            Text("Unlisted announce types are dropped at the interface edge, before further processing.")
                .font(.caption)
                .foregroundStyle(Theme.textSecondary)
                .fixedSize(horizontal: false, vertical: true)

            Text("Always received: Peers (LXMF delivery), Relays (LXMF propagation nodes).")
                .font(.caption)
                .foregroundStyle(Theme.textSecondary)
                .fixedSize(horizontal: false, vertical: true)

            // Sub-controls only matter while the master gate is on — hidden
            // when off so the card offers no dead switches.
            if vm.isAnnounceFilterEnabled {
                subToggleRow(
                    title: "Sites (NomadNetwork Node)",
                    subtitle: "Needed for discovering NomadNet sites to browse",
                    isOn: Binding(get: { vm.isAnnounceFilterAllowNodes }, set: { newValue in
                        vm.isAnnounceFilterAllowNodes = newValue
                        applyAnnounceFilterChange(vm, label: "Announce Filtering")
                    })
                )

                subToggleRow(
                    title: "Voice Calls",
                    subtitle: "Needed for discovering audio destinations to call",
                    isOn: Binding(get: { vm.isAnnounceFilterAllowCalls }, set: { newValue in
                        vm.isAnnounceFilterAllowCalls = newValue
                        applyAnnounceFilterChange(vm, label: "Announce Filtering")
                    })
                )

                VStack(alignment: .leading, spacing: 2) {
                    Button {
                        hopDraft = String(vm.announceFilterMaxHops)
                        showHopDialog = true
                    } label: {
                        HStack {
                            Text("Max Announce Hops")
                                .font(.subheadline)
                                .foregroundStyle(Theme.textPrimary)
                            Spacer()
                            Text(vm.announceFilterMaxHops == 0 ? "Unlimited" : "\(vm.announceFilterMaxHops) hops")
                                .font(.subheadline)
                                .foregroundStyle(Theme.textSecondary)
                        }
                    }
                    .buttonStyle(.plain)
                    Text("Announces heard beyond this many hops are dropped before any further processing. 0 = unlimited, max 128.")
                        .font(.caption)
                        .foregroundStyle(Theme.textSecondary)
                        .fixedSize(horizontal: false, vertical: true)
                }
                .padding(.vertical, 2)
            }

            Text("Toggling restarts Reticulum (~1-2s offline).")
                .font(.caption2)
                .foregroundStyle(Theme.textSecondary.opacity(0.7))
        }
    }

    // MARK: - Background Transport Card
    //
    // The card is shown whenever `appServices.tunnelManager` is wired; both
    // hosting modes create it (foreground startup wires it for VPN teardown).
    // Foreground-only hosting keeps the mode chooser but hides tunnel status
    // and Start/Stop controls.

    @ViewBuilder
    private func reticulumNetworkCard() -> some View {
        if let tunnel = appServices.tunnelManager {
            ExpandableSettingsCard(
                icon: "antenna.radiowaves.left.and.right.circle.fill",
                title: String(localized: "Reticulum Network Hosting"),
                isExpanded: $isReticulumExpanded
            ) {
                VStack(alignment: .leading, spacing: 14) {
                    // Mode + status: title/subtitle on the left, a status pill on
                    // the right (background mode only — foreground runs in-app).
                    HStack(alignment: .top, spacing: 12) {
                        VStack(alignment: .leading, spacing: 4) {
                            Text(appServices.hostingMode == .networkExtension
                                 ? String(localized: "Background hosting")
                                 : String(localized: "Foreground only"))
                                .font(.headline)
                                .foregroundStyle(Theme.textPrimary)
                            Text(reticulumModeSubtitle)
                                .font(.caption)
                                .foregroundStyle(Theme.textSecondary)
                                .fixedSize(horizontal: false, vertical: true)
                        }
                        Spacer(minLength: 12)
                        if appServices.hostingMode == .networkExtension {
                            reticulumStatusPill(tunnel)
                        }
                    }

                    // Start/Stop the tunnel (background mode only).
                    if appServices.hostingMode == .networkExtension {
                        Button {
                            guard !isReticulumActionWorking else { return }
                            isReticulumActionWorking = true
                            let stopping = reticulumIsOn(tunnel)
                            Task {
                                defer { isReticulumActionWorking = false }
                                do {
                                    if stopping { try await tunnel.disable() }
                                    else { try await tunnel.install(seconds: 120); try await tunnel.start(seconds: 120) }
                                } catch {
                                    DiagLog.log("[RNS-CARD] start/stop failed: \(error.localizedDescription)")
                                }
                            }
                        } label: {
                            HStack(spacing: 8) {
                                if isReticulumActionWorking {
                                    ProgressView()
                                } else {
                                    Image(systemName: reticulumIsOn(tunnel) ? "stop.fill" : "play.fill")
                                        .font(.system(size: 13, weight: .semibold))
                                }
                                Text(reticulumIsOn(tunnel)
                                     ? String(localized: "Stop")
                                     : String(localized: "Start"))
                                    .font(.system(size: 15, weight: .medium))
                            }
                            .foregroundStyle(reticulumIsOn(tunnel) ? Theme.textPrimary : .white)
                            .frame(maxWidth: .infinity)
                            .padding(.vertical, 12)
                            .background(reticulumIsOn(tunnel) ? Theme.backgroundTertiary : Theme.accentColor)
                            .clipShape(RoundedRectangle(cornerRadius: Theme.cornerRadiusMedium))
                        }
                        .buttonStyle(.plain)
                        .disabled(isReticulumActionWorking || NodeHostingMode.selected != appServices.hostingMode)
                    }

                    // Full-width "Learn more & set up" button — opens the full
                    // VPN + hosting explainer and mode chooser.
                    Button {
                        showReticulumExplainer = true
                    } label: {
                        HStack(spacing: 8) {
                            Image(systemName: "info.circle")
                                .font(.system(size: 14, weight: .medium))
                            Text(String(localized: "Change hosting mode"))
                                .font(.system(size: 15, weight: .medium))
                        }
                        .foregroundStyle(Theme.textPrimary)
                        .frame(maxWidth: .infinity)
                        .padding(.vertical, 12)
                        .background(Theme.backgroundTertiary)
                        .clipShape(RoundedRectangle(cornerRadius: Theme.cornerRadiusMedium))
                    }
                    .buttonStyle(.plain)
                }
            }
            .sheet(isPresented: $showReticulumExplainer) {
                BackgroundTransportView(tunnel: tunnel, activeHost: appServices.hostingMode) {
                    showReticulumExplainer = false
                }
            }
        }
    }

    private func reticulumStatusLabel(_ tunnel: TunnelManager) -> String {
        switch tunnel.status {
        case .connected: return String(localized: "Running")
        case .connecting: return String(localized: "Starting…")
        case .reasserting: return String(localized: "Reconnecting…")
        case .disconnecting: return String(localized: "Stopping…")
        case .invalid: return String(localized: "Not configured")
        case .disconnected: return String(localized: "Stopped")
        @unknown default: return tunnel.isEnabled ? String(localized: "Enabled") : String(localized: "Stopped")
        }
    }

    private func reticulumStatusColor(_ tunnel: TunnelManager) -> Color {
        switch tunnel.status {
        case .connected: return Theme.success
        case .connecting, .reasserting, .disconnecting: return Theme.warning
        case .invalid: return Theme.error
        case .disconnected: return Theme.textSecondary
        @unknown default: return Theme.textSecondary
        }
    }

    /// One-line context under the mode title — this is the VPN/hosting explainer
    /// that was stripped from the card when it was renamed from "Background
    /// Transport". The full two-paragraph explanation still lives in the
    /// explainer sheet; this keeps the card from reading like a bare status dump.
    private var reticulumModeSubtitle: String {
        if appServices.hostingMode == .networkExtension {
            return String(localized: "Runs Reticulum in the background via a local VPN configuration. Only Columba's own traffic uses it — other apps are not routed.")
        } else {
            return String(localized: "Reticulum runs inside Columba and stops when iOS suspends the app. Use this if you'd rather not use a local VPN.")
        }
    }

    /// Pill rendering the tunnel's live status (label + tint dot), matching the
    /// status-badge idiom used across the other settings cards.
    @ViewBuilder
    private func reticulumStatusPill(_ tunnel: TunnelManager) -> some View {
        HStack(spacing: 6) {
            Circle()
                .fill(reticulumStatusColor(tunnel))
                .frame(width: 8, height: 8)
            Text(reticulumStatusLabel(tunnel))
                .font(.caption.weight(.medium))
                .foregroundStyle(reticulumStatusColor(tunnel))
        }
        .padding(.horizontal, 10)
        .padding(.vertical, 6)
        .background(reticulumStatusColor(tunnel).opacity(0.14))
        .clipShape(Capsule())
    }

    /// Whether the card's action button should present the "Stop" (disable)
    /// affordance. Mirrors the explainer sheet's `isEnabledState`: the tunnel
    /// counts as "on" whenever it is connected, mid-connect, reasserting, or
    /// tearing down - so a user can cancel a slow connect / in-progress stop
    /// instead of being stuck on "Start". (A bare `isRunning` is only true for
    /// `.connected`, which hides the stop action during `.connecting` /
    /// `.reasserting` - the gap PR #217's removed explainer button used to cover.)
    private func reticulumIsOn(_ tunnel: TunnelManager) -> Bool {
        switch tunnel.status {
        case .connected, .connecting, .reasserting, .disconnecting:
            return true
        case .disconnected, .invalid:
            return false
        @unknown default:
            return tunnel.isEnabled
        }
    }

    // MARK: - Identity Card

    private func identityCard(_ vm: SettingsViewModel) -> some View {
        ExpandableSettingsCard(
            icon: "person.fill",
            title: "Identity",
            isExpanded: Binding(get: { vm.isIdentityExpanded }, set: { vm.isIdentityExpanded = $0 })
        ) {
            VStack(alignment: .leading, spacing: 12) {
                Text("View and share your identity, edit your display name, and manage QR codes for contact sharing.")
                    .font(.caption)
                    .foregroundStyle(Theme.textSecondary)

                Text("Create and manage multiple identities for different contexts (work, personal, anonymous).")
                    .font(.caption)
                    .foregroundStyle(Theme.textSecondary)

                if !vm.activeIdentityName.isEmpty {
                    HStack(spacing: 6) {
                        Circle()
                            .fill(Theme.accentColor)
                            .frame(width: 8, height: 8)
                        Text("Active: \(vm.activeIdentityName)")
                            .font(.subheadline.weight(.medium))
                            .foregroundStyle(Theme.accentColor)
                    }
                }

                // View My Identity Button
                Button(action: { showMyIdentity = true }) {
                    HStack(spacing: 8) {
                        Image(systemName: "qrcode")
                            .font(.system(size: 14, weight: .medium))
                        Text("View My Identity")
                            .font(.system(size: 15, weight: .medium))
                    }
                    .foregroundStyle(.white)
                    .frame(maxWidth: .infinity)
                    .padding(.vertical, 12)
                    .background(Theme.accentColor)
                    .clipShape(RoundedRectangle(cornerRadius: Theme.cornerRadiusMedium))
                }

                // Manage Identities Button
                Button(action: { showManageIdentities = true }) {
                    HStack(spacing: 8) {
                        Image(systemName: "gearshape")
                            .font(.system(size: 14, weight: .medium))
                        Text("Manage Identities")
                            .font(.system(size: 15, weight: .medium))
                    }
                    .foregroundStyle(Theme.textPrimary)
                    .frame(maxWidth: .infinity)
                    .padding(.vertical, 12)
                    .background(Theme.backgroundTertiary)
                    .clipShape(RoundedRectangle(cornerRadius: Theme.cornerRadiusMedium))
                }
            }
        }
    }

    // MARK: - Privacy Card

    private func privacyCard(_ vm: SettingsViewModel) -> some View {
        ExpandableSettingsCard(
            icon: "shield.fill",
            title: "Privacy",
            isExpanded: Binding(get: { vm.isPrivacyExpanded }, set: { vm.isPrivacyExpanded = $0 })
        ) {
            VStack(alignment: .leading, spacing: 12) {
                Toggle(String(localized: "Messages from contacts only"), isOn: Binding(
                    get: { vm.blockUnknownSenders },
                    set: { newValue in
                        vm.blockUnknownSenders = newValue
                        vm.saveSettings()
                    }
                ))
                .font(.subheadline)
                .foregroundStyle(Theme.textSecondary)
                .toggleStyle(AccentToggleStyle())

                Text(vm.blockUnknownSenders
                    ? String(localized: "Only contacts can message you. Messages from unknown senders are silently discarded.")
                    : String(localized: "Anyone can send you messages, including unknown senders."))
                    .font(.caption)
                    .foregroundStyle(Theme.textSecondary)
            }
        }
    }

    // MARK: - Notifications Card

    private func notificationsCard(_ vm: SettingsViewModel) -> some View {
        ExpandableSettingsCard(
            icon: "bell.fill",
            title: "Notifications",
            isExpanded: Binding(get: { vm.isNotificationsExpanded }, set: { vm.isNotificationsExpanded = $0 }),
            toggle: Binding(get: { vm.isNotificationsEnabled }, set: { newValue in
                vm.isNotificationsEnabled = newValue
                vm.saveSettings()
                if newValue {
                    Task { await NotificationService.shared.requestPermission() }
                }
            })
        ) {
            VStack(alignment: .leading, spacing: 12) {
                Text(vm.isNotificationsEnabled
                    ? "Manage notification preferences for messages, announces, and Bluetooth events."
                    : "All notifications are disabled. Enable to receive alerts for messages and events.")
                    .font(.caption)
                    .foregroundStyle(Theme.textSecondary)

                if vm.isNotificationsEnabled {
                    Divider()

                    // Presentation options
                    settingsToggleRow(
                        title: "Message Previews",
                        isOn: Binding(get: { vm.showMessagePreviews }, set: {
                            vm.showMessagePreviews = $0
                            vm.saveSettings()
                        })
                    )

                    settingsToggleRow(
                        title: "Sound",
                        isOn: Binding(get: { vm.playSounds }, set: {
                            vm.playSounds = $0
                            vm.saveSettings()
                        })
                    )

                    Divider()

                    Text("Notification Types")
                        .font(.subheadline.weight(.medium))
                        .foregroundStyle(Theme.textPrimary)

                    notificationTypeRow(
                        icon: "envelope.fill",
                        title: "Received Message",
                        description: "Notify when you receive a new message",
                        isOn: Binding(get: { vm.notifyReceivedMessage }, set: {
                            vm.notifyReceivedMessage = $0
                            vm.saveSettings()
                        })
                    )

                    notificationTypeRow(
                        icon: "star.fill",
                        title: "Message from Saved Peer",
                        description: "Only notify for messages from saved contacts",
                        isOn: Binding(get: { vm.notifyReceivedMessageFavorite }, set: {
                            vm.notifyReceivedMessageFavorite = $0
                            vm.saveSettings()
                        })
                    )

                    notificationTypeRow(
                        icon: "antenna.radiowaves.left.and.right",
                        title: "Heard Announce",
                        description: "Notify when you hear a new peer announce",
                        isOn: Binding(get: { vm.notifyHeardAnnounce }, set: {
                            vm.notifyHeardAnnounce = $0
                            vm.saveSettings()
                        })
                    )

                    if vm.notifyHeardAnnounce {
                        notificationTypeRow(
                            icon: "location.fill",
                            title: "Direct Only",
                            description: "Only direct (1-hop) announces",
                            isOn: Binding(get: { vm.notifyAnnounceDirectOnly }, set: {
                                vm.notifyAnnounceDirectOnly = $0
                                vm.saveSettings()
                            }),
                            indented: true
                        )

                        notificationTypeRow(
                            icon: "wifi.slash",
                            title: "Exclude TCP",
                            description: "Skip announces via TCP interfaces",
                            isOn: Binding(get: { vm.notifyAnnounceExcludeTcp }, set: {
                                vm.notifyAnnounceExcludeTcp = $0
                                vm.saveSettings()
                            }),
                            indented: true
                        )
                    }

                    notificationTypeRow(
                        icon: "antenna.radiowaves.left.and.right.circle.fill",
                        title: "BLE Peer Connected",
                        description: "Notify when a Bluetooth LE peer connects",
                        isOn: Binding(get: { vm.notifyBleConnected }, set: {
                            vm.notifyBleConnected = $0
                            vm.saveSettings()
                        })
                    )

                    notificationTypeRow(
                        icon: "antenna.radiowaves.left.and.right.slash",
                        title: "BLE Peer Disconnected",
                        description: "Notify when a Bluetooth LE peer disconnects",
                        isOn: Binding(get: { vm.notifyBleDisconnected }, set: {
                            vm.notifyBleDisconnected = $0
                            vm.saveSettings()
                        })
                    )
                }
            }
        }
    }

    private func notificationTypeRow(
        icon: String,
        title: String,
        description: String,
        isOn: Binding<Bool>,
        indented: Bool = false
    ) -> some View {
        HStack(spacing: 10) {
            Image(systemName: icon)
                .font(.system(size: 16))
                .foregroundStyle(Theme.accentColor)
                .frame(width: 24)

            VStack(alignment: .leading, spacing: 2) {
                Text(title)
                    .font(.subheadline)
                    .foregroundStyle(Theme.textPrimary)
                Text(description)
                    .font(.caption2)
                    .foregroundStyle(Theme.textSecondary)
            }

            Spacer()

            Toggle("", isOn: isOn)
                .labelsHidden()
                .tint(Theme.accentColor)
        }
        .padding(.leading, indented ? 24 : 0)
    }

    // MARK: - Auto Announce Card

    private func autoAnnounceCard(_ vm: SettingsViewModel) -> some View {
        ExpandableSettingsCard(
            icon: "antenna.radiowaves.left.and.right",
            title: "Auto Announce",
            isExpanded: Binding(get: { vm.isAutoAnnounceExpanded }, set: { vm.isAutoAnnounceExpanded = $0 }),
            toggle: Binding(get: { vm.isAutoAnnounceEnabled }, set: { newValue in
                vm.isAutoAnnounceEnabled = newValue
                vm.saveSettings()
                vm.syncAutoAnnounce()
            })
        ) {
            VStack(alignment: .leading, spacing: 12) {
                Text("Automatically announce your presence on the network at regular intervals. This helps other peers discover you.")
                    .font(.caption)
                    .foregroundStyle(Theme.textSecondary)

                if vm.isAutoAnnounceEnabled {
                    // Granular trigger toggles. All gated behind the master
                    // above; turning all three off effectively suppresses
                    // every automatic announce (manual still works).
                    VStack(alignment: .leading, spacing: 8) {
                        Text("Triggers")
                            .font(.subheadline.weight(.semibold))
                            .foregroundStyle(Theme.textPrimary)

                        subToggleRow(
                            title: "On interval",
                            subtitle: "Periodic timer (configurable below)",
                            isOn: Binding(
                                get: { vm.autoAnnounceOnInterval },
                                set: { newValue in
                                    vm.autoAnnounceOnInterval = newValue
                                    vm.saveSettings()
                                    vm.syncAutoAnnounce()
                                }
                            )
                        )

                        subToggleRow(
                            title: "On interface (re)connect",
                            subtitle: "When TCP / RNode interfaces reach connected",
                            isOn: Binding(
                                get: { vm.autoAnnounceOnTcpReconnect },
                                set: { newValue in
                                    vm.autoAnnounceOnTcpReconnect = newValue
                                    vm.saveSettings()
                                }
                            )
                        )

                        subToggleRow(
                            title: "On peer spawned",
                            subtitle: "When AutoInterface / BLE / Multipeer accepts a new peer",
                            isOn: Binding(
                                get: { vm.autoAnnounceOnPeerSpawned },
                                set: { newValue in
                                    vm.autoAnnounceOnPeerSpawned = newValue
                                    vm.saveSettings()
                                }
                            )
                        )
                    }
                    .padding(.vertical, 4)

                    // Interval selector — only meaningful when the on-interval
                    // trigger is on.
                    if vm.autoAnnounceOnInterval {
                        VStack(alignment: .leading, spacing: 8) {
                            Text("Announce Interval: \(vm.announceIntervalHours) hour\(vm.announceIntervalHours == 1 ? "" : "s")")
                                .font(.subheadline.weight(.medium))
                                .foregroundStyle(Theme.accentColor)

                            // Preset chips
                            HStack(spacing: 8) {
                                ForEach([1, 3, 6, 12], id: \.self) { hours in
                                    Button {
                                        vm.announceIntervalHours = hours
                                        vm.saveSettings()
                                        vm.syncAutoAnnounce()
                                    } label: {
                                        Text("\(hours)h")
                                            .font(.caption.weight(.medium))
                                            .foregroundStyle(vm.announceIntervalHours == hours ? .white : Theme.textSecondary)
                                            .padding(.horizontal, 14)
                                            .padding(.vertical, 6)
                                            .background(
                                                vm.announceIntervalHours == hours
                                                    ? Theme.accentColor
                                                    : Theme.backgroundTertiary
                                            )
                                            .clipShape(Capsule())
                                    }
                                }
                            }
                        }
                    }

                    // Announce status
                    VStack(alignment: .leading, spacing: 4) {
                        if let last = vm.lastAnnounceTime {
                            HStack(spacing: 4) {
                                Text("Last announce:")
                                    .font(.caption)
                                    .foregroundStyle(Theme.textSecondary)
                                Text(last, style: .relative)
                                    .font(.caption)
                                    .foregroundStyle(Theme.textSecondary)
                                Text("ago")
                                    .font(.caption)
                                    .foregroundStyle(Theme.textSecondary)
                            }
                        } else {
                            Text("No announces sent yet")
                                .font(.caption)
                                .foregroundStyle(Theme.textSecondary)
                        }

                        if let next = vm.nextAnnounceTime, next > Date() {
                            HStack(spacing: 4) {
                                Text("Next announce in:")
                                    .font(.caption.weight(.medium))
                                    .foregroundStyle(Theme.accentColor)
                                Text(next, style: .relative)
                                    .font(.caption.weight(.medium))
                                    .foregroundStyle(Theme.accentColor)
                            }
                        }
                    }

                    // Announce Now button
                    HStack {
                        Spacer()
                        Button {
                            Task { await vm.triggerManualAnnounce() }
                        } label: {
                            HStack(spacing: 6) {
                                if vm.isManualAnnouncing {
                                    ProgressView()
                                        .tint(Theme.accentColor)
                                        .scaleEffect(0.7)
                                } else {
                                    Image(systemName: "paperplane")
                                        .font(.system(size: 13, weight: .medium))
                                }
                                Text(vm.isManualAnnouncing ? "Announcing..." : "Announce Now")
                                    .font(.system(size: 14, weight: .medium))
                            }
                            .foregroundStyle(Theme.accentColor)
                            .padding(.horizontal, 16)
                            .padding(.vertical, 8)
                            .overlay(
                                RoundedRectangle(cornerRadius: 8)
                                    .stroke(Theme.accentColor.opacity(0.5), lineWidth: 1)
                            )
                        }
                        .disabled(vm.isManualAnnouncing)
                    }

                    // Success / error feedback
                    if vm.manualAnnounceSuccess {
                        HStack(spacing: 4) {
                            Spacer()
                            Image(systemName: "checkmark.circle.fill")
                                .font(.caption)
                                .foregroundStyle(Theme.success)
                            Text("Announce sent!")
                                .font(.caption)
                                .foregroundStyle(Theme.success)
                        }
                    }

                    if let error = vm.manualAnnounceError {
                        HStack(spacing: 4) {
                            Spacer()
                            Image(systemName: "exclamationmark.circle.fill")
                                .font(.caption)
                                .foregroundStyle(Theme.error)
                            Text("Error: \(error)")
                                .font(.caption)
                                .foregroundStyle(Theme.error)
                        }
                    }
                }
            }
        }
    }

    /// Generic title + subtitle + trailing-toggle row (Auto Announce triggers,
    /// Announce Filtering options).
    @ViewBuilder
    private func subToggleRow(
        title: String,
        subtitle: String,
        isOn: Binding<Bool>
    ) -> some View {
        HStack(alignment: .top, spacing: 12) {
            VStack(alignment: .leading, spacing: 2) {
                Text(title)
                    .font(.subheadline)
                    .foregroundStyle(Theme.textPrimary)
                Text(subtitle)
                    .font(.caption)
                    .foregroundStyle(Theme.textSecondary)
            }
            Spacer()
            Toggle("", isOn: isOn)
                .labelsHidden()
                .tint(Theme.accentColor)
        }
        .padding(.vertical, 2)
    }

    // MARK: - Location Sharing Card

    private func locationSharingCard(_ vm: SettingsViewModel) -> some View {
        ExpandableSettingsCard(
            icon: "location.fill",
            title: "Location Sharing",
            isExpanded: Binding(get: { vm.isLocationSharingExpanded }, set: { vm.isLocationSharingExpanded = $0 }),
            toggle: Binding(
                get: { vm.isLocationSharingEnabled },
                set: { newValue in
                    #if os(iOS)
                    if !newValue {
                        Task { await appServices.locationSharingManager?.stopAllSharing() }
                    }
                    #endif
                    vm.isLocationSharingEnabled = newValue
                }
            )
        ) {
            VStack(alignment: .leading, spacing: 12) {
                Text("Location sharing is started per-contact from conversations. Turning this off will immediately stop sharing with all contacts.")
                    .font(.caption)
                    .foregroundStyle(Theme.textSecondary)

                #if os(iOS)
                locationPermissionRow()
                #endif

                HStack {
                    Text("Location Precision")
                        .font(.subheadline)
                        .foregroundStyle(Theme.textSecondary)

                    Spacer()

                    Picker("", selection: Binding(
                        get: { vm.locationPrecisionRadius },
                        set: { vm.locationPrecisionRadius = $0; vm.saveSettings() }
                    )) {
                        Text("Precise").tag(0)
                        Text("Neighborhood (~100m)").tag(100)
                        Text("City (~1km)").tag(1000)
                        Text("Region (~10km)").tag(10000)
                    }
                    .pickerStyle(.menu)
                    .tint(Theme.accentColor)
                }

                HStack {
                    Text("Default Duration")
                        .font(.subheadline)
                        .foregroundStyle(Theme.textSecondary)

                    Spacer()

                    Picker("", selection: Binding(
                        get: { vm.defaultSharingDuration },
                        set: { vm.defaultSharingDuration = $0; vm.saveSettings() }
                    )) {
                        ForEach(SharingDuration.allCases) { duration in
                            Text(duration.rawValue).tag(duration.rawValue)
                        }
                    }
                    .pickerStyle(.menu)
                    .tint(Theme.accentColor)
                }
            }
        }
    }

    #if os(iOS)
    /// Mirror of Columba-Android's location-card permission row
    /// (`LocationSharingCard.kt:155-211`): a single line showing the current
    /// CLLocationManager authorization status colour-coded — primary when
    /// `.authorizedAlways`, tertiary when `.authorizedWhenInUse`, error
    /// when `.denied` / `.restricted`. Tapping triggers the in-app
    /// `requestWhenInUseAuthorization()` system prompt when status is
    /// `.notDetermined`, otherwise opens the system Settings deep link
    /// (only path to flip the answer from `.denied` or to escalate to
    /// `.authorizedAlways`). Reads `authorizationStatus` straight off the
    /// `@Observable` LocationSharingManager so the row re-renders the
    /// moment the user changes the answer in Settings and returns.
    @ViewBuilder
    private func locationPermissionRow() -> some View {
        let status = appServices.locationSharingManager?.authorizationStatus ?? .notDetermined
        let (title, subtitle, color) = locationStatusDisplay(status)
        Button(action: { handleLocationPermissionTap(status: status) }) {
            HStack(spacing: 10) {
                Image(systemName: "location.fill")
                    .font(.system(size: 14, weight: .semibold))
                    .foregroundStyle(color)
                    .frame(width: 18)
                VStack(alignment: .leading, spacing: 2) {
                    Text(title)
                        .font(.subheadline)
                        .foregroundStyle(Theme.textPrimary)
                    Text(subtitle)
                        .font(.caption2)
                        .foregroundStyle(Theme.textSecondary)
                }
                Spacer()
                Image(systemName: "chevron.right")
                    .font(.system(size: 11, weight: .semibold))
                    .foregroundStyle(Theme.textSecondary)
            }
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .accessibilityIdentifier("location_permission_row")
    }

    private func locationStatusDisplay(_ status: CLAuthorizationStatus) -> (String, String, Color) {
        switch status {
        case .authorizedAlways:
            return ("Location: Always", "Tap to change in Settings", .green)
        case .authorizedWhenInUse:
            return ("Location: While Using App", "Tap to enable Always (for background sharing)", .orange)
        case .denied:
            return ("Location: Denied", "Tap to grant in Settings", .red)
        case .restricted:
            return ("Location: Restricted", "Restricted by parental controls / MDM", .red)
        case .notDetermined:
            return ("Location: Not Requested", "Tap to grant permission", Theme.textSecondary)
        @unknown default:
            return ("Location: Unknown", "Unrecognised authorization state", Theme.textSecondary)
        }
    }

    private func handleLocationPermissionTap(status: CLAuthorizationStatus) {
        switch status {
        case .notDetermined:
            // Trigger the system "Allow / Don't Allow" prompt directly. Any
            // subsequent change flows back through
            // locationManagerDidChangeAuthorization → @Observable refresh.
            appServices.locationSharingManager?.requestPermission()
        default:
            // For every other state — denied, while-using (wants Always),
            // always (wants to revoke) — the answer is only changeable
            // through the system Settings app. iOS treats a second
            // requestWhenInUseAuthorization() call as a no-op after the
            // first decision, so we have to send the user out.
            if let url = URL(string: UIApplication.openSettingsURLString) {
                UIApplication.shared.open(url)
            }
        }
    }
    #endif

    // MARK: - Map Sources Card

    private func mapSourcesCard(_ vm: SettingsViewModel) -> some View {
        ExpandableSettingsCard(
            icon: "map.fill",
            title: "Map Sources",
            isExpanded: Binding(get: { vm.isMapSourcesExpanded }, set: { vm.isMapSourcesExpanded = $0 })
        ) {
            VStack(alignment: .leading, spacing: 12) {
                settingsToggleRow(
                    title: "HTTP Map Tiles",
                    isOn: Binding(
                        get: { vm.mapHttpEnabled },
                        set: {
                            vm.mapHttpEnabled = $0
                            vm.saveSettings()
                        }
                    )
                )

                Text("When enabled, map tiles are fetched from OpenFreeMap via HTTP. When disabled, only downloaded offline maps are shown.")
                    .font(.caption)
                    .foregroundStyle(Theme.textSecondary)

                settingsToggleRow(
                    title: "Discovered Interfaces",
                    isOn: Binding(
                        get: { vm.mapShowInterfaces },
                        set: {
                            vm.mapShowInterfaces = $0
                            vm.saveSettings()
                        }
                    )
                )

                Text("When enabled, discovered interfaces that announced a location appear as pins on the map.")
                    .font(.caption)
                    .foregroundStyle(Theme.textSecondary)
            }
        }
    }

    // MARK: - Delivery & Retrieval Card

    private func deliveryRetrievalCard(_ vm: SettingsViewModel) -> some View {
        ExpandableSettingsCard(
            icon: "arrow.triangle.swap",
            title: "Message Delivery & Retrieval",
            isExpanded: Binding(get: { vm.isDeliveryRetrievalExpanded }, set: { vm.isDeliveryRetrievalExpanded = $0 })
        ) {
            VStack(alignment: .leading, spacing: 12) {
                Text("Configure how messages are sent and retrieved from propagation nodes.")
                    .font(.caption)
                    .foregroundStyle(Theme.textSecondary)


                Divider()
                    .padding(.vertical, 4)

                Text("INCOMING MESSAGE CAP")
                    .font(.caption2)
                    .fontWeight(.semibold)
                    .foregroundStyle(Theme.textSecondary)

                VStack(alignment: .leading, spacing: 8) {
                    HStack {
                        Text("Incoming Size Limit")
                            .font(.subheadline)
                            .foregroundStyle(Theme.textSecondary)

                        Spacer()

                        Picker("", selection: Binding(
                            get: { vm.incomingMessageSizeLimitKB },
                            set: {
                                vm.incomingMessageSizeLimitKB = SettingsRepository.IncomingMessageSizeLimit.normalize($0)
                                Task { await vm.saveDeliverySettings() }
                            }
                        )) {
                            ForEach(Self.incomingMessageCapPresets, id: \.kb) { preset in
                                Text(preset.title).tag(preset.kb)
                            }
                            if !Self.incomingMessageCapPresets.contains(where: {
                                $0.kb == vm.incomingMessageSizeLimitKB
                            }) {
                                Text("Custom (\(vm.incomingMessageSizeLimitKB) KB)")
                                    .tag(vm.incomingMessageSizeLimitKB)
                            }
                        }
                        .pickerStyle(.menu)
                        .tint(Theme.accentColor)
                    }

                    Text("Applies to packed incoming LXMF messages on this device. Oversized direct messages are rejected; oversized propagated messages remain on the relay until the cap is raised.")
                        .font(.caption)
                        .foregroundStyle(Theme.textSecondary)
                }

                // Default Delivery Method
                HStack {
                    Text("Default Method")
                        .font(.subheadline)
                        .foregroundStyle(Theme.textSecondary)

                    Spacer()

                    Picker("", selection: Binding(
                        get: { vm.defaultDeliveryMethod },
                        set: {
                            vm.defaultDeliveryMethod = $0
                            Task { await vm.saveDeliverySettings() }
                        }
                    )) {
                        Text("Direct").tag("direct")
                        Text("Propagated").tag("propagated")
                    }
                    .pickerStyle(.menu)
                    .tint(Theme.accentColor)
                }

                // Retry via Relay toggle
                settingsToggleRow(
                    title: "Retry via Relay",
                    isOn: Binding(
                        get: { vm.retryViaRelay },
                        set: {
                            vm.retryViaRelay = $0
                            Task { await vm.saveDeliverySettings() }
                        }
                    )
                )

                if (vm.defaultDeliveryMethod == "propagated" || vm.retryViaRelay),
                   appServices.propagationManager?.selectedNodeHash == nil {
                    Label {
                        Text("Select a relay before using propagation")
                    } icon: {
                        Image(systemName: "exclamationmark.triangle.fill")
                    }
                    .font(.caption)
                    .foregroundStyle(.orange)
                }

                Divider()
                    .padding(.vertical, 4)

                // RELAY SELECTION
                Text("RELAY SELECTION")
                    .font(.caption2)
                    .fontWeight(.semibold)
                    .foregroundStyle(Theme.textSecondary)

                settingsToggleRow(
                    title: "Auto-select Relay",
                    isOn: Binding(
                        get: { vm.autoSelectRelay },
                        set: {
                            vm.autoSelectRelay = $0
                            Task { await vm.saveDeliverySettings() }
                        }
                    )
                )

                // Current relay display
                HStack {
                    Text("Current Relay:")
                        .font(.subheadline)
                        .foregroundStyle(Theme.textSecondary)

                    Spacer()

                    Text(appServices.propagationManager?.selectedNodeName ?? "None")
                        .font(.subheadline)
                        .foregroundStyle(
                            appServices.propagationManager?.selectedNodeName != nil
                                ? Theme.textPrimary
                                : Theme.textSecondary
                        )
                }

                Divider()
                    .padding(.vertical, 4)

                // MESSAGE RETRIEVAL
                Text("MESSAGE RETRIEVAL")
                    .font(.caption2)
                    .fontWeight(.semibold)
                    .foregroundStyle(Theme.textSecondary)

                settingsToggleRow(
                    title: "Auto-retrieve Messages",
                    isOn: Binding(
                        get: { vm.autoRetrieveEnabled },
                        set: {
                            vm.autoRetrieveEnabled = $0
                            Task { await vm.saveDeliverySettings() }
                        }
                    )
                )

                if vm.autoRetrieveEnabled {
                    HStack {
                        Text("Interval")
                            .font(.subheadline)
                            .foregroundStyle(Theme.textSecondary)

                        Spacer()

                        Picker("", selection: Binding(
                            get: { vm.autoRetrieveInterval },
                            set: {
                                vm.autoRetrieveInterval = $0
                                Task { await vm.saveDeliverySettings() }
                            }
                        )) {
                            Text("15 minutes").tag(TimeInterval(900))
                            Text("30 minutes").tag(TimeInterval(1800))
                            Text("1 hour").tag(TimeInterval(3600))
                            Text("3 hours").tag(TimeInterval(10800))
                            Text("6 hours").tag(TimeInterval(21600))
                            Text("12 hours").tag(TimeInterval(43200))
                        }
                        .pickerStyle(.menu)
                        .tint(Theme.accentColor)
                    }

                    Text("iOS treats this as the earliest requested refresh time. Actual background sync timing is system-controlled and may be later.")
                        .font(.caption)
                        .foregroundStyle(Theme.textSecondary)
                        .fixedSize(horizontal: false, vertical: true)
                }

                // Sync Now button
                Button(action: {
                    Task { await vm.syncNow() }
                }) {
                    HStack(spacing: 8) {
                        if vm.isSyncing {
                            ProgressView()
                                .tint(.white)
                                .scaleEffect(0.8)
                        } else {
                            Image(systemName: "arrow.clockwise")
                                .font(.system(size: 14, weight: .medium))
                        }
                        Text(vm.isSyncing ? "Syncing..." : "Sync Now")
                            .font(.system(size: 15, weight: .medium))
                    }
                    .foregroundStyle(.white)
                    .frame(maxWidth: .infinity)
                    .padding(.vertical, 12)
                    .background(Theme.accentColor.opacity(vm.isSyncing ? 0.6 : 1.0))
                    .clipShape(RoundedRectangle(cornerRadius: Theme.cornerRadiusMedium))
                }
                .disabled(vm.isSyncing)

                // Last sync time
                if let lastSync = vm.lastSyncTime {
                    HStack {
                        Text("Last Sync:")
                            .font(.caption)
                            .foregroundStyle(Theme.textSecondary)

                        Text(lastSync, style: .relative)
                            .font(.caption)
                            .foregroundStyle(Theme.textSecondary)

                        Text("ago")
                            .font(.caption)
                            .foregroundStyle(Theme.textSecondary)
                    }
                }

                // Sync error
                if let error = vm.syncError {
                    Text(error)
                        .font(.caption)
                        .foregroundStyle(Theme.error)
                }
            }
        }
    }


    private struct IncomingMessageCapPreset: Identifiable {
        let kb: Int
        let title: String
        var id: Int { kb }
    }

    private static let incomingMessageCapPresets: [IncomingMessageCapPreset] = [
        .init(kb: 1_024, title: "1 MB"),
        .init(kb: 5_120, title: "5 MB"),
        .init(kb: 10_240, title: "10 MB"),
        .init(kb: 25_600, title: "25 MB"),
        .init(kb: 131_072, title: "Unlimited")
    ]

    // MARK: - Onboarding Review

    private var onboardingReviewCard: some View {
        Button {
            Task {
                guard let active = await identityManager.getActiveIdentity() else {
                    onboardingReviewError = "No active identity is available."
                    return
                }
                onboardingReviewIdentity = active
            }
        } label: {
            HStack(spacing: 12) {
                Image(systemName: "rectangle.stack.badge.play")
                    .font(.system(size: 18, weight: .medium))
                    .foregroundStyle(Theme.accentColor)
                    .frame(width: 24, height: 24)

                VStack(alignment: .leading, spacing: 2) {
                    Text("Review Setup Guide")
                        .font(.system(size: 16, weight: .medium))
                        .foregroundStyle(Theme.textPrimary)
                    Text("Reopen onboarding without deleting your identity or messages.")
                        .font(.caption)
                        .foregroundStyle(Theme.textSecondary)
                        .multilineTextAlignment(.leading)
                }

                Spacer()

                Image(systemName: "chevron.right")
                    .font(.system(size: 13, weight: .semibold))
                    .foregroundStyle(Theme.textSecondary)
            }
        }
        .buttonStyle(.plain)
        .padding(16)
        .glassCard()
    }

    // MARK: - Data Migration Card

    private func dataMigrationCard(_ vm: SettingsViewModel) -> some View {
        Button {
            showDataMigration = true
        } label: {
            HStack(spacing: 12) {
                Image(systemName: "arrow.up.arrow.down.circle")
                    .font(.system(size: 18, weight: .medium))
                    .foregroundStyle(Theme.accentColor)
                    .frame(width: 24, height: 24)

                Text("Data Migration")
                    .font(.system(size: 16, weight: .medium))
                    .foregroundStyle(Theme.textPrimary)

                Spacer()

                Image(systemName: "chevron.right")
                    .font(.system(size: 13, weight: .semibold))
                    .foregroundStyle(Theme.textSecondary)
            }
            .padding(.horizontal, 16)
            .padding(.vertical, 14)
            .glassCard()
        }
    }

    // MARK: - Helper Views

    private func settingsToggleRow(title: String, isOn: Binding<Bool>) -> some View {
        HStack {
            Text(title)
                .font(.subheadline)
                .foregroundStyle(Theme.textSecondary)

            Spacer()

            Toggle("", isOn: isOn)
                .toggleStyle(AccentToggleStyle())
                .labelsHidden()
        }
    }

}

// MARK: - Preview

// Note: Preview disabled - requires AppServices and SettingsRepository dependencies
// To preview, use the simulator with the full app.
