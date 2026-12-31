//
//  OutboxQueue.swift
//  Columba Shared (compiled into BOTH ColumbaApp and ColumbaNetworkExtension)
//
//  Track A5c — the durable App-Group outbox for the proxied send path.
//
//  In background hosting the app composes outbound LXMF messages but does NOT own a
//  local node — it marshals each send to the NE over `ProxyIPC`
//  (`ProxyRnsBackend.sendLxmfMessage`). When the NE is stopped / unreachable that
//  round-trip fails, and without persistence the message would be silently
//  dropped. This file is the durable buffer that prevents that loss:
//
//    • ENQUEUE (app side, `ProxyRnsBackend`): on an IPC failure (nil reply, or the
//      NE answering `.error` / `.unsupported`, i.e. the NE did NOT accept the
//      send) the proxy appends an `OutboxEntry` here. A successful append is
//      reported as `.queued`; a failed append is reported as a send failure.
//
//    • DRAIN (NE side, `PythonNodeEngine.replayOutbox` at node start and after
//      a durable-admission wake-up): once the in-NE Python node is fully up
//      (transport + router + delivery destination), it drains the queue and
//      replays each entry through `lxmfSend(...)`, which
//      marshals into `rns_bridge.send_opportunistic`. The send is then packed +
//      signed + queued by the Python LXMF layer exactly as a live IPC send would
//      have been.
//
//  ── DURABILITY MODEL ─────────────────────────────────────────────────────────
//  This MIRRORS `SharedFrameQueue` exactly: an append-only file in the App-Group
//  container, each record length-framed (`[4-byte big-endian length][payload]`),
//  guarded by a POSIX `flock`-style advisory lock on a sibling `.lock` file so the
//  app (appending) and the NE (draining) never corrupt the file when they touch it
//  concurrently. The payload here is the JSON encoding of one `OutboxEntry` (vs.
//  `SharedFrameQueue`'s raw frame bytes + interface tag). `drainAll()` is the
//  read-all-and-clear analogue of `readAllAndClear()`.
//
//  ── COLLISION RULE (HARD) ────────────────────────────────────────────────────
//  This file imports ONLY Foundation. It is linked into BOTH targets (like
//  `SharedFrameQueue` / `ExtensionDiagLog` / `AppGroupPaths` / `ProxyIPC`), so it
//  MUST NOT pull in RNSAPI / ReticulumSwift / LXMFSwift — none of which are even
//  linked into the NE. An `OutboxEntry` therefore carries ONLY already-serialized
//  scalars / `Data` (the same shape `ProxyRequest.lxmfSend` crosses the seam with),
//  never a protocol object. The enqueue site (`ProxyRnsBackend`, imports RNSAPI
//  only) and the drain site (`PythonNodeEngine`, imports Foundation/Security only)
//  both keep their own import sets; this Foundation-only seam is what lets them
//  share the queue without either gaining the other's imports.
//

import Foundation

// MARK: - OutboxQueue

public enum OutboxQueueError: Error, LocalizedError, Equatable {
    case sharedStorageUnavailable

    public var errorDescription: String? {
        "The shared App Group outbox is unavailable."
    }
}

/// Durable App-Group queue of pending outbound LXMF sends. The app appends on an
/// IPC failure. The node streams a snapshot and prunes confirmed frames.
///
/// Direct structural mirror of `SharedFrameQueue`: a length-framed append-only
/// file in the App-Group container, made thread- AND process-safe by a POSIX
/// advisory lock on a sibling `.lock` file. The only differences are that each
/// record's payload is the JSON of one `OutboxEntry` (so there is no per-record
/// interface tag, hence a 4-byte header rather than 5) and that the read API is
/// named `drainAll()` and returns `[OutboxEntry]`.
///
/// `@unchecked Sendable` for the same reason as `SharedFrameQueue`: the only stored
/// state is the immutable `fileURL`; all mutation is serialized under the file
/// lock.
public final class OutboxQueue: @unchecked Sendable {

