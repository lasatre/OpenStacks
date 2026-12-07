"""BlueStacks' app-hotfix data, kept current from BlueStacks' own servers (NOTES 10aj.2).

Two things feed patches/all/30_hpp_hotfix.py:

* the hotfix package rules - the `"hotfix": "true"` entries of BlueStacks' rule database
  (.config.db). The committed snapshot (patches/assets/hpp_hotfix_rules.json) is the fallback;
  a copy fetched from BlueStacks wins when it is newer (its file name carries a Unix time).
* the per-image hook library libhpp64.so (libhpp32.so on Nougat32), cached per image.

What the requests contain (nothing that names the user, the machine or the install):

  GET https://cloud.bluestacks.com/get_config_file_info
      no query, no body, no cookies, no account, no ids. Answer: 302 to
      https://ak-build.bluestacks.com/public/appsettings/config_db_files/.config.db_<unix time>
  GET <that URL>                                    plain file download (2.2 MB JSON)
  GET https://cloud.bluestacks.com/app_player/get_patch_so_file
        ?oem=nxt&player_version=<build>&android_image=<Image>
      the three values are the client build and image name (public strings, the same for every
      user of that build). Answer: {"so_version", "so_file_cdn_url"}
  GET <so_file_cdn_url>                             plain zip download (~80 KB)

Header: `User-Agent: OpenStacks-patch/1.0` and nothing else of note. BlueStacks' own client sends
a form with guid, install_id, machine_id, account id, installed apps and more; none of it is
needed and none is sent.

Every hop is checked: an answer that redirects anywhere but https://*.bluestacks.com is refused.
The lib is also pinned: a fetched libhpp is only shipped when its sha256 is on the committed list
patches/assets/hpp_known_libs.json (NOTES 10aj.6); an unlisted one needs --accept-new-hpp-lib
(OST_HPP_ACCEPT=1) or the global setting follow_lib_updates (OST_HPP_FOLLOW=1). --accept-new-hpp-lib
is remembered: the accepted sha256 goes into deps/hpp/accepted_libs.json and from then on counts as
listed (so the next start does not undo it); follow_lib_updates is not remembered (it is the setting).
OST_HPP_PIN=<sha256> additionally restricts what may ship to exactly that hash.

Switch: the app's global setting "Keep app compatibility data up to date" (instances.conf
`online_refresh`), or OST_HPP_OFFLINE=1 in the environment, turns every call off; the committed
snapshot and whatever is cached are used.

Pure standard library; imported by the patch and by the front-end (openstacks/hotfix.py).
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import re
import socket
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

import sys
sys.path.insert(0, str(Path(__file__).resolve().parent))
import _net  # noqa: E402

CLOUD = "https://cloud.bluestacks.com"
CONFIG_INFO = CLOUD + "/get_config_file_info"
LIB_API = CLOUD + "/app_player/get_patch_so_file"
UA = "OpenStacks-patch/1.0"
ALLOWED_SUFFIXES = (".bluestacks.com",)      # every hop must be https on one of these
# The client build asked for by default (what a 5.21.550 install is). An instance may report a
# different bst.version (Instance.bst_version, 10aj.5); the lib answer does not depend on that.
PLAYER_VERSION = "5.21.550.1031"
# Tiramisu64's lib is only served to 5.22+ clients (the 5.21 answer is empty). Asking again as
# this build is only done for images installed from a client build >= FALLBACK_MIN_BUILD
# (their manifest's client_build), or with OST_HPP_FALLBACK=1: older Tiramisu64 images get none.
# 5.22.290 images are included since NOTES 10ao.1 (the pinned v2.0.229 lib fixed Brawl Stars there).
FALLBACK_PLAYER_VERSIONS = ("5.22.296.1002",)
FALLBACK_MIN_BUILD = (5, 22, 290)
SNAPSHOT = Path(__file__).resolve().parent / "assets" / "hpp_hotfix_rules.json"
KNOWN_LIBS = Path(__file__).resolve().parent / "assets" / "hpp_known_libs.json"
STAMP_RE = re.compile(r"\.config\.db_(\d+)$")
LIB_NAME_RE = re.compile(r"(?:.*/)?libhpp(32|64)\.so$")
MAX_DB = 32 << 20
MAX_LIB = 16 << 20            # uncompressed (and the zip's download) cap
DAY = 24 * 3600
RETRY = 3600                    # after a failed attempt (offline): try again in an hour
BUDGET = 20.0                   # seconds for one whole refresh (rules, or one image's lib)


def deps() -> Path:
    base = os.environ.get("OST_DEPS_DIR") or str(Path(__file__).resolve().parents[1] / "deps")
    return Path(base) / "hpp"


def refresh_allowed() -> bool:
    return not offline()


def offline() -> bool:
    """No refresh at all: the switch, or the network policy (Offline / app-fix refresh off)."""
    return os.environ.get("OST_HPP_OFFLINE") == "1" or not _net.allowed("hotfix")


def _atomic_write(path: Path, data: bytes) -> None:
    """Write next to the target, then rename over it: a crash never leaves half a file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(name, path)
    except BaseException:
        try:
            os.unlink(name)
        except OSError:
            pass
        raise


