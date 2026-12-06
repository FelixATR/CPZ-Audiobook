"""Event-driven main controller for CardputerZero Audiobook Player.

Battery-saving core loop:
- Blocks on select() over evdev + mpv IPC file descriptors (zero busy spinning).
- Turns off LCD backlight & blanks framebuffer after inactivity while audio keeps playing.
- While screen is sleeping, performs ZERO UI redraws (0% rendering CPU).
- Flushes progress.json atomically on pause, seek, chapter change, every 60s, and on SIGTERM/SIGINT.
"""

from __future__ import annotations

import select
import signal
import time
from pathlib import Path

from .config import (
    IDLE_POLL_TIMEOUT_SEC,
    PLAYING_REDRAW_INTERVAL_SEC,
    PROGRESS_SAVE_INTERVAL_SEC,
    SCREEN_TIMEOUT_OPTIONS,
    SKIP_BACK_SEC,
    SKIP_FORWARD_SEC,
    SLEEP_TIMER_OPTIONS,
    SPEED_MAX,
    SPEED_MIN,
    SPEED_PRESETS,
)
from .display import DisplayBackend
from .hardware import (
    AudioBluetoothManager,
    BacklightController,
    read_battery,
    set_wifi_powersave,
)
from .input_evdev import Action, InputBackend, InputEvent
from .library import Audiobook, LibraryScanner, eject_usb_drive, mount_unmounted_usb_partitions
from .player import MpvPlayer, PlaybackSnapshot
from .state import StateStore
from .ui import Renderer, UiState


