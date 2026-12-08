# readings_board.py
# Live console board for main.py: one easy-to-scan row per reading.
#
#   Time | Price | Regime verdict | Confidence | Price label | ADX | Tape | Engine said
#
# - The console shows the last N *changes* of state (a row is added only when
#   the verdict / confidence / label / tape / engine-said text changes), with
#   how long each state lasted, plus the current reading marked ">>".
# - Every cycle is also appended to logs/readings/readings_<date>.csv with the
#   raw engine reason, for study after the session.
# - Display only: nothing here feeds back into trading decisions. Every error
#   is swallowed so the board can never break a trading cycle.

from __future__ import annotations

import csv
import math
import re
from pathlib import Path
from typing import List, Optional, Tuple

from session_trend import SessionTrend

# (token in raw reason, plain-English text). First match wins, so specific
# tokens come before generic ones. "{n}" / "{m}" are filled from numbers in
# the matched reason fragment.
_EXPLAIN: Tuple[Tuple[str, str], ...] = (
    # ── long (momentum) gate refusals ──
    ("bootstrap_momentum_protect_banked_day", "Day already green - protecting profit"),
    ("bootstrap_momentum_adx_0_", "Trend meter (ADX) not ready yet"),
    ("bootstrap_momentum_adx_", "Trend too weak (ADX {n} < {m})"),
    ("bootstrap_momentum_iv_crushing", "Option IV collapsing - buying premium refused"),
    ("bootstrap_momentum_iv_declining", "Option IV falling - buying premium refused"),
    ("momentum_needs_trend_got_", "No trend - market label is {w}"),
    ("momentum_skipped_two_way", "Two-way market (both sides tested) - waiting"),
    ("momentum_skipped_fade_owns_book", "Price at an extreme likely to reverse - no chase"),
    ("momentum_skipped_put_vs_bull", "Put against a bullish regime - skipped"),
    ("momentum_skipped_call_vs_bear", "Call against a bearish regime - skipped"),
    ("momentum_late_adx_immature", "Trend meter (ADX) still warming up"),
    ("momentum_adx_immature", "Trend meter (ADX) still warming up"),
    ("momentum_adx_", "Trend too weak (ADX {n} below {m})"),
    ("momentum_exhausted_adx", "Trend fading (ADX {n} < {m})"),
    ("momentum_daily_limit_reached", "Today's long trade already taken"),
    ("momentum_afternoon_no_strong_continuation", "Afternoon without a strong trend - no new long"),
    ("momentum_spent_chase", "Move already near the day's extreme - don't chase"),
    ("momentum_spent_crush", "Move spent and IV falling - don't chase"),
    ("momentum_spent_move_extreme", "Day's expected move already used up"),
    ("momentum_no_call_spent_day_used", "Upside already used up ({n}% of expected move) - no call"),
    ("momentum_no_put_spent_day_used", "Downside already used up ({n}% of expected move) - no put"),
    ("momentum_no_call_under", "Sell-premium regime with upside spent - no call"),
    ("momentum_no_put_under", "Sell-premium regime with downside spent - no put"),
    ("momentum_put_not_through_or_low", "Put needs price below opening-range low"),
    ("momentum_call_not_through_or_high", "Call needs price above opening-range high"),
    ("momentum_call_at_or_below_vwap", "Call refused - price not above VWAP"),
    ("momentum_put_at_or_above_vwap", "Put refused - price not below VWAP"),
    ("momentum_dte_", "Expiry too far for longs (DTE {n})"),
    ("momentum_vix_gap", "VIX gapped at the open - longs blocked"),
    ("momentum_spot_velocity_too_fast", "Price moving too fast - waiting for calmer entry"),
    ("momentum_confidence_", "Regime confidence too low for a long"),
    ("momentum_wide_or_no_debit", "Wide opening range - no long yet"),
    ("momentum_wide_or_call_needs_confirmed_tape",
     "Call needs confirmation (tape TREND_ON, STRONG label or higher ADX)"),
    ("momentum_trend_rolled_over", "Trend has rolled over - price gave back 35%+ of the expected move from its extreme"),
    ("momentum_no_call_near_expiry", "Near expiry, quiet IV - call needs a confirmed trend"),
    ("order_route_blocked", "Orders blocked - server IP is not the Upstox static IP (VPN on?)"),
    ("momentum_early_needs_strong_or_break", "Early session - needs strong trend + range break"),
    ("momentum_wait_spike_low", "Opening-spike low - waiting until 13:00"),
    ("momentum_only_", "Too close to the hard exit for a new long"),
    ("momentum_past_entry_window", "Long entry window closed"),
    ("momentum_event_", "Event day - needs stronger confirmation"),
    ("momentum_straddle_expanding", "Straddle expanding - waiting"),
    # ── sell-side "danger" refusals that also block longs ──
    ("dump_risk", "Near day high - dump risk, no long"),
    ("bounce_risk", "Near day low - bounce risk, no long"),
    ("weekly_morning_standaside", "Far-expiry morning - standing aside"),
    ("0dte_before_1230_standaside", "Expiry day - standing aside before 12:30"),
    ("open_spike_wait", "Waiting for the opening spike to resolve"),
    ("morning_needs_held_break", "Wide morning - waiting for a held breakout"),
    ("knife", "Falling-knife risk - standing aside"),
    ("choppy_market", "Choppy market - standing aside"),
    ("auction_chaos", "Chaotic two-way tape - standing aside"),
    ("session_range_spent", "Day's range already spent"),
    ("or_not_established", "Opening range not established yet"),
    # ── session / execution states ──
    ("green_day_lock", "Day's profit locked - no new trades"),
    ("loss_day_lock", "Loss lock - no new trades today"),
    ("max_concurrent_positions_reached", "Position already open"),
    ("long_reward_risk_", "Reward/risk too low ({n} < {m})"),
    ("long_fixed_lots_", "Fixed lot size would breach the daily loss cap"),
    ("long_only_credit_not_tradeable", "Regime prefers a credit spread - long not qualified"),
    ("waiting_for_0dte", "Expiry day - waiting for new series"),
    ("feed_stale", "Market feed stale - not trading"),
)


