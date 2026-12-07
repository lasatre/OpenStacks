"""OpenStacks instance store + global settings.

Mirrors BlueStacks' ``bluestacks.conf`` model of flat
``bst.instance.<Name>.<key>=value`` lines, but keeps each instance in its own
INI *section* so the file stays human-editable:

    [global]
    locale=en-US
    acceleration=tcg
    qemu_path=C:\\...\\qemu_bst\\build\\qemu-system-x86_64.exe
    ...
    default=Pie64

    [Pie64]
    cpus=4
    ram_mb=4096
    resolution=1600x900
    dpi=240
    adb_port=5555
    ...

API surface (used by manager/player/engine):
    Store.load() / Store.save()
    Store.instances() -> list[Instance]
    Store.get_instance(name)
    Store.create(name, ...)
    Store.clone(src_name, new_name)
    Store.delete(name)
    Store.set_default(name)
    Store.global_settings
    Store.bst_conf_text()  -- export as BlueStacks-style bst.instance.<Name>.<key>=value lines

The backend file lives next to the package root: ``<repo>/instances.conf``.
Override via ``OPENSTACKS_CONF`` environment variable or a constructor arg.
"""

from __future__ import annotations

import shutil

import configparser
import os
import re
import secrets
import time
from dataclasses import dataclass, field, fields, replace
from pathlib import Path

from . import __version__, paths, qemucopy

REPO_ROOT = paths.CONF_DIR                           # <repo>/frontend | <data>
PROJECT_ROOT = paths.APP_DIR                         # <repo> | <app>
DEFAULT_IMAGE = "Pie64"                              # BlueStacks engine image (Android 9)

RES_RE = re.compile(r"^(\d{1,5})x(\d{1,5})$")
NAME_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_ .-]{0,63}$")

# --- BlueStacks-style devices we can expose; a subset is OK -------------------
KNOWN_DEVICES = (
    "bstvmsg", "bstpgaipc", "bstaudio", "hvmem", "vbox-vmmdev",
)

DEFAULT_QEMU_CANDIDATES = (
    paths.QEMU_EXE,                    # qemu/build.cmd | build.sh | <app>/qemu
) + ((Path(r"C:\Program Files\qemu\qemu-system-x86_64.exe"),)   # stock fallback
     if paths.WINDOWS else ())

# Prefer the user's platform-tools adb: BlueStacks' HD-Adb (v36) and a newer
# adb server kill each other's server on every call, which shows up as
# "offline"/"device not found" flapping. HD-Adb is only the last resort.
_ADB = f"adb{paths.EXE}"
DEFAULT_ADB_CANDIDATES = tuple(p for p in (
    shutil.which("adb") and Path(shutil.which("adb")),
    paths.WINDOWS and Path(r"C:\Path\platform-tools\adb.exe"),
    paths.WINDOWS and Path(os.environ.get("LOCALAPPDATA", "")) / "Android" / "Sdk"
    / "platform-tools" / "adb.exe",
    not paths.WINDOWS and Path.home() / "Android" / "Sdk" / "platform-tools" / "adb",
    paths.DEPS_DIR / "platform-tools" / _ADB,            # preflight download
    REPO_ROOT / "platform-tools" / _ADB,
    paths.WINDOWS and Path(r"C:\Program Files\BlueStacks_nxt\HD-Adb.exe"),
) if p)

# hardware acceleration: Windows Hypervisor Platform / KVM
DEFAULT_ACCEL = "whpx" if paths.WINDOWS else "kvm"


def _first_existing(paths) -> str:
    for p in paths:
        try:
            if p and Path(str(p)).exists():
                return str(p)
        except OSError:
            continue
    return ""


