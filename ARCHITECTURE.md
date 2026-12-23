# Columba architecture

`ColumbaApp` is the only application target. It embeds `ColumbaNetworkExtension`; `ColumbaAppTests` is the only hosted unit-test target. Debug and Release use the same source graph and hosting choices.

## The process seam

```text
UI / AppServices / Messaging / NodeNetworkTransport
                       │ RnsBackend facets
                 ProxyRnsBackend
                    ╱         ╲
        LocalNodeAdapter    TunnelManager.proxySend
                    ╲         ╱
                NodeCommandDispatcher
                       │
              PythonNodeEngine / PythonNodeRuntime
                       │
                  app/rns_bridge.py
```

`BackendFactory` selects only the command transport. Foreground mode dispatches locally; background mode sends the same framed `ProxyRequest` to the extension. Both return the same `ProxyResponse`. There is one implementation of message fields, fallback, event mapping, replay acknowledgment, and voice link handling. UI code does not access the Python interpreter or a concrete Python backend.

`Sources/RNSHost` compiles into both hosts. The shared engine imports Foundation/Security and exposes serialized data; it does not import RNSAPI. Each process bundles CPython and its resources, but only the selected host initializes RNS. Native BLE and RNode bindings execute inside that host; there is no app-owned BLE relay competing with the extension radio.

