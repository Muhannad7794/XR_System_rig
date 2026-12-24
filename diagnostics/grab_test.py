"""
grab_test.py

Measures how reliably the ZED camera delivers frames to the Jetson, without
the rig streamer. Used to locate frame gaps and to compare ZED SDK versions,
exposure settings, cables and power sources.

Method
------
The script calls grab() in a loop for a fixed time and stores the capture
timestamp of every frame. At 30 fps, consecutive frames are 33.3 ms apart. An
interval longer than 1.5 frame periods means that at least one frame is
missing between the two.

Load levels (--load)
--------------------
    none      grab() only. Gaps at this level originate below the rig
              software: ZED SDK, USB connection, power or the camera.
    depth     grab() with NEURAL depth.
    tracking  NEURAL depth and positional tracking.
Comparing levels shows whether processing load adds gaps.

Output (written to --output, default: grab_test_logs next to this script)
-------------------------------------------------------------------------
    <run>_frames.csv   One row per frame: index, time since the first frame,
                       interval to the previous frame, frames missing before
                       it, duration of the grab() call.
    <run>_summary.json Settings, versions, rectified left-camera intrinsics,
                       totals and the list of gaps.
    runs.csv           One row per run, appended, for comparing runs.

All data is kept in memory during the measurement and written afterwards, so
disk access cannot cause gaps. Ctrl+C ends a run early and still saves it.

The camera can be opened by one process only: stop the rig streamer first.

Examples
--------
    python3 grab_test.py --label sdk52
    python3 grab_test.py --label sdk52 --exposure 30
    python3 grab_test.py --label sdk52 --load tracking --seconds 300
"""

import argparse
import csv
import json
import re
import statistics
import time
from collections import Counter
from datetime import datetime
from pathlib import Path

import pyzed.sl as sl

GAP_FACTOR = 1.5  # an interval above this many frame periods counts as a gap
PROGRESS_INTERVAL_S = 30.0
L4T_RELEASE_FILE = Path("/etc/nv_tegra_release")


def parse_arguments():
    parser = argparse.ArgumentParser(description="Measure ZED frame gaps.")
    parser.add_argument(
        "--seconds",
        type=float,
        default=180.0,
        help="Duration of the run. Default: 180.",
    )
    parser.add_argument(
        "--load",
        choices=("none", "depth", "tracking"),
        default="none",
        help="Processing load. Default: none.",
    )
    parser.add_argument(
        "--exposure",
        type=int,
        default=None,
        help="Fixed exposure, 0-100. Default: automatic.",
    )
    parser.add_argument(
        "--resolution", default="HD1080", help="ZED resolution name. Default: HD1080."
    )
    parser.add_argument(
        "--fps", type=int, default=30, help="Camera frame rate. Default: 30."
    )
    parser.add_argument(
        "--label", default="run", help="Short name of the tested condition, e.g. sdk52."
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=Path(__file__).resolve().parent / "grab_test_logs",
        help="Folder for the result files.",
    )
    args = parser.parse_args()
    if args.seconds <= 0 or args.fps <= 0:
        parser.error("--seconds and --fps must be positive")
    if args.exposure is not None and not 0 <= args.exposure <= 100:
        parser.error("--exposure must be in the range 0-100")
    return args


def open_camera(args):
    """Opens the camera with the requested load. Exits with a message on failure."""
    init = sl.InitParameters()
    init.camera_resolution = getattr(sl.RESOLUTION, args.resolution)
    init.camera_fps = args.fps
    init.depth_mode = (
        sl.DEPTH_MODE.NONE if args.load == "none" else sl.DEPTH_MODE.NEURAL
    )
    zed = sl.Camera()
    status = zed.open(init)
    if status != sl.ERROR_CODE.SUCCESS:
        raise SystemExit(
            f"[ERROR] Camera did not open: {status}. Is the rig streamer still running?"
        )
    if args.load == "tracking":
        status = zed.enable_positional_tracking(sl.PositionalTrackingParameters())
        if status != sl.ERROR_CODE.SUCCESS:
            zed.close()
            raise SystemExit(f"[ERROR] Positional tracking did not start: {status}")
    # The mode is set in both cases, because the camera may still hold a manual
    # exposure from an earlier run. Setting EXPOSURE switches AEC_AGC off.
    if args.exposure is None:
        status = zed.set_camera_settings(sl.VIDEO_SETTINGS.AEC_AGC, 1)
    else:
        status = zed.set_camera_settings(sl.VIDEO_SETTINGS.EXPOSURE, args.exposure)
    if status != sl.ERROR_CODE.SUCCESS:
        zed.close()
        raise SystemExit(f"[ERROR] Exposure mode was not applied: {status}")
    return zed


