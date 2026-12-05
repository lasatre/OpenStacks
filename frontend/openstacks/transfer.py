"""Moving files between the host and Android: through the shared folder when the guest
has it mounted, otherwise over adb (NOTES 10ab, docs/re/storage_spec.md section 5).

The shared folder (instance setting ``shared_folder``) is mounted by the image at
``/mnt/windows/BstSharedFolder``. Android's gallery and file pickers do not look there
(MediaStore does not index /mnt, and mountsf drops a .nomedia), so an import still ends
in /sdcard; the share only replaces the slow adb transfer, the way BlueStacks' own
"Import from Windows" works:

  import: host files are COPIED (never hard-linked: the share is writable by the guest,
          and a link would let it change the user's original) into
          <share>/Bst-<ms>-<rand>/<n>/, the guest copies each item to Pictures/OpenStacks,
          Movies/OpenStacks, Music or Download under a free name ("x (1).jpg" like
          Android), then a media scan
  export: the guest copies each item into <share>/Bst-.../<n>/, the host moves it into the
          chosen folder under a free name (never overwriting)

Each item is handled on its own: an item that fails through the share is retried over
adb, items already done are not redone. The staging folder doubles as the check that the
guest's mount is this host folder (a setting changed while the instance runs only applies
after a restart); it is removed afterwards (read-only copies included), and staging
folders older than an hour (a crash) are swept on the next use.

No Qt here: the player and the Files window call these from worker threads, and
selftest exercises the host-side parts headlessly.
"""
from __future__ import annotations

import errno
import json
import mimetypes
import os
import posixpath
import re
import secrets
import shlex
import shutil
import stat
import sys
import tempfile
import time
import urllib.parse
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

# our staging folders only: Bst-<13-digit ms>-<8 hex>, with MARKER inside. BlueStacks' own
# Bst-<ms> folders and anything a user named Bst-... are never swept.
STAGE_RE = re.compile(r"^Bst-\d{13}-[0-9a-f]{8}$")
MARKER = ".openstacks-staging"
STALE_AFTER_S = 3600

_WIN_DEVICES = ({"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$", "CLOCK$"}
                | {f"{p}{n}" for p in ("COM", "LPT") for n in "0123456789\u00b9\u00b2\u00b3"})


def host_name_ok(name: str) -> bool:
    """A guest file name is usable as ONE host path component: no separators of either
    kind, no "."/"..", no control characters; on Windows hosts also no drive/stream colon,
    wildcards, trailing dot/space or device names (the rules shfl_win_name_ok applies the
    other way). Export refuses names that fail instead of joining them onto a host path."""
    if not name or name in (".", "..") or "/" in name or "\\" in name or "\0" in name:
        return False
    if any(ord(c) < 32 or ord(c) == 127 for c in name):
        return False
    if sys.platform == "win32":
        if any(c in ':*?"<>|' for c in name) or name[-1] in ". ":
            return False
        if name.split(".")[0].rstrip(" ").upper() in _WIN_DEVICES:
            return False
    return True


def host_name_problem(name: str) -> str:
    """Why a guest file name cannot be one host path component ("" when it can), for
    messages (NOTES 10af.9). Same rules as host_name_ok."""
    if host_name_ok(name):
        return ""
    if not name or name in (".", ".."):
        return "not a file name"
    if "/" in name or "\\" in name:
        return "contains a slash or backslash"
    if any(ord(c) < 32 or ord(c) == 127 for c in name):
        return "contains control characters"
    if sys.platform == "win32":
        if any(c in ':*?"<>|' for c in name):
            return 'contains a character Windows does not allow (: * ? " < > |)'
        if name[-1] in ". ":
            return "ends with a dot or a space, which Windows drops"
        return "a name Windows reserves for devices (CON, NUL, COM1, ...)"
    return "not usable here"


def _child_of(src: Path, parent: Path) -> bool:
    """src is a direct entry of parent (lexically) and not a link or junction."""
    if os.path.dirname(os.path.abspath(src)) != os.path.abspath(parent):
        return False
    try:
        st = os.lstat(src)
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode):
        return False
    isj = getattr(os.path, "isjunction", None)
    return not (isj and isj(src))

Log = Optional[Callable[[str], None]]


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


def _q(p: str) -> str:
    return shlex.quote(p)


def rmtree(path: Path) -> None:
    """Remove a tree, read-only files and folders included: on a failure, add the owner's
    write bit to the entry and its folder (only inside the tree, never above its root,
    never through a link) and retry."""
    root = os.path.abspath(path)

    def again(func, p, _exc):
        try:
            for q in (p, os.path.dirname(p)):
                q = os.path.abspath(q)
                if q != root and not q.startswith(root + os.sep):
                    continue
                st = os.lstat(q)
                if stat.S_ISLNK(st.st_mode):
                    continue
                os.chmod(q, stat.S_IMODE(st.st_mode) | stat.S_IWUSR)
            func(p)
        except OSError:
            pass
    if not os.path.lexists(path):
        return
    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=again)
    else:
        shutil.rmtree(path, onerror=again)


def _copy_item(src: Path, dst: Path) -> None:
    """A real copy (never a hard link) of a file or folder."""
    if src.is_dir():
        shutil.copytree(src, dst, copy_function=shutil.copy2)
    else:
        shutil.copy2(src, dst)


