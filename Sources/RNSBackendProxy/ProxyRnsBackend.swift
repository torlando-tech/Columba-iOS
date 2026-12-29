// App-side facade for the selected Python node host.
// LocalNodeAdapter and TunnelManager carry the same framed ProxyRequest and
// ProxyResponse. Field encoding, durable outbox admission, event mapping, and
// drain ownership stay here regardless of which process owns RNS.
// This module uses RNSAPI DTOs and serialized Foundation data; it never creates
// a protocol identity, destination, router, or native RNS transport.

import Foundation
import os
import RNSAPI

/// Failures in the node command interface or its injected transport.
public enum BackendError: Error, LocalizedError, Equatable {
    /// The called method has no app-side meaning in background hosting: it operates on
    /// node-owned state that lives entirely in the NE and isn't proxied (yet).
    /// `feature` names the method for diagnostics.
    case unsupportedInProxy(feature: String)
    /// The IPC round-trip itself failed (no response / undecodable response) —
    /// distinct from the NE answering `.unsupported`/`.error`.
    case ipcFailed(operation: String)

    public var errorDescription: String? {
        switch self {
        case .unsupportedInProxy(let feature):
            return "Reticulum operation unavailable: \(feature)"
        case .ipcFailed(let operation):
            return "Reticulum connection failed: \(operation)"
        }
    }
}

/// Common app backend. The injected transport is the only hosting variation.
/// Mutable lifecycle and drain state are guarded by `stateLock`, never across
/// an `await`; generation checks discard obsolete asynchronous replies.
@available(iOS 17.0, macOS 14.0, *)
public final class ProxyRnsBackend: RnsBackend, @unchecked Sendable {

    private static let log = Logger(subsystem: "network.columba.Columba", category: "ProxyRnsBackend")
    private static let stagedFieldsChunkBytes = 64 * 1024

    /// Injected IPC transport: encode-send-receive a single request/response.
    /// Decoupled from `TunnelManager` (which wraps `sendProviderMessage`'s
    /// completion handler in a continuation) so the proxy is testable with a
    /// stub closure. Returns the raw response `Data` (the NE's encoded
    /// `ProxyResponse`), or `nil` on a transport-level failure.
    private let send: @Sendable (Data) async -> Data?

    /// Durable admission target. The internal initializer allows tests to use an
    /// explicit backing file without App Group entitlements.
    private let outboxQueue: OutboxQueue

    /// App-Group container used for live field staging. Tests inject a hermetic
    /// container; nil deliberately disables staging rather than using tmp.
    private let stagingContainerURL: URL?

    /// App-side authoritative source identity for outbound sends. Read from the
    /// App-Group suite (`rnsConfigIdentityHashHex`, written when the identity
    /// starts) so admission is correct even when the NE is down — never from the
    /// NE's cached `localInfo`.
    private let sourceIdentityHashHexProvider: @Sendable () -> String?

    /// Last `LocalInfo` learned from a `.start` response. The protocol's
    /// `localInfo` is synchronous (`get`-only), so cache the async-fetched value
    /// here. Guarded by `stateLock`.
    private var cachedLocalInfo: LocalInfo?
    /// The Darwin-notification observer token registered by `startEventDrain` (the
    /// event-driven drain of the NE's durable inbox). Guarded by `stateLock`;
    /// removed in `stop()`. The Darwin `network.columba.newMessage` ping is the
    /// wake signal; one initial drain at start covers the catch-up. See
    /// `startEventDrain` for the exact contract.
    private var eventDrainObserverToken: UnsafeMutableRawPointer?
    /// Last-heard announce time per destination hash, used to de-dupe re-announces
    /// across drains (the inbox is emptied each drain, but the NE may re-emit the
    /// same announce). Guarded by `stateLock`.
    private var lastSeenAnnounce: [String: Double] = [:]
    /// Burst-coalescing for ping-driven drains: at most one in-flight drain; a ping
    /// during one sets `rescanRequested` for a single trailing pass. Guarded by
    /// `stateLock`.
    private var draining = false
    private var rescanRequested = false
    /// The system-wide Darwin notification the NE posts when a new NON-INBOUND
    /// event lands in the shared inbox (announce → path table, delivery proof,
    /// state, link). This is `network.columba.events` - deliberately DISTINCT from
    /// `network.columba.newMessage`, which ChatsViewModel observes to reload the
    /// Chats list. Announces must NOT reload the Chats list (they feed the
    /// Contacts → Network screen via the path table, not the conversation list).
    /// Must stay in sync with `rns_bridge.py` `_DARWIN_EVENTS`.
    private static let eventsDarwinName = "network.columba.events" as CFString
    /// Bumped by `stop()` so an in-flight `start()` handshake loop (up to ~12s of
    /// retries) that completes AFTER a `stop()` does not resurrect `cachedLocalInfo`
    /// or re-register the event-drain observer. `start()` captures the generation up
    /// front and re-checks it before committing. Guarded by `stateLock`.
    private var startGeneration = 0
    private let stateLock = NSLock()

    /// The neutral event stream. In background hosting the NE owns RNS in-process and
    /// durably appends every event to a shared App-Group inbox, posting a Darwin
    /// `newMessage` ping on each. `startEventDrain` subscribes to that ping (and
    /// does one initial catch-up drain) and re-emits every drained event on this
    /// stream, so the app's `for await event in backend.events` consumer works
    /// identically to the in-process backend. No poll: the durable inbox is the
    /// event log, so a missed ping is harmless (caught up on the next ping or the
    /// next start).
    private let eventStream: AsyncStream<BackendEvent>
    private let eventContinuation: AsyncStream<BackendEvent>.Continuation

    public convenience init(send: @escaping @Sendable (Data) async -> Data?) throws {
        self.init(send: send, outboxQueue: try OutboxQueue())
    }

    init(
        send: @escaping @Sendable (Data) async -> Data?,
        outboxQueue: OutboxQueue,
        stagingContainerURL: URL? = AppGroupPaths.containerURL(),
        sourceIdentityHashHexProvider: @escaping @Sendable () -> String? = {
            UserDefaults(suiteName: appGroupIdentifier)?.string(forKey: "rnsConfigIdentityHashHex")
        }
    ) {
        self.send = send
        self.outboxQueue = outboxQueue
        self.stagingContainerURL = stagingContainerURL
        self.sourceIdentityHashHexProvider = sourceIdentityHashHexProvider
        (eventStream, eventContinuation) = AsyncStream.makeStream()
    }

    // MARK: - IPC helper

