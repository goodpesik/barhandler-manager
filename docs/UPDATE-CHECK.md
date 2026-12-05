# Update check — frontend integration

The manager reads the signed release manifest of Device Handler from our
own storage once an hour in the background and embeds the result in two
endpoints. The
frontend uses this to surface an "Update available" modal that, on
click, calls the existing `POST /system/update` endpoint to trigger the
update.

## Source and verification

- Manifest: `<DOWNLOADS_BASE>/<channel>/manifest.json` and its signature
  `manifest.json.sig`. Defaults: `DOWNLOADS_BASE` =
  `https://downloads.barhandler.com/device-handler`, channel `stable`
  (constants in `src/release_verify.py`).
  A machine switched to `beta` (see "Release channels" below) reads
  `beta/manifest.json` and `stable/manifest.json`.
- The manifest is used only after `src/release_verify.py` accepts it:
  ed25519 signature valid under a key from `src/release_keys.py`, product
  `device-handler` and the expected channel, `sequence` not lower than the
  last accepted one. Verification runs in a worker thread.
- The last accepted `sequence` is stored in `update_state.json` next to
  `config.yaml` and in its mirror `update_state.json.bak`, so a replayed
  older manifest stays rejected after a restart. On start the higher readable
  value of the two wins; an unreadable or invalid file is ignored with a
  warning. Only when both are unusable does the floor start from 0 again
  (logged at warning); the install and update paths still refuse any version
  not newer than the installed one. A failed save is retried on the next
  accepted manifest.
- Each listed file must have the path `releases/<version>/<name>`, where
  `<name>` is its key in `files` and holds only letters, digits, `.`, `-`
  and `_` (not starting with `.`); any other path rejects the manifest.
- Manifest and signature are read to the end with a 256 KiB cap each; a
  larger response is rejected.
- A rejected manifest changes nothing: the reason is logged at warning
  (`release manifest rejected: ...`), the previous accepted values stay, and
  with none `has_update` stays `false`. An accepted one is logged at info
  with its version and sequence.
- The accepted manifest (immutable `releases/<version>/` paths, sizes and
  SHA-256 of every file) is kept as `UpdateChecker.verified_manifest` for the
  update paths, which check each downloaded file against it before use.
- Rollback rule (for the rollback step of the release flow): a rollback
  (`republish.yml`) publishes the previous version's manifest re-signed with
  a new sequence higher than every one published before and with
  `"rollback": true`. An old manifest is never republished with its old
  sequence, because clients that accepted a later one reject it. A normal
  publish never sets the marker.
- A LOWER version than the installed one is accepted only when the signed
  manifest carries `"rollback": true` AND its `sequence` is strictly higher
  than the client's floor (the last accepted sequence; a floor of 0 means
  unknown and allows no rollback). Without the marker only a newer version
  is accepted. The manager then reports `has_update: true` for the older
  version, and `POST /system/update` installs it. When the verified
  install starts, its sequence and version are recorded in
  `update_pending.json` next to `update_state.json`; the floor itself is
  not raised yet, so a failed install can retry the same rollback. When the
  manager starts on that version, the recorded sequence becomes the stored
  floor before the first check, without the network, so a stale or
  replayed manifest below it is refused. A client with no stored floor
  (floor 0: no `update_state.json`, or both copies unusable) cannot take a
  rollback: it stores the rollback manifest's sequence and stays on its
  version until a newer release is published. The rule lives in one function,
  `release_verify.version_rejection`, used by the update check, the update
  route and the `release_verify.py` CLI the installers and
  `update.sh` / `update.ps1` call. A fresh install is unaffected.
- Trusted keys live in `src/release_keys.py`: `dh-ci-1` signs every normal
  release in CI; `dh-recovery-1` is kept offline and is used only to sign an
  emergency release that rotates the CI key. Both keys verify any manifest.
  A table entry that does not decode to 32 bytes rejects every manifest
  (fail closed).

## Release channels (stable, beta)

- Versions: `X.Y.Z` (stable) and the pre-release `X.Y.Z-beta.N` (beta).
  Order follows semver: `2.3.0-beta.1 < 2.3.0-beta.2 < 2.3.0 < 2.3.1`;
  build metadata of a local VERSION (`2.3.0+dev`) is ignored for ordering. A
  manifest is accepted only when its version kind matches its channel:
  `beta/manifest.json` carries only `X.Y.Z-beta.N`, `stable/manifest.json`
  only `X.Y.Z`.
- The channel of a machine: env `BHM_CHANNEL` when set, else the top-level
  key `release_channel` in `config.yaml`, else `stable`. Only `stable` and
  `beta` exist; any other value means `stable` (logged at warning). The
  manager logs `update check: release channel <name>` at start.
