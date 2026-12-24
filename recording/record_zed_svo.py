#!/usr/bin/env python3
"""
record_zed_svo.py
=================
Headless ZED 2i recorder for the spatial-calibration datasets.

Purpose
-------
Records an SVO2 file from the ZED 2i with MANUAL exposure, gain and white
balance, so that a short exposure time (little motion blur) can be forced.
Automatic exposure lengthens the exposure in dim rooms. The matching plate
video is recorded separately, by the workstation that receives the plate
camera signal.

A web page shows the live left image and the recorder status, and provides the
controls. The preview image carries the detected board corners, the camera
settings, the recording state and a luma histogram. These drawings exist in the
preview only, never in the recorded SVO.

Run on the Jetson (over SSH, preferably inside tmux). The ZED camera can be
opened by only one process at a time, so the rig streamer must be stopped
first.

    python3 recording/record_zed_svo.py --exposure-ms 4 --gain 30 --wb 4500

Web page (from any machine on the same network, no authentication):

    http://<jetson-ip>:8080

Exposure model
--------------
For the ZED 2i, VIDEO_SETTINGS.EXPOSURE is not a time. It is a percentage
(0-100) mapped linearly onto the range 0.17072 ms ... maximum, where the
maximum depends on the frame rate (19.97 ms at 15/30 fps, 10.84072 ms at
60 fps, 10.106624 ms at 100 fps). A requested time in milliseconds is converted
to the nearest integer percentage, and the exposure time that is actually
applied is reported. One percentage step is about 0.2 ms at 30 fps.

Board detection
---------------
The number of detected ChArUco corners, the marker resolution in pixels per
module, the board distance and the board tilt are reported, so that a pose can
be judged usable before it is recorded. Every detected corner is marked with a
dot on the preview. Dots and board line are green when at least half of the
corners are detected, orange below that, and red below --min-corners.

Detection runs in a background thread on full-resolution left images (a
downscaled preview image would hide markers that are still detectable at full
resolution) at a limited rate, so the grab loop that feeds the SVO encoder is
never blocked. Board geometry defaults to the A3 board used by the pipeline
(11x8 squares, 28 mm squares, 21 mm markers, DICT_4X4_50, legacy pattern) and
is configurable for other boards. Detection is an approximation of the
pipeline's detector; the corner count is a guide, not a guarantee.

Tint (green-magenta)
--------------------
The ZED SDK offers no tint control; white balance moves the colour along the
blue-orange axis only. `tint` applies a green gain to the live preview, so a
purple cast can be judged and corrected by eye. It does not change the camera
or the recorded SVO. The gain is stored in <name>_settings.json.

Commands (typed in the terminal, or sent from the web page)
-----------------------------------------------------------
    help                 list commands
    status               print current settings and recording state
    exp <ms>             set exposure time in milliseconds (e.g. exp 4)
    expp <percent>       set exposure as a percentage 0-100
    gain <0-100>         set gain
    wb <2800-6500>       set white-balance temperature in Kelvin
    auto                 return exposure, gain and white balance to automatic
    rec [name]           start a recording (optional file name)
    stop                 stop the recording
    mark [label]         write a labelled time marker to the events log
    snap                 save a full-resolution PNG of the left image
    detect on|off        enable or disable board detection
    tint <percent>       preview green gain, e.g. tint 30 (more green, less purple)
    tint auto            estimate the green gain from the current preview
    tint off             remove the preview tint correction
    quit                 stop everything and exit

Output files (inside --out-dir, default ~/zed_recordings)
---------------------------------------------------------
    <name>.svo2                 the recording
    <name>_timestamps.csv       one row per recorded frame (camera + host clock)
    <name>_events.csv           markers created with the `mark` command
    <name>_board.csv            one row per board detection while recording
    <name>_settings.json        camera, SDK version and settings at the start
    snap_<time>.png             snapshots

Row k of <name>_timestamps.csv describes frame k of the SVO2 file. The
calibration pipeline checks the recording against this file. Exposure and gain
are left empty for frames recorded with automatic exposure.

The default folder lies outside the repository on purpose: recordings are too
large for Git and must survive cleaning or re-cloning the repository.
"""

import argparse
import csv
import json
import os
import queue
import re
import shutil
import signal
import socket
import sys
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import numpy as np
import pyzed.sl as sl

try:
    import cv2
except ImportError:  # recording works without OpenCV; preview and detection do not
    cv2 = None


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

RESOLUTIONS = {
    "2k": sl.RESOLUTION.HD2K,
    "1080": sl.RESOLUTION.HD1080,
    "720": sl.RESOLUTION.HD720,
    "vga": sl.RESOLUTION.VGA,
}

COMPRESSIONS = {
    "h265": sl.SVO_COMPRESSION_MODE.H265,
    "h264": sl.SVO_COMPRESSION_MODE.H264,
    "h265_lossless": sl.SVO_COMPRESSION_MODE.H265_LOSSLESS,
    "lossless": sl.SVO_COMPRESSION_MODE.LOSSLESS,
}

# Exposure range of the ZED 2i (Stereolabs VIDEO_SETTINGS documentation).
EXPOSURE_MIN_MS = 0.17072
EXPOSURE_MAX_MS_BY_FPS = {15: 19.97, 30: 19.97, 60: 10.84072, 100: 10.106624}

WB_MIN_K, WB_MAX_K, WB_STEP_K = 2800, 6500, 100

# Green-gain limits of the preview tint correction, in percent.
TINT_MIN_PCT, TINT_MAX_PCT = -50.0, 200.0

# An interval above this many frame periods counts as a camera gap.
GAP_FACTOR = 1.5

# Interval between updates of the status text, in seconds.
STATUS_PERIOD_S = 0.5

# Camera settings are read back over USB at this interval, and only while they
# can change: in automatic mode, and for a short time after a command.
READBACK_PERIOD_S = 1.0
READBACK_SETTLE_S = 2.0

# Board results older than this are treated as "not detected".
BOARD_RESULT_MAX_AGE_S = 1.0

# Consecutive failed grabs (10 ms apart) after which the recorder stops.
MAX_GRAB_FAILURES = 300

JPEG_QUALITY = 75

# Colours (BGR) used on the preview image.
COLOR_OK = (80, 200, 80)
COLOR_WARN = (0, 180, 255)
COLOR_BAD = (60, 60, 255)
COLOR_TEXT = (255, 255, 255)
COLOR_MUTED = (170, 170, 170)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def exposure_max_ms(fps):
    """Maximum exposure time (ms) selectable at the given frame rate."""
    if fps in EXPOSURE_MAX_MS_BY_FPS:
        return EXPOSURE_MAX_MS_BY_FPS[fps]
    return 19.97 if fps <= 30 else 10.84072


