"""Run QEMU from a copy outside the AppImage's mount (NOTES 10ai.4).

An AppImage's files live on a FUSE/squashfs mount that the runtime removes when its child
exits, or when the runtime's process dies. QEMU outlives the front-end by design (a restarted
front-end adopts it), but a QEMU whose executable and libraries are on a dead mount dies with
SIGBUS on the first code page it had not touched yet (NOTES 10ad). So the packaged Linux build
copies its `qemu/` folder (executable, bundled libraries, pc-bios, the open renderer) once per
build to `~/.cache/OpenStacks/qemu-<version>-<build id>/` and starts QEMU from there.

* Atomic: the copy is made in a temporary folder next to the final one and renamed into place;
  a half-copied folder never has the final name. Two front-ends racing both succeed (the loser
  discards its copy and uses the winner's).
* Verified: `qemu/MANIFEST` (sha256, size, mode of every file, written by packaging/assemble.py)
  gives the build id; every file is hashed while it is copied (the source must match the
  manifest) and the finished copy is checked again before it is renamed. An existing copy is
  verified (all hashes) the first time a front-end process uses it, and thrown away and
  re-made when anything is missing or different.
* Old copies go: after a successful `ensure()`, every other `qemu-*` folder that no running
  process executes from and that was not used in the last 10 minutes is removed, and leftover
  temporary folders of dead copiers.
* Any failure (no space, read-only home, a copy that does not start: `qemu --version` runs once per
  process, which catches noexec mounts and SELinux denials) returns the bundled executable: QEMU then runs
  from the mount as before, and AppRun keeps the mount alive for it.
"""
from __future__ import annotations

import hashlib
import os
import shutil
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Optional

MANIFEST = "MANIFEST"
DONE = ".complete"
USED_GRACE_S = 600.0            # a copy used this recently is left alone by the cleanup
_lock = threading.Lock()
_failed: set = set()             # bundled exes whose copy failed (not retried from the GUI thread)
_verified: dict[str, bool] = {}  # final dir -> verified by this process
_result: dict[str, str] = {}     # bundled exe -> exe to run
last_note = ""                   # what ensure() did / why it fell back (for logs)


def cache_root() -> Path:
    env = os.environ.get("OPENSTACKS_CACHE")
    if env:
        return Path(env)
    home = os.environ.get("OPENSTACKS_HOME")
    if home:
        return Path(home) / "cache"
    return Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "OpenStacks"


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for blk in iter(lambda: f.read(1 << 20), b""):
            h.update(blk)
    return h.hexdigest()


def _files(root: Path) -> list[Path]:
    """Every regular file below root (relative, sorted), except the manifest and marker."""
    out = []
    for dp, dn, fn in os.walk(root):
        dn.sort()
        for n in fn:
            p = Path(dp) / n
            rel = p.relative_to(root)
            if rel.as_posix() in (MANIFEST, DONE):
                continue
            if p.is_file():                 # a symlink to a file counts as that file
                out.append(rel)
    return sorted(out)


def build_manifest(root: Path) -> str:
    """`<sha256> <size> <mode octal> <relative path>` per line, sorted by path."""
    lines = []
    for rel in _files(root):
        p = root / rel
        lines.append(f"{_sha256(p)} {p.stat().st_size} {p.stat().st_mode & 0o111:o} "
                     f"{rel.as_posix()}")
    return "\n".join(lines) + "\n"


def parse_manifest(text: str) -> list[tuple[str, int, int, str]]:
    out = []
    for line in text.splitlines():
        parts = line.split(" ", 3)
        if len(parts) != 4 or len(parts[0]) != 64:
            raise ValueError("bad manifest line")
        rel = parts[3]
        if rel.startswith("/") or ".." in rel.split("/"):
            raise ValueError("bad path in manifest")
        out.append((parts[0], int(parts[1]), int(parts[2], 8), rel))
    return out


def build_id(manifest: str) -> str:
    return hashlib.sha256(manifest.encode("utf-8")).hexdigest()[:12]


