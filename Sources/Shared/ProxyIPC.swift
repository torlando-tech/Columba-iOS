//
//  ProxyIPC.swift
//  Shared (compiled into BOTH ColumbaApp and ColumbaNetworkExtension)
//
//  Track A5b — the app↔NE IPC envelope for the proxied send path.
//
//  In background hosting the Network Extension owns the canonical `lxmf.delivery`
//  destination + node (the in-NE Python RNS engine, `PythonNodeEngine`); the app
//  becomes a thin client that marshals node-owning operations (start / stop /
//  announce / status / persist / lxmf-send / …) to the NE over
//  `NETunnelProviderSession.sendProviderMessage`. This file defines the
//  request/response wire types and their JSON codec used by both ends:
//    • app side  → `ProxyRnsBackend` encodes a `ProxyRequest`, sends it, decodes
//      the `ProxyResponse`;
//    • NE side   → `PacketTunnelProvider.handleAppMessage` try-decodes a
//      `ProxyRequest`, dispatches to `PythonNodeEngine` (via `dispatchPython`),
//      encodes a `ProxyResponse`.
//
//  ── COLLISION RULE (HARD) ────────────────────────────────────────────────────
//  This file imports Foundation ONLY. It is linked into BOTH targets, so it must
//  not pull in RNSAPI / ReticulumSwift / LXMFSwift (RNSAPI's Compat layer
//  redeclares reticulum-swift type names, and those modules aren't even linked
//  into the NE). Node-owning operations therefore cross the seam as already-
//  serialized scalars / `Data` (hex strings, msgpack-packed field bytes, JSON),
//  never as protocol objects — exactly how `BackendEvent` / the `RnsLxmf` seam
//  keep things `Sendable`.
//
//  ── FRAMING / DISAMBIGUATION ─────────────────────────────────────────────────
//  The PoC dumb-pipe (`PacketTunnelProvider.handleAppMessage`) interprets the
//  FIRST byte of an inbound message as a `FrameInterfaceTag` (tcp = 0x01,
//  auto = 0x02) and forwards the remainder onto an NWConnection. A ProxyRequest
//  must be unambiguously distinguishable from such a frame so the NE can
//  detect-or-fall-through. We reserve a dedicated leading MAGIC byte
//  (`ProxyIPC.magic` = 0xF5) that the PoC tag space never uses, followed by a
//  protocol VERSION byte, then the JSON-encoded `ProxyRequest`. `handleAppMessage`
//  checks the magic prefix first; only on a match does it parse a ProxyRequest,
//  otherwise it falls through to the existing frame-forwarding path untouched.
//

import Foundation

// MARK: - Envelope framing

/// Wire-framing constants + helpers for the app↔NE IPC. Foundation-only
/// so it links into both targets. A request on the wire is:
///
///     [0xF5 magic][0x01 version][ JSON(ProxyRequest) … ]
///
/// and a response is the bare `JSON(ProxyResponse)` returned through the
/// `sendProviderMessage` completion handler (the response channel is already
/// 1:1 with the request, so it needs no magic/version framing — but it carries
/// its own `ProxyResponse` tag).
public enum ProxyIPC {

    /// Leading byte that marks a message as a `ProxyRequest` envelope
    /// rather than a raw PoC interface frame. Chosen well outside the
    /// `FrameInterfaceTag` value space (tcp = 0x01, auto = 0x02) so
    /// `handleAppMessage` can branch on the first byte with zero ambiguity.
    public static let magic: UInt8 = 0xF5

    /// Envelope format version. Bump if the framing (not the Codable payload,
    /// which evolves additively) ever changes incompatibly.
    public static let version: UInt8 = 0x01

    /// JSON encoder/decoder shared by both ends. Plain JSON keeps the codec
    /// Foundation-only (no MessagePack dependency at the seam) and is trivially
    /// debuggable; `Data` payloads inside the request/response ride as base64
    /// via `Data`'s default `Codable` conformance.
    private static let encoder = JSONEncoder()
    private static let decoder = JSONDecoder()

    // MARK: Request framing

    /// Encode a `ProxyRequest` into a magic+version-prefixed wire message.
    public static func encodeRequest(_ request: ProxyRequest) throws -> Data {
        var data = Data([magic, version])
        data.append(try encoder.encode(request))
        return data
    }

    /// True if `data` carries the proxy envelope magic prefix (i.e. it's a
    /// `ProxyRequest`, not a PoC frame). Cheap first-byte check used by
    /// `handleAppMessage` before attempting a decode.
    public static func isProxyRequest(_ data: Data) -> Bool {
        guard let first = data.first else { return false }
        return first == magic
    }

    /// Decode a magic+version-prefixed wire message back into a `ProxyRequest`.
    /// Returns `nil` if the magic/version prefix is absent or the version is
    /// unknown (caller falls through to the PoC path), and throws only if the
    /// prefix matched but the JSON body failed to decode.
    public static func decodeRequest(_ data: Data) throws -> ProxyRequest? {
        guard data.count >= 2, data[data.startIndex] == magic else { return nil }
        guard data[data.startIndex + 1] == version else { return nil }
        let body = data.dropFirst(2)
        return try decoder.decode(ProxyRequest.self, from: Data(body))
    }

