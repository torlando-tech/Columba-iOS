# Background hosting (Network Extension) — LXMF delivery

**Status:** Background hosting is the default runtime mode of the single
`ColumbaApp` target and `Columba` scheme. The same app target also supports
foreground-only hosting, where Python RNS runs in the app process without a VPN
configuration. There are no separate app targets or build flavors. See
[README.md](../README.md#reticulum-hosting) and
[ARCHITECTURE.md](../ARCHITECTURE.md) for the shared architecture.

Background hosting delivers LXMF messages and local notifications while the app
is backgrounded, suspended, or locked, without APNS. A Network Extension runs
the Reticulum/LXMF node and completes proof, decryption, persistence, and
notification rather than only sniffing traffic.

Foreground-only hosting does not provide that guarantee: its Internet TCP
delivery is foreground/opportunistic and pauses when iOS suspends the app.

## Why this shape

A suspended iOS app cannot be woken to finish arbitrary network work, so
background delivery requires a separately scheduled process that owns the
messaging endpoint and completes delivery. `NEPacketTunnelProvider` is that
process: iOS schedules it for the active VPN/tunnel independently of the app
lifecycle.

In background mode the extension is the canonical, sole node. It owns the single
`lxmf.delivery` destination and terminates every transfer. The app is a UI
satellite that has no RNS runtime of its own and reaches the node over the
App-Group IPC seam. The rejected sniff-and-forward topology let the app own the
node while the extension sniffed and handed off; two processes contending for
one destination creates path-flap, link double-response, and cross-process
receive-dedup races. Background mode instead has one delivery node and one
deduplication authority.

Foreground-only mode is the alternate host of the same engine: the app process
owns the node locally through `LocalNodeAdapter` and `NodeCommandDispatcher`.
Only the selected host initializes RNS; `NodeProcessLease` prevents both hosts
from owning a node at the same time.

## Engine

The node is **Python RNS** (`app/rns_bridge.py`) in embedded CPython:

- `PythonNodeRuntime` drives the embedded interpreter and loads `rns_bridge`.
- `PythonNodeEngine` is the shared engine facade used by both hosts.
- `PacketTunnelProvider` wires the NE host lifecycle; app commands cross
  `ProxyIPC` and are dispatched through `NodeCommandDispatcher`.
- `LocalNodeAdapter` dispatches the same commands in-process in foreground mode.

The Swift extension code is a thin host. There is no `LXMFDatabase` and no
`NEReticulumNode` in the NE; the abandoned C++ microReticulum node is gone.
In background mode the extension owns the transport in-process, so inbound
delivery, announces, BLE, and RNode all run inside the NE without any hand-off
to the app. In foreground mode the same engine and native bindings run in the
app process.

## Hosting selection

Runtime hosting is selected by settings, not by build flags:

- `NodeHostingMode.networkExtension` (background) is the default.
- `NodeHostingMode.foreground` runs Python RNS in the app process without a VPN
  profile.

`rnsHostingMode` stores the Settings choice for the next fresh app launch;
`rnsActiveHostingMode` records the host committed for the running processes.
Onboarding can explicitly choose foreground mode. Settings → Reticulum Network
→ Choose Hosting Mode does not move live interfaces between interpreters.

The single `ColumbaApp` target owns the shared Python payload, `ProxyRnsBackend`,
App Group control IPC, outbox, event stream, background-delivery onboarding and
gate behavior, VPN permission/tunnel lifecycle UI, and extension diagnostics.
The extension links the shared Python payload from the app bundle and owns the
in-NE node in background mode; foreground mode initializes the same payload in
the app process.

## Runtime topology (background mode)

```text
                 ┌──────────────────────────── iPhone ────────────────────────────┐
  internet/LAN   │  NE process (PacketTunnelProvider + PythonNodeEngine) — node     │
  (TCP relay) ───┼─▶   • embedded CPython + rns_bridge.py = the single RNS runtime  │
  BLE / RNode ───┼─▶   • shared identity (keychain access group)                   │
  (radio peers)  │     • lxmf.delivery destination (the one true endpoint)         │
                 │     • TCP relay interface + BLE + RNode radios (in-NE)          │
                 │     • prove / link / resource / decrypt — ALL here              │
                 │     • writes plaintext → shared App-Group GRDB store            │
                 │     • durable event inbox (cursor-acked) + newMessage ping      │
                 │                                                                │
                 │  App process (ColumbaApp) — UI only, NO RNS runtime             │
                 └─▶   • ProxyRnsBackend: send/announce/status/drain → NE via IPC │
                       • UI reads shared GRDB state + the drained event stream     │
                 └──────────────────────────────────────────────────────────────────┘
```

ONE destination on the NE in background mode. The app is a thin client that
marshals node-owning operations over `NETunnelProviderSession.sendProviderMessage`
and consumes the events the NE drains for it. Foreground mode uses the same app
UI and backend contract, with `LocalNodeAdapter` dispatching locally instead of
over IPC.

### Who owns what (background mode)

| Concern | Owner | Notes |
|---|---|---|
| `lxmf.delivery` destination + identity | **NE** | Identity loaded from the shared keychain access group; the node is Python RNS in-process |
| RNS/LXMF runtime | **NE** | `rns_bridge.py` in embedded CPython; the only RNS runtime in the selected host |
| TCP relay / BLE / RNode radios | **NE** | The radios run in the selected host; the app pumps no frames |
| Inbound prove/decrypt/persist/notify | **NE** | Python delivery callback persists to the shared GRDB store and posts the ping |
| Self-announce of the delivery destination | **NE** | The app cannot announce while suspended |
| Durable event inbox + cursor | **NE** | Bounded read + explicit ack; survives app suspension/death |
| Offline-outbound replay | **NE** | `replayOutbox()` on node start; stable `sendId` dedup prevents double-send |
| Send / announce / status / drain requests | **App → NE** | `ProxyRnsBackend` over `ProxyIPC` |
| UI and shared-store operations | **App** | Reads messages and performs conversation/message UI mutations in the shared GRDB store |

## Inbound delivery flow (background mode)

1. A sender resolves a path to `lxmf.delivery`, learned from the NE's announce,
   and opens an RNS link or sends opportunistically.
2. Frames arrive at the NE over its TCP relay or BLE/RNode radio — the radios run
   in the selected host, so there is no app-side radio relay.
3. `rns_bridge.py` handles the link/resource in-process: validates the
   signature, dedups, and decrypts; the Python delivery callback persists the
   plaintext row directly into the shared App-Group GRDB store.
4. The NE posts a local `UNUserNotification` and the `network.columba.newMessage`
   Darwin notification for foreground refresh. Non-message events (state, delivery
   proofs, link, announces) are appended to the durable inbox and drained over IPC.
5. The sender receives an RNS delivery proof.
6. On next open, the app reads the persisted message from shared GRDB without
   re-fetching it.

This path runs entirely in the extension while the app is suspended or locked.

## Announce write budget

Announces are the only high-rate event on the inbox: a hub-connected leaf
receives roughly one per second, and they were written **one WAL commit per
announce**. That is what blew iOS' disk-writes resource budget (a TestFlight
report charged the extension 1073.88 MB over 7198 s — about 12x the 12.43 kB/s
budget — and the footprint ring shows the extension reaching 48.3 MB with
1.7 MB left of the ~50 MB NE ceiling). So the announce path is coalesced,
batched and bounded instead of streaming:

- **Coalesced** — one buffered entry per destination hash; a newer announce for
  the same destination replaces the buffered one. `ProxyRnsBackend` already
  drops re-delivered announces by `destHash` + `t`, so the app sees the same
  sequence it did before, just batched.
- **Batched** — one `INSERT` batch and one transaction per 10 s window (or
  earlier at 512 buffered destinations), then a single drain ping. Buffered
  announces are flushed on `stop()`, so a clean teardown loses nothing.
- **Bounded** — at most 1024 announce rows are retained; older ones are deleted
  in the same transaction that appends the new batch. A suspended app therefore
  cannot grow the announce b-tree without bound, and every later checkpoint
  rewrites a small table instead of a 20k-row one.

Other event kinds (delivery, state, link) keep the immediate
one-append-per-event path: they are low-rate and latency-sensitive.

## Durable inbox replay limits

The extension returns at most 128 events and 256 KiB of Python event JSON per
`drainEvents` request. The byte budget includes JSON escaping and separators;
IPC envelopes add overhead. Reads preserve SQLite rows until `ackInbox` commits.
The app then requests the next page until empty, without waiting for another
Darwin notification. Failed or lost acknowledgments trigger a delayed replay;
a stopped or restarted backend invalidates the old catch-up worker.

Malformed events and individual events exceeding the byte limit are copied to
`ne_inbox_quarantine` in the same identity's `ne-inbox.db`. This table retains
`seq`, `kind`, the original `payload`, and `reason`. A small `inbox_error` marker
lets normal acknowledgment advance past the row. The proxy consumes that
marker without yielding a backend event. A warning records its sequence and
reason; payload contents are not logged. Quarantined rows are retained for
manual recovery, not automatically retried or pruned. Message persistence in
the shared message store is independent of inbox replay.