    /// Encode + send a request, returning the decoded `ProxyResponse`. Throws
    /// `BackendError.ipcFailed` when the envelope can't be encoded or no/garbled
    /// response comes back; returns the `ProxyResponse` (including `.error` /
    /// `.unsupported`) otherwise so callers can map those onto their own return
    /// shapes.
    private func roundTrip(_ request: ProxyRequest, op: String, deadline: TimeInterval? = nil) async throws -> ProxyResponse {
        let wire: Data
        do {
            wire = try ProxyIPC.encodeRequest(request)
        } catch {
            throw BackendError.ipcFailed(operation: op)
        }
        // The seam imposes no timeout of its own — `send` (proxySend) awaits the
        // NE's completionHandler indefinitely. For long ops, bound the wait so a
        // dropped / wedged / jetsammed NE reply degrades to `ipcFailed` instead
        // of hanging forever. Default `nil` keeps every existing caller
        // byte-identical.
        let reply: Data?
        if let deadline {
            reply = await sendWithDeadline(wire, deadline: deadline)
        } else {
            reply = await send(wire)
        }
        guard let response = ProxyIPC.decodeResponse(reply) else {
            throw BackendError.ipcFailed(operation: op)
        }
        return response
    }

    /// Send `wire` and await the NE reply, returning `nil` once `deadline`
    /// elapses **even if** the underlying `sendProviderMessage` continuation is
    /// still suspended (e.g. the NE was jetsammed and iOS hasn't delivered the
    /// failure callback yet).
    ///
    /// `withTaskGroup` can't give this guarantee: it awaits ALL child tasks
    /// before returning, and `cancelAll()` is only cooperative — a
    /// non-cancellable `send` continuation would keep the group suspended past
    /// the deadline, defeating the whole point. So this races two unstructured
    /// tasks through one continuation and abandons the loser (its later
    /// resolution is gated to a no-op). The caller is never blocked past
    /// `deadline`.
    private func sendWithDeadline(_ wire: Data, deadline: TimeInterval) async -> Data? {
        let sendClosure = send
        let gate = ResumeOnce()
        return await withCheckedContinuation { (cont: CheckedContinuation<Data?, Never>) in
            Task {
                let reply = await sendClosure(wire)
                if gate.claim() { cont.resume(returning: reply) }
            }
            Task {
                try? await Task.sleep(nanoseconds: UInt64(max(1, deadline) * 1_000_000_000))
                if gate.claim() { cont.resume(returning: nil) }
            }
        }
    }

    /// One-shot latch so exactly one racer resumes the continuation (resuming a
    /// `CheckedContinuation` twice traps).
    private final class ResumeOnce: @unchecked Sendable {
        private let lock = NSLock()
        private var fired = false
        func claim() -> Bool {
            lock.lock(); defer { lock.unlock() }
            if fired { return false }
            fired = true
            return true
        }
    }

    // MARK: - RnsCore

    public var localInfo: LocalInfo? {
        stateLock.lock(); defer { stateLock.unlock() }
        return cachedLocalInfo
    }

    public var events: AsyncStream<BackendEvent> { eventStream }

    deinit {
        // The facade can be replaced without stopping the process-owned node.
        // Darwin observers use an unretained pointer, so remove it before this
        // instance goes away even when the caller did not explicitly stop it.
        if let token = eventDrainObserverToken {
            CFNotificationCenterRemoveObserver(
                CFNotificationCenterGetDarwinNotifyCenter(), token,
                CFNotificationName(Self.eventsDarwinName), nil)
        }
        eventContinuation.finish()
    }

    @discardableResult
    public func start(_ params: StartParams) async throws -> LocalInfo {
        // The NE loads the shared identity + computes the App-Group store path
        // itself (A5a); only the display name needs to cross the seam.
        //
        // Background hosting is the default, so on a cold start or a jetsam
        // relaunch the NE node may still be initializing (shared-identity load →
        // transport → LXMRouter/GRDB open) when the app first reaches here. Rather
        // than fail the whole backend, retry the `.start` handshake until the node
        // answers `.ok`, bounded to ~12s. Both `.unsupported` (node not up yet)
        // and a failed IPC round-trip retry; a real backend `.error` does not.
        let stepMs: UInt64 = 400
        let maxAttempts = 30
        var lastError: Error = RNSError.backendNotReady
        // Snapshot the generation up front; if stop() bumps it while we're still
        // handshaking, abandon the result instead of resurrecting cleared state.
        let myGeneration = stateLock.withLock { startGeneration }
        for attempt in 0..<maxAttempts {
            do {
                let response = try await roundTrip(.start(displayName: params.displayName), op: "start")
                switch response {
                case .ok(let payload):
                    guard let payload,
                          let info = try? JSONDecoder().decode(ProxyLocalInfo.self, from: payload) else {
                        throw BackendError.ipcFailed(operation: "start")
                    }
                    let local = LocalInfo(identityHash: info.identityHash, destinationHash: info.destinationHash)
                    let generationIsCurrent = stateLock.withLock {
                        guard myGeneration == startGeneration else { return false }
                        cachedLocalInfo = local
                        return true
                    }
                    guard generationIsCurrent else {
                        // stop() ran while this handshake was in flight — do NOT cache
                        // or register the event-drain observer; honor the stop.
                        throw RNSError.backendNotReady
                    }
                    startEventDrain(expectedGeneration: myGeneration)
                    return local
                case .error(let message):
                    // A real backend error (not a not-ready condition) — don't retry.
                    throw RNSError.generic(message: message, stackTraceText: nil)
                case .unsupported:
                    // NE node not up yet (shared identity not created, or still
                    // initializing) — wait and retry.
                    lastError = RNSError.backendNotReady
                }
            } catch let e as BackendError {
                // IPC round-trip didn't complete (NE not answering yet) — retry.
                lastError = e
            }
            if attempt < maxAttempts - 1 {
                try? await Task.sleep(nanoseconds: stepMs * 1_000_000)
            }
        }
        throw lastError
    }

    public func stop() async {
        _ = try? await roundTrip(.stop, op: "stop")
        stateLock.withLock {
            startGeneration &+= 1   // invalidate any in-flight start() handshake loop
            cachedLocalInfo = nil
            lastSeenAnnounce.removeAll()
            draining = false
            rescanRequested = false
            if let token = eventDrainObserverToken {
                CFNotificationCenterRemoveObserver(
                    CFNotificationCenterGetDarwinNotifyCenter(),
                    token,
                    CFNotificationName(Self.eventsDarwinName),
                    nil
                )
                eventDrainObserverToken = nil
            }
        }
    }

