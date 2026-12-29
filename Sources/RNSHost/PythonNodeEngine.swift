// Shared Python RNS/LXMF engine. Exactly one process holds NodeProcessLease.
// Both hosts use the same lifecycle, native radios, durable inbox, and outbox.
// Keep this module independent of RNSAPI/ReticulumSwift/LXMFSwift: all command
// data crossing the app seam is represented by Foundation types.

import Foundation
import Security

/// One interpreter and engine per process; startup obtains exclusive ownership
/// before initializing RNS. Python calls acquire the interpreter's GIL.
final class PythonNodeEngine: @unchecked Sendable {

    /// True once `start()` has brought the Python RNS node up.
    private(set) var isRunning = false
    private let stateLock = NSLock()
    private let lifecycleLock = NSLock()
    private let processLease = NodeProcessLease()

    /// Durable outbox recovery + send-response-ambiguity dedup (P1 #3 + #6). Both
    /// backings live in the shared App-Group container (the same place the app
    /// appends the outbox), so a send recorded here is visible across an NE restart.
    /// The NE is the sole runtime, so it owns both the read (`replayOutbox` at
    /// start) and the dedup (`lxmfSend` consults `sentIds` before sending).
    private let outboxReplay: Result<OutboxReplayCoordinator, Error>
    private let replayLock = NSLock()

    /// Identity hash of the node started by `start()` (from `local_info`).
    /// Replay is scoped to this identity: entries owned by another identity are
    /// held until that identity is active again.
    private var currentSourceIdentityHashHex: String?

    /// The in-flight outbox-retry task (P1 #4). Non-nil while the node is up and
    /// the retry loop is armed. Guarded by `stateLock`; the task is cancelled in
    /// `stop()` so it can never outlive the node it is retrying for.
    private var replayRetryTask: Task<Void, Never>?
    private var propagationSyncTask: Task<Void, Never>?

    /// Cadence between outbox-retry passes while the node is running (P1 #4): a
    /// transient send failure (peer not connected yet, router not warm) is
    /// re-attempted on this schedule instead of waiting for the next start.
    private static let replayRetryIntervalNs: UInt64 = 5_000_000_000

    /// The shared keychain group the app stored the identity in (resolved once,
    /// so the keychain access-group probe isn't repeated on every start).
    private var cachedAccessGroup: String?

    private init() {
        outboxReplay = Result { try OutboxReplayCoordinator() }
    }

    /// The engine instance owned by the running NE. Constructed lazily so the
    /// CPython interpreter is only touched from the tunnel provider's tasks.
    static let shared = PythonNodeEngine()

    // MARK: - Identity (shared keychain, Foundation-only read)
    //
    // The app stores the raw 64-byte RNS private-key blob as a
    // kSecClassGenericPassword item under service "com.columba.identity" /
    // account "reticulum-identity" in the SHARED keychain access group
    // (AppServices saves it there). We read the SAME item here (mirroring the
    // read the old NEReticulumNode did) so the Python engine starts with the
    // app's identity, without importing RNSAPI.

    private static let keychainService = "com.columba.identity"
    private static let keychainAccount = "reticulum-identity"
    private static let keychainGroupSuffix = sharedKeychainGroupSuffix

    /// Read the app's shared identity blob (raw private-key bytes), or nil when
    /// the app hasn't created one yet (first launch) - the caller treats that
    /// as "not ready" and retries.
    func loadSharedIdentityBytes() -> Data? {
        let group = resolvedSharedKeychainGroup()
        guard let group else {
            ExtensionDiagLog.log("[NE-PY-RNS] shared keychain group unresolved - no identity")
            return nil
        }
        var query: [String: Any] = [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: Self.keychainService,
            kSecAttrAccount as String: Self.keychainAccount,
            kSecMatchLimit as String: kSecMatchLimitOne,
            kSecReturnData as String: true,
            kSecAttrAccessGroup as String: group,
        ]
        var item: CFTypeRef?
        switch SecItemCopyMatching(query as CFDictionary, &item) {
        case errSecSuccess:
            guard let data = item as? Data, !data.isEmpty else {
                ExtensionDiagLog.log("[NE-PY-RNS] keychain identity item present but empty")
                return nil
            }
            return data
        case errSecItemNotFound:
            return nil
        default:
            ExtensionDiagLog.log("[NE-PY-RNS] keychain identity read failed (OSStatus=\(item == nil ? "n/a" : "present"))")
            return nil
        }
    }

    /// The shared keychain access group, resolved at runtime (no hardcoded team
    /// prefix - no deployment PII). Prefers the value the app resolved + shared
    /// via App-Group UserDefaults; falls back to probing (mirrors the old
    /// NEReticulumNode resolution).
    private func resolvedSharedKeychainGroup() -> String? {
        if let cached = cachedAccessGroup, !cached.isEmpty { return cached }
        if let shared = UserDefaults(suiteName: appGroupIdentifier)?
            .string(forKey: "resolvedSharedKeychainGroup"), !shared.isEmpty {
            cachedAccessGroup = shared
            return shared
        }
        guard let prefix = keychainAccessGroupPrefix() else { return nil }
        let group = "\(prefix).\(Self.keychainGroupSuffix)"
        cachedAccessGroup = group
        return group
    }

    /// Probe the keychain for the team-id prefix of this bundle's access group
    /// (a transient seed item, deleted after reading - mirrors
    /// AppServices.keychainAccessGroupPrefix).
    private func keychainAccessGroupPrefix() -> String? {
        let probe: [String: Any] = [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrAccount as String: "columba.bundleSeedProbe",
            kSecAttrService as String: "columba.bundleSeedProbe",
            kSecReturnAttributes as String: true,
            kSecMatchLimit as String: kSecMatchLimitOne,
        ]
        var result: CFTypeRef?
        var status = SecItemCopyMatching(probe as CFDictionary, &result)
        if status == errSecItemNotFound {
            status = SecItemAdd(probe as CFDictionary, &result)
        }
        SecItemDelete([
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrAccount as String: "columba.bundleSeedProbe",
            kSecAttrService as String: "columba.bundleSeedProbe",
        ] as CFDictionary)
        guard status == errSecSuccess,
              let attrs = result as? [String: Any],
              let group = attrs[kSecAttrAccessGroup as String] as? String,
              let prefix = group.components(separatedBy: ".").first,
              !prefix.isEmpty else { return nil }
        return prefix
    }

