"""Front-end side of the app-hotfix data refresh (NOTES 10aj.2, 10aj.6; the logic is patches/_hpp.py).

Rules (which games get BlueStacks' hotfix hook) and the hook library are fetched from
BlueStacks' own servers at most once a day, when an instance starts, unless the global setting
`online_refresh` is off. A refresh that changes what would be shipped changes the image's patch
fingerprint, so images.ensure_patched then re-patches the boot ramdisk before QEMU starts.
Offline: the committed snapshot and the last cached copy are used. A library that is not on the
committed list of known hashes is not shipped unless `follow_lib_updates` is on."""
from __future__ import annotations

from pathlib import Path
from typing import Callable, Optional

from . import images, netpolicy, paths


def configure(g) -> None:
    """Apply the global settings to images.apply_patches (env switches for the patch). Called
    when the manager / player opens, after the Settings dialog is saved, and at each start."""
    netpolicy.configure(g)                 # the network policy: Offline and the per-feature switches (10aq)
    images.ONLINE_REFRESH = (bool(getattr(g, "online_refresh", True))
                             and not getattr(g, "offline", False))
    images.FOLLOW_LIB_UPDATES = bool(getattr(g, "follow_lib_updates", False))


def refresh_if_due(image: str, g, progress: Optional[Callable[[str], None]] = None) -> list[str]:
    """Daily refresh of the rules and of `image`'s lib (20 s in all for each). Returns notes for
    the launch warnings (only when something changed or was refused). Never raises."""
    configure(g)
    if not images.ONLINE_REFRESH:
        return []
    try:
        hpp = images._hpp_module()
        due = hpp.due("rules") or hpp.due(f"lib:{image}")
        if due and progress:
            progress("Checking BlueStacks' app-compatibility data...")
        build = images.manifest_build(image, Path(g.resolved_assets_dir(image)).parent)
        msgs = [hpp.refresh_rules(), hpp.refresh_lib(image, client_build=build,
                                                      accept=images.FOLLOW_LIB_UPDATES)]
        if due and progress:
            progress("; ".join(m for m in msgs if "checked within" not in m)[:200])
    except Exception:       # noqa: BLE001
        return []
    return [f"app hotfix data: {m}" for m in msgs
            if any(w in m for w in ("fetched", "updated", "NOT shipped"))]


def dry_run(image_names: list[str], fetch: bool = True) -> list[str]:
    """Lines describing what a refresh would do, without touching the cache or any image."""
    hpp = images._hpp_module()
    out = []
    snap = hpp.snapshot()
    out.append(f"snapshot: {len(snap['packages'])} hotfix packages, config db "
               f"{snap.get('source', {}).get('stamp', 0)}")
    cached = hpp.cached_rules()
    out.append("cache: " + (f"{len(cached['packages'])} packages, config db "
                            f"{cached['source']['stamp']}" if cached else "empty"))
    if fetch:
        dl = hpp.Deadline()
        url, stamp = hpp.config_db_location(dl)
        out.append(f"server: {url} (stamp {stamp})")
        new = hpp.fetch_rules(dl, have_stamp=0)
        d = hpp.diff_rules(snap["packages"], new["packages"])
        out.append(f"fetched: {len(new['packages'])} hotfix packages of "
                   f"{new['source']['packages_total']} in the db")
        out.append(f"vs snapshot: +{len(d['added'])} {d['added']}  -{len(d['removed'])} "
                   f"{d['removed']}  changed {len(d['changed'])} {d['changed']}")
        out.append("would be used: " + ("the fetched copy" if stamp > hpp.snapshot_stamp()
                                         else "the snapshot (not newer)"))
    for n in image_names:
        have = hpp.lib_cached(n)
        build = images.manifest_build(n)
        line = f"{n} (client build {build or '?'}): cached lib " + (have[2]["so_version"] if have else "none")
        if fetch:
            try:
                asks = [hpp.PLAYER_VERSION] + (list(hpp.FALLBACK_PLAYER_VERSIONS)
                                               if hpp.fallback_allowed(build) else [])
                for pv in asks:
                    dl = hpp.Deadline()
                    ver, cdn = hpp.lib_query(n, pv, dl)
                    if cdn:
                        _, _, body = hpp._get(cdn, dl, limit=hpp.MAX_LIB)
                        _, data = hpp.validate_lib_zip(n, body)
                        import hashlib
                        sha = hashlib.sha256(data).hexdigest()
                        line += (f"; server serves {ver} to client {pv}, sha256 {sha[:16]}... "
                                 + ("= on the known list (would be shipped)" if hpp.is_known(n, ver, sha)
                                    else "NOT on the known list (kept out)"))
                        break
                else:
                    line += "; server serves none" + (
                        " (5.22-only lib not used for this image's build)" if n == "Tiramisu64"
                        and not hpp.fallback_allowed(build) else "")
            except Exception as e:     # noqa: BLE001
                line += f"; query failed ({e})"
        out.append(line)
    return out
