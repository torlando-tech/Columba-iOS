import XCTest
import Foundation
@testable import ColumbaApp

/// P1 #3 (stranded sends) + P1 #6 (send-response ambiguity) - the pure,
/// unit-testable seam: `OutboxReplayCoordinator.pendingReplays()` must drain the
/// outbox and return ONLY the entries that still need sending. An entry whose
/// stable `sendId` the NE already recorded is dropped (the double-send the review
/// warns about: a lost live reply makes the app re-enqueue the SAME id, and a
/// naive "unconditional drain" would then send it twice). A nil-id entry
/// (pre-migration / unknown) is always a replay target.
///
/// Each test gets its OWN explicitly injected backing files (a unique name in
/// the temporary directory, since the App-Group container is absent on the
/// simulator) so tests are hermetic and order-independent.
final class OutboxReplayDedupTests: XCTestCase {

    /// An isolated coordinator whose outbox + sent-id store live in fresh, unique
    /// explicitly injected temporary files.
    private func isolated() -> OutboxReplayCoordinator {
        let name = UUID().uuidString
        let root = FileManager.default.temporaryDirectory
        return OutboxReplayCoordinator(
            queue: OutboxQueue(fileURL: root.appendingPathComponent("ob-\(name)")),
            sentIds: SentIdStore(tempFileURL: root.appendingPathComponent("si-\(name)"))
        )
    }

    private func entry(sendId: String?, content: String = "hi", sourceIdentityHashHex: String? = nil, fieldsData: Data? = nil) -> OutboxEntry {
        OutboxEntry(
            destHashHex: "aa".padding(toLength: 64, withPad: "0", startingAt: 0),
            content: content,
            method: "opportunistic",
            fieldsData: fieldsData,
            messageHashHex: nil,
            sendId: sendId,
            createdAt: 1_700_000_000.0,
            sourceIdentityHashHex: sourceIdentityHashHex
        )
    }

    func testProductionInitializationFailsWithoutSharedStorage() {
        let group = "group.test.nonexistent.\(UUID().uuidString)"
        XCTAssertThrowsError(try OutboxQueue(appGroupIdentifier: group)) { error in
            XCTAssertEqual(error as? OutboxQueueError, .sharedStorageUnavailable)
        }
    }