    // MARK: Response framing

    /// Encode a `ProxyResponse` for the `sendProviderMessage` completion handler.
    public static func encodeResponse(_ response: ProxyResponse) -> Data {
        // The response is best-effort: if encoding ever failed we still want to
        // hand the app SOMETHING decodable, so fall back to a hand-rolled
        // `.error` JSON. (`ProxyResponse` is closed + all-Codable, so the throw
        // path is effectively unreachable; the fallback just removes `try` from
        // every NE call site.)
        if let data = try? encoder.encode(response) { return data }
        return Data(#"{"error":"encode-failed"}"#.utf8)
    }

    /// Decode a `ProxyResponse` returned by the NE. Returns `nil` on a nil /
    /// undecodable reply so the app can surface a transport-level failure.
    public static func decodeResponse(_ data: Data?) -> ProxyResponse? {
        guard let data, !data.isEmpty else { return nil }
        return try? decoder.decode(ProxyResponse.self, from: data)
    }
}

// MARK: - Staged files

/// A bounded byte range in the App-Group staged-fields directory. The reference
/// contains no payload bytes; both hosts resolve it through `AppGroupPaths`.
public struct StagedFileReference: Codable, Sendable, Equatable {
    public let fileName: String
    public let offset: UInt64
    public let length: UInt64

    public enum Error: Swift.Error {
        case invalidFileName
        case invalidRange
    }

    public init(fileName: String, offset: UInt64 = 0, length: UInt64) throws {
        guard Self.isValidFileName(fileName) else { throw Error.invalidFileName }
        guard Self.isValidRange(offset: offset, length: length) else { throw Error.invalidRange }
        self.fileName = fileName
        self.offset = offset
        self.length = length
    }

    private static func isValidFileName(_ fileName: String) -> Bool {
        !fileName.isEmpty && fileName != "." && fileName != ".." &&
        !fileName.contains("/") && !fileName.contains("\\") && !fileName.contains("\0") &&
        URL(fileURLWithPath: fileName).lastPathComponent == fileName
    }

    private static func isValidRange(offset: UInt64, length: UInt64) -> Bool {
        offset <= UInt64.max - length
    }

    static func isValid(fileName: String, offset: UInt64, length: UInt64) -> Bool {
        isValidFileName(fileName) && isValidRange(offset: offset, length: length)
    }

    private enum CodingKeys: String, CodingKey {
        case fileName, offset, length
    }

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        let fileName = try c.decode(String.self, forKey: .fileName)
        let offset = try c.decode(UInt64.self, forKey: .offset)
        let length = try c.decode(UInt64.self, forKey: .length)
        guard Self.isValid(fileName: fileName, offset: offset, length: length) else {
            throw DecodingError.dataCorruptedError(
                forKey: .fileName, in: c,
                debugDescription: "Invalid staged file name or byte range"
            )
        }
        self.fileName = fileName
        self.offset = offset
        self.length = length
    }
}

// MARK: - Request

/// A node-owning operation the app marshals to the NE. The set is
/// intentionally the A5b skeleton — the key lifecycle / announce / status /
/// persist / registered-hashes ops plus the primary `lxmfSend`. Richer ops
/// (reactions, telemetry, propagation sync, telephony links, nomadnet, transport
/// admin) are NOT proxied yet; `ProxyRnsBackend` answers those locally with an
/// `unsupportedInProxy` throw or a sensible no-op (see that type), so they never
/// reach this enum.
///
/// `Codable` via a discriminated union (`op` tag + flat associated fields). All
/// field types are JSON-native scalars or `Data` (base64), keeping the seam
/// Foundation-only and `Sendable`.
public enum ProxyRequest: Codable, Sendable, Equatable {

    /// Boot the NE node (mirrors `RnsCore.start`). The NE already loads the
    /// shared identity from the keychain group and computes the App-Group store
    /// path itself, so only the display name is marshaled; the response payload
    /// carries the learned `LocalInfo` (see `ProxyLocalInfo`).
    case start(displayName: String)

    /// Tear the NE node down (mirrors `RnsCore.stop`).
    case stop

    /// Emit an `lxmf.delivery` announce with the given display name
    /// (mirrors `RnsCore.announce`). Response payload: a Bool-as-JSON.
    case announce(displayName: String)

    /// Emit an `lxst.telephony` announce (mirrors `RnsCore.announceTelephony`).
    case announceTelephony(displayName: String)

    /// Transport diagnostic snapshot (mirrors `RnsCore.statusSnapshot`).
    /// Response payload: JSON-encoded `StatusSnapshot` (the NE encodes it with
    /// the same `snake_case` CodingKeys `StatusSnapshot` already declares, so the
    /// app decodes it straight back into `StatusSnapshot`).
    case statusSnapshot

    /// Flush pending router state to disk (mirrors `RnsCore.persist`).
    case resolvePath(destHashHex: String, timeout: Double)
    case discovery
    case persist
    case setPropagationNode(destHashHex: String, stampCost: Int)
    case propagationSync(timeout: Double)
    case cancelPropagationSync
    case incomingMessageLimit(limitKB: Int)
    case rememberPeer(destHashHex: String, publicKeyHex: String)

