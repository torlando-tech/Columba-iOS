import Foundation
import RNSAPI
#if canImport(Darwin)
import Darwin
#endif

/// Low-overhead, privacy-safe runtime instrumentation for physical-device soak tests.
///
/// Samples cumulative process CPU every 15 seconds, observes thermal-state changes,
/// and aggregates announce and path-table persistence activity. Diagnostic output
/// contains counts and interface classes only: no endpoints, hashes, names, or content.
final class RuntimeActivityMonitor: @unchecked Sendable {
    static let shared = RuntimeActivityMonitor()

    struct Lease: Hashable, Sendable {
        fileprivate let generation: UInt64
        fileprivate let identifier: UInt64
        fileprivate let monitor: ObjectIdentifier
    }

    private enum AnnounceSource {
        case tcp
        case ble
        case auto
        case other
    }

    private struct Counters {
        var announceTCP = 0
        var announceBLE = 0
        var announceAuto = 0
        var announceOther = 0
        var pathWrites = 0
        var pathWriteMilliseconds = 0.0
        var pathWriteMaxMilliseconds = 0.0

        var announceTotal: Int {
            announceTCP + announceBLE + announceAuto + announceOther
        }
    }

    private let lock = NSLock()
    private let queue = DispatchQueue(label: "network.columba.runtime-activity", qos: .utility)
    private var timer: DispatchSourceTimer?
    private var thermalObserver: NSObjectProtocol?
    private var counters = Counters()
    private var lastSampleUptime = ProcessInfo.processInfo.systemUptime
    private var lastCPUSeconds = 0.0
    private var generationCounter: UInt64 = 0
    private var activeGeneration: UInt64?
    private var nextLeaseIdentifier: UInt64 = 0
    private var activeLeases: Set<Lease> = []

    init() {}

    var activeLeaseCountForTesting: Int {
        lock.lock()
        defer { lock.unlock() }
        return activeLeases.count
    }

    var isRunningForTesting: Bool {
        lock.lock()
        defer { lock.unlock() }
        return activeGeneration != nil
    }

    func acquire() -> Lease {
        lock.lock()
        nextLeaseIdentifier &+= 1

        if let generation = activeGeneration {
            let lease = Lease(
                generation: generation,
                identifier: nextLeaseIdentifier,
                monitor: ObjectIdentifier(self)
            )
            activeLeases.insert(lease)
            lock.unlock()
            return lease
        }

        precondition(timer == nil && activeLeases.isEmpty)
        generationCounter &+= 1
        let generation = generationCounter
        activeGeneration = generation
        let lease = Lease(
            generation: generation,
            identifier: nextLeaseIdentifier,
            monitor: ObjectIdentifier(self)
        )
        activeLeases.insert(lease)
        counters = Counters()
        lastSampleUptime = ProcessInfo.processInfo.systemUptime
        lastCPUSeconds = Self.processCPUSeconds()

        let timer = DispatchSource.makeTimerSource(queue: queue)
        timer.schedule(deadline: .now() + 15, repeating: 15)
        timer.setEventHandler { [weak self] in
            self?.emitSample(reason: "periodic", generation: generation)
        }
        self.timer = timer
        thermalObserver = NotificationCenter.default.addObserver(
            forName: ProcessInfo.thermalStateDidChangeNotification,
            object: nil,
            queue: nil
        ) { [weak self] _ in
            self?.emitSample(reason: "thermal_change", generation: generation)
        }
        lock.unlock()

        timer.activate()
        emitSample(reason: "start", generation: generation)
        return lease
    }

    func release(_ lease: Lease) {
        lock.lock()
        guard lease.monitor == ObjectIdentifier(self),
              activeGeneration == lease.generation,
              activeLeases.remove(lease) != nil else {
            lock.unlock()
            return
        }
        guard activeLeases.isEmpty else {
            lock.unlock()
            return
        }
        guard let timer else {
            activeGeneration = nil
            lock.unlock()
            return
        }

        let observer = thermalObserver
        let finalLine = makeSampleLineLocked(reason: "stop")
        activeGeneration = nil

        // The last release owns teardown while holding the monitor lock. New
        // acquisitions and accepted callbacks cannot cross the final sample.
        timer.setEventHandler {}
        timer.cancel()
        if let observer {
            NotificationCenter.default.removeObserver(observer)
        }
        DiagLog.log(finalLine)
        self.timer = nil
        thermalObserver = nil
        lock.unlock()
    }

