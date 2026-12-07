"""QEMU spawn engine for OpenStacks instances.

Responsibilities:
  * build the full QEMU argv for an instance from the Store, mirroring the
    proven boot shape of qemu_test\\boot_bst_grbridge.cmd
    (a.k.a. boot_bst_patched.cmd / boot_bst_full.cmd):
        pc machine + whpx/tcg, -kernel kernel.bin -initrd initramfs_full.bin,
        IDE Root[.vhd|_patched.vhd] + Data.qcow2, virtio-net user with hostfwd
        to 10.0.2.15:5555, the bst* paravirt set
            bstvmsg / bstpgaipc,gr=on / bstaudio / hvmem,ram_size_mib=512 /
            vbox-vmmdev
        -no-reboot -no-shutdown, -display none (-vnc kept for the RFB route),
        -serial file:<log>, -monitor telnet:<port>,server,nowait.
    The GR_* host env knobs (GR_BRIDGE / GR_SYN_MODE / GR_RENDERER_MODE /
    GR_HPP=1 / GR_RCVER=3) are set exactly like the proven .cmd when
    bstpgaipc gr=on is active.
  * start/stop/poll a QEMU process (QemuInstance wrapper).
  * per-instance log files (serial log via -serial file:, stdout/stderr into
    logs/<name>.qemu.log).
  * shutdown: guest `sync` over adb, then "quit" on the telnet monitor, with
    terminate() and kill() fallbacks (NOTES 10af.1).
  * detect whether the QEMU binary supports the bst* devices and transparently
    fall back to a bst-less stock-QEMU argv (with a warning).

Pure stdlib; usable from CLI (`python -m openstacks.qemu_engine <name> --argv`)
and from Qt worker threads.
"""

from __future__ import annotations

import hashlib
import os
import re
import secrets
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from .config import DEFAULT_ACCEL, GlobalSettings, Instance, REPO_ROOT

from . import paths, procs

LOGS_DIR = paths.LOGS_DIR
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
MSYS2_BIN = r"C:\msys64\ucrt64\bin"          # DLLs needed by the patched build
# Phase-73 guest CPU: qemu64 lacks SSSE3/SSE4 (libhoudini aborts ARM apps,
# 0xdead0000); "host"/AVX models crash the initramfs sh under WHPX (AVX
# state), so: the baseline + the SSE4 family. Override with OST_CPU.
# Phase-76: +invtsc + vmware-cpuid-freq (with -accel whpx,hyperv=off) make
# QEMU report VMware and the TSC frequency, so the guest kernel uses the TSC
# clocksource instead of the HPET, whose every read is an MMIO exit. (Real
# BlueStacks gives the guest a paravirtual KVM clock for the same reason.)
# Phase-78: + AVX/AVX2/FMA/BMI (houdini emits AVX for some games -> SIGILL
# without it); needs the WHPX CPUID 0xD fix in qemu/apply_to_tree.py.
# + AES/PCLMULQDQ/SHA/RDRAND/RDSEED/ADX/LZCNT: houdini translates ARM crypto instructions with
# them and logs "Expected CPU feature >> AES << is not supported" without; Brawl Stars then
# dies with 0xdead0000 at start. Every x86-64 CPU WHPX/KVM runs on has them (a host without
# one only gets a QEMU warning and the flag dropped).
def guest_mac(name: str) -> str:
    """A stable per-instance MAC with VirtualBox's prefix, as a BlueStacks guest has (08:00:27).
    QEMU's default 52:54:00:12:34:56 is the Android emulator's well-known MAC, which games'
    emulator checks look for."""
    h = hashlib.sha256(("openstacks-mac:" + name).encode("utf-8")).digest()
    return "08:00:27:" + ":".join(f"{b:02x}" for b in h[:3])


def host_cpu_name() -> str:
    """The host CPU's marketing name, given to the guest instead of "QEMU Virtual CPU" (as a
    BlueStacks guest sees it under Hyper-V)."""
    try:
        if sys.platform == "win32":
            import winreg
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                                r"HARDWARE\DESCRIPTION\System\CentralProcessor\0") as k:
                return str(winreg.QueryValueEx(k, "ProcessorNameString")[0]).strip()
        with open("/proc/cpuinfo", encoding="utf-8", errors="replace") as f:
            for line in f:
                if line.startswith("model name"):
                    return line.split(":", 1)[1].strip()
    except OSError:
        pass
    return ""


# -cpu host (instance setting cpu_model=host, NOTES 10aj.4): everything the host CPU has (AVX-512,
# VAES, ...). The same clock flags as the compatible model; the 0xD fix in apply_to_tree.py is needed.
HOST_CPU = "host,+invtsc,vmware-cpuid-freq=on"
QEMU_CPU = ("qemu64,+ssse3,+sse4.1,+sse4.2,+popcnt,+invtsc,vmware-cpuid-freq=on,+xsave,+avx,"
            "+avx2,+fma,+f16c,+bmi1,+bmi2,+movbe,+aes,+pclmulqdq,+sha-ni,+rdrand,+rdseed,+adx,"
            "+abm")

def controls_port(inst: Instance) -> int:
    """Port of the game-controls channel (bstvmsg "input" chardev, controls/channel.py):
    the monitor port + 2000, so every instance's differs without a new config key."""
    return int(inst.monitor_port) + 2000


def camera_port(inst: Instance) -> int:
    """Port of the camera channel (bstcamera "chardev", camera.py): the monitor port + 3000."""
    return int(inst.monitor_port) + 3000


def camera_shm_prefix(inst: Instance) -> str:
    """Start of the frame mapping's name for this instance (NOTES 10ad): a pagefile-backed
    mapping name on Windows, a file in /dev/shm (RAM) elsewhere."""
    if paths.WINDOWS:
        return f"Local\\openstacks-cam-{inst.name}-"
    base = "/dev/shm" if os.path.isdir("/dev/shm") else tempfile.gettempdir()
    return os.path.join(base, f"openstacks-cam-{os.getuid()}-{inst.name}-")


def camera_shm_name(inst: Instance, nonce: str | None = None) -> str:
    """The frame mapping of one launch: prefix + a random nonce, so a front-end still holding
    the previous QEMU's mapping never collides with the new one. QEMU announces it in
    `hello 1 <name>`; the front-end only opens names camera_shm_valid accepts."""
    import secrets
    return camera_shm_prefix(inst) + (nonce or secrets.token_hex(8))


def camera_shm_valid(inst: Instance, name: str) -> bool:
    pre = camera_shm_prefix(inst)
    return name.startswith(pre) and re.fullmatch(r"[0-9a-f]{16}", name[len(pre):]) is not None


def remove_stale_camera_shm(inst: Instance) -> None:
    """Linux: frame files of this instance's earlier QEMUs that were killed (the instance is
    not running when this is called)."""
    if paths.WINDOWS:
        return
    import glob
    for f in glob.glob(glob.escape(camera_shm_prefix(inst)) + "*"):
        try:
            st = os.lstat(f)
            if os.path.isfile(f) and not os.path.islink(f) and st.st_uid == os.getuid():
                os.unlink(f)
        except OSError:
            pass


_CAM_FILE_RE = re.compile(r"openstacks-cam-(\d+)-(.+)-[0-9a-f]{16}")


def _files_open_by_anyone(paths_: set[str]) -> set[str]:
    """Linux: which of these files some process (of this user) has open, from /proc/*/fd.
    A live QEMU holds its frame file open for its whole life."""
    held: set[str] = set()
    try:
        pids = [p for p in os.listdir("/proc") if p.isdigit()]
    except OSError:
        return held
    for p in pids:
        d = f"/proc/{p}/fd"
        try:
            for fd in os.listdir(d):
                try:
                    t = os.readlink(f"{d}/{fd}")
                except OSError:
                    continue
                if t in paths_:
                    held.add(t)
        except OSError:
            continue
    return held


def sweep_stale_camera_shm(is_running) -> list[str]:
    """Linux: remove every `openstacks-cam-<uid>-<instance>-<nonce>` frame file of this user whose
    instance is not running (`is_running(name) -> bool`) and that no process has open. QEMU leaves
    its file behind whenever it is stopped other than through this front-end (killed, `quit` from
    a tool, the guest powering off while no app ran; NOTES 10am.2). Returns the names removed.
    A live instance's file is never touched: running by name or open by a process."""
    if paths.WINDOWS:
        return []
    base = "/dev/shm" if os.path.isdir("/dev/shm") else tempfile.gettempdir()
    cand: dict[str, str] = {}
    try:
        names = os.listdir(base)
    except OSError:
        return []
    for fn in names:
        m = _CAM_FILE_RE.fullmatch(fn)
        if not m or int(m.group(1)) != os.getuid():
            continue
        f = os.path.join(base, fn)
        try:
            st = os.lstat(f)
        except OSError:
            continue
        if stat.S_ISREG(st.st_mode) and st.st_uid == os.getuid():
            cand[f] = m.group(2)
    if not cand:
        return []
    held = _files_open_by_anyone(set(cand))
    removed = []
    for f, inst in cand.items():
        try:
            if f in held or is_running(inst):
                continue
            os.unlink(f)
            removed.append(os.path.basename(f))
        except OSError:
            pass
    return removed


