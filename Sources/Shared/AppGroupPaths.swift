//
//  AppGroupPaths.swift
//  Columba Shared
//
//  Single source of truth for the App-Group-shared on-disk paths the app and the
//  Network Extension MUST agree on (both hosting modes). Before this file existed, the two
//  processes each computed the canonical LXMF store path independently - the app
//  in `AppServices.grdbDatabaseFilePath(for:)`, the NE via the same App-Group
//  layout - and any drift in
//  the layout meant they opened DIFFERENT GRDB files and never converged. This
//  enum is the one place that layout is defined; BOTH sides delegate here so they
//  CANNOT drift.
//
//  Layout (rooted at the App-Group container so both processes reach the same
//  files — the app's Application Support container is process-local and the NE
//  cannot see it):
//
//    <App-Group container>/Columba/python-<identityHashHex>/lxmf-swift.db   (+ -wal / -shm)
//    <App-Group container>/Columba/python-<identityHashHex>/ratchets
//
//  `identityHashHex` is the RAW identity hash (`identity.hexHash`) — NOT the
//  lxmf.delivery destination hash — exactly as `AppServices` keyed it before, so
//  the per-identity subdirectory resolves to the identical file on both sides.
//
//  This file imports ONLY Foundation and is compiled into BOTH the ColumbaApp and
//  ColumbaNetworkExtension targets (like `SharedFrameQueue` / `ExtensionDiagLog`).
//  It MUST stay free of RNSAPI so it compiles in the NE target (which does not
//  link it) and so the app's `AppServices` can use it without extra imports.
//

import Foundation

/// App-Group-shared path helper — the single source of truth for the canonical
/// LXMF store and ratchet-storage locations both the app and the Network Extension
/// open. See the file header for the exact layout and why it's centralized.
///
/// Foundation-only by contract (no Reticulum/LXMF/RNSAPI imports) so it is safe in
/// both targets.
public enum AppGroupPaths {

    private final class OutboundDraftOwnership: @unchecked Sendable {
        private let lock = NSLock()
        private var counts: [URL: Int] = [:]

        func retain(_ url: URL) {
            lock.lock()
            defer { lock.unlock() }
            let key = url.standardizedFileURL
            counts[key] = (counts[key] ?? 0) + 1
        }

        func release(_ url: URL) {
            lock.lock()
            defer { lock.unlock() }
            let key = url.standardizedFileURL
            guard let count = counts[key] else { return }
            if count == 1 {
                counts.removeValue(forKey: key)
            } else {
                counts[key] = count - 1
            }
        }

        func isActive(_ url: URL) -> Bool {
            lock.lock()
            defer { lock.unlock() }
            return counts[url.standardizedFileURL] != nil
        }
    }

    private static let outboundDraftOwnership = OutboundDraftOwnership()

    private static func removeDraftItem(_ url: URL) {
        do {
            try FileManager.default.removeItem(at: url)
        } catch {
            let nsError = error as NSError
            NSLog("Outbound draft removal failed (domain=%@ code=%d)", nsError.domain, nsError.code)
        }
    }

    /// Keep a draft alive while any open composer or in-flight send owns it.
    public static func retainOutboundDraft(_ url: URL) {
        outboundDraftOwnership.retain(url)
    }

    /// Release one composer or pending-send ownership reference.
    public static func releaseOutboundDraft(_ url: URL) {
        outboundDraftOwnership.release(url)
    }

    /// Subdirectory under the App-Group container holding all Columba state.
    private static let columbaDirectoryName = "Columba"

    /// LXMF GRDB store filename — matches the name the app previously used at the
    /// process-local path and the name the NE hardcodes, so the two converge.
    private static let lxmfDatabaseFileName = "lxmf-swift.db"

    /// Ratchet-storage filename (LXMF/Reticulum writes the ratchet state here),
    /// co-located with the GRDB store under the per-identity directory.
    private static let ratchetStorageFileName = "ratchets"

    /// Node-service v1 durable store filename (contract 5). Sits at the Columba
    /// directory ROOT (not per-identity): the node store spans all identities for
    /// the node group, unlike the per-identity LXMF GRDB store. Shared by the app
    /// (typed facade) and the NE (node owner) — both open the SAME file.
    private static let nodeServiceStoreFileName = "columba-node.db"

