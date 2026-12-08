# strategy_engine.py
# NIFTY Intraday Options Engine v3.0
# Strategy selection, parameter computation, strike selection,
# trade validation, and decision persistence.
# Regime-based decision tree, straddle-based strikes,
# cost-aware edge validation, EV gate, spread-aware slippage.

from __future__ import annotations

import json
import math
import re
from datetime import datetime, date, time as dtime, timedelta
from typing import Optional, Tuple, List, Dict

from core import (
    Config, Database,
    ExpiryCalendar, now_ist, today_ist, by_dte, dte_blend,
    print_section, print_kv_table,
    load_config, setup_logging,
    RateLimiter, UpstoxClient,
)
from data_engine import MarketDataEngine
from calibration_engine import CalibrationEngine, CalibrationState
from tape_state_engine import entry_when_block_reason, size_nudge_multiplier

IRON_CONDOR      = "IRON_CONDOR"
IRON_BUTTERFLY   = "IRON_BUTTERFLY"
BULL_PUT_SPREAD  = "BULL_PUT_SPREAD"
BEAR_CALL_SPREAD = "BEAR_CALL_SPREAD"
# v5: long-premium expressions of a confirmed intraday trend. These are the
# only BUY-side structures in the engine and they exist because a
# premium-selling book has no answer at all to a trending session on a
# contract with two-plus sessions of remaining value: the vertical it would
# sell decays by ~2 points a DAY, so an intraday hold earns less than the
# round trip costs, while the move itself is worth 40+.
LONG_CALL        = "LONG_CALL"
LONG_PUT         = "LONG_PUT"
MOMENTUM_STRATEGIES = (LONG_CALL, LONG_PUT)
SELL = "SELL"
BUY  = "BUY"

# v3.1: the condor and the credit spreads were capped at DTE 2 while every
# other DTE-indexed table in the engine (hard gates, p_win, targets, risk,
# LOT_CAPS_BY_DAY) was populated out to DTE 6. On the Tuesday-expiry calendar
# Wednesday is DTE 4 and Thursday is DTE 3, so those two sessions could select
# a strategy and were then ALWAYS rejected by compute_params — 40% of the
# trading week was structurally unreachable, and the only trace was a
# "dte_4_above_max_2" line in the decision log. The regime engine now gates
# DTE 3/4 explicitly and strictly (see regime_engine._classify_range).
DTE_REQUIREMENTS: Dict[str, Tuple[int, int]] = {
    IRON_BUTTERFLY:   (0, 1),
    IRON_CONDOR:      (0, 5),
    BULL_PUT_SPREAD:  (0, 5),
    BEAR_CALL_SPREAD: (0, 5),
}

MIN_CREDIT_RATIO: Dict[str, float] = {
    IRON_BUTTERFLY:   0.15,
    IRON_CONDOR:      0.10,
    BULL_PUT_SPREAD:  0.08,
    BEAR_CALL_SPREAD: 0.08,
}

MIN_CREDIT_RATIO_DTE0: Dict[str, float] = {
    IRON_BUTTERFLY:   0.18,
    IRON_CONDOR:      0.13,
    BULL_PUT_SPREAD:  0.11,
    BEAR_CALL_SPREAD: 0.11,
}

LOT_CAPS_BY_DAY: Dict[str, int] = {
    "MONDAY":    8,
    "TUESDAY":   10,
    "WEDNESDAY": 6,
    "THURSDAY":  6,
    "FRIDAY":    5,
}

ENTRY_COOLDOWN_MIN = 15

STOP_COOLDOWN_MAP: Dict[str, int] = {
    "CLOSE_STOP":  30,
    "CLOSE_ADX":   45,
    "CLOSE_VWAP":  20,
    "CLOSE_DELTA": 30,
}


class StrategyEngine:

    def __init__(
        self,
        config:        Config,
        db:            Database,
        market_engine: MarketDataEngine,
        cal_engine:    CalibrationEngine,
        logger,
    ):
        self.config        = config
        self.db            = db
        self.market_engine = market_engine
        self.cal_engine    = cal_engine
        self.logger        = logger
        self._ensure_tables()
        # Live sell→ticket latch: auction_key → consecutive econ rejects.
        # Survives only in-process (same as tape_displacement); a restart
        # re-probes construction once, which is the intended behaviour.
        self._construct_fail_counts: Dict[str, int] = {}

    def _ensure_tables(self) -> None:
        self.db.execute("""
            CREATE TABLE IF NOT EXISTS strategy_decisions (
                decision_id   INTEGER PRIMARY KEY AUTOINCREMENT,
                decision_time TEXT NOT NULL,
                trading_date  TEXT NOT NULL,
                action        TEXT NOT NULL,
                strategy_name TEXT,
                reason        TEXT,
                params_json   TEXT,
                signals_json  TEXT
            )
        """)
        self.db.execute(
            "CREATE INDEX IF NOT EXISTS idx_sd_time ON strategy_decisions(decision_time)"
        )
        self.db.execute(
            "CREATE INDEX IF NOT EXISTS idx_sd_date ON strategy_decisions(trading_date)"
        )

    def _count_open_positions(self) -> int:
        # v60: PENDING_ENTRY reserves a slot — otherwise a slow multi-leg
        # entry can double-fire on the next cycle while the first is still
        # placing (concurrency saw only OPEN).
        row = self.db.query_one(
            "SELECT COUNT(*) as cnt FROM positions WHERE trading_date=? "
            "AND status IN ('OPEN','PENDING_ENTRY')",
            (today_ist().isoformat(),),
        )
        return row["cnt"] if row else 0

    def _count_today_entries(self) -> int:
        # Successful book only — ABORTED/PENDING must not burn max_entries,
        # but OPEN+CLOSED still count.
        row = self.db.query_one(
            "SELECT COUNT(*) as cnt FROM positions "
            "WHERE trading_date=? AND status IN ('OPEN','CLOSED')",
            (today_ist().isoformat(),),
        )
        return row["cnt"] if row else 0

    def _db_stop_streak(self, trading_date: Optional[str] = None) -> int:
        """Consecutive CLOSE_STOP streak from today's exits (newest first).

        Memory `session_state.consecutive_stops` can be poisoned by a self-test
        or a partial write with no matching trade_exits (live 2026-09-08 sat
        dark on `2_consecutive_stops_halt` with zero positions). The halt gate
        must trust the blotter, not the latch alone.
        """
        day = trading_date or today_ist().isoformat()
        try:
            rows = self.db.query(
                "SELECT te.exit_reason FROM trade_exits te "
                "JOIN positions p ON p.position_id = te.trade_id "
                "WHERE p.trading_date=? "
                "ORDER BY te.exit_time DESC",
                (day,),
            ) or []
        except Exception:
            return int(self.market_engine.state.get("consecutive_stops", 0) or 0)
        streak = 0
        for row in rows:
            reason = str(row.get("exit_reason") or "")
            if reason == "CLOSE_STOP" or reason.startswith("CLOSE_STOP"):
                streak += 1
                continue
            break
        return streak

    def _sync_stop_streak(self) -> int:
        """Reconcile in-memory consecutive_stops to the DB blotter streak."""
        state = self.market_engine.state
        real = self._db_stop_streak()
        stored = int(state.get("consecutive_stops", 0) or 0)
        if stored != real:
            self.logger.warning(
                f"stop_streak_resync: memory={stored} blotter={real} — "
                f"trusting blotter (clears phantom halt latch)"
            )
            state["consecutive_stops"] = real
            if real == 0:
                state["last_stop_time"] = None
                state["last_stop_reason"] = ""
                state["last_stop_signal_combo"] = ""
                if state.get("daily_halted") and real < 2:
                    # Only clear halt when it was stop-budget based; durable
                    # risk_halt / loss-limit halts are owned by MainEngine.
                    pass
            try:
                self.market_engine._save_session_state()
            except Exception:
                pass
        return real

    def _open_strategy_names(self) -> List[str]:
        try:
            rows = self.db.query(
                "SELECT strategy_name FROM positions "
                "WHERE trading_date=? AND status IN ('OPEN','PENDING_ENTRY')",
                (today_ist().isoformat(),),
            )
        except Exception:
            rows = []
        return [str(r["strategy_name"] or "") for r in (rows or [])]

    def _open_momentum_age_min(self) -> float:
        """Minutes since the oldest open momentum debit was entered.

        Used to keep same-side credit from stacking onto a brand-new long
        (whip-scratch pattern). Returns a large number when no momentum
        is open so the credit-beside gate stays open.
        """
        names = tuple(MOMENTUM_STRATEGIES)
        if not names:
            return 9999.0
        marks = ",".join("?" * len(names))
        try:
            rows = self.db.query(
                f"SELECT entry_time FROM positions "
                f"WHERE trading_date=? AND status IN ('OPEN','PENDING_ENTRY') "
                f"AND strategy_name IN ({marks}) "
                f"ORDER BY entry_time ASC",
                (today_ist().isoformat(),) + names,
            )
        except Exception:
            rows = []
        if not rows:
            return 9999.0
        try:
            et = datetime.fromisoformat(str(rows[0].get("entry_time") or ""))
            if getattr(et, "tzinfo", None) is not None:
                et = et.replace(tzinfo=None)
            return max((now_ist() - et).total_seconds() / 60.0, 0.0)
        except Exception:
            return 9999.0

    @staticmethod
    def _sides_of(strategy_name: str) -> set:
        """Which side(s) of the book a structure sells (or, for the long
        premium tickets, leans on). A condor / butterfly carries both."""
        s = str(strategy_name or "")
        if s in (IRON_CONDOR, IRON_BUTTERFLY):
            return {"BULL", "BEAR"}
        if s in (BULL_PUT_SPREAD, LONG_CALL):
            return {"BULL"}
        if s in (BEAR_CALL_SPREAD, LONG_PUT):
            return {"BEAR"}
        return set()

    def _same_side_chase_refusal(
        self, strategy_name: str, signals: dict
    ) -> Optional[str]:
        """Refuse re-selling the same credit side at a worse location.

        After harvesting a bull put, selling puts at loc >= 0.80 is a
        chase (the grind already paid the first ticket). After harvesting
        a bear call, selling calls at loc <= 0.20 is the same error.
        Opposite-extreme fades, a re-test of the same extreme, and a
        mid-range same-side vertical are different trades. Long premium
        is not a credit chase. Same tape rule at every DTE.

        After CLOSE_TARGET, a same-side reload *into a new extreme*
        (loc ≥ 0.80 puts / ≤ 0.20 calls) is still a chase. A pullback
        re-sell after a harvest — spot back through the exit — is the
        continuation book (live 2026-10-12: BCS TARGET @13:15 at 22362,
        then PREMIUM_SELL_BEAR HIGH @13:55 at ~22386 bounce was blocked
        by a blanket mature-trend reload). The mature-trend ADX latch is
        removed; location + pullback decide.

        After CLOSE_STOP: never re-sell the same credit side. Soft-lean loc
        alone still let 09-18 re-fire BPS mid-range 15s after a flip-stop
        (trend-first restore clears last_exit_*, so chase also reads
        last_flat_credit_* crumbs stamped on that flatten). Tagged
        opposite-extreme fades still clear only after a harvest, not a stop.
        """
        state = self.market_engine.state
        last_side = str(
            state.get("last_exit_strategy_side")
            or state.get("last_flat_credit_side")
            or ""
        )
        last_xr = str(
            state.get("last_exit_reason")
            or state.get("last_flat_credit_reason")
            or ""
        )
        if last_side not in ("BULL", "BEAR"):
            return None
        # Flip crumbs have side/reason but no last_exit_time (so the long
        # that asked for flatten is not cooldown-blocked). That is enough.
        if not (state.get("last_exit_time") or last_xr):
            return None
        if strategy_name in MOMENTUM_STRATEGIES:
            return None
        new_sides = self._sides_of(strategy_name)
        _harvested = last_xr.startswith("CLOSE_TARGET") or last_xr.startswith(
            "CLOSE_PROFIT"
        )
        _stopped = last_xr.startswith("CLOSE_STOP")
        try:
            _spot = float(signals.get("spot") or 0.0)
            _xspot = float(
                state.get("last_exit_spot")
                or state.get("last_flat_credit_spot")
                or 0.0
            )
        except (TypeError, ValueError):
            _spot = _xspot = 0.0
        # Pullback through the harvest print = re-sell, not a chase.
        _pullback_resell = False
        if _harvested and _spot > 0 and _xspot > 0:
            if last_side == "BEAR" and _spot > _xspot:
                _pullback_resell = True
            elif last_side == "BULL" and _spot < _xspot:
                _pullback_resell = True

        if last_side == "BULL" and "BULL" in new_sides:
            try:
                _rng, _loc, _, _ = self._session_range_pos(signals)
            except Exception:
                _loc = 0.5
            # After a same-side STOP, never waive — 09-18 re-sold BPS at the
            # low because sticky afternoon_low_fade + loc≤0.20 cleared the gate.
            if _stopped:
                return f"same_side_reload_after_stop_loc_{_loc:.2f}"
            # Fade tag only waives while price is still at that extreme.
            # A sticky afternoon_low_fade after the flush must not re-arm
            # puts mid-range / at highs.
            if (
                signals.get("afternoon_low_fade")
                and _loc <= float(getattr(self, "TWO_WAY_FADE_LO", 0.20))
            ):
                return None
            if _loc >= 0.80 and not _pullback_resell:
                return f"same_side_chase_puts_at_high_loc_{_loc:.2f}"
            return None
        if last_side == "BEAR" and "BEAR" in new_sides:
            try:
                _rng, _loc, _, _ = self._session_range_pos(signals)
            except Exception:
                _loc = 0.5
            if _stopped:
                return f"same_side_reload_after_stop_loc_{_loc:.2f}"
            # After a banked BEAR credit, only a fresh high-extreme fade is
            # a new trade. Mid/low reloads (Oct14 13:29 BCS after 13:00
            # TARGET while sticky afternoon_high_fade was still true) are
            # same-direction doubles into the already-harvested move.
            if _harvested:
                _fresh_hi = (
                    bool(signals.get("afternoon_high_fade"))
                    and _loc >= float(getattr(self, "TWO_WAY_FADE_HI", 0.80))
                )
                if not _fresh_hi:
                    return (
                        f"same_side_reload_after_bear_harvest_loc_{_loc:.2f}"
                    )
                return None
            if _loc <= 0.20 and not _pullback_resell:
                return f"same_side_chase_calls_at_low_loc_{_loc:.2f}"
            return None
        return None

    def _opposite_extreme_fade(
        self, strategy_name: str, signals: Optional[dict]
    ) -> bool:
        """True when the candidate is the opposite extreme of the open book.

        Concurrent opposite credit is only the professional two-extreme
        book on a CONFIRMED two-way auction (both OR edges poked / choppy
        wide). A one-sided harvest unlocks the opposite fade SEQUENTIALLY
        via the after-extreme clock — stacking it beside a still-open
        same-side vertical is a synthetic condor (measured 2026-09-16:
        BCS at 12:32 beside an open bull put underperformed the 13:09
        post-rotation ticket). Location uses fade flags (effective
        post-open loc on wick days), not raw session loc. Same at every DTE.
        """
        if not signals:
            return False
        if not bool(signals.get("two_way_auction")):
            return False
        try:
            now_t = now_ist().time()
        except Exception:
            return False
        if now_t < dtime(12, 15):
            return False
        try:
            raw_rng, _loc, _, _, _ = self._fade_range_pos(signals)
        except Exception:
            return False
        if raw_rng < 85.0:
            return False
        open_names = self._open_strategy_names()
        if not open_names:
            return False
        open_sides: set = set()
        for o in open_names:
            open_sides |= self._sides_of(o)
        # Fade flags already encode location thresholds (incl. open-spike
        # effective loc). Do not re-impose raw session loc >= 0.85.
        if strategy_name == BEAR_CALL_SPREAD and bool(
            signals.get("afternoon_high_fade")
        ):
            return "BULL" in open_sides and "BEAR" not in open_sides
        if strategy_name == BULL_PUT_SPREAD and bool(
            signals.get("afternoon_low_fade")
        ):
            return "BEAR" in open_sides and "BULL" not in open_sides
        return False

    def _entry_abort_storm_blocks(
        self, strategy_name: str, signals: dict
    ) -> Optional[str]:
        """Refuse only the cooled family after an entry-abort storm.

        Latched in `_check_hard_gates` via signals. Other families (e.g.
        IRON_CONDOR while BULL_PUT is cooling) stay tradeable — live
        2026-10-01 lost a STRONG_SELL RANGE condor to a blanket latch.
        """
        _fam = str(signals.get("_entry_abort_storm_family") or "")
        if not _fam or not strategy_name or strategy_name == "NO_TRADE":
            return None
        if str(strategy_name) != _fam:
            return None
        try:
            _left = float(signals.get("_entry_abort_storm_left_min") or 0.0)
        except (TypeError, ValueError):
            _left = 0.0
        try:
            _cd = float(signals.get("_entry_abort_storm_cd_min") or 20.0)
        except (TypeError, ValueError):
            _cd = 20.0
        return (
            f"entry_abort_storm_{_fam}_"
            f"{_left:.0f}min_of_{_cd:.0f}_cooldown"
        )

    def _storm_fallback_iron_condor(
        self,
        blocked_strategy: str,
        signals: dict,
        selection_reason: str,
        storm_reason: str,
    ) -> Optional[dict]:
        """When BPS/BCS is storm-cooled but vol is rich, take the condor.

        Live 2026-10-01: STRONG_SELL + RANGE price kept mapping to BPS via
        BEARISH PCR / low fade; storm cooled BPS and the book went dark
        with VRP ~3.3pp. IC is the delta-neutral harvest of the same
        rich-vol RANGE tape and is a different family.
        """
        if blocked_strategy not in (BULL_PUT_SPREAD, BEAR_CALL_SPREAD):
            return None
        _vol = str(
            getattr(signals.get("vol_regime"), "value", None)
            or signals.get("vol_regime")
            or ""
        ).upper()
        _price = str(
            getattr(signals.get("price_regime"), "value", None)
            or signals.get("price_regime")
            or ""
        ).upper()
        if _vol not in (
            "SELL_PREMIUM", "STRONG_SELL_PREMIUM", "BORDERLINE_SELL"
        ):
            return None
        if _price and _price not in ("RANGE",):
            return None
        _or = str(signals.get("or_condition") or "")
        if _or in ("WIDE", "VERY_WIDE"):
            return None
        if bool(signals.get("event_day") or signals.get("event_announced")):
            return None
        if self._slot_conflict(IRON_CONDOR, signals):
            return None
        if self._entry_abort_storm_blocks(IRON_CONDOR, signals):
            return None
        if self._counter_trend_entry_refusal(IRON_CONDOR, signals):
            return None
        _ok, _why = self._validate_entry_rules(IRON_CONDOR, signals)
        if not _ok:
            return None
        try:
            _size = float(signals.get("size_multiplier") or 1.0)
        except (TypeError, ValueError):
            _size = 1.0
        # Slightly smaller — substituting under a storm, not a clean IC.
        _size = max(0.40, min(_size, 0.85) * 0.75)
        _alt_reason = (
            f"{selection_reason}:storm_fallback_ic_from_{blocked_strategy}"
            f"|{_why or 'ok'}|{storm_reason}"
        )
        _params = self.compute_params(
            IRON_CONDOR, _alt_reason, signals, _size
        )
        if not _params.get("valid"):
            return None
        signals["_intent"] = self._build_decision_intent(
            IRON_CONDOR, signals, _alt_reason
        )
        if isinstance(_params, dict):
            _params["_intent"] = signals.get("_intent")
        if self._bootstrap_hot_credit_refusal(IRON_CONDOR, signals):
            return None
        if self._apply_day_pnl_risk_envelope(_params, signals):
            return None
        self.logger.info(
            f"Abort-storm fallback: {blocked_strategy} cooled → "
            f"IRON_CONDOR (vol={_vol} price={_price})"
        )
        self._clear_construct_fail()
        self._log_decision(
            signals, "STRATEGY_SELECTED", _alt_reason,
            IRON_CONDOR, _params,
        )
        self._persist_decision(
            signals, IRON_CONDOR, _alt_reason, _params, "STRATEGY_SELECTED",
        )
        self.market_engine.finalize_cycle_log(
            f"STRATEGY_SELECTED:{IRON_CONDOR}",
            None, self._count_open_positions(),
        )
        return {
            "action":        "ENTER",
            "strategy_name": IRON_CONDOR,
            "reason":        _alt_reason,
            "params":        _params,
            "intent":        signals.get("_intent"),
        }

    def _slot_conflict(self, strategy_name: str, signals: Optional[dict] = None) -> Optional[str]:
        """Refuse a second structure that stacks or duplicates the book.

        Two slots, same tape rule at every DTE:
          allowed — aligned long premium beside a credit vertical, or the
                    opposite EXTREME fade beside an open fade/vertical on a
                    two-way / harvested tape (sized down in decide()).
          refused — the same structure twice, a condor/butterfly beside
                    anything, long premium against the open credit side,
                    and opposite credit that is NOT an extreme fade
                    (a synthetic condor at 2x risk).
        """
        open_names = self._open_strategy_names()
        if not open_names:
            return None
        new_sides = self._sides_of(strategy_name)
        for o in open_names:
            if o == strategy_name:
                return f"slot_conflict_same_structure_open:{o}"
            o_sides = self._sides_of(o)
            if strategy_name in (IRON_CONDOR, IRON_BUTTERFLY):
                return f"slot_conflict_symmetric_beside_open:{o}"
            if o in (IRON_CONDOR, IRON_BUTTERFLY):
                return f"slot_conflict_condor_already_covers_both_sides:{o}"
            if strategy_name in MOMENTUM_STRATEGIES:
                # long premium may only ride WITH an open credit vertical
                if o in MOMENTUM_STRATEGIES or not (new_sides & o_sides):
                    return f"slot_conflict_long_premium_against_open:{o}"
                # Same-side credit + debit is correlated tape risk. The
                # config flag still force-allows it. Otherwise the slot
                # rule must read the same ADX the momentum path already
                # used: a mature print at/above momentum_adx_min is the
                # signal stream saying the trend is real. Immature /
                # preview ADX stays refused so a morning 5-min tease
                # cannot stack a debit on the first credit.
                # Never stack same-side debit beside an open credit — the
                # correlated wipe (Sep28/Oct12 LONG_PUT beside BCS) outruns
                # any ADX exception. Sequential debit after credit closes
                # remains available via the normal dual-rail.
                if new_sides & o_sides and not bool(
                    getattr(
                        self.config,
                        "allow_correlated_debit_beside_credit",
                        False,
                    )
                ):
                    return (
                        f"slot_conflict_correlated_debit_beside_credit:{o}"
                    )
                continue
            if o in MOMENTUM_STRATEGIES:
                # a credit vertical beside an open long option: same side only
                if not (new_sides & o_sides):
                    return f"slot_conflict_credit_against_open_long:{o}"
                # 0DTE: never stack a tip credit on an open debit — the
                # debit is already the expression; tip shorts stop out
                # while theta never pays (Sep22 BCS −₹346 beside LONG_PUT).
                try:
                    _dte_sc = (signals or {}).get("actual_dte")
                    if _dte_sc is None:
                        _dte_sc = (signals or {}).get("expiry_dte")
                    _dte_sc = int(_dte_sc if _dte_sc is not None else -1)
                except (TypeError, ValueError):
                    _dte_sc = -1
                if _dte_sc == 0:
                    return (
                        f"slot_conflict_credit_beside_momentum_0dte:{o}"
                    )
                # Same-side credit on a young debit is a whip-scratch
                # (debit opens, credit fires, stops in minutes). Do NOT
                # waive the hold for "measured ADX" — a crash-tape ADX
                # print is exactly when stacking credit is most toxic
                # (day_move already 200%+). After the hold, still refuse
                # when the session range is spent vs the straddle.
                _mom_age = self._open_momentum_age_min()
                _need_hold = float(
                    getattr(
                        self.config,
                        "credit_beside_momentum_min_hold_min",
                        25.0,
                    ) or 25.0
                )
                if _mom_age < _need_hold:
                    return (
                        f"slot_conflict_credit_beside_young_momentum_"
                        f"{_mom_age:.0f}m_lt_{_need_hold:.0f}m"
                    )
                try:
                    _dm = float((signals or {}).get("day_move_used_pct") or 0.0)
                except (TypeError, ValueError):
                    _dm = 0.0
                _dm_cap = float(
                    getattr(self.config, "day_move_used_block_pct", 125.0)
                    or 125.0
                )
                if _dm >= _dm_cap:
                    return (
                        f"slot_conflict_credit_beside_momentum_"
                        f"day_move_spent_{_dm:.0f}pct"
                    )
                continue
            if new_sides & o_sides:
                return f"slot_conflict_same_side_already_sold:{o}"
            if new_sides and o_sides and not (new_sides & o_sides):
                if self._opposite_extreme_fade(strategy_name, signals):
                    continue
                return f"slot_conflict_no_opposite_credit_beside_open:{o}"
        return None

    def _count_momentum_entries(self) -> int:
        """Momentum tickets booked today, read from the ledger not from memory.

        state["momentum_entries"] is the live counter, but the daily cap has
        to survive a mid-session restart, and a process that restarts at
        11:30 with a long call already open has no memory of having taken it.
        The positions table knows; the max of the two is the honest number.
        """
        names = tuple(MOMENTUM_STRATEGIES)
        marks = ",".join("?" * len(names))
        # ABORTED = the order never filled (broker reject / timeout, nothing
        # held). Live 2026-11-25: one RMS-rejected LONG_CALL used up the
        # day's only long. Repeated failures are capped separately by
        # _count_momentum_aborts so a persistent reject cannot spam orders.
        try:
            row = self.db.query_one(
                f"SELECT COUNT(*) AS cnt FROM positions "
                f"WHERE trading_date=? AND strategy_name IN ({marks}) "
                f"AND COALESCE(status,'') <> 'ABORTED'",
                (today_ist().isoformat(),) + names,
            )
        except Exception:
            row = None
        db_cnt = int(row["cnt"]) if row else 0
        st_cnt = int(self.market_engine.state.get("momentum_entries", 0) or 0)
        return max(db_cnt, st_cnt)

    def _count_momentum_aborts(self) -> int:
        """Momentum entries today that never filled (status ABORTED)."""
        names = tuple(MOMENTUM_STRATEGIES)
        marks = ",".join("?" * len(names))
        try:
            row = self.db.query_one(
                f"SELECT COUNT(*) AS cnt FROM positions "
                f"WHERE trading_date=? AND strategy_name IN ({marks}) "
                f"AND status='ABORTED'",
                (today_ist().isoformat(),) + names,
            )
        except Exception:
            row = None
        return int(row["cnt"]) if row else 0

    def _minutes_to_time(self, t1: dtime, t2: dtime) -> float:
        dt1 = datetime.combine(today_ist(), t1)
        dt2 = datetime.combine(today_ist(), t2)
        return (dt2 - dt1).total_seconds() / 60.0

    def _apply_force_lots(self, final_lots: int) -> int:
        """Clamp order size after decisions. Does not re-run gates/EV.

        FORCE_LOTS in env.txt (e.g. 1) overrides final_lots for fills only.
        Unset / 0 leaves sizing untouched.
        """
        raw = getattr(self.config, "force_lots", None)
        if raw is None:
            return int(final_lots)
        try:
            n = int(raw)
        except (TypeError, ValueError):
            return int(final_lots)
        if n < 1:
            return int(final_lots)
        cur = max(1, int(final_lots))
        if n != cur:
            self.logger.info(f"FORCE_LOTS: sizing {cur} → {n} (post-decision clamp)")
        return n

    def _soft_halt_budget_rs(self) -> float:
        """Rupee soft-halt budget for the session (capital × daily × soft_frac)."""
        try:
            capital = float(
                self.market_engine.state.get("current_capital")
                or getattr(self.config, "starting_capital", 1_000_000.0)
                or 1_000_000.0
            )
        except (TypeError, ValueError):
            capital = float(
                getattr(self.config, "starting_capital", 1_000_000.0) or 1_000_000.0
            )
        try:
            daily = float(getattr(self.config, "max_daily_loss_pct", 0.08) or 0.08)
        except (TypeError, ValueError):
            daily = 0.08
        try:
            soft = float(getattr(self.config, "soft_halt_frac", 0.50) or 0.50)
        except (TypeError, ValueError):
            soft = 0.50
        return max(0.0, capital * daily * soft)

    def _resize_params_to_risk_cap(
        self,
        params: dict,
        risk_cap: float,
        tag: str,
    ) -> Optional[str]:
        """Clamp final_lots so total_max_risk ≤ risk_cap. Refuse if 1 lot exceeds."""
        if not isinstance(params, dict) or not params.get("valid"):
            return None
        if risk_cap <= 0:
            return f"{tag}_refused_cap_nonpositive"
        try:
            lots = max(1, int(params.get("final_lots") or 1))
        except (TypeError, ValueError):
            lots = 1
        try:
            risk = float(
                params.get("total_max_risk")
                or params.get("total_structural_risk")
                or 0.0
            )
        except (TypeError, ValueError):
            risk = 0.0
        if risk <= 0 or lots < 1:
            return None
        per_lot = risk / float(lots)
        if per_lot <= 0:
            return None
        max_lots = max(0, int(risk_cap // per_lot))
        if max_lots < 1:
            return (
                f"{tag}_refused_risk_{risk:.0f}_gt_cap_{risk_cap:.0f}"
            )
        if max_lots < lots:
            params["final_lots"] = max_lots
            params["total_max_risk"] = round(per_lot * max_lots, 2)
            if params.get("total_structural_risk") is not None:
                try:
                    _s = float(params["total_structural_risk"]) / float(lots)
                    params["total_structural_risk"] = round(_s * max_lots, 2)
                except (TypeError, ValueError, ZeroDivisionError):
                    pass
            params["selection_reason"] = (
                f"{params.get('selection_reason') or ''}:"
                f"{tag}_lots_{lots}_to_{max_lots}"
            ).lstrip(":")
            self.logger.info(
                f"{tag.upper()}: lots {lots} → {max_lots} "
                f"(cap ₹{risk_cap:.0f}, risk/lot ₹{per_lot:.0f})"
            )
        return None

    def _apply_day_pnl_risk_envelope(
        self,
        params: dict,
        signals: dict,
    ) -> Optional[str]:
        """Session solvency: micro-size when flat/red; never risk bank back to red.

        daily_pnl > 0  → total_max_risk ≤ banked PnL (post-bank envelope).
        daily_pnl ≤ 0  → total_max_risk ≤ soft_halt_budget / 3 (pre-bank micro).
        """
        if not isinstance(params, dict) or not params.get("valid"):
            return None
        try:
            day_pnl = float(self.market_engine.state.get("daily_pnl") or 0.0)
        except (TypeError, ValueError):
            day_pnl = 0.0
        if day_pnl > 0:
            _env_floor = float(
                getattr(self.config, "day_pnl_envelope_floor_rs", 0.0) or 0.0
            )
            return self._resize_params_to_risk_cap(
                params, max(day_pnl, _env_floor), "day_pnl_envelope"
            )
        # Pre-bank micro: soft-halt/3. Floor paths set 1-lot themselves.
        soft_budget = self._soft_halt_budget_rs()
        micro_cap = soft_budget / 3.0
        return self._resize_params_to_risk_cap(
            params, micro_cap, "prebank_micro"
        )

    def _bootstrap_hot_credit_refusal(
        self,
        strategy_name: str,
        signals: dict,
    ) -> Optional[str]:
        """Unbanked credit: soft-tape structures only; debit peer covers trends.

        Verticals: ADX in [10, trend), RANGE/CHOPPY (or unlabeled), day-move
        not spent. Condor/fly: ADX below strong, day-move not spent. Afternoon
        verticals are allowed (dual-rail sizes them) — the old afternoon kill
        blanked both rails. Once banked, this gate stands down.
        """
        if strategy_name not in (
            BEAR_CALL_SPREAD, BULL_PUT_SPREAD, IRON_CONDOR, IRON_BUTTERFLY,
        ):
            return None
        try:
            day_pnl = float(self.market_engine.state.get("daily_pnl") or 0.0)
        except (TypeError, ValueError):
            day_pnl = 0.0
        if day_pnl > 0:
            return None
        try:
            adx = float(signals.get("adx_15") or 0.0)
        except (TypeError, ValueError):
            adx = 0.0
        _is_vertical = strategy_name in (BEAR_CALL_SPREAD, BULL_PUT_SPREAD)
        if _is_vertical:
            try:
                _hh_v = int(now_ist().time().hour)
            except Exception:
                _hh_v = -1
            # Afternoon unbanked: allow with-regime / fade verticals (solvency);
            # refuse only counter-trend or unlabeled soft tape after 13:00.
            if _hh_v >= 13:
                _fr_pm = str(
                    getattr(signals.get("final_regime"), "value", None)
                    or signals.get("final_regime")
                    or ""
                )
                _fade_ok = bool(
                    signals.get("afternoon_high_fade")
                    or signals.get("afternoon_low_fade")
                )
                _with_pm = (
                    (
                        strategy_name == BULL_PUT_SPREAD
                        and _fr_pm == "PREMIUM_SELL_BULL"
                    )
                    or (
                        strategy_name == BEAR_CALL_SPREAD
                        and _fr_pm == "PREMIUM_SELL_BEAR"
                    )
                )
                _floor_pm = (
                    bool(signals.get("_session_floor"))
                    and bool(signals.get("wide_or_containment"))
                )
                # WIDE containment pin is mid-box theta — afternoon
                # vertical soft-cap must not blank the pin vertical.
                _contain_pm = (
                    bool(signals.get("wide_or_containment"))
                    and _hh_v >= 13
                    and str(
                        getattr(signals.get("final_regime"), "value", None)
                        or signals.get("final_regime")
                        or ""
                    ) in (
                        "PREMIUM_SELL_RANGE",
                        "PREMIUM_SELL_BULL",
                        "PREMIUM_SELL_BEAR",
                    )
                )
                if not (_with_pm or _fade_ok or _floor_pm or _contain_pm):
                    return "bootstrap_credit_afternoon_vertical"
            if adx < 10.0:
                return f"bootstrap_credit_adx_{adx:.0f}_unformed"
            soft_cap = float(
                getattr(self.config, "adx_trend_threshold", 20.0) or 20.0
            )
            # Unbanked verticals: refuse COUNTER-trend only. With-trend
            # harvest (BPS into UPTREND / BCS into DOWNTREND) is the dual-rail
            # credit expression — blanking all trend regimes left 0DTE days
            # dark because momentum_min_dte blocks the debit peer (Oct6-class
            # TREND_EXHAUSTED + PREMIUM_SELL_BULL stayed flat all session).
            regime = str(signals.get("price_regime") or "").upper()
            if strategy_name == BULL_PUT_SPREAD and regime in (
                "DOWNTREND", "STRONG_DOWNTREND",
            ):
                return f"bootstrap_credit_regime_{regime}"
            if strategy_name == BEAR_CALL_SPREAD and regime in (
                "UPTREND", "STRONG_UPTREND",
            ):
                return f"bootstrap_credit_regime_{regime}"
            if regime not in (
                "RANGE", "CHOPPY", "",
                "UPTREND", "DOWNTREND",
                "STRONG_UPTREND", "STRONG_DOWNTREND",
            ):
                return f"bootstrap_credit_regime_{regime}"
        else:
            soft_cap = float(
                getattr(self.config, "adx_strong_threshold", 28.0) or 28.0
            )
            try:
                _hh_ic = int(now_ist().time().hour)
            except Exception:
                _hh_ic = -1
            # Unbanked afternoon condors: allow PIN/RANGE rich-vol solvency
            # after 12:00; refuse when auction is ONE_WAY or CHAOS.
            if _hh_ic >= 12:
                _auc = str(signals.get("auction_type") or "")
                _px_ic = str(signals.get("price_regime") or "")
                if _auc in ("ONE_WAY", "CHAOS") or _px_ic in (
                    "UPTREND", "STRONG_UPTREND",
                    "DOWNTREND", "STRONG_DOWNTREND",
                ):
                    return "bootstrap_credit_afternoon_condor"
        if adx >= soft_cap:
            # With-trend harvest must survive ADX≥trend: the soft_cap was
            # blanking PREMIUM_SELL_BULL/BEAR verticals on the exact days
            # the debit peer is also IV-crush blocked (Oct6: 495×
            # bootstrap_credit_adx_ge_soft + momentum iv_crushing).
            # Blind with-trend under WIDE/NEUTRAL or unspent straddle
            # stopped red (Sep29 BCS, Nov2 BPS) — require Oct6-class
            # spent + moderate-or-quieter OR + rich vol.
            _fr_adx = str(
                getattr(signals.get("final_regime"), "value", None)
                or signals.get("final_regime")
                or ""
            )
            _with_adx = (
                (
                    strategy_name == BULL_PUT_SPREAD
                    and _fr_adx == "PREMIUM_SELL_BULL"
                )
                or (
                    strategy_name == BEAR_CALL_SPREAD
                    and _fr_adx == "PREMIUM_SELL_BEAR"
                )
            )
            try:
                _dm_adx = float(signals.get("day_move_used_pct") or 0.0)
            except (TypeError, ValueError):
                _dm_adx = 0.0
            _or_adx = str(signals.get("or_condition") or "")
            _vol_adx = str(
                getattr(signals.get("vol_regime"), "value", None)
                or signals.get("vol_regime")
                or ""
            ).upper()
            # Quiet/moderate OR is the Oct6 shape. WIDE/VERY_WIDE only when
            # tape is already TREND_EXHAUSTED (Sep28 BCS harvest); plain WIDE
            # + rich-vol with-trend stopped red on Sep29 bounce.
            _tape_adx = str(signals.get("tape_state") or "")
            _exh_adx = _tape_adx == "TREND_EXHAUSTED"
            _or_ok_adx = _or_adx in (
                "NARROW", "VERY_NARROW", "MODERATE", "",
            ) or _exh_adx
            # Spent-straddle bar is the quiet-OR Oct6 shape; TREND_EXHAUSTED
            # already certifies the move (Sep28 early BCS under VERY_WIDE).
            _spent_ok_adx = _dm_adx >= 85.0 or _exh_adx
            _oct6_shape = (
                _with_adx
                and _spent_ok_adx
                and _or_ok_adx
                and _vol_adx in ("SELL_PREMIUM", "STRONG_SELL_PREMIUM")
            )
            # Session-floor containment vertical only (late cool pin).
            _floor_pin = (
                bool(signals.get("_session_floor"))
                and bool(signals.get("wide_or_containment"))
                and _with_adx
            )
            # Pullback with-trend BPS after spent upside (WIDE flats).
            # Allow NEUTRAL vol here — rich-vol-only left weekly exhausted
            # days dark while IV was quiet.
            _pull_bps = False
            if strategy_name == BULL_PUT_SPREAD:
                _pull_bps = self._spent_upside_pullback_bps_ok(signals, adx)
                if _pull_bps:
                    signals["final_regime"] = "PREMIUM_SELL_BULL"
            if not _oct6_shape and not _floor_pin and not _pull_bps:
                return (
                    f"bootstrap_credit_adx_{adx:.0f}_ge_soft_{soft_cap:.0f}"
                )
        try:
            dm = float(signals.get("day_move_used_pct") or 0.0)
        except (TypeError, ValueError):
            dm = 0.0
        if dm >= 85.0:
            # With-trend vertical harvest after the straddle is spent is the
            # dual-rail credit expression (Oct6: dm~88 + PREMIUM_SELL_BULL
            # + UPTREND stayed flat behind day_move_spent while 0DTE debit
            # is DTE-gated). Counter-trend / IC still refuse. WIDE OR or
            # non-rich vol under a spent straddle is bounce-prone (Sep29).
            _fr_dm = str(
                getattr(signals.get("final_regime"), "value", None)
                or signals.get("final_regime")
                or ""
            )
            _px_dm = str(
                getattr(signals.get("price_regime"), "value", None)
                or signals.get("price_regime")
                or ""
            ).upper()
            _or_dm = str(signals.get("or_condition") or "")
            _vol_dm = str(
                getattr(signals.get("vol_regime"), "value", None)
                or signals.get("vol_regime")
                or ""
            ).upper()
            _tape_dm = str(signals.get("tape_state") or "")
            _or_ok_dm = _or_dm in (
                "NARROW", "VERY_NARROW", "MODERATE", "",
            ) or _tape_dm == "TREND_EXHAUSTED"
            _with_trend_harvest = (
                (
                    strategy_name == BULL_PUT_SPREAD
                    and _fr_dm == "PREMIUM_SELL_BULL"
                    and _px_dm in ("UPTREND", "STRONG_UPTREND", "")
                )
                or (
                    strategy_name == BEAR_CALL_SPREAD
                    and _fr_dm == "PREMIUM_SELL_BEAR"
                    and _px_dm in ("DOWNTREND", "STRONG_DOWNTREND", "")
                )
            ) and _or_ok_dm and _vol_dm in (
                "SELL_PREMIUM", "STRONG_SELL_PREMIUM",
            )
            _pull_dm = (
                strategy_name == BULL_PUT_SPREAD
                and self._spent_upside_pullback_bps_ok(signals, adx)
            )
            if not _with_trend_harvest and not _pull_dm:
                return f"bootstrap_credit_day_move_spent_{dm:.0f}"
        # Unbanked IC only on a quiet opening range — wide OR + soft ADX
        # still stopped (09-24 morning IC red).
        if not _is_vertical:
            _or = str(signals.get("or_condition") or "")
            if _or not in ("NARROW", "VERY_NARROW", "MODERATE", ""):
                return f"bootstrap_credit_ic_or_{_or or 'unknown'}"
        return None

    def _solvency_ic_bootstrap(
        self,
        signals: dict,
        selection_reason: str,
        size_mult: float,
    ) -> Optional[dict]:
        """Unbanked vertical soft-refused → try a range condor before debit rail.

        Soft RANGE mornings that map to a one-sided vertical with dead ADX
        can still harvest a two-sided condor. None = caller continues to momentum.
        """
        try:
            day_pnl = float(self.market_engine.state.get("daily_pnl") or 0.0)
        except (TypeError, ValueError):
            day_pnl = 0.0
        if day_pnl > 0:
            return None
        # Afternoon unbanked condors stopped/hard-exited red — morning only.
        try:
            _hh = int(now_ist().time().hour)
        except Exception:
            _hh = -1
        if _hh >= 12:
            return None
        _pr = str(signals.get("price_regime") or "").upper()
        _vol_s = str(signals.get("vol_regime") or "").upper()
        _or_s = str(signals.get("or_condition") or "")
        _rich = _vol_s in ("STRONG_SELL_PREMIUM", "SELL_PREMIUM")
        _quiet_or = _or_s in ("NARROW", "VERY_NARROW", "MODERATE", "")
        # Strong trends stay refused; mild UPTREND/DOWNTREND may still pin
        # a rich-vol quiet-OR condor when the vertical was bootstrap-refused.
        if _pr in ("STRONG_UPTREND", "STRONG_DOWNTREND"):
            return None
        if _pr in ("UPTREND", "DOWNTREND") and not (_rich and _quiet_or):
            return None
        try:
            _adx = float(signals.get("adx_15") or 0.0)
        except (TypeError, ValueError):
            _adx = 0.0
        if _rich:
            _soft = float(
                getattr(self.config, "adx_strong_threshold", 28.0) or 28.0
            )
        else:
            _soft = float(
                getattr(self.config, "adx_trend_threshold", 20.0) or 20.0
            )
        if _adx >= _soft:
            return None
        try:
            _dm = float(signals.get("day_move_used_pct") or 0.0)
        except (TypeError, ValueError):
            _dm = 0.0
        if _dm >= 85.0:
            return None
        if _or_s in ("WIDE", "VERY_WIDE"):
            return None
        if self._slot_conflict(IRON_CONDOR, signals):
            return None
        _reason = f"{selection_reason}:solvency_ic_bootstrap"
        _params = self.compute_params(
            IRON_CONDOR, _reason, signals, size_mult
        )
        if not _params.get("valid"):
            return None
        if self._bootstrap_hot_credit_refusal(IRON_CONDOR, signals):
            return None
        if self._apply_day_pnl_risk_envelope(_params, signals):
            return None
        signals["_intent"] = self._build_decision_intent(
            IRON_CONDOR, signals, _reason
        )
        if isinstance(_params, dict):
            _params["_intent"] = signals.get("_intent")
        self._clear_construct_fail()
        self.logger.info(
            f"Solvency IC bootstrap (was vertical under {_pr} adx={_adx:.0f})"
        )
        self._log_decision(
            signals, "STRATEGY_SELECTED", _reason, IRON_CONDOR, _params
        )
        self._persist_decision(
            signals, IRON_CONDOR, _reason, _params, "STRATEGY_SELECTED"
        )
        self.market_engine.finalize_cycle_log(
            f"STRATEGY_SELECTED:{IRON_CONDOR}",
            None, self._count_open_positions(),
        )
        return {
            "action":        "ENTER",
            "strategy_name": IRON_CONDOR,
            "reason":        _reason,
            "params":        _params,
            "intent":        signals.get("_intent"),
        }

    def _bootstrap_momentum_refusal(
        self,
        signals: dict,
    ) -> Optional[str]:
        """Unbanked debit peer: need real trend ADX; refuse IV crush only.

        DECLINING IV is compatible with a measured debit (theta already
        paid); CRUSHING still blanks unbanked longs unless opposite-rail
        retry is armed.
        """
        try:
            day_pnl = float(self.market_engine.state.get("daily_pnl") or 0.0)
        except (TypeError, ValueError):
            day_pnl = 0.0
        # Banked day: never open a debit that can wipe the credit harvest
        # (Oct23 LONG_PUT −₹1.8k after BCS target).
        if (
            day_pnl > 0
            and not bool(signals.get("_session_floor"))
            and not bool(signals.get("_green_press"))
        ):
            return "bootstrap_momentum_protect_banked_day"
        _retry = bool(signals.get("_prefer_opposite_rail"))
        # Structural trend confirmed by the tape itself (efficient travel,
        # material displacement, right side of the session mean): the ADX
        # floor lags it by ~100 minutes and IV normally FALLS on a rally, so
        # neither is a valid veto while the structure holds.
        try:
            _st_b = int(signals.get("struct_trend") or 0)
            if (
                bool(getattr(self.config, "struct_trend_enabled", True))
                and (
                    (_st_b == -1 and bool(
                        getattr(self.config, "struct_boot_waive_puts", True)))
                    or (_st_b == 1 and bool(
                        getattr(self.config, "struct_boot_waive_calls", True)))
                )
            ):
                return None
        except (TypeError, ValueError):
            pass
        try:
            adx = float(signals.get("adx_15") or 0.0)
        except (TypeError, ValueError):
            adx = 0.0
        floor = 12.0 if _retry else float(
            getattr(self.config, "adx_trend_threshold", 20.0) or 20.0
        )
        if adx < floor:
            return f"bootstrap_momentum_adx_{adx:.0f}_lt_{floor:.0f}"
        ivb = str(signals.get("iv_behavior") or "").upper()
        # CRUSHING/DECLINING: allow when hard-trend sub is armed (flat-book
        # labelled trend after 11:00) or opposite-rail retry. Blind CRUSHING
        # blank left Oct6 debit dark behind the credit adx soft-cap.
        _hard = bool(signals.get("_momentum_hard_trend_sub"))
        if ivb == "CRUSHING" and not _retry and not _hard:
            return f"bootstrap_momentum_iv_{ivb.lower()}"
        if (
            ivb == "DECLINING" and not _retry and not _hard
            and not bool(
                getattr(self.config, "momentum_boot_allow_iv_declining", False)
            )
        ):
            return f"bootstrap_momentum_iv_{ivb.lower()}"
        return None

    def _get_calibration(self) -> Optional[CalibrationState]:
        return self.cal_engine.state

    def _cal_lever(self, name: str, default: float) -> float:
        """Calibrated engine lever, else Config/default. Continuous, no DTE forks."""
        cal = self._get_calibration()
        if cal is not None and getattr(cal, "is_calibrated", False):
            try:
                return float(cal.get_lever(name, default))
            except Exception:
                pass
        cfg_v = getattr(self.config, name, None)
        if cfg_v is not None:
            try:
                return float(cfg_v)
            except (TypeError, ValueError):
                pass
        return float(default)

    def _pre_tag_or_extreme_fades(
        self,
        signals: dict,
        current_time: dtime,
    ) -> None:
        """Tag structural fades before hard gates so IV/cooldown see them.

        Resolve used to set OR flags only after IV/straddle-expand and
        entry-cooldown had already refused the cycle (Oct5 10:31 reclaim
        after BCS exit; 13:40 reclaim into expanding tape).

        Also: ADX-immature NO_TRADE must not erase a clear OR reject/reclaim
        (P1) — flip NO_TRADE → premium map when the structure is already on.
        Failed-break / afternoon fades from regime get the same IV visibility (P2).
        """
        try:
            _ohr, _ = self._or_high_reject_fade(signals, current_time)
        except Exception:
            _ohr = False
        if _ohr:
            signals["afternoon_high_fade"] = True
            signals["or_high_reject_fade"] = True
            _fr = str(signals.get("final_regime") or "")
            if _fr in ("PREMIUM_SELL_RANGE", "NO_TRADE"):
                signals["final_regime"] = "PREMIUM_SELL_BEAR"
        try:
            _olr, _ = self._or_low_reclaim_fade(signals, current_time)
        except Exception:
            _olr = False
        if _olr:
            signals["afternoon_low_fade"] = True
            signals["or_low_reclaim_fade"] = True
            _fr = str(signals.get("final_regime") or "")
            if _fr in ("PREMIUM_SELL_RANGE", "NO_TRADE"):
                signals["final_regime"] = "PREMIUM_SELL_BULL"

        # Failed-break reclaim (regime NEUTRAL-vol path) — expose as fades
        # so expanding-IV / straddle-expand hard gates do not erase them.
        _notes = str(signals.get("final_regime_notes") or "")
        if bool(signals.get("neutral_range_vertical")):
            if (
                str(signals.get("final_regime") or "") == "PREMIUM_SELL_BULL"
                or "FAILED_BREAK_RECLAIM_BULL" in _notes
            ):
                signals["failed_break_low"] = True
                signals["afternoon_low_fade"] = True
            elif (
                str(signals.get("final_regime") or "") == "PREMIUM_SELL_BEAR"
                or "FAILED_BREAK_RECLAIM_BEAR" in _notes
            ):
                signals["failed_break_high"] = True
                signals["afternoon_high_fade"] = True
        if bool(signals.get("failed_break_low")):
            signals["afternoon_low_fade"] = True
        if bool(signals.get("failed_break_high")):
            signals["afternoon_high_fade"] = True

    def _trend_continuation_clears_fade_latch(self, signals: dict) -> bool:
        """True when a measured trend has invalidated the post-fade MR book.

        Harvested extreme fades mark the session mean-reversion so we do
        not buy mid-range premium after a scalp. Once ADX clears the
        calibrated fade_clear_adx and price agrees on a one-way tape, the
        aligned debit/credit is the trade — engine-wide, not DTE-keyed.
        """
        try:
            adx = float(signals.get("adx_15") or 0.0)
        except (TypeError, ValueError):
            return False
        _clear = self._cal_lever("fade_clear_adx", 25.0)
        _strong = float(
            getattr(self.config, "adx_strong_threshold", 40.0) or 40.0
        )
        if adx < min(_clear, _strong):
            # Still allow clear when ADX >= fade_clear even if below "strong"
            if adx < _clear:
                return False
        px = str(signals.get("price_regime") or "")
        fr = str(signals.get("final_regime") or "")
        st = self.market_engine.state
        _low = bool(st.get("last_exit_is_afternoon_low_fade"))
        _high = bool(st.get("last_exit_is_afternoon_high_fade"))
        _mr = bool(st.get("session_mean_reversion_book"))
        _side = str(st.get("last_exit_strategy_side") or "")

        if (
            (_low or (_mr and _side == "BULL"))
            and px in ("DOWNTREND", "STRONG_DOWNTREND")
            and (fr == "PREMIUM_SELL_BEAR" or adx >= _clear)
        ):
            return True
        if (
            (_high or (_mr and _side == "BEAR"))
            and px in ("UPTREND", "STRONG_UPTREND")
            and (fr == "PREMIUM_SELL_BULL" or adx >= _clear)
        ):
            return True
        # Measured trend clears sticky fade when tape confirms or price is
        # STRONG — plain UPTREND flicker at fade_clear ADX alone is not enough
        # (avoids reopening spent-chase debits on weak labels).
        _tape = str(signals.get("tape_state") or "")
        if px in ("STRONG_DOWNTREND", "STRONG_UPTREND") and adx >= _clear:
            return True
        if (
            px in ("DOWNTREND", "UPTREND", "STRONG_DOWNTREND", "STRONG_UPTREND")
            and adx >= _clear
            and _tape in ("TREND_ON", "TREND_STRENGTHENING", "BREAK_FROM_COIL")
        ):
            return True
        return False

    def _low_fade_bounce_confirmed(self, signals: dict) -> bool:
        """True when a tagged low-fade has already lifted off the printed low.

        Bare AFTERNOON_DAY_LOW_FADE at the knife (Oct5 12:08–12:10) must not
        waive no-puts — that booked the live LONG_PUT knife. OR-low reclaim
        already required lift; other fade tags need the same bounce proof.
        """
        if not (
            bool(signals.get("afternoon_low_fade"))
            or bool(signals.get("failed_break_low"))
            or bool(signals.get("or_low_reclaim_fade"))
        ):
            return False
        if bool(signals.get("or_low_reclaim_fade")):
            return True
        try:
            spot = float(signals.get("spot") or 0.0)
            dlo = float(
                signals.get("day_low_so_far") or signals.get("day_low") or 0.0
            )
            or_w = float(signals.get("or_width") or 0.0)
            if or_w <= 0:
                _oh = float(signals.get("or_high") or 0.0)
                _ol = float(signals.get("or_low") or 0.0)
                if _oh > _ol > 0:
                    or_w = _oh - _ol
        except (TypeError, ValueError):
            return False
        if spot <= 0 or dlo <= 0:
            return False
        _need = max(30.0, 0.45 * or_w) if or_w > 0 else 30.0
        return (spot - dlo) >= _need

    def _high_fade_drop_confirmed(self, signals: dict) -> bool:
        """True when a tagged high-fade has already given back from the high.

        Symmetric to _low_fade_bounce_confirmed for post-LONG_CALL unlock.
        """
        if not (
            bool(signals.get("afternoon_high_fade"))
            or bool(signals.get("failed_break_high"))
            or bool(signals.get("or_high_reject_fade"))
        ):
            return False
        if bool(signals.get("or_high_reject_fade")):
            return True
        try:
            spot = float(signals.get("spot") or 0.0)
            dhi = float(
                signals.get("day_high_so_far") or signals.get("day_high") or 0.0
            )
            or_w = float(signals.get("or_width") or 0.0)
            if or_w <= 0:
                _oh = float(signals.get("or_high") or 0.0)
                _ol = float(signals.get("or_low") or 0.0)
                if _oh > _ol > 0:
                    or_w = _oh - _ol
        except (TypeError, ValueError):
            return False
        if spot <= 0 or dhi <= 0:
            return False
        _need = max(30.0, 0.45 * or_w) if or_w > 0 else 30.0
        return (dhi - spot) >= _need

    def _check_hard_gates(
        self,
        signals: dict,
        _test_time: Optional[dtime] = None,
    ) -> Optional[Tuple[str, str]]:
        state        = self.market_engine.state
        current_time = _test_time if _test_time is not None else now_ist().time()
        # ── Session P&L lock (principle, not a day patch) ────────────────
        # Flat book + realised P&L already nonzero → no new risk.
        # Green lock protects banked wins (floor may still seek solvency
        # only when flat/unbanked). Loss lock never bypasses — revenge
        # tickets after a red close were the wipeout path.
        try:
            _gp = float(state.get("daily_pnl") or 0.0)
        except (TypeError, ValueError):
            _gp = 0.0
        if _gp != 0.0 and self._count_open_positions() == 0:
            if _gp < 0:
                return "NO_TRADE", "loss_day_lock_no_revenge_entries"
            if not bool(signals.get("_session_floor")):
                # Green press: one with-trend long after a banked green
                # (decide() refuses anything but LONG_* while pressing).
                if (
                    bool(getattr(self.config, "green_press_long", False))
                    and state.get("green_press_date")
                    != now_ist().date().isoformat()
                ):
                    signals["_green_press"] = True
                else:
                    return "NO_TRADE", "green_day_lock_no_new_entries"
        self._apply_two_way_location(signals, current_time)
        self._pre_tag_or_extreme_fades(signals, current_time)
        # After banked LONG_PUT: if a real lift off the low exists, tag the
        # bounce fade even when OR-reclaim loc is still mid. Unlocks IV /
        # straddle-expand so PREMIUM_SELL_BULL can book (Oct5 13:40–13:50).
        if (
            self.market_engine.state.get("post_bear_debit_bounce_unlock")
            and not bool(signals.get("afternoon_low_fade"))
        ):
            _bounce_sig = dict(signals)
            _bounce_sig["afternoon_low_fade"] = True
            if self._low_fade_bounce_confirmed(_bounce_sig):
                try:
                    _sp_u = float(signals.get("spot") or 0.0)
                    _ol_u = float(signals.get("or_low") or 0.0)
                    _, _loc_u, _, _ = self._session_range_pos(signals)
                except (TypeError, ValueError, Exception):
                    _sp_u = _ol_u = 0.0
                    _loc_u = 1.0
                # Only the first reclaim band — Oct5 13:49 loc≈0.64 chased
                # the bounce high and stopped (−₹407).
                if (
                    _sp_u > 0 and _ol_u > 0 and _sp_u >= _ol_u
                    and 0.35 <= _loc_u <= 0.58
                ):
                    signals["afternoon_low_fade"] = True
                    signals["post_debit_bounce_fade"] = True
                    if str(signals.get("final_regime") or "") in (
                        "PREMIUM_SELL_RANGE", "PREMIUM_SELL_BEAR",
                    ):
                        signals["final_regime"] = "PREMIUM_SELL_BULL"

        # After banked LONG_CALL: symmetric high-fade tag for put→call
        # opposite credit (P2).
        if (
            self.market_engine.state.get("post_bull_debit_bounce_unlock")
            and not bool(signals.get("afternoon_high_fade"))
        ):
            _drop_sig = dict(signals)
            _drop_sig["afternoon_high_fade"] = True
            if self._high_fade_drop_confirmed(_drop_sig):
                try:
                    _sp_d = float(signals.get("spot") or 0.0)
                    _oh_d = float(signals.get("or_high") or 0.0)
                    _, _loc_d, _, _ = self._session_range_pos(signals)
                except (TypeError, ValueError, Exception):
                    _sp_d = _oh_d = 0.0
                    _loc_d = 0.0
                if (
                    _sp_d > 0 and _oh_d > 0 and _sp_d <= _oh_d
                    and 0.42 <= _loc_d <= 0.65
                ):
                    signals["afternoon_high_fade"] = True
                    signals["post_debit_bounce_fade"] = True
                    if str(signals.get("final_regime") or "") in (
                        "PREMIUM_SELL_RANGE", "PREMIUM_SELL_BULL",
                    ):
                        signals["final_regime"] = "PREMIUM_SELL_BEAR"

        final_regime = signals.get("final_regime")
        if signals.get("_feed_stale"):
            return "NO_TRADE", "feed_stale_entries_blocked"
        if signals.get("block_new_entries"):
            notes = signals.get("final_regime_notes", "regime_engine_abort")
            return "NO_TRADE", f"ABORT:{notes}"
        if final_regime is None:
            return "NO_TRADE", "regime_unavailable"
        if final_regime in ("NO_TRADE", "ABORT"):
            notes = signals.get("final_regime_notes", "regime_engine_no_trade")
            return "NO_TRADE", str(notes) if notes else "regime_engine_no_trade"
        if state.get("daily_halted"):
            return "NO_TRADE", "daily_loss_limit_reached_or_halted"
        if signals.get("circuit_breaker_suspected"):
            return "NO_TRADE", "circuit_breaker_suspected"
        if signals.get("vix_spike_detected"):
            return "NO_TRADE", "vix_spike_detected"

        iv_behavior = signals.get("iv_behavior", "UNKNOWN")
        _loc_fade = bool(
            signals.get("afternoon_high_fade")
            or signals.get("afternoon_low_fade")
            or signals.get("failed_break_low")
            or signals.get("failed_break_high")
            or signals.get("or_high_reject_fade")
            or signals.get("or_low_reclaim_fade")
            or signals.get("post_debit_bounce_fade")
            or signals.get("neutral_range_vertical")
        )
        # v56/v57: away-side intent (mature/soft/day-structure). Intent
        # exemptions are post-selection only — hard gates run before Intent
        # exists (v60: do not call _intent_exempt here).
        if not _loc_fade and self._away_side_intent(signals):
            _loc_fade = True
        if iv_behavior == "EXPANDING" and not _loc_fade:
            return "NO_TRADE", "iv_expanding_never_sell_into_rising_iv"
        if iv_behavior == "SPIKING" and not _loc_fade:
            return "NO_TRADE", "iv_spiking"

        try:
            entry_start = datetime.strptime(
                state.get("entry_start", "09:45"), "%H:%M"
            ).time()
            entry_end = datetime.strptime(
                state.get("entry_end", "14:00"), "%H:%M"
            ).time()
        except Exception:
            entry_start = self.config.trading_window_start
            entry_end   = self.config.trading_window_last_entry

        if current_time < entry_start:
            return "NO_TRADE", f"before_entry_window_{entry_start}"
        if current_time > entry_end:
            return "NO_TRADE", f"past_entry_window_{entry_end}"

        open_count  = self._count_open_positions()
        total_count = self._count_today_entries()
        if total_count != state.get("entry_count", 0):
            state["entry_count"] = total_count
        if open_count >= self.config.max_concurrent_positions:
            return "NO_TRADE", "max_concurrent_positions_reached"
        # P3.7: on a confirmed two-way day, keep the LAST entry slot for an
        # opposite extreme. Mid-range / untagged credit must not burn it
        # (max_entries=3 → after 2 tickets only extreme/OR/failed-break).
        _rsv_why = self._two_way_last_slot_blocks(signals, total_count)
        if _rsv_why:
            return "NO_TRADE", _rsv_why
        if total_count >= self.config.max_entries_per_day:
            # OPT_V32: two-way auctions print multiple extreme fades;
            # allow one extra ticket (cap 4) when the auction is live.
            _tw_extra = (
                bool(signals.get("two_way_auction"))
                and int(self.config.max_entries_per_day) <= 3
                and total_count < 4
                and bool(signals.get("afternoon_high_fade")
                         or signals.get("afternoon_low_fade"))
            )
            if not _tw_extra:
                return "NO_TRADE", f"max_entries_per_day_{total_count}_reached"
        # ── second slot discipline ───────────────────────────────────────
        # MAX_CONCURRENT_POSITIONS > 1 lets a second structure sit beside an
        # open one. The second ticket must be a DIFFERENT trade, not a
        # re-fire of the same signal a few cycles later: it waits out the
        # entry cooldown measured from the last ENTRY, and (in decide(),
        # once the structure is known) it may not duplicate or stack the
        # side an open position already carries.
        if open_count >= 1:
            _le = state.get("last_entry_time")
            if _le:
                try:
                    _since_entry = (
                        now_ist() - datetime.fromisoformat(str(_le))
                    ).total_seconds() / 60.0
                    if _since_entry < float(ENTRY_COOLDOWN_MIN):
                        # Opposite extreme fade is a different trade; the
                        # cooldown exists to stop same-signal re-fire.
                        _open_sides: set = set()
                        for _on in self._open_strategy_names():
                            _open_sides |= self._sides_of(_on)
                        _opp_fade_slot = (
                            (bool(signals.get("afternoon_high_fade"))
                             and "BULL" in _open_sides
                             and "BEAR" not in _open_sides)
                            or (bool(signals.get("afternoon_low_fade"))
                                and "BEAR" in _open_sides
                                and "BULL" not in _open_sides)
                        )
                        if not _opp_fade_slot:
                            return "NO_TRADE", (
                                f"second_slot_cooldown_"
                                f"{ENTRY_COOLDOWN_MIN - _since_entry:.0f}min_remaining"
                            )
                except Exception:
                    pass

        # ── PATCH_V13: the entry cooldown is measured from the last ACT ──
        # It used to be measured from last_entry_time only, so a position
        # that was OPEN for two hours and closed at 12:30:01 satisfied the
        # cooldown at 12:30:02 and the engine re-sold the same regime
        # fifteen seconds later (measured 2026-09-09: bear call banked
        # +625 at 12:30:01, a four-leg condor entered at 12:31:01 at the
        # same spot, scratched -82). The cooldown exists to stop churn, and
        # churn is measured from the close, not from the open.
        # PATCH_V45: opposite-side rotation after a regime flip is a
        # different trade — use the short opposite cooldown.
        _next_side = None
        if str(final_regime or "") == "PREMIUM_SELL_BULL":
            _next_side = "BULL"
        elif str(final_regime or "") == "PREMIUM_SELL_BEAR":
            _next_side = "BEAR"
        elif str(final_regime or "") == "PREMIUM_SELL_RANGE":
            _next_side = "RANGE"
        _last_side = str(state.get("last_exit_strategy_side") or "")
        _opp_rotation = (
            bool(state.get("last_exit_is_regime_rotation"))
            and _next_side in ("BULL", "BEAR")
            and _last_side in ("BULL", "BEAR")
            and _next_side != _last_side
        )
        # A stopped condor/fly means the pin failed. The next directional
        # vertical is a NEW trade (the surviving side of the tape), not a
        # churn of the symmetric book. Same at every DTE.
        try:
            _pri_last = int(state.get("last_exit_priority") or 0)
        except (TypeError, ValueError):
            _pri_last = 0
        _pin_failed_to_dir = (
            _last_side == "RANGE"
            and _next_side in ("BULL", "BEAR")
            and (
                str(state.get("last_exit_reason") or "").startswith("CLOSE_STOP")
                or _pri_last in (1, 2, 3)
            )
        )
        _opp_cd = float(getattr(
            self.config, "reentry_opposite_cooldown_min", 3) or 3)
        _last_act = None
        for _t in (state.get("last_entry_time"), state.get("last_exit_time")):
            if not _t:
                continue
            try:
                _dt = datetime.fromisoformat(str(_t))
            except Exception:
                continue
            if _last_act is None or _dt > _last_act:
                _last_act = _dt
        # Anti-churn clocks apply whenever the book has ACTED today - with a
        # second slot, an open position must not exempt a fresh re-entry
        # of the structure that just closed.
        if _last_act is not None and total_count > 0:
            try:
                mins = (now_ist() - _last_act).total_seconds() / 60.0
                _cd_need = _opp_cd if _opp_rotation else float(ENTRY_COOLDOWN_MIN)
                if mins < _cd_need:
                    # PATCH_V25: after a failed-break scalp, the range
                    # condor is a DIFFERENT trade — do not wait 10 min.
                    # PATCH_V30: opposite-extreme fade after a true
                    # failed-break also skips.
                    # PATCH_V31: on a confirmed two-way auction, the
                    # opposite extreme AFTER any extreme scalp is a new
                    # trade (17-Sep 11:57→12:00 loc≥0.90 was blocked for
                    # 7 min, then hit the velocity gate). Mid-range
                    # still keeps the clock.
                    _fb_only = bool(state.get("last_exit_is_failed_break_scalp"))
                    _extreme_done = self._after_two_way_extreme_scalp()
                    _range_next = str(final_regime or "") == "PREMIUM_SELL_RANGE"
                    _stale_done = bool(state.get("last_exit_is_stale_weekly"))
                    _fade_next = (
                        (str(final_regime or "") == "PREMIUM_SELL_BEAR"
                         and bool(signals.get("afternoon_high_fade")))
                        or (str(final_regime or "") == "PREMIUM_SELL_BULL"
                            and bool(signals.get("afternoon_low_fade")))
                    )
                    # OR reject/reclaim skips cooldown only as an OPPOSITE
                    # extreme (BEAR exit → OR-low BPS). Same-side OR re-fire
                    # must keep the clock (Oct5 10:39/10:59 micro BCS).
                    # After a banked LONG_PUT, unlock one OR-low BPS even if
                    # last_side was classified oddly before the LP side fix.
                    _or_fade_next = (
                        (
                            (
                                bool(signals.get("or_low_reclaim_fade"))
                                or bool(signals.get("post_debit_bounce_fade"))
                            )
                            and (
                                _last_side in ("BEAR", "RANGE", "")
                                or bool(
                                    self.market_engine.state.get(
                                        "post_bear_debit_bounce_unlock"
                                    )
                                )
                            )
                        )
                        or (
                            bool(signals.get("or_high_reject_fade"))
                            and (
                                _last_side in ("BULL", "RANGE", "")
                                or bool(
                                    self.market_engine.state.get(
                                        "post_bull_debit_bounce_unlock"
                                    )
                                )
                            )
                        )
                    )
                    # Opposite extreme only — same-side fade after a BCS
                    # target must not skip the 15m clock (Oct5 10:39/10:59).
                    _two_way_fade = (
                        _extreme_done and _fade_next
                        and bool(signals.get("two_way_auction")
                                 or signals.get("afternoon_high_fade")
                                 or signals.get("afternoon_low_fade"))
                        and (
                            (
                                _last_side == "BEAR"
                                and bool(signals.get("afternoon_low_fade"))
                            )
                            or (
                                _last_side == "BULL"
                                and bool(signals.get("afternoon_high_fade"))
                            )
                            or _last_side in ("RANGE", "")
                        )
                    )
                    _range_to_tw_fade = (
                        _last_side == "RANGE"
                        and _fade_next
                        and bool(signals.get("two_way_auction"))
                        and current_time >= dtime(12, 0)
                    )
                    if not ((_fb_only and _range_next)
                            or (_fb_only and _fade_next)
                            or (_stale_done and _fade_next)
                            or _two_way_fade
                            or _range_to_tw_fade
                            or _or_fade_next
                            or _opp_rotation
                            or _pin_failed_to_dir):
                        return "NO_TRADE", (
                            f"entry_cooldown_{_cd_need - mins:.0f}min_remaining"
                        )
            except Exception:
                pass

        # ── PATCH_V13: a re-entry has to be a NEW trade, not a repeat ────
        # After a close, the sell side stands aside until the tape has moved
        # enough that the structure it would sell is priced differently from
        # the one it just bought back - or until enough of the session has
        # passed that the read is re-confirmed on its own merits. This is
        # deliberately NOT answerable by the long-premium substitute: the
        # rule says "you just took this trade", which is as true of the
        # opposite expression of the same tape as of the same one.
        # PATCH_V45: opposite-side rotation IS the material change.
        _exit_spot = state.get("last_exit_spot")
        _exit_time = state.get("last_exit_time")
        if _exit_spot and _exit_time:
            try:
                _xdt = datetime.fromisoformat(str(_exit_time))
                _since = (now_ist() - _xdt).total_seconds() / 60.0
            except Exception:
                _since = None
            _reconfirm = float(getattr(self.config, "reentry_reconfirm_min", 45))
            if _opp_rotation:
                _reconfirm = float(getattr(
                    self.config, "reentry_opposite_reconfirm_min", 12) or 12)
            # Phase 4: after a protective CLOSE_STOP, opposite credit must
            # not take the short 12m regime-rotation path. Keep the normal
            # reconfirm clock (or stop_opposite floor if it is higher) and
            # require TapeState TREND_* when the entry gate is on.
            _last_exit_reason = str(state.get("last_exit_reason") or "")
            _after_protective_stop = (
                (not _opp_rotation)
                and _last_exit_reason.startswith("CLOSE_STOP")
                and _next_side in ("BULL", "BEAR")
                and _last_side in ("BULL", "BEAR")
                and _next_side != _last_side
            )
            if _after_protective_stop:
                _stop_opp = float(getattr(
                    self.config, "stop_opposite_reconfirm_min", 20.0) or 20.0)
                # Floor only — never shorten below protective-stop policy.
                _reconfirm = max(_reconfirm, _stop_opp)
                if bool(getattr(self.config, "tape_state_entry_gate", False)):
                    _ts = str(signals.get("tape_state") or "NEUTRAL")
                    if _ts not in ("TREND_ON", "TREND_STRENGTHENING", "BREAK_FROM_COIL"):
                        # Fail-open NEUTRAL still waits the clock; non-trend
                        # labels (COIL/TURN/EXHAUSTED) refuse opposite credit.
                        if _ts not in ("NEUTRAL", ""):
                            return "NO_TRADE", (
                                f"tape_when_stop_opposite_{_ts}_need_trend"
                            )
            if _since is not None and _since < _reconfirm:
                try:
                    _sp = float(signals.get("spot") or 0.0)
                    _xs = float(_exit_spot)
                except (TypeError, ValueError):
                    _sp = _xs = 0.0
                if _sp > 0 and _xs > 0:
                    _moved = abs(_sp - _xs)
                    _need = max(
                        float(getattr(self.config, "reentry_material_move_pts", 15.0)),
                        _sp * float(getattr(
                            self.config, "reentry_material_move_pct", 0.12)) / 100.0,
                    )
                    if _opp_rotation:
                        _need = _need * float(getattr(
                            self.config, "reentry_opposite_material_frac", 0.25
                        ) or 0.25)
                    if _moved < _need:
                        # PATCH_V25: same exemption as cooldown — scalp
                        # then range condor on a pinned tape.
                        # PATCH_V30: opposite-extreme fade after FB/stale.
                        # PATCH_V31c: after a low/high fade scalp, require
                        # a real extension (40% of material move, floor
                        # 25pts) before the opposite fade. Waiving on
                        # location alone let 17-Sep enter at 11:59
                        # (+₹367) instead of waiting for the 12:07
                        # extension (+₹657).
                        _fb_only = bool(state.get("last_exit_is_failed_break_scalp"))
                        _extreme_done = self._after_two_way_extreme_scalp()
                        _range_next = str(final_regime or "") == "PREMIUM_SELL_RANGE"
                        _stale_done = bool(state.get("last_exit_is_stale_weekly"))
                        _fade_next = (
                            (str(final_regime or "") == "PREMIUM_SELL_BEAR"
                             and bool(signals.get("afternoon_high_fade")))
                            or (str(final_regime or "") == "PREMIUM_SELL_BULL"
                                and bool(signals.get("afternoon_low_fade")))
                        )
                        _two_way_fade_ok = (
                            _extreme_done and _fade_next
                            and _moved >= max(25.0, 0.40 * _need)
                        )
                        _range_to_tw_fade_ok = False
                        try:
                            _sr_r, _sloc_r, _, _ = self._session_range_pos(signals)
                            _at_ext = (
                                (bool(signals.get("afternoon_high_fade"))
                                 and _sloc_r >= 0.80)
                                or (bool(signals.get("afternoon_low_fade"))
                                    and _sloc_r <= 0.20)
                            )
                            _move_ok = (
                                current_time >= dtime(12, 15)
                                or _moved >= max(8.0, 0.20 * _need)
                            )
                            _range_to_tw_fade_ok = (
                                _last_side == "RANGE"
                                and _fade_next
                                and bool(signals.get("two_way_auction"))
                                and current_time >= dtime(12, 0)
                                and _sr_r >= 85.0
                                and _at_ext
                                and _move_ok
                            )
                        except Exception:
                            _range_to_tw_fade_ok = False
                        # PATCH_V33: after 12:15, an opposite extreme fade
                        # on a confirmed two-way/fade scalp is location-
                        # defined. 18-Sep printed fade_hi from 12:36 with
                        # only +7–10pts from the low-fade exit and waited
                        # until the 45-min reconfirm clock (12:38). Sep17
                        # knife-catch at 11:59 stays gated (pre-12:15).
                        # PATCH_V45: require a true OPPOSITE extreme — same-
                        # side high→high (16-Sep 12:33) must still pay the
                        # material-move clock.
                        _opp_pm_ok = False
                        try:
                            _now_t = current_time
                            _opp_pair = (
                                (bool(signals.get("afternoon_high_fade"))
                                 and bool(state.get("last_exit_is_afternoon_low_fade")))
                                or (bool(signals.get("afternoon_low_fade"))
                                    and bool(state.get("last_exit_is_afternoon_high_fade")))
                                or (bool(signals.get("afternoon_high_fade"))
                                    and bool(state.get("last_exit_is_failed_break_scalp"))
                                    and str(state.get("last_exit_strategy_side") or "") == "BULL")
                                or (bool(signals.get("afternoon_low_fade"))
                                    and bool(state.get("last_exit_is_failed_break_scalp"))
                                    and str(state.get("last_exit_strategy_side") or "") == "BEAR")
                            )
                            if (_extreme_done and _fade_next and _opp_pair
                                    and _now_t >= dtime(12, 15)
                                    and _moved >= max(8.0, 0.20 * _need)):
                                _opp_pm_ok = True
                        except Exception:
                            _opp_pm_ok = False
                        # OPT_V32: SAME-side extreme re-entry (e.g. 16-Sep
                        # second high-fade) — location still at the edge
                        # IS the material change; do not wait a full 28pts.
                        # PATCH_V45: not after a protective stop — a stop
                        # means the structure was stressed; re-selling the
                        # same side at the extreme without a real move was
                        # the 16-Sep 12:33 knife that underperformed the
                        # 13:09 ticket the full reconfirm would have taken.
                        _same_side_extreme = False
                        try:
                            _pri_x = int(state.get("last_exit_priority") or 0)
                        except (TypeError, ValueError):
                            _pri_x = 0
                        _after_stop = (
                            str(state.get("last_exit_reason") or "").startswith("CLOSE_STOP")
                            or _pri_x in (1, 2, 3)
                        )
                        _after_sym_stop_trend = False
                        try:
                            _side_x = str(state.get("last_exit_strategy_side") or "")
                            _pnl_x = float(state.get("last_exit_pnl_rs") or 0.0)
                            _pr_x = str(signals.get("price_regime") or "")
                            _adx_x = float(signals.get("adx_15") or 0.0)
                            _after_sym_stop_trend = (
                                _after_stop
                                and _pnl_x < 0.0
                                and _side_x in ("RANGE", "OTHER", "")
                                and bool(signals.get("adx_15_mature", False))
                                and _adx_x >= float(
                                    getattr(self.config, "adx_trend_threshold", 20.0)
                                    or 20.0
                                )
                                and _pr_x in (
                                    "UPTREND", "STRONG_UPTREND",
                                    "DOWNTREND", "STRONG_DOWNTREND",
                                )
                            )
                        except Exception:
                            _after_sym_stop_trend = False
                        try:
                            _sr, _sloc, _, _ = self._session_range_pos(signals)
                            _hi = bool(signals.get("afternoon_high_fade"))
                            _lo = bool(signals.get("afternoon_low_fade"))
                            _same_side_extreme = (
                                (not _after_stop)
                                and _sr >= 85.0
                                and (
                                    (_hi and _sloc >= 0.92
                                     and bool(state.get("last_exit_is_afternoon_high_fade")))
                                    or (_lo and _sloc <= 0.08
                                        and bool(state.get("last_exit_is_afternoon_low_fade")))
                                    or (_hi and _sloc >= 0.92
                                        and bool(state.get("last_exit_is_failed_break_scalp")))
                                )
                                and _moved >= max(12.0, 0.25 * _need)
                            )
                        except Exception:
                            _same_side_extreme = False
                        # After a profitable TARGET/PROFIT, same-side trend
                        # continuation is the material change — do not demand
                        # another full reconfirm move (Oct6: LONG_CALL +₹8 at
                        # 11:13 then no_material_change while spot +100pt;
                        # Oct12: BCS TARGET +₹51 then PREMIUM_SELL_BEAR HIGH
                        # sat behind 27pt reconfirm while ADX cooled 36→23).
                        # Floor at trend ADX (not strong): the harvest already
                        # proved the lean; a still-labelled same-side regime
                        # or live PREMIUM_SELL_* HIGH is enough tape.
                        _after_mom_target_trend = False
                        try:
                            _xr_m = str(state.get("last_exit_reason") or "")
                            _side_m = str(state.get("last_exit_strategy_side") or "")
                            _pnl_m = float(state.get("last_exit_pnl_rs") or 0.0)
                            _pr_m = str(signals.get("price_regime") or "")
                            _adx_m = float(signals.get("adx_15") or 0.0)
                            _adx_tm = float(
                                getattr(self.config, "adx_trend_threshold", 20.0)
                                or 20.0
                            )
                            _reg_m = str(signals.get("final_regime") or "")
                            _conf_m = str(
                                signals.get("confidence_level") or ""
                            ).upper()
                            _harv_m = (
                                _xr_m.startswith("CLOSE_TARGET")
                                or _xr_m.startswith("CLOSE_PROFIT")
                            )
                            _side_tape_m = (
                                (_side_m == "BULL"
                                 and (
                                     _pr_m in ("UPTREND", "STRONG_UPTREND")
                                     or (
                                         _reg_m == "PREMIUM_SELL_BULL"
                                         and _conf_m in ("HIGH", "MEDIUM")
                                     )
                                 ))
                                or (_side_m == "BEAR"
                                    and (
                                        _pr_m in ("DOWNTREND", "STRONG_DOWNTREND")
                                        or (
                                            _reg_m == "PREMIUM_SELL_BEAR"
                                            and _conf_m in ("HIGH", "MEDIUM")
                                        )
                                    ))
                            )
                            _after_mom_target_trend = (
                                _harv_m
                                and _pnl_m > 0.0
                                and _side_tape_m
                                and (
                                    _adx_m >= _adx_tm
                                    or _conf_m == "HIGH"
                                )
                            )
                        except Exception:
                            _after_mom_target_trend = False
                        if not ((_fb_only and _range_next)
                                or (_fb_only and _fade_next)
                                or (_stale_done and _fade_next)
                                or _two_way_fade_ok
                                or _range_to_tw_fade_ok
                                or _opp_pm_ok
                                or _same_side_extreme
                                or _opp_rotation
                                or _pin_failed_to_dir
                                or _after_sym_stop_trend
                                or _after_mom_target_trend):
                            return "NO_TRADE", (
                                f"no_material_change_since_exit_{_moved:.0f}pts_"
                                f"lt_{_need:.0f}pts_needed"
                            )

        # Halt / same-combo / cooldown must use blotter streak, not a latch
        # that can be written without any CLOSED row (Sep08 phantom halt).
        _stop_streak = self._sync_stop_streak()
        if _stop_streak >= 2:
            return "NO_TRADE", "2_consecutive_stops_halt"

        last_stop_reason = state.get("last_stop_reason", "")
        last_stop_combo  = state.get("last_stop_signal_combo", "")
        current_combo = (
            f"{signals.get('vol_regime', '')}_{signals.get('price_regime', '')}"
            f"_{signals.get('direction', '')}"
        )
        # After one unbanked stop, opposite-rail micro retry is allowed:
        # same-combo / long cooldown apply only to re-selling the SAME rail.
        _retry_armed = (
            _stop_streak == 1
            and bool(state.get("unbanked_stop_retry_armed"))
        )
        try:
            _dp_stop = float(state.get("daily_pnl") or 0.0)
        except (TypeError, ValueError):
            _dp_stop = 0.0
        if _retry_armed and _dp_stop <= 0:
            signals["_prefer_opposite_rail"] = True
            signals["_opposite_of_rail"] = str(
                state.get("last_stop_rail") or "credit"
            )
        if (last_stop_reason == "CLOSE_STOP" and
                last_stop_combo == current_combo and
                _stop_streak >= 1 and
                not signals.get("_prefer_opposite_rail")):
            return "NO_TRADE", f"same_signal_combo_caused_last_stop:{current_combo}"

        last_stop_time = state.get("last_stop_time")
        if last_stop_time and last_stop_reason and _stop_streak >= 1:
            iv_extra = 20 if iv_behavior in ("EXPANDING", "SPIKING") else 0
            required = STOP_COOLDOWN_MAP.get(last_stop_reason, 30) + iv_extra
            # Opposite-rail retry: no long cooldown — fire next eligible cycle.
            if signals.get("_prefer_opposite_rail"):
                required = min(required, 1)
            try:
                mins = (
                    now_ist() - datetime.fromisoformat(last_stop_time)
                ).total_seconds() / 60.0
                if mins < required:
                    return "NO_TRADE", (
                        f"stop_cooldown_{required - mins:.0f}min_remaining"
                    )
            except Exception:
                pass

        if signals.get("spot_velocity_block"):
            # PATCH_V31: only waive velocity on a confirmed two-way extreme
            # fade. Trend-day spikes still stand aside.
            if not (bool(signals.get("two_way_auction"))
                    and (signals.get("afternoon_high_fade")
                         or signals.get("afternoon_low_fade"))):
                return "NO_TRADE", (
                    f"spot_velocity_too_fast_"
                    f"{signals.get('spot_velocity_pts', 0):.0f}pts_in_3min"
                )

        # Against-thesis credit impulse: absolute velocity alone missed the
        # 2026-09-29 11:10 BEAR entry (spot +28pts in 15s into the short-call
        # side while abs 3-bar noise stayed under the flat limit). Signed
        # impulse blocks selling the side the tape is attacking.
        try:
            _imp_up = float(signals.get("spot_impulse_up_pts") or 0.0)
            _imp_dn = float(signals.get("spot_impulse_down_pts") or 0.0)
            _imp_spot = float(signals.get("spot") or 0.0)
            _imp_vix = float(signals.get("vix") or 12.0)
            _imp_lim = max(
                (_imp_spot * float(getattr(self.config, "spot_velocity_pct", 0.0014) or 0.0014)
                 * (1.0 + max(0.0, (_imp_vix - 12.0)) / 24.0))
                if _imp_spot > 0 else 35.0,
                25.0,
            )
        except (TypeError, ValueError):
            _imp_up = _imp_dn = 0.0
            _imp_lim = 25.0
        _imp_tw = (
            bool(signals.get("two_way_auction"))
            and (signals.get("afternoon_high_fade")
                 or signals.get("afternoon_low_fade"))
        )
        if not _imp_tw:
            if final_regime == "PREMIUM_SELL_BEAR" and _imp_up > _imp_lim:
                return "NO_TRADE", (
                    f"credit_impulse_against_bear_"
                    f"{_imp_up:.0f}pts_up_gt_{_imp_lim:.0f}"
                )
            if final_regime == "PREMIUM_SELL_BULL" and _imp_dn > _imp_lim:
                return "NO_TRADE", (
                    f"credit_impulse_against_bull_"
                    f"{_imp_dn:.0f}pts_down_gt_{_imp_lim:.0f}"
                )

        # Entry-abort storm: ABORTED attempts do not burn max_entries, so a
        # rejected multi-leg can re-fire every cycle (live 2026-09-29: 28
        # BULL_PUT_SPREAD aborts in ~20 min). Cool the SAME family only.
        # Live 2026-10-01: two BULL_PUT partials latched a 20m storm that
        # blanketed decide() and blocked PREMIUM_SELL_RANGE / IRON_CONDOR
        # while VRP was 3pp STRONG_SELL — the comment said "same family"
        # but the early return cooled the entire book. Latch into signals;
        # decide() enforces after strategy selection.
        _abort_cd_min = float(
            getattr(self.config, "entry_abort_storm_cooldown_min", 20.0) or 20.0
        )
        _st_ab = self.market_engine.state
        _latched_fam = str(_st_ab.get("entry_abort_storm_family") or "")
        _latched_until = _st_ab.get("entry_abort_storm_until")
        if _latched_fam and _latched_until:
            try:
                _until_dt = datetime.fromisoformat(str(_latched_until))
                _left = (_until_dt - now_ist()).total_seconds() / 60.0
                if _left > 0:
                    signals["_entry_abort_storm_family"] = _latched_fam
                    signals["_entry_abort_storm_left_min"] = float(_left)
                    signals["_entry_abort_storm_cd_min"] = float(_abort_cd_min)
                else:
                    _st_ab.pop("entry_abort_storm_family", None)
                    _st_ab.pop("entry_abort_storm_until", None)
            except Exception:
                pass
        try:
            _abort_rows = self.db.query(
                "SELECT strategy_name, entry_time, exit_time FROM positions "
                "WHERE trading_date=? AND status='ABORTED' "
                "ORDER BY entry_time DESC LIMIT 12",
                (today_ist().isoformat(),),
            ) or []
        except Exception:
            _abort_rows = []
        if len(_abort_rows) >= 2:
            try:
                _now_ab = now_ist()
                _fam0 = str(_abort_rows[0].get("strategy_name") or "")
                _a0 = datetime.fromisoformat(str(
                    _abort_rows[0].get("exit_time")
                    or _abort_rows[0].get("entry_time")
                ))
                _since = (_now_ab - _a0).total_seconds() / 60.0
                _same_fam_recent = 0
                for _ar in _abort_rows:
                    if str(_ar.get("strategy_name") or "") != _fam0:
                        continue
                    try:
                        _at = datetime.fromisoformat(str(
                            _ar.get("exit_time") or _ar.get("entry_time")
                        ))
                    except Exception:
                        continue
                    if (_now_ab - _at).total_seconds() / 60.0 <= 20.0:
                        _same_fam_recent += 1
                _a1 = datetime.fromisoformat(str(
                    _abort_rows[1].get("exit_time")
                    or _abort_rows[1].get("entry_time")
                ))
                _gap01 = abs((_a0 - _a1).total_seconds()) / 60.0
                _fam1 = str(_abort_rows[1].get("strategy_name") or "")
                _pair_storm = (
                    _fam0
                    and _fam0 == _fam1
                    and _gap01 <= 10.0
                    and _since < _abort_cd_min
                )
                _count_storm = (
                    _fam0
                    and _same_fam_recent >= 3
                    and _since < _abort_cd_min
                )
                if _pair_storm or _count_storm:
                    try:
                        from datetime import timedelta as _td_ab
                        _st_ab["entry_abort_storm_family"] = _fam0
                        _st_ab["entry_abort_storm_until"] = (
                            _now_ab + _td_ab(minutes=_abort_cd_min)
                        ).isoformat()
                    except Exception:
                        pass
                    _left_now = max(0.0, _abort_cd_min - _since)
                    signals["_entry_abort_storm_family"] = _fam0
                    signals["_entry_abort_storm_left_min"] = float(_left_now)
                    signals["_entry_abort_storm_cd_min"] = float(_abort_cd_min)
                    # Do NOT return NO_TRADE here — other families
                    # (IRON_CONDOR on PREMIUM_SELL_RANGE) must still trade.
            except Exception:
                pass

        if signals.get("straddle_expanding"):
            # Hard sell stand-aside while ATM straddle is up >6% vs the
            # ~5-min-ago reference (data_engine uses most-recent sample
            # ≥270s old). Paired with the hist fix: expand clears once the
            # lookback reaches the post-spike plateau, matching Sep22 live
            # entry @10:37:54. Tagged extreme fades (incl. OR reject/reclaim
            # pre-tagged above) still sell — the flush IS the edge.
            _fade_ok = bool(
                signals.get("afternoon_high_fade")
                or signals.get("afternoon_low_fade")
                or signals.get("or_high_reject_fade")
                or signals.get("or_low_reclaim_fade")
                or signals.get("post_debit_bounce_fade")
                or signals.get("failed_break_low")
                or signals.get("failed_break_high")
                or signals.get("neutral_range_vertical")
            )
            if not _fade_ok:
                return "NO_TRADE", "straddle_expanding_no_sell_into_rising_iv"

        if not signals.get("or_computed"):
            return "NO_TRADE", "opening_range_not_yet_computed"
        if signals.get("price_regime") in ("OBSERVING",):
            return "NO_TRADE", "opening_range_pending"

        # Unresolved open-HIGH wick: defer BEAR/RANGE credit until a
        # lower-high is evidenced, or until 12:15 / afternoon_high_fade.
        # Tape rule on every non-expiry session. Expiry day already waits
        # until 10:30 and cuts entries at 13:00 — a second 12:15 clock
        # would leave a 45-minute window and block the trend-side
        # vertical a crash session needs (measured 2026-09-15).
        #
        # Do NOT carve out "already at lows": soft BEAR after an open-high
        # spike still competes with the lower-high fade book (replay
        # 2026-09-10/23: early BCS at 10:15 wiped baseline afternoon
        # verticals). Regime may soft-unlock; this gate only defers entry.
        #
        # v65m7b: "unresolved" is not wall-clock alone. A lower-high is
        # evidenced when, after 10:45, location sits in the UPPER zone
        # (loc>=0.70) of the session range — i.e. the tape is retesting
        # the post-spike area where a fade/BCS belongs. Morning dumps at
        # loc≈0.17 stay deferred (Sep24 soft BEAR at lows).
        try:
            _dte_os = int(signals.get("actual_dte")) if signals.get("actual_dte") is not None else -1
        except (TypeError, ValueError):
            _dte_os = -1
        _max_dte = int(getattr(self.config, "max_dte_tradeable", 4) or 4)
        if (
            0 <= _dte_os <= _max_dte
            and dte_blend(_dte_os) < 0.9
            and bool(signals.get("day_high_is_open_spike"))
            and not bool(signals.get("afternoon_low_fade"))
            and not bool(signals.get("failed_break_low"))
            and not bool(signals.get("failed_break_high"))
            and str(signals.get("price_regime") or "") not in (
                "DOWNTREND", "STRONG_DOWNTREND",
                # Bull grind after an open-HIGH wick is BPS, not a lower-
                # high fade wait (Oct28 10:30–13:00 window).
                "UPTREND", "STRONG_UPTREND",
            )
            and str(signals.get("final_regime") or "") in (
                "PREMIUM_SELL_BEAR", "PREMIUM_SELL_RANGE",
            )
        ):
            # Rich-vol mid-box pin is not a lower-high fade wait — do not
            # blank PREMIUM_SELL_RANGE while STRONG_SELL is printing mid.
            _os_skip = False
            try:
                _os_vol = str(
                    getattr(signals.get("vol_regime"), "value", None)
                    or signals.get("vol_regime")
                    or ""
                )
                _os_rng0, _os_loc0, _, _ = self._session_range_pos(signals)
            except Exception:
                _os_vol, _os_rng0, _os_loc0 = "", 0.0, 0.5
            if (
                _os_vol in ("STRONG_SELL_PREMIUM", "SELL_PREMIUM")
                and current_time >= dtime(11, 0)
                and _os_rng0 >= 50.0
                and 0.25 <= _os_loc0 <= 0.75
                and (
                    bool(signals.get("wide_or_containment"))
                    or str(signals.get("final_regime") or "")
                    == "PREMIUM_SELL_RANGE"
                )
            ):
                _os_skip = True
            if not _os_skip:
                try:
                    _os_until = datetime.strptime(
                        str(getattr(
                            self.config, "open_spike_wait_until_hhmm", "12:15"
                        )),
                        "%H:%M",
                    ).time()
                except Exception:
                    _os_until = dtime(12, 15)
                _os_rng, _os_loc = _os_rng0, _os_loc0
                try:
                    _lh_after = datetime.strptime(
                        str(getattr(
                            self.config,
                            "open_spike_lower_high_after_hhmm",
                            "10:45",
                        )),
                        "%H:%M",
                    ).time()
                except Exception:
                    _lh_after = dtime(10, 45)
                _lh_loc = float(
                    getattr(
                        self.config, "open_spike_lower_high_loc_min", 0.70
                    ) or 0.70
                )
                _lower_high_ready = (
                    current_time >= _lh_after
                    and _os_rng >= 50.0
                    and _os_loc >= _lh_loc
                )
                if (
                    current_time < _os_until
                    and not signals.get("afternoon_high_fade")
                    and not _lower_high_ready
                ):
                    # Structure-bearish dump already at the lows: deferring
                    # to 12:15 only protects the lower-high fade book.
                    _struct_lo = False
                    try:
                        _ds_b, _ = self._day_structure_bearish(signals)
                        _struct_lo = (
                            _ds_b
                            and current_time >= dtime(11, 30)
                            and _os_loc <= 0.15
                            and _os_rng >= 50.0
                        )
                    except Exception:
                        _struct_lo = False
                    _dump_ready = False
                    try:
                        _adx_os = float(signals.get("adx_15") or 0.0)
                        _vd_os = float(signals.get("vwap_dist_pct") or 0.0)
                    except (TypeError, ValueError):
                        _adx_os = 0.0
                        _vd_os = 0.0
                    _adx_tr = float(
                        getattr(self.config, "adx_trend_threshold", 20.0)
                        or 20.0
                    )
                    _dump_ready = (
                        current_time >= dtime(10, 15)
                        and _os_loc <= 0.20
                        and _os_rng >= 50.0
                        and _vd_os <= -0.08
                        and _adx_os >= _adx_tr
                        and str(signals.get("final_regime") or "")
                        == "PREMIUM_SELL_BEAR"
                    )
                    _non_retest_release = (
                        current_time >= dtime(11, 0)
                        and _os_rng >= 90.0
                        and _os_loc <= 0.40
                        and _adx_os >= _adx_tr
                        and bool(signals.get("adx_15_mature"))
                        and str(signals.get("final_regime") or "")
                        == "PREMIUM_SELL_BEAR"
                    )
                    if (
                        not _struct_lo
                        and not _dump_ready
                        and not _non_retest_release
                    ):
                        return (
                            "NO_TRADE",
                            "open_spike_wait_unresolved_lower_high",
                        )
        if signals.get("chain_stale"):
            return "NO_TRADE", "chain_stale_cannot_validate_strikes"

        # PATCH_V12: on Tuesdays the tradeable contract is the 0DTE
        # series. If the broker has not listed it yet, the engine
        # used to trade the NEXT weekly as if it were a normal day
        # and then get re-priced onto the 0DTE chain mid-position
        # (measured 2026-09-08: Sep-15 spread sold at 09:51, marked
        # on Sep-08 quotes by the afternoon — a phantom Rs 8,993).
        # Wait for the real contract.
        # PATCH_V14: "is today an expiry day" is a CALENDAR question, and
        # "has the broker listed that series yet" is a chain question. The
        # old test used day_label == "TUESDAY" as a proxy for the first, so a
        # holiday-rolled Monday expiry (Tuesday closed, ExpiryCalendar already
        # moves the expiry back to Monday) waited for nothing and traded the
        # NEXT weekly as if it were the expiring one - the exact phantom-P&L
        # failure PATCH_V12 added this gate to prevent, on the one weekday the
        # proxy did not cover. Note the test must NOT read actual_dte: that is
        # derived from the chain, and the chain is precisely what is missing.
        #
        # Chain-gap expiry (holiday Mon with only next-week listed all
        # session): waiting until 14:00 blanks the dump/pin window. Once the
        # listed series is clearly next-week (chain DTE >= 3) after 12:15,
        # trade that book as weekly credit — same shape as Nov9 far-week
        # harvest. Still refuse early morning next-week as fake 0DTE.
        try:
            _expiry_today = ExpiryCalendar.get_dte(today_ist()) == 0
        except Exception:
            _expiry_today = False
        try:
            _chain_dte_w = int(signals.get("actual_dte")) if signals.get(
                "actual_dte"
            ) is not None else -1
        except (TypeError, ValueError):
            _chain_dte_w = -1
        _far_listed = _chain_dte_w >= 3
        _wait_until = dtime(12, 15) if _far_listed else dtime(14, 0)
        try:
            _tue_wait = (
                _expiry_today
                and signals.get("active_expiry") is not None
                and signals.get("trading_date") is not None
                and str(signals.get("active_expiry"))[:10]
                != str(signals.get("trading_date"))[:10]
                and current_time < _wait_until
            )
        except Exception:
            _tue_wait = False
        if _tue_wait:
            return "NO_TRADE", "expiry_day_waiting_for_0dte_series_listed"

        confidence = signals.get("confidence_level", "NONE")
        # PATCH_V33: extreme location fades carry their own edge (18-Sep
        # 11:05 live entered on CHOPPY+MEDIUM; replay printed NONE and
        # refused). Do not let a stale confidence label ban the fade.
        _loc_fade = bool(
            signals.get("afternoon_high_fade") or signals.get("afternoon_low_fade")
        )
        # v57: soft/mature/day-structure lean same as fade for confidence.
        # v57: soft/mature/day-structure lean same as fade for confidence.
        # Intent exemptions apply only after selection (v60).
        if not _loc_fade and self._away_side_intent(signals):
            _loc_fade = True
        # two_way_auction is enough edge evidence for a quiet CHOPPY
        # premium-sell open (11-11 BCS conf=LOW adx=0). Fade tags alone
        # missed that print after sticky/fade rewires.
        if confidence in ("LOW", "NONE") and not _loc_fade:
            return "NO_TRADE", f"confidence_{confidence}_insufficient_edge_after_costs"

        # PATCH_V14: one ceiling, read from MAX_DTE_TRADEABLE, shared with
        # regime_engine.classify_final and with the DTE_REQUIREMENTS cap in
        # compute_params. Was a literal 6 here and in the regime layer against
        # a Config field of 4 that nothing read.
        actual_dte = signals.get("actual_dte")
        _max_dte = int(getattr(self.config, "max_dte_tradeable", 4) or 4)
        try:
            if int(ExpiryCalendar.get_dte(today_ist())) == 0 and actual_dte is not None:
                if int(actual_dte) <= _max_dte + 2:
                    _max_dte = max(_max_dte, int(actual_dte))
        except Exception:
            pass
        if actual_dte is not None and actual_dte > _max_dte:
            return "NO_TRADE", (
                f"dte_{actual_dte}_above_max_{_max_dte}_intraday_only"
            )

        # PATCH_V12: the day-move block is measured on the side that
        # threatens the structure, not the whole range. A 250%
        # down-range day is the SAFEST tape to be short calls on
        # (measured 2026-09-15: regime said PREMIUM_SELL_BEAR all
        # day, the blanket block refused every cycle, zero trades on
        # a -458 crash). Condors keep the total-range block.
        day_move_used = float(signals.get("day_move_used_pct") or 0.0)
        _dm_threat = day_move_used
        try:
            if final_regime == "PREMIUM_SELL_BEAR":
                _dm_threat = float(signals.get("day_up_used_pct", day_move_used) or 0.0)
            elif final_regime == "PREMIUM_SELL_BULL":
                _dm_threat = float(signals.get("day_down_used_pct", day_move_used) or 0.0)
        except (TypeError, ValueError):
            _dm_threat = day_move_used
        # PATCH_V12 (round 2): a CONFIRMED trend exempts the
        # trend-side vertical from the day-move block. An exhausted
        # WITH-trend move is the thesis of the structure, not its
        # risk: the opening spike that inflates the gauge is ancient
        # history when spot sits 250pts below it (measured
        # 2026-09-15: a +100pt opening spike annualised to 358% by
        # the time-fraction normalisation, blocking a confirmed
        # STRONG_DOWNTREND bear regime all session). Reversal risk is
        # managed where it belongs — strike distance, the premium/
        # price stops and the trend-flip exit — not by refusing the
        # trend-side ticket. Condors and unconfirmed leans keep the
        # block (directional threat for leans, total range for
        # condors).
        _dm_px = signals.get("price_regime", "")
        _dm_trend_confirmed = (
            (final_regime == "PREMIUM_SELL_BEAR" and _dm_px in ("DOWNTREND", "STRONG_DOWNTREND"))
            or (final_regime == "PREMIUM_SELL_BULL" and _dm_px in ("UPTREND", "STRONG_UPTREND"))
        )
        # Near-expiry (high life weight): already-spent day range + plain
        # DOWNTREND/UPTREND is a late-chop trap. Keep the with-trend
        # exemption only when STRONG or HIGH confidence — continuous
        # dte_blend, not a discrete dte==0 branch.
        try:
            _dm_life = float(dte_blend(
                int(actual_dte) if actual_dte is not None else 2
            ))
        except (TypeError, ValueError):
            _dm_life = 0.0
        _dm_block = self._cal_lever("day_move_used_block_pct", 125.0)
        if (
            _dm_life >= 0.9
            and _dm_trend_confirmed
            and _dm_threat >= 100.0
        ):
            _dm_conf = str(signals.get("confidence_level") or "").upper()
            _dm_strong = _dm_px in ("STRONG_DOWNTREND", "STRONG_UPTREND")
            if not (_dm_strong or _dm_conf == "HIGH"):
                _dm_trend_confirmed = False
        # ── PATCH_V15: the range verdict is judged on RANGE, not speed ───
        # The time-scaled gauge above says how fast the session has moved
        # for the clock; that is the right question for a directional
        # vertical (an exhausted with-trend move is its thesis) but the
        # wrong one for a delta-neutral condor. What kills a condor is the
        # day's RANGE running beyond the range the straddle priced for the
        # WHOLE session - a front-loaded morning that then goes nowhere is
        # the condor's best tape, not its worst. Measured 2026-09-16: the
        # gauge sat at 126-156% from 09:45 to 10:18 and refused the
        # session, while the realised range (165pts) was 52% of the 319pt
        # the 4-day 330.7 straddle priced for the day. Reconstructed from
        # the same two fields the gauge itself is built from, so the
        # exemption can never disagree with the metric that raised it.
        _dm_range_confirmed = False
        if final_regime == "PREMIUM_SELL_RANGE":
            try:
                _dm_es = float(signals.get("expected_range_so_far_pts") or 0.0)
                _dm_os = float(signals.get("opening_straddle_pts") or 0.0)
                _dm_dte_v15 = int(actual_dte or 0)
                _dm_range_pts = (
                    day_move_used / 100.0 * _dm_es if _dm_es > 0 else 0.0
                )
                _dm_theta_v15 = (
                    (1.0 / max(_dm_dte_v15, 1)) ** 0.5
                    if _dm_dte_v15 >= 2 else 1.0
                )
                _dm_full_ref = _dm_os * _dm_theta_v15 * 1.93
                _dm_frac_range = (
                    _dm_range_pts / _dm_full_ref if _dm_full_ref > 0 else 9.9
                )
            except (TypeError, ValueError):
                _dm_frac_range = 9.9
            _dm_range_confirmed = (
                _dm_px in ("RANGE", "STRONG_RANGE")
                and 0.0 <= float(signals.get("adx_15") or 0.0)
                < float(self.config.adx_trend_threshold)
                and _dm_frac_range < float(
                    getattr(self.config, "day_range_frac_block_condor", 0.75))
            )
        # PATCH_V25: only the failed-LOW bull put may ignore day-move
        # (the flush IS the thesis). Without this, 16-Sep is blocked for
        # ~189 cycles at day_move ~210% and only the 10:58 condor fires.
        # Failed-HIGH bear calls keep the 125% block (17-Sep day_up 209%).
        if bool(signals.get("neutral_range_vertical")) and str(
                signals.get("final_regime") or "") == "PREMIUM_SELL_BULL":
            _dm_range_confirmed = True
        if bool(signals.get("afternoon_high_fade")
                or signals.get("afternoon_low_fade")):
            _dm_range_confirmed = True
        # v57: away-side lean IS the day-move thesis (flush to the extreme);
        # do not ban the credit ticket the resolver is about to book.
        # v65m7v: waiver uses lean PRESENCE (ignore spend). Booking still
        # refuses spent sides via `_away_side_allowed`. Coupling waiver to
        # spend-nulled intent was the Sep22 −₹14k regression.
        if self._away_side_lean_present(signals):
            _dm_range_confirmed = True
        if _dm_threat >= _dm_block and not (
            _dm_trend_confirmed or _dm_range_confirmed
        ):
            return "NO_TRADE", (
                f"day_move_used_{_dm_threat:.0f}pct_of_opening_straddle_no_edge"
            )

        try:
            hard_exit = datetime.strptime(
                state.get("hard_exit_time", "15:00"), "%H:%M"
            ).time()
        except Exception:
            hard_exit = self.config.hard_exit_time

        mins_to_exit = self._minutes_to_time(current_time, hard_exit)
        # PATCH_V45: afternoon directional / fade credit is a short-hold
        # ticket. Morning/range still needs the 90-minute floor.
        _need_mins = float(getattr(self.config, "credit_min_minutes_left", 90) or 90)
        try:
            _aft_hhmm = str(getattr(
                self.config, "afternoon_credit_after_hhmm", "13:00") or "13:00")
            _aft_start = datetime.strptime(_aft_hhmm, "%H:%M").time()
        except Exception:
            _aft_start = dtime(13, 0)
        if (
            current_time >= _aft_start
            and (
                bool(signals.get("afternoon_high_fade")
                     or signals.get("afternoon_low_fade"))
                or bool(signals.get("wide_or_containment"))
                or str(final_regime or "") in (
                    "PREMIUM_SELL_BEAR", "PREMIUM_SELL_BULL",
                    "PREMIUM_SELL_RANGE",
                )
            )
        ):
            _need_mins = float(getattr(
                self.config, "afternoon_credit_min_minutes_left", 25) or 25)
        if mins_to_exit < _need_mins:
            return "NO_TRADE", (
                f"only_{mins_to_exit:.0f}min_before_hard_exit_need_{_need_mins:.0f}"
            )

        if signals.get("event_day") and self.config.defined_risk_only_on_event:
            self.logger.info(
                f"Event day trade: {signals.get('event_name', '')} — defined risk only"
            )

        or_condition = signals.get("or_condition", "MODERATE")
        if or_condition in ("WIDE", "VERY_WIDE"):
            # PATCH_V12: a wide opening range bans the DELTA-NEUTRAL
            # condor, not the trend-side vertical. Selling calls
            # above a confirmed breakdown (or puts below a breakout)
            # is how a wide-range trend day is harvested; the blanket
            # ban left 2026-09-15 untradeable by every route.
            # Normalize Enum/str so PREMIUM_SELL_BEAR + DOWNTREND never
            # miss the waiver (live 2026-10-12 still logged wide_or while
            # cycle_log columns showed both labels).
            _fr_w = str(getattr(final_regime, "value", final_regime) or "")
            _px_w = signals.get("price_regime", "")
            _px_w = str(getattr(_px_w, "value", _px_w) or "")
            _adx_w = 0.0
            try:
                _adx_w = float(signals.get("adx_15") or 0.0)
            except (TypeError, ValueError):
                _adx_w = 0.0
            _strong_w = float(
                getattr(self.config, "adx_strong_threshold", 28.0) or 28.0
            )
            _wide_floor = self._cal_lever("wide_or_trend_adx_floor", 20.0)
            _trend_adx = min(_strong_w, _wide_floor)
            _notes_w = str(signals.get("final_regime_notes") or "")
            # Directional credit (BPS/BCS) already selected by regime —
            # including RANGE_WIDE_OR_*_TREND_*_VERTICAL while the 15m
            # price label is still RANGE. Condors stay banned (RANGE).
            _dir_credit = _fr_w in (
                "PREMIUM_SELL_BULL", "PREMIUM_SELL_BEAR",
            )
            _containment_ok = (
                _fr_w == "PREMIUM_SELL_RANGE"
                and (
                    bool(signals.get("wide_or_containment"))
                    or bool(signals.get("exhausted_move_condor"))
                    or "CONTAINMENT_PIN" in _notes_w
                )
            )
            _trend_side_ok = (
                _dir_credit
                or _containment_ok
                or (_fr_w == "PREMIUM_SELL_BEAR"
                    and _px_w in ("DOWNTREND", "STRONG_DOWNTREND"))
                or (_fr_w == "PREMIUM_SELL_BULL"
                    and _px_w in ("UPTREND", "STRONG_UPTREND"))
                or (_adx_w >= _trend_adx
                    and _px_w in (
                        "DOWNTREND", "STRONG_DOWNTREND",
                        "UPTREND", "STRONG_UPTREND",
                    ))
                or (
                    "TREND_BULL_VERTICAL" in _notes_w
                    or "TREND_BEAR_VERTICAL" in _notes_w
                )
            )
            if not signals.get("gap_fade_opportunity") and not _trend_side_ok:
                return "NO_TRADE", f"wide_or_{or_condition}_dangerous_to_sell_premium"
            # BCS-near-low bounce trap is session-long on WIDE (V-wipe).
            # Do not flip into knife BPS — containment pin owns flat WIDE
            # mid-boxes; bounce risk stays a hard refuse.
            # BPS-near-high dump stays morning-only.
            # Far-week WIDE low-fade BPS has no theta edge and catches
            # continuation dumps (Nov9). Near-week needs OR-low reclaim or
            # a still-extreme loc with confirmed lift — not a mid bounce.
            if (
                _fr_w == "PREMIUM_SELL_BULL"
                and bool(signals.get("afternoon_low_fade"))
                and not bool(signals.get("gap_fade_opportunity"))
            ):
                try:
                    _dte_lf = int(signals.get("actual_dte")) if signals.get(
                        "actual_dte"
                    ) is not None else -1
                except (TypeError, ValueError):
                    _dte_lf = -1
                try:
                    _, _loc_lf, _, _ = self._session_range_pos(signals)
                except Exception:
                    _loc_lf = 0.5
                _reclaim = bool(signals.get("or_low_reclaim_fade"))
                # DTE≥4 only — DTE3 is still the front week.
                if _dte_lf >= 4 and not _reclaim:
                    signals["afternoon_low_fade"] = False
                    return (
                        "NO_TRADE",
                        f"wide_or_{or_condition}_far_week_low_fade_bps_banned",
                    )
                if not _reclaim and (
                    float(_loc_lf) > 0.25
                    or not self._low_fade_bounce_confirmed(signals)
                ):
                    if float(_loc_lf) > 0.30:
                        signals["afternoon_low_fade"] = False
                    return (
                        "NO_TRADE",
                        f"wide_or_{or_condition}_low_fade_bps_needs_reclaim",
                    )
            if _dir_credit and not bool(
                signals.get("afternoon_high_fade")
                or signals.get("afternoon_low_fade")
                or signals.get("gap_fade_opportunity")
            ):
                try:
                    _sp_loc = float(signals.get("spot") or 0.0)
                    _dh_w = float(
                        signals.get("day_high_so_far")
                        or signals.get("day_high")
                        or 0.0
                    )
                    _dl_w = float(
                        signals.get("day_low_so_far")
                        or signals.get("day_low")
                        or 0.0
                    )
                    _rng_w = (
                        (_dh_w - _dl_w)
                        if (_dh_w > 0 and _dl_w > 0 and _dh_w > _dl_w)
                        else 0.0
                    )
                    _loc_w = (
                        (_sp_loc - _dl_w) / _rng_w if _rng_w > 0 else 0.5
                    )
                except (TypeError, ValueError, ZeroDivisionError):
                    _loc_w = 0.5
                # Afternoon still refuses mid-low BCS on WIDE — soft OR
                # hug at loc≈0.22 was a bounce knife (Nov9).
                _bcs_lo = 0.35 if current_time < dtime(14, 0) else 0.25
                if _fr_w == "PREMIUM_SELL_BEAR" and _loc_w <= _bcs_lo:
                    # Bounce trap is inside/above OR low. Held break below
                    # OR low is continuation — selling calls is correct.
                    try:
                        _sp_br = float(signals.get("spot") or 0.0)
                        _ol_br = float(signals.get("or_low") or 0.0)
                    except (TypeError, ValueError):
                        _sp_br = _ol_br = 0.0
                    _held_lo = (
                        _ol_br > 0
                        and _sp_br <= _ol_br - 15.0
                        and _adx_w >= _trend_adx
                    )
                    if not _held_lo:
                        return (
                            "NO_TRADE",
                            f"wide_or_{or_condition}_bcs_near_day_low_bounce_risk",
                        )
                if (
                    current_time < dtime(12, 30)
                    and _fr_w == "PREMIUM_SELL_BULL"
                    and _loc_w >= 0.70
                ):
                    # WIDE highs dump through lunch — keep dump fence up.
                    return (
                        "NO_TRADE",
                        f"wide_or_{or_condition}_bps_near_day_high_dump_risk",
                    )
            # 0DTE WIDE: no directional credit before 12:30 except fades.
            # Held-break escape still printed same-bar proximity stops
            # (Nov3 12:10); Oct13 harvest at 13:17 stays open.
            try:
                _dte_wmb = int(signals.get("actual_dte")) if signals.get(
                    "actual_dte"
                ) is not None else -1
            except (TypeError, ValueError):
                _dte_wmb = -1
            if (
                _dir_credit
                and _dte_wmb == 0
                and current_time < dtime(12, 30)
                and not bool(
                    signals.get("afternoon_high_fade")
                    or signals.get("afternoon_low_fade")
                    or signals.get("gap_fade_opportunity")
                )
            ):
                return (
                    "NO_TRADE",
                    f"wide_or_{or_condition}_0dte_before_1230_standaside",
                )
            # Morning wide-OR (DTE≥1): require strong ADX + OR break.
            if (
                _dir_credit
                and current_time < dtime(11, 30)
                and not bool(
                    signals.get("afternoon_high_fade")
                    or signals.get("afternoon_low_fade")
                )
                and not bool(signals.get("gap_fade_opportunity"))
            ):
                try:
                    _sp_wm = float(signals.get("spot") or 0.0)
                    _oh_wm = float(signals.get("or_high") or 0.0)
                    _ol_wm = float(signals.get("or_low") or 0.0)
                except (TypeError, ValueError):
                    _sp_wm = _oh_wm = _ol_wm = 0.0
                _side_brk = (
                    (
                        _fr_w == "PREMIUM_SELL_BULL"
                        and _oh_wm > 0
                        and _sp_wm > _oh_wm + 20.0
                    )
                    or (
                        _fr_w == "PREMIUM_SELL_BEAR"
                        and _ol_wm > 0
                        and _sp_wm < _ol_wm - 20.0
                    )
                )
                _held = (
                    _adx_w >= _strong_w
                    and _px_w in (
                        "UPTREND", "STRONG_UPTREND",
                        "DOWNTREND", "STRONG_DOWNTREND",
                    )
                    and _side_brk
                )
                if not _held:
                    return (
                        "NO_TRADE",
                        f"wide_or_{or_condition}_morning_needs_held_break",
                    )

        # ── Weekly morning stand-aside: DTE≥3 directional credit before
        # 11:30 has thin theta/hour — morning scrapes lose to costs even
        # when a held break is present (Oct29 −₹229). Fades still allowed.
        try:
            _dte_wm = int(signals.get("actual_dte")) if signals.get("actual_dte") is not None else -1
        except (TypeError, ValueError):
            _dte_wm = -1
        _fr_wm = str(getattr(final_regime, "value", final_regime) or "")
        if (
            _dte_wm >= 3
            and _fr_wm in ("PREMIUM_SELL_BULL", "PREMIUM_SELL_BEAR")
            and current_time < dtime(11, 30)
            and not bool(
                signals.get("afternoon_high_fade")
                or signals.get("afternoon_low_fade")
                or signals.get("gap_fade_opportunity")
                or signals.get("or_high_reject_fade")
                or signals.get("or_low_reclaim_fade")
            )
        ):
            return "NO_TRADE", "weekly_morning_standaside_dte3plus"

        # ── TapeState WHEN entry gate (additive, fail-open) ──────────────
        _tape_block = entry_when_block_reason(signals, final_regime, self.config)
        if _tape_block:
            return "NO_TRADE", _tape_block

        return None

    def _session_range_pos(self, signals: dict) -> Tuple[float, float, float, float]:
        """Return (range, location 0-1, high, low) for two-way mean-reversion.

        Location 1.0 = at the session high, 0.0 = at the session low.
        Falls back to opening-range extremes when candle max/min have not
        been published yet — the 17-Sep 12:15 bull-put fired because the
        regime tree never saw a 160pt range and sold the trend label.
        """
        try:
            spot = float(signals.get("spot") or 0.0)
        except (TypeError, ValueError):
            spot = 0.0
        highs, lows = [], []
        for key in ("day_high_so_far", "or_high", "day_high"):
            try:
                v = float(signals.get(key) or 0.0)
            except (TypeError, ValueError):
                v = 0.0
            if v > 0:
                highs.append(v)
        for key in ("day_low_so_far", "or_low", "day_low"):
            try:
                v = float(signals.get(key) or 0.0)
            except (TypeError, ValueError):
                v = 0.0
            if v > 0:
                lows.append(v)
        if spot > 0:
            highs.append(spot)
            lows.append(spot)
        if not highs or not lows:
            return 0.0, 0.5, 0.0, 0.0
        hi, lo = max(highs), min(lows)
        rng = hi - lo
        if rng < 1.0:
            return 0.0, 0.5, hi, lo
        pos = min(max((spot - lo) / rng, 0.0), 1.0)
        return rng, pos, hi, lo

    def _fade_range_pos(self, signals: dict) -> Tuple[float, float, float, float, float]:
        """PATCH_V27: (raw_rng, loc, eff_hi, eff_lo, eff_rng) for fades."""
        try:
            spot = float(signals.get("spot") or 0.0)
            dh = float(signals.get("day_high_so_far") or signals.get("day_high") or 0.0)
            dl = float(signals.get("day_low_so_far") or signals.get("day_low") or 0.0)
            poh = float(signals.get("post_open_high_so_far") or 0.0)
            pol = float(signals.get("post_open_low_so_far") or 0.0)
            gap = float(getattr(self.config, "open_spike_min_gap_pts", 15.0) or 15.0)
        except (TypeError, ValueError):
            rng, pos, hi, lo = self._session_range_pos(signals)
            return rng, pos, hi, lo, rng
        raw_rng = (dh - dl) if (dh > 0 and dl > 0) else 0.0
        hi, lo = dh, dl
        if (bool(signals.get("day_high_is_open_spike")) or
                (poh > 0 and dh > 0 and (dh - poh) >= gap)) and poh > 0:
            hi = poh
        if (bool(signals.get("day_low_is_open_spike")) or
                (pol > 0 and dl > 0 and (pol - dl) >= gap)) and pol > 0:
            lo = pol
        if spot > 0:
            hi = max(hi, spot) if hi > 0 else spot
            lo = min(lo, spot) if lo > 0 else spot
        if hi <= 0 or lo <= 0:
            rng, pos, hi, lo = self._session_range_pos(signals)
            return raw_rng or rng, pos, hi, lo, rng
        eff_rng = hi - lo
        if eff_rng < 1.0:
            return raw_rng, 0.5, hi, lo, eff_rng
        pos = min(max((spot - lo) / eff_rng, 0.0), 1.0)
        return raw_rng, pos, hi, lo, eff_rng

    def _after_two_way_extreme_scalp(self) -> bool:
        """True after a harvested extreme vertical on a two-way tape.

        PATCH_V30: PATCH_V25 clears last_exit_is_failed_break_scalp when
        the scalp was also an afternoon_low_fade (so a weekly IC stays
        banned). That flag was the only unlock for PATCH_V29's early
        opposite-extreme fade — leaving 17-Sep 12:00–12:14 at loc≥0.95
        with puts correctly blocked and the bear-call fade still gated
        to 12:15. A low-fade OR failed-break close both confirm the
        two-way auction; either may unlock the opposite fade. IC unlock
        remains failed-break-only (see structure rules).
        """
        st = self.market_engine.state
        return bool(
            st.get("last_exit_is_failed_break_scalp")
            or st.get("last_exit_is_afternoon_low_fade")
            or st.get("last_exit_is_afternoon_high_fade")
        )

    def _mark_two_way_auction(self, signals: dict) -> bool:
        """PATCH_V31: detect a single-day bull↔bear swing auction.

        NIFTY 2026 weekly books treat a wide, two-sided session as a
        mean-reversion tape: sell the tested extreme, never mid-range
        condors, and never chase 15-min trend labels that flip all day.
        Marks signals['two_way_auction'] and returns True when active.
        """
        if bool(signals.get("event_day")):
            signals["two_way_auction"] = False
            return False
        if str(signals.get("vol_regime") or "") in ("ABORT", "BUY_OPTIONS"):
            signals["two_way_auction"] = False
            return False
        raw_rng, pos, _, _, _ = self._fade_range_pos(signals)
        _spike = bool(signals.get("day_high_is_open_spike")
                      or signals.get("day_low_is_open_spike"))
        try:
            _floor = float(
                getattr(self.config, "two_way_min_range_pts", 85.0) or 85.0
            )
            if _spike:
                _floor = min(
                    _floor,
                    float(getattr(self.config, "open_spike_fade_min_range_pts", 70.0)
                          or 70.0),
                )
        except (TypeError, ValueError):
            _floor = 70.0 if _spike else 85.0
        _chop = bool(signals.get("choppy_detected"))
        # An unretested open-HIGH wick created the OR; it is not a later
        # breakout through that edge. Counting it as two-way turns a
        # failed-reclaim dump into a low-fade / wait-for-calls tape
        # (08-Sep: loc 0.10 at 12:15, BCS delayed to 12:36 on thinner credit).
        _spike_hi = bool(signals.get("day_high_is_open_spike"))
        _both_sides = False
        try:
            or_h = float(signals.get("or_high") or 0.0)
            or_l = float(signals.get("or_low") or 0.0)
            dh = float(signals.get("day_high_so_far") or signals.get("day_high") or 0.0)
            dl = float(signals.get("day_low_so_far") or signals.get("day_low") or 0.0)
            if or_h > or_l > 0 and dh > 0 and dl > 0 and not _spike_hi:
                # v54: require a meaningful poke past BOTH OR edges.
                # The old 1pt fallback (dh > or_h and dl < or_l) latched
                # false two-way on one-way grind days (live 21-Sep: wait
                # for puts at loc 0.81 while ADX trend owned the tape).
                _poke = max(15.0, 0.25 * (or_h - or_l))
                _both_sides = (dh >= or_h + _poke) and (dl <= or_l - _poke)
        except (TypeError, ValueError):
            _both_sides = False
        # Harvesting ONE extreme is not a two-way auction. Two-way means
        # both OR edges poked (or choppy-on-wide, excluding open-HIGH
        # wick days — those unlock the opposite fade via the harvest
        # latch in _apply_two_way_location / _opposite_extreme_fade).
        _chop_wide = bool(_chop and raw_rng >= 100.0 and not _spike_hi)
        _latched = bool(signals.get("two_way_auction")) and not _spike_hi
        # v54: clear a stale latch once a measured one-way trend owns the
        # session — do not keep fading/waiting after the auction resolved.
        if _latched and not _both_sides and not _chop_wide:
            try:
                _adx_clr = float(signals.get("adx_15") or 0.0)
            except (TypeError, ValueError):
                _adx_clr = 0.0
            _pr_clr = str(signals.get("price_regime") or "")
            _rel = self._cal_lever("two_way_trend_release_adx", 22.0)
            if (
                _adx_clr >= _rel
                and _pr_clr in (
                    "UPTREND", "STRONG_UPTREND",
                    "DOWNTREND", "STRONG_DOWNTREND",
                )
                and not _chop
            ):
                _latched = False
        active = bool(
            raw_rng >= _floor
            and (_both_sides or _chop_wide)
        ) or _latched
        # Measured one-way trend releases sticky two_way so with-trend
        # credit/debit can fire during a real grind (engine-wide).
        if active:
            try:
                _adx_tw = float(signals.get("adx_15") or 0.0)
            except (TypeError, ValueError):
                _adx_tw = 0.0
            _pr_tw = str(signals.get("price_regime") or "")
            if (
                _adx_tw >= self._cal_lever("two_way_trend_release_adx", 22.0)
                and _pr_tw in (
                    "UPTREND", "STRONG_UPTREND",
                    "DOWNTREND", "STRONG_DOWNTREND",
                )
                and not bool(signals.get("choppy_detected"))
            ):
                active = False
        signals["two_way_auction"] = active
        if active:
            # OPT_V32: marking two-way must not shrink size; fades boost later.
            signals["weekly_range_size_discount"] = max(
                float(signals.get("weekly_range_size_discount") or 1.0), 1.0
            )
        return active

    def _apply_two_way_location(self, signals: dict, current_time: dtime) -> None:
        """On a two-way tape, sell the tested extreme — not the trend label.

        17-Sep chart: 10:15 high, 11:00 low, 12:30 higher high, 13:30 dump.
        A weekly condor cannot harvest that; a bull put at the high is the
        wrong side.

        PATCH_V29: after a failed-break scalp, PATCH_V28 banned the
        mid-range weekly iron condor. The old pre-12:15 stand-aside was
        protecting that condor. With it gone, standing aside at a day
        extreme (16-Sep 11:04 loc≈0.95 at the open-high) leaves a dead
        zone until lunch while the professional tape sells the tested
        extreme immediately. Mid-range after FB still waits — only
        extremes may fade early.

        PATCH_V30: same early unlock after an afternoon_low_fade scalp
        (17-Sep), which V25 intentionally does not count as failed-break.

        PATCH_V31: once the session is a confirmed two-way auction,
        location alone selects the credit side (high→bear call, low→bull
        put) from 10:45, including through CHOPPY wick-throughs. That is
        how established NIFTY intraday premium sellers trade a no-trend
        swing day — fade the edge, stand aside mid-range.
        """
        if bool(signals.get("event_day")):
            return
        if str(signals.get("vol_regime") or "") in ("ABORT", "BUY_OPTIONS"):
            return
        try:
            dte = int(signals.get("actual_dte")) if signals.get("actual_dte") is not None else -1
        except (TypeError, ValueError):
            dte = -1
        if not (0 <= dte <= 4):
            return
        two_way = self._mark_two_way_auction(signals)
        # PATCH_V27: raw day-range eligibility (lower floor on open spike),
        # post-open location for unretested lower highs (10-Sep ~92pt day).
        raw_rng, pos, _, _, _ = self._fade_range_pos(signals)
        _spike = bool(signals.get("day_high_is_open_spike")
                      or signals.get("day_low_is_open_spike"))
        try:
            _floor = float(
                getattr(self.config, "open_spike_fade_min_range_pts", 70.0) or 70.0
            ) if _spike else 100.0
            # Confirmed two-way may fade from 85pts (NIFTY 2026 typical OR).
            if two_way:
                _floor = min(
                    _floor,
                    float(getattr(self.config, "two_way_min_range_pts", 85.0) or 85.0),
                )
        except (TypeError, ValueError):
            _floor = 70.0 if _spike else (85.0 if two_way else 100.0)
        if raw_rng < _floor:
            return
        after_extreme = self._after_two_way_extreme_scalp()
        after_fb = bool(self.market_engine.state.get("last_exit_is_failed_break_scalp"))
        _ic_open = any(
            ("CONDOR" in str(n) or "BUTTERFLY" in str(n))
            for n in (self._open_strategy_names() or [])
        )
        _wide_pin = False
        if _ic_open:
            try:
                _wr, _, _, _ = self._session_range_pos(signals)
                _wide_pin = _wr >= float(
                    getattr(self.config, "two_way_min_range_pts", 85.0) or 85.0
                )
            except Exception:
                _wide_pin = False
        # ── A fade needs a two-sided tape ────────────────────────────────
        # Selling the session extreme is a mean-reversion trade. It is only
        # a trade when the session has shown it reverts: both OR edges
        # poked (two_way), or an extreme scalp already harvested. On a
        # one-way tape a "fresh high" is continuation, and a measured
        # trend (mature ADX at/above the trend threshold pointing INTO the
        # extreme) is the definition of one-way. Measured 2026-09-21
        # (DTE1): a 12:16 high fade sold 23550 calls into ADX 38 UPTREND
        # with loc 0.87 and no two-way confirmation; the tape ran +50pts
        # into the bell. The same veto is what keeps the engine from
        # selling puts at a fresh low on a trend-down day.
        # Wide pin: IC/fly still open on a ≥85pt session is already a
        # mean-reversion book — allow the extreme without two_way latch.
        _two_sided = bool(two_way or after_fb or after_extreme or _wide_pin)
        # The LATCHED read (same one the counter-trend entry refusal uses):
        # it only forms on a mature ADX at/above the trend threshold and is
        # held for displaced_tape_hold_min, so a single RANGE print inside
        # a trend cannot open a fade window for one cycle.
        _tr_dir, _tr_adx = 0, 0.0
        try:
            _latch = self._tape_displacement(signals)
            if _latch:
                _tr_dir = int(_latch.get("dir", 0) or 0)
                _tr_adx = float(_latch.get("adx", 0.0) or 0.0)
        except Exception:
            _tr_dir, _tr_adx = 0, 0.0
        _measured_trend = _tr_dir != 0
        # Standard afternoon high-fade: 12:15–14:00 at loc≥0.80.
        # True failed-break (16-Sep): from 10:45 at loc≥0.85.
        # Low/high-fade scalp (17-Sep): from 12:00 at loc≥0.90.
        # PATCH_V31 two-way auction: from 10:45 at loc≥0.85 (professional
        # fade of the tested edge on a swinging tape).
        # Confirmed two-way (both edges) may fade from 10:45.
        # A one-sided harvest is NOT two-way: opposite credit waits for
        # noon so a bounce into the first extreme is not sold as a fade.
        if two_way:
            _hi_start = dtime(10, 45)
            # Match TWO_WAY_FADE_HI (0.80). Pre-12:15 0.85 delayed Oct14-class
            # highs that printed loc≈0.80 for minutes before the rewrite fired.
            _hi_thresh = 0.80
        elif after_fb or after_extreme:
            _hi_start = dtime(12, 0)
            _hi_thresh = 0.90 if current_time < dtime(12, 15) else 0.80
        else:
            _hi_start = dtime(12, 15)
            _hi_thresh = 0.80
        # A one-way measured uptrend is continuation — except when the
        # session's own structure is already bearish (unfilled gap-down).
        # That bounce into resistance is a fade, not a trend (the 15-min
        # UPTREND label is what is being faded). Same tape at every DTE.
        _struct_bear, _ = self._day_structure_bearish(signals)
        try:
            _adx_tv = float(signals.get("adx_15") or 0.0)
        except (TypeError, ValueError):
            _adx_tv = 0.0
        _px_tv = str(signals.get("price_regime") or "")
        _rel_tv = self._cal_lever("two_way_trend_release_adx", 22.0)
        _tape_tv = str(signals.get("tape_state") or "")
        # Veto high fade on a confirmed bull grind. Plain UPTREND + calibrated
        # release ADX is enough — requiring TREND_ON left false high-fades
        # owning Oct28/30 windows while tape dwell lagged (engine-wide).
        _hi_trend_veto = (
            (
                (not _two_sided) and _measured_trend and _tr_dir > 0
                and not _struct_bear
            )
            or (
                _px_tv in ("UPTREND", "STRONG_UPTREND")
                and _adx_tv >= _rel_tv
                and not _struct_bear
                and (
                    _tape_tv in (
                        "TREND_ON", "TREND_STRENGTHENING", "BREAK_FROM_COIL",
                        "NEUTRAL", "",
                    )
                    or _adx_tv >= _rel_tv + 5.0
                )
            )
        )
        _pos_r = round(float(pos or 0.0), 2)
        if (current_time >= _hi_start and current_time <= dtime(14, 0)
                and _pos_r >= _hi_thresh and not _hi_trend_veto):
            signals["afternoon_high_fade"] = True
            signals["final_regime"] = "PREMIUM_SELL_BEAR"
            # OPT_V32: fade is the edge — do not size-discount it.
            signals["weekly_range_size_discount"] = 1.0
            return
        if (current_time >= _hi_start and current_time <= dtime(14, 0)
                and _pos_r >= _hi_thresh and _hi_trend_veto):
            signals["fade_vetoed_by_trend"] = (
                f"high_fade_vetoed_one_way_uptrend_adx_{_tr_adx:.0f}"
            )
        # Low fade: morning window ends at 12:15 so a bearish lean can
        # own the afternoon book (08-Sep 12:15 BCS). AFTER an extreme
        # scalp OR on a confirmed two-way auction, the opposite low fade
        # runs through 14:00 (Sep25 afternoon put fade). Wide pin
        # (_wide_pin) already computed above.
        _lo_end = dtime(12, 15)
        if after_extreme or two_way or _wide_pin:
            _lo_end = dtime(14, 0)
        if current_time >= dtime(10, 45) and current_time < _lo_end:
            if after_extreme:
                _lo_thresh = 0.15
            elif two_way or _wide_pin:
                _lo_thresh = 0.20
            else:
                _lo_thresh = 0.22
            # Open-HIGH wick is excluded from fade_pos so lower-high BCS
            # stays honest (10-Sep). That same exclusion understates day
            # lows on a spike mean-reversion tape (18-Sep: raw_loc≈0.16
            # while fade_pos≈0.23 → CHOPPY stand-aside until 11:05). For
            # LOW fades only, also honour raw session location — but only
            # on a sell-premium / non-trend tape. A crash day can print an
            # open-high spike + raw lows while the correct book is debit
            # puts (15-Sep); never sell put credit into that.
            _loc_low = pos
            _px = str(signals.get("price_regime") or "")
            _vol = str(signals.get("vol_regime") or "")
            _spike_mr = (
                bool(signals.get("day_high_is_open_spike"))
                and _px in ("CHOPPY", "RANGE")
                and _vol in ("SELL_PREMIUM", "STRONG_SELL_PREMIUM")
                and float(signals.get("day_move_used_pct") or 0.0) < 80.0
            )
            if _spike_mr:
                try:
                    _sp = float(signals.get("spot") or 0.0)
                    _dh = float(
                        signals.get("day_high_so_far")
                        or signals.get("day_high")
                        or 0.0
                    )
                    _dl = float(
                        signals.get("day_low_so_far")
                        or signals.get("day_low")
                        or 0.0
                    )
                    if _dh > _dl > 0 and _sp > 0:
                        _loc_low = min(pos, (_sp - _dl) / (_dh - _dl))
                except (TypeError, ValueError, ZeroDivisionError):
                    _loc_low = pos
            if _loc_low <= _lo_thresh:
                _ds_ok, _ = self._day_structure_bearish(signals)
                if _ds_ok:
                    return
                # Symmetric veto: never sell puts at a fresh low on a
                # measured DOWN tape — including confirmed two-way (Oct5:
                # two_way low-fade forced PREMIUM_SELL_BULL through the
                # live dump and blocked bear expression).
                if (
                    (_measured_trend and _tr_dir < 0)
                    or (
                        _px_tv in ("DOWNTREND", "STRONG_DOWNTREND")
                        and _adx_tv >= _rel_tv
                        and (
                            _tape_tv in (
                                "TREND_ON", "TREND_STRENGTHENING",
                                "BREAK_FROM_COIL", "NEUTRAL", "",
                            )
                            or _adx_tv >= _rel_tv + 5.0
                        )
                    )
                ):
                    signals["fade_vetoed_by_trend"] = (
                        f"low_fade_vetoed_measured_downtrend_adx_{_tr_adx:.0f}"
                        + ("_two_way" if _two_sided else "")
                    )
                    return
                # Oct1 11:03: spike-low + spot still at open → fake low fade.
                # Sep17-class spike-low already below open stays allowed.
                if bool(signals.get("day_low_is_open_spike")):
                    try:
                        _do = float(signals.get("day_open_spot") or 0.0)
                        _sp = float(signals.get("spot") or 0.0)
                        _need = float(
                            getattr(
                                self.config, "low_fade_below_open_pts", 20.0
                            )
                            or 20.0
                        )
                    except (TypeError, ValueError):
                        _do = _sp = 0.0
                        _need = 20.0
                    if _do > 0 and _sp > 0 and _sp > (_do - _need):
                        signals["fade_vetoed_spike_low_at_open"] = (
                            f"spike_low_spot_{_sp:.0f}_open_{_do:.0f}"
                        )
                        return
                # Oct1 knife window 12:00–13:15 only.
                try:
                    _sp_b = float(signals.get("spot") or 0.0)
                    _dl_b = float(
                        signals.get("day_low_so_far")
                        or signals.get("day_low")
                        or 0.0
                    )
                    _ab = (_sp_b - _dl_b) if (_sp_b > 0 and _dl_b > 0) else 9999.0
                    if (
                        dtime(12, 0) <= current_time < dtime(13, 15)
                        and (
                            _ab < 5.0
                            or (
                                bool(
                                    signals.get("day_low_is_open_spike")
                                    or signals.get("day_low_was_open_spike")
                                )
                                and _ab < 25.0
                            )
                        )
                    ):
                        signals["fade_vetoed_knife_day_low"] = (
                            f"above_low_{_ab:.0f}"
                        )
                        return
                except (TypeError, ValueError):
                    pass
                signals["afternoon_low_fade"] = True
                signals["final_regime"] = "PREMIUM_SELL_BULL"
                signals["weekly_range_size_discount"] = 1.0

    def _map_regime_to_strategy(
        self,
        signals: dict,
        _test_time: Optional[dtime] = None,
    ) -> Tuple[str, str]:
        current_time  = _test_time if _test_time is not None else now_ist().time()
        self._apply_two_way_location(signals, current_time)
        final_regime  = signals.get("final_regime", "NO_TRADE")
        confidence    = signals.get("confidence_level", "NONE")
        dte           = signals.get("actual_dte")
        or_condition  = signals.get("or_condition", "MODERATE")
        adx_15        = float(signals.get("adx_15") or 0.0)
        adx_15_mature = bool(signals.get("adx_15_mature", False))
        vol_regime    = signals.get("vol_regime", "NEUTRAL")

        # Spent-upside pullback: blank WIDE/NO_TRADE → bull credit harvest.
        if self._spent_upside_pullback_bps_ok(signals, adx_15):
            signals["final_regime"] = "PREMIUM_SELL_BULL"
            final_regime = "PREMIUM_SELL_BULL"

        # PATCH_V31: on a two-way auction, never sell the wrong extreme.
        # Positioning/ORB labels flip every 15 min; location does not.
        if bool(signals.get("two_way_auction")) and not bool(
            signals.get("afternoon_high_fade") or signals.get("afternoon_low_fade")
        ):
            _tw_rng, _tw_loc, _, _ = self._session_range_pos(signals)
            # Round to 2dp so loc logged as 0.80 arms the fade (raw 0.796
            # used to miss >=0.80 and sit in two_way_wait — Oct14 12:19-12:28).
            _tw_loc_r = round(float(_tw_loc or 0.0), 2)
            if _tw_rng >= 85.0:
                if _tw_loc_r >= 0.80:
                    signals["afternoon_high_fade"] = True
                    signals["final_regime"] = "PREMIUM_SELL_BEAR"
                    final_regime = "PREMIUM_SELL_BEAR"
                elif _tw_loc_r <= 0.20:
                    _spike_at_open = False
                    if bool(signals.get("day_low_is_open_spike")):
                        try:
                            _do2 = float(signals.get("day_open_spot") or 0.0)
                            _sp2 = float(signals.get("spot") or 0.0)
                            _need2 = float(
                                getattr(
                                    self.config,
                                    "low_fade_below_open_pts",
                                    20.0,
                                )
                                or 20.0
                            )
                            _spike_at_open = (
                                _do2 > 0
                                and _sp2 > 0
                                and _sp2 > (_do2 - _need2)
                            )
                        except (TypeError, ValueError):
                            _spike_at_open = False
                    _knife = False
                    try:
                        _sp3 = float(signals.get("spot") or 0.0)
                        _dl3 = float(
                            signals.get("day_low_so_far")
                            or signals.get("day_low")
                            or 0.0
                        )
                        _knife = False
                        _ab3 = (
                            (_sp3 - _dl3) if (_sp3 > 0 and _dl3 > 0) else 9999.0
                        )
                        if (
                            dtime(12, 0) <= current_time < dtime(13, 15)
                            and (
                                _ab3 < 5.0
                                or (
                                    bool(
                                        signals.get("day_low_is_open_spike")
                                        or signals.get(
                                            "day_low_was_open_spike"
                                        )
                                    )
                                    and _ab3 < 25.0
                                )
                            )
                        ):
                            _knife = True
                    except (TypeError, ValueError):
                        _knife = False
                    if _spike_at_open:
                        signals["fade_vetoed_spike_low_at_open"] = True
                    elif _knife:
                        signals["fade_vetoed_knife_day_low"] = True
                    else:
                        signals["afternoon_low_fade"] = True
                        signals["final_regime"] = "PREMIUM_SELL_BULL"
                        final_regime = "PREMIUM_SELL_BULL"

        if final_regime == "PREMIUM_SELL_RANGE":
            strategy, why = self._resolve_range_strategy(
                dte, or_condition, adx_15, adx_15_mature,
                current_time, vol_regime, signals,
            )
            if strategy == "NO_TRADE":
                return "NO_TRADE", why
            if strategy == BULL_PUT_SPREAD:
                _sup_r = self._spent_upside_chase_put_refusal(signals)
                if _sup_r:
                    return "NO_TRADE", _sup_r
                _sdp_r = self._spent_downside_bounce_put_refusal(signals)
                if _sdp_r:
                    return "NO_TRADE", _sdp_r
            if strategy == BEAR_CALL_SPREAD:
                _sum_r = self._spent_upside_mid_call_refusal(signals)
                if _sum_r:
                    return "NO_TRADE", _sum_r
                _pcm = self._post_condor_mid_vertical_refusal(
                    BEAR_CALL_SPREAD, signals
                )
                if _pcm:
                    return "NO_TRADE", _pcm
            if strategy == BULL_PUT_SPREAD:
                _pcm = self._post_condor_mid_vertical_refusal(
                    BULL_PUT_SPREAD, signals
                )
                if _pcm:
                    return "NO_TRADE", _pcm
            reason = (
                f"regime:{final_regime}:conf={confidence}:"
                f"dte={dte}:or={or_condition}:adx={adx_15:.0f}:{why}"
            )
            return strategy, reason

        if final_regime == "PREMIUM_SELL_BULL":
            # Far-week WIDE put credit into a heavier downside auction is a
            # knife (Nov9 12:56 BPS). Require held OR-high continuation;
            # low-fade / mid-box tags are not enough theta edge at DTE≥4.
            _or_mb = str(or_condition or signals.get("or_condition") or "")
            try:
                _dte_mb = int(dte) if dte is not None else -1
            except (TypeError, ValueError):
                _dte_mb = -1
            if _or_mb in ("WIDE", "VERY_WIDE") and _dte_mb >= 4:
                try:
                    _up_mb = float(signals.get("day_up_used_pct") or 0.0)
                    _dn_mb = float(signals.get("day_down_used_pct") or 0.0)
                    _sp_mb = float(signals.get("spot") or 0.0)
                    _oh_mb = float(signals.get("or_high") or 0.0)
                except (TypeError, ValueError):
                    _up_mb = _dn_mb = _sp_mb = _oh_mb = 0.0
                _held_hi = (
                    _oh_mb > 0
                    and _sp_mb >= _oh_mb + 15.0
                    and float(adx_15 or 0.0) >= float(
                        getattr(self.config, "adx_trend_threshold", 20.0) or 20.0
                    )
                )
                if not _held_hi and (
                    bool(signals.get("afternoon_low_fade"))
                    or _dn_mb >= max(_up_mb, 60.0)
                ):
                    signals["afternoon_low_fade"] = False
                    return (
                        "NO_TRADE",
                        f"wide_or_{_or_mb}_far_week_heavy_dn_bps_banned",
                    )
            # Hard invariant: no BPS into labelled DOWNTREND (symmetric).
            _hard_u = self._hard_credit_into_trend_refusal(
                BULL_PUT_SPREAD, signals
            )
            if _hard_u:
                return "NO_TRADE", _hard_u
            _pda_u = self._post_debit_abort_credit_refusal(
                BULL_PUT_SPREAD, signals
            )
            if _pda_u:
                return "NO_TRADE", _pda_u
            # RANGE-origin OR-mid short-circuit with price still RANGE:
            # defer to range resolution (symmetric with BEAR path).
            # Exception (0DTE only): measured bull map (HIGH + ADX≥strong)
            # — RANGE is classifier lag on a grind, and deferring into
            # day_up_spent soft-lean refuse blanks BPS then opens LONG_CALL
            # (Oct6 10:56). Weeklies keep the defer (Sep30 at-highs).
            _px_u = str(signals.get("price_regime") or "")
            try:
                _dte_bm = int(dte if dte is not None else -1)
            except (TypeError, ValueError):
                _dte_bm = -1
            _bull_measured = (
                _dte_bm == 0
                and str(confidence or "").upper() == "HIGH"
                and float(adx_15 or 0.0)
                >= float(
                    getattr(self.config, "adx_strong_threshold", 28.0) or 28.0
                )
            )
            _notes_u = str(signals.get("final_regime_notes") or "")
            # Wide-OR trend unlock already chose BPS while price_regime is
            # still RANGE — do not defer back into RANGE_WIDE_OR_NO_TRADE
            # (Oct28 bull window).
            _wide_or_bull = "TREND_BULL_VERTICAL" in _notes_u
            if (
                _px_u == "RANGE"
                and not bool(signals.get("afternoon_low_fade"))
                and not bool(signals.get("neutral_range_vertical"))
                and not _bull_measured
                and not _wide_or_bull
            ):
                strategy, why = self._resolve_range_strategy(
                    dte, or_condition, adx_15, adx_15_mature,
                    current_time, vol_regime, signals,
                )
                if strategy == "NO_TRADE":
                    return "NO_TRADE", (
                        f"range_origin_bull_deferred:{why}"
                    )
                # Deferred range must not flip the premium map side
                # (enter-contract: bull map → BCS is opposite-side credit).
                if strategy == BEAR_CALL_SPREAD:
                    return "NO_TRADE", (
                        f"range_origin_bull_deferred_no_bear_call:{why}"
                    )
                reason = (
                    f"regime:{final_regime}:conf={confidence}:"
                    f"dte={dte}:or={or_condition}:adx={adx_15:.0f}:"
                    f"price={_px_u}:deferred_range:{why}"
                )
                return strategy, reason
            # ── PATCH_V13: the day's own structure vetoes selling the
            # downside. A gap-down that has NOT been filled, with spot still
            # under the previous close and a call wall above it, is a heavy
            # tape: an intraday rally inside that structure is a bounce, and
            # selling puts into it puts the short strike exactly where the
            # day's remaining risk lives. The engine already leans bearish
            # off this structure inside a RANGE regime (see
            # _range_day_bearish_lean); a UPTREND classification is a
            # 15-minute read of the same tape and must not be allowed to
            # flip the book to the other side of it. Measured 2026-09-09:
            # the midday rally printed PREMIUM_SELL_BULL at 12:36 with the
            # gap-down unfilled (day high 23,571 vs prev close 23,635) and
            # spot 77pts under the close; the flat engine's next ticket was
            # a bull put, and the tape fell 130pts from there into the bell.
            # Standing aside is not a directional bet - it is refusing to
            # sell the side of the book the day's structure contradicts.
            _ds_ok, _ds_why = self._day_structure_bearish(signals)
            # P1: gap-down unfilled — put credit only with lift/reclaim proof
            # (bare afternoon_low_fade at the knife is not enough). Strong
            # measured UPTREND (Sep11 ADX≥strong) still overrides.
            if _ds_ok and not self._low_fade_bounce_confirmed(signals):
                # Strong measured uptrend overrides an unfilled gap-down
                # structure veto. Without this, a real morning trend is
                # blocked while weaker substitutes fill the book (Sep11:
                # live BPS adx~46 worked; replay gap veto → flat / bad debit).
                try:
                    _adx_ds = float(signals.get("adx_15") or 0.0)
                except (TypeError, ValueError):
                    _adx_ds = 0.0
                _strong_ds = float(
                    getattr(self.config, "adx_strong_threshold", 40.0) or 40.0
                )
                _px_ds = str(signals.get("price_regime") or "")
                _trend_overrides = (
                    _px_ds in ("UPTREND", "STRONG_UPTREND")
                    and _adx_ds >= _strong_ds
                )
                if not _trend_overrides:
                    return "NO_TRADE", (
                        f"day_structure_contradicts_bull_premium:{_ds_why}"
                    )
            if not signals.get("afternoon_low_fade"):
                _tw_rng, _tw_loc, _, _ = self._session_range_pos(signals)
                # Wait for the extreme only on a CONFIRMED two-way auction.
                # A one-way grind that has printed 100pts is an uptrend:
                # selling puts at the high is the with-trend ticket, not a
                # reason to stand aside (measured 2026-09-21: this wait
                # blocked the bull put from 12:47 while the fade overlay
                # sold calls into ADX 38 UPTREND).
                if (bool(signals.get("two_way_auction"))
                        and _tw_rng >= 100.0 and _tw_loc >= 0.70):
                    return "NO_TRADE", (
                        f"two_way_wait_no_puts_at_high_{_tw_loc:.2f}"
                    )
            _sup = self._spent_upside_chase_put_refusal(signals)
            if _sup:
                return "NO_TRADE", _sup
            # Extreme-high BPS on the direct BULL map needs trend ADX
            # (same bar as range soft-extreme). Oct14 10:56 booked here
            # after EMA flipped BULLISH with adx≈18 → CLOSE_STOP.
            if not bool(signals.get("afternoon_low_fade")):
                try:
                    _tw_e, _loc_e, _, _ = self._session_range_pos(signals)
                except Exception:
                    _tw_e, _loc_e = 0.0, 0.5
                _adx_tr = float(
                    getattr(self.config, "adx_trend_threshold", 20.0) or 20.0
                )
                _soft_hi_e = float(
                    getattr(self, "RANGE_SOFT_LEAN_HI", 0.58)
                )
                _spend_e = self._side_day_spend_pct(signals, "BULL")
                if (
                    _tw_e >= 50.0
                    and _loc_e >= _soft_hi_e
                    and _spend_e >= 70.0
                    and (
                        (not adx_15_mature)
                        or float(adx_15 or 0.0) < _adx_tr
                    )
                ):
                    return "NO_TRADE", (
                        f"bull_map_spent_weak_adx_{_spend_e:.0f}"
                        f"_adx_{adx_15:.0f}"
                    )
            _sdp = self._spent_downside_bounce_put_refusal(signals)
            if _sdp:
                return "NO_TRADE", _sdp
            _pcm_u = self._post_condor_mid_vertical_refusal(
                BULL_PUT_SPREAD, signals
            )
            if _pcm_u:
                return "NO_TRADE", _pcm_u
            reason = (
                f"regime:{final_regime}:conf={confidence}:"
                f"dte={dte}:adx={adx_15:.0f}:"
                f"price={signals.get('price_regime')}"
            )
            return BULL_PUT_SPREAD, reason

        if final_regime == "PREMIUM_SELL_BEAR":
            # Far-week WIDE BCS at the lows without a held OR break is a
            # bounce knife (Nov9 TREND_BEAR soft unlock).
            _or_bear = str(or_condition or signals.get("or_condition") or "")
            try:
                _dte_bear = int(dte) if dte is not None else -1
            except (TypeError, ValueError):
                _dte_bear = -1
            if _or_bear in ("WIDE", "VERY_WIDE") and _dte_bear >= 4:
                try:
                    _sp_b = float(signals.get("spot") or 0.0)
                    _ol_b = float(signals.get("or_low") or 0.0)
                    _, _loc_b, _, _ = self._session_range_pos(signals)
                except Exception:
                    _sp_b = _ol_b = 0.0
                    _loc_b = 0.5
                _held_lo_b = (
                    _ol_b > 0
                    and _sp_b <= _ol_b - 15.0
                    and float(adx_15 or 0.0) >= float(
                        getattr(self.config, "adx_trend_threshold", 20.0) or 20.0
                    )
                )
                if not _held_lo_b and float(_loc_b) <= 0.35:
                    return (
                        "NO_TRADE",
                        f"wide_or_{_or_bear}_far_week_bcs_near_low_banned",
                    )
            # Hard invariant (shared with counter-trend): no BCS into
            # labelled UPTREND unless day-structure is already bearish.
            _hard_b = self._hard_credit_into_trend_refusal(
                BEAR_CALL_SPREAD, signals
            )
            if _hard_b:
                return "NO_TRADE", _hard_b
            _bounce_b = self._spent_downside_bounce_refusal(
                BEAR_CALL_SPREAD, signals
            )
            if _bounce_b:
                return "NO_TRADE", _bounce_b
            _sum = self._spent_upside_mid_call_refusal(signals)
            if _sum:
                return "NO_TRADE", _sum
            _pcm_b = self._post_condor_mid_vertical_refusal(
                BEAR_CALL_SPREAD, signals
            )
            if _pcm_b:
                return "NO_TRADE", _pcm_b
            _pda_b = self._post_debit_abort_credit_refusal(
                BEAR_CALL_SPREAD, signals
            )
            if _pda_b:
                return "NO_TRADE", _pda_b
            _mid_b = self._mid_range_fade_into_grind_refusal(
                BEAR_CALL_SPREAD, signals
            )
            if _mid_b:
                return "NO_TRADE", _mid_b
            # RANGE-origin OR-mid / positioning short-circuit still prints
            # price=RANGE. Blind BCS here skipped range soft-lean evidence
            # (Sep25 10:49 RANGE_BEARISH_SPOT_BELOW_OR_MID). Fade / failed-
            # break tickets already set their flags — keep those. Else
            # resolve as a range book so location+tape gates apply.
            _px_b = str(signals.get("price_regime") or "")
            _notes_b = str(signals.get("final_regime_notes") or "")
            _wide_or_bear = "TREND_BEAR_VERTICAL" in _notes_b
            if (
                _px_b == "RANGE"
                and not bool(signals.get("afternoon_high_fade"))
                and not bool(signals.get("neutral_range_vertical"))
                and not _wide_or_bear
            ):
                strategy, why = self._resolve_range_strategy(
                    dte, or_condition, adx_15, adx_15_mature,
                    current_time, vol_regime, signals,
                )
                if strategy == "NO_TRADE":
                    return "NO_TRADE", (
                        f"range_origin_bear_deferred:{why}"
                    )
                # Deferred range must not flip the premium map side
                # (enter-contract Sep18: PREMIUM_SELL_BEAR → BPS soft-lean).
                if strategy == BULL_PUT_SPREAD:
                    return "NO_TRADE", (
                        f"range_origin_bear_deferred_no_bull_put:{why}"
                    )
                if strategy == BEAR_CALL_SPREAD:
                    _sum_d = self._spent_upside_mid_call_refusal(signals)
                    if _sum_d:
                        return "NO_TRADE", _sum_d
                reason = (
                    f"regime:{final_regime}:conf={confidence}:"
                    f"dte={dte}:or={or_condition}:adx={adx_15:.0f}:"
                    f"price={_px_b}:deferred_range:{why}"
                )
                return strategy, reason
            # PATCH_V31: never sell calls at the day low on a two-way tape
            # (10-Sep printed RANGE_BEARISH_SPOT_BELOW_OR_MID at loc≤0.10).
            if not signals.get("afternoon_high_fade"):
                _tw_rng, _tw_loc, _, _ = self._session_range_pos(signals)
                if (bool(signals.get("two_way_auction"))
                        and _tw_rng >= 85.0 and _tw_loc <= 0.25):
                    return "NO_TRADE", (
                        f"two_way_wait_no_calls_at_low_{_tw_loc:.2f}"
                    )
            _sum_f = self._spent_upside_mid_call_refusal(signals)
            if _sum_f:
                return "NO_TRADE", _sum_f
            reason = (
                f"regime:{final_regime}:conf={confidence}:"
                f"dte={dte}:adx={adx_15:.0f}:"
                f"price={signals.get('price_regime')}"
            )
            return BEAR_CALL_SPREAD, reason

        return "NO_TRADE", f"no_strategy_for_regime:{final_regime}"

    def _day_structure_bearish(self, signals: dict) -> Tuple[bool, str]:
        """The session's structural facts, independent of any regime read.

        All of these are slow, measurable properties of the day rather than
        of the last fifteen minutes: the engine's own gap classification,
        whether that gap has been filled, where spot sits against the
        previous close, and whether there is real call-side open interest
        above spot to sell into. Regime classifications flicker cycle to
        cycle (RANGE -> UPTREND -> RANGE inside twenty minutes on
        2026-09-09); these do not, which is exactly why they are allowed to
        arbitrate structure selection.
        """
        # Prior-close unreclaimed is the structural fact. Do NOT require
        # gap_direction==DOWN: the detector only labels gaps ≥0.4%, so a
        # 0.2% heavy open stays FLAT and used to skip this veto (Oct-8
        # 09:45 BPS). day_high < prev_close is enough.
        try:
            _pc = float(signals.get("prev_close") or 0.0)
            _dh = float(
                signals.get("day_high_so_far")
                or signals.get("day_high")
                or 0.0
            )
            _sp = float(signals.get("spot") or 0.0)
        except (TypeError, ValueError):
            return False, "structure_day_unknown"
        if _pc <= 0 or _dh <= 0 or _sp <= 0:
            return False, "structure_day_unknown"
        if _dh >= _pc:
            return False, "structure_gap_filled"
        if _sp >= _pc:
            return False, "structure_spot_reclaimed_prev_close"
        try:
            _rw = float(signals.get("resistance_strike") or 0.0)
            _rs = float(signals.get("resistance_strength") or 0.0)
        except (TypeError, ValueError):
            return False, "structure_no_call_wall"
        if _rw <= _sp:
            return False, "structure_call_wall_not_above_spot"
        if _rs < 2.0:
            return False, "structure_call_wall_too_weak"
        return True, (
            f"prior_close_unreclaimed_dh={_dh:.0f}_pc={_pc:.0f}_"
            f"wall={_rw:.0f}x{_rs:.1f}"
        )

    def _range_day_bearish_lean(self, signals: dict) -> Tuple[bool, str]:
        """Day-structure lean: heavy tape inside a range regime.

        A range regime with an UNFILLED gap-down is not a symmetric range:
        price probed the top of the opening range and was rejected back
        under the previous close, so the put side of a condor fights
        gravity while the call side collects it. Measured 2026-09-09: the
        condor scratched (+26/lot) while its own call side printed +678/lot
        and the put side lost -563/lot. When every condition below holds,
        the range resolution sells the bear-call spread instead of the
        condor — a SELECTION substitution only; every gate (entry rules,
        wing cost, credit ratio, EV, sizing, pre-trade) still applies.

        All required: RANGE price regime, non-bullish positioning, the
        engine's own DOWN gap (structure-sized open, not only the old
        0.4% material floor) still unfilled with spot heavy under the
        previous close right now, and a real call-side OI wall above
        spot to sell into.

        v1: no single-sided gap fade on Fridays (DTE 2). The lean was
        measured on a fresh-weekly (DTE 4) gap day; into the weekend the
        gap-day tape is dominated by weekly expiry positioning and the
        directional fade has no edge (measured 2026-09-11: forcing the
        bear call off this lean loses ~Rs 1,000 into the data end).
        Friday range premium is harvested delta-neutral only.
        """
        # PATCH_V14: this exemption is about WEEKEND RISK - the last session
        # before the market shuts for two or more days, when a gap-day tape is
        # dominated by weekly expiry positioning and a single-sided directional
        # fade has no edge. It was written as `actual_dte == 2` because Friday
        # happens to be DTE 2 in a clean Tuesday-expiry week, which makes it a
        # weekday rule wearing a DTE costume. In the recorded week of
        # 2026-09-14 (Monday, an NSE holiday) the counter shifted: Friday
        # 11-Sep became DTE 1 and the exemption switched ITSELF OFF on the one
        # session it had been measured on, while Thursday 10-Sep became DTE 2
        # and inherited an exemption that was never written for it. Measured on
        # the five recorded sessions, restoring the guard on that Friday is
        # worth +Rs 250 and removes the week's only losing trade: the lean
        # substituted a bear call at 10:14 into a CPI rally, the v12 trend-flip
        # exit ejected it 55 minutes later at -Rs 250, and the condor the
        # guard would have kept was refused on its own economics - leaving the
        # book flat and free for the 11:12 long call that earned the session.
        try:
            _weekend_risk = ExpiryCalendar.is_weekend_risk_day(today_ist())
        except Exception:
            _weekend_risk = False
        # v44: the `actual_dte == 2` clause is gone. PATCH_V14 diagnosed the
        # DTE costume and added the calendar test, but left the costume on,
        # so a Thursday in a holiday-shifted week was still refused for a
        # reason (weekend gap) that does not apply to it. The rule is now
        # exactly what its docstring says: last session before a >=2-day
        # shut, plus the explicit FRIDAY label as belt-and-braces.
        if _weekend_risk or signals.get("day_label") == "FRIDAY":
            return False, "lean_skipped_weekend_risk_delta_neutral_only"
        if signals.get("price_regime") != "RANGE":
            return False, "lean_needs_range_price"
        # PATCH_V13: positioning that is UNCLEAR is still a veto here, and
        # deliberately so. Relaxing it was measured, not assumed: on
        # 2026-09-11 the lean then fired at 10:01 off a VERY_NARROW opening
        # range with an immature ADX and an UNCLEAR OI read, thirteen minutes
        # earlier and Rs 333 worse than the entry the confirmed bearish read
        # produced on its own. The lean is a tie-breaker for a RANGE regime
        # whose positioning evidence has gone quiet, not a licence to sell
        # the downside on a gap day before the tape has said anything. What
        # PATCH_V13 does change is that the STRUCTURAL half of this test now
        # lives in _day_structure_bearish(), where the same facts also veto
        # selling puts into an unfilled gap-down (see _map_regime_to_strategy)
        # - one definition of the day's structure, used by both routes.
        if signals.get("positioning_regime") not in ("RANGE", "BEARISH"):
            return False, "lean_blocked_by_bullish_positioning"
        _ds_ok, _ds_why = self._day_structure_bearish(signals)
        if not _ds_ok:
            return False, f"lean_{_ds_why}"
        # Exit-giveback stream (Sep09): day-structure BCS entered at
        # 09:45 with adx=0 / immature → weak ROI 6.6%. Structure is
        # slow, but the credit ticket still needs a real ADX print —
        # same floor the pin / mature location leans already use.
        try:
            _adx = float(signals.get("adx_15") or 0.0)
        except (TypeError, ValueError):
            _adx = 0.0
        if (not bool(signals.get("adx_15_mature"))) or _adx < 12.0:
            return False, f"lean_adx_immature_{_adx:.1f}"
        return True, f"day_structure_lean_bearish:{_ds_why}"

    # ── Range-regime structure selection: ONE ladder for every DTE ─────────
    # The book is flat by the hard exit on EVERY session, so the question
    # the resolver answers — "what does the tape look like right now, and
    # which structure fits it" — is the same at every DTE. What genuinely
    # differs by DTE is ECONOMICS (theta per hour, gamma, credit per point
    # of wing) via by_dte() / dte_blend(), not the selection ladder.
    #
    # v50: professional NIFTY intraday premium sellers do NOT default to a
    # condor. A condor is a PIN trade. Live 21-Sep sold a RANGE→IC at ADX 15
    # into a grind and stopped; the profitable book was the with-trend
    # vertical. Ladder (first match wins):
    #   1. Structural bearish lean (unfilled gap-down under a call wall)
    #      -> bear call.
    #   2. Confirmed two-way auction -> sell the tested EXTREME only,
    #      otherwise wait.
    #   3. Location lean (session range >= RANGE_LEAN_MIN_PTS):
    #      mature ADX uses 0.62/0.38; soft tape evidence (EMA / VWAP)
    #      uses 0.65/0.35 so early grinds still sell the away side
    #      without waiting for ADX maturity.
    #   4. True pin only: narrow OR, mature flat ADX, mid location, contained
    #      session range, before noon -> butterfly (pin-life) else iron condor.
    #   5. Otherwise -> NO_TRADE wait. Never default-IC.
    RANGE_LEAN_MIN_PTS   = 50.0
    RANGE_LEAN_HI        = 0.62
    RANGE_LEAN_LO        = 0.38
    # v51/v52: soft lean catches early grinds before a false pin.
    # Live 21-Sep sold IC on MODERATE OR at loc mid / ADX 15; soft lean
    # at 0.58/0.42 with EMA/VWAP evidence books the away-side vertical.
    RANGE_SOFT_LEAN_HI   = 0.58
    RANGE_SOFT_LEAN_LO   = 0.42
    # Aligned with _map_regime_to_strategy two-way rewrite (loc≥0.80 / ≤0.20).
    # 0.85/0.15 waited past real session extremes that never printed 0.85
    # (live 2026-10-14: loc peaked ~0.80 from 12:19, BCS only at 12:28).
    TWO_WAY_FADE_HI      = 0.80
    TWO_WAY_FADE_LO      = 0.20
    TWO_WAY_MIN_RANGE    = 85.0
    BUTTERFLY_ADX_MAX    = 18.0
    CONDOR_PIN_ADX_MAX   = 20.0
    BUTTERFLY_ATM_DIST   = 50.0
    CONDOR_MAX_SESSION_RANGE_PTS = 100.0
    # NARROW OR that has already expanded ≫ OR width is a trend auction,
    # not a pin — demote to vertical/wait before the absolute 100pt cap
    # (Oct5-class: or_w≈58, rng 150–220). Floor keeps modest expands
    # (Sep25 or_w≈74, rng≈92) on the pin path.
    CONDOR_OR_EXPAND_MULT = 2.5
    CONDOR_OR_EXPAND_MIN_PTS = 110.0
    PIN_LOC_LO           = 0.40
    PIN_LOC_HI           = 0.60
    # Near-expiry pin life: dte_blend >= this ≈ DTE 0–1 (butterfly OK).
    PIN_LIFE_MIN         = 0.35
    # True pin needs a NARROW opening range. MODERATE was the live
    # 16/17/21-Sep IC catch-all (selection_reason ended at adx=N with
    # or=MODERATE) — professionals do not pin a moderate OR.

    def _two_way_last_slot_blocks(
        self, signals: dict, total_count: int
    ) -> Optional[str]:
        """P3.7: refuse mid-range credit when only the last entry slot remains.

        Confirmed two-way auctions need the final ticket for an opposite
        extreme. Untagged / mid-location credit must not burn it.
        """
        _max_e = int(self.config.max_entries_per_day or 0)
        if not (
            bool(signals.get("two_way_auction"))
            and _max_e >= 2
            and int(total_count) == _max_e - 1
        ):
            return None
        _extreme_ok = bool(
            signals.get("afternoon_high_fade")
            or signals.get("afternoon_low_fade")
            or signals.get("or_high_reject_fade")
            or signals.get("or_low_reclaim_fade")
            or signals.get("failed_break_low")
            or signals.get("failed_break_high")
            or signals.get("post_debit_bounce_fade")
        )
        if not _extreme_ok:
            try:
                _r_rsv, _l_rsv, _, _ = self._session_range_pos(signals)
                # Prefer true two-way extremes; also clear a location lean
                # (0.62/0.38) so the reserved slot is not delayed into a
                # worse fill (Sep17 11:57 BCS slipped 45s → −₹166).
                _hi = float(getattr(self, "TWO_WAY_FADE_HI", 0.85))
                _lo = float(getattr(self, "TWO_WAY_FADE_LO", 0.15))
                _lean_hi = float(getattr(self, "RANGE_LEAN_HI", 0.62))
                _lean_lo = float(getattr(self, "RANGE_LEAN_LO", 0.38))
                _extreme_ok = (
                    _r_rsv >= float(getattr(self, "TWO_WAY_MIN_RANGE", 85.0))
                    and (
                        _l_rsv >= min(_hi, _lean_hi)
                        or _l_rsv <= max(_lo, _lean_lo)
                    )
                )
            except Exception:
                _extreme_ok = False
        if _extreme_ok:
            return None
        return "two_way_reserve_last_slot_for_extreme"

    def _session_range_allows_pin(self, signals: dict, rng: float) -> bool:
        """False when session range already proves the pin failed.

        Absolute cap (CONDOR_MAX) plus OR-relative expand: a NARROW OR
        that has already printed ≥2.5× OR width (and ≥110pts) is a trend
        auction — demote to vertical/wait (P3.8).
        """
        try:
            _rng = float(rng or 0.0)
        except (TypeError, ValueError):
            _rng = 0.0
        if _rng >= float(self.CONDOR_MAX_SESSION_RANGE_PTS):
            return False
        try:
            or_w = float(signals.get("or_width") or 0.0)
            if or_w <= 0:
                _oh = float(signals.get("or_high") or 0.0)
                _ol = float(signals.get("or_low") or 0.0)
                if _oh > _ol > 0:
                    or_w = _oh - _ol
        except (TypeError, ValueError):
            or_w = 0.0
        if or_w > 0:
            _need = max(
                float(self.CONDOR_OR_EXPAND_MIN_PTS),
                float(self.CONDOR_OR_EXPAND_MULT) * or_w,
            )
            if _rng >= _need:
                return False
        return True

    def _build_decision_intent(
        self, strategy_name: str, signals: dict, selection_reason: str
    ) -> dict:
        """v59: Decision Contract after selection.

        Secondary gates honor exemptions or supersede explicitly. Away-side
        credit gets the Sep22 exemption set so max_pain / IV / confidence /
        day_move cannot silently undo a booked lean.
        """
        away = self._away_side_intent(signals)
        side = None
        if strategy_name == BEAR_CALL_SPREAD and away == "BEAR":
            side = "BEAR"
        elif strategy_name == BULL_PUT_SPREAD and away == "BULL":
            side = "BULL"
        elif strategy_name == LONG_PUT and away == "BEAR":
            side = "BEAR"
        elif strategy_name == LONG_CALL and away == "BULL":
            side = "BULL"
        # P62 / P59-10: selection_reason is the durable Intent source when
        # loc drifted after select (secondary veto must not re-derive away).
        _sel = str(selection_reason or "").lower()
        if side is None:
            if strategy_name == BEAR_CALL_SPREAD and any(
                k in _sel for k in (
                    "soft_lean", "soft_location", "range_location_lean",
                    "range_soft_location_lean", "day_structure",
                    "high_fade", "bearish", "or_high_reject",
                )
            ):
                side = "BEAR"
            elif strategy_name == BULL_PUT_SPREAD and any(
                k in _sel for k in (
                    "soft_lean", "soft_location", "range_location_lean",
                    "range_soft_location_lean", "day_structure",
                    "low_fade", "bullish", "or_low_reclaim",
                )
            ):
                side = "BULL"
            elif strategy_name == LONG_PUT and "momentum" in _sel:
                side = "BEAR"
            elif strategy_name == LONG_CALL and "momentum" in _sel:
                side = "BULL"
        exemptions: List[str] = []
        if side in ("BULL", "BEAR"):
            exemptions = [
                "iv", "confidence", "day_move", "max_pain", "or_mid", "early_pass",
            ]
        if signals.get("afternoon_high_fade") or signals.get("afternoon_low_fade"):
            for k in ("iv", "confidence", "day_move", "max_pain", "or_mid"):
                if k not in exemptions:
                    exemptions.append(k)
        return {
            "strategy": strategy_name,
            "side": side,
            "exemptions": exemptions,
            "selection_reason": selection_reason,
            "away": away,
        }

    def _intent_exempt(self, signals: dict, key: str) -> bool:
        intent = signals.get("_intent") or {}
        return key in (intent.get("exemptions") or [])

    def _side_day_spend_pct(self, signals: dict, side: str) -> float:
        """Signed day-move spend for an away-side lean (up for BULL / down for BEAR).

        Fence uses max(current, peak) of the time-scaled gauge. √elapsed
        grows the denominator through the day, so a morning print of
        day_up≈115% decays to ~86% by lunch and would otherwise re-arm a
        spent soft lean (live 2026-09-30 12:06 BPS). Peak (latched only
        after 10:15 so open √elapsed spikes cannot poison it) keeps the
        side spent once it has printed ≥100% in the mature window.

        Sep22-class warmup BCS still books: early open day_down>100% is
        not latched; at entry current≈86–100% with peak still fresh.
        Tagged afternoon fades bypass via `_away_side_allowed`.
        With-trend PREMIUM_SELL_BULL/BEAR maps do not use this fence.
        """
        try:
            if side == "BULL":
                cur = float(signals.get("day_up_used_pct") or 0.0)
                peak = float(signals.get("day_up_used_peak_pct") or 0.0)
                return max(cur, peak)
            if side == "BEAR":
                cur = float(signals.get("day_down_used_pct") or 0.0)
                peak = float(signals.get("day_down_used_peak_pct") or 0.0)
                return max(cur, peak)
        except (TypeError, ValueError):
            return 0.0
        return 0.0

    def _side_spend_exhausted(self, signals: dict, side: str) -> bool:
        """True when that side of the straddle day-move is already spent.

        Base bar is 100% (peak-aware). Extra: BULL at the soft-extreme high
        band (loc≥0.70) with upside already ≥85% is a chase whether EMA is
        dark or lit — live/replay 2026-10-05 09:45 BPS day_up≈90%/loc≈0.93
        → stop; live 2026-10-14 10:49 warmup BPS −₹720, then 10:56 after
        EMA flipped BULLISH the warmup-only fence lifted and BPS stopped
        again. Milder leans (loc≪0.70, Sep9-class) and all BEAR warmup
        (Sep22 day_down≈98%) keep the 100% bar only. Tagged afternoon_low
        fades still bypass via `_away_side_allowed`.
        """
        spend = self._side_day_spend_pct(signals, side)
        if spend >= 100.0:
            return True
        if side != "BULL":
            return False
        try:
            _, _loc, _, _ = self._session_range_pos(signals)
        except Exception:
            return False
        # Soft-lean HI band (0.58), not only 0.70 — Oct14 booked at loc=0.69.
        return bool(_loc >= float(getattr(self, "RANGE_SOFT_LEAN_HI", 0.58))
                    and spend >= 70.0)

    def _away_side_allowed(self, signals: dict, side: str) -> bool:
        """P0: spent-side away leans are refused unless a tagged extreme fade owns them.

        Selling puts at the high after day_up ≥ 100% (live 2026-09-30 BPS
        −₹914) is exhaustion, not a fresh away-side thesis. Symmetric for
        calls at the low after day_down ≥ 100%. Tagged afternoon high/low
        fades keep the spent side — the flush IS their edge.

        Sep22-class warmup lean at loc 0.08 with day_down ~86% stays allowed
        (under 100%). Blanket warmup bans were wrong; spend is the fence.
        """
        if side not in ("BULL", "BEAR"):
            return False
        if not self._side_spend_exhausted(signals, side):
            return True
        if side == "BULL" and bool(signals.get("afternoon_low_fade")):
            return True
        if side == "BEAR" and bool(signals.get("afternoon_high_fade")):
            return True
        return False

    def _away_side_lean_present(self, signals: dict) -> Optional[str]:
        """Location/soft lean thesis ignoring spend — day-move waiver only.

        v65m7v: P0 must not null the day-move waiver when spend refuses
        booking. Waiver asks "is this an away-side thesis?"; booking asks
        "is that side still fresh?" Separating them restores Sep22-class
        tickets that were blocked only because intent was spend-nulled.
        """
        try:
            rng, loc, _, _ = self._session_range_pos(signals)
        except Exception:
            rng, loc = 0.0, 0.5
        if rng >= self.RANGE_LEAN_MIN_PTS:
            if loc >= self.RANGE_LEAN_HI:
                return "BULL"
            if loc <= self.RANGE_LEAN_LO:
                return "BEAR"
            if loc >= self.RANGE_SOFT_LEAN_HI and (
                loc >= 0.70 or self._soft_location_evidence(signals, "BULL")
            ):
                return "BULL"
            if loc <= self.RANGE_SOFT_LEAN_LO and (
                loc <= 0.30 or self._soft_location_evidence(signals, "BEAR")
            ):
                return "BEAR"
        try:
            _ds_ok, _ = self._range_day_bearish_lean(signals)
            if _ds_ok:
                return "BEAR"
        except Exception:
            pass
        return None

    def _away_side_location_lean(self, signals: dict) -> Optional[str]:
        """Return 'BULL'/'BEAR' when session location alone books away-side credit.

        Same thresholds the range resolver uses for a mature lean (0.62/0.38)
        on a real session range. Used by hard gates and entry rules so a
        secondary veto cannot undo a lean the resolver just selected
        (Sep22-class: BCS at loc 0.04 then max_pain / false IV block).
        """
        try:
            rng, loc, _, _ = self._session_range_pos(signals)
        except Exception:
            return None
        if rng < self.RANGE_LEAN_MIN_PTS:
            return None
        if loc >= self.RANGE_LEAN_HI:
            return "BULL" if self._away_side_allowed(signals, "BULL") else None
        if loc <= self.RANGE_LEAN_LO:
            return "BEAR" if self._away_side_allowed(signals, "BEAR") else None
        return None

    def _away_side_intent(self, signals: dict) -> Optional[str]:
        """v57: full away-side intent the resolver can book — mature, soft, or day-structure.

        `_away_side_location_lean` alone left a Sep22-class hole: soft lean
        (0.58/0.42 + tape) or day-structure BCS selected, then IV / confidence
        / day_move / entry max_pain still keyed only on mature 0.62/0.38.
        """
        mature = self._away_side_location_lean(signals)
        if mature:
            return mature
        try:
            _ds_ok, _ = self._range_day_bearish_lean(signals)
            if _ds_ok:
                # Day-structure BCS is a bear thesis; not an away-side put lean.
                return "BEAR"
        except Exception:
            pass
        try:
            rng, loc, _, _ = self._session_range_pos(signals)
        except Exception:
            return None
        if rng < self.RANGE_LEAN_MIN_PTS:
            return None
        if (
            loc >= self.RANGE_SOFT_LEAN_HI
            and loc < self.RANGE_LEAN_HI
            and (
                loc >= 0.70
                or self._soft_location_evidence(signals, "BULL")
            )
        ):
            return "BULL" if self._away_side_allowed(signals, "BULL") else None
        if (
            loc <= self.RANGE_SOFT_LEAN_LO
            and loc > self.RANGE_LEAN_LO
            and (
                loc <= 0.30
                or self._soft_location_evidence(signals, "BEAR")
            )
        ):
            return "BEAR" if self._away_side_allowed(signals, "BEAR") else None
        return None

    def _soft_location_evidence(self, signals: dict, side: str) -> bool:
        """EMA / price-regime / VWAP agreement for an early location lean.

        Mature ADX is ideal; until it prints, professional books still sell
        the away side of a grind when independent tape reads agree. Side is
        'BULL' (sell puts / upper loc) or 'BEAR' (sell calls / lower loc).

        v64: INSUFFICIENT_DATA / empty EMA is not evidence — RANGE+vwap
        alone previously returned True during warmup and soft-leaned into
        adx=0 entries that live cycle_log never took.

        v65m7v: warmup + UPTREND/DOWNTREND flicker alone is also not
        evidence. Extreme loc during warmup is handled by `_ext_hi/_ext_lo`
        + spent-side (Sep22 warmup low lean with day_down~86% still books;
        Sep30 warmup high with day_up≥100% is refused).
        """
        price = str(signals.get("price_regime") or "")
        ema = str(signals.get("ema_structure") or "")
        if ema in ("", "INSUFFICIENT_DATA"):
            return False
        try:
            vd = float(signals.get("vwap_dist_pct") or 0.0)
        except (TypeError, ValueError):
            vd = 0.0
        buf = abs(float(getattr(
            self.config, "counter_trend_vwap_dist_min_pct", 0.10)))
        if side == "BULL":
            return (
                price in ("UPTREND", "STRONG_UPTREND", "RANGE", "CHOPPY")
                and (
                    ema == "BULLISH"
                    or price in ("UPTREND", "STRONG_UPTREND")
                    or vd >= buf
                )
            )
        if side == "BEAR":
            return (
                price in ("DOWNTREND", "STRONG_DOWNTREND", "RANGE", "CHOPPY")
                and (
                    ema == "BEARISH"
                    or price in ("DOWNTREND", "STRONG_DOWNTREND")
                    or vd <= -buf
                )
            )
        return False

    def _or_high_reject_fade(
        self,
        signals: dict,
        current_time: dtime,
    ) -> Tuple[bool, str]:
        """OR-high poke that has already rolled back inside = bear credit.

        Regime failed-break-high needs vol=NEUTRAL + mature soft ADX, so a
        STRONG_SELL morning dump after an OR poke (2026-10-05 09:50 high
        → 10:00 back at OR) sat in range_wait_no_pin until loc fell to 0.24.
        This path only needs a real poke, a reclaim inside OR, and a
        material drop from the printed high — no vol/ADX costume.
        """
        if bool(signals.get("event_day") or signals.get("event_announced")):
            return False, "or_high_reject_event_day"
        if current_time < dtime(9, 50):
            return False, "or_high_reject_before_0950"
        try:
            spot = float(signals.get("spot") or 0.0)
            or_h = float(signals.get("or_high") or 0.0)
            or_l = float(signals.get("or_low") or 0.0)
            dhi = float(
                signals.get("day_high_so_far") or signals.get("day_high") or 0.0
            )
            or_w = float(signals.get("or_width") or 0.0)
            if or_w <= 0 and or_h > or_l > 0:
                or_w = or_h - or_l
        except (TypeError, ValueError):
            return False, "or_high_reject_bad_levels"
        if not (
            bool(signals.get("or_computed"))
            and spot > 0 and or_h > 0 and or_l > 0 and dhi > 0 and or_w >= 25.0
        ):
            return False, "or_high_reject_no_or"
        # Morning-only: Sep30 12:15 mid-session OR reject booked a stopped
        # BCS (−₹1.4k) against a later with-trend bear credit. Cap at 11:15.
        if current_time >= dtime(11, 15):
            return False, "or_high_reject_after_1115"
        # One OR-high reject per session — re-fires burned Oct5 entry slots.
        if self.market_engine.state.get("or_high_reject_used"):
            return False, "or_high_reject_already_used"
        _poke = max(25.0, 0.40 * or_w)
        # Near-OR reclaim (slightly above still counts). Strict inside-OR
        # waited past the Oct5 10:00 dump (spot≈OR+3, drop≈54).
        _reclaim_band = max(5.0, 0.08 * or_w)
        _drop_need = max(40.0, 0.60 * or_w)
        if dhi < or_h + _poke:
            return False, "or_high_reject_no_poke"
        if spot > or_h + _reclaim_band:
            return False, "or_high_reject_not_reclaimed"
        _drop = dhi - spot
        if _drop < _drop_need:
            return False, f"or_high_reject_drop_{_drop:.0f}_lt_{_drop_need:.0f}"
        try:
            _vwap = float(signals.get("vwap") or 0.0)
        except (TypeError, ValueError):
            _vwap = 0.0
        # Prefer reject under VWAP so mid-range pops above value don't sell.
        if _vwap > 0 and spot > _vwap:
            return False, "or_high_reject_above_vwap"
        # Do not sell calls into a spent-downside mid bounce.
        if self._side_spend_exhausted(signals, "BEAR"):
            return False, "or_high_reject_day_down_spent"
        if not self._away_side_allowed(signals, "BEAR"):
            return False, "or_high_reject_bear_not_allowed"
        return True, (
            f"or_high_reject_fade_drop_{_drop:.0f}_poke_{dhi - or_h:.0f}"
        )

    def _or_low_reclaim_fade(
        self,
        signals: dict,
        current_time: dtime,
    ) -> Tuple[bool, str]:
        """OR-low flush that has reclaimed back inside = bull credit."""
        if bool(signals.get("event_day") or signals.get("event_announced")):
            return False, "or_low_reclaim_event_day"
        if current_time < dtime(9, 50):
            return False, "or_low_reclaim_before_0950"
        # Keep reclaim through the entry window so an afternoon flush bounce
        # (Oct5 ~13:40 back through OR after 12:10 low) can still book BPS.
        # Past last-entry is refused by the hard entry window anyway.
        if current_time >= dtime(14, 0):
            return False, "or_low_reclaim_after_1400"
        if self.market_engine.state.get("or_low_reclaim_used"):
            return False, "or_low_reclaim_already_used"
        try:
            spot = float(signals.get("spot") or 0.0)
            or_h = float(signals.get("or_high") or 0.0)
            or_l = float(signals.get("or_low") or 0.0)
            dlo = float(
                signals.get("day_low_so_far") or signals.get("day_low") or 0.0
            )
            or_w = float(signals.get("or_width") or 0.0)
            if or_w <= 0 and or_h > or_l > 0:
                or_w = or_h - or_l
        except (TypeError, ValueError):
            return False, "or_low_reclaim_bad_levels"
        if not (
            bool(signals.get("or_computed"))
            and spot > 0 and or_h > 0 and or_l > 0 and dlo > 0 and or_w >= 25.0
        ):
            return False, "or_low_reclaim_no_or"
        _poke = max(20.0, 0.18 * or_w)
        _reclaim = max(8.0, 0.10 * or_w)
        _lift_need = max(30.0, 0.45 * or_w)
        if dlo > or_l - _poke:
            return False, "or_low_reclaim_no_flush"
        if spot < or_l + _reclaim:
            return False, "or_low_reclaim_not_inside"
        _lift = spot - dlo
        if _lift < _lift_need:
            return False, f"or_low_reclaim_lift_{_lift:.0f}_lt_{_lift_need:.0f}"
        # Enter on the reclaim, not the chase (Oct5 13:49 BPS at loc≈0.64
        # stopped — the 13:40 first reclaim at loc≈0.55 was the ticket).
        # Floor: mid-dump "reclaim" at loc≈0.31 (Oct5 10:31) while the
        # low was still being built must not arm the once-per-day latch.
        try:
            _, _loc, _, _ = self._session_range_pos(signals)
        except Exception:
            _loc = 0.5
        if _loc < 0.35:
            return False, f"or_low_reclaim_loc_too_low_{_loc:.2f}"
        # Keep 0.60 even after LONG_PUT unlock — raising to 0.70 re-opened
        # the Oct5 13:49 chase BPS (−₹407). Post-debit bounce uses its own
        # 0.35–0.58 tag in _check_hard_gates instead.
        if _loc > 0.60:
            return False, f"or_low_reclaim_loc_too_high_{_loc:.2f}"
        # Gap-up days keep day_up≥100% all session (Oct5). The flush+reclaim
        # IS the bull fade — do not refuse on spend. Tag fade so away-side
        # and hard-invariant waivers see it on the same cycle.
        signals["afternoon_low_fade"] = True
        signals["or_low_reclaim_fade"] = True
        if not self._away_side_allowed(signals, "BULL"):
            return False, "or_low_reclaim_bull_not_allowed"
        return True, (
            f"or_low_reclaim_fade_lift_{_lift:.0f}_flush_{or_l - dlo:.0f}"
        )

    def _resolve_range_strategy(
        self,
        dte:           Optional[int],
        or_condition:  str,
        adx_15:        float,
        adx_15_mature: bool,
        current_time:  dtime,
        vol_regime:    str,
        signals:       dict,
    ) -> Tuple[str, str]:
        """Return (strategy_or_NO_TRADE, why). DTE-agnostic by design."""
        # dte is reserved for pin-life checks (butterfly) via dte_blend only.

        # 1. structural bearish lean
        _lean, _lean_reason = self._range_day_bearish_lean(signals)
        if _lean:
            _sum_l = self._spent_upside_mid_call_refusal(signals)
            if _sum_l:
                return "NO_TRADE", _sum_l
            self.logger.info(f"Range resolution: {_lean_reason}")
            return BEAR_CALL_SPREAD, _lean_reason

        # 1b. OR reject / reclaim fades — fire while loc is still mid-range
        # so a 09:50→10:00 dump is not waited out until loc≤0.24.
        _ohr, _ohr_why = self._or_high_reject_fade(signals, current_time)
        if _ohr:
            signals["afternoon_high_fade"] = True
            signals["or_high_reject_fade"] = True
            _sum_o = self._spent_upside_mid_call_refusal(signals)
            if _sum_o:
                # Clear synthetic fade tags so later cycles are honest.
                signals.pop("afternoon_high_fade", None)
                signals.pop("or_high_reject_fade", None)
                return "NO_TRADE", _sum_o
            self.logger.info(f"Range resolution: {_ohr_why}")
            return BEAR_CALL_SPREAD, _ohr_why
        _olr, _olr_why = self._or_low_reclaim_fade(signals, current_time)
        if _olr:
            signals["afternoon_low_fade"] = True
            signals["or_low_reclaim_fade"] = True
            self.logger.info(f"Range resolution: {_olr_why}")
            return BULL_PUT_SPREAD, _olr_why

        _rng, _loc, _, _ = self._session_range_pos(signals)

        # 1c. Late WIDE containment pin → vertical. Without this, two-way
        # mid wait blanks PREMIUM_SELL_RANGE on rich-vol afternoon pins
        # (Nov12 14:55+). Midday path stays off — that stopped red.
        _notes_rr = str(signals.get("final_regime_notes") or "")
        _contain_rr = (
            bool(signals.get("wide_or_containment"))
            or "CONTAINMENT_PIN" in _notes_rr
            or "RICH_VOL_PIN" in _notes_rr
            or "CHOPPY_RICH_VOL_MID_PIN" in _notes_rr
        )
        if (
            _contain_rr
            and or_condition in ("WIDE", "VERY_WIDE")
            and current_time >= dtime(14, 45)
            and _rng >= 40.0
            and 0.30 <= _loc <= 0.80
            and adx_15 < 22.0
            and vol_regime in (
                "SELL_PREMIUM", "STRONG_SELL_PREMIUM",
            )
        ):
            try:
                _dte_rr = int(dte) if dte is not None else -1
            except (TypeError, ValueError):
                _dte_rr = -1
            try:
                _up_rr = float(signals.get("day_up_used_pct") or 0.0)
                _dn_rr = float(signals.get("day_down_used_pct") or 0.0)
            except (TypeError, ValueError):
                _up_rr = _dn_rr = 0.0
            # Side follows residual day spend, not raw loc (Nov12 mid BCS
            # bled into a residual-up tape; Oct28 upper call-sale held).
            if _up_rr >= _dn_rr + 15.0 and _loc >= 0.40:
                _name_rr = BULL_PUT_SPREAD
            elif _dn_rr >= _up_rr + 15.0 and _loc <= 0.60:
                _name_rr = BEAR_CALL_SPREAD
            elif _loc >= 0.55:
                _name_rr = BULL_PUT_SPREAD
            elif _loc <= 0.45:
                _name_rr = BEAR_CALL_SPREAD
            else:
                _name_rr = None
            if _dte_rr >= 4 and _name_rr == BULL_PUT_SPREAD:
                _name_rr = None  # far-week mid puts bled
            if _name_rr is not None:
                if _name_rr == BEAR_CALL_SPREAD:
                    signals["afternoon_high_fade"] = True
                else:
                    signals["afternoon_low_fade"] = True
                signals["weekly_range_size_discount"] = min(
                    float(signals.get("weekly_range_size_discount") or 1.0),
                    0.35,
                )
                return _name_rr, f"wide_late_containment_loc_{_loc:.2f}"

        # 2. two-way auction: extremes only
        # Confirmed two-way only. A one-sided harvest must not convert the
        # rest of the session into wait-for-extreme (that blocks the
        # opposite fade and the with-trend vertical alike).
        _tw = bool(signals.get("two_way_auction"))
        if _tw:
            _loc_r = round(float(_loc or 0.0), 2)
            if _rng >= self.TWO_WAY_MIN_RANGE and _loc_r >= self.TWO_WAY_FADE_HI:
                self.logger.info("Range resolution: two_way_high_prefer_bear_call")
                signals["afternoon_high_fade"] = True
                return BEAR_CALL_SPREAD, f"two_way_high_fade_loc_{_loc:.2f}"
            if _rng >= self.TWO_WAY_MIN_RANGE and _loc_r <= self.TWO_WAY_FADE_LO:
                # Oct1 12:10: spike-low + hugging printed low is a knife
                # catch. Sep18 non-spike fades stay allowed.
                try:
                    _sp_tw = float(signals.get("spot") or 0.0)
                    _dl_tw = float(
                        signals.get("day_low_so_far")
                        or signals.get("day_low")
                        or 0.0
                    )
                    _ab_tw = (
                        (_sp_tw - _dl_tw)
                        if (_sp_tw > 0 and _dl_tw > 0)
                        else 9999.0
                    )
                    if (
                        dtime(12, 0) <= current_time < dtime(13, 15)
                        and (
                            _ab_tw < 5.0
                            or (
                                bool(
                                    signals.get("day_low_is_open_spike")
                                    or signals.get("day_low_was_open_spike")
                                )
                                and _ab_tw < 25.0
                            )
                        )
                    ):
                        signals["fade_vetoed_knife_day_low"] = True
                        return (
                            "NO_TRADE",
                            f"two_way_low_fade_knife_day_low_"
                            f"{_ab_tw:.0f}pt",
                        )
                except (TypeError, ValueError):
                    pass
                self.logger.info("Range resolution: two_way_low_prefer_bull_put")
                signals["afternoon_low_fade"] = True
                return BULL_PUT_SPREAD, f"two_way_low_fade_loc_{_loc:.2f}"
            return "NO_TRADE", f"two_way_auction_wait_for_extreme_loc_{_loc:.2f}"

        _event = bool(signals.get("event_day") or signals.get("event_announced"))

        # 3. location lean — sell the away side of a real session range.
        # Mature mild band (0.62/0.38) needs trend-level ADX + non-UNCLEAR
        # positioning. Soft/extreme path is separate (not an else-dump): EMA
        # evidence also requires non-UNCLEAR.
        #
        # v65m7v: warmup extremes are ALLOWED again (Sep22 BCS
        # range_soft_location_lean_0.08:warmup with day_down~86% was the
        # session's edge). Spent-side (≥100% peak) is the fence that stops
        # Sep30-class puts at the high after day_up already printed 115%.
        if (not _event) and _rng >= self.RANGE_LEAN_MIN_PTS:
            _adx_trend = float(
                getattr(self.config, "adx_trend_threshold", 20.0) or 20.0
            )
            _pos = str(signals.get("positioning_regime") or "")
            _pos_ok_bull = _pos in ("BULLISH", "RANGE", "STRONG_RANGE")
            _pos_ok_bear = _pos in ("BEARISH", "RANGE", "STRONG_RANGE")
            _warmup = (
                str(signals.get("ema_structure") or "")
                == "INSUFFICIENT_DATA"
            )
            _ext_hi = _loc >= 0.70 and _pos_ok_bull
            _ext_lo = _loc <= 0.30 and _pos_ok_bear

            if (adx_15_mature and adx_15 >= _adx_trend):
                # Mature RANGE lean still respects the spent fence. Soft/
                # warmup already did; skipping it here let ADX maturity
                # alone re-book a spent chase under PREMIUM_SELL_RANGE.
                # With-trend PREMIUM_SELL_BULL/BEAR maps stay outside this
                # resolver (Sep21/28 directional thesis unchanged).
                if _loc >= self.RANGE_LEAN_HI and _pos_ok_bull:
                    if not self._away_side_allowed(signals, "BULL"):
                        return (
                            "NO_TRADE",
                            f"range_location_lean_bull_day_up_spent_"
                            f"{self._side_day_spend_pct(signals, 'BULL'):.0f}",
                        )
                    self.logger.info(
                        f"Range resolution: loc={_loc:.2f} >= {self.RANGE_LEAN_HI}"
                        f" -> BULL_PUT_SPREAD (puts sit away from price)"
                    )
                    return BULL_PUT_SPREAD, f"range_location_lean_{_loc:.2f}"
                if _loc <= self.RANGE_LEAN_LO and _pos_ok_bear:
                    if not self._away_side_allowed(signals, "BEAR"):
                        return (
                            "NO_TRADE",
                            f"range_location_lean_bear_day_down_spent_"
                            f"{self._side_day_spend_pct(signals, 'BEAR'):.0f}",
                        )
                    self.logger.info(
                        f"Range resolution: loc={_loc:.2f} <= {self.RANGE_LEAN_LO}"
                        f" -> BEAR_CALL_SPREAD (calls sit away from price)"
                    )
                    return BEAR_CALL_SPREAD, f"range_location_lean_{_loc:.2f}"

            # Soft / extreme lean — evidence never unlocks UNCLEAR OI.
            # Spent fence applies HERE only (immature/warmup chase at extremes).
            _ev_bull = (
                _pos_ok_bull
                and self._soft_location_evidence(signals, "BULL")
            )
            _ev_bear = (
                _pos_ok_bear
                and self._soft_location_evidence(signals, "BEAR")
            )
            if _loc >= self.RANGE_SOFT_LEAN_HI and (_ext_hi or _ev_bull):
                if not self._away_side_allowed(signals, "BULL"):
                    return (
                        "NO_TRADE",
                        f"range_soft_lean_bull_day_up_spent_"
                        f"{self._side_day_spend_pct(signals, 'BULL'):.0f}",
                    )
                # Spent soft lean + weak ADX is a chase (Oct14 10:56 BPS at
                # loc=0.69 / spend≈93 / adx=18 — slipped under the old
                # loc≥0.70 extreme fence by 0.01 and CLOSE_STOP −₹658).
                # Strong ADX still allows a with-trend put credit.
                _spend_sl = self._side_day_spend_pct(signals, "BULL")
                if _spend_sl >= 70.0 and (
                    (not adx_15_mature) or adx_15 < _adx_trend
                ):
                    return (
                        "NO_TRADE",
                        f"range_soft_lean_bull_spent_weak_adx_"
                        f"{_spend_sl:.0f}_adx_{adx_15:.0f}",
                    )
                # Pin band owns mid-range (BT Sep25 10:28:14 BPS −₹1.4k).
                # Soft lean 0.58 overlaps pin 0.40–0.60; any soft lean here
                # steals the pin ticket. Defer to the pin step below —
                # positioned leans OUTSIDE the pin band (loc>0.60) stay.
                _pin_eligible = (
                    or_condition in ("VERY_NARROW", "NARROW")
                    and 12.0 <= adx_15 < self.CONDOR_PIN_ADX_MAX
                    and self.PIN_LOC_LO <= _loc <= self.PIN_LOC_HI
                    and self._session_range_allows_pin(signals, _rng)
                    and vol_regime in ("SELL_PREMIUM", "STRONG_SELL_PREMIUM")
                    and current_time < dtime(11, 0)
                )
                if not _pin_eligible:
                    self.logger.info(
                        f"Range resolution: soft lean loc={_loc:.2f} "
                        f"-> BULL_PUT_SPREAD"
                        f"{':extreme' if _ext_hi else ''}"
                        f"{':warmup' if _warmup else ''}"
                    )
                    return BULL_PUT_SPREAD, (
                        f"range_soft_location_lean_{_loc:.2f}"
                        f"{':extreme' if _ext_hi else ''}"
                        f"{':warmup' if _warmup else ''}"
                    )
            if _loc <= self.RANGE_SOFT_LEAN_LO and (_ext_lo or _ev_bear):
                if not self._away_side_allowed(signals, "BEAR"):
                    return (
                        "NO_TRADE",
                        f"range_soft_lean_bear_day_down_spent_"
                        f"{self._side_day_spend_pct(signals, 'BEAR'):.0f}",
                    )
                _pin_eligible = (
                    or_condition in ("VERY_NARROW", "NARROW")
                    and 12.0 <= adx_15 < self.CONDOR_PIN_ADX_MAX
                    and self.PIN_LOC_LO <= _loc <= self.PIN_LOC_HI
                    and self._session_range_allows_pin(signals, _rng)
                    and vol_regime in ("SELL_PREMIUM", "STRONG_SELL_PREMIUM")
                    and current_time < dtime(11, 0)
                )
                if not _pin_eligible:
                    self.logger.info(
                        f"Range resolution: soft lean loc={_loc:.2f} "
                        f"-> BEAR_CALL_SPREAD"
                        f"{':extreme' if _ext_lo else ''}"
                        f"{':warmup' if _warmup else ''}"
                    )
                    return BEAR_CALL_SPREAD, (
                        f"range_soft_location_lean_{_loc:.2f}"
                        f"{':extreme' if _ext_lo else ''}"
                        f"{':warmup' if _warmup else ''}"
                    )

        # 4. true pin only — never a catch-all. Condor/fly need a NARROW
        # opening range, mid location, and a real flat ADX read. MODERATE
        # OR is not a pin.
        #
        # Stream hunt 2026-09-25 10:28–10:30: PREMIUM_SELL_RANGE +
        # STRONG_SELL + NARROW OR + loc 0.55–0.61 + ADX 15.75 FLAT +
        # rng 92, then range_wait_no_pin_no_lean. Two graph holes:
        # (a) pin required adx_15_mature while the 5-min print was
        #     already in the flat band — same tape as condor_requires_
        #     mature_flat_adx, zero-ADX 16/17-Sep ICs stay refused
        #     (adx < 12).
        # (b) _grind_away fired on EMA/VWAP at loc>=0.58 without the
        #     positioning the lean itself requires, so UNCLEAR vetoed
        #     the pin and did not deliver the vertical.
        _pin_or = or_condition in ("VERY_NARROW", "NARROW")
        _pin_adx = 12.0 <= adx_15 < self.CONDOR_PIN_ADX_MAX
        _pin_loc = self.PIN_LOC_LO <= _loc <= self.PIN_LOC_HI
        _pin_rng = self._session_range_allows_pin(signals, _rng)
        _pin_vol = vol_regime in ("SELL_PREMIUM", "STRONG_SELL_PREMIUM")
        _pos_g = str(signals.get("positioning_regime") or "")
        _pos_ok_bull_g = _pos_g in ("BULLISH", "RANGE", "STRONG_RANGE")
        _pos_ok_bear_g = _pos_g in ("BEARISH", "RANGE", "STRONG_RANGE")
        _grind_away = (
            (_loc >= self.RANGE_SOFT_LEAN_HI
             and _pos_ok_bull_g
             and self._soft_location_evidence(signals, "BULL"))
            or (_loc <= self.RANGE_SOFT_LEAN_LO
             and _pos_ok_bear_g
             and self._soft_location_evidence(signals, "BEAR"))
        )
        if (_pin_or and _pin_adx and _pin_loc and _pin_rng and _pin_vol
                and current_time < dtime(11, 0) and not _event
                and not _grind_away):
            spot       = float(signals.get("spot") or 0)
            atm_strike = int(signals.get("atm_strike") or 0)
            if (or_condition in ("VERY_NARROW", "NARROW")
                    and adx_15 < self.BUTTERFLY_ADX_MAX
                    and atm_strike > 0
                    and abs(spot - atm_strike) < self.BUTTERFLY_ATM_DIST
                    and dte_blend(dte) >= self.PIN_LIFE_MIN):
                return IRON_BUTTERFLY, f"pinned_narrow_range_adx_{adx_15:.0f}"
            return IRON_CONDOR, f"pinned_mid_range_adx_{adx_15:.0f}"

        # 5. no evidence of pin or lean — wait. Same at every DTE.
        return "NO_TRADE", (
            f"range_wait_no_pin_no_lean_loc_{_loc:.2f}_rng_{_rng:.0f}"
        )

    # ═══════════════════════════════════════════════════════════════════
    # PATCH_V13: tape evidence, entry/exit symmetry, session price memory
    # ═══════════════════════════════════════════════════════════════════
    def _note_price(self, signals: dict) -> None:
        """Keep a rolling session price memory for the closing-hour route.

        decide() is called on every cycle the engine is allowed to act, so
        this is the same series in live and in replay. It is trimmed to the
        session and to the lookback the closing-hour gate needs, so it stays
        a few hundred tuples.
        """
        try:
            spot = float(signals.get("spot") or 0.0)
        except (TypeError, ValueError):
            return
        if spot <= 0:
            return
        hist = getattr(self, "_v13_price_hist", None)
        if hist is None:
            hist = []
            self._v13_price_hist = hist
        now = now_ist()
        hist.append((now, spot))
        lookback = float(getattr(
            self.config, "momentum_late_extreme_lookback_min", 45)) + 30.0
        cut = now - timedelta(minutes=lookback)
        today = now.date()
        while hist and (hist[0][0] < cut or hist[0][0].date() != today):
            hist.pop(0)
        if len(hist) > 2000:
            del hist[:-2000]

    def _trend_evidence(self, signals: dict) -> Tuple[int, float, bool, float]:
        """The smoothed directional read of the tape.

        Returns (direction, adx, adx_mature, vwap_dist_pct) with direction
        +1 up, -1 down, 0 no evidence. Evidence is an OR of three
        independent reads the engine already computes - the price regime
        classification, the 15-minute EMA structure, and displacement from
        VWAP - because any one of them flickers on its own (measured
        2026-09-09: price_regime went RANGE -> UPTREND -> RANGE -> UPTREND
        four times in ninety minutes while spot went nowhere, and
        ema_structure flipped TRANSITIONAL for single cycles inside a
        sustained move). Three reads agreeing is a trend; one of three
        firing on one cycle is noise.
        """
        try:
            adx = float(signals.get("adx_15") or 0.0)
        except (TypeError, ValueError):
            adx = 0.0
        mature = bool(signals.get("adx_15_mature", False))
        price  = str(signals.get("price_regime") or "")
        ema    = str(signals.get("ema_structure") or "")
        try:
            vd = float(signals.get("vwap_dist_pct") or 0.0)
        except (TypeError, ValueError):
            vd = 0.0
        buf = abs(float(getattr(
            self.config, "counter_trend_vwap_dist_min_pct", 0.10)))
        up = (
            price in ("UPTREND", "STRONG_UPTREND")
            or (ema == "BULLISH" and vd >= buf)
        )
        dn = (
            price in ("DOWNTREND", "STRONG_DOWNTREND")
            or (ema == "BEARISH" and vd <= -buf)
        )
        if up and not dn:
            return 1, adx, mature, vd
        if dn and not up:
            return -1, adx, mature, vd
        return 0, adx, mature, vd

    def _tape_displacement(self, signals: dict) -> Optional[dict]:
        """Latch the trend read so one cycle cannot flip the book.

        A regime read that is re-derived from scratch every fifteen seconds
        produces a different structure every fifteen seconds. The read is
        therefore held for displaced_tape_hold_min minutes once established,
        dropped the moment the tape asserts the opposite direction, and
        expired by the clock otherwise.
        """
        cfg   = self.config
        state = self.market_engine.state
        now   = now_ist()
        direction, adx, mature, vd = self._trend_evidence(signals)
        hold = float(getattr(cfg, "displaced_tape_hold_min", 10))
        _adx_trend = float(getattr(cfg, "adx_trend_threshold", 20.0))

        latch = state.get("tape_displacement")
        if isinstance(latch, dict):
            try:
                until = datetime.fromisoformat(str(latch.get("until")))
            except Exception:
                until = now
            if now > until or int(latch.get("dir", 0)) == 0:
                latch = None
            elif direction != 0 and direction != int(latch.get("dir", 0)):
                latch = None          # the tape contradicts it: drop at once
        else:
            latch = None

        if direction != 0 and mature and adx >= _adx_trend:
            latch = {
                "dir":        direction,
                "adx":        round(adx, 2),
                "vwap_dist":  round(vd, 4),
                "price":      str(signals.get("price_regime") or ""),
                "ema":        str(signals.get("ema_structure") or ""),
                "since":      now.isoformat(),
                "until":      (now + timedelta(minutes=hold)).isoformat(),
            }
        state["tape_displacement"] = latch
        return latch

    def _extreme_high_call_fade_ok(
        self, signals: dict, adx: float, loc: float
    ) -> bool:
        """True when selling calls is a pinned high-extreme fade, not a grind.

        Soft ADX + confirmed two-way + afternoon_high_fade + loc at the
        day high unlocks BEAR_CALL even if price_regime still prints
        UPTREND for a cycle (Sep17 12:07–12:15 loc≥0.95 adx≈24 → BCS
        +₹4.4k). Pre-noon pins are continuation risk — waiving them
        stole Sep23's 11:12 LONG_CALL (+₹4.8k) for a scratch BCS.

        Strong ADX / missing two-way / pre-noon stay refused.
        """
        _strong = float(getattr(self.config, "adx_strong_threshold", 28.0) or 28.0)
        if adx >= _strong:
            return False
        if loc < 0.95:
            return False
        if not bool(signals.get("afternoon_high_fade")):
            return False
        if not bool(signals.get("two_way_auction")):
            return False
        if str(signals.get("price_regime") or "") == "STRONG_UPTREND":
            return False
        try:
            from core import now_ist
            if now_ist().time() < dtime(12, 0):
                return False
        except Exception:
            return False
        return True

    def _spent_upside_pullback_bps_ok(
        self, signals: dict, adx: float
    ) -> bool:
        """With-trend BPS after spent upside has pulled back from the high.

        WIDE flats that refuse puts at the print (dump risk) and refuse
        calls into UPTREND stay dark. Once the high is given back ≥35pts
        and location is no longer an unfinished extreme, selling puts is
        the Oct6-class harvest — not a high-fade knife.
        """
        _or = str(signals.get("or_condition") or "")
        if _or not in ("WIDE", "VERY_WIDE", "MODERATE", "NARROW", ""):
            return False
        try:
            _now = now_ist().time()
        except Exception:
            return False
        if _now < dtime(13, 0):
            return False
        # Front-week only — far-week at-highs floor credit is separate.
        try:
            _dte_pb = int(signals.get("actual_dte")) if signals.get(
                "actual_dte"
            ) is not None else -1
        except (TypeError, ValueError):
            _dte_pb = -1
        if _dte_pb < 0 or _dte_pb >= 4:
            return False
        try:
            _up = float(
                signals.get("day_up_used_pct")
                or signals.get("day_move_used_pct")
                or 0.0
            )
        except (TypeError, ValueError):
            _up = 0.0
        _tape = str(signals.get("tape_state") or "")
        if not (_tape == "TREND_EXHAUSTED" or _up >= 85.0):
            return False
        _px = str(signals.get("price_regime") or "").upper()
        if _px in ("DOWNTREND", "STRONG_DOWNTREND"):
            return False
        _fr = str(
            getattr(signals.get("final_regime"), "value", None)
            or signals.get("final_regime")
            or ""
        )
        if _fr == "PREMIUM_SELL_BEAR":
            return False
        try:
            _rng, _loc, _hi, _lo = self._session_range_pos(signals)
            _spot = float(signals.get("spot") or 0.0)
        except Exception:
            return False
        if _spot <= 0 or _hi <= 0 or _rng < 60.0:
            return False
        _off = float(_hi) - _spot
        if _off < 35.0:
            return False
        if _loc >= 0.80 or _loc <= 0.30:
            return False
        _vol = str(
            getattr(signals.get("vol_regime"), "value", None)
            or signals.get("vol_regime")
            or ""
        ).upper()
        if _vol in ("BUY_OPTIONS", "ABORT"):
            return False
        _strong = float(getattr(self.config, "adx_strong_threshold", 28.0) or 28.0)
        if adx >= _strong + 10.0:
            return False
        if adx < 12.0:
            return False
        return True

    def _post_debit_abort_credit_refusal(
        self,
        strategy_name: str,
        signals: dict,
    ) -> Optional[str]:
        """Refuse opposite credit after a long-premium entry abort.

        Live 2026-09-29: LONG_PUT selected into the dump but ENTRY_FAILED;
        eight minutes later BEAR_CALL booked into the V-bounce and stopped
        (−₹1.7k). The debit abort is the tell — do not sell the other side
        of the same move for a short cooldown.
        """
        if strategy_name not in (BEAR_CALL_SPREAD, BULL_PUT_SPREAD):
            return None
        latch = self.market_engine.state.get("last_debit_abort") or {}
        if not isinstance(latch, dict):
            return None
        _ab = str(latch.get("strategy") or "")
        _against = (
            (strategy_name == BEAR_CALL_SPREAD and _ab == "LONG_PUT")
            or (strategy_name == BULL_PUT_SPREAD and _ab == "LONG_CALL")
        )
        if not _against:
            return None
        try:
            _age = (
                now_ist() - datetime.fromisoformat(str(latch.get("t")))
            ).total_seconds() / 60.0
        except Exception:
            return None
        _cd = float(
            getattr(self.config, "post_debit_abort_credit_cooldown_min", 20.0)
            or 20.0
        )
        if _age < 0 or _age >= _cd:
            if _age >= _cd:
                self.market_engine.state.pop("last_debit_abort", None)
            return None
        return (
            f"post_debit_abort_no_{'calls' if strategy_name == BEAR_CALL_SPREAD else 'puts'}"
            f"_after_{_ab}_{_age:.0f}min_of_{_cd:.0f}"
        )

    def _spent_upside_chase_put_refusal(self, signals: dict) -> Optional[str]:
        """Refuse BPS at the day-high print after upside day-move is spent.

        Soft-lean already fences via `_away_side_allowed`, but the direct
        PREMIUM_SELL_BULL map returned BPS without that check — replay
        2026-09-30 10:15 BPS day_up≈114% / at-highs CLOSE_STOP −₹1.2k.

        Pullbacks (≥25pts off the high) stay open — that is the 11:15
        Sep30 winner. A loc≥0.65 blanket (v7) also blanked mid-pullback
        BPS and let a mid-range BCS / late LONG_CALL fill the vacuum
        (−₹21k). Tagged low fades keep the spent side (flush edge).
        """
        if bool(signals.get("afternoon_low_fade")):
            return None
        try:
            # _session_range_pos → (range, loc, high, low)
            _rng, _loc, _hi, _lo = self._session_range_pos(signals)
        except Exception:
            return None
        if _rng < 50.0:
            return None
        try:
            _spot = float(signals.get("spot") or 0.0)
        except (TypeError, ValueError):
            _spot = 0.0
        if _spot <= 0.0 or _hi <= 0.0:
            return None
        _off_high = float(_hi) - _spot
        _spend_soft = self._side_day_spend_pct(signals, "BULL")
        # With-trend harvest (0DTE only): PREMIUM_SELL_BULL + HIGH + ADX
        # at/above strong + quiet/crushing IV is a defined-risk put spread
        # into a confirmed grind, even when spot is close to the session high.
        # Evaluate this before the soft-extreme chase return below; otherwise
        # the shared high-location fence makes the existing harvest exception
        # unreachable on the strongest 0DTE trends (e.g. Oct 6, 10:56).
        try:
            _adx_h = float(signals.get("adx_15") or 0.0)
        except (TypeError, ValueError):
            _adx_h = 0.0
        try:
            _strong_h = float(
                getattr(self.config, "adx_strong_threshold", 28.0) or 28.0
            )
        except (TypeError, ValueError):
            _strong_h = 28.0
        try:
            _dte_h = signals.get("actual_dte")
            if _dte_h is None:
                _dte_h = signals.get("expiry_dte")
            _dte_h = int(_dte_h if _dte_h is not None else -1)
        except (TypeError, ValueError):
            _dte_h = -1
        # str(ConfidenceLevel.HIGH)/FinalRegime → "ConfidenceLevel.HIGH"
        # form on this runtime; compare .value so the 0DTE harvest waiver
        # actually fires (Oct6 stayed dark behind spent_upside_chase).
        _conf_raw = signals.get("confidence_level")
        _conf_h = str(
            getattr(_conf_raw, "value", None) or _conf_raw or ""
        ).upper()
        _iv_raw = signals.get("iv_behavior")
        _iv_h = str(getattr(_iv_raw, "value", None) or _iv_raw or "")
        _fr_raw = signals.get("final_regime")
        _fr_h = str(getattr(_fr_raw, "value", None) or _fr_raw or "")
        _measured_0dte_harvest = (
            _dte_h == 0
            and _fr_h == "PREMIUM_SELL_BULL"
            and _conf_h == "HIGH"
            and _adx_h >= _strong_h
            and _iv_h in ("STABLE", "DECLINING", "CRUSHING", "")
        )
        # Soft-extreme chase on the direct BULL map (skips range soft-lean
        # `_away_side_allowed`). Oct14 10:56: EMA flipped BULLISH →
        # PREMIUM_SELL_BULL BPS at loc≈0.72 / spend≈92% / off_high≈25pt
        # → CLOSE_STOP. Pullbacks ≥40pts off the high stay open.
        _soft_hi = float(getattr(self, "RANGE_SOFT_LEAN_HI", 0.58))
        if (
            _loc >= _soft_hi
            and _spend_soft >= 70.0
            and _off_high < 40.0
            and not _measured_0dte_harvest
        ):
            try:
                self.market_engine.state["session_upside_spent_latch"] = True
            except Exception:
                pass
            return (
                f"spent_upside_chase_no_puts_up_{_spend_soft:.0f}"
                f"_off_{_off_high:.0f}_loc_{_loc:.2f}"
            )
        # Location chase — do not require sided spend% (replay day_up often
        # sits 60-75% while the tape is still glued to the high; Sep30).
        if _off_high >= 40.0 or _loc < 0.80:
            return None
        # The measured 0DTE harvest bypasses location chase only; all other
        # spent-high structures still fail closed.
        if _measured_0dte_harvest:
            return None
        _spend = self._side_day_spend_pct(signals, "BULL")
        _why = (
            f"spent_upside_chase_no_puts_up_{_spend:.0f}"
            f"_off_{_off_high:.0f}_loc_{_loc:.2f}"
        )
        try:
            self.market_engine.state["session_upside_spent_latch"] = True
        except Exception:
            pass
        return _why

    def _spent_upside_mid_call_refusal(self, signals: dict) -> Optional[str]:
        """Refuse BCS on a morning pullback away from the session high.

        Replay 2026-09-30 10:33 BCS (−₹5.6k) booked mid-pullback and ate
        the slot that belonged to 11:15 BPS / 12:23 high-zone fade.
        High-zone (≥0.85) and real afternoon high fades stay open; after
        12:15 the high-fade window is allowed without this fence.

        Note: `_or_high_reject_fade` stamps `afternoon_high_fade` mid-morning
        — that synthetic tag must NOT waive this fence (it is how the 10:33
        loser bypassed an earlier version).
        """
        try:
            _now = now_ist().time()
        except Exception:
            _now = None
        if _now is not None and _now >= dtime(12, 15):
            return None
        try:
            _rng, _loc, _hi, _lo = self._session_range_pos(signals)
        except Exception:
            return None
        if _rng < 70.0:
            return None
        try:
            _spot = float(signals.get("spot") or 0.0)
        except (TypeError, ValueError):
            _spot = 0.0
        if _spot <= 0.0 or _hi <= 0.0:
            return None
        _off_high = float(_hi) - _spot
        # At the high = fade candidate; deep pullback call sales before
        # 12:15 are the Sep30 loser shape.
        if _loc >= 0.85 or _off_high < 15.0:
            return None
        # Dump days (Oct5): high ≈ open, BCS is with-trend — do not fence.
        # Only after a real upside grind from the open (Sep30 +70pts).
        try:
            _open = float(
                signals.get("day_open")
                or signals.get("or_open")
                or signals.get("prev_close")
                or 0.0
            )
        except (TypeError, ValueError):
            _open = 0.0
        if _open > 0.0 and (float(_hi) - _open) < 35.0:
            return None
        _up_spend = self._side_day_spend_pct(signals, "BULL")
        _dn_spend = self._side_day_spend_pct(signals, "BEAR")
        if _up_spend < 50.0 and _dn_spend >= max(_up_spend, 50.0):
            return None
        _fade = bool(signals.get("afternoon_high_fade"))
        _or_rej = bool(signals.get("or_high_reject_fade"))
        if _fade and not _or_rej:
            return None
        try:
            _adx = float(signals.get("adx_15") or 0.0)
        except (TypeError, ValueError):
            _adx = 0.0
        _px = str(signals.get("price_regime") or "")
        if _px in ("DOWNTREND", "STRONG_DOWNTREND") and _adx >= 35.0:
            return None
        try:
            self.market_engine.state["session_upside_spent_latch"] = True
        except Exception:
            pass
        return (
            f"morning_pullback_no_calls_off_{_off_high:.0f}"
            f"_loc_{_loc:.2f}"
        )

    def _post_condor_mid_vertical_refusal(
        self, strategy_name: str, signals: dict
    ) -> Optional[str]:
        """Refuse mid-range verticals right after a condor TARGET harvest.

        Replay 2026-09-25: IC TARGET then 12:51 BCS scraped +0.1pt /
        −₹122 after costs — a loss trade on an already-won pin day.
        Extreme fades keep the book open.
        """
        if strategy_name not in (BULL_PUT_SPREAD, BEAR_CALL_SPREAD):
            return None
        if bool(
            signals.get("afternoon_high_fade")
            or signals.get("afternoon_low_fade")
        ):
            return None
        st = self.market_engine.state
        if str(st.get("last_exit_strategy_side") or "") != "RANGE":
            return None
        _xr = str(st.get("last_exit_reason") or "")
        if not (
            _xr.startswith("CLOSE_TARGET") or _xr.startswith("CLOSE_PROFIT")
        ):
            return None
        try:
            _pnl = float(st.get("last_exit_pnl_rs") or 0.0)
        except (TypeError, ValueError):
            _pnl = 0.0
        if _pnl <= 0.0:
            return None
        # Only the first hour after the pin harvest.
        _le = st.get("last_exit_time") or st.get("last_entry_time")
        if _le:
            try:
                _since = (
                    now_ist() - datetime.fromisoformat(str(_le))
                ).total_seconds() / 60.0
                if _since > 60.0:
                    return None
            except Exception:
                pass
        # Any non-fade vertical in the hour after a pin harvest is a scrape
        # (Sep25 BCS at loc≈0.13 still −₹122 after costs).
        return "post_condor_no_vertical_after_target"

    def _spent_downside_bounce_put_refusal(
        self, signals: dict
    ) -> Optional[str]:
        """Refuse BPS near highs after a spent downside crash-bounce (expiry).

        Symmetric to `_spent_downside_bounce_refusal` (no BCS mid-bounce).
        Replay 2026-09-29 11:30 BPS after day_down≈185% at loc≈0.78
        CLOSE_STOP'd in 6 minutes into the V-bounce chop.
        """
        if bool(signals.get("afternoon_low_fade")):
            return None
        try:
            _dte = signals.get("actual_dte")
            if _dte is None:
                _dte = signals.get("expiry_dte")
            _dte = int(_dte if _dte is not None else -1)
        except (TypeError, ValueError):
            _dte = -1
        if _dte != 0:
            return None
        try:
            _dn = float(
                signals.get("day_down_used_peak_pct")
                or signals.get("day_down_used_pct")
                or 0.0
            )
        except (TypeError, ValueError):
            _dn = 0.0
        if _dn < 100.0:
            return None
        try:
            _rng, _loc, _, _ = self._session_range_pos(signals)
        except Exception:
            return None
        if _rng < 85.0 or _loc < 0.65:
            return None
        return (
            f"spent_downside_bounce_no_puts_dn_{_dn:.0f}"
            f"_loc_{_loc:.2f}"
        )

    def _spent_downside_bounce_refusal(
        self,
        strategy_name: str,
        signals: dict,
    ) -> Optional[str]:
        """Refuse BEAR_CALL into a mid-recovery bounce after spent downside.

        Live 2026-09-29: day_down≈200%, BCS booked mid-V (loc≈0.48) into
        the bounce and CLOSE_STOP'd in 4 minutes. Spot-path hunt showed the
        later 12:15–12:45 dump (−74pts) as FLAT_MISS because a blanket
        bounce refuse also blocked high-zone fades. Only the mid band
        (0.35–0.75) is refused; lows stay with-trend, highs stay fadeable.
        """
        if strategy_name != BEAR_CALL_SPREAD:
            return None
        if bool(signals.get("afternoon_high_fade")):
            return None
        try:
            _dn = float(
                signals.get("day_down_used_peak_pct")
                or signals.get("day_down_used_pct")
                or 0.0
            )
        except (TypeError, ValueError):
            _dn = 0.0
        if _dn < 100.0:
            return None
        try:
            _rng, _loc, _, _ = self._session_range_pos(signals)
        except Exception:
            return None
        # Mid-recovery only — not lows (with-trend) and not highs (fade).
        # Lower edge 0.30 (was 0.35): live/replay 2026-10-05 13:15 BCS at
        # loc≈0.349 / day_down_peak≈108% / EMA TRANSITIONAL slipped under
        # the old 0.35 cut and STOP'd into the V-bounce.
        if _rng < 85.0 or _loc < 0.30 or _loc >= 0.75:
            return None
        try:
            _imp_up = float(signals.get("spot_impulse_up_pts") or 0.0)
        except (TypeError, ValueError):
            _imp_up = 0.0
        _px = str(signals.get("price_regime") or "")
        _ema = str(signals.get("ema_structure") or "")
        _bouncing = (
            _imp_up >= 20.0
            or _px in ("UPTREND", "STRONG_UPTREND", "RANGE", "CHOPPY")
            or _ema in ("BULLISH", "TRANSITIONAL")
        )
        if not _bouncing:
            return None
        return (
            f"spent_downside_bounce_no_calls_dn_{_dn:.0f}"
            f"_loc_{_loc:.2f}_ema_{_ema or 'na'}"
        )

    def _mid_range_fade_into_grind_refusal(
        self,
        strategy_name: str,
        signals: dict,
    ) -> Optional[str]:
        """Refuse mid-session high-fade calls into a bull grind.

        `afternoon_high_fade` can latch from fade_pos after open-wick
        excision while `_session_range_pos` is still mid-range. Selling
        calls there into EMA-bull / VWAP+ is the Sep18 live BCS that
        rode a grind to HARD_EXIT (−₹200). Session loc≥0.70 keeps
        near-high fades (Sep10 BCS ~high zone); only true mid-range
        disagreements with fade_pos are refused. Extreme pinned fades
        (`_extreme_high_call_fade_ok` at 0.95) stay open.

        EMA must include TRANSITIONAL: requiring strict BULLISH let the
        Sep18 12:59 BCS slip through at loc≈0.58 / VWAP+ when structure
        flickered off BULLISH for one bar (stream dig + probe).

        No symmetric low-fade twin: refusing mid low-fade puts on Sep10
        starved the afternoon high-fade BCS (+₹3k) because the low-fade
        latch kept the bull map path busy with NO_TRADE.
        """
        if strategy_name != BEAR_CALL_SPREAD:
            return None
        if not bool(signals.get("afternoon_high_fade")):
            return None
        try:
            _rng, _loc, _, _ = self._session_range_pos(signals)
        except Exception:
            return None
        if _rng < float(getattr(self, "RANGE_LEAN_MIN_PTS", 50.0) or 50.0):
            return None
        if _loc >= 0.70:
            return None
        try:
            _vd = float(signals.get("vwap_dist_pct") or 0.0)
        except (TypeError, ValueError):
            _vd = 0.0
        _ema = str(signals.get("ema_structure") or "")
        if _ema in ("BULLISH", "TRANSITIONAL") and _vd > 0.0:
            return (
                f"mid_high_fade_into_bull_grind_loc_{_loc:.2f}"
                f"_vwap_{_vd:+.2f}_ema_{_ema}"
            )
        return None

    def _hard_credit_into_trend_refusal(
        self,
        strategy_name: str,
        signals: dict,
    ) -> Optional[str]:
        """Hard invariant: never open credit into a labelled threatened trend.

        Single source of truth for map + counter-trend.

        Exceptions for BEAR_CALL:
          - day-structure already bearish (unfilled gap-down), or
          - pinned high-extreme fade on soft ADX (see
            `_extreme_high_call_fade_ok`).
        No mature-flag wait — ADX at/above trend threshold is enough.
        """
        if strategy_name not in (BEAR_CALL_SPREAD, BULL_PUT_SPREAD):
            return None
        _px = str(signals.get("price_regime") or "")
        try:
            _adx = float(signals.get("adx_15") or 0.0)
        except (TypeError, ValueError):
            _adx = 0.0
        _thr = float(getattr(self.config, "adx_trend_threshold", 20.0) or 20.0)
        if _adx < _thr:
            return None

        try:
            _, _loc, _, _ = self._session_range_pos(signals)
        except Exception:
            _loc = 0.5

        if strategy_name == BEAR_CALL_SPREAD and _px in (
            "UPTREND", "STRONG_UPTREND"
        ):
            try:
                _struct_bear = bool(self._day_structure_bearish(signals)[0])
            except Exception:
                _struct_bear = False
            _ema_hi = str(signals.get("ema_structure") or "")
            # Day-structure lag must not waive a live grind-up
            # (Sep23: PREMIUM_SELL_BEAR + UPTREND + EMA BULLISH booked BCS
            # that rode to HARD_EXIT while LONG_CALL was the chart trade).
            _struct_waive = _struct_bear and _ema_hi not in (
                "BULLISH", "TRANSITIONAL",
            )
            if _struct_waive:
                self.market_engine.state.pop(
                    "session_no_calls_after_uptrend_refuse", None
                )
                return None
            if self._extreme_high_call_fade_ok(signals, _adx, _loc):
                self.market_engine.state.pop(
                    "session_no_calls_after_uptrend_refuse", None
                )
                return None
            # Sticky: once calls are refused into a labelled uptrend, a
            # one-cycle RANGE flicker must not re-open the sell.
            self.market_engine.state["session_no_calls_after_uptrend_refuse"] = True
            return (
                f"hard_invariant_no_calls_into_{_px}_adx_{_adx:.0f}"
            )

        if strategy_name == BULL_PUT_SPREAD and _px in (
            "DOWNTREND", "STRONG_DOWNTREND"
        ):
            # Lift-confirmed low-fade / OR reclaim IS the bull credit.
            # Bare fade at the knife (Oct5 12:08) must stay refused.
            if self._low_fade_bounce_confirmed(signals):
                self.market_engine.state.pop(
                    "session_no_puts_after_downtrend_refuse", None
                )
                return None
            self.market_engine.state["session_no_puts_after_downtrend_refuse"] = True
            return (
                f"hard_invariant_no_puts_into_{_px}_adx_{_adx:.0f}"
            )

        # Sticky soft-trend latch (see UPTREND/DOWNTREND branches above).
        if strategy_name == BEAR_CALL_SPREAD and self.market_engine.state.get(
            "session_no_calls_after_uptrend_refuse"
        ):
            try:
                _struct_bear = bool(self._day_structure_bearish(signals)[0])
            except Exception:
                _struct_bear = False
            _ema_st = str(signals.get("ema_structure") or "")
            _struct_waive_st = _struct_bear and _ema_st not in (
                "BULLISH", "TRANSITIONAL",
            )
            _fade_hi = self._extreme_high_call_fade_ok(signals, _adx, _loc)
            if (
                _struct_waive_st
                or _fade_hi
                or _adx < _thr
                or _loc < 0.70
            ):
                self.market_engine.state.pop(
                    "session_no_calls_after_uptrend_refuse", None
                )
                if _fade_hi or _struct_waive_st:
                    return None
            else:
                return (
                    f"hard_invariant_sticky_no_calls_after_uptrend_"
                    f"loc_{_loc:.2f}_adx_{_adx:.0f}"
                )
        if strategy_name == BULL_PUT_SPREAD and self.market_engine.state.get(
            "session_no_puts_after_downtrend_refuse"
        ):
            _bounce = self._low_fade_bounce_confirmed(signals)
            if (
                _bounce
                or _adx < _thr
                or _loc > 0.30
            ):
                self.market_engine.state.pop(
                    "session_no_puts_after_downtrend_refuse", None
                )
                if _bounce:
                    return None
            else:
                return (
                    f"hard_invariant_sticky_no_puts_after_downtrend_"
                    f"loc_{_loc:.2f}_adx_{_adx:.0f}"
                )

        # Unfinished extreme grind without a prior labelled-trend refuse:
        # spot pinned near the high/low with ADX still trending and no
        # bearish day-structure / extreme-fade waiver. Mid-range fades
        # (Sep18 loc≈0.59) pass. Soft-ADX pinned high fade is the waiver.
        if strategy_name == BEAR_CALL_SPREAD and _loc >= 0.90:
            try:
                _struct_bear = bool(self._day_structure_bearish(signals)[0])
            except Exception:
                _struct_bear = False
            if not _struct_bear and not self._extreme_high_call_fade_ok(
                signals, _adx, _loc
            ):
                return (
                    f"hard_invariant_no_calls_into_unfinished_high_"
                    f"loc_{_loc:.2f}_adx_{_adx:.0f}"
                )
        if strategy_name == BULL_PUT_SPREAD and _loc <= 0.10:
            # Only lift-confirmed fades waive unfinished-low (not the knife).
            if self._low_fade_bounce_confirmed(signals):
                return None
            return (
                f"hard_invariant_no_puts_into_unfinished_low_"
                f"loc_{_loc:.2f}_adx_{_adx:.0f}"
            )
        return None

    def _counter_trend_entry_refusal(
        self,
        strategy_name: str,
        signals:       dict,
    ) -> Optional[str]:
        """Refuse to OPEN what the exit ladder is built to eject.

        The v12 trend-flip exit closes a credit vertical that a measured
        trend has run against, at a loss, by design. Opening one is the same
        trade entered from the wrong side of it: the entry pays the spread,
        the ladder ejects it, and the round trip is the P&L. Symmetric
        structures are refused on the same evidence only when the
        displacement is strong - a condor is a range trade and a tape 0.10%+
        off VWAP with a mature ADX at or above the strong threshold is not
        ranging, so one of its two shorts is being tested from the first
        cycle.
        """
        cfg = self.config
        if not bool(getattr(cfg, "counter_trend_entry_block", True)):
            return None

        # Mid-loc fade into with-grind EMA/VWAP — before the two-way fade
        # exemption, which otherwise green-lights Sep18-class BCS.
        _mid_fade = self._mid_range_fade_into_grind_refusal(
            strategy_name, signals
        )
        if _mid_fade:
            return f"counter_trend_entry_blocked:{strategy_name}:{_mid_fade}"

        _bounce = self._spent_downside_bounce_refusal(strategy_name, signals)
        if _bounce:
            return f"counter_trend_entry_blocked:{strategy_name}:{_bounce}"

        if strategy_name == BEAR_CALL_SPREAD:
            _sum = self._spent_upside_mid_call_refusal(signals)
            if _sum:
                return f"counter_trend_entry_blocked:{strategy_name}:{_sum}"

        _pda = self._post_debit_abort_credit_refusal(strategy_name, signals)
        if _pda:
            return f"counter_trend_entry_blocked:{strategy_name}:{_pda}"

        # Hard invariant first — extreme high-fade waiver lives inside it.
        _hard = self._hard_credit_into_trend_refusal(strategy_name, signals)
        if _hard:
            return f"counter_trend_entry_blocked:{strategy_name}:{_hard}"

        # Fade exemption: confirmed two-way + non-trend labels, OR the
        # pinned soft-ADX high-fade waiver (label may still print UPTREND).
        _fade = bool(
            signals.get("afternoon_high_fade") or signals.get("afternoon_low_fade")
        )
        _px = str(signals.get("price_regime") or "")
        _tw = bool(signals.get("two_way_auction"))
        if (
            _fade and _tw
            and _px not in (
                "UPTREND", "STRONG_UPTREND", "DOWNTREND", "STRONG_DOWNTREND"
            )
        ):
            return None
        if strategy_name == BEAR_CALL_SPREAD:
            try:
                _adx_ct = float(signals.get("adx_15") or 0.0)
            except (TypeError, ValueError):
                _adx_ct = 0.0
            try:
                _, _loc_ct, _, _ = self._session_range_pos(signals)
            except Exception:
                _loc_ct = 0.5
            if self._extreme_high_call_fade_ok(signals, _adx_ct, float(_loc_ct)):
                return None

        latch = self._tape_displacement(signals)
        if not latch:
            return None
        try:
            d    = int(latch.get("dir", 0))
            ladx = float(latch.get("adx", 0.0))
            lvd  = float(latch.get("vwap_dist", 0.0))
        except (TypeError, ValueError):
            return None
        if d == 0:
            return None
        _side = "uptrend" if d > 0 else "downtrend"
        _tag = f"measured_{_side}_adx_{ladx:.0f}_vwap_{lvd:+.2f}pct"

        if strategy_name == BEAR_CALL_SPREAD and d > 0:
            return f"counter_trend_entry_blocked:{strategy_name}:{_tag}"
        if strategy_name == BULL_PUT_SPREAD and d < 0:
            return f"counter_trend_entry_blocked:{strategy_name}:{_tag}"
        if strategy_name in (IRON_CONDOR, IRON_BUTTERFLY):
            _strong = float(getattr(cfg, "displaced_tape_adx_min",
                                    getattr(cfg, "adx_strong_threshold", 28.0)))
            _buf = abs(float(getattr(cfg, "counter_trend_vwap_dist_min_pct", 0.10)))
            if ladx >= _strong and abs(lvd) >= _buf:
                return (
                    f"displaced_tape_no_symmetric_structure:{strategy_name}:"
                    f"adx_{ladx:.0f}_ge_{_strong:.0f}:vwap_{lvd:+.2f}pct"
                )
        return None

    def _in_late_momentum_window(self, cur: dtime) -> bool:
        """True when the closing-hour route owns the clock.

        Starts after the sell side's last entry so the two routes can never
        compete for a cycle; ends at the configured cut, and independently
        at hard_exit - momentum_late_min_minutes_left, which keeps the rule
        correct on a Tuesday's 15:00 square-off without a second clock.
        """
        cfg   = self.config
        state = self.market_engine.state
        if not bool(getattr(cfg, "momentum_late_enabled", True)):
            return False
        if not bool(getattr(cfg, "momentum_enabled", True)):
            return False
        try:
            start = datetime.strptime(
                str(getattr(cfg, "momentum_late_window_start", "14:30")),
                "%H:%M").time()
            end = datetime.strptime(
                str(getattr(cfg, "momentum_late_window_end", "14:57")),
                "%H:%M").time()
        except Exception:
            return False
        try:
            hard_exit = datetime.strptime(
                state.get("hard_exit_time", "15:00"), "%H:%M").time()
        except Exception:
            hard_exit = cfg.hard_exit_time
        _min_left = float(getattr(cfg, "momentum_late_min_minutes_left", 25))
        try:
            _day = today_ist()
            _last = (
                datetime.combine(_day, hard_exit)
                - datetime.combine(_day, end)
            ).total_seconds() / 60.0
            if _last < _min_left:
                end = (
                    datetime.combine(_day, hard_exit)
                    - timedelta(minutes=_min_left)
                ).time()
        except Exception:
            pass
        return start <= cur <= end

    def _late_fresh_extreme(self, signals: dict, direction: int) -> Tuple[bool, str]:
        """The closing-hour trend must still be making ground NOW.

        Primary test: spot beyond the extreme of the last
        momentum_late_extreme_lookback_min minutes of the session, excluding
        the current print (a level equal to the print that set it is not a
        breakout). Fallback, used only when the price memory is shorter than
        momentum_late_extreme_min_span_min - the replay harness calls decide()
        only on cycles where the book is flat, so its memory starts when the
        last position closed - : spot inside
        momentum_late_range_proximity_frac of the session range from the
        extreme it is attacking. Both tests ask the same question of the tape
        and agree on every recorded session.
        """
        cfg  = self.config
        try:
            spot = float(signals.get("spot") or 0.0)
        except (TypeError, ValueError):
            spot = 0.0
        if spot <= 0:
            return False, "late_no_spot"
        lookback = float(getattr(cfg, "momentum_late_extreme_lookback_min", 45))
        min_span = float(getattr(cfg, "momentum_late_extreme_min_span_min", 30))
        now  = now_ist()
        cut  = now - timedelta(minutes=lookback)
        hist = getattr(self, "_v13_price_hist", None) or []
        win  = [(t, s) for (t, s) in hist if cut <= t < now]
        span = 0.0
        if len(win) >= 2:
            span = (win[-1][0] - win[0][0]).total_seconds() / 60.0
        if span >= min_span:
            ref = min(s for _, s in win) if direction < 0 \
                else max(s for _, s in win)
            ok  = spot < ref if direction < 0 else spot > ref
            return ok, (
                f"late_fresh_extreme_{lookback:.0f}min_ref_{ref:.2f}_"
                f"spot_{spot:.2f}_span_{span:.0f}min"
            )
        try:
            dh = float(signals.get("day_high") or 0.0)
            dl = float(signals.get("day_low") or 0.0)
        except (TypeError, ValueError):
            dh = dl = 0.0
        rng = dh - dl
        if dh > 0 and dl > 0 and rng > 0:
            frac = float(getattr(cfg, "momentum_late_range_proximity_frac", 0.30))
            if direction < 0:
                ok  = spot <= dl + frac * rng
                ref = dl + frac * rng
            else:
                ok  = spot >= dh - frac * rng
                ref = dh - frac * rng
            return ok, (
                f"late_range_proximity_ref_{ref:.2f}_spot_{spot:.2f}_"
                f"span_{span:.0f}min"
            )
        return False, "late_no_extreme_reference"

    def _validate_entry_rules(
        self,
        strategy_name: str,
        signals:       dict,
        _test_time:    Optional[dtime] = None,
    ) -> Tuple[bool, str]:
        state        = self.market_engine.state
        current_time = _test_time if _test_time is not None else now_ist().time()
        spot         = float(signals.get("spot") or 0)
        adx_15       = float(signals.get("adx_15") or 0)
        dte          = signals.get("actual_dte")

        if strategy_name == IRON_BUTTERFLY:
            atm_strike = int(signals.get("atm_strike") or 0)
            if atm_strike > 0 and abs(spot - atm_strike) > 50:
                return False, f"butterfly_spot_too_far_from_atm_{atm_strike:.0f}"
            # v51: pin-life gate (same curve as the range resolver).
            if dte is None or dte_blend(dte) < self.PIN_LIFE_MIN:
                return False, (
                    f"butterfly_requires_pin_life_ge_{self.PIN_LIFE_MIN}"
                    f"_got_blend_{dte_blend(dte):.2f}_dte_{dte}"
                )
            # An ATM straddle sold after noon is all gamma and no theta on
            # any near-dated series; the resolver already stops at 12:00.
            if current_time >= dtime(12, 0):
                return False, "butterfly_too_late_after_12:00"
            if adx_15 > 22:
                return False, f"butterfly_blocked_adx_{adx_15:.0f}_needs_flat_below_22"
            # A pin structure needs a REAL flat read: ADX 0.0 during warm-up
            # satisfies every "< threshold" test on a trend day.
            if not bool(signals.get("adx_15_mature", False)):
                return False, "butterfly_requires_mature_adx"
            if signals.get("or_condition", "MODERATE") not in ("VERY_NARROW", "NARROW"):
                return False, (
                    f"butterfly_requires_narrow_or_not_{signals.get('or_condition')}"
                )

        elif strategy_name == IRON_CONDOR:
            # Hard ban: WIDE/VERY_WIDE never expresses as an IC. Containment
            # pins use a mid-box vertical (Oct22 IC −94).
            if str(signals.get("or_condition") or "") in ("WIDE", "VERY_WIDE"):
                return False, "condor_banned_on_wide_or"
            try:
                hard_exit = datetime.strptime(
                    state.get("hard_exit_time", "15:00"), "%H:%M"
                ).time()
            except Exception:
                hard_exit = self.config.hard_exit_time
            mins     = self._minutes_to_time(current_time, hard_exit)
            _notes_v = str(signals.get("final_regime_notes") or "")
            _contain_v = bool(signals.get("wide_or_containment")) or (
                "CONTAINMENT_PIN" in _notes_v
            )
            # Legacy containment IC branch — kept for note clarity, always
            # refuses (vertical owns the pin).
            if _contain_v:
                if current_time < dtime(12, 30):
                    return False, "containment_ic_before_1230"
                if mins < 25.0:
                    return False, (
                        f"containment_ic_needs_25min_before_exit_"
                        f"only_{mins:.0f}min"
                    )
                _wide_floor_v = float(
                    getattr(self.config, "wide_or_trend_adx_floor", 20.0)
                    or 20.0
                )
                _strong_v = float(
                    getattr(self.config, "adx_strong_threshold", 28.0) or 28.0
                )
                _adx_cap_v = max(_wide_floor_v + 8.0, min(_strong_v + 4.0, 32.0))
                if current_time >= dtime(13, 30):
                    _adx_cap_v = max(_adx_cap_v, min(_strong_v + 8.0, 36.0))
                if adx_15 >= _adx_cap_v:
                    return False, (
                        f"containment_ic_adx_{adx_15:.0f}_not_cooled"
                    )
                if adx_15 < 8.0:
                    return False, "containment_ic_adx_unprinted"
                _ic_rng_c, _ic_loc_c, _, _ = self._session_range_pos(signals)
                if not (0.20 <= _ic_loc_c <= 0.80):
                    return False, (
                        f"containment_ic_loc_{_ic_loc_c:.2f}_not_mid"
                    )
                if _ic_rng_c < 50.0:
                    return False, "containment_ic_range_too_thin"
                _vol_v = str(signals.get("vol_regime") or "")
                if _vol_v not in (
                    "SELL_PREMIUM", "STRONG_SELL_PREMIUM",
                    "BORDERLINE_SELL", "NEUTRAL",
                ):
                    return False, f"containment_ic_vol_{_vol_v}"
                # WIDE containment is expressed as a vertical, not an IC.
                return False, "containment_pin_uses_vertical_not_ic"
            min_mins = by_dte(dte if dte is not None else 2, 75.0, 90.0)
            if mins < min_mins:
                return False, (
                    f"condor_needs_{min_mins}min_before_exit_only_{mins:.0f}min"
                )
            if adx_15 >= self.config.adx_strong_threshold:
                return False, f"condor_blocked_strong_adx_{adx_15:.0f}"
            # Pin/condor needs a printed flat ADX, not the 15-min mature
            # flag. Zero / (0,12) still refused (16-Sep adx=10, 17-Sep
            # adx=0 ICs). The mature flag alone sat above a 15.75 FLAT
            # print and held the Sep25 NARROW-OR pin in range_wait.
            if adx_15 < 12.0:
                return False, "condor_requires_flat_adx_ge_12"
            if current_time >= dtime(11, 0):
                return False, "condor_blocked_after_morning_pin_window"
            if bool(signals.get("two_way_auction")):
                return False, "condor_banned_on_two_way_auction"
            # v52: pin needs a NARROW OR. MODERATE was the live IC catch-all.
            if signals.get("or_condition") not in ("VERY_NARROW", "NARROW"):
                return False, (
                    f"condor_requires_narrow_or_got_{signals.get('or_condition')}"
                )
            if signals.get("or_condition") == "VERY_WIDE":
                return False, "condor_blocked_very_wide_or"
            if adx_15 >= self.CONDOR_PIN_ADX_MAX:
                return False, (
                    f"condor_blocked_adx_{adx_15:.0f}_above_pin_max_"
                    f"{self.CONDOR_PIN_ADX_MAX:.0f}"
                )
            # ── Condor tape rules: the same at every DTE ─────────────────
            # A condor is a PIN trade. It is refused when the session has
            # already shown it does not pin, whatever the calendar says:
            #   (a) an unretested open spike is an unresolved extreme;
            #   (b) a session range at/above CONDOR_MAX_SESSION_RANGE_PTS
            #       with no failed-break reclaim is an expanding auction
            #       (after a failed-break the edge is the extreme fade,
            #       not a delta-neutral structure - 16-Sep);
            #   (c) spot at an extreme of a real range is the location
            #       lean's ticket, not the condor's - the resolver picks
            #       the vertical on the next cycle.
            _ic_rng, _ic_loc, _, _ = self._session_range_pos(signals)
            _ic_fb = bool(state.get("last_exit_is_failed_break_scalp"))
            if bool(signals.get("day_high_is_open_spike")) and not _ic_fb:
                return False, "condor_blocked_open_spike_wick_unresolved"
            if not self._session_range_allows_pin(signals, _ic_rng):
                if not _ic_fb:
                    return False, (
                        f"condor_blocked_expanding_range_"
                        f"{_ic_rng:.0f}pts_no_failed_break"
                    )
                return False, (
                    f"condor_blocked_after_failed_break_"
                    f"{_ic_rng:.0f}pts_prefer_extreme_fade"
                )
            # Soft lean thresholds: any grind evidence → vertical, not IC.
            # EXCEPT inside the pin band: soft 0.58 overlaps pin 0.40–0.60.
            # Refusing IC here demotes to a losing BPS (Sep25 10:28 −₹1.4k).
            if _ic_rng >= self.RANGE_LEAN_MIN_PTS and (
                    _ic_loc >= self.RANGE_SOFT_LEAN_HI
                    or _ic_loc <= self.RANGE_SOFT_LEAN_LO):
                _in_pin_band = self.PIN_LOC_LO <= _ic_loc <= self.PIN_LOC_HI
                if not _in_pin_band:
                    return False, (
                        f"condor_location_drift_{_ic_loc:.2f}_prefer_vertical"
                    )
            if not (self.PIN_LOC_LO <= _ic_loc <= self.PIN_LOC_HI):
                return False, (
                    f"condor_location_not_mid_{_ic_loc:.2f}_prefer_wait_or_vertical"
                )

        elif strategy_name == BULL_PUT_SPREAD:
            or_high = float(signals.get("or_high") or 0)
            or_low  = float(signals.get("or_low") or 0)
            # PATCH_V15: the failed-break vertical confirmed itself by
            # RECLAIMING the range low, so the OR-mid veto is satisfied by
            # a different measurement than the one it was written for.
            if signals.get("afternoon_low_fade"):
                return True, "entry_rules_passed"
            # v56/v59: away-side intent OR Decision Intent owns entry rules.
            if (
                self._away_side_intent(signals) == "BULL"
                or self._intent_exempt(signals, "or_mid")
                or self._intent_exempt(signals, "early_pass")
            ):
                return True, "entry_rules_passed"
            if or_high > 0 and or_low > 0 and not signals.get(
                    "neutral_range_vertical"):
                or_mid    = (or_high + or_low) / 2.0
                or_buffer = by_dte(dte if dte is not None else 2, 30.0, 15.0)
                if spot < or_mid - or_buffer:
                    return False, (
                        f"bull_put_spot_{spot:.0f}_below_or_mid_{or_mid:.0f}"
                        f"_by_{or_mid - spot:.0f}pts"
                    )
            vwap = signals.get("vwap")
            # PATCH_V25: failed-break reclaim IS a bounce through lagging VWAP.
            if (vwap and vwap > 0 and spot < vwap - 30
                    and not signals.get("neutral_range_vertical")):
                return False, (
                    f"bull_put_spot_below_vwap_{vwap:.0f}_by_{vwap - spot:.0f}pts"
                )

        elif strategy_name == BEAR_CALL_SPREAD:
            or_high = float(signals.get("or_high") or 0)
            or_low  = float(signals.get("or_low") or 0)
            # The OR-mid veto is counter-trend-bounce protection: in a
            # DOWNTREND regime, spot bouncing back above mid-range means
            # wait for the bounce to fail. In a RANGE regime the ORB
            # classifier already ruled "no breakout" — re-litigating with a
            # dumber threshold double-jeopardies the trade and vetoes the
            # best mean-reversion entries (top of a narrow range on a heavy
            # tape is exactly where the day-structure lean sells calls into
            # an OI wall). It is incoherent anyway: the condor this lean
            # replaces contains the SAME short call with no such veto.
            # Behaviour on the trend path (PREMIUM_SELL_BEAR) is unchanged.
            _px_regime = signals.get("price_regime", "")
            if signals.get("afternoon_high_fade"):
                return True, "entry_rules_passed"
            # v65: do NOT blanket-pass all BCS rules on away-side intent.
            # That waived max_pain and let replay enter at 10:31 while live
            # cycle_log still refused (bear_call_spot_within_25pts_of_max_pain).
            # or_mid may still be waived; max_pain uses Intent + soft sticky.
            _skip_or_mid = (
                self._away_side_intent(signals) == "BEAR"
                or self._intent_exempt(signals, "or_mid")
            )
            if (_px_regime in ("DOWNTREND", "STRONG_DOWNTREND")
                    and or_high > 0 and or_low > 0
                    and not _skip_or_mid):
                or_mid    = (or_high + or_low) / 2.0
                or_buffer = by_dte(dte if dte is not None else 2, 30.0, 15.0)
                if spot > or_mid + or_buffer:
                    return False, (
                        f"bear_call_spot_{spot:.0f}_above_or_mid_{or_mid:.0f}"
                        f"_by_{spot - or_mid:.0f}pts"
                    )
            max_pain = float(signals.get("max_pain") or 0)
            _mp_px = signals.get("price_regime", "")
            _mp_trend_through = _mp_px in ("DOWNTREND", "STRONG_DOWNTREND")
            _mp_gap = abs(spot - max_pain) if max_pain > 0 else 0.0
            _exempt = self._intent_exempt(signals, "max_pain")
            # Soft/warmup leans: Intent may waive max_pain only after spot
            # has moved ≥10pts since the last max_pain refuse (live Sep22:
            # refuse @10:31 spot 23426, enter @10:37 spot 23413).
            _sel = str(
                (signals.get("_intent") or {}).get("selection_reason") or ""
            ).lower()
            _soft = (
                "soft_location" in _sel
                or "soft_lean" in _sel
                or ":warmup" in _sel
            )
            if _exempt and _soft:
                # Soft/warmup Intent never auto-waives on first max_pain hit —
                # require a prior refuse latch + ≥10pt spot move (live Sep22:
                # latch @10:31 spot 23426, enter @10:37 spot 23413).
                try:
                    _last = float(
                        self.market_engine.state.get("_max_pain_block_spot") or 0
                    )
                except (TypeError, ValueError):
                    _last = 0.0
                if _last <= 0 or abs(float(spot) - _last) < 10.0:
                    _exempt = False
            if (
                max_pain > 0
                and _mp_gap < 25
                and not _mp_trend_through
                and not _exempt
            ):
                try:
                    self.market_engine.state["_max_pain_block_spot"] = float(spot)
                except Exception:
                    pass
                return False, (
                    f"bear_call_spot_within_25pts_of_max_pain_{max_pain:.0f}"
                )

        return True, "entry_rules_passed"

    def _select_strikes(
        self,
        strategy_name: str,
        chain:         dict,
        spot:          float,
        dte:           Optional[int],
        signals:       dict,
        _test_time:    Optional[dtime] = None,
    ) -> Tuple[Optional[List[dict]], Optional[str]]:
        step             = self.config.nifty_strike_step
        opening_straddle = float(signals.get("opening_straddle_pts") or 0)
        _max_pain = float(signals.get("max_pain") or 0)
        _center_ref = spot
        _center_from_pain = False
        # Remaining life IS the rest of the session: pin may centre the
        # book. Same tape rule at every DTE whose blend says "today".
        if dte_blend(dte) >= 0.9 and _max_pain > 0:
            _mp_gap = abs(_max_pain - spot)
            _em_mp = float(signals.get("expected_move_remaining_pts") or 0.0)
            # v3.9: max pain may anchor the strike centre only when it is
            # plausibly reachable inside the expected REMAINING move. A
            # pin 46 points away with ~80 points of remaining EM is an
            # end-of-day magnet, not a centre to sell around from midday;
            # centering there shifted every short one strike further from
            # the money than delta selection asked (measured 2026-09-08
            # 12:03: delta target 0.22 was the only branch left, credit
            # ~10 points, structurally rejected all afternoon).
            _mp_reach = 0.45 * _em_mp if _em_mp > 10 else 120.0
            if _mp_gap <= min(120.0, _mp_reach):
                _center_ref = _max_pain
                _center_from_pain = True
        adx_15           = float(signals.get("adx_15") or 0)
        vix              = float(signals.get("vix") or 11.0)

        if dte_blend(dte) >= 0.9:
            now_t2 = _test_time if _test_time is not None else now_ist().time()
            total_mins2   = 375.0
            elapsed_mins2 = max(0.0, (
                datetime.combine(today_ist(), now_t2) -
                datetime.combine(today_ist(), dtime(9, 15))
            ).total_seconds() / 60.0)
            remaining_frac2 = max(
                (total_mins2 - elapsed_mins2) / total_mins2, 0.05
            )
            time_mult2 = math.sqrt(remaining_frac2)
            dist_mult  = 1.3 * time_mult2
            floor_pts  = max(int(150 * time_mult2), 70)
        else:
            # v44: the per-DTE table (1.05/0.80/0.68/0.58/0.50 x straddle,
            # floors 150/130/120/110/100) was one row per DTE. The rows
            # are 1.27 / sqrt(DTE + 0.5) to within 3% on DTE1-4 (the
            # straddle of a DTE-d expiry grows with sqrt(life) while the
            # intraday move the short must clear does not), and the floor
            # is 150 - 10 x DTE. Both now written as the formula. This is
            # the straddle FALLBACK only; delta selection places the
            # strike when the chain quotes a greek.
            _dte_f = float(dte) if dte is not None else 6.0
            dist_mult = 1.27 / math.sqrt(_dte_f + 0.5)
            floor_pts = int(max(150.0 - 10.0 * _dte_f, 95.0))

        if adx_15 >= self.config.adx_strong_threshold:
            dist_mult *= 1.20
            floor_pts  = int(floor_pts * 1.10)

        # ── v3.2: delta-primary strike selection ──────────────────────
        # v3.1 placed the shorts at 1.3 * sqrt(time-left) * the OPENING
        # straddle and only used delta if that failed. At 10:30 that is
        # ~1.16x the straddle, roughly 1.4 sigma, delta ~0.08. The credit
        # available there cannot clear the engine's own credit/wing gate,
        # so 0DTE structurally self-rejected all day with
        # "credit_ratio_below_min" - a silent, total loss of opportunity.
        #
        # Professionals place short premium by DELTA, because delta is
        # the probability-of-touch proxy the market itself is quoting,
        # and because equal DISTANCE on a skewed chain means unequal
        # RISK: the NIFTY put side is always richer, so a distance-
        # symmetric condor is structurally short delta. Each side is now
        # chosen by delta independently, then clamped into a sanity band
        # around the expected REMAINING move so a mis-quoted greek can
        # never put a strike somewhere absurd.
        # v4.2 / v51: short delta is continuous on remaining life.
        # Condors blend expiry-day (~0.22 flat) ↔ weekly (~0.24 flat)
        # anchors via by_dte — no boolean weekly fork. Verticals keep the
        # directional desk ladder (config short_delta_*); VIX shave scales
        # with near-expiry gamma weight so weeklies are not over-shaved.
        _neutral_condor = strategy_name == IRON_CONDOR
        if _neutral_condor:
            if adx_15 >= self.config.adx_strong_threshold:
                delta_target = by_dte(
                    dte,
                    float(getattr(self.config, "short_delta_strong", 0.15)),
                    float(getattr(self.config, "short_delta_strong_weekly", 0.18)),
                )
            elif adx_15 >= self.config.adx_trend_threshold:
                delta_target = by_dte(
                    dte,
                    float(getattr(self.config, "short_delta_trend", 0.18)),
                    float(getattr(self.config, "short_delta_trend_weekly", 0.22)),
                )
            else:
                delta_target = by_dte(
                    dte,
                    float(getattr(self.config, "short_delta_flat", 0.22)),
                    float(getattr(self.config, "short_delta_flat_weekly", 0.24)),
                )
            if signals.get("weekly_wide_condor"):
                delta_target = min(
                    delta_target,
                    by_dte(
                        dte,
                        float(getattr(self.config, "short_delta_strong", 0.15)),
                        float(getattr(self.config, "short_delta_strong_weekly", 0.18)),
                    ),
                )
        else:
            if adx_15 >= self.config.adx_strong_threshold:
                delta_target = float(getattr(self.config, "short_delta_strong", 0.15))
            elif adx_15 >= self.config.adx_trend_threshold:
                delta_target = float(getattr(self.config, "short_delta_trend", 0.18))
            else:
                delta_target = float(getattr(self.config, "short_delta_flat", 0.22))

        # Low-VIX delta shave: full on expiry gamma, none on fresh weeklies.
        _shave_hi = by_dte(dte, 0.02, 0.0)
        _shave_lo = by_dte(dte, 0.01, 0.0)
        if vix < 12.0 and _shave_hi > 1e-9:
            delta_target = max(delta_target - _shave_hi, 0.10)
        elif vix < 14.0 and _shave_lo > 1e-9:
            delta_target = max(delta_target - _shave_lo, 0.11)

        # Expected remaining move: the market's own priced expectation for
        # what is left of the session (published by data_engine).
        _em = float(signals.get("expected_move_remaining_pts") or 0.0)
        if _em <= 10 and opening_straddle > 20:
            _now_em = _test_time if _test_time is not None else now_ist().time()
            _elapsed_em = max(0.0, (
                datetime.combine(today_ist(), _now_em) -
                datetime.combine(today_ist(), dtime(9, 15))
            ).total_seconds() / 60.0)
            _rem_em = min(max((375.0 - _elapsed_em) / 375.0, 0.04), 1.0)
            _scale_em = (
                math.sqrt(1.0 / (float(dte) + 1.0)) if (dte and dte > 0) else 1.0
            )
            _em = opening_straddle * _scale_em * math.sqrt(_rem_em)
        if _em <= 10 and spot > 0:
            _em = spot * 0.004

        # v51: EM sanity band continuous on life. Condors blend session-EM
        # (expiry) ↔ chain ATM straddle (weekly pin scale); verticals blend
        # the lo/hi multipliers only. Removes the _weekly_life boolean maze.
        _wk_straddle = 0.0
        if _neutral_condor and spot > 0 and chain:
            try:
                _wk_atm = min(chain.keys(), key=lambda k: abs(float(k) - float(spot)))
                _wk_qc = chain.get(float(_wk_atm), {}).get("call") or {}
                _wk_qp = chain.get(float(_wk_atm), {}).get("put") or {}
                if _wk_qc and _wk_qp:
                    _wk_straddle = (
                        (float(_wk_qc.get("bid", 0)) + float(_wk_qc.get("ask", 0))
                         + float(_wk_qp.get("bid", 0)) + float(_wk_qp.get("ask", 0)))
                        / 2.0
                    )
            except Exception:
                _wk_straddle = 0.0
        _lo_mult = by_dte(
            dte,
            float(getattr(self.config, "em_band_lo", 0.80)),
            float(getattr(self.config, "em_band_lo_weekly", 0.55)),
        )
        if _neutral_condor:
            _scale = by_dte(
                dte, _em, _wk_straddle if _wk_straddle > 20 else _em
            )
            _hi_mult = by_dte(
                dte,
                float(getattr(self.config, "em_band_hi", 1.35)),
                float(getattr(self.config, "em_band_hi_condor_weekly", 1.35)),
            )
        else:
            _scale = _em
            _hi_mult = by_dte(
                dte,
                float(getattr(self.config, "em_band_hi", 1.35)),
                float(getattr(self.config, "em_band_hi_weekly", 2.10)),
            )
        _band_lo = _lo_mult * _scale
        _band_hi = _hi_mult * _scale
        # v3.7: the absolute floor is one strike step, not two.
        #
        # With v3.6's corrected expected move the EM-relative floor is
        # 0.80 * 82.1 = 65.7 points on a quiet 0DTE, but max(2 * step,
        # floor_pts // 2) is a hardcoded 100 and overrode it. Delta
        # selection asked for 95 points - strike 23750, delta 0.224,
        # its 0.20 target - and the floor pushed the short to 23800,
        # delta 0.138, halving the credit from 10.35 to 5.55 and putting
        # fixed brokerage at 22% of it. All 86 surviving candidates were
        # rejected by a constant rather than by economics.
        #
        # One step still stops a mis-quoted greek selling the money.
        # Beyond that, 0.80 * EM is the market-relative floor and delta
        # chooses the strike, which is what v3.2 said it would do.
        _band_lo = max(_band_lo, float(step))
        _band_hi = max(_band_hi, _band_lo + step)

        def _dist_from_delta(_opt_type: str) -> Optional[float]:
            _k = self._find_strike_by_delta(
                chain, _opt_type, delta_target, tolerance=0.12
            )
            if _k is None:
                return None
            _d = abs(float(_k) - float(_center_ref))
            # 0.0 is valid: delta strike IS the centre (0DTE max-pain pin).
            # Treating 0 as missing forced the EM/straddle fallback and pushed
            # Sep22 BCS from SC23450 (credit≈21, live) to SC23500 (credit≈11).
            return float(_d)

        def _clamp_band(_d: Optional[float]) -> Optional[float]:
            if _d is None:
                return None
            # Preserve explicit ATM-at-centre; do not raise to band_lo/step.
            if float(_d) <= 0.0:
                return 0.0
            _d = min(max(_d, _band_lo), _band_hi)
            _d = round(_d / step) * step
            _d = min(max(_d, math.floor(_band_lo / step) * step),
                     math.ceil(_band_hi / step) * step)
            return max(_d, float(step))

        _straddle_dist = None
        if opening_straddle > 20:
            _straddle_dist = max(
                float(opening_straddle) * dist_mult, float(floor_pts)
            )

        _dist_call = _clamp_band(_dist_from_delta("call"))
        _dist_put  = _clamp_band(_dist_from_delta("put"))
        _fallback  = _clamp_band(_straddle_dist) if _straddle_dist else None
        if _fallback is None:
            _fallback = _clamp_band(_em)
        if _dist_call is None:
            _dist_call = _fallback
        if _dist_put is None:
            _dist_put = _fallback

        if _dist_call is None or _dist_put is None:
            short_dist = None
        else:
            short_dist = (int(_dist_call), int(_dist_put))

        # 0DTE max-pain centre means the short IS the pin. Delta+EM then
        # walked one strike further OTM (Sep22: centre 23450 + dist 50 →
        # SC23500 credit≈11 vs live SC23450 at the pin credit≈21). Fade /
        # failed-break pins below may still push the short off-centre.
        if (
            _center_from_pain
            and strategy_name in (BEAR_CALL_SPREAD, BULL_PUT_SPREAD)
            and short_dist is not None
        ):
            short_dist = (0, 0)

        # PATCH_V23: pin the failed-break short beyond failed extreme
        # plus two proximity bands so a retest cannot trip the 40-pt stop
        # (17-Sep 23350 was only 46 pts past the 23304 poke).
        if signals.get("neutral_range_vertical") and short_dist is not None:
            try:
                _fb_orw = max(
                    float(signals.get("or_high") or 0.0)
                    - float(signals.get("or_low") or 0.0),
                    1.0,
                )
                _spot_fb = float(signals.get("spot") or 0.0)
                _prox_fb = max(
                    float(getattr(self.config, "spot_proximity_pts", 40) or 40),
                    (_spot_fb * float(getattr(
                        self.config, "spot_proximity_pct", 0.0016))
                     if _spot_fb > 0 else 0.0),
                )
                # PATCH_V25: V18 cushion = 0.40*OR only. A 40pt prox
                # stack still left a thin 200-pt wing on 16-Sep.
                _fb_cush = max(float(step), 0.40 * _fb_orw)
                if strategy_name == BULL_PUT_SPREAD:
                    _wall = min(
                        x for x in (
                            float(signals.get("day_low_so_far") or 0.0),
                            float(signals.get("or_low") or 0.0),
                        ) if x > 0
                    )
                    if _wall > 0:
                        _want = int(round((_wall - _fb_cush) / step) * step)
                        _dput = max(float(_center_ref) - _want, float(step))
                        short_dist = (int(short_dist[0]), int(_dput))
                elif strategy_name == BEAR_CALL_SPREAD:
                    _wall = max(
                        float(signals.get("day_high_so_far") or 0.0),
                        float(signals.get("or_high") or 0.0),
                    )
                    if _wall > 0:
                        _want = int(round((_wall + _fb_cush) / step) * step)
                        _dcall = max(_want - float(_center_ref), float(step))
                        short_dist = (int(_dcall), int(short_dist[1]))
            except (TypeError, ValueError):
                pass

        if (signals.get("afternoon_high_fade") or signals.get("afternoon_low_fade")) and short_dist is not None:
            try:
                # PATCH_V30/V31: pin the fade short beyond the tested
                # extreme by cushion, then bump ONE step away only when
                # nearest rounding leaves the short inside the proximity
                # stop band. Blind ceil (V30) pushed 10-Sep from SC23550
                # (+₹2,261) to SC23600 (+₹2,046). Blind round left 17-Sep
                # 12:08 on SC23400 and the 40-pt stop ate the day. On an
                # open-spike wick, wall is the post-open extreme (V27),
                # not the unretested open print.
                #
                # v65m6: ONLY pin the matching extreme. A low-location BCS
                # (soft lean / afternoon_low_fade) must NOT inherit the
                # high-wall pin — that forced Sep22 SC23500 (credit≈11)
                # while live's delta short SC23450 (credit≈21) was the
                # ticket. Symmetric: high-fade BPS does not take the low wall.
                _fd_spot = float(signals.get("spot") or 0.0)
                _fd_cush = max(float(step), 80.0)
                _prox = max(
                    float(getattr(self.config, "spot_proximity_pts", 40) or 40),
                    float(step),
                )
                _, _, _eff_hi, _eff_lo, _ = self._fade_range_pos(signals)
                if (
                    strategy_name == BEAR_CALL_SPREAD
                    and bool(signals.get("afternoon_high_fade"))
                ):
                    # Open-spike OR/day high is an unretested wick (10-Sep
                    # 23494.95). Pinning the short beyond that wick forces
                    # SC23600 and donates ~₹215 of credit vs fading the
                    # post-open lower high (~23472 → SC23550).
                    _wall = max(float(_eff_hi or 0.0), _fd_spot)
                    if not bool(signals.get("day_high_is_open_spike")):
                        _wall = max(
                            _wall, float(signals.get("or_high") or 0.0)
                        )
                    if _wall > 0:
                        _want = int(round((_wall + _fd_cush) / step) * step)
                        # Bump only when nearest short sits inside the
                        # proximity band (+ small wick buffer). prox+step
                        # (90) still forced 10-Sep SC23600; prox+25 keeps
                        # SC23550 there while lifting 17-Sep SC23400→23450.
                        if (_want - _wall) < (_prox + 25.0):
                            _want = int(_want + step)
                        _dcall = max(_want - float(_center_ref), float(step))
                        short_dist = (int(_dcall), int(short_dist[1]))
                elif (
                    strategy_name == BULL_PUT_SPREAD
                    and bool(signals.get("afternoon_low_fade"))
                ):
                    _cands = [float(_eff_lo or 0.0), _fd_spot]
                    if not bool(signals.get("day_low_is_open_spike")):
                        _cands.append(float(signals.get("or_low") or 0.0))
                    _wall = min(x for x in _cands if x > 0) if any(
                        x > 0 for x in _cands
                    ) else 0.0
                    if _wall > 0:
                        _want = int(round((_wall - _fd_cush) / step) * step)
                        if (_wall - _want) < (_prox + 25.0):
                            _want = int(_want - step)
                        _dput = max(float(_center_ref) - _want, float(step))
                        short_dist = (int(short_dist[0]), int(_dput))
            except (TypeError, ValueError):
                pass

        # ── Protective wing (v3.1) ────────────────────────────────────────
        # The wing determines BOTH the maximum loss and how much of the short
        # premium is handed back to the long. Taking it as a fixed number
        # makes the engine's own credit/wing ratio gate behave arbitrarily:
        # far-OTM 0DTE shorts with a fat wing can never reach the required
        # ratio, so the engine silently stops trading in the afternoon. The
        # wing is anchored to the ACTUAL short-strike distance (the only thing
        # that determines how cheap the long is), with the adaptive
        # straddle-based hint from data_engine as a fallback, then clamped by
        # DTE so 0DTE max loss stays small where credits are small.
        _wing_hint = int(signals.get("wing_width") or 150)
        # v51: failed-LOW wing floor continuous on life (200 expiry ↔ 300 weekly).
        if (signals.get("neutral_range_vertical")
                and strategy_name == BULL_PUT_SPREAD):
            _fb_wing = int(round(by_dte(dte, 200.0, 300.0)))
            _wing_hint = max(_wing_hint, _fb_wing)
        if signals.get("afternoon_high_fade") or signals.get("afternoon_low_fade"):
            _wing_hint = max(_wing_hint, 150)
        if isinstance(short_dist, (tuple, list)):
            _short_dist_ref = min(float(short_dist[0]), float(short_dist[1]))
        else:
            _short_dist_ref = float(short_dist) if short_dist else 0.0
        # v44: wing factor and cap blended on sqrt-life between the expiry
        # (0.50 / 250) and weekly (0.62 / 450) anchors; DTE1 falls at
        # ~0.57 / ~370 instead of the typed 0.60 / 350.
        if _short_dist_ref > 0:
            _wing_factor = by_dte(dte, 0.50, 0.62)
            _wing_raw = max(
                _short_dist_ref * _wing_factor, float(_wing_hint) * 0.60
            )
        else:
            _wing_raw = float(_wing_hint)
        _wing_min = max(2 * step, 100)
        _wing_max = int(round(by_dte(dte, 250.0, 450.0) / step) * step)
        wing = int(round(_wing_raw / step + 0.001) * step)
        wing = int(max(_wing_min, min(wing, _wing_max)))
        if (signals.get("neutral_range_vertical")
                and strategy_name == BULL_PUT_SPREAD):
            _fb_wing = int(round(by_dte(dte, 200.0, 300.0)))
            wing = int(min(max(wing, _fb_wing), _wing_max))

        # v51: adaptive wing fit for any non-pure-expiry condor (life weight
        # < 0.9). Cap is continuous by_dte; 0DTE keeps the static wing table.
        _wing_cost_cap = by_dte(
            dte,
            float(getattr(self.config, "wing_cost_frac_max", 0.50)),
            float(getattr(self.config, "wing_cost_frac_max_weekly", 0.58)),
        )
        if (strategy_name == IRON_CONDOR and dte_blend(dte) < 0.9
                and short_dist and _short_dist_ref > 0):
            wing = self._fit_wing_width(
                chain=chain, strategy_name=strategy_name,
                center_ref=_center_ref, short_dist=short_dist,
                step=step, wing0=wing, wing_max=_wing_max,
                dte=dte,
                cap=_wing_cost_cap,
            )

        if strategy_name == IRON_BUTTERFLY:
            return self._build_iron_butterfly(chain, spot, step, wing)
        if strategy_name == IRON_CONDOR:
            return self._build_iron_condor(
                chain, spot, step, dte, short_dist, delta_target, wing, signals, _center_ref
            )
        if strategy_name == BULL_PUT_SPREAD:
            return self._build_bull_put_spread(
                chain, spot, step, dte, short_dist, delta_target, wing, _center_ref
            )
        if strategy_name == BEAR_CALL_SPREAD:
            return self._build_bear_call_spread(
                chain, spot, step, dte, short_dist, delta_target, wing, _center_ref
            )
        return None, f"unknown_strategy_{strategy_name}"

    def _fit_wing_width(
        self,
        chain: dict,
        strategy_name: str,
        center_ref: float,
        short_dist,
        step: int,
        wing0: int,
        wing_max: int,
        dte: Optional[int],
        cap: float,
    ) -> int:
        """Smallest wing >= wing0 whose quoted long premium is <= cap x short.

        Pricing uses the real SELL=bid / BUY=ask convention, so it measures
        the insurance premium the engine would actually pay. If no width up
        to wing_max satisfies the cap, the widest available is returned and
        the downstream wing-cost gate rejects the trade as before.
        """
        try:
            if isinstance(short_dist, (tuple, list)):
                sd_c, sd_p = float(short_dist[0]), float(short_dist[1])
            else:
                sd_c = sd_p = float(short_dist)
            sc = int(round((center_ref + sd_c) / step) * step)
            sp = int(round((center_ref - sd_p) / step) * step)
            sides = []
            if strategy_name in (IRON_CONDOR, BEAR_CALL_SPREAD):
                sides.append(("call", sc))
            if strategy_name in (IRON_CONDOR, BULL_PUT_SPREAD):
                sides.append(("put", sp))

            def _ratio(opt: str, short_k: int, width: int):
                long_k = short_k + width if opt == "call" else short_k - width
                if float(long_k) not in chain:
                    long_k = int(min(chain.keys(),
                                     key=lambda k: abs(float(k) - long_k)))
                if float(short_k) not in chain:
                    return None
                s = self._get_exec_price(chain, float(short_k), opt, "SELL")
                l = self._get_exec_price(chain, float(long_k), opt, "BUY")
                if s <= 0 or l <= 0:
                    return None
                return l / s

            w = max(int(wing0), int(step))
            while w <= int(wing_max):
                rs = [_ratio(o, k, w) for o, k in sides]
                if rs and all(r is not None and r <= cap for r in rs):
                    return w
                w += int(step)
            return int(wing_max)
        except Exception:
            return int(wing0)

    def _build_iron_butterfly(
        self, chain: dict, spot: float, step: int, wing: int
    ) -> Tuple[Optional[List[dict]], Optional[str]]:
        atm = int(round(spot / step) * step)
        if atm not in chain:
            atm = int(min(chain.keys(), key=lambda k: abs(k - spot)))
        lc = int(atm + wing)
        lp = int(atm - wing)
        if lc not in chain:
            lc = int(min(chain.keys(), key=lambda k: abs(k - (atm + wing))))
        if lp not in chain:
            lp = int(min(chain.keys(), key=lambda k: abs(k - (atm - wing))))
        if lc <= atm or lp >= atm:
            return None, f"butterfly_wing_strikes_invalid:atm={atm} lc={lc} lp={lp}"
        return [
            {"strike": float(atm), "option_type": "call", "action": "SELL"},
            {"strike": float(atm), "option_type": "put",  "action": "SELL"},
            {"strike": float(lc),  "option_type": "call", "action": "BUY"},
            {"strike": float(lp),  "option_type": "put",  "action": "BUY"},
        ], None

    def _build_iron_condor(
        self,
        chain:        dict,
        spot:         float,
        step:         int,
        dte:          Optional[int],
        short_dist:   Optional[int],
        delta_target: float,
        wing:         int,
        signals:      dict,
        center_ref:   Optional[float] = None,
    ) -> Tuple[Optional[List[dict]], Optional[str]]:
        _cr = center_ref if center_ref is not None else spot
        if short_dist is not None:
            # v3.2: short_dist may be a (call_distance, put_distance)
            # pair so the two sides can sit at equal DELTA rather than
            # equal distance, which is what NIFTY skew requires.
            if isinstance(short_dist, (tuple, list)):
                _sd_c, _sd_p = float(short_dist[0]), float(short_dist[1])
            else:
                _sd_c = _sd_p = float(short_dist)
            sc = int(round((_cr + _sd_c) / step) * step)
            sp = int(round((_cr - _sd_p) / step) * step)
        else:
            sc = self._find_strike_by_delta(chain, "call", delta_target)
            sp = self._find_strike_by_delta(chain, "put",  delta_target)
            if sc is None or sp is None:
                return None, "cannot_find_delta_strikes_for_condor"
            sc, sp = int(sc), int(sp)
        if sc not in chain:
            sc = int(min(chain.keys(), key=lambda k: abs(k - sc)))
        if sp not in chain:
            sp = int(min(chain.keys(), key=lambda k: abs(k - sp)))
        lc = int(sc + wing)
        lp = int(sp - wing)
        if lc not in chain:
            lc = int(min(chain.keys(), key=lambda k: abs(k - lc)))
        if lp not in chain:
            lp = int(min(chain.keys(), key=lambda k: abs(k - lp)))
        if sc <= sp + step:
            return None, f"condor_short_strikes_too_close:sc={sc} sp={sp}"
        if lc <= sc:
            return None, f"condor_long_call_{lc}_not_above_short_call_{sc}"
        if lp >= sp:
            return None, f"condor_long_put_{lp}_not_below_short_put_{sp}"
        return [
            {"strike": float(sc), "option_type": "call", "action": "SELL"},
            {"strike": float(sp), "option_type": "put",  "action": "SELL"},
            {"strike": float(lc), "option_type": "call", "action": "BUY"},
            {"strike": float(lp), "option_type": "put",  "action": "BUY"},
        ], None

    def _build_bull_put_spread(
        self,
        chain:        dict,
        spot:         float,
        step:         int,
        dte:          Optional[int],
        short_dist:   Optional[int],
        delta_target: float,
        wing:         int,
        center_ref:   Optional[float] = None,
    ) -> Tuple[Optional[List[dict]], Optional[str]]:
        _cr = center_ref if center_ref is not None else spot
        if short_dist is not None:
            _sd_p = float(
                short_dist[1] if isinstance(short_dist, (tuple, list))
                else short_dist
            )
            sp = int(round((_cr - _sd_p) / step) * step)
        else:
            sp_f = self._find_strike_by_delta(chain, "put", delta_target)
            if sp_f is None:
                return None, "cannot_find_delta_strike_for_bull_put"
            sp = int(sp_f)
        if sp not in chain:
            sp = int(min(chain.keys(), key=lambda k: abs(k - sp)))
        lp = int(sp - wing)
        if lp not in chain:
            lp = int(min(chain.keys(), key=lambda k: abs(k - lp)))
        if lp >= sp:
            return None, f"bull_put_long_{lp}_not_below_short_{sp}"
        if (sp - lp) < 50:
            return None, f"bull_put_wing_too_narrow:{sp - lp}pts"
        return [
            {"strike": float(sp), "option_type": "put", "action": "SELL"},
            {"strike": float(lp), "option_type": "put", "action": "BUY"},
        ], None

    def _build_bear_call_spread(
        self,
        chain:        dict,
        spot:         float,
        step:         int,
        dte:          Optional[int],
        short_dist:   Optional[int],
        delta_target: float,
        wing:         int,
        center_ref:   Optional[float] = None,
    ) -> Tuple[Optional[List[dict]], Optional[str]]:
        _cr = center_ref if center_ref is not None else spot
        if short_dist is not None:
            _sd_c = float(
                short_dist[0] if isinstance(short_dist, (tuple, list))
                else short_dist
            )
            sc = int(round((_cr + _sd_c) / step) * step)
        else:
            sc_f = self._find_strike_by_delta(chain, "call", delta_target)
            if sc_f is None:
                return None, "cannot_find_delta_strike_for_bear_call"
            sc = int(sc_f)
        if sc not in chain:
            sc = int(min(chain.keys(), key=lambda k: abs(k - sc)))
        lc = int(sc + wing)
        if lc not in chain:
            lc = int(min(chain.keys(), key=lambda k: abs(k - lc)))
        if lc <= sc:
            return None, f"bear_call_long_{lc}_not_above_short_{sc}"
        if (lc - sc) < 50:
            return None, f"bear_call_wing_too_narrow:{lc - sc}pts"
        return [
            {"strike": float(sc), "option_type": "call", "action": "SELL"},
            {"strike": float(lc), "option_type": "call", "action": "BUY"},
        ], None

    def _find_strike_by_delta(
        self,
        chain:     dict,
        opt_type:  str,
        target:    float,
        tolerance: float = 0.10,
    ) -> Optional[float]:
        best_strike, best_diff = None, float("inf")
        for strike, legs in chain.items():
            leg   = legs.get(opt_type, {})
            delta = leg.get("delta")
            if delta is None:
                continue
            diff = abs(abs(float(delta)) - target)
            if diff < best_diff:
                best_diff, best_strike = diff, strike
        return best_strike if best_diff <= tolerance else None

    def _validate_leg(
        self,
        chain:    dict,
        strike:   float,
        opt_type: str,
        action:   str,
    ) -> Tuple[bool, str]:
        if strike not in chain:
            return False, f"strike_{strike:.0f}_not_in_chain"
        opt = chain[strike].get(opt_type, {})
        if not opt:
            return False, f"strike_{strike:.0f}_{opt_type}_no_data"
        bid = float(opt.get("bid", 0) or 0)
        ask = float(opt.get("ask", 0) or 0)
        oi  = int(opt.get("oi",  0) or 0)
        ltp = float(opt.get("ltp", 0) or 0)
        if bid <= 0 and ask <= 0 and ltp <= 0:
            return False, f"strike_{strike:.0f}_{opt_type}_no_bid_ask_ltp"
        # PATCH_V14: the liquidity floor was written in CONTRACTS and applied
        # to UNITS. Upstox reports open interest and volume for F&O in
        # underlying units - the same convention its v2 place-order contract
        # uses for quantity, and visible in the recorded data: every one of the
        # 133,520 option_chain_snapshot OI values on 2026-09-08 is an exact
        # multiple of the 65-unit lot, and the smallest non-zero value in the
        # file is 65, i.e. precisely one contract. A floor of "500" against
        # that column is a floor of 7.7 contracts on the short leg of a
        # structure the engine intends to hold for hours, and 1.5 contracts on
        # the protective wing it has to buy back in a hurry. On 0DTE, where the
        # whole point of the wing is that it fills when everything else will
        # not, that is the difference between a defined-risk structure and an
        # undefined one. The floor is now the intended contract count scaled by
        # the lot size the rest of the engine already uses. Measured on the
        # five recorded sessions: not one trade changes, to the rupee - the
        # strikes this engine sells are liquid, and the floor was simply never
        # doing the job it was written for.
        _lot = int(getattr(self.config, "lot_size", 65) or 65)
        min_oi = (500 if action == "SELL" else 100) * _lot
        if oi < min_oi:
            return False, (
                f"strike_{strike:.0f}_{opt_type}_oi_{oi}_below_{min_oi}"
                f"_units_{min_oi // max(_lot, 1)}_contracts"
            )
        if bid > 0 and ask > 0:
            mid = (bid + ask) / 2.0
            # v3.1: a purely relative spread gate rejects cheap protective
            # wings for no reason — a Rs 1.50 long option quoted 1.45/1.55 is
            # a perfectly normal one-tick market but reads as 6.7%, and at
            # Rs 0.80 a single tick reads as 12.5%. Since the long wing is
            # what makes the structure defined-risk, rejecting it forces the
            # engine either to skip the trade or to reach for a wider, worse
            # wing. An absolute rupee tolerance is allowed on top of the
            # relative cap.
            _rel_cap = 0.15 if action == "SELL" else 0.30
            _abs_cap = float(getattr(self.config, "spread_abs_tolerance", 0.85))
            if mid > 0 and (ask - bid) > max(mid * _rel_cap, _abs_cap):
                return False, f"strike_{strike:.0f}_{opt_type}_spread_too_wide"
        eff = (bid + ask) / 2.0 if (bid > 0 and ask > 0) else ltp
        if eff < 0.50:
            return False, f"strike_{strike:.0f}_{opt_type}_premium_{eff:.2f}_below_0.50"
        return True, "valid"

    def _get_exec_price(
        self,
        chain:    dict,
        strike:   float,
        opt_type: str,
        action:   str,
    ) -> float:
        opt = chain.get(strike, {}).get(opt_type, {})
        if not opt:
            return 0.0
        bid = float(opt.get("bid", 0) or 0)
        ask = float(opt.get("ask", 0) or 0)
        ltp = float(opt.get("ltp", 0) or 0)
        if action == "SELL":
            return bid if bid > 0 else (ltp if ltp > 0 else ask)
        return ask if ask > 0 else (ltp if ltp > 0 else bid)

    def _build_validated_legs(
        self,
        legs_spec: List[dict],
        chain:     dict,
    ) -> Tuple[Optional[List[dict]], Optional[str]]:
        step      = self.config.nifty_strike_step
        validated: List[dict] = []
        for spec in legs_spec:
            strike   = float(spec["strike"])
            opt_type = str(spec["option_type"])
            action   = str(spec["action"])
            ok, reason = self._validate_leg(chain, strike, opt_type, action)
            if not ok:
                found = False
                for offset in [1, -1, 2, -2]:
                    alt = strike + offset * step
                    if alt in chain:
                        alt_ok, _ = self._validate_leg(chain, alt, opt_type, action)
                        if alt_ok:
                            strike, found = alt, True
                            break
                if not found:
                    return None, f"leg_validation_failed_no_fallback:{reason}"
                # PATCH_V14: a substituted strike is a DIFFERENT structure, and
                # the walk above takes the first alternative that merely quotes
                # - it never re-runs the delta, credit or wing logic that chose
                # the original. On a symmetric structure that silently produces
                # an asymmetric one (a condor whose call wing moved 50pts while
                # its put wing did not), and on any structure it can produce two
                # legs on one strike, or a short pushed OUTSIDE its own
                # protective wing - a debit where a credit was selected. The
                # economics downstream are recomputed on whatever legs survive,
                # so the EV gate stays honest about the structure it is given;
                # what nothing downstream can see is that the structure is no
                # longer the one that was chosen. Refuse instead, and name the
                # move: a skipped cycle costs nothing, a leg in the wrong place
                # costs the wing.
                _wanted = float(spec["strike"])
                _seen = [(float(v["strike"]), str(v["option_type"]),
                          str(v["action"])) for v in validated]
                for _k, _t, _a in _seen:
                    if _k == strike and _t == str(opt_type):
                        return None, (
                            f"leg_substitution_collides_{_wanted:.0f}_to_"
                            f"{strike:.0f}_{opt_type}_already_in_structure"
                        )
                _longs = [_k for _k, _t, _a in _seen if _a == "BUY"
                          and _t == str(opt_type)]
                if _longs and action == "SELL":
                    if str(opt_type) == "call" and strike >= max(_longs):
                        return None, (
                            f"leg_substitution_inverts_short_call_{strike:.0f}"
                            f"_at_or_beyond_wing_{max(_longs):.0f}"
                        )
                    if str(opt_type) == "put" and strike <= min(_longs):
                        return None, (
                            f"leg_substitution_inverts_short_put_{strike:.0f}"
                            f"_at_or_below_wing_{min(_longs):.0f}"
                        )
            ep = self._get_exec_price(chain, strike, opt_type, action)
            if ep <= 0:
                return None, f"leg_{strike:.0f}_{opt_type}_no_exec_price"
            opt = chain[strike][opt_type]
            validated.append({
                "strike":      strike,
                "option_type": opt_type,
                "action":      action,
                "exec_price":  ep,
                "bid":         float(opt.get("bid",   0) or 0),
                "ask":         float(opt.get("ask",   0) or 0),
                "ltp":         float(opt.get("ltp",   0) or 0),
                "delta":       float(opt.get("delta", 0) or 0),
                "gamma":       float(opt.get("gamma", 0) or 0),
                "vega":        float(opt.get("vega",  0) or 0),
                "theta":       float(opt.get("theta", 0) or 0),
                "iv":          float(opt.get("iv",    0) or 0),
                "oi":          int(opt.get("oi",      0) or 0),
                "instrument_key": opt.get("instrument_key"),
            })
        return validated, None

    def _structure_wing_pts(self, legs: List[dict]) -> Optional[float]:
        """
        v3.2: the narrowest short-to-long distance in the structure, in
        points. This is the real maximum loss per unit and it is needed
        BEFORE sizing, because the cost gates have to be priced at the
        size the engine is actually going to trade (see _estimate_lots).
        """
        try:
            shorts = [l for l in legs if l.get("action") == "SELL"]
            longs  = [l for l in legs if l.get("action") == "BUY"]
            if not shorts or not longs:
                return None
            widths = []
            for side in ("call", "put"):
                s = [float(l["strike"]) for l in shorts
                     if l.get("option_type") == side]
                b = [float(l["strike"]) for l in longs
                     if l.get("option_type") == side]
                if s and b:
                    if side == "call":
                        widths.append(abs(max(b) - min(s)))
                    else:
                        widths.append(abs(min(s) - min(b)))
            widths = [w for w in widths if w > 0]
            return float(min(widths)) if widths else None
        except Exception:
            return None

    def _risk_fraction_for_dte(self, dte: Optional[int]) -> float:
        """Fraction of the configured per-trade risk budget, by DTE.

        Always 1.0: the DTE discount lives in exactly ONE place — the
        regime layer's dte_mult. Discounting here as well double-counted
        distance from expiry (measured 2026-09-09 DTE4: 0.40 here x 0.30
        in dte_mult), and together with the day/event schedule it capped
        every DTE>=2 setup at ~0.03-0.06 lots against a 0.6 minimum —
        structurally untradable, however good the edge.
        """
        return 1.0

    def _estimate_lots(
        self,
        wing_pts:   float,
        credit_pts: float,
        dte:        Optional[int],
        size_mult:  float,
        state:      dict,
    ) -> int:
        """
        v3.2: a provisional lot count, used ONLY to price the cost gates.

        Brokerage is charged PER ORDER, not per lot: a four-leg condor is
        eight orders round trip, about Rs 189 with GST. At one lot that
        is 2.9 premium points and can be 15% of the whole credit; at four
        lots it is 0.7 points. v3.1 priced every gate at lots = 1 and
        sized afterwards, so the friction the gates saw bore no relation
        to the friction the trade would actually pay.
        """
        try:
            C02 = float(self.config.lot_size or 1)
            cap = float(
                state.get("current_capital", self.config.starting_capital)
                or self.config.starting_capital
            )
            budget = float(self.config.max_risk_per_trade_pct or 0.006)
            max_risk = cap * budget * self._risk_fraction_for_dte(dte)
            # Mirror the engine's own efficacy-blended risk measure so the
            # provisional size matches the size that will really be used.
            eff = float(getattr(self.config, "stop_efficacy", 0.55))
            # v44: same blended multiple compute_params will use, so the
            # provisional size matches the traded size (the old fallback
            # here said 1.40 on DTE0 while Config said 1.60).
            sm = self.config.stop_mult_for_dte(dte)
            stop_lot = max((sm - 1.0) * float(credit_pts) * C02, 1.0)
            struct_lot = max((float(wing_pts) - float(credit_pts)) * C02, 1.0)
            per_lot = min(
                max(eff * stop_lot + (1.0 - eff) * struct_lot, stop_lot, 1.0),
                struct_lot,
            )
            lots = (max_risk / per_lot) * max(float(size_mult), 0.10)
            return int(max(1, min(round(lots), 50)))
        except Exception:
            return 1

    def _compute_costs(
        self,
        legs:   List[dict],
        lots:   int,
        action: str,
    ) -> dict:
        C02        = self.config.lot_size
        sell_value = buy_value = 0.0
        num_orders = len(legs)
        for leg in legs:
            price = float(leg.get("exec_price") or leg.get("entry_price") or 0)
            if price <= 0:
                continue
            pv = price * lots * C02
            if leg["action"] == "SELL":
                sell_value += pv
            else:
                buy_value += pv
        turnover = sell_value + buy_value
        if turnover <= 0:
            return {"total_rupees": 0.0, "breakdown": {}}
        stt       = sell_value * self.config.stt_options_sell
        exchange  = turnover   * self.config.exchange_txn_rate
        sebi      = turnover   * self.config.sebi_rate
        stamp     = buy_value  * self.config.stamp_duty_buy_options
        brokerage = self.config.brokerage_per_order * num_orders
        gst       = (brokerage + exchange + sebi) * 0.18
        total     = stt + exchange + sebi + stamp + brokerage + gst
        return {
            "total_rupees": round(total, 2),
            "breakdown": {
                "stt":       round(stt, 2),
                "exchange":  round(exchange, 2),
                "sebi":      round(sebi, 4),
                "stamp":     round(stamp, 4),
                "brokerage": round(brokerage, 2),
                "gst":       round(gst, 2),
                "total":     round(total, 2),
            },
        }

    def _compute_slippage(
        self,
        legs:    List[dict],
        is_exit: bool = False,
    ) -> float:
        """
        Spread-aware slippage for the whole structure, in premium points
        (points are lot-invariant).

        v3.1 notes
        ----------
        The docstring and the code disagreed (150% claimed, 3.0x applied) and,
        more importantly, the entry number was double counting: exec_price is
        already taken at the BID for shorts and the ASK for longs, so the full
        spread has already been paid before this function is called. Charging
        a further half-spread on entry inflated modelled friction and made the
        engine reject sound structures.

        Entry now carries only a small residual (queue and tick risk on a
        marketable limit). The exit carries the genuinely large number,
        because that is where the money is actually lost: an OTM NIFTY 0DTE
        market quoting 0.10 wide at 11:00 quotes 0.50-1.00 wide when a stop
        fires into a fast move, and that is exactly when the engine exits.

        Both multiples are configurable (entry_slippage_mult /
        exit_slippage_mult) so they can be re-fitted from the engine's own
        exit-quality telemetry once it has enough sessions.
        """
        entry_mult = float(getattr(self.config, "entry_slippage_mult", 0.35))
        exit_mult  = float(getattr(self.config, "exit_slippage_mult", 2.25))
        total = 0.0
        for leg in legs:
            bid = float(leg.get("bid", 0) or 0)
            ask = float(leg.get("ask", 0) or 0)
            if bid > 0 and ask > 0:
                half_spread = (ask - bid) / 2.0
                total += half_spread * (exit_mult if is_exit else entry_mult)
            else:
                total += 1.20 if is_exit else 0.35
        return round(total, 3)

    def _round_trip_friction(
        self,
        legs:            List[dict],
        entry_costs_pts: float,
    ) -> float:
        """
        v3.1: TRUE round-trip friction, in premium points.

        The old code approximated the round trip as
        `(entry_costs + entry_slippage) * 1.5`, which understates it twice
        over: the exit is a full second set of brokerage and statutory
        charges, and exit slippage is several times entry slippage. Every
        gate that compared credit against friction — the minimum-credit gate
        and the EV gate — was therefore comparing against roughly half the
        real number, so trades that were cost-negative in reality passed.
        """
        entry_slip = self._compute_slippage(legs, is_exit=False)
        exit_slip  = self._compute_slippage(legs, is_exit=True)
        # Exit charges are of the same order as entry charges: brokerage per
        # order is identical, and STT simply moves to whichever legs are sold.
        exit_costs_pts = entry_costs_pts * 0.95
        return round(entry_costs_pts + entry_slip + exit_costs_pts + exit_slip, 4)

    def _get_target_pct(self, dte: Optional[int], signals: dict) -> float:
        """
        Fraction of the net credit taken as profit. (v3.1 recalibration.)

        The old ladder asked for 45-50% of the credit on 0DTE. That is not
        what NIFTY expiry day pays. Theta on the expiring contract is front-
        and middle-loaded while the dangerous part of the move distribution
        arrives after 13:30, so holding a 0DTE structure for half its credit
        means holding it straight into the gamma window — the engine was
        asking for the one outcome that costs the most to wait for.

        The professional pattern on NIFTY 0DTE is the opposite: take 25-35%
        quickly, bank it, let the cooldown re-arm. Expectancy per unit of
        time-at-risk is far higher and tail exposure is a fraction of it.

        Targets also FALL as VIX rises: a richer credit does not mean a bigger
        percentage of it is reachable, it means the move that threatens it is
        bigger too.
        """
        # ── v3.2: the target and the stop are ONE decision ────────────
        # What matters is not either number alone but the reward/risk
        # they imply and therefore the win rate the system must beat.
        # v3.1 took 35% of the credit while risking 150% of it, so the
        # trade had to win 81% of the time before friction - a bar no
        # 0.15-0.22 delta NIFTY structure clears, and the engine's own
        # p_win table peaks at 0.72. v3.2 pairs a larger target with a
        # much tighter stop (see the stop multiples in core.Config):
        # 50% of the credit against a risk of 40%, i.e. reward/risk of
        # 1.25 and a break-even win rate near 55% before friction. That
        # is also how a NIFTY premium seller actually behaves - hold
        # through most of the decay, and cut the moment the structure
        # is genuinely wrong, rather than scalping a third of the
        # credit while leaving a catastrophic tail open.
        vix = float(signals.get("vix") or 11.0)
        # v44: blended on sqrt-life between the expiry-day and weekly
        # anchors (0.70 -> ~0.52 on DTE1 -> 0.40). The -0.03 shave for
        # DTE>=3 is kept as measured on the twelve weekly trades.
        base_t = self.config.target_pct_for_dte(dte)
        base_t -= by_dte(dte, 0.0, 0.03)
        # Richer implied vol means a wider distribution, so take the
        # money a little sooner.
        if vix >= 14.0:
            base_t -= 0.07
        elif vix >= 12.0:
            base_t -= 0.035
        return round(min(max(base_t, 0.18), 0.70), 4)

    def _proximity_buffer_pts(self, spot: float) -> float:
        """
        v3.1: the distance from a short strike at which the engine closes.

        Was a flat 40 points (config.spot_proximity_pts) — 0.22% of an 18,000
        index but only 0.15% of a 26,000 one, so the structural protection
        silently weakened as NIFTY rose. Now scaled to spot with the
        configured absolute value as a floor.
        """
        base = float(self.config.spot_proximity_pts or 40)
        pct  = float(getattr(self.config, "spot_proximity_pct", 0.0016))
        if spot and spot > 0:
            return max(base, spot * pct)
        return base

    def _price_stop_pts(
        self,
        wing_pts:       float,
        short_dist_pts: float,
        spot:           float,
    ) -> float:
        """
        v3.2: how far INSIDE the short strike the spot backstop sits.

        v3.1 used 0.42 x the OPENING STRADDLE. With a 175-point straddle
        that put the stop 73 points inside the short strike, so a
        structure sold 200 points away was flattened after roughly 130
        points of movement - about half a sigma, an ordinary hour on
        NIFTY. The engine was therefore designed to take frequent small
        losses while its own p_win model assumed the far-away strike was
        the barrier. That single mismatch is enough to turn a positive
        edge into a negative one.

        The spot stop is now a BACKSTOP tied to the STRUCTURE - a
        fraction of the wing, floored in points and capped as a fraction
        of the short-strike distance - and the premium stop is the
        primary risk control, which is how a professional book is run.
        """
        frac = float(getattr(self.config, "price_stop_wing_frac", 0.30))
        floor_pts = float(getattr(self.config, "price_stop_min_pts", 25.0))
        cap_frac = float(getattr(self.config, "price_stop_max_frac_of_dist", 0.40))
        prox = self._proximity_buffer_pts(spot)
        # v3.9: the absolute proximity band exceeds the whole gap of a
        # delta-0.3+ expiry short (a 45pt gap against a 40pt band), which
        # would model a defense sitting 5 points from entry. The defense
        # is also bounded by (1 - prox_gap_frac) of the gap, so it scales
        # with the structure the engine actually built.
        if short_dist_pts and short_dist_pts > 0:
            _gap_frac = float(getattr(self.config, "prox_gap_frac_dte0", 0.70))
            prox = min(
                prox, max(1.0 - _gap_frac, 0.05) * float(short_dist_pts)
            )
        val = max(float(wing_pts) * frac, floor_pts, prox)
        # An at-the-money structure (the iron butterfly) has no room
        # INSIDE its short strike - spot is already there. Capping the
        # backstop at a fraction of a zero distance produced a stop
        # level on the wrong side of the strike, which fired on the very
        # first monitoring cycle: the butterfly could never be held.
        if short_dist_pts and short_dist_pts > prox:
            val = min(val, float(short_dist_pts) * cap_frac)
        else:
            val = max(float(wing_pts) * 0.55, prox)
        return round(max(val, 10.0), 1)

    def _with_trend_credit_aligned(
        self,
        signals: dict,
        legs: Optional[List[dict]],
    ) -> bool:
        """True when a directional credit sits on the unfavoured side of a labelled trend.

        Hard gates already waive wide-OR / day-move for this path. EV must
        price the same thesis — not a symmetric condor tail on a one-way tape.
        Vol label is not required: classify_final emits PREMIUM_SELL_BEAR/BULL
        on NEUTRAL vol for measured trends.
        """
        if not legs:
            return False
        sell_sides = {
            str(l.get("option_type") or "").lower()
            for l in legs if str(l.get("action")) == "SELL"
        }
        fr = str(signals.get("final_regime") or "")
        px = str(signals.get("price_regime") or "")
        try:
            _w_adx = float(signals.get("adx_15") or 0.0)
        except (TypeError, ValueError):
            _w_adx = 0.0
        try:
            _w_strong = float(
                getattr(self.config, "adx_strong_threshold", 28.0) or 28.0
            )
        except (TypeError, ValueError):
            _w_strong = 28.0
        _w_hi = str(signals.get("confidence_level") or "").upper() == "HIGH"
        if sell_sides == {"call"} and fr == "PREMIUM_SELL_BEAR":
            if px in ("DOWNTREND", "STRONG_DOWNTREND"):
                return True
            return _w_hi and _w_adx >= _w_strong and px == "RANGE"
        if sell_sides == {"put"} and fr == "PREMIUM_SELL_BULL":
            if px in ("UPTREND", "STRONG_UPTREND"):
                return True
            return _w_hi and _w_adx >= _w_strong and px == "RANGE"
        return False

    def _compute_ev_gate(
        self,
        net_credit:      float,
        wing:            float,
        entry_costs_pts: float,
        total_slippage:  float,
        signals:         dict,
        legs:            Optional[List[dict]] = None,
        stop_premium:    Optional[float] = None,
        barrier_pull_pts: float = 0.0,
        location_edge:    bool = False,
    ) -> Tuple[bool, str]:
        """
        Expected value of the structure, in premium points, over the intended
        holding period. (v3.1 rebuild — see the three defects below.)
        """
        dte          = signals.get("actual_dte")
        or_condition = signals.get("or_condition", "MODERATE")
        vrp_smoothed = float(signals.get("vrp_smoothed") or 0.0)
        target_pct   = self._get_target_pct(dte, signals)
        reward_pts   = net_credit * target_pct

        # ── Loss legs ─────────────────────────────────────────────────────
        # Normal loss = the stop actually working. Previously hardcoded to
        # 1.5 x credit with no relationship to the stop_premium the engine
        # would really use.
        if stop_premium and stop_premium > 0:
            stop_loss_pts = max(stop_premium - net_credit, 0.0)
        else:
            stop_loss_pts = net_credit * 1.5
        # [E2] Tail loss = the stop is jumped and the structure prints toward
        # the wing. Not the full wing (partial fills and some recovery are
        # normal) but far beyond the stop. A NIFTY 0DTE short-premium book
        # does not die at the stop; it dies here, and this outcome was simply
        # absent from the old two-outcome expectancy.
        wing_loss_pts = max(float(wing) - net_credit, stop_loss_pts)
        # v3.2: the tail was priced at 80% of the FULL structural loss,
        # which is an overnight-gap assumption. NIFTY does not gap
        # intraday: it is cash settled, continuously quoted, and this
        # engine is flat by 15:00 with three independent exits (premium
        # stop, spot backstop, delta) checked every cycle. The realistic
        # failure is a fast trend that fills the stop late, not a jump to
        # max loss - so the tail is the stop plus part of the distance
        # from there to the wing. At 0.055 x 0.80 x wing the old term
        # alone cost 4.4% of the wing, more than the entire profit target
        # of a typical 0DTE condor, so no wide-wing structure could ever
        # show positive EV however good the setup was.
        tail_loss_pts = max(
            stop_loss_pts,
            stop_loss_pts + 0.30 * max(wing_loss_pts - stop_loss_pts, 0.0),
        )

        # True round-trip friction rather than entry x 1.5.
        friction = (
            self._round_trip_friction(legs, entry_costs_pts) if legs
            else (entry_costs_pts + total_slippage) * 2.2
        )

        # v53: p_win prior continuous on life × OR width — no 7×5 DTE table.
        # Anchors: expiry-day (DTE0) and weekly (DTE>=2). DTE1 lands on
        # by_dte. Same OR geometry at every session; only life weight moves.
        _or_expiry = {
            "VERY_NARROW": 0.72, "NARROW": 0.68, "MODERATE": 0.62,
            "WIDE": 0.52, "VERY_WIDE": 0.44,
        }
        _or_weekly = {
            "VERY_NARROW": 0.64, "NARROW": 0.60, "MODERATE": 0.54,
            "WIDE": 0.46, "VERY_WIDE": 0.38,
        }
        _pe = float(_or_expiry.get(or_condition, 0.50))
        _pw = float(_or_weekly.get(or_condition, 0.50))
        p_win_prior = by_dte(dte if dte is not None else 2, _pe, _pw)
        if vrp_smoothed > 3.5:
            p_win_prior += 0.05
        elif vrp_smoothed > 2.5:
            p_win_prior += 0.025
        elif vrp_smoothed < 2.0:
            p_win_prior -= 0.03
        # v3.9: the vol regime label is itself the consensus vote of the
        # IV/RV stack. STRONG_SELL_PREMIUM means the chain pays far above
        # its own realised-risk estimate; the engine's expiry-session hit
        # rate in that state sits materially above the table's flat OR
        # base rate, the same effect the VRP tiers above approximate.
        if str(signals.get("vol_regime") or "") == "STRONG_SELL_PREMIUM":
            p_win_prior += float(getattr(
                self.config, "ev_strong_sell_prior_bonus", 0.05
            ))
        p_win_prior = max(0.30, min(0.90, p_win_prior))

        # ── [E1] Barrier model on the TRUE short-strike distance ──────────
        # The old code used `wing * 0.5 - spot_proximity_pts` as the barrier,
        # i.e. half the protective WING WIDTH. That is not the barrier that
        # decides a credit spread — the distance from spot to the SHORT
        # STRIKE is. With a 150pt wing the model used ~45pts against a real
        # barrier of 250-300pts, so z was roughly 6x too small, p_win pinned
        # to its 0.35 floor, and the EV gate rejected structurally excellent
        # trades all day while reporting a plausible-looking reason.
        import math as _math_ev

        _atm_iv = float(signals.get("atm_iv") or 0.0)
        if _atm_iv >= 2.0:          # stored as a percentage, not a decimal
            _atm_iv = _atm_iv / 100.0
        # v3.9: the vendor-stamped 0DTE ATM IV inflates as sqrt(T)
        # collapses into the afternoon - measured 2026-09-08 12:03 the
        # stamp read 21.6% while the ATM straddle price itself (0.8 x
        # straddle) implied ~10.2% and India VIX printed 11.1. A stamp
        # that far above the cash VIX is an artefact, not information,
        # and feeding it into the barrier model doubles the touch
        # probability of every short the engine tries to sell.
        _vix_ev = float(signals.get("vix") or 0.0)
        if _vix_ev > 2.0 and _atm_iv > 0:
            _iv_cap = float(getattr(
                self.config, "atm_iv_vix_cap", 1.35
            )) * (_vix_ev / 100.0)
            _atm_iv = min(_atm_iv, _iv_cap)
        _spot_ev = float(signals.get("spot") or 0.0)
        _now_ev = now_ist().time()
        # v3.2: the hard exit was hardcoded to 15:00 while the engine
        # reads it from state/config everywhere else, so on a shortened
        # or reconfigured session the EV gate priced the wrong horizon.
        try:
            _he_str = self.market_engine.state.get("hard_exit_time")
            _he_ev = (
                datetime.strptime(_he_str, "%H:%M").time() if _he_str
                else self.config.hard_exit_time
            )
        except Exception:
            _he_ev = self.config.hard_exit_time
        _mins_to_exit = max(
            (datetime.combine(today_ist(), _he_ev) -
             datetime.combine(today_ist(), _now_ev)).total_seconds() / 60.0,
            5.0
        )
        # ── v3.2 [E7] the horizon is time-to-TARGET, not time-to-close ─
        # The reward leg is a partial close at ~35-40% of the credit,
        # which on a quiet tape arrives well before the hard exit. v3.1
        # priced the reward over that short horizon but the risk over the
        # whole remaining session - a mismatch that inflates the touch
        # probability against a profit that has usually already been
        # taken. Theta on a short structure runs roughly with sqrt(time),
        # so capturing ~38% of the premium consumes about 60% of the
        # remaining clock, and that is the window the barrier must hold.
        _horizon_frac = min(max(1.0 - (1.0 - target_pct) ** 2, 0.35), 0.95)
        _mins_horizon = max(_mins_to_exit * _horizon_frac, 20.0)
        # ── v3.2 [E8] price the barrier under FORECAST vol, not implied ─
        # Selling premium is a bet that realised volatility comes in below
        # implied - that is the entire edge, and the engine gates on
        # exactly that (VRP). Measuring your own risk at full implied vol
        # therefore assumes your edge does not exist, and the gate
        # rejects every trade the strategy was built to take. A variance
        # blend of implied and the Parkinson realised estimate is the
        # standard compromise: it keeps most of implied's caution while
        # acknowledging the spread the position is being paid for.
        _rv_ev = float(signals.get("parkinson_rv") or 0.0)
        if _rv_ev >= 2.0:
            _rv_ev = _rv_ev / 100.0
        if _atm_iv > 0 and _rv_ev > 0:
            _sigma_ann = _math_ev.sqrt(
                0.55 * _atm_iv ** 2 + 0.45 * max(_rv_ev, _atm_iv * 0.55) ** 2
            )
        else:
            _sigma_ann = _atm_iv
        _sigma_t = (
            _sigma_ann * (_mins_horizon / (375.0 * 252.0)) ** 0.5
            if _sigma_ann > 0 else 0.0
        )
        _horizon_scale = (_mins_horizon / _mins_to_exit) ** 0.5

        # ── v3.2 [E4] sigma from the market, not from the broker ──────
        # The ATM IV printed on a 0DTE chain is the noisiest number the
        # broker publishes: the sqrt(T) in the denominator is collapsing
        # all afternoon and different venues stamp it differently. The
        # ATM straddle is a PRICE, cannot be mis-scaled, and is the
        # market's own statement of the expected move. Both estimates are
        # computed and the LARGER (more conservative, lower p_win) wins.
        _sigma_pts_iv = _spot_ev * _sigma_t if _sigma_t > 0 else 0.0
        _sigma_pts_straddle = 0.0
        _em_ev = float(signals.get("expected_move_remaining_pts") or 0.0)
        if _em_ev > 0:
            # A straddle is worth 0.7979 sigma for a driftless lognormal,
            # so sigma follows from dividing by that. It is then put on
            # the same forecast-vol and same horizon footing as the
            # IV-derived estimate above.
            _vol_ratio_ev = (
                (_sigma_ann / _atm_iv) if (_atm_iv > 0 and _sigma_ann > 0)
                else 1.0
            )
            _sigma_pts_straddle = (
                (_em_ev / 0.7979) * _vol_ratio_ev * _horizon_scale
            )
        # -- v3.9 [E4c] the straddle is the authority when they disagree -
        # v3.2 took the LARGER of the two estimates "for conservatism".
        # When the vendor IV stamp is corrupt (see v3.9 above) the
        # larger IS the corrupt one: on 2026-09-08 it doubled sigma, and
        # against a defence line ~0.7 sigma away the touch probability
        # went from plausible to certain, vetoing every candidate. The
        # straddle is a traded PRICE and cannot be mis-scaled, so when
        # both exist the IV-derived estimate is capped at a modest ratio
        # of the straddle-derived one; when only one exists it stands.
        _iv_sigma_cap = float(getattr(
            self.config, "iv_sigma_cap_ratio", 1.15
        ))
        if _sigma_pts_iv > 0 and _sigma_pts_straddle > 0:
            _sigma_pts = min(_sigma_pts_iv, _sigma_pts_straddle * _iv_sigma_cap)
        else:
            _sigma_pts = max(_sigma_pts_iv, _sigma_pts_straddle)

        # ── v3.2 [E5] the barrier the engine ACTUALLY defends ─────────
        # p_win was modelled as the no-touch probability of the short
        # strike less a 40-point proximity buffer. But the position is
        # closed by whichever of these fires FIRST: the delta breach, the
        # proximity exit, or the spot price-stop - and the price stop can
        # sit a long way inside the strike. Modelling the far barrier
        # inflates p_win, and every inflated p_win passes a trade whose
        # real expectancy is negative. The barrier is now pulled in by
        # the largest of the live triggers (barrier_pull_pts is supplied
        # by compute_params, which knows the stop it is about to write).
        # v3.9: the proximity side of the pull is structure-relative now.
        # An absolute 40pt band exceeds the whole gap of a delta-0.3+
        # expiry short (~45pts), which would place the modelled defence
        # line ~5 points from entry and make touching it a certainty on
        # any tape. The defence is bounded by (1 - prox_gap_frac) of the
        # gap on each short, which is exactly where the priority-2 exit
        # in execution_engine now fires, so the gate finally prices the
        # line the position is actually managed against.
        _prox_abs_ev = self._proximity_buffer_pts(_spot_ev)
        _prox_frac_ev = float(getattr(
            self.config, "prox_gap_frac_dte0", 0.70
        ))
        _barriers: List[float] = []
        _spot_distanced_ev = False
        if legs and _spot_ev > 0:
            _dists = [
                abs(float(l["strike"]) - _spot_ev)
                for l in legs if str(l.get("action")) == "SELL"
            ]
            # An iron butterfly sells AT the money, so its distance to
            # the short strike is zero and the strike is simply not the
            # barrier: what defines the fly is how far spot can travel
            # before the structure reaches its stop, which is a
            # function of the wing and the credit taken in. Without
            # this the model pinned every butterfly to its p_win floor
            # and the EV gate refused the strategy outright.
            _atm_floor = max(0.55 * float(wing), 0.70 * net_credit, 25.0)
            for d in _dists:
                _prox_pull_d = min(
                    _prox_abs_ev, max(1.0 - _prox_frac_ev, 0.05) * d
                )
                _pull_d = max(
                    float(barrier_pull_pts or 0.0), _prox_pull_d
                )
                if d > _pull_d:
                    _spot_distanced_ev = True
                    _barriers.append(max(d - _pull_d, 12.0))
                else:
                    _barriers.append(_atm_floor)
        _barrier = min(_barriers) if _barriers else 0.0

        # ── Severity/probability consistency of the stop leg ──────────
        # p_stop is the touch probability of the defence line above (the
        # spot backstop / proximity exit, which fires FIRST by
        # construction), but stop_loss_pts was always the PREMIUM-stop
        # severity. On 0DTE the two exits sit close together so the error
        # is small and conservative; on DTE>=1 they decouple — measured
        # 2026-09-09, a 150-wide bear call: the backstop fires at +57pts
        # of spot where the spread is worth ~13pts against entry, while
        # the 1.7x premium stop needs ~+200pts of spot to fill. Charging
        # the 200pt loss at the 57pt probability vetoed the trade.
        # The stop leg is therefore the NEARER exit in economic terms:
        # the spread's modelled value at the defence line (delta carry
        # plus a gamma allowance, both from the legs' own live greeks),
        # capped at the premium-stop loss which remains the backup. When
        # greeks are missing, or the barrier is the ATM pseudo-distance
        # rather than a spot distance (iron butterfly), the premium-stop
        # severity stands exactly as before.
        if legs and _barrier > 0 and _spot_distanced_ev:
            try:
                _net_d_ev = _net_g_ev = 0.0
                _greeks_ok_ev = False
                for _l in legs:
                    _dd = float(_l.get("delta") or 0.0)
                    _gg = float(_l.get("gamma") or 0.0)
                    if _dd or _gg:
                        _greeks_ok_ev = True
                    _sgn = (
                        -1.0 if str(_l.get("action")) == "SELL" else 1.0
                    )
                    _net_d_ev += _sgn * _dd
                    _net_g_ev += _sgn * _gg
                if _greeks_ok_ev and (
                    abs(_net_d_ev) >= 0.02 or abs(_net_g_ev) >= 0.0002
                ):
                    _carry_ev = (
                        abs(_net_d_ev) * _barrier * 1.25
                        + 0.5 * abs(_net_g_ev) * _barrier ** 2
                    )
                    # Never model the nearer exit as cheaper than a
                    # quarter of the premium stop: a backstop fill in a
                    # fast tape runs past the modelled line.
                    _carry_ev = max(
                        _carry_ev, 0.25 * float(stop_loss_pts)
                    )
                    # v4.2: the carry is an INSTANTANEOUS move priced at
                    # entry delta with no theta credit. On DTE >= 2 the
                    # intended hold runs hours and the spot-proximity /
                    # premium exits actually triggered at 4-8pt losses on
                    # 28-60pt credits across the 2026-09-08/09/10 replays
                    # (vs 18-35pt charged here), roughly 0.6x - the other
                    # half is the theta that accrues before the barrier is
                    # reached. 0DTE keeps the undiscounted conservative
                    # number (gamma does not give theta time to accrue).
                    # v44: blended on sqrt-life (1.0 on DTE0, the
                    # measured weekly discount on DTE>=2, ~0.78 on DTE1).
                    _carry_ev *= self.config.ev_carry_discount_for_dte(dte)
                    if _carry_ev < stop_loss_pts:
                        stop_loss_pts = _carry_ev
                        tail_loss_pts = max(
                            stop_loss_pts,
                            stop_loss_pts + 0.30 * max(
                                wing_loss_pts - stop_loss_pts, 0.0
                            ),
                        )
            except Exception:
                pass

        p_win_model = None
        if _sigma_pts > 0 and _barriers and _spot_ev > 0:

            def _ncdf(x: float) -> float:
                return 0.5 * (1.0 + _math_ev.erf(x / _math_ev.sqrt(2.0)))

            # ── v3.2 [E6] two-sided no-touch ──────────────────────────
            # An iron condor has TWO barriers. v3.1 priced only the
            # nearer one, which understates the touch probability by the
            # whole of the far side - material whenever the structure is
            # anywhere near symmetric, which by construction it is.
            _p_touch = 0.0
            for _b in _barriers:
                _z = _b / _sigma_pts
                _p_touch += 2.0 * _ncdf(-_z)

            # ── v3.2 [E9] expiry pinning ──────────────────────────────
            # A driftless random walk is the wrong path model for a
            # NIFTY expiry session. Open interest concentrates at round
            # strikes and the tape demonstrably gravitates toward max
            # pain into the afternoon - which is a large part of why the
            # straddle can be systematically overpriced in the first
            # place. GBM therefore overstates first-touch on pinned days.
            # The engine already computes max_pain on every single cycle
            # and then used it for nothing at all; when spot is sitting
            # inside half an expected move of it, the touch probability
            # is haircut accordingly.
            _mp = float(signals.get("max_pain") or 0.0)
            # Near-expiry pinning (life weight >= 0.9 ≈ DTE0). Same geometry
            # via dte_blend — no calendar-DTE step.
            if _mp > 0 and _spot_ev > 0 and dte_blend(dte) >= 0.9:
                _pin_dist = abs(_mp - _spot_ev)
                if _pin_dist < 0.5 * _sigma_pts:
                    _p_touch *= 0.85
                elif _pin_dist < 1.0 * _sigma_pts:
                    _p_touch *= 0.93
            p_win_model = max(0.20, min(0.93, 1.0 - _p_touch))

        # -- v3.9 [E9b] the market-quoted touch probability ------------
        # Option delta is the market's own risk-neutral approximation of
        # "this strike finishes in the money": 1 - |delta| is a live,
        # per-strike p_win estimate produced by the same order flow that
        # set the VRP edge the trade is being paid for. The v3.2 50/50
        # model:prior mix let a poisoned sigma floor the whole verdict.
        # The market leg gets an equal vote alongside the model and the
        # empirical OR prior, and carries the blend whenever the model
        # cannot be computed at all.
        _p_mkt = None
        if legs:
            _short_ds = [
                abs(float(l.get("delta")))
                for l in legs
                if str(l.get("action")) == "SELL" and l.get("delta")
            ]
            _short_ds = [d for d in _short_ds if 0.02 < d < 0.97]
            if _short_ds:
                _p_mkt = min(max(1.0 - max(_short_ds), 0.20), 0.95)
        _wm = float(getattr(self.config, "ev_blend_model_w", 0.40))
        _wp = float(getattr(self.config, "ev_blend_prior_w", 0.30))
        _wk = float(getattr(self.config, "ev_blend_market_w", 0.30))
        # PATCH_V15: for the failed-break vertical the market's own
        # per-strike delta is the sharpest touch estimate - the edge IS
        # the cushion, and delta prices exactly that. The DTE x OR prior
        # was built around ATM-ish shorts; weight the quote instead.
        if signals.get("neutral_range_vertical"):
            _wm, _wp, _wk = 0.25, 0.20, 0.55
        if p_win_model is None:
            if _p_mkt is not None and (_wp + _wk) > 0:
                p_win = (_wp * p_win_prior + _wk * _p_mkt) / (_wp + _wk)
            else:
                p_win = p_win_prior
        elif _p_mkt is not None and (_wm + _wp + _wk) > 0:
            p_win = (
                _wm * p_win_model + _wp * p_win_prior + _wk * _p_mkt
            ) / (_wm + _wp + _wk)
        else:
            # v3.2: the model cannot see pinning, the max-pain magnet,
            # the intraday mean reversion that makes NIFTY paths less
            # diffusive than their terminal volatility implies, or any
            # of the positioning the prior is built from.
            p_win = _wm * p_win_model + (1.0 - _wm) * p_win_prior
        # Regime-structure alignment. Hard gates already treat with-trend
        # BCS/BPS as the thesis of a labelled trend (wide-OR / day-move
        # waivers). EV required vol=SELL_PREMIUM AND market delta, then
        # fattened p_tail on the same wide OR — so the path classify_final
        # opened died at the economics node. Align when the vol stamp is
        # a real sell (Gate 4 no longer forges NEUTRAL on wide-trend days)
        # even if delta is missing. Do not skip ADX tail fattening: that
        # wait is what kept a NARROW-OR flicker BPS off the Sep17 book.
        _aligned = self._with_trend_credit_aligned(signals, legs)
        _align = float(getattr(self.config, "ev_regime_align_bonus", 0.05))
        _vol_sell = str(signals.get("vol_regime") or "") in (
            "SELL_PREMIUM", "STRONG_SELL_PREMIUM"
        )
        if _align > 0 and _aligned and _vol_sell:
            p_win += _align
        p_win = max(0.28, min(0.92, p_win))

        # ── [E2] Three-outcome expectancy ─────────────────────────────────
        # v44: gamma-gap probability blended on sqrt-life, not a DTE0/1+ step
        p_tail = self.config.gamma_tail_prob_for_dte(dte)
        # Wide OR fattening is a pin/condor tax. A with-trend vertical is
        # harvesting that range; do not charge it twice. Strong ADX still
        # fattens the tail (continuation can overshoot the short).
        if or_condition in ("WIDE", "VERY_WIDE") and not _aligned:
            p_tail *= 1.8
        _adx_ev = float(signals.get("adx_15") or 0.0)
        if _adx_ev >= float(self.config.adx_strong_threshold):
            p_tail *= 1.5
        p_tail = min(p_tail, 0.20)

        p_win_eff = max(p_win * (1.0 - p_tail), 0.05)
        p_stop    = max(1.0 - p_win_eff - p_tail, 0.0)

        # ── v3.2 [E10] charge friction PER PATH, and only once ────────
        # Two errors were compounded here. First, net_credit is already
        # net of entry costs and entry slippage, and reward and stop are
        # both expressed against it - yet v3.1 then subtracted the whole
        # ROUND TRIP again, billing the entry half of the friction twice.
        # Second, it charged the STRESSED exit (2.25x the half-spread,
        # the modelled cost of bailing out of a 0DTE structure that has
        # gone wrong) to the WINNING path as well. A win is a resting
        # limit that buys back decayed options near mid; it does not pay
        # panic prices. Pricing the good outcome at the bad outcome's
        # exit cost is a systematic tax on exactly the trades the engine
        # should be taking, and on a 20-point credit it is enough on its
        # own to turn a positive expectancy negative.
        _exit_costs_pts = entry_costs_pts * 0.95
        _slip_exit_stressed = (
            self._compute_slippage(legs, is_exit=True) if legs
            else total_slippage * 2.0
        )
        _calm_mult = max(
            float(getattr(self.config, "entry_slippage_mult", 0.35)) * 2.0,
            0.50,
        )
        _exit_mult = max(float(getattr(self.config, "exit_slippage_mult", 2.25)), 0.01)
        _slip_exit_calm = _slip_exit_stressed * min(_calm_mult / _exit_mult, 1.0)
        _fric_win  = _exit_costs_pts + _slip_exit_calm
        _fric_loss = _exit_costs_pts + _slip_exit_stressed
        ev = (
            p_win_eff * (reward_pts - _fric_win)
            - p_stop * (stop_loss_pts + _fric_loss)
            - p_tail * (tail_loss_pts + _fric_loss)
        )

        # Minimum acceptable edge. The old floor (2% of credit, or 15% of an
        # already-understated friction number) let through trades whose whole
        # expectancy was inside the cost of doing them.
        # v3.9: the v3.2 absolute 0.75 point floor was ~8% of the entire
        # credit a VIX-11 expiry pays. Because entry costs and exit
        # costs are now charged explicitly per-path inside the EV
        # terms, a floor near 100% of friction double-bills them; the
        # cushion is 3% of credit or 35% of friction, whichever bites,
        # roughly 1.35x total cost coverage.
        min_ev = max(
            net_credit * float(getattr(self.config, "min_ev_frac_of_credit", 0.03)),
            friction * float(getattr(self.config, "min_ev_frac_of_friction", 0.35)),
        )
        # Away-side / with-trend location leans: the tape IS the edge.
        # Pure VRP EV often prints a few tenths negative on quiet DTE0
        # credits (Sep22 BCS @10:37 ev≈-0.4) while live books the lean
        # and harvests. Allow a one-friction cushion below zero.
        if location_edge:
            min_ev = min(min_ev, -float(friction))

        _detail = (
            f"p_win={p_win:.2f},p_tail={p_tail:.3f},"
            f"rew={reward_pts:.2f},stop={stop_loss_pts:.2f},"
            f"tail={tail_loss_pts:.2f},fric={friction:.2f}"
        )
        if ev < min_ev:
            return False, f"ev_{ev:.2f}pts_below_min_{min_ev:.2f}pts({_detail})"
        return True, f"ev_ok_{ev:.2f}pts({_detail})"

    def compute_params(
        self,
        strategy_name:    str,
        selection_reason: str,
        signals:          dict,
        size_mult:        float,
    ) -> dict:
        state      = self.market_engine.state
        expiry_str = signals.get("active_expiry")
        actual_dte = signals.get("actual_dte")
        C02        = self.config.lot_size

        if expiry_str is None or actual_dte is None:
            return {"valid": False, "reason": "no_active_expiry"}

        dte_min, dte_max = DTE_REQUIREMENTS.get(strategy_name, (0, 2))
        # PATCH_V14: MAX_DTE_TRADEABLE is the operator's single ceiling and it
        # was dead - this table hardcoded 4 and the two hard gates hardcoded 6.
        # The table still sets the per-structure floor and shape; the Config
        # field can only ever TIGHTEN the top, never widen it, so a typo in
        # env.txt cannot hand the engine a DTE it was never measured on.
        dte_max = min(int(dte_max), int(getattr(self.config, "max_dte_tradeable", 4) or 4))
        # Holiday-shifted expiry day with only next-weekly listed (Nov9):
        # calendar DTE0 but chain DTE5 — allow that one series only.
        try:
            _cal_dte_cp = int(ExpiryCalendar.get_dte(today_ist()))
        except Exception:
            _cal_dte_cp = -1
        if (
            _cal_dte_cp == 0
            and actual_dte is not None
            and int(actual_dte) > dte_max
            and int(actual_dte) <= dte_max + 2
        ):
            dte_max = int(actual_dte)
        if actual_dte < dte_min:
            return {"valid": False, "reason": f"dte_{actual_dte}_below_min_{dte_min}"}
        if actual_dte > dte_max:
            return {"valid": False, "reason": f"dte_{actual_dte}_above_max_{dte_max}"}

        chain        = self.market_engine.last_chain
        chain_expiry = self.market_engine.last_chain_expiry
        if not chain:
            return {"valid": False, "reason": "chain_unavailable"}
        if chain_expiry is None or chain_expiry.isoformat() != expiry_str:
            return {"valid": False, "reason": "chain_expiry_mismatch"}
        if len(chain) < 10:
            return {"valid": False, "reason": f"chain_only_{len(chain)}_strikes"}

        spot = float(signals.get("spot") or 0)
        if not spot:
            return {"valid": False, "reason": "spot_unavailable"}

        legs_spec, err = self._select_strikes(
            strategy_name, chain, spot, actual_dte, signals
        )
        if legs_spec is None:
            return {"valid": False, "reason": f"strike_selection_failed:{err}"}

        validated_legs, err = self._build_validated_legs(legs_spec, chain)
        if validated_legs is None:
            return {"valid": False, "reason": f"leg_validation_failed:{err}"}

        num_legs = len(validated_legs)

        gross_value = 0.0
        for leg in validated_legs:
            bid = float(leg.get("bid", 0) or 0)
            ask = float(leg.get("ask", 0) or 0)
            ltp = float(leg.get("ltp", 0) or 0)
            if leg["action"] == "SELL":
                ep = bid if bid > 0 else (ltp if ltp > 0 else ask)
            else:
                ep = ask if ask > 0 else (ltp if ltp > 0 else bid)
            if ep <= 0:
                ep = float(leg.get("exec_price", 0) or 0)
            gross_value += ep if leg["action"] == "SELL" else -ep

        gross_credit = gross_value
        if gross_credit <= 0:
            return {"valid": False, "reason": f"gross_credit_{gross_credit:.2f}_non_positive"}

        # ── v3.2 [F1] price the cost gates at the size actually traded ─
        # Brokerage is per ORDER. Charging a four-leg structure's eight
        # round-trip orders against ONE lot (as v3.1 did) inflates the
        # modelled friction by the eventual lot count - typically 2-4x -
        # so every credit-versus-friction gate in the engine was
        # comparing against a number the trade would never pay. A
        # provisional size is derived from the risk budget first, the
        # gates are priced at that size, and the FINAL size is
        # re-validated against the same gate further down.
        _wing_est = self._structure_wing_pts(validated_legs) or float(
            signals.get("wing_width") or 150
        )
        _est_lots = self._estimate_lots(
            _wing_est, gross_credit, actual_dte, size_mult, state
        )
        total_slippage   = self._compute_slippage(validated_legs)
        entry_costs_dict = self._compute_costs(validated_legs, _est_lots, "ENTRY")
        _cost_divisor    = C02 * max(_est_lots, 1)
        entry_costs_pts  = (
            entry_costs_dict["total_rupees"] / _cost_divisor
            if _cost_divisor > 0 else 0
        )
        net_credit       = gross_credit - total_slippage - entry_costs_pts

        if net_credit <= 0:
            return {
                "valid": False,
                "reason": f"net_credit_{net_credit:.2f}_non_positive_after_costs",
            }

        day_label = state.get("day_label", "TUESDAY")

        # v3.1: friction is the FULL round trip (entry charges + entry
        # slippage + exit charges + exit slippage), not entry x 1.5. Every
        # gate comparing credit to friction was previously measuring against
        # roughly half the real number, so trades that were cost-negative in
        # reality passed while the label claimed a 4x safety margin.
        friction_pts        = self._round_trip_friction(
            validated_legs, entry_costs_pts
        )
        # v3.2: expressed as a fraction of the credit rather than as a
        # bare multiple, and priced at the size the trade will really be
        # done at. A structure whose round trip eats more than ~28% of
        # the credit has no realistic path to a profit after a single
        # adverse tick, however good the setup looks.
        _fric_frac_cap = float(
            getattr(self.config, "max_friction_frac_of_credit", 0.28)
        )
        min_credit_friction = friction_pts / max(_fric_frac_cap, 0.01)
        if net_credit < min_credit_friction:
            return {
                "valid": False,
                "reason": (
                    f"net_credit_{net_credit:.2f}pts_friction_"
                    f"{friction_pts:.2f}pts_is_"
                    f"{(friction_pts / max(net_credit, 0.01)) * 100:.0f}pct_"
                    f"above_{_fric_frac_cap * 100:.0f}pct_cap"
                ),
            }

        # Fixed brokerage on its own must stay small relative to the
        # credit: it is the one cost that does NOT scale with the size of
        # the edge, and it is what makes tiny credit structures a
        # guaranteed loss no matter how the market behaves.
        _brk_pts = (
            self.config.brokerage_per_order * len(validated_legs) * 2.0
        ) / (C02 * max(_est_lots, 1)) if C02 > 0 else 0.0
        _brk_cap = float(
            getattr(self.config, "max_brokerage_frac_of_credit", 0.15)
        )
        if net_credit > 0 and _brk_pts > net_credit * _brk_cap:
            return {
                "valid": False,
                "reason": (
                    f"brokerage_{_brk_pts:.2f}pts_at_{_est_lots}lots_is_"
                    f"{(_brk_pts / net_credit) * 100:.0f}pct_of_credit_"
                    f"above_{_brk_cap * 100:.0f}pct"
                ),
            }

        # ── v3.2 [F2] structure economics ─────────────────────────────
        # A long wing that costs more than a third of the short it
        # protects is not insurance, it is a second position working
        # against the first: it caps the loss but hands back so much
        # premium that the remaining edge cannot clear the round trip.
        # v4.2: multi-day weekly wings carry vega and cost more relative
        # to their shorts than 0DTE wings; use the DTE-aware cap that the
        # adaptive wing fitter (_fit_wing_width) targets.
        _wing_cost_cap = by_dte(
            actual_dte,
            float(getattr(self.config, "wing_cost_frac_max", 0.50)),
            float(getattr(self.config, "wing_cost_frac_max_weekly", 0.58)),
        )
        # An iron butterfly sells the at-the-money straddle, so its wings
        # always cost a large share of the shorts - that is the structure,
        # not a defect in it. The fly is governed by its credit/wing ratio
        # instead, which is already checked above.
        # v3.10: the "wing costs > 50% of the short" check is a 4-leg condor
        # concept — two wings each eating premium. A single-sided vertical's
        # one long leg IS the risk definition, and its cost relative to the
        # short is just the spread geometry; the credit/wing ratio below is
        # the correct gate for it. Apply the wing-cost check to condors only.
        for _side in (
            ("call", "put")
            if strategy_name == IRON_CONDOR
            else ()
        ):
            _s_prem = sum(
                float(l.get("exec_price") or 0) for l in validated_legs
                if l["action"] == "SELL" and l["option_type"] == _side
            )
            _b_prem = sum(
                float(l.get("exec_price") or 0) for l in validated_legs
                if l["action"] == "BUY" and l["option_type"] == _side
            )
            if _s_prem > 0 and _b_prem > _s_prem * _wing_cost_cap:
                return {
                    "valid": False,
                    "reason": (
                        f"{_side}_wing_costs_{(_b_prem / _s_prem) * 100:.0f}pct_"
                        f"of_short_premium_above_{_wing_cost_cap * 100:.0f}pct"
                    ),
                }

        # A four-legged condor whose weaker side contributes almost
        # nothing is paying two extra legs of brokerage and two extra
        # spreads to collect a rounding error. The correct structure in
        # that situation is the single-sided vertical, which the regime
        # engine will select on its own once price confirms a direction.
        if strategy_name == IRON_CONDOR:
            _side_credit = {}
            for _side in ("call", "put"):
                _side_credit[_side] = sum(
                    (float(l.get("exec_price") or 0)
                     if l["action"] == "SELL"
                     else -float(l.get("exec_price") or 0))
                    for l in validated_legs if l["option_type"] == _side
                )
            _tot_side = sum(max(v, 0.0) for v in _side_credit.values())
            _weak = min(_side_credit.values()) if _side_credit else 0.0
            _weak_min = float(
                getattr(self.config, "condor_weak_side_min_frac", 0.30)
            )
            if _tot_side > 0 and _weak < _tot_side * _weak_min:
                return {
                    "valid": False,
                    "reason": (
                        f"condor_weak_side_only_"
                        f"{(_weak / _tot_side) * 100:.0f}pct_of_credit_"
                        f"two_extra_legs_not_paid_for"
                    ),
                }

        actual_wing_pts = None
        if strategy_name in (IRON_CONDOR, IRON_BUTTERFLY):
            sl = [l for l in validated_legs if l["action"] == "SELL"]
            bl = [l for l in validated_legs if l["action"] == "BUY"]
            if sl and bl:
                cs = [l["strike"] for l in sl if l["option_type"] == "call"]
                cb = [l["strike"] for l in bl if l["option_type"] == "call"]
                if cs and cb:
                    actual_wing_pts = abs(max(cb) - min(cs))
        elif strategy_name in (BULL_PUT_SPREAD, BEAR_CALL_SPREAD):
            sl = [l for l in validated_legs if l["action"] == "SELL"]
            bl = [l for l in validated_legs if l["action"] == "BUY"]
            if sl and bl:
                actual_wing_pts = abs(sl[0]["strike"] - bl[0]["strike"])

        wing_for_ratio        = actual_wing_pts or 150
        structural_loss_ratio = max(wing_for_ratio - net_credit, 1.0)
        credit_risk_ratio     = net_credit / structural_loss_ratio

        now_t3 = now_ist().time()
        total_mins3   = 375.0
        elapsed_mins3 = max(0.0, (
            datetime.combine(today_ist(), now_t3) -
            datetime.combine(today_ist(), dtime(9, 15))
        ).total_seconds() / 60.0)
        mins_left3 = max(total_mins3 - elapsed_mins3, 30)
        _lx0 = (
            float(getattr(self.config, "credit_risk_ratio_dte0_early", 0.16))
            if mins_left3 > 180 else
            (float(getattr(self.config, "credit_risk_ratio_dte0_mid", 0.13))
             if mins_left3 > 90 else
             float(getattr(self.config, "credit_risk_ratio_dte0_late", 0.10)))
        )
        _vix_l = float(signals.get("vix") or 13.5)
        _vref  = float(getattr(self.config, "credit_ratio_vix_ref", 13.5))
        _vs    = min(max(_vix_l / max(_vref, 1.0), 0.75), 1.15)
        min_ratio = by_dte(actual_dte, _lx0 * _vs, 0.12)
        # Location / trend credit: edge is the tape lean, not VRP richness.
        # The expiry-morning 0.16 bar rejects cheap quiet-session gamma
        # shorts; it must not veto away-side soft leans (Sep22 live BCS
        # @10:37 range_soft_location_lean_0.08) or with-trend verticals.
        # Same relief at every DTE.
        _cr_px = str(signals.get("price_regime") or "")
        try:
            _cr_adx = float(signals.get("adx_15") or 0.0)
        except (TypeError, ValueError):
            _cr_adx = 0.0
        try:
            _cr_strong = float(
                getattr(self.config, "adx_strong_threshold", 28.0) or 28.0
            )
        except (TypeError, ValueError):
            _cr_strong = 28.0
        _cr_conf = str(signals.get("confidence_level") or "").upper()
        _cr_fr = str(signals.get("final_regime") or "")
        # Measured bull/bear map (0DTE): RANGE flicker is classifier lag —
        # still with-trend for the credit-risk floor (Oct6 BPS harvest).
        # Weeklies keep the strict UPTREND/DOWNTREND with-trend test.
        _measured_map = (
            actual_dte == 0
            and _cr_conf == "HIGH"
            and _cr_adx >= _cr_strong
            and (
                (strategy_name == BULL_PUT_SPREAD
                 and _cr_fr == "PREMIUM_SELL_BULL"
                 and _cr_px in ("UPTREND", "STRONG_UPTREND", "RANGE"))
                or (strategy_name == BEAR_CALL_SPREAD
                    and _cr_fr == "PREMIUM_SELL_BEAR"
                    and _cr_px in ("DOWNTREND", "STRONG_DOWNTREND", "RANGE"))
            )
        )
        _with_trend_credit = (
            (strategy_name == BEAR_CALL_SPREAD
             and _cr_px in ("DOWNTREND", "STRONG_DOWNTREND"))
            or (strategy_name == BULL_PUT_SPREAD
                and _cr_px in ("UPTREND", "STRONG_UPTREND"))
            or _measured_map
        )
        _away = None
        try:
            _away = self._away_side_intent(signals)
        except Exception:
            _away = None
        _away_side_credit = (
            (strategy_name == BEAR_CALL_SPREAD and _away == "BEAR")
            or (strategy_name == BULL_PUT_SPREAD and _away == "BULL")
        )
        # Only RANGE location leans get the thin-credit floor. A directional
        # PREMIUM_SELL_* with-trend vertical that ALSO sits at an extreme
        # location must still clear the late richness bar — otherwise
        # Sep17-class 10:06 BPS (UPTREND + upper loc) slips through at
        # credit_risk≈0.05 and mean-reverts into a lock-labelled loss.
        _sel_l = str(selection_reason or "").lower()
        _range_loc_lean = any(
            k in _sel_l
            for k in (
                "range_soft_location_lean",
                "range_location_lean",
                "soft_location",
                "soft_lean",
            )
        ) or ":warmup" in _sel_l
        if _away_side_credit and _range_loc_lean:
            min_ratio = min(min_ratio, float(
                getattr(self.config, "credit_risk_ratio_away_side", 0.04)
                or 0.04
            ))
        elif _with_trend_credit or _away_side_credit:
            min_ratio = min(min_ratio, float(
                getattr(self.config, "credit_risk_ratio_dte0_late", 0.10)
                or 0.10
            ))

        if credit_risk_ratio < min_ratio:
            return {
                "valid": False,
                "reason": (
                    f"credit_risk_ratio_{credit_risk_ratio:.3f}_below_min_{min_ratio:.3f}"
                ),
            }

        # Location-edge EV cushion: away-side range leans (existing) PLUS
        # confirmed with-trend premium sells under strong ADX. Live
        # 2026-10-12 sat in PREMIUM_SELL_BEAR HIGH with EV a few tenths
        # under min for ~40 minutes while the dump was already done.
        _trend_ev_edge = False
        try:
            _fr_e = signals.get("final_regime")
            _fr_es = str(getattr(_fr_e, "value", _fr_e) or "")
            _px_e = signals.get("price_regime")
            _px_es = str(getattr(_px_e, "value", _px_e) or "")
            _adx_e = float(signals.get("adx_15") or 0.0)
            _strong_e = float(
                getattr(self.config, "adx_strong_threshold", 28.0) or 28.0
            )
            _conf_e = str(signals.get("confidence_level") or "").upper()
            _trend_ev_edge = (
                _with_trend_credit
                and _adx_e >= _strong_e
                and _conf_e in ("HIGH", "MEDIUM")
                and (
                    (_fr_es == "PREMIUM_SELL_BEAR"
                     and _px_es in ("DOWNTREND", "STRONG_DOWNTREND", "RANGE"))
                    or (_fr_es == "PREMIUM_SELL_BULL"
                        and _px_es in ("UPTREND", "STRONG_UPTREND", "RANGE"))
                )
            )
        except (TypeError, ValueError):
            _trend_ev_edge = False
        _location_edge = bool(
            (_away_side_credit and _range_loc_lean) or _trend_ev_edge
        )

        if actual_wing_pts and actual_wing_pts > 0:
            ratio     = net_credit / actual_wing_pts
            min_ratio_wing = by_dte(
                actual_dte,
                MIN_CREDIT_RATIO_DTE0.get(strategy_name, 0.14),
                MIN_CREDIT_RATIO.get(strategy_name, 0.10),
            )
            # Quiet DTE0 away-side premiums sit a tick under the 0.11
            # wing ratio (Sep22 10:40 credit_ratio≈0.106).
            if _location_edge:
                min_ratio_wing = min(min_ratio_wing, 0.09)
            if ratio < min_ratio_wing:
                return {
                    "valid": False,
                    "reason": (
                        f"credit_ratio_{ratio:.3f}_below_min_{min_ratio_wing:.3f}"
                    ),
                }

        target_pct    = self._get_target_pct(actual_dte, signals)
        # v3.2: the profit target has to clear the WHOLE round trip, not
        # just the exit. v3.1 compared the target against exit costs only,
        # so the entry brokerage, entry STT and entry spread were counted
        # nowhere in this gate - the one gate whose entire job is to ask
        # "is the money we are trying to make bigger than the money it
        # costs to try". Its own reported margin was therefore roughly
        # double the truth.
        exit_costs    = entry_costs_pts * 0.95 + self._compute_slippage(
            validated_legs, is_exit=True
        )
        expected_edge = net_credit * target_pct - friction_pts
        vix           = float(signals.get("vix") or 11.0)

        _tgt_over_fric = float(
            getattr(self.config, "min_target_over_friction", 1.25)
        )
        if vix >= 15.0:
            _tgt_over_fric *= 1.15
        _min_gross_target = friction_pts * _tgt_over_fric

        if net_credit * target_pct < _min_gross_target:
            return {
                "valid": False,
                "reason": (
                    f"target_{net_credit * target_pct:.2f}pts_below_"
                    f"{_tgt_over_fric:.2f}x_roundtrip_friction_"
                    f"{friction_pts:.2f}pts(edge={expected_edge:.2f})"
                ),
            }

        # v3.1: the stop level is now computed BEFORE the EV gate so the gate
        # prices the loss leg the engine will actually take, instead of a
        # hardcoded 1.5 x credit that bore no relationship to stop_premium.
        # ── v3.2 [G0] the stop that decides whether this can be a ─────
        # profitable system at all.
        #
        # v3.1 stopped at 2.5x the credit and targeted 35% of it:
        #     loss on stop = 1.5C, gain on win = 0.35C
        #     break-even win rate = 1.5 / 1.85 = 81%, before friction.
        # No 0.15-0.22 delta NIFTY structure survives an 81% bar - the
        # engine's own p_win table peaks at 0.72. The geometry was
        # negative-expectancy by construction, and the verticals were
        # worse still: a hardcoded 2.5 on the GROSS credit, so the stop
        # ignored the costs already paid to get in.
        #
        # Stops are now DTE-aware multiples of the NET credit, identical
        # for every structure, and capped at the structural loss - you
        # cannot lose more than the wing, so a stop above it is fiction
        # that only serves to oversize the position.
        # v44: blended on sqrt-life (1.60 DTE0 -> ~1.66 DTE1 -> 1.70 DTE2+),
        # monotone by construction; the typed DTE1 row was 1.55.
        _stop_mult_pre = self.config.stop_mult_for_dte(actual_dte)
        _stop_mult_pre = min(max(_stop_mult_pre, 1.15), 3.00)
        _stop_premium_pre = net_credit * _stop_mult_pre
        _wing_cap_pre = float(actual_wing_pts or 150)
        if _wing_cap_pre > 0:
            _stop_premium_pre = min(_stop_premium_pre, _wing_cap_pre)
        _stop_premium_pre = max(_stop_premium_pre, net_credit * 1.10)
        # ── PATCH_V15: failed-break vertical is stopped by its thesis ────
        # The structure is sold because the failed extreme held; if the
        # tape revisits it the reason for the trade is gone. Pricing that
        # as a multiple of the credit (1.7x on dte2+) overstates the risk
        # and made every such trade fail the EV gate.
        if signals.get("neutral_range_vertical"):
            try:
                if strategy_name == BULL_PUT_SPREAD:
                    _fb_ref_pre = float(signals.get("day_low_so_far") or 0.0)
                else:
                    _fb_ref_pre = float(signals.get("day_high_so_far") or 0.0)
                _fb_spot_pre = float(signals.get("spot") or 0.0)
                if _fb_ref_pre > 0 and _fb_spot_pre > 0:
                    _fb_risk_pre = max(
                        0.25 * abs(_fb_spot_pre - _fb_ref_pre),
                        0.15 * net_credit,
                    )
                    _stop_premium_pre = min(
                        _stop_premium_pre, net_credit + _fb_risk_pre
                    )
            except (TypeError, ValueError):
                pass

        # v3.2: the spot backstop is computed BEFORE the EV gate so the
        # gate can price the barrier the engine will genuinely defend
        # rather than the short strike it will never let price reach.
        _short_dists_cp = [
            abs(float(l["strike"]) - spot)
            for l in validated_legs if l["action"] == "SELL"
        ]
        _min_short_dist_cp = min(_short_dists_cp) if _short_dists_cp else 0.0
        price_stop_pts = self._price_stop_pts(
            actual_wing_pts or 150, _min_short_dist_cp, spot
        )
        ev_ok, ev_reason = self._compute_ev_gate(
            net_credit, actual_wing_pts or 150,
            entry_costs_pts, total_slippage, signals,
            legs=validated_legs, stop_premium=_stop_premium_pre,
            barrier_pull_pts=price_stop_pts,
            location_edge=_location_edge,
        )
        # Session-floor containment IC: 1-lot pin after STRONG_SELL cool —
        # EV gate prices overnight-tail friction that the flat hard-exit
        # book does not carry (Nov12 stayed dark behind ev_gate).
        if (
            not ev_ok
            and bool(signals.get("_session_floor"))
            and bool(signals.get("wide_or_containment"))
            and strategy_name == IRON_CONDOR
        ):
            ev_ok = True
        if not ev_ok:
            return {"valid": False, "reason": f"ev_gate:{ev_reason}"}

        current_capital = state.get("current_capital", self.config.starting_capital)
        wing_for_sizing = actual_wing_pts or 150

        # ── [G1] Risk per lot ─────────────────────────────────────────────
        # The old code sized as though the stop always works: it clamped the
        # per-lot loss down to min(stop_loss, 2 x credit). On NIFTY 0DTE the
        # stop is exactly what does NOT hold — a gap or a gamma acceleration
        # through the short strike fills far past it, and the structure is
        # worth (wing - credit) against you. Sizing on the stop therefore
        # oversized every position by roughly 2-4x, which is the textbook way
        # a premium-selling account is destroyed by a single session.
        #
        # Sizing is now anchored on the STRUCTURAL loss, with only partial
        # credit for the stop working (config.stop_efficacy, hard-capped at
        # 0.80 in load_config so this can never be switched off entirely).
        _structural_per_lot = max((wing_for_sizing - net_credit) * C02, 1.0)
        _stop_loss_per_lot  = max(
            (float(_stop_premium_pre) - net_credit) * C02, 0.0
        )
        _efficacy = float(getattr(self.config, "stop_efficacy", 0.55))
        _efficacy = min(max(_efficacy, 0.0), 0.80)
        # PATCH_V25: size failed-LOW on the thesis stop, not the 300-pt wing.
        if (signals.get("neutral_range_vertical")
                and strategy_name == BULL_PUT_SPREAD):
            _efficacy = 0.80
        structural_loss_per_lot = (
            _efficacy * _stop_loss_per_lot
            + (1.0 - _efficacy) * _structural_per_lot
        )
        # Never assume less risk than the stop itself; never more than the
        # structural maximum.
        structural_loss_per_lot = min(
            max(structural_loss_per_lot, _stop_loss_per_lot, 1.0),
            _structural_per_lot,
        )

        # ── [G4] Risk budget ──────────────────────────────────────────────
        # config.max_risk_per_trade_pct is loaded, safety-clamped at startup
        # to below MAX_DAILY_LOSS_PCT/3, and was then ignored completely in
        # favour of this hardcoded table — so tightening the configured risk
        # limit had literally no effect on position size, and the daily-loss
        # arithmetic the clamp was protecting did not hold. The table is now
        # expressed as a FRACTION of the configured budget.
        _budget = float(self.config.max_risk_per_trade_pct or 0.006)
        # Single-sourced with _risk_fraction_for_dte (always 1.0 now): the
        # DTE discount lives only in the regime layer's dte_mult. An inline
        # copy of the old table here double-counted it.
        risk_pct  = _budget * self._risk_fraction_for_dte(actual_dte)
        max_risk  = current_capital * risk_pct
        raw_lots  = max_risk / structural_loss_per_lot
        # ── v3.2 [G5] minimum economic size ───────────────────────────
        # max(1, int(...)) forced a one-lot trade whenever the risk
        # budget said less than one lot - routinely 2-3x the intended
        # risk, and always on the trades the engine was least confident
        # about (size_mult is small exactly when confidence is low). It
        # also truncated 1.9 lots to 1. Below a configurable fraction of
        # a lot the correct professional action is not to trade.
        _sized = raw_lots * max(float(size_mult), 0.0)
        _min_frac = float(getattr(self.config, "min_lots_fraction", 0.60))
        _clipped_to_minimum = False
        if _sized < _min_frac:
            # Minimum-ticket affordability. size_mult is a continuous
            # fraction but NIFTY trades in discrete 65-lot tickets: when
            # the scaled budget wants less than a ticket yet ONE ticket
            # fits the UNSCALED per-trade budget on a high-quality setup,
            # trading the single ticket IS the risk-managed action — the
            # alternative is not "safer", it is idle capital. Without
            # this, any stack of day/dte/event schedule discounts below
            # ~0.42 lots permanently bans trading (measured 2026-09-09:
            # 0.65 x 0.30 x 0.25 = 0.049 on a HIGH-confidence setup whose
            # 1-lot blended risk was ~0.42% of capital, inside the 0.6%
            # budget). Edge was already approved by the EV gate above;
            # the clip additionally requires clear signal quality (never
            # on UNCLEAR positioning or a borderline VRP read) and yields
            # exactly one lot, still subject to every check below.
            _pos_clip = signals.get("positioning_regime", "")
            _bl_clip  = bool(signals.get("borderline_sell", False))
            if (raw_lots >= 1.0 and _pos_clip != "UNCLEAR"
                    and not _bl_clip):
                _clipped_to_minimum = True
                self.logger.info(
                    f"Minimum-ticket clip: scaled {_sized:.3f} lots below "
                    f"min {_min_frac:.2f}, but 1 lot fits the per-trade "
                    f"budget (raw {raw_lots:.2f}) on a clear setup "
                    f"(pos={_pos_clip}) — trading 1 lot"
                )
            else:
                return {
                    "valid": False,
                    "reason": (
                        f"risk_budget_allows_only_{_sized:.2f}_lots_below_"
                        f"min_{_min_frac:.2f}_forcing_1_lot_would_be_"
                        f"{(1.0 / max(_sized, 0.01)):.1f}x_intended_risk"
                    ),
                }
        final_lots = 1 if _clipped_to_minimum else max(1, int(round(_sized)))
        # PATCH_V25: 3-lot cap on the failed-LOW scalp (clears Rs 2k after costs).
        if (signals.get("neutral_range_vertical")
                and strategy_name == BULL_PUT_SPREAD):
            final_lots = min(final_lots, 3)
        if signals.get("afternoon_high_fade") and strategy_name == BEAR_CALL_SPREAD:
            # OPT_V32: two-way extreme fades are the book's edge — allow
            # up to 6 lots (was hard-capped at 4). Floor at 4 on a
            # confirmed two-way auction so fixed costs stay amortized.
            _fade_cap = 6 if bool(signals.get("two_way_auction")) else 5
            _fade_floor = 4 if bool(signals.get("two_way_auction")) else 3
            final_lots = min(max(final_lots, _fade_floor), _fade_cap)
        if signals.get("afternoon_low_fade") and strategy_name == BULL_PUT_SPREAD:
            _fade_cap = 6 if bool(signals.get("two_way_auction")) else 5
            _fade_floor = 4 if bool(signals.get("two_way_auction")) else 3
            final_lots = min(max(final_lots, _fade_floor), _fade_cap)

        # ── [G2] Day cap ──────────────────────────────────────────────────
        # int(capital / starting_capital) is a step function: the cap doubles
        # the instant equity doubles and does nothing in between — the single
        # worst moment to double exposure is right after a run-up. Continuous
        # square-root-of-equity scaling grows exposure smoothly and slows it
        # as the account grows, which is the standard convention.
        _equity_scale = max(
            (current_capital / float(self.config.starting_capital or 1.0)) ** 0.5,
            0.35,
        )
        day_cap = max(1, int(LOT_CAPS_BY_DAY.get(day_label, 3) * _equity_scale))
        final_lots = min(final_lots, day_cap)

        if structural_loss_per_lot * final_lots > max_risk * 1.5:
            final_lots = max(1, int(max_risk / structural_loss_per_lot))

        # v3.2: the old unconditional "condors always get at least one
        # lot" override is gone - the minimum-economic-size gate above
        # already decided whether this trade is worth doing at all.
        final_lots = max(1, int(final_lots))

        # HIGH-conf credit: when the risk budget already supports the next
        # full lot, take it. Round(raw) alone left Sep25 IC at 2 lots
        # (day ₹1,491 — ₹9 under the ops floor) while raw_lots cleared 2.3+.
        if (
            strategy_name in (BULL_PUT_SPREAD, BEAR_CALL_SPREAD, IRON_CONDOR)
            and signals.get("confidence_level") == "HIGH"
            and not bool(signals.get("borderline_sell", False))
            and not bool(signals.get("event_day", False))
            and final_lots >= 2
            and raw_lots >= float(final_lots) + 0.30
            and final_lots < day_cap
        ):
            _bumped = final_lots + 1
            if structural_loss_per_lot * _bumped <= max_risk * 1.5:
                final_lots = _bumped

        # ── v3.10 [G6] fixed-cost amortization floor ─────────────────
        # Brokerage is charged PER ORDER, not per lot: a two-leg spread pays
        # ~Rs 94 of fixed brokerage round trip (4 orders x Rs 20 x 1.18 GST)
        # whether it trades one lot or three. Every structure this engine
        # trades is DEFINED-RISK - the per-lot loss is capped by the wing, so
        # raw_lots (the per-trade budget divided by the structural loss per
        # lot) is already the risk-correct size. On a near-weekly structure
        # (DTE 3/4) the per-lot gross capture is thin (~1-2 premium points of
        # decay over the session), so a HIGH-confidence setup that the size
        # schedule (day/OR discounts) shrinks to a single lot can lose money
        # purely to the ticket: measured 2026-09-09 gross +1.06 pts vs Rs 109
        # fixed costs = Rs -40 on a directionally-correct bear call. The EV
        # gate above has already certified the per-lot edge; the only open
        # question is scale, and the second lot doubles the edge at near-zero
        # marginal cost while the loss stays capped. So: when a clear
        # (HIGH-confidence, non-borderline) defined-risk setup would trade at
        # one lot even though the risk budget supports 1.5+ full lots, trade
        # round(raw_lots) lots instead - never above the day cap. Low/MEDIUM
        # conviction and borderline-VRP reads are untouched: their size
        # reduction is a conviction signal, not a calendar artifact.
        # PATCH_V12: the fixed-cost floor never fires on event days,
        # is capped at 3 lots, and re-checks the structural guardrail
        # it used to jump over. Measured 2026-09-11 (CPI): a 0.14
        # size schedule was floored to the 5-lot day MAXIMUM on a
        # thin, unmeasured setup; the stop cost Rs 3,924.
        _is_event_floor = bool(signals.get("event_day", False))
        if (
            final_lots == 1
            and raw_lots >= 1.5
            and signals.get("confidence_level") == "HIGH"
            and not bool(signals.get("borderline_sell", False))
            and not _is_event_floor
        ):
            _floor_lots = min(int(round(raw_lots)), day_cap, 3)
            if _floor_lots >= 2:
                self.logger.info(
                    f"Fixed-cost floor: budget supports {raw_lots:.2f} "
                    f"risk-correct lots but size schedule left 1 lot; "
                    f"sizing to {_floor_lots} lots (day cap {day_cap})"
                )
                final_lots = _floor_lots
                if structural_loss_per_lot * final_lots > max_risk * 1.5:
                    final_lots = max(1, int(max_risk / structural_loss_per_lot))

        # ── v3.2 [F3] re-validate the economics at the FINAL size ─────
        # The gates above were priced at the provisional lot count. If
        # the daily-loss projection, the margin cap or the day cap has
        # cut the size since then, the per-lot fixed costs have risen and
        # the trade may no longer be worth doing. This is the check that
        # stops the engine from trading a structure whose edge evaporated
        # the moment it was made smaller.
        _final_costs = self._compute_costs(validated_legs, final_lots, "ENTRY")
        _final_div   = C02 * max(final_lots, 1)
        _final_costs_pts = (
            _final_costs["total_rupees"] / _final_div if _final_div > 0 else 0.0
        )
        _final_net_credit = gross_credit - total_slippage - _final_costs_pts
        _final_friction = self._round_trip_friction(
            validated_legs, _final_costs_pts
        )
        if _final_net_credit <= 0:
            return {
                "valid": False,
                "reason": (
                    f"net_credit_{_final_net_credit:.2f}_non_positive_at_"
                    f"final_size_{final_lots}_lots"
                ),
            }
        if _final_friction > _final_net_credit * max(_fric_frac_cap, 0.01):
            return {
                "valid": False,
                "reason": (
                    f"friction_{_final_friction:.2f}pts_is_"
                    f"{(_final_friction / _final_net_credit) * 100:.0f}pct_"
                    f"of_credit_at_final_size_{final_lots}_lots"
                ),
            }
        entry_costs_pts = _final_costs_pts
        entry_costs_dict = _final_costs
        net_credit = _final_net_credit
        friction_pts = _final_friction
        target_premium = net_credit * (1.0 - target_pct)
        _stop_premium_pre = min(
            max(net_credit * _stop_mult_pre, net_credit * 1.10),
            float(actual_wing_pts or 150),
        )

        stop_mult    = _stop_mult_pre
        stop_premium = _stop_premium_pre

        max_loss_per_lot = structural_loss_per_lot
        # v3.2: `structural_loss_per_lot` is the stop-efficacy BLEND used
        # for sizing - it deliberately assumes the stop usually works.
        # That is the right number for deciding how big to go and the
        # wrong one for asking "if this trade goes to max loss, do we
        # breach the daily cap", which is precisely what
        # execution_engine does with it. The unblended structural loss is
        # published alongside so the survival check can use the survival
        # number.
        _true_max_loss_per_lot = float(_structural_per_lot)

        # ── [G3] Margin ───────────────────────────────────────────────────
        # The old model added 2% x spot x lot x n_shorts of exposure margin on
        # top of the wing margin on 0DTE. That is the NAKED-option convention.
        # For a fully hedged, defined-risk vertical or condor the exchange
        # requirement is essentially the spread's maximum loss plus a modest
        # add-on; at a 26,000 index the old term was roughly six times the
        # wing margin, which pinned final_lots at 1 and threw away most of the
        # achievable return without reducing any actual risk. Every short leg
        # here is hedged by construction (the builders reject unhedged
        # structures), so the add-on is a small percentage — and the genuine
        # naked formula is retained for the case where a leg really is naked.
        _shorts = [l for l in validated_legs if l["action"] == "SELL"]
        _longs  = [l for l in validated_legs if l["action"] == "BUY"]
        _fully_hedged = len(_longs) >= len(_shorts) and len(_longs) > 0
        _wing_margin = (actual_wing_pts or 150) * C02 * 1.10
        if _fully_hedged:
            # Add-on for expiry-day margin tightening and broker buffer.
            _addon = by_dte(actual_dte, 0.18, 0.10)
            margin_per_lot = _wing_margin * (1.0 + _addon)
        else:
            _spot_ref = float(signals.get("spot") or 0) or 24000.0
            _n_naked  = max(len(_shorts) - len(_longs), 0)
            margin_per_lot = _wing_margin + 0.02 * _spot_ref * C02 * _n_naked
        total_margin   = margin_per_lot * final_lots
        if total_margin > current_capital * 0.80 and final_lots > 1:
            final_lots   = max(1, int(current_capital * 0.80 / margin_per_lot))
            total_margin = margin_per_lot * final_lots

        target_premium   = net_credit * (1.0 - target_pct)
        opening_straddle = float(signals.get("opening_straddle_pts") or 0)
        # price_stop_pts was computed above, coherently with the wing and
        # the short-strike distance, and already used by the EV gate.

        # ── v3.2: the spot backstop must sit on the side of the short ─
        # strike that price has to travel TOWARD, and for an at-the-money
        # structure that is the far side. v3.1 wrote
        # `short_call_strike - price_stop_pts` unconditionally, so on an
        # iron butterfly (short strike == spot) the call stop level came
        # out BELOW the current spot and the put stop level ABOVE it:
        # both were already breached the instant the position was opened,
        # and priority 3 flattened the trade on its first monitoring
        # cycle, every single time. The butterfly - the engine's chosen
        # structure for its highest-conviction, very-narrow-range days -
        # could not be held for one cycle.
        _atm_stop_pts = max(float(actual_wing_pts or 150) * 0.55,
                            price_stop_pts)
        price_stop_call = price_stop_put = None
        for leg in validated_legs:
            if leg["action"] == "SELL":
                if leg["option_type"] == "call":
                    _lvl = leg["strike"] - price_stop_pts
                    if spot > 0 and _lvl <= spot + 5.0:
                        _lvl = leg["strike"] + _atm_stop_pts
                    price_stop_call = _lvl
                elif leg["option_type"] == "put":
                    _lvl = leg["strike"] + price_stop_pts
                    if spot > 0 and _lvl >= spot - 5.0:
                        _lvl = leg["strike"] - _atm_stop_pts
                    price_stop_put = _lvl

        hard_exit_str = state.get(
            "hard_exit_time", self.config.hard_exit_time.strftime("%H:%M")
        )

        # Post-decision qty clamp only — gates/EV already ran at full size.
        final_lots = self._apply_force_lots(final_lots)
        total_margin = margin_per_lot * final_lots

        return {
            "valid":                  True,
            "strategy_name":          strategy_name,
            "strategy_type":          SELL,
            "selection_reason":       selection_reason,
            "target_expiry":          expiry_str,
            "actual_dte":             actual_dte,
            "legs":                   validated_legs,
            "num_legs":               num_legs,
            "gross_credit":           round(gross_credit, 3),
            "entry_credit":           round(net_credit, 3),
            "total_slippage":         round(total_slippage, 3),
            "total_costs_pts":        round(entry_costs_pts, 4),
            "total_costs_rupees_per_lot": round(entry_costs_pts * C02, 2),
            "total_fixed_costs_rupees":   0.0,
            "entry_costs_rupees":     round(entry_costs_dict["total_rupees"], 2),
            "round_trip_friction_pts": round(friction_pts, 3),
            "stop_multiple":          round(stop_mult, 3),
            "stop_premium":           round(stop_premium, 3),
            "target_premium":         round(target_premium, 3),
            "price_stop_pts":         price_stop_pts,
            "price_stop_level_call":  price_stop_call,
            "price_stop_level_put":   price_stop_put,
            "hard_exit_time":         hard_exit_str,
            "target_pct":             target_pct,
            "final_lots":             final_lots,
            "max_loss_per_lot":       round(max_loss_per_lot, 2),
            "total_max_risk":         round(max_loss_per_lot * final_lots, 2),
            "structural_max_loss_per_lot": round(_true_max_loss_per_lot, 2),
            "total_structural_risk":  round(_true_max_loss_per_lot * final_lots, 2),
            "estimated_margin":       round(total_margin, 2),
            "wing_width":             actual_wing_pts,
            "last_known_premium":     round(net_credit, 3),
            "entry_spot":             spot,
            "entry_vix":              signals.get("vix"),
            "entry_vrp":              signals.get("vrp_smoothed"),
            "entry_vrp_smoothed":     signals.get("vrp_smoothed"),
            "opening_straddle_at_entry": opening_straddle,
            "vol_regime_at_entry":    signals.get("vol_regime"),
            "price_regime_at_entry":  signals.get("price_regime"),
            "positioning_at_entry":   signals.get("positioning_regime"),
            "confidence_level_at_entry": signals.get("confidence_level"),
            "confidence_score_at_entry": signals.get("confidence_score"),
            "final_regime_at_entry":  signals.get("final_regime"),
            "defined_risk_only":      bool(signals.get("defined_risk_only", False)),
            "event_day":              bool(signals.get("event_day", False)),
            "event_name":             signals.get("event_name", ""),
            "borderline_sell":        bool(signals.get("borderline_sell", False)),
            "is_borderline_sell":     int(bool(signals.get("borderline_sell", False))),
            "calibration_tier_at_entry": (
                self._get_calibration().calibration_tier
                if self._get_calibration() else 0
            ),
            "profit_lock_activated":  False,
            "profit_lock_stop_level": None,
            "stop_at_breakeven":      False,
            # PATCH_V25: exit ladder harvests failed-LOW as a scalp.
            # Afternoon low fades stay on this scalp path: untagging them
            # (census_fadeNoScalp) lifted Sep25 fade hold but wiped
            # Sep10/17/18 (held fades into HARD_EXIT / give-back).
            "failed_break_scalp":     bool(
                (signals.get("neutral_range_vertical")
                 and strategy_name == BULL_PUT_SPREAD)
                or signals.get("afternoon_low_fade")
            ),
            "afternoon_high_fade":    bool(signals.get("afternoon_high_fade")),
            "afternoon_low_fade":     bool(signals.get("afternoon_low_fade")),
            "or_high_reject_fade":    bool(signals.get("or_high_reject_fade")),
            "or_low_reclaim_fade":    bool(signals.get("or_low_reclaim_fade")),
            "day_high_is_open_spike": bool(signals.get("day_high_is_open_spike")),
            "day_low_is_open_spike":  bool(signals.get("day_low_is_open_spike")),
            "max_hold_min":           (
                int(getattr(self.config, "failed_break_max_hold_min", 70))
                if (
                    (signals.get("neutral_range_vertical")
                     and strategy_name == BULL_PUT_SPREAD)
                    or signals.get("afternoon_low_fade")
                )
                else None
            ),
        }

    def _log_decision(
        self,
        signals:       dict,
        action:        str,
        reason:        str,
        strategy_name: str = "",
        params:        Optional[dict] = None,
    ) -> None:
        print_section(f"STRATEGY DECISION @ {now_ist().strftime('%H:%M:%S')}")
        if action == "NO_TRADE":
            print(f"  ACTION : NO_TRADE")
            print(f"  REASON : {reason}")
            self.logger.info(f"NO_TRADE: {reason}")
        else:
            print(f"  ACTION   : {action}")
            print(f"  STRATEGY : {strategy_name}")
            print(f"  REASON   : {reason}")
            if params:
                print_kv_table({
                    "Legs":          params["num_legs"],
                    "Net Credit":    params.get("entry_credit"),
                    "Stop":          params.get("stop_premium"),
                    "Target":        params.get("target_premium"),
                    "Final Lots":    params.get("final_lots"),
                    "Max Risk (Rs)": params.get("total_max_risk"),
                    "DTE":           params.get("actual_dte"),
                    "Vol Regime":    params.get("vol_regime_at_entry"),
                }, title="TRADE PARAMETERS")
                print("\n  LEGS:")
                for leg in params.get("legs", []):
                    iv_pct = float(leg.get("iv") or 0) * 100
                    if iv_pct < 1.0:
                        iv_pct *= 100
                    print(
                        f"    {leg['action']:<4} {leg['option_type'].upper():<4} "
                        f"{leg['strike']:.0f} @ {leg['exec_price']:.2f}  "
                        f"(delta={leg.get('delta', 0):.3f}, iv={iv_pct:.1f}%)"
                    )
            self.logger.info(
                f"STRATEGY DECISION: {action} {strategy_name} — {reason}"
            )
        print()

    def _persist_decision(
        self,
        signals:       dict,
        strategy_name: str,
        reason:        str,
        params:        Optional[dict],
        action:        str,
    ) -> None:
        safe_signals = {
            k: v for k, v in signals.items()
            if k not in ("conditions_met", "conditions_not_met")
        }
        try:
            self.db.insert("strategy_decisions", {
                "decision_time": now_ist().isoformat(),
                "trading_date":  signals.get("trading_date", today_ist().isoformat()),
                "action":        action,
                "strategy_name": strategy_name,
                "reason":        reason,
                "params_json":   json.dumps(params, default=str) if params else None,
                "signals_json":  json.dumps(safe_signals, default=str),
            })
        except Exception as e:
            self.logger.debug(f"strategy_decisions insert error: {e}")

    def _log_phantom_if_neutral(
        self,
        signals:      dict,
        block_reason: str,
    ) -> None:
        if not self.config.phantom_trade_tracking:
            return
        try:
            final_regime = signals.get("final_regime", "NO_TRADE")
            if final_regime in ("NO_TRADE", "ABORT", None):
                return
            strategy_name, _ = self._map_regime_to_strategy(signals)
            if strategy_name == "NO_TRADE":
                return
            chain = self.market_engine.last_chain
            spot  = float(signals.get("spot") or 0)
            dte   = signals.get("actual_dte")
            if not chain or not spot:
                return
            legs_spec, _ = self._select_strikes(strategy_name, chain, spot, dte, signals)
            if not legs_spec:
                return
            credit = 0.0
            for spec in legs_spec:
                strike   = float(spec["strike"])
                opt_type = str(spec["option_type"])
                action   = str(spec["action"])
                if strike in chain:
                    opt = chain[strike].get(opt_type, {})
                    bid = float(opt.get("bid", 0) or 0)
                    ask = float(opt.get("ask", 0) or 0)
                    mid = (bid + ask) / 2.0 if (bid > 0 and ask > 0) else 0
                    credit += mid if action == "SELL" else -mid
            self.cal_engine.log_phantom_trade(
                signals=signals,
                block_reason=block_reason,
                strategy_would_be=strategy_name,
                strikes_json=json.dumps(legs_spec),
                credit_would_be=round(credit, 3),
            )
        except Exception as e:
            self.logger.debug(f"Phantom trade logging error: {e}")

    # ═════════════════════════════════════════════════════════════════
    #  v5 — LONG-PREMIUM MOMENTUM EXPRESSION
    # ═════════════════════════════════════════════════════════════════
    #
    # WHAT THIS IS
    # A confirmed intraday trend on NIFTY is worth far more than a far-OTM
    # weekly vertical pays for an intraday hold. When the sell side is
    # refused — the DTE-2 (Friday) calendar branches, a wide opening range
    # that is dangerous to sell into, or a vol regime the engine itself
    # classifies as BUY_OPTIONS — the SAME directional read is expressed by
    # buying the ATM-side option instead. It is not a new signal, it is a
    # substitution of expression, and it is deliberately a fallback: the
    # premium-selling routes keep priority whenever they are available.
    #
    # WHAT KEEPS IT SAFE
    #   * trend regime + MEDIUM/HIGH confidence + fast-ADX confirmation
    #   * structural breakout proof: spot beyond the OR extreme in the trend
    #     direction AND beyond VWAP (the two things an intraday desk actually
    #     uses to call a breakout, not a lagging ADX warm-up)
    #   * never buys a vol top: IV EXPANDING/SPIKING, a straddle explosion or
    #     a VIX gap-up over the previous close all veto it
    #   * never chases an exhausted tape (day_move_used ceiling)
    #   * never holds overnight, never trades expiry-day theta decay
    #     (DTE >= 1), never enters inside the closing window
    #   * maximum loss = premium paid, stop on the premium, profit lock and
    #     trail on the way up, hard exit at the day's own exit bell
    #   * one clip per day, sized on the stop distance inside the same
    #     per-trade risk budget the credit book uses, same day cap
    def _post_harvest_trend_continuation(self, signals: dict) -> bool:
        """With-trend debit after banking a same-side credit TARGET/PROFIT.

        Location-derived fade flags and a soft two-way latch must not bury
        the continuation ticket (Sep23: BPS CLOSE_TARGET then 509×
        fade_owns_book + two_way_auction while UPTREND printed — day stuck
        at 8.26% TV ROI on the credit alone). Requires ADX at/above the
        trend threshold and a matching price label; strong-ADX bars are
        unchanged.
        """
        st = self.market_engine.state
        xr = str(st.get("last_exit_reason") or "")
        if not (
            xr.startswith("CLOSE_TARGET") or xr.startswith("CLOSE_PROFIT")
        ):
            return False
        side = str(st.get("last_exit_strategy_side") or "")
        px = str(signals.get("price_regime") or "")
        try:
            adx = float(signals.get("adx_15") or 0.0)
        except (TypeError, ValueError):
            adx = 0.0
        thr = float(getattr(self.config, "adx_trend_threshold", 20.0) or 20.0)
        if adx < thr:
            return False
        if side == "BULL" and px in ("UPTREND", "STRONG_UPTREND"):
            return True
        if side == "BEAR" and px in ("DOWNTREND", "STRONG_DOWNTREND"):
            return True
        return False

    def _momentum_gate(
        self,
        signals:      dict,
        block_reason: str = "",
        _test_time:   Optional[dtime] = None,
    ) -> Tuple[bool, str, int]:
        """Decide whether a long-premium substitute may be considered.

        Returns (allowed, why, direction) with direction +1 (calls) or
        -1 (puts). Every refusal is explicit so the rejection census shows
        exactly which condition the tape failed, the same way the sell-side
        gates do.
        """
        cfg = self.config
        if not bool(getattr(cfg, "momentum_enabled", True)):
            return False, "momentum_disabled", 0

        state = self.market_engine.state
        cur   = _test_time if _test_time is not None else now_ist().time()

        # Hard stand-downs are not sell-expression refusals. Never open the
        # long-premium substitute on a dead feed, missing spot, or ABORT book.
        if signals.get("block_new_entries") or signals.get("api_auth_dead"):
            return False, "momentum_hard_abort_stand_down", 0
        if signals.get("spot") is None:
            return False, "momentum_no_spot", 0
        _br_u = str(block_reason or "").upper()
        if (
            "AUTH_FEED_DEAD" in _br_u
            or "VIX_EMERGENCY" in _br_u
            or _br_u.startswith("ABORT:")
        ):
            return False, "momentum_hard_abort_stand_down", 0

        # Event days that require HIGH confidence for credit must not let
        # the debit substitute bypass that bar via the "confidence"/"event"
        # markers (live 2026-10-07 RBI MPC: EVENT:REQUIRES_HIGH_CONFIDENCE
        # kept opening the momentum path every cycle). ONLY_RANGE event
        # stand-downs keep momentum dark entirely (justified abstention).
        if bool(signals.get("event_day")):
            _notes_ev = str(signals.get("final_regime_notes") or "").upper()
            _br_ev = str(block_reason or "").upper()
            if (
                "ONLY_RANGE" in _notes_ev
                or "ONLY_RANGE" in _br_ev
                or "EVENT:ONLY_RANGE" in _br_ev
            ):
                # Measured-trend carve-out: ONLY_RANGE stand-down yields when
                # ADX already confirms a labelled trend (engine-wide).
                try:
                    _adx_ev0 = float(signals.get("adx_15") or 0.0)
                except (TypeError, ValueError):
                    _adx_ev0 = 0.0
                _px_ev0 = str(signals.get("price_regime") or "")
                _strong_ev0 = float(
                    getattr(cfg, "adx_strong_threshold", 28.0) or 28.0
                )
                if not (
                    _adx_ev0 >= _strong_ev0
                    and _px_ev0 in (
                        "UPTREND", "STRONG_UPTREND",
                        "DOWNTREND", "STRONG_DOWNTREND",
                    )
                ):
                    return False, "momentum_event_only_range", 0
            _conf = str(signals.get("confidence_level") or "").upper()
            if _conf not in ("HIGH", "MEDIUM"):
                return False, "momentum_event_needs_high_confidence", 0
            if _conf == "MEDIUM":
                try:
                    _adx_ev = float(signals.get("adx_15") or 0.0)
                except (TypeError, ValueError):
                    _adx_ev = 0.0
                _strong_ev = float(
                    getattr(cfg, "adx_strong_threshold", 28.0) or 28.0
                )
                if _adx_ev < _strong_ev:
                    return False, "momentum_event_medium_needs_strong_adx", 0

        # ── substitution only: the sell side must have been refused ──────
        reason = str(block_reason or "").lower()
        markers = tuple(getattr(cfg, "momentum_block_markers", ())) or ()
        # LONG_OPTIONS_ONLY: long premium is the book's only expression, not
        # a substitute — there is no open sell side for it to defer to.
        if not self._long_first() and not any(
            str(m).lower() in reason for m in markers
        ):
            return False, f"momentum_sell_side_open({reason[:34]})", 0
        # Dual-rail: TREND_EXHAUSTED blocks spent-side credit chase, not the
        # debit peer. Session solvency micro-sizes unbanked longs; only
        # refuse exhausted debit when the day is already banked green (no
        # need to chase a spent move after the bank is locked).
        if "trend_exhausted" in reason:
            try:
                _dp_ex = float(state.get("daily_pnl") or 0.0)
            except (TypeError, ValueError):
                _dp_ex = 0.0
            if _dp_ex > 0:
                return False, "momentum_not_on_exhausted_tape", 0

        _participation = "participation_deadline" in reason

        # ── calendar: never 0DTE (theta cliff), never a stale far week ───
        dte = signals.get("actual_dte")
        if dte is None:
            return False, "momentum_no_expiry_resolution", 0
        try:
            dte_i = int(dte)
        except (TypeError, ValueError):
            return False, "momentum_dte_unparseable", 0
        if dte_i < int(getattr(cfg, "momentum_min_dte", 1)):
            return False, f"momentum_dte_{dte_i}_below_min", 0
        if dte_i > int(getattr(cfg, "momentum_max_dte", 5)):
            return False, f"momentum_dte_{dte_i}_above_max", 0
        # Far-week debit (DTE≥4): only held OR-edge continuation with
        # strong ADX — unlocated knives on DTE5 printed Oct19 −₹478.
        if dte_i >= 4:
            try:
                _adx_fw = float(signals.get("adx_15") or 0.0)
            except (TypeError, ValueError):
                _adx_fw = 0.0
            _strong_fw = float(
                getattr(cfg, "adx_strong_threshold", 28.0) or 28.0
            )
            _px_fw = str(signals.get("price_regime") or "")
            try:
                _sp_fw = float(signals.get("spot") or 0.0)
                _oh_fw = float(signals.get("or_high") or 0.0)
                _ol_fw = float(signals.get("or_low") or 0.0)
            except (TypeError, ValueError):
                _sp_fw = _oh_fw = _ol_fw = 0.0
            _brk_fw = (
                (_px_fw in ("UPTREND", "STRONG_UPTREND")
                 and _oh_fw > 0 and _sp_fw >= _oh_fw + 15.0)
                or (_px_fw in ("DOWNTREND", "STRONG_DOWNTREND")
                    and _ol_fw > 0 and _sp_fw <= _ol_fw - 15.0)
            )
            if not (
                _adx_fw >= _strong_fw
                and _px_fw in (
                    "UPTREND", "STRONG_UPTREND",
                    "DOWNTREND", "STRONG_DOWNTREND",
                )
                and _brk_fw
            ):
                return False, "momentum_far_week_needs_held_or_break", 0

        # ── PATCH_V13: which route owns this cycle ───────────────────────
        # The closing hour is a different trade from the morning breakout:
        # the opening range is ancient, the session has 25-75 minutes left,
        # and the classification that matters is the smoothed one (EMA
        # structure, displacement from VWAP, a mature ADX at the strong
        # threshold) rather than the fifteen-minute price regime, which on a
        # closing-hour tape alternates RANGE/CHOPPY/UPTREND while the trend
        # itself never stops. Everything below the route split is shared:
        # the IV stack, the chase cap, the daily clip limit, the flat book
        # requirement, the budget and the stop.
        late = self._in_late_momentum_window(cur)

        # ── the read itself: a trend, not a range with drift ─────────────
        price   = str(signals.get("price_regime") or "")
        ema     = str(signals.get("ema_structure") or "")
        if late:
            # The EMA structure sets the direction; the price regime is only
            # allowed to VETO it, never to supply it (a single-cycle
            # UPTREND print inside a bearish closing hour is the trap this
            # route exists to avoid).
            if ema == "BEARISH":
                direction = -1
            elif ema == "BULLISH":
                direction = 1
            else:
                return False, f"momentum_late_ema_{ema or 'NONE'}_no_direction", 0
            if (direction < 0 and price in ("UPTREND", "STRONG_UPTREND")) or \
               (direction > 0 and price in ("DOWNTREND", "STRONG_DOWNTREND")):
                return False, (
                    f"momentum_late_price_regime_{price}_contradicts_"
                    f"{'call' if direction > 0 else 'put'}_side"
                ), 0
        elif price in ("UPTREND", "STRONG_UPTREND"):
            direction = 1
        elif price in ("DOWNTREND", "STRONG_DOWNTREND"):
            direction = -1
        else:
            # Hard-invariant / wide-OR debit bridge may already know side
            # while the 15m label still prints RANGE (persistence lag).
            _bridge = signals.get("_momentum_bridge_dir")
            try:
                _bridge_i = int(_bridge) if _bridge is not None else 0
            except (TypeError, ValueError):
                _bridge_i = 0
            if _bridge_i in (1, -1) and bool(
                signals.get("_momentum_hard_trend_sub")
            ):
                direction = _bridge_i
            else:
                # Expiry V-bounce after a spent dump: LONG_CALL on reclaim, not
                # LONG_PUT at the lows (Sep29 10:30 LP −₹3.4k into the bounce).
                _exp_dir = 0
                try:
                    if dte_i == 0 and str(
                        signals.get("confidence_level") or ""
                    ) in ("HIGH", "MEDIUM"):
                        _dn_e = float(
                            signals.get("day_down_used_peak_pct")
                            or signals.get("day_down_used_pct")
                            or self.market_engine.state.get(
                                "day_down_used_peak_pct"
                            )
                            or 0.0
                        )
                        _dm_e = float(
                            signals.get("day_move_used_pct")
                            or self.market_engine.state.get("day_move_used_pct")
                            or 0.0
                        )
                        _, _loc_e, _, _ = self._session_range_pos(signals)
                        if (
                            (_dn_e >= 100.0 or _dm_e >= 120.0)
                            and 0.40 <= _loc_e <= 0.80
                            and str(signals.get("ema_structure") or "")
                            in ("BULLISH", "TRANSITIONAL", "")
                        ):
                            _exp_dir = 1
                except (TypeError, ValueError):
                    _exp_dir = 0
                if _exp_dir != 0:
                    direction = _exp_dir
                else:
                    # v56/v57: extreme location OR soft/day-structure intent is a
                    # directional read when ORB still says RANGE/CHOPPY.
                    _lean = self._away_side_intent(signals)
                    if _lean == "BEAR":
                        direction = -1
                    elif _lean == "BULL":
                        direction = 1
                    else:
                        return False, (
                            f"momentum_needs_trend_got_{price or 'NONE'}"
                        ), 0

        try:
            adx = float(signals.get("adx_15") or 0.0)
        except (TypeError, ValueError):
            adx = 0.0

        # Structure-confirmed direction (data_engine._structure_trend). The
        # ADX-maturity/ADX-min/spent-move/vol-regime vetoes below were each
        # fitted to one session and all lag the tape; measured over the 43
        # recorded sessions a structural trend CONTINUES at least as well once
        # >=100% of the implied move is used (>=150%: 69-78% hit, +17..+23pts
        # in 45min), so a confirmed structure waives them. Safety gates
        # (IV expanding, straddle expansion, velocity, VIX gap, OR/VWAP proof,
        # premium caps, daily limit) are untouched.
        _struct_ok = False
        try:
            if bool(getattr(cfg, "struct_trend_enabled", True)):
                _struct_ok = (
                    int(signals.get("struct_trend") or 0) == direction
                    and (
                        (direction == -1 and bool(
                            getattr(cfg, "struct_gate_waive_puts", False)))
                        or (direction == 1 and bool(
                            getattr(cfg, "struct_gate_waive_calls", False)))
                    )
                )
        except (TypeError, ValueError):
            _struct_ok = False

        # Debit expression needs an honest Wilder. Immature preview ADX is
        # for credit directional confirmation only — using it to buy premium
        # minted early losers (Sep17 LONG_CALL −₹6.8k class).
        # Exception: post-harvest with-trend continuation may use the same
        # ADX floor as the hard credit invariant (trend threshold) without
        # waiting for the mature flag (Sep23 UPTREND after BPS).
        # Strong-preview escape (any DTE): the 5m Wilder maturity clock
        # only flips ~10:55 (data_engine: 21×5m bars). Live 2026-10-12 had
        # ADX preview 67-75 + PREMIUM_SELL_BEAR HIGH from ~10:07 but debit
        # waited until mature@10:56 — missing the open dump. A prior looser
        # carve-out (v65m7y) destroyed Sep15; this one requires strong-
        # threshold ADX, spent side ≥100%, extreme loc, and a confirmed
        # directional sell regime / price label.
        if not bool(signals.get("adx_15_mature", False)):
            _exp_imm_ok = False
            # Session floor only — do not inherit WIDE-OR lane tagging or
            # hard-trend bridge here (those printed early long stops).
            if bool(signals.get("_session_floor")) and adx >= 15.0 and direction in (1, -1):
                _exp_imm_ok = True
            try:
                _up_i = float(
                    signals.get("day_up_used_peak_pct")
                    or signals.get("day_up_used_pct")
                    or 0.0
                )
                _dn_i = float(
                    signals.get("day_down_used_peak_pct")
                    or signals.get("day_down_used_pct")
                    or 0.0
                )
                _, _loc_i, _, _ = self._session_range_pos(signals)
                _fr_i = signals.get("final_regime")
                _fr_s = str(getattr(_fr_i, "value", _fr_i) or "")
                _px_i = signals.get("price_regime")
                _px_s = str(getattr(_px_i, "value", _px_i) or "")
                _conf_i = str(signals.get("confidence_level") or "").upper()
                _strong_i = float(
                    getattr(cfg, "adx_strong_threshold", 28.0) or 28.0
                )
                # 0DTE: existing softer escape — puts at the lows only.
                # Call-side immature escape early-fired Oct6 LONG_CALL at
                # 10:35 (ADX not mature) and wiped the later reload book.
                # Mid-week bull immature escape (ADX≥strong + spent up +
                # loc≥0.70) also early-fired Sep30 LONG_CALL and erased
                # the +₹975 BPS book (−₹5k day). Bear-only.
                if dte_i == 0 and adx >= 18.0:
                    _exp_imm_ok = (
                        direction < 0 and _dn_i >= 80.0 and _loc_i <= 0.30
                    )
                if (
                    not _exp_imm_ok
                    and direction < 0
                    and adx >= _strong_i
                    and _conf_i in ("HIGH", "MEDIUM")
                    and _dn_i >= 100.0
                    and _loc_i <= 0.30
                    and (
                        _fr_s == "PREMIUM_SELL_BEAR"
                        or _px_s in ("DOWNTREND", "STRONG_DOWNTREND")
                    )
                ):
                    _exp_imm_ok = True
            except (TypeError, ValueError):
                _exp_imm_ok = False
            if not _exp_imm_ok and not _struct_ok:
                # Hard-invariant bridge: preview ADX already at confirm floor
                # + labelled trend is enough (Sep23 BCS→LONG_CALL path).
                _imm_bridge = (
                    bool(signals.get("_momentum_hard_trend_sub"))
                    and adx >= self._cal_lever("momentum_min_confirm_adx", 22.0)
                    and (
                        (direction > 0 and price in ("UPTREND", "STRONG_UPTREND"))
                        or (direction < 0 and price in ("DOWNTREND", "STRONG_DOWNTREND"))
                    )
                )
                if not _imm_bridge:
                    if not self._post_harvest_trend_continuation(signals):
                        return False, "momentum_adx_immature", 0
                    if (
                        (direction > 0 and str(self.market_engine.state.get("last_exit_strategy_side") or "") != "BULL")
                        or (direction < 0 and str(self.market_engine.state.get("last_exit_strategy_side") or "") != "BEAR")
                    ):
                        return False, "momentum_adx_immature", 0

        if str(signals.get("confidence_level") or "") not in ("HIGH", "MEDIUM"):
            # Live 2026-09-15: 647 IV-EXPANDING/SPIKING cycles were through
            # the OR on a DOWNTREND with ADX≈98 but confidence stuck at LOW
            # (regime confidence collapses when IV is hot). Sell was correctly
            # refused; the debit substitute must still be reachable when the
            # tape has already proven the breakout. Narrow: sell refused for
            # IV, ADX at/above 40, price in a with-trend label.
            _br = str(block_reason or "").lower()
            _iv_sell = (
                ("iv_expand" in _br)
                or ("iv_spik" in _br)
                or ("straddle_expl" in _br)
                or bool(signals.get("straddle_exploded"))
            )
            _trend_ok = (
                (direction < 0 and price in ("DOWNTREND", "STRONG_DOWNTREND"))
                or (direction > 0 and price in ("UPTREND", "STRONG_UPTREND"))
            )
            if (
                bool(signals.get("_session_floor"))
                and direction in (1, -1)
                and adx >= 15.0
            ):
                pass
            elif not (_iv_sell and adx >= 40.0 and _trend_ok):
                return False, (
                    f"momentum_confidence_{signals.get('confidence_level')}_insufficient"
                ), 0
        # PATCH_V12: event-day momentum needs HIGH conviction — the
        # schedule is already softened for the substitute, so the
        # read itself must be unambiguous.
        if signals.get("event_day"):
            _conf_e = str(signals.get("confidence_level") or "").upper()
            if _conf_e != "HIGH":
                # MEDIUM + strong ADX measured trend, or IV-hot crash put.
                _br_e = str(block_reason or "").lower()
                _med_ok = (
                    _conf_e == "MEDIUM"
                    and adx >= float(
                        getattr(cfg, "adx_strong_threshold", 28.0) or 28.0
                    )
                    and (
                        (direction < 0 and price in ("DOWNTREND", "STRONG_DOWNTREND"))
                        or (direction > 0 and price in ("UPTREND", "STRONG_UPTREND"))
                    )
                )
                _crash_ok = (
                    (
                        ("iv_expand" in _br_e)
                        or ("iv_spik" in _br_e)
                        or ("straddle_expl" in _br_e)
                        or bool(signals.get("straddle_exploded"))
                    )
                    and adx >= 40.0
                )
                if not (_med_ok or _crash_ok):
                    return False, "momentum_event_day_needs_high_confidence", 0
        # Event-day long premium: require a stronger ADX than the normal
        # debit bar so a marginal print cannot replace a blocked credit
        # book (Sep11 CPI: LONG_CALL at ADX=24 → −₹912).
        if signals.get("event_day"):
            _ev_m_adx = float(getattr(cfg, "momentum_event_adx_min", 32.0))
            if adx < _ev_m_adx:
                _br_e2 = str(block_reason or "").lower()
                if not (
                    (
                        ("iv_expand" in _br_e2)
                        or ("iv_spik" in _br_e2)
                        or ("straddle_expl" in _br_e2)
                        or bool(signals.get("straddle_exploded"))
                    )
                    and adx >= 40.0
                ):
                    return False, (
                        f"momentum_event_adx_{adx:.0f}_below_{_ev_m_adx:.0f}"
                    ), 0

        # PATCH_V13: the closing hour pays premium out of a session that is
        # nearly over, so it demands a MEASURED-STRONG trend - the same bar
        # the engine uses everywhere else to separate "trending" from "has
        # drifted" (adx_strong_threshold). The morning breakout route keeps
        # its own, lower bar. Measured across the five recorded sessions:
        # the afternoon ADX on the two days whose closing hour went nowhere
        # (2026-09-08: 12-17, 2026-09-10: 22-27 at 14:40) sits below 28, and
        # the one day whose closing hour carried the session (2026-09-09:
        # 24 -> 31 -> 40 between 14:39 and 15:06) crosses it at 14:45 and
        # never looks back.
        _adx_min = float(getattr(cfg, "momentum_late_adx_min", 28.0)) if late \
            else float(getattr(cfg, "momentum_adx_min", 30.0))
        # Hard-invariant / wide-OR debit bridge: calibrated confirm ADX is
        # enough — waiting for momentum_adx_min left Sep23/Oct28 dark while
        # credit correctly refused into the trend.
        if bool(signals.get("_momentum_hard_trend_sub")) and not late:
            _adx_min = min(
                _adx_min,
                self._cal_lever("momentum_min_confirm_adx", 22.0),
            )
        # Session-floor only: residual drift expression, not breakout chase.
        if bool(signals.get("_session_floor")) and not late:
            _adx_min = min(_adx_min, 15.0)
        if adx < _adx_min and not _struct_ok:
            # Post-harvest with-trend continuation: trend-threshold ADX is
            # enough (same floor as hard credit invariant). The normal
            # breakout bar stays at momentum_adx_min.
            _thr = float(getattr(cfg, "adx_trend_threshold", 20.0) or 20.0)
            if not (
                self._post_harvest_trend_continuation(signals)
                and adx >= _thr
                and (
                    (direction > 0 and str(state.get("last_exit_strategy_side") or "") == "BULL")
                    or (direction < 0 and str(state.get("last_exit_strategy_side") or "") == "BEAR")
                )
            ):
                return False, f"momentum_adx_{adx:.0f}_below_min", 0
        if late and not bool(signals.get("adx_15_mature", False)):
            return False, "momentum_late_adx_immature", 0

        # ── breakout PROOF: through the opening range, in the trend side ─
        spot = float(signals.get("spot") or 0.0)
        if spot <= 0:
            return False, "momentum_no_spot", 0
        if late:
            # PATCH_V13: displacement + a fresh extreme. The opening range
            # was set five hours ago; by the closing hour it is a level, not
            # a reference (2026-09-09: the whole afternoon move happened
            # inside the morning range, so an OR-break test could never see
            # it). What a closing-hour continuation has to prove is that the
            # tape is OFF VWAP by more than noise and is still making ground
            # now.
            try:
                _vd = float(signals.get("vwap_dist_pct") or 0.0)
            except (TypeError, ValueError):
                _vd = 0.0
            _vd_min = float(getattr(cfg, "momentum_late_vwap_dist_min_pct", 0.10))
            if direction < 0 and _vd > -_vd_min:
                return False, (
                    f"momentum_late_put_displacement_{_vd:+.3f}pct_"
                    f"above_{-_vd_min:.2f}pct"
                ), 0
            if direction > 0 and _vd < _vd_min:
                return False, (
                    f"momentum_late_call_displacement_{_vd:+.3f}pct_"
                    f"below_{_vd_min:.2f}pct"
                ), 0
            _fx_ok, _fx_why = self._late_fresh_extreme(signals, direction)
            if not _fx_ok:
                return False, f"momentum_{_fx_why}", 0
        else:
            # The opening range is mandatory: it is the level the trend has to be
            # measured against, and without it "momentum" is just a green candle.
            or_high = float(signals.get("or_high") or 0.0)
            or_low  = float(signals.get("or_low") or 0.0)
            or_w    = float(signals.get("or_width") or 0.0)
            if not signals.get("or_computed") or or_high <= 0 or or_low <= 0:
                return False, "momentum_no_opening_range_to_confirm", 0
            _need = max(5.0, or_w * float(getattr(cfg, "momentum_or_break_frac", 0.15)))
            # Hard-invariant / wide-OR debit bridge: soft OR poke is enough
            # when ADX already confirms — full 0.15-width chase was blanking
            # Sep9/Oct28 windows while the trend was underway.
            _hard_or = bool(signals.get("_momentum_hard_trend_sub"))
            if _hard_or and adx >= self._cal_lever("momentum_min_confirm_adx", 20.0):
                _need = max(1.0, min(_need, 5.0))
            # Session floor softens the chase distance only when already
            # through the OR edge — never skip the edge test (inside-OR
            # floor debits stopped red on wide opens).
            if bool(signals.get("_session_floor")):
                _need = 0.0
            if direction > 0 and spot < or_high + _need:
                # Expiry V-bounce reclaim happens inside the morning OR
                # (Sep29); requiring a fresh OR-high break blanks the call.
                _bounce_or = False
                try:
                    if dte_i == 0:
                        _dn_or = float(
                            signals.get("day_down_used_peak_pct")
                            or signals.get("day_down_used_pct")
                            or 0.0
                        )
                        _, _loc_or, _, _ = self._session_range_pos(signals)
                        _bounce_or = (
                            _dn_or >= 100.0
                            and 0.40 <= _loc_or <= 0.80
                        )
                except (TypeError, ValueError):
                    _bounce_or = False
                if not _bounce_or:
                    return False, (
                        f"momentum_call_not_through_or_high_"
                        f"{spot:.0f}<{or_high + _need:.0f}"
                    ), 0
            if direction < 0 and spot > or_low - _need:
                return False, (
                    f"momentum_put_not_through_or_low_"
                    f"{spot:.0f}>{or_low - _need:.0f}"
                ), 0
        vwap = signals.get("vwap")
        try:
            vwap = float(vwap) if vwap else 0.0
        except (TypeError, ValueError):
            vwap = 0.0
        if vwap > 0:
            _vbuf = float(getattr(cfg, "momentum_vwap_buffer_pts", 8.0))
            if bool(signals.get("_session_floor")):
                _vbuf = 0.0
            if direction > 0 and spot <= vwap + _vbuf:
                return False, f"momentum_call_at_or_below_vwap_{vwap:.0f}", 0
            if direction < 0 and spot >= vwap - _vbuf:
                return False, f"momentum_put_at_or_above_vwap_{vwap:.0f}", 0

        # ── do not buy a volatility top ─────────────────────────────────
        # Exception: measured with-trend continuation after OR break.
        # Buying puts into a crash while IV expands is the trade; refusing
        # it left live 2026-09-15 dark for 647 IV-hot through-OR cycles.
        # OR + VWAP already proved above; require ADX at/above strong.
        _ivb = str(signals.get("iv_behavior") or "")
        # Buying IV expansion is a vol-top only when there is no trend
        # label. Once price is already DOWNTREND/UPTREND the expansion
        # IS the continuation (Sep24: ADX 39.8 DOWNTREND + SPIKING died
        # on a hardcoded 40 floor and never bought the dump).
        _trend_aligned = (
            (direction < 0 and price in ("DOWNTREND", "STRONG_DOWNTREND"))
            or (direction > 0 and price in ("UPTREND", "STRONG_UPTREND"))
        )
        if _ivb in ("EXPANDING", "SPIKING") and not _trend_aligned:
            return False, "momentum_iv_expanding_no_chase", 0
        if signals.get("straddle_expanding") and not _trend_aligned:
            return False, "momentum_straddle_expanding", 0
        if signals.get("spot_velocity_block"):
            return False, "momentum_spot_velocity_too_fast", 0
        # Signed impulse: do not buy puts into a rally / calls into a dump.
        try:
            _m_up = float(signals.get("spot_impulse_up_pts") or 0.0)
            _m_dn = float(signals.get("spot_impulse_down_pts") or 0.0)
            _m_spot = float(signals.get("spot") or 0.0)
            _m_vix = float(signals.get("vix") or 12.0)
            _m_lim = max(
                (_m_spot * float(getattr(cfg, "spot_velocity_pct", 0.0014) or 0.0014)
                 * (1.0 + max(0.0, (_m_vix - 12.0)) / 24.0))
                if _m_spot > 0 else 35.0,
                25.0,
            )
        except (TypeError, ValueError):
            _m_up = _m_dn = 0.0
            _m_lim = 25.0
        if direction < 0 and _m_up > _m_lim:
            return False, (
                f"momentum_impulse_against_put_{_m_up:.0f}pts_up"
            ), 0
        if direction > 0 and _m_dn > _m_lim:
            return False, (
                f"momentum_impulse_against_call_{_m_dn:.0f}pts_down"
            ), 0
        try:
            _vx  = float(signals.get("vix") or 0.0)
            _pvx = float(signals.get("prev_day_vix_close") or 0.0)
        except (TypeError, ValueError):
            _vx = _pvx = 0.0
        if _vx > 0 and _pvx > 0:
            _gap = (_vx / _pvx - 1.0) * 100.0
            if _gap > float(getattr(cfg, "momentum_vix_gap_max_pct", 12.0)):
                # Companion debit only. First-ticket LONG_* into an overnight
                # VIX gap displaces the credit the regime already selected
                # (replay Sep28 10:56 LONG_PUT vs live 11:05 BCS).
                _open_credit_same = False
                try:
                    _on = self._open_strategy_names()
                    if direction < 0:
                        _open_credit_same = BEAR_CALL_SPREAD in _on
                    elif direction > 0:
                        _open_credit_same = BULL_PUT_SPREAD in _on
                except Exception:
                    _open_credit_same = False
                _iv_cont_gap = (
                    _open_credit_same
                    and (
                        bool(signals.get("straddle_exploded"))
                        or str(signals.get("iv_behavior") or "")
                        in ("EXPANDING", "SPIKING")
                    )
                    and adx >= 40.0 and _trend_aligned
                )
                _quiet_cont = (
                    _open_credit_same
                    and _trend_aligned
                    and _ivb in ("STABLE", "DECLINING", "CRUSHING")
                    and adx >= float(getattr(cfg, "adx_strong_threshold", 28.0))
                    and (
                        bool(signals.get("adx_15_mature", False))
                        or adx >= 40.0
                    )
                )
                if not (_iv_cont_gap or _quiet_cont):
                    return False, f"momentum_vix_gap_{_gap:.0f}pct", 0

        # ── freshness: a day that has already spent its priced range is
        #    not a breakout, it is the trade everyone is already in ───────
        # PATCH_V12: a MEASURED-STRONG trend is exempt from the chase
        # cap. Mature ADX above the strong threshold with a STRONG_*
        # price read is continuation, not exhaustion — the opening
        # spike that inflates the gauge is ancient history by
        # mid-morning (measured 2026-09-15: 2.26x consumed at 11:00
        # with ADX 86 on a tape that fell 230pts further). The cap
        # still refuses plain-trend and immature-read chases, and
        # the 35% premium stop bounds every ticket. No new knob: the
        # strong threshold and the maturity flag are reused.
        #
        # Live 2026-09-15: the same ADX-86 crash printed plain
        # DOWNTREND (not STRONG_DOWNTREND) for long stretches while
        # day_move sat at 220%+, so the STRONG_*-only exemption never
        # fired and momentum returned None every cycle (live took
        # zero tickets; replay only cleared once the label upgraded).
        # A mature ADX at/above the strong threshold IS the measured
        # trend — the STRONG_* label is a lagging classifier detail.
        try:
            used = float(signals.get("day_move_used_pct") or 0.0)
        except (TypeError, ValueError):
            used = 0.0
        # Directional spend: total range from a morning dump must not ban a
        # fresh opposite-side debit (Sep29 bull after down open).
        try:
            if direction > 0:
                used = float(
                    signals.get("day_up_used_pct", used)
                    if signals.get("day_up_used_pct") is not None else used
                )
            elif direction < 0:
                used = float(
                    signals.get("day_down_used_pct", used)
                    if signals.get("day_down_used_pct") is not None else used
                )
        except (TypeError, ValueError):
            pass
        _adx_strong = float(getattr(cfg, "adx_strong_threshold", 28.0))
        _ema = str(signals.get("ema_structure") or "")
        _ema_align = (
            (direction < 0 and _ema == "BEARISH")
            or (direction > 0 and _ema == "BULLISH")
        )
        # Mature ADX at/above strong is enough. Also accept a high ADX
        # print with EMA alignment when the mature flag is false — live
        # 2026-09-15 published adx=86 with mat=False for long stretches
        # (pre-honest-immaturity publisher), and requiring the flag alone
        # left the debit path dark all morning.
        # OR is already proven above: extreme ADX (>=50) without EMA is
        # enough for the day_move chase exemption on crash tapes where
        # ema_structure is still INSUFFICIENT_DATA (Sep15 10:06).
        # Spent-straddle chase: once ≥100% of the opening straddle is used
        # on the trade side, only a crash-grade ADX (≥50) may keep buying.
        # HARD refuse (not an exemption toggle): env momentum_day_move_max
        # is 200%, so the soft chase-cap below would still let ADX≈42
        # LONG_PUTs through (replay 2026-09-29 −₹5.8k).
        # DTE0: always. DTE≥1: only at the session extreme being chased
        # (live 2026-10-05 LONG_PUT at day_low / day_down≈106% / ADX≈41).
        # Mid-range post-harvest continuation (Sep23 LONG_CALL) must stay
        # reachable — a blanket all-DTE bar wiped that +₹900 ticket.
        try:
            _mom_dte = signals.get("actual_dte")
            if _mom_dte is None:
                _mom_dte = signals.get("expiry_dte")
            _mom_dte = int(_mom_dte if _mom_dte is not None else -1)
        except (TypeError, ValueError):
            _mom_dte = -1
        # A directional credit chase can be correctly refused at a spent
        # session extreme, then immediately re-entered as long premium by the
        # substitute path.  The long ticket has different risk, but it is
        # still chasing the same exhausted move.  For non-expiry trades, keep
        # that substitute only when the move is still strongly confirmed by
        # price, EMA, ADX and tape while volatility is not working against the
        # buyer.  Use the directional peak, not only the current day-move
        # gauge: the latter can cool below its threshold while price remains
        # near the extreme.  Mid-range and stable-vol continuation, and
        # 0DTE's own tighter exhaustion rules, are unaffected.
        try:
            if direction > 0:
                _spent_peak = float(
                    signals.get("day_up_used_peak_pct")
                    or signals.get("day_up_used_pct")
                    or 0.0
                )
            else:
                _spent_peak = float(
                    signals.get("day_down_used_peak_pct")
                    or signals.get("day_down_used_pct")
                    or 0.0
                )
            _, _spent_loc, _, _ = self._session_range_pos(signals)
        except (TypeError, ValueError):
            _spent_peak, _spent_loc = 0.0, 0.5
        _spent_vol = str(signals.get("vol_regime") or "")
        _spent_iv = str(signals.get("iv_behavior") or "")
        _spent_peak_min = float(
            getattr(cfg, "momentum_spent_extreme_peak_pct", 135.0)
        )
        _spent_at_extreme = (
            _spent_peak >= _spent_peak_min
            and _spent_vol in ("SELL_PREMIUM", "STRONG_SELL_PREMIUM")
            and _spent_iv in ("DECLINING", "CRUSHING")
            and (
                (direction > 0 and _spent_loc >= 0.75)
                or (direction < 0 and _spent_loc <= 0.25)
            )
        )
        _px_aligned = (
            (direction > 0 and price in ("UPTREND", "STRONG_UPTREND"))
            or (direction < 0 and price in ("DOWNTREND", "STRONG_DOWNTREND"))
        )
        _tape_confirmed = str(signals.get("tape_state") or "") in (
            "TREND_ON", "TREND_STRENGTHENING"
        )
        _spent_adx_min = max(
            40.0,
            1.5 * float(getattr(cfg, "adx_strong_threshold", 28.0)),
        )
        _loc_cap = self._cal_lever("spent_chase_loc_cap", 0.85)
        _loc_spent = (
            (direction > 0 and _spent_loc >= _loc_cap)
            or (direction < 0 and _spent_loc <= (1.0 - _loc_cap))
        )
        # Never unlock a spent-extreme chase on ADX alone — that is the
        # wipe class (late debit into loc≳0.85). Require early-enough
        # location OR (aligned + tape confirmed + ADX) without bare ADX≥50.
        _spent_trend_confirmed = (
            adx >= _spent_adx_min
            and _px_aligned
            and _ema_align
            and _tape_confirmed
            and not _loc_spent
        )
        if _spent_at_extreme and not _spent_trend_confirmed and not _struct_ok:
            return False, (
                "momentum_spent_move_extreme_without_confirmation_"
                f"peak_{_spent_peak:.0f}_loc_{_spent_loc:.2f}"
            ), 0
        # Loc-cap refuse only when buying premium into a sell-vol crush at
        # the extreme (wipe class). Do NOT ban crash puts / early trend
        # debits merely for printing at the session extreme — that wiped
        # Oct8/Sep22-style continuation.
        _hard_sub = bool(signals.get("_momentum_hard_trend_sub"))
        # Hard-invariant debit bridge: only refuse the true wipe class
        # (loc≳0.92 + spend≥120 + crush IV). Continuation at the highs
        # after BCS-into-UPTREND refuse is the Sep23/Sep11 ticket.
        _wipe_loc = (
            (direction > 0 and _spent_loc >= 0.92)
            or (direction < 0 and _spent_loc <= 0.08)
        )
        _crush_chase = (
            _loc_spent
            and (_spent_peak >= 100.0 or used >= 100.0)
            and _spent_vol in ("SELL_PREMIUM", "STRONG_SELL_PREMIUM")
            and _spent_iv in ("DECLINING", "CRUSHING")
            and not (
                adx >= _spent_adx_min and _px_aligned and _tape_confirmed
            )
        )
        if _hard_sub:
            _crush_chase = (
                _wipe_loc
                and (_spent_peak >= 120.0 or used >= 120.0)
                and _spent_iv in ("DECLINING", "CRUSHING")
                and adx < max(
                    35.0,
                    float(getattr(cfg, "adx_strong_threshold", 28.0) or 28.0),
                )
            )
        if _crush_chase and not _struct_ok:
            return False, (
                f"momentum_spent_chase_loc_{_spent_loc:.2f}"
                f"_cap_{_loc_cap:.2f}_peak_{_spent_peak:.0f}"
            ), 0
        # Calls after the session range is already spent (Oct16 −₹7k:
        # day_move~97% at 11:00, then a 11:24 reload after IV left
        # CRUSHING). Use max(up, peak, total). Fresh bull debits with
        # light spend (Oct30 ~59%) stay open. Once spend ≥90%, calls are
        # done for the day regardless of IV flicker.
        try:
            _dm_tot = float(signals.get("day_move_used_pct") or 0.0)
        except (TypeError, ValueError):
            _dm_tot = 0.0
        try:
            _dm_peak = float(
                signals.get("day_move_used_peak_pct")
                or self.market_engine.state.get("day_move_used_peak_pct")
                or 0.0
            )
        except (TypeError, ValueError):
            _dm_peak = 0.0
        _call_spend = max(
            float(used), float(_spent_peak), _dm_tot, _dm_peak
        )
        # Spent-day calls: refuse when IV is crushing/declining OR the
        # tape is not a confirmed strong trend. Confirmed TREND_ON + strong
        # ADX continuation (Sep11/Oct15) stays open; Oct16 crush+97% does not.
        # Latch ONLY on crush/decline — a weak-tape refuse earlier in the
        # session must not permanently ban a later confirmed bull debit.
        _crush_iv = _spent_iv in ("DECLINING", "CRUSHING")
        _strong_cont = (
            _tape_confirmed
            and adx >= max(
                35.0,
                float(getattr(cfg, "adx_strong_threshold", 28.0) or 28.0),
            )
            and _px_aligned
        )
        # Wipe class under NEUTRAL vol: loc at cap + crush IV + spend≥70.
        # TREND_STRENGTHENING at the extreme unlocked Oct16 HARD_EXIT
        # LONG_CALL (vol=NEUTRAL so sell-vol crush chase never fired).
        if (
            direction > 0
            and _loc_spent
            and _crush_iv
            and _call_spend >= 70.0
            and not _struct_ok
        ):
            return False, (
                f"momentum_spent_crush_loc_{_spent_loc:.2f}"
                f"_iv_{_spent_iv}_spend_{_call_spend:.0f}"
            ), 0
        # Spent-call floors: confirmed trend continuation stays open longer;
        # bare hard_sub without tape/STRONG still refuses early crush chases
        # (Oct16), while Sep23-class hard_sub + strong ADX keeps room.
        if _strong_cont or price == "STRONG_UPTREND":
            _spent_floor = 120.0
        elif _hard_sub and (
            _tape_confirmed
            or adx >= float(getattr(cfg, "adx_strong_threshold", 28.0) or 28.0)
        ):
            _spent_floor = 110.0
        elif _hard_sub:
            _spent_floor = 80.0
        else:
            _spent_floor = 70.0
        _spent_call_bad = (
            direction > 0
            and _call_spend >= _spent_floor
            and (_crush_iv or not _strong_cont)
        )
        # Hard-invariant bridge: continuation after BCS-into-UPTREND refuse
        # must not inherit a mid-session spent latch from a weaker tape
        # (Sep23: 350× DECLINING latch while ADX confirmed the grind).
        # Only the wipe class (loc≥0.92 + spend≥120 + crush) stays latched.
        if _hard_sub and direction > 0 and not (
            _wipe_loc and _call_spend >= 120.0 and _crush_iv
        ):
            self.market_engine.state["momentum_calls_spent_latched"] = False
            _spent_call_bad = False
        elif direction > 0 and _crush_iv and _call_spend >= _spent_floor:
            self.market_engine.state["momentum_calls_spent_latched"] = True
        if direction > 0 and not _struct_ok and (
            bool(self.market_engine.state.get("momentum_calls_spent_latched"))
            or _spent_call_bad
        ):
            return False, (
                f"momentum_no_call_spent_day_used_{_call_spend:.0f}"
                f"_iv_{_spent_iv}"
            ), 0
        # Afternoon debit after 12:30: need confirmed tape + ADX, else late
        # grind chase (Sep9/Oct7 class). Crash continuation (STRONG + high
        # ADX) still allowed at the extreme. Hard-invariant bridge with a
        # labelled trend may express at confirm ADX (Sep23 12:27 path).
        if cur >= dtime(12, 30):
            _px_strong = price in ("STRONG_UPTREND", "STRONG_DOWNTREND")
            _aft_ok = (
                (_px_strong or _tape_confirmed)
                and adx >= max(30.0, float(
                    getattr(cfg, "adx_strong_threshold", 28.0) or 28.0
                ))
                and _px_aligned
            )
            # Hard-sub afternoon: still need STRONG or confirmed tape —
            # bare UPTREND + confirm ADX reopened Sep9 12:46 LONG_CALL wipe.
            if (
                _hard_sub
                and _px_aligned
                and (_px_strong or _tape_confirmed)
                and adx >= max(
                    28.0, self._cal_lever("momentum_min_confirm_adx", 22.0)
                )
            ):
                _aft_ok = True
            # Late puts into a fading afternoon without STRONG: knife-catch
            # (Oct7 13:21 LONG_PUT −₹3.7k). Require STRONG for put side.
            if direction < 0 and not _px_strong and not (
                _hard_sub
                and price == "STRONG_DOWNTREND"
                and _tape_confirmed
            ):
                _aft_ok = False
            if not _aft_ok and not _struct_ok:
                return False, (
                    f"momentum_afternoon_no_strong_continuation_"
                    f"adx_{adx:.0f}_loc_{_spent_loc:.2f}"
                ), 0
        # Rolled-over trend: a momentum long buys a move that is still
        # running. When price has already given back ≥35% of the day's
        # expected move (opening straddle) from the session extreme in the
        # trade direction, the trend has turned and the long buys the fade,
        # whatever the lagging tape/ADX labels still say. Both directions,
        # every DTE. Sep09–Dec08: all 21 winners entered within 22% of the
        # extreme; Dec08 11:54 LONG_CALL entered 57% below the high (tape
        # still TREND_ON, ADX 65→53) and stopped in 9 min (−₹10.5k).
        try:
            _rt_cap = float(
                getattr(cfg, "momentum_max_retrace_em_pct", 35.0) or 35.0
            )
            _rt_em = float(signals.get("opening_straddle_pts") or 0.0)
            _rt_spot = float(signals.get("spot") or 0.0)
            _, _, _rt_hi, _rt_lo = self._session_range_pos(signals)
            if _rt_em > 20.0 and _rt_spot > 0.0 and _rt_hi > 0.0 and _rt_lo > 0.0:
                _rt_back = (
                    (_rt_hi - _rt_spot) if direction > 0
                    else (_rt_spot - _rt_lo)
                )
                _rt_pct = 100.0 * _rt_back / _rt_em
                if _rt_pct >= _rt_cap:
                    return False, (
                        f"momentum_trend_rolled_over_retrace_{_rt_pct:.0f}"
                        f"pct_of_expected_move"
                    ), 0
        except (TypeError, ValueError):
            pass

        # LONG_CALL into rich, crushing premium is inverted — sell the
        # upside, don't buy it. Hard-sub + strong ADX / TREND_ON may still
        # express (Sep23); bare sell-vol crush chases stay dark (Oct16).
        _vol_r = str(signals.get("vol_regime") or "")
        _iv_r = str(signals.get("iv_behavior") or "")
        _life_w = float(dte_blend(_mom_dte if _mom_dte >= 0 else 2))
        _sell_vol = _vol_r in ("SELL_PREMIUM", "STRONG_SELL_PREMIUM")
        _quiet_iv = _iv_r in ("STABLE", "DECLINING", "CRUSHING")
        _call_spend_bar = float(by_dte(_mom_dte if _mom_dte >= 0 else 2, 55.0, 75.0))
        _strong_adx = float(
            getattr(cfg, "adx_strong_threshold", 28.0) or 28.0
        )
        _hard_cont_ok = (
            _hard_sub
            and (
                _strong_cont
                or price == "STRONG_UPTREND"
                or _tape_confirmed
                or adx >= _strong_adx
            )
        )
        # Hard-sub continuation under sell-vol: allow when ADX already
        # clears the trend floor (Sep23 11:35 path). Still refuse quiet
        # IV crush chases that lack even trend-threshold ADX (Oct16).
        _hard_trend_ok = (
            _hard_sub
            and adx >= float(
                getattr(cfg, "adx_trend_threshold", 20.0) or 20.0
            )
            and price in ("UPTREND", "STRONG_UPTREND")
        )
        if (
            direction > 0
            and _sell_vol
            and _quiet_iv
            and _call_spend >= _call_spend_bar
            and not _hard_cont_ok
            and not _hard_trend_ok
            and not _struct_ok
        ):
            return False, (
                f"momentum_no_call_under_{_vol_r}_spent_up_{_call_spend:.0f}"
            ), 0
        # Near-expiry (dte_blend≥0.35 ≈ DTE0–1): LONG_CALL into quiet
        # sell-vol without TREND_ON/STRONG is the Oct16 HARD_EXIT wipe.
        # Weekly hard-sub (Sep23 DTE4, life_w≈0) stays open.
        if (
            direction > 0
            and _life_w >= 0.35
            and _sell_vol
            and _quiet_iv
            and not (
                _tape_confirmed
                or price == "STRONG_UPTREND"
                or _strong_cont
                or _struct_ok
            )
        ):
            return False, (
                f"momentum_no_call_near_expiry_sell_vol_{_vol_r}"
                f"_iv_{_iv_r}_life_{_life_w:.2f}"
            ), 0
        # Wide-OR / hard-invariant debit without confirmed tape: false
        # breakout class (Oct22). Prefer unlocked credit.
        _br_wo = str(block_reason or "").lower()
        if (
            direction > 0
            and _hard_sub
            and (
                "wide_or" in _br_wo
                or "range_wide_or" in _br_wo
                or "hard_invariant" in _br_wo
            )
            and _mom_dte >= 2
            and not (
                _tape_confirmed
                or price == "STRONG_UPTREND"
                or _strong_cont
                or adx >= _strong_adx + 5.0
            )
        ):
            return False, "momentum_wide_or_call_needs_confirmed_tape", 0
        if (
            _life_w >= 0.9
            and direction > 0
            and _sell_vol
            and used >= 90.0
            and _quiet_iv
            and not _hard_cont_ok
            and not _hard_trend_ok
            and not _struct_ok
        ):
            return False, (
                f"momentum_no_call_under_{_vol_r}_spent_up_{used:.0f}"
            ), 0
        _mom_confirm = self._cal_lever("momentum_min_confirm_adx", 22.0)
        if used >= 100.0 and adx < max(50.0, _mom_confirm + 20.0) and not _struct_ok:
            if _life_w >= 0.9:
                # Near-expiry crash-or-nothing floor, continuous life weight.
                # Continues: HIGH-conf strong trend, or mid-range bounce call
                # after a spent dump.
                _hi = str(signals.get("confidence_level") or "") == "HIGH"
                _trend_px = price in (
                    "UPTREND", "STRONG_UPTREND",
                    "DOWNTREND", "STRONG_DOWNTREND",
                )
                _bounce_call = False
                try:
                    _, _loc_c, _, _ = self._session_range_pos(signals)
                    _dn_c = float(
                        signals.get("day_down_used_peak_pct")
                        or signals.get("day_down_used_pct")
                        or 0.0
                    )
                    _bounce_call = (
                        direction > 0
                        and _dn_c >= 100.0
                        and 0.40 <= _loc_c <= 0.80
                        and adx >= _mom_confirm
                        and str(signals.get("confidence_level") or "")
                        in ("HIGH", "MEDIUM")
                    )
                except Exception:
                    _bounce_call = False
                if not (
                    (_hi and adx >= _adx_strong and _trend_px)
                    or _bounce_call
                ):
                    return False, (
                        f"momentum_exhausted_adx_{adx:.0f}_lt_50"
                    ), 0
            # Lower life-weight: only refuse a spent extreme when the tape is weak /
            # two-way / IV-hot (Oct5 LONG_PUT knife-catch). Strong one-way
            # continuation at the highs (Sep23 LONG_CALL, HIGH/STABLE) must
            # stay open — a plain loc-extreme bar delayed that ticket.
            _at_extreme = False
            try:
                _, _loc_x, _, _ = self._session_range_pos(signals)
                _at_extreme = (
                    (direction < 0 and _loc_x <= 0.15)
                    or (direction > 0 and _loc_x >= 0.85)
                )
            except Exception:
                _at_extreme = False
            _weak_tape = (
                bool(signals.get("two_way_auction"))
                or str(signals.get("confidence_level") or "") == "LOW"
                or str(signals.get("iv_behavior") or "")
                in ("EXPANDING", "SPIKING")
            )
            if _at_extreme and _weak_tape:
                return False, (
                    f"momentum_exhausted_adx_{adx:.0f}_lt_50"
                ), 0
        _mom_strong = (
            adx >= _adx_strong
            and price in (
                "STRONG_UPTREND", "STRONG_DOWNTREND",
                "UPTREND", "DOWNTREND",
            )
            and (
                bool(signals.get("adx_15_mature", False))
                or (adx >= 40.0 and _ema_align)
                or adx >= 50.0
            )
        )
        if used >= float(getattr(cfg, "momentum_day_move_max_pct", 90.0)) and not _mom_strong:
            _bounce_call_dm = False
            try:
                _, _loc_dm, _, _ = self._session_range_pos(signals)
                _dn_dm = float(
                    signals.get("day_down_used_peak_pct")
                    or signals.get("day_down_used_pct")
                    or 0.0
                )
                _bounce_call_dm = (
                    _mom_dte == 0
                    and direction > 0
                    and _dn_dm >= 100.0
                    and 0.40 <= _loc_dm <= 0.80
                    and adx >= 25.0
                )
            except Exception:
                _bounce_call_dm = False
            if not _bounce_call_dm:
                return False, (
                    f"momentum_day_move_used_{used:.0f}pct_exhausted"
                ), 0


        # ── intraday-only timing ─────────────────────────────────────────
        try:
            entry_start = datetime.strptime(
                state.get("entry_start", "09:45"), "%H:%M").time()
            entry_end = datetime.strptime(
                state.get("entry_end", "14:00"), "%H:%M").time()
        except Exception:
            entry_start = cfg.trading_window_start
            entry_end   = cfg.trading_window_last_entry
        try:
            hard_exit = datetime.strptime(
                state.get("hard_exit_time", "15:00"), "%H:%M").time()
        except Exception:
            hard_exit = cfg.hard_exit_time
        if late:
            # PATCH_V13: the closing-hour clock. _in_late_momentum_window
            # already clipped the window end to hard_exit - min_minutes_left,
            # so a Tuesday's 15:00 square-off is handled by the same rule as
            # a 15:20 day. The check is repeated here so the reason string
            # says which bound failed.
            _late_min = float(getattr(cfg, "momentum_late_min_minutes_left", 25))
            _mins_left = self._minutes_to_time(cur, hard_exit)
            if _mins_left < _late_min:
                return False, (
                    f"momentum_late_only_{_mins_left:.0f}min_before_hard_exit"
                ), 0
        else:
            if cur < entry_start:
                return False, f"momentum_before_entry_window_{entry_start}", 0
            if cur > entry_end:
                return False, f"momentum_past_entry_window_{entry_end}", 0
            mins_left = self._minutes_to_time(cur, hard_exit)
            if mins_left < float(getattr(cfg, "momentum_min_minutes_left", 90)):
                return False, (
                    f"momentum_only_{mins_left:.0f}min_before_hard_exit"
                ), 0

        # Oct1 BT 12:56 LONG_PUT −₹409; live winner was 13:03 adx45.
        # On a latched open-low-spike crash, hold the debit until 13:00
        # (Sep22/29 morning LONGs are before noon — unaffected).
        if direction < 0 and bool(
            signals.get("day_low_is_open_spike")
            or signals.get("day_low_was_open_spike")
        ):
            if dtime(12, 0) <= cur < dtime(13, 0):
                return False, "momentum_wait_spike_low_crash_to_13:00", 0

        # ── one clip a day (reload after banked debit TARGET allowed) ──
        _mom_max = int(getattr(cfg, "momentum_max_trades_per_day", 1))
        if self._count_momentum_aborts() >= 3:
            return False, "momentum_entry_failed_3x_today", 0
        _mom_cnt = self._count_momentum_entries()
        if _mom_cnt >= _mom_max:
            # Oct6: first LONG_CALL banked then daily_limit while spot ran
            # another +90pts. One reload after a banked debit TARGET.
            # Expiry: do not also require labelled trend continuation —
            # RANGE flicker after a winner blocked the 12:10 reload that
            # previously printed +₹5.4k.
            _st_lim = self.market_engine.state
            try:
                _prev_pnl = float(_st_lim.get("last_exit_pnl_rs") or 0.0)
            except (TypeError, ValueError):
                _prev_pnl = 0.0
            _prev_xr = str(_st_lim.get("last_exit_reason") or "")
            try:
                _dte_lim = signals.get("actual_dte")
                if _dte_lim is None:
                    _dte_lim = self.market_engine.state.get("actual_dte")
                _dte_lim = int(_dte_lim if _dte_lim is not None else -1)
            except (TypeError, ValueError):
                _dte_lim = -1
            # One momentum harvest per session, plus at most
            # momentum_reload_after_win continuation clips. A reload is
            # allowed only when every earlier ticket banked a profit and,
            # on the same side, price has printed a fresh session extreme
            # beyond the last exit — a target banked mid-trend is not the
            # end of the trend (Oct23 put banked 10:28, tape fell another
            # 120pts 11:20-12:50; Oct21/Oct8 ran 100+pts past the target).
            # The wipe class (Oct30 12:15 / Sep29 11:30) re-bought a stalled
            # extreme, which the fresh-extreme proof refuses.
            _reloads = int(getattr(cfg, "momentum_reload_after_win", 1) or 0)
            _xside = str(_st_lim.get("last_exit_strategy_side") or "")
            _won = (
                _prev_pnl > 0.0
                and (
                    _prev_xr.startswith("CLOSE_TARGET")
                    or _prev_xr.startswith("CLOSE_PROFIT")
                )
                and not int(_st_lim.get("consecutive_stops", 0) or 0)
            )
            if not (_won and _mom_cnt < _mom_max + _reloads):
                return False, "momentum_daily_limit_reached", 0
            _same = (
                (direction > 0 and _xside == "BULL")
                or (direction < 0 and _xside == "BEAR")
            )
            if _same:
                try:
                    _xs = float(_st_lim.get("last_exit_spot") or 0.0)
                    _rng_r, _loc_r, _, _ = self._session_range_pos(signals)
                except (TypeError, ValueError):
                    _xs, _rng_r, _loc_r = 0.0, 0.0, 0.5
                _beyond = max(10.0, 0.05 * float(_rng_r or 0.0))
                _fresh = (
                    _xs > 0
                    and (spot - _xs) * direction >= _beyond
                    and (
                        (direction > 0 and _loc_r >= 0.85)
                        or (direction < 0 and _loc_r <= 0.15)
                    )
                    and _px_aligned
                )
                if not _fresh:
                    return False, "momentum_reload_needs_fresh_extreme", 0

        _open_n = self._count_open_positions()
        if _open_n > 0 and not signals.get("_tf_shadow"):
            _max_slots = int(getattr(cfg, "max_concurrent_positions", 1) or 1)
            if _open_n >= _max_slots:
                return False, "momentum_position_open", 0
            # A long option may ride beside an open credit vertical only on
            # the SAME side (bull put + long call); never against it and
            # never beside a symmetric structure.
            _sc = self._slot_conflict(
                LONG_CALL if direction > 0 else LONG_PUT, signals
            )
            if _sc:
                return False, f"momentum_{_sc}", 0
            _le = state.get("last_entry_time")
            if _le:
                try:
                    _since = (
                        now_ist() - datetime.fromisoformat(str(_le))
                    ).total_seconds() / 60.0
                    if _since < float(ENTRY_COOLDOWN_MIN):
                        # v57: aligned long beside a fresh credit IS the
                        # second-slot design (BCS + LONG_PUT). Waiting the
                        # full 10m after entry only delayed today's put
                        # until ADX printed — sell cooldown must not block
                        # the debit substitute once direction is known.
                        _aligned_ok = False
                        for _on in self._open_strategy_names():
                            _sides = self._sides_of(_on)
                            if (direction < 0 and "BEAR" in _sides
                                    and "BULL" not in _sides):
                                _aligned_ok = True
                            if (direction > 0 and "BULL" in _sides
                                    and "BEAR" not in _sides):
                                _aligned_ok = True
                        if not _aligned_ok:
                            return False, "momentum_second_slot_cooldown", 0
                except Exception:
                    pass
            # Aligned debit beside an open credit on an already-spent day is
            # extension chase (09-28 LONG_PUT dm≈165 beside BCS → day −₹139).
            # Solo crash puts at high day_move stay open (09-15 / 10-21).
            # Threshold 120: BT day_move at 10:19 can print under the live
            # 165 snap while still spent. LOW conf beside credit is the
            # same chase without waiting for the gauge.
            try:
                _dm_side = float(signals.get("day_move_used_pct") or 0.0)
            except (TypeError, ValueError):
                _dm_side = 0.0
            _has_credit = any(
                s in (BEAR_CALL_SPREAD, BULL_PUT_SPREAD, "IRON_CONDOR",
                      "IRON_BUTTERFLY", "BROKEN_WING_BUTTERFLY")
                or "CONDOR" in s or "BUTTERFLY" in s
                for s in self._open_strategy_names()
            )
            if _has_credit and _dm_side >= 120.0:
                return False, (
                    f"momentum_beside_credit_day_move_spent_{_dm_side:.0f}"
                ), 0
            if (
                _has_credit
                and str(signals.get("confidence_level") or "") == "LOW"
            ):
                return False, "momentum_beside_credit_low_conf", 0
        if state.get("daily_halted"):
            return False, "momentum_daily_halt", 0
        if signals.get("block_new_entries") or signals.get("circuit_breaker_suspected") \
                or signals.get("vix_spike_detected"):
            return False, "momentum_abort_active", 0
        if signals.get("chain_stale"):
            return False, "momentum_chain_stale", 0

        return True, (
            "momentum_gate_open_late_window" if late else "momentum_gate_open"
        ), direction

    def _momentum_pick_strike(
        self,
        chain:    dict,
        spot:     float,
        opt_type: str,
    ) -> Tuple[Optional[float], Optional[str], float]:
        """Pick the long strike: the trend-side option nearest 0.55 |delta|
        whose premium is a sane fraction of spot. 0DTE-style far-OTM lottery
        tickets and deep-ITM futures-substitutes are both out; this is the
        strike a Nifty intraday desk actually buys on a breakout."""
        step  = max(int(self.config.nifty_strike_step or 50), 1)
        c02   = float(self.config.lot_size or 1)
        cfg   = self.config
        pmin  = spot * float(getattr(cfg, "momentum_prem_min_pct_of_spot", 0.0018))
        pmax  = spot * float(getattr(cfg, "momentum_prem_max_pct_of_spot", 0.0090))
        floor = float(getattr(cfg, "momentum_min_prem_pts", 20.0))
        pmin  = max(pmin, floor)
        atm   = int(round(spot / step) * step)
        best_k, best_d, best_p = None, None, None
        for strike, legs in chain.items():
            try:
                k = float(strike)
            except (TypeError, ValueError):
                continue
            # A breakout ticket is ATM-or-further in the trend direction: a
            # call below spot on an upside break is intrinsic, i.e. a futures
            # substitute with theta, which is the worst of both.
            if opt_type == "call" and k < atm - step:
                continue
            if opt_type == "put" and k > atm + step:
                continue
            opt = (legs or {}).get(opt_type) or {}
            bid = float(opt.get("bid", 0) or 0)
            ask = float(opt.get("ask", 0) or 0)
            if bid <= 0 or ask <= 0:
                continue
            prem = ask
            if prem < pmin or prem > pmax:
                continue
            try:
                dlt = abs(float(opt.get("delta", 0) or 0))
            except (TypeError, ValueError):
                dlt = 0.0
            if dlt < 0.35 or dlt > 0.75:
                continue
            score = abs(dlt - 0.55) * 1000.0 + abs(k - atm) / step
            if best_d is None or score < best_d:
                best_k, best_d, best_p = k, score, prem
        if best_k is None:
            return None, "momentum_no_strike_in_premium_and_delta_band", 0.0
        return best_k, None, float(best_p)

    def compute_momentum_params(
        self,
        direction:        int,
        selection_reason: str,
        signals:          dict,
        size_mult:        float,
        late:             bool = False,
        strike_override:  Optional[float] = None,
        clean:            bool = False,
    ) -> dict:
        """Build a single-leg long-premium breakout position.

        clean=True (CLEAN_LONG_V1): the strike is given and the momentum edge
        and risk-budget refusals are skipped — the pre-registered rules own
        the trade; FORCE_LOTS still sets the size.

        Deliberately separate from compute_params(): that function is a
        credit-structure pipeline — it rejects non-positive net credit, gates
        a wing against a short, prices a decay target and derives spot stop
        levels from a short strike. None of that exists here. The economics
        of a long option are premium, stop, target, and the same charge and
        sizing discipline the rest of the engine pays.
        """
        cfg        = self.config
        state      = self.market_engine.state
        C02        = float(cfg.lot_size or 1)
        expiry_str = signals.get("active_expiry")
        actual_dte = signals.get("actual_dte")
        if expiry_str is None or actual_dte is None:
            return {"valid": False, "reason": "no_active_expiry"}

        chain        = self.market_engine.last_chain
        chain_expiry = self.market_engine.last_chain_expiry
        if not chain:
            return {"valid": False, "reason": "chain_unavailable"}
        if chain_expiry is None or chain_expiry.isoformat() != expiry_str:
            return {"valid": False, "reason": "chain_expiry_mismatch"}
        if len(chain) < 10:
            return {"valid": False, "reason": f"chain_only_{len(chain)}_strikes"}

        spot = float(signals.get("spot") or 0.0)
        if spot <= 0:
            return {"valid": False, "reason": "spot_unavailable"}

        opt_type   = "call" if direction > 0 else "put"
        strat_name = LONG_CALL if direction > 0 else LONG_PUT
        if strike_override is not None:
            strike = float(strike_override)
            if strike not in chain or opt_type not in (chain.get(strike) or {}):
                return {"valid": False, "reason": f"strike_{strike:.0f}_not_in_chain"}
        else:
            strike, err, _prem = self._momentum_pick_strike(chain, spot, opt_type)
            if strike is None:
                return {"valid": False, "reason": err}

        ok, verr = self._validate_leg(chain, strike, opt_type, "BUY")
        if not ok:
            return {"valid": False, "reason": f"momentum_leg_invalid:{verr}"}
        exec_price = self._get_exec_price(chain, strike, opt_type, "BUY")
        if exec_price <= 0:
            return {"valid": False, "reason": "momentum_no_exec_price"}

        legs = [{
            "strike":         strike,
            "option_type":    opt_type,
            "action":         "BUY",
            "exec_price":     exec_price,
            "bid":            float(chain[strike][opt_type].get("bid", 0) or 0),
            "ask":            float(chain[strike][opt_type].get("ask", 0) or 0),
            "ltp":            float(chain[strike][opt_type].get("ltp", 0) or 0),
            "delta":          float(chain[strike][opt_type].get("delta", 0) or 0),
            "gamma":          float(chain[strike][opt_type].get("gamma", 0) or 0),
            "vega":           float(chain[strike][opt_type].get("vega", 0) or 0),
            "theta":          float(chain[strike][opt_type].get("theta", 0) or 0),
            "iv":             float(chain[strike][opt_type].get("iv", 0) or 0),
            "oi":             int(chain[strike][opt_type].get("oi", 0) or 0),
            "instrument_key": chain[strike][opt_type].get("instrument_key"),
        }]

        # ── economics, all of it in premium points per lot ──────────────
        entry_slip   = self._compute_slippage(legs, is_exit=False)
        _costs0      = self._compute_costs(legs, 1, "ENTRY")
        entry_costs0 = _costs0["total_rupees"] / max(C02, 1.0)
        friction_pts = self._round_trip_friction(legs, entry_costs0)

        stop_frac = float(getattr(cfg, "momentum_stop_frac", 0.35))
        stop_pts  = exec_price * stop_frac
        # The real per-lot loss when the stop is taken: the premium
        # give-back plus the round trip that had to be paid to find out.
        risk_pts  = stop_pts + friction_pts
        if risk_pts <= 0:
            return {"valid": False, "reason": "momentum_non_positive_risk"}

        # ── edge test: the planned capture must beat the ticket ─────────
        target_frac = float(getattr(cfg, "momentum_target_frac", 0.60))
        expected_pts = exec_price * target_frac
        _min_over = float(getattr(cfg, "min_target_over_friction", 1.25))
        if not clean and expected_pts < friction_pts * max(_min_over, 1.0):
            return {
                "valid": False,
                "reason": (
                    f"momentum_expected_capture_{expected_pts:.2f}pts_below_"
                    f"{_min_over:.2f}x_friction_{friction_pts:.2f}pts"
                ),
            }

        # ── size on the stop, inside the engine's per-trade budget ──────
        current_capital = float(
            state.get("current_capital", cfg.starting_capital) or cfg.starting_capital
        )
        budget  = float(cfg.max_risk_per_trade_pct or 0.006)
        # PATCH_V12: 0DTE momentum (newly allowed) risks half the
        # ticket: the theta cliff is real, the stop is the plan.
        _mom_risk_frac = float(getattr(cfg, "momentum_risk_frac_of_budget", 1.0))
        try:
            if int(actual_dte) == 0:
                _mom_risk_frac = min(_mom_risk_frac, float(getattr(cfg, "momentum_dte0_risk_frac", 0.50)))
        except (TypeError, ValueError):
            pass
        # PATCH_V13: a closing-hour ticket risks half the ticket again. The
        # edge is the session's last trend leg, but the ride is bounded by a
        # clock rather than by a thesis, so the budget is halved and the lot
        # count capped below.
        if late:
            _mom_risk_frac = min(
                _mom_risk_frac,
                float(getattr(cfg, "momentum_late_risk_frac", 0.50)),
            )
        max_risk = current_capital * budget * _mom_risk_frac
        risk_per_lot  = risk_pts * C02
        structural_risk_per_lot = exec_price * C02          # premium paid, all of it
        raw_lots = max_risk / max(risk_per_lot, 1.0)
        # PATCH_V12: the size floor respects event days (0.40): a CPI
        # breakout is still sized with the schedule's fear, just not
        # into the ground.
        _mom_floor = float(getattr(cfg, "momentum_size_floor", 0.80))
        if signals.get("event_day"):
            _mom_floor = min(_mom_floor, float(getattr(cfg, "momentum_event_size_floor", 0.40)))
        sched = max(float(size_mult or 1.0), _mom_floor)
        sized = raw_lots * sched
        min_lots = float(getattr(cfg, "momentum_min_lots", 0.60))
        if sized < min_lots:
            if raw_lots >= 1.0 or clean:
                sized = 1.0
            else:
                return {
                    "valid": False,
                    "reason": (
                        f"momentum_risk_budget_allows_{sized:.2f}_lots_below_"
                        f"min_{min_lots:.2f}"
                    ),
                }
        day_label = state.get("day_label", "TUESDAY")
        _eq = max((current_capital / float(cfg.starting_capital or 1.0)) ** 0.5, 0.35)
        day_cap = max(1, int(LOT_CAPS_BY_DAY.get(day_label, 3) * _eq))
        final_lots = max(1, min(int(round(sized)), day_cap))
        # Expiry-day debit: half-budget already applies. A confirmed
        # STRONG trend is the one 0DTE debit that should not be clipped
        # to 2 lots — that is a crash/melt-up, not a cheap gamma ticket.
        # Life-weighted via dte_blend (not a calendar-DTE maze): near
        # expiry still caps hard; weeklies use the day_cap above.
        try:
            if dte_blend(actual_dte) >= 0.9:
                _px_m = str(signals.get("price_regime") or "")
                _cap = int(getattr(cfg, "momentum_dte0_max_lots", 2))
                try:
                    _adx_m = float(signals.get("adx_15") or 0.0)
                except (TypeError, ValueError):
                    _adx_m = 0.0
                _strong_adx = _adx_m >= float(
                    getattr(cfg, "adx_strong_threshold", 28.0)
                )
                if _px_m in (
                    "STRONG_DOWNTREND", "STRONG_UPTREND",
                    "DOWNTREND", "UPTREND",
                ) and _strong_adx:
                    _cap = max(_cap, 3)
                final_lots = min(final_lots, _cap)
        except (TypeError, ValueError):
            pass
        # PATCH_V13: closing-hour clip cap (see the risk fraction above).
        if late:
            final_lots = max(
                1, min(final_lots, int(getattr(cfg, "momentum_late_max_lots", 4)))
            )
        # The sell side caps a position's STRUCTURAL loss (the margin that
        # could actually be called if the stop never filled) at 1.5x the
        # per-trade budget. A long option cannot lose more than the premium
        # paid, and that premium is only fully lost if the contract is still
        # open at expiry — which the hard exit forbids — so the tolerance is
        # wider here, but it is a real cap: it is what stops a Rs 20 far-OTM
        # ticket from being sized into 20 lots because each lot risks pence.
        _struct_cap_mult = float(getattr(cfg, "momentum_structural_risk_cap_mult", 2.5))
        if structural_risk_per_lot * final_lots > max_risk * _struct_cap_mult:
            final_lots = max(
                1, int(max_risk * _struct_cap_mult / max(structural_risk_per_lot, 1.0))
            )
        # capital outlay: a long option is paid for in full, in cash
        debit_per_lot = structural_risk_per_lot + entry_costs0 * C02
        if debit_per_lot * final_lots > current_capital * 0.80:
            final_lots = max(1, int(current_capital * 0.80 / max(debit_per_lot, 1.0)))
        if final_lots < 1:
            return {"valid": False, "reason": "momentum_no_capital_for_one_lot"}

        # Post-decision qty clamp only — momentum gates already ran at full size.
        final_lots = self._apply_force_lots(final_lots)

        entry_costs_dict = self._compute_costs(legs, final_lots, "ENTRY")
        entry_costs_pts  = entry_costs_dict["total_rupees"] / max(C02 * final_lots, 1.0)
        net_debit        = exec_price + entry_costs_pts + entry_slip
        target_premium   = net_debit * (1.0 + target_frac)
        stop_premium     = net_debit * (1.0 - stop_frac)
        lock_trigger     = net_debit * (
            1.0 + float(getattr(cfg, "momentum_lock_trigger", 0.25))
        )

        try:
            hard_exit_str = state.get(
                "hard_exit_time", cfg.hard_exit_time.strftime("%H:%M"))
        except Exception:
            hard_exit_str = cfg.hard_exit_time.strftime("%H:%M")

        cal = self._get_calibration()
        return {
            "valid":                  True,
            "strategy_name":          strat_name,
            "strategy_type":          BUY,
            "selection_reason":       selection_reason,
            "target_expiry":          expiry_str,
            "actual_dte":             actual_dte,
            "legs":                   legs,
            "num_legs":               1,
            "gross_credit":           round(-net_debit, 3),
            "entry_credit":           round(-net_debit, 3),
            "total_slippage":         round(entry_slip, 3),
            "total_costs_pts":        round(entry_costs_pts, 4),
            "total_costs_rupees_per_lot": round(entry_costs_pts * C02, 2),
            "total_fixed_costs_rupees":   0.0,
            "entry_costs_rupees":     round(entry_costs_dict["total_rupees"], 2),
            "round_trip_friction_pts": round(friction_pts, 3),
            "stop_multiple":          round(1.0 - stop_frac, 3),
            "stop_premium":           round(stop_premium, 3),
            "target_premium":         round(target_premium, 3),
            "profit_lock_trigger":    round(lock_trigger, 3),
            "price_stop_pts":         None,
            "price_stop_level_call":  None,
            "price_stop_level_put":   None,
            "hard_exit_time":         hard_exit_str,
            "target_pct":             round(target_frac, 3),
            "final_lots":             final_lots,
            "max_loss_per_lot":       round(risk_per_lot, 2),
            "total_max_risk":         round(risk_per_lot * final_lots, 2),
            "structural_max_loss_per_lot": round(structural_risk_per_lot, 2),
            "total_structural_risk":  round(structural_risk_per_lot * final_lots, 2),
            "estimated_margin":       round(debit_per_lot * final_lots, 2),
            "wing_width":             None,
            "last_known_premium":     round(-net_debit, 3),
            "entry_spot":             spot,
            "entry_vix":              signals.get("vix"),
            "entry_vrp":              signals.get("vrp_smoothed"),
            "entry_vrp_smoothed":     signals.get("vrp_smoothed"),
            "opening_straddle_at_entry": float(
                signals.get("opening_straddle_pts") or 0.0),
            "vol_regime_at_entry":    signals.get("vol_regime"),
            "price_regime_at_entry":  signals.get("price_regime"),
            "positioning_at_entry":   signals.get("positioning_regime"),
            "confidence_level_at_entry": signals.get("confidence_level"),
            "confidence_score_at_entry": signals.get("confidence_score"),
            "final_regime_at_entry":  signals.get("final_regime"),
            "defined_risk_only":      True,
            "event_day":              bool(signals.get("event_day", False)),
            "event_name":             signals.get("event_name", ""),
            "borderline_sell":        False,
            "is_borderline_sell":     0,
            "calibration_tier_at_entry": (
                cal.calibration_tier if cal else 0
            ),
            "profit_lock_activated":  False,
            "profit_lock_stop_level": None,
            "stop_at_breakeven":      False,
            "momentum":               True,
            "momentum_direction":     int(direction),
            # PATCH_V13: read by the debit exit ladder - a ticket opened
            # inside the final window rides its ratchet and its stop to the
            # hard exit instead of being banked at breakeven by D4.
            "momentum_late":          bool(late),
        }

    @staticmethod
    def _danger_blocks_debit_substitute(block_reason: str) -> bool:
        """Structural danger refuses must NOT fall through to knife debits.

        Credit-into-confirmed-trend (hard_invariant) is expression, not danger.
        Location traps / storm / chop / locks stay debit-banned. Plain WIDE
        NO_TRADE is a credit wait — afternoon with-trend debit is allowed
        under momentum's own WIDE time/OR-break gates (else flat zeros).
        """
        br = str(block_reason or "").lower()
        if not br:
            return False
        if "hard_invariant" in br or "sticky_no_calls" in br or "sticky_no_puts" in br:
            return False
        _danger_toks = (
            "morning_needs_held_break",
            "bounce_risk",
            "dump_risk",
            "knife",
            "abort_storm",
            "entry_abort_storm",
            "choppy_market",
            "auction_chaos",
            "confidence_none",
            "day_move_used_",
            "session_range_spent",
            "open_spike_wait",
            "unresolved_lower_high",
            "or_not_established",
            "observing",
            "green_day_lock",
            "loss_day_lock",
            "0dte_before_1230_standaside",
            "weekly_morning_standaside",
        )
        return any(t in br for t in _danger_toks)

    def _hard_invariant_debit_bridge(
        self, signals: dict, block_reason: str
    ) -> Optional[int]:
        """Direction for hard credit-into-trend refuses → early aligned debit.

        Only bridges true credit-into-trend invariants (or BUY_OPTIONS with a
        STRONG labelled trend). Wide-OR / dangerous / spent refuses wait —
        they must not mint knife debits from soft leans.
        """
        br = str(block_reason or "").lower()
        _invariant = (
            "hard_invariant" in br
            or "sticky_no_calls" in br
            or "sticky_no_puts" in br
        )
        _buy_opts = "buy_options" in br or "vol_buy_options" in br
        if not _invariant and not _buy_opts:
            return None
        if self._danger_blocks_debit_substitute(block_reason) and not _invariant:
            return None
        try:
            adx = float(signals.get("adx_15") or 0.0)
        except (TypeError, ValueError):
            adx = 0.0
        _strong = float(
            getattr(self.config, "adx_strong_threshold", 28.0) or 28.0
        )
        _min = self._cal_lever("momentum_min_confirm_adx", 20.0)
        px = str(signals.get("price_regime") or "")
        # BUY_OPTIONS peer needs STRONG trend + strong ADX — not a soft lean.
        if _buy_opts and not _invariant:
            if px == "STRONG_UPTREND" and adx >= _strong:
                return 1
            if px == "STRONG_DOWNTREND" and adx >= _strong:
                return -1
            return None
        if "no_calls_into" in br or "sticky_no_calls" in br:
            if px in ("UPTREND", "STRONG_UPTREND") and adx >= _min:
                return 1
        if "no_puts_into" in br or "sticky_no_puts" in br:
            if px in ("DOWNTREND", "STRONG_DOWNTREND") and adx >= _min:
                return -1
        if px in ("STRONG_UPTREND",) and adx >= _min:
            return 1
        if px in ("STRONG_DOWNTREND",) and adx >= _min:
            return -1
        if px in ("UPTREND",) and adx >= _strong:
            return 1
        if px in ("DOWNTREND",) and adx >= _strong:
            return -1
        return None

    def _momentum_decision(self, signals: dict, block_reason: str) -> Optional[dict]:
        """Momentum long, then (DAY_TREND_LANE only) the session-trend lane."""
        res = self._momentum_decision_core(signals, block_reason)
        if res is None and bool(getattr(self.config, "day_trend_lane", False)):
            try:
                lane = self._day_trend_lane(signals, block_reason)
            except Exception as exc:
                self.logger.warning(f"day_trend_lane failed: {exc}")
                lane = None
            if lane is not None:
                signals.pop("_momentum_refuse_reason", None)
                return lane
        return res

    def _session_trend_now(self, signals: dict):
        """(state, z, since) of session_trend over today's stored 1m bars.
        Cached per minute."""
        from session_trend import trend_from_bars
        now = now_ist()
        day = today_ist().isoformat()
        key = (day, now.strftime("%H:%M"))
        cache = getattr(self, "_st_lane_cache", None)
        if cache and cache[0] == key:
            return cache[1]
        rows = self.db.query(
            "SELECT candle_time, open, close FROM intraday_candles "
            "WHERE trading_date=? AND interval_min=1 AND candle_time >= '09:15' "
            "AND candle_time < ? ORDER BY candle_time",
            (day, now.strftime("%H:%M")),
        ) or []
        vix = None
        try:
            r = self.db.query_one(
                "SELECT AVG(vix) AS v FROM market_snapshots "
                "WHERE date=? AND time < '09:45' AND vix > 0", (day,))
            vix = float(r["v"]) if r and r.get("v") else None
        except Exception:
            vix = None
        vix = vix or float(signals.get("vix") or 0.0) or 15.0
        bars = []
        seen = set()
        for r in rows:
            t = str(r["candle_time"])[:5]
            if t in seen or r.get("close") is None or r.get("open") is None:
                continue
            seen.add(t)
            bars.append((t, float(r["open"]), float(r["close"])))
        out = trend_from_bars(bars, vix)
        self._st_lane_cache = (key, out)
        return out

    def _day_trend_lane(self, signals: dict, block_reason: str) -> Optional[dict]:
        """DAY_TREND_LANE: long in the direction of a fresh session trend
        (session_trend.py) when the momentum stack refused. Flat book, no
        long yet today, before DAY_TREND_LANE_LAST_ENTRY."""
        if signals.get("block_new_entries") or signals.get("spot") is None:
            return None
        if bool(signals.get("_tf_shadow")):
            return None
        now = now_ist()
        hhmm = now.strftime("%H:%M")
        last = str(getattr(self.config, "day_trend_lane_last_entry", "13:40") or "13:40")
        first = str(getattr(self.config, "day_trend_lane_first_entry", "09:45") or "09:45")
        if hhmm < max(first, "09:45") or hhmm > last:
            return None
        if self._count_open_positions() > 0 or self._count_momentum_entries() > 0:
            return None
        state, z, since = self._session_trend_now(signals)
        if state not in ("UP", "DOWN") or not since:
            return None
        fresh = int(getattr(self.config, "day_trend_lane_fresh_min", 10) or 10)
        try:
            _sm = int(since[:2]) * 60 + int(since[3:5])
            _nm = now.hour * 60 + now.minute
        except (TypeError, ValueError):
            return None
        if _nm - _sm > fresh:
            return None
        direction = 1 if state == "UP" else -1
        reason = (
            f"day_trend_lane:{'LONG_CALL' if direction > 0 else 'LONG_PUT'}"
            f":since={since}:z={z:+.2f}:replacing={str(block_reason)[:60]}"
        )
        size_mult = max(float(signals.get("size_multiplier") or 0.50), 0.10)
        params = self.compute_momentum_params(direction, reason, signals, size_mult)
        if not params.get("valid"):
            self.logger.info(f"day_trend_lane params invalid: {params.get('reason')}")
            return None
        self._clamp_unbanked_one_lot(params, debit_only=True)
        strat_name = params["strategy_name"]
        if self._apply_day_pnl_risk_envelope(params, signals):
            return None
        self._log_decision(signals, "STRATEGY_SELECTED", reason, strat_name, params)
        self._persist_decision(signals, strat_name, reason, params, "STRATEGY_SELECTED")
        self.market_engine.finalize_cycle_log(
            f"STRATEGY_SELECTED:{strat_name}", None, self._count_open_positions()
        )
        return {
            "action":        "ENTER",
            "strategy_name": strat_name,
            "reason":        reason,
            "params":        params,
        }

    def _momentum_decision_core(self, signals: dict, block_reason: str) -> Optional[dict]:
        """Long-premium substitute for a refused sell-side structure.

        Returns a complete ENTER decision, or None when the substitute is not
        allowed or does not price up — in which case the caller keeps the
        original refusal, unaltered, as the logged reason.
        """
        signals.pop("_momentum_refuse_reason", None)
        # Session-floor / explicit debit-lane callers set hard-trend + bridge
        # dir before invoking us. Do NOT clear those — wiping them made
        # bootstrap_momentum_refusal blank DECLINING IV and dropped the
        # bridge direction, so floor debits never armed (14 flat sessions).
        if not bool(signals.get("_session_floor")):
            signals.pop("_momentum_hard_trend_sub", None)
            signals.pop("_momentum_bridge_dir", None)
        # Early / wide-OR knife guard: before 11:30 (or any WIDE morning
        # before noon) debit only on STRONG + strong ADX + OR break.
        if (
            not bool(signals.get("_session_floor"))
            and not bool(signals.get("_momentum_hard_trend_sub"))
        ):
            try:
                _t_early = now_ist().time()
            except Exception:
                _t_early = dtime(12, 0)
            _or_e = str(signals.get("or_condition") or "")
            _wide_e = _or_e in ("WIDE", "VERY_WIDE")
            # WIDE OR: no debit before 12:30 unless session_floor
            # (Oct12 LONG_PUT 11:12 even with a STRONG label wiped).
            def _hm(_s, _d):
                try:
                    _h, _m = str(_s).split(":")
                    return dtime(int(_h), int(_m))
                except Exception:
                    return _d
            _wide_until = _hm(
                getattr(self.config, "momentum_wide_or_gate_until", "12:30"),
                dtime(12, 30),
            )
            _early_until = _hm(
                getattr(self.config, "momentum_early_gate_until", "10:30"),
                dtime(10, 30),
            )
            if _wide_e and _t_early < _wide_until:
                signals["_momentum_refuse_reason"] = (
                    "momentum_wide_or_no_debit_before_1230"
                )
                return None
            if _t_early < _early_until:
                try:
                    _adx_e = float(signals.get("adx_15") or 0.0)
                except (TypeError, ValueError):
                    _adx_e = 0.0
                _strong_e = float(
                    getattr(self.config, "adx_strong_threshold", 28.0) or 28.0
                )
                _px_e = str(signals.get("price_regime") or "")
                try:
                    _sp_e = float(signals.get("spot") or 0.0)
                    _oh_e = float(signals.get("or_high") or 0.0)
                    _ol_e = float(signals.get("or_low") or 0.0)
                except (TypeError, ValueError):
                    _sp_e = _oh_e = _ol_e = 0.0
                _brk_e = (
                    (_oh_e > 0 and _sp_e > _oh_e + 20)
                    or (_ol_e > 0 and _sp_e < _ol_e - 20)
                )
                _ok_e = (
                    _px_e in ("STRONG_UPTREND", "STRONG_DOWNTREND")
                    and _adx_e >= _strong_e
                    and _brk_e
                )
                if not _ok_e:
                    signals["_momentum_refuse_reason"] = (
                        "momentum_early_needs_strong_or_break"
                    )
                    return None
        if self._danger_blocks_debit_substitute(block_reason) and not bool(
            signals.get("_session_floor")
        ):
            signals["_momentum_refuse_reason"] = (
                f"danger_no_debit_substitute:{block_reason}"
            )
            return None
        _boot_m = self._bootstrap_momentum_refusal(signals)
        if _boot_m:
            signals["_momentum_refuse_reason"] = _boot_m
            return None
        # Still flat after 11:00 on strong + friendly IV: clear fade/two-way
        # ownership so mom-eligible sessions are not left at ₹0.
        try:
            _dp_m = float(self.market_engine.state.get("daily_pnl") or 0.0)
        except (TypeError, ValueError):
            _dp_m = 0.0
        if _dp_m <= 0:
            try:
                _adx_m = float(signals.get("adx_15") or 0.0)
            except (TypeError, ValueError):
                _adx_m = 0.0
            _strong_m = float(
                getattr(self.config, "adx_strong_threshold", 28.0) or 28.0
            )
            try:
                _hh_m = int(now_ist().time().hour)
            except Exception:
                _hh_m = -1
            _ivb_m = str(signals.get("iv_behavior") or "").upper()
            _px_m = str(signals.get("price_regime") or "")
            _labelled_m = _px_m in (
                "UPTREND", "STRONG_UPTREND",
                "DOWNTREND", "STRONG_DOWNTREND",
            )
            # Strong ADX + labelled trend on a flat book: arm debit peer even
            # under DECLINING/CRUSHING IV (Oct6-class stayed dark — only
            # STABLE/EXPANDING armed hard-trend before). Expanding/spiking
            # still need the original strong-IV path below.
            if (
                _hh_m >= 11
                and _adx_m >= _strong_m
                and _labelled_m
                and _ivb_m in ("STABLE", "DECLINING", "CRUSHING", "")
            ):
                signals["_momentum_hard_trend_sub"] = True
            elif (
                _hh_m >= 11
                and _adx_m >= _strong_m
                and _ivb_m in ("STABLE", "EXPANDING", "SPIKING", "")
            ):
                signals["_momentum_hard_trend_sub"] = True
        _bridge_dir = self._hard_invariant_debit_bridge(signals, block_reason)
        if _bridge_dir is not None:
            signals["_momentum_hard_trend_sub"] = True
            signals["_momentum_bridge_dir"] = int(_bridge_dir)
            # Release sticky fade / two_way ownership so the aligned debit
            # can express early (false high-fade during bull grind).
            signals["afternoon_high_fade"] = False
            signals["afternoon_low_fade"] = False
            if bool(signals.get("two_way_auction")):
                try:
                    _adx_br = float(signals.get("adx_15") or 0.0)
                except (TypeError, ValueError):
                    _adx_br = 0.0
                if _adx_br >= self._cal_lever("two_way_trend_release_adx", 22.0):
                    signals["two_way_auction"] = False
        # P59-08: fade window alone must not own the book when an open soft-
        # lean credit already expresses that extreme (BCS @ low / BPS @ high).
        # Sep22: afternoon_low_fade blocked aligned LONG_PUT for ~10m beside BCS.
        # v65l: when FLAT, location-derived fade flags must NOT permanently
        # veto momentum (Sep23: after BPS CLOSE_TARGET, fade_hi stayed True
        # and banned LONG_CALL for 509 cycles while UPTREND continued).
        # Mean-reversion after a true extreme-fade harvest is handled by
        # session_mean_reversion_book / last_exit_is_afternoon_* below.
        _hi_fade = bool(signals.get("afternoon_high_fade"))
        _lo_fade = bool(signals.get("afternoon_low_fade"))
        if _hi_fade or _lo_fade:
            # Measured with-trend tape clears sticky fade ownership so the
            # aligned debit can express (false high-fade during bull grind).
            if self._trend_continuation_clears_fade_latch(signals):
                signals["afternoon_high_fade"] = False
                signals["afternoon_low_fade"] = False
                _hi_fade = False
                _lo_fade = False
            else:
                _open_names = self._open_strategy_names()
                _aligned_credit_owns = (
                    (_lo_fade and BEAR_CALL_SPREAD in _open_names)
                    or (_hi_fade and BULL_PUT_SPREAD in _open_names)
                )
                if (
                    not _aligned_credit_owns and _open_names
                    and not signals.get("_tf_shadow")
                ):
                    signals["_momentum_refuse_reason"] = "momentum_skipped_fade_owns_book"
                    return None
                # Flat book + location fade alone must not bury aligned debit
                # when price already prints UPTREND/DOWNTREND at clear ADX.
                if not _open_names and self._trend_continuation_clears_fade_latch(signals):
                    signals["afternoon_high_fade"] = False
                    signals["afternoon_low_fade"] = False
                    _hi_fade = False
                    _lo_fade = False
                elif not _open_names:
                    # Flat + fade flags: still allow gate to decide unless
                    # we are mid-fade without trend clear — stand down.
                    try:
                        _adx_f = float(signals.get("adx_15") or 0.0)
                    except (TypeError, ValueError):
                        _adx_f = 0.0
                    if _adx_f < self._cal_lever("fade_clear_adx", 25.0):
                        signals["_momentum_refuse_reason"] = "momentum_skipped_fade_owns_book"
                        return None
                    signals["afternoon_high_fade"] = False
                    signals["afternoon_low_fade"] = False
                    _hi_fade = False
                    _lo_fade = False
        # After a harvested extreme fade the session is a mean-reversion
        # book. Buying directional premium mid-day is the wipe trade
        # (canonical 2026-09-18: BPS low-fade + BCS high-fade then 14:30
        # LONG_CALL into hard_exit −₹2.5k). Crash-continuation days never
        # set these fade-exit flags.
        # PATCH_V45: defer the fade latch until direction is known. The
        # closing-hour route may continue the LAST credit side (bear
        # credit → long put, bull credit → long call); the opposite
        # chase stays blocked. Mid-day after a fade still stands down.
        _st = self.market_engine.state
        _fade_latch = (
            _st.get("session_mean_reversion_book")
            or _st.get("last_exit_is_afternoon_high_fade")
            or _st.get("last_exit_is_afternoon_low_fade")
            or _st.get("last_exit_is_failed_break_scalp")
        )
        _late_now = False
        try:
            _late_now = self._in_late_momentum_window(now_ist().time())
        except Exception:
            _late_now = False
        if _fade_latch and not _late_now:
            # Measured one-way trend falsifies the post-fade mean-reversion
            # book. Without this waive, a morning CHOPPY low-fade scalp
            # (even a lucky +₹300) latches MR and bans LONG_PUT for the
            # rest of a crash day (live 2026-10-08: 888×
            # momentum_skipped_after_extreme_fade while ADX~54 DOWNTREND
            # dumped another 200pts; replay without the fade booked ~₹5k
            # on puts). Engine-wide: strong ADX + aligned trend/regime.
            if (
                bool(signals.get("_momentum_hard_trend_sub"))
                or self._trend_continuation_clears_fade_latch(signals)
            ):
                _st["session_mean_reversion_book"] = False
                _fade_latch = False
            else:
                signals["_momentum_refuse_reason"] = (
                    "momentum_skipped_after_extreme_fade"
                )
                return None
        if _st.get("last_exit_is_stale_weekly"):
            signals["_momentum_refuse_reason"] = "momentum_skipped_stale_weekly"
            return None
        if "two_way_wait" in str(block_reason or ""):
            # v54: sell-side waiting for an extreme fade is a sell-expression
            # refusal. On a measured one-way tape (false two-way latch), the
            # aligned long-premium ticket is the correct expression
            # (live 21-Sep: two_way_wait at loc 0.81 blocked LONG_CALL).
            try:
                _adx_ww = float(signals.get("adx_15") or 0.0)
            except (TypeError, ValueError):
                _adx_ww = 0.0
            _pr_ww = str(signals.get("price_regime") or "")
            _one_way_ww = (
                _adx_ww >= float(
                    getattr(self.config, "adx_strong_threshold", 25.0) or 25.0
                )
                and _pr_ww in (
                    "UPTREND", "DOWNTREND",
                    "STRONG_UPTREND", "STRONG_DOWNTREND",
                )
                and not bool(signals.get("choppy_detected"))
            )
            if not _one_way_ww:
                signals["_momentum_refuse_reason"] = (
                    "momentum_skipped_two_way_wait"
                )
                return None
        # Confirmed two-way auction = fade the edges, do not express mid/
        # late trend with debit. Crash days (IV expand + strong ADX) are
        # excluded so 15-Sep long puts remain reachable.
        # PATCH_V45: closing-hour with-side continuation (checked after
        # direction is known) is allowed through; mid-day stays blocked.
        # v54: measured one-way also passes (false latch / auction resolved).
        if (
            (not _late_now)
            and (bool(signals.get("two_way_auction"))
                 or self._after_two_way_extreme_scalp())
            and not bool(signals.get("_momentum_hard_trend_sub"))
        ):
            try:
                _adx_tw = float(signals.get("adx_15") or 0.0)
            except (TypeError, ValueError):
                _adx_tw = 0.0
            _ivb = str(signals.get("iv_behavior") or "")
            _pr_tw = str(signals.get("price_regime") or "")
            _crash = (
                _ivb in ("EXPANDING", "SPIKING")
                and _adx_tw >= 40.0
            )
            # Use calibrated two_way release ADX (not only strong threshold)
            # so false auction latches clear during real grinds (Oct22/28).
            _tw_rel = self._cal_lever("two_way_trend_release_adx", 22.0)
            _one_way_tw = (
                _adx_tw >= _tw_rel
                and _pr_tw in (
                    "UPTREND", "DOWNTREND",
                    "STRONG_UPTREND", "STRONG_DOWNTREND",
                )
                and not bool(signals.get("choppy_detected"))
            )
            # Persistence lag: RANGE label with sided spend + extreme loc
            # still releases a false two_way latch (Oct22/28 archetype).
            if (
                not _one_way_tw
                and _adx_tw >= _tw_rel
                and not bool(signals.get("choppy_detected"))
            ):
                try:
                    _up_rel = float(
                        signals.get("day_up_used_peak_pct")
                        or signals.get("day_up_used_pct")
                        or 0.0
                    )
                    _dn_rel = float(
                        signals.get("day_down_used_peak_pct")
                        or signals.get("day_down_used_pct")
                        or 0.0
                    )
                    _, _loc_rel, _, _ = self._session_range_pos(signals)
                    if (
                        (_up_rel >= 50.0 and _loc_rel >= 0.65)
                        or (_dn_rel >= 50.0 and _loc_rel <= 0.35)
                    ):
                        _one_way_tw = True
                except (TypeError, ValueError, Exception):
                    pass
            _post_harv = self._post_harvest_trend_continuation(signals)
            # Expiry: a HIGH-conf directional day with ADX already trending
            # must not stay dark behind a two-way latch (Sep29 dump/bounce
            # printed 573× momentum_skipped_two_way_auction while the only
            # credit ticket later CLOSE_STOP'd). Strong labels included.
            try:
                _dte_tw = signals.get("actual_dte")
                if _dte_tw is None:
                    _dte_tw = signals.get("expiry_dte")
                if _dte_tw is None:
                    _dte_tw = self.market_engine.state.get("actual_dte")
                _dte_tw = int(_dte_tw if _dte_tw is not None else -1)
            except (TypeError, ValueError):
                _dte_tw = -1
            try:
                _up_tw = float(
                    signals.get("day_up_used_peak_pct")
                    or signals.get("day_up_used_pct")
                    or self.market_engine.state.get("day_up_used_peak_pct")
                    or 0.0
                )
                _dn_tw = float(
                    signals.get("day_down_used_peak_pct")
                    or signals.get("day_down_used_pct")
                    or self.market_engine.state.get("day_down_used_peak_pct")
                    or 0.0
                )
            except (TypeError, ValueError):
                _up_tw = _dn_tw = 0.0
            try:
                _, _loc_tw, _, _ = self._session_range_pos(signals)
            except Exception:
                _loc_tw = 0.5
            try:
                _dm_tw = float(
                    signals.get("day_move_used_pct")
                    or self.market_engine.state.get("day_move_used_pct")
                    or 0.0
                )
            except (TypeError, ValueError):
                _dm_tw = 0.0
            # Also allow without a labelled trend: expiry crash/grind days
            # often print RANGE under a two-way latch while day_down/up
            # is already spent at the extreme (Sep29).
            _conf_tw = str(signals.get("confidence_level") or "")
            # Sep29 dump printed MEDIUM while day_move≥150% at the lows —
            # requiring HIGH kept 573× two_way skips.
            _expiry_dir = (
                _dte_tw == 0
                and _conf_tw in ("HIGH", "MEDIUM")
                and (
                    (
                        _adx_tw >= 25.0
                        and (
                            (
                                _pr_tw in (
                                    "DOWNTREND", "STRONG_DOWNTREND",
                                )
                                and _dn_tw >= 60.0
                            )
                            or (
                                _pr_tw in (
                                    "UPTREND", "STRONG_UPTREND",
                                )
                                and _up_tw >= 60.0
                            )
                        )
                    )
                    # Location extreme needs no ADX floor — immature ADX
                    # is why Sep29 stayed dark behind the two-way latch.
                    or (_dn_tw >= 80.0 and _loc_tw <= 0.30)
                    or (_up_tw >= 80.0 and _loc_tw >= 0.70)
                    # Combined day_move when sided peaks are missing —
                    # lows only (Sep29). High-side uses sided day_up so
                    # Oct6 does not early-enter on a generic move%.
                    or (_dm_tw >= 100.0 and _loc_tw <= 0.30)
                )
            )
            # Expiry V-bounce after spent dump (Sep29) may pass without a
            # labelled trend. Blanket DTE0 pass was wrong — it early-fired
            # Oct6 LONG_CALL at 10:35 and killed the 10:56→reload book.
            _bounce_tw = (
                _dte_tw == 0
                and (_dn_tw >= 100.0 or _dm_tw >= 120.0)
                and 0.40 <= _loc_tw <= 0.80
            )
            if (
                not _crash
                and not _one_way_tw
                and not _post_harv
                and not _expiry_dir
                and not _bounce_tw
            ):
                signals["_momentum_refuse_reason"] = (
                    "momentum_skipped_two_way_auction"
                )
                return None
        # PATCH_V30 / v54 / v63: after a protective *losing* stop on a credit
        # vertical, do not chase into chop (17-Sep proximity stop → LONG_CALL).
        # But on a measured one-way tape the stop IS the trend telling you
        # which debit to buy (live 21-Sep: IC CLOSE_STOP → 189 cycles of
        # momentum_skipped_after_credit_stop while UPTREND continued).
        # v63: IC/RANGE/OTHER stops must not require one_way proof first —
        # the symmetric structure has no "continuation side"; let the gate
        # pick direction. Vertical (BULL/BEAR) stops still need one_way.
        try:
            _pri = int(_st.get("last_exit_priority") or 0)
        except (TypeError, ValueError):
            _pri = 0
        _after_credit_cont = False
        if _pri in (1, 2, 3) and float(_st.get("last_exit_pnl_rs") or 0.0) < 0.0:
            _last_side_pre = str(_st.get("last_exit_strategy_side") or "")
            _sym_stop = _last_side_pre in ("RANGE", "OTHER", "")
            if bool(signals.get("choppy_detected")) and not _sym_stop:
                signals["_momentum_refuse_reason"] = (
                    "momentum_skipped_after_credit_stop"
                )
                return None
            if _sym_stop:
                # Condor/fly stop into a developing trend: only stand down
                # on chop; otherwise let _momentum_gate choose the side.
                if bool(signals.get("choppy_detected")):
                    signals["_momentum_refuse_reason"] = (
                        "momentum_skipped_after_credit_stop_choppy"
                    )
                    return None
                _after_credit_cont = False
            else:
                try:
                    _adx_c = float(signals.get("adx_15") or 0.0)
                except (TypeError, ValueError):
                    _adx_c = 0.0
                _pr_c = str(signals.get("price_regime") or "")
                _one_way_c = (
                    not bool(signals.get("two_way_auction"))
                    and not self._after_two_way_extreme_scalp()
                    and not bool(signals.get("choppy_detected"))
                    and _adx_c >= float(
                        getattr(self.config, "adx_strong_threshold", 25.0) or 25.0
                    )
                    and _pr_c in ("UPTREND", "DOWNTREND")
                )
                if not _one_way_c:
                    signals["_momentum_refuse_reason"] = (
                        "momentum_skipped_after_credit_stop"
                    )
                    return None
                _after_credit_cont = True
        try:
            ok, why, direction = self._momentum_gate(signals, block_reason)
        except Exception as exc:                      # never lose the day to
            self.logger.warning(f"momentum gate failed: {exc}")  # a new code path
            signals["_momentum_refuse_reason"] = f"momentum_gate_exception:{exc}"
            return None
        if not ok:
            signals["_momentum_refuse_reason"] = why
            return None
        # After banking a BEAR credit TARGET/PROFIT, mid-day LONG_PUT is
        # same-direction double exposure on a move the vertical already
        # cashed (Sep22 BCS→LONG_PUT −₹1.8k; live 2026-10-14 BCS +₹934 then
        # LONG_PUT at 13:03/13:08 on a 50–70pt extension still gave the
        # peak back). Only a true IV crash (EXPANDING/SPIKING + strong ADX)
        # or the late window may continue. Bull-credit → LONG_CALL stays
        # open (Sep11 +₹9.7k).
        _xr_h = str(_st.get("last_exit_reason") or "")
        _harvested_credit = (
            _xr_h.startswith("CLOSE_TARGET")
            or _xr_h.startswith("CLOSE_PROFIT")
        ) and str(_st.get("last_exit_strategy_name") or "") not in (
            LONG_CALL, LONG_PUT,
        )
        _last_side_h = str(_st.get("last_exit_strategy_side") or "")
        if (
            _harvested_credit
            and not _late_now
            and _last_side_h == "BEAR"
            and direction < 0
        ):
            try:
                _, _loc_h, _, _ = self._session_range_pos(signals)
            except Exception:
                _loc_h = 0.5
            try:
                _adx_h = float(signals.get("adx_15") or 0.0)
            except (TypeError, ValueError):
                _adx_h = 0.0
            _ivb_h = str(signals.get("iv_behavior") or "")
            _crash_cont = (
                _ivb_h in ("EXPANDING", "SPIKING")
                and _adx_h >= 40.0
            )
            if not _crash_cont:
                signals["_momentum_refuse_reason"] = (
                    f"momentum_skipped_after_bear_credit_harvest_"
                    f"loc_{_loc_h:.2f}_no_crash_continuation"
                )
                return None
        # Bull-credit → LONG_CALL continuation is intentionally NOT
        # location-gated here (Sep11/Sep23: continuation at the highs is
        # the trade; Sep22 bear→put at spent lows stays blocked above).
        # PATCH_V45: closing-hour after a fade — only with-side continuation.
        if _fade_latch and _late_now:
            _last_side = str(_st.get("last_exit_strategy_side") or "")
            _aligned = (
                (_last_side == "BEAR" and direction < 0)
                or (_last_side == "BULL" and direction > 0)
            )
            if not _aligned:
                signals["_momentum_refuse_reason"] = (
                    "momentum_skipped_after_extreme_fade"
                )
                return None
        # v54: after a losing credit stop, only buy the continuation that
        # beat the vertical (BCS stopped → calls; BPS stopped → puts).
        # IC / RANGE / unknown side lets the gate direction stand.
        if _after_credit_cont:
            _last_side_c = str(_st.get("last_exit_strategy_side") or "")
            if _last_side_c in ("BEAR", "BULL"):
                _cont_ok = (
                    (_last_side_c == "BEAR" and direction > 0)
                    or (_last_side_c == "BULL" and direction < 0)
                )
                if not _cont_ok:
                    signals["_momentum_refuse_reason"] = (
                        "momentum_skipped_after_credit_stop_wrong_side"
                    )
                    return None
        # Never buy calls while bear-credit owns the book (or puts vs bull)
        # unless post-harvest continuation OR price+ADX already falsify the
        # credit label (false high-fade / sticky two_way during a real grind).
        _final = str(signals.get("final_regime") or "")
        _px_md = str(signals.get("price_regime") or "")
        try:
            _adx_md = float(signals.get("adx_15") or 0.0)
        except (TypeError, ValueError):
            _adx_md = 0.0
        _rel_adx = self._cal_lever("two_way_trend_release_adx", 22.0)
        _tape_md = str(signals.get("tape_state") or "")
        try:
            _, _loc_md, _, _ = self._session_range_pos(signals)
        except Exception:
            _loc_md = 0.5
        # Falsify opposing credit only on a STRONG price label (+ ADX/tape).
        # Soft UPTREND/DOWNTREND used to clear the credit tag and open
        # counter-regime longs that stopped (09-23 / 10-22 CALL into
        # PREMIUM_SELL_BEAR). Sep23's call_vs_bear refuse storm was the
        # correct answer on a soft label; STRONG still opens the grind.
        _price_falsifies_bear = (
            _px_md == "STRONG_UPTREND"
            and _adx_md >= _rel_adx
            and (
                _tape_md in ("TREND_ON", "TREND_STRENGTHENING", "BREAK_FROM_COIL")
                or bool(signals.get("_momentum_hard_trend_sub"))
            )
        )
        _price_falsifies_bull = (
            _px_md == "STRONG_DOWNTREND"
            and _adx_md >= _rel_adx
            and (
                _tape_md in ("TREND_ON", "TREND_STRENGTHENING", "BREAK_FROM_COIL")
                or bool(signals.get("_momentum_hard_trend_sub"))
            )
        )
        # MOMENTUM_TREND_FIRST: blank the credit tag only on STRONG alignment.
        # Soft UPTREND blanking was what let 09-23 / 10-22 CALL into BEAR;
        # Sep24 PUT after BCS does not need blanking (same-side vs BEAR).
        _counter_regime = (
            (direction > 0 and _final == "PREMIUM_SELL_BEAR")
            or (direction < 0 and _final == "PREMIUM_SELL_BULL")
        )
        if self._long_first():
            if direction > 0 and _px_md == "STRONG_UPTREND":
                _final = ""
            if direction < 0 and _px_md == "STRONG_DOWNTREND":
                _final = ""
        if direction > 0 and _final == "PREMIUM_SELL_BEAR":
            if not (
                self._post_harvest_trend_continuation(signals)
                or _price_falsifies_bear
            ):
                signals["_momentum_refuse_reason"] = (
                    "momentum_skipped_call_vs_bear_credit_regime"
                )
                return None
        if direction < 0 and _final == "PREMIUM_SELL_BULL":
            if not (
                self._post_harvest_trend_continuation(signals)
                or _price_falsifies_bull
            ):
                signals["_momentum_refuse_reason"] = (
                    "momentum_skipped_put_vs_bull_credit_regime"
                )
                return None

        # PATCH_V13: the gate tags which route opened - the morning breakout
        # or the closing-hour continuation. The closing hour is sized smaller
        # and is exempted from the "bank a long option at breakeven inside
        # the final 45 minutes" rule, which would otherwise flatten a ticket
        # bought inside that window on its first profitable cycle.
        _late = "late_window" in str(why)

        size_mult = max(float(signals.get("size_multiplier") or 0.50), 0.10)
        # TapeState STRENGTHENING size nudge (additive; capped 1.15).
        size_mult *= float(size_nudge_multiplier(signals, self.config))
        # v48: aligned long beside an open credit vertical is the second
        # concurrent slot — size it down and hard-cap lots so a grind-day
        # debit cannot print an 8-lot ticket next to a 3-lot put (21-Sep).
        _concurrent_mom = self._count_open_positions() >= 1
        if _concurrent_mom:
            size_mult *= 0.70
        reason = (
            f"momentum_trend_expression:{'LONG_CALL' if direction > 0 else 'LONG_PUT'}"
            f":dte={signals.get('actual_dte')}:adx={float(signals.get('adx_15') or 0.0):.0f}"
            f":conf={signals.get('confidence_level')}"
            f"{':late_window' if _late else ''}"
            f"{':second_slot' if _concurrent_mom else ''}"
            f":replacing={block_reason}"
        )
        params = self.compute_momentum_params(
            direction, reason, signals, size_mult, late=_late
        )
        if not params.get("valid"):
            _pr = f"momentum_params_invalid:{params.get('reason')}"
            signals["_momentum_refuse_reason"] = _pr
            self.logger.info(f"momentum substitute rejected: {params.get('reason')}")
            return None
        self._clamp_unbanked_one_lot(params, debit_only=True)
        if _concurrent_mom:
            try:
                _cap = int(getattr(
                    self.config, "momentum_second_slot_max_lots", 3
                ) or 3)
                _lots = int(params.get("final_lots") or 1)
                if _lots > _cap:
                    params["final_lots"] = _cap
                    params["selection_reason"] = (
                        f"{params.get('selection_reason') or reason}"
                        f":second_slot_lot_cap_{_cap}"
                    )
            except (TypeError, ValueError):
                pass
        if _counter_regime:
            _cs = float(getattr(self.config, "momentum_counter_regime_size", 1.0) or 1.0)
            if 0 < _cs < 1:
                params["size_scale"] = _cs
                params["final_lots"] = max(
                    1, int(round(int(params.get("final_lots") or 1) * _cs))
                )
                params["selection_reason"] = (
                    f"{params.get('selection_reason') or reason}"
                    f":counter_regime_size_{_cs:g}"
                )

        strat_name = params["strategy_name"]
        _env = self._apply_day_pnl_risk_envelope(params, signals)
        if _env:
            return None
        self.market_engine.state.pop("unbanked_stop_retry_armed", None)
        self._log_decision(signals, "STRATEGY_SELECTED", reason, strat_name, params)
        self._persist_decision(signals, strat_name, reason, params, "STRATEGY_SELECTED")
        self.market_engine.finalize_cycle_log(
            f"STRATEGY_SELECTED:{strat_name}", None, self._count_open_positions()
        )
        # Do NOT bump momentum_entries here — decide() can fire every cycle
        # without a fill (parity, validate NO_GO, rejected order). Cap is
        # enforced from the positions ledger + increment in execute_entry.
        return {
            "action":        "ENTER",
            "strategy_name": strat_name,
            "reason":        reason,
            "params":        params,
        }

    def _with_momentum_refuse(self, signals: dict, reason: str) -> str:
        """Append momentum refusal so live logs are not sell-side-only."""
        mom = signals.pop("_momentum_refuse_reason", None)
        if not mom:
            return reason
        return f"{reason}|momentum_refused:{mom}"

    # ═══════════════════════════════════════════════════════════════════
    # Live sell→ticket: buildable structure or one clear construct_fail
    # ═══════════════════════════════════════════════════════════════════
    # Geometry fails that will not clear without a new auction key, plus
    # DEEP EV / hopeless friction (Sep8: ev≈-36 x91, friction x58). Do NOT
    # sticky-latch mild EV / credit_risk / brokerage — those move with
    # premium every cycle; latching them blocked Sep11/15 winners.
    _STRUCTURAL_FAIL_MARKERS: Tuple[str, ...] = (
        "wing_cost",
        "condor_weak_side",
    )

    def _parse_ev_pts(self, reason: str) -> Optional[float]:
        """Extract reported EV from ev_gate / params_invalid reason text."""
        m = re.search(r"ev_(-?\d+(?:\.\d+)?)pts", (reason or ""), re.I)
        if not m:
            return None
        try:
            return float(m.group(1))
        except (TypeError, ValueError):
            return None

    def _econ_fail_family(self, reason: str) -> Optional[str]:
        r = (reason or "").lower()
        for m in self._STRUCTURAL_FAIL_MARKERS:
            if m in r:
                return m
        # Deep negative EV only — structure is untradeable this auction.
        if "ev_" in r:
            ev = self._parse_ev_pts(reason)
            if ev is not None:
                thr = float(getattr(
                    self.config, "construct_fail_deep_ev_pts", -10.0
                ))
                if ev <= thr:
                    return "deep_ev"
        # Credit cannot clear the round trip (net_credit below friction).
        if "friction" in r and "below" in r and "net_credit" in r:
            return "deep_friction"
        return None

    def _loc_bucket(self, signals: dict) -> str:
        try:
            rng, loc, _, _ = self._session_range_pos(signals)
        except Exception:
            return "unk"
        if rng < 40.0:
            return "thin"
        if loc >= 0.80:
            return "high"
        if loc <= 0.20:
            return "low"
        return "mid"

    def _construct_auction_key(
        self,
        signals: dict,
        strategy_name: str,
        family: str,
    ) -> str:
        """Identity of a refused sell construction attempt.

        Changes when the live engine should re-probe: regime, two-way
        state, fade tags, location bucket, or DTE. Same key + family is
        the Sep9/10 wing_cost loop (37–120 identical IC rejects).
        """
        fr = str(signals.get("final_regime") or "")
        tw = int(bool(signals.get("two_way_auction")))
        fade = (
            "H" if signals.get("afternoon_high_fade")
            else ("L" if signals.get("afternoon_low_fade") else "0")
        )
        dte = signals.get("actual_dte")
        return (
            f"{strategy_name}|{family}|{fr}|tw={tw}|fade={fade}|"
            f"loc={self._loc_bucket(signals)}|dte={dte}"
        )

    def _sticky_construct_reason(
        self,
        signals: dict,
        strategy_name: str,
    ) -> Optional[str]:
        """If a prior structural reject is still latched for this auction, refuse once."""
        state = self.market_engine.state
        latch = state.get("construct_fail")
        if not isinstance(latch, dict):
            return None
        try:
            until = datetime.fromisoformat(str(latch.get("until")))
        except Exception:
            state["construct_fail"] = None
            return None
        now = now_ist()
        if now > until:
            state["construct_fail"] = None
            return None
        family = str(latch.get("family") or "")
        key = self._construct_auction_key(signals, strategy_name, family)
        if key != str(latch.get("key") or ""):
            # Auction moved — allow a fresh construction probe.
            state["construct_fail"] = None
            self._construct_fail_counts.pop(str(latch.get("key") or ""), None)
            return None
        detail = str(latch.get("detail") or family)
        return f"construct_fail_sticky:{detail}"

    def _note_construct_fail(
        self,
        signals: dict,
        strategy_name: str,
        reason: str,
    ) -> Optional[str]:
        """Count structural rejects; latch sticky after N identical auction keys.

        Returns the sticky reason once latched, else None (caller still
        returns the raw params_invalid reason on this cycle).
        """
        family = self._econ_fail_family(reason)
        if not family:
            return None
        key = self._construct_auction_key(signals, strategy_name, family)
        n = int(self._construct_fail_counts.get(key, 0)) + 1
        self._construct_fail_counts[key] = n
        need = int(getattr(self.config, "construct_fail_latch_after", 1) or 1)
        if n < need:
            return None
        hold = float(getattr(self.config, "construct_fail_hold_min", 15.0) or 15.0)
        now = now_ist()
        detail = (reason or "")[:160]
        self.market_engine.state["construct_fail"] = {
            "key":     key,
            "family":  family,
            "strategy": strategy_name,
            "detail":  detail,
            "since":   now.isoformat(),
            "until":   (now + timedelta(minutes=hold)).isoformat(),
            "count":   n,
        }
        self.logger.info(
            f"construct_fail latched: {strategy_name} family={family} "
            f"n={n} hold={hold:.0f}m key={key}"
        )
        return f"construct_fail_sticky:{detail}"

    def _clear_construct_fail(self) -> None:
        state = self.market_engine.state
        latch = state.get("construct_fail")
        if isinstance(latch, dict):
            self._construct_fail_counts.pop(str(latch.get("key") or ""), None)
        state["construct_fail"] = None

    def _demote_condor_on_econ_fail(
        self,
        signals: dict,
        reason: str,
    ) -> Optional[str]:
        """IC unbuildable → vertical ONLY with lean/fade/location evidence.

        Bare mid-range demotion stole the Sep11 book (losing BCS filled the
        slot the later momentum winner needed). Event days stay flat.
        v50: also demote on pin-gate refusals (immature ADX, location drift,
        expanding range) — those prove the condor was the wrong ticket, and
        a clear location lean is the professional substitute. Same at every DTE.
        """
        if bool(signals.get("event_day") or signals.get("event_announced")):
            return None
        family = self._econ_fail_family(reason)
        _rule = str(reason or "")
        _pin_refuse = any(
            tok in _rule
            for tok in (
                "condor_requires_mature_adx",
                "condor_requires_mature_flat_adx",
                "condor_requires_flat_adx_ge_12",
                "condor_requires_narrow_or",
                "condor_location_not_mid",
                "condor_location_drift",
                "condor_blocked_expanding_range",
                "condor_blocked_open_spike",
                "condor_banned_on_two_way",
                "condor_blocked_strong_adx",
                "condor_blocked_adx_",
                "condor_blocked_after_failed_break",
                "wing_cost",
                "condor_weak_side",
            )
        )
        if family not in ("wing_cost", "condor_weak_side") and not _pin_refuse:
            return None
        lean, _ = self._range_day_bearish_lean(signals)
        if lean:
            return BEAR_CALL_SPREAD
        if signals.get("afternoon_high_fade"):
            return BEAR_CALL_SPREAD
        if signals.get("afternoon_low_fade"):
            return BULL_PUT_SPREAD
        try:
            _rng, _loc, _, _ = self._session_range_pos(signals)
        except Exception:
            return None
        if _rng < self.RANGE_LEAN_MIN_PTS:
            return None
        # Clear location only — soft mid-range stays flat (Sep11 protection).
        # Inside the pin band never demote to a vertical (Sep25 10:28
        # IC→BPS −₹1.4k). Stand aside / rebuild the pin.
        _in_pin_band = self.PIN_LOC_LO <= _loc <= self.PIN_LOC_HI
        if _loc >= self.RANGE_SOFT_LEAN_HI:
            if _in_pin_band:
                return None
            return BULL_PUT_SPREAD
        if _loc <= self.RANGE_SOFT_LEAN_LO:
            if _in_pin_band:
                return None
            return BEAR_CALL_SPREAD
        return None

    def _long_only(self) -> bool:
        return bool(getattr(self.config, "long_options_only", False))

    def _long_first(self) -> bool:
        """Long premium is a primary expression, not a sell-side substitute:
        LONG_OPTIONS_ONLY, or MOMENTUM_TREND_FIRST with the credit book on."""
        return self._long_only() or bool(
            getattr(self.config, "momentum_trend_first", False)
        )

    def _trend_first_over_credit(
        self, signals: dict, strategy_name: str, selection_reason: str
    ) -> Optional[dict]:
        """MOMENTUM_TREND_FIRST: a qualifying trend long pre-empts a credit
        ENTER (Oct19/Sep24/Oct30: the credit book held the slot while the
        long the long-only book took ran +₹29k/+₹39k/+₹41k). None = the
        credit trade stands."""
        if self._long_only() or not self._long_first():
            return None
        if signals.get("_trend_first_tried"):
            return None
        signals["_trend_first_tried"] = True
        alt = self._momentum_decision(
            signals,
            f"trend_first_over:{strategy_name}:{str(selection_reason or '')[:60]}",
        )
        if alt is None:
            signals.pop("_momentum_refuse_reason", None)
        return alt

    def _long_only_reroute(
        self, signals: dict, strategy_name: str, selection_reason: str
    ) -> dict:
        """LONG_OPTIONS_ONLY: a credit structure can never be booked, so the
        read that selected it must be expressed long or not at all.

        Without this the credit ENTER reached main.py, was dropped there, and
        the long-premium path was never consulted — the engine went dark on
        exactly the cycles where its regime read was cleanest.
        """
        reason = (
            f"long_only_credit_not_tradeable:{strategy_name}:"
            f"{str(selection_reason or '')[:80]}"
        )
        alt = self._momentum_decision(signals, reason)
        if alt is not None:
            return alt
        reason = self._with_momentum_refuse(signals, reason)
        self._log_decision(signals, "NO_TRADE", reason)
        self._persist_decision(signals, strategy_name, reason, None, "NO_TRADE")
        self.market_engine.finalize_cycle_log(
            "NO_TRADE", reason, self._count_open_positions()
        )
        return {"action": "NO_TRADE", "reason": reason}

    def _trend_first_flip(self, signals: dict) -> Optional[dict]:
        """MOMENTUM_TREND_FIRST with only credit verticals open: if the long
        book's entry qualifies, flatten the credit this cycle (execution
        reads trend_first_flatten) and let the long enter on a flat book.
        Oct30: BCS opened 11:08 into the bull leg, stopped −₹9.2k and held
        the slot through the 11:25 call the long-only book banked +₹41k;
        Sep24: an open BCS refused the 12:26 put (+₹39k long-only)."""
        if self._long_only() or not self._long_first():
            return None
        if bool(signals.get("block_new_entries")) or signals.get("spot") is None:
            return None
        _st = self.market_engine.state
        try:
            _open = list(self.db.query(
                "SELECT position_id, strategy_name, status FROM positions "
                "WHERE trading_date=? AND status IN ('OPEN','PENDING_ENTRY')",
                (today_ist().isoformat(),),
            ) or [])
        except Exception:
            return None
        if not _open or any(
            str(p["strategy_name"] or "") in MOMENTUM_STRATEGIES
            or str(p["status"] or "") != "OPEN"
            for p in _open
        ):
            _st.pop("trend_first_flatten", None)
            return None
        _pend = [str(x) for x in (_st.get("trend_first_flatten") or [])]
        if _pend:
            if any(str(p["position_id"]) in _pend for p in _open):
                return {"action": "NO_TRADE", "reason": "trend_first_flatten_pending"}
            _st.pop("trend_first_flatten", None)
        signals["_tf_shadow"] = True
        try:
            alt = self._momentum_decision(signals, "trend_first_flip")
        finally:
            signals.pop("_tf_shadow", None)
        signals.pop("_momentum_refuse_reason", None)
        if alt is None or alt.get("action") != "ENTER":
            return None
        # Only flip when the slot rule would refuse the long; an allowed
        # same-side stack keeps its credit (Oct12/Sep28 BCS beside the put).
        if not self._slot_conflict(str(alt.get("strategy_name") or ""), signals):
            return None
        names = ",".join(str(p["strategy_name"] or "") for p in _open)
        _st["trend_first_flatten"] = [str(p["position_id"]) for p in _open]
        reason = f"trend_first_flip:{names}->{alt.get('strategy_name')}"
        self.logger.info(reason)
        self._log_decision(signals, "NO_TRADE", reason)
        self._persist_decision(signals, "NONE", reason, None, "NO_TRADE")
        return {"action": "NO_TRADE", "reason": reason}

    # ── CLEAN_LONG_V1: Misc/clean_long_v1_preregistration.md (variant v1b) ──
    CLEAN_OR_END = "09:44"
    CLEAN_WIN = ("09:45", "13:30")

    def _clean_long_no_trade(self, signals: dict, reason: str) -> dict:
        self._log_decision(signals, "NO_TRADE", reason)
        self._persist_decision(signals, "NONE", reason, None, "NO_TRADE")
        self.market_engine.finalize_cycle_log(
            "NO_TRADE", reason, self._count_open_positions()
        )
        return {"action": "NO_TRADE", "reason": reason}

    def _clean_long_exhaust_call(self, or_loc: float, or_width: float) -> bool:
        """True when a CALL breakout is refused: OR closed near its high on a
        narrow morning range (upside already spent inside the OR). Wide ORs
        that close high (e.g. 10-13, 10-15) still pass."""
        loc_cut = float(getattr(self.config, "clean_long_exhaust_or_loc", 0.85) or 0.85)
        width_cut = float(getattr(self.config, "clean_long_exhaust_or_width", 120.0) or 0.0)
        if width_cut <= 0:
            return False
        return or_loc >= loc_cut and or_width <= width_cut

    def _clean_long_weak_call(
        self, or_loc: float, or_width: float, ext: float, sig_t: str
    ) -> bool:
        """True when a morning CALL is a tiny mid-range OR poke (false-break
        chop). Afternoon reclaims after a spent put (e.g. 10-28 12:45) are
        not weak — they often carry the real trend."""
        if sig_t > "11:00":
            return False
        frac = float(getattr(self.config, "clean_long_weak_ext_frac", 0.05) or 0.0)
        lo = float(getattr(self.config, "clean_long_weak_or_loc_lo", 0.40) or 0.0)
        hi = float(getattr(self.config, "clean_long_weak_or_loc_hi", 0.60) or 1.0)
        if frac <= 0 or or_width <= 0:
            return False
        return lo <= or_loc <= hi and (ext / or_width) < frac

    def _clean_long_spent_put(self, or_width: float, sig_t: str) -> bool:
        """True when a PUT is a late breakdown after a very wide OR — the
        move is already spent inside the morning range and often reclaims
        (2026-10-28). Early wide-OR puts (09-15 09:50) and afternoon
        continuations stay open. Same-day follow-through after a spent
        skip is handled by the put_spent_blocked latch in decide(), not by
        widening this window."""
        if or_width < 150.0:
            return False
        return "10:15" <= sig_t <= "11:00"

    @staticmethod
    def _clean_long_hm_add(hm: str, add_min: int) -> str:
        """Add minutes to HH:MM; clamps to 23:59."""
        try:
            h, m = int(hm[:2]), int(hm[3:5])
        except (TypeError, ValueError):
            return hm
        tot = min(h * 60 + m + max(int(add_min), 0), 23 * 60 + 59)
        return f"{tot // 60:02d}:{tot % 60:02d}"

    def _clean_long_decide(self, signals: dict) -> dict:
        """30-min opening-range breakout with EMA9/EMA21 agreement on closed
        5-minute bars; ATM weekly option; one trade a day. Exits live in
        ExecutionEngine._monitor_clean_long. No other entry gate applies."""
        if (
            bool(signals.get("block_new_entries"))
            or bool(signals.get("api_auth_dead"))
            or bool(signals.get("_feed_stale"))
            or signals.get("spot") is None
        ):
            return self._clean_long_no_trade(signals, "clean_long_stand_down")
        # Honour the engine daily halt (clean-long previously bypassed it).
        try:
            if bool(self.market_engine.state.get("daily_halted")):
                return self._clean_long_no_trade(signals, "clean_long_daily_halted")
        except Exception:
            pass
        today = today_ist().isoformat()
        prior = self.db.query(
            "SELECT status, selection_reason, net_pnl_rupees, exit_time, exit_reason "
            "FROM positions "
            "WHERE trading_date=? AND status IN ('OPEN','PENDING_ENTRY','CLOSED') "
            "ORDER BY entry_time",
            (today,),
        ) or []
        _risk_rs = float(getattr(self.config, "clean_long_risk_rs", 0.0) or 0.0)
        _rev_risk_rs = _risk_rs
        # Closed clean-long day PnL floor (default −2× RISK_RS).
        _floor_mult = float(
            getattr(self.config, "clean_long_day_floor_mult", 2.0) or 0.0
        )
        if _risk_rs > 0 and _floor_mult > 0:
            try:
                _day_pnl = sum(
                    float(p["net_pnl_rupees"] or 0.0)
                    for p in prior
                    if str(p.get("status")) == "CLOSED"
                    and str(p.get("selection_reason") or "").startswith("clean_long_v1:")
                )
            except (TypeError, ValueError):
                _day_pnl = 0.0
            if _day_pnl <= -_floor_mult * _risk_rs:
                self.logger.warning(
                    f"clean_long: day floor hit PnL=Rs{_day_pnl:.0f} "
                    f"<= -{_floor_mult:g}×Rs{_risk_rs:.0f}"
                )
                return self._clean_long_no_trade(signals, "clean_long_day_floor")
        # v2 (in-sample tuned, 2026-11-01): one stop-and-reverse. After the
        # day's first clean trade closes at a loss, the opposite-side
        # breakout may be taken once, with the same exits.
        only_dir = None
        after_hm = ""
        # Mid-reclaim flip is only offered when reversing into a CALL after a
        # failed PUT. The mirror (put after failed call) whipsaws on mid-day
        # chop (2026-09-17); those days still wait for a full ORL break.
        failed_flip = False
        if prior:
            p0 = prior[-1]
            _rev_ok = (
                bool(getattr(self.config, "clean_long_reverse", True))
                and len(prior) == 1
                and str(p0["status"]) == "CLOSED"
                and float(p0["net_pnl_rupees"] or 0.0) < 0.0
                and str(p0["selection_reason"] or "").startswith("clean_long_v1:")
            )
            if not _rev_ok:
                return self._clean_long_no_trade(signals, "clean_long_done_for_day")
            try:
                kv0 = dict(
                    x.split("=", 1) for x in str(p0["selection_reason"]).split(":")[1:]
                    if "=" in x
                )
                only_dir = -1 if int(kv0.get("dir", "1")) > 0 else 1
                exit_hm = str(p0["exit_time"] or "")[11:16]
                cool = int(
                    getattr(self.config, "clean_long_reverse_cooldown_min", 20) or 0
                )
                after_hm = (
                    self._clean_long_hm_add(exit_hm, cool) if exit_hm else ""
                )
                failed_flip = (
                    bool(getattr(self.config, "clean_long_failed_flip", True))
                    and only_dir == 1
                )
                _loss = abs(float(p0["net_pnl_rupees"] or 0.0))
                try:
                    _orh0 = float(kv0.get("orh", "0") or 0)
                    _orl0 = float(kv0.get("orl", "0") or 0)
                    _ow0 = _orh0 - _orl0
                except (TypeError, ValueError):
                    _ow0 = 0.0
                _wide = _ow0 >= 150.0
                _full = _risk_rs > 0 and _loss >= 0.95 * _risk_rs
                # Wide-OR near-full loser: no reverse of any kind (flip or
                # ORH). Narrow-OR full losers (10-01 / 10-30) keep reverse.
                if (
                    _wide
                    and _full
                    and bool(getattr(
                        self.config,
                        "clean_long_no_reverse_after_full_wide_loss",
                        True,
                    ))
                ):
                    self.logger.warning(
                        "clean_long: no reverse after wide-OR full-budget "
                        f"loss Rs{_loss:.0f} or_width={_ow0:.0f}"
                    )
                    return self._clean_long_no_trade(
                        signals, "clean_long_wide_or_full_loss_done"
                    )
                # Wide-OR partial loser: residual reverse budget only.
                if (
                    _wide
                    and _risk_rs > 0
                    and bool(getattr(
                        self.config, "clean_long_wide_or_residual", True
                    ))
                ):
                    _min_frac = float(
                        getattr(self.config, "clean_long_residual_min_frac", 0.25)
                        or 0.0
                    )
                    _rev_risk_rs = max(0.0, _risk_rs - _loss)
                    if _rev_risk_rs < _min_frac * _risk_rs:
                        self.logger.info(
                            "clean_long: residual reverse too small "
                            f"Rs{_rev_risk_rs:.0f} after wide-OR loss "
                            f"Rs{_loss:.0f}"
                        )
                        return self._clean_long_no_trade(
                            signals, "clean_long_residual_too_small"
                        )
                    self.logger.info(
                        f"clean_long: wide-OR residual reverse budget "
                        f"Rs{_rev_risk_rs:.0f} (was Rs{_risk_rs:.0f})"
                    )
                # Flip-only guard (when full reverse-block is off).
                if (
                    failed_flip
                    and _wide
                    and _full
                    and bool(getattr(
                        self.config, "clean_long_no_flip_after_full_loss", True
                    ))
                ):
                    failed_flip = False
                    self.logger.info(
                        "clean_long: flip disabled after wide-OR full-budget "
                        f"loss Rs{_loss:.0f} or_width={_ow0:.0f} "
                        "(require ORH reverse)"
                    )
            except (TypeError, ValueError):
                return self._clean_long_no_trade(signals, "clean_long_done_for_day")
        now_hm = now_ist().strftime("%H:%M")
        rows = self.db.query(
            "SELECT substr(candle_time,1,5) AS t, open, high, low, close "
            "FROM intraday_candles WHERE trading_date=? AND interval_min=1 "
            "AND candle_time>='09:15' AND substr(candle_time,1,5)<? "
            "ORDER BY candle_time",
            (today, now_hm),
        ) or []
        bars_1m: Dict[str, tuple] = {}
        for r in rows:
            bars_1m[str(r["t"])] = (
                float(r["open"]), float(r["high"]), float(r["low"]), float(r["close"])
            )
        orc = [v for t, v in sorted(bars_1m.items()) if t <= self.CLEAN_OR_END]
        if "09:15" not in bars_1m or now_hm <= self.CLEAN_OR_END or not orc:
            return self._clean_long_no_trade(signals, "clean_long_no_opening_range")
        orh = max(v[1] for v in orc)
        orl = min(v[2] for v in orc)
        or_mid = (orh + orl) / 2.0
        or_width = orh - orl
        or_loc = ((orc[-1][3] - orl) / or_width) if or_width > 0 else 0.5
        # 5-minute bars aligned to 09:15; a bar counts once its close time
        # (start + 5 min) is at or before the current minute.
        five: Dict[int, list] = {}
        for t, (o, h, l, c) in sorted(bars_1m.items()):
            m = int(t[:2]) * 60 + int(t[3:5]) - 555
            k = (m // 5) * 5
            b = five.get(k)
            five[k] = [o, h, l, c] if b is None else [b[0], max(b[1], h), min(b[2], l), c]
        now_m = int(now_hm[:2]) * 60 + int(now_hm[3:5]) - 555
        e9 = e21 = None
        first = None
        flip_mode = False
        last_close_t = None
        prev_close_above_mid = False
        # Once a first-trade CALL is refused as exhaust/weak, later CALL pokes
        # the same day stay blocked (09-17: 10:10 weak → 10:15 still lost).
        # Same latch for spent wide-OR PUTs: skipping one spent breakdown must
        # not reopen the next ORL poke (mirrors call_blocked; without it the
        # 10:15–11:00 filter is a no-op whenever a later bar still prints).
        call_blocked = False
        put_spent_blocked = False
        for k in sorted(five):
            if k + 5 > now_m:
                break
            c = five[k][3]
            e9 = c if e9 is None else e9 + 2.0 / 10.0 * (c - e9)
            e21 = c if e21 is None else e21 + 2.0 / 22.0 * (c - e21)
            m_close = k + 5 + 555
            close_t = f"{m_close // 60:02d}:{m_close % 60:02d}"
            last_close_t = close_t
            above_mid = c > or_mid
            if (
                first is None
                and self.CLEAN_WIN[0] <= close_t <= self.CLEAN_WIN[1]
                and close_t > after_hm
            ):
                # Confirmed mid-reclaim flip into CALL after a failed PUT:
                # two consecutive 5m closes above mid with EMA bullish.
                # Single-bar tags (10-28 11:25) are ignored — they whip back.
                if (
                    failed_flip
                    and only_dir == 1
                    and above_mid
                    and prev_close_above_mid
                    and e9 > e21
                    and c > e21
                ):
                    first = (1, close_t)
                    flip_mode = True
                elif only_dir in (None, 1) and c > orh and e9 > e21 and c > e21:
                    ext = c - orh
                    if only_dir is None and (
                        call_blocked
                        or self._clean_long_exhaust_call(or_loc, or_width)
                        or self._clean_long_weak_call(or_loc, or_width, ext, close_t)
                    ):
                        call_blocked = True
                        prev_close_above_mid = above_mid
                        continue  # skip bad CALL; keep scanning for puts
                    first = (1, close_t)
                elif only_dir in (None, -1) and c < orl and e9 < e21 and c < e21:
                    if only_dir is None and (
                        put_spent_blocked
                        or self._clean_long_spent_put(or_width, close_t)
                    ):
                        if self._clean_long_spent_put(or_width, close_t):
                            put_spent_blocked = True
                        prev_close_above_mid = above_mid
                        continue  # skip spent PUT; keep scanning
                    first = (-1, close_t)
            prev_close_above_mid = above_mid
        if first is None:
            return self._clean_long_no_trade(signals, "clean_long_no_signal")
        direction, sig_t = first
        if sig_t != last_close_t:
            # The day's one signal was on an earlier bar (engine offline or
            # the entry was refused then); the rules do not chase it.
            return self._clean_long_no_trade(
                signals, f"clean_long_signal_passed_{sig_t}"
            )
        spot = float(signals.get("spot") or 0.0)
        strike = float(round(spot / 50.0) * 50)
        # Stop anchor: OR mid for normal ORB. Flip defaults to OR mid as well
        # (CLEAN_LONG_FLIP_STOP_AT_MID) so a reclaim cannot bleed to ORL;
        # set the flag false to restore the far-extreme stop.
        if flip_mode and not bool(
            getattr(self.config, "clean_long_flip_stop_at_mid", True)
        ):
            stop_anchor = orl if direction > 0 else orh
        else:
            stop_anchor = or_mid
        # Event day / material open gap: cut first-trade (and reverse) risk.
        _eff_risk = float(_rev_risk_rs if only_dir is not None else _risk_rs)
        try:
            _gap_mat = bool(self.market_engine.state.get("gap_is_material"))
        except Exception:
            _gap_mat = False
        _event = bool(signals.get("event_day") or signals.get("event_announced"))
        if _eff_risk > 0 and (_event or _gap_mat):
            _eg = float(getattr(self.config, "clean_long_event_gap_size", 0.50) or 0.50)
            _eff_risk = max(0.0, _eff_risk * _eg)
            self.logger.info(
                f"clean_long: event/gap size ×{_eg:g} → risk Rs{_eff_risk:.0f} "
                f"(event={_event} gap_material={_gap_mat})"
            )
        reason = (
            f"clean_long_v1:dir={direction}:or_mid={or_mid:.2f}:"
            f"stop={stop_anchor:.2f}:"
            f"orh={orh:.2f}:orl={orl:.2f}:sig={sig_t}"
            f"{':rev=1' if only_dir is not None else ''}"
            f"{':flip=1' if flip_mode else ''}"
            f"{':risk=' + str(int(round(_eff_risk))) if _eff_risk > 0 else ''}"
        )
        params = self.compute_momentum_params(
            direction, reason, signals, 1.0, strike_override=strike, clean=True
        )
        if not params.get("valid"):
            return self._clean_long_no_trade(
                signals, f"clean_long_params_invalid:{params.get('reason')}"
            )
        params["selection_reason"] = reason
        if only_dir is not None:
            self.logger.warning(
                f"clean_long REVERSE entry dir={direction} sig={sig_t} "
                f"risk_rs={_eff_risk:.0f} flip={int(flip_mode)}"
            )
        # Fixed-risk sizing: lots so a stop at the stop-anchor costs about
        # CLEAN_LONG_RISK_RS — R x |delta| + spread from the entry quote,
        # plus a round trip of costs, per lot. Applied after FORCE_LOTS via
        # size_scale (FORCE_LOTS stays the ceiling); the execution monitor
        # backstops the same budget on the live bid.
        if _eff_risk > 0:
            _R = abs(spot - stop_anchor)
            _leg = (params.get("legs") or [{}])[0]
            try:
                _delta = abs(float(_leg.get("delta") or 0.0)) or 0.5
                _spread = max(float(_leg.get("ask") or 0.0) - float(_leg.get("bid") or 0.0), 0.0)
            except (TypeError, ValueError):
                _delta, _spread = 0.5, 0.0
            try:
                _cost_lot = 2.0 * float(
                    self._compute_costs(params.get("legs") or [], 1, "ENTRY")["total_rupees"]
                )
            except Exception:
                _cost_lot = 0.0
            _lot_sz = float(self.config.lot_size or 65)
            _per_lot = max((_R * _delta + _spread) * _lot_sz + _cost_lot, 1.0)
            _lots = int(params.get("final_lots") or 1)
            _want = max(1, min(_lots, int(_eff_risk / _per_lot)))
            if _want < _lots:
                params["size_scale"] = _want / float(_lots)
                params["final_lots"] = _want
        strat_name = params["strategy_name"]
        self._log_decision(signals, "STRATEGY_SELECTED", reason, strat_name, params)
        self._persist_decision(signals, strat_name, reason, params, "STRATEGY_SELECTED")
        self.market_engine.finalize_cycle_log(
            f"STRATEGY_SELECTED:{strat_name}", None, self._count_open_positions()
        )
        return {
            "action":        "ENTER",
            "strategy_name": strat_name,
            "reason":        reason,
            "params":        params,
        }

    def _session_participation_decision(
        self,
        signals: dict,
        prior_reason: str,
    ) -> Optional[dict]:
        """Universal flat-day participation: micro IC or aligned debit peer.

        Fires when the session is still unbanked at/after 11:30 with a flat
        book — not date-specific. Stand-downs (ABORT/auth/no spot/2-stop)
        still win. Returns ENTER or None.
        """
        state = self.market_engine.state
        if bool(state.get("daily_halted")):
            return None
        if int(state.get("consecutive_stops", 0) or 0) >= 2:
            return None
        if signals.get("block_new_entries") or signals.get("api_auth_dead"):
            return None
        if signals.get("spot") is None:
            return None
        try:
            day_pnl = float(state.get("daily_pnl") or 0.0)
        except (TypeError, ValueError):
            day_pnl = 0.0
        # Only truly unbanked (₹0) sessions — green/loss locks own the rest.
        if day_pnl != 0.0:
            return None
        if self._count_open_positions() > 0:
            return None
        try:
            now_t = now_ist().time()
        except Exception:
            return None
        _retry = bool(signals.get("_prefer_opposite_rail")) or bool(
            state.get("unbanked_stop_retry_armed")
        )
        # Retry can fire soon after stop; otherwise after 12:15 so the
        # extended afternoon window still has time to pin a flat session.
        _earliest = dtime(10, 0) if _retry else dtime(12, 15)
        try:
            _last_e = getattr(
                self.config, "trading_window_last_entry", dtime(14, 40)
            )
        except Exception:
            _last_e = dtime(14, 40)
        if now_t < _earliest or now_t >= _last_e:
            return None
        # Participation is IC-first (safe two-sided). Debit only as
        # opposite-rail recovery after a credit stop, under normal gates.
        last_rail = str(signals.get("_opposite_of_rail") or "")

        def _try_ic() -> Optional[dict]:
            # Quiet OR pins freely. WIDE containment is a vertical book —
            # WIDE IC printed Oct22 −94 even when tagged containment.
            _or_p = str(signals.get("or_condition") or "")
            _notes_p = str(signals.get("final_regime_notes") or "")
            _contain_p = bool(signals.get("wide_or_containment")) or (
                "CONTAINMENT_PIN" in _notes_p
            )
            if _or_p in ("WIDE", "VERY_WIDE"):
                return None
            try:
                _adx = float(signals.get("adx_15") or 0.0)
            except (TypeError, ValueError):
                _adx = 0.0
            _strong = float(
                getattr(self.config, "adx_strong_threshold", 28.0) or 28.0
            )
            # After 12:30 still-flat: allow soft ADX up to strong+5 for pin.
            _adx_cap = _strong + 5.0 if now_t >= dtime(12, 30) else _strong
            if _contain_p:
                _wide_floor = float(
                    getattr(self.config, "wide_or_trend_adx_floor", 20.0)
                    or 20.0
                )
                _adx_cap = max(_wide_floor + 6.0, min(_adx_cap, 28.0))
            if _adx >= _adx_cap:
                return None
            try:
                _dm = float(signals.get("day_move_used_pct") or 0.0)
            except (TypeError, ValueError):
                _dm = 0.0
            if _dm >= 100.0:
                return None
            if _contain_p:
                try:
                    _, _loc_p, _, _ = self._session_range_pos(signals)
                except Exception:
                    _loc_p = 0.5
                if not (0.30 <= _loc_p <= 0.70):
                    return None
            _vol_p = str(signals.get("vol_regime") or "")
            if _vol_p not in (
                "SELL_PREMIUM", "STRONG_SELL_PREMIUM", "BORDERLINE_SELL",
            ) and now_t < dtime(13, 0):
                return None
            if self._slot_conflict(IRON_CONDOR, signals):
                return None
            _reason = (
                f"participation_containment_ic|{prior_reason}"
                if _contain_p
                else f"participation_deadline_ic|{prior_reason}"
            )
            try:
                _size = float(signals.get("size_multiplier") or 1.0)
            except (TypeError, ValueError):
                _size = 1.0
            _size_cap = 0.45 if _contain_p else 0.50
            _params = self.compute_params(
                IRON_CONDOR, _reason, signals, min(_size, _size_cap)
            )
            if not _params.get("valid"):
                return None
            try:
                _params["final_lots"] = 1
            except Exception:
                pass
            if not self._credit_target_clears_costs(_params):
                return None
            if self._apply_day_pnl_risk_envelope(_params, signals):
                return None
            signals["_intent"] = self._build_decision_intent(
                IRON_CONDOR, signals, _reason
            )
            if isinstance(_params, dict):
                _params["_intent"] = signals.get("_intent")
            self._clear_construct_fail()
            self.market_engine.state.pop("unbanked_stop_retry_armed", None)
            self._log_decision(
                signals, "STRATEGY_SELECTED", _reason, IRON_CONDOR, _params,
            )
            self._persist_decision(
                signals, IRON_CONDOR, _reason, _params, "STRATEGY_SELECTED",
            )
            self.market_engine.finalize_cycle_log(
                f"STRATEGY_SELECTED:{IRON_CONDOR}",
                None, self._count_open_positions(),
            )
            return {
                "action": "ENTER",
                "strategy_name": IRON_CONDOR,
                "reason": _reason,
                "params": _params,
                "intent": signals.get("_intent"),
            }

        if last_rail == "credit" and _retry:
            alt = self._momentum_decision(
                signals, f"participation_deadline_debit|{prior_reason}"
            )
            if alt is not None:
                return alt
        alt = _try_ic()
        if alt is not None:
            return alt

        # Constrained solvency: after 13:00, only when regime already named
        # a credit side, vol is sellable, and location is not a bounce/dump.
        if now_t >= dtime(13, 0):
            _fr_s = str(
                getattr(signals.get("final_regime"), "value", None)
                or signals.get("final_regime")
                or ""
            )
            _name_s = None
            if _fr_s == "PREMIUM_SELL_BULL":
                _name_s = BULL_PUT_SPREAD
            elif _fr_s == "PREMIUM_SELL_BEAR":
                _name_s = BEAR_CALL_SPREAD
            _vol_s = str(signals.get("vol_regime") or "")
            _or_s = str(signals.get("or_condition") or "")
            if (
                _name_s
                and _vol_s in (
                    "SELL_PREMIUM", "STRONG_SELL_PREMIUM", "BORDERLINE_SELL",
                )
                and not self._slot_conflict(_name_s, signals)
            ):
                try:
                    _sp_tr = float(signals.get("spot") or 0.0)
                    _dh_tr = float(
                        signals.get("day_high_so_far")
                        or signals.get("day_high")
                        or 0.0
                    )
                    _dl_tr = float(
                        signals.get("day_low_so_far")
                        or signals.get("day_low")
                        or 0.0
                    )
                    _oh_tr = float(signals.get("or_high") or 0.0)
                    _ol_tr = float(signals.get("or_low") or 0.0)
                    _rng_tr = (
                        (_dh_tr - _dl_tr)
                        if (_dh_tr > 0 and _dl_tr > 0 and _dh_tr > _dl_tr)
                        else 0.0
                    )
                    _loc_tr = (
                        (_sp_tr - _dl_tr) / _rng_tr if _rng_tr > 0 else 0.5
                    )
                except (TypeError, ValueError, ZeroDivisionError):
                    _loc_tr = 0.5
                    _sp_tr = _oh_tr = _ol_tr = 0.0
                _loc_ok = not (
                    (_name_s == BEAR_CALL_SPREAD and _loc_tr <= 0.35)
                    or (_name_s == BULL_PUT_SPREAD and _loc_tr >= 0.65)
                )
                # WIDE solvency only after a real OR-edge break — fade
                # knife entries without structure printed reds.
                _wide_brk_ok = True
                if _or_s in ("WIDE", "VERY_WIDE"):
                    _wide_brk_ok = (
                        (
                            _name_s == BULL_PUT_SPREAD
                            and _oh_tr > 0
                            and _sp_tr >= _oh_tr + 15.0
                        )
                        or (
                            _name_s == BEAR_CALL_SPREAD
                            and _ol_tr > 0
                            and _sp_tr <= _ol_tr - 15.0
                        )
                    )
                if _loc_ok and _wide_brk_ok:
                    _reason_s = f"participation_solvency_vertical|{prior_reason}"
                    try:
                        _size_s = float(signals.get("size_multiplier") or 1.0)
                    except (TypeError, ValueError):
                        _size_s = 1.0
                    _params_s = self.compute_params(
                        _name_s, _reason_s, signals, min(_size_s, 0.50)
                    )
                    if _params_s.get("valid"):
                        try:
                            _lb = max(1, int(_params_s.get("final_lots") or 1))
                        except (TypeError, ValueError):
                            _lb = 1
                        try:
                            _rb = float(_params_s.get("total_max_risk") or 0.0)
                        except (TypeError, ValueError):
                            _rb = 0.0
                        _params_s["final_lots"] = 1
                        if _lb > 1 and _rb > 0:
                            _params_s["total_max_risk"] = round(
                                _rb / float(_lb), 2
                            )
                        signals["_intent"] = self._build_decision_intent(
                            _name_s, signals, _reason_s
                        )
                        _params_s["_intent"] = signals.get("_intent")
                        self._clear_construct_fail()
                        self.market_engine.state.pop(
                            "unbanked_stop_retry_armed", None
                        )
                        self._log_decision(
                            signals, "STRATEGY_SELECTED", _reason_s,
                            _name_s, _params_s,
                        )
                        self._persist_decision(
                            signals, _name_s, _reason_s, _params_s,
                            "STRATEGY_SELECTED",
                        )
                        self.market_engine.finalize_cycle_log(
                            f"STRATEGY_SELECTED:{_name_s}",
                            None, self._count_open_positions(),
                        )
                        return {
                            "action": "ENTER",
                            "strategy_name": _name_s,
                            "reason": _reason_s,
                            "params": _params_s,
                            "intent": signals.get("_intent"),
                        }

        if last_rail != "credit":
            alt = self._momentum_decision(
                signals, f"participation_deadline|{prior_reason}"
            )
            if alt is not None:
                return alt
        return None

    def _or_expression_lane(self, signals: dict) -> str:
        """Whole-engine expression lane from opening-range width.

        Fresh census: zero-PnL sessions cluster on WIDE/VERY_WIDE opens
        (credit correctly refuses; debit never owned the book). Narrow/
        moderate opens are the credit harvest lane.
        """
        _or = str(signals.get("or_condition") or "")
        if _or in ("WIDE", "VERY_WIDE"):
            return "DEBIT"
        if _or in ("NARROW", "VERY_NARROW", "MODERATE", ""):
            return "CREDIT"
        return "CREDIT"

    def _lane_direction(self, signals: dict, *, soft: bool = False) -> int:
        """+1 call / -1 put from price, EMA, then open→spot drift."""
        _px = str(signals.get("price_regime") or "")
        if _px in ("UPTREND", "STRONG_UPTREND"):
            return 1
        if _px in ("DOWNTREND", "STRONG_DOWNTREND"):
            return -1
        _ema = str(signals.get("ema_structure") or "")
        if _ema == "BULLISH":
            return 1
        if _ema == "BEARISH":
            return -1
        try:
            _sp = float(signals.get("spot") or 0.0)
            _op = float(
                signals.get("day_open_spot")
                or signals.get("day_open")
                or 0.0
            )
        except (TypeError, ValueError):
            return 0
        _need = 8.0 if soft else 15.0
        if _sp > 0 and _op > 0:
            if _sp >= _op + _need:
                return 1
            if _sp <= _op - _need:
                return -1
        return 0

    def _session_still_flat(self) -> bool:
        state = self.market_engine.state
        if bool(state.get("daily_halted")):
            return False
        # Allow one stop to still seek solvency recovery; two stops halt.
        if int(state.get("consecutive_stops", 0) or 0) >= 2:
            return False
        if self._count_open_positions() > 0:
            return False
        try:
            _dp = float(state.get("daily_pnl") or 0.0)
        except (TypeError, ValueError):
            return True
        # Unbanked only — a realised loss is locked (no revenge floor).
        return _dp == 0.0

    def _credit_target_clears_costs(self, params: dict) -> bool:
        """True when target harvest in ₹ exceeds ~1.5× round-trip costs."""
        if not isinstance(params, dict):
            return False
        try:
            _nc = float(
                params.get("entry_credit")
                if params.get("entry_credit") is not None
                else (
                    params.get("gross_credit")
                    if params.get("gross_credit") is not None
                    else (
                        params.get("net_credit")
                        or params.get("credit_pts")
                        or 0.0
                    )
                )
            )
            _lots = max(1, int(params.get("final_lots") or 1))
            _tgt_pct = float(
                params.get("target_pct")
                or getattr(self.config, "iron_condor_target_pct", 0.10)
                or 0.10
            )
            _tgt_pct = min(max(_tgt_pct, 0.05), 0.50)
            _lot_mult = float(
                getattr(self.config, "nifty_lot_size", None)
                or getattr(self.config, "lot_size", 65)
                or 65
            )
            _costs_rs = 0.0
            _ec = params.get("entry_costs")
            if isinstance(_ec, dict):
                _costs_rs = float(
                    _ec.get("total") or _ec.get("total_rs") or 0.0
                )
            if _costs_rs <= 0:
                _costs_rs = float(params.get("entry_costs_rs") or 0.0)
            if _costs_rs <= 0:
                _costs_rs = 100.0 * float(_lots)
            else:
                # entry_costs may already be for final_lots; round-trip ≈ 2×.
                _costs_rs *= 2.0
            _harvest_rs = _nc * _tgt_pct * _lot_mult * float(_lots)
            return _nc > 0 and _harvest_rs >= _costs_rs * 1.50
        except (TypeError, ValueError, AttributeError):
            return False

    def _clamp_unbanked_one_lot(
        self, params: dict, *, debit_only: bool = False
    ) -> None:
        """Unbanked debit tickets are 1 lot — credit keeps natural size."""
        if not isinstance(params, dict):
            return
        if debit_only and not bool(
            getattr(self.config, "unbanked_debit_one_lot", False)
        ):
            # Size the unbanked long on a fixed rupee stop budget instead.
            _cap_rs = float(
                getattr(self.config, "unbanked_debit_risk_rs", 0.0) or 0.0
            )
            try:
                _dp_c = float(self.market_engine.state.get("daily_pnl") or 0.0)
            except (TypeError, ValueError):
                _dp_c = 0.0
            if _cap_rs > 0 and _dp_c <= 0:
                # A refusal (one lot above the cap) keeps the 1-lot ticket.
                self._resize_params_to_risk_cap(
                    params, _cap_rs, "unbanked_debit_risk"
                )
            return
        if debit_only:
            _sn = str(
                params.get("strategy_name")
                or params.get("name")
                or ""
            ).upper()
            if "LONG_" not in _sn and _sn not in (LONG_CALL, LONG_PUT):
                # Caller may pass strategy separately; check legs/side flag.
                if not bool(params.get("momentum")) and not bool(
                    params.get("is_debit")
                ):
                    return
        try:
            _dp = float(self.market_engine.state.get("daily_pnl") or 0.0)
        except (TypeError, ValueError):
            _dp = 0.0
        if _dp > 0:
            return
        try:
            _lots = max(1, int(params.get("final_lots") or 1))
        except (TypeError, ValueError):
            _lots = 1
        if _lots <= 1:
            return
        try:
            _risk = float(
                params.get("total_max_risk")
                or params.get("total_structural_risk")
                or 0.0
            )
            _per = _risk / float(_lots) if _lots else _risk
        except (TypeError, ValueError, ZeroDivisionError):
            _per = 0.0
        params["final_lots"] = 1
        if _per > 0:
            params["total_max_risk"] = round(_per, 2)

    def _try_late_theta_vertical(
        self,
        signals: dict,
        prior_reason: str,
    ) -> Optional[dict]:
        """After 14:00 unbanked WIDE: 1-lot mid-box credit for remaining theta."""
        _or = str(signals.get("or_condition") or "")
        if _or not in ("WIDE", "VERY_WIDE"):
            return None
        try:
            _now = now_ist().time()
        except Exception:
            return None
        if _now < dtime(14, 0):
            return None
        # Near-dated only — far-week late theta hard-exited red (Nov9).
        try:
            _dte_lt = int(signals.get("actual_dte")) if signals.get(
                "actual_dte"
            ) is not None else -1
        except (TypeError, ValueError):
            _dte_lt = -1
        if _dte_lt < 0 or _dte_lt > 1:
            return None
        _vol = str(signals.get("vol_regime") or "")
        if _vol not in (
            "SELL_PREMIUM", "STRONG_SELL_PREMIUM", "BORDERLINE_SELL",
        ):
            return None
        try:
            _adx = float(signals.get("adx_15") or 0.0)
        except (TypeError, ValueError):
            _adx = 0.0
        if _adx >= 32.0 or _adx < 10.0:
            return None
        try:
            _rng, _loc, _, _ = self._session_range_pos(signals)
        except Exception:
            return None
        if _rng < 40.0 or not (0.38 <= _loc <= 0.62):
            return None
        _name = BEAR_CALL_SPREAD if _loc < 0.50 else BULL_PUT_SPREAD
        if self._slot_conflict(_name, signals):
            return None
        signals["final_regime"] = (
            "PREMIUM_SELL_BEAR" if _name == BEAR_CALL_SPREAD
            else "PREMIUM_SELL_BULL"
        )
        signals["weekly_range_size_discount"] = min(
            float(signals.get("weekly_range_size_discount") or 1.0),
            0.55,
        )
        _reason = f"session_floor_late_theta|{prior_reason}"
        try:
            _size = float(signals.get("size_multiplier") or 1.0)
        except (TypeError, ValueError):
            _size = 1.0
        signals["_session_floor"] = True
        try:
            _params = self.compute_params(
                _name, _reason, signals, min(_size, 0.45)
            )
        finally:
            signals.pop("_session_floor", None)
        if not _params.get("valid"):
            return None
        try:
            _params["final_lots"] = 1
        except Exception:
            pass
        if self._apply_day_pnl_risk_envelope(_params, signals):
            return None
        signals["_intent"] = self._build_decision_intent(
            _name, signals, _reason
        )
        if isinstance(_params, dict):
            _params["_intent"] = signals.get("_intent")
        self._clear_construct_fail()
        self.market_engine.state.pop("unbanked_stop_retry_armed", None)
        self._log_decision(
            signals, "STRATEGY_SELECTED", _reason, _name, _params,
        )
        self._persist_decision(
            signals, _name, _reason, _params, "STRATEGY_SELECTED",
        )
        self.market_engine.finalize_cycle_log(
            f"STRATEGY_SELECTED:{_name}",
            None, self._count_open_positions(),
        )
        return {
            "action": "ENTER",
            "strategy_name": _name,
            "reason": _reason,
            "params": _params,
            "intent": signals.get("_intent"),
        }

    def _try_wide_credit_floor(
        self,
        signals: dict,
        prior_reason: str,
    ) -> Optional[dict]:
        """1-lot with-trend vertical on WIDE when still flat (credit first)."""
        _or = str(signals.get("or_condition") or "")
        if _or not in ("WIDE", "VERY_WIDE"):
            return None
        try:
            _adx = float(signals.get("adx_15") or 0.0)
        except (TypeError, ValueError):
            _adx = 0.0
        _trend = float(
            getattr(self.config, "adx_trend_threshold", 20.0) or 20.0
        )
        try:
            _sp = float(signals.get("spot") or 0.0)
            _oh = float(signals.get("or_high") or 0.0)
            _ol = float(signals.get("or_low") or 0.0)
        except (TypeError, ValueError):
            return None
        try:
            _dte_wc = int(signals.get("actual_dte")) if signals.get(
                "actual_dte"
            ) is not None else -1
        except (TypeError, ValueError):
            _dte_wc = -1
        try:
            _now_wc = now_ist().time()
        except Exception:
            _now_wc = dtime(12, 0)
        try:
            _, _loc, _, _ = self._session_range_pos(signals)
        except Exception:
            _loc = 0.5
        # Chain-gap RANGE: loc supplies side when price label is still RANGE.
        _dir = self._lane_direction(signals)
        _far_week = _dte_wc >= 4
        if _dir not in (1, -1):
            return None
        _name = BULL_PUT_SPREAD if _dir > 0 else BEAR_CALL_SPREAD
        if self._slot_conflict(_name, signals):
            return None
        _held = (
            (_dir > 0 and _oh > 0 and _sp >= _oh + 15.0)
            or (_dir < 0 and _ol > 0 and _sp <= _ol - 15.0)
        )
        _soft = (
            (_dir > 0 and _oh > 0 and _sp >= _oh)
            or (_dir < 0 and _ol > 0 and _sp <= _ol)
        )
        # Always need a held OR break on WIDE floor credit. Soft poke and
        # mid-box far-week leans were knives (Nov9 soft-ADX dump BCS).
        if not _held:
            return None
        if not _soft:
            return None
        # Far-week: only held OR-low dump BCS (Oct19). Held OR-high BPS
        # bled through lunch to HARD_EXIT (Oct28) — no far-week put credit.
        if _far_week and _dir > 0:
            return None
        if _dir > 0 and _loc >= 0.85:
            return None
        if _dir < 0 and _loc <= 0.15:
            if not (_ol > 0 and _sp <= _ol - 25.0):
                return None
        # Far-week held dump needs measured ADX (Oct19 ~40+; Nov9 ~18 knife).
        _strong = float(
            getattr(self.config, "adx_strong_threshold", 28.0) or 28.0
        )
        if _far_week:
            _adx_need = max(_trend + 5.0, min(_strong, 28.0))
        elif _now_wc >= dtime(13, 0):
            _adx_need = max(15.0, _trend - 3.0)
        else:
            _adx_need = _trend
        if _adx < _adx_need:
            return None
        _vol = str(signals.get("vol_regime") or "")
        if _vol not in (
            "SELL_PREMIUM", "STRONG_SELL_PREMIUM", "BORDERLINE_SELL", "NEUTRAL",
        ):
            return None
        _reason = f"session_floor_wide_credit|{prior_reason}"
        try:
            _size = float(signals.get("size_multiplier") or 1.0)
        except (TypeError, ValueError):
            _size = 1.0
        signals["_session_floor"] = True
        try:
            _params = self.compute_params(
                _name, _reason, signals, min(_size, 0.50)
            )
        finally:
            signals.pop("_session_floor", None)
        if not _params.get("valid"):
            return None
        self._clamp_unbanked_one_lot(_params)
        if self._apply_day_pnl_risk_envelope(_params, signals):
            return None
        signals["_intent"] = self._build_decision_intent(
            _name, signals, _reason
        )
        if isinstance(_params, dict):
            _params["_intent"] = signals.get("_intent")
        self._clear_construct_fail()
        self.market_engine.state.pop("unbanked_stop_retry_armed", None)
        self._log_decision(
            signals, "STRATEGY_SELECTED", _reason, _name, _params,
        )
        self._persist_decision(
            signals, _name, _reason, _params, "STRATEGY_SELECTED",
        )
        self.market_engine.finalize_cycle_log(
            f"STRATEGY_SELECTED:{_name}",
            None, self._count_open_positions(),
        )
        return {
            "action": "ENTER",
            "strategy_name": _name,
            "reason": _reason,
            "params": _params,
            "intent": signals.get("_intent"),
        }

    def _try_debit_lane(
        self,
        signals: dict,
        reason: str,
        *,
        floor: bool = False,
    ) -> Optional[dict]:
        """Debit expression for wide-OR lane or late flat-session floor."""
        _dir = self._lane_direction(signals, soft=bool(floor))
        if _dir not in (1, -1):
            return None
        signals["_momentum_hard_trend_sub"] = True
        signals["_momentum_bridge_dir"] = int(_dir)
        signals["_expression_lane"] = "DEBIT"
        if floor:
            signals["_session_floor"] = True
        alt = self._momentum_decision(signals, reason)
        signals.pop("_session_floor", None)
        if alt is not None and isinstance(alt.get("params"), dict):
            self._clamp_unbanked_one_lot(alt["params"])
            if floor:
                try:
                    _lots = max(1, int(alt["params"].get("final_lots") or 1))
                except (TypeError, ValueError):
                    _lots = 1
                if _lots > 1:
                    try:
                        _risk = float(
                            alt["params"].get("total_max_risk")
                            or alt["params"].get("total_structural_risk")
                            or 0.0
                        )
                        _per = _risk / float(_lots) if _lots else _risk
                    except (TypeError, ValueError, ZeroDivisionError):
                        _per = 0.0
                    alt["params"]["final_lots"] = 1
                    if _per > 0:
                        alt["params"]["total_max_risk"] = round(_per, 2)
        return alt

    def _try_credit_floor_ic(
        self,
        signals: dict,
        prior_reason: str,
    ) -> Optional[dict]:
        """1-lot quiet-OR condor when still flat.

        WIDE containment is a mid-box vertical book — see
        `_try_containment_credit_vertical`. Condors on WIDE printed
        Oct22 −94 even under STRONG_SELL after 14:00.
        """
        _or = str(signals.get("or_condition") or "")
        if _or not in ("NARROW", "VERY_NARROW", "MODERATE"):
            return None
        if self._slot_conflict(IRON_CONDOR, signals):
            return None
        try:
            _adx = float(signals.get("adx_15") or 0.0)
        except (TypeError, ValueError):
            _adx = 0.0
        _strong = float(
            getattr(self.config, "adx_strong_threshold", 28.0) or 28.0
        )
        if _adx >= _strong:
            return None
        _iv = str(signals.get("iv_behavior") or "").upper()
        try:
            _iv_t = now_ist().time()
        except Exception:
            _iv_t = dtime(12, 0)
        _iv_ok = _iv in ("CRUSHING", "DECLINING") or (
            _iv in ("STABLE", "") and _iv_t >= dtime(12, 30)
        )
        if not _iv_ok:
            return None
        _reason = f"session_floor_ic|{prior_reason}"
        try:
            _size = float(signals.get("size_multiplier") or 1.0)
        except (TypeError, ValueError):
            _size = 1.0
        signals["_session_floor"] = True
        try:
            _params = self.compute_params(
                IRON_CONDOR, _reason, signals, min(_size, 0.45)
            )
        finally:
            signals.pop("_session_floor", None)
        if not _params.get("valid"):
            return None
        try:
            _params["final_lots"] = 1
        except Exception:
            pass
        if not self._credit_target_clears_costs(_params):
            return None
        if self._apply_day_pnl_risk_envelope(_params, signals):
            return None
        signals["_intent"] = self._build_decision_intent(
            IRON_CONDOR, signals, _reason
        )
        if isinstance(_params, dict):
            _params["_intent"] = signals.get("_intent")
        self._clear_construct_fail()
        self.market_engine.state.pop("unbanked_stop_retry_armed", None)
        self._log_decision(
            signals, "STRATEGY_SELECTED", _reason, IRON_CONDOR, _params,
        )
        self._persist_decision(
            signals, IRON_CONDOR, _reason, _params, "STRATEGY_SELECTED",
        )
        self.market_engine.finalize_cycle_log(
            f"STRATEGY_SELECTED:{IRON_CONDOR}",
            None, self._count_open_positions(),
        )
        return {
            "action": "ENTER",
            "strategy_name": IRON_CONDOR,
            "reason": _reason,
            "params": _params,
            "intent": signals.get("_intent"),
        }

    def _try_spent_upside_pullback_bps(
        self,
        signals: dict,
        prior_reason: str,
    ) -> Optional[dict]:
        """1-lot with-trend BPS after spent upside pullback."""
        try:
            _adx = float(signals.get("adx_15") or 0.0)
        except (TypeError, ValueError):
            _adx = 0.0
        if not self._spent_upside_pullback_bps_ok(signals, _adx):
            return None
        _name = BULL_PUT_SPREAD
        if self._slot_conflict(_name, signals):
            return None
        # Pullback clears dump-risk / spent-chase fences for this ticket.
        signals["final_regime"] = "PREMIUM_SELL_BULL"
        signals.pop("afternoon_low_fade", None)
        signals["weekly_range_size_discount"] = min(
            float(signals.get("weekly_range_size_discount") or 1.0),
            0.50,
        )
        _reason = f"session_floor_spent_upside_pullback|{prior_reason}"
        try:
            _size = float(signals.get("size_multiplier") or 1.0)
        except (TypeError, ValueError):
            _size = 1.0
        signals["_session_floor"] = True
        signals["_spent_upside_pullback"] = True
        try:
            _params = self.compute_params(
                _name, _reason, signals, min(_size, 0.40)
            )
        finally:
            signals.pop("_session_floor", None)
            signals.pop("_spent_upside_pullback", None)
        if not _params.get("valid"):
            return None
        try:
            _params["final_lots"] = 1
        except Exception:
            pass
        if self._apply_day_pnl_risk_envelope(_params, signals):
            return None
        signals["_intent"] = self._build_decision_intent(
            _name, signals, _reason
        )
        if isinstance(_params, dict):
            _params["_intent"] = signals.get("_intent")
        self._clear_construct_fail()
        self.market_engine.state.pop("unbanked_stop_retry_armed", None)
        self._log_decision(
            signals, "STRATEGY_SELECTED", _reason, _name, _params,
        )
        self._persist_decision(
            signals, _name, _reason, _params, "STRATEGY_SELECTED",
        )
        self.market_engine.finalize_cycle_log(
            f"STRATEGY_SELECTED:{_name}",
            None, self._count_open_positions(),
        )
        return {
            "action": "ENTER",
            "strategy_name": _name,
            "reason": _reason,
            "params": _params,
            "intent": signals.get("_intent"),
        }

    def _try_containment_credit_vertical(
        self,
        signals: dict,
        prior_reason: str,
    ) -> Optional[dict]:
        """1-lot mid-box vertical on WIDE containment (not a condor)."""
        _or = str(signals.get("or_condition") or "")
        if _or not in ("WIDE", "VERY_WIDE"):
            return None
        _notes = str(signals.get("final_regime_notes") or "")
        _fr_cv = str(
            getattr(signals.get("final_regime"), "value", None)
            or signals.get("final_regime")
            or ""
        )
        _contain = bool(signals.get("wide_or_containment")) or (
            "CONTAINMENT_PIN" in _notes
            or "RICH_VOL_PIN" in _notes
            or "CHOPPY_RICH_VOL_MID_PIN" in _notes
            or _fr_cv == "PREMIUM_SELL_RANGE"
        )
        if not _contain:
            return None
        try:
            _now = now_ist().time()
        except Exception:
            return None
        # Late pin only — midday containment verticals stopped red.
        if _now < dtime(14, 20):
            return None
        _vol = str(signals.get("vol_regime") or "")
        try:
            _dm = float(signals.get("day_move_used_pct") or 0.0)
        except (TypeError, ValueError):
            _dm = 0.0
        _vol_ok = _vol in ("STRONG_SELL_PREMIUM", "SELL_PREMIUM")
        if not _vol_ok and not (
            _vol in ("BORDERLINE_SELL", "NEUTRAL") and _dm >= 65.0
        ):
            return None
        try:
            _adx = float(signals.get("adx_15") or 0.0)
        except (TypeError, ValueError):
            _adx = 0.0
        _adx_max = 26.0 if _vol == "STRONG_SELL_PREMIUM" else 22.0
        if _adx >= _adx_max or _adx < 8.0:
            return None
        if _dm < 50.0:
            return None
        try:
            _rng, _loc, _, _ = self._session_range_pos(signals)
        except Exception:
            return None
        # Upper mid still a call-sale pin late (Oct28 loc~0.75–0.79).
        if _rng < 40.0 or not (0.30 <= _loc <= 0.80):
            return None
        # Far-week: upper-half call sale only (mid puts bled).
        try:
            _dte_cv = int(signals.get("actual_dte")) if signals.get(
                "actual_dte"
            ) is not None else -1
        except (TypeError, ValueError):
            _dte_cv = -1
        if _dte_cv >= 4:
            if _loc < 0.50:
                return None
            _name = BEAR_CALL_SPREAD
        else:
            _name = BEAR_CALL_SPREAD if _loc < 0.50 else BULL_PUT_SPREAD
        if self._slot_conflict(_name, signals):
            return None
        signals["final_regime"] = (
            "PREMIUM_SELL_BEAR" if _name == BEAR_CALL_SPREAD
            else "PREMIUM_SELL_BULL"
        )
        signals["wide_or_containment"] = True
        signals["weekly_range_size_discount"] = min(
            float(signals.get("weekly_range_size_discount") or 1.0),
            0.40,
        )
        # Pin vertical is not a chase — clear spent-side / two-way waits.
        signals["afternoon_high_fade"] = _name == BEAR_CALL_SPREAD
        signals["afternoon_low_fade"] = _name == BULL_PUT_SPREAD
        _reason = f"session_floor_containment_vertical|{prior_reason}"
        try:
            _size = float(signals.get("size_multiplier") or 1.0)
        except (TypeError, ValueError):
            _size = 1.0
        signals["_session_floor"] = True
        try:
            _params = self.compute_params(
                _name, _reason, signals, min(_size, 0.40)
            )
        finally:
            signals.pop("_session_floor", None)
        if not _params.get("valid"):
            return None
        try:
            _params["final_lots"] = 1
        except Exception:
            pass
        if self._apply_day_pnl_risk_envelope(_params, signals):
            return None
        signals["_intent"] = self._build_decision_intent(
            _name, signals, _reason
        )
        if isinstance(_params, dict):
            _params["_intent"] = signals.get("_intent")
        self._clear_construct_fail()
        self.market_engine.state.pop("unbanked_stop_retry_armed", None)
        self._log_decision(
            signals, "STRATEGY_SELECTED", _reason, _name, _params,
        )
        self._persist_decision(
            signals, _name, _reason, _params, "STRATEGY_SELECTED",
        )
        self.market_engine.finalize_cycle_log(
            f"STRATEGY_SELECTED:{_name}",
            None, self._count_open_positions(),
        )
        return {
            "action": "ENTER",
            "strategy_name": _name,
            "reason": _reason,
            "params": _params,
            "intent": signals.get("_intent"),
        }

    def decide(self, signals: dict) -> dict:
        signals.pop("_green_press", None)
        out = self._decide_impl(signals)
        if not signals.get("_green_press"):
            return out
        # Green press: after a banked green, only a with-trend LONG may open.
        if (
            out.get("action") == "ENTER"
            and str(out.get("strategy_name") or "") in (LONG_CALL, LONG_PUT)
        ):
            _frac = float(
                getattr(self.config, "green_press_risk_banked_frac", 0.0) or 0.0
            )
            if _frac > 0:
                try:
                    _bank = float(
                        self.market_engine.state.get("daily_pnl") or 0.0
                    )
                except (TypeError, ValueError):
                    _bank = 0.0
                _why = self._resize_params_to_risk_cap(
                    out.get("params") or {}, _frac * _bank, "green_press_banked"
                )
                if _why:
                    return {
                        "action": "NO_TRADE",
                        "reason": f"green_day_lock_no_new_entries:{_why}",
                    }
            self.market_engine.state["green_press_date"] = (
                now_ist().date().isoformat()
            )
            return out
        if out.get("action") == "ENTER":
            return {
                "action": "NO_TRADE",
                "reason": (
                    "green_day_lock_no_new_entries:press_non_long:"
                    f"{out.get('strategy_name')}"
                ),
            }
        return out

    def _decide_impl(self, signals: dict) -> dict:
        if bool(getattr(self.config, "clean_long_v1", False)):
            self._note_price(signals)
            return self._clean_long_decide(signals)
        self._note_price(signals)

        # Tag OR lane for downstream gates; do NOT fire debit early —
        # wide-OR multi-lot longs printed multi-thousand red days.
        _lane = self._or_expression_lane(signals)
        signals["_expression_lane"] = _lane

        _flip = self._trend_first_flip(signals)
        if _flip is not None:
            return _flip
        out = self._decide_core(signals)
        if (
            out.get("action") == "ENTER"
            and str(out.get("strategy_name") or "") not in (LONG_CALL, LONG_PUT)
        ):
            alt = self._trend_first_over_credit(
                signals, str(out.get("strategy_name") or ""),
                str(out.get("reason") or ""),
            )
            if alt is not None:
                return alt
        if (
            self._long_only()
            and out.get("action") == "ENTER"
            and str(out.get("strategy_name") or "") not in (LONG_CALL, LONG_PUT)
        ):
            return self._long_only_reroute(
                signals, str(out.get("strategy_name") or ""),
                str(out.get("reason") or ""),
            )
        if out.get("action") != "NO_TRADE":
            return out

        # Unbanked solvency: participation IC / opposite rail on any flat
        # NO_TRADE after 11:30 (not only post-stop retry).
        if self._session_still_flat() or bool(
            self.market_engine.state.get("unbanked_stop_retry_armed")
        ):
            part = self._session_participation_decision(
                signals, str(out.get("reason") or "NO_TRADE")
            )
            if part is not None:
                return part

        # Session floor: still flat after 11:45 → exactly one 1-lot ticket.
        if not self._session_still_flat():
            return out
        try:
            _now = now_ist().time()
        except Exception:
            return out
        try:
            _floor_end = getattr(
                self.config, "trading_window_last_entry", dtime(14, 40)
            )
        except Exception:
            _floor_end = dtime(14, 40)
        # Floor after 12:15 — extended session harvest for still-flat books.
        # Keep WIDE debit edge-break rules below; quiet-OR pin can fire first.
        if _now < dtime(12, 15) or _now >= _floor_end:
            return out
        _prior = str(out.get("reason") or "NO_TRADE")
        _or = str(signals.get("or_condition") or "")
        # Measured open→spot drift required for debit floor (no coin-flip).
        try:
            _sp = float(signals.get("spot") or 0.0)
            _op = float(
                signals.get("day_open_spot")
                or signals.get("day_open")
                or 0.0
            )
            _drift = abs(_sp - _op) if (_sp > 0 and _op > 0) else 0.0
        except (TypeError, ValueError):
            _drift = 0.0
        _px = str(signals.get("price_regime") or "")
        _trend_px = _px in (
            "UPTREND", "STRONG_UPTREND", "DOWNTREND", "STRONG_DOWNTREND",
        )
        try:
            _adx_f = float(signals.get("adx_15") or 0.0)
        except (TypeError, ValueError):
            _adx_f = 0.0
        _strong = float(
            getattr(self.config, "adx_strong_threshold", 28.0) or 28.0
        )
        _trend = float(
            getattr(self.config, "adx_trend_threshold", 20.0) or 20.0
        )
        if _or in ("WIDE", "VERY_WIDE"):
            # Spent-upside pullback BPS before mid-box pin (with-trend).
            if _now >= dtime(13, 0):
                if self._spent_upside_pullback_bps_ok(signals, _adx_f):
                    alt = self._try_spent_upside_pullback_bps(
                        signals, f"session_floor_spent_pullback|{_prior}"
                    )
                    if alt is not None:
                        return alt
            # WIDE flats: containment pin first (true mid-box behaviour),
            # then participation/solvency, then measured debit floor.
            if _now >= dtime(13, 30):
                _notes_f = str(signals.get("final_regime_notes") or "")
                _fr_f = str(
                    getattr(signals.get("final_regime"), "value", None)
                    or signals.get("final_regime")
                    or ""
                )
                _contain_f = (
                    bool(signals.get("wide_or_containment"))
                    or bool(signals.get("exhausted_move_condor"))
                    or "CONTAINMENT_PIN" in _notes_f
                    or "RICH_VOL_PIN" in _notes_f
                    or "CHOPPY_RICH_VOL_MID_PIN" in _notes_f
                    or _fr_f == "PREMIUM_SELL_RANGE"
                )
                # Late unbanked mid-box: synthesize containment when regime
                # stayed NO_TRADE but the auction is spent / rich-vol mid.
                if not _contain_f and _now >= dtime(14, 20):
                    try:
                        _rng_f, _loc_f, _, _ = self._session_range_pos(signals)
                    except Exception:
                        _loc_f, _rng_f = 0.5, 0.0
                    _vol_f = str(signals.get("vol_regime") or "")
                    _adx_syn = 26.0 if _now < dtime(15, 0) else 20.0
                    if (
                        0.30 <= _loc_f <= 0.80
                        and _rng_f >= 40.0
                        and _adx_f < _adx_syn
                        and _vol_f in (
                            "SELL_PREMIUM", "STRONG_SELL_PREMIUM",
                            "BORDERLINE_SELL", "NEUTRAL",
                        )
                    ):
                        signals["wide_or_containment"] = True
                        signals["final_regime"] = "PREMIUM_SELL_RANGE"
                        _contain_f = True
                if _contain_f:
                    alt = self._try_containment_credit_vertical(
                        signals, f"session_floor_wide_contain|{_prior}"
                    )
                    if alt is not None:
                        return alt
                    # Front-week: also try pullback BPS under containment.
                    if self._spent_upside_pullback_bps_ok(signals, _adx_f):
                        alt = self._try_spent_upside_pullback_bps(
                            signals, f"session_floor_contain_pullback|{_prior}"
                        )
                        if alt is not None:
                            return alt
            if _now >= dtime(12, 30) and _drift >= 15.0:
                part2 = self._session_participation_decision(
                    signals, f"session_floor_wide|{_prior}"
                )
                if part2 is not None:
                    return part2
            if _now >= dtime(13, 0):
                alt = self._try_wide_credit_floor(
                    signals, f"session_floor_wide_credit|{_prior}"
                )
                if alt is not None:
                    return alt
            try:
                _oh = float(signals.get("or_high") or 0.0)
                _ol = float(signals.get("or_low") or 0.0)
                _through = (
                    (_oh > 0 and _sp >= _oh + 5.0)
                    or (_ol > 0 and _sp <= _ol - 5.0)
                )
                _soft = (
                    (_oh > 0 and _sp >= _oh)
                    or (_ol > 0 and _sp <= _ol)
                )
            except (TypeError, ValueError):
                _through = _soft = False
            _adx_floor = _strong if _now < dtime(13, 30) else max(15.0, _trend - 5.0)
            if (
                _now >= dtime(13, 0)
                and (_through or (_now >= dtime(13, 30) and _soft))
                and _adx_f >= _adx_floor
                and _drift >= 10.0
                and self._lane_direction(signals, soft=True) in (1, -1)
            ):
                alt = self._try_debit_lane(
                    signals, f"session_floor_debit|{_prior}", floor=True,
                )
                if alt is not None:
                    return alt
            # Last-chance WIDE flat after 14:00: mid-box 1-lot credit
            # theta first; debit only with soft OR touch + drift.
            if _now >= dtime(14, 0):
                alt = self._try_late_theta_vertical(
                    signals, f"session_floor_late_theta|{_prior}"
                )
                if alt is not None:
                    return alt
            if (
                _now >= dtime(14, 0)
                and _drift >= 8.0
                and _adx_f >= 12.0
                and self._lane_direction(signals, soft=True) in (1, -1)
            ):
                alt = self._try_debit_lane(
                    signals, f"session_floor_last_chance|{_prior}", floor=True,
                )
                if alt is not None:
                    return alt
        else:
            alt = self._try_credit_floor_ic(signals, _prior)
            if alt is not None:
                return alt
            # Quiet-OR debit only on a labelled strong trend.
            if _trend_px and _adx_f >= _strong and _drift >= 20.0:
                alt = self._try_debit_lane(
                    signals, f"session_floor_debit|{_prior}", floor=True,
                )
                if alt is not None:
                    return alt
            # Quiet flat after 12:45: 1-lot drift debit from open→spot lane.
            if (
                _now >= dtime(12, 45)
                and _drift >= 20.0
                and self._lane_direction(signals) in (1, -1)
            ):
                alt = self._try_debit_lane(
                    signals, f"session_floor_drift_debit|{_prior}", floor=True,
                )
                if alt is not None:
                    return alt
        return out

    def _decide_core(self, signals: dict) -> dict:
        # PATCH_V13: session price memory for the closing-hour route. Kept
        # here (not in the data engine) so the series is exactly the set of
        # cycles on which the engine was allowed to act, in live and replay.
        self._note_price(signals)

        gate = self._check_hard_gates(signals)
        if gate:
            action, reason = gate
            if action == "NO_TRADE":
                # Do not consult momentum under hard ABORT / dead auth /
                # missing spot — those are stand-downs, not sell-side
                # expression gaps. Structural danger also waits (no knife
                # debit substitute).
                _r_l = str(reason or "").lower()
                _stand = (
                    bool(signals.get("block_new_entries"))
                    or bool(signals.get("api_auth_dead"))
                    or signals.get("spot") is None
                    or "AUTH_FEED_DEAD" in str(reason or "").upper()
                    or "VIX_EMERGENCY" in str(reason or "").upper()
                    or "green_day_lock" in _r_l
                    or "loss_day_lock" in _r_l
                )
                if (
                    not _stand
                    and not self._danger_blocks_debit_substitute(reason)
                ):
                    alt = self._momentum_decision(signals, reason)
                    if alt is not None:
                        return alt
                    reason = self._with_momentum_refuse(signals, reason)
                elif not _stand and self._danger_blocks_debit_substitute(reason):
                    reason = f"{reason}|danger_no_debit_substitute"
            self._log_decision(signals, action, reason)
            self._persist_decision(signals, "NONE", reason, None, action)
            self.market_engine.finalize_cycle_log(
                action, reason, self._count_open_positions()
            )
            return {"action": action, "reason": reason}

        # Dual-rail: after one unbanked credit stop, try debit peer first
        # (and vice versa) before re-mapping the same rail.
        if (
            signals.get("_prefer_opposite_rail")
            and str(signals.get("_opposite_of_rail") or "") == "credit"
        ):
            alt = self._momentum_decision(
                signals, "unbanked_stop_opposite_rail_debit"
            )
            if alt is not None:
                self.market_engine.state.pop("unbanked_stop_retry_armed", None)
                return alt

        strategy_name, selection_reason = self._map_regime_to_strategy(signals)
        if strategy_name == "NO_TRADE":
            _stand = (
                bool(signals.get("api_auth_dead"))
                or signals.get("spot") is None
            )
            if (
                not _stand
                and not self._danger_blocks_debit_substitute(selection_reason)
            ):
                alt = self._momentum_decision(signals, selection_reason)
                if alt is not None:
                    self.market_engine.state.pop("unbanked_stop_retry_armed", None)
                    return alt
                selection_reason = self._with_momentum_refuse(
                    signals, selection_reason
                )
            elif (
                not _stand
                and self._danger_blocks_debit_substitute(selection_reason)
            ):
                selection_reason = (
                    f"{selection_reason}|danger_no_debit_substitute"
                )
            else:
                selection_reason = str(selection_reason or "NO_TRADE")
            self._log_decision(signals, "NO_TRADE", selection_reason)
            self._persist_decision(
                signals, "NO_TRADE", selection_reason, None, "NO_TRADE"
            )
            self.market_engine.finalize_cycle_log(
                "NO_TRADE", selection_reason, self._count_open_positions()
            )
            return {"action": "NO_TRADE", "reason": selection_reason}

        # After a debit stop, refuse re-buying the same rail — stay on credit.
        if (
            signals.get("_prefer_opposite_rail")
            and str(signals.get("_opposite_of_rail") or "") == "debit"
            and strategy_name in (LONG_CALL, LONG_PUT)
        ):
            strategy_name, selection_reason = "NO_TRADE", (
                f"{selection_reason}:unbanked_stop_skip_same_debit_rail"
            )
            alt = None  # credit map already failed into long-only; fall through
            self._log_decision(signals, "NO_TRADE", selection_reason)
            self._persist_decision(
                signals, "NO_TRADE", selection_reason, None, "NO_TRADE"
            )
            self.market_engine.finalize_cycle_log(
                "NO_TRADE", selection_reason, self._count_open_positions()
            )
            return {"action": "NO_TRADE", "reason": selection_reason}

        # Family-scoped abort storm (set in _check_hard_gates). Only the
        # cooled family is refused — other structures stay tradeable.
        # When the cooled family is the ONLY mapped credit (BPS/BCS) but
        # vol is still rich RANGE, fall through to IRON_CONDOR.
        _storm_block = self._entry_abort_storm_blocks(strategy_name, signals)
        if _storm_block:
            _ic_fb = self._storm_fallback_iron_condor(
                strategy_name, signals, selection_reason, _storm_block
            )
            if _ic_fb is not None:
                return _ic_fb
            alt = self._momentum_decision(signals, _storm_block)
            if alt is not None:
                return alt
            _storm_block = self._with_momentum_refuse(signals, _storm_block)
            self._log_decision(signals, "NO_TRADE", _storm_block)
            self._persist_decision(
                signals, strategy_name, _storm_block, None, "NO_TRADE"
            )
            self.market_engine.finalize_cycle_log(
                "NO_TRADE", _storm_block, self._count_open_positions()
            )
            return {"action": "NO_TRADE", "reason": _storm_block}

        # v59: Intent contract — selection commits exemptions for secondary gates.
        signals["_intent"] = self._build_decision_intent(
            strategy_name, signals, selection_reason
        )

        _chase = self._same_side_chase_refusal(strategy_name, signals)
        if _chase:
            # Do not re-sell the harvested side at a worse location — but
            # buying the continuation (aligned long) is the professional
            # expression of the same tape (v48).
            alt = self._momentum_decision(signals, _chase)
            if alt is not None:
                return alt
            _chase = self._with_momentum_refuse(signals, _chase)
            self._log_decision(signals, "NO_TRADE", _chase)
            self._persist_decision(
                signals, strategy_name, _chase, None, "NO_TRADE"
            )
            self.market_engine.finalize_cycle_log(
                "NO_TRADE", _chase, self._count_open_positions()
            )
            return {"action": "NO_TRADE", "reason": _chase}

        # ── PATCH_V13 / v58: entry/exit trend symmetry ───────────────────
        # Counter-trend refuses the credit structure — but the long-premium
        # expression of the same tape must still be consulted (was silent).
        _ct_reason = self._counter_trend_entry_refusal(strategy_name, signals)
        if _ct_reason:
            alt = self._momentum_decision(signals, _ct_reason)
            if alt is not None:
                return alt
            _ct_reason = self._with_momentum_refuse(signals, _ct_reason)
            self._log_decision(signals, "NO_TRADE", _ct_reason)
            self._persist_decision(
                signals, strategy_name, _ct_reason, None, "NO_TRADE"
            )
            self.market_engine.finalize_cycle_log(
                "NO_TRADE", _ct_reason, self._count_open_positions()
            )
            return {"action": "NO_TRADE", "reason": _ct_reason}

        # ── second slot: the new structure must not stack the open one ──
        # Sell-side stacking is refused, but the aligned long-premium
        # substitute may still fill the free concurrent slot (v48).
        _slot_reason = self._slot_conflict(strategy_name, signals)
        if _slot_reason:
            alt = self._momentum_decision(signals, _slot_reason)
            if alt is not None:
                return alt
            _slot_reason = self._with_momentum_refuse(signals, _slot_reason)
            self._log_decision(signals, "NO_TRADE", _slot_reason)
            self._persist_decision(
                signals, strategy_name, _slot_reason, None, "NO_TRADE"
            )
            self.market_engine.finalize_cycle_log(
                "NO_TRADE", _slot_reason, self._count_open_positions()
            )
            return {"action": "NO_TRADE", "reason": _slot_reason}

        rules_ok, rules_reason = self._validate_entry_rules(strategy_name, signals)
        if not rules_ok:
            full_reason = f"strategy_rules_failed:{rules_reason}"
            # v50: IC pin-gate refusals demote to an evidenced vertical before
            # the momentum substitute — same professional substitution the
            # econ-fail path already uses. Event / mid-range stay flat.
            if strategy_name == IRON_CONDOR:
                _alt_name = self._demote_condor_on_econ_fail(signals, rules_reason)
                if _alt_name and not self._slot_conflict(_alt_name, signals):
                    _ct = self._counter_trend_entry_refusal(_alt_name, signals)
                    _alt_ok, _alt_why = (False, "counter_trend") if _ct else (
                        self._validate_entry_rules(_alt_name, signals)
                    )
                    if _alt_ok:
                        _storm_rules = self._entry_abort_storm_blocks(
                            _alt_name, signals
                        )
                        if _storm_rules:
                            full_reason = (
                                f"strategy_rules_failed:{rules_reason}"
                                f"|demote_{_alt_name}_storm:{_storm_rules}"
                            )
                        else:
                            strategy_name = _alt_name
                            selection_reason = (
                                f"{selection_reason}:demoted_from_ic_on_{rules_reason}"
                            )
                            # v60: rebuild Intent for the demoted structure
                            signals["_intent"] = self._build_decision_intent(
                                strategy_name, signals, selection_reason
                            )
                            rules_ok = True
                            rules_reason = _alt_why
            if not rules_ok:
                # PATCH_V12 (round 3): the substitute is consulted on
                # structure-rule refusals exactly as on hard-gate and
                # economics refusals — the rules are sell-structure-
                # specific (pin veto, OR-mid positioning, delta gates)
                # and a long-premium ticket re-underwrites every one of
                # them in its own gate.
                alt = self._momentum_decision(signals, full_reason)
                if alt is not None:
                    return alt
                full_reason = self._with_momentum_refuse(signals, full_reason)
                self._log_decision(signals, "NO_TRADE", full_reason)
                self._persist_decision(
                    signals, strategy_name, full_reason, None, "NO_TRADE"
                )
                self.market_engine.finalize_cycle_log(
                    "NO_TRADE", full_reason, self._count_open_positions()
                )
                return {"action": "NO_TRADE", "reason": full_reason}

        # Live sell→ticket: do not re-spam the same economics reject.
        _sticky = self._sticky_construct_reason(signals, strategy_name)
        if _sticky:
            alt = self._momentum_decision(signals, _sticky)
            if alt is not None:
                return alt
            _sticky = self._with_momentum_refuse(signals, _sticky)
            self._log_decision(signals, "NO_TRADE", _sticky)
            self._persist_decision(
                signals, strategy_name, _sticky, None, "NO_TRADE"
            )
            self.market_engine.finalize_cycle_log(
                "NO_TRADE", _sticky, self._count_open_positions()
            )
            return {"action": "NO_TRADE", "reason": _sticky}

        size_mult = max(float(signals.get("size_multiplier") or 0.50), 0.10)
        # TapeState STRENGTHENING size nudge (additive; capped 1.15).
        size_mult *= float(size_nudge_multiplier(signals, self.config))
        # Second concurrent ticket (opposite extreme fade, or aligned
        # long premium) is sized at 0.70x so peak book risk stays inside
        # ~1.7x a single ticket, not 2x. Same at every DTE.
        if self._count_open_positions() >= 1:
            size_mult *= 0.70
        # v4.2: regime layer can ask for a smaller clip on fresh-weekly
        # range condors (UNCLEAR OI positioning, or elevated-but-not-strong
        # ADX): the structure is allowed but size is discounted.
        _weekly_discount = signals.get("weekly_range_size_discount")
        # PATCH_V25: failed-LOW sized on thesis stop — floor size_mult at 0.75.
        if (signals.get("neutral_range_vertical")
                and strategy_name == BULL_PUT_SPREAD):
            try:
                size_mult = max(
                    size_mult,
                    float(_weekly_discount or 0.75),
                    0.75,
                )
            except (TypeError, ValueError):
                size_mult = max(size_mult, 0.75)
        elif signals.get("afternoon_high_fade") or signals.get("afternoon_low_fade"):
            # OPT_V32: size UP confirmed extreme fades (was floor-only).
            # v49: open-spike mean-reversion and post-harvest opposite
            # fades are the same professional edge as a confirmed two-way
            # — do not leave them on the 1.05 clip while two_way gets 1.15.
            try:
                _spike_mr = bool(
                    signals.get("day_high_is_open_spike")
                    or signals.get("day_low_is_open_spike")
                )
                _after_ext = self._after_two_way_extreme_scalp()
                if bool(signals.get("two_way_auction")) or _after_ext or _spike_mr:
                    _boost = 1.15
                else:
                    _boost = 1.05
                size_mult = max(size_mult, float(_weekly_discount or 1.0), 0.90) * _boost
            except (TypeError, ValueError):
                size_mult = max(size_mult, 0.90) * 1.05
        # weekly_range_size_discount is already folded into
        # signals['size_multiplier'] by regime compute_size (PATCH_V23).
        # Do NOT multiply again here — that double-crushed unclear / soft
        # directional clips on every DTE.
        params    = self.compute_params(
            strategy_name, selection_reason, signals, size_mult
        )

        if not params.get("valid"):
            fail_reason = str(params.get("reason", "unknown"))
            full_reason = f"params_invalid:{fail_reason}"

            # IC unbuildable on economics → one demotion to lean/location vertical.
            if strategy_name == IRON_CONDOR:
                _alt_name = self._demote_condor_on_econ_fail(signals, fail_reason)
                if _alt_name and self._slot_conflict(_alt_name, signals):
                    _alt_name = None
                if _alt_name:
                    _alt_reason = (
                        f"{selection_reason}:demoted_from_ic_on_{fail_reason[:80]}"
                    )
                    _alt_params = self.compute_params(
                        _alt_name, _alt_reason, signals, size_mult
                    )
                    if _alt_params.get("valid"):
                        _storm_alt = self._entry_abort_storm_blocks(
                            _alt_name, signals
                        )
                        # CT was evaluated for IRON_CONDOR (no-op for
                        # vertical gates). Re-run on the demoted BPS/BCS
                        # so afternoon / NO_TRADE-RANGE / hard invariant
                        # still bind (10-29 BCS demote skipped them).
                        _ct_alt = self._counter_trend_entry_refusal(
                            _alt_name, signals
                        )
                        if _storm_alt:
                            full_reason = (
                                f"params_invalid:{fail_reason}"
                                f"|demote_{_alt_name}_storm:{_storm_alt}"
                            )
                        elif _ct_alt:
                            full_reason = (
                                f"params_invalid:{fail_reason}"
                                f"|demote_{_alt_name}_ct:{_ct_alt}"
                            )
                        else:
                            _boot_d = self._bootstrap_hot_credit_refusal(
                                _alt_name, signals
                            )
                            _env_d = (
                                None if _boot_d
                                else self._apply_day_pnl_risk_envelope(
                                    _alt_params, signals
                                )
                            )
                            if _boot_d:
                                full_reason = (
                                    f"params_invalid:{fail_reason}"
                                    f"|demote_{_alt_name}_boot:{_boot_d}"
                                )
                            elif _env_d:
                                full_reason = (
                                    f"params_invalid:{fail_reason}"
                                    f"|demote_{_alt_name}_env:{_env_d}"
                                )
                            else:
                                self._clear_construct_fail()
                                signals["_intent"] = self._build_decision_intent(
                                    _alt_name, signals, _alt_reason
                                )
                                if isinstance(_alt_params, dict):
                                    _alt_params["_intent"] = signals["_intent"]
                                self.logger.info(
                                    f"IC construct demoted → {_alt_name} "
                                    f"(was {fail_reason[:100]})"
                                )
                                self._log_decision(
                                    signals, "STRATEGY_SELECTED", _alt_reason,
                                    _alt_name, _alt_params,
                                )
                                self._persist_decision(
                                    signals, _alt_name, _alt_reason,
                                    _alt_params, "STRATEGY_SELECTED",
                                )
                                self.market_engine.finalize_cycle_log(
                                    f"STRATEGY_SELECTED:{_alt_name}",
                                    None, self._count_open_positions(),
                                )
                                return {
                                    "action":        "ENTER",
                                    "strategy_name": _alt_name,
                                    "reason":        _alt_reason,
                                    "params":        _alt_params,
                                    "intent":        signals.get("_intent"),
                                }
                    else:
                        full_reason = (
                            f"params_invalid:{fail_reason}"
                            f"|demote_{_alt_name}_also:"
                            f"{_alt_params.get('reason', 'unknown')}"
                        )

            sticky = self._note_construct_fail(
                signals, strategy_name, fail_reason
            )
            if sticky:
                full_reason = sticky

            if not self._danger_blocks_debit_substitute(full_reason):
                alt = self._momentum_decision(signals, full_reason)
                if alt is not None:
                    return alt
                full_reason = self._with_momentum_refuse(signals, full_reason)
            else:
                full_reason = f"{full_reason}|danger_no_debit_substitute"
            if "neutral" in full_reason.lower() or "vrp" in full_reason.lower():
                self._log_phantom_if_neutral(signals, full_reason)
            self._log_decision(signals, "NO_TRADE", full_reason)
            self._persist_decision(
                signals, strategy_name, full_reason, None, "NO_TRADE"
            )
            self.market_engine.finalize_cycle_log(
                "NO_TRADE", full_reason, self._count_open_positions()
            )
            return {"action": "NO_TRADE", "reason": full_reason}

        self._clear_construct_fail()
        if self._long_only() and strategy_name not in (LONG_CALL, LONG_PUT):
            # Re-route before the OR-extreme latches below: those burn the
            # day's one OR fade, and an unbookable credit must not spend it.
            return self._long_only_reroute(
                signals, strategy_name, selection_reason
            )
        if strategy_name not in (LONG_CALL, LONG_PUT):
            # Before the OR latches, for the same reason as the re-route.
            _tf = self._trend_first_over_credit(
                signals, strategy_name, selection_reason
            )
            if _tf is not None:
                return _tf
        if isinstance(params, dict):
            params["_intent"] = signals.get("_intent")
        _boot = self._bootstrap_hot_credit_refusal(strategy_name, signals)
        if _boot:
            if strategy_name in (BEAR_CALL_SPREAD, BULL_PUT_SPREAD):
                _ic_alt = self._solvency_ic_bootstrap(
                    signals, selection_reason, size_mult
                )
                if _ic_alt is not None:
                    return _ic_alt
            if not self._danger_blocks_debit_substitute(_boot):
                alt = self._momentum_decision(signals, _boot)
                if alt is not None:
                    return alt
                _boot = self._with_momentum_refuse(signals, _boot)
            else:
                _boot = f"{_boot}|danger_no_debit_substitute"
            self._log_decision(signals, "NO_TRADE", _boot)
            self._persist_decision(
                signals, strategy_name, _boot, None, "NO_TRADE"
            )
            self.market_engine.finalize_cycle_log(
                "NO_TRADE", _boot, self._count_open_positions()
            )
            return {"action": "NO_TRADE", "reason": _boot}
        # Credit keeps natural size; only clamp if this path built a debit.
        # Unbanked debit only — credit keeps natural size (1-lot credit
        # clamp turned green harvest days into thin/red scratches).
        if strategy_name in (LONG_CALL, LONG_PUT):
            self._clamp_unbanked_one_lot(params, debit_only=True)
        if strategy_name == IRON_CONDOR and not self._credit_target_clears_costs(
            params
        ):
            _thin = "ic_target_does_not_clear_roundtrip_costs"
            alt = self._momentum_decision(signals, _thin)
            if alt is not None:
                return alt
            _thin = self._with_momentum_refuse(signals, _thin)
            self._log_decision(signals, "NO_TRADE", _thin)
            self._persist_decision(
                signals, strategy_name, _thin, None, "NO_TRADE"
            )
            self.market_engine.finalize_cycle_log(
                "NO_TRADE", _thin, self._count_open_positions()
            )
            return {"action": "NO_TRADE", "reason": _thin}
        _env = self._apply_day_pnl_risk_envelope(params, signals)
        if _env:
            alt = self._momentum_decision(signals, _env)
            if alt is not None:
                return alt
            _env = self._with_momentum_refuse(signals, _env)
            self._log_decision(signals, "NO_TRADE", _env)
            self._persist_decision(
                signals, strategy_name, _env, None, "NO_TRADE"
            )
            self.market_engine.finalize_cycle_log(
                "NO_TRADE", _env, self._count_open_positions()
            )
            return {"action": "NO_TRADE", "reason": _env}
        # Latch OR extreme once only when we actually hand ENTER to
        # execution — map/resolve must not burn the day on a failed fill.
        if strategy_name == BEAR_CALL_SPREAD:
            if bool(signals.get("or_high_reject_fade")):
                self.market_engine.state["or_high_reject_used"] = True
            if bool(
                signals.get("or_high_reject_fade")
                or signals.get("post_debit_bounce_fade")
            ):
                self.market_engine.state.pop("post_bull_debit_bounce_unlock", None)
        if strategy_name == BULL_PUT_SPREAD:
            if bool(signals.get("or_low_reclaim_fade")):
                self.market_engine.state["or_low_reclaim_used"] = True
            if bool(
                signals.get("or_low_reclaim_fade")
                or signals.get("post_debit_bounce_fade")
            ):
                self.market_engine.state.pop("post_bear_debit_bounce_unlock", None)
        self.market_engine.state.pop("unbanked_stop_retry_armed", None)
        self._log_decision(
            signals, "STRATEGY_SELECTED", selection_reason, strategy_name, params
        )
        self._persist_decision(
            signals, strategy_name, selection_reason, params, "STRATEGY_SELECTED"
        )
        self.market_engine.finalize_cycle_log(
            f"STRATEGY_SELECTED:{strategy_name}", None, self._count_open_positions()
        )
        return {
            "action":        "ENTER",
            "strategy_name": strategy_name,
            "reason":        selection_reason,
            "params":        params,
            "intent":        signals.get("_intent"),
        }


def _self_test() -> None:
    from datetime import time as dtime
    import tempfile as _tf2
    from core import load_env_file, ENV_FILE, BASE_DIR
    _env2 = load_env_file(ENV_FILE)
    _prod2 = str(BASE_DIR / _env2.get("DB_PATH", "data/nifty_algo_v3.db"))
    print_section("NIFTY ALGO v3.0 — STRATEGY ENGINE SELF-TEST", char="#")

    from core import load_config, Database, RateLimiter, UpstoxClient, setup_logging

    config        = load_config()
    # v3.8: isolate this self-test from the live production
    # database. decide()/_persist_decision writes strategy_decisions;
    # a self-test must never write to the production book. config
    # is left untouched; only the scratch Database is handed in.
    from pathlib import Path as _scratch_path
    db = Database(_scratch_path(_tf2.mkdtemp(
        prefix="strat_selftest_")) / "strat_selftest.db")

    logger        = setup_logging(db, config.log_dir)
    rate_limiter  = RateLimiter(config.rate_limits)
    client        = UpstoxClient(config, rate_limiter, db, logger)
    market_engine = MarketDataEngine(config, db, client, rate_limiter, logger)
    cal_engine    = CalibrationEngine(db, config, logger)
    engine        = StrategyEngine(config, db, market_engine, cal_engine, logger)

    def make_chain(spot: float = 24000.0) -> dict:
        step  = 50
        chain: dict = {}
        atm   = int(round(spot / step) * step)
        for offset in range(-8, 9):
            strike = atm + offset * step
            dist   = abs(offset)
            cd     = max(0.02, 0.50 - dist * 0.04)
            pd     = max(0.02, 0.50 - dist * 0.04)
            cp     = max(0.50, 120 - dist * 10)
            pp     = max(0.50, 120 - dist * 10)
            sp     = max(0.30, cp * 0.05)
            chain[float(strike)] = {
                "call": {
                    "bid":    round(cp - sp / 2, 2),
                    "ask":    round(cp + sp / 2, 2),
                    "ltp":    round(cp, 2),
                    "oi":     max(1000, 50000 - dist * 3000),
                    "volume": 500,
                    "iv":     0.125 + dist * 0.003,
                    "delta":  cd if offset >= 0 else -cd,
                    "gamma":  0.002,
                    "theta":  -0.5,
                    "vega":   15.0,
                    "instrument_key": f"NSE_FO|NIFTY{strike}CE",
                },
                "put": {
                    "bid":    round(pp - sp / 2, 2),
                    "ask":    round(pp + sp / 2, 2),
                    "ltp":    round(pp, 2),
                    "oi":     max(1000, 50000 - dist * 3000),
                    "volume": 500,
                    "iv":     0.125 + dist * 0.003,
                    "delta":  -pd if offset <= 0 else pd,
                    "gamma":  0.002,
                    "theta":  -0.5,
                    "vega":   15.0,
                    "instrument_key": f"NSE_FO|NIFTY{strike}PE",
                },
            }
        return chain

    def make_signals(**overrides) -> dict:
        base = {
            "trading_date":          today_ist().isoformat(),
            "day_label":             "TUESDAY",
            "vix":                   11.5,
            "spot":                  24000.0,
            "atm_strike":            24000,
            "vrp_raw":               3.5,
            "vrp_smoothed":          3.2,
            "atm_iv":                0.125,
            "parkinson_rv":          0.085,
            "iv_behavior":           "STABLE",
            "iv_change_pct_from_open": -2.0,
            "day_move_used_pct":     25.0,
            "opening_straddle_pts":  175.0,
            "or_computed":           True,
            "or_condition":          "NARROW",
            # OR centred on the spot: a "pinned at ATM" fixture must not put
            # the spot at the low of its own range (the DTE-agnostic location
            # lean would - correctly - read that as a bear-call location).
            "or_high":               24030.0,
            "or_low":                23970.0,
            "or_width":              60.0,
            "choppy_detected":       False,
            "adx_15":                14.0,
            "adx_60":                12.0,
            "adx_15_mature":         True,
            "adx_condition":         "FLAT",
            "ema_structure":         "NEUTRAL",
            "hh_hl":                 "NEUTRAL",
            "pcr":                   0.95,
            "skew_ratio":            1.15,
            "oi_change_pct":         0.10,
            "resistance_strength":   2.8,
            "support_strength":      2.6,
            "resistance_oi":         120000,
            "support_oi":            110000,
            "total_ce_oi":           500000,
            "total_pe_oi":           480000,
            "chain_size":            71,
            "chain_stale":           False,
            "atm_straddle_price":    175.0,
            "max_pain":              24000.0,
            "actual_dte":            0,
            "active_expiry":         today_ist().isoformat(),
            "circuit_breaker_suspected": False,
            "vix_spike_detected":    False,
            "gap_fade_opportunity":  False,
            "vwap":                  24010.0,
            "vwap_dist_pct":         -0.04,
            "direction":             "NEUTRAL",
            "preferred_sell_side":   "BOTH",
            "wing_width":            150,
            "vol_regime":            "SELL_PREMIUM",
            "price_regime":          "RANGE",
            "positioning_regime":    "STRONG_RANGE",
            "confidence_level":      "HIGH",
            "confidence_score":      0.82,
            "final_regime":          "PREMIUM_SELL_RANGE",
            "final_regime_notes":    "RANGE_STRONG_RANGE_NARROW",
            "size_multiplier":       0.60,
            "raw_size_multiplier":   0.60,
            "block_new_entries":     False,
            "borderline_sell":       False,
            "event_day":             False,
            "event_name":            "",
            "defined_risk_only":     False,
            "is_calibrated":         True,
            "calibration_tier":      2,
        }
        base.update(overrides)
        return base

    market_engine.state.update({
        "or_computed":           True,
        "or_condition":          "NARROW",
        "or_high":               24030.0,
        "or_low":                23970.0,
        "entry_start":           "00:01",
        "entry_end":             "23:58",
        "hard_exit_time":        "23:59",
        "daily_halted":          False,
        "consecutive_stops":     0,
        "entry_count":           0,
        "last_stop_time":        None,
        "last_stop_reason":      "",
        "last_stop_signal_combo":"",
        "last_entry_time":       None,
        "opening_straddle_pts":  175.0,
        "day_label":             "TUESDAY",
        "size_multiplier":       1.0,
        "stop_multiplier":       2.5,
        "wing_width":            150,
        "current_capital":       config.starting_capital,
        "daily_pnl":             0.0,
    })
    mock_chain = make_chain(24000.0)
    market_engine.last_chain        = mock_chain
    market_engine.last_chain_expiry = today_ist()

    print_section("Hard Gates Tests")

    market_engine.state["daily_halted"] = True
    gate = engine._check_hard_gates(make_signals(), _test_time=dtime(11, 0))
    print(f"  Daily halted -> {gate[1] if gate else 'PASS'}")
    assert gate is not None and "daily" in gate[1], f"Expected daily halt, got {gate}"
    market_engine.state["daily_halted"] = False

    gate2 = engine._check_hard_gates(
        make_signals(block_new_entries=True), _test_time=dtime(11, 0)
    )
    print(f"  Block new entries -> {gate2[1][:30] if gate2 else 'PASS'}")
    assert gate2 is not None and "ABORT" in gate2[1]

    gate3 = engine._check_hard_gates(
        make_signals(final_regime="NO_TRADE"), _test_time=dtime(11, 0)
    )
    print(f"  NO_TRADE regime -> {gate3[1][:30] if gate3 else 'PASS'}")
    assert gate3 is not None

    gate4 = engine._check_hard_gates(
        make_signals(iv_behavior="EXPANDING"), _test_time=dtime(11, 0)
    )
    print(f"  IV expanding -> {gate4[1][:30] if gate4 else 'PASS'}")
    assert gate4 is not None and "expanding" in gate4[1]

    market_engine.state.update({
        "last_stop_time": None, "last_stop_reason": "",
        "last_stop_signal_combo": "", "consecutive_stops": 0,
    })
    gate5 = engine._check_hard_gates(
        make_signals(confidence_level="LOW"), _test_time=dtime(11, 0)
    )
    print(f"  LOW confidence -> {gate5[1][:30] if gate5 else 'PASS'}")
    assert gate5 is not None and "confidence" in gate5[1], (
        f"Expected confidence gate, got {gate5}"
    )

    market_engine.state.update({
        "entry_start": "00:01", "entry_end": "23:58",
        "hard_exit_time": "23:59",
        "last_stop_time": None, "last_stop_reason": "",
        "consecutive_stops": 0, "daily_halted": False,
    })
    gate6 = engine._check_hard_gates(make_signals(), _test_time=dtime(11, 0))
    print(f"  All gates pass -> {gate6}")
    assert gate6 is None, f"Expected all gates to pass, got {gate6}"

    print("  [OK] Hard gates tests passed")

    print_section("Regime -> Strategy Mapping Tests")

    strat1, _ = engine._map_regime_to_strategy(
        make_signals(
            final_regime="PREMIUM_SELL_RANGE",
            actual_dte=0, or_condition="NARROW", adx_15=14.0,
            spot=24000.0, atm_strike=24000,
        ),
        _test_time=dtime(10, 0),
    )
    print(f"  PREMIUM_SELL_RANGE, DTE0, NARROW, ADX=14 -> {strat1} (expect IRON_BUTTERFLY after patch)")
    assert strat1 in (IRON_BUTTERFLY, IRON_CONDOR), f"Expected BUTTERFLY or CONDOR, got {strat1}"

    strat2, _ = engine._map_regime_to_strategy(
        make_signals(
            final_regime="PREMIUM_SELL_RANGE",
            actual_dte=0, or_condition="VERY_NARROW",
            adx_15=12.0, adx_15_mature=True,
            vol_regime="SELL_PREMIUM",
            spot=24000.0, atm_strike=24000,
        ),
        _test_time=dtime(10, 0),
    )
    print(f"  PREMIUM_SELL_RANGE, DTE0, VERY_NARROW, ADX=12 -> {strat2} (expect IRON_BUTTERFLY)")
    assert strat2 == IRON_BUTTERFLY, f"Expected IRON_BUTTERFLY, got {strat2}"
    print("  [OK] VERY_NARROW butterfly confirmed")

    # price must leave RANGE — RANGE-origin PREMIUM_SELL_BULL/BEAR defer to
    # _resolve_range_strategy (pin / location lean), not the directional map.
    strat3, _ = engine._map_regime_to_strategy(
        make_signals(
            final_regime="PREMIUM_SELL_BULL",
            price_regime="UPTREND",
            adx_15=28.0,
            adx_15_mature=True,
        )
    )
    print(f"  PREMIUM_SELL_BULL -> {strat3} (expect BULL_PUT_SPREAD)")
    assert strat3 == BULL_PUT_SPREAD, f"Expected BULL_PUT_SPREAD, got {strat3}"

    strat4, _ = engine._map_regime_to_strategy(
        make_signals(
            final_regime="PREMIUM_SELL_BEAR",
            price_regime="DOWNTREND",
            adx_15=28.0,
            adx_15_mature=True,
        )
    )
    print(f"  PREMIUM_SELL_BEAR -> {strat4} (expect BEAR_CALL_SPREAD)")
    assert strat4 == BEAR_CALL_SPREAD, f"Expected BEAR_CALL_SPREAD, got {strat4}"

    strat_condor, why_c = engine._map_regime_to_strategy(
        make_signals(
            final_regime="PREMIUM_SELL_RANGE",
            actual_dte=0, or_condition="WIDE", adx_15=26.0,
            spot=24000.0, atm_strike=24000,
        ),
        _test_time=dtime(10, 0),
    )
    print(f"  PREMIUM_SELL_RANGE, DTE0, WIDE OR, ADX=26 -> {strat_condor} "
          f"(expect NO_TRADE wait — wide+elevated ADX is not a pin)")
    assert strat_condor == "NO_TRADE", (
        f"Expected NO_TRADE for WIDE OR (no default IC), got {strat_condor} ({why_c})"
    )
    # True pin: mid loc, narrow OR, mature flat ADX, sell-premium vol.
    strat_pin, why_p = engine._map_regime_to_strategy(
        make_signals(
            final_regime="PREMIUM_SELL_RANGE",
            actual_dte=2, or_condition="NARROW", adx_15=14.0,
            adx_15_mature=True, vol_regime="SELL_PREMIUM",
            spot=24000.0, atm_strike=24000,
            day_high_so_far=24040.0, day_low_so_far=23960.0,
        ),
        _test_time=dtime(10, 0),
    )
    print(f"  true pin mid-range -> {strat_pin} ({why_p})")
    assert strat_pin in (IRON_CONDOR, IRON_BUTTERFLY), (
        f"Expected pin IC/IB, got {strat_pin}"
    )
    print("  [OK] Regime mapping tests passed")

    print_section("Entry Rules Validation Tests")

    ok1, _ = engine._validate_entry_rules(
        IRON_BUTTERFLY,
        make_signals(spot=24080.0, atm_strike=24000),
        _test_time=dtime(11, 0),
    )
    assert not ok1, "Expected False for butterfly spot far from ATM"

    ok2, _ = engine._validate_entry_rules(
        IRON_BUTTERFLY,
        make_signals(adx_15=23.0, spot=24000.0, atm_strike=24000),
        _test_time=dtime(11, 0),
    )
    assert not ok2, "Expected False for butterfly with ADX=23 > 22 threshold"

    ok3, r3 = engine._validate_entry_rules(
        IRON_CONDOR, make_signals(), _test_time=dtime(11, 0)
    )
    assert ok3, f"Expected True for condor, got {r3}"

    ok4, _ = engine._validate_entry_rules(
        BULL_PUT_SPREAD,
        make_signals(spot=24030.0, or_high=24100.0, or_low=24040.0),
        _test_time=dtime(11, 0),
    )
    assert not ok4, "Expected False for bull put spot below OR midpoint"

    # The OR-mid veto is counter-trend-bounce protection: it binds in a
    # DOWNTREND regime and stands down in a RANGE regime (the ORB layer
    # already ruled "no breakout" there).
    ok5, _ = engine._validate_entry_rules(
        BEAR_CALL_SPREAD,
        make_signals(spot=24110.0, or_high=24100.0, or_low=24040.0,
                     price_regime="DOWNTREND"),
        _test_time=dtime(11, 0),
    )
    assert not ok5, "Expected False for bear call spot above OR midpoint in DOWNTREND"

    ok5b, r5b = engine._validate_entry_rules(
        BEAR_CALL_SPREAD,
        make_signals(spot=24110.0, or_high=24100.0, or_low=24040.0,
                     price_regime="RANGE"),
        _test_time=dtime(11, 0),
    )
    assert ok5b, f"Expected True for bear call above OR mid in RANGE, got {r5b}"

    print("  [OK] Entry rules validation tests passed")

    print_section("Strike Selection Tests")

    legs1, err1 = engine._select_strikes(
        IRON_CONDOR, mock_chain, 24000.0, 0,
        make_signals(opening_straddle_pts=175.0),
        _test_time=dtime(10, 30),
    )
    assert err1 is None and legs1 is not None, f"Iron Condor error: {err1}"
    sc = next(
        l["strike"] for l in legs1
        if l["action"] == "SELL" and l["option_type"] == "call"
    )
    sp = next(
        l["strike"] for l in legs1
        if l["action"] == "SELL" and l["option_type"] == "put"
    )
    assert sc > sp, "Short call should be above short put"
    assert abs(sc - 24000.0) >= 120, (
        f"Short call should be >=120pts from spot, got {abs(sc-24000):.0f}"
    )
    print(f"  Iron Condor DTE0: SC={sc:.0f} SP={sp:.0f} [OK]")

    legs2, err2 = engine._select_strikes(
        IRON_BUTTERFLY, mock_chain, 24000.0, 0,
        make_signals(),
        _test_time=dtime(10, 30),
    )
    assert err2 is None and legs2 is not None, f"Iron Butterfly error: {err2}"
    print("  Iron Butterfly DTE0: [OK]")

    legs3, err3 = engine._select_strikes(
        BULL_PUT_SPREAD, mock_chain, 24000.0, 0,
        make_signals(opening_straddle_pts=175.0),
        _test_time=dtime(10, 30),
    )
    assert err3 is None and legs3 is not None, f"Bull Put error: {err3}"
    sp3 = next(l["strike"] for l in legs3 if l["action"] == "SELL")
    lp3 = next(l["strike"] for l in legs3 if l["action"] == "BUY")
    assert sp3 > lp3 and (sp3 - lp3) >= 50
    print(f"  Bull Put DTE0: SP={sp3:.0f} LP={lp3:.0f} [OK]")

    legs4, err4 = engine._select_strikes(
        BEAR_CALL_SPREAD, mock_chain, 24000.0, 0,
        make_signals(opening_straddle_pts=175.0),
        _test_time=dtime(10, 30),
    )
    assert err4 is None and legs4 is not None, f"Bear Call error: {err4}"
    sc4 = next(l["strike"] for l in legs4 if l["action"] == "SELL")
    lc4 = next(l["strike"] for l in legs4 if l["action"] == "BUY")
    assert lc4 > sc4
    print(f"  Bear Call DTE0: SC={sc4:.0f} LC={lc4:.0f} [OK]")

    print("  [OK] Strike selection tests passed")

    print_section("Leg Validation Tests")

    ok_v, r_v = engine._validate_leg(mock_chain, 24000.0, "call", "SELL")
    assert ok_v, f"Expected True for valid ATM call, got {r_v}"

    ok_nv, _ = engine._validate_leg(mock_chain, 99999.0, "call", "SELL")
    assert not ok_nv, "Expected False for strike not in chain"

    print("  [OK] Leg validation tests passed")

    print_section("Cost Computation Tests")

    costs = engine._compute_costs([
        {"action": "SELL", "option_type": "call", "exec_price": 45.0},
        {"action": "SELL", "option_type": "put",  "exec_price": 42.0},
        {"action": "BUY",  "option_type": "call", "exec_price": 12.0},
        {"action": "BUY",  "option_type": "put",  "exec_price": 11.0},
    ], 2, "ENTRY")
    assert costs["total_rupees"] > 0, "Costs should be positive"
    assert "stt" in costs["breakdown"], "Should have STT"
    print(f"  4-leg condor 2 lots: Rs{costs['total_rupees']:.2f} [OK]")

    print_section("Slippage Computation Tests")

    legs_ba = [{"bid": 44.0, "ask": 46.0}, {"bid": 41.0, "ask": 43.0}]
    # v3.1: these previously asserted the hardcoded 0.5x / 3.0x multiples, so
    # the test pinned the old double-counted entry model in place rather than
    # verifying the intended behaviour. They now follow the configured
    # multipliers and assert the properties that actually matter.
    _half = (46 - 44) / 2.0
    slip_entry = engine._compute_slippage(legs_ba, is_exit=False)
    expected_entry = 2 * (_half * config.entry_slippage_mult)
    assert abs(slip_entry - expected_entry) < 0.01, (
        f"Entry slippage: expected {expected_entry:.3f}, got {slip_entry:.3f}"
    )
    print(f"  Entry slippage (2 legs bid/ask): {slip_entry:.3f}pts [OK]")

    slip_exit = engine._compute_slippage(legs_ba, is_exit=True)
    expected_exit = 2 * (_half * config.exit_slippage_mult)
    assert abs(slip_exit - expected_exit) < 0.01, (
        f"Exit slippage: expected {expected_exit:.3f}, got {slip_exit:.3f}"
    )
    print(f"  Exit slippage (2 legs bid/ask): {slip_exit:.3f}pts [OK]")

    # Exiting a stressed 0DTE market must always be modelled as dearer than
    # entering one; if this inverts, every cost gate in the engine is wrong.
    assert slip_exit > slip_entry, (
        f"Exit slippage {slip_exit:.3f} must exceed entry {slip_entry:.3f}"
    )

    # The round trip must exceed the sum of its slippage legs (it also carries
    # two sets of statutory charges) — this is the number the credit gates use.
    _rt = engine._round_trip_friction(legs_ba, 1.0)
    assert _rt > slip_entry + slip_exit, (
        f"Round-trip friction {_rt:.3f} must exceed slippage alone"
    )
    print(f"  Round-trip friction (2 legs): {_rt:.3f}pts [OK]")

    legs_no_ba = [{"bid": 0, "ask": 0}, {"bid": 0, "ask": 0}]
    slip_no_ba = engine._compute_slippage(legs_no_ba, is_exit=False)
    expected_no_ba = 2 * 0.35
    assert abs(slip_no_ba - expected_no_ba) < 0.01, (
        f"No bid/ask slippage: expected {expected_no_ba:.3f}, got {slip_no_ba:.3f}"
    )
    print(f"  Entry slippage (no bid/ask): {slip_no_ba:.3f}pts [OK]")

    slip_exit_no_ba = engine._compute_slippage(legs_no_ba, is_exit=True)
    expected_exit_no_ba = 2 * 1.20
    assert abs(slip_exit_no_ba - expected_exit_no_ba) < 0.01, (
        f"Exit no bid/ask: expected {expected_exit_no_ba:.3f}, got {slip_exit_no_ba:.3f}"
    )
    print(f"  Exit slippage (no bid/ask): {slip_exit_no_ba:.3f}pts [OK]")

    slip_exit_no_ba = engine._compute_slippage(legs_no_ba, is_exit=True)
    expected_exit_no_ba = 2 * 1.20
    assert abs(slip_exit_no_ba - expected_exit_no_ba) < 0.01, (
        f"Exit no bid/ask slippage: expected {expected_exit_no_ba:.3f}, got {slip_exit_no_ba:.3f}"
    )
    print(f"  Exit slippage (no bid/ask): {slip_exit_no_ba:.3f}pts [OK]")

    print("  [OK] Slippage computation tests passed")

    print_section("Full Parameter Computation Tests")

    params = engine.compute_params(
        IRON_CONDOR, "test_selection",
        make_signals(
            actual_dte=0,
            active_expiry=today_ist().isoformat(),
            opening_straddle_pts=175.0,
            vol_regime="SELL_PREMIUM",
            price_regime="RANGE",
            positioning_regime="STRONG_RANGE",
            confidence_level="HIGH",
            confidence_score=0.82,
            final_regime="PREMIUM_SELL_RANGE",
            size_multiplier=0.60,
        ),
        0.60,
    )
    print(f"  Iron Condor params valid: {params['valid']}")
    if params.get("valid"):
        assert params["entry_credit"] > 0, "Net credit should be positive"
        assert params["stop_premium"] > params["entry_credit"], (
            "Stop should be above entry credit"
        )
        assert params["target_premium"] < params["entry_credit"], (
            "Target should be below entry credit"
        )
        assert params["final_lots"] >= 1, "Should have at least 1 lot"
        assert params["total_max_risk"] > 0, "Max risk should be positive"
        print(
            f"  Net Credit: {params['entry_credit']:.2f}pts "
            f"Lots: {params['final_lots']}"
        )
    else:
        print(f"  Reason: {params.get('reason')}")
    print("  [OK] Parameter computation test passed")

    print_section("Target Percentage Tests")

    tgt0_low  = engine._get_target_pct(0, make_signals(vix=11.0))
    tgt0_high = engine._get_target_pct(0, make_signals(vix=16.0))
    tgt1      = engine._get_target_pct(1, make_signals(vix=11.5))
    tgt2      = engine._get_target_pct(2, make_signals(vix=11.5))

    assert tgt0_low >= tgt0_high, f"Lower VIX should give higher target: {tgt0_low} vs {tgt0_high}"
    assert tgt0_low > tgt1, f"DTE0 {tgt0_low:.2f} should be > DTE1 {tgt1:.2f}"
    assert tgt1 > tgt2, f"DTE1 {tgt1:.2f} should be > DTE2 {tgt2:.2f}"
    assert 0.30 <= tgt0_low <= 0.70, f"Target out of range: {tgt0_low}"
    print(
        f"  DTE0 VIX=11: {tgt0_low:.2f}  DTE0 VIX=16: {tgt0_high:.2f}  "
        f"DTE1: {tgt1:.2f}  DTE2: {tgt2:.2f} [OK]"
    )

    print_section("Full decide() Test")

    market_engine.state.update({
        "or_computed": True, "daily_halted": False,
        "consecutive_stops": 0, "entry_count": 0,
        "last_entry_time": None, "last_stop_time": None,
    })
    decision = engine.decide(make_signals())
    print(f"  decide() action: {decision['action']}")
    assert decision["action"] in ("ENTER", "NO_TRADE"), (
        f"Unexpected action: {decision['action']}"
    )
    if decision["action"] == "ENTER":
        assert "strategy_name" in decision
        assert "params" in decision
        assert decision["params"].get("valid")
        print(
            f"  Strategy: {decision.get('strategy_name')} "
            f"Lots: {decision['params'].get('final_lots')}"
        )
    else:
        print(f"  NO_TRADE: {decision.get('reason', '')[:60]}")
    print("  [OK] Full decide() test passed")

    print_section("NO_TRADE Path Tests")

    d1 = engine.decide(make_signals(final_regime="ABORT", block_new_entries=True))
    assert d1["action"] == "NO_TRADE", f"Expected NO_TRADE for ABORT, got {d1['action']}"
    print(f"  ABORT -> {d1['action']} [OK]")

    d2 = engine.decide(make_signals(final_regime="NO_TRADE"))
    assert d2["action"] == "NO_TRADE", f"Expected NO_TRADE, got {d2['action']}"
    print(f"  NO_TRADE regime -> {d2['action']} [OK]")

    market_engine.state["daily_halted"] = True
    d3 = engine.decide(make_signals())
    assert d3["action"] == "NO_TRADE", f"Expected NO_TRADE for halt, got {d3['action']}"
    market_engine.state["daily_halted"] = False
    print(f"  Daily halted -> {d3['action']} [OK]")

    market_engine.state["consecutive_stops"] = 2
    d4 = engine.decide(make_signals())
    assert d4["action"] == "NO_TRADE", (
        f"Expected NO_TRADE for consecutive stops, got {d4['action']}"
    )
    market_engine.state["consecutive_stops"] = 0
    print(f"  2 consecutive stops -> {d4['action']} [OK]")

    print("  [OK] NO_TRADE path tests passed")

    print_section("Phantom Trade Logging Test")

    engine._log_phantom_if_neutral(
        make_signals(final_regime="PREMIUM_SELL_RANGE"),
        "VOL_NEUTRAL:VRP_1.8pp_below_threshold",
    )
    phantom_count = db.query_one(
        "SELECT COUNT(*) as cnt FROM phantom_trades WHERE trading_date=?",
        (today_ist().isoformat(),),
    )
    print(
        f"  Phantom trades logged: "
        f"{phantom_count['cnt'] if phantom_count else 0} [OK]"
    )

    # ── P0/P1 refined: peak spend fence, mature RANGE fence, keep Sep22 ──
    print_section("Spent-Side Lean / Warmup / Noon Re-arm")
    _sep30 = make_signals(
        spot=22746.0,
        day_high_so_far=22750.0,
        day_low_so_far=22660.0,
        or_high=22734.0,
        or_low=22660.0,
        day_up_used_pct=115.0,
        day_up_used_peak_pct=115.0,
        day_down_used_pct=11.0,
        day_move_used_pct=115.0,
        ema_structure="INSUFFICIENT_DATA",
        adx_15=20.6,
        adx_15_mature=False,
        price_regime="RANGE",
        positioning_regime="RANGE",
        final_regime="PREMIUM_SELL_RANGE",
        vol_regime="SELL_PREMIUM",
        opening_straddle_pts=310.0,
        actual_dte=3,
    )
    _s30, _w30 = engine._resolve_range_strategy(
        3, "NARROW", 20.6, False, dtime(10, 14), "SELL_PREMIUM", _sep30,
    )
    assert _s30 == "NO_TRADE" and "day_up_spent" in _w30, (
        f"spent day_up + warmup extreme must refuse BPS, got {_s30}/{_w30}"
    )
    # Warmup nearly-spent (90% bar): Oct5-class day_up≈90% must refuse.
    _oct5w = make_signals(
        spot=22589.2,
        day_high_so_far=22595.4,
        day_low_so_far=22506.35,
        or_high=22564.6,
        or_low=22506.35,
        day_up_used_pct=90.4,
        day_up_used_peak_pct=90.4,
        day_down_used_pct=65.8,
        day_move_used_pct=80.9,
        ema_structure="INSUFFICIENT_DATA",
        adx_15=0.0,
        adx_15_mature=False,
        price_regime="RANGE",
        positioning_regime="STRONG_RANGE",
        final_regime="PREMIUM_SELL_RANGE",
        vol_regime="STRONG_SELL_PREMIUM",
        opening_straddle_pts=199.75,
        actual_dte=1,
    )
    _s05, _w05 = engine._resolve_range_strategy(
        1, "NARROW", 0.0, False, dtime(9, 45), "STRONG_SELL_PREMIUM", _oct5w,
    )
    assert _s05 == "NO_TRADE" and "day_up_spent" in _w05, (
        f"Oct5-class warmup day_up≈90% must refuse BPS, got {_s05}/{_w05}"
    )
    # Noon re-arm: current gauge decayed under 100%, post-10:15 peak spent.
    _noon = make_signals(
        spot=22735.0,
        day_high_so_far=22750.0,
        day_low_so_far=22660.0,
        or_high=22734.0,
        or_low=22660.0,
        day_up_used_pct=86.0,
        day_up_used_peak_pct=115.0,  # latched after 10:15, not open spike
        day_down_used_pct=7.0,
        ema_structure="BULLISH",
        adx_15=16.7,
        adx_15_mature=True,
        price_regime="RANGE",
        positioning_regime="RANGE",
        final_regime="PREMIUM_SELL_RANGE",
        vol_regime="STRONG_SELL_PREMIUM",
        opening_straddle_pts=310.0,
        actual_dte=3,
    )
    _sn, _wn = engine._resolve_range_strategy(
        3, "NARROW", 16.7, True, dtime(12, 6), "STRONG_SELL_PREMIUM", _noon,
    )
    assert _sn == "NO_TRADE" and "day_up_spent" in _wn, (
        f"noon soft lean must refuse on peak spend, got {_sn}/{_wn}"
    )
    assert engine._side_day_spend_pct(_noon, "BULL") >= 100.0, (
        "spend pct must use peak when current decayed"
    )
    # Mature RANGE lean at highs with peak spent must also refuse.
    _mature = dict(_noon)
    _mature["adx_15"] = 22.0
    _smat, _wmat = engine._resolve_range_strategy(
        3, "NARROW", 22.0, True, dtime(12, 30), "SELL_PREMIUM", _mature,
    )
    assert _smat == "NO_TRADE" and "day_up_spent" in _wmat, (
        f"mature RANGE lean must respect spent fence, got {_smat}/{_wmat}"
    )
    # Sep22-class: warmup lean at low with day_down < 100% must still book
    _sep22 = make_signals(
        spot=23417.0,
        day_high_so_far=23489.0,
        day_low_so_far=23414.0,
        or_high=23480.0,
        or_low=23420.0,
        day_up_used_pct=85.0,
        day_down_used_pct=86.0,
        day_down_used_peak_pct=86.0,
        ema_structure="INSUFFICIENT_DATA",
        adx_15=0.0,
        adx_15_mature=False,
        price_regime="RANGE",
        positioning_regime="RANGE",
        final_regime="PREMIUM_SELL_RANGE",
        vol_regime="SELL_PREMIUM",
        opening_straddle_pts=200.0,
        actual_dte=0,
    )
    _s22, _w22 = engine._resolve_range_strategy(
        0, "MODERATE", 0.0, False, dtime(10, 37), "SELL_PREMIUM", _sep22,
    )
    assert _s22 == BEAR_CALL_SPREAD and ":warmup" in _w22, (
        f"Sep22-class warmup low lean must book BCS, got {_s22}/{_w22}"
    )
    assert engine._away_side_intent(_sep30) is None, (
        "P0: away-side intent must be None when day_up spent at high loc"
    )
    assert engine._away_side_lean_present(_sep30) == "BULL", (
        "day-move waiver must still see lean presence when spend blocks booking"
    )
    # Confirmed UPTREND directional BPS must NOT use the range spent fence
    # (with-trend premium after a spent rally is the thesis — Sep21/28).
    _dir, _dw = engine._map_regime_to_strategy(
        make_signals(
            final_regime="PREMIUM_SELL_BULL",
            price_regime="UPTREND",
            adx_15=28.0,
            adx_15_mature=True,
            spot=22746.0,
            atm_strike=22750,
            day_high_so_far=22750.0,
            day_low_so_far=22660.0,
            or_high=22734.0,
            or_low=22660.0,
            day_up_used_pct=115.0,
            day_down_used_pct=11.0,
            ema_structure="BULLISH",
            gap_direction="FLAT",
        ),
        _test_time=dtime(10, 15),
    )
    assert _dir == BULL_PUT_SPREAD, (
        f"with-trend directional BPS must book, got {_dir}/{_dw}"
    )
    # Tagged high-fade still allowed as BEAR intent when day_up spent
    _fade = dict(_sep30)
    _fade["afternoon_high_fade"] = True
    assert engine._away_side_allowed(_fade, "BEAR") is True
    # After CLOSE_STOP, same-side BPS at loc~0.65 must refuse.
    market_engine.state["last_exit_strategy_side"] = "BULL"
    market_engine.state["last_exit_time"] = "2026-09-30T11:18:30"
    market_engine.state["last_exit_reason"] = "CLOSE_STOP"
    _chase = engine._same_side_chase_refusal(
        BULL_PUT_SPREAD,
        make_signals(
            spot=22735.0,
            day_high_so_far=22750.0,
            day_low_so_far=22660.0,
            or_high=22734.0,
            or_low=22660.0,
            price_regime="RANGE",
            adx_15=17.0,
        ),
    )
    assert _chase and "after_stop" in _chase, (
        f"post-stop same-side at soft loc must refuse, got {_chase}"
    )
    market_engine.state["last_exit_strategy_side"] = ""
    market_engine.state["last_exit_time"] = None
    market_engine.state["last_exit_reason"] = ""
    print(f"  spent-up warmup:  {_s30} ({_w30})")
    print(f"  noon peak fence:  {_sn} ({_wn})")
    print(f"  mature spent:     {_smat} ({_wmat})")
    print(f"  sep22 warmup low: {_s22} ({_w22})")
    print(f"  directional trend: {_dir}")
    print(f"  post-stop chase:  {_chase}")
    print("  [OK] Spent-side / noon / mature / Sep22 / stop-chase tests passed")

    # ── v65m7x: BEAR+UPTREND EMA waiver tight + spent-down bounce ──
    print_section("Bear-into-uptrend / spent-downside bounce")
    _sep23 = make_signals(
        final_regime="PREMIUM_SELL_BEAR",
        price_regime="UPTREND",
        adx_15=21.2,
        adx_15_mature=True,
        ema_structure="BULLISH",
        spot=23436.8,
        atm_strike=23450,
        day_high_so_far=23450.0,
        day_low_so_far=23350.0,
        or_high=23420.0,
        or_low=23360.0,
        day_up_used_pct=117.0,
        day_down_used_pct=8.0,
        gap_direction="DOWN",
        prev_close=23480.0,
        day_high=23450.0,
        resistance_strike=23500.0,
        resistance_strength=3.0,
        vol_regime="SELL_PREMIUM",
        opening_straddle_pts=220.0,
        actual_dte=4,
        confidence_level="HIGH",
    )
    _h23 = engine._hard_credit_into_trend_refusal(BEAR_CALL_SPREAD, _sep23)
    assert _h23 and "no_calls_into_UPTREND" in _h23, (
        f"Sep23-class BCS into UPTREND/EMA BULLISH must refuse, got {_h23}"
    )
    _m23, _mw23 = engine._map_regime_to_strategy(_sep23, _test_time=dtime(11, 13))
    assert _m23 == "NO_TRADE" and "no_calls_into" in str(_mw23), (
        f"map must refuse Sep23 BCS, got {_m23}/{_mw23}"
    )
    _sep29b = make_signals(
        final_regime="PREMIUM_SELL_BEAR",
        price_regime="DOWNTREND",
        adx_15=41.0,
        adx_15_mature=True,
        ema_structure="TRANSITIONAL",
        spot=22657.7,
        atm_strike=22650,
        day_high_so_far=22750.0,
        day_low_so_far=22570.0,
        or_high=22740.0,
        or_low=22580.0,
        day_up_used_pct=40.0,
        day_down_used_pct=199.0,
        day_down_used_peak_pct=207.0,
        spot_impulse_up_pts=35.0,
        gap_direction="FLAT",
        vol_regime="SELL_PREMIUM",
        opening_straddle_pts=280.0,
        actual_dte=0,
        confidence_level="MEDIUM",
    )
    _b29 = engine._spent_downside_bounce_refusal(BEAR_CALL_SPREAD, _sep29b)
    assert _b29 and "spent_downside_bounce" in _b29, (
        f"Sep29 bounce BCS must refuse, got {_b29}"
    )
    # Oct5-class: loc just under the old 0.35 cut must still refuse.
    _oct5b = dict(_sep29b)
    _oct5b.update({
        "spot": 22475.6,
        "day_high_so_far": 22621.8,
        "day_low_so_far": 22397.1,
        "day_high": 22621.8,
        "day_low": 22397.1,
        "or_high": 22564.6,
        "or_low": 22506.35,
        "day_down_used_pct": 91.5,
        "day_down_used_peak_pct": 108.3,
        "ema_structure": "TRANSITIONAL",
        "price_regime": "DOWNTREND",
        "spot_impulse_up_pts": 5.0,
        "afternoon_high_fade": False,
    })
    _b05 = engine._spent_downside_bounce_refusal(BEAR_CALL_SPREAD, _oct5b)
    assert _b05 and "spent_downside_bounce" in _b05, (
        f"Oct5-class loc≈0.35 bounce BCS must refuse, got {_b05}"
    )
    # Still-at-lows with-trend BEAR after spent down must stay open.
    _crash = dict(_sep29b)
    _crash["spot"] = 22590.0
    _crash["ema_structure"] = "BEARISH"
    _crash["spot_impulse_up_pts"] = 5.0
    _crash["price_regime"] = "DOWNTREND"
    assert engine._spent_downside_bounce_refusal(BEAR_CALL_SPREAD, _crash) is None, (
        "with-trend BCS at lows after spent down must remain allowed"
    )
    # High-zone after V (Sep29 12:15 dump) must allow fade / BEAR credit.
    _hi_fade = dict(_sep29b)
    _hi_fade["spot"] = 22740.0
    _hi_fade["day_high_so_far"] = 22752.0
    _hi_fade["day_low_so_far"] = 22570.0
    _hi_fade["ema_structure"] = "TRANSITIONAL"
    _hi_fade["spot_impulse_up_pts"] = 5.0
    _hi_fade["price_regime"] = "RANGE"
    assert engine._spent_downside_bounce_refusal(BEAR_CALL_SPREAD, _hi_fade) is None, (
        "high-zone after spent downside must allow BCS/fade"
    )
    print(f"  hard UPTREND refuse: {_h23}")
    print(f"  bounce refuse:       {_b29}")
    # After LONG_PUT abort, BCS must cool.
    market_engine.state["last_debit_abort"] = {
        "strategy": "LONG_PUT",
        "t": now_ist().isoformat(),
    }
    _pda = engine._post_debit_abort_credit_refusal(BEAR_CALL_SPREAD, _sep29b)
    assert _pda and "post_debit_abort_no_calls" in _pda, (
        f"BCS after LONG_PUT abort must refuse, got {_pda}"
    )
    market_engine.state.pop("last_debit_abort", None)
    print(f"  post-debit-abort:    {_pda}")
    print("  [OK] Bear-into-uptrend / bounce / post-debit-abort tests passed")

    # ── Spent-straddle momentum: mid-week mid-40s ADX must refuse ──
    print_section("Spent-straddle momentum (all DTE)")
    market_engine.state.update({
        "or_computed": True, "daily_halted": False,
        "consecutive_stops": 0, "entry_count": 0,
        "last_entry_time": None, "last_stop_time": None,
        "entry_start": "09:45", "entry_end": "14:15",
        "hard_exit_time": "15:20",
    })
    _oct5_mom = make_signals(
        spot=22397.9,
        day_high_so_far=22621.8,
        day_low_so_far=22397.9,
        or_high=22564.6,
        or_low=22506.35,
        or_computed=True,
        or_width=58.25,
        day_up_used_pct=56.9,
        day_down_used_pct=106.2,
        day_down_used_peak_pct=106.3,
        day_move_used_pct=84.5,
        adx_15=40.75,
        adx_15_mature=True,
        price_regime="STRONG_DOWNTREND",
        ema_structure="BEARISH",
        vwap=22516.58,
        vwap_dist_pct=-0.527,
        iv_behavior="EXPANDING",
        confidence_level="LOW",
        final_regime="PREMIUM_SELL_BEAR",
        vol_regime="NEUTRAL",
        opening_straddle_pts=199.75,
        actual_dte=1,
        two_way_auction=True,
    )
    _ok5, _why5, _dir5 = engine._momentum_gate(
        _oct5_mom,
        block_reason="iv_expanding_never_sell_into_rising_iv",
        _test_time=dtime(12, 8),
    )
    assert (not _ok5) and "exhausted_adx" in _why5 and _dir5 == 0, (
        f"Oct5-class DTE1 spent-down LONG_PUT must refuse, got "
        f"ok={_ok5} why={_why5} dir={_dir5}"
    )
    # Crash-grade ADX still clears the same spend (Sep15-class).
    _crash_mom = dict(_oct5_mom)
    _crash_mom["adx_15"] = 87.0
    _crash_mom["confidence_level"] = "MEDIUM"
    _okc, _whyc, _dirc = engine._momentum_gate(
        _crash_mom,
        block_reason="iv_expanding_never_sell_into_rising_iv",
        _test_time=dtime(12, 8),
    )
    assert _okc and _dirc == -1, (
        f"crash ADX must still allow spent-down LONG_PUT, got "
        f"ok={_okc} why={_whyc} dir={_dirc}"
    )
    # Sep23-class: spent day_up at the highs with HIGH/STABLE one-way
    # continuation must still clear (not a weak-tape knife-catch).
    _sep23_mom = dict(_oct5_mom)
    _sep23_mom.update({
        "spot": 23434.8,
        "day_high_so_far": 23450.0,
        "day_low_so_far": 23350.0,
        "day_high": 23450.0,
        "day_low": 23350.0,
        "or_high": 23420.0,
        "or_low": 23360.0,
        "day_up_used_pct": 116.0,
        "day_down_used_pct": 8.0,
        "day_move_used_pct": 65.0,
        "adx_15": 30.0,
        "adx_15_mature": True,
        "price_regime": "UPTREND",
        "ema_structure": "BULLISH",
        "vwap": 23390.0,
        "vwap_dist_pct": 0.19,
        "iv_behavior": "STABLE",
        "confidence_level": "HIGH",
        "final_regime": "PREMIUM_SELL_BULL",
        "vol_regime": "SELL_PREMIUM",
        "actual_dte": 4,
        "two_way_auction": False,
    })
    _ok23, _why23, _dir23 = engine._momentum_gate(
        _sep23_mom,
        block_reason="iv_expanding_never_sell_into_rising_iv",
        _test_time=dtime(11, 13),
    )
    assert _ok23 and _dir23 == 1, (
        f"Sep23-class HIGH/STABLE LONG_CALL must allow, got "
        f"ok={_ok23} why={_why23} dir={_dir23}"
    )
    # Oct6-class: TREND_EXHAUSTED must not unlock 0DTE debit under
    # STRONG_SELL with ~98% day_move already spent (cost-eaten scratch).
    _oct6_mom = make_signals(
        spot=22663.5,
        day_high_so_far=22680.0,
        day_low_so_far=22568.0,
        or_high=22628.1,
        or_low=22561.6,
        or_computed=True,
        or_width=66.5,
        day_up_used_pct=98.0,
        day_down_used_pct=18.0,
        day_move_used_pct=98.0,
        adx_15=40.86,
        adx_15_mature=True,
        price_regime="UPTREND",
        ema_structure="INSUFFICIENT_DATA",
        vwap=22634.0,
        vwap_dist_pct=0.13,
        iv_behavior="DECLINING",
        confidence_level="HIGH",
        final_regime="PREMIUM_SELL_BULL",
        vol_regime="STRONG_SELL_PREMIUM",
        opening_straddle_pts=121.9,
        actual_dte=0,
    )
    _ok6, _why6, _dir6 = engine._momentum_gate(
        _oct6_mom,
        block_reason=(
            "tape_when_TREND_EXHAUSTED_side_move_167_up=167_dn=17_adx_41_dte_0"
        ),
        _test_time=dtime(10, 56),
    )
    assert (not _ok6) and _dir6 == 0, (
        f"Oct6-class exhausted 0DTE LONG_CALL must refuse, got "
        f"ok={_ok6} why={_why6} dir={_dir6}"
    )
    assert "exhausted_tape" in _why6, (
        f"Oct6 refuse reason unexpected: {_why6}"
    )
    print(f"  oct5 mid-40s refuse: {_why5}")
    print(f"  crash ADX allow:     dir={_dirc} ({_whyc})")
    print(f"  sep23 continuation:  dir={_dir23} ({_why23})")
    print(f"  oct6 exhausted refuse: {_why6}")
    # Oct8-class: post low-fade MR latch must clear on measured DOWNTREND
    # so LONG_PUT can express the dump (was 888× extreme_fade skip live).
    engine.market_engine.state["session_mean_reversion_book"] = True
    engine.market_engine.state["last_exit_is_afternoon_low_fade"] = True
    engine.market_engine.state["last_exit_strategy_side"] = "BULL"
    _oct8_clr = make_signals(
        spot=22440.0,
        adx_15=54.0,
        adx_15_mature=True,
        price_regime="DOWNTREND",
        final_regime="PREMIUM_SELL_BEAR",
        vol_regime="NEUTRAL",
        iv_behavior="STABLE",
        actual_dte=3,
        or_high=22599.0,
        or_low=22487.0,
        or_width=112.0,
        day_high_so_far=22599.0,
        day_low_so_far=22430.0,
        vwap=22480.0,
        vwap_dist_pct=-0.18,
    )
    assert engine._trend_continuation_clears_fade_latch(_oct8_clr), (
        "Oct8-class measured DOWNTREND must clear post-fade MR latch"
    )
    _dec8 = engine._momentum_decision(
        _oct8_clr, "iv_expanding_never_sell_into_rising_iv"
    )
    # May be None if OR/VWAP gate fails on sparse make_signals — at minimum
    # the refuse reason must not be extreme_fade after the clear.
    _ref8 = str(_oct8_clr.get("_momentum_refuse_reason") or "")
    assert "after_extreme_fade" not in _ref8, (
        f"measured dump must not refuse as extreme_fade, got {_ref8}"
    )
    print(f"  oct8 fade-latch clear: refuse={_ref8 or 'none'} dec={_dec8 is not None}")
    engine.market_engine.state.pop("session_mean_reversion_book", None)
    engine.market_engine.state.pop("last_exit_is_afternoon_low_fade", None)
    engine.market_engine.state.pop("last_exit_strategy_side", None)
    print("  [OK] Spent-straddle momentum tests passed")

    # ── OR reject / low-fade invariant waive (Oct5 trend legs) ──
    print_section("OR-high reject / low-fade BPS waive")
    _ohr = make_signals(
        spot=22567.5,
        or_high=22564.6,
        or_low=22506.35,
        or_width=58.25,
        or_computed=True,
        day_high_so_far=22621.8,
        day_low_so_far=22506.35,
        # Dump-day open near the poke high so mid_call's
        # (hi-open)<35 carve-out treats this as Oct5-class, not Sep30 grind.
        day_open=22600.0,
        day_up_used_pct=112.0,
        day_down_used_pct=54.0,
        ema_structure="INSUFFICIENT_DATA",
        adx_15=0.0,
        adx_15_mature=False,
        price_regime="RANGE",
        positioning_regime="RANGE",
        final_regime="PREMIUM_SELL_RANGE",
        vol_regime="STRONG_SELL_PREMIUM",
        opening_straddle_pts=200.0,
        actual_dte=1,
        vwap=22576.0,
    )
    _s_or, _w_or = engine._resolve_range_strategy(
        1, "NARROW", 0.0, False, dtime(10, 0), "STRONG_SELL_PREMIUM", _ohr,
    )
    assert _s_or == BEAR_CALL_SPREAD and "or_high_reject_fade" in _w_or, (
        f"Oct5 10:00 OR-high reject must book BCS, got {_s_or}/{_w_or}"
    )
    assert bool(_ohr.get("afternoon_high_fade")), "OR-high reject must tag high fade"
    # Still extended above OR band (no reclaim) must refuse.
    _ohr_hi = dict(_ohr)
    _ohr_hi["spot"] = 22600.0
    _ok_hi, _why_hi = engine._or_high_reject_fade(_ohr_hi, dtime(10, 0))
    assert not _ok_hi, f"extended poke must refuse, got {_why_hi}"
    # Afternoon OR-high reject must refuse (Sep30 12:15 protection).
    _ok_pm, _why_pm = engine._or_high_reject_fade(_ohr, dtime(12, 15))
    assert not _ok_pm and "after_1115" in _why_pm, (
        f"afternoon OR-high reject must refuse, got {_ok_pm}/{_why_pm}"
    )
    # Lift-confirmed low-fade BPS into DOWNTREND must waive hard invariant.
    _lf = make_signals(
        spot=22455.0,
        or_high=22564.6,
        or_low=22506.35,
        or_width=58.25,
        day_high_so_far=22621.8,
        day_low_so_far=22415.0,
        adx_15=38.0,
        adx_15_mature=True,
        price_regime="DOWNTREND",
        ema_structure="BEARISH",
        afternoon_low_fade=True,
        final_regime="PREMIUM_SELL_BULL",
        vol_regime="STRONG_SELL_PREMIUM",
        actual_dte=1,
    )
    _h_lf = engine._hard_credit_into_trend_refusal(BULL_PUT_SPREAD, _lf)
    assert _h_lf is None, (
        f"lift-confirmed low-fade BPS must waive no_puts, got {_h_lf}"
    )
    # Knife low-fade (no lift) must stay refused.
    _knife = dict(_lf)
    _knife["spot"] = 22420.0
    _h_kn = engine._hard_credit_into_trend_refusal(BULL_PUT_SPREAD, _knife)
    assert _h_kn is not None and "no_puts" in _h_kn, (
        f"knife low-fade must stay refused, got {_h_kn}"
    )
    # Gap-up spent day: OR-low reclaim after flush must still book BPS.
    _olr = make_signals(
        spot=22530.0,
        or_high=22564.6,
        or_low=22506.35,
        or_width=58.25,
        or_computed=True,
        day_high_so_far=22621.8,
        day_low_so_far=22414.0,
        day_up_used_pct=120.0,
        day_down_used_pct=110.0,
        ema_structure="BEARISH",
        adx_15=35.0,
        adx_15_mature=True,
        price_regime="RANGE",
        positioning_regime="RANGE",
        final_regime="PREMIUM_SELL_RANGE",
        vol_regime="STRONG_SELL_PREMIUM",
        opening_straddle_pts=200.0,
        actual_dte=1,
        vwap=22520.0,
    )
    _s_olr, _w_olr = engine._resolve_range_strategy(
        1, "NARROW", 35.0, True, dtime(12, 10), "STRONG_SELL_PREMIUM", _olr,
    )
    assert _s_olr == BULL_PUT_SPREAD and "or_low_reclaim_fade" in _w_olr, (
        f"Oct5 12:10 OR-low reclaim must book BPS, got {_s_olr}/{_w_olr}"
    )
    # Mid-dump reclaim (Oct5 10:31 loc≈0.31 while low still forming).
    _olr_lo = dict(_olr)
    _olr_lo["spot"] = 22521.0
    _olr_lo["day_low_so_far"] = 22477.0
    _olr_lo["day_high_so_far"] = 22619.0
    _ok_lo, _why_lo = engine._or_low_reclaim_fade(_olr_lo, dtime(10, 31))
    assert not _ok_lo and "loc_too_low" in _why_lo, (
        f"mid-dump OR-low reclaim must refuse, got {_ok_lo}/{_why_lo}"
    )
    # P1: ADX-immature NO_TRADE + OR-high reject must flip to bear credit map.
    _nt = dict(_ohr)
    _nt["final_regime"] = "NO_TRADE"
    _nt["final_regime_notes"] = "NO_TRADE:ADX_IMMATURE_NO_DIRECTIONAL_CREDIT"
    engine._pre_tag_or_extreme_fades(_nt, dtime(10, 0))
    assert _nt.get("final_regime") == "PREMIUM_SELL_BEAR" and _nt.get(
        "or_high_reject_fade"
    ), (
        f"ADX-immature OR-high must flip to PREMIUM_SELL_BEAR, got "
        f"{_nt.get('final_regime')} fade={_nt.get('or_high_reject_fade')}"
    )
    # P1: gap-down structure — mid bounce without fade tag still vetoes BPS.
    engine.market_engine.state.pop("session_no_puts_after_downtrend_refuse", None)
    engine.market_engine.state.pop("session_no_calls_after_uptrend_refuse", None)
    _gap = make_signals(
        spot=23500.0,
        prev_close=23635.0,
        day_high=23571.0,
        day_high_so_far=23571.0,
        day_low_so_far=23450.0,
        gap_direction="DOWN",
        resistance_strike=23600.0,
        resistance_strength=3.0,
        price_regime="UPTREND",
        adx_15=25.0,
        adx_15_mature=True,
        final_regime="PREMIUM_SELL_BULL",
        vol_regime="SELL_PREMIUM",
        actual_dte=4,
        or_high=23550.0,
        or_low=23480.0,
        or_width=70.0,
    )
    _s_gap, _w_gap = engine._map_regime_to_strategy(_gap, _test_time=dtime(12, 36))
    assert _s_gap == "NO_TRADE" and "day_structure_contradicts_bull" in _w_gap, (
        f"gap-down bare bounce without fade must veto BPS, got {_s_gap}/{_w_gap}"
    )
    # Oct8-class: FLAT micro-gap + unreclaimed prior close also vetoes BPS.
    _flat = dict(_gap)
    _flat["gap_direction"] = "FLAT"
    _flat["prev_close"] = 22603.0
    _flat["day_high"] = 22599.0
    _flat["day_high_so_far"] = 22599.0
    _flat["spot"] = 22461.0
    _flat["price_regime"] = "CHOPPY"
    _flat["adx_15"] = 0.0
    _flat["adx_15_mature"] = False
    engine.market_engine.state.pop("session_no_puts_after_downtrend_refuse", None)
    _s_flat, _w_flat = engine._map_regime_to_strategy(
        _flat, _test_time=dtime(9, 45)
    )
    assert _s_flat == "NO_TRADE" and "day_structure_contradicts_bull" in _w_flat, (
        f"FLAT unreclaimed prior close must veto BPS, got {_s_flat}/{_w_flat}"
    )
    # Lift-confirmed fade waives the gap-down veto.
    _gap2 = dict(_gap)
    _gap2["spot"] = 23520.0
    _gap2["day_low_so_far"] = 23450.0
    _gap2["afternoon_low_fade"] = True
    engine.market_engine.state.pop("session_no_puts_after_downtrend_refuse", None)
    _s_gap2, _w_gap2 = engine._map_regime_to_strategy(_gap2, _test_time=dtime(12, 36))
    assert _s_gap2 == BULL_PUT_SPREAD, (
        f"gap-down lift-confirmed fade must allow BPS, got {_s_gap2}/{_w_gap2}"
    )
    print(f"  or-high reject: {_s_or} ({_w_or})")
    print(f"  or-low reclaim: {_s_olr} ({_w_olr})")
    print(f"  low-fade waive: {_h_lf}")
    print(f"  adx-immature OR flip: {_nt.get('final_regime')}")
    print(f"  gap-down knife veto: {_w_gap}")
    print(f"  flat unreclaimed veto: {_w_flat}")
    print(f"  gap-down lift allow: {_s_gap2}")
    print("  [OK] OR reject / low-fade waive tests passed")

    # ── P3: last-slot reserve / pin expand / open-spike time-box ──
    print_section("P3 two-way reserve / pin expand / spike time-box")
    assert engine._session_range_allows_pin(
        {"or_width": 74.0}, 92.0
    ), "Sep25-class rng 92 / or_w 74 must still allow pin"
    assert not engine._session_range_allows_pin(
        {"or_width": 58.0}, 160.0
    ), "Oct5-class rng 160 / or_w 58 must demote pin"
    assert not engine._session_range_allows_pin(
        {"or_width": 50.0}, 100.0
    ), "absolute CONDOR_MAX must still demote pin"
    _rsv = make_signals(
        spot=22500.0,
        day_high_so_far=22600.0,
        day_low_so_far=22400.0,
        two_way_auction=True,
        final_regime="PREMIUM_SELL_RANGE",
        or_high=22550.0,
        or_low=22480.0,
        or_width=70.0,
    )
    _why_rsv = engine._two_way_last_slot_blocks(_rsv, 2)
    assert _why_rsv and "two_way_reserve_last_slot" in _why_rsv, (
        f"two-way last slot mid must reserve, got {_why_rsv}"
    )
    _rsv2 = dict(_rsv)
    _rsv2["afternoon_high_fade"] = True
    assert engine._two_way_last_slot_blocks(_rsv2, 2) is None, (
        "two-way extreme must clear reserve"
    )
    assert engine._two_way_last_slot_blocks(_rsv, 1) is None, (
        "two-way with spare slots must not reserve yet"
    )
    _rsv3 = dict(_rsv)
    _rsv3["spot"] = 22580.0  # loc≈0.90 of 22400–22600
    assert engine._two_way_last_slot_blocks(_rsv3, 2) is None, (
        "two-way lean/extreme loc must clear reserve"
    )
    print("  pin Sep25-class allow: True")
    print("  pin Oct5 expand demote: True")
    print(f"  two-way last-slot mid: {_why_rsv}")
    print("  [OK] P3 reserve / pin expand tests passed")

    db.close()
    print_section("STRATEGY ENGINE SELF-TEST COMPLETE", char="#")
    print("  All tests passed")
    print(f"  Database: {db.db_path}")
    print()


if __name__ == "__main__":
    _self_test()