def verify(root: Path, entries: list[tuple[str, int, int, str]]) -> Optional[str]:
    """None when root holds exactly the manifest's files (hash, size, exec bit), else why not."""
    try:
        have = {r.as_posix() for r in _files(root)}
        want = {e[3] for e in entries}
        if have != want:
            extra, gone = sorted(have - want)[:2], sorted(want - have)[:2]
            return f"file list differs (extra {extra}, missing {gone})"
        for digest, size, mode, rel in entries:
            p = root / rel
            if p.stat().st_size != size:
                return f"{rel}: size differs"
            if (p.stat().st_mode & 0o111 != 0) != (mode != 0):
                return f"{rel}: exec bit differs"
            if _sha256(p) != digest:
                return f"{rel}: content differs"
    except OSError as e:
        return f"{e}"
    return None


def _copy_verified(src: Path, dst: Path, entries) -> Optional[str]:
    """Copy every manifest file src -> dst, hashing the source as it goes; None when ok."""
    for digest, size, mode, rel in entries:
        s, d = src / rel, dst / rel
        d.parent.mkdir(parents=True, exist_ok=True)
        h = hashlib.sha256()
        with open(s, "rb") as fi, open(d, "wb") as fo:
            for blk in iter(lambda: fi.read(1 << 20), b""):
                h.update(blk)
                fo.write(blk)
            fo.flush()
            os.fsync(fo.fileno())
        if h.hexdigest() != digest:
            return f"{rel}: the bundled file does not match its manifest entry"
        os.chmod(d, 0o755 if mode else 0o644)
    return None


def _pid_alive(pid: int) -> bool:
    return os.path.isdir(f"/proc/{pid}")      # Linux only; elsewhere nobody counts as alive


def _in_use(d: Path) -> bool:
    """A running process executes a file below d (its /proc/<pid>/exe)."""
    if not os.path.isdir("/proc"):
        return False                         # not Linux: the copy is never used there
    prefix = os.path.realpath(d) + os.sep      # /proc/<pid>/exe is fully resolved
    try:
        pids = [p for p in os.listdir("/proc") if p.isdigit()]
    except OSError:
        return True                          # cannot tell: keep it
    for pid in pids:
        try:
            if os.readlink(f"/proc/{pid}/exe").startswith(prefix):
                return True
        except OSError:
            continue
    return False


def cleanup(root: Path, keep: Path) -> list[str]:
    """Remove old copies and dead temporary folders; returns what was removed."""
    gone = []
    now = time.time()
    try:
        entries = sorted(root.iterdir())
    except OSError:
        return gone
    for d in entries:
        if d == keep or not d.is_dir():
            continue
        try:
            if d.name.startswith("qemu-"):
                used = (d / DONE).stat().st_mtime if (d / DONE).exists() else 0.0
                if now - used < USED_GRACE_S or _in_use(d):
                    continue
            elif d.name.startswith(".qemu-") and (".tmp-" in d.name or ".broken-" in d.name):
                pid = d.name.rsplit(".tmp-" if ".tmp-" in d.name else ".broken-", 1)[1].split("-")[0]
                if (pid.isdigit() and _pid_alive(int(pid))) or now - d.stat().st_mtime < 600:
                    continue
            else:
                continue
            shutil.rmtree(d, ignore_errors=True)
            gone.append(d.name)
        except OSError:
            continue
    return gone


def _touch(exe: Path) -> None:
    try:
        os.utime(exe.parent / DONE)          # "used now": a long-running front-end's copy is
    except OSError:                          # not taken for an unused one by another version
        pass


def ensure(bundled_exe: Path, version: str, block: bool = True) -> Path:
    """The QEMU executable to run for a packaged build: the cached copy of the bundled
    `qemu/` folder (made now if needed), else `bundled_exe` itself. block=False (the GUI
    thread) never waits for a copy: it starts one in the background and answers with the
    bundled path until that is ready."""
    global last_note
    key = str(bundled_exe)
    if not block and key not in _result:
        if key in _failed:
            return bundled_exe
        if not _lock.acquire(blocking=False):
            return bundled_exe               # a copy is being made right now
        _lock.release()
        threading.Thread(target=ensure, args=(bundled_exe, version), name="qemu-copy",
                         daemon=True).start()
        return bundled_exe
    with _lock:
        cached = _result.get(key)
        if cached and Path(cached).exists() and (Path(cached).parent / DONE).exists():
            _touch(Path(cached))
            return Path(cached)
        try:
            exe = _ensure(bundled_exe, version)
            _can_run(exe)
        except Exception as e:               # never stop the app over a cache problem
            _failed.add(key)
            last_note = f"QEMU copy failed ({type(e).__name__}: {e}); running from the bundle"
            return bundled_exe
        _result[key] = str(exe)
        return exe