def percent_to_ms(percent, fps):
    """Converts the 0-100 EXPOSURE setting to an exposure time in ms."""
    return EXPOSURE_MIN_MS + (exposure_max_ms(fps) - EXPOSURE_MIN_MS) * percent / 100.0


def ms_to_percent(ms, fps):
    """Converts an exposure time in ms to the 0-100 EXPOSURE setting."""
    return (ms - EXPOSURE_MIN_MS) / (exposure_max_ms(fps) - EXPOSURE_MIN_MS) * 100.0


def clamp_int(value, low, high):
    """Rounds to the nearest integer and limits it to [low, high]."""
    return int(min(high, max(low, round(value))))


def attr_value(obj, name):
    """Reads an SDK attribute that is exposed either as a property or a method."""
    value = getattr(obj, name)
    return value() if callable(value) else value


def free_disk_gb(folder):
    return shutil.disk_usage(folder).free / 1e9


def local_ip():
    """Best-effort local IP address (no packet is actually sent)."""
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        probe.connect(("10.255.255.255", 1))
        return probe.getsockname()[0]
    except OSError:
        return socket.gethostname()
    finally:
        probe.close()


def read_camera_info(cam, requested_fps):
    """Camera properties used by the recorder.

    "fps" is the rate the camera really runs at; the SDK selects another rate
    when the requested one is not available at the chosen resolution.
    "intrinsics" (rectified left camera) is None when it cannot be read.
    """
    info = cam.get_camera_information()
    config = attr_value(info, "camera_configuration")
    size = attr_value(config, "resolution")
    try:
        fps = int(round(float(attr_value(config, "fps")))) or requested_fps
    except (AttributeError, TypeError, ValueError):
        fps = requested_fps
    try:
        left = attr_value(attr_value(config, "calibration_parameters"), "left_cam")
        intrinsics = {k: float(attr_value(left, k)) for k in ("fx", "fy", "cx", "cy")}
    except (AttributeError, TypeError, ValueError):
        intrinsics = None
    return {
        "serial": int(attr_value(info, "serial_number")),
        "sdk_version": str(cam.get_sdk_version()),
        "width": int(attr_value(size, "width")),
        "height": int(attr_value(size, "height")),
        "fps": fps,
        "intrinsics": intrinsics,
    }


def image_statistics(bgr):
    """Luma histogram, clipping, mean luma, relative sharpness, channel means."""
    gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
    hist = np.bincount(gray.ravel(), minlength=256)
    # Channel means over pixels that are neither crushed nor clipped; used for
    # the automatic tint estimate.
    mask = cv2.inRange(gray, 15, 240)
    usable = cv2.countNonZero(mask) > 0
    return {
        "hist": hist,
        "clip_high": float(hist[250:].sum()) / gray.size,
        "clip_low": float(hist[:6].sum()) / gray.size,
        "mean_luma": float(gray.mean()),
        "sharpness": float(cv2.Laplacian(gray, cv2.CV_64F).var()),
        "channel_means": cv2.mean(bgr, mask=mask)[:3] if usable else None,
    }


# ---------------------------------------------------------------------------
# Preview drawing
# ---------------------------------------------------------------------------


def draw_board_corners(bgr, corners_uv, scale, color):
    """Marks detected corners, given in full-resolution pixels, on the preview."""
    for u, v in corners_uv * scale:
        cv2.circle(bgr, (round(u), round(v)), 3, color, -1, cv2.LINE_AA)


def draw_text_lines(bgr, lines):
    """Draws (text, colour) lines on a darkened band at the top of the image."""
    pad, line_height = 6, 22
    band = bgr[: pad * 2 + line_height * len(lines)]
    band[:] = cv2.convertScaleAbs(band, alpha=0.45)
    for i, (text, color) in enumerate(lines):
        origin = (pad, pad + line_height * (i + 1) - 6)
        cv2.putText(
            bgr, text, origin, cv2.FONT_HERSHEY_SIMPLEX, 0.55, color, 1, cv2.LINE_AA
        )


def draw_histogram(bgr, hist):
    """Draws the luma histogram in the lower-left corner.

    Bar heights are logarithmic, so that small peaks stay visible. The two
    vertical lines mark the limits of the clipped dark and bright values.
    """
    pad, width, height = 6, 256, 70
    left, bottom = pad, bgr.shape[0] - pad
    top = bottom - height
    cv2.rectangle(
        bgr, (left - 2, top - 2), (left + width + 2, bottom + 2), (0, 0, 0), -1
    )
    levels = np.log1p(hist)
    bars = (levels / levels.max() * height).astype(int)
    for i in np.flatnonzero(bars):
        x = left + int(i)
        cv2.line(bgr, (x, bottom), (x, bottom - int(bars[i])), (220, 220, 220), 1)
    cv2.line(bgr, (left + 5, top), (left + 5, bottom), (255, 128, 0), 1)
    cv2.line(bgr, (left + 250, top), (left + 250, bottom), (0, 0, 255), 1)


# ---------------------------------------------------------------------------
# Camera settings
# ---------------------------------------------------------------------------