Regression checks: `python3 -m unittest Tests.static.test_rns_bridge_inbox` and
`Tests/ColumbaAppTests/ProxyDrainRaceTests.swift`. Device validation must include
backlog catch-up, a cold restart, and background delivery; passing a short
startup test does not establish overnight reliability.

## Outbound/send flow

1. The app calls `ProxyRnsBackend.sendLxmfMessage(...)` with one app-assigned
   stable `sendId` per logical send.
2. The proxy marshals a `ProxyRequest.lxmfSend` envelope (carrying the `sendId`)
   over IPC to the extension.
3. The NE dispatches to `PythonNodeEngine.lxmfSend`, dedups on the `sendId` via
   the durable `SentIdStore` (a send whose `sendId` is already recorded is
   skipped, not double-sent), then `rns_bridge.send_opportunistic` builds and
   sends the LXMF message in-process in the NE. On a committed result the
   `sendId` is recorded.
4. Outbound state returns through the GRDB `messages.state` column and the
   `network.columba.newMessage` Darwin notification.
5. If the extension is unavailable, the app stores the request (with the same
   `sendId`) in the App-Group outbox; `PythonNodeEngine.replayOutbox()` drains it
   on the next node start and replays each entry through the same deduped send
   path. A lost live reply plus replay therefore cannot double-send.

## Announce flow

In background mode the extension announces its own `lxmf.delivery` destination:

- on node start, after the relay reports connected;
- on relay reconnect, so a restarted relay promptly relearns the path; and
- periodically at the configured interval.

The app's announce action routes through `ProxyRnsBackend.announce` → IPC →
`PythonNodeEngine` → `rns_bridge`. Foreground mode dispatches the same action
locally through `LocalNodeAdapter`.

## IPC and event bridge

- **Control IPC** (`Sources/Shared/ProxyIPC.swift`) defines Foundation-only
  `ProxyRequest`/`ProxyResponse` envelopes. `ProxyRnsBackend`
  (`Sources/RNSBackendProxy/`) sends them with
  `NETunnelProviderSession.sendProviderMessage`; `PacketTunnelProvider` decodes
  and dispatches them through `NodeCommandDispatcher`. Keeping this seam
  Foundation-only prevents any RNS/LXMF type from crossing it — node-owning
  operations cross as serialized scalars/`Data`.
