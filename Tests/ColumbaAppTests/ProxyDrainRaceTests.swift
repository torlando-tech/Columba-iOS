import XCTest
import Foundation
import CoreFoundation
import Darwin
import RNSAPI
@testable import ColumbaApp

/// A running-node test double at the IPC boundary. Replay still uses the real
/// durable `OutboxQueue` streaming/confirmation path; only Python RNS sending is
/// replaced so the test can observe the exact admitted entry.
private final class HealthyOutboxNode: @unchecked Sendable {
    private let queue: OutboxQueue
    private let lock = NSLock()
    private var starts = 0
    private var replayed: [OutboxEntry] = []
    private var liveSendId: String?
    private var liveFallback: String?
    private var liveStagedLength: UInt64 = 0
    private var replayExpectation: XCTestExpectation?

    init(queue: OutboxQueue) {
        self.queue = queue
    }

    func start() {
        lock.lock(); starts += 1; lock.unlock()
        _ = replay()
    }

    func expectReplay(_ expectation: XCTestExpectation) {
        lock.lock(); replayExpectation = expectation; lock.unlock()
    }

    func handle(_ request: ProxyRequest) -> ProxyResponse {
        switch request {
        case .start:
            start()
            return .unsupported
        case .lxmfSendStaged(_, _, _, let stagedFile, let sendId, let fallback, _):
            lock.lock()
            liveStagedLength = stagedFile.length
            liveSendId = sendId
            liveFallback = fallback
            lock.unlock()
            return .error("fields-too-large")
        case .wakeOutboxReplay:
            _ = replay()
            return .ok(nil)
        default:
            return .unsupported
        }
    }

    private func replay() -> Bool {
        do {
            return try queue.replay(large: { frame in
                var data = Data(count: frame.length)
                let count = data.withUnsafeMutableBytes { buffer in
                    Darwin.pread(frame.descriptor, buffer.baseAddress, frame.length, off_t(frame.offset))
                }
                guard count == frame.length,
                      let entry = try? JSONDecoder().decode(OutboxEntry.self, from: data) else {
                    return .retry
                }
                record(entry)
                return .confirmed
            }, confirm: { entry in
                record(entry)
                return .confirmed
            })
        } catch {
            return true
        }
    }

    private func record(_ entry: OutboxEntry) {
        lock.lock()
        replayed.append(entry)
        let expectation = replayExpectation
        lock.unlock()
        expectation?.fulfill()
    }

    func snapshot() -> (starts: Int, replayed: [OutboxEntry], sendId: String?, fallback: String?, stagedLength: UInt64) {
        lock.lock(); defer { lock.unlock() }
        return (starts, replayed, liveSendId, liveFallback, liveStagedLength)
    }
}

/// P2 #1 (ne-python-architecture-review): event-drain shutdown race.
///
/// `ProxyRnsBackend.requestDrain` spawns an UNTRACKED `Task` that calls
/// `drainNow()`, which `await`s the `.drainEvents` IPC round-trip and then
/// mutates `lastSeenAnnounce` + yields events. If a `stop()` lands while that
/// IPC is in flight, the suspended worker resumes after the stop and:
///   1. writes `lastSeenAnnounce` for a node that is stopped (state resurrected),
///   2. yields events onto the stream for a stopped node,
///   3. a later `start()` can then run a concurrent second drain.
///
/// The fix invalidates the drain by generation across the IPC await (a `stop()`
/// bumps `startGeneration`), so a stale drain discards its payload instead of
/// yielding, and serializes the `lastSeenAnnounce` access.
///
/// These tests drive the REAL `ProxyRnsBackend` through its injectable `send`
/// transport: the stub suspends the `.drainEvents` reply so the test can interleave
/// a `stop()` while the drain is suspended, then release the held reply. The
/// public `events` stream is the observation surface.

final class ProxyDrainRaceTests: XCTestCase {

    private func makeBackend(
        send: @escaping @Sendable (Data) async -> Data?,
        outboxQueue: OutboxQueue? = nil,
        sourceIdentityHashHexProvider: @escaping @Sendable () -> String? = { nil }
    ) -> ProxyRnsBackend {
        let queue = outboxQueue ?? OutboxQueue(
            fileURL: FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        )
        return ProxyRnsBackend(send: send, outboxQueue: queue, sourceIdentityHashHexProvider: sourceIdentityHashHexProvider)
    }

