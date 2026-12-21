//
//  BackgroundPropagationSync.swift
//  ColumbaApp
//
//  Owns iOS BackgroundTasks scheduling and the cold-launch handoff for
//  propagation-node synchronization in the foreground embedded-Python app.
//
//  Two system task kinds trigger the SAME sync workflow:
//  - BGAppRefreshTask (fetch mode): short refresh opportunities, typically
//    during the day while the phone is in use.
//  - BGProcessingTask (processing mode): longer wakes, typically overnight
//    while the device is charging.
//  Registering both maximizes the grant opportunities iOS gives us. Scheduling
//  is anchored to the last completed sync (not to the submit instant) so
//  repeated re-arming never pushes a pending request further out, and an
//  existing pending request is preserved when it can start no later than the
//  newly computed one.

#if os(iOS)
import BackgroundTasks
import Foundation
import GRDB
import RNSAPI
import UIKit
import os

private let backgroundPropagationLogger = Logger(
    subsystem: "network.columba.Columba",
    category: "BackgroundPropagationSync"
)

/// GRDB suspension is process-local: the app must not hold database locks
/// without foreground execution or an unexpired system background-task grant.
@MainActor
final class DatabaseSuspensionController {
    static let shared = DatabaseSuspensionController(
        isForeground: UIApplication.shared.applicationState != .background
    )

    private let notificationCenter: NotificationCenter
    private var isForeground: Bool
    private var backgroundAccessTokens: Set<UUID> = []
    private var accessAllowed: Bool
    private var lifecycleObservers: [NSObjectProtocol] = []
    private var accessWaiters: [UUID: CheckedContinuation<Void, Error>] = [:]

    init(isForeground: Bool, notificationCenter: NotificationCenter = .default) {
        self.isForeground = isForeground
        self.notificationCenter = notificationCenter
        accessAllowed = isForeground
        notificationCenter.post(
            name: isForeground ? Database.resumeNotification : Database.suspendNotification,
            object: nil
        )
    }

    deinit {
        for observer in lifecycleObservers {
            notificationCenter.removeObserver(observer)
        }
    }

    func observeApplicationLifecycle() {
        guard lifecycleObservers.isEmpty else { return }
        lifecycleObservers = [
            notificationCenter.addObserver(
                forName: UIApplication.didEnterBackgroundNotification, object: nil, queue: .main
            ) { [weak self] _ in
                MainActor.assumeIsolated { self?.setForeground(false) }
            },
            notificationCenter.addObserver(
                forName: UIApplication.willEnterForegroundNotification, object: nil, queue: .main
            ) { [weak self] _ in
                MainActor.assumeIsolated { self?.setForeground(true) }
            }
        ]
    }

    func setForeground(_ isForeground: Bool) {
        self.isForeground = isForeground
        updateSuspension()
    }

    func beginBackgroundAccess() -> UUID {
        let token = UUID()
        backgroundAccessTokens.insert(token)
        updateSuspension()
        return token
    }

    func endBackgroundAccess(_ token: UUID) {
        guard backgroundAccessTokens.remove(token) != nil else { return }
        updateSuspension()
    }

    /// Startup must not open a new pool after it has missed the process's
    /// suspension notification. Call immediately before synchronous creation.
    func waitUntilAccessAllowed() async throws {
        try Task.checkCancellation()
        while !accessAllowed {
            let identifier = UUID()
            try await withTaskCancellationHandler {
                try await withCheckedThrowingContinuation { (continuation: CheckedContinuation<Void, Error>) in
                    if Task.isCancelled {
                        continuation.resume(throwing: CancellationError())
                    } else {
                        accessWaiters[identifier] = continuation
                    }
                }
            } onCancel: {
                Task { @MainActor [weak self] in
                    self?.accessWaiters.removeValue(forKey: identifier)?
                        .resume(throwing: CancellationError())
                }
            }
            try Task.checkCancellation()
        }
        try Task.checkCancellation()
    }

    private func updateSuspension() {
        let allowed = isForeground || !backgroundAccessTokens.isEmpty
        guard allowed != accessAllowed else { return }
        accessAllowed = allowed
        notificationCenter.post(
            name: allowed ? Database.resumeNotification : Database.suspendNotification,
            object: nil
        )
        if allowed {
            let waiters = accessWaiters
            accessWaiters = [:]
            for continuation in waiters.values {
                continuation.resume()
            }
        }
    }
}