    // MARK: - Node lifecycle

    /// Read the app's configured incoming packed-message limit (KB) from the
    /// App Group defaults. Accepts Int, NSNumber, or a trimmed numeric String;
    /// absent or invalid values return nil so Python uses the 1024 KB default.
    private func incomingMessageSizeLimitKB() -> Int? {
        guard let defaults = UserDefaults(suiteName: appGroupIdentifier) else { return nil }
        let raw = defaults.object(forKey: "incoming_message_size_limit_kb")
        let parsed: Int?
        switch raw {
        case let value as Int:
            parsed = value
        case let value as NSNumber:
            parsed = value.intValue
        case let value as String:
            parsed = Int(value.trimmingCharacters(in: .whitespacesAndNewlines))
        default:
            parsed = nil
        }
        return parsed
    }

    /// Bring the Python RNS node up. Returns the local info JSON
    /// (`{"identity_hash":..., "destination_hash":...}`) on success, or nil
    /// when the app hasn't created a shared identity yet (the caller replies
    /// `.unsupported` so the app retries). Idempotent at the Python level
    /// (`rns_bridge.start` returns the existing local_info if already up).
    ///
    /// `displayName` rides in the `.start` request; it is passed to
    /// `rns_bridge.start` so the startup announce carries it.
    func start(displayName: String, host: NodeHostingMode = .networkExtension) -> String? {
        lifecycleLock.lock()
        defer { lifecycleLock.unlock() }
        guard NodeHostingMode.current == host, let root = AppGroupPaths.containerURL() else { return nil }
        let leaseURL = root.appendingPathComponent("rns-owner.lock")
        let tLease = CFAbsoluteTimeGetCurrent()
        guard processLease.acquire(at: leaseURL) else {
            ExtensionDiagLog.log("[RNS-HOST] another process owns the node")
            return nil
        }
        PythonNodeRuntime.shared.startupMark("lease", since: tLease)
        var started = false
        var attemptedStart = false
        defer {
            // The bridge `start` call ran the import chain under the startup
            // GC freeze (issue #229); restore collection once it has settled,
            // success or failure alike.
            if attemptedStart {
                PythonNodeRuntime.shared.reenableGC()
            }
            if !started && !isRunning {
                // A failed Python start may have allocated interfaces. Release
                // ownership only after Python confirms its cleanup completed.
                if !attemptedStart {
                    processLease.release()
                } else if let reply = PythonNodeRuntime.shared.callBridge("stop", payload: "{}"), Self.parse(reply)?.ok == true {
                    processLease.release()
                }
            }
        }
        // A NEW node incarnation is beginning (the node is not currently
        // running) - invalidate any BLE events still queued from the previous
        // incarnation so a stale event (e.g. a "peer disconnected" from the old
        // node) is not delivered to THIS node's callbacks, where it could drop a
        // peer that is connected here. Only discard on a real (re)start: an
        // idempotent .start while the node is ALREADY running reuses the same
        // Python node (isRunning stays true), so its waiting BLE events are
        // still valid and must NOT be dropped. PythonNodeBridgeHook lives in the
        // same NE target. (iter-3 finding + iter-4 refinement.)
        stateLock.lock()
        let restarting = !isRunning
        stateLock.unlock()
        if restarting {
            // A new incarnation must re-establish its identity from
            // `local_info`; never carry a previous incarnation's hash.
            currentSourceIdentityHashHex = nil
            PythonNodeBridgeHook.shared.discardPendingEvents()
        }
        if PythonNodeRuntime.shared.state != .running {
            // CPython not initialized yet (shouldn't happen - startTunnel boots
            // it) - try to init synchronously; if that fails we're not ready.
            if case .failure(let err) = PythonNodeRuntime.shared.start() {
                ExtensionDiagLog.log("[NE-PY-RNS] start: python not ready (init failed: \(err.localizedDescription))")
                return nil
            }
        }
        guard let identity = loadSharedIdentityBytes() else {
            ExtensionDiagLog.log("[NE-PY-RNS] start: no shared identity yet - not ready")
            return nil
        }
        let configDir = Self.sharedConfigDir()
        // rns_bridge.start requires identity_path even when identity_bytes is
        // supplied (the bytes win; the path is a fallback). Co-locate it in the
        // shared config dir (the app also writes identity.bin there).
        let identityPath = (configDir as NSString).appendingPathComponent("identity.bin")
        // The `block_unknown_senders` privacy toggle lives in the app's standard
        // UserDefaults (unreachable from the NE), so the app mirrors it into the
        // AppGroup suite (`block_unknown_senders`). The NE passes it to Python so
        // inbound from unknown senders is dropped BEFORE the NE persists the row
        // (the app can't drop a row it never sees).
        let blockUnknownSenders = UserDefaults(suiteName: appGroupIdentifier)?
            .bool(forKey: "block_unknown_senders") ?? false
        var kwargs: [String: Any] = [
            "config_dir": configDir,
            "identity_path": identityPath,
            "display_name": displayName,
            "identity_bytes": Self.b64Wrapper(identity),
            "block_unknown_senders": blockUnknownSenders,
            "host_persistence": "ne",
        ]
        if let incomingLimitKB = incomingMessageSizeLimitKB() {
            kwargs["incoming_message_size_limit_kb"] = incomingLimitKB
        }
        attemptedStart = true
        guard let payload = Self.payload(kwargs: kwargs),
              let out = PythonNodeRuntime.shared.callBridge("start", payload: payload) else {
            ExtensionDiagLog.log("[NE-PY-RNS] start: bridge call failed to build/dispatch")
            return nil
        }
        guard let (ok, result, error) = Self.parse(out) else {
            ExtensionDiagLog.log("[NE-PY-RNS] start: unparseable bridge reply")
            return nil
        }
        if !ok {
            ExtensionDiagLog.log("[NE-PY-RNS] start failed: \(error ?? "(no error)")")
            return nil
        }
        stateLock.lock(); isRunning = true; stateLock.unlock()
        // Clear before re-establishing: a failed identity lookup must leave
        // the cache nil (fail-closed replay), not a stale previous value.
        currentSourceIdentityHashHex = nil
        if let info = localInfo(),
           let obj = Self.dict(from: info),
           let hash = obj["identity_hash"] as? String, !hash.isEmpty {
            currentSourceIdentityHashHex = hash
        }
        ExtensionDiagLog.log("[NE-PY-RNS] start OK: \(result ?? "")")
        // Python-side stage breakdown (reticulum/identity/router/register) for
        // the [STARTUP] markers - localizes the low-RAM stall (issue #229).
        if let timing = PythonNodeRuntime.shared.callBridge("startup_timing", payload: "{}"),
           let (tok, tres, _) = Self.parse(timing), tok {
            ExtensionDiagLog.log("[STARTUP] python stages: \(tres ?? "")")
        }
        // Restore the saved relay before recovering sends, including when iOS
        // relaunches the extension while the app is suspended.
        if let config = PropagationSeamConfig.loadFromAppGroup(), let hash = config.propagationNodeHash {
            _ = call("set_propagation_node", kwargs: ["dest_hash_hex": hash.map { String(format: "%02x", $0) }.joined(), "stamp_cost": config.stampCost])
        }
        // Start replay off the startup path. The first pass is immediate,
        // then the worker sleeps only if it found actual retryable entries.
        armReplayRetry()
        if restarting { armPropagationSync() }
        started = true
        return result
    }

