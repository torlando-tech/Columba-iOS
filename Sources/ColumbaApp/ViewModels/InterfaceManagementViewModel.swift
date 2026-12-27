//
//  InterfaceManagementViewModel.swift
//  ColumbaApp
//
//  ViewModel for managing Reticulum network interface configurations.
//  Handles interface CRUD operations and connection state tracking.
//

import Foundation
import RNSAPI
import SwiftUI
import os.log

private let logger = Logger(subsystem: "network.columba.Columba", category: "InterfaceManagementVM")

// MARK: - Interface Management ViewModel

/// ViewModel for the interface management screen.
///
/// Manages interface list state, add/edit dialog state, and coordinates
/// with InterfaceRepository for persistence.
@available(iOS 17.0, macOS 14.0, *)
@Observable
public final class InterfaceManagementViewModel: TCPClientWizardSaveSink {

    // MARK: - Dependencies

    private let repository: InterfaceRepository
    private let appServices: AppServices

    // MARK: - List State

    /// All configured interfaces
    public var interfaces: [InterfaceEntity] {
        repository.interfaces
    }

    /// Number of enabled interfaces
    public var enabledCount: Int {
        repository.enabledCount
    }

    /// Total number of interfaces
    public var totalCount: Int {
        repository.totalCount
    }

    /// Whether data is loading
    public var isLoading: Bool = false

    /// Current error message (auto-dismissing)
    public var errorMessage: String?

    /// Current success message (auto-dismissing)
    public var successMessage: String?

    /// Critical state the user MUST see - not a success confirmation, so it is
    /// NOT gated by `requiresExplicitApply` and shows in every hosting mode. Used for
    /// "Saved - applies on the next app relaunch": the change persisted but is
    /// not live, so the user needs the relaunch instruction no matter which
    /// hosting mode they're on. Auto-dismissing, longer than a success toast.
    public var noticeMessage: String?

    /// Generation counter for `showNotice`: each call bumps it, and a
    /// dismissal timer only clears the banner if the generation still matches
    /// its own snapshot - so an earlier identical notice's timer can't clear a
    /// later one (see showNotice). Not UI state, never observed directly.
    private var noticeGeneration: Int = 0

    /// Local Network permission + carrier health for the Auto Discovery
    /// interface (foreground in-process backend only; the NE node in background
    /// hosting owns its sockets and has no such state). nil = not applicable or not yet
    /// evaluated. Drives the compact warning banner on Manage Interfaces.

    /// Whether there are pending changes to apply
    public var hasPendingChanges: Bool = false

    /// The interface entity IDs whose config has been staged (saved in the repo)
    /// but NOT yet applied to the running NE node. Drives the per-entity "staged →
    /// disconnected" badge: a staged-enabled interface is not in the running RNS
    /// node, so its badge must read disconnected (ground truth), not the stale
    /// cached NE state. Cleared by `applyChanges()` once the Apply-triggered
    /// restart makes the node match the staged set. Non-isolated, written by the
    /// non-isolated mutation methods (same pattern as hasPendingChanges).
    private var stagedEntityIDs: Set<String> = []

    /// Whether changes are being applied
    public var isApplyingChanges: Bool = false

    /// Edits are applied through the same hot attach/detach path in either host.
    public var requiresExplicitApply: Bool { false }
    private var applyHint: String { "" }

    private func scheduleAutoApply() {
        Task { @MainActor in
            await applyChanges()
        }
    }

    // MARK: - Dialog State

    /// Whether the add/edit dialog is shown
    public var showConfigSheet: Bool = false

    /// Whether the RNode wizard is shown (uses fullScreenCover to survive BLE pairing dialog)
    public var showRNodeWizard: Bool = false

    /// When true, the RNode wizard is in repair mode: pre-populated from the
    /// existing config like edit mode, but starts at the Device step so the
    /// user re-pairs the Bluetooth bond rather than jumping straight to Review.
    public var rnodeRepairMode: Bool = false

    /// Whether the TCP client wizard is shown (community server picker → review/configure)
    public var showTCPWizard: Bool = false

    /// Interface being edited (nil for new interface)
    public var editingInterface: InterfaceEntity?

    /// Whether the type selector is shown
    public var showTypeSelector: Bool = false

    /// Selection waiting for the type-selector sheet to finish dismissing.
    /// SwiftUI ignores a second modal presentation requested during dismissal,
    /// so routing to a wizard/config sheet must happen from the sheet's onDismiss.
    public var pendingInterfaceTypeSelection: InterfaceType?

    /// Whether the delete confirmation is shown
    public var showDeleteConfirmation: Bool = false

    /// Interface pending deletion
    public var interfaceToDelete: InterfaceEntity?

    // MARK: - Config Form State

    public var configName: String = ""
    public var configType: InterfaceType = .tcpClient
    public var configEnabled: Bool = true
    public var configMode: InterfaceMode = .full

    // TCP Client fields
    public var configTargetHost: String = ""
    public var configTargetPort: String = "4242"
    public var configNetworkName: String = ""
    public var configPassphrase: String = ""
    public var configShowPassphrase: Bool = false

    // TCP Server fields
    public var configListenIp: String = "0.0.0.0"
    public var configListenPort: String = "4242"

    // Auto Interface fields
    public var configAutoGroupId: String = "reticulum"

    // RNode fields
    public var configDeviceName: String = ""
    public var configDeviceIdentifier: UUID?
    public var configFrequency: String = "915000000"
    public var configBandwidth: String = "125000"
    public var configTxPower: String = "17"
    public var configSpreadingFactor: String = "7"
    public var configCodingRate: String = "5"