def disk_format(path: Path) -> str:
    return {".qcow2": "qcow2", ".vhdx": "vhdx", ".vhd": "vpc",
            ".vdi": "vdi"}.get(path.suffix.lower(), "raw")


def resolve_data_disk(inst: Instance, g: GlobalSettings, create: bool = True) -> Path | None:
    """The instance's /data disk. data_disk="" -> <instances_dir>/<name>/Data.vhdx,
    created from the assets' Data_template.vhdx (BlueStacks' blank Data_orig.vhdx)
    on first use. Relative names resolve against the assets dir (legacy layout)."""
    if inst.data_disk:
        p = Path(inst.data_disk)
        return p if p.is_absolute() else Path(g.resolved_assets_dir(inst.image) or ".") / p
    p = Path(g.resolved_instances_dir()) / inst.name / "Data.vhdx"
    if create and not p.exists():
        tmpl = Path(g.resolved_assets_dir(inst.image) or ".") / "Data_template.vhdx"
        if tmpl.exists():
            import shutil
            p.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(tmpl, p)
    return p


# PCI slots decide the interrupt sharing (NOTES 10ai.3). QEMU's i440FX wires INTx to the PIRQ
# link (slot - 1 + pin) & 3 (pin A = 0); the guest kernel's ACPI link driver then gives each
# link in use an IRQ (10 or 11 on every image; which link gets which varies per boot and per
# device set, so only "which devices share a link" is controlled here). bstaudio's ISR logs
# "Unknown cmd = 0" for every interrupt that is not its own, so it sits alone on link D (slot
# 0x0c) and every other INTx device on link A (slots 5, 9, 0x0d, 0x11, 0x15: slot - 1 = 0 mod 4).
# Two links in use means two IRQs. Unpinned devices would take the first free slot (2: link B).
SLOT_AUDIO = "0x0c"
SLOT_PGAIPC = "0x05"
SLOT_VMSG = "0x09"
SLOT_CAMERA = "0x0d"
SLOT_NET = "0x11"
SLOT_VMMDEV = "0x15"
SLOT_HVMEM = "0x04"            # no INTx

DEFAULT_BST_DEVICES = ("bstvmsg", "bstpgaipc", "bstaudio", "hvmem", "vbox-vmmdev")

# Kernel args the pristine BlueStacks initramfs needs (per FINDINGS.md:
# nokaslr REQUIRED; no ahci on pc; earlyprintk is the only console). Exact
# token order of the proven boot cmds:
BASE_KERNEL_APPEND = (
    "earlyprintk=serial,keep idle=nomwait vmalloc=160M "
    "nosmap nosmep nokaslr console=ttyS0 "
    # Phase-75: bstaudio shares IRQ 10 with bstpgaipc and its ISR printk()s
    # "Unknown cmd = 0" (KERN_ERR) on every graphics IRQ; at loglevel 3 they
    # stay in dmesg instead of the (slow, trapping) serial console.
    "loglevel=3"
)

# -device id names exactly as boot_bst_grbridge.cmd uses them, so the guest's
# bstvmsg/bstpgaipc consumers see the same PCI identities in every boot.
BST_DEVICE_IDS = {
    "bstvmsg": "bstv0",
    "bstpgaipc": "bstpgaipc0",
    "bstaudio": "bstaudio0",
    "hvmem": "hvmem0",
    "vbox-vmmdev": "vmmdev0",
}

# GR_* host env knobs: the patched QEMU's grbridge render path reads these at
# startup (Phase-2/Phase-19 proven combo, pinned for deterministic boots).
GR_ENV = {
    "GR_BRIDGE": "1",
    "GR_SYN_MODE": "1",
    "GR_RENDERER_MODE": "1",
    "GR_HPP": "0",          # dev/NOTES.md 9: HPP only when the handshake asks (sf: "0 0 0")
    "GR_RCVER": "3",
    "GR_PURE": "1",         # Phase-64 faithful HstSocketHost lane
    "PGA_SLOTSHIFT": "1",   # Phase-63: channel c lives at BAR1 slot c+1
}
DEFAULT_INITRD = "initramfs.bin"   # pristine BlueStacks initramfs (tools/prepare_assets.py)


class QemuNotFoundError(RuntimeError):
    pass


@dataclass
class LaunchResult:
    ok: bool
    argv: list[str]
    warnings: list[str]
    error: str = ""


_DEVICE_CACHE: dict[str, dict[str, str]] = {}


def qemu_device_map(qemu_path: str, timeout: float = 30.0) -> dict[str, str]:
    """`qemu -device help` -> {name: help-line}. Cached; {} on failure."""
    if qemu_path in _DEVICE_CACHE:
        return _DEVICE_CACHE[qemu_path]
    try:
        proc = subprocess.run([qemu_path, "-device", "help"], capture_output=True,
                              text=True, errors="replace", timeout=timeout,
                              creationflags=NO_WINDOW)
        out = (proc.stdout or "") + "\n" + (proc.stderr or "")
    except (OSError, subprocess.TimeoutExpired):
        _DEVICE_CACHE[qemu_path] = {}
        return {}
    found: dict[str, str] = {}
    for m in re.finditer(r'name "([^"]+)"[^\n]*', out, re.IGNORECASE):
        found[m.group(1)] = m.group(0).strip()
    _DEVICE_CACHE[qemu_path] = found
    return found


MIC_DEV = "/machine/peripheral/bstaudio0"
CAM_DEV = "/machine/peripheral/bstcam0"

# Shared folder (vmmdev VBoxSharedFolders service, NOTES 10ab): one share, under the name
# BlueStacks uses, so the image's own mountsf mounts it at /mnt/windows/BstSharedFolder.
SHARE_NAME = "BstSharedFolder"
GUEST_SHARE_PATH = "/mnt/windows/" + SHARE_NAME


def shared_folder_valid(p: str) -> bool:
    """An absolute path with a root: "D:\\" or "/media/x", not a bare "D:" (which means
    the current folder of drive D) or a relative path."""
    pp = Path(p)
    return bool(p) and pp.is_absolute() and bool(pp.root)


def shared_folder_for(inst: Instance) -> str | None:
    """The host folder to attach for this instance: the setting, if it is a valid absolute
    path to an existing directory right now (a removable drive may be unplugged)."""
    p = (getattr(inst, "shared_folder", "") or "").strip()
    if not shared_folder_valid(p):
        return None
    try:
        return os.path.normpath(p) if Path(p).is_dir() else None
    except OSError:
        return None


def qemu_opt_escape(value: str) -> str:
    """A value inside a QEMU -device option list: commas are doubled."""
    return value.replace(",", ",,")


_DEVICE_PROPS: dict[tuple[str, str], str] = {}


def qemu_device_props(qemu_path: str, dev: str, timeout: float = 30.0) -> str:
    """`qemu -device <dev>,help` output; "" on failure. Only answers are cached: a
    failure or timeout (busy disk, antivirus scan) is retried next time."""
    key = (qemu_path, dev)
    if key in _DEVICE_PROPS:
        return _DEVICE_PROPS[key]
    try:
        proc = subprocess.run([qemu_path, "-device", f"{dev},help"], capture_output=True,
                              text=True, errors="replace", timeout=timeout,
                              creationflags=NO_WINDOW)
        out = (proc.stdout or "") + (proc.stderr or "")
    except (OSError, subprocess.TimeoutExpired):
        return ""
    if proc.returncode != 0 or not out.strip():
        return ""        # an error text is not an answer ("no tokenfile" etc., NOTES 10af.11)
    _DEVICE_PROPS[key] = out
    return out


_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def _hmp_clean(out: str) -> str:
    return _ANSI.sub("", out)