    // MARK: - IPC reply latch (control the drainEvents reply from the test)

    /// Lets the test (a) know the drain worker has reached the `.drainEvents`
    /// await, and (b) resolve the held reply at a controlled moment. The same
    /// object is shared with the injected `send` closure.
    private final class DrainGate: @unchecked Sendable {
        private let lock = NSLock()
        private var entered = false
        private var exitReply: Data?
        private var exitCont: CheckedContinuation<Data?, Never>?
        private var exiting = false

        /// Called by the stub when a `.drainEvents` request arrives. Returns the
        /// reply the test eventually resolves, suspending until then.
        func request() async -> Data? {
            lock.lock()
            entered = true
            lock.unlock()
            return await withCheckedContinuation { (cont: CheckedContinuation<Data?, Never>) in
                lock.lock()
                if exiting, let reply = exitReply {
                    // Already resolved before the worker parked - resume now.
                    exitReply = nil
                    lock.unlock()
                    cont.resume(returning: reply)
                    return
                }
                exitCont = cont
                lock.unlock()
            }
        }

        /// True once the drain worker has hit the `.drainEvents` await (within the
        /// timeout). Polls so a missing drain fails the test instead of hanging.
        func waitEntered(timeout: TimeInterval) async -> Bool {
            let deadline = Date().addingTimeInterval(timeout)
            while Date() <= deadline {
                lock.lock()
                let e = entered
                lock.unlock()
                if e { return true }
                try? await Task.sleep(nanoseconds: 5_000_000)
            }
            lock.lock(); let e = entered; lock.unlock()
            return e
        }

        func resolve(_ reply: Data?) {
            lock.lock()
            exiting = true
            if let cont = exitCont {
                exitCont = nil
                lock.unlock()
                cont.resume(returning: reply)
            } else {
                exitReply = reply
                lock.unlock()
            }
        }
    }

    // MARK: - stub + payload builders

    private func stub(_ gate: DrainGate) -> @Sendable (Data) async -> Data? {
        return { wire in
            guard let req = try? ProxyIPC.decodeRequest(wire) else { return nil }
            switch req {
            case .start:
                let info = ProxyLocalInfo(identityHash: "11".padding(toLength: 64, withPad: "0", startingAt: 0),
                                          destinationHash: "22".padding(toLength: 64, withPad: "0", startingAt: 0))
                return ProxyIPC.encodeResponse(.ok(try? JSONEncoder().encode(info)))
            case .drainEvents:
                return await gate.request()
            default:
                return ProxyIPC.encodeResponse(.unsupported)
            }
        }
    }

    private func announcePayload() -> Data {
        let e = ProxyEvent(kind: "announce",
                           t: 1_700_000_000.0,
                           destHashHex: "ab".padding(toLength: 64, withPad: "0", startingAt: 0),
                           appDataHex: "00",
                           aspect: "",
                           publicKeysHex: "00",
                           interfaceName: "ble",
                           hops: 0)
        // The NE replies with a full ProxyResponse envelope (.ok carrying the
        // JSON [ProxyEvent] array); drainNow decodes the envelope then the array.
        return ProxyIPC.encodeResponse(.ok((try? JSONEncoder().encode([e])) ?? Data()))
    }

    private func isAnnounce(_ e: BackendEvent) -> Bool {
        if case .announce = e { return true }
        return false
    }

    private func startParams() -> StartParams {
        StartParams(configDir: "/tmp/drain-race", identityPath: "/tmp/drain-race/identity", displayName: "t")
    }

    private func waitForEvents(_ events: () -> [BackendEvent], atLeast n: Int, timeout: TimeInterval = 5) async -> Bool {
        let deadline = Date().addingTimeInterval(timeout)
        while Date() <= deadline {
            if events().count >= n { return true }
            try? await Task.sleep(nanoseconds: 5_000_000)
        }
        return events().count >= n
    }

    // MARK: - tests

