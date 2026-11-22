# session_trend.py
# Broad "what kind of day is it" regime, shared by the live readings board
# (display) and the optional DAY_TREND_LANE entry route in strategy_engine.
#
# z = (price - day open) / (day open x opening VIX / 100 / sqrt(252)),
# i.e. how many "expected daily moves" price has travelled from the open.
#   FLAT -> UP   when z >= +1.0 and price is above the session TWAP
#   FLAT -> DOWN when z <= -1.0 and price is below the session TWAP
#   UP   -> FLAT when z < +0.5 or price falls 0.1 sigma below TWAP
#   DOWN -> FLAT when z > -0.5 or price rises 0.1 sigma above TWAP
# The gap between the enter (1.0) and exit (0.5) levels is what stops it
# flipping on single candles. 47-day study (2026-11-20): ~0 flips/day,
# direction held over the next 30 min 67% of the time while UP/DOWN.

from __future__ import annotations

import math
from typing import Iterable, Optional, Tuple

ENTER_SIG = 1.0
EXIT_SIG = 0.5
TWAP_BUF_SIG = 0.1
START = "09:45"


class SessionTrend:
    """Incremental state machine (one update per price reading)."""

    def __init__(self) -> None:
        self.state = "FLAT"
        self.z: Optional[float] = None

    def update(self, price, day_open, twap, vix_open, hhmm: str):
        try:
            price, day_open, twap, vix_open = (
                float(price), float(day_open), float(twap), float(vix_open))
        except (TypeError, ValueError):
            return "-", None
        if price <= 0 or day_open <= 0 or vix_open <= 0:
            return "-", None
        sig = day_open * vix_open / 100.0 / math.sqrt(252.0)
        z = (price - day_open) / sig
        self.z = z
        if hhmm < START:
            return "forming", z
        s = self.state
        if s == "FLAT":
            if z >= ENTER_SIG and price > twap:
                s = "UP"
            elif z <= -ENTER_SIG and price < twap:
                s = "DOWN"
        elif s == "UP":
            if z < EXIT_SIG or price < twap - TWAP_BUF_SIG * sig:
                s = "FLAT"
        elif s == "DOWN":
            if z > -EXIT_SIG or price > twap + TWAP_BUF_SIG * sig:
                s = "FLAT"
        self.state = s
        return s, z


def trend_from_bars(
    bars: Iterable[Tuple[str, float, float]], vix_open: float,
) -> Tuple[str, Optional[float], Optional[str]]:
    """Replay the state machine over today's 1-minute bars.

    bars: (hh:mm, open, close) from 09:15 onward, in time order.
    Returns (state, z, since) where since is the hh:mm the current UP/DOWN
    state began (None while FLAT / forming).
    """
    bars = list(bars)
    if not bars:
        return "-", None, None
    st = SessionTrend()
    day_open = float(bars[0][1])
    total = 0.0
    state, z, since = "-", None, None
    for i, (hhmm, _o, close) in enumerate(bars, 1):
        total += float(close)
        prev = st.state
        state, z = st.update(close, day_open, total / i, vix_open, hhmm)
        if state in ("UP", "DOWN") and state != prev:
            since = hhmm
        elif state not in ("UP", "DOWN"):
            since = None
    return state, z, since
