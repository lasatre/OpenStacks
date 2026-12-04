#!/usr/bin/env python3
"""bstcamera device test without a guest (NOTES 10ad): QEMU runs with -accel qtest, this script
plays the guest driver (PCI config, BAR0 registers, BAR1/BAR2 reads through qtest) and the
front-end (the camera chardev and the shared frame mapping) at the same time.

    python qemu/tests/camera_qtest.py <qemu-system-x86_64> [--keep]

Checks: register model (STREAMON read-back, sizes, MAXW, the Tiramisu64 size table), the
front-end protocol (hello/start/stop/a/blocked), host frames converted into the queued slot
in queue order (bytes compared with openstacks.camera.bgra_to_yuyv, with and without mirror),
black frames with the camera off and the host never asked to start, and hostile input from
both sides (bad slots, double queueing, out-of-range sizes, bad frame lines, an overlong
line) leaving QEMU alive and the guest buffers untouched. Exit code 0 when all pass. Works on
Windows (pagefile mapping) and Linux (/dev/shm file, removed again when QEMU exits).
"""
from __future__ import annotations

import mmap
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "frontend"))

# the pure helpers only (camera.py imports Qt below them)
_src = (Path(__file__).resolve().parents[2] / "frontend" / "openstacks" / "camera.py").read_text()
_ns: dict = {}
exec(compile(_src.split("# -- Qt side")[0], "camera.py", "exec"), _ns)
bgra_to_yuyv = _ns["bgra_to_yuyv"]
SHM_HDR, SHM_HALF, SHM_SIZE = _ns["SHM_HDR"], _ns["SHM_HALF"], _ns["SHM_SIZE"]

WIN = sys.platform == "win32"
SLOT = 0x0d
BAR0, BAR1, BAR2 = 0xfe000000, 0xfe001000, 0xe0000000
FAILS: list[str] = []


def check(cond: bool, what: str) -> None:
    print(("[PASS] " if cond else "[FAIL] ") + what)
    if not cond:
        FAILS.append(what)


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


class QTest:
    def __init__(self, sock: socket.socket):
        self.s = sock
        self.buf = b""

    def cmd(self, line: str) -> str:
        self.s.sendall(line.encode() + b"\n")
        while True:
            while b"\n" not in self.buf:
                chunk = self.s.recv(65536)
                if not chunk:
                    raise EOFError("qtest closed")
                self.buf += chunk
            reply, self.buf = self.buf.split(b"\n", 1)
            reply = reply.decode()
            if not reply.startswith("IRQ"):
                return reply

    def outl(self, port, v): self.cmd(f"outl 0x{port:x} 0x{v:x}")
    def inl(self, port): return int(self.cmd(f"inl 0x{port:x}").split()[1], 16)
    def writel(self, a, v): self.cmd(f"writel 0x{a:x} 0x{v:x}")
    def readl(self, a): return int(self.cmd(f"readl 0x{a:x}").split()[1], 16)

    def read(self, a, n) -> bytes:
        r = self.cmd(f"read 0x{a:x} 0x{n:x}")
        return bytes.fromhex(r.split()[1][2:])

    def cfg_w(self, reg, v):
        self.outl(0xcf8, 0x80000000 | (SLOT << 11) | reg)
        self.outl(0xcfc, v)

    def cfg_r(self, reg):
        self.outl(0xcf8, 0x80000000 | (SLOT << 11) | reg)
        return self.inl(0xcfc)


class FrontEnd:
    def __init__(self, port: int):
        self.s = socket.create_connection(("127.0.0.1", port), timeout=5)
        self.buf = b""

    def send(self, line: str | bytes) -> None:
        self.s.sendall(line if isinstance(line, bytes) else line.encode() + b"\n")

    def lines(self, wait: float = 0.5, until: str = "") -> list[str]:
        """Lines from QEMU for `wait` seconds, or until the line `until` arrived."""
        out, end = [], time.monotonic() + wait
        self.s.settimeout(0.05)
        while time.monotonic() < end:
            try:
                chunk = self.s.recv(65536)
                if not chunk:
                    break
                self.buf += chunk
            except socket.timeout:
                pass
            while b"\n" in self.buf:
                l, self.buf = self.buf.split(b"\n", 1)
                out.append(l.decode())
            if until and until in out:
                break
        return out


def open_map(name: str):
    if WIN:
        return mmap.mmap(-1, SHM_SIZE, tagname=name)
    fd = os.open(name, os.O_RDWR)
    try:
        return mmap.mmap(fd, SHM_SIZE)
    finally:
        os.close(fd)


