# -*- coding: utf-8 -*-
"""Refresh / inspect the app-hotfix data (rules + hook libs) from BlueStacks' servers.

  python tools/hotfix_refresh.py --dry-run          fetch, diff against the committed snapshot, change nothing
  python tools/hotfix_refresh.py --update           refresh the cache now (rules + libs of installed images);
                                                    an explicit update also takes a lib that is not on the
                                                    known list (printed with its sha256: add it to
                                                    patches/assets/hpp_known_libs.json)
  python tools/hotfix_refresh.py --write-snapshot   rewrite patches/assets/hpp_hotfix_rules.json from the server

What the requests contain: patches/_hpp.py docstring / NOTES 10aj.2.
"""
from __future__ import annotations

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "frontend"))
from openstacks import hotfix, images  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--update", action="store_true")
    ap.add_argument("--write-snapshot", action="store_true")
    ap.add_argument("--image", action="append", help="images to look at (default: installed)")
    a = ap.parse_args()
    names = a.image or images.installed_images() or ["Pie64", "Rvc64", "Nougat32", "Tiramisu64"]
    hpp = images._hpp_module()
    if a.write_snapshot:
        new = hpp.fetch_rules(have_stamp=0)
        with open(hpp.SNAPSHOT, "w", encoding="utf-8") as f:
            json.dump(new, f, indent=1)
        print(f"wrote {hpp.SNAPSHOT}: {len(new['packages'])} packages, config db "
              f"{new['source']['stamp']}")
        return 0
    if a.update:
        print(hpp.refresh_rules(force=True))
        for n in names:
            print(hpp.refresh_lib(n, force=True, client_build=images.manifest_build(n), accept=True))
        return 0
    for line in hotfix.dry_run(names):
        print(line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
