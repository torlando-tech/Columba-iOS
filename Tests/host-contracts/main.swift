import Foundation

// AppGroupConstants.swift supplies the authoritative appGroupIdentifier.
#if os(Linux)
extension FileManager {
    func containerURL(forSecurityApplicationGroupIdentifier: String) -> URL? { nil }
}
#endif

// Runs the production Foundation-only host seam on Darwin and Linux.
func require(_ condition: @autoclosure () -> Bool, _ message: String) {
    precondition(condition(), message)
}
let root = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
defer { try? FileManager.default.removeItem(at: root) }

let first = NodeProcessLease()
let second = NodeProcessLease()
let lockURL = root.appendingPathComponent("owner.lock")
require(first.acquire(at: lockURL), "first host must own the lease")
require(!second.acquire(at: lockURL), "second host must not start concurrently")
first.release()
require(second.acquire(at: lockURL), "ownership must transfer after release")
require(!first.acquire(at: lockURL), "old host must not take new owner's lock")
second.release()

let source = root.appendingPathComponent("private")
let destination = root.appendingPathComponent("shared")
try FileManager.default.createDirectory(at: source, withIntermediateDirectories: true)
try FileManager.default.createDirectory(at: destination, withIntermediateDirectories: true)
try Data("old".utf8).write(to: source.appendingPathComponent("known_destinations"))
try Data("new".utf8).write(to: destination.appendingPathComponent("known_destinations"))
try Data("routes".utf8).write(to: source.appendingPathComponent("path_table"))
try Data("wal".utf8).write(to: source.appendingPathComponent("lxmf-swift.db-wal"))
try NodeStateMigration.copyMissingState(from: source, to: destination)
try NodeStateMigration.copyMissingState(from: source, to: destination)
let existing = try Data(contentsOf: destination.appendingPathComponent("known_destinations"))
let migrated = try Data(contentsOf: destination.appendingPathComponent("path_table"))
require(existing == Data("new".utf8), "migration must retain newer shared state")
require(migrated == Data("routes".utf8), "migration must retain old route state")
require(!FileManager.default.fileExists(atPath: destination.appendingPathComponent("lxmf-swift.db-wal").path), "SQLite migration owns WAL consistency")

let request = ProxyRequest.lxmfSend(destHashHex: "peer", content: "body", method: "direct", fieldsData: Data([1, 2]), sendId: "stable", failureFallbackMethod: "propagated")
let decoded = try ProxyIPC.decodeRequest(ProxyIPC.encodeRequest(request))
guard case .lxmfSend(let hash, let body, let method, let fields, let id, let fallback, let sourceIdentity) = decoded else {
    fatalError("send command failed to round-trip")
}
require(hash == "peer" && body == "body" && method == "direct", "command must preserve send intent")
require(fields == Data([1, 2]) && id == "stable" && fallback == "propagated" && sourceIdentity == nil, "command must retain fields, dedup, and fallback")
let entry = OutboxEntry(destHashHex: hash, content: body, method: method, fieldsData: fields, messageHashHex: nil, sendId: id, createdAt: 1, failureFallbackMethod: fallback)
let restored = try JSONDecoder().decode(OutboxEntry.self, from: JSONEncoder().encode(entry))
require(restored == entry, "durable recovery must preserve the complete command")
let legacy = Data("{\"destHashHex\":\"peer\",\"content\":\"old\",\"method\":\"direct\",\"createdAt\":1}".utf8)
let oldEntry = try JSONDecoder().decode(OutboxEntry.self, from: legacy)
require(oldEntry.failureFallbackMethod == nil && oldEntry.sendId == nil, "old outbox records must remain readable")