    /// Lowercase-hex destination hashes the NE node has registered
    /// (mirrors `RnsCore.registeredDestinationHashes`). Response payload:
    /// JSON `[String]`.
    case registeredDestinationHashes

    /// Heard-announce snapshot: the NE's PathTable entries for known aspects
    /// (lxmf.delivery / lxmf.propagation / lxst.telephony / nomadnetwork.node).
    /// The NE owns the transport in background hosting, so the app can't hear announces
    /// itself — it polls this and re-emits `.announce` BackendEvents, exactly
    /// what `SwiftRNSBackend`'s PathTable poller does locally in foreground hosting.
    /// Response payload: JSON `[ProxyHeardAnnounce]`.
    ///
    /// NOTE: superseded by `.drainEvents` for the live background-hosting event path. The
    /// NE's `drain_events()` drains the FULL event queue (inbound messages,
    /// delivery proofs, state, link, announces); `.heardAnnounces` maps only
    /// announce events and would discard the rest the moment it popped them.
    /// Kept only for compatibility.
    case heardAnnounces

    /// Advance the NE durable-event inbox cursor (Contract §5, architecture
    /// review Spec #5). The NE's `drain_inbox` is a bounded, NON-destructive
    /// read: it returns every unacked row (each carrying its `seq`) but does not
    /// delete. After the app has processed a drained batch it acks the highest
    /// `seq` in that batch; the NE then deletes only rows at or below the
    /// cursor. Unacked rows survive a lost drain reply or an app termination and
    /// are re-returned on the next drain (at-least-once delivery; announce
    /// dedup in the app makes the re-delivery idempotent). Response payload: a
    /// Bool-as-JSON (true on success). Fire-and-forget from the app's drain path.
    case ackInbox(maxSeq: Int)

    /// Drain the NE's full event queue (every `rns_bridge._put` kind: inbound,
    /// delivery, state, link_state, link_packet, link_identified, announce).
    /// This is the durable NE event bridge: the NE owns RNS in-process in background
    /// hosting, so the app can't observe delivery directly — it polls this and re-emits
    /// each event as a `BackendEvent`, exactly what the in-process foreground path's
    /// event drain does locally. Response payload: JSON `[ProxyEvent]`.
    case drainEvents

    /// Send an LXMF message (mirrors `RnsLxmf.sendLxmfMessage`). The structured
    /// fields the typed seam carries (image / attachments / icon / reply) are
    /// pre-assembled by the APP into the canonical on-wire field map and passed
    /// as MessagePack-packed `fieldsData` (empty = no fields) so the NE doesn't
    /// need RNSAPI's `LxmfFieldCodec` at this seam. `method` is the
    /// `LXDeliveryMethod` raw value ("opportunistic" / "direct" / "propagated" /
    /// …). Response payload: JSON-encoded `ProxySendOutcome`.
    ///
    /// `sendId` is the app-assigned stable submission id (architecture review
    /// P1 #6): the NE dedups on it so a lost live reply + outbox replay cannot
    /// double-send. Optional and `encodeIfPresent` so an absent id (a non-proxy
    /// caller) is a no-op on the wire.
    case lxmfSend(destHashHex: String, content: String, method: String, fieldsData: Data, sendId: String? = nil, failureFallbackMethod: String? = nil)

    /// Send fields borrowed from an App-Group file. Unlike `.lxmfSend`, this
    /// request carries only a stable staged-file reference and byte range.
    case lxmfSendStaged(destHashHex: String, content: String, method: String, stagedFile: StagedFileReference, sendId: String? = nil, failureFallbackMethod: String? = nil)

    /// Native BLE peer snapshot. The NE's Python RNS owns the BLE
    /// interface in background hosting (the app can't enumerate BLE peers itself), so
    /// the BLE connections screen polls this. Response payload: JSON
    /// `[BLEPeerSnapshot]`.
    case bleConnections

    /// Disconnect a specific BLE peer by its identity hash. The NE
    /// owns the radio in background hosting, so the app resolves identity→address and
    /// drops the link NE-side. Response payload: JSON `Bool` (true when a peer
    /// with that identity was connected and is now dropped).
    case bleDisconnect(identityHashHex: String)

    /// Fetch a NomadNet page over a one-shot RNS Link (mirrors
    /// `RnsNomadnet.fetchNomadNetPage`). Background hosting runs the fetch NE-side via the
    /// Python node's `nomadnet_fetch_op` (the NE owns transport/identity/pathTable);
    /// the app is the proxy. `timeoutSeconds` bounds each per-step wait NE-side;
    /// the app applies a slightly larger IPC deadline on top so a never-arriving
    /// reply can't hang. Response payload: JSON-encoded `ProxyNomadNetOutcome`.
    case nomadnetFetch(destHashHex: String, path: String, timeoutSeconds: Double, formFields: [String: String]?)

