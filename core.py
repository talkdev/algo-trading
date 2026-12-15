# core.py
# NIFTY Intraday Options Engine v3.0
# Foundation layer: config, database, API client, calendar, logging
# Evolved from nifty_algo_core.py with new engine requirements

from __future__ import annotations

import os
import re
import sys
import json
import math
import time
import sqlite3
import logging
import logging.handlers
import threading
from pathlib import Path
from dataclasses import dataclass, field
from datetime import datetime, date, time as dtime, timedelta
from typing import Optional, Dict, List, Any, Tuple

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

# ─────────────────────────────────────────────
# CONSOLE ENCODING (Windows cp1252 safety)
# ─────────────────────────────────────────────
# Every CLI/backtest harness prints Unicode box-drawing tables; a
# legacy cp1252 console (stock Windows PowerShell/cmd before UTF-8 was
# the default) otherwise crashes the run with UnicodeEncodeError at the
# first banner. core is imported by every entry point (main, the
# engines, backtest_engine), so this one-time reconfigure fixes the
# whole suite. It is a no-op on UTF-8 terminals and where the stream is
# redirected/replaced by a test harness.
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
    except (AttributeError, ValueError, OSError):
        pass

# ─────────────────────────────────────────────
# TIMEZONE SETUP
# ─────────────────────────────────────────────

try:
    from zoneinfo import ZoneInfo
    IST = ZoneInfo("Asia/Kolkata")
except Exception:
    try:
        import pytz
        IST = pytz.timezone("Asia/Kolkata")
    except Exception:
        IST = None


NIFTY_ENGINE_PROFIT_PATCH_V31 = "3.1"
NIFTY_ENGINE_PROFIT_PATCH_V32 = "3.2"
NIFTY_ENGINE_PROFIT_PATCH_V33 = "3.3"
# PATCH_V34 (2026-09-18): replay close path mirrors execute_close fade
# tagging so live and replay share opposite-extreme unlock state.
NIFTY_ENGINE_PROFIT_PATCH_V34 = "3.4"
NIFTY_ENGINE_PROFIT_PATCH_V35 = "3.5"
NIFTY_ENGINE_PROFIT_PATCH_V36 = "3.6"
NIFTY_ENGINE_PROFIT_PATCH_V37 = "3.7"
NIFTY_ENGINE_PROFIT_PATCH_V38 = "3.8"
# v3.9 (2026-09-09): VIX-11 expiry-day profitability pass. See the
# v3.3-tagged blocks in core.py / strategy_engine.py / execution_engine.py.
NIFTY_ENGINE_PROFIT_PATCH_V39 = "3.9"
# PATCH_V40 (2026-09-18): after extreme fades / confirmed two-way auction,
# do not substitute late debit premium (mean-reversion book owns the day).
NIFTY_ENGINE_PROFIT_PATCH_V40 = "4.0"
# PATCH_V12 (2026-09-15): profitability repair pass — Tuesday-0DTE
# discipline, DTE2 unification, directional day-move, floor
# discipline, event-day confirmation, trend-flip exit, momentum
# resurrection, honest ADX, weekly exit realism. See patch_v12.py.
NIFTY_ENGINE_PROFIT_PATCH_V12 = "12.0"


def now_ist() -> datetime:
    """Return current datetime in IST."""
    if IST is not None:
        return datetime.now(IST)
    from datetime import timezone
    return datetime.now(timezone.utc) + timedelta(hours=5, minutes=30)


def today_ist() -> date:
    """Return current date in IST."""
    return now_ist().date()


# ── v44: horizon blend replaces per-DTE buckets ───────────────────────────
# Every risk quantity that used to be keyed on the DTE integer (stop width,
# target, delta-close, tail probability, profit-lock arming and give-back,
# EV theta carry, wing geometry) is a function of how much option life is
# left, and gamma/theta scale with the SQUARE ROOT of that life. The engine
# had encoded this as lookup tables with one row per DTE, which meant the
# DTE1 row (Monday before a Tuesday expiry) was a guess: the recorded eight
# sessions contain no DTE1 credit trade at all, and the tables were
# non-monotone in places (stop 1.60 / 1.55 / 1.70). Two anchors carry all
# the evidence - expiry day (DTE0, two sessions) and the fresh weekly
# (DTE2-4, twelve trades). Everything in between is interpolated on
# sqrt(life), so DTE1 lands where the geometry says, not where a row was
# typed. At the anchors the blend reproduces the previous values exactly.
#
# life is measured in sessions at the midpoint of the day: DTE0 = 0.5,
# DTE1 = 1.5, DTE2 = 2.5 (the weekly anchor; beyond it the weight is 0).
DTE_BLEND_LIFE_EXPIRY = 0.5
DTE_BLEND_LIFE_WEEKLY = 2.5


def dte_blend(dte: Optional[int]) -> float:
    """Weight of the expiry-day anchor: 1.0 on DTE0, 0.0 at DTE>=2.

    DTE1 evaluates to ~0.41: an option with 1.5 sessions of life has
    sqrt(1.5)=1.22 units of 'sqrt-life' against 0.71 on expiry day and
    1.58 on the weekly anchor, i.e. it sits 41% of the way from weekly
    toward expiry-day behaviour. Unknown DTE is treated as weekly (the
    conservative side for sizing, the loose side for stops).
    """
    if dte is None:
        return 0.0
    try:
        d = float(dte)
    except (TypeError, ValueError):
        return 0.0
    if d <= 0:
        return 1.0
    life = d + DTE_BLEND_LIFE_EXPIRY
    s_e = math.sqrt(DTE_BLEND_LIFE_EXPIRY)
    s_w = math.sqrt(DTE_BLEND_LIFE_WEEKLY)
    w = (s_w - math.sqrt(life)) / (s_w - s_e)
    return float(min(max(w, 0.0), 1.0))


def by_dte(dte: Optional[int], expiry_value: float, weekly_value: float) -> float:
    """Interpolate a DTE-keyed quantity between its two anchors."""
    w = dte_blend(dte)
    return float(weekly_value) + w * (float(expiry_value) - float(weekly_value))


# ── VRP data-error guard (single source of truth) ─────────────────────────
# The VRP anomaly bound used to exist in two copies: data_engine capped the
# smoothed series at max(8pp, 0.70 x ATM IV) while regime_engine blocked at
# a DTE-aware bound (0.92 on the expiry series, 0.70 elsewhere, plus an
# absolute realised-vol floor). v3.4 fixed only the regime copy, so on the
# 2026-09-08 0DTE session data_engine froze vrp_smoothed at its pre-noon
# value all afternoon while raw printed 15-17pp. Both layers now share this
# bound. Semantics stay local: data_engine CAPS (falls back to the previous
# smoothed value so one bad print cannot poison the series), regime_engine
# BLOCKS (treats the cycle as NEUTRAL).
VRP_DATA_ERROR_FRAC      = 0.70
VRP_DATA_ERROR_FRAC_DTE0 = 0.92
VRP_DATA_ERROR_FLOOR_PP  = 8.0
VRP_RV_DEAD_PCT          = 0.5


def vrp_anomaly_limit(atm_iv_pct: Optional[float], dte=None) -> float:
    """Upper bound for a believable raw VRP reading, in variance points.

    A low realised-to-implied ratio is the NORMAL state of the expiry
    series (pin risk + gamma priced into hours of remaining life), so the
    bound is looser on 0DTE. A genuinely dead bar feed is caught by the
    absolute VRP_RV_DEAD_PCT floor on realised vol instead.
    """
    try:
        _dte = int(dte) if dte is not None else None
    except (TypeError, ValueError):
        _dte = None
    # Near-expiry IV anomaly bound blended on remaining life.
    _frac = by_dte(_dte, VRP_DATA_ERROR_FRAC_DTE0, VRP_DATA_ERROR_FRAC)
    try:
        _iv = float(atm_iv_pct) if atm_iv_pct else 0.0
    except (TypeError, ValueError):
        _iv = 0.0
    return max(VRP_DATA_ERROR_FLOOR_PP, _frac * _iv)


def parse_ist_timestamp(ts) -> Optional[datetime]:
    """Parse a timestamp string or epoch into an IST-aware datetime."""
    if ts is None:
        return None
    try:
        if isinstance(ts, (int, float)):
            if IST is not None:
                return datetime.fromtimestamp(ts, tz=IST)
            from datetime import timezone
            return datetime.fromtimestamp(ts, tz=timezone.utc).astimezone()
        if isinstance(ts, str):
            s = ts.strip().replace("Z", "+00:00")
            dt = datetime.fromisoformat(s)
            if dt.tzinfo is None:
                if IST is not None:
                    dt = dt.replace(tzinfo=IST)
            else:
                if IST is not None:
                    dt = dt.astimezone(IST)
            return dt
    except Exception:
        return None
    return None


# ─────────────────────────────────────────────
# PATH CONSTANTS
# ─────────────────────────────────────────────

BASE_DIR            = Path(__file__).resolve().parent
ENV_FILE            = BASE_DIR / "env.txt"
DEFAULT_DB_PATH     = BASE_DIR / "data" / "nifty_algo_v3.db"
DEFAULT_LOG_DIR     = BASE_DIR / "logs"
DEFAULT_EVENTS_FILE = BASE_DIR / "high_impact_events.json"
DEFAULT_HOLIDAYS_FILE = BASE_DIR / "nse_holidays.json"

# ─────────────────────────────────────────────
# UPSTOX API CONSTANTS
# ─────────────────────────────────────────────

INSTRUMENT_KEY_NIFTY_SPOT = "NSE_INDEX|Nifty 50"
INSTRUMENT_KEY_INDIA_VIX  = "NSE_INDEX|India VIX"
UPSTOX_BASE_URL           = "https://api.upstox.com/v2"
UPSTOX_HFT_BASE_URL       = "https://api-hft.upstox.com"

API_ENDPOINTS = {
    "profile":           "/user/profile",
    "ltp":               "/market-quote/ltp",
    "quotes":            "/market-quote/quotes",
    "ohlc":              "/market-quote/ohlc",
    "historical_candle": "/historical-candle/{instrument_key}/{interval}/{to_date}/{from_date}",
    "intraday_candle":   "/historical-candle/intraday/{instrument_key}/{interval}",
    "option_contracts":  "/option/contract",
    "option_chain":      "/option/chain",
    "place_order":       "/order/place",
    "modify_order":      "/order/modify",
    "cancel_order":      "/order/cancel",
    "order_details":     "/order/details",
    "positions":         "/portfolio/short-term-positions",
    "funds_margin":      "/user/get-funds-and-margin",
    # v6 order-lifecycle endpoints. Paths and query parameters are as
    # published in the Upstox v2 developer documentation (Sep 2026):
    #   GET    /v2/order/history          ?order_id= | ?tag=
    #   GET    /v2/order/retrieve-all     (day order book)
    #   DELETE /v2/order/multi/cancel     ?segment= | ?tag=   (max 10/req)
    #   POST   /v2/order/positions/exit   ?segment= | ?tag=
    #   POST   /v2/order/multi/place      (max 10 orders/req, beta)
    "order_history":      "/order/history",
    "order_book":         "/order/retrieve-all",
    "cancel_all_orders":  "/order/multi/cancel",
    "exit_all_positions": "/order/positions/exit",
    "place_multi_order":  "/order/multi/place",
}

# ─────────────────────────────────────────────
# ENV TEMPLATE
# ─────────────────────────────────────────────

ENV_TEMPLATE = """# ─────────────────────────────────────────────
# NIFTY Algo Trading Engine v4.1 — env.txt
# ─────────────────────────────────────────────
# This file holds ONE thing: today's Upstox access token. Nothing else.
#
# v4.1 moved every engine tunable (windows, costs, thresholds, exits,
# calibration, sizing) INTO the code — see the documented defaults in
# `load_config()` in core.py. Those defaults reproduce the previously
# shipped env.txt values exactly, so behaviour is unchanged.
#
# Your API key / secret / redirect URI are NOT needed here.
#
# Daily ritual: paste today's token after UPSTOX_ACCESS_TOKEN= and run.
# ─────────────────────────────────────────────

UPSTOX_ACCESS_TOKEN=

"""


# ─────────────────────────────────────────────
# ENV FILE HELPERS
# ─────────────────────────────────────────────

def ensure_env_file(path: Path) -> None:
    """Create env.txt template if it does not exist."""
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(ENV_TEMPLATE, encoding="utf-8")
        print(
            f"[SETUP] Created env.txt at {path}. "
            f"Fill in credentials before running."
        )


def load_env_file(path: Path) -> dict:
    """Load key=value pairs from env.txt, ignoring comments and blanks."""
    env: dict = {}
    if not path.exists():
        return env
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        env[key.strip()] = value.strip().strip('"').strip("'")
    return env


def _get_bool(env: dict, key: str, default: bool) -> bool:
    val = env.get(key)
    if val is None or val == "":
        return default
    return val.strip().lower() in ("1", "true", "yes", "on")


def _get_float(env: dict, key: str, default: float) -> float:
    val = env.get(key)
    try:
        return float(val) if val not in (None, "") else default
    except (ValueError, TypeError):
        return default


def _get_int(env: dict, key: str, default: int) -> int:
    val = env.get(key)
    try:
        return int(val) if val not in (None, "") else default
    except (ValueError, TypeError):
        return default


def _get_time(env: dict, key: str, default: dtime) -> dtime:
    val = env.get(key)
    if not val:
        return default
    try:
        parts = val.strip().split(":")
        return dtime(int(parts[0]), int(parts[1]))
    except Exception:
        return default


def _get_choice(env: dict, key: str, default: str, choices: tuple) -> str:
    """Environment value restricted to a known set.

    A typo in an operational switch must not silently arm a different
    behaviour (e.g. DAILY_HALT_ACTION=flaten doing nothing at all): an
    unrecognised value falls back to the documented default and says so.
    """
    val = (env.get(key) or "").strip().lower()
    if not val:
        return default
    if val not in choices:
        print(
            f"[WARNING] {key}={val!r} is not one of {choices} — "
            f"using {default!r}"
        )
        return default
    return val


# ─────────────────────────────────────────────
# NSE HOLIDAYS & HIGH IMPACT EVENTS
# ─────────────────────────────────────────────

def load_nse_holidays(path: Path = DEFAULT_HOLIDAYS_FILE) -> set:
    """Load NSE holiday dates from JSON file. Returns set of ISO date strings."""
    if not path.exists():
        path.write_text("[]", encoding="utf-8")
        print(f"[SETUP] Created empty {path}. Populate with NSE holiday dates.")
        return set()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, list):
            return set(raw)
        if isinstance(raw, dict):
            return set(raw.keys())
        return set()
    except json.JSONDecodeError:
        print(f"[WARNING] {path} is not valid JSON. Treating as empty.")
        return set()


def load_high_impact_events(path: Path = DEFAULT_EVENTS_FILE) -> Dict[date, str]:
    """
    Load high-impact event dates from JSON file.
    Supports formats:
      {"2026-02-01": "Budget", ...}
      {"Budget": {"dates": ["2026-02-01"], "description": "..."}}
      {"Budget": ["2026-02-01", ...]}
    Returns dict mapping date → description.
    """
    if not path.exists():
        path.write_text("{}", encoding="utf-8")
        print(f"[SETUP] Created empty {path}. Populate with event dates.")
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        print(f"[WARNING] {path} is not valid JSON ({e}). Treating as empty.")
        return {}
    if not raw:
        return {}

    result: Dict[date, str] = {}

    for key, val in raw.items():
        if isinstance(val, dict) and "dates" in val:
            desc = val.get("description", key)
            for d in val.get("dates", []):
                if isinstance(d, str) and len(d) == 10:
                    try:
                        result[date.fromisoformat(d)] = desc
                    except ValueError:
                        pass
        elif isinstance(val, list):
            for d in val:
                if isinstance(d, str) and len(d) == 10:
                    try:
                        result[date.fromisoformat(d)] = key
                    except ValueError:
                        pass
        elif isinstance(val, str) and len(key) == 10:
            try:
                result[date.fromisoformat(key)] = val
            except ValueError:
                pass

    return result


_NSE_HOLIDAYS_CACHE: Optional[set] = None
_NSE_HOLIDAYS_MTIME: Optional[float] = None
_HIGH_IMPACT_EVENTS_CACHE: Optional[Dict[date, str]] = None
_HIGH_IMPACT_EVENTS_MTIME: Optional[float] = None


def get_nse_holidays() -> set:
    """Load NSE holidays, refreshing when nse_holidays.json changes (v58)."""
    global _NSE_HOLIDAYS_CACHE, _NSE_HOLIDAYS_MTIME
    path = DEFAULT_HOLIDAYS_FILE
    try:
        mtime = path.stat().st_mtime
    except OSError:
        mtime = None
    if (
        _NSE_HOLIDAYS_CACHE is None
        or mtime != _NSE_HOLIDAYS_MTIME
    ):
        _NSE_HOLIDAYS_CACHE = load_nse_holidays(path)
        _NSE_HOLIDAYS_MTIME = mtime
    return _NSE_HOLIDAYS_CACHE