let stagedFile = try StagedFileReference(fileName: "fields.bin", offset: 3, length: 5)
let stagedRequest = ProxyRequest.lxmfSendStaged(
    destHashHex: "peer", content: "body", method: "direct", stagedFile: stagedFile,
    sendId: "stable-staged", failureFallbackMethod: "propagated"
)
let stagedDecoded = try ProxyIPC.decodeRequest(ProxyIPC.encodeRequest(stagedRequest))
guard case .lxmfSendStaged(let hash, let body, let method, let reference, let id, let fallback, _) = stagedDecoded else {
    fatalError("staged send command failed to round-trip")
}
require(hash == "peer" && body == "body" && method == "direct", "staged command must preserve send intent")
require(reference == stagedFile && id == "stable-staged" && fallback == "propagated", "staged command must retain its descriptor")
let stagedURL = AppGroupPaths.stagedFileURL(stagedFile, containerURL: root)
require(stagedURL?.deletingLastPathComponent().lastPathComponent == "staged-fields", "staged reference must resolve inside App Group storage")
require(AppGroupPaths.stagedFileURL(stagedFile, containerURL: nil) == nil, "staged resolution must not fall back to temporary storage")
do {
    _ = try StagedFileReference(fileName: "../escape", length: 1)
    fatalError("staged reference accepted path traversal")
} catch StagedFileReference.Error.invalidFileName {}
do {
    _ = try StagedFileReference(fileName: "fields.bin", offset: UInt64.max, length: 2)
    fatalError("staged reference accepted overflowing range")
} catch StagedFileReference.Error.invalidRange {}

let suiteName = "test.host-mode.\(UUID().uuidString)"
let defaults = UserDefaults(suiteName: suiteName)!
defer { defaults.removePersistentDomain(forName: suiteName) }
require(NodeHostingMode.resolve(defaults: defaults) == .networkExtension, "background must be the default")
NodeHostingMode.activateSelection(defaults: defaults)
defaults.set("foreground", forKey: NodeHostingMode.preferenceKey)
require(NodeHostingMode.resolveActive(defaults: defaults) == .networkExtension, "saving a choice must not affect tunnel reconnect before app relaunch")
NodeHostingMode.activateSelection(defaults: defaults)
require(NodeHostingMode.resolveActive(defaults: defaults) == .foreground, "fresh app launch must activate the saved choice")

defaults.set("foreground", forKey: NodeHostingMode.preferenceKey)
require(NodeHostingMode.resolve(defaults: defaults) == .foreground, "foreground selection must survive persistence")
defaults.set("unknown", forKey: NodeHostingMode.preferenceKey)
require(NodeHostingMode.resolve(defaults: defaults) == .networkExtension, "invalid preferences must recover safely")

// Settings app domain separation: the Settings bundle writes the app's
// standard defaults, while the extension reads the App Group. The app mirrors
// the saved choice at launch and on becoming active, but activation remains a
// fresh-launch operation only.
let sharedSuiteName = "test.host-mode.shared.\(UUID().uuidString)"
let standardSuiteName = "test.host-mode.standard.\(UUID().uuidString)"
let sharedDefaults = UserDefaults(suiteName: sharedSuiteName)!
let standardDefaults = UserDefaults(suiteName: standardSuiteName)!
defer {
    sharedDefaults.removePersistentDomain(forName: sharedSuiteName)
    standardDefaults.removePersistentDomain(forName: standardSuiteName)
}
NodeHostingMode.activateSelection(defaults: sharedDefaults)
require(NodeHostingMode.resolveSelected(sharedDefaults: sharedDefaults,
                                        standardDefaults: standardDefaults) == .networkExtension,
        "missing Settings choice must fall back to the background default")
sharedDefaults.set("foreground", forKey: NodeHostingMode.preferenceKey)
require(NodeHostingMode.resolveSelected(sharedDefaults: sharedDefaults,
                                        standardDefaults: standardDefaults) == .foreground,
        "missing Settings choice must fall back to the saved in-app selection")
NodeHostingMode.syncSettingsBundleSelection(sharedDefaults: sharedDefaults,
                                            standardDefaults: standardDefaults)
require(standardDefaults.string(forKey: NodeHostingMode.preferenceKey) == "foreground",
        "missing Settings choice must seed the Settings mirror")
require(NodeHostingMode.resolveActive(defaults: sharedDefaults) == .networkExtension,
        "mirroring a Settings choice must not activate a host mid-run")
