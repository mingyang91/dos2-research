#!/bin/sh
set -eu
umask 077
root="$HOME/Library/Application Support/DOS2VolumeFix"
log="$root/last-launch.log"
: > "$log"
if [ "$#" -eq 0 ]; then
    printf '%s\n' 'DOS2_VOLUME_FIX_LAUNCH_ERROR: Steam did not provide its game command.' >> "$log"
    exit 64
fi
case "$1" in
    */"Divinity - Original Sin 2.app")
        application="$1"
        shift
        set -- "$application/Contents/MacOS/Divinity - Original Sin 2" "$@"
        ;;
    *)
        printf 'DOS2_VOLUME_FIX_LAUNCH_ERROR: unexpected application: %s\n' "$1" >> "$log"
        exit 64
        ;;
esac
if [ ! -x "$1" ]; then
    printf '%s\n' 'DOS2_VOLUME_FIX_LAUNCH_ERROR: the DOS2 executable is unavailable.' >> "$log"
    exit 66
fi
if [ ! -r "$root/VolumeFix.dylib" ] || [ ! -r "$root/VolumeFix.metal" ] ||
   [ ! -r "$root/TrackpadScrollFix.dylib" ]; then
    printf '%s\n' 'DOS2_VOLUME_FIX_LAUNCH_ERROR: the fixed shader or runtime library is missing.' >> "$log"
    exit 66
fi
printf 'DOS2_VOLUME_FIX_LAUNCH executable=%s mode=bounded\n' "$1" >> "$log"
reader="$HOME/Documents/DOS2-Research/native-bridge-research"
if [ -x "$reader/.venv-web/bin/python" ] && [ -r "$reader/live/steam_launch.py" ]; then
    if [ -r "$root/AutoSaveTimer.dylib" ]; then
        exec /usr/bin/env -u DYLD_INSERT_LIBRARIES \
            DOS2_STEAM_INHERITED_LIBRARIES="${DYLD_INSERT_LIBRARIES-}" \
            MTL_DEBUG_LAYER=0 MTL_SHADER_VALIDATION=0 \
            "$reader/.venv-web/bin/python" -B "$reader/live/steam_launch.py" \
            --library "$root/VolumeFix.dylib" --library "$root/TrackpadScrollFix.dylib" \
            --library "$root/AutoSaveTimer.dylib" \
            -- "$@" >> "$log" 2>&1
    fi
    exec /usr/bin/env -u DYLD_INSERT_LIBRARIES \
        DOS2_STEAM_INHERITED_LIBRARIES="${DYLD_INSERT_LIBRARIES-}" \
        MTL_DEBUG_LAYER=0 MTL_SHADER_VALIDATION=0 \
        "$reader/.venv-web/bin/python" -B "$reader/live/steam_launch.py" \
        --library "$root/VolumeFix.dylib" --library "$root/TrackpadScrollFix.dylib" \
        -- "$@" >> "$log" 2>&1
fi
printf '%s\n' 'DOS2_READER_SKIPPED: reader entry is unavailable; starting with original fixes only.' >> "$log"
exec /usr/bin/env DYLD_INSERT_LIBRARIES="$root/VolumeFix.dylib:$root/TrackpadScrollFix.dylib" \
    MTL_DEBUG_LAYER=0 MTL_SHADER_VALIDATION=0 "$@" >> "$log" 2>&1