def nse_holiday_name(d: date) -> str:
    """Description of d in nse_holidays.json ('' if unlisted or the file is a
    bare list). Used only for messages - is_holiday() decides closures."""
    try:
        raw = json.loads(DEFAULT_HOLIDAYS_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    if isinstance(raw, dict):
        return str(raw.get(d.isoformat(), "") or "")
    return ""


def get_high_impact_events() -> Dict[date, str]:
    """Load high-impact events, refreshing when the JSON file changes.

    A process-lifetime cache used to freeze a stale calendar: live 11-Sep
    ran as NORMAL while high_impact_events.json later listed US CPI, so
    EVENT sizing / defined-risk never armed. Reload on mtime.
    """
    global _HIGH_IMPACT_EVENTS_CACHE, _HIGH_IMPACT_EVENTS_MTIME
    path = DEFAULT_EVENTS_FILE
    try:
        mtime = path.stat().st_mtime
    except OSError:
        mtime = None
    if (
        _HIGH_IMPACT_EVENTS_CACHE is None
        or mtime != _HIGH_IMPACT_EVENTS_MTIME
    ):
        _HIGH_IMPACT_EVENTS_CACHE = load_high_impact_events(path)
        _HIGH_IMPACT_EVENTS_MTIME = mtime
    return _HIGH_IMPACT_EVENTS_CACHE


# A full NSE year closes on 13-16 weekdays. Fewer than this many listed for a
# year means the exchange circular for that year has not been loaded yet and
# only the fixed-date holidays are in the file.
CALENDAR_MIN_WEEKDAY_HOLIDAYS = 10
# How far ahead each calendar must reach before the engine says so.
CALENDAR_LOOKAHEAD_DAYS = 45
# Each scheduled source runs out on its own: RBI publishes one financial year
# at a time (around March), the Fed and BLS one calendar year at a time.
_CALENDAR_EVENT_SOURCES = ("RBI MPC", "US FOMC", "US CPI")


def calendar_coverage_warnings(today: Optional[date] = None) -> List[str]:
    """Plain-English warnings when nse_holidays.json or
    high_impact_events.json stop covering the weeks ahead.

    Both files are hand-edited and end without notice. Past the last holiday
    every weekday looks tradeable and every Tuesday looks like an expiry;
    past the last event every session runs as NORMAL, so event sizing and
    the event-day entry refusals switch themselves off. In 2026 the events
    file stopped at 07-Oct, and nothing said so.
    """
    if today is None:
        today = today_ist()
    horizon = today + timedelta(days=CALENDAR_LOOKAHEAD_DAYS)
    out: List[str] = []

    hols = set()
    for s in get_nse_holidays() or set():
        try:
            hols.add(date.fromisoformat(str(s)[:10]))
        except ValueError:
            pass
    for yr in sorted({today.year, horizon.year}):
        n = sum(1 for d in hols if d.year == yr and d.weekday() < 5)
        if n < CALENDAR_MIN_WEEKDAY_HOLIDAYS:
            out.append(
                f"nse_holidays.json lists only {n} weekday holiday(s) for {yr} "
                f"(a full NSE year has 13-16). Load the NSE trading-holiday "
                f"circular for {yr}: a missing holiday on a Tuesday moves "
                f"that week's expiry and DTE."
            )

    events = get_high_impact_events() or {}
    if not events:
        out.append("high_impact_events.json is empty: every day runs as NORMAL.")
        return out
    last_any = max(events)
    if last_any < horizon:
        out.append(
            f"high_impact_events.json ends {last_any.isoformat()}: no event "
            f"day is labelled after it, so event sizing and event-day "
            f"refusals are off. Add the coming dates."
        )
    else:
        for src in _CALENDAR_EVENT_SOURCES:
            dates = [d for d, desc in events.items() if src.lower() in str(desc).lower()]
            if dates and max(dates) < horizon:
                out.append(
                    f"high_impact_events.json: last {src} date is "
                    f"{max(dates).isoformat()}. Add the next published "
                    f"{src} dates."
                )
    return out


# ─────────────────────────────────────────────
# EXPIRY CALENDAR
# ─────────────────────────────────────────────

class ExpiryCalendar:
    """
    NIFTY weekly Tuesday expiry calendar for 2026.
    All methods are class methods — no instantiation needed.
    """

    @classmethod
    def is_holiday(cls, d: date) -> bool:
        """Return True if d is a weekend or NSE holiday."""
        if d.weekday() >= 5:
            return True
        return d.isoformat() in get_nse_holidays()

    @classmethod
    def non_trading_reason(cls, d: Optional[date] = None) -> str:
        """'' on a trading day, else why the market is shut: the weekday
        name for a weekend, the nse_holidays.json description for a holiday.
        Same rule as is_holiday(); the launchers and main.py use it to
        refuse to start on a closed day."""
        if d is None:
            d = today_ist()
        if d.weekday() >= 5:
            return d.strftime("%A")
        if d.isoformat() in get_nse_holidays():
            return nse_holiday_name(d) or "NSE holiday"
        return ""

    @classmethod
    def is_event_day(cls, d: Optional[date] = None) -> str:
        """
        Return event description if d is a high-impact event day, else empty string.
        Empty string is falsy so callers can use: if ExpiryCalendar.is_event_day(d):
        """
        if d is None:
            d = today_ist()
        return get_high_impact_events().get(d, "")

    @classmethod
    def get_next_expiry(cls, from_date: Optional[date] = None,
                        after_close: bool = False) -> date:
        """
        Return the next NIFTY weekly expiry (Tuesday).
        If today is Tuesday and market is still open, return today.
        If today is Tuesday and market has closed, return next Tuesday.
        Rolls back to Monday if Tuesday is a holiday.
        """
        if from_date is None:
            from_date = today_ist()
        if not after_close:
            after_close = now_ist().time() > dtime(15, 30)

        # Days until next Tuesday (weekday 1)
        days_ahead = (1 - from_date.weekday()) % 7
        if days_ahead == 0 and after_close:
            days_ahead = 7
        candidate = from_date + timedelta(days=days_ahead)

        # Roll back if holiday
        while cls.is_holiday(candidate):
            candidate -= timedelta(days=1)
        return candidate

    @classmethod
    def get_dte(cls, from_date: Optional[date] = None) -> int:
        """
        Return trading-day DTE to next expiry from from_date.
        DTE 0 = expiry day itself.
        DTE 1 = one trading day before expiry (Monday).
        """
        if from_date is None:
            from_date = today_ist()
        expiry = cls.get_next_expiry(from_date)
        if expiry <= from_date:
            return 0
        count = 0
        d = from_date + timedelta(days=1)
        while d <= expiry:
            if not cls.is_holiday(d):
                count += 1
            d += timedelta(days=1)
        return count

    @classmethod
    def get_day_type(cls, d: Optional[date] = None,
                     dte: Optional[int] = None) -> str:
        """Return a label describing the trading day type.

        PATCH_V14: `dte` may be supplied by the caller. Every DTE-indexed
        table in the engine keys off the DTE of the contract the broker
        actually listed, while this label used to be derived from the
        calendar's own next-Tuesday assumption. The two disagree whenever an
        expiry is holiday-shifted or nse_holidays.json is stale, and the
        disagreement was silent: regime_decisions recorded one DTE and one
        day_type while the strategy, the EV gate and the exit ladder traded
        on another. The label is now derived from the same number the
        decision layer uses.
        """
        if d is None:
            d = today_ist()
        if cls.is_holiday(d):
            return "NON_TRADING"
        if dte is None:
            dte = cls.get_dte(d)
        weekday = d.weekday()
        if dte == 0:
            return "EXPIRY_DAY"
        if dte == 1:
            return "PRE_EXPIRY"
        if weekday == 2:
            return "NEW_CYCLE"
        if weekday == 4:
            return "WEEKEND_RISK"
        if weekday == 0:
            return "PRE_EXPIRY"
        return "MID_WEEK"

    @classmethod
    def is_weekend_risk_day(cls, d: Optional[date] = None) -> bool:
        """PATCH_V14: True when d is the last session before a >=2-day gap.

        "Weekend risk" is a property of the CALENDAR, not of the DTE counter:
        it is the last trading day before the market shuts for two or more
        consecutive days (an ordinary Friday, or the Thursday before a Friday
        holiday). Rules that were written as `dte == 2` because Friday happens
        to be DTE 2 in a clean Tuesday-expiry week silently change meaning the
        moment a holiday moves the counter - measured on the recorded week of
        2026-09-14 (Monday, an NSE holiday): Friday 11-Sep became DTE 1 and
        the weekend-risk exemption switched itself off on the one session it
        had been measured on, while Thursday 10-Sep became DTE 2 and inherited
        it. This helper asks the question that was meant to be asked.
        """
        if d is None:
            d = today_ist()
        if cls.is_holiday(d):
            return False
        nxt = cls.get_next_trading_day(d)
        if nxt is None:
            return False
        return (nxt - d).days >= 3

    @classmethod
    def is_monthly_expiry(cls, d: Optional[date] = None) -> bool:
        """Return True if d is the last Tuesday of the month (monthly expiry)."""
        if d is None:
            d = today_ist()
        if d.weekday() != 1:
            return False
        return (d + timedelta(days=7)).month != d.month

    @classmethod
    def get_next_trading_day(cls, from_date: Optional[date] = None) -> Optional[date]:
        """Return the next trading day after from_date."""
        if from_date is None:
            from_date = today_ist()
        d = from_date + timedelta(days=1)
        for _ in range(14):
            if not cls.is_holiday(d):
                return d
            d += timedelta(days=1)
        return None

    @classmethod
    def get_day_label(cls, d: Optional[date] = None) -> str:
        """Return day label: MONDAY, TUESDAY, ..., FRIDAY, WEEKEND."""
        if d is None:
            d = today_ist()
        labels = {
            0: "MONDAY", 1: "TUESDAY", 2: "WEDNESDAY",
            3: "THURSDAY", 4: "FRIDAY"
        }
        return labels.get(d.weekday(), "WEEKEND")


# ─────────────────────────────────────────────
# CONFIG DATACLASS
# ─────────────────────────────────────────────

@dataclass(frozen=True, repr=False)
class Config:
    """
    Immutable configuration loaded from env.txt.
    All fields have safe defaults. Calibration overrides thresholds at runtime.
    """

    # Upstox credentials
    upstox_api_key:        str
    upstox_api_secret:     str
    upstox_redirect_uri:   str
    upstox_access_token:   str

    # Trading mode
    paper_trade_mode:      bool

    # Capital & risk
    starting_capital:      float
    max_daily_loss_pct:    float
    max_risk_per_trade_pct: float

    # NIFTY contract
    lot_size:              int
    nifty_strike_step:     int

    # Transaction costs
    stt_options_sell:      float
    stt_options_exercise:  float
    brokerage_per_order:   float
    exchange_txn_rate:     float
    sebi_rate:             float
    stamp_duty_buy_options: float

    # Trading windows
    trading_window_start:       dtime
    trading_window_last_entry:  dtime
    hard_exit_time:             dtime
    tuesday_hard_exit:          dtime
    tuesday_last_entry:         dtime

    # Position limits
    max_concurrent_positions:  int
    max_entries_per_day:       int

    # Paths
    db_path:   Path
    log_dir:   Path
    log_level: str

    # API settings
    request_timeout_seconds: float
    max_retries:             int
    rate_limits:             dict

    # Technical analysis
    adx_period:             int
    adx_trend_threshold:    float
    adx_strong_threshold:   float
    ema_fast:               int
    ema_slow:               int
    mtf_resample_15:        str
    mtf_resample_60:        str
    min_bars_for_adx:       int
    min_bars_for_ema_slow:  int

    # VIX regime thresholds
    vix_suppressed:  float   # < this = SUPPRESSED (2026 normal)
    vix_low:         float   # < this = LOW
    vix_normal:      float   # < this = NORMAL
    vix_elevated:    float   # < this = ELEVATED, >= this = HIGH

    # ABORT triggers
    abort_vix_spike_pct:  float   # VIX up this % from prev close = ABORT
    abort_vix_absolute:   float   # VIX above this = ABORT
    vix_fail_limit:       int     # consecutive VIX failures before ABORT

    # VRP thresholds (defaults, overridden by calibration)
    vrp_sell_threshold_default: float
    vrp_fair_threshold_default: float
    vrp_smoothing_cycles:       int

    # Regime settings
    regime_calc_interval_sec:  int
    regime_persistence_cycles: int
    day_move_used_block_pct:   float
    # v3.3: day_move_used_pct divides a high-low RANGE by a straddle,
    # and a straddle prices |displacement|, not range. For a driftless
    # diffusion E[range]/E[|displacement|] = 2.0 in continuous time and
    # 1.933 when sampled at 1-minute bars, which is how this engine
    # observes the session. Without this factor a perfectly ordinary
    # day scores ~193 against a 125 threshold and the volatility gate
    # returns NEUTRAL on every cycle. Env-driven so it can be re-fitted.
    day_move_range_factor:     float

    # OI / positioning thresholds (defaults, overridden by calibration)
    oi_change_lookback_min: int
    oi_buildup_threshold:   float
    oi_unwind_threshold:    float
    oi_wall_strong:         float
    oi_wall_moderate:       float
    pcr_bullish_threshold:  float
    pcr_bearish_threshold:  float
    skew_bearish_threshold: float
    skew_bullish_threshold: float

    # Exit rules
    delta_close_threshold:      float
    spot_proximity_pts:         int
    price_stop_straddle_mult:   float
    profit_lock_pct_dte0:       float
    profit_lock_pct_dte1plus:   float
    cheap_buyback_pts:          float
    cheap_buyback_after_time:   dtime

    # Calibration
    min_trading_days_for_calibration: int
    calibration_interval_sec:         int
    spot_bar_interval_sec:            int
    hv_lookback_days:                 int

    # Event / special day
    event_size_multiplier:       float
    defined_risk_only_on_event:  bool
    tuesday_early_exit_enabled:  bool

    # v3.9: normal (non-event) day-size multipliers per weekday. These are
    # the fallback whenever the calibrator has no valid state yet (startup,
    # tier-0, and every backtest replay). They mirror the calibration
    # dataclass defaults. They must NOT fall back to event_size_multiplier:
    # that is a budget/event-day reducer, and letting it leak into an
    # uncalibrated Tuesday quietly cut every position to 25% of intended
    # size (measured 2026-09-08 replay: size_multiplier 0.25 -> 0.54 lots
    # -> rejected below min_lots_fraction).
    day_size_monday:     float
    day_size_tuesday:    float
    day_size_wednesday:  float
    day_size_thursday:   float
    day_size_friday:     float

    # Straddle settings
    straddle_explosion_pct:  float
    straddle_roc_window_min: int
    straddle_roc_alert_pct:  float

    # Phantom trade tracking
    phantom_trade_tracking: bool

    # Misc
    gift_nifty_instrument_key: str

    # ── v3.1 profitability calibration ────────────────────────────────────
    # Opening-range width is classified as a FRACTION OF SPOT rather than in
    # absolute points, so the classification does not silently drift toward
    # "WIDE" as NIFTY rises. Chosen to reproduce the old 50/100/150/200pt
    # bands at a ~25,000 index and to scale correctly above it.
    or_pct_very_narrow:      float = 0.0020
    or_pct_narrow:           float = 0.0036
    or_pct_moderate:         float = 0.0055
    or_pct_wide:             float = 0.0078
    # Opening range measured against the opening ATM straddle, i.e. against
    # the market's own priced expectation for the day's range. The more
    # conservative of the two classifications wins.
    or_straddle_very_narrow: float = 0.24
    or_straddle_narrow:      float = 0.42
    or_straddle_moderate:    float = 0.62
    or_straddle_wide:        float = 0.86
    # Structural distances as a fraction of spot (replace hardcoded points).
    spot_proximity_pct:      float = 0.0016
    spot_velocity_pct:       float = 0.0014
    # Fraction of the structural (wing) loss that a working stop is assumed
    # to avoid. 0.0 = size on the full wing loss, 1.0 = trust the stop
    # completely. On NIFTY 0DTE the stop is NOT honoured through a gamma gap,
    # so sizing takes only partial credit for it.
    stop_efficacy:           float = 0.55
    # Probability that the stop is jumped and the structure prints toward the
    # wing (gap / gamma tail). Priced explicitly in the EV gate.
    gamma_tail_prob_dte0:    float = 0.055
    gamma_tail_prob_dte1p:   float = 0.025
    # Slippage model, in multiples of the half-spread, per leg.
    entry_slippage_mult:     float = 0.35
    exit_slippage_mult:      float = 2.25
    # Absolute rupee tolerance added to the relative bid/ask gate so that
    # cheap protective wings (Rs 1-3) are not rejected over a 0.10 tick.
    spread_abs_tolerance:    float = 0.85
    # Highest DTE at which the credit structures may be opened.
    max_dte_tradeable:       int   = 5

    # ── v3.2 profitability calibration ────────────────────────────────
    # Premium stop as a multiple of the NET credit, by DTE. The v3.1
    # value (a flat 2.5, i.e. a loss of 1.5x the credit) against a 35%
    # target implied an 81% break-even win rate, which no 0.15-0.22
    # delta NIFTY structure delivers. Paired with the targets below
    # they put the break-even win rate near 55%.
    # v3.9: DTE-0 stop widened 1.40 -> 1.60. A 0.30-delta expiry short
    # with a 45-point gap trades inside a 25-30 point adverse excursion
    # (measured 2026-09-08: 25.3pts, 1.33x credit) and a 1.40x stop
    # leaves less than a point of room once liquidation slippage is
    # charged; 1.60x leaves ~4.5pts. The wider stop is the cost of the
    # gamma-gap that a 0DTE stop is not honoured through.
    # v44: the DTE1 rows are DERIVED from the two anchors via dte_blend()
    # unless explicitly set (env STOP_MULT_DTE1 / TARGET_PCT_DTE1). The
    # typed 1.55 sat below both neighbours with no trade behind it.
    stop_mult_dte0:            float = 1.60
    stop_mult_dte1:            Optional[float] = None
    stop_mult_dte2p:           float = 1.70
    # Profit target as a fraction of the net credit, by DTE. Paired with
    # the stop multiples above: 0.50 against 1.40 is reward/risk 1.25.
    # v3.9: DTE-0 target raised 0.50 -> 0.70. Against the wider 1.60x
    # stop a 50% target would be reward/risk 0.83 (worse than 1:1);
    # 0.70 against the 0.60x loss is reward/risk 1.17, restoring the
    # engine's historical 1.1-1.25 posture on a VIX-11 day where the
    # whole credit is ~18 points.
    target_pct_dte0:           float = 0.70
    target_pct_dte1:           Optional[float] = None
    target_pct_dte2p:          float = 0.40
    # Short-leg delta at which the engine closes, by DTE.
    delta_close_dte0:          float = 0.45
    delta_close_dte1p:         float = 0.30
    # Spot backstop geometry (replaces 0.42 x opening straddle, which
    # placed the stop far INSIDE the short strike).
    price_stop_wing_frac:      float = 0.30
    price_stop_min_pts:        float = 25.0
    price_stop_max_frac_of_dist: float = 0.40
    # Delta-primary strike selection.
    short_delta_flat:          float = 0.32
    short_delta_trend:         float = 0.30
    short_delta_strong:        float = 0.28
    em_band_lo:                float = 0.80
    em_band_hi:                float = 1.35
    # v3.3: structure-relative proximity defense on expiry day. The exit
    # fires when spot has covered this fraction of the entry gap to the
    # short strike (bounded by the absolute proximity setting), so a
    # delta-0.3 short 45 points away is defended at 70% of the gap -
    # not 5 points after entry by an absolute 40pt band.
    prox_gap_frac_dte0:        float = 0.70
    # 0DTE with-trend HIGH credits: tip short sits inside the proximity
    # band by design — skip Priority-2; premium/delta stops stay live.
    prox_skip_dte0_with_trend: bool = True
    # Friction discipline.
    max_friction_frac_of_credit:  float = 0.28
    max_brokerage_frac_of_credit: float = 0.15
    min_target_over_friction:     float = 1.25
    # v3.3: DTE-0 credit/risk ladder (VIX-scaled in compute_params).
    credit_risk_ratio_dte0_early: float = 0.16
    credit_risk_ratio_dte0_mid:   float = 0.13
    credit_risk_ratio_dte0_late:  float = 0.10
    # Away-side / with-trend verticals: edge is location (or trend), not
    # VRP richness. Sep22 live BCS @10:37 printed credit_risk≈0.049 —
    # the late 0.10 floor still vetoed the same lean in replay.
    credit_risk_ratio_away_side:  float = 0.04
    credit_ratio_vix_ref:         float = 13.5
    # v3.3: EV-gate honesty bounds. The vendor 0DTE IV stamp may not
    # dominate the straddle-implied sigma, and the ATM IV stamp may not
    # exceed this multiple of the day's cash VIX.
    iv_sigma_cap_ratio:        float = 1.15
    atm_iv_vix_cap:            float = 1.35
    # v3.3: minimum edge for the EV gate.
    min_ev_frac_of_credit:     float = 0.03
    min_ev_frac_of_friction:   float = 0.35
    # v3.3: p_win blend weights (model / empirical prior / market delta).
    ev_blend_model_w:          float = 0.40
    ev_blend_prior_w:          float = 0.30
    ev_blend_market_w:         float = 0.30
    ev_strong_sell_prior_bonus: float = 0.05
    ev_regime_align_bonus:     float = 0.05
    # Minimum economic size, in lots, before a trade is worth doing.
    min_lots_fraction:         float = 0.60
    # Post-decision lot clamp (FORCE_LOTS in env). None/0 = off; >=1 forces
    # that many lots on fills after all gates/sizing have already run.
    force_lots:                Optional[int] = None
    # Master entry filter: allow only LONG_CALL / LONG_PUT when enabled.
    # Structure economics.
    wing_cost_frac_max:        float = 0.50
    condor_weak_side_min_frac: float = 0.30
    # ── v4.2: fresh-weekly (DTE >= 2) intraday premium selling ──────────
    # A weekly option with 3-4 sessions left carries overnight gap vega,
    # so the professional short-delta is ~16-20, NOT the 0.30 an 0DTE
    # short uses. Measured 2026-09-09/10 (DTE4/DTE3): the intraday-EM
    # strike clamp was forcing the condor shorts to 0.31-0.42 delta on
    # those days, which (a) made the long wing 55-80% of the short and
    # tripped wing_cost_frac_max on every candidate and (b) put the
    # threat line ~100 points out on a day that only moved 100. The
    # wide ~0.18-delta condor cleared its round trip on every tested
    # entry of both sessions, including the CPI two-way chop.
    short_delta_flat_weekly:   float = 0.24
    short_delta_trend_weekly:  float = 0.22
    short_delta_strong_weekly: float = 0.18
    em_band_lo_weekly:         float = 0.55
    em_band_hi_weekly:         float = 2.10
    # Weekly CONDOR shorts are sanity-banded in the weekly chain's own
    # ATM straddle (expiry horizon), not the shrinking intraday EM.
    em_band_hi_condor_weekly:  float = 1.35
    # Weekly wings (multi-day vega) are inherently pricier relative to
    # their shorts than 0DTE wings; 0.50 was calibrated for expiry day.
    wing_cost_frac_max_weekly: float = 0.58
    # Live sell→ticket: once construction/economics rejects a named sell
    # structure, do not re-spam the same reject every cycle. Hold the
    # refusal until the auction key changes or this clock expires, so
    # live either prints a buildable ticket or one clear construct_fail.
    construct_fail_hold_min:   float = 10.0
    # v65m7p: latch after 2 identical rejects (was 1). Single-reject sticky
    # over-suppressed re-probes when geometry flickered; Sep9/10 wing_cost
    # spam still latches on the second identical miss within the auction.
    construct_fail_latch_after: int = 2
    # Sticky-latch EV only when the reported EV is this deep (pts) or
    # worse. Mild near-miss EV must keep re-probing (latching all EV
    # blocked Sep11/15 winners). Sep8 live printed ev≈-36 for 91 cycles.
    construct_fail_deep_ev_pts: float = -10.0
    # On DTE3/4 RANGE sessions with ADX in [trend, strong) the price
    # classifier still says RANGE (mean-reverting, not trending); allow
    # a WIDE condor (shorts forced to the strong-delta target below) up
    # to the strong-ADX cutoff, at a size discount.
    range_adx_wide_max:        float = 28.0
    range_adx_wide_size:       float = 0.80
    # UNCLEAR OI positioning on an otherwise textbook range day
    # (rich VRP, narrow OR, flat ADX, price = RANGE) previously banned
    # the symmetric condor outright on DTE3/4. OI positioning is a
    # confirmation, not a prerequisite, for a delta-neutral structure;
    # trade it at this size discount.
    unclear_range_size_weekly: float = 0.75
    # v51: size discount when directional credit is booked on soft
    # location+tape evidence before ADX maturity (same at every DTE).
    soft_directional_size:     float = 0.75
    # EV-gate adverse-excursion calibration for fresh weeklies: the
    # greeks-carry "stop severity" assumed an instantaneous move at
    # entry delta with a 1.25 stress factor and ZERO theta credit. The
    # real exit ladder (spot proximity ~40pts inside the short)
    # realised 4-8pt losses on 28-60pt credits across the 08-10 Sep
    # replays, i.e. ~2.5-3x less than the 18-35pt the model charged.
    # Apply this discount to the carry on DTE >= 2 (theta over the
    # intended multi-hour hold). 0DTE keeps the old conservative value.
    ev_carry_discount_dte2p:   float = 0.62
    # Fast intraday trend timeframe (15m ADX cannot mature intraday).
    adx_fast_resample:         str   = "300s"

    # ── v5: long-premium momentum expression of a confirmed trend ─────
    # The engine could only ever express a view by SELLING a structure
    # (condor / butterfly / bull put / bear call). On the DTE-2 session
    # (Friday, Tuesday-expiry calendar) a far-OTM weekly vertical carries
    # ~2 points of net theta per DAY, so an intraday hold harvests under a
    # point - less than the round trip costs - while the day's own move is
    # worth 40+. Measured 2026-09-11: the single trade the engine could
    # build printed +0.87 gross points against Rs 114 of costs (net Rs 6)
    # while the same session's confirmed uptrend was worth +43 pts/lot on
    # the ATM call. A Nifty desk does not watch a 100-point trend day from
    # the sideline because its order book happens to be a premium-selling
    # one: it flips the EXPRESSION and buys the move. These knobs enable
    # that route; every gate below keeps it inside intraday, defined-risk
    # (max loss = premium paid) and out of the vol-spike tops.
    momentum_enabled:              bool  = True
    # PATCH_V12: 0DTE momentum allowed (was 1). A confirmed 0DTE
    # breakout is the highest-expectancy intraday ticket on the
    # board; banning it left 15-Sep (a -458 crash) with no long-
    # premium route at all. Half risk + 2-lot cap, see below.
    momentum_min_dte:              int   = 0
    # Debit beyond ~3 DTE has weak intraday edge on NIFTY weeklies;
    # far-week longs (DTE 5+) were lottery tickets that printed red days.
    momentum_max_dte:              int   = 3
    # Trend confirmation: the fast (5m) ADX the strategy layer actually
    # consumes, and the OR/VWAP structure that proves it is a breakout and
    # not a drift inside a range.
    # PATCH_V12: 30 -> 24. With honest (mature-only) ADX, 30 is a
    # bar a real intraday trend often never prints; 24 + OR-break
    # + VWAP proof is the professional confirmation stack.
    momentum_adx_min:              float = 24.0
    # Event-day debit substitute: higher bar than momentum_adx_min so a
    # marginal long cannot fill the slot a defined-risk credit vertical
    # should own (Sep11 CPI LONG_CALL at ADX=24 → −₹912).
    momentum_event_adx_min:        float = 32.0
    momentum_or_break_frac:        float = 0.15
    momentum_vwap_buffer_pts:      float = 8.0
    # Do not chase a move that has already spent the day's priced range.
    # PATCH_V12: 90 -> 200. 90% of priced range is spent by
    # mid-morning on every trend day worth trading (measured
    # 15-Sep: 200%+ by 11:45 with another -230pts to come).
    # Anti-chase protection comes from OR-break freshness, the IV
    # gates and the stop — not from a cap that bans trend days.
    momentum_day_move_max_pct:     float = 200.0
    # A spent move at a session extreme needs a larger extension before the
    # long-premium substitute is refused; this is a general volatility-aware
    # threshold, not a session-specific rule.
    momentum_spent_extreme_peak_pct: float = 135.0
    # Buy option, not a vol-spike top: India VIX must not be gapping up.
    momentum_vix_gap_max_pct:      float = 12.0
    # Premium paid, as a fraction of spot, for a strike that is neither a
    # lottery ticket nor a futures substitute.
    momentum_prem_min_pct_of_spot: float = 0.0018
    momentum_prem_max_pct_of_spot: float = 0.0090
    momentum_min_prem_pts:         float = 20.0
    # Risk ladder on the long premium itself.
    momentum_stop_frac:            float = 0.35
    # Underlying move against a long option that invalidates the thesis,
    # as a fraction of entry spot (≈75pts at 22.7k). Sep–Oct winners went at
    # most ~63pts against before paying (Oct21 put); failed breakouts that
    # never recovered went 89-137 (Oct22 call, Oct23 reload).
    momentum_spot_stop_pct:        float = 0.0033
    momentum_lock_trigger:         float = 0.25
    momentum_lock_keep_frac:       float = 0.50
    # Debit high-water-mark protection:
    #   Phase A soft: once HWM open ≥ soft_frac above entry, trail with
    #                 soft_giveback so mid-runners are not free-trade-only
    #                 until trend death (Sep21 LONG_CALL gave 54% of peak).
    #   Phase B fat:  once HWM ≥ min(large_frac, target), tight giveback.
    #   Late-aft partial: after 13:45, also arm Phase B once HWM has
    #                 taken afternoon_partial_frac of planned target gain
    #                 (Sep21 halfway spike). Default 0.50; set 0 to disable.
    #                 13:00+0.45 was rejected (Oct1/Sep22 mid-climb scalp).
    #   Stale peak:   soft HWM + peak_age + mature clock, even under
    #                 persist → medium giveback.
    momentum_hwm_large_frac:       float = 0.60
    momentum_hwm_giveback_frac:    float = 0.15
    # Soft bar aligned with lock_trigger (0.25). 0.30 left Oct14 LONG_PUT
    # peak at +26% unmanaged under persist (HWM 210 vs soft 217) and the
    # runner free-traded the giveback to flat/loss.
    momentum_hwm_soft_frac:        float = 0.25
    momentum_hwm_soft_giveback_frac: float = 0.32
    # Late-aft partial fat arm disabled by default (0). softfix_v65m50/52
    # showed Oct1/Sep22 mid-climb scalp when armed after 13:00–13:45.
    momentum_hwm_afternoon_partial_frac: float = 0.0
    momentum_hwm_stale_giveback_frac: float = 0.25
    momentum_hwm_pullback_frac:    float = 0.03
    # Persist-death / fade harvest needs a *real* peak pullback so an ADX
    # flicker mid-climb cannot scalp a runner (Sep22 LP softfix_v65m36).
    momentum_hwm_fade_pullback_frac: float = 0.08
    # Minutes a debit HWM must sit without a new high before fade-harvest /
    # soft-trail-on-persist-off may fire. Blocks mid-climb scalp on noise
    # (Sep22/Oct1 softfix_v65m35–37).
    momentum_hwm_peak_age_min:     float = 10.0
    momentum_target_frac:          float = 0.60
    momentum_final_window_min:     int   = 45
    # Final-hour cut for long premium still below entry (execution D4b).
    momentum_final_cut_min:        int   = 60
    # Size multiple for a long that contradicts the credit regime label.
    momentum_counter_regime_size:  float = 0.5
    # Credit book on: a qualifying trend long pre-empts a credit ENTER.
    momentum_trend_first:          bool  = True
    # Structural trend read (data_engine._structure_trend): price-only,
    # causal, no ADX/EMA maturity wait. Used as the primary price-regime
    # trend label and to waive the lagging ADX / IV-behaviour vetoes on
    # the long-premium route while the structure confirms the direction.
    struct_trend_enabled:          bool  = True
    # Momentum-gate ADX/spent-move vetoes waived on a structure-confirmed
    # trend, per side (puts earn vega on a drop; call premium decays on a
    # rally as IV falls, so the call side is judged separately).
    struct_gate_waive_puts:        bool  = False
    struct_gate_waive_calls:       bool  = False
    # Bootstrap (unbanked debit) ADX floor / IV-behaviour veto waived on a
    # structure-confirmed trend, per side.
    struct_boot_waive_puts:        bool  = True
    struct_boot_waive_calls:       bool  = True
    # Waive the TREND_EXHAUSTED refusal of with-trend credit (BPS in a
    # structural up-trend, BCS in a down-trend).
    struct_credit_waive:           bool  = True
    struct_er_min:                 float = 0.35
    struct_disp_sig:               float = 0.30
    struct_release_sig:            float = 0.05
    struct_strong_er:              float = 0.45
    struct_strong_disp_sig:        float = 0.80
    # Expiry-day (DTE0) entry window anchors (blended by DTE toward the
    # weekly window). Previously hard-coded 10:30 / 13:00.
    expiry_entry_start:            str   = "09:45"
    expiry_entry_end:              str   = "14:15"
    # Sizing: the debit route risks the stop, not the notional, and the
    # weekday/VRP size schedule that disciplines short-premium books is
    # floored here so a high-conviction breakout is not sized into the
    # ground by multipliers calibrated for naked gamma.
    momentum_size_floor:           float = 0.80
    momentum_risk_frac_of_budget:  float = 1.00
    momentum_min_lots:             float = 0.60
    momentum_max_trades_per_day:   int   = 1
    # Post-bank risk envelope floor (₹). With day P&L > 0 the next ticket's
    # max risk was capped at the banked P&L alone, so a ₹19 win left a
    # ₹19 envelope — 28x tighter than the ₹13k pre-bank micro cap used when
    # the day is FLAT. 0 keeps the legacy "risk <= bank" rule (a second
    # ticket can never turn a green day red, but one-trade days stay tiny).
    # 43-day replay: 0 -> ₹161.1k 33/6/4; 3000 -> ₹164.2k 33/6/4 (no new
    # red day); 6000 -> ₹179.9k but two new small reds (-₹899, -₹245).
    day_pnl_envelope_floor_rs:     float = 3000.0
    # Unbanked (flat-day) LONG_CALL/LONG_PUT tickets clamped to 1 lot when
    # true. 43-day replay (09-09..11-13): true ₹52,759 43/0; false (natural
    # size) ₹95,796 43/0 — same 7 longs at ~3-7 lots; planned stop loss per
    # long ≈ ₹7.5-12.7k, so a losing long now makes a red day.
    unbanked_debit_one_lot:        bool  = False
    # When the 1-lot clamp is off: cap the unbanked long's planned stop loss
    # (total_max_risk) at this many rupees; 0 = natural engine sizing.
    unbanked_debit_risk_rs:        float = 0.0
    # After the day has banked green, allow ONE with-trend long (momentum
    # gate must still qualify it; risk capped by the day-P&L envelope).
    green_press_long:              bool  = False
    # Green press "house money": cap the press long's planned stop loss at
    # this fraction of the banked day P&L (0 = envelope only). A press that
    # cannot fit 1 lot inside the cap is refused.
    green_press_risk_banked_frac:  float = 0.0
    # Long-only book: after the engine's FINAL decision, any ENTER that is
    # not LONG_CALL/LONG_PUT (BPS/BCS/IC/...) is dropped to NO_TRADE. Gates
    # and decision logic are unchanged.
    long_only_mode:                bool  = True
    # Fixed execution size for LONG_CALL/LONG_PUT entries (0 = engine
    # sizing). Applied last in execution validation, after every clamp.
    long_fixed_lots:               int   = 10
    # Refuse a LONG_CALL/LONG_PUT whose expected rest-of-day reward
    # (expected_move_remaining_pts × |delta|) is below this multiple of its
    # stop distance (exec_price − stop_premium). 0 = off.
    long_min_reward_risk:          float = 0.0
    # Momentum knife guards (HH:MM): before EARLY_UNTIL a debit needs STRONG
    # label + strong ADX + OR break; on a WIDE OR no debit before WIDE_UNTIL.
    # 43-day replay (natural size): EARLY 11:30 ₹95,796 7 longs; 10:45
    # ₹97.2k 8 longs; 10:30 = 10:15 ₹100.1k 9/9 long winners, 0 red (adds
    # 09-22 LONG_PUT, 10-16 LONG_CALL). WIDE 11:30 rejected: 2 red days.
    momentum_early_gate_until:     str   = "10:30"
    momentum_wide_or_gate_until:   str   = "12:30"
    # Unbanked-debit bootstrap: allow DECLINING IV (CRUSHING still refused),
    # as _bootstrap_momentum_refusal's docstring intends. 47-day replay
    # (gate B, 10 lots): ₹440,498 16/0 → ₹462,768 16/0; only 10-30 changes
    # (call 11:16 +₹36,993 vs 11:20 +₹14,722). Adds no new long days.
    momentum_boot_allow_iv_declining: bool = False
    # DAY_TREND_LANE: when the momentum stack refuses a long and the broad
    # session trend (session_trend.py: move from the open >= 1.0 expected
    # daily moves, on the right side of TWAP) turned UP/DOWN within the last
    # DAY_TREND_LANE_FRESH_MIN minutes, open a long in that direction on a
    # flat book with no long yet today. Execution checks (fixed lots, reward
    # /risk, money cap, minutes-to-hard-exit) still apply. Experimental.
    day_trend_lane:                bool  = False
    day_trend_lane_fresh_min:      int   = 10
    day_trend_lane_last_entry:     str   = "13:40"
    day_trend_lane_first_entry:    str   = "09:45"
    # Continuation clips allowed after banked winners (see _momentum_gate).
    momentum_reload_after_win:     int   = 1
    momentum_min_minutes_left:     int   = 60
    # Cap on the cash actually committed, as a multiple of the per-trade
    # risk budget: a long option's worst case is its premium, and that is
    # only realised if it is carried to expiry, which the hard exit forbids.
    momentum_structural_risk_cap_mult: float = 2.5
    # PATCH_V12: 0DTE momentum economics + event-day floor.
    momentum_dte0_risk_frac:       float = 0.50
    momentum_dte0_max_lots:        int   = 2
    # v48: aligned long beside an open credit vertical — hard lot cap so
    # the second slot cannot dominate book risk.
    momentum_second_slot_max_lots: int   = 3
    momentum_event_size_floor:      float = 0.40
    # The route substitutes for the sell side ONLY where the sell side was
    # refused; these markers identify the refusal families it may answer.
    # "day_move_used_..._no_edge" (>=125% of the opening straddle spent) is
    # deliberately NOT one of them: the momentum gate caps day_move_used
    # below that, so the two can never agree on the same tape.
    # PATCH_V12: the substitute must also answer event-day and
    # IV-expansion refusals. A confirmed trend THROUGH those blocks
    # is exactly the tape a long-premium ticket is for (measured
    # 11-Sep: CPI rally blocked all afternoon as
    # EVENT:ONLY_RANGE_ALLOWED while the ATM call gained 43pts).
    # The gate still refuses while IV is EXPANDING or the straddle
    # is expanding — the markers only let the tape REACH the gate.
    momentum_block_markers:        tuple = (
        "dte2", "no_exception", "immature", "buy_options",
        "wide_or", "dangerous_to_sell",
        # PATCH_V12 (round 3): the substitute also answers
        # sell-side ECONOMIC refusals. A thin credit, a binding
        # brokerage ratio or a negative short-premium EV says the
        # READ cannot be expressed short — it says nothing about
        # the same read expressed long, which the momentum gate
        # underwrites from scratch (own trend/OR/VWAP/IV stack, own
        # budget, own stop). Measured 2026-09-15: the confirmed
        # bear read died on credit_risk/brokerage/EV at 1 lot while
        # the long-put ticket that fit the budget was never
        # consulted. day_move is answerable too: the 125 sell-side
        # bar and the momentum chase cap are different standards,
        # and the gate's own cap arbitrates.
        # "event" kept: event-day sell refusals may still reach momentum,
        # but _momentum_gate requires confidence_level == HIGH on event_day
        # so REQUIRES_HIGH_CONFIDENCE cannot be bypassed by the debit path.
        "event", "only_range_allowed", "only_range_or_measured", "iv_expanding", "iv_spik", "straddle_exp",
        "params_invalid", "strategy_rules_failed", "day_move_used",
        # v57: sticky construct fails and confidence hard-gates must reach
        # the substitute (same class as pre-v56 iv_spiking dark).
        "construct_fail", "confidence", "second_slot_cooldown",
        # v58: previously dark refusals that must reach the substitute.
        # feed_stale / regime_unavailable removed: those are stand-downs,
        # not "express the same read long" refusals (Oct7 dead-token day).
        "range_wait", "before_entry_window", "waiting_for_0dte",
        "counter_trend",
        # v65m: hard credit-into-trend refuses must reach the debit
        # substitute (Sep23: hard_invariant_no_calls_into_UPTREND left
        # LONG_CALL dark for 450 cycles after BPS harvest).
        "hard_invariant", "no_calls_into", "no_puts_into",
        "unfinished_high", "unfinished_low", "sticky_no_calls",
        "sticky_no_puts",
        # PATCH_V13 (round 4): the substitute also answers TIME and
        # POST-STOP refusals.
        #
        # (a) TIME. The sell side stops entering at 14:00 and the regime
        #     layer refuses everything after 14:30, so the last hour of the
        #     session was structurally untradeable even when it carried the
        #     day's cleanest trend (measured 2026-09-09: spot fell 110pts
        #     from 14:30 to the close while the engine sat flat, its only
        #     afternoon ticket a symmetric condor that scratched). The
        #     closing-hour route below is gated on its own clock, its own
        #     trend evidence and its own size; these markers only let the
        #     tape REACH that gate. The base route cannot leak through them:
        #     its own window test (entry_start..entry_end, 90min to the hard
        #     exit) still refuses every cycle before 14:30.
        #
        # (b) POST-STOP. A credit structure stopped out BY the trend is the
        #     trend telling you which side of the book to be on. Refusing the
        #     long-premium expression of the same read for 30 minutes is what
        #     the cooldown was never for - it exists to stop re-selling the
        #     structure that just lost, not to stop buying the move that beat
        #     it (measured 2026-09-11: bear call trend-flipped out at 11:10
        #     for -250, the ATM call then gained 91pts and the substitute was
        #     locked out by the very cooldown the stop created).
        "past_entry_window", "past_14:30", "past_14:",
        "stop_cooldown", "same_signal_combo", "entry_cooldown",
        # v48: second concurrent slot. When a credit vertical is already
        # open, the sell-side mapper keeps proposing the same structure
        # (slot_conflict) or a same-side chase after harvest. Those are
        # sell-expression refusals, not trend refusals — the aligned
        # long-premium ticket (bull put + long call, bear call + long
        # put) is how a NIFTY desk runs a two-ticket book. Measured
        # 2026-09-21: BPS open with ADX 37 UPTREND never reached the
        # momentum gate because slot_conflict returned without consulting
        # the substitute.
        "slot_conflict", "same_side_chase",
        # Open-HIGH wick defers BEAR/RANGE credit until LH / 12:15. That is a
        # sell-expression clock, not a trend refusal — day-structure bearish
        # dumps at the lows still need the aligned LONG_PUT (Sep24: 243
        # open_spike_wait cycles with structure lean while ADX matured).
        "open_spike_wait", "unresolved_lower_high",
        # TapeState WHEN-layer refusals still reach the debit substitute so
        # TURN_STARTING / COIL / TREND_EXHAUSTED can express long under
        # dual-rail (session solvency micro-sizes the ticket).
        "tape_when", "turn_starting", "trend_exhausted", "coil",
        # Session solvency / dual-rail: credit micro-refuses and envelope
        # caps must reach the debit peer, not die as sell_side_open.
        "bootstrap", "prebank_micro", "day_pnl_envelope",
        "unbanked_stop", "opposite_rail", "participation_deadline",
        "dual_rail_ema_peer",
        # Spent-side chase / bounce credit refuses are sell-expression
        # fences — the debit substitute must see them (Sep29: 86×
        # spent_downside_bounce_no_puts left momentum_sell_side_open).
        "spent_upside", "spent_downside", "day_up_spent", "day_down_spent",
        "morning_pullback_no_calls", "post_condor_no_vertical",
        # NEUTRAL-vol range tree refuses condors without SELL_PREMIUM —
        # that is a sell-expression fence, not a trend stand-down
        # (Sep23/29/Oct22: RANGE_*_CONDOR_REQUIRES_SELL_PREMIUM_GOT_NEUTRAL
        # left momentum_sell_side_open for the whole window).
        "condor_requires", "got_neutral", "requires_sell_premium",
        # Dual-rail: regime NO_TRADE that blocks SELLING must still reach
        # the debit peer (VOL_NEUTRAL / CHOPPY / thin VRP / observing).
        # ABORT / auth / no-spot stay stand-downs in _momentum_gate.
        "vol_neutral", "no_trade:vol", "choppy", "observing",
        "confidence_none", "before_09", "vrp_",
        # Wide-OR range stand-down still reaches the debit substitute so
        # a with-trend OR break can express (Sep29/Oct22/28 archetype).
        "range_wide_or", "wide_or_wide", "wide_or_very",
        "quiet_pin",
        # OR-lane / session-floor whole-engine expression.
        "or_lane_debit", "session_floor",
    )

    # ══ PATCH_V13: closing-hour trend continuation ══════════════════════
    # A strictly gated long-premium ticket for the hour after the sell side
    # has closed. Long premium only (defined risk, no short leg added when
    # the session cannot be supervised), a measured-strong trend only, and a
    # hard stop on the clock: it must still have room to run when it is
    # bought, and it is squared off with everything else.
    momentum_late_enabled:               bool  = True
    # Window. The start must equal sell_regime_cutoff_hhmm so the routes abut
    # (v58 closed the 14:15–14:30 dead zone when cutoff was 14:15 and late
    # started at 14:30). PATCH_V45: not earlier than 14:30 — midday trend
    # residue before then bought losers (2026-09-09).
    momentum_late_window_start:          str   = "15:05"
    momentum_late_window_end:            str   = "15:10"
    momentum_late_min_minutes_left:      int   = 10
    # A closing-hour ticket is paid for out of a session that is nearly
    # over: it needs a MEASURED-STRONG trend, not merely a present one. This
    # reuses adx_strong_threshold's meaning rather than inventing a number.
    momentum_late_adx_min:               float = 28.0
    # Displacement: the tape has to be off VWAP, not drifting beside it.
    momentum_late_vwap_dist_min_pct:     float = 0.10
    # Fresh extreme: the trend must still be making ground in the last
    # N minutes (the morning opening range is ancient by the closing hour,
    # so the breakout reference is rolled forward instead of reused).
    momentum_late_extreme_lookback_min:  int   = 45
    momentum_late_extreme_min_span_min:  int   = 30
    # Fallback when the session price history is shorter than the lookback
    # (the harness only sees cycles in which the engine is flat): the spot
    # must sit inside this fraction of the day's range from the extreme.
    momentum_late_range_proximity_frac:  float = 0.30
    # Size: half the per-trade risk budget and a hard lot cap. The edge is
    # real but the window is short and the exit is a clock, not a thesis.
    momentum_late_risk_frac:             float = 0.50
    momentum_late_max_lots:              int   = 4

    # ══ PATCH_V13: re-entry discipline (anti-churn) ═════════════════════
    # A structure that has just been closed has already given the session
    # what it had. Re-selling the same regime at the same price seconds
    # later is churn: it pays a second round trip for an edge that was just
    # harvested. The tape must actually move before the sell side re-enters.
    reentry_material_move_pct:           float = 0.12
    reentry_material_move_pts:           float = 15.0
    reentry_reconfirm_min:               int   = 45

    # ══ PATCH_V45: single-slot rotation + afternoon credit window ═══════
    # MAX_CONCURRENT=1 is correct for NIFTY defined-risk margin, but a
    # morning vertical that rides to the hard exit plus a 45-minute
    # same-thesis reconfirm leaves the book physically unable to rotate
    # with the session's legs (measured 2026-09-11: 10:22 bull put held
    # through a +64pt leg — 462 cycles of max_concurrent_positions_reached).
    # Professionals free the slot on a regime flip and treat the opposite
    # side as a NEW trade, not a churn of the old one.
    regime_rotation_enabled:             bool  = True
    regime_rotation_min_hold_min:        float = 25.0
    regime_rotation_adx_min:             float = 22.0
    # After 2 same-family ABORTs within 10m (or 3 within 20m), cool that
    # family before re-firing (live Sep29 reject storm).
    entry_abort_storm_cooldown_min:      float = 20.0
    # After LONG_PUT/LONG_CALL ENTRY_FAILED, block opposite credit briefly
    # (live Sep29: put abort → BCS into bounce).
    post_debit_abort_credit_cooldown_min: float = 20.0
    # After an opposite-side exit the anti-churn clocks shrink: same-side
    # re-entries still pay the full 10/45/15pt discipline.
    reentry_opposite_cooldown_min:       float = 3.0
    reentry_opposite_reconfirm_min:      float = 12.0
    reentry_opposite_material_frac:      float = 0.25
    # Surprise trend-switch defenses (all DTE):
    # - dwell: directional credit/debit needs a stable price_regime first
    # - exhausted-move floors: weak ADX may not chase a spent day range
    # - stop-opposite: after CLOSE_STOP, opposite credit waits longer
    # - impulse exit: open verticals/debits flatten on adverse spike
    regime_entry_dwell_min:              float = 5.0
    exhausted_move_pct:                  float = 100.0
    exhausted_move_adx_floor_dte0:       float = 50.0
    exhausted_move_pct_dte1plus:         float = 125.0
    exhausted_move_adx_floor_dte1plus:   float = 45.0
    stop_opposite_reconfirm_min:         float = 20.0
    surprise_impulse_exit_min_hold_min:   float = 1.0
    trend_flip_min_hold_min:             float = 5.0
    # TapeState WHEN-layer (additive). Publisher on by default; entry/exit/
    # size gates default on after regression — set false in env to disable.
    tape_state_enabled:                  bool  = True
    tape_state_entry_gate:               bool  = True
    tape_state_exit_gate:                bool  = True
    tape_state_size_nudge:               bool  = True
    tape_state_size_boost:               float = 1.10
    # Hard-exit buffer. Morning/range still needs ~90 minutes of room.
    # From afternoon_credit_after_hhmm a measured fade/trend ticket is a
    # short-hold (professional NIFTY desks flat well before the 15:20
    # broker sweep); 50 minutes leaves entries open until ~14:25 on a
    # 15:15 weekly flat — unlocking the 13:00-15:00 leg the old 14:00
    # cut + 90-minute floor had made untradeable by construction.
    credit_min_minutes_left:             float = 90.0
    afternoon_credit_after_hhmm:         str   = "13:00"
    afternoon_credit_min_minutes_left:   float = 15.0
    # Sell-regime classification cutoff; MUST equal momentum_late_window_start.
    sell_regime_cutoff_hhmm:             str   = "15:05"

    # ══ PATCH_V13: entry/exit trend symmetry ════════════════════════════
    # The exit ladder already ejects a credit vertical that a measured trend
    # has run against (v12 trend-flip). Paying a spread to OPEN one is the
    # same trade entered from the wrong side: the ladder is designed to
    # close it. Symmetric structures are refused on the same evidence when
    # the displacement is strong - a condor is a range trade, and a tape
    # 0.10%+ off VWAP with a mature ADX 28+ is not ranging.
    counter_trend_entry_block:           bool  = True
    counter_trend_vwap_dist_min_pct:     float = 0.10
    displaced_tape_adx_min:              float = 28.0
    # Regime persistence: a single cycle of evidence must not flip the book
    # between structures, so the read latches for this many minutes unless
    # the tape contradicts it.
    displaced_tape_hold_min:             int   = 10

    # ══ PATCH_V13: exit classification ══════════════════════════════════
    # A protective exit that BANKS a profit (the ratcheted lock, or a price
    # stop taken above water) is not a stop: counting it as one spends the
    # day's stop budget on a winner and halts the session after two good
    # trades. It is still an exit, and the anti-churn gate above still
    # applies to it.
    banked_exit_is_not_a_stop:           bool  = True

    # ══ v41: afternoon trail for weekly (DTE>=1) credit verticals ════════
    # The profit-lock arms at profit_lock_pct_dte1plus (22%) all day. On a
    # weekly the residual same-day theta after ~13:30 is 1-2 pts on a 25pt
    # credit, while the 14:00-15:00 NIFTY window routinely prints a 50-70pt
    # directional leg. Holding an UNLOCKED green vertical through that for
    # the last few points of decay is the wrong side of the trade-off, and
    # the book is force-flat at 15:15 anyway (no overnight to recover).
    # Measured 2026-09-18 (live, real money): BCS credit 25.20 reached
    # +4.4pts (17.5%) at 13:45, never armed the 22% lock, rode the 14:10-
    # 15:00 +60pt ramp and hard-exited -1.6pts. The replay of the same
    # session, 1.15pts more credit from the fill model, armed at 23.4% and
    # banked +2.9pts six minutes later: a Rs 1,000 swing on one point of
    # fill. The arming bar therefore steps DOWN with the clock, exactly as
    # the Priority-6 time-target ladder already does (40%/32%/24%). The
    # ratchet itself (keep_frac) is unchanged. DTE0 keeps its own gamma
    # ladder and is not affected.
    profit_lock_pct_dte1plus_after_1330: float = 0.15
    profit_lock_pct_dte1plus_after_1415: float = 0.10
    # Immediate bank: once liquidation P&L reaches this fraction of the
    # ticket (credit received, or debit paid), close the open trade. No
    # trail, persist hold, or time-ladder may keep it open past this print.
    hard_profit_take_pct:                float = 0.25
    # Iron condor / butterfly: pin trades rarely print 22%+ same-day decay.
    # Live Sep16/17 held ~7–11% winners to HARD_EXIT with lock never armed.
    profit_lock_pct_symmetric:           float = 0.10
    # Trail give-back once armed: stop = credit - keep_frac x peak achieved.
    # v41: the ratchet that re-tightens this as profit grows was inverted
    # (compared in the bought-option direction) and had never fired, so
    # these fractions only ever applied at the arming cycle. With the trail
    # live, a 0.50 give-back on a weekly sits inside routine premium noise
    # (DTE3-4 credit 55-65pts moves 4-5pts on nothing) and converts
    # retracements into stop-outs: measured 2026-09-16 the 13:08 bear call
    # was cut at 14:16 for +5.8pts on a 43% retracement of an 11.4pt peak,
    # then finished +11.7pts at the bell. 0.35 clears that noise band and
    # still guarantees a third of the peak; 0.65 stopped every afternoon
    # winner early (-6% over the eight sessions). DTE0 keeps 0.65: expiry
    # gamma gives back 95% of a peak inside 40 minutes (2026-09-08).
    profit_lock_keep_frac_dte0:          float = 0.65
    profit_lock_keep_frac_dte1plus:      float = 0.35
    # Near-expiry (DTE0/1) premium can print a deep peak then snap back
    # several points inside one retrace. Cap the unlocked give-back in
    # points so a 25%+ peak cannot leak ~half its open gain while the
    # fractional keep still leaves enough leash at arming to survive
    # normal noise (flat keep=0.55 stopped Sep11 BPS four minutes after
    # arm). Weeklies (DTE2+) stay uncapped — their slower tape needs the
    # wider fractional leash (measured Sep10).
    profit_lock_max_giveback_pts_dte0:   float = 2.0
    profit_lock_max_giveback_pts_dte1:   float = 2.0

    # ── v6: live execution hardening ──────────────────────────────────
    # The replay harness has its own fill model, so nothing below can move
    # a backtested number: these knobs govern the live order path
    # (UpstoxClient / LiveOrderExecutor / validate_pre_trade), the kill
    # switch and the square-off watchdog, none of which the backtest calls.
    # order_max_retries: 0 is deliberate. Upstox's v2 place-order API has no
    # client order id, and urllib3 retries a POST that timed out after it
    # reached the exchange - which produces a second, untracked fill on the
    # same leg. An order is placed once and then RECONCILED (by tag, against
    # /order/history), never re-sent blindly.
    order_max_retries:             int   = 0
    reconcile_after_timeout:       bool  = True
    exit_escalate_after_sec:       float = 6.0
    exit_escalation_attempts:      int   = 1
    exit_escalation_enabled:       bool  = True
    # MARKET orders are not processed from the API (UDAPI1158, and SL-M is
    # blocked for options by the exchanges), so an exit that must happen is
    # sent as a LIMIT through the order's own market-protection price.
    market_as_limit:               bool  = True
    market_protection_pct:         float = 2.0
    order_tag_prefix:              str   = "nav6"
    margin_preflight_mode:         str   = "warn"
    # Kill switch: soft tier alerts, hard tier acts. "block" reproduces the
    # engine's historic behaviour (stop opening trades, ride the exits).
    daily_halt_action:             str   = "flatten"
    soft_halt_frac:                float = 0.50
    flatten_on_daily_halt:         bool  = True
    # Square-off watchdog. PATCH_V14: deliberately later than the in-loop
    # hard-exit sweep (15:15 for a weekly, 15:00 on a DTE-0 session) and
    # still before Upstox's 15:20 intraday F&O RMS sweep, so the ladder is
    # in-loop sweep -> watchdog -> broker, in that order. At 15:08 it fired
    # BETWEEN nothing: the sweep it was meant to backstop had already run at
    # 15:00 and the position-level hard exit it was meant to catch had not
    # arrived yet, so on a weekly session the watchdog flattened the book
    # twelve minutes before the engine's own exit and eight minutes before
    # the closing-hour route could use the tape it exists for.
    watchdog_enabled:              bool  = True
    watchdog_poll_sec:             float = 5.0
    square_off_deadline:           dtime = dtime(15, 18)
    feed_degrade_sec:              int   = 45
    feed_force_exit_sec:           int   = 120
    # Broker-side sweeps. Off by default: /order/positions/exit exits EVERY
    # open position in the segment, not only this engine's book, and the
    # tag filter only covers positions opened with tagged orders.
    exit_all_positions_fallback:   bool  = False
    orphan_flatten_at_broker:      bool  = True
    # v59: live monitor→decide same cycle; BT must match when True.
    allow_same_cycle_reentry:      bool  = True
    # v62 / P59-09: BCS+LONG_PUT (or BPS+LONG_CALL) stacks same-tape risk.
    # Default refuse; set ALLOW_CORRELATED_DEBIT_BESIDE_CREDIT=true to restore
    # the old second-slot aligned-debit behaviour.
    allow_correlated_debit_beside_credit: bool = False
    # Minutes an open long-premium ticket must live before a same-side
    # credit vertical may stack beside it (unless ADX is already measured
    # strong). Blocks whip-scratch second slots without naming a day.
    credit_beside_momentum_min_hold_min: float = 25.0
    alert_telegram_bot_token:      str   = ""
    alert_telegram_chat_id:        str   = ""
    alert_webhook_url:             str   = ""
    alert_min_interval_sec:        float = 3.0
    alert_timeout_sec:             float = 5.0

    # ── v7: per-trade console lifecycle report ──────────────────────
    # One block per trade, on the console, every cycle, from BOTH the
    # live/paper engine and the replay harness: what was bought and sold
    # at entry, what the position is worth now (or was closed at), and
    # the money. The block is rendered from the persisted book
    # (positions / position_legs) plus the current chain, never from a
    # parallel calculation, so it cannot drift from what the engine
    # actually did.
    trade_report_enabled:          bool  = True
    # each_cycle -> every trade of the session, every cycle. This is the
    #               requested behaviour and the loudest one: a trade that
    #               closed at 11:00 is still reprinted at 15:00.
    # on_change  -> a trade is reprinted only when it opened, closed, or
    #               its unrealised P&L moved by trade_report_mark_eps.
    # off        -> nothing is printed.
    trade_report_mode:             str   = "each_cycle"
    trade_report_mark_eps:         float = 25.0
    # 0 = no cap. A cap keeps a many-trade session readable; the newest
    # trades are the ones printed when the cap bites.
    trade_report_max_per_cycle:    int   = 0

    # ── v8: Telegram lifecycle updates ────────────────────────────────
    # Five messages and no more: the engine started, a heartbeat every
    # telegram_heartbeat_min minutes while it runs, a trade order placed, a
    # trade order closed, and the engine stopped (with the reason). They are
    # sent by telegram_reporter.TelegramReporter on its own daemon thread, so
    # a slow or dead network can never stall a trading cycle.
    # The bot token and chat id are the v6 alert ones (TELEGRAM_BOT_TOKEN /
    # TELEGRAM_CHAT_ID); telegram_report_chat_id optionally sends these
    # reports to a different chat than the failure alerts.
    telegram_updates_enabled:      bool  = True
    telegram_report_chat_id:       str   = ""
    # 15 minutes is what the operator asked for. The floor is 1 minute:
    # Telegram allows roughly 20 messages a minute into one group chat, and
    # a heartbeat faster than that would compete with the trade events for
    # the same budget.
    telegram_heartbeat_min:        float = 15.0
    # Minimum spacing between two sends, default 3.5s = ~17/minute, inside
    # Telegram's per-chat flood limit, so a burst of closes queues rather
    # than 429s.
    telegram_min_gap_sec:          float = 3.5
    telegram_timeout_sec:          float = 8.0
    telegram_max_queue:            int   = 60
    # HTML keeps the trade block monospaced with <pre>; "" sends plain text.
    telegram_parse_mode:           str   = "HTML"
    # console -> the exact 84-column block the terminal prints.
    # compact -> the same fields at 44 columns, for a phone screen that
    #            would otherwise wrap every rule and every leg line.
    telegram_trade_block_style:    str   = "console"
    # A heartbeat carries the trades still in progress; a stop carries the
    # whole day. Switch this off for status lines only.
    telegram_include_open_blocks:  bool  = True


    # ══ PATCH_V27: open-drive spike exclusion for extreme fades ══
    # 10-Sep: DH wick 23495, midday LH 23474, raw day range ~92pts
    # until the close — the 100pt fade gate never opened. Use a
    # lower floor when the wick still owns the extreme, locate on
    # post-open highs, and defer bear/range credit until 12:15.
    open_spike_min_gap_pts:            float = 15.0
    open_spike_cutoff_hhmm:            str   = "09:45"
    open_spike_wait_until_hhmm:        str   = "12:15"
    # Spot pullback from the open-HIGH wick that marks the lower high as
    # resolved (RANGE may trade; directional BEAR still waits for fade/clock).
    open_spike_pullback_pts:           float = 30.0
    open_spike_fade_min_range_pts:     float = 70.0
    # Earlier release of open_spike_wait when tape retests the upper zone
    # (lower-high geography), not when sitting at session lows.
    open_spike_lower_high_after_hhmm:  str   = "10:45"
    open_spike_lower_high_loc_min:     float = 0.70

    # ── v44: horizon-blended accessors (single source for every DTE-keyed
    # risk quantity; see dte_blend() at module level). Each returns the
    # expiry-day value on DTE0, the weekly value on DTE>=2, and the
    # sqrt-life interpolation on DTE1. Where a DTE1 field is explicitly
    # configured it wins, so an operator can still pin a row.
    def stop_mult_for_dte(self, dte: Optional[int]) -> float:
        if dte == 1 and self.stop_mult_dte1 is not None:
            return float(self.stop_mult_dte1)
        return by_dte(dte, self.stop_mult_dte0, self.stop_mult_dte2p)

    def target_pct_for_dte(self, dte: Optional[int]) -> float:
        if dte == 1 and self.target_pct_dte1 is not None:
            return float(self.target_pct_dte1)
        return by_dte(dte, self.target_pct_dte0, self.target_pct_dte2p)

    def delta_close_for_dte(self, dte: Optional[int]) -> float:
        return by_dte(dte, self.delta_close_dte0, self.delta_close_dte1p)

    def gamma_tail_prob_for_dte(self, dte: Optional[int]) -> float:
        return by_dte(dte, self.gamma_tail_prob_dte0, self.gamma_tail_prob_dte1p)

    def ev_carry_discount_for_dte(self, dte: Optional[int]) -> float:
        # 1.0 = no theta credit (expiry-day conservative), weekly = the
        # measured discount. DTE1 used to be charged the full expiry-day
        # severity despite carrying a night of theta.
        return by_dte(dte, 1.0, self.ev_carry_discount_dte2p)

    def profit_lock_pct_for_dte(self, dte: Optional[int]) -> float:
        # Arming bar only: DTE0 keeps the noisy 40% print. DTE1+ uses the
        # weekly 22% bar — blending DTE1 toward expiry (→~29%) left morning
        # winners unlocked on holiday-shifted Fridays (Sep11 peak ~22% at
        # 11:45 never armed; lock finally engaged after 13:30 and stopped
        # out for scraps). Trail keep_frac still blends; near-expiry also
        # caps unlocked give-back in points (see max_giveback helpers).
        try:
            _d = int(dte) if dte is not None else 2
        except (TypeError, ValueError):
            _d = 2
        if _d <= 0:
            return float(self.profit_lock_pct_dte0)
        return float(self.profit_lock_pct_dte1plus)

    def profit_lock_keep_frac_for_dte(self, dte: Optional[int]) -> float:
        return by_dte(dte, self.profit_lock_keep_frac_dte0,
                      self.profit_lock_keep_frac_dte1plus)

    def profit_lock_max_giveback_pts_for_dte(
        self, dte: Optional[int]
    ) -> Optional[float]:
        """Point cap on unlocked give-back, or None when uncapped."""
        try:
            _d = int(dte) if dte is not None else 2
        except (TypeError, ValueError):
            _d = 2
        if _d <= 0:
            v = getattr(self, "profit_lock_max_giveback_pts_dte0", None)
        elif _d == 1:
            v = getattr(self, "profit_lock_max_giveback_pts_dte1", None)
        else:
            return None
        try:
            _v = float(v) if v is not None else None
        except (TypeError, ValueError):
            return None
        if _v is None or _v <= 0:
            return None
        return _v

    def __repr__(self) -> str:
        def mask(s: str) -> str:
            if not s:
                return "<empty>"
            return (s[:4] + "..." + s[-2:]) if len(s) > 8 else "***"
        return (
            f"Config(paper={self.paper_trade_mode}, "
            f"lot={self.lot_size}, "
            f"capital={self.starting_capital:,.0f}, "
            f"api_key={mask(self.upstox_api_key)}, "
            f"token={mask(self.upstox_access_token)})"
        )


# ─────────────────────────────────────────────
# CONFIG LOADER
# ─────────────────────────────────────────────

def contract_lot_size(contracts, expiry) -> Optional[int]:
    """Lot size the broker lists for one expiry's option contracts.

    None when no contract of that expiry carries a positive lot_size (the
    replay stub lists bare expiries) or when the series lists more than one
    size - in both cases the configured size is kept. NSE applies a revised
    lot size per series (the 75->65 change started with the Jan-2026
    contracts while December's ran out on 75), so the size must come from
    the series actually traded, not from any contract in the list.
    """
    want = str(expiry)[:10]
    sizes = set()
    for c in contracts or []:
        if not isinstance(c, dict) or str(c.get("expiry") or "")[:10] != want:
            continue
        try:
            n = int(float(c.get("lot_size") or 0))
        except (TypeError, ValueError):
            continue
        if n > 0:
            sizes.add(n)
    return sizes.pop() if len(sizes) == 1 else None


def set_config_lot_size(config: "Config", lot_size: int) -> int:
    """Change lot_size on the shared Config in place; returns the old value.

    Config is frozen and one instance is shared by every engine, which all
    read config.lot_size directly, so an in-place change reaches every
    sizing, cost and P&L path at once. Only the broker lot-size sync in
    data_engine should call this.
    """
    old = int(getattr(config, "lot_size", 0) or 0)
    object.__setattr__(config, "lot_size", int(lot_size))
    return old


def load_config(env_file: Path = ENV_FILE) -> Config:
    """
    Load Config from env.txt (file values override OS environment).
    Applies safety checks and clamps dangerous values.

    v4.1: every default below is the authoritative engine tuning — it
    reproduces the previously shipped env.txt values exactly, so a
    token-only env.txt behaves identically to the old full file. Any key
    still present in env.txt (or OS env) overrides its default, so
    deliberate tuning keeps working; unknown keys are ignored.
    """
    ensure_env_file(env_file)
    file_env = load_env_file(env_file)
    # File values override OS env
    env = {**os.environ, **file_env}

    # ── Risk parameter safety ────────────────────────────────────────────────
    # v3.10 (patch_v1): 0.6% per trade capped every defined-risk near-weekly
    # structure at a single lot, below the size where fixed brokerage (per
    # order, not per lot) can be amortised against the slow DTE-3/4 theta —
    # so directionally-correct near-weekly trades still lost to costs. A
    # defined-risk (capped-loss) intraday structure can carry a larger per-
    # trade budget than naked selling; 1.2% per trade / 4.0% daily lets it
    # size to a cost-viable 2+ lots while keeping the daily stop intact.
    #
    # ── v11 (patch_v11): 2.0% per trade / 8.0% daily ─────────────────────
    # THIS IS LEVERAGE, NOT ALPHA. Nothing about the edge changes - the same
    # five setups on the same four sessions, at a larger ticket. It is here
    # because the book was committing only 1.2-3.3% of capital per trade
    # against a 1.0 lakh account while its realised risk ran far below its
    # structural risk, and the operator asked for CAGR specifically.
    #
    # Measured on 2026-09-08..11 replayed in one process (v10 exit ladder
    # applied), against the 1.2% / 4.0% baseline:
    #
    #   per-trade / daily    4-day net    worst single-trade    worst observed
    #                                          structural loss   unrealised P&L
    #   1.2% /  4.0%          +12,494.66     32,925 (3.29%)        -3,795
    #   2.0% /  8.0%  <- here +18,596.09     41,321 (4.13%)        -4,744
    #   3.0% / 10.0%          +21,774.72     54,628 (5.46%)        -4,744
    #
    # Profit scales SUB-linearly (1.67x the budget buys 1.49x the profit)
    # because LOT_CAPS_BY_DAY binds first - Friday caps at 5 lots - while the
    # tail scales linearly. The daily stop is raised to 8.0% alongside it
    # because the clamp below requires per-trade < daily/3, and because a
    # 2.0% per-trade budget inside a 4.0% daily stop would halt the book
    # after two losers. Three consecutive structural losses at 2.0% still fit
    # inside the 8.0% stop, which is the arithmetic the clamp protects.
    #
    # Revert with MAX_RISK_PER_TRADE_PCT=0.012 and MAX_DAILY_LOSS_PCT=0.04 in
    # env.txt - env.txt overrides these defaults, no code change needed. For
    # the more aggressive row use 0.030 / 0.10 the same way.
    max_daily_loss_pct = _get_float(env, "MAX_DAILY_LOSS_PCT", 0.08)
    max_risk_per_trade_pct = _get_float(env, "MAX_RISK_PER_TRADE_PCT", 0.020)

    # Clamp: max risk per trade must be < max daily loss / 3
    safe_max = round(max_daily_loss_pct / 3.0 - 0.001, 4)
    if max_risk_per_trade_pct >= max_daily_loss_pct / 3.0:
        print(
            f"[WARNING] MAX_RISK_PER_TRADE_PCT clamped to {safe_max} "
            f"(must be < MAX_DAILY_LOSS_PCT/3)"
        )
        max_risk_per_trade_pct = max(safe_max, 0.001)

    # ── Paper trade safety ───────────────────────────────────────────────────
    paper_trade_mode = _get_bool(env, "PAPER_TRADE_MODE", True)
    live_rates_verified = _get_bool(env, "LIVE_RATES_VERIFIED", False)
    if not paper_trade_mode and not live_rates_verified:
        print("[SAFETY] LIVE_RATES_VERIFIED=false → forcing PAPER_TRADE_MODE=true")
        paper_trade_mode = True

    # ── Paths ────────────────────────────────────────────────────────────────
    db_path = Path(env.get("DB_PATH", str(DEFAULT_DB_PATH)))
    if not db_path.is_absolute():
        db_path = BASE_DIR / db_path

    log_dir = Path(env.get("LOG_DIR", str(DEFAULT_LOG_DIR)))
    if not log_dir.is_absolute():
        log_dir = BASE_DIR / log_dir

    # ── Rate limits ──────────────────────────────────────────────────────────
    rate_limits = {
        "quote":      {"per_second": 8,  "per_minute": 120, "per_30min": 1200},
        "historical": {"per_second": 5,  "per_minute": 60,  "per_30min": 600},
        "chain":      {"per_second": 3,  "per_minute": 30,  "per_30min": 300},
        # Upstox applies the combined order-write bucket to place/modify/cancel.
        # Order status reads use the standard API bucket below.
        "order":      {"per_second": 10, "per_minute": 500, "per_30min": 2000},
        "order_read": {"per_second": 50, "per_minute": 500, "per_30min": 2000},
        "default":    {"per_second": 5,  "per_minute": 60,  "per_30min": 600},
    }

    return Config(
        # Credentials
        upstox_api_key=env.get("UPSTOX_API_KEY", ""),
        upstox_api_secret=env.get("UPSTOX_API_SECRET", ""),
        upstox_redirect_uri=env.get("UPSTOX_REDIRECT_URI", ""),
        upstox_access_token=env.get("UPSTOX_ACCESS_TOKEN", ""),

        # Mode
        paper_trade_mode=paper_trade_mode,

        # Capital
        starting_capital=_get_float(env, "STARTING_CAPITAL", 1_000_000.0),
        max_daily_loss_pct=max_daily_loss_pct,
        max_risk_per_trade_pct=max_risk_per_trade_pct,

        # Contract
        lot_size=_get_int(env, "NIFTY_LOT_SIZE", 65),
        nifty_strike_step=_get_int(env, "NIFTY_STRIKE_STEP", 50),

        # Costs
        # v7: STT on the SALE of an option in securities is 0.15% of the
        # premium for transactions on/after 1 April 2026 (Budget 2026,
        # clause 143 of the Finance Bill 2026: 0.10% -> 0.15% on premium,
        # 0.125% -> 0.15% on exercise; futures went 0.02% -> 0.05%). The
        # engine had been costing every 2026 trade at the superseded rate,
        # so the single largest statutory charge on a short-premium book
        # was understated by a third. That is not a rounding difference:
        # it feeds _round_trip_friction, the minimum-credit gate, the EV
        # gate, lot sizing and net P&L, so trades were being approved
        # against a tax that no longer exists. Override STT_OPTIONS_SELL
        # in env.txt when replaying a session that settled under 0.10%.
        stt_options_sell=_get_float(env, "STT_OPTIONS_SELL", 0.0015),
        stt_options_exercise=_get_float(env, "STT_OPTIONS_EXERCISE", 0.0015),
        brokerage_per_order=_get_float(env, "BROKERAGE_PER_ORDER", 20.0),
        exchange_txn_rate=_get_float(env, "EXCHANGE_TXN_RATE", 0.0003553),
        sebi_rate=_get_float(env, "SEBI_RATE", 0.000001),
        stamp_duty_buy_options=_get_float(env, "STAMP_DUTY_BUY_OPTIONS", 0.00003),

        # Windows
        # Extended session: open 09:30 (OR still gates real risk), last
        # entry 14:50 with afternoon buffer into the 15:15 weekly flat.
        trading_window_start=_get_time(env, "TRADING_WINDOW_START", dtime(9, 30)),
        # Last entry 15:05 — 10m buffer into 15:15 weekly flat (extended).
        trading_window_last_entry=_get_time(env, "TRADING_WINDOW_LAST_ENTRY", dtime(15, 5)),
        # Defined-risk, non-expiry NIFTY positions may remain open past the
        # 15:00 expiry-day square-off, leaving a small but tradeable
        # final-theta window while deliberately flattening before the
        # end-of-session liquidity taper. Tuesday / 0DTE continues to use its
        # separate 15:00 hard exit (data_engine overrides the window on any
        # DTE-0 session, not only on a Tuesday).
        #
        # PATCH_V14: 15:20 -> 15:15, for two reasons that are both about the
        # live order path and neither about the strategy.
        #   (a) Orders go out as product="I" (execution_engine._dispatch_write
        #       -> UpstoxClient.place_order), and the broker's own intraday
        #       F&O RMS sweep is at 15:20. A hard exit scheduled ON the
        #       minute the broker force-squares is not an exit: it is a race
        #       the engine loses whenever a leg needs a re-price, and the
        #       penalty fill is the broker's, not ours.
        #   (b) The value was dead anyway. perform_hard_exit_sweep() clamped
        #       its trigger to min(15:00, HARD_EXIT_TIME), so live flattened
        #       everything at 15:00 while the position-level Priority-7 exit
        #       and the entry gates both read 15:20 from state. The replay
        #       harness never calls the sweep, so it held positions to 15:20:
        #       the two paths disagreed by twenty minutes on every non-expiry
        #       session. Measured on the five recorded sessions, that gap was
        #       worth Rs 5,711 - the 2026-09-09 closing-hour long put is only
        #       enterable at all when the square-off is after 14:35, and the
        #       2026-09-11 long call is banked twenty minutes earlier.
        # 15:15 keeps five minutes of margin before the broker sweep, and the
        # sweep now honours the position's own hard exit instead of clamping
        # it (see execution_engine.perform_hard_exit_sweep).
        hard_exit_time=_get_time(env, "HARD_EXIT_TIME", dtime(15, 15)),
        tuesday_hard_exit=_get_time(env, "TUESDAY_HARD_EXIT", dtime(15, 0)),
        tuesday_last_entry=_get_time(env, "TUESDAY_LAST_ENTRY", dtime(12, 30)),

        # Limits. Two slots: a second structure may sit beside an open one
        # when it is a DIFFERENT trade (opposite credit side, or aligned
        # long premium) - see strategy_engine._slot_conflict. Every open
        # position is sized on its own max_risk_per_trade_pct budget, so
        # peak exposure is at most 2x a single ticket; the daily loss halt
        # is unchanged.
        max_concurrent_positions=_get_int(env, "MAX_CONCURRENT_POSITIONS", 2),
        max_entries_per_day=_get_int(env, "MAX_ENTRIES_PER_DAY", 3),

        # Paths
        db_path=db_path,
        log_dir=log_dir,
        log_level=env.get("LOG_LEVEL", "INFO"),

        # API
        request_timeout_seconds=_get_float(env, "REQUEST_TIMEOUT_SECONDS", 10.0),
        max_retries=_get_int(env, "MAX_RETRIES", 3),
        rate_limits=rate_limits,

        # Technical
        adx_period=_get_int(env, "ADX_PERIOD", 14),
        adx_trend_threshold=_get_float(env, "ADX_TREND_THRESHOLD", 20.0),
        adx_strong_threshold=_get_float(env, "ADX_STRONG_THRESHOLD", 28.0),
        ema_fast=_get_int(env, "EMA_FAST", 9),
        ema_slow=_get_int(env, "EMA_SLOW", 21),
        mtf_resample_15=env.get("MTF_RESAMPLE_15", "900s"),
        mtf_resample_60=env.get("MTF_RESAMPLE_60", "3600s"),
        min_bars_for_adx=_get_int(env, "MIN_BARS_FOR_ADX", 20),
        min_bars_for_ema_slow=_get_int(env, "MIN_BARS_FOR_EMA_SLOW", 25),

        # VIX regimes
        vix_suppressed=_get_float(env, "VIX_SUPPRESSED", 12.5),
        vix_low=_get_float(env, "VIX_LOW", 16.0),
        vix_normal=_get_float(env, "VIX_NORMAL", 22.0),
        vix_elevated=_get_float(env, "VIX_ELEVATED", 28.0),

        # ABORT
        abort_vix_spike_pct=_get_float(env, "ABORT_VIX_SPIKE_PCT", 15.0),
        abort_vix_absolute=_get_float(env, "ABORT_VIX_ABSOLUTE", 24.0),
        vix_fail_limit=_get_int(env, "VIX_FAIL_LIMIT", 5),

        # VRP
        # Dual-rail: slightly lower sell bar so borderline rich days express
        # credit instead of sitting NEUTRAL→flat (was 2.0).
        vrp_sell_threshold_default=_get_float(env, "VRP_SELL_THRESHOLD", 1.5),
        vrp_fair_threshold_default=_get_float(env, "VRP_FAIR_THRESHOLD", 1.0),
        vrp_smoothing_cycles=_get_int(env, "VRP_SMOOTHING_CYCLES", 5),

        # Regime
        regime_calc_interval_sec=_get_int(env, "REGIME_CALC_INTERVAL_SEC", 15),
        regime_persistence_cycles=_get_int(env, "REGIME_PERSISTENCE_CYCLES", 3),
        # Dual-rail: spent-move NEUTRAL stamp was blanking sell days that still
        # had harvest left; 150 leaves threat-side strategy gates in charge.
        day_move_used_block_pct=_get_float(env, "DAY_MOVE_USED_BLOCK_PCT", 150.0),
        day_move_range_factor=min(max(
            _get_float(env, "DAY_MOVE_RANGE_FACTOR", 1.93), 1.0), 2.5),

        # OI / positioning
        oi_change_lookback_min=_get_int(env, "OI_CHANGE_LOOKBACK_MIN", 30),
        oi_buildup_threshold=_get_float(env, "OI_BUILDUP_THRESHOLD", 0.08),
        oi_unwind_threshold=_get_float(env, "OI_UNWIND_THRESHOLD", -0.08),
        oi_wall_strong=_get_float(env, "OI_WALL_STRONG", 2.5),
        oi_wall_moderate=_get_float(env, "OI_WALL_MODERATE", 1.7),
        pcr_bullish_threshold=_get_float(env, "PCR_BULLISH_THRESHOLD", 0.72),
        pcr_bearish_threshold=_get_float(env, "PCR_BEARISH_THRESHOLD", 1.28),
        skew_bearish_threshold=_get_float(env, "SKEW_BEARISH_THRESHOLD", 3.0),
        skew_bullish_threshold=_get_float(env, "SKEW_BULLISH_THRESHOLD", 0.95),

        # Exit rules
        delta_close_threshold=_get_float(env, "DELTA_CLOSE_THRESHOLD", 0.28),
        spot_proximity_pts=_get_int(env, "SPOT_PROXIMITY_PTS", 40),
        price_stop_straddle_mult=_get_float(env, "PRICE_STOP_STRADDLE_MULT", 0.42),
        profit_lock_pct_dte0=_get_float(env, "PROFIT_LOCK_PCT_DTE0", 0.40),
        profit_lock_pct_dte1plus=_get_float(env, "PROFIT_LOCK_PCT_DTE1PLUS", 0.22),  # PATCH_V12: was 0.25
        hard_profit_take_pct=min(max(_get_float(env, "HARD_PROFIT_TAKE_PCT", 0.40), 0.05), 1.00),
        cheap_buyback_pts=_get_float(env, "CHEAP_BUYBACK_PTS", 5.0),
        cheap_buyback_after_time=_get_time(env, "CHEAP_BUYBACK_AFTER_TIME", dtime(13, 0)),

        # Calibration
        min_trading_days_for_calibration=_get_int(
            env, "MIN_TRADING_DAYS_FOR_CALIBRATION", 20
        ),
        calibration_interval_sec=_get_int(env, "CALIBRATION_INTERVAL_SEC", 3600),
        spot_bar_interval_sec=_get_int(env, "SPOT_BAR_INTERVAL_SEC", 60),
        hv_lookback_days=_get_int(env, "HV_LOOKBACK_DAYS", 20),

        # Event
        event_size_multiplier=_get_float(env, "EVENT_SIZE_MULTIPLIER", 0.25),
        day_size_monday=min(max(_get_float(env, "DAY_SIZE_MONDAY", 0.60), 0.10), 1.20),
        day_size_tuesday=min(max(_get_float(env, "DAY_SIZE_TUESDAY", 0.85), 0.10), 1.20),
        day_size_wednesday=min(max(_get_float(env, "DAY_SIZE_WEDNESDAY", 0.65), 0.10), 1.20),
        day_size_thursday=min(max(_get_float(env, "DAY_SIZE_THURSDAY", 0.65), 0.10), 1.20),
        day_size_friday=min(max(_get_float(env, "DAY_SIZE_FRIDAY", 0.55), 0.10), 1.20),
        defined_risk_only_on_event=_get_bool(env, "DEFINED_RISK_ONLY_ON_EVENT", True),
        tuesday_early_exit_enabled=_get_bool(env, "TUESDAY_EARLY_EXIT_ENABLED", True),

        # Straddle
        straddle_explosion_pct=_get_float(env, "STRADDLE_EXPLOSION_PCT", 18.0),
        straddle_roc_window_min=_get_int(env, "STRADDLE_ROC_WINDOW_MIN", 15),
        straddle_roc_alert_pct=_get_float(env, "STRADDLE_ROC_ALERT_PCT", 12.0),

        # Phantom
        phantom_trade_tracking=_get_bool(env, "PHANTOM_TRADE_TRACKING", True),

        # Misc
        gift_nifty_instrument_key=env.get("GIFT_NIFTY_INSTRUMENT_KEY", "").strip(),

        # v3.1 profitability calibration
        or_pct_very_narrow=_get_float(env, "OR_PCT_VERY_NARROW", 0.0020),
        or_pct_narrow=_get_float(env, "OR_PCT_NARROW", 0.0036),
        or_pct_moderate=_get_float(env, "OR_PCT_MODERATE", 0.0055),
        or_pct_wide=_get_float(env, "OR_PCT_WIDE", 0.0078),
        or_straddle_very_narrow=_get_float(env, "OR_STRADDLE_VERY_NARROW", 0.24),
        or_straddle_narrow=_get_float(env, "OR_STRADDLE_NARROW", 0.42),
        or_straddle_moderate=_get_float(env, "OR_STRADDLE_MODERATE", 0.62),
        or_straddle_wide=_get_float(env, "OR_STRADDLE_WIDE", 0.86),
        spot_proximity_pct=_get_float(env, "SPOT_PROXIMITY_PCT", 0.0016),
        spot_velocity_pct=_get_float(env, "SPOT_VELOCITY_PCT", 0.0014),
        stop_efficacy=min(max(_get_float(env, "STOP_EFFICACY", 0.55), 0.0), 0.80),
        gamma_tail_prob_dte0=_get_float(env, "GAMMA_TAIL_PROB_DTE0", 0.055),
        gamma_tail_prob_dte1p=_get_float(env, "GAMMA_TAIL_PROB_DTE1P", 0.025),
        entry_slippage_mult=_get_float(env, "ENTRY_SLIPPAGE_MULT", 0.35),
        exit_slippage_mult=_get_float(env, "EXIT_SLIPPAGE_MULT", 2.25),
        spread_abs_tolerance=_get_float(env, "SPREAD_ABS_TOLERANCE", 0.85),
        max_dte_tradeable=_get_int(env, "MAX_DTE_TRADEABLE", 5),

        # v3.2 profitability calibration
        stop_mult_dte0=min(max(_get_float(env, "STOP_MULT_DTE0", 1.60), 1.15), 2.50),
        stop_mult_dte1=(min(max(_get_float(env, "STOP_MULT_DTE1", 0.0), 1.15), 2.50)
                        if env.get("STOP_MULT_DTE1") not in (None, "") else None),
        stop_mult_dte2p=min(max(_get_float(env, "STOP_MULT_DTE2P", 1.70), 1.15), 3.00),
        target_pct_dte0=min(max(_get_float(env, "TARGET_PCT_DTE0", 0.70), 0.18), 0.85),
        target_pct_dte1=(min(max(_get_float(env, "TARGET_PCT_DTE1", 0.0), 0.18), 0.70)
                         if env.get("TARGET_PCT_DTE1") not in (None, "") else None),
        target_pct_dte2p=min(max(_get_float(env, "TARGET_PCT_DTE2P", 0.40), 0.18), 0.70),
        delta_close_dte0=min(max(_get_float(env, "DELTA_CLOSE_DTE0", 0.45), 0.20), 0.55),
        delta_close_dte1p=min(max(_get_float(env, "DELTA_CLOSE_DTE1P", 0.30), 0.18), 0.50),
        price_stop_wing_frac=min(max(_get_float(env, "PRICE_STOP_WING_FRAC", 0.30), 0.10), 0.80),
        price_stop_min_pts=max(_get_float(env, "PRICE_STOP_MIN_PTS", 25.0), 5.0),
        price_stop_max_frac_of_dist=min(max(_get_float(env, "PRICE_STOP_MAX_FRAC_OF_DIST", 0.40), 0.15), 0.80),
        short_delta_flat=min(max(_get_float(env, "SHORT_DELTA_FLAT", 0.32), 0.08), 0.35),
        short_delta_trend=min(max(_get_float(env, "SHORT_DELTA_TREND", 0.30), 0.07), 0.32),
        short_delta_strong=min(max(_get_float(env, "SHORT_DELTA_STRONG", 0.28), 0.06), 0.30),
        em_band_lo=min(max(_get_float(env, "EM_BAND_LO", 0.80), 0.40), 1.20),
        em_band_hi=min(max(_get_float(env, "EM_BAND_HI", 1.35), 0.90), 2.50),
        prox_gap_frac_dte0=min(max(_get_float(env, "PROX_GAP_FRAC_DTE0", 0.70), 0.50), 0.95),
        prox_skip_dte0_with_trend=_get_bool(env, "PROX_SKIP_DTE0_WITH_TREND", True),
        max_friction_frac_of_credit=min(max(_get_float(env, "MAX_FRICTION_FRAC_OF_CREDIT", 0.28), 0.05), 0.60),
        max_brokerage_frac_of_credit=min(max(_get_float(env, "MAX_BROKERAGE_FRAC_OF_CREDIT", 0.15), 0.02), 0.40),
        min_target_over_friction=min(max(_get_float(env, "MIN_TARGET_OVER_FRICTION", 1.25), 1.00), 3.00),
        # v3.3: DTE-0 credit/risk ladder + VIX reference for scaling
        credit_risk_ratio_dte0_early=min(max(_get_float(env, "CREDIT_RISK_RATIO_DTE0_EARLY", 0.16), 0.05), 0.40),
        credit_risk_ratio_dte0_mid=min(max(_get_float(env, "CREDIT_RISK_RATIO_DTE0_MID", 0.13), 0.05), 0.40),
        credit_risk_ratio_dte0_late=min(max(_get_float(env, "CREDIT_RISK_RATIO_DTE0_LATE", 0.10), 0.04), 0.40),
        credit_risk_ratio_away_side=min(max(_get_float(env, "CREDIT_RISK_RATIO_AWAY_SIDE", 0.04), 0.02), 0.20),
        credit_ratio_vix_ref=min(max(_get_float(env, "CREDIT_RATIO_VIX_REF", 13.5), 10.0), 20.0),
        # v3.3: EV-gate honesty bounds and minimum edge
        iv_sigma_cap_ratio=min(max(_get_float(env, "IV_SIGMA_CAP_RATIO", 1.15), 1.00), 2.00),
        atm_iv_vix_cap=min(max(_get_float(env, "ATM_IV_VIX_CAP", 1.35), 1.00), 2.50),
        min_ev_frac_of_credit=min(max(_get_float(env, "MIN_EV_FRAC_OF_CREDIT", 0.03), 0.01), 0.20),
        min_ev_frac_of_friction=min(max(_get_float(env, "MIN_EV_FRAC_OF_FRICTION", 0.35), 0.20), 1.00),
        ev_blend_model_w=min(max(_get_float(env, "EV_BLEND_MODEL_W", 0.40), 0.05), 0.90),
        ev_blend_prior_w=min(max(_get_float(env, "EV_BLEND_PRIOR_W", 0.30), 0.05), 0.90),
        ev_blend_market_w=min(max(_get_float(env, "EV_BLEND_MARKET_W", 0.30), 0.00), 0.90),
        ev_strong_sell_prior_bonus=min(max(_get_float(env, "EV_STRONG_SELL_PRIOR_BONUS", 0.05), 0.0), 0.08),
        ev_regime_align_bonus=min(max(_get_float(env, "EV_REGIME_ALIGN_BONUS", 0.05), 0.0), 0.08),
        min_lots_fraction=min(max(_get_float(env, "MIN_LOTS_FRACTION", 0.60), 0.10), 1.00),
        # FORCE_LOTS: post-decision qty clamp only. 0 / empty / missing = off.
        force_lots=(
            (lambda _n: _n if _n >= 1 else None)(_get_int(env, "FORCE_LOTS", 0))
        ),
        wing_cost_frac_max=min(max(_get_float(env, "WING_COST_FRAC_MAX", 0.50), 0.10), 0.70),
        condor_weak_side_min_frac=min(max(_get_float(env, "CONDOR_WEAK_SIDE_MIN_FRAC", 0.30), 0.05), 0.50),
        # v4.2 fresh-weekly (DTE >= 2) intraday premium selling
        short_delta_flat_weekly=min(max(_get_float(env, "SHORT_DELTA_FLAT_WEEKLY", 0.24), 0.08), 0.35),
        short_delta_trend_weekly=min(max(_get_float(env, "SHORT_DELTA_TREND_WEEKLY", 0.22), 0.07), 0.30),
        short_delta_strong_weekly=min(max(_get_float(env, "SHORT_DELTA_STRONG_WEEKLY", 0.18), 0.06), 0.25),
        em_band_lo_weekly=min(max(_get_float(env, "EM_BAND_LO_WEEKLY", 0.55), 0.30), 1.20),
        em_band_hi_weekly=min(max(_get_float(env, "EM_BAND_HI_WEEKLY", 2.10), 1.20), 3.00),
        em_band_hi_condor_weekly=min(max(_get_float(env, "EM_BAND_HI_CONDOR_WEEKLY", 1.35), 0.80), 2.00),
        wing_cost_frac_max_weekly=min(max(_get_float(env, "WING_COST_FRAC_MAX_WEEKLY", 0.58), 0.30), 0.80),
        construct_fail_hold_min=min(max(_get_float(env, "CONSTRUCT_FAIL_HOLD_MIN", 10.0), 1.0), 60.0),
        construct_fail_latch_after=min(max(_get_int(env, "CONSTRUCT_FAIL_LATCH_AFTER", 2), 1), 5),
        construct_fail_deep_ev_pts=max(min(_get_float(env, "CONSTRUCT_FAIL_DEEP_EV_PTS", -10.0), -1.0), -100.0),
        range_adx_wide_max=min(max(_get_float(env, "RANGE_ADX_WIDE_MAX", 28.0), 20.0), 40.0),
        range_adx_wide_size=min(max(_get_float(env, "RANGE_ADX_WIDE_SIZE", 0.80), 0.40), 1.00),
        unclear_range_size_weekly=min(max(_get_float(env, "UNCLEAR_RANGE_SIZE_WEEKLY", 0.75), 0.40), 1.00),
        soft_directional_size=min(max(_get_float(env, "SOFT_DIRECTIONAL_SIZE", 0.75), 0.40), 1.00),
        ev_carry_discount_dte2p=min(max(_get_float(env, "EV_CARRY_DISCOUNT_DTE2P", 0.62), 0.40), 1.00),
        adx_fast_resample=env.get("ADX_FAST_RESAMPLE", "300s").strip() or "300s",
        # ── v5 long-premium momentum expression ───────────────────────────
        momentum_enabled=_get_bool(env, "MOMENTUM_ENABLED", True),
        momentum_min_dte=_get_int(env, "MOMENTUM_MIN_DTE", 0),  # PATCH_V12: was 1
        momentum_max_dte=_get_int(env, "MOMENTUM_MAX_DTE", 3),
        # Dual-rail: align debit ADX floor with credit trend threshold so
        # soft directional days are not credit-refused AND debit-dark.
        momentum_adx_min=min(max(_get_float(env, "MOMENTUM_ADX_MIN", 20.0), 15.0), 60.0),
        momentum_event_adx_min=min(max(_get_float(env, "MOMENTUM_EVENT_ADX_MIN", 32.0), 24.0), 60.0),
        momentum_or_break_frac=min(max(_get_float(env, "MOMENTUM_OR_BREAK_FRAC", 0.15), 0.0), 1.00),
        momentum_vwap_buffer_pts=min(max(_get_float(env, "MOMENTUM_VWAP_BUFFER_PTS", 8.0), 0.0), 60.0),
        momentum_day_move_max_pct=min(max(_get_float(env, "MOMENTUM_DAY_MOVE_MAX_PCT", 200.0), 10.0), 400.0),  # PATCH_V12: was 90.0
        momentum_spent_extreme_peak_pct=min(max(_get_float(env, "MOMENTUM_SPENT_EXTREME_PEAK_PCT", 135.0), 100.0), 300.0),
        momentum_vix_gap_max_pct=min(max(_get_float(env, "MOMENTUM_VIX_GAP_MAX_PCT", 12.0), 0.5), 100.0),
        momentum_prem_min_pct_of_spot=min(max(_get_float(env, "MOMENTUM_PREM_MIN_PCT_OF_SPOT", 0.0018), 0.0002), 0.01),
        momentum_prem_max_pct_of_spot=min(max(_get_float(env, "MOMENTUM_PREM_MAX_PCT_OF_SPOT", 0.0090), 0.001), 0.03),
        momentum_min_prem_pts=min(max(_get_float(env, "MOMENTUM_MIN_PREM_PTS", 20.0), 1.0), 200.0),
        momentum_stop_frac=min(max(_get_float(env, "MOMENTUM_STOP_FRAC", 0.35), 0.10), 0.70),
        momentum_lock_trigger=min(max(_get_float(env, "MOMENTUM_LOCK_TRIGGER", 0.25), 0.05), 1.00),
        momentum_lock_keep_frac=min(max(_get_float(env, "MOMENTUM_LOCK_KEEP_FRAC", 0.50), 0.10), 0.95),
        momentum_hwm_large_frac=min(max(_get_float(env, "MOMENTUM_HWM_LARGE_FRAC", 0.60), 0.25), 2.00),
        momentum_hwm_giveback_frac=min(max(_get_float(env, "MOMENTUM_HWM_GIVEBACK_FRAC", 0.15), 0.05), 0.50),
        momentum_hwm_soft_frac=min(max(_get_float(env, "MOMENTUM_HWM_SOFT_FRAC", 0.25), 0.10), 1.00),
        momentum_hwm_soft_giveback_frac=min(
            max(_get_float(env, "MOMENTUM_HWM_SOFT_GIVEBACK_FRAC", 0.32), 0.10), 0.60
        ),
        momentum_hwm_afternoon_partial_frac=min(
            max(_get_float(env, "MOMENTUM_HWM_AFTERNOON_PARTIAL_FRAC", 0.0), 0.0),
            1.00,
        ),
        momentum_hwm_stale_giveback_frac=min(
            max(_get_float(env, "MOMENTUM_HWM_STALE_GIVEBACK_FRAC", 0.25), 0.10),
            0.50,
        ),
        momentum_hwm_pullback_frac=min(
            max(_get_float(env, "MOMENTUM_HWM_PULLBACK_FRAC", 0.03), 0.01), 0.15
        ),
        momentum_hwm_fade_pullback_frac=min(
            max(_get_float(env, "MOMENTUM_HWM_FADE_PULLBACK_FRAC", 0.08), 0.03), 0.25
        ),
        momentum_hwm_peak_age_min=min(
            max(_get_float(env, "MOMENTUM_HWM_PEAK_AGE_MIN", 10.0), 3.0), 45.0
        ),
        momentum_target_frac=min(max(_get_float(env, "MOMENTUM_TARGET_FRAC", 0.60), 0.10), 3.00),
        momentum_final_window_min=_get_int(env, "MOMENTUM_FINAL_WINDOW_MIN", 45),
        momentum_final_cut_min=min(max(_get_int(env, "MOMENTUM_FINAL_CUT_MIN", 60), 0), 120),
        momentum_counter_regime_size=min(max(_get_float(env, "MOMENTUM_COUNTER_REGIME_SIZE", 0.5), 0.1), 1.0),
        momentum_trend_first=_get_bool(env, "MOMENTUM_TREND_FIRST", True),
        struct_trend_enabled=_get_bool(env, "STRUCT_TREND_ENABLED", True),
        struct_gate_waive_puts=_get_bool(env, "STRUCT_GATE_WAIVE_PUTS", False),
        struct_gate_waive_calls=_get_bool(env, "STRUCT_GATE_WAIVE_CALLS", False),
        struct_boot_waive_puts=_get_bool(env, "STRUCT_BOOT_WAIVE_PUTS", True),
        struct_boot_waive_calls=_get_bool(env, "STRUCT_BOOT_WAIVE_CALLS", True),
        struct_credit_waive=_get_bool(env, "STRUCT_CREDIT_WAIVE", True),
        struct_er_min=_get_float(env, "STRUCT_ER_MIN", 0.35),
        struct_disp_sig=_get_float(env, "STRUCT_DISP_SIG", 0.30),
        struct_release_sig=_get_float(env, "STRUCT_RELEASE_SIG", 0.05),
        struct_strong_er=_get_float(env, "STRUCT_STRONG_ER", 0.45),
        struct_strong_disp_sig=_get_float(env, "STRUCT_STRONG_DISP_SIG", 0.80),
        expiry_entry_start=env.get("EXPIRY_ENTRY_START", "09:45"),
        expiry_entry_end=env.get("EXPIRY_ENTRY_END", "14:15"),
        momentum_size_floor=min(max(_get_float(env, "MOMENTUM_SIZE_FLOOR", 0.80), 0.20), 1.00),
        momentum_risk_frac_of_budget=min(max(_get_float(env, "MOMENTUM_RISK_FRAC_OF_BUDGET", 1.00), 0.10), 1.00),
        momentum_min_lots=min(max(_get_float(env, "MOMENTUM_MIN_LOTS", 0.60), 0.10), 1.00),
        momentum_max_trades_per_day=_get_int(env, "MOMENTUM_MAX_TRADES_PER_DAY", 1),
        day_pnl_envelope_floor_rs=max(_get_float(env, "DAY_PNL_ENVELOPE_FLOOR_RS", 3000.0), 0.0),
        unbanked_debit_one_lot=_get_bool(env, "UNBANKED_DEBIT_ONE_LOT", False),
        green_press_long=_get_bool(env, "GREEN_PRESS_LONG", False),
        long_only_mode=_get_bool(env, "LONG_ONLY_MODE", True),
        long_fixed_lots=max(int(_get_float(env, "LONG_FIXED_LOTS", 10)), 0),
        long_min_reward_risk=max(_get_float(env, "LONG_MIN_REWARD_RISK", 0.0), 0.0),
        green_press_risk_banked_frac=max(_get_float(env, "GREEN_PRESS_RISK_BANKED_FRAC", 0.0), 0.0),
        momentum_early_gate_until=str(env.get("MOMENTUM_EARLY_GATE_UNTIL", "10:30") or "10:30").strip(),
        momentum_wide_or_gate_until=str(env.get("MOMENTUM_WIDE_OR_GATE_UNTIL", "12:30") or "12:30").strip(),
        momentum_boot_allow_iv_declining=_get_bool(env, "MOMENTUM_BOOT_ALLOW_IV_DECLINING", False),
        day_trend_lane=_get_bool(env, "DAY_TREND_LANE", False),
        day_trend_lane_fresh_min=max(_get_int(env, "DAY_TREND_LANE_FRESH_MIN", 10), 1),
        day_trend_lane_last_entry=str(env.get("DAY_TREND_LANE_LAST_ENTRY", "13:40") or "13:40").strip(),
        day_trend_lane_first_entry=str(env.get("DAY_TREND_LANE_FIRST_ENTRY", "09:45") or "09:45").strip(),
        unbanked_debit_risk_rs=max(_get_float(env, "UNBANKED_DEBIT_RISK_RS", 0.0), 0.0),
        momentum_spot_stop_pct=min(max(_get_float(env, "MOMENTUM_SPOT_STOP_PCT", 0.0033), 0.0), 0.02),
        momentum_reload_after_win=min(max(_get_int(env, "MOMENTUM_RELOAD_AFTER_WIN", 1), 0), 3),
        momentum_min_minutes_left=_get_int(env, "MOMENTUM_MIN_MINUTES_LEFT", 60),
        momentum_structural_risk_cap_mult=min(
            max(_get_float(env, "MOMENTUM_STRUCTURAL_RISK_CAP_MULT", 2.5), 1.0), 5.0
        ),
        # PATCH_V12: 0DTE momentum economics + event-day floor.
        momentum_dte0_risk_frac=min(max(_get_float(env, "MOMENTUM_DTE0_RISK_FRAC", 0.50), 0.10), 1.00),
        momentum_dte0_max_lots=min(max(_get_int(env, "MOMENTUM_DTE0_MAX_LOTS", 2), 1), 10),
        momentum_second_slot_max_lots=min(
            max(_get_int(env, "MOMENTUM_SECOND_SLOT_MAX_LOTS", 3), 1), 6
        ),
        momentum_event_size_floor=min(max(_get_float(env, "MOMENTUM_EVENT_SIZE_FLOOR", 0.40), 0.10), 1.00),
        momentum_block_markers=(
            tuple(
                s.strip().lower()
                for s in env.get("MOMENTUM_BLOCK_MARKERS", "").split(",")
                if s.strip()
            ) or Config.momentum_block_markers
        ),
        # v58: late window + sell cutoff (were dataclass-only; env ignored)
        momentum_late_enabled=_get_bool(env, "MOMENTUM_LATE_ENABLED", True),
        momentum_late_window_start=(
            env.get("MOMENTUM_LATE_WINDOW_START", "15:05").strip() or "15:05"
        ),
        momentum_late_window_end=(
            env.get("MOMENTUM_LATE_WINDOW_END", "15:10").strip() or "15:10"
        ),
        momentum_late_min_minutes_left=min(
            max(_get_int(env, "MOMENTUM_LATE_MIN_MINUTES_LEFT", 10), 5), 60
        ),
        momentum_late_adx_min=min(
            max(_get_float(env, "MOMENTUM_LATE_ADX_MIN", 28.0), 15.0), 60.0
        ),
        afternoon_credit_min_minutes_left=min(
            max(_get_float(env, "AFTERNOON_CREDIT_MIN_MINUTES_LEFT", 12.0), 8.0),
            90.0,
        ),
        # Always equal to late window start (credit / late debit abut)
        sell_regime_cutoff_hhmm=(
            env.get("MOMENTUM_LATE_WINDOW_START", "15:05").strip() or "15:05"
        ),
        orphan_flatten_at_broker=_get_bool(env, "ORPHAN_FLATTEN_AT_BROKER", True),
        allow_same_cycle_reentry=_get_bool(env, "ALLOW_SAME_CYCLE_REENTRY", True),
        allow_correlated_debit_beside_credit=_get_bool(
            env, "ALLOW_CORRELATED_DEBIT_BESIDE_CREDIT", False
        ),
        credit_beside_momentum_min_hold_min=min(
            max(
                _get_float(env, "CREDIT_BESIDE_MOMENTUM_MIN_HOLD_MIN", 25.0),
                5.0,
            ),
            60.0,
        ),
        # ── v6 live execution hardening ───────────────────────────────────
        order_max_retries=min(max(_get_int(env, "ORDER_MAX_RETRIES", 0), 0), 2),
        reconcile_after_timeout=_get_bool(env, "RECONCILE_AFTER_TIMEOUT", True),
        exit_escalate_after_sec=min(
            max(_get_float(env, "EXIT_ESCALATE_AFTER_SEC", 6.0), 2.0), 60.0
        ),
        exit_escalation_attempts=min(
            max(_get_int(env, "EXIT_ESCALATION_ATTEMPTS", 1), 0), 3
        ),
        exit_escalation_enabled=_get_bool(env, "EXIT_ESCALATION_ENABLED", True),
        market_as_limit=_get_bool(env, "MARKET_AS_LIMIT", True),
        market_protection_pct=min(
            max(_get_float(env, "MARKET_PROTECTION_PCT", 2.0), 1.0), 25.0
        ),
        order_tag_prefix=(env.get("ORDER_TAG_PREFIX", "nav6").strip() or "nav6")[:12],
        margin_preflight_mode=_get_choice(
            env, "MARGIN_PREFLIGHT_MODE", "warn", ("off", "warn", "block")
        ),
        daily_halt_action=_get_choice(
            env, "DAILY_HALT_ACTION", "flatten", ("block", "flatten", "terminate")
        ),
        soft_halt_frac=min(max(_get_float(env, "SOFT_HALT_FRAC", 0.50), 0.10), 1.00),
        flatten_on_daily_halt=_get_bool(env, "FLATTEN_ON_DAILY_HALT", True),
        watchdog_enabled=_get_bool(env, "WATCHDOG_ENABLED", True),
        watchdog_poll_sec=min(
            max(_get_float(env, "WATCHDOG_POLL_SEC", 5.0), 1.0), 60.0
        ),
        square_off_deadline=_get_time(env, "SQUARE_OFF_DEADLINE", dtime(15, 18)),
        feed_degrade_sec=min(max(_get_int(env, "FEED_DEGRADE_SEC", 45), 15), 600),
        feed_force_exit_sec=min(
            max(_get_int(env, "FEED_FORCE_EXIT_SEC", 120), 30), 1800
        ),
        exit_all_positions_fallback=_get_bool(
            env, "EXIT_ALL_POSITIONS_FALLBACK", False
        ),
        alert_telegram_bot_token=env.get("TELEGRAM_BOT_TOKEN", "").strip(),
        alert_telegram_chat_id=env.get("TELEGRAM_CHAT_ID", "").strip(),
        alert_webhook_url=env.get("ALERT_WEBHOOK_URL", "").strip(),
        alert_min_interval_sec=min(
            max(_get_float(env, "ALERT_MIN_INTERVAL_SEC", 3.0), 0.0), 60.0
        ),
        alert_timeout_sec=min(
            max(_get_float(env, "ALERT_TIMEOUT_SEC", 5.0), 1.0), 30.0
        ),
        # ── v7 per-trade console report ───────────────────────────────────
        trade_report_enabled=_get_bool(env, "TRADE_REPORT_ENABLED", True),
        trade_report_mode=_get_choice(
            env, "TRADE_REPORT_MODE", "each_cycle",
            ("each_cycle", "on_change", "off"),
        ),
        trade_report_mark_eps=min(
            max(_get_float(env, "TRADE_REPORT_MARK_EPS", 25.0), 0.0), 100000.0
        ),
        trade_report_max_per_cycle=min(
            max(_get_int(env, "TRADE_REPORT_MAX_PER_CYCLE", 0), 0), 500
        ),
        # ── v8 Telegram lifecycle updates ─────────────────────────────────
        # The token and chat id are read above with the v6 alert settings
        # (TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID), so one env.txt entry feeds
        # both the failure alerts and these lifecycle updates.
        telegram_updates_enabled=_get_bool(env, "TELEGRAM_UPDATES_ENABLED", True),
        telegram_report_chat_id=env.get("TELEGRAM_REPORT_CHAT_ID", "").strip(),
        telegram_heartbeat_min=min(
            max(_get_float(env, "TELEGRAM_HEARTBEAT_MIN", 15.0), 1.0), 240.0
        ),
        telegram_min_gap_sec=min(
            max(_get_float(env, "TELEGRAM_MIN_GAP_SEC", 3.5), 0.0), 60.0
        ),
        telegram_timeout_sec=min(
            max(_get_float(env, "TELEGRAM_TIMEOUT_SEC", 8.0), 1.0), 30.0
        ),
        telegram_max_queue=min(
            max(_get_int(env, "TELEGRAM_MAX_QUEUE", 60), 4), 1000
        ),
        # Not _get_choice(): Telegram's parse_mode is case-sensitive, and
        # _get_choice lowercases what it returns. The reporter canonicalises
        # whatever is written here ("html" -> "HTML", "plain"/"none" -> "").
        telegram_parse_mode=env.get("TELEGRAM_PARSE_MODE", "HTML").strip(),
        telegram_trade_block_style=_get_choice(
            env, "TELEGRAM_TRADE_BLOCK_STYLE", "console", ("console", "compact")
        ),
        telegram_include_open_blocks=_get_bool(
            env, "TELEGRAM_INCLUDE_OPEN_BLOCKS", True
        ),
        # ── TapeState WHEN-layer (additive; env overrides) ───────────────
        regime_entry_dwell_min=min(
            max(_get_float(env, "REGIME_ENTRY_DWELL_MIN", 5.0), 0.0), 30.0
        ),
        exhausted_move_pct=min(
            max(_get_float(env, "EXHAUSTED_MOVE_PCT", 100.0), 50.0), 400.0
        ),
        exhausted_move_adx_floor_dte0=min(
            max(_get_float(env, "EXHAUSTED_MOVE_ADX_FLOOR_DTE0", 50.0), 20.0), 80.0
        ),
        exhausted_move_pct_dte1plus=min(
            max(_get_float(env, "EXHAUSTED_MOVE_PCT_DTE1PLUS", 125.0), 50.0), 400.0
        ),
        exhausted_move_adx_floor_dte1plus=min(
            max(_get_float(env, "EXHAUSTED_MOVE_ADX_FLOOR_DTE1PLUS", 45.0), 20.0), 80.0
        ),
        stop_opposite_reconfirm_min=min(
            max(_get_float(env, "STOP_OPPOSITE_RECONFIRM_MIN", 20.0), 0.0), 90.0
        ),
        surprise_impulse_exit_min_hold_min=min(
            max(_get_float(env, "SURPRISE_IMPULSE_EXIT_MIN_HOLD_MIN", 1.0), 0.0), 30.0
        ),
        trend_flip_min_hold_min=min(
            max(_get_float(env, "TREND_FLIP_MIN_HOLD_MIN", 5.0), 0.0), 60.0
        ),
        tape_state_enabled=_get_bool(env, "TAPE_STATE_ENABLED", True),
        tape_state_entry_gate=_get_bool(env, "TAPE_STATE_ENTRY_GATE", True),
        tape_state_exit_gate=_get_bool(env, "TAPE_STATE_EXIT_GATE", True),
        tape_state_size_nudge=_get_bool(env, "TAPE_STATE_SIZE_NUDGE", True),
        tape_state_size_boost=min(
            max(_get_float(env, "TAPE_STATE_SIZE_BOOST", 1.10), 1.0), 1.15
        ),
    )


# ─────────────────────────────────────────────
# RATE LIMITER
# ─────────────────────────────────────────────

class RateLimiter:
    """
    Thread-safe rate limiter for Upstox API calls.
    Enforces per-second, per-minute, and per-30-minute limits per category.
    """

    def __init__(self, limits: dict):
        self._limits = limits
        self._calls: Dict[str, List[float]] = {}
        self._lock = threading.Lock()

    def _get_limit(self, category: str) -> dict:
        return self._limits.get(
            category,
            self._limits.get("default", {"per_second": 5, "per_minute": 60, "per_30min": 600})
        )

    def wait_if_needed(self, category: str) -> float:
        """
        Block until the rate limit allows another call.
        Returns total wait time in seconds.
        """
        cfg = self._get_limit(category)
        total_wait = 0.0

        while True:
            with self._lock:
                now = time.monotonic()
                if category not in self._calls:
                    self._calls[category] = []
                dq = self._calls[category]

                # Purge calls older than 30 minutes
                dq[:] = [t for t in dq if now - t <= 1800]

                in_1s  = [t for t in dq if now - t <= 1.0]
                in_60s = [t for t in dq if now - t <= 60.0]
                in_30m = dq

                sleep_needed = 0.0
                ps = cfg.get("per_second", 5)
                pm = cfg.get("per_minute", 60)
                p30 = cfg.get("per_30min", 600)

                if len(in_1s) >= ps and in_1s:
                    sleep_needed = max(sleep_needed, 1.0 - (now - min(in_1s)) + 0.01)
                if len(in_60s) >= pm and in_60s:
                    sleep_needed = max(sleep_needed, 60.0 - (now - min(in_60s)) + 0.01)
                if len(in_30m) >= p30 and in_30m:
                    sleep_needed = max(sleep_needed, 1800.0 - (now - in_30m[0]) + 0.01)

                if sleep_needed <= 0:
                    dq.append(now)
                    return total_wait

            time.sleep(min(sleep_needed, 5.0))
            total_wait += sleep_needed


# ─────────────────────────────────────────────
# DATABASE SCHEMA
# ─────────────────────────────────────────────

SCHEMA_SQL = """
-- ── Session State ──────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS session_state (
    trading_date                TEXT PRIMARY KEY,
    day_mode                    TEXT DEFAULT 'NORMAL',
    vix_regime                  TEXT DEFAULT 'UNKNOWN',
    day_label                   TEXT,
    or_high                     REAL,
    or_low                      REAL,
    or_width                    REAL,
    or_condition                TEXT,
    or_computed                 INTEGER DEFAULT 0,
    session_initialized         INTEGER DEFAULT 0,
    entry_start                 TEXT,
    entry_end                   TEXT,
    hard_exit_time              TEXT,
    size_multiplier             REAL DEFAULT 1.0,
    wing_width                  INTEGER DEFAULT 150,
    entry_count                 INTEGER DEFAULT 0,
    daily_halted                INTEGER DEFAULT 0,
    consecutive_stops           INTEGER DEFAULT 0,
    last_stop_time              TEXT,
    last_stop_reason            TEXT,
    last_entry_time             TEXT,
    last_stop_signal_combo      TEXT,
    actual_expiry               TEXT,
    actual_dte                  INTEGER,
    opening_iv                  REAL,
    opening_pcr                 REAL,
    opening_straddle_pts        REAL DEFAULT 0,
    current_capital             REAL,
    daily_pnl                   REAL DEFAULT 0.0,
    circuit_breaker_suspected   INTEGER DEFAULT 0,
    vix_spike_detected          INTEGER DEFAULT 0,
    event_announced             INTEGER DEFAULT 0,
    paper_trade_mode            INTEGER DEFAULT 1,
    prev_spot                   REAL,
    prev_vix                    REAL,
    prev_day_vix_close          REAL,
    parkinson_rv_pct            REAL,
    parkinson_rv_computed_date  TEXT,
    vwap_valid                  INTEGER DEFAULT 0,
    expiry_last_checked         TEXT,
    vix_regime_last_checked     TEXT,
    gap_direction               TEXT DEFAULT 'FLAT',
    gap_size_pts                REAL DEFAULT 0,
    gap_fade_opportunity        INTEGER DEFAULT 0,
    first_bar_close             REAL,
    -- PATCH_V14: the anti-churn and once-a-day-clip latches. These five keys
    -- have been written into MarketDataEngine.state since PATCH_V13 and had
    -- no column, so _save_session_state() (which filters to existing columns)
    -- dropped every one of them on the floor. A process that restarted at
    -- 12:00 came back with no memory of where or when it last went flat, so
    -- the ten-minute cooldown, the "tape must have moved" re-entry gate and
    -- the closing-hour clip counter were all disarmed for the rest of the
    -- session. This is not hypothetical: the recorded 2026-09-11 paper book
    -- shows a close at 11:49:23.584 and the next entry at 11:49:23.601 -
    -- seventeen milliseconds later, on the same regime at the same spot.
    last_exit_time              TEXT,
    last_exit_spot              REAL,
    last_exit_reason            TEXT,
    last_exit_priority          INTEGER,
    last_exit_pnl_rs            REAL,
    momentum_entries            INTEGER DEFAULT 0,
    _straddle_open_for_regime   REAL DEFAULT 0,
    _straddle_open_for_summary  REAL DEFAULT 0,
    created_at                  TEXT,
    updated_at                  TEXT
);

-- ── Positions ──────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS positions (
    position_id             TEXT PRIMARY KEY,
    trading_date            TEXT NOT NULL,
    strategy_name           TEXT NOT NULL,
    strategy_type           TEXT NOT NULL,
    selection_reason        TEXT,
    target_expiry           TEXT,
    actual_dte              INTEGER,
    entry_time              TEXT,
    entry_spot              REAL,
    entry_vix               REAL,
    entry_vrp               REAL,
    entry_vrp_smoothed      REAL,
    entry_credit            REAL,
    -- v8: the credit the FILLS booked, written beside the planned credit by
    -- the live close path since v7 - but declared in no schema, so a book
    -- created by Database() alone (a tool, a test, eod_report.py) never had
    -- the column. Same class of gap as v7's trade_exits columns: declared
    -- here, migrated below, and still ensured at engine start so an existing
    -- book is repaired on the next run.
    entry_credit_realised   REAL,
    gross_credit            REAL,
    opening_straddle_at_entry REAL,
    total_slippage          REAL,
    entry_costs_rupees      REAL,
    stop_premium            REAL,
    target_premium          REAL,
    price_stop_pts          INTEGER,
    price_stop_level_call   REAL,
    price_stop_level_put    REAL,
    hard_exit_time          TEXT,
    final_lots              INTEGER,
    max_loss_per_lot        REAL,
    total_max_risk          REAL,
    estimated_margin        REAL,
    status                  TEXT DEFAULT 'OPEN',
    exit_time               TEXT,
    exit_reason             TEXT,
    exit_priority           INTEGER,
    exit_premium            REAL,
    gross_pnl_rupees        REAL,
    exit_costs_rupees       REAL,
    net_pnl_rupees          REAL,
    last_known_premium      REAL,
    -- v8: the mark a forced liquidation would have got, written by
    -- monitor_position() every cycle and read by the trade report. It was
    -- created only by MarketDataEngine._ensure_extra_columns() and (since v7)
    -- ExecutionEngine._ensure_extra_columns(), never by the schema itself, so
    -- which engine happened to be constructed first decided whether the
    -- column existed at all.
    last_liquidation_premium REAL,
    -- Best (lowest) credit liquidation mark for adverse-flip winner harvest.
    peak_credit_liq         REAL,
    profit_lock_activated   INTEGER DEFAULT 0,
    profit_lock_stop_level  REAL,
    paper_trade             INTEGER DEFAULT 1,
    raw_params_json         TEXT,
    vol_regime_at_entry     TEXT,
    price_regime_at_entry   TEXT,
    positioning_at_entry    TEXT,
    confidence_at_entry     TEXT,
    confidence_score_at_entry REAL,
    final_regime_at_entry   TEXT,
    event_day               INTEGER DEFAULT 0,
    event_name              TEXT DEFAULT '',
    defined_risk_only       INTEGER DEFAULT 0,
    is_borderline_sell      INTEGER DEFAULT 0,
    created_at              TEXT,
    updated_at              TEXT
);

CREATE INDEX IF NOT EXISTS idx_positions_date   ON positions(trading_date);
CREATE INDEX IF NOT EXISTS idx_positions_status ON positions(status);

-- ── Position Legs ──────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS position_legs (
    leg_id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    position_id             TEXT NOT NULL,
    strike                  REAL NOT NULL,
    option_type             TEXT NOT NULL,
    action                  TEXT NOT NULL,
    qty                     INTEGER NOT NULL,
    entry_price             REAL,
    exit_price              REAL,
    entry_bid               REAL DEFAULT 0,
    entry_ask               REAL DEFAULT 0,
    entry_delta             REAL DEFAULT 0,
    entry_gamma             REAL DEFAULT 0,
    entry_vega              REAL DEFAULT 0,
    entry_theta             REAL DEFAULT 0,
    entry_iv                REAL DEFAULT 0,
    entry_oi                INTEGER DEFAULT 0,
    exit_delta              REAL,
    broker_order_id_entry   TEXT,
    broker_order_id_exit    TEXT,
    quoted_mid_at_entry     REAL,
    quoted_mid_at_exit      REAL,
    leg_status              TEXT DEFAULT 'OPEN',
    FOREIGN KEY (position_id) REFERENCES positions(position_id)
);

CREATE INDEX IF NOT EXISTS idx_legs_position ON position_legs(position_id);

-- ── Intraday Candles ───────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS intraday_candles (
    candle_id       INTEGER PRIMARY KEY AUTOINCREMENT,
    trading_date    TEXT NOT NULL,
    candle_time     TEXT NOT NULL,
    interval_min    INTEGER DEFAULT 1,
    open            REAL NOT NULL,
    high            REAL NOT NULL,
    low             REAL NOT NULL,
    close           REAL NOT NULL,
    volume          INTEGER DEFAULT 0,
    source          TEXT DEFAULT 'upstox_intraday'
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_candles_unique
    ON intraday_candles(trading_date, candle_time, interval_min);
CREATE INDEX IF NOT EXISTS idx_candles_date
    ON intraday_candles(trading_date);

-- ── Option Chain Snapshot ──────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS option_chain_snapshot (
    snapshot_id             INTEGER PRIMARY KEY AUTOINCREMENT,
    capture_time            TEXT NOT NULL,
    trading_date            TEXT NOT NULL,
    expiry                  TEXT NOT NULL,
    strike                  REAL NOT NULL,
    option_type             TEXT NOT NULL,
    bid                     REAL DEFAULT 0,
    ask                     REAL DEFAULT 0,
    ltp                     REAL DEFAULT 0,
    oi                      INTEGER DEFAULT 0,
    volume                  INTEGER DEFAULT 0,
    iv                      REAL DEFAULT 0,
    delta                   REAL DEFAULT 0,
    gamma                   REAL DEFAULT 0,
    theta                   REAL DEFAULT 0,
    vega                    REAL DEFAULT 0,
    data_timestamp          TEXT,
    cycle_id                INTEGER,
    spot_at_capture         REAL,
    vix_at_capture          REAL,
    vrp_at_capture          REAL,
    vol_regime_at_capture   TEXT,
    price_regime_at_capture TEXT,
    final_regime_at_capture TEXT
);

CREATE INDEX IF NOT EXISTS idx_chain_date
    ON option_chain_snapshot(trading_date);
CREATE INDEX IF NOT EXISTS idx_chain_expiry
    ON option_chain_snapshot(expiry, strike);

-- ── ATM Options Chain (condensed) ─────────────────────────────────────────
CREATE TABLE IF NOT EXISTS options_chain (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp       TEXT NOT NULL,
    date            TEXT NOT NULL,
    time            TEXT NOT NULL,
    expiry_date     TEXT,
    strike          INTEGER,
    ce_ltp          REAL DEFAULT 0,
    ce_iv           REAL DEFAULT 0,
    ce_oi           INTEGER DEFAULT 0,
    ce_volume       INTEGER DEFAULT 0,
    pe_ltp          REAL DEFAULT 0,
    pe_iv           REAL DEFAULT 0,
    pe_oi           INTEGER DEFAULT 0,
    pe_volume       INTEGER DEFAULT 0,
    created_at      TEXT DEFAULT (datetime('now','localtime'))
);

CREATE INDEX IF NOT EXISTS idx_oc_ts     ON options_chain(timestamp);
CREATE INDEX IF NOT EXISTS idx_oc_strike ON options_chain(strike, expiry_date, timestamp);

-- ── Cycle Log ──────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS cycle_log (
    cycle_id            INTEGER PRIMARY KEY AUTOINCREMENT,
    cycle_time          TEXT NOT NULL,
    trading_date        TEXT NOT NULL,
    spot                REAL,
    vix                 REAL,
    vrp_raw             REAL,
    vrp_smoothed        REAL,
    atm_iv_pct          REAL,
    parkinson_rv_pct    REAL,
    adx_15              REAL,
    adx_60              REAL,
    adx_condition       TEXT,
    ema_structure       TEXT,
    hh_hl               TEXT,
    vwap                REAL,
    vwap_dist_pct       REAL,
    pcr                 REAL,
    pcr_change          REAL,
    skew_ratio          REAL,
    skew_otm            REAL,
    or_width            REAL,
    or_condition        TEXT,
    iv_behavior         TEXT,
    iv_change_pct_from_open REAL,
    day_move_used_pct   REAL,
    opening_straddle_pts REAL,
    choppy_detected     INTEGER DEFAULT 0,
    gap_fade_opportunity INTEGER DEFAULT 0,
    vol_regime          TEXT,
    price_regime        TEXT,
    positioning_regime  TEXT,
    confidence_level    TEXT,
    confidence_score    REAL,
    final_regime        TEXT,
    final_regime_notes  TEXT,
    size_multiplier     REAL,
    block_new_entries   INTEGER DEFAULT 0,
    action_taken        TEXT,
    no_trade_reason     TEXT,
    open_positions      INTEGER DEFAULT 0,
    daily_pnl_net       REAL DEFAULT 0,
    vix_regime          TEXT,
    day_mode            TEXT,
    atm_straddle_price  REAL,
    max_pain            REAL,
    chain_stale         INTEGER DEFAULT 0,
    oi_change_pct       REAL,
    resistance_strength REAL,
    support_strength    REAL,
    tape_state          TEXT,
    tape_state_reason   TEXT,
    tape_side           INTEGER,
    tape_dwell_min      REAL,
    tape_allow_entry    INTEGER,
    tape_force_flat     INTEGER,
    raw_json            TEXT
);

CREATE INDEX IF NOT EXISTS idx_cycle_time ON cycle_log(cycle_time);
CREATE INDEX IF NOT EXISTS idx_cycle_date ON cycle_log(trading_date);

-- ── Trade Entries ──────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS trade_entries (
    trade_id                    TEXT PRIMARY KEY,
    position_id                 TEXT NOT NULL,
    strategy_name               TEXT NOT NULL,
    entry_time                  TEXT NOT NULL,
    trading_date                TEXT NOT NULL,
    day_label                   TEXT,
    entry_spot                  REAL,
    entry_vix                   REAL,
    entry_vrp_raw               REAL,
    entry_vrp_smoothed          REAL,
    entry_atm_iv                REAL,
    entry_parkinson_rv          REAL,
    entry_adx_15                REAL,
    entry_vwap                  REAL,
    entry_vwap_dist_pct         REAL,
    entry_pcr                   REAL,
    entry_skew_ratio            REAL,
    or_width                    REAL,
    or_condition                TEXT,
    iv_behavior                 TEXT,
    iv_change_pct_from_open     REAL,
    day_move_used_at_entry      REAL,
    opening_straddle_at_entry   REAL,
    vol_regime_at_entry         TEXT,
    price_regime_at_entry       TEXT,
    positioning_at_entry        TEXT,
    confidence_level_at_entry   TEXT,
    confidence_score_at_entry   REAL,
    final_regime_at_entry       TEXT,
    target_expiry               TEXT,
    actual_dte                  INTEGER,
    legs_json                   TEXT,
    entry_credit                REAL,
    gross_credit                REAL,
    total_slippage              REAL,
    entry_costs_pts             REAL,
    entry_costs_rupees          REAL,
    stop_premium                REAL,
    target_premium              REAL,
    price_stop_pts              INTEGER,
    hard_exit_time              TEXT,
    final_lots                  INTEGER,
    max_loss_per_lot            REAL,
    total_max_risk              REAL,
    capital_at_entry            REAL,
    daily_pnl_at_entry          REAL,
    paper_trade                 INTEGER DEFAULT 1,
    selection_reason            TEXT,
    is_borderline_sell          INTEGER DEFAULT 0,
    event_day                   INTEGER DEFAULT 0,
    event_name                  TEXT DEFAULT '',
    calibration_tier_at_entry   INTEGER DEFAULT 0,
    created_at                  TEXT
);

CREATE INDEX IF NOT EXISTS idx_te_date     ON trade_entries(trading_date);
CREATE INDEX IF NOT EXISTS idx_te_position ON trade_entries(position_id);

-- ── Trade Exits ────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS trade_exits (
    exit_id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    trade_id                TEXT NOT NULL,
    position_id             TEXT NOT NULL,
    strategy_name           TEXT,
    exit_time               TEXT NOT NULL,
    hold_minutes            REAL,
    exit_reason             TEXT,
    exit_priority           INTEGER,
    exit_priority_name      TEXT,
    exit_spot               REAL,
    exit_vix                REAL,
    -- v7: ExecutionEngine.execute_close() has written these two since it was
    -- first drafted, but no schema declared them, so the whole INSERT failed
    -- with "table trade_exits has no column named exit_adx" and was swallowed
    -- as a warning. The exit audit table stayed permanently empty (the
    -- 2026-09-11 paper book: 2 CLOSED positions, 0 trade_exits rows), which
    -- also blanked every query that joins trade_exits.
    exit_adx                REAL,
    exit_vwap_dist          REAL,
    exit_legs_json          TEXT,
    exit_premium            REAL,
    gross_pnl_pts           REAL,
    gross_pnl_rupees        REAL,
    exit_slippage           REAL,
    exit_costs_pts          REAL,
    exit_costs_rupees       REAL,
    total_costs_rupees      REAL,
    net_pnl_pts             REAL,
    net_pnl_rupees          REAL,
    net_pnl_pct             REAL,
    result                  TEXT,
    profit_pct_of_credit    REAL,
    pnl_15min_after_exit    REAL,
    created_at              TEXT
);

CREATE INDEX IF NOT EXISTS idx_tx_date     ON trade_exits(trade_id);
CREATE INDEX IF NOT EXISTS idx_tx_position ON trade_exits(position_id);

-- ── Daily Summary ──────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS daily_summary (
    trading_date            TEXT PRIMARY KEY,
    day_label               TEXT,
    trades_attempted        INTEGER DEFAULT 0,
    trades_executed         INTEGER DEFAULT 0,
    trades_won              INTEGER DEFAULT 0,
    trades_lost             INTEGER DEFAULT 0,
    win_rate_pct            REAL DEFAULT 0,
    gross_pnl_rupees        REAL DEFAULT 0,
    total_costs_rupees      REAL DEFAULT 0,
    net_pnl_rupees          REAL DEFAULT 0,
    net_pnl_pct_capital     REAL DEFAULT 0,
    max_intraday_drawdown   REAL DEFAULT 0,
    max_concurrent_positions INTEGER DEFAULT 0,
    stops_fired             INTEGER DEFAULT 0,
    daily_halt_triggered    INTEGER DEFAULT 0,
    vix_open                REAL,
    vix_close               REAL,
    vix_low                 REAL,
    vix_high                REAL,
    nifty_open              REAL,
    nifty_close             REAL,
    nifty_low               REAL,
    nifty_high              REAL,
    or_width                REAL,
    or_condition            TEXT,
    vrp_mean                REAL,
    vrp_smoothed_mean       REAL,
    dominant_vol_regime     TEXT,
    dominant_price_regime   TEXT,
    dominant_final_regime   TEXT,
    strategies_used_json    TEXT,
    no_trade_reasons_json   TEXT,
    avg_hold_minutes        REAL DEFAULT 0,
    avg_credit_pts          REAL DEFAULT 0,
    avg_vrp_at_entry        REAL DEFAULT 0,
    profit_factor           REAL,
    capital_start           REAL,
    capital_end             REAL,
    capital_change_pct      REAL DEFAULT 0,
    event_day               INTEGER DEFAULT 0,
    event_name              TEXT DEFAULT '',
    opening_spot            REAL,
    closing_spot            REAL,
    day_range_points        REAL DEFAULT 0,
    day_range_pct           REAL DEFAULT 0,
    opening_straddle        REAL DEFAULT 0,
    realized_move           REAL DEFAULT 0,
    straddle_ratio          REAL DEFAULT 0,
    phantom_trades_blocked  INTEGER DEFAULT 0,
    phantom_would_have_won  INTEGER DEFAULT 0,
    regime_accuracy_score   REAL,
    created_at              TEXT
);

-- ── VIX History ────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS vix_history (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp   TEXT NOT NULL,
    date        TEXT NOT NULL,
    time        TEXT NOT NULL,
    weekday     INTEGER,
    vix_value   REAL NOT NULL,
    dte         INTEGER,
    created_at  TEXT DEFAULT (datetime('now','localtime'))
);

CREATE INDEX IF NOT EXISTS idx_vh_ts   ON vix_history(timestamp);
CREATE INDEX IF NOT EXISTS idx_vh_date ON vix_history(date);

-- ── Market Snapshots ───────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS market_snapshots (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp           TEXT NOT NULL,
    date                TEXT NOT NULL,
    time                TEXT NOT NULL,
    spot                REAL,
    vix                 REAL,
    atm_iv              REAL,
    parkinson_rv        REAL,
    vrp_raw             REAL,
    vrp_smoothed        REAL,
    skew_ratio          REAL,
    skew_otm            REAL,
    oi_change_pct       REAL,
    resistance_oi       INTEGER DEFAULT 0,
    support_oi          INTEGER DEFAULT 0,
    total_ce_oi         INTEGER DEFAULT 0,
    total_pe_oi         INTEGER DEFAULT 0,
    pcr                 REAL,
    adx_15              REAL,
    vwap_dist_pct       REAL,
    iv_behavior         TEXT,
    day_move_used_pct   REAL,
    vol_regime          TEXT,
    price_regime        TEXT,
    positioning_regime  TEXT,
    final_regime        TEXT,
    confidence_level    TEXT,
    created_at          TEXT DEFAULT (datetime('now','localtime'))
);

CREATE INDEX IF NOT EXISTS idx_ms_ts   ON market_snapshots(timestamp);
CREATE INDEX IF NOT EXISTS idx_ms_date ON market_snapshots(date);

-- ── Regime Decisions ───────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS regime_decisions (
    id                      INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp               TEXT NOT NULL,
    date                    TEXT NOT NULL,
    time                    TEXT NOT NULL,
    weekday                 INTEGER,
    dte                     INTEGER,
    day_type                TEXT,
    event_day               INTEGER DEFAULT 0,
    event_name              TEXT DEFAULT '',
    defined_risk_only       INTEGER DEFAULT 0,
    vol_regime              TEXT,
    price_regime            TEXT,
    positioning_regime      TEXT,
    final_regime            TEXT,
    confidence_level        TEXT,
    confidence_score        REAL,
    size_multiplier         REAL,
    block_new_entries       INTEGER DEFAULT 0,
    vix_level               REAL,
    vrp_raw                 REAL,
    vrp_smoothed            REAL,
    atm_iv_pct              REAL,
    parkinson_rv_pct        REAL,
    adx_15                  REAL,
    adx_60                  REAL,
    ema_structure           TEXT,
    pcr                     REAL,
    skew_ratio              REAL,
    oi_change_pct           REAL,
    oi_wall_strength        REAL,
    max_pain_distance       REAL,
    day_move_used_pct       REAL,
    opening_straddle_pts    REAL,
    gap_fade_opportunity    INTEGER DEFAULT 0,
    borderline_sell         INTEGER DEFAULT 0,
    notes                   TEXT,
    is_calibrated           INTEGER DEFAULT 0,
    calibration_tier        INTEGER DEFAULT 0,
    created_at              TEXT DEFAULT (datetime('now','localtime'))
);

CREATE INDEX IF NOT EXISTS idx_rd_ts   ON regime_decisions(timestamp);
CREATE INDEX IF NOT EXISTS idx_rd_date ON regime_decisions(date);

-- ── Calibration State ──────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS calibration_state (
    id                          INTEGER PRIMARY KEY AUTOINCREMENT,
    calibrated_at               TEXT NOT NULL,
    n_trading_days              INTEGER DEFAULT 0,
    n_tuesday_expiries          INTEGER DEFAULT 0,
    calibration_tier            INTEGER DEFAULT 0,
    is_valid                    INTEGER DEFAULT 0,
    notes                       TEXT,
    -- VIX percentiles
    vix_p25                     REAL,
    vix_p50                     REAL,
    vix_p75                     REAL,
    vix_p90                     REAL,
    -- VRP thresholds
    vrp_sell_threshold          REAL DEFAULT 2.5,
    vrp_fair_threshold          REAL DEFAULT 1.5,
    -- Day size multipliers
    day_size_monday             REAL DEFAULT 0.55,
    day_size_tuesday            REAL DEFAULT 0.80,
    day_size_wednesday          REAL DEFAULT 0.70,
    day_size_thursday           REAL DEFAULT 0.70,
    day_size_friday             REAL DEFAULT 0.60,
    -- OI thresholds
    oi_buildup_threshold        REAL DEFAULT 0.08,
    oi_unwind_threshold         REAL DEFAULT -0.08,
    oi_wall_strong_cal          REAL DEFAULT 2.5,
    oi_wall_moderate_cal        REAL DEFAULT 1.7,
    -- PCR thresholds
    pcr_bullish_threshold       REAL DEFAULT 0.72,
    pcr_bearish_threshold       REAL DEFAULT 1.28,
    -- Skew thresholds
    skew_bearish_threshold      REAL DEFAULT 3.0,
    skew_bullish_threshold      REAL DEFAULT 0.95,
    -- Straddle ratio
    straddle_ratio_sell         REAL DEFAULT 1.10,
    -- Signal weights
    signal_weight_vrp           REAL DEFAULT 1.0,
    signal_weight_price         REAL DEFAULT 1.0,
    signal_weight_positioning   REAL DEFAULT 1.0,
    signal_weight_iv_behavior   REAL DEFAULT 1.0,
    signal_weight_or_condition  REAL DEFAULT 1.0,
    -- Performance metrics
    phantom_false_negative_rate REAL,
    exit_quality_score          REAL,
    regime_accuracy_score       REAL,
    -- Ranges
    tuesday_avg_range           REAL DEFAULT 150,
    monday_avg_range            REAL DEFAULT 150,
    wednesday_avg_range         REAL DEFAULT 150,
    thursday_avg_range          REAL DEFAULT 150,
    friday_avg_range            REAL DEFAULT 150,
    created_at                  TEXT DEFAULT (datetime('now','localtime'))
);

-- ── Strategy Decisions ─────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS strategy_decisions (
    decision_id     INTEGER PRIMARY KEY AUTOINCREMENT,
    decision_time   TEXT NOT NULL,
    trading_date    TEXT NOT NULL,
    action          TEXT NOT NULL,
    strategy_name   TEXT,
    reason          TEXT,
    params_json     TEXT,
    signals_json    TEXT
);

CREATE INDEX IF NOT EXISTS idx_sd_time ON strategy_decisions(decision_time);
CREATE INDEX IF NOT EXISTS idx_sd_date ON strategy_decisions(trading_date);

-- ── Phantom Trades ─────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS phantom_trades (
    phantom_id              INTEGER PRIMARY KEY AUTOINCREMENT,
    trading_date            TEXT NOT NULL,
    block_time              TEXT NOT NULL,
    block_reason            TEXT,
    strategy_would_be       TEXT,
    strikes_json            TEXT,
    credit_would_be         REAL,
    vrp_at_block            REAL,
    vrp_smoothed_at_block   REAL,
    or_condition            TEXT,
    adx_at_block            REAL,
    positioning_at_block    TEXT,
    dte_at_block            INTEGER,
    simulated_pnl_final     REAL,
    simulated_result        TEXT,
    would_have_been_profitable INTEGER DEFAULT 0,
    created_at              TEXT DEFAULT (datetime('now','localtime'))
);

CREATE INDEX IF NOT EXISTS idx_pt_date ON phantom_trades(trading_date);

-- ── Regime Accuracy Scores ─────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS regime_accuracy_scores (
    score_id                    INTEGER PRIMARY KEY AUTOINCREMENT,
    trading_date                TEXT NOT NULL,
    regime_decision_id          INTEGER,
    vol_regime_classified       TEXT,
    price_regime_classified     TEXT,
    positioning_classified      TEXT,
    final_regime_classified     TEXT,
    was_vol_correct             INTEGER,
    was_price_correct           INTEGER,
    was_positioning_correct     INTEGER,
    was_final_correct           INTEGER,
    nifty_move_2hr_pts          REAL,
    straddle_move_2hr_pts       REAL,
    score_value                 REAL,
    created_at                  TEXT DEFAULT (datetime('now','localtime'))
);

CREATE INDEX IF NOT EXISTS idx_ras_date ON regime_accuracy_scores(trading_date);

-- ── Exit Quality Log ───────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS exit_quality_log (
    quality_id              INTEGER PRIMARY KEY AUTOINCREMENT,
    position_id             TEXT NOT NULL,
    trading_date            TEXT NOT NULL,
    exit_priority_fired     INTEGER,
    exit_time               TEXT,
    exit_pnl_rupees         REAL,
    pnl_15min_after_exit    REAL,
    pnl_30min_after_exit    REAL,
    pnl_at_hard_exit        REAL,
    was_exit_premature      INTEGER DEFAULT 0,
    was_exit_late           INTEGER DEFAULT 0,
    optimal_exit_pnl        REAL,
    created_at              TEXT DEFAULT (datetime('now','localtime'))
);

CREATE INDEX IF NOT EXISTS idx_eql_date ON exit_quality_log(trading_date);

-- ── API Call Log ───────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS api_call_log (
    call_id             INTEGER PRIMARY KEY AUTOINCREMENT,
    call_time           TEXT NOT NULL,
    category            TEXT,
    endpoint            TEXT,
    method              TEXT,
    status_code         INTEGER,
    response_time_ms    REAL,
    rate_limited        INTEGER DEFAULT 0,
    error_message       TEXT
);

CREATE INDEX IF NOT EXISTS idx_acl_time ON api_call_log(call_time);

-- ── Audit Log ──────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS audit_log (
    log_id          INTEGER PRIMARY KEY AUTOINCREMENT,
    log_time        TEXT NOT NULL,
    level           TEXT NOT NULL,
    logger_name     TEXT,
    message         TEXT,
    context_json    TEXT
);

CREATE INDEX IF NOT EXISTS idx_al_time  ON audit_log(log_time);
CREATE INDEX IF NOT EXISTS idx_al_level ON audit_log(level);

-- ── Expiry Results ─────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS expiry_results (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    expiry_date         TEXT NOT NULL UNIQUE,
    opening_spot        REAL,
    closing_spot        REAL,
    max_pain_at_open    INTEGER,
    final_settlement    REAL,
    day_range_points    REAL,
    opening_straddle    REAL,
    realized_move       REAL,
    vix_open            REAL,
    regime_at_open      TEXT,
    created_at          TEXT DEFAULT (datetime('now','localtime'))
);

-- ── v6: durable risk halt ───────────────────────────────────────────────────
-- The daily loss breaker used to live only in process memory, so restarting
-- the engine on a halted day quietly re-armed it. This row is the day's
-- verdict; clearing it is an operator action, not a restart side effect.
CREATE TABLE IF NOT EXISTS risk_halt (
    trading_date            TEXT PRIMARY KEY,
    halted                  INTEGER NOT NULL DEFAULT 1,
    reason                  TEXT,
    total_pnl_rupees        REAL,
    loss_pct                REAL,
    action_taken            TEXT,
    created_at              TEXT DEFAULT (datetime('now','localtime')),
    updated_at              TEXT
);

-- ── v6: order dispatch ledger (write-ahead intent) ─────────────────────────
-- The API has no client order id on /order/place, so a POST that times out
-- cannot be told apart from one that never arrived. The tag is generated and
-- written BEFORE the request goes out; the response is written after. That
-- turns "did my order reach the exchange?" into a query instead of a guess.
CREATE TABLE IF NOT EXISTS order_dispatch (
    id                      INTEGER PRIMARY KEY AUTOINCREMENT,
    tag                     TEXT NOT NULL UNIQUE,
    position_id             TEXT,
    leg_idx                 INTEGER,
    phase                   TEXT,
    action                  TEXT,
    transaction_type        TEXT,
    instrument_token        TEXT,
    quantity                INTEGER,
    limit_price             REAL,
    order_id                TEXT,
    state                   TEXT NOT NULL,
    attempts                INTEGER NOT NULL DEFAULT 1,
    error                   TEXT,
    created_at              TEXT DEFAULT (datetime('now','localtime')),
    updated_at              TEXT
);

CREATE INDEX IF NOT EXISTS idx_od_position ON order_dispatch(position_id);
CREATE INDEX IF NOT EXISTS idx_od_state    ON order_dispatch(state, created_at);
"""

# ─────────────────────────────────────────────
# DATABASE MIGRATIONS
# ─────────────────────────────────────────────

MIGRATION_SQL: List[str] = [
    # Add new columns to existing tables if upgrading from old engine
    "ALTER TABLE cycle_log ADD COLUMN vrp_raw REAL",
    "ALTER TABLE cycle_log ADD COLUMN vrp_smoothed REAL",
    "ALTER TABLE cycle_log ADD COLUMN vol_regime TEXT",
    "ALTER TABLE cycle_log ADD COLUMN price_regime TEXT",
    "ALTER TABLE cycle_log ADD COLUMN positioning_regime TEXT",
    "ALTER TABLE cycle_log ADD COLUMN confidence_level TEXT",
    "ALTER TABLE cycle_log ADD COLUMN confidence_score REAL",
    "ALTER TABLE cycle_log ADD COLUMN block_new_entries INTEGER DEFAULT 0",
    "ALTER TABLE cycle_log ADD COLUMN iv_change_pct_from_open REAL",
    "ALTER TABLE cycle_log ADD COLUMN day_move_used_pct REAL",
    "ALTER TABLE cycle_log ADD COLUMN opening_straddle_pts REAL",
    "ALTER TABLE cycle_log ADD COLUMN choppy_detected INTEGER DEFAULT 0",
    "ALTER TABLE cycle_log ADD COLUMN gap_fade_opportunity INTEGER DEFAULT 0",
    "ALTER TABLE cycle_log ADD COLUMN hh_hl TEXT",
    "ALTER TABLE cycle_log ADD COLUMN resistance_strength REAL",
    "ALTER TABLE cycle_log ADD COLUMN support_strength REAL",
    "ALTER TABLE cycle_log ADD COLUMN final_regime_notes TEXT",
    "ALTER TABLE positions ADD COLUMN vol_regime_at_entry TEXT",
    "ALTER TABLE positions ADD COLUMN price_regime_at_entry TEXT",
    "ALTER TABLE positions ADD COLUMN positioning_at_entry TEXT",
    "ALTER TABLE positions ADD COLUMN confidence_score_at_entry REAL",
    "ALTER TABLE positions ADD COLUMN entry_vrp_smoothed REAL",
    "ALTER TABLE positions ADD COLUMN opening_straddle_at_entry REAL",
    "ALTER TABLE positions ADD COLUMN profit_lock_activated INTEGER DEFAULT 0",
    "ALTER TABLE positions ADD COLUMN profit_lock_stop_level REAL",
    "ALTER TABLE positions ADD COLUMN exit_priority INTEGER",
    "ALTER TABLE positions ADD COLUMN price_stop_level_call REAL",
    "ALTER TABLE positions ADD COLUMN price_stop_level_put REAL",
    "ALTER TABLE positions ADD COLUMN is_borderline_sell INTEGER DEFAULT 0",
    # v8: the two positions columns the engines have been writing since v7
    # (and, for the liquidation mark, before it) that no schema declared.
    "ALTER TABLE positions ADD COLUMN entry_credit_realised REAL",
    "ALTER TABLE positions ADD COLUMN last_liquidation_premium REAL",
    "ALTER TABLE positions ADD COLUMN peak_credit_liq REAL",
    "ALTER TABLE trade_entries ADD COLUMN vol_regime_at_entry TEXT",
    "ALTER TABLE trade_entries ADD COLUMN price_regime_at_entry TEXT",
    "ALTER TABLE trade_entries ADD COLUMN positioning_at_entry TEXT",
    "ALTER TABLE trade_entries ADD COLUMN confidence_level_at_entry TEXT",
    "ALTER TABLE trade_entries ADD COLUMN confidence_score_at_entry REAL",
    "ALTER TABLE trade_entries ADD COLUMN entry_vrp_raw REAL",
    "ALTER TABLE trade_entries ADD COLUMN entry_vrp_smoothed REAL",
    "ALTER TABLE trade_entries ADD COLUMN day_move_used_at_entry REAL",
    "ALTER TABLE trade_entries ADD COLUMN opening_straddle_at_entry REAL",
    "ALTER TABLE trade_entries ADD COLUMN iv_change_pct_from_open REAL",
    "ALTER TABLE trade_entries ADD COLUMN is_borderline_sell INTEGER DEFAULT 0",
    "ALTER TABLE trade_entries ADD COLUMN calibration_tier_at_entry INTEGER DEFAULT 0",
    "ALTER TABLE trade_exits ADD COLUMN exit_priority INTEGER",
    "ALTER TABLE trade_exits ADD COLUMN exit_priority_name TEXT",
    "ALTER TABLE trade_exits ADD COLUMN pnl_15min_after_exit REAL",
    # v7: the two columns execute_close() has always written but no schema
    # ever declared - their absence made every trade_exits INSERT fail.
    "ALTER TABLE trade_exits ADD COLUMN exit_adx REAL",
    "ALTER TABLE trade_exits ADD COLUMN exit_vwap_dist REAL",
    "ALTER TABLE session_state ADD COLUMN opening_straddle_pts REAL DEFAULT 0",
    "ALTER TABLE session_state ADD COLUMN prev_day_vix_close REAL",
    "ALTER TABLE session_state ADD COLUMN gap_direction TEXT DEFAULT 'FLAT'",
    "ALTER TABLE session_state ADD COLUMN gap_size_pts REAL DEFAULT 0",
    "ALTER TABLE session_state ADD COLUMN gap_fade_opportunity INTEGER DEFAULT 0",
    "ALTER TABLE session_state ADD COLUMN first_bar_close REAL",
    "ALTER TABLE session_state ADD COLUMN last_stop_signal_combo TEXT",
    # PATCH_V14: see the session_state CREATE above - written since v13,
    # never declared, silently dropped on every save and lost on restart.
    "ALTER TABLE session_state ADD COLUMN last_exit_time TEXT",
    "ALTER TABLE session_state ADD COLUMN last_exit_spot REAL",
    "ALTER TABLE session_state ADD COLUMN last_exit_reason TEXT",
    "ALTER TABLE session_state ADD COLUMN last_exit_priority INTEGER",
    "ALTER TABLE session_state ADD COLUMN last_exit_pnl_rs REAL",
    "ALTER TABLE session_state ADD COLUMN momentum_entries INTEGER DEFAULT 0",
    "ALTER TABLE daily_summary ADD COLUMN dominant_vol_regime TEXT",
    "ALTER TABLE daily_summary ADD COLUMN dominant_price_regime TEXT",
    "ALTER TABLE daily_summary ADD COLUMN dominant_final_regime TEXT",
    "ALTER TABLE daily_summary ADD COLUMN vrp_smoothed_mean REAL",
    "ALTER TABLE daily_summary ADD COLUMN phantom_trades_blocked INTEGER DEFAULT 0",
    "ALTER TABLE daily_summary ADD COLUMN phantom_would_have_won INTEGER DEFAULT 0",
    "ALTER TABLE daily_summary ADD COLUMN regime_accuracy_score REAL",
    "ALTER TABLE calibration_state ADD COLUMN signal_weight_vrp REAL DEFAULT 1.0",
    "ALTER TABLE calibration_state ADD COLUMN signal_weight_price REAL DEFAULT 1.0",
    "ALTER TABLE calibration_state ADD COLUMN signal_weight_positioning REAL DEFAULT 1.0",
    "ALTER TABLE calibration_state ADD COLUMN signal_weight_iv_behavior REAL DEFAULT 1.0",
    "ALTER TABLE calibration_state ADD COLUMN signal_weight_or_condition REAL DEFAULT 1.0",
    "ALTER TABLE calibration_state ADD COLUMN phantom_false_negative_rate REAL",
    "ALTER TABLE calibration_state ADD COLUMN exit_quality_score REAL",
    "ALTER TABLE calibration_state ADD COLUMN regime_accuracy_score REAL",
    "ALTER TABLE calibration_state ADD COLUMN pcr_bullish_threshold REAL DEFAULT 0.72",
    "ALTER TABLE calibration_state ADD COLUMN pcr_bearish_threshold REAL DEFAULT 1.28",
    "ALTER TABLE calibration_state ADD COLUMN regime_persistence_cycles REAL DEFAULT 2.0",
    "ALTER TABLE calibration_state ADD COLUMN regime_entry_dwell_min REAL DEFAULT 3.0",
    "ALTER TABLE calibration_state ADD COLUMN day_move_used_block_pct REAL DEFAULT 125.0",
    "ALTER TABLE calibration_state ADD COLUMN fade_clear_adx REAL DEFAULT 25.0",
    "ALTER TABLE calibration_state ADD COLUMN two_way_trend_release_adx REAL DEFAULT 22.0",
    "ALTER TABLE calibration_state ADD COLUMN wide_or_trend_adx_floor REAL DEFAULT 25.0",
    "ALTER TABLE calibration_state ADD COLUMN spent_chase_loc_cap REAL DEFAULT 0.85",
    "ALTER TABLE calibration_state ADD COLUMN momentum_min_confirm_adx REAL DEFAULT 22.0",
    "ALTER TABLE calibration_state ADD COLUMN life_weighted_expectancy REAL",
    "ALTER TABLE market_snapshots ADD COLUMN vrp_raw REAL",
    "ALTER TABLE market_snapshots ADD COLUMN vrp_smoothed REAL",
    "ALTER TABLE market_snapshots ADD COLUMN vol_regime TEXT",
    "ALTER TABLE market_snapshots ADD COLUMN price_regime TEXT",
    "ALTER TABLE market_snapshots ADD COLUMN positioning_regime TEXT",
    "ALTER TABLE market_snapshots ADD COLUMN final_regime TEXT",
    "ALTER TABLE market_snapshots ADD COLUMN confidence_level TEXT",
    "ALTER TABLE market_snapshots ADD COLUMN iv_behavior TEXT",
    "ALTER TABLE market_snapshots ADD COLUMN day_move_used_pct REAL",
    "ALTER TABLE market_snapshots ADD COLUMN skew_otm REAL",
    "ALTER TABLE cycle_log ADD COLUMN tape_state TEXT",
    "ALTER TABLE cycle_log ADD COLUMN tape_state_reason TEXT",
    "ALTER TABLE cycle_log ADD COLUMN tape_side INTEGER",
    "ALTER TABLE cycle_log ADD COLUMN tape_dwell_min REAL",
    "ALTER TABLE cycle_log ADD COLUMN tape_allow_entry INTEGER",
    "ALTER TABLE cycle_log ADD COLUMN tape_force_flat INTEGER",
]


# ─────────────────────────────────────────────
# DATABASE CLASS
# ─────────────────────────────────────────────

def stray_live_siblings(db_path: Path) -> List[Path]:
    """Duplicate copies sitting beside the live database trio.

    Windows and Drive name those ``nifty_algo_v3 (1).db-wal`` or
    ``Copy of nifty_algo_v3.db``. Quarantine files and the writer lock
    are not duplicates.
    """
    parent = db_path.parent
    if not parent.is_dir():
        return []
    stem = re.escape(db_path.stem)
    name = re.escape(db_path.name)
    pattern = re.compile(
        rf"^(?:{stem} \(\d+\)\.db(?:-wal|-shm)?|{name} \(\d+\)|Copy of {name})$",
        re.IGNORECASE,
    )
    return sorted(p for p in parent.iterdir() if pattern.match(p.name))


def is_live_primary_path(path) -> bool:
    """True for the engine's live nifty_algo_v3.db (not a per-day shard)."""
    p = Path(path)
    if p.name == DEFAULT_DB_PATH.name:
        return True
    try:
        return p.resolve() == Path(DEFAULT_DB_PATH).resolve()
    except OSError:
        return False


def live_writer_lock_held(db_path) -> bool:
    """True when main.py currently owns the application writer lock.

    The ``.writer.lock`` file is left on disk after a clean exit, so
    existence is not ownership. Try a non-blocking exclusive lock.
    """
    lock = Path(str(db_path) + ".writer.lock")
    if not lock.exists():
        return False
    fh = None
    try:
        fh = open(lock, "a+b")
        fh.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        return False
    except OSError:
        return True
    finally:
        if fh is not None:
            try:
                fh.close()
            except OSError:
                pass


def sqlite_readonly_uri(path) -> str:
    return f"file:{Path(path).resolve().as_posix()}?mode=ro"


WAL_SIZE_LIMIT_BYTES = 64 * 1024 * 1024


def protect_sqlite_connection(con: sqlite3.Connection) -> sqlite3.Connection:
    """Disable close-checkpoint and autocheckpoint on this connection.

    A default sqlite3 close of the last connection checkpoints the WAL
    into the main file (historically TRUNCATE). A kill in that window
    left nifty_algo_v3.db malformed with an empty WAL. Refuses to return
    an unprotected connection.
    """
    try:
        con.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, True)
    except (AttributeError, sqlite3.Error) as exc:
        try:
            con.close()
        except Exception:
            pass
        raise sqlite3.DatabaseError(
            "Cannot disable SQLite checkpoint-on-close. Refusing this "
            "connection because close() would rewrite the main file."
        ) from exc
    try:
        con.execute("PRAGMA wal_autocheckpoint=0")
    except sqlite3.Error:
        pass
    return con