    // MARK: LXST telephony link ops (mirrors `RnsTelephony`).
    //
    // The NE Python RNS owns the live RNS.Link (it already has `open_link` /
    // `link_send` / `link_identify` / `link_teardown` + the inbound-link +
    // packet + identify callbacks that feed the `link_*` events). The app's
    // LXSTSwift `Telephone` drives the proxied `NetworkTransport` that marshals
    // these four ops across the seam; inbound frames ride the event drain.
    //
    /// Open an outbound RNS.Link to a destination (default aspect
    /// `lxst.telephony`). `identityPublicKeyHex` is the 64-byte public key used
    /// to build + verify the exact destination when the identity isn't recalled
    /// yet (may be ""). The NE performs a bounded path request (up to ~10s)
    /// before reporting unreachable, so the app applies an IPC deadline > 10s.
    /// Response payload: the NE's raw `{ok, link_id, reason}` JSON (the app
    /// decodes it; the shape matches the Python `open_link` return exactly).
    case openLink(destHashHex: String, aspect: String, identityPublicKeyHex: String)

    /// Send opaque bytes over an established link. `dataHex` is the hex payload
    /// (the NE wraps it in a single RNS.Packet). Response payload: a Bool
    /// (JSON `true`/`false`) - `ok` from the NE. A per-frame short IPC deadline
    /// on the app keeps a wedged NE from hanging the audio.
    case linkSend(linkId: Int, dataHex: String)

    /// Reveal our identity on the link (RNS LINKIDENTIFY) so the remote's
    /// `link_identified` event fires. Response payload: a Bool (JSON).
    case linkIdentify(linkId: Int)

    /// Tear down the link from our side (both peers' `link_state=closed` fires).
    /// Response payload: a Bool (JSON).
    case linkTeardown(linkId: Int)

    /// Hot-attach an interface to the NE's live RNS node without a restart
    /// (mirrors the in-process `PythonRNSBackend.addInterface` path). The NE's
    /// `rns_bridge.add_interface` re-reads the freshly-written shared config and
    /// `RNS.Reticulum.attach_interface`s the `[[name]]` section onto the running
    /// `Transport`. `name` is the ConfigObj section name the app's
    /// PythonConfigWriter emitted (the app rewrites the shared config BEFORE this
    /// op). Response payload: a Bool (JSON) — `ok` from the NE. The app applies a
    /// bounded IPC deadline so a wedged NE can't hang the toggle.
    case attachInterface(name: String)

    /// Hot-detach an interface from the NE's live RNS node without a restart
    /// (mirrors the in-process `PythonRNSBackend.removeInterface` path). The NE's
    /// `rns_bridge.remove_interface` calls `RNS.Reticulum.detach_interface`.
    /// Response payload: a Bool (JSON) — `ok` from the NE.
    case detachInterface(name: String)

    /// Snapshot the interface RNS would use to reach a destination
    /// (mirrors `RnsCore.nextHopInterface`, Android's
    /// `getNextHopInterfaceName`). The NE's `rns_bridge.next_hop_interface`
    /// reads `RNS.Transport.next_hop_interface` with the outbound
    /// propagation-link fallback. Response payload: a JSON `String?` —
    /// the interface display name, or null when no path is known.
    case nextHopInterface(destHashHex: String)

    // MARK: Codable (discriminated union)

    private enum CodingKeys: String, CodingKey {
        case op, displayName, destHashHex, content, method, fieldsData, stagedFile, sendId
        case path, timeoutSeconds, formFields
        case aspect, identityPublicKeyHex, linkId, dataHex
        case failureFallbackMethod
        case stampCost, limitKB, publicKeyHex
        case maxSeq, interfaceName
    }

    /// Stable discriminator strings (decoupled from the Swift case names so a
    /// rename can't silently break the wire).
    private enum Op: String, Codable {
        case setPropagationNode, propagationSync, cancelPropagationSync, incomingMessageLimit, rememberPeer
        case start, stop, announce, announceTelephony, statusSnapshot
        case resolvePath, discovery
        case persist, registeredDestinationHashes, lxmfSend, lxmfSendStaged, heardAnnounces
        case drainEvents, bleConnections, bleDisconnect, nomadnetFetch
        case openLink, linkSend, linkIdentify, linkTeardown
        case ackInbox
        case attachInterface, detachInterface, nextHopInterface
    }

