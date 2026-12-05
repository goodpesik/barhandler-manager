# Verified release download, shared by install.sh and install-android.sh.
#
# Not a script of its own: scripts/stage_installers.py puts this text in
# place of the marker line of both installers when a release is staged, and
# fills the markers below with src/release_verify.py, src/release_keys.py and
# the download address. An installer taken straight from git has none of
# this, so it installs nothing (fail closed).
#
# Rule: nothing downloaded is unpacked or run before the verifier accepted
# the signed manifest AND the file's size and SHA-256 named in it. Files
# come from the immutable releases/<version>/ folder of the verified
# manifest, never from the mutable <channel>/ aliases.

RELEASE_DEFAULT_BASE="@@DOWNLOADS_BASE@@"
RELEASE_DEFAULT_CHANNEL="@@RELEASE_CHANNEL@@"
# BHM_DOWNLOADS_BASE only moves WHERE files come from; what is accepted is
# still decided by the signature.
RELEASE_BASE="${BHM_DOWNLOADS_BASE:-$RELEASE_DEFAULT_BASE}"

# config_release_channel: `release_channel:` of $INSTALL_DIR/config.yaml, or
# nothing (no file, no key). Comments and quotes are dropped.
config_release_channel() {
    [ -n "${INSTALL_DIR:-}" ] && [ -f "$INSTALL_DIR/config.yaml" ] || return 0
    sed -n 's/^release_channel:[[:space:]]*//p' "$INSTALL_DIR/config.yaml" 2>/dev/null \
        | head -n 1 | sed 's/#.*//' | tr -d "\"' \t\r"
}

# resolve_release_channel ARGS...: sets RELEASE_CHANNEL, the channel to
# follow, and RELEASE_CHANNEL_FROM (arg, env, config or default). The first
# of: `--channel NAME` / `--channel=NAME` among ARGS, env BHM_CHANNEL (the
# manager and update.sh pass the channel of the manifest they decided on),
# `release_channel` in config.yaml, the channel this installer was staged
# for. Only stable and beta exist; any other name means stable.
resolve_release_channel() {
    local want="" from="" prev="" arg
    for arg in "$@"; do
        case "$prev" in --channel) want="$arg" ;; esac
        case "$arg" in --channel=*) want="${arg#--channel=}" ;; esac
        prev="$arg"
    done
    [ -z "$want" ] || from=arg
    if [ -z "$want" ] && [ -n "${BHM_CHANNEL:-}" ]; then want="$BHM_CHANNEL"; from=env; fi
    if [ -z "$want" ]; then want="$(config_release_channel)"; [ -z "$want" ] || from=config; fi
    if [ -z "$want" ]; then want="$RELEASE_DEFAULT_CHANNEL"; from=default; fi
    want="$(printf '%s' "$want" | tr '[:upper:]' '[:lower:]')"
    case "$want" in
        stable | beta) ;;
        *)
            echo "unknown release channel '$want', using stable" >&2
            want=stable
            ;;
    esac
    RELEASE_CHANNEL="$want"
    RELEASE_CHANNEL_FROM="$from"
}
resolve_release_channel ${1+"$@"}

# save_release_channel: write `release_channel:` into config.yaml, for the
# manager (update check, Update button) and update.sh, when the person chose
# it (--channel) or this installer was staged for beta. A channel that came
# from env (an update run) or config.yaml is left as saved.
save_release_channel() {
    case "$RELEASE_CHANNEL_FROM" in
        arg) ;;
        default) [ "$RELEASE_CHANNEL" != stable ] || return 0 ;;
        *) return 0 ;;
    esac
    local cfg="$INSTALL_DIR/config.yaml"
    if [ -f "$cfg" ]; then
        grep -v '^release_channel:' "$cfg" > "$cfg.channel-tmp" || true
    else
        : > "$cfg.channel-tmp"
    fi
    printf 'release_channel: %s\n' "$RELEASE_CHANNEL" >> "$cfg.channel-tmp"
    mv "$cfg.channel-tmp" "$cfg"
    echo "release channel saved: $RELEASE_CHANNEL"
}

# write_release_verifier DIR: the verifier and the trusted key table,
# exactly as in src/release_verify.py and src/release_keys.py.
write_release_verifier() {
    cat > "$1/release_verify.py" <<'BHM_RELEASE_VERIFY_PY'
@@RELEASE_VERIFY_PY@@
BHM_RELEASE_VERIFY_PY
    cat > "$1/release_keys.py" <<'BHM_RELEASE_KEYS_PY'
@@RELEASE_KEYS_PY@@
BHM_RELEASE_KEYS_PY
}

# release_download URL OUT: curl, then wget (Termux sometimes has a curl
# that cannot link libcurl).
release_download() {
    if command -v curl >/dev/null 2>&1 && curl -fsSL "$1" -o "$2" 2>/dev/null; then
        return 0
    fi
    command -v wget >/dev/null 2>&1 && wget -q "$1" -O "$2"
}