def _name_candidates(name: str, is_dir: bool):
    """name, then "name (2)" / "stem (2).ext" ... (folder names keep their dots)."""
    yield name
    if is_dir:
        stem, ext = name, ""
    else:
        stem, ext = os.path.splitext(name)
        if not stem:                      # ".bashrc"
            stem, ext = name, ""
    for i in range(2, 100000):
        yield f"{stem} ({i}){ext}"


def place(src: Path, dest_dir: Path) -> Path:
    """Move src (file or folder) into dest_dir under a name nobody has: the target is
    reserved atomically first (O_EXCL create / mkdir), so an existing file is never
    replaced, even by a concurrent writer."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    is_dir = src.is_dir()
    for name in _name_candidates(src.name, is_dir):
        cand = dest_dir / name
        try:
            if is_dir:
                os.mkdir(cand)
            else:
                os.close(os.open(cand, os.O_CREAT | os.O_EXCL | os.O_WRONLY
                                 | getattr(os, "O_BINARY", 0)))
        except FileExistsError:
            continue
        if is_dir:
            for child in list(src.iterdir()):
                shutil.move(str(child), str(cand / child.name))
            rmtree(src)
        else:
            try:
                os.replace(src, cand)                 # same volume: rename onto our file
            except OSError:
                shutil.copy2(src, cand)               # another volume: fill our file
                os.unlink(src)
        return cand
    raise OSError(f"no free name for {src.name} in {dest_dir}")


def _guest_unique_script(dest: str, name: str, is_dir: bool, action: str, marker: str) -> str:
    """Shell that picks a free name in the guest folder ("x (1).jpg", as Android names it),
    runs `action` with $t set to it and prints <marker><path> on success."""
    if is_dir:
        stem, ext = name, ""
    else:
        stem, ext = os.path.splitext(name)
        if not stem:
            stem, ext = name, ""
    return (f"d={_q(dest)}; mkdir -p \"$d\" || exit 1; t=\"$d\"/{_q(name)}; i=1; "
            f"while [ -e \"$t\" ] || [ -L \"$t\" ]; do t=\"$d\"/{_q(stem)}\" ($i)\"{_q(ext)}; "
            f"i=$((i+1)); done; {action} && echo \"{marker}$t\"")


def _marker() -> str:
    return "OST_" + secrets.token_hex(6) + ":"


def _parse_marker(out: str, marker: str) -> Optional[str]:
    for line in out.splitlines():
        line = line.rstrip("\r")
        if line.startswith(marker):
            return line[len(marker):]
    return None


class SharedFolder:
    """The instance's shared folder as seen from both sides."""

    def __init__(self, adb: Adb, host_folder: str, log: Log = None):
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

    def sweep(self) -> None:
        """Remove our staging folders left behind (a crash): name Bst-<ms>-<hex> AND our
        marker inside, not touched for an hour (the marker is the heartbeat, so a folder
        another instance or front-end is still using is kept)."""
        if self.host is None:
            return
        try:
            entries = list(self.host.iterdir())
        except OSError:
            return
        now = time.time()
        for e in entries:
            try:
                m = e / MARKER
                if STAGE_RE.match(e.name) and e.is_dir() and not e.is_symlink() and \
                        m.is_file() and now - m.stat().st_mtime > STALE_AFTER_S:
                    rmtree(e)
                    self.log(f"removed stale staging folder {e.name}")
            except OSError:
                pass

    def stage(self, need_guest_write: bool = False) -> tuple[Path, str]:
        """Create <share>/Bst-<ms>-<rand>/ and check that the guest sees it there."""
        if self.host is None or not self.host.is_dir():
            raise ShareUnavailable("no shared folder configured / folder missing")
        mode = self.guest_mount()
        if mode is None:
            raise ShareUnavailable("the guest has not mounted the shared folder "
                                   "(restart the instance after changing the setting)")
        if need_guest_write and mode != "rw":
            raise ShareUnavailable("the shared folder is read-only")
        self.sweep()
        name = f"Bst-{int(time.time() * 1000)}-{secrets.token_hex(4)}"
        hdir = self.host / name
        hdir.mkdir()
        heartbeat(hdir)
        gdir = f"{GUEST_SHARE}/{name}"
        mark = _marker()
        try:     # (echo, not the exit status: old adbd shells do not return it)
            ok = mark in self.adb.shell("sh", "-c", f"test -d {_q(gdir)} && echo {mark}",
                                        timeout=15)
        except AdbError:
            ok = False
        if not ok:
            rmtree(hdir)
            raise ShareUnavailable("the guest's mount is not this folder "
                                   "(restart the instance after changing the setting)")
        return hdir, gdir


def heartbeat(hdir: Path) -> None:
    """Write/refresh the staging marker (sweep() keeps folders touched within the hour)."""
    try:
        (hdir / MARKER).write_text(str(os.getpid()), encoding="ascii")
    except OSError:
        pass


def _guest_files(adb: Adb, paths: list[str]) -> list[str]:
    """Expand guest folders into the files inside (for the media scan)."""
    files: list[str] = []
    for p in paths:
        try:
            out = adb.shell("find", p, "-type", "f", timeout=60)
            files += [l.strip() for l in out.splitlines() if l.strip().startswith("/")]
        except AdbError:
            files.append(p)
    return files


