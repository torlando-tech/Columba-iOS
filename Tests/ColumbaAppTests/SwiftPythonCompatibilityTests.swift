import Foundation
import GRDB
import RNSAPI
import XCTest
@testable import ColumbaApp

@MainActor
final class SwiftPythonCompatibilityTests: XCTestCase {
    private var repositoryRoot: URL {
        URL(fileURLWithPath: #filePath)
            .deletingLastPathComponent()
            .deletingLastPathComponent()
            .deletingLastPathComponent()
    }

    private var fixtures: URL {
        repositoryRoot.appendingPathComponent("Tests/fixtures/swift-python/v1")
    }

    private func manifest() throws -> [String: Any] {
        let object = try JSONSerialization.jsonObject(
            with: Data(contentsOf: fixtures.appendingPathComponent("manifest.json"))
        )
        return try XCTUnwrap(object as? [String: Any])
    }

    private func dictionary(_ value: Any?) throws -> [String: Any] {
        try XCTUnwrap(value as? [String: Any])
    }

    private func array(_ value: Any?) throws -> [[String: Any]] {
        try XCTUnwrap(value as? [[String: Any]])
    }

    private func data(fromBase64 value: String) throws -> Data {
        try XCTUnwrap(Data(base64Encoded: value))
    }

    private func data(fromHex value: String) -> Data {
        var result = Data()
        result.reserveCapacity(value.count / 2)
        var index = value.startIndex
        while index < value.endIndex {
            let next = value.index(index, offsetBy: 2)
            guard let byte = UInt8(value[index..<next], radix: 16) else {
                preconditionFailure("invalid fixture hex")
            }
            result.append(byte)
            index = next
        }
        return result
    }

    private func outboxEntry(_ object: [String: Any]) throws -> OutboxEntry {
        OutboxEntry(
            destHashHex: try XCTUnwrap(object["destHashHex"] as? String),
            content: try XCTUnwrap(object["content"] as? String),
            method: try XCTUnwrap(object["method"] as? String),
            fieldsData: (object["fieldsData"] as? String).flatMap { Data(base64Encoded: $0) },
            messageHashHex: object["messageHashHex"] as? String,
            sendId: object["sendId"] as? String,
            createdAt: (object["createdAt"] as! NSNumber).doubleValue,
            failureFallbackMethod: object["failureFallbackMethod"] as? String
        )
    }

    private func assertCanonicalFields(
        _ fields: [UInt8: Any]?, file: StaticString = #filePath, line: UInt = #line
    ) throws {
        let icon = try XCTUnwrap(fields?[4] as? [Any], file: file, line: line)
        XCTAssertEqual(icon.count, 3, file: file, line: line)
        XCTAssertEqual(icon[0] as? String, "robot", file: file, line: line)
        XCTAssertEqual(icon[1] as? Data, data(fromHex: "010203"), file: file, line: line)
        XCTAssertEqual(icon[2] as? Data, data(fromHex: "040506"), file: file, line: line)

        let files = try XCTUnwrap(fields?[5] as? [Any], file: file, line: line)
        let attachment = try XCTUnwrap(files[0] as? [Any], file: file, line: line)
        XCTAssertEqual(attachment[0] as? String, "doc.txt", file: file, line: line)
        XCTAssertEqual(attachment[1] as? Data, data(fromHex: "0001feff"), file: file, line: line)

        let image = try XCTUnwrap(fields?[6] as? [Any], file: file, line: line)
        XCTAssertEqual(image[0] as? String, "png", file: file, line: line)
        XCTAssertEqual(image[1] as? Data, data(fromHex: "8950"), file: file, line: line)

        let meta = try XCTUnwrap(fields?[0xFD] as? [String: Any], file: file, line: line)
        XCTAssertEqual(meta["label"] as? String, "wire-safe", file: file, line: line)
        if let count = meta["count"] as? Int {
            XCTAssertEqual(count, -2, file: file, line: line)
        } else {
            // LxmfWireCodec preserves the legacy signed-integer representation
            // as Int64; LxmfFieldCodec exposes it as Int.
            XCTAssertEqual(meta["count"] as? Int64, -2, file: file, line: line)
        }
        XCTAssertEqual(meta["expires"] as? String, "never", file: file, line: line)
    }

    func testProxyAndMessagePackFixturesUseProductionCodecs() throws {
        let manifest = try manifest()
        let proxy = try dictionary(manifest["proxy"])
        for fixture in try array(proxy["requests"]) {
            let wire = try data(fromBase64: fixture["wireBase64"] as! String)
            let decoded = try XCTUnwrap(try ProxyIPC.decodeRequest(wire))
            let encoded = try ProxyIPC.encodeRequest(decoded)
            let roundTrip = try ProxyIPC.decodeRequest(encoded)
            XCTAssertEqual(decoded, roundTrip)
            let json = try JSONSerialization.jsonObject(with: Data(encoded.dropFirst(2))) as! [String: Any]
            if fixture["name"] as? String == "lxmfSend-without-optionals" {
                XCTAssertNil(json["sendId"])
                XCTAssertNil(json["failureFallbackMethod"])
            }
            if fixture["name"] as? String == "nomadnetFetch-null-form-fields" {
                XCTAssertNil(json["formFields"])
            }
        }
        for fixture in try array(proxy["responses"]) {
            let wire = try data(fromBase64: fixture["wireBase64"] as! String)
            let decoded = try XCTUnwrap(ProxyIPC.decodeResponse(wire))
            XCTAssertEqual(decoded, ProxyIPC.decodeResponse(ProxyIPC.encodeResponse(decoded)))
        }

        let messagePack = try dictionary(manifest["messagePack"])
        let fieldsData = data(fromHex: messagePack["fieldsHex"] as! String)
        let value = try unpackMsgPack(fieldsData)
        XCTAssertEqual(fieldsData, packMsgPack(value))
        try assertCanonicalFields(LxmfFieldCodec.unpack(fieldsData))
        let nullableData = data(fromHex: messagePack["nullableFieldsHex"] as! String)
        let nullableValue = try unpackMsgPack(nullableData)
        XCTAssertEqual(nullableData, packMsgPack(nullableValue))
        let nullableFields = try XCTUnwrap(LxmfFieldCodec.unpack(nullableData))
        let nullableMeta = try XCTUnwrap(nullableFields[0xFD] as? [String: Any])
        XCTAssertEqual(nullableMeta["flag"] as? Bool, true)
        XCTAssertTrue(nullableMeta["optional"] is NSNull)
        for key in ["inlineWireHex", "sidecarWireHex"] {
            let wire = data(fromHex: messagePack[key] as! String)
            try assertCanonicalFields(LxmfWireCodec.fields(fromWire: wire))
        }

        let eventsFixture = try array(proxy["responses"]).first {
            $0["name"] as? String == "drain-events"
        }
        let response = try XCTUnwrap(ProxyIPC.decodeResponse(
            try data(fromBase64: eventsFixture!["wireBase64"] as! String)
        ))
        guard case .ok(let payload) = response, let payload else {
            XCTFail("drain-events response must carry a payload")
            return
        }
        let events = try JSONDecoder().decode([ProxyEvent].self, from: payload)
        XCTAssertEqual(events.count, 2)
        XCTAssertEqual(events[0].seq, 41)
        XCTAssertNil(events[0].title)
        XCTAssertNil(events[0].rssi)
        XCTAssertEqual(events[1].state, "delivered")
        XCTAssertNil(events[1].reason)
    }

    func testOutboxFixtureAndSwiftWriterRoundTrip() throws {
        let manifest = try manifest()
        let outbox = try dictionary(manifest["outbox"])
        let expected = try outboxEntry(try dictionary(outbox["entry"]))
        let directory = FileManager.default.temporaryDirectory
            .appendingPathComponent("columba-swift-python-outbox-\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: directory) }

        let fixtureURL = directory.appendingPathComponent("fixture.outbox")
        try data(fromBase64: outbox["frameBase64"] as! String).write(to: fixtureURL)
        let fixtureQueue = OutboxQueue(fileURL: fixtureURL)
        XCTAssertEqual([expected], fixtureQueue.pending())

        let legacyURL = directory.appendingPathComponent("legacy.outbox")
        try data(fromBase64: outbox["legacyFrameBase64"] as! String).write(to: legacyURL)
        let legacy = OutboxQueue(fileURL: legacyURL).pending()
        XCTAssertEqual(1, legacy.count)
        XCTAssertNil(legacy[0].sendId)
        XCTAssertNil(legacy[0].fieldsData)
        XCTAssertEqual("legacy", legacy[0].content)

        let writtenURL = directory.appendingPathComponent("written.outbox")
        let queue = OutboxQueue(fileURL: writtenURL)
        XCTAssertTrue(queue.append(expected))
        XCTAssertEqual([expected], queue.pending())
    }

    func testDurableInboxAndVocabularyFixtures() throws {
        let manifest = try manifest()
        let inbox = try dictionary(manifest["inbox"])
        for object in try array(inbox["events"]) {
            let data = try JSONSerialization.data(withJSONObject: object)
            let event = try JSONDecoder().decode(ProxyEvent.self, from: data)
            XCTAssertEqual(event.seq, object["seq"] as? Int)
            if event.kind == "inbound" {
                XCTAssertNil(event.title)
                XCTAssertNil(event.rssi)
                XCTAssertEqual(event.snr, 4.5)
            } else {
                XCTAssertNil(event.reason)
            }
        }

        let vocabulary = try dictionary(manifest["vocabulary"])
        for object in try array(vocabulary["states"]) {
            let raw = UInt8((object["raw"] as! NSNumber).uint64Value)
            guard let state = GRDBState(rawValue: raw) else {
                XCTFail("unknown state fixture \(object)")
                return
            }
            XCTAssertEqual(object["semantic"] as? String, MessageRepository.mapState(state).rawValue)
        }
        for object in try array(vocabulary["methods"]) {
            let raw = UInt8((object["raw"] as! NSNumber).uint64Value)
            if object["name"] as? String == "unknown" {
                XCTAssertEqual(MessageRepository.mapMethod(raw), .unknown)
                XCTAssertEqual(MessageRepository.mapMethodToGRDB(.unknown), 0)
            } else {
                guard let method = GRDBDeliveryMethod(rawValue: raw) else {
                    XCTFail("unknown method fixture \(object)")
                    return
                }
                XCTAssertEqual(object["wire"] as? String, MessageRepository.mapMethod(method).rawValue)
                XCTAssertEqual(raw, MessageRepository.mapMethodToGRDB(MessageRepository.mapMethod(method)))
            }
        }
    }

    func testPythonPersistedInboundDatabaseReadsThroughRepositoryMapper() async throws {
        let manifest = try manifest()
        let inbound = try dictionary(manifest["inbound"])
        let identity = try dictionary(manifest["identity"])
        let sidecar = try dictionary(manifest["sidecar"])
        let container = FileManager.default.temporaryDirectory
            .appendingPathComponent("columba-swift-python-db-\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: container, withIntermediateDirectories: true)
        let database = container
            .appendingPathComponent("Columba")
            .appendingPathComponent(identity["configDirectory"] as! String)
            .appendingPathComponent(identity["databaseFile"] as! String)
        try FileManager.default.createDirectory(
            at: database.deletingLastPathComponent(), withIntermediateDirectories: true
        )
        try data(fromBase64: inbound["databaseBase64"] as! String).write(to: database)
        let sidecarURL = container
            .appendingPathComponent("Library/ne-wire")
            .appendingPathComponent(sidecar["fileName"] as! String)
        try FileManager.default.createDirectory(
            at: sidecarURL.deletingLastPathComponent(), withIntermediateDirectories: true
        )
        try data(fromHex: sidecar["wireHex"] as! String).write(to: sidecarURL)
        let previousContainer = MessageWireStore.containerURLOverride
        MessageWireStore.containerURLOverride = container
        defer {
            MessageWireStore.containerURLOverride = previousContainer
            try? FileManager.default.removeItem(at: container)
        }

        // The committed fixture is checkpointed in WAL mode without sidecars.
        // Keep a writable connection alive so read-only GRDB connections can
        // open the WAL shared memory beside the simulated NE writer.
        let writerPool = try DatabasePool(path: database.path)
        defer { try? writerPool.close() }
        try await writerPool.write { _ in }

        var configuration = Configuration()
        configuration.readonly = true
        let pool = try DatabasePool(path: database.path, configuration: configuration)
        defer { try? pool.close() }
        let messageColumns = try await pool.read { db in
            try String.fetchAll(db, sql: "SELECT name FROM pragma_table_info('messages')")
        }
        let conversationColumns = try await pool.read { db in
            try String.fetchAll(db, sql: "SELECT name FROM pragma_table_info('conversations')")
        }
        let indexes = try await pool.read { db in
            try Set(String.fetchAll(
                db, sql: "SELECT name FROM sqlite_master WHERE type = 'index'"
            ))
        }
        let userVersion = try await pool.read { db in
            try Int.fetchOne(db, sql: "PRAGMA user_version")
        }
        let schema = try dictionary(manifest["schema"])
        XCTAssertEqual(schema["version"] as? Int, userVersion)
        XCTAssertEqual(schema["messagesColumns"] as? [String], messageColumns)
        XCTAssertEqual(schema["conversationsColumns"] as? [String], conversationColumns)
        for name in schema["indexes"] as! [String] {
            XCTAssertTrue(indexes.contains(name))
        }

        let store = try MessageStore(path: database.path, readonly: true)
        let inlineID = data(fromHex: inbound["inlineMessageIdHex"] as! String)
        let sidecarID = data(fromHex: inbound["sidecarMessageIdHex"] as! String)
        let inlineRow = try await store.getMessageRecord(id: inlineID)
        let sidecarRow = try await store.getMessageRecord(id: sidecarID)
        let inline = try XCTUnwrap(inlineRow)
        let marked = try XCTUnwrap(sidecarRow)
        XCTAssertEqual(inline.packedLxmf, data(fromHex: inbound["inlineWireHex"] as! String))
        XCTAssertEqual(marked.packedLxmf, data(fromHex: sidecar["markerHex"] as! String))
        XCTAssertEqual(inline.state, GRDBState.delivered.rawValue)
        XCTAssertEqual(inline.method, GRDBDeliveryMethod.propagated.rawValue)
        XCTAssertEqual(marked.method, GRDBDeliveryMethod.opportunistic.rawValue)
        XCTAssertEqual(inline.rssi, -70)
        XCTAssertEqual(inline.snr, 4.5)
        XCTAssertNil(inline.q)
        XCTAssertEqual(inline.stamp, data(fromHex: String(repeating: "77", count: 16)))
        XCTAssertNil(inline.receivingInterface)
        XCTAssertNil(inline.sentInterface)
        XCTAssertNil(marked.rssi)
        XCTAssertNil(marked.snr)
        XCTAssertNil(marked.q)
        XCTAssertNil(marked.stamp)
        XCTAssertNil(marked.receivingInterface)
        XCTAssertNil(marked.sentInterface)
        XCTAssertNil(marked.replyToId)
        XCTAssertNil(marked.reactionsJson)

        let inlineRecord = MessageRepository.mapRecord(inline)
        let sidecarRecord = MessageRepository.mapRecord(marked)
        XCTAssertEqual(inlineRecord.direction, .inbound)
        XCTAssertEqual(inlineRecord.state, RNSAPI.LXMessageState.delivered.rawValue)
        XCTAssertEqual(inlineRecord.method, RNSAPI.LXDeliveryMethod.propagated.rawValue)
        XCTAssertEqual(sidecarRecord.method, RNSAPI.LXDeliveryMethod.opportunistic.rawValue)
        try assertCanonicalFields(LxmfFieldCodec.unpack(inlineRecord.packedLxmf))
        try assertCanonicalFields(LxmfFieldCodec.unpack(sidecarRecord.packedLxmf))
        let conversation = try await store.getConversation(
            hash: data(fromHex: String(repeating: "11", count: 16))
        )
        XCTAssertEqual(conversation?.unreadCount, 1)
    }

    func testConfigurationAndIdentityFixtureMatchSwiftWriter() throws {
        let manifest = try manifest()
        let configuration = try dictionary(manifest["configuration"])
        let interface = try dictionary(configuration["interface"])
        let options = try dictionary(configuration["options"])
        let entity = InterfaceEntity(
            id: try XCTUnwrap(interface["id"] as? String),
            name: try XCTUnwrap(interface["name"] as? String),
            type: .tcpClient,
            config: .tcpClient(TCPClientConfig(
                targetHost: try XCTUnwrap(interface["targetHost"] as? String),
                targetPort: UInt16((interface["targetPort"] as! NSNumber).uint16Value)
            )),
            createdAt: Date(timeIntervalSince1970: 0),
            updatedAt: Date(timeIntervalSince1970: 0)
        )
        let written = PythonConfigWriter.write(
            interfaces: [entity],
            enableTransport: options["enableTransport"] as? Bool ?? false,
            discoverInterfaces: options["discoverInterfaces"] as? Bool ?? false,
            autoconnectDiscoveredCount: (options["autoconnectDiscoveredCount"] as? NSNumber)?.intValue ?? 0,
            announceFilterEnabled: options["announceFilterEnabled"] as? Bool ?? false,
            announceAllowNodes: options["announceAllowNodes"] as? Bool ?? true,
            announceAllowCalls: options["announceAllowCalls"] as? Bool ?? true,
            announceMaxHops: (options["announceMaxHops"] as? NSNumber)?.intValue ?? 0,
            lowMemoryResourceReceive: options["lowMemoryResourceReceive"] as? Bool ?? false
        )
        let expected = try String(
            contentsOf: fixtures.appendingPathComponent(configuration["file"] as! String),
            encoding: .utf8
        )
        XCTAssertEqual(expected, written)

        let identity = try dictionary(manifest["identity"])
        XCTAssertEqual(32, data(fromHex: identity["identityHashHex"] as! String).count)
        XCTAssertEqual(64, data(fromHex: identity["privateKeyHex"] as! String).count)
        XCTAssertEqual(
            "python-\(identity["identityHashHex"] as! String)",
            identity["configDirectory"] as? String
        )
        XCTAssertEqual("com.columba.identity", identity["keychainService"] as? String)
        XCTAssertEqual("reticulum-identity", identity["keychainAccount"] as? String)
    }
}
