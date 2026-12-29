"""
run_log.py

Log files of the rig software. Every run gets its own folder:

    logs/<date>_<time>[_<label>]/
        frames.csv            one row per camera frame (zed_ndi_streamer.py)
        system.csv            one row per second: temperatures, power, clocks
        clock_requests.csv    one row per time request (zed_clock_responder.py)
        settings.json         software versions and settings of the run
        kernel_messages.txt   USB and power messages of the Linux kernel, written
                              when the streamer is stopped with Ctrl+C and the
                              user may read the kernel log

The columns are described in the README, section "Log files".

Cost
----
The camera loop only places a row in a list in memory. A separate thread writes
the rows once per second, so a slow disk never delays a frame. The system
values are read by another thread. If the log folder cannot be created, the rig
runs without logs.
"""

import collections
import csv
import json
import os
import re
import subprocess
import threading
import time
from datetime import datetime
from pathlib import Path

DEFAULT_LOG_ROOT = Path(__file__).resolve().parent.parent / "logs"

# Interval between two writes to the disk, in seconds.
WRITE_INTERVAL_S = 1.0

# Interval between two rows of system.csv, in seconds.
SYSTEM_INTERVAL_S = 1.0

# Kernel messages worth keeping when frames are lost.
KERNEL_PATTERN = re.compile(
    r"usb|xhci|uvc|over-?current|under-?voltage|throttl|thermal|soctherm", re.IGNORECASE
)


def time_text(unix_ns):
    """Local time of the Jetson with milliseconds."""
    moment = datetime.fromtimestamp(unix_ns / 1e9)
    return moment.strftime("%Y-%m-%d %H:%M:%S.") + f"{moment.microsecond // 1000:03d}"


def create_run_folder(log_dir):
    """Creates the folder of this run. log_dir is given by start_rig.sh, so that
    both programs use the same folder. None: a new folder below logs/.
    Returns None if the folder cannot be created."""
    folder = Path(log_dir) if log_dir else DEFAULT_LOG_ROOT / datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    try:
        folder.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        print(f"[WARN] No log files: {error}")
        return None
    return folder


class CsvLog:
    """CSV file written by its own thread.

    add() takes a dictionary with the column names as keys and returns
    immediately. With delay_s, a row is written only after that time, so that
    other threads can still fill in values that are known later. Missing values
    become empty cells. Without a folder, all calls do nothing."""

    def __init__(self, folder, name, columns, delay_s=0.0):
        self._rows = collections.deque()
        self._delay_s = delay_s
        self._stop = threading.Event()
        self._thread = None
        if folder is None:
            return
        try:
            self._file = open(folder / name, "w", newline="", encoding="utf-8")
        except OSError as error:
            print(f"[WARN] {name} is not written: {error}")
            return
        self._writer = csv.DictWriter(self._file, fieldnames=columns)
        self._writer.writeheader()
        self._file.flush()
        self._thread = threading.Thread(target=self._run, name=name, daemon=True)
        self._thread.start()

    def add(self, row):
        if self._thread is not None:
            self._rows.append((time.monotonic() + self._delay_s, row))

    def close(self):
        """Writes all remaining rows and closes the file."""
        if self._thread is not None:
            self._stop.set()
            self._thread.join()
            self._thread = None

    def _run(self):
        try:
            while not self._stop.wait(WRITE_INTERVAL_S):
                self._write(time.monotonic())
            self._write(float("inf"))
        except OSError as error:
            print(f"[WARN] Writing {self._file.name} stopped: {error}")
        finally:
            self._file.close()

    def _write(self, now):
        while self._rows and self._rows[0][0] <= now:
            self._writer.writerow(self._rows.popleft()[1])
        self._file.flush()


def _read_text(path):
    """Content of a small system file, or None if it cannot be read. Read with
    os.read, because sensors that are switched off answer "try again later",
    which the file objects of Python do not handle."""
    try:
        handle = os.open(path, os.O_RDONLY)
        try:
            return os.read(handle, 4096).decode("utf-8", "replace").strip() or None
        finally:
            os.close(handle)
    except OSError:
        return None


def _column(text):
    return re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")