    public func encode(to encoder: Encoder) throws {
        var c = encoder.container(keyedBy: CodingKeys.self)
        switch self {
        case .setPropagationNode(let hash, let cost):
            try c.encode(Op.setPropagationNode, forKey: .op)
            try c.encode(hash, forKey: .destHashHex)
            try c.encode(cost, forKey: .stampCost)
        case .propagationSync(let timeout):
            try c.encode(Op.propagationSync, forKey: .op)
            try c.encode(timeout, forKey: .timeoutSeconds)
        case .cancelPropagationSync:
            try c.encode(Op.cancelPropagationSync, forKey: .op)
        case .incomingMessageLimit(let limit):
            try c.encode(Op.incomingMessageLimit, forKey: .op)
            try c.encode(limit, forKey: .limitKB)
        case .rememberPeer(let hash, let key):
            try c.encode(Op.rememberPeer, forKey: .op)
            try c.encode(hash, forKey: .destHashHex)
            try c.encode(key, forKey: .publicKeyHex)
        case .start(let displayName):
            try c.encode(Op.start, forKey: .op)
            try c.encode(displayName, forKey: .displayName)
        case .stop:
            try c.encode(Op.stop, forKey: .op)
        case .announce(let displayName):
            try c.encode(Op.announce, forKey: .op)
            try c.encode(displayName, forKey: .displayName)
        case .announceTelephony(let displayName):
            try c.encode(Op.announceTelephony, forKey: .op)
            try c.encode(displayName, forKey: .displayName)
        case .statusSnapshot:
            try c.encode(Op.statusSnapshot, forKey: .op)
        case .resolvePath(let hash, let timeout):
            try c.encode(Op.resolvePath, forKey: .op)
            try c.encode(hash, forKey: .destHashHex)
            try c.encode(timeout, forKey: .timeoutSeconds)
        case .discovery:
            try c.encode(Op.discovery, forKey: .op)
        case .persist:
            try c.encode(Op.persist, forKey: .op)
        case .registeredDestinationHashes:
            try c.encode(Op.registeredDestinationHashes, forKey: .op)
        case .heardAnnounces:
            try c.encode(Op.heardAnnounces, forKey: .op)
        case .drainEvents:
            try c.encode(Op.drainEvents, forKey: .op)
        case .lxmfSend(let destHashHex, let content, let method, let fieldsData, let sendId, let fallback):
            try c.encode(Op.lxmfSend, forKey: .op)
            try c.encode(destHashHex, forKey: .destHashHex)
            try c.encode(content, forKey: .content)
            try c.encode(method, forKey: .method)
            try c.encode(fieldsData, forKey: .fieldsData)
            try c.encodeIfPresent(sendId, forKey: .sendId)
            try c.encodeIfPresent(fallback, forKey: .failureFallbackMethod)
        case .lxmfSendStaged(let destHashHex, let content, let method, let stagedFile, let sendId, let fallback):
            try c.encode(Op.lxmfSendStaged, forKey: .op)
            try c.encode(destHashHex, forKey: .destHashHex)
            try c.encode(content, forKey: .content)
            try c.encode(method, forKey: .method)
            try c.encode(stagedFile, forKey: .stagedFile)
            try c.encodeIfPresent(sendId, forKey: .sendId)
            try c.encodeIfPresent(fallback, forKey: .failureFallbackMethod)
        case .bleConnections:
            try c.encode(Op.bleConnections, forKey: .op)
        case .bleDisconnect(let identityHashHex):
            try c.encode(Op.bleDisconnect, forKey: .op)
            try c.encode(identityHashHex, forKey: .destHashHex)
        case .nomadnetFetch(let destHashHex, let path, let timeoutSeconds, let formFields):
            try c.encode(Op.nomadnetFetch, forKey: .op)
            try c.encode(destHashHex, forKey: .destHashHex)
            try c.encode(path, forKey: .path)
            try c.encode(timeoutSeconds, forKey: .timeoutSeconds)
            try c.encodeIfPresent(formFields, forKey: .formFields)
        case .openLink(let destHashHex, let aspect, let identityPublicKeyHex):
            try c.encode(Op.openLink, forKey: .op)
            try c.encode(destHashHex, forKey: .destHashHex)
            try c.encode(aspect, forKey: .aspect)
            try c.encode(identityPublicKeyHex, forKey: .identityPublicKeyHex)
        case .linkSend(let linkId, let dataHex):
            try c.encode(Op.linkSend, forKey: .op)
            try c.encode(linkId, forKey: .linkId)
            try c.encode(dataHex, forKey: .dataHex)
        case .linkIdentify(let linkId):
            try c.encode(Op.linkIdentify, forKey: .op)
            try c.encode(linkId, forKey: .linkId)
        case .linkTeardown(let linkId):
            try c.encode(Op.linkTeardown, forKey: .op)
            try c.encode(linkId, forKey: .linkId)
        case .ackInbox(let maxSeq):
            try c.encode(Op.ackInbox, forKey: .op)
            try c.encode(maxSeq, forKey: .maxSeq)
        case .attachInterface(let name):
            try c.encode(Op.attachInterface, forKey: .op)
            try c.encode(name, forKey: .interfaceName)
        case .detachInterface(let name):
            try c.encode(Op.detachInterface, forKey: .op)
            try c.encode(name, forKey: .interfaceName)
        case .nextHopInterface(let destHashHex):
            try c.encode(Op.nextHopInterface, forKey: .op)
            try c.encode(destHashHex, forKey: .destHashHex)
        }
    }

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        let op = try c.decode(Op.self, forKey: .op)
        switch op {
        case .setPropagationNode:
            self = .setPropagationNode(destHashHex: try c.decode(String.self, forKey: .destHashHex), stampCost: try c.decode(Int.self, forKey: .stampCost))
        case .propagationSync:
            self = .propagationSync(timeout: try c.decode(Double.self, forKey: .timeoutSeconds))
        case .cancelPropagationSync: self = .cancelPropagationSync
        case .incomingMessageLimit:
            self = .incomingMessageLimit(limitKB: try c.decode(Int.self, forKey: .limitKB))
        case .rememberPeer:
            self = .rememberPeer(destHashHex: try c.decode(String.self, forKey: .destHashHex), publicKeyHex: try c.decode(String.self, forKey: .publicKeyHex))
        case .start:
            self = .start(displayName: try c.decode(String.self, forKey: .displayName))
        case .stop:
            self = .stop
        case .announce:
            self = .announce(displayName: try c.decode(String.self, forKey: .displayName))
        case .announceTelephony:
            self = .announceTelephony(displayName: try c.decode(String.self, forKey: .displayName))
        case .statusSnapshot:
            self = .statusSnapshot
        case .resolvePath:
            self = .resolvePath(destHashHex: try c.decode(String.self, forKey: .destHashHex), timeout: try c.decode(Double.self, forKey: .timeoutSeconds))
        case .discovery: self = .discovery
        case .persist:
            self = .persist
        case .registeredDestinationHashes:
            self = .registeredDestinationHashes
        case .heardAnnounces:
            self = .heardAnnounces
        case .drainEvents:
            self = .drainEvents
        case .lxmfSend:
            self = .lxmfSend(
                destHashHex: try c.decode(String.self, forKey: .destHashHex),
                content: try c.decode(String.self, forKey: .content),
                method: try c.decode(String.self, forKey: .method),
                fieldsData: try c.decode(Data.self, forKey: .fieldsData),
                sendId: try c.decodeIfPresent(String.self, forKey: .sendId),
                failureFallbackMethod: try c.decodeIfPresent(String.self, forKey: .failureFallbackMethod)
            )
        case .lxmfSendStaged:
            self = .lxmfSendStaged(
                destHashHex: try c.decode(String.self, forKey: .destHashHex),
                content: try c.decode(String.self, forKey: .content),
                method: try c.decode(String.self, forKey: .method),
                stagedFile: try c.decode(StagedFileReference.self, forKey: .stagedFile),
                sendId: try c.decodeIfPresent(String.self, forKey: .sendId),
                failureFallbackMethod: try c.decodeIfPresent(String.self, forKey: .failureFallbackMethod)
            )
        case .bleConnections:
            self = .bleConnections
        case .bleDisconnect:
            self = .bleDisconnect(identityHashHex: try c.decode(String.self, forKey: .destHashHex))
        case .nomadnetFetch:
            self = .nomadnetFetch(
                destHashHex: try c.decode(String.self, forKey: .destHashHex),
                path: try c.decode(String.self, forKey: .path),
                timeoutSeconds: try c.decode(Double.self, forKey: .timeoutSeconds),
                formFields: try c.decodeIfPresent([String: String].self, forKey: .formFields)
            )
        case .openLink:
            self = .openLink(
                destHashHex: try c.decode(String.self, forKey: .destHashHex),
                aspect: try c.decode(String.self, forKey: .aspect),
                identityPublicKeyHex: try c.decode(String.self, forKey: .identityPublicKeyHex)
            )
        case .linkSend:
            self = .linkSend(
                linkId: try c.decode(Int.self, forKey: .linkId),
                dataHex: try c.decode(String.self, forKey: .dataHex)
            )
        case .linkIdentify:
            self = .linkIdentify(linkId: try c.decode(Int.self, forKey: .linkId))
        case .linkTeardown:
            self = .linkTeardown(linkId: try c.decode(Int.self, forKey: .linkId))
        case .ackInbox:
            self = .ackInbox(maxSeq: try c.decode(Int.self, forKey: .maxSeq))
        case .attachInterface:
            self = .attachInterface(name: try c.decode(String.self, forKey: .interfaceName))
        case .detachInterface:
            self = .detachInterface(name: try c.decode(String.self, forKey: .interfaceName))
        case .nextHopInterface:
            self = .nextHopInterface(destHashHex: try c.decode(String.self, forKey: .destHashHex))
        }
    }
}

