"""Ultra-lightweight atomic JSON persistence for audiobook progress & settings.

No database engine, zero background threads, ~2-10 KB file on disk.
Writes atomically via temp file + fsync + os.replace so power loss never corrupts state.
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from .config import (
    DEFAULT_SCREEN_TIMEOUT_SEC,
    SPEED_DEFAULT,
    SPEED_MAX,
    SPEED_MIN,
    SPEED_STEP_COARSE,
    get_state_file,
)


@dataclass
class BookProgress:
    """Saved listening position for one audiobook."""

    book_id: str
    title: str
    source: str = "sd"  # "sd" or "usb"
    chapter_index: int = 0
    chapter_title: str = ""
    chapter_pos: float = 0.0        # Seconds into the current chapter
    chapter_duration: float = 0.0   # Duration of current chapter (if known)
    book_pos: float = 0.0           # Overall seconds into book (if known)
    book_duration: float = 0.0      # Total duration of book (if known)
    total_chapters: int = 1
    speed: float = SPEED_DEFAULT
    finished: bool = False
    updated_at: int = 0

    def has_progress(self) -> bool:
        """True if user has listened past the very start of chapter 0."""
        return (self.chapter_index > 0 or self.chapter_pos >= 1.0) and not self.finished

    def chapter_summary(self) -> str:
        """Short label like 'Ch 5 · 12:22' for the UI resume button."""
        ch_num = self.chapter_index + 1
        return f"Ch {ch_num} · {format_time(self.chapter_pos)}"

    def percent_complete(self) -> int:
        if self.finished:
            return 100
        if self.book_duration > 0:
            pct = int(round((self.book_pos / self.book_duration) * 100))
            return max(0, min(99, pct))
        if self.total_chapters > 1:
            frac = self.chapter_index / self.total_chapters
            if self.chapter_duration > 0:
                frac += (self.chapter_pos / self.chapter_duration) / self.total_chapters
            return max(0, min(99, int(round(frac * 100))))
        if self.chapter_duration > 0:
            return max(0, min(99, int(round((self.chapter_pos / self.chapter_duration) * 100))))
        return 0

    @classmethod
    def from_dict(cls, book_id: str, data: dict[str, Any]) -> "BookProgress":
        speed = float(data.get("speed", SPEED_DEFAULT))
        speed = max(SPEED_MIN, min(SPEED_MAX, speed))
        return cls(
            book_id=book_id,
            title=str(data.get("title", "")),
            source=str(data.get("source", "sd")),
            chapter_index=max(0, int(data.get("chapter_index", 0))),
            chapter_title=str(data.get("chapter_title", "")),
            chapter_pos=max(0.0, float(data.get("chapter_pos", 0.0))),
            chapter_duration=max(0.0, float(data.get("chapter_duration", 0.0))),
            book_pos=max(0.0, float(data.get("book_pos", 0.0))),
            book_duration=max(0.0, float(data.get("book_duration", 0.0))),
            total_chapters=max(1, int(data.get("total_chapters", 1))),
            speed=speed,
            finished=bool(data.get("finished", False)),
            updated_at=int(data.get("updated_at", 0)),
        )

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d.pop("book_id", None)
        d["chapter_pos"] = round(self.chapter_pos, 2)
        d["chapter_duration"] = round(self.chapter_duration, 2)
        d["book_pos"] = round(self.book_pos, 2)
        d["book_duration"] = round(self.book_duration, 2)
        d["speed"] = round(self.speed, 2)
        return d


@dataclass
class AppSettings:
    """User preferences stored in the same tiny JSON file."""

    screen_timeout_sec: int = DEFAULT_SCREEN_TIMEOUT_SEC
    pocket_lock_on_sleep: bool = True
    speed_step: float = SPEED_STEP_COARSE
    default_speed: float = SPEED_DEFAULT
    smart_rewind: bool = True
    auto_pause_bt_disconnect: bool = True
    wifi_powersave: bool = False

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "AppSettings":
        return cls(
            screen_timeout_sec=max(0, int(data.get("screen_timeout_sec", DEFAULT_SCREEN_TIMEOUT_SEC))),
            pocket_lock_on_sleep=bool(data.get("pocket_lock_on_sleep", True)),
            speed_step=float(data.get("speed_step", SPEED_STEP_COARSE)),
            default_speed=max(SPEED_MIN, min(SPEED_MAX, float(data.get("default_speed", SPEED_DEFAULT)))),
            smart_rewind=bool(data.get("smart_rewind", True)),
            auto_pause_bt_disconnect=bool(data.get("auto_pause_bt_disconnect", True)),
            wifi_powersave=bool(data.get("wifi_powersave", False)),
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def format_time(seconds: float) -> str:
    """Format seconds as MM:SS or H:MM:SS."""
    total = max(0, int(seconds))
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    if h > 0:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


class StateStore:
    """Atomic JSON file store for book progress and app settings."""

    SCHEMA_VERSION = 1

    def __init__(self, path: Path | None = None) -> None:
        self.path = path or get_state_file()
        self.last_book_id: str | None = None
        self.settings: AppSettings = AppSettings()
        self.books: dict[str, BookProgress] = {}
        self._dirty: bool = False
        self.load()

    def load(self) -> None:
        if not self.path.exists():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            # If corrupted, try backup file if present
            bak = self.path.with_suffix(".json.bak")
            if bak.exists():
                try:
                    raw = json.loads(bak.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    return
            else:
                return

        if not isinstance(raw, dict):
            return
        self.last_book_id = raw.get("last_book_id")
        if isinstance(raw.get("settings"), dict):
            self.settings = AppSettings.from_dict(raw["settings"])
        books_raw = raw.get("books", {})
        if isinstance(books_raw, dict):
            self.books = {
                bid: BookProgress.from_dict(bid, bdata)
                for bid, bdata in books_raw.items()
                if isinstance(bdata, dict)
            }
        self._dirty = False

    def get_progress(self, book_id: str) -> BookProgress | None:
        return self.books.get(book_id)

    def update_progress(
        self,
        book_id: str,
        *,
        title: str,
        source: str,
        chapter_index: int,
        chapter_title: str,
        chapter_pos: float,
        chapter_duration: float = 0.0,
        book_pos: float = 0.0,
        book_duration: float = 0.0,
        total_chapters: int = 1,
        speed: float | None = None,
        finished: bool = False,
        flush: bool = False,
    ) -> BookProgress:
        existing = self.books.get(book_id)
        use_speed = (
            speed
            if speed is not None
            else (existing.speed if existing else self.settings.default_speed)
        )
        prog = BookProgress(
            book_id=book_id,
            title=title,
            source=source,
            chapter_index=max(0, chapter_index),
            chapter_title=chapter_title,
            chapter_pos=max(0.0, chapter_pos),
            chapter_duration=max(0.0, chapter_duration),
            book_pos=max(0.0, book_pos),
            book_duration=max(0.0, book_duration),
            total_chapters=max(1, total_chapters),
            speed=max(SPEED_MIN, min(SPEED_MAX, use_speed)),
            finished=finished,
            updated_at=int(time.time()),
        )
        self.books[book_id] = prog
        self.last_book_id = book_id
        self._dirty = True
        if flush:
            self.save()
        return prog

    def mark_dirty(self) -> None:
        self._dirty = True

    def save(self, force: bool = False) -> None:
        """Atomically write state JSON to disk (temp + fsync + replace)."""
        if not self._dirty and not force:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": self.SCHEMA_VERSION,
            "last_book_id": self.last_book_id,
            "settings": self.settings.to_dict(),
            "books": {bid: bp.to_dict() for bid, bp in self.books.items()},
        }
        serialized = json.dumps(payload, indent=2, ensure_ascii=False)
        tmp_path = self.path.with_suffix(".json.tmp")
        with open(tmp_path, "w", encoding="utf-8") as fh:
            fh.write(serialized)
            fh.flush()
            os.fsync(fh.fileno())
        # Keep a lightweight backup of the previous valid file
        if self.path.exists():
            try:
                os.replace(self.path, self.path.with_suffix(".json.bak"))
            except OSError:
                pass
        os.replace(tmp_path, self.path)
        self._dirty = False
