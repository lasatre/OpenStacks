"""Host camera -> Android (bstcamera, NOTES 10ad, docs/re/camera_spec.md).

QEMU's bstcamera device asks for pictures over a localhost line channel (the "ostcam"
chardev, port monitor+3000) while an Android app streams and the instance's Camera setting
is on:

    QEMU -> here   hello 1 <mapping> | start <w> <h> | stop | a <k> (half k reusable) | blocked
    here -> QEMU   f <k> <w> <h>  (a BGRA frame in half k of the shared mapping) | e <text>

Only between `start` and `stop` is the host camera open (Qt Multimedia: QCamera +
QMediaCaptureSession + QVideoSink). Each frame is centre-cropped to the guest's aspect
ratio, scaled to exactly the size the guest asked for and written as BGRA into the shared
mapping (two halves, one in flight each) by the bridge's worker thread, one frame at a time
(NOTES 10af.7); QEMU converts it to YUYV (and mirrors it for the
back camera) straight into the guest's buffer. With the setting off QEMU never sends
`start`, so nothing here opens a camera; an app that streams then gets black frames from
QEMU and `blocked` makes the player say why.

Rotation (NOTES 10ag.2): the guest's cameras report sensor orientation 0, so a camera app
rotates its preview by the display rotation, as on a tablet whose sensor turned with it. The
host webcam does not turn, so in portrait the picture came out 90 degrees off (upside down
once turned the wrong way). Each frame is turned back by the display rotation (frame_angle)
before the crop, as a sensor fixed to the rotated screen would see the world. The same way for
both cameras: QEMU's mirror of the back camera reverses the turn, and the app's rotation for a
back camera runs the other way too, so the two cancel.

The pure functions at the top (crop_rect, pick_format, bgra_to_yuyv, frame_angle) have no Qt
dependency; selftest checks them and compares bgra_to_yuyv with the C converter.
"""
from __future__ import annotations

import mmap
import os
import sys
import threading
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


def frame_angle(rotation: int) -> int:
    """Clockwise degrees to turn a host frame for display rotation 0..3 (Surface.ROTATION_*):
    against the rotation, for the front and the back camera alike (checked with the C920 on
    Android 13, NOTES 10ag.2)."""
    return (360 - 90 * (rotation & 3)) % 360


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
    """The shared frame mapping QEMU created (qemu_engine.camera_shm_name). Never creates one:
    on Windows OpenFileMappingW fails when QEMU has not made it (mmap's tagname would quietly
    create a private mapping instead); on Linux the file must be this user's regular file of
    the right size."""

    def __init__(self, name: str):
        self._mm = None
        self._view = None
        self._base = None
        # the frame worker writes while the GUI thread may close (QEMU restarted, camera
        # closed): a write never touches an unmapped view (NOTES 10af.7)
        self._lock = threading.Lock()
        if sys.platform == "win32":
            import ctypes
            from ctypes import wintypes
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.OpenFileMappingW.restype = wintypes.HANDLE
            k32.OpenFileMappingW.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR)
            k32.MapViewOfFile.restype = ctypes.c_void_p
            k32.MapViewOfFile.argtypes = (wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD,
                                          wintypes.DWORD, ctypes.c_size_t)
            k32.UnmapViewOfFile.argtypes = (ctypes.c_void_p,)
            k32.CloseHandle.argtypes = (wintypes.HANDLE,)
            FILE_MAP_WRITE = 0x0002
            h = k32.OpenFileMappingW(FILE_MAP_WRITE, False, name)
            if not h:
                raise OSError(f"{name}: no such frame mapping (error {ctypes.get_last_error()})")
            base = k32.MapViewOfFile(h, FILE_MAP_WRITE, 0, 0, SHM_SIZE)
            k32.CloseHandle(h)                 # the view keeps the section alive
            if not base:
                raise OSError(f"{name}: MapViewOfFile failed (error {ctypes.get_last_error()})")
            self._k32, self._base = k32, base
            self._view = memoryview((ctypes.c_char * SHM_SIZE).from_address(base)).cast("B")
            return
        fd = os.open(name, os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0))
        try:
            st = os.fstat(fd)
            import stat
            if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_size != SHM_SIZE:
                raise OSError(f"{name}: not this user's {SHM_SIZE}-byte frame file")
            # every page must be reserved: writing into a hole of a tmpfs file that is full or
            # over quota (Fedora mounts /dev/shm with usrquota) is SIGBUS. QEMU reserves them
            # (posix_fallocate); one from before that (an adopted QEMU) left a sparse file:
            # reserve them here, and only refuse when that fails
            if st.st_blocks * 512 < SHM_SIZE:
                try:
                    os.posix_fallocate(fd, 0, SHM_SIZE)
                except OSError as e:
                    raise OSError(f"{name}: cannot reserve the {SHM_SIZE >> 20} MB frame file "
                                  f"({e.strerror}; is {os.path.dirname(name)} full?)") from e
            self._mm = mmap.mmap(fd, SHM_SIZE)
        finally:
            os.close(fd)
        self._view = memoryview(self._mm)

    def write(self, half: int, data) -> None:
        off = SHM_HDR + half * SHM_HALF
        with self._lock:
            if self._view is None:
                raise OSError("frame mapping closed")
            self._view[off:off + len(data)] = data

    def close(self) -> None:
        with self._lock:
            view, self._view = self._view, None
            if view is not None:
                view.release()
            if self._base is not None:
                self._k32.UnmapViewOfFile(self._base)
                self._base = None
            if self._mm is not None:
                try:
                    self._mm.close()
                except (BufferError, OSError):
                    pass
                self._mm = None