standardDefaults.set("networkExtension", forKey: NodeHostingMode.preferenceKey)
NodeHostingMode.syncSettingsBundleSelection(sharedDefaults: sharedDefaults,
                                            standardDefaults: standardDefaults)
require(sharedDefaults.string(forKey: NodeHostingMode.preferenceKey) == "networkExtension",
        "explicit Settings choice must override the saved in-app selection")
require(NodeHostingMode.resolveSelected(sharedDefaults: sharedDefaults,
                                        standardDefaults: standardDefaults) == .networkExtension,
        "explicit Settings choice must be visible before the next launch")
standardDefaults.set("unknown", forKey: NodeHostingMode.preferenceKey)
sharedDefaults.set("foreground", forKey: NodeHostingMode.preferenceKey)
NodeHostingMode.syncSettingsBundleSelection(sharedDefaults: sharedDefaults,
                                            standardDefaults: standardDefaults)
require(standardDefaults.string(forKey: NodeHostingMode.preferenceKey) == "foreground",
        "invalid Settings values must recover from the in-app selection")
require(sharedDefaults.string(forKey: NodeHostingMode.preferenceKey) == "foreground",
        "invalid Settings values must not clobber the valid App Group selection")
// After seeding, removing the key represents the Settings bundle default
// (Background/networkExtension). It must not fall back to the old foreground
// in-app selection or overwrite the mirror again.
sharedDefaults.set("foreground", forKey: NodeHostingMode.preferenceKey)
standardDefaults.removeObject(forKey: NodeHostingMode.preferenceKey)
require(NodeHostingMode.resolveSelected(sharedDefaults: sharedDefaults,
                                        standardDefaults: standardDefaults) == .networkExtension,
        "removed Settings key after seeding must display Background before sync")
NodeHostingMode.syncSettingsBundleSelection(sharedDefaults: sharedDefaults,
                                            standardDefaults: standardDefaults)
require(sharedDefaults.string(forKey: NodeHostingMode.preferenceKey) == "networkExtension",
        "removed Settings key after seeding must resolve to the Settings default")
require(standardDefaults.object(forKey: NodeHostingMode.preferenceKey) == nil,
        "removed Settings key must not be overwritten by the stale App Group value")
require(NodeHostingMode.resolveSelected(sharedDefaults: sharedDefaults,
                                        standardDefaults: standardDefaults) == .networkExtension,
        "removed Settings key after seeding must display Background")
NodeHostingMode.saveSelection(.foreground, sharedDefaults: sharedDefaults,
                              standardDefaults: standardDefaults)
require(standardDefaults.string(forKey: NodeHostingMode.preferenceKey) == "foreground",
        "saving a selection must update the Settings mirror")
require(sharedDefaults.string(forKey: NodeHostingMode.preferenceKey) == "foreground",
        "saving a selection must update the App Group choice")
require(NodeHostingMode.resolveActive(defaults: sharedDefaults) == .networkExtension,
        "saving a selection must not activate a host mid-run")
NodeHostingMode.activateSelection(defaults: sharedDefaults)
require(NodeHostingMode.resolveActive(defaults: sharedDefaults) == .foreground,
        "fresh launch must activate the mirrored Settings choice")

let appBundle = URL(fileURLWithPath: "/Applications/ColumbaApp.app")
let extensionBundle = appBundle.appendingPathComponent("PlugIns/ColumbaNetworkExtension.appex")
let foregroundResources = try NodePythonBundleLayout.resourceBundleURL(for: appBundle)
let extensionResources = try NodePythonBundleLayout.resourceBundleURL(for: extensionBundle)
require(foregroundResources.path == appBundle.path, "foreground uses shared app resources")
require(extensionResources.path == appBundle.path, "extension uses the same app resources")
do {
    _ = try NodePythonBundleLayout.resourceBundleURL(for: URL(fileURLWithPath: "/tmp/Detached.appex"))
    fatalError("detached extension must not silently use another payload")
} catch NodePythonBundleLayout.LayoutError.missingContainingApp {}

print("Host contracts passed")