def media_scan(adb: Adb, files: list[str]) -> None:
    """Tell MediaStore about files under /sdcard: one shell for all of them, file:// URIs
    percent-encoded (a name with # % ? or spaces is otherwise cut or mangled)."""
    files = [f for f in files if f.startswith(("/sdcard", "/storage"))]
    for i in range(0, len(files), 40):
        cmds = ["am broadcast -a android.intent.action.MEDIA_SCANNER_SCAN_FILE -d "
                + _q("file://" + urllib.parse.quote(f, safe="/")) + " >/dev/null"
                for f in files[i:i + 40]]
        try:
            adb.shell("sh", "-c", "; ".join(cmds), timeout=120)
        except AdbError:
            pass


AGENT_IMPORT = 0x419            # gcall opcodes of Android 13's BstCommandProcessor agent
AGENT_EXPORT = 0x41a
AGENT_JSON_MAX = 3000           # a gcall message is at most 4 KiB, base64 not counted here
AgentCall = Callable[[int, dict], Optional[dict]]   # (opcode, request) -> result JSON or None


def _agent_import_one(adb: Adb, agent: AgentCall, stage_name: str, idx: int, p: Path,
                      dest: str, log) -> Optional[str]:
    """Android 13: the guest's own agent copies the staged item out of the share (gcall 0x419,
    as system, no adb copy). The agent overwrites an existing file, so the free name is
    chosen first, exactly as the adb route does (one small adb call), and the agent is told that
    name. Returns the guest path, or None to let the caller use the adb copy. No media scan
    happens in the guest; the caller scans."""
    mark = _marker()
    out = adb.shell("sh", "-c", _guest_unique_script(dest, p.name, p.is_dir(), "true", mark),
                    timeout=60)
    target = _parse_marker(out, mark)
    if not target:
        return None
    req = {"sharedDir": stage_name, "guestDest": posixpath.dirname(target),
           "files": [{"src": f"{idx}/{p.name}", "dst": posixpath.basename(target)}]}
    if len(json.dumps(req)) > AGENT_JSON_MAX:
        return None
    res = agent(AGENT_IMPORT, req)
    if not (isinstance(res, dict) and res.get("status") == "success"):
        st = res.get("status") if isinstance(res, dict) else None
        st = repr(st)[:40] if st is not None else "no answer"      # guest text: escaped, short
        log(f"{p.name}: the guest's agent did not copy it ({st}); using adb")
        if not p.is_dir():
            try:     # a half-written copy under the name this call reserved (files only)
                adb.shell("sh", "-c", f"[ -f {_q(target)} ] && rm -f {_q(target)}", timeout=30)
            except AdbError:
                pass
        return None
    ok = mark in adb.shell("sh", "-c", f"test -e {_q(target)} && echo {mark}", timeout=30)
    return target if ok else None


def _agent_export_one(agent: AgentCall, hdir: Path, idx: int, remote: str,
                      name: str) -> bool:
    """Android 13: the guest's agent copies `remote` into <staging>/<idx>/<name> (gcall 0x41a).
    The host creates the <idx> folder (the agent does not for a file). True on "success"."""
    if not remote.startswith("/") or any(ord(c) < 32 for c in remote):
        return False
    req = {"sharedDir": hdir.name, "hostDest": "",
           "files": [{"src": remote, "dst": f"{idx}/{name}"}]}
    if len(json.dumps(req)) > AGENT_JSON_MAX:
        return False
    (hdir / str(idx)).mkdir()
    res = agent(AGENT_EXPORT, req)
    return isinstance(res, dict) and res.get("status") == "success"


def _push_one(adb: Adb, share: Optional[tuple[Path, str]], idx: int, src: str, dest: str,
              log, agent: Optional[AgentCall] = None) -> tuple[str, str]:
    """Copy one host item into guest folder `dest` under a free name; returns
    (guest path, how). Through the share when staged (the guest's own agent copies it on
    Android 13 when `agent` is given, else an adb `cp`), else (or on failure) adb."""
    p = Path(src)
    if share is not None:
        hdir, gdir = share
        try:
            slot = hdir / str(idx)
            slot.mkdir()
            _copy_item(p, slot / p.name)
            if agent is not None:
                try:
                    got = _agent_import_one(adb, agent, hdir.name, idx, p, dest, log)
                except AdbError as e:
                    got = None
                    log(f"{p.name}: guest agent not used ({e})")
                if got:
                    return got, "guest agent"
            mark = _marker()
            staged = f"{gdir}/{idx}/{p.name}"
            out = adb.shell("sh", "-c", _guest_unique_script(
                dest, p.name, p.is_dir(), f"cp -r {_q(staged)} \"$t\"", mark), timeout=3600)
            got = _parse_marker(out, mark)
            if got:
                return got, "shared folder"
            log(f"{p.name}: copy through the shared folder failed ({out.strip()[-200:]}); "
                "using adb")
        except (OSError, AdbError) as e:
            log(f"{p.name}: shared folder not used ({e}); using adb")
    mark = _marker()
    out = adb.shell("sh", "-c", _guest_unique_script(dest, p.name, p.is_dir(), "true", mark),
                    timeout=60)
    target = _parse_marker(out, mark)
    if not target:
        raise AdbError(f"no free name for {p.name} in {dest}")
    adb.push(str(p), target)
    return target, "adb"