def hmp_value(out: str):
    """Value printed by an HMP command such as qom-get. The reply is wrapped in the monitor's
    line-editor echo (escape codes, and the prompt redrawn once per typed character on a
    connection's later commands); the value is the last non-empty line before the final
    prompt. True/False for booleans, an int for numbers, else the string; None if absent."""
    clean = _hmp_clean(out).replace("\r", "")
    body = clean.rstrip()
    while body.endswith("(qemu)"):        # the banner's prompt can stack up with the reply's
        body = body[:-len("(qemu)")].rstrip()
    lines = [l.strip() for l in body.split("\n") if l.strip()]
    if not lines:
        return None
    v = lines[-1]
    if v in ("true", "false"):
        return v == "true"
    try:
        return int(v)
    except ValueError:
        return None if ("qom-" in v or "(qemu)" in v) else v


# Shutdown (NOTES 10af.1): QEMU exits ~0.3 s after `quit`; past this it is killed.
SHUTDOWN_EXIT_WAIT = 5.0
SYNC_REACH_TIMEOUT = 4.0     # adb connect + get-state: an unreachable guest is skipped fast
SYNC_FLUSH_TIMEOUT = 20.0    # `shell sync` of a reachable guest (its flush must finish)
QUIT_TRIES = 3               # `quit` attempts, 1 s apart, before waiting for the exit
# worst case of one shutdown(): reach + flush, the monitor lock, the quit tries, the exit
# wait, the kill (the manager's exit joins its parallel shutdowns for this long)
SHUTDOWN_ALL_WAIT = (SYNC_REACH_TIMEOUT + SYNC_FLUSH_TIMEOUT + 6.0 + QUIT_TRIES * 3.0
                     + SHUTDOWN_EXIT_WAIT + 3.0)


def hmp_many(port: int, commands: list[str], timeout: float = 3.0) -> list[str]:
    """Run HMP commands on a telnet monitor, each after QEMU's prompt. A command sent before
    the banner's prompt can be lost: QemuInstance.stop() used to send `quit` right after
    the telnet negotiation and close, QEMU never ran it and every in-app "Shut down" fell
    through to the kill after the full timeout (NOTES 10af.1). `quit` ends with the
    connection closing instead of a prompt."""
    res = []
    with socket.create_connection(("127.0.0.1", port), timeout=timeout) as s:
        s.settimeout(timeout)
        buf = b""
        while b"(qemu)" not in buf:          # banner + first prompt
            chunk = s.recv(4096)
            if not chunk:
                break
            buf += chunk
        for command in commands:
            s.sendall(command.encode() + b"\r\n")
            out = b""
            try:
                # the prompt is redrawn while the command is echoed: wait for the one
                # that follows the whole command (and its reply)
                while True:
                    txt = _hmp_clean(out.decode(errors="replace"))
                    if command in txt and txt.rstrip().endswith("(qemu)"):
                        break
                    chunk = s.recv(4096)
                    if not chunk:
                        break
                    out += chunk
            except (socket.timeout, ConnectionError):
                pass
            res.append(out.decode(errors="replace"))
    return res


def guest_net_blocked(inst: Instance, g: GlobalSettings) -> bool:
    """Android gets no internet: the instance's own switch or the global one (10aq)."""
    return bool(getattr(inst, "block_net", False) or getattr(g, "block_guest_net", False))


