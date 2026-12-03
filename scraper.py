"""
Fetches Claude.ai plan usage limits (session + weekly) using
the current browser session cookies for authentication.

Endpoint: GET /api/organizations/{org_uuid}/usage
Response shape:
  {
    "five_hour":  { "utilization": 96.0, "resets_at": "<iso>" },   <- session
    "seven_day":  { "utilization": 73.0, "resets_at": "<iso>" },   <- weekly
    "limits": [ ..., { "kind": "weekly_scoped", "percent": 2,
                       "scope": { "model": { "display_name": "Fable" } } } ],
    ...
  }
"limits" carries the Fable weekly share (50% of weekly on Max plans); absent
on plans without it.

The browser used for cookie extraction is read from
~/.config/claude-ticker/config.json (key: "browser"). Defaults to "chrome".
"""

import platform
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Optional

import browser_cookie3
import certifi
import requests

from config import SUPPORTED_BROWSERS, get_browser

BASE = "https://claude.ai"

# Supported browser names - must match browser_cookie3 function names exactly
_BROWSER_NAMES = frozenset({"chrome", "chromium", "brave", "firefox", "safari", "edge"})

# Cloudflare scores the User-Agent against the browser that earned cf_clearance,
# so send one that matches where the cookies came from. Chromium family = Chrome UA.
_WIN = platform.system() == "Windows"
_OS_CHROME = (
    "Windows NT 10.0; Win64; x64" if _WIN else "Macintosh; Intel Mac OS X 10_15_7"
)
_OS_FIREFOX = (
    "Windows NT 10.0; Win64; x64" if _WIN else "Macintosh; Intel Mac OS X 10.15"
)
_CHROME_UA = (
    f"Mozilla/5.0 ({_OS_CHROME}) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/140.0.0.0 Safari/537.36"
)
_USER_AGENTS = {
    "firefox": f"Mozilla/5.0 ({_OS_FIREFOX}; rv:143.0) Gecko/20100101 Firefox/143.0",
    "safari": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 "
        "(KHTML, like Gecko) Version/18.6 Safari/605.1.15"
    ),
    "edge": f"{_CHROME_UA} Edg/140.0.0.0",
}
_CONFIG_HINT = (
    'Different browser? Set "browser" in ~/.config/claude-ticker/config.json.'
)


@dataclass
class UsageData:
    session_pct_used: float  # 0–100
    session_resets_at: Optional[datetime]  # timezone-aware UTC datetime
    weekly_pct_used: float  # 0–100
    weekly_resets_at: Optional[datetime]
    fable_pct_used: Optional[float] = None  # 0–100; None when plan has no Fable share


# ── helpers ───────────────────────────────────────────────────────────────────


def _is_permission_error(e: Exception) -> bool:
    # browser_cookie3 sometimes wraps the OSError, so check the text too.
    msg = str(e).lower()
    return (
        isinstance(e, PermissionError)
        or "not permitted" in msg
        or "permission denied" in msg
    )


def _make_session() -> requests.Session:
    browser = get_browser()
    # Use getattr so patching browser_cookie3 in tests works correctly
    fn = getattr(browser_cookie3, browser, browser_cookie3.chrome)
    try:
        cookies = fn(domain_name=".claude.ai")
    except Exception as e:
        if _is_permission_error(e) and platform.system() == "Darwin":
            # macOS 26 Tahoe gates reading other apps' data under ~/Library
            # (the browser's cookie DB). Tell the user which switch to flip.
            raise RuntimeError(
                f"AUTH:macOS blocked access to {browser.capitalize()}'s cookies "
                "(new privacy setting). System Settings → Privacy & Security → "
                "Files & Folders → allow ClaudeTicker (or add it under Full Disk "
                "Access), then click Refresh."
            ) from e
        raise RuntimeError(
            f"Could not read {browser} cookies: {e}\n"
            f"Supported browsers: {', '.join(sorted(SUPPORTED_BROWSERS))}"
        ) from e
    if len(cookies) == 0:
        raise RuntimeError(
            f"AUTH:No claude.ai cookies found in {browser.capitalize()}. "
            f"Sign in to claude.ai there, then click Refresh. {_CONFIG_HINT}"
        )
    s = requests.Session()
    s.verify = certifi.where()
    s.cookies = cookies
    s.headers.update(
        {
            "User-Agent": _USER_AGENTS.get(browser, _CHROME_UA),
            "Accept": "application/json, */*",
            "Referer": f"{BASE}/settings",
        }
    )
    return s