    /// Event-driven drain of the NE's durable event inbox (background hosting) — NO poll.
    ///
    /// The NE (which owns RNS in-process) durably appends every event to a shared
    /// App-Group inbox and posts the system-wide Darwin `network.columba.newMessage`
    /// notification when something lands. This method subscribes to that ping and,
    /// on each one, performs a single `.drainEvents` IPC round-trip and re-emits
    /// every drained event on `eventStream`. It also does ONE initial drain at
    /// start (catch-up for anything the NE delivered while the app was suspended
    /// or before this start). This is what feeds the app's
    /// `for await event in backend.events` consumer (inbound → `persistInboundFromPython`,
    /// delivery proofs, state, link, announce). The durable inbox is the event log,
    /// so a missed/dropped ping is harmless: the events stay queued and are caught
    /// up on the next ping or the next start.
    ///
    /// Burst-coalescing: at most one in-flight drain plus one trailing re-drain, so
    /// a flurry of pings doesn't spawn overlapping round-trips (mirrors
    /// `NodeInboundReplay.requestDrain`). Announces are diffed by last-heard time
    /// so a re-announce isn't re-yielded; all other kinds are yielded once per drain
    /// (the inbox is emptied each drain, so no double-delivery).
    ///
    /// `expectedGeneration` is the `startGeneration` snapshot taken by the
    /// `start()` that spawns this. Re-check it UNDER the lock before registering:
    /// `start()` releases `stateLock` first, so a `stop()` can land in that window
    /// (bumping the generation); without the re-check we'd register an observer
    /// that `stop()` can never remove.
    private func startEventDrain(expectedGeneration: Int) {
        stateLock.lock()
        guard eventDrainObserverToken == nil, expectedGeneration == startGeneration else {
            stateLock.unlock(); return
        }
        let center = CFNotificationCenterGetDarwinNotifyCenter()
        let token = Unmanaged.passUnretained(self).toOpaque()
        CFNotificationCenterAddObserver(
            center,
            token,
            { _, observer, _, _, _ in
                guard let observer else { return }
                let self_ = Unmanaged<ProxyRnsBackend>.fromOpaque(observer).takeUnretainedValue()
                self_.requestDrain()
            },
            Self.eventsDarwinName,
            nil,
            .deliverImmediately
        )
        eventDrainObserverToken = token
        stateLock.unlock()
        // Initial catch-up drain (anything delivered while the app was suspended or
        // before this start). The ping-driven drains keep it current from here.
        requestDrain(expectedGeneration: expectedGeneration)
    }

    /// Coalesce ping-driven drains into at most one in-flight + one trailing pass.
    private func requestDrain(expectedGeneration: Int? = nil) {
        stateLock.lock()
        guard cachedLocalInfo != nil,
              expectedGeneration == nil || expectedGeneration == startGeneration else {
            stateLock.unlock()
            return
        }
        if draining {
            rescanRequested = true
            stateLock.unlock()
            return
        }
        draining = true
        let drainGeneration = startGeneration
        stateLock.unlock()
        Task { [weak self] in
            defer {
                if let self {
                    let again = self.stateLock.withLock {
                        // A stopped worker must not clear a restarted worker's state.
                        let ownsDrain = self.startGeneration == drainGeneration
                        let again = ownsDrain && self.rescanRequested
                        if ownsDrain {
                            self.draining = false
                            self.rescanRequested = false
                        }
                        return again
                    }
                    if again { self.requestDrain(expectedGeneration: drainGeneration) }
                }
            }
            await self?.drainNow(expectedGeneration: drainGeneration)
        }
    }

    /// One `.drainEvents` round-trip; map + yield every drained event.
    ///
    /// The `roundTrip` await below is the drain race window: a `stop()` can land
    /// while it is suspended (bumping `startGeneration` + clearing
    /// `lastSeenAnnounce`), then this worker resumes on a stopped node. Capture
    /// the generation BEFORE the await and re-check it UNDER the lock after, so a
    /// stale drain discards its payload instead of yielding events or resurrecting
    /// `lastSeenAnnounce` for a node that is stopped.
    private func drainNow(expectedGeneration myGeneration: Int) async {
        let isLive = stateLock.withLock { myGeneration == startGeneration }
        guard isLive else { return }
        guard let response = try? await roundTrip(.drainEvents, op: "drainEvents"),
              case .ok(let payload) = response, let payload,
              let events = try? JSONDecoder().decode([ProxyEvent].self, from: payload)
        else { return }
        // Re-check under the lock: if stop() ran during the await, this drain is
        // a stale incarnation - discard its payload entirely (no yield, no state).
        let stillLive = stateLock.withLock { myGeneration == startGeneration }
        guard stillLive else { return }
        // Contract §5: `drainEvents` is now a bounded, non-destructive read. After
        // we have re-emitted the whole batch on the event stream, ack the highest
        // `seq` so the NE advances its cursor and deletes only the processed
        // rows. Ack the max over EVERY event in the batch (not just the ones we
        // yielded): a deduped announce is still consumed. If an ack is lost,
        // or the app dies before it lands, the unacked rows survive and are
        // re-returned on the next drain (at-least-once; announce dedup + the
        // UI's message-hash idempotency make the re-delivery harmless).
        let ackSeq = events.compactMap(\.seq).max()
        for e in events {
            switch e.kind {
            case "announce":
                let dh = e.destHashHex ?? ""
                // Diff + update under the lock: stop() clears lastSeenAnnounce
                // under the same lock, so an unguarded access here was a data
                // race (and could resurrect an entry after a stop).
                let fresh = stateLock.withLock {
                    let prevSeen = lastSeenAnnounce[dh]
                    let fresh = (prevSeen == nil) || (prevSeen! < e.t)
                    if fresh { lastSeenAnnounce[dh] = e.t }
                    return fresh
                }
                guard fresh else { continue }
                eventContinuation.yield(.announce(
                    destHash: dh,
                    appDataHex: e.appDataHex ?? "",
                    aspect: e.aspect ?? "",
                    publicKeysHex: e.publicKeysHex ?? "",
                    interfaceName: e.interfaceName ?? "",
                    hops: e.hops ?? 0,
                    t: Date(timeIntervalSince1970: e.t)
                ))
            case "inbound":
                let deliveryMethod: LXDeliveryMethod?
                switch e.method {
                case "opportunistic": deliveryMethod = .opportunistic
                case "direct": deliveryMethod = .direct
                case "propagated": deliveryMethod = .propagated
                case "paper": deliveryMethod = .paper
                default: deliveryMethod = nil
                }
                eventContinuation.yield(.inbound(
                    sourceHash: e.sourceHashHex ?? "",
                    messageHash: e.messageHashHex ?? "",
                    content: e.content ?? "",
                    title: e.title ?? "",
                    fieldsPacked: (try? (e.fieldsHex ?? "").hexToData()) ?? Data(),
                    method: deliveryMethod,
                    rssi: e.rssi,
                    snr: e.snr,
                    t: Date(timeIntervalSince1970: e.t)
                ))
            case "delivery":
                let deliveryMethod: LXDeliveryMethod?
                switch e.method {
                case "opportunistic": deliveryMethod = .opportunistic
                case "direct": deliveryMethod = .direct
                case "propagated": deliveryMethod = .propagated
                case "paper": deliveryMethod = .paper
                default: deliveryMethod = nil
                }
                eventContinuation.yield(.delivery(
                    messageHash: e.messageHashHex ?? "",
                    state: e.state ?? "",
                    method: deliveryMethod,
                    sendId: e.sendId,
                    t: Date(timeIntervalSince1970: e.t)
                ))
            case "state":
                eventContinuation.yield(.state(e.state ?? "?", t: Date(timeIntervalSince1970: e.t)))
            case "link_state":
                eventContinuation.yield(.linkState(
                    linkId: e.linkId ?? 0,
                    state: e.state ?? "",
                    reason: e.reason ?? "",
                    inbound: e.inbound ?? false,
                    t: Date(timeIntervalSince1970: e.t)
                ))
            case "link_packet":
                eventContinuation.yield(.linkPacket(
                    linkId: e.linkId ?? 0,
                    data: (try? (e.dataHex ?? "").hexToData()) ?? Data(),
                    t: Date(timeIntervalSince1970: e.t)
                ))
            case "link_identified":
                eventContinuation.yield(.linkIdentified(
                    linkId: e.linkId ?? 0,
                    identityHashHex: e.identityHashHex ?? "",
                    t: Date(timeIntervalSince1970: e.t),
                    publicKeyHex: e.publicKeyHex
                ))
            case "health":
                eventContinuation.yield(.health(
                    pending: e.pending ?? -1,
                    hbAgeSeconds: e.hbAge ?? -1,
                    threads: e.threads,
                    t: Date(timeIntervalSince1970: e.t)
                ))
            default:
                // Unknown kind (forward-compatible): drop, don't crash.
                continue
            }
        }
        // Ack the cursor only if this batch is still the live incarnation: a
        // stop() during the loop bumped startGeneration, and acking a stale
        // batch would advance the cursor past rows the new incarnation has not
        // yet seen (the new node re-emits its own events on its own drain).
        if let ackSeq {
            let stillLive = stateLock.withLock { myGeneration == startGeneration }
            if stillLive {
                let reply = try? await roundTrip(.ackInbox(maxSeq: ackSeq), op: "ackInbox")
                let acknowledged: Bool
                if case .ok(let payload) = reply, let payload {
                    acknowledged = (try? JSONDecoder().decode(Bool.self, from: payload)) == true
                } else {
                    acknowledged = false
                }
                // A lost/failed ack must replay the page, not spin IPC at full
                // speed. Successful acks immediately fetch the next page, even
                // when no new Darwin ping arrives while the app catches up.
                if !acknowledged {
                    try? await Task.sleep(nanoseconds: 1_000_000_000)
                }
                stateLock.withLock {
                    if myGeneration == startGeneration { rescanRequested = true }
                }
            }
        }
    }

