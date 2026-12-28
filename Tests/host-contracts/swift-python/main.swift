import Foundation

// OutboxQueue's default initializer uses this app-group constant. The harness
// uses the explicit fileURL initializer, but the symbol is still required at
// compile time when compiling the production file standalone.
public let appGroupIdentifier = "group.network.columba.Columba"

func required<T>(_ value: T?) throws -> T {
    guard let value else {
        throw CocoaError(.keyValueValidation)
    }
    return value
}

let arguments = CommandLine.arguments
guard arguments.count == 3 else {
    fatalError("usage: roundtrip MANIFEST OUTPUT_DIRECTORY")
}
let manifestURL = URL(fileURLWithPath: arguments[1])
let output = URL(fileURLWithPath: arguments[2], isDirectory: true)
let object = try JSONSerialization.jsonObject(with: Data(contentsOf: manifestURL))
let manifest = try required(object as? [String: Any])
let outbox = try required(manifest["outbox"] as? [String: Any])
let entryObject = try required(outbox["entry"] as? [String: Any])
let fields = Data(base64Encoded: try required(entryObject["fieldsData"] as? String))!
let entry = OutboxEntry(
    destHashHex: try required(entryObject["destHashHex"] as? String),
    content: try required(entryObject["content"] as? String),
    method: try required(entryObject["method"] as? String),
    fieldsData: fields,
    messageHashHex: entryObject["messageHashHex"] as? String,
    sendId: entryObject["sendId"] as? String,
    createdAt: try required(entryObject["createdAt"] as? NSNumber).doubleValue,
    failureFallbackMethod: entryObject["failureFallbackMethod"] as? String
)
let queue = OutboxQueue(fileURL: output.appendingPathComponent("outbox.bin"))
guard queue.append(entry) else {
    fatalError("real OutboxQueue.append failed")
}

let proxy = try required(manifest["proxy"] as? [String: Any])
let requests = try required(proxy["requests"] as? [[String: Any]])
let requestObject = try required(requests[0]["payload"] as? [String: Any])
let requestFields = Data(base64Encoded: try required(
    requestObject["fieldsData"] as? String
))!
let request = ProxyRequest.lxmfSend(
    destHashHex: try required(requestObject["destHashHex"] as? String),
    content: try required(requestObject["content"] as? String),
    method: try required(requestObject["method"] as? String),
    fieldsData: requestFields,
    sendId: requestObject["sendId"] as? String,
    failureFallbackMethod: requestObject["failureFallbackMethod"] as? String
)
try ProxyIPC.encodeRequest(request).write(
    to: output.appendingPathComponent("request.bin")
)

let responses = try required(proxy["responses"] as? [[String: Any]])
let responseFixture = try required(responses.first {
    $0["name"] as? String == "ok-with-payload"
})
let responseObject = try required(responseFixture["payload"] as? [String: Any])
let responsePayload = Data(base64Encoded: try required(
    responseObject["payload"] as? String
))!
try ProxyIPC.encodeResponse(.ok(responsePayload)).write(
    to: output.appendingPathComponent("response.bin")
)
try ProxyIPC.encodeResponse(.ok(nil)).write(
    to: output.appendingPathComponent("empty-response.bin")
)