def pattern(w: int, h: int, seed: int) -> bytes:
    return bytes(((p * 37 + i * 91 + seed) & 255) for p in range(w * h) for i in range(4))


def main() -> int:
    qemu = sys.argv[1]
    keep = "--keep" in sys.argv
    qport, cport, mport = free_port(), free_port(), free_port()
    shm = (f"Local\\openstacks-cam-qtest-{os.getpid()}" if WIN
           else f"/dev/shm/openstacks-cam-qtest-{os.getpid()}")
    lsn = socket.socket()
    lsn.bind(("127.0.0.1", qport))
    lsn.listen(1)
    argv = [qemu, "-machine", "pc", "-accel", "qtest", "-display", "none", "-nodefaults",
            "-qtest", f"tcp:127.0.0.1:{qport}",
            "-monitor", f"tcp:127.0.0.1:{mport},server=on,wait=off",
            "-chardev", f"socket,id=ostcam,host=127.0.0.1,port={cport},server=on,wait=off",
            "-device", f"bstcamera,id=bstcam0,addr=0x{SLOT:x},chardev=ostcam,shm={shm},camera=on"]
    bios = Path(qemu).resolve().parent / "pc-bios"
    if bios.is_dir():
        argv[1:1] = ["-L", str(bios)]
    log = open(Path(os.environ.get("TMP", "/tmp")) / "camera_qtest.qemu.log", "w")
    proc = subprocess.Popen(argv, stdout=log, stderr=subprocess.STDOUT)
    lsn.settimeout(20)
    conn, _ = lsn.accept()
    q = QTest(conn)

    def hmp(cmd: str) -> str:
        with socket.create_connection(("127.0.0.1", mport), timeout=5) as m:
            m.settimeout(2)
            buf = b""
            while b"(qemu)" not in buf:
                chunk = m.recv(4096)
                if not chunk:
                    return ""
                buf += chunk
            m.sendall(cmd.encode() + b"\n")
            out = b""
            try:
                while out.count(b"(qemu)") < 1:
                    chunk = m.recv(4096)
                    if not chunk:               # QEMU closed it (quit)
                        break
                    out += chunk
            except (socket.timeout, ConnectionError):
                pass
            return out.decode(errors="replace")

    try:
        ids = q.cfg_r(0)
        check(ids == 0xb5741002, f"PCI id 1002:b574 (got {ids:08x})")
        check(q.cfg_r(0x3c) >> 8 & 0xff == 1, "INTx pin A")
        cap = q.cfg_r(0x04) >> 16 & 0x10
        check(cap == 0, "no capability list (no MSI: the driver takes the INTx path)")
        q.cfg_w(0x10, BAR0)
        q.cfg_w(0x14, BAR1)
        q.cfg_w(0x18, BAR2)
        q.cfg_w(0x1c, 0)
        bar2 = q.cfg_r(0x18)
        check(bar2 & 0xf == 0xc, f"BAR2 64-bit prefetchable (flags {bar2 & 0xf:x})")
        q.cfg_w(0x04, 0x6)

        fe = FrontEnd(cport)
        got = fe.lines(0.5)
        check(f"hello 1 {shm}" in got, f"front-end hello announces the mapping ({got})")
        mm = open_map(shm)

        check(q.readl(BAR0 + 0x30) == 1280, "MAXW 1280")
        sizes = []
        for i in range(q.readl(BAR0 + 0x40)):
            q.writel(BAR0 + 0x48, i)
            sizes.append((q.readl(BAR0 + 0x50), q.readl(BAR0 + 0x58)))
        check(sizes == [(1280, 720), (640, 480), (320, 240)], f"size table {sizes}")
        q.writel(BAR0 + 0x48, 99)
        check(q.readl(BAR0 + 0x50) == 0, "size table index out of range reads 0")

        # hostile sizes: refused at STREAMON, nothing asked of the host
        for w, h in ((99999, 480), (640, 0), (1282, 720), (641, 480), (0xffffffff, 0xffffffff)):
            q.writel(BAR0 + 0x10, w)
            q.writel(BAR0 + 0x18, h)
            q.writel(BAR0, 3)
            ok = q.readl(BAR0) & 2 == 0
            q.writel(BAR0, 1)
            check(ok, f"STREAMON refused for {w}x{h}")
        check(not any(l.startswith("start") for l in fe.lines(0.3)), "no start for bad sizes")

        # a real stream 64x48 (small: the Python reference is slow), queue 0 then 1
        W, H = 64, 48
        slot_b = (W * H * 2 + 4095) & ~4095
        q.writel(BAR0 + 0x10, W)
        q.writel(BAR0 + 0x18, H)
        q.writel(BAR0 + 0x38, 0)
        q.writel(BAR0, 1)
        q.writel(BAR0, 3)
        check(q.readl(BAR0) & 3 == 3, "STREAMON accepted (CTRL reads back 3)")
        # the first host frame within 500 ms of the start, else QEMU sends black meanwhile
        check(f"start {W} {H}" in fe.lines(2, until=f"start {W} {H}"), "front-end got start 64 48")
        q.writel(BAR0 + 0x20, 0)
        q.writel(BAR0 + 0x20, 0)          # double queue: ignored
        q.writel(BAR0 + 0x20, 7)          # bad slot: ignored
        q.writel(BAR0 + 0x20, 0xffffffff)
        q.writel(BAR0 + 0x20, 1)
        px = pattern(W, H, 13)
        mm[SHM_HDR:SHM_HDR + len(px)] = px
        fe.send(f"f 0 {W} {H}")
        check("a 0" in fe.lines(2, until="a 0"), "frame acked (a 0)")
        check(q.readl(BAR1) == 1 and q.readl(BAR1 + 4) == 0, "ready[0]=1, ready[1]=0 (queue order)")
        check(q.readl(BAR0 + 0x08) & 1 == 1, "STATUS frame ready")
        check(q.read(BAR2, W * H * 2) == bgra_to_yuyv(px, W, H, False), "slot 0 == reference YUYV")
        q.writel(BAR0 + 0x08, 0)
        # mirror on for the next frame, into slot 1 at PAGE_ALIGN(2wh)
        q.writel(BAR0 + 0x38, 1)
        px2 = pattern(W, H, 77)
        mm[SHM_HDR + SHM_HALF:SHM_HDR + SHM_HALF + len(px2)] = px2
        fe.send(f"f 1 {W} {H}")
        check("a 1" in fe.lines(2, until="a 1"), "frame acked (a 1)")
        check(q.readl(BAR1 + 4) == 1, "ready[1]=1")
        check(q.read(BAR2 + slot_b, W * H * 2) == bgra_to_yuyv(px2, W, H, True),
              "slot 1 == mirrored reference YUYV")
        # no slot queued: frames are dropped, buffers untouched
        before = q.read(BAR2, 64)
        fe.send(f"f 0 {W} {H}")
        fe.lines(0.3)
        check(q.read(BAR2, 64) == before, "no queued slot: frame dropped")
        # hostile front-end lines
        q.writel(BAR0 + 0x20, 0)
        q.writel(BAR1, 0)
        fe.send(f"f 0 {W * 2} {H}")       # wrong size
        fe.send("f 5 64 48")               # bad half
        fe.send("f 0 99999 99999")
        fe.send("f -1 64 48")
        fe.send(b"x" * 10000 + b"\n")      # overlong line
        fe.send(b"\x00\xff garbage\n")
        fe.lines(0.5)
        check(q.readl(BAR1) == 0, "bad frame lines deliver nothing")
        check(proc.poll() is None, "QEMU alive after hostile lines")
        # a host that stops delivering (unplugged camera): no black flicker for 3 s, then black
        time.sleep(1.5)
        check(q.readl(BAR1) == 0, "host silent 1.5 s after frames: no black frame yet")
        time.sleep(2.0)
        check(q.readl(BAR1) == 1 and q.read(BAR2, 8) == bytes([16, 128] * 4),
              "host silent 3.5 s: black frame")
        q.writel(BAR0 + 0x20, 0)

        # camera off mid-stream: stop to the front-end, black frames to the guest
        hmp("qom-set /machine/peripheral/bstcam0 camera off")
        check("stop" in fe.lines(0.5), "camera off: front-end got stop")
        fe.send(f"f 0 {W} {H}")            # a late host frame is not used
        time.sleep(0.8)
        fe.lines(0.1)
        check(q.readl(BAR1) == 1, "camera off: the queued slot completes (black frame)")
        blk = q.read(BAR2, W * H * 2)
        check(blk == bytes([16, 128, 16, 128]) * (W * H // 2), "camera off: the frame is black")
        out = hmp("qom-get /machine/peripheral/bstcam0 streaming")
        check("false" in out, "streaming reads false with the camera off")
        # STREAMOFF + STREAMON with the camera off: accepted, blocked, no start
        q.writel(BAR0, 1)
        fe.lines(0.2)
        q.writel(BAR0, 3)
        check(q.readl(BAR0) & 2 == 2, "camera off: STREAMON still accepted (HAL never wedges)")
        got = fe.lines(0.5)
        check("blocked" in got and not any(l.startswith("start") for l in got),
              f"camera off: 'blocked', no start ({got})")
        hmp("qom-set /machine/peripheral/bstcam0 camera on")
        check(any(l.startswith("start") for l in fe.lines(0.5)), "camera on mid-stream: start")
        ses = hmp("qom-get /machine/peripheral/bstcam0 stream-sessions")
        check(" 2" in ses or "\n2" in ses, f"stream-sessions counts camera-on streams ({ses.split()[-2:]})")
        # front-end reconnect while streaming gets start again
        fe.s.close()
        time.sleep(0.3)
        fe = FrontEnd(cport)
        got = fe.lines(0.5)
        check(f"hello 1 {shm}" in got and f"start {W} {H}" in got,
              f"reconnect: hello + start ({got})")
        q.writel(BAR0, 1)
        check("stop" in fe.lines(0.5), "STREAMOFF: stop")
        # a front-end that keeps streaming after a lost stop is told again
        fe.send(f"f 0 {W} {H}")
        check("stop" in fe.lines(1, until="stop"), "frame while stopped: QEMU repeats stop")
        # a burst of STREAMON/OFF toggles is coalesced and converges on the final state
        fe.lines(0.3)
        for _ in range(300):
            q.writel(BAR0, 3)
            q.writel(BAR0, 1)
        got = fe.lines(1.0)
        # (it was told "stop" already, so it may get nothing at all; never a final start)
        check(len(got) < 20 and got[-1:] in ([], ["stop"]),
              f"300 toggles coalesced: {len(got)} lines, last {got[-1:]}")
        q.writel(BAR0, 3)
        got = fe.lines(1.0, until=f"start {W} {H}")
        check(got[-1:] == [f"start {W} {H}"], "then STREAMON: start")
        # the wanted state is resent while connected (a lost line heals within 2 s)
        got = fe.lines(2.5, until=f"start {W} {H}")
        check(f"start {W} {H}" in got, "wanted state resent periodically")
        # VM stopped: nothing is written to guest memory, no IRQ
        q.writel(BAR0 + 0x20, 0)
        q.writel(BAR1, 0)
        hmp("stop")
        fe.send(f"f 0 {W} {H}")
        fe.lines(0.5)
        time.sleep(0.5)
        check(q.readl(BAR1) == 0, "VM stopped: no frame delivered")
        hmp("cont")
        fe.send(f"f 0 {W} {H}")
        fe.lines(0.5, until="a 0")
        check(q.readl(BAR1) == 1, "VM running again: frame delivered")
        if not WIN:
            # tmpfs holes SIGBUS whoever touches them when /dev/shm is full: all reserved
            st = os.stat(shm)
            check(st.st_blocks * 512 >= SHM_SIZE, f"frame file allocated ({st.st_blocks} blocks)")
            # someone shrinks the file under QEMU: no SIGBUS, frames ignored from then on
            q.writel(BAR0 + 0x20, 0)
            q.writel(BAR1, 0)
            os.truncate(shm, 4096)
            fe.send(f"f 0 {W} {H}")
            fe.lines(0.5)
            check(proc.poll() is None, "frame file shrunk under QEMU: alive (no SIGBUS)")
        # front-end error text with control characters is logged escaped, rate-limited
        for _ in range(200):
            fe.send(b"e bad \x1b[31mtext\x07\n")
        fe.lines(0.3)
        check(proc.poll() is None, "QEMU alive after 200 error lines")
        # guest-side ACPI eject (PIIX4 pcihp) is ignored: the device stays
        q.outl(0xae08, 1 << SLOT)
        time.sleep(0.3)
        check(q.cfg_r(0) == 0xb5741002, "ACPI eject ignored (not hot-pluggable)")
        q.writel(BAR0, 1)
        # device reset (system_reset) clears the state
        hmp("system_reset")
        time.sleep(0.3)
        check(proc.poll() is None, "QEMU alive at the end")
        mm.close()
    finally:
        try:
            hmp("quit")
        except Exception:
            pass
        try:
            proc.wait(10)
        except subprocess.TimeoutExpired:
            proc.kill()
    if not WIN:
        check(not os.path.exists(shm), "shm file removed at exit")
    print(f"summary: {len(FAILS)} failed")
    if keep:
        print("qemu log:", log.name)
    return 1 if FAILS else 0


if __name__ == "__main__":
    raise SystemExit(main())