    /// Live outbound fields awaiting an NE descriptor handoff. These files live
    /// beside the durable stores, never in a process-local temporary directory.
    private static let stagedFieldsDirectoryName = "staged-fields"

    /// Composer-owned ordinary file attachments awaiting a send. Kept separate
    /// from staged-fields because these are source drafts, not packed IPC data.
    private static let outboundDraftsDirectoryName = "outbound-drafts"

    // MARK: - Public API

    /// The App-Group container root, or `nil` when the container is unavailable
    /// (e.g. an unsigned / simulator build with no App-Group entitlement). All the
    /// other helpers return `nil` in that case rather than silently falling back to
    /// a process-local path — a process-local path is exactly the drift this enum
    /// exists to prevent. Callers decide how to handle the `nil` (the NE logs and
    /// uses tmp; the app keeps its existing process-local path).
    public static func containerURL() -> URL? {
        FileManager.default.containerURL(
            forSecurityApplicationGroupIdentifier: appGroupIdentifier
        )
    }
    #if DEBUG
    /// DEBUG-only startup-memory smoke-test namespace. The host writes a run
    /// token to this marker; app and NE resolve the same token to an isolated
    /// App-Group directory. No live identity database or outbox is touched.
    private static let startupMemoryTestMarkerName = "startup-memory-test-active"
    private static let startupMemoryTestRootName = "startup-memory-test"

    private static func startupMemoryTestToken() -> String? {
        guard let container = containerURL(),
              let data = try? Data(contentsOf: container
                .appendingPathComponent("Library", isDirectory: true)
                .appendingPathComponent(startupMemoryTestMarkerName)),
              let token = String(data: data, encoding: .utf8)?
                .trimmingCharacters(in: .whitespacesAndNewlines),
              !token.isEmpty,
              token.allSatisfy({ $0.isLetter || $0.isNumber || $0 == "-" })
        else { return nil }
        return token
    }

    public static var startupMemoryTestDirectory: URL? {
        guard let container = containerURL(), let token = startupMemoryTestToken() else {
            return nil
        }
        let dir = container
            .appendingPathComponent("Library", isDirectory: true)
            .appendingPathComponent(startupMemoryTestRootName, isDirectory: true)
            .appendingPathComponent(token, isDirectory: true)
        try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        return dir
    }

    public static var isStartupMemoryTestActive: Bool {
        startupMemoryTestDirectory != nil
    }

    /// Called only by the DEBUG cleanup launch argument. The marker is removed
    /// first so a subsequent normal launch immediately returns to live paths.
    public static func clearStartupMemoryTestLaunch() {
        guard let container = containerURL() else { return }
        let library = container.appendingPathComponent("Library", isDirectory: true)
        // Older DEBUG builds stored replay checkpoints in UserDefaults. Remove
        // only keys scoped to the disposable test root; preserve the live
        // identity checkpoint and every user preference.
        if let defaults = UserDefaults(suiteName: appGroupIdentifier) {
            let testKeys = defaults.dictionaryRepresentation().keys.filter {
                $0.contains("/Library/startup-memory-test/")
            }
            for key in testKeys {
                defaults.removeObject(forKey: key)
            }
            defaults.synchronize()
        }
        // This root is exclusively owned by the DEBUG harness. Remove every
        // prepare/run token, not just the token in the current marker.
        try? FileManager.default.removeItem(at: library.appendingPathComponent(startupMemoryTestMarkerName))
        try? FileManager.default.removeItem(
            at: library.appendingPathComponent(startupMemoryTestRootName, isDirectory: true)
        )
    }
    #endif

    /// URL of the App-Group-shared node-service v1 durable store (contract 5)
    /// — the single shared `columba-node.db` both the app's typed facade and the
    /// NE's node owner open (the shared durable seam). Rooted at the Columba
    /// directory (not per-identity). Returns `nil` when the App-Group container
    /// is unavailable; callers handle the `nil` (the NE logs + degrades).
    public static func nodeServiceStoreURL() -> URL? {
        guard let container = containerURL() else { return nil }
        let dir = container.appendingPathComponent(columbaDirectoryName, isDirectory: true)
        try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        return dir.appendingPathComponent(nodeServiceStoreFileName)
    }

