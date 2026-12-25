#!/bin/bash
set -euo pipefail

usage() {
  printf 'Použití: %s /absolutní/cílový/adresář [archiv-modelu] [adresář-kol]\n' "$0" >&2
  exit 2
}

[[ $# -ge 1 && $# -le 3 && $1 == /* && $1 != / ]] || usage
source_file=$(readlink -f -- "$0")
source_dir=$(dirname -- "$source_file")
target=${1%/}
local_archive=${2:-}
wheel_dir=${3:-}

python3 - <<'PY'
import platform
import sys
if not (sys.platform == 'linux' and platform.machine() == 'aarch64' and sys.version_info[:2] == (3, 13)):
    raise SystemExit('Soubor s uzamčenými balíčky vyžaduje Linux ARM64 a Python 3.13.')
PY

if [[ -x "$target/venv/bin/python" && -r "$target/translator.py" ]]; then
  "$target/venv/bin/python" -I "$target/translator.py" --self-test
  printf 'Překladač je již připraven v %s\n' "$target"
  exit 0
fi
if [[ -e "$target" || -L "$target" ]]; then
  printf 'Cílový adresář %s existuje a nebyl potvrzen jako funkční instalace.\n' "$target" >&2
  exit 1
fi

umask 022
work=$(mktemp -d "$(dirname -- "$target")/.translator-staging.XXXXXXXX")
trap 'rm -rf -- "$work"' EXIT
cp -- "$source_dir/translator.py" "$work/translator.py"
if [[ -z "$local_archive" ]]; then
  local_archive=$work/model.argosmodel
  curl -q --fail --silent --show-error --location --max-redirs 3 \
    --proto '=https' --proto-redir '=https' --max-time 180 --max-filesize 75000000 \
    --output "$local_archive" 'https://argos-net.com/v1/translate-en_cs-1_9_6.argosmodel'
fi
python3 -I "$source_dir/translator_unpack.py" "$local_archive" "$work/model-en-cs"

python3 -m venv "$work/venv"
pip_source=(--index-url https://pypi.org/simple)
if [[ -n "$wheel_dir" ]]; then
  [[ -d "$wheel_dir" ]] || usage
  pip_source=(--no-index --find-links "$wheel_dir")
fi
"$work/venv/bin/python" -I -m pip --isolated --disable-pip-version-check --no-cache-dir install \
  --require-hashes --only-binary=:all: "${pip_source[@]}" \
  --requirement "$source_dir/translator-requirements.arm64.txt"
"$work/venv/bin/python" -I -m pip check
"$work/venv/bin/python" -I "$work/translator.py" --self-test
if [[ $local_archive == "$work/model.argosmodel" ]]; then
  rm -- "$work/model.argosmodel"
fi
# Only Python invoked via its absolute path is used. Scripts with transient
# staging paths in their shebang are deliberately kept out of the service.
chmod 0755 "$work"
mv -T --no-clobber -- "$work" "$target"
if [[ -d "$work" || ! -x "$target/venv/bin/python" ]]; then
  printf 'Instalaci se nepodařilo přesunout, cílový adresář se mohl změnit.\n' >&2
  exit 1
fi
"$target/venv/bin/python" -I "$target/translator.py" --self-test
printf 'Překladač je připraven v %s\n' "$target"
