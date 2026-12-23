import Foundation

/// Location of the same Python node, never a different protocol implementation.
public enum NodeHostingMode: String, CaseIterable, Sendable {
    case networkExtension
    case foreground

    public static let preferenceKey = "rnsHostingMode"
    /// Tracks that Columba has seeded the standard-defaults mirror once.
    /// The Settings bundle default value is `networkExtension`; after seeding,
    /// a missing `preferenceKey` means Settings selected the default (or
    /// removed the key), not that Columba should write the old foreground
    /// choice back over it.
    private static let mirrorSeededKey = "rnsHostingModeSettingsMirrorSeeded"
    private static let activeKey = "rnsActiveHostingMode"
    private static var defaults: UserDefaults {
        UserDefaults(suiteName: "group.network.columba.Columba") ?? .standard
    }
    /// Saved Settings choice. The iOS Settings app writes the app's standard
    /// defaults domain, so prefer that mirror when valid and fall back to the
    /// in-app App Group choice. It does not change an already running host.
    public static var selected: NodeHostingMode {
        resolveSelected(sharedDefaults: defaults)
    }
    /// Both processes check the host committed at the last fresh app launch.
    public static var current: NodeHostingMode { resolveActive(defaults: defaults) }
    public static func resolve(defaults: UserDefaults) -> NodeHostingMode {
        defaults.string(forKey: preferenceKey).flatMap(Self.init(rawValue:)) ?? .networkExtension
    }
    public static func resolveSelected(sharedDefaults: UserDefaults? = nil,
                                       standardDefaults: UserDefaults = .standard) -> NodeHostingMode {
        let shared = sharedDefaults ?? Self.defaults
        if let raw = standardDefaults.string(forKey: preferenceKey),
           let mode = Self(rawValue: raw) {
            return mode
        }
        if standardDefaults.string(forKey: preferenceKey) == nil,
           standardDefaults.bool(forKey: mirrorSeededKey) {
            return .networkExtension
        }
        return resolve(defaults: shared)
    }
    public static func resolveActive(defaults: UserDefaults) -> NodeHostingMode {
        defaults.string(forKey: activeKey).flatMap(Self.init(rawValue:)) ?? resolve(defaults: defaults)
    }
    /// The iOS Settings app writes the app's standard defaults domain, not the
    /// App Group suite read by the extension. Mirror that selection at fresh
    /// launch and whenever the app becomes active. Before the mirror has been
    /// seeded, seed it from the in-app selection so the Settings page shows the
    /// same choice. After seeding, a missing Settings key is the bundle default
    /// (`networkExtension`) and must not be overwritten with a stale foreground
    /// selection. This updates the saved choice only; `activateSelection`
    /// commits the active host at fresh launch.
    public static func syncSettingsBundleSelection(sharedDefaults: UserDefaults? = nil,
                                                   standardDefaults: UserDefaults = .standard) {
        let shared = sharedDefaults ?? Self.defaults
        if let raw = standardDefaults.string(forKey: preferenceKey),
           let mode = Self(rawValue: raw) {
            shared.set(mode.rawValue, forKey: preferenceKey)
            standardDefaults.set(true, forKey: mirrorSeededKey)
        } else if standardDefaults.object(forKey: preferenceKey) != nil {
            // Invalid Settings value: recover from the valid in-app choice and
            // keep the mirror usable.
            let fallback = resolve(defaults: shared)
            standardDefaults.set(fallback.rawValue, forKey: preferenceKey)
            standardDefaults.set(true, forKey: mirrorSeededKey)
            shared.set(fallback.rawValue, forKey: preferenceKey)
        } else if standardDefaults.bool(forKey: mirrorSeededKey) {
            // The mirror was seeded, then Settings cleared its key for the
            // bundle default. Treat that as Background; never write the old
            // App Group foreground value back over it.
            shared.set(Self.networkExtension.rawValue, forKey: preferenceKey)
        } else {
            // First launch after the Settings bundle is added: seed the
            // Settings page from the legacy/in-app choice.
            let fallback = resolve(defaults: shared)
            standardDefaults.set(fallback.rawValue, forKey: preferenceKey)
            standardDefaults.set(true, forKey: mirrorSeededKey)
        }
    }
    /// Persist a selection for both the in-app Settings view and iOS Settings.
    /// Write the standard mirror first: fresh-launch sync copies it into the
    /// App Group, so an interrupted write cannot strand the Settings page on a
    /// stale value. This does not activate a live host.
    public static func saveSelection(_ mode: NodeHostingMode,
                                     sharedDefaults: UserDefaults? = nil,
                                     standardDefaults: UserDefaults = .standard) {
        standardDefaults.set(mode.rawValue, forKey: preferenceKey)
        standardDefaults.set(true, forKey: mirrorSeededKey)
        let shared = sharedDefaults ?? Self.defaults
        shared.set(mode.rawValue, forKey: preferenceKey)
    }
    /// Called at fresh app launch, or by onboarding before a node has started.
    @discardableResult
    public static func activateSelection(defaults: UserDefaults? = nil) -> NodeHostingMode {
        let store = defaults ?? Self.defaults
        let mode = resolve(defaults: store)
        store.set(mode.rawValue, forKey: activeKey)
        return mode
    }
}
