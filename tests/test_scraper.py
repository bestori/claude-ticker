"""
Unit tests for scraper.py.

All network I/O and cookie access is mocked - no live claude.ai session needed.
"""

import re
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest
import requests as requests_lib

from scraper import (
    UsageData,
    _minutes_until,
    _next_reset,
    _parse_iso,
    fetch_usage,
    session_minutes_remaining,
    weekly_reset_local_str,
)

# ── _parse_iso ────────────────────────────────────────────────────────────────


class TestParseIso:
    def test_valid_utc_string(self):
        result = _parse_iso("2026-04-01T12:00:00+00:00")
        assert result is not None
        assert result.tzinfo is not None

    def test_valid_offset_string(self):
        result = _parse_iso("2026-04-01T14:00:00+02:00")
        assert result is not None

    def test_none_returns_none(self):
        assert _parse_iso(None) is None

    def test_empty_string_returns_none(self):
        assert _parse_iso("") is None

    def test_invalid_string_returns_none(self):
        assert _parse_iso("not-a-date") is None


# ── _minutes_until ────────────────────────────────────────────────────────────


class TestMinutesUntil:
    def test_future_datetime_positive(self):
        future = datetime.now(timezone.utc) + timedelta(minutes=42)
        result = _minutes_until(future)
        assert result is not None
        assert 41 < result < 43

    def test_past_datetime_negative(self):
        past = datetime.now(timezone.utc) - timedelta(minutes=10)
        result = _minutes_until(past)
        assert result is not None
        assert result < 0

    def test_none_returns_none(self):
        assert _minutes_until(None) is None

    def test_naive_datetime_treated_as_utc(self):
        # naive datetime 60 min ahead of UTC (utcnow is naive UTC)
        naive = datetime.utcnow() + timedelta(minutes=60)
        result = _minutes_until(naive)
        assert result is not None
        assert 58 < result < 62


# ── _next_reset ───────────────────────────────────────────────────────────────


class TestNextReset:
    def test_future_timestamp_returned_unchanged(self):
        future = datetime.now(timezone.utc) + timedelta(hours=2)
        result = _next_reset(future, window_hours=5)
        # Should be equal (within floating-point noise from the while condition)
        assert result is not None
        diff = abs((result - future).total_seconds())
        assert diff < 1

    def test_past_timestamp_advanced_to_future(self):
        past = datetime.now(timezone.utc) - timedelta(hours=1)
        result = _next_reset(past, window_hours=5)
        assert result is not None
        assert result > datetime.now(timezone.utc)

    def test_very_old_timestamp_advanced_multiple_windows(self):
        # 12 hours ago with a 5-hour window → needs to advance at least twice
        old = datetime.now(timezone.utc) - timedelta(hours=12)
        result = _next_reset(old, window_hours=5)
        assert result is not None
        assert result > datetime.now(timezone.utc)
        # Result should be within one window of now
        assert result < datetime.now(timezone.utc) + timedelta(hours=5)

    def test_none_returns_none(self):
        assert _next_reset(None, window_hours=5) is None

    def test_naive_datetime_treated_as_utc(self):
        naive_past = datetime.now() - timedelta(hours=2)
        assert naive_past.tzinfo is None
        result = _next_reset(naive_past, window_hours=5)
        assert result is not None
        assert result > datetime.now(timezone.utc)

    def test_weekly_window(self):
        past = datetime.now(timezone.utc) - timedelta(days=3)
        result = _next_reset(past, window_hours=7 * 24)
        assert result is not None
        assert result > datetime.now(timezone.utc)
        assert result < datetime.now(timezone.utc) + timedelta(days=7)


# ── fetch_usage ───────────────────────────────────────────────────────────────

# Reusable mock API responses
_BOOTSTRAP = {
    "account": {
        "memberships": [
            {
                "organization": {
                    "uuid": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
                    "id": 99999,
                }
            }
        ]
    }
}

_USAGE_FUTURE = {
    "five_hour": {
        "utilization": 45.0,
        "resets_at": "2099-01-01T10:00:00+00:00",
    },
    "seven_day": {
        "utilization": 20.0,
        "resets_at": "2099-01-07T00:00:00+00:00",
    },
    "extra_usage": {"is_enabled": True, "used_credits": 0.0},
}