    /// URL of the App-Group-shared canonical `lxmf-swift.db` for `identityHashHex`
    /// (the raw identity hash — NOT the lxmf.delivery destination hash). Creates the
    /// intermediate `Columba/python-<hash>/` directory as a side effect. Returns
    /// `nil` if the App-Group container is unavailable.
    ///
    /// - Parameter identityHashHex: Hex of the raw identity hash (`identity.hexHash`).
    public static func lxmfDatabaseURL(identityHashHex: String) -> URL? {
        guard let dir = perIdentityDirectoryURL(identityHashHex: identityHashHex) else {
            return nil
        }
        return dir.appendingPathComponent(lxmfDatabaseFileName)
    }

    /// URL of the App-Group-shared ratchet storage for `identityHashHex`, alongside
    /// the GRDB store so all per-identity state co-locates in the shared container.
    /// Creates the intermediate directory as a side effect. Returns `nil` if the
    /// App-Group container is unavailable.
    ///
    /// - Parameter identityHashHex: Hex of the raw identity hash (`identity.hexHash`).
    public static func ratchetStorageURL(identityHashHex: String) -> URL? {
        guard let dir = perIdentityDirectoryURL(identityHashHex: identityHashHex) else {
            return nil
        }
        return dir.appendingPathComponent(ratchetStorageFileName)
    }

    /// Resolve (creating if needed) the per-identity directory
    /// `<App-Group container>/Columba/python-<identityHashHex>/`. Returns `nil` when
    /// the App-Group container is unavailable. The directory-create is best-effort
    /// (a failure here surfaces later when the store/ratchet open fails, with a
    /// clearer error than an opaque path string would give).
    ///
    /// - Parameter identityHashHex: Hex of the raw identity hash (`identity.hexHash`).
    public static func perIdentityDirectoryURL(identityHashHex: String) -> URL? {
        #if DEBUG
        if let testDirectory = startupMemoryTestDirectory { return testDirectory }
        #endif
        guard let container = containerURL() else { return nil }
        let dir = container
            .appendingPathComponent(columbaDirectoryName, isDirectory: true)
            .appendingPathComponent("python-\(identityHashHex)", isDirectory: true)
        try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        return dir
    }

    /// The App-Group-shared RNS **config** directory for `identityHashHex`.
    ///
    /// Background hosting: the Reticulum runtime lives in the Network Extension, but the RNS
    /// `config` file (interface list, transport mode, discovery) is derived by the
    /// app from the user's `InterfaceEntity` records. The app writes it here - a
    /// SHARED path both processes can reach - and the NE's in-NE Python RNS engine
    /// reads `<dir>/config` when it brings the node up. Before this helper the app
    /// wrote the config to its process-local Application Support, which the NE
    /// cannot see, so a Python RNS node in the NE had no config to load.
    ///
    /// This is the SAME per-identity directory as `lxmfDatabaseURL` /
    /// `ratchetStorageURL` (the `Columba/python-<hash>/` subdir), so the config
    /// file, the identity blob, and the LXMF store all co-locate per identity.
    /// Returns `nil` when the App-Group container is unavailable.
    public static func rnsConfigDirectoryURL(identityHashHex: String) -> URL? {
        perIdentityDirectoryURL(identityHashHex: identityHashHex)
    }

    /// Directory holding packed outbound fields staged for live IPC. Passing a
    /// container explicitly is important for tests and for callers that already
    /// know the App Group is unavailable: nil never triggers a temporary fallback.
    public static func stagedFieldsDirectoryURL(containerURL: URL?) -> URL? {
        guard let containerURL else { return nil }
        let dir = containerURL
            .appendingPathComponent(columbaDirectoryName, isDirectory: true)
            .appendingPathComponent(stagedFieldsDirectoryName, isDirectory: true)
        try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        return dir
    }

    /// Directory holding composer-owned ordinary file attachments. The app
    /// copies a security-scoped import here so the draft remains readable after
    /// the picker callback releases its security-scoped access.
    public static func outboundDraftDirectoryURL(containerURL: URL? = nil) -> URL? {
        guard let container = containerURL ?? AppGroupPaths.containerURL() else { return nil }
        let dir = container
            .appendingPathComponent(columbaDirectoryName, isDirectory: true)
            .appendingPathComponent(outboundDraftsDirectoryName, isDirectory: true)
        try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        return dir
    }