- A `stable` machine reads only `stable/`. A `beta` machine reads `beta/`
  and `stable/` (each manifest checked against its own channel) and offers
  the highest version it may install, so it also receives a stable release
  newer than the last beta (2.3.0 after 2.3.0-beta.2).
- One sequence floor for both channels. Sequences are the signing time
  (Unix seconds), so they grow across channels, and the floor never has to
  be reset when a machine changes channel. The manifest of the other
  channel that is older than the floor is refused (warning in the log,
  once per manifest, not on every poll) until that channel publishes again. Consequences: beta -> stable moves to
  the next stable release (`X.Y.Z` is newer than `X.Y.Z-beta.N` and is
  signed later); stable -> beta never takes a beta older than the installed
  version; going back from a beta to an OLDER stable needs a rollback or a
  fresh install.
- `POST /system/update` and `GET /system/update/installer` decide on the
  same channels; the update process gets `BHM_CHANNEL` = the channel of the
  manifest decided on (pinned by `BHM_EXPECT_MANIFEST_SHA256`). That value
  only selects the manifest to read and never changes `config.yaml`.
- Script installers: `--channel stable|beta` (`install.ps1 -Channel`), else
  env `BHM_CHANNEL`, else `release_channel` in `config.yaml`, else the
  channel the installer was staged for (installers under `beta/` default
  to beta). A channel given with `--channel` / `-Channel`, or the default
  of a beta installer, is written to `config.yaml` as
  `release_channel: <name>` before the service starts.
- Publishing (owner): VERSION `X.Y.Z-beta.N` merged into `production`
  publishes to `beta` only: `device-handler/beta/manifest.json` (+ `.sig`)
  and the `beta/` aliases (`beta/install.sh`, `beta/install.ps1`,
  `beta/device-handler-setup.exe`, ...); `stable/` is not written and no
  GitHub Release is created (tag `vX.Y.Z-beta.N` only). The two approvals of
  the Environment `release` apply as for stable. `test.yml` accepts a beta
  VERSION in the PR into `production`: it must be above the latest tag of
  its channel and above the latest stable tag; a stable VERSION must be
  above the latest stable tag only (a stable hotfix may follow a beta of
  the next version). Prune keeps every version a channel manifest names.
  Rollback of a channel: `republish.yml` with inputs `version` and
  `channel`.

### Switching one test machine to beta and back

Script install (macOS / Linux / Raspberry Pi):

```bash
# to beta (installs the current beta and saves release_channel: beta)
curl -fsSL https://downloads.barhandler.com/device-handler/beta/install.sh | bash -s -- --force --channel beta
# back to stable (the machine moves at the next stable release, which is
# newer than any of its betas)
sed -i.bak '/^release_channel:/d' ~/.barhandler-manager/config.yaml
~/.barhandler-manager/stop.sh && ~/.barhandler-manager/start.sh
```

Windows script install (PowerShell):

```powershell
# to beta (over an existing install; saves release_channel: beta)
irm https://downloads.barhandler.com/device-handler/beta/install.ps1 -OutFile "$env:TEMP\install.ps1"
powershell -NoProfile -ExecutionPolicy Bypass -File "$env:TEMP\install.ps1" -Force -Channel beta
# back to stable: delete the release_channel line from
# %USERPROFILE%\.barhandler-manager\config.yaml, then run stop.cmd and start.cmd there
```

Windows app (`device-handler-setup.exe`) and macOS app (`.pkg`):

1. Add the line `release_channel: beta` to `config.yaml` (Windows: the
   install folder next to `bhm.exe`; macOS: `~/.barhandler-manager/`).
2. Restart Device Handler (or the computer).
3. The dashboard offers the beta; Update installs it.

Back to stable on any install: delete the `release_channel` line from
`config.yaml` (or set `release_channel: stable`) and restart Device
Handler. The machine stays on its beta until a newer stable release is
published (it never downgrades). To return to an older stable at once,
uninstall and install the stable release fresh. On macOS the package
installer compares numeric versions only (a beta `.pkg` carries `X.Y.Z`),
so installing stable `2.3.0` over `2.3.0-beta.2` shows "this version is
already installed"; continue.

## Endpoints

Both endpoints are **no-auth** (`/health` and `/version`). Use whichever
you're already polling.

### `GET /version`

Dedicated endpoint, smaller response.

```json
{
  "version": "0.3.0",
  "latest_version": "0.3.28",
  "has_update": true,
  "release_url": "https://downloads.barhandler.com/device-handler/releases/0.3.28/notes.html",
  "release_published_at": "2026-06-02T17:43:56Z",
  "checked_at": "2026-06-03T07:49:14.707632+00:00"
}
```

### `GET /health`