    /// Positive control: with NO stop, a drained announce is yielded on the stream.
    /// Proves the pipeline works, so the stale-drain test's "no event" is meaningful.
    func testLiveDrainYieldsAnnounce() async throws {
        let gate = DrainGate()
        let backend = makeBackend(send: stub(gate))
        var events: [BackendEvent] = []
        let lock = NSLock()
        let consumer = Task {
            for await e in backend.events { lock.lock(); events.append(e); lock.unlock() }
        }
        gate.resolve(announcePayload())
        _ = try await backend.start(startParams())
        let got = await waitForEvents({ lock.lock(); let c = events; lock.unlock(); return c }, atLeast: 1)
        consumer.cancel()
        await backend.stop()
        XCTAssertTrue(got, "a live drain should yield the announce")
        XCTAssertTrue(events.contains(where: isAnnounce), "expected an announce event, got \(events)")
    }

    func testReleasingStartedFacadeRemovesDarwinObserver() async throws {
        var backend: ProxyRnsBackend? = makeBackend(send: { wire in
            guard let request = try? ProxyIPC.decodeRequest(wire) else { return nil }
            if case .start = request {
                return ProxyIPC.encodeResponse(.ok(try? JSONEncoder().encode(
                    ProxyLocalInfo(identityHash: "11", destinationHash: "22"))))
            }
            return ProxyIPC.encodeResponse(.ok(try? JSONEncoder().encode([ProxyEvent]())))
        })
        _ = try await backend?.start(startParams())
        weak var released = backend
        backend = nil
        let deadline = Date().addingTimeInterval(5)
        while released != nil && Date() < deadline {
            try await Task.sleep(nanoseconds: 5_000_000)
        }
        XCTAssertNil(released)
        // A dangling unretained registration would dereference the old facade.
        CFNotificationCenterPostNotification(CFNotificationCenterGetDarwinNotifyCenter(),
            CFNotificationName("network.columba.events" as CFString), nil, nil, true)
        try await Task.sleep(nanoseconds: 50_000_000)
    }

    /// THE regression: a drain suspended across the `.drainEvents` IPC, then a
    /// `stop()`, then the held reply released. A fixed backend must NOT yield the
    /// stale event (the node is stopped).
    func testStaleDrainDoesNotYieldAfterStop() async throws {
        let gate = DrainGate()
        let backend = makeBackend(send: stub(gate))
        var events: [BackendEvent] = []
        let lock = NSLock()
        let consumer = Task {
            for await e in backend.events { lock.lock(); events.append(e); lock.unlock() }
        }
        _ = try await backend.start(startParams())

        // Wait until the initial drain worker is suspended at the `.drainEvents` await.
        let reached = await gate.waitEntered(timeout: 5)
        XCTAssertTrue(reached, "the initial drain should have reached the drainEvents IPC await")

        // Stop the backend while the drain reply is still held in flight.
        await backend.stop()

        // Now release the held reply with an announce.
        gate.resolve(announcePayload())

        // Give any (buggy) stale drain time to (incorrectly) yield.
        try await Task.sleep(nanoseconds: 300_000_000)
        consumer.cancel()
        lock.lock(); let snapshot = events; lock.unlock()
        XCTAssertFalse(snapshot.contains(where: isAnnounce),
                       "a drain that resumed after stop() must not yield events (stale incarnation): \(snapshot)")
    }
}

extension ProxyDrainRaceTests {
    /// Catch-up must cross page boundaries without another Darwin notification.
    func testCatchUpContinuesAfterAckUntilEmpty() async throws {
        let finished = expectation(description: "all pages acknowledged and empty read reached")
        let lock = NSLock()
        var acknowledged: [Int] = []
        var reads = 0
        let backend = makeBackend(send: { wire in
            guard let request = try? ProxyIPC.decodeRequest(wire) else { return nil }
            switch request {
            case .start:
                return ProxyIPC.encodeResponse(.ok(try? JSONEncoder().encode(
                    ProxyLocalInfo(identityHash: "11", destinationHash: "22"))))
            case .drainEvents:
                lock.lock()
                reads += 1
                let page = reads
                let acks = acknowledged
                lock.unlock()
                if page <= 2 {
                    XCTAssertEqual(acks, Array(1..<page), "next page must follow successful ack")
                    let event = ProxyEvent(kind: "state", t: Double(page), state: "running", seq: page)
                    return ProxyIPC.encodeResponse(.ok(try? JSONEncoder().encode([event])))
                }
                XCTAssertEqual(page, 3, "an empty page must end catch-up")
                finished.fulfill()
                return ProxyIPC.encodeResponse(.ok(try? JSONEncoder().encode([ProxyEvent]())))
            case .ackInbox(let seq):
                lock.lock(); acknowledged.append(seq); lock.unlock()
                return ProxyIPC.encodeResponse(.ok(try? JSONEncoder().encode(true)))
            default:
                return ProxyIPC.encodeResponse(.ok(nil))
            }
        })
        _ = try await backend.start(startParams())
        await fulfillment(of: [finished], timeout: 5)
        await backend.stop()
        XCTAssertEqual(acknowledged, [1, 2])
    }