# -- network: https on *.bluestacks.com on every hop, one deadline for the whole refresh -----
class Deadline:
    def __init__(self, seconds: float = BUDGET):
        self.end = time.monotonic() + seconds

    def left(self) -> float:
        r = self.end - time.monotonic()
        if r <= 0:
            raise IOError("refresh took too long (deadline passed)")
        return r

    def timeout(self, cap: float = 15.0) -> float:
        return max(0.5, min(cap, self.left()))


def _resolve(url: str, dl: Deadline) -> None:
    """DNS lookup of the url's host within the deadline (getaddrinfo has no timeout of its own:
    run it in a helper thread and give up waiting). The answer lands in the OS cache for the
    real connection. LIMIT: the deadline bound on name lookups therefore only holds when the OS
    (or a local resolver) caches the answer; with no cache the real connection resolves again, and
    that second lookup is not bounded (urllib has no resolver timeout). Connecting to the resolved
    address instead would need SNI/Host handling through urllib, which is not worth the risk here:
    the worst case is a slow start of an instance, never a wrong lib (every hop is host-checked)."""
    u = urllib.parse.urlsplit(url)
    res: list = []

    def work():
        try:
            socket.getaddrinfo(u.hostname, u.port or 443, type=socket.SOCK_STREAM)
            res.append(True)
        except OSError as e:
            res.append(e)
    t = threading.Thread(target=work, daemon=True)
    t.start()
    t.join(dl.timeout())
    if not res:
        raise IOError(f"name lookup for {u.hostname} did not finish within the deadline")
    if res[0] is not True:
        raise res[0]


def _arm(resp, dl: Deadline) -> None:
    """Make the next socket read wait at most what is left of the deadline."""
    try:
        resp.fp.raw._sock.settimeout(dl.timeout())
    except AttributeError:
        pass


def host_ok(url: str, suffixes=ALLOWED_SUFFIXES) -> bool:
    u = urllib.parse.urlsplit(url)
    h = (u.hostname or "").lower()
    return u.scheme == "https" and bool(h) and any(h == x.lstrip(".") or h.endswith(x)
                                                   for x in suffixes)


class SafeRedirect(urllib.request.HTTPRedirectHandler):
    """Refuses a redirect to anything that is not https on an allowed host (urllib would
    follow any scheme/host the server names)."""

    def __init__(self, suffixes=ALLOWED_SUFFIXES):
        self.suffixes = suffixes

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not host_ok(newurl, self.suffixes):
            raise IOError(f"refusing redirect to {newurl!r}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


def _get(url: str, dl: Deadline, follow: bool = True, limit: int = MAX_DB):
    """(status, headers, body). Refuses non-https / foreign hosts (also after redirects) and
    bodies over `limit` (an error, not a silent cut)."""
    if not host_ok(url):
        raise IOError(f"refusing {url!r}")
    _net.check("hotfix")
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Encoding": "identity"})
    opener = urllib.request.build_opener(SafeRedirect() if follow else _NoRedirect())
    try:
        _resolve(url, dl)
        with _net.urlopen("hotfix", req, timeout=dl.timeout(), opener=opener) as r:
            buf = bytearray()
            while True:
                _arm(r, dl)
                chunk = r.read1(65536) if hasattr(r, "read1") else r.read(65536)
                if not chunk:
                    break
                buf += chunk
                if len(buf) > limit:
                    raise IOError(f"answer larger than {limit} bytes")
                dl.left()
            return r.status, dict(r.headers), bytes(buf)
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), b""


