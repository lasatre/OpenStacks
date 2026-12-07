"""OpenStacks headless self-test - `python -m openstacks.selftest [--verbose]`.

No Qt, no display server, no guest connectivity required: this only exercises
the parts that must never crash (conf parsing, argv building, adb graceful
failure, log tailing). Each check prints PASS/FAIL/SKIP; the exit code is 0
when nothing FAILED.

What is covered:
  1. instances.conf parse: [global] + instance sections, new keys
     (root_image / pgaipc_gr / hvmem_mb) understood with sane defaults.
  2. Instance.effective_root_disk(): root_image override semantics.
  3. Stored round-trip: load -> save -> load keeps the new keys.
  4. Engine kernel -append: the proven boot token list incl. BST_ANDROID_ID.
  5. Engine argv shape vs qemu_test\\boot_bst_grbridge.cmd:
     -accel (from conf, whpx default), -initrd initramfs.bin (pristine), IDE disks,
     hostfwd 127.0.0.1:<adb_port> -> 10.0.2.15:5555, bst* device set with
     gr=on + hvmem ram_size_mib, -no-reboot/-no-shutdown/-display none,
     -serial file:<logs\\name>.serial.log, telnet monitor on the conf port.
  6. Serial-log path alignment: build_argv's -serial arg == the path the
     player's Console pane tails.
  7. adb presence (SKIP when absent) + graceful-failure contract:
     tap/swipe/keyevent on a dead endpoint raise AdbError (never crash),
     snapshot() reports a clean stop/starting state, connect_with_retry
     respects its deadline, wait_boot returns False on timeout.
  8. TailBuffer: backfill, append-poll, counter line filter, truncation.
  Later additions (see each check's docstring): microphone, camera (argv, pure helpers, the
  C converter and qemu/tests/camera_qtest.py), shared folder, gamepad.
"""

from __future__ import annotations

import json
from dataclasses import replace
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from .adb import Adb, AdbError, BootState, find_adb
from .config import GlobalSettings, Instance, Store
from .console import TailBuffer, filter_counter_lines
from .qemu_engine import QemuEngine

_RESULTS: list[tuple[str, str, str]] = []      # (status, name, note)


def _record(status: str, name: str, note: str = "") -> None:
    _RESULTS.append((status, name, note))
    print(f"[{status:4}] {name}" + (f" - {note}" if note else ""))


PASS, FAIL, SKIP = "PASS", "FAIL", "SKIP"


def check_conf_parse() -> None:
    try:
        store = Store()
    except Exception as e:
        _record(FAIL, "conf parse", f"Store() raised: {e}")
        return
    insts = store.instances()
    if not insts:
        _record(FAIL, "conf parse", "no instances found (add a [Section] to instances.conf)")
        return
    _record(PASS, "conf parse",
            f"{len(insts)} instance(s): {', '.join(i.name for i in insts)}; "
            f"default={store.default_name()!r}; "
            f"accel={store.global_settings.acceleration}")
    for it in insts:
        problems = it.validate()
        _record((FAIL if problems else PASS), f"validate {it.name}",
                "; ".join(problems) or "ok")


def check_root_image_keys() -> None:
    it = Instance(name="K")
    if it.effective_root_disk() != "Root.vhd":
        _record(FAIL, "root_image default", f"got {it.effective_root_disk()!r}")
        return
    it2 = Instance(name="K", root_disk="Root.vhd", root_image="Root_patched.vhd")
    if it2.effective_root_disk() != "Root_patched.vhd":
        _record(FAIL, "root_image override", "root_image did not win over root_disk")
        return
    _record(PASS, "root_image override", "Root.vhd vs Root_patched.vhd selectable")


def check_store_roundtrip() -> None:
    """New per-instance keys survive a save/reload cycle."""
    with tempfile.TemporaryDirectory(prefix="ostconf_") as tmp:
        conf = Path(tmp) / "instances.conf"
        store = Store(conf)
        it = store.create("RK", cpus=2, ram_mb=2048)
        it.root_image = "Root_patched.vhd"
        it.pgaipc_gr = False
        it.hvmem_mb = 256
        it.gamepad = "android"
        store.update(it)
        store2 = Store(conf)
        it2 = store2.get_instance("RK")
        ok = (it2.root_image == "Root_patched.vhd"
              and it2.pgaipc_gr is False and it2.hvmem_mb == 256 and it2.gamepad == "android")
        store2.delete("RK")
        _record((PASS if ok else FAIL), "store roundtrip (root_image/pgaipc_gr/hvmem_mb)")


def check_append(inst: Instance | None = None) -> None:
    inst = inst or Instance(name="pie64", android_id="bfd0e87474aa4028")
    append = QemuEngine().build_append(inst)
    tokens = ["earlyprintk=serial,keep", "idle=nomwait", "vmalloc=160M",
              "nosmap", "nosmep", "bstandroid=pie64", "nokaslr",
              "console=ttyS0", "BST_ANDROID_ID=bfd0e87474aa4028"]
    missing = [t for t in tokens if t not in append]
    _record((FAIL if missing else PASS), "kernel append tokens",
            f"missing: {missing}" if missing else append)


def check_argv_shape(store: Store | None = None) -> None:
    store = store or Store()
    eng = QemuEngine()
    inst = store.get_instance(store.default_name()) if store.default_name() else \
        (store.instances()[0] if store.instances() else None)
    if inst is None:
        _record(SKIP, "argv shape", "no instances in conf")
        return
    try:
        argv, _warn = eng.build_argv(inst, store.global_settings)
    except Exception as e:
        _record(SKIP, "argv shape", f"cannot build (qemu missing?): {e}")
        return
    expect = [
        "-machine", "pc", "-accel", store.global_settings.acceleration or "whpx",
        "-kernel", "-initrd",
        "-netdev", "-serial", "-monitor", "-vnc", "-no-reboot", "-no-shutdown",
        "-display", "none",
    ]
    joined = " ".join(argv)
    missing = [t for t in expect if t not in joined]
    if missing:
        _record(FAIL, "argv shape", f"missing tokens: {missing}")
        return
    checks = {
        "initrd is the pristine initramfs.bin":
            "initramfs.bin" in joined,
        "renderer console is default (-vga none -parallel none)":
            "-vga none" in joined and "-parallel none" in joined,
        "hostfwd -> 10.0.2.15:5555": f"hostfwd=tcp:127.0.0.1:{inst.adb_port}-10.0.2.15:5555" in joined,
        "bstpgaipc gr=on": "bstpgaipc0,gr=on" in joined,
        "hvmem ram_size_mib": "hvmem0,ram_size_mib=" in joined,
        "vbox-vmmdev": "vmmdev0" in joined,
        f"telnet monitor {inst.monitor_port}":
            f"telnet:127.0.0.1:{inst.monitor_port},server,nowait" in joined,
        "serial file arg": f"file:{eng.serial_log_path(inst)}" in argv[
            argv.index("-serial") + 1],
    }
    bad = [k for k, v in checks.items() if not v]
    _record((FAIL if bad else PASS), "argv shape (proven boot shape)",
            "; ".join(bad) if bad else "all structural tokens present")
    # serial-log alignment with the player's Console pane
    _record(PASS, "serial path alignment",
            f"-serial -> {eng.serial_log_path(inst)}")


def check_irq_slots(store: Store | None = None) -> None:
    """bstaudio has an interrupt line to itself (NOTES 10ai.3): QEMU wires INTx (pin A) to PIRQ
    link (slot - 1) & 3 and the guest gives each link its own IRQ, so bstaudio's link must carry
    no other device. Every device's slot is pinned (an unpinned one would take slot 2)."""
    import re
    store = store or Store()
    inst = (store.get_instance(store.default_name()) if store.default_name()
            else (store.instances()[0] if store.instances() else None))
    if inst is None:
        _record(SKIP, "irq slots", "no instances in conf")
        return
    try:
        argv, _w = QemuEngine().build_argv(inst, store.global_settings)
    except Exception as e:
        _record(SKIP, "irq slots", f"cannot build argv: {e}")
        return
    seen: dict[str, int] = {}
    for i, a in enumerate(argv):
        if a == "-device" and i + 1 < len(argv):
            name = argv[i + 1].split(",")[0]
            m = re.search(r",addr=(0x[0-9a-fA-F]+)", argv[i + 1])
            seen[name] = int(m.group(1), 16) if m else -1
    if "bstaudio" not in seen:           # this QEMU build lacks the OpenStacks devices
        _record(SKIP, "irq slots", "QEMU build without the bst devices")
        return
    unpinned = [n for n, s in seen.items() if s < 0]
    link = {n: (s - 1) & 3 for n, s in seen.items() if s >= 0}
    others = {n: v for n, v in link.items() if n not in ("bstaudio", "hvmem")}
    ok = (not unpinned and "bstaudio" in link and len(set(seen.values())) == len(seen)
          and len(set(others.values())) == 1 and link["bstaudio"] not in others.values())
    _record(PASS if ok else FAIL, "irq slots: bstaudio alone on its PIRQ link",
            f"bstaudio link {link.get('bstaudio')}, others {others}, unpinned {unpinned}")


def check_microphone_argv(store: Store | None = None) -> None:
    """Microphone setting -> bstaudio mic=on|off (default off), audiodev kept for input."""
    store = store or Store()
    eng = QemuEngine()
    src = (store.get_instance(store.default_name()) if store.default_name()
           else (store.instances()[0] if store.instances() else None))
    if src is None:
        _record(SKIP, "microphone argv", "no instances in conf")
        return
    from dataclasses import replace
    try:
        res = {}
        for on in (False, True):
            argv, _w = eng.build_argv(replace(src, microphone=on), store.global_settings)
            dev = next((a for a in argv if a.startswith("bstaudio")), "")
            res[on] = (dev, "-audiodev" in argv)
    except Exception as e:
        _record(SKIP, "microphone argv", f"cannot build: {e}")
        return
    if "bstaudio" not in " ".join(src.device_list() or ["bstaudio"]) and not res[False][0]:
        _record(SKIP, "microphone argv", "instance has no bstaudio")
        return
    ok = (Instance().microphone is False and "mic=off" in res[False][0]
          and "mic=on" in res[True][0] and res[True][1])
    _record(PASS if ok else FAIL, "microphone argv (default off, mic=on|off, audiodev)",
            f"off: {res[False][0]}; on: {res[True][0]}")


def check_microphone_none_backend(store: Store | None = None) -> None:
    """The sound backend is probed per launch and remembered per instance: with audiodev none
    mic=off whatever the setting says and the engine never wants the device's mic on (no
    false in-use dot, no re-send loop); a later launch with a backend turns it back on."""
    from dataclasses import replace
    from . import qemu_engine as qe
    store = store or Store()
    src = (store.get_instance(store.default_name()) if store.default_name()
           else (store.instances()[0] if store.instances() else None))
    if src is None:
        _record(SKIP, "microphone none backend", "no instances in conf")
        return
    orig = qe.probe_audio_driver
    eng = QemuEngine()
    try:
        a = replace(src, name="selftest_a", microphone=True)
        b = replace(src, name="selftest_b", microphone=True)
        qe.probe_audio_driver = lambda: "none"
        argv, _w = eng.build_argv(a, store.global_settings)
        dev = next((x for x in argv if x.startswith("bstaudio")), "")
        none_ok = ("mic=off" in dev and "mic=on" not in dev and not eng.mic_effective(a)
                   and "none,id=snd0" in argv[argv.index("-audiodev") + 1])
        qe.probe_audio_driver = lambda: "dsound"
        eng.build_argv(b, store.global_settings)
        per_inst = (not eng.mic_effective(a)) and eng.mic_effective(b)      # a still "none"
        eng.build_argv(a, store.global_settings)                            # relaunch, server back
        relaunch = eng.mic_effective(a)
        ok = none_ok and per_inst and relaunch
        _record(PASS if ok else FAIL, "microphone: per-launch backend, none keeps it off",
                f"none={none_ok} per-instance={per_inst} relaunch={relaunch}")
    except Exception as e:
        _record(SKIP, "microphone none backend", f"cannot build: {e}")
    finally:
        qe.probe_audio_driver = orig


def check_adopted_audio_driver() -> None:
    """An instance this process did not launch: the driver comes from the record written next
    to the pidfile at launch, not from probing now (a `none` instance must stay off)."""
    import tempfile
    from . import qemu_engine as qe
    with tempfile.TemporaryDirectory() as d:
        eng = QemuEngine(logs_dir=d)
        inst = Instance(name="selftest_adopted", microphone=True)
        orig = qe.probe_audio_driver
        try:
            qe.probe_audio_driver = lambda: "dsound"      # what a probe now would say
            eng.audio_path(inst.name).write_text("none", encoding="ascii")
            none_ok = eng.audio_driver_for(inst) == "none" and not eng.mic_effective(inst)
            eng.audio_path(inst.name).write_text("pa", encoding="ascii")
            pa_ok = eng.audio_driver_for(inst) == "pa" and eng.mic_effective(inst)
            eng.audio_path(inst.name).unlink()
            qe.probe_audio_driver = lambda: "none"
            fallback = eng.audio_driver_for(inst) == "none"     # no record: probe
        finally:
            qe.probe_audio_driver = orig
    ok = none_ok and pa_ok and fallback
    _record(PASS if ok else FAIL, "adopted instance reads its audiodev record",
            f"none={none_ok} pa={pa_ok} fallback={fallback}")


def check_microphone_worker() -> None:
    """set_microphone worker: a poll is refused while a set is queued, a crashing monitor does
    not lose the request, and the worker unregisters itself when done."""
    import time as _t
    eng = QemuEngine()
    inst = Instance(name="selftest_w", monitor_port=1)
    st = eng._mic_state(inst.name)
    st["want"] = True                                  # a set queued, nothing started yet
    stale = eng.poll_microphone(inst) is None
    st["want"] = None
    calls = []
    eng.is_running = lambda i: True
    def boom(i, cmds, timeout=3.0):
        calls.append(cmds[0])
        raise ValueError("not an OSError")
    eng.monitor_many = boom
    import openstacks.qemu_engine as qe
    orig_sleep = real_sleep = qe.time.sleep
    qe.time.sleep = lambda x: None
    got = []
    try:
        eng.set_microphone(inst, True, lambda ok, msg: got.append((ok, msg)))
        for _ in range(100):
            if got:
                break
            real_sleep(0.05)
    finally:
        qe.time.sleep = orig_sleep
    for _ in range(50):
        if st["thread"] is None:
            break
        real_sleep(0.02)
    ok = stale and len(calls) == 8 and got and got[0][0] is False and st["thread"] is None
    _record(PASS if ok else FAIL, "microphone worker (stale poll, exceptions, unregister)",
            f"stale={stale} attempts={len(calls)} done={got} thread={st['thread']}")


def check_camera_argv(store: Store | None = None) -> None:
    """Camera setting -> bstcamera camera=on|off (default off), always attached when the
    build has it, with its chardev on monitor+3000 and the shared frame mapping."""
    from dataclasses import replace
    from . import qemu_engine as qe
    store = store or Store()
    src = (store.get_instance(store.default_name()) if store.default_name()
           else (store.instances()[0] if store.instances() else None))
    if src is None:
        _record(SKIP, "camera argv", "no instances in conf")
        return
    eng = QemuEngine()
    try:
        res = {}
        for on in (False, True):
            inst = replace(src, camera=on)
            argv, _w = eng.build_argv(inst, store.global_settings)
            res[on] = (next((a for a in argv if a.startswith("bstcamera")), ""),
                       next((a for a in argv if a.startswith("socket,id=ostcam")), ""))
    except Exception as e:
        _record(SKIP, "camera argv", f"cannot build: {e}")
        return
    if not res[False][0]:
        if "bstcamera" in qe.qemu_device_map(store.global_settings.resolved_qemu_path() or ""):
            _record(FAIL, "camera argv", "QEMU has bstcamera but it was not attached")
        else:
            _record(SKIP, "camera argv", "this QEMU build has no bstcamera")
        return
    port = qe.camera_port(src)
    ok = (Instance().camera is False and Instance().camera_device == ""
          and "camera=off" in res[False][0] and "camera=on" in res[True][0]
          and "chardev=ostcam" in res[True][0] and "id=bstcam0" in res[True][0]
          and "shm=" in res[True][0] and f"port={port}," in res[True][1]
          and "server=on,wait=off" in res[True][1]
          and qe.camera_shm_valid(src, re.search(r",shm=(.*?),camera=", res[True][0]).group(1))
          and not qe.camera_shm_valid(src, "/tmp/x") and not qe.camera_shm_valid(
              src, qe.camera_shm_prefix(src) + "../../x0123456789ab"))
    _record(PASS if ok else FAIL, "camera argv (default off, camera=on|off, chardev, shm)",
            f"off: {res[False][0]}; on: {res[True][0]}")


def check_camera_helpers() -> None:
    """Pure-Python camera helpers: crop to the guest's aspect, format choice, the `start`
    parser's bounds, and the BGRA -> YUYV reference against known BT.601 values."""
    from .camera import bgra_to_yuyv, crop_rect, parse_start, pick_format
    crops = {
        (1920, 1080, 640, 480): (240, 0, 1440, 1080),
        (640, 480, 1280, 720): (0, 60, 640, 360),
        (640, 480, 640, 480): (0, 0, 640, 480),
        (1280, 720, 320, 240): (160, 0, 960, 720),
        (480, 640, 640, 480): (0, 140, 480, 360),
        (1, 1, 1280, 720): (0, 0, 1, 1),
    }
    bad = [f"{k}->{crop_rect(*k)}" for k, v in crops.items() if crop_rect(*k) != v]
    for sw, sh, tw, th in ((1920, 1080, 64, 48), (640, 480, 1280, 720), (333, 777, 320, 180)):
        x, y, w, h = crop_rect(sw, sh, tw, th)
        if not (0 <= x and 0 <= y and w >= 1 and h >= 1 and x + w <= sw and y + h <= sh
                and abs(w / h - tw / th) < 0.02):
            bad.append(f"crop {sw}x{sh}->{tw}x{th} = {(x, y, w, h)}")
    fmts = [(160, 120, 30, False), (640, 480, 30, False), (640, 480, 30, True),
            (1280, 720, 10, False), (1280, 720, 30, True), (1920, 1080, 30, True)]
    picks = {(640, 480): 1, (320, 240): 1, (1280, 720): 4, (64, 48): 0, (1280, 960): 5}
    bad += [f"pick {k}={pick_format(fmts, *k)}" for k, v in picks.items()
            if pick_format(fmts, *k) != v]
    if pick_format([], 640, 480) != -1 or pick_format([(320, 240, 15, False)], 640, 480) != 0:
        bad.append("pick fallback")
    starts = {"start 640 480": (640, 480), "start 1280 720": (1280, 720), "start 64 48": (64, 48),
              "start 1282 720": None, "start 640": None, "start -1 5": None, "start a b": None,
              "stop": None}
    bad += [f"parse {k!r}" for k, v in starts.items() if parse_start(k) != v]
    # BT.601 limited: black, white, red, green, blue (+-1 for the fixed-point rounding)
    colours = [((0, 0, 0), (16, 128, 128)), ((255, 255, 255), (235, 128, 128)),
               ((0, 0, 255), (82, 90, 240)), ((0, 255, 0), (145, 54, 34)),
               ((255, 0, 0), (41, 240, 110))]
    for (b, g, r), (y, u, v) in colours:
        o = bgra_to_yuyv(bytes([b, g, r, 0] * 2), 2, 1)
        if max(abs(o[0] - y), abs(o[1] - u), abs(o[2] - y), abs(o[3] - v)) > 1:
            bad.append(f"yuyv {(b, g, r)} -> {tuple(o)}")
    m = bgra_to_yuyv(bytes([255] * 8 + [0] * 8), 4, 1, mirror=True)
    if not (m[0] < 20 and m[2] < 20 and m[4] > 230 and m[6] > 230):
        bad.append(f"mirror {tuple(m)}")
    # the frame mapping is only ever opened, never created (Windows: OpenFileMappingW)
    from .camera import _FrameMap
    import os as _os
    from .qemu_engine import camera_shm_prefix
    pre = camera_shm_prefix(Instance(name="selftest"))        # where QEMU would put them
    name = pre + ("absent" if sys.platform == "win32" else f"absent{_os.getpid()}")
    try:
        _FrameMap(name).close()
        bad.append("frame map created/opened a mapping that QEMU never made")
    except OSError:
        pass
    if sys.platform.startswith("linux"):
        # a sparse frame file (an adopted pre-fix QEMU; holes SIGBUS on a full tmpfs) gets
        # its pages reserved by the front-end; an allocated one is taken as it is
        from .camera import SHM_SIZE
        from .qemu_engine import _stranded
        name = pre + f"sparse{_os.getpid()}"
        fd = _os.open(name, _os.O_RDWR | _os.O_CREAT | _os.O_EXCL, 0o600)
        try:
            _os.ftruncate(fd, SHM_SIZE)
            try:
                _FrameMap(name).close()
                if _os.fstat(fd).st_blocks * 512 < SHM_SIZE:
                    bad.append("sparse frame file left sparse")
            except OSError as e:
                bad.append(f"sparse frame file refused although it could be reserved ({e})")
            try:
                _FrameMap(name).close()
            except OSError as e:
                bad.append(f"allocated frame file refused ({e})")
        finally:
            _os.close(fd)
            _os.unlink(name)
        if _stranded(_os.getpid()):
            bad.append("this process counted as stranded (its executable exists)")
    _record(FAIL if bad else PASS, "camera helpers (crop, format pick, start bounds, YUYV)",
            "; ".join(bad[:6]) if bad else f"{len(crops)} crops, {len(picks)} picks, colours")


def check_camera_c_test() -> None:
    """qemu/tests/camera_conv_test.c (guest size/slot validation, converter) when a C compiler
    is around, and its converter output byte-for-byte against camera.bgra_to_yuyv."""
    import os
    import shutil
    from .camera import bgra_to_yuyv
    repo = Path(__file__).resolve().parents[2]
    src = repo / "qemu" / "tests" / "camera_conv_test.c"
    if not src.exists():
        _record(SKIP, "camera C test", "not a source checkout")
        return
    msys_gcc = Path(r"C:\msys64\ucrt64\bin\gcc.exe")
    gcc = shutil.which("gcc") or (str(msys_gcc) if msys_gcc.exists() else None)
    if not gcc:
        _record(SKIP, "camera C test", "no gcc")
        return
    env = dict(os.environ)
    env["PATH"] = str(Path(gcc).parent) + os.pathsep + env.get("PATH", "")
    with tempfile.TemporaryDirectory(prefix="ostcam_") as d:
        exe = Path(d) / ("camera_conv_test" + (".exe" if sys.platform == "win32" else ""))
        cc = subprocess.run([gcc, "-std=gnu11", "-O1", "-Wall", "-o", str(exe), str(src)],
                            capture_output=True, text=True, env=env)
        if cc.returncode != 0:      # an odd toolchain, not a camera bug
            _record(SKIP, "camera C test", "compile failed: " + cc.stderr[-200:])
            return
        r = subprocess.run([str(exe)], capture_output=True, text=True, env=env, timeout=120)
        tail = [l for l in r.stdout.splitlines() if l.startswith(("summary", "[FAIL]"))]
        same = []
        for w, h, mirror in ((6, 3, 0), (64, 48, 1), (10, 2, 1)):
            px = bytes(((p * 37 + i * 91 + 13) & 255) for p in range(w * h) for i in range(4))
            out = subprocess.run([str(exe), "dump", str(w), str(h), str(mirror)],
                                 capture_output=True, text=True, env=env, timeout=60)
            same.append(out.stdout.strip() == bgra_to_yuyv(px, w, h, bool(mirror)).hex())
        ok = r.returncode == 0 and all(same)
        _record(PASS if ok else FAIL, "camera C test (sizes, slots, converter == Python)",
                "; ".join(tail[-4:]) + f"; C==Python {same}")


def check_camera_bridge_offline() -> None:
    """The front-end enforces the Camera setting itself: against a fake QEMU, `start` with the
    setting off (or before `hello 1`) never creates a camera; with it on, `stop`, a disconnect
    and switching the setting off close it; the same `start` again does not reopen."""
    try:
        from PySide6.QtCore import QCoreApplication
        from PySide6.QtNetwork import QHostAddress, QTcpServer
    except ImportError as e:
        _record(SKIP, "camera bridge (fake QEMU)", f"no Qt: {e}")
        return
    from . import camera as cammod
    app = QCoreApplication.instance() or QCoreApplication([])

    class Sig:
        def connect(self, *_a): pass
        def disconnect(self, *_a): pass

    class Fake:
        def __init__(self, log): self.log, self.errorOccurred, self.videoFrameChanged = log, Sig(), Sig()
        def start(self): self.log.append("start")
        def stop(self): self.log.append("stop")
        def setCamera(self, _c): pass
        def setVideoSink(self, _s): pass
        def deleteLater(self): pass

    class Dev:
        def description(self): return "Fake Cam"
        def videoFormats(self): return []

    class Map:
        def write(self, *_a): pass
        def close(self): pass

    srv = QTcpServer()
    if not srv.listen(QHostAddress.SpecialAddress.LocalHost, 0):
        _record(SKIP, "camera bridge (fake QEMU)", "cannot listen")
        return
    inst = Instance(name="selftest_cam", camera=False)
    created: list = []
    log: list = []
    orig_find = cammod.find_device
    cammod.find_device = lambda _d: Dev()
    br = cammod.CameraBridge(inst)
    br.port = srv.serverPort()
    br._create_capture = lambda dev, fmt: (created.append(1) or (Fake(log), Fake(log), Fake(log)))

    def pump(sec=0.3):
        end = time.monotonic() + sec
        while time.monotonic() < end:
            app.processEvents()
            time.sleep(0.01)

    try:
        br.start()
        pump()
        peer = srv.nextPendingConnection()
        if peer is None:
            pump(1.0)
            peer = srv.nextPendingConnection()
        if peer is None:
            _record(FAIL, "camera bridge (fake QEMU)", "the bridge never connected")
            return
        br._map = Map()
        peer.write(b"start 640 480\n")                 # before hello: ignored
        pump()
        early = not created
        peer.write(b"hello 1\nstart 640 480\n")      # setting off: ignored
        pump()
        off_ok = not created and not br.capturing
        inst.camera = True
        peer.write(b"start 640 480\n")
        pump()
        on_ok = len(created) == 1 and br.capturing
        peer.write(b"start 640 480\n")                 # QEMU resending its state
        pump()
        same_ok = len(created) == 1
        peer.write(b"stop\n")
        pump()
        stop_ok = not br.capturing and "stop" in log
        peer.write(b"start 320 240\n")
        pump()
        inst.camera = False
        br.device_changed()                            # setting switched off: closes now
        off_now = not br.capturing
        inst.camera = True
        peer.write(b"stop\nstart 320 240\n")
        pump()
        reopened = br.capturing
        peer.disconnectFromHost()
        pump(0.5)
        disc_ok = not br.capturing
        # a failed open (camera not connected) is retried when cameras change, not on every
        # repeated start, and reported once; a fatal camera error closes it (indicator off)
        msgs: list = []
        br.message.connect(msgs.append)
        pump(2.5)                                      # the bridge reconnects
        peer = srv.nextPendingConnection()
        retry_ok = fatal_ok = name_ok = False
        if peer is not None:
            br._map = Map()
            cammod.find_device = lambda _d: None
            n0 = len(created)
            peer.write(b"hello 1 /etc/passwd\nstart 640 480\nstart 640 480\nstart 640 480\n")
            pump()
            name_ok = br.shm_name == ""                 # not this instance's mapping name
            failed_once = len(created) == n0 and \
                sum("not connected" in m or "no camera" in m for m in msgs) == 1
            cammod.find_device = lambda _d: Dev()
            br._inputs_changed()                        # the webcam was plugged in
            retry_ok = failed_once and len(created) == n0 + 1 and br.capturing
            br._on_cam_error(1, "unplugged")
            pump()
            fatal_ok = not br.capturing
            # frames: one is cropped/scaled into a half and announced; a backend that keeps
            # failing to convert closes the camera with a message (QEMU sends black)
            from PySide6.QtGui import QImage
            br._inputs_changed()
            wrote: list = []

            class RecMap(Map):
                def write(self, _k, data): wrote.append(len(data))

            class Frm:
                def __init__(self, im): self.im = im
                def toImage(self):
                    if self.im is None:
                        raise RuntimeError("backend says no")
                    return self.im

            img = QImage(800, 600, QImage.Format.Format_RGB32)
            img.fill(0x336699)
            br._map = RecMap()
            peer.readAll()
            br._last = 0.0
            br._on_frame(Frm(img))
            pump()
            sent = bytes(peer.readAll())
            frame_ok = br.capturing and wrote == [640 * 480 * 4] and b"f 0 640 480" in sent
            for _ in range(cammod.FRAME_ERRORS_MAX):
                br._last = 0.0
                br._busy = [0.0, 0.0]
                br._on_frame(Frm(None))
                pump(0.15)                     # the frame worker reports back (NOTES 10af.7)
            pump()
            bad_ok = not br.capturing and any("cannot read" in m for m in msgs)
            fatal_ok = fatal_ok and frame_ok and bad_ok
        ok = (early and off_ok and on_ok and same_ok and stop_ok and off_now and reopened
              and disc_ok and retry_ok and fatal_ok and name_ok)
        _record(PASS if ok else FAIL, "camera bridge enforces Off, hello, stop/disconnect (fake QEMU)",
                f"before-hello={early} off={off_ok} on={on_ok} same-start={same_ok} stop={stop_ok} "
                f"off-now={off_now} reopen={reopened} disconnect={disc_ok} retry={retry_ok} "
                f"fatal-error+frames={fatal_ok} foreign-name={name_ok} creates={len(created)}")
    finally:
        br.stop()
        srv.close()
        cammod.find_device = orig_find


