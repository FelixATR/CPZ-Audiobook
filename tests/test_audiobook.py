"""Automated tests for cz-audiobook:
- Atomic JSON persistence & corruption fallback
- MicroSD + USB flash drive scanning & stable fingerprinting across remount paths
- Start options UI: Resume / Play from start of chapter / Play from start of book
- Speed control up to 3.0x (and >= 2.5x)
- Battery-saving screen sleep (0 redraws when asleep) & pocket lock + BT AVRCP passthrough
- RGB565 conversion correctness (zero-NumPy path)
- Full 320x170 UI rendering of every screen
"""

from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path

from PIL import Image

from cz_audiobook.app import AudiobookApp
from cz_audiobook.config import SCREEN_H, SCREEN_W, SPEED_MAX
from cz_audiobook.display import HeadlessDisplay, rgb_image_to_rgb565
from cz_audiobook.hardware import AudioBluetoothManager, BacklightController, BatteryInfo, BluetoothDevice
from cz_audiobook.input_evdev import Action, DummyInput, InputEvent
from cz_audiobook.library import Audiobook, Chapter, LibraryScanner, compute_book_fingerprint
from cz_audiobook.player import MpvPlayer
from cz_audiobook.state import StateStore


class FakeMpvPlayer(MpvPlayer):
    """In-memory mock of MpvPlayer for deterministic testing without spawning mpv."""

    def __init__(self, **kwargs):
        super().__init__(mpv_bin="", **kwargs)
        self.load_calls: list[tuple[str, float, float]] = []

    def start(self) -> bool:
        self.snapshot.error = ""
        return True

    def _load_file(self, path: Path, *, seek_to: float = 0.0, speed: float | None = None, paused: bool = False) -> None:
        self._raw_time_pos = seek_to
        self.snapshot.paused = paused
        if speed is not None:
            self.snapshot.speed = round(speed, 2)
        self.load_calls.append((path.name, round(seek_to, 2), self.snapshot.speed))


class FakeBacklight(BacklightController):
    def __init__(self):
        self._dir = None
        self._max_brightness = 255
        self._saved_brightness = 200
        self.is_sleeping = False
        self.sleep_count = 0
        self.wake_count = 0

    def sleep(self) -> None:
        if not self.is_sleeping:
            self.is_sleeping = True
            self.sleep_count += 1

    def wake(self) -> None:
        if self.is_sleeping:
            self.is_sleeping = False
            self.wake_count += 1


class AudiobookTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.sd_dir = self.root / "sd_audiobooks"
        self.usb_root = self.root / "usb_media"
        self.sd_dir.mkdir()
        self.usb_root.mkdir()

        # Create a multi-file folder audiobook on SD
        dune_dir = self.sd_dir / "Dune"
        dune_dir.mkdir()
        for i in (1, 2, 10):
            (dune_dir / f"Chapter {i}.mp3").write_bytes(f"fake-mp3-ch-{i}".encode() * 200)

        # Create a single-file .m4b audiobook on a simulated USB flash drive
        usb_drive = self.usb_root / "MY_USB"
        (usb_drive / "Audiobooks").mkdir(parents=True)
        (usb_drive / "Audiobooks" / "Project_Hail_Mary.m4b").write_bytes(b"fake-m4b-data" * 500)

        self.state_file = self.root / "progress.json"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_atomic_json_state_persistence_and_backup_recovery(self) -> None:
        store = StateStore(self.state_file)
        store.update_progress(
            "dune_1234",
            title="Dune",
            source="sd",
            chapter_index=4,
            chapter_title="Chapter 5",
            chapter_pos=742.5,
            chapter_duration=1800.0,
            total_chapters=20,
            speed=2.50,
            flush=True,
        )
        self.assertTrue(self.state_file.exists())

        # Verify pure human-readable JSON (no binary DB)
        raw = json.loads(self.state_file.read_text(encoding="utf-8"))
        self.assertEqual(raw["books"]["dune_1234"]["chapter_index"], 4)
        self.assertEqual(raw["books"]["dune_1234"]["chapter_pos"], 742.5)
        self.assertEqual(raw["books"]["dune_1234"]["speed"], 2.5)

        # Reload in fresh StateStore
        store2 = StateStore(self.state_file)
        prog = store2.get_progress("dune_1234")
        self.assertIsNotNone(prog)
        self.assertEqual(prog.chapter_index, 4)
        self.assertEqual(prog.chapter_pos, 742.5)
        self.assertEqual(prog.speed, 2.5)
        self.assertEqual(prog.chapter_summary(), "Ch 5 · 12:22")

        # Write a second time so .bak exists, then corrupt main file and verify recovery
        store2.update_progress(
            "dune_1234",
            title="Dune",
            source="sd",
            chapter_index=5,
            chapter_title="Chapter 6",
            chapter_pos=10.0,
            flush=True,
        )
        self.state_file.write_text("{corrupted", encoding="utf-8")
        store3 = StateStore(self.state_file)
        self.assertIsNotNone(store3.get_progress("dune_1234"))

    def test_sd_and_usb_scan_and_stable_usb_remount_id(self) -> None:
        scanner = LibraryScanner(sd_dirs=[self.sd_dir], usb_mount_roots=[self.usb_root])
        books = scanner.scan()
        self.assertEqual(len(books), 2)
        by_title = {b.title: b for b in books}
        self.assertIn("Dune", by_title)
        self.assertIn("Project Hail Mary", by_title)
        self.assertEqual(by_title["Dune"].source, "sd")
        self.assertEqual(by_title["Project Hail Mary"].source, "usb")

        # Natural chapter sorting: Chapter 1, Chapter 2, Chapter 10 (NOT 1, 10, 2)
        chs = by_title["Dune"].ensure_chapters()
        self.assertEqual([c.title for c in chs], ["Chapter 1", "Chapter 2", "Chapter 10"])

        # Move USB drive to a completely different mount path -> fingerprint must stay identical!
        old_id = by_title["Project Hail Mary"].book_id
        other_usb = self.root / "usb_media_2" / "RENAMED_MOUNT" / "Audiobooks"
        other_usb.mkdir(parents=True)
        moved = other_usb / "Project_Hail_Mary.m4b"
        moved.write_bytes(b"fake-m4b-data" * 500)
        new_id = compute_book_fingerprint("Project Hail Mary", [moved])
        self.assertEqual(old_id, new_id)

    def test_start_options_resume_chapter_start_and_book_start(self) -> None:
        scanner = LibraryScanner(sd_dirs=[self.sd_dir], usb_mount_roots=[self.usb_root])
        store = StateStore(self.state_file)
        display = HeadlessDisplay()
        inp = DummyInput()
        player = FakeMpvPlayer()
        app = AudiobookApp(
            display,
            inp,
            state_store=store,
            scanner=scanner,
            player=player,
            backlight=FakeBacklight(),
        )
        dune = [b for b in app.ui.books if b.title == "Dune"][0]

        # Seed saved progress: Chapter 2 (index 1), 120s in, 2.5x speed
        store.update_progress(
            dune.book_id,
            title=dune.title,
            source="sd",
            chapter_index=1,
            chapter_title="Chapter 2",
            chapter_pos=120.0,
            total_chapters=3,
            speed=2.50,
            flush=True,
        )
        app.ui.progress_map = store.books

        # Select Dune -> should open Start Options modal with Resume, Start of chapter, Start of book
        app.ui.library_idx = app.ui.books.index(dune)
        app.handle_event(InputEvent(Action.OK))
        self.assertEqual(app.ui.screen, "start_modal")

        opts = app.renderer.get_start_modal_options(dune, store.get_progress(dune.book_id))
        opt_ids = [o[0] for o in opts]
        self.assertEqual(opt_ids, ["resume", "chapter_start", "book_start", "chapters"])

        # 1) Choose "Resume" (index 0) -> Ch 2 at 117.0s (3s smart rewind), speed 2.5x
        app.handle_event(InputEvent(Action.OK))
        self.assertEqual(app.ui.screen, "playing")
        self.assertEqual(player.load_calls[-1], ("Chapter 2.mp3", 117.0, 2.5))

        # Go back to modal -> 2) Choose "Play from start of chapter" (index 1) -> Ch 2 at 0.0s
        app.handle_event(InputEvent(Action.BACK))
        app.handle_event(InputEvent(Action.OK))
        app.handle_event(InputEvent(Action.DOWN))
        app.handle_event(InputEvent(Action.OK))
        self.assertEqual(player.load_calls[-1], ("Chapter 2.mp3", 0.0, 2.5))

        # Re-seed Ch 2 progress, then 3) Choose "Play from start of book" (index 2) -> Ch 1 at 0.0s
        store.update_progress(
            dune.book_id, title=dune.title, source="sd", chapter_index=1, chapter_title="Chapter 2",
            chapter_pos=90.0, total_chapters=3, speed=2.5, flush=True,
        )
        app.handle_event(InputEvent(Action.BACK))
        app.handle_event(InputEvent(Action.OK))
        app.handle_event(InputEvent(Action.DOWN))
        app.handle_event(InputEvent(Action.DOWN))
        app.handle_event(InputEvent(Action.OK))
        self.assertEqual(player.load_calls[-1], ("Chapter 1.mp3", 0.0, 2.5))

    def test_speed_control_up_to_3x_and_battery_sleep_lock(self) -> None:
        scanner = LibraryScanner(sd_dirs=[self.sd_dir], usb_mount_roots=[self.usb_root])
        store = StateStore(self.state_file)
        display = HeadlessDisplay()
        inp = DummyInput()
        player = FakeMpvPlayer()
        bl = FakeBacklight()
        app = AudiobookApp(display, inp, state_store=store, scanner=scanner, player=player, backlight=bl)

        # Start playing first book
        app.handle_event(InputEvent(Action.OK))
        app.handle_event(InputEvent(Action.OK))
        self.assertEqual(app.ui.screen, "playing")

        # Speed up past 2.5x up to 3.0x
        player.set_speed(2.75)
        self.assertEqual(player.snapshot.speed, 2.75)
        player.adjust_speed(+0.5)
        self.assertEqual(player.snapshot.speed, SPEED_MAX)  # 3.0x

        # Enter screen sleep -> backlight turns off, display blanks, pocket lock active
        app._enter_screen_sleep()
        self.assertTrue(bl.is_sleeping)
        self.assertTrue(display.is_blanked)
        self.assertEqual(app.ui.screen, "lock")

        # BT AVRCP play/pause works even while sleeping & locked!
        self.assertFalse(player.snapshot.paused)
        app.handle_event(InputEvent(Action.PLAY_PAUSE, from_bt_media=True))
        self.assertTrue(player.snapshot.paused)
        self.assertTrue(bl.is_sleeping)  # stays asleep to save battery!

        # Regular key wakes screen into pocket lock, then TAB + ENTER unlocks
        app.handle_event(InputEvent(Action.OK))
        self.assertFalse(bl.is_sleeping)
        self.assertEqual(app.ui.screen, "lock")
        app.handle_event(InputEvent(Action.TAB))
        app.handle_event(InputEvent(Action.OK))
        self.assertEqual(app.ui.screen, "playing")

    def test_rgb565_conversion_and_all_screens_render_320x170(self) -> None:
        # Pure red (255,0,0) -> 0xF800 little-endian = b"\x00\xf8"
        red = Image.new("RGB", (2, 1), (255, 0, 0))
        self.assertEqual(rgb_image_to_rgb565(red), b"\x00\xf8\x00\xf8")

        scanner = LibraryScanner(sd_dirs=[self.sd_dir], usb_mount_roots=[self.usb_root])
        store = StateStore(self.state_file)
        display = HeadlessDisplay()
        player = FakeMpvPlayer()
        app = AudiobookApp(display, DummyInput(), state_store=store, scanner=scanner, player=player, backlight=FakeBacklight())
        app.ui.battery = BatteryInfo(percent=78, charging=False, present=True)
        app.ui.bt_connected_name = "AirPods Pro"
        app.ui.bt_devices = [BluetoothDevice("AA:BB:CC:DD:EE:FF", "AirPods Pro", paired=True, connected=True)]

        dune = [b for b in app.ui.books if b.title == "Dune"][0]
        store.update_progress(
            dune.book_id, title="Dune", source="sd", chapter_index=1, chapter_title="Chapter 2",
            chapter_pos=345.0, chapter_duration=1200.0, total_chapters=3, speed=2.25, flush=True,
        )
        app.ui.progress_map = store.books
        app.ui.selected_book = dune
        player.play_book(dune, mode="resume", saved=store.get_progress(dune.book_id))
        player.snapshot.chapter_duration = 1200.0
        player.snapshot.chapter_pos = 345.0

        for scr in ("library", "start_modal", "playing", "chapters", "menu", "bluetooth", "storage", "settings", "lock", "help"):
            app.ui.screen = scr
            app.render_frame(time.monotonic())
            self.assertIsNotNone(display.last_image)
            self.assertEqual(display.last_image.size, (SCREEN_W, SCREEN_H))

    def test_m4b_chpl_embedded_chapters_and_start_modes(self) -> None:
        """Build a valid MP4/M4B moov/udta/chpl atom and test pure-Python chapter parsing + start modes."""
        import struct

        def make_box(btype: bytes, payload: bytes) -> bytes:
            return struct.pack(">I4s", 8 + len(payload), btype) + payload

        entries = [(0.0, "Prologue"), (300.0, "Chapter 1: Wake Up"), (950.0, "Chapter 2: The Lab")]
        chpl_body = bytearray(b"\x01\x00\x00\x00\x00\x00\x00\x00")  # version=1, flags=0, reserved=0
        chpl_body.append(len(entries))
        for start_s, title in entries:
            tbytes = title.encode("utf-8")
            chpl_body.extend(struct.pack(">Q", int(start_s * 10_000_000)))
            chpl_body.append(len(tbytes))
            chpl_body.extend(tbytes)

        m4b_bytes = make_box(b"moov", make_box(b"udta", make_box(b"chpl", bytes(chpl_body))))
        m4b_path = self.sd_dir / "Sample_M4B.m4b"
        m4b_path.write_bytes(m4b_bytes)

        scanner = LibraryScanner(sd_dirs=[self.sd_dir], usb_mount_roots=[])
        books = scanner.scan()
        m4b_book = [b for b in books if b.title == "Sample M4B"][0]
        self.assertTrue(m4b_book.is_single_file)

        chapters = m4b_book.ensure_chapters()
        self.assertEqual([c.title for c in chapters], ["Prologue", "Chapter 1: Wake Up", "Chapter 2: The Lab"])
        self.assertEqual([c.start_sec for c in chapters], [0.0, 300.0, 950.0])
        self.assertEqual(chapters[1].duration, 650.0)

        # Verify Resume, Start of Chapter, and Start of Book on M4B embedded chapters
        store = StateStore(self.state_file)
        saved = store.update_progress(
            m4b_book.book_id,
            title=m4b_book.title,
            source="sd",
            chapter_index=1,
            chapter_title="Chapter 1: Wake Up",
            chapter_pos=120.0,
            book_pos=420.0,
            total_chapters=3,
            speed=2.50,
            flush=True,
        )
        player = FakeMpvPlayer()

        # Resume -> 300.0 + (120.0 - 3.0 smart rewind) = 417.0s
        player.play_book(m4b_book, mode="resume", saved=saved, smart_rewind=True)
        self.assertEqual(player.load_calls[-1], ("Sample_M4B.m4b", 417.0, 2.5))

        # Play from start of chapter -> Chapter 1 start = 300.0s
        player.play_book(m4b_book, mode="chapter_start", saved=saved)
        self.assertEqual(player.load_calls[-1], ("Sample_M4B.m4b", 300.0, 2.5))

        # Play from start of book -> 0.0s
        player.play_book(m4b_book, mode="book_start", saved=saved)
        self.assertEqual(player.load_calls[-1], ("Sample_M4B.m4b", 0.0, 2.5))


if __name__ == "__main__":
    unittest.main()