    @discardableResult
    public func announce(displayName: String) async throws -> Bool {
        try await marshalBool(.announce(displayName: displayName), op: "announce")
    }

    @discardableResult
    public func announceTelephony(displayName: String) async throws -> Bool {
        try await marshalBool(.announceTelephony(displayName: displayName), op: "announceTelephony")
    }

    public func statusSnapshot() async -> StatusSnapshot? {
        // Best-effort: a failed round-trip / unsupported reply yields nil (same
        // contract as the other backends when the stack isn't up).
        guard let response = try? await roundTrip(.statusSnapshot, op: "statusSnapshot"),
              case .ok(let payload) = response, let payload else {
            return nil
        }
        return try? JSONDecoder().decode(StatusSnapshot.self, from: payload)
    }

    public func nextHopInterface(destHashHex: String) async -> String? {
        // Best-effort: a failed round-trip / missing node yields nil (the
        // caller hides the card rather than guessing). The payload is a
        // JSON `String?` — `null` decodes to a nil inner value.
        // Hard 2 s bound: this runs inline on the send path and the delivery
        // observer, so a wedged NE must degrade to "unknown" (card hidden),
        // never stall the caller waiting on an indefinite IPC reply.
        guard let response = try? await roundTrip(
            .nextHopInterface(destHashHex: destHashHex), op: "nextHopInterface", deadline: 2),
            case .ok(let payload) = response, let payload else {
            return nil
        }
        return (try? JSONDecoder().decode(String?.self, from: payload)) ?? nil
    }

    public func bleConnections() async -> [BLEConnectionInfo] {
        // Native BLE peers live in the NE's Python RNS BLE interface.
        // Round-trip the snapshot DTO and map it onto the UI `BLEConnectionInfo`
        // (deriving displayName / connectionType / signalQuality the same way the
        // foreground path does in `AppServices.getBLEConnectionInfos`).
        guard let response = try? await roundTrip(.bleConnections, op: "bleConnections"),
              case .ok(let payload) = response, let payload,
              let snapshots = try? JSONDecoder().decode([BLEPeerSnapshot].self, from: payload) else {
            return []
        }
        let now = Date()
        return snapshots.map { s in
            BLEConnectionInfo(
                identityHex: s.identityHash,
                identityHash: s.identityHash,
                displayName: String(s.identityHash.prefix(8)),
                rssi: s.rssi,
                connected: true,
                lastSeen: s.lastActivity,
                lastActivity: s.lastActivity,
                connectionType: s.isOutgoing ? "central" : "peripheral",
                connectionDuration: max(0, now.timeIntervalSince(s.connectedAt)),
                isOutgoing: s.isOutgoing,
                mtu: s.mtu,
                bytesSent: s.bytesSent,
                bytesReceived: s.bytesReceived,
                packetsSent: s.packetsSent,
                packetsReceived: s.packetsReceived,
                signalQuality: SignalQuality.quality(forRssi: s.rssi)
            )
        }
    }

    /// Disconnect a BLE peer by identity hash. In background hosting the NE owns the radio,
    /// so the link is dropped NE-side. Degrades to false when the round-trip
    /// fails or no connected peer with that identity exists.
    @discardableResult
    public func disconnectBLEPeer(identityHashHex: String) async -> Bool {
        guard let response = try? await roundTrip(.bleDisconnect(identityHashHex: identityHashHex), op: "bleDisconnect"),
              case .ok(let payload) = response, let payload,
              let ok = try? JSONDecoder().decode(Bool.self, from: payload) else {
            return false
        }
        return ok
    }

    @discardableResult
    public func persist() async -> Bool {
        guard let response = try? await roundTrip(.persist, op: "persist") else { return false }
        if case .ok = response { return true }
        return false
    }

    public func registeredDestinationHashes() async -> [String] {
        guard let response = try? await roundTrip(.registeredDestinationHashes, op: "registeredDestinationHashes"),
              case .ok(let payload) = response, let payload,
              let hashes = try? JSONDecoder().decode([String].self, from: payload) else {
            return []
        }
        return hashes
    }

    // MARK: - RnsLxmf