    /// Arm the bounded outbox-retry loop (P1 #4). One task, started only while the
    /// node is up; it re-runs `replayOutbox()` every `replayRetryInterval` while the
    /// outbox still has entries, and stops itself the moment the queue drains or the
    /// node stops. Idempotent: a re-start or explicit durable-admission wake-up
    /// cancels any prior task before arming a new one, so retry loops never stack.
    /// Safe to run alongside live sends because the
    /// retry is a single sequential task (one pass at a time) and `lxmfSend` dedups
    /// on `sendId` under the file lock.
    func armReplayRetry() {
        stateLock.lock()
        guard isRunning else { stateLock.unlock(); return }
        replayRetryTask?.cancel()
        replayRetryTask = Task { [weak self] in
            guard let self else { return }
            while !Task.isCancelled {
                let running = self.stateLock.withLock { self.isRunning }
                if !running { return }
                guard self.replayOutbox() else { return }
                try? await Task.sleep(nanoseconds: Self.replayRetryIntervalNs)
            }
        }
        stateLock.unlock()
    }

    /// The node owns retrieval in both hosts. In the extension this continues
    /// while the UI is suspended; a foreground node resumes when its app does.
    /// Re-read the seam each pass so relay/interval/enable edits need no restart.
    private func armPropagationSync() {
        propagationSyncTask?.cancel()
        propagationSyncTask = Task.detached { [weak self] in
            var schedule = NodePropagationSchedule()
            while !Task.isCancelled {
                do { try await Task.sleep(nanoseconds: 2_000_000_000) }
                catch { return }
                guard let self else { return }
                self.performScheduledPropagationSync(schedule: &schedule)
            }
        }
    }

    private func performScheduledPropagationSync(schedule: inout NodePropagationSchedule) {
        // Serialize with stop/start. A cancelled old worker must never touch a
        // new node, even if it was waiting for this lock during a restart.
        lifecycleLock.lock()
        defer { lifecycleLock.unlock() }
        guard !Task.isCancelled, isRunning else { return }
        let config = PropagationSeamConfig.loadFromAppGroup()
        guard schedule.shouldSync(config: config, now: Date()) else { return }
        // Selection commands own the live relay. Reapplying the persisted
        // snapshot here can undo a clear/change whose persistence is pending.
        _ = propagationSync(timeout: 20.0)
    }

    /// Manual and scheduled retrieval share success publication. The history
    /// lives in the App Group so a suspended or cold-started UI can catch up.
    func propagationSync(timeout: TimeInterval) -> String? {
        let result = call("propagation_sync", kwargs: ["timeout": timeout])
        PropagationSyncStateSnapshot.publishSuccessfulResult(Self.dict(from: result))
        return result
    }

    @discardableResult
    func stop() -> Bool {
        lifecycleLock.lock()
        defer { lifecycleLock.unlock() }
        // Drop the cached identity on every stop path (including the
        // not-running early return) so a restart can never resurrect a
        // stale identity from a previous incarnation.
        currentSourceIdentityHashHex = nil
        guard PythonNodeRuntime.shared.state == .running else { return !isRunning }
        guard let reply = PythonNodeRuntime.shared.callBridge("stop", payload: Self.payload(kwargs: [:]) ?? "{}"), Self.parse(reply)?.ok == true else {
            ExtensionDiagLog.log("[RNS-HOST] stop failed; retaining process ownership")
            return false
        }
        stateLock.lock()
        isRunning = false
        replayRetryTask?.cancel()
        replayRetryTask = nil
        propagationSyncTask?.cancel()
        propagationSyncTask = nil
        stateLock.unlock()
        processLease.release()
        ExtensionDiagLog.log("[NE-PY-RNS] stop")
        return true
    }

    /// Foreground-mode owner only: drop the lease flock before iOS suspends
    /// the app. iOS SIGKILLs (0xdead10cc) any process suspended while holding
    /// a file lock in the App Group container, and suspension freezes the
    /// node's threads anyway, so the lock protects nothing across it.
    ///
    /// Deliberately does NOT take `lifecycleLock`: the reporter's kill
    /// happened with a startup in flight holding that lock, so releasing the
    /// lease must work exactly then. `NodeProcessLease` serializes itself.
    func releaseLeaseForBackground() {
        processLease.releaseForBackground()
    }

    /// Re-take the lease after returning from suspension. Returns false when
    /// a live node could not reclaim ownership. While foreground mode is the
    /// selected host the extension re-checks hosting before initializing its
    /// own node, so contention here should be impossible; the caller logs and
    /// keeps the node rather than tearing a working session down.
    func reacquireLeaseAfterForeground() -> Bool {
        stateLock.lock()
        let running = isRunning
        stateLock.unlock()
        guard running else {
            // No live node in THIS snapshot. The lease still self-restores
            // if it was held at background time (a start() in flight
            // acquired it before isRunning flips); otherwise this only
            // clears the refusal flag so a later start() can acquire.
            return processLease.resumeFromBackground(reacquireAt: nil)
        }
        guard let root = AppGroupPaths.containerURL() else { return false }
        return processLease.resumeFromBackground(
            reacquireAt: root.appendingPathComponent("rns-owner.lock"))
    }

