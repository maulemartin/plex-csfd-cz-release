#!/bin/bash
set -euo pipefail

[[ $(id -u) -eq 0 ]] || { echo 'Run this installer as root.' >&2; exit 1; }
bundle=${1:?Usage: install.sh /path/to/automation-bundle}
bundle=$(realpath -- "$bundle")
app_dir=/usr/local/lib/plex-csfd-cz
state_dir=/var/lib/plex-csfd-cz
systemd_dir=/etc/systemd/system
marker=managed-by-plex-csfd-cz
units=(plex-csfd-cz@.service plex-csfd-cz-watch.timer plex-csfd-cz-evening.timer plex-csfd-cz-weekly.timer)
[[ -f "$bundle/plex_auto.py" && ! -L "$bundle/plex_auto.py" ]] || {
    echo 'The bundle must include plex_auto.py.' >&2; exit 1;
}
for entry in run-automation "${units[@]}"; do
    [[ -f "$bundle/deploy/$entry" && ! -L "$bundle/deploy/$entry" ]] || {
        echo "Missing deployment asset: $entry" >&2; exit 1;
    }
done

for command in python3 flock timeout systemd-analyze systemctl; do
    command -v "$command" >/dev/null || { echo "Missing dependency: $command" >&2; exit 1; }
done
systemd-analyze calendar '*-*-* *:05/10:00 Europe/Prague' >/dev/null
systemd-analyze calendar '*-*-* 21:00:00 Europe/Prague' >/dev/null
systemd-analyze calendar 'Sun *-*-* 22:00:00 Europe/Prague' >/dev/null

for target in "$app_dir" "$state_dir"; do
    if [[ -L "$target" || ( -e "$target" && ! -d "$target" ) ]]; then
        echo "Unexpected existing path: $target" >&2; exit 1;
    fi
done
if [[ -d "$app_dir" && ! -f "$app_dir/$marker" && -n $(find "$app_dir" -mindepth 1 -maxdepth 1 -print -quit) ]]; then
    echo "Unexpected files already exist under $app_dir." >&2; exit 1
fi
for unit in "${units[@]}"; do
    destination="$systemd_dir/$unit"
    if [[ -L "$destination" || ( -e "$destination" && ! -f "$destination" ) ]]; then
        echo "Unexpected systemd unit path: $destination" >&2; exit 1
    fi
    if [[ -f "$destination" ]]; then
        snapshot="$app_dir/installed-units/$unit"
        if [[ ! -f "$app_dir/$marker" ]] ||
           { ! cmp -s -- "$destination" "$snapshot" && ! cmp -s -- "$destination" "$bundle/deploy/$unit"; }; then
            echo "Unmanaged or locally edited systemd unit: $destination" >&2; exit 1
        fi
    fi
done

install -d -o root -g root -m 0755 "$app_dir" "$app_dir/installed-units"
install -d -o root -g root -m 0700 "$state_dir"
umask 077
exec 9>"$state_dir/run.lock"
flock -w 30 9 || { echo 'A metadata run is active. Retry installation after it ends.' >&2; exit 1; }
touch -- "$app_dir/$marker"

copy_atomically() {
    local source=$1 destination=$2 permissions=$3 temp
    temp=$(mktemp -- "${destination}.new.XXXXXXXX")
    if ! install -o root -g root -m "$permissions" -- "$source" "$temp" ||
       ! mv -fT -- "$temp" "$destination"; then
        rm -f -- "$temp"
        return 1
    fi
}

shopt -s nullglob
for source in "$bundle"/*; do
    [[ -f "$source" && ! -L "$source" ]] || continue
    name=${source##*/}
    case "$name" in
        LICENSE|*.py|*.sh|*.md|*requirements*.txt|*requirements*.in|*.argosmodel|*.sha256)
            copy_atomically "$source" "$app_dir/$name" 0644 ;;
    esac
done
copy_atomically "$bundle/deploy/run-automation" "$app_dir/run-automation" 0755
if [[ -f "$bundle/deploy/refresh-index.py" && ! -L "$bundle/deploy/refresh-index.py" ]]; then
    copy_atomically "$bundle/deploy/refresh-index.py" "$app_dir/refresh-index.py" 0644
fi
if [[ -d "$bundle/score-badges" && ! -L "$bundle/score-badges" ]]; then
    sprite_dir="$app_dir/score-badges"
    if [[ -L "$sprite_dir" || ( -e "$sprite_dir" && ! -d "$sprite_dir" ) ]]; then
        echo 'Unexpected destination for the score badges.' >&2; exit 1
    fi
    sprites=()
    for ((value=0; value<=1000; value++)); do
        source="$bundle/score-badges/$value.png"
        if [[ ! -f "$source" || -L "$source" || -L "$sprite_dir/$value.png" ]]; then
            echo "Missing or unexpected score badge $value.png." >&2; exit 1
        fi
        sprites+=("$source")
    done
    install -d -o root -g root -m 0755 "$sprite_dir"
    install -C -o root -g root -m 0644 -t "$sprite_dir" -- "${sprites[@]}"
fi
for name in public-wikidata.csv seed-csfd.json seed.json; do
    if [[ -f "$bundle/$name" && ! -L "$bundle/$name" && ! -e "$state_dir/$name" && ! -L "$state_dir/$name" ]]; then
        copy_atomically "$bundle/$name" "$state_dir/$name" 0600
    fi
done
for unit in "${units[@]}"; do
    copy_atomically "$bundle/deploy/$unit" "$systemd_dir/$unit" 0644
    copy_atomically "$bundle/deploy/$unit" "$app_dir/installed-units/$unit" 0644
done
systemctl daemon-reload
printf 'Installed application in %s and timers in %s.\n' "$app_dir" "$systemd_dir"