    // Validation errors
    public var nameError: String?
    public var targetHostError: String?
    public var targetPortError: String?
    public var deviceNameError: String?
    public var frequencyError: String?

    // MARK: - Runtime Status

    /// Interface connection status (interface ID -> status)
    public var interfaceStatus: [String: InterfaceStatus] = [:]

    /// Machine-readable RNode failure reason (interface ID -> reason). Currently only
    /// `"pairing_required"` (a stale Bluetooth bond) is set; nil/absent for every other
    /// interface or state. The interface card keys its Repair action on this.
    public var interfaceStatusReasons: [String: String?] = [:]

    /// Status observation task — polls APP-LOCAL interface state (MPC /
    /// MultipeerConnectivity, Auto, RNode, and the Model-A local TCP/BLE
    /// Compat actors). It does NOT touch the NE: the Model-B BLE badge is
    /// refreshed event-driven via `networkStateChangedObserver` below.
    private var statusObserverTask: Task<Void, Never>?

    /// In-process observer for `NotificationObserver.networkStateChangedInApp`.
    /// The NE PUSHES this on BLE/interface change; we fetch the NE-derived BLE
    /// badge once per notification instead of polling the NE on the 1s timer.
    private var networkStateChangedObserver: NSObjectProtocol?

    /// Latest NE-derived BLE badge values (background hosting only), populated by the
    /// event-driven `refreshNEBackedStatus()` and consumed by the status
    /// loop / `interfaceStatus` write. In background hosting the BLE radio + interface
    /// live across the NE seam, so these are the only source of truth for the
    /// badge; the 1s loop must NOT round-trip the NE to derive them.
    @MainActor private var modelBBLEPeerCount: Int = 0
    @MainActor private var modelBBLEState: InterfaceState = .disconnected

    /// Latest NE-derived PER-RELAY status (background hosting only), keyed by interface entity id,
    /// populated by the event-driven `refreshNEBackedStatus()` and read back by the 1s
    /// status loop. Each `ne-tcp-relay-<id>` interface maps to its own badge so one dead
    /// relay shows "Unreachable" while a reachable one shows "Connected" — the coarse
    /// any-relay-online bool can't express that. NE-push driven (no per-second round-trip).
    @MainActor private var modelBRelayStatuses: [String: InterfaceStatus] = [:]
    /// NE-authoritative RNode badge (background hosting), cached by `refreshNEBackedStatus`. Only drives
    /// the badge when `AppServices.rnodeBadgeFromNE` is on (gated — RISK 1); otherwise the
    /// app-side BLE link owns the RNode badge.
    @MainActor private var modelBRNodeStatus: InterfaceStatus?

    // MARK: - Computed Properties

    /// Whether we're in edit mode (vs add mode)
    public var isEditing: Bool {
        editingInterface != nil
    }

    /// Whether the form is valid
    public var isFormValid: Bool {
        guard !configName.trimmingCharacters(in: .whitespaces).isEmpty else {
            return false
        }

        switch configType {
        case .tcpClient:
            return !configTargetHost.trimmingCharacters(in: .whitespaces).isEmpty
                && isValidPort(configTargetPort)
        case .tcpServer:
            return isValidPort(configListenPort)
        case .rnode:
            return !configDeviceName.trimmingCharacters(in: .whitespaces).isEmpty
                && UInt32(configFrequency) != nil
                && UInt32(configBandwidth) != nil
        default:
            return true
        }
    }

    // MARK: - Initialization

    public init(repository: InterfaceRepository, appServices: AppServices) {
        self.repository = repository
        self.appServices = appServices
        loadInterfaces()
        startStatusObserver()
        startNetworkStateObserver()
    }

    deinit {
        // Tear down the app-local status poll and the NE push observer. The loop
        // also self-exits via its `[weak self]` guard, but cancel explicitly so
        // it stops promptly rather than after the next 1s sleep.
        statusObserverTask?.cancel()
        if let observer = networkStateChangedObserver {
            NotificationCenter.default.removeObserver(observer)
        }
    }

    // MARK: - List Operations

    /// Load interfaces from repository.
    public func loadInterfaces() {
        isLoading = true
        repository.loadInterfaces()
        isLoading = false
    }

    /// Toggle interface enabled state. In background hosting the change is live the moment
    /// it's saved; in foreground hosting it's staged until the user taps "Apply"
    /// (see `requiresExplicitApply` / `applyChanges()`).
    public func toggleInterface(_ interface: InterfaceEntity, enabled: Bool) {
        if interface.type == .rnode, enabled {
            if otherEnabledRNodeExists(excluding: interface.id) {
                showError("This build currently supports one active RNode. Disable the other RNode first.")
                return
            }

        }
        repository.toggleInterface(id: interface.id, enabled: enabled)
        hasPendingChanges = true
        applyRNodeLiveChange(config: interface.config, name: interface.name, enabled: enabled)
        markStaged(interface.id, enabled: enabled)
        showSuccess("\(interface.name) \(enabled ? "enabled" : "disabled")\(applyHint)")
        scheduleAutoApply()
    }

    /// Delete an interface. In background hosting it's removed live; in foreground
    /// hosting the running stack keeps the old interface alive until "Apply" is tapped.
    public func deleteInterface(_ interface: InterfaceEntity) {
        repository.deleteInterface(id: interface.id)
        hasPendingChanges = true
        // Tear down the app-side RNode radio when its interface is removed.
        applyRNodeLiveChange(config: interface.config, name: interface.name, enabled: false)
        markStaged(interface.id, enabled: false)
        showSuccess("Interface deleted\(applyHint)")
        scheduleAutoApply()
    }

