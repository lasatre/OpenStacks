#!/usr/bin/env python3
"""Open-file limit of a Linux QEMU with a shared folder (NOTES 10af.6), with no guest.

    python3 qemu/tests/nofile_qtest.py <qemu-system-x86_64>

The shared folder holds one host fd per open guest handle (up to 1536). Checks:
1. started with a low soft limit (`ulimit -Sn 256`), QEMU runs with soft = hard
   (/proc/<pid>/limits; QEMU's own os_setup_limits), so the usual 1024 is not the cap;
2. started with a low hard limit (1024), vbox-vmmdev caps the shared-folder handles at
   hard - 512 and says so in its log.
Linux only (exit 0 with a SKIP line elsewhere). Exit code 0 when every check passed.
"""
from __future__ import annotations

import os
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


def run(qemu: str, share: str, soft: int, hard: int | None) -> tuple[str, str]:
    import resource

    def limits():
        h = hard if hard is not None else resource.getrlimit(resource.RLIMIT_NOFILE)[1]
        resource.setrlimit(resource.RLIMIT_NOFILE, (soft, h))

    bios = os.path.join(os.path.dirname(os.path.abspath(qemu)), "pc-bios")
    p = subprocess.Popen([qemu, "-L", bios, "-machine", "pc", "-accel", "qtest", "-qtest", "null",
                          "-display", "none", "-nodefaults", "-device",
                          f"vbox-vmmdev,sf0-name=Share,sf0-path={share}"],
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT, preexec_fn=limits)
    time.sleep(1.5)                      # past os_setup_limits and realize
    lim = ""
    try:
        with open(f"/proc/{p.pid}/limits") as f:
            lim = next((l for l in f if l.startswith("Max open files")), "")
    except OSError:
        pass
    p.kill()
    return lim, p.communicate()[0].decode(errors="replace")


def main() -> int:
    if not sys.platform.startswith("linux"):
        print("[SKIP] Linux only")
        return 0
    qemu = sys.argv[1]
    with tempfile.TemporaryDirectory(prefix="ostnofile_") as share:
        lim, log = run(qemu, share, 256, None)
        f = lim.split()
        check(len(f) >= 5 and f[3] == f[4],
              f"soft limit 256 at launch: QEMU runs with soft = hard ({' '.join(f[3:5])})")
        check("capped" not in log or f[4] != "unlimited" and int(f[4]) < 2048,
              "no shared-folder cap with a high hard limit")
        lim, log = run(qemu, share, 1024, 1024)
        check("handles capped at 512" in log,
              "hard limit 1024: shared folder handles capped at 512 ("
              + (next((l for l in log.splitlines() if "capped" in l), "no log line")) + ")")
    print(f"{'OK' if not FAILS else 'FAILED'}: {FAILS} failure(s)")
    return 1 if FAILS else 0


if __name__ == "__main__":
    raise SystemExit(main())