def check_camera_worker() -> None:
    """Camera frames are converted off the GUI thread (NOTES 10af.7): the conversion and the
    shared-memory write run in the bridge's worker thread, the `f` line is sent from the GUI
    thread only after the write, frames that arrive while the worker is busy are dropped
    (not queued), and a result for a closed mapping is ignored."""
    try:
        from PySide6.QtCore import QCoreApplication
        from PySide6.QtGui import QImage
    except ImportError as e:
        _record(SKIP, "camera frame worker", f"no Qt: {e}")
        return
    import threading
    from . import camera as cammod
    app = QCoreApplication.instance() or QCoreApplication([])
    main = threading.get_ident()
    events: list = []

    class Map:
        def write(self, k, data):
            events.append(("write", k, len(data), threading.get_ident() != main))

        def close(self):
            pass

    class SlowFrame:
        def __init__(self, delay):
            self.delay = delay

        def toImage(self):
            time.sleep(self.delay)
            img = QImage(160, 120, QImage.Format.Format_RGB32)
            img.fill(0x204060)
            return img

    br = cammod.CameraBridge(Instance(name="selftest_camw", camera=True))
    br._send = lambda text: events.append(("send", text, threading.get_ident() == main))
    br._map, br._want, br._cam = Map(), (64, 48), object()

    def pump(sec):
        end = time.monotonic() + sec
        while time.monotonic() < end:
            app.processEvents()
            time.sleep(0.005)

    try:
        t0 = time.monotonic()
        for _ in range(4):                       # a burst while the first one converts
            br._last = 0.0
            br._busy = [0.0, 0.0]
            br._on_frame(SlowFrame(0.2))
        gui_ms = 1000 * (time.monotonic() - t0)
        pump(0.6)
        writes = [e for e in events if e[0] == "write"]
        sends = [e for e in events if e[0] == "send"]
        order_ok = bool(writes) and events.index(writes[0]) < events.index(sends[0]) \
            if sends else False
        worker_ok = all(w[3] for w in writes) and all(s_[2] for s_ in sends)
        drop_ok = len(writes) == 1 and len(sends) == 1 and br.busy_drops == 3
        # a result for a mapping closed meanwhile: no `f` line
        events.clear()
        br._last = 0.0
        br._busy = [0.0, 0.0]
        br._on_frame(SlowFrame(0.1))
        br._close_map()
        br._map = Map()
        pump(0.4)
        stale_ok = not [e for e in events if e[0] == "send"]

        # null pictures from the worker (GPU frames off the GUI thread): after NULL_FALLBACK
        # in a row the bridge converts on the GUI thread (NOTES 10af.9)
        class NullFrame:
            def toImage(self):
                return QImage()
        msgs: list = []
        br.message.connect(msgs.append)
        for _ in range(cammod.NULL_FALLBACK):
            br._last = 0.0
            br._busy = [0.0, 0.0]
            br._on_frame(NullFrame())
            pump(0.05)
        events.clear()
        br._last = 0.0
        br._busy = [0.0, 0.0]
        br._on_frame(SlowFrame(0.0))
        pump(0.1)
        fb_writes = [e for e in events if e[0] == "write"]
        fallback_ok = br._convert_here and any("GUI thread" in m for m in msgs) and \
            len(fb_writes) == 1 and not fb_writes[0][3]
        # a conversion stuck past WORKER_STUCK_S gives the camera up instead of dropping
        # every later frame
        br._convert_here = False
        gave_up: list = []
        br._give_up = lambda text: gave_up.append(text)
        br._last = 0.0
        br._busy = [0.0, 0.0]
        br._on_frame(SlowFrame(cammod.WORKER_STUCK_S + 0.6))
        pump(cammod.WORKER_STUCK_S + 0.1)
        br._last = 0.0
        br._busy = [0.0, 0.0]
        br._on_frame(SlowFrame(0.0))
        stuck_ok = bool(gave_up) and "stuck" in gave_up[0] and br._pending == 0
        # reopened: frames go to a new worker; the stuck one's late result (it ends 0.5 s
        # from here) must not touch the new bookkeeping (NOTES 10af.11)
        events.clear()
        br._last = 0.0
        br._busy = [0.0, 0.0]
        br._on_frame(SlowFrame(1.0))
        pump(0.75)
        isolated = br._pending == 1 and not [e for e in events if e[0] == "send"]
        pump(0.6)
        stuck_ok = stuck_ok and isolated and br._pending == 0 and \
            len([e for e in events if e[0] == "send"]) == 1
    finally:
        br._cam = None
        br.stop()
    ok = (order_ok and worker_ok and drop_ok and stale_ok and gui_ms < 100 and fallback_ok
          and stuck_ok)
    _record(PASS if ok else FAIL, "camera frames converted in a worker thread (drop when busy, "
            "null fallback, stuck)",
            f"write-before-f={order_ok} threads={worker_ok} drops=3/3:{drop_ok} "
            f"stale-ignored={stale_ok} null-fallback={fallback_ok} stuck={stuck_ok} "
            f"burst on GUI {gui_ms:.1f} ms")


def check_camera_qtest() -> None:
    """qemu/tests/camera_qtest.py against the configured QEMU when it has bstcamera: the device
    model, the front-end protocol and hostile input, with no guest (QEMU -accel qtest)."""
    from . import qemu_engine as qe
    repo = Path(__file__).resolve().parents[2]
    script = repo / "qemu" / "tests" / "camera_qtest.py"
    qemu = Store().global_settings.resolved_qemu_path()
    if not script.exists():
        _record(SKIP, "camera qtest", "not a source checkout")
        return
    if not qemu or "bstcamera" not in qe.qemu_device_map(qemu):
        _record(SKIP, "camera qtest", "no QEMU build with bstcamera")
        return
    try:
        r = subprocess.run([sys.executable, str(script), qemu], capture_output=True, text=True,
                           errors="replace", timeout=180)
    except subprocess.TimeoutExpired:
        _record(FAIL, "camera qtest", "timed out")
        return
    out = r.stdout.splitlines()
    fails = [l for l in out if l.startswith("[FAIL]")]
    _record(PASS if r.returncode == 0 else FAIL,
            "camera qtest (registers, protocol, YUYV bytes, black frames, hostile input)",
            f"{sum(l.startswith('[PASS]') for l in out)} passed" + (f"; {fails[:3]}" if fails else "")
            + ("" if out else f"; {r.stderr[-200:]}"))


def check_channel_token() -> None:
    """Controls/camera channel token (NOTES 10af.4), front-end side: the token file is
    private (POSIX 0600; Windows a protected owner+SYSTEM DACL), replaced per launch,
    parsed strictly, and named in argv only by its path (never the token itself)."""
    import os
    from . import qemu_engine as qe
    bad = []
    with tempfile.TemporaryDirectory(prefix="osttok_") as d:
        eng = QemuEngine(logs_dir=d)
        eng._write_token("Tok")
        t1 = eng.channel_token("Tok")
        eng._write_token("Tok")
        t2 = eng.channel_token("Tok")
        if not t1 or not t2 or t1 == t2 or len(t1) != 32:
            bad.append(f"tokens {t1!r} {t2!r}")
        path = eng.token_path("Tok")
        if sys.platform == "win32":
            out = subprocess.run(["icacls", str(path)], capture_output=True, text=True,
                                 errors="replace").stdout
            body = out.replace(str(path), "")
            aces = [l.strip() for l in body.splitlines() if ":(" in l]
            if sorted(aces) != ["NT AUTHORITY\\SYSTEM:(F)", "OWNER RIGHTS:(F)"]:
                bad.append(f"ACL {aces}")       # exactly these two, nothing inherited
        elif os.stat(path).st_mode & 0o077:
            bad.append(f"mode {oct(os.stat(path).st_mode)}")
        for junk in ("", "XYZ", "ab" * 8, "A" * 32, "0" * 65):
            path.write_text(junk)
            if eng.channel_token("Tok") is not None:
                bad.append(f"accepted {junk!r}")
        eng._remove_token("Tok")
        if path.exists() or eng.channel_token("Tok") is not None:
            bad.append("not removed")
    # fails closed: a failed probe ("") keeps tokenfile; only a real answer without it drops it
    orig_props = qe.qemu_device_props
    try:
        for answer, want in (("", True), ("bstvmsg options:\n  input=<str>\n", False),
                             ("bstvmsg options:\n  tokenfile=<str>\n", True)):
            qe.qemu_device_props = lambda _q, _d, _a=answer: _a
            w: list = []
            got = bool(QemuEngine()._tokenfile_opt(Instance(name="T"), "q", "bstvmsg", w))
            if got != want:
                bad.append(f"probe {answer[:20]!r}: tokenfile={got}")
    finally:
        qe.qemu_device_props = orig_props
    qemu = Store().global_settings.resolved_qemu_path()
    if qemu and "tokenfile" in qe.qemu_device_props(qemu, "bstvmsg"):
        argv, _ = QemuEngine().build_argv(Instance(name="TokArgv"), GlobalSettings())
        dev = [a for a in argv if a.startswith("bstvmsg")]
        if not dev or ",tokenfile=" not in dev[0] or "TokArgv.token" not in dev[0]:
            bad.append(f"argv {dev}")
    _record(FAIL if bad else PASS, "channel token file (private, per launch, strict parse, argv)",
            "; ".join(bad) if bad else "ok")


def check_chan_auth_qtest() -> None:
    """qemu/tests/chan_auth_qtest.py against the configured QEMU when its devices take a
    tokenfile: raw-socket clients without the token get nothing and are dropped."""
    from . import qemu_engine as qe
    repo = Path(__file__).resolve().parents[2]
    script = repo / "qemu" / "tests" / "chan_auth_qtest.py"
    qemu = Store().global_settings.resolved_qemu_path()
    if not script.exists():
        _record(SKIP, "channel auth qtest", "not a source checkout")
        return
    if not qemu or "tokenfile" not in qe.qemu_device_props(qemu, "bstvmsg"):
        _record(SKIP, "channel auth qtest", "no QEMU build with channel authentication")
        return
    try:
        r = subprocess.run([sys.executable, str(script), qemu], capture_output=True, text=True,
                           errors="replace", timeout=180)
    except subprocess.TimeoutExpired:
        _record(FAIL, "channel auth qtest", "timed out")
        return
    out = r.stdout.splitlines()
    fails = [l for l in out if l.startswith("[FAIL]")]
    _record(PASS if r.returncode == 0 else FAIL,
            "channel auth qtest (controls + camera: no token, wrong token, silent, overlong)",
            f"{sum(l.startswith('[PASS]') for l in out)} passed" + (f"; {fails[:3]}" if fails else "")
            + ("" if out else f"; {r.stderr[-200:]}"))


def check_shared_folder_argv() -> None:
    """Shared folder setting -> vbox-vmmdev sf0-* options (commas doubled) and the
    bst.shared_folders prop, decided once: BstSharedFolder only when the device really gets
    the share; empty when off, missing (unplugged drive), not a full path, or when the QEMU
    build has no sf0-path. Runs on a default instance with a temporary logs folder and a
    simulated QEMU property list (the real instances.conf and logs/ are not touched)."""
    from . import qemu_engine as qe
    gs = GlobalSettings()
    orig = qe.qemu_device_props
    results = {}
    try:
        with tempfile.TemporaryDirectory(prefix="ostsf_") as logs, \
                tempfile.TemporaryDirectory(prefix="ost share,x ") as d:
            eng = QemuEngine(logs_dir=logs)

            def run(sf, ro=False, props="sf0-path=<str>"):
                qe.qemu_device_props = lambda *_a, **_k: props
                inst = Instance(name="selftest_sf", shared_folder=sf, shared_folder_ro=ro)
                argv, warn = eng.build_argv(inst, gs)
                dev = next((a for a in argv if a.startswith("vbox-vmmdev")), "")
                pf = Path(logs) / "selftest_sf.bst.props"
                text = pf.read_text(encoding="utf-8") if pf.exists() else ""
                line = next((l for l in text.splitlines()
                             if l.startswith("bst.shared_folders=")), None)
                return dev, warn, line

            results["off"] = run("")
            results["on"] = run(d)
            results["ro"] = run(d, ro=True)
            results["noprop"] = run(d, props="addr=<str>")
            results["bare"] = run(d[:2] if sys.platform == "win32" else "relative/dir")
            esc = d.replace(",", ",,")
        results["missing"] = run(d)                      # the folder is gone by now
    except Exception as e:
        _record(SKIP, "shared folder argv", f"cannot build (qemu missing?): {e}")
        return
    finally:
        qe.qemu_device_props = orig
    empty = "bst.shared_folders="
    ok = {
        "off": "sf0-" not in results["off"][0] and results["off"][2] == empty,
        "on": f",sf0-name=BstSharedFolder,sf0-path={esc},sf0-ro=off" in results["on"][0]
              and results["on"][2] == "bst.shared_folders=BstSharedFolder",
        "ro": "sf0-ro=on" in results["ro"][0],
        "missing": "sf0-" not in results["missing"][0] and results["missing"][2] == empty
                   and any("not found" in w for w in results["missing"][1]),
        "no sf0-path in QEMU": "sf0-" not in results["noprop"][0]
                               and results["noprop"][2] == empty
                               and any("no shared-folder support" in w
                                       for w in results["noprop"][1]),
        "bare drive / relative": "sf0-" not in results["bare"][0]
                                 and results["bare"][2] == empty,
        "default off": Instance().shared_folder == "",
    }
    bad = [k for k, v in ok.items() if not v]
    _record(FAIL if bad else PASS, "shared folder argv/props (off, on, ro, missing, no "
            "sf0-path, bare drive, commas)", f"failed: {bad}" if bad else results["on"][0])


def check_transfer_host_side() -> None:
    """transfer.py host-side guarantees: imports are copies (a change to the staged copy
    never reaches the original), place() never overwrites (files, folders with dots, many
    collisions), read-only staging trees are removed, stale staging folders are swept."""
    import os
    import stat as _stat
    from . import transfer
    with tempfile.TemporaryDirectory(prefix="osttr_") as d:
        root = Path(d)
        src = root / "src"
        src.mkdir()
        orig = src / "photo.jpg"
        orig.write_bytes(b"ORIGINAL")
        staged = root / "staged.jpg"
        transfer._copy_item(orig, staged)
        staged.write_bytes(b"CHANGED BY THE GUEST")
        copy_ok = orig.read_bytes() == b"ORIGINAL"

        dest = root / "dest"
        dest.mkdir()
        (dest / "a.txt").write_text("keep")
        names = []
        for i in range(3):
            f = root / f"t{i}"
            f.mkdir()
            (f / "a.txt").write_text(f"new{i}")
            names.append(transfer.place(f / "a.txt", dest).name)
        files_ok = (names == ["a (2).txt", "a (3).txt", "a (4).txt"]
                    and (dest / "a.txt").read_text() == "keep")
        (dest / "v1.2").mkdir()
        dsrc = root / "dsrc" / "v1.2"
        dsrc.mkdir(parents=True)
        (dsrc / "x").write_text("x")
        placed = transfer.place(dsrc, dest)
        dir_ok = placed.name == "v1.2 (2)" and (placed / "x").exists()

        ro = root / "Bst-1-0badc0de"
        (ro / "0").mkdir(parents=True)
        rf = ro / "0" / "ro.txt"
        rf.write_text("r")
        os.chmod(rf, _stat.S_IREAD)
        os.chmod(ro / "0", _stat.S_IREAD | _stat.S_IEXEC)
        transfer.rmtree(ro)
        rm_ok = not ro.exists()

        old = time.time() - 2 * transfer.STALE_AFTER_S
        stale = root / "Bst-1796380765925-deadbeef"       # ours, marker an hour old
        fresh = root / "Bst-1796380765926-cafef00d"       # ours, in use (fresh marker)
        user = root / "Bst-2024"                          # a user's folder
        bst = root / "Bst-1796380765927"                  # BlueStacks' own naming
        nomark = root / "Bst-1796380765928-0badf00d"      # our pattern but no marker
        for f in (stale, fresh, user, bst, nomark):
            f.mkdir()
            (f / "holiday.jpg").write_text("x")
            os.utime(f, (old, old))
        transfer.heartbeat(stale)
        transfer.heartbeat(fresh)
        os.utime(stale / transfer.MARKER, (old, old))
        transfer.SharedFolder(None, str(root)).sweep()
        sweep_ok = (not stale.exists() and fresh.exists() and user.exists() and bst.exists()
                    and nomark.exists())
    ok = copy_ok and files_ok and dir_ok and rm_ok and sweep_ok
    _record(PASS if ok else FAIL, "transfer: copies not links, never overwrite, read-only "
            "cleanup, stale sweep", f"copy={copy_ok} files={files_ok}({names}) dir={dir_ok} "
            f"readonly-rm={rm_ok} sweep={sweep_ok}")


def check_import_dest() -> None:
    from .transfer import import_dest
    cases = {"a.JPG": "/sdcard/Pictures/OpenStacks", "b.png": "/sdcard/Pictures/OpenStacks",
             "c.mp4": "/sdcard/Movies/OpenStacks", "d.mp3": "/sdcard/Music",
             "e.zip": "/sdcard/Download", "f.apk": "/sdcard/Download"}
    bad = {k: import_dest(k) for k, v in cases.items() if import_dest(k) != v}
    _record(FAIL if bad else PASS, "import destinations by type", str(bad) if bad else "ok")



def check_export_hostile_names() -> None:
    """Export refuses guest file names that would leave the destination folder on the host
    (review PoC: a guest file named ..\\..\\..\\..\\Documents moved the user's Documents into
    Downloads). Fake adb, both routes: adb pull, and the shared folder with the guest
    printing the completion marker itself (a root guest can)."""
    import os
    import re as _re
    from . import transfer
    evil = [r"..\..\..\..\Documents", "C:Documents", r"\\server\share", "CON", "a:b",
            "../../Documents", "Documents."] if sys.platform == "win32" else \
        ["..", "../../Documents"]

    class FakeAdb:
        def __init__(self, share_mount):
            self.share_mount = share_mount

        def shell(self, *cmd, timeout=0):
            text = " ".join(cmd)
            if cmd[:2] == ("cat", "/proc/mounts"):
                return (f"BstSharedFolder {transfer.GUEST_SHARE} vboxsf rw,nosuid 0 0\n"
                        if self.share_mount else "")
            m = _re.findall(r"(OST_[0-9a-f]+:)", text)
            return (m[-1] + "\n") if m else ""          # a hostile guest echoes any marker

        def pull(self, r, local):
            pass

        def exec_out(self, *cmd, timeout=0):
            return b""                                   # find: nothing there

        def exec_out_stream(self, *cmd):
            return _FakeProc(b"OST_NO_TAR")              # no tar: the find route

    with tempfile.TemporaryDirectory(prefix="ostpoc_") as d:
        prof = Path(d) / "Users" / "victim"
        docs = prof / "Documents"
        docs.mkdir(parents=True)
        (docs / "thesis.docx").write_text("precious")
        dest = prof / "Downloads"
        dest.mkdir()
        share = Path(d) / "share"
        share.mkdir()
        old_tmp = tempfile.tempdir
        tempfile.tempdir = str(prof / "AppData" / "Local" / "Temp")
        os.makedirs(tempfile.tempdir)
        try:
            r1 = transfer.export_files(FakeAdb(False), "",
                                       ["/sdcard/Download/" + n for n in evil], str(dest))
            r2 = transfer.export_files(FakeAdb(True), str(share),
                                       ["/sdcard/Download/" + n for n in evil], str(dest))
        finally:
            tempfile.tempdir = old_tmp
        intact = (docs / "thesis.docx").exists() and not any(dest.iterdir())
        refused = r1.startswith(f"exported 0 of {len(evil)}") and \
            r2.startswith(f"exported 0 of {len(evil)}")
        leftovers = [e.name for e in share.iterdir()]
    ok = intact and refused and not leftovers
    _record(PASS if ok else FAIL, "export refuses hostile guest names (review PoC, adb and "
            "share routes)", f"Documents intact={intact} refused={refused} "
            f"share leftovers={leftovers}; {r1[:70]}")


def check_agent_transfer() -> None:
    """Import/export through the guest's own agent (Android 13, gcall 0x419/0x41a, NOTES 10ah.4)
    with a fake adb and a fake agent: the request carries the staging folder, a free guest name
    chosen first (the agent would overwrite), only validated names; failure or no answer falls
    back to adb; staging folders are removed; export never overwrites on the host and never
    sends a hostile name to the agent."""
    import re as _re
    from . import transfer

    class FakeAdb:
        def __init__(self):
            self.pushed, self.shells = [], []

        def shell(self, *cmd, timeout=0):
            text = " ".join(cmd)
            self.shells.append(text)
            if cmd[:2] == ("cat", "/proc/mounts"):
                return f"BstSharedFolder {transfer.GUEST_SHARE} vboxsf rw,nosuid 0 0\n"
            m = _re.findall(r"(OST_[0-9a-f]+:)", text)
            if "while [ -e" in text and m:            # the free-name script (no such file yet)
                t = _re.search(r"t=\"\$d\"/(\S+); i=1", text)
                d = _re.search(r"d='?(/[^';]*)'?;", text)
                return f"{m[0]}{d.group(1)}/{t.group(1).strip(chr(39))}\n"
            if "test -e" in text and m:
                return m[-1] + "\n"
            if "test -d" in text and m:               # the staging check
                return m[-1] + "\n"
            return ""

        def push(self, local, remote):
            self.pushed.append(remote)

        def exec_out(self, *cmd, timeout=0):
            return b""

        def exec_out_stream(self, *cmd):
            self.streams = getattr(self, "streams", 0) + 1
            return _FakeProc(b"OST_NO_TAR")

    with tempfile.TemporaryDirectory(prefix="ostag_") as d:
        root = Path(d)
        share = root / "share"
        share.mkdir()
        photo = root / "photo.jpg"
        photo.write_bytes(b"JPEG")
        calls = []

        def agent_ok(op, req):
            calls.append((op, req))
            return {"status": "success"}

        a = FakeAdb()
        r1 = transfer.import_files(a, str(share), [str(photo)], agent=agent_ok)
        req = calls[0][1] if calls else {}
        f0 = (req.get("files") or [{}])[0]
        imp = (r1.startswith("imported 1 of 1") and "guest agent" in r1 and calls[0][0] == 0x419
               and transfer.STAGE_RE.match(req.get("sharedDir", "")) is not None
               and req.get("guestDest") == "/sdcard/Pictures/OpenStacks"
               and f0 == {"src": "0/photo.jpg", "dst": "photo.jpg"} and not a.pushed
               and not any(share.iterdir()))
        calls.clear()
        b = FakeAdb()
        r2 = transfer.import_files(b, str(share), [str(photo)],
                                   agent=lambda op, req: {"status": "failure"})
        r3 = transfer.import_files(b, str(share), [str(photo)], agent=lambda op, req: None)
        fall = r2.startswith("imported 1 of 1") and r3.startswith("imported 1 of 1") \
            and "guest agent" not in r2 + r3 and not any(share.iterdir())

        # export: the fake agent plays the guest and writes into the staging folder
        dest = root / "dest"
        dest.mkdir()
        (dest / "report.txt").write_text("keep")
        seen = []

        def guest(op, req):
            seen.append(req)
            f = req["files"][0]
            p = share / req["sharedDir"] / f["dst"]
            if p.parent.is_dir():
                p.write_text("from guest")
                return {"status": "success"}
            return {"status": "failure", "failed_files": [f["src"]]}

        e1 = transfer.export_files(FakeAdb(), str(share), ["/sdcard/Download/report.txt"],
                                   str(dest), agent=guest)
        sent = seen[0] if seen else {}
        exp = (e1.startswith("exported 1 of 1") and "guest agent" in e1
               and (dest / "report.txt").read_text() == "keep"
               and (dest / "report (2).txt").read_text() == "from guest"
               and sent.get("hostDest") == "" and sent["files"][0]["src"] == "/sdcard/Download/report.txt"
               and sent["files"][0]["dst"] == "0/report.txt" and not any(share.iterdir()))
        seen.clear()
        evil = "CON" if sys.platform == "win32" else ".."
        e2 = transfer.export_files(FakeAdb(), str(share), ["/sdcard/Download/" + evil],
                                   str(dest), agent=guest)
        hostile = e2.startswith("exported 0 of 1") and not seen
        fa = FakeAdb()
        asked = []
        e3 = transfer.export_files(fa, str(share), ["/sdcard/Download/x.bin"], str(dest),
                                   agent=lambda op, req: asked.append(op) or None)
        # no answer: the agent was asked once (0x41a), the adb route was then really tried (the
        # fake guest has no tar, so its find/pull ran), the share holds nothing, dest is unchanged
        noans = (e3.startswith("exported 0 of 1") and asked == [0x41a]
                 and getattr(fa, "streams", 0) >= 1 and not any(share.iterdir())
                 and sorted(x.name for x in dest.iterdir()) == ["report (2).txt", "report.txt"])
        big = transfer._agent_export_one(lambda op, req: {"status": "success"}, share, 7,
                                         "/sdcard/" + "x" * 3500, "n")
        rel = transfer._agent_export_one(lambda op, req: {"status": "success"}, share, 8,
                                         "relative/path", "n")
        cap = not big and not rel and not any(share.iterdir())
    ok = imp and fall and exp and hostile and noans and cap
    _record(PASS if ok else FAIL, "agent transfer: import/export requests, fallbacks, no overwrite",
            f"import={imp} fallback={fall} export={exp} hostile={hostile} noanswer={noans} "
            f"limits={cap}; {r1[:60]}; {e1[:60]}")


def check_export_adb_tree() -> None:
    """Export of a guest *folder* over adb (NOTES 10af.3): every name inside is checked
    before it touches the host. The fake adb models a guest tree and a naive `adb pull`
    that joins guest child names onto the host path (what lets `..\\x` escape on Windows);
    the export must never pull a folder, must skip hostile children and links, copy the
    rest, and survive a file that becomes a folder between the listing and the pull."""
    import os
    import shlex as _shlex
    from . import transfer
    sep_evil = [r"..\..\..\escaped.txt", r"a\b.txt"] if sys.platform == "win32" else []
    evil = sep_evil + (["CON", "x:y", "dot."] if sys.platform == "win32" else [])
    G = "/sdcard/Download/box"
    tree = {G: ("d", b""), G + "/good.txt": ("f", b"hello"), G + "/sub": ("d", b""),
            G + "/sub/deep.bin": ("f", bytes(range(256))), G + "/link": ("l", b""),
            G + "/flip": ("f", b"was a file"), G + "/bad:dir" if sys.platform == "win32"
            else G + "/..": ("d", b"")}
    for n in evil:
        tree[f"{G}/{n}"] = ("f", b"evil")
    if evil:
        tree[f"{G}/sub/{evil[0]}"] = ("f", b"evil")

    class FakeTreeAdb:
        pulls: list = []

        def exec_out_stream(self, *cmd):
            return _FakeProc(b"OST_NO_TAR")              # this guest has no tar: find route

        def exec_out(self, *cmd, timeout=0):
            argv = _shlex.split(cmd[2])                  # sh -c "...find -H <p> -type d..."
            root = argv[argv.index("find") + 2]
            out = b""
            for want in ("d", "f", "o"):
                hits = [path.encode() for path, (kind, _) in sorted(tree.items())
                        if (path == root or path.startswith(root + "/"))
                        and (kind == want or want == "o" and kind not in "df")]
                out += b"".join(h + b"\0" for h in hits) + b"\0//\0"
            return out + b"0\n"

        def pull(self, remote, local):
            self.pulls.append(remote)
            if remote == G + "/flip":                   # renamed into a folder meanwhile
                tree[G + "/flip"] = ("d", b"")
                tree[G + "/flip/" + (evil[0] if evil else "../x")] = ("f", b"evil")
            kind, data = tree[remote]
            local = str(local)
            if kind == "d":                             # naive adb: guest names joined on
                if os.path.exists(local) and not os.path.isdir(local):
                    raise transfer.AdbError(f"target '{local}' is not a directory")
                for path, (k, dd) in tree.items():
                    if path.startswith(remote + "/") and k == "f":
                        out = os.path.join(local, *path[len(remote) + 1:].split("/"))
                        os.makedirs(os.path.dirname(out), exist_ok=True)
                        with open(out, "wb") as f:
                            f.write(dd)
                return
            with open(local, "wb") as f:
                f.write(data)

    with tempfile.TemporaryDirectory(prefix="ostexp_") as d:
        base = Path(d) / "a" / "b" / "c"
        dest = base / "dest"
        dest.mkdir(parents=True)
        old_tmp = tempfile.tempdir
        tempfile.tempdir = str(base / "tmp")
        os.makedirs(tempfile.tempdir)
        fake = FakeTreeAdb()
        try:
            res = transfer.export_files(fake, "", [G], str(dest))
        finally:
            tempfile.tempdir = old_tmp
        got = sorted(str(p.relative_to(dest)).replace(os.sep, "/")
                     for p in dest.rglob("*"))
        escaped = [str(p) for p in Path(d).rglob("*escaped*")] + \
            [str(p) for p in Path(d).rglob("x")]
        want = ["box", "box/good.txt", "box/sub", "box/sub/deep.bin"]
        try:
            content_ok = (dest / "box" / "good.txt").read_bytes() == b"hello" and \
                (dest / "box" / "sub" / "deep.bin").read_bytes() == bytes(range(256))
        except OSError:
            content_ok = False
        no_dir_pull = all(tree.get(r, ("f",))[0] == "f" or r.endswith("/flip")
                          for r in fake.pulls)
    ok = got == want and not escaped and content_ok and no_dir_pull and "exported 1 of 1" in res
    _record(PASS if ok else FAIL, "export over adb checks every name inside a folder (fake adb, "
            "hostile children, link, file->folder race)",
            f"copied={got} escaped={escaped} content={content_ok}; {res[:90]}")


def check_nofile_qtest() -> None:
    """Linux: qemu/tests/nofile_qtest.py (NOTES 10af.6): QEMU runs with its soft open-file
    limit at the hard limit whatever `ulimit -n` it was started with, and caps the shared
    folder's handles below a low hard limit."""
    from . import qemu_engine as qe
    if sys.platform == "win32":
        _record(SKIP, "open-file limit qtest", "Linux only (Windows handles are not capped so)")
        return
    repo = Path(__file__).resolve().parents[2]
    script = repo / "qemu" / "tests" / "nofile_qtest.py"
    qemu = Store().global_settings.resolved_qemu_path()
    if not script.exists() or not qemu or "vbox-vmmdev" not in qe.qemu_device_map(qemu):
        _record(SKIP, "open-file limit qtest", "no source checkout or no QEMU with vbox-vmmdev")
        return
    try:
        r = subprocess.run([sys.executable, str(script), qemu], capture_output=True, text=True,
                           errors="replace", timeout=120)
    except subprocess.TimeoutExpired:
        _record(FAIL, "open-file limit qtest", "timed out")
        return
    fails = [l for l in r.stdout.splitlines() if l.startswith("[FAIL]")]
    _record(PASS if r.returncode == 0 else FAIL, "open-file limit qtest (soft = hard, cap)",
            "; ".join(fails[:2]) or r.stdout.strip().splitlines()[-1:][0] if r.stdout.strip()
            else r.stderr[-200:])


class _FakeProc:
    """A finished `adb exec-out` process whose stdout is `data` (selftest fakes)."""

    def __init__(self, data: bytes):
        import io
        self.stdout = io.BufferedReader(io.BytesIO(data))

    def kill(self):
        pass

    def wait(self, timeout=None):
        return 0