from PySide6.QtCore import QObject, QThread, QTimer, Qt, Signal, Slot   # noqa: E402
from PySide6.QtNetwork import QAbstractSocket, QTcpSocket       # noqa: E402

BUSY_TIMEOUT_S = 1.0           # a half whose `a <k>` never came is reused after this
WORKER_STUCK_S = 2.0           # a conversion still running after this: the camera is given up
NULL_FALLBACK = 10             # null pictures in a row from the worker: convert on the GUI thread
_ORPHANED_THREADS: list = []   # worker threads that did not stop in time: never destroyed running
FRAME_ERRORS_MAX = 5           # this many failed conversions in a row: give up on the camera


def convert_frame(frame, tw: int, th: int, angle: int = 0):
    """One camera frame -> turned clockwise by angle (frame_angle), centre-cropped, scaled to
    tw x th, BGRA (QImage RGB32), or None. Runs in the bridge's frame worker thread (QImage is
    fine off the GUI thread; toImage() makes its own per-thread QRhi, kept for the worker's
    life)."""
    from PySide6.QtGui import QImage, QTransform
    img = frame.toImage()
    if img.isNull():
        raise _NullPicture()
    ang = angle % 360
    W, H = img.width(), img.height()
    # crop where the turned picture would be cropped, but on the source (cheaper: only the
    # kept part is turned), then turn
    rw, rh = (H, W) if ang in (90, 270) else (W, H)
    x, y, cw, ch = crop_rect(rw, rh, tw, th)
    if (x, y, cw, ch) != (0, 0, rw, rh):
        if ang == 90:
            sx, sy, sw, sh = y, H - x - cw, ch, cw
        elif ang == 270:
            sx, sy, sw, sh = W - y - ch, x, ch, cw
        elif ang == 180:
            sx, sy, sw, sh = W - x - cw, H - y - ch, cw, ch
        else:
            sx, sy, sw, sh = x, y, cw, ch
        img = img.copy(sx, sy, sw, sh)
    if ang:
        img = img.transformed(QTransform().rotate(ang))
    if (img.width(), img.height()) != (tw, th):
        img = img.scaled(tw, th, Qt.AspectRatioMode.IgnoreAspectRatio,
                         Qt.TransformationMode.SmoothTransformation)
    img = img.convertToFormat(QImage.Format.Format_RGB32)   # B,G,R,X bytes (little endian)
    if img.bytesPerLine() != tw * 4 or tw * th * 4 > SHM_HALF:
        return None
    return img