    /// Remove one composer draft, refusing paths outside the outbound-drafts
    /// directory. Callers use this only after the awaited send has completed.
    public static func removeOutboundDraft(_ url: URL, containerURL: URL? = nil) {
        guard let directory = outboundDraftDirectoryURL(containerURL: containerURL),
              url.deletingLastPathComponent().standardizedFileURL == directory.standardizedFileURL else {
            return
        }
        var isDirectory: ObjCBool = false
        guard FileManager.default.fileExists(atPath: url.path, isDirectory: &isDirectory),
              !isDirectory.boolValue else {
            return
        }
        removeDraftItem(url)
    }

    /// Best-effort cleanup of old, unreferenced composer drafts. Current drafts
    /// can be excluded by the caller; packed staged-fields are never touched.
    public static func cleanupStaleOutboundDrafts(
        containerURL: URL? = nil,
        olderThan date: Date = Date().addingTimeInterval(-7.0 * 24 * 60 * 60),
        excluding excludedURLs: Set<URL> = []
    ) {
        guard let directory = outboundDraftDirectoryURL(containerURL: containerURL),
              let urls = try? FileManager.default.contentsOfDirectory(
                at: directory,
                includingPropertiesForKeys: [.isRegularFileKey, .contentModificationDateKey],
                options: [.skipsHiddenFiles]
              ) else {
            return
        }
        for url in urls {
            if excludedURLs.contains(url.standardizedFileURL) || outboundDraftOwnership.isActive(url) { continue }
            guard let values = try? url.resourceValues(forKeys: [.isRegularFileKey, .contentModificationDateKey]),
                  values.isRegularFile == true,
                  let modified = values.contentModificationDate,
                  modified < date else {
                continue
            }
            removeDraftItem(url)
        }
    }

    /// Best-effort reclamation of old, unreferenced staged field files.
    /// Referenced files (still pending in the durable outbox) and recent
    /// files (possibly in-flight live sends) are preserved; only regular
    /// files older than `olderThan` (default 7 days, matching
    /// `cleanupStaleOutboundDrafts`) with no queue reference are removed.
    ///
    /// Constant-memory by construction: the staging directory is enumerated
    /// one entry at a time and each candidate is checked against the
    /// disk-backed `referenceStore`, so neither the full directory listing
    /// nor a full in-memory reference set is ever materialized. Callers must
    /// only invoke this after a complete reference scan; an incomplete scan
    /// must skip cleanup entirely (see `PythonNodeEngine.replayOutbox`).
    public static func cleanupStaleStagedFields(
        containerURL: URL? = nil,
        olderThan date: Date = Date().addingTimeInterval(-7.0 * 24 * 60 * 60),
        referenceStore: StagedReferenceStore
    ) {
        guard let directory = stagedFieldsDirectoryURL(containerURL: containerURL),
              let enumerator = FileManager.default.enumerator(
                at: directory,
                includingPropertiesForKeys: [.isRegularFileKey, .contentModificationDateKey]
              ) else {
            return
        }
        while let url = enumerator.nextObject() as? URL {
            let name = url.lastPathComponent
            // Hidden entries are staging `.tmp` files orphaned by a process
            // death between write and move (never referenced, so the age
            // check below reclaims them); other hidden entries (the
            // reference-store directory) are never touched.
            guard !name.hasPrefix(".") || name.hasSuffix(".tmp") else { continue }
            // Only delete when membership is positively known to be absent:
            // a read failure (nil) must preserve the file, not delete it.
            if referenceStore.containsChecked(name) != false { continue }
            guard let values = try? url.resourceValues(forKeys: [.isRegularFileKey, .contentModificationDateKey]),
                  values.isRegularFile == true,
                  let modified = values.contentModificationDate,
                  modified < date else {
                continue
            }
            try? FileManager.default.removeItem(at: url)
        }
    }

    /// Resolve a staged reference only as a direct child of the staged-fields
    /// directory. Basename and range validation are shared with the wire codec.
    public static func stagedFileURL(_ reference: StagedFileReference, containerURL: URL?) -> URL? {
        guard StagedFileReference.isValid(
            fileName: reference.fileName, offset: reference.offset, length: reference.length
        ), let directory = stagedFieldsDirectoryURL(containerURL: containerURL) else {
            return nil
        }
        let url = directory.appendingPathComponent(reference.fileName)
        guard url.deletingLastPathComponent().standardizedFileURL == directory.standardizedFileURL else {
            return nil
        }
        return url
    }