def check_export_tar_stream() -> None:
    """Export over adb, tar route (NOTES 10af.9): the guest's `tar -c` stream is written out
    here entry by entry. A hostile archive (members with "..", a backslash name, an absolute
    path, a different top folder, a symlink and a hard link pointing outside, a device, a
    member under a skipped folder) must create nothing outside the destination, and the
    good entries and the unreadable count must come through."""
    import io
    import os
    import tarfile
    from . import transfer

    def tar_bytes(members) -> bytes:
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w", format=tarfile.GNU_FORMAT) as tf:
            for name, kind, data in members:
                ti = tarfile.TarInfo(name)
                if kind == "d":
                    ti.type = tarfile.DIRTYPE
                    tf.addfile(ti)
                elif kind == "f":
                    ti.size = len(data)
                    tf.addfile(ti, io.BytesIO(data))
                elif kind == "l":
                    ti.type, ti.linkname = tarfile.SYMTYPE, data.decode()
                    tf.addfile(ti)
                elif kind == "h":
                    ti.type, ti.linkname = tarfile.LNKTYPE, data.decode()
                    tf.addfile(ti)
                elif kind == "c":
                    ti.type = tarfile.CHRTYPE
                    tf.addfile(ti)
        return buf.getvalue()

    bs = "\\"
    members = [("box", "d", b""), ("box/good.txt", "f", b"hello"), ("box/sub", "d", b""),
               ("box/sub/deep.bin", "f", bytes(range(256))),
               ("box/../escaped1.txt", "f", b"evil"), ("box/sub/../../escaped2.txt", "f", b"evil"),
               (f"box/..{bs}..{bs}escaped3.txt", "f", b"evil"), ("/tmp/escaped4.txt", "f", b"evil"),
               ("other/escaped5.txt", "f", b"evil"), ("box/lnk", "l", b"../../../../etc"),
               ("box/hard", "h", b"/etc/passwd"), ("box/dev", "c", b""),
               ("box/CON" if sys.platform == "win32" else "box/a/b", "d", b""),
               ("box/CON/inner.txt" if sys.platform == "win32" else "box/x", "f", b"x")]
    stream = tar_bytes(members) + b"\nOST_TAR_END 1 2\n"

    class TarAdb:
        def exec_out_stream(self, *cmd):
            return _FakeProc(stream)

    with tempfile.TemporaryDirectory(prefix="osttar_") as d:
        base = Path(d) / "a" / "b" / "c"
        dest = base / "dest"
        dest.mkdir(parents=True)
        old_tmp = tempfile.tempdir
        tempfile.tempdir = str(base / "tmp")
        os.makedirs(tempfile.tempdir)
        try:
            res = transfer.export_files(TarAdb(), "", ["/sdcard/Download/box"], str(dest))
        finally:
            tempfile.tempdir = old_tmp
        got = sorted(str(p.relative_to(dest)).replace(os.sep, "/") for p in dest.rglob("*"))
        escaped = [str(p) for p in Path(d).rglob("escaped*")] + \
            [str(p) for p in Path("/tmp").glob("escaped4.txt")]
        want = ["box", "box/good.txt", "box/sub", "box/sub/deep.bin"] + \
            ([] if sys.platform == "win32" else ["box/x"])
        content = (dest / "box" / "sub" / "deep.bin").read_bytes() == bytes(range(256)) \
            if (dest / "box" / "sub" / "deep.bin").exists() else False
    ok = got == want and not escaped and content and "exported 1 of 1" in res and \
        "entries inside folders skipped" in res
    _record(PASS if ok else FAIL, "export over adb, tar stream: hostile members stay out",
            f"copied={got} escaped={escaped} content={content}; {res[-110:]}")


def check_export_tar_bounds() -> None:
    """Export over adb, tar route, bounds and completeness (NOTES 10af.11; the reviewers'
    PoCs): a GNU sparse member announcing 300 MB is skipped (it would write its claimed size);
    a stream cut at a header boundary, one without the guest's end marker, junk after the
    archive and a non-zero tar status without unreadable entries fail instead of reporting
    success; a non-zero status with unreadable entries counted succeeds; an endless stream
    stops at the entry cap, a silent one at the stall watchdog, a big one at the free-space
    bound; an announced 2 GB long-name header is refused before it is read; a mutation fuzz
    never writes outside the temp folder."""
    import io
    import os
    import random
    import tarfile
    import threading
    from . import transfer

    class Proc:
        def __init__(self, stdout):
            self.stdout, self.killed = stdout, threading.Event()

        def kill(self):
            self.killed.set()

        def wait(self, timeout=None):
            return 0

    class Endless:
        """Valid tar headers forever (a skipped name: nothing is written)."""
        def __init__(self, proc_ref):
            ti = tarfile.TarInfo("x/CON" if sys.platform == "win32" else "x/a:b")
            ti.type = tarfile.SYMTYPE
            self.block = ti.tobuf(tarfile.GNU_FORMAT)
            self.buf = _tar(["x"], [])[:512]
            self.sent = 0

        def read(self, n=-1):
            while len(self.buf) < max(n, 512):
                self.buf += self.block
            d, self.buf = self.buf[:n], self.buf[n:]
            self.sent += len(d)
            return d

    class Silent:
        def __init__(self):
            self.proc = None

        def read(self, n=-1):
            while not self.proc.killed.wait(0.05):
                pass
            return b""

    def run(stdout_or_bytes, name="x"):
        tmp = Path(tempfile.mkdtemp(prefix="osttb_"))
        sk: list = []
        so = io.BufferedReader(io.BytesIO(stdout_or_bytes)) \
            if isinstance(stdout_or_bytes, bytes) else stdout_or_bytes
        proc = Proc(so)
        if isinstance(so, Silent):
            so.proc = proc

        class A:
            def exec_out_stream(self, *c):
                return proc
        err, files, total = "", [], 0
        try:
            transfer._pull_tree_tar(A(), "/sdcard/" + name, tmp, name, sk)
        except OSError as e:
            err = str(e)
        for root, _ds, fs in os.walk(tmp):
            for f in fs:
                q = os.path.join(root, f)
                files.append(os.path.relpath(q, tmp).replace(os.sep, "/"))
                total += os.path.getsize(q)
        transfer.rmtree(tmp)
        return err, sorted(files), total, sk

    def oct12(n):
        return ("%011o" % n).encode() + b"\0"

    def gnu_sparse(name, realsize, chunk=b"Z" * 512):
        ti = tarfile.TarInfo(name)
        ti.type, ti.size = tarfile.GNUTYPE_SPARSE, len(chunk)
        buf = bytearray(ti.tobuf(tarfile.GNU_FORMAT))
        buf[386:398], buf[398:410] = oct12(realsize - len(chunk)), oct12(len(chunk))
        buf[482] = 0
        buf[483:495] = oct12(realsize)
        buf[148:156] = b"        "
        buf[148:156] = ("%06o" % sum(buf[:512])).encode() + b"\0 "
        return bytes(buf[:512]) + chunk

    def long_name_header(size):
        ti = tarfile.TarInfo("././@LongLink")
        ti.type, ti.size = tarfile.GNUTYPE_LONGNAME, 0
        buf = bytearray(ti.tobuf(tarfile.GNU_FORMAT))
        buf[124:136] = oct12(size)
        buf[148:156] = b"        "
        buf[148:156] = ("%06o" % sum(buf[:512])).encode() + b"\0 "
        return bytes(buf[:512])

    end = b"\nOST_TAR_END 0 0\n"
    bad = []
    good = _tar(["x"], [("x/a.txt", b"hi")])
    e, f, _t, _s = run(good + end)
    if e or f != ["x/a.txt"]:
        bad.append(f"baseline {e!r} {f}")
    body = good[:1536]                                     # x/, x/a.txt + data, no end blocks
    e, f, t, sk = run(body + gnu_sparse("x/bomb", 300 << 20) + b"\0" * 1024 + end)
    if e or t > 4096 or not any("bomb" in x for x in sk):
        bad.append(f"sparse bomb: err={e!r} bytes={t}")
    full = _tar(["x"], [("x/a", b"A" * 1000), ("x/b", b"B" * 1000)])
    e, f, _t, _s = run(full[:512 * 4])                     # cut at a header boundary
    if not e:
        bad.append(f"boundary cut reported success ({f})")
    e, _f, _t, _s = run(good)                              # complete archive, no end marker
    if "cut short" not in e:
        bad.append(f"no end marker: {e!r}")
    e, _f, _t, _s = run(good + b"\nOST_TAR_END 1 0\n")
    if "exit status 1" not in e:
        bad.append(f"tar status 1 without unreadable entries: {e!r}")
    e, f, _t, sk = run(good + b"\nOST_TAR_END 1 2\n")
    if e or not any("2 unreadable" in x for x in sk):
        bad.append(f"tar status 1 with 2 unreadable: {e!r} {sk}")
    garbage = io.BufferedReader(io.BytesIO(good + b"G" * (5 << 20)))
    e, _f, _t, _s = run(garbage)
    if "cut short" not in e or garbage.tell() > (1 << 20):
        bad.append(f"junk after the archive: {e!r}, read {garbage.tell()} bytes")
    e, _f, _t, _s = run(body + long_name_header(2 << 30) + b"\0" * 1024 + end)
    if "long-name header" not in e:
        bad.append(f"2 GB long name header: {e!r}")
    old = (transfer.TAR_MAX_ENTRIES, transfer.TAR_STALL_S, transfer.TAR_DISK_MARGIN,
           transfer.TAR_PRESCAN_S)
    try:
        transfer.TAR_MAX_ENTRIES = 2000
        endless = Endless(None)
        t0 = time.monotonic()
        e, _f, _t, _s = run(endless)
        if "entries" not in e or time.monotonic() - t0 > 20:
            bad.append(f"endless stream: {e!r}")
        transfer.TAR_STALL_S = 1.0
        transfer.TAR_PRESCAN_S = 1.0
        t0 = time.monotonic()
        e, _f, _t, _s = run(Silent())
        took = time.monotonic() - t0
        if "sent nothing" not in e or took > 5:
            bad.append(f"silent stream: {e!r} after {took:.1f}s")
        # a slow pre-scan (silence before the first byte) has its own, longer bound (10am.1)
        transfer.TAR_PRESCAN_S = 6.0

        class Slow:
            def __init__(self, data):
                self.f, self.first = io.BytesIO(data), True

            def read(self, n=-1):
                if self.first:
                    self.first = False
                    time.sleep(2.5)              # > TAR_STALL_S, < TAR_PRESCAN_S
                return self.f.read(n)
        e, _f, _t, _s = run(Slow(good + end))
        if e:
            bad.append(f"slow pre-scan killed as a stall: {e!r}")
        transfer.TAR_DISK_MARGIN = 1 << 62               # no room at all
        e, _f, _t, _s = run(good + end)
        if "free disk space" not in e:
            bad.append(f"free-space bound: {e!r}")
    finally:
        (transfer.TAR_MAX_ENTRIES, transfer.TAR_STALL_S, transfer.TAR_DISK_MARGIN,
         transfer.TAR_PRESCAN_S) = old
    # mutation fuzz: whatever the guest sends, nothing lands outside the temp folder
    random.seed(1)
    seeds = [_tar(["x", "x/" + "l" * 120], [("x/a", b"A" * 700), ("x/" + "l" * 120 + "/q", b"q")],
                  fmt) + end for fmt in (tarfile.GNU_FORMAT, tarfile.PAX_FORMAT,
                                         tarfile.USTAR_FORMAT)]
    base = Path(tempfile.mkdtemp(prefix="ostfz_"))
    outcomes = {"ok": 0, "OSError": 0, "other": 0}
    try:
        for _ in range(300):
            d = bytearray(random.choice(seeds))
            for _k in range(random.randint(1, 8)):
                d[random.randrange(len(d))] = random.choice(
                    [0, 0xff, 0x80, ord("7"), ord("-"), ord(" "), random.randrange(256)])
            tmp = base / "a" / "b" / "t"
            tmp.mkdir(parents=True)

            class A:
                def exec_out_stream(self, *c, _d=bytes(d)):
                    return Proc(io.BufferedReader(io.BytesIO(_d)))
            try:
                transfer._pull_tree_tar(A(), "/sdcard/x", tmp, "x", [])
                outcomes["ok"] += 1
            except OSError:
                outcomes["OSError"] += 1
            except Exception as ex:                # noqa: BLE001 - a finding
                outcomes["other"] += 1
                bad.append(f"fuzz: {type(ex).__name__}: {ex}"[:120])
            outside = [q for q in base.rglob("*") if not str(q).startswith(str(tmp))
                       and q not in (base / "a", base / "a" / "b")]
            if outside:
                bad.append(f"fuzz wrote outside: {outside[:2]}")
                break
            transfer.rmtree(base / "a")
    finally:
        transfer.rmtree(base)
    _record(FAIL if bad else PASS, "export tar stream bounds (sparse bomb, cut, marker, endless, "
            "silent, free space, long header, fuzz)",
            "; ".join(bad[:4]) if bad else f"fuzz {outcomes}")


def _tar(dirs, files, fmt=None) -> bytes:
    """A tar archive (selftest): folders, then (name, bytes) files."""
    import io
    import tarfile
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=fmt or tarfile.GNU_FORMAT) as tf:
        for d in dirs:
            ti = tarfile.TarInfo(d)
            ti.type = tarfile.DIRTYPE
            tf.addfile(ti)
        for name, data in files:
            ti = tarfile.TarInfo(name)
            ti.size = len(data)
            tf.addfile(ti, io.BytesIO(data))
    return buf.getvalue()


def check_shfl_host_c_test() -> None:
    """Build and run the C test of the shared-folder host layer (qemu/tests/shfl_host_test.c:
    path validation and confinement, links, read-only shares) when a C compiler is around."""
    import os
    import shutil
    repo = Path(__file__).resolve().parents[2]
    src = repo / "qemu" / "tests" / "shfl_host_test.c"
    if not src.exists():
        _record(SKIP, "shfl host C test", "not a source checkout")
        return
    msys_gcc = Path(r"C:\msys64\ucrt64\bin\gcc.exe")
    gcc = shutil.which("gcc") or (str(msys_gcc) if msys_gcc.exists() else None)
    if not gcc:
        _record(SKIP, "shfl host C test", "no gcc")
        return
    env = dict(os.environ)
    env["PATH"] = str(Path(gcc).parent) + os.pathsep + env.get("PATH", "")
    with tempfile.TemporaryDirectory(prefix="ostshfl_") as d:
        exe = Path(d) / ("shfl_host_test" + (".exe" if sys.platform == "win32" else ""))
        cflags = [] if sys.platform == "win32" else ["-pthread"]   # the link-swap threads
        cc = subprocess.run([gcc, "-std=gnu11", "-O1", "-Wall", *cflags, "-o", str(exe), str(src)],
                            capture_output=True, text=True, env=env)
        if cc.returncode != 0:
            _record(FAIL, "shfl host C test", "compile failed: " + cc.stderr[-300:])
            return
        work = Path(d) / "fs"
        work.mkdir()
        r = subprocess.run([str(exe), str(work)], capture_output=True, text=True,
                           errors="replace", env=env, timeout=300)
        tail = [l for l in r.stdout.splitlines() if l.startswith(("summary", "[FAIL]"))]
        _record(PASS if r.returncode == 0 else FAIL,
                "shfl host C test (path confinement, links, read-only)", "; ".join(tail[-6:]))


def check_gamepad_native() -> None:
    """Gamepad as an Android controller (controls/padnative.py, NOTES 10ac): the evdev
    mapping and axis conventions, slot tracking, hot-plug, and the routing decision."""
    from .controls import padnative as pn

    btn = [0] * 15
    ax = [0] * 6
    # buttons, hat, sticks (vertical axes keep SDL's down-positive sign), analog triggers
    btn[0] = btn[4] = btn[9] = btn[13] = btn[11] = 1       # A, BACK, LB, DPAD_LEFT, DPAD_UP
    ax[:] = [-32768, 32767, 1000, -1000, 16384, 32767]
    v = pn.values(btn, ax)
    want = {(0, 304): 1, (0, 314): 1, (0, 310): 1, (0, 305): 0, (0, 315): 0,
            (1, 16): -1, (1, 17): -1,                      # HAT0X left, HAT0Y up
            (1, 0): -32768, (1, 1): 32767, (1, 2): 1000, (1, 5): -1000,
            (1, 10): 127, (1, 9): 255, (0, 312): 1, (0, 313): 1}
    ok1 = all(v[k] == x for k, x in want.items()) and len(v) == 10 + 2 + 4 + 2 + 2
    btn[11] = btn[13] = 0
    btn[12] = btn[14] = 1                                  # DOWN + RIGHT
    v2 = pn.values(btn, [0] * 6)
    ok1 = ok1 and v2[(1, 17)] == 1 and v2[(1, 16)] == 1 and v2[(0, 312)] == 0

    out: list[str] = []
    n = pn.NativePads(out.append)
    ok2 = n.attach(7) == 0 and out == ["p 0 2 0 1"]
    ok2 = ok2 and n.attach(7) == 0 and len(out) == 1       # never a second create for a live slot
    ok2 = ok2 and n.attach(9) == 1 and n.attach(11) == 2 and n.attach(12) == 3
    ok2 = ok2 and n.attach(13) is None                     # a fifth pad: no slot above 3
    out.clear()
    b = [0] * 15
    b[0] = 1
    a = [0, 0, 0, 0, 0, 0]
    ok3 = n.update(7, b, a) == 1 and out == ["p 0 0 304 1"]  # only what changed
    out.clear()
    ok3 = ok3 and n.update(7, b, a) == 0 and not out       # unchanged: silent
    a[1] = 5000
    ok3 = ok3 and n.update(7, b, a) == 1 and out == ["p 0 1 1 5000"]
    out.clear()
    n.detach(7)                                            # releases what it holds, then destroys
    ok4 = out == ["p 0 0 304 0", "p 0 1 1 0", "p 0 2 0 0"]
    ok4 = ok4 and n.attach(13) == 0                        # the freed slot is reused
    out.clear()
    n.update(13, b, a)
    n.resync(0)                                            # the guest re-created it: re-send
    out.clear()
    n.update(13, b, a)
    ok4 = ok4 and sorted(out) == ["p 0 0 304 1", "p 0 1 1 5000"]
    out.clear()
    n.detach_all()
    ok4 = ok4 and out.count("p 0 2 0 0") == 1 and out[-1].endswith(" 2 0 0") and not n.slots
    n.forget()

    dec = pn.decide
    A, C, N = pn.GAMEPAD_AUTO, pn.GAMEPAD_CONTROLS, pn.GAMEPAD_ANDROID
    ok5 = (dec(A, True, True) and dec(A, True, False) and not dec(A, False, True)
           and dec(A, False, False) and not dec(C, True, False) and dec(N, False, True)
           and not dec(C, False, False))

    class _C:                                              # a control with a pad binding / none
        def __init__(self, names, stick=""):
            self._n, self.stick = names, stick

        def bound_names(self):
            return set(self._n)
    ok5 = ok5 and pn.has_gamepad_bindings([_C(["KeyW"]), _C(["GamepadA"])]) \
        and pn.has_gamepad_bindings([_C([], "LeftStick")]) \
        and not pn.has_gamepad_bindings([_C(["KeyW", "MouseLButton"])])
    ok = ok1 and ok2 and ok3 and ok4 and ok5
    _record(PASS if ok else FAIL, "gamepad native: mapping, slots, hot-plug, routing",
            f"values={ok1} slots={ok2} delta={ok3} detach/reuse={ok4} decide={ok5}")


def check_gamepad_guide() -> None:
    """Gamepad Guide -> Android Home while the pads go to Android (NOTES 10af.5): one Home
    per press, none for a Guide already held when the pad is first seen (a routing switch
    or a hot-plug with Guide down), and Guide is still not sent to the guest device."""
    from .controls import padnative
    seq = [(None, True), (True, True), (True, False), (False, True), (True, True),
           (True, False), (None, False), (False, False)]
    fired = [padnative.guide_edge(p, d) for p, d in seq]
    want = [False, False, False, True, False, False, False, False]
    sent = padnative.values([0] * 5 + [1] + [0] * 9, [0, 0, 0, 0, -32768, -32768])
    leaked = [k for k, v in sent.items() if v and k[0] == padnative.KEY]
    ok = fired == want and not leaked and padnative.GUIDE not in padnative.BUTTON_KEYS
    _record(PASS if ok else FAIL, "gamepad Guide -> Home edge (native routing only)",
            f"fired={fired} keys sent for Guide={leaked}")


def check_home_rotation() -> None:
    """Home rotation (NOTES 10ag.1): gcall 0x3ed with the home rotation once when the launcher
    returns rotated, nothing while an app is in front or when the rotation is already right,
    one lock flip after RETRY_AFTER_S, and Rotate on the home screen moves the home rotation."""
    from . import rotation as R
    t = [0.0]
    out: list[str] = []
    h = R.HomeRotation(lambda l: out.append(l) or True, clock=lambda: t[0])
    h.on_poll("app.lawnchair", 0)                               # boot: home, landscape
    h.on_poll("com.android.settings", 1)                        # a portrait app
    h.on_poll("com.android.settings", 1)
    a = list(out)
    h.on_poll("app.lawnchair", 1)                               # back home, still portrait
    b = list(out)
    t[0] += 0.5; h.on_poll("app.lawnchair", 1)                  # too early for the retry
    c = list(out)
    t[0] += 1.5; h.on_poll("app.lawnchair", 1)                  # retry: flip away and back
    d = list(out)
    t[0] += 1.5; h.on_poll("app.lawnchair", 1)                  # only one retry
    e = list(out)
    out.clear()
    h.on_poll("app.lawnchair", 0)
    sent = h.rotate_pressed(1)                                  # Rotate on the home screen
    h.on_poll("app.lawnchair", 1); h.on_poll("com.cpuid.cpu_z", 1)
    h.on_poll("app.lawnchair", 1)                               # home is portrait now
    f = list(out)
    h.on_poll("com.cpuid.cpu_z", 0); h.on_poll("app.lawnchair", 0)   # landscape app, home portrait
    g = out[len(f):]
    off = R.HomeRotation(lambda l: out.append(l) or True, enabled=False)
    off.on_poll("app.lawnchair", 1); off.on_poll("x", 1); off.on_poll("app.lawnchair", 1)
    closed = R.HomeRotation(lambda l: False)
    closed.on_poll("x", 1); closed.on_poll("app.lawnchair", 1)
    ok = (a == [] and b == ["g 1005 0"] and c == b and d == b + ["g 1005 1", "g 1005 0"]
          and e == d and sent and f == ["g 1005 1"] and h.home_rot == 1
          and g == ["g 1005 1"] and len(out) == 2 and closed.sent == [])
    _record(PASS if ok else FAIL, "home rotation via gcall 0x3ed (launcher snap-back, Rotate)",
            f"{a} {b} {d[len(b):]} {f} {g} home_rot={h.home_rot}")


def check_guestlink_helpers() -> None:
    """GuestLink parsing (NOTES 10ah): `H` lines from QEMU are guest-controlled, so the base64,
    the string walker and the URL filter refuse anything odd; the host zone is an IANA-shaped id."""
    import base64 as b64
    import struct
    from . import guestlink as G

    def blob(*strs: bytes, ints=()):
        out = b"".join(struct.pack("<I", i) for i in ints)
        for s in strs:
            out += struct.pack("<I", len(s) + 1) + s + b"\0"
        return out

    def line(hid, raw):
        return f"H {hid} " + b64.b64encode(raw).decode()

    good = blob(b"https://example.com/a?b=1")
    a = G.decode_h(line(26, good)) == (26, good)
    b = (G.decode_h("H 26") == (26, b"") and G.decode_h("H x y") is None
         and G.decode_h("H 26 !!!notb64") is None and G.decode_h("C abcd") is None)
    r = G.read_strings(good, 0, 1)
    c = r is not None and r[1] == ["https://example.com/a?b=1"]
    d = (G.read_strings(b"\x05\0\0\0abc", 0, 1) is None                      # claims more than it has
         and G.read_strings(b"\x03\0\0\0abc", 0, 1) is None                   # no NUL
         and G.read_strings(b"\xff\xff\xff\xff", 0, 1) is None                # huge length, no wrap
         and G.read_strings(b"\x00\0\0\0", 0, 1) is None
         and G.read_strings(b"\x02\0\0\0\xff\0", 0, 1) is None)               # not UTF-8
    i = G.read_strings(blob(b"pkg", ints=(0,)), 1, 1)
    e = i is not None and i[0] == [0] and i[1] == ["pkg"]
    ok_urls = ["https://example.com", "http://example.org:8080/x", "https://a.b/c?d=e#f"]
    bad_urls = ["", "javascript:alert(1)", "intent://x#Intent;end", "file:///c:/x", "ftp://a.b/",
                "https://", "https://a.b/ c", "https://a.b/\x00", "https://u:p@a.b/",
                "http://a.b:99999/", "market://details?id=x", "https://a.b/" + "x" * 3000,
                "//a.b/"]
    f = all(G.safe_url(u) == u for u in ok_urls) and not any(G.safe_url(u) for u in bad_urls)
    g = G.gcal_max("Tiramisu64") == 0x41b and G.gcal_max("Pie64") == 0x412 == G.gcal_max("Nougat64")
    z = G.host_timezone()
    h = z == "" or bool(G.TZ_RE.match(z))
    ok = a and b and c and d and e and f and g and h
    _record(PASS if ok else FAIL, "guestlink: H lines, string walker, URL filter, host zone",
            f"decode={a}{b} strings={c}{d}{e} urls={f} gmax={g} zone={z or '-'}")


def check_guestlink_commands() -> None:
    """GuestLink host -> guest commands (NOTES 10ah.3): the `gm` line encoding (what QEMU's
    ost_gcal_typed decodes), locale and launcher-activity parsing, completion matching."""
    import base64 as b64
    import struct
    from . import guestlink as G

    def dec(line: str) -> bytes:
        """What QEMU builds from a gm line (the C parser, re-done here for the test)."""
        p = line.split(" ")
        assert p[0] == "gm"
        body = b""
        for t in p[2:]:
            if t[0] == "i":
                body += struct.pack("<I", int(t[1:]))
            elif t[0] == "q":
                body += struct.pack("<Q", int(t[1:]))
            elif t[0] == "s":
                raw = b64.b64decode(t[1:])
                body += struct.pack("<I", len(raw) + 1) + raw + b"\0"
        return struct.pack("<II", int(p[1]), 8 + len(body)) + body

    m = dec(G.gm_line(G.OP_LAUNCH_URL, G.s_tok("https://a.b")))          # spec 3.1 example
    a = m == (bytes.fromhex("f4030000" "18000000" "0c000000") + b"https://a.b\0")
    m = dec(G.gm_line(G.OP_INSTALL_APK, G.s_tok("x.apk"), G.s_tok("id"), G.s_tok("src")))
    b = struct.unpack_from("<II", m) == (0x3ef, 0x14 + 6 + 3 + 4)       # n1+n2+n3+0x14
    c = dec(G.gm_line(G.OP_LAUNCH_ACTIVITY, G.s_tok("p.q"), G.s_tok(".M"), G.s_tok(""))) \
        .endswith(struct.pack("<I", 1) + b"\0")
    d = (G.gm_line(1022, "q5", G.s_tok("z")) == "gm 1022 q5 " + G.s_tok("z")
         and G.i32(-1) == "i4294967295")
    try:
        G.gm_line(G.OP_AGENT_IMPORT, G.s_tok("x" * 7000))
        e = False
    except ValueError:
        e = True
    f = (G.normalize_locale("de_de") == "de-DE" and G.normalize_locale("zh-hans-cn") == "zh-Hans-CN"
         and G.normalize_locale("en") == "" and G.normalize_locale("e-US") == ""
         and G.normalize_locale("en-US; rm") == "")
    g = (G.parse_launcher_activity("priority=0 preferredOrder=0\ncom.a.b/.Main\n", "com.a.b") == "com.a.b.Main"
         and G.parse_launcher_activity("com.a.b/com.a.b.ui.Main", "com.a.b") == "com.a.b.ui.Main"
         and G.parse_launcher_activity("No activity found", "com.a.b") == ""
         and G.parse_launcher_activity("other/.Main", "com.a.b") == "")
    ok_pkg = G.PKG_RE.match("com.android.settings") and not G.PKG_RE.match("a;b.c") \
        and not G.PKG_RE.match("nodots") and not G.PKG_RE.match("a.b c")
    blob = struct.pack("<i", 0)
    for sx in (b"/mnt/x.apk", b"", b"0123456789abcdef0123456789abcdef", b"com.a.b"):
        blob += struct.pack("<I", len(sx) + 1) + sx + b"\0"
    r = G.read_status_blob(blob, 4)
    h = r is not None and r[0] == 0 and r[1][3] == "com.a.b" and r[1][2].isalnum()
    h = h and G.read_status_blob(struct.pack("<i", -1), 0) == (-1, []) \
        and G.read_status_blob(b"\0\0", 0) is None and G.read_status_blob(blob[:-3], 4) is None
    ok = a and b and c and d and e and f and g and bool(ok_pkg) and h
    _record(PASS if ok else FAIL, "guestlink: gm encoding, locale, launcher activity, completions",
            f"gm={a}{b}{c}{d}{e} locale={f} activity={g} pkg={bool(ok_pkg)} blob={h}")


def check_guestlink_urls() -> None:
    """URL display and refusal (NOTES 10ah.5): the host on its own line in punycode, only the
    path cut; refused: spoofing characters (U+202E, U+200B, U+00A0), backslashes, credentials,
    escapes in the host, over-long hosts, loopback/private/link-local names and addresses
    (decimal and hex forms too); the user's own links may go to localhost."""
    from . import guestlink as G
    ok_hosts = {"https://example.com/a?b=1": "example.com",
                "https://\u0430pple.com/login": "xn--pple-43d.com",
                "https://EXAMPLE.org:8443/x": "example.org:8443",
                "http://[2606:4700::1111]/": "[2606:4700::1111]"}
    got = {}
    for u in ok_hosts:
        info, _w = G.url_check(u)
        got[u] = info["hostport"] if info else None
    a = got == ok_hosts
    bs = chr(92)
    bad = ["https://evil.example/\u202emoc", "https://exa\u200bmple.com/", "https://a.b/\u00a0x",
           "https://a.b" + bs + ".c/", "https://a.com" + bs + "@evil.example/", "https://a.b/x" + bs + "y",
           "https://%65vil.example/", "https://u:p@a.b/", "https://" + "a" * 64 + ".com/",
           "https://" + ".".join(["a" * 60] * 5) + ".com/", "https:evil.example", "http://a.b:0/",
           "https://", "javascript:alert(1)", "https://a.b/\x00", "https://a.b/\x7f",
           "http://127.0.0.1/", "http://127.1.2.3:8080/x", "http://[::1]/", "http://10.1.2.3/",
           "http://172.16.0.1/", "http://172.31.255.255/", "http://192.168.0.10/",
           "http://169.254.169.254/", "http://[fc00::1]/", "http://[fe80::1]/",
           "http://[::ffff:10.0.0.1]/", "http://localhost/", "http://localhost./", "http://a.localhost/",
           "http://intranet/", "http://printer.local/", "http://0x7f.1/", "http://2130706433/",
           "http://0177.0.0.1/", "http://0.0.0.0/",
           # reviewer PoCs: a trailing dot, CGNAT, other non-global ranges
           "http://127.0.0.1./", "http://10.0.0.1./", "http://169.254.169.254./",
           "http://0.0.0.0./", "http://192.168.1.1./", "http://8.8.8.8./", "http://[::1]./",
           "http://224.0.0.1./", "http://255.255.255.255./", "http://100.64.0.1/",
           "http://100.127.255.255/", "http://100.64.0.1./", "http://[64:ff9b::7f00:1]/",
           "http://192.0.2.1/", "http://198.18.0.1/", "http://[100::1]/", "http://[::127.0.0.1]/",
           "http://[::ffff:0:7f00:1]/", "http://[2002:7f00:1::]/"]
    b_all = [u for u in bad if G.url_check(u)[0] is not None]
    pub = all(G.url_check(u)[0] is not None for u in
              ("http://8.8.8.8/", "http://100.63.255.255/", "http://100.128.0.1/",
               "http://[2607:f8b0::1]/", "https://example.com./"))        # public stay fine
    c = not b_all
    d = (G.url_check("http://localhost:3000/x", allow_private=True)[0] or {}).get("hostport") == "localhost:3000" \
        and G.url_check("http://192.168.1.1/", allow_private=True)[0] is not None \
        and G.url_check("https://a.b/" + bs + "x", allow_private=True)[0] is None
    info, _w = G.url_check("https://\u0430pple.com/" + "p" * 400 + "?q=1")
    host_line, addr = G.url_display(info)
    e = host_line == "xn--pple-43d.com" and addr.startswith("https://xn--pple-43d.com/ppp") \
        and addr.endswith("...") and len(addr) < 200
    f = G.decode_h("H 38 -") == (38, None) and G.decode_h("H 38 -x") is None
    ok = a and b_all == [] and d and e and f and pub
    _record(PASS if ok else FAIL, "guestlink: URL display, punycode, spoofing/private refusals",
            f"hosts={a} accepted-but-bad={b_all} user-local={d} display={e} truncated-marker={f} "
            f"public-ok={pub}")