/// Protects a queued call-history write with a bounded UIKit execution grant.
/// Audio may keep a call alive in the background, but does not itself resume
/// GRDB. Acquire before enqueueing; release before ending the system grant.
@MainActor
final class CallHistoryBackgroundTask {
    typealias BeginTask = @MainActor (@escaping @Sendable () -> Void) -> UIBackgroundTaskIdentifier

    private let controller: DatabaseSuspensionController
    private let endTask: @MainActor (UIBackgroundTaskIdentifier) -> Void
    private var taskIdentifier: UIBackgroundTaskIdentifier = .invalid
    private var accessToken: UUID?
    private(set) var isActive = true

    init?(
        controller: DatabaseSuspensionController? = nil,
        beginTask: BeginTask = {
            UIApplication.shared.beginBackgroundTask(withName: "call-history", expirationHandler: $0)
        },
        endTask: @escaping @MainActor (UIBackgroundTaskIdentifier) -> Void = {
            UIApplication.shared.endBackgroundTask($0)
        }
    ) {
        self.controller = controller ?? .shared
        self.endTask = endTask
        let identifier = beginTask { [weak self] in
            // UIKit invokes expiration handlers on the main thread.
            MainActor.assumeIsolated { self?.finish() }
        }
        guard identifier != .invalid else { return nil }
        guard isActive else {
            endTask(identifier)
            return nil
        }
        taskIdentifier = identifier
        accessToken = self.controller.beginBackgroundAccess()
    }

    func finish() {
        guard isActive else { return }
        isActive = false
        if let token = accessToken {
            accessToken = nil
            controller.endBackgroundAccess(token)
        }
        if taskIdentifier != .invalid {
            let identifier = taskIdentifier
            taskIdentifier = .invalid
            endTask(identifier)
        }
    }
}

/// Two system-scheduled task kinds that both trigger the SAME sync workflow.
/// Both lanes use the user-configured cadence: registering both multiplies
/// the grant opportunities (daytime active refresh vs charging/overnight
/// processing) without diverging the sync interval.
enum BackgroundPropagationTaskKind: String, CaseIterable, Sendable {
    case refresh
    case processing

    var taskIdentifier: String {
        switch self {
        case .refresh:
            return "network.columba.Columba.sync"
        case .processing:
            return "network.columba.Columba.sync-processing"
        }
    }
}

enum BackgroundPropagationSchedulePolicy {
    static let minimumInterval: TimeInterval = 15 * 60
    static let defaultInterval: TimeInterval = 60 * 60
    /// Near-term floor for every submit: iOS treats earliestBeginDate as a
    /// lower bound, so this only prevents a past-due target from being
    /// requested as "run immediately".
    static let minimumDelay: TimeInterval = 60
    /// Differences smaller than this are ignored when deciding whether an
    /// existing pending request can be kept instead of replaced.
    static let replacementTolerance: TimeInterval = 5

    /// The user-configured cadence for BOTH task lanes, floored at the
    /// platform minimum. The lanes must never diverge from the interval the
    /// user chose - their value is extra grant opportunities, not a second
    /// schedule.
    static func interval(userInterval: TimeInterval) -> TimeInterval {
        let requested = userInterval.isFinite && userInterval > 0
            ? userInterval
            : defaultInterval
        return max(minimumInterval, requested)
    }

    static func refreshInterval(userInterval: TimeInterval) -> TimeInterval {
        interval(userInterval: userInterval)
    }

    static func processingInterval(userInterval: TimeInterval) -> TimeInterval {
        interval(userInterval: userInterval)
    }

    /// Kept for the existing unit tests and settings diagnostics.
    static func nextDelay(
        periodicSyncEnabled: Bool,
        userInterval: TimeInterval
    ) -> TimeInterval? {
        guard periodicSyncEnabled else { return nil }
        return refreshInterval(userInterval: userInterval)
    }

    /// The earliest begin date to request for a lane. Anchored to the last
    /// completed sync so that re-submitting the same desired schedule does
    /// not drift the target later with every re-arm; floored at
    /// `now + minimumDelay` so a never-run (or failed) lane stays near-term.
    static func desiredEarliest(
        kind: BackgroundPropagationTaskKind,
        userInterval: TimeInterval,
        now: Date,
        lastSyncTime: Date?
    ) -> Date {
        let interval = Self.interval(userInterval: userInterval)
        let floor = now.addingTimeInterval(minimumDelay)
        guard let lastSyncTime else { return floor }
        return max(lastSyncTime.addingTimeInterval(interval), floor)
    }

