"""Import instances from an installed BlueStacks 5 (NOTES 10aq). Qt-free; Windows only in practice.

BlueStacks keeps its settings in ProgramData/BlueStacks_nxt/bluestacks.conf
(`bst.instance.<name>.display_name|cpus|ram|fb_width|fb_height|dpi`, only those keys are read: the
file also holds an account name and other personal data) and each instance's disks in
Engine/<name>/. The instance's own state is `Data.vhdx` (Android's /data); the system image is the
shared Root.vhd of the base image (Pie64, Rvc64, ...). Clones (Pie64_4, Pie64_5, ...) share their
base image: they are full copies, not differencing disks (checked on the .bstk files and the VHDX
headers: type="Normal", no parent locator). A differencing Data.vhdx would need its parent, so
`DiskInfo.has_parent` is read from the VHDX header and such an instance is listed but not importable.

Nothing in the BlueStacks folders is written: the disk is copied (chunked, with progress, cancel,
and the partial copy removed on cancel or error).
"""
from __future__ import annotations

import os
import re
import shutil
import struct
import subprocess
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

from . import images, paths

# the only keys read from bluestacks.conf
KEYS = ("display_name", "cpus", "ram", "fb_width", "fb_height", "dpi")
_LINE = re.compile(r'^bst\.instance\.([A-Za-z0-9_]+)\.(' + "|".join(KEYS) + r')="([^"]*)"\s*$')
_CLONE = re.compile(r"_\d+$")
PROCESSES = ("hd-player.exe", "hd-multiinstancemanager.exe", "bluestacks.exe", "bluestacksservices.exe")
MARGIN = 2 << 30                    # keep this much free after the copy

_VHDX_REGION = uuid.UUID("8B7CA206-4790-4B9A-B8FE-575F050F886E").bytes_le
_VHDX_FILEPARAMS = uuid.UUID("CAA16737-FA36-4D43-B3B6-33F0AA44E76B").bytes_le
_VHDX_VSIZE = uuid.UUID("2FA54224-CD1B-4876-B211-5DBED83BF4B8").bytes_le
_VHDX_PARENT = uuid.UUID("A8D35F2D-B30B-454D-ABF7-D3D84834AB0C").bytes_le


def data_dir() -> Optional[Path]:
    """ProgramData/BlueStacks_nxt (or $OST_BLUESTACKS_DATA); None when BlueStacks is not installed."""
    env = os.environ.get("OST_BLUESTACKS_DATA")
    if env:
        p = Path(env)
    elif paths.WINDOWS:
        p = Path(os.environ.get("ProgramData", r"C:\ProgramData")) / "BlueStacks_nxt"
    else:
        return None
    return p if (p / "bluestacks.conf").is_file() else None


@dataclass
class DiskInfo:
    virtual_size: int = 0
    has_parent: bool = False
    valid: bool = False


def vhdx_info(path: Path) -> DiskInfo:
    """Read a VHDX header (a few KB): virtual size and whether it is a differencing disk."""
    info = DiskInfo()
    try:
        with open(path, "rb") as f:
            if f.read(8) != b"vhdxfile":
                return info
            f.seek(192 * 1024)
            hdr = f.read(16)
            if hdr[:4] != b"regi":
                return info
            count = struct.unpack_from("<I", hdr, 8)[0]
            f.seek(192 * 1024 + 16)
            meta_off = 0
            for _ in range(min(count, 64)):
                e = f.read(32)
                if e[:16] == _VHDX_REGION:
                    meta_off = struct.unpack_from("<Q", e, 16)[0]
            if not meta_off:
                return info
            f.seek(meta_off)
            tbl = f.read(32)
            if tbl[:8] != b"metadata":
                return info
            n = struct.unpack_from("<H", tbl, 10)[0]
            for _ in range(min(n, 64)):
                e = f.read(32)
                item, off, ln = e[:16], struct.unpack_from("<I", e, 16)[0], struct.unpack_from("<I", e, 20)[0]
                here = f.tell()
                if item == _VHDX_FILEPARAMS and ln >= 8:
                    f.seek(meta_off + off)
                    _block, flags = struct.unpack("<II", f.read(8))
                    info.has_parent = bool(flags & 2)
                elif item == _VHDX_VSIZE and ln >= 8:
                    f.seek(meta_off + off)
                    info.virtual_size = struct.unpack("<Q", f.read(8))[0]
                elif item == _VHDX_PARENT:
                    info.has_parent = True
                f.seek(here)
            info.valid = True
    except (OSError, struct.error):
        pass
    return info


@dataclass
class BsInstance:
    name: str                       # BlueStacks' folder name: Pie64, Pie64_4, ...
    display_name: str
    image: str                      # base image: Pie64, Rvc64, ...
    android: str                    # "9"
    cpus: int
    ram_mb: int
    width: int
    height: int
    dpi: int
    data: Path
    size: int                       # bytes of Data.vhdx on disk
    has_parent: bool = False        # a differencing disk: cannot be imported on its own
    image_ready: bool = False       # OpenStacks has this image's assets

    @property
    def importable(self) -> bool:
        return not self.has_parent and self.data.is_file()

    @property
    def resolution(self) -> str:
        return f"{self.width}x{self.height}" if self.width and self.height else "1600x900"


def base_image(name: str) -> str:
    """Pie64_4 -> Pie64 (a BlueStacks clone shares its base image)."""
    return _CLONE.sub("", name)