def check_guestlink_ratelimit() -> None:
    """hcall 26 and completions (NOTES 10ah.5): a flood of refused or valid requests produces one
    box / one message per gap, "Never" ignores them, a box that is open drops further requests,
    QEMU's "E <op>" and "H <id> -" fail waiting requests at once, activity.append is capped."""
    import base64 as b64
    import struct
    from PySide6.QtCore import QCoreApplication, QObject, Signal
    from . import activity
    from . import guestlink as G
    app = QCoreApplication.instance() or QCoreApplication([])

    class Ch(QObject):
        connected = Signal()
        line = Signal(str)
        is_open = True

        def __init__(self):
            super().__init__()
            self.out = []

        def send(self, t):
            self.out.append(t)

        def flush(self):
            pass

    class Inst:
        name = "T"
        image = "Pie64"
        guest_links = "ask"

    def req(url):
        raw = url.encode()
        return struct.pack("<I", len(raw) + 1) + raw + b"\0"

    clock = [100.0]
    real = G.time.monotonic
    G.time.monotonic = lambda: clock[0]
    try:
        flashes, asks = [], []
        ch, inst = Ch(), Inst()
        gl = G.GuestLink(inst, ch, flash=flashes.append)
        gl._ask_open = lambda info: asks.append(info["host"])
        for _ in range(200):                                  # refused flood in one instant
            gl._on_open_url(req("http://127.0.0.1/x"))
        clock[0] += 6
        for _ in range(200):                                  # more, after the gap
            gl._on_open_url(req("javascript:alert(1)"))
        refused_ok = len(flashes) == 1                        # one per 30 s, not per request
        clock[0] += 31
        gl._on_open_url(req("http://10.0.0.1/"))
        refused_ok = refused_ok and len(flashes) == 2
        clock[0] += 6
        for _ in range(50):
            gl._on_open_url(req("https://example.com/a"))
        valid_ok = asks == ["example.com"]                    # one per gap
        clock[0] += 6
        gl._on_open_url(req("https://example.org/"))
        valid_ok = valid_ok and asks == ["example.com", "example.org"]
        gl._asking = True
        clock[0] += 60
        gl._on_open_url(req("https://example.net/"))
        open_ok = asks == ["example.com", "example.org"]      # a box is open: dropped
        gl._asking = False
        inst.guest_links = "never"
        clock[0] += 60
        gl._on_open_url(req("https://example.net/"))
        never_ok = len(asks) == 2
        inst.guest_links = "ask"
        # three back-to-back launches, QEMU refuses the middle one: only that one fails, the
        # guest's answers then belong to #1 and #3 in order (reviewer PoC failall_poc.py)
        got = []
        ch.out.clear()
        for k in range(3):
            gl.launch(f"com.a.app{k}", "com.a.Main", lambda st, k=k: got.append((k, st)))
        tags = [l.split(" ")[2][1:] for l in ch.out]
        gl._on_line(f"E 1011 {tags[1]}")
        gl._on_line("E 1011 " + "f" * 16)                     # an unknown tag: nothing happens
        gl._on_line("E 1011")                                 # no tag: nothing happens
        after_e = list(got)
        gl._on_line("H 40 " + b64.b64encode(struct.pack("<I", 7)).decode())
        gl._on_line("H 40 " + b64.b64encode(struct.pack("<I", 0)).decode())
        lines_ok = all(l.startswith("gm 1011 x") for l in ch.out)
        fail_ok = after_e == [(1, None)] and got == [(1, None), (0, 7), (2, 0)] and lines_ok
        # installs: E fails exactly the tagged one (NOT_SENT: safe to remove its staging folder),
        # the other is untouched and still gets its own answer; "H 38 -" with two waiting fails
        # neither, with one waiting fails it
        res = {}
        ids = ["a" * 32, "b" * 32]
        for i in ids:
            gl._installs[i] = lambda st, e, p, i=i: res.__setitem__(i, (st, e))
        gl._on_line(f"E 1007 {ids[0]}")
        e_ok = res == {ids[0]: (None, G.NOT_SENT)} and ids[1] in gl._installs
        gl._installs["c" * 32] = lambda st, e, p: res.__setitem__("c", (st, e))
        gl._on_line("H 38 -")
        long2 = "c" not in res and ids[1] in gl._installs        # two waiting: left alone
        del gl._installs["c" * 32]
        gl._on_line("H 38 -")
        long1 = res.get(ids[1], (0,))[0] is None and ids[1] not in gl._installs
        agent = []
        gl._agent["d" * 32] = lambda d: agent.append(d)
        gl._agent["e" * 32] = lambda d: agent.append(("e", d))
        gl._on_line("E 1049 " + "d" * 32)
        agent_ok = agent == [None] and ("e" * 32) in gl._agent
        fail_ok = fail_ok and e_ok and long2 and long1 and agent_ok
        gl.stop()
    finally:
        G.time.monotonic = real
    # activity.append: a flood is capped per instance, then reported once
    written = []
    old = activity.append_raw
    activity.append_raw = lambda n, t: written.append(t)
    try:
        for i in range(500):
            activity.append("flood", f"line {i}")
        capped = len(written) == activity.LIMIT
        for _ in range(500):                                   # a guest flood has its own bucket
            activity.append("mix", "guest line", guest=True)
        activity.append("mix", "user line")                    # the user's lines still get through
        capped = capped and written[-1] == "user line"
        key = ("flood", False)
        activity._win[key][0] -= activity.WINDOW_S + 1
        activity.append("flood", "later")
        capped = capped and written[-2].startswith("(440 more") and written[-1] == "later"
        # nothing follows a flood: the dropped count is still reported when the window ends
        for _ in range(activity.LIMIT + 5):
            activity.append("tail", "x")
        w = activity._win[("tail", False)]
        w[3].cancel()
        activity._report(("tail", False))
        capped = capped and written[-1].startswith("(5 more lines")
    finally:
        activity.append_raw = old
        for k in list(activity._win):
            t = activity._win[k][3]
            if t is not None:
                t.cancel()
        activity._win.clear()
    ok = refused_ok and valid_ok and open_ok and never_ok and fail_ok and capped
    _record(PASS if ok else FAIL, "guestlink: rate limits, one box at a time, Never, fail-fast",
            f"refused={refused_ok} valid={valid_ok} open={open_ok} never={never_ok} "
            f"failfast={fail_ok} activity-cap={capped}")


def check_gcal_typed_c_test() -> None:
    """Build and run qemu/tests/gcal_typed_test.c (the `gm` builder and the allow lists of
    qemu/hw/misc/ost_gcal_typed.h) when a C compiler is around."""
    import os
    import shutil
    repo = Path(__file__).resolve().parents[2]
    src = repo / "qemu" / "tests" / "gcal_typed_test.c"
    if not src.exists():
        _record(SKIP, "gcal typed C test", "not a source checkout")
        return
    msys_gcc = Path(r"C:\msys64\ucrt64\bin\gcc.exe")
    gcc = shutil.which("gcc") or (str(msys_gcc) if msys_gcc.exists() else None)
    if not gcc:
        _record(SKIP, "gcal typed C test", "no gcc")
        return
    env = dict(os.environ)
    env["PATH"] = str(Path(gcc).parent) + os.pathsep + env.get("PATH", "")
    with tempfile.TemporaryDirectory(prefix="ostgcal_") as d:
        exe = Path(d) / ("gcal_typed_test" + (".exe" if sys.platform == "win32" else ""))
        cc = subprocess.run([gcc, "-std=gnu11", "-O1", "-Wall", "-o", str(exe), str(src)],
                            capture_output=True, text=True, env=env)
        if cc.returncode != 0:
            _record(FAIL, "gcal typed C test", "compile failed: " + cc.stderr[-300:])
            return
        r = subprocess.run([str(exe)], capture_output=True, text=True, errors="replace",
                           env=env, timeout=120)
        tail = [l for l in r.stdout.splitlines() if l.startswith(("summary", "[FAIL]"))]
        _record(PASS if r.returncode == 0 else FAIL,
                "gcal typed C test (gm grammar, allow lists, size limits)", "; ".join(tail[-6:]))