class CameraSettings:
    """Applies and reads back exposure, gain and white balance.

    exposure_pct and gain hold the last requested manual values. Leaving the
    automatic mode applies both, so that neither keeps the value the automatic
    control happened to choose.
    """

    def __init__(self, cam, fps, exposure_pct, gain):
        self.cam = cam
        self.fps = fps
        self.exposure_pct = clamp_int(exposure_pct, 0, 100)
        self.gain = clamp_int(gain, 0, 100)
        self.auto_exposure = True
        self.auto_wb = True
        self._cache = None
        self._cache_time = 0.0
        self._changed_at = 0.0

    def _set(self, setting, value):
        err = self.cam.set_camera_settings(setting, int(value))
        if err != sl.ERROR_CODE.SUCCESS:
            raise RuntimeError(f"set_camera_settings({setting}, {value}) failed: {err}")
        self._cache = None
        self._changed_at = time.monotonic()

    def _get(self, setting):
        err, value = self.cam.get_camera_settings(setting)
        return value if err == sl.ERROR_CODE.SUCCESS else None

    def apply_manual(self, exposure_pct=None, gain=None):
        """Sets exposure and/or gain and leaves the automatic mode."""
        if exposure_pct is not None:
            self.exposure_pct = clamp_int(exposure_pct, 0, 100)
        if gain is not None:
            self.gain = clamp_int(gain, 0, 100)
        leaving_auto = self.auto_exposure
        if leaving_auto:
            self._set(sl.VIDEO_SETTINGS.AEC_AGC, 0)
            self.auto_exposure = False
        if leaving_auto or exposure_pct is not None:
            self._set(sl.VIDEO_SETTINGS.EXPOSURE, self.exposure_pct)
        if leaving_auto or gain is not None:
            self._set(sl.VIDEO_SETTINGS.GAIN, self.gain)

    def set_exposure_ms(self, ms):
        self.apply_manual(exposure_pct=ms_to_percent(ms, self.fps))

    def set_wb(self, kelvin):
        kelvin = clamp_int(
            kelvin / WB_STEP_K, WB_MIN_K // WB_STEP_K, WB_MAX_K // WB_STEP_K
        )
        if self.auto_wb:
            self._set(sl.VIDEO_SETTINGS.WHITEBALANCE_AUTO, 0)
            self.auto_wb = False
        self._set(sl.VIDEO_SETTINGS.WHITEBALANCE_TEMPERATURE, kelvin * WB_STEP_K)

    def restore_auto(self):
        """Returns exposure, gain and white balance to automatic control."""
        self._set(sl.VIDEO_SETTINGS.AEC_AGC, 1)
        self.auto_exposure = True
        self._set(sl.VIDEO_SETTINGS.WHITEBALANCE_AUTO, 1)
        self.auto_wb = True

    def logged_values(self):
        """(exposure_pct, gain) for the frame log; empty in automatic mode."""
        return ("", "") if self.auto_exposure else (self.exposure_pct, self.gain)

    def describe(self, force=False):
        """Settings reported by the camera (may lag a request by a few frames).

        Reading them back is USB traffic on the grab thread. Fixed manual values
        are therefore not polled, only values that can still change.
        """
        now = time.monotonic()
        changing = (
            self.auto_exposure
            or self.auto_wb
            or self._cache_time < self._changed_at + READBACK_SETTLE_S
        )
        due = changing and now - self._cache_time >= READBACK_PERIOD_S
        if force or self._cache is None or due:
            self._cache = self._read_back()
            self._cache_time = now
        return self._cache

    def _read_back(self):
        pct = self._get(sl.VIDEO_SETTINGS.EXPOSURE)
        ms = None if pct is None else percent_to_ms(pct, self.fps)
        return {
            "mode": "AUTO" if self._get(sl.VIDEO_SETTINGS.AEC_AGC) else "MANUAL",
            "exposure_pct": pct,
            "exposure_ms": None if ms is None else round(ms, 2),
            "shutter": "n/a" if ms is None else f"1/{round(1000.0 / ms)}",
            "gain": self._get(sl.VIDEO_SETTINGS.GAIN),
            "wb_k": self._get(sl.VIDEO_SETTINGS.WHITEBALANCE_TEMPERATURE),
            "wb_auto": bool(self._get(sl.VIDEO_SETTINGS.WHITEBALANCE_AUTO)),
        }


class TintCorrection:
    """Green-magenta correction applied to the PREVIEW image only.

    White balance on the ZED moves the colour along one axis only (blue to
    orange). A purple or magenta cast is an error on the other axis (too little
    green relative to red and blue), for which the SDK has no control. The
    camera, the SVO file and the board detection use the uncorrected image.
    """

    def __init__(self, percent=0.0):
        self.set_percent(percent)

    @property
    def green_gain(self):
        return 1.0 + self.percent / 100.0

    def set_percent(self, percent):
        """Sets the green gain as a percentage change (+30 means green x 1.30)."""
        self.percent = float(min(TINT_MAX_PCT, max(TINT_MIN_PCT, percent)))
        table = np.arange(256, dtype=np.float32) * self.green_gain
        self._lut = np.clip(np.rint(table), 0, 255).astype(np.uint8)

    def set_from_channel_means(self, means_bgr):
        """Gray-world estimate: makes mean green equal to the mean of red and blue."""
        blue, green, red = means_bgr
        if green <= 1.0:
            raise ValueError("green channel too dark to estimate a gain")
        self.set_percent(((red + blue) / 2.0 / green - 1.0) * 100.0)

    def apply(self, bgr):
        """Applies the green gain to the image in place."""
        if self.percent:
            bgr[:, :, 1] = self._lut[bgr[:, :, 1]]

    def describe(self):
        if not self.percent:
            return "tint off (raw colours)"
        return (
            f"tint green x{self.green_gain:.2f} ({self.percent:+.0f}%), "
            "preview only, SVO unchanged"
        )


# ---------------------------------------------------------------------------
# ChArUco board detection
# ---------------------------------------------------------------------------