class _NullPicture(Exception):
    """toImage() gave a null image (reported as "null": counted, see NULL_FALLBACK)."""


class _FrameWorker(QObject):
    """Lives in the bridge's own QThread: crop, scale, convert and write one frame into the
    shared mapping, then report back (queued to the GUI thread, which then tells QEMU, so
    the write always precedes the `f` line). One frame at a time: the bridge drops new frames
    while one is in flight instead of queueing them."""
    done = Signal(int, int, bool, str, float)     # generation, half, written, error, seconds

    @Slot(object, int, int, int, object, int, int)
    def convert(self, frame, k: int, tw: int, th: int, fmap, gen: int, angle: int) -> None:
        t0 = time.monotonic()
        err, ok = "", False
        try:
            img = convert_frame(frame, tw, th, angle)
            if img is not None:
                fmap.write(k, img.constBits()[:tw * th * 4])
                ok = True
        except _NullPicture:
            err = "null"
        except Exception as e:          # noqa: BLE001 - reported to the GUI thread
            err = f"{type(e).__name__}: {e}"
        self.done.emit(gen, k, ok, err, time.monotonic() - t0)


def cpu_frame_conversion() -> None:
    """Keep QVideoFrame.toImage() off OpenGL (Linux/xcb). For a frame in CPU memory Qt 6.12
    still makes a per-thread QRhi first (qEnsureThreadLocalRhi): with the OpenGL capability and
    without Qt::AA_ForceRasterWidgets, a QOpenGLContext on a fallback surface. When GLX has no
    usable driver, Qt's xcb GLX integration does not fail that create: it calls qFatal("Could
    not initialize GLX") and the whole front-end aborts (Fedora 45 + the 0.4.1 AppImage: the
    bundled libstdc++ kept Mesa from loading, NOTES 10ad). We want CPU pixels anyway, so
    toImage's GPU round trip buys nothing; the front-end has no OpenGL widgets for the
    attribute to affect. Windows keeps its D3D11 path (no qFatal there). manager.run_app sets
    it before the QApplication exists (all windows alike); the call when a camera opens only
    covers other entry points and changes nothing when it is already set."""
    if sys.platform == "win32":
        return
    from PySide6.QtCore import QCoreApplication
    attr = Qt.ApplicationAttribute.AA_ForceRasterWidgets
    if not QCoreApplication.testAttribute(attr):
        QCoreApplication.setAttribute(attr, True)


