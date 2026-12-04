#!/usr/bin/env python3
"""Drive the test-only virtual gamepad of a running front-end (controls/vpad_test.py).

Start the app with OST_VIRTUAL_PAD=<port> (and a python with SDL2), then:

    python tools/gamepad_vpad.py 47911 attach "b 0 1" "sleep 0.3" "b 0 0" "a 0 -32768" detach

Commands: attach, detach, b <n> <0|1>, a <n> <value>, sleep <seconds> (see vpad_test.py).
Prints each reply.
"""
import socket
import sys
import time


def main() -> int:
    port, cmds = int(sys.argv[1]), sys.argv[2:]
    c = socket.create_connection(("127.0.0.1", port), timeout=5)
    f = c.makefile("rw", encoding="ascii", newline="\n")
    rc = 0
    for cmd in cmds:
        if cmd.startswith("sleep"):
            time.sleep(float(cmd.split()[1]))
            continue
        f.write(cmd + "\n")
        f.flush()
        r = f.readline().strip()
        print(f"{cmd!r}: {r}")
        rc |= r != "ok"
    return rc


if __name__ == "__main__":
    sys.exit(main())