    /// Directory holding durable inbound LXMF wire sidecars for large messages.
    ///
    /// Cross-process contract with `app/rns_bridge.py` (`_ne_wire_directory`):
    /// a large inbound wire is stored at
    /// `<App-Group container>/Library/ne-wire/<message-id-hex>.lxmf`, and the
    /// GRDB `messages.packed_lxmf` row holds `NE-WIRE-V1:<filename>`.
    /// Returns `nil` when the App-Group container is unavailable.
    public static func inboundWireDirectoryURL(containerURL: URL? = nil) -> URL? {
        let requestedContainer = containerURL ?? AppGroupPaths.containerURL()
        #if DEBUG
        if let testDirectory = startupMemoryTestDirectory,
           requestedContainer == AppGroupPaths.containerURL() {
            let dir = testDirectory.appendingPathComponent("ne-wire", isDirectory: true)
            try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
            return dir
        }
        #endif
        guard let container = requestedContainer else { return nil }
        let dir = container
            .appendingPathComponent("Library", isDirectory: true)
            .appendingPathComponent("ne-wire", isDirectory: true)
        try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        return dir
    }
}

/// Disk-backed set of staged file names referenced by the durable outbox.
///
/// References are appended to one of 256 bucket files (keyed by an FNV-1a
/// hash of the name) inside a hidden directory under the staged-fields
/// directory, and membership checks stream only the relevant bucket file.
/// Neither the reference set nor the bucket contents are ever materialized
/// in memory, so cleanup stays constant-memory regardless of queue or
/// staging-directory size. The store is a transient scratch artifact: the
/// caller owns its lifecycle and must `remove()` it once cleanup (or the
/// decision to skip cleanup) is done.
public final class StagedReferenceStore {

    public enum StoreError: Error {
        case containerUnavailable
    }

    private static let bucketCount = 256
    private static let chunkSize = 64 * 1024

    private let directory: URL

    public init(containerURL: URL?) throws {
        guard let staged = AppGroupPaths.stagedFieldsDirectoryURL(containerURL: containerURL) else {
            throw StoreError.containerUnavailable
        }
        let directory = staged.appendingPathComponent(
            ".staged-reference-store-\(UUID().uuidString)", isDirectory: true)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        self.directory = directory
    }

    private static func bucket(for fileName: String) -> Int {
        var hash: UInt64 = 0xcbf29ce484222325
        for byte in fileName.utf8 {
            hash ^= UInt64(byte)
            hash &*= 0x100000001b3
        }
        return Int(hash % UInt64(bucketCount))
    }

    private func bucketURL(for fileName: String) -> URL {
        directory.appendingPathComponent("\(Self.bucket(for: fileName))")
    }

    /// Append one referenced file name to its bucket file. Returns `false`
    /// on any I/O failure; callers must treat a failed record as an
    /// incomplete reference scan and skip cleanup.
    @discardableResult
    public func record(_ fileName: String) -> Bool {
        let url = bucketURL(for: fileName)
        do {
            let handle: FileHandle
            if FileManager.default.fileExists(atPath: url.path) {
                handle = try FileHandle(forUpdating: url)
                try handle.seekToEnd()
            } else {
                guard FileManager.default.createFile(atPath: url.path, contents: nil) else { return false }
                handle = try FileHandle(forWritingTo: url)
            }
            defer { try? handle.close() }
            try handle.write(contentsOf: Data((fileName + "\n").utf8))
            return true
        } catch {
            return false
        }
    }

    /// Stream the name's bucket file one chunk at a time, comparing each
    /// line against `fileName` without materializing the bucket.
    ///
    /// Returns `nil` when membership cannot be checked (bucket open or read
    /// failure), distinguishing a genuinely missing bucket (`false`) from an
    /// unreadable one. Callers that delete on absence must treat `nil` as
    /// "preserve", never as "not referenced".
    public func containsChecked(_ fileName: String) -> Bool? {
        let url = bucketURL(for: fileName)
        guard FileManager.default.fileExists(atPath: url.path) else { return false }
        let handle: FileHandle
        do {
            handle = try FileHandle(forReadingFrom: url)
        } catch {
            return nil
        }
        defer { try? handle.close() }
        let target = Data(fileName.utf8)
        var line = Data()
        while true {
            let chunk: Data?
            do {
                chunk = try handle.read(upToCount: Self.chunkSize)
            } catch {
                return nil
            }
            guard let chunk, !chunk.isEmpty else { break }
            for byte in chunk {
                if byte == 0x0A {
                    if line == target { return true }
                    line.removeAll(keepingCapacity: true)
                } else {
                    line.append(byte)
                }
            }
        }
        return line == target
    }