/// Wire DTO for one native BLE peer (the NE's Python BLE peer info
/// mapped to a `Codable` shape). The app maps
/// these onto its `BLEConnectionInfo` UI model in `ProxyRnsBackend.bleConnections()`.
public struct BLEPeerSnapshot: Codable, Sendable, Equatable {
    public let identityHash: String
    public let isOutgoing: Bool
    public let rssi: Int
    public let mtu: Int
    public let connectedAt: Date
    public let lastActivity: Date
    public let bytesSent: Int
    public let bytesReceived: Int
    public let packetsSent: Int
    public let packetsReceived: Int

    public init(identityHash: String, isOutgoing: Bool, rssi: Int, mtu: Int,
                connectedAt: Date, lastActivity: Date, bytesSent: Int,
                bytesReceived: Int, packetsSent: Int, packetsReceived: Int) {
        self.identityHash = identityHash
        self.isOutgoing = isOutgoing
        self.rssi = rssi
        self.mtu = mtu
        self.connectedAt = connectedAt
        self.lastActivity = lastActivity
        self.bytesSent = bytesSent
        self.bytesReceived = bytesReceived
        self.packetsSent = packetsSent
        self.packetsReceived = packetsReceived
    }
}

// MARK: - Response

/// The NE's reply to a `ProxyRequest`. `.ok` optionally carries an op-specific
/// JSON payload (e.g. an encoded `ProxyLocalInfo` for `.start`, a `Bool` for
/// `.announce`, `StatusSnapshot` JSON for `.statusSnapshot`); `.error` carries a
/// human-readable reason; `.unsupported` means the NE node isn't running (or the
/// op isn't handled NE-side yet) so the app can degrade gracefully.
public enum ProxyResponse: Codable, Sendable, Equatable {
    case ok(Data?)
    case error(String)
    case unsupported