    // MARK: - Bridge op wrappers (used by PacketTunnelProvider.dispatchPython)

    /// `rns_bridge.announce(display_name)` → `{ok, reason}`.
    func announce(displayName: String) -> [String: Any]? {
        Self.dict(from: call("announce", kwargs: ["display_name": displayName]))
    }

    /// `rns_bridge.announce_telephony(display_name)` → `{ok, reason}`.
    func announceTelephony(displayName: String) -> [String: Any]? {
        Self.dict(from: call("announce_telephony", kwargs: ["display_name": displayName]))
    }

    /// `rns_bridge.status()` → the snake_case status snapshot JSON the app decodes.
    /// Returns the raw result JSON string (forwarded directly to the IPC).
    func status() -> String? {
        call("status", kwargs: [:])
    }

    /// `rns_bridge.next_hop_interface(dest_hash_hex)` → `{ok, interface}`.
    func nextHopInterface(destHashHex: String) -> [String: Any]? {
        Self.dict(from: call("next_hop_interface", kwargs: ["dest_hash_hex": destHashHex]))
    }

    /// `rns_bridge.local_info()` → `{identity_hash, destination_hash}`.
    func localInfo() -> String? {
        call("local_info", kwargs: [:])
    }

    /// `rns_bridge.drain_events()` → `[{kind, ...}, ...]`. Non-announce events are
    /// dropped by the caller; returning nil here means the bridge call failed.
    func drainEvents() -> [[String: Any]]? {
        guard let json = call("drain_events", kwargs: [:]),
              let data = json.data(using: .utf8),
              let arr = (try? JSONSerialization.jsonObject(with: data)) as? [[String: Any]] else {
            return nil
        }
        return arr
    }

    /// `rns_bridge.ack_inbox(max_seq)` - advance the durable-inbox consumer
    /// cursor (Contract §5). The app calls this after it has processed a drained
    /// batch, passing the highest `seq` in that batch; the NE deletes only rows
    /// at or below the cursor. Return true only after Python commits. A failure
    /// leaves the page replayable and the app retries with a delay.
    func ackInbox(maxSeq: Int) -> Bool {
        call("ack_inbox", kwargs: ["max_seq": maxSeq]) == "true"
    }

    /// `rns_bridge.persist()` → `{ok, ...}`.
    func persist() -> [String: Any]? {
        Self.dict(from: call("persist", kwargs: [:]))
    }

    /// `rns_bridge.add_interface(name)` → `{ok, reason}`. Hot-attach an interface
    /// to the live NE node without a restart (RNS 1.5.5). The app has already
    /// rewritten the shared App-Group config, so the NE re-reads the fresh
    /// `[[name]]` section. Returns nil if the bridge call itself failed (vs.
    /// `{"ok": false, "reason": ...}` which means the attach was rejected).
    func attachInterface(name: String) -> [String: Any]? {
        Self.dict(from: call("add_interface", kwargs: ["name": name]))
    }

    /// `rns_bridge.remove_interface(name)` → `{ok, reason}`. Hot-detach an
    /// interface from the live NE node without a restart (RNS 1.5.5, which tears
    /// the interface's spawned children down too). Returns nil if the bridge call
    /// itself failed.
    func detachInterface(name: String) -> [String: Any]? {
        Self.dict(from: call("remove_interface", kwargs: ["name": name]))
    }

