#!/bin/bash
set -euo pipefail

mode=--check
if [[ ${1:-} == --apply || ${1:-} == --check ]]; then
    mode=$1
    shift
fi
if [[ $# != 2 ]] || [[ ! $1 =~ ^([a-zA-Z0-9_][a-zA-Z0-9_.-]*@)?[a-zA-Z0-9][a-zA-Z0-9_.-]*$ ]]; then
    echo 'Usage: send-bundle.sh [--check|--apply] SSH_HOST VERSION' >&2
    exit 2
fi
host=$1
version=$2
bundle=$(CDPATH= cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)
umask 077
stage=$(mktemp -d)
trap 'rm -rf -- "$stage"' EXIT

# Create and validate the entire archive before establishing an SSH connection.
python3 -E -s -B "$bundle/deploy/bundle.py" "$bundle" "$version" "$stage/bundle.tar.gz"

read -r -d '' remote <<'REMOTE' || :
set -eu
umask 077
stage=$(mktemp -d /var/tmp/plex-csfd-cz.XXXXXXXX)
cleanup() { rm -rf -- "$stage"; }
trap cleanup EXIT
tar --extract --gzip --directory "$stage" --no-same-owner --no-same-permissions
sudo -n /bin/bash "$stage/deploy/install.sh" "$1" --bundle "$stage"
REMOTE
if [[ "$remote" == *"'"* ]]; then
    echo 'Unexpected quote in remote installer.' >&2
    exit 1
fi
# The remote archive is extracted by the SSH user. Only the installer uses sudo.
/usr/bin/ssh -T -o BatchMode=yes -o ConnectTimeout=8 -o StrictHostKeyChecking=yes -- \
    "$host" "/bin/bash -c '$remote' bash $mode" < "$stage/bundle.tar.gz"