    /// Confirm and delete the pending interface.
    public func confirmDelete() {
        guard let interface = interfaceToDelete else { return }
        deleteInterface(interface)
        interfaceToDelete = nil
        showDeleteConfirmation = false
    }

    // MARK: - Add/Edit Dialog

    /// Show the type selector for adding a new interface.
    public func showAddInterface() {
        pendingInterfaceTypeSelection = nil
        showTypeSelector = true
    }

    /// Dismiss the type selector first; the owning view calls
    /// `completePendingInterfaceTypeSelection()` from its `onDismiss` callback.
    public func queueInterfaceTypeSelection(_ type: InterfaceType) {
        pendingInterfaceTypeSelection = type
        showTypeSelector = false
    }

    /// Route only after the selector sheet is fully gone, avoiding competing
    /// sheet/full-screen-cover presentations in the same SwiftUI update cycle.
    public func completePendingInterfaceTypeSelection() {
        guard let type = pendingInterfaceTypeSelection else { return }
        pendingInterfaceTypeSelection = nil
        selectInterfaceType(type)
    }

    /// Select interface type and show config form.
    public func selectInterfaceType(_ type: InterfaceType) {
        showTypeSelector = false
        resetConfigForm()
        configType = type

        // Set default name based on type
        configName = type.displayName

        if type == .rnode {
            showRNodeWizard = true
        } else if type == .tcpClient {
            showTCPWizard = true
        } else {
            showConfigSheet = true
        }
    }

    /// Show config form for editing an existing interface.
    public func showEditInterface(_ interface: InterfaceEntity) {
        editingInterface = interface
        populateConfigForm(from: interface)
        if interface.type == .rnode {
            showRNodeWizard = true
        } else if interface.type == .tcpClient {
            showTCPWizard = true
        } else {
            showConfigSheet = true
        }
    }

    /// Open the RNode wizard in repair mode: pre-populated from the existing
    /// config but starting at the Device step so the user re-pairs the stale
    /// Bluetooth bond. Used by the pairing-required card's Repair button.
    public func showRepairInterface(_ interface: InterfaceEntity) {
        guard interface.type == .rnode else {
            showEditInterface(interface)
            return
        }
        editingInterface = interface
        populateConfigForm(from: interface)
        rnodeRepairMode = true
        showRNodeWizard = true
    }

    /// Dismiss the config sheet.
    public func dismissConfigSheet() {
        showConfigSheet = false
        showRNodeWizard = false
        showTCPWizard = false
        rnodeRepairMode = false
        editingInterface = nil
        resetConfigForm()
    }

    /// Save the current config form.
    public func saveInterface() {
        // Validate
        guard validateForm() else { return }

        // Captured when a NEW interface is created below (the edit path reuses the
        // existing id). Used to stage the badge for the just-saved entity.
        var savedEntityID: String? = nil

        if configType == .rnode, configEnabled {
            if otherEnabledRNodeExists(excluding: editingInterface?.id) {
                showError("This build currently supports one active RNode. Disable the other RNode first.")
                return
            }

        }

        // Build config
        let config = buildInterfaceConfig()

        if let existing = editingInterface {
            // Update existing
            var updated = existing
            updated.name = configName.trimmingCharacters(in: .whitespaces)
            updated.enabled = configEnabled
            updated.mode = configMode
            updated.config = config

            repository.updateInterface(updated)
            showSuccess("Interface updated\(applyHint)")
        } else {
            // Create new
            let newInterface = InterfaceEntity(
                name: configName.trimmingCharacters(in: .whitespaces),
                type: configType,
                enabled: configEnabled,
                mode: configMode,
                config: config
            )

            repository.addInterface(newInterface)
            savedEntityID = newInterface.id
            // RNode bring-up is async (radio in app, RNS in NE); don't claim "added"
            // as if it's connected — the badge + a failure toast report the outcome.
            if configType == .rnode {
                showSuccess("RNode saved — connecting…")
            } else {
                showSuccess("Interface added\(applyHint)")
            }
        }

        hasPendingChanges = true
        // Persist the radio configuration before dismissing resets the form.
        applyRNodeLiveChange(config: config, name: configName, enabled: configEnabled)
        // Stage the badge: mark the saved entity (existing edit's id, or the new
        // entity's id captured above) so the 1s loop + NE push show the ground-truth
        // staged state, not the stale running-node state.
        let stagedID = editingInterface?.id ?? savedEntityID
        if let id = stagedID {
            markStaged(id, enabled: configEnabled)
        }
        dismissConfigSheet()
        scheduleAutoApply()
    }

