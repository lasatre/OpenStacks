"""BlueStacks engine images: download -> extract -> patch -> assets.

Pipeline (each stage is a function, so the front-end and the CLI share it):

  1. download(image)      <cache>/<Image>.exe from BlueStacks' CDN (resumable, md5-checked).
                          One self-extracting 7z per image: a 392,848-byte ELF 7-Zip SFX stub
                          + a standard 7z archive (docs/re/image_download_spec.md).
  2. extract(exe)         -> <staging>/<Image>/  (Root.vhd, fastboot.vdi, Data.vhdx,
                          Android.bstk.in, oem_<Image>.cfg)
  3. apply_patches()      patches/<Image>/*.py and patches/all/*.py run in name order on the
                          staging dir (the hook for the image clean-up step; none yet)
  4. build_assets()       -> assets/<Image>/: kernel.bin + initramfs.bin cut from fastboot.vdi,
                          Root.vhd, Data_template.vhdx, oem cfg, manifest.json

Nothing BlueStacks-owned is stored in the repo; everything is fetched/derived locally.
build_assets() also works on an installed BlueStacks Engine/<Image> dir (prepare_assets.py).
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import shutil
import socket
import struct
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

from . import netpolicy, paths

ASSETS_ROOT = paths.ASSETS_DIR
CACHE_DIR = paths.DEPS_DIR / "images"
PATCH_DIR = paths.PATCH_DIR

# Download locations are per BlueStacks client build: the URL embeds the version and a
# per-build key baked into HD-MultiInstanceManager.exe (getImageDownloadUrl).
CDN_BASE = "https://cdn3.bluestacks.com/downloads"
CLIENT_BUILDS = {
    "5.21.550.1031": {
        "oem": "nxt",
        "key": "5a99b4c3b70826e26cecb85b296b66c5",
        "images": {
            # name: (android, download bytes, md5 of the whole .exe)
            "Nougat32": ("7 (32-bit)", 514831954, "316e7ad283cf6045bf0fd5caef7895b4"),
            "Nougat64": ("7", 714106476, "8b48c5f81bcf8e9055fb1e58e75afd9f"),
            "Pie64": ("9", 594114143, "f482bb4cf40abcbec8422f5d4168c846"),
            "Rvc64": ("11", 693493911, "ffaea01e90e5e0ef2e7b1288c5df3306"),
        },
    },
    # key = the only 32-hex string in that build's HD-MultiInstanceManager.exe; verified
    # live (HEAD) 2026-11-17. Newer re-releases of the 5.21 images plus Tiramisu64.
    "5.22.290.1031": {
        "oem": "nxt",
        "key": "b3b8c6d5d7f2ef642075595e7aa5754c",
        "images": {
            "Nougat32": ("7 (32-bit)", 547530506, "6cb8913e664fc39cf682154a904aeb8f"),
            "Nougat64": ("7", 765639468, "a7265e7bd5c9f991edadc962707605b7"),
            "Pie64": ("9", 656337273, "e6ce22b1ca98621eacd1418b7d6cd399"),
            "Rvc64": ("11", 694319694, "57febb0ad58b3d4fba5382fa379b775b"),
            "Tiramisu64": ("13", 815153759, "b089fcfae345cec6ad84d271c17f289c"),
        },
    },
    # 5.22.296.1002 = what BlueStacks' download page serves in December 2026. Its key is the
    # guid in the installer's own URL path and the only 32-hex string in its
    # HD-MultiInstanceManager.exe (NOTES 10aj.1). Images verified live (HEAD, md5 =
    # x-amz-meta-md5) and byte-identical to the ones inside its offline installer.
    "5.22.296.1002": {
        "oem": "nxt",
        "key": "3de000da711e8c12d50d59d87dce73a8",
        "images": {
            "Nougat32": ("7 (32-bit)", 549072585, "1144825588b5a7ae616faac858f343ab"),
            "Nougat64": ("7", 760638294, "ddb2ed134951d4806d9fa7f367e614c4"),
            "Pie64": ("9", 656298204, "39175a649de129a38446569fef93ccd7"),
            "Rvc64": ("11", 690103628, "3cce46d13a336eacedf1377a68c6da5b"),
            "Tiramisu64": ("13", 744978289, "96902e26afe60795ced96d5b5c9c0762"),
        },
    },
}
# Images come from DEFAULT_BUILD when it has them (it matches the installed renderer DLL,
# 5.21.550); images only a newer build offers (Tiramisu64) come from the newest such build.
DEFAULT_BUILD = "5.21.550.1031"
SFX_STUB = 392848
SEVENZ_MAGIC = b"7z\xbc\xaf\x27\x1c"
UA = "OpenStacks-image-fetch/1.0"
SECTOR = 512

ProgressFn = Callable[[str, int, int], None]      # (stage, done, total)


@dataclass
class ImageInfo:
    name: str
    android: str
    size: int
    md5: str
    build: str

    @property
    def url(self) -> str:
        b = CLIENT_BUILDS[self.build]
        return (f"{CDN_BASE}/windows/{b['oem']}/{self.build}/{b['key']}"
                f"/Android/{self.name}/{self.name}.exe")


def _builds_newest_first() -> list[str]:
    return sorted(CLIENT_BUILDS, key=lambda v: tuple(int(x) for x in v.split(".")),
                  reverse=True)


def image_info(name: str, build: str = "") -> ImageInfo:
    """The download for `name`: from `build` if given, else DEFAULT_BUILD, else the
    newest build that offers it."""
    order = [build] if build else [DEFAULT_BUILD] + _builds_newest_first()
    for b in order:
        imgs = CLIENT_BUILDS.get(b, {}).get("images", {})
        if name in imgs:
            a, sz, md5 = imgs[name]
            return ImageInfo(name, a, sz, md5, b)
    known = sorted({n for b in CLIENT_BUILDS for n in CLIENT_BUILDS[b]["images"]})
    raise KeyError(f"unknown image {name!r}" + (f" in build {build}" if build else "")
                   + f" (known: {', '.join(known)})")


def catalog(build: str = "") -> list[ImageInfo]:
    """One entry per image name (see image_info for which build provides it)."""
    names = []
    for b in ([build] if build else [DEFAULT_BUILD] + _builds_newest_first()):
        for n in CLIENT_BUILDS[b]["images"]:
            if n not in names:
                names.append(n)
    return [image_info(n, build) for n in names]


def installed_images(root: Path = ASSETS_ROOT) -> list[str]:
    """Images with usable assets (kernel + initramfs + Root.vhd)."""
    if not root.exists():
        return []
    return sorted(d.name for d in root.iterdir()
                  if (d / "kernel.bin").exists() and (d / "initramfs.bin").exists()
                  and (d / "Root.vhd").exists())


class Cancelled(Exception):
    pass


def _check(cancel: Optional[Callable[[], bool]]) -> None:
    if cancel and cancel():
        raise Cancelled()


# -- 1. download ----------------------------------------------------------------------
class _TrackRedirects(urllib.request.HTTPRedirectHandler):
    """Remembers the last URL a request was redirected to (the CDN 301s to a mirror)."""

    def __init__(self) -> None:
        self.last_url = ""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        self.last_url = newurl
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _probe(host: str, port: int = 443, timeout: float = 10.0) -> list[str]:
    """Try a TCP connect to every address of host:port; one 'address: result' line each."""
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as e:
        return [f"{host}: name lookup failed ({e})"]
    lines, seen = [], set()
    for family, kind, proto, _canon, addr in infos:
        if addr[0] in seen or len(seen) >= 6:
            continue
        seen.add(addr[0])
        s = socket.socket(family, kind, proto)
        s.settimeout(timeout)
        try:
            s.connect(addr)
            lines.append(f"{addr[0]}: ok")
        except OSError as e:
            lines.append(f"{addr[0]}: {e.strerror or e}")
        finally:
            s.close()
    return lines


def download_hint(info: "ImageInfo", cache: Path = CACHE_DIR) -> str:
    return (f"You can download it another way (a browser, a download manager) from\n"
            f"{info.url}\nand save it as\n"
            f"{cache / f'{info.name}-{info.build}.exe'}\n"
            f"OpenStacks uses that file the next time you try.")


def _open(req: urllib.request.Request, info: "ImageInfo", cache: Path, timeout: float):
    """urlopen, but a connection failure names the host and what every address of it did:
    urllib only reports the error from the last address it tried (often an unroutable
    IPv6 one), which hides the real problem."""
    track = _TrackRedirects()
    opener = urllib.request.build_opener(track)
    try:
        return netpolicy.urlopen("images", req, timeout=timeout, opener=opener)
    except (urllib.error.HTTPError, netpolicy.OfflineError):
        raise
    except (urllib.error.URLError, OSError) as e:
        reason = getattr(e, "reason", e)
        host = urllib.parse.urlsplit(track.last_url or req.full_url).hostname or "?"
        probe = "\n".join("  " + line for line in _probe(host))
        raise IOError(f"could not download from {host}: {reason}\n\n"
                      f"Connecting to each of its addresses:\n{probe}\n\n"
                      f"{download_hint(info, cache)}") from e


def download(info: ImageInfo, cache: Path = CACHE_DIR, progress: Optional[ProgressFn] = None,
             cancel: Optional[Callable[[], bool]] = None) -> Path:
    """Fetch <cache>/<Image>.exe; resumes a .part file; verifies the md5."""
    cache.mkdir(parents=True, exist_ok=True)
    final = cache / f"{info.name}-{info.build}.exe"
    if final.exists() and final.stat().st_size == info.size:
        return final
    part = cache / f"{info.name}-{info.build}.exe.part"
    have = part.stat().st_size if part.exists() else 0
    if have > info.size:
        part.unlink()
        have = 0
    if have < info.size:
        req = urllib.request.Request(info.url, headers={"User-Agent": UA})
        if have:
            req.add_header("Range", f"bytes={have}-")
        with _open(req, info, cache, timeout=60) as r:   # follows the 301 to the mirror
            if have and r.status != 206:                       # server ignored Range: restart
                have = 0
                part.unlink(missing_ok=True)
            with open(part, "ab") as f:
                last = 0.0
                while True:
                    _check(cancel)
                    chunk = r.read(1 << 20)
                    if not chunk:
                        break
                    f.write(chunk)
                    have += len(chunk)
                    if progress and time.time() - last > 0.2:
                        progress("download", have, info.size)
                        last = time.time()
    if progress:
        progress("verify", 0, info.size)
    h = hashlib.md5()
    with open(part, "rb") as f:
        done = 0
        for chunk in iter(lambda: f.read(8 << 20), b""):
            _check(cancel)
            h.update(chunk)
            done += len(chunk)
            if progress:
                progress("verify", done, info.size)
    if h.hexdigest() != info.md5:
        part.unlink(missing_ok=True)
        raise IOError(f"{info.name}: md5 mismatch ({h.hexdigest()} != {info.md5}); "
                      "the partial download was removed, try again")
    part.replace(final)
    return final


# -- 2. extract -------------------------------------------------------------------------
def find_7z() -> Optional[str]:
    for name in ("7z", "7za", "7zz", "7zr"):
        p = shutil.which(name)
        if p:
            return p
    for p in (str(paths.TOOLS_DIR / "7zr.exe"), str(paths.TOOLS_DIR / "7zz"),
              r"C:\Program Files\7-Zip\7z.exe", r"C:\Program Files (x86)\7-Zip\7z.exe",
              r"C:\Program Files\BlueStacks_nxt\7zr.exe"):
        if Path(p).exists():
            return p
    return None


def extract(exe: Path, staging: Path, progress: Optional[ProgressFn] = None,
            cancel: Optional[Callable[[], bool]] = None) -> Path:
    """Unpack the self-extracting download into a fresh staging dir. 7-Zip reads the
    archive behind the ELF SFX stub itself (exit code 1 = warnings, e.g. the stub)."""
    seven = find_7z()
    if not seven:
        raise RuntimeError("7-Zip not found: install 7-Zip (https://7-zip.org) or p7zip")
    if staging.exists():
        shutil.rmtree(staging)
    staging.mkdir(parents=True)
    total = exe.stat().st_size
    if progress:
        progress("unpack", 0, total)
    _check(cancel)
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    r = subprocess.run([seven, "x", "-y", f"-o{staging}", str(exe)],
                       capture_output=True, text=True, creationflags=flags)
    if r.returncode not in (0, 1) or not (staging / "Root.vhd").exists():
        raise RuntimeError(f"7-Zip failed ({r.returncode}): {(r.stderr or r.stdout)[-400:]}")
    if progress:
        progress("unpack", total, total)
    return staging


# -- 3. patch hook ----------------------------------------------------------------------
ONLINE_REFRESH = True     # the global setting online_refresh (hotfix.configure); False: no fetches
FOLLOW_LIB_UPDATES = False  # the global setting follow_lib_updates: ship unlisted libhpp versions


_PATCH_ENV_LOCK = threading.RLock()     # the OST_HPP_* switches are process-wide: one patch run at a time


def apply_patches(staging: Path, image: str, progress: Optional[ProgressFn] = None,
                  refresh: bool = False, client_build: str = "",
                  accept_new_lib: bool = False, info: Optional[dict] = None) -> list[str]:
    """Run patches/all/*.py then patches/<Image>/*.py (name order) against the extracted
    files. Each patch module defines `apply(image_dir: Path, image: str) -> None`.
    Returns the names of the patches applied (recorded in the manifest). `info`, when given,
    receives "hpp_state": the rules/lib identity that was actually shipped (for the fingerprint).
    The patches read their switches from os.environ, so runs for different images (parallel
    threads) are serialised by a lock, and the environment is restored afterwards (NOTES 10am.1)."""
    done: list[str] = []
    scripts: list[Path] = []
    for sub in ("all", image):
        d = PATCH_DIR / sub
        if d.is_dir():
            scripts += sorted(p for p in d.glob("*.py") if not p.name.startswith("_"))
    with _PATCH_ENV_LOCK:
        os.environ["OST_DEPS_DIR"] = str(paths.DEPS_DIR)     # patch download cache
        saved_env = {k: v for k, v in os.environ.items() if k.startswith("OST_HPP_")}
        try:
            hpp = _hpp_module()
            hpp.LAST_SHIPPED = None
        except Exception:       # noqa: BLE001 - a patch dir without the helper (tests)
            hpp = None
        netpolicy.take_notes()                      # what this run skips (offline etc.), 10aq
        try:
            r = _run_patches(staging, image, scripts, progress, refresh, client_build,
                             accept_new_lib, done)
            if info is not None:
                info["hpp_state"] = hpp.LAST_SHIPPED if hpp else None
                info["notes"] = netpolicy.take_notes()
            return r
        finally:
            # the switches above are for the patch run only: put the caller's own back
            for k in [k for k in os.environ if k.startswith("OST_HPP_")]:
                if k not in saved_env:
                    del os.environ[k]
            os.environ.update(saved_env)


def _run_patches(staging, image, scripts, progress, refresh, client_build, accept_new_lib, done):
    # the app-hotfix patch's network use (patches/_hpp.py): refresh = --repatch asked for the
    # current rules and lib; the setting online_refresh = off turns it all off
    os.environ["OST_HPP_REFRESH"] = "1" if refresh and ONLINE_REFRESH else "0"
    os.environ["OST_HPP_CLIENT_BUILD"] = client_build       # decides the 5.22-only lib (10aj.6)
    for key, on in (("OST_HPP_ACCEPT", accept_new_lib), ("OST_HPP_FOLLOW", FOLLOW_LIB_UPDATES)):
        if on:
            os.environ[key] = "1"
        else:
            os.environ.pop(key, None)
    if not ONLINE_REFRESH:
        os.environ["OST_HPP_OFFLINE"] = "1"
    for i, script in enumerate(scripts):
        if progress:
            progress(f"patch {script.name}", i, len(scripts))
        spec = importlib.util.spec_from_file_location(f"ost_patch_{i}", script)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        mod.apply(staging, image)
        done.append(f"{script.parent.name}/{script.name}")
    return done


def manifest_build(image: str, out_root: Path = ASSETS_ROOT) -> str:
    """The BlueStacks client build an installed image was downloaded from ("" if unknown)."""
    try:
        man = json.loads((out_root / image / "manifest.json").read_text(encoding="utf-8"))
        return str(man.get("source", {}).get("client_build", ""))
    except (OSError, ValueError):
        return ""


def patch_fingerprint(image: str, client_build: Optional[str] = None,
                      out_root: Path = ASSETS_ROOT, accept: Optional[bool] = None,
                      hpp_state: Optional[str] = None) -> str:
    """Hash of everything the patches of `image` are made of (scripts, helpers, assets), so
    an installed image can tell that a newer OpenStacks patches it differently."""
    h = hashlib.sha256()
    files: list[Path] = []
    for sub in ("all", image, "assets"):
        d = PATCH_DIR / sub
        if d.is_dir():
            files += sorted(p for p in d.iterdir() if p.is_file() and p.suffix != ".pyc")
    files += sorted(p for p in PATCH_DIR.glob("_*.py") if p.is_file())
    for p in files:
        h.update(f"{p.parent.name}/{p.name}|{p.stat().st_size}|".encode())
        h.update(p.read_bytes())
    if client_build is None:
        client_build = manifest_build(image, out_root)
    # shipped rules / lib: a change re-patches. hpp_state = what the patch run really shipped
    # (None: the live cache, for the "would it change" comparison at start)
    h.update((hpp_state if hpp_state is not None else
              _hpp_state(image, client_build, FOLLOW_LIB_UPDATES if accept is None else accept)).encode())
    return h.hexdigest()


def _hpp_module():
    os.environ["OST_DEPS_DIR"] = str(paths.DEPS_DIR)
    if str(PATCH_DIR) not in sys.path:
        sys.path.insert(0, str(PATCH_DIR))
    import _hpp
    return _hpp


def _hpp_state(image: str, client_build: str = "", accept: bool = False) -> str:
    try:
        return _hpp_module().state_token(image, client_build, accept)
    except Exception:       # noqa: BLE001 - a fingerprint must never break a start
        return ""


def ensure_patched(image: str, out_root: Path = ASSETS_ROOT) -> Optional[list[str]]:
    """Re-run the ramdisk patches when they changed since the image was patched (an
    OpenStacks update). Returns the patches applied, or None when nothing was needed.
    Only images patched by OpenStacks (manifest with a patch list) are touched."""
    out = out_root / image
    man_path = out / "manifest.json"
    if not man_path.exists():
        return None
    man = json.loads(man_path.read_text(encoding="utf-8"))
    src = man.get("source", {})
    if "patches" not in src or src.get("patch_fingerprint") == patch_fingerprint(
            image, str(src.get("client_build", "")), out_root):
        return None
    return repatch(image, out_root=out_root)


# -- 4. assets --------------------------------------------------------------------------
def read_vdi(path: Path, max_bytes: int) -> bytes:
    """Flatten the first max_bytes of a VirtualBox VDI (fixed or dynamic)."""
    with path.open("rb") as f:
        hdr = f.read(0x200)
        if struct.unpack_from("<I", hdr, 0x40)[0] != 0xBEDA107F:
            raise IOError(f"{path}: not a VDI image")
        off_blocks, off_data = struct.unpack_from("<II", hdr, 0x154)
        cb_disk = struct.unpack_from("<Q", hdr, 0x170)[0]
        cb_block, _, c_blocks = struct.unpack_from("<III", hdr, 0x178)
        f.seek(off_blocks)
        bmap = struct.unpack(f"<{c_blocks}I", f.read(4 * c_blocks))
        want = min(max_bytes, cb_disk)
        out = bytearray()
        for i in range((want + cb_block - 1) // cb_block):
            if bmap[i] >= 0xFFFFFFFE:
                out += bytes(cb_block)
            else:
                f.seek(off_data + bmap[i] * cb_block)
                out += f.read(cb_block)
    return bytes(out[:want])


def split_boot_disk(raw: bytes) -> tuple[bytes, bytes]:
    """fastboot.vdi: LBA0 BlueStacks loader, LBA1.. bzImage, then the initrd (gzip, size at
    MBR+0x1fa, exactly what BlueStacks' loader hands the kernel)."""
    bz = raw[SECTOR:]
    if bz[0x202:0x206] != b"HdrS":
        raise IOError("fastboot: no bzImage header at LBA1")
    setup_sects = bz[0x1F1] or 4
    syssize = struct.unpack_from("<I", bz, 0x1F4)[0] * 16
    klen = (1 + setup_sects) * SECTOR + syssize
    isize = struct.unpack_from("<I", raw, 0x1FA)[0]
    gz = raw.find(b"\x1f\x8b\x08", SECTOR + klen)
    if gz < 0 or gz - (SECTOR + klen) > 0x10000:
        raise IOError("fastboot: initramfs gzip not found after the kernel")
    initrd = raw[gz:gz + isize]
    d = zlib.decompressobj(16 + zlib.MAX_WBITS)
    d.decompress(initrd)
    if not d.eof:
        raise IOError("fastboot: initramfs gzip stream incomplete")
    return bz[:klen], initrd


def disk_args(root: str, data: Optional[str], data_fmt: str = "vhdx",
              root_snap: bool = True, data_snap: bool = False, root_fmt: str = "vpc") -> list[str]:
    """QEMU args for Root.vhd (sda) + the data disk (sdb), on the PIIX IDE controller.
    Nougat's 4.9 kernel has no ata_piix (BlueStacks uses AHCI there; QEMU's AHCI DMA
    returns garbage under WHPX), so its ramdisk is patched to bind ata_generic to the
    PIIX IDE controller instead (patches/all/05_nougat_ide.py)."""
    esc = lambda p: str(p).replace(",", ",,")
    s = lambda on: ",snapshot=on" if on else ""
    disks = [(root, root_fmt, root_snap)] + ([(data, data_fmt, data_snap)] if data else [])
    return [a for i, (f, fm, sn) in enumerate(disks) for a in
            ("-drive", f"file={esc(f)},format={fm},if=ide,index={i}{s(sn)}")]


def kernel_is_64bit(kernel: Path) -> bool:
    """bzImage xloadflags (0x236) bit 0 = XLF_KERNEL_64. Nougat32's kernel is 32-bit
    non-PAE: it can't use bstpgaipc's BAR2 above 4G (pgaipc_opts)."""
    try:
        with open(kernel, "rb") as f:
            hdr = f.read(0x240)
        return bool(struct.unpack_from("<H", hdr, 0x236)[0] & 1)
    except (OSError, struct.error):
        return True


def pgaipc_opts(kernel: Path) -> str:
    """Extra bstpgaipc options for this guest kernel."""
    return "" if kernel_is_64bit(kernel) else ",bar2-64=off"


def kernel_version(kernel: Path) -> tuple[int, int]:
    """(major, minor) from a bzImage's setup header (kernel_version string pointer at
    0x20E, relative to 0x200). (0, 0) if unreadable. Kernel 5.x images (Tiramisu64) use
    the newer bstinput touch protocol."""
    try:
        with open(kernel, "rb") as f:
            hdr = f.read(0x8000)
        ptr = struct.unpack_from("<H", hdr, 0x20E)[0] + 0x200
        ver = hdr[ptr:ptr + 32].split(b" ")[0].decode("ascii", "replace")
        major, minor = ver.split(".")[:2]
        return int(major), int(minor)
    except (OSError, ValueError, struct.error, IndexError):
        return (0, 0)


def uses_mt_touch(kernel: Path) -> bool:
    """Does this image's bstinput.ko take the multi-touch frame (type 5, bstvmsg touch-mt=on)
    instead of the 16-slot type 2? Read from the module itself (the ELF boot/bstmods/bstinput.ko
    in the ramdisk carries the `inpMtTouchDispatch` symbol): the kernel's version is no guide,
    5.22.296's Pie64 has a 4.19 kernel and type 5 only (NOTES 10aj.1). No readable ELF module
    (unusual ramdisk, renamed file): the old rule, kernel >= 5."""
    try:
        _hpp_module()                         # puts patches/ on sys.path
        from _lib import Ramdisk
        for name in ("initramfs.orig.bin", "initramfs.bin"):
            rd = kernel.parent / name
            if not rd.exists():
                continue
            data = Ramdisk.load(rd).read("boot/bstmods/bstinput.ko")
            if data[:4] == b"\x7fELF":
                return b"inpMtTouchDispatch" in data
    except Exception:       # noqa: BLE001 - not found / not a cpio: fall back
        pass
    return kernel_version(kernel)[0] >= 5


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _place(src: Path, dst: Path, move: bool) -> None:
    if dst.exists() and dst.stat().st_size == src.stat().st_size and not move and \
            dst.stat().st_mtime >= src.stat().st_mtime:
        return
    dst.unlink(missing_ok=True)
    if move:
        shutil.move(str(src), str(dst))
    else:
        shutil.copy2(src, dst)


def build_assets(src: Path, image: str, out_root: Path = ASSETS_ROOT, move: bool = False,
                 source: dict | None = None, progress: Optional[ProgressFn] = None,
                 files_from: Optional[Path] = None) -> Path:
    """src = an extracted download (staging) or an installed Engine/<Image> dir.
    move=True moves the big files out of a staging dir instead of copying.
    files_from: where Root.vhd, the blank Data disk and the oem files are taken from when that is
    not `src` (src then holds only the cut boot files; used for an installed BlueStacks, whose
    disks are copied and never touched)."""
    big = files_from or src
    out = out_root / image
    out.mkdir(parents=True, exist_ok=True)
    if progress:
        progress("assets", 0, 3)
    if (src / "initramfs.bin").exists() and (src / "kernel.bin").exists():
        # already cut (and possibly patched) by install_image
        for name in ("kernel.bin", "initramfs.bin", "initramfs.orig.bin"):
            if (src / name).exists():
                shutil.copy2(src / name, out / name)
    else:
        raw = read_vdi(src / "fastboot.vdi", 32 << 20)
        kernel, initrd = split_boot_disk(raw)
        (out / "kernel.bin").write_bytes(kernel)
        (out / "initramfs.bin").write_bytes(initrd)
        (out / "initramfs.orig.bin").write_bytes(initrd)
    if progress:
        progress("assets", 1, 3)
    _place(big / "Root.vhd", out / "Root.vhd", move)
    # blank /data: Data_orig.vhdx in an installed engine dir, Data.vhdx in a download
    for name in ("Data_orig.vhdx", "Data.vhdx"):
        if (big / name).exists() and not (name == "Data.vhdx" and not source):
            _place(big / name, out / "Data_template.vhdx", move)
            break
    for extra in (f"oem_{image}.cfg", "Android.bstk.in"):
        if (big / extra).exists():
            shutil.copy2(big / extra, out / extra)
    if progress:
        progress("assets", 2, 3)
    man = {"image": image, "android": _android_of(image), "source": source or {"from": str(src)},
           "created": time.strftime("%Y-%m-%d %H:%M:%S"),
           "files": {p.name: _sha256(p) for p in sorted(out.iterdir())
                     if p.is_file() and p.name != "manifest.json"}}
    (out / "manifest.json").write_text(json.dumps(man, indent=2), encoding="utf-8")
    if progress:
        progress("assets", 3, 3)
    return out


def _android_of(image: str) -> str:
    try:
        return image_info(image).android
    except KeyError:
        return "?"


# -- all stages -------------------------------------------------------------------------
def install_image(name: str, progress: Optional[ProgressFn] = None,
                  cancel: Optional[Callable[[], bool]] = None, keep_download: bool = False,
                  out_root: Path = ASSETS_ROOT, build: str = "") -> Path:
    """download -> extract -> patch -> assets/<Image>/. Returns the asset dir.
    Raises netpolicy.OfflineError (before any request) when image downloads are off."""
    info = image_info(name, build)
    netpolicy.check("images")
    exe = download(info, progress=progress, cancel=cancel)
    return _install_from_exe(info, exe, progress, cancel, out_root,
                             delete_exe=not keep_download, origin="download")


def _install_from_exe(info: ImageInfo, exe: Path, progress, cancel, out_root: Path,
                      delete_exe: bool, origin: str) -> Path:
    """extract -> patch -> assets for a verified installer file (downloaded, or the user's own)."""
    name = info.name
    staging = CACHE_DIR / f"{name}.staging"
    extract(exe, staging, progress=progress, cancel=cancel)
    cut_boot_files(staging)
    pinfo: dict = {}
    patches = apply_patches(staging, name, progress=progress, client_build=info.build, info=pinfo)
    src = {"from": origin, "url": info.url, "client_build": info.build,
           "md5": info.md5, "patches": patches,
           "patch_fingerprint": patch_fingerprint(name, info.build, hpp_state=pinfo.get("hpp_state"))}
    if pinfo.get("notes"):
        src["notes"] = pinfo["notes"]
    if origin == "file":
        src["file"] = exe.name
    out = build_assets(staging, name, out_root=out_root, move=True, source=src,
                       progress=progress)
    shutil.rmtree(staging, ignore_errors=True)
    if delete_exe:
        exe.unlink(missing_ok=True)
    return out


# -- images without the internet (NOTES 10aq) ----------------------------------------------------
def identify_installer(path: Path, want: str = "",
                       progress: Optional[ProgressFn] = None,
                       cancel: Optional[Callable[[], bool]] = None) -> ImageInfo:
    """Which catalog entry is this downloaded installer? Matches the size first (cheap), then the
    md5 of the whole file. Raises ValueError with a plain reason when it is none of them (or not
    `want`, when given)."""
    path = Path(path)
    if not path.is_file():
        raise ValueError(f"{path} is not a file")
    size = path.stat().st_size
    cands = [ImageInfo(n, a, sz, md5, b)
             for b in _builds_newest_first()
             for n, (a, sz, md5) in CLIENT_BUILDS[b]["images"].items()
             if sz == size and (not want or n == want)]
    if not cands:
        other = [n for b in CLIENT_BUILDS for n, (_a, sz, _m) in CLIENT_BUILDS[b]["images"].items()
                 if sz == size]
        if other and want:
            raise ValueError(f"this file is the {other[0]} image, not {want}")
        raise ValueError(f"{path.name} is not a BlueStacks image installer OpenStacks knows "
                         f"(its size, {size:,} bytes, matches none of the images).")
    h = hashlib.md5()
    done = 0
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(8 << 20), b""):
            _check(cancel)
            h.update(chunk)
            done += len(chunk)
            if progress:
                progress("verify", done, size)
    for c in cands:
        if c.md5 == h.hexdigest():
            return c
    raise ValueError(f"{path.name} has the size of {cands[0].name} but its checksum "
                     f"({h.hexdigest()}) does not match: the download is damaged or changed.")


def install_from_file(path: Path, want: str = "", progress: Optional[ProgressFn] = None,
                      cancel: Optional[Callable[[], bool]] = None,
                      out_root: Path = ASSETS_ROOT) -> Path:
    """install_image without the download: the user's own copy of BlueStacks' image installer
    (`images.download_hint` says where to get it). Checked against the catalog; the file is
    left where it is. Works with every network switch off."""
    info = identify_installer(path, want, progress, cancel)
    return _install_from_exe(info, Path(path), progress, cancel, out_root,
                             delete_exe=False, origin="file")


def bluestacks_engine_dir() -> Optional[Path]:
    """C:/ProgramData/BlueStacks_nxt/Engine (Windows), or $OST_BLUESTACKS_ENGINE; None if absent."""
    env = os.environ.get("OST_BLUESTACKS_ENGINE")
    if env:
        p = Path(env)
    elif paths.WINDOWS:
        p = Path(os.environ.get("ProgramData", r"C:\ProgramData")) / "BlueStacks_nxt" / "Engine"
    else:
        return None
    return p if p.is_dir() else None


def bluestacks_images(engine: Optional[Path] = None) -> list[str]:
    """Image names an installed BlueStacks has the files for (Engine/<Image>/Root.vhd + fastboot.vdi)
    that are in our catalog."""
    engine = engine or bluestacks_engine_dir()
    if engine is None:
        return []
    known = {i.name for i in catalog()}
    return sorted(d.name for d in engine.iterdir()
                  if d.name in known and (d / "Root.vhd").is_file() and (d / "fastboot.vdi").is_file())


def bluestacks_client_build() -> str:
    """The installed BlueStacks' version when it is one of CLIENT_BUILDS ("" otherwise): decides
    which hotfix lib the image may get."""
    if not paths.WINDOWS:
        return ""
    try:
        import ctypes
        from ctypes import wintypes
        exe = os.path.join(os.environ.get("ProgramFiles", r"C:\Program Files"), "BlueStacks_nxt",
                           "HD-Player.exe")
        ver = ctypes.windll.version
        n = ver.GetFileVersionInfoSizeW(exe, None)
        if not n:
            return ""
        buf = ctypes.create_string_buffer(n)
        ver.GetFileVersionInfoW(exe, 0, n, buf)
        p, ln = ctypes.c_void_p(), wintypes.UINT()
        if not ver.VerQueryValueW(buf, "\\", ctypes.byref(p), ctypes.byref(ln)):
            return ""
        v = (ctypes.c_uint32 * 13).from_address(p.value)
        text = f"{v[2] >> 16}.{v[2] & 0xFFFF}.{v[3] >> 16}.{v[3] & 0xFFFF}"
        return text if text in CLIENT_BUILDS else ""
    except Exception:       # noqa: BLE001 - unknown is fine
        return ""


def install_from_bluestacks(name: str, engine: Optional[Path] = None,
                            progress: Optional[ProgressFn] = None,
                            cancel: Optional[Callable[[], bool]] = None,
                            out_root: Path = ASSETS_ROOT) -> Path:
    """Build assets/<name>/ from an installed BlueStacks' Engine/<name>/ (copy, never move; the
    BlueStacks folder is only read), then patch it like a downloaded one. Windows only."""
    engine = engine or bluestacks_engine_dir()
    if engine is None or name not in bluestacks_images(engine):
        raise RuntimeError(f"{name}: no installed BlueStacks image found"
                           + (f" in {engine}" if engine else ""))
    src_dir = engine / name
    build = bluestacks_client_build()
    staging = CACHE_DIR / f"{name}.staging"
    shutil.rmtree(staging, ignore_errors=True)
    staging.mkdir(parents=True)
    try:
        _check(cancel)
        if progress:
            progress("unpack", 0, 1)
        kernel, initrd = split_boot_disk(read_vdi(src_dir / "fastboot.vdi", 32 << 20))
        (staging / "kernel.bin").write_bytes(kernel)
        (staging / "initramfs.bin").write_bytes(initrd)
        (staging / "initramfs.orig.bin").write_bytes(initrd)
        pinfo: dict = {}
        patches = apply_patches(staging, name, progress=progress, client_build=build, info=pinfo)
        src = {"from": "bluestacks_install", "path": str(src_dir), "client_build": build,
               "patches": patches,
               "patch_fingerprint": patch_fingerprint(name, build, hpp_state=pinfo.get("hpp_state"))}
        if pinfo.get("notes"):
            src["notes"] = pinfo["notes"]
        _check(cancel)
        return build_assets(staging, name, out_root=out_root, move=False, source=src,
                            progress=progress, files_from=src_dir)
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def pending_online_fixes(out_root: Path = ASSETS_ROOT) -> dict[str, list[str]]:
    """Installed images whose patching skipped something because the network was off
    ({image: [note, ...]}), for the "apply it now" notice once downloads are allowed again."""
    out: dict[str, list[str]] = {}
    if not out_root.exists():
        return out
    for d in sorted(out_root.iterdir()):
        try:
            man = json.loads((d / "manifest.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        notes = (man.get("source") or {}).get("notes") or []
        if notes:
            out[d.name] = [str(n) for n in notes]
    return out


def cut_boot_files(d: Path) -> None:
    """kernel.bin + initramfs.bin (+ an untouched initramfs.orig.bin) from d/fastboot.vdi,
    so patches can edit the boot ramdisk before the assets are built."""
    kernel, initrd = split_boot_disk(read_vdi(d / "fastboot.vdi", 32 << 20))
    (d / "kernel.bin").write_bytes(kernel)
    (d / "initramfs.bin").write_bytes(initrd)
    (d / "initramfs.orig.bin").write_bytes(initrd)


class _RepatchLock:
    """One re-patch per image at a time (two instances of an image starting together, or the
    CLI next to the app): an O_EXCL lock file in the asset dir holding a random token; a lock
    older than 15 minutes is stale (a crashed run) and removed under an O_EXCL `.takeover`
    guard file, re-checking staleness under it. Release only removes a lock that still has
    our token."""

    STALE = 900

    def __init__(self, out: Path):
        self.path = out / ".repatch.lock"
        self.token = f"{os.getpid()}:{uuid.uuid4().hex}"

    def _create(self) -> bool:
        try:
            fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            return False
        try:
            os.write(fd, self.token.encode())
        except BaseException:
            os.close(fd)
            self.path.unlink(missing_ok=True)       # never leave an empty lock behind
            raise
        os.close(fd)
        return True

    def _take_over_stale(self) -> bool:
        """Remove a stale lock. Serialised by an O_EXCL `.takeover` file and re-checked under it,
        so a lock that a faster taker has just replaced by a fresh one is never removed."""
        guard = self.path.with_name(".repatch.lock.takeover")
        try:
            if time.time() - guard.stat().st_mtime > 60:      # a crashed taker
                guard.unlink(missing_ok=True)
        except OSError:
            pass
        try:
            os.close(os.open(guard, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
        except OSError:
            return False
        try:
            if time.time() - self.path.stat().st_mtime > self.STALE:
                self.path.unlink(missing_ok=True)
                return True
        except OSError:
            return True         # it vanished meanwhile: retry the create
        finally:
            guard.unlink(missing_ok=True)
        return False

    def __enter__(self):
        for _ in range(3):
            if self._create():
                return self
            try:
                if self._take_over_stale():
                    continue
            except OSError:
                continue
            raise RuntimeError(f"{self.path.parent.name}: another re-patch is running")
        raise RuntimeError(f"{self.path.parent.name}: cannot take the re-patch lock")

    def __exit__(self, *exc):
        try:
            if self.path.read_text() == self.token:
                self.path.unlink(missing_ok=True)
        except OSError:
            pass


def repatch(image: str, out_root: Path = ASSETS_ROOT,
            progress: Optional[ProgressFn] = None, refresh: bool = False,
            accept_new_lib: bool = False) -> list[str]:
    """Re-run the patches on an installed image from its pristine ramdisk (no download).
    Patches that edit Root.vhd are not re-applied here (only ramdisk-level patches).
    One at a time per image (lock file); the ramdisk is replaced by a rename."""
    out = out_root / image
    with _RepatchLock(out):
        orig = out / "initramfs.orig.bin"
        if not orig.exists():
            # assets made before patching existed: the current ramdisk is the original
            data = (out / "initramfs.bin").read_bytes()
            if b"/boot/ost/ost_boot.sh" in __import__("gzip").decompress(data):
                raise RuntimeError(f"{image}: no initramfs.orig.bin and the ramdisk is already "
                                   "patched; re-run prepare_assets for this image")
            orig.write_bytes(data)
        build = manifest_build(image, out_root)
        work = CACHE_DIR / f"{image}.repatch"
        shutil.rmtree(work, ignore_errors=True)
        work.mkdir(parents=True)
        for name in ("kernel.bin", f"oem_{image}.cfg", "Android.bstk.in"):
            if (out / name).exists():
                shutil.copy2(out / name, work / name)
        shutil.copy2(orig, work / "initramfs.bin")
        pinfo: dict = {}
        patches = apply_patches(work, image, progress=progress, refresh=refresh,
                                client_build=build, accept_new_lib=accept_new_lib, info=pinfo)
        tmp = out / "initramfs.bin.new"
        shutil.copy2(work / "initramfs.bin", tmp)
        os.replace(tmp, out / "initramfs.bin")
        shutil.rmtree(work, ignore_errors=True)
        man_path = out / "manifest.json"
        man = json.loads(man_path.read_text(encoding="utf-8")) if man_path.exists() else {}
        man.setdefault("source", {})["patches"] = patches
        if pinfo.get("notes"):
            man["source"]["notes"] = pinfo["notes"]
        else:
            man["source"].pop("notes", None)
        man["source"]["patch_fingerprint"] = patch_fingerprint(image, build, out_root,
                                                              accept=FOLLOW_LIB_UPDATES or accept_new_lib,
                                                              hpp_state=pinfo.get("hpp_state"))
        man["patched"] = time.strftime("%Y-%m-%d %H:%M:%S")
        man.setdefault("files", {})["initramfs.bin"] = _sha256(out / "initramfs.bin")
        man_path.write_text(json.dumps(man, indent=2), encoding="utf-8")
        return patches


def _cli_progress(stage: str, done: int, total: int) -> None:
    pct = 100 * done / total if total else 100
    sys.stdout.write(f"\r  {stage:<12} {pct:5.1f}%  ({done >> 20} / {total >> 20} MiB)   ")
    sys.stdout.flush()
    if done >= total:
        sys.stdout.write("\n")