    // MARK: - Constants

    /// Default file name in the App-Group container holding the durable outbox.
    public static let defaultFileName = "outbox"

    /// Header size: 4 bytes big-endian length (no interface tag, unlike
    /// `SharedFrameQueue`'s 5-byte header).
    private static let headerSize = 4

    // MARK: - Properties

    /// Path to the outbox file in the shared container.
    private let fileURL: URL

    // MARK: - Initialization

    /// Create the outbox queue in the given App-Group container.
    ///
    /// - Parameters:
    ///   - appGroupIdentifier: The App-Group identifier (defaults to the shared
    ///     `appGroupIdentifier` constant both targets already use).
    ///   - name: File name within the container. Defaults to `defaultFileName`
    ///     (`"outbox"`). Each name gets its own backing file + its own `.lock` file.
    /// - Throws: `sharedStorageUnavailable` when the App Group container cannot be resolved.
    public init(appGroupIdentifier: String = appGroupIdentifier, name: String = OutboxQueue.defaultFileName) throws {
        #if DEBUG
        if let testDirectory = AppGroupPaths.startupMemoryTestDirectory,
           FileManager.default.containerURL(forSecurityApplicationGroupIdentifier: appGroupIdentifier)
            == AppGroupPaths.containerURL() {
            self.fileURL = testDirectory.appendingPathComponent(name)
            return
        }
        #endif
        guard let containerURL = FileManager.default.containerURL(
            forSecurityApplicationGroupIdentifier: appGroupIdentifier
        ) else {
            throw OutboxQueueError.sharedStorageUnavailable
        }
        self.fileURL = containerURL.appendingPathComponent(name)
    }

    /// Explicit backing file for hermetic probes without App Group entitlements.
    init(fileURL: URL) {
        self.fileURL = fileURL
    }

    // MARK: - Public API

    /// Append one pending send to the durable outbox (called by the app on an IPC
    /// failure). Thread- and process-safe via the POSIX file lock; concurrent
    /// appenders are serialized by the lock.
    ///
    /// Preserve the existing JSON frame format without making a second
    /// attachment-sized allocation. The caller already owns the source data.
    ///
    /// - Returns: `true` only when the entry was written under the interprocess
    ///   lock; `false` for lock, file-open, repair, or write failures.
    @discardableResult
    public func append(_ entry: OutboxEntry) -> Bool {
        do {
            return try withFileLock {
                if !FileManager.default.fileExists(atPath: fileURL.path) {
                    guard FileManager.default.createFile(atPath: fileURL.path, contents: nil) else {
                        return false
                    }
                }
                guard let file = try? FileHandle(forUpdating: fileURL) else { return false }
                defer { try? file.close() }
                let start = try repairTailLocked(file)
                do {
                    try file.write(contentsOf: Data(repeating: 0xff, count: Self.headerSize))
                    try writeEntry(entry, to: file)
                    let end = try file.offset()
                    guard end >= start + 4,
                          var size = UInt32(exactly: end - start - 4)?.bigEndian,
                          size != UInt32.max else {
                        throw CocoaError(.fileWriteUnknown)
                    }
                    try file.seek(toOffset: start)
                    try file.write(contentsOf: withUnsafeBytes(of: &size) { Data($0) })
                    return true
                } catch {
                    try? file.truncate(atOffset: start)
                    return false
                }
            }
        } catch {
            return false
        }
    }

