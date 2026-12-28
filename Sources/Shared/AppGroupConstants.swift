import Foundation

/// App Group and keychain suffix shared by the app and Network Extension.
/// The startup-memory targets define COLUMBA_STARTUP_MEMORY_TEST so they cannot
/// accidentally use production containers.
#if COLUMBA_STARTUP_MEMORY_TEST
public let appGroupIdentifier = "group.network.columba.Columba.startup-memory"
public let sharedKeychainGroupSuffix = "network.columba.Columba.startup-memory.shared"
#else
public let appGroupIdentifier = "group.network.columba.Columba"
public let sharedKeychainGroupSuffix = "network.columba.Columba.shared"
#endif
