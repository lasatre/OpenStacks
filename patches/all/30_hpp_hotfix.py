"""BlueStacks' "app hotfix" hook library for games with anti-tamper (Brawl Stars & co).

Some games (com.supercell.brawlstars, com.axlebolt.standoff2, ...) self-kill at startup with
a deliberate SIGILL / fault address 0xdead0000 (the game's own integrity check) unless
BlueStacks hooks them: their patched ART-apex libnativebridge.so / libnativeloader.so ask the
guest binder service bstfilterapps (rules: /data/downloads/.config.db + .config_user.db, key
"hotfix") and, for listed packages, dlopen /data/downloads/.hpp/libhpp64.so inside the app.
That lib hooks libart/libhoudini/dlopen, spoofs /proc files, and writes a per-app
code_cache/libarmhk.so (AArch64) before the game's protected lib is loaded, so the check
passes. Full RE: docs/re/hotfix_hpp_spec.md.

OpenStacks strips com.bluestacks.home, which is the component that downloads the lib
(hourly, from cloud.bluestacks.com/app_player/get_patch_so_file). This patch replaces it:

1. Downloads the per-image libhpp64.zip once (cached in deps/hpp/<image>/<version>.zip,
   re-fetched when a newer so_version is served or on `--repatch`) and ships libhpp*.so
   inside the boot ramdisk (boot/ost/hpp/). The API needs no auth (verified 2026-11-28);
   set OST_HPP_PIN=<sha256> to hard-pin the .so instead of following BlueStacks' updates,
   OST_HPP_PLAYER_VERSION to override the queried client version, OST_HPP_OFFLINE=1 to
   skip the network and use the cache only.
2. Adds the 225 "hotfix": "true" package rules (BlueStacks' own .config.db entries, shipped
   as patches/assets/hpp_hotfix_rules.json) to /data/downloads/.config_user.db - the same
   file 25_gl_map_host.py writes, merged by pkgname so both patches coexist.
3. The boot script copies the lib into /data/downloads/.hpp/ every boot with the same
   chown/chmod com.bluestacks.home uses. The in-image loader does the rest on app start.

If the download fails and the cache is empty the patch is a no-op (the games stay
"unsupported" exactly as before); a subsequent --repatch tries again.
"""
from __future__ import annotations

import hashlib
import json
import sys
import urllib.request
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from _lib import Ramdisk, deps_dir  # noqa: E402

API = "https://cloud.bluestacks.com/app_player/get_patch_so_file"
PLAYER_VERSION = "5.21.550.1031"  # must match what bstprops reports as bst.version
RULES_ASSET = Path(__file__).resolve().parent.parent / "assets" / "hpp_hotfix_rules.json"

BOOT_SCRIPT = r'''#!/boot/bin/sh
# OpenStacks image patch (patches/all/30_hpp_hotfix.py) - runs every boot from stage2.sh
# before Android's init: the app hotfix hook library for anti-tamper games
# (docs/re/hotfix_hpp_spec.md). The patched ART-apex libnativebridge/libnativeloader
# dlopen /data/downloads/.hpp/libhpp64.so for apps on the hotfix rule list.
dir=/data/downloads/.hpp
src=/boot/ost/hpp
if [ -d $src ]; then
    if [ ! -d $dir ]; then
        mkdir -p $dir
    fi
    chmod 755 $dir
    for so in $src/*.so; do
        name=`basename $so`
        dst=$dir/$name
        new=`md5sum $so | cut -d ' ' -f 1`
        old=`md5sum $dst 2>/dev/null | cut -d ' ' -f 1`
        if [ "$new" != "$old" ]; then
            cp $so $dst
            chown 1000:1000 $dst
            chmod 755 $dst
            echo "ost: installed $dst" > /dev/kmsg
        fi
    done
fi
'''

HOOK = '[ -f /boot/ost/ost_hpp.sh ] && . /boot/ost/ost_hpp.sh   # OpenStacks patch (app hotfix)\n'
ANCHOR = 'log_echo "Starting Android"'