    /// Only a writer holding the lock can finish a frame. Skip payloads and
    /// truncate a torn header, placeholder or short payload before any new
    /// append. Replay takes the same clean boundary so concurrent appends
    /// always start at or beyond the end of its snapshot.
    private func repairTailLocked(_ file: FileHandle) throws -> UInt64 {
        let end = try file.seekToEnd()
        var offset: UInt64 = 0
        while offset + 4 <= end {
            var word: UInt32 = 0
            guard Darwin.pread(file.fileDescriptor, &word, 4, off_t(offset)) == 4 else {
                // An I/O error is not evidence that the tail was interrupted.
                throw CocoaError(.fileReadUnknown)
            }
            let size = UInt32(bigEndian: word)
            let next = offset + 4 + UInt64(size)
            guard size != UInt32.max, next <= end else { break }
            offset = next
        }
        if offset != end {
            try file.truncate(atOffset: offset)
            try file.seek(toOffset: offset)
        }
        return offset
    }

    private func writeEntry(_ entry: OutboxEntry, to file: FileHandle) throws {
        var header: [String: Any] = [
            "destHashHex": entry.destHashHex, "method": entry.method, "createdAt": entry.createdAt
        ]
        header["sendId"] = entry.sendId
        header["messageHashHex"] = entry.messageHashHex
        header["failureFallbackMethod"] = entry.failureFallbackMethod
        header["sourceIdentityHashHex"] = entry.sourceIdentityHashHex
        var data = try JSONSerialization.data(withJSONObject: header)
        data.removeLast() // extend the object with the two variable-sized values
        data.append(Data(",\"content\":\"".utf8))
        try file.write(contentsOf: data)
        let scalars = entry.content.unicodeScalars
        var start = scalars.startIndex
        while start != scalars.endIndex {
            let end = scalars.index(start, offsetBy: 8192, limitedBy: scalars.endIndex) ?? scalars.endIndex
            try autoreleasepool {
                let encoded = try JSONEncoder().encode(String(scalars[start..<end]))
                try file.write(contentsOf: encoded.dropFirst().dropLast())
            }
            start = end
        }
        if let staged = entry.stagedFile {
            // The reference is small JSON metadata; the payload remains in the
            // App-Group staged file until replay confirms the send.
            try file.write(contentsOf: Data("\",\"stagedFile\":".utf8))
            try file.write(contentsOf: try JSONEncoder().encode(staged))
            try file.write(contentsOf: Data("}".utf8))
        } else {
            if let fields = entry.fieldsData {
                // Legacy inline entries remain decodable. New live sends use
                // stagedFile above and never take this base64 path.
                try file.write(contentsOf: Data("\",\"fieldsData\":\"".utf8))
                // A multiple of three keeps padding confined to the final chunk.
                let step = 48 * 1024
                for index in stride(from: fields.startIndex, to: fields.endIndex, by: step) {
                    try autoreleasepool {
                        let bytes = fields[index..<min(index + step, fields.endIndex)]
                        try file.write(contentsOf: bytes.base64EncodedData())
                    }
                }
            }
            try file.write(contentsOf: Data("\"}".utf8))
        }
    }

    /// Read every pending entry and clear the queue (called by the NE once its node
    /// is up). Atomically reads all records and truncates the file under the lock,
    /// so an `append` racing the drain either lands fully before the read or fully
    /// after the truncate — never half-consumed.
    ///
    /// Malformed / truncated tail records are skipped (parsing stops), matching
    /// `SharedFrameQueue.readAllAndClear`; a record whose JSON fails to decode is
    /// skipped individually but parsing continues past it.
    ///
    /// - Returns: All decoded entries in append order, possibly empty.
    public func drainAll() -> [OutboxEntry] {
        do {
            return try withFileLock {
                let entries = readAllLocked()
                // Truncate the file (read-all-and-clear).
                try? Data().write(to: fileURL, options: .atomic)
                return entries
            }
        } catch {
            return []
        }
    }

    enum ReplayOutcome {
        case confirmed, retry, unreadable
        /// Owned by another identity: retain the entry but do not keep the
        /// retry loop alive (it will be replayed when that identity returns).
        case held
    }

    /// A borrowed descriptor is valid only for the synchronous callback.
    /// Large JSON frames stay on disk and the node reads them with pread.
    struct Frame {
        let descriptor: Int32
        let offset: UInt64
        let length: Int
    }