class QemuEngine:
    """Builds argv and owns the running QemuInstance objects."""

    def __init__(self, logs_dir: str | Path | None = None):
        self._mic: dict[tuple[str, str], dict] = {}     # (instance, property key) -> setter state
        self._mon_locks: dict[str, threading.Lock] = {}  # one monitor client per instance
        self._audio_drv: dict[str, str] = {}      # instance name -> audiodev driver it started with
        self._mic_lock = threading.Lock()
        self.logs_dir = Path(logs_dir) if logs_dir else LOGS_DIR
        self.instances: dict[str, "QemuInstance"] = {}
        self.adb_path: str | None = None  # for the shutdown sync; None = adb.find_adb()
        self.display_bg: str = ""         # rrggbb of the display's letterbox bars (the theme; "" = black)
        self.stopping: set[str] = set()   # names being shut down (manager: STOPPING)
        self.status = None   # optional callable(str): progress text for the front-end's status bar

    # -- argv ----------------------------------------------------------------
    def build_argv(self, inst: Instance, g: GlobalSettings) -> tuple[list[str], list[str]]:
        """Return (argv, warnings); raises QemuNotFoundError if no qemu binary."""
        warnings: list[str] = []
        qemu = g.resolved_qemu_path()
        if not qemu or not Path(qemu).exists():
            raise QemuNotFoundError(
                f"{paths.QEMU_EXE.name} not found; set global 'qemu_path' in "
                "instances.conf" + (" (patched build needs C:\\msys64\\ucrt64\\bin on PATH)."
                                    if paths.WINDOWS else " or run qemu/build.sh.")
            )
        assets = Path(g.resolved_assets_dir(inst.image) or ".")
        kernel = assets / inst.kernel
        initrd = assets / (inst.initrd or DEFAULT_INITRD)
        root = assets / inst.effective_root_disk()
        try:
            data = resolve_data_disk(inst, g, create=True)
        except OSError as e:
            warnings.append(f"data disk not created: {e}")
            data = None
        for p, what in ((kernel, "kernel.bin"),
                        (initrd, inst.initrd or DEFAULT_INITRD)):
            if not p.exists():
                warnings.append(f"missing {what} at {p}")
        if not root.exists():
            warnings.append(f"missing root disk {root}")
        if data is None or not data.exists():
            warnings.append(f"missing data disk {data} (run tools/prepare_assets.py)")
        if initrd.name == "initramfs_full.bin":
            warnings.append(
                "initramfs_full.bin carries the Phase-50/51 patched bstpgaipc.ko "
                "(32-bit apps panic the kernel); use the pristine initramfs.bin")

        argv: list[str] = [qemu]
        argv += ["-name", f"openstacks-{inst.name}"]
        # patched build needs its pc-bios dir on -L; derive next to the exe
        bios = g.qemu_bios_dir or str(Path(qemu).parent / "pc-bios")
        if Path(bios).exists():
            argv += ["-L", bios]

        accel = g.acceleration or DEFAULT_ACCEL
        if accel in ("whpx", "kvm"):     # a config from the other OS: its hypervisor
            accel = DEFAULT_ACCEL
        if accel == "whpx":
            accel = "whpx,hyperv=off"   # Phase-76: VMware leaf + TSC freq
        argv += ["-machine", "pc", "-accel", accel]
        # Phase-73: QEMU's default qemu64 model has no SSSE3/SSE4/POPCNT/AVX;
        # libhoudini (ARM translation) and games abort without them.
        cpu = os.environ.get("OST_CPU") or (HOST_CPU if inst.cpu_model == "host" else QEMU_CPU)
        name = host_cpu_name()
        if name and "model-id=" not in cpu:
            cpu += ",model-id=" + name.replace(",", ",,")
        argv += ["-cpu", cpu]
        # what a BlueStacks guest sees (its VirtualBox engine) instead of QEMU/SeaBIOS
        argv += ["-smbios", "type=0,vendor=innotek GmbH,version=VirtualBox",
                 "-smbios", "type=1,manufacturer=innotek GmbH,product=VirtualBox,version=1.2",
                 "-smbios", "type=2,manufacturer=Oracle Corporation,product=VirtualBox,version=1.2"]
        argv += ["-m", str(inst.ram_mb), "-smp", str(inst.cpus)]
        argv += ["-kernel", str(kernel), "-initrd", str(initrd)]
        argv += ["-append", self.build_append(inst)]

        # IDE disks like the proven boot shell (Nougat: see images.disk_args).
        # snapshot=on: the root image stays pristine (guest writes go to a temporary
        # overlay); user data lives on the data disk.
        if root.exists():
            from .images import disk_args
            has_data = data is not None and data.exists()
            argv += disk_args(str(root), str(data) if has_data else None,
                              disk_format(data) if has_data else "vhdx")

        # the network card sits at a pinned PCI slot (SLOT_NET): see the SLOT_* comment, NOTES 10ai.3
        # restrict=on: the guest keeps its own 10.0.2.x network and the host-forwarded adb port, but
        # cannot reach the host or the internet (inst.block_net / global block_guest_net, 10aq)
        restrict = ",restrict=on" if guest_net_blocked(inst, g) else ""
        argv += ["-netdev", f"user,id=ostnet0{restrict},hostfwd=tcp:127.0.0.1:{inst.adb_port}-10.0.2.15:5555",
                 "-device", f"virtio-net-pci,netdev=ostnet0,mac={guest_mac(inst.name)},"
                            f"addr={SLOT_NET}"]

        # bst* paravirt devices, with stock-QEMU fallback. Device options match
        # the proven shapes: bstpgaipc gets gr=on when inst.pgaipc_gr, and
        # hvmem pins ram_size_mib (boot_bst_grbridge.cmd: 512).
        supported = set(qemu_device_map(qemu))
        devices = inst.device_list() or list(DEFAULT_BST_DEVICES)

        # shared folder (NOTES 10ab), decided once: the device options and the
        # bst.shared_folders prop (write_props) must agree
        share = self.share_to_attach(inst, qemu, supported, devices, warnings)
        for dev in devices:
            if supported and dev not in supported:
                warnings.append(
                    f"-device {dev} unsupported by {qemu}; skipped (stock-QEMU "
                    "fallback; lack of bstvmsg will panic the initramfs at module load)."
                )
                continue
            opts = f",id={BST_DEVICE_IDS.get(dev, 'ost-' + dev)}"
            if dev == "bstpgaipc" and inst.pgaipc_gr:
                opts += ",gr=on"
            # Phase-76, corrected in 10ai.3: pin the slots so bstaudio has an IRQ line to
            # itself (see SLOT_* below): its ISR printk()s on every foreign interrupt.
            if dev == "bstpgaipc":
                from .images import pgaipc_opts
                opts += f",addr={SLOT_PGAIPC}" + pgaipc_opts(kernel)
            if dev == "bstaudio":
                opts += f",addr={SLOT_AUDIO}"
            if dev == "vbox-vmmdev":
                opts += f",addr={SLOT_VMMDEV}"
            if dev == "bstvmsg":
                opts += f",addr={SLOT_VMSG}"      # not "first free slot": that is 2 (link B)
            if dev == "hvmem":
                opts += f",ram_size_mib={int(inst.hvmem_mb)},addr={SLOT_HVMEM}"
            if dev == "bstvmsg":
                from .images import uses_mt_touch
                if uses_mt_touch(kernel):
                    opts += ",touch-mt=on"      # Phase-80: bstinput with type 5 (10aj.1)
                # game controls channel (docs/keymapping_plan.md): the player's key
                # mapping engine connects here to inject touches / receive mapped keys
                argv += ["-chardev", f"socket,id=ostin,host=127.0.0.1,"
                                     f"port={controls_port(inst)},server=on,wait=off,nodelay=on"]
                opts += ",input=ostin" + self._tokenfile_opt(inst, qemu, "bstvmsg", warnings)
                # HD-Player-style bst.* host props (oem/version/abi_list/adb gate,
                # graphics, locale...) from bluestacks.conf (dev/NOTES.md 10h/10i)
                try:
                    pf = self.write_props(inst, share)
                    opts += ",propsfile=" + str(pf).replace(",", ",,")
                except OSError as e:
                    warnings.append(f"bst props not written ({e}); using built-ins")
            if dev == "bstaudio":
                # Phase-69: real playback through the host's DirectSound / PulseAudio
                # (PipeWire desktops serve the latter through pipewire-pulse). QEMU
                # refuses to start when its PulseAudio server is unreachable: none then.
                drv = probe_audio_driver()           # per launch: a PulseAudio server can come and go
                self._audio_drv[inst.name] = drv     # what this instance was started with
                if drv == "none":
                    warnings.append("no PulseAudio server found: the instance has no sound")
                # capture (NOTES 10aa): the audiodev's input side is on by default for
                # dsound and pa; the device opens it only while the guest records and
                # only when the per-instance microphone setting is on (mic=on|off, also
                # switchable at run time via qom-set)
                argv += ["-audiodev", drv + ",id=snd0"]
                opts += ",audiodev=snd0"
                # (backend none = no sound server: nothing to record from, mic stays off so
                # the indicator never claims the host microphone is in use)
                opts += ",mic=on" if self.mic_effective(inst) else ",mic=off"
            if dev == "vbox-vmmdev" and share:
                opts += (f",sf0-name={SHARE_NAME},sf0-path={qemu_opt_escape(share)}"
                         f",sf0-ro={'on' if inst.shared_folder_ro else 'off'}")
            argv += ["-device", f"{dev}{opts}"]

        # camera (NOTES 10ad): bstcamera is not part of the `devices` list (older configs list
        # their devices explicitly); it is attached whenever the build has it, whatever the
        # setting, and the setting gates the host camera at run time (`camera` property).
        # Slot 0x0d: link A with bstpgaipc, never bstaudio's link D.
        if "bstcamera" in supported:
            from .images import kernel_is_64bit
            argv += ["-chardev", f"socket,id=ostcam,host=127.0.0.1,port={camera_port(inst)},"
                                 "server=on,wait=off,nodelay=on"]
            argv += ["-device", f"bstcamera,id=bstcam0,addr={SLOT_CAMERA},chardev=ostcam"
                                + self._tokenfile_opt(inst, qemu, "bstcamera", warnings)
                                + f",shm={qemu_opt_escape(camera_shm_name(inst))}"
                                f",camera={'on' if self.camera_effective(inst) else 'off'}"
                                + ("" if kernel_is_64bit(kernel) else ",bar2-64=off")]

        # Debug-boot behaviour of the proven shells: freeze the console at a
        # panic instead of re-booting, and keep QEMU on screen after death.
        argv += ["-no-reboot", "-no-shutdown", "-display", "none"]
        # Phase-67: bstpgaipc (gr=on) registers the renderer's frames as a QEMU
        # graphic console. With no VGA and no parallel vc it is the default
        # console, so plain -vnc shows Android's real screen.
        if inst.pgaipc_gr and "bstpgaipc" in (inst.device_list() or DEFAULT_BST_DEVICES):
            argv += ["-vga", "none", "-parallel", "none"]
        # QEMU -vnc takes host:DISPLAY (TCP port = 5900 + DISPLAY)
        argv += ["-vnc", f"127.0.0.1:{int(inst.vnc_port) - 5900}"]
        argv += ["-serial", f"file:{self.serial_log_path(inst)}"]
        argv += ["-monitor", f"telnet:127.0.0.1:{inst.monitor_port},server,nowait"]

        if g.fullscreen:
            warnings.append("global fullscreen flag is handled by the player UI, not QEMU")
        if g.priority == "high":
            warnings.append("global priority=high not wired yet (needs ProcessPriorityClass)")
        return argv, warnings

    def _tokenfile_opt(self, inst: Instance, qemu: str, dev: str, warnings: list[str]) -> str:
        """`,tokenfile=<path>` for a device whose front-end channel authenticates (NOTES
        10af.4), or "" for a QEMU build without the property (the channel then stays open to
        every local process, as before). Fails closed: only an answer from the build that
        lists the device's properties without `tokenfile` omits it; a probe that failed or
        timed out ("") keeps it (a build without it then refuses to start, visibly)."""
        props = qemu_device_props(qemu, dev)
        if props and "tokenfile" not in props:
            warnings.append(f"this QEMU build's {dev} has no channel authentication "
                            "(tokenfile): any local process can use its channel")
            return ""
        return ",tokenfile=" + qemu_opt_escape(str(self.token_path(inst.name)))

    @staticmethod
    def share_to_attach(inst: Instance, qemu: str, supported: set, devices: list[str],
                        warnings: list[str]) -> str | None:
        """The host folder the vbox-vmmdev device gets, or None (with a warning saying why
        when one is configured)."""
        cfg = (getattr(inst, "shared_folder", "") or "").strip()
        if not cfg:
            return None
        if not shared_folder_valid(cfg):
            warnings.append(f"shared folder {cfg!r} is not a full path (e.g. D:\\ or "
                            "C:\\Users\\me\\Shared): not attached")
            return None
        share = shared_folder_for(inst)
        if share is None:
            warnings.append(f"shared folder {cfg!r} not found (drive unplugged?): "
                            "not attached this time")
            return None
        if "vbox-vmmdev" not in devices or (supported and "vbox-vmmdev" not in supported):
            return None
        if supported and "sf0-path" not in qemu_device_props(qemu, "vbox-vmmdev"):
            warnings.append("this QEMU build has no shared-folder support "
                            "(vbox-vmmdev sf0-path): shared folder not attached")
            return None
        return share

    def write_props(self, inst: Instance, share: str | None = None) -> Path:
        from . import bstprops
        w, h = inst.res_wh()
        ov = {"fb_width": w, "fb_height": h, "dpi": inst.dpi, "cpus": inst.cpus,
              "ram": inst.ram_mb, "status.adb_port": inst.adb_port}
        if inst.android_id:
            ov["android_id"] = inst.android_id
        if inst.bst_version:
            ov["version"] = inst.bst_version      # per-instance opt-in (NOTES 10aj.5)
        if inst.magisk:
            # Magisk root: BlueStacks' own setuid su must not hand out silent root
            ov["enable_root_access"] = "0"
        # the guest's mountsf mounts exactly the shares listed here: only ours, and none
        # when no folder is attached (a value forwarded from bluestacks.conf would make it
        # try Documents/Pictures/InputMapper, which this host does not serve)
        ov["shared_folders"] = SHARE_NAME if share else ""
        path = self.serial_log_path(inst).with_name(f"{inst.name}.bst.props")
        path.parent.mkdir(parents=True, exist_ok=True)
        ov.setdefault("instance", inst.image)
        return bstprops.write_props_file(path, inst.image, ov)

    def build_append(self, inst: Instance) -> str:
        """Kernel cmdline; includes the BST_ANDROID-style property injection hook.

        BST_ANDROID_ID / BST_SERNO ride the cmdline into populate_environment
        of the pristine initramfs (see FINDINGS.md, 'remaining blocker').
        """
        # BlueStacks passes the engine image name (pie64, rvc64, nougat64, ...)
        parts = [BASE_KERNEL_APPEND, f"bstandroid={(inst.image or 'Pie64').lower()}"]
        if inst.android_id:
            parts.append(f"BST_ANDROID_ID={inst.android_id}")
        if inst.serial_number:
            parts.append(f"BST_SERNO={inst.serial_number}")
        if inst.extra_append:
            parts.append(inst.extra_append.strip())
        return " ".join(p for p in parts if p)

    # -- paths ---------------------------------------------------------------
    def serial_log_path(self, inst: Instance) -> Path:
        return self.logs_dir / f"{inst.name}.serial.log"

    def qemu_log_path(self, name: str) -> Path:
        return self.logs_dir / f"{name}.qemu.log"

    def pid_path(self, name: str) -> Path:
        return self.logs_dir / f"{name}.pid"

    def token_path(self, name: str) -> Path:
        """Next to the pidfile: the per-launch secret of the controls and camera channels
        (NOTES 10af.4). Owner-only; kept while QEMU runs so a restarted front-end can adopt
        it."""
        return self.logs_dir / f"{name}.token"

    def channel_token(self, name: str) -> str | None:
        """The running QEMU's channel token, None when there is none (a QEMU started by an
        older front-end: its channels take no `auth` line)."""
        try:
            tok = self.token_path(name).read_text(encoding="ascii").strip()
        except (OSError, UnicodeDecodeError):
            return None
        return tok if re.fullmatch(r"[0-9a-f]{32,64}", tok) else None

    def _write_token(self, name: str) -> None:
        write_private(self.token_path(name), secrets.token_hex(16) + "\n")

    def _remove_token(self, name: str) -> None:
        try:
            self.token_path(name).unlink()
        except OSError:
            pass

    def audio_path(self, name: str) -> Path:
        """Next to the pidfile: the -audiodev driver the running QEMU was launched with."""
        return self.logs_dir / f"{name}.audiodrv"

    # -- lifecycle -----------------------------------------------------------
    def start(self, inst: Instance, g: GlobalSettings) -> LaunchResult:
        notes = self._refresh_patches(inst, g)
        argv, warnings = self.build_argv(inst, g)
        warnings = notes + warnings
        fatal = [w for w in warnings if w.startswith("missing kernel")
                 or w.startswith("missing initramfs")]
        if fatal:
            return LaunchResult(False, argv, warnings,
                                "kernel/initramfs missing - fix assets_dir in instances.conf")
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        warnings = self.reap_stranded(inst.name) + warnings
        # an instance that is already up (e.g. started by another tool) holds
        # its ports; QEMU would exit at once with "address in use"
        busy = [f"{what} {port}" for what, port in
                (("monitor", inst.monitor_port), ("adb", inst.adb_port),
                 ("vnc", inst.vnc_port), ("game controls", controls_port(inst)),
                 ("camera", camera_port(inst)))
                if _port_in_use(int(port))]
        if busy:
            return LaunchResult(False, argv, warnings,
                                f"{inst.name} looks already running: port(s) in use "
                                f"({', '.join(busy)}). Stop the other QEMU first.")
        remove_stale_camera_shm(inst)
        sweep_stale_camera_shm(self.is_running)        # other instances' leftovers too
        if any(",tokenfile=" in a for a in argv):
            try:
                self._write_token(inst.name)        # new per launch (NOTES 10af.4)
            except OSError as e:
                return LaunchResult(False, argv, warnings,
                                    f"cannot write the channel token file: {e}")
        env = os.environ.copy()
        # Phase-80: the root disk is snapshot=on; QEMU's overlay ("vl.XXXXXX", can grow to
        # GBs) lives in TEMP and is left behind when QEMU is killed. Keep it per instance
        # (on the project drive) and drop stale ones - this instance is not running.
        qtmp = Path(g.resolved_instances_dir()) / inst.name / "tmp"
        qtmp.mkdir(parents=True, exist_ok=True)
        for f in qtmp.glob("vl.*"):
            try:
                f.unlink()
            except OSError:
                pass
        env["TMP"] = env["TEMP"] = env["TMPDIR"] = str(qtmp)
        if paths.WINDOWS and ("qemu_bst" in argv[0] or Path(argv[0]).parent.name == "build"):
            env["PATH"] = MSYS2_BIN + os.pathsep + env.get("PATH", "")
            env.setdefault("QEMU_AUDIO_DRV", "none")
        # GR_* knobs: the grbridge render path reads env at QEMU startup; the
        # proven boot cmds pin them so the boot is deterministic regardless of
        # the launching shell. Active only when bstpgaipc gr=on is in play.
        if inst.pgaipc_gr and "bstpgaipc" in inst.device_list():
            env.update(GR_ENV)
            # Phase-75: native = the player embeds the renderer window (GPU
            # present); the 30 fps pixel readback only feeds the VNC console.
            env["GR_READBACK"] = "0" if inst.display == "native" else "1"
            if len(self.display_bg) == 6:
                env["GR_BG"] = self.display_bg
            # Phase-77: the renderer framebuffer = the instance resolution
            fbw, fbh = inst.res_wh()
            env["GR_FB_W"], env["GR_FB_H"] = str(fbw), str(fbh)
            # GPU renderer: BlueStacks' libOpenglRender.dll or the open one (gfxstream)
            if getattr(inst, "renderer", "gfxstream") == "gfxstream":
                env["OST_RENDERER"] = "gfxstream"
            else:
                env.pop("OST_RENDERER", None)
        try:
            logf = open(self.qemu_log_path(inst.name), "ab")
        except OSError as e:
            return LaunchResult(False, argv, warnings, f"cannot open qemu log: {e}")
        with logf:
            logf.write(f"\n=== openstacks starting {inst.name} "
                       f"@ {time.strftime('%F %T')} ===\n".encode())
            # cwd = QEMU's own dir so -L bios names and relative DLLs resolve
            cwd = str(Path(argv[0]).parent)
            try:
                proc = subprocess.Popen(
                    argv, stdout=logf, stderr=subprocess.STDOUT, cwd=cwd,
                    env=env,
                    creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                    | NO_WINDOW,          # windowed .exe: no console window for QEMU
                    start_new_session=not paths.WINDOWS)   # a terminal's ^C is not QEMU's
            except OSError as e:
                return LaunchResult(False, argv, warnings, f"failed to spawn QEMU: {e}")
            for w in warnings:
                try:
                    logf.write(f"[openstacks] {w}\n".encode())
                except OSError:
                    pass
        # QEMU rejects bad options / busy resources within a moment: report it
        try:
            proc.wait(timeout=1.5)
            tail = self.qemu_log_path(inst.name).read_text(
                encoding="utf-8", errors="replace").splitlines()[-3:]
            return LaunchResult(False, argv, warnings,
                                f"QEMU exited at startup (code {proc.returncode}): "
                                + " | ".join(tail))
        except subprocess.TimeoutExpired:
            pass
        inst_obj = QemuInstance(inst.name, proc, argv, self)
        self.instances[inst.name] = inst_obj
        try:
            self.pid_path(inst.name).write_text(str(proc.pid), encoding="ascii")
            # how this QEMU was started, for a front-end that adopts it later (NOTES 10aa)
            self.audio_path(inst.name).write_text(
                self._audio_drv.get(inst.name, ""), encoding="ascii")
        except OSError:
            pass
        return LaunchResult(True, argv, warnings)

    def _refresh_patches(self, inst: Instance, g: GlobalSettings) -> list[str]:
        """Re-patch the image's boot ramdisk when this OpenStacks patches it differently from
        the version that installed it (images.ensure_patched). Fails soft: e.g. another
        instance of the same image keeps initramfs.bin open on Windows."""
        if not inst.image:
            return []
        asset_dir = Path(g.resolved_assets_dir(inst.image))
        if asset_dir.name != inst.image:
            return []
        notes = []
        try:
            from . import hotfix, images
            notes = hotfix.refresh_if_due(inst.image, g, self.status)   # daily, off by setting
            done = images.ensure_patched(inst.image, out_root=asset_dir.parent)
        except Exception as e:      # noqa: BLE001 - the old ramdisk still boots
            return notes + [f"{inst.image}: could not apply updated image patches ({e})"]
        return notes + ([f"{inst.image}: image patches updated"] if done is not None else [])

    def get(self, name: str) -> "QemuInstance | None":
        return self.instances.get(name)

    def _stop_launched(self, name: str, timeout: float = SHUTDOWN_EXIT_WAIT,
                       force: bool = False) -> bool:
        """`quit` (or with force a kill) on a QEMU this process launched, through its handle.
        No guest sync: internal to shutdown(), which syncs first. Callers use shutdown()
        (NOTES 10af.9; this was the public stop() and lost the guest's last writes)."""
        obj = self.instances.get(name)
        if obj is None:
            return False
        mine = name not in self.stopping       # shutdown() may have marked it already
        self.stopping.add(name)
        try:
            ok = obj.stop(timeout=timeout, force=force)
        finally:
            if mine:
                self.stopping.discard(name)
        if ok:
            self.instances.pop(name, None)
            try:
                self.pid_path(name).unlink()
            except OSError:
                pass
            self._remove_token(name)
            # Linux: QEMU's own unlink of its frame file never runs (gr_render leaves through
            # _exit before QEMU's exit notifiers), so the 7 MB /dev/shm file goes here
            remove_stale_camera_shm(Instance(name=name))
        return ok

    def pid(self, inst: Instance | str) -> int | None:
        """QEMU pid of a running instance (None when stopped)."""
        name = inst.name if isinstance(inst, Instance) else inst
        obj = self.instances.get(name)
        if obj is not None and obj.is_running():
            return obj.proc.pid
        # Not launched by this process (or its handle is gone): every OpenStacks QEMU
        # carries "-name openstacks-<instance>" (procs.py), so ask the processes. The pid
        # file is only trusted when that process carries the same tag.
        pid = self._read_pidfile(name)
        if pid is not None and _pid_alive(pid) and name in procs.tags_of(pid):
            found = [pid]
        else:
            found = procs.instance_pids(name)
        # a stranded QEMU (below) is not adopted; start() reaps it
        found = [p for p in found if not _stranded(p)]
        return found[0] if found else None

    def reap_stranded(self, name: str) -> list[str]:
        """Linux: kill this instance's stranded QEMUs - ones whose executable's file system is
        gone: started from an AppImage that unmounted (/tmp/.mount_*) when its front-end
        exited. Such a QEMU cannot be adopted and cannot keep running: the next code page it
        has not used yet faults in from a dead FUSE mount and it dies with SIGBUS (Fedora,
        0.4.1-dev: seconds after the front-end died, in libost_renderer recreating its display
        window; NOTES 10ad). AppImages since then keep their mount while a QEMU runs (AppRun),
        so this is for older ones.

        Called by start(), an explicit user action, not by the status getters: pid() only
        leaves stranded QEMUs out, and the instance shows as stopped until it is launched
        (the stranded QEMU still holds its ports, so the launch is when it must go).
        SIGKILL, no `quit` over the monitor first: a clean shutdown would run teardown code
        QEMU never ran, from the dead mount, so it most likely SIGBUSes half-way (a core dump
        and the desktop's crash dialog) and ends the same way; the guest data QEMU already
        wrote is in the host page cache either way. Returns notes for the launch log."""
        if paths.WINDOWS:
            return []
        notes = []
        for pid in procs.instance_pids(name):
            if not _stranded(pid):
                continue
            try:
                os.kill(pid, 9)
            except OSError:
                continue
            for _ in range(20):                    # its ports close when it is gone
                if not _pid_alive(pid):
                    break
                time.sleep(0.1)
            notes.append(f"killed QEMU {pid} of {name}: it was started from an AppImage that "
                         "is no longer mounted (its front-end exited) and could not keep running")
        if notes:
            try:
                self.pid_path(name).unlink()
            except OSError:
                pass
            self._remove_token(name)
            remove_stale_camera_shm(Instance(name=name))
        return notes

    def state(self, name: str) -> str:
        """'stopping' | 'running' | 'stopped' (manager list, player status)."""
        if self.pid(name) is None:
            return "stopped"
        return "stopping" if name in self.stopping else "running"

    def monitor(self, inst: Instance, command: str, timeout: float = 3.0) -> str:
        """Run one HMP command on the instance's telnet monitor."""
        return self.monitor_many(inst, [command], timeout)[0]

    def monitor_many(self, inst: Instance, commands: list[str],
                     timeout: float = 3.0) -> list[str]:
        """Run several HMP commands over one monitor connection (QEMU serves one client)."""
        return hmp_many(int(inst.monitor_port), commands, timeout)

    # -- microphone (bstaudio `mic` / `capture-active` / `capture-sessions`, NOTES 10aa) -----
    # One serialized worker per instance: the monitor takes a single client, the latest
    # request wins, and a request made before the monitor listens is retried.
    # The camera's `camera` property (NOTES 10ad) goes through the same worker: one state per
    # (instance, property), one monitor lock per instance shared by all of them.
    def _prop_state(self, name: str, key: str) -> dict:
        with self._mic_lock:
            lock = self._mon_locks.setdefault(name, threading.Lock())
            dev, prop, label = {"mic": (MIC_DEV, "mic", "microphone"),
                                "camera": (CAM_DEV, "camera", "camera")}[key]
            return self._mic.setdefault((name, key), {
                "lock": lock, "want": None, "thread": None, "inst": None, "done": None,
                "dev": dev, "prop": prop, "label": label})

    def _mic_state(self, name: str) -> dict:
        return self._prop_state(name, "mic")

    def audio_driver_for(self, inst: Instance) -> str:
        """The -audiodev driver this instance was launched with: the record written at launch
        (also by another front-end process that started it), else this process's own launch,
        else (an instance from before that record existed) a probe now."""
        try:
            v = self.audio_path(inst.name).read_text(encoding="ascii").strip()
        except OSError:
            v = ""
        return v or self._audio_drv.get(inst.name) or probe_audio_driver()

    def mic_effective(self, inst: Instance) -> bool:
        """What the device's `mic` should be: the setting, unless there is no sound backend
        (audiodev none: nothing to record from; the dot must not claim the host mic is in use)."""
        return bool(getattr(inst, "microphone", False)) and self.audio_driver_for(inst) != "none"

    def set_microphone(self, inst: Instance, on: bool, done=None) -> None:
        """Make the running device's `mic` equal `on` (and the sound backend allows it),
        whatever windows are open. `done(ok, message)` is called from the worker."""
        on = bool(on) and self.audio_driver_for(inst) != "none"
        self._set_prop(self._mic_state(inst.name), inst, on, done)

    def _set_prop(self, st: dict, inst: Instance, on: bool, done=None) -> None:
        with self._mic_lock:
            st["want"], st["inst"], st["done"] = on, inst, done
            if st["thread"] is not None:
                return                               # the worker picks the new request up
            t = threading.Thread(target=self._mic_worker, args=(st,), daemon=True)
            st["thread"] = t                         # registered first: the worker checks it
            try:
                t.start()
            except Exception:
                st["thread"] = None                  # a failed start must not wedge the mic
                raise

    def _mic_worker(self, st: dict) -> None:
        try:
            self._mic_loop(st)
        finally:
            with self._mic_lock:                     # never leave a dead worker registered
                if st["thread"] is threading.current_thread():
                    st["thread"] = None
                    if st["want"] is not None:       # died (unexpected exception) with a request
                        t = threading.Thread(target=self._mic_worker, args=(st,),
                                             daemon=True)      # still queued: hand it on
                        st["thread"] = t
                        try:
                            t.start()
                        except Exception:
                            st["thread"] = None

    def _mic_loop(self, st: dict) -> None:
        err = ""
        while True:
            with self._mic_lock:
                want, inst, done = st["want"], st["inst"], st["done"]
                st["want"] = None
                if want is None:
                    st["thread"] = None              # decided under the lock: a request made
                    return                           # after this starts a new worker
            ok = False
            for attempt in range(8):                 # the monitor may not listen yet
                if not self.is_running(inst):
                    ok, err = True, "not running"    # started later with the right mic= option
                    break
                try:
                    with st["lock"]:
                        o = self.monitor_many(inst, [
                            f"qom-set {st['dev']} {st['prop']} {'on' if want else 'off'}",
                            f"qom-get {st['dev']} {st['prop']}"], timeout=5.0)
                    if hmp_value(o[1]) is want:
                        ok, err = True, ""
                        break
                    err = "the device did not take the setting"
                    if "not found" in o[1]:          # a QEMU build without the device:
                        # "off" is what it does anyway, only "on" is worth a message
                        ok, err = (not want), "this QEMU build has no such device"
                        break
                except Exception as e:               # OSError: monitor not up / busy; others: log it
                    err = f"monitor: {e!r}"
                with self._mic_lock:
                    if st["want"] is not None:       # superseded: do the newer request
                        break
                time.sleep(1.0)
            with self._mic_lock:
                newer = st["want"] is not None
            if not newer and done is not None:
                try:
                    done(ok, "" if ok else f"{st['label']} setting not applied ({err})")
                except Exception:
                    pass

    def _mic_set_pending(self, st: dict) -> bool:
        with self._mic_lock:
            return st["thread"] is not None or st["want"] is not None

    def poll_microphone(self, inst: Instance) -> dict | None:
        """{'mic', 'active', 'sessions'} from the device, or None if unreachable."""
        st = self._mic_state(inst.name)
        if self._mic_set_pending(st) or not st["lock"].acquire(blocking=False):
            return None                              # a set is queued or in flight
        try:
            o = self.monitor_many(inst, [f"qom-get {MIC_DEV} mic",
                                         f"qom-get {MIC_DEV} capture-active",
                                         f"qom-get {MIC_DEV} capture-sessions"], timeout=2.0)
        except OSError:
            return None
        finally:
            st["lock"].release()
        if self._mic_set_pending(st):
            return None                              # a set arrived while we read: stale
        mic, act, ses = (hmp_value(x) for x in o)
        if not isinstance(mic, bool) or not isinstance(act, bool):
            return None
        return {"mic": mic, "active": act, "sessions": ses if isinstance(ses, int) else 0}

    # -- camera (bstcamera `camera` / `streaming` / `stream-sessions`, NOTES 10ad) -----------
    @staticmethod
    def camera_effective(inst: Instance) -> bool:
        return bool(getattr(inst, "camera", False))

    def set_camera(self, inst: Instance, on: bool, done=None) -> None:
        """Make the running bstcamera's `camera` equal `on` (qom-set, no restart)."""
        self._set_prop(self._prop_state(inst.name, "camera"), inst, bool(on), done)

    def poll_camera(self, inst: Instance) -> dict | None:
        """{'camera', 'active', 'sessions'} from bstcamera, or None (unreachable, no device,
        or a set request pending)."""
        st = self._prop_state(inst.name, "camera")
        if self._mic_set_pending(st) or not st["lock"].acquire(blocking=False):
            return None
        try:
            o = self.monitor_many(inst, [f"qom-get {CAM_DEV} camera",
                                         f"qom-get {CAM_DEV} streaming",
                                         f"qom-get {CAM_DEV} stream-sessions"], timeout=2.0)
        except OSError:
            return None
        finally:
            st["lock"].release()
        if self._mic_set_pending(st):
            return None
        cam, act, ses = (hmp_value(x) for x in o)
        if not isinstance(cam, bool) or not isinstance(act, bool):
            return None
        return {"camera": cam, "active": act, "sessions": ses if isinstance(ses, int) else 0}

    def send_key(self, inst: Instance, qcode: str) -> None:
        """Press+release one key on the guest PS/2 keyboard (instant, no adb).
        Android Generic.kl: ac_back (158) BACK, ac_home (172) HOME,
        audionext (163) APP_SWITCH."""
        self.monitor(inst, f"sendkey {qcode}")

    def shutdown(self, inst: Instance, timeout: float = SHUTDOWN_EXIT_WAIT) -> bool:
        """Stop an instance whether or not this process launched it (NOTES 10af.1): `sync`
        in the guest over adb (bounded, skipped when adb does not answer), then `quit` on the
        monitor (QEMU flushes and closes its disks), then a kill if QEMU has not exited
        within `timeout` seconds. QEMU launched here is stopped via its handle; otherwise the
        pid file's process (verified to be qemu-system-x86_64)."""
        self.stopping.add(inst.name)
        try:
            t0 = time.monotonic()
            synced = self._sync_guest(inst)         # "done" | "unreachable" | ... | None
            t1 = time.monotonic()
            ok = self._shutdown(inst, timeout)
            t2 = time.monotonic()
        finally:
            self.stopping.discard(inst.name)
        if synced is not None:
            # appended only now: lines written while QEMU runs are overwritten by its own
            # output (its inherited handle writes at its own offset, not at the end)
            self._log(inst.name, f"shutdown: guest sync {synced} "
                                 f"in {t1 - t0:.2f}s, QEMU "
                                 + (f"gone {t2 - t1:.2f}s after quit" if t2 - t1 < timeout
                                    else f"killed after {timeout:.0f}s"))
        # leftovers: any other QEMU still tagged with this instance (crashed players,
        # double launches) would hold its ports and disks
        for extra in procs.instance_pids(inst.name):
            try:
                os.kill(extra, 9)
            except OSError:
                pass
        return ok

    def _mon_lock(self, name: str) -> threading.Lock:
        with self._mic_lock:
            return self._mon_locks.setdefault(name, threading.Lock())

    def _send_quit(self, name: str, port: int, alive) -> None:
        """`quit` on the monitor, which serves one client at a time: hold the per-instance
        monitor lock (the microphone/camera setters and pollers take it), so their connection
        cannot be the reason `quit` never arrives, and try again (QUIT_TRIES, 1 s apart)
        while QEMU is still there (NOTES 10af.9)."""
        lock = self._mon_lock(name)
        got = lock.acquire(timeout=6.0)           # a setter holds it for one 5 s exchange at most
        try:
            for _ in range(QUIT_TRIES):
                try:
                    hmp_many(port, ["quit"], timeout=2.0)
                except OSError:
                    pass
                for _ in range(20):
                    if not alive():
                        return
                    time.sleep(0.05)
        finally:
            if got:
                lock.release()

    def _sync_guest(self, inst: Instance) -> str | None:
        """The guest ignores system_powerdown, and `quit` alone drops whatever the guest has
        not written back yet (a file written a second before `quit` was gone after the next
        boot, with a journal recovery). Flush its page cache first."""
        if self.pid(inst.name) is None:
            return None
        from .adb import Adb
        return Adb(port=int(inst.adb_port), adb_path=self.adb_path).sync_guest(
            SYNC_REACH_TIMEOUT, SYNC_FLUSH_TIMEOUT)

    def _log(self, name: str, line: str) -> None:
        try:
            with open(self.qemu_log_path(name), "ab") as f:
                f.write(f"[openstacks] {line}\n".encode())
        except OSError:
            pass

    def _shutdown(self, inst: Instance, timeout: float) -> bool:
        if inst.name in self.instances:
            return self._stop_launched(inst.name, timeout=timeout)
        pid = self.pid(inst.name)
        if pid is None or not _is_qemu(pid):
            return True
        self._send_quit(inst.name, int(inst.monitor_port), lambda: _pid_alive(pid))
        for _ in range(int(timeout * 20)):
            if not _pid_alive(pid):
                break
            time.sleep(0.05)
        if _pid_alive(pid) and _is_qemu(pid):
            try:
                os.kill(pid, 9)          # TerminateProcess on Windows
            except OSError:
                pass
        try:
            self.pid_path(inst.name).unlink()
        except OSError:
            pass
        if not _pid_alive(pid):
            self._remove_token(inst.name)
            remove_stale_camera_shm(inst)
            return True
        return False

    def is_running(self, inst: Instance | str) -> bool:
        name = inst.name if isinstance(inst, Instance) else inst
        return self.pid(name) is not None

    def _read_pidfile(self, name: str) -> int | None:
        try:
            return int(self.pid_path(name).read_text(encoding="ascii").strip())
        except (OSError, ValueError):
            return None