def _nums(s: str) -> List[str]:
    return re.findall(r"\d+(?:\.\d+)?", s)


def explain(raw: str) -> str:
    """Plain-English one-liner for an engine NO_TRADE / NO_GO reason.

    In long-only mode the decisive part is usually the momentum refusal, so
    that fragment is explained first when present.
    """
    raw = str(raw or "")
    if not raw:
        return ""
    frags: List[str] = []
    if "momentum_refused:" in raw:
        frags.append(raw.split("momentum_refused:", 1)[1])
    frags.append(raw)
    for frag in frags:
        low = frag.lower()
        for tok, text in _EXPLAIN:
            i = low.find(tok.lower())
            if i < 0:
                continue
            piece = frag[i:].split("|", 1)[0]
            n = _nums(piece)
            word = piece[len(tok):].split("_", 1)[0].split("|", 1)[0] if "{w}" in text else ""
            try:
                return text.format(
                    n=n[0] if n else "?",
                    m=n[1] if len(n) > 1 else "?",
                    w=word.upper() or "?",
                )
            except (IndexError, KeyError):
                return text
    # Unknown code: show it readably rather than hide it. Prefer the long
    # (momentum) refusal over the sell-side reason in front of it.
    head = frags[0].split("|", 1)[0]
    return head.replace("_", " ")[:70]


