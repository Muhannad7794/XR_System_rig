#!/usr/bin/env python3
"""
zed_clock_responder.py
======================
UDP time responder for clock alignment between the Jetson and the rendering
workstation.

Purpose
-------
The ZED SDK stamps every grabbed frame with the Jetson system clock
(CLOCK_REALTIME, nanoseconds since the Unix epoch). The rendering workstation
needs those capture times expressed in its own clock. This service answers
time requests so that the workstation can estimate the offset between the two
clocks with a four-timestamp exchange:

    t0  workstation clock, request sent       (echoed back unchanged)
    t1  Jetson clock, request received        (filled in here)
    t2  Jetson clock, reply sent              (filled in here)
    t3  workstation clock, reply received     (taken by the workstation)

    offset     = ((t1 - t0) + (t2 - t3)) / 2   Jetson clock minus workstation clock
    round_trip = (t3 - t0) - (t2 - t1)

The responder holds no state and never initiates traffic, so any number of
workstations can query it at the same time.

Packet format (little-endian)
-----------------------------
    Request, 16 bytes:  magic b"ZCS1" | uint32 sequence | int64 t0
    Reply,   32 bytes:  magic b"ZCR1" | uint32 sequence | int64 t0
                        | int64 t1_ns | int64 t2_ns

t1 and t2 come from time.time_ns(), the same clock the ZED SDK uses for
sl.TIME_REFERENCE.IMAGE timestamps. Requests with a wrong size or magic are
ignored.

Usage
-----
    python3 zed_clock_responder.py [--port 2001] [--quiet] [--log-dir DIR] [--no-log]

Log file
--------
Every answered request is one row in logs/<run>/clock_requests.csv (see
run_log.py and the README). A row is prepared after the reply has been sent, so
the log does not influence the time measurement.
"""

import argparse
import socket
import struct
import time

from run_log import CsvLog, create_run_folder, time_text

REQUEST_MAGIC = b"ZCS1"
REPLY_MAGIC = b"ZCR1"
REQUEST_FORMAT = "<4sIq"
REPLY_FORMAT = "<4sIqqq"
REQUEST_SIZE = struct.calcsize(REQUEST_FORMAT)

DEFAULT_PORT = 2001
STATUS_INTERVAL_S = 10.0

# Columns of clock_requests.csv, in this order. Described in the README.
CLOCK_COLUMNS = [
    "request_received_time",
    "workstation_address",
    "request_number",
    "requests_missing_before_this_one",
    "time_since_previous_request_ms",
    "reply_preparation_microseconds",
]

# A larger jump of the request number means that the workstation was restarted.
MAX_MISSING_REQUESTS = 1000


def parse_arguments():
    parser = argparse.ArgumentParser(
        description="UDP clock responder for Jetson-to-workstation clock alignment."
    )
    parser.add_argument(
        "--port",
        type=int,
        default=DEFAULT_PORT,
        help=f"UDP port to listen on (default {DEFAULT_PORT}).",
    )
    parser.add_argument(
        "--quiet",
        action="store_true",
        help="Suppress the periodic status line.",
    )
    parser.add_argument(
        "--log-dir",
        default=None,
        help="Folder for the log file. Default: a new folder below logs/ in the repository.",
    )
    parser.add_argument("--no-log", action="store_true", help="Write no log file.")
    return parser.parse_args()


def main():
    args = parse_arguments()

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("0.0.0.0", args.port))
    sock.settimeout(1.0)

    print("=======================================================")
    print(f" [CLOCK] Responder listening on UDP port {args.port}")
    print(" [CLOCK] Reference: Jetson system clock (time.time_ns)")
    print(" Press Ctrl+C to stop.")
    print("=======================================================")

    folder = None if args.no_log else create_run_folder(args.log_dir)
    log = CsvLog(folder, "clock_requests.csv", CLOCK_COLUMNS)
    previous = {}  # workstation address and port -> (request number, time received)

    answered = 0
    missing_total = 0
    rejected = 0
    clients = set()
    last_status = time.monotonic()

    try:
        while True:
            try:
                data, address = sock.recvfrom(64)
                t1_ns = time.time_ns()
            except socket.timeout:
                data = None

            if data is not None:
                if len(data) == REQUEST_SIZE:
                    magic, sequence, t0 = struct.unpack(REQUEST_FORMAT, data)
                    if magic == REQUEST_MAGIC:
                        t2_ns = time.time_ns()
                        reply = struct.pack(
                            REPLY_FORMAT, REPLY_MAGIC, sequence, t0, t1_ns, t2_ns
                        )
                        sock.sendto(reply, address)
                        answered += 1
                        clients.add(address[0])

                        row = {
                            "request_received_time": time_text(t1_ns),
                            "workstation_address": address[0],
                            "request_number": sequence,
                            "reply_preparation_microseconds": round((t2_ns - t1_ns) / 1e3, 1),
                        }
                        if address in previous:
                            last_sequence, last_ns = previous[address]
                            missing = sequence - last_sequence - 1
                            if not 0 <= missing <= MAX_MISSING_REQUESTS:
                                missing = 0
                            missing_total += missing
                            row["requests_missing_before_this_one"] = missing
                            row["time_since_previous_request_ms"] = round((t1_ns - last_ns) / 1e6, 1)
                        previous[address] = (sequence, t1_ns)
                        log.add(row)
                    else:
                        rejected += 1
                else:
                    rejected += 1

            now = time.monotonic()
            if not args.quiet and now - last_status >= STATUS_INTERVAL_S:
                rate = answered / (now - last_status)
                client_list = ", ".join(sorted(clients)) if clients else "none"
                print(
                    f"{time.strftime('%H:%M:%S')} | time requests answered {rate:.1f}/s, "
                    f"{missing_total} missing | invalid packets {rejected} | "
                    f"workstations: {client_list}"
                )
                answered = 0
                missing_total = 0
                rejected = 0
                clients.clear()
                last_status = now
    except KeyboardInterrupt:
        pass
    finally:
        sock.close()
        log.close()
        print("[CLOCK] Responder stopped.")


if __name__ == "__main__":
    main()