    /// Decide whether an existing pending request can be kept instead of
    /// replaced. A nil earliestBeginDate means the request can start any
    /// time, so replacing it would only move it later. An overdue request
    /// (earliest already in the past) is likewise kept: iOS runs it when it
    /// chooses, and resubmitting pushes the target out.
    static func shouldSkipSubmit(
        existingEarliest: Date?,
        desiredEarliest: Date
    ) -> Bool {
        guard let existingEarliest else { return true }
        return existingEarliest <= desiredEarliest.addingTimeInterval(replacementTolerance)
    }
}

struct PendingBackgroundRefreshRequestDiagnostic: Equatable {
    let identifier: String
    let earliestBeginDate: Date?
}

enum BackgroundRefreshDiagnosticFormatter {
    static func pendingRequests(
        _ requests: [PendingBackgroundRefreshRequestDiagnostic]
    ) -> String {
        let formatter = ISO8601DateFormatter()
        let entries = requests
            .sorted { $0.identifier < $1.identifier }
            .map { request in
                let earliest = request.earliestBeginDate.map(formatter.string(from:)) ?? "nil"
                return "\(request.identifier) earliest=\(earliest)"
            }
        return "count=\(entries.count) [\(entries.joined(separator: ", "))]"
    }

    static func runtime(
        processID: Int32,
        backgroundRefreshStatus: String,
        lowPowerModeEnabled: Bool,
        thermalState: String,
        protectedDataAvailable: Bool,
        sceneStates: [String]
    ) -> String {
        let scenes = sceneStates.sorted().joined(separator: ",")
        return "pid=\(processID) refresh=\(backgroundRefreshStatus) "
            + "lowPower=\(lowPowerModeEnabled) thermal=\(thermalState) "
            + "protectedData=\(protectedDataAvailable) scenes=\(scenes.isEmpty ? "none" : scenes)"
    }
}

private extension UIBackgroundRefreshStatus {
    var diagnosticValue: String {
        switch self {
        case .available: "available"
        case .denied: "denied"
        case .restricted: "restricted"
        @unknown default: "unknown"
        }
    }
}

private extension ProcessInfo.ThermalState {
    var diagnosticValue: String {
        switch self {
        case .nominal: "nominal"
        case .fair: "fair"
        case .serious: "serious"
        case .critical: "critical"
        @unknown default: "unknown"
        }
    }
}

private extension UIScene.ActivationState {
    var diagnosticValue: String {
        switch self {
        case .unattached: "unattached"
        case .foregroundActive: "foregroundActive"
        case .foregroundInactive: "foregroundInactive"
        case .background: "background"
        @unknown default: "unknown"
        }
    }
}

/// Type-erased system background task so the coordinator can own both a
/// BGAppRefreshTask and a BGProcessingTask without duplicating the
/// exactly-once completion logic.
protocol BackgroundTaskHandle: AnyObject {
    var expirationHandler: (() -> Void)? { get set }
    var isCompleted: Bool { get }
    var isExpired: Bool { get }
    func setTaskCompleted(success: Bool)
}

private final class LaunchOwnedBackgroundTask: BackgroundTaskHandle, @unchecked Sendable {
    private let task: BGTask
    private let lock = NSLock()
    private var storedExpirationHandler: (() -> Void)?
    private var completed = false
    private var expired = false

    init(task: BGTask) {
        self.task = task
        task.expirationHandler = { [weak self] in self?.expire() }
    }

    var expirationHandler: (() -> Void)? {
        get { lock.withLock { storedExpirationHandler } }
        set { lock.withLock { storedExpirationHandler = newValue } }
    }

    var isCompleted: Bool {
        lock.withLock { completed }
    }

    var isExpired: Bool {
        lock.withLock { expired }
    }

    func setTaskCompleted(success: Bool) {
        let completionSuccess: Bool? = lock.withLock {
            guard !completed else { return nil }
            completed = true
            storedExpirationHandler = nil
            return success && !expired
        }
        if let completionSuccess {
            task.expirationHandler = nil
            task.setTaskCompleted(success: completionSuccess)
        }
    }