    /// Send one outbound LXMF message through the Python engine, with
    /// send-response-ambiguity dedup (P1 #6). If `sendId` is already recorded in
    /// `sentIds`, the send was already delivered (a lost live reply led the app to
    /// re-queue the same id) - skip it and return a "committed" dict so the caller
    /// treats it as sent. Otherwise send and, on a committed (`ok`) result, record
    /// the id so a later drain/restart does not send it again. When a fields
    /// descriptor is supplied, live bytes are borrowed from that file instead of
    /// being hex-encoded; replay callers keep the existing inline/frame paths.
    func lxmfSend(destHashHex: String, content: String, method: String, fieldsHex: String, sendId: String? = nil, failureFallbackMethod: String? = nil, replay: Bool = false, fieldsDescriptor: Int32? = nil, fieldsOffset: UInt64 = 0, fieldsLength: Int = 0, sourceIdentityHashHex: String? = nil) -> [String: Any]? {
        guard let outboxReplay = try? self.outboxReplay.get() else {
            ExtensionDiagLog.log("[NE-PY-RNS] lxmfSend unavailable: durable outbox initialization failed")
            return ["ok": false, "reason": "durable-outbox-unavailable"]
        }
        if let sendId, outboxReplay.sentIds.contains(sendId, sourceIdentityHashHex: sourceIdentityHashHex) {
            ExtensionDiagLog.log("[NE-PY-RNS] lxmfSend: sendId already sent, dedup skip")
            return ["ok": true, "deduped": true, "message_hash": ""]
        }
        // Live identity validation: Python packs and signs with the RUNNING
        // identity, so a send captured for identity A must never be transmitted
        // as B. Dispatch only when the requested identity matches the running
        // one; a mismatch (or an unestablished running identity) fails closed
        // into the durable outbox, preserving the staged fields and sendId for
        // replay when the owning identity returns. Replay entries are already
        // durable, so they are refused without re-appending.
        let runningIdentity = currentSourceIdentityHashHex
        guard let requested = sourceIdentityHashHex, let running = runningIdentity, requested == running else {
            if replay {
                ExtensionDiagLog.log("[NE-PY-RNS] lxmfSend: replay refused, requested identity \(sourceIdentityHashHex ?? "nil") != running \(runningIdentity ?? "nil")")
                return ["ok": false, "reason": "identity-mismatch"]
            }
            if fieldsDescriptor != nil {
                // File-backed live bytes cannot be durably admitted from
                // fieldsHex; refuse rather than dropping the attachment.
                ExtensionDiagLog.log("[NE-PY-RNS] lxmfSend: identity \(sourceIdentityHashHex ?? "nil") != running \(runningIdentity ?? "nil") with file-backed fields, refusing dispatch (sendId=\(sendId ?? "nil"))")
                return ["ok": false, "reason": "identity-mismatch"]
            }
            guard fieldsHex.isEmpty || Self.data(fromHex: fieldsHex) != nil else {
                ExtensionDiagLog.log("[NE-PY-RNS] lxmfSend WARNING: malformed fieldsHex, refusing durable admission (sendId=\(sendId ?? "nil"))")
                return ["ok": false, "reason": "identity-mismatch"]
            }
            let entry = OutboxEntry(
                destHashHex: destHashHex, content: content, method: method,
                fieldsData: fieldsHex.isEmpty ? nil : Self.data(fromHex: fieldsHex),
                messageHashHex: nil, sendId: sendId,
                createdAt: Date().timeIntervalSince1970,
                failureFallbackMethod: failureFallbackMethod,
                sourceIdentityHashHex: sourceIdentityHashHex)
            guard outboxReplay.queue.append(entry) else {
                ExtensionDiagLog.log("[NE-PY-RNS] lxmfSend WARNING: identity \(sourceIdentityHashHex ?? "nil") != running \(runningIdentity ?? "nil") and durable admission failed (sendId=\(sendId ?? "nil"))")
                return ["ok": false, "reason": runningIdentity == nil ? "unknown-running-identity" : "identity-mismatch"]
            }
            ExtensionDiagLog.log("[NE-PY-RNS] lxmfSend: identity \(sourceIdentityHashHex ?? "nil") != running \(runningIdentity ?? "nil") - durably queued (sendId=\(sendId ?? "nil"))")
            return ["ok": true, "queued": true, "message_hash": ""]
        }
        var res: [String: Any]?
        if let fieldsDescriptor {
            // Live attachment bytes stay in a borrowed file. Python copies the
            // range into its file-backed Body before this synchronous call ends.
            res = Self.dict(from: call("send_fields_file", kwargs: [
                "fd": Int(fieldsDescriptor),
                "offset": fieldsOffset,
                "length": fieldsLength,
                "dest_hash_hex": destHashHex,
                "content": content,
                "method": method,
                "replay": replay,
                "failure_fallback_method": failureFallbackMethod ?? "",
                "expected_source_identity_hash_hex": sourceIdentityHashHex ?? "",
            ]))
        } else {
            res = Self.dict(from: call("send_opportunistic", kwargs: [
                "dest_hash_hex": destHashHex,
                "content": content,
                "method": method,
                "fields_hex": fieldsHex,
                "replay": replay,
                "failure_fallback_method": failureFallbackMethod ?? "",
                "expected_source_identity_hash_hex": sourceIdentityHashHex ?? "",
            ]))
        }
        // Python validates the expected source identity inside its send lock,
        // immediately before selecting the local destination, so a stop/restart
        // identity switch between admission and dispatch refuses here instead
        // of transmitting through the new identity. A live inline send refused
        // this way is durably admitted by the engine and reported queued; the
        // proxy sees a successful response and does not wake replay, so the
        // engine re-arms the retry worker itself. Replay entries are already
        // durable, so they are refused without re-appending (the replay
        // closure retries and keeps the entry queued). File-backed live sends
        // fall through to the dispatcher, which returns an error so the proxy
        // durably enqueues the staged send and wakes replay.
        if fieldsDescriptor == nil, !replay,
           res?["ok"] as? Bool == false, res?["reason"] as? String == "identity-mismatch" {
            let entry = OutboxEntry(
                destHashHex: destHashHex, content: content, method: method,
                fieldsData: fieldsHex.isEmpty ? nil : Self.data(fromHex: fieldsHex),
                messageHashHex: nil, sendId: sendId,
                createdAt: Date().timeIntervalSince1970,
                failureFallbackMethod: failureFallbackMethod,
                sourceIdentityHashHex: sourceIdentityHashHex)
            guard fieldsHex.isEmpty || Self.data(fromHex: fieldsHex) != nil,
                  outboxReplay.queue.append(entry) else {
                ExtensionDiagLog.log("[NE-PY-RNS] lxmfSend WARNING: identity mismatch and durable admission failed (sendId=\(sendId ?? "nil"))")
                return res
            }
            ExtensionDiagLog.log("[NE-PY-RNS] lxmfSend: identity mismatch - durably queued (sendId=\(sendId ?? "nil"))")
            armReplayRetry()
            return ["ok": true, "queued": true, "message_hash": ""]
        }
        // Log every send outcome (success AND the failure reason) so the send
        // path is observable in ext-diag.log. Previously only dedup-skip and a
        // persist-warning were logged, so a plain send or a "requesting-path" /
        // "not-started" failure left zero trace and was indistinguishable from
        // "never called".
        if let res {
            let reason = res["reason"] as? String ?? (res["ok"] as? Bool == true ? "sent" : "unknown")
            let ok = res["ok"] as? Bool ?? false
            ExtensionDiagLog.log("[NE-PY-RNS] lxmfSend dest=\(String(destHashHex.prefix(8))) method=\(method) sendId=\(sendId ?? "nil") ok=\(ok) reason=\(reason)")
        } else {
            ExtensionDiagLog.log("[NE-PY-RNS] lxmfSend dest=\(String(destHashHex.prefix(8))) method=\(method) sendId=\(sendId ?? "nil") ok=false reason=python-returned-nil")
        }
        if let sendId, let result = res, result["ok"] as? Bool == true {
            // P1 #5: a send that committed but whose id could NOT be persisted
            // degrades the lost-reply double-send guard - the next drain/restart
            // would find no saved id and re-send this message. We do NOT flip the
            // send result to failure (the message actually went out; reporting
            // failure would make the app re-enqueue it and double-send, which is
            // strictly worse). Instead we surface it: mark the result so the send
            // path / operators can see the guard is degraded, and log loudly.
            let persisted = outboxReplay.markSent(sendId, sourceIdentityHashHex: sourceIdentityHashHex)
            if !persisted {
                ExtensionDiagLog.log("[NE-PY-RNS] lxmfSend WARNING: sendId committed but NOT persisted to the sent-id store - lost-reply double-send guard is degraded for this send (id=\(sendId))")
                var updatedResult = result
                updatedResult["id_persisted"] = false
                res = updatedResult
            }
        }
        return res
    }