    /// Stream a stable prefix outside the append lock. Return whether there
    /// is retryable work. Corrupt bytes alone never keep the timer alive.
    ///
    /// `onStagedFile` fires as each small staged entry is decoded, before its
    /// `large` callback, so callers can collect only file names while
    /// streaming instead of materializing the whole queue afterwards.
    /// `onIncompleteScan` fires when the stream cannot be trusted to have
    /// seen every entry (an undecodable frame, or appends landing after the
    /// snapshot); callers must not act on a partial reference set.
    @discardableResult
    func replay(large: (Frame) -> ReplayOutcome,
                onStagedFile: ((String) -> Void)? = nil,
                onIncompleteScan: (() -> Void)? = nil,
                confirm: (OutboxEntry) -> ReplayOutcome) throws -> Bool {
        let snapshot = try withFileLock { () -> (FileHandle, UInt64)? in
            guard FileManager.default.fileExists(atPath: fileURL.path) else { return nil }
            let file = try FileHandle(forUpdating: fileURL)
            return (file, try repairTailLocked(file))
        }
        guard let (input, end) = snapshot else { return false }
        let temporary = fileURL.appendingPathExtension(UUID().uuidString)
        var output: FileHandle?
        defer {
            try? input.close()
            try? output?.close()
            if output != nil { try? FileManager.default.removeItem(at: temporary) }
        }
        func writer() throws -> FileHandle {
            if let output { return output }
            guard FileManager.default.createFile(atPath: temporary.path, contents: nil)
            else { throw CocoaError(.fileWriteUnknown) }
            let file = try FileHandle(forWritingTo: temporary)
            output = file
            return file
        }
        var retry = false
        var offset: UInt64 = 0
        var retainedStart: UInt64 = 0
        while offset + 4 <= end {
            let length: Int = try autoreleasepool {
                try input.seek(toOffset: offset)
                guard let header = try input.read(upToCount: 4), header.count == 4 else {
                    throw CocoaError(.fileReadCorruptFile)
                }
                return header.reduce(0) { ($0 << 8) | Int($1) }
            }
            let next = offset + 4 + UInt64(length)
            guard next <= end else { throw CocoaError(.fileReadCorruptFile) }
            let outcome = try autoreleasepool { () throws -> ReplayOutcome in
                if length > 64 * 1024 {
                    return large(Frame(descriptor: input.fileDescriptor, offset: offset + 4, length: length))
                }
                guard length > 0, let bytes = try input.read(upToCount: length),
                      bytes.count == length,
                      let entry = try? JSONDecoder().decode(OutboxEntry.self, from: bytes)
                else {
                    // The frame may reference a staged file we cannot see.
                    onIncompleteScan?()
                    return .unreadable
                }
                if let stagedFile = entry.stagedFile {
                    onStagedFile?(stagedFile.fileName)
                    // The record itself is small, but its fields live in a
                    // separate file. Use the same bounded Python replay path as
                    // large legacy frames instead of hex-encoding fieldsData.
                    return large(Frame(
                        descriptor: input.fileDescriptor,
                        offset: offset + 4, length: length
                    ))
                }
                return confirm(entry)
            }
            switch outcome {
            case .confirmed:
                // Stream survivors as we go. No array of ranges or IDs grows
                // with the queue. No rewrite at all if nothing was confirmed.
                try copy(input, retainedStart..<offset, to: writer())
                retainedStart = next
            case .retry: retry = true
            case .unreadable, .held: break
            }
            offset = next
        }
        // Preserve concurrent appends after the locked snapshot boundary.
        return try withFileLock {
            let currentEnd = try input.seekToEnd()
            if currentEnd > end {
                // Appends after the snapshot were never streamed, so any
                // reference set collected above is incomplete.
                onIncompleteScan?()
            }
            if let output {
                try copy(input, retainedStart..<currentEnd, to: output)
                try output.synchronize()
                _ = try FileManager.default.replaceItemAt(fileURL, withItemAt: temporary)
            }
            return retry || currentEnd > end
        }
    }