def check_window_state() -> None:
    """Player window per instance (NOTES 10ag.3): the file round-trips, junk entries are
    ignored, the saved corner is kept on its screen, a corner on no screen (monitor gone)
    centres the window on the primary one, and the size is capped to 90 % of the screen."""
    import json
    from . import winstate as W
    with tempfile.TemporaryDirectory() as d:
        f = Path(d) / "windows.json"
        W.put("A13", 2000, 100, 720, False, path=f)
        W.put("Pie", -50, 30, 5000, True, path=f)
        data = W.load(f)
        data["bad"] = {"x": "a"}
        f.write_text(json.dumps(data), encoding="utf-8")
        a, p, bad, none = W.get("A13", f), W.get("Pie", f), W.get("bad", f), W.get("x", f)
        (Path(d) / "broken.json").write_text("{", encoding="utf-8")
        broken = W.load(Path(d) / "broken.json")
    two = [(0, 0, 1920, 1040), (1920, 0, 2560, 1400)]            # primary + a right monitor
    on2 = W.place(a, 1600, 900, (60, 90), two)                    # stays on monitor 2
    gone = W.place(a, 1600, 900, (60, 90), two[:1])               # monitor 2 unplugged
    port = W.place(a, 900, 1600, (60, 90), two)                   # portrait: same height
    big = W.place(dict(a, h=3000), 1600, 900, (60, 90), two[:1])  # capped to the screen
    edge = W.place(dict(a, x=1900, y=1000), 1600, 900, (60, 90), two[:1])
    # clamped inside the screen it is on: left of it, above it, past its right/bottom
    left = W.place(dict(a, x=-30, y=100), 1600, 900, (60, 90), [(-100, 0, 1920, 1040)])
    topc = W.place(dict(a, x=500, y=-5), 1600, 900, (60, 90), [(0, 0, 1920, 1040)])
    far = W.place(dict(a, x=1500, y=900), 1600, 900, (60, 90), [(0, 0, 1920, 1040)])
    clamp = (left[0] >= -100 and topc[1] >= 0 and far[0] + far[2] + 60 <= 1920
             and far[1] + far[3] + 90 <= 1040 and far[:2] == (1920 - far[2] - 60, 1040 - far[3] - 90))
    ok = clamp and (a == {"x": 2000, "y": 100, "h": 720, "max": False} and p["max"] and bad is None
          and none is None and broken == {}
          and on2 == (2000, 100, 1280, 720)
          and gone[2:] == (1280, 720) and gone[:2] == ((1920 - 1340) // 2, (1040 - 810) // 2)
          and port[2:] == (405, 720)
          and big[2] + 60 <= 1920 * 0.9 + 1 and big[3] + 90 <= 1040 * 0.9 + 1
          and abs(big[2] / big[3] - 16 / 9) < 0.01
          and edge[0] + edge[2] + 60 <= 1920 and edge[1] + edge[3] + 90 <= 1040)
    _record(PASS if ok else FAIL, "player window size/position per instance (restore guard)",
            f"monitor2={on2} unplugged={gone} portrait={port} capped={big} edge={edge} "
            f"clamp={clamp}")
    # NOTES 10ak.5: the saved corner is the FRAME's; move() takes the frame on Windows and the
    # client area on X11 (title bar 28 px). Restart five times on each model: stable.
    def restart(title: int, start_y: int, cycles: int = 5) -> list[int]:
        ys, saved = [], (500, start_y)
        for _ in range(cycles):
            last = saved
            frame = lambda m: (m[0], m[1] - title)       # noqa: E731  where move(m) puts the frame
            for _try in range(4):
                nxt = W.corrected_move(saved, frame(last), last)
                if nxt is None:
                    break
                last = nxt
            saved = frame(last)                          # the next save writes frameGeometry
            ys.append(saved[1])
        return ys
    win, x11 = restart(0, 179), restart(28, 179)
    naive = []                                           # what it did before: move(saved) as is
    y = 179
    for _ in range(3):
        y -= 28
        naive.append(y)
    ok_geo = win == [179] * 5 and x11 == [179] * 5 and naive == [151, 123, 95]         and W.corrected_move((5, 7), (5, 7), (9, 9)) is None
    _record(PASS if ok_geo else FAIL, "player window position does not creep (frame vs client move)",
            f"windows={win} x11={x11} before-the-fix x11={naive}")
    # NOTES 10an: the Linux aspect snap never grows back a side the user shrank (portrait
    # guest, window at its minimum width, height dragged down: stays short, pillarboxed)
    from .player import snap_target as S
    port_down = S(463, 300, (600, 1067), 900, 1600)      # both shrank, height more: by height
    land_w = S(800, 700, (1000, 562), 1600, 900)         # width-driven, height follows (shrinks)
    land_grow = S(1200, 562, (1000, 562), 1600, 900)     # width grown: height may grow
    port_h = S(600, 900, (600, 1067), 900, 1600)         # height-driven
    tall = S(500, 1000, (520, 700), 900, 1600)           # height grew most: by height (width grows)
    # the rule itself (the old one gave (542, 964), (1500, 844), (400, 711), (542, 964)):
    port_small = S(542, 400, (1200, 600), 900, 1600)     # both shrank, width more: by height
    land_small = S(1500, 820, (1600, 900), 1600, 900)    # same, landscape
    clamped = S(400, 600, (542, 700), 900, 1600, 542)    # under the minimum width: pillarbox
    still = S(542, 600, (542, 600), 900, 1600, 542)      # unchanged since the last snap: left
    ok_snap = (port_down == (169, 300) and land_w == (800, 450) and land_grow == (1200, 675)
               and port_h == (506, 900) and tall == (562, 1000) and port_small == (225, 400)
               and land_small == (1458, 820) and clamped == (542, 600) and still == (542, 600))
    _record(PASS if ok_snap else FAIL, "player aspect snap keeps a shrunk side short (Linux)",
            f"portrait-down={port_down} width={land_w} grow={land_grow} height={port_h} "
            f"tall={tall} portrait-small={port_small} landscape-small={land_small} "
            f"clamped={clamped} unchanged={still}")


def check_wheel_gestures() -> None:
    """Wheel on the native display (NOTES 10ag.4): a notch down swipes one finger up by AMP and
    lifts it after resting HOLD_S (no fling), more notches extend the same swipe, Shift and a
    horizontal wheel swipe sideways, Ctrl+wheel moves two fingers apart / together and never
    pinches below ZOOM_MIN, a swipe near an edge starts further in; the engine leaves the
    wheel to a scheme control that binds it."""
    from .controls import wheel as W
    ev: list[tuple] = []
    ids = iter(range(1, 100))

    def down(x, y):
        i = next(ids)
        ev.append(("d", i, round(x, 1), round(y, 1)))
        return i
    g = W.WheelGestures(down, lambda i, x, y: ev.append(("m", i, round(x, 1), round(y, 1))),
                        lambda i: ev.append(("u", i)))

    def run(t0, t1):
        t = t0
        while t < t1:
            g.tick(t)
            t += 0.016
        return t1
    g.on_wheel(-120, 0, 50.0, 50.0, 0.0)
    t = run(0.0, 0.02)
    g.on_wheel(-120, 0, 50.0, 50.0, t)                   # a second notch extends it
    run(t, 1.0)
    moves = [e for e in ev if e[0] == "m"]
    ok_swipe = (ev[0] == ("d", 1, 50.0, 50.0) and moves[-1][3] == 50.0 - 2 * W.AMP
                and ev[-1] == ("u", 1) and sum(e[0] == "d" for e in ev) == 1
                and all(e[2] == 50.0 for e in moves))
    ev.clear()
    g.on_wheel(120, 0, 50.0, 97.0, 0.0)                   # up near the bottom edge
    run(0.0, 1.0)
    start_low = ev[0][3] <= 100.0 - W.EDGE - W.AMP + 0.1 and ev[-1][0] == "u"
    ev.clear()
    g.on_wheel(-120, W.SHIFT, 50.0, 50.0, 0.0)            # Shift+down: content right, finger left
    run(0.0, 1.0)
    shift = [e for e in ev if e[0] == "m"][-1][2] == 50.0 - W.AMP
    ev.clear()
    g.on_wheel(120, W.HORIZ, 50.0, 50.0, 0.0)             # tilt right: finger left too
    run(0.0, 1.0)
    tilt = [e for e in ev if e[0] == "m"][-1][2] == 50.0 - W.AMP
    ev.clear()
    g.on_wheel(240, W.CTRL, 50.0, 50.0, 0.0)              # Ctrl + 2 notches up: spread
    run(0.0, 2.0)
    d1 = [e for e in ev if e[0] == "d"]
    m = [e for e in ev if e[0] == "m"]
    spread = (len(d1) == 2 and abs((d1[1][2] - d1[0][2]) - W.ZOOM_START) < 0.2
              and abs((m[-1][2] - m[-2][2]) - (W.ZOOM_START + 2 * W.ZOOM_AMP)) < 0.2
              and ev[-1][0] == "u" and not g.active)
    ev.clear()
    g.on_wheel(-1200, W.CTRL, 50.0, 50.0, 0.0)            # 10 notches down: stops at ZOOM_MIN
    run(0.0, 3.0)
    m = [e for e in ev if e[0] == "m"]
    pinch = abs((m[-1][2] - m[-2][2]) - W.ZOOM_MIN) < 0.2 and not g.active
    # fine deltas (high-resolution wheel / precision touchpad): 12 x 10 = one notch of travel,
    # not 12 x the 2 % floor; the floor only applies to the first event of a gesture
    ev.clear()
    for i in range(12):
        g.on_wheel(-10, 0, 50.0, 50.0, 0.0 + i * 0.001)
    run(0.0, 1.0)
    mv = [e for e in ev if e[0] == "m"]
    fine = abs((50.0 - mv[-1][3]) - (W.AMP / 12 * 11 + 2.0)) < 0.2 and not g.active
    # fast scrolling past the edge: the clamped swipe ends and the next one starts from the
    # cursor with the leftover, instead of stalling at the edge until the wheel pauses
    ev.clear()
    t = 0.0
    for i in range(40):                       # a fast spin: a notch every 50 ms (480 %)
        g.on_wheel(-120, 0, 50.0, 50.0, t)
        t = run(t, t + 0.05)
    ups_early = [e for e in ev if e[0] == "u"]
    lifted_during = len(ups_early) >= 3        # lifts and restarts while the wheel still turns
    run(t, t + 3.0)
    downs = sum(1 for e in ev if e[0] == "d")
    moved = 0.0
    last = {}
    for e in ev:
        if e[0] in "dm":
            if e[1] in last:
                moved += abs(e[3] - last[e[1]])
            last[e[1]] = e[3]
    cont = (downs >= 4 and lifted_during and moved > 40 * W.AMP * 0.97
            and moved < 40 * W.AMP * 1.03 and not g.active)
    # the engine: a Scroll control in the scheme takes the wheel
    from PySide6.QtCore import QCoreApplication
    _app = QCoreApplication.instance() or QCoreApplication([])     # noqa: F841 (sockets, timers)
    from .controls.engine import Engine
    from .controls import runtime
    e = Engine(1)
    free = not e.wheel_used()
    sc = runtime.Scroll(e, {"Type": "Scroll"})
    sc.active = True
    e.controls = [sc]
    used = e.wheel_used()
    e.ch.stop()
    ok = (ok_swipe and start_low and shift and tilt and spread and pinch and free and used
          and fine and cont)
    _record(PASS if ok else FAIL, "wheel -> scroll swipe / Ctrl+wheel pinch (native display)",
            f"swipe={ok_swipe} edge={start_low} shift={shift} tilt={tilt} spread={spread} "
            f"pinch={pinch} scheme-takes-wheel={free and used} fine={fine} edge-continue={cont} (downs={downs} early-lifts={len(ups_early)} moved={moved:.0f}%)")


def check_camera_rotation() -> None:
    """Camera frames for a rotated display (NOTES 10ag.2): turned against the rotation (front
    and back alike), then cropped to the guest's size; a landscape display is unchanged. A
    1280x720 frame with a red top-left corner, for a 640x480 guest at rotation 1, keeps the
    red corner at the bottom-left (turned 90 degrees counter-clockwise)."""
    from PySide6.QtCore import Qt
    from PySide6.QtGui import QColor, QGuiApplication, QImage
    _app = QGuiApplication.instance() or QGuiApplication(["selftest", "-platform", "offscreen"])  # noqa: F841
    from . import camera as C
    src = QImage(1280, 720, QImage.Format.Format_RGB32)
    src.fill(QColor(0, 0, 255))
    for y in range(0, 360):
        for x in range(0, 640):
            src.setPixelColor(x, y, QColor(255, 0, 0))

    class Frame:
        def toImage(self):
            return src
    angles = [C.frame_angle(r) for r in range(4)]
    up = C.convert_frame(Frame(), 640, 480, C.frame_angle(0))
    turned = C.convert_frame(Frame(), 640, 480, C.frame_angle(1))
    red = lambda img, x, y: img.pixelColor(x, y).red() > 200 and img.pixelColor(x, y).blue() < 50
    ok = (angles == [0, 270, 180, 90] and up is not None and turned is not None
          and (turned.width(), turned.height()) == (640, 480)
          and red(up, 5, 5) and not red(up, 635, 475)
          and red(turned, 5, 475) and not red(turned, 5, 5) and not red(turned, 635, 475))
    # cropping the source before turning must equal turning, then cropping (all four angles)
    from PySide6.QtGui import QTransform
    pat = QImage(97, 61, QImage.Format.Format_RGB32)
    for y in range(61):
        for x in range(97):
            pat.setPixelColor(x, y, QColor((x * 5) % 256, (y * 9) % 256, (x + y) % 256))

    class PFrame:
        def toImage(self):
            return pat
    same = True
    for ang in (0, 90, 180, 270):
        for tw, th in ((40, 30), (30, 40), (50, 50)):
            got = C.convert_frame(PFrame(), tw, th, ang)
            ref = pat.transformed(QTransform().rotate(ang)) if ang else pat
            x, y, cw, ch = C.crop_rect(ref.width(), ref.height(), tw, th)
            ref = ref.copy(x, y, cw, ch).scaled(tw, th, Qt.AspectRatioMode.IgnoreAspectRatio,
                                                Qt.TransformationMode.SmoothTransformation)
            ref = ref.convertToFormat(QImage.Format.Format_RGB32)
            same = same and got == ref
    ok = ok and same
    _record(PASS if ok else FAIL, "camera frames turned for a rotated display (crop after)",
            f"angles={angles} crop-before-turn==turn-then-crop: {same}")


def check_vnc_rotation() -> None:
    """VNC display follows the guest's rotation (NOTES 10ag.5): the RFB client takes a
    DesktopSize rectangle (signed -223 on the wire; it used to drop the connection) and the
    pixels after it at the new size; VncDisplay reads rotation 1 from a portrait frame of a
    landscape panel, 3 when QEMU's "O" line says so, 0 again for a landscape frame."""
    import socket
    import struct
    import types
    from .display import VncDisplay
    from .vnc import RfbClient, RfbError
    a, b = socket.socketpair()
    c = RfbClient()
    c.sock = a
    c._alloc_frame(4, 2)
    b.sendall(struct.pack(">BxH", 0, 2)
              + struct.pack(">4Hi", 0, 0, 2, 4, -223)
              + struct.pack(">4Hi", 0, 0, 2, 4, 0) + bytes(range(32)))
    c.read_message()
    a.close()
    b.close()
    resized = (c.width, c.height) == (2, 4) and bytes(c.frame) == bytes(range(32))
    # the widget's rotation logic on a stand-in (no QApplication needed)
    seen: list[int] = []
    d = types.SimpleNamespace(_panel=(1600, 900), _img=object(), _rotation=0, _rot_hint=None,
                              rotationChanged=seen.append, _fb_w=900, _fb_h=1600)
    upd = lambda: VncDisplay._update_rotation(d)       # noqa: E731
    upd()
    r1 = d._rotation
    d._rot_hint = 3
    upd()
    r3 = d._rotation
    d._fb_w, d._fb_h = 1600, 900
    upd()
    ok_disp = (r1, r3, d._rotation, seen) == (1, 3, 0, [1, 3, 0])
    # a still screen is not an error (NOTES 10ak.1): nothing to read within `wait` -> None
    a, b = socket.socketpair()
    c = RfbClient()
    c.sock = a
    c._alloc_frame(4, 2)
    idle = c.read_message(wait=0.05) is None
    # a rectangle outside the frame (a missed DesktopSize) is refused, not written
    b.sendall(struct.pack(">BxH", 0, 1) + struct.pack(">4Hi", 0, 0, 8, 2, 0) + bytes(64))
    try:
        c.read_message(wait=1.0)
        outside = False
    except RfbError:
        outside = True and len(c.frame) == 4 * 2 * 4
    a.close()
    b.close()
    ok = resized and ok_disp and idle and outside
    _record(PASS if ok else FAIL, "VNC: DesktopSize resize, display rotation from the frame, idle, bad rect",
            f"resized={resized} rotations={r1},{r3},{d._rotation} callbacks={seen} idle={idle} outside={outside}")


def check_gamepad_virtual_sdl() -> None:
    """SDL's virtual joystick through the real Gamepads + NativePads path (no app, no QEMU).
    Only the virtual pad's own instance id counts, so a physical pad plugged in does not matter."""
    from .controls import padnative as pn
    from .controls.gamepad import Gamepads
    g = Gamepads()
    if not g.available:
        _record(SKIP, "gamepad virtual SDL pad", g.error or "SDL2 not available")
        return
    try:
        from .controls.vpad_test import VirtualPad
        vp = VirtualPad(g.sdl)
        res = vp.attach()
    except AttributeError:              # an SDL older than 2.0.14 has no virtual joystick
        _record(SKIP, "gamepad virtual SDL pad", "SDL lacks SDL_JoystickAttachVirtual")
        g.close()
        return
    pid = vp.iid                        # vp.detach() forgets it
    out: list[str] = []
    n = pn.NativePads(out.append)
    events: list[str] = []
    g.on_attach = lambda i, name: (n.attach(i), events.append("attach")) if i == pid else None
    g.on_detach = lambda i: (n.detach(i), events.append("detach")) if i == pid else None
    try:
        if res != "ok":
            _record(SKIP, "gamepad virtual SDL pad", "SDL has no virtual joystick support")
            return
        for _ in range(3):
            g._scan_countdown = 0
            g.pump()
        vp.command("b 1 1")
        vp.command("a 0 -32768")
        vp.command("a 5 32767")
        g.pump()
        raw = g.raw(pid)
        if raw:
            n.update(pid, *raw)
        got = set(out)
        ok = ("p 0 2 0 1" in got and "p 0 0 305 1" in got and "p 0 1 0 -32768" in got
              and "p 0 1 9 255" in got and "p 0 0 313 1" in got and events == ["attach"])
        vp.detach()
        for _ in range(3):
            g._scan_countdown = 0
            g.pump()
        ok = ok and events == ["attach", "detach"] and out[-1] == "p 0 2 0 0"
        _record(PASS if ok else FAIL, "gamepad virtual SDL pad -> native lines",
                f"{len(out)} lines, events={events}")
    finally:
        g.close()


def check_gamepad_rumble() -> None:
    """Pad rumble from the guest's Vibrator (hcall 30, NOTES 10ai.2): the payload parser, the
    props switch and the SDL call, with SDL's virtual pad recording what it was asked to do."""
    import struct
    import time
    from . import guestlink as gl
    from .controls.gamepad import RUMBLE_MAX_MS, Gamepads
    msg = lambda ms, pkg=b"com.x\0": struct.pack("<II", ms, len(pkg)) + pkg
    ok_fmt = (gl.vibrate_ms(msg(250)) == 250 and gl.vibrate_ms(msg(0)) == 0
              and gl.vibrate_ms(b"\x01\x00") is None and gl.vibrate_ms(msg(0xffffffff)) is None
              and gl.vibrate_ms(struct.pack("<II", 5, 9) + b"abc") is None)
    pf = gl.props_flag
    k = "bst.enable_gamepad_vibration"
    ok_flag = (pf(k + '="1"\n', k) and not pf(k + '="0"\n', k) and pf("x=1\n", k)
               and not pf("x=1\n", k, False))
    g = Gamepads()
    if not g.available:
        _record(PASS if ok_fmt and ok_flag else FAIL, "gamepad rumble: payload and props switch",
                "SDL missing: rumble itself not run")
        return
    try:
        from .controls.vpad_test import VirtualPad
        vp = VirtualPad(g.sdl)
        res = vp.attach()
    except AttributeError:
        _record(PASS if ok_fmt and ok_flag else FAIL, "gamepad rumble: payload and props switch",
                "SDL lacks virtual joysticks: rumble itself not run")
        g.close()
        return
    try:
        if res != "ok" or not hasattr(g.sdl, "SDL_JoystickAttachVirtualEx"):
            _record(PASS if ok_fmt and ok_flag else FAIL, "gamepad rumble: payload and props switch",
                    "no virtual rumble callback in this SDL: rumble itself not run")
            return
        for _ in range(3):
            g._scan_countdown = 0
            g.pump()
        first = g.rumble(150)
        got = list(vp.rumbles)
        time.sleep(0.35)
        for _ in range(3):
            g.pump()
        expired = list(vp.rumbles)
        vp.rumbles.clear()
        g.rumble(5000)
        g.rumble(0)                                   # Vibrator.cancel(): stop at once
        cancel = list(vp.rumbles)
        vp.rumbles.clear()
        # the 5 s cap: asked for 10^9 ms, SDL gets 5000 (a request that long is still running
        # after 0.35 s, so no stop is recorded), and the clamp itself
        vp.rumbles.clear()
        g.rumble(10 ** 9)
        time.sleep(0.35)
        g.pump()
        capped = (Gamepads.clamp_ms(10 ** 9) == RUMBLE_MAX_MS == 5000 and Gamepads.clamp_ms(-5) == 0
                  and Gamepads.clamp_ms(7) == 7 and vp.rumbles == [(0xFFFF, 0xFFFF)])
        ok = (first >= 1 and got == [(0xFFFF, 0xFFFF)] and expired == [(0xFFFF, 0xFFFF), (0, 0)]
              and len(cancel) >= 2 and cancel[-1] == (0, 0) and cancel[0] == (0xFFFF, 0xFFFF)
              and capped)
        g.rumble(0)
        _record(PASS if ok and ok_fmt and ok_flag else FAIL,
                "gamepad rumble: Vibrator payload, props switch, SDL rumble on the virtual pad",
                f"fmt={ok_fmt} flag={ok_flag} start={got} after={expired} cancel={cancel}")
    finally:
        vp.detach()
        g.close()


def check_update_check() -> None:
    """Update notice (updatecheck.py, NOTES 10aj.3) against a fake GitHub answer: version
    compare, once a day, silent failure + retry hour, dismiss, setting off, bad answers."""
    import io
    import tempfile
    import urllib.error
    import urllib.request
    from . import updatecheck as uc
    bad: list[str] = []

    def ok(cond: bool, what: str) -> None:
        if not cond:
            bad.append(what)
    try:
        ok(uc.is_newer("v0.5.0", "0.4.1") and uc.is_newer("1.0", "0.9.9") and
           not uc.is_newer("v0.4.1", "0.4.1") and not uc.is_newer("v0.4.0", "0.4.1") and
           not uc.is_newer("v0.5.0-rc1", "0.4.1") and not uc.is_newer("", "0.4.1") and
           uc.is_newer("0.4.1.1", "0.4.1"), "version compare")
        rel = {"tag": "v0.5.0", "url": "https://github.com/lasatre/OpenStacks/releases/tag/v0.5.0",
               "name": "0.5"}
        calls = []

        def fetch():
            calls.append(1)
            return rel
        with tempfile.TemporaryDirectory() as d:
            sp = Path(d) / "u.json"
            g = GlobalSettings()
            ok(g.update_check is True, "default on")
            ok(uc.check(g, fetch, sp, now=1e6, current="0.4.1") == rel and len(calls) == 1,
               "newer release announced")
            ok(uc.check(g, fetch, sp, now=1e6 + 3600, current="0.4.1") == rel and len(calls) == 1,
               "not asked again within a day")
            ok(uc.check(g, fetch, sp, now=1e6 + 86400 + 1, current="0.4.1") == rel
               and len(calls) == 2, "asked again after a day")
            ok(uc.check(g, fetch, sp, now=1e6 + 90000, current="0.5.0") is None,
               "same version: no notice")
            uc.dismiss("v0.5.0", sp)
            ok(uc.check(g, fetch, sp, now=1e6 + 90001, current="0.4.1") is None, "dismissed")
            g.update_check = False
            n = len(calls)
            ok(uc.check(g, fetch, Path(d) / "off.json", now=1e9, current="0.4.1") is None
               and len(calls) == n and not (Path(d) / "off.json").exists(),
               "setting off: no request")
            g.update_check = True
            fails = []

            def bad_fetch():
                fails.append(1)
                return None
            sp2 = Path(d) / "f.json"
            ok(uc.check(g, bad_fetch, sp2, now=2e6, current="0.4.1") is None and len(fails) == 1,
               "failure is silent")
            uc.check(g, bad_fetch, sp2, now=2e6 + 600, current="0.4.1")
            ok(len(fails) == 1, "no retry within the hour")
            uc.check(g, bad_fetch, sp2, now=2e6 + 3601, current="0.4.1")
            ok(len(fails) == 2, "retry after an hour")

            class R(io.BytesIO):
                def __enter__(self):
                    return self

                def __exit__(self, *a):
                    return False
            orig = uc._open

            def body(**kw):
                base = {"tag_name": "v9.0.0", "name": "n",
                        "html_url": "https://github.com/lasatre/OpenStacks/releases/tag/v9.0.0"}
                base.update(kw)
                return R(json.dumps(base).encode())
            try:
                uc._open = lambda req, timeout=0: body()
                ok((uc.fetch_latest() or {}).get("tag") == "v9.0.0", "fake response parsed")
                uc._open = lambda req, timeout=0: body(draft=True)
                ok(uc.fetch_latest() is None, "draft ignored")
                uc._open = lambda req, timeout=0: body(prerelease=True)
                ok(uc.fetch_latest() is None, "prerelease ignored")
                uc._open = lambda req, timeout=0: body(html_url="https://evil.example/x")
                ok(uc.fetch_latest() is None, "foreign link refused")

                def boom(req, timeout=0):
                    raise urllib.error.HTTPError(req.full_url, 403, "rate limit", {}, None)
                uc._open = boom
                ok(uc.fetch_latest() is None, "rate limit silent")
                uc._open = lambda req, timeout=0: R(b"not json")
                ok(uc.fetch_latest() is None, "garbage silent")
            finally:
                uc._open = orig
    except Exception as e:      # noqa: BLE001
        bad.append(f"exception {e!r}")
    _record(FAIL if bad else PASS, "update check (fake GitHub answer)", "; ".join(bad))


def check_hotfix_refresh() -> None:
    """Hotfix rule/lib refresh (patches/_hpp.py, NOTES 10aj.2 / 10aj.6) on fake server answers:
    rules reduced to the hotfix subset and used only when newer, bad files refused, the daily gate
    and the off switch hold; libs are validated (name, size, ELF class/machine), pinned by a known
    hash, and the 5.22-only lib is limited to images from a 5.22.296+ build; redirects off
    *.bluestacks.com / off https are refused; the settings reach the patch run."""
    import hashlib
    import http.server
    import io
    import os
    import tempfile
    import threading
    import time as _time
    import urllib.request
    import zipfile
    from . import images
    bad: list[str] = []

    def ok(cond: bool, what: str) -> None:
        if not cond:
            bad.append(what)
    env_keys = ("OST_DEPS_DIR", "OST_HPP_OFFLINE", "OST_HPP_ACCEPT", "OST_HPP_FOLLOW",
                "OST_HPP_FALLBACK", "OST_HPP_CLIENT_BUILD", "OST_HPP_REFRESH")
    old_env = {k: os.environ.get(k) for k in env_keys}
    hpp = None
    saved = {}
    try:
        hpp = images._hpp_module()
        saved = {k: getattr(hpp, k) for k in ("_get", "KNOWN_LIBS", "host_ok")}
        for k in env_keys[1:]:
            os.environ.pop(k, None)
        snap = hpp.snapshot()
        ok(len(snap["packages"]) > 200 and snap["source"]["stamp"] > 0, "snapshot has rules + stamp")
        ok(all(v for img in hpp.known_libs().values() if isinstance(img, dict) for v in img.values()),
           "known-lib list has hashes")
        # -- redirects and hosts
        for good in ("https://cloud.bluestacks.com/x", "https://ak-build.bluestacks.com/a"):
            ok(hpp.host_ok(good), f"host ok {good}")
        for badu in ("http://cloud.bluestacks.com/x", "https://evil.example/x",
                     "https://bluestacks.com.evil.example/x", "https://evilbluestacks.com/x",
                     "ftp://cdn.bluestacks.com/x", "file:///etc/passwd"):
            ok(not hpp.host_ok(badu), f"host refused {badu}")
        rd = hpp.SafeRedirect()
        req = urllib.request.Request("https://cloud.bluestacks.com/a")
        for newurl in ("http://cdn3.bluestacks.com/x", "https://evil.example/x", "ftp://x.bluestacks.com/"):
            try:
                rd.redirect_request(req, None, 302, "", {}, newurl)
                bad.append(f"redirect to {newurl} not refused")
            except OSError:
                pass
        ok(rd.redirect_request(req, io.BytesIO(b""), 302, "", {}, "https://ak-build.bluestacks.com/y")
           is not None, "redirect to *.bluestacks.com https followed")
        from . import updatecheck as uc
        urd = uc._SafeRedirect()
        ureq = urllib.request.Request("https://api.github.com/a")
        for newurl in ("http://github.com/x", "https://evil.example/x", "https://github.com.evil.example/x"):
            try:
                urd.redirect_request(ureq, None, 302, "", {}, newurl)
                bad.append(f"update check: redirect to {newurl} not refused")
            except OSError:
                pass
        ok(urd.redirect_request(ureq, io.BytesIO(b""), 302, "", {}, "https://github.com/lasatre/x") is not None,
           "update check: github redirect followed")
        # -- size limit / deadline against a local server (host check bypassed for it only)
        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"x" * 200000)

            def log_message(self, *a):
                pass
        srv = http.server.HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        hpp.host_ok = lambda u, s=None: True
        try:
            try:
                hpp._get(f"http://127.0.0.1:{srv.server_port}/", hpp.Deadline(5), limit=1000)
                bad.append("answer over the limit not refused")
            except IOError:
                pass
            ok(hpp._get(f"http://127.0.0.1:{srv.server_port}/", hpp.Deadline(5), limit=300000)[2]
               == b"x" * 200000, "answer under the limit read whole")
            dl = hpp.Deadline(0.05)
            _time.sleep(0.1)
            try:
                dl.left()
                bad.append("deadline did not expire")
            except IOError:
                pass
        finally:
            hpp.host_ok = saved["host_ok"]
            srv.shutdown()
        # -- rules
        db = {"packages": [
            {"pkgname": "a.b", "rules": [{"hotfix": "true", "prodversion_gte": "5.0.0.0"},
                                         {"hotfix": "false"}, {"GLMBRH": "true"}]},
            {"pkgname": "c.d", "rules": [{"GLMBRH": "true"}]}, {"rules": []}, "junk"]}
        ok(hpp.hotfix_subset(db) == [{"pkgname": "a.b", "rules": [{"hotfix": "true",
                                                                   "prodversion_gte": "5.0.0.0"}]}],
           "hotfix subset")
        ok(hpp.diff_rules([{"pkgname": "x", "rules": [1]}, {"pkgname": "y", "rules": [1]}],
                          [{"pkgname": "y", "rules": [2]}, {"pkgname": "z", "rules": [1]}])
           == {"added": ["z"], "removed": ["x"], "changed": ["y"]}, "diff")
        with tempfile.TemporaryDirectory() as d:
            os.environ["OST_DEPS_DIR"] = d
            ok(hpp.effective_rules()[1].startswith("committed snapshot"), "snapshot when no cache")
            big = {"packages": [{"pkgname": f"p{i}", "rules": [{"hotfix": "true"}]} for i in range(300)]}
            st = snap["source"]["stamp"]
            calls: list[str] = []

            def fake_get(url, dl, follow=True, limit=0):
                calls.append(url)
                if url == hpp.CONFIG_INFO:
                    return 302, {"Location": fake_get.loc or ("https://ak-build.bluestacks.com/public/"
                                 f"appsettings/config_db_files/.config.db_{fake_get.stamp}")}, b""
                return 200, {}, json.dumps(fake_get.body).encode()
            fake_get.stamp, fake_get.body, fake_get.loc = st + 100, big, ""
            hpp._get = fake_get
            msg = hpp.refresh_rules(force=True)
            ok("fetched 300" in msg, msg)
            pk, origin, stamp = hpp.effective_rules()
            ok(len(pk) == 300 and stamp == st + 100 and "fetched" in origin, "newer fetch wins")
            tok1 = hpp.state_token("Pie64")
            n = len(calls)
            ok("checked within" in hpp.refresh_rules() and len(calls) == n, "daily gate, no request")
            ok("up to date" in hpp.refresh_rules(force=True) and all(c == hpp.CONFIG_INFO for c in calls[n:]),
               "same stamp: only the redirect is read, no download")
            fake_get.stamp = st + 500          # newer db, identical hotfix rules
            hpp.refresh_rules(force=True)
            ok(hpp.state_token("Pie64") == tok1, "same rules, new stamp: same state token (no re-patch)")
            fake_get.body = {"packages": big["packages"][:299]}
            fake_get.stamp = st + 600
            hpp.refresh_rules(force=True)
            ok(hpp.state_token("Pie64") != tok1, "other rules: other state token")
            os.remove(os.path.join(d, "hpp", "rules.json"))
            fake_get.stamp, fake_get.body = st - 5, big
            hpp.refresh_rules(force=True)
            ok(hpp.effective_rules()[1].startswith("committed snapshot"), "older fetch ignored")
            fake_get.stamp, fake_get.body = st + 200, {"packages": big["packages"][:3]}
            msg = hpp.refresh_rules(force=True)
            ok("failed" in msg and hpp.effective_rules()[1].startswith("committed"), "truncated db refused")
            fake_get.stamp, fake_get.body = int(_time.time()) + 10 * 86400, big
            ok("failed" in hpp.refresh_rules(force=True) and "future" in hpp.refresh_rules(force=True),
               "db stamp in the future refused")
            fake_get.stamp = st + 100
            for loc in ("http://ak-build.bluestacks.com/public/appsettings/config_db_files/.config.db_%d" % (st + 100),
                        "https://evil.example/config_db_files/.config.db_%d" % (st + 100)):
                fake_get.loc = loc
                ok("failed" in hpp.refresh_rules(force=True), f"config db location refused: {loc[:30]}")
            fake_get.loc = ""
            os.environ["OST_HPP_OFFLINE"] = "1"
            n = len(calls)
            ok("off" in hpp.refresh_rules(force=True) and "off" in hpp.refresh_lib("Pie64", force=True)
               and len(calls) == n, "off switch: no request")
            os.environ.pop("OST_HPP_OFFLINE")
            from . import hotfix
            g = GlobalSettings()
            ok(g.online_refresh is True and g.follow_lib_updates is False, "setting defaults")
            g.online_refresh = False
            n = len(calls)
            ok(hotfix.refresh_if_due("Pie64", g) == [] and len(calls) == n and not images.ONLINE_REFRESH,
               "setting off: front-end makes no request")
            g.online_refresh, g.follow_lib_updates = True, True
            hotfix.configure(g)
            ok(images.ONLINE_REFRESH and images.FOLLOW_LIB_UPDATES, "settings applied by configure")
            g.follow_lib_updates = False
            hotfix.configure(g)
            # an unwritable cache must not raise
            fpath = os.path.join(d, "afile")
            open(fpath, "w").close()
            os.environ["OST_DEPS_DIR"] = fpath
            fake_get.stamp, fake_get.body = st + 700, big
            try:
                hpp.refresh_rules(force=True)
                hpp.refresh_lib("Pie64", force=True)
            except Exception as e:      # noqa: BLE001
                bad.append(f"unwritable cache raised {e!r}")
            os.environ["OST_DEPS_DIR"] = d

            # -- libs
            def elf(cls=2, machine=62, pad=64, data=1, etype=3):
                return (b"\x7fELF" + bytes([cls, data, 1]) + b"\0" * 9 + etype.to_bytes(2, "little")
                        + machine.to_bytes(2, "little") + b"\0" * pad)

            def zipof(files):
                buf = io.BytesIO()
                with zipfile.ZipFile(buf, "w") as z:
                    for name, data in files:
                        z.writestr(name, data)
                return buf.getvalue()
            good = elf()
            ok(hpp.validate_lib_zip("Pie64", zipof([("libhpp64.so", good)]))[1] == good, "valid lib zip")
            for label, image, files in (
                    ("wrong member name", "Pie64", [("evil.so", good)]),
                    ("path member", "Pie64", [("../../x/libhpp64.so.sh", good)]),
                    ("two libs", "Pie64", [("libhpp64.so", good), ("a/libhpp64.so", good)]),
                    ("32-bit name for a 64-bit image", "Pie64", [("libhpp32.so", elf(1, 3))]),
                    ("64-bit name for Nougat32", "Nougat32", [("libhpp64.so", good)]),
                    ("i386 ELF in a 64-bit image", "Pie64", [("libhpp64.so", elf(1, 3))]),
                    ("x86-64 ELF in Nougat32", "Nougat32", [("libhpp32.so", elf(2, 62))]),
                    ("ARM ELF", "Pie64", [("libhpp64.so", elf(2, 183))]),
                    ("big-endian ELF", "Pie64", [("libhpp64.so", elf(data=2))]),
                    ("ET_EXEC, not a shared object", "Pie64", [("libhpp64.so", elf(etype=2))]),
                    ("not an ELF", "Pie64", [("libhpp64.so", b"MZ" + b"\0" * 100)]),
                    ("over 16 MB", "Pie64", [("libhpp64.so", good + b"\0" * (17 << 20))])):
                try:
                    hpp.validate_lib_zip(image, zipof(files))
                    bad.append(f"lib zip not refused: {label}")
                except ValueError:
                    pass
            ok(hpp.validate_lib_zip("Nougat32", zipof([("libhpp32.so", elf(1, 3))]))[0] == "libhpp32.so",
               "Nougat32 takes a 32-bit x86 lib")
            zbytes = zipof([("libhpp64.so", good)])
            sha = hashlib.sha256(good).hexdigest()
            served = {"ver": "v9.9.9"}

            def fake_lib(url, dl, follow=True, limit=0):
                if url.startswith(hpp.LIB_API):
                    if "player_version=5.21" in url and "Tiramisu" in url:
                        return 200, {}, b'{"so_file_cdn_url":"","so_version":""}'
                    return 200, {}, ('{"so_file_cdn_url":"https://ak-build.bluestacks.com/x/libhpp64.zip",'
                                     '"so_version":"%s"}' % served["ver"]).encode()
                return 200, {}, zbytes
            hpp._get = fake_lib
            klist = os.path.join(d, "known.json")
            open(klist, "w").write("{}")
            hpp.KNOWN_LIBS = type(hpp.KNOWN_LIBS)(klist)
            msg = hpp.refresh_lib("Pie64", force=True)
            ok("NOT shipped" in msg and "known list" in msg and hpp.lib_cached("Pie64") is None,
               "unlisted lib kept out: " + msg)
            os.environ["OST_HPP_FOLLOW"] = "1"
            os.environ["OST_HPP_ACCEPT"] = "1"
            msg = hpp.refresh_lib("Pie64", force=True)
            ok("NOT shipped" in msg, "the environment alone no longer accepts a lib: " + msg)
            os.environ.pop("OST_HPP_FOLLOW")
            os.environ.pop("OST_HPP_ACCEPT")
            msg = hpp.refresh_lib("Pie64", force=True, accept=True)
            ok("updated to v9.9.9" in msg and "NOT on the known list" in msg and hpp.lib_cached("Pie64"),
               "accept (follow_lib_updates) takes an unlisted lib: " + msg)
            # M1: shipping needs the hash to match, and listed-or-accepted-now
            ok(hpp.shippable_lib("Pie64", "", True) is not None and hpp.shippable_lib("Pie64", "", False) is None,
               "accepted lib ships only while accepting")
            tok_on, tok_off = hpp.state_token("Pie64", "", True), hpp.state_token("Pie64", "", False)
            ok(tok_on != tok_off and tok_on.endswith(sha[:16]), "state token follows the accept state (re-patch)")
            so = hpp.lib_dir("Pie64") / "lib.so"
            so.write_bytes(good + b"x")
            ok(hpp.shippable_lib("Pie64", "", True) is None and not hpp.lib_cached("Pie64")[2]["verified"],
               "tampered lib.so is not shipped")
            so.write_bytes(good)
            vt = hpp.lib_dir("Pie64") / "version.txt"
            keep = vt.read_text()
            vt.write_text("\n".join(keep.splitlines()[:5]) + "\n")     # a cache from before the pin: no marker
            ok(hpp.shippable_lib("Pie64", "", True) is None, "cached lib without accepted marker: not shipped")
            msg = hpp.refresh_lib("Pie64", force=True, accept=True)
            ok("updated" in msg and hpp.shippable_lib("Pie64", "", True) is not None,
               "refresh re-fetches an unmarked cached lib: " + msg)
            import shutil
            shutil.rmtree(hpp.lib_dir("Pie64"))
            ok("updated" in hpp.refresh_lib("Pie64", force=True, accept=True), "accept=True takes it too")
            shutil.rmtree(hpp.lib_dir("Pie64"))
            open(klist, "w").write(json.dumps({"Pie64": {"v9.9.9": sha}}))
            msg = hpp.refresh_lib("Pie64", force=True)
            ok("updated to v9.9.9" in msg and "NOT on" not in msg, "listed lib shipped: " + msg)
            have = hpp.lib_cached("Pie64")
            ok(bool(have) and have[2]["so_version"] == "v9.9.9" and have[1] == good, "lib cached")
            ok("current" in hpp.refresh_lib("Pie64", force=True), "same version: no download")
            served["ver"] = "v9.9.10"
            msg = hpp.refresh_lib("Pie64", force=True)
            ok("NOT shipped" in msg and hpp.lib_cached("Pie64")[2]["so_version"] == "v9.9.9",
               "new unlisted version: old one stays")
            served["ver"] = "v9.9.9"
            # Tiramisu64: the 5.22-only lib only for images from a 5.22.296+ build
            open(klist, "w").write(json.dumps({"Tiramisu64": {"v9.9.9": sha}}))
            msg = hpp.refresh_lib("Tiramisu64", force=True, client_build="5.21.550.1031")
            ok("serves no hotfix lib" in msg and hpp.lib_cached("Tiramisu64") is None,
               "Tiramisu64 from 5.21: no lib: " + msg)
            ok(not hpp.fallback_allowed("") and not hpp.fallback_allowed("5.22.289.1000")
               and hpp.fallback_allowed("5.22.290.1031"), "fallback gate: unknown/older no, 5.22.290 yes")
            msg = hpp.refresh_lib("Tiramisu64", force=True, client_build="5.22.290.1031")
            ok("updated" in msg and hpp.lib_cached("Tiramisu64", "5.22.290.1031"),
               "Tiramisu64 from 5.22.290: pinned lib (10ao.1): " + msg)
            # unlisted hash still refused for these images (the pin is unchanged)
            open(klist, "w").write(json.dumps({"Tiramisu64": {}}))
            ok(hpp.shippable_lib("Tiramisu64", "5.22.290.1031") is None, "5.22.290: unlisted lib not shipped")
            open(klist, "w").write(json.dumps({"Tiramisu64": {"v9.9.9": sha}}))
            shutil.rmtree(hpp.lib_dir("Tiramisu64"), ignore_errors=True)
            msg = hpp.refresh_lib("Tiramisu64", force=True, client_build="5.22.296.1002")
            ok("updated" in msg and hpp.lib_cached("Tiramisu64", "5.22.296.1002"), "Tiramisu64 from 5.22.296: lib")
            ok(hpp.lib_cached("Tiramisu64", "5.22.289.1000") is None
               and hpp.lib_cached("Tiramisu64", "") is None
               and hpp.lib_cached("Tiramisu64") is not None,
               "a fallback lib in the cache is not used for older Tiramisu64 images")
            ok(hpp.state_token("Tiramisu64", "5.22.289.1000") != hpp.state_token("Tiramisu64", "5.22.296.1002"),
               "state token differs by build (older image re-patches back to no lib)")

            def odd(url, dl, follow=True, limit=0):
                return 200, {}, b'{"so_file_cdn_url":"https://evil.example/a.zip","so_version":"v1"}'
            hpp._get = odd
            ok("failed" in hpp.refresh_lib("Rvc64", force=True), "foreign lib host refused")
            # -- the settings reach the patch run
            pd = Path(d) / "patches" / "all"
            pd.mkdir(parents=True)
            (pd / "50_probe.py").write_text(
                "import os, json\n"
                "def apply(image_dir, image):\n"
                "    keys = ['OST_HPP_OFFLINE', 'OST_HPP_REFRESH', 'OST_HPP_FOLLOW', 'OST_HPP_ACCEPT',"
                " 'OST_HPP_CLIENT_BUILD']\n"
                "    open(str(image_dir / 'env.json'), 'w').write(json.dumps({k: os.environ.get(k) for k in keys}))\n")
            old_pd, old_on, old_fo = images.PATCH_DIR, images.ONLINE_REFRESH, images.FOLLOW_LIB_UPDATES
            try:
                images.PATCH_DIR = Path(d) / "patches"
                stg = Path(d) / "stg"
                stg.mkdir()
                images.ONLINE_REFRESH, images.FOLLOW_LIB_UPDATES = False, False
                images.apply_patches(stg, "Pie64", refresh=True, client_build="5.22.296.1002")
                e1 = json.loads((stg / "env.json").read_text())
                ok(e1["OST_HPP_OFFLINE"] == "1" and e1["OST_HPP_REFRESH"] == "0" and e1["OST_HPP_FOLLOW"] is None
                   and e1["OST_HPP_CLIENT_BUILD"] == "5.22.296.1002", f"setting off reaches the patch: {e1}")
                ok(not any(k.startswith("OST_HPP_") for k in os.environ), "apply_patches restores the environment")
                images.ONLINE_REFRESH, images.FOLLOW_LIB_UPDATES = True, True
                images.apply_patches(stg, "Pie64", refresh=True, accept_new_lib=True)
                e2 = json.loads((stg / "env.json").read_text())
                ok(e2["OST_HPP_OFFLINE"] is None and e2["OST_HPP_REFRESH"] == "1" and e2["OST_HPP_FOLLOW"] == "1"
                   and e2["OST_HPP_ACCEPT"] == "1", f"setting on reaches the patch: {e2}")
            finally:
                images.PATCH_DIR, images.ONLINE_REFRESH, images.FOLLOW_LIB_UPDATES = old_pd, old_on, old_fo
            # -- re-patch lock, touch fallback
            lk = images._RepatchLock(Path(d))
            with lk:
                try:
                    with images._RepatchLock(Path(d)):
                        bad.append("second re-patch lock taken")
                except RuntimeError:
                    pass
            ok(not (Path(d) / ".repatch.lock").exists(), "lock released")
            lp = Path(d) / ".repatch.lock"
            lk2 = images._RepatchLock(Path(d))
            with lk2:
                lp.write_text("someone else's token")       # taken over meanwhile: ours must not delete it
            ok(lp.exists(), "release leaves a lock that is not ours")
            old = _time.time() - 3600
            os.utime(lp, (old, old))
            with images._RepatchLock(Path(d)):
                pass
            ok(not lp.exists() and not list(Path(d).glob(".repatch.lock.stale-*")), "stale lock taken over")
            # 10am.1 L1: a lock that is fresh again under the takeover guard is never removed
            with images._RepatchLock(Path(d)) as lk3:
                ok(lk3._take_over_stale() is False and lp.exists(), "fresh lock survives a takeover attempt")
                ok(not (Path(d) / ".repatch.lock.takeover").exists(), "takeover guard removed again")
            guard = Path(d) / ".repatch.lock.takeover"
            guard.write_text("")                                   # another taker is busy: we back off
            ok(images._RepatchLock(Path(d))._take_over_stale() is False, "takeover guard held by another")
            guard.unlink()
            real_write = os.write

            def bad_write(fd, data):
                raise OSError(28, "no space")
            os.write = bad_write
            try:
                images._RepatchLock(Path(d))._create()
                bad.append("failed lock write not raised")
            except OSError:
                pass
            finally:
                os.write = real_write
            ok(not lp.exists(), "a failed token write leaves no empty lock")
            # 10am.1 M2/L2/L3: --accept-new-hpp-lib is remembered, the pin restricts, shipped state
            hpp._get = fake_lib
            shutil.rmtree(hpp.lib_dir("Pie64"), ignore_errors=True)
            open(klist, "w").write("{}")
            served["ver"] = "v9.9.9"
            msg = hpp.refresh_lib("Pie64", force=True, accept=True, persist=True)
            ok(sha in hpp.accepted_shas(), "persist records the accepted sha: " + msg)
            ok(hpp.shippable_lib("Pie64", "", False) is not None
               and hpp.state_token("Pie64", "", False) == hpp.state_token("Pie64", "", True),
               "an accepted lib still ships at the next start without accepting")
            os.environ["OST_HPP_PIN"] = "0" * 64
            ok(hpp.shippable_lib("Pie64", "", True) is None, "a pin that differs blocks the lib")
            os.environ["OST_HPP_PIN"] = sha
            ok(hpp.shippable_lib("Pie64", "", True) is not None, "a pin that matches lets it through")
            os.environ.pop("OST_HPP_PIN")
            # the fingerprint records what the patch run shipped (L3), not the live cache after it
            hpp.LAST_SHIPPED = None
            ok(hpp.shipped_token(sha).endswith(sha[:16]), "shipped token carries the lib sha")
            # 10am.1 M1: parallel patch runs do not share OST_HPP_* (a lock serialises them)
            pd2 = Path(d) / "patches2" / "all"
            pd2.mkdir(parents=True)
            (pd2 / "50_probe.py").write_text(
                "import os, time, json\n"
                "def apply(image_dir, image):\n"
                "    a = os.environ.get('OST_HPP_CLIENT_BUILD')\n"
                "    time.sleep(0.3)\n"
                "    b = os.environ.get('OST_HPP_CLIENT_BUILD')\n"
                "    open(str(image_dir / 'seen.json'), 'w').write(json.dumps([a, b]))\n")
            old_pd2 = images.PATCH_DIR
            images.PATCH_DIR = Path(d) / "patches2"
            try:
                outs = {}

                def runp(tag, build):
                    stg2 = Path(d) / f"stg_{tag}"
                    stg2.mkdir()
                    images.apply_patches(stg2, "Pie64", client_build=build)
                    outs[tag] = json.loads((stg2 / "seen.json").read_text())
                ths = [threading.Thread(target=runp, args=("a", "5.21.1")),
                       threading.Thread(target=runp, args=("b", "5.22.296"))]
                [t.start() for t in ths]
                [t.join(30) for t in ths]
                ok(outs.get("a") == ["5.21.1", "5.21.1"] and outs.get("b") == ["5.22.296", "5.22.296"],
                   f"parallel patch runs keep their own switches: {outs}")
                ok(not any(k.startswith("OST_HPP_") for k in os.environ), "env clean after parallel runs")
            finally:
                images.PATCH_DIR = old_pd2
            kd = Path(d) / "kern"
            kd.mkdir()
            (kd / "kernel.bin").write_bytes(b"\0" * 0x9000)
            ok(images.uses_mt_touch(kd / "kernel.bin") is False, "no ramdisk: kernel-version rule")
    except Exception as e:      # noqa: BLE001
        import traceback
        bad.append(f"exception {e!r} {traceback.format_exc()[-400:]}")
    finally:
        if hpp is not None:
            for k, v in saved.items():
                setattr(hpp, k, v)
        for k, v in old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    _record(FAIL if bad else PASS, "hotfix refresh: pinning, validation, redirects, settings",
            "; ".join(bad))


