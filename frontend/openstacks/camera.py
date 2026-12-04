"""Host camera -> Android (bstcamera, NOTES 10ad, docs/re/camera_spec.md).

QEMU's bstcamera device asks for pictures over a localhost line channel (the "ostcam"
chardev, port monitor+3000) while an Android app streams and the instance's Camera setting
is on:

    QEMU -> here   hello 1 | start <w> <h> | stop | a <k> (half k reusable) | blocked
    here -> QEMU   f <k> <w> <h>  (a BGRA frame in half k of the shared mapping) | e <text>

Only between `start` and `stop` is the host camera open (Qt Multimedia: QCamera +
QMediaCaptureSession + QVideoSink). Each frame is centre-cropped to the guest's aspect
ratio, scaled to exactly the size the guest asked for and written as BGRA into the shared
mapping (two halves, one in flight each); QEMU converts it to YUYV (and mirrors it for the
back camera) straight into the guest's buffer. With the setting off QEMU never sends
`start`, so nothing here opens a camera; an app that streams then gets black frames from
QEMU and `blocked` makes the player say why.

The pure functions at the top (crop_rect, pick_format, bgra_to_yuyv) have no Qt dependency;
selftest checks them and compares bgra_to_yuyv with the C converter.
"""
from __future__ import annotations

import mmap
import os
import sys
import time

# Qt Multimedia backend, set before QtMultimedia loads. Windows: Media Foundation (the
# "windows" plugin; ships without FFmpeg, about 20 MB less in the package). Linux: FFmpeg
# (its V4L2 camera support, bundled with PySide6).
os.environ.setdefault("QT_MEDIA_BACKEND", "windows" if sys.platform == "win32" else "ffmpeg")

MIN_W, MIN_H, MAX_W, MAX_H = 64, 48, 1280, 720
SHM_HDR = 4096
SHM_HALF = MAX_W * MAX_H * 4
SHM_SIZE = SHM_HDR + 2 * SHM_HALF
FPS_CAP = 30.0
NO_FRAME_WARN_S = 6.0          # camera open but silent this long: tell the user


# -- pure helpers (selftest) -----------------------------------------------------------------

