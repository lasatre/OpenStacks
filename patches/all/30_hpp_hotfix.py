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
   skip the network and use the cache only. patches/_hpp.py owns all of it (what the requests
   contain, the daily refresh, the switch; NOTES 10aj.2).
2. Adds the "hotfix": "true" package rules (BlueStacks' own .config.db entries: the committed
   snapshot patches/assets/hpp_hotfix_rules.json, or a newer copy fetched from BlueStacks) to /data/downloads/.config_user.db - the same
   file 25_gl_map_host.py writes, merged by pkgname so both patches coexist.
3. The boot script copies the lib into /data/downloads/.hpp/ every boot with the same
   chown/chmod com.bluestacks.home uses. The in-image loader does the rest on app start.

If the download fails and the cache is empty the patch is a no-op (the games stay
"unsupported" exactly as before); a subsequent --repatch tries again.
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from _lib import Ramdisk  # noqa: E402
import _hpp  # noqa: E402
import _net  # noqa: E402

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


def _lib_files(image: str) -> list[tuple[str, bytes]] | None:
    """The hook lib for `image` from the cache; fetched first when the cache has none for this
    image or a refresh was asked for (--repatch sets OST_HPP_REFRESH=1). The image's client build
    (OST_HPP_CLIENT_BUILD, from its manifest) decides whether the 5.22-only lib may be used."""
    build = os.environ.get("OST_HPP_CLIENT_BUILD", "")
    accept = os.environ.get("OST_HPP_ACCEPT") == "1" or os.environ.get("OST_HPP_FOLLOW") == "1"
    force = os.environ.get("OST_HPP_REFRESH") == "1"
    if force or _hpp.shippable_lib(image, build, accept) is None:
        print("30_hpp_hotfix:", _hpp.refresh_lib(image, force=True, client_build=build, accept=accept,
                                                 persist=os.environ.get("OST_HPP_ACCEPT") == "1"))
    # only a lib that hashes to its version.txt and is listed (or accepted while accepting)
    have = _hpp.shippable_lib(image, build, accept)
    if have and os.environ.get("OST_HPP_ACCEPT") == "1" and have[2]["accepted"]:
        _hpp.remember_accepted(have[2]["sha256"])      # --accept-new-hpp-lib sticks
    return [(have[0], have[1])] if have else None


def apply(image_dir: Path, image: str) -> None:
    rd_path = image_dir / "initramfs.bin"
    if not rd_path.exists():
        raise FileNotFoundError(f"{rd_path} (patch needs the boot ramdisk)")
    rd = Ramdisk.load(rd_path)

    _hpp.LAST_SHIPPED = None
    files = _lib_files(image)
    if files is None:
        _hpp.LAST_SHIPPED = _hpp.shipped_token("")
        print("30_hpp_hotfix: no hotfix lib available (download failed and cache empty);"
              " affected games stay unsupported")
        if not _hpp.refresh_allowed():
            _net.note("app-fix library skipped: offline (games that need BlueStacks' patching stay unsupported until it is fetched)")
        return
    for name, data in files:
        rd.write(f"boot/ost/hpp/{Path(name).name}", data, mode=0o755)
    print(f"30_hpp_hotfix: shipping {', '.join(n for n, _ in files)}")
    shipped_sha = hashlib.sha256(files[0][1]).hexdigest()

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
    print("30_hpp_hotfix:", _hpp.refresh_rules(force=os.environ.get("OST_HPP_REFRESH") == "1"))
    packages, origin, _stamp = _hpp.effective_rules()
    print(f"30_hpp_hotfix: rules from the {origin}")
    added = 0
    for pkg in packages:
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
    _hpp.LAST_SHIPPED = _hpp.shipped_token(shipped_sha)