def _push_many(adb: Adb, host_folder: str, paths: list[str], dest_for, log,
               agent: Optional[AgentCall] = None) -> tuple[list, list]:
    """Per-item import/upload; returns ([(src, guest path, how)], [(src, error)])."""
    done, failed = [], []
    share = None
    sf = SharedFolder(adb, host_folder, log)
    try:
        share = sf.stage()
    except (ShareUnavailable, OSError) as e:
        log(f"shared folder not used ({e}); copying over adb")
    try:
        for i, p in enumerate(paths):
            if share is not None:
                heartbeat(share[0])
            try:
                target, how = _push_one(adb, share, i, p, dest_for(p), log, agent)
                done.append((p, target, how))
            except (OSError, AdbError) as e:
                failed.append((p, str(e)))
                log(f"{os.path.basename(p)}: failed ({e})")
    finally:
        if share is not None:
            rmtree(share[0])
    return done, failed


def _summary(verb: str, done: list, failed: list, extra: str = "") -> str:
    via = sorted({d[2] for d in done})
    s = f"{verb} {len(done)} of {len(done) + len(failed)} item(s)"
    if via:
        s += f" via {' and '.join(via)}"
    if extra:
        s += " " + extra
    if failed:
        s += "; failed: " + ", ".join(os.path.basename(str(f[0]).rstrip("/")) or str(f[0])
                                      for f in failed)
    return s


APK_STAGE_NAME = "install.apk"


def stage_apk(adb: Adb, host_folder: str, apk: str | os.PathLike,
              log: Log = None) -> tuple[Path, str]:
    """Copy one .apk (a real copy) into a fresh staging folder of the shared folder and return
    (host staging folder, the file's name relative to the share root, e.g.
    "Bst-<ms>-<hex>/install.apk") for the guest's InstallApk gcall (0x3ef). The caller removes
    the folder with rmtree() once the guest answered. ShareUnavailable / OSError when the share
    cannot be used (the caller then installs over adb)."""
    src = Path(apk)
    if src.suffix.lower() != ".apk" or not src.is_file():
        raise OSError("not an .apk file")
    hdir, _gdir = SharedFolder(adb, host_folder, log).stage()
    try:
        shutil.copyfile(src, hdir / APK_STAGE_NAME)
        heartbeat(hdir)
    except OSError:
        rmtree(hdir)
        raise
    return hdir, f"{hdir.name}/{APK_STAGE_NAME}"


def remove_install_icon(host_folder: str, pkg: str, since: float) -> bool:
    """InstallApk (gcall 0x3ef) makes the guest's agent drop the app's icon as "<package>.png"
    into the share root. Remove exactly that file when it is a plain file written since
    `since` (epoch seconds); the package name comes from the guest, so it must be a package
    name. True if removed."""
    if not host_folder or not re.match(r"^[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z0-9_]+)+$", pkg or "") \
            or len(pkg) > 200:
        return False
    f = Path(host_folder) / (pkg + ".png")
    try:
        st = f.lstat()
        if stat.S_ISREG(st.st_mode) and st.st_mtime >= since - 5:
            f.unlink()
            return True
    except OSError:
        pass
    return False


def import_files(adb: Adb, host_folder: str, paths: list[str], log: Log = None,
                 agent: Optional[AgentCall] = None) -> str:
    """Import host files so gallery/file pickers see them (images -> Pictures/OpenStacks,
    videos -> Movies/OpenStacks, audio -> Music, the rest -> Download). Returns a summary."""
    log = log or (lambda s: None)
    paths = [p for p in paths if os.path.exists(p)]
    if not paths:
        return "nothing to import"
    t0 = time.monotonic()
    done, failed = _push_many(adb, host_folder, paths, import_dest, log, agent)
    for _src, target, _how in done:
        log(f"-> {target}")
    media_scan(adb, _guest_files(adb, [d[1] for d in done]))
    return _summary("imported", done, failed, f"in {time.monotonic() - t0:.1f}s")


def upload(adb: Adb, host_folder: str, paths: list[str], dest: str, log: Log = None,
           agent: Optional[AgentCall] = None) -> str:
    """Files-window upload into one guest folder (free names, like Android): share first,
    adb as the fallback, per item."""
    log = log or (lambda s: None)
    paths = [p for p in paths if os.path.exists(p)]
    if not paths:
        return "nothing to upload"
    done, failed = _push_many(adb, host_folder, paths, lambda _p: dest, log, agent)
    media_scan(adb, _guest_files(adb, [d[1] for d in done]))
    return _summary("uploaded", done, failed, f"to {dest}")


_MARK = b"//"                   # never a find path (they start with the folder, no "//")