    func testInjectedTemporaryStorageStillAdmitsEntries() throws {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: root) }
        let queue = OutboxQueue(fileURL: root.appendingPathComponent("outbox"))
        let record = entry(sendId: "injected")

        XCTAssertTrue(queue.append(record))
        XCTAssertEqual(queue.pending(), [record])
    }

    func testStreamingReplayPreservesDeferredFailedAndConcurrentAppends() throws {
        let queue = isolated().queue
        let large = entry(sendId: "deferred", content: String(repeating: "a", count: 128 * 1024))
        let legacy = entry(sendId: nil)
        let failed = entry(sendId: "failed")
        let later = entry(sendId: "appended")
        for item in [large, legacy, failed, legacy] {
            XCTAssertTrue(queue.append(item))
        }
        var seen: [OutboxEntry] = []
        let retry = try queue.replay(large: { _ in .retry }) { item in
            seen.append(item)
            if seen.count == 1 { XCTAssertTrue(queue.append(later)) }
            return seen.count == 1 ? .confirmed : .retry
        }
        XCTAssertTrue(retry)
        XCTAssertEqual(seen, [legacy, failed, legacy])
        XCTAssertEqual(queue.pending(), [large, failed, legacy, later])
        let again = try queue.replay(large: { _ in .confirmed }) { _ in .confirmed }
        XCTAssertFalse(again)
        XCTAssertFalse(queue.hasEntries)
    }

    private func stagedEntry(sendId: String, fileName: String) -> OutboxEntry {
        OutboxEntry(
            destHashHex: "aa".padding(toLength: 64, withPad: "0", startingAt: 0),
            content: "staged", method: "opportunistic", fieldsData: nil,
            messageHashHex: nil, sendId: sendId, createdAt: 1_700_000_000.0,
            stagedFile: try! StagedFileReference(fileName: fileName, length: 1)
        )
    }

    func testStreamingReplayCollectsStagedReferencesDuringStream() throws {
        let queue = isolated().queue
        let names = (0..<24).map { "staged-\($0).fields" }
        for (index, name) in names.enumerated() {
            XCTAssertTrue(queue.append(stagedEntry(sendId: "staged-\(index)", fileName: name)))
        }
        XCTAssertTrue(queue.append(entry(sendId: "plain")))

        var events: [String] = []
        var collected: Set<String> = []
        var incomplete = false
        let retry = try queue.replay(
            large: { _ in events.append("large"); return .retry },
            onStagedFile: { name in collected.insert(name); events.append("ref:\(name)") },
            onIncompleteScan: { incomplete = true },
            confirm: { _ in events.append("confirm"); return .retry }
        )
        XCTAssertTrue(retry, "deferred entries must stay retryable")
        XCTAssertFalse(incomplete, "a complete stream must not be flagged incomplete")
        XCTAssertEqual(collected, Set(names),
                       "staged references must be collected while streaming, not via a full queue read")
        XCTAssertEqual(events.filter { $0.hasPrefix("ref:") }, names.map { "ref:\($0)" })
        // Each reference is recorded before its frame is handed to `large`.
        for index in 0..<names.count {
            XCTAssertEqual(events[2 * index], "ref:\(names[index])")
            XCTAssertEqual(events[2 * index + 1], "large")
        }
        XCTAssertEqual(events.last, "confirm")
        XCTAssertEqual(queue.pending().count, 25, "retryable entries must be retained")
    }

    func testStreamingReplayMarksScanIncompleteOnUnscannedAppend() throws {
        let queue = isolated().queue
        XCTAssertTrue(queue.append(entry(sendId: "first")))
        var incomplete = false
        let retry = try queue.replay(
            large: { _ in .retry },
            onIncompleteScan: { incomplete = true },
            confirm: { _ in
                XCTAssertTrue(queue.append(entry(sendId: "later")))
                return .retry
            }
        )
        XCTAssertTrue(retry)
        XCTAssertTrue(incomplete,
                      "appends after the snapshot were never streamed, so cleanup must be skipped")
        XCTAssertEqual(queue.pending().map(\.sendId), ["first", "later"])
    }

    func testStreamingReplayMarksScanIncompleteOnUndecodableFrame() throws {
        let url = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        defer { try? FileManager.default.removeItem(at: url) }
        let queue = OutboxQueue(fileURL: url)
        XCTAssertTrue(queue.append(entry(sendId: "keep")))
        let file = try FileHandle(forWritingTo: url)
        try file.seekToEnd()
        try file.write(contentsOf: Data([0, 0, 0, 1, 123]))
        try file.close()
        var incomplete = false
        _ = try queue.replay(
            large: { _ in .retry },
            onIncompleteScan: { incomplete = true },
            confirm: { _ in .retry }
        )
        XCTAssertTrue(incomplete,
                      "an undecodable frame may reference a staged file, so cleanup must be skipped")
    }

    func testStreamingCleanupPreservesReferencedAndRemovesOldUnreferenced() throws {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: root) }
        let staged = try XCTUnwrap(AppGroupPaths.stagedFieldsDirectoryURL(containerURL: root))
        let referenced = staged.appendingPathComponent("referenced.fields")
        let orphan = staged.appendingPathComponent("orphan.fields")
        let recent = staged.appendingPathComponent("recent.fields")
        for url in [referenced, orphan, recent] { try Data("x".utf8).write(to: url) }
        for url in [referenced, orphan] {
            try FileManager.default.setAttributes(
                [.modificationDate: Date().addingTimeInterval(-8 * 24 * 60 * 60)],
                ofItemAtPath: url.path)
        }
        let queue = OutboxQueue(fileURL: root.appendingPathComponent("outbox"))
        XCTAssertTrue(queue.append(stagedEntry(sendId: "pending", fileName: "referenced.fields")))
        let store = try StagedReferenceStore(containerURL: root)
        defer { store.remove() }
        _ = try queue.replay(
            large: { _ in .retry },
            onStagedFile: { _ = store.record($0) },
            confirm: { _ in .retry }
        )
        XCTAssertTrue(store.contains("referenced.fields"),
                      "streaming replay must record staged references in the disk-backed store")
        XCTAssertFalse(store.contains("orphan.fields"),
                       "unreferenced staged files must not be recorded")
        AppGroupPaths.cleanupStaleStagedFields(
            containerURL: root, referenceStore: store)
        XCTAssertTrue(FileManager.default.fileExists(atPath: referenced.path),
                      "referenced staged files must survive cleanup")
        XCTAssertFalse(FileManager.default.fileExists(atPath: orphan.path),
                       "old unreferenced staged files must be reclaimed")
        XCTAssertTrue(FileManager.default.fileExists(atPath: recent.path),
                      "recent staged files must survive cleanup")
    }

    func testQueueReadFailureSkipsCleanup() throws {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: root) }
        let staged = try XCTUnwrap(AppGroupPaths.stagedFieldsDirectoryURL(containerURL: root))
        let orphan = staged.appendingPathComponent("orphan.fields")
        try Data("x".utf8).write(to: orphan)
        try FileManager.default.setAttributes(
            [.modificationDate: Date().addingTimeInterval(-8 * 24 * 60 * 60)],
            ofItemAtPath: orphan.path)
        let url = root.appendingPathComponent("outbox")
        // A directory at the queue path makes opening the stream throw
        // instead of returning a partial reference set.
        try FileManager.default.createDirectory(at: url, withIntermediateDirectories: true)
        let queue = OutboxQueue(fileURL: url)
        var cleaned = false
        do {
            _ = try queue.replay(large: { _ in .retry }, confirm: { _ in .retry })
            cleaned = true
        } catch {
            // Mirrors replayOutbox: a failed stream must not run cleanup.
        }
        XCTAssertFalse(cleaned, "a failed queue read must not reach cleanup")
        XCTAssertTrue(FileManager.default.fileExists(atPath: orphan.path),
                      "a failed queue read must delete nothing")
    }

    func testChunkedWriterRemainsDecodableWithUnicodeAndBase64Boundaries() {
        let queue = isolated().queue
        let attachment = Data(repeating: 0xff, count: 100_001)
        let record = OutboxEntry(
            destHashHex: "aa", content: String(repeating: "😀e\u{301}\n\"\\", count: 8193),
            method: "direct", fieldsData: attachment, messageHashHex: nil,
            sendId: "upload", createdAt: 42, failureFallbackMethod: "propagated"
        )
        XCTAssertTrue(queue.append(record))
        XCTAssertEqual(queue.pending(), [record])
    }

    func testAppendReturnsFalseWhenDataFileCannotBeOpened() throws {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: root) }
        let url = root.appendingPathComponent("outbox")
        // A directory at the data path makes the durable write open fail.
        try FileManager.default.createDirectory(at: url, withIntermediateDirectories: true)
        let queue = OutboxQueue(fileURL: url)

        XCTAssertFalse(queue.append(entry(sendId: "write-failure")))
    }

    func testAppendReturnsFalseWhenLockCannotBeAcquired() throws {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: root) }
        let url = root.appendingPathComponent("outbox")
        let lockURL = URL(fileURLWithPath: url.path + ".lock")
        // Opening a directory for writing fails, so the queue must not fall back
        // to an unlocked append when the interprocess lock cannot be acquired.
        try FileManager.default.createDirectory(at: lockURL, withIntermediateDirectories: true)
        let queue = OutboxQueue(fileURL: url)

        XCTAssertFalse(queue.append(entry(sendId: "lock-failure")))
        XCTAssertFalse(FileManager.default.fileExists(atPath: url.path),
                       "a failed lock acquisition must not append without the lock")
    }

    func testAppendRepairsInterruptedFrameBeforeAnyReplay() throws {
        for tail in [Data([0, 0]), Data([0, 0, 0, 9, 123]), Data([255, 255, 255, 255, 123])] {
            let url = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
            defer { try? FileManager.default.removeItem(at: url) }
            let queue = OutboxQueue(fileURL: url)
            let before = entry(sendId: "before")
            let after = entry(sendId: "after")
            XCTAssertTrue(queue.append(before))
            let file = try FileHandle(forWritingTo: url)
            try file.seekToEnd()
            try file.write(contentsOf: tail)
            try file.close()
            XCTAssertTrue(queue.append(after))
            var seen: [OutboxEntry] = []
            XCTAssertTrue(try queue.replay(large: { _ in .retry }) {
                seen.append($0)
                return $0 == before ? .confirmed : .retry
            })
            XCTAssertEqual(seen, [before, after])
            XCTAssertEqual(queue.pending(), [after])
        }
    }

    func testUnreadableTailAloneDoesNotScheduleAnotherPass() throws {
        for tail in [Data([0, 0]), Data([0, 0, 0, 9, 123]), Data([0, 0, 0, 1, 123])] {
            let url = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
            defer { try? FileManager.default.removeItem(at: url) }
            let queue = OutboxQueue(fileURL: url)
            XCTAssertTrue(queue.append(entry(sendId: "keep")))
            let stream = try FileHandle(forWritingTo: url)
            try stream.seekToEnd()
            try stream.write(contentsOf: tail)
            try stream.close()
            XCTAssertTrue(try queue.replay(large: { _ in .retry }, confirm: { _ in .retry }))
            XCTAssertFalse(try queue.replay(large: { _ in .retry }, confirm: { _ in .confirmed }))
            XCTAssertEqual(try Data(contentsOf: url), tail.count == 5 && tail[3] == 1 ? tail : Data())
            XCTAssertFalse(try queue.replay(large: { _ in .retry }, confirm: { _ in .retry }))
            XCTAssertTrue(queue.append(entry(sendId: "after-repair")))
            XCTAssertEqual(queue.pending(), [entry(sendId: "after-repair")])
        }
    }

    /// P0 regression: a large legacy inline attachment (30 MB base64 JSON
    /// frame) must be stamped by streaming injection, not by decoding the
    /// payload. The stamped entry must decode back with its identity, sendId
    /// and full fieldsData intact, and a second stamp must be a no-op.
    func testLargeLegacyInlineAttachmentIsStampedByStreaming() {
        let queue = isolated().queue
        let attachment = Data(repeating: 0xab, count: 30 * 1024 * 1024)
        let legacy = OutboxEntry(
            destHashHex: "aa", content: "photo", method: "direct",
            fieldsData: attachment, messageHashHex: nil, sendId: "big-legacy",
            createdAt: 1_700_000_000.0)
        XCTAssertTrue(queue.append(legacy))
        XCTAssertEqual(queue.stampUnowned(sourceIdentityHashHex: "aa"), 1)
        let pending = queue.pending()
        XCTAssertEqual(pending.count, 1)
        XCTAssertEqual(pending.first?.sourceIdentityHashHex, "aa")
        XCTAssertEqual(pending.first?.sendId, "big-legacy")
        XCTAssertEqual(pending.first?.fieldsData?.count, attachment.count)
        XCTAssertEqual(queue.stampUnowned(sourceIdentityHashHex: "bb"), 0,
                       "an already-migrated queue must not be re-stamped")
        XCTAssertEqual(queue.pending().first?.sourceIdentityHashHex, "aa")
    }

    /// Already-owned large frames must be skipped without decoding their
    /// payload: stamping with a different identity changes nothing.
    func testAlreadyOwnedLargeFrameIsNotRestamped() {
        let queue = isolated().queue
        let owned = OutboxEntry(
            destHashHex: "aa", content: "photo", method: "direct",
            fieldsData: Data(repeating: 0xcd, count: 1024 * 1024),
            messageHashHex: nil, sendId: "owned", createdAt: 1_700_000_000.0,
            sourceIdentityHashHex: "aa")
        XCTAssertTrue(queue.append(owned))
        XCTAssertEqual(queue.stampUnowned(sourceIdentityHashHex: "bb"), 0)
        XCTAssertEqual(queue.pending(), [owned])
    }

    /// A content string that literally mentions the identity key must not be
    /// mistaken for an owned frame: the key inside a JSON string value is
    /// escaped, so only a real top-level key counts.
    func testStampUnownedIgnoresIdentityKeyMentionedInContent() {
        let queue = isolated().queue
        let legacy = entry(sendId: "mention", content: "\"sourceIdentityHashHex\": \"zz\"")
        XCTAssertTrue(queue.append(legacy))
        XCTAssertEqual(queue.stampUnowned(sourceIdentityHashHex: "aa"), 1)
        XCTAssertEqual(queue.pending().first?.sourceIdentityHashHex, "aa")
        XCTAssertEqual(queue.pending().first?.content, legacy.content)
    }

    /// Identity switching: pending entries owned by identity A must be retained
    /// (not sent, not dropped) while identity B is active, and sent exactly once
    /// when A is restored. Covers inline text, attachment (fieldsData) and
    /// reaction (empty content + fields) shapes.
    func testForeignIdentityEntriesAreHeldNotSentOrDropped() {
        let coord = isolated()
        let text = entry(sendId: "text-a", content: "hello", sourceIdentityHashHex: "aa")
        let attachment = entry(sendId: "att-a", content: "photo", sourceIdentityHashHex: "aa", fieldsData: Data([1, 2, 3]))
        let reaction = entry(sendId: "rxn-a", content: "", sourceIdentityHashHex: "aa", fieldsData: Data([4, 5]))
        for item in [text, attachment, reaction] { XCTAssertTrue(coord.queue.append(item)) }
        XCTAssertEqual(coord.pendingReplays(sourceIdentityHashHex: "bb").count, 0,
                       "identity B must not replay identity A's pending sends")
        XCTAssertEqual(coord.queue.pending().count, 3, "foreign entries must be retained, not dropped")
        XCTAssertEqual(coord.pendingReplays(sourceIdentityHashHex: "aa").count, 3,
                       "restoring identity A replays its pending sends")
    }

    /// Legacy entries (no sourceIdentityHashHex) are stamped with the
    /// then-current identity on first replay attempt and thereafter owned by it.
    func testLegacyEntryIsStampedOnceAndHeldAcrossSwitch() {
        let coord = isolated()
        XCTAssertTrue(coord.queue.append(entry(sendId: "legacy", content: "old")))
        XCTAssertEqual(coord.stampUnowned(sourceIdentityHashHex: "aa"), 1)
        XCTAssertEqual(coord.queue.pending().first?.sourceIdentityHashHex, "aa")
        XCTAssertEqual(coord.stampUnowned(sourceIdentityHashHex: "bb"), 0,
                       "an already-stamped entry must not be re-owned by another identity")
        XCTAssertEqual(coord.pendingReplays(sourceIdentityHashHex: "bb").count, 0)
        XCTAssertEqual(coord.pendingReplays(sourceIdentityHashHex: "aa").count, 1)
    }

    /// Replay dispatch fails closed when the running identity is unknown:
    /// an owned entry must be held (not dispatched to Python) until the
    /// running identity is known and matches. This is the gate both the
    /// large/staged-frame and confirm replay callbacks apply.
    func testReplayHeldWhenRunningIdentityUnknown() {
        XCTAssertTrue(PythonNodeEngine.isReplayHeld(sourceIdentityHashHex: "aa", currentSourceIdentityHashHex: nil),
                      "owned entry must be held while the running identity is unknown")
        XCTAssertTrue(PythonNodeEngine.isReplayHeld(sourceIdentityHashHex: nil, currentSourceIdentityHashHex: nil),
                      "unowned entry must be held while the running identity is unknown")
    }

    /// A mismatched source identity is held (existing behavior preserved),
    /// while a matching identity dispatches.
    func testReplayHeldOnMismatchedIdentityAndDispatchesOnMatch() {
        XCTAssertTrue(PythonNodeEngine.isReplayHeld(sourceIdentityHashHex: "aa", currentSourceIdentityHashHex: "bb"))
        XCTAssertFalse(PythonNodeEngine.isReplayHeld(sourceIdentityHashHex: "aa", currentSourceIdentityHashHex: "aa"))
        // Legacy unowned entries are stamped with the running identity before
        // the streaming pass, so a nil source with a known identity dispatches.
        XCTAssertFalse(PythonNodeEngine.isReplayHeld(sourceIdentityHashHex: nil, currentSourceIdentityHashHex: "aa"))
    }

    /// Dedup is scoped by (sourceIdentityHashHex, sendId): recording an id under
    /// identity A must not suppress the same id under identity B.
    func testDedupIsScopedBySourceIdentity() {
        let coord = isolated()
        XCTAssertTrue(coord.queue.append(entry(sendId: "shared", content: "from-a", sourceIdentityHashHex: "aa")))
        XCTAssertTrue(coord.queue.append(entry(sendId: "shared", content: "from-b", sourceIdentityHashHex: "bb")))
        XCTAssertTrue(coord.markSent("shared", sourceIdentityHashHex: "aa"))
        XCTAssertEqual(coord.pendingReplays(sourceIdentityHashHex: "aa").count, 0)
        XCTAssertEqual(coord.pendingReplays(sourceIdentityHashHex: "bb").count, 1,
                       "the same sendId under another identity is a distinct send")
    }

    /// A held (foreign-identity) entry in the streaming replay must be retained
    /// without keeping the retry loop alive.
    func testStreamingReplayHeldEntryIsRetainedWithoutRetry() throws {
        let queue = isolated().queue
        XCTAssertTrue(queue.append(entry(sendId: "foreign", content: "held", sourceIdentityHashHex: "aa")))
        let retry = try queue.replay(large: { _ in .retry }) { _ in .held }
        XCTAssertFalse(retry, "held entries must not keep the retry loop alive")
        XCTAssertEqual(queue.pending().count, 1, "held entries must be retained")
    }

    func testOutboxHexPreservesLeadingZerosAndSlicedData() {
        XCTAssertEqual(OutboxEntry.hex(Data()), "")
        XCTAssertEqual(OutboxEntry.hex(Data([9, 0, 1, 15, 16, 254, 255]).dropFirst()), "00010f10feff")
    }

    /// A sendId the NE has not recorded yet is a replay target.
    func testUnrecordedIdIsReplayed() {
        let coord = isolated()
        XCTAssertTrue(coord.queue.append(entry(sendId: "id-1")))
        let pending = coord.pendingReplays()
        XCTAssertEqual(pending.count, 1, "an unrecorded id should be replayed")
        XCTAssertEqual(pending.first?.sendId, "id-1")
    }

    /// THE double-send guard: after the NE records an id, re-enqueuing the SAME
    /// id (a lost live reply -> the app queued it again) must NOT be replayed.
    func testRecordedIdIsNotReplayedAgain() {
        let coord = isolated()
        XCTAssertTrue(coord.queue.append(entry(sendId: "id-2", content: "first")))
        // First drain: it is pending (not yet sent).
        XCTAssertEqual(coord.pendingReplays().count, 1)
        // NE sends it -> records the id.
        coord.markSent("id-2")
        // The live reply was lost, so the app re-enqueued the SAME id.
        XCTAssertTrue(coord.queue.append(entry(sendId: "id-2", content: "dup")))
        // A correct coordinator must NOT replay it again.
        let pending = coord.pendingReplays()
        XCTAssertEqual(pending.count, 0, "an already-sent id must not be replayed (double-send guard): \(pending)")
    }

    /// A pre-migration / unknown entry (no stable id) is always a replay target.
    func testNilIdIsAlwaysReplayed() {
        let coord = isolated()
        XCTAssertTrue(coord.queue.append(entry(sendId: nil)))
        XCTAssertEqual(coord.pendingReplays().count, 1, "a nil-id entry should be replayed")
    }

    /// Distinct unrecorded ids all replay; recording one drops only that one.
    func testMixedIdsReplayOnlyUnsent() {
        let coord = isolated()
        XCTAssertTrue(coord.queue.append(entry(sendId: "a")))
        XCTAssertTrue(coord.queue.append(entry(sendId: "b")))
        XCTAssertTrue(coord.queue.append(entry(sendId: nil)))
        coord.markSent("b")
        let pending = coord.pendingReplays()
        XCTAssertEqual(coord.pendingReplays().count, 2, "only the unrecorded ids replay: \(pending.map { $0.sendId ?? "nil" })")
        XCTAssertEqual(Set(pending.compactMap { $0.sendId }), ["a"])
    }

    /// Issue 1 regression: a nil-id (legacy) entry has no store id, so the NE must
    /// prune it by the confirmed-sent key. Before the fix, commitSent() kept every
    /// nil-id entry, so the bounded 5s retry loop re-sent a successfully-sent
    /// legacy message on every pass forever.
    func testConfirmedLegacyEntryIsPruned() {
        let coord = isolated()
        let legacy = entry(sendId: nil, content: "legacy")
        XCTAssertTrue(coord.queue.append(legacy))
        XCTAssertEqual(coord.pendingReplays().count, 1, "a nil-id entry is a replay target")
        // The NE sends it and confirms it -> commitSent with its legacyKey.
        coord.commitSent(legacyKeys: [legacy.legacyKey])
        XCTAssertEqual(coord.pendingReplays().count, 0, "the confirmed legacy entry must be pruned (no infinite re-send): \(coord.pendingReplays())")
    }

    /// A FAILED legacy entry is NOT confirmed, so it must STAY on disk for the
    /// next pass (the mirror image of the pruning test: pruning only the exact
    /// confirmed-sent entry, nothing else).
    func testFailedLegacyEntryIsKept() {
        let coord = isolated()
        XCTAssertTrue(coord.queue.append(entry(sendId: nil, content: "legacy-fail")))
        // No legacyKey confirmed (the send failed) -> nothing pruned.
        coord.commitSent(legacyKeys: [])
        XCTAssertEqual(coord.pendingReplays().count, 1, "a failed legacy entry must stay for retry")
    }

    /// Issue 1 regression: two legacy entries with identical content (same
    /// destination, text, method, fields) but different `createdAt` are distinct
    /// sends. Before the fix, `legacyKey` was content-derived (no createdAt), so
    /// both entries shared the same key and `commitSent` removed BOTH when one
    /// succeeded and the other failed, losing the failed message forever.
    func testIdenticalContentLegacyEntriesAreDistinct() {
        let coord = isolated()
        // Two sends with the same content but different enqueue times.
        let dest = "aa".padding(toLength: 64, withPad: "0", startingAt: 0)
        let first = OutboxEntry(destHashHex: dest, content: "hi", method: "opportunistic",
                                fieldsData: nil, messageHashHex: nil, sendId: nil,
                                createdAt: 1_700_000_000.0)
        let second = OutboxEntry(destHashHex: dest, content: "hi", method: "opportunistic",
                                 fieldsData: nil, messageHashHex: nil, sendId: nil,
                                 createdAt: 1_700_000_001.0)
        XCTAssertTrue(coord.queue.append(first))
        XCTAssertTrue(coord.queue.append(second))
        XCTAssertEqual(coord.pendingReplays().count, 2)
        // The keys must be distinct (createdAt disambiguates).
        XCTAssertNotEqual(first.legacyKey, second.legacyKey,
                          "identical-content legacy entries must have distinct keys")
        // Only the first was confirmed sent -> prune only its key.
        coord.commitSent(legacyKeys: [first.legacyKey])
        XCTAssertEqual(coord.pendingReplays().count, 1,
                       "only the confirmed-sent entry is pruned; the failed sibling stays")
        XCTAssertEqual(coord.pendingReplays().first?.createdAt, 1_700_000_001.0)
    }

    // MARK: - Concurrency stress (PR #278)

    func testConcurrentAppendsPreserveEveryEntryExactlyOnce() throws {
        let queue = isolated().queue
        let count = 32
        DispatchQueue.concurrentPerform(iterations: count) { index in
            _ = queue.append(entry(sendId: "concurrent-\(index)"))
        }
        let pending = queue.pending()
        XCTAssertEqual(pending.count, count)
        XCTAssertEqual(Set(pending.compactMap(\.sendId)), Set((0..<count).map { "concurrent-\($0)" }))
    }

    func testBurstReplaySendsEachPendingEntryExactlyOnceWithoutRestart() throws {
        let coordinator = isolated()
        let count = 16
        for index in 0..<count { XCTAssertTrue(coordinator.queue.append(entry(sendId: "burst-\(index)"))) }
        XCTAssertEqual(coordinator.pendingReplays().count, count)
        let lock = NSLock()
        var sent: [String] = []
        let retry = try coordinator.queue.replay(large: { _ in .confirmed }) { item in
            lock.lock(); sent.append(item.sendId ?? "?"); lock.unlock()
            _ = coordinator.markSent(item.sendId)
            return .confirmed
        }
        XCTAssertFalse(retry)
        XCTAssertEqual(sent.sorted(), (0..<count).map { "burst-\($0)" }.sorted())
        XCTAssertTrue(coordinator.queue.pending().isEmpty)
        // A second wake-up pass must not re-send anything.
        var secondPass: [String] = []
        let again = try coordinator.queue.replay(large: { _ in .confirmed }) { item in
            secondPass.append(item.sendId ?? "?"); return .confirmed
        }
        XCTAssertFalse(again)
        XCTAssertTrue(secondPass.isEmpty)
    }

    func testBackpressureRetriesExcessInsteadOfDroppingOrSendingUnbounded() throws {
        let queue = isolated().queue
        let count = 12
        for index in 0..<count { XCTAssertTrue(queue.append(entry(sendId: "bp-\(index)"))) }
        // Router accepts only the first 8 (the send_opportunistic bound); the
        // rest must stay durable, not be dropped or sent past the bound.
        var attempts = 0
        let lock = NSLock()
        let retry = try queue.replay(large: { _ in .confirmed }) { _ in
            lock.lock(); attempts += 1; let n = attempts; lock.unlock()
            return n <= 8 ? .confirmed : .retry
        }
        XCTAssertTrue(retry)
        XCTAssertEqual(attempts, count)
        XCTAssertEqual(queue.pending().map(\.sendId), (8..<count).map { "bp-\($0)" })
        // Next wake-up drains the retained excess exactly once.
        var second: [String] = []
        let again = try queue.replay(large: { _ in .confirmed }) { item in
            second.append(item.sendId ?? "?"); return .confirmed
        }
        XCTAssertFalse(again)
        XCTAssertEqual(second, (8..<count).map { "bp-\($0)" })
        XCTAssertTrue(queue.pending().isEmpty)
    }

    func testConcurrentAppendsDuringReplayArePreserved() throws {
        let queue = isolated().queue
        for index in 0..<8 { XCTAssertTrue(queue.append(entry(sendId: "initial-\(index)"))) }
        var appended = false
        let lock = NSLock()
        let retry = try queue.replay(large: { _ in .confirmed }) { _ in
            lock.lock()
            let first = !appended; appended = true
            lock.unlock()
            if first {
                // Burst of durable admissions landing mid-replay.
                DispatchQueue.concurrentPerform(iterations: 8) { index in
                    _ = queue.append(entry(sendId: "mid-\(index)"))
                }
            }
            return .confirmed
        }
        XCTAssertTrue(retry) // appends after the snapshot boundary keep the loop alive
        XCTAssertEqual(Set(queue.pending().map { $0.sendId ?? "?" }),
                       Set((0..<8).map { "mid-\($0)" }))
        var sent: [String] = []
        let again = try queue.replay(large: { _ in .confirmed }) { item in
            sent.append(item.sendId ?? "?"); return .confirmed
        }
        XCTAssertFalse(again)
        XCTAssertEqual(Set(sent), Set((0..<8).map { "mid-\($0)" }))
        XCTAssertTrue(queue.pending().isEmpty)
    }

    func testBusyStagedDispatchReturnsErrorWithoutDeletingStagedFile() throws {
        // A resource-busy / router-busy live send was not accepted by
        // Python, so the dispatcher must surface a transport error (the
        // proxy then durably queues it, preserving the staged file and
        // sendId) instead of an .ok outcome that would release the file.
        let root = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: root) }
        let payload = Data(repeating: 0xab, count: 1024)
        let reference = try StagedFileReference(fileName: "busy.fields", length: UInt64(payload.count))
        guard let url = AppGroupPaths.stagedFileURL(reference, containerURL: root) else {
            XCTFail("staged URL unavailable"); return
        }
        try payload.write(to: url)
        for reason in ["resource-busy", "router-busy"] {
            let response = NodeCommandDispatcher.dispatchStagedSend(
                reference, destHashHex: "aa".padding(toLength: 64, withPad: "0", startingAt: 0),
                content: "busy", method: "opportunistic", sendId: "busy-1",
                fallback: nil, containerURL: root
            ) { _, _, _, _, _, _, _, _ in ["ok": false, "reason": reason] }
            XCTAssertEqual(response, .error(reason), "\(reason) must route to durable replay")
            XCTAssertTrue(FileManager.default.fileExists(atPath: url.path),
                          "\(reason) must not delete the staged file")
        }
    }

    func testConcurrentStagedDispatchesEachBorrowDescriptorExactlyOnce() throws {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: root) }
        let count = 8
        var references: [StagedFileReference] = []
        for index in 0..<count {
            let payload = Data(repeating: UInt8(index + 1), count: 1024 + index)
            let reference = try StagedFileReference(fileName: "stress-\(index).fields", length: UInt64(payload.count))
            guard let url = AppGroupPaths.stagedFileURL(reference, containerURL: root) else {
                XCTFail("staged URL unavailable"); return
            }
            try payload.write(to: url)
            references.append(reference)
        }
        let lock = NSLock()
        var dispatched: [Int] = []
        var failures = 0
        DispatchQueue.concurrentPerform(iterations: count) { index in
            let response = NodeCommandDispatcher.dispatchStagedSend(
                references[index], destHashHex: "aa".padding(toLength: 64, withPad: "0", startingAt: 0),
                content: "stress-\(index)", method: "opportunistic", sendId: "staged-\(index)",
                fallback: nil, containerURL: root
            ) { _, _, _, descriptor, offset, length, _, _ in
                var received = Data(count: length)
                let read = received.withUnsafeMutableBytes { pread(descriptor, $0.baseAddress, length, Int64(offset)) }
                guard read == length, received == Data(repeating: UInt8(index + 1), count: length) else { return nil }
                lock.lock(); dispatched.append(index); lock.unlock()
                return ["ok": true]
            }
            if case .ok = response {} else { lock.lock(); failures += 1; lock.unlock() }
        }
        XCTAssertEqual(failures, 0)
        XCTAssertEqual(dispatched.sorted(), Array(0..<count))
    }
}