    /// Publish canonical fields with bounded writes. The temporary and final
    /// names are direct children of the App-Group staging directory, so the
    /// final move is atomic and no process-local fallback can leak into IPC.
    private func stageFields(
        _ fields: [UInt8: Any],
        fileAttachments: [RnsFileAttachment]?
    ) throws -> StagedFileReference {
        guard let container = stagingContainerURL,
              let directory = AppGroupPaths.stagedFieldsDirectoryURL(containerURL: container) else {
            throw CocoaError(.fileWriteUnknown)
        }
        let fileName = "\(UUID().uuidString).fields"
        let placeholder = try StagedFileReference(fileName: fileName, length: 0)
        guard let finalURL = AppGroupPaths.stagedFileURL(placeholder, containerURL: container) else {
            throw CocoaError(.fileWriteUnknown)
        }
        let temporaryURL = directory.appendingPathComponent(".\(UUID().uuidString).tmp")
        do {
            let length = try LxmfFieldCodec.write(
                fields, to: temporaryURL, fileAttachments: fileAttachments,
                chunkSize: Self.stagedFieldsChunkBytes
            )
            let reference = try StagedFileReference(fileName: fileName, length: length)
            try FileManager.default.moveItem(at: temporaryURL, to: finalURL)
            return reference
        } catch {
            try? FileManager.default.removeItem(at: temporaryURL)
            throw error
        }
    }

    private func removeStagedFile(_ reference: StagedFileReference?) {
        guard let reference,
              let url = AppGroupPaths.stagedFileURL(reference, containerURL: stagingContainerURL) else {
            return
        }
        try? FileManager.default.removeItem(at: url)
    }

    @discardableResult
    public func sendLxmfMessage(
        destHashHex: String,
        content: String,
        method: LXDeliveryMethod,
        imageData: Data?,
        imageFormat: String?,
        fileAttachments: [RnsFileAttachment]?,
        audioAttachment: RnsAudio?,
        iconAppearance: IconAppearance?,
        replyToMessageHashHex: String?,
        replyQuotedContent: String?,
        extraFields: [UInt8: Data]?
    ) async throws -> SendOutcome {
        try await sendLxmfMessage(destHashHex: destHashHex, content: content, method: method,
            failureFallbackMethod: nil, imageData: imageData, imageFormat: imageFormat,
            fileAttachments: fileAttachments, audioAttachment: audioAttachment, iconAppearance: iconAppearance,
            replyToMessageHashHex: replyToMessageHashHex, replyQuotedContent: replyQuotedContent, extraFields: extraFields)
    }

    public func sendLxmfMessage(
        destHashHex: String,
        content: String,
        method: LXDeliveryMethod,
        failureFallbackMethod: LXDeliveryMethod?,
        imageData: Data?,
        imageFormat: String?,
        fileAttachments: [RnsFileAttachment]?,
        audioAttachment: RnsAudio?,
        iconAppearance: IconAppearance?,
        replyToMessageHashHex: String?,
        replyQuotedContent: String?,
        extraFields: [UInt8: Data]?
    ) async throws -> SendOutcome {
        if method != .propagated, let resolved = try? await resolvePath(destHashHex: destHashHex), !resolved {
            return .requestingPath
        }
        // Assemble the canonical field map APP-SIDE, then stream its MessagePack
        // representation into App-Group storage. The live IPC carries only a
        // bounded file reference; the NE never receives a packed-fields Data or
        // a hexadecimal/base64 payload string.
        let fields = LxmfFieldCodec.buildFieldMap(
            imageData: imageData, imageFormat: imageFormat,
            fileAttachments: fileAttachments, audioAttachment: audioAttachment, iconAppearance: iconAppearance,
            replyToMessageHashHex: replyToMessageHashHex, replyQuotedContent: replyQuotedContent,
            extraFields: extraFields, loadFileBackedData: false)
        // A5c — durable outbox. The round-trip throws `BackendError.ipcFailed`
        // when the NE is unreachable (nil / garbled reply). Catch that here and
        // treat it the same as the NE answering `.error` / `.unsupported`: the NE
        // did NOT accept the send, so persist it to the App-Group outbox and
        // return `.queued` only when that durable append succeeds — the NE replays
        // it after a wake-up IPC (and on its next start as a legacy fallback). A
        // failed append returns a failed send outcome.
        //
        // P1 #6 (send-response ambiguity): assign ONE stable `sendId` to this
        // logical send and use it in BOTH the live IPC request and the outbox
        // fallback. The NE dedups on it, so if the live reply is lost (the app
        // enqueues) and the NE had already sent it, a wake-up or startup replay
        // sees the recorded id and does not send it a second time.
        let sendId = UUID().uuidString
        let sourceIdentityHashHex = sourceIdentityHashHexProvider()
        var stagedFile: StagedFileReference?
        if !fields.isEmpty {
            do {
                // An extraFields entry with the same ID replaces the typed
                // attachment field in buildFieldMap, so only override it when
                // the typed attachments are the canonical source.
                let typedAttachments = extraFields?[LxmfFields.FIELD_FILE_ATTACHMENTS] == nil
                    ? fileAttachments : nil
                stagedFile = try stageFields(fields, fileAttachments: typedAttachments)
            } catch {
                // Without a published file there is no bounded durable
                // representation to enqueue. Never pack/base64 the payload as
                // a last-resort fallback for a large live send.
                return .other("The message could not be staged for retry.")
            }
        }
        let request: ProxyRequest
        if let stagedFile {
            request = .lxmfSendStaged(
                destHashHex: destHashHex, content: content, method: method.rawValue,
                stagedFile: stagedFile, sendId: sendId,
                failureFallbackMethod: failureFallbackMethod?.rawValue,
                sourceIdentityHashHex: sourceIdentityHashHex
            )
        } else {
            // Empty field maps retain the legacy request shape.
            request = .lxmfSend(
                destHashHex: destHashHex, content: content, method: method.rawValue,
                fieldsData: Data(), sendId: sendId,
                failureFallbackMethod: failureFallbackMethod?.rawValue,
                sourceIdentityHashHex: sourceIdentityHashHex
            )
        }
        let response: ProxyResponse
        do {
            response = try await roundTrip(request, op: "lxmfSend")
        } catch {
            // Ambiguous transport failure: admit the same stable send to the
            // outbox before releasing the only staged copy of the fields.
            return await enqueueToOutbox(
                destHashHex: destHashHex, content: content, method: method.rawValue,
                fieldsData: nil, sendId: sendId,
                failureFallbackMethod: failureFallbackMethod?.rawValue, stagedFile: stagedFile,
                sourceIdentityHashHex: sourceIdentityHashHex
            )
        }
        switch response {
        case .ok(let payload):
            guard let payload,
                  let outcome = try? JSONDecoder().decode(ProxySendOutcome.self, from: payload) else {
                // A malformed reply is also ambiguous; never clean up without
                // durable admission.
                return await enqueueToOutbox(
                    destHashHex: destHashHex, content: content, method: method.rawValue,
                    fieldsData: nil, sendId: sendId,
                    failureFallbackMethod: failureFallbackMethod?.rawValue, stagedFile: stagedFile,
                    sourceIdentityHashHex: sourceIdentityHashHex
                )
            }
            removeStagedFile(stagedFile)
            // Surface a degraded dedup guard: the message went out, so the outcome
            // stays .queued (flipping to failure would make the app re-enqueue and
            // double-send, strictly worse). But when the NE could not persist the
            // sendId, log loudly so the lost-reply re-enqueue risk is visible.
            if outcome.idPersisted == false {
                Self.log.warning("send committed but sendId NOT persisted to the sent-id store - lost-reply double-send guard degraded for this message")
            }
            // Live IPC success — behave exactly as before (real LXMF hash from NE).
            return Self.sendOutcome(from: outcome, sendId: sendId)
        case .error, .unsupported:
            // NE answered but did NOT accept the send (node not running / send
            // rejected). Persist for replay rather than dropping it.
            return await enqueueToOutbox(
                destHashHex: destHashHex, content: content, method: method.rawValue,
                fieldsData: nil, sendId: sendId,
                failureFallbackMethod: failureFallbackMethod?.rawValue, stagedFile: stagedFile,
                sourceIdentityHashHex: sourceIdentityHashHex
            )
        }
    }

