# Background hosting — on-device test plan

Historical background-hosting work verified inbound LXMF delivery, announce
paths, and the relay TCP path on a physical device. Those historical results are
orientation, not release evidence for the unified hosting architecture; perform
the fresh physical-device checks below before claiming device support. The
remaining hard surface includes radios, delivery while locked, and the memory
gate.

> Before any test below, build the single `ColumbaApp` target through the
> `Columba` scheme and select background hosting in Settings → Reticulum Network
> → Choose Hosting Mode. Hosting is a runtime setting saved for the next fresh
> launch; both hosts share the same engine and state. Confirm operation through
> Settings → Network Status and the Reticulum Network card.
>
> Peer for all tests = the **Android Columba** client ("Torlando - Columba",
> lxmf.delivery dest `<peer-dest>…`). Relay = the LAN Reticulum host (`lxmd`/`rnsd`).

---

## 1. Radios and BLE / RNode delivery

In background mode the Network Extension owns the node and its native radios;
the app process owns no destination and does not forward radio frames.

- [ ] **BLE inbound:** pair the device with a BLE Reticulum peer (RNode/again the
      Android client over BLE, **TCP relay disabled** so the only path is BLE).
      Peer announces → appears in Contacts → Network tab. Peer sends an LXMF
      message → message renders + a delivery proof goes back. Confirms inbound
      delivery and proof egress through the background host.
- [ ] **BLE announce egress:** tap the announce button → confirm the NE's
      self-announce reaches the BLE peer (peer sees us). Check `ext-diag.log`
      for `announce EMITTED … ifaces=[…ble…]`.
- [ ] **RNode (best-effort):** same two checks over an RNode interface. RNode-on-
      iOS is immature — treat failures as a scope note, not a background-mode
      regression.
- [ ] **Dual-path dedup:** peer reachable over **both** TCP relay and BLE at once;
      send one message → exactly **one** row + **one** banner (NE-side dedup).
- [ ] **MTU sanity:** send a multi-part message over BLE (small attachment) →
      confirm the NE never forms a link the radio MTU cannot carry (no stalled
      transfer). Watch for resource-cancel in `ext-diag.log`.

---

## 2. Delivery while locked / backgrounded

In background mode the NE must complete delivery and post the notification
**itself** while the host app is suspended and the phone is locked (a suspended
app cannot be woken — Apple DTS 769398).

- [ ] **Locked opportunistic:** unlock once since boot, then **lock** the device,
      leave it ~30s (app suspended, NE alive). Peer sends an opportunistic LXMF
      message → a **rich** banner (sender name + preview) on the lock screen.
      Unlock → message already in the thread, no re-fetch.
- [ ] **Locked direct + attachment:** locked, peer sends a direct message with a
      small image → NE completes the Link + reassembly while locked, persists,
      notifies. Then a **large** attachment (exercises disk-streaming).
- [ ] **Backgrounded (not locked):** app backgrounded (home screen), peer sends →
      banner + thread updates on next foreground.
- [ ] **Jetsam recovery:** background the app, force-kill the NE under memory
      pressure (or `devicectl … process terminate` the NE pid) → the on-demand
      rule relaunches the tunnel → next message still delivers.
- [ ] **Restart identity invariance:** note the delivery dest
      (`<delivery-dest>…`), kill + relaunch the NE, confirm the **same** dest +
      intact history (shared identity + shared store ⇒ transparent restart).
- [ ] **Proof timing:** confirm the sender (Android) shows "delivered" (our proof
      arrived) for each locked delivery — no send-side timeout.

Capture lock-screen behavior with a photo/video (no unified-log over WiFi). Pull
the NE log after each run: `devicectl … appDataContainer … Documents/ext-diag.log`
— that is the app's launch-time mirror. The NE's LIVE copy is in the App-Group
container at `Library/ext-diag.log`; the Documents mirror only advances while the
app runs, so pull the App-Group copy for post-kill forensics.

---

## 3. Under-pressure / NE memory gate

**Goal:** prove the NE survives the realistic delivery **peak** without a
memory-reason jetsam kill.

