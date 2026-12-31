import Foundation
import RNSAPI

/// Only the transport varies. All UI mapping, inbox replay, field encoding,
/// outbox admission, and node commands are identical in both hosting modes.
@available(iOS 17.0, macOS 14.0, *)
enum BackendFactory {
    static func make(
        mode: NodeHostingMode,
        proxySend: @escaping @Sendable (Data) async -> Data?,
        outboxQueue: OutboxQueue? = nil
    ) throws -> any RnsBackend {
        let queue: OutboxQueue
        if let outboxQueue {
            queue = outboxQueue
        } else {
            queue = try OutboxQueue()
        }
        switch mode {
        case .networkExtension:
            return ProxyRnsBackend(send: proxySend, outboxQueue: queue)
        case .foreground:
            let local = LocalNodeAdapter()
            return ProxyRnsBackend(send: { await local.send($0) }, outboxQueue: queue)
        }
    }
}