class BoardDetector:
    """ChArUco detection and pose estimation in a background thread.

    A frame is accepted only when the worker is idle, so a slow detection never
    queues work and never blocks the caller. Distance and tilt need the camera
    intrinsics and stay None without them.
    """

    def __init__(self, args, intrinsics):
        dictionary = cv2.aruco.getPredefinedDictionary(
            getattr(cv2.aruco, args.aruco_dict)
        )
        square_m = args.square_mm / 1000.0
        board = cv2.aruco.CharucoBoard(
            (args.board_cols, args.board_rows),
            square_m,
            args.marker_mm / 1000.0,
            dictionary,
        )
        board.setLegacyPattern(args.legacy_pattern)
        params = cv2.aruco.DetectorParameters()
        params.cornerRefinementMethod = cv2.aruco.CORNER_REFINE_SUBPIX
        params.minMarkerPerimeterRate = args.min_marker_rate
        self._detector = cv2.aruco.CharucoDetector(
            board, cv2.aruco.CharucoParameters(), params
        )
        self._modules = int(dictionary.markerSize) + 2  # marker bits plus border
        self._corners_3d = np.asarray(board.getChessboardCorners(), dtype=np.float64)
        self._center_3d = np.array(
            [args.board_cols * square_m / 2.0, args.board_rows * square_m / 2.0, 0.0]
        )
        self._camera_matrix = None
        if intrinsics is not None:
            k = intrinsics
            self._camera_matrix = np.array(
                [[k["fx"], 0, k["cx"]], [0, k["fy"], k["cy"]], [0, 0, 1.0]]
            )
        self.total_corners = (args.board_cols - 1) * (args.board_rows - 1)

        self._cond = threading.Condition()
        self._job = None
        self._busy = False
        self._stop = False
        self._latest = None
        self._error_printed = False
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    @property
    def idle(self):
        with self._cond:
            return not self._busy and self._job is None

    def submit(self, gray, meta):
        """Hands one grayscale frame to the worker. Call only when idle."""
        with self._cond:
            self._job = (gray, meta)
            self._cond.notify()

    def latest(self):
        """The most recent result, or None."""
        with self._cond:
            return self._latest

    def close(self):
        with self._cond:
            self._stop = True
            self._cond.notify()
        self._thread.join(timeout=2.0)

    def _run(self):
        while True:
            with self._cond:
                self._cond.wait_for(lambda: self._job is not None or self._stop)
                if self._stop:
                    return
                gray, meta = self._job
                self._job = None
                self._busy = True
            try:
                result = self._detect(gray, meta)
            except Exception as exc:  # a failed frame must not end the thread
                result = None
                if not self._error_printed:
                    self._error_printed = True
                    print(
                        f"[WARN] Board detection failed on a frame: {exc}", flush=True
                    )
            with self._cond:
                self._latest = result
                self._busy = False

    def _detect(self, gray, meta):
        corners, ids, marker_corners, marker_ids = self._detector.detectBoard(gray)
        count = 0 if corners is None else len(corners)
        result = {
            "time": time.monotonic(),
            "meta": meta,
            "n_corners": count,
            "n_markers": 0 if marker_ids is None else len(marker_ids),
            "corners_uv": None,
            "module_px": None,
            "z_m": None,
            "tilt_deg": None,
        }
        if count == 0:
            return result
        result["corners_uv"] = corners.reshape(-1, 2)
        if marker_corners:
            quads = np.asarray(marker_corners, dtype=np.float64).reshape(-1, 4, 2)
            sides = np.linalg.norm(quads - np.roll(quads, -1, axis=1), axis=2)
            result["module_px"] = float(sides.mean()) / self._modules
        if count >= 6 and self._camera_matrix is not None:
            self._estimate_pose(corners, ids, result)
        return result

    def _estimate_pose(self, corners, ids, result):
        try:
            ok, rvec, tvec = cv2.solvePnP(
                self._corners_3d[ids.flatten()],
                corners.reshape(-1, 2).astype(np.float64),
                self._camera_matrix,
                None,
                flags=cv2.SOLVEPNP_IPPE,
            )
        except cv2.error:  # for example when all corners lie on one line
            return
        if not ok:
            return
        rotation, _ = cv2.Rodrigues(rvec)
        center = rotation @ self._center_3d + tvec.reshape(3)
        # Angle between the board normal and the optical axis.
        cos_tilt = min(1.0, abs(float(rotation[2, 2])))
        result["z_m"] = float(center[2])
        result["tilt_deg"] = float(np.degrees(np.arccos(cos_tilt)))


# ---------------------------------------------------------------------------
# Recording session
# ---------------------------------------------------------------------------


class RecordingSession:
    """The SVO file of one recording and its log files."""

    def __init__(self, cam, out_dir, name, compression, bitrate, metadata):
        self.cam = cam
        self.name = name
        self.frames = 0
        self.unwritten = 0
        self.camera_gaps = 0
        self._last_ts_ns = None
        self._files = []
        stem = os.path.join(out_dir, name)
        self.svo_path = f"{stem}.svo2"

        params = sl.RecordingParameters(self.svo_path, compression, 0, bitrate)
        err = cam.enable_recording(params)
        if err != sl.ERROR_CODE.SUCCESS:
            raise RuntimeError(f"enable_recording failed: {err}")
        self._started = time.monotonic()
        try:
            self._timestamps = self._open_csv(
                f"{stem}_timestamps.csv",
                "frame",
                "camera_timestamp_ns",
                "host_epoch_s",
                "exposure_pct",
                "gain",
            )
            self._events = self._open_csv(
                f"{stem}_events.csv",
                "label",
                "frame",
                "camera_timestamp_ns",
                "host_epoch_s",
                "host_iso",
            )
            self._board = self._open_csv(
                f"{stem}_board.csv",
                "recorded_frame",
                "camera_timestamp_ns",
                "n_corners",
                "n_markers",
                "module_px",
                "z_m",
                "tilt_deg",
            )
            with open(f"{stem}_settings.json", "w", encoding="utf-8") as handle:
                json.dump(metadata, handle, indent=2)
        except OSError:
            self.close()
            raise

    def _open_csv(self, path, *header):
        """Opens a line-buffered CSV file, so an interrupted run keeps its rows."""
        handle = open(path, "w", newline="", encoding="utf-8", buffering=1)
        self._files.append(handle)
        writer = csv.writer(handle)
        writer.writerow(header)
        return writer

    @property
    def elapsed(self):
        return time.monotonic() - self._started

    def on_frame(self, ts_ns, frame_period_ns, exposure_pct, gain):
        """Logs one grabbed frame; called once per successful grab."""
        self._timestamps.writerow(
            [self.frames, ts_ns, f"{time.time():.6f}", exposure_pct, gain]
        )
        if self._last_ts_ns is not None:
            if ts_ns - self._last_ts_ns > GAP_FACTOR * frame_period_ns:
                self.camera_gaps += 1
        self._last_ts_ns = ts_ns
        if not attr_value(self.cam.get_recording_status(), "status"):
            self.unwritten += 1
        self.frames += 1

    def log_board(self, result):
        """Logs one board detection made on a frame of this recording."""

        def text(value, digits):
            return "" if value is None else f"{value:.{digits}f}"

        self._board.writerow(
            [
                result["meta"]["frame"],
                result["meta"]["camera_timestamp_ns"],
                result["n_corners"],
                result["n_markers"],
                text(result["module_px"], 2),
                text(result["z_m"], 3),
                text(result["tilt_deg"], 1),
            ]
        )

    def mark(self, label):
        """Logs a marker on the last recorded frame and returns its index."""
        now = datetime.now()
        frame = self.frames - 1
        self._events.writerow(
            [label, frame, self._last_ts_ns, f"{now.timestamp():.6f}", now.isoformat()]
        )
        return frame

    def close(self):
        self.cam.disable_recording()
        for handle in self._files:
            handle.close()


# ---------------------------------------------------------------------------
# Web page
# ---------------------------------------------------------------------------