    /// A failed ack retains/replays the page, with a delay to prevent a hot loop.
    func testFailedAckRetriesSamePageBeforeAdvancing() async throws {
        let finished = expectation(description: "failed ack retried and catch-up finished")
        let lock = NSLock()
        var ackAttempts = 0
        var reads = 0
        var failedAt: Date?
        let backend = makeBackend(send: { wire in
            guard let request = try? ProxyIPC.decodeRequest(wire) else { return nil }
            switch request {
            case .start:
                return ProxyIPC.encodeResponse(.ok(try? JSONEncoder().encode(
                    ProxyLocalInfo(identityHash: "11", destinationHash: "22"))))
            case .drainEvents:
                lock.lock()
                reads += 1
                let attempts = ackAttempts
                let previousFailure = failedAt
                lock.unlock()
                if attempts >= 2 {
                    finished.fulfill()
                    return ProxyIPC.encodeResponse(.ok(try? JSONEncoder().encode([ProxyEvent]())))
                }
                if let previousFailure {
                    XCTAssertGreaterThanOrEqual(Date().timeIntervalSince(previousFailure), 0.9)
                }
                let event = ProxyEvent(kind: "state", t: 1, state: "running", seq: 1)
                return ProxyIPC.encodeResponse(.ok(try? JSONEncoder().encode([event])))
            case .ackInbox(let seq):
                XCTAssertEqual(seq, 1)
                lock.lock()
                ackAttempts += 1
                let succeeds = ackAttempts > 1
                if !succeeds { failedAt = Date() }
                lock.unlock()
                return ProxyIPC.encodeResponse(.ok(try? JSONEncoder().encode(succeeds)))
            default:
                return ProxyIPC.encodeResponse(.ok(nil))
            }
        })
        _ = try await backend.start(startParams())
        await fulfillment(of: [finished], timeout: 5)
        await backend.stop()
        XCTAssertEqual(reads, 3)
        XCTAssertEqual(ackAttempts, 2)
    }
}

extension ProxyDrainRaceTests {
    func testStopDuringAckDoesNotScheduleAnotherPage() async throws {
        let ackGate = DrainGate()
        let lock = NSLock()
        var reads = 0
        let backend = makeBackend(send: { wire in
            guard let request = try? ProxyIPC.decodeRequest(wire) else { return nil }
            switch request {
            case .start:
                return ProxyIPC.encodeResponse(.ok(try? JSONEncoder().encode(
                    ProxyLocalInfo(identityHash: "11", destinationHash: "22"))))
            case .drainEvents:
                lock.lock(); reads += 1; lock.unlock()
                let event = ProxyEvent(kind: "state", t: 1, state: "running", seq: 1)
                return ProxyIPC.encodeResponse(.ok(try? JSONEncoder().encode([event])))
            case .ackInbox:
                return await ackGate.request()
            default:
                return ProxyIPC.encodeResponse(.ok(nil))
            }
        })
        _ = try await backend.start(startParams())
        let entered = await ackGate.waitEntered(timeout: 5)
        XCTAssertTrue(entered)
        await backend.stop()
        ackGate.resolve(ProxyIPC.encodeResponse(.ok(try? JSONEncoder().encode(true))))
        try await Task.sleep(nanoseconds: 300_000_000)
        lock.lock(); let count = reads; lock.unlock()
        XCTAssertEqual(count, 1, "stopped incarnation must not continue catch-up")
    }
}