# -- small state file: when did we last ask ------------------------------------------------
def _state() -> dict:
    try:
        return json.loads((deps() / "state.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save_state(st: dict) -> None:
    _atomic_write(deps() / "state.json", json.dumps(st, indent=1).encode("utf-8"))


def due(key: str, now: float | None = None) -> bool:
    """True when `key` ("rules" or "lib:<Image>") was not checked successfully in the last
    day (or unsuccessfully in the last hour)."""
    now = time.time() if now is None else now
    e = _state().get(key) or {}
    ok, tried = float(e.get("ok", 0)), float(e.get("tried", 0))
    return now - ok >= DAY and now - tried >= RETRY


def _mark(key: str, ok: bool, now: float | None = None, **info) -> None:
    """Record an attempt. Never raises: a read-only cache dir must not fail a re-patch."""
    try:
        now = time.time() if now is None else now
        st = _state()
        e = st.setdefault(key, {})
        e["tried"] = now
        if ok:
            e["ok"] = now
        e.update(info)
        _save_state(st)
    except OSError:
        pass


# -- the rules --------------------------------------------------------------------------
def snapshot() -> dict:
    return json.loads(SNAPSHOT.read_text(encoding="utf-8"))


def snapshot_stamp() -> int:
    return int((snapshot().get("source") or {}).get("stamp", 0))


def cached_rules() -> dict | None:
    try:
        d = json.loads((deps() / "rules.json").read_text(encoding="utf-8"))
        return d if isinstance(d.get("packages"), list) else None
    except (OSError, ValueError):
        return None


def effective_rules() -> tuple[list[dict], str, int]:
    """(packages, where from, stamp): the cached fetch when it is newer than the committed
    snapshot, else the snapshot."""
    snap = snapshot()
    sstamp = int((snap.get("source") or {}).get("stamp", 0))
    cached = cached_rules()
    cstamp = int((cached or {}).get("source", {}).get("stamp", 0)) if cached else 0
    if cached and cstamp > sstamp:
        return cached["packages"], f"fetched from BlueStacks (config db {cstamp})", cstamp
    return snap["packages"], f"committed snapshot (config db {sstamp})", sstamp


def rules_hash() -> str:
    """Identity of the rules that would be shipped (not of the db stamp: a newer db with the
    same hotfix rules changes nothing and must not re-patch)."""
    pk = effective_rules()[0]
    return hashlib.sha256(json.dumps(pk, sort_keys=True).encode("utf-8")).hexdigest()


def hotfix_subset(db: dict) -> list[dict]:
    """The packages of a config db that have a "hotfix": "true" rule, reduced to those rules
    (same shape as the committed snapshot). Sorted by package name."""
    out = []
    for p in db.get("packages", []):
        if not isinstance(p, dict) or not isinstance(p.get("pkgname"), str):
            continue
        rules = [r for r in p.get("rules", []) if isinstance(r, dict) and r.get("hotfix") == "true"]
        if rules:
            out.append({"pkgname": p["pkgname"], "rules": rules})
    out.sort(key=lambda p: p["pkgname"].lower())
    return out


def config_db_location(dl: Deadline | None = None) -> tuple[str, int]:
    """(url, unix time) of the current config db: the redirect target of get_config_file_info.
    Must be https on *.bluestacks.com with a plausible stamp (not in the future)."""
    code, hdr, _ = _get(CONFIG_INFO, dl or Deadline(), follow=False)
    loc = {k.lower(): v for k, v in hdr.items()}.get("location", "")
    m = STAMP_RE.search(urllib.parse.urlsplit(loc).path)
    if code not in (301, 302, 307) or not m or not host_ok(loc):
        raise IOError(f"unexpected answer from get_config_file_info: {code} {loc!r}")
    stamp = int(m.group(1))
    if stamp > time.time() + DAY:
        raise IOError(f"config db stamp {stamp} is in the future")
    return loc, stamp


def fetch_rules(dl: Deadline | None = None, have_stamp: int = 0) -> dict | None:
    """Download the current config db and reduce it to the hotfix rules. None when the
    server's db is not newer than `have_stamp`. Raises IOError on anything odd."""
    dl = dl or Deadline()
    url, stamp = config_db_location(dl)
    if stamp <= have_stamp:
        return None
    code, _, body = _get(url, dl)
    if code != 200:
        raise IOError(f"config db download failed: {code}")
    db = json.loads(body.decode("utf-8"))
    pk = hotfix_subset(db)
    base = len(snapshot().get("packages", []))
    if len(pk) < max(20, base // 2):       # a truncated or different file: don't trust it
        raise IOError(f"config db has only {len(pk)} hotfix packages (snapshot {base})")
    return {"source": {"url": url, "stamp": stamp, "packages_total": len(db.get("packages", [])),
                       "fetched": time.strftime("%Y-%m-%d")}, "packages": pk}


def refresh_rules(force: bool = False, seconds: float = BUDGET) -> str:
    """Fetch the rules into the cache when due (or forced). Returns a one-line status.
    Never raises: offline, a bad answer or an unwritable cache mean the snapshot / the older
    cache stays in use."""
    if offline():
        return "rules: online refresh is off"
    if not force and not due("rules"):
        return "rules: checked within the last day"
    try:
        have = max(snapshot_stamp(), int((cached_rules() or {}).get("source", {}).get("stamp", 0)))
        new = fetch_rules(Deadline(seconds), have_stamp=have)
        _mark("rules", True, error="")
        if new is None:
            return f"rules: up to date ({effective_rules()[1]})"
        _atomic_write(deps() / "rules.json", json.dumps(new, indent=1).encode("utf-8"))
    except Exception as e:      # noqa: BLE001 - offline, rate limit, bad file, read-only cache
        _mark("rules", False, error=str(e)[:200])
        return f"rules: refresh failed ({e}); using {effective_rules()[1]}"
    return f"rules: fetched {len(new['packages'])} hotfix packages (config db {new['source']['stamp']})"


def diff_rules(old: list[dict], new: list[dict]) -> dict:
    o = {p["pkgname"]: p for p in old}
    n = {p["pkgname"]: p for p in new}
    key = lambda p: json.dumps(p["rules"], sort_keys=True)
    return {"added": sorted(set(n) - set(o)), "removed": sorted(set(o) - set(n)),
            "changed": sorted(k for k in set(o) & set(n) if key(o[k]) != key(n[k]))}


# -- the library --------------------------------------------------------------------------
def lib_dir(image: str) -> Path:
    return deps() / image


def known_libs() -> dict:
    try:
        return json.loads(KNOWN_LIBS.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def is_known(image: str, version: str, sha: str) -> bool:
    return (known_libs().get(image) or {}).get(version) == sha


def _build_tuple(build: str) -> tuple[int, ...]:
    try:
        return tuple(int(x) for x in build.split("."))
    except ValueError:
        return ()


def fallback_allowed(client_build: str = "") -> bool:
    """May this image be given the lib that is only served to 5.22+ clients? Only when it was
    installed from a client build >= 5.22.290 (its manifest's client_build), or on request."""
    if os.environ.get("OST_HPP_FALLBACK") == "1":
        return True
    b = _build_tuple(client_build)
    return bool(b) and b[:3] >= FALLBACK_MIN_BUILD


def _accepted_path() -> Path:
    return deps() / "accepted_libs.json"


def accepted_shas() -> set[str]:
    """sha256 of unlisted libs the user accepted with --accept-new-hpp-lib (persistent)."""
    try:
        v = json.loads(_accepted_path().read_text(encoding="utf-8"))
        return {x for x in v if isinstance(x, str)}
    except (OSError, ValueError, TypeError):
        return set()


def remember_accepted(sha: str) -> None:
    if sha and sha not in accepted_shas():
        _atomic_write(_accepted_path(), json.dumps(sorted(accepted_shas() | {sha})).encode())


def lib_cached(image: str, client_build: str | None = None) -> tuple[str, bytes, dict] | None:
    """(file name, bytes, info) of the cached lib, or None. A lib that was fetched under the
    5.22 fallback only counts for images allowed to use it (client_build=None: no such check,
    for inspection)."""
    d = lib_dir(image)
    so, info = d / "lib.so", d / "version.txt"
    if not so.exists():
        return None
    lines = info.read_text().splitlines() if info.exists() else []
    try:
        data = so.read_bytes()
    except OSError:
        return None
    meta = {"so_version": lines[0] if lines else "", "sha256": lines[1] if len(lines) > 1 else "",
            "player_version": lines[4] if len(lines) > 4 else "",
            "accepted": len(lines) > 5 and lines[5] == "accepted"}
    # the bytes on disk must be the ones version.txt names (a torn write, a hand edit, an old
    # cache from before the pin): everything that ships goes through this check
    meta["verified"] = hashlib.sha256(data).hexdigest() == meta["sha256"]
    if client_build is not None and meta["player_version"] in FALLBACK_PLAYER_VERSIONS \
            and not fallback_allowed(client_build):
        return None
    name = lines[3] if len(lines) > 3 and lines[3] else "libhpp64.so"
    return name, data, meta


def shippable_lib(image: str, client_build: str = "", accept: bool = False):
    """(file name, bytes, info) of the cached lib when it may go into a ramdisk, else None:
    its bytes hash to what version.txt says AND the hash is on the committed known list, or
    it was accepted before (accepted_libs.json) or when fetched with accepting on now (follow).
    With OST_HPP_PIN set only a lib with exactly that sha256 qualifies."""
    have = lib_cached(image, client_build)
    if not have:
        return None
    meta = have[2]
    if not meta["verified"]:
        return None
    pin = os.environ.get("OST_HPP_PIN", "")
    if pin and meta["sha256"] != pin:
        return None
    if is_known(image, meta["so_version"], meta["sha256"]) or meta["sha256"] in accepted_shas()             or (accept and meta["accepted"]):
        return have
    return None


def lib_query(image: str, player_version: str, dl: Deadline | None = None) -> tuple[str, str]:
    """(so_version, cdn url) the cloud serves for this image + client build ("", "" = none)."""
    q = urllib.parse.urlencode({"oem": "nxt", "player_version": player_version,
                                "android_image": image})
    code, _, body = _get(f"{LIB_API}?{q}", dl or Deadline(), limit=1 << 16)
    if code != 200:
        raise IOError(f"get_patch_so_file: HTTP {code}")
    meta = json.loads(body.decode() or "null") or {}
    ver, cdn = meta.get("so_version") or "", meta.get("so_file_cdn_url") or ""
    if cdn and (not host_ok(cdn) or not re.fullmatch(r"v?[0-9][0-9A-Za-z._-]{0,30}", ver)):
        raise IOError(f"refusing odd hotfix lib answer: {ver!r} {cdn!r}")
    return ver, cdn


def validate_lib_zip(image: str, body: bytes) -> tuple[str, bytes]:
    """(member name, .so bytes) of a lib zip, or ValueError: one libhpp32/64.so of the right name
    for the image, at most MAX_LIB uncompressed, ELF of the right class and machine (Nougat32:
    32-bit x86, the others x86-64)."""
    want32 = image == "Nougat32"
    with zipfile.ZipFile(io.BytesIO(body)) as z:
        infos = z.infolist()
        if sum(i.file_size for i in infos) > MAX_LIB or len(infos) > 8:
            raise ValueError("zip too large or too many members")
        sos = [i for i in infos if LIB_NAME_RE.fullmatch(i.filename)]
        if len(sos) != 1:
            raise ValueError(f"zip must hold exactly one libhpp32/64.so, has {[i.filename for i in infos]}")
        info = sos[0]
        if LIB_NAME_RE.fullmatch(info.filename).group(1) != ("32" if want32 else "64"):
            raise ValueError(f"{info.filename} is the wrong lib for {image}")
        with z.open(info) as f:
            data = f.read(MAX_LIB + 1)
    if len(data) > MAX_LIB or len(data) < 64:
        raise ValueError("lib size out of range")
    cls, order, etype = data[4], data[5], int.from_bytes(data[16:18], "little")
    machine = int.from_bytes(data[18:20], "little")
    if data[:4] != b"\x7fELF" or (cls, machine) != ((1, 3) if want32 else (2, 62)) \
            or order != 1 or etype != 3:
        raise ValueError(f"not a {'32-bit x86' if want32 else 'x86-64'} little-endian shared object "
                         f"(class {cls}, data {order}, type {etype}, machine {machine})")
    return info.filename.rsplit("/", 1)[-1], data


def refresh_lib(image: str, force: bool = False, seconds: float = BUDGET,
                client_build: str = "", accept: bool = False, persist: bool = False) -> str:
    """Make the cache hold the newest lib BlueStacks serves for `image` - when it is on the
    known list (hpp_known_libs.json); an unlisted one is only taken with accept=True /
    the explicit accept argument (the caller decides: --accept-new-hpp-lib, the follow setting;
    the environment is not read for it). persist=True (--accept-new-hpp-lib) also remembers the
    accepted sha256 for good. Never raises."""
    key = f"lib:{image}"
    if offline():
        return f"{image}: online refresh is off"
    if not force and not due(key):
        return f"{image}: lib checked within the last day"
    pin = os.environ.get("OST_HPP_PIN", "")
    try:
        dl = Deadline(seconds)
        asks = [os.environ.get("OST_HPP_PLAYER_VERSION", PLAYER_VERSION)]
        if fallback_allowed(client_build):
            asks += [v for v in FALLBACK_PLAYER_VERSIONS if v not in asks]
        ver = cdn = used = ""
        for pv in asks:
            ver, cdn = lib_query(image, pv, dl)
            if cdn and ver:
                used = pv
                break
        if not (cdn and ver):
            _mark(key, True, so_version="")
            return f"{image}: BlueStacks serves no hotfix lib for it" + \
                   (" (Tiramisu64 images from before client build 5.22.290 get none)"
                    if image == "Tiramisu64" and len(asks) == 1 else "")
        cached = shippable_lib(image, client_build, accept)
        if cached and cached[2]["so_version"] == ver and not pin:
            if persist and cached[2]["accepted"]:
                remember_accepted(cached[2]["sha256"])
            _mark(key, True, so_version=ver)
            return f"{image}: lib {ver} is current"
        code, _, body = _get(cdn, dl, limit=MAX_LIB)
        if code != 200 or not body:
            raise IOError(f"lib download failed: HTTP {code}")
        name, data = validate_lib_zip(image, body)
        got = hashlib.sha256(data).hexdigest()
        if pin and got != pin:
            raise IOError(f"hotfix lib sha256 {got} != pinned {pin}")
        listed = is_known(image, ver, got)
        if not listed and not accept:
            _mark(key, True, so_version=ver, unlisted=got)
            return (f"{image}: BlueStacks now serves lib {ver} (sha256 {got[:16]}...), which is not on the "
                    "known list; NOT shipped. Re-patch with --accept-new-hpp-lib (remembered), or turn on "
                    "'follow BlueStacks lib updates' in Settings, to take it")
        d = lib_dir(image)
        _atomic_write(d / f"{ver}.zip", body)
        _atomic_write(d / "lib.so", data)
        _atomic_write(d / "version.txt", f"{ver}\n{got}\n{ver}.zip\n{name}\n{used}\n{'' if listed else 'accepted'}\n".encode())
        if persist and not listed:
            remember_accepted(got)
        _mark(key, True, so_version=ver, unlisted="")
        return f"{image}: lib updated to {ver} (asked as client {used}" + \
               ("" if listed else f"; NOT on the known list, accepted on request, sha256 {got}") + ")"
    except Exception as e:      # noqa: BLE001
        _mark(key, False, error=str(e)[:200])
        have = lib_cached(image, client_build)
        return f"{image}: lib refresh failed ({e}); " + \
            (f"using cached {have[2]['so_version']}" if have else "no cached lib")


def state_token(image: str, client_build: str = "", accept: bool = False) -> str:
    """Identity of the data a patched ramdisk is made from (a hash of the rules that would be
    shipped + the lib's sha, only when that lib may ship under `accept`): part of the image's patch fingerprint, so a refresh that changes
    either re-patches installed images and one that changes nothing does not."""
    lib = shippable_lib(image, client_build, accept)
    return f"rules={rules_hash()[:16]};lib={(lib[2]['sha256'] if lib else '')[:16]}"


# what the last patch run shipped (set by patches/all/30_hpp_hotfix.py, read by images.py under its
# lock): the fingerprint records this, not a recomputation from the live cache (a refresh between
# the patch and the fingerprint would otherwise be recorded as shipped)
LAST_SHIPPED: str | None = None


def shipped_token(lib_sha: str) -> str:
    return f"rules={rules_hash()[:16]};lib={lib_sha[:16]}"