def _get_org_uuids(s: requests.Session) -> list:
    """Return all organisation UUIDs from /api/bootstrap."""
    r = s.get(f"{BASE}/api/bootstrap", timeout=10)
    # Cloudflare answers 403/503 with an HTML challenge page when the jar lacks a
    # valid cf_clearance (wrong browser, expired, or bound to another network).
    # Without this check the user just sees "403 Client Error: Forbidden".
    # "BLOCKED:" (not "AUTH:") so the popup keeps the last numbers and shows a
    # retry countdown when it already has data; auth screen only before any data.
    blocked = r.status_code in (401, 403, 503)
    if blocked or "text/html" in r.headers.get("content-type", ""):
        raise RuntimeError(
            f"BLOCKED:claude.ai blocked the request (HTTP {r.status_code}, usually a "
            f"Cloudflare check). Open claude.ai in {get_browser().capitalize()}, "
            f"sign in, then click Refresh. {_CONFIG_HINT}"
        )
    r.raise_for_status()
    data = r.json()
    seen = set()
    uuids = []
    account = data.get("account") or {}
    if not account:
        raise RuntimeError(
            "AUTH:Not logged in to Claude in your browser. "
            "Open claude.ai, sign in, then click Refresh."
        )
    for m in account.get("memberships", []):
        uid = (m.get("organization") or {}).get("uuid")
        if uid and uid not in seen:
            seen.add(uid)
            uuids.append(uid)
    if not uuids:
        raise RuntimeError(
            "AUTH:Not logged in to Claude in your browser. "
            "Open claude.ai, sign in, then click Refresh."
        )
    return uuids


def _fable_pct(data: dict) -> Optional[float]:
    """% used of the Fable weekly share: limits[] entry kind=weekly_scoped, or None."""
    for lim in data.get("limits") or []:
        if not isinstance(lim, dict) or lim.get("kind") != "weekly_scoped":
            continue
        model = ((lim.get("scope") or {}).get("model") or {}).get("display_name")
        if "fable" in str(model or "").lower():
            try:
                return float(lim.get("percent") or 0)
            except (TypeError, ValueError):
                return None
    return None


def _parse_iso(ts: Optional[str]) -> Optional[datetime]:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts)
    except ValueError:
        return None


def _minutes_until(dt: Optional[datetime]) -> Optional[float]:
    """Minutes until dt (UTC-aware). Returns negative if already past."""
    if dt is None:
        return None
    now = datetime.now(timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return (dt - now).total_seconds() / 60


def _next_reset(dt: Optional[datetime], window_hours: int) -> Optional[datetime]:
    """
    If dt is in the past, advance by window_hours until it's in the future.
    Handles the case where the API gives the last-reset time rather than the
    next-reset time.
    """
    if dt is None:
        return None
    now = datetime.now(timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    while dt <= now:
        dt += timedelta(hours=window_hours)
    return dt


# ── public API ────────────────────────────────────────────────────────────────


def fetch_usage() -> UsageData:
    """
    Returns current Claude.ai session + weekly usage.
    Tries all org UUIDs from /api/bootstrap, uses the first that returns 200.
    Raises RuntimeError on auth or network failure.
    """
    s = _make_session()
    org_uuids = _get_org_uuids(s)

    last_err: Exception = RuntimeError("No org UUIDs found")
    for org_uuid in org_uuids:
        url = f"{BASE}/api/organizations/{org_uuid}/usage"
        try:
            r = s.get(url, timeout=10)
            r.raise_for_status()
            break
        except requests.HTTPError as e:
            last_err = RuntimeError(f"Usage API returned {r.status_code}: {e}")
            continue
        except requests.RequestException as e:
            raise RuntimeError(f"Network error fetching usage: {e}") from e
    else:
        raise last_err

    data = r.json()

    five = data.get("five_hour") or {}
    seven = data.get("seven_day") or {}

    sess_raw = _parse_iso(five.get("resets_at"))
    week_raw = _parse_iso(seven.get("resets_at"))

    # If resets_at is in the past the server hasn't refreshed yet;
    # advance forward by the window size until it's future.
    sess_reset = _next_reset(sess_raw, window_hours=5)
    if sess_reset is None:
        # API omits resets_at when session just reset; assume 5h from now
        sess_reset = datetime.now(timezone.utc) + timedelta(hours=5)
    week_reset = _next_reset(week_raw, window_hours=7 * 24)

    return UsageData(
        session_pct_used=float(five.get("utilization") or 0),
        session_resets_at=sess_reset,
        weekly_pct_used=float(seven.get("utilization") or 0),
        weekly_resets_at=week_reset,
        fable_pct_used=_fable_pct(data),
    )


# ── convenience accessors (used by app.py) ───────────────────────────────────


def session_minutes_remaining(d: UsageData) -> Optional[float]:
    return _minutes_until(d.session_resets_at)


def weekly_reset_local_str(d: UsageData) -> Optional[str]:
    """Format weekly reset as local day + time, e.g. 'Tue 3:00 AM'."""
    if d.weekly_resets_at is None:
        return None
    local = d.weekly_resets_at.astimezone()  # system timezone
    hour_fmt = "%#I" if platform.system() == "Windows" else "%-I"
    return local.strftime(f"%a {hour_fmt}:%M %p")