    private enum CodingKeys: String, CodingKey {
        case kind, payload, error
    }

    private enum Kind: String, Codable {
        case ok, error, unsupported
    }

    public func encode(to encoder: Encoder) throws {
        var c = encoder.container(keyedBy: CodingKeys.self)
        switch self {
        case .ok(let payload):
            try c.encode(Kind.ok, forKey: .kind)
            try c.encodeIfPresent(payload, forKey: .payload)
        case .error(let message):
            try c.encode(Kind.error, forKey: .kind)
            try c.encode(message, forKey: .error)
        case .unsupported:
            try c.encode(Kind.unsupported, forKey: .kind)
        }
    }

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        switch try c.decode(Kind.self, forKey: .kind) {
        case .ok:
            self = .ok(try c.decodeIfPresent(Data.self, forKey: .payload))
        case .error:
            self = .error(try c.decode(String.self, forKey: .error))
        case .unsupported:
            self = .unsupported
        }
    }
}

// MARK: - Payload DTOs (mirror the RNSAPI seam types, Foundation-only)
//
// These mirror the RNSAPI DTOs (`LocalInfo`, `SendOutcome`) the proxy needs to
// reconstruct, but are declared HERE (Foundation-only, `Codable`) so the wire
// codec doesn't depend on RNSAPI. `ProxyRnsBackend` maps these back onto the
// real `LocalInfo` / `SendOutcome`; the NE encodes them without ever importing
// RNSAPI. `StatusSnapshot` is NOT mirrored — it's already `Decodable` with
// stable `snake_case` keys, and only the APP side decodes it, so the NE encodes
// an equivalent JSON object inline.

/// `Codable` mirror of `RNSAPI.LocalInfo` for the `.start` response payload.
public struct ProxyLocalInfo: Codable, Sendable, Equatable {
    public let identityHash: String
    public let destinationHash: String
    public init(identityHash: String, destinationHash: String) {
        self.identityHash = identityHash
        self.destinationHash = destinationHash
    }
}

/// `Codable` mirror of `RNSAPI.SendOutcome` for the `.lxmfSend` response payload.
/// Encodes the case as a discriminator plus an optional associated string so the
/// app can reconstruct the exact `SendOutcome` case (including
/// `.queued(messageHash:)` and `.other(_)`).
public struct ProxySendOutcome: Codable, Sendable, Equatable {
    public enum Kind: String, Codable, Sendable {
        case queued, requestingPath, badHash, notStarted, other
    }
    public let kind: Kind
    /// `messageHash` for `.queued`; the reason string for `.other`; nil otherwise.
    public let detail: String?
    /// `false` when the NE could not persist the sendId to the sent-ID store
    /// (file open/write failure). The send still went out, but the lost-reply
    /// double-send guard is degraded for this message. `nil` (the common case)
    /// means the ID was persisted or there was no ID to persist.
    public let idPersisted: Bool?

    public init(kind: Kind, detail: String? = nil, idPersisted: Bool? = nil) {
        self.kind = kind
        self.detail = detail
        self.idPersisted = idPersisted
    }
}

/// `Codable` mirror of a NomadNet fetch result for the `.nomadnetFetch` response
/// payload. The NE encodes the Python `nomadnet_fetch_op` result it produced; the app maps
/// it back onto `RNSAPI.NomadNetFetchResult`. `status` is the
/// `NomadNetFetchResult.Status` raw value; `data` (the page bytes) rides as
/// base64 JSON.
public struct ProxyNomadNetOutcome: Codable, Sendable, Equatable {
    public let ok: Bool
    public let status: String
    public let data: Data
    public let contentType: String

    public init(ok: Bool, status: String, data: Data, contentType: String) {
        self.ok = ok
        self.status = status
        self.data = data
        self.contentType = contentType
    }
}

/// `Codable` mirror of a heard announce — the fields of a `BackendEvent.announce`
/// — Foundation-only so it crosses the seam. The NE builds these from its
/// transport's PathTable (`heardAnnounces` response); `ProxyRnsBackend` polls and
/// re-emits each as a `.announce` event, so the app's existing announce handling
/// (`AppServices` `for await event in backend.events`) works unchanged in background hosting.
public struct ProxyHeardAnnounce: Codable, Sendable, Equatable {
    public let destHashHex: String
    public let appDataHex: String
    public let aspect: String
    public let publicKeysHex: String
    public let interfaceName: String
    public let hops: Int
    /// Last-heard time, epoch seconds (the proxy diffs on this to emit only
    /// newly-seen / freshly re-announced destinations).
    public let timestamp: Double

    public init(destHashHex: String, appDataHex: String, aspect: String,
                publicKeysHex: String, interfaceName: String, hops: Int, timestamp: Double) {
        self.destHashHex = destHashHex
        self.appDataHex = appDataHex
        self.aspect = aspect
        self.publicKeysHex = publicKeysHex
        self.interfaceName = interfaceName
        self.hops = hops
        self.timestamp = timestamp
    }
}