    /// Decode the hex `fieldsHex` staged for a live send back to bytes for
    /// durable admission. Returns nil on malformed hex (the caller then
    /// refuses the admission rather than dropping the send).
    private static func data(fromHex hex: String) -> Data? {
        guard hex.count % 2 == 0 else { return nil }
        var out = Data(capacity: hex.count / 2)
        var index = hex.startIndex
        while index < hex.endIndex {
            let next = hex.index(index, offsetBy: 2)
            guard let byte = UInt8(hex[index..<next], radix: 16) else { return nil }
            out.append(byte)
            index = next
        }
        return out
    }

    private static func removeReplayStagedFile(_ value: Any?) {
        guard let staged = value as? [String: Any],
              let fileName = staged["fileName"] as? String,
              let offset = (staged["offset"] as? NSNumber)?.uint64Value,
              let length = (staged["length"] as? NSNumber)?.uint64Value,
              let reference = try? StagedFileReference(
                fileName: fileName, offset: offset, length: length
              ), let url = AppGroupPaths.stagedFileURL(
                reference, containerURL: AppGroupPaths.containerURL()
              ) else {
            return
        }
        try? FileManager.default.removeItem(at: url)
    }

    /// Fail-closed identity gate for replay dispatch. A replay may dispatch
    /// only when the running identity is known and, for owned entries, matches
    /// the entry's source identity. Unowned (legacy) entries are stamped with
    /// the running identity before the streaming pass, so a nil source with a
    /// known running identity may dispatch; an unknown running identity holds
    /// every entry, owned or not.
    static func isReplayHeld(sourceIdentityHashHex: String?, currentSourceIdentityHashHex: String?) -> Bool {
        guard let current = currentSourceIdentityHashHex else { return true }
        guard let source = sourceIdentityHashHex else { return false }
        return source != current
    }

    /// Replay any durable outbox entries through the (deduped) send path. Called
    /// at the end of `start()` and whenever the app wakes a healthy node after
    /// durable admission (P1 #3: stranded sends). Each entry is sent with its
    /// stable `sendId`; the dedup
    /// check means a send already recorded (from a live attempt whose reply was
    /// lost) is NOT re-sent, so replay is idempotent. A nil-id entry (pre-migration)
    /// is always sent.
    /// Re-fetch the running identity when the cache is empty (e.g. `localInfo()`
    /// failed during `start()`). Fail-closed: a failed refresh leaves the cache
    /// nil, so replay stays held rather than dispatching under an unknown
    /// identity.
    private func refreshSourceIdentity() {
        // Serialize with start()/stop() (both hold lifecycleLock): a lookup
        // started under the previous identity must never overwrite the cache
        // after a restart has saved the new identity.
        lifecycleLock.lock()
        defer { lifecycleLock.unlock() }
        guard currentSourceIdentityHashHex == nil else { return }
        if let info = localInfo(),
           let obj = Self.dict(from: info),
           let hash = obj["identity_hash"] as? String, !hash.isEmpty {
            currentSourceIdentityHashHex = hash
        }
    }

    func replayOutbox() -> Bool {
        replayLock.lock()
        defer { replayLock.unlock() }
        guard !Task.isCancelled else { return false }
        let outboxReplay: OutboxReplayCoordinator
        do {
            outboxReplay = try self.outboxReplay.get()
        } catch {
            ExtensionDiagLog.log("[NE-PY-RNS] durable outbox initialization failed; retaining queue")
            return true
        }
        // Retry the identity lookup before gating: a transient `localInfo()`
        // failure at `start()` must not strand the queue behind `.held`
        // forever, since `.held` stops the retry worker. An unknown running
        // identity is transient, so keep the retry worker alive even when the
        // outbox is empty: a later durable admission (engine-side or proxy
        // wake-up) is then picked up without a restart.
        refreshSourceIdentity()
        if currentSourceIdentityHashHex == nil { return true }
        if let current = currentSourceIdentityHashHex {
            _ = outboxReplay.stampUnowned(sourceIdentityHashHex: current)
        }
        // Record only staged file names while streaming, never the queue
        // itself: a large deferred backlog must not be materialized into
        // `Data` just to learn which staged files are still referenced.
        // References go to a disk-backed store, so neither the reference set
        // nor the staging directory listing is ever materialized in memory.
        // Any incomplete scan (header failure, undecodable frame, appends
        // after the snapshot, or a failed reference record) disables cleanup
        // entirely.
        var referenceScanComplete = true
        let referenceStore: StagedReferenceStore?
        do {
            referenceStore = try StagedReferenceStore(containerURL: AppGroupPaths.containerURL())
        } catch {
            referenceStore = nil
            referenceScanComplete = false
        }
        defer { referenceStore?.remove() }
        func recordReference(_ fileName: String) {
            if let referenceStore, !referenceStore.record(fileName) {
                referenceScanComplete = false
            }
        }
        do {
            let result = try outboxReplay.queue.replay(large: { frame in
                // Cancellation before the header is read leaves this frame's
                // staged file unrecorded; mark the scan incomplete so cleanup
                // cannot delete a still-queued entry's fields.
                guard !Task.isCancelled else {
                    referenceScanComplete = false
                    return .retry
                }
                var args: [String: Any] = [
                    "fd": Int(frame.descriptor), "offset": frame.offset, "length": frame.length
                ]
                guard let header = Self.dict(from: call("outbox_header", kwargs: args)) else {
                    referenceScanComplete = false
                    return .retry
                }
                if header["unreadable"] as? Bool == true {
                    referenceScanComplete = false
                    return .unreadable
                }
                if let staged = header["staged_file"] as? [String: Any],
                   let fileName = staged["fileName"] as? String {
                    recordReference(fileName)
                }
                let source = header["source_identity_hash_hex"] as? String
                if Self.isReplayHeld(sourceIdentityHashHex: source, currentSourceIdentityHashHex: self.currentSourceIdentityHashHex) {
                    return .held
                }
                let id = header["send_id"] as? String
                if let id, outboxReplay.sentIds.contains(id, sourceIdentityHashHex: source) {
                    Self.removeReplayStagedFile(header["staged_file"])
                    return .confirmed
                }
                if let stagingDirectory = AppGroupPaths.stagedFieldsDirectoryURL(
                    containerURL: AppGroupPaths.containerURL()
                ) {
                    args["staging_dir"] = stagingDirectory.path
                }
                // Re-validate the entry's source identity inside Python's
                // send lock at dispatch time: the Swift gate above can race
                // a stop/restart, but Python's check is atomic with the
                // local-destination selection.
                args["expected_source_identity_hash_hex"] = source ?? ""
                guard let result = Self.dict(from: call("send_outbox_frame", kwargs: args)) else { return .retry }
                if result["unreadable"] as? Bool == true { return .unreadable }
                guard result["ok"] as? Bool == true else { return .retry }
                let confirmed = outboxReplay.markSent(id, sourceIdentityHashHex: source)
                if confirmed {
                    Self.removeReplayStagedFile(result["staged_file"])
                }
                return confirmed ? .confirmed : .retry
            }, onStagedFile: { recordReference($0) },
               onIncompleteScan: { referenceScanComplete = false },
               confirm: { entry in
                if let fileName = entry.stagedFile?.fileName {
                    recordReference(fileName)
                }
                guard !Task.isCancelled else { return .retry }
                if Self.isReplayHeld(sourceIdentityHashHex: entry.sourceIdentityHashHex, currentSourceIdentityHashHex: self.currentSourceIdentityHashHex) {
                    return .held
                }
                if let id = entry.sendId,
                   outboxReplay.sentIds.contains(id, sourceIdentityHashHex: entry.sourceIdentityHashHex) {
                    return .confirmed
                }
                let result = lxmfSend(
                    destHashHex: entry.destHashHex, content: entry.content, method: entry.method,
                    fieldsHex: entry.fieldsData.map(OutboxEntry.hex) ?? "",
                    sendId: entry.sendId, failureFallbackMethod: entry.failureFallbackMethod,
                    replay: true, sourceIdentityHashHex: entry.sourceIdentityHashHex
                )
                guard result?["ok"] as? Bool == true else { return .retry }
                return result?["id_persisted"] as? Bool != false ? .confirmed : .retry
            })
            // Reclaim staged files orphaned by failed admission, but only
            // when the streaming pass saw every entry: a partial reference
            // set could delete files still pending in the queue.
            if referenceScanComplete, let referenceStore {
                AppGroupPaths.cleanupStaleStagedFields(
                    containerURL: AppGroupPaths.containerURL(),
                    referenceStore: referenceStore
                )
            }
            return result
        } catch {
            ExtensionDiagLog.log("[NE-PY-RNS] outbox replay I/O failed; retaining queue")
            return true
        }
    }

