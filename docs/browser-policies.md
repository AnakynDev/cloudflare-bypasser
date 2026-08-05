# Locked browser policies — WebGPU and H.264/WebRTC

Two fingerprint signals in a fresh Camoufox launch never match a real
Firefox install, no matter what's passed via `firefox_user_prefs`:

- `navigator.gpu.requestAdapter()` always resolves `null`.
- WebRTC's codec list never includes `video/H264`.

Both trace back to **locked Enterprise Policies** baked into the browser
bundle Camoufox downloads (`camoufox fetch`), not to anything this package
controls at runtime:

```
<camoufox browser install dir>/distribution/policies.json
```

(on Windows, typically under
`%LOCALAPPDATA%\camoufox\camoufox\Cache\browsers\official\<version>\distribution\policies.json`)

```json
"policies": {
  "HardwareAcceleration": false,
  "DisableSystemAddonUpdate": true,
  "AppUpdateURL": "https://localhost",
  "DisableAppUpdate": true,
  ...
}
```

These are visible under `lockedPreferences` in `about:support` — Firefox
policies intentionally cannot be overridden by regular prefs, which is why
`firefox_user_prefs={"dom.webgpu.enabled": True, ...}` alone never helped.

## WebGPU — `HardwareAcceleration: false`

Confirmed via `about:support`'s Graphics section, which fails outright
while this is locked off:

```
Troubleshoot data provider failed: graphics
TypeError: can't access property "getParameter", ext is null
```

WebGPU needs the same compositor/GPU pipeline this policy disables. It most
likely comes from Playwright's own Firefox distribution (which disables GPU
acceleration by default for CI reliability on GPU-less machines), inherited
as-is by Camoufox's fork — not something Camoufox added on purpose.

## H.264/WebRTC — `DisableSystemAddonUpdate: true`

Firefox's H.264 decoder (OpenH264) ships as a GMP plugin, downloaded on
demand rather than bundled — the same "system add-on" update mechanism this
policy blocks (parallel to `DisableAppUpdate` + `AppUpdateURL: localhost`
blocking regular Firefox updates). With it locked, the plugin can never
download, so WebRTC's codec list stays software-only (no H.264 entry)
forever, regardless of `media.gmp-gmpopenh264.enabled` or how long the
process waits.

## What fixes both (confirmed, but not shippable in code)

Three things had to be true together:

1. Flip both policies in the installed browser bundle:
   ```json
   "HardwareAcceleration": true,
   "DisableSystemAddonUpdate": false,
   ```
2. Launch with a **persistent profile** (`get_clearance(..., profile_dir=...)`,
   which maps to Camoufox's `persistent_context=True` + `user_data_dir`).
3. `firefox_user_prefs` with `dom.webgpu.enabled: True` and
   `media.gmp-manager.lastCheck` / `lastEmptyCheck` reset to `0` (so Firefox
   checks for the GMP plugin immediately instead of waiting on its own
   schedule) — both are set automatically when `profile_dir` is passed.

With all three, a single ~30s wait after the first navigation was enough
for `gmp-gmpopenh264/<version>/gmpopenh264.dll` to actually appear in the
profile directory (version `2.6.0` — identical to a real Firefox 153
install's `media.gmp-gmpopenh264.version`), and the resulting fingerprint
matched a real Firefox sample almost exactly:

- WebRTC codecs: `VP8, rtx, VP9, H264, H264, H264, H264, AV1, ulpfec, red`
  (same entries, same order, same count).
- `media.decodingInfo.h264.powerEfficient`: `true` (hardware decode, not
  software fallback).
- WebGPU: real adapter, `vendor`/`architecture`/`device`/`description` all
  blank strings (Firefox scrubs those for privacy) and an 11-entry
  `features` list — matching the real sample's shape exactly.

None of the three alone was enough — e.g. the policy flips with a fresh
(non-persistent) profile still resolved a `null` WebGPU adapter and never
downloaded the GMP plugin.

## Why this isn't automated by `get_clearance()`

`policies.json` lives inside the *downloaded browser bundle*, not in this
package. Editing it:

- Gets silently reverted by every fresh `camoufox fetch` / browser update.
- Has to be repeated by hand on every machine that runs this library — it
  can't be expressed as a Python launch kwarg, since Firefox reads it before
  any of Camoufox's own config injection runs.

So `profile_dir` (this package's half of the fix) is real and shipped;
flipping both policies is a manual, per-machine step until/unless Camoufox
changes its bundled defaults upstream. Worth filing as a question against
the Camoufox project rather than working around indefinitely.

## Caveat

The WebGPU match was validated by comparing `features`/`vendor`/
`architecture`/`device` against one real Firefox sample — not exhaustively
checked against a wide range of real GPUs, so treat "matches the real
shape" as a strong signal, not a proof that `adapter.info` can never leak
real hardware once acceleration is genuinely on.