class CameraBridge(QObject):
    """One instance's camera channel. Lives in the player pane, in the GUI thread, connected
    only while the instance runs (start()/stop()).

    The Camera setting is enforced here too, not only in QEMU: a `start` is honoured only
    after QEMU's `hello 1` and only while inst.camera is on, and turning the setting off
    closes the webcam at once (device_changed), whatever QEMU says."""

    message = Signal(str)            # for the activity log / status bar
    captureChanged = Signal(bool)    # the host camera is open (and delivering or trying)
    _job = Signal(object, int, int, int, object, int, int)  # -> _FrameWorker.convert

    def __init__(self, inst, parent=None, rotation=lambda: 0):
        super().__init__(parent)
        from .qemu_engine import camera_port
        self.inst = inst
        self._rotation = rotation    # the guest display's rotation 0..3, read per frame
        self.port = camera_port(inst)
        self.shm_name = ""           # announced by QEMU in `hello 1 <name>` (per launch)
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
        self._hello = False          # QEMU's "hello 1" seen on this connection
        self._map: _FrameMap | None = None
        self._busy = [0.0, 0.0]      # monotonic time a half was handed to QEMU (0 = free)
        self._next = 0
        self._want: tuple[int, int] | None = None
        self._cam = self._session = self._sink = None
        self._device_name = ""
        self._last = 0.0
        self.frames = 0
        self.dropped = 0
        self._frame_errors = 0       # conversions that raised, in a row
        self._t_work = 0.0
        self._t_gui = 0.0            # GUI-thread time spent on frames (NOTES 10af.7)
        self.busy_drops = 0          # frames dropped because the worker was still converting
        self._thread: QThread | None = None    # the frame worker's thread (made on first use)
        self._worker: _FrameWorker | None = None
        self._inflight = 0.0         # monotonic start of the newest frame given to the worker
        self._pending = 0            # frames given to the worker and not reported back
        self._nulls = 0              # null pictures in a row
        self._convert_here = False   # fallback: convert on the GUI thread (NULL_FALLBACK)
        self._gen = 0                # bumped when the camera or the mapping changes
        self._t_open = 0.0
        self._failed = False         # the last open failed (or the camera died): retry on
        self._fail_text = ""         # device changes, report each distinct failure once
        self._media = None           # QMediaDevices (videoInputsChanged), made on first use

    # -- channel ---------------------------------------------------------------------------
    @property
    def capturing(self) -> bool:
        return self._cam is not None

    @property
    def failed(self) -> bool:
        """A stream wants the camera but it could not be opened (or died)."""
        return self._failed and self._cam is None

    @property
    def running(self) -> bool:
        return self._running

    def start(self) -> None:
        if not self._running:
            self._running = True
            self._connect()

    def _ensure_worker(self) -> None:
        if self._worker is not None:
            return
        self._thread = QThread(self)
        self._thread.setObjectName("camera-frames")
        self._worker = _FrameWorker()
        self._worker.moveToThread(self._thread)
        queued = Qt.ConnectionType.QueuedConnection
        self._job.connect(self._worker.convert, queued)        # to the worker's thread
        self._worker.done.connect(self._on_converted, queued)  # back to the GUI thread
        self._thread.finished.connect(self._worker.deleteLater)
        from PySide6.QtCore import QCoreApplication
        app = QCoreApplication.instance()
        if app is not None:                    # never a running QThread at interpreter exit
            app.aboutToQuit.connect(self._stop_worker)
        self._thread.start()

    def _stop_worker(self, wait: bool = True) -> None:
        if self._thread is None:
            return
        # cut the old worker off first: a reopened camera must not queue frames to it, and
        # its late `done` must not touch the new worker's bookkeeping (NOTES 10af.11)
        for sig, slot in ((self._job, self._worker.convert),
                          (self._worker.done, self._on_converted)):
            try:
                sig.disconnect(slot)
            except (RuntimeError, TypeError):
                pass
        self._thread.quit()
        if not wait or not self._thread.wait(3000):
            # a conversion is stuck in the backend: destroying a running QThread aborts the
            # process, so it leaves the bridge's ownership and stays referenced (NOTES 10af.9)
            self._thread.setParent(None)
            _ORPHANED_THREADS.append((self._thread, self._worker))
        self._thread = self._worker = None
        self._inflight = 0.0
        self._pending = 0

    def stop(self) -> None:
        self._running = False
        self._retry.stop()
        self._want = None
        self._failed = False
        self._fail_text = ""
        self._close_camera()
        self._sock.abort()
        self._hello = False
        self._close_map()
        self._stop_worker()

    def device_changed(self) -> None:
        """The Camera setting changed. Off: the webcam closes now (QEMU's stop follows).
        Another camera chosen while one is open, or a failed open: try (again) with it."""
        if not getattr(self.inst, "camera", False):
            self._want = None
            self._close_camera()
            return
        if self._want is None:
            return
        if self._cam is not None and not self._failed:
            try:
                dev = find_device(getattr(self.inst, "camera_device", "") or "")
            except Exception:
                dev = None
            if dev is not None and dev.description() == self._device_name:
                return                     # the same camera, already open
        self._try_open()

    def _inputs_changed(self) -> None:
        """A camera was plugged in or out: retry a stream that has no working camera."""
        if self._want is not None and (self._failed or self._cam is None) \
                and getattr(self.inst, "camera", False):
            self._try_open()

    def _retry_later(self) -> None:
        if self._running and not self._retry.isActive():
            self._retry.start()

    def _connect(self) -> None:
        if self._running and self._sock.state() == QAbstractSocket.SocketState.UnconnectedState:
            self._sock.connectToHost("127.0.0.1", self.port)

    def _on_connected(self) -> None:
        self._sock.setSocketOption(QAbstractSocket.SocketOption.LowDelayOption, 1)
        self._buf = b""
        from .qemu_engine import ENGINE
        tok = ENGINE.channel_token(self.inst.name)     # first line (NOTES 10af.4)
        if tok:
            self._sock.write(f"auth {tok}\n".encode("ascii"))
        self._hello = False
        self._busy = [0.0, 0.0]

    def _on_disconnected(self) -> None:
        self._hello = False
        self._want = None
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
        if line == "hello 1" or line.startswith("hello 1 "):
            from .qemu_engine import camera_shm_valid
            self._hello = True
            name = line[len("hello 1 "):] if line != "hello 1" else ""
            # only this instance's names (prefix + nonce): never a path chosen by the peer
            new = name if name and camera_shm_valid(self.inst, name) else ""
            if new != self.shm_name:
                self._close_map()
                self.shm_name = new
        elif not self._hello:
            return                     # nothing counts before QEMU's greeting
        elif line.startswith("a "):
            try:
                k = int(line[2:])
            except ValueError:
                return
            if k in (0, 1):
                self._busy[k] = 0.0
        elif line.startswith("start"):
            size = parse_start(line)
            if size is not None:
                self._open_camera(*size)
        elif line == "stop":
            self._want = None
            self._close_camera()
        elif line == "blocked":
            self.message.emit("camera: an Android app opened the camera, but Camera is off for "
                              "this instance; it gets a black picture (turn it on with the "
                              "camera button)")

    # -- camera ------------------------------------------------------------------------------
    def _create_capture(self, dev, fmt):
        """QCamera + session + sink for a device (selftest replaces this)."""
        cpu_frame_conversion()
        from PySide6.QtMultimedia import QCamera, QMediaCaptureSession, QVideoSink
        cam = QCamera(dev, self)
        if fmt is not None:
            cam.setCameraFormat(fmt)
        session = QMediaCaptureSession(self)
        session.setCamera(cam)
        sink = QVideoSink(self)
        session.setVideoSink(sink)
        return cam, session, sink

    def _open_camera(self, w: int, h: int) -> None:
        if not getattr(self.inst, "camera", False):
            return                     # Off: never open the host camera, whatever QEMU says
        if self._want == (w, h):
            return                     # the same stream again (QEMU resends its state); a
                                       # failed open is retried on device changes, not here
        self._want = (w, h)
        self._fail_text = ""
        self._try_open()

    def _watch_inputs(self) -> None:
        if self._media is None:
            from PySide6.QtMultimedia import QMediaDevices
            self._media = QMediaDevices(self)
            self._media.videoInputsChanged.connect(self._inputs_changed)

    def _try_open(self) -> None:
        """Open the chosen camera for self._want (closing any open one first)."""
        self._close_camera()
        self._failed = True              # until it is open
        w, h = self._want
        if self._map is None:
            try:
                if not self.shm_name:
                    raise OSError("QEMU announced none")
                self._map = _FrameMap(self.shm_name)
            except (OSError, ValueError) as e:
                self._fail(f"camera: frame mapping unavailable ({e})")
                return
        want = getattr(self.inst, "camera_device", "") or ""
        try:
            self._watch_inputs()
            dev = find_device(want)
        except Exception as e:          # Qt Multimedia missing or its backend failed to load
            self._fail(f"camera: Qt Multimedia unavailable ({e}); Android gets a black picture")
            return
        if dev is None:
            self._fail(f"camera: {want} not connected; Android gets a black picture until it is"
                       if want else "camera: no camera found on this computer; Android gets a "
                       "black picture until one is connected")
            return
        fmts = list(dev.videoFormats())
        i = pick_format([(f.resolution().width(), f.resolution().height(), f.maxFrameRate(),
                          f.pixelFormat().name.endswith("Jpeg")) for f in fmts], w, h)
        f = fmts[i] if i >= 0 else None
        self._cam, self._session, self._sink = self._create_capture(dev, f)
        self._cam.errorOccurred.connect(self._on_cam_error)
        self._sink.videoFrameChanged.connect(self._on_frame)
        self._device_name = dev.description()
        self.frames = self.dropped = self._frame_errors = self.busy_drops = self._nulls = 0
        self._t_work = self._t_gui = 0.0
        self._gen += 1
        self._ensure_worker()
        self._t_open = time.monotonic()
        self._busy = [0.0, 0.0]
        self._failed = False
        self._fail_text = ""
        self._cam.start()
        self._watch.start()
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
        # released now, not at the next event loop turn: a camera about to be reopened (or
        # V4L2 on Linux) must not still be held by the old QCamera
        try:
            import shiboken6
            for o in (sink, sess, cam):
                if shiboken6.isValid(o):
                    shiboken6.delete(o)
        except Exception:
            for o in (cam, sess, sink):
                o.deleteLater()
        secs = max(time.monotonic() - self._t_open, 0.001)
        n = max(self.frames, 1)
        self.message.emit(f"camera: {self._device_name} closed ({self.frames} frames in "
                          f"{secs:.0f} s, {self.frames / secs:.1f} fps; {self.dropped} skipped "
                          f"(QEMU behind), {self.busy_drops} (converter busy); "
                          f"{1000 * self._t_work / n:.1f} ms per frame in the converter thread, "
                          f"{1000 * self._t_gui / n:.2f} ms on the GUI thread)")
        self._gen += 1
        self.captureChanged.emit(False)

    def _close_map(self) -> None:
        self._gen += 1                 # a conversion in flight is for the old mapping
        if self._map is not None:
            self._map.close()          # waits for a write in progress (_FrameMap._lock)
            self._map = None

    def _fail(self, text: str) -> None:
        if text == self._fail_text:
            return                     # each distinct failure once, not on every retry
        self._fail_text = text
        self.message.emit(text)
        self._send("e " + text[:100])
        self.captureChanged.emit(self.capturing)     # the indicator re-reads `failed`

    def _on_cam_error(self, _err, text: str) -> None:
        hint = ""
        if sys.platform == "win32":
            hint = (" (if Windows blocks it: Settings > Privacy & security > Camera > "
                    "Let desktop apps access your camera)")
        elif sys.platform.startswith("linux"):
            hint = " (check that your user may open /dev/video*, e.g. the video group)"
        # fatal for this open (unplugged, denied): release it so the indicator goes off, and
        # retry when the camera list changes or the setting is changed
        # (deferred: not inside the QCamera's own signal; only if it is still this camera)
        cam = self._cam
        QTimer.singleShot(0, lambda c=cam: self._close_camera() if self._cam is c else None)
        self._fail_text = ""                          # always report a runtime error
        self._failed = True
        self._fail(f"camera error: {text or _err}{hint}; Android gets a black picture")

    def _no_frames(self) -> None:
        if self._cam is not None and self.frames == 0:
            self._fail(f"camera: {self._device_name} delivers no picture (in use by another "
                       "program, or blocked?); Android gets a black picture")

    def _give_up(self, text: str) -> None:
        """The open camera is unusable: release it (deferred, not inside the sink's signal),
        report once and retry only on a device/setting change, like a camera error."""
        cam = self._cam
        QTimer.singleShot(0, lambda c=cam: self._close_camera() if self._cam is c else None)
        self._frame_errors = 0
        self._failed = True
        self._fail(text)

    def _free_half(self, now: float) -> int:
        for k in (self._next, 1 - self._next):
            if not self._busy[k] or now - self._busy[k] > BUSY_TIMEOUT_S:   # lost ack
                return k
        return -1

    def _on_frame(self, frame) -> None:
        """GUI thread, per camera frame: pick a free half and hand the frame to the worker
        (dropped when both halves are with QEMU or the worker is still busy)."""
        t0 = time.monotonic()
        try:
            self._dispatch(frame, t0)
        finally:
            self._t_gui += time.monotonic() - t0

    def _dispatch(self, frame, now: float) -> None:
        if self._want is None or self._map is None or self._cam is None:
            return
        if now - self._last < 1.0 / (FPS_CAP + 2):
            return
        if self._pending:
            if now - self._inflight < WORKER_STUCK_S:
                self.busy_drops += 1   # never queue: the newest frame next time
                return
            # the worker is serial: a conversion stuck in the camera backend would block
            # every later frame, so give the camera up (QEMU sends black, the user is told;
            # reopened on a device or setting change) rather than drop frames forever
            self._pending = 0
            self._give_up("camera: the camera's pictures could not be converted (stuck for "
                          f"{WORKER_STUCK_S:.0f} s); Android gets a black picture")
            self._stop_worker(wait=False)   # orphaned, not waited for: a new one next open
            return
        k = self._free_half(now)
        if k < 0:
            self.dropped += 1          # QEMU still converting both halves
            return
        if self._convert_here:
            self._busy[k] = now
            self._last = now
            tw, th = self._want
            t0 = time.monotonic()
            ok, err = False, ""
            try:
                img = convert_frame(frame, tw, th, self.angle())
                if img is not None:
                    self._map.write(k, img.constBits()[:tw * th * 4])
                    ok = True
            except _NullPicture:
                err = "null"
            except Exception as e:     # noqa: BLE001
                err = f"{type(e).__name__}: {e}"
            self._finish(k, ok, err, time.monotonic() - t0)
            return
        self._ensure_worker()
        self._inflight = now
        self._pending += 1
        self._busy[k] = now            # reserved until QEMU's `a <k>` (or the result fails)
        self._last = now
        tw, th = self._want
        self._job.emit(frame, k, tw, th, self._map, self._gen, self.angle())

    def angle(self) -> int:
        """How far to turn the next frame (frame_angle): read per frame, so a rotation
        while an app streams takes effect at once."""
        try:
            rot = int(self._rotation()) & 3
        except Exception:              # noqa: BLE001 - a display going away: no turn
            rot = 0
        return frame_angle(rot)

    @Slot(int, int, bool, str, float)
    def _on_converted(self, gen: int, k: int, ok: bool, err: str, secs: float) -> None:
        """GUI thread: the worker finished a frame (written into half k when ok)."""
        t0 = time.monotonic()
        try:
            self._pending = max(0, self._pending - 1)
            if gen != self._gen or self._want is None or self._cam is None:
                return                 # for a closed camera or an old mapping
            self._finish(k, ok, err, secs)
        finally:
            self._t_gui += time.monotonic() - t0

    def _finish(self, k: int, ok: bool, err: str, secs: float) -> None:
        """A frame converted (by the worker, or here after the fallback): announce it."""
        if not ok:
            self._busy[k] = 0.0    # nothing was announced in it
            if err == "null":
                # GPU-backed frames (Media Foundation) may not convert off the GUI
                # thread: after NULL_FALLBACK null pictures in a row, convert here
                self._nulls += 1
                if self._nulls >= NULL_FALLBACK and not self._convert_here:
                    self._convert_here = True
                    self._nulls = 0
                    self.message.emit("camera: pictures could not be read in the "
                                      "converter thread; converting on the GUI thread")
                elif self._nulls >= NULL_FALLBACK:
                    self._give_up("camera: the camera delivers empty pictures; Android "
                                  "gets a black picture")
                return
            if not err:
                return             # an unusable picture (size): skip it
            # nothing from a backend or a bad frame may escape into Qt's dispatch: on
            # repeated failures the camera closes and QEMU's black frames take over
            self._frame_errors += 1
            if self._frame_errors >= FRAME_ERRORS_MAX:
                self._give_up(f"camera: cannot read the camera's pictures ({err}); "
                              "Android gets a black picture")
            return
        self._frame_errors = 0
        self._nulls = 0
        self._t_work += secs
        self._next = 1 - k
        self.frames += 1
        self._send(f"f {k} {self._want[0]} {self._want[1]}")