    /// Save a TCP client interface from the wizard flow.
    ///
    /// Bypasses the form-field validation path (the wizard does its own validation
    /// in `canProceed`) and writes directly through the repository, then triggers
    /// the standard apply-changes pipeline.
    public func saveTCPInterface(
        editing: InterfaceEntity?,
        name: String,
        enabled: Bool,
        mode: InterfaceMode,
        config: TCPClientConfig
    ) {
        let trimmedName = name.trimmingCharacters(in: .whitespaces)
        let interfaceConfig: InterfaceTypeConfig = .tcpClient(config)
        var savedEntityID: String? = nil

        if let existing = editing {
            var updated = existing
            updated.name = trimmedName
            updated.enabled = enabled
            updated.mode = mode
            updated.config = interfaceConfig
            repository.updateInterface(updated)
            savedEntityID = existing.id
            showSuccess("Interface updated\(applyHint)")
        } else {
            let newInterface = InterfaceEntity(
                name: trimmedName,
                type: .tcpClient,
                enabled: enabled,
                mode: mode,
                config: interfaceConfig
            )
            repository.addInterface(newInterface)
            savedEntityID = newInterface.id
            showSuccess("Interface added\(applyHint)")
        }

        hasPendingChanges = true
        if let id = savedEntityID {
            markStaged(id, enabled: enabled)
        }
        dismissConfigSheet()
        // Background hosting: apply immediately (RNS 1.5.5 hot attach/detach).
        // Foreground hosting: the change is staged until the user taps "Apply".
        scheduleAutoApply()
    }

    /// Mark an interface entity as staged (config changed, not yet applied to the
    /// running NE node) and update its badge IMMEDIATELY so the UI reflects the
    /// ground truth without waiting for the 1s status loop - this is what kills
    /// the "briefly connected" flash from the stale cached NE state.
    ///
    /// - enabled: the entity's enabled state AFTER the change. A staged-ENABLED
    ///   entity is not in the running node -> disconnected. A staged-DISABLED
    ///   entity may still be running in the node (the node won't drop it until
    ///   Apply) -> keep the real cached NE state.
    private func markStaged(_ entityID: String, enabled: Bool) {
                stagedEntityIDs.insert(entityID)
        if enabled {
            // Not yet in the running node: it is disconnected, not connecting.
            interfaceStatus[entityID] = .disconnected
        } else {
            // Disable is staged: the running node still has it until Apply. Keep
            // the real cached state (don't force disconnected - it IS connected
            // in RNS right now). The 1s loop will keep showing the cached state
            // because the entity is in stagedEntityIDs but enabled=false means
            // the loop's enabled-filter skips it anyway (it only badges enabled
            // entities). No action needed.
        }
    }

    /// Publish radio settings for the owning node and update the UI mirror.
    private func applyRNodeLiveChange(config: InterfaceTypeConfig, name: String, enabled: Bool) {
        guard case .rnode(let rnodeConfig) = config else { return }
        let trimmedName = name.trimmingCharacters(in: .whitespaces)
        Task { @MainActor in
            do {
                if enabled {
                    try await appServices.startRNodeInterface(config: rnodeConfig, name: trimmedName)
                } else if !otherEnabledRNodeExists() {
                    // Only tear down the shared radio when no enabled RNode remains
                    // (the repo entity is already disabled/removed by this point).
                    await appServices.stopRNodeInterface()
                }
            } catch {
                logger.error("RNode live bring-up failed: \(error.localizedDescription)")
                showError("Couldn't start RNode: \(error.localizedDescription)")
            }
        }
    }

    /// Background hosting currently owns one app-group seam. Foreground in-process
    /// hosting instead uses independent native sessions and checks physical-device identity below.
    private func otherEnabledRNodeExists(excluding id: String? = nil) -> Bool {
        interfaces.contains { $0.type == .rnode && $0.enabled && $0.id != id }
    }

    private func otherEnabledRNodeTargetsSamePhysicalDevice(
        identifier: UUID?,
        name: String,
        excluding id: String? = nil
    ) -> Bool {
        return interfaces.contains { entity in
            guard entity.type == .rnode, entity.enabled, entity.id != id,
                  case .rnode(let config) = entity.config else { return false }
            // Concurrent operation is allowed only when every participant has
            // a stable physical UUID. A legacy name-only target cannot prove
            // that it is distinct from another peripheral.
            guard let identifier,
                  let existingIdentifier = config.deviceIdentifier else { return true }
            return identifier == existingIdentifier
        }
    }

    // MARK: - Apply Changes

    /// Apply pending interface changes to the running Reticulum stack live —
    /// no restart, no relaunch.
    ///
    /// RNS attaches/detaches interfaces on a running `Transport` (the same
    /// primitive its interface-discovery autoconnect uses), so changing the
    /// `[interfaces]` set does NOT require a full `RNS.Reticulum(...)` re-init.
    /// `AppServices.applyInterfaceChanges()` diffs the saved enabled list
    /// against what's currently live and hot-adds / hot-removes the delta,
    /// while also rewriting the config file so the change survives a cold
    /// launch. New TCP interfaces connect within ~1-2s; removed ones drop
    /// immediately.
    @MainActor
    public func applyChanges() async {
        guard hasPendingChanges else { return }

        isApplyingChanges = true
        // Backend-agnostic Apply: route ALL interface changes (incl. multiple
        // TCP) through the active backend's hot add/remove path. This replaces
        // main's legacy per-TCP connectTCPInterface loop (the dual-backend
        // refactor moved TCP bring-up into appServices.applyInterfaceChanges()
        // so it works for the Swift backend too). Multi-TCP reconciliation with
        // main's per-entity tcpInterfaces/tcpEndpoints tracking is deferred to
        // the dual-backend landing.
        // Only the spinner must always reset. Whether the staged change is
        // still "pending" depends on the HONEST Apply outcome (Issue 1): a
        // failed Apply (config write / node restart failed) must keep the
        // change pending so the Apply button stays and the user can retry,
        // instead of the button vanishing while the edit is still not live.
        defer {
            isApplyingChanges = false
        }

        logger.info("Applying interface changes live (hot add/remove)")
        let outcome = await appServices.applyInterfaceChanges()
        // Report the HONEST outcome rather than assuming success: a change that
        // is only persisted (AutoInterface blocks a same-process restart), or a
        // failed config write / restart, must not be announced as "applied".
        switch outcome {
        case .applied:
            hasPendingChanges = false
            stagedEntityIDs.removeAll()
            showSuccess("Interface changes applied")
        case .persistedRequiresRelaunch:
            // Saved to disk (takes effect on the next relaunch). Not live, but
            // not a failure either: clear pending so the user isn't nudged to
            // retry an edit that already persisted. The relaunch instruction is
            // CRITICAL state (the change is not live), so it goes through
            // showNotice - which shows in every hosting mode - not the
            // background-hosting-suppressed success channel.
            hasPendingChanges = false
            stagedEntityIDs.removeAll()
            showNotice("Saved - applies on the next app relaunch")
        case .configWriteFailed:
            // Keep the change pending (Apply button stays) so the user can retry.
            showError("Changes could not be saved (config write failed); the running node is unchanged")
        case .restartFailed:
            // Keep the change pending (Apply button stays) so the user can retry.
            showError("Interface change was saved but the node restart failed; check the connection")
        }
    }