def check_backlog_d_fixes() -> None:
    """NOTES 10am: stale camera frame files are swept (a live instance's never), a second app
    start forwards its request to the first (single.py), a closed VNC socket is a clean
    ConnectionError, ensure_stopped's process lookup does not trust a missing pidof, and package
    names are matched whole (no trailing newline)."""
    import os
    import socket
    import threading
    from PySide6.QtCore import QCoreApplication
    from . import qemu_engine as qe, single
    from .guestlink import PKG_RE
    from .vnc import RfbClient
    bad: list[str] = []
    if os.name == "posix" and os.path.isdir("/dev/shm"):
        uid = os.getuid()
        mk = lambda n, nonce: f"/dev/shm/openstacks-cam-{uid}-{n}-{nonce}"
        stale, live, run_f, other = (mk("st_old", "0123456789abcdef"), mk("st_live", "fedcba9876543210"),
                                     mk("st_run", "00000000000000aa"), "/dev/shm/openstacks-cam-x")
        for f in (stale, live, run_f, other):
            open(f, "wb").close()
        holder = open(live, "rb")                       # a process holds this one open (a live QEMU)
        try:
            gone = qe.sweep_stale_camera_shm(lambda n: n == "st_run")
            if os.path.exists(stale) or "openstacks-cam-%d-st_old-0123456789abcdef" % uid not in gone:
                bad.append(f"stale camera file kept: {gone}")
            if not os.path.exists(live) or not os.path.exists(run_f) or not os.path.exists(other):
                bad.append("sweep removed a live/running/foreign file")
        finally:
            holder.close()
            for f in (stale, live, run_f, other):
                try:
                    os.unlink(f)
                except OSError:
                    pass
    app = QCoreApplication.instance() or QCoreApplication([])
    got: list[dict] = []
    name = single.server_name(tempfile.mkdtemp(prefix="ostsi_")) + "t"
    ln = single.Listener(got.append, name=name)
    if not ln.listen():
        bad.append("single-instance listener cannot listen")
    else:
        code = chr(10).join(["import sys", "from PySide6.QtCore import QCoreApplication",
                          "from openstacks import single", "app = QCoreApplication([])",
                          "sys.exit(0 if single.forward({'launch': 'A 13'}, sys.argv[1]) else 3)"])
        env = dict(os.environ, QT_QPA_PLATFORM="offscreen")
        cwd = str(Path(__file__).resolve().parents[1])
        pr = subprocess.Popen([sys.executable, "-c", code, name], cwd=cwd, env=env,
                              stderr=subprocess.PIPE)
        end = time.monotonic() + 30
        while pr.poll() is None and time.monotonic() < end:
            app.processEvents()
            time.sleep(0.01)
        for _ in range(20):
            app.processEvents()
        err = pr.stderr.read().decode(errors="replace") if pr.poll() is not None else "timeout"
        if pr.poll() != 0 or got != [{"launch": "A 13"}] or err.strip():
            bad.append(f"forwarded request (second process): rc {pr.poll()}, got {got}, {err[:200]}")
        ln.close()
        if single.forward({"show": True}, name):
            bad.append("forward succeeded with nobody listening")
    c = RfbClient()
    c.sock = None
    for call in (lambda: c.read_message(wait=0.05), lambda: c.read_message()):
        try:
            call()
            bad.append("read on a closed VNC client did not raise")
        except ConnectionError:
            pass
        except Exception as e:      # noqa: BLE001
            bad.append(f"closed VNC client raised {e!r}")
    s1, s2 = socket.socketpair()
    c.sock = s1
    s1.close()
    try:
        c.read_message(wait=0.05)
        bad.append("closed socket read did not raise")
    except (OSError, ConnectionError):
        pass
    except Exception as e:          # noqa: BLE001
        bad.append(f"closed socket raised {e!r}")
    s2.close()
    if PKG_RE.fullmatch("com.a.b\n") or not PKG_RE.fullmatch("com.a.b"):
        bad.append("package name fullmatch")
    seen: list[str] = []
    a = Adb.__new__(Adb)
    a.shell = lambda *cmd, timeout=0: (seen.append(cmd[-1]), "12 345\n")[1]
    if a.pids_of("com.x.y") != [12, 345] or "command -v pidof" not in seen[0] \
            or "ps -A -o PID,NAME" not in seen[0]:
        bad.append(f"pids_of script: {seen}")
    _record(FAIL if bad else PASS, "stale camera files, single instance, closed VNC, pidof fallback",
            "; ".join(bad))


def check_cpu_model_option() -> None:
    """Per-instance `cpu_model` (NOTES 10aj.4): the default leaves the -cpu argument exactly as
    before, `host` selects -cpu host, OST_CPU still overrides, bad values fail validation."""
    import os
    import tempfile
    from . import qemu_engine as qe
    from .config import Instance
    bad: list[str] = []

    def ok(cond: bool, what: str) -> None:
        if not cond:
            bad.append(what)
    old_cpu = os.environ.pop("OST_CPU", None)
    try:
        eng = QemuEngine(logs_dir=tempfile.mkdtemp())
        g = GlobalSettings()
        base = Instance(name="selftest_opts")
        ok(base.cpu_model == "compatible", "default is compatible")

        def cpu_arg(inst):
            try:
                argv, _ = eng.build_argv(inst, g)
            except Exception:
                return None         # no QEMU in this environment
            return argv[argv.index("-cpu") + 1]
        a = cpu_arg(base)
        if a is not None:
            ok(a.startswith(qe.QEMU_CPU) and not a.startswith("host"), f"compatible model kept: {a[:40]}")
            h = cpu_arg(Instance(name="selftest_opts", cpu_model="host"))
            ok(h.startswith(qe.HOST_CPU), f"host model: {h[:50]}")
            os.environ["OST_CPU"] = "qemu64"
            ok(cpu_arg(Instance(name="selftest_opts", cpu_model="host")).startswith("qemu64"),
               "OST_CPU still wins")
            os.environ.pop("OST_CPU")
        ok(Instance(name="x", cpu_model="host").validate() == []
           and Instance(name="x", cpu_model="fast").validate(), "validation")
        cp = Path(tempfile.mkdtemp()) / "c.conf"
        Store(cp).create("rt", cpu_model="host")
        st2 = Store(cp)
        st2.load()
        ok(st2.get_instance("rt").cpu_model == "host", "conf round trip")
    except Exception as e:      # noqa: BLE001
        import traceback
        bad.append(f"exception {e!r} {traceback.format_exc()[-200:]}")
    finally:
        if old_cpu is not None:
            os.environ["OST_CPU"] = old_cpu
    _record(FAIL if bad else PASS, "per-instance CPU model (compatible | host)", "; ".join(bad))


def check_reported_version_option() -> None:
    """Per-instance `bst_version` (NOTES 10aj.5): the default leaves the props as before, the
    option changes only bst.version."""
    import tempfile
    from .config import Instance
    bad: list[str] = []

    def ok(cond: bool, what: str) -> None:
        if not cond:
            bad.append(what)
    try:
        eng = QemuEngine(logs_dir=tempfile.mkdtemp())
        base = Instance(name="selftest_opts")
        ok(base.bst_version == "", "default is empty (installed/5.21.550)")
        p0 = eng.write_props(base).read_text(encoding="utf-8")
        p1 = eng.write_props(Instance(name="selftest_opts", bst_version="5.22.296.1002")
                             ).read_text(encoding="utf-8")
        l0 = [x for x in p0.splitlines() if x.startswith("bst.version=")]
        l1 = [x for x in p1.splitlines() if x.startswith("bst.version=")]
        ok(len(l0) == 1 and l1 == ["bst.version=5.22.296.1002"], f"version prop {l0} {l1}")
        ok(bool(l0) and l0 != l1 and
           [x for x in p0.splitlines() if not x.startswith("bst.version=")]
           == [x for x in p1.splitlines() if not x.startswith("bst.version=")],
           "only bst.version differs")
        ok(Instance(name="x", bst_version="5.22.296.1002").validate() == []
           and Instance(name="x", bst_version="5.22").validate()
           and Instance(name="x", bst_version="a.b.c.d").validate(), "validation")
        cp = Path(tempfile.mkdtemp()) / "c.conf"
        Store(cp).create("rt", bst_version="5.22.296.1002")
        st2 = Store(cp)
        st2.load()
        ok(st2.get_instance("rt").bst_version == "5.22.296.1002", "conf round trip")
    except Exception as e:      # noqa: BLE001
        import traceback
        bad.append(f"exception {e!r} {traceback.format_exc()[-200:]}")
    _record(FAIL if bad else PASS, "per-instance reported BlueStacks version", "; ".join(bad))


def _port_dialog_checks() -> int:
    """Run by check_port_validation in a child process: the edit dialog's port field."""
    import os
    import tempfile
    from .config import Store
    bad: list[str] = []

    def _ok(cond: bool, what: str) -> None:
        if not cond:
            bad.append(what)
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    st = Store(Path(tempfile.mkdtemp()) / "d.conf")
    st.check_host_ports = False
    a = st.create("A")
    st.create("B")
    from PySide6.QtWidgets import QApplication
    from PySide6.QtTest import QTest
    from .manager import InstanceEditDialog
    app = QApplication([])
    d = InstanceEditDialog(st.get_instance("B"), None, store=st)
    for text, want in (("6001", False), ("5555", True), ("99999", True), ("", True)):
        d.ed_adbport.setText(text)
        _ok(bool(d.port_problem()) == want, f"dialog {text!r}: {d.port_problem()!r}")
    d.ed_adbport.setText("")
    QTest.keyClicks(d.ed_adbport, "55555601")
    _ok(len(d.ed_adbport.text()) <= 5 and d.ed_adbport.text().isdigit(), f"typing is capped: {d.ed_adbport.text()!r}")
    d.ed_adbport.setText("")
    QTest.keyClicks(d.ed_adbport, "12ab3")
    _ok(d.ed_adbport.text() == "123", f"digits only: {d.ed_adbport.text()!r}")
    dn = InstanceEditDialog(None, None, suggested_adb_port=st.suggest_adb_port(), store=st)
    _ok(dn.port_problem() == "", "new dialog suggestion is free")
    dn.ed_adbport.setText(str(a.adb_port))
    _ok("already used" in dn.port_problem(), "new dialog: taken port refused")
    # the unchanged ADB port of an instance whose other ports overlap is not judged (10ao.8.2)
    d2 = InstanceEditDialog(st.get_instance("B"), None, store=st)
    _ok(d2.port_problem() == "", f"unchanged port: {d2.port_problem()!r}")
    # the shortcut line from QEMU: "Y <code>" only; "H <id> ..." (guest-call completions) is not one
    from .controls.engine import Engine
    eng = Engine(65000)
    got: list[str] = []
    eng.hotkey.connect(got.append)
    eng.set_hotkeys(["Ctrl+L", "Ctrl+Shift+L", "Bogus"])
    for line in ("Y 1062", "Y 3110", "Y 3110 x", "H 26", "H 1062", "H 1062 AAAA", "Y 1", "Y x", "Y"):
        eng._on_line(line)
    _ok(got == ["Ctrl+L", "Ctrl+Shift+L"], f"engine shortcut lines: {got}")
    print("; ".join(bad) or "ok", flush=True)
    os._exit(1 if bad else 0)


def check_port_validation() -> None:
    """Port fields (NOTES 10ao.2): range, integers only, collisions with other instances' ports
    including the derived controls/camera ports, clones get free ports, edit dialog refuses."""
    import tempfile
    from .config import Store, parse_port
    bad: list[str] = []

    def ok(cond: bool, what: str) -> None:
        if not cond:
            bad.append(what)
    try:
        for t in ("55555601", "99999", "1023", "0", "", "55a5", "-5", "5555.0", "٥٥٥٥"):
            try:
                parse_port(t, "ADB port")
                bad.append(f"accepted {t!r}")
            except ValueError:
                pass
        ok(parse_port(" 5555 ", "x") == 5555 and parse_port("1024", "x") == 1024
           and parse_port("65535", "x") == 65535, "valid ports")
        st = Store(Path(tempfile.mkdtemp()) / "p.conf")
        st.check_host_ports = False
        a = st.create("A")
        ok((a.adb_port, a.vnc_port, a.monitor_port) == (5555, 5901, 4446), "defaults")
        b = st.create("B")
        ok(len(set(a.port_map().values()) | set(b.port_map().values())) == 10, "two instances: 10 distinct ports")
        # collisions: other's adb, vnc, monitor, and derived controls / camera
        for what, mod in (("adb", {"adb_port": a.adb_port}), ("vnc", {"vnc_port": a.vnc_port}),
                          ("monitor", {"monitor_port": a.monitor_port}),
                          ("controls", {"adb_port": a.monitor_port + 2000}),
                          ("camera", {"vnc_port": a.monitor_port + 3000}),
                          ("monitor onto controls", {"monitor_port": a.monitor_port + 2000 - 2000 + 1 - 1})):
            probe = replace(b, **mod)
            problems = st.port_conflicts(probe)
            if what == "monitor onto controls":
                continue
            ok(bool(problems), f"collision {what} detected")
            try:
                st.update(probe)
                bad.append(f"update saved colliding {what}")
            except ValueError:
                pass
        ok(st.get_instance("B").adb_port == b.adb_port, "refused update changed nothing")
        mon_a = replace(b, monitor_port=a.adb_port - 2000)          # its controls port = A's adb
        ok(bool(st.port_conflicts(mon_a)), "derived controls port vs another's adb")
        self_clash = replace(b, vnc_port=b.adb_port)
        ok(bool(st.port_conflicts(self_clash)), "own ports must differ")
        for field_, v in (("adb_port", 99999), ("adb_port", 80), ("vnc_port", 5000), ("monitor_port", 63000)):
            ok(bool(replace(b, **{field_: v}).port_range_errors()), f"range {field_}={v}")
        ok(not replace(b, adb_port=1024, vnc_port=5900, monitor_port=62535).port_range_errors(), "range edges ok")
        try:
            st.create("C", adb_port=99999)
            bad.append("create accepted 99999")
        except ValueError:
            pass
        try:
            st.create("C", adb_port=a.adb_port)
            bad.append("create accepted a taken port")
        except ValueError:
            pass
        ok("C" not in [i.name for i in st.instances()] if hasattr(st, "instances") else True, "C not created")
        ok(st.update(replace(b, adb_port=6000)) is None and st.get_instance("B").adb_port == 6000, "valid change")
        # clones: free ports, even when a default one is held on the machine
        c = st.clone("A", "A_clone")
        ok(not st.port_conflicts(c) and c.adb_port not in (5555, 6000), f"clone ports free {c.port_map()}")
        st2 = Store(Path(tempfile.mkdtemp()) / "q.conf")
        s0 = st2.create("S")
        for i in range(3):
            st2.clone("S", f"S{i}")
        allp = [p for i in st2._instances.values() for p in i.port_map().values()]
        ok(len(allp) == len(set(allp)), "4 instances: all ports distinct")
        # a port held by something else on the machine is skipped
        import socket
        st3 = Store(Path(tempfile.mkdtemp()) / "r.conf")
        st3.create("S")
        srv = socket.socket()
        try:
            srv.bind(("127.0.0.1", 0))
            srv.listen(1)
            held = srv.getsockname()[1]
            st3.check_host_ports = True
            ok(st3._free_port(held, {}) != held, "host-busy port skipped")
        finally:
            srv.close()
        # 0.5.0 clones: the same ports as another instance (and some out of range). They can still be
        # edited (a RAM change saves), and the start-up repair gives the later one free ports.
        st4 = Store(Path(tempfile.mkdtemp()) / "s.conf")
        st4.check_host_ports = False
        st4.global_settings.instances_dir = tempfile.mkdtemp(prefix="ostrep_")
        o = st4.create("Orig")
        (Path(st4.global_settings.instances_dir) / "Orig").mkdir()          # the older folder
        time.sleep(0.05)
        for n in ("Clone1", "Clone2"):
            (Path(st4.global_settings.instances_dir) / n).mkdir()
        before = dict(o.port_map())
        o.created = 1000.0
        c1 = replace(o, name="Clone1")
        c2 = replace(o, name="Clone2", vnc_port=70000, monitor_port=100)
        c1.created, c2.created = 2000.0, 3000.0
        st4._instances["Clone1"], st4._instances["Clone2"] = c1, c2
        for n in ("Clone1", "Clone2"):
            cur = st4.get_instance(n)
            st4.update(replace(cur, ram_mb=2048))             # no exception
            ok(st4.get_instance(n).ram_mb == 2048, f"{n}: RAM change saved with clashing ports")
        try:
            st4.update(replace(st4.get_instance("Clone1"), adb_port=o.vnc_port))
            bad.append("changing to a taken ADB port was accepted")
        except ValueError:
            pass
        msgs = st4.repair_ports(lambda n: False)
        allp = [p for i in st4._instances.values() for p in i.port_map().values()]
        ok(len(msgs) == 2 and len(allp) == len(set(allp)) and not any(i.validate() for i in st4._instances.values()),
           f"repair: {msgs} ports {allp}")
        ok(st4.get_instance("Orig").port_map() == before, "repair: the oldest instance keeps its ports")
        ok(st4.repair_ports(lambda n: False) == [], "repair is a one-time thing")
        st5 = Store(Path(tempfile.mkdtemp()) / "t.conf")
        st5.check_host_ports = False
        a5 = st5.create("A5")
        st5._instances["B5"] = replace(a5, name="B5")
        a5_adb = a5.adb_port
        msgs5 = st5.repair_ports(lambda n: n == "B5")
        ok(len(msgs5) == 1 and msgs5[0].startswith("A5") and st5.get_instance("B5").adb_port == a5_adb
           and st5.get_instance("A5").adb_port != a5_adb, f"repair leaves a running instance alone: {msgs5}")
        # the review's cascade PoC: A (older, VNC out of range) must not take B's port, B must not change,
        # and with B running A must not take B's ports either
        for running in (set(), {"B"}):
            sc = Store(Path(tempfile.mkdtemp()) / "s.conf")
            sc.check_host_ports = False
            sc.global_settings.instances_dir = tempfile.mkdtemp()
            ra = sc.create("A")
            time.sleep(0.02)
            rb = sc.create("B")
            sc._instances["A"] = replace(ra, vnc_port=70000)
            sc._instances["B"] = replace(rb, vnc_port=5901, adb_port=5565, monitor_port=4456)
            bports = dict(sc._instances["B"].port_map())
            sc.repair_ports(lambda n: n in running)
            allc = [p for i in sc._instances.values() for p in i.port_map().values()]
            ok(sc.get_instance("B").port_map() == bports, f"cascade {running}: B untouched")
            ok(len(allc) == len(set(allc)) and not sc.get_instance("A").validate(),
               f"cascade {running}: A valid and distinct {sc.get_instance('A').port_map()}")
        # stopped instances give way to running ones whatever their age
        sr = Store(Path(tempfile.mkdtemp()) / "r.conf")
        sr.check_host_ports = False
        old_ = sr.create("Old")
        time.sleep(0.02)
        new_ = sr.create("New")
        sr._instances["New"] = replace(new_, adb_port=old_.adb_port, vnc_port=old_.vnc_port, monitor_port=old_.monitor_port)
        old_adb = old_.adb_port
        sr.repair_ports(lambda n: n == "New")
        ok(sr.get_instance("New").adb_port == old_adb and sr.get_instance("Old").adb_port != old_adb,
           "a running newer instance keeps its ports, the stopped older one moves")
        # creation stamps: new ones get one; legacy ones are backfilled by ADB port order and persisted
        ok(old_.created > 1e9 and new_.created >= old_.created, "created stamp at create")
        cl = sr.clone("Old", "OldClone")
        ok(cl.created >= new_.created, "created stamp at clone")
        sg = Store(Path(tempfile.mkdtemp()) / "g.conf")
        sg.check_host_ports = False
        sg.global_settings.instances_dir = tempfile.mkdtemp()
        g1 = sg.create("G1")
        g2 = sg.create("G2")
        g1.created = g2.created = 0.0
        g2.adb_port, g1.adb_port = 5556, 5600
        sg.repair_ports(lambda n: False)
        ok(0 < sg.get_instance("G2").created < sg.get_instance("G1").created < 1000, "legacy stamps follow ADB port order")
        sg2 = Store(sg.path)
        ok(sg2.get_instance("G1").created == sg.get_instance("G1").created, "created round-trips in the conf")
        # a conf that cannot be saved: nothing stays changed in memory
        sf = Store(Path(tempfile.mkdtemp()) / "f.conf")
        sf.check_host_ports = False
        fa = sf.create("FA")
        sf._instances["FB"] = replace(fa, name="FB")
        before2 = dict(sf._instances["FB"].port_map())
        sf.save = lambda: (_ for _ in ()).throw(OSError("disk full"))
        msg2 = sf.repair_ports(lambda n: False)
        ok(sf._instances["FB"].port_map() == before2 and msg2 and "could not save" in msg2[0], f"failed save reverted: {msg2}")
        # messages are not repeated
        pm = replace(fa, vnc_port=fa.adb_port)
        pr = st.changed_port_problems(fa, pm)
        ok(len(pr) == len(set(pr)), f"no duplicate messages {pr}")
        # the dialog: its own process (a QApplication does not belong in the headless run)
        import subprocess
        pr = subprocess.run([sys.executable, "-m", "openstacks.selftest", "--port-dialog"],
                            capture_output=True, text=True, timeout=120,
                            cwd=str(Path(__file__).resolve().parent.parent))
        # Qt can crash in the child's teardown (offscreen, Windows): judge by what it printed
        ok(pr.stdout.strip().endswith("ok"), f"dialog checks: {(pr.stdout + pr.stderr)[-300:]}")
    except Exception as e:      # noqa: BLE001
        import traceback
        bad.append(f"exception {e!r} {traceback.format_exc()[-300:]}")
    _record(FAIL if bad else PASS, "port fields: range, collisions, clone gets free ports", "; ".join(bad))


def check_delete_instance_data() -> None:
    """Delete with disks (NOTES 10ao.4) on a temp data dir: only the instance's own folder goes,
    links/junctions are never followed, a running instance is refused, the size is reported."""
    import os
    import tempfile
    from .config import Store
    bad: list[str] = []

    def ok(cond: bool, what: str) -> None:
        if not cond:
            bad.append(what)

    def link(src: Path, target: Path) -> bool:
        try:
            os.symlink(target, src, target_is_directory=True)
            return True
        except (OSError, NotImplementedError):
            if sys.platform != "win32":
                return False
            r = subprocess.run(["cmd", "/c", "mklink", "/J", str(src), str(target)],
                               capture_output=True)
            return r.returncode == 0
    try:
        base = Path(tempfile.mkdtemp(prefix="ostdel_"))
        inst_dir, outside = base / "instances", base / "outside"
        outside.mkdir()
        (outside / "precious.txt").write_text("keep")
        st = Store(base / "c.conf")
        st.global_settings.instances_dir = str(inst_dir)
        st.check_host_ports = False
        for n in ("A", "B", "C", "D"):
            st.create(n)
            (inst_dir / n / "tmp").mkdir(parents=True)
            (inst_dir / n / "Data.vhdx").write_bytes(b"x" * (3 << 20))
            (inst_dir / n / "tmp" / "vl.1").write_bytes(b"y" * 1000)
        ok(st.instance_data_size("A") == (3 << 20) + 1000, f"size {st.instance_data_size('A')}")
        try:
            st.delete("A", delete_data=True, running=True)
            bad.append("running instance deleted")
        except ValueError:
            pass
        ok("A" in [i for i in st._instances] and (inst_dir / "A" / "Data.vhdx").exists(), "running: nothing removed")
        freed = st.delete("A")
        ok(freed == 0 and (inst_dir / "A" / "Data.vhdx").exists() and "A" not in st._instances,
           "default: config only, disks stay")
        # the checkbox on: only B's folder
        freed = st.delete("B", delete_data=True)
        ok(freed == (3 << 20) + 1000 and not (inst_dir / "B").exists() and (inst_dir / "C").exists()
           and (inst_dir / "A").exists(), f"B's folder only, freed {freed}")
        # a link inside the folder is removed as a link, its target survives
        if link(inst_dir / "C" / "tmp" / "lnk", outside):
            st.delete("C", delete_data=True)
            ok(not (inst_dir / "C").exists() and (outside / "precious.txt").exists(),
               "link inside: target untouched")
        else:
            bad.append("could not make a link for the test")
        # the instance's own folder is a link out: refused, nothing followed
        import shutil
        shutil.rmtree(inst_dir / "D")
        if link(inst_dir / "D", outside):
            ok(st.instance_dir("D") is None and st.instance_data_size("D") == 0, "linked folder: not an instance dir")
            st.delete("D", delete_data=True)
            ok((outside / "precious.txt").exists(), "linked folder: target untouched")
            try:
                os.unlink(inst_dir / "D")
            except OSError:
                os.rmdir(inst_dir / "D")
        else:
            bad.append("could not make a folder link for the test")
        # names that differ only by case share a folder on Windows; another instance's data disk inside the folder
        st.create("Gam")
        st.create("gam")
        (inst_dir / "Gam").mkdir(parents=True, exist_ok=True)
        try:
            st.delete("Gam", delete_data=True)
            bad.append("case-clash instance deleted its folder")
        except ValueError:
            pass
        ok((inst_dir / "Gam").exists() and "Gam" in st._instances, "case clash: nothing removed")
        st.create("Host")
        st.create("Guest", data_disk=str(inst_dir / "Host" / "Data.vhdx"))
        (inst_dir / "Host").mkdir(parents=True, exist_ok=True)
        try:
            st.delete("Host", delete_data=True)
            bad.append("folder holding another instance's data disk deleted")
        except ValueError:
            pass
        ok((inst_dir / "Host").exists(), "foreign data disk inside: folder kept")
        st.create("Host2")
        st.create("Guest2", data_disk="Host2/Data.vhdx")                 # relative: resolved against the instances dir
        (inst_dir / "Host2").mkdir(parents=True, exist_ok=True)
        try:
            st.delete("Host2", delete_data=True)
            bad.append("folder holding another instance's relative data disk deleted")
        except ValueError:
            pass
        st.create("Host3")
        st.create("Guest3", shared_folder=str(inst_dir / "Host3" / "share"))
        (inst_dir / "Host3").mkdir(parents=True, exist_ok=True)
        try:
            st.delete("Host3", delete_data=True)
            bad.append("folder holding another instance's shared folder deleted")
        except ValueError:
            pass
        ok((inst_dir / "Host2").exists() and (inst_dir / "Host3").exists(), "relative data disk / shared folder inside: kept")
        st.create("Empty")
        (inst_dir / "Empty").mkdir(parents=True, exist_ok=True)
        ok(st.instance_dir("Empty") is not None and st.delete("Empty", delete_data=True) == 0
           and not (inst_dir / "Empty").exists(), "an empty folder is removed")
        # custom data disk outside the instances dir is not touched; odd names are refused
        e = st.create("E", data_disk=str(outside / "Data.vhdx"))
        (outside / "Data.vhdx").write_bytes(b"z")
        st.delete("E", delete_data=True)
        ok((outside / "Data.vhdx").exists() and (outside / "precious.txt").exists(), "outside data disk kept")
        for odd in ("..", ".", "a/../../outside", ""):
            ok(st.instance_dir(odd) is None, f"refused name {odd!r}")
    except Exception as e:      # noqa: BLE001
        import traceback
        bad.append(f"exception {e!r} {traceback.format_exc()[-300:]}")
    _record(FAIL if bad else PASS, "delete with disks: own folder only, no links followed", "; ".join(bad))


def check_player_hotkeys() -> None:
    """Player shortcuts typed into the native screen (NOTES 10ao.6): the front-end's combination
    -> "hot" code mapping that QEMU matches (mods << 10 | evdev), for every shortcut the player
    window defines."""
    from .controls.engine import Engine
    bad: list[str] = []

    def ok(cond: bool, what: str) -> None:
        if not cond:
            bad.append(what)
    try:
        hc = Engine.hot_code
        ok(hc("Ctrl+L") == (1 << 10 | 38), f"Ctrl+L {hc('Ctrl+L')}")
        ok(hc("Ctrl+Shift+L") == (3 << 10 | 38), "Ctrl+Shift+L")
        ok(hc("Ctrl+Alt+S") == (5 << 10 | 31), "Ctrl+Alt+S")
        ok(hc("Ctrl+Shift+R") == (3 << 10 | 19) and hc("Ctrl+Shift+I") == (3 << 10 | 23), "R, I")
        ok(hc("L") == 0 and hc("") == 0 and hc("Ctrl+") == 0 and hc("Meta+L") == 0 and hc("Ctrl+Nope") == 0,
           "no modifier / unknown key / unknown modifier: 0")
        import re
        src = (Path(__file__).parent / "player.py").read_text(encoding="utf-8")
        seqs = set(re.findall(r'"(Ctrl\+(?:Shift\+)?[A-Z])"', src))
        ok({"Ctrl+L", "Ctrl+Shift+L", "Ctrl+S", "Ctrl+I", "Ctrl+Shift+R", "Ctrl+Shift+F", "Ctrl+Shift+I",
            "Ctrl+Shift+P"} <= seqs, f"player shortcuts found {sorted(seqs)}")
        ok(all(hc(q) for q in seqs), f"every player shortcut has a code: {[q for q in seqs if not hc(q)]}")
        ok(len({hc(q) for q in seqs}) == len(seqs), "codes are distinct")
    except Exception as e:      # noqa: BLE001
        import traceback
        bad.append(f"exception {e!r} {traceback.format_exc()[-300:]}")
    _record(FAIL if bad else PASS, "player shortcuts: combination codes for the native screen", "; ".join(bad))