    private func copy(_ input: FileHandle, _ range: Range<UInt64>, to output: FileHandle) throws {
        try input.seek(toOffset: range.lowerBound)
        var remaining = range.count
        while remaining > 0 {
            try autoreleasepool {
                guard let chunk = try input.read(upToCount: min(remaining, 64 * 1024)),
                      !chunk.isEmpty else { throw CocoaError(.fileReadCorruptFile) }
                try output.write(contentsOf: chunk)
                remaining -= chunk.count
            }
        }
    }

    /// Stamp every entry that has no `sourceIdentityHashHex` with the given
    /// identity, preserving order. Returns how many entries were stamped.
    /// Already-owned entries are never re-owned. Bounded streaming only: the
    /// identity key is located by scanning 64 KiB chunks and the identity is
    /// injected before the frame's closing `}` — the payload is never
    /// deserialized, so a 30 MB legacy attachment costs no full-frame decode
    /// and an already-migrated queue costs no writes at all.
    @discardableResult
    public func stampUnowned(sourceIdentityHashHex: String) -> Int {
        do {
            let snapshot = try withFileLock { () -> (FileHandle, UInt64)? in
                guard FileManager.default.fileExists(atPath: fileURL.path) else { return nil }
                let file = try FileHandle(forUpdating: fileURL)
                return (file, try repairTailLocked(file))
            }
            guard let (input, end) = snapshot else { return 0 }
            let temporary = fileURL.appendingPathExtension(UUID().uuidString)
            var output: FileHandle?
            defer {
                try? input.close()
                try? output?.close()
                if output != nil { try? FileManager.default.removeItem(at: temporary) }
            }
            func writer() throws -> FileHandle {
                if let output { return output }
                guard FileManager.default.createFile(atPath: temporary.path, contents: nil)
                else { throw CocoaError(.fileWriteUnknown) }
                let file = try FileHandle(forWritingTo: temporary)
                output = file
                return file
            }
            var stamped = 0
            var offset: UInt64 = 0
            // Delay creating the replacement file until the first unowned
            // entry is found, so an already-owned queue costs no writes.
            var prefixStart: UInt64 = 0
            while offset + 4 <= end {
                let length: Int = try autoreleasepool {
                    try input.seek(toOffset: offset)
                    guard let header = try input.read(upToCount: 4), header.count == 4 else {
                        throw CocoaError(.fileReadCorruptFile)
                    }
                    return header.reduce(0) { ($0 << 8) | Int($1) }
                }
                let next = offset + 4 + UInt64(length)
                guard next <= end else { throw CocoaError(.fileReadCorruptFile) }
                let (owned, lastByte) = length > 0
                    ? scanFrameIdentity(input, offset: offset + 4, length: length)
                    : (owned: false, lastByte: nil)
                if owned || lastByte != UInt8(ascii: "}") {
                    // Owned frames (and non-object frames) are copied raw
                    // once a replacement exists, never decoded.
                    if output != nil {
                        try copy(input, offset..<next, to: writer())
                        prefixStart = next
                    }
                    offset = next
                    continue
                }
                // Unowned JSON object: stream-copy the payload minus its
                // closing `}`, then inject the identity key.
                stamped += 1
                let out = try writer()
                if prefixStart < offset {
                    try copy(input, prefixStart..<offset, to: out)
                    prefixStart = offset
                }
                let insertion = Data(",\"sourceIdentityHashHex\":\"\(sourceIdentityHashHex)\"}".utf8)
                let newLength = UInt32(length - 1 + insertion.count)
                var header = Data(count: Self.headerSize)
                header[0] = UInt8((newLength >> 24) & 0xFF)
                header[1] = UInt8((newLength >> 16) & 0xFF)
                header[2] = UInt8((newLength >> 8) & 0xFF)
                header[3] = UInt8(newLength & 0xFF)
                try out.write(contentsOf: header)
                try copy(input, offset + 4 ..< next - 1, to: out)
                try out.write(contentsOf: insertion)
                prefixStart = next
                offset = next
            }
            if stamped == 0 { return 0 }
            return try withFileLock {
                let currentEnd = try input.seekToEnd()
                if let output {
                    try copy(input, end..<currentEnd, to: output)
                    try output.synchronize()
                    _ = try FileManager.default.replaceItemAt(fileURL, withItemAt: temporary)
                }
                return stamped
            }
        } catch {
            return 0
        }
    }