def find_system_sensors():
    """Returns {column name: (file, factor)} for the sensors of this computer.
    Boards name their sensors differently, so the names come from the system."""
    sensors = {}
    for zone in sorted(Path("/sys/class/thermal").glob("thermal_zone*")):
        name = _read_text(zone / "type")
        if name and _read_text(zone / "temp") is not None:
            sensors[f"temperature_{_column(name.replace('-thermal', ''))}_celsius"] = (zone / "temp", 1e-3)
    for monitor in sorted(Path("/sys/class/hwmon").glob("hwmon*")):
        chip = _read_text(monitor / "name") or ""
        if chip.startswith("ina"):
            for label_file in sorted(monitor.glob("in*_label")):
                name = _read_text(label_file)
                number = re.sub(r"\D", "", label_file.name)
                if not name or not name.lower().startswith("v"):
                    continue
                for file, quantity in ((f"in{number}_input", "voltage_{}_volts"), (f"curr{number}_input", "current_{}_amperes")):
                    if _read_text(monitor / file) is not None:
                        sensors[quantity.format(_column(name))] = (monitor / file, 1e-3)
        for counter in sorted(monitor.glob("oc*_event_cnt")):
            number = re.sub(r"\D", "", counter.name)
            sensors[f"over_current_events_{number}_since_boot"] = (counter, 1)
    for device in sorted(Path("/sys/class/devfreq").glob("*gpu*")) + sorted(Path("/sys/class/devfreq").glob("*ga10b*")):
        if "gpu_clock_megahertz" not in sensors and _read_text(device / "cur_freq") is not None:
            sensors["gpu_clock_megahertz"] = (device / "cur_freq", 1e-6)
    cpu = "/sys/devices/system/cpu/cpu0/cpufreq/scaling_cur_freq"
    if _read_text(cpu) is not None:
        sensors["cpu_clock_megahertz"] = (cpu, 1e-3)
    return sensors


class SystemLog:
    """Writes system.csv from its own thread. If the sensors cannot be read, the
    rig runs without this file."""

    def __init__(self, folder):
        self._stop = threading.Event()
        self._thread = None
        if folder is None:
            return
        try:
            self._sensors = find_system_sensors()
        except Exception as error:  # the log must never stop the rig
            print(f"[WARN] system.csv is not written: {error!r}")
            return
        columns = ["time", "processor_load_average_1_minute"] + list(self._sensors)
        self._log = CsvLog(folder, "system.csv", columns)
        self._thread = threading.Thread(target=self._run, name="system log", daemon=True)
        self._thread.start()

    def _run(self):
        while not self._stop.wait(SYSTEM_INTERVAL_S):
            row = {
                "time": time_text(time.time_ns()),
                "processor_load_average_1_minute": round(os.getloadavg()[0], 2),
            }
            for name, (path, factor) in self._sensors.items():
                try:
                    row[name] = round(int(_read_text(path)) * factor, 3)
                except (TypeError, ValueError):
                    pass  # the sensor gave no value this time
            self._log.add(row)

    def close(self):
        if self._thread is not None:
            self._stop.set()
            self._thread.join()
            self._thread = None
            self._log.close()


def write_settings(folder, settings):
    if folder is None:
        return
    try:
        with open(folder / "settings.json", "w", encoding="utf-8") as handle:
            json.dump(settings, handle, indent=2, default=str)
    except OSError as error:
        print(f"[WARN] settings.json is not written: {error}")


def write_kernel_messages(folder, start_unix_s):
    """Stores the USB and power messages of the kernel since start_unix_s."""
    if folder is None:
        return
    command = ["journalctl", "-k", "--no-pager", "-o", "short-iso-precise", "--since", f"@{int(start_unix_s)}"]
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=5)
        lines = [line for line in result.stdout.splitlines() if KERNEL_PATTERN.search(line)]
        text = "\n".join(lines) if lines else "No USB or power messages found."
        if result.returncode != 0 or "not seeing messages" in result.stderr:
            text += "\n\nThe kernel log may be incomplete for this user:\n" + result.stderr.strip()
        (folder / "kernel_messages.txt").write_text(text + "\n", encoding="utf-8")
    except (OSError, subprocess.SubprocessError) as error:
        print(f"[WARN] kernel_messages.txt is not written: {error}")