- **Event bridge:** the NE's `drain_events` is a bounded, NON-destructive read of
  the durable inbox (each row carries its `seq`). The app re-emits each drained
  event as a `BackendEvent` on its stream, then advances the cursor via
  `ProxyRequest.ackInbox(maxSeq:)`; the NE deletes only rows at or below the acked
  cursor. Unacked rows survive a lost drain reply or app termination and are
  re-returned on the next drain (at-least-once delivery; announce dedup and the
  UI's message-hash idempotency make re-delivery idempotent).

## Shared state

- **Identity:** Both hosts read/write the same shared keychain identity and
  App-Group defaults. App Group defaults carry the resolved group name for
  locked-start cases.
- **Message store:** The Python node's inbound rows are written by `rns_bridge`
  into the shared App-Group GRDB store (WAL + busy_timeout for cross-process
  access); the app's `NodeInboundReplay` scans it on the Darwin `newMessage` ping
  (immediately while open) and on start (catch-up). Outbound delivery-state
  updates are also owned by the NE in background mode.
- **Memory trace:** `Sources/Shared/NEMemoryTrace.swift` is written by the
  extension into a fixed 8192-slot ring plus an in-place live slot at
  `<App Group>/Library/ne-memory.bin`, and read by the app, which charts it at
  Settings -> Reticulum Hosting -> Memory Usage. It lives under `Library/` rather
  than the App-Group root so `devicectl device copy from` can pull it off a
  device.
- **Memory attribution (diagnostic branch):** DEBUG NE builds enable
  `COLUMBA_MEMORY_ATTRIBUTION=1` before Python boots. Every five minutes,
  `[MEM-NATIVE]` records all-zone malloc in-use/reserved bytes and task
  footprint/resident/virtual/compressed bytes; `[PYMEM]` records CPython
  allocated-block count, available pymalloc arena statistics, and bounded
  reachable-byte estimates for named RNS/LXMF tables and the bridge event queue.
  Join by epoch `wall_ms` and `pid`, not the log's date-free prefix. Unsupported
  counters are explicitly unavailable. The Mac-only sampler regression runs with
  `python3 -B -m unittest Tests.static.test_ne_sampler_retention`.
- **Path expiration:** Columba does not override RNS's `PATH_TIMEOUT`, legacy
  `DESTINATION_TIMEOUT`, or mode-specific path timeouts. Reticulum selects
  expiration from the receiving interface's mode and refreshes it on qualifying
  liveness events. The unused-path occupancy limit remains separate and can cull
  never-used paths earlier; existing persisted expiry timestamps are not rewritten.

## Load-bearing invariants (background mode)

1. **Single node, single runtime:** The selected host alone owns `lxmf.delivery`
   and is the ONLY Reticulum runtime in the device. In background mode the
   extension owns it; the app has no RNS runtime and does not start a competing
   destination-owning backend, TCP interface, or radio.
2. **Single delivery authority:** In background mode the extension handles
   inbound delivery persistence and app-composed outbound send/persist work. The
   app may still write UI-managed conversation and message state, but it does
   not run a second node or independently terminate inbound transfers.
3. **Durable, cursor-acked events:** The durable event inbox advances only by
   explicit ack/cursor, so a lost reply or app death cannot silently drop
   delivery-state updates or announces (at-least-once, idempotent on re-delivery).
4. **Stable submission identity:** Outbound sends carry an app-assigned `sendId`;
   the NE dedups on it so a lost live reply plus outbox replay cannot double-send.
5. **Stable node identity:** Shared identity plus shared store recreates the same
   node after extension restart; on-demand connection can relaunch it.
6. **Foundation-only seam:** Files crossing the app/NE IPC seam import Foundation
   only; no RNS/LXMF type crosses it.

---

## Build and packaging

Build with the single app scheme:

```sh
xcodebuild -project Columba.xcodeproj \
  -scheme Columba \
  -configuration Debug \
  -destination 'generic/platform=iOS Simulator' \
  build
```

The `Columba` scheme's Build action includes `ColumbaApp` and
`ColumbaNetworkExtension`; its Test action includes `ColumbaAppTests`. Physical
device verification requires signing and provisioning for both the app and
extension, including Network Extension, App Group, and shared keychain
capabilities.

`support/configure-unified-hosting.rb` is the authoritative source-graph
reconciler. `support/verify-flavor-artifact.py unified <app>` checks both host
payloads, the embedded extension, native ABI exports, framework linkage, and
signing entitlements; its legacy modes remain for inspecting historical
artifacts only.

---

## Historical on-device evidence (2026-06-02, iPhone 14)

The following evidence predates the unified hosting architecture and the
migration of the node engine from ReticulumSwift to in-NE Python RNS, and must
not be presented as current verification:

- **Announce-out:** The extension's `lxmf.delivery` announce was cryptographically
  validated against RNS `validate_announce`, and the relay installed a path.
- **Inbound LXMF delivery:** A real desktop-peer DIRECT message reached
  `DELIVERED` at the sender. Extension diagnostics reported `inbound message
  persisted`; the node validated and stored it, and the delivery delegate posted
  the notification.

The June 2 run did not exercise locked-device delivery.

## Current verification

Current background-hosting changes require fresh evidence from the single app
target:

1. Build and test the `Columba` scheme so the app, `ColumbaAppTests`, and
   extension are all covered.
2. Inspect the unified product to confirm the extension is signed and embedded,
   links the shared Python payload, and the single Python payload contains
   `app/rns_bridge.py` and `RNS.Internals`.
3. On a signed physical device, choose background hosting, complete onboarding
   and its background-delivery gate, grant VPN permission, install/start/wait for
   the tunnel, and verify status/settings and extension diagnostics.
4. Repeat announce, inbound proof/persist/notification, outbound, restart/outbox
   replay, locked-device, and the drain/ack event-bridge scenarios. Record
   device/OS, commit, signing/capability state, and diagnostics.

Until those checks are rerun, the June 2 results remain historical evidence.
