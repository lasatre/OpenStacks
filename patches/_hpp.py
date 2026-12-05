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

Switch: the app's global setting "Keep app compatibility data up to date" (instances.conf
`online_refresh`), or OST_HPP_OFFLINE=1 in the environment, turns every call off; the committed
snapshot and whatever is cached are used.

Pure standard library; imported by the patch and by the front-end (openstacks/hotfix.py).
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

CLOUD = "https://cloud.bluestacks.com"
CONFIG_INFO = CLOUD + "/get_config_file_info"
LIB_API = CLOUD + "/app_player/get_patch_so_file"
UA = "OpenStacks-patch/1.0"
# the client build we report as bst.version (frontend/openstacks/bstprops.py)
PLAYER_VERSION = "5.21.550.1031"
# Tiramisu64's lib is only served to 5.22+ clients (the 5.21 answer is empty): ask again
# with this build when the reported one gets nothing
FALLBACK_PLAYER_VERSIONS = ("5.22.296.1002",)
SNAPSHOT = Path(__file__).resolve().parent / "assets" / "hpp_hotfix_rules.json"
STAMP_RE = re.compile(r"\.config\.db_(\d+)$")
MAX_DB = 32 << 20
DAY = 24 * 3600
RETRY = 3600                    # after a failed attempt (offline): try again in an hour


def deps() -> Path:
    base = os.environ.get("OST_DEPS_DIR") or str(Path(__file__).resolve().parents[1] / "deps")
    return Path(base) / "hpp"


def offline() -> bool:
    return os.environ.get("OST_HPP_OFFLINE") == "1"