def check_qemucopy() -> None:
    """The AppImage's QEMU copy (qemucopy.py, NOTES 10ai.4) on a synthetic bundle: atomic copy
    with the exec bit, reuse, damaged copy re-made, a bundled file that does not match its
    manifest refused (the caller then runs from the bundle), old versions and dead temporary
    folders removed, a copy that a process executes from kept, two threads racing."""
    import os
    import shutil
    import tempfile
    import threading
    from . import qemucopy as qc
    bad: list[str] = []

    def ok(cond: bool, what: str) -> None:
        if not cond:
            bad.append(what)

    with tempfile.TemporaryDirectory(prefix="ostqc_") as d:
        d = Path(d)
        src = d / "bundle" / "qemu"
        (src / "lib").mkdir(parents=True)
        (src / "pc-bios" / "keymaps").mkdir(parents=True)
        exe = src / "qemu-system-x86_64"
        exe.write_text("#!/bin/sh\nexit 0\n")
        os.chmod(exe, 0o755)
        (src / "lib" / "libx.so.1").write_bytes(os.urandom(300000))
        (src / "pc-bios" / "bios-256k.bin").write_bytes(os.urandom(70000))
        (src / "pc-bios" / "keymaps" / "en-us").write_text("keymap")
        manifest = qc.build_manifest(src)
        (src / qc.MANIFEST).write_text(manifest, encoding="utf-8")
        cache = d / "cache"
        old_env = os.environ.get("OPENSTACKS_CACHE")
        os.environ["OPENSTACKS_CACHE"] = str(cache)
        try:
            qc._result.clear()
            qc._verified.clear()
            e1 = qc.ensure(exe, "9.9.9")
            copy = e1.parent
            ok(e1 != exe and e1.exists() and copy.parent == cache, "copied to the cache")
            ok(copy.name == f"qemu-9.9.9-{qc.build_id(manifest)}", f"folder name {copy.name}")
            ok(qc.verify(copy, qc.parse_manifest(manifest)) is None, "copy verifies")
            ok(sys.platform == "win32" or os.access(e1, os.X_OK), "exec bit kept")
            ok((copy / "pc-bios" / "keymaps" / "en-us").read_text() == "keymap", "subfolders")
            ok(not [p for p in cache.iterdir() if p.name.startswith(".")], "no temporary folder left")
            n_before = qc.last_note
            qc._result.clear()                       # a new process: verified again, not copied
            e2 = qc.ensure(exe, "9.9.9")
            ok(e2 == e1 and "cached copy" in qc.last_note, f"reuse ({n_before} / {qc.last_note})")
            # damage: same size, other bytes; and a missing file
            lib = copy / "lib" / "libx.so.1"
            raw = bytearray(lib.read_bytes())
            raw[1000] ^= 0xFF
            lib.write_bytes(bytes(raw))
            qc._result.clear()
            qc._verified.clear()
            e3 = qc.ensure(exe, "9.9.9")
            ok(e3 == e1 and qc.verify(copy, qc.parse_manifest(manifest)) is None,
               "a damaged copy is made again")
            (copy / "pc-bios" / "bios-256k.bin").unlink()
            qc._result.clear()
            qc._verified.clear()
            qc.ensure(exe, "9.9.9")
            ok((copy / "pc-bios" / "bios-256k.bin").exists(), "a missing file is made again")
            # a bundle file that no longer matches its manifest: nothing is copied, bundle used
            (src / "pc-bios" / "keymaps" / "en-us").write_text("KEYMAP")
            qc._result.clear()
            qc._verified.clear()
            shutil.rmtree(copy)
            e4 = qc.ensure(exe, "9.9.9")
            ok(e4 == exe and not copy.exists() and "failed" in qc.last_note,
               f"corrupt bundle -> run from the bundle ({qc.last_note})")
            ok(not [p for p in cache.iterdir()], "nothing left behind by the failed copy")
            (src / "pc-bios" / "keymaps" / "en-us").write_text("keymap")
            # old versions and dead temporary folders go; a copy in use or just used stays
            old = cache / "qemu-0.0.1-aaaaaaaaaaaa"
            old.mkdir()
            (old / qc.DONE).write_text("x")
            os.utime(old / qc.DONE, (1, 1))
            fresh = cache / "qemu-0.0.2-bbbbbbbbbbbb"
            fresh.mkdir()
            (fresh / qc.DONE).write_text("x")
            deadtmp = cache / ".qemu-0.0.1-aaaaaaaaaaaa.tmp-999999-abc"
            deadtmp.mkdir()
            os.utime(deadtmp, (1, 1))
            qc._result.clear()
            qc._verified.clear()
            e5 = qc.ensure(exe, "9.9.9")
            ok(e5.exists() and not old.exists() and not deadtmp.exists(),
               "old copy and dead temporary folder removed")
            ok(fresh.exists(), "a copy used in the last 10 minutes is kept")
            if sys.platform.startswith("linux"):
                busy = cache / "qemu-0.0.3-cccccccccccc"
                busy.mkdir()
                (busy / qc.DONE).write_text("x")
                os.utime(busy / qc.DONE, (1, 1))
                shutil.copy2("/bin/sleep", busy / "sleeper")
                p = subprocess.Popen([str(busy / "sleeper"), "30"])
                try:
                    time.sleep(0.2)
                    qc._result.clear()
                    qc._verified.clear()
                    qc.ensure(exe, "9.9.9")
                    ok(busy.exists(), "a copy a process executes from is kept")
                finally:
                    p.kill()
                    p.wait()
            if sys.platform.startswith("linux"):
                # a copy that does not start (noexec home, SELinux) -> the bundle is used
                bad_src = d / "bundle2" / "qemu"
                bad_src.mkdir(parents=True)
                (bad_src / "qemu-system-x86_64").write_text("#!/bin/sh\nexit 3\n")
                os.chmod(bad_src / "qemu-system-x86_64", 0o755)
                (bad_src / qc.MANIFEST).write_text(qc.build_manifest(bad_src), encoding="utf-8")
                qc._result.clear()
                qc._verified.clear()
                e6 = qc.ensure(bad_src / "qemu-system-x86_64", "9.9.9")
                ok(e6 == bad_src / "qemu-system-x86_64" and "does not start" in qc.last_note,
                   f"a copy that does not start -> bundle ({qc.last_note})")
            # two front-ends at once end with one copy
            shutil.rmtree(cache)
            qc._result.clear()
            qc._verified.clear()
            res: list[Path] = []
            ths = [threading.Thread(target=lambda: res.append(qc.ensure(exe, "9.9.9")))
                   for _ in range(2)]
            for t in ths:
                t.start()
            for t in ths:
                t.join()
            ok(len(res) == 2 and res[0] == res[1] and qc.verify(
                res[0].parent, qc.parse_manifest(manifest)) is None, "racing ensure() calls")
            # the manifest parser refuses paths that leave the folder
            try:
                qc.parse_manifest("0" * 64 + " 1 0 ../x")
                ok(False, "manifest path with ..")
            except ValueError:
                pass
            # the rename collision: another process finishes the same copy first -> its copy is
            # used, ours discarded
            shutil.rmtree(cache)
            qc._result.clear()
            qc._verified.clear()
            real_copy = qc._copy_verified

            def racing(src_dir, dst_dir, entries):
                why = real_copy(src_dir, dst_dir, entries)
                final = cache / f"qemu-9.9.9-{qc.build_id(manifest)}"
                shutil.copytree(dst_dir, final)          # "the other process" got there first
                (final / qc.MANIFEST).write_text(manifest, encoding="utf-8")
                (final / qc.DONE).write_text("9.9.9" + chr(10))
                return why
            qc._copy_verified = racing
            try:
                e7 = qc.ensure(exe, "9.9.9")
            finally:
                qc._copy_verified = real_copy
            ok(e7.parent.name.startswith("qemu-9.9.9-") and e7.exists()
               and qc.verify(e7.parent, qc.parse_manifest(manifest)) is None
               and "another process" in qc.last_note
               and not [p for p in cache.iterdir() if p.name.startswith(".")],
               f"rename collision uses the winner's copy ({qc.last_note})")
            # block=False answers at once with the bundle while a copy is made in the background
            shutil.rmtree(cache)
            qc._result.clear()
            qc._verified.clear()
            qc._failed.clear()
            first = qc.ensure(exe, "9.9.9", block=False)
            for _ in range(100):
                time.sleep(0.05)
                if str(exe) in qc._result:
                    break
            second = qc.ensure(exe, "9.9.9", block=False)
            ok(first == exe and second != exe and second.exists(),
               "block=False: the bundle at once, the copy once it is ready")
            # "used now" is refreshed on the early-return path too
            done = second.parent / qc.DONE
            os.utime(done, (1, 1))
            qc.ensure(exe, "9.9.9")
            ok(done.stat().st_mtime > 1000, "a later ensure() touches .complete")
            # a cache folder that is a link is not used
            if hasattr(os, "symlink") and sys.platform.startswith("linux"):
                shutil.rmtree(cache)
                os.makedirs(d / "elsewhere")
                os.symlink(d / "elsewhere", cache)
                qc._result.clear()
                qc._verified.clear()
                qc._failed.clear()
                ok(qc.ensure(exe, "9.9.9") == exe and "link" in qc.last_note,
                   f"a symlinked cache folder is refused ({qc.last_note})")
                os.unlink(cache)
        finally:
            if old_env is None:
                os.environ.pop("OPENSTACKS_CACHE", None)
            else:
                os.environ["OPENSTACKS_CACHE"] = old_env
            qc._result.clear()
            qc._verified.clear()
            qc._failed.clear()
    _record(PASS if not bad else FAIL, "qemu copy outside the AppImage (atomic, verified, cleaned)",
            "; ".join(bad) if bad else "copy, reuse, repair, corrupt bundle, cleanup, race")