_USAGE_WITH_FABLE = {
    **_USAGE_FUTURE,
    "limits": [
        {"kind": "session", "percent": 7, "scope": None},
        {"kind": "weekly_all", "percent": 3, "scope": None},
        {
            "kind": "weekly_scoped",
            "percent": 2,
            "percent_precise": 1.8,
            "scope": {"model": {"id": None, "display_name": "Fable"}, "surface": None},
        },
    ],
}

_USAGE_PAST_RESET = {
    "five_hour": {
        "utilization": 80.0,
        "resets_at": "2020-01-01T00:00:00+00:00",  # far in the past
    },
    "seven_day": {
        "utilization": 60.0,
        "resets_at": "2020-01-01T00:00:00+00:00",
    },
}


def _jar(n=1):
    """Cookie jar stand-in: only its length matters to the scraper."""
    jar = MagicMock()
    jar.__len__.return_value = n
    return jar


def _make_mock_session(
    bootstrap=None,
    usage=None,
    usage_status=200,
    bootstrap_status=200,
    bootstrap_type="application/json",
):
    """Return a mock requests.Session with two canned GET responses."""
    resp_bootstrap = MagicMock()
    resp_bootstrap.ok = bootstrap_status == 200
    resp_bootstrap.status_code = bootstrap_status
    resp_bootstrap.headers = {"content-type": bootstrap_type}
    resp_bootstrap.json.return_value = bootstrap or _BOOTSTRAP
    resp_bootstrap.raise_for_status = MagicMock()

    resp_usage = MagicMock()
    resp_usage.ok = usage_status == 200
    resp_usage.status_code = usage_status
    resp_usage.json.return_value = usage or _USAGE_FUTURE
    if usage_status != 200:
        resp_usage.raise_for_status.side_effect = requests_lib.HTTPError(
            f"HTTP {usage_status}"
        )
    else:
        resp_usage.raise_for_status = MagicMock()

    mock_session = MagicMock()
    mock_session.get.side_effect = [resp_bootstrap, resp_usage]
    mock_session.cookies = MagicMock()
    mock_session.headers = {}
    return mock_session


