"""Isolate macOS peak RSS from the XCTest host and its other allocations."""
import os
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
let queue = OutboxQueue(name: UUID().uuidString)
let data = Data(repeating: 0xab, count: 256 * 1024)
for i in 0..<192 {
    autoreleasepool {
        queue.append(OutboxEntry(destHashHex: "00", content: "test", method: "direct",
                                 fieldsData: data, messageHashHex: nil, sendId: String(i), createdAt: 0))
    }
}
func peak() -> Int {
    var usage = rusage()
    precondition(getrusage(RUSAGE_SELF, &usage) == 0)
    return Int(usage.ru_maxrss)
}
let before = peak()
let large = OutboxEntry.hex(Data(repeating: 0x7f, count: 2 * 1024 * 1024))
precondition(large.utf8.count == 4194304 && large.hasPrefix("7f"))
var seen = 0
try queue.replay(admit: { _ in true }) { entry in
    precondition(entry.sendId == String(seen))
    let hex = OutboxEntry.hex(entry.fieldsData!)
    precondition(hex.utf8.count == data.count * 2 && hex.hasSuffix("abab"))
    seen += 1
    return seen % 2 == 0
}
let delta = peak() - before
print("192 frames, peak growth in bytes:", delta)
precondition(seen == 192 && delta < 24 * 1024 * 1024)
''')
            binary = Path(temp) / "probe"
            shared = ROOT / "Sources/Shared"
            subprocess.run(["swiftc", "-O", shared / "OutboxEntry.swift",
                            shared / "OutboxQueue.swift", main, "-o", binary], check=True)
            subprocess.run([binary], check=True, timeout=90, env={**os.environ, "TMPDIR": temp})

    def test_node_uses_streaming_path(self):
        engine = (ROOT / "Sources/RNSHost/PythonNodeEngine.swift").read_text()
        self.assertIn("outboxReplay.queue.replay(", engine)
        self.assertNotIn(".pendingReplays()", engine)