    /// Membership check for callers that only need a Bool; an unreadable
    /// bucket reports `false` here, so deletion paths must use
    /// `containsChecked` instead.
    public func contains(_ fileName: String) -> Bool {
        containsChecked(fileName) ?? false
    }

    /// Remove the store's bucket files and hidden directory.
    public func remove() {
        do {
            try FileManager.default.removeItem(at: directory)
        } catch {
            let nsError = error as NSError
            NSLog("Staged reference store removal failed (domain=%@ code=%d)", nsError.domain, nsError.code)
        }
    }
}

/// Resolve the durable file-sidecar marker that the NE Python bridge stores in
/// `messages.packed_lxmf` for large inbound wires. Small wires stay inline and
/// pass through unchanged. Foundation-only so both the app and NE targets can
/// compile it; the NE itself writes the files from Python.
public enum MessageWireStore {
    public static let markerPrefix = "NE-WIRE-V1:"
    private static let markerPrefixData = Data(markerPrefix.utf8)
    private static let wireExtension = ".lxmf"

    #if DEBUG
    /// Test seam: point sidecar resolution at a throwaway App-Group-like root.
    public static var containerURLOverride: URL?
    #endif

    public static func wireFileName(forMessageId messageId: Data) -> String {
        messageId.map { String(format: "%02x", $0) }.joined() + wireExtension
    }

    public static func marker(forMessageId messageId: Data) -> Data {
        markerPrefixData + Data(wireFileName(forMessageId: messageId).utf8)
    }

    public static func isMarker(_ stored: Data) -> Bool {
        guard stored.count >= markerPrefixData.count else { return false }
        return stored.prefix(markerPrefixData.count).elementsEqual(markerPrefixData)
    }

    public static func wireFileName(fromMarker stored: Data) -> String? {
        guard isMarker(stored) else { return nil }
        let name = String(decoding: stored.dropFirst(markerPrefixData.count), as: UTF8.self)
        guard isWireFileName(name) else { return nil }
        return name
    }

    public static func isWireFileName(_ name: String) -> Bool {
        guard name.hasSuffix(wireExtension) else { return false }
        let hex = name.dropLast(wireExtension.count)
        guard hex.count == 64 else { return false }
        return hex.allSatisfy { char in
            switch char {
            case "0"..."9", "a"..."f", "A"..."F":
                return true
            default:
                return false
            }
        }
    }

    private static func activeContainerURL() -> URL? {
        #if DEBUG
        if let override = containerURLOverride { return override }
        #endif
        return AppGroupPaths.containerURL()
    }

    public static func wireURL(forFileName name: String, containerURL: URL? = nil) -> URL? {
        guard isWireFileName(name),
              let directory = AppGroupPaths.inboundWireDirectoryURL(
                containerURL: containerURL ?? activeContainerURL()
              ) else {
            return nil
        }
        return directory.appendingPathComponent(name)
    }

    /// Read the wire file named by a marker. Returns nil for inline rows, a
    /// malformed marker, or a missing sidecar.
    public static func readWire(from stored: Data, containerURL: URL? = nil) -> Data? {
        guard let name = wireFileName(fromMarker: stored),
              let url = wireURL(forFileName: name, containerURL: containerURL),
              FileManager.default.fileExists(atPath: url.path) else {
            return nil
        }
        return try? Data(contentsOf: url, options: .mappedIfSafe)
    }

    /// Resolve a marker to its wire bytes; inline wire/field-map bytes pass through.
    public static func resolve(_ stored: Data, containerURL: URL? = nil) -> Data {
        readWire(from: stored, containerURL: containerURL) ?? stored
    }

    public static func deleteWire(forMessageId messageId: Data, containerURL: URL? = nil) {
        guard let url = wireURL(
            forFileName: wireFileName(forMessageId: messageId),
            containerURL: containerURL ?? activeContainerURL()
        ) else {
            return
        }
        do {
            try FileManager.default.removeItem(at: url)
        } catch {
            let nsError = error as NSError
            NSLog("Wire removal failed (domain=%@ code=%d)", nsError.domain, nsError.code)
        }
    }
}
