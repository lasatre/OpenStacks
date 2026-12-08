"""Update notice: is there a newer OpenStacks release on GitHub? (NOTES 10aj.3)

Asks GitHub's public API (no token, no account) for the latest published release of
lasatre/OpenStacks at most once a day; the global setting `update_check` turns it off. The only
thing sent is the HTTPS request itself (User-Agent "OpenStacks-update-check/<version>"); no
install or machine id. A newer release gives a notice with a link to its page: nothing is ever
downloaded or installed. Offline, rate-limited (403/429) or any other failure is silent (the
next try is an hour later). No Qt here; the manager runs `check()` on a thread."""
from __future__ import annotations

import json
import re
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Callable, Optional

from . import __version__, netpolicy, paths

REPO = "lasatre/OpenStacks"
API = f"https://api.github.com/repos/{REPO}/releases/latest"
DAY = 24 * 3600
RETRY = 3600
STATE = paths.CONF_DIR / "update_check.json"


def parse_version(tag: str) -> Optional[tuple[int, ...]]:
    """'v0.5.0' -> (0, 5, 0); None for anything that is not dotted numbers (pre-release
    suffixes included: those are never offered)."""
    m = re.fullmatch(r"[vV]?(\d+(?:\.\d+){0,3})", (tag or "").strip())
    return tuple(int(x) for x in m.group(1).split(".")) if m else None


def is_newer(tag: str, current: str = __version__) -> bool:
    a, b = parse_version(tag), parse_version(current)
    if a is None or b is None:
        return False
    n = max(len(a), len(b))
    return a + (0,) * (n - len(a)) > b + (0,) * (n - len(b))


def _load(path: Path) -> dict:
    try:
        d = json.loads(path.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _save(path: Path, st: dict) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(st, indent=1), encoding="utf-8")
    except OSError:
        pass


HOSTS = ("api.github.com", "github.com")


def _host_ok(url: str) -> bool:
    u = urllib.parse.urlsplit(url)
    return u.scheme == "https" and (u.hostname or "").lower() in HOSTS


class _SafeRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect is followed only to https on api.github.com / github.com."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not _host_ok(newurl):
            raise OSError(f"refusing redirect to {newurl!r}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _open(req: urllib.request.Request, timeout: float):
    return netpolicy.urlopen("update", req, timeout=timeout,
                             opener=urllib.request.build_opener(_SafeRedirect()))


def fetch_latest(timeout: float = 6.0) -> Optional[dict]:
    """The latest release's {tag, url, name} from GitHub, or None on any failure."""
    req = urllib.request.Request(API, headers={
        "User-Agent": f"OpenStacks-update-check/{__version__}",
        "Accept": "application/vnd.github+json"})
    try:
        with _open(req, timeout) as r:
            d = json.loads(r.read(1 << 20).decode("utf-8"))
    except Exception:       # noqa: BLE001 - offline, 403/429 rate limit, 404, bad JSON: silent
        return None
    if not isinstance(d, dict) or d.get("draft") or d.get("prerelease"):
        return None
    tag, url = str(d.get("tag_name") or ""), str(d.get("html_url") or "")
    if not url.startswith(f"https://github.com/{REPO}/"):
        return None
    return {"tag": tag, "url": url, "name": str(d.get("name") or tag)}


def check(g, fetch: Callable[[], Optional[dict]] = fetch_latest, state_path: Path = STATE,
          now: Optional[float] = None, current: str = __version__) -> Optional[dict]:
    """The release to announce ({tag, url, name}) or None. Contacts GitHub at most once a
    day (an hour after a failure) and never when the setting is off; in between the last
    answer is reused. A release the user dismissed is not announced again."""
    if not getattr(g, "update_check", True) or not netpolicy.allowed("update"):
        return None
    now = time.time() if now is None else now
    st = _load(state_path)
    last_ok, last_try = float(st.get("ok", 0)), float(st.get("tried", 0))
    if now - last_ok >= DAY and now - last_try >= RETRY:
        st["tried"] = now
        rel = fetch()
        if rel:
            st["ok"] = now
            st["latest"] = rel
        _save(state_path, st)
    rel = st.get("latest")
    if isinstance(rel, dict) and is_newer(rel.get("tag", ""), current) \
            and rel.get("tag") != st.get("dismissed"):
        return rel
    return None


def dismiss(tag: str, state_path: Path = STATE) -> None:
    st = _load(state_path)
    st["dismissed"] = tag
    _save(state_path, st)
