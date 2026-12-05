"""Front-end side of the app-hotfix data refresh (NOTES 10aj.2; the logic is patches/_hpp.py).

Rules (which games get BlueStacks' hotfix hook) and the hook library are fetched from
BlueStacks' own servers at most once a day, when an instance starts, unless the global setting
`online_refresh` is off. A refresh changes the image's patch fingerprint, so images.ensure_patched
then re-patches the boot ramdisk before QEMU starts. Offline: the committed snapshot and the
last cached copy are used."""
from __future__ import annotations

from . import images, paths


def configure(g) -> None:
    """Apply the global setting to images.apply_patches (env switches for the patch)."""
    images.ONLINE_REFRESH = bool(getattr(g, "online_refresh", True))


def refresh_if_due(image: str, g) -> list[str]:
    """Daily refresh of the rules and of `image`'s lib. Returns notes for the launch warnings
    (only when something changed). Never raises."""
    configure(g)
    if not images.ONLINE_REFRESH:
        return []
    try:
        hpp = images._hpp_module()
        msgs = [hpp.refresh_rules(), hpp.refresh_lib(image)]
    except Exception:       # noqa: BLE001
        return []
    return [f"app hotfix data: {m}" for m in msgs if any(w in m for w in ("fetched", "updated"))]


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
        url, stamp = hpp.config_db_location()
        out.append(f"server: {url} (stamp {stamp})")
        new = hpp.fetch_rules(have_stamp=0)
        d = hpp.diff_rules(snap["packages"], new["packages"])
        out.append(f"fetched: {len(new['packages'])} hotfix packages of "
                   f"{new['source']['packages_total']} in the db")
        out.append(f"vs snapshot: +{len(d['added'])} {d['added']}  -{len(d['removed'])} "
                   f"{d['removed']}  changed {len(d['changed'])} {d['changed']}")
        out.append("would be used: " + ("the fetched copy" if stamp > hpp.snapshot_stamp()
                                         else "the snapshot (not newer)"))
    for n in image_names:
        have = hpp.lib_cached(n)
        line = f"{n}: cached lib " + (have[2]["so_version"] if have else "none")
        if fetch:
            try:
                for pv in [hpp.PLAYER_VERSION, *hpp.FALLBACK_PLAYER_VERSIONS]:
                    ver, cdn = hpp.lib_query(n, pv)
                    if cdn:
                        line += f"; server serves {ver} to client {pv}"
                        break
                else:
                    line += "; server serves none"
            except Exception as e:     # noqa: BLE001
                line += f"; query failed ({e})"
        out.append(line)
    return out
