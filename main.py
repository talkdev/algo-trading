# main.py
# NIFTY Intraday Options Engine v3.0
# Main orchestration loop: startup, intraday cycle, EOD tasks, shutdown.
# Regime-based architecture — clean separation of concerns.

from __future__ import annotations

import contextlib
import json
import signal
import threading
import time as time_module
import traceback
from datetime import datetime, date, time as dtime, timedelta
from pathlib import Path
from typing import Optional, Any

from core import (
    Config, Database, RateLimiter, UpstoxClient,
    ExpiryCalendar, now_ist, today_ist,
    print_section, print_kv_table,
    load_config, setup_logging,
    # v7: per-trade console report + the fill-based entry credit
    TradeConsoleReporter, realised_entry_credit,
    check_order_route_ip,
    calendar_coverage_warnings,
)
from data_engine import MarketDataEngine
from regime_engine import RegimeEngine, merge_regime_into_signals
from calibration_engine import CalibrationEngine
from strategy_engine import StrategyEngine
from execution_engine import ExecutionEngine
from tape_state_engine import TapeStateEngine
from readings_board import ReadingsBoard, explain as explain_reason
# v8: the five Telegram lifecycle updates - engine started, a heartbeat every
# TELEGRAM_HEARTBEAT_MIN minutes while it runs, a trade order placed, a trade
# order closed, and the engine stopped with the reason. Its own module and its
# own daemon sender thread, so the trading loop never waits on the network.
from telegram_reporter import TelegramReporter, start_mode as telegram_start_mode


# ─────────────────────────────────────────────────────────────────────────────
# MAIN ENGINE
# ─────────────────────────────────────────────────────────────────────────────