class ReadingsBoard:
    COLS = (
        ("Time", 8), ("Price", 9), ("Day trend", 13), ("Regime verdict", 18),
        ("Confidence", 10), ("Price label", 16), ("ADX", 13), ("Tape", 19),
        ("Engine said", 0),
    )

    def __init__(self, csv_dir: Optional[Path], enabled: bool = True,
                 history: int = 10, said_width: int = 70) -> None:
        self.enabled = bool(enabled)
        self.csv_dir = Path(csv_dir) if csv_dir else None
        self.history = max(1, int(history))
        self.said_width = int(said_width)
        self._rows: List[dict] = []   # one per state change
        self._date: Optional[str] = None
        self._trend = SessionTrend()

    # ── public ─────────────────────────────────────────────────────────
    def record(self, now, signals: dict, raw_reason: str, said: str,
               position: str = "", total_pnl: Optional[float] = None,
               session: Optional[dict] = None) -> None:
        """session: {"open": day open, "twap": session TWAP of 1-min
        closes, "vix": opening VIX} for the Day trend column."""
        if not self.enabled:
            return
        try:
            self._record(now, signals, raw_reason, said, position, total_pnl,
                         session or {})
        except Exception:
            pass

    # ── internals ──────────────────────────────────────────────────────
    @staticmethod
    def _f(v) -> Optional[float]:
        try:
            return float(v)
        except (TypeError, ValueError):
            return None

    def _record(self, now, signals, raw_reason, said, position, total_pnl,
                session):
        day = now.strftime("%Y-%m-%d")
        if day != self._date:
            self._date, self._rows = day, []
            self._trend = SessionTrend()
        t = now.strftime("%H:%M:%S")
        spot = self._f(signals.get("spot"))
        adx = self._f(signals.get("adx_15"))
        mature = bool(signals.get("adx_15_mature", False))
        # Engine reasons carry ADX rounded to 0 dp ("adx_20_lt_20" for 19.6);
        # show the live reading so it never reads "ADX 20 < 20".
        if adx is not None and said:
            said = re.sub(
                r"\(ADX \d+(?:\.\d+)? (<|below) ",
                lambda m: f"(ADX {adx:.1f} {m.group(1)} ", said, count=1,
            )
        trend, z = self._trend.update(
            spot, session.get("open"), session.get("twap"),
            session.get("vix"), t[:5],
        )
        row = {
            "time": t,
            "price": spot,
            "trend": trend,
            "z": z,
            "verdict": str(signals.get("final_regime") or "-"),
            "conf": str(signals.get("confidence_level") or "-"),
            "label": str(signals.get("price_regime") or "-"),
            "adx": adx,
            "mature": mature,
            "tape": str(signals.get("tape_state") or "-"),
            "said": said or "-",
        }
        # Numbers inside "Engine said" (ADX 12 vs 13) are not a state change.
        key = (row["trend"], row["verdict"], row["conf"], row["label"],
               row["tape"], re.sub(r"\d+(?:\.\d+)?", "#", row["said"]))
        if self._rows and self._rows[-1]["key"] == key:
            last = self._rows[-1]
            last["n"] += 1
            last["until"] = t
        else:
            row.update(key=key, n=1, until=t)
            self._rows.append(row)
            self._rows = self._rows[-self.history:]
        self._print(row, position, total_pnl)
        self._write_csv(day, row, raw_reason, position, total_pnl)

    def _fmt(self, r: dict, mark: str) -> str:
        price = f"{r['price']:,.1f}" if r["price"] is not None else "-"
        if r["adx"] is None:
            adx = "-"
        else:
            adx = f"{r['adx']:.1f}" + ("" if r["mature"] else " warming")
        said = r["said"]
        if r.get("n", 1) > 1:
            if mark == "  ":
                said = f"{said}  [x{r['n']} to {r['until'][:5]}]"
            else:
                said = f"{said}  [x{r['n']} so far, now {r['until'][:8]}]"
        trend = r.get("trend") or "-"
        if r.get("z") is not None and trend not in ("-",):
            trend = f"{trend} {r['z']:+.1f}s"
        vals = (r["time"], price, trend, r["verdict"], r["conf"], r["label"],
                adx, r["tape"], said[: self.said_width + 20])
        out = []
        for (name, w), v in zip(self.COLS, vals):
            out.append(str(v)[:w].ljust(w) if w else str(v))
        return mark + " ".join(out)

    def _print(self, cur: dict, position: str, total_pnl) -> None:
        bar = "-" * 132
        print(bar)
        print(f"  LIVE READINGS  (last {len(self._rows)} changes; '>>' = current state, since its start time)")
        print("  " + " ".join(n.ljust(w) if w else n for n, w in self.COLS))
        for r in self._rows[:-1]:
            print(self._fmt(r, "  "))
        # '>>' = the current run: Time is when this state began (not the
        # latest cycle — that read as a gap after a long run), live values
        # from this cycle, and the repeat count so far.
        run = self._rows[-1] if self._rows else cur
        live = dict(cur, time=run["time"], n=run.get("n", 1), until=cur["time"])
        print(self._fmt(live, ">>"))
        pnl = f"Rs {total_pnl:,.0f}" if total_pnl is not None else "-"
        print(f"  Position: {position or 'none'}   |   Day P&L: {pnl}")
        print("  Day trend = move from today's open in expected-daily-moves (s):"
              " UP/DOWN from +/-1.0s, back to FLAT inside +/-0.5s.")
        print(bar)

    _CSV_HEADER = [
        "time", "price", "day_trend", "day_trend_sigma", "regime_verdict",
        "confidence", "price_label", "adx", "adx_mature", "tape",
        "engine_said", "position", "day_pnl", "raw_reason",
    ]

    def _write_csv(self, day, r, raw_reason, position, total_pnl) -> None:
        if not self.csv_dir:
            return
        self.csv_dir.mkdir(parents=True, exist_ok=True)
        path = self.csv_dir / f"readings_{day}.csv"
        if path.exists():
            # A file started by an older build has different columns.
            try:
                with open(path, encoding="utf-8") as fh:
                    if "day_trend" not in fh.readline():
                        path = self.csv_dir / f"readings_{day}_b.csv"
            except OSError:
                pass
        new = not path.exists()
        with open(path, "a", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            if new:
                w.writerow(self._CSV_HEADER)
            w.writerow([
                r["time"], r["price"], r.get("trend"),
                round(r["z"], 3) if r.get("z") is not None else "",
                r["verdict"], r["conf"], r["label"],
                r["adx"], r["mature"], r["tape"], r["said"], position,
                round(total_pnl) if total_pnl is not None else "",
                raw_reason,
            ])