    // MARK: - Status Observation

    /// Start polling AppServices connection state to update interface status.
    private func startStatusObserver() {
        statusObserverTask?.cancel()
        statusObserverTask = Task.detached { [weak self] in
            while !Task.isCancelled {
                guard let self = self else { break }

                // Read @MainActor properties we need for actor lookups
                let (tcpEntities, tcpIfaces, autoIf, bleIf, rnodeIf, mpcIf, enabledIfs, appSvc) = await MainActor.run {
                    (
                        self.repository.getEnabledInterfaces().filter { $0.type == .tcpClient },
                        self.appServices.tcpInterfaces,
                        self.appServices.autoInterface,
                        self.appServices.bleInterface,
                        self.appServices.rnodeInterface,
                        self.appServices.mpcInterface,
                        self.repository.getEnabledInterfaces(),
                        self.appServices
                    )
                }

                // Read TCP interface states off main thread
                var tcpUpdates: [(String, InterfaceStatus, String?)] = []

                    // Background hosting: the app owns no local TCP interface - the NE owns each
                    // relay socket. An interface whose config is STAGED (in
                    // stagedEntityIDs) is not yet in the running NE node (the node
                    // only re-reads config on the Apply-triggered restart), so its
                    // badge reads disconnected (ground truth - it is NOT connected,
                    // and NOT actively connecting either). Every OTHER enabled relay
                    // is in the running node, so it shows its real cached NE state.
                    // After Apply the set clears and the restart makes the node match
                    // the staged set, so the badges transition to the true state.
                    let (cached, staged) = await MainActor.run { (self.modelBRelayStatuses, self.stagedEntityIDs) }
                    for entity in tcpEntities {
                        if staged.contains(entity.id) {
                            // Staged (config changed, not yet applied to the node).
                            tcpUpdates.append((entity.id, .disconnected, nil))
                        } else {
                            tcpUpdates.append((entity.id, cached[entity.id] ?? .disconnected, nil))
                        }
                    }


                // Read actor-isolated state OFF main thread
                var autoState: InterfaceState?
                var autoPeerCount: Int?
                if let auto = autoIf {
                    autoState = await auto.state
                    autoPeerCount = await auto.peerCount
                }

                var bleState: InterfaceState?
                var blePeerCount: Int?

                    // Background hosting: Python RNS's `BLEInterface` runs in the NE, not
                    // the app's Compat `bleIf`. This used to round-trip the NE every
                    // 1s (`appSvc.getBLEConnectionInfos()`) — part of the ~10/s app↔NE
                    // IPC flood we're eliminating. The badge is now EVENT-DRIVEN: the
                    // NE pushes `networkStateChangedInApp` on change and
                    // `refreshNEBackedStatus()` fetches once into these cached
                    // values, which we just read back here (no NE I/O on the timer).
                    blePeerCount = await MainActor.run { self.modelBBLEPeerCount }
                    bleState = await MainActor.run { self.modelBBLEState }


                var rnodeState: InterfaceState?
                if let rnode = rnodeIf {
                    rnodeState = await rnode.state
                }

                var pythonRNodeUpdates: [(String, String, InterfaceStatus)] = []
                var pythonRNodeReasons: [String: String?] = [:]

                var mpcState: InterfaceState?
                var mpcPeerCount: Int?
                if let mpc = mpcIf {
                    mpcState = await mpc.state
                    mpcPeerCount = await mpc.peerCount
                }

                let tcpUpdatesSnapshot = tcpUpdates
                let autoStateSnapshot = autoState
                let autoPeerCountSnapshot = autoPeerCount
                let bleStateSnapshot = bleState
                let blePeerCountSnapshot = blePeerCount
                let rnodeStateSnapshot = rnodeState
                let mpcStateSnapshot = mpcState
                let mpcPeerCountSnapshot = mpcPeerCount

                // Batch all UI mutations into single MainActor.run
                await MainActor.run {
                    // Update TCP interface statuses
                    for (id, status, err) in tcpUpdatesSnapshot {
                        self.interfaceStatus[id] = status
                        if (status == .reconnecting || status == .error),
                           let e = err, self.errorMessage != e {
                            self.showError(e)
                        }
                        if status == .connected {
                            self.errorMessage = nil
                        }
                    }

                    // Track Auto interface status
                    if let autoEntity = enabledIfs.first(where: { $0.type == .autoInterface }) {
                        if let state = autoStateSnapshot {
                            switch state {
                            case .connected:
                                self.interfaceStatus[autoEntity.id] = .connected
                            case .connecting:
                                self.interfaceStatus[autoEntity.id] = .connecting
                            default:
                                if (autoPeerCountSnapshot ?? 0) > 0 {
                                    self.interfaceStatus[autoEntity.id] = .connected
                                } else {
                                    self.interfaceStatus[autoEntity.id] = .disconnected
                                }
                            }
                        } else {
                            self.interfaceStatus[autoEntity.id] = .disconnected
                        }
                    }

                    // Mirror Local Network health (permission + carrier) so the
                    // warning banner appears / clears reactively. Python
                    // backend only.

                    // Track BLE interface status
                    if let bleEntity = enabledIfs.first(where: { $0.type == .ble }) {
                        if let state = bleStateSnapshot {
                            switch state {
                            case .connected:
                                self.interfaceStatus[bleEntity.id] = .connected
                            case .connecting:
                                self.interfaceStatus[bleEntity.id] = .connecting
                            default:
                                if (blePeerCountSnapshot ?? 0) > 0 {
                                    self.interfaceStatus[bleEntity.id] = .connected
                                } else {
                                    self.interfaceStatus[bleEntity.id] = .disconnected
                                }
                            }
                        } else {
                            self.interfaceStatus[bleEntity.id] = .disconnected
                        }
                    }

                    // Track RNode interface status
                    if let rnodeEntity = enabledIfs.first(where: { $0.type == .rnode }) {
                        if AppServices.rnodeBadgeFromNE {
                            // GATED: NE-authoritative badge. refreshNEBackedStatus published
                            // it on the push; mirror it here so the per-tick loop doesn't
                            // revert to the (now-suppressed) BLE-link state.
                            let neStatus = self.modelBRNodeStatus ?? .connecting
                            self.interfaceStatus[rnodeEntity.id] = neStatus
                            if neStatus == .error {
                                let msg = "RNode \(rnodeEntity.name) couldn't connect"
                                if self.errorMessage != msg { self.showError(msg) }
                            }
                        } else if let state = rnodeStateSnapshot {
                            switch state {
                            case .connected:
                                self.interfaceStatus[rnodeEntity.id] = .connected
                            case .connecting:
                                self.interfaceStatus[rnodeEntity.id] = .connecting
                            case .reconnecting:
                                self.interfaceStatus[rnodeEntity.id] = .reconnecting
                            case .disconnected, .notConnected:
                                self.interfaceStatus[rnodeEntity.id] = .disconnected
                            case .connectionFailed, .sendFailed, .invalidConfig:
                                self.interfaceStatus[rnodeEntity.id] = .error
                                // Surface the failure as a toast (mirrors the TCP path);
                                // the dedup guard prevents per-tick re-flapping.
                                let msg = "RNode \(rnodeEntity.name) couldn't connect"
                                if self.errorMessage != msg { self.showError(msg) }
                            }
                        } else {
                            self.interfaceStatus[rnodeEntity.id] = .disconnected
                        }
                    }

                    // Track MPC interface status
                    // Parent is always .connected once advertising — use peer count
                    // to distinguish "active with peers" from "browsing, no peers"
                    if let mpcEntity = enabledIfs.first(where: { $0.type == .multipeer }) {
                        if let state = mpcStateSnapshot {
                            switch state {
                            case .connected:
                                if (mpcPeerCountSnapshot ?? 0) > 0 {
                                    self.interfaceStatus[mpcEntity.id] = .connected
                                } else {
                                    self.interfaceStatus[mpcEntity.id] = .connecting
                                }
                            case .connecting:
                                self.interfaceStatus[mpcEntity.id] = .connecting
                            default:
                                self.interfaceStatus[mpcEntity.id] = .disconnected
                            }
                        } else {
                            self.interfaceStatus[mpcEntity.id] = .disconnected
                        }
                    }
                }

                try? await Task.sleep(nanoseconds: 1_000_000_000) // 1 second
            }
        }
    }