def open_sqlite_readonly(
    path, *, timeout: float = 60.0
) -> sqlite3.Connection:
    """Read-only open that cannot checkpoint or autocheckpoint the source."""
    con = sqlite3.connect(
        sqlite_readonly_uri(path), uri=True, timeout=timeout
    )
    protect_sqlite_connection(con)
    con.execute("PRAGMA query_only=ON")
    con.execute("PRAGMA busy_timeout=60000")
    con.row_factory = sqlite3.Row
    return con


class Database:
    """
    Thread-safe SQLite database wrapper.
    Uses WAL mode for concurrent read/write.
    Auto-initialises schema and runs migrations on startup.

    Durability: synchronous=FULL. The WAL file is the crash-recovery log.
    Never checkpoint-truncate the live primary: a kill during TRUNCATE
    left nifty_algo_v3.db with a malformed btree and no WAL to replay
    (see restore_primary_db.py). Close does not checkpoint
    (SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE). Next open applies leftover WAL.
    One process holds the writer lock for this path.
    """

    def __init__(self, db_path: Path, *, skip_integrity_check: bool = False):
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._lock_fh = None
        strays = stray_live_siblings(self.db_path)
        if strays:
            names = ", ".join(p.name for p in strays)
            raise sqlite3.DatabaseError(
                f"Duplicate database file(s) beside {self.db_path.name}: {names}. "
                f"Move them out of {self.db_path.parent} before starting."
            )
        _wal = Path(str(self.db_path) + "-wal")
        try:
            _wal_mb = _wal.stat().st_size / (1024 * 1024)
        except OSError:
            _wal_mb = 0.0
        if _wal_mb > 512:
            # First read replays the whole WAL with no other output — make
            # the wait visible instead of a silent "stuck at main.py".
            print(
                f"[DB] {_wal.name} is {_wal_mb:,.0f} MB — SQLite must replay it "
                f"before startup continues (can take many minutes on a cold "
                f"cache). After the session, core.compact_live_wal() shrinks it.",
                flush=True,
            )
        self._acquire_writer_lock()
        self._conn = None
        try:
            self._conn = sqlite3.connect(
                str(self.db_path),
                check_same_thread=False,
                timeout=60,
            )
            protect_sqlite_connection(self._conn)
            # Probe on THIS connection (before schema/migrations). A separate
            # probe connection replayed the whole WAL, closed, dropped the
            # wal-index, and the writer replayed it again (2× cold start).
            if not skip_integrity_check:
                self._assert_file_healthy(self.db_path, con=self._conn)
            self._conn.row_factory = sqlite3.Row
            self._conn.execute("PRAGMA journal_mode=WAL;")
            # Re-assert after journal_mode; WAL open must not autocheckpoint.
            self._conn.execute("PRAGMA wal_autocheckpoint=0;")
            # When checkpoint() rewinds a fully-copied WAL, shrink the file
            # to this size (never touches un-copied frames).
            self._conn.execute(f"PRAGMA journal_size_limit={WAL_SIZE_LIMIT_BYTES};")
            # FULL: every commit reaches the disk before returning.
            self._conn.execute("PRAGMA synchronous=FULL;")
            # Keep the session in the WAL. Default autocheckpoint=1000 copies
            # into the main btree during live writes — the same window a
            # manual cancel used to tear. Next open applies the WAL.
            # Close does not checkpoint (NO_CKPT_ON_CLOSE, set above).
            self._conn.execute("PRAGMA foreign_keys=ON;")
            self._conn.execute("PRAGMA busy_timeout=60000;")
            self._conn.execute("PRAGMA cache_size=-64000;")  # 64MB cache
            self._conn.execute("PRAGMA temp_store=MEMORY;")
            self._init_schema()
            self._run_migrations()
        except Exception:
            conn = self._conn
            self._conn = None
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
            self._release_writer_lock()
            raise

    @staticmethod
    def _assert_file_healthy(
        path: Path, con: Optional[sqlite3.Connection] = None
    ) -> None:
        """Refuse to open a primary whose chain table cannot be read.

        A full ``PRAGMA quick_check`` plus ``COUNT(*)`` walks the whole
        multi-GB file and the leftover WAL (several minutes, no banner).
        Startup only probes schema plus the latest chain row. Set
        DB_STARTUP_FULL_CHECK=true to restore the full scan. A broken
        file still fails this probe; rebuild with restore_primary_db.py.
        """
        try:
            if path.stat().st_size < 4096:
                return  # brand-new / empty file — schema init will populate
        except OSError:
            return
        full = os.environ.get("DB_STARTUP_FULL_CHECK", "").strip().lower() in (
            "1", "true", "yes", "on",
        )
        own = con is None
        try:
            if own:
                con = open_sqlite_readonly(path, timeout=30)
            try:
                has_chain = con.execute(
                    "SELECT 1 FROM sqlite_master "
                    "WHERE type='table' AND name='option_chain_snapshot' "
                    "LIMIT 1"
                ).fetchone()
                if not has_chain:
                    return  # schema not initialised yet
                if full:
                    q = con.execute("PRAGMA quick_check").fetchone()
                    if q and str(q[0]) != "ok":
                        raise sqlite3.DatabaseError(
                            f"quick_check failed: {q[0]}"
                        )
                    con.execute(
                        "SELECT COUNT(*) FROM option_chain_snapshot"
                    ).fetchone()
                else:
                    # Latest rowid page only — catches an unreadable tail
                    # without scanning every chain row.
                    con.execute(
                        "SELECT snapshot_id FROM option_chain_snapshot "
                        "ORDER BY snapshot_id DESC LIMIT 1"
                    ).fetchone()
            except sqlite3.Error as exc:
                raise sqlite3.DatabaseError(
                    f"Database {path} is unreadable/corrupt ({exc}). "
                    f"Quarantine it and rebuild with: "
                    f"python restore_primary_db.py"
                ) from exc
            finally:
                if own:
                    con.close()
        except sqlite3.DatabaseError:
            raise
        except sqlite3.Error as exc:
            raise sqlite3.DatabaseError(
                f"Database {path} cannot be opened ({exc}). "
                f"Rebuild with: python restore_primary_db.py"
            ) from exc

    # ── Schema & Migrations ───────────────────────────────────────────────

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.executescript(SCHEMA_SQL)
            self._conn.commit()

    def _run_migrations(self) -> None:
        """Run ALTER TABLE migrations safely, skipping already-applied ones."""
        with self._lock:
            existing_tables = {
                row[0] for row in
                self._conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            for sql in MIGRATION_SQL:
                try:
                    # Parse table name and column name from ALTER TABLE statement
                    parts = sql.upper().split()
                    if len(parts) < 6:
                        continue
                    table_name = sql.split("ALTER TABLE")[1].split("ADD COLUMN")[0].strip()
                    col_name = sql.split("ADD COLUMN")[1].strip().split()[0]
                    if table_name not in existing_tables:
                        continue
                    existing_cols = {
                        row[1] for row in
                        self._conn.execute(
                            f"PRAGMA table_info({table_name})"
                        ).fetchall()
                    }
                    if col_name not in existing_cols:
                        self._conn.execute(sql)
                except Exception:
                    pass
            self._conn.commit()

    # ── Core Query Methods ────────────────────────────────────────────────

    def _commit_unless_batched(self) -> None:
        """Commit unless this connection is the replay scratch book.

        Live ``Database`` never sets ``_batch_writes``. The scratch book
        does, and the replay loop commits once per cycle so a statement
        still becomes visible to the next cycle's reads. Same-connection
        reads inside the cycle see the uncommitted rows either way.
        """
        if getattr(self, "_batch_writes", False):
            return
        self._conn.commit()

    def flush_writes(self) -> None:
        """Commit a replay batch. No effect on durability settings."""
        with self._lock:
            conn = getattr(self, "_conn", None)
            if conn is not None:
                conn.commit()

    def execute(self, sql: str, params: tuple = ()) -> sqlite3.Cursor:
        """Execute a single SQL statement with commit."""
        with self._lock:
            cur = self._conn.execute(sql, params)
            self._commit_unless_batched()
            return cur

    def executemany(self, sql: str, param_list: list) -> sqlite3.Cursor:
        """Execute a batch SQL statement with commit."""
        with self._lock:
            cur = self._conn.executemany(sql, param_list)
            self._commit_unless_batched()
            return cur

    def query(self, sql: str, params: tuple = ()) -> List[dict]:
        """Return all rows as list of dicts."""
        with self._lock:
            cur = self._conn.execute(sql, params)
            return [dict(row) for row in cur.fetchall()]

    def query_one(self, sql: str, params: tuple = ()) -> Optional[dict]:
        """Return first row as dict, or None."""
        with self._lock:
            cur = self._conn.execute(sql, params)
            row = cur.fetchone()
            return dict(row) if row else None

    def insert(self, table: str, data: dict) -> int:
        """Insert a row and return the new rowid."""
        if not data:
            return 0
        cols = ", ".join(data.keys())
        placeholders = ", ".join("?" for _ in data)
        sql = f"INSERT INTO {table} ({cols}) VALUES ({placeholders})"
        with self._lock:
            cur = self._conn.execute(sql, tuple(data.values()))
            self._commit_unless_batched()
            return cur.lastrowid

    def update(self, table: str, data: dict, where: dict) -> int:
        """Update rows matching where clause. Returns number of rows affected."""
        if not data or not where:
            return 0
        set_clause   = ", ".join(f"{k}=?" for k in data)
        where_clause = " AND ".join(f"{k}=?" for k in where)
        sql = f"UPDATE {table} SET {set_clause} WHERE {where_clause}"
        params = tuple(data.values()) + tuple(where.values())
        with self._lock:
            cur = self._conn.execute(sql, params)
            self._commit_unless_batched()
            return cur.rowcount

    def upsert(self, table: str, key: dict, data: dict) -> int:
        """Insert or update a row identified by key."""
        where_clause = " AND ".join(f"{k}=?" for k in key)
        existing = self.query_one(
            f"SELECT 1 FROM {table} WHERE {where_clause}",
            tuple(key.values())
        )
        if existing:
            return self.update(table, data, key)
        return self.insert(table, {**key, **data})

    # ── Schema Helpers ────────────────────────────────────────────────────

    def table_exists(self, name: str) -> bool:
        row = self.query_one(
            "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
            (name,)
        )
        return row is not None

    def column_exists(self, table: str, column: str) -> bool:
        cols = self.query(f"PRAGMA table_info({table})")
        return any(c["name"] == column for c in cols)

    def ensure_column(self, table: str, column: str, coltype: str) -> None:
        """Add column to table if it does not already exist."""
        if self.table_exists(table) and not self.column_exists(table, column):
            try:
                self.execute(f"ALTER TABLE {table} ADD COLUMN {column} {coltype}")
            except Exception:
                pass

    def get_connection(self) -> sqlite3.Connection:
        """Return raw connection for pandas read_sql_query."""
        return self._conn

    # ── Logging Helpers ───────────────────────────────────────────────────

    def log_audit(
        self, level: str, logger_name: str,
        message: str, context: Optional[dict] = None
    ) -> None:
        """Write to audit_log table. Never raises."""
        try:
            self.insert("audit_log", {
                "log_time":     now_ist().isoformat(),
                "level":        level,
                "logger_name":  logger_name,
                "message":      message[:2000],
                "context_json": json.dumps(context, default=str) if context else None,
            })
        except Exception:
            pass

    def log_api_call(
        self, category: str, endpoint: str, method: str,
        status_code: Optional[int], response_time_ms: float,
        rate_limited: bool = False,
        error_message: Optional[str] = None
    ) -> None:
        """Write to api_call_log table. Never raises."""
        try:
            self.insert("api_call_log", {
                "call_time":        now_ist().isoformat(),
                "category":         category,
                "endpoint":         endpoint,
                "method":           method,
                "status_code":      status_code,
                "response_time_ms": response_time_ms,
                "rate_limited":     1 if rate_limited else 0,
                "error_message":    error_message,
            })
        except Exception:
            pass

    # ── Calibration Helpers ───────────────────────────────────────────────

    def get_latest_calibration(self) -> Optional[dict]:
        """Return the most recent valid calibration row."""
        return self.query_one(
            "SELECT * FROM calibration_state "
            "WHERE is_valid=1 ORDER BY calibrated_at DESC LIMIT 1"
        )

    def count_tuesday_expiries(self) -> int:
        row = self.query_one(
            "SELECT COUNT(*) as cnt FROM daily_summary WHERE day_label='TUESDAY'"
        )
        return row["cnt"] if row else 0

    def count_trading_days(self) -> int:
        row = self.query_one(
            "SELECT COUNT(DISTINCT trading_date) as cnt FROM daily_summary"
        )
        return row["cnt"] if row else 0

    # ── Historical Data Helpers ───────────────────────────────────────────

    def get_vix_history(
        self, days: int = 365, from_date: Optional[str] = None
    ):
        """Return VIX history as pandas DataFrame."""
        try:
            import pandas as pd
            cutoff = (today_ist() - timedelta(days=days)).isoformat()
            if from_date and from_date > cutoff:
                cutoff = from_date
            rows = self.query(
                "SELECT * FROM vix_history WHERE date >= ? ORDER BY timestamp",
                (cutoff,),
            )
            return pd.DataFrame(rows) if rows else pd.DataFrame()
        except Exception:
            try:
                import pandas as pd
                return pd.DataFrame()
            except Exception:
                return []

    def get_daily_summary(self, days: int = 365):
        """Return daily_summary as pandas DataFrame with weekday column."""
        try:
            import pandas as pd
            cutoff = (today_ist() - timedelta(days=days)).isoformat()
            rows = self.query(
                "SELECT *, CAST(strftime('%w', trading_date) AS INTEGER) as weekday_sql "
                "FROM daily_summary WHERE trading_date >= ? ORDER BY trading_date",
                (cutoff,),
            )
            if not rows:
                return pd.DataFrame()
            df = pd.DataFrame(rows)
            # SQLite strftime %w: 0=Sunday, 1=Monday, ..., 6=Saturday
            # Python weekday: 0=Monday, ..., 6=Sunday
            # Convert: Python weekday = (SQLite %w - 1) % 7
            df["weekday_sql"] = pd.to_numeric(df["weekday_sql"], errors="coerce")
            df["weekday"] = df["weekday_sql"].apply(
                lambda w: int((w - 1) % 7) if pd.notna(w) else float("nan")
            )
            return df
        except Exception:
            try:
                import pandas as pd
                return pd.DataFrame()
            except Exception:
                return []

    def get_spot_history(self, days: int = 30):
        """Return intraday candles as pandas DataFrame."""
        try:
            import pandas as pd
            cutoff = (today_ist() - timedelta(days=days)).isoformat()
            rows = self.query(
                "SELECT trading_date as date, candle_time as time, "
                "open, high, low, close, volume "
                "FROM intraday_candles WHERE trading_date >= ? "
                "ORDER BY trading_date, candle_time",
                (cutoff,),
            )
            return pd.DataFrame(rows) if rows else pd.DataFrame()
        except Exception:
            try:
                import pandas as pd
                return pd.DataFrame()
            except Exception:
                return []

    def get_market_snapshots(self, days: int = 365):
        """Return market_snapshots as pandas DataFrame."""
        try:
            import pandas as pd
            cutoff = (today_ist() - timedelta(days=days)).isoformat()
            rows = self.query(
                "SELECT * FROM market_snapshots WHERE date >= ? ORDER BY timestamp",
                (cutoff,),
            )
            return pd.DataFrame(rows) if rows else pd.DataFrame()
        except Exception:
            try:
                import pandas as pd
                return pd.DataFrame()
            except Exception:
                return []

    def get_vrp_win_rates(self, days: int = 60) -> List[dict]:
        """
        Return win rate by VRP bucket for calibration.
        Buckets are 0.5pp wide (0.0-0.5, 0.5-1.0, ..., 5.0+).
        """
        cutoff = (today_ist() - timedelta(days=days)).isoformat()
        return self.query(
            """
            SELECT
                ROUND(te.entry_vrp_smoothed * 2) / 2.0 AS vrp_bucket,
                COUNT(*) AS n_trades,
                SUM(CASE WHEN tx.result = 'WIN' THEN 1 ELSE 0 END) AS n_wins,
                AVG(tx.net_pnl_rupees) AS avg_pnl,
                SUM(tx.total_costs_rupees) / COUNT(*) AS avg_costs
            FROM trade_entries te
            JOIN trade_exits tx ON te.position_id = tx.position_id
            WHERE te.trading_date >= ?
              AND te.entry_vrp_smoothed IS NOT NULL
              AND te.entry_vrp_smoothed > 0
            GROUP BY vrp_bucket
            ORDER BY vrp_bucket
            """,
            (cutoff,),
        )

    def get_phantom_false_negative_rate(self, days: int = 20) -> float:
        """
        Return percentage of NEUTRAL-blocked phantom trades that would have been profitable.
        Used to determine if NEUTRAL threshold is too tight.
        """
        cutoff = (today_ist() - timedelta(days=days)).isoformat()
        row = self.query_one(
            """
            SELECT
                COUNT(*) AS total,
                SUM(would_have_been_profitable) AS would_have_won
            FROM phantom_trades
            WHERE trading_date >= ?
            """,
            (cutoff,),
        )
        if not row or not row.get("total") or row["total"] == 0:
            return 0.0
        return round(row["would_have_won"] / row["total"] * 100, 1)

    def get_exit_quality_summary(self, days: int = 20) -> dict:
        """
        Return exit quality metrics.
        Positive avg_improvement means holding longer would have helped.
        Negative means exit was correct.
        """
        cutoff = (today_ist() - timedelta(days=days)).isoformat()
        row = self.query_one(
            """
            SELECT
                COUNT(*) AS total_exits,
                AVG(pnl_15min_after_exit - exit_pnl_rupees) AS avg_improvement_15min,
                SUM(CASE WHEN was_exit_premature = 1 THEN 1 ELSE 0 END) AS premature_count,
                SUM(CASE WHEN was_exit_late = 1 THEN 1 ELSE 0 END) AS late_count
            FROM exit_quality_log
            WHERE trading_date >= ?
            """,
            (cutoff,),
        )
        if not row:
            return {"total_exits": 0, "avg_improvement_15min": 0.0,
                    "premature_count": 0, "late_count": 0}
        return dict(row)

    def get_regime_accuracy(self, days: int = 30) -> dict:
        """Return regime classification accuracy metrics."""
        cutoff = (today_ist() - timedelta(days=days)).isoformat()
        row = self.query_one(
            """
            SELECT
                COUNT(*) AS total,
                AVG(was_vol_correct) AS vol_accuracy,
                AVG(was_price_correct) AS price_accuracy,
                AVG(was_positioning_correct) AS pos_accuracy,
                AVG(was_final_correct) AS final_accuracy,
                AVG(score_value) AS avg_score
            FROM regime_accuracy_scores
            WHERE trading_date >= ?
            """,
            (cutoff,),
        )
        if not row:
            return {}
        return {k: round(v, 3) if v is not None else None for k, v in dict(row).items()}

    def get_signal_predictive_accuracy(self, days: int = 60) -> dict:
        """
        Return how well each signal predicted trade outcomes.
        Used to set signal weights in calibration.
        """
        cutoff = (today_ist() - timedelta(days=days)).isoformat()
        rows = self.query(
            """
            SELECT
                te.vol_regime_at_entry,
                te.price_regime_at_entry,
                te.positioning_at_entry,
                te.iv_behavior,
                te.or_condition,
                tx.result
            FROM trade_entries te
            JOIN trade_exits tx ON te.position_id = tx.position_id
            WHERE te.trading_date >= ?
            """,
            (cutoff,),
        )
        if not rows:
            return {}

        total = len(rows)
        if total == 0:
            return {}

        # Count wins per signal value
        vol_wins    = sum(1 for r in rows if r["result"] == "WIN" and
                          r["vol_regime_at_entry"] in ("SELL_PREMIUM", "STRONG_SELL_PREMIUM"))
        price_wins  = sum(1 for r in rows if r["result"] == "WIN" and
                          r["price_regime_at_entry"] not in ("OBSERVING", "CHOPPY", None))
        pos_wins    = sum(1 for r in rows if r["result"] == "WIN" and
                          r["positioning_at_entry"] not in ("UNCLEAR", None))
        iv_wins     = sum(1 for r in rows if r["result"] == "WIN" and
                          r.get("iv_behavior") in ("STABLE", "DECLINING", "CRUSHING"))
        or_wins     = sum(1 for r in rows if r["result"] == "WIN" and
                          r["or_condition"] in ("VERY_NARROW", "NARROW"))

        total_wins = sum(1 for r in rows if r["result"] == "WIN")
        base_rate  = total_wins / total if total > 0 else 0.5

        def lift(wins: int, n: int) -> float:
            if n == 0:
                return 1.0
            return round((wins / n) / max(base_rate, 0.01), 3)

        return {
            "vol_lift":    lift(vol_wins, total),
            "price_lift":  lift(price_wins, total),
            "pos_lift":    lift(pos_wins, total),
            "iv_lift":     lift(iv_wins, total),
            "or_lift":     lift(or_wins, total),
            "base_win_rate": round(base_rate, 3),
            "total_trades":  total,
        }

    def get_vrp_smoothed_history(self, n_cycles: int = 5) -> List[float]:
        """Return last N VRP raw values for smoothing computation."""
        today_str = today_ist().isoformat()
        rows = self.query(
            "SELECT vrp_raw FROM cycle_log "
            "WHERE trading_date=? AND vrp_raw IS NOT NULL "
            "ORDER BY cycle_id DESC LIMIT ?",
            (today_str, n_cycles),
        )
        return [r["vrp_raw"] for r in rows if r.get("vrp_raw") is not None]

    def get_prev_day_vix_close(self) -> Optional[float]:
        """Return yesterday's closing VIX value."""
        today_str = today_ist().isoformat()
        # Session_state is the live process's own record of yesterday's
        # close. Per-day shards keep this and drop prior daily_summary /
        # vix_history rows, so looking only at those tables made replay
        # skip Gate 1 and momentum_vix_gap (Sep28 LONG_PUT at 10:56).
        row_ss = self.query_one(
            "SELECT prev_day_vix_close FROM session_state "
            "WHERE trading_date=? AND prev_day_vix_close IS NOT NULL "
            "AND prev_day_vix_close > 0",
            (today_str,),
        )
        if row_ss and row_ss.get("prev_day_vix_close"):
            return float(row_ss["prev_day_vix_close"])
        row = self.query_one(
            "SELECT vix_close FROM daily_summary "
            "WHERE trading_date < ? AND vix_close IS NOT NULL AND vix_close > 0 "
            "ORDER BY trading_date DESC LIMIT 1",
            (today_str,),
        )
        if row and row.get("vix_close"):
            return float(row["vix_close"])
        # Fallback: last VIX reading from vix_history before today
        row2 = self.query_one(
            "SELECT vix_value FROM vix_history "
            "WHERE date < ? AND vix_value > 0 "
            "ORDER BY timestamp DESC LIMIT 1",
            (today_str,),
        )
        if row2 and row2.get("vix_value"):
            return float(row2["vix_value"])
        return None

    def close(self) -> None:
        """Close the connection. Do not checkpoint the main file.

        A Ctrl+C / console kill during wal_checkpoint(TRUNCATE) rewrote
        the btree and then emptied the WAL — that is how the live primary
        went malformed. Leaving the WAL on disk is the recovery path.
        Idempotent: a second close is a no-op.
        """
        with self._lock:
            conn = getattr(self, "_conn", None)
            if conn is None:
                return
            self._conn = None
            try:
                conn.close()
            except Exception:
                pass
            self._release_writer_lock()

    def _disable_checkpoint_on_close(self) -> None:
        """SQLite checkpoints when the last connection closes unless told not to."""
        protect_sqlite_connection(self._conn)

    def _acquire_writer_lock(self) -> None:
        """One writer for this database path. Released on close or process exit."""
        lock_path = Path(str(self.db_path) + ".writer.lock")
        fh = open(lock_path, "a+b")
        try:
            fh.seek(0)
            if fh.read(1) != b"\0":
                fh.seek(0)
                fh.write(b"\0")
                fh.flush()
            fh.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            fh.close()
            raise sqlite3.DatabaseError(
                f"Another process already has {self.db_path} open for write."
            ) from exc
        self._lock_fh = fh

    def _release_writer_lock(self) -> None:
        fh = getattr(self, "_lock_fh", None)
        self._lock_fh = None
        if fh is None:
            return
        try:
            fh.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        try:
            fh.close()
        except OSError:
            pass

    def checkpoint(self, mode: str = "RESTART"):
        """Copy WAL frames into the main ``.db`` file.

        Call only when the writer is idle (end of session / process exit).
        Never from a signal handler and never every cycle.

        PASSIVE / FULL / RESTART are allowed. RESTART is the default.
        TRUNCATE is refused — a kill after the btree rewrite and before
        WAL reset is how the live primary went malformed.

        RESTART alone does NOT reset the log: it only arranges for the
        *next write* to rewind the WAL. With NO_CKPT_ON_CLOSE the process
        exits without that write, the next process's WAL recovery sets
        nBackfill=0, and the log keeps appending forever (2026-11-23:
        8.5 GB / 2.16M frames, ~25 min silent replay at startup). So after
        a complete RESTART we issue one no-op write (user_version rewrite):
        SQLite rewinds the WAL header (new salt) and, with
        journal_size_limit set, truncates the file — only after every
        frame is already in the main file and fsynced.
        """
        mode_u = str(mode or "RESTART").upper()
        if mode_u == "TRUNCATE":
            raise sqlite3.DatabaseError(
                "wal_checkpoint(TRUNCATE) is disabled; use RESTART"
            )
        if mode_u not in ("PASSIVE", "FULL", "RESTART"):
            mode_u = "RESTART"
        with self._lock:
            conn = getattr(self, "_conn", None)
            if conn is None:
                return None
            row = conn.execute(f"PRAGMA wal_checkpoint({mode_u})").fetchone()
            if row is None:
                return None
            busy, log, ckpt = int(row[0]), int(row[1]), int(row[2])
            if (
                mode_u == "RESTART"
                and busy == 0
                and log == ckpt
                and log > 0
                and not conn.in_transaction
            ):
                # Rewind the WAL now (see docstring). Same value → no data
                # change; it is just the write that triggers the restart.
                v = int(conn.execute("PRAGMA user_version").fetchone()[0])
                conn.execute(f"PRAGMA user_version={v}")
            return (busy, log, ckpt)

    def wal_size_bytes(self) -> int:
        try:
            return Path(str(self.db_path) + "-wal").stat().st_size
        except OSError:
            return 0


def compact_live_wal(path: Optional[Path] = None) -> int:
    """Fold the live DB's WAL into the main file and shrink it.

    Run after main.py exits — run_daily_session.ps1 calls
    ``python -c "import sys, core; sys.exit(core.compact_live_wal())"``
    before the split. Same Database wrapper as main.py: writer lock (refuses
    while main.py runs), RESTART checkpoint (never TRUNCATE), then the WAL
    rewind + journal_size_limit shrink in Database.checkpoint().

    Near-instant when main.py's EOD checkpoint already rewound the WAL. If a
    session crashed before EOD, this pays the replay cost after market
    instead of at the next 08:00 open.
    Returns 0 ok, 1 checkpoint busy/incomplete, 2 could not open.
    """
    path = Path(path) if path is not None else DEFAULT_DB_PATH
    wal = path.with_name(path.name + "-wal")
    before = wal.stat().st_size if wal.exists() else 0
    print(f"[compact_wal] {wal.name}: {before / 1048576:,.0f} MB before", flush=True)
    t0 = time.time()
    try:
        db = Database(path, skip_integrity_check=True)
    except Exception as exc:
        print(f"[compact_wal] cannot open {path}: {exc}", flush=True)
        return 2
    try:
        res = db.checkpoint("RESTART")
    finally:
        db.close()
    after = wal.stat().st_size if wal.exists() else 0
    print(
        f"[compact_wal] RESTART result={res} -> {after / 1048576:,.0f} MB "
        f"after ({time.time() - t0:,.0f}s)",
        flush=True,
    )
    if res is None or res[0] != 0 or res[1] != res[2]:
        return 1
    return 0


# ─────────────────────────────────────────────
# LOGGING
# ─────────────────────────────────────────────

class SQLiteAuditHandler(logging.Handler):
    """Logging handler that writes WARNING+ records to the audit_log table."""

    def __init__(self, db: Database):
        super().__init__()
        self.db = db

    def emit(self, record: logging.LogRecord) -> None:
        try:
            context = getattr(record, "context", None)
            self.db.log_audit(
                level=record.levelname,
                logger_name=record.name,
                message=record.getMessage(),
                context=context,
            )
        except Exception:
            self.handleError(record)


def setup_logging(
    db: Database,
    log_dir: Path,
    level: int = logging.INFO
) -> logging.Logger:
    """
    Configure the nifty_algo logger with:
    - Console handler (INFO+)
    - Rotating file handler (DEBUG+, 90-day retention)
    - SQLite audit handler (WARNING+)
    """
    log_dir.mkdir(parents=True, exist_ok=True)

    logger = logging.getLogger("nifty_algo")
    logger.setLevel(logging.DEBUG)
    logger.handlers.clear()

    fmt = logging.Formatter(
        "%(asctime)s | %(levelname)-8s | %(name)-24s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    # Console
    console = logging.StreamHandler(sys.stdout)
    console.setFormatter(fmt)
    console.setLevel(level)
    logger.addHandler(console)

    # Rotating file (daily rotation, 90 days)
    log_file = log_dir / "nifty_algo_audit.log"
    file_handler = logging.handlers.TimedRotatingFileHandler(
        log_file, when="midnight", backupCount=90, encoding="utf-8"
    )
    file_handler.setFormatter(fmt)
    file_handler.setLevel(logging.DEBUG)
    logger.addHandler(file_handler)

    # SQLite (WARNING+ only to avoid DB spam)
    sqlite_handler = SQLiteAuditHandler(db)
    sqlite_handler.setFormatter(fmt)
    sqlite_handler.setLevel(logging.WARNING)
    logger.addHandler(sqlite_handler)

    logger.propagate = False
    return logger


# ─────────────────────────────────────────────
# UPSTOX API CLIENT
# ─────────────────────────────────────────────

class UpstoxAPIError(Exception):
    """Raised when the Upstox API returns an error.

    `maybe_delivered` is the field that makes order handling safe: it is True
    when the request can no longer be assumed absent from the exchange (a
    timeout, a connection reset after send, or a 5xx from the gateway). Every
    order call that sees it must reconcile by tag before considering a retry,
    because a blind retry of a POST that landed is a duplicate position.
    """
    def __init__(
        self, message: str,
        status_code: Optional[int] = None,
        response_body: Optional[str] = None,
        maybe_delivered: bool = False,
    ):
        super().__init__(message)
        self.status_code  = status_code
        self.response_body = response_body
        self.maybe_delivered = bool(maybe_delivered)


# ── Order-route static-IP check ───────────────────────────────────────────
# Upstox only accepts order placement from the static IP registered on the
# app (UDAPI1154). Live 2026-11-27 / 12-03 / 12-08: a Proton VPN tunnel
# (adapter "ProTUN", started 11-26) carried all traffic, so orders left from
# the VPN exit 45.82.64.235 instead of this server's own 103.211.56.67 and
# every entry was refused at the broker. Market data still worked, so the
# engine looked healthy. This check catches that before an order is sent.

_UDAPI1154_RE = re.compile(
    r"configured static IP \(([\d.]+)\).*?request origin IP \(([\d.]+)\)",
    re.IGNORECASE | re.DOTALL,
)


def parse_static_ip_error(text: Any) -> Optional[Tuple[str, str]]:
    """(registered_ip, origin_ip) from a UDAPI1154 rejection, else None."""
    s = str(text or "")
    if "UDAPI1154" not in s and "static IP" not in s:
        return None
    m = _UDAPI1154_RE.search(s)
    if m:
        return m.group(1), m.group(2)
    return ("", "")


def _public_ipv4(timeout: float = 5.0) -> str:
    """This machine's outbound IPv4 address as the internet sees it."""
    for url in ("https://api.ipify.org", "https://ifconfig.me/ip",
                "https://checkip.amazonaws.com"):
        try:
            r = requests.get(url, timeout=timeout)
            ip = (r.text or "").strip()
            if r.ok and re.fullmatch(r"\d{1,3}(\.\d{1,3}){3}", ip):
                return ip
        except Exception:
            continue
    return ""


def _local_public_ipv4s() -> List[str]:
    """Globally routable IPv4 addresses bound to this machine's adapters."""
    import ipaddress
    import socket
    ips = set()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None,
                                       socket.AF_INET):
            ips.add(info[4][0])
    except Exception:
        pass
    out = []
    for ip in ips:
        try:
            if ipaddress.ip_address(ip).is_global:
                out.append(ip)
        except ValueError:
            continue
    return sorted(out)


def check_order_route_ip(expected_ip: str = "",
                         timeout: float = 5.0) -> Tuple[bool, str, str]:
    """Will Upstox accept orders from this machine's current route?

    Returns (ok, public_ip, detail). The expected IP is, in order: the
    argument (learned from a UDAPI1154 message), UPSTOX_STATIC_IP in
    env.txt / the environment, else any public IP bound to a local adapter
    (a server with its own public NIC, like this one). Fails open (ok=True)
    when the public IP cannot be read or nothing is known to compare with,
    so a flaky lookup never stops trading on its own.
    """
    expected = str(expected_ip or "").strip()
    if not expected:
        expected = str(
            load_env_file(Path(__file__).resolve().parent / "env.txt").get(
                "UPSTOX_STATIC_IP", "")
            or os.environ.get("UPSTOX_STATIC_IP", "")
        ).strip()
    public_ip = _public_ipv4(timeout)
    if not public_ip:
        return True, "", "public_ip_unknown"
    if expected:
        if public_ip == expected:
            return True, public_ip, f"matches_static_ip_{expected}"
        return False, public_ip, f"public_ip_{public_ip}_not_static_ip_{expected}"
    local = _local_public_ipv4s()
    if not local:
        return True, public_ip, "behind_nat_no_reference"
    if public_ip in local:
        return True, public_ip, f"direct_route_{public_ip}"
    return False, public_ip, (
        f"public_ip_{public_ip}_not_local_nic_{'/'.join(local)}"
        "_vpn_or_proxy_in_path"
    )


class UpstoxClient:
    """
    Upstox API v2 client with:
    - Automatic rate limiting
    - Retry on 5xx and 429
    - API call logging to database
    - Paper trade mode guard on order placement
    """

    def __init__(
        self,
        config: Config,
        rate_limiter: RateLimiter,
        db: Database,
        logger: logging.Logger
    ):
        self.config       = config
        self.rate_limiter = rate_limiter
        self.db           = db
        self.logger       = logger

        self.session = requests.Session()

        # Data/session endpoints are safe to retry: every one of them is a
        # read. Order endpoints are not, so they get their own session with
        # its own (by default zero) retry budget.
        #
        # The historic single session retried POST /order/place on 429/5xx.
        # A retry of a POST that the exchange had already accepted is a
        # second, untracked fill on the same leg - and Upstox's v2 place
        # order API has no client order id with which to spot it. Order
        # placement now never re-sends: it fails, and the caller reconciles
        # by tag against /order/history before deciding anything.
        try:
            retry_strategy = Retry(
                total=config.max_retries,
                backoff_factor=0.5,
                status_forcelist=[429, 500, 502, 503, 504],
                allowed_methods=["GET"],
                respect_retry_after_header=True,
            )
        except TypeError:
            # Older urllib3 uses method_whitelist
            retry_strategy = Retry(
                total=config.max_retries,
                backoff_factor=0.5,
                status_forcelist=[429, 500, 502, 503, 504],
                method_whitelist=["GET"],
            )

        adapter = HTTPAdapter(max_retries=retry_strategy)
        self.session.mount("https://", adapter)

        order_retries = max(0, int(getattr(config, "order_max_retries", 0) or 0))
        self.order_session = requests.Session()
        if order_retries:
            try:
                order_retry = Retry(
                    total=order_retries,
                    backoff_factor=0.5,
                    status_forcelist=[500, 502, 503, 504],
                    allowed_methods=["GET", "DELETE"],
                    respect_retry_after_header=True,
                )
            except TypeError:
                order_retry = Retry(
                    total=order_retries,
                    backoff_factor=0.5,
                    status_forcelist=[500, 502, 503, 504],
                    method_whitelist=["GET", "DELETE"],
                )
            self.order_session.mount(
                "https://", HTTPAdapter(max_retries=order_retry)
            )
        self.order_session.headers.update({
            "Accept":        "application/json",
            "Authorization": f"Bearer {config.upstox_access_token}",
        })
        self.session.headers.update({
            "Accept":        "application/json",
            "Authorization": f"Bearer {config.upstox_access_token}",
        })

    def _request(
        self,
        method: str,
        endpoint_key: str,
        category: str = "default",
        path_params: Optional[dict] = None,
        params: Optional[dict] = None,
        json_body: Optional[dict] = None,
    ) -> dict:
        """
        Make an authenticated API request.
        Handles rate limiting, logging, and error raising.
        """
        path = API_ENDPOINTS[endpoint_key]
        if path_params:
            path = path.format(**path_params)
        if endpoint_key == "modify_order":
            # Order modification is on the current v3 HFT route. Other
            # existing order operations continue using the configured v2 API.
            url = f"{UPSTOX_HFT_BASE_URL}/v3{path}"
        else:
            url = f"{UPSTOX_BASE_URL}{path}"

        wait_time = self.rate_limiter.wait_if_needed(category)
        if wait_time > 0.5:
            self.logger.debug(
                f"Rate limiter: waited {wait_time:.2f}s for {endpoint_key}"
            )

        # Order traffic uses its own session: no automatic retry of a POST,
        # and the combined order-API bucket (place/modify/cancel/multi, which
        # Upstox limits together) is the one being metered.
        session = (
            self.order_session if category == "order" else self.session
        )

        start       = time.monotonic()
        status_code = None

        try:
            resp = session.request(
                method, url,
                params=params,
                json=json_body,
                timeout=self.config.request_timeout_seconds,
            )
            status_code  = resp.status_code
            elapsed_ms   = (time.monotonic() - start) * 1000

            if resp.status_code == 429:
                msg = "Rate limited by Upstox (HTTP 429)"
                self.logger.warning(f"{endpoint_key}: {msg}")
                self.db.log_api_call(
                    category, endpoint_key, method,
                    status_code, elapsed_ms,
                    rate_limited=True, error_message=msg
                )
                # A 429 is raised by the gateway before the exchange sees the
                # order, but it is not worth betting the book on that: order
                # calls flag it as maybe-delivered so the caller reconciles.
                raise UpstoxAPIError(
                    msg, status_code=429, response_body=resp.text,
                    maybe_delivered=(category == "order"),
                )

            # Upstox answers some "nothing to do" order cases as HTTP 400
            # with UDAPI1109 in the body. raise_for_status() would turn that
            # into a bare "400 Client Error" and drop the body, so cancel_all
            # could not recognise the noop (live FEED_STALE flatten noise).
            if resp.status_code >= 400:
                body_txt = resp.text or ""
                raise UpstoxAPIError(
                    f"HTTP {resp.status_code} on {endpoint_key}: "
                    f"{body_txt[:300]}",
                    status_code=resp.status_code,
                    response_body=body_txt,
                    maybe_delivered=(
                        category == "order"
                        and resp.status_code in (500, 502, 503, 504)
                    ),
                )

            data = resp.json()
            self.db.log_api_call(
                category, endpoint_key, method, status_code, elapsed_ms
            )
            return data

        except requests.exceptions.RequestException as e:
            elapsed_ms    = (time.monotonic() - start) * 1000
            error_message = str(e)
            if status_code is None:
                _resp = getattr(e, "response", None)
                if _resp is not None:
                    try:
                        status_code = int(_resp.status_code)
                    except (TypeError, ValueError):
                        status_code = None
            # A timeout or a connection reset on an order call tells you the
            # request may have been delivered and the answer merely lost.
            # Reads are free to be re-asked; writes are not.
            maybe_delivered = category == "order" and (
                isinstance(
                    e,
                    (
                        requests.exceptions.Timeout,
                        requests.exceptions.ConnectionError,
                    ),
                )
                or (status_code in (429, 500, 502, 503, 504))
            )
            self.logger.error(f"API call failed: {endpoint_key} — {error_message}")
            self.db.log_api_call(
                category, endpoint_key, method,
                status_code, elapsed_ms,
                error_message=error_message
            )
            raise UpstoxAPIError(
                error_message,
                status_code=status_code,
                maybe_delivered=maybe_delivered,
            ) from e

    # ── Market Data ───────────────────────────────────────────────────────

    def validate_token(self) -> bool:
        """Validate the access token by fetching user profile."""
        try:
            data = self._request("GET", "profile", category="default")
            user_name = data.get("data", {}).get("user_name", "unknown")
            self.logger.info(f"Upstox token valid. User: {user_name}")
            return True
        except UpstoxAPIError as e:
            self.logger.error(f"Upstox token validation FAILED: {e}")
            return False

    def get_ltp(self, instrument_keys) -> dict:
        """Fetch last traded price for one or more instruments."""
        if isinstance(instrument_keys, str):
            instrument_keys = [instrument_keys]
        params = {"instrument_key": ",".join(instrument_keys)}
        data = self._request("GET", "ltp", category="quote", params=params)
        return data.get("data", {})

    def get_full_quote(self, instrument_keys: list) -> dict:
        """Fetch full quote (OHLC + depth) for instruments."""
        params = {"instrument_key": ",".join(instrument_keys)}
        data = self._request("GET", "quotes", category="quote", params=params)
        return data.get("data", {})

    def get_historical_candles(
        self,
        instrument_key: str,
        interval: str,
        from_date: str,
        to_date: str,
    ) -> list:
        """Fetch historical OHLCV candles."""
        path_params = {
            "instrument_key": instrument_key,
            "interval":       interval,
            "to_date":        to_date,
            "from_date":      from_date,
        }
        data = self._request(
            "GET", "historical_candle",
            category="historical",
            path_params=path_params,
        )
        return data.get("data", {}).get("candles", [])

    def get_intraday_candles(
        self, instrument_key: str, interval: str
    ) -> list:
        """Fetch today's intraday OHLCV candles."""
        path_params = {
            "instrument_key": instrument_key,
            "interval":       interval,
        }
        data = self._request(
            "GET", "intraday_candle",
            category="historical",
            path_params=path_params,
        )
        return data.get("data", {}).get("candles", [])

    def get_option_contracts(
        self,
        instrument_key: str,
        expiry_date: Optional[str] = None,
    ) -> list:
        """Fetch available option contracts for an underlying."""
        params: dict = {"instrument_key": instrument_key}
        if expiry_date:
            params["expiry_date"] = expiry_date
        data = self._request(
            "GET", "option_contracts",
            category="chain",
            params=params,
        )
        return data.get("data", [])

    def get_option_chain(
        self, instrument_key: str, expiry_date: str
    ) -> list:
        """Fetch full option chain for a specific expiry."""
        params = {
            "instrument_key": instrument_key,
            "expiry_date":    expiry_date,
        }
        data = self._request(
            "GET", "option_chain",
            category="chain",
            params=params,
        )
        return data.get("data", [])

    def get_positions(self) -> list:
        """Fetch current open positions from broker."""
        data = self._request("GET", "positions", category="default")
        return data.get("data", [])

    def get_funds_and_margin(self) -> dict:
        """Fetch available funds and margin from broker."""
        data = self._request("GET", "funds_margin", category="default")
        return data.get("data", {})

    def get_order_details(self, order_id: str) -> dict:
        """Fetch details of a specific order."""
        params = {"order_id": order_id}
        data = self._request(
            "GET", "order_details",
            category="order_read",
            params=params,
        )
        return data.get("data", {})

    def modify_order(self, order_id: str, quantity: int, price: float) -> dict:
        """Modify the price of an open LIMIT order without cancelling it."""
        if self.config.paper_trade_mode:
            raise RuntimeError(
                "modify_order() called while PAPER_TRADE_MODE=True. Refusing."
            )
        body = {
            "order_id": str(order_id),
            "quantity": int(quantity),
            "validity": "DAY",
            "price": float(price),
            "order_type": "LIMIT",
            "disclosed_quantity": 0,
            "trigger_price": 0.0,
        }
        data = self._request(
            "PUT", "modify_order", category="order", json_body=body,
        )
        return data.get("data", {})

    # ── Order Placement ───────────────────────────────────────────────────

    # Exchange-legitimate stand-in for a market order. NSE/BSE/MCX do not
    # process MARKET orders sent over the API (Upstox rejects them with
    # UDAPI1158) and SL-M is blocked for options outright, so an exit that
    # simply must happen is a LIMIT through the order's market-protection
    # price instead. Callers pass `reference_price` = LTP.
    def synthetic_market_price(
        self, reference_price: float, transaction_type: str, protection_pct: float
    ) -> float:
        ref = float(reference_price or 0.0)
        if ref <= 0:
            return 0.0
        pct = min(max(float(protection_pct or 2.0), 1.0), 25.0) / 100.0
        tick = float(getattr(self.config, "tick_size", 0.05) or 0.05)
        raw  = ref * (1.0 + pct) if transaction_type == "BUY" else ref * (1.0 - pct)
        raw  = max(raw, tick)
        return round(round(raw / tick) * tick, 2)

    def place_order(
        self,
        instrument_token: str,
        quantity: int,
        transaction_type: str,
        order_type: str = "LIMIT",
        product: str = "I",
        price: float = 0.0,
        trigger_price: float = 0.0,
        validity: str = "DAY",
        tag: str = "nifty_algo_v3",
        disclosed_quantity: int = 0,
        reference_price: float = 0.0,
    ) -> dict:
        """
        Place a live order. Raises RuntimeError in paper trade mode.
        transaction_type: 'BUY' or 'SELL'
        order_type: 'LIMIT', 'MARKET', 'SL', 'SL-M'
        product: 'I' (intraday), 'D' (delivery)

        Request fields follow the v2 place-order contract as published in
        September 2026: quantity (in units for F&O, a multiple of the tick
        size), product I/D/MTF, validity DAY/IOC only, disclosed_quantity and
        trigger_price required, tag optional and capped at 40 characters
        (UDAPI1119). MARKET is accepted here only to be converted: the
        exchange path for it is closed for API traffic.
        """
        if self.config.paper_trade_mode:
            raise RuntimeError(
                "place_order() called while PAPER_TRADE_MODE=True. "
                "Refusing to place a real order."
            )
        order_type = str(order_type or "LIMIT").upper()
        if order_type in ("MARKET", "SL-M"):
            ref = float(reference_price or price or 0.0)
            if bool(getattr(self.config, "market_as_limit", True)) and ref > 0:
                price = self.synthetic_market_price(
                    ref, transaction_type,
                    float(getattr(self.config, "market_protection_pct", 2.0)),
                )
                order_type = "LIMIT"
                trigger_price = 0.0
            else:
                raise UpstoxAPIError(
                    "MARKET/SL-M orders are not processed from the Upstox API "
                    "(UDAPI1158); pass reference_price to send a limit at the "
                    "market-protection price instead",
                    status_code=400,
                )
        # v2 validity is DAY or IOC: anything else (GFD, GTD) is a silent
        # rejection waiting to happen, so it is normalised here.
        if str(validity or "DAY").upper() not in ("DAY", "IOC"):
            validity = "DAY"
        # The tag is the only client-side handle on an order until an id
        # comes back, so it is both unique (reconciliation key) and short
        # enough for the API to accept.
        clean_tag = str(tag or "")[:40]
        body = {
            "quantity":           int(quantity),
            "product":            product,
            "validity":         validity,
            "price":            float(price or 0.0),
            "instrument_token": instrument_token,
            "order_type":       order_type,
            "transaction_type": transaction_type,
            "disclosed_quantity": int(disclosed_quantity or 0),
            "trigger_price":    float(trigger_price or 0.0),
            "is_amo":           False,
            "tag":              clean_tag,
        }
        data = self._request(
            "POST", "place_order",
            category="order",
            json_body=body,
        )
        payload = data.get("data", {}) or {}
        if not payload.get("order_id"):
            ids = payload.get("order_ids") or []
            if ids:
                payload = {**payload, "order_id": str(ids[0])}
        payload["tag"] = clean_tag
        return payload

    def cancel_order(self, order_id: str) -> dict:
        """Cancel a live order. Raises RuntimeError in paper trade mode."""
        if self.config.paper_trade_mode:
            raise RuntimeError(
                "cancel_order() called while PAPER_TRADE_MODE=True. Refusing."
            )
        params = {"order_id": order_id}
        data = self._request(
            "DELETE", "cancel_order",
            category="order",
            params=params,
        )
        return data.get("data", {})

    # ── v6: order lifecycle queries and sweeps ─────────────────────────────
    # These are the endpoints that make the order path verifiable rather than
    # hopeful: /order/history by tag (the reconciliation read), the day's
    # order book, cancel-all and exit-all.

    _OPEN_ORDER_STATES = (
        "open", "open pending", "validation pending", "put order req received",
        "user risk management in progress", "risk management done init pending",
        "exchange pending", "pending", "modify pending", "cancel pending",
        "transaction pending", "discharge",
    )

    def get_order_history_by_tag(self, tag: str) -> list:
        """All order records carrying this tag, newest state last.

        GET /v2/order/history?tag=... is documented to return the history of
        every order matching the tag, so a single entry in the list is the
        usual case and more than one means the caller must reconcile an
        unintended duplicate rather than pretend it did not happen.
        """
        tag = str(tag or "")[:40]
        if not tag:
            return []
        try:
            data = self._request(
                "GET", "order_history", category="default", params={"tag": tag}
            )
        except UpstoxAPIError as e:
            if e.status_code in (404, 422):
                return []
            raise
        rows = data.get("data") or []
        if isinstance(rows, dict):
            rows = [rows]
        return list(rows)

    def get_day_orders(self) -> list:
        """Today's order book (GET /v2/order/retrieve-all)."""
        try:
            data = self._request("GET", "order_book", category="default")
        except UpstoxAPIError:
            return []
        rows = data.get("data") or []
        if isinstance(rows, dict):
            rows = [rows.get("orders") or []]
        return list(rows)

    def get_open_orders(self) -> list:
        """Orders still live at the exchange, best-effort."""
        out = []
        for row in self.get_day_orders():
            state = str(row.get("status") or "").strip().lower()
            if state in self._OPEN_ORDER_STATES:
                out.append(row)
        return out

    def cancel_all_open_orders(self, segment: str = "NSE_FO", tag: str = "") -> dict:
        """Cancel the day's open orders (DELETE /v2/order/multi/cancel).

        Upstox answers UDAPI1109 "No open or pending order available" as an
        error-shaped body; that is the healthy nothing-to-do case and is
        reported as such instead of an exception.
        """
        params = {}
        if segment:
            params["segment"] = segment
        if tag:
            params["tag"] = str(tag)[:40]
        try:
            data = self._request(
                "DELETE", "cancel_all_orders", category="order", params=params
            )
        except UpstoxAPIError as e:
            body = str(e.response_body or "")
            msg = str(e)
            if (
                "UDAPI1109" in body
                or "UDAPI1109" in msg
                or "No open or pending" in body
                or "No open or pending" in msg
            ):
                return {"status": "noop", "order_ids": [], "errors": []}
            raise
        body = data or {}
        order_ids = ((body.get("data") or {}).get("order_ids")) or []
        errors = body.get("errors") or []
        clean_errors = [
            err for err in errors
            if "UDAPI1109" not in str(err.get("error_code") or "")
        ]
        return {
            "status":    body.get("status") or "success",
            "order_ids": list(order_ids),
            "errors":    clean_errors,
            "summary":   body.get("summary") or {},
        }

    def exit_all_positions(self, segment: str = "NSE_FO", tag: str = "") -> dict:
        """POST /v2/order/positions/exit.

        This exits EVERY position in the segment, not only this engine's
        book, so it is never called unless the operator has enabled
        EXIT_ALL_POSITIONS_FALLBACK. Upstox squares off through MARKET orders
        with market price protection applied by default, which is the one
        documented path on which a market order still works.
        """
        params = {}
        if segment:
            params["segment"] = segment
        if tag:
            params["tag"] = str(tag)[:40]
        data = self._request(
            "POST", "exit_all_positions", category="order", params=params
        )
        body = data or {}
        return {
            "status":    body.get("status") or "success",
            "order_ids": ((body.get("data") or {}).get("order_ids")) or [],
            "errors":    body.get("errors") or [],
            "summary":   body.get("summary") or {},
        }


# ─────────────────────────────────────────────
# OPERATOR ALERTS
# ─────────────────────────────────────────────

class AlertNotifier:
    """Operator alerts for the failure paths that have no other witness.

    A dead broker call at 15:1x, an order the engine cannot account for, a
    feed that stopped mid-position: these are the moments where a log line is
    not enough, because nobody is reading the log at that second.

    Deliberately unable to hurt trading: no exceptions escape, the request
    timeout is short, and repeats are throttled per level so an outage cannot
    turn into an alert storm that itself slows the loop down. Disabled unless
    a channel is configured, and disabled channels cost nothing.
    """

    _CRITICAL_FLOOR_SEC = 1.0

    def __init__(self, config: Config, logger=None):
        self.config  = config
        self.logger  = logger
        self.token   = str(getattr(config, "alert_telegram_bot_token", "") or "").strip()
        self.chat_id = str(getattr(config, "alert_telegram_chat_id", "") or "").strip()
        self.webhook = str(getattr(config, "alert_webhook_url", "") or "").strip()
        try:
            self.min_interval = float(getattr(config, "alert_min_interval_sec", 3.0))
        except (TypeError, ValueError):
            self.min_interval = 3.0
        try:
            self.timeout = float(getattr(config, "alert_timeout_sec", 5.0))
        except (TypeError, ValueError):
            self.timeout = 5.0
        self._last_sent: dict = {}
        self._sent_count = 0

    @property
    def enabled(self) -> bool:
        return bool((self.token and self.chat_id) or self.webhook)

    def _suppressed(self, level: str) -> bool:
        now  = time.monotonic()
        last = float(self._last_sent.get(level, 0.0) or 0.0)
        floor = (
            self._CRITICAL_FLOOR_SEC if level == "CRITICAL"
            else max(0.0, self.min_interval)
        )
        return (now - last) < floor

    def send(self, text: str, level: str = "INFO") -> bool:
        """Deliver an alert if a channel is configured. Never raises."""
        if not self.enabled:
            return False
        level = str(level or "INFO").upper()
        if self._suppressed(level):
            return False
        self._last_sent[level] = time.monotonic()
        message = f"[{level}] {str(text)[:1800]}"
        delivered = False
        if self.token and self.chat_id:
            try:
                resp = requests.post(
                    f"https://api.telegram.org/bot{self.token}/sendMessage",
                    json={"chat_id": self.chat_id, "text": message[:4000]},
                    timeout=self.timeout,
                )
                delivered = delivered or bool(
                    resp.ok and str(resp.json().get("ok")).lower() in ("true", "1")
                )
            except Exception as e:
                if self.logger:
                    self.logger.warning(f"Telegram alert delivery failed: {e}")
        if self.webhook:
            try:
                resp = requests.post(
                    self.webhook,
                    json={
                        "level": level,
                        "text":  message,
                        "ts":    now_ist().isoformat(),
                    },
                    timeout=self.timeout,
                )
                delivered = delivered or bool(resp.ok)
            except Exception as e:
                if self.logger:
                    self.logger.warning(f"Webhook alert delivery failed: {e}")
        self._sent_count += 1
        return delivered


# ─────────────────────────────────────────────
# PRINT HELPERS
# ─────────────────────────────────────────────

def print_section(title: str, char: str = "=", width: int = 78) -> None:
    """Print a formatted section header."""
    print(char * width)
    print(title.center(width))
    print(char * width)


def print_kv_table(
    data: dict,
    title: Optional[str] = None,
    width: int = 78
) -> None:
    """Print a key-value table with optional title."""
    if title:
        print(f"\n--- {title} ---")
    for k, v in data.items():
        if isinstance(v, float):
            v_str = f"{v:,.4f}"
        elif isinstance(v, int):
            v_str = f"{v:,}"
        else:
            v_str = str(v) if v is not None else "N/A"
        print(f"  {str(k):<34}: {v_str}")


# ─────────────────────────────────────────────
# v7 — PER-TRADE CONSOLE REPORT
# ─────────────────────────────────────────────
#
# One block per trade, on the console, every cycle, from BOTH engines
# (main.py for live/paper, backtest_engine.py for replay). The layout is
# the operator's, fixed:
#
#   ====================================================================
#   Trade-<n>
#   Strategy: <name>
#   --------------------------------------------------------------------
#   Trade Start Data: time: <HH:MM>
#   Bought/Sold: <n> lot of CE with premium: <n> at strike: <n>
#   --------------------------------------------------------------------
#   Trade End Data: time: <HH:MM>     (closed / aborted)
#   Trade Mark Data: time: <HH:MM>    (still open — live mark, not an exit)
#   Bought/Sold: <n> lot of CE with premium: <n> at strike: <n>
#   Open
#   --------------------------------------------------------------------
#   Position Status: Open/Close
#   Total Investment:
#   Total Profit:
#   ====================================================================
#
# The numbers are read out of the persisted book (positions /
# position_legs) and marked with the same chain the engine is trading on,
# so the block is an audit of what happened rather than a second opinion
# about it. Where a value has to be derived, its basis is printed next to
# it - a rupee figure with no stated basis is how accounting arguments
# start.
#
#   Total Investment = cash the trade had to put up, plus the entry
#       charges already paid. A net-debit structure pays premium, so the
#       basis is the premium paid. A net-credit structure RECEIVES
#       premium and posts margin instead, so the basis is the margin the
#       broker blocks (the engine's own estimate where it has one, the
#       structure's maximum loss where it does not).
#
#   Total Profit = net P&L, on realised fills both sides.
#       Closed: (realised entry credit - realised exit debit) x lot size
#           x lots, minus every charge actually booked.
#       Open: the same identity marked at LIQUIDATION value - shorts at
#           the ask, longs at the bid, i.e. what closing now would cost -
#           less the entry charges already paid and an estimate of the
#           charges still to pay. Conservative by construction, and the
#           same convention MainEngine.compute_unrealized_pnl uses, so the
#           open figure and the figure the close eventually books cannot
#           disagree by a change of mark.

TRADE_REPORT_RULE = "=" * 84
TRADE_REPORT_SUB  = "-" * 76


def _tr_num(value, default: float = 0.0) -> float:
    """float(value) that cannot raise on a NULL column."""
    try:
        if value is None or value == "":
            return float(default)
        return float(value)
    except (TypeError, ValueError):
        return float(default)


def _tr_int(value, default: int = 0) -> int:
    try:
        if value is None or value == "":
            return int(default)
        return int(float(value))
    except (TypeError, ValueError):
        return int(default)


def _tr_money(value) -> str:
    return f"Rs {_tr_num(value):,.2f}"


def _tr_signed(value) -> str:
    return f"Rs {_tr_num(value):+,.2f}"


def _tr_price(value) -> str:
    """A premium: 2 decimals, and 'n/a' rather than 0.00 for a missing fill."""
    if value is None or value == "":
        return "n/a"
    return f"{_tr_num(value):.2f}"


def _tr_strike(value) -> str:
    """25600.0 -> '25600'; 25612.5 -> '25612.50'."""
    if value is None or value == "":
        return "n/a"
    k = _tr_num(value)
    return f"{k:.0f}" if abs(k - round(k)) < 1e-9 else f"{k:.2f}"


def _tr_side(action) -> str:
    """SELL -> 'Sold', BUY -> 'Bought'. Past tense: the fill happened."""
    a = str(action or "").strip().upper()
    if a.startswith("B"):
        return "Bought"
    if a.startswith("S"):
        return "Sold"
    return a.title() or "Traded"


def _tr_closing_side(action) -> str:
    """The side that CLOSES a leg: a short is bought back, a long is sold."""
    a = str(action or "").strip().upper()
    if a.startswith("S"):
        return "Bought"
    if a.startswith("B"):
        return "Sold"
    return _tr_side(action)


def _tr_symbol(option_type) -> str:
    t = str(option_type or "").strip().upper()
    if t.startswith("C"):
        return "CE"
    if t.startswith("P"):
        return "PE"
    return t or "OPT"


def _tr_lane(status) -> str:
    """Map positions.status to a display lane: OPEN / CLOSED / ABORTED / PENDING."""
    s = str(status or "OPEN").upper()
    if s.startswith("CLOSE"):
        return "CLOSED"
    if s.startswith("ABORT") or s in ("FAILED", "CANCELLED", "CANCELED"):
        return "ABORTED"
    if "PENDING" in s:
        return "PENDING"
    return "OPEN"


def _tr_hhmm(value) -> str:
    """Anything the book stores as a time -> 'HH:MM'."""
    if value is None or value == "":
        return "n/a"
    if isinstance(value, datetime):
        return value.strftime("%H:%M")
    if isinstance(value, dtime):
        return value.strftime("%H:%M")
    parsed = parse_ist_timestamp(value)
    if parsed is not None:
        return parsed.strftime("%H:%M")
    tail = str(value).strip().split("T")[-1]
    parts = tail.split(":")
    if len(parts) >= 2 and parts[0].isdigit():
        return f"{int(parts[0]):02d}:{int(parts[1]):02d}"
    return str(value)[:5]


def realised_entry_credit(position: dict, legs: List[dict]) -> Tuple[float, str]:
    """The premium the ENTRY FILLS actually booked, in points, plus its basis.

    positions.entry_credit is the strategy engine's PLANNED net credit:
    gross credit minus an ESTIMATED slippage and the entry charges
    expressed in points (StrategyEngine: net_credit = gross_credit -
    total_slippage - entry_costs_pts). positions.gross_credit is the same
    figure before those deductions. Neither one is what the fills did.

    Settling a trade against the planned figure does two wrong things at
    once: it books a modelled slippage as though it had happened, and it
    removes the entry charges in points before execute_close() removes
    them again in rupees. On the 2026-09-11 paper book a BULL_PUT_SPREAD
    was booked at +Rs 286.68 whose own fills say +Rs 347.78 - Rs 57.67 of
    entry charges counted twice and Rs 3.38 of estimated slippage counted
    as real, i.e. the day was reported Rs 125 (10%) worse than it was.

    The fills are ground truth and they are already persisted leg by leg,
    so the realised credit is sum(SELL entry_price) - sum(BUY entry_price).
    It is only used when EVERY leg carries a price: a partially priced
    book would silently omit a leg, which is worse than either stored
    number. The basis string is returned so the caller can log which of
    the three was used.
    """
    rows = list(legs or [])
    if not rows:
        for key in ("gross_credit", "entry_credit"):
            value = (position or {}).get(key)
            if value is not None and value != "":
                return _tr_num(value), key
        return 0.0, "none"

    filled = 0.0
    priced = 0
    for leg in rows:
        price = leg.get("entry_price")
        if price is None or price == "":
            continue
        px = _tr_num(price)
        if px <= 0:
            continue
        filled += px if str(leg.get("action") or "").upper().startswith("S") else -px
        priced += 1

    if priced == len(rows):
        return filled, "fills"
    for key in ("gross_credit", "entry_credit"):
        value = (position or {}).get(key)
        if value is not None and value != "":
            return _tr_num(value), f"{key}_legs_unpriced"
    return filled, "partial_fills"


def realised_exit_debit(position: dict, legs: List[dict]) -> Tuple[float, str]:
    """The points it actually cost to close: shorts bought back (+), longs
    sold (-). Same rule as realised_entry_credit - the leg fills are the
    record, positions.exit_premium is the fallback."""
    rows = list(legs or [])
    if rows:
        total = 0.0
        priced = 0
        for leg in rows:
            price = leg.get("exit_price")
            if price is None or price == "":
                continue
            px = _tr_num(price)
            total += px if str(leg.get("action") or "").upper().startswith("S") else -px
            priced += 1
        if priced == len(rows):
            return total, "fills"
    value = (position or {}).get("exit_premium")
    if value is not None and value != "":
        return _tr_num(value), "positions.exit_premium"
    return 0.0, "none"


class TradeConsoleReporter:
    """Renders the per-trade lifecycle block for one engine, live or replay.

    Deliberately dumb about trading and strict about arithmetic: it reads
    the book, marks it with the chain it is handed, and prints. It owns no
    state except what it printed last (for the quiet mode) and it is not
    allowed to raise into a trading loop - every query and every render is
    guarded, because a reporting bug must never become a trading failure.
    """

    MODES = ("each_cycle", "on_change", "off")

    def __init__(self, db: "Database", config: Config, logger=None,
                 source: str = "LIVE"):
        self.db      = db
        self.config  = config
        self.logger  = logger
        self.source  = str(source or "LIVE")
        # position_id -> (state, last printed profit); on_change only
        self._last: Dict[str, Tuple[str, float]] = {}
        self._day: Optional[str] = None
        self._mode_override: Optional[str] = None

    # ── configuration ────────────────────────────────────────────────

    @property
    def mode(self) -> str:
        # An explicit override wins over the configuration, including over
        # TRADE_REPORT_ENABLED: it is the operator asking for this particular
        # run (backtest --trade-report), and the harness self-test relies on
        # it to be deterministic whatever env.txt happens to say.
        if self._mode_override in self.MODES:
            return self._mode_override
        if not bool(getattr(self.config, "trade_report_enabled", True)):
            return "off"
        chosen = getattr(self.config, "trade_report_mode", "each_cycle")
        chosen = str(chosen or "each_cycle").strip().lower()
        return chosen if chosen in self.MODES else "each_cycle"

    def set_mode(self, mode: Optional[str]) -> None:
        """CLI override (backtest --trade-report). Config is frozen, so the
        override lives here; None restores the configured behaviour."""
        if mode is None:
            self._mode_override = None
            return
        mode = str(mode).strip().lower()
        self._mode_override = mode if mode in self.MODES else None

    def _debug(self, message: str) -> None:
        try:
            if self.logger is not None:
                self.logger.debug(f"trade report: {message}")
        except Exception:
            pass

    # ── book access ──────────────────────────────────────────────────

    def positions_for(self, trading_date: str) -> List[dict]:
        try:
            if self.db is None or not hasattr(self.db, "query"):
                self._debug("positions query skipped: db closed")
                return []
            rows = self.db.query(
                "SELECT * FROM positions WHERE trading_date=? "
                "ORDER BY entry_time ASC, created_at ASC, rowid ASC",
                (trading_date,),
            ) or []
        except Exception as exc:
            self._debug(f"positions query failed: {exc}")
            return []
        # ABORTED drafts never became trades — keep them out of the
        # operator trade tape (they still live in positions for forensics).
        return [
            r for r in rows
            if _tr_lane(r.get("status")) != "ABORTED"
        ]

    def legs_for(self, position_id: str) -> List[dict]:
        try:
            rows = self.db.query(
                "SELECT * FROM position_legs WHERE position_id=? "
                "ORDER BY leg_id ASC",
                (str(position_id),),
            ) or []
        except Exception as exc:
            self._debug(f"legs query failed for {position_id}: {exc}")
            return []
        # Display order: calls then puts, strike ascending - the same order
        # the structures are described in everywhere else in the engine.
        def _key(leg: dict):
            opt = str(leg.get("option_type") or "").upper()
            return (0 if opt.startswith("C") else 1, _tr_num(leg.get("strike")))
        return sorted(rows, key=_key)

    # ── marks ────────────────────────────────────────────────────────

    def _quote(self, leg: dict, chain: dict) -> dict:
        if not chain:
            return {}
        node = chain.get(_tr_num(leg.get("strike"))) or {}
        return node.get(str(leg.get("option_type") or "")) or {}

    def _mark_leg(self, leg: dict, chain: dict, closing: bool = True):
        """Price of one leg now. closing=True gives the honest liquidation
        price - a short is bought back at the ASK, a long is sold at the
        BID - which is the only mark a profit or an exit decision should
        ever be made on. Returns None when the chain has nothing."""
        quote = self._quote(leg, chain)
        bid = _tr_num(quote.get("bid"))
        ask = _tr_num(quote.get("ask"))
        ltp = _tr_num(quote.get("ltp"))
        if closing:
            wants_ask = str(leg.get("action") or "").upper().startswith("S")
            if wants_ask and ask > 0:
                return ask
            if not wants_ask and bid > 0:
                return bid
        if bid > 0 and ask > 0:
            return (bid + ask) / 2.0
        if ltp > 0:
            return ltp
        if bid > 0:
            return bid
        if ask > 0:
            return ask
        return None

    # ── size and money ───────────────────────────────────────────────

    def _lot_size(self) -> float:
        return float(getattr(self.config, "lot_size", 0) or 0)

    def _lots(self, position: dict, legs: List[dict]) -> int:
        lots = _tr_int(position.get("final_lots"))
        if lots > 0:
            return lots
        lot_size = self._lot_size()
        derived = 0
        if lot_size > 0:
            for leg in legs:
                qty = _tr_int(leg.get("qty"))
                if qty > 0:
                    derived = max(derived, int(round(qty / lot_size)))
        return max(derived, 1)

    def investment(self, position: dict, legs: List[dict]) -> Tuple[float, List[str]]:
        """(rupees committed, basis lines) - see the block comment above."""
        lot_size = self._lot_size()
        lots     = self._lots(position, legs)
        entry_costs = _tr_num(position.get("entry_costs_rupees"))

        paid = received = 0.0
        for leg in legs:
            px  = _tr_num(leg.get("entry_price"))
            qty = _tr_int(leg.get("qty")) or int(round(lot_size * lots))
            if str(leg.get("action") or "").upper().startswith("S"):
                received += px * qty
            else:
                paid += px * qty

        if paid > received:
            net_cash = paid - received
            return net_cash + entry_costs, [
                f"premium paid {_tr_money(net_cash)} "
                f"+ entry charges {_tr_money(entry_costs)}",
            ]

        margin = _tr_num(position.get("estimated_margin"))
        basis  = "margin blocked"
        if margin <= 0:
            margin = _tr_num(position.get("total_max_risk"))
            basis  = "max structural risk"
        if margin <= 0:
            margin = abs(_tr_num(position.get("entry_credit"))) * lot_size * lots
            basis  = "credit received"

        lines = [
            f"{basis} {_tr_money(margin)} + entry charges "
            f"{_tr_money(entry_costs)}",
        ]
        if received > paid and basis != "credit received":
            lines.append(
                f"premium received {_tr_money(received - paid)} - a credit "
                f"structure commits margin, not cash premium"
            )
        return margin + entry_costs, lines

    def profit(self, position: dict, legs: List[dict],
               chain: dict) -> Tuple[float, bool, List[str]]:
        """(net rupees, realised?, basis lines).

        Closed trades are recomputed from the persisted fills rather than
        quoted from net_pnl_rupees, and the booked figure is named when the
        two disagree. That is the point of the block: it shows what the
        fills say next to what the book said.
        """
        lot_size = self._lot_size()
        lots     = self._lots(position, legs)
        units    = lot_size * lots
        entry_costs = _tr_num(position.get("entry_costs_rupees"))
        status   = str(position.get("status") or "OPEN").upper()
        closed   = status.startswith("CLOSE")

        entry_credit, entry_basis = realised_entry_credit(position, legs)

        if closed:
            exit_debit, exit_basis = realised_exit_debit(position, legs)
            exit_costs = _tr_num(position.get("exit_costs_rupees"))
            gross_pts  = entry_credit - exit_debit
            gross_rs   = gross_pts * units
            charges    = entry_costs + exit_costs
            net        = gross_rs - charges
            basis = [
                f"gross {gross_pts:+.2f} pts x {units:,.0f} units = "
                f"{_tr_money(gross_rs)}, charges {_tr_money(charges)}",
                f"entry credit {entry_credit:+.2f} pts ({entry_basis}), "
                f"exit debit {exit_debit:+.2f} pts ({exit_basis})",
            ]
            booked = position.get("net_pnl_rupees")
            if booked is not None and booked != "" and \
                    abs(_tr_num(booked) - net) > 0.01:
                basis.append(
                    f"the book says {_tr_signed(booked)} - the fills above "
                    f"are what this block reports"
                )
            return net, True, basis

        # Open: mark every leg at what closing it now would cost.
        liq      = position.get("last_liquidation_premium")
        liq_src  = "positions.last_liquidation_premium"
        if liq is None or liq == "":
            liq = 0.0
            for leg in legs:
                if str(leg.get("leg_status") or "").upper() == "CLOSED":
                    continue
                mark = self._mark_leg(leg, chain, closing=True)
                if mark is None:
                    mark = _tr_num(leg.get("entry_price"))
                if str(leg.get("action") or "").upper().startswith("S"):
                    liq += mark
                else:
                    liq -= mark
            liq_src = "chain marks" if chain else "entry prices (chain empty)"
        liq = _tr_num(liq)

        gross_pts = entry_credit - liq
        gross_rs  = gross_pts * units
        # The charge still to pay to get out, on the same convention
        # MainEngine.compute_unrealized_pnl uses.
        to_pay    = entry_costs * 0.95
        net       = gross_rs - entry_costs - to_pay
        basis = [
            f"marked to exit {liq:+.2f} pts ({liq_src}) -> gross "
            f"{gross_pts:+.2f} pts x {units:,.0f} units = {_tr_money(gross_rs)}",
            f"charges paid {_tr_money(entry_costs)}, still to pay "
            f"~{_tr_money(to_pay)}, entry credit {entry_credit:+.2f} pts "
            f"({entry_basis})",
        ]
        return net, False, basis

    # ── rendering ────────────────────────────────────────────────────

    def render(self, index: int, position: dict, legs: List[dict],
               chain: dict, as_of) -> List[str]:
        lots   = self._lots(position, legs)
        lane   = _tr_lane(position.get("status"))
        closed = lane == "CLOSED"
        aborted = lane == "ABORTED"
        terminal = closed or aborted

        out = [TRADE_REPORT_RULE]
        out.append(f"Trade-{index}")
        out.append(f"Strategy: {position.get('strategy_name') or 'UNKNOWN'}")
        out.append(TRADE_REPORT_SUB)
        out.append(f"Trade Start Data: time: {_tr_hhmm(position.get('entry_time'))}")
        for leg in legs:
            out.append(
                f"{_tr_side(leg.get('action'))}: {lots} lot of "
                f"{_tr_symbol(leg.get('option_type'))} with premium: "
                f"{_tr_price(leg.get('entry_price'))} at strike: "
                f"{_tr_strike(leg.get('strike'))}"
            )
        if not legs:
            out.append("no leg rows persisted for this position")

        out.append(TRADE_REPORT_SUB)
        if terminal:
            end_time = position.get("exit_time")
            out.append(f"Trade End Data: time: {_tr_hhmm(end_time)}")
        else:
            # Still open: this is a live mark, not an exit clock.
            out.append(f"Trade Mark Data: time: {_tr_hhmm(as_of)}")
        for leg in legs:
            leg_closed = str(leg.get("leg_status") or "").upper() == "CLOSED"
            if closed and leg_closed and leg.get("exit_price") not in (None, ""):
                price, suffix = leg.get("exit_price"), ""
            else:
                # Not closed yet: what closing this leg now would cost.
                price = self._mark_leg(leg, chain)
                if price is None:
                    price = leg.get("entry_price")
                if closed:
                    suffix = ("  [no exit fill]" if not leg_closed
                              else "  [exit price not persisted]")
                else:
                    suffix = ""
            out.append(
                f"{_tr_closing_side(leg.get('action'))}: {lots} lot of "
                f"{_tr_symbol(leg.get('option_type'))} with premium: "
                f"{_tr_price(price)} at strike: "
                f"{_tr_strike(leg.get('strike'))}{suffix}"
            )
        if not legs:
            out.append("no leg rows persisted for this position")
        if closed:
            out.append(f"Closed - {position.get('exit_reason') or 'unknown'}")
        elif aborted:
            out.append(f"Aborted - {position.get('exit_reason') or 'unknown'}")
        else:
            out.append("Open")

        out.append(TRADE_REPORT_SUB)
        if closed:
            status_label = "Close"
        elif aborted:
            status_label = "Aborted"
        elif lane == "PENDING":
            status_label = "Pending"
        else:
            status_label = "Open"
        out.append(f"Position Status: {status_label}")
        committed, committed_basis = self.investment(position, legs)
        net, realised, profit_basis = self.profit(position, legs, chain)
        out.append(f"Total Investment: {_tr_money(committed)}")
        for line in committed_basis:
            out.append(f"    {line}")
        out.append(
            f"Total Profit: {_tr_signed(net)} "
            f"{'realised' if realised else 'unrealised'}"
        )
        for line in profit_basis:
            out.append(f"    {line}")
        out.append(TRADE_REPORT_RULE)
        return out

    def _header(self, trading_date: str, rows: List[dict], as_of,
                title: Optional[str]) -> str:
        n_open = sum(
            1 for r in rows
            if _tr_lane(r.get("status")) == "OPEN"
        )
        stamp = as_of.strftime("%H:%M:%S") if isinstance(as_of, datetime) \
            else _tr_hhmm(as_of)
        label = title or f"TRADE REPORT [{self.source}]"
        return (
            f"\n---- {label} | {trading_date} {stamp} | "
            f"{len(rows)} trade(s), {n_open} open | mode={self.mode} ----"
        )

    # ── entry point ──────────────────────────────────────────────────

    def report_cycle(self, trading_date: Optional[str] = None,
                     chain: Optional[dict] = None,
                     as_of=None,
                     title: Optional[str] = None) -> int:
        """Print the block for every trade of the session. Returns how many.

        Called once per cycle by both engines. In each_cycle mode that is
        every trade, open and closed, on every cycle - the operator asked
        for exactly that, and the cost is console volume, not accuracy.
        """
        if self.mode == "off":
            return 0
        if trading_date is None:
            trading_date = today_ist().isoformat()
        if as_of is None:
            as_of = now_ist()
        chain = chain or {}

        rows = self.positions_for(trading_date)
        if not rows:
            return 0

        if self._day != trading_date:
            self._day = trading_date
            self._last.clear()

        eps = _tr_num(getattr(self.config, "trade_report_mark_eps", 25.0), 25.0)
        cap = _tr_int(getattr(self.config, "trade_report_max_per_cycle", 0))
        quiet = self.mode == "on_change"

        printed = 0
        header_done = False
        for index, position in enumerate(rows, start=1):
            position_id = str(position.get("position_id") or f"#{index}")
            legs = self.legs_for(position_id)
            try:
                net, realised, _note = self.profit(position, legs, chain)
                if quiet:
                    state = "closed" if realised else "open"
                    previous = self._last.get(position_id)
                    if previous is not None and previous[0] == state and \
                            abs(previous[1] - net) < eps:
                        continue
                    self._last[position_id] = (state, net)
                if cap and printed >= cap:
                    break
                lines = self.render(index, position, legs, chain, as_of)
            except Exception as exc:
                self._debug(f"render failed for {position_id}: {exc}")
                continue
            if not header_done:
                print(self._header(trading_date, rows, as_of, title))
                header_done = True
            for line in lines:
                print(line)
            printed += 1

        if printed:
            try:
                sys.stdout.flush()
            except Exception:
                pass
        return printed


# ─────────────────────────────────────────────
# SELF TEST
# ─────────────────────────────────────────────

def _self_test() -> None:
    """
    Standalone self-test for core.py.
    Tests: config loading, database schema, expiry calendar, API token.
    Run: python core.py
    """
    print_section("NIFTY ALGO v3.0 — CORE SELF-TEST", char="#")

    # ── Config ────────────────────────────────────────────────────────────
    config = load_config()
    print(repr(config))
    print_kv_table({
        "paper_trade_mode":          config.paper_trade_mode,
        "starting_capital":          config.starting_capital,
        "lot_size":                  config.lot_size,
        "nifty_strike_step":         config.nifty_strike_step,
        "max_risk_per_trade_pct":    config.max_risk_per_trade_pct,
        "max_daily_loss_pct":        config.max_daily_loss_pct,
        "trading_window_start":      config.trading_window_start,
        "trading_window_last_entry": config.trading_window_last_entry,
        "hard_exit_time":            config.hard_exit_time,
        "tuesday_hard_exit":         config.tuesday_hard_exit,
        "tuesday_last_entry":        config.tuesday_last_entry,
        "vrp_sell_threshold":        config.vrp_sell_threshold_default,
        "vrp_fair_threshold":        config.vrp_fair_threshold_default,
        "abort_vix_spike_pct":       config.abort_vix_spike_pct,
        "abort_vix_absolute":        config.abort_vix_absolute,
        "delta_close_threshold":     config.delta_close_threshold,
        "spot_proximity_pts":        config.spot_proximity_pts,
        "profit_lock_pct_dte0":      config.profit_lock_pct_dte0,
        "profit_lock_pct_dte1plus":  config.profit_lock_pct_dte1plus,
        "hard_profit_take_pct":      config.hard_profit_take_pct,
        "cheap_buyback_pts":         config.cheap_buyback_pts,
        "phantom_trade_tracking":    config.phantom_trade_tracking,
        "db_path":                   str(config.db_path),
        "log_dir":                   str(config.log_dir),
    }, title="Configuration")

    # ── Expiry Calendar ───────────────────────────────────────────────────
    print_section("EXPIRY CALENDAR TEST")
    today = today_ist()
    next_expiry = ExpiryCalendar.get_next_expiry(today)
    dte = ExpiryCalendar.get_dte(today)
    print_kv_table({
        "today":              today,
        "day_label":          ExpiryCalendar.get_day_label(today),
        "is_holiday":         ExpiryCalendar.is_holiday(today),
        "is_event_day":       ExpiryCalendar.is_event_day(today) or "(none)",
        "next_expiry":        next_expiry,
        "dte":                dte,
        "day_type":           ExpiryCalendar.get_day_type(today),
        "is_monthly_expiry":  ExpiryCalendar.is_monthly_expiry(next_expiry),
        "next_trading_day":   ExpiryCalendar.get_next_trading_day(today),
        "nse_holidays_loaded": len(get_nse_holidays()),
        "events_loaded":       len(get_high_impact_events()),
    })

    # ── Database ──────────────────────────────────────────────────────────
    print_section("DATABASE SCHEMA TEST")
    # v3.8: run this self-test against an isolated scratch
    # database, never the production book. The logging test
    # writes audit_log rows; config is left untouched (it may be
    # frozen), so only the scratch Database is handed in.
    import tempfile as _scratch_tmp
    db = Database(Path(_scratch_tmp.mkdtemp(
        prefix="core_selftest_")) / "core_selftest.db")

    logger = setup_logging(
        db, config.log_dir,
        level=getattr(logging, config.log_level.upper(), logging.INFO)
    )

    tables = db.query(
        "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
    )
    print(f"  Tables created: {len(tables)}")
    for t in tables:
        row_count = db.query_one(f"SELECT COUNT(*) as cnt FROM {t['name']}")
        cnt = row_count["cnt"] if row_count else 0
        print(f"    {t['name']:<40} {cnt:>6} rows")

    # ── Rate Limiter ──────────────────────────────────────────────────────
    print_section("RATE LIMITER TEST")
    rl = RateLimiter(config.rate_limits)
    import time as _t
    start = _t.monotonic()
    for i in range(3):
        wait = rl.wait_if_needed("quote")
    elapsed = _t.monotonic() - start
    print(f"  3 quote calls completed in {elapsed:.3f}s (should be near-instant)")

    # ── API Token ─────────────────────────────────────────────────────────
    print_section("UPSTOX API TOKEN TEST")
    if not config.upstox_access_token:
        print("  UPSTOX_ACCESS_TOKEN not set — skipping live API test.")
        print("  Set token in env.txt to test API connectivity.")
    else:
        client = UpstoxClient(config, rl, db, logger)
        ok = client.validate_token()
        status = "VALID" if ok else "INVALID / EXPIRED"
        print(f"  Token status: {status}")
        if not ok:
            print("  Regenerate token and update UPSTOX_ACCESS_TOKEN in env.txt")

    # ── Logging ───────────────────────────────────────────────────────────
    print_section("LOGGING TEST")
    logger.info("Core self-test: INFO message")
    logger.warning("Core self-test: WARNING message")
    logger.debug("Core self-test: DEBUG message (file only)")
    audit_rows = db.query(
        "SELECT COUNT(*) as cnt FROM audit_log WHERE log_time >= ?",
        ((now_ist() - timedelta(minutes=1)).isoformat(),)
    )
    print(f"  Audit log entries written: {audit_rows[0]['cnt'] if audit_rows else 0}")

    # ── Helper Functions ──────────────────────────────────────────────────
    print_section("HELPER FUNCTIONS TEST")
    ts_test = now_ist()
    parsed  = parse_ist_timestamp(ts_test.isoformat())
    print(f"  now_ist():              {ts_test}")
    print(f"  today_ist():            {today_ist()}")
    print(f"  parse_ist_timestamp():  {parsed}")
    print(f"  IST timezone:           {IST}")

    # ── Trade Console Report (v7) ────────────────────────────────────
    # One closed and one open trade, written straight into the scratch
    # book, then rendered. This is the block both engines print on every
    # cycle, so its shape is asserted rather than eyeballed.
    print_section("TRADE CONSOLE REPORT TEST")
    import contextlib as _ctxlib
    import io as _io

    _td = today_ist().isoformat()
    _chain = {
        25600.0: {"call": {"bid": 11.90, "ask": 12.10, "ltp": 12.00},
                  "put":  {"bid": 4.00,  "ask": 4.20,  "ltp": 4.10}},
        25750.0: {"call": {"bid": 2.90,  "ask": 3.10,  "ltp": 3.00},
                  "put":  {"bid": 1.00,  "ask": 1.20,  "ltp": 1.10}},
    }
    db.insert("positions", {
        "position_id": "selftest-closed", "trading_date": _td,
        "strategy_name": "BEAR_CALL_SPREAD", "strategy_type": "SELL",
        "entry_time": f"{_td}T12:03:00", "exit_time": f"{_td}T13:32:00",
        "entry_credit": 14.05, "gross_credit": 14.05,
        "entry_costs_rupees": 55.0, "exit_costs_rupees": 52.0,
        "exit_premium": 9.00, "exit_reason": "gamma_window_derisk_1330",
        "gross_pnl_rupees": 1306.5, "net_pnl_rupees": 1199.5,
        "final_lots": 4, "estimated_margin": 19000.0, "total_max_risk": 8000.0,
        "status": "CLOSED",
    })
    db.insert("positions", {
        "position_id": "selftest-open", "trading_date": _td,
        "strategy_name": "IRON_CONDOR", "strategy_type": "SELL",
        "entry_time": f"{_td}T13:40:00",
        "entry_credit": 5.00, "gross_credit": 5.20,
        "entry_costs_rupees": 60.0, "final_lots": 2,
        "estimated_margin": 15000.0, "total_max_risk": 6000.0,
        "status": "OPEN",
    })
    for _row in (
        ("selftest-closed", 25600.0, "call", "SELL", 4, 19.07, 12.00, "CLOSED"),
        ("selftest-closed", 25750.0, "call", "BUY",  4, 5.02,  3.00, "CLOSED"),
        ("selftest-open",   25600.0, "call", "SELL", 2, 11.00, None,  "OPEN"),
        ("selftest-open",   25750.0, "put",  "BUY",  2, 1.10,  None,  "OPEN"),
    ):
        db.insert("position_legs", {
            "position_id": _row[0], "strike": _row[1], "option_type": _row[2],
            "action": _row[3], "qty": _row[4] * config.lot_size,
            "entry_price": _row[5], "exit_price": _row[6], "leg_status": _row[7],
        })

    reporter = TradeConsoleReporter(db, config, logger, source="SELFTEST")
    _buf = _io.StringIO()
    with _ctxlib.redirect_stdout(_buf):
        _printed = reporter.report_cycle(
            trading_date=_td, chain=_chain, as_of=now_ist()
        )
    _text = _buf.getvalue()
    assert _printed == 2, f"expected 2 trade blocks, got {_printed}"
    for _frag in (
        TRADE_REPORT_RULE, TRADE_REPORT_SUB, "Trade-1", "Trade-2",
        "Strategy: BEAR_CALL_SPREAD", "Strategy: IRON_CONDOR",
        "Trade Start Data: time: 12:03",
        "Sold: 4 lot of CE with premium: 19.07 at strike: 25600",
        "Bought: 4 lot of CE with premium: 5.02 at strike: 25750",
        "Trade End Data: time: 13:32",
        "Bought: 4 lot of CE with premium: 12.00 at strike: 25600",
        "Closed - gamma_window_derisk_1330",
        "Position Status: Close", "Position Status: Open",
        "Bought: 2 lot of PE with premium: 1.10 at strike: 25750",
        "Sold: 2 lot of PE with premium: 1.00 at strike: 25750",
        "Total Investment: Rs", "Total Profit: Rs",
    ):
        assert _frag in _text, f"trade report is missing {_frag!r}"
    # the open trade is marked to what closing it would cost, not to the mid
    _open_block = _text.split("Trade-2", 1)[1]
    assert "Bought: 2 lot of CE with premium: 12.10" in _open_block, \
        "open trade must be marked at the ask (liquidation), not the mid"
    assert "unrealised" in _open_block and "realised" in _text
    print(_text.rstrip())
    print("  [OK] Trade console report renders an open and a closed trade")

    db.close()
    print_section("SELF-TEST COMPLETE", char="#")
    print(f"  Database: {db.db_path}")
    print(f"  Log file: {config.log_dir / 'nifty_algo_audit.log'}")
    print()


if __name__ == "__main__":
    _self_test()