_STRANDED: set[tuple[int, str]] = set()     # (pid, exe): a gone mount does not come back


def write_private(path: Path, text: str) -> None:
    """Write a small secret file only this user can read, replacing any old one. POSIX: mode
    0600 from the start (O_EXCL after removing the old file, so a file someone else made
    there is never reused). Windows: created with a protected DACL granting only the owner
    and SYSTEM (inheriting the folder's ACL would let other accounts read it when the app
    lives outside the user profile, e.g. D:\\Games\\OpenStacks). The DACL is set at creation
    (CreateFileW's security attributes), so there is no window with a wider ACL."""
    try:
        path.unlink()
    except FileNotFoundError:
        pass
    data = text.encode("ascii")
    if sys.platform != "win32":
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
                     0o600)
        try:
            os.write(fd, data)
        finally:
            os.close(fd)
        return
    import ctypes
    from ctypes import wintypes
    adv = ctypes.WinDLL("advapi32", use_last_error=True)
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)

    class SA(ctypes.Structure):
        _fields_ = [("nLength", wintypes.DWORD), ("lpSecurityDescriptor", ctypes.c_void_p),
                    ("bInheritHandle", wintypes.BOOL)]
    sd = ctypes.c_void_p()
    # P = protected (no inheritance); OW = OWNER RIGHTS, SY = SYSTEM; FA = full access
    if not adv.ConvertStringSecurityDescriptorToSecurityDescriptorW(
            "D:P(A;;FA;;;OW)(A;;FA;;;SY)", 1, ctypes.byref(sd), None):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        sa = SA(ctypes.sizeof(SA), sd, False)
        k32.CreateFileW.restype = wintypes.HANDLE
        h = k32.CreateFileW(str(path), 0x40000000, 0, ctypes.byref(sa), 1, 0x80, None)
        if h == wintypes.HANDLE(-1).value or not h:     # GENERIC_WRITE, CREATE_NEW
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            n = wintypes.DWORD()
            if not k32.WriteFile(h, data, len(data), ctypes.byref(n), None) or n.value != len(data):
                raise ctypes.WinError(ctypes.get_last_error())
        finally:
            k32.CloseHandle(h)
    finally:
        k32.LocalFree(sd)


