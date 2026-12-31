#if os(iOS)
//
//  NodeInboundReplay.swift
//  Shared-store replay for either Python node host.
//
//  This driver closes the gap app-side: on each
//  Darwin ping (and on start, to catch up on anything delivered while suspended)
//  it scans the shared store for inbound messages it hasn't processed yet and
//  replays each through the SAME `IncomingMessageHandler.handleInbound` — one
//  code path, every field, uniformly. The base message is already persisted (the
//  NE did it), so `handleInbound` only runs the side channels; user notifications
//  are suppressed because the node host already posted them.
//
//  ── Exactly-once, correctly (the shared-store counterpart of "the in-process delegate
//     fires once per message", made explicit because delivery crosses the
//     suspendable NE↔app boundary) ──
//    • The scan starts from watermark 0, so messages the NE persisted BEFORE this
//      service started (or before the update shipped) are caught up, not dropped.
//    • It pages incoming IDs across all conversations in timestamp order, so
//      a burst larger than one page isn't skipped.
//    • The checkpoint is by OUTCOME: `handleInbound` reports whether its required
//      DB writes succeeded, and a message is only advanced-past on success. A
//      transient failure keeps the message in a durable retry set (fetched by hash
//      next drain, independent of the watermark) so it's neither lost (the
//      watermark would skip it) nor head-of-line-blocking (the watermark still
//      advances past it). Reaction controls are additionally idempotent: their
//      message hash is persisted in the target's reactions_json in the same UPDATE
//      as the toggle, so a crash before control-row deletion cannot undo a reaction.
//    • The watermark, boundary-dedup set, and retry set are persisted as ONE
//      atomic `Checkpoint` blob under a single per-identity key, so a stop between
//      writes can't leave a mixed state (advance the watermark past a failure not
//      yet recorded for retry, or replay a reaction whose boundary hash wasn't
//      saved). Per-identity, so an identity switch can't inherit another identity's
//      checkpoint.
//

import Foundation
import RNSAPI
import os.log

@available(iOS 17.0, *)
@MainActor
public final class NodeInboundReplay {

    private let repository: MessageRepository
    private let process: @MainActor (RNSAPI.LXMessage) async -> Bool
    private let observer = NotificationObserver()
    private let logger = Logger(subsystem: "network.columba.Columba", category: "NodeInboundReplay")

    /// Stable per-identity discriminator (the identity's GRDB path) so checkpoints
    /// don't leak across an identity switch.
    private let scope: String

    /// Max messages processed per drain pass. Bounds work + keeps the first-run
    /// catch-up (watermark 0 → the whole existing inbox) responsive; a remainder
    /// triggers an immediate follow-up pass via `rescanRequested`.
    private static let batchCap = 200
    /// Only messages whose SENDER timestamp (`timestamp`, not local receipt —
    /// the store exposes no created_at on `LXMessage`) is fresher than this are
    /// echoed to diag.log as `[RNS] inbound` (live-arrival parity with the
    /// legacy in-process path; a first-run catch-up replay of the historical
    /// store must not reflood the log with months-old rows). Consequence: a
    /// late-propagated message sent minutes ago is not echoed — acceptable,
    /// the line is a live-arrival observability echo, not a delivery proof.
    private static let liveInboundLogWindow: TimeInterval = 120

    private var draining = false
    private var rescanRequested = false
    private var catchUpWaiters: [CheckedContinuation<Void, Never>] = []

    /// One atomically-persisted checkpoint per identity: the timestamp watermark
    /// (only inbound at/after it are scan candidates), the boundary-dedup set
    /// (SUCCESSFUL hashes sharing the exact watermark timestamp, so we don't
    /// re-touch them every ping), and the retry set (hashes whose required field
    /// processing failed — retried by hash each drain, independent of the
    /// watermark; NOT capped, since an entry below the watermark is reachable ONLY
    /// here and dropping it would permanently lose its update — it stays tiny in
    /// practice, bounded by the inbox, growing only under sustained write failure
    /// where UserDefaults writes fail too).
    private struct Checkpoint: Codable {
        var watermark: Double = 0
        var boundary: [String] = []
        var failed: [String] = []
    }

    private var checkpointKey: String { "modelb_inbound_checkpoint_\(scope)" }

    private func loadCheckpoint() -> Checkpoint {
        guard let data = SharedDefaults.suite.data(forKey: checkpointKey),
              let cp = try? JSONDecoder().decode(Checkpoint.self, from: data) else {
            return Checkpoint()
        }
        return cp
    }

    /// Single write → the whole checkpoint moves atomically (UserDefaults updates
    /// one key's value as a unit), so no partial-state window.
    private func saveCheckpoint(_ cp: Checkpoint) {
        if let data = try? JSONEncoder().encode(cp) {
            SharedDefaults.suite.set(data, forKey: checkpointKey)
            #if DEBUG
            if let directory = AppGroupPaths.startupMemoryTestDirectory {
                try? data.write(
                    to: directory.appendingPathComponent("inbound-replay-checkpoint.json"),
                    options: .atomic
                )
            }
            #endif
        }
    }

    public convenience init(repository: MessageRepository, handler: IncomingMessageHandler, identityScope: String) {
        // The node host has already posted the notification.
        handler.suppressUserNotifications = true
        self.init(repository: repository, identityScope: identityScope) { message in
            await handler.handleInbound(message).value
        }
    }

    init(repository: MessageRepository, identityScope: String,
         process: @escaping @MainActor (RNSAPI.LXMessage) async -> Bool) {
        self.repository = repository
        self.process = process
        self.scope = identityScope.isEmpty ? "default" : identityScope
    }