def _can_run(exe: Path) -> None:
    """The copy must really start (a noexec home, an SELinux context that forbids executing from
    ~/.cache): `qemu --version`, once per process; raises when it does not."""
    if not sys.platform.startswith("linux"):
        return
    r = subprocess.run([str(exe), "--version"], capture_output=True, timeout=30)
    if r.returncode != 0:
        raise OSError(f"the copy does not start (exit {r.returncode}): "
                      f"{r.stderr.decode('utf-8', 'replace').strip()[:120]}")


def _ensure(bundled_exe: Path, version: str) -> Path:
    global last_note
    src = bundled_exe.parent
    mtext = (src / MANIFEST).read_text(encoding="utf-8") if (src / MANIFEST).exists() \
        else build_manifest(src)
    entries = parse_manifest(mtext)
    if bundled_exe.name not in {e[3] for e in entries}:
        raise ValueError("the manifest does not list the QEMU executable")
    root = cache_root()
    name = f"qemu-{version.replace(os.sep, '_')}-{build_id(mtext)}"
    final = root / name
    root.mkdir(parents=True, exist_ok=True)
    st = os.lstat(root)                      # not a link, and ours: no one else's folder
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode) or             (hasattr(os, "getuid") and st.st_uid != os.getuid()):
        raise OSError(f"{root} is a link or belongs to someone else")
    os.chmod(root, 0o700)

    def good() -> bool:
        if not (final / DONE).exists():
            return False
        if _verified.get(str(final)):
            return True
        why = verify(final, entries)
        if why:
            last_note = f"cached QEMU copy {name} is damaged ({why}); making a new one"
            return False
        _verified[str(final)] = True
        return True

    if final.exists() and not good():
        if _in_use(final):                   # a running QEMU executes from it: leave it alone
            raise OSError(f"{name} is damaged but in use")
        broken = root / f".{name}.broken-{os.getpid()}"
        try:
            final.rename(broken)
        except OSError:
            broken = final
        shutil.rmtree(broken, ignore_errors=True)
    if not final.exists():
        total = sum(e[1] for e in entries)
        free = shutil.disk_usage(root).free
        if free < total * 2 + (64 << 20):
            raise OSError(f"not enough room in {root} ({free >> 20} MiB free, "
                          f"{total >> 20} MiB needed)")
        tmp = root / f".{name}.tmp-{os.getpid()}-{os.urandom(3).hex()}"
        try:
            tmp.mkdir()
            why = _copy_verified(src, tmp, entries)
            if why is None:
                why = verify(tmp, entries)
            if why:
                raise OSError(why)
            (tmp / MANIFEST).write_text(mtext, encoding="utf-8")
            (tmp / DONE).write_text(version + "\n", encoding="utf-8")
            try:
                tmp.rename(final)
                last_note = f"QEMU copied to {final}"
            except OSError:
                if not final.exists():
                    raise
                last_note = f"QEMU copy {name} made by another process"
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        if not good():
            raise OSError("the copy did not verify after the rename")
    else:
        last_note = f"QEMU runs from the cached copy {final}"
    try:
        os.utime(final / DONE)               # "used now" for the cleanup of other front-ends
    except OSError:
        pass
    removed = cleanup(root, final)
    if removed:
        last_note += f"; removed {', '.join(removed)}"
    return final / bundled_exe.name


def active() -> bool:
    """Packaged Linux builds use the copy; Windows and source checkouts run QEMU in place."""
    from . import paths
    return (paths.FROZEN and sys.platform.startswith("linux")
            and os.environ.get("OPENSTACKS_NO_QEMU_COPY") != "1")