    /// Observe the NE's push channel for BLE/interface-state changes and refresh
    /// the NE-derived BLE badge once per notification (plus one initial fetch),
    /// instead of polling the NE on the 1s status loop.
    ///
    /// Only the NE-backed BLE badge moves here; APP-LOCAL interface state (MPC,
    /// Auto, RNode, foreground local TCP/BLE) stays on `startStatusObserver`'s timer
    /// because it has no Darwin/push signal. Under foreground hosting this is effectively a
    /// no-op refresh (the badge comes from the local `bleIf` actor in the loop).
    private func startNetworkStateObserver() {
        // One initial refresh so the badge is correct before the first push.
        Task { @MainActor [weak self] in
            await self?.refreshNEBackedStatus()
        }

        // Refresh once per NE push. The NE coalesces state changes and posts
        // `networkStateChangedInApp`; we fetch once in response (no timer).
        networkStateChangedObserver = NotificationCenter.default.addObserver(
            forName: NotificationObserver.networkStateChangedInApp,
            object: nil,
            queue: .main
        ) { [weak self] _ in
            Task { @MainActor in
                await self?.refreshNEBackedStatus()
            }
        }
    }

    /// Fetch the NE-derived interface badges (BLE peer count + per-relay TCP status)
    /// exactly once and publish them to `interfaceStatus`. This is the ONLY place that
    /// round-trips the NE for these; it runs on NE push, never on a timer.
    ///
    /// Under foreground hosting the NE doesn't own these interfaces, so there's nothing to pull over
    /// the seam — the local actors read in `startStatusObserver` remain the source of
    /// truth and this returns early.
    @MainActor
    private func refreshNEBackedStatus() async {

        // --- BLE badge (single NE round-trip; replaces the per-second poll). ---
        let count = await appServices.getBLEConnectionInfos().count
        let state: InterfaceState = count > 0 ? .connected : .disconnected
        // Cache for the status loop's BLE-badge write (background-hosting branch reads these back).
        modelBBLEPeerCount = count
        modelBBLEState = state
        // Publish immediately too, so the badge updates on the push rather than waiting
        // up to ~1s for the next loop tick.
        if let bleEntity = repository.getEnabledInterfaces().first(where: { $0.type == .ble }) {
            interfaceStatus[bleEntity.id] = count > 0 ? .connected : .disconnected
        }

        // --- Per-relay TCP status (one snapshot covering every `ne-tcp-relay-<id>`). ---
        // Map the NE's online + lastError to a per-relay badge: online ⇒ connected; down
        // with an error ⇒ error ("Unreachable", honest about a relay that won't connect);
        // down with no error yet ⇒ connecting. No per-relay toast — the badge carries it
        // (a global error toast flapped between relays every second).
        let relayStatuses = await appServices.neTcpRelayStatuses()
        var fresh: [String: InterfaceStatus] = [:]
        for relay in relayStatuses {
            let status: InterfaceStatus
            if relay.online {
                status = .connected
            } else if let err = relay.lastError, !err.isEmpty {
                status = .error
            } else {
                status = .connecting
            }
            fresh[relay.entityId] = status
        }
        modelBRelayStatuses = fresh
        // Publish immediately so the badges update on the push, not the next tick.
        // Skip STAGED entities (their config changed and is not yet in the running
        // node - the 1s status loop owns their badge and forces it to disconnected;
        // publishing the stale cached NE state here is what caused the "briefly
        // connected" flash). Default absent relays to .disconnected (ground truth),
        // not .connecting (a relay the node hasn't registered is not dialing).
        for entity in repository.getEnabledInterfaces() where entity.type == .tcpClient {
            guard !stagedEntityIDs.contains(entity.id) else { continue }
            interfaceStatus[entity.id] = fresh[entity.id] ?? .disconnected
        }

        // --- RNode badge (NE-authoritative). GATED: skip the statusSnapshot() IPC entirely
        //     when the flag is off — the app-side BLE link owns the RNode badge then (see
        //     applyRNodeLinkState). Only query + drive the badge when the flag is on. ---
        if AppServices.rnodeBadgeFromNE {
            if let rnode = await appServices.neRNodeStatus() {
                let status: InterfaceStatus
                if rnode.online {
                    status = .connected
                } else if let err = rnode.lastError, !err.isEmpty {
                    status = .error
                } else {
                    status = .connecting
                }
                modelBRNodeStatus = status
                if let rnodeEntity = repository.getEnabledInterfaces().first(where: { $0.type == .rnode }) {
                    interfaceStatus[rnodeEntity.id] = status
                }
            } else {
                modelBRNodeStatus = nil
            }
        }
    }

