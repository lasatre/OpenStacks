"""Moving files between the host and Android: through the shared folder when the guest
has it mounted, otherwise over adb (NOTES 10ab, docs/re/storage_spec.md section 5).

The shared folder (instance setting ``shared_folder``) is mounted by the image at
``/mnt/windows/BstSharedFolder``. Android's gallery and file pickers do not look there
(MediaStore does not index /mnt, and mountsf drops a .nomedia), so an import still ends
in /sdcard; the share only replaces the slow adb transfer, the way BlueStacks' own
"Import from Windows" works:

  import: host files -> <share>/Bst-<ms>/ (hard link, else copy) -> guest ``cp`` into
          /sdcard/... -> media scan -> the staging folder is removed
  export: guest ``cp`` into /mnt/windows/BstSharedFolder/Bst-<ms>/ -> host moves the
          files to the chosen folder -> the staging folder is removed

The staging folder doubles as the check that the guest's mount is this host folder (a
setting changed while the instance runs only applies after a restart). Every failure
of the share path falls back to adb push / pull.

No Qt here: the player and the Files window call these from worker threads, and
selftest exercises them headlessly.
"""
from __future__ import annotations

import mimetypes
import os
import posixpath
import shlex
import shutil
import time
from pathlib import Path
from typing import Callable, Iterable, Optional

from .adb import Adb, AdbError

SHARE_NAME = "BstSharedFolder"
GUEST_SHARE = "/mnt/windows/" + SHARE_NAME

# where imported files land, by type (gallery: an "OpenStacks" album)
DEST_IMAGES = "/sdcard/Pictures/OpenStacks"
DEST_VIDEO = "/sdcard/Movies/OpenStacks"
DEST_AUDIO = "/sdcard/Music"
DEST_OTHER = "/sdcard/Download"


class ShareUnavailable(Exception):
    """The share cannot be used right now (not configured, not mounted, read-only...)."""


def import_dest(path: str | os.PathLike) -> str:
    """Guest folder an imported file goes to, by its type."""
    if Path(path).is_dir():
        return DEST_OTHER
    mt, _ = mimetypes.guess_type(str(path))
    mt = mt or ""
    if mt.startswith("image/"):
        return DEST_IMAGES
    if mt.startswith("video/"):
        return DEST_VIDEO
    if mt.startswith("audio/"):
        return DEST_AUDIO
    return DEST_OTHER


def _link_or_copy(src: Path, dst: Path) -> str:
    """Hard link when src and the share are on the same volume, else copy. Returns how."""
    try:
        os.link(src, dst)
        return "link"
    except OSError:
        shutil.copy2(src, dst)
        return "copy"


def _stage_tree(src: Path, dst: Path) -> None:
    """Copy a folder into the staging area, hard-linking files where possible."""
    def copy_fn(s, d):
        _link_or_copy(Path(s), Path(d))
        return d
    shutil.copytree(src, dst, copy_function=copy_fn)


def _q(p: str) -> str:
    return shlex.quote(p)


class SharedFolder:
    """The instance's shared folder as seen from both sides."""

    def __init__(self, adb: Adb, host_folder: str, log: Optional[Callable[[str], None]] = None):
        self.adb = adb
        self.host = Path(host_folder) if host_folder else None
        self.log = log or (lambda s: None)

    def guest_mount(self) -> Optional[str]:
        """'rw' / 'ro' when the guest has the share mounted, else None."""
        try:
            out = self.adb.shell("cat", "/proc/mounts", timeout=15)
        except AdbError:
            return None
        for line in out.splitlines():
            f = line.split()
            if len(f) >= 4 and f[1] == GUEST_SHARE and f[2] == "vboxsf":
                return "ro" if "ro" in f[3].split(",") else "rw"
        return None

    def _stage(self, need_guest_write: bool = False) -> tuple[Path, str]:
        """Create <share>/Bst-<ms>/ and check that the guest sees it there."""
        if self.host is None or not self.host.is_dir():
            raise ShareUnavailable("no shared folder configured / folder missing")
        mode = self.guest_mount()
        if mode is None:
            raise ShareUnavailable("the guest has not mounted the shared folder "
                                   "(restart the instance after changing the setting)")
        if need_guest_write and mode != "rw":
            raise ShareUnavailable("the shared folder is read-only")
        name = f"Bst-{int(time.time() * 1000)}"
        hdir = self.host / name
        hdir.mkdir()
        gdir = f"{GUEST_SHARE}/{name}"
        try:     # (echo, not the exit status: old adbd shells do not return it)
            ok = "OST_YES" in self.adb.shell("sh", "-c", f"test -d {_q(gdir)} && echo OST_YES",
                                             timeout=15)
        except AdbError:
            ok = False
        if not ok:
            shutil.rmtree(hdir, ignore_errors=True)
            raise ShareUnavailable("the guest's mount is not this folder "
                                   "(restart the instance after changing the setting)")
        return hdir, gdir

    # -- host -> guest ---------------------------------------------------------------
    def push(self, items: Iterable[str], dest_for: Callable[[str], str]) -> list[str]:
        """Copy host files/folders into the guest via the share; returns the guest paths
        of the copied files (folders expanded)."""
        items = [str(p) for p in items]
        hdir, gdir = self._stage()
        try:
            how = set()
            plan: list[tuple[str, str, str]] = []      # (staged name, guest dest dir, kind)
            for i, p in enumerate(items):
                src = Path(p)
                # one sub-folder per item keeps equal names from colliding
                slot = hdir / str(i)
                slot.mkdir()
                if src.is_dir():
                    _stage_tree(src, slot / src.name)
                    how.add("tree")
                else:
                    how.add(_link_or_copy(src, slot / src.name))
                plan.append((f"{i}/{src.name}", dest_for(p), "dir" if src.is_dir() else "file"))
            self.log(f"staged {len(items)} item(s) in {hdir.name} ({'/'.join(sorted(how))})")
            script = []
            for staged, dest, _kind in plan:
                script.append(f"mkdir -p {_q(dest)} && cp -r {_q(gdir + '/' + staged)} "
                              f"{_q(dest + '/')}")
            out = self.adb.shell("sh", "-c", " && ".join(script) + " && echo OST_OK",
                                 timeout=3600)
            if "OST_OK" not in out:
                raise AdbError(out.strip()[-300:])
            return self._guest_files([posixpath.join(d, posixpath.basename(s))
                                      for s, d, _k in plan])
        finally:
            shutil.rmtree(hdir, ignore_errors=True)

    def _guest_files(self, paths: list[str]) -> list[str]:
        """Expand guest folders into the files inside (for the media scan)."""
        files: list[str] = []
        for p in paths:
            try:
                out = self.adb.shell("find", p, "-type", "f", timeout=60)
                files += [l.strip() for l in out.splitlines() if l.strip().startswith("/")]
            except AdbError:
                files.append(p)
        return files

    # -- guest -> host -------------------------------------------------------------------
    def pull(self, remotes: Iterable[str], local_dir: str) -> list[Path]:
        """Copy guest files/folders into local_dir via the share."""
        remotes = list(remotes)
        hdir, gdir = self._stage(need_guest_write=True)
        try:
            script = [f"cp -r {_q(r)} {_q(gdir + '/')}" for r in remotes]
            out = self.adb.shell("sh", "-c", " && ".join(script) + " && echo OST_OK",
                                 timeout=3600)
            if "OST_OK" not in out:
                raise AdbError(out.strip()[-300:])
            dest = Path(local_dir)
            dest.mkdir(parents=True, exist_ok=True)
            done = []
            for r in remotes:
                name = posixpath.basename(r.rstrip("/"))
                src = hdir / name
                target = _unique(dest / name)
                shutil.move(str(src), str(target))
                done.append(target)
            return done
        finally:
            shutil.rmtree(hdir, ignore_errors=True)


