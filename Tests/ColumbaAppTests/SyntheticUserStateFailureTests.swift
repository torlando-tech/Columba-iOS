import Foundation
import XCTest
@testable import ColumbaApp

/// Reusable hosted fixtures for synthetic outbox states.  All payload values are
/// deterministic; UUIDs are used only to keep each test's temporary files apart.
enum SyntheticUserStateFixtures {
    static let epoch = 1_700_000_000.0

    static func temporaryRoot(_ name: String) throws -> URL {
        let root = FileManager.default.temporaryDirectory
            .appendingPathComponent("columba-synthetic-\(name)-\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        return root
    }

    static func entry(
        sendId: String?,
        content: String = "synthetic message",
        fieldsData: Data? = nil,
        createdAt: Double = epoch
    ) -> OutboxEntry {
        OutboxEntry(
            destHashHex: String(repeating: "a1", count: 32),
            content: content,
            method: "opportunistic",
            fieldsData: fieldsData,
            messageHashHex: nil,
            sendId: sendId,
            createdAt: createdAt,
            failureFallbackMethod: "propagated"
        )
    }

    static func tornTail(_ kind: Int = 0) -> Data {
        switch kind % 3 {
        case 0: return Data([0, 0])
        case 1: return Data([0, 0, 0, 9, 123])
        default: return Data([255, 255, 255, 255, 123])
        }
    }

    static func coordinator(at root: URL) -> OutboxReplayCoordinator {
        OutboxReplayCoordinator(
            queue: OutboxQueue(fileURL: root.appendingPathComponent("outbox")),
            sentIds: SentIdStore(tempFileURL: root.appendingPathComponent("sent-ids"))
        )
    }
}

final class SyntheticUserStateFailureTests: XCTestCase {
    func testInterruptedOutboxAppendDoesNotLoseSubsequentSend() throws {
        let root = try SyntheticUserStateFixtures.temporaryRoot("interrupted")
        defer { try? FileManager.default.removeItem(at: root) }
        let url = root.appendingPathComponent("outbox")
        let queue = OutboxQueue(fileURL: url)
        let before = SyntheticUserStateFixtures.entry(sendId: "before")
        let after = SyntheticUserStateFixtures.entry(sendId: "after")
        XCTAssertTrue(queue.append(before))
        let file = try FileHandle(forWritingTo: url)
        try file.seekToEnd()
        try file.write(contentsOf: SyntheticUserStateFixtures.tornTail())
        try file.close()

        XCTAssertTrue(queue.append(after), "the next append must repair the torn tail")
        XCTAssertEqual(queue.pending().map(\.sendId), ["before", "after"])
    }

    func testOutboxIoFailureIsReportedInsteadOfClaimingQueued() throws {
        let root = try SyntheticUserStateFixtures.temporaryRoot("io-failure")
        defer { try? FileManager.default.removeItem(at: root) }
        // A missing parent makes the durable create/open fail without relying on
        // the host's actual free-space value.  This is the host-runnable seam for
        // the same false-return contract as ENOSPC.
        let queue = OutboxQueue(fileURL: root.appendingPathComponent("missing/outbox"))
        XCTAssertFalse(queue.append(SyntheticUserStateFixtures.entry(sendId: "not-queued")))
        XCTAssertFalse(queue.hasEntries)
    }

    func testAttachmentHeavyOutboxEntryRoundTripsDeterministicFields() throws {
        let root = try SyntheticUserStateFixtures.temporaryRoot("attachments")
        defer { try? FileManager.default.removeItem(at: root) }
        let fields = Data((0..<100_001).map { UInt8(($0 * 17 + 3) % 256) })
        let record = SyntheticUserStateFixtures.entry(
            sendId: "attachment",
            content: String(repeating: "😀e\u{301}\n\"\\", count: 8193),
            fieldsData: fields
        )
        let queue = OutboxQueue(fileURL: root.appendingPathComponent("outbox"))
        XCTAssertTrue(queue.append(record))
        XCTAssertEqual(queue.pending(), [record])
    }

    func testConcurrentAppendsAndSentIdDedupPreserveOwnership() throws {
        let root = try SyntheticUserStateFixtures.temporaryRoot("concurrent")
        defer { try? FileManager.default.removeItem(at: root) }
        let coordinator = SyntheticUserStateFixtures.coordinator(at: root)
        let count = 16
        let group = DispatchGroup()
        let workers = DispatchQueue(label: "synthetic-outbox-writers", attributes: .concurrent)
        let lock = NSLock()
        var results: [Bool] = []
        for index in 0..<count {
            group.enter()
            workers.async {
                let result = coordinator.queue.append(
                    SyntheticUserStateFixtures.entry(sendId: "send-\(index)")
                )
                lock.lock()
                results.append(result)
                lock.unlock()
                group.leave()
            }
        }
        group.wait()
        XCTAssertEqual(results.count, count)
        XCTAssertTrue(results.allSatisfy { $0 })
        XCTAssertEqual(coordinator.pendingReplays().count, count)

        XCTAssertTrue(coordinator.markSent("send-3"))
        XCTAssertTrue(coordinator.queue.append(SyntheticUserStateFixtures.entry(sendId: "send-3")))
        XCTAssertFalse(coordinator.pendingReplays().contains { $0.sendId == "send-3" })
        coordinator.commitSent()
        let remaining = coordinator.pendingReplays()
        XCTAssertEqual(remaining.count, count - 1)
        XCTAssertFalse(remaining.contains { $0.sendId == "send-3" })
    }
}
