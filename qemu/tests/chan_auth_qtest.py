#!/usr/bin/env python3
"""Channel authentication of bstvmsg (controls) and bstcamera (NOTES 10af.4), with no guest.

    python qemu/tests/chan_auth_qtest.py <qemu-system-x86_64>

Starts QEMU with -accel qtest, both devices on localhost socket chardevs with a tokenfile,
and checks from a raw socket: a client that sends nothing, commands, a wrong or truncated
token or an overlong first line gets no byte and is disconnected by QEMU (no auth within
3 s, the rest at once), and the next client with the right token gets the greeting. Also:
QEMU refuses to start with a malformed tokenfile. Exit code 0 when every check passed.
"""
from __future__ import annotations

import os
import secrets
import socket
import subprocess
import sys
import tempfile
import time

FAILS = 0


def check(cond: bool, what: str) -> None:
    global FAILS
    print(("[PASS] " if cond else "[FAIL] ") + what, flush=True)
    if not cond:
        FAILS += 1


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def session(port: int, send: bytes, wait: float) -> tuple[bytes, float | None]:
    """Bytes received and when QEMU closed (None: still open after `wait` seconds)."""
    s = socket.create_connection(("127.0.0.1", port), 3)
    s.settimeout(0.1)
    t0 = time.monotonic()
    if send:
        s.sendall(send)
    got, closed = b"", None
    while time.monotonic() - t0 < wait:
        try:
            d = s.recv(65536)
        except socket.timeout:
            continue
        except OSError:
            closed = time.monotonic() - t0
            break
        if not d:
            closed = time.monotonic() - t0
            break
        got += d
    s.close()
    return got, closed


def start(qemu: str, tokfile: str, p_in: int, p_cam: int) -> subprocess.Popen:
    bios = os.path.join(os.path.dirname(os.path.abspath(qemu)), "pc-bios")
    tf = tokfile.replace(",", ",,")
    argv = [qemu, "-L", bios, "-machine", "pc", "-accel", "qtest", "-qtest", "null",
            "-display", "none", "-nodefaults",
            "-chardev", f"socket,id=ostin,host=127.0.0.1,port={p_in},server=on,wait=off",
            "-device", f"bstvmsg,input=ostin,tokenfile={tf}",
            "-chardev", f"socket,id=ostcam,host=127.0.0.1,port={p_cam},server=on,wait=off",
            "-device", f"bstcamera,chardev=ostcam,tokenfile={tf}"]
    return subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)


def wait_port(port: int, timeout: float = 20.0) -> bool:
    t_end = time.monotonic() + timeout
    while time.monotonic() < t_end:
        try:
            with socket.create_connection(("127.0.0.1", port), 0.5):
                return True
        except OSError:
            time.sleep(0.2)
    return False


def main() -> int:
    qemu = sys.argv[1]
    tok = secrets.token_hex(16)
    with tempfile.TemporaryDirectory(prefix="ostauth_") as d:
        tokfile = os.path.join(d, "x.token")
        with open(tokfile, "w") as f:
            f.write("not-hex")
        p = start(qemu, tokfile, free_port(), free_port())
        try:
            rc = p.wait(timeout=20)
        except subprocess.TimeoutExpired:
            p.kill()
            rc = None
        out = p.communicate()[0].decode(errors="replace")
        check(rc not in (None, 0) and "tokenfile" in out,
              f"malformed tokenfile: QEMU refuses to start (rc={rc})")

        with open(tokfile, "w") as f:
            f.write(tok + "\n")
        p_in, p_cam = free_port(), free_port()
        p = start(qemu, tokfile, p_in, p_cam)
        try:
            ok = wait_port(p_in) and wait_port(p_cam)
            check(ok, "QEMU up with both channels")
            if not ok:
                return 1
            time.sleep(3.5)          # the probes above were silent clients: let them drop
            evil = b"clipmode 3\nclip SGk=\nt 1 400 400\ns\nf 0 64 48\n"
            for name, port, greet in (("controls", p_in, b"F "), ("camera", p_cam, b"hello 1")):
                got, closed = session(port, b"", 5.0)
                check(got == b"" and closed is not None and 2.5 < closed < 4.5,
                      f"{name}: silent client gets nothing, dropped after ~3 s ({closed})")
                for label, data in (("commands without auth", evil),
                                    ("wrong token", b"auth " + b"0" * 32 + b"\n" + evil),
                                    ("token minus one char", f"auth {tok[:-1]}\n".encode()),
                                    ("token plus one char", f"auth {tok}0\n".encode()),
                                    ("overlong first line", b"auth " + b"a" * 4000),
                                    ("token then NUL + junk",
                                     f"auth {tok}".encode() + b"\0junk\n"),
                                    ("NUL inside the token",
                                     f"auth {tok[:8]}".encode() + b"\0" + tok[9:].encode()
                                     + b"\n")):
                    got, closed = session(port, data, 2.0)
                    check(got == b"" and closed is not None and closed < 1.0,
                          f"{name}: {label}: nothing received, dropped at once ({closed})")
                got, closed = session(port, f"auth {tok}\n".encode(), 1.0)
                check(got.startswith(greet) and closed is None,
                      f"{name}: right token: {got[:30]!r}")
                got, closed = session(port, f"auth {tok}\r\n".encode(), 1.0)
                check(got.startswith(greet), f"{name}: right token with CRLF accepted")
        finally:
            p.kill()
            log = p.communicate()[0].decode(errors="replace")
        check(tok not in log, "the token never appears in QEMU's output")
    print(f"{'OK' if not FAILS else 'FAILED'}: {FAILS} failure(s)")
    return 1 if FAILS else 0


if __name__ == "__main__":
    raise SystemExit(main())
