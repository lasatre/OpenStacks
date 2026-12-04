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


def _push_one(adb: Adb, share: Optional[tuple[Path, str]], idx: int, src: str, dest: str,
              log) -> tuple[str, str]:
    """Copy one host item into guest folder `dest` under a free name; returns
    (guest path, how). Through the share when staged, else (or on failure) adb."""
    p = Path(src)
    if share is not None:
        hdir, gdir = share
        try:
            slot = hdir / str(idx)
            slot.mkdir()
            _copy_item(p, slot / p.name)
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


def _push_many(adb: Adb, host_folder: str, paths: list[str], dest_for, log) -> tuple[list, list]:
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
                target, how = _push_one(adb, share, i, p, dest_for(p), log)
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


def import_files(adb: Adb, host_folder: str, paths: list[str], log: Log = None) -> str:
    """Import host files so gallery/file pickers see them (images -> Pictures/OpenStacks,
    videos -> Movies/OpenStacks, audio -> Music, the rest -> Download). Returns a summary."""
    log = log or (lambda s: None)
    paths = [p for p in paths if os.path.exists(p)]
    if not paths:
        return "nothing to import"
    t0 = time.monotonic()
    done, failed = _push_many(adb, host_folder, paths, import_dest, log)
    for _src, target, _how in done:
        log(f"-> {target}")
    media_scan(adb, _guest_files(adb, [d[1] for d in done]))
    return _summary("imported", done, failed, f"in {time.monotonic() - t0:.1f}s")


def upload(adb: Adb, host_folder: str, paths: list[str], dest: str, log: Log = None) -> str:
    """Files-window upload into one guest folder (free names, like Android): share first,
    adb as the fallback, per item."""
    log = log or (lambda s: None)
    paths = [p for p in paths if os.path.exists(p)]
    if not paths:
        return "nothing to upload"
    done, failed = _push_many(adb, host_folder, paths, lambda _p: dest, log)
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


class _TailReader:
    """File-like wrapper keeping the last bytes read: the guest's trailer line after the tar
    archive may already sit in tarfile's read-ahead."""

    def __init__(self, f):
        self.f, self.tail = f, b""

    def read(self, n=-1):
        d = self.f.read(n)
        self.tail = (self.tail + d)[-65536:]
        return d


def _pull_tree_tar(adb: Adb, remote: str, tmp: Path, name: str,
                   skipped: list[str]) -> Optional[Path]:
    """Copy `remote` as one `tar -c` stream over `adb exec-out` and write it out here, member
    by member, never with tar's or adb's own extraction: every path component is checked with
    host_name_ok, only folders and regular files are created (O_EXCL, inside `tmp`), links and
    devices are skipped. One adb call for the whole tree, where per-file pulls cost about 30 ms
    each (NOTES 10af.9). None when the guest has no tar (the caller pulls file by file).
    Unreadable entries (tar's complaints, counted in a guest temp file) are reported in
    `skipped` as a count line."""
    import shutil as _sh
    import tarfile
    marker = b"OST_TAR_END "
    r = _q(remote)
    script = ("command -v tar >/dev/null 2>&1 || { printf 'OST_NO_TAR'; exit 0; }; "
              f"R=$(readlink -f {r}) || R={r}; T=/data/local/tmp/.ost_tar.$$; "
              'cd "$(dirname "$R")" && tar -cf - "$(basename "$R")" 2>$T; '
              "printf '\\n" + marker.decode() + "%s\\n' \"$(grep -v 'had errors' $T | grep -c .)\"; rm -f $T; true")
    proc = adb.exec_out_stream("sh", "-c", script)
    try:
        head = proc.stdout.peek(16)[:10] if hasattr(proc.stdout, "peek") else b""
        if head.startswith(b"OST_NO_TAR"):
            return None
        root_abs = os.path.abspath(tmp)
        top = tmp / name
        first = None
        made_top = False
        tail = _TailReader(proc.stdout)   # tarfile reads ahead past the archive's end
        with tarfile.open(fileobj=tail, mode="r|", encoding="utf-8",
                          errors="surrogateescape") as tf:
            for m in tf:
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
                if not rel:                          # the exported entry itself
                    if m.isdir():
                        os.mkdir(top)
                        made_top = True
                    elif m.isreg():
                        with tf.extractfile(m) as src, open(top, "xb") as out:
                            _sh.copyfileobj(src, out, 1 << 20)
                        made_top = True
                    else:
                        return None                  # a link the guest's readlink could not
                    continue                         # resolve (Android 7): find + pull it
                if not made_top or not dst.parent.is_dir():
                    skipped.append(m.name)           # under a skipped folder
                    continue
                try:
                    if m.isdir():
                        os.mkdir(dst)
                    elif m.isreg():
                        with tf.extractfile(m) as src, open(dst, "xb") as out:
                            _sh.copyfileobj(src, out, 1 << 20)
                    else:
                        skipped.append(m.name)       # link, device, fifo
                except FileExistsError:              # "A" and "a": one host name
                    skipped.append(m.name)
        rest = tail.tail + proc.stdout.read()
        i = rest.rfind(marker)
        if i >= 0:
            try:
                bad = int(rest[i + len(marker):].split()[0])
            except (ValueError, IndexError):
                bad = 0
            if bad:
                skipped.append(f"{bad} unreadable entr{'y' if bad == 1 else 'ies'} "
                               "(permission denied)")
        if not made_top:
            raise OSError(f"{remote}: not found, not readable or not a regular file/folder")
        return top
    except tarfile.TarError as e:
        raise OSError(f"{remote}: not found or not readable (tar: {e})") from e
    finally:
        try:
            proc.kill()
        except OSError:
            pass
        proc.wait()


def pull_tree(adb: Adb, remote: str, tmp: Path, log: Log = None) -> tuple[Path, list[str]]:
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
    got = _pull_tree_tar(adb, remote, tmp, name, skipped)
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


def export_files(adb: Adb, host_folder: str, remotes: list[str], local_dir: str,
                 log: Log = None, read_only: bool = False) -> str:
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
                try:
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
                tmp = Path(tempfile.mkdtemp(prefix="ost_export_"))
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