Same fields, plus the existing `status` + `printers[]` payload. If you
already poll `/health` for printer status pills, you don't need a second
round-trip — just read the same fields off the same response.

## Field reference

| Field | Type | Meaning |
|---|---|---|
| `version` | string | The version the manager is currently running. Read from the `VERSION` file written by `update.sh`. |
| `latest_version` | string \| null | The `version` of the last accepted manifest; the running version when that manifest is older than it and not a signed rollback (a beta machine that reads only an older stable). `null` on a fresh boot before the first poll completes, or while the storage is unreachable or every manifest is rejected. |
| `has_update` | boolean | `true` iff `latest_version > version` (X.Y.Z compare). Always `false` when `latest_version` is `null` — absence of confirmation is treated as "no update", not "unknown". |
| `release_url` | string \| null | The manifest's `notes_url`: the release notes page. Open in a new tab for changelog. |
| `release_published_at` | string \| null | ISO 8601 `published_at` from the manifest. |
| `checked_at` | string \| null | ISO 8601 timestamp of when the manager last accepted a manifest. Useful to surface "checked 12 min ago" in the modal. |

## Suggested frontend flow

1. While the manager is connected (you already detect this through
   `/health`), poll one of the two endpoints on whatever cadence you
   already use (every 5-30 s).
2. When `has_update === true` and no modal has been shown this session,
   pop the modal:
   ```
   Доступна нова версія менеджера
   Поточна: 0.3.0
   Нова:    0.3.28  (release notes ↗)
   [ Оновити ]   [ Пізніше ]
   ```
3. On **Оновити** click — call the existing protected endpoint:
   ```
   POST /system/update
   X-Api-Key: <bf11b47b-...>
   ```
   This is exactly what the dashboard's own "Оновити" button does. The
   manager spawns `update.sh` in the background, restarts itself, and
   the frontend will start failing the next health poll for ~10-30 s.
   When `/health` comes back with the new `version`, dismiss the modal.

   Before anything starts, the manager downloads the manifest again and
   verifies it for installing (trusted signature, version strictly newer
   than the installed one or a signed rollback above the floor, sequence not
   below the last accepted one), then
   downloads the file it will run (`device-handler-<arch>.pkg` for the mac
   app, `install.sh` / `install.ps1` for a script install without its
   `update.sh` / `update.ps1`) into `<APP_DIR>/updates/` and checks its size
   and SHA-256. Any failure answers `502` with
   `detail.code = "update_not_verified"` and a message for the person;
   nothing is run, and the reason is in the manager log and `update.log`.
   The busy check (`409`) runs again right before the restart.

   The script installers (`install.sh`, `install-android.sh`, `install.ps1`)
   and the `update.sh` / `update.ps1` they write verify the manifest the
   same way: on an existing install they refuse a version older than the
   installed one (except a signed rollback above `BHM_MIN_SEQUENCE`), and
   when the manager starts them it passes its last accepted sequence
   (`BHM_MIN_SEQUENCE`), which they also enforce. Run by hand without
   `BHM_MIN_SEQUENCE`, they never take a rollback. The manager also passes
   the SHA-256 of the exact manifest it verified for this update
   (`BHM_EXPECT_MANIFEST_SHA256`, also when only `update.sh` /
   `update.ps1` runs); they refuse any other manifest before a release file
   is downloaded, so a stale or replayed manifest served during the update
   is not installed. Run by hand, without the variable, nothing is pinned.
   Limit:
   a fresh install has no stored version or sequence, so it accepts any
   validly signed manifest of the channel, including an older one replayed
   by someone who can intercept its TLS connection; manifests carry no
   expiry.

   On the Windows app the answer is `{"started": false, "download_url":
   "/system/update/installer", ...}`. `GET /system/update/installer`
   (same API key) does the same verification on every request — a cached
   copy is re-checked and downloaded anew when it no longer matches — and
   only then returns the installer as an attachment. The dashboard saves
   it and the person runs it.

## Suppressing "later" until next release

If the user clicks **Пізніше**, store the dismissed version
(e.g. `localStorage.setItem('bhm.dismissedUpdate', latest_version)`).
Only re-show the modal when `latest_version` is **different** from the
dismissed one. That way every new release re-prompts but the user isn't
nagged about a release they already declined.

## Edge cases

- **`latest_version` is `null` indefinitely** — the storage is
  unreachable or every manifest is rejected (see the manager log for
  `release manifest rejected`). Frontend should treat as "no update" and
  not nag.
- **`current_version` is `0.0.0`** — `VERSION` file missing or
  unreadable. Treat the install as broken; surface a separate banner
  rather than the update modal.
- **Polling /version every second is fine** — it's a hot path that
  reads cached in-memory state; no network call per request. Same for
  `/health`.