class TestFetchUsage:
    def _patch(self, mock_session, browser="chrome"):
        """Context managers to patch browser_cookie3 and requests.Session."""
        mock_bc = MagicMock()
        for name in ("chrome", "firefox", "safari", "brave", "edge", "chromium"):
            getattr(mock_bc, name).return_value = _jar()
        return (
            patch("scraper.browser_cookie3", mock_bc),
            patch("scraper.requests.Session", return_value=mock_session),
            patch("scraper.get_browser", return_value=browser),
        )

    def test_returns_usage_data(self):
        ms = _make_mock_session()
        p1, p2, p3 = self._patch(ms)
        with p1, p2, p3:
            d = fetch_usage()
        assert isinstance(d, UsageData)
        assert d.session_pct_used == 45.0
        assert d.weekly_pct_used == 20.0

    def test_reset_times_are_future(self):
        ms = _make_mock_session()
        p1, p2, p3 = self._patch(ms)
        with p1, p2, p3:
            d = fetch_usage()
        assert d.session_resets_at is not None
        assert d.weekly_resets_at is not None
        assert d.session_resets_at > datetime.now(timezone.utc)
        assert d.weekly_resets_at > datetime.now(timezone.utc)

    def test_past_resets_at_advanced_to_future(self):
        ms = _make_mock_session(usage=_USAGE_PAST_RESET)
        p1, p2, p3 = self._patch(ms)
        with p1, p2, p3:
            d = fetch_usage()
        assert d.session_resets_at > datetime.now(timezone.utc)
        assert d.weekly_resets_at > datetime.now(timezone.utc)

    def test_http_error_raises_runtime_error(self):
        ms = _make_mock_session(usage_status=403)
        p1, p2, p3 = self._patch(ms)
        with p1, p2, p3, pytest.raises(RuntimeError):
            fetch_usage()

    def test_missing_org_uuid_raises_runtime_error(self):
        bad_bootstrap = {"account": {"memberships": []}}
        ms = _make_mock_session(bootstrap=bad_bootstrap)
        p1, p2, p3 = self._patch(ms)
        with p1, p2, p3, pytest.raises(RuntimeError, match="AUTH:"):
            fetch_usage()

    def test_uses_configured_browser(self):
        ms = _make_mock_session()
        mock_bc = MagicMock()
        mock_bc.firefox.return_value = _jar()
        with (
            patch("scraper.browser_cookie3", mock_bc),
            patch("scraper.requests.Session", return_value=ms),
            patch("scraper.get_browser", return_value="firefox"),
        ):
            fetch_usage()
        mock_bc.firefox.assert_called_once_with(domain_name=".claude.ai")

    @pytest.mark.parametrize(
        "exc",
        [
            PermissionError(1, "Operation not permitted", "/x/Chrome/Default/Cookies"),
            RuntimeError("[Errno 1] Operation not permitted: '/x/Cookies'"),
        ],
    )
    def test_macos_blocked_cookie_file_gives_auth_message(self, exc):
        mock_bc = MagicMock()
        mock_bc.chrome.side_effect = exc
        with (
            patch("scraper.browser_cookie3", mock_bc),
            patch("scraper.get_browser", return_value="chrome"),
            patch("scraper.platform.system", return_value="Darwin"),
            pytest.raises(RuntimeError, match="AUTH:macOS blocked access to Chrome"),
        ):
            fetch_usage()

    def test_permission_error_elsewhere_keeps_generic_message(self):
        mock_bc = MagicMock()
        mock_bc.chrome.side_effect = PermissionError(13, "Permission denied", "Cookies")
        with (
            patch("scraper.browser_cookie3", mock_bc),
            patch("scraper.get_browser", return_value="chrome"),
            patch("scraper.platform.system", return_value="Windows"),
            pytest.raises(RuntimeError, match="^Could not read chrome cookies"),
        ):
            fetch_usage()

    def test_empty_cookie_jar_gives_auth_message(self):
        ms = _make_mock_session()
        mock_bc = MagicMock()
        mock_bc.safari.return_value = _jar(0)
        with (
            patch("scraper.browser_cookie3", mock_bc),
            patch("scraper.requests.Session", return_value=ms),
            patch("scraper.get_browser", return_value="safari"),
            pytest.raises(
                RuntimeError, match="AUTH:No claude.ai cookies found in Safari"
            ),
        ):
            fetch_usage()
        ms.get.assert_not_called()

    def test_cloudflare_403_gives_auth_message(self):
        ms = _make_mock_session(bootstrap_status=403, bootstrap_type="text/html")
        p1, p2, p3 = self._patch(ms)
        with (
            p1,
            p2,
            p3,
            pytest.raises(RuntimeError, match="BLOCKED:.*HTTP 403.*Cloudflare"),
        ):
            fetch_usage()

    def test_html_body_with_200_treated_as_blocked(self):
        ms = _make_mock_session(bootstrap_type="text/html; charset=UTF-8")
        p1, p2, p3 = self._patch(ms)
        with p1, p2, p3, pytest.raises(RuntimeError, match="BLOCKED:"):
            fetch_usage()

    def test_fable_share_absent(self):
        ms = _make_mock_session()
        p1, p2, p3 = self._patch(ms)
        with p1, p2, p3:
            assert fetch_usage().fable_pct_used is None

    def test_fable_share_parsed_from_limits(self):
        ms = _make_mock_session(usage=_USAGE_WITH_FABLE)
        p1, p2, p3 = self._patch(ms)
        with p1, p2, p3:
            assert fetch_usage().fable_pct_used == 2.0

    @pytest.mark.parametrize(
        "limits",
        [
            None,
            "garbage",
            [None, {"kind": "weekly_scoped"}, {"kind": "weekly_scoped", "scope": {}}],
            [
                {
                    "kind": "weekly_scoped",
                    "percent": "x",
                    "scope": {"model": {"display_name": "Fable"}},
                }
            ],
        ],
    )
    def test_fable_share_malformed_limits_is_none(self, limits):
        ms = _make_mock_session(usage={**_USAGE_FUTURE, "limits": limits})
        p1, p2, p3 = self._patch(ms)
        with p1, p2, p3:
            d = fetch_usage()
        assert d.fable_pct_used is None
        assert d.session_pct_used == 45.0

    @pytest.mark.parametrize(
        "browser, token, absent",
        [
            ("chrome", "Chrome/", "Edg/"),
            ("brave", "Chrome/", "Edg/"),
            ("edge", "Edg/", "Firefox/"),
            ("firefox", "Firefox/", "Chrome/"),
            ("safari", "Version/", "Chrome/"),
        ],
    )
    def test_user_agent_matches_browser(self, browser, token, absent):
        ms = _make_mock_session()
        p1, p2, p3 = self._patch(ms, browser=browser)
        with p1, p2, p3:
            fetch_usage()
        ua = ms.headers["User-Agent"]
        assert token in ua and absent not in ua

    def test_null_utilization_defaults_to_zero(self):
        usage = {
            "five_hour": {
                "utilization": None,
                "resets_at": "2099-01-01T10:00:00+00:00",
            },
            "seven_day": {
                "utilization": None,
                "resets_at": "2099-01-07T00:00:00+00:00",
            },
        }
        ms = _make_mock_session(usage=usage)
        p1, p2, p3 = self._patch(ms)
        with p1, p2, p3:
            d = fetch_usage()
        assert d.session_pct_used == 0.0
        assert d.weekly_pct_used == 0.0

    def test_missing_five_hour_key(self):
        usage = {
            "seven_day": {
                "utilization": 50.0,
                "resets_at": "2099-01-07T00:00:00+00:00",
            },
        }
        ms = _make_mock_session(usage=usage)
        p1, p2, p3 = self._patch(ms)
        with p1, p2, p3:
            d = fetch_usage()
        assert d.session_pct_used == 0.0
        assert d.weekly_pct_used == 50.0