@dataclass
class GlobalSettings:
    """[global] section. Kept intentionally small."""
    locale: str = "en-US"
    fullscreen: bool = False
    priority: str = "normal"           # normal | high
    acceleration: str = DEFAULT_ACCEL  # whpx | kvm (default: ~15x faster) | tcg
    qemu_path: str = ""
    qemu_bios_dir: str = ""            # -L dir; auto-derived when empty
    assets_dir: str = ""               # kernel.bin / initramfs.bin / Root.vhd ...
    instances_dir: str = ""            # per-instance data disks (default <repo>/instances)
    adb_path: str = ""
    screenshots_dir: str = ""          # default: <repo>/screenshots
    theme: str = "system"              # system | light | dark (Settings > Appearance)
    controls_download: bool = True     # fetch BlueStacks' controls for a game with none
    online_refresh: bool = True        # refresh app-hotfix rules + lib from BlueStacks (NOTES 10aj.2)
    follow_lib_updates: bool = False   # ship a libhpp version that is not on the known list (10aj.6)
    update_check: bool = True          # look for a newer OpenStacks release on GitHub (10aj.3)
    player_layout: str = "simple"      # simple (one window per instance) | complex (tabs); NOTES 10ap.5
    # first-launch setup and the network policy (NOTES 10aq; netpolicy.py)
    setup_done: bool = False           # the first-launch setup was finished (or skipped for an existing user)
    offline: bool = False              # OpenStacks never contacts the internet (overrides the switches below)
    images_download: bool = True       # download Android images from BlueStacks' CDN
    third_party_downloads: bool = True # Lawnchair, Magisk, adb platform-tools (GitHub, Google)
    block_guest_net: bool = False      # Android itself gets no internet (QEMU user net restrict=on)

    def resolved_qemu_path(self, block: bool = True) -> str:
        """block=False: for the GUI thread, never wait for the AppImage's QEMU copy (10ai.4)."""
        if self.qemu_path:
            return self.qemu_path
        found = _first_existing(DEFAULT_QEMU_CANDIDATES)
        if found and Path(found) == paths.QEMU_EXE and qemucopy.active():
            # the AppImage's mount goes away with its runtime: QEMU runs from a copy (10ai.4)
            return str(qemucopy.ensure(paths.QEMU_EXE, __version__, block))
        return found

    def resolved_adb_path(self) -> str:
        if self.adb_path:
            return self.adb_path
        return _first_existing(DEFAULT_ADB_CANDIDATES)

    def resolved_assets_dir(self, image: str = "") -> str:
        """Asset dir of one engine image (assets/<image>/, made by prepare_assets.py or
        the manager's download). A global assets_dir is either a root holding <image>/
        subdirs or (legacy) one image's files directly."""
        image = image or DEFAULT_IMAGE
        if self.assets_dir:
            base = Path(self.assets_dir)
            base = base if base.is_absolute() else base.resolve()
            return str(base / image if (base / image).is_dir() else base)
        return str(paths.ASSETS_DIR / image)

    def resolved_instances_dir(self) -> str:
        return self.instances_dir or str(paths.INSTANCES_DIR)

    def resolved_screenshots_dir(self) -> str:
        return self.screenshots_dir or str(paths.SCREENSHOTS_DIR)