    func recordAnnounce(interfaceName: String, configuredType: InterfaceType?) {
        let source = Self.classify(
            interfaceName: interfaceName,
            configuredType: configuredType
        )
        lock.lock()
        guard activeGeneration != nil else {
            lock.unlock()
            return
        }
        switch source {
        case .tcp: counters.announceTCP += 1
        case .ble: counters.announceBLE += 1
        case .auto: counters.announceAuto += 1
        case .other: counters.announceOther += 1
        }
        lock.unlock()
    }

    func recordPathTableWrite(durationMilliseconds: Double) {
        lock.lock()
        guard activeGeneration != nil else {
            lock.unlock()
            return
        }
        counters.pathWrites += 1
        counters.pathWriteMilliseconds += durationMilliseconds
        counters.pathWriteMaxMilliseconds = max(
            counters.pathWriteMaxMilliseconds,
            durationMilliseconds
        )
        lock.unlock()
    }

    private static func classify(
        interfaceName: String,
        configuredType: InterfaceType?
    ) -> AnnounceSource {
        if let configuredType {
            switch configuredType {
            case .tcpClient, .tcpServer: return .tcp
            case .ble: return .ble
            case .autoInterface, .multipeer: return .auto
            case .rnode: return .other
            }
        }

        // Dynamically spawned Auto/BLE peer interfaces do not have a matching
        // InterfaceEntity, so retain a class-name fallback for those children.
        let normalized = interfaceName.lowercased()
        if normalized.contains("tcp") { return .tcp }
        if normalized.contains("bluetooth") || normalized.contains("ble") { return .ble }
        if normalized.contains("auto") || normalized.contains("multipeer") { return .auto }
        return .other
    }

    private func emitSample(reason: String, generation: UInt64) {
        lock.lock()
        guard activeGeneration == generation else {
            lock.unlock()
            return
        }
        let line = makeSampleLineLocked(reason: reason)
        // Publication is part of the generation's critical section. Teardown
        // cannot capture its final sample until every accepted callback line
        // has reached the diagnostic stream.
        DiagLog.log(line)
        lock.unlock()
    }

    /// Build and reset one interval while the caller holds `lock`.
    private func makeSampleLineLocked(reason: String) -> String {
        let now = ProcessInfo.processInfo.systemUptime
        let cpuNow = Self.processCPUSeconds()
        let elapsed = max(0.001, now - lastSampleUptime)
        let cpuPercent = max(0, cpuNow - lastCPUSeconds) / elapsed * 100
        let snapshot = counters
        counters = Counters()
        lastSampleUptime = now
        lastCPUSeconds = cpuNow

        let announceRate = Double(snapshot.announceTotal) / elapsed * 60
        let pathAverage = snapshot.pathWrites == 0
            ? 0
            : snapshot.pathWriteMilliseconds / Double(snapshot.pathWrites)
        return "[PERF] reason=\(reason) thermal=\(Self.thermalStateName()) sample_seconds=\(String(format: "%.1f", elapsed)) cpu_pct=\(String(format: "%.1f", cpuPercent)) announce_total=\(snapshot.announceTotal) announce_per_min=\(String(format: "%.1f", announceRate)) announce_tcp=\(snapshot.announceTCP) announce_ble=\(snapshot.announceBLE) announce_auto=\(snapshot.announceAuto) announce_other=\(snapshot.announceOther) path_writes=\(snapshot.pathWrites) path_write_ms_avg=\(String(format: "%.3f", pathAverage)) path_write_ms_max=\(String(format: "%.3f", snapshot.pathWriteMaxMilliseconds))"
    }

    private static func thermalStateName() -> String {
        switch ProcessInfo.processInfo.thermalState {
        case .nominal: return "nominal"
        case .fair: return "fair"
        case .serious: return "serious"
        case .critical: return "critical"
        @unknown default: return "unknown"
        }
    }

    private static func processCPUSeconds() -> Double {
        #if canImport(Darwin)
        var usage = rusage()
        guard getrusage(RUSAGE_SELF, &usage) == 0 else { return 0 }
        let user = Double(usage.ru_utime.tv_sec) + Double(usage.ru_utime.tv_usec) / 1_000_000
        let system = Double(usage.ru_stime.tv_sec) + Double(usage.ru_stime.tv_usec) / 1_000_000
        return user + system
        #else
        return 0
        #endif
    }
}