def _guest_list(adb: Adb, remote: str) -> tuple[list[bytes], list[bytes], list[bytes], int]:
    """(folders, regular files, other entries, unreadable count) under `remote`, itself
    included: one adb call (three finds in one sh; the second and third walk a cached tree),
    NUL-separated so any name survives. -H: a symlink given as `remote` itself is followed
    (as adb pull did), links inside are not. find's complaints (an unreadable folder) go to
    a guest temp file and are only counted, so they cannot mix into the list (NOTES 10af.9)."""
    r = _q(remote)
    script = (f"T=/data/local/tmp/.ost_find.$$; find -H {r} -type d -print0 2>$T; "
              f"printf '\\0//\\0'; find -H {r} -type f -print0 2>/dev/null; "
              f"printf '\\0//\\0'; find -H {r} ! -type d ! -type f -print0 2>/dev/null; "
              f"printf '\\0//\\0'; grep -c . $T; rm -f $T; true")
    out = adb.exec_out("sh", "-c", script, timeout=600)
    parts = out.split(b"\0")
    groups: list[list[bytes]] = [[]]
    for p in parts:
        if p == _MARK:
            groups.append([])
        elif p:
            groups[-1].append(p)
    while len(groups) < 4:
        groups.append([])
    try:
        bad = int((groups[3][0] if groups[3] else b"0").strip() or 0)
    except ValueError:
        bad = 0
    return groups[0], groups[1], groups[2], bad


# Bounds of a guest's tar stream (NOTES 10af.11). The guest controls every byte of it.
TAR_STALL_S = 20.0             # no byte for this long: the adb process and the guest tar are killed
TAR_PRESCAN_S = 120.0          # before the first byte (the guest's find pre-scan of a huge tree) this long
TAR_MAX_ENTRIES = 500_000      # members per export
TAR_MAX_HEADER = 1 << 20       # a GNU long name / pax header bigger than this: refused
TAR_AFTER_MAX = 1 << 16        # bytes read after the archive while looking for the trailer
TAR_DISK_MARGIN = 256 << 20    # stream bytes allowed = free space on the temp volume - this
_TAR_END = b"OST_TAR_END "


class _TarStream:
    """The adb process's stdout for tarfile, with bounds: at most `limit` bytes in total
    (the free space where they land), an inactivity watchdog that kills the process when no
    byte came for TAR_STALL_S or `cancel` is set (a read then ends with EOF), and the last
    64 KiB kept: the guest's trailer after the archive may sit in tarfile's read-ahead."""

    def __init__(self, proc, limit: int, cancel=None):
        import threading
        self.proc, self.f, self.limit = proc, proc.stdout, limit
        self.total = 0
        self.tail = b""
        self.head = b""                 # bytes read ahead by peek_head(), served first
        self.why = ""                   # why the stream was cut ("" = it was not)
        self.stalled = False
        self.cancel = cancel or threading.Event()
        self._last = time.monotonic()
        self._started = False           # first byte seen: until then TAR_PRESCAN_S applies
        self._done = threading.Event()
        self._dog = threading.Thread(target=self._watch, daemon=True)
        self._dog.start()

    def _watch(self) -> None:
        while not self._done.wait(0.25):
            if self.cancel.is_set():
                self.why = "cancelled"
            elif time.monotonic() - self._last > (TAR_STALL_S if self._started else TAR_PRESCAN_S):
                lim = TAR_STALL_S if self._started else TAR_PRESCAN_S
                self.why = f"the guest sent nothing for {lim:.0f} s"
                self.stalled = True
            else:
                continue
            try:
                self.proc.kill()
            except OSError:
                pass
            return

    def _raw(self, n: int) -> bytes:
        d = self.f.read(n if n >= 0 else 1 << 16)
        self._last = time.monotonic()
        if d:
            self._started = True
        self.total += len(d)
        if self.total > self.limit:
            self.why = "more data than there is free disk space"
            raise OSError(self.why)
        self.tail = (self.tail + d)[-65536:]
        return d

    def peek_head(self, n: int) -> bytes:
        """At least n bytes (or all there are, at EOF), kept to be read again."""
        while len(self.head) < n:
            d = self._raw(n - len(self.head))
            if not d:
                break
            self.head += d
        return self.head

    def read(self, n: int = -1) -> bytes:
        if self.head:
            d, self.head = (self.head, b"") if n < 0 or n >= len(self.head) else \
                (self.head[:n], self.head[n:])
            return d
        return self._raw(n)

    def after_archive(self) -> bytes:
        """What came after the archive (the trailer), TAR_AFTER_MAX bytes at most."""
        got, extra = self.tail, 0
        while True:
            k = got.rfind(_TAR_END)
            if k >= 0 and b"\n" in got[k:]:
                return got                  # the whole trailer line is here
            if extra >= TAR_AFTER_MAX:
                return got                  # junk after the archive: stop reading
            d = self._raw(4096)
            if not d:
                return got
            got += d
            extra += len(d)

    def close(self) -> None:
        self._done.set()


def _tarinfo_class():
    """TarInfo whose GNU long-name/long-link and pax headers are size-checked before tarfile
    reads them into memory (a guest could announce gigabytes)."""
    import tarfile

    class BoundedTarInfo(tarfile.TarInfo):
        def _proc_gnulong(self, tf):
            if self.size > TAR_MAX_HEADER:
                raise tarfile.ReadError(f"long-name header of {self.size} bytes")
            return super()._proc_gnulong(tf)

        def _proc_pax(self, tf):
            if self.size > TAR_MAX_HEADER:
                raise tarfile.ReadError(f"pax header of {self.size} bytes")
            return super()._proc_pax(tf)
    return BoundedTarInfo


