#!/usr/bin/env bash
set -euo pipefail

if [ $# -lt 1 ]; then
    echo "Usage: $0 <user@cardputerzero-ip>"
    echo "Example: $0 pi@192.168.1.42"
    exit 1
fi

TARGET="$1"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
VERSION="$(awk -F': ' '/^Version:/ {print $2}' "$ROOT/packaging/control")"
DEB="$ROOT/dist/cz-audiobook_${VERSION}_arm64.deb"

bash "$ROOT/packaging/build_deb.sh"
echo "Copying .deb to $TARGET..."
scp "$DEB" "$TARGET:/tmp/cz-audiobook.deb"
echo "Installing on CardputerZero..."
ssh -t "$TARGET" "sudo apt-get install -y --reinstall /tmp/cz-audiobook.deb && rm -f /tmp/cz-audiobook.deb"
echo "Done! 'Audiobook' v$VERSION is updated on your CardputerZero."
