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
  publishes the previous version's manifest re-signed with a new sequence
  higher than every one published before. An old manifest is never
  republished with its old sequence, because clients that accepted a later
  one reject it.
- Until the real public keys replace the placeholders in
  `src/release_keys.py`, every manifest is rejected (fail closed).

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
| `latest_version` | string \| null | The `version` of the last accepted manifest. `null` on a fresh boot before the first poll completes, or while the storage is unreachable or every manifest is rejected. |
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