def read_exposure(zed):
    """Returns the exposure state reported by the camera (None if unreadable)."""

    def value(setting):
        status, number = zed.get_camera_settings(setting)
        return number if status == sl.ERROR_CODE.SUCCESS else None

    return {
        "automatic": optional(lambda: value(sl.VIDEO_SETTINGS.AEC_AGC)),
        "exposure": optional(lambda: value(sl.VIDEO_SETTINGS.EXPOSURE)),
        "gain": optional(lambda: value(sl.VIDEO_SETTINGS.GAIN)),
    }


def optional(read, default=None):
    """Returns read(), or a default when the installed SDK lacks the value."""
    try:
        return read()
    except Exception:
        return default


def read_environment(zed):
    """Collects versions and camera properties that make runs comparable."""

    def left_intrinsics():
        config = zed.get_camera_information().camera_configuration
        left = config.calibration_parameters.left_cam
        return {k: round(float(getattr(left, k)), 4) for k in ("fx", "fy", "cx", "cy")}

    return {
        "sdk_version": str(zed.get_sdk_version()),
        "l4t_release": optional(
            lambda: L4T_RELEASE_FILE.read_text().splitlines()[0].strip()
        ),
        "camera_serial": optional(
            lambda: int(zed.get_camera_information().serial_number)
        ),
        "rectified_left_intrinsics_px": optional(left_intrinsics),
        "sdk_default_tracking_mode": optional(
            lambda: str(sl.PositionalTrackingParameters().mode)
        ),
    }


def measure(zed, args):
    """Runs the grab loop. Returns the frame rows and the failed-grab counts."""
    period_ms = 1000.0 / args.fps
    runtime = sl.RuntimeParameters()
    rows = []
    failures = Counter()
    first_ns = last_ns = None
    start = time.monotonic()
    next_progress = PROGRESS_INTERVAL_S
    try:
        while (elapsed := time.monotonic() - start) < args.seconds:
            if elapsed >= next_progress:
                print(f"  {elapsed:5.0f} s | {len(rows)} frames")
                next_progress += PROGRESS_INTERVAL_S
            t0 = time.perf_counter()
            status = zed.grab(runtime)
            grab_ms = (time.perf_counter() - t0) * 1000.0
            if status != sl.ERROR_CODE.SUCCESS:
                failures[str(status)] += 1
                time.sleep(0.002)
                continue
            now_ns = zed.get_timestamp(sl.TIME_REFERENCE.IMAGE).get_nanoseconds()
            if first_ns is None:
                first_ns = now_ns
            interval_ms = None if last_ns is None else (now_ns - last_ns) / 1e6
            missing = 0
            if interval_ms is not None and interval_ms > GAP_FACTOR * period_ms:
                missing = max(1, round(interval_ms / period_ms) - 1)
                print(
                    f"  gap at {(now_ns - first_ns) / 1e9:6.1f} s: "
                    f"{interval_ms:.0f} ms, {missing} missing"
                )
            rows.append(
                {
                    "frame": len(rows),
                    "time_s": round((now_ns - first_ns) / 1e9, 4),
                    "interval_ms": (
                        None if interval_ms is None else round(interval_ms, 3)
                    ),
                    "missing_before": missing,
                    "grab_ms": round(grab_ms, 3),
                }
            )
            last_ns = now_ns
    except KeyboardInterrupt:
        print("  Stopped early; the results so far are saved.")
    return rows, failures