class MainEngine:
    """
    Main orchestration engine for NIFTY intraday options trading.

    Architecture:
    ┌─────────────────────────────────────────────────────────┐
    │  MainEngine                                             │
    │  ├── MarketDataEngine   (spot, VIX, chain, signals)     │
    │  ├── CalibrationEngine  (self-calibrating thresholds)   │
    │  ├── RegimeEngine       (4-dimensional regime class.)   │
    │  ├── StrategyEngine     (strategy selection + params)   │
    │  └── ExecutionEngine    (order execution + monitoring)  │
    └─────────────────────────────────────────────────────────┘

    Main loop (every regime_calc_interval_sec = 45s):
    1. Reset if new day
    2. Run market data cycle (fetch spot, VIX, chain, compute signals)
    3. Run regime engine (classify vol/price/positioning, compute size)
    4. Merge regime into signals
    5. Monitor open positions (7-priority exit system)
    6. Perform hard exit sweep at 15:00
    7. Check daily loss halt
    8. If entry possible: run strategy engine → execute entry
    9. Update cycle log with P&L
    10. Print cycle summary
    11. Print the per-trade console report (v7: every trade of the session,
        performed or in progress, in the operator's fixed block format)

    Separate timers:
    - Spot bar collection: every spot_bar_interval_sec (60s)
    - Calibration: every calibration_interval_sec (3600s) + at startup + EOD
    """

    def __init__(
        self,
        *,
        config: Optional[Config] = None,
        db: Optional[Database] = None,
        client: Any = None,
        fill_model: Any = None,
        replay_mode: bool = False,
        logger: Any = None,
        trade_report_source: str = "TRADE ENGINE",
        abort_mirror: Any = None,
    ):
        # ── Load configuration ────────────────────────────────────────────
        self.config = config if config is not None else load_config()
        self.replay_mode = bool(replay_mode)

        # ── Initialise database ───────────────────────────────────────────
        self.db = db if db is not None else Database(self.config.db_path)

        # ── Initialise logging ────────────────────────────────────────────
        import logging
        if logger is not None:
            self.logger = logger
        else:
            log_level = getattr(logging, self.config.log_level.upper(), logging.INFO)
            self.logger = setup_logging(self.db, self.config.log_dir, level=log_level)

        # ── Initialise API client ─────────────────────────────────────────
        self.rate_limiter = RateLimiter(self.config.rate_limits)
        if client is not None:
            self.client = client
        else:
            self.client = UpstoxClient(
                self.config, self.rate_limiter, self.db, self.logger
            )

        # ── Initialise sub-engines ────────────────────────────────────────
        self.market_engine = MarketDataEngine(
            self.config, self.db, self.client, self.rate_limiter, self.logger
        )
        self.cal_engine = CalibrationEngine(
            self.db, self.config, self.logger
        )
        self.regime_engine = RegimeEngine(
            self.config, self.db, self.market_engine, self.logger
        )
        self.tape_state_engine = TapeStateEngine(self.config, self.logger)
        self.strategy_engine = StrategyEngine(
            self.config, self.db, self.market_engine, self.cal_engine, self.logger
        )
        self.execution_engine = ExecutionEngine(
            self.config, self.db, self.market_engine, self.cal_engine,
            self.client, self.logger, fill_model=fill_model,
            abort_mirror=abort_mirror,
        )

        # Live readings board (console + logs/readings/readings_<date>.csv).
        # Display only; off in replay so backtests print/write nothing extra.
        self.readings_board = ReadingsBoard(
            Path(self.config.log_dir) / "readings",
            enabled=not self.replay_mode,
        )

        # ── v7: per-trade console report ─────────────────────────────────
        self.trade_reporter = TradeConsoleReporter(
            self.db, self.config, self.logger, source=trade_report_source
        )

        # ── v8: Telegram — disabled in replay (no network, no process noise)
        if self.replay_mode:
            self.telegram = _ReplayTelegramStub()
            self._started_at = now_ist()
            self._start_mode = "replay"
        else:
            self.telegram = TelegramReporter(
                self.db, self.config, self.logger,
                console=self.trade_reporter, source="TRADE ENGINE",
            )
            self._started_at = now_ist()
            self._start_mode = telegram_start_mode()
        self._last_signals: dict = {}

        # ── Loop state ────────────────────────────────────────────────────
        self.loop_count              = 0
        self.running                 = True
        self._last_cycle_time        = 0.0
        self._last_spot_time         = 0.0
        self._last_calibration_time  = 0.0
        self._last_status_print_time = 0.0
        self._eod_done               = False
        self._wal_checkpointed       = False
        self._stop_request_flatten   = False
        self._stop_file = Path(self.config.log_dir) / "algo.stop"

        # ── v6 safety state ───────────────────────────────────────────────
        self._last_cycle_ok_mono   = time_module.monotonic()
        self._last_cycle_ok_at     = now_ist()
        self._feed_stale           = False
        self._feed_stale_alerted   = False
        # v65m7q / #6: a slow but RUNNING cycle must not look like a dead feed.
        self._cycle_in_progress    = False
        self._cycle_started_mono   = 0.0
        self._flatten_lock         = threading.RLock()
        self._halt_action_done     = False
        self._soft_halt_alerted    = False
        self._watchdog_stop        = threading.Event()
        self._watchdog_thread      = None
        self._watchdog_next_flatten = 0.0
        self._watchdog_last_alert   = 0.0
        self._watchdog_failures     = 0
        self._signal_received       = None
        self._shutdown_done         = False
        # Order-route (Upstox static IP) check: see _check_order_route().
        self._last_route_check_mono = 0.0
        self._route_ok              = True

        # Replay must not steal SIGINT from the parent CLI / harness.
        if not self.replay_mode:
            signal.signal(signal.SIGINT,  self._handle_signal)
            signal.signal(signal.SIGTERM, self._handle_signal)

    @classmethod
    def for_replay(
        cls,
        config: Config,
        db: Database,
        client: Any,
        fill_model: Any = None,
        logger: Any = None,
        trade_report_source: str = "BACKTEST",
        abort_mirror: Any = None,
    ) -> "MainEngine":
        """Build the live engine wired for DB replay.

        Same `run_one_cycle()` path as production. Only the I/O edges differ:
        `client` is a ReplayClient, `db` is a scratch book, fills go through
        PaperOrderExecutor + FillModel (expected touch fill by default). Optional
        `abort_mirror` (opt-in) can refuse paper fills where live recorded
        ABORTED — default replay leaves it unset so latest code is verified.
        """
        return cls(
            config=config,
            db=db,
            client=client,
            fill_model=fill_model,
            replay_mode=True,
            logger=logger,
            trade_report_source=trade_report_source,
            abort_mirror=abort_mirror,
        )

    # ─────────────────────────────────────────────────────────────────────
    # SIGNAL HANDLING
    # ─────────────────────────────────────────────────────────────────────

    def _handle_signal(self, signum, frame) -> None:
        """Request stop. Do not raise and do not touch SQLite here.

        Raising KeyboardInterrupt from this handler interrupted sqlite3
        mid-write, then close() ran wal_checkpoint(TRUNCATE) and left a
        malformed primary with an empty WAL. Set the flag; the loop
        finishes the current statement, then shuts down.
        """
        self._signal_received = signum
        self.running = False

    # ─────────────────────────────────────────────────────────────────────
    # STARTUP
    # ─────────────────────────────────────────────────────────────────────

    def _print_startup_banner(self) -> None:
        """Print startup configuration banner."""
        # Build stamp: operator must see this matches tests/test_live_invariants.py
        # after every restart. Bump when hard-invariant policy changes.
        _engine_build = "v65m57-ctrlc-no-trade"
        print_section("NIFTY INTRADAY OPTIONS ALGO TRADING ENGINE v3.0", char="#")
        print_kv_table({
            "Engine Build":          _engine_build,
            "Hard Invariant":        "no credit into labelled threatened trend",
            "Mode":                  "PAPER TRADE" if self.config.paper_trade_mode
                                     else "*** LIVE TRADING ***",
            "Starting Capital":      f"Rs{self.config.starting_capital:,.0f}",
            "Max Daily Loss":        f"{self.config.max_daily_loss_pct*100:.1f}%",
            "Max Risk Per Trade":    f"{self.config.max_risk_per_trade_pct*100:.3f}%",
            "Trading Window":        (
                f"{self.config.trading_window_start} - "
                f"{self.config.trading_window_last_entry} "
                f"(hard exit {self.config.hard_exit_time})"
            ),
            "Tuesday Window":        (
                f"10:30 - {self.config.tuesday_last_entry} "
                f"(hard exit {self.config.tuesday_hard_exit})"
            ),
            "Lot Size":              self.config.lot_size,
            "Strike Step":           self.config.nifty_strike_step,
            "ADX Trend Threshold":   self.config.adx_trend_threshold,
            "ADX Strong Threshold":  self.config.adx_strong_threshold,
            "VRP Sell Threshold":    f"{self.config.vrp_sell_threshold_default:.2f}pp (default)",
            "ABORT VIX Spike":       f"{self.config.abort_vix_spike_pct:.0f}% from prev close "
                                     f"(ABORT only if IV EXPANDING/SPIKING)",
            "ABORT VIX Absolute":    f"{self.config.abort_vix_absolute:.0f}",
            "Yesterday VIX close":   (
                f"{float(self.market_engine.state.get('prev_day_vix_close')):.2f}"
                if self.market_engine.state.get("prev_day_vix_close")
                else "MISSING — Gate 1 / VIX-gap blind"
            ),
            "Day Move Block":        f"{self.config.day_move_used_block_pct:.0f}%",
            "Delta Close Threshold": self.config.delta_close_threshold,
            "Spot Proximity":        f"{self.config.spot_proximity_pts}pts",
            "Price Stop Mult":       f"{self.config.price_stop_straddle_mult:.2f}× straddle",
            "Profit Lock DTE0":      f"{self.config.profit_lock_pct_dte0*100:.0f}%",
            "Profit Lock DTE1+":     f"{self.config.profit_lock_pct_dte1plus*100:.0f}%",
            "Cheap Buyback":         f"≤{self.config.cheap_buyback_pts}pts after "
                                     f"{self.config.cheap_buyback_after_time}",
            "Phantom Tracking":      self.config.phantom_trade_tracking,
            "Calibration Min Days":  self.config.min_trading_days_for_calibration,
            "DB Path":               str(self.config.db_path),
            "Log Dir":               str(self.config.log_dir),
        }, title="STARTUP CONFIGURATION")

        if not self.config.paper_trade_mode:
            print("\n  " + "!" * 70)
            print("  !!! WARNING: LIVE TRADING MODE — REAL ORDERS WILL BE PLACED !!!")
            print("  " + "!" * 70 + "\n")
        # v8: say on the console whether the phone will ring, and why not.
        print(f"  {self.telegram.describe()}")
        print()

    def _print_default_live_guards(self) -> None:
        """Always-on startup checks. No extra flags."""
        pv = self.market_engine.state.get("prev_day_vix_close")
        try:
            pv_f = float(pv) if pv else None
        except (TypeError, ValueError):
            pv_f = None
        if not pv_f:
            print("\n  " + "!" * 70)
            print("  !!! YESTERDAY VIX MISSING — Gate 1 and VIX-gap will not see it.")
            print("  " + "!" * 70 + "\n")
            self.logger.critical("prev_day_vix_close is missing at startup")
        else:
            self.logger.info(f"Yesterday VIX close = {pv_f:.2f}")

        # The two hand-edited calendars end without notice; say so here.
        try:
            cal_warn = calendar_coverage_warnings(today_ist())
        except Exception as exc:
            cal_warn = [f"calendar coverage check failed: {type(exc).__name__}: {exc}"]
        if cal_warn:
            print("\n  " + "!" * 70)
            print("  !!! CALENDAR COVERAGE")
            for w in cal_warn:
                print(f"  !!! {w}")
                self.logger.warning(f"CALENDAR COVERAGE: {w}")
            print("  " + "!" * 70 + "\n")

        try:
            open_pos = self.execution_engine._get_open_positions() or []
        except Exception:
            open_pos = []
        today = today_ist().isoformat()
        live_open = [
            p for p in open_pos
            if str(p.get("trading_date") or "")[:10] == today
        ]
        if not live_open:
            self.logger.info("No OPEN tickets. This start is a clean process.")
            return
        print("\n  " + "!" * 70)
        print("  !!! OPEN TICKET(S) — this process loaded CURRENT code onto a live book.")
        print("  Planned gate-change restart: flatten first, then start again.")
        print("  Crash recovery: leave this running; do not kill it to pick up new gates.")
        for p in live_open:
            print(
                f"     {p.get('strategy_name')}  entry={p.get('entry_time')}  "
                f"lots={p.get('final_lots')}"
            )
        print("  " + "!" * 70 + "\n")
        self.logger.critical(
            f"Resuming {len(live_open)} OPEN position(s) under this process's code"
        )

    def _verify_lot_size(self) -> None:
        """Log the starting lot size; the broker's value replaces it."""
        self.logger.info(
            f"Lot size starts at {self.config.lot_size} units/lot "
            f"(NIFTY_LOT_SIZE). The first expiry discovery replaces it with "
            f"the lot size Upstox lists for the traded series, before any "
            f"entry; a change is logged as LOT SIZE CHANGED and alerted."
        )

    def _validate_session_state_integrity(self) -> None:
        today_str = today_ist().isoformat()
        state = self.market_engine.state
        # v58: consecutive_stops is a streak, not a day total. Walk exits
        # newest-first until a non-stop break; never overwrite with COUNT(*).
        stop_rows = self.db.query(
            "SELECT te.exit_reason, te.exit_time FROM trade_exits te "
            "JOIN positions p ON p.position_id = te.trade_id "
            "WHERE p.trading_date=? "
            "ORDER BY te.exit_time DESC",
            (today_str,),
        ) or []
        real_streak = 0
        for row in stop_rows:
            reason = str(row.get("exit_reason") or "")
            if reason == "CLOSE_STOP" or reason.startswith("CLOSE_STOP"):
                real_streak += 1
                continue
            # Banked / target / time exits break the streak.
            break
        stored_stops = int(state.get("consecutive_stops", 0) or 0)
        if stored_stops != real_streak:
            self.logger.warning(
                f"Session state integrity: consecutive_stops={stored_stops} "
                f"but exit streak today={real_streak}. Correcting."
            )
            state["consecutive_stops"] = real_streak
        if real_streak == 0:
            # Phantom latch cleanup: self-test / partial writes used to leave
            # last_stop_* and a -₹1000 capital dent with zero positions
            # (live 2026-09-08 → all-day 2_consecutive_stops_halt).
            if state.get("last_stop_time") or state.get("last_stop_reason"):
                state["last_stop_time"] = None
                state["last_stop_reason"] = ""
                state["last_stop_signal_combo"] = ""
            npos_row = self.db.query_one(
                "SELECT COUNT(*) AS cnt FROM positions WHERE trading_date=?",
                (today_str,),
            )
            npos = int((npos_row or {}).get("cnt") or 0)
            try:
                start_cap = float(self.config.starting_capital)
                cur_cap = float(state.get("current_capital") or start_cap)
            except (TypeError, ValueError):
                start_cap = cur_cap = float(self.config.starting_capital)
            if npos == 0 and abs(float(state.get("daily_pnl") or 0.0)) < 1e-9:
                # Phantom dent cleanup only. Prior-day carry-forward sits
                # ABOVE starting_capital with zero same-day trades (live
                # 2026-10-01: Rs1,003,245 correctly carried, then this
                # path wiped it to Rs1,000,000 before _carry_forward
                # put it back). Only restore when capital is BELOW the
                # day-start (the old self-test / phantom-stop dent).
                if cur_cap < start_cap - 0.5:
                    self.logger.warning(
                        f"Session state integrity: saved current_capital="
                        f"{cur_cap:.0f} is below starting capital {start_cap:.0f} "
                        f"with no positions or P&L today — set to {start_cap:.0f} "
                        f"only until the prior-day capital carry-forward (next "
                        f"lines) applies the real figure"
                    )
                    state["current_capital"] = start_cap
        real_stops = real_streak  # halt logic below still uses streak
        actual_pnl_row = self.db.query_one(
            "SELECT COALESCE(SUM(net_pnl_rupees),0) as total "
            "FROM trade_exits WHERE trade_id IN ("
            "SELECT position_id FROM positions WHERE trading_date=?)",
            (today_str,),
        )
        actual_pnl = float(actual_pnl_row["total"] if actual_pnl_row else 0)
        durable_halt = self._load_risk_halt(today_str)
        if actual_pnl > -self.config.starting_capital * self.config.max_daily_loss_pct:
            if state.get("daily_halted") and real_stops < 2 and not durable_halt:
                self.logger.warning(
                    "Session state integrity: daily_halted=True but losses within "
                    "limit. Clearing halt flag."
                )
                state["daily_halted"] = False
            elif durable_halt and not state.get("daily_halted"):
                self.logger.warning(
                    f"Session state integrity: risk halt recorded for {today_str} "
                    f"({str(durable_halt.get('reason') or '')[:80]}) — the halt "
                    f"stands despite P&L looking recoverable"
                )
                state["daily_halted"] = True
        if durable_halt:
            self._halt_action_done  = True
            self._soft_halt_alerted = True
        state["daily_pnl"] = actual_pnl
        self.market_engine._save_session_state()
        self.logger.info(
            f"Session state validated: stop_streak={real_stops} "
            f"halted={state.get('daily_halted')} "
            f"pnl=Rs{actual_pnl:.0f}"
        )

    # ─────────────────────────────────────────────────────────────────────
    # v6: DURABLE RISK HALT, DISPATCH RECONCILIATION, ALERTING
    # ─────────────────────────────────────────────────────────────────────

    def _alert(self, level: str, text: str) -> None:
        notifier = getattr(self.execution_engine, "notifier", None)
        try:
            if notifier is not None:
                notifier.send(text, level)
        except Exception:
            pass

    def _load_risk_halt(self, trading_date: str) -> Optional[dict]:
        try:
            row = self.db.query_one(
                "SELECT * FROM risk_halt WHERE trading_date=?", (trading_date,)
            )
        except Exception as e:
            self.logger.warning(f"risk_halt read failed (assuming no halt): {e}")
            return None
        if row and int(row.get("halted") or 0) == 1:
            return row
        return None

    def _write_risk_halt(
        self, trading_date: str, halted: int, reason: str,
        total_pnl: float, loss_pct: float, action_taken: str,
    ) -> None:
        """Persist the halt so a restart cannot quietly resume trading."""
        try:
            now_iso = now_ist().isoformat()
            self.db.execute(
                "INSERT INTO risk_halt (trading_date, halted, reason, "
                "total_pnl_rupees, loss_pct, action_taken, created_at, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?) "
                "ON CONFLICT(trading_date) DO UPDATE SET halted=excluded.halted, "
                "reason=excluded.reason, "
                "total_pnl_rupees=excluded.total_pnl_rupees, "
                "loss_pct=excluded.loss_pct, "
                "action_taken=excluded.action_taken, "
                "updated_at=excluded.updated_at",
                (trading_date, int(halted), reason[:200], round(float(total_pnl), 2),
                 round(float(loss_pct), 6), action_taken[:120], now_iso, now_iso),
            )
        except Exception as e:
            self.logger.warning(f"risk_halt write failed (halt still in memory): {e}")

    @staticmethod
    def _broker_already_flat_error(exc: Exception) -> bool:
        """Upstox UDAPI1111 / empty book — Exit-All had nothing to flatten."""
        text = str(exc or "").lower()
        return (
            "udapi1111" in text
            or "no open position" in text
            or "no open positions" in text
        )

    def _reconcile_unresolved_dispatches(self) -> None:
        """Resolve orders the ledger never saw answered.

        A dispatch row left in DISPATCHED means the process died (or was
        interrupted) between sending an order and recording the outcome, which
        is the one state where the engine and the broker can disagree about
        whether a position exists. Ask the broker, then act on the answer:
        report it always, flatten it only if that was explicitly opted into.

        v58: also scan PLACED rows with no position_id (fills recorded before
        the book insert crashed) — previously only DISPATCHED|UNRESOLVED.

        v65m7r: a broker FILLED tag is NOT an orphan merely because the local
        book is no longer OPEN. CLOSED positions already booked the fill;
        ABORTED/unwind EXIT fills leave the broker flat (UDAPI1111). Only
        residual broker exposure warrants Exit-All — and UDAPI1111 must
        terminalize the ledger as RECONCILED_FLAT (not infinite CRITICAL).
        """
        if self.config.paper_trade_mode:
            return
        try:
            rows = self.db.query(
                "SELECT * FROM order_dispatch WHERE "
                "state IN ('DISPATCHED','UNRESOLVED','PLACED',"
                "'BROKER_FILLED_UNBOOKED') "
                "ORDER BY id DESC LIMIT 120"
            )
        except Exception as e:
            self.logger.warning(f"dispatch ledger unreadable, skipping reconcile: {e}")
            return
        if not rows:
            return
        horizon = (now_ist() - timedelta(days=7)).strftime("%Y-%m-%d")
        today_str = today_ist().isoformat()
        for row in rows:
            tag = str(row.get("tag") or "")
            created = str(row.get("created_at") or "")[:10]
            if not tag or (created and created < horizon):
                continue
            try:
                found = self.client.get_order_history_by_tag(tag)
            except Exception as e:
                self.logger.warning(f"cannot reconcile tag {tag}: {e}")
                continue
            status = ""
            latest = {}
            if found:
                latest = max(
                    found, key=lambda r: str(r.get("order_timestamp") or "")
                )
                status = str(latest.get("status") or "").strip().lower()
            # A cancelled / rejected order can still have part-filled; that
            # piece is real broker exposure, so treat it like a fill here.
            try:
                _part_filled = int(float(latest.get("filled_quantity") or 0)) > 0
            except (TypeError, ValueError):
                _part_filled = False
            if status in ("complete", "completed", "filled", "traded", "executed") or (
                _part_filled
                and status in ("cancelled", "canceled", "rejected", "expired", "lapsed")
            ):
                price  = float(latest.get("average_price") or 0.0)
                qty    = int(latest.get("filled_quantity") or latest.get("quantity") or 0)
                action = str(latest.get("transaction_type") or row.get("transaction_type") or "")
                pid = str(row.get("position_id") or "")
                phase = str(row.get("phase") or "")
                pos_status = ""
                book_open = False
                if pid:
                    try:
                        prow = self.db.query_one(
                            "SELECT status FROM positions WHERE position_id=?",
                            (pid,),
                        )
                        pos_status = str(
                            (prow or {}).get("status") or ""
                        ).upper()
                        book_open = pos_status in ("OPEN", "PENDING_ENTRY")
                    except Exception:
                        book_open = False
                        pos_status = ""

                # Already booked in the local book — no orphan, no Exit-All.
                if book_open or pos_status.startswith("CLOSE"):
                    new_state = "BOOKED"
                    self.logger.info(
                        f"dispatch tag {tag} FILLED and book "
                        f"{'OPEN' if book_open else pos_status or 'CLOSED'} "
                        f"({action} {qty} @ {price:.2f}, {phase}) — marking BOOKED"
                    )
                else:
                    # Residual exposure candidate (ABORTED / missing / unbooked).
                    msg = (
                        f"unresolved order (tag {tag}) is FILLED at the broker: "
                        f"{action} {qty} for position "
                        f"{pid or 'none'} at {price:.2f} "
                        f"({phase}) — book={pos_status or 'none'}"
                    )
                    self.logger.critical(msg)
                    self._alert("CRITICAL", msg)
                    new_state = "BROKER_FILLED_UNBOOKED"
                    if bool(getattr(self.config, "orphan_flatten_at_broker", True)):
                        try:
                            self.client.exit_all_positions(
                                segment="NSE_FO", tag=tag
                            )
                            new_state = "FLATTENED_ORPHAN"
                            self._alert(
                                "CRITICAL",
                                f"broker Exit-All-Positions dispatched for orphan "
                                f"tag {tag} (position_id={pid or 'none'})",
                            )
                        except Exception as e:
                            if self._broker_already_flat_error(e):
                                # Exit fill / unwind already left the book flat.
                                new_state = "RECONCILED_FLAT"
                                self.logger.warning(
                                    f"orphan flatten for tag {tag}: broker already "
                                    f"flat ({e}) — marking RECONCILED_FLAT"
                                )
                            else:
                                self.logger.critical(
                                    f"orphan flatten for tag {tag} failed: {e} — "
                                    f"flatten by hand"
                                )
            elif not found:
                new_state = "NOT_PLACED"
                self.logger.warning(
                    f"unresolved dispatch tag {tag} never reached the broker; "
                    f"nothing to unwind"
                )
            else:
                new_state = f"BROKER_{(status or 'UNKNOWN').upper()[:24]}"
            try:
                self.db.execute(
                    "UPDATE order_dispatch SET state=?, error=?, updated_at=? "
                    "WHERE tag=?",
                    (
                        new_state,
                        f"startup reconcile {today_str}",
                        now_ist().isoformat(),
                        tag,
                    ),
                )
            except Exception as e:
                self.logger.debug(f"dispatch state update failed: {e}")


    def _carry_forward_capital(self) -> None:
        """
        Carry forward capital from the previous trading session.
        Called at startup to ensure capital is correctly initialised.
        """
        state     = self.market_engine.state
        today_str = today_ist().isoformat()

        # Only carry forward if no trades have been taken today yet
        if state.get("entry_count", 0) != 0:
            return

        last_summary = self.db.query_one(
            "SELECT capital_end, net_pnl_rupees, trading_date "
            "FROM daily_summary "
            "WHERE trading_date < ? AND capital_end IS NOT NULL "
            "ORDER BY trading_date DESC LIMIT 1",
            (today_str,),
        )

        if last_summary and last_summary.get("capital_end") is not None:
            prior_capital = float(last_summary["capital_end"])
            prior_pnl     = float(last_summary.get("net_pnl_rupees", 0) or 0)
            prior_date    = last_summary.get("trading_date", "unknown")
            current       = float(state.get("current_capital", 0) or 0)

            if abs(prior_capital - current) > 0.01:
                state["current_capital"] = prior_capital
                self.market_engine._save_session_state()
                self.logger.info(
                    f"Capital carried forward from {prior_date}: "
                    f"Rs{prior_capital:,.2f} "
                    f"(session had Rs{current:,.2f}). "
                    f"Prior session P&L: Rs{prior_pnl:,.2f}"
                )
            else:
                self.logger.info(
                    f"Capital reconciled: Rs{prior_capital:,.2f} from {prior_date}. "
                    f"Prior session P&L: Rs{prior_pnl:,.2f}"
                )

    def _ledger_exit_for_position(self, position_id: str) -> Optional[dict]:
        """Return the durable exit ledger row for a position, if any.

        Prefer trade_exits; fall back to exit_quality_log. Used so a mid-
        session restart cannot ABORT a ticket that already realized P&L
        (live 2026-09-30 14:24: +₹642 winner flattened to ABORTED).
        """
        pid = str(position_id or "")
        if not pid:
            return None
        try:
            row = self.db.query_one(
                "SELECT net_pnl_rupees AS pnl, exit_time, exit_reason "
                "FROM trade_exits WHERE position_id=? "
                "ORDER BY exit_time DESC LIMIT 1",
                (pid,),
            )
            if row and row.get("exit_time"):
                return {
                    "pnl": float(row.get("pnl") or 0.0),
                    "exit_time": row.get("exit_time"),
                    "exit_reason": str(row.get("exit_reason") or "LEDGER_CLOSE"),
                    "source": "trade_exits",
                }
        except Exception:
            pass
        try:
            row = self.db.query_one(
                "SELECT exit_pnl_rupees AS pnl, exit_time, "
                "exit_priority_fired "
                "FROM exit_quality_log WHERE position_id=? "
                "ORDER BY exit_time DESC LIMIT 1",
                (pid,),
            )
            if row and row.get("exit_time"):
                return {
                    "pnl": float(row.get("pnl") or 0.0),
                    "exit_time": row.get("exit_time"),
                    "exit_reason": "STARTUP_LEDGER_CLOSE",
                    "source": "exit_quality_log",
                }
        except Exception:
            pass
        return None

    def _mark_position_closed_from_ledger(
        self, position_id: str, ledger: dict
    ) -> None:
        """Promote a stuck OPEN/PENDING row to CLOSED using ledger P&L."""
        pid = str(position_id or "")
        pnl = float(ledger.get("pnl") or 0.0)
        try:
            self.db.update(
                "positions",
                {
                    "status": "CLOSED",
                    "exit_reason": str(
                        ledger.get("exit_reason") or "STARTUP_LEDGER_CLOSE"
                    )[:200],
                    "exit_time": ledger.get("exit_time") or now_ist().isoformat(),
                    "net_pnl_rupees": pnl,
                    "updated_at": now_ist().isoformat(),
                },
                {"position_id": pid},
            )
        except Exception as e:
            self.logger.critical(
                f"ledger CLOSE mark failed for {pid[:16]}: {e}"
            )
            return
        try:
            state = self.market_engine.state
            # Recompute realized from CLOSED blotter — never zero a winner.
            row = self.db.query_one(
                "SELECT COALESCE(SUM(net_pnl_rupees),0) AS total "
                "FROM positions WHERE trading_date=? AND status='CLOSED'",
                (today_ist().isoformat(),),
            )
            actual = float((row or {}).get("total") or 0.0)
            state["daily_pnl"] = actual
            self.market_engine._save_session_state()
        except Exception as e:
            self.logger.warning(f"daily_pnl restore after ledger CLOSE: {e}")
        self.logger.critical(
            f"Startup: {pid[:16]} already closed on ledger "
            f"({ledger.get('source')}) pnl=Rs{pnl:,.0f} — marked CLOSED "
            f"(no Exit-All / no ABORT)"
        )

    def _reconcile_pending_entries_on_startup(self) -> None:
        """v61: PENDING_ENTRY reconcile is its own phase (never gated on OPEN).

        Crash mid-entry often leaves PENDING with zero OPEN — the old path
        early-returned and never probed the broker (P59-01).

        If the ledger already shows a close (trade_exits / exit_quality),
        mark CLOSED and keep the P&L — never Exit-All / ABORT a finished
        ticket (live 2026-09-30 14:24).
        """
        try:
            pending = self.db.query(
                "SELECT * FROM positions WHERE status='PENDING_ENTRY'"
            ) or []
        except Exception as e:
            self.logger.warning(f"PENDING_ENTRY query failed: {e}")
            return
        if not pending:
            return
        self.logger.critical(
            f"Startup: {len(pending)} PENDING_ENTRY row(s) — broker reconcile"
        )
        for pos in pending:
            pid = str(pos.get("position_id") or "")
            ledger = self._ledger_exit_for_position(pid)
            if ledger is not None:
                self._mark_position_closed_from_ledger(pid, ledger)
                continue
            broker_filled = False
            fill_tags: list = []
            if not self.config.paper_trade_mode and pid:
                try:
                    # P59-03: probe EVERY dispatch state for this position_id
                    rows = self.db.query(
                        "SELECT * FROM order_dispatch WHERE position_id=?",
                        (pid,),
                    ) or []
                    for row in rows:
                        tag = str(row.get("tag") or "")
                        if not tag:
                            continue
                        try:
                            hist = self.client.get_order_history_by_tag(tag) or []
                        except Exception:
                            hist = []
                        for h in hist:
                            st = str(h.get("status") or "").strip().lower()
                            if st in (
                                "complete", "completed", "filled",
                                "traded", "executed",
                            ):
                                broker_filled = True
                                fill_tags.append(tag)
                                break
                except Exception as e:
                    self.logger.warning(
                        f"PENDING_ENTRY broker probe failed: {e}"
                    )
                    # Fail closed: assume possible fill → flatten path
                    broker_filled = True

            if broker_filled and not self.config.paper_trade_mode:
                self.logger.critical(
                    f"PENDING_ENTRY {pid[:16]} broker-filled tags={fill_tags} "
                    f"— Exit-All by tag (no empty-leg execute_close)"
                )
                flat_ok = False
                for tag in fill_tags or [None]:
                    try:
                        if tag:
                            self.client.exit_all_positions(
                                segment="NSE_FO", tag=tag
                            )
                        else:
                            self.client.exit_all_positions(segment="NSE_FO")
                        flat_ok = True
                    except Exception as e:
                        self.logger.critical(
                            f"PENDING_ENTRY tag flatten failed: {e}"
                        )
                self._alert(
                    "CRITICAL",
                    f"PENDING_ENTRY {pid[:16]} had broker fills; "
                    f"Exit-All dispatched flat_ok={flat_ok} — verify book",
                )
                try:
                    self.db.update(
                        "positions",
                        {
                            "status": "ABORTED",
                            "exit_reason": "PENDING_ENTRY_BROKER_FLATTEN",
                            "exit_time": now_ist().isoformat(),
                            "updated_at": now_ist().isoformat(),
                        },
                        {"position_id": pid},
                    )
                except Exception as e:
                    self.logger.critical(f"PENDING mark after flatten failed: {e}")
            else:
                try:
                    self.db.update(
                        "positions",
                        {
                            "status": "ABORTED",
                            "exit_reason": "STARTUP_PENDING_ENTRY_ABORT",
                            "exit_time": now_ist().isoformat(),
                            "updated_at": now_ist().isoformat(),
                        },
                        {"position_id": pid},
                    )
                    self.logger.info(
                        f"PENDING_ENTRY {pid[:16]} aborted (no broker fill)"
                    )
                except Exception as e:
                    self.logger.critical(f"PENDING_ENTRY abort failed: {e}")

    def _reconcile_open_positions_on_startup(self) -> None:
        """
        Reconcile open positions on startup.
        v61: PENDING phase ALWAYS runs first (even when OPEN count is 0).
        """
        # P59-01: never skip PENDING when flat
        self._reconcile_pending_entries_on_startup()

        today_str      = today_ist().isoformat()
        open_positions = self.execution_engine._get_open_positions()

        if not open_positions:
            self.logger.info("Startup reconciliation: no OPEN positions found.")
            return

        self.logger.info(
            f"Startup reconciliation: {len(open_positions)} open position(s) found."
        )

        for pos in open_positions:
            if pos["trading_date"] != today_str:
                self.logger.warning(
                    f"Closing stale prior-day position: "
                    f"{pos['strategy_name']} from {pos['trading_date']}"
                )
                self.execution_engine.execute_close(
                    pos, "STALE_PRIOR_DAY_CLOSE", 0, {}
                )
            else:
                # OPEN with zero open legs: either a finished close whose
                # status write failed, or a promote crash mid-write (P59-06).
                # Ledger-first: never demote a realized winner to PENDING.
                try:
                    legs = self.execution_engine._get_position_legs(
                        pos["position_id"]
                    ) or []
                    open_legs = [
                        l for l in legs
                        if str(l.get("leg_status") or "").upper() == "OPEN"
                    ]
                except Exception:
                    open_legs = []
                    legs = []
                if not open_legs and not self.config.paper_trade_mode:
                    pid = str(pos.get("position_id") or "")
                    ledger = self._ledger_exit_for_position(pid)
                    legs_all_closed = bool(legs) and all(
                        str(l.get("leg_status") or "").upper() == "CLOSED"
                        for l in legs
                    )
                    if ledger is not None or legs_all_closed:
                        if ledger is None:
                            ledger = {
                                "pnl": float(pos.get("net_pnl_rupees") or 0.0),
                                "exit_time": (
                                    pos.get("exit_time")
                                    or now_ist().isoformat()
                                ),
                                "exit_reason": str(
                                    pos.get("exit_reason")
                                    or "STARTUP_LEGS_CLOSED"
                                ),
                                "source": "position_legs",
                            }
                        self._mark_position_closed_from_ledger(pid, ledger)
                        continue
                    self.logger.critical(
                        f"OPEN {pid[:16]} has no legs — "
                        f"treating as PENDING broker reconcile"
                    )
                    try:
                        self.db.update(
                            "positions",
                            {
                                "status": "PENDING_ENTRY",
                                "updated_at": now_ist().isoformat(),
                            },
                            {"position_id": pid},
                        )
                    except Exception:
                        pass
                    self._reconcile_pending_entries_on_startup()
                    continue
                self.logger.info(
                    f"Resuming today's open position: "
                    f"{pos['strategy_name']} "
                    f"{pos['position_id'][:16]}..."
                )
    # ─────────────────────────────────────────────────────────────────────
    # INTRADAY HELPERS
    # ─────────────────────────────────────────────────────────────────────

    def _reset_daily_state_if_new_day(self) -> None:
        today_str = today_ist().isoformat()
        state = self.market_engine.state
        if state.get("trading_date") == today_str:
            return
        state["consecutive_stops"] = 0
        state["daily_halted"] = False
        state["daily_pnl"] = 0.0
        state["entry_count"] = 0
        state["last_stop_time"] = None
        state["last_stop_reason"] = ""
        state["last_stop_signal_combo"] = ""
        self.market_engine._save_session_state()

        # ── v7: clear the per-session latches on the day roll ─────────────
        # The session counters above were reset; the flags on this instance
        # were not, and every one of them is a "do this once per day" latch:
        #   _halt_action_done   the daily-loss halt would set daily_halted on
        #                       the new day but never cancel orders or
        #                       flatten again, because the action is guarded
        #                       by "once per session" - the engine would sit
        #                       through a breach it is configured to act on
        #   _soft_halt_alerted  the soft threshold would never page again
        #   _eod_done           EOD tasks (calibration, daily summary, the
        #                       final flatten) would never run again
        #   _wal_checkpointed   next session must copy WAL into the primary
        #                       again after that day's last write
        #   _feed_stale*        yesterday's stale feed would still be blocking
        #                       entries at today's open
        # The main loop normally exits after 15:35, so this only matters for a
        # process deliberately left running across sessions - which is exactly
        # the process nobody is watching.
        self._halt_action_done      = False
        self._soft_halt_alerted     = False
        self._eod_done              = False
        self._wal_checkpointed      = False
        self._feed_stale            = False
        self._feed_stale_alerted    = False
        self._cycle_in_progress     = False
        self._cycle_started_mono    = 0.0
        self._watchdog_next_flatten = 0.0
        self._watchdog_last_alert   = 0.0
        self._watchdog_failures     = 0
        self._last_cycle_ok_mono    = time_module.monotonic()
        self._last_cycle_ok_at      = now_ist()
        self.loop_count             = 0

        # ── v8: the Telegram trade latch is a per-session latch too ───────
        # Without this, a process left running across sessions would treat
        # today's positions as already announced if an id were ever reused,
        # and would keep yesterday's trades in its "seen" set for good. The
        # start/stop/heartbeat latches deliberately survive: they belong to
        # the process, not to the session.
        try:
            self.telegram.reset_day(today_str)
        except Exception as e:
            self.logger.debug(f"telegram day reset error: {e}")

        self.logger.info(
            f"Daily state reset for new day: {today_str} "
            f"(halt/EOD/feed latches cleared, cycle counter restarted)"
        )

    def _market_open(self) -> bool:
        if ExpiryCalendar.is_holiday(today_ist()):
            return False
        now = now_ist().time()
        return dtime(9, 15) <= now <= dtime(15, 30)

    def compute_unrealized_pnl(self) -> float:
        """
        Total unrealised P&L across all open positions.

        v3.1: this used the MID mark and ignored transaction costs. For a
        short-premium book the mid is always the flattering side (shorts are
        bought back at the ask), and the entry charges have already left the
        account. The result was an unrealised number that was systematically
        too good, feeding the daily-loss halt — the engine's last line of
        defence — so the halt fired late, and only once the real drawdown was
        already larger than the configured limit.

        Now marked at liquidation value where available, net of the entry
        costs already paid and an estimate of the cost still to be paid to
        close the position.
        """
        C02        = self.config.lot_size
        unrealized = 0.0

        for pos in self.execution_engine._get_open_positions():
            current_prem = pos.get("last_liquidation_premium")
            if current_prem is None:
                current_prem = pos.get("last_known_premium")
            if current_prem is None:
                continue
            # v7: the same basis execute_close() now settles on.
            # positions.entry_credit is the PLANNED net credit - gross credit
            # minus an estimated slippage and the entry charges expressed in
            # points - and the entry charges are subtracted again in rupees
            # two lines below. The unrealised number that gates the daily
            # loss halt therefore carried a double charge plus a modelled
            # slippage the fills may never have produced (Rs 61 on the
            # 2026-09-11 book), and it jumped by exactly that amount at the
            # moment the position closed and was settled on its own prices.
            # A risk limit must not move when a position is closed.
            try:
                _legs = self.execution_engine._get_position_legs(
                    pos["position_id"]
                )
            except Exception:
                _legs = []
            entry_credit, _basis = realised_entry_credit(pos, _legs)
            lots         = int(pos.get("final_lots", 1) or 1)
            gross = (entry_credit - float(current_prem)) * C02 * lots

            entry_costs = float(pos.get("entry_costs_rupees") or 0.0)
            exit_costs  = entry_costs * 0.95
            unrealized += gross - entry_costs - exit_costs

        return unrealized

    def compute_total_daily_pnl(self) -> float:
        """Return realized + unrealized P&L for today."""
        realized = float(self.market_engine.state.get("daily_pnl", 0.0) or 0.0)
        return realized + self.compute_unrealized_pnl()

    def check_daily_loss_halt(self) -> None:
        """
        Check if total daily P&L (realized + unrealized) exceeds daily loss limit.
        Halts trading if limit is exceeded.

        Two tiers, because the informative threshold is the earlier one: at
        soft_halt_frac of the limit nothing is blocked (sizing already tightens
        inside validate_pre_trade) but a human is paged while the book can still
        be closed on the engine's own prices. At the limit the day is over —
        resting orders go out, and with daily_halt_action=flatten the positions
        go flat too. The halt is recorded in risk_halt so a restart in the
        middle of the day cannot come back with a cleared flag.
        """
        state       = self.market_engine.state
        current_cap = float(state.get("current_capital", self.config.starting_capital) or 0)

        if not current_cap or current_cap <= 0:
            return

        realized_pnl = float(state.get("daily_pnl", 0.0) or 0.0)
        day_start_cap = current_cap - realized_pnl
        if day_start_cap <= 0:
            day_start_cap = current_cap

        total_pnl = self.compute_total_daily_pnl()
        loss_pct  = max(0.0, -total_pnl) / day_start_cap
        limit     = float(self.config.max_daily_loss_pct or 0.0)
        if limit <= 0:
            return

        try:
            soft_frac = float(getattr(self.config, "soft_halt_frac", 0.5))
        except (TypeError, ValueError):
            soft_frac = 0.5

        # ── Soft tier: page only, change nothing ────────────────────────────
        if (
            0.0 < soft_frac < 1.0
            and loss_pct >= limit * soft_frac
            and not state.get("daily_halted")
            and not self._soft_halt_alerted
        ):
            self._soft_halt_alerted = True
            msg = (
                f"SOFT DAILY LOSS THRESHOLD: {loss_pct*100:.2f}% of "
                f"Rs{day_start_cap:,.0f} against a {limit*100:.1f}% hard limit — "
                f"entries still allowed at reduced size, be ready to step in"
            )
            self.logger.warning(msg)
            self._alert("WARNING", msg)

        # ── Hard tier: halt, and flatten when configured ───────────────────
        if loss_pct >= limit:
            if not state.get("daily_halted"):
                state["daily_halted"] = True
                self.logger.warning(
                    f"DAILY LOSS LIMIT (incl. unrealized): {loss_pct*100:.2f}% "
                    f">= {limit*100:.1f}% — halting trading"
                )
                self.market_engine._save_session_state()
                self._write_risk_halt(
                    today_ist().isoformat(), 1,
                    f"daily_loss_{loss_pct*100:.2f}pct", total_pnl, loss_pct,
                    str(getattr(self.config, "daily_halt_action", "flatten")),
                )
            if not self._halt_action_done:
                # resumed mid-halt: the flag may be set with no actions run yet
                self._run_halt_actions()

    def _run_halt_actions(self) -> None:
        """Carry out the configured halt action, exactly once per session."""
        if self._halt_action_done:
            return
        self._halt_action_done = True
        action = str(getattr(self.config, "daily_halt_action", "flatten") or "flatten")
        action = action.strip().lower()
        if action in ("", "block", "block_only", "warn", "none"):
            self._alert(
                "CRITICAL",
                "DAILY LOSS HALT: entries blocked for the rest of the day; "
                "positions left alone because daily_halt_action=block",
            )
            return
        if self.config.paper_trade_mode:
            self.logger.info(
                "DAILY LOSS HALT: paper mode — cancel/flatten actions skipped."
            )
            self._alert(
                "CRITICAL", "DAILY LOSS HALT (paper mode): entries blocked only."
            )
            return
        if not self._flatten_lock.acquire(blocking=False):
            self.logger.warning(
                "halt flatten deferred: another flatten is already running"
            )
            self._halt_action_done = False
            return
        try:
            if action in ("cancel", "cancel_only"):
                try:
                    result = self.client.cancel_all_open_orders()
                    self.logger.warning(
                        f"halt: cancel-all-open-orders -> "
                        f"{(result or {}).get('status', 'sent')}"
                    )
                except Exception as e:
                    self.logger.critical(f"halt cancel-all failed: {e}")
                self._alert(
                    "CRITICAL",
                    "DAILY LOSS HALT: entries blocked and resting orders "
                    "cancelled; positions left open by configuration",
                )
            else:
                self._alert(
                    "CRITICAL",
                    "DAILY LOSS HALT: entries blocked, cancelling resting "
                    "orders and flattening all positions",
                )
                try:
                    self.execution_engine.flatten_now("RISK_HALT_DAILY_LOSS")
                except Exception as e:
                    self.logger.critical(
                        f"flatten after halt failed ({e}); entries stay blocked "
                        f"and the hard-exit sweep remains the backstop"
                    )
                    self._alert(
                        "CRITICAL",
                        f"DAILY LOSS HALT FLATTEN FAILED: {e} — flatten by hand now",
                    )
        finally:
            self._flatten_lock.release()


    def _get_capital_at_day_start(self) -> float:
        """Return capital at the start of today's session."""
        today_str = today_ist().isoformat()
        earliest  = self.db.query_one(
            "SELECT capital_at_entry FROM trade_entries "
            "WHERE trading_date=? ORDER BY entry_time ASC LIMIT 1",
            (today_str,),
        )
        if earliest and earliest.get("capital_at_entry") is not None:
            return float(earliest["capital_at_entry"])
        return float(self.market_engine.state.get(
            "current_capital", self.config.starting_capital
        ) or self.config.starting_capital)

    # ─────────────────────────────────────────────────────────────────────
    # SPOT BAR COLLECTION
    # ─────────────────────────────────────────────────────────────────────

    def _run_spot_cycle(self) -> None:
        """
        Fetch and store today's 1-minute NIFTY candles.
        Called every spot_bar_interval_sec (60s) independently of the main cycle.
        """
        if not self._market_open():
            return
        try:
            candles = self.client.get_intraday_candles(
                "NSE_INDEX|Nifty 50", "1minute"
            )
            if not candles:
                return

            trading_date = today_ist().isoformat()
            rows = []

            for c in candles:
                if len(c) < 5:
                    continue
                try:
                    from core import parse_ist_timestamp
                    ts_raw = (
                        str(c[0])
                        .replace("Z", "")
                        .replace("+05:30", "")
                        .replace("+0530", "")
                    )
                    ts = datetime.fromisoformat(ts_raw)
                    if not (dtime(9, 15) <= ts.time() <= dtime(15, 29)):
                        continue
                    ts_clean = ts.strftime("%H:%M:%S")
                    rows.append((
                        trading_date, ts_clean, 1,
                        float(c[1]), float(c[2]),
                        float(c[3]), float(c[4]),
                        int(c[5]) if len(c) > 5 else 0,
                        "upstox_intraday",
                    ))
                except Exception as _te:
                    self.logger.debug(f"Spot bar parse error: {_te} raw={c[0]}")

            if rows:
                try:
                    self.db.executemany(
                        "INSERT OR REPLACE INTO intraday_candles "
                        "(trading_date, candle_time, interval_min, "
                        "open, high, low, close, volume, source) "
                        "VALUES (?,?,?,?,?,?,?,?,?)",
                        rows,
                    )
                    self.logger.debug(
                        f"Spot cycle stored {len(rows)} bars for {trading_date}"
                    )
                except Exception as e:
                    self.logger.warning(f"Spot bar insert error: {e}")

        except Exception as e:
            self.logger.warning(f"Spot cycle error: {e}")

    # ─────────────────────────────────────────────────────────────────────
    # CALIBRATION
    # ─────────────────────────────────────────────────────────────────────

    def _run_calibration_cycle(
        self, force: bool = False, schedule: str = "daily"
    ) -> None:
        """
        Run calibration cycle.
        force=True: run regardless of market hours (startup, EOD).
        """
        if not force and not self._market_open():
            return
        try:
            cal = self.cal_engine.run(schedule=schedule)
            if cal:
                # Update regime engine with new calibration
                self.regime_engine.calibrator._state = cal
                self.regime_engine.classifier.cal    = cal
                self.logger.info(
                    f"Calibration updated: tier={cal.calibration_tier} "
                    f"vrp_sell={cal.vrp_sell_threshold:.2f}pp"
                )
        except Exception as e:
            self.logger.error(f"Calibration cycle error: {e}", exc_info=True)

    # ─────────────────────────────────────────────────────────────────────
    # MAIN CYCLE
    # ─────────────────────────────────────────────────────────────────────

    def run_one_cycle(self) -> None:
        """
        Execute one complete trading cycle.
        Called every regime_calc_interval_sec (default 45s).
        """
        # Ctrl+C / SIGTERM only flips running=False; bail before open/close
        # so a manual stop cannot still trade while shutdown saves state.
        if not self.running:
            return

        # v65m7q / #6: mark alive for watchdog; phase-time slow cycles.
        _cyc_t0 = time_module.monotonic()
        self._cycle_in_progress = True
        self._cycle_started_mono = _cyc_t0
        _cyc_phase = "start"
        current_time = now_ist().time()

        try:
            # ── Step 1: Reset if new day ──────────────────────────────────────
            _cyc_phase = "day_reset"
            self._reset_daily_state_if_new_day()
            self.market_engine.reset_if_new_day()

            # ── Step 2: Market data cycle ─────────────────────────────────────
            _cyc_phase = "market_data"
            signals = self.market_engine.run_cycle()

            # ── Step 3: Regime classification ────────────────────────────────
            _cyc_phase = "regime"
            try:
                regime_snapshot = self.regime_engine.process_signals(signals)
                signals = merge_regime_into_signals(signals, regime_snapshot)
            except Exception as e:
                self.logger.error(f"Regime engine error: {e}", exc_info=True)
                # Continue without regime — signals will have None for regime fields

            # ── Step 3b: TapeState WHEN-layer (additive; fail-open NEUTRAL)
            _cyc_phase = "tape_state"
            try:
                signals = self.tape_state_engine.update(
                    signals, self.market_engine.state
                )
            except Exception as e:
                self.logger.debug(f"TapeState engine error: {e}")
        except Exception:
            _elapsed = time_module.monotonic() - _cyc_t0
            if _elapsed >= 60.0:
                self.logger.warning(
                    f"CYCLE_SLOW {_elapsed:.0f}s phase={_cyc_phase} (aborted)"
                )
            self._cycle_in_progress = False
            raise

        # Stop requested while data/regime ran — do not monitor or enter.
        if not self.running:
            self.logger.info(
                "Stop requested mid-cycle — skipping monitor/entry/exit; "
                "shutdown will save state and leave the book as-is "
                "(unless stop-file flatten or past square-off deadline)."
            )
            self._cycle_in_progress = False
            return

        # ── Step 4: Update cycle log + market snapshot with regime outputs ─
        _cyc_phase = "cycle_log"
        try:
            latest_cycle = self.db.query_one(
                "SELECT cycle_id FROM cycle_log "
                "WHERE trading_date=? ORDER BY cycle_id DESC LIMIT 1",
                (today_ist().isoformat(),),
            )
            if latest_cycle and signals.get("final_regime"):
                _regime_fields = {
                    "vol_regime":        signals.get("vol_regime"),
                    "price_regime":      signals.get("price_regime"),
                    "positioning_regime":signals.get("positioning_regime"),
                    "confidence_level":  signals.get("confidence_level"),
                    "confidence_score":  signals.get("confidence_score"),
                    "final_regime":      signals.get("final_regime"),
                    "final_regime_notes":signals.get("final_regime_notes"),
                    "size_multiplier":   signals.get("size_multiplier"),
                    "block_new_entries": int(bool(signals.get("block_new_entries", False))),
                    "no_trade_reason":   (
                        signals.get("final_regime_notes")
                        if signals.get("final_regime") in ("NO_TRADE", "ABORT")
                        else None
                    ),
                    "tape_state":        signals.get("tape_state"),
                    "tape_state_reason": signals.get("tape_state_reason"),
                    "tape_side":         signals.get("tape_side"),
                    "tape_dwell_min":    signals.get("tape_dwell_min"),
                    "tape_allow_entry":  (
                        int(bool(signals.get("tape_allow_entry")))
                        if signals.get("tape_allow_entry") is not None else None
                    ),
                    "tape_force_flat":   (
                        int(bool(signals.get("tape_force_flat")))
                        if signals.get("tape_force_flat") is not None else None
                    ),
                }
                self.db.update(
                    "cycle_log",
                    _regime_fields,
                    {"cycle_id": latest_cycle["cycle_id"]},
                )
            # market_snapshots is written in data_engine.run_cycle BEFORE
            # regime enrichment, so every live row historically had NULL
            # regimes (1486/1486 on 21-Sep). Patch the latest row now.
            if signals.get("final_regime"):
                latest_snap = self.db.query_one(
                    "SELECT id FROM market_snapshots "
                    "WHERE date=? ORDER BY id DESC LIMIT 1",
                    (today_ist().isoformat(),),
                )
                if latest_snap:
                    self.db.update(
                        "market_snapshots",
                        {
                            "vol_regime":         signals.get("vol_regime"),
                            "price_regime":       signals.get("price_regime"),
                            "positioning_regime": signals.get("positioning_regime"),
                            "final_regime":       signals.get("final_regime"),
                            "confidence_level":   signals.get("confidence_level"),
                        },
                        {"id": latest_snap["id"]},
                    )
        except Exception as _cle:
            self.logger.debug(f"Cycle log regime update error: {_cle}")

        _board_raw = ""
        _board_said = ""
        try:
            # ── Step 5-8: guarded against the watchdog's flatten ──────────────
            # Monitoring, the hard-exit sweep and any new entry run under the
            # flatten lock, so the watchdog can never be exiting the same leg at
            # the same moment: two live orders on one leg is the failure mode
            # every other part of this path exists to prevent.
            _cyc_phase = "monitor_entry"
            # Re-check: Ctrl+C may arrive during cycle_log DB writes above.
            if not self.running:
                self.logger.info(
                    "Stop requested before monitor/entry — no open/close this cycle."
                )
            else:
                with self._flatten_gate() as acting:
                    # ── Step 5: Monitor open positions ──────────────────────
                    # IMPORTANT: positions are ALWAYS monitored regardless of
                    # regime. ABORT only blocks new entries — never closes
                    # existing positions (unless stop already requested).
                    if acting and self.running:
                        self.execution_engine.monitor_all_positions(signals)

                        # ── Step 6: Hard exit sweep ─────────────────────────
                        self.execution_engine.perform_hard_exit_sweep()

                    # ── Step 7: Daily loss halt check ───────────────────────
                    # The halt action takes the flatten lock re-entrantly, so a
                    # flatten started here is serialised with the cycle exactly
                    # like the sweep.
                    if self.running:
                        self.check_daily_loss_halt()

                    # ── Step 8: Strategy decision and entry ─────────────────
                    try:
                        _late_cut = datetime.strptime(
                            str(getattr(
                                self.config, "momentum_late_window_end", "14:57"
                            )),
                            "%H:%M",
                        ).time()
                    except Exception:
                        _late_cut = dtime(14, 57)
                    try:
                        _entry_cut = getattr(
                            self.config, "trading_window_last_entry", dtime(14, 50)
                        )
                    except Exception:
                        _entry_cut = dtime(14, 50)
                    if bool(getattr(self.config, "momentum_late_enabled", True)) and \
                            bool(getattr(self.config, "momentum_enabled", True)):
                        _entry_cut = max(_entry_cut, _late_cut)

                    # v58: always call decide() in the clock window under the
                    # flatten lock. ABORT / block_new_entries / None regime /
                    # feed_stale are hard-gate refusals inside decide().
                    # v61 / P59-14: honor allow_same_cycle_reentry.
                    _closed_cycle = bool(
                        self.market_engine.state.pop("_closed_this_cycle", False)
                    )
                    _same_ok = bool(
                        getattr(self.config, "allow_same_cycle_reentry", True)
                    )
                    entry_possible = (
                        self.running and
                        acting and
                        current_time >= dtime(9, 30) and
                        current_time <= _entry_cut and
                        not self.market_engine.state.get("daily_halted") and
                        bool(signals.get("or_computed", False)) and
                        (_same_ok or not _closed_cycle)
                    )

                    if not entry_possible:
                        if current_time < dtime(9, 30):
                            _board_said = "Opening range forming (before 09:30)"
                        elif current_time > _entry_cut:
                            _board_said = "Entry window closed for today"
                        elif self.market_engine.state.get("daily_halted"):
                            _board_said = "Day halted - no new trades"
                        elif not bool(signals.get("or_computed", False)):
                            _board_said = "Opening range not computed yet"
                        else:
                            _board_said = "No new entry this cycle"
                    if entry_possible:
                        try:
                            if self._feed_stale:
                                signals = dict(signals)
                                signals["_feed_stale"] = True
                            decision = self.strategy_engine.decide(signals)
                            _board_raw = str(decision.get("reason") or "")
                            _board_said = explain_reason(_board_raw)
                            if (
                                decision.get("action") == "ENTER"
                                and not self._feed_stale
                                and self.running
                            ):
                                _sn = str(
                                    decision.get("strategy_name")
                                    or (decision.get("params") or {}).get(
                                        "strategy_name") or "trade"
                                )
                                _pid = self.execution_engine.process_entry_decision(
                                    decision, signals
                                )
                                if _pid:
                                    _board_said = f"ENTERED {_sn}"
                                else:
                                    _blk = getattr(
                                        self.execution_engine,
                                        "last_entry_block", None,
                                    )
                                    _board_raw = f"{_board_raw}|exec:{_blk or ''}"
                                    if str(_blk or "").startswith(
                                        "long_only_credit_not_tradeable"
                                    ):
                                        _board_said = (
                                            f"Credit setup ({_sn}) - skipped, "
                                            f"long-only mode"
                                        )
                                    else:
                                        _board_said = (
                                            f"Wanted {_sn} - refused: "
                                            f"{explain_reason(_blk) if _blk else 'not filled'}"
                                        )
                            elif (
                                decision.get("action") == "ENTER"
                                and self._feed_stale
                            ):
                                self.logger.info(
                                    "ENTER refused this cycle: trading feed is "
                                    "stale (watchdog)"
                                )
                        except Exception as e:
                            self.logger.error(
                                f"Strategy/entry error: {e}", exc_info=True
                            )

            # ── Step 9: Update cycle log with P&L ────────────────────────
            _cyc_phase = "footer"
            total_pnl = self.compute_total_daily_pnl()
            try:
                latest_cycle = self.db.query_one(
                    "SELECT cycle_id FROM cycle_log "
                    "WHERE trading_date=? ORDER BY cycle_id DESC LIMIT 1",
                    (today_ist().isoformat(),),
                )
                if latest_cycle:
                    self.db.update(
                        "cycle_log",
                        {"daily_pnl_net": total_pnl},
                        {"cycle_id": latest_cycle["cycle_id"]},
                    )
            except Exception as _ple:
                self.logger.debug(f"Cycle log P&L update error: {_ple}")

            # ── Step 10: Print cycle footer ───────────────────────────────
            _atm_iv_none = self.market_engine.state.get("_atm_iv_none_cycles", 0)
            _vrp_none = self.market_engine.state.get("_vrp_none_cycles", 0)
            if _atm_iv_none >= 3:
                self.logger.critical(
                    f"SIGNAL HEALTH: ATM IV None for {_atm_iv_none} cycles — "
                    f"VRP computation degraded"
                )
            if _vrp_none >= 3:
                self.logger.critical(
                    f"SIGNAL HEALTH: VRP None for {_vrp_none} cycles — "
                    f"vol regime defaulting to NEUTRAL"
                )
            self._print_cycle_footer(signals, total_pnl)

            # ── Step 10b: Live readings board (display only) ──────────────
            self._record_readings(signals, total_pnl, _board_raw, _board_said)

            # ── Step 11: Per-trade console report (v7) ────────────────────
            self._print_trade_report()

            self.loop_count += 1

            # ── Step 12: Telegram trade updates (v8) ──────────────────────
            self._telegram_after_cycle(signals, total_pnl)

            _cyc_elapsed = time_module.monotonic() - _cyc_t0
            if _cyc_elapsed >= 60.0:
                self.logger.warning(
                    f"CYCLE_SLOW {_cyc_elapsed:.0f}s phase={_cyc_phase} "
                    f"(feed_stale={bool(getattr(self, '_feed_stale', False))})"
                )
        finally:
            self._cycle_in_progress = False
            self._last_cycle_ok_mono = time_module.monotonic()
            self._last_cycle_ok_at = now_ist()

    def _long_calendar_blocker(self, signals: dict) -> str:
        """Board text when the expiry calendar alone rules out a long today
        (DTE below MOMENTUM_MIN_DTE; there is no upper cap). A sell-side
        stand-aside can return before the momentum gate runs and hide it.
        Display only.
        """
        cfg = self.config
        if not bool(getattr(cfg, "long_only_mode", False)):
            return ""
        try:
            dte = int(signals.get("actual_dte"))
        except (TypeError, ValueError):
            return ""
        lo = int(getattr(cfg, "momentum_min_dte", 0))
        if dte < lo:
            return f"No longs today - expiry too close (DTE {dte} < min {lo})"
        return ""

    def _record_readings(
        self, signals: dict, total_pnl: float, raw: str, said: str
    ) -> None:
        """Feed the live readings board. Never raises."""
        board = getattr(self, "readings_board", None)
        if board is None or not board.enabled:
            return
        try:
            pos_txt = ""
            open_rows = self.execution_engine._get_open_positions(
                today_ist().isoformat()
            ) or []
            if open_rows:
                parts = []
                for p in open_rows:
                    # Show the actual fill (legs), not the planned price that
                    # positions.entry_credit holds (11-25: 221.3 vs 222.58).
                    _px = abs(float(p.get("entry_credit") or 0.0))
                    try:
                        _legs = self.execution_engine._get_position_legs(
                            str(p.get("position_id"))
                        ) or []
                        _net = sum(
                            float(l.get("entry_price") or 0.0)
                            * (1 if str(l.get("action")) == "SELL" else -1)
                            for l in _legs
                        )
                        if _legs and _net:
                            _px = abs(_net)
                    except Exception:
                        pass
                    parts.append(
                        f"{p.get('strategy_name')} x{p.get('final_lots')} lots "
                        f"in {str(p.get('entry_time') or '')[11:16]} @ {_px:.1f}"
                    )
                pos_txt = "; ".join(parts) + (
                    f"  (open P&L Rs {self.compute_unrealized_pnl():,.0f})"
                )
                if not said or not said.startswith(("ENTERED", "Wanted")):
                    said = f"Holding {open_rows[0].get('strategy_name')} - managing exit"
            elif not str(said or "").startswith(("ENTERED", "Wanted")):
                said = self._long_calendar_blocker(signals) or said
            board.record(
                now_ist(), signals, raw, said, pos_txt, total_pnl,
                session=self._session_trend_inputs(signals),
            )
        except Exception as e:
            self.logger.debug(f"readings board error: {e}")

    def _session_trend_inputs(self, signals: dict) -> dict:
        """Day open, session TWAP and opening VIX for the board's Day trend.

        Read from today's stored 1-minute candles (so a mid-morning start
        still sees the true 09:15 open). Queried once a minute; opening VIX
        (average before 09:45) is fixed once known. Display only.
        """
        now = now_ist()
        day = today_ist().isoformat()
        cache = getattr(self, "_session_trend_cache", None)
        if not isinstance(cache, dict) or cache.get("day") != day:
            cache = {"day": day, "minute": None, "open": None,
                     "twap": None, "vix": None}
            self._session_trend_cache = cache
        minute = now.strftime("%H:%M")
        if cache["minute"] != minute:
            cache["minute"] = minute
            try:
                rows = self.db.query(
                    "SELECT candle_time, open, close FROM intraday_candles "
                    "WHERE trading_date=? AND interval_min=1 "
                    "AND candle_time >= '09:15' ORDER BY candle_time",
                    (day,),
                ) or []
                closes = [float(r["close"]) for r in rows
                          if r.get("close") is not None]
                if rows and rows[0].get("open") is not None:
                    cache["open"] = float(rows[0]["open"])
                if closes:
                    cache["twap"] = sum(closes) / len(closes)
            except Exception:
                pass
            if cache["vix"] is None and minute >= "09:45":
                try:
                    r = self.db.query_one(
                        "SELECT AVG(vix) AS v FROM market_snapshots "
                        "WHERE date=? AND time < '09:45' AND vix > 0",
                        (day,),
                    )
                    if r and r.get("v"):
                        cache["vix"] = float(r["v"])
                except Exception:
                    pass
        vix = cache["vix"] or signals.get("vix") or signals.get(
            "prev_day_vix_close")
        twap = cache["twap"] or signals.get("spot")
        return {"open": cache["open"] or signals.get("day_open_spot"),
                "twap": twap, "vix": vix}

    def _print_cycle_footer(self, signals: dict, total_pnl: float) -> None:
        """Print concise cycle summary to console."""
        open_positions = self.execution_engine._get_open_positions()
        print_section("CYCLE SUMMARY")
        print_kv_table({
            "Cycle #":            self.loop_count,
            "Time":               now_ist().strftime("%H:%M:%S"),
            "Open Positions":     len(open_positions),
            "Realized P&L (Rs)":  f"{self.market_engine.state.get('daily_pnl', 0):,.0f}",
            "Unrealized P&L (Rs)":f"{self.compute_unrealized_pnl():,.0f}",
            "Total P&L (Rs)":     f"{total_pnl:,.0f}",
            "Capital (Rs)":       f"{self.market_engine.state.get('current_capital', 0):,.0f}",
            "Daily Halted":       bool(self.market_engine.state.get("daily_halted")),
            "Block New Entries":  bool(signals.get("block_new_entries")),
            "Entries Today":      self.market_engine.state.get("entry_count", 0),
            "Consec. Stops":      self.market_engine.state.get("consecutive_stops", 0),
            "Vol Regime":         signals.get("vol_regime", "N/A"),
            "Price Regime":       signals.get("price_regime", "N/A"),
            "Final Regime":       signals.get("final_regime", "N/A"),
            "Confidence":         signals.get("confidence_level", "N/A"),
            "Size Multiplier":    signals.get("size_multiplier", 0),
            "VIX":                signals.get("vix", "N/A"),
            "VRP Smoothed":       f"{signals.get('vrp_smoothed', 0):.2f}pp"
                                  if signals.get("vrp_smoothed") else "N/A",
            "IV Behavior":        signals.get("iv_behavior", "N/A"),
            "Day Move Used":      f"{signals.get('day_move_used_pct', 0):.1f}%",
            "Cal Tier":           signals.get("calibration_tier", 0),
        })
        print()

    def _print_trade_report(self, title: Optional[str] = None) -> None:
        """v7: print the lifecycle block for every trade of the session.

        One block per trade, in the operator's fixed format: entry legs and
        their fills, exit legs (or the current liquidation mark while the
        trade is still in progress), position status, cash committed and net
        profit. The numbers are read out of the book, so the console and the
        database cannot tell two different stories about the same trade.

        Reporting is never allowed to become a trading failure: anything that
        goes wrong is logged and the cycle carries on.
        """
        try:
            self.trade_reporter.report_cycle(
                trading_date=today_ist().isoformat(),
                chain=self.market_engine.last_chain,
                as_of=now_ist(),
                title=title,
            )
        except Exception as e:
            self.logger.debug(f"trade report error: {e}")

    # ─────────────────────────────────────────────────────────────────────
    # v8: TELEGRAM LIFECYCLE UPDATES
    # ─────────────────────────────────────────────────────────────────────

    def _telegram_snapshot(self, signals: Optional[dict] = None,
                           total_pnl: Optional[float] = None) -> dict:
        """What an update may say, taken from the engine's own state.

        Anything not supplied here is read back out of the book by the
        reporter, so a message composed before the first cycle - or after the
        database has been reopened by a tool - still says something true.
        Building it costs queries, which is why every caller either needs it
        (a start, a stop, an event) or hands the reporter a callable that is
        only invoked when an update is actually due.
        """
        try:
            sig = signals if signals is not None else self._last_signals
            return self.telegram.session_snapshot(
                state=self.market_engine.state,
                signals=sig,
                cycles=self.loop_count,
                started_at=self._started_at,
                start_mode=self._start_mode,
                unrealized_pnl=self.compute_unrealized_pnl(),
                total_pnl=(
                    total_pnl if total_pnl is not None
                    else self.compute_total_daily_pnl()
                ),
                chain=self.market_engine.last_chain,
            )
        except Exception as e:
            self.logger.debug(f"telegram snapshot error: {e}")
            return {}

    def _telegram_after_cycle(self, signals: dict, total_pnl: float) -> None:
        """Requirements 3 and 4: one message per trade placed, one per close.

        The reporter reads the book and works out what changed, which is why
        this is safe to call unconditionally at the end of a cycle: a trade
        closed by the hard-exit sweep, by a halt flatten or by the watchdog is
        in the same table as one closed by the normal exit ladder, and gets
        reported exactly once either way.
        """
        try:
            self._last_signals = dict(signals or {})
            self.telegram.sync_trades(
                lambda: self._telegram_snapshot(signals, total_pnl)
            )
        except Exception as e:
            self.logger.debug(f"telegram trade update error: {e}")

    def _telegram_heartbeat(self) -> None:
        """Requirement 2: one message every TELEGRAM_HEARTBEAT_MIN minutes.

        Called at the top of every loop iteration, including the holiday and
        pre-market branches: the operator asked to hear from a running engine,
        not only from a trading one. When it is not due this is a single
        monotonic comparison - no snapshot, no query, no message.
        """
        try:
            self.telegram.heartbeat_if_due(lambda: self._telegram_snapshot())
        except Exception as e:
            self.logger.debug(f"telegram heartbeat error: {e}")

    def _telegram_stop_reason(self) -> str:
        """Why the engine stopped, for the message that says it stopped."""
        if self._eod_done:
            return "end of day"
        signum = self._signal_received
        if signum is not None:
            try:
                name = signal.Signals(signum).name
            except Exception:
                name = str(signum)
            return f"signal {name}" + (" (Ctrl+C)" if name == "SIGINT" else "")
        if not self.running:
            return "engine stopped"
        return "main loop ended"

    def _telegram_notify_stopped(self, reason: Optional[str] = None) -> None:
        """Requirement 5: one message when the engine stops, at most once.

        Every exit path funnels through here - the end-of-day break, Ctrl+C,
        SIGTERM and a fatal error - and the reporter latches, so a stop that
        was already announced is not announced twice.
        """
        try:
            self.telegram.notify_stopped(
                self._telegram_snapshot(),
                reason=reason or self._telegram_stop_reason(),
            )
        except Exception as e:
            self.logger.debug(f"telegram stop update error: {e}")

    def _check_order_route(self, when: str = "periodic") -> bool:
        """Live only: will Upstox accept an order from this machine now?

        2026-11-27, 12-03 and 12-08 every live entry was refused with
        UDAPI1154 because a VPN tunnel sent orders from the wrong IP, and
        nobody was told. This compares the outbound IP with the registered
        one, holds new entries while it is wrong (so the day's retries are
        not burned on orders that cannot be placed) and pages on every
        change of state. Fails open when the IP cannot be read.
        """
        if self.replay_mode or self.config.paper_trade_mode:
            return True
        ee = self.execution_engine
        learned = str(getattr(ee, "registered_static_ip", "") or "")
        try:
            ok, public_ip, detail = check_order_route_ip(learned)
        except Exception as e:
            self.logger.debug(f"order-route check error: {e}")
            return self._route_ok
        was_ok = self._route_ok and not getattr(ee, "order_route_block", None)
        if ok:
            if not was_ok:
                self.logger.warning(
                    f"ORDER ROUTE RESTORED ({when}): {detail} — "
                    f"new entries allowed again"
                )
                self.telegram.send(
                    f"✅ Order route restored: orders now leave from "
                    f"{public_ip}. New entries are allowed again."
                )
            else:
                self.logger.info(f"Order route OK ({when}): {detail}")
            ee.order_route_block = None
            self._route_ok = True
            return True
        ee.order_route_block = f"static_ip_mismatch_{public_ip}"
        if was_ok:
            self.logger.critical(
                f"ORDER ROUTE BLOCKED ({when}): {detail}. Upstox will refuse "
                f"every order (UDAPI1154). New entries are held until fixed. "
                f"Disconnect the VPN/proxy on this server."
            )
            self.telegram.send(
                "🚨 ORDERS WILL BE REJECTED BY UPSTOX\n"
                f"This server is sending traffic from {public_ip}, not the "
                f"static IP registered with Upstox ({detail}).\n"
                "Disconnect the VPN (Proton VPN) on the trading server. "
                "New entries are on hold and resume by themselves once the "
                "route is fixed."
            )
        self._route_ok = False
        return False

    def _telegram_notify_start_failed(self, reason: str) -> None:
        """A start that never reached the loop still gets one message.

        These paths return before the loop's finally block, so they close the
        sender thread themselves: without that, the process would exit with
        the message still queued and the operator would see nothing at all.
        """
        try:
            self.telegram.notify_start_failed(reason, self._telegram_snapshot())
        except Exception as e:
            self.logger.debug(f"telegram start-failure update error: {e}")
        try:
            self.telegram.close(timeout=5.0)
        except Exception:
            pass

    # ─────────────────────────────────────────────────────────────────────
    # DAILY SUMMARY
    # ─────────────────────────────────────────────────────────────────────

    def generate_daily_summary(self) -> dict:
        """
        Generate and persist the end-of-day summary.
        Called after market close.
        """
        trading_date = today_ist().isoformat()
        state        = self.market_engine.state

        trades = self.db.query(
            "SELECT * FROM trade_entries WHERE trading_date=?",
            (trading_date,),
        )
        exits = self.db.query(
            "SELECT te.* FROM trade_exits te "
            "JOIN positions p ON te.position_id=p.position_id "
            "WHERE p.trading_date=?",
            (trading_date,),
        )
        cycle_rows = self.db.query(
            "SELECT * FROM cycle_log WHERE trading_date=? ORDER BY cycle_id",
            (trading_date,),
        )
        decisions = self.db.query(
            "SELECT * FROM strategy_decisions WHERE trading_date=?",
            (trading_date,),
        )

        # Performance metrics
        trades_attempted = len(decisions)
        trades_executed  = len(trades)
        trades_won       = sum(1 for e in exits if e.get("result") == "WIN")
        trades_lost      = sum(1 for e in exits if e.get("result") == "LOSS")
        win_rate_pct     = (trades_won / len(exits) * 100.0) if exits else 0.0

        gross_pnl_rs  = sum(float(e.get("gross_pnl_rupees") or 0) for e in exits)
        total_costs_rs = sum(float(e.get("total_costs_rupees") or 0) for e in exits)
        net_pnl_rs    = sum(float(e.get("net_pnl_rupees") or 0) for e in exits)

        capital_start = self._get_capital_at_day_start()
        capital_end   = float(state.get("current_capital", self.config.starting_capital) or 0)
        net_pnl_pct   = (net_pnl_rs / capital_start * 100.0) if capital_start else 0.0

        # Market data from cycle log
        spots = [c["spot"] for c in cycle_rows if c.get("spot") is not None]
        vixs  = [c["vix"]  for c in cycle_rows if c.get("vix")  is not None]
        vrps  = [c.get("vrp_smoothed") or c.get("vrp_raw")
                 for c in cycle_rows
                 if (c.get("vrp_smoothed") or c.get("vrp_raw")) is not None]
        pnl_series = [c["daily_pnl_net"] for c in cycle_rows
                      if c.get("daily_pnl_net") is not None]

        # Strategies and no-trade reasons
        strategies_used: dict = {}
        for t in trades:
            strategies_used[t["strategy_name"]] = \
                strategies_used.get(t["strategy_name"], 0) + 1

        no_trade_reasons: dict = {}
        for d in decisions:
            if d.get("action") == "NO_TRADE":
                r = d.get("reason") or "unknown"
                no_trade_reasons[r] = no_trade_reasons.get(r, 0) + 1

        # Performance metrics
        avg_hold = (
            sum(float(e.get("hold_minutes") or 0) for e in exits) / len(exits)
        ) if exits else 0.0
        avg_credit = (
            sum(float(t.get("entry_credit") or 0) for t in trades) / len(trades)
        ) if trades else 0.0
        avg_vrp_entry = (
            sum(float(t.get("entry_vrp_smoothed") or t.get("entry_vrp") or 0)
                for t in trades) / len(trades)
        ) if trades else 0.0

        gross_wins   = sum(float(e.get("net_pnl_rupees") or 0)
                           for e in exits if (e.get("net_pnl_rupees") or 0) > 0)
        gross_losses = abs(sum(float(e.get("net_pnl_rupees") or 0)
                               for e in exits if (e.get("net_pnl_rupees") or 0) < 0))
        profit_factor = (
            round(gross_wins / gross_losses, 3) if gross_losses > 0
            else (None if gross_wins > 0 else 0.0)
        )

        max_concurrent = max(
            (int(c.get("open_positions") or 0) for c in cycle_rows), default=0
        )
        stops_fired = sum(
            1 for e in exits if e.get("exit_reason") == "CLOSE_STOP"
        )

        # Max drawdown from P&L series
        max_drawdown = 0.0
        if len(pnl_series) >= 2:
            peak = pnl_series[0]
            for val in pnl_series:
                if val > peak:
                    peak = val
                dd = peak - val
                if dd > max_drawdown:
                    max_drawdown = dd

        # Dominant regime
        dominant_regime = self._get_dominant_regime(cycle_rows)

        # Dominant vol/price regimes
        vol_counts: dict   = {}
        price_counts: dict = {}
        for c in cycle_rows:
            vr = c.get("vol_regime")
            pr = c.get("price_regime")
            if vr:
                vol_counts[vr]   = vol_counts.get(vr, 0) + 1
            if pr:
                price_counts[pr] = price_counts.get(pr, 0) + 1

        dominant_vol_regime   = max(vol_counts,   key=lambda k: vol_counts[k])   if vol_counts   else None
        dominant_price_regime = max(price_counts, key=lambda k: price_counts[k]) if price_counts else None

        # Phantom trade stats
        phantom_count_row = self.db.query_one(
            "SELECT COUNT(*) as total, "
            "SUM(would_have_been_profitable) as would_have_won "
            "FROM phantom_trades WHERE trading_date=?",
            (trading_date,),
        )
        phantom_blocked   = int(phantom_count_row["total"] or 0) if phantom_count_row else 0
        phantom_would_win = int(phantom_count_row["would_have_won"] or 0) if phantom_count_row else 0

        # Regime accuracy
        acc_row = self.db.query_one(
            "SELECT AVG(score_value) as avg_score "
            "FROM regime_accuracy_scores WHERE trading_date=?",
            (trading_date,),
        )
        regime_accuracy = float(acc_row["avg_score"] or 0) if acc_row else None

        # Straddle ratio
        opening_straddle = float(state.get("_straddle_open_for_summary") or 0)
        realized_move    = 0.0
        straddle_ratio   = 0.0
        if spots and len(spots) >= 2:
            realized_move = abs(spots[-1] - spots[0])
            if opening_straddle > 0:
                straddle_ratio = round(opening_straddle / realized_move, 3) \
                    if realized_move > 0 else 0.0

        summary = {
            "trading_date":           trading_date,
            "day_label":              state.get("day_label"),
            "trades_attempted":       trades_attempted,
            "trades_executed":        trades_executed,
            "trades_won":             trades_won,
            "trades_lost":            trades_lost,
            "win_rate_pct":           round(win_rate_pct, 1),
            "gross_pnl_rupees":       round(gross_pnl_rs, 2),
            "total_costs_rupees":     round(total_costs_rs, 2),
            "net_pnl_rupees":         round(net_pnl_rs, 2),
            "net_pnl_pct_capital":    round(net_pnl_pct, 3),
            "max_intraday_drawdown":  round(max_drawdown, 2),
            "max_concurrent_positions": max_concurrent,
            "stops_fired":            stops_fired,
            "daily_halt_triggered":   1 if state.get("daily_halted") else 0,
            "vix_open":               vixs[0]  if vixs  else None,
            "vix_close":              vixs[-1] if vixs  else None,
            "vix_low":                min(vixs) if vixs else None,
            "vix_high":               max(vixs) if vixs else None,
            "nifty_open":             spots[0]  if spots else None,
            "nifty_close":            spots[-1] if spots else None,
            "nifty_low":              min(spots) if spots else None,
            "nifty_high":             max(spots) if spots else None,
            "or_width":               state.get("or_width"),
            "or_condition":           state.get("or_condition"),
            "vrp_mean":               round(sum(vrps) / len(vrps), 3) if vrps else None,
            "vrp_smoothed_mean":      round(sum(vrps) / len(vrps), 3) if vrps else None,
            "dominant_vol_regime":    dominant_vol_regime,
            "dominant_price_regime":  dominant_price_regime,
            "dominant_final_regime":  dominant_regime,
            "strategies_used_json":   json.dumps(strategies_used),
            "no_trade_reasons_json":  json.dumps(no_trade_reasons),
            "avg_hold_minutes":       round(avg_hold, 1),
            "avg_credit_pts":         round(avg_credit, 3),
            "avg_vrp_at_entry":       round(avg_vrp_entry, 3),
            "profit_factor":          profit_factor,
            "capital_start":          round(capital_start, 2),
            "capital_end":            round(capital_end, 2),
            "capital_change_pct":     round(
                (capital_end - capital_start) / capital_start * 100.0, 3
            ) if capital_start else 0.0,
            "event_day":              int(bool(ExpiryCalendar.is_event_day(today_ist()))),
            "event_name":             ExpiryCalendar.is_event_day(today_ist()),
            "opening_spot":           spots[0]  if spots else None,
            "closing_spot":           spots[-1] if spots else None,
            "day_range_points":       round(max(spots) - min(spots), 2) if spots else 0,
            "day_range_pct":          round(
                (max(spots) - min(spots)) / spots[0] * 100, 3
            ) if spots and spots[0] else 0,
            "opening_straddle":       opening_straddle,
            "realized_move":          round(realized_move, 2),
            "straddle_ratio":         straddle_ratio,
            "phantom_trades_blocked": phantom_blocked,
            "phantom_would_have_won": phantom_would_win,
            "regime_accuracy_score":  regime_accuracy,
            "created_at":             now_ist().isoformat(),
        }

        self.db.upsert(
            "daily_summary",
            {"trading_date": trading_date},
            {k: v for k, v in summary.items() if k != "trading_date"},
        )

        self._print_daily_summary(summary, no_trade_reasons, strategies_used)
        return summary

    def _get_dominant_regime(self, cycle_rows: list) -> str:
        """Return the most frequent final regime from today's cycle log."""
        if not cycle_rows:
            return "UNKNOWN"
        counts: dict = {}
        for c in cycle_rows:
            r = c.get("final_regime") or c.get("action_taken") or "UNKNOWN"
            if r not in ("SIGNAL_ONLY", "NO_TRADE", None):
                counts[r] = counts.get(r, 0) + 1
        if not counts:
            return "NO_TRADE"
        return max(counts, key=lambda k: counts[k])

    def _print_daily_summary(
        self,
        summary:          dict,
        no_trade_reasons: dict,
        strategies_used:  dict,
    ) -> None:
        """Print end-of-day summary to console."""
        print_section(
            f"END OF DAY SUMMARY — {summary['trading_date']} "
            f"({summary.get('day_label', '')})",
            char="#",
        )
        pf = summary.get("profit_factor")
        pf_display = f"{pf:.3f}" if pf is not None else "N/A"

        print_kv_table({
            "Trades Attempted":    summary["trades_attempted"],
            "Trades Executed":     summary["trades_executed"],
            "Won / Lost":          f"{summary['trades_won']} / {summary['trades_lost']}",
            "Win Rate":            f"{summary['win_rate_pct']:.1f}%",
            "Gross P&L (Rs)":      f"{summary['gross_pnl_rupees']:,.2f}",
            "Total Costs (Rs)":    f"{summary['total_costs_rupees']:,.2f}",
            "Net P&L (Rs)":        f"{summary['net_pnl_rupees']:,.2f}",
            "Net P&L (% capital)": f"{summary['net_pnl_pct_capital']:.3f}%",
            "Profit Factor":       pf_display,
            "Stops Fired":         summary["stops_fired"],
            "Max Concurrent":      summary["max_concurrent_positions"],
            "Max Drawdown (Rs)":   f"{summary['max_intraday_drawdown']:,.2f}",
            "Daily Halt":          bool(summary["daily_halt_triggered"]),
            "NIFTY Open/Close":    f"{summary.get('nifty_open')} / {summary.get('nifty_close')}",
            "NIFTY Range":         f"{summary.get('nifty_low')} - {summary.get('nifty_high')}",
            "VIX Open/Close":      f"{summary.get('vix_open')} / {summary.get('vix_close')}",
            "OR Condition/Width":  f"{summary.get('or_condition')} / {summary.get('or_width')}",
            "Mean VRP (pp)":       summary.get("vrp_mean"),
            "Avg Hold (min)":      f"{summary['avg_hold_minutes']:.1f}",
            "Opening Straddle":    f"{summary.get('opening_straddle', 0):.0f}pts",
            "Realized Move":       f"{summary.get('realized_move', 0):.0f}pts",
            "Straddle Ratio":      summary.get("straddle_ratio"),
            "Dominant Vol Regime": summary.get("dominant_vol_regime"),
            "Dominant Price Regime":summary.get("dominant_price_regime"),
            "Dominant Regime":     summary.get("dominant_final_regime"),
            "Phantom Blocked":     summary.get("phantom_trades_blocked", 0),
            "Phantom Would Win":   summary.get("phantom_would_have_won", 0),
            "Regime Accuracy":     summary.get("regime_accuracy_score"),
            "Capital Start → End": (
                f"Rs{summary['capital_start']:,.0f} → "
                f"Rs{summary['capital_end']:,.0f} "
                f"({summary['capital_change_pct']:.3f}%)"
            ),
            "Event Day":           f"{summary['event_day']} {summary.get('event_name', '')}",
        }, title="PERFORMANCE")

        if strategies_used:
            print("\n  Strategies used:")
            for k, v in strategies_used.items():
                print(f"    {k}: {v}")

        if no_trade_reasons:
            print("\n  Top no-trade reasons:")
            for k, v in sorted(no_trade_reasons.items(), key=lambda x: -x[1])[:10]:
                print(f"    [{v}x] {k}")

        print()
        self.logger.info(
            f"EOD SUMMARY: net_pnl=Rs{summary['net_pnl_rupees']:.2f} "
            f"win_rate={summary['win_rate_pct']:.1f}% "
            f"trades={summary['trades_executed']}"
        )

    def _checkpoint_primary(self, reason: str) -> None:
        """Copy WAL into the main .db while SQLite is idle.

        Used after the session's last write and again before process exit
        (the second call is a no-op). Replay scratch DBs are skipped.
        Never TRUNCATE and never from the signal handler.
        """
        if self.replay_mode:
            return
        if getattr(self, "_wal_checkpointed", False):
            return
        db = getattr(self, "db", None)
        if db is None or getattr(db, "_conn", None) is None:
            return
        try:
            result = db.checkpoint(mode="RESTART")
            busy = log = ckpt = None
            if result is not None:
                busy, log, ckpt = result
            self.logger.info(
                f"WAL checkpoint ({reason}): RESTART "
                f"busy={busy} log={log} checkpointed={ckpt}"
            )
            if busy:
                self.logger.warning(
                    f"WAL checkpoint ({reason}) busy=1 — some frames "
                    f"may still sit in the WAL; will retry before exit"
                )
                return
            self._wal_checkpointed = True
        except Exception as e:
            self.logger.error(
                f"WAL checkpoint ({reason}) failed: {e}", exc_info=True
            )

    # ─────────────────────────────────────────────────────────────────────
    # END OF DAY TASKS
    # ─────────────────────────────────────────────────────────────────────

    def perform_end_of_day_tasks(self) -> None:
        """
        Perform all end-of-day tasks after market close.
        Called once per day after 15:35.
        """
        if self._eod_done:
            return

        self.logger.info("Performing end-of-day tasks")
        trading_date = today_ist().isoformat()

        # ── Close any remaining open positions ────────────────────────────
        open_positions = self.execution_engine._get_open_positions()
        if open_positions:
            self.logger.info(
                f"EOD: closing {len(open_positions)} remaining position(s)"
            )
            self.execution_engine.close_all_positions("EOD_CLOSE", force=True)

        # ── v7: every trade of the day, one last time, in its final state ──
        # The per-cycle report ends when the loop ends; this is the copy that
        # stays on the screen next to the EOD summary, so the day can be read
        # trade by trade without opening the database.
        self._print_trade_report(title=f"END OF DAY TRADES - {trading_date}")

        # ── Run EOD calibration tasks ─────────────────────────────────────
        try:
            self.cal_engine.run_eod_tasks(trading_date)
        except Exception as e:
            self.logger.error(f"EOD calibration tasks error: {e}", exc_info=True)

        # ── Run weekly calibration on Sundays ─────────────────────────────
        if today_ist().weekday() == 6:  # Sunday
            try:
                self._run_calibration_cycle(force=True, schedule="weekly")
            except Exception as e:
                self.logger.error(f"Weekly calibration error: {e}", exc_info=True)

        # ── Generate daily summary ────────────────────────────────────────
        try:
            self.generate_daily_summary()
        except Exception as e:
            self.logger.error(f"Daily summary error (non-fatal): {e}", exc_info=True)

        self._eod_done = True
        self.logger.info("End-of-day tasks complete.")

        # ── v8 requirement 5, end-of-day path: the day's record ───────────
        # Sent last, after the daily summary is written, so the message can
        # carry today's close (labelled "today" rather than "previous day")
        # and every trade of the session in its final state. The loop's
        # finally block will find this latch already set and stay quiet.
        # The queue is flushed by the main loop's finally block, which always
        # runs after this one: stopping the sender thread here would leave the
        # rest of the process sending inline.
        self._telegram_notify_stopped(reason="end of day")
        self._checkpoint_primary("end of session")

    # ─────────────────────────────────────────────────────────────────────
    # GRACEFUL SHUTDOWN
    # ─────────────────────────────────────────────────────────────────────

    def perform_graceful_shutdown(self) -> None:
        """
        Perform graceful shutdown.
        v58: bot /stop (algo.stop) forces flatten of live OPEN book before exit.
        Otherwise saves session state and leaves same-day positions for resume
        (unless past square-off deadline).
        """
        if self._shutdown_done:
            return
        self._shutdown_done = True
        try:
            self._stop_watchdog()
        except Exception:
            pass
        self.logger.info("Graceful shutdown initiated.")

        open_positions = self.execution_engine._get_open_positions()
        force_flatten = bool(self._stop_request_flatten)
        try:
            pending_n = len(
                self.db.query(
                    "SELECT position_id FROM positions WHERE status='PENDING_ENTRY'"
                ) or []
            )
        except Exception:
            pending_n = 0
        if open_positions or (force_flatten and pending_n):
            deadline = getattr(self.config, "square_off_deadline", None)
            past_deadline = (
                isinstance(deadline, dtime)
                and now_ist().time() >= deadline
                and now_ist().time() <= dtime(15, 30)
            )
            if (
                (force_flatten or past_deadline)
                and not self.config.paper_trade_mode
            ):
                why = (
                    "STOP_REQUEST_FLATTEN"
                    if force_flatten
                    else "SHUTDOWN_AFTER_DEADLINE"
                )
                self.logger.critical(
                    f"Shutdown flatten ({why}): "
                    f"{len(open_positions or [])} open + {pending_n} PENDING."
                )
                self._alert(
                    "CRITICAL",
                    f"shutdown flattening open={len(open_positions or [])} "
                    f"pending={pending_n} ({why})",
                )
                try:
                    self.execution_engine.flatten_now(why)
                except Exception as e:
                    self.logger.critical(
                        f"shutdown flatten failed: {e} — positions remain at the "
                        f"broker, flatten by hand"
                    )
                    self._alert(
                        "CRITICAL",
                        f"SHUTDOWN FLATTEN FAILED: {e} — flatten by hand now",
                    )
            elif open_positions:
                self.logger.info(
                    f"Shutdown: {len(open_positions)} open position(s) will remain "
                    f"open. Engine will resume monitoring on next start."
                )
                if not self.config.paper_trade_mode:
                    self._alert(
                        "WARNING",
                        f"engine stopped holding {len(open_positions)} open "
                        f"position(s); restart before the square-off deadline or "
                        f"flatten manually",
                    )

        self.market_engine._save_session_state()
        # Clear stop request so a restart does not immediately re-flatten.
        try:
            if self._stop_file.exists():
                self._stop_file.unlink()
        except OSError:
            pass
        self.logger.info(
            f"Session state saved. "
            f"entry_count={self.market_engine.state.get('entry_count', 0)}, "
            f"daily_pnl={self.market_engine.state.get('daily_pnl', 0):.2f}, "
            f"open_positions={len(open_positions) if open_positions else 0}. "
            f"Restart engine to resume."
        )
        self.logger.info("Shutdown complete.")
        self._checkpoint_primary("graceful shutdown")
        # Do NOT close the DB here. run()'s finally block still needs it
        # for the Telegram stop snapshot / trade report (live 2026-10-01:
        # close-then-snapshot → 'NoneType' object has no attribute
        # 'execute'). finally closes after notify_stopped.

    # ─────────────────────────────────────────────────────────────────────
    # SLEEP HELPER
    # ─────────────────────────────────────────────────────────────────────

    def _sleep(self, seconds: float) -> None:
        """Sleep in short slices so Ctrl+C can end the wait without raising."""
        end = time_module.monotonic() + max(0.0, seconds)
        while self.running and time_module.monotonic() < end:
            # Clamp to >=0: between the while-check and sleep(), monotonic can
            # cross `end` and produce a tiny negative → ValueError that killed
            # the live loop (2026-10-01 10:21 FATAL sleep length must be
            # non-negative).
            remaining = end - time_module.monotonic()
            if remaining <= 0.0:
                break
            time_module.sleep(min(0.25, remaining))

    @contextlib.contextmanager
    def _flatten_gate(self):
        """Yield True when the flatten lock was acquired, False when it was not.

        Paper mode never takes the lock (the watchdog cannot act there), so the
        gate is a no-op and the trading path is byte-for-byte the behaviour it
        always had.
        """
        if self.config.paper_trade_mode:
            yield True
            return
        held = False
        try:
            held = self._flatten_lock.acquire(timeout=45)
        except Exception as e:
            self.logger.warning(f"flatten lock unavailable, proceeding: {e}")
            held = True
        if not held:
            self.logger.warning(
                "cycle skipped monitoring/sweep/entry: a flatten holds the lock"
            )
        try:
            yield bool(held)
        finally:
            if held:
                try:
                    self._flatten_lock.release()
                except Exception:
                    pass

    # ─────────────────────────────────────────────────────────────────────
    # v6: WATCHDOG — cycle liveness, feed degradation, square-off deadline
    # ─────────────────────────────────────────────────────────────────────

    def _start_watchdog(self) -> None:
        if not bool(getattr(self.config, "watchdog_enabled", True)):
            self.logger.info("watchdog disabled (WATCHDOG_ENABLED=False)")
            return
        if self._watchdog_thread is not None:
            return
        thread = threading.Thread(
            target=self._watchdog_loop, name="v6-watchdog", daemon=True
        )
        self._watchdog_thread = thread
        thread.start()
        self.logger.info(
            f"watchdog armed: poll={self._watchdog_poll():.0f}s "
            f"square_off_deadline={self.config.square_off_deadline:%H:%M} "
            f"feed_degrade={self._watchdog_sec('feed_degrade_sec', 45):.0f}s "
            f"feed_force_exit={self._watchdog_sec('feed_force_exit_sec', 120):.0f}s"
            + (" [paper mode: logs only]" if self.config.paper_trade_mode else "")
        )

    def _stop_watchdog(self) -> None:
        try:
            self._watchdog_stop.set()
        except Exception:
            pass

    def _watchdog_poll(self) -> float:
        return min(max(float(getattr(self.config, "watchdog_poll_sec", 5.0) or 5.0), 1.0), 60.0)

    def _watchdog_sec(self, key: str, default: float) -> float:
        try:
            return float(getattr(self.config, key, default) or 0.0)
        except (TypeError, ValueError):
            return float(default)

    def _watchdog_flatten(self, reason: str, min_gap_sec: float = 60.0) -> None:
        """Flatten from the watchdog, at most once per min_gap_sec.

        Skipped when the main loop already holds the flatten lock: two
        concurrent exit ladders on the same leg is exactly the double-order
        failure this whole path exists to avoid.
        """
        now_mono = time_module.monotonic()
        if now_mono < self._watchdog_next_flatten:
            return
        if not self._flatten_lock.acquire(blocking=False):
            self.logger.warning("watchdog flatten skipped: a flatten is running")
            return
        try:
            self._watchdog_next_flatten = now_mono + min_gap_sec
            self.logger.critical(f"watchdog flatten: {reason}")
            self._alert("CRITICAL", f"watchdog forced flatten — {reason}")
            self.execution_engine.flatten_now(reason)
        except Exception as e:
            self.logger.critical(
                f"watchdog flatten failed ({e}); positions stay open and will "
                f"be retried on the next watchdog tick"
            )
        finally:
            self._flatten_lock.release()

    def _watchdog_once(self) -> None:
        if self._watchdog_stop.is_set():
            return
        now_dt  = now_ist()
        now_t   = now_dt.time()
        try:
            if ExpiryCalendar.is_holiday(now_dt.date()):
                return
        except Exception:
            pass
        in_session = dtime(9, 15) <= now_t <= dtime(15, 30)
        if not in_session:
            if self._feed_stale:
                self._feed_stale = False
            return

        # v7: the liveness clock starts at TODAY'S session open, not at
        # process start. A process left up since yesterday reports an idle of
        # fourteen hours at 09:15:00, which trips feed_degrade_sec and then
        # feed_force_exit_sec before the first cycle of the new session has had
        # any chance to run - in live mode that is a forced flatten at the open
        # caused by nothing but the calendar. _last_cycle_ok_at existed for
        # exactly this and was never read; it is now maintained in run().
        #
        # The same holds for a process started this morning before the open:
        # the launcher starts main.py at 08:00, __init__ stamps the clock
        # then, and the pre-market wait completes no cycles by design. Every
        # session opened with "no completed trading cycle for ~4480s" plus
        # four CRITICAL force-exit lines at 09:15:00-09:15:16 (live 12-08,
        # 12-09). Any stamp earlier than today's open, yesterday's or this
        # morning's, now measures from the open.
        idle     = time_module.monotonic() - self._last_cycle_ok_mono
        last_ok  = self._last_cycle_ok_at
        session_open = now_dt.replace(
            hour=9, minute=15, second=0, microsecond=0
        )
        if last_ok is None or last_ok < session_open:
            idle = max(0.0, (now_dt - session_open).total_seconds())
        degrade  = self._watchdog_sec("feed_degrade_sec", 45.0)
        force    = self._watchdog_sec("feed_force_exit_sec", 120.0)
        live     = not self.config.paper_trade_mode

        # v65m7q / #6: live Sep25 printed 80–170s "Main loop iteration took"
        # while a cycle was still running; watchdog treated that as dead feed
        # and FEED_STALE-flattened the morning BCS (−₹336). While a cycle is
        # in progress, measure stuck-time from cycle START, not from last
        # completed cycle — and do not degrade/force until the in-progress
        # budget is exceeded (default: force + 60s).
        _in_cyc = bool(getattr(self, "_cycle_in_progress", False))
        if _in_cyc and self._cycle_started_mono > 0:
            idle = time_module.monotonic() - self._cycle_started_mono
            _in_budget = max(force + 60.0, 180.0) if force > 0 else 180.0
            if idle < _in_budget:
                if self._feed_stale:
                    self._feed_stale = False
                    self.logger.info(
                        f"WATCHDOG: cycle in progress ({idle:.0f}s) — "
                        f"clearing false feed_stale"
                    )
                _skip_feed_stale = True
            else:
                _skip_feed_stale = False
                self.logger.critical(
                    f"WATCHDOG: cycle in progress stuck {idle:.0f}s "
                    f"(budget {_in_budget:.0f}s) — treating as hung"
                )
        else:
            _skip_feed_stale = False

        # ── Feed / loop liveness ──────────────────────────────────────────
        if (not _skip_feed_stale) and degrade > 0 and idle >= degrade:
            if not self._feed_stale:
                self._feed_stale = True
                msg = (
                    f"no completed trading cycle for {idle:.0f}s (threshold "
                    f"{degrade:.0f}s)"
                    + (" — new entries blocked" if live else
                       " — paper mode, logging only")
                )
                self.logger.critical(f"WATCHDOG: {msg}")
                self._alert("WARNING", msg)
            if force > 0 and idle >= force:
                if live:
                    # Message historically said "while positions were open" but
                    # the gate never checked the book — flat-book FEED_STALE
                    # still called flatten_now → cancel_all 400 noise
                    # (live 2026-09-25 12:22, book already flat after the
                    # 11:34 FEED_STALE exit). Only force-exit when risk is on.
                    try:
                        _open = bool(
                            self.execution_engine._get_open_positions()
                        )
                    except Exception as _e:
                        self.logger.warning(
                            f"watchdog open-position check failed ({_e}); "
                            f"assuming open and flattening"
                        )
                        _open = True
                    if _open:
                        # Soft-day hole (live Sep25): FEED_STALE flattened a
                        # still-green BCS (−₹336) because a slow cycle tripped
                        # the watchdog. Force-exit only when any open ticket
                        # is underwater; green books keep risk on and wait
                        # for the next completed cycle.
                        _underwater = False
                        try:
                            for _p in (
                                self.execution_engine._get_open_positions()
                                or []
                            ):
                                try:
                                    _ec = float(_p.get("entry_credit") or 0.0)
                                    _liq = _p.get("current_liq_premium")
                                    if _liq is None:
                                        _liq = _p.get("exit_premium")
                                    if _liq is None:
                                        _liq = _p.get("current_premium")
                                    if _ec > 0 and _liq is not None:
                                        if float(_liq) > _ec:
                                            _underwater = True
                                            break
                                    _mtm = _p.get("unrealized_pnl_rupees")
                                    if _mtm is None:
                                        _mtm = _p.get("gross_pnl_rupees")
                                    if _mtm is not None and float(_mtm) < 0:
                                        _underwater = True
                                        break
                                except (TypeError, ValueError):
                                    continue
                        except Exception as _e:
                            self.logger.warning(
                                f"watchdog MTM check failed ({_e}); "
                                f"assuming underwater and flattening"
                            )
                            _underwater = True
                        if _underwater:
                            self._watchdog_flatten(
                                f"FEED_STALE_{idle:.0f}s: no completed cycle "
                                f"for {force:.0f}s with underwater risk"
                            )
                        elif self._watchdog_failures == 0:
                            self.logger.critical(
                                f"WATCHDOG: stale {idle:.0f}s past force-exit "
                                f"but open book is green — skip flatten"
                            )
                    elif self._watchdog_failures == 0:
                        self.logger.critical(
                            f"WATCHDOG: stale {idle:.0f}s past force-exit "
                            f"but book is flat — skip flatten"
                        )
                elif self._watchdog_failures == 0:
                    self.logger.critical(
                        f"WATCHDOG: stale {idle:.0f}s past the force-exit "
                        f"threshold — paper mode, not acting"
                    )
        elif self._feed_stale and idle < degrade:
            self._feed_stale = False
            self.logger.info(f"WATCHDOG: cycle cadence recovered ({idle:.0f}s)")

        # ── Square-off deadline ───────────────────────────────────────────
        # The in-loop sweep needs a healthy cycle to run. This does not, so a
        # wedged loop cannot quietly slide past the broker's own square-off.
        deadline = getattr(self.config, "square_off_deadline", None)
        if live and isinstance(deadline, dtime) and now_t >= deadline:
            try:
                if self.execution_engine._get_open_positions():
                    self._watchdog_flatten(
                        f"SQUARE_OFF_DEADLINE_{deadline:%H:%M}: positions still "
                        f"open at {now_t:%H:%M:%S}"
                    )
            except Exception as e:
                self.logger.warning(f"watchdog square-off check failed: {e}")

    def _watchdog_loop(self) -> None:
        poll = self._watchdog_poll()
        while not self._watchdog_stop.wait(poll):
            try:
                self._watchdog_once()
                self._watchdog_failures = 0
            except Exception as e:
                self._watchdog_failures += 1
                if self._watchdog_failures in (1, 20, 100):
                    try:
                        self.logger.warning(f"watchdog iteration failed: {e}")
                    except Exception:
                        pass

    # ─────────────────────────────────────────────────────────────────────
    # MAIN RUN LOOP
    # ─────────────────────────────────────────────────────────────────────

    def run(self) -> None:
        """
        Main run loop.

        Flow:
        1. Print startup banner
        2. Validate Upstox token
        3. Verify lot size
        4. Reconcile open positions
        5. Carry forward capital
        6. Run startup calibration
        7. Enter main loop:
           - Skip holidays
           - Wait for market open
           - Run spot bar cycle (every 60s)
           - Run main trading cycle (every 45s)
           - Run calibration cycle (every 3600s)
           - Perform EOD tasks after 15:35
        8. Graceful shutdown on exit
        """
        self._print_startup_banner()

        # ── Non-trading day: do not start at all ──────────────────────────
        # The scheduled launchers already skip weekends and nse_holidays.json
        # dates; this covers a manual start or Telegram /run. Started on a
        # closed day, the loop used to sleep through it and carry on into
        # the next session without that morning's token refresh.
        if not self.replay_mode:
            _today = today_ist()
            _closed = ExpiryCalendar.non_trading_reason(_today)
            if _closed:
                _next = ExpiryCalendar.get_next_trading_day(_today)
                _msg = (
                    f"{_today.isoformat()} is not a trading day ({_closed}); "
                    f"next trading day {_next}"
                )
                self.logger.warning(
                    f"NOT STARTING: {_msg}. If the market is open today, "
                    f"remove the date from nse_holidays.json."
                )
                self._telegram_notify_start_failed(_msg)
                self.db.close()
                return

        # ── Token validation ──────────────────────────────────────────────
        if not self.config.upstox_access_token:
            self.logger.error(
                "FATAL: UPSTOX_ACCESS_TOKEN not set in env.txt. Cannot start."
            )
            # v8: a start that never reached the loop still has to be heard
            # about - this is the failure nobody sees, because there is no
            # console attached to a supervised restart.
            self._telegram_notify_start_failed(
                "UPSTOX_ACCESS_TOKEN is not set in env.txt"
            )
            self.db.close()
            return

        if not self.client.validate_token():
            self.logger.error(
                "FATAL: Upstox access token is invalid/expired. "
                "Regenerate and update env.txt."
            )
            self._telegram_notify_start_failed(
                "the Upstox access token is invalid or expired"
            )
            self.db.close()
            return

        # ── Startup tasks ─────────────────────────────────────────────────
        self._verify_lot_size()
        self._reconcile_open_positions_on_startup()
        self._validate_session_state_integrity()
        self._carry_forward_capital()
        self._reconcile_unresolved_dispatches()
        if not self.replay_mode:
            self._print_default_live_guards()
        self._check_order_route(when="startup")
        self._last_route_check_mono = time_module.monotonic()

        # Startup calibration
        self._run_calibration_cycle(force=True, schedule="startup")
        self._last_calibration_time = time_module.monotonic()

        # Check for event day
        today_event = ExpiryCalendar.is_event_day(today_ist())
        if today_event:
            self.logger.warning(
                f"EVENT DAY: {today_event} | "
                f"Size reduced {int((1-self.config.event_size_multiplier)*100)}% | "
                f"Defined risk only"
            )

        now_t = now_ist().time()
        if dtime(9, 0) <= now_t <= dtime(9, 15):
            self.logger.info("Pre-market validation starting...")
            _retries = 0
            while _retries < 5:
                try:
                    _spot, _vix = self.market_engine.fetch_spot_and_vix()
                    if _spot and _spot > 10000 and _vix and _vix > 5:
                        self.logger.info(
                            f"Pre-market validation passed: "
                            f"spot={_spot:.0f} vix={_vix:.2f}"
                        )
                        break
                    else:
                        self.logger.warning(
                            f"Pre-market validation attempt {_retries+1}: "
                            f"spot={_spot} vix={_vix} — retrying"
                        )
                except Exception as _pme:
                    self.logger.warning(f"Pre-market validation error: {_pme}")
                _retries += 1
                self._sleep(30)
                if not self.running:
                    self.perform_graceful_shutdown()
                    return
        elif now_t < dtime(9, 15):
            self.logger.info(
                "Pre-market: Engine ready. Market opens at 09:15. Waiting."
            )
        elif now_t > dtime(15, 30):
            self.logger.info(
                "Post-market: Engine ready. Next session starts at 09:15."
            )
        self._start_watchdog()

        # ── v8 requirement 1: the engine has started ──────────────────────
        # Sent here rather than at the top of run(): by now the token has
        # been validated, the book reconciled and capital carried forward, so
        # "started" is a true statement. Whether a human typed the command or
        # a supervisor did is in the message.
        try:
            self.telegram.notify_started(self._telegram_snapshot())
        except Exception as e:
            self.logger.debug(f"telegram start update error: {e}")

        self.logger.info("Press Ctrl+C to stop.")

        # ── Main loop ─────────────────────────────────────────────────────
        try:
            while self.running:
                # v58: bot_controller /stop → logs/algo.stop
                try:
                    if self._stop_file.exists():
                        self.logger.critical(
                            "Stop request file found — graceful flatten + exit"
                        )
                        self._stop_request_flatten = True
                        self.running = False
                        break
                except OSError:
                    pass

                loop_start   = now_ist()
                current_time = loop_start.time()
                now_mono     = time_module.monotonic()

                # ── v8 requirement 2: the 15-minute heartbeat ─────────────
                # Ahead of the holiday and pre-market branches on purpose, so
                # the update keeps arriving while the engine is up and
                # waiting. Not due -> one monotonic comparison and nothing
                # else happens.
                self._telegram_heartbeat()

                # ── Holiday check ─────────────────────────────────────────
                # Reached only if the process ran past midnight into a closed
                # day. Stop rather than sleep through it: the 08:00 launcher
                # starts the next session with a fresh token.
                if ExpiryCalendar.is_holiday(today_ist()):
                    next_day = ExpiryCalendar.get_next_trading_day(today_ist())
                    self.logger.warning(
                        f"Non-trading day ({today_ist().strftime('%A %Y-%m-%d')}: "
                        f"{ExpiryCalendar.non_trading_reason(today_ist())}). "
                        f"Next trading day: {next_day}. Stopping."
                    )
                    self.running = False
                    break

                # ── Pre-market wait ───────────────────────────────────────
                if current_time < dtime(9, 15):
                    self._sleep(30)
                    continue

                # ── Post-market EOD ───────────────────────────────────────
                if current_time > dtime(15, 35):
                    self.logger.info(
                        "Post-market — performing EOD tasks and stopping."
                    )
                    self.perform_end_of_day_tasks()
                    break

                # ── Order-route static-IP check (every 300s, live only) ───
                if (now_mono - self._last_route_check_mono) >= 300.0:
                    self._last_route_check_mono = now_mono
                    self._check_order_route()

                # ── Spot bar cycle (every 60s) ────────────────────────────
                if (now_mono - self._last_spot_time) >= self.config.spot_bar_interval_sec:
                    self._last_spot_time = now_mono
                    self._run_spot_cycle()

                # ── Main trading cycle (every 45s) ────────────────────────
                if (now_mono - self._last_cycle_time) >= self.config.regime_calc_interval_sec:
                    self._last_cycle_time = now_mono
                    try:
                        self.run_one_cycle()
                        self._last_cycle_ok_mono = time_module.monotonic()
                        # v7: feeds the watchdog's day-aware liveness clock in
                        # _watchdog_once(). The field was initialised in
                        # __init__ and never updated, so a process that spanned
                        # midnight measured its idle from the previous session.
                        self._last_cycle_ok_at   = now_ist()
                    except Exception as e:
                        self.logger.error(
                            f"UNHANDLED ERROR in run_one_cycle: {e}"
                        )
                        self.logger.error(traceback.format_exc())
                        self._sleep(30)
                        continue

                # ── Calibration cycle (every 3600s) ───────────────────────
                if (now_mono - self._last_calibration_time) >= self.config.calibration_interval_sec:
                    self._last_calibration_time = now_mono
                    self._run_calibration_cycle(force=False, schedule="daily")

                # ── Loop timing ───────────────────────────────────────────
                loop_duration = (now_ist() - loop_start).total_seconds()
                if loop_duration > 60:
                    self.logger.warning(
                        f"Main loop iteration took {loop_duration:.0f}s"
                    )

                self._sleep(max(0.2, 1.0 - loop_duration))

            # Clean loop exit (Ctrl+C flag, stop-file, EOD). Checkpoint
            # (RESTART, not TRUNCATE) runs in finally while SQLite is idle.
            if self._signal_received is not None:
                self.logger.info(
                    f"Received signal {self._signal_received} — "
                    "SQLite idle, shutting down."
                )
            if not self._eod_done:
                self.perform_graceful_shutdown()
            return

        except KeyboardInterrupt:
            # Default SIGINT is replaced; this is a fallback if something
            # else raises. Do not interrupt an in-flight sqlite write again.
            self.logger.info("Shutdown signal received.")
            self.running = False
            self.perform_graceful_shutdown()
            return

        except Exception as e:
            self.logger.error(f"FATAL ERROR in main loop: {e}")
            self.logger.error(traceback.format_exc())
            self.perform_graceful_shutdown()
            return

        finally:
            if not self._shutdown_done and not self._eod_done:
                try:
                    self.perform_graceful_shutdown()
                except Exception:
                    pass
            self._stop_watchdog()
            # ── v8 requirement 5: the engine has stopped ──────────────────
            # Every exit path lands here - the end-of-day break, Ctrl+C,
            # SIGTERM and a fatal error - and it runs after
            # perform_graceful_shutdown(), so the message reports the book as
            # it was actually left. notify_stopped() latches, so the
            # end-of-day message sent from perform_end_of_day_tasks() and this
            # one can never both go out.
            self._telegram_notify_stopped()
            try:
                # Flush the sender thread before the process goes away: it is
                # a daemon, so an unflushed queue would simply vanish.
                self.telegram.close(timeout=8.0)
            except Exception as e:
                self.logger.debug(f"telegram shutdown error: {e}")
            try:
                self._checkpoint_primary("process exit")
            except Exception:
                pass
            try:
                self.db.close()
            except Exception:
                pass


# ─────────────────────────────────────────────────────────────────────────────
# REPLAY ADAPTERS
# ─────────────────────────────────────────────────────────────────────────────

class _ReplayTelegramStub:
    """No-op Telegram surface so run_one_cycle never hits the network."""

    def describe(self) -> str:
        return "Telegram: disabled (replay)"

    def __getattr__(self, _name: str):
        def _noop(*_a, **_k):
            return None
        return _noop


# Alias used by the backtest redesign brief / docs.
TradingEngine = MainEngine


# ─────────────────────────────────────────────────────────────────────────────
# ENTRY POINT
# ─────────────────────────────────────────────────────────────────────────────

def main() -> None:
    """Main entry point."""
    engine = MainEngine()
    engine.run()


if __name__ == "__main__":
    main()