class _TarStalled(OSError):
    """The guest's tar went silent (a name it chokes on, a hung disk): the caller falls back to
    the per-file route for that item."""


def _kill_guest_tar(adb: Adb, token: str) -> None:
    """Kill the guest's `sh -c <script>` that carries `token` and its children. Killing the adb
    client does not stop it: a toybox tar that spun on a name keeps burning a core. The
    pattern is written `tok[n]` so the pgrep/pkill command line does not match itself."""
    pat = f"{token[:-1]}[{token[-1]}]"
    try:
        adb.shell("sh", "-c", f"for p in $(pgrep -f '{pat}'); do pkill -9 -P $p; kill -9 $p; done; true",
                  timeout=10)
    except Exception:       # noqa: BLE001 - best effort: the guest may be gone
        pass


def _pull_tree_tar(adb: Adb, remote: str, tmp: Path, name: str,
                   skipped: list[str], cancel=None) -> Optional[Path]:
    """Copy `remote` as one `tar -c` stream over `adb exec-out` and write it out here, member
    by member, never with tar's or adb's own extraction: every path component is checked with
    host_name_ok, only folders and plain regular files are created (O_EXCL, inside `tmp`);
    links, devices and sparse files are skipped. One adb call for the whole tree, where
    per-file pulls cost about 30 ms each (NOTES 10af.9). None when the guest has no tar (the
    caller pulls file by file). The guest's shell ends the stream with `OST_TAR_END <tar exit
    status> <unreadable count>`: without that line the copy is incomplete and fails; a non-zero
    status is accepted only with unreadable entries counted (tar's "had errors"), which are
    reported in `skipped`. Bounded (NOTES 10af.11): bytes by the free space of tmp's volume,
    TAR_MAX_ENTRIES members, TAR_MAX_HEADER per long-name/pax header, a TAR_STALL_S watchdog,
    `cancel` (threading.Event) to stop it."""
    import shutil as _sh
    import tarfile
    r = _q(remote)
    token = "OSTTAR_" + secrets.token_hex(6)
    # names starting with ".." (a file `..\..\x` on Android 11) make toybox 0.8.3's tar spin: one
    # find pass first, and the per-file route for such a tree (NOTES 10ak.2)
    script = (f": {token}; command -v tar >/dev/null 2>&1 || {{ printf 'OST_NO_TAR'; exit 0; }}; "
              f"R=$(readlink -f {r}) || R={r}; "
              "if [ -n \"$(find -H \"$R\" -name '..*' 2>/dev/null | head -n 1)\" ]; "
              "then printf 'OST_NO_TAR'; exit 0; fi; T=/data/local/tmp/.ost_tar.$$; "
              'cd "$(dirname "$R")" && tar -cf - "$(basename "$R")" 2>$T; rc=$?; '
              "printf '\\n" + _TAR_END.decode() + "%s %s\\n' $rc "
              "\"$(grep -v 'had errors' $T | grep -c .)\"; rm -f $T; true")
    try:
        free = _sh.disk_usage(tmp).free
    except OSError:
        free = 0
    proc = adb.exec_out_stream("sh", "-c", script)
    st = _TarStream(proc, max(0, free - TAR_DISK_MARGIN), cancel)
    root_abs = os.path.abspath(tmp)
    top = tmp / name
    current = None                      # a file being written (removed if it fails)
    made_top = False
    try:
        if st.peek_head(10).startswith(b"OST_NO_TAR"):
            return None
        first = None
        n = 0
        with tarfile.open(fileobj=st, mode="r|", encoding="utf-8", errors="surrogateescape",
                          tarinfo=_tarinfo_class()) as tf:
            for m in tf:
                tf.members = []                      # stream mode keeps every header
                n += 1
                if n > TAR_MAX_ENTRIES:
                    raise OSError(f"more than {TAR_MAX_ENTRIES} entries")
                path = m.name.rstrip("/")
                while path.startswith("./"):
                    path = path[2:]
                comps = path.split("/")
                if first is None:
                    first = comps[0]
                ok_name = comps[0] == first and all(c and c not in (".", "..") for c in comps)
                rel = comps[1:]
                try:
                    for c in rel:
                        c.encode("utf-8")            # no undecodable bytes
                except UnicodeEncodeError:
                    ok_name = False
                if not ok_name or not all(host_name_ok(c) for c in rel):
                    skipped.append(m.name)
                    continue
                dst = top.joinpath(*rel)
                if not os.path.abspath(dst).startswith(root_abs + os.sep):
                    skipped.append(m.name)
                    continue
                plain = m.type in (tarfile.REGTYPE, tarfile.AREGTYPE, tarfile.CONTTYPE) \
                    and not m.issparse()             # a sparse member writes its claimed size
                if not rel:                          # the exported entry itself
                    if made_top:
                        skipped.append(m.name)       # a second root entry
                    elif m.isdir():
                        os.mkdir(top)
                        made_top = True
                    elif plain:
                        current = top
                        with tf.extractfile(m) as src, open(top, "xb") as out:
                            _sh.copyfileobj(src, out, 1 << 20)
                        current = None
                        made_top = True
                    elif m.issym() or m.islnk():
                        return None                  # a link the guest's readlink could not
                    else:                            # resolve (Android 7): find + pull it
                        raise OSError("not a regular file or folder")
                    continue
                if not made_top or not dst.parent.is_dir():
                    skipped.append(m.name)           # under a skipped folder
                    continue
                try:
                    if m.isdir():
                        os.mkdir(dst)
                    elif plain:
                        current = dst
                        with tf.extractfile(m) as src, open(dst, "xb") as out:
                            _sh.copyfileobj(src, out, 1 << 20)
                        current = None
                    else:
                        skipped.append(m.name)       # link, device, fifo, sparse
                except OSError as e:
                    # one entry: "A" and "a" (FileExistsError, PermissionError on Windows),
                    # a path Windows cannot hold (EINVAL/ENOENT), ... - not a full disk
                    if current is not None:
                        _unlink_quiet(current)
                        current = None
                    if st.why or getattr(e, "errno", None) == errno.ENOSPC:
                        raise
                    skipped.append(m.name)
        after = st.after_archive()
        k = after.rfind(_TAR_END)
        fields = after[k + len(_TAR_END):].split(b"\n")[0].split() if k >= 0 else []
        if len(fields) != 2 or not all(f.isdigit() for f in fields):
            if st.stalled:
                raise _TarStalled(st.why)
            raise OSError(st.why or "the copy was cut short (the guest's end marker is missing)")
        rc, bad = int(fields[0]), int(fields[1])
        if bad:
            skipped.append(f"{bad} unreadable entr{'y' if bad == 1 else 'ies'} "
                           "(permission denied)")
        if not made_top:
            raise OSError("not found, not readable or not a regular file/folder")
        if rc != 0 and not bad:
            raise OSError(f"the guest's tar failed (exit status {rc})")
        return top
    except tarfile.TarError as e:
        if st.stalled:
            raise _TarStalled(st.why) from e
        if st.why:
            why = st.why
        elif _TAR_END in st.tail and not made_top:
            why = "not found, not readable or not a regular file/folder"   # tar wrote nothing
        else:
            why = f"the copy was cut short or damaged (tar: {e})"
        raise OSError(f"{remote}: {why}") from e
    except _TarStalled:
        raise
    except OSError as e:
        if current is not None:
            _unlink_quiet(current)
        if st.stalled:
            raise _TarStalled(st.why) from e
        raise OSError(f"{remote}: {st.why or e}") from e
    finally:
        st.close()
        broken = bool(st.why) or sys.exc_info()[0] is not None
        try:
            proc.kill()
        except OSError:
            pass
        proc.wait()
        if broken:
            _kill_guest_tar(adb, token)