    /// Persist an undelivered send to the durable App-Group outbox and return an
    /// optimistic `.queued` outcome so the UI shows it pending (the NE replays the
    /// queue after a wake-up IPC or on its next `start()`, A5c). If durable admission fails, return a
    /// failed `.other` outcome instead of falsely reporting the send as queued.
    ///
    /// `sendId` (P1 #6) is the stable id this logical send was sent with over IPC;
    /// the NE's replay dedups on it. `messageHashHex` is stored `nil`: the real
    /// LXMF hash is computed NE-side at pack time and this proxy (RNSAPI-only, no
    /// protocol `Identity`) cannot derive it (see `OutboxEntry.messageHashHex`).
    /// The returned `.queued` hash is therefore empty, matching the existing
    /// "no real hash yet" shape (the live path's `ProxySendOutcome.detail` is
    /// likewise empty until the NE packs).
    private func enqueueToOutbox(destHashHex: String, content: String, method: String, fieldsData: Data?, sendId: String, failureFallbackMethod: String? = nil, stagedFile: StagedFileReference? = nil, sourceIdentityHashHex: String? = nil) async -> SendOutcome {
        let entry = OutboxEntry(
            destHashHex: destHashHex,
            content: content,
            method: method,
            fieldsData: fieldsData,
            messageHashHex: nil,
            sendId: sendId,
            createdAt: Date().timeIntervalSince1970,
            failureFallbackMethod: failureFallbackMethod,
            stagedFile: stagedFile,
            sourceIdentityHashHex: sourceIdentityHashHex
        )
        let destPrefix = String(destHashHex.prefix(8))
        guard outboxQueue.append(entry) else {
            Self.log.error("Node unreachable - could not append LXMF send to durable outbox (dest=\(destPrefix, privacy: .public)…")
            return .other("The message could not be saved for retry.")
        }
        // The startup replay may already have drained an empty queue and exited.
        // Notify the still-running NE only after the durable append succeeds so
        // this later entry cannot remain pending until a node restart. Wait only
        // for the lightweight arm acknowledgement; replay itself remains async,
        // and replay dedup and confirmation still own all send semantics.
        _ = try? await roundTrip(.wakeOutboxReplay, op: "wakeOutboxReplay", deadline: 1)
        Self.log.info("Node unreachable - queued LXMF send to durable outbox (dest=\(destPrefix, privacy: .public)…")
        // Durable admission now owns the staged reference. The file must remain
        // until the NE confirms replay; on admission failure it is also retained
        // for diagnosis/retry instead of being lost.
        return .queued(messageHash: "", sendId: sendId)
    }

    @discardableResult
    public func sendReaction(destHashHex: String, targetMessageHashHex: String, emoji: String) async throws -> SendOutcome {
        // Canonical FIELD_REACTION (0x40): {0x00: targetHashBytes, 0x01: emojiUTF8}
        // — a nested integer-keyed map. Pack it app-side (LxmfFieldCodec handles the
        // nested [UInt8:Any]) and route through the SAME `.lxmfSend` IPC path
        // (durable-outbox fallback) as text/image, instead of throwing. The NE
        // rebuilds the LXMessage from `fieldsData` and packs it onto the wire.
        guard let targetHash = Self.hexToData(targetMessageHashHex), !targetHash.isEmpty else {
            return .badHash
        }
        let reaction: [UInt8: Any] = [
            LxmfFields.REACTION_TO: targetHash,
            LxmfFields.REACTION_CONTENT: Data(emoji.utf8),
        ]
        let fieldsData = LxmfFieldCodec.pack([LxmfFields.FIELD_REACTION: reaction])
        let method = LXDeliveryMethod.opportunistic.rawValue
        // P1 #6: one stable id for this reaction, shared by the live IPC request
        // and the outbox fallback (reactions replay through the same dedup path).
        if let resolved = try? await resolvePath(destHashHex: destHashHex), !resolved { return .requestingPath }
        let sendId = UUID().uuidString
        let sourceIdentityHashHex = sourceIdentityHashHexProvider()
        let response: ProxyResponse
        do {
            response = try await roundTrip(
                .lxmfSend(destHashHex: destHashHex, content: "", method: method, fieldsData: fieldsData, sendId: sendId, sourceIdentityHashHex: sourceIdentityHashHex),
                op: "lxmfSend(reaction)")
        } catch {
            return await enqueueToOutbox(destHashHex: destHashHex, content: "", method: method, fieldsData: fieldsData, sendId: sendId, sourceIdentityHashHex: sourceIdentityHashHex)
        }
        switch response {
        case .ok(let payload):
            guard let payload,
                  let outcome = try? JSONDecoder().decode(ProxySendOutcome.self, from: payload) else {
                return .other("malformed send response")
            }
            return Self.sendOutcome(from: outcome, sendId: sendId)
        case .error, .unsupported:
            return await enqueueToOutbox(destHashHex: destHashHex, content: "", method: method, fieldsData: fieldsData, sendId: sendId, sourceIdentityHashHex: sourceIdentityHashHex)
        }
    }

