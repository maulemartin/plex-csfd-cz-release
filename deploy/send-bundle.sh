#!/bin/bash
set -euo pipefail

bundle=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
host=${1:-}
if [[ ! "$host" =~ ^[[:alnum:]][[:alnum:].@_-]*$ ]] || [[ "$#" -gt 1 ]]; then
    echo 'Usage: send-bundle.sh SSH_HOST' >&2
    exit 2
fi
cd -- "$bundle"
[[ -f plex_auto.py && ! -L plex_auto.py ]] || { echo 'Missing plex_auto.py.' >&2; exit 1; }

# Only checked bundle files are sent. In particular diagnostics and virtual environments stay local.
files=(deploy)
if [[ -d score-badges && ! -L score-badges ]]; then
    for ((value=0; value<=1000; value++)); do
        badge="score-badges/$value.png"
        if [[ ! -f "$badge" || -L "$badge" ]]; then
            echo "Missing verified badge $badge." >&2; exit 1
        fi
        files+=("$badge")
    done
fi
shopt -s nullglob
for source in *; do
    [[ -f "$source" && ! -L "$source" ]] || continue
    case "$source" in
        LICENSE|*.py|*.sh|*.md|*requirements*.txt|*requirements*.in|*.argosmodel|*.sha256|public-wikidata.csv|seed-csfd.json|seed.json)
            files+=("$source") ;;
    esac
done
read -r -d '' remote <<'REMOTE' || :
set -euo pipefail
umask 077
stage=$(mktemp -d /var/tmp/plex-csfd-cz.XXXXXXXX)
cleanup() { rm -rf -- "$stage"; }
trap cleanup EXIT
tar --extract --gzip --directory "$stage" --no-same-owner --no-same-permissions
/bin/bash "$stage/deploy/install.sh" "$stage"
REMOTE
if [[ "$remote" == *"'"* ]]; then
    echo 'Unexpected quote in remote installer.' >&2
    exit 1
fi
COPYFILE_DISABLE=1 /usr/bin/tar -czf - -- "${files[@]}" |
    /usr/bin/ssh -T -o BatchMode=yes -o ConnectTimeout=8 -- "$host" "sudo -n /bin/bash -c '$remote'"