@dataclass
class Instance:
    """One [section] of instances.conf. Field names == on-disk keys."""
    name: str = ""
    cpus: int = 4
    ram_mb: int = 4096
    resolution: str = "1600x900"
    dpi: int = 240
    adb_port: int = 5555
    vnc_port: int = 5901
    monitor_port: int = 4446
    android_id: str = ""               # BST_ANDROID_ID injected via -append
    serial_number: str = ""
    kernel: str = "kernel.bin"
    initrd: str = "initramfs.bin"      # pristine BlueStacks initramfs (prepare_assets.py)
    root_disk: str = "Root.vhd"        # legacy key, still honored
    root_image: str = ""               # optional override: Root.vhd | Root_patched.vhd
    data_disk: str = ""                # "" = <instances_dir>/<name>/Data.vhdx (auto-created)
    devices: str = "bstvmsg,bstpgaipc,bstaudio,hvmem,vbox-vmmdev"
    pgaipc_gr: bool = True             # bstpgaipc gr=on (the proven grbridge knob)
    hvmem_mb: int = 512                # hvmem ram_size_mib= (proven shape uses 512)
    extra_append: str = ""             # extra KEY=VALUE / kernel args for -append
    display: str = "native"            # native (GPU window embed) | vnc (readback)
    renderer: str = "gfxstream"        # gfxstream (open) | bluestacks (libOpenglRender.dll)
    volume: int = 100                  # host-side volume 0..100 (player side bar)
    muted: bool = False
    microphone: bool = False           # let the guest record from the host microphone
    camera: bool = False               # let the guest use a host camera (NOTES 10ad)
    camera_device: str = ""            # its QCameraDevice description ("" = system default)
    shared_folder: str = ""            # host folder at /mnt/windows/BstSharedFolder ("" = off)
    shared_folder_ro: bool = False     # the guest may only read the shared folder
    clipboard: str = "both"            # shared clipboard: both | to_android | to_host | off (NOTES 10ae)
    guest_links: str = "ask"           # links an Android app asks to open on the host: ask | never (NOTES 10ah.5)
    gamepad: str = "auto"              # where gamepads go: auto | controls (game controls) | android
    notifications: bool = True         # show Android notifications on the desktop
    image: str = "Pie64"               # engine image: Pie64 (Android 9), Rvc64 (11), Nougat*
    cpu_model: str = "compatible"      # guest CPU: compatible (qemu64 + a fixed feature set) | host (-cpu host; 10aj.4)
    bst_version: str = ""              # bst.version the guest sees: "" = the installed/default 5.21.550.1031 (10aj.5)
    magisk: bool = False               # rooted with Magisk (player Root button; magisk.py)
    block_net: bool = False            # this instance gets no internet (also set for all by block_guest_net; 10aq)
    is_default: bool = False
    created: float = 0.0               # when the instance was made (epoch s; 0 = unknown, set by repair_ports); the oldest keeps its ports (10ao.9)

    # -- helpers ------------------------------------------------------------
    def port_map(self) -> dict[str, int]:
        """Every host port the instance binds, by what it is for (NOTES 10ao.2). The controls and
        camera channels are derived from the monitor port (qemu_engine.controls_port/camera_port)."""
        m = int(self.monitor_port)
        return {"ADB": int(self.adb_port), "VNC": int(self.vnc_port), "monitor": m,
                "game controls (monitor + 2000)": m + 2000, "camera (monitor + 3000)": m + 3000}

    def res_wh(self) -> tuple[int, int]:
        m = RES_RE.match(self.resolution or "")
        if not m:
            return (1600, 900)
        return int(m.group(1)), int(m.group(2))

    def device_list(self) -> list[str]:
        return [d.strip() for d in self.devices.split(",") if d.strip()]

    def effective_root_disk(self) -> str:
        """Which VHD the engine passes at IDE index 0.

        ``root_image`` (new per-instance key) wins when set, so instances can
        select ``Root.vhd`` (pristine) vs ``Root_patched.vhd`` (GL-render
        patched guest) without losing the legacy ``root_disk`` key.
        """
        return self.root_image or self.root_disk

    def validate(self) -> list[str]:
        """Return a list of human-readable problems (empty == ok to launch)."""
        errs: list[str] = []
        if not NAME_RE.match(self.name or ""):
            errs.append(f"bad instance name {self.name!r}")
        if not RES_RE.match(self.resolution or ""):
            errs.append(f"bad resolution {self.resolution!r} (want WxH)")
        if self.ram_mb < 256:
            errs.append("ram_mb too small")
        if self.cpus < 1:
            errs.append("cpus too small")
        if self.android_id and not re.match(r"^[0-9a-fA-F]{8,32}$", self.android_id):
            errs.append("android_id should be hex")
        if self.cpu_model not in ("compatible", "host"):
            errs.append(f"bad cpu_model {self.cpu_model!r} (compatible | host)")
        if self.bst_version and not re.match(r"^\d{1,3}(\.\d{1,5}){3}$", self.bst_version):
            errs.append(f"bad bst_version {self.bst_version!r} (want a.b.c.d)")
        errs += self.port_range_errors()
        known = set(KNOWN_DEVICES)
        unknown = [d for d in self.device_list() if d not in known]
        if unknown:
            errs.append(f"unknown devices: {', '.join(unknown)}")
        return errs

    def port_range_errors(self) -> list[str]:
        """Each configured port must be an integer in range; the derived ones too (so the monitor
        port tops out at 62535). Ports below 1024 are privileged and refused. VNC: QEMU's display
        number is port - 5900, so it starts at 5900."""
        errs: list[str] = []
        for label, v, lo, hi in (("ADB port", self.adb_port, PORT_MIN, PORT_MAX),
                                 ("VNC port", self.vnc_port, VNC_PORT_MIN, PORT_MAX),
                                 ("Monitor port", self.monitor_port, PORT_MIN, PORT_MAX - 3000)):
            if isinstance(v, bool) or not isinstance(v, int):
                errs.append(f"{label} must be a whole number")
            elif not lo <= v <= hi:
                errs.append(f"{label} {v} is out of range ({lo}-{hi})")
        return errs