    /// One-shot NomadNet page fetch over an RNS Link (proxied IPC path).
    ///
    /// Marshals into `rns_bridge.nomadnet_fetch_op`, which runs the synchronous
    /// fetch and base64-encodes the `data` bytes (the `callBridge` reply is a
    /// `json.dumps` of the Python return, which can't carry raw bytes). Returns
    /// the parsed Python result dict `{ok, status, data_b64, content_type}`, or
    /// nil on a bridge-level failure. `formFields` nil = plain GET (the op
    /// defaults to `None`). This call blocks up to ~2·timeout inside Python, but
    /// runs on a detached `Task` in `dispatchPython` (not the tunnel thread), so
    /// it does not stall the NE's packet path.
    func nomadnetFetch(destHashHex: String, path: String, timeout: Double, formFields: [String: String]?) -> [String: Any]? {
        var kwargs: [String: Any] = [
            "dest_hash_hex": destHashHex,
            "path": path,
            "timeout": timeout,
        ]
        if let formFields, !formFields.isEmpty {
            kwargs["form_fields"] = formFields
        }
        return Self.dict(from: call("nomadnet_fetch_op", kwargs: kwargs))
    }

    // MARK: - LXST telephony link ops
    //
    // The NE Python RNS owns the live RNS.Link for voice. These mirror the
    // existing `rns_bridge.open_link` / `link_send` / `link_identify` /
    // `link_teardown` functions. Inbound frames + the identify / close events
    // ride the `drainEvents` queue (the `link_*` events), so the app only
    // marshals the four request ops across the seam. `openLink` blocks up to
    // ~10s (the Python bounded path request) but runs on a detached `Task` in
    // `dispatchPython`, so it does not stall the NE's packet path.

    /// `rns_bridge.open_link(dest_hash_hex, aspect, identity_public_key_hex)`
    /// → `{ok, link_id, reason}`. The forward path is the exact shape the app's
    /// `openLink` proxy decodes.
    func openLink(destHashHex: String, aspect: String, identityPublicKeyHex: String) -> [String: Any]? {
        Self.dict(from: call("open_link", kwargs: [
            "dest_hash_hex": destHashHex,
            "aspect": aspect,
            "identity_public_key_hex": identityPublicKeyHex,
        ]))
    }

    /// `rns_bridge.link_send(link_id, data_hex)` → `{ok, reason}`.
    func linkSend(linkId: Int, dataHex: String) -> [String: Any]? {
        Self.dict(from: call("link_send", kwargs: [
            "link_id": linkId,
            "data_hex": dataHex,
        ]))
    }

    /// `rns_bridge.link_identify(link_id)` → `{ok, reason}`.
    func linkIdentify(linkId: Int) -> [String: Any]? {
        Self.dict(from: call("link_identify", kwargs: ["link_id": linkId]))
    }

    /// `rns_bridge.link_teardown(link_id)` → `{ok, reason}`.
    func linkTeardown(linkId: Int) -> [String: Any]? {
        Self.dict(from: call("link_teardown", kwargs: ["link_id": linkId]))
    }

    // MARK: - Ops