Link key stamps are the one search the extension cannot run at speed: iOS schedules extension threads on efficiency cores, and the native kernel measured 39.4k rounds/s there. `KeyStampHostSeam` (`Sources/RNSHost`) forwards the search from the NE's Python over an App-Group queue pair, and the app's `KeyStampHostService` answers on its own user-initiated queue. A request that no host accepts inside 120ms (app not running, or the caller is the app itself, whose kernel already runs on the app's cores) falls back to the in-process kernel, so a stamp never blocks on the seam. On device the seam measured 44-64k rounds/s (1.1-1.6x the extension) with a 2.3s mean cost-18 page-link stamp, and job ids carry a random per-process prefix so a restarted process cannot read the previous process's answers.

Throughput plateaus at 56-64k rounds/s between two and eight workers, and one worker alone reaches 32.1k rounds/s, so the ceiling is per-core X25519 scalar multiplication, not worker count, entropy or QoS: a SHA-256 counter DRBG in place of CryptoKit's own key generation and an explicit `.userInteractive` worker dispatch both measured neutral. `COLUMBA_KEYSTAMP_WORKERS` overrides the four-worker default at launch for on-phone retuning. A cost-18 stamp (262,144 rounds) therefore averages 4.6-5.9s and misses RNS's 15s deadline a few percent of the time, which surfaces to the fetch as `link-failed` because the link dies before it reaches ACTIVE. `fetch_nomadnet_page` retries once in exactly that case: it counts our own key-stamp failures and repeats the attempt only when that counter moved, so an unreachable node still costs one attempt and a deadline miss gets a fresh target.

## Ownership and lifecycle

Background is the default. Onboarding can explicitly choose foreground without installing a VPN profile. In-app Settings or the iOS Settings app saves a choice for the next fresh application launch; it does not move live interfaces between interpreters. A configured AutoInterface does not require a relaunch for an in-process RNS restart: the pinned Reticulum fork's `AutoInterface.detach()` closes its multicast discovery and outbound sockets, shuts down its per-interface servers, tears down child interfaces, and joins its daemon threads.

Before foreground startup, the app stops the existing tunnel, then disables VPN on-demand and persists the disarm. The NetworkExtension preferences calls (`loadAllFromPreferences`/`saveToPreferences`) are awaited with a deadline and never cancelled: their neagent completion can be lost while a session is active, and a lost completion must park its own task, not startup. A timed-out disarm is best-effort — a surviving armed config is safe because delayed extension startup checks the selected host again before initializing RNS. A process-held `flock` lease in the App Group container prevents either process from starting another node before the previous owner releases it. The kernel releases the lease after process death. Failed Python cleanup retains ownership rather than admitting a competing node. iOS SIGKILLs (0xdead10cc) a suspended app that holds a shared-container file lock, so the app releases the lease when it backgrounds and re-acquires it on foreground return; the extension's host re-check covers the free-lease window.

## Durable state

Both hosts use the same per-identity App Group directory, shared keychain identity, and GRDB message store. A one-time migration copies missing legacy app-local RNS state without replacing newer shared state. The existing GRDB migration owns SQLite/WAL/SHM consistency.

`NEDiskCensus` observes storage occupancy, net change between complete scans, and modification metadata. It does not attribute writes to individual files, measure iOS-charged write bytes or page accounting, or establish the cause of a resource-budget violation. Its read-only, low-memory scans are bounded and cancellable, and diagnostics contain no PII: only sanitized directory buckets, never raw paths or filenames. Incomplete scans are explicitly marked and excluded from comparisons.

Python projects inbound messages into the shared store. `NodeInboundReplay` runs the common app field-processing path, including reactions, replies, telemetry, and attachments. Propagation synchronization awaits replay catch-up. The durable event inbox remains bounded and is acknowledged only after consumption. Stable send IDs and the durable outbox carry complete fields and propagated fallback across host/process restarts.

App-side GRDB pools opt into explicit suspension notifications. `DatabaseSuspensionController` bridges process-level UIKit background/foreground notifications to GRDB: without foreground execution or a live system background-task grant, writes are interrupted and new lock-taking accesses are refused. The bridge is installed at app launch, independently of SwiftUI scenes. Notifications remain inside the app process; backgrounding the UI does not suspend the Network Extension's database.

Background-task deliveries own separate database-access grants, including deliveries retained before the handler is ready. Completion releases a grant before reporting task completion; expiration revokes it before waiting for cancellation cleanup. Overlapping grants cannot suspend each other's work, and ending a grant cannot suspend a foreground app. Startup waits for permitted access immediately before opening new repository pools, because a pool cannot observe a suspension notification sent before it existed. Interrupted writes retain GRDB's error semantics; the lifecycle bridge does not silently report success or retry them while suspended.

Call-history writes have a separate bounded UIKit background task and matching database-access token, acquired synchronously before joining the FIFO write chain. This covers insertion, connection milestones, and final outcomes while background audio keeps a call alive. Completion releases database access before ending the system task; expiration revokes access immediately, and an expired queued write does not start. A denied system grant never resumes the database.

The persisted propagation configuration is restored before recovering outbox sends when iOS starts the extension without the app. Live relay selection, sync/cancellation, discovery, transfer limits, and peer identity retention cross typed commands through the same dispatcher in either mode.

Propagation uploads and downloads share the router's outbound relay link. The Python sync bridge waits for a pre-existing pending link within the sync deadline, then explicitly starts retrieval; it never treats the previous sync's terminal state as the current result. Already-closed links are discarded on retry, while a link that closes during the wait reports `link_failed`. Failed operations report zero received messages rather than a previous sync's count.

The Swift propagation manager scopes cancellation to the active sync's operation ID. Expiration of an older operation, or cancellation after completion, must not cancel a newer backend request. Hosted Swift tests exercise this ownership across consecutive syncs with controllable request and cancellation dependencies.

## Project maintenance and validation

Run `ruby support/configure-unified-hosting.rb` to reconcile the shared source graph. The old configure/embed/isolation entry points delegate to it and cannot recreate alternate app targets. `support/verify-flavor-artifact.py unified <app>` checks both host payloads, the embedded extension, native ABI exports, framework linkage, and signing entitlements. Its legacy modes remain for inspecting historical artifacts.

The CI app lane builds/tests the `Columba` scheme and verifies Debug and post-processed Release artifacts. UI tests run in a separate lane. `Tests/host-contracts` executes the production Foundation-only ownership, storage, and command seam on Linux or Darwin; hosted Swift tests cover both adapters, facade behavior, and drain races.