PORT_MIN = 1024
PORT_MAX = 65535
VNC_PORT_MIN = 5900          # QEMU -vnc display = port - 5900


def parse_port(text: str, label: str, lo: int = PORT_MIN, hi: int = PORT_MAX) -> int:
    """A port typed by the user: digits only, lo..hi. Raises ValueError with a message to show."""
    t = (text or "").strip()
    if not t.isascii() or not t.isdigit():
        raise ValueError(f"{label} must be a whole number between {lo} and {hi}")
    v = int(t)
    if not lo <= v <= hi:
        raise ValueError(f"{label} {v} is out of range ({lo}-{hi})")
    return v


def _is_link(p) -> bool:
    """A symlink or, on Windows, any reparse point (junction, mount point)."""
    try:
        st = os.lstat(p)
    except OSError:
        return False
    import stat
    return stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0)
                                            & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))


def _tree_size(d) -> int:
    total = 0
    stack = [str(d)]
    while stack:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                for e in it:
                    try:
                        if _is_link(e.path):
                            continue
                        if e.is_dir(follow_symlinks=False):
                            stack.append(e.path)
                        else:
                            total += e.stat(follow_symlinks=False).st_size
                    except OSError:
                        pass
        except OSError:
            pass
    return total


def _remove_tree(d) -> None:
    """Depth-first delete that never follows a link: a link is removed itself."""
    import stat
    d = str(d)
    with os.scandir(d) as it:
        entries = list(it)
    for e in entries:
        if _is_link(e.path):
            try:
                os.unlink(e.path)
            except OSError:
                os.rmdir(e.path)           # a directory junction
        elif e.is_dir(follow_symlinks=False):
            _remove_tree(e.path)
        else:
            try:
                os.unlink(e.path)
            except PermissionError:
                os.chmod(e.path, stat.S_IWRITE)
                os.unlink(e.path)
    if _is_link(d):                        # swapped for a link while we worked: leave it
        raise OSError(f"{d} became a link; not removed")
    os.rmdir(d)


def _snd(a: str, b: str) -> str:
    """bool-ish parser tolerant of true/false/1/0/yes/no."""
    t = a.strip().lower()
    if t in ("1", "true", "yes", "on"):
        return True
    if t in ("0", "false", "no", "off", ""):
        return False
    return {"true": True}.get(a.strip().lower(), b) if isinstance(b, bool) else b