/// `Codable` mirror of a `rns_bridge` drained event — the union of every
/// `BackendEvent` kind — Foundation-only so it crosses the NE↔app seam. The NE
/// maps each `drain_events()` dict (snake_case) onto this; `ProxyRnsBackend`
/// maps each kind back onto a `BackendEvent` and yields it on `eventStream`, so
/// the app's existing `for await event in backend.events` consumer
/// (`handlePythonEvent` → `persistInboundFromPython` / delivery proofs / link)
/// works unchanged in background hosting.
///
/// Every field is optional because each `kind` only populates a subset (the
/// Python `_put` payload is per-kind). `kind` + `t` are always present.
public struct ProxyEvent: Codable, Sendable, Equatable {
    public let kind: String
    /// Epoch seconds.
    public let t: Double

    // announce
    public let destHashHex: String?
    public let appDataHex: String?
    public let aspect: String?
    public let publicKeysHex: String?
    public let interfaceName: String?
    public let hops: Int?

    // inbound
    public let sourceHashHex: String?
    public let messageHashHex: String?
    public let content: String?
    public let title: String?
    /// MessagePack-packed LXMF field map, hex ("" when none).
    public let fieldsHex: String?
    /// Delivery method raw value ("opportunistic" / "direct" / "propagated" /
    /// "paper" / "" when unknown). Shared by inbound and delivery.
    public let method: String?

    // delivery
    public let state: String?
    public let reason: String?

    // signal metrics (inbound)
    public let rssi: Double?
    public let snr: Double?

    // link_state / link_packet / link_identified
    public let linkId: Int?
    public let dataHex: String?
    public let identityHashHex: String?
    public let inbound: Bool?
    /// `link_identified` only: the remote's 64-byte public key (X25519 ||
    /// Ed25519), hex. Lets the app compute the caller's
    /// `<identity>.lxmf.delivery` contact hash (the identity hash alone is not
    /// enough - the delivery hash derives from the full public-key blob).
    public let publicKeyHex: String?
    /// Durable-inbox cursor `seq` (architecture review Spec #5). Present on every
    /// event drained from the durable inbox: both iOS hosting modes pass
    /// `host_persistence: "ne"` through the shared `PythonNodeEngine`, so the
    /// foreground and background drains both return `seq`; the app acks the
    /// highest `seq` in a batch via `.ackInbox` so unacked rows survive a lost
    /// reply / app death. Absent only on non-durable Python API paths that do not
    /// opt into `host_persistence: "ne"`.
    public let seq: Int?
    /// Router health probe (diagnostic build, kind "health"): outbound
    /// messages still in the LXMF router's pending queue + seconds since the
    /// jobloop last started a tick. `threads` is a faulthandler dump
    /// captured when the age exceeds 90s - stack frames only, no locals
    /// (PII-free by construction).
    public let pending: Int?
    public let hbAge: Double?
    public let threads: String?

    public init(
        kind: String, t: Double,
        destHashHex: String? = nil, appDataHex: String? = nil, aspect: String? = nil,
        publicKeysHex: String? = nil, interfaceName: String? = nil, hops: Int? = nil,
        sourceHashHex: String? = nil, messageHashHex: String? = nil, content: String? = nil,
        title: String? = nil, fieldsHex: String? = nil, method: String? = nil,
        state: String? = nil, reason: String? = nil, rssi: Double? = nil, snr: Double? = nil,
        linkId: Int? = nil, dataHex: String? = nil, identityHashHex: String? = nil, inbound: Bool? = nil,
        publicKeyHex: String? = nil, seq: Int? = nil,
        pending: Int? = nil, hbAge: Double? = nil, threads: String? = nil
    ) {
        self.kind = kind
        self.t = t
        self.destHashHex = destHashHex
        self.appDataHex = appDataHex
        self.aspect = aspect
        self.publicKeysHex = publicKeysHex
        self.interfaceName = interfaceName
        self.hops = hops
        self.sourceHashHex = sourceHashHex
        self.messageHashHex = messageHashHex
        self.content = content
        self.title = title
        self.fieldsHex = fieldsHex
        self.method = method
        self.state = state
        self.reason = reason
        self.rssi = rssi
        self.snr = snr
        self.linkId = linkId
        self.dataHex = dataHex
        self.identityHashHex = identityHashHex
        self.inbound = inbound
        self.publicKeyHex = publicKeyHex
        self.seq = seq
        self.pending = pending
        self.hbAge = hbAge
        self.threads = threads
    }

    private enum CodingKeys: String, CodingKey {
        case kind, t
        case destHashHex = "dest_hash", appDataHex = "app_data", aspect
        case publicKeysHex = "public_keys", interfaceName = "interface_name", hops
        case sourceHashHex = "source_hash", messageHashHex = "message_hash"
        case content, title, fieldsHex = "fields_hex", method
        case state, reason, rssi, snr
        case linkId = "link_id", dataHex = "data_hex", identityHashHex = "identity_hash"
        case inbound
        case publicKeyHex = "public_key"
        case seq
        case pending, threads
        case hbAge = "hb_age"
    }
}