    private func expire() {
        let expiration: (shouldExpire: Bool, handler: (() -> Void)?) = lock.withLock {
            guard !completed, !expired else { return (false, nil) }
            expired = true
            return (true, storedExpirationHandler)
        }
        guard expiration.shouldExpire else { return }
        if let handler = expiration.handler {
            handler()
        } else {
            setTaskCompleted(success: false)
        }
    }
}

/// Retains a task delivered before SwiftUI has installed the service-backed
/// handler. This closes the cold-launch race without relying on a lossy
/// NotificationCenter post. Both task kinds are retained here: the system
/// delivers them directly to the process, and the process may still be
/// launching the scene stack (which is not guaranteed to happen for a
/// background launch).
@MainActor
final class BackgroundTaskCoordinator {
    typealias Handler = @MainActor @Sendable () async -> Bool

    private final class TaskState {
        let task: any BackgroundTaskHandle
        var operation: Task<Void, Never>?
        var backgroundAccessToken: UUID?
        var expired = false
        var completed = false

        init(task: any BackgroundTaskHandle) {
            self.task = task
        }
    }

    static let shared = BackgroundTaskCoordinator()

    private var handler: Handler?
    private let suspensionController: DatabaseSuspensionController
    private var states: [ObjectIdentifier: TaskState] = [:]

    init(suspensionController: DatabaseSuspensionController? = nil) {
        self.suspensionController = suspensionController ?? .shared
    }

    func installHandler(_ handler: @escaping Handler) {
        self.handler = handler
        DiagLog.log("[BG-SYNC] coordinator handler installed retained=\(states.count)")
        for state in states.values where state.operation == nil && !state.completed {
            start(state)
        }
    }

    func receive(_ task: any BackgroundTaskHandle) {
        guard !task.isCompleted, !task.isExpired else {
            if !task.isCompleted { task.setTaskCompleted(success: false) }
            DiagLog.log("[BG-SYNC] coordinator ignored task completed or expired during launch handoff")
            return
        }
        let identifier = ObjectIdentifier(task)
        guard states[identifier] == nil else { return }

        let state = TaskState(task: task)
        states[identifier] = state
        DiagLog.log("[BG-SYNC] coordinator received handlerReady=\(handler != nil)")
        task.expirationHandler = { [weak self, weak state] in
            if Thread.isMainThread {
                MainActor.assumeIsolated {
                    guard let self, let state else { return }
                    self.expire(state)
                }
            } else {
                Task { @MainActor in
                    guard let self, let state else { return }
                    self.expire(state)
                }
            }
        }
        guard !task.isCompleted, !task.isExpired, !state.completed else {
            complete(state, success: false)
            return
        }

        // Cold-launch initialization may access GRDB before a handler is ready.
        // Retained deliveries own a grant too, until expiration or completion.
        state.backgroundAccessToken = suspensionController.beginBackgroundAccess()
        if handler != nil {
            start(state)
        }
    }

    private func start(_ state: TaskState) {
        guard let handler, state.operation == nil, !state.completed, !state.expired else { return }
        guard !state.task.isCompleted, !state.task.isExpired else {
            expire(state)
            return
        }
        DiagLog.log("[BG-SYNC] coordinator starting workflow")
        state.operation = Task { @MainActor [weak self, weak state] in
            guard let self, let state else { return }
            guard !state.expired, !state.task.isExpired, !state.task.isCompleted else {
                self.complete(state, success: false)
                return
            }
            let success = await handler()
            self.complete(state, success: success && !Task.isCancelled)
        }
    }

    private func expire(_ state: TaskState) {
        guard !state.completed, !state.expired else { return }
        state.expired = true
        DiagLog.log("[BG-SYNC] task expiration requested")
        // Cancellation may wait indefinitely for Python cleanup. Revoke database
        // access now, not when that cleanup eventually reports completion.
        releaseBackgroundAccess(state)
        if let operation = state.operation {
            operation.cancel()
        } else {
            complete(state, success: false)
        }
    }

    private func releaseBackgroundAccess(_ state: TaskState) {
        guard let token = state.backgroundAccessToken else { return }
        state.backgroundAccessToken = nil
        suspensionController.endBackgroundAccess(token)
    }