    /// Lowercase/uppercase hex → `Data`. Local (RNSBackendProxy doesn't link the
    /// app-target `Data(hexString:)`); returns nil on odd length / non-hex.
    private static func hexToData(_ hex: String) -> Data? {
        let chars = Array(hex)
        guard chars.count % 2 == 0 else { return nil }
        var out = Data(capacity: chars.count / 2)
        var i = 0
        while i < chars.count {
            guard let byte = UInt8(String(chars[i...(i + 1)]), radix: 16) else { return nil }
            out.append(byte)
            i += 2
        }
        return out
    }

    @discardableResult
    public func setPropagationNode(destHashHex: String, stampCost: Int) async throws -> Bool {
        let value = try await commandObject(.setPropagationNode(destHashHex: destHashHex, stampCost: stampCost), op: "setPropagationNode")
        return value["ok"] as? Bool ?? false
    }

    public func propagationSync(timeout: TimeInterval) async throws -> PropagationSyncResult {
        let value = try await commandObject(.propagationSync(timeout: timeout), op: "propagationSync", deadline: timeout + 10)
        return PropagationSyncResult(ok: value["ok"] as? Bool ?? false,
            state: PropagationSyncResult.State(rawValue: value["state"] as? String ?? "") ?? .unknown,
            receivedMessages: value["received_messages"] as? Int ?? 0, reason: value["reason"] as? String ?? "")
    }

    public func cancelPropagationSync() async {
        _ = try? await commandObject(.cancelPropagationSync, op: "cancelPropagationSync")
    }

    public func discovery() async -> DiscoverySnapshot? {
        guard let response = try? await roundTrip(.discovery, op: "discovery"),
              case .ok(let data) = response, let data else { return nil }
        return try? JSONDecoder().decode(DiscoverySnapshot.self, from: data)
    }

    public func setIncomingMessageSizeLimitKB(_ limitKB: Int) async throws -> Bool {
        let value = try await commandObject(.incomingMessageLimit(limitKB: limitKB), op: "incomingMessageLimit")
        return value["ok"] as? Bool ?? false
    }

    public func rememberPeerIdentity(destHashHex: String, publicKey: Data) async -> Bool {
        let key = publicKey.map { String(format: "%02x", $0) }.joined()
        let value = try? await commandObject(.rememberPeer(destHashHex: destHashHex, publicKeyHex: key), op: "rememberPeer")
        return value?["ok"] as? Bool ?? false
    }

    private func resolvePath(destHashHex: String) async throws -> Bool {
        let value = try await commandObject(.resolvePath(destHashHex: destHashHex, timeout: 10), op: "resolvePath", deadline: 13)
        return value["ok"] as? Bool ?? false
    }

    private func commandObject(_ request: ProxyRequest, op: String, deadline: TimeInterval? = nil) async throws -> [String: Any] {
        let response = try await roundTrip(request, op: op, deadline: deadline)
        guard case .ok(let data) = response, let data,
              let object = try JSONSerialization.jsonObject(with: data) as? [String: Any] else {
            throw RNSError.backendNotReady
        }
        return object
    }

    // MARK: - RnsTelemetry

    @discardableResult
    public func sendLocationTelemetry(destHashHex: String, packed: Data, customMeta: Data?) async throws -> SendOutcome {
        // Location telemetry is just an empty-content LXMF message carrying
        // FIELD_TELEMETRY (0x02) + optional FIELD_CUSTOM_META (0xFD) — the exact
        // shape SwiftRNSBackend / PythonRNSBackend produce. Route it through the
        // same `.lxmfSend` IPC path (with durable-outbox fallback) the proxy uses
        // for text/image, rather than throwing: the NE packs + sends it like any
        // other LXMF message, so Sideband/Android peers render the shared location.
        var extra: [UInt8: Data] = [LxmfFields.FIELD_TELEMETRY: packed]
        if let customMeta { extra[LxmfFields.FIELD_CUSTOM_META] = customMeta }
        return try await sendLxmfMessage(
            destHashHex: destHashHex, content: "", method: .opportunistic,
            imageData: nil, imageFormat: nil, fileAttachments: nil,
            audioAttachment: nil, iconAppearance: nil,
            replyToMessageHashHex: nil, replyQuotedContent: nil, extraFields: extra
        )
    }

    // Collector-host mode is honest-unsupported on the Swift stack too — no-op
    // returning false here (background hosting: runs NE-side / not proxied yet).
    public func setTelemetryCollectorMode(enabled: Bool) async -> Bool { false }
    public func storeOwnTelemetry(packed: Data) async -> Bool { false }
    public func setTelemetryAllowedRequesters(_ allowedHashesHex: Set<String>) async -> Bool { false }

    // MARK: - RnsNomadnet

    public func fetchNomadNetPage(
        destHashHex: String,
        path: String,
        timeout: TimeInterval,
        formFields: [String: String]?
    ) async throws -> NomadNetFetchResult {
        // Background hosting: the NE owns transport/identity/pathTable, so the fetch runs
        // NE-side via the Python node's `nomadnet_fetch_op` and the result is
        // marshaled back over the seam. The NE self-bounds every step (path 15s,
        // link/request/response timeouts) so it always replies; we add an IPC
        // deadline of `timeout + slack` as a backstop against a never-arriving
        // reply (the seam has no timeout of its own).
        func fail(_ s: NomadNetFetchResult.Status) -> NomadNetFetchResult {
            NomadNetFetchResult(ok: false, status: s, data: Data(), contentType: "")
        }
        // The NE self-bounds the fetch at roughly awaitPath(15) + link(timeout)
        // + response(timeout + 2) ≈ 2·timeout + 17s, and it ALWAYS replies. The
        // app deadline must comfortably exceed that so it only fires when the NE
        // has truly wedged/died — never pre-empting a legitimately slow mesh-path
        // fetch (which would surface a false "timeout"). Slack added on top.
        let ipcDeadline = 2 * timeout + 30
        let response: ProxyResponse
        do {
            response = try await roundTrip(
                .nomadnetFetch(destHashHex: destHashHex, path: path, timeoutSeconds: timeout, formFields: formFields),
                op: "nomadnetFetch",
                deadline: ipcDeadline
            )
        } catch {
            // IPC failure / deadline hit — the user was actively waiting on this
            // page, so surface a timeout rather than a misleading "not started".
            return fail(.timeout)
        }
        switch response {
        case .ok(let payload):
            guard let payload,
                  let outcome = try? JSONDecoder().decode(ProxyNomadNetOutcome.self, from: payload) else {
                return fail(.unknown)
            }
            return NomadNetFetchResult(
                ok: outcome.ok,
                status: NomadNetFetchResult.Status(rawValue: outcome.status) ?? .unknown,
                data: outcome.data,
                contentType: outcome.contentType
            )
        case .error, .unsupported:
            // NE node not running / op not handled — degrade like a stopped backend.
            return fail(.notStarted)
        }
    }