# ── session_minutes_remaining ─────────────────────────────────────────────────


class TestSessionMinutesRemaining:
    def _data(self, session_resets_at):
        return UsageData(
            session_pct_used=50.0,
            session_resets_at=session_resets_at,
            weekly_pct_used=30.0,
            weekly_resets_at=datetime.now(timezone.utc) + timedelta(days=3),
        )

    def test_90_minutes_remaining(self):
        dt = datetime.now(timezone.utc) + timedelta(minutes=90)
        result = session_minutes_remaining(self._data(dt))
        assert 89 < result < 91

    def test_none_when_no_reset_time(self):
        d = UsageData(
            session_pct_used=50.0,
            session_resets_at=None,
            weekly_pct_used=30.0,
            weekly_resets_at=None,
        )
        assert session_minutes_remaining(d) is None


# ── weekly_reset_local_str ────────────────────────────────────────────────────


class TestWeeklyResetLocalStr:
    def _data(self, weekly_resets_at):
        return UsageData(
            session_pct_used=50.0,
            session_resets_at=datetime.now(timezone.utc) + timedelta(hours=2),
            weekly_pct_used=30.0,
            weekly_resets_at=weekly_resets_at,
        )

    def test_returns_day_and_time_string(self):
        dt = datetime(2026, 4, 7, 3, 0, 0, tzinfo=timezone.utc)
        result = weekly_reset_local_str(self._data(dt))
        assert result is not None
        # e.g. "Tue 3:00 AM" or "Tue 5:00 AM" depending on local TZ offset
        assert re.match(
            r"^(Mon|Tue|Wed|Thu|Fri|Sat|Sun) \d{1,2}:\d{2} (AM|PM)$",
            result,
        ), f"Unexpected format: {result!r}"

    def test_none_when_no_reset_time(self):
        d = UsageData(
            session_pct_used=50.0,
            session_resets_at=None,
            weekly_pct_used=30.0,
            weekly_resets_at=None,
        )
        assert weekly_reset_local_str(d) is None