    private func complete(_ state: TaskState, success: Bool) {
        guard !state.completed else { return }
        state.completed = true
        releaseBackgroundAccess(state)
        DiagLog.log("[BG-SYNC] coordinator completing success=\(success)")
        state.task.expirationHandler = nil
        if !state.task.isCompleted {
            state.task.setTaskCompleted(success: success && !state.expired && !state.task.isExpired)
        }
        states.removeValue(forKey: ObjectIdentifier(state.task))
    }
}

/// Small closure-based workflow that can be tested without constructing the
/// embedded Python runtime or a system BGAppRefreshTask.
@MainActor
struct BackgroundPropagationSyncWorkflow<Message> {
    let captureInsertionCursor: @MainActor () async throws -> Int64
    let sync: @MainActor () async -> Bool
    let messagesInsertedAfter: @MainActor (Int64) async throws -> [Message]
    let notify: @MainActor (Message) async -> Void

    func run() async -> Bool {
        do {
            let cursor = try await captureInsertionCursor()
            guard !Task.isCancelled else { return false }
            let syncSucceeded = await sync()

            // A failed or expired propagation attempt can still drain and persist
            // concurrent live inbound events while ordinary notifications are
            // suppressed. Transfer notification ownership for every durable delta
            // before suppression is released, even though task success stays false.
            let messages = try await messagesInsertedAfter(cursor)
            for message in messages {
                await notify(message)
            }
            return syncSucceeded && !Task.isCancelled
        } catch {
            backgroundPropagationLogger.error(
                "Background propagation sync workflow failed: \(error.localizedDescription, privacy: .public)"
            )
            return false
        }
    }
}

enum BackgroundPropagationTaskScheduler {
    static let refreshTaskIdentifier = BackgroundPropagationTaskKind.refresh.taskIdentifier
    static let processingTaskIdentifier = BackgroundPropagationTaskKind.processing.taskIdentifier

    @MainActor private static var schedulingReconciliationActive = false
    private static let lastSyncKey = "backgroundSyncLastCompletedTime"
    private static let osVersionKey = "backgroundSyncIOSVersion"
    /// iOS does not start background tasks until the first unlock after a
    /// reboot, and pending requests can survive reboots with a stale
    /// earliestBeginDate. Force a fresh near-term submit shortly after boot.
    private static let rebootRecoveryWindow: TimeInterval = 600

    /// Register both launch handlers. BGTaskScheduler requires every handler
    /// to be registered during every launch (including a cold background
    /// launch), so this runs before any other launch work.
    @MainActor
    static func register() {
        logRuntime(context: "registration-attempt")
        let refreshRegistered = BGTaskScheduler.shared.register(
            forTaskWithIdentifier: BackgroundPropagationTaskKind.refresh.taskIdentifier,
            using: nil
        ) { task in
            guard let refreshTask = task as? BGAppRefreshTask else {
                DiagLog.log("[BG-SYNC] delivered unexpected task type for refresh")
                task.setTaskCompleted(success: false)
                return
            }
            deliver(task: refreshTask, kind: .refresh)
        }
        let processingRegistered = BGTaskScheduler.shared.register(
            forTaskWithIdentifier: BackgroundPropagationTaskKind.processing.taskIdentifier,
            using: nil
        ) { task in
            guard let processingTask = task as? BGProcessingTask else {
                DiagLog.log("[BG-SYNC] delivered unexpected task type for processing")
                task.setTaskCompleted(success: false)
                return
            }
            deliver(task: processingTask, kind: .processing)
        }
        DiagLog.log("[BG-SYNC] registration refresh=\(refreshRegistered) processing=\(processingRegistered)")
        logPendingRequests(context: "after-registration")
    }

    /// Hand the delivered system task to the coordinator so the shared sync
    /// workflow runs. The pending-request reconciliation is deliberately NOT
    /// done here: at delivery time the completion timestamp is still the
    /// PREVIOUS run's, so re-arming now would anchor both lanes to a stale
    /// (too-early) target. The re-arm happens in `markSyncCompleted`, after
    /// the anchor has been advanced for this run.
    private static func deliver(task: BGTask, kind: BackgroundPropagationTaskKind) {
        let launchOwnedTask = LaunchOwnedBackgroundTask(task: task)
        backgroundPropagationLogger.info("System background \(kind.rawValue) task launch handler entered")
        Task { @MainActor in
            DiagLog.log("[BG-SYNC] system task delivered kind=\(kind.rawValue)")
            logRuntime(context: "task-delivered")
            BackgroundTaskCoordinator.shared.receive(launchOwnedTask)
        }
    }

