#!/bin/bash
set -euo pipefail

deploy_dir=$(CDPATH= cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
exec /usr/bin/python3 -E -s -B "$deploy_dir/release.py" "$@"