    // MARK: - Form Helpers

    private func resetConfigForm() {
        configName = ""
        configType = .tcpClient
        configEnabled = true
        configMode = .full
        configTargetHost = ""
        configTargetPort = "4242"
        configNetworkName = ""
        configPassphrase = ""
        configShowPassphrase = false
        configListenIp = "0.0.0.0"
        configListenPort = "4242"
        configAutoGroupId = "reticulum"
        configDeviceName = ""
        configDeviceIdentifier = nil
        configFrequency = "915000000"
        configBandwidth = "125000"
        configTxPower = "17"
        configSpreadingFactor = "7"
        configCodingRate = "5"
        nameError = nil
        targetHostError = nil
        targetPortError = nil
        deviceNameError = nil
        frequencyError = nil
    }

    private func populateConfigForm(from interface: InterfaceEntity) {
        configName = interface.name
        configType = interface.type
        configEnabled = interface.enabled
        configMode = interface.mode

        switch interface.config {
        case .tcpClient(let config):
            configTargetHost = config.targetHost
            configTargetPort = String(config.targetPort)
            configNetworkName = config.networkName ?? ""
            configPassphrase = config.passphrase ?? ""

        case .tcpServer(let config):
            configListenIp = config.listenIp
            configListenPort = String(config.listenPort)

        case .autoInterface(let config):
            configAutoGroupId = config.groupId ?? "reticulum"

        case .ble:
            break // No type-specific fields to populate

        case .rnode(let config):
            configDeviceName = config.deviceName
            configDeviceIdentifier = config.deviceIdentifier
            configFrequency = String(config.frequency)
            configBandwidth = String(config.bandwidth)
            configTxPower = String(config.txPower)
            configSpreadingFactor = String(config.spreadingFactor)
            configCodingRate = String(config.codingRate)

        case .multipeer:
            break // No type-specific fields to populate
        }
    }