def _fetch_lib(image: str) -> list[tuple[str, bytes]] | None:
    """Ask the cloud for the per-image hook lib; return [(name, bytes), ...] or None."""
    version = __import__("os").environ.get("OST_HPP_PLAYER_VERSION", PLAYER_VERSION)
    pin = __import__("os").environ.get("OST_HPP_PIN", "")
    offline = __import__("os").environ.get("OST_HPP_OFFLINE") == "1"
    cache = deps_dir("hpp", image)
    so_cache = cache / "lib.so"
    info_cache = cache / "version.txt"
    if not offline:
        url = f"{API}?oem=nxt&player_version={version}&android_image={image}"
        req = urllib.request.Request(url, headers={"User-Agent": "OpenStacks-patch/1.0"})
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                meta = json.loads(r.read().decode())
            cdn = (meta or {}).get("so_file_cdn_url") or ""
            so_version = (meta or {}).get("so_version") or ""
        except Exception as e:  # noqa: BLE001 - fall back to the cache below
            print(f"30_hpp_hotfix: API unreachable ({e}); trying the cache")
            cdn = so_version = ""
        if cdn and so_version:
            zip_path = cache / f"{so_version}.zip"
            if not zip_path.exists():
                cache.mkdir(parents=True, exist_ok=True)
                req = urllib.request.Request(cdn, headers={"User-Agent": "OpenStacks-patch/1.0"})
                with urllib.request.urlopen(req, timeout=300) as r:
                    zip_path.write_bytes(r.read())
            with zipfile.ZipFile(zip_path) as z:
                files = [(n, z.read(n)) for n in z.namelist() if n.endswith(".so")]
            if not files:
                raise ValueError(f"{cdn}: no .so in the zip")
            data = files[0][1]
            got = hashlib.sha256(data).hexdigest()
            if pin and got != pin:
                raise IOError(f"hotfix lib sha256 {got} != pinned {pin}")
            so_cache.write_bytes(data)
            info_cache.write_text(f"{so_version}\n{got}\n{zip_path.name}\n{files[0][0]}\n")
            return files
    if so_cache.exists():
        name = "libhpp64.so"
        if info_cache.exists():
            lines = info_cache.read_text().splitlines()
            if len(lines) > 3 and lines[3]:
                name = lines[3]
        return [(name, so_cache.read_bytes())]
    return None


def apply(image_dir: Path, image: str) -> None:
    rd_path = image_dir / "initramfs.bin"
    if not rd_path.exists():
        raise FileNotFoundError(f"{rd_path} (patch needs the boot ramdisk)")
    rd = Ramdisk.load(rd_path)

    files = _fetch_lib(image)
    if files is None:
        print("30_hpp_hotfix: no hotfix lib available (download failed and cache empty);"
              " affected games stay unsupported")
        return
    for name, data in files:
        rd.write(f"boot/ost/hpp/{Path(name).name}", data, mode=0o755)
    print(f"30_hpp_hotfix: shipping {', '.join(n for n, _ in files)}")

    # merge the hotfix package rules into the same .config_user.db that 25_gl_map_host
    # writes (25 runs first: keep its wildcard rule, dedupe by pkgname, merge rule lists)
    rules_path = None
    for candidate in ("boot/ost/config_user.db", "boot/ost/ost_config_user.db"):
        if rd.find(candidate) is not None:
            rules_path = candidate
            break
    existing = {"packages": []}
    if rules_path is not None:
        try:
            existing = json.loads(rd.read(rules_path).decode())
            if not isinstance(existing.get("packages"), list):
                existing = {"packages": []}
        except Exception:  # noqa: BLE001 - corrupt file: start over
            existing = {"packages": []}
    by_pkg: dict[str, dict] = {}
    for pkg in existing["packages"]:
        if isinstance(pkg, dict) and isinstance(pkg.get("rules"), list):
            by_pkg[pkg.get("pkgname", "")] = pkg
    ours = json.loads(RULES_ASSET.read_text(encoding="utf-8"))
    added = 0
    for pkg in ours.get("packages", []):
        name = pkg.get("pkgname")
        if not name or not isinstance(pkg.get("rules"), list):
            continue
        if name in by_pkg:
            have = by_pkg[name]["rules"]
            known = {json.dumps(r, sort_keys=True) for r in have}
            for r in pkg["rules"]:
                if json.dumps(r, sort_keys=True) not in known:
                    have.append(r)
        else:
            by_pkg[name] = pkg
        added += 1
    out = {"packages": list(by_pkg.values())}
    # specific packages first, the 25_gl_map_host "*" wildcard last (rule-order safety)
    out["packages"].sort(key=lambda p: p.get("pkgname", "") == "*")
    payload = (json.dumps(out, indent=4) + "\n").encode()
    if rules_path is None:
        rules_path = "boot/ost/config_user.db"
    rd.write(rules_path, payload, mode=0o644)
    print(f"30_hpp_hotfix: {added} hotfix packages -> {rules_path}")

    stage2 = rd.read("boot/stage2.sh").decode()
    if HOOK.strip() not in stage2:
        if ANCHOR not in stage2:
            raise ValueError(f"{image}: stage2.sh has no '{ANCHOR}' line to hook")
        stage2 = stage2.replace(ANCHOR, HOOK + ANCHOR, 1)
        rd.write("boot/stage2.sh", stage2.encode(), mode=0o755)
    rd.write("boot/ost/ost_hpp.sh", BOOT_SCRIPT.encode(), mode=0o755)
    rd.save(rd_path)