def crop_rect(sw: int, sh: int, tw: int, th: int) -> tuple[int, int, int, int]:
    """Largest centred rectangle of a sw x sh picture with the target's aspect ratio
    (x, y, w, h); scaled to tw x th afterwards. Never empty, never outside the source."""
    if sw <= 0 or sh <= 0 or tw <= 0 or th <= 0:
        return (0, 0, max(sw, 0), max(sh, 0))
    if sw * th > sh * tw:                    # source wider: crop the sides
        cw, ch = max(1, min(sw, round(sh * tw / th))), sh
    else:                                    # source taller (or equal): crop top and bottom
        cw, ch = sw, max(1, min(sh, round(sw * th / tw)))
    return ((sw - cw) // 2, (sh - ch) // 2, cw, ch)


def pick_format(formats: list[tuple[int, int, float, bool]], tw: int, th: int) -> int:
    """Index of the camera format to use for a tw x th stream, from (w, h, max_fps, is_jpeg)
    tuples, or -1 for none: the smallest one covering tw x th at >= 29 fps (uncompressed
    before JPEG), else the one closest to it (largest area, then fps)."""
    if not formats:
        return -1
    good = [i for i, (w, h, fps, _j) in enumerate(formats) if w >= tw and h >= th and fps >= 29]
    if good:
        return min(good, key=lambda i: (formats[i][0] * formats[i][1], formats[i][3],
                                        -formats[i][2]))
    return max(range(len(formats)), key=lambda i: (min(formats[i][0], tw) * min(formats[i][1], th),
                                                   formats[i][2] >= 29, not formats[i][3],
                                                   formats[i][2]))


def bgra_to_yuyv(data: bytes, w: int, h: int, mirror: bool = False) -> bytes:
    """Reference for qemu/hw/misc/bst_camera_conv.h (HD-Player's converter): BT.601
    limited range, 16.16 fixed point, U/V from the even pixel. Slow; tests only."""
    out = bytearray(w * h * 2)
    o = 0
    for y in range(h):
        row = y * w * 4
        for x in range(0, w, 2):
            i0 = row + 4 * ((w - 1 - x) if mirror else x)
            i1 = row + 4 * ((w - 2 - x) if mirror else x + 1)
            b, g, r = data[i0], data[i0 + 1], data[i0 + 2]
            b1, g1, r1 = data[i1], data[i1 + 1], data[i1 + 2]
            y0 = ((0x1910 * b + 0x810f * g + 0x41bd * r + 0x8000) >> 16) + 16
            u = ((0x7070 * b - 0x4a7e * g - 0x25f2 * r + 0x8000) >> 16) + 128
            v = ((0x7070 * r - 0x5e27 * g - 0x1249 * b + 0x8000) >> 16) + 128
            y1 = ((0x1910 * b1 + 0x810f * g1 + 0x41bd * r1 + 0x8000) >> 16) + 16
            out[o:o + 4] = bytes(min(255, max(0, c)) for c in (y0, u, y1, v))
            o += 4
    return bytes(out)


def parse_start(line: str) -> tuple[int, int] | None:
    """`start <w> <h>` from QEMU -> (w, h) within the device's limits, else None."""
    parts = line.split()
    if len(parts) != 3 or parts[0] != "start":
        return None
    try:
        w, h = int(parts[1]), int(parts[2])
    except ValueError:
        return None
    if not (MIN_W <= w <= MAX_W and MIN_H <= h <= MAX_H):
        return None
    return w, h


# -- Qt side -----------------------------------------------------------------------------------

def list_cameras() -> list[str]:
    """Descriptions of the host's cameras (what the Camera setting stores)."""
    from PySide6.QtMultimedia import QMediaDevices
    return [d.description() for d in QMediaDevices.videoInputs()]


def default_camera() -> str:
    from PySide6.QtMultimedia import QMediaDevices
    d = QMediaDevices.defaultVideoInput()
    return "" if d.isNull() else d.description()


def find_device(description: str):
    """The QCameraDevice for a stored description ("" = system default), or None."""
    from PySide6.QtMultimedia import QMediaDevices
    if not description:
        d = QMediaDevices.defaultVideoInput()
        if d.isNull():
            ins = QMediaDevices.videoInputs()
            return ins[0] if ins else None
        return d
    for d in QMediaDevices.videoInputs():
        if d.description() == description:
            return d
    return None


class _FrameMap:
    """The shared frame mapping (QEMU created it; see qemu_engine.camera_shm_name)."""

    def __init__(self, name: str):
        self.mm = None
        if sys.platform == "win32":
            # opens QEMU's pagefile-backed mapping by name
            self.mm = mmap.mmap(-1, SHM_SIZE, tagname=name)
            return
        fd = os.open(name, os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0))
        try:
            st = os.fstat(fd)
            import stat
            if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_size != SHM_SIZE:
                raise OSError(f"{name}: not this user's {SHM_SIZE}-byte frame file")
            self.mm = mmap.mmap(fd, SHM_SIZE)
        finally:
            os.close(fd)

    def write(self, half: int, data) -> None:
        off = SHM_HDR + half * SHM_HALF
        self.mm[off:off + len(data)] = data

    def close(self) -> None:
        if self.mm is not None:
            try:
                self.mm.close()
            except (BufferError, OSError):
                pass
            self.mm = None


from PySide6.QtCore import QObject, QTimer, Qt, Signal          # noqa: E402
from PySide6.QtNetwork import QAbstractSocket, QTcpSocket       # noqa: E402


