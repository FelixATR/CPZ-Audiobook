"""Lightweight audiobook library scanner for microSD and USB flash drives.

Features:
- Discovers both single-file audiobooks (.m4b, .m4a, .mp3, .opus, .ogg, .flac)
  and multi-file folder books (each file = 1 chapter, naturally sorted).
- Extracts embedded chapter metadata from .m4b/.m4a/.opus via ffprobe if available
  (cached lazily in memory; mpv also reads embedded chapters on load if ffprobe is absent).
- Generates a stable content fingerprint (`book_id`) independent of USB mount paths,
  so unplugging/replugging a flash drive always restores your exact chapter & position.
- USB flash drive detection & safe unmount/eject helpers.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from .config import (
    AUDIO_EXTS,
    SINGLE_FILE_CHAPTER_EXTS,
    USB_MOUNT_ROOTS,
    get_default_sd_dirs,
)

_NAT_RE = re.compile(r"(\d+)")


def natural_sort_key(text: str) -> list[int | str]:
    """Sort 'Chapter 2' before 'Chapter 10'."""
    return [int(part) if part.isdigit() else part.lower() for part in _NAT_RE.split(text)]


@dataclass
class Chapter:
    index: int
    title: str
    path: Path
    start_sec: float = 0.0   # Non-zero for embedded chapters in a single file
    end_sec: float = 0.0     # 0.0 if unknown
    embedded: bool = False   # True if chapter inside a single container (.m4b)

    @property
    def duration(self) -> float:
        if self.end_sec > self.start_sec:
            return self.end_sec - self.start_sec
        return 0.0


@dataclass
class Audiobook:
    book_id: str
    title: str
    root_path: Path          # Single audio file or book directory
    source: str              # "sd" or "usb"
    source_label: str        # e.g., "SD" or USB volume name
    is_single_file: bool
    files: list[Path] = field(default_factory=list)
    chapters: list[Chapter] = field(default_factory=list)
    chapters_loaded: bool = False
    total_duration: float = 0.0

    def ensure_chapters(self) -> list[Chapter]:
        """Populate chapters lazily (fast for folders, ffprobe-backed for single files)."""
        if self.chapters_loaded:
            return self.chapters
        if not self.is_single_file:
            self.chapters = [
                Chapter(
                    index=i,
                    title=_clean_chapter_name(f.stem, i),
                    path=f,
                    start_sec=0.0,
                    end_sec=0.0,
                    embedded=False,
                )
                for i, f in enumerate(self.files)
            ]
            self.chapters_loaded = True
            return self.chapters

        # Single file (.m4b / .m4a / .mp3 / .opus)
        probed, total_dur = _probe_single_file_chapters(self.root_path)
        if probed:
            self.chapters = probed
            self.total_duration = total_dur
        else:
            self.chapters = [
                Chapter(
                    index=0,
                    title=self.title,
                    path=self.root_path,
                    start_sec=0.0,
                    end_sec=total_dur,
                    embedded=True,
                )
            ]
            self.total_duration = total_dur
        self.chapters_loaded = True
        return self.chapters


@dataclass
class UsbDrive:
    device: str         # e.g., /dev/sda1
    mount_point: Path   # e.g., /media/pi/AUDIOBOOKS
    label: str
    fstype: str = ""
    book_count: int = 0


def _clean_title(name: str) -> str:
    cleaned = name.replace("_", " ").strip()
    return re.sub(r"\s+", " ", cleaned) or "Untitled"


def _clean_chapter_name(stem: str, index: int) -> str:
    cleaned = _clean_title(stem)
    return cleaned if cleaned else f"Chapter {index + 1}"


def compute_book_fingerprint(title: str, files: list[Path]) -> str:
    """Stable ID across USB remounts using filenames, sizes, and small head/tail samples.

    Reads at most 4 KB per book (fast even on slow USB flash drives).
    """
    h = hashlib.blake2b(digest_size=8)
    h.update(title.lower().encode("utf-8", errors="ignore"))
    h.update(str(len(files)).encode("ascii"))
    for f in files[:32]:
        try:
            st = f.stat()
            h.update(f.name.lower().encode("utf-8", errors="ignore"))
            h.update(str(st.st_size).encode("ascii"))
        except OSError:
            continue
    # Sample first file head (2KB) and tail (2KB) to distinguish identically named editions
    if files:
        try:
            with open(files[0], "rb") as fh:
                h.update(fh.read(2048))
                fh.seek(0, os.SEEK_END)
                size = fh.tell()
                if size > 4096:
                    fh.seek(max(0, size - 2048))
                    h.update(fh.read(2048))
        except OSError:
            pass
    slug = re.sub(r"[^a-z0-9]+", "_", title.lower()).strip("_")[:24] or "book"
    return f"{slug}_{h.hexdigest()}"


def _parse_m4b_chpl_chapters(path: Path) -> list[Chapter]:
    """Tiny pure-Python reader for Nero 'chpl' chapter atoms inside .m4b/.m4a files.

    Avoids spawning ffprobe for standard M4B chapter lists (fast & near-zero RAM).
    """
    try:
        size = path.stat().st_size
        with open(path, "rb") as fh:
            return _walk_mp4_boxes(fh, 0, size, path)
    except OSError:
        return []


def _walk_mp4_boxes(fh, start: int, end: int, path: Path, depth: int = 0) -> list[Chapter]:
    import struct

    if depth > 8:
        return []
    containers = {b"moov", b"udta", b"meta"}
    pos = start
    while pos + 8 <= end:
        fh.seek(pos)
        hdr = fh.read(8)
        if len(hdr) < 8:
            break
        box_size, box_type = struct.unpack(">I4s", hdr)
        hdr_len = 8
        if box_size == 1:
            ext = fh.read(8)
            if len(ext) < 8:
                break
            box_size = struct.unpack(">Q", ext)[0]
            hdr_len = 16
        elif box_size == 0:
            box_size = end - pos
        if box_size < hdr_len or pos + box_size > end:
            break

        payload_start = pos + hdr_len
        payload_end = pos + box_size
        if box_type == b"chpl":
            return _decode_chpl_atom(fh, payload_start, payload_end, path)
        if box_type in containers:
            inner_start = payload_start + (4 if box_type == b"meta" else 0)
            found = _walk_mp4_boxes(fh, inner_start, payload_end, path, depth + 1)
            if found:
                return found
        pos = payload_end
    return []


def _decode_chpl_atom(fh, start: int, end: int, path: Path) -> list[Chapter]:
    import struct

    fh.seek(start)
    data = fh.read(min(262144, end - start))
    if len(data) < 9:
        return []
    version = data[0]
    offset = 4
    if version == 1:
        offset += 4  # reserved 4 bytes
        if offset >= len(data):
            return []
        count = data[offset]
        offset += 1
    else:
        if offset + 4 > len(data):
            return []
        count = struct.unpack_from(">I", data, offset)[0]
        offset += 4

    chapters: list[Chapter] = []
    for idx in range(count):
        if offset + 9 > len(data):
            break
        ts_100ns = struct.unpack_from(">Q", data, offset)[0]
        offset += 8
        title_len = data[offset]
        offset += 1
        if offset + title_len > len(data):
            break
        title_raw = data[offset : offset + title_len]
        offset += title_len
        title = title_raw.decode("utf-8", errors="replace").strip() or f"Chapter {idx + 1}"
        start_sec = ts_100ns / 10_000_000.0
        chapters.append(
            Chapter(
                index=idx,
                title=title,
                path=path,
                start_sec=max(0.0, start_sec),
                end_sec=0.0,
                embedded=True,
            )
        )
    for i in range(len(chapters) - 1):
        chapters[i].end_sec = chapters[i + 1].start_sec
    return chapters


def _probe_single_file_chapters(path: Path) -> tuple[list[Chapter], float]:
    """Read embedded .m4b/.m4a/.opus chapters via ffprobe or pure-Python MP4 chpl parser."""
    if shutil.which("ffprobe"):
        try:
            proc = subprocess.run(
                [
                    "ffprobe",
                    "-v", "error",
                    "-print_format", "json",
                    "-show_chapters",
                    "-show_entries", "format=duration",
                    "--",
                    str(path.resolve()),
                ],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout:
                data = json.loads(proc.stdout)
                total_dur = 0.0
                fmt = data.get("format") or {}
                if "duration" in fmt:
                    try:
                        total_dur = max(0.0, float(fmt["duration"]))
                    except (ValueError, TypeError):
                        pass

                chapters: list[Chapter] = []
                for idx, ch in enumerate(data.get("chapters") or []):
                    try:
                        start = float(ch.get("start_time", 0.0))
                        end = float(ch.get("end_time", 0.0))
                    except (ValueError, TypeError):
                        start, end = 0.0, 0.0
                    tags = ch.get("tags") or {}
                    title = str(tags.get("title") or f"Chapter {idx + 1}").strip()
                    chapters.append(
                        Chapter(
                            index=idx,
                            title=title,
                            path=path,
                            start_sec=max(0.0, start),
                            end_sec=max(start, end),
                            embedded=True,
                        )
                    )
                if chapters and total_dur <= 0.0:
                    total_dur = chapters[-1].end_sec
                if chapters or total_dur > 0:
                    return chapters, total_dur
        except (OSError, subprocess.SubprocessError, json.JSONDecodeError):
            pass

    # Lightweight pure-Python fallback for .m4b/.m4a Nero chpl chapters
    if path.suffix.lower() in (".m4b", ".m4a", ".mp4"):
        chpl = _parse_m4b_chpl_chapters(path)
        if chpl:
            return chpl, chpl[-1].end_sec
    return [], 0.0


def discover_usb_drives(mount_roots: list[Path] | None = None) -> list[UsbDrive]:
    """Detect mounted USB flash drives from /proc/mounts and standard mount roots."""
    roots = mount_roots if mount_roots is not None else USB_MOUNT_ROOTS
    drives: list[UsbDrive] = []
    seen_mounts: set[Path] = set()

    # 1. Inspect /proc/mounts for removable block devices (sd*, nvme*, mmc* under /media or /mnt)
    proc_mounts = Path("/proc/mounts")
    if proc_mounts.exists():
        try:
            for line in proc_mounts.read_text(encoding="utf-8", errors="ignore").splitlines():
                parts = line.split()
                if len(parts) < 3:
                    continue
                dev, mnt_raw, fstype = parts[0], parts[1], parts[2]
                mnt = Path(mnt_raw.replace("\\040", " "))
                if not dev.startswith("/dev/sd"):
                    continue
                if not mnt.exists() or mnt in seen_mounts:
                    continue
                # Skip root / boot partitions
                if str(mnt) in ("/", "/boot", "/boot/firmware"):
                    continue
                if _is_removable_block_dev(dev) or any(_is_under(mnt, r) for r in roots):
                    seen_mounts.add(mnt)
                    drives.append(
                        UsbDrive(
                            device=dev,
                            mount_point=mnt,
                            label=mnt.name or Path(dev).name,
                            fstype=fstype,
                        )
                    )
        except OSError:
            pass

    # 2. Fallback: scan mount_roots directly (useful in testing or custom automounters)
    for root in roots:
        if not root.exists() or not root.is_dir():
            continue
        try:
            for entry in sorted(root.iterdir()):
                if not entry.is_dir():
                    continue
                # Handle /media/<user>/<LABEL> layout
                candidates = [entry]
                try:
                    sub_dirs = [p for p in entry.iterdir() if p.is_dir() and not p.name.startswith(".")]
                    # If entry is a username directory containing mountpoints (e.g. /media/pi/USB)
                    if root.name == "media" and sub_dirs and not any(
                        p.is_file() and p.suffix.lower() in AUDIO_EXTS for p in entry.iterdir()
                    ):
                        candidates = sub_dirs
                except OSError:
                    pass
                for cand in candidates:
                    if cand in seen_mounts:
                        continue
                    # Only include if it looks like a mountpoint or contains audio/Audiobooks
                    if os.path.ismount(cand) or _dir_has_audio_hint(cand):
                        seen_mounts.add(cand)
                        drives.append(
                            UsbDrive(
                                device="",
                                mount_point=cand,
                                label=cand.name,
                            )
                        )
        except OSError:
            pass

    return drives


def _is_under(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
        return True
    except ValueError:
        return False


def _is_removable_block_dev(dev_path: str) -> bool:
    """Check /sys/block/<disk>/removable for /dev/sda1 -> sda."""
    name = Path(dev_path).name
    base = re.sub(r"\d+$", "", name)
    rem_file = Path("/sys/block") / base / "removable"
    try:
        return rem_file.read_text().strip() == "1"
    except OSError:
        return False


def _dir_has_audio_hint(path: Path) -> bool:
    try:
        for p in path.iterdir():
            if p.is_file() and p.suffix.lower() in AUDIO_EXTS:
                return True
            if p.is_dir() and p.name.lower() in ("audiobooks", "books"):
                return True
    except OSError:
        pass
    return False


def eject_usb_drive(drive: UsbDrive) -> tuple[bool, str]:
    """Safely flush buffers and unmount a USB flash drive."""
    try:
        os.sync()
    except OSError:
        pass

    # Prefer udisksctl (works without root on Raspberry Pi OS / Debian)
    if drive.device and shutil.which("udisksctl"):
        proc = subprocess.run(
            ["udisksctl", "unmount", "-b", drive.device],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if proc.returncode == 0:
            subprocess.run(
                ["udisksctl", "power-off", "-b", drive.device],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            return True, f"Ejected {drive.label}"

    # Fallback: umount
    for cmd in (["umount", str(drive.mount_point)], ["sudo", "-n", "umount", str(drive.mount_point)]):
        if shutil.which(cmd[0]):
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=10, check=False)
            if proc.returncode == 0:
                return True, f"Unmounted {drive.label}"

    return False, f"Could not unmount {drive.label}"


def mount_unmounted_usb_partitions() -> tuple[bool, str]:
    """Attempt to mount any unmounted removable /dev/sd* partitions via udisksctl."""
    if not shutil.which("udisksctl"):
        return False, "udisksctl not installed"
    mounted_any = False
    dev_dir = Path("/dev")
    already_mounted: set[str] = set()
    try:
        for line in Path("/proc/mounts").read_text().splitlines():
            parts = line.split()
            if parts:
                already_mounted.add(parts[0])
    except OSError:
        pass

    for part in sorted(dev_dir.glob("sd[a-z][0-9]*")):
        part_str = str(part)
        if part_str in already_mounted:
            continue
        if not _is_removable_block_dev(part_str):
            continue
        proc = subprocess.run(
            ["udisksctl", "mount", "-b", part_str],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if proc.returncode == 0:
            mounted_any = True
    return (True, "Mounted USB drive") if mounted_any else (False, "No unmounted USB drives")


class LibraryScanner:
    """Scans microSD directories and mounted USB flash drives for audiobooks."""

    def __init__(
        self,
        sd_dirs: list[Path] | None = None,
        usb_mount_roots: list[Path] | None = None,
    ) -> None:
        self.sd_dirs = sd_dirs if sd_dirs is not None else get_default_sd_dirs()
        self.usb_mount_roots = usb_mount_roots
        self.books: list[Audiobook] = []
        self.usb_drives: list[UsbDrive] = []

    def scan(self) -> list[Audiobook]:
        books: list[Audiobook] = []
        seen_ids: set[str] = set()

        # 1. Scan microSD audiobook folders
        for sd_dir in self.sd_dirs:
            if not sd_dir.exists() or not sd_dir.is_dir():
                continue
            for book in self._scan_root(sd_dir, source="sd", source_label="SD"):
                if book.book_id not in seen_ids:
                    seen_ids.add(book.book_id)
                    books.append(book)

        # 2. Scan mounted USB flash drives
        self.usb_drives = discover_usb_drives(self.usb_mount_roots)
        for drive in self.usb_drives:
            drive_books: list[Audiobook] = []
            # Check dedicated Audiobooks/ subfolder first, else scan top level of USB
            ab_sub = None
            for cand_name in ("Audiobooks", "audiobooks", "Books"):
                cand = drive.mount_point / cand_name
                if cand.exists() and cand.is_dir():
                    ab_sub = cand
                    break
            scan_target = ab_sub if ab_sub is not None else drive.mount_point
            for book in self._scan_root(scan_target, source="usb", source_label=f"USB:{drive.label[:8]}"):
                if book.book_id not in seen_ids:
                    seen_ids.add(book.book_id)
                    drive_books.append(book)
            drive.book_count = len(drive_books)
            books.extend(drive_books)

        books.sort(key=lambda b: natural_sort_key(b.title))
        self.books = books
        return books

    def _scan_root(self, root: Path, *, source: str, source_label: str) -> list[Audiobook]:
        found: list[Audiobook] = []
        try:
            entries = sorted(root.iterdir(), key=lambda p: natural_sort_key(p.name))
        except OSError:
            return found

        for entry in entries:
            if entry.name.startswith(".") or entry.name in ("System Volume Information", "$RECYCLE.BIN", "LOST.DIR"):
                continue
            if entry.is_file() and entry.suffix.lower() in AUDIO_EXTS:
                title = _clean_title(entry.stem)
                bid = compute_book_fingerprint(title, [entry])
                found.append(
                    Audiobook(
                        book_id=bid,
                        title=title,
                        root_path=entry,
                        source=source,
                        source_label=source_label,
                        is_single_file=True,
                        files=[entry],
                    )
                )
            elif entry.is_dir():
                found.extend(self._scan_book_dir(entry, source=source, source_label=source_label, depth=0))
        return found

    def _scan_book_dir(
        self, folder: Path, *, source: str, source_label: str, depth: int
    ) -> list[Audiobook]:
        """Treat a folder with audio files as a book; if it only has subfolders (e.g. Author/Book), recurse once."""
        try:
            items = sorted(folder.iterdir(), key=lambda p: natural_sort_key(p.name))
        except OSError:
            return []

        audio_files = [
            p for p in items
            if p.is_file() and not p.name.startswith(".") and p.suffix.lower() in AUDIO_EXTS
        ]
        subdirs = [
            p for p in items
            if p.is_dir() and not p.name.startswith(".")
        ]

        if audio_files:
            # If there is exactly one single-file chaptered container (e.g. Folder/Book.m4b), treat as single-file book
            if len(audio_files) == 1 and audio_files[0].suffix.lower() in SINGLE_FILE_CHAPTER_EXTS:
                f = audio_files[0]
                title = _clean_title(folder.name)
                bid = compute_book_fingerprint(title, [f])
                return [
                    Audiobook(
                        book_id=bid,
                        title=title,
                        root_path=f,
                        source=source,
                        source_label=source_label,
                        is_single_file=True,
                        files=[f],
                    )
                ]
            # Multi-file audiobook (or single mp3 inside folder)
            title = _clean_title(folder.name)
            bid = compute_book_fingerprint(title, audio_files)
            return [
                Audiobook(
                    book_id=bid,
                    title=title,
                    root_path=folder,
                    source=source,
                    source_label=source_label,
                    is_single_file=(len(audio_files) == 1),
                    files=audio_files,
                )
            ]

        # Author/Book nesting (up to depth 2)
        if subdirs and depth < 2:
            results: list[Audiobook] = []
            for sub in subdirs:
                results.extend(
                    self._scan_book_dir(sub, source=source, source_label=source_label, depth=depth + 1)
                )
            return results
        return []
