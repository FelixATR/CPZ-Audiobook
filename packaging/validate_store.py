#!/usr/bin/env python3
"""Validate app-builder.json and built .deb against CardputerZero AppStore rules."""

from __future__ import annotations

import io
import json
import re
import struct
import subprocess
import sys
import tarfile
from pathlib import Path

CATEGORIES = {
    "System Tools", "Development", "Hardware & IoT", "Security",
    "Radio & Comms", "AI", "Creative & Office", "Media", "Games",
    "Emulators", "Education", "Lifestyle", "Other",
}
PERMISSION_KEYS = {
    "camera", "microphone", "imu", "network",
    "additional_hardware", "background_service", "external_display",
}
PNG_SIG = b"\x89PNG\r\n\x1a\n"
UDEV_EXEC_RE = re.compile(r"(?:^|[\s,])(?:RUN|PROGRAM|IMPORT\{program\})(?!\w)")


def png_dims(path: Path) -> tuple[int, int] | None:
    try:
        head = path.read_bytes()[:24]
    except OSError:
        return None
    if len(head) < 24 or head[:8] != PNG_SIG:
        return None
    return struct.unpack(">II", head[16:24])


def norm_pkg(s: str) -> str:
    return re.sub(r"[-_.]", "", s.lower())


def validate(root: Path, deb_path: Path) -> list[str]:
    errors: list[str] = []

    manifest_path = root / "app-builder.json"
    if not manifest_path.is_file():
        return ["Missing app-builder.json at repository root"]

    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    pkg = data.get("package_name", "")
    ver = data.get("version", "")
    app_name = data.get("app_name", "")
    store = data.get("store")

    if not re.match(r"^[a-z0-9][a-z0-9.+\-]+$", pkg):
        errors.append(f"Invalid package_name: {pkg!r}")
    if not app_name or not isinstance(app_name, str):
        errors.append("app_name is required")
    if not isinstance(store, dict):
        return errors + ["app-builder.json is missing required 'store' object"]

    summary = str(store.get("summary") or "").strip()
    if not summary or len(summary) > 80:
        errors.append(f"store.summary must be 1..80 chars (got {len(summary)})")

    cats = store.get("categories")
    if not isinstance(cats, list) or not (1 <= len(cats) <= 2) or any(c not in CATEGORIES for c in cats):
        errors.append(f"store.categories must have 1-2 valid categories, got {cats!r}")

    if not re.match(r"^[A-Za-z0-9]{4}$", str(store.get("share_code") or "")):
        errors.append(f"store.share_code must be 4 alphanumerics, got {store.get('share_code')!r}")

    if not str(store.get("license") or "").strip():
        errors.append("store.license is required")

    author = store.get("author")
    if not isinstance(author, dict) or not str(author.get("display_name") or "").strip():
        errors.append("store.author.display_name is required")

    perms = store.get("permissions")
    if not isinstance(perms, dict) or set(perms.keys()) != PERMISSION_KEYS or not all(isinstance(v, bool) for v in perms.values()):
        errors.append("store.permissions must contain exactly the 7 required boolean keys")

    icon_rel = str(store.get("icon") or "")
    icon_dims = png_dims(root / icon_rel) if icon_rel else None
    if icon_dims is None or icon_dims[0] != icon_dims[1] or not (128 <= icon_dims[0] <= 512):
        errors.append(f"store.icon must be a 128-512px square PNG, got {icon_rel!r} ({icon_dims})")

    shots = store.get("screenshots")
    if not isinstance(shots, list) or not (1 <= len(shots) <= 6):
        errors.append("store.screenshots must have 1-6 entries")
    else:
        for s in shots:
            dims = png_dims(root / str(s))
            if dims != (320, 170):
                errors.append(f"Screenshot {s!r} must be 320x170 PNG, got {dims}")

    if not deb_path.is_file():
        return errors + [f"Built .deb not found: {deb_path}"]

    def deb_field(name: str) -> str:
        return subprocess.run(
            ["dpkg-deb", "-f", str(deb_path), name],
            capture_output=True, text=True, check=True,
        ).stdout.strip()

    deb_pkg = deb_field("Package")
    deb_ver = deb_field("Version")
    deb_arch = deb_field("Architecture")
    if deb_pkg != pkg:
        errors.append(f"app-builder.json package_name ({pkg}) != .deb Package ({deb_pkg})")
    if ver and deb_ver != ver:
        errors.append(f"app-builder.json version ({ver}) != .deb Version ({deb_ver})")
    if deb_arch not in ("arm64", "all"):
        errors.append(f".deb Architecture must be arm64 or all, got {deb_arch!r}")

    tar_bytes = subprocess.run(
        ["dpkg-deb", "--fsys-tarfile", str(deb_path)],
        capture_output=True, check=True,
    ).stdout
    has_desktop = False
    pkg_norm = norm_pkg(deb_pkg)
    with tarfile.open(fileobj=io.BytesIO(tar_bytes)) as tf:
        for m in tf.getmembers():
            if m.isdir():
                continue
            p = re.sub(r"^\./", "", m.name).rstrip("/")
            if m.mode & 0o6000:
                errors.append(f"Disallowed setuid/setgid bit on {p}")
            if m.isdev():
                errors.append(f"Disallowed device file: {p}")
            if re.match(r"^usr/share/APPLaunch/applications/.*\.desktop$", p):
                has_desktop = True
            if p.startswith(("usr/share/APPLaunch/", "usr/share/doc/")):
                continue
            if p.startswith("usr/lib/tmpfiles.d/") and p.endswith(".conf"):
                stem = Path(p).stem
                if norm_pkg(stem).startswith(pkg_norm):
                    continue
            if p.startswith("usr/lib/udev/rules.d/") and p.endswith(".rules"):
                stem = re.sub(r"^\d+-|\.rules$", "", Path(p).name)
                if not norm_pkg(stem).startswith(pkg_norm):
                    errors.append(f"udev rule filename unrelated to package: {p}")
                elif m.isfile():
                    text = tf.extractfile(m).read().decode("utf-8", "replace")
                    if any(UDEV_EXEC_RE.search(line) for line in text.splitlines() if line.strip() and not line.strip().startswith("#")):
                        errors.append(f"udev rule uses disallowed RUN/PROGRAM/IMPORT{{program}}: {p}")
                continue
            errors.append(f"Unexpected or disallowed install path in .deb: {p}")

    if not has_desktop:
        errors.append(".deb is missing usr/share/APPLaunch/applications/*.desktop")

    return errors


def main() -> int:
    root = Path(__file__).resolve().parent.parent
    debs = sorted((root / "dist").glob("cz-audiobook_*_arm64.deb"))
    deb_path = Path(sys.argv[1]) if len(sys.argv) > 1 else (debs[-1] if debs else root / "dist/missing.deb")
    errors = validate(root, deb_path)
    if errors:
        for err in errors:
            print(f"ERROR: {err}", file=sys.stderr)
        return 1
    print(f"OK: app-builder.json and {deb_path.name} pass CardputerZero AppStore checks")
    return 0


if __name__ == "__main__":
    sys.exit(main())