class Store:
    """instances.conf loader/saver with typed accessors."""

    def __init__(self, path: str | Path | None = None):
        env = os.environ.get("OPENSTACKS_CONF")
        self.path = Path(path or env or paths.CONF_FILE)
        self.global_settings = GlobalSettings()
        self._instances: dict[str, Instance] = {}
        self._default_name = ""
        self.load()

    # -- persistence ---------------------------------------------------------
    def load(self) -> None:
        cp = configparser.ConfigParser(inline_comment_prefixes=(";", "#"),
                                       strict=False, allow_no_value=False)
        cp.optionxform = str  # keep key case (BlueStacks keys are CamelCase-ish)
        if self.path.exists():
            cp.read(self.path, encoding="utf-8")
        gs = GlobalSettings()
        if cp.has_section("global"):
            for f in fields(gs):
                if cp.has_option("global", f.name):
                    val = cp.get("global", f.name)
                    if f.type == "bool":
                        val = _snd(val, getattr(gs, f.name))
                    elif f.type in ("int",):
                        val = int(val)
                    setattr(gs, f.name, val)
        self.global_settings = gs
        inst: dict[str, Instance] = {}
        default_name = ""
        if cp.has_option("global", "default"):
            default_name = cp.get("global", "default").strip()
        for sect in cp.sections():
            if sect == "global":
                continue
            it = Instance(name=sect)
            if not cp.has_option(sect, "renderer") and "bluestacks" in paths.RENDERERS:
                it.renderer = "bluestacks"   # made before the open renderer: keep its GPU path
            for f in fields(it):
                if f.name == "name" or not cp.has_option(sect, f.name):
                    continue
                val = cp.get(sect, f.name)
                if f.type == "bool":
                    val = _snd(val, getattr(it, f.name))
                elif f.type == "int":
                    try:
                        val = int(val)
                    except ValueError:
                        continue
                elif f.type == "float":
                    try:
                        val = float(val)
                    except ValueError:
                        continue
                setattr(it, f.name, val)
            if it.renderer not in paths.RENDERERS:   # e.g. a Windows config on Linux
                it.renderer = "gfxstream"
            inst[sect] = it
        self._instances = inst
        if default_name in inst:
            self._default_name = default_name
        elif inst:
            self._default_name = sorted(inst)[0]
        else:
            self._default_name = ""

    def save(self) -> None:
        cp = configparser.ConfigParser()
        cp.optionxform = str
        g = self.global_settings
        cp.add_section("global")
        gfields = {f.name: getattr(g, f.name) for f in fields(g)}
        gfields["default"] = self._default_name
        for k, v in gfields.items():
            if v in ("", None) and k != "default":
                continue
            cp.set("global", k, str(v) if not isinstance(v, bool) else ("true" if v else "false"))
        for name, it in sorted(self._instances.items()):
            cp.add_section(name)
            for f in fields(it):
                if f.name == "name":
                    continue
                v = getattr(it, f.name)
                if f.type == "bool":
                    v = "true" if v else "false"
                cp.set(name, f.name, str(v))
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.path, "w", encoding="utf-8") as fh:
            fh.write("; OpenStacks instances.conf - INI: [global] + one section per instance.\n")
            fh.write("; The API speaks BlueStacks-style bst.instance.<Name>.<key> (see Store.bst_conf_text()).\n\n")
            cp.write(fh, space_around_delimiters=False)

    # -- queries -------------------------------------------------------------
    def needs_setup(self) -> bool:
        """True on a first launch: no `setup_done` and no instances. A user who already has
        instances is never sent through the setup: it is marked done now with their current
        settings (every online feature on = what they had), and saved (NOTES 10aq)."""
        g = self.global_settings
        if g.setup_done:
            return False
        if self._instances:
            g.setup_done = True
            self.save()
            return False
        return True

    def instances(self) -> list[Instance]:
        return list(self._instances.values())

    def names(self) -> list[str]:
        return sorted(self._instances)

    def has_instance(self, name: str) -> bool:
        return name in self._instances

    def get_instance(self, name: str) -> Instance:
        try:
            return self._instances[name]
        except KeyError as e:
            raise KeyError(f"no instance named {name!r}") from e

    def default_name(self) -> str:
        return self._default_name

    def set_default(self, name: str) -> None:
        if name not in self._instances:
            raise KeyError(f"no instance named {name!r}")
        self._default_name = name
        self.save()

    # -- mutations -----------------------------------------------------------
    def create(self, name: str, *, cpus: int = 4, ram_mb: int = 4096,
               dpi: int = 240, resolution: str = "1600x900",
               adb_port: int | None = None, devices: str | None = None,
               android_id: str | None = None, **extra) -> Instance:
        """Fresh instance; ports auto-assigned when omitted; name must be unique."""
        if not NAME_RE.match(name or ""):
            raise ValueError(f"invalid instance name {name!r}")
        if name in self._instances:
            raise ValueError(f"instance {name!r} already exists")
        taken = self._taken_ports()
        if adb_port:
            adb_port = int(adb_port)
            if not PORT_MIN <= adb_port <= PORT_MAX:
                raise ValueError(f"ADB port {adb_port} is out of range ({PORT_MIN}-{PORT_MAX})")
            if adb_port in taken:
                raise ValueError(f"ADB port {adb_port} is already used by {taken[adb_port]}")
        else:
            adb_port = self._free_port(5555, taken)
        taken[adb_port] = "this instance's ADB port"
        vnc_port = self._free_port(5901, taken)
        taken[vnc_port] = "this instance's VNC port"
        monitor_port = self._free_monitor(4446, taken)
        it = Instance(
            name=name, cpus=int(cpus), ram_mb=int(ram_mb), dpi=int(dpi),
            resolution=resolution,
            adb_port=adb_port, vnc_port=vnc_port, monitor_port=monitor_port,
            devices=devices if devices else ",".join(KNOWN_DEVICES),
            android_id=android_id if android_id else secrets.token_hex(8),
            created=time.time(),
        )
        for k, v in extra.items():
            if hasattr(it, k):
                setattr(it, k, v)
        self._instances[name] = it
        if not self._default_name:
            self._default_name = name
        self.save()
        return it

    def clone(self, src_name: str, new_name: str, *, copy_data_disk: bool = False) -> Instance:
        """Config clone + fresh ports (+optional data-disk copy)."""
        src = self.get_instance(src_name)
        dst = replace(src, name=new_name)
        # free ports for all of them: not another instance's (derived ones included) and not held
        # by anything on this machine right now (the clone used to get the defaults, 10ao.2)
        taken = self._taken_ports()
        dst.adb_port = self._free_port(5555, taken)
        taken[dst.adb_port] = "the clone's ADB port"
        dst.vnc_port = self._free_port(5901, taken)
        taken[dst.vnc_port] = "the clone's VNC port"
        dst.monitor_port = self._free_monitor(4446, taken)
        dst.android_id = secrets.token_hex(8)
        dst.serial_number = secrets.token_hex(6)
        dst.created = time.time()
        if copy_data_disk:
            from .qemu_engine import resolve_data_disk
            src_data = resolve_data_disk(src, self.global_settings, create=False)
            if src_data and src_data.exists():
                import shutil
                new_disk = (Path(self.global_settings.resolved_instances_dir())
                            / new_name / ("Data" + src_data.suffix))
                new_disk.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src_data, new_disk)
                dst.data_disk = str(new_disk)
        self._instances[new_name] = dst
        self.save()
        return dst

    # -- an instance's own data folder (NOTES 10ao.4) -------------------------------------
    def instance_dir(self, name: str) -> Path | None:
        """<instances dir>/<name> when it exists as a real folder whose parent is the instances
        dir (a name that would leave it, a link or a junction in its place: None)."""
        if not NAME_RE.match(name or "") or name in (".", ".."):
            return None
        root = Path(self.global_settings.resolved_instances_dir())
        d = root / name
        try:
            if not d.is_dir() or _is_link(d):
                return None
            if os.path.realpath(d) != os.path.join(os.path.realpath(root), name)                     and os.path.normcase(os.path.realpath(d)) !=                     os.path.normcase(os.path.join(os.path.realpath(root), name)):
                return None
        except OSError:
            return None
        return d

    def instance_data_size(self, name: str) -> int:
        """Bytes under the instance's own folder (links are not followed or counted); 0 if none."""
        d = self.instance_dir(name)
        return _tree_size(d) if d else 0

    def delete_instance_data(self, name: str, running: bool = False) -> int:
        """Delete only <instances dir>/<name> (the data disk and scratch files in it). Refuses a
        running instance, a folder outside the instances dir and links/junctions at the top;
        links found inside are removed as links, never followed. Returns the bytes freed.
        A data disk configured elsewhere is not touched."""
        if running:
            raise ValueError(f"{name} is running; stop it first")
        d = self.instance_dir(name)
        if d is None:
            return 0
        here = os.path.normcase(os.path.realpath(d)) + os.sep
        instroot = self.global_settings.resolved_instances_dir()
        assets = self.global_settings.resolved_assets_dir

        def inside(path: str) -> bool:
            try:
                return os.path.normcase(os.path.realpath(path)).startswith(here)
            except (OSError, ValueError):
                return False
        for other, oi in self._instances.items():
            if other == name:
                continue
            if other.lower() == name.lower():
                raise ValueError(f"{other!r} differs from {name!r} only by case, so on this computer "
                                 "they share one folder; not deleting it")
            cands = []
            if oi.data_disk:
                cands = [oi.data_disk] if os.path.isabs(oi.data_disk) else [
                    os.path.join(instroot, oi.data_disk), os.path.join(assets(oi.image), oi.data_disk)]
            if any(inside(c) for c in cands):
                raise ValueError(f"the data disk of {other!r} is inside this folder; not deleting it")
            if oi.shared_folder and inside(oi.shared_folder):
                raise ValueError(f"the shared folder of {other!r} is inside this folder; not deleting it")
        size = _tree_size(d)
        _remove_tree(d)
        return size

    def delete(self, name: str, delete_data: bool = False, running: bool = False) -> int:
        """Remove the configuration; with delete_data also the instance's own folder (first: a
        failure there leaves the configuration in place). Returns the bytes freed."""
        if name not in self._instances:
            raise KeyError(f"no instance named {name!r}")
        freed = self.delete_instance_data(name, running) if delete_data else 0
        del self._instances[name]
        if self._default_name == name:
            self._default_name = next(iter(sorted(self._instances)), "")
        self.save()
        return freed

    def update(self, inst: Instance) -> None:
        """Replace an instance config and persist."""
        if inst.name not in self._instances:
            raise KeyError(f"no instance named {inst.name!r}")
        old = self._instances[inst.name]
        problems = self.changed_port_problems(old, inst)    # unchanged ports are not judged
        if problems:
            raise ValueError("\n".join(problems))
        self._instances[inst.name] = inst
        self.save()

    # -- ports (NOTES 10ao.2) --------------------------------------------------------
    #: bind-test candidates on this machine too; the selftest turns it off for exact answers
    check_host_ports = True

    def _taken_ports(self, ignore: str = "") -> dict[int, str]:
        """port -> who has it, over every other instance's ports (controls/camera included)."""
        taken: dict[int, str] = {}
        for n, i in self._instances.items():
            if n == ignore:
                continue
            for what, p in i.port_map().items():
                taken.setdefault(p, f"instance {n} ({what})")
        return taken

    def port_conflicts(self, inst: Instance) -> list[str]:
        """Human-readable collisions of inst's ports with each other or another instance's."""
        out: list[str] = []
        mine = inst.port_map()
        seen: dict[int, str] = {}
        for what, p in mine.items():
            if p in seen:
                out.append(f"{what} port {p} is the same as the {seen[p]} port")
            seen.setdefault(p, what)
        taken = self._taken_ports(ignore=inst.name)
        for what, p in mine.items():
            if p in taken:
                out.append(f"{what} port {p} is already used by {taken[p]}")
        return out

    def changed_port_problems(self, old: Instance, new: Instance) -> list[str]:
        """Range and collision problems of the ports that differ between old and new (the ADB
        port is the only one the dialog edits; an instance whose other ports already overlap
        or are out of range can still be edited, NOTES 10ao.8)."""
        om, nm = old.port_map(), new.port_map()
        changed = {k for k in nm if nm[k] != om.get(k)}
        if not changed:
            return []
        rng = [e for e in new.port_range_errors()
               if (e.startswith("ADB") and "ADB" in changed)
               or (e.startswith("VNC") and "VNC" in changed)
               or (e.startswith("Monitor") and any(k.startswith("monitor") or k.startswith("game")
                                                   or k.startswith("camera") for k in changed))]
        out = list(rng)
        taken = self._taken_ports(ignore=new.name)
        seen: set[str] = set()

        def add(msg: str) -> None:
            if msg not in seen:
                seen.add(msg)
                out.append(msg)
        for what in sorted(changed):
            p = nm[what]
            if p in taken:
                add(f"{what} port {p} is already used by {taken[p]}")
            for other, q in nm.items():
                if other != what and q == p:
                    x, y = sorted((what, other))
                    add(f"{x} port {p} is the same as the {y} port")
        return out

    def _backfill_created(self) -> bool:
        """Give instances that predate the `created` stamp one (NOTES 10ao.9): the folder's birth
        time where the OS has it (Windows), else the order of their ADB ports (lower = older).
        Legacy stamps are small numbers, so they sort before anything made from now on."""
        missing = [n for n, i in self._instances.items() if not i.created]
        if not missing:
            return False
        root = Path(self.global_settings.resolved_instances_dir())
        births: dict[str, float] = {}
        for n in missing:
            try:
                births[n] = float(os.stat(root / n).st_birthtime)
            except (OSError, AttributeError):
                pass
        if len(births) == len(missing):
            for n in missing:
                self._instances[n].created = births[n]
        else:
            for rank, n in enumerate(sorted(missing, key=lambda n: (self._instances[n].adb_port, n))):
                self._instances[n].created = 1.0 + rank
        return True

    def repair_ports(self, running=None) -> list[str]:
        """One-time repair on start-up for instances whose ports clash with another instance's (a
        0.5.0 clone got the defaults) or are out of range, ports the edit dialog cannot change.
        Running instances keep theirs (QEMU holds them) and are handled first, so a stopped one
        gives way to them; then the rest, oldest first (`created`, then name): a later one gives
        way. New ports avoid every other instance's current ports, handled or not. The ADB port is
        kept when it is not the one in conflict. Returns messages ("<name>: ...") for the player;
        saves the conf, and puts everything back if that fails. NOTES 10ao.8.2, 10ao.9."""
        if running is None:
            from .qemu_engine import ENGINE
            running = ENGINE.is_running
        run = {n for n in self._instances if running(n)}
        stamped = self._backfill_created()
        saved = {n: (i.adb_port, i.vnc_port, i.monitor_port, i.created) for n, i in self._instances.items()}
        order = sorted(self._instances,
                       key=lambda n: (n not in run, self._instances[n].created or float("inf"), n))
        taken: dict[int, str] = {}
        msgs: list[str] = []
        for name in order:
            i = self._instances[name]
            mine: dict[int, str] = {}

            def clash(ps) -> bool:
                return any(p in taken or p in mine for p in ps)
            ok_adb = PORT_MIN <= i.adb_port <= PORT_MAX and not clash((i.adb_port,))
            ok_vnc = (VNC_PORT_MIN <= i.vnc_port <= PORT_MAX and not clash((i.vnc_port,))
                      and (not ok_adb or i.vnc_port != i.adb_port))
            m = i.monitor_port
            derived = (m, m + 2000, m + 3000)
            ok_mon = (PORT_MIN <= m <= PORT_MAX - 3000 and not clash(derived)
                      and len(set(derived + ((i.adb_port,) if ok_adb else ()) +
                                  ((i.vnc_port,) if ok_vnc else ()))) == 3 + (1 if ok_adb else 0) + (1 if ok_vnc else 0))
            if (ok_adb and ok_vnc and ok_mon) or name in run:
                for p in (i.adb_port, i.vnc_port, *derived):
                    taken[p] = name
                continue
            old = dict(i.port_map())
            pool = {**self._taken_ports(ignore=name), **taken}
            for p in (((i.adb_port,) if ok_adb else ()) + ((i.vnc_port,) if ok_vnc else ())
                      + (derived if ok_mon else ())):
                pool[p] = name
            if not ok_adb:
                i.adb_port = self._free_port(5555, pool)
                pool[i.adb_port] = name
            if not ok_vnc:
                i.vnc_port = self._free_port(5901, pool)
                pool[i.vnc_port] = name
            if not ok_mon:
                i.monitor_port = self._free_monitor(4446, pool)
            for p in i.port_map().values():
                taken[p] = name
            now = i.port_map()
            msgs.append(f"{name}: ports changed to avoid a clash (" +
                        ", ".join(f"{k.split(' ')[0]} {old[k]} -> {now[k]}" for k in ("ADB", "VNC", "monitor")
                                  if old[k] != now[k]) + ")")
        if msgs or stamped:
            try:
                self.save()
            except OSError as e:
                for n, (a, v, mo, c) in saved.items():       # not saved: do not run on ports nobody knows about
                    i = self._instances[n]
                    i.adb_port, i.vnc_port, i.monitor_port, i.created = a, v, mo, c
                return [f"could not save the port changes ({e}); nothing was changed"] if msgs else []
        return msgs

    def _host_busy(self, port: int) -> bool:
        if not self.check_host_ports:
            return False
        from .qemu_engine import _port_in_use
        return _port_in_use(port)

    def _free_port(self, base: int, taken: dict[int, str]) -> int:
        p = base
        while p in taken or self._host_busy(p):
            p += 1
        if p > PORT_MAX:
            raise ValueError("no free port left")
        return p

    def _free_monitor(self, base: int, taken: dict[int, str]) -> int:
        """A monitor port whose controls (+2000) and camera (+3000) ports are free as well."""
        p = base
        while any(q in taken or self._host_busy(q) for q in (p, p + 2000, p + 3000)):
            p += 1
            if p + 3000 > PORT_MAX:
                raise ValueError("no free monitor port left")
        return p

    def suggest_adb_port(self) -> int:
        return self._free_port(5555, self._taken_ports())

    # -- helpers -------------------------------------------------------------
    def _next_port(self, base: int, key: str) -> int:
        used = {getattr(i, key) for i in self._instances.values()}
        p = base
        while p in used:
            p += 1
        return p

    def bst_conf_text(self) -> str:
        """Export as BlueStacks-style flat key=value (bst.instance.<Name>.<key>)."""
        out = ["; BlueStacks-compatible view of instances.conf"]
        for name, it in sorted(self._instances.items()):
            for f in fields(it):
                if f.name == "name":
                    continue
                v = getattr(it, f.name)
                out.append(f"bst.instance.{name}.{f.name}={v if not isinstance(v, bool) else ('true' if v else 'false')}")
        for f in fields(self.global_settings):
            out.append(f"bst.{f.name}={getattr(self.global_settings, f.name)}")
        return "\n".join(out) + "\n"