    /// Reconcile the pending request for BOTH task kinds from the persisted
    /// user settings. Called after a completed sync (`markSyncCompleted`), on
    /// scene transitions, on settings changes, and after startup. Not called
    /// from `deliver`: the completion anchor is stale until the run finishes.
    @MainActor
    static func scheduleFromCurrentSettings(force: Bool = false) {
        let defaults = UserDefaults(suiteName: appGroupIdentifier) ?? .standard
        let enabled = defaults.bool(forKey: "periodicSyncEnabled")
        let rawInterval = defaults.double(forKey: "syncIntervalSeconds")
        let userInterval = rawInterval > 0
            ? rawInterval
            : BackgroundPropagationSchedulePolicy.defaultInterval

        guard BackgroundPropagationSchedulePolicy.nextDelay(
            periodicSyncEnabled: enabled,
            userInterval: userInterval
        ) != nil else {
            for kind in BackgroundPropagationTaskKind.allCases {
                BGTaskScheduler.shared.cancel(taskRequestWithIdentifier: kind.taskIdentifier)
            }
            backgroundPropagationLogger.info("Background propagation sync disabled")
            DiagLog.log("[BG-SYNC] scheduling disabled; pending requests cancelled")
            logRuntime(context: "scheduling-disabled")
            logPendingRequests(context: "after-cancel-disabled")
            return
        }

        guard !schedulingReconciliationActive else {
            DiagLog.log("[BG-SYNC] scheduling reconciliation already active")
            return
        }
        schedulingReconciliationActive = true

        // Resolve every shared-mutable input BEFORE entering the @Sendable
        // scheduler callback: UserDefaults is not Sendable and must not be
        // captured there.
        let now = Date()
        let lastSyncTime = (defaults.object(forKey: lastSyncKey) as? Double)
            .map { Date(timeIntervalSince1970: $0) }
        let recoveryForced = refreshRecoveryState(defaults: defaults)
        let forced = force || recoveryForced
        let desiredByKind = Dictionary(uniqueKeysWithValues: BackgroundPropagationTaskKind.allCases.map { kind in
            (kind, BackgroundPropagationSchedulePolicy.desiredEarliest(
                kind: kind,
                userInterval: userInterval,
                now: now,
                lastSyncTime: lastSyncTime
            ))
        })

        BGTaskScheduler.shared.getPendingTaskRequests { requests in
            Task { @MainActor in
                defer { schedulingReconciliationActive = false }
                for kind in BackgroundPropagationTaskKind.allCases {
                    let desired = desiredByKind[kind]!
                    let existing = requests.first { $0.identifier == kind.taskIdentifier }
                    if let existing,
                       !forced,
                       BackgroundPropagationSchedulePolicy.shouldSkipSubmit(
                            existingEarliest: existing.earliestBeginDate,
                            desiredEarliest: desired
                       ) {
                        let earliest = existing.earliestBeginDate.map {
                            ISO8601DateFormatter().string(from: $0)
                        } ?? "nil"
                        DiagLog.log("[BG-SYNC] \(kind.rawValue) preserving existing pending request earliest=\(earliest)")
                        continue
                    }
                    submit(kind: kind, desired: desired, now: now, forced: forced)
                }
            }
        }
    }

    /// Anchor the next schedule to this run, then re-arm BOTH lanes so the
    /// pending request targets the just-advanced completion time. A
    /// successful run moves the anchor forward, so the next grant no earlier
    /// than `interval` from now; a failed run leaves the anchor in place so
    /// the next lane stays near-term for a retry. This is the ONLY
    /// task-driven re-arm: `deliver` must NOT reconcile, because at delivery
    /// time the completion timestamp is still the previous run's and re-arming
    /// there would anchor both lanes to a stale, too-early target.
    @MainActor
    static func markSyncCompleted(success: Bool) {
        let defaults = UserDefaults(suiteName: appGroupIdentifier) ?? .standard
        if success {
            defaults.set(Date().timeIntervalSince1970, forKey: lastSyncKey)
            DiagLog.log("[BG-SYNC] last completed sync anchored")
        }
        // Reconcile after the anchor write. `force: true` is required: the
        // other lane's pending request may still hold a near-term target
        // (e.g. it re-armed near-term while THIS lane's run was in flight),
        // and `shouldSkipSubmit` would preserve that earlier target and let
        // the OS grant a run much sooner than the configured cadence.
        scheduleFromCurrentSettings(force: true)
    }