def _unlink_quiet(path) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass


def pull_tree(adb: Adb, remote: str, tmp: Path, log: Log = None,
              cancel=None) -> tuple[Path, list[str]]:
    """Copy a guest file or folder into `tmp` over adb without ever letting a guest name
    reach a host path unchecked (NOTES 10af.3, 10af.9). `adb pull <folder>` joins the
    guest's child names onto the host path itself: a child named `..\\x` would leave the
    folder on Windows with an adb that does not check (adb 35 refuses the whole folder
    instead). First choice: one `tar -c` stream written out here entry by entry
    (_pull_tree_tar). Without tar in the guest: list the tree with `find`, check every
    component with host_name_ok, create the folders here, and pull each file onto a host
    file this function created first (O_EXCL); a file that turned into a folder meanwhile
    cannot be pulled onto that file ("not a directory"), so adb never creates guest-named
    entries. Returns the copy and what was skipped (unusable names, links and other
    non-regular files, unreadable entries)."""
    log = log or (lambda s: None)
    remote = remote.rstrip("/") or "/"
    rb = remote.encode()
    name = posixpath.basename(remote)
    top = tmp / name
    skipped: list[str] = []
    try:
        got = _pull_tree_tar(adb, remote, tmp, name, skipped, cancel)
    except _TarStalled as e:
        log(f"{name}: the guest's tar stopped ({e}); copying file by file")
        rmtree(top)
        skipped = []
        got = None
    if got is not None:
        _log_skipped(log, name, skipped)
        return got, skipped
    dirs, files, others, unreadable = _guest_list(adb, remote)
    skipped = [p.decode(errors="replace") for p in others]
    if unreadable:
        skipped.append(f"{unreadable} unreadable folder{'s' if unreadable > 1 else ''} "
                       "(permission denied)")
    if rb in files:
        entries = [(rb, "f")]
    elif rb in dirs:
        entries = [(p, "d") for p in sorted(dirs)] + [(p, "f") for p in files]
    else:
        raise OSError(f"{remote}: not found, not readable or not a regular file/folder")
    root_abs = os.path.abspath(tmp)
    for p, kind in entries:
        shown = p.decode(errors="replace")
        if p == rb:
            parts = [name]
        elif p.startswith(rb + b"/"):
            try:
                parts = [name] + p[len(rb) + 1:].decode("utf-8").split("/")
            except UnicodeDecodeError:
                parts = []
        else:
            parts = []
        dst = tmp.joinpath(*parts) if parts else None
        if (not parts or not all(host_name_ok(x) for x in parts)
                or not os.path.abspath(dst).startswith(root_abs + os.sep)
                or not os.path.isdir(dst.parent)):     # a skipped folder skips its contents
            skipped.append(shown)
            continue
        try:
            if kind == "d":
                os.mkdir(dst)
            else:
                os.close(os.open(dst, os.O_CREAT | os.O_EXCL | os.O_WRONLY
                                 | getattr(os, "O_BINARY", 0)))
                adb.pull(shown, dst)
        except FileExistsError:            # two guest names, one host name ("A" / "a")
            skipped.append(shown)
        except (OSError, AdbError) as e:
            if kind == "f":
                try:
                    os.unlink(dst)
                except OSError:
                    pass
            if p == rb:
                raise OSError(str(e)) from e
            skipped.append(shown)
    _log_skipped(log, name, skipped)
    return top, skipped