extension ProxyDrainRaceTests {
    /// Releasing the old worker must preserve BOTH flags owned by its replacement.
    /// A notification while the replacement is blocked must coalesce, and its
    /// trailing pass must still run when the replacement eventually completes.
    func testRestartWhileOldAckBlockedPreservesNewDrainOwnership() async throws {
        let oldAck = DrainGate()
        let newDrain = DrainGate()
        let caughtUp = expectation(description: "new worker retains its trailing drain")
        let lock = NSLock()
        var reads = 0
        let empty = ProxyIPC.encodeResponse(.ok(try? JSONEncoder().encode([ProxyEvent]())))
        let ack = ProxyIPC.encodeResponse(.ok(try? JSONEncoder().encode(true)))
        defer { oldAck.resolve(ack); newDrain.resolve(empty) }
        let backend = makeBackend(send: { wire in
            guard let request = try? ProxyIPC.decodeRequest(wire) else { return nil }
            switch request {
            case .start:
                return ProxyIPC.encodeResponse(.ok(try? JSONEncoder().encode(
                    ProxyLocalInfo(identityHash: "11", destinationHash: "22"))))
            case .drainEvents:
                lock.lock(); reads += 1; let page = reads; lock.unlock()
                if page == 1 {
                    let event = ProxyEvent(kind: "state", t: 1, state: "running", seq: 1)
                    return ProxyIPC.encodeResponse(.ok(try? JSONEncoder().encode([event])))
                }
                if page == 2 { return await newDrain.request() }
                XCTAssertEqual(page, 3, "old worker must not create an extra drain")
                caughtUp.fulfill()
                return empty
            case .ackInbox:
                return await oldAck.request()
            default:
                return ProxyIPC.encodeResponse(.ok(nil))
            }
        })
        _ = try await backend.start(startParams())
        let oldEntered = await oldAck.waitEntered(timeout: 5)
        XCTAssertTrue(oldEntered)
        await backend.stop()
        _ = try await backend.start(startParams())
        let newEntered = await newDrain.waitEntered(timeout: 5)
        XCTAssertTrue(newEntered)

        func ping() {
            CFNotificationCenterPostNotification(
                CFNotificationCenterGetDarwinNotifyCenter(),
                CFNotificationName("network.columba.events" as CFString), nil, nil, true)
        }
        // Set the new worker's trailing-pass flag, then finish the obsolete worker.
        ping()
        try await Task.sleep(nanoseconds: 100_000_000)
        oldAck.resolve(ack)
        try await Task.sleep(nanoseconds: 300_000_000)
        lock.lock(); let afterOldReply = reads; lock.unlock()
        XCTAssertEqual(afterOldReply, 2, "old completion must not start a drain")
        // If the old defer cleared `draining`, this ping starts a concurrent read.
        ping()
        try await Task.sleep(nanoseconds: 100_000_000)
        lock.lock(); let whileNewBlocked = reads; lock.unlock()
        XCTAssertEqual(whileNewBlocked, 2, "replacement must still own draining")
        newDrain.resolve(empty)
        await fulfillment(of: [caughtUp], timeout: 5)
        await backend.stop()
        lock.lock(); let finalReads = reads; lock.unlock()
        XCTAssertEqual(finalReads, 3)
    }