# -- small state file: when did we last ask ------------------------------------------------
def _state() -> dict:
    try:
        return json.loads((deps() / "state.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save_state(st: dict) -> None:
    d = deps()
    d.mkdir(parents=True, exist_ok=True)
    (d / "state.json").write_text(json.dumps(st, indent=1), encoding="utf-8")


def due(key: str, now: float | None = None) -> bool:
    """True when `key` ("rules" or "lib:<Image>") was not checked successfully in the last
    day (or unsuccessfully in the last hour)."""
    now = time.time() if now is None else now
    e = _state().get(key) or {}
    ok, tried = float(e.get("ok", 0)), float(e.get("tried", 0))
    return now - ok >= DAY and now - tried >= RETRY


def _mark(key: str, ok: bool, now: float | None = None, **info) -> None:
    now = time.time() if now is None else now
    st = _state()
    e = st.setdefault(key, {})
    e["tried"] = now
    if ok:
        e["ok"] = now
    e.update(info)
    _save_state(st)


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


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


def _get(url: str, timeout: float, follow: bool = True, limit: int = MAX_DB):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Encoding": "identity"})
    opener = urllib.request.build_opener() if follow else urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(req, timeout=timeout) as r:
            return r.status, dict(r.headers), r.read(limit + 1)
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), b""


def config_db_location(timeout: float = 8) -> tuple[str, int]:
    """(url, unix time) of the current config db: the redirect target of get_config_file_info."""
    code, hdr, _ = _get(CONFIG_INFO, timeout, follow=False)
    loc = {k.lower(): v for k, v in hdr.items()}.get("location", "")
    host = urllib.parse.urlsplit(loc).hostname or ""
    m = STAMP_RE.search(urllib.parse.urlsplit(loc).path)
    if code not in (301, 302, 307) or not m or not host.endswith(".bluestacks.com"):
        raise IOError(f"unexpected answer from get_config_file_info: {code} {loc!r}")
    return loc, int(m.group(1))


def fetch_rules(timeout: float = 15, have_stamp: int = 0) -> dict | None:
    """Download the current config db and reduce it to the hotfix rules. None when the
    server's db is not newer than `have_stamp`. Raises IOError on anything odd."""
    url, stamp = config_db_location(timeout)
    if stamp <= have_stamp:
        return None
    code, _, body = _get(url, max(timeout, 30))
    if code != 200 or len(body) > MAX_DB:
        raise IOError(f"config db download failed: {code}, {len(body)} bytes")
    db = json.loads(body.decode("utf-8"))
    pk = hotfix_subset(db)
    base = len(snapshot().get("packages", []))
    if len(pk) < max(20, base // 2):       # a truncated or different file: don't trust it
        raise IOError(f"config db has only {len(pk)} hotfix packages (snapshot {base})")
    return {"source": {"url": url, "stamp": stamp, "packages_total": len(db.get("packages", [])),
                       "fetched": time.strftime("%Y-%m-%d")}, "packages": pk}


def refresh_rules(force: bool = False, timeout: float = 15) -> str:
    """Fetch the rules into the cache when due (or forced). Returns a one-line status.
    Never raises: offline means the snapshot / the older cache stays in use."""
    if offline():
        return "rules: online refresh is off"
    if not force and not due("rules"):
        return "rules: checked within the last day"
    try:
        have = max(snapshot_stamp(), int((cached_rules() or {}).get("source", {}).get("stamp", 0)))
        new = fetch_rules(timeout, have_stamp=have)
    except Exception as e:      # noqa: BLE001 - offline, rate limit, bad file: keep what we have
        _mark("rules", False, error=str(e)[:200])
        return f"rules: refresh failed ({e}); using {effective_rules()[1]}"
    _mark("rules", True, error="")
    if new is None:
        return f"rules: up to date ({effective_rules()[1]})"
    d = deps()
    d.mkdir(parents=True, exist_ok=True)
    tmp = d / "rules.json.tmp"
    tmp.write_text(json.dumps(new, indent=1), encoding="utf-8")
    tmp.replace(d / "rules.json")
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


def lib_cached(image: str) -> tuple[str, bytes, dict] | None:
    """(file name, bytes, info) of the cached lib, or None."""
    d = lib_dir(image)
    so, info = d / "lib.so", d / "version.txt"
    if not so.exists():
        return None
    lines = info.read_text().splitlines() if info.exists() else []
    meta = {"so_version": lines[0] if lines else "", "sha256": lines[1] if len(lines) > 1 else "",
            "player_version": lines[4] if len(lines) > 4 else ""}
    name = lines[3] if len(lines) > 3 and lines[3] else "libhpp64.so"
    return name, so.read_bytes(), meta


def lib_query(image: str, player_version: str, timeout: float = 15) -> tuple[str, str]:
    """(so_version, cdn url) the cloud serves for this image + client build ("", "" = none)."""
    q = urllib.parse.urlencode({"oem": "nxt", "player_version": player_version,
                                "android_image": image})
    code, _, body = _get(f"{LIB_API}?{q}", timeout, limit=1 << 16)
    if code != 200:
        raise IOError(f"get_patch_so_file: HTTP {code}")
    meta = json.loads(body.decode() or "null") or {}
    ver, cdn = meta.get("so_version") or "", meta.get("so_file_cdn_url") or ""
    if cdn:
        u = urllib.parse.urlsplit(cdn)
        if u.scheme != "https" or not (u.hostname or "").endswith(".bluestacks.com") \
                or not re.fullmatch(r"v?[0-9][0-9A-Za-z._-]{0,30}", ver):
            raise IOError(f"refusing odd hotfix lib answer: {ver!r} {cdn!r}")
    return ver, cdn


def refresh_lib(image: str, force: bool = False, timeout: float = 15) -> str:
    """Make the cache hold the newest lib BlueStacks serves for `image`. Never raises."""
    key = f"lib:{image}"
    if offline():
        return f"{image}: online refresh is off"
    if not force and not due(key):
        return f"{image}: lib checked within the last day"
    pin = os.environ.get("OST_HPP_PIN", "")
    try:
        versions = [os.environ.get("OST_HPP_PLAYER_VERSION", PLAYER_VERSION)]
        ver = cdn = used = ""
        for pv in versions + [v for v in FALLBACK_PLAYER_VERSIONS if v not in versions]:
            ver, cdn = lib_query(image, pv, timeout)
            if cdn and ver:
                used = pv
                break
        if not (cdn and ver):
            _mark(key, True, so_version="")
            return f"{image}: BlueStacks serves no hotfix lib for it"
        cached = lib_cached(image)
        if cached and cached[2]["so_version"] == ver and not pin:
            _mark(key, True, so_version=ver)
            return f"{image}: lib {ver} is current"
        d = lib_dir(image)
        d.mkdir(parents=True, exist_ok=True)
        zip_path = d / f"{ver}.zip"
        if not zip_path.exists():
            code, _, body = _get(cdn, max(timeout, 60), limit=8 << 20)
            if code != 200 or not body:
                raise IOError(f"lib download failed: HTTP {code}")
            zip_path.write_bytes(body)
        with zipfile.ZipFile(zip_path) as z:
            files = [(n, z.read(n)) for n in z.namelist() if n.endswith(".so")]
        if not files or files[0][1][:4] != b"\x7fELF":
            raise ValueError(f"{cdn}: no ELF .so in the zip")
        data = files[0][1]
        got = hashlib.sha256(data).hexdigest()
        if pin and got != pin:
            raise IOError(f"hotfix lib sha256 {got} != pinned {pin}")
        (d / "lib.so").write_bytes(data)
        (d / "version.txt").write_text(f"{ver}\n{got}\n{zip_path.name}\n{files[0][0]}\n{used}\n")
        _mark(key, True, so_version=ver)
        return f"{image}: lib updated to {ver} (asked as client {used})"
    except Exception as e:      # noqa: BLE001
        _mark(key, False, error=str(e)[:200])
        have = lib_cached(image)
        return f"{image}: lib refresh failed ({e}); " + \
            (f"using cached {have[2]['so_version']}" if have else "no cached lib")


def state_token(image: str) -> str:
    """Identity of the data a patched ramdisk was made from (rules stamp + lib sha): part of
    the image's patch fingerprint, so a refresh re-patches installed images."""
    lib = lib_cached(image)
    return f"rules={effective_rules()[2]};lib={(lib[2]['sha256'] if lib else '')[:16]}"