def _path_exists(path: str, timeout: float = 1.0) -> bool | None:
    """os.path.exists that cannot hang the GUI on a hung FUSE/NFS mount (None: no answer)."""
    out: list[bool] = []
    t = threading.Thread(target=lambda: out.append(os.path.exists(path)), daemon=True)
    t.start()
    t.join(timeout)
    return out[0] if out else None


def _stranded(pid: int) -> bool:
    """Linux: the process's executable lives on a mount that has gone away (the kernel then
    reports the path relative to the detached mount, e.g. /OpenStacks/qemu/qemu-system-x86_64,
    which does not exist), checked in the process's own root (/proc/<pid>/root, its mount
    namespace). A binary that was merely replaced reads "... (deleted)" and is still fully
    backed by its inode: not stranded. No answer in time (a hung mount): not stranded."""
    if sys.platform == "win32":
        return False
    try:
        exe = os.readlink(f"/proc/{pid}/exe")
    except OSError:
        return False
    if exe.endswith(" (deleted)"):
        return False
    if (pid, exe) in _STRANDED:
        return True
    if _path_exists(f"/proc/{pid}/root{exe}") is False:
        _STRANDED.add((pid, exe))
        return True
    return False


def _is_qemu(pid: int) -> bool:
    """True if `pid` is a qemu-system-x86_64 process (guards pid reuse)."""
    if sys.platform != "win32":
        try:
            return "qemu-system" in Path(f"/proc/{pid}/exe").resolve().name
        except OSError:
            return False
    import ctypes
    from ctypes import wintypes
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.restype = wintypes.HANDLE
    h = k32.OpenProcess(0x1000, False, pid)        # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return False
    try:
        buf = ctypes.create_unicode_buffer(1024)
        n = wintypes.DWORD(1024)
        if not k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(n)):
            return False
        return Path(buf.value).name.lower().startswith("qemu-system")
    finally:
        k32.CloseHandle(h)


