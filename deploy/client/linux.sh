#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/../.."
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
app="$work/HomeArcade.AppDir"
mkdir -p "$app" dist/clients
python -m PyInstaller --noconfirm --clean --onedir --name HomeArcade \
  --distpath "$app/usr" --specpath "$work" --workpath "$work/build" \
  --collect-data homearcade --copy-metadata homearcade --exclude-module tkinter deploy/client/entry.py
cp deploy/client/homearcade.desktop homearcade/static/homearcade.png "$app/"
ln -s homearcade.png "$app/.DirIcon"
cat > "$app/AppRun" <<'RUN'
#!/bin/sh
exec "$(dirname "$(readlink -f "$0")")/usr/HomeArcade/HomeArcade" "$@"
RUN
chmod +x "$app/AppRun"
curl -fsSL https://github.com/AppImage/type2-runtime/releases/download/20251108/runtime-x86_64 -o "$work/runtime"
echo "2fca8b443c92510f1483a883f60061ad09b46b978b2631c807cd873a47ec260d  $work/runtime" | sha256sum -c -
mksquashfs "$app" "$work/root.sqfs" -comp zstd -noappend -all-root -no-progress
cat "$work/runtime" "$work/root.sqfs" > "$work/HomeArcade.AppImage"
chmod +x "$work/HomeArcade.AppImage"
mv "$work/HomeArcade.AppImage" dist/clients/HomeArcade.AppImage