**Why it felt hard:** there is no Xcode memory gauge over WiFi and the NE is a
separate, hard-to-attach process. The trick is to make the **NE log its own
memory** and drive load from a desktop peer — no debugger needed.

### 3a. Instrumentation — shipped as `NEMemoryTrace`

The NE samples itself into a fixed 8192-slot ring in the App-Group container
(`ne-memory.bin`), charted in the app at **Settings → Reticulum Hosting → Memory
Usage**. The sampler records `task_vm_info.phys_footprint`, not resident size;
it preserves generations with no `.stop` marker for jetsam detection; and it
runs on a detached native `Thread` rather than a cooperative task or run-loop
timer.

### 3b. Drive load (desktop peer over the relay)

- [ ] **Small/opportunistic burst:** desktop peer sends N opportunistic messages
      back-to-back to our dest → sample peak resident across the prove+persist window.
- [ ] **Small Link/Resource:** peer sends a small direct (Link) message → sample
      across link setup + reassembly.
- [ ] **Large attachment:** peer sends a 24–32 MB **incompressible** attachment
      (`autoCompress:false`) → this is the real stressor; it exercises
      disk-streaming. Sample the whole transfer.
- [ ] Run each scenario **5×** to catch variance.

### 3c. Verdict (iPhone 14)

- [ ] **PASS:** peak `phys_footprint` (Memory Usage screen, or the
      `ne-memory.bin` ring) stays at least 8 MB below the ceiling this device
      enforces — read via `idevicesyslog` (`memorystatus: … ActiveHard <N> MB`),
      never from `os_proc_available_memory()` — across all 5 runs, and zero
      generations end without a stop marker.
- [ ] Cross-check the app's kill inference against the kernel: `idevicesyslog`
      emits a `jetsamEvent` line naming the killed process. Every "stopped
      unexpectedly" card on the Memory Usage screen should have a matching
      `jetsamEvent`. A kernel kill the chart missed means the stop marker was
      written too late — a `NEMemoryTrace` bug, not a false positive.
- [ ] **CONDITIONAL:** small fits but the large attachment breaches → ship small-
      payload delivery now; large-payload delivery is gated on window-bounded
      streaming peaks.
- [ ] **FAIL:** even a small Resource gets jetsam-killed → escalate.

> Without the harness, drive real traffic from the Android peer, then open
> **Settings → Reticulum Hosting → Memory Usage**, or pull the ring off the
> device: `xcrun devicectl device copy from --device <UDID> --domain-type
> appGroupDataContainer --domain-identifier group.network.columba.Columba
> --source Library/ne-memory.bin --destination /tmp/ne-memory.bin`.

---

## Tooling cheatsheet

- Device: iPhone 14, devicectl id `<device-id>`. Get the **current LAN IP** from
  the NE socket / `lsof`, not memory (DHCP moves it).
- Pull NE log: `xcrun devicectl device copy from --device <id> --domain-type appDataContainer --domain-identifier network.columba.Columba --source Documents/ext-diag.log --destination /tmp/ext-diag.log`
- Pull NE log (LIVE, App-Group): same but `--domain-type appGroupDataContainer --domain-identifier group.network.columba.Columba --source Library/ext-diag.log`. The appDataContainer copy above is the app's launch-time snapshot; the App-Group copy is the authoritative post-kill source.
- Pull the NE memory ring from the app container (no App-Group access needed): `--domain-type appDataContainer --source Documents/ne-memory.bin`; for the live ring pull `Library/ne-memory.bin` from the App Group.
- Pull app log: same, `--source Documents/diag.log`.
- Relay bounce (clears a wedged daemon): `launchctl kickstart -k gui/$(id -u)/network.reticulum.rnsd` and `…/network.lxmf.lxmd`.
- Build and test with the unified `Columba` scheme. The **Build** action owns
  `ColumbaApp` and `ColumbaNetworkExtension`; the **Test** action owns
  `ColumbaAppTests`. Verify the host, tests, and extension together — an
  app-only build is a false green for Network Extension changes.