    /// Call a `rns_bridge` op that returns a JSON dict, forwarding the raw JSON.
    /// Returns the Python result JSON string, or nil on a bridge-level failure.
    func call(_ fn: String, kwargs: [String: Any]) -> String? {
        guard PythonNodeRuntime.shared.state == .running else {
            #if DEBUG
            ExtensionDiagLog.log("[NE-PY-RNS] \(fn): state is \(PythonNodeRuntime.shared.state), not .running")
            #endif
            return nil
        }
        guard let payload = Self.payload(kwargs: kwargs) else {
            #if DEBUG
            ExtensionDiagLog.log("[NE-PY-RNS] \(fn): payload construction returned nil")
            #endif
            return nil
        }
        guard let out = PythonNodeRuntime.shared.callBridge(fn, payload: payload) else {
            #if DEBUG
            ExtensionDiagLog.log("[NE-PY-RNS] \(fn): callBridge returned nil")
            #endif
            return nil
        }
        guard let (ok, result, error) = Self.parse(out) else {
            #if DEBUG
            ExtensionDiagLog.log("[NE-PY-RNS] \(fn): unparseable reply: \(out.prefix(200))")
            #endif
            return nil
        }
        if !ok {
            #if DEBUG
            ExtensionDiagLog.log("[NE-PY-RNS] \(fn) failed: \(Self.shortError(error))")
            #endif
            return nil
        }
        return result
    }

    /// Collapse a Python error (which may be a full `EXC at exec: ...` traceback
    /// containing on-device container source paths) into a short, path-free failure
    /// description for the debug log. The ext-diag.log contract forbids device
    /// container paths, so a traceback is reduced to its final exception line (the
    /// type + message - container paths live only in the `File "..."` frames above
    /// it), and anything else is truncated. (P1 #7: the previous debug branch
    /// logged the raw `format_exc()` including Python source paths.)
    static func shortError(_ error: String?) -> String {
        guard let error, !error.isEmpty else { return "(no error)" }
        let lines = error.split(separator: "\n").map(String.init)
        if let last = lines.last(where: { !$0.isEmpty }) {
            return String(last.trimmingCharacters(in: .whitespaces).prefix(200))
        }
        return String(error.prefix(200))
    }

    /// Fire-and-forget call into a named rns_bridge function (BLE event
    /// delivery). The caller (NEBLECABIBridge) only needs the side effect
    /// (the driver's callback slot firing); the return value is ignored. Logs
    /// failures so a missing slot or a Python-side raise is visible in
    /// ext-diag without tearing down the forwarder.
    func invoke(_ fn: String, kwargs: [String: Any]) {
        guard PythonNodeRuntime.shared.state == .running else {
            ExtensionDiagLog.log("[NE-PY-RNS] \(fn): python not running, dropping")
            return
        }
        guard let payload = Self.payload(kwargs: kwargs),
              let out = PythonNodeRuntime.shared.callBridge(fn, payload: payload) else {
            ExtensionDiagLog.log("[NE-PY-RNS] \(fn): callBridge returned nil")
            return
        }
        guard let (ok, _, error) = Self.parse(out) else {
            ExtensionDiagLog.log("[NE-PY-RNS] \(fn): unparseable reply")
            return
        }
        if !ok {
            ExtensionDiagLog.log("[NE-PY-RNS] \(fn) raised: \(Self.shortError(error))")
        }
    }

    // MARK: - Shared config dir (NE-side)

    /// The App-Group-shared RNS config dir for the app's current identity.
    /// The app writes `<dir>/config` (+ `identity.bin`) here; the NE reads it.
    /// Returns a tmp fallback when the App-Group container is unavailable
    /// (unsigned build) so `start` degrades instead of crashing.
    static func sharedConfigDir() -> String {
        // Resolve the identity hash from the shared keychain blob so we key the
        // dir the same way the app does (python-<rawIdentityHashHex>). We compute
        // the RNS identity hash in Python (RNS.Identity.from_bytes(...).hash) to
        // avoid importing RNSAPI - but that requires a Python call. Cheaper: the
        // app also persists the raw hex it used, under App-Group defaults.
        if let hex = UserDefaults(suiteName: appGroupIdentifier)?
            .string(forKey: "rnsConfigIdentityHashHex"), !hex.isEmpty {
            if let url = AppGroupPaths.rnsConfigDirectoryURL(identityHashHex: hex) {
                return url.path
            }
        }
        // Fallback: a shared, identity-agnostic dir the app also writes when it
        // can't key per-identity. (Rare - only when the hex default is absent.)
        if let container = AppGroupPaths.containerURL() {
            let dir = container.appendingPathComponent("Columba", isDirectory: true)
                .appendingPathComponent("python-current", isDirectory: true)
            try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
            return dir.path
        }
        // No App-Group container at all (unsigned): tmp fallback.
        return NSTemporaryDirectory()
    }

    // MARK: - JSON helpers

    /// Wrap raw bytes as the `{"__b64__": ...}` marker the Python `_dec` decodes
    /// back to `bytes`.
    private static func b64Wrapper(_ data: Data) -> [String: String] {
        ["__b64__": data.base64EncodedString()]
    }

    /// Decode the hex `fieldsHex` staged for a live send back to bytes for
    /// durable admission. Returns nil on malformed hex (the caller then
    /// admits the entry without fields rather than dropping the send).
    private static func data(fromHex hex: String) -> Data? {
        guard hex.count % 2 == 0 else { return nil }
        var out = Data(capacity: hex.count / 2)
        var index = hex.startIndex
        while index < hex.endIndex {
            let next = hex.index(index, offsetBy: 2)
            guard let byte = UInt8(hex[index..<next], radix: 16) else { return nil }
            out.append(byte)
            index = next
        }
        return out
    }

    /// Build the `{"args":[], "kwargs":{...}}` payload JSON for `callBridge`.
    private static func payload(args: [Any] = [], kwargs: [String: Any]) -> String? {
        let obj: [String: Any] = ["args": args, "kwargs": kwargs]
        guard let data = try? JSONSerialization.data(withJSONObject: obj),
              let s = String(data: data, encoding: .utf8) else { return nil }
        return s
    }

    /// Parse the `{"ok":.., "result"|"error":..}` reply. `result` is itself a
    /// JSON string (the op's JSON-serializable return).
    private static func parse(_ out: String) -> (ok: Bool, result: String?, error: String?)? {
        guard let data = out.data(using: .utf8),
              let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else {
            return nil
        }
        let ok = obj["ok"] as? Bool ?? false
        return (ok, obj["result"] as? String, obj["error"] as? String)
    }

    /// Parse a `call` result (the op's JSON-serializable return) into a dict, or
    /// nil when it isn't a JSON object (or the call returned nil).
    private static func dict(from result: String?) -> [String: Any]? {
        guard let result,
              let data = result.data(using: .utf8),
              let obj = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] else {
            return nil
        }
        return obj
    }
}
