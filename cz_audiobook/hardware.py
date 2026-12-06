"""CardputerZero hardware, Bluetooth headphone, and battery-saving helpers.

Design rule: zero background daemons or polling threads.
Every sysfs read or bluetoothctl/pactl call is short-lived and on-demand.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path


@dataclass
class BatteryInfo:
    percent: int | None = None
    charging: bool = False
    present: bool = False


@dataclass
class BluetoothDevice:
    mac: str
    name: str
    paired: bool = False
    connected: bool = False


@dataclass
class AudioSink:
    name: str
    description: str
    is_bluetooth: bool = False
    is_default: bool = False


def read_battery() -> BatteryInfo:
    """Read battery percentage from Linux power_supply sysfs (BQ27220 on CardputerZero)."""
    ps_root = Path("/sys/class/power_supply")
    if not ps_root.exists():
        return BatteryInfo()

    # Prefer fuel gauge / battery devices (bq27220, BAT0, battery)
    candidates: list[Path] = []
    try:
        for entry in sorted(ps_root.iterdir()):
            type_file = entry / "type"
            try:
                ptype = type_file.read_text().strip().lower()
            except OSError:
                continue
            if ptype == "battery":
                candidates.append(entry)
    except OSError:
        return BatteryInfo()

    for dev in candidates:
        cap_file = dev / "capacity"
        if not cap_file.exists():
            continue
        try:
            pct = int(cap_file.read_text().strip())
        except (OSError, ValueError):
            continue
        status_str = ""
        try:
            status_str = (dev / "status").read_text().strip().lower()
        except OSError:
            pass
        return BatteryInfo(
            percent=max(0, min(100, pct)),
            charging=(status_str in ("charging", "full")),
            present=True,
        )
    return BatteryInfo()


class BacklightController:
    """Controls the CardputerZero LCD backlight via /sys/class/backlight/*."""

    def __init__(self) -> None:
        self._dir: Path | None = self._find_backlight_dir()
        self._max_brightness: int = 255
        self._saved_brightness: int = 180
        self.is_sleeping: bool = False
        if self._dir is not None:
            self._max_brightness = self._read_int(self._dir / "max_brightness", 255)
            cur = self._read_int(self._dir / "brightness", self._max_brightness)
            self._saved_brightness = cur if cur > 0 else max(1, int(self._max_brightness * 0.7))

    @staticmethod
    def _find_backlight_dir() -> Path | None:
        root = Path("/sys/class/backlight")
        if not root.exists():
            return None
        try:
            entries = sorted(root.iterdir())
        except OSError:
            return None
        return entries[0] if entries else None

    @staticmethod
    def _read_int(path: Path, default: int) -> int:
        try:
            return int(path.read_text().strip())
        except (OSError, ValueError):
            return default

    def _write_val(self, filename: str, value: int) -> bool:
        if self._dir is None:
            return False
        target = self._dir / filename
        try:
            target.write_text(f"{value}\n")
            return True
        except OSError:
            return False

    def sleep(self) -> None:
        """Turn off display backlight to save battery while audio keeps playing."""
        if self.is_sleeping:
            return
        if self._dir is not None:
            cur = self._read_int(self._dir / "brightness", self._saved_brightness)
            if cur > 0:
                self._saved_brightness = cur
            self._write_val("brightness", 0)
            self._write_val("bl_power", 1)
        self.is_sleeping = True

    def wake(self) -> None:
        """Restore backlight brightness."""
        if not self.is_sleeping:
            return
        if self._dir is not None:
            self._write_val("bl_power", 0)
            restore = max(1, min(self._max_brightness, self._saved_brightness))
            self._write_val("brightness", restore)
        self.is_sleeping = False

    def adjust(self, step_pct: int) -> int | None:
        """Adjust brightness by +/- step_pct (for fn+U / fn+I)."""
        if self._dir is None:
            return None
        if self.is_sleeping:
            self.wake()
        cur = self._read_int(self._dir / "brightness", self._saved_brightness)
        delta = max(1, int(round(self._max_brightness * abs(step_pct) / 100.0)))
        if step_pct < 0:
            delta = -delta
        new_val = max(1, min(self._max_brightness, cur + delta))
        self._saved_brightness = new_val
        self._write_val("brightness", new_val)
        return int(round((new_val / max(1, self._max_brightness)) * 100))


class AudioBluetoothManager:
    """On-demand Bluetooth headphone & PulseAudio/PipeWire sink manager."""

    _DEV_RE = re.compile(r"Device\s+([0-9A-Fa-f:]{17})\s+(.+)")

    def __init__(self) -> None:
        self.has_bluetoothctl = bool(shutil.which("bluetoothctl"))
        self.has_pactl = bool(shutil.which("pactl"))
        self.bt_connected_name: str = ""
        self._last_bt_sink: str = ""

    def _run(self, cmd: list[str], timeout: float = 5.0) -> tuple[int, str]:
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
            return proc.returncode, (proc.stdout or "") + (proc.stderr or "")
        except (OSError, subprocess.SubprocessError) as exc:
            return 1, str(exc)

    def list_sinks(self) -> list[AudioSink]:
        if not self.has_pactl:
            return []
        _, default_out = self._run(["pactl", "get-default-sink"], timeout=2.0)
        default_name = default_out.strip()
        rc, out = self._run(["pactl", "list", "short", "sinks"], timeout=2.0)
        if rc != 0:
            return []
        sinks: list[AudioSink] = []
        for line in out.splitlines():
            parts = line.split("\t")
            if len(parts) < 2:
                continue
            name = parts[1].strip()
            is_bt = "bluez" in name.lower()
            desc = "Bluetooth" if is_bt else "Speaker / 3.5mm"
            sinks.append(
                AudioSink(
                    name=name,
                    description=desc,
                    is_bluetooth=is_bt,
                    is_default=(name == default_name),
                )
            )
        return sinks

    def set_default_sink(self, sink_name: str) -> bool:
        if not self.has_pactl:
            return False
        rc, _ = self._run(["pactl", "set-default-sink", sink_name], timeout=2.0)
        if rc != 0:
            return False
        # Move any active mpv audio streams onto the new sink immediately
        rc2, out = self._run(["pactl", "list", "short", "sink-inputs"], timeout=2.0)
        if rc2 == 0:
            for line in out.splitlines():
                parts = line.split("\t")
                if parts and parts[0].strip().isdigit():
                    self._run(["pactl", "move-sink-input", parts[0].strip(), sink_name], timeout=2.0)
        return True

    def adjust_system_volume(self, delta_pct: int) -> int | None:
        """Adjust default PulseAudio sink volume (matches CardputerZero Music app)."""
        if not self.has_pactl:
            return None
        sign = f"+{delta_pct}%" if delta_pct >= 0 else f"{delta_pct}%"
        self._run(["pactl", "set-sink-volume", "@DEFAULT_SINK@", sign], timeout=2.0)
        rc, out = self._run(["pactl", "get-sink-volume", "@DEFAULT_SINK@"], timeout=2.0)
        if rc == 0:
            m = re.search(r"(\d+)%", out)
            if m:
                return min(150, int(m.group(1)))
        return None

    def toggle_system_mute(self) -> bool | None:
        if not self.has_pactl:
            return None
        self._run(["pactl", "set-sink-mute", "@DEFAULT_SINK@", "toggle"], timeout=2.0)
        rc, out = self._run(["pactl", "get-sink-mute", "@DEFAULT_SINK@"], timeout=2.0)
        if rc == 0:
            return "yes" in out.lower()
        return None

    def refresh_bt_status(self) -> str:
        """Return currently connected BT device name (empty if none)."""
        if not self.has_bluetoothctl:
            self.bt_connected_name = ""
            return ""
        # BlueZ >= 5.65 supports `devices Connected`
        rc, out = self._run(["bluetoothctl", "devices", "Connected"], timeout=2.0)
        if rc == 0:
            for line in out.splitlines():
                m = self._DEV_RE.search(line)
                if m:
                    self.bt_connected_name = m.group(2).strip()
                    return self.bt_connected_name
        # Track active bluez sink if available
        sinks = self.list_sinks()
        bt_sinks = [s for s in sinks if s.is_bluetooth]
        if bt_sinks:
            self._last_bt_sink = bt_sinks[0].name
            if not self.bt_connected_name:
                self.bt_connected_name = "BT Audio"
            return self.bt_connected_name
        self.bt_connected_name = ""
        return ""

    def check_bt_disconnected(self) -> bool:
        """Lightweight check: returns True if a previously connected BT sink vanished."""
        if not self._last_bt_sink or not self.has_pactl:
            return False
        sinks = self.list_sinks()
        still_there = any(s.name == self._last_bt_sink for s in sinks)
        if not still_there:
            self._last_bt_sink = ""
            self.bt_connected_name = ""
            return True
        return False

    def list_devices(self) -> list[BluetoothDevice]:
        """List paired/known Bluetooth devices via bluetoothctl."""
        if not self.has_bluetoothctl:
            return []
        paired_macs: set[str] = set()
        connected_macs: set[str] = set()
        devices: dict[str, BluetoothDevice] = {}

        rc, out = self._run(["bluetoothctl", "devices", "Paired"], timeout=2.5)
        if rc != 0:
            rc, out = self._run(["bluetoothctl", "paired-devices"], timeout=2.5)
        if rc == 0:
            for line in out.splitlines():
                m = self._DEV_RE.search(line)
                if m:
                    mac, name = m.group(1), m.group(2).strip()
                    paired_macs.add(mac)
                    devices[mac] = BluetoothDevice(mac=mac, name=name, paired=True)

        rc_c, out_c = self._run(["bluetoothctl", "devices", "Connected"], timeout=2.5)
        if rc_c == 0:
            for line in out_c.splitlines():
                m = self._DEV_RE.search(line)
                if m:
                    mac, name = m.group(1), m.group(2).strip()
                    connected_macs.add(mac)
                    if mac in devices:
                        devices[mac].connected = True
                    else:
                        devices[mac] = BluetoothDevice(mac=mac, name=name, paired=True, connected=True)

        # Also include any recently discovered devices
        rc_a, out_a = self._run(["bluetoothctl", "devices"], timeout=2.5)
        if rc_a == 0:
            for line in out_a.splitlines():
                m = self._DEV_RE.search(line)
                if m:
                    mac, name = m.group(1), m.group(2).strip()
                    if mac not in devices:
                        devices[mac] = BluetoothDevice(
                            mac=mac,
                            name=name,
                            paired=(mac in paired_macs),
                            connected=(mac in connected_macs),
                        )

        result = list(devices.values())
        result.sort(key=lambda d: (not d.connected, not d.paired, d.name.lower()))
        return result

    def scan_devices(self, duration_sec: int = 5) -> tuple[bool, str]:
        """Run a brief Bluetooth scan so nearby headphones appear in list_devices()."""
        if not self.has_bluetoothctl:
            return False, "bluetoothctl not found"
        self._run(["bluetoothctl", "power", "on"], timeout=3.0)
        rc, out = self._run(["bluetoothctl", "--timeout", str(duration_sec), "scan", "on"], timeout=duration_sec + 3.0)
        if rc == 0 or "Discovery" in out:
            return True, "Scan complete"
        return False, "BT scan failed"

    def connect_device(self, dev: BluetoothDevice) -> tuple[bool, str]:
        """Pair (if needed), trust, connect, and route audio to a Bluetooth device."""
        if not self.has_bluetoothctl:
            return False, "bluetoothctl not found"
        self._run(["bluetoothctl", "power", "on"], timeout=3.0)
        if not dev.paired:
            self._run(["bluetoothctl", "pair", dev.mac], timeout=10.0)
        self._run(["bluetoothctl", "trust", dev.mac], timeout=3.0)
        rc, out = self._run(["bluetoothctl", "connect", dev.mac], timeout=10.0)
        if rc == 0 or "Connection successful" in out:
            self.bt_connected_name = dev.name
            # Route PulseAudio to the newly connected bluez sink if present
            for sink in self.list_sinks():
                if sink.is_bluetooth:
                    self._last_bt_sink = sink.name
                    self.set_default_sink(sink.name)
                    break
            return True, f"Connected: {dev.name[:16]}"
        return False, f"Connect failed"

    def disconnect_device(self, dev: BluetoothDevice) -> tuple[bool, str]:
        if not self.has_bluetoothctl:
            return False, "bluetoothctl not found"
        rc, _ = self._run(["bluetoothctl", "disconnect", dev.mac], timeout=5.0)
        if rc == 0:
            self._last_bt_sink = ""
            self.bt_connected_name = ""
            return True, f"Disconnected"
        return False, "Disconnect failed"


def set_wifi_powersave(enabled: bool) -> tuple[bool, str]:
    """Toggle Wi-Fi power_save mode via `iw` (saves power when offline/idle)."""
    if shutil.which("iw"):
        mode = "on" if enabled else "off"
        for cmd in (["iw", "dev", "wlan0", "set", "power_save", mode], ["sudo", "-n", "iw", "dev", "wlan0", "set", "power_save", mode]):
            if shutil.which(cmd[0]):
                proc = subprocess.run(cmd, capture_output=True, text=True, timeout=3, check=False)
                if proc.returncode == 0:
                    return True, f"Wi-Fi PS: {mode.upper()}"
    return False, "Wi-Fi PS unsupported"
