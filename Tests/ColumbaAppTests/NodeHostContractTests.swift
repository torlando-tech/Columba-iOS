import XCTest
import Darwin
import RNSAPI
@testable import ColumbaApp

final class NodeHostContractTests: XCTestCase {

    private func makeBackend(send: @escaping @Sendable (Data) async -> Data?) -> ProxyRnsBackend {
        ProxyRnsBackend(
            send: send,
            outboxQueue: OutboxQueue(
                fileURL: FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
            )
        )
    }

    func testFacadeCarriesFallbackThroughLiveSend() async throws {
        let backend = makeBackend { wire in
            guard let request = try? ProxyIPC.decodeRequest(wire) else { return nil }
            switch request {
            case .resolvePath:
                return ProxyIPC.encodeResponse(.ok(Data("{\"ok\":true}".utf8)))
            case .lxmfSend(_, _, _, _, _, let fallback, _):
                XCTAssertEqual(fallback, "propagated")
                return ProxyIPC.encodeResponse(.ok(try? JSONEncoder().encode(ProxySendOutcome(kind: .queued, detail: "hash"))))
            default:
                return ProxyIPC.encodeResponse(.unsupported)
            }
        }
        let outcome = try await backend.sendLxmfMessage(destHashHex: "abc", content: "body", method: .direct,
            failureFallbackMethod: .propagated, imageData: nil, imageFormat: nil, fileAttachments: nil,
            audioAttachment: nil, iconAppearance: nil, replyToMessageHashHex: nil,
            replyQuotedContent: nil, extraFields: nil)
        if case .queued(let hash, _) = outcome {
            XCTAssertEqual(hash, "hash")
        } else {
            XCTFail("expected .queued, got \(outcome)")
        }
    }

    func testLocalAdapterPreservesTheCommandEnvelope() async throws {
        let adapter = LocalNodeAdapter(selectedHost: { .foreground }, prepare: {}, cleanup: {}) { request in
            guard case .setPropagationNode(let hash, let cost) = request else { return .error("wrong command") }
            return .ok(Data("\(hash):\(cost)".utf8))
        }
        let reply = await adapter.send(try ProxyIPC.encodeRequest(.setPropagationNode(destHashHex: "relay", stampCost: 16)))
        guard case .ok(let payload) = ProxyIPC.decodeResponse(reply) else { return XCTFail("wrong response") }
        XCTAssertEqual(payload, Data("relay:16".utf8))
    }

    func testLocalStopRemainsAvailableAfterHostPreferenceChanges() async throws {
        let adapter = LocalNodeAdapter(selectedHost: { .networkExtension }, prepare: {}, cleanup: {}) { request in
            guard case .stop = request else { return .error("wrong command") }
            return .ok(nil)
        }
        let reply = await adapter.send(try ProxyIPC.encodeRequest(.stop))
        guard case .ok = ProxyIPC.decodeResponse(reply) else { return XCTFail("old host could not stop") }
    }

    func testLocalAdapterActivatesObserversOnlyAfterSuccessfulStart() async throws {
        let started = expectation(description: "host observers activated")
        let stopped = expectation(description: "host observers stopped")
        let adapter = LocalNodeAdapter(selectedHost: { .foreground }, prepare: {},
            activate: { started.fulfill() }, cleanup: { stopped.fulfill() }) { _ in .ok(nil) }
        _ = await adapter.send(try ProxyIPC.encodeRequest(.start(displayName: "node")))
        _ = await adapter.send(try ProxyIPC.encodeRequest(.stop))
        await fulfillment(of: [started, stopped], timeout: 1)
    }

    func testLocalAdapterKeepsObserversInactiveOnFailedStartAndRetainsThemOnFailedStop() async throws {
        let adapter = LocalNodeAdapter(selectedHost: { .foreground }, prepare: {},
            activate: { XCTFail("failed start activated host observers") },
            cleanup: { XCTFail("failed stop removed host observers") }) { _ in .error("failed") }
        _ = await adapter.send(try ProxyIPC.encodeRequest(.start(displayName: "node")))
        _ = await adapter.send(try ProxyIPC.encodeRequest(.stop))
    }