def _unique(p: Path) -> Path:
    """p, or "name (2).ext" etc. if p exists (never overwrite the user's files)."""
    if not p.exists():
        return p
    for i in range(2, 10000):
        q = p.with_name(f"{p.stem} ({i}){p.suffix}")
        if not q.exists():
            return q
    return p


def _scan(adb: Adb, files: list[str]) -> None:
    for f in files:
        if f.startswith(("/sdcard", "/storage")):
            adb.media_scan(f)


def import_files(adb: Adb, host_folder: str, paths: list[str],
                 log: Optional[Callable[[str], None]] = None) -> str:
    """Import host files so gallery/file pickers see them (images -> Pictures/OpenStacks,
    videos -> Movies/OpenStacks, audio -> Music, the rest -> Download). Returns a summary."""
    log = log or (lambda s: None)
    paths = [p for p in paths if os.path.exists(p)]
    if not paths:
        return "nothing to import"
    t0 = time.monotonic()
    try:
        files = SharedFolder(adb, host_folder, log).push(paths, import_dest)
        via = "shared folder"
    except (ShareUnavailable, OSError, AdbError) as e:
        log(f"shared folder not used ({e}); copying over adb")
        files = []
        for p in paths:
            dest = import_dest(p)
            adb.mkdir(dest)
            adb.push(p, dest + "/")
            name = posixpath.join(dest, os.path.basename(p))
            files += SharedFolder(adb, "", log)._guest_files([name]) if os.path.isdir(p) \
                else [name]
        via = "adb"
    _scan(adb, files)
    dests = sorted({import_dest(p) for p in paths})
    return (f"imported {len(paths)} item(s) ({len(files)} file(s)) via {via} in "
            f"{time.monotonic() - t0:.1f}s to {', '.join(dests)}")


def upload(adb: Adb, host_folder: str, paths: list[str], dest: str,
           log: Optional[Callable[[str], None]] = None) -> str:
    """Files-window upload into one guest folder: share first, adb as the fallback."""
    log = log or (lambda s: None)
    paths = [p for p in paths if os.path.exists(p)]
    try:
        files = SharedFolder(adb, host_folder, log).push(paths, lambda _p: dest)
        via = "shared folder"
    except (ShareUnavailable, OSError, AdbError) as e:
        log(f"shared folder not used ({e}); copying over adb")
        files = []
        for p in paths:
            adb.push(p, dest + "/")
            if os.path.isfile(p):
                files.append(posixpath.join(dest, os.path.basename(p)))
        via = "adb"
    _scan(adb, files)
    return f"uploaded {len(paths)} item(s) to {dest} via {via}"


def export_files(adb: Adb, host_folder: str, remotes: list[str], local_dir: str,
                 log: Optional[Callable[[str], None]] = None, read_only: bool = False) -> str:
    """Copy guest files/folders to a host folder: share first, adb pull as the fallback.
    read_only: the share was attached read-only (the guest still mounts it "rw": mountsf
    only falls back to ro when the rw mount fails), so go straight to adb."""
    log = log or (lambda s: None)
    t0 = time.monotonic()
    try:
        if read_only:
            raise ShareUnavailable("the shared folder is read-only")
        SharedFolder(adb, host_folder, log).pull(remotes, local_dir)
        via = "shared folder"
    except (ShareUnavailable, OSError, AdbError) as e:
        log(f"shared folder not used ({e}); copying over adb")
        for r in remotes:
            adb.pull(r, local_dir)
        via = "adb"
    return (f"exported {len(remotes)} item(s) to {local_dir} via {via} in "
            f"{time.monotonic() - t0:.1f}s")