# fetch_verified NAME DIR: DIR/NAME of the current release, only after it
# passed the verifier. Uses RELEASE_VERIFY (the verifier command, an array)
# and RELEASE_FLOOR (installed version, or empty: an older release is
# refused, the same one may be reinstalled). BHM_MIN_SEQUENCE, set by the
# manager when it starts an update, is the last manifest sequence it
# accepted: an older signed manifest is refused too, and only a manifest
# signed as a rollback with a sequence above it may be an older version.
# BHM_EXPECT_MANIFEST_SHA256, also set by the manager, pins the exact
# manifest it verified: any other manifest bytes are refused before a file
# is downloaded. Unset (a manual run) = no pin.
# Non-zero = nothing to use.
fetch_verified() {
    local name="$1" dir="$2" version
    local floor=(--channel "$RELEASE_CHANNEL")
    if [ -n "${RELEASE_FLOOR:-}" ]; then
        floor+=(--not-older-than "$RELEASE_FLOOR")
    fi
    case "${BHM_MIN_SEQUENCE:-}" in
        '' | *[!0-9]*) ;;
        *) floor+=(--min-sequence "$BHM_MIN_SEQUENCE") ;;
    esac
    if [ -n "${BHM_EXPECT_MANIFEST_SHA256:-}" ]; then
        floor+=(--expect-sha256 "$BHM_EXPECT_MANIFEST_SHA256")
    fi
    if ! release_download "$RELEASE_BASE/$RELEASE_CHANNEL/manifest.json" "$dir/manifest.json" \
        || ! release_download "$RELEASE_BASE/$RELEASE_CHANNEL/manifest.json.sig" "$dir/manifest.json.sig"; then
        echo "release manifest could not be downloaded from $RELEASE_BASE" >&2
        return 1
    fi
    # ${floor[@]+...}: an empty array is "unbound" under set -u in bash 3.2
    # (kept although the channel makes it non-empty now).
    version="$("${RELEASE_VERIFY[@]}" --manifest "$dir/manifest.json" --sig "$dir/manifest.json.sig" \
        ${floor[@]+"${floor[@]}"})" || return 1
    if ! release_download "$RELEASE_BASE/releases/$version/$name" "$dir/$name"; then
        echo "$name of release $version could not be downloaded" >&2
        return 1
    fi
    if ! "${RELEASE_VERIFY[@]}" --manifest "$dir/manifest.json" --sig "$dir/manifest.json.sig" \
        ${floor[@]+"${floor[@]}"} --file "$dir/$name" --name "$name" >/dev/null; then
        rm -f "$dir/$name"
        return 1
    fi
}

# write_update_helper FILE INSTALLER SHEBANG PATH_PREFIX: the update.sh of a
# script install. It verifies INSTALLER with the INSTALLED verifier
# (src/release_verify.py + src/release_keys.py of this install) before it
# runs it, the same way the installer verified this release.
write_update_helper() {
    {
        printf '%s\n' "$3"
        printf '%s\n' "# Update barhandler-manager to the current release: download the"
        printf '%s\n' "# installer, verify it against the signed manifest with the verifier of"
        printf '%s\n' "# this install, and only then run it with --force (config.yaml,"
        printf '%s\n' "# printers.json, terminals.json are kept). Generated by the installer."
        # The dashboard's Update button starts this with a service-context
        # PATH (no Homebrew / Termux prefix): put the prefix back.
        printf 'export PATH=%q:"$PATH"\n' "$4"
        printf 'INSTALL_DIR=%q\n' "$INSTALL_DIR"
        printf 'INSTALLER=%q\n' "$2"
        printf 'RELEASE_DEFAULT_CHANNEL=%q\n' "$RELEASE_CHANNEL"
        printf 'RELEASE_BASE="${BHM_DOWNLOADS_BASE:-%s}"\n' "$RELEASE_DEFAULT_BASE"
        declare -f release_download fetch_verified config_release_channel resolve_release_channel
        cat <<'BHM_UPDATE_BODY'
RELEASE_VERIFY=("$INSTALL_DIR/.venv/bin/python" -I "$INSTALL_DIR/src/release_verify.py")
# The manager passes the channel of the manifest it decided on in
# BHM_CHANNEL; a manual run reads config.yaml, then the channel this helper
# was written for.
resolve_release_channel
RELEASE_FLOOR="$(tr -d '[:space:]' < "$INSTALL_DIR/VERSION" 2>/dev/null || true)"
# Temp folder: the first of TMPDIR, Termux's $PREFIX/tmp (Termux has no /tmp
# and the service context may have no TMPDIR), /tmp and the app folder where
# a folder can actually be created (one that exists but is not writable is
# skipped).
TMP=""
for TMP_ROOT in "${TMPDIR:-}" "${PREFIX:+$PREFIX/tmp}" /tmp "$INSTALL_DIR"; do
    [ -n "$TMP_ROOT" ] && [ -d "$TMP_ROOT" ] || continue
    TMP="$(mktemp -d "$TMP_ROOT/bhm-update.XXXXXX" 2>/dev/null)" && break
    TMP=""
done
if [ -z "$TMP" ]; then
    echo "✗ update: no writable temp folder — nothing changed" >&2
    exit 1
fi
trap 'rm -rf "$TMP"' EXIT
if ! fetch_verified "$INSTALLER" "$TMP"; then
    echo "✗ update: no verified installer (reason above) — nothing changed" >&2
    exit 1
fi
BHM_CHANNEL="$RELEASE_CHANNEL" bash "$TMP/$INSTALLER" --force
BHM_UPDATE_BODY
    } > "$1"
    chmod +x "$1"
}