class CameraBridge(QObject):
    """One instance's camera channel. Lives in the player pane, in the GUI thread."""

    message = Signal(str)            # for the activity log / status bar
    captureChanged = Signal(bool)    # the host camera is open (and delivering or trying)

    def __init__(self, inst, parent=None):
        super().__init__(parent)
        from .qemu_engine import camera_port, camera_shm_name
        self.inst = inst
        self.port = camera_port(inst)
        self.shm_name = camera_shm_name(inst)
        self._sock = QTcpSocket(self)
        self._sock.connected.connect(self._on_connected)
        self._sock.disconnected.connect(self._on_disconnected)
        self._sock.readyRead.connect(self._on_ready)
        self._sock.errorOccurred.connect(lambda _e: self._retry_later())
        self._retry = QTimer(self, singleShot=True, interval=2000)
        self._retry.timeout.connect(self._connect)
        self._watch = QTimer(self, singleShot=True, interval=int(NO_FRAME_WARN_S * 1000))
        self._watch.timeout.connect(self._no_frames)
        self._buf = b""
        self._running = False
        self._map: _FrameMap | None = None
        self._busy = [False, False]
        self._next = 0
        self._want: tuple[int, int] | None = None
        self._cam = self._session = self._sink = None
        self._device_name = ""
        self._last = 0.0
        self.frames = 0
        self.dropped = 0
        self._t_work = 0.0
        self._t_open = 0.0

    # -- channel ---------------------------------------------------------------------------
    @property
    def capturing(self) -> bool:
        return self._cam is not None

    def start(self) -> None:
        self._running = True
        self._connect()

    def stop(self) -> None:
        self._running = False
        self._retry.stop()
        self._close_camera()
        self._sock.abort()
        self._close_map()

    def device_changed(self) -> None:
        """The Camera setting changed: an open camera that is no longer the chosen one is
        reopened (turning the setting off is QEMU's `stop`)."""
        if self._cam is None or self._want is None or not getattr(self.inst, "camera", False):
            return
        dev = find_device(getattr(self.inst, "camera_device", "") or "")
        if dev is None or dev.description() != self._device_name:
            self._open_camera(*self._want)

    def _retry_later(self) -> None:
        if self._running and not self._retry.isActive():
            self._retry.start()

    def _connect(self) -> None:
        if self._running and self._sock.state() == QAbstractSocket.SocketState.UnconnectedState:
            self._sock.connectToHost("127.0.0.1", self.port)

    def _on_connected(self) -> None:
        self._sock.setSocketOption(QAbstractSocket.SocketOption.LowDelayOption, 1)
        self._buf = b""
        self._busy = [False, False]

    def _on_disconnected(self) -> None:
        self._close_camera()
        self._close_map()              # a new QEMU makes a new mapping
        self._retry_later()

    def _send(self, text: str) -> None:
        if self._sock.state() == QAbstractSocket.SocketState.ConnectedState:
            self._sock.write(text.encode("ascii", "replace") + b"\n")

    def _on_ready(self) -> None:
        self._buf += bytes(self._sock.readAll())
        if len(self._buf) > 65536:     # no newline in 64 KiB: not our peer
            self._buf = b""
        *lines, self._buf = self._buf.split(b"\n")
        for raw in lines:
            self._line(raw.decode("ascii", "replace").strip())

    def _line(self, line: str) -> None:
        if line.startswith("a "):
            try:
                k = int(line[2:])
            except ValueError:
                return
            if k in (0, 1):
                self._busy[k] = False
        elif line.startswith("start"):
            size = parse_start(line)
            if size is not None:
                self._open_camera(*size)
        elif line == "stop":
            self._close_camera()
        elif line == "blocked":
            self.message.emit("camera: an Android app opened the camera, but Camera is off for "
                              "this instance; it gets a black picture (turn it on with the "
                              "camera button)")

    # -- camera ------------------------------------------------------------------------------
    def _open_camera(self, w: int, h: int) -> None:
        self._close_camera()
        self._want = (w, h)
        if self._map is None:
            try:
                self._map = _FrameMap(self.shm_name)
            except (OSError, ValueError) as e:
                self._fail(f"camera: frame mapping unavailable ({e})")
                return
        want = getattr(self.inst, "camera_device", "") or ""
        try:
            from PySide6.QtMultimedia import QCamera, QMediaCaptureSession, QVideoSink
            dev = find_device(want)
        except Exception as e:          # Qt Multimedia missing or its backend failed to load
            self._fail(f"camera: Qt Multimedia unavailable ({e}); Android gets a black picture")
            return
        if dev is None:
            self._fail(f"camera: {want or 'no camera'} not connected; Android gets a black picture"
                       if want else "camera: no camera found on this computer; Android gets a "
                       "black picture")
            return
        fmts = list(dev.videoFormats())
        i = pick_format([(f.resolution().width(), f.resolution().height(), f.maxFrameRate(),
                          f.pixelFormat().name.endswith("Jpeg")) for f in fmts], w, h)
        self._cam = QCamera(dev, self)
        if i >= 0:
            self._cam.setCameraFormat(fmts[i])
        self._cam.errorOccurred.connect(self._on_cam_error)
        self._session = QMediaCaptureSession(self)
        self._session.setCamera(self._cam)
        self._sink = QVideoSink(self)
        self._session.setVideoSink(self._sink)
        self._sink.videoFrameChanged.connect(self._on_frame)
        self._device_name = dev.description()
        self.frames = self.dropped = 0
        self._t_work = 0.0
        self._t_open = time.monotonic()
        self._busy = [False, False]
        self._cam.start()
        self._watch.start()
        f = fmts[i] if i >= 0 else None
        self.message.emit(f"camera: {self._device_name} opened for Android ({w}x{h}"
                          + (f" from {f.resolution().width()}x{f.resolution().height()}"
                             f" {f.pixelFormat().name.replace('Format_', '')}" if f else "")
                          + ")")
        self.captureChanged.emit(True)

    def _close_camera(self) -> None:
        self._watch.stop()
        cam, sess, sink = self._cam, self._session, self._sink
        self._cam = self._session = self._sink = None
        if cam is None:
            return
        try:
            sink.videoFrameChanged.disconnect(self._on_frame)
        except (RuntimeError, TypeError):
            pass
        cam.stop()
        sess.setCamera(None)
        sess.setVideoSink(None)
        for o in (cam, sess, sink):
            o.deleteLater()
        secs = max(time.monotonic() - self._t_open, 0.001)
        self.message.emit(f"camera: {self._device_name} closed ({self.frames} frames in "
                          f"{secs:.0f} s, {self.frames / secs:.1f} fps; {self.dropped} skipped "
                          f"(QEMU behind); {1000 * self._t_work / max(self.frames, 1):.1f}"
                          " ms per frame)")
        self.captureChanged.emit(False)

    def _close_map(self) -> None:
        if self._map is not None:
            self._map.close()
            self._map = None

    def _fail(self, text: str) -> None:
        self.message.emit(text)
        self._send("e " + text[:100])

    def _on_cam_error(self, _err, text: str) -> None:
        hint = ""
        if sys.platform == "win32":
            hint = (" (if Windows blocks it: Settings > Privacy & security > Camera > "
                    "Let desktop apps access your camera)")
        elif sys.platform.startswith("linux"):
            hint = " (check that your user may open /dev/video*, e.g. the video group)"
        self._fail(f"camera error: {text or _err}{hint}")

    def _no_frames(self) -> None:
        if self._cam is not None and self.frames == 0:
            self._fail(f"camera: {self._device_name} delivers no picture (in use by another "
                       "program, or blocked?); Android gets a black picture")

    def _on_frame(self, frame) -> None:
        if self._want is None or self._map is None or self._cam is None:
            return
        now = time.monotonic()
        if now - self._last < 1.0 / (FPS_CAP + 2):
            return
        k = self._next if not self._busy[self._next] else 1 - self._next
        if self._busy[k]:
            self.dropped += 1          # QEMU still converting both halves
            return
        img = frame.toImage()
        if img.isNull():
            return
        from PySide6.QtGui import QImage
        tw, th = self._want
        x, y, cw, ch = crop_rect(img.width(), img.height(), tw, th)
        if (x, y, cw, ch) != (0, 0, img.width(), img.height()):
            img = img.copy(x, y, cw, ch)
        if (img.width(), img.height()) != (tw, th):
            img = img.scaled(tw, th, Qt.AspectRatioMode.IgnoreAspectRatio,
                             Qt.TransformationMode.SmoothTransformation)
        img = img.convertToFormat(QImage.Format.Format_RGB32)   # B,G,R,X bytes (little endian)
        if img.bytesPerLine() != tw * 4:
            return
        try:
            self._map.write(k, img.constBits()[:tw * th * 4])
        except (ValueError, TypeError, IndexError):
            return
        self._last = now
        self._t_work += time.monotonic() - now
        self._busy[k] = True
        self._next = 1 - k
        self.frames += 1
        self._send(f"f {k} {tw} {th}")