    /// Reboots and OS upgrades are observable one-off events: pending
    /// requests can survive both with a stale earliestBeginDate, so force a
    /// fresh near-term submit for that one reconciliation.
    @MainActor
    private static func refreshRecoveryState(defaults: UserDefaults) -> Bool {
        var forced = false
        let uptime = ProcessInfo.processInfo.systemUptime
        if uptime < rebootRecoveryWindow {
            DiagLog.log("[BG-SYNC] device booted within \(Int(uptime))s; forcing fresh schedule (post-reboot)")
            forced = true
        }
        let version = ProcessInfo.processInfo.operatingSystemVersionString
        let stored = defaults.string(forKey: osVersionKey)
        if stored != version {
            DiagLog.log("[BG-SYNC] iOS version changed; forcing fresh schedule (post-OS-upgrade)")
            forced = true
        }
        if forced {
            defaults.set(version, forKey: osVersionKey)
        }
        return forced
    }

    @MainActor
    private static func submit(
        kind: BackgroundPropagationTaskKind,
        desired: Date,
        now: Date,
        forced: Bool
    ) {
        let delay = max(0, desired.timeIntervalSince(now))
        do {
            switch kind {
            case .refresh:
                let request = BGAppRefreshTaskRequest(identifier: kind.taskIdentifier)
                request.earliestBeginDate = desired
                try BGTaskScheduler.shared.submit(request)
            case .processing:
                let request = BGProcessingTaskRequest(identifier: kind.taskIdentifier)
                request.earliestBeginDate = desired
                // The device is usually charging during processing windows, but
                // we prefer an off-charger wake over forfeiting the run.
                request.requiresExternalPower = false
                // Propagation may ride a BLE link, which needs no network.
                request.requiresNetworkConnectivity = false
                try BGTaskScheduler.shared.submit(request)
            }
            backgroundPropagationLogger.info(
                "Scheduled background propagation sync no earlier than \(Int(delay), privacy: .public)s (forced=\(forced, privacy: .public))"
            )
            let earliest = ISO8601DateFormatter().string(from: desired)
            DiagLog.log("[BG-SYNC] \(kind.rawValue) scheduled earliest delay=\(Int(delay))s date=\(earliest) forced=\(forced)")
            logRuntime(context: "after-submit")
            logPendingRequests(context: "after-submit")
        } catch {
            backgroundPropagationLogger.error(
                "Failed to schedule background propagation sync: \(error.localizedDescription, privacy: .public)"
            )
            DiagLog.log("[BG-SYNC] \(kind.rawValue) scheduling failed: \(error.localizedDescription)")
            logRuntime(context: "submit-failed")
            logPendingRequests(context: "after-submit-failure")
        }
    }

    @MainActor
    static func logRuntime(context: String) {
        let application = UIApplication.shared
        let processInfo = ProcessInfo.processInfo
        let summary = BackgroundRefreshDiagnosticFormatter.runtime(
            processID: processInfo.processIdentifier,
            backgroundRefreshStatus: application.backgroundRefreshStatus.diagnosticValue,
            lowPowerModeEnabled: processInfo.isLowPowerModeEnabled,
            thermalState: processInfo.thermalState.diagnosticValue,
            protectedDataAvailable: application.isProtectedDataAvailable,
            sceneStates: application.connectedScenes.map { $0.activationState.diagnosticValue }
        )
        DiagLog.log("[BG-SYNC] runtime context=\(context) \(summary)")
    }

    @MainActor
    static func logPendingRequests(context: String) {
        BGTaskScheduler.shared.getPendingTaskRequests { requests in
            let snapshots = requests.map {
                PendingBackgroundRefreshRequestDiagnostic(
                    identifier: $0.identifier,
                    earliestBeginDate: $0.earliestBeginDate
                )
            }
            let summary = BackgroundRefreshDiagnosticFormatter.pendingRequests(snapshots)
            DiagLog.log("[BG-SYNC] pending context=\(context) \(summary)")
        }
    }
}
#endif
