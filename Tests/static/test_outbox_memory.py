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

    def test_node_uses_streaming_path(self):
        engine = (ROOT / "Sources/RNSHost/PythonNodeEngine.swift").read_text()
        self.assertIn("outboxReplay.queue.replay(", engine)
        self.assertNotIn(".pendingReplays()", engine)

    def test_live_dispatch_uses_bounded_file_fields(self):
        dispatcher = (ROOT / "Sources/RNSHost/NodeCommandDispatcher.swift").read_text()
        self.assertNotIn("OutboxEntry.hex(fieldsData)", dispatcher)
        self.assertIn("withLiveFieldsFile(fieldsData)", dispatcher)
        self.assertIn("maxLiveFieldsBytes", dispatcher)
        engine = (ROOT / "Sources/RNSHost/PythonNodeEngine.swift").read_text()
        self.assertIn('call("send_fields_file"', engine)
