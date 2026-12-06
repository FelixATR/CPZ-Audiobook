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
REMOTE_DEB="$(ssh "$TARGET" 'mktemp /tmp/cz-audiobook.XXXXXX.deb')"
echo "Copying .deb to $TARGET:$REMOTE_DEB..."
scp "$DEB" "$TARGET:$REMOTE_DEB"
echo "Installing on CardputerZero..."
ssh -t "$TARGET" "trap 'rm -f \"$REMOTE_DEB\"' EXIT; sudo apt-get install -y --reinstall \"$REMOTE_DEB\""
echo "Done! 'Audiobook' v$VERSION is updated on your CardputerZero."
