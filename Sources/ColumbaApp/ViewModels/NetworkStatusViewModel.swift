//
//  NetworkStatusViewModel.swift
//  ColumbaApp
//
//  ViewModel for the Network Status screen.
//  Reads a snapshot of all registered interfaces and exposes them as observable state,
//  refreshing in response to the NE's pushed network-state-changed notification.
//

import Foundation
import RNSAPI
import SwiftUI

// MARK: - Announce rates

/// Per-interface announce-rate metrics from RNS `Interface.py`, read from the
/// backend status poll. Frequencies stay 0 until RNS accumulates enough
/// samples (`IC_DEQUE_MIN_SAMPLE`), which the UI renders as "<0.01 Hz".
struct AnnounceRates: Equatable {
    let incomingHz: Double
    let outgoingHz: Double
    /// Configured announce rate target (Hz); nil when the interface has none.
    let targetHz: Int?
    /// Announces currently held back by rate-limiting on this interface.
    let heldCount: Int
}

// MARK: - Interface Info

/// Snapshot of a single interface for display in the Network Status screen.
struct InterfaceInfo: Identifiable {
    let id: String
    let name: String
    let type: String
    let online: Bool
    let state: InterfaceState
    let isAutoInterfacePeer: Bool
    let peerAddress: String?
    let lastErrorDescription: String?
    /// Live `host:port` endpoint for TCP rows (parsed from Python's friendly
    /// name by the status poll), e.g. "10.0.4.63:4242".
    let endpoint: String?
    /// True when RNS auto-connected this interface from a discovery announce.
    let isAutoconnect: Bool
    /// Per-interface announce-rate metrics from the backend status poll.
    let announceRates: AnnounceRates
}

// MARK: - Network Status ViewModel

/// ViewModel for the Network Status screen.
///
/// Reads a snapshot of all registered interfaces, including AutoInterfacePeers, and
/// exposes them as observable state. Event-driven: refreshes once on init and then
/// once per `NotificationObserver.networkStateChangedInApp` push (peer
/// connect/disconnect, interface up/down) rather than polling on a timer.
/// The Interface Details sheet is the one exception: it refreshes every 2 s
/// while open, because announce counters advance without a state push.
@available(iOS 17.0, macOS 14.0, *)
@Observable
final class NetworkStatusViewModel {

    // MARK: - Dependencies

    private let appServices: AppServices

    // MARK: - Observable State

    /// All interfaces currently registered with transport.
    var interfaces: [InterfaceInfo] = []

    /// Whether Reticulum transport is initialized.
    var isInitialized: Bool = false

    /// Overall network status description.
    var networkStatus: String = "Not initialized"

    /// Number of active (online) interfaces.
    var activeCount: Int {
        interfaces.filter(\.online).count
    }

    // MARK: - Internal

    /// In-process observer token for `networkStateChangedInApp`. The NE pushes this
    /// on BLE/interface state change (peer connect/disconnect, interface up/down);
    /// we refresh once per push instead of polling the NE on a timer. The open
    /// Interface Details sheet polls `refresh()` itself for its live rates.
    private var inProcessObserver: NSObjectProtocol?

    // MARK: - Init

    init(appServices: AppServices) {
        self.appServices = appServices
        startObserving()
    }

    deinit {
        if let observer = inProcessObserver {
            NotificationCenter.default.removeObserver(observer)
        }
    }

    // MARK: - State updates

    /// Refresh once on each pushed network-state change, plus one initial refresh so
    /// the first state loads immediately (it can change before the first push).
    private func startObserving() {
        inProcessObserver = NotificationCenter.default.addObserver(
            forName: NotificationObserver.networkStateChangedInApp,
            object: nil,
            queue: .main
        ) { [weak self] _ in
            Task { [weak self] in
                await self?.refresh()
            }
        }

        // Initial load — state can change before the first push arrives.
        Task { [weak self] in
            await self?.refresh()
        }
    }

    func refresh() async {
        await refreshFromNode()
    }

    /// Read interfaces from the selected node host through the common facade.
    private func refreshFromNode() async {
        let backend = await MainActor.run { appServices.backend }
        guard let backend else {
            await MainActor.run {
                isInitialized = false
                networkStatus = "Backend not initialized"
                interfaces = []
            }
            return
        }
        guard let snap = await backend.statusSnapshot() else {
            await MainActor.run {
                isInitialized = false
                networkStatus = "Reticulum not running"
                interfaces = []
            }
            return
        }

        let infos: [InterfaceInfo] = snap.interfaces.map { iface in
            let isBLEPeer = iface.isBLEPeer ?? false
            let isAutoPeer = iface.isAutoPeer ?? false
            let typeName: String
            if isAutoPeer { typeName = "AutoInterfacePeer" }
            else if isBLEPeer { typeName = "BLEPeer" }
            else { typeName = Self.displayType(forRaw: iface.typeRaw) }
            let addr = (iface.peerAddress?.isEmpty == false) ? iface.peerAddress : nil
            let err = (iface.lastError?.isEmpty == false) ? iface.lastError : nil
            // An offline relay that reported an error is `.connectionFailed` (the row shows
            // the reason), not a bland `.disconnected` — so a relay that can't reach its
            // host is honestly surfaced instead of looking idle. No error yet ⇒ disconnected.
            let mappedState: InterfaceState = iface.online
                ? .connected
                : (err != nil ? .connectionFailed(underlying: err!) : .disconnected)
            // Dynamically spawned peers (AutoInterfacePeer, BLEPeer) carry no
            // config section, so their section_name is empty; several peers
            // would then share one identity, and selecting any of them would
            // resolve to the first. Their friendly name names the link
            // (interface + address) and is stable and distinct per peer.
            let rowID = iface.sectionName.isEmpty ? iface.name : iface.sectionName
            return InterfaceInfo(
                id: rowID,
                name: iface.name,
                type: typeName,
                online: iface.online,
                state: mappedState,
                isAutoInterfacePeer: isAutoPeer,
                peerAddress: addr,
                lastErrorDescription: err,
                endpoint: nil,
                isAutoconnect: iface.isAutoconnect ?? false,
                announceRates: AnnounceRates(
                    incomingHz: iface.incomingAnnounceFrequency,
                    outgoingHz: iface.outgoingAnnounceFrequency,
                    targetHz: iface.announceRateTarget,
                    heldCount: iface.heldAnnounces
                )
            )
        }

        let onlineCount = infos.filter(\.online).count
        await MainActor.run {
            isInitialized = true
            interfaces = infos
            if infos.isEmpty {
                networkStatus = "No interfaces"
            } else if onlineCount == infos.count {
                networkStatus = "All interfaces online"
            } else if onlineCount > 0 {
                networkStatus = "\(onlineCount)/\(infos.count) interfaces online"
            } else {
                networkStatus = "All interfaces offline"
            }
        }
    }

    /// Map a camelCase `InterfaceType` rawValue (case names inherited from the
    /// retired reticulum-swift enum) to
    /// the display label the foreground path uses, so the UI reads identically either way.
    private static func displayType(forRaw raw: String?) -> String {
        switch raw {
        case "tcp": return "TCPClient"
        case "udp": return "UDP"
        case "i2p": return "I2P"
        case "autoInterface": return "AutoInterface"
        case "rnode": return "RNode"
        case "ble": return "BLE"
        case "multipeerConnectivity": return "Multipeer"
        default: return raw ?? "Interface"
        }
    }
}