    /// Bounded scan for a top-level `"sourceIdentityHashHex"` string value.
    /// Returns whether the frame is owned and its last byte (needed to inject
    /// before the closing `}`). Reads at most 64 KiB at a time via `pread`;
    /// a key split across chunks is carried over. A key inside a JSON string
    /// value is escaped (`\"...\"`), so its following byte is never `:` and
    /// it is ignored; base64 `fieldsData` contains no quotes at all.
    private func scanFrameIdentity(_ input: FileHandle, offset: UInt64, length: Int) -> (owned: Bool, lastByte: UInt8?) {
        let needle: [UInt8] = Array("\"sourceIdentityHashHex\"".utf8)
        var carry: [UInt8] = []
        var lastByte: UInt8? = nil
        var position = offset
        var remaining = length
        while remaining > 0 {
            let count = min(remaining, 64 * 1024)
            var buffer = [UInt8](repeating: 0, count: count)
            guard Darwin.pread(input.fileDescriptor, &buffer, count, off_t(position)) == count else {
                return (owned: true, lastByte: lastByte) // unreadable: leave raw
            }
            lastByte = buffer.last
            var combined = carry
            combined.append(contentsOf: buffer)
            var pending = false
            var index = 0
            while index + needle.count <= combined.count {
                guard combined[index..<index + needle.count].elementsEqual(needle) else {
                    index += 1
                    continue
                }
                var cursor = index + needle.count
                while cursor < combined.count, combined[cursor] == 32 || combined[cursor] == 9 || combined[cursor] == 10 || combined[cursor] == 13 {
                    cursor += 1
                }
                if cursor >= combined.count {
                    carry = Array(combined[index...])
                    pending = true
                    break
                }
                guard combined[cursor] == UInt8(ascii: ":") else { index += 1; continue }
                cursor += 1
                while cursor < combined.count, combined[cursor] == 32 || combined[cursor] == 9 || combined[cursor] == 10 || combined[cursor] == 13 {
                    cursor += 1
                }
                if cursor >= combined.count {
                    carry = Array(combined[index...])
                    pending = true
                    break
                }
                if combined[cursor] == UInt8(ascii: "\"") { return (owned: true, lastByte: lastByte) }
                if combined[cursor] == UInt8(ascii: "n") { break } // null: unowned, keep scanning for last byte
                index += 1
            }
            if !pending { carry = Array(combined.suffix(32)) }
            position += UInt64(count)
            remaining -= count
        }
        return (owned: false, lastByte: lastByte)
    }

    /// Full snapshot for inspection. The node uses replay(large:confirm:).
    public func pending() -> [OutboxEntry] {
        do {
            return try withFileLock { readAllLocked() }
        } catch {
            return []
        }
    }

    /// Atomically drop every entry for which `keep` returns false, rewriting the
    /// file with the survivors in original order. The read-filter-rewrite happens
    /// in ONE locked pass, so an entry the app appends while this runs is not
    /// clobbered (the filter re-reads the fresh stream). Returns the number of
    /// entries removed.
    @discardableResult
    public func remove(where keep: (OutboxEntry) -> Bool) -> Int {
        do {
            return try withFileLock {
                let all = readAllLocked()
                let survivors = all.filter(keep)
                try? writeLocked(survivors)
                return all.count - survivors.count
            }
        } catch {
            return 0
        }
    }