def probe_audio_driver() -> str:
    """-audiodev backend for a launch: dsound (Windows), pa (a PulseAudio server reachable
    right now, PipeWire included) or none (QEMU refuses an unreachable pa server)."""
    return "dsound" if paths.WINDOWS else "pa" if _pulse_available() else "none"


def _pulse_available() -> bool:
    """A PulseAudio server QEMU can reach ($PULSE_SERVER, or the session's native socket;
    pipewire-pulse provides the same socket)."""
    srv = os.environ.get("PULSE_SERVER", "")
    if srv and not srv.startswith("unix:"):
        return True                                    # tcp: etc., trust it
    rt = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    sock = srv[5:] if srv else str(Path(rt, "pulse", "native"))
    try:                                               # a stale socket file is not enough
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(0.5)
            s.connect(sock)
        return True
    except OSError:
        return False


def _port_in_use(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        if sys.platform != "win32":
            # Linux: without it the bind fails for ~60 s after QEMU exits, while closed
            # ADB connections sit in TIME_WAIT (QEMU's slirp binds with SO_REUSEADDR and
            # would start fine). A port someone listens on still fails. Not on Windows:
            # there SO_REUSEADDR would let the bind steal a listening port.
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind(("127.0.0.1", port))
            return False
        except OSError:
            return True


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform == "win32":
        # NOT os.kill(pid, 0): on Windows signal 0 is CTRL_C_EVENT (sent to the
        # process group) and always raised here, so every QEMU we had not
        # launched ourselves looked dead.
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.restype = wintypes.HANDLE
        h = k32.OpenProcess(0x1000, False, pid)    # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return False
        try:
            code = wintypes.DWORD()
            if not k32.GetExitCodeProcess(h, ctypes.byref(code)):
                return False
            return code.value == 259                  # STILL_ACTIVE
        finally:
            k32.CloseHandle(h)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


# Module-level singleton shared by the manager and the player windows, so
# process launch/stop state lives in exactly one registry.
ENGINE = QemuEngine()


class QemuInstance:
    """A running (or exited) QEMU process for one instance."""

    def __init__(self, name: str, proc: subprocess.Popen, argv: list[str],
                 engine: QemuEngine):
        self.name = name
        self.proc = proc
        self.argv = argv
        self.engine = engine

    # -- polling -------------------------------------------------------------
    def poll(self) -> int | None:
        try:
            return self.proc.poll()
        except OSError:
            return None

    def is_running(self) -> bool:
        return self.poll() is None

    def returncode(self) -> int | None:
        return self.poll()

    def last_log_lines(self, n: int = 40) -> list[str]:
        try:
            text = self.engine.qemu_log_path(self.name).read_text(
                encoding="utf-8", errors="replace")
            return text.splitlines()[-n:]
        except OSError:
            return []

    # -- shutdown ------------------------------------------------------------
    def stop(self, timeout: float = SHUTDOWN_EXIT_WAIT, force: bool = False) -> bool:
        if not self.is_running():
            return True
        if not force:
            port = self.monitor_port
            if port is not None:
                self.engine._send_quit(self.name, port, lambda: self.poll() is None)
            for _ in range(int(timeout * 20)):
                if self.poll() is not None:
                    return True
                time.sleep(0.05)
        try:
            self.proc.terminate()
            self.proc.wait(timeout=max(1.0, timeout))
            return True
        except (OSError, subprocess.TimeoutExpired):
            try:
                self.proc.kill()
                return True
            except OSError:
                return self.poll() is not None

    # -- monitor bridge (telnet) ---------------------------------------------
    @property
    def monitor_port(self) -> int | None:
        for i, tok in enumerate(self.argv):
            if (i > 0 and self.argv[i - 1] == "-monitor"
                    and tok.startswith("telnet:127.0.0.1:")):
                try:
                    return int(tok.split(":")[2].split(",")[0])
                except (ValueError, IndexError):
                    return None
        return None

    def monitor_command(self, command: str, timeout: float = 3.0) -> str:
        """Best-effort monitor command over the telnet port."""
        port = self.monitor_port
        if port is None:
            raise OSError("no monitor port in argv")
        return hmp_many(port, [command], timeout)[0]

    def system_powerdown(self) -> None:
        self.monitor_command("system_powerdown")

    def screendump(self, path: str) -> str:
        """Monitor screendump as an alternative to VNC screenshots (PPM)."""
        return self.monitor_command(f"screendump {path}")


# CLI: python -m openstacks.qemu_engine <instance-name> [start|--argv]
if __name__ == "__main__":  # pragma: no cover
    from .config import Store

    store = Store()
    name = sys.argv[1] if len(sys.argv) > 1 else store.default_name()
    action = sys.argv[2] if len(sys.argv) > 2 else "--argv"
    inst = store.get_instance(name)
    eng = QemuEngine()
    if action == "start":
        res = eng.start(inst, store.global_settings)
        print("started" if res.ok else f"launch failed: {res.error}")
        for w in res.warnings:
            print("warn:", w)
        if res.ok:
            try:
                while eng.is_running(inst):
                    time.sleep(1)
            except KeyboardInterrupt:
                eng.shutdown(inst)
    else:
        argv, warn = eng.build_argv(inst, store.global_settings)
        print(subprocess.list2cmdline(argv))
        for w in warn:
            print("warn:", w, file=sys.stderr)
