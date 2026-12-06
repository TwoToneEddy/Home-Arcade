#!/usr/bin/env bash
# Assemble the official embedded CPython runtime and Windows wheels into a per-user installer.
set -euo pipefail
cd "$(dirname "$0")/../.."
root=$PWD
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
mkdir -p "$work/runtime" dist/clients
curl -fsSL https://www.python.org/ftp/python/3.13.12/python-3.13.12-embed-amd64.zip -o "$work/python.zip"
echo "76f238f606250c87c6beac75dccd35ee99070a13490555936abb6cb64ecce3d0  $work/python.zip" | sha256sum -c -
unzip -q "$work/python.zip" -d "$work/runtime"
python -m pip wheel --no-deps --wheel-dir "$work" .
wheel=("$work"/homearcade-*.whl)
python -m pip install --disable-pip-version-check --only-binary=:all: --no-compile \
  --platform win_amd64 --python-version 3.13 --implementation cp \
  --target "$work/runtime/packages" "${wheel[0]}[desktop]"
# ._pth intentionally isolates this runtime from any user-installed Python.
echo packages >> "$work/runtime/python313._pth"
makensis -V2 "-DRUNTIME=$work/runtime" "-DICON=$root/deploy/client/homearcade.ico" \
  "-DOUT=$root/dist/clients/HomeArcade-Setup.exe" deploy/client/windows.nsi