    private func buildInterfaceConfig() -> InterfaceTypeConfig {
        switch configType {
        case .tcpClient:
            return .tcpClient(TCPClientConfig(
                targetHost: configTargetHost.trimmingCharacters(in: .whitespaces),
                targetPort: UInt16(configTargetPort) ?? 4242,
                networkName: configNetworkName.isEmpty ? nil : configNetworkName,
                passphrase: configPassphrase.isEmpty ? nil : configPassphrase
            ))

        case .tcpServer:
            return .tcpServer(TCPServerConfig(
                listenIp: configListenIp.trimmingCharacters(in: .whitespaces),
                listenPort: UInt16(configListenPort) ?? 4242
            ))

        case .autoInterface:
            let groupId = configAutoGroupId.trimmingCharacters(in: .whitespaces)
            return .autoInterface(AutoInterfaceConfig(
                groupId: groupId.isEmpty ? nil : groupId
            ))

        case .rnode:
            return .rnode(RNodeConfig(
                deviceName: configDeviceName.trimmingCharacters(in: .whitespaces),
                deviceIdentifier: configDeviceIdentifier,
                frequency: UInt32(configFrequency) ?? 915_000_000,
                bandwidth: UInt32(configBandwidth) ?? 125_000,
                txPower: UInt8(configTxPower) ?? 17,
                spreadingFactor: UInt8(configSpreadingFactor) ?? 7,
                codingRate: UInt8(configCodingRate) ?? 5
            ))

        case .ble:
            return .ble(BLEConfig())

        case .multipeer:
            return .multipeer(MultipeerConfig())
        }
    }

    private func validateForm() -> Bool {
        var valid = true

        // Name validation
        let name = configName.trimmingCharacters(in: .whitespaces)
        if name.isEmpty {
            nameError = "Name is required"
            valid = false
        } else if name.count > 50 {
            nameError = "Name must be 50 characters or less"
            valid = false
        } else {
            nameError = nil
        }

        // Type-specific validation
        switch configType {
        case .tcpClient:
            let host = configTargetHost.trimmingCharacters(in: .whitespaces)
            if host.isEmpty {
                targetHostError = "Host is required"
                valid = false
            } else {
                targetHostError = nil
            }

            if !isValidPort(configTargetPort) {
                targetPortError = "Invalid port (1-65535)"
                valid = false
            } else {
                targetPortError = nil
            }

        case .rnode:
            let device = configDeviceName.trimmingCharacters(in: .whitespaces)
            if device.isEmpty {
                deviceNameError = "Device name is required"
                valid = false
            } else {
                deviceNameError = nil
            }

            if let freq = UInt32(configFrequency) {
                if freq < 137_000_000 || freq > 3_000_000_000 {
                    frequencyError = "Frequency must be 137 MHz - 3 GHz"
                    valid = false
                } else {
                    frequencyError = nil
                }
            } else {
                frequencyError = "Invalid frequency"
                valid = false
            }

        default:
            targetHostError = nil
            targetPortError = nil
        }

        return valid
    }

    private func isValidPort(_ portString: String) -> Bool {
        guard let port = UInt16(portString), port > 0 else {
            return false
        }
        return true
    }

    // MARK: - Messages

    private func showError(_ message: String) {
        errorMessage = message
        // Auto-dismiss after 5 seconds
        Task { @MainActor in
            try? await Task.sleep(nanoseconds: 5_000_000_000)
            if self.errorMessage == message {
                self.errorMessage = nil
            }
        }
    }

    private func showSuccess(_ message: String) {
        // Background hosting: no success banners at all. Every interface action applies
        // the instant it's saved and the UI itself confirms it - the toggle flips,
        // the interface badge shows connected/disconnected, so a transient green
        // "X enabled" / "Interface added" / "Interface changes applied" banner is
        // redundant noise. Foreground hosting keeps them: there an explicit Apply
        // button is tapped and the user is waiting for a confirmation. Error banners
        // are NOT gated here - a failed save is worth surfacing in both hosting modes.
        guard requiresExplicitApply else { return }
        successMessage = message
        // Auto-dismiss after 3 seconds
        Task { @MainActor in
            try? await Task.sleep(nanoseconds: 3_000_000_000)
            if self.successMessage == message {
                self.successMessage = nil
            }
        }
    }

    /// Show a critical-notice banner. Unlike showSuccess this is NOT gated by
    /// `requiresExplicitApply` - the relaunch instruction is state the user
    /// must see in every hosting mode (their change is saved but not live).
    private func showNotice(_ message: String) {
        // Bump a generation token so a dismissal timer started by an EARLIER
        // identical notice can't clear a LATER one: if two edits within 8s
        // both produce "Saved - applies on the next app relaunch", the first
        // timer must not dismiss the second before the user can read it.
        noticeGeneration &+= 1
        let generation = noticeGeneration
        noticeMessage = message
        // Auto-dismiss after 8 seconds (longer than a success toast - this is
        // information the user may need to act on).
        Task { @MainActor in
            try? await Task.sleep(nanoseconds: 8_000_000_000)
            if noticeGeneration == generation {
                noticeMessage = nil
            }
        }
    }

    // MARK: - Status Updates

    /// Update interface status from AppServices.
    public func updateInterfaceStatus(id: String, status: InterfaceStatus) {
        interfaceStatus[id] = status
    }

    /// Get status for an interface.
    public func getStatus(for interface: InterfaceEntity) -> InterfaceStatus {
        interfaceStatus[interface.id] ?? .disconnected
    }

    /// Machine-readable RNode failure reason for an interface (e.g.
    /// `"pairing_required"`), or nil when there is none. The card offers a Repair
    /// action for RNode interfaces whose reason is `"pairing_required"`.
    public func getStatusReason(for interface: InterfaceEntity) -> String? {
        interfaceStatusReasons[interface.id] ?? nil
    }
}
