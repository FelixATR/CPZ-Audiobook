#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
DIST="$ROOT/dist"
STAGE="$DIST/stage-cz-audiobook"
VERSION="$(awk -F': ' '/^Version:/ {print $2}' "$ROOT/packaging/control")"
DEB_OUT="$DIST/cz-audiobook_${VERSION}_arm64.deb"

rm -rf "$STAGE"
mkdir -p "$STAGE/DEBIAN"
mkdir -p "$STAGE/usr/share/APPLaunch/applications"
mkdir -p "$STAGE/usr/share/APPLaunch/bin"
mkdir -p "$STAGE/usr/share/APPLaunch/share/images"
mkdir -p "$STAGE/usr/share/APPLaunch/apps/cz-audiobook/cz_audiobook"

# Generate icon if not already present
if [ ! -f "$ROOT/assets/cz-audiobook.png" ]; then
    python3 "$ROOT/packaging/generate_icon.py" "$ROOT/assets/cz-audiobook.png"
fi

# Package metadata + postinst (also grant video group write access to backlight for battery sleep)
cp "$ROOT/packaging/control" "$STAGE/DEBIAN/control"
mkdir -p "$STAGE/etc/udev/rules.d"
cat > "$STAGE/etc/udev/rules.d/99-cz-audiobook-backlight.rules" <<'EOF'
ACTION=="add", SUBSYSTEM=="backlight", RUN+="/bin/chgrp video /sys/class/backlight/%k/brightness /sys/class/backlight/%k/bl_power", RUN+="/bin/chmod g+w /sys/class/backlight/%k/brightness /sys/class/backlight/%k/bl_power"
EOF
cat > "$STAGE/DEBIAN/postinst" <<'EOF'
#!/bin/sh
set -e
for bl in /sys/class/backlight/*; do
    [ -d "$bl" ] || continue
    chgrp video "$bl/brightness" 2>/dev/null || true
    chmod g+w "$bl/brightness" 2>/dev/null || true
    [ -e "$bl/bl_power" ] && chgrp video "$bl/bl_power" 2>/dev/null && chmod g+w "$bl/bl_power" 2>/dev/null || true
done
if command -v udevadm >/dev/null 2>&1; then
    udevadm control --reload-rules >/dev/null 2>&1 || true
fi
if command -v systemctl >/dev/null 2>&1; then
    systemctl restart APPLaunch.service >/dev/null 2>&1 || true
fi
EOF
chmod 0755 "$STAGE/DEBIAN/postinst"

# APPLaunch entry, wrapper, and icon
cp "$ROOT/packaging/cz-audiobook.desktop" "$STAGE/usr/share/APPLaunch/applications/cz-audiobook.desktop"
cp "$ROOT/packaging/run-cz-audiobook" "$STAGE/usr/share/APPLaunch/bin/run-cz-audiobook"
chmod 0755 "$STAGE/usr/share/APPLaunch/bin/run-cz-audiobook"
cp "$ROOT/assets/cz-audiobook.png" "$STAGE/usr/share/APPLaunch/share/images/cz-audiobook.png"

# Application Python files (no tests, no __pycache__)
cp "$ROOT/run.py" "$STAGE/usr/share/APPLaunch/apps/cz-audiobook/run.py"
chmod 0755 "$STAGE/usr/share/APPLaunch/apps/cz-audiobook/run.py"
cp "$ROOT/cz_audiobook/"*.py "$STAGE/usr/share/APPLaunch/apps/cz-audiobook/cz_audiobook/"

dpkg-deb --root-owner-group -b "$STAGE" "$DEB_OUT"
echo "Built package: $DEB_OUT"