    /// Subscribe to the NE's Darwin "new message" ping and do an initial catch-up
    /// pass (for anything delivered while the app was suspended / before start).
    public func start() {
        observer.onNewMessage { [weak self] in
            // Callback may fire off the main thread — hop on.
            Task { @MainActor in self?.requestDrain() }
        }
        requestDrain()
    }

    /// Coalesce bursts of pings into at most one in-flight drain plus one trailing
    /// rescan, so a flurry of arrivals doesn't spawn overlapping scans.
    private func requestDrain() {
        if draining { rescanRequested = true; return }
        draining = true
        Task { @MainActor in await self.drain() }
    }

    /// Wait until the common field-processing path has caught up with the store.
    public func catchUp() async {
        if draining {
            rescanRequested = true
            await withCheckedContinuation { catchUpWaiters.append($0) }
        } else {
            draining = true
            await drain()
        }
    }

    private func drain() async {
        defer {
            draining = false
            let waiters = catchUpWaiters
            catchUpWaiters.removeAll()
            for waiter in waiters { waiter.resume() }
        }
        // Freeze the ordered retry list for this drain. A failure remains in
        // the checkpoint but cannot consume another page until the next drain.
        var checkpoint = loadCheckpoint()
        let ids = Set(checkpoint.failed).compactMap { Data(hexString: $0) }
        do {
            checkpoint.failed = try await repository.orderedReplayRetries(ids).map(Self.hex)
        } catch {
            logger.error("Inbound retry scan failed: \(error.localizedDescription, privacy: .public)")
            return
        }
        var remaining = checkpoint.failed[...]
        repeat {
            rescanRequested = false
            await drainOnce(checkpoint: &checkpoint, remaining: &remaining)
        } while rescanRequested
    }

    private func drainOnce(checkpoint: inout Checkpoint, remaining: inout ArraySlice<String>) async {
        // Watermark 0 on first run → full catch-up of everything the NE already
        // persisted (NOT "now", which would drop pending messages). The end state
        // is each peer's latest pin + all reactions/replies applied.
        let watermark = checkpoint.watermark
        let boundary = Set(checkpoint.boundary)
        var failed = Set(checkpoint.failed)

        let retries = remaining.prefix(Self.batchCap)
        let room = Self.batchCap - retries.count
        let fresh: [Data]
        do {
            let excluded = Set(boundary.union(failed).compactMap { Data(hexString: $0) })
            fresh = try await repository.replayIDs(since: watermark, excluding: excluded, limit: room + 1)
        } catch {
            logger.error("Inbound replay scan failed: \(error.localizedDescription, privacy: .public)")
            return
        }
        remaining = remaining.dropFirst(retries.count)
        let batch = Array(retries) + fresh.prefix(room).map(Self.hex)
        var maxTS = watermark
        var succeededAtMax: Set<String> = []
        for hex in batch {
            // Fetch and decode only this row. Never retain a page of decoded
            // attachments while waiting for a side effect to finish.
            let m: RNSAPI.LXMessage
            do {
                guard let id = Data(hexString: hex),
                      let message = try await repository.getMessage(id: id), message.incoming else {
                    failed.remove(hex)
                    continue
                }
                m = message
            } catch {
                failed.insert(hex)
                continue
            }
            // NO-PII: envelope/metadata only (prefixed hashes, byte counts,
            // numeric radio metrics) — same contract as AppServices' legacy
            // `[RNS] inbound` line, which the durable host path never reaches
            // because inbound is persisted straight into the store here.
            if Date().timeIntervalSince1970 - m.timestamp < Self.liveInboundLogWindow {
                let rssiText = m.rssi.map { String(Int($0)) } ?? "-"
                let snrText = m.snr.map { String(Int($0)) } ?? "-"
                DiagLog.log("[RNS] inbound source=\(Self.hex(m.sourceHash).prefix(8)) message=\(Self.hex(m.hash).prefix(8)) len=\(m.content.count) field_count=\(m.fields?.count ?? 0) rssi=\(rssiText) snr=\(snrText)")
            }
            // AWAIT completion, and checkpoint by OUTCOME: on success the message is
            // done; on failure (a transient required-write error) keep it in `failed`
            // to retry, but still let the watermark advance past it so it never
            // head-of-line-blocks newer messages.
            let ok = await process(m)
            if ok {
                failed.remove(hex)
            } else {
                failed.insert(hex)
            }
            if !retries.contains(hex), m.timestamp > maxTS { maxTS = m.timestamp; succeededAtMax.removeAll() }
            if m.timestamp == maxTS, ok { succeededAtMax.insert(hex) }
        }

        // Boundary dedups only SUCCESSFUL messages sharing the new watermark ts (a
        // failure at the boundary must stay retryable via `failed`, not deduped).
        var newBoundary = succeededAtMax
        if maxTS == watermark { newBoundary.formUnion(boundary) }

        // One atomic write of watermark + boundary + failed together.
        checkpoint = Checkpoint(watermark: maxTS, boundary: Array(newBoundary), failed: Array(failed))
        saveCheckpoint(checkpoint)

        let hasMore = fresh.count > room || !remaining.isEmpty
        logger.info("Model B replay: processed \(batch.count, privacy: .public) inbound message(s); \(failed.count, privacy: .public) pending retry\(hasMore ? " (more queued)" : "")")

        if hasMore { rescanRequested = true }
    }

    private static func hex(_ data: Data) -> String {
        data.map { String(format: "%02x", $0) }.joined()
    }
}
#endif
