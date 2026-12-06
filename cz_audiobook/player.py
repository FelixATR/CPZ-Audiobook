"""Memory-tuned headless mpv JSON IPC playback engine.

Handles:
- Single-file audiobooks with embedded chapters (.m4b, .m4a, .opus)
- Multi-file folder audiobooks (each file = 1 chapter, seamless auto-advance)
- Start modes: 'resume', 'chapter_start', 'book_start'
- Pitch-corrected speed control from 0.50x up to 3.00x (scaletempo2)
- Low RAM footprint (~18-22 MB) by disabling video and clamping demuxer cache to 2 MB
- Event-driven Unix socket (select()-friendly, zero polling threads)
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from .config import RESUME_SMART_REWIND_SEC, SPEED_DEFAULT, SPEED_MAX, SPEED_MIN
from .library import Audiobook, Chapter
from .state import BookProgress


@dataclass
class PlaybackSnapshot:
    """Current playback state for UI rendering and JSON persistence."""

    book: Audiobook | None = None
    chapter_index: int = 0
    chapter_title: str = ""
    total_chapters: int = 1
    chapter_pos: float = 0.0
    chapter_duration: float = 0.0
    book_pos: float = 0.0
    book_duration: float = 0.0
    speed: float = SPEED_DEFAULT
    paused: bool = True
    volume: int = 80
    muted: bool = False
    loaded: bool = False
    error: str = ""

    @property
    def chapter_remaining(self) -> float:
        if self.chapter_duration > 0:
            return max(0.0, self.chapter_duration - self.chapter_pos)
        return 0.0

    @property
    def chapter_remaining_scaled(self) -> float:
        """Wall-clock remaining time in this chapter at the current speed."""
        if self.speed > 0:
            return self.chapter_remaining / self.speed
        return self.chapter_remaining


class MpvPlayer:
    """Controls a single low-memory headless mpv subprocess over a Unix IPC socket."""

    # Observed mpv property IDs
    OBS_PAUSE = 1
    OBS_TIME_POS = 2
    OBS_DURATION = 3
    OBS_CHAPTER = 4
    OBS_CHAPTER_LIST = 5
    OBS_SPEED = 6
    OBS_VOLUME = 7
    OBS_MUTE = 8

    def __init__(
        self,
        on_chapter_finished: Callable[[], bool] | None = None,
        on_position_dirty: Callable[[PlaybackSnapshot, bool], None] | None = None,
        mpv_bin: str | None = None,
    ) -> None:
        self._mpv_bin = mpv_bin or shutil.which("mpv") or ""
        self._proc: subprocess.Popen[bytes] | None = None
        self._sock: socket.socket | None = None
        self._sock_path: Path | None = None
        self._recv_buf = bytearray()
        self._req_id = 100
        self._pending_seek: float | None = None
        self._pending_pause: bool | None = None
        self._pending_chapter_start: int | None = None
        self._suppress_next_eof: bool = False

        self.snapshot = PlaybackSnapshot()
        self._raw_time_pos: float = 0.0
        self._raw_duration: float = 0.0
        self._on_chapter_finished = on_chapter_finished
        self._on_position_dirty = on_position_dirty

    @property
    def available(self) -> bool:
        return bool(self._mpv_bin)

    def fileno(self) -> int | None:
        if self._sock is not None:
            try:
                return self._sock.fileno()
            except OSError:
                return None
        return None

    def start(self) -> bool:
        """Spawn the headless low-RAM mpv process and connect its IPC socket."""
        if self._sock is not None and self._proc is not None and self._proc.poll() is None:
            return True
        if not self._mpv_bin:
            self.snapshot.error = "mpv not installed (sudo apt install mpv)"
            return False

        self.stop()
        sock_dir = Path(tempfile.gettempdir()) / f"cz-ab-{os.getpid()}"
        sock_dir.mkdir(parents=True, exist_ok=True)
        self._sock_path = sock_dir / "mpv.sock"
        if self._sock_path.exists():
            try:
                self._sock_path.unlink()
            except OSError:
                pass

        cmd = [
            self._mpv_bin,
            "--no-video",
            "--no-config",
            "--no-terminal",
            "--load-scripts=no",
            "--load-auto-profiles=no",
            "--osc=no",
            "--osd-level=0",
            "--ytdl=no",
            "--idle=yes",
            "--cache=no",
            "--demuxer-max-bytes=2M",
            "--demuxer-max-back-bytes=1M",
            "--audio-pitch-correction=yes",
            "--keep-open=no",
            f"--input-ipc-server={self._sock_path}",
        ]
        stderr_log = Path(tempfile.gettempdir()) / "cz-audiobook-mpv.log"
        try:
            self._stderr_fh = open(stderr_log, "wb")
            self._proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=self._stderr_fh,
            )
        except OSError as exc:
            self.snapshot.error = f"mpv start failed: {exc}"
            return False

        # Wait for mpv to create the Unix IPC socket (1 GHz CM0 cold start can take >3s)
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            if self._proc.poll() is not None:
                err_hint = ""
                try:
                    err_hint = stderr_log.read_text(encoding="utf-8", errors="ignore").strip().splitlines()[-1]
                except (OSError, IndexError):
                    pass
                self.snapshot.error = f"mpv exited: {err_hint[:36]}" if err_hint else "mpv exited unexpectedly"
                return False
            if self._sock_path.exists():
                try:
                    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                    s.connect(str(self._sock_path))
                    s.setblocking(False)
                    self._sock = s
                    break
                except OSError:
                    pass
            time.sleep(0.05)

        if self._sock is None:
            self.snapshot.error = "mpv IPC connect timeout"
            self.stop()
            return False

        self.snapshot.error = ""
        self._setup_observers()
        return True

    def stop(self) -> None:
        """Cleanly terminate mpv and remove the IPC socket."""
        if self._sock is not None:
            try:
                self._send(["quit"])
            except OSError:
                pass
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None

        if self._proc is not None:
            try:
                self._proc.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                self._proc.terminate()
                try:
                    self._proc.wait(timeout=1.0)
                except subprocess.TimeoutExpired:
                    self._proc.kill()
            self._proc = None

        stderr_fh = getattr(self, "_stderr_fh", None)
        if stderr_fh is not None:
            try:
                stderr_fh.close()
            except OSError:
                pass
            self._stderr_fh = None

        if self._sock_path is not None:
            try:
                self._sock_path.unlink(missing_ok=True)
                self._sock_path.parent.rmdir()
            except OSError:
                pass
            self._sock_path = None
        self._recv_buf.clear()

    def _setup_observers(self) -> None:
        self._send(["observe_property", self.OBS_PAUSE, "pause"])
        self._send(["observe_property", self.OBS_TIME_POS, "time-pos"])
        self._send(["observe_property", self.OBS_DURATION, "duration"])
        self._send(["observe_property", self.OBS_CHAPTER, "chapter"])
        self._send(["observe_property", self.OBS_CHAPTER_LIST, "chapter-list"])
        self._send(["observe_property", self.OBS_SPEED, "speed"])
        self._send(["observe_property", self.OBS_VOLUME, "volume"])
        self._send(["observe_property", self.OBS_MUTE, "mute"])

    def _send(self, command: list[Any]) -> int:
        if self._sock is None:
            return -1
        self._req_id += 1
        payload = json.dumps({"command": command, "request_id": self._req_id}).encode("utf-8") + b"\n"
        try:
            self._sock.sendall(payload)
        except OSError:
            return -1
        return self._req_id

    # --- High-level audiobook actions ---

    def play_book(
        self,
        book: Audiobook,
        *,
        mode: str = "resume",
        saved: BookProgress | None = None,
        smart_rewind: bool = True,
        default_speed: float = SPEED_DEFAULT,
        chapter_index: int | None = None,
    ) -> bool:
        """Start playing a book with explicit start mode:
        - 'resume': continue from saved chapter & position (with optional smart rewind)
        - 'chapter_start': play from the beginning of the saved/selected chapter
        - 'book_start': play from Chapter 1 at 00:00
        """
        chapters = book.ensure_chapters()
        if not chapters:
            self.snapshot.error = "No audio files in book"
            return False

        # Determine target chapter & chapter-relative offset
        target_ch = 0
        target_offset = 0.0
        self._pending_chapter_start = None
        speed = saved.speed if saved else default_speed
        speed = max(SPEED_MIN, min(SPEED_MAX, speed))

        if chapter_index is not None:
            target_ch = max(0, min(len(chapters) - 1, chapter_index))
            target_offset = 0.0
        elif mode == "book_start" or saved is None:
            target_ch = 0
            target_offset = 0.0
        elif mode == "chapter_start":
            if book.is_single_file and saved.chapter_index >= len(chapters):
                # Chapters will arrive from mpv's chapter-list upon file load
                self._pending_chapter_start = saved.chapter_index
                target_ch = 0
                target_offset = 0.0
            else:
                target_ch = max(0, min(len(chapters) - 1, saved.chapter_index))
                target_offset = 0.0
        else:  # "resume"
            rewind = RESUME_SMART_REWIND_SEC if smart_rewind and saved.chapter_pos > RESUME_SMART_REWIND_SEC else 0.0
            if book.is_single_file and saved.chapter_index >= len(chapters) and saved.book_pos > 0:
                target_ch = 0
                target_offset = max(0.0, saved.book_pos - rewind)
            else:
                target_ch = max(0, min(len(chapters) - 1, saved.chapter_index))
                target_offset = max(0.0, saved.chapter_pos - rewind)

        self.snapshot.book = book
        self.snapshot.chapter_index = target_ch
        self.snapshot.total_chapters = len(chapters)
        self.snapshot.chapter_title = chapters[target_ch].title
        self.snapshot.chapter_pos = target_offset
        self.snapshot.chapter_duration = chapters[target_ch].duration
        self.snapshot.book_duration = book.total_duration
        self.snapshot.speed = speed
        self.snapshot.loaded = True
        self.snapshot.paused = False

        if not self.start():
            # Keep snapshot populated even if mpv isn't installed (e.g. simulator)
            self.snapshot.paused = True
            self._notify_dirty(flush=True)
            return False

        ch = chapters[target_ch]
        if book.is_single_file:
            if mode == "resume" and saved is not None and saved.book_pos > 0 and len(chapters) == 1:
                rewind = RESUME_SMART_REWIND_SEC if smart_rewind and saved.book_pos > RESUME_SMART_REWIND_SEC else 0.0
                abs_seek = max(0.0, saved.book_pos - rewind)
            else:
                abs_seek = ch.start_sec + target_offset
        else:
            abs_seek = target_offset
        self.snapshot.book_pos = abs_seek if book.is_single_file else 0.0
        self._load_file(ch.path, seek_to=abs_seek, speed=speed, paused=False)
        self._notify_dirty(flush=True)
        return True

    def _load_file(self, path: Path, *, seek_to: float = 0.0, speed: float | None = None, paused: bool = False) -> None:
        self._suppress_next_eof = True
        self._pending_seek = seek_to if seek_to > 0.05 else None
        self._pending_pause = paused
        self._raw_time_pos = seek_to
        self._send(["set_property", "pause", paused])
        if speed is not None:
            self._send(["set_property", "speed", round(speed, 2)])
        self._send(["loadfile", str(path), "replace"])

    def toggle_pause(self) -> None:
        if not self.snapshot.loaded:
            return
        new_paused = not self.snapshot.paused
        self.snapshot.paused = new_paused
        if self._sock is not None:
            self._send(["set_property", "pause", new_paused])
        self._notify_dirty(flush=True)

    def pause(self) -> None:
        if not self.snapshot.loaded or self.snapshot.paused:
            return
        self.snapshot.paused = True
        if self._sock is not None:
            self._send(["set_property", "pause", True])
        self._notify_dirty(flush=True)

    def seek_relative(self, delta_sec: float) -> None:
        """Seek backward/forward within the book (respecting chapter bounds)."""
        if not self.snapshot.loaded or self.snapshot.book is None:
            return
        book = self.snapshot.book
        if book.is_single_file:
            new_pos = max(0.0, self._raw_time_pos + delta_sec)
            if self._raw_duration > 0:
                new_pos = min(self._raw_duration - 0.5, new_pos)
            self._raw_time_pos = new_pos
            if self._sock is not None:
                self._send(["seek", new_pos, "absolute"])
            self._sync_single_file_chapter_from_time()
        else:
            new_pos = max(0.0, self.snapshot.chapter_pos + delta_sec)
            if self.snapshot.chapter_duration > 0 and new_pos >= self.snapshot.chapter_duration:
                if self.snapshot.chapter_index + 1 < len(book.chapters):
                    self.jump_to_chapter(self.snapshot.chapter_index + 1)
                    return
                new_pos = max(0.0, self.snapshot.chapter_duration - 1.0)
            self.snapshot.chapter_pos = new_pos
            self._raw_time_pos = new_pos
            if self._sock is not None:
                self._send(["seek", new_pos, "absolute"])
        self._notify_dirty(flush=True)

    def restart_chapter(self) -> None:
        """Jump back to 00:00 of the current chapter."""
        if not self.snapshot.loaded or self.snapshot.book is None:
            return
        self.jump_to_chapter(self.snapshot.chapter_index)

    def restart_book(self) -> None:
        """Jump back to Chapter 1 at 00:00."""
        if not self.snapshot.loaded or self.snapshot.book is None:
            return
        self.jump_to_chapter(0)

    def next_chapter(self) -> None:
        if not self.snapshot.loaded or self.snapshot.book is None:
            return
        nxt = self.snapshot.chapter_index + 1
        if nxt < len(self.snapshot.book.chapters):
            self.jump_to_chapter(nxt)

    def prev_chapter(self) -> None:
        """If >5s into chapter, restart current chapter; otherwise go to previous chapter."""
        if not self.snapshot.loaded or self.snapshot.book is None:
            return
        if self.snapshot.chapter_pos > 5.0:
            self.restart_chapter()
        elif self.snapshot.chapter_index > 0:
            self.jump_to_chapter(self.snapshot.chapter_index - 1)
        else:
            self.restart_chapter()

    def jump_to_chapter(self, index: int, *, paused: bool | None = None) -> None:
        book = self.snapshot.book
        if book is None:
            return
        chapters = book.ensure_chapters()
        if not chapters:
            return
        idx = max(0, min(len(chapters) - 1, index))
        ch = chapters[idx]
        use_pause = self.snapshot.paused if paused is None else paused

        self.snapshot.chapter_index = idx
        self.snapshot.chapter_title = ch.title
        self.snapshot.chapter_pos = 0.0
        self.snapshot.chapter_duration = ch.duration
        self.snapshot.paused = use_pause

        if book.is_single_file:
            self._raw_time_pos = ch.start_sec
            self.snapshot.book_pos = ch.start_sec
            if self._sock is not None:
                self._send(["seek", ch.start_sec, "absolute"])
                self._send(["set_property", "pause", use_pause])
        else:
            self._load_file(ch.path, seek_to=0.0, speed=self.snapshot.speed, paused=use_pause)
        self._notify_dirty(flush=True)

    def set_speed(self, speed: float) -> float:
        clamped = round(max(SPEED_MIN, min(SPEED_MAX, speed)), 2)
        self.snapshot.speed = clamped
        if self._sock is not None:
            self._send(["set_property", "speed", clamped])
        self._notify_dirty(flush=True)
        return clamped

    def adjust_speed(self, delta: float) -> float:
        return self.set_speed(self.snapshot.speed + delta)

    def adjust_volume(self, delta: int) -> int:
        vol = max(0, min(100, self.snapshot.volume + delta))
        self.snapshot.volume = vol
        if self._sock is not None:
            self._send(["set_property", "volume", vol])
        return vol

    def toggle_mute(self) -> bool:
        self.snapshot.muted = not self.snapshot.muted
        if self._sock is not None:
            self._send(["set_property", "mute", self.snapshot.muted])
        return self.snapshot.muted

    # --- Event-driven IPC polling ---

    def process_events(self) -> bool:
        """Read all available IPC lines without blocking. Returns True if UI state changed."""
        if self._sock is None:
            return False
        changed = False
        while True:
            try:
                chunk = self._sock.recv(4096)
            except BlockingIOError:
                break
            except OSError:
                break
            if not chunk:
                break
            self._recv_buf.extend(chunk)

        while b"\n" in self._recv_buf:
            nl = self._recv_buf.index(b"\n")
            line = bytes(self._recv_buf[:nl]).decode("utf-8", errors="ignore").strip()
            del self._recv_buf[: nl + 1]
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                continue
            if self._handle_message(msg):
                changed = True
        return changed

    def _handle_message(self, msg: dict[str, Any]) -> bool:
        event = msg.get("event")
        if event == "file-loaded":
            self._suppress_next_eof = False
            if self._pending_seek is not None:
                seek_val = self._pending_seek
                self._pending_seek = None
                self._send(["seek", seek_val, "absolute"])
            if self._pending_pause is not None:
                p_val = self._pending_pause
                self._pending_pause = None
                self._send(["set_property", "pause", p_val])
            return True

        if event == "end-file":
            reason = msg.get("reason", "")
            if self._suppress_next_eof:
                self._suppress_next_eof = False
                return False
            if reason == "eof":
                self._handle_eof()
                return True
            return False

        if event == "property-change":
            name = msg.get("name")
            data = msg.get("data")
            if name == "pause" and isinstance(data, bool):
                self.snapshot.paused = data
                return True
            if name == "time-pos" and isinstance(data, (int, float)):
                self._handle_time_pos(float(data))
                return True
            if name == "duration" and isinstance(data, (int, float)):
                self._handle_duration(float(data))
                return True
            if name == "chapter-list" and isinstance(data, list):
                self._handle_chapter_list(data)
                return True
            if name == "chapter" and isinstance(data, int) and data >= 0:
                self._handle_embedded_chapter_change(data)
                return True
            if name == "speed" and isinstance(data, (int, float)):
                self.snapshot.speed = round(float(data), 2)
                return True
            if name == "volume" and isinstance(data, (int, float)):
                self.snapshot.volume = int(round(float(data)))
                return True
            if name == "mute" and isinstance(data, bool):
                self.snapshot.muted = data
                return True
        return False

    def _handle_chapter_list(self, raw_chapters: list[dict[str, Any]]) -> None:
        """Populate embedded chapters directly from mpv (works even without ffprobe!)."""
        book = self.snapshot.book
        if book is None or not book.is_single_file or not raw_chapters:
            return
        chapters: list[Chapter] = []
        for idx, item in enumerate(raw_chapters):
            start = max(0.0, float(item.get("time", 0.0)))
            title = str(item.get("title") or f"Chapter {idx + 1}").strip()
            chapters.append(
                Chapter(
                    index=idx,
                    title=title,
                    path=book.root_path,
                    start_sec=start,
                    end_sec=0.0,
                    embedded=True,
                )
            )
        # Fill end_sec from next chapter start or total duration
        for i in range(len(chapters)):
            if i + 1 < len(chapters):
                chapters[i].end_sec = chapters[i + 1].start_sec
            elif self._raw_duration > chapters[i].start_sec:
                chapters[i].end_sec = self._raw_duration
        book.chapters = chapters
        book.chapters_loaded = True
        self.snapshot.total_chapters = len(chapters)
        if self._pending_chapter_start is not None:
            pending_idx = max(0, min(len(chapters) - 1, self._pending_chapter_start))
            self._pending_chapter_start = None
            self.jump_to_chapter(pending_idx, paused=self.snapshot.paused)
        else:
            self._sync_single_file_chapter_from_time()

    def _handle_duration(self, duration: float) -> None:
        self._raw_duration = max(0.0, duration)
        book = self.snapshot.book
        if book is None:
            return
        if book.is_single_file:
            book.total_duration = self._raw_duration
            self.snapshot.book_duration = self._raw_duration
            if book.chapters:
                book.chapters[-1].end_sec = max(book.chapters[-1].start_sec, self._raw_duration)
                cur = book.chapters[min(self.snapshot.chapter_index, len(book.chapters) - 1)]
                self.snapshot.chapter_duration = cur.duration or self._raw_duration
        else:
            self.snapshot.chapter_duration = self._raw_duration
            if 0 <= self.snapshot.chapter_index < len(book.chapters):
                book.chapters[self.snapshot.chapter_index].end_sec = self._raw_duration

    def _handle_time_pos(self, pos: float) -> None:
        self._raw_time_pos = max(0.0, pos)
        book = self.snapshot.book
        if book is None:
            return
        if book.is_single_file:
            self.snapshot.book_pos = self._raw_time_pos
            prev_ch = self.snapshot.chapter_index
            self._sync_single_file_chapter_from_time()
            if self.snapshot.chapter_index != prev_ch:
                # Crossed an embedded chapter boundary
                if self._on_chapter_finished and self._on_chapter_finished():
                    self.pause()
                self._notify_dirty(flush=True)
            else:
                self._notify_dirty(flush=False)
        else:
            self.snapshot.chapter_pos = self._raw_time_pos
            self._notify_dirty(flush=False)

    def _handle_embedded_chapter_change(self, ch_idx: int) -> None:
        book = self.snapshot.book
        if book is None or not book.is_single_file or not book.chapters:
            return
        if 0 <= ch_idx < len(book.chapters) and ch_idx != self.snapshot.chapter_index:
            self.snapshot.chapter_index = ch_idx
            ch = book.chapters[ch_idx]
            self.snapshot.chapter_title = ch.title
            self.snapshot.chapter_duration = ch.duration or self._raw_duration
            self.snapshot.chapter_pos = max(0.0, self._raw_time_pos - ch.start_sec)

    def _sync_single_file_chapter_from_time(self) -> None:
        book = self.snapshot.book
        if book is None or not book.chapters:
            return
        t = self._raw_time_pos
        chosen = 0
        for i, ch in enumerate(book.chapters):
            if t + 0.05 >= ch.start_sec:
                chosen = i
            else:
                break
        ch = book.chapters[chosen]
        self.snapshot.chapter_index = chosen
        self.snapshot.chapter_title = ch.title
        self.snapshot.chapter_pos = max(0.0, t - ch.start_sec)
        self.snapshot.chapter_duration = ch.duration or self._raw_duration
        self.snapshot.book_pos = t

    def _handle_eof(self) -> None:
        book = self.snapshot.book
        if book is None:
            return
        if not book.is_single_file and self.snapshot.chapter_index + 1 < len(book.chapters):
            # Should sleep timer pause at End of Chapter?
            stop_here = bool(self._on_chapter_finished and self._on_chapter_finished())
            self.jump_to_chapter(self.snapshot.chapter_index + 1, paused=stop_here)
            return
        # Finished entire book
        self.snapshot.paused = True
        self._notify_dirty(flush=True)

    def _notify_dirty(self, *, flush: bool) -> None:
        if self._on_position_dirty is not None:
            self._on_position_dirty(self.snapshot, flush)