def summarise(rows, failures, args, environment, started, sdk_dropped):
    intervals = [r["interval_ms"] for r in rows if r["interval_ms"] is not None]
    gaps = [
        {
            "time_s": r["time_s"],
            "interval_ms": r["interval_ms"],
            "missing": r["missing_before"],
        }
        for r in rows
        if r["missing_before"]
    ]
    duration = rows[-1]["time_s"] if rows else 0.0
    missing = sum(g["missing"] for g in gaps)
    return {
        "started": started.isoformat(timespec="seconds"),
        "label": args.label,
        "settings": {
            "load": args.load,
            "exposure": "auto" if args.exposure is None else args.exposure,
            "resolution": args.resolution,
            "fps": args.fps,
        },
        "environment": environment,
        "results": {
            "duration_s": round(duration, 1),
            "frames": len(rows),
            "mean_fps": round((len(rows) - 1) / duration, 3) if duration else None,
            "gaps": len(gaps),
            "gaps_per_minute": (
                round(60 * len(gaps) / duration, 2) if duration else None
            ),
            "missing_frames": missing,
            "missing_percent": (
                round(100 * missing / (len(rows) + missing), 3) if rows else None
            ),
            "longest_interval_ms": max(intervals, default=None),
            "median_interval_ms": (
                round(statistics.median(intervals), 3) if intervals else None
            ),
            "failed_grabs": dict(failures),
            "sdk_dropped_frames": sdk_dropped,
        },
        "gaps": gaps,
    }


def save(rows, summary, started, folder):
    folder.mkdir(parents=True, exist_ok=True)
    label = re.sub(r"[^A-Za-z0-9._-]+", "_", summary["label"])
    settings, results = summary["settings"], summary["results"]
    name = (
        f"{started:%Y%m%d_%H%M%S}_{label}_{settings['load']}"
        f"_exp-{settings['exposure']}"
    )

    frames_path = folder / f"{name}_frames.csv"
    with open(frames_path, "w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(
            handle,
            fieldnames=("frame", "time_s", "interval_ms", "missing_before", "grab_ms"),
        )
        writer.writeheader()
        writer.writerows(rows)

    summary_path = folder / f"{name}_summary.json"
    summary_path.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")

    row = {
        "started": summary["started"],
        "label": summary["label"],
        "sdk": summary["environment"]["sdk_version"],
        "load": settings["load"],
        "exposure": settings["exposure"],
        "duration_s": results["duration_s"],
        "frames": results["frames"],
        "gaps": results["gaps"],
        "gaps_per_minute": results["gaps_per_minute"],
        "missing_frames": results["missing_frames"],
        "longest_interval_ms": results["longest_interval_ms"],
        "failed_grabs": sum(results["failed_grabs"].values()),
    }
    runs_path = folder / "runs.csv"
    new_file = not runs_path.exists()
    with open(runs_path, "a", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=row.keys())
        if new_file:
            writer.writeheader()
        writer.writerow(row)
    return frames_path, summary_path, runs_path


def main():
    args = parse_arguments()
    zed = open_camera(args)
    started = datetime.now()
    environment = read_environment(zed)
    print(
        f"SDK {environment['sdk_version']} | load {args.load} | "
        f"exposure {'auto' if args.exposure is None else args.exposure} | "
        f"{args.seconds:g} s"
    )
    rows, failures = measure(zed, args)
    sdk_dropped = optional(lambda: int(zed.get_frame_dropped_count()))
    environment["exposure_at_end"] = read_exposure(zed)
    zed.close()

    summary = summarise(rows, failures, args, environment, started, sdk_dropped)
    results = summary["results"]
    print(
        f"frames {results['frames']} | gaps {results['gaps']} | "
        f"missing {results['missing_frames']} | "
        f"longest interval {results['longest_interval_ms']} ms | "
        f"failed grabs {sum(failures.values())}"
    )
    for path in save(rows, summary, started, args.output):
        print(f"saved {path}")


if __name__ == "__main__":
    main()