class AudiobookApp:
    """Wires library, atomic JSON state, mpv engine, hardware controls, and 320x170 UI."""

    def __init__(
        self,
        display: DisplayBackend,
        input_backend: InputBackend,
        *,
        state_store: StateStore | None = None,
        scanner: LibraryScanner | None = None,
        player: MpvPlayer | None = None,
        backlight: BacklightController | None = None,
        audio_bt: AudioBluetoothManager | None = None,
    ) -> None:
        self.display = display
        self.input = input_backend
        self.state = state_store or StateStore()
        self.scanner = scanner or LibraryScanner()
        self.backlight = backlight or BacklightController()
        self.audio_bt = audio_bt or AudioBluetoothManager()
        self.renderer = Renderer()
        self.ui = UiState()

        self.player = player or MpvPlayer(
            on_chapter_finished=self._on_chapter_finished,
            on_position_dirty=self._on_position_dirty,
        )

        self._running = True
        self._needs_redraw = True
        self._last_activity = time.monotonic()
        self._last_redraw = 0.0
        self._last_save = time.monotonic()
        self._last_hw_check = 0.0
        self._sleep_timer_idx = 0
        self._sleep_deadline: float | None = None
        self._sleep_end_of_chapter = False

        # Initial scan & status
        self._refresh_library(initial=True)
        self._refresh_hw_status(force=True)

    # --- Lifecycle ---

    def _install_signal_handlers(self) -> None:
        def _stop(_sig, _frame):
            self._running = False

        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                signal.signal(sig, _stop)
            except (ValueError, OSError):
                pass

    def run(self) -> None:
        """Main battery-friendly event loop."""
        self._install_signal_handlers()
        try:
            while self._running:
                now = time.monotonic()
                self._tick_timers(now)

                # Render only if screen is awake and something changed (or 1Hz playing update)
                if not self.backlight.is_sleeping:
                    if self._needs_redraw or (
                        self.ui.screen == "playing"
                        and self.player.snapshot.loaded
                        and not self.player.snapshot.paused
                        and now - self._last_redraw >= PLAYING_REDRAW_INTERVAL_SEC
                    ):
                        self.render_frame(now)
                        self._needs_redraw = False
                        self._last_redraw = now

                # Compute next wakeup timeout for select()
                timeout = self._compute_select_timeout(now)
                fds = list(self.input.filenos())
                mpv_fd = self.player.fileno()
                if mpv_fd is not None:
                    fds.append(mpv_fd)

                if fds:
                    try:
                        select.select(fds, [], [], timeout)
                    except (InterruptedError, OSError):
                        pass
                else:
                    # Desktop SDL simulator path
                    time.sleep(min(0.05, timeout))

                # Drain mpv IPC events
                if self.player.process_events():
                    if not self.backlight.is_sleeping:
                        self._needs_redraw = True

                # Drain keyboard & BT AVRCP input events
                for ev in self.input.poll():
                    self.handle_event(ev)
        finally:
            self.shutdown()

    def shutdown(self) -> None:
        """Guarantee backlight restored, progress atomically flushed, and mpv stopped."""
        self._persist_current_position(flush=True)
        self.state.save(force=True)
        self.backlight.wake()
        self.player.stop()
        self.input.close()
        self.display.close()

    def render_frame(self, now: float | None = None) -> None:
        t = time.monotonic() if now is None else now
        img = self.renderer.render(self.ui, self.player.snapshot, self.state.settings, t)
        self.display.present(img)

    def _compute_select_timeout(self, now: float) -> float:
        if self.backlight.is_sleeping:
            # Screen is off: only wake for periodic 60s save / BT drop / sleep timer
            return IDLE_POLL_TIMEOUT_SEC
        if self.ui.screen == "playing" and self.player.snapshot.loaded and not self.player.snapshot.paused:
            return max(0.1, PLAYING_REDRAW_INTERVAL_SEC - (now - self._last_redraw))
        return 0.5

    def _tick_timers(self, now: float) -> None:
        # 1. Sleep timer countdown
        if self._sleep_deadline is not None:
            rem = self._sleep_deadline - now
            if rem <= 0:
                self._sleep_deadline = None
                self._sleep_timer_idx = 0
                self.ui.sleep_timer_label = ""
                self.player.pause()
                self._toast("Sleep timer paused playback")
                self._needs_redraw = True
            else:
                mins = max(1, int((rem + 59) // 60))
                lbl = f"{mins}m"
                if lbl != self.ui.sleep_timer_label:
                    self.ui.sleep_timer_label = lbl
                    self._needs_redraw = True

        # 2. Periodic battery & Bluetooth disconnect check (every 10s, low overhead)
        if now - self._last_hw_check >= 10.0:
            self._refresh_hw_status(force=False)
            self._last_hw_check = now

        # 3. Periodic atomic JSON progress save (every 60s while actively playing)
        if (
            self.player.snapshot.loaded
            and not self.player.snapshot.paused
            and now - self._last_save >= PROGRESS_SAVE_INTERVAL_SEC
        ):
            self._persist_current_position(flush=True)
            self._last_save = now

        # 4. Auto screen-off (battery saving!)
        timeout = self.state.settings.screen_timeout_sec
        if (
            timeout > 0
            and not self.backlight.is_sleeping
            and now - self._last_activity >= timeout
        ):
            self._enter_screen_sleep()

        # 5. Expire toast banner
        if self.ui.toast_text and now >= self.ui.toast_until:
            self.ui.toast_text = ""
            if not self.backlight.is_sleeping:
                self._needs_redraw = True

    def _enter_screen_sleep(self) -> None:
        if self.state.settings.pocket_lock_on_sleep and self.ui.screen != "lock":
            self.ui.prev_screen = self.ui.screen
            self.ui.screen = "lock"
            self.ui.lock_tab_pressed = False
        self.display.blank()
        self.backlight.sleep()

    def _wake_screen(self) -> None:
        self._last_activity = time.monotonic()
        if self.backlight.is_sleeping:
            self.backlight.wake()
            self._needs_redraw = True

    def _toast(self, msg: str, duration: float = 2.0) -> None:
        self.ui.toast_text = msg
        self.ui.toast_until = time.monotonic() + duration
        self._needs_redraw = True

    def _refresh_hw_status(self, *, force: bool) -> None:
        self.ui.battery = read_battery()
        if force:
            self.ui.bt_connected_name = self.audio_bt.refresh_bt_status()
        elif self.state.settings.auto_pause_bt_disconnect and self.audio_bt.check_bt_disconnected():
            self.ui.bt_connected_name = ""
            if self.player.snapshot.loaded and not self.player.snapshot.paused:
                self.player.pause()
                self._toast("BT disconnected - paused")
            self._needs_redraw = True

    def _refresh_library(self, *, initial: bool = False) -> None:
        books = self.scanner.scan()
        self.ui.books = books
        self.ui.usb_drives = list(self.scanner.usb_drives)
        self.ui.progress_map = self.state.books
        if books:
            # On startup, pre-select the last listened book for instant access
            if initial and self.state.last_book_id:
                for i, b in enumerate(books):
                    if b.book_id == self.state.last_book_id:
                        self.ui.library_idx = i
                        break
            self.ui.library_idx = max(0, min(len(books) - 1, self.ui.library_idx))
        else:
            self.ui.library_idx = 0
        self._needs_redraw = True

    # --- Callbacks from MpvPlayer ---

    def _on_chapter_finished(self) -> bool:
        """Called when mpv finishes a chapter; returns True to pause (End-of-Chapter sleep timer)."""
        if self._sleep_end_of_chapter:
            self._sleep_end_of_chapter = False
            self._sleep_timer_idx = 0
            self.ui.sleep_timer_label = ""
            self._toast("Paused at end of chapter")
            return True
        return False

    def _on_position_dirty(self, snap: PlaybackSnapshot, flush: bool) -> None:
        self._persist_snapshot(snap, flush=flush)
        if flush:
            self._last_save = time.monotonic()

    def _persist_current_position(self, *, flush: bool) -> None:
        self._persist_snapshot(self.player.snapshot, flush=flush)

    def _persist_snapshot(self, snap: PlaybackSnapshot, *, flush: bool) -> None:
        if not snap.loaded or snap.book is None:
            return
        self.state.update_progress(
            snap.book.book_id,
            title=snap.book.title,
            source=snap.book.source,
            chapter_index=snap.chapter_index,
            chapter_title=snap.chapter_title,
            chapter_pos=snap.chapter_pos,
            chapter_duration=snap.chapter_duration,
            book_pos=snap.book_pos,
            book_duration=snap.book_duration,
            total_chapters=snap.total_chapters,
            speed=snap.speed,
            finished=False,
            flush=flush,
        )
        self.ui.progress_map = self.state.books

    # --- Input Dispatch ---

    def handle_event(self, ev: InputEvent) -> None:
        act = ev.action

        # Long-press ESC always exits cleanly back to CardputerZero APPLaunch
        if act == Action.QUIT:
            self._running = False
            return

        # Bluetooth AVRCP headphone buttons work even while screen is asleep / pocket-locked!
        if ev.from_bt_media:
            self._handle_global_media(act)
            return

        # If display is sleeping, first keypress wakes the screen cleanly without firing stray actions
        if self.backlight.is_sleeping:
            self._wake_screen()
            return

        self._last_activity = time.monotonic()

        # Pocket lock screen: only TAB -> ENTER unlocks (plus hardware media keys)
        if self.ui.screen == "lock":
            if act == Action.TAB:
                self.ui.lock_tab_pressed = True
                self._needs_redraw = True
            elif act == Action.OK and self.ui.lock_tab_pressed:
                self.ui.lock_tab_pressed = False
                self.ui.screen = self.ui.prev_screen if self.ui.prev_screen != "lock" else "playing"
                self._needs_redraw = True
            elif act in (Action.VOL_UP, Action.VOL_DOWN, Action.MUTE, Action.PLAY_PAUSE):
                self._handle_global_media(act)
            else:
                self.ui.lock_tab_pressed = False
                self._needs_redraw = True
            return

        # Global brightness / volume / help / media shortcuts
        if act == Action.BRIGHT_UP:
            pct = self.backlight.adjust(+15)
            if pct is not None:
                self._toast(f"Brightness {pct}%", 1.2)
            return
        if act == Action.BRIGHT_DOWN:
            pct = self.backlight.adjust(-15)
            if pct is not None:
                self._toast(f"Brightness {pct}%", 1.2)
            return
        if act in (Action.VOL_UP, Action.VOL_DOWN, Action.MUTE):
            self._handle_global_media(act)
            return
        if act == Action.HELP:
            if self.ui.screen == "help":
                self.ui.screen = self.ui.prev_screen
            else:
                self.ui.prev_screen = self.ui.screen
                self.ui.screen = "help"
            self._needs_redraw = True
            return

        # Screen-specific handlers
        handler = getattr(self, f"_on_{self.ui.screen}_action", None)
        if handler is not None:
            handler(act)
            self._needs_redraw = True

    def _handle_global_media(self, act: Action) -> None:
        if act == Action.PLAY_PAUSE:
            self.player.toggle_pause()
            self._needs_redraw = True
        elif act == Action.NEXT_CH:
            self.player.next_chapter()
            self._needs_redraw = True
        elif act == Action.PREV_CH:
            self.player.prev_chapter()
            self._needs_redraw = True
        elif act == Action.VOL_UP:
            sys_v = self.audio_bt.adjust_system_volume(+5)
            vol = sys_v if sys_v is not None else self.player.adjust_volume(+5)
            self.player.snapshot.volume = min(100, vol)
            self._toast(f"Volume {vol}%", 1.0)
        elif act == Action.VOL_DOWN:
            sys_v = self.audio_bt.adjust_system_volume(-5)
            vol = sys_v if sys_v is not None else self.player.adjust_volume(-5)
            self.player.snapshot.volume = min(100, vol)
            self._toast(f"Volume {vol}%", 1.0)
        elif act == Action.MUTE:
            sys_m = self.audio_bt.toggle_system_mute()
            muted = sys_m if sys_m is not None else self.player.toggle_mute()
            self.player.snapshot.muted = muted
            self._toast("Muted" if muted else "Unmuted", 1.0)

    # --- Per-Screen Action Handlers ---

    def _on_library_action(self, act: Action) -> None:
        n = len(self.ui.books)
        if act == Action.UP and n > 0:
            self.ui.library_idx = (self.ui.library_idx - 1) % n
        elif act == Action.DOWN and n > 0:
            self.ui.library_idx = (self.ui.library_idx + 1) % n
        elif act == Action.OK and n > 0:
            self.ui.selected_book = self.ui.books[self.ui.library_idx]
            self.ui.start_modal_idx = 0
            self.ui.screen = "start_modal"
        elif act == Action.ACT_4 and self.player.snapshot.loaded:
            self.ui.screen = "playing"
        elif act == Action.ACT_5:
            self._refresh_library()
            self._toast(f"Found {len(self.ui.books)} book(s)")
        elif act == Action.ACT_6:
            self.ui.prev_screen = "library"
            self.ui.storage_idx = 0
            self.ui.screen = "storage"
        elif act == Action.ACT_7:
            self._open_bluetooth("library")
        elif act == Action.ACT_8:
            self.ui.prev_screen = "library"
            self.ui.settings_idx = 0
            self.ui.screen = "settings"
        elif act == Action.PLAY_PAUSE and self.player.snapshot.loaded:
            self.player.toggle_pause()
        elif act == Action.TAB:
            self.ui.prev_screen = "library"
            self.ui.screen = "lock"
            self.ui.lock_tab_pressed = False

    def _on_start_modal_action(self, act: Action) -> None:
        book = self.ui.selected_book
        if book is None:
            self.ui.screen = "library"
            return
        prog = self.state.get_progress(book.book_id)
        options = Renderer.get_start_modal_options(book, prog)
        n = len(options)

        if act == Action.UP:
            self.ui.start_modal_idx = (self.ui.start_modal_idx - 1) % n
        elif act == Action.DOWN:
            self.ui.start_modal_idx = (self.ui.start_modal_idx + 1) % n
        elif act == Action.BACK:
            self.ui.screen = "library"
        elif act == Action.OK:
            choice_id = options[self.ui.start_modal_idx][0]
            if choice_id == "chapters":
                book.ensure_chapters()
                self.ui.chapters_idx = prog.chapter_index if prog else 0
                self.ui.prev_screen = "start_modal"
                self.ui.screen = "chapters"
            else:
                self._start_book(book, mode=choice_id)

    def _start_book(self, book: Audiobook, *, mode: str, chapter_index: int | None = None) -> None:
        saved = self.state.get_progress(book.book_id)
        if self.player.fileno() is None:
            self._toast("Loading audio engine...", 3.0)
            self.render_frame()
        self.player.play_book(
            book,
            mode=mode,
            saved=saved,
            smart_rewind=self.state.settings.smart_rewind,
            default_speed=self.state.settings.default_speed,
            chapter_index=chapter_index,
        )
        self.ui.screen = "playing"
        if mode == "resume" and saved and saved.has_progress():
            self._toast(f"Resumed Ch {self.player.snapshot.chapter_index + 1}", 1.4)
        elif mode == "chapter_start":
            self._toast(f"Start of Ch {self.player.snapshot.chapter_index + 1}", 1.4)
        elif mode == "book_start":
            self._toast("Start of Book (Ch 1)", 1.4)

    def _on_playing_action(self, act: Action) -> None:
        step = self.state.settings.speed_step
        if act in (Action.OK, Action.PLAY_PAUSE):
            self.player.toggle_pause()
        elif act in (Action.LEFT, Action.ACT_4):
            self.player.seek_relative(-SKIP_BACK_SEC)
            self._toast(f"-{SKIP_BACK_SEC}s", 0.9)
        elif act in (Action.RIGHT, Action.ACT_5):
            self.player.seek_relative(+SKIP_FORWARD_SEC)
            self._toast(f"+{SKIP_FORWARD_SEC}s", 0.9)
        elif act in (Action.UP, Action.SPEED_UP):
            sp = self.player.adjust_speed(+step)
            self._toast(f"Speed {sp:.2f}x", 1.0)
        elif act in (Action.DOWN, Action.SPEED_DOWN):
            sp = self.player.adjust_speed(-step)
            self._toast(f"Speed {sp:.2f}x", 1.0)
        elif act == Action.ACT_6:
            # Cycle speed presets cleanly up to 3.0x
            cur = self.player.snapshot.speed
            nxt = next((p for p in SPEED_PRESETS if p > cur + 0.01), SPEED_PRESETS[0])
            sp = self.player.set_speed(nxt)
            self._toast(f"Speed {sp:.2f}x", 1.2)
        elif act == Action.ACT_7:
            book = self.player.snapshot.book
            if book is not None:
                book.ensure_chapters()
                self.ui.selected_book = book
                self.ui.chapters_idx = self.player.snapshot.chapter_index
                self.ui.prev_screen = "playing"
                self.ui.screen = "chapters"
        elif act == Action.ACT_8:
            self.ui.menu_idx = 0
            self.ui.prev_screen = "playing"
            self.ui.screen = "menu"
        elif act == Action.NEXT_CH:
            self.player.next_chapter()
            self._toast(f"Ch {self.player.snapshot.chapter_index + 1}", 1.0)
        elif act == Action.PREV_CH:
            self.player.prev_chapter()
            self._toast(f"Ch {self.player.snapshot.chapter_index + 1}", 1.0)
        elif act == Action.TAB:
            self.ui.prev_screen = "playing"
            self.ui.screen = "lock"
            self.ui.lock_tab_pressed = False
        elif act == Action.BACK:
            self._persist_current_position(flush=True)
            self.ui.screen = "library"

    def _on_chapters_action(self, act: Action) -> None:
        book = self.ui.selected_book or self.player.snapshot.book
        if book is None:
            self.ui.screen = "library"
            return
        chapters = book.ensure_chapters()
        n = len(chapters)
        if act == Action.UP and n > 0:
            self.ui.chapters_idx = (self.ui.chapters_idx - 1) % n
        elif act == Action.DOWN and n > 0:
            self.ui.chapters_idx = (self.ui.chapters_idx + 1) % n
        elif act == Action.OK and n > 0:
            if self.player.snapshot.loaded and self.player.snapshot.book and self.player.snapshot.book.book_id == book.book_id:
                self.player.jump_to_chapter(self.ui.chapters_idx, paused=False)
                self.ui.screen = "playing"
            else:
                self._start_book(book, mode="chapter_start", chapter_index=self.ui.chapters_idx)
        elif act == Action.BACK:
            self.ui.screen = self.ui.prev_screen

    def _on_menu_action(self, act: Action) -> None:
        items = Renderer.get_player_menu_items(self.ui, self.player.snapshot)
        n = len(items)
        if act == Action.UP:
            self.ui.menu_idx = (self.ui.menu_idx - 1) % n
        elif act == Action.DOWN:
            self.ui.menu_idx = (self.ui.menu_idx + 1) % n
        elif act == Action.BACK:
            self.ui.screen = "playing"
        elif act == Action.OK:
            choice = items[self.ui.menu_idx][0]
            if choice == "restart_ch":
                self.player.restart_chapter()
                self.ui.screen = "playing"
                self._toast("Restarted chapter")
            elif choice == "restart_book":
                self.player.restart_book()
                self.ui.screen = "playing"
                self._toast("Restarted book (Ch 1)")
            elif choice == "sleep_timer":
                self._cycle_sleep_timer()
            elif choice == "screen_off":
                self.ui.screen = "playing"
                self._enter_screen_sleep()
            elif choice == "bluetooth":
                self._open_bluetooth("menu")
            elif choice == "storage":
                self.ui.prev_screen = "menu"
                self.ui.storage_idx = 0
                self.ui.screen = "storage"
            elif choice == "settings":
                self.ui.prev_screen = "menu"
                self.ui.settings_idx = 0
                self.ui.screen = "settings"
            elif choice == "library":
                self._persist_current_position(flush=True)
                self.ui.screen = "library"

    def _cycle_sleep_timer(self) -> None:
        self._sleep_timer_idx = (self._sleep_timer_idx + 1) % len(SLEEP_TIMER_OPTIONS)
        opt = SLEEP_TIMER_OPTIONS[self._sleep_timer_idx]
        if opt == 0:
            self._sleep_deadline = None
            self._sleep_end_of_chapter = False
            self.ui.sleep_timer_label = ""
            self._toast("Sleep timer: Off")
        elif opt == -1:
            self._sleep_deadline = None
            self._sleep_end_of_chapter = True
            self.ui.sleep_timer_label = "EndCh"
            self._toast("Sleep: End of Chapter")
        else:
            self._sleep_end_of_chapter = False
            self._sleep_deadline = time.monotonic() + opt * 60.0
            self.ui.sleep_timer_label = f"{opt}m"
            self._toast(f"Sleep timer: {opt} min")

    def _open_bluetooth(self, return_to: str) -> None:
        self.ui.prev_screen = return_to
        self.ui.bt_idx = 0
        self.ui.bt_devices = self.audio_bt.list_devices()
        self.ui.audio_sinks = self.audio_bt.list_sinks()
        self.ui.bt_connected_name = self.audio_bt.refresh_bt_status()
        self.ui.screen = "bluetooth"

    def _on_bluetooth_action(self, act: Action) -> None:
        total = len(self.ui.bt_devices) + len(self.ui.audio_sinks)
        if act == Action.UP and total > 0:
            self.ui.bt_idx = (self.ui.bt_idx - 1) % total
        elif act == Action.DOWN and total > 0:
            self.ui.bt_idx = (self.ui.bt_idx + 1) % total
        elif act == Action.ACT_5:
            self._toast("Scanning Bluetooth (5s)...", 6.0)
            self.render_frame()
            ok, msg = self.audio_bt.scan_devices(5)
            self.ui.bt_devices = self.audio_bt.list_devices()
            self.ui.audio_sinks = self.audio_bt.list_sinks()
            self._toast(msg)
        elif act == Action.ACT_6:
            self.ui.bt_devices = self.audio_bt.list_devices()
            self.ui.audio_sinks = self.audio_bt.list_sinks()
            self.ui.bt_connected_name = self.audio_bt.refresh_bt_status()
            self._toast("Refreshed BT list")
        elif act == Action.OK and total > 0:
            if self.ui.bt_idx < len(self.ui.bt_devices):
                dev = self.ui.bt_devices[self.ui.bt_idx]
                if dev.connected:
                    _ok, msg = self.audio_bt.disconnect_device(dev)
                else:
                    self._toast(f"Connecting {dev.name[:12]}...", 4.0)
                    self.render_frame()
                    _ok, msg = self.audio_bt.connect_device(dev)
                self.ui.bt_devices = self.audio_bt.list_devices()
                self.ui.audio_sinks = self.audio_bt.list_sinks()
                self.ui.bt_connected_name = self.audio_bt.refresh_bt_status()
                self._toast(msg)
            else:
                sink = self.ui.audio_sinks[self.ui.bt_idx - len(self.ui.bt_devices)]
                ok = self.audio_bt.set_default_sink(sink.name)
                self.ui.audio_sinks = self.audio_bt.list_sinks()
                self._toast(f"Output: {sink.description}" if ok else "Switch failed")
        elif act == Action.BACK:
            self.ui.screen = self.ui.prev_screen

    def _on_storage_action(self, act: Action) -> None:
        item_count = 2 + max(1, len(self.ui.usb_drives))
        if act == Action.UP:
            self.ui.storage_idx = (self.ui.storage_idx - 1) % item_count
        elif act == Action.DOWN:
            self.ui.storage_idx = (self.ui.storage_idx + 1) % item_count
        elif act == Action.ACT_5:
            self._refresh_library()
            self._toast(f"Scanned {len(self.ui.books)} book(s)")
        elif act == Action.OK:
            if self.ui.storage_idx == 0:
                self._refresh_library()
                self._toast(f"Found {len(self.ui.books)} book(s)")
            elif self.ui.storage_idx == 1:
                _ok, msg = mount_unmounted_usb_partitions()
                self._refresh_library()
                self._toast(msg)
            elif self.ui.usb_drives and (self.ui.storage_idx - 2) < len(self.ui.usb_drives):
                drv = self.ui.usb_drives[self.ui.storage_idx - 2]
                # If playing a book from this USB drive, save & stop mpv first so unmount succeeds!
                if self.player.snapshot.book is not None and self.player.snapshot.book.source == "usb":
                    self._persist_current_position(flush=True)
                    self.player.stop()
                    self.player.snapshot.loaded = False
                _ok, msg = eject_usb_drive(drv)
                self._refresh_library()
                self._toast(msg)
        elif act == Action.BACK:
            self.ui.screen = self.ui.prev_screen

    def _on_settings_action(self, act: Action) -> None:
        n = 7
        if act == Action.UP:
            self.ui.settings_idx = (self.ui.settings_idx - 1) % n
        elif act == Action.DOWN:
            self.ui.settings_idx = (self.ui.settings_idx + 1) % n
        elif act == Action.BACK:
            self.state.save()
            self.ui.screen = self.ui.prev_screen
        elif act == Action.OK:
            s = self.state.settings
            if self.ui.settings_idx == 0:
                idx = SCREEN_TIMEOUT_OPTIONS.index(s.screen_timeout_sec) if s.screen_timeout_sec in SCREEN_TIMEOUT_OPTIONS else 0
                s.screen_timeout_sec = SCREEN_TIMEOUT_OPTIONS[(idx + 1) % len(SCREEN_TIMEOUT_OPTIONS)]
            elif self.ui.settings_idx == 1:
                s.pocket_lock_on_sleep = not s.pocket_lock_on_sleep
            elif self.ui.settings_idx == 2:
                s.speed_step = 0.05 if s.speed_step >= 0.09 else 0.10
            elif self.ui.settings_idx == 3:
                s.smart_rewind = not s.smart_rewind
            elif self.ui.settings_idx == 4:
                s.auto_pause_bt_disconnect = not s.auto_pause_bt_disconnect
            elif self.ui.settings_idx == 5:
                s.wifi_powersave = not s.wifi_powersave
                _ok, msg = set_wifi_powersave(s.wifi_powersave)
                self._toast(msg)
            elif self.ui.settings_idx == 6:
                self.ui.prev_screen = "settings"
                self.ui.screen = "help"
                return
            self.state.mark_dirty()
            self.state.save()

    def _on_help_action(self, act: Action) -> None:
        if act in (Action.BACK, Action.OK):
            self.ui.screen = self.ui.prev_screen
