/// Parses the peer name and host endpoint from Python's friendly interface
/// description, such as `TCPInterface[Home/10.0.4.63:4242]`.
enum FriendlyEndpointParser {
    /// Returns the peer and endpoint, or nil for values without a bracketed
    /// endpoint. The bracketed content is split on the last `/` so peer names
    /// containing spaces or slashes and bracketed IPv6 endpoints survive.
    static func parse(_ friendly: String) -> (peer: String?, endpoint: String?) {
        guard let open = friendly.firstIndex(of: "["),
              let close = friendly.lastIndex(of: "]"),
              open < close else { return (nil, nil) }
        let inner = friendly[friendly.index(after: open)..<close]
        // Only treat it as a peer/endpoint split when there's a "/" AND the
        // last segment looks host-ish (contains ":" or a dotted-quad). This
        // keeps "en0/fe80::1"-style AutoInterfacePeer addresses from being
        // mislabelled, though that path is handled separately.
        guard let slash = inner.lastIndex(of: "/"), slash > inner.startIndex else {
            return (String(inner), nil)
        }
        let peer = String(inner[inner.startIndex..<slash])
        let endpoint = String(inner[inner.index(after: slash)...])
        let endpointLooksHostlike = endpoint.contains(":") || endpoint.split(separator: ".").count >= 2
        guard endpointLooksHostlike else { return (peer, nil) }
        return (peer, endpoint)
    }
}
