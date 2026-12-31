"""Isolate macOS peak RSS from the XCTest host and its other allocations."""
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


class OutboxMemoryTests(unittest.TestCase):
    @unittest.skipUnless(sys.platform == "darwin" and shutil.which("swiftc"), "requires macOS Swift")
    def test_streamed_outbox_peak(self):
        with tempfile.TemporaryDirectory() as temp:
            main = Path(temp) / "main.swift"
            main.write_text(r'''
import Foundation
public let appGroupIdentifier = "group.invalid.test"
let queue = OutboxQueue(fileURL: URL(fileURLWithPath: CommandLine.arguments[1]))
func check(_ condition: Bool, _ message: String) {
    if !condition {
        FileHandle.standardError.write(Data((message + "\n").utf8))
        exit(1)
    }
}
let data = Data(repeating: 0xab, count: 256 * 1024)
for i in 0..<192 {
    autoreleasepool {
        check(queue.append(OutboxEntry(destHashHex: "00", content: "test", method: "direct",
                                       fieldsData: data, messageHashHex: nil, sendId: String(i), createdAt: 0)),
              "outbox append failed")
    }
}
func peak() -> Int {
    var usage = rusage()
    check(getrusage(RUSAGE_SELF, &usage) == 0, "getrusage failed")
    return Int(usage.ru_maxrss)
}
let before = peak()
let large = OutboxEntry.hex(Data(repeating: 0x7f, count: 2 * 1024 * 1024))
check(large.utf8.count == 4194304 && large.hasPrefix("7f"), "hex conversion failed")
var seen = 0
do {
    let pending = try queue.replay(large: { frame in
        check(frame.length > data.count, "wrong frame size")
        seen += 1
        return seen % 2 == 0 ? .confirmed : .retry
        }, confirm: { _ in check(false, "large frame decoded in Swift"); return .retry })
    check(pending, "failed records must remain retryable")
    let delta = peak() - before
    print("frames:", seen, "peak growth in bytes:", delta)
    check(seen == 192, "expected 192 frames, saw \(seen)")
    check(delta < 24 * 1024 * 1024, "outbox peak grew by \(delta) bytes")
    var survivors = 0
    let again = try queue.replay(large: { _ in survivors += 1; return .confirmed },
                                 confirm: { _ in .retry })
    check(!again && survivors == 96, "bad survivor count: \(survivors)")
} catch {
    check(false, "outbox replay failed: \(error)")
}
''')
            binary = Path(temp) / "probe"
            shared = ROOT / "Sources/Shared"
            subprocess.run(["swiftc", "-O", shared / "OutboxEntry.swift",
                            shared / "AppGroupPaths.swift", shared / "OutboxQueue.swift",
                            main, "-o", binary], check=True)
            result = subprocess.run([binary, Path(temp) / "queue"], capture_output=True, text=True, timeout=90)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            print(result.stdout)

    @unittest.skipUnless(sys.platform == "darwin" and shutil.which("swiftc"), "requires macOS Swift")
    def test_streaming_writer_bounded_allocations(self):
        with tempfile.TemporaryDirectory() as temp:
            main = Path(temp) / "main.swift"
            main.write_text(r'''
import Foundation
public enum MessagePackValue: Hashable, Sendable {
    case `nil`, bool(Bool), int(Int64), uint(UInt64), float(Float), double(Double)
    case string(String), binary(Data)
    indirect case array([MessagePackValue])
    indirect case map([MessagePackValue: MessagePackValue])
}
func check(_ condition: Bool, _ message: String) {
    if !condition {
        FileHandle.standardError.write(Data((message + "\n").utf8))
        exit(1)
    }
}
func peak() -> Int {
    var usage = rusage()
    check(getrusage(RUSAGE_SELF, &usage) == 0, "getrusage failed")
    return Int(usage.ru_maxrss)
}
func writeOnce(_ source: URL, _ root: URL, _ iteration: Int) throws {
    let output = root.appendingPathComponent("fields-\(iteration).msgpack")
    check(FileManager.default.createFile(atPath: output.path, contents: nil), "create failed")
    let handle = try FileHandle(forWritingTo: output)
    let writer = MessagePackStreamWriter(handle: handle)
    try writer.write(.array([.string("fields"), .uint(UInt64(iteration))]))
    try writer.writeBinaryFile(source)
    try writer.finish()
    try handle.close()
}
let root = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
defer { try? FileManager.default.removeItem(at: root) }
let source = root.appendingPathComponent("source.bin")
try Data(repeating: 0xab, count: 2 * 1024 * 1024).write(to: source)
try writeOnce(source, root, 100) // warm up Foundation before measuring
let before = peak()
for iteration in 0..<24 {
    try autoreleasepool {
        try writeOnce(source, root, iteration)
    }
}
let delta = peak() - before
print("streaming writer peak growth in bytes: \(delta)")
check(delta < 24 * 1024 * 1024, "streaming writer retained payload-sized allocations")
''')
            binary = Path(temp) / "probe"
            subprocess.run(["swiftc", "-O", ROOT / "Sources/RNSAPI/Util/MsgPack.swift",
                            main, "-o", binary], check=True)
            result = subprocess.run([binary], capture_output=True, text=True, timeout=90)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            print(result.stdout)
    def test_stamp_unowned_never_deserializes_payload(self):
        src = (ROOT / "Sources/Shared/OutboxQueue.swift").read_text()
        body = src[src.index("public func stampUnowned"):src.index("/// Full snapshot for inspection")]
        self.assertNotIn("JSONDecoder", body, "stampUnowned must not decode frames")
        self.assertNotIn("JSONEncoder", body, "stampUnowned must not re-encode frames")
        self.assertIn("sourceIdentityHashHex", body)

    def test_live_send_validates_identity_before_dispatch(self):
        engine = (ROOT / "Sources/RNSHost/PythonNodeEngine.swift").read_text()
        body = engine[engine.index("func lxmfSend("):engine.index("/// Replay any durable outbox entries")]
        dispatch = body.index('call("send_opportunistic"')
        self.assertLess(body.index("currentSourceIdentityHashHex"), dispatch,
                        "live dispatch must validate the requested identity first")
        self.assertIn("outboxReplay.queue.append", body,
                      "mismatched/unknown live sends must be durably admitted")
        self.assertIn("sourceIdentityHashHex: sourceIdentityHashHex", body)
        self.assertIn("sendId: sendId", body)

    @unittest.skipUnless(sys.platform == "darwin" and shutil.which("swiftc"), "requires macOS Swift")
    def test_full_replay_sequence_peak(self):
        """Production sequence: stampUnowned -> streaming replay -> orphan cleanup.

        Covers the regressions the replay-only probe missed: a 30 MB base64
        legacy frame migrated by stampUnowned, a >50 MB deferred backlog,
        owned/foreign entries, failed/deferred entries surviving multiple
        drains, and a queue read failure during cleanup deleting nothing.
        """
        with tempfile.TemporaryDirectory() as temp:
            main = Path(temp) / "main.swift"
            main.write_text(r'''
import Foundation
public let appGroupIdentifier = "group.invalid.test"
func check(_ condition: Bool, _ message: String) {
    if !condition {
        FileHandle.standardError.write(Data((message + "\n").utf8))
        exit(1)
    }
}
func peak() -> Int {
    var usage = rusage()
    check(getrusage(RUSAGE_SELF, &usage) == 0, "getrusage failed")
    return Int(usage.ru_maxrss)
}
let root = URL(fileURLWithPath: CommandLine.arguments[1])
let current = "aa"
let foreign = "bb"
let queue = OutboxQueue(fileURL: root.appendingPathComponent("outbox"))
let staged = AppGroupPaths.stagedFieldsDirectoryURL(containerURL: root)!
func oldFile(_ name: String) -> URL {
    let url = staged.appendingPathComponent(name)
    try! Data("x".utf8).write(to: url)
    try! FileManager.default.setAttributes(
        [.modificationDate: Date().addingTimeInterval(-8 * 24 * 60 * 60)], ofItemAtPath: url.path)
    return url
}
let referenced = oldFile("referenced.fields")
let orphan = oldFile("orphan.fields")
let recent = staged.appendingPathComponent("recent.fields")
try! Data("x".utf8).write(to: recent)
// 22.5 MB raw -> exactly 30 MB of base64 in the JSON frame.
let legacy = OutboxEntry(destHashHex: "00", content: "legacy", method: "direct",
                         fieldsData: Data(repeating: 0xab, count: 22_500_000),
                         messageHashHex: nil, sendId: nil, createdAt: 1)
check(queue.append(legacy), "legacy append failed")
check(queue.append(OutboxEntry(destHashHex: "00", content: "owned", method: "direct",
                               fieldsData: nil, messageHashHex: nil, sendId: "owned",
                               createdAt: 2, sourceIdentityHashHex: current)), "owned append failed")
check(queue.append(OutboxEntry(destHashHex: "00", content: "foreign", method: "direct",
                               fieldsData: nil, messageHashHex: nil, sendId: "foreign",
                               createdAt: 3, sourceIdentityHashHex: foreign)), "foreign append failed")
check(queue.append(OutboxEntry(destHashHex: "00", content: "staged", method: "direct",
                               fieldsData: nil, messageHashHex: nil, sendId: "staged",
                               createdAt: 4, stagedFile: try! StagedFileReference(
                                   fileName: "referenced.fields", length: 1),
                               sourceIdentityHashHex: current)), "staged append failed")
let deferredData = Data(repeating: 0xcd, count: 256 * 1024)
for i in 0..<300 {
    autoreleasepool {
        check(queue.append(OutboxEntry(destHashHex: "00", content: "deferred", method: "direct",
                                       fieldsData: deferredData, messageHashHex: nil,
                                       sendId: "deferred-\(i)", createdAt: Double(10 + i),
                                       sourceIdentityHashHex: current)), "deferred append failed")
    }
}
// Migration: only the unowned legacy frame is stamped; owned and foreign
// entries keep their identity. One frame at a time, never the whole queue.
let stampBefore = peak()
check(queue.stampUnowned(sourceIdentityHashHex: current) == 1, "stamp count wrong")
let stampDelta = peak() - stampBefore
print("stamp peak growth in bytes:", stampDelta)
// stampUnowned decodes at most one frame at a time and copies owned frames
// in 64 KiB chunks, so growth beyond the warm peak (which already paid for
// one full encode of the 30 MB base64 frame during append) is single-frame
// decode/encode churn, independent of queue size. 32 MiB stays well below
// the NE 50 MB budget.
check(stampDelta < 32 * 1024 * 1024, "stampUnowned peak grew by \(stampDelta) bytes")
func drain() throws -> (Bool, StagedReferenceStore, Bool) {
    let store = try! StagedReferenceStore(containerURL: root)
    var incomplete = false
    let pending = try queue.replay(
        large: { _ in .retry },
        onStagedFile: { _ = store.record($0) },
        onIncompleteScan: { incomplete = true },
        confirm: { entry in
            if entry.sourceIdentityHashHex == foreign { return .held }
            if entry.sendId?.hasPrefix("deferred-") == true { return .retry }
            return .confirmed
        })
    return (pending, store, incomplete)
}
let replayBefore = peak()
do {
    let (pending, store, incomplete) = try drain()
    check(pending, "deferred backlog must keep the retry loop alive")
    check(!incomplete, "complete scan must not flag incomplete")
    check(store.contains("referenced.fields"), "staged reference not recorded in disk-backed store")
    check(!store.contains("orphan.fields"), "unreferenced file recorded in disk-backed store")
    // Failed/deferred and foreign entries survive repeated drains.
    for _ in 0..<2 {
        let (again, _, _) = try drain()
        check(again, "deferred backlog must survive repeated drains")
    }
    // Orphan cleanup only after a complete scan.
    AppGroupPaths.cleanupStaleStagedFields(containerURL: root, referenceStore: store)
    store.remove()
    check(FileManager.default.fileExists(atPath: referenced.path), "referenced staged file deleted")
    check(!FileManager.default.fileExists(atPath: orphan.path), "old orphan staged file kept")
    check(FileManager.default.fileExists(atPath: recent.path), "recent staged file deleted")
    // Measure the peak before any pending() reads: each pending() decodes
    // the whole queue (including the 30 MB legacy frame) and would inflate
    // the peak with the test's own allocations, not replay's.
    let replayDelta = peak() - replayBefore
    print("replay+cleanup peak growth in bytes:", replayDelta)
    check(replayDelta < 24 * 1024 * 1024, "replay peak grew by \(replayDelta) bytes")
    check(queue.pending().count == 303, "survivors after drains: \(queue.pending().count)")
    check(queue.pending().first?.sourceIdentityHashHex == current, "legacy frame not stamped")
} catch {
    check(false, "replay sequence failed: \(error)")
}
// Queue read failure during cleanup: a directory at the queue path makes
// the stream throw, so cleanup must not run and nothing is deleted.
let root2 = URL(fileURLWithPath: CommandLine.arguments[2])
let staged2 = AppGroupPaths.stagedFieldsDirectoryURL(containerURL: root2)!
let orphan2 = staged2.appendingPathComponent("orphan2.fields")
try! Data("x".utf8).write(to: orphan2)
try! FileManager.default.setAttributes(
    [.modificationDate: Date().addingTimeInterval(-8 * 24 * 60 * 60)], ofItemAtPath: orphan2.path)
let badURL = root2.appendingPathComponent("outbox")
try! FileManager.default.createDirectory(at: badURL, withIntermediateDirectories: true)
let badQueue = OutboxQueue(fileURL: badURL)
do {
    _ = try badQueue.replay(large: { _ in .retry }, confirm: { _ in .retry })
    check(false, "replay over a directory queue path must throw")
} catch {
    // Mirrors replayOutbox: a failed stream must not reach cleanup.
}
check(FileManager.default.fileExists(atPath: orphan2.path), "queue read failure deleted staged files")
print("full replay sequence ok")
''')
            binary = Path(temp) / "probe"
            shared = ROOT / "Sources/Shared"
            subprocess.run(["swiftc", "-O", shared / "OutboxEntry.swift",
                            shared / "OutboxQueue.swift", shared / "AppGroupPaths.swift",
                            main, "-o", binary], check=True)
            result = subprocess.run([binary, Path(temp) / "root", Path(temp) / "root2"],
                                   capture_output=True, text=True, timeout=120)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            print(result.stdout)

    @unittest.skipUnless(sys.platform == "darwin" and shutil.which("swiftc"), "requires macOS Swift")
    def test_stamp_unowned_count_by_size_peak(self):
        """Migration peak across staged-entry counts and payload sizes.

        One unowned legacy frame (1, 10, or 30 MB of base64) plus 100, 1000,
        or 3000 owned staged entries. stampUnowned decodes at most one frame
        at a time and copies owned frames in 64 KiB chunks, so peak growth
        must stay bounded by the single largest frame -- never by the staged
        count -- and every combination must stay well below the NE 50 MB
        budget.
        """
        with tempfile.TemporaryDirectory() as temp:
            main = Path(temp) / "main.swift"
            main.write_text(r'''
import Foundation
public let appGroupIdentifier = "group.invalid.test"
func check(_ condition: Bool, _ message: String) {
    if !condition {
        FileHandle.standardError.write(Data((message + "\n").utf8))
        exit(1)
    }
}
func peak() -> Int {
    var usage = rusage()
    check(getrusage(RUSAGE_SELF, &usage) == 0, "getrusage failed")
    return Int(usage.ru_maxrss)
}
let count = Int(CommandLine.arguments[1])!
let rawBytes = Int(CommandLine.arguments[2])!
let queue = OutboxQueue(fileURL: URL(fileURLWithPath: CommandLine.arguments[3]))
let current = "aa"
// One unowned legacy frame; rawBytes is chosen so the base64 frame is
// exactly 1, 10, or 30 MB.
let legacy = OutboxEntry(destHashHex: "00", content: "legacy", method: "direct",
                         fieldsData: Data(repeating: 0xab, count: rawBytes),
                         messageHashHex: nil, sendId: nil, createdAt: 1)
check(queue.append(legacy), "legacy append failed")
for i in 0..<count {
    autoreleasepool {
        check(queue.append(OutboxEntry(destHashHex: "00", content: "staged", method: "direct",
                                       fieldsData: nil, messageHashHex: nil,
                                       sendId: "staged-\(i)", createdAt: Double(2 + i),
                                       stagedFile: try! StagedFileReference(
                                           fileName: "staged-\(i).fields", length: 1),
                                       sourceIdentityHashHex: current)), "staged append failed")
    }
}
let before = peak()
check(queue.stampUnowned(sourceIdentityHashHex: current) == 1,
      "stamp count wrong for count=\(count) raw=\(rawBytes)")
let delta = peak() - before
print("count:", count, "raw bytes:", rawBytes, "stamp peak growth in bytes:", delta)
// Bound scales with the single largest frame, never with count: 8 MiB
// headroom over the base64 frame, capped at 32 MiB so every combination
// stays well below the NE 50 MB budget.
let base64Bytes = ((rawBytes + 2) / 3) * 4
let bound = min(32 * 1024 * 1024, max(8 * 1024 * 1024, base64Bytes + 8 * 1024 * 1024))
check(delta < bound, "stampUnowned peak grew by \(delta) bytes (bound \(bound)) for count=\(count) raw=\(rawBytes)")
// Verify after measuring: pending() decodes the whole queue.
let pending = queue.pending()
check(pending.count == count + 1, "survivors after stamp: \(pending.count)")
check(pending.first?.sourceIdentityHashHex == current, "legacy frame not stamped")
check(pending.last?.stagedFile?.fileName == "staged-\(count - 1).fields", "staged reference lost")
print("stamp count x size ok")
''')
            binary = Path(temp) / "probe"
            shared = ROOT / "Sources/Shared"
            subprocess.run(["swiftc", "-O", shared / "OutboxEntry.swift",
                            shared / "OutboxQueue.swift", main, "-o", binary], check=True)
            # rawBytes chosen so the base64 frame is exactly 1, 10, or 30 MB.
            for count in (100, 1000, 3000):
                for raw_bytes in (750_000, 7_500_000, 22_500_000):
                    result = subprocess.run(
                        [binary, str(count), str(raw_bytes),
                         str(Path(temp) / f"queue-{count}-{raw_bytes}")],
                        capture_output=True, text=True, timeout=120)
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    print(result.stdout)

    def test_node_uses_streaming_path(self):
        engine = (ROOT / "Sources/RNSHost/PythonNodeEngine.swift").read_text()
        self.assertIn("outboxReplay.queue.replay(", engine)
        self.assertNotIn(".pendingReplays()", engine)
        # Production order: migrate unowned entries before the streaming pass.
        self.assertLess(engine.index("stampUnowned(sourceIdentityHashHex: current)"),
                        engine.index("outboxReplay.queue.replay("))

    def test_replay_identity_gate_fails_closed(self):
        engine = (ROOT / "Sources/RNSHost/PythonNodeEngine.swift").read_text()
        # One shared fail-closed gate, applied to both dispatch paths.
        self.assertIn("static func isReplayHeld(", engine)
        self.assertIn("guard let current = currentSourceIdentityHashHex else { return true }", engine)
        self.assertEqual(engine.count("Self.isReplayHeld(sourceIdentityHashHex:"), 2,
                         "large/staged and confirm callbacks must both gate on the running identity")
        # The gate must precede every Python dispatch in replayOutbox.
        replay = engine[engine.index("func replayOutbox()"):]
        self.assertLess(replay.index("isReplayHeld(sourceIdentityHashHex: source"),
                         replay.index('call("send_outbox_frame"'))
        self.assertLess(replay.index("isReplayHeld(sourceIdentityHashHex: entry.sourceIdentityHashHex"),
                         replay.index("lxmfSend("))
        # The old permissive guard (unknown running identity dispatched) is gone.
        self.assertNotIn("if let source, let current = self.currentSourceIdentityHashHex, source != current", engine)
        self.assertNotIn("if let source = entry.sourceIdentityHashHex,\n                   let current = self.currentSourceIdentityHashHex, source != current", engine)

    def test_identity_cache_cleared_on_lifecycle_transitions(self):
        engine = (ROOT / "Sources/RNSHost/PythonNodeEngine.swift").read_text()
        stop_body = engine[engine.index("func stop()"):engine.index("func releaseLeaseForBackground()")]
        self.assertIn("currentSourceIdentityHashHex = nil", stop_body,
                      "stop() must clear the cached identity so a restart cannot resurrect it")
        start_body = engine[engine.index("func start("):engine.index("func armReplayRetry()")]
        self.assertIn("currentSourceIdentityHashHex = nil", start_body,
                      "start() must clear the cached identity before re-establishing it")
        self.assertLess(start_body.index("currentSourceIdentityHashHex = nil"),
                        start_body.index("currentSourceIdentityHashHex = hash"),
                        "a failed identity lookup during restart must leave the cache nil, not stale")

    def test_python_send_lock_validates_source_identity(self):
        bridge = (ROOT / "app" / "rns_bridge.py").read_text()
        # The expected identity must be threaded through every send entry point.
        self.assertIn("expected_source_identity_hash_hex", bridge)
        self.assertIn("def send_opportunistic(", bridge)
        self.assertIn("def send_fields_file(", bridge)
        self.assertIn("def send_outbox_frame(", bridge)
        # Validation happens inside the send lock, immediately before the
        # local destination is selected, so a stop/restart identity switch
        # cannot slip between admission and dispatch.
        send = bridge[bridge.index("def send_opportunistic("):]
        send = send[:send.index("\n        local_dest = _state[\"destination\"]")]
        lock_block = send[send.index("    with _lock:"):]
        self.assertIn("expected_source_identity_hash_hex", lock_block)
        self.assertIn('"identity-mismatch"', lock_block)
        self.assertIn("if expected_source_identity_hash_hex:", lock_block)
        # Both wrappers forward the expectation to send_opportunistic.
        fields = bridge[bridge.index("def send_fields_file("):bridge.index("def send_opportunistic(")]
        self.assertIn("expected_source_identity_hash_hex", fields)
        frame = bridge[bridge.index("def send_outbox_frame("):bridge.index("def send_fields_file(")]
        self.assertIn("expected_source_identity_hash_hex", frame)

    def test_engine_admits_identity_mismatch_and_rearms_replay(self):
        engine = (ROOT / "Sources/RNSHost/PythonNodeEngine.swift").read_text()
        # Live dispatch passes the expected identity to Python for both ops.
        self.assertIn('"expected_source_identity_hash_hex": sourceIdentityHashHex ?? ""', engine)
        # Replay large/staged dispatch re-validates inside Python's send lock.
        self.assertIn('args["expected_source_identity_hash_hex"] = source ?? ""', engine)
        # A live identity mismatch is durably admitted by the engine and the
        # retry worker is re-armed, so the proxy need not wake replay.
        lxmf = engine[engine.index("func lxmfSend("):engine.index("private static func removeReplayStagedFile")]
        self.assertIn('"identity-mismatch"', lxmf)
        self.assertIn("outboxReplay.queue.append(entry)", lxmf)
        self.assertIn("armReplayRetry()", lxmf)
        self.assertLess(lxmf.index("outboxReplay.queue.append(entry)"),
                        lxmf.index("armReplayRetry()"))
        # An unknown running identity after refresh keeps the retry worker
        # alive even when the outbox is empty, so a later durable admission
        # is picked up without a restart.
        replay = engine[engine.index("func replayOutbox()"):]
        self.assertIn("if currentSourceIdentityHashHex == nil { return true }", replay)
    def test_cleanup_collects_references_during_streaming(self):
        engine = (ROOT / "Sources/RNSHost/PythonNodeEngine.swift").read_text()
        # Cleanup must never materialize the whole queue to learn which
        # staged files are still referenced.
        self.assertNotIn("outboxReplay.queue.pending()", engine)
        self.assertNotIn(".queue.pending()", engine)
        # References are recorded as frames stream: from the Python header
        # for large/staged frames and from decoded entries for confirm.
        self.assertIn('header["staged_file"]', engine)
        self.assertIn("entry.stagedFile?.fileName", engine)
        self.assertIn("onStagedFile:", engine)
        self.assertIn("onIncompleteScan:", engine)
        # References go to a disk-backed store, never an in-memory Set.
        self.assertNotIn("var referencedFileNames: Set<String>", engine)
        self.assertNotIn("referencedFileNames.insert", engine)
        self.assertIn("StagedReferenceStore", engine)
        self.assertIn(".record(", engine)
        # Cleanup runs only when the reference scan completed; a failed
        # stream (catch) must not reach it.
        self.assertIn("if referenceScanComplete", engine)
        self.assertIn("referenceStore: referenceStore", engine)
        queue = (ROOT / "Sources/Shared/OutboxQueue.swift").read_text()
        self.assertIn("onStagedFile?(stagedFile.fileName)", queue)
        self.assertIn("onIncompleteScan?()", queue)
        paths = (ROOT / "Sources/Shared/AppGroupPaths.swift").read_text()
        cleanup = paths[paths.index("public static func cleanupStaleStagedFields("):]
        cleanup = cleanup[:cleanup.index("\n    /// Resolve a staged reference")]
        # Cleanup must enumerate the staging directory incrementally and
        # consult the disk-backed store, never materialize the full listing
        # or a full in-memory reference set.
        self.assertIn("FileManager.default.enumerator(", cleanup)
        self.assertIn("enumerator.nextObject()", cleanup)
        self.assertNotIn("contentsOfDirectory", cleanup)
        self.assertNotIn("Set<String>", cleanup)
        self.assertIn("referenceStore.containsChecked(", cleanup)
        self.assertIn("public final class StagedReferenceStore", paths)
        self.assertIn("public func contains(_ fileName: String) -> Bool", paths)
        self.assertIn("public func record(_ fileName: String) -> Bool", paths)

    @unittest.skipUnless(sys.platform == "darwin" and shutil.which("swiftc"), "requires macOS Swift")
    def test_staged_cleanup_constant_memory(self):
        """Thousands of staged files: cleanup must not materialize the full
        directory listing or a full in-memory reference set."""
        with tempfile.TemporaryDirectory() as temp:
            main = Path(temp) / "main.swift"
            main.write_text(r'''
import Foundation
public let appGroupIdentifier = "group.invalid.test"
func check(_ condition: Bool, _ message: String) {
    if !condition {
        FileHandle.standardError.write(Data((message + "\n").utf8))
        exit(1)
    }
}
func peak() -> Int {
    var usage = rusage()
    check(getrusage(RUSAGE_SELF, &usage) == 0, "getrusage failed")
    return Int(usage.ru_maxrss)
}
let root = URL(fileURLWithPath: CommandLine.arguments[1])
let staged = AppGroupPaths.stagedFieldsDirectoryURL(containerURL: root)!
let count = 3000
let store = try! StagedReferenceStore(containerURL: root)
for i in 0..<count {
    let url = staged.appendingPathComponent("referenced-\(i).fields")
    try! Data("x".utf8).write(to: url)
    try! FileManager.default.setAttributes(
        [.modificationDate: Date().addingTimeInterval(-8 * 24 * 60 * 60)], ofItemAtPath: url.path)
    check(store.record("referenced-\(i).fields"), "record failed for referenced-\(i)")
    let orphan = staged.appendingPathComponent("orphan-\(i).fields")
    try! Data("x".utf8).write(to: orphan)
    try! FileManager.default.setAttributes(
        [.modificationDate: Date().addingTimeInterval(-8 * 24 * 60 * 60)], ofItemAtPath: orphan.path)
}
let recent = staged.appendingPathComponent("recent.fields")
try! Data("x".utf8).write(to: recent)
let before = peak()
AppGroupPaths.cleanupStaleStagedFields(containerURL: root, referenceStore: store)
store.remove()
let delta = peak() - before
print("cleanup peak growth in bytes:", delta)
check(delta < 8 * 1024 * 1024, "cleanup peak grew by \(delta) bytes")
for i in 0..<count {
    check(FileManager.default.fileExists(atPath: staged.appendingPathComponent("referenced-\(i).fields").path),
          "referenced file \(i) deleted")
    check(!FileManager.default.fileExists(atPath: staged.appendingPathComponent("orphan-\(i).fields").path),
          "old orphan file \(i) kept")
}
check(FileManager.default.fileExists(atPath: recent.path), "recent file deleted")
print("constant-memory cleanup ok")
''')
            binary = Path(temp) / "probe"
            subprocess.run(["swiftc", "-O", ROOT / "Sources/Shared/OutboxEntry.swift",
                            ROOT / "Sources/Shared/AppGroupPaths.swift",
                            main, "-o", binary], check=True)
            result = subprocess.run([binary, Path(temp) / "root"],
                                   capture_output=True, text=True, timeout=120)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            print(result.stdout)

    def test_live_dispatch_uses_bounded_file_fields(self):
        dispatcher = (ROOT / "Sources/RNSHost/NodeCommandDispatcher.swift").read_text()
        self.assertNotIn("OutboxEntry.hex(fieldsData)", dispatcher)
        self.assertIn("withLiveFieldsFile(fieldsData)", dispatcher)
        self.assertIn("maxLiveFieldsBytes", dispatcher)
        engine = (ROOT / "Sources/RNSHost/PythonNodeEngine.swift").read_text()
        self.assertIn('call("send_fields_file"', engine)