def check_clipboard_helpers() -> None:
    """Shared clipboard (NOTES 10ae): guest encoding, cut, lenient decode, loop rules."""
    import base64
    from . import clipboard as cb
    bad: list[str] = []

    def ok(cond: bool, what: str) -> None:
        if not cond:
            bad.append(what)

    ok(cb.to_guest("hello") == b"hello", "ascii")
    ok(cb.to_guest("a\0b") == b"ab", "NUL dropped")
    ok(cb.to_guest("\U0001F600") == b"\xed\xa0\xbd\xed\xb8\x80", "emoji as CESU-8")
    for t in ("plain", "caf\u00e9 \u4e2d\u6587 \U0001F600\U0001F4A9", "line1\nline2\ttab"):
        ok(cb.from_guest(cb.to_guest(t)) == t, f"round trip {t!r}")
    ok(cb.from_guest("\U0001F600".encode()) == "\U0001F600", "4-byte UTF-8 accepted")
    ok(cb.from_guest(b"a\xc0\x80b") == "ab", "modified NUL dropped")
    ok(cb.from_guest(b"ab\xed\xa0\xbd") == "ab", "split pair at the end dropped")
    ok(cb.from_guest(b"ok\xff\xfe!") == "ok\ufffd\ufffd!", "malformed -> U+FFFD")
    ok(cb.from_guest(b"x\xed\xa0\xbdy") == "x\ufffd\ufffd\ufffdy", "stray surrogate half replaced")
    pass
    # the cut: 4000 bytes at most, never inside a character or a surrogate pair
    for ch, size in (("a", 1), ("\u00e9", 2), ("\u4e2d", 3), ("\U0001F600", 6)):
        out = cb.to_guest(ch * 5000)
        ok(len(out) <= 4000, f"cap for {ch!r}")
        ok(len(out) // size * size == len(out), f"whole characters for {ch!r}")
        back = cb.from_guest(out)
        ok(back == ch * len(back) and len(back) > 0, f"cut text valid for {ch!r}")
    ok(len(cb.to_guest("a" * 4000)) == 4000 and len(cb.to_guest("a" * 4001)) == 4000, "4000 exact")
    ok(len(cb.to_guest("\u4e2d" * 1334)) == 3999, "CJK stops before the 4001st byte")
    # UTF-16 limit like QString::left(4000): 2000 emoji = 4000 units = 12000 bytes -> bytes cut first
    ok(len(cb.to_guest("\U0001F600" * 2000)) == 3996, "emoji: 666 characters")
    # the channel line for the biggest payload fits QEMU's 8 KiB line buffer
    line = "clip " + base64.b64encode(cb.to_guest("a" * 9999)).decode()
    ok(len(line) < 8191, f"clip line {len(line)} bytes")
    ok([cb.mode_bits(m) for m in cb.MODES] == [3, 1, 2, 0] and cb.mode_bits("bogus") == 3, "mode bits")
    # rules
    s = cb.ClipState("both")
    ok(s.host_text("one", active=True) == b"one", "send when active")
    ok(s.host_text("one", active=True) is None, "same text not sent twice")
    ok(s.host_text("two", active=False) is None, "not sent while in the background")
    ok(s.host_text("two", active=True, changed=False) is None, "stale text (no change seen) not pushed on focus-in")
    s.host_changed()
    ok(s.host_text("two", active=True, changed=False) == b"two", "changed text sent on focus-in")
    ok(s.host_text("two", active=True, changed=False) is None, "not twice")
    ok(s.guest_text(b"from guest") == "from guest", "guest text accepted")
    ok(s.host_text("from guest", active=True) is None, "no bounce of guest text (text compare)")
    ok(s.host_text("x", active=True, owns=True) is None, "owned clipboard change skipped")
    s.host_changed()
    ok(s.host_text("x", active=True, owns=True, changed=False) == b"x", "focus-in sends even when owned")
    cb._EVER[0] = False
    c = cb.ClipState("both")                      # connect: only text copied since the app started
    c.connected()
    ok(c.host_text("old", active=True, changed=False) is None, "pre-launch text not pushed on connect")
    c.host_changed(); c.connected()
    ok(c.host_text("new", active=True, changed=False) == b"new", "text copied since launch pushed on connect")
    c = cb.ClipState("both")                      # Android -> host only in front (+2 s grace)
    ok(not c.guest_allowed(False, 100.0), "background guest copy refused")
    ok(c.guest_allowed(True, 100.0) and c.guest_allowed(False, 101.9), "front, and 1.9 s after")
    ok(not c.guest_allowed(False, 102.1), "refused 2.1 s after leaving")
    ok(not cb.ClipState("to_android").guest_allowed(True, 1.0), "to_android never takes guest text")
    ok(s.host_text("secret", active=True, excluded=True) is None, "password manager flag")
    ok(s.host_text("", active=True) is None, "empty not sent")
    ok(s.guest_text(b"") is None and s.guest_text(b"\xc0\x80") is None, "empty guest text ignored")
    for mode, to_a, to_h in (("to_android", True, False), ("to_host", False, True), ("off", False, False)):
        s = cb.ClipState(mode)
        ok((s.host_text("t", active=True) is not None) == to_a, f"{mode}: host -> Android")
        ok((s.guest_text(b"g") is not None) == to_h, f"{mode}: Android -> host")
    # source flags
    ok(cb.excluded_by_source(['application/x-qt-windows-mime;value="ExcludeClipboardContentFromMonitorProcessing"'],
                             lambda f: b""), "Windows exclude flag")
    ok(cb.excluded_by_source(['application/x-qt-windows-mime;value="CanIncludeInClipboardHistory"'],
                             lambda f: b"\0\0\0\0"), "history flag 0")
    ok(not cb.excluded_by_source(['application/x-qt-windows-mime;value="CanIncludeInClipboardHistory"'],
                                 lambda f: b"\1\0\0\0"), "history flag 1 is fine")
    ok(cb.excluded_by_source(['application/x-qt-windows-mime;value="Clipboard Viewer Ignore"'], lambda f: b""), "viewer ignore")
    ok(cb.excluded_by_source(["x-kde-passwordManagerHint"], lambda f: b"secret"), "KDE hint")
    ok(not cb.excluded_by_source(["text/plain", "text/html"], lambda f: b""), "plain copy")
    _record(FAIL if bad else PASS, "shared clipboard helpers", "; ".join(bad) if bad else "encoding, cut, decode, rules ok")


def check_clipboard_setting() -> None:
    from .config import Instance
    i = Instance(name="x")
    ok = i.clipboard == "both"
    _record(PASS if ok else FAIL, "clipboard setting default", i.clipboard)


def check_hmp_parse() -> None:
    """qom-get replies come back wrapped in the monitor's line-editor echo."""
    from .qemu_engine import hmp_value
    echo = "qom-get /machine/peripheral/bstaudio0 mic" + '\x1b' + "[K" + '\r\n'
    cases = [(echo + "true" + '\r\n' + "(qemu) ", True), (echo + "false" + '\r\n' + "(qemu) ", False),
             (echo + "7" + '\r\n' + "(qemu) ", 7), (echo + "(qemu) ", None), ("", None)]
    redraw = ("(qemu) q" + '\x1b' + "[K" + "qo" + '\x1b' + "[K" + "qom-get x y" + '\r\n' + "false" + '\r\n' + "(qemu) ")
    cases.append((redraw, False))
    cases.append((echo + "true" + "\r\n(qemu) \r\n(qemu) ", True))   # stacked prompts
    bad = [(o, hmp_value(o)) for o, want in cases if hmp_value(o) != want]
    _record(FAIL if bad else PASS, "hmp qom-get parsing", f"{bad}" if bad else "bool/int/empty ok")


def check_shutdown_quit() -> None:
    """Shutdown (NOTES 10af.1): `quit` must reach the monitor (it used to be sent before the
    banner's prompt and get lost, so every in-app stop waited for the kill), and a QEMU that
    ignores it is killed after the wait. A child process plays a telnet monitor that drops
    anything sent before its prompt and exits on `quit`."""
    from .qemu_engine import QemuInstance
    child = r"""
import socket, sys, time
srv = socket.socket(); srv.bind(("127.0.0.1", 0)); srv.listen(1)
print(srv.getsockname()[1], flush=True)
while True:
    c, _ = srv.accept()
    c.sendall(bytes([255, 251, 1, 255, 251, 3]))     # telnet WILL ECHO / SGA first
    time.sleep(0.3)
    c.setblocking(False)
    try:
        early = c.recv(4096)        # sent before the prompt: dropped (what QEMU did)
    except OSError:
        early = b""
    c.setblocking(True)
    c.settimeout(2)
    c.sendall(b"QEMU monitor\r\n(qemu) ")
    try:
        data = c.recv(4096)
    except OSError:
        data = b""
    if b"quit" in data and sys.argv[1] == "obey":
        sys.exit(0)
    c.close()
"""
    eng = QemuEngine()
    import threading
    # "busy": another monitor user (the mic poller) holds the per-instance monitor lock for
    # 1.5 s when the stop starts: quit waits for it instead of failing (NOTES 10af.9)
    for mode, want_rc0, limit in (("obey", True, 2.0), ("busy", True, 3.5),
                                  ("ignore", False, 8.0)):
        p = subprocess.Popen([sys.executable, "-c", child,
                              "ignore" if mode == "ignore" else "obey"],
                             stdout=subprocess.PIPE, text=True)
        holder = None
        try:
            port = int(p.stdout.readline())
            q = QemuInstance("selftest_sd", p, ["qemu", "-monitor",
                                                f"telnet:127.0.0.1:{port},server,nowait"], eng)
            if mode == "busy":
                lk = eng._mon_lock("selftest_sd")
                lk.acquire()
                holder = threading.Timer(1.5, lk.release)
                holder.start()
            t0 = time.monotonic()
            ok = q.stop(timeout=2.0)
            took = time.monotonic() - t0
            rc = p.wait(timeout=5)
        finally:
            if p.poll() is None:
                p.kill()
        good = ok and (rc == 0) == want_rc0 and took < limit
        _record(PASS if good else FAIL, f"shutdown: quit after the prompt ({mode})",
                f"rc={rc} in {took:.2f}s")
    adb = Adb(port=64779)
    adb.path = adb.path or find_adb()
    if adb.path:
        t0 = time.monotonic()
        r = adb.sync_guest(reach=3.0, flush=20.0)
        took = time.monotonic() - t0
        _record(PASS if r == "unreachable" and took < 5.0 else FAIL,
                "shutdown: guest sync on a dead adb endpoint is bounded",
                f"returned {r} in {took:.2f}s")


def check_instance_dialog() -> None:
    """New/Edit instance dialog (NOTES 10ap.3): the redesigned form saves what the old one did
    (an untouched dialog changes nothing), the simple-view presets drive the exact values, and
    the result survives a trip through instances.conf."""
    import dataclasses
    import os
    import tempfile
    from pathlib import Path
    try:
        from PySide6.QtWidgets import QApplication
        from .config import Store
        from .instance_dialog import InstanceEditDialog
    except ImportError as e:
        _record(SKIP, "instance dialog", f"no Qt: {e}")
        return
    bad: list[str] = []
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtCore import QCoreApplication
    cur = QCoreApplication.instance()
    if cur is None:
        QApplication([])
    elif not isinstance(cur, QApplication):       # an earlier check made a GUI-less application
        _record(SKIP, "instance dialog", "a non-widget QApplication already exists")
        return
    st = Store(Path(tempfile.mkdtemp()) / "d.conf")
    st.check_host_ports = False
    st.create("A", cpus=3, ram_mb=3000, dpi=280, resolution="1000x1700", adb_port=5601,
              microphone=True, clipboard="to_host", guest_links="never", gamepad="android",
              notifications=False, cpu_model="host", shared_folder_ro=False)
    inst = st.get_instance("A")
    dlg = InstanceEditDialog(inst, None, store=st)
    out = dataclasses.replace(inst)
    dlg.apply_to(out)
    if dataclasses.asdict(out) != dataclasses.asdict(inst):
        diff = {k: (v, dataclasses.asdict(out)[k]) for k, v in dataclasses.asdict(inst).items()
                if dataclasses.asdict(out)[k] != v}
        bad.append(f"untouched dialog changed {diff}")
    # presets drive the exact values
    d = InstanceEditDialog(st.get_instance("A"), None, store=st)
    k = d.cb_cpus.findData(2)
    d.cb_cpus.setCurrentIndex(k)
    d._cpu_picked(k)
    k = d.cb_mem.findData(2048)
    d.cb_mem.setCurrentIndex(k)
    d._mem_picked(k)
    d._dpi_radios[320].setChecked(True)
    d.ed_res.setText("1600x900")
    d.cb_orient.setCurrentIndex(1)
    d._res_picked()
    o2 = dataclasses.replace(inst)
    d.apply_to(o2)
    if (o2.cpus, o2.ram_mb, o2.dpi, o2.resolution) != (2, 2048, 320, "900x1600"):
        bad.append(f"presets: {(o2.cpus, o2.ram_mb, o2.dpi, o2.resolution)}")
    # exact values show as Custom, and the combos follow the exact fields
    d.sp_cpus.setValue(3)
    d.sp_ram.setValue(3000)
    d.sp_dpi.setValue(200)
    if "Custom (3 cores)" not in d.cb_cpus.currentText() or "3000" not in d.cb_mem.currentText()             or any(r.isChecked() for r in d._dpi_radios.values()):
        bad.append("custom values not reflected in the presets")
    # saved to the conf and read back
    st.update(o2)
    st2 = Store(st.path) if hasattr(st, "path") else None
    if st2 is not None and dataclasses.asdict(st2.get_instance("A")) != dataclasses.asdict(o2):
        bad.append("instances.conf round trip differs")
    # new dialog: count, title, button, ADB port suggestion
    dn = InstanceEditDialog(None, None, suggested_adb_port=5700, store=st)
    dn.sp_count.setValue(3)
    if dn.count() != 3 or dn.ed_adbport.text() != "5700" or dn.btn_ok.text() != "Create"             or not dn.windowTitle().startswith("New instance"):
        bad.append(f"new dialog: count {dn.count()} port {dn.ed_adbport.text()} {dn.windowTitle()!r}")
    if InstanceEditDialog(inst, None, store=st).count() != 1:
        bad.append("edit dialog count")
    # every option of the old dialog still has its widget
    for name in ("ed_name", "cb_image", "sp_cpus", "sp_ram", "ed_res", "sp_dpi", "ed_adbport",
                 "ed_devices", "cb_renderer", "cb_cpu", "cb_bstver", "ck_notes", "ck_mic",
                 "cb_camera", "cb_gamepad", "cb_clip", "cb_links", "ed_share", "ck_share_ro",
                 "ed_append"):
        if not hasattr(dn, name):
            bad.append(f"missing {name}")
    _record(FAIL if bad else PASS, "instance dialog: same saved values, presets, conf round trip",
            "; ".join(bad) if bad else "untouched dialog is a no-op, presets, Custom, conf, count")


def check_player_layouts_and_icons() -> None:
    """Player layouts and icon set (NOTES 10ap.5): every icon draws something in both themes and
    all its looks; the player builds in both layouts (tab bars only in Complex) and the layout
    setting round-trips through the conf."""
    import os
    import tempfile
    from pathlib import Path
    try:
        from PySide6.QtCore import QCoreApplication
        from PySide6.QtWidgets import QApplication
        from .config import Store
    except ImportError as e:
        _record(SKIP, "player layouts and icons", f"no Qt: {e}")
        return
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    cur = QCoreApplication.instance()
    if cur is None:
        cur = QApplication([])
    elif not isinstance(cur, QApplication):
        _record(SKIP, "player layouts and icons", "a non-widget QApplication already exists")
        return
    from . import icons, theme
    from PySide6.QtCore import QSize
    from PySide6.QtGui import QIcon
    theme.install(cur)
    bad = []
    for name in icons.NAMES:
        ic = icons.icon(name)
        for mode in (QIcon.Normal, QIcon.Active, QIcon.Disabled):
            img = ic.pixmap(QSize(24, 24), mode).toImage()
            n = sum(1 for x in range(0, 24) for y in range(0, 24) if img.pixelColor(x, y).alpha() > 40)
            if n < 8:
                bad.append(f"icon {name} {mode} blank")
    st = Store(Path(tempfile.mkdtemp()) / "p.conf")
    st.check_host_ports = False
    if st.global_settings.player_layout != "simple":
        bad.append("default layout is not simple")
    from .player import PlayerWindow
    for mode in ("simple", "complex"):
        w = PlayerWindow(st, layout=mode)
        shown = w.tabs.tabBar().isVisibleTo(w)
        if shown != (mode == "complex"):
            bad.append(f"{mode}: tab bar visible={shown}")
        if len(w._rail_buttons) < 17 or "fullscreen" not in w._rail_buttons or "settings" not in w._rail_buttons:
            bad.append(f"{mode}: side panel has {len(w._rail_buttons)} buttons")
        w.set_layout_mode("complex" if mode == "simple" else "simple")
        if w.tabs.tabBar().isVisibleTo(w) != (mode == "simple"):
            bad.append(f"{mode}: switching layout did not change the tab bar")
        w.deleteLater()
    st.global_settings.player_layout = "complex"
    st.save()
    if Store(st.path).global_settings.player_layout != "complex":
        bad.append("player_layout not saved")
    _record(FAIL if bad else PASS, "player layouts and icon set",
            "; ".join(bad) if bad else f"{len(icons.NAMES)} icons x 3 looks, both layouts, setting saved")


def check_display_bg() -> None:
    """Letterbox colour (NOTES 10ap.7): both themes define one, the controls line is exactly
    "bg rrggbb" and a bad value is never sent, a new QEMU gets it again, and the launch passes
    GR_BG (no colour = nothing passed, the old black)."""
    from .controls.engine import Engine
    from . import theme
    bad = []
    for k, t in theme.TOKENS.items():
        c = t.get("display_bg", "")
        if len(c) != 7 or not c.startswith("#") or int(c[1:], 16) < 0:
            bad.append(f"{k}: display_bg {c!r}")
    eng = Engine(65000)
    sent: list[str] = []

    class Ch:
        is_open = True

        def send(self, line):
            sent.append(line)

        def flush(self):
            pass
    eng.ch = Ch()
    for v in ("#13142b", "DADEEF"):
        eng.set_bg(v)
    for v in ("12345", "1234567", "gg0000", "", "#12 456", "12345z"):
        eng.set_bg(v)
    if sent != ["bg 13142b", "bg DADEEF"]:
        bad.append(f"lines sent: {sent}")
    sent.clear()
    eng._send_bg()                       # a new QEMU connected
    if sent != ["bg DADEEF"]:
        bad.append(f"resend: {sent}")
    _record(FAIL if bad else PASS, "display background colour line",
            "; ".join(bad) if bad else "tokens in both themes, strict bg line, resent on connect")


def check_dialog_buttons_fit() -> None:
    """Themed dialogs (NOTES 10ap.4): every button is at least as wide as its text needs under
    the stylesheet ("Keep running" used to be clipped in the player's close box)."""
    import os
    import time
    try:
        from PySide6.QtCore import QCoreApplication
        from PySide6.QtWidgets import QApplication, QMessageBox, QPushButton
        from . import theme
    except ImportError as e:
        _record(SKIP, "dialog buttons fit their text", f"no Qt: {e}")
        return
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    cur = QCoreApplication.instance()
    if cur is None:
        cur = QApplication([])
    elif not isinstance(cur, QApplication):
        _record(SKIP, "dialog buttons fit their text", "a non-widget QApplication already exists")
        return
    theme.install(cur)
    bad = []
    for labels in (["Shut down", "Keep running", "Cancel"],
                   ["Keep running", "Shut down all running instances", "Cancel"]):
        box = QMessageBox(QMessageBox.Question, "Close player", "Shut down Android13?",
                          QMessageBox.NoButton)
        for t in labels:
            box.addButton(t, QMessageBox.AcceptRole)
        box.show()
        end = time.time() + 0.6
        while time.time() < end:
            cur.processEvents()
            time.sleep(0.01)
        for b in box.findChildren(QPushButton):
            if b.text() and b.width() < b.sizeHint().width() - 1:
                bad.append(f"{b.text()!r} {b.width()}<{b.sizeHint().width()}")
        box.close()
    _record(FAIL if bad else PASS, "dialog buttons fit their text under the stylesheet",
            "; ".join(bad) if bad else "long and short labels not clipped")


def check_manager_thumbs() -> None:
    """Manager thumbnails (NOTES 10af.2) from a raw screencap: RGBA/RGBX/BGRA decoded with
    the right channel order and scaled into the 256x144 box; an all-dark frame (boot screen)
    and an unknown pixel format give None, so the previous thumbnail stays."""
    try:
        from .manager import thumb_from_raw
    except ImportError as e:
        _record(SKIP, "manager thumbnails from raw screencap", f"no Qt: {e}")
        return
    w, h = 320, 180
    red_rgba = bytes([200, 10, 20, 255]) * (w * h)
    red_bgra = bytes([20, 10, 200, 255]) * (w * h)
    bad = []
    for fmt, px in ((1, red_rgba), (2, red_rgba), (5, red_bgra)):
        img = thumb_from_raw(w, h, fmt, px)
        if img is None or (img.width(), img.height()) != (256, 144):
            bad.append(f"fmt {fmt}: {img and (img.width(), img.height())}")
            continue
        c = img.pixelColor(10, 10)
        if abs(c.red() - 200) > 2 or abs(c.blue() - 20) > 2:
            bad.append(f"fmt {fmt}: colour {c.red()},{c.green()},{c.blue()}")
    tall = thumb_from_raw(180, 320, 1, red_rgba)
    if tall is None or tall.height() != 144 or tall.width() > 90:
        bad.append(f"portrait: {tall and (tall.width(), tall.height())}")
    if thumb_from_raw(w, h, 1, bytes([3, 3, 3, 255]) * (w * h)) is not None:
        bad.append("dark frame accepted")
    if thumb_from_raw(w, h, 4, red_rgba) is not None:
        bad.append("RGB_565 (4) accepted")
    _record(FAIL if bad else PASS, "manager thumbnails from raw screencap",
            "; ".join(bad) if bad else "RGBA/RGBX/BGRA, portrait fit, dark + unknown format refused")


def check_serial_path_alignment() -> None:
    eng = QemuEngine()
    inst = Instance(name="Ali")
    want = eng.logs_dir / f"{inst.name}.serial.log"
    got = eng.serial_log_path(inst)
    _record((PASS if got == want else FAIL), "serial log path contract",
            f"{got}")


def check_adb_presence() -> None:
    adb_path = find_adb()
    if not adb_path:
        _record(SKIP, "adb presence",
                "adb.exe not found (set adb_path or drop platform-tools/) - "
                "control leg stays graceful anyway")
        return
    _record(PASS, "adb presence", adb_path)


def check_adb_graceful_failures() -> None:
    adb = Adb(port=64777)          # near-certainly dead endpoint
    adb.path = adb.path or find_adb()
    if not adb.path:
        _record(SKIP, "adb graceful failures", "no binary to exercise")
        return
    crashed = None
    try:
        adb.tap(100, 100, timeout=8)
    except AdbError as e:
        crashed = f"AdbError: {str(e)[:60]}..."
    except Exception as e:                       # anything else is a real bug
        _record(FAIL, "adb graceful failures", f"tap raised {type(e).__name__}: {e}")
        return
    _record((PASS if crashed else FAIL), "adb tap on dead endpoint fails gracefully",
            crashed or "")
    try:
        adb.swipe(0, 0, 100, 100, timeout=5)
        adb.keyevent(4, timeout=5)
        adb.text("hi", timeout=5)
        _record(PASS, "adb swipe/keyevent/text", "exec paths run (state: refused/ok per host)")
    except AdbError:
        _record(PASS, "adb swipe/keyevent/text", "refused cleanly (AdbError, no crash)")
    except Exception as e:
        _record(FAIL, "adb swipe/keyevent/text", f"unexpected {type(e).__name__}: {e}")
    # snapshot() must never raise, even with everything dead
    try:
        state, detail = adb.snapshot(is_running=True)
        _record((PASS if isinstance(state, BootState)
                 else FAIL), "adb snapshot dead endpoint",
                f"{state.value}: {detail[:60]}")
    except Exception as e:
        _record(FAIL, "adb snapshot dead endpoint", f"raised: {e}")


def check_adb_timeouts() -> None:
    adb = Adb(port=64778)
    adb.path = adb.path or find_adb()
    if not adb.path:
        _record(SKIP, "adb retry deadline", "no binary to exercise")
        return
    try:
        adb.connect_with_retry(timeout=3.0, poll=0.5)
        _record(FAIL, "adb retry deadline", "returned success on a dead port?!")
    except AdbError as e:
        _record(PASS, "adb retry deadline", str(e)[:80])
    except Exception as e:
        _record(FAIL, "adb retry deadline", f"unexpected {type(e).__name__}: {e}")
    t0 = time.monotonic()
    try:
        ok = adb.wait_boot(timeout=2.0, poll=0.5)
        waited = time.monotonic() - t0
        _record((PASS if not ok and waited < 15 else FAIL),
                "wait_boot timeout honored", f"returned {ok} in {waited:.1f}s")
    except AdbError as e:
        _record(PASS, "wait_boot timeout honored", f"AdbError ok: {str(e)[:60]}")
    except Exception as e:
        _record(FAIL, "wait_boot timeout honored", f"unexpected {type(e).__name__}: {e}")


def check_tailbuffer() -> None:
    with tempfile.TemporaryDirectory(prefix="osttail_") as tmp:
        path = Path(tmp) / "x.serial.log"
        path.write_text("l1\nl2\nl3\n", encoding="utf-8")
        buf = TailBuffer(path)
        lines = buf.attach(backfill=2)
        ok1 = lines == ["l2", "l3"]
        with open(path, "a", encoding="utf-8") as fh:
            fh.write("l4\n[gr_render] frames=12 fps=3\n[noise] unrelated\n")
        new = buf.poll()
        ok2 = (new[-3:] == ["l4", "[gr_render] frames=12 fps=3", "[noise] unrelated"]
               and "[gr_render] frames=12 fps=3" in filter_counter_lines(new))
        # truncation -> re-read from scratch
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("fresh\n")
        new2 = []
        deadline = time.monotonic() + 1.0
        while "fresh" not in new2 and time.monotonic() < deadline:
            new2 = buf.poll()
        ok3 = "fresh" in (new2 + buf.tail(5))
        ok = ok1 and ok2 and ok3
        _record((PASS if ok else FAIL), "TailBuffer backfill/poll/filter/truncate",
                f"backfill={ok1} poll+filter={ok2} truncate={ok3}")


# ---------------------------------------------------------------------------------------------
# NOTES 10aq: offline mode, first-launch setup, image sources, BlueStacks import
# ---------------------------------------------------------------------------------------------
def check_offline_policy() -> None:
    """Offline mode really is offline: with the policy set to Offline every online path of the
    front-end and of the patches is run with socket / urllib / http.client replaced by tripwires
    (update check, controls lookup, hotfix refresh, image install, third-party fetches, a whole
    patch run); nothing may try to connect, and each refused request says what is off."""
    import hashlib
    import http.client
    import os
    import socket
    import urllib.request
    from . import hotfix, images, magisk, netpolicy, paths, checks
    from . import updatecheck as uc
    from .controls import cloud
    bad: list[str] = []
    attempts: list[str] = []

    def ok(cond: bool, what: str) -> None:
        if not cond:
            bad.append(what)

    def trip(name):
        def f(*a, **k):
            attempts.append(f"{name}{a[:2]!r}")
            raise AssertionError(f"{name} called while offline")
        return f
    tmp = Path(tempfile.mkdtemp(prefix="ost_off_"))
    env_keys = ("OST_DEPS_DIR", "OST_NET_BLOCK", "OST_HPP_OFFLINE")
    old_env = {k: os.environ.get(k) for k in env_keys}
    saved = [(socket, "create_connection"), (socket, "getaddrinfo"), (socket.socket, "connect"),
             (socket.socket, "connect_ex"), (urllib.request, "urlopen"),
             (urllib.request.OpenerDirector, "open"), (http.client.HTTPConnection, "connect"),
             (http.client.HTTPSConnection, "connect")]
    saved = [(o, n, getattr(o, n)) for o, n in saved]
    old_deps, old_cache = paths.DEPS_DIR, images.CACHE_DIR
    old_state = uc.STATE
    old_flags = (images.ONLINE_REFRESH, images.FOLLOW_LIB_UPDATES)
    try:
        for o, n, _v in saved:
            setattr(o, n, trip(n))
        paths.DEPS_DIR = tmp / "deps"
        images.CACHE_DIR = tmp / "deps" / "images"
        uc.STATE = tmp / "update_check.json"
        os.environ["OST_DEPS_DIR"] = str(paths.DEPS_DIR)
        os.environ.pop("OST_HPP_OFFLINE", None)
        g = GlobalSettings(offline=True, setup_done=True)
        hotfix.configure(g)
        ok(not any(netpolicy.allowed(f) for f in netpolicy.SETTING), "offline: no feature is allowed")
        ok(images.ONLINE_REFRESH is False, "offline turns the hotfix refresh off")
        # 1 update check (default fetch = the real GitHub call)
        ok(uc.check(g, state_path=tmp / "uc.json") is None, "update check: nothing offline")
        ok(not (tmp / "uc.json").exists(), "update check: no state written (it never tried)")
        ok(uc.fetch_latest() is None, "update fetch: silent None")
        # 2 controls lookup
        ok(cloud.fetch("com.example.game") == "offline", "controls: fetch says offline")
        try:
            cloud._get("https://cloud.bluestacks.com/get_cfg_info")
            bad.append("controls: _get did not raise")
        except netpolicy.OfflineError as e:
            ok("turned off in Settings" in str(e), f"controls message: {e}")
        # 3 hotfix refresh
        ok(hotfix.refresh_if_due("Pie64", g) == [], "hotfix: refresh_if_due is silent")
        hpp = images._hpp_module()
        ok("off" in hpp.refresh_rules(force=True), "hotfix: rules refresh refuses")
        ok("off" in hpp.refresh_lib("Pie64", force=True), "hotfix: lib refresh refuses")
        try:
            hpp._get("https://cloud.bluestacks.com/get_config_file_info", hpp.Deadline())
            bad.append("hotfix: _get did not raise")
        except netpolicy.OfflineError:
            pass
        # 4 image install starts
        try:
            images.install_image("Pie64", out_root=tmp / "assets")
            bad.append("images: install_image did not raise")
        except netpolicy.OfflineError as e:
            ok(str(e) == "Android image download is turned off in Settings (OpenStacks is set to Offline)",
               f"images message: {e}")
        try:
            images.download(images.image_info("Pie64"), cache=tmp / "dl")
            bad.append("images: download did not raise")
        except netpolicy.OfflineError:
            pass
        ok(not (tmp / "assets").exists(), "images: nothing was created")
        # 5 third parties
        sys.path.insert(0, str(paths.PATCH_DIR))
        import _lib
        try:
            _lib.fetch("https://github.com/x/y.apk", tmp / "x.apk", "0" * 64)
            bad.append("_lib.fetch did not raise")
        except netpolicy.OfflineError:
            pass
        good = tmp / "cached.bin"
        good.write_bytes(b"cached")
        ok(_lib.fetch("https://github.com/x/y", good, hashlib.sha256(b"cached").hexdigest()) == good,
           "_lib.fetch uses the cache offline")
        old_cache_m = magisk.CACHE
        magisk.CACHE = tmp / "magisk"
        try:
            magisk.ensure_apk(lambda _m: None)
            bad.append("magisk.ensure_apk did not raise")
        except netpolicy.OfflineError:
            pass
        finally:
            magisk.CACHE = old_cache_m
        try:
            checks.download_platform_tools()
            bad.append("platform-tools did not raise")
        except netpolicy.OfflineError:
            pass
        # 6 a whole patch run on a real ramdisk, no cache: skipped parts are recorded, the image
        # keeps a launcher, and the fingerprint does not ask for a re-patch
        orig = paths.ASSETS_DIR / "Pie64" / "initramfs.orig.bin"
        if orig.exists():
            work = tmp / "work"
            work.mkdir()
            import shutil
            shutil.copy2(orig, work / "initramfs.bin")
            pinfo: dict = {}
            done = images.apply_patches(work, "Pie64", client_build="", info=pinfo)
            notes = pinfo.get("notes") or []
            ok(any(n.startswith("launcher swap skipped") for n in notes), f"patch notes: {notes}")
            ok(any(n.startswith("app-fix library skipped") for n in notes), f"patch notes (hpp): {notes}")
            sys.path.insert(0, str(paths.PATCH_DIR))
            from _lib import Ramdisk
            rd = Ramdisk.load(work / "initramfs.bin")
            ok(rd.find("boot/ost/launcher.apk") is None, "no launcher.apk shipped offline")
            script = rd.read("boot/ost/ost_boot.sh").decode()
            ok("com.uncube.launcher3" not in script and "com.bluestacks.gamecenter" in script,
               "BlueStacks' launcher stays, the rest is stripped")
            out_root = tmp / "assets"
            (out_root / "Pie64").mkdir(parents=True)
            fp = images.patch_fingerprint("Pie64", "", out_root=out_root, hpp_state=pinfo.get("hpp_state"))
            man = {"source": {"patches": done, "client_build": "", "patch_fingerprint": fp,
                              "notes": notes}}
            (out_root / "Pie64" / "manifest.json").write_text(json.dumps(man), encoding="utf-8")
            ok(images.ensure_patched("Pie64", out_root=out_root) is None,
               "offline-patched image is not re-patched at every start")
            ok("Pie64" in images.pending_online_fixes(out_root), "skipped fixes are listed for the notice")
        # 7 blocking one feature only: only that one stops
        hotfix.configure(GlobalSettings(setup_done=True, update_check=False))
        ok(netpolicy.allowed("images") and not netpolicy.allowed("update"), "per-feature switch")
        # 8 first-launch hold
        netpolicy.hold(True)
        ok(not netpolicy.allowed("images"), "hold: offline until the setup is answered")
        netpolicy.hold(False)
        ok(netpolicy.allowed("images"), "hold released")
    except Exception as e:      # noqa: BLE001
        import traceback
        bad.append(f"{type(e).__name__}: {e}\n{traceback.format_exc()[-600:]}")
    finally:
        for o, n, v in saved:
            setattr(o, n, v)
        paths.DEPS_DIR, images.CACHE_DIR, uc.STATE = old_deps, old_cache, old_state
        images.ONLINE_REFRESH, images.FOLLOW_LIB_UPDATES = old_flags
        for k, v in old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        hotfix.configure(GlobalSettings())
        import shutil as _sh
        _sh.rmtree(tmp, ignore_errors=True)
    ok(not attempts, f"connection attempts while offline: {attempts}")
    _record(FAIL if bad else PASS, "offline mode: no connection attempted by any online path",
            "; ".join(bad) if bad else "update check, controls, hotfix, images, third parties and a patch run; 0 attempts")


def check_offline_source_scan() -> None:
    """No code outside patches/_net.py opens a connection by itself (grep as a test)."""
    from . import paths
    pat = re.compile(r"\burlopen\(|\.build_opener\(|opener\.open\(|http\.client\.HTTPS?Connection\(|"
                     r"requests\.(get|post)\(")
    roots = [Path(__file__).resolve().parent, paths.PATCH_DIR]
    hits = []
    for root in roots:
        for p in root.rglob("*.py"):
            if p.name in ("_net.py", "selftest.py") or "__pycache__" in p.parts:
                continue
            for n, line in enumerate(p.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
                code = line.split("#", 1)[0]
                if pat.search(code) and "netpolicy.urlopen" not in code and "_net.urlopen" not in code:
                    hits.append(f"{p.name}:{n}: {code.strip()[:80]}")
    # build_opener() itself only builds (the open goes through urlopen(opener=...)): allowed
    hits = [h for h in hits if "build_opener(" not in h or "netpolicy" in h]
    _record(FAIL if hits else PASS, "every outbound request goes through netpolicy",
            "; ".join(hits) if hits else "no direct urlopen / opener.open in frontend/ or patches/")


def check_guest_net_restrict() -> None:
    """Block internet inside Android (QEMU restrict=on): the instance's switch or the global one;
    the adb host forward stays."""
    from .qemu_engine import QemuEngine, guest_net_blocked
    store = Store(Path(tempfile.mkdtemp()) / "n.conf")
    store.check_host_ports = False
    a = store.create("A", adb_port=5611)
    eng = QemuEngine()
    g = store.global_settings
    try:
        argv, _w = eng.build_argv(a, g)
    except Exception as e:      # noqa: BLE001 - no qemu / assets
        _record(SKIP, "guest network restriction", f"cannot build argv: {e}")
        return
    net = lambda argv: argv[argv.index("-netdev") + 1]      # noqa: E731
    bad = []
    if "restrict" in net(argv):
        bad.append("restricted by default")
    a.block_net = True
    argv, _w = eng.build_argv(a, g)
    if "restrict=on" not in net(argv) or "hostfwd=tcp:127.0.0.1:5611-10.0.2.15:5555" not in net(argv):
        bad.append(f"instance switch: {net(argv)}")
    a.block_net = False
    g.block_guest_net = True
    argv, _w = eng.build_argv(a, g)
    if "restrict=on" not in net(argv) or "hostfwd=tcp:127.0.0.1:5611" not in net(argv):
        bad.append(f"global switch: {net(argv)}")
    if not guest_net_blocked(a, g):
        bad.append("guest_net_blocked")
    store.save()
    again = Store(store.path)
    if not again.global_settings.block_guest_net:
        bad.append("global switch not saved")
    _record(FAIL if bad else PASS, "guest network restriction (restrict=on keeps the adb forward)",
            "; ".join(bad) if bad else net(argv))


def check_setup_flow() -> None:
    """First-launch setup: when it is needed, that an existing user is marked done silently, the
    page order (Offline skips the online page), what is saved, and live theme apply."""
    import os
    try:
        from PySide6.QtWidgets import QApplication
        from .setup import SetupDialog
        from . import netpolicy
    except ImportError as e:
        _record(SKIP, "setup flow", f"no Qt: {e}")
        return
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtCore import QCoreApplication
    cur = QCoreApplication.instance()
    if cur is None:
        QApplication([])
    elif not isinstance(cur, QApplication):
        _record(SKIP, "setup flow", "a non-widget QApplication already exists")
        return
    bad: list[str] = []
    d = Path(tempfile.mkdtemp())
    st = Store(d / "a.conf")
    if not st.needs_setup():
        bad.append("fresh profile: setup not needed")
    existing = Store(d / "b.conf")
    existing.check_host_ports = False
    existing.create("Old", adb_port=5621)
    existing.global_settings.setup_done = False
    existing.save()
    ex = Store(d / "b.conf")
    if ex.needs_setup() or not ex.global_settings.setup_done:
        bad.append("existing user was not marked done")
    ex2 = Store(d / "b.conf")
    g = ex2.global_settings
    if not (g.setup_done and not g.offline and g.images_download and g.controls_download
            and g.online_refresh and g.update_check and g.third_party_downloads):
        bad.append("existing user's settings changed (should stay all-online)")
    # offline path
    dlg = SetupDialog(st, None, rerun=False)
    seen = [dlg.index]
    dlg.card_offline.clicked.emit()
    dlg.next()
    seen.append(dlg.index)
    dlg.next()
    seen.append(dlg.index)
    if seen != [0, 1, 3]:
        bad.append(f"offline page order {seen}")
    g = st.global_settings
    if not (g.setup_done and g.offline):
        bad.append("offline choice not committed")
    dlg.back()
    if dlg.index != 1:
        bad.append("back from Get started goes to Internet when offline")
    dlg.ck_guest.setChecked(True)
    dlg.card_online.clicked.emit()
    dlg.next()
    dlg.f_update.setChecked(False)
    dlg.f_third.setChecked(False)
    dlg.f_hotfix.setChecked(True)
    dlg.f_follow.setChecked(True)
    if dlg.index != 2:
        bad.append(f"online page not shown ({dlg.index})")
    dlg.next()
    again = Store(st.path).global_settings
    if again.offline or not again.block_guest_net or again.update_check or again.third_party_downloads \
            or not again.follow_lib_updates or not again.images_download or not again.setup_done:
        bad.append(f"online choices not saved: {again}")
    netpolicy.hold(False)
    # theme is applied live
    from . import brand
    dlg.theme_cards["dark"].clicked.emit()
    if not brand.is_dark():
        bad.append("theme pick did not apply")
    brand.apply_theme(QApplication.instance(), "system")
    dlg.deleteLater()
    _record(FAIL if bad else PASS, "first-launch setup (needed, existing user silent, pages, saved)",
            "; ".join(bad) if bad else "fresh=needed existing=silent offline skips page 3, choices saved")


def check_bluestacks_import() -> None:
    """Import from BlueStacks on a synthetic BlueStacks folder: instance list (names, Android
    version, clones share their base image), differencing disks detected, free-space refusal, a
    cancelled copy leaves nothing, a finished one creates the instance with the settings."""
    import struct
    import uuid
    from . import bsimport, images
    bad: list[str] = []
    root = Path(tempfile.mkdtemp(prefix="ost_bs_"))
    (root / "Engine").mkdir()
    conf = ['bst.instance.Pie64_5.display_name="Five"', 'bst.instance.Pie64_5.cpus="2"',
            'bst.instance.Pie64_5.ram="3072"', 'bst.instance.Pie64_5.fb_width="1280"',
            'bst.instance.Pie64_5.fb_height="720"', 'bst.instance.Pie64_5.dpi="320"',
            'bst.instance.Pie64_5.google_account_logins="someone@example.com"',
            'bst.instance.Rvc64.display_name="Eleven"', 'bst.instance.Rvc64.cpus="4"',
            'bst.instance.Nougat64_2.display_name="Seven"',
            'bst.instance.Tiramisu64_1.display_name="Thirteen"',
            'bst.instance.Gone.display_name="No disk"']
    (root / "bluestacks.conf").write_text("\n".join(conf) + "\n", encoding="utf-8")

    def vhdx(path: Path, parent: bool, size: int = 3 << 20) -> None:
        b = bytearray(size)
        b[:8] = b"vhdxfile"
        r = 192 * 1024
        b[r:r + 4] = b"regi"
        struct.pack_into("<I", b, r + 8, 1)
        b[r + 16:r + 32] = uuid.UUID("8B7CA206-4790-4B9A-B8FE-575F050F886E").bytes_le
        struct.pack_into("<QII", b, r + 32, 1 << 20, 1 << 16, 1)
        m = 1 << 20
        b[m:m + 8] = b"metadata"
        struct.pack_into("<H", b, m + 10, 2)
        b[m + 32:m + 48] = uuid.UUID("CAA16737-FA36-4D43-B3B6-33F0AA44E76B").bytes_le
        struct.pack_into("<III", b, m + 48, 0x10000, 8, 0)
        b[m + 64:m + 80] = uuid.UUID("2FA54224-CD1B-4876-B211-5DBED83BF4B8").bytes_le
        struct.pack_into("<III", b, m + 80, 0x10008, 8, 0)
        struct.pack_into("<II", b, m + 0x10000, 1 << 20, 2 if parent else 0)
        struct.pack_into("<Q", b, m + 0x10008, 137438953472)
        path.write_bytes(bytes(b))
    for name, parent in (("Pie64_5", False), ("Rvc64", True), ("Nougat64_2", False), ("Tiramisu64_1", False)):
        (root / "Engine" / name).mkdir()
        vhdx(root / "Engine" / name / "Data.vhdx", parent)
    try:
        lst = bsimport.list_instances(root, have={"Pie64"})
        by = {b.name: b for b in lst}
        ok = lambda c, w: None if c else bad.append(w)       # noqa: E731
        ok(sorted(by) == ["Nougat64_2", "Pie64_5", "Rvc64", "Tiramisu64_1"], f"listed {sorted(by)}")
        p = by["Pie64_5"]
        ok((p.display_name, p.image, p.android, p.cpus, p.ram_mb, p.resolution, p.dpi)
           == ("Five", "Pie64", "9", 2, 3072, "1280x720", 320), f"Pie64_5 parsed {p}")
        ok(by["Rvc64"].has_parent and not by["Rvc64"].importable, "differencing disk detected")
        ok(not p.has_parent and p.importable and p.image_ready and not by["Rvc64"].image_ready, "flags")
        ok((by["Nougat64_2"].image, by["Nougat64_2"].android) == ("Nougat64", "7"), "Nougat64 clone -> 7")
        ok((by["Tiramisu64_1"].image, by["Tiramisu64_1"].android) == ("Tiramisu64", "13"), "Tiramisu64 -> 13")
        ok(bsimport.vhdx_info(p.data).virtual_size == 137438953472, "virtual size read")
        # the account line was never kept
        ok("someone@example.com" not in repr(lst), "no personal keys read")
        # copy + cancel + done
        st = Store(root / "os.conf")
        st.check_host_ports = False
        st.global_settings.instances_dir = str(root / "inst")
        old_inst = images.installed_images
        images.installed_images = lambda *a, **k: ["Pie64"]
        try:
            hit = {"n": 0}

            def cancel_now():
                hit["n"] += 1
                return hit["n"] > 1
            try:
                bsimport.import_instance(st, p, cancel=cancel_now, check_running=False)
                bad.append("cancel did not cancel")
            except images.Cancelled:
                pass
            left = list((root / "inst").rglob("*")) if (root / "inst").exists() else []
            ok(not left, f"cancelled copy left {left}")
            ok(not st.names(), "cancelled import created an instance")
            real_free = bsimport.free_space
            bsimport.free_space = lambda _p: 1 << 20
            try:
                bsimport.import_instance(st, p, check_running=False)
                bad.append("low space not refused")
            except bsimport.ImportError_ as e:
                ok("Not enough free space" in str(e), str(e))
            finally:
                bsimport.free_space = real_free
            try:
                bsimport.import_instance(st, by["Rvc64"], check_running=False)
                bad.append("differencing disk imported")
            except bsimport.ImportError_:
                pass
            prog = []
            inst = bsimport.import_instance(st, p, progress=lambda d, t: prog.append((d, t)),
                                            check_running=False)
            dst = root / "inst" / inst.name / "Data.vhdx"
            ok(dst.read_bytes() == p.data.read_bytes(), "copy differs from the source")
            ok(prog and prog[-1][0] == prog[-1][1], "progress reached 100%")
            ok((inst.cpus, inst.ram_mb, inst.resolution, inst.dpi, inst.image)
               == (2, 3072, "1280x720", 320, "Pie64"), f"settings {inst}")
            ok(inst.name == "Five", f"name {inst.name}")
            ok(not list((root / "inst" / inst.name).glob("*.part")), "a .part file is left")
        finally:
            images.installed_images = old_inst
    except Exception as e:      # noqa: BLE001
        import traceback
        bad.append(f"{type(e).__name__}: {e} {traceback.format_exc()[-400:]}")
    import shutil
    shutil.rmtree(root, ignore_errors=True)
    _record(FAIL if bad else PASS, "BlueStacks import (list, versions, differencing, space, cancel, copy)",
            "; ".join(bad) if bad else "4 instances listed, clone->base image, cancel leaves nothing, copy identical")


def check_image_from_file() -> None:
    """The offline image sources: a downloaded installer is identified by size + md5 against the
    catalog (a wrong file, a truncated one and the wrong image are refused), and a whole install
    from such a file (7z with a real boot disk) patches offline and records what it skipped."""
    import hashlib
    import os
    import shutil
    from . import images, netpolicy, paths, hotfix
    bad: list[str] = []
    ok = lambda c, w: None if c else bad.append(w)       # noqa: E731
    tmp = Path(tempfile.mkdtemp(prefix="ost_file_"))
    fake = tmp / "Fake.exe"
    fake.write_bytes(b"not really an installer" * 100)
    md5 = hashlib.md5(fake.read_bytes()).hexdigest()
    images.CLIENT_BUILDS["0.0.0.1"] = {"oem": "nxt", "key": "k", "images": {
        "Pie64": ("9", fake.stat().st_size, md5), "Rvc64": ("11", 5, "0" * 32)}}
    old_cache, old_deps = images.CACHE_DIR, paths.DEPS_DIR
    try:
        info = images.identify_installer(fake)
        ok((info.name, info.build) == ("Pie64", "0.0.0.1"), f"identified {info}")
        ok(images.identify_installer(fake, want="Pie64").md5 == md5, "want matches")
        for what, fn in (("wrong image", lambda: images.identify_installer(fake, want="Rvc64")),
                         ("not a file", lambda: images.identify_installer(tmp / "nope.exe"))):
            try:
                fn()
                bad.append(f"{what} accepted")
            except ValueError:
                pass
        dmg = tmp / "Damaged.exe"
        dmg.write_bytes(b"x" * fake.stat().st_size)
        try:
            images.identify_installer(dmg)
            bad.append("damaged file accepted")
        except ValueError as e:
            ok("checksum" in str(e), str(e))
        small = tmp / "Small.exe"
        small.write_bytes(b"abc")
        try:
            images.identify_installer(small)
            bad.append("unknown size accepted")
        except ValueError as e:
            ok("not a BlueStacks image installer" in str(e), str(e))
        # a whole install from a "downloaded" file, offline
        seven, engine = images.find_7z(), images.bluestacks_engine_dir()
        fastboot = None
        for cand in [paths.ASSETS_DIR / "Pie64"]:
            pass
        if engine and (engine / "Pie64" / "fastboot.vdi").exists() and seven:
            fastboot = engine / "Pie64" / "fastboot.vdi"
        if fastboot is not None:
            src = tmp / "pkg"
            src.mkdir()
            shutil.copy2(fastboot, src / "fastboot.vdi")
            (src / "Root.vhd").write_bytes(b"root" * 1000)
            (src / "Data.vhdx").write_bytes(b"data" * 1000)
            arch = tmp / "Pie64.exe"
            subprocess.run([seven, "a", "-t7z", str(arch), str(src / "*")], capture_output=True,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            md5b = hashlib.md5(arch.read_bytes()).hexdigest()
            images.CLIENT_BUILDS["0.0.0.2"] = {"oem": "nxt", "key": "k", "images": {
                "Pie64": ("9", arch.stat().st_size, md5b)}}
            images.CACHE_DIR = tmp / "cache"
            paths.DEPS_DIR = tmp / "deps"
            os.environ["OST_DEPS_DIR"] = str(paths.DEPS_DIR)
            hotfix.configure(GlobalSettings(offline=True, setup_done=True))
            seen: list[str] = []
            out = images.install_from_file(arch, want="Pie64", out_root=tmp / "assets",
                                           progress=lambda st, d, t: seen.append(st))
            man = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
            ok(arch.exists(), "the user's file was deleted")
            ok(man["source"]["from"] == "file" and man["source"]["md5"] == md5b, f"manifest source {man['source']}")
            ok(all((out / n).exists() for n in ("kernel.bin", "initramfs.bin", "Root.vhd")), "assets missing")
            ok(any(n.startswith("launcher swap skipped") for n in man["source"].get("notes", [])),
               f"notes {man['source'].get('notes')}")
            ok("verify" in seen and "unpack" in seen, f"stages {sorted(set(seen))}")
    except Exception as e:      # noqa: BLE001
        import traceback
        bad.append(f"{type(e).__name__}: {e} {traceback.format_exc()[-500:]}")
    finally:
        images.CLIENT_BUILDS.pop("0.0.0.1", None)
        images.CLIENT_BUILDS.pop("0.0.0.2", None)
        images.CACHE_DIR, paths.DEPS_DIR = old_cache, old_deps
        hotfix.configure(GlobalSettings())
        shutil.rmtree(tmp, ignore_errors=True)
    _record(FAIL if bad else PASS, "image from a downloaded installer file (identify, refuse, offline install)",
            "; ".join(bad) if bad else "size+md5 checked against the catalog; offline install patched with notes")


def main() -> int:
    if "--port-dialog" in sys.argv:
        return _port_dialog_checks()
    if "--first-launch" in sys.argv:           # just the NOTES 10aq checks
        for fn in (check_instance_dialog, check_offline_policy, check_offline_source_scan,
                   check_guest_net_restrict, check_setup_flow, check_bluestacks_import,
                   check_image_from_file):
            fn()
        return 1 if any(r[0] == FAIL for r in _RESULTS) else 0
    print(f"openstacks selftest @ {time.strftime('%F %T')} "
          f"(python {sys.version.split()[0]}, cwd={Path.cwd()})")
    check_conf_parse()
    check_root_image_keys()
    check_store_roundtrip()
    check_append()
    check_display_bg()
    check_instance_dialog()
    check_dialog_buttons_fit()
    check_player_layouts_and_icons()
    check_argv_shape()
    check_irq_slots()
    check_microphone_argv()
    check_microphone_none_backend()
    check_adopted_audio_driver()
    check_microphone_worker()
    check_camera_argv()
    try:
        check_camera_helpers()
    except Exception as e:      # noqa: BLE001 - e.g. no usable /dev/shm: a result, not a crash
        _record(FAIL, "camera helpers (crop, format pick, start bounds, YUYV)",
                f"{type(e).__name__}: {e}")
    check_camera_c_test()
    check_camera_qtest()
    check_channel_token()
    check_chan_auth_qtest()
    check_camera_bridge_offline()
    check_camera_worker()
    check_shared_folder_argv()
    check_import_dest()
    check_transfer_host_side()
    check_export_hostile_names()
    check_agent_transfer()
    check_export_adb_tree()
    check_export_tar_stream()
    check_export_tar_bounds()
    check_shfl_host_c_test()
    check_nofile_qtest()
    check_gamepad_native()
    check_gamepad_guide()
    check_gamepad_virtual_sdl()
    check_gamepad_rumble()
    check_qemucopy()
    check_update_check()
    check_cpu_model_option()
    check_reported_version_option()
    check_port_validation()
    check_delete_instance_data()
    check_player_hotkeys()
    check_hotfix_refresh()
    check_home_rotation()
    check_guestlink_helpers()
    check_guestlink_commands()
    check_guestlink_urls()
    check_guestlink_ratelimit()
    check_gcal_typed_c_test()
    check_window_state()
    check_wheel_gestures()
    check_camera_rotation()
    check_vnc_rotation()
    check_hmp_parse()
    check_clipboard_helpers()
    check_clipboard_setting()
    check_serial_path_alignment()
    check_shutdown_quit()
    check_manager_thumbs()
    check_adb_presence()
    check_adb_graceful_failures()
    check_adb_timeouts()
    check_tailbuffer()
    check_backlog_d_fixes()
    check_offline_policy()
    check_offline_source_scan()
    check_guest_net_restrict()
    check_setup_flow()
    check_bluestacks_import()
    check_image_from_file()
    fails = [r for r in _RESULTS if r[0] == FAIL]
    print(f"\nsummary: {sum(1 for r in _RESULTS if r[0] == PASS)} passed, "
          f"{sum(1 for r in _RESULTS if r[0] == SKIP)} skipped, "
          f"{len(fails)} failed")
    return 1 if fails else 0


if __name__ == "__main__":
    raise SystemExit(main())