    func testLaterOversizedAppendWakesHealthyNodeWithoutRestart() async throws {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: root) }
        let queue = OutboxQueue(fileURL: root.appendingPathComponent("outbox"))
        let node = HealthyOutboxNode(queue: queue)
        node.start() // startup replay sees an empty/drained queue
        XCTAssertTrue(queue.pending().isEmpty)

        // A sparse file keeps the test's source allocation small while producing
        // a real staged attachment larger than the NE live-send limit.
        let source = root.appendingPathComponent("oversized.bin")
        XCTAssertTrue(FileManager.default.createFile(atPath: source.path, contents: nil))
        let sourceHandle = try FileHandle(forWritingTo: source)
        try sourceHandle.truncate(atOffset: UInt64(16 * 1024 * 1024 + 1))
        try sourceHandle.close()

        let replayed = expectation(description: "healthy node replayed later append")
        node.expectReplay(replayed)
        let backend = ProxyRnsBackend(send: { wire in
            guard let request = try? ProxyIPC.decodeRequest(wire) else { return nil }
            return ProxyIPC.encodeResponse(node.handle(request))
        }, outboxQueue: queue, stagingContainerURL: root)

        let outcome = try await backend.sendLxmfMessage(
            destHashHex: "aa", content: "oversized", method: .propagated,
            failureFallbackMethod: .direct, imageData: nil, imageFormat: nil,
            fileAttachments: [RnsFileAttachment(name: "large.bin", fileURL: source)],
            audioAttachment: nil, iconAppearance: nil,
            replyToMessageHashHex: nil, replyQuotedContent: nil, extraFields: nil)

        if case .queued(let hash, _) = outcome {
            XCTAssertEqual(hash, "")
        } else {
            XCTFail("expected .queued, got \(outcome)")
        }
        await fulfillment(of: [replayed], timeout: 5)
        let state = node.snapshot()
        XCTAssertEqual(state.starts, 1, "the healthy node must not be restarted")
        XCTAssertGreaterThan(state.stagedLength, UInt64(16 * 1024 * 1024))
        XCTAssertEqual(state.replayed.count, 1)
        XCTAssertNotNil(state.sendId)
        XCTAssertEqual(state.replayed.first?.sendId, state.sendId, "replay must retain the stable sendId")
        XCTAssertEqual(state.fallback, "direct")
        XCTAssertEqual(state.replayed.first?.failureFallbackMethod, "direct")
        XCTAssertTrue(queue.pending().isEmpty, "confirmed replay must drain the durable queue")
    }

    /// Admission captures the app-side source identity even when the NE is down
    /// (nil reply), and the live request carries the same identity.
    func testAdmissionCapturesSourceIdentityWhenNEDown() async throws {
        let identity = String(repeating: "a", count: 64)
        let queue = OutboxQueue(fileURL: FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString))
        var seenSource: String?
        let backend = makeBackend(send: { wire in
            if let request = try? ProxyIPC.decodeRequest(wire),
               case .lxmfSend(_, _, _, _, _, _, let source) = request {
                seenSource = source
            }
            return nil
        }, outboxQueue: queue, sourceIdentityHashHexProvider: { identity })
        let outcome = try await backend.sendLxmfMessage(
            destHashHex: "aa", content: "hi", method: .propagated,
            failureFallbackMethod: nil, imageData: nil, imageFormat: nil,
            fileAttachments: nil, audioAttachment: nil, iconAppearance: nil,
            replyToMessageHashHex: nil, replyQuotedContent: nil, extraFields: nil)
        XCTAssertEqual(seenSource, identity, "live request must carry the originating identity")
        if case .queued = outcome {
        } else {
            XCTFail("NE down must queue durably: \(outcome)")
        }
        XCTAssertEqual(queue.pending().first?.sourceIdentityHashHex, identity,
                       "admission must stamp the app-side identity, not the NE's cached localInfo")
    }

    /// Reaction admission is identity-scoped too (inline fieldsData path).
    func testReactionAdmissionCapturesSourceIdentity() async throws {
        let identity = String(repeating: "b", count: 64)
        let queue = OutboxQueue(fileURL: FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString))
        let backend = makeBackend(send: { _ in nil }, outboxQueue: queue,
                                  sourceIdentityHashHexProvider: { identity })
        let outcome = try await backend.sendReaction(
            destHashHex: "aa", targetMessageHashHex: String(repeating: "0", count: 64), emoji: "👍")
        if case .queued = outcome {
        } else {
            XCTFail("reaction with NE down must queue durably: \(outcome)")
        }
        XCTAssertEqual(queue.pending().first?.sourceIdentityHashHex, identity)
    }

    func testDurableAdmissionFailureIsNotReportedAsQueued() async throws {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: root) }
        let url = root.appendingPathComponent("outbox")
        try FileManager.default.createDirectory(at: url, withIntermediateDirectories: true)
        let backend = makeBackend(send: { _ in nil }, outboxQueue: OutboxQueue(fileURL: url))

        let outcome = try await backend.sendLxmfMessage(
            destHashHex: "aa", content: "hi", method: .propagated,
            failureFallbackMethod: nil, imageData: nil, imageFormat: nil,
            fileAttachments: nil, audioAttachment: nil, iconAppearance: nil,
            replyToMessageHashHex: nil, replyQuotedContent: nil, extraFields: nil)

        if case .other = outcome {
            // The failed durable append is surfaced as a send failure.
        } else {
            XCTFail("durable admission failure must not be reported as queued: \(outcome)")
        }
    }
}