def _log_skipped(log, name: str, skipped: list[str]) -> None:
    for s in skipped[:20]:
        log(f"{name}: skipped {s!r} (link, special file, unreadable or a name not usable "
            "on this computer)")
    if len(skipped) > 20:
        log(f"{name}: ... and {len(skipped) - 20} more skipped")


def _export_tmp(dest: Path) -> Path:
    """A private temp folder for one export, on the destination's volume when possible: the
    free-space bound of the tar stream then measures the drive the files end up on, and
    place() is a rename (NOTES 10af.11). Hidden name; removed after each item."""
    try:
        dest.mkdir(parents=True, exist_ok=True)
        return Path(tempfile.mkdtemp(prefix=".openstacks-export-", dir=dest))
    except OSError:
        return Path(tempfile.mkdtemp(prefix="ost_export_"))


def export_files(adb: Adb, host_folder: str, remotes: list[str], local_dir: str,
                 log: Log = None, read_only: bool = False,
                 agent: Optional[AgentCall] = None) -> str:
    """Copy guest files/folders into a host folder, never overwriting (free names). Share
    first, adb pull per item as the fallback. read_only: the share was attached read-only
    (the guest still mounts it "rw": mountsf only falls back to ro when the rw mount
    fails), so go straight to adb."""
    log = log or (lambda s: None)
    t0 = time.monotonic()
    dest = Path(local_dir)
    done, failed = [], []
    skipped_total = 0
    share = None
    if not read_only:
        try:
            share = SharedFolder(adb, host_folder, log).stage(need_guest_write=True)
        except (ShareUnavailable, OSError) as e:
            log(f"shared folder not used ({e}); copying over adb")
    else:
        log("the shared folder is read-only; copying over adb")
    try:
        for i, r in enumerate(remotes):
            name = posixpath.basename(r.rstrip("/"))
            if not host_name_ok(name):
                # never joined onto a host path: "..\\Documents", "C:x", "\\\\server\\x",
                # "CON" ... (a guest app chooses its file names)
                why = host_name_problem(name)
                failed.append((r, f"name not usable on this computer: {why}"))
                log(f"{name!r}: name not usable on this computer ({why}); skipped")
                continue
            how = None
            if share is not None:
                hdir, gdir = share
                heartbeat(hdir)
                mark = _marker()
                agent_tried = False
                try:
                    if agent is not None:
                        agent_tried = True
                        if _agent_export_one(agent, hdir, i, r, name):
                            src = hdir / str(i) / name
                            if _child_of(src, hdir / str(i)) and src.exists() and not src.is_symlink():
                                target = place(src, dest)
                                how = "guest agent"
                        if how is None:
                            log(f"{name}: the guest's agent did not copy it; using adb")
                    if how is None and not agent_tried:
                        out = adb.shell("sh", "-c",
                                        f"mkdir {_q(f'{gdir}/{i}')} && cp -r {_q(r)} "
                                        f"{_q(f'{gdir}/{i}/')} && echo {mark}", timeout=3600)
                        src = hdir / str(i) / name
                        if mark in out and _child_of(src, hdir / str(i)):
                            target = place(src, dest)
                            how = "shared folder"
                        else:
                            log(f"{name}: copy through the shared folder failed "
                                f"({out.strip()[-200:]}); using adb")
                except (OSError, AdbError) as e:
                    log(f"{name}: shared folder not used ({e}); using adb")
            if how is None:
                tmp = _export_tmp(dest)
                try:
                    src, skipped = pull_tree(adb, r, tmp, log)
                    if not _child_of(src, tmp):
                        raise OSError(f"adb pull produced no {name}")
                    target = place(src, dest)
                    how = "adb"
                    skipped_total += len(skipped)
                except (OSError, AdbError) as e:
                    failed.append((r, str(e)))
                    log(f"{name}: failed ({e})")
                    continue
                finally:
                    rmtree(tmp)
            done.append((r, target, how))
            log(f"{name} -> {target}")
    finally:
        if share is not None:
            rmtree(share[0])
    return _summary("exported", done, failed,
                    f"to {local_dir} in {time.monotonic() - t0:.1f}s"
                    + (f"; {skipped_total} entries inside folders skipped (links, special "
                       "files, unreadable, or names not usable on this computer)"
                       if skipped_total else ""))
