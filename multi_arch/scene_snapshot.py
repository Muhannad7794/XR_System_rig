"""
scene_snapshot.py

Lets other devices on the network request a depth snapshot of the scene from the
running rig streamer. Used by the lighting node (XR_System_Lighting) to find the
positions of the lights.

    GET http://<rig>:2002/snapshot?frames=10

The camera loop is protected: without a request, its only extra work is one
comparison per frame. During a request, it copies a reduced depth map for the
given number of frames, after the camera pose has been sent. Conversion and
network transfer run in the thread of the request.

The reply is a NumPy .npz file:

    depth_mm        frames x height x width, uint16, distance along the optical
                    axis in millimetres, 0 = no reliable depth
    intrinsics      fx, fy, cx, cy in pixels of this reduced depth map
    translation_mm  frames x 3, camera position
    orientation     frames x 4, camera orientation, quaternion x, y, z, w
    capture_ns      frames, capture times (nanoseconds since the Unix epoch)

Position and orientation use the tracking frame of the streamer (right-handed,
Y up), the same as the LiveLink packets. This frame starts anew every time the
streamer starts, so positions from an earlier run are not valid afterwards.
"""

import io
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import numpy as np

DEFAULT_PORT = 2002
DEFAULT_FRAMES = 10
MAX_FRAMES = 30

# Every STRIDE-th pixel in both directions is copied.
STRIDE = 2

# Time allowed for collecting the frames, in seconds.
COLLECT_TIMEOUT_S = 10.0


class _Request:
    """Frames collected for one request."""

    def __init__(self, count):
        self.count = count
        self.frames = []
        self.complete = threading.Event()


class SceneSnapshot:
    def __init__(self, fx, fy, cx, cy, port=DEFAULT_PORT):
        """fx, fy, cx, cy: intrinsics of the full-size depth map in pixels."""
        self._intrinsics = np.array([fx, fy, cx, cy], dtype=np.float64) / STRIDE
        # Request being served, or None. Each request owns its frame list, so a
        # request that timed out cannot mix its frames with the next one.
        self._request = None
        self._one_request = threading.Lock()
        self._server = ThreadingHTTPServer(("0.0.0.0", port), self._make_handler())
        self._server.daemon_threads = True
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    # ---- camera loop ------------------------------------------------------

    @property
    def wanted(self):
        """True while a request is waiting for frames."""
        return self._request is not None

    def add(self, depth, translation, orientation, capture_ns):
        """Adds one frame to the waiting request. Called by the camera loop,
        only for frames with a valid camera pose."""
        request = self._request
        if request is None:
            return
        request.frames.append(
            (
                depth[::STRIDE, ::STRIDE].copy(),
                np.array(translation, dtype=np.float64),
                np.array(orientation, dtype=np.float64),
                int(capture_ns),
            )
        )
        if len(request.frames) >= request.count:
            self._request = None
            request.complete.set()

    def close(self):
        self._server.shutdown()
        self._server.server_close()

    # ---- request thread ---------------------------------------------------

    def _collect(self, count):
        """Returns the requested frames, or None if they did not arrive in time."""
        request = _Request(count)
        self._request = request
        finished = request.complete.wait(COLLECT_TIMEOUT_S)
        if not finished:
            self._request = None
            return None
        return request.frames

    def _encode(self, frames):
        depth = np.stack([frame[0] for frame in frames])
        usable = np.isfinite(depth) & (depth > 0) & (depth < 65535)
        depth_mm = np.where(usable, depth, 0).astype(np.uint16)
        buffer = io.BytesIO()
        np.savez(
            buffer,
            depth_mm=depth_mm,
            intrinsics=self._intrinsics,
            translation_mm=np.stack([frame[1] for frame in frames]),
            orientation=np.stack([frame[2] for frame in frames]),
            capture_ns=np.array([frame[3] for frame in frames], dtype=np.int64),
        )
        return buffer.getvalue()

    def _make_handler(self):
        service = self

        class Handler(BaseHTTPRequestHandler):
            timeout = 30

            def do_GET(self):
                url = urlsplit(self.path)
                if url.path != "/snapshot":
                    return self._reply(404, b"unknown address")
                try:
                    count = int(parse_qs(url.query).get("frames", [DEFAULT_FRAMES])[0])
                except ValueError:
                    return self._reply(400, b"frames must be a number")
                count = min(max(count, 1), MAX_FRAMES)
                if not service._one_request.acquire(blocking=False):
                    return self._reply(409, b"another snapshot is running")
                try:
                    frames = service._collect(count)
                    if frames is None:
                        return self._reply(
                            503, b"too few frames with a valid camera position"
                        )
                    data = service._encode(frames)
                    self._reply(200, data, "application/octet-stream")
                    print(
                        f"[SNAPSHOT] {count} frames ({len(data) / 1e6:.1f} MB) "
                        f"sent to {self.client_address[0]}"
                    )
                finally:
                    service._one_request.release()

            def _reply(self, code, body, content_type="text/plain"):
                self.send_response(code)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_args):
                pass

        return Handler