    /// Decode every record in `data` (or the file) into `[OutboxEntry]` in append
    /// order. Caller must hold the file lock. Malformed / truncated tail records
    /// stop parsing; a record whose JSON fails to decode is skipped individually
    /// but parsing continues past it.
    private func readAllLocked() -> [OutboxEntry] {
        var entries: [OutboxEntry] = []
        guard FileManager.default.fileExists(atPath: fileURL.path),
              let data = try? Data(contentsOf: fileURL),
              !data.isEmpty else {
            return entries
        }

        var offset = 0
        while offset + Self.headerSize <= data.count {
            let length = Int(
                (UInt32(data[offset]) << 24) |
                (UInt32(data[offset + 1]) << 16) |
                (UInt32(data[offset + 2]) << 8) |
                UInt32(data[offset + 3])
            )
            offset += Self.headerSize

            guard offset + length <= data.count else {
                // Truncated trailing record - stop parsing.
                break
            }

            let recordData = data[offset..<(offset + length)]
            if let entry = try? JSONDecoder().decode(OutboxEntry.self, from: Data(recordData)) {
                entries.append(entry)
            }
            // A record that fails to decode is skipped, but we still advance by
            // its framed length so the rest of the stream stays parseable.
            offset += length
        }
        return entries
    }

    /// Atomically rewrite the file with exactly `entries` (length-framed, JSON),
    /// replacing any prior contents. Caller must hold the file lock.
    private func writeLocked(_ entries: [OutboxEntry]) throws {
        var out = Data()
        for entry in entries {
            guard let payload = try? JSONEncoder().encode(entry) else { continue }
            let length = UInt32(payload.count)
            var header = Data(count: Self.headerSize)
            header[0] = UInt8((length >> 24) & 0xFF)
            header[1] = UInt8((length >> 16) & 0xFF)
            header[2] = UInt8((length >> 8) & 0xFF)
            header[3] = UInt8(length & 0xFF)
            out.append(header)
            out.append(payload)
        }
        try out.write(to: fileURL, options: .atomic)
    }

    /// True if the outbox file exists and is non-empty, without reading it.
    /// Mirrors `SharedFrameQueue.hasFrames`.
    public var hasEntries: Bool {
        guard FileManager.default.fileExists(atPath: fileURL.path) else { return false }
        guard let attrs = try? FileManager.default.attributesOfItem(atPath: fileURL.path),
              let size = attrs[.size] as? UInt64 else { return false }
        return size > 0
    }

    // MARK: - File Locking

    /// Execute a closure while holding a POSIX exclusive lock on a sibling `.lock`
    /// file. A separate lock file keeps the advisory lock off the data file itself,
    /// and a separate `.lock` per queue name means the outbox never contends with
    /// the frame queues. Lock acquisition is mandatory: callers never run `body`
    /// without the interprocess lock.
    private static let processLock = NSLock()

    private func withFileLock<T>(_ body: () throws -> T) throws -> T {
        Self.processLock.lock()
        defer { Self.processLock.unlock() }
        let lockPath = fileURL.path + ".lock"

        let lockFd = Darwin.open(lockPath, O_RDWR | O_CREAT, 0o600)
        guard lockFd >= 0 else {
            throw NSError(domain: NSPOSIXErrorDomain, code: Int(errno))
        }
        defer { Darwin.close(lockFd) }

        var fl = flock()
        fl.l_type = Int16(F_WRLCK)
        fl.l_whence = Int16(SEEK_SET)
        fl.l_start = 0
        fl.l_len = 0
        guard fcntl(lockFd, F_SETLKW, &fl) == 0 else {
            throw NSError(domain: NSPOSIXErrorDomain, code: Int(errno))
        }
        defer {
            fl.l_type = Int16(F_UNLCK)
            _ = fcntl(lockFd, F_SETLK, &fl)
        }

        return try body()
    }
}