def read_conf(conf: Path) -> dict[str, dict[str, str]]:
    out: dict[str, dict[str, str]] = {}
    with open(conf, encoding="utf-8", errors="replace") as f:
        for line in f:
            m = _LINE.match(line)
            if m:
                out.setdefault(m.group(1), {})[m.group(2)] = m.group(3)
    return out


def _int(v: str, default: int) -> int:
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def list_instances(base: Optional[Path] = None, have: Optional[set] = None) -> list[BsInstance]:
    """BlueStacks instances that have an Engine/<name>/Data.vhdx, sorted by name."""
    base = base or data_dir()
    if base is None:
        return []
    have = set(images.installed_images()) if have is None else have
    conf = read_conf(base / "bluestacks.conf")
    known = {i.name: i for i in images.catalog()}
    out: list[BsInstance] = []
    for name, kv in sorted(conf.items()):
        data = base / "Engine" / name / "Data.vhdx"
        if not data.is_file():
            continue
        img = base_image(name)
        if img not in known:
            continue
        d = vhdx_info(data)
        out.append(BsInstance(
            name=name, display_name=kv.get("display_name") or name, image=img,
            android=known[img].android, cpus=_int(kv.get("cpus", ""), 4),
            ram_mb=_int(kv.get("ram", ""), 4096), width=_int(kv.get("fb_width", ""), 0),
            height=_int(kv.get("fb_height", ""), 0), dpi=_int(kv.get("dpi", ""), 240),
            data=data, size=data.stat().st_size, has_parent=d.has_parent, image_ready=img in have))
    return out


def free_space(path: Path) -> int:
    p = Path(path)
    while not p.exists() and p.parent != p:
        p = p.parent
    return shutil.disk_usage(p).free


def bluestacks_running() -> list[str]:
    """Names of BlueStacks processes that are running now (their disks may be open)."""
    if not paths.WINDOWS:
        return []
    try:
        r = subprocess.run(["tasklist", "/FO", "CSV", "/NH"], capture_output=True, text=True,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), timeout=20)
    except (OSError, subprocess.SubprocessError):
        return []
    names = {ln.split('","')[0].strip('"').lower() for ln in r.stdout.splitlines() if ln}
    return sorted(n for n in names if n in PROCESSES)


class ImportError_(Exception):
    """An import that cannot start or was refused (the message is for the user)."""


def copy_disk(src: Path, dst: Path, progress: Optional[Callable[[int, int], None]] = None,
              cancel: Optional[Callable[[], bool]] = None) -> None:
    """Copy src to dst through dst.part (read-only on src). On cancel or any error the partial
    file is removed; Cancelled (images.Cancelled) is raised for a cancel."""
    total = src.stat().st_size
    dst.parent.mkdir(parents=True, exist_ok=True)
    part = dst.with_name(dst.name + ".part")
    done = 0
    try:
        with open(src, "rb") as fi, open(part, "wb") as fo:
            while True:
                if cancel and cancel():
                    raise images.Cancelled()
                chunk = fi.read(8 << 20)
                if not chunk:
                    break
                fo.write(chunk)
                done += len(chunk)
                if progress:
                    progress(done, total)
        os.replace(part, dst)
    except BaseException:
        try:
            part.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def unique_name(store, wanted: str) -> str:
    base = re.sub(r"[^A-Za-z0-9_ .-]", "_", wanted).strip(" .-") or "Imported"
    if not re.match(r"^[A-Za-z0-9_]", base):
        base = "_" + base
    base = base[:56]
    name, k = base, 2
    while store.has_instance(name):
        name, k = f"{base}_{k}", k + 1
    return name


def import_instance(store, bi: BsInstance, name: str = "",
                    progress: Optional[Callable[[int, int], None]] = None,
                    cancel: Optional[Callable[[], bool]] = None, check_running: bool = True):
    """Create an OpenStacks instance with `bi`'s settings and a copy of its Data.vhdx. The store
    entry is only made after the copy succeeded, so a cancel leaves nothing behind. Returns the
    new Instance."""
    if bi.has_parent:
        raise ImportError_(f"{bi.display_name}: its disk is a differencing disk (it needs a parent "
                           "disk); only stand-alone disks can be imported.")
    if not bi.data.is_file():
        raise ImportError_(f"{bi.display_name}: {bi.data} is missing")
    if bi.image not in images.installed_images():
        raise ImportError_(f"The Android image {bi.image} is not on this PC yet: add it first "
                           "(from this BlueStacks, a downloaded installer, or the internet).")
    if check_running:
        run = bluestacks_running()
        if run:
            raise ImportError_("BlueStacks is running (" + ", ".join(run) + "). Close it first: "
                               "a disk that is in use cannot be copied safely.")
    name = unique_name(store, name or bi.display_name)
    dest = Path(store.global_settings.resolved_instances_dir()) / name / "Data.vhdx"
    need = bi.size + MARGIN
    free = free_space(dest.parent)
    if free < need:
        raise ImportError_(f"Not enough free space on {dest.anchor or dest.parent}: the copy needs "
                           f"{bi.size / 2**30:.1f} GB (+2 GB spare), {free / 2**30:.1f} GB are free.")
    folder_new = not dest.parent.exists()
    try:
        copy_disk(bi.data, dest, progress, cancel)
        inst = store.create(name, cpus=bi.cpus, ram_mb=bi.ram_mb, dpi=bi.dpi,
                            resolution=bi.resolution, image=bi.image)
    except BaseException:
        dest.unlink(missing_ok=True)
        if folder_new:
            try:
                dest.parent.rmdir()            # empty (we made it): never a recursive delete
            except OSError:
                pass
        raise
    return inst