    // MARK: - RnsTelephony
    //
    // The NE Python RNS owns the live RNS.Link (it has `open_link` / `link_send`
    // / `link_identify` / `link_teardown` + the inbound packet / identify / close
    // callbacks that feed the `link_*` drain events). These four ops marshal the
    // request side across the seam; the proxied `NetworkTransport` in the app
    // drives LXSTSwift's `Telephone` over them. Inbound audio frames ride the
    // `drainEvents` queue (the `link_packet` events) and are surfaced to the
    // transport via the `ColumbaPythonLink*` notifications that
    // `AppServices.handlePythonEvent` posts.

    /// One IPC round-trip that returns the NE's raw `{ok, link_id, reason}` JSON.
    /// `openLink` blocks up to ~10s inside the NE (the Python bounded path
    /// request), so the deadline is generous.
    private struct LinkOpenResult: Decodable {
        let ok: Bool
        let linkId: Int
        let reason: String
        enum CodingKeys: String, CodingKey {
            case ok
            case linkId = "link_id"
            case reason
        }
    }

    public func openLink(destHashHex: String, aspect: String, identityPublicKeyHex: String?) async throws -> (ok: Bool, linkId: Int, reason: String) {
        // The NE `open_link` does a bounded path request (up to ~10s) before
        // reporting unreachable. Give the IPC round-trip headroom on top.
        let response = try await roundTrip(
            .openLink(destHashHex: destHashHex, aspect: aspect, identityPublicKeyHex: identityPublicKeyHex ?? ""),
            op: "openLink",
            deadline: 15.0
        )
        switch response {
        case .ok(let payload):
            guard let payload, let result = try? JSONDecoder().decode(LinkOpenResult.self, from: payload) else {
                return (ok: false, linkId: 0, reason: "malformed-reply")
            }
            return (ok: result.ok, linkId: result.linkId, reason: result.reason)
        case .error(let message):
            return (ok: false, linkId: 0, reason: message)
        case .unsupported:
            return (ok: false, linkId: 0, reason: "unsupported")
        }
    }

    /// Send one opaque audio/signalling frame over the link. Bounded deadline:
    /// a wedged / jetsammed NE must degrade the frame to `ipcFailed` instead of
    /// hanging the audio pipeline. The transport treats a thrown error as a
    /// dropped frame (the codec has its own retransmission / comfort-noise).
    @discardableResult
    public func linkSend(linkId: Int, data: Data) async throws -> Bool {
        try await marshalBool(
            .linkSend(linkId: linkId, dataHex: data.toHex()),
            op: "linkSend",
            deadline: 0.5
        )
    }

    @discardableResult
    public func linkIdentify(linkId: Int) async throws -> Bool {
        try await marshalBool(.linkIdentify(linkId: linkId), op: "linkIdentify")
    }

    @discardableResult
    public func linkTeardown(linkId: Int) async throws -> Bool {
        try await marshalBool(.linkTeardown(linkId: linkId), op: "linkTeardown")
    }

    // MARK: - RnsTransportAdmin
    //
    // Interfaces are owned by the NE's transport in background hosting (the NE binds the
    // radios); live add/remove from the app isn't proxied yet. (Background hosting: runs
    // NE-side / not proxied yet.)

    @discardableResult
    public func addInterface(name: String) async throws -> (ok: Bool, reason: String) {
        // Background hosting now hot-attaches over the NE instead of throwing
        // unsupportedInProxy: the NE's `rns_bridge.add_interface` re-reads the
        // freshly-written shared config and `attach_interface`s the section onto
        // the live `Transport` (RNS 1.5.5). A bounded deadline keeps a wedged NE
        // from hanging the toggle. `reason` carries the op name for the caller's
        // log line (the NE returns a Bool, not a structured reason).
        let ok = try await marshalBool(.attachInterface(name: name), op: "attachInterface", deadline: 15.0)
        return (ok, ok ? "attached" : "attach-failed")
    }

    @discardableResult
    public func removeInterface(name: String) async throws -> (ok: Bool, reason: String) {
        // Background hosting now hot-detaches over the NE instead of throwing
        // unsupportedInProxy: the NE's `rns_bridge.remove_interface` calls
        // `detach_interface` on the live `Transport` (RNS 1.5.5, which tears
        // spawned children down too). Bounded deadline as with addInterface.
        let ok = try await marshalBool(.detachInterface(name: name), op: "detachInterface", deadline: 15.0)
        return (ok, ok ? "removed" : "detach-failed")
    }

    // MARK: - Capabilities

    /// Same backend-id as the embedded Python stack — in background hosting the NE runs
    /// Python RNS / LXMF, so the version strings come from the node.
    /// `hotReloadInterfaces` is now ON: background hosting hot-attaches / hot-detaches
    /// interfaces over the NE (RNS 1.5.5 live interface management), so interface
    /// changes apply immediately without a restart. Telemetry collector-host mode
    /// is still unsupported (not proxied in A5b).
    public var capabilities: BackendCapabilities {
        BackendCapabilities(
            backendId: .pythonEmbedded,
            versions: .init(reticulum: "1.5.5", lxmf: nil, lxst: nil, bleReticulum: nil),
            interfaces: .init(hotReloadInterfaces: true),
            telemetry: .init(
                collectorHostMode: .unsupported,
                storeOwnTelemetry: .unsupported,
                allowedRequestersFilter: .unsupported,
                degradationHint: "Collector-host telemetry is unavailable. Messaging, propagation, telephony, discovery, NomadNet, and live interface changes use the same node commands in either hosting mode."
            ),
            performance: .init(batteryProfileTuning: .unsupported, sharedInstanceAvailabilityChecks: false)
        )
    }

    // MARK: - Mapping helpers

    /// Marshal a request whose `.ok` payload is a JSON-encoded `Bool`. `deadline`
    /// bounds the round-trip (a wedged / jetsammed NE degrades to `ipcFailed`
    /// instead of hanging) - used by the per-frame `linkSend` voice path.
    private func marshalBool(_ request: ProxyRequest, op: String, deadline: TimeInterval? = nil) async throws -> Bool {
        let response = try await roundTrip(request, op: op, deadline: deadline)
        switch response {
        case .ok(let payload):
            guard let payload, let value = try? JSONDecoder().decode(Bool.self, from: payload) else {
                return false
            }
            return value
        case .error(let message):
            throw RNSError.generic(message: message, stackTraceText: nil)
        case .unsupported:
            throw RNSError.backendNotReady
        }
    }

    private static func sendOutcome(from outcome: ProxySendOutcome, sendId: String? = nil) -> SendOutcome {
        switch outcome.kind {
        case .queued:         return .queued(messageHash: outcome.detail ?? "", sendId: sendId)
        case .requestingPath: return .requestingPath
        case .badHash:        return .badHash
        case .notStarted:     return .notStarted
        case .other:          return .other(outcome.detail ?? "")
        }
    }
}
