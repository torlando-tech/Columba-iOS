# Maestro UI flows

This directory holds [Maestro](https://maestro.mobile.dev/) flows the
columba-suite **ui-screenshotter** agent runs against the iOS Simulator on
each `columba-suite/*` PR that touches UI files. The agent captures
each flow at BASE_REF and HEAD, in both light and dark Simulator
appearances, and links the resulting PNG pair from the PR's PLAN.md so
reviewers can see the visual change before merging.

## Adding a flow

1. New file `flows/<name>.yml`. Use existing flows as templates.
2. Make it deterministic: pass `ui-screenshotter: true` on launch to create a
   disposable DEBUG identity, and make no persisted network-state assumptions.
   Do NOT add `clearState`/`clearKeychain` by default — see the cold-start
   policy below; a cold start costs ~90 s on CI runners.
3. End with `takeScreenshot: <name>` (the agent expects the PNG to land
   at `./<name>.png`).
4. Don't add voice-call flows yet — they need a debug-only `lxma://debug/...`
   URL handler that doesn't exist (Stage 1 limitation).
5. Assert a stable screen-specific accessibility identifier immediately before
   `takeScreenshot`; optional tab taps must never silently capture another tab.
6. For asynchronously rendered content, wait on an app/native readiness
   identifier rather than an animation timeout. The map flow waits for
   MapLibre's `mapViewDidBecomeIdle` signal through `map_canvas_ready`.

## Running locally

```sh
export JAVA_HOME=/opt/homebrew/opt/openjdk@21/libexec/openjdk.jdk/Contents/Home
export PATH="$JAVA_HOME/bin:$HOME/.maestro/bin:$PATH"
maestro --device <UDID> test flows/contacts-list.yml
```

The `<UDID>` is from `xcrun simctl list devices booted`.

## Cold-start policy and flow order

CI runs the flows sequentially against one simulator, and a full state wipe on
every flow would blow the time budget. Only two flows clear state:

- `contacts-list.yml` — first in the loop; owns the baseline wipe
  (`clearState` + `clearKeychain`).
- `interface-connectivity-banner.yml` — its first segment asserts cold-route
  semantics (Settings never initialized), so it wipes on its own.

Every other flow relaunches **warm** and may depend on the state left by the
flows before it. The loop order in `.github/workflows/tests.yml` is therefore
load-bearing:

```
contacts-list → chats-list → settings → map → theme-persistence
              → interface-connectivity-banner → network-interface-details
```

- `map` runs **before** `theme-persistence` so its capture keeps the default
  theme (`theme-persistence` selects Light + Ocean and leaves them set).
- `network-interface-details` starts with zero interfaces because the banner
  flow (which wipes) precedes it and adds none.

When adding a flow, append it after `contacts-list` with a warm launch unless
it genuinely needs cold state; if it does, document why in the flow file and
place it last before another wiping flow, never between warm flows that assume
its absence.

## Pull-request CI

`.github/workflows/tests.yml` installs the already-built `Columba` simulator app
and runs every flow in the loop order above on each pull request targeting
`main`. A failed landmark or readiness assertion fails the required test job.
Screenshots and Maestro diagnostics are uploaded as the `ui-screenshots`
artifact even when a flow fails.

To run a single warm flow locally with CI-equivalent state, run
`flows/contacts-list.yml` first (it performs the baseline wipe), then the flow
under test.

## Stage roadmap

- **Stage 1** (now): deterministic landmark/readiness assertions, capture, and
  write the table to PLAN.md; PR CI also archives the screenshots.
- **Stage 2**: pixel diff column.
- **Stage 3**: regression gating (PR fails if golden flow drifts > N%).
- **Stage 4**: graduate to PR comments + GitHub-attachment uploads.

Plan: `~/.claude/plans/ui-screenshotter.md` (vault `Agent Plans/`).