INDEX_HTML = """<!doctype html>
<html><head><meta charset="utf-8"><title>ZED recorder</title>
<style>
body{margin:0;background:#111;color:#ddd;font-family:system-ui,sans-serif}
#wrap{display:flex;flex-direction:column;height:100vh}
#view{flex:1;min-height:0;text-align:center;background:#000}
#view img{width:100%;height:100%;object-fit:contain}
.bar{padding:8px 12px;background:#1b1b1b;display:flex;flex-wrap:wrap;gap:10px;align-items:center}
button{padding:6px 12px;border:0;border-radius:4px;background:#333;color:#eee;cursor:pointer}
button.rec{background:#a22}
input{width:70px;padding:4px;background:#222;color:#eee;border:1px solid #444;border-radius:4px}
input#c{width:240px}
#st{font-family:ui-monospace,monospace;font-size:13px;white-space:pre-wrap}
#wrap.recording .bar{background:#3a1414}
#msg{color:#8c8;white-space:pre-wrap}
</style></head><body><div id="wrap">
<div id="view"><img src="/stream" alt="ZED left image"></div>
<div class="bar">
 <button class="rec" onclick="cmd('rec')">REC</button>
 <button onclick="cmd('stop')">STOP</button>
 <button onclick="cmd('mark sync')">MARK</button>
 <button onclick="cmd('snap')">SNAP</button>
 exp ms <input id="e" value="4"><button onclick="cmd('exp '+val('e'))">set</button>
 gain <input id="g" value="30"><button onclick="cmd('gain '+val('g'))">set</button>
 wb K <input id="w" value="4500"><button onclick="cmd('wb '+val('w'))">set</button>
 <button onclick="cmd('auto')">AUTO</button>
 tint % <input id="t" value="0"><button onclick="cmd('tint '+val('t'))">set</button>
 <button onclick="cmd('tint auto')">tint auto</button>
 <button onclick="cmd('tint off')">tint off</button>
</div>
<div class="bar">
 <button onclick="cmd('detect on')">board detect on</button>
 <button onclick="cmd('detect off')">off</button>
 command <input id="c" placeholder="e.g. rec dataset_07"
   onkeydown="if(event.key==='Enter'){cmd(this.value);this.value=''}">
 <span id="msg"></span>
</div>
<div class="bar"><div id="st"></div></div>
</div>
<script>
const el = id => document.getElementById(id);
const val = id => el(id).value;
async function cmd(c){
  try{
    const r = await fetch('/cmd?c='+encodeURIComponent(c));
    el('msg').textContent = (await r.json()).msg;
  }catch(e){ el('msg').textContent = 'no connection to the recorder'; }
}
async function poll(){
  try{
    const s = await (await fetch('/status')).json();
    el('st').textContent = s.text || '';
    el('wrap').classList.toggle('recording', !!s.recording);
  }catch(e){ el('st').textContent = 'no connection to the recorder'; }
  setTimeout(poll, 500);
}
poll();
</script></body></html>
"""


class SharedState:
    """Latest preview frame and status, shared with the web server threads."""

    def __init__(self):
        self._cond = threading.Condition()
        self._jpeg = None
        self._jpeg_id = 0
        self._status = {}
        self._viewers = 0

    @property
    def viewers(self):
        """Number of open preview streams."""
        with self._cond:
            return self._viewers

    def add_viewer(self, change):
        with self._cond:
            self._viewers += change

    def publish_frame(self, jpeg):
        with self._cond:
            self._jpeg = jpeg
            self._jpeg_id += 1
            self._cond.notify_all()

    def wait_frame(self, last_id, timeout=2.0):
        """Waits for a newer frame. Returns the current one after the timeout,
        so that a closed connection is noticed even without new frames."""
        with self._cond:
            self._cond.wait_for(lambda: self._jpeg_id != last_id, timeout)
            return self._jpeg_id, self._jpeg

    def set_status(self, status):
        with self._cond:
            self._status = status

    def get_status(self):
        with self._cond:
            return self._status


def make_handler(shared, commands):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass  # keeps the terminal free of per-request messages

        def _send(self, code, content_type, body):
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _send_json(self, data):
            self._send(200, "application/json", json.dumps(data).encode())

        def do_GET(self):
            url = urlparse(self.path)
            if url.path == "/":
                self._send(200, "text/html; charset=utf-8", INDEX_HTML.encode())
            elif url.path == "/status":
                self._send_json(shared.get_status())
            elif url.path == "/cmd":
                line = parse_qs(url.query).get("c", [""])[0]
                reply = queue.Queue(maxsize=1)
                commands.put((line, reply))
                try:
                    message = reply.get(timeout=3.0)
                except queue.Empty:
                    message = "no reply (camera loop busy)"
                self._send_json({"msg": message})
            elif url.path == "/stream":
                self._stream()
            else:
                self._send(404, "text/plain", b"not found")

        def _stream(self):
            self.close_connection = True
            self.send_response(200)
            self.send_header(
                "Content-Type", "multipart/x-mixed-replace; boundary=frame"
            )
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            shared.add_viewer(1)
            try:
                frame_id = -1
                while True:
                    frame_id, jpeg = shared.wait_frame(frame_id)
                    if jpeg is None:
                        continue
                    self.wfile.write(
                        b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: "
                        + str(len(jpeg)).encode()
                        + b"\r\n\r\n"
                        + jpeg
                        + b"\r\n"
                    )
            except OSError:  # the browser closed the stream
                pass
            finally:
                shared.add_viewer(-1)

    return Handler


# ---------------------------------------------------------------------------
# Recorder
# ---------------------------------------------------------------------------

HELP_TEXT = (
    "commands: status | exp <ms> | expp <percent> | gain <0-100> | wb <2800-6500> | "
    "auto | rec [name] | stop | mark [label] | snap | detect on|off | "
    "tint <percent>|auto|off | quit"
)