    func testLocalStartRejectsTheUnselectedHost() async throws {
        let adapter = LocalNodeAdapter(selectedHost: { .networkExtension }, prepare: {}, cleanup: {}) { _ in
            XCTFail("unselected host dispatched a command")
            return .ok(nil)
        }
        let reply = await adapter.send(try ProxyIPC.encodeRequest(.start(displayName: "node")))
        guard case .error = ProxyIPC.decodeResponse(reply) else { return XCTFail("unselected host started") }
    }

    func testProcessLeasePreventsSecondOwnerUntilRelease() throws {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: root) }
        let url = root.appendingPathComponent("owner.lock")
        let first = NodeProcessLease()
        let second = NodeProcessLease()
        XCTAssertTrue(first.acquire(at: url))
        XCTAssertTrue(first.acquire(at: url), "acquisition by the current owner is idempotent")
        XCTAssertFalse(second.acquire(at: url))
        first.release()
        XCTAssertTrue(second.acquire(at: url))
        XCTAssertFalse(first.acquire(at: url))
        second.release()
        XCTAssertTrue(first.acquire(at: url))
    }

    func testLeaseReleaseForBackgroundDropsLockAndRefusesReacquisitionUntilResume() throws {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: root) }
        let url = root.appendingPathComponent("owner.lock")
        let owner = NodeProcessLease()
        let other = NodeProcessLease()
        XCTAssertTrue(owner.acquire(at: url))
        owner.releaseForBackground()
        XCTAssertTrue(other.acquire(at: url), "background release must actually drop the flock")
        XCTAssertFalse(owner.acquire(at: url), "a suspended process must not re-take the lease")
        // A live node reclaims the lease once it is free again.
        other.release()
        XCTAssertTrue(owner.resumeFromBackground(reacquireAt: url))
        XCTAssertFalse(other.acquire(at: url), "re-acquired lease must exclude other owners")
        owner.release()
    }

    func testLeaseResumeWithoutLiveNodeClearsRefusalAndContendedReacquireStaysRetryable() throws {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: root) }
        let url = root.appendingPathComponent("owner.lock")
        let owner = NodeProcessLease()
        let other = NodeProcessLease()
        owner.releaseForBackground()
        XCTAssertTrue(owner.resumeFromBackground(reacquireAt: nil), "no live node: resume only clears the refusal flag")
        XCTAssertTrue(owner.acquire(at: url), "acquire works again after resume")
        owner.releaseForBackground()
        XCTAssertTrue(other.acquire(at: url))
        XCTAssertFalse(owner.resumeFromBackground(reacquireAt: url), "reacquire must fail while another process holds the lease")
        other.release()
        XCTAssertTrue(owner.acquire(at: url), "a failed reacquire must still clear the refusal flag")
        owner.release()
    }

    func testLeaseSelfRestoresOwnershipHeldAtBackgroundOnResumeWithoutURL() throws {
        // Models the slow-startup ordering: start() acquired the lease, the
        // app backgrounded mid-Python-startup, and foreground returns before
        // isRunning flips - so the caller resumes with nil and cannot know
        // ownership must come back.
        let root = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: root) }
        let url = root.appendingPathComponent("owner.lock")
        let owner = NodeProcessLease()
        let other = NodeProcessLease()
        XCTAssertTrue(owner.acquire(at: url))
        owner.releaseForBackground()
        XCTAssertTrue(other.acquire(at: url), "background release must drop the flock")
        other.release()
        XCTAssertTrue(owner.resumeFromBackground(reacquireAt: nil), "resume must restore ownership held at background")
        XCTAssertFalse(other.acquire(at: url), "restored lease must exclude other owners")
        owner.release()
    }

    func testLeaseExplicitReleaseDuringBackgroundWindowSuppressesSelfRestore() throws {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: root) }
        let url = root.appendingPathComponent("owner.lock")
        let owner = NodeProcessLease()
        let other = NodeProcessLease()
        XCTAssertTrue(owner.acquire(at: url))
        owner.releaseForBackground()
        owner.release() // stop() completed inside the background-task window
        XCTAssertTrue(owner.resumeFromBackground(reacquireAt: nil))
        XCTAssertTrue(other.acquire(at: url), "an explicit release must never self-restore")
        other.release()
    }

    func testLeaseRepeatedBackgroundCallsPreservePendingRestore() throws {
        // Multi-scene apps fire the background handler per window before a
        // single resume; the second call must not lose the restore intent
        // recorded while the lock was still held.
        let root = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: root) }
        let url = root.appendingPathComponent("owner.lock")
        let owner = NodeProcessLease()
        let other = NodeProcessLease()
        XCTAssertTrue(owner.acquire(at: url))
        owner.releaseForBackground()
        owner.releaseForBackground()
        XCTAssertTrue(other.acquire(at: url))
        other.release()
        XCTAssertTrue(owner.resumeFromBackground(reacquireAt: nil), "a second background call must not drop the pending restore")
        XCTAssertFalse(other.acquire(at: url), "restored lease must exclude other owners")
        owner.release()
    }

    func testStateMigrationPreservesNewerSharedFilesAndRetriesMissingFiles() throws {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        let source = root.appendingPathComponent("private")
        let destination = root.appendingPathComponent("shared")
        try FileManager.default.createDirectory(at: source, withIntermediateDirectories: true)
        try FileManager.default.createDirectory(at: destination, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: root) }
        try Data("old".utf8).write(to: source.appendingPathComponent("known_destinations"))
        try Data("new".utf8).write(to: destination.appendingPathComponent("known_destinations"))
        try Data("routes".utf8).write(to: source.appendingPathComponent("path_table"))
        try Data("sqlite".utf8).write(to: source.appendingPathComponent("lxmf-swift.db-wal"))
        try NodeStateMigration.copyMissingState(from: source, to: destination)
        try NodeStateMigration.copyMissingState(from: source, to: destination)
        XCTAssertEqual(try Data(contentsOf: destination.appendingPathComponent("known_destinations")), Data("new".utf8))
        XCTAssertEqual(try Data(contentsOf: destination.appendingPathComponent("path_table")), Data("routes".utf8))
        XCTAssertFalse(FileManager.default.fileExists(atPath: destination.appendingPathComponent("lxmf-swift.db-wal").path))
    }

    func testFallbackSurvivesCommandAndDurableOutboxRoundTrip() throws {
        let request = ProxyRequest.lxmfSend(destHashHex: "abc", content: "body", method: "direct", fieldsData: Data([1, 2]), sendId: "stable", failureFallbackMethod: "propagated")
        let wire = try ProxyIPC.encodeRequest(request)
        guard case .lxmfSend(let hash, let body, let method, let fields, let id, let fallback, let source) = try ProxyIPC.decodeRequest(wire) else {
            return XCTFail("send did not survive framing")
        }
        XCTAssertEqual(hash, "abc")
        XCTAssertEqual(body, "body")
        XCTAssertEqual(method, "direct")
        XCTAssertEqual(fields, Data([1, 2]))
        XCTAssertEqual(id, "stable")
        XCTAssertEqual(fallback, "propagated")
        XCTAssertNil(source)
        let entry = OutboxEntry(destHashHex: hash, content: body, method: method, fieldsData: fields, messageHashHex: nil, sendId: id, createdAt: 1, failureFallbackMethod: fallback, sourceIdentityHashHex: source)
        XCTAssertEqual(try JSONDecoder().decode(OutboxEntry.self, from: JSONEncoder().encode(entry)), entry)
    }

    @MainActor
    func testMultiMiBStagedSendDispatchesDescriptorRange() async throws {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: root) }
        let payload = Data(repeating: 0xab, count: 2 * 1024 * 1024 + 17)
        let source = root.appendingPathComponent("large.bin")
        try payload.write(to: source)
        let attachment = RnsFileAttachment(name: "large.bin", fileURL: source)
        let canonicalHash = Data(repeating: 0xcd, count: 32)
        let canonicalID = canonicalHash.map { String(format: "%02x", $0) }.joined()
        let repository = try MessageRepository(
            grdbPath: root.appendingPathComponent("messages.sqlite").path
        )
        let probe = StagedProbe()
        let backend = ProxyRnsBackend(send: { wire in
            probe.wire = wire
            guard let request = try? ProxyIPC.decodeRequest(wire) else {
                return nil
            }
            if case .resolvePath = request {
                return ProxyIPC.encodeResponse(.ok(Data("{\"ok\":true}".utf8)))
            }
            guard case .lxmfSendStaged(let hash, let body, let method, let reference, let id, let fallback, _) = request else {
                return nil
            }
            probe.reference = reference
            probe.sendId = id
            guard let url = AppGroupPaths.stagedFileURL(reference, containerURL: root),
                  let stagedBytes = try? Data(contentsOf: url) else {
                return nil
            }
            probe.stagedBytes = stagedBytes
            let response = NodeCommandDispatcher.dispatchStagedSend(
                reference, destHashHex: hash, content: body, method: method,
                sendId: id, fallback: fallback, containerURL: root
            ) { _, _, _, descriptor, offset, length, _, _ in
                probe.descriptor = descriptor
                let flags = fcntl(descriptor, F_GETFL)
                probe.readOnly = flags >= 0 && (flags & O_ACCMODE) == O_RDONLY
                var received = Data(count: length)
                let count = received.withUnsafeMutableBytes { buffer in
                    pread(descriptor, buffer.baseAddress, buffer.count, Int64(offset))
                }
                guard count == length else { return nil }
                probe.dispatchedBytes = received
                return ["ok": true, "message_hash": canonicalID]
            }
            return ProxyIPC.encodeResponse(response)
        }, outboxQueue: OutboxQueue(fileURL: root.appendingPathComponent("outbox")), stagingContainerURL: root)

        let viewModel = MessagingViewModel(
            conversationHash: Data(repeating: 0x41, count: 16),
            repository: repository,
            appServices: AppServices(),
            identity: Identity(),
            outboundSendOperation: { request in
                probe.outboundRequest = request
                return try await backend.lxmf.sendLxmfMessage(
                    destHashHex: request.destHashHex,
                    content: request.content,
                    method: request.method,
                    failureFallbackMethod: request.failureFallbackMethod,
                    imageData: request.imageData,
                    imageFormat: request.imageFormat,
                    fileAttachments: request.fileAttachments,
                    audioAttachment: request.audioAttachment,
                    iconAppearance: request.iconAppearance,
                    replyToMessageHashHex: request.replyToMessageHashHex,
                    replyQuotedContent: request.replyQuotedContent,
                    extraFields: request.extraFields
                )
            }
        )
        let accepted = await viewModel.sendMessage(
            text: "body", imageData: nil, imageFormat: nil,
            fileAttachments: [attachment], audioAttachment: nil
        )
        XCTAssertTrue(accepted)
        guard let reference = probe.reference, let stagedBytes = probe.stagedBytes,
              let dispatchedBytes = probe.dispatchedBytes, let wire = probe.wire else {
            return XCTFail("staged send did not reach descriptor dispatch")
        }
        let request = try XCTUnwrap(probe.outboundRequest)
        let sentAttachment = try XCTUnwrap(request.fileAttachments?.first)
        XCTAssertEqual(sentAttachment.fileURL, source)
        XCTAssertTrue(sentAttachment.data.isEmpty, "wire input must remain file-backed")
        XCTAssertEqual(reference.offset, 0)
        XCTAssertEqual(reference.length, UInt64(stagedBytes.count))
        XCTAssertGreaterThan(stagedBytes.count, payload.count)
        let expectedFields = LxmfFieldCodec.buildFieldMap(
            imageData: request.imageData, imageFormat: request.imageFormat,
            fileAttachments: request.fileAttachments?.map {
                RnsFileAttachment(name: $0.name, data: payload)
            },
            audioAttachment: request.audioAttachment,
            iconAppearance: request.iconAppearance,
            replyToMessageHashHex: request.replyToMessageHashHex,
            replyQuotedContent: request.replyQuotedContent,
            extraFields: request.extraFields
        )
        XCTAssertEqual(stagedBytes, LxmfFieldCodec.pack(expectedFields))
        guard let storedRecord = try await repository.getMessageRecord(id: canonicalHash) else {
            return XCTFail("outbound message was not persisted")
        }
        let localFields = try XCTUnwrap(LxmfFieldCodec.unpack(storedRecord.packedLxmf))
        let localAttachments = try XCTUnwrap(
            localFields[LXMessage.FIELD_FILE_ATTACHMENTS] as? [Any]
        )
        let localAttachment = try XCTUnwrap(localAttachments.first as? [Any])
        XCTAssertEqual(localAttachment[0] as? String, "large.bin")
        XCTAssertEqual(localAttachment[1] as? Data, payload, "local persistence must contain real Data")
        XCTAssertTrue(FileManager.default.fileExists(atPath: source.path), "view model must not delete its source draft")
        XCTAssertEqual(dispatchedBytes, stagedBytes)
        XCTAssertTrue(probe.readOnly, "NE descriptor must be read-only")
        XCTAssertNotNil(probe.descriptor)
        XCTAssertNil(wire.range(of: Data("\"fieldsData\"".utf8)))
        XCTAssertNil(wire.range(of: Data(payload.base64EncodedString().utf8)))
        XCTAssertLessThan(wire.count, payload.count / 2)
        guard let url = AppGroupPaths.stagedFileURL(reference, containerURL: root) else {
            return XCTFail("staged reference escaped App Group storage")
        }
        XCTAssertFalse(FileManager.default.fileExists(atPath: url.path), "live completion releases the staged file")
    }

    func testOutboundDraftCleanupIsConservative() throws {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: root) }
        let drafts = try XCTUnwrap(AppGroupPaths.outboundDraftDirectoryURL(containerURL: root))
        let oldDraft = drafts.appendingPathComponent("old")
        let recentDraft = drafts.appendingPathComponent("recent")
        try Data("old".utf8).write(to: oldDraft)
        try Data("recent".utf8).write(to: recentDraft)
        try FileManager.default.setAttributes(
            [.modificationDate: Date().addingTimeInterval(-7_200)],
            ofItemAtPath: oldDraft.path
        )
        let staged = try XCTUnwrap(AppGroupPaths.stagedFieldsDirectoryURL(containerURL: root))
        let packed = staged.appendingPathComponent("packed.fields")
        try Data("packed".utf8).write(to: packed)

        AppGroupPaths.retainOutboundDraft(oldDraft)
        AppGroupPaths.cleanupStaleOutboundDrafts(
            containerURL: root,
            olderThan: Date().addingTimeInterval(-3_600)
        )
        XCTAssertTrue(FileManager.default.fileExists(atPath: oldDraft.path), "active composers own their drafts")
        AppGroupPaths.releaseOutboundDraft(oldDraft)
        AppGroupPaths.cleanupStaleOutboundDrafts(
            containerURL: root,
            olderThan: Date().addingTimeInterval(-3_600)
        )
        XCTAssertFalse(FileManager.default.fileExists(atPath: oldDraft.path))
        XCTAssertTrue(FileManager.default.fileExists(atPath: recentDraft.path))
        XCTAssertTrue(FileManager.default.fileExists(atPath: packed.path), "packed fields must not be cleaned as drafts")

        let outside = root.appendingPathComponent("outside")
        try Data("outside".utf8).write(to: outside)
        AppGroupPaths.removeOutboundDraft(outside, containerURL: root)
        XCTAssertTrue(FileManager.default.fileExists(atPath: outside.path))
        AppGroupPaths.removeOutboundDraft(recentDraft, containerURL: root)
        XCTAssertFalse(FileManager.default.fileExists(atPath: recentDraft.path))
    }

    func testCleanupStaleStagedFieldsPreservesReferencedAndRecent() throws {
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
        let store = try StagedReferenceStore(containerURL: root)
        defer { store.remove() }
        XCTAssertTrue(store.record("referenced.fields"))
        AppGroupPaths.cleanupStaleStagedFields(
            containerURL: root, referenceStore: store)
        XCTAssertTrue(FileManager.default.fileExists(atPath: referenced.path),
                      "referenced staged files must be preserved")
        XCTAssertFalse(FileManager.default.fileExists(atPath: orphan.path),
                       "old unreferenced staged files must be reclaimed")
        XCTAssertTrue(FileManager.default.fileExists(atPath: recent.path),
                      "recent (possibly in-flight) staged files must be preserved")
    }

    func testCleanupStaleStagedFieldsWithThousandsOfFiles() throws {
        // Cleanup must stay constant-memory: references live on disk and the
        // staging directory is enumerated incrementally, so thousands of
        // staged files must not require a full listing or reference set.
        let root = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: root) }
        let staged = try XCTUnwrap(AppGroupPaths.stagedFieldsDirectoryURL(containerURL: root))
        let count = 3000
        let store = try StagedReferenceStore(containerURL: root)
        defer { store.remove() }
        for i in 0..<count {
            let referenced = staged.appendingPathComponent("referenced-\(i).fields")
            try Data("x".utf8).write(to: referenced)
            try FileManager.default.setAttributes(
                [.modificationDate: Date().addingTimeInterval(-8 * 24 * 60 * 60)],
                ofItemAtPath: referenced.path)
            XCTAssertTrue(store.record("referenced-\(i).fields"))
            let orphan = staged.appendingPathComponent("orphan-\(i).fields")
            try Data("x".utf8).write(to: orphan)
            try FileManager.default.setAttributes(
                [.modificationDate: Date().addingTimeInterval(-8 * 24 * 60 * 60)],
                ofItemAtPath: orphan.path)
        }
        let recent = staged.appendingPathComponent("recent.fields")
        try Data("x".utf8).write(to: recent)
        AppGroupPaths.cleanupStaleStagedFields(containerURL: root, referenceStore: store)
        for i in 0..<count {
            XCTAssertTrue(FileManager.default.fileExists(
                atPath: staged.appendingPathComponent("referenced-\(i).fields").path),
                "referenced file \(i) must be preserved")
            XCTAssertFalse(FileManager.default.fileExists(
                atPath: staged.appendingPathComponent("orphan-\(i).fields").path),
                "old unreferenced file \(i) must be reclaimed")
        }
        XCTAssertTrue(FileManager.default.fileExists(atPath: recent.path),
                      "recent staged files must be preserved")
    }

    @MainActor
    func testFileBackedSendFailsClosedWhenSourceCannotBeRead() async throws {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: root) }
        let repository = try MessageRepository(
            grdbPath: root.appendingPathComponent("messages.sqlite").path
        )
        var called = false
        let viewModel = MessagingViewModel(
            conversationHash: Data(repeating: 0x41, count: 16),
            repository: repository,
            appServices: AppServices(),
            identity: Identity(),
            outboundSendOperation: { _ in
                called = true
                return .queued(messageHash: String(repeating: "cd", count: 32))
            }
        )
        let accepted = await viewModel.sendMessage(
            text: "body", imageData: nil, imageFormat: nil,
            fileAttachments: [RnsFileAttachment(
                name: "missing.bin",
                fileURL: root.appendingPathComponent("missing.bin")
            )]
        )
        XCTAssertFalse(accepted)
        XCTAssertFalse(called, "an unreadable source must never reach the backend")
        XCTAssertTrue(viewModel.messages.isEmpty, "no placeholder optimistic message may be created")
        XCTAssertNotNil(viewModel.errorMessage)
    }

    func testAmbiguousStagedReplyQueuesWithoutReleasingFields() async throws {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: root) }
        let outboxURL = root.appendingPathComponent("outbox")
        let probe = StagedProbe()
        let backend = ProxyRnsBackend(send: { wire in
            guard let request = try? ProxyIPC.decodeRequest(wire),
                  case .lxmfSendStaged(_, _, _, let reference, let id, _, _) = request else {
                return nil
            }
            probe.reference = reference
            probe.sendId = id
            return nil
        }, outboxQueue: OutboxQueue(fileURL: outboxURL), stagingContainerURL: root)

        let outcome = try await sendExtraFields(backend, Data(repeating: 0xcd, count: 128 * 1024))
        if case .queued(let hash, _) = outcome {
            XCTAssertEqual(hash, "")
        } else {
            XCTFail("expected .queued, got \(outcome)")
        }
        guard let reference = probe.reference,
              let url = AppGroupPaths.stagedFileURL(reference, containerURL: root) else {
            return XCTFail("staged request was not sent")
        }
        XCTAssertTrue(FileManager.default.fileExists(atPath: url.path), "durable replay still needs the staged fields")
        let entries = OutboxQueue(fileURL: outboxURL).drainAll()
        XCTAssertEqual(entries.count, 1)
        XCTAssertEqual(entries.first?.sendId, probe.sendId)
        XCTAssertNil(entries.first?.fieldsData)
        XCTAssertEqual(entries.first?.stagedFile, reference)
        let record = try Data(contentsOf: outboxURL)
        XCTAssertNil(record.range(of: Data("\"fieldsData\"".utf8)))
    }

    func testResourceBusyStagedReplyQueuesDurablyAndWakesReplay() async throws {
        // Python rejected the live send as resource-busy (file-backed
        // admission bound). The proxy must durably queue the same
        // sendId with its staged file intact and wake replay, not
        // drop the attachment.
        let root = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: root) }
        let outboxURL = root.appendingPathComponent("outbox")
        let probe = StagedProbe()
        let backend = ProxyRnsBackend(send: { wire in
            guard let request = try? ProxyIPC.decodeRequest(wire) else { return nil }
            if case .wakeOutboxReplay = request {
                probe.wokeReplay = true
                return ProxyIPC.encodeResponse(.ok(nil))
            }
            guard case .lxmfSendStaged(_, _, _, let reference, let id, _, _) = request else {
                return nil
            }
            probe.reference = reference
            probe.sendId = id
            return ProxyIPC.encodeResponse(.error("resource-busy"))
        }, outboxQueue: OutboxQueue(fileURL: outboxURL), stagingContainerURL: root)

        let outcome = try await sendExtraFields(backend, Data(repeating: 0xcd, count: 128 * 1024))
        if case .queued(let hash, _) = outcome {
            XCTAssertEqual(hash, "")
        } else {
            XCTFail("expected .queued, got \(outcome)")
        }
        XCTAssertTrue(probe.wokeReplay, "durable admission must wake replay")
        guard let reference = probe.reference,
              let url = AppGroupPaths.stagedFileURL(reference, containerURL: root) else {
            return XCTFail("staged request was not sent")
        }
        XCTAssertTrue(FileManager.default.fileExists(atPath: url.path), "busy send must keep its staged file")
        let entries = OutboxQueue(fileURL: outboxURL).drainAll()
        XCTAssertEqual(entries.count, 1)
        XCTAssertEqual(entries.first?.sendId, probe.sendId)
        XCTAssertEqual(entries.first?.stagedFile, reference)
    }

    func testStagedFileSurvivesDurableAdmissionFailure() async throws {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: root) }
        let outboxURL = root.appendingPathComponent("outbox")
        try FileManager.default.createDirectory(at: outboxURL, withIntermediateDirectories: true)
        let probe = StagedProbe()
        let backend = ProxyRnsBackend(send: { wire in
            guard let request = try? ProxyIPC.decodeRequest(wire),
                  case .lxmfSendStaged(_, _, _, let reference, _, _, _) = request else {
                return nil
            }
            probe.reference = reference
            return nil
        }, outboxQueue: OutboxQueue(fileURL: outboxURL), stagingContainerURL: root)

        let outcome = try await sendExtraFields(backend, Data(repeating: 0xef, count: 128 * 1024))
        guard case .other = outcome else {
            return XCTFail("failed durable admission must not report queued: \(outcome)")
        }
        guard let reference = probe.reference,
              let url = AppGroupPaths.stagedFileURL(reference, containerURL: root) else {
            return XCTFail("staged request was not sent")
        }
        XCTAssertTrue(FileManager.default.fileExists(atPath: url.path), "unadmitted fields must remain staged")
    }
}

private final class StagedProbe: @unchecked Sendable {
    var outboundRequest: MessagingViewModel.OutboundSendRequest?
    var wire: Data?
    var reference: StagedFileReference?
    var sendId: String?
    var stagedBytes: Data?
    var dispatchedBytes: Data?
    var descriptor: Int32?
    var readOnly = false
    var wokeReplay = false
}

private func sendExtraFields(_ backend: ProxyRnsBackend, _ payload: Data) async throws -> SendOutcome {
    try await backend.sendLxmfMessage(
        destHashHex: "abc", content: "body", method: .propagated,
        failureFallbackMethod: nil, imageData: nil, imageFormat: nil,
        fileAttachments: nil, audioAttachment: nil, iconAppearance: nil,
        replyToMessageHashHex: nil, replyQuotedContent: nil, extraFields: [0x50: payload]
    )
}