class Recorder:
    """Camera loop, command execution and preview publishing.

    All camera calls are made by the main thread. The web server and the
    terminal reader only put commands into a queue.
    """

    def __init__(self, args):
        self.args = args
        self.cam = sl.Camera()
        self.shared = SharedState()
        self.commands = queue.Queue()
        self.running = True
        self.info = None
        self.settings = None
        self.session = None
        self.server = None
        self.detector = None
        self.detect_enabled = False
        self.tint = TintCorrection(args.tint)
        self.camera_ts_ns = 0
        self.live_fps = 0.0
        self.stats = None
        self.snap_requested = False
        self._last_submit = 0.0
        self._last_logged = None

    # -- start and shutdown -------------------------------------------------

    def run(self):
        """Runs the recorder. The recording and the camera are always closed."""
        os.makedirs(self.args.out_dir, exist_ok=True)
        self._open_camera()
        try:
            self._apply_start_settings()
            self._start_detector()
            self._start_server()
            threading.Thread(target=self._read_terminal, daemon=True).start()
            print(HELP_TEXT, flush=True)
            self._loop()
        finally:
            self._shutdown()

    def _open_camera(self):
        init = sl.InitParameters()
        init.camera_resolution = RESOLUTIONS[self.args.resolution]
        init.camera_fps = self.args.fps
        init.depth_mode = sl.DEPTH_MODE.NONE  # depth is computed offline from the SVO
        err = self.cam.open(init)
        if err != sl.ERROR_CODE.SUCCESS:
            sys.exit(
                f"[ERROR] Camera failed to open: {err}. Another process may hold it "
                "(the rig streamer or a previous recorder)."
            )

    def _apply_start_settings(self):
        args = self.args
        self.info = read_camera_info(self.cam, args.fps)
        fps = self.info["fps"]
        if fps != args.fps:
            print(f"[WARN] {args.fps} fps requested, the camera runs at {fps} fps.")
        exposure_pct = args.exposure_pct
        if exposure_pct is None:
            exposure_pct = ms_to_percent(args.exposure_ms, fps)
        self.settings = CameraSettings(self.cam, fps, exposure_pct, args.gain)
        self.settings.apply_manual()
        self.settings.set_wb(args.wb)
        print(
            f"[INFO] ZED serial {self.info['serial']}, SDK {self.info['sdk_version']}, "
            f"{self.info['width']}x{self.info['height']} @ {fps} fps, depth off"
        )
        print(f"[INFO] {self._applied_text()}")

    def _start_detector(self):
        if cv2 is None:
            print("[WARN] OpenCV not found: no preview, snapshots or board detection.")
            return
        try:
            self.detector = BoardDetector(self.args, self.info["intrinsics"])
        except (AttributeError, cv2.error) as exc:
            print(f"[WARN] Board detection is not available: {exc}")
            return
        self.detect_enabled = not self.args.no_detect
        print(f"[INFO] Board detection {'on' if self.detect_enabled else 'off'}")

    def _start_server(self):
        if self.args.no_preview:
            return
        try:
            self.server = ThreadingHTTPServer(
                (self.args.host, self.args.port),
                make_handler(self.shared, self.commands),
            )
        except OSError as exc:
            print(f"[WARN] No web page, port {self.args.port} cannot be used: {exc}")
            return
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        print(
            f"[INFO] Web page: http://{local_ip()}:{self.args.port}  "
            "(no authentication; trusted network only)"
        )

    def _shutdown(self):
        if self.session is not None:
            print(self.stop_recording())
        if self.server is not None:
            self.server.shutdown()
        if self.detector is not None:
            self.detector.close()
        if self.settings is not None and not self.args.keep_settings:
            try:
                self.settings.restore_auto()
                print("[INFO] Exposure, gain and white balance restored to automatic.")
            except RuntimeError as exc:
                print(f"[WARN] Could not restore the automatic settings: {exc}")
        self.cam.close()

    def _read_terminal(self):
        for line in sys.stdin:
            self.commands.put((line, None))

    # -- camera loop ----------------------------------------------------------

    def _loop(self):
        runtime = sl.RuntimeParameters()
        period_ns = 1e9 / self.info["fps"]
        width = min(self.args.preview_width, self.info["width"])
        height = round(width * self.info["height"] / self.info["width"])
        preview_size = sl.Resolution(width, height)
        scale = width / self.info["width"]
        preview_mat, full_mat = sl.Mat(), sl.Mat()
        failures = 0
        frame_count = fps_count = 0
        fps_start = time.monotonic()
        next_status = 0.0

        while self.running:
            self._execute_pending()
            if self.cam.grab(runtime) != sl.ERROR_CODE.SUCCESS:
                failures += 1
                if failures > MAX_GRAB_FAILURES:
                    print("[ERROR] The camera stopped delivering frames.")
                    break
                time.sleep(0.01)
                continue
            failures = 0
            self.camera_ts_ns = self.cam.get_timestamp(
                sl.TIME_REFERENCE.IMAGE
            ).get_nanoseconds()
            if self.session is not None:
                self.session.on_frame(
                    self.camera_ts_ns, period_ns, *self.settings.logged_values()
                )

            now = time.monotonic()
            frame_count += 1
            fps_count += 1
            if now - fps_start >= 1.0:
                self.live_fps = fps_count / (now - fps_start)
                fps_start, fps_count = now, 0

            status_due = now >= next_status
            if cv2 is not None:
                self._update_board(full_mat, now)
                if self.snap_requested:
                    self.snap_requested = False
                    self._save_snapshot(full_mat)
                # The preview is prepared only while a browser shows it.
                stream_due = (
                    frame_count % self.args.preview_every == 0 and self.shared.viewers
                )
                if stream_due or status_due:
                    self.cam.retrieve_image(
                        preview_mat, sl.VIEW.LEFT, sl.MEM.CPU, preview_size
                    )
                    bgr = cv2.cvtColor(preview_mat.get_data(), cv2.COLOR_BGRA2BGR)
                    self.stats = image_statistics(bgr)  # measured on raw colours
                    if stream_due:
                        self._publish_preview(bgr, scale)
            if status_due:
                next_status = now + STATUS_PERIOD_S
                self.shared.set_status(
                    {"text": self.status_text(), "recording": self.session is not None}
                )

    def _publish_preview(self, bgr, scale):
        """Applies the tint, draws the information and publishes one JPEG."""
        self.tint.apply(bgr)
        board_text, board_color = self._board_line()
        result = self._current_board()
        if result is not None and result["corners_uv"] is not None:
            draw_board_corners(bgr, result["corners_uv"], scale, board_color)
        lines = [
            (f"{self._settings_text()} | {self.live_fps:.1f} fps", COLOR_TEXT),
            (self._recording_text(), COLOR_BAD if self.session else COLOR_TEXT),
            (self._image_text(), COLOR_TEXT),
            (board_text, board_color),
        ]
        if self.tint.percent:
            lines.append((self.tint.describe(), COLOR_MUTED))
        draw_text_lines(bgr, lines)
        draw_histogram(bgr, self.stats["hist"])
        ok, jpeg = cv2.imencode(".jpg", bgr, [cv2.IMWRITE_JPEG_QUALITY, JPEG_QUALITY])
        if ok:
            self.shared.publish_frame(jpeg.tobytes())

    def _update_board(self, mat, now):
        """Logs a finished detection and hands the next frame to the detector."""
        if self.detector is None or not self.detect_enabled:
            return
        result = self.detector.latest()
        if result is not None and result is not self._last_logged:
            self._last_logged = result
            if self.session is not None and result["meta"]["session"] is self.session:
                self.session.log_board(result)
        if (
            now - self._last_submit < 1.0 / self.args.detect_hz
            or not self.detector.idle
        ):
            return
        self._last_submit = now
        self.cam.retrieve_image(mat, sl.VIEW.LEFT)
        gray = cv2.cvtColor(mat.get_data(), cv2.COLOR_BGRA2GRAY)
        self.detector.submit(
            gray,
            {
                "session": self.session,
                "frame": self.session.frames - 1 if self.session else None,
                "camera_timestamp_ns": self.camera_ts_ns,
            },
        )

    def _save_snapshot(self, mat):
        name = datetime.now().strftime("snap_%Y%m%d_%H%M%S.png")
        path = os.path.join(self.args.out_dir, name)
        self.cam.retrieve_image(mat, sl.VIEW.LEFT)
        saved = cv2.imwrite(path, cv2.cvtColor(mat.get_data(), cv2.COLOR_BGRA2BGR))
        print(
            (
                f"[INFO] Snapshot saved: {path}"
                if saved
                else f"[WARN] Snapshot could not be written: {path}"
            ),
            flush=True,
        )

    # -- recording --------------------------------------------------------------

    def start_recording(self, name=None):
        if self.session is not None:
            return "already recording"
        name = name or datetime.now().strftime("rec_%Y%m%d_%H%M%S")
        if not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9._-]*", name):
            return "refused: use only letters, digits, '.', '_' and '-' in the name"
        if os.path.exists(os.path.join(self.args.out_dir, f"{name}.svo2")):
            return f"refused: {name}.svo2 already exists"
        free_gb = free_disk_gb(self.args.out_dir)
        if free_gb < self.args.min_free_gb:
            return (
                f"refused: only {free_gb:.1f} GB free (limit {self.args.min_free_gb})"
            )
        try:
            self.session = RecordingSession(
                self.cam,
                self.args.out_dir,
                name,
                COMPRESSIONS[self.args.compression],
                self.args.bitrate,
                self._recording_metadata(),
            )
        except (RuntimeError, OSError) as exc:
            return f"recording failed: {exc}"
        return f"recording -> {self.session.svo_path}"

    def _recording_metadata(self):
        """Content of <name>_settings.json."""
        return {
            "started": datetime.now().isoformat(),
            "camera_serial": self.info["serial"],
            "sdk_version": self.info["sdk_version"],
            "resolution": [self.info["width"], self.info["height"]],
            "fps": self.info["fps"],
            **self.settings.describe(force=True),
            "compression": self.args.compression,
            "bitrate_kbps": self.args.bitrate,
            "preview_tint_green_percent": round(self.tint.percent, 2),
            "preview_tint_note": "applied to the live preview only; the SVO is uncorrected",
        }

    def stop_recording(self):
        if self.session is None:
            return "not recording"
        session, self.session = self.session, None
        elapsed = session.elapsed
        session.close()
        return (
            f"stopped: {session.frames} frames, {elapsed:.1f} s, unwritten frames "
            f"{session.unwritten}, camera gaps {session.camera_gaps}\n"
            f"  file: {session.svo_path}"
        )

    # -- commands ---------------------------------------------------------------

    def _execute_pending(self):
        while True:
            try:
                line, reply = self.commands.get_nowait()
            except queue.Empty:
                return
            message = self.execute(line)
            if reply is not None:
                reply.put(message)
            elif message:
                print(message, flush=True)

    def execute(self, line):
        """Executes one command line and returns the answer text."""
        name, *rest = line.split() or [""]
        name = name.lower()
        try:
            if name == "":
                return ""
            if name in ("help", "?"):
                return HELP_TEXT
            if name == "status":
                return self.status_text()
            if name == "exp":
                self.settings.set_exposure_ms(float(rest[0]))
                return self._applied_text()
            if name == "expp":
                self.settings.apply_manual(exposure_pct=float(rest[0]))
                return self._applied_text()
            if name == "gain":
                self.settings.apply_manual(gain=float(rest[0]))
                return self._applied_text()
            if name == "wb":
                self.settings.set_wb(float(rest[0]))
                return self._applied_text()
            if name == "auto":
                self.settings.restore_auto()
                return "automatic exposure, gain and white balance enabled"
            if name == "rec":
                return self.start_recording(rest[0] if rest else None)
            if name == "stop":
                return self.stop_recording()
            if name == "mark":
                return self._mark(" ".join(rest) or "mark")
            if name == "snap":
                if cv2 is None:
                    return "snapshots need OpenCV"
                self.snap_requested = True
                return f"snapshot requested -> {self.args.out_dir}"
            if name == "detect":
                return self._set_detection(rest[0].lower())
            if name == "tint":
                return self._set_tint(rest[0].lower())
            if name in ("quit", "exit", "q"):
                self.running = False
                return "stopping"
        except (IndexError, ValueError, OverflowError):
            return f"bad arguments for '{name}'. {HELP_TEXT}"
        except RuntimeError as exc:
            return f"error: {exc}"
        return f"unknown command '{name}'. {HELP_TEXT}"

    def _mark(self, label):
        if self.session is None or self.session.frames == 0:
            return "marker ignored: no frame recorded yet"
        return f"marker '{label}' at frame {self.session.mark(label)}"

    def _set_detection(self, word):
        if word not in ("on", "off"):
            raise ValueError(word)
        if word == "on" and self.detector is None:
            return "board detection is not available"
        self.detect_enabled = word == "on"
        return f"board detection {word}"

    def _set_tint(self, word):
        if word == "off":
            self.tint.set_percent(0.0)
        elif word == "auto":
            means = self.stats["channel_means"] if self.stats else None
            if means is None:
                return "tint auto: no usable preview image yet, or it is clipped"
            try:
                self.tint.set_from_channel_means(means)
            except ValueError as exc:
                return f"tint auto failed: {exc}"
        else:
            self.tint.set_percent(float(word))
        return self.tint.describe()

    # -- status -------------------------------------------------------------------

    def _settings_text(self):
        d = self.settings.describe()
        return (
            f"{d['mode']} | exposure {d['exposure_ms']} ms ({d['shutter']} s, "
            f"{d['exposure_pct']}%) | gain {d['gain']} | WB {d['wb_k']} K"
            + (" (auto)" if d["wb_auto"] else "")
        )

    def _applied_text(self):
        return f"camera reports {self._settings_text()}  (can lag a few frames)"

    def _recording_text(self):
        session = self.session
        if session is None:
            return "not recording"
        return (
            f"REC {session.name} | {session.elapsed:.1f} s | frames {session.frames} "
            f"| unwritten {session.unwritten} | gaps {session.camera_gaps}"
        )

    def _image_text(self):
        s = self.stats
        return (
            f"clipped high {s['clip_high'] * 100:.2f}% low {s['clip_low'] * 100:.2f}% "
            f"| mean luma {s['mean_luma']:.0f} | sharpness {s['sharpness']:.0f}"
        )

    def _current_board(self):
        """The latest board result if it is recent enough, else None."""
        if self.detector is None or not self.detect_enabled:
            return None
        result = self.detector.latest()
        if result is None or time.monotonic() - result["time"] > BOARD_RESULT_MAX_AGE_S:
            return None
        return result

    def _board_line(self):
        """Text and colour of the board summary."""
        if self.detector is None or not self.detect_enabled:
            return "board detection off", COLOR_MUTED
        result = self._current_board()
        if result is None or result["n_corners"] == 0:
            return "board not detected", COLOR_BAD
        count, total = result["n_corners"], self.detector.total_corners
        if count < self.args.min_corners:
            verdict, color = "TOO FEW CORNERS", COLOR_BAD
        elif count < 0.5 * total:
            verdict, color = "usable, partly visible", COLOR_WARN
        else:
            verdict, color = "usable", COLOR_OK
        parts = [f"board {count}/{total} corners ({verdict})"]
        if result["module_px"] is not None:
            parts.append(f"module {result['module_px']:.1f} px")
        if result["z_m"] is not None:
            parts.append(f"distance {result['z_m']:.2f} m")
            parts.append(f"tilt {result['tilt_deg']:.0f} deg")
        return " | ".join(parts), color

    def status_text(self):
        lines = [self._recording_text(), self._settings_text(), self._board_line()[0]]
        if self.stats is not None:
            lines.append(self._image_text())
        lines.append(self.tint.describe())
        lines.append(
            f"{self.live_fps:.1f} fps (target {self.info['fps']}) | "
            f"disk free {free_disk_gb(self.args.out_dir):.1f} GB"
        )
        return "\n".join(lines)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def parse_args():
    p = argparse.ArgumentParser(
        description="ZED 2i SVO2 recorder with manual exposure, web preview and "
        "board detection."
    )
    p.add_argument("--resolution", choices=RESOLUTIONS, default="1080")
    p.add_argument("--fps", type=int, default=30, choices=[15, 30, 60, 100])

    image = p.add_argument_group("image settings")
    exposure = image.add_mutually_exclusive_group()
    exposure.add_argument(
        "--exposure-ms",
        type=float,
        default=4.0,
        help="exposure time in ms (default 4.0, about 1/250 s)",
    )
    exposure.add_argument(
        "--exposure-pct",
        type=float,
        default=None,
        help="raw EXPOSURE setting 0-100, instead of --exposure-ms",
    )
    image.add_argument("--gain", type=float, default=30, help="gain 0-100 (default 30)")
    image.add_argument(
        "--wb",
        type=float,
        default=4500,
        help="white-balance temperature in K, 2800-6500 (default 4500)",
    )
    image.add_argument(
        "--tint",
        type=float,
        default=0.0,
        help="preview-only green gain in percent (e.g. 30 = green x1.30) to "
        "counter a purple/magenta cast; the SVO is not affected",
    )
    image.add_argument(
        "--keep-settings",
        action="store_true",
        help="do not restore automatic exposure/white balance on exit",
    )

    rec = p.add_argument_group("recording")
    rec.add_argument(
        "--out-dir",
        type=os.path.expanduser,
        default="~/zed_recordings",
        help="folder for all output files (default %(default)s)",
    )
    rec.add_argument(
        "--compression",
        choices=COMPRESSIONS,
        default="h265",
        help="SVO compression (h265_lossless is roughly 25x larger)",
    )
    rec.add_argument(
        "--bitrate",
        type=int,
        default=0,
        help="H264/H265 bitrate in kbps; 0 = SDK default for the resolution",
    )
    rec.add_argument(
        "--min-free-gb",
        type=float,
        default=10.0,
        help="refuse to start a recording below this free disk space",
    )

    web = p.add_argument_group("web page")
    web.add_argument("--host", default="0.0.0.0", help="address to listen on")
    web.add_argument("--port", type=int, default=8080)
    web.add_argument(
        "--no-preview", action="store_true", help="no web page, terminal only"
    )
    web.add_argument("--preview-width", type=int, default=960)
    web.add_argument(
        "--preview-every",
        type=int,
        default=3,
        help="publish one preview frame every N grabbed frames",
    )

    board = p.add_argument_group("board detection")
    board.add_argument(
        "--no-detect", action="store_true", help="start with board detection off"
    )
    board.add_argument(
        "--detect-hz",
        type=float,
        default=4.0,
        help="maximum board detection rate (default 4 Hz)",
    )
    board.add_argument(
        "--min-corners",
        type=int,
        default=15,
        help="corner count below which a view is reported as unusable",
    )
    board.add_argument(
        "--min-marker-rate",
        type=float,
        default=0.03,
        help="minimum marker perimeter relative to the longer image side "
        "(OpenCV default 0.03; a marker side below about 14 px at "
        "1920 px width is ignored at that value)",
    )
    board.add_argument("--board-cols", type=int, default=11)
    board.add_argument("--board-rows", type=int, default=8)
    board.add_argument("--square-mm", type=float, default=28.0)
    board.add_argument("--marker-mm", type=float, default=21.0)
    board.add_argument("--aruco-dict", default="DICT_4X4_50")
    board.add_argument(
        "--legacy-pattern",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="legacy ChArUco layout (required for calib.io boards)",
    )

    args = p.parse_args()
    if args.detect_hz <= 0 or args.preview_every < 1 or args.preview_width < 1:
        p.error("--detect-hz, --preview-every and --preview-width must be positive")
    return args


def main():
    recorder = Recorder(parse_args())

    def stop(*_):
        recorder.running = False

    # SIGHUP arrives when the SSH connection or the tmux session is closed.
    for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(signum, stop)
    try:
        recorder.run()
    except RuntimeError as exc:
        sys.exit(f"[ERROR] {exc}")


if __name__ == "__main__":
    main()
