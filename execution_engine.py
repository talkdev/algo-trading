# execution_engine.py
# NIFTY Intraday Options Engine v3.0
# Order execution, position monitoring, exit logic (7-priority system),
# transaction cost computation, profit lock, paper and live trading.
# Complete rewrite — clean exit priority order, no regime-based exits,
# ABORT only blocks new entries (never closes positions).

from __future__ import annotations

import json
import time as time_module
import uuid
from datetime import datetime, date, time as dtime, timedelta
from typing import Optional, List, Tuple, Dict

from core import (
    Config, Database,
    ExpiryCalendar, now_ist, today_ist, parse_ist_timestamp,
    dte_blend, by_dte,
    print_section, print_kv_table,
    load_config, setup_logging,
    RateLimiter, UpstoxClient,
    UpstoxAPIError, AlertNotifier, parse_static_ip_error,
    # v7: the entry credit the FILLS booked, as against the one the strategy
    # engine planned. Used by execute_close() to settle a trade on its own
    # prices; the same function feeds the per-trade console report.
    realised_entry_credit,
    realised_exit_debit,
    TradeConsoleReporter,
)
from data_engine import MarketDataEngine
from calibration_engine import CalibrationEngine



class OrderNotPlaced(RuntimeError):
    """The broker confirmed that the request never became an order.

    Distinct from a plain failure because it is safe to try again with a new
    tag: nothing is resting at the exchange. Anything else - a timeout whose
    fate is unknown - must never be re-sent.
    """

# ─────────────────────────────────────────────────────────────────────────────
# EXIT PRIORITY CONSTANTS
# ─────────────────────────────────────────────────────────────────────────────

EXIT_PRIORITY_DELTA_BREACH   = 1   # Short leg delta > 0.40
EXIT_PRIORITY_SPOT_PROXIMITY = 2   # Spot within 40pts of short strike
EXIT_PRIORITY_PRICE_STOP     = 3   # Price stop = 0.30 × opening straddle
EXIT_PRIORITY_PROFIT_LOCK    = 4   # Profit lock at 40% (DTE0) or 25% (DTE1+)
EXIT_PRIORITY_CHEAP_BUYBACK  = 5   # Short leg ≤ 2pts after 13:00
EXIT_PRIORITY_TIME_TARGET    = 6   # Time-based profit target
EXIT_PRIORITY_HARD_EXIT      = 7   # Hard exit time (15:00)

EXIT_PRIORITY_NAMES = {
    EXIT_PRIORITY_DELTA_BREACH:   "DELTA_BREACH",
    EXIT_PRIORITY_SPOT_PROXIMITY: "SPOT_PROXIMITY",
    EXIT_PRIORITY_PRICE_STOP:     "PRICE_STOP",
    EXIT_PRIORITY_PROFIT_LOCK:    "PROFIT_LOCK",
    EXIT_PRIORITY_CHEAP_BUYBACK:  "CHEAP_BUYBACK",
    EXIT_PRIORITY_TIME_TARGET:    "TIME_TARGET",
    EXIT_PRIORITY_HARD_EXIT:      "HARD_EXIT",
}

# Exit reason strings stored in database
EXIT_REASON_MAP = {
    EXIT_PRIORITY_DELTA_BREACH:   "CLOSE_STOP",
    EXIT_PRIORITY_SPOT_PROXIMITY: "CLOSE_STOP",
    EXIT_PRIORITY_PRICE_STOP:     "CLOSE_STOP",
    EXIT_PRIORITY_PROFIT_LOCK:    "CLOSE_TARGET",
    EXIT_PRIORITY_CHEAP_BUYBACK:  "CLOSE_TARGET",
    EXIT_PRIORITY_TIME_TARGET:    "CLOSE_TARGET",
    EXIT_PRIORITY_HARD_EXIT:      "HARD_EXIT_15:00",
}


# ─────────────────────────────────────────────────────────────────────────────
# PAPER ORDER EXECUTOR
# ─────────────────────────────────────────────────────────────────────────────

class PaperOrderExecutor:
    """
    Simulates order execution for paper trading / DB replay.

    v64: optional FillModel (same as backtest_engine) so paper and replay
    share one fill policy. Without it, entry uses strategy exec_price and
    exit uses full bid/ask (legacy paper behaviour).

    v65m34: with FillModel(mode=live), fills are expected average_price
    (touch). Missing / unmarketable quotes raise like a live reject so
    execute_entry can ABORT / unwind — never book a phantom fill.
    """
    def __init__(self, config: Config, logger, fill_model=None):
        self.config  = config
        self.logger  = logger
        self.fill_model = fill_model
        self._counter = 0

    def _next_order_id(self) -> str:
        self._counter += 1
        return f"PAPER-{today_ist().isoformat()}-{self._counter:04d}"

    def execute_leg_entry(
        self, leg: dict, lots: int, chain: dict
    ) -> dict:
        """Simulate entry fill."""
        order_id   = self._next_order_id()
        fill_price = float(leg.get("exec_price", 0) or 0)
        if self.fill_model is not None:
            if not chain:
                raise RuntimeError(
                    "terminated as 'rejected' — no chain for paper fill"
                )
            strike   = float(leg.get("strike", 0) or 0)
            opt_type = str(leg.get("option_type", ""))
            opt = (chain.get(strike) or {}).get(opt_type) or {}
            quoted = {
                "bid": float(opt.get("bid") or 0),
                "ask": float(opt.get("ask") or 0),
                "ltp": float(opt.get("ltp") or 0),
            }
            px = self.fill_model.price(quoted, str(leg.get("action") or "SELL"))
            if px is None or float(px) <= 0:
                raise RuntimeError(
                    f"terminated as 'rejected' — unmarketable "
                    f"{leg.get('action')} {opt_type} {strike:.0f} "
                    f"bid={quoted['bid']} ask={quoted['ask']} ltp={quoted['ltp']}"
                )
            fill_price = float(px)

        if fill_price <= 0:
            raise RuntimeError(
                "terminated as 'rejected' — no executable entry price"
            )

        self.logger.info(
            f"[PAPER] ENTRY: {leg['action']} {leg['option_type'].upper()} "
            f"{leg['strike']:.0f} ×{lots} @ {fill_price:.2f} "
            f"(order={order_id})"
        )
        return {
            "order_id":   order_id,
            "fill_price": fill_price,
            "status":     "FILLED",
        }

    def execute_leg_exit(
        self, leg: dict, chain: dict, lots: int
    ) -> dict:
        """Simulate exit fill (reverse of entry action)."""
        order_id   = self._next_order_id()
        strike     = float(leg.get("strike", 0))
        opt_type   = str(leg.get("option_type", ""))
        action     = str(leg.get("action", "SELL"))
        entry_price = float(leg.get("entry_price", 0) or 0)

        opt = chain.get(strike, {}).get(opt_type, {}) if chain else {}
        bid = float(opt.get("bid", 0) or 0)
        ask = float(opt.get("ask", 0) or 0)
        ltp = float(opt.get("ltp", 0) or 0)
        close_action = "BUY" if action == "SELL" else "SELL"

        fill_price = 0.0
        if self.fill_model is not None:
            px = self.fill_model.price(
                {"bid": bid, "ask": ask, "ltp": ltp},
                close_action,
                urgent=bool(leg.get("_urgent_exit")),
            )
            if px is not None and px > 0:
                fill_price = float(px)
            else:
                raise RuntimeError(
                    f"exit {opt_type} {strike:.0f} rejected — "
                    f"unmarketable close {close_action} "
                    f"bid={bid} ask={ask} ltp={ltp}"
                )

        if fill_price <= 0:
            if action == "SELL":
                fill_price = ask if ask > 0 else (ltp if ltp > 0 else entry_price)
            else:
                fill_price = bid if bid > 0 else (ltp if ltp > 0 else entry_price)

        if fill_price <= 0:
            raise RuntimeError(
                f"exit {opt_type} {strike:.0f} rejected — no executable price"
            )

        self.logger.info(
            f"[PAPER] EXIT: close {action} {opt_type.upper()} "
            f"{strike:.0f} ×{lots} @ {fill_price:.2f} "
            f"(order={order_id})"
        )
        return {
            "order_id":   order_id,
            "fill_price": fill_price,
            "status":     "FILLED",
        }


# ─────────────────────────────────────────────────────────────────────────────
# LIVE ORDER EXECUTOR
# ─────────────────────────────────────────────────────────────────────────────

class LiveOrderExecutor:
    """
    Places real orders via Upstox API.
    Uses aggressive limit pricing to ensure fills.
    Fetches actual fill price after order placement.
    """

    def __init__(self, config: Config, client: UpstoxClient, logger,
                 db=None, notifier=None):
        if config.paper_trade_mode:
            raise RuntimeError(
                "LiveOrderExecutor instantiated while PAPER_TRADE_MODE=True. Refusing."
            )
        self.config   = config
        self.client   = client
        self.logger   = logger
        self.db       = db
        self.notifier = notifier

    def _resolve_instrument_key(self, leg: dict, chain: dict) -> Optional[str]:
        """Get instrument key from leg or chain."""
        if leg.get("instrument_key"):
            return leg["instrument_key"]
        strike   = float(leg.get("strike", 0))
        opt_type = str(leg.get("option_type", ""))
        opt = chain.get(strike, {}).get(opt_type, {}) if chain else {}
        return opt.get("instrument_key")

    def _aggressive_limit_price(
        self,
        chain:            dict,
        strike:           float,
        opt_type:         str,
        transaction_type: str,
        fallback:         float,
        *,
        aggressiveness:   int = 2,
    ) -> float:
        """
        Compute aggressive limit price to ensure fill.
        BUY: ask + N ticks (willing to pay slightly more)
        SELL: bid - N ticks (willing to accept slightly less)

        Entry short legs use higher aggressiveness so a stale bid does not
        bounce as `rejected` before the fill poll can escalate.
        """
        opt = chain.get(strike, {}).get(opt_type, {}) if chain else {}
        bid = float(opt.get("bid", 0) or 0)
        ask = float(opt.get("ask", 0) or 0)
        tick = 0.10
        n = max(1, int(aggressiveness or 2))

        if transaction_type == "BUY":
            price = (
                ask + n * tick if ask > 0
                else bid + (n + 2) * tick if bid > 0
                else fallback + n * tick
            )
        else:
            price = (
                max(bid - n * tick, tick) if bid > 0
                else max(ask - (n + 2) * tick, tick) if ask > 0
                else max(fallback - n * tick, tick)
            )

        return round(round(price / tick) * tick, 2)

    @staticmethod
    def _order_reject_detail(details: Optional[dict]) -> str:
        """Extract broker reject/status text from an order-details payload."""
        if not isinstance(details, dict):
            return ""
        for key in (
            "status_message", "rejection_reason", "reject_reason",
            "message", "status_message_raw", "exchange_message",
            "remarks", "error",
        ):
            val = details.get(key)
            if val is None:
                continue
            text = str(val).strip()
            if text:
                return text[:240]
        return ""

    # Broker statuses meaning "this order is done and fully executed".
    _TERMINAL_OK = {"complete", "completed", "filled", "traded", "executed"}
    _TERMINAL_BAD = {"cancelled", "canceled", "rejected", "expired", "lapsed"}

    def _get_fill_price(
        self, order_id: str, fallback: float, retries: int = 8,
        expected_qty: Optional[int] = None,
    ) -> float:
        """
        Fetch the ACTUAL fill price and verify the order really completed.

        v3.1: this previously polled three times and, on failure, returned the
        price the strategy *expected*, while execute_leg_entry/exit
        unconditionally reported status "FILLED". An unfilled or partially
        filled leg was therefore written into position_legs as a clean fill.

        v59: assert filled_quantity == expected_qty when provided; on timeout
        cancel the resting order before refusing to book a phantom fill.
        """
        last_status = ""
        for attempt in range(retries):
            try:
                details = self.client.get_order_details(order_id) or {}
                status  = str(
                    details.get("status") or details.get("order_status") or ""
                ).strip().lower()
                last_status = status or last_status

                filled  = details.get("filled_quantity")
                pending = details.get("pending_quantity")
                price   = details.get("average_price") or details.get("price")

                if status in self._TERMINAL_BAD:
                    _why = self._order_reject_detail(details)
                    self.logger.error(
                        f"[LIVE] ORDER REJECT order_id={order_id} "
                        f"status={status} reason={_why or 'n/a'} "
                        f"price={details.get('price')!r} "
                        f"avg={details.get('average_price')!r} "
                        f"filled={filled!r} pending={pending!r}"
                    )
                    raise RuntimeError(
                        f"order {order_id} terminated as '{status}'"
                        f"{(' — ' + _why) if _why else ' — not filled'}"
                    )

                if status in self._TERMINAL_OK:
                    try:
                        if pending is not None and float(pending) > 0:
                            raise RuntimeError(
                                f"order {order_id} reports '{status}' but "
                                f"pending_quantity={pending}"
                            )
                    except (TypeError, ValueError):
                        pass
                    # P59-12: missing filled_quantity is not a confirmed fill
                    if expected_qty is not None:
                        if filled is None:
                            raise RuntimeError(
                                f"order {order_id} '{status}' but "
                                f"filled_quantity missing — refusing phantom"
                            )
                        try:
                            if float(filled) + 1e-9 < float(expected_qty):
                                raise RuntimeError(
                                    f"order {order_id} partial fill "
                                    f"{filled}/{expected_qty}"
                                )
                        except (TypeError, ValueError) as qe:
                            raise RuntimeError(
                                f"order {order_id} unreadable filled_quantity "
                                f"({filled!r}): {qe}"
                            ) from qe
                    if price and float(price) > 0:
                        return float(price)
                    raise RuntimeError(
                        f"order {order_id} complete but broker returned no "
                        f"average_price"
                    )

                # Not terminal yet: accept only if the broker explicitly says
                # everything is filled and nothing is pending.
                if filled is not None and pending is not None and price:
                    try:
                        if (float(filled) > 0 and float(pending) == 0
                                and float(price) > 0):
                            if expected_qty is not None and float(filled) + 1e-9 < float(expected_qty):
                                raise RuntimeError(
                                    f"order {order_id} partial fill "
                                    f"{filled}/{expected_qty}"
                                )
                            return float(price)
                    except (TypeError, ValueError):
                        pass

            except RuntimeError:
                raise
            except Exception as e:
                _msg = str(e)
                _not_ready = (
                    "UDAPI100010" in _msg
                    or "Order not found" in _msg
                    or "404" in _msg
                )
                # First two 404s are broker index lag, not a real failure.
                if _not_ready and attempt < 2:
                    self.logger.debug(
                        f"order_details not ready for {order_id} "
                        f"(attempt {attempt + 1}/{retries}): {_msg[:120]}"
                    )
                    time_module.sleep(0.6)
                    continue
                self.logger.warning(
                    f"Could not fetch order details for {order_id} "
                    f"(attempt {attempt + 1}/{retries}): {e}"
                )
            time_module.sleep(1)

        # v61: cancel + confirm resting entry (P59-05: cancel alone races fill).
        st_out = ""
        if order_id:
            try:
                outcome = self._cancel_and_confirm(order_id, {})
                st_out = str(outcome.get("state") or "")
                self.logger.warning(
                    f"entry fill timeout: cancel_confirm={st_out} "
                    f"order={order_id} last_status={last_status}"
                )
                if st_out == "FILLED":
                    price = float(outcome.get("price") or 0)
                    if price > 0:
                        return price
            except Exception as ce:
                self.logger.critical(
                    f"could not cancel/confirm unfilled order {order_id}: {ce}"
                )

        # cancel_confirm is included so execute_leg_entry can safely re-quote
        # only after a confirmed cancel (live 2026-10-12 BUY PUT timeout).
        raise RuntimeError(
            f"order {order_id} did not reach a confirmed filled state "
            f"(last status='{last_status or 'unknown'}', "
            f"cancel_confirm={st_out or 'n/a'}); refusing to book a "
            f"phantom fill at {fallback:.2f}"
        )

    def _work_entry_order(
        self, order_id: str, instrument_key: str, transaction_type: str,
        qty: int, initial_price: float, fallback: float,
        *, max_wait_sec: float = 30.0, phase: str = "ENTRY",
        cancel_on_timeout: bool = True,
    ) -> float:
        """Keep an entry or exit order live and walk its LIMIT toward the book.

        Repricing an existing order avoids the cancel/re-place churn that
        caused missed entries. The configured market-protection percentage
        bounds how far the ladder may move from fresh LTP; at the deadline we
        cancel only after checking whether a fill won the race.
        """
        tick = float(getattr(self.config, "tick_size", 0.05) or 0.05)
        interval = 2.5
        deadline = time_module.monotonic() + max_wait_sec
        next_reprice = time_module.monotonic() + interval
        limit_price = float(initial_price)
        last_status = ""

        while time_module.monotonic() < deadline:
            try:
                details = self.client.get_order_details(order_id) or {}
                status = str(details.get("status") or details.get("order_status") or "").strip().lower()
                last_status = status or last_status
                filled = details.get("filled_quantity")
                pending = details.get("pending_quantity")
                price = float(details.get("average_price") or 0.0)
                try:
                    fully_filled = (
                        filled is not None and float(filled) + 1e-9 >= float(qty)
                        and (pending is None or float(pending or 0) == 0)
                    )
                except (TypeError, ValueError):
                    fully_filled = False
                if status in self._TERMINAL_OK and fully_filled and price > 0:
                    return price
                if status in self._TERMINAL_BAD:
                    _why = self._order_reject_detail(details)
                    self.logger.error(
                        f"[LIVE] ORDER REJECT order_id={order_id} "
                        f"status={status} reason={_why or 'n/a'} "
                        f"raw={str(details.get('status_message_raw') or '')[:200]}"
                    )
                    raise RuntimeError(
                        f"{phase.lower()} order {order_id} terminated as '{status}'"
                        + (f" — {_why}" if _why else "")
                    )
            except RuntimeError:
                raise
            except Exception as exc:
                self.logger.debug(f"entry fill poll failed for {order_id}: {exc}")

            now = time_module.monotonic()
            if now >= next_reprice:
                try:
                    quote_data = self.client.get_full_quote([instrument_key]) or {}
                    quote = quote_data.get(instrument_key) or next(
                        (v for v in quote_data.values() if isinstance(v, dict)), {}
                    )
                    ltp = float(quote.get("last_price") or quote.get("ltp") or 0.0)
                    depth = quote.get("depth") or {}
                    asks = depth.get("sell") or []
                    bids = depth.get("buy") or []
                    ask = float((asks[0] or {}).get("price") or 0.0) if asks else 0.0
                    bid = float((bids[0] or {}).get("price") or 0.0) if bids else 0.0
                    if transaction_type == "BUY":
                        target = max(limit_price + 2 * tick, ask + 2 * tick if ask else 0.0)
                    else:
                        target = min(limit_price - 2 * tick, bid - 2 * tick if bid else limit_price - 2 * tick)
                    if ltp > 0:
                        protection = float(getattr(self.config, "market_protection_pct", 2.0))
                        cap = self.client.synthetic_market_price(ltp, transaction_type, protection)
                        if cap > 0:
                            if transaction_type == "BUY":
                                target = min(target, max(limit_price, cap))
                            else:
                                target = max(target, min(limit_price, cap))
                    target = max(tick, round(round(target / tick) * tick, 2))
                    if abs(target - limit_price) >= tick:
                        self.client.modify_order(order_id, qty, target)
                        self.logger.info(
                            f"[LIVE] {phase} repriced in place order={order_id} "
                            f"{limit_price:.2f}->{target:.2f} status={last_status or 'unknown'}"
                        )
                        limit_price = target
                except Exception as exc:
                    # Do not submit a second order if a modify response is
                    # ambiguous; continue checking the original order id.
                    self.logger.warning(
                        f"{phase.lower()} reprice failed for {order_id}; keeping order live: {exc}"
                    )
                next_reprice = now + interval
            time_module.sleep(0.5)

        if not cancel_on_timeout:
            return 0.0
        outcome = self._cancel_and_confirm(order_id, {})
        if outcome.get("state") == "FILLED" and float(outcome.get("price") or 0) > 0:
            # Re-read quantity before booking; a partial fill is not a full leg.
            return self._get_fill_price(order_id, fallback, retries=2, expected_qty=qty)
        raise RuntimeError(
            f"{phase.lower()} order {order_id} remained {last_status or 'unfilled'} for "
            f"{max_wait_sec:.0f}s; cancel_confirm={outcome.get('state', 'UNKNOWN')}"
        )

    # ── v6: dispatch ledger, reconcile-on-lost-response, exit escalation ───

    def _alert(self, level: str, text: str) -> None:
        notifier = getattr(self, "notifier", None)
        try:
            if notifier is not None:
                notifier.send(text, level)
        except Exception:
            pass

    def _new_tag(self, leg: dict, transaction_type: str, phase: str) -> str:
        """Unique, pre-assigned order tag: the only client-side handle that
        survives a lost response, and short enough for UDAPI1119 (40 chars)."""
        prefix = str(getattr(self.config, "order_tag_prefix", "nav6") or "nav6")[:12]
        try:
            strike = int(round(float(leg.get("strike", 0) or 0)))
        except (TypeError, ValueError):
            strike = 0
        try:
            idx = int(leg.get("leg_idx", leg.get("leg_id", 0)) or 0) % 99
        except (TypeError, ValueError):
            idx = 0
        side = "B" if transaction_type == "BUY" else "S"
        ph   = "E" if str(phase).upper().startswith("ENT") else "X"
        return f"{prefix}-{ph}{idx}-{side}{strike}-{uuid.uuid4().hex[:8]}"[:40]

    def _dispatch_write(self, tag, leg, transaction_type, qty, price, phase,
                        order_id=None, state="DISPATCHED", error=None):
        db = getattr(self, "db", None)
        if db is None or not tag:
            return
        try:
            existing = db.query_one("SELECT id FROM order_dispatch WHERE tag=?", (tag,))
            fields = {
                "position_id":      leg.get("position_id"),
                "leg_idx":          leg.get("leg_idx", leg.get("leg_id")),
                "phase":            phase,
                "action":           leg.get("action"),
                "transaction_type": transaction_type,
                "instrument_token": leg.get("instrument_key"),
                "quantity":         qty,
                "limit_price":      price,
                "state":            state,
                "updated_at":       now_ist().isoformat(),
            }
            if order_id is not None:
                fields["order_id"] = order_id
            if error is not None:
                fields["error"] = str(error)[:400]
            if existing:
                db.update("order_dispatch", fields, {"tag": tag})
                db.execute(
                    "UPDATE order_dispatch SET attempts = attempts + 1 WHERE tag=?",
                    (tag,),
                )
            else:
                fields["tag"] = tag
                fields["created_at"] = now_ist().isoformat()
                db.insert("order_dispatch", fields)
        except Exception as e:
            self.logger.warning(f"order dispatch ledger write failed ({tag}): {e}")

    def _reconcile_by_tag(self, tag: str, leg: dict):
        """Answer 'did that order reach the exchange?' from the broker's side.

        Returns a dict describing the found order, or None when nothing
        carries the tag - in which case the request genuinely did not land.
        Raises only when the broker says the order is dead.
        """
        try:
            rows = self.client.get_order_history_by_tag(tag)
        except Exception as e:
            self.logger.warning(
                f"cannot reconcile order tag {tag}: {e} — treating as unresolved"
            )
            # v65m7p / #39: history API failure must NOT look like "no order".
            # Returning None made callers settle as NOT_PLACED while a live
            # order may still exist (lost-POST hole). UNKNOWN keeps UNRESOLVED.
            return {"state": "UNKNOWN", "tag": tag, "order_id": ""}
        if not rows:
            return None
        by_id: dict = {}
        for row in rows:
            oid = str(row.get("order_id") or "")
            if oid:
                by_id[oid] = row          # history is chronological: last wins
        if not by_id:
            return None
        if len(by_id) > 1:
            self._alert(
                "CRITICAL",
                f"{len(by_id)} orders share tag {tag} on "
                f"{leg.get('strike')}{str(leg.get('option_type', '')).upper()}; "
                f"cancelling every extra before anything is booked",
            )
            newest = max(by_id)
            for oid, row in by_id.items():
                if oid == newest:
                    continue
                state = str(row.get("status") or "").strip().lower()
                if state in self._TERMINAL_OK or state in self._TERMINAL_BAD:
                    continue
                try:
                    self.client.cancel_order(oid)
                except Exception as e:
                    self.logger.critical(
                        f"orphan order {oid} (tag {tag}) could not be cancelled: {e}"
                    )
        order_id, row = max(by_id.items(), key=lambda kv: str(kv[1].get("order_timestamp") or ""))
        status = str(row.get("status") or "").strip().lower()
        price  = float(row.get("average_price") or 0.0)
        try:
            filled = float(row.get("filled_quantity")) if row.get("filled_quantity") is not None else None
        except (TypeError, ValueError):
            filled = None
        try:
            expected = int(row.get("quantity") or leg.get("qty") or leg.get("quantity") or 0)
        except (TypeError, ValueError):
            expected = 0
        self._dispatch_write(tag, leg, str(row.get("transaction_type") or ""),
                             int(row.get("quantity") or 0), price,
                             "RECONCILED", order_id=order_id, state="PLACED")
        qty_ok = True
        if expected > 0:
            if filled is None or float(filled) + 1e-9 < float(expected):
                qty_ok = False
        if status in self._TERMINAL_OK and price > 0 and qty_ok:
            return {"state": "FILLED", "order_id": order_id, "tag": tag,
                    "fill_price": price, "reconciled": True,
                    "filled_qty": filled}
        if status in self._TERMINAL_OK and price > 0 and not qty_ok:
            # Partial / missing qty — leave OPEN so exit ladder escalates
            return {
                "state": "OPEN", "order_id": order_id, "tag": tag,
                "status": f"{status}_partial_or_qty_missing",
                "filled_qty": filled,
            }
        if status in self._TERMINAL_BAD:
            _why = self._order_reject_detail(row if isinstance(row, dict) else {})
            raise RuntimeError(
                f"order {order_id} (tag {tag}) terminated as '{status}' after an "
                f"unconfirmed request"
                f"{(' — ' + _why) if _why else ''}"
            )
        return {"state": "OPEN", "order_id": order_id, "tag": tag, "status": status}

    def _place_order_reconciled(
        self, *, instrument_key: str, leg: dict, transaction_type: str,
        qty: int, limit_price: float, phase: str,
    ) -> dict:
        """Place one order exactly once, and resolve an unanswered response.

        The v2 place-order API has no client order id, so a request whose
        response is lost is neither failed nor successful. The session that
        carries order traffic therefore never re-sends; instead the tag that
        went with the request is looked up in /order/history. That turns a
        duplicate-position risk into a query.
        """
        tag = self._new_tag(leg, transaction_type, phase)
        self._dispatch_write(tag, leg, transaction_type, qty, limit_price, phase)
        settled = False
        try:
            try:
                result = self.client.place_order(
                    instrument_token=instrument_key,
                    quantity=qty,
                    transaction_type=transaction_type,
                    order_type="LIMIT",
                    price=limit_price,
                    product="I",
                    tag=tag,
                )
            except UpstoxAPIError as e:
                if getattr(e, "maybe_delivered", False) and bool(
                    getattr(self.config, "reconcile_after_timeout", True)
                ):
                    found = self._reconcile_by_tag(tag, leg)
                    if found is not None and found.get("state") != "UNKNOWN":
                        settled = True
                        return found
                    if found is None:
                        settled = True
                        self._dispatch_write(tag, leg, transaction_type, qty,
                                            limit_price, phase, state="NOT_PLACED",
                                            error=e)
                        raise OrderNotPlaced(
                            f"{e} — reconciled by tag {tag}: no order at broker, "
                            f"nothing was placed"
                        ) from e
                    # Unresolved history API — leave UNRESOLVED, do not proceed.
                    settled = False
                    self._dispatch_write(
                        tag, leg, transaction_type, qty, limit_price, phase,
                        state="UNRESOLVED",
                        error=f"{e}: reconcile history unavailable",
                    )
                    raise OrderNotPlaced(
                        f"{e} — tag {tag} reconcile UNRESOLVED; not proceeding"
                    ) from e
                settled = True
                self._dispatch_write(tag, leg, transaction_type, qty,
                                    limit_price, phase, state="FAILED", error=e)
                raise
            settled = True
            order_id = str((result or {}).get("order_id") or "")
            self._dispatch_write(tag, leg, transaction_type, qty, limit_price,
                                phase, order_id=order_id, state="PLACED")
            placed = (result or {}).get("state")
            out = {"order_id": order_id, "tag": tag}
            if isinstance(placed, str):
                out["state"] = placed
            return out
        except BaseException as e:
            # Ctrl-C or a hard failure in the gap between sending the request
            # and recording the answer is the one way the engine can lose a
            # live order completely. The row stays UNRESOLVED so the next
            # start looks it up by tag instead of guessing.
            if not settled:
                self._dispatch_write(tag, leg, transaction_type, qty,
                                    limit_price, phase, state="UNRESOLVED",
                                    error=f"{type(e).__name__}: {e}")
            raise

    def _await_fill(
        self, order_id: str, fallback: float, wait_sec: float,
        expected_qty: Optional[int] = None,
    ) -> dict:
        """Short, non-raising version of _get_fill_price for the exit ladder.

        v62 / P59-11: when expected_qty is set, require filled_quantity ≥ qty
        (missing filled is not a confirmed fill — same rule as entry).
        """
        deadline = time_module.monotonic() + max(1.0, float(wait_sec))
        last_status = ""
        while True:
            try:
                details = self.client.get_order_details(order_id) or {}
                status  = str(
                    details.get("status") or details.get("order_status") or ""
                ).strip().lower()
                last_status = status or last_status
                price  = float(details.get("average_price") or 0.0)
                filled_raw = details.get("filled_quantity")
                pending = details.get("pending_quantity")
                try:
                    filled = float(filled_raw) if filled_raw is not None else None
                except (TypeError, ValueError):
                    filled = None

                if status in self._TERMINAL_BAD:
                    return {"state": "BAD", "price": 0.0, "status": status}

                qty_ok = True
                if expected_qty is not None:
                    if filled is None:
                        qty_ok = False
                    elif float(filled) + 1e-9 < float(expected_qty):
                        qty_ok = False

                pending_ok = pending is None or float(pending or 0) == 0
                if (
                    status in self._TERMINAL_OK
                    and price > 0
                    and pending_ok
                    and qty_ok
                ):
                    return {
                        "state": "FILLED",
                        "price": price,
                        "status": status,
                        "filled_qty": filled,
                    }
                if (
                    filled is not None
                    and filled > 0
                    and price > 0
                    and pending_ok
                    and qty_ok
                ):
                    return {
                        "state": "FILLED",
                        "price": price,
                        "status": status,
                        "filled_qty": filled,
                    }
                # Terminal OK but short/missing qty → treat as still open so
                # cancel-confirm / escalate can run (do not book partial CLOSE).
                if status in self._TERMINAL_OK and not qty_ok:
                    last_status = f"{status}_partial_or_qty_missing"
            except Exception as e:
                self.logger.debug(f"fill poll failed for {order_id}: {e}")
            if time_module.monotonic() >= deadline:
                return {"state": "OPEN", "price": 0.0,
                        "status": last_status or "unknown"}
            time_module.sleep(0.5)

    def _cancel_and_confirm(self, order_id: str, leg: dict) -> dict:
        """Cancel a resting exit order and prove what happened.

        Returns {"state": "CANCELLED"}, {"state": "FILLED", "price": p} when the
        order filled in the gap, or {"state": "UNKNOWN"}. Only the first may be
        followed by a re-quote: escalating on top of a live order would double
        the exit, and treating an unresolved cancel as a failure while the
        exchange filled the leg would leave a closed leg recorded as open.
        """
        try:
            self.client.cancel_order(order_id)
        except UpstoxAPIError as e:
            status = str((getattr(e, "response_body", "") or ""))[:160]
            details = {}
            try:
                details = self.client.get_order_details(order_id) or {}
            except Exception:
                pass
            st = str(details.get("status") or "").strip().lower()
            price = float(details.get("average_price") or 0.0)
            if st in self._TERMINAL_OK and price > 0:
                return {"state": "FILLED", "price": price}
            if st == "cancelled" or "UDAPI1109" in status:
                return {"state": "CANCELLED"}
            return {"state": "UNKNOWN", "status": st or status or "unknown"}
        for _ in range(4):
            try:
                details = self.client.get_order_details(order_id) or {}
            except Exception:
                details = {}
            st    = str(details.get("status") or "").strip().lower()
            price = float(details.get("average_price") or 0.0)
            if st == "cancelled":
                return {"state": "CANCELLED"}
            if st in self._TERMINAL_OK and price > 0:
                return {"state": "FILLED", "price": price}
            time_module.sleep(0.5)
        return {"state": "UNKNOWN", "status": "cancel not confirmed"}

    def _persist_leg_remaining_qty(
        self, leg: dict, remaining: int, done_qty: int, done_value: float
    ) -> None:
        """After a part-filled exit, shrink the leg's open qty in the book so
        a later exit sends only what the broker still holds."""
        avg = (done_value / done_qty) if done_qty > 0 else 0.0
        msg = (
            f"leg {leg.get('leg_id')} {leg.get('strike')}"
            f"{str(leg.get('option_type', '')).upper()}: {done_qty} already "
            f"exited @ avg {avg:.2f}; open qty now {remaining}"
        )
        self.logger.critical(f"[LIVE] EXIT PARTIAL PERSIST: {msg}")
        self._alert("CRITICAL", f"partial exit — {msg}")
        db = getattr(self, "db", None)
        if db is None or not leg.get("leg_id") or remaining < 0:
            return
        try:
            db.update("position_legs", {"qty": int(remaining)},
                      {"leg_id": leg["leg_id"]})
        except Exception as e:
            self.logger.critical(
                f"could not persist remaining qty for leg {leg.get('leg_id')}: "
                f"{e} — check the broker before the next exit"
            )

    def _unwind_partial_entry(
        self, leg: dict, chain: dict, lots: int, order_id: str,
        tag: Optional[str], transaction_type: str, qty: int,
        cause: Exception,
    ) -> None:
        """An entry that failed may still have part-filled. The engine books
        nothing for a failed leg, so any filled piece is flattened here at
        once rather than left at the broker with no stop."""
        filled, px, status = self._order_fill_state(order_id)
        filled = min(max(filled, 0), qty)
        if filled <= 0:
            return
        describe = (
            f"{transaction_type} {str(leg.get('option_type', '')).upper()} "
            f"{float(leg.get('strike', 0) or 0):.0f}"
        )
        if status not in self._TERMINAL_BAD and status not in self._TERMINAL_OK:
            # Order may still be live: unwinding now could leave more behind.
            msg = (
                f"entry {describe} order {order_id} part-filled {filled}/{qty} "
                f"and is still '{status or 'unknown'}' after failure ({cause}) "
                f"— NOT tracked by the engine; cancel and flatten by hand"
            )
            self.logger.critical(f"[LIVE] {msg}")
            self._alert("CRITICAL", msg)
            return
        self.logger.critical(
            f"[LIVE] ENTRY PARTIAL: {describe} order {order_id} filled "
            f"{filled}/{qty} @ {px:.2f} before failing ({cause}); unwinding"
        )
        unwind_leg = {
            **leg, "qty": filled, "entry_price": px or float(
                leg.get("exec_price", 0) or 0),
        }
        try:
            out = self.execute_leg_exit(unwind_leg, chain, lots)
            if tag:
                self._dispatch_write(
                    tag, leg, transaction_type, filled, px, "ENTRY",
                    order_id=order_id, state="PARTIAL_UNWOUND",
                )
            self._alert(
                "CRITICAL",
                f"entry {describe} part-filled {filled}/{qty} and was unwound "
                f"@ {float(out.get('fill_price') or 0):.2f} (entry {px:.2f})",
            )
        except Exception as ue:
            msg = (
                f"entry {describe} part-filled {filled}/{qty} @ {px:.2f}; "
                f"UNWIND FAILED ({ue}) — {filled} qty held at the broker with "
                f"no engine stop; flatten by hand"
            )
            self.logger.critical(f"[LIVE] {msg}")
            self._alert("CRITICAL", msg)

    def _order_fill_state(self, order_id: str) -> Tuple[int, float, str]:
        """(filled_qty, average_price, status) for an order; (0, 0, '') when
        the broker cannot answer. A cancelled/rejected order may still carry
        a partial fill — callers must account for it before re-sending."""
        if not order_id:
            return 0, 0.0, ""
        for _ in range(3):
            try:
                d = self.client.get_order_details(order_id) or {}
                st = str(d.get("status") or d.get("order_status") or "").strip().lower()
                try:
                    f = int(float(d.get("filled_quantity") or 0))
                except (TypeError, ValueError):
                    f = 0
                try:
                    px = float(d.get("average_price") or 0.0)
                except (TypeError, ValueError):
                    px = 0.0
                return f, px, st
            except Exception:
                time_module.sleep(0.4)
        return 0, 0.0, ""

    def _escalate_exit_price(
        self, chain: dict, leg: dict, transaction_type: str, fallback: float,
        attempt: int,
    ) -> float:
        """Re-quote a stuck exit through the market-protection price.

        MARKET orders are not processed from the API, so the only way to force
        an exit is a LIMIT far enough through the book to cross it, priced
        against LTP rather than against a bid that stopped answering.
        """
        strike   = float(leg.get("strike", 0))
        opt_type = str(leg.get("option_type", ""))
        opt      = chain.get(strike, {}).get(opt_type, {}) if chain else {}
        ltp = float(opt.get("ltp", 0) or 0) or float(opt.get("bid", 0) or 0) \
            or float(opt.get("ask", 0) or 0) or fallback
        pct = float(getattr(self.config, "market_protection_pct", 2.0))
        pct = pct * (1.0 + 0.5 * max(0, attempt - 1))
        price = self.client.synthetic_market_price(ltp, transaction_type, pct)
        return price if price > 0 else self._aggressive_limit_price(
            chain, strike, opt_type, transaction_type, fallback
        )

    def execute_leg_entry(
        self, leg: dict, lots: int, chain: dict
    ) -> dict:
        """Place a live entry order."""
        instrument_key = self._resolve_instrument_key(leg, chain)
        if not instrument_key:
            raise RuntimeError(
                f"No instrument_key for leg {leg['strike']} {leg['option_type']}"
            )

        qty              = lots * self.config.lot_size
        transaction_type = "SELL" if leg["action"] == "SELL" else "BUY"
        # Cross 5 ticks on both sides: thin BUY limits (ask+2) were timing
        # out unfilled then cancelled (live 2026-10-12 PUT 22500).
        # SELL keeps 5 so a one-tick stale bid does not bounce as rejected.
        _agg = 5
        fallback_px = float(leg.get("exec_price", 0) or 0)
        limit_price = self._aggressive_limit_price(
            chain, leg["strike"], leg["option_type"],
            transaction_type, fallback_px, aggressiveness=_agg,
        )

        placed = self._place_order_reconciled(
            instrument_key=instrument_key, leg=leg,
            transaction_type=transaction_type, qty=qty,
            limit_price=limit_price, phase="ENTRY",
        )
        order_id = placed.get("order_id", "")

        self.logger.info(
            f"[LIVE] ENTRY ORDER: {transaction_type} {leg['option_type'].upper()} "
            f"{leg['strike']:.0f} ×{lots} @ limit={limit_price:.2f} "
            f"order_id={order_id} tag={placed.get('tag')}"
            + (" (reconciled after lost response)" if placed.get("reconciled") else "")
        )

        # Broker order-index lag: order_details can 404 (UDAPI100010) for
        # a few hundred ms after place (live 2026-10-01). Brief settle
        # before the fill poll avoids a false "not found" on attempt 1.
        if order_id and not self.config.paper_trade_mode:
            time_module.sleep(0.45)

        fill_price = float(placed.get("fill_price") or 0.0)
        if fill_price <= 0:
            try:
                fill_price = self._work_entry_order(
                    order_id=order_id,
                    instrument_key=instrument_key,
                    transaction_type=transaction_type,
                    qty=qty,
                    initial_price=limit_price,
                    fallback=fallback_px,
                )
            except Exception as entry_exc:
                self._unwind_partial_entry(
                    leg, chain, lots, order_id, placed.get("tag"),
                    transaction_type, qty, entry_exc,
                )
                raise

        tag = placed.get("tag")
        if tag and fill_price > 0:
            # Confirmed fill booked into the entry path — leave the ledger
            # terminal so startup reconcile does not treat this as an orphan.
            self._dispatch_write(
                tag, leg, transaction_type, qty, fill_price, "ENTRY",
                order_id=order_id, state="BOOKED",
            )
        return {
            "order_id":   order_id,
            "fill_price": fill_price,
            "status":     "FILLED",
            "tag":        tag,
            "qty":        qty,
        }

    def execute_leg_exit(
        self, leg: dict, chain: dict, lots: int
    ) -> dict:
        """Place a live exit order, escalating if the book stops answering.

        A resting exit order is never simply abandoned: the ladder cancels it,
        confirms the cancellation, and only then re-quotes deeper. Two live
        orders on one leg would exit twice, which at this size is worse than
        exiting a cycle late.
        """
        instrument_key = self._resolve_instrument_key(leg, chain)
        if not instrument_key:
            raise RuntimeError(
                f"No instrument_key for leg {leg['strike']} {leg['option_type']}"
            )

        qty              = lots * self.config.lot_size
        # Prefer the booked leg quantity when present (partial-entry promote).
        try:
            _leg_qty = int(leg.get("qty") or leg.get("quantity") or 0)
            if _leg_qty > 0:
                qty = _leg_qty
        except (TypeError, ValueError):
            pass
        # Exit is reverse of entry action
        transaction_type = "BUY" if leg["action"] == "SELL" else "SELL"
        fallback         = float(leg.get("entry_price", 0) or 0)
        limit_price      = self._aggressive_limit_price(
            chain, float(leg.get("strike", 0)), str(leg.get("option_type", "")),
            transaction_type, fallback
        )

        try:
            escalate = int(getattr(self.config, "exit_escalation_attempts", 1))
        except (TypeError, ValueError):
            escalate = 1
        attempts   = 1 + max(0, min(escalate, 3))
        try:
            wait_sec = float(getattr(self.config, "exit_escalate_after_sec", 6.0))
        except (TypeError, ValueError):
            wait_sec = 6.0
        if not bool(getattr(self.config, "exit_escalation_enabled", True)):
            attempts = 1
        describe = (
            f"{transaction_type} {str(leg.get('option_type', '')).upper()} "
            f"{float(leg.get('strike', 0) or 0):.0f} ×{lots}"
        )

        last_state = ""
        # Partial fills from cancelled attempts: only the remainder is re-sent,
        # and the booked price is the quantity-weighted average of all pieces.
        leg_qty = qty
        done_qty = 0
        done_value = 0.0

        def _blend(px: float, q: int) -> float:
            tot = done_qty + q
            return round((done_value + px * q) / tot, 2) if tot > 0 else px

        for attempt in range(attempts):
            try:
                placed = self._place_order_reconciled(
                    instrument_key=instrument_key, leg=leg,
                    transaction_type=transaction_type, qty=qty,
                    limit_price=limit_price, phase="EXIT",
                )
            except (UpstoxAPIError, OrderNotPlaced) as e:
                # A rejected price or an order the broker confirms does not
                # exist can both be re-tried safely at a deeper price; an
                # unknown-fate error cannot, so it is left to the caller.
                fatal = isinstance(e, UpstoxAPIError) and e.status_code != 400
                if fatal or attempt + 1 >= attempts:
                    if done_qty > 0:
                        self._persist_leg_remaining_qty(
                            leg, qty, done_qty, done_value
                        )
                    raise
                limit_price = self._escalate_exit_price(
                    chain, leg, transaction_type, fallback, attempt + 2
                )
                self.logger.warning(
                    f"[LIVE] EXIT ESCALATION: {describe} rejected "
                    f"({str(e)[:90]}); re-quoting {limit_price:.2f}"
                )
                self._alert(
                    "WARNING",
                    f"exit {describe} rejected ({str(e)[:90]}); re-quoting "
                    f"{limit_price:.2f}",
                )
                continue
            order_id = placed.get("order_id", "")
            self.logger.info(
                f"[LIVE] EXIT ORDER: {describe} @ limit={limit_price:.2f} "
                f"order_id={order_id} tag={placed.get('tag')}"
                + (" (reconciled after lost response)" if placed.get("reconciled") else "")
            )

            fill_price = float(placed.get("fill_price") or 0.0)
            if fill_price <= 0:
                fill_price = self._work_entry_order(
                    order_id=order_id,
                    instrument_key=instrument_key,
                    transaction_type=transaction_type,
                    qty=qty,
                    initial_price=limit_price,
                    fallback=fallback,
                    max_wait_sec=max(wait_sec, 12.0),
                    phase="EXIT",
                    cancel_on_timeout=False,
                )
                if fill_price <= 0:
                    last_state = "open after adaptive repricing"

            if fill_price > 0:
                tag = placed.get("tag")
                if tag:
                    self._dispatch_write(
                        tag, leg, transaction_type, qty, fill_price, "EXIT",
                        order_id=order_id, state="BOOKED",
                    )
                return {
                    "order_id":   order_id,
                    "fill_price": _blend(fill_price, qty),
                    "status":     "FILLED",
                    "tag":        tag,
                }

            # Nothing may be left resting at the broker: an order that fills
            # after this method returns would make the next cycle's exit a
            # double exit. So every unfilled attempt is cancelled and the
            # cancellation confirmed, including the last one.
            final_try = attempt + 1 >= attempts
            if str(placed.get("state") or "") == "BAD":
                confirmed = {"state": "CANCELLED"}
            else:
                confirmed = self._cancel_and_confirm(order_id, leg)
            if confirmed.get("state") == "FILLED":
                price = float(confirmed.get("price") or 0.0)
                if price > 0:
                    self.logger.warning(
                        f"exit order {order_id} filled while being cancelled at "
                        f"{price:.2f} — booking that fill rather than re-quoting"
                    )
                    tag = placed.get("tag")
                    if tag:
                        self._dispatch_write(
                            tag, leg, transaction_type, qty, price, "EXIT",
                            order_id=order_id, state="BOOKED",
                        )
                    return {
                        "order_id":   order_id,
                        "fill_price": _blend(price, qty),
                        "status":     "FILLED",
                        "tag":        tag,
                    }
            if confirmed.get("state") == "CANCELLED":
                # A cancelled order can still have part-filled: count it so
                # the next attempt sends only what is still held.
                _pf, _ppx, _ = self._order_fill_state(order_id)
                _pf = min(max(_pf, 0), qty)
                if _pf > 0:
                    done_value += (_ppx if _ppx > 0 else limit_price) * _pf
                    done_qty += _pf
                    qty -= _pf
                    self.logger.critical(
                        f"[LIVE] EXIT PARTIAL: {describe} order {order_id} "
                        f"filled {_pf} before cancel; {qty} of {leg_qty} "
                        f"still to exit"
                    )
                    self._alert(
                        "CRITICAL",
                        f"exit {describe} part-filled {_pf}/{leg_qty}; "
                        f"re-quoting only the remaining {qty}",
                    )
                    if qty <= 0:
                        return {
                            "order_id":   order_id,
                            "fill_price": round(done_value / done_qty, 2),
                            "status":     "FILLED",
                            "tag":        placed.get("tag"),
                        }
            if confirmed.get("state") != "CANCELLED":
                if done_qty > 0:
                    self._persist_leg_remaining_qty(leg, qty, done_qty, done_value)
                raise RuntimeError(
                    f"exit order {order_id} for {describe} is unaccounted for "
                    f"(status={last_state or 'unknown'}, "
                    f"cancel={confirmed.get('state')}); leg left OPEN so no "
                    f"second exit is sent - resolve at the broker before the "
                    f"next cycle"
                )
            if final_try:
                if done_qty > 0:
                    # Persist the smaller open quantity so the next cycle's
                    # exit cannot re-sell what has already gone.
                    self._persist_leg_remaining_qty(leg, qty, done_qty, done_value)
                raise RuntimeError(
                    f"exit for {describe} not filled after {attempts} attempt(s) "
                    f"and cancelled (last status={last_state or 'unknown'}); "
                    f"leg left OPEN for the next cycle"
                    + (f" with {qty} of {leg_qty} still held" if done_qty > 0 else "")
                )


            attempt_no   = attempt + 2
            new_price    = self._escalate_exit_price(
                chain, leg, transaction_type, fallback, attempt_no
            )
            self._alert(
                "WARNING",
                f"exit {describe} unfilled after {wait_sec:.0f}s "
                f"(status={last_state or 'unknown'}); cancelled and re-quoting "
                f"{new_price:.2f} (was {limit_price:.2f})",
            )
            self.logger.warning(
                f"[LIVE] EXIT ESCALATION: {describe} cancelled at "
                f"{limit_price:.2f}, re-quoting {new_price:.2f}"
            )
            limit_price = new_price

        raise RuntimeError(
            f"exit for {describe} not filled after {attempts} attempt(s) "
            f"(last status={last_state or 'unknown'})"
        )


# ─────────────────────────────────────────────────────────────────────────────
# EXECUTION ENGINE
# ─────────────────────────────────────────────────────────────────────────────

class ExecutionEngine:
    """
    Order execution and position lifecycle management.

    Responsibilities:
    1. Pre-trade validation (delta/vega limits, chain freshness, price drift)
    2. Entry execution (paper or live)
    3. Position monitoring with 7-priority exit system
    4. Exit execution with P&L computation
    5. Transaction cost computation (STT, exchange, SEBI, stamp, brokerage, GST)
    6. State management (daily P&L, capital, consecutive stops)
    7. Exit quality logging for calibration feedback

    Exit Priority System (NEVER close on regime label change):
    Priority 1: Short leg delta > 0.40 → CLOSE_STOP
    Priority 2: Spot within 40pts of short strike → CLOSE_STOP
    Priority 3: Price stop = 0.30 × opening straddle → CLOSE_STOP
    Priority 4: Profit lock at 40% (DTE0) or 25% (DTE1+) → move stop to breakeven
    Priority 5: Cheap buyback — short leg ≤ 2pts after 13:00 → CLOSE_TARGET
    Priority 6: Time-based target → CLOSE_TARGET
    Priority 7: Hard exit at 15:00 → HARD_EXIT_15:00

    NEVER close on:
    - Regime label change
    - VIX noise
    - Parkinson RV anomaly
    - ABORT signal (ABORT only blocks NEW entries)
    """

    def __init__(
        self,
        config:         Config,
        db:             Database,
        market_engine:  MarketDataEngine,
        cal_engine:     CalibrationEngine,
        client:         UpstoxClient,
        logger,
        fill_model=None,
        abort_mirror=None,
    ):
        self.config        = config
        self.db            = db
        self.market_engine = market_engine
        self.cal_engine    = cal_engine
        self.logger        = logger
        # Held here as well as in the executor: the safety paths on this class
        # (margin pre-flight, flatten verification, cancel-all) must be able to
        # ask the broker directly instead of trusting local bookkeeping.
        self.client        = client
        self.notifier      = (
            AlertNotifier(config) if not config.paper_trade_mode else None
        )
        self._chain_by_expiry: dict = {}
        self.fill_model = fill_model
        self.abort_mirror = abort_mirror

        self._ensure_extra_columns()

        if config.paper_trade_mode:
            self.executor = PaperOrderExecutor(
                config, logger, fill_model=fill_model
            )
            logger.info("ExecutionEngine: PAPER TRADE mode.")
        else:
            self.executor = LiveOrderExecutor(
                config, client, logger, db=db, notifier=self.notifier
            )
            logger.warning(
                "ExecutionEngine: LIVE TRADING mode — REAL ORDERS WILL BE PLACED."
            )

    def _chain_for_position(self, position: dict) -> dict:
        """v64: mark/exit on the position's own expiry chain (live≡BT).

        Crossing a Tuesday 0DTE listing must not reprice a weekly book on
        the wrong series (measured 2026-09-08 in BT; same risk live).
        """
        chain = self.market_engine.last_chain or {}
        try:
            _cache = getattr(self, "_chain_by_expiry", None) or {}
            _want = str(position.get("target_expiry") or "")[:10]
            if _want and _want in _cache:
                return _cache[_want]
            _ax = self.market_engine.state.get("actual_expiry")
            if _want and _ax is not None and str(_ax)[:10] != _want:
                # Wrong active series and no cache — refuse to invent marks
                return {}
        except Exception:
            pass
        return chain

    # ─────────────────────────────────────────────────────────────────────
    # ALERTING
    # ─────────────────────────────────────────────────────────────────────

    def _alert(self, level: str, text: str) -> None:
        """Page a human when the engine can no longer help itself.

        Never allowed to raise: an alerting failure must not become a trading
        failure, and must not abort a flatten that is already in progress.
        """
        try:
            getattr(self.logger, {"CRITICAL": "critical",
                                 "WARNING": "warning"}.get(level, "info"))(text)
        except Exception:
            pass
        try:
            if self.notifier is not None:
                self.notifier.send(text, level)
        except Exception:
            pass


    # ─────────────────────────────────────────────────────────────────────
    # SCHEMA
    # ─────────────────────────────────────────────────────────────────────

    def _ensure_extra_columns(self) -> None:
        """Add any columns that may be missing from older database versions."""
        extra = [
            # v7: monitor_position() writes the liquidation mark on every
            # cycle and MainEngine.compute_unrealized_pnl() reads it, but the
            # column exists in neither SCHEMA_SQL nor MIGRATION_SQL - it was
            # only ever created by MarketDataEngine._ensure_extra_columns().
            # That made the exit ladder depend on another engine having been
            # constructed first: build an ExecutionEngine against a fresh book
            # on its own (a tool, a test, a refactor) and the first
            # monitor_position() raises sqlite3.OperationalError, which the
            # main loop catches as "UNHANDLED ERROR in run_one_cycle" - so
            # every cycle fails and no position is ever monitored or exited.
            # Ensure it here too; ensure_column is a no-op when it exists.
            ("positions", "last_liquidation_premium", "REAL"),
            # v7: the credit the FILLS booked, written at close next to the
            # planned credit the strategy engine priced the trade with, so
            # the two can always be compared after the fact.
            ("positions", "entry_credit_realised",   "REAL"),
            ("positions", "profit_lock_activated",   "INTEGER DEFAULT 0"),
            ("positions", "profit_lock_stop_level",  "REAL"),
            # Debit HWM: best mid value seen while long; drives fat-winner trail.
            ("positions", "peak_debit_value",        "REAL"),
            # Timestamp of last HWM print — fade harvest waits until peak ages.
            ("positions", "peak_debit_at",           "TEXT"),
            # Best (lowest) credit liquidation mark — winner give-back trail.
            ("positions", "peak_credit_liq",         "REAL"),
            ("positions", "exit_priority",           "INTEGER"),
            ("positions", "price_stop_level_call",   "REAL"),
            ("positions", "price_stop_level_put",    "REAL"),
            ("positions", "is_borderline_sell",      "INTEGER DEFAULT 0"),
            ("positions", "opening_straddle_at_entry","REAL"),
            ("positions", "entry_vrp_smoothed",      "REAL"),
            ("positions", "vol_regime_at_entry",     "TEXT"),
            ("positions", "price_regime_at_entry",   "TEXT"),
            ("positions", "positioning_at_entry",    "TEXT"),
            ("positions", "confidence_score_at_entry","REAL"),
            ("trade_exits", "exit_priority",         "INTEGER"),
            ("trade_exits", "exit_priority_name",    "TEXT"),
            ("trade_exits", "pnl_15min_after_exit",  "REAL"),
            # v7: execute_close() has written these two into trade_exits since
            # it was first drafted, but neither SCHEMA_SQL nor MIGRATION_SQL
            # declared them, so the INSERT raised "no column named exit_adx"
            # on every single close and the row was dropped (caught and logged
            # as a warning). The exit audit table was therefore always empty -
            # the 2026-09-11 paper book holds 2 CLOSED positions and 0
            # trade_exits rows - and every query that joins trade_exits
            # silently returned nothing. Declared in core.py too; ensured here
            # so an existing book is repaired on the next engine start.
            ("trade_exits", "exit_adx",              "REAL"),
            ("trade_exits", "exit_vwap_dist",        "REAL"),
        ]
        for table, col, coltype in extra:
            self.db.ensure_column(table, col, coltype)

    # ─────────────────────────────────────────────────────────────────────
    # POSITION QUERIES
    # ─────────────────────────────────────────────────────────────────────

    def _get_open_positions(self, trading_date: Optional[str] = None) -> List[dict]:
        """Return OPEN positions.

        v58: default is ALL open rows (any trading_date) so startup reconcile,
        monitor, EOD and watchdog cannot miss prior-day leftovers. Pass
        trading_date=today for day-scoped reports.
        """
        if trading_date is None:
            return self.db.query(
                "SELECT * FROM positions WHERE status='OPEN' "
                "ORDER BY trading_date, entry_time"
            )
        return self.db.query(
            "SELECT * FROM positions WHERE trading_date=? AND status='OPEN'",
            (trading_date,),
        )

    def _get_todays_open_positions(self) -> List[dict]:
        return self._get_open_positions(today_ist().isoformat())

    def _get_position_legs(self, position_id: str) -> List[dict]:
        """Return all legs for a position."""
        return self.db.query(
            "SELECT * FROM position_legs WHERE position_id=?",
            (position_id,),
        )

    # ─────────────────────────────────────────────────────────────────────
    # TRANSACTION COST COMPUTATION
    # ─────────────────────────────────────────────────────────────────────

    def _compute_transaction_costs(
        self,
        legs:   List[dict],
        lots:   int,
        action: str,  # "ENTRY" or "EXIT"
    ) -> dict:
        """
        Compute all transaction costs for a set of legs.

        For ENTRY: STT on sell side, stamp on buy side
        For EXIT:  the sides are the MIRROR IMAGE - a leg that was sold at
                   entry is bought back, and a leg that was bought is sold -
                   and STT is levied on the SALE of an option, so on exit it
                   belongs to the legs that were originally BOUGHT.

        Returns dict with total_rupees and detailed breakdown.
        """
        C02        = self.config.lot_size
        sell_value = buy_value = 0.0
        num_orders = len(legs)
        # v7: `action` used to be accepted and ignored, and the classification
        # below read leg["action"] - the ENTRY side - for both phases. On an
        # exit that charges STT to the buy-backs (which pay no STT) and stamp
        # duty to the sales (which pay no stamp), while the turnover-based
        # charges stay right, so the error is invisible in the total's
        # magnitude and only shows up when the live book is reconciled
        # against the replay: StrategyEngine._compute_costs() and
        # BacktestRunner._close() both pass the CLOSING side, so the same
        # trade cost Rs 2.27 more live than in replay on a 4-lot bear call
        # spread (STT Rs 3.12 charged where Rs 0.78 was due).
        closing = str(action or "").strip().upper() == "EXIT"

        for leg in legs:
            # Use fill price for cost computation
            price = float(
                leg.get("fill_price") or
                leg.get("exit_price") or
                leg.get("entry_price") or
                leg.get("exec_price") or 0
            )
            if price <= 0:
                continue

            qty           = lots * C02
            premium_value = price * qty

            side = str(leg.get("action") or "").strip().upper()
            if closing:
                side = "BUY" if side.startswith("S") else "SELL"

            if side == "SELL":
                sell_value += premium_value
            else:
                buy_value += premium_value

        turnover = sell_value + buy_value
        if turnover <= 0:
            return {"total_rupees": 0.0, "breakdown": {}}

        # STT: on sell side only (options)
        stt = sell_value * self.config.stt_options_sell

        # Exchange transaction charge
        exchange = turnover * self.config.exchange_txn_rate

        # SEBI turnover fee
        sebi = turnover * self.config.sebi_rate

        # Stamp duty: on buy side only
        stamp = buy_value * self.config.stamp_duty_buy_options

        # Brokerage: fixed per order
        brokerage = self.config.brokerage_per_order * num_orders

        # GST: 18% on brokerage + exchange + SEBI
        gst = (brokerage + exchange + sebi) * 0.18

        total = stt + exchange + sebi + stamp + brokerage + gst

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

    # ─────────────────────────────────────────────────────────────────────
    # MARK PRICE
    # ─────────────────────────────────────────────────────────────────────

    def _get_mark_price(self, leg: dict, chain: dict) -> float:
        """
        Get current mark price for a leg from the live chain.
        Uses mid-price if bid/ask available, falls back to LTP, then entry price.
        """
        if not chain:
            return float(leg.get("entry_price", 0) or 0)

        strike   = float(leg.get("strike", 0))
        opt_type = str(leg.get("option_type", ""))
        opt      = chain.get(strike, {}).get(opt_type, {})

        if not opt:
            return float(leg.get("entry_price", 0) or 0)

        bid = float(opt.get("bid", 0) or 0)
        ask = float(opt.get("ask", 0) or 0)
        ltp = float(opt.get("ltp", 0) or 0)

        if bid > 0 and ask > 0:
            return (bid + ask) / 2.0
        if ltp > 0:
            return ltp
        if bid > 0:
            return bid
        if ask > 0:
            return ask
        return float(leg.get("entry_price", 0) or 0)

    def _liquidation_premium(
        self, legs: List[dict], chain: dict
    ) -> float:
        """
        v3.1: the premium the position can ACTUALLY be closed at right now.

        _compute_current_premium marks at the mid. That is the correct number
        to report, but it is the wrong number to make a profit-taking decision
        on: closing a credit structure means BUYING BACK the shorts at the ask
        and SELLING the longs at the bid. Deciding targets on the mid meant
        the engine repeatedly declared a target reached, sent the exit, and
        filled worse — systematically converting the modelled edge into
        slippage, trade after trade, in a way that never shows up as a losing
        decision anywhere in the logs.

        Shorts are therefore marked at the ask and longs at the bid.
        """
        premium = 0.0
        for leg in legs:
            if leg.get("leg_status") != "OPEN":
                continue
            strike   = float(leg.get("strike", 0))
            opt_type = str(leg.get("option_type", ""))
            opt      = chain.get(strike, {}).get(opt_type, {}) if chain else {}
            bid = float(opt.get("bid", 0) or 0)
            ask = float(opt.get("ask", 0) or 0)
            if leg["action"] == "SELL":
                mark = ask if ask > 0 else self._get_mark_price(leg, chain)
                premium += mark
            else:
                mark = bid if bid > 0 else self._get_mark_price(leg, chain)
                premium -= mark
        return premium

    def _round_trip_cost_pts(self, legs: List[dict], chain: dict) -> float:
        """
        v3.1: approximate cost, in premium points, of closing this position
        (statutory charges, brokerage and crossing the spread). Used to floor
        the profit lock and the 0DTE de-risk ladder so that "taking a small
        profit" is a profit AFTER costs rather than a rounding error that pays
        the broker and the exchange.
        """
        C02 = float(self.config.lot_size or 1)
        live = [l for l in legs if l.get("leg_status") != "CLOSED"]
        n_legs = max(len(live), 1)
        # v7: brokerage carries 18% GST like every other charge in this
        # repository (_compute_transaction_costs and
        # StrategyEngine._compute_costs both compute GST on
        # brokerage + exchange + sebi). It was the only cost line here that
        # was added net of GST.
        brokerage_pts = (self.config.brokerage_per_order * 1.18 * n_legs) / C02
        pct_pts = 0.0
        spread_pts = 0.0
        for leg in live:
            strike   = float(leg.get("strike", 0))
            opt_type = str(leg.get("option_type", ""))
            opt      = chain.get(strike, {}).get(opt_type, {}) if chain else {}
            bid = float(opt.get("bid", 0) or 0)
            ask = float(opt.get("ask", 0) or 0)
            if bid > 0 and ask > 0:
                mid = (bid + ask) / 2.0
                spread_pts += (ask - bid) / 2.0
            else:
                mid = float(leg.get("entry_price", 0) or 0)
                spread_pts += 0.35
            # On exit, STT applies to the legs being SOLD, i.e. the ones that
            # were originally bought.
            _stt = self.config.stt_options_sell if leg.get("action") == "BUY" else 0.0
            # v7: GST is levied on the exchange and SEBI charges (and on
            # brokerage, added separately below), never on STT - STT is a
            # tax, not a service. The 1.18 used to be applied to the whole
            # bracket, so the estimate charged 18% GST on a statutory tax,
            # and it disagreed with _compute_transaction_costs() and
            # StrategyEngine._compute_costs() in the same repository, both of
            # which compute GST as (brokerage + exchange + sebi) * 0.18.
            pct_pts += mid * (
                (self.config.exchange_txn_rate + self.config.sebi_rate) * 1.18
                + _stt
            )
        return round(brokerage_pts + pct_pts + spread_pts, 3)

    def _credit_capture_covers_friction(
        self,
        entry_credit: float,
        liq_premium: float,
        open_legs: List[dict],
        chain: dict,
        min_frac: float = 0.0,
    ) -> bool:
        """True when a credit harvest is still green after round-trip costs.

        Scratch rotations and early time-targets were booking 2–4% of credit
        then paying a second ticket's costs — the close printed CLOSE_TARGET
        while net rupees were red.
        """
        if float(entry_credit or 0.0) <= 0:
            return False
        achieved = float(entry_credit) - float(liq_premium)
        rt = self._round_trip_cost_pts(open_legs, chain)
        need = max(float(rt or 0.0), float(entry_credit) * max(min_frac, 0.0))
        return achieved + 1e-12 >= need

    def _compute_current_premium(
        self, legs: List[dict], chain: dict
    ) -> float:
        """
        Compute current total premium for a position.
        For SELL legs: mark price is what we'd pay to close
        For BUY legs: mark price is what we'd receive to close
        Premium = sum(sell_leg_marks) - sum(buy_leg_marks)
        """
        premium = 0.0
        for leg in legs:
            if leg.get("leg_status") != "OPEN":
                continue
            mark = self._get_mark_price(leg, chain)
            if leg["action"] == "SELL":
                premium += mark
            else:
                premium -= mark
        return premium

    # ─────────────────────────────────────────────────────────────────────
    # PRE-TRADE VALIDATION
    # ─────────────────────────────────────────────────────────────────────

    def validate_pre_trade(
        self, params: dict, signals: dict
    ) -> Tuple[str, dict]:
        """
        Final validation before order placement.
        Checks that market conditions haven't changed since strategy decision.

        Checks:
        1. Daily loss limit (including projected loss from this trade)
        2. Delta limit (portfolio delta after trade)
        3. Vega limit (portfolio vega after trade)
        4. Chain availability and freshness
        5. Leg-level validation (bid/ask, OI, spread, price drift)
        6. Credit decay (credit has not decayed > 20% since computed)
        7. Timing (still within entry window)
        8. Hard exit buffer (enough time before hard exit)

        Returns ("GO", updated_params) or ("NO_GO", {"reason": ...})
        """
        state       = self.market_engine.state
        current_cap = float(state.get("current_capital", self.config.starting_capital) or 0)

        if current_cap <= 0:
            return "NO_GO", {"reason": "current_capital_zero_or_negative"}

        # ── Check 0: order route (Upstox static IP) ───────────────────────
        # Set by MainEngine._check_order_route() or by a UDAPI1154 refusal.
        # Holding here keeps the day's 3 entry attempts for when the route
        # is fixed instead of spending them on orders that cannot be placed.
        _route_blk = getattr(self, "order_route_block", None)
        if _route_blk and not self.config.paper_trade_mode:
            return "NO_GO", {"reason": f"order_route_blocked_{_route_blk}"}

        # ── Check 1: Daily loss limit ─────────────────────────────────────
        daily_pnl  = float(state.get("daily_pnl", 0.0) or 0.0)
        daily_loss = max(0.0, -daily_pnl)
        daily_loss_pct = daily_loss / current_cap

        if daily_loss_pct >= self.config.max_daily_loss_pct:
            return "NO_GO", {
                "reason": f"daily_loss_{daily_loss_pct*100:.2f}pct_exceeds_limit"
            }

        # Soft limit: reduce size at 80% of daily loss limit
        size_adj = 1.0
        if daily_loss_pct >= self.config.max_daily_loss_pct * 0.80:
            size_adj = 0.50
            self.logger.info(
                f"Soft daily loss limit ({daily_loss_pct*100:.2f}%): reducing size 50%"
            )

        # Check projected daily loss
        # v3.2: total_max_risk is the stop-efficacy BLEND the strategy
        # engine sizes with - it already assumes the stop works most of
        # the time, so it is roughly half the real maximum loss. Asking
        # "could this trade breach the daily cap" with a number that
        # presumes the stop holds defeats the purpose of the question;
        # the daily loss limit exists for the days when it does not.
        trade_max_loss  = float(
            params.get("total_structural_risk")
            or params.get("total_max_risk", 0)
            or 0
        )
        projected_pct   = (daily_loss + trade_max_loss) / current_cap
        max_projected   = self.config.max_daily_loss_pct * 1.25

        final_lots = int(params.get("final_lots", 1) or 1)

        if projected_pct > max_projected:
            max_additional = (current_cap * max_projected) - daily_loss
            if max_additional <= 0:
                return "NO_GO", {"reason": "projected_daily_loss_would_exceed_limit"}
            max_loss_per_lot = float(params.get("max_loss_per_lot", 1) or 1)
            max_lots_by_daily = max(1, int(max_additional / max_loss_per_lot))
            if max_lots_by_daily < final_lots:
                self.logger.info(
                    f"Lots reduced {final_lots} → {max_lots_by_daily} for daily loss limit"
                )
                final_lots = max_lots_by_daily

        final_lots = max(1, int(final_lots * size_adj))

        # FORCE_LOTS: post-decision clamp so live entry cannot re-inflate size.
        _force = getattr(self.config, "force_lots", None)
        try:
            _force_n = int(_force) if _force is not None else 0
        except (TypeError, ValueError):
            _force_n = 0
        if _force_n >= 1 and _force_n != final_lots:
            self.logger.info(
                f"FORCE_LOTS: execution sizing {final_lots} → {_force_n}"
            )
            final_lots = _force_n
        # Conviction scale set by the strategy (counter-regime long) applies
        # after the clamp, so FORCE_LOTS stays the ceiling, not the size.
        try:
            _scale = float(params.get("size_scale") or 1.0)
        except (TypeError, ValueError):
            _scale = 1.0
        if 0 < _scale < 1:
            _scaled = max(1, int(round(final_lots * _scale)))
            if _scaled != final_lots:
                self.logger.info(
                    f"size_scale {_scale:g}: execution sizing {final_lots} → {_scaled}"
                )
            final_lots = _scaled

        # LONG_MIN_REWARD_RISK: the expected rest-of-day move must pay for the
        # stop. Off (0) by default.
        try:
            _rr_min = float(getattr(self.config, "long_min_reward_risk", 0.0) or 0.0)
        except (TypeError, ValueError):
            _rr_min = 0.0
        if (
            _rr_min > 0
            and str(params.get("strategy_name") or "") in ("LONG_CALL", "LONG_PUT")
        ):
            try:
                _leg0 = (params.get("legs") or [{}])[0]
                _px0 = float(_leg0.get("exec_price") or 0.0)
                _dl0 = abs(float(_leg0.get("delta") or 0.0))
                _stp = float(params.get("stop_premium") or 0.0)
                _em0 = float((signals or {}).get("expected_move_remaining_pts") or 0.0)
            except (TypeError, ValueError):
                _px0 = _dl0 = _stp = _em0 = 0.0
            _risk_pts = _px0 - _stp
            if _px0 > 0 and _risk_pts > 0 and _em0 > 0 and _dl0 > 0:
                _rr = _em0 * _dl0 / _risk_pts
                if _rr < _rr_min:
                    return "NO_GO", {
                        "reason": (
                            f"long_reward_risk_{_rr:.2f}_lt_{_rr_min:.2f}"
                            f"(em={_em0:.0f},delta={_dl0:.2f},stop={_risk_pts:.1f})"
                        )
                    }

        # LONG_FIXED_LOTS: long tickets trade a fixed size, applied last.
        try:
            _fixed_long = int(getattr(self.config, "long_fixed_lots", 0) or 0)
        except (TypeError, ValueError):
            _fixed_long = 0
        if (
            _fixed_long >= 1
            and str(params.get("strategy_name") or "") in ("LONG_CALL", "LONG_PUT")
        ):
            # The daily-loss rules may not shrink a fixed-size long, so inside
            # the soft-limit zone they refuse it instead. The projected-cap
            # refusal ("fixed lots would breach the daily loss cap") was
            # removed 2026-11-20 at the user's request: a fixed-size long now
            # enters at full size even when its worst case exceeds the 10%
            # projected daily-loss cap. The hard daily-loss limit (Check 1)
            # and the soft-zone refusal below still apply.
            if size_adj < 1.0:
                return "NO_GO", {
                    "reason": "long_fixed_lots_refused_soft_daily_loss_zone"
                }
            if final_lots != _fixed_long:
                self.logger.info(
                    f"LONG_FIXED_LOTS: execution sizing {final_lots} → {_fixed_long}"
                )
            final_lots = _fixed_long

        # ── Check 2: Chain availability ───────────────────────────────────
        chain = self.market_engine.last_chain
        if not chain:
            return "NO_GO", {"reason": "chain_unavailable_at_execution"}

        # ── Check 2b: long premium must fit the cash at the broker ────────
        # Live 2026-11-25: 10-lot LONG_CALL @220.8 needed ₹1,43,520 vs
        # ₹1,23,280 available → RMS reject, and the day's long was lost.
        # A long's margin is its full premium, so size down to what the
        # account can pay for instead of sending an order the RMS refuses.
        if (
            str(params.get("strategy_name") or "") in ("LONG_CALL", "LONG_PUT")
            and not self.config.paper_trade_mode
        ):
            _fit = self._long_lots_affordable(params, chain, final_lots)
            if _fit is not None:
                _lots_fit, _avail, _per_lot = _fit
                if _lots_fit < 1:
                    return "NO_GO", {
                        "reason": (
                            f"long_funds_insufficient_avail_{_avail:.0f}"
                            f"_per_lot_{_per_lot:.0f}"
                        )
                    }
                if _lots_fit < final_lots:
                    self.logger.warning(
                        f"LONG_FUNDS_FIT: lots {final_lots} → {_lots_fit} "
                        f"(available ₹{_avail:,.0f}, ≈₹{_per_lot:,.0f}/lot)"
                    )
                    final_lots = _lots_fit

        # ── Check 3: Leg-level validation ─────────────────────────────────
        for leg in params.get("legs", []):
            strike   = float(leg.get("strike", 0))
            opt_type = str(leg.get("option_type", ""))
            action   = str(leg.get("action", "SELL"))

            opt = chain.get(strike, {}).get(opt_type, {})
            if not opt:
                return "NO_GO", {"reason": f"leg_{strike:.0f}_{opt_type}_not_in_chain"}

            bid = float(opt.get("bid", 0) or 0)
            ask = float(opt.get("ask", 0) or 0)
            oi  = int(opt.get("oi",  0) or 0)

            if bid <= 0 and ask <= 0:
                return "NO_GO", {"reason": f"leg_{strike:.0f}_{opt_type}_no_bid_ask"}

            min_oi = 500 if action == "SELL" else 100
            if oi < min_oi:
                return "NO_GO", {"reason": f"leg_{strike:.0f}_{opt_type}_oi_{oi}_below_{min_oi}"}

            # v3.1: an 8% relative gate here was TIGHTER than the 15%/30%
            # gate the strategy engine used to build the trade, so sound
            # structures were computed and then discarded at the door — and a
            # Rs 1.50 protective wing quoted one tick wide reads as 6.7% and
            # could never pass reliably. Rupee-aware and aligned with
            # StrategyEngine._validate_leg.
            if bid > 0 and ask > 0:
                _mid_pt  = (bid + ask) / 2.0
                _rel_cap = 0.15 if action == "SELL" else 0.30
                _abs_cap = float(
                    getattr(self.config, "spread_abs_tolerance", 0.85)
                )
                if (ask - bid) > max(_mid_pt * _rel_cap, _abs_cap):
                    return "NO_GO", {
                        "reason": f"leg_{strike:.0f}_{opt_type}_spread_too_wide"
                    }

            # Price drift check: has price moved > 25% since strategy computed it?
            original_price = float(leg.get("exec_price", 0) or 0)
            current_price  = (bid + ask) / 2.0 if (bid > 0 and ask > 0) else 0.0
            if original_price > 0 and current_price > 0:
                drift = abs(current_price - original_price) / original_price
                if drift > 0.25:
                    return "NO_GO", {
                        "reason": f"leg_{strike:.0f}_{opt_type}_price_drifted_{drift*100:.0f}pct"
                    }

        # ── Check 4: Credit decay ─────────────────────────────────────────
        original_credit = float(params.get("entry_credit", 0) or 0)
        if original_credit > 0:
            current_gross = 0.0
            for leg in params.get("legs", []):
                strike   = float(leg.get("strike", 0))
                opt_type = str(leg.get("option_type", ""))
                action   = str(leg.get("action", "SELL"))
                opt      = chain.get(strike, {}).get(opt_type, {})
                if opt:
                    bid = float(opt.get("bid", 0) or 0)
                    ask = float(opt.get("ask", 0) or 0)
                    ltp = float(opt.get("ltp", 0) or 0)
                    if action == "SELL":
                        current_gross += bid if bid > 0 else ltp
                    else:
                        current_gross -= ask if ask > 0 else ltp

            if original_credit > 0 and current_gross < original_credit * 0.80:
                decay = (original_credit - current_gross) / original_credit
                return "NO_GO", {
                    "reason": f"credit_decayed_{decay*100:.0f}pct_since_computed"
                }

        # ── Check 5: Timing ───────────────────────────────────────────────
        current_time = now_ist().time()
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
        # CLEAN_LONG_V1 owns its window (09:45..13:30 bar closes, every day
        # including expiry); the session's day-label window does not apply.
        if str(params.get("selection_reason") or "").startswith("clean_long_v1:"):
            entry_start, entry_end = dtime(9, 45), dtime(13, 35)

        if current_time > entry_end:
            return "NO_GO", {"reason": f"past_entry_window_{entry_end}"}
        if current_time < entry_start:
            return "NO_GO", {"reason": f"before_entry_window_{entry_start}"}

        # ── Check 6: Hard exit buffer ─────────────────────────────────────
        try:
            hard_exit = datetime.strptime(
                state.get("hard_exit_time", "15:00"), "%H:%M"
            ).time()
        except Exception:
            hard_exit = self.config.hard_exit_time

        min_buffer = float(getattr(self.config, "credit_min_minutes_left", 90) or 90)
        # PATCH_V45: afternoon directional / fade credit uses the shorter
        # buffer so entries can reach ~14:25 on a 15:15 weekly flat.
        try:
            _aft_hhmm = str(getattr(
                self.config, "afternoon_credit_after_hhmm", "13:00") or "13:00")
            _aft_start = datetime.strptime(_aft_hhmm, "%H:%M").time()
        except Exception:
            _aft_start = dtime(13, 0)
        _sname_buf = str(params.get("strategy_name") or "")
        _is_dir = (
            "BULL_PUT" in _sname_buf or "BEAR_CALL" in _sname_buf
            or bool(params.get("afternoon_high_fade")
                    or params.get("afternoon_low_fade"))
        )
        if current_time >= _aft_start and _is_dir:
            min_buffer = float(getattr(
                self.config, "afternoon_credit_min_minutes_left", 50) or 50)
        dt1        = datetime.combine(today_ist(), current_time)
        dt2        = datetime.combine(today_ist(), hard_exit)
        mins_to_exit = (dt2 - dt1).total_seconds() / 60.0

        if str(params.get("selection_reason") or "").startswith("clean_long_v1:"):
            min_buffer = 0.0  # its own 15:00 exit is the time rule
        if mins_to_exit < min_buffer:
            return "NO_GO", {
                "reason": f"only_{mins_to_exit:.0f}min_before_hard_exit_need_{min_buffer:.0f}"
            }

        # ── Update params with validated lot count ────────────────────────
        params["final_lots"]    = final_lots
        params["total_max_risk"] = float(params.get("max_loss_per_lot", 0) or 0) * final_lots

        # ── Check 7: broker margin (live only, advisory by default) ───────
        # The engine's own estimate is a wing-based approximation, so this is
        # a warning lane, not a gate: blocking entries on a guess would strand
        # positions that have no other way out. gate mode refuses the entry.
        mode = str(getattr(self.config, "margin_preflight_mode", "warn") or "warn")
        if (
            mode != "off"
            and not self.config.paper_trade_mode
            and float(params.get("estimated_margin", 0) or 0) > 0
        ):
            available = self._broker_available_margin()
            if available is not None:
                need = float(params["estimated_margin"]) * 1.15
                if available < need:
                    msg = (
                        f"broker available margin Rs{available:,.0f} below the "
                        f"Rs{need:,.0f} this {final_lots}-lot entry needs "
                        f"({'gating' if mode == 'gate' else 'advisory'})"
                    )
                    if mode == "gate":
                        return "NO_GO", {"reason": f"margin_{msg}"}
                    self._alert("WARNING", msg)
                    params["margin_preflight_warning"] = round(need - available, 2)
                else:
                    params["margin_headroom_rupees"] = round(available - need, 2)

        return "GO", params

    def _long_lots_affordable(
        self, params: dict, chain: dict, lots: int
    ) -> Optional[Tuple[int, float, float]]:
        """(lots that fit, available ₹, ₹ per lot) for a long premium buy.

        Per-lot cost is the BUY leg's ask plus the 5-tick entry cross, with
        3% headroom for the limit walk. None when funds or the quote are
        unknown — the entry then proceeds as before (fail-open).
        """
        buys = [l for l in params.get("legs", []) if l.get("action") == "BUY"]
        if not buys:
            return None
        tick = float(getattr(self.config, "tick_size", 0.05) or 0.05)
        lot_size = int(getattr(self.config, "lot_size", 0) or 0)
        if lot_size <= 0:
            return None
        per_lot = 0.0
        for leg in buys:
            opt = chain.get(float(leg.get("strike", 0)), {}).get(
                str(leg.get("option_type", "")), {}
            )
            try:
                px = float(opt.get("ask") or 0.0) or float(opt.get("ltp") or 0.0)
            except (TypeError, ValueError, AttributeError):
                px = 0.0
            if px <= 0:
                px = float(leg.get("exec_price", 0) or 0)
            if px <= 0:
                return None
            per_lot += (px + 5 * tick) * lot_size * 1.03
        available = self._broker_available_margin()
        if available is None or per_lot <= 0:
            return None
        return min(int(lots), int(available // per_lot)), available, per_lot

    def _broker_available_margin(self) -> Optional[float]:
        """Live available margin, or None when it cannot be determined.

        v2 reports F&O margin under data.equity.available_margin; v3 renamed
        the field to available_to_trade.cash_available_to_trade.total. Both
        shapes are read so the check survives an endpoint upgrade in either
        direction. An API failure returns None: unknown headroom must never
        become a reason to stop unwinding a position.
        """
        try:
            data = self.client.get_funds_and_margin() or {}
        except Exception as e:
            self.logger.debug(f"margin pre-flight unavailable: {e}")
            return None
        candidates: List[float] = []
        equity = data.get("equity") if isinstance(data.get("equity"), dict) else {}
        for src in (equity, data):
            try:
                val = float(src.get("available_margin") or 0.0)
            except (TypeError, ValueError):
                val = 0.0
            if val > 0:
                candidates.append(val)
        try:
            at = (
                data.get("available_to_trade", {})
                .get("cash_available_to_trade", {})
                .get("total")
            )
            val = float(at or 0.0)
            if val > 0:
                candidates.append(val)
        except (TypeError, ValueError, AttributeError):
            pass
        return min(candidates) if candidates else None


    # ─────────────────────────────────────────────────────────────────────
    # ENTRY EXECUTION
    # ─────────────────────────────────────────────────────────────────────

    def _emergency_unwind(
        self, filled_legs: List[dict], lots: int, chain: dict
    ) -> bool:
        """
        Emergency unwind of partially filled entry.
        Returns True only when every filled leg was closed (or no legs).
        """
        if not filled_legs:
            return True
        all_ok = True
        for leg in filled_legs:
            try:
                self.executor.execute_leg_exit(leg, chain, lots)
                self.logger.warning(
                    f"Emergency unwind: closed {leg['action']} "
                    f"{leg['option_type']} {leg['strike']:.0f}"
                )
            except Exception as e:
                all_ok = False
                self.logger.critical(
                    f"EMERGENCY UNWIND FAILED for {leg['strike']:.0f} "
                    f"{leg['option_type']}: {e}. "
                    f"MANUAL INTERVENTION REQUIRED."
                )
        return all_ok

    def _persist_filled_legs(
        self, position_id: str, filled_legs: List[dict], lots: int
    ) -> None:
        """Write OPEN legs before promoting PENDING → OPEN (P59-06)."""
        for fl in filled_legs:
            fill_price = fl["fill"]["fill_price"]
            bid        = float(fl.get("bid", 0) or 0)
            ask        = float(fl.get("ask", 0) or 0)
            quoted_mid = (
                (bid + ask) / 2.0 if (bid > 0 and ask > 0)
                else float(fl.get("exec_price", 0) or 0)
            )
            self.db.insert("position_legs", {
                "position_id":          position_id,
                "strike":               fl["strike"],
                "option_type":          fl["option_type"],
                "action":               fl["action"],
                "qty":                  lots * self.config.lot_size,
                "entry_price":          fill_price,
                "exit_price":           None,
                "entry_bid":            bid,
                "entry_ask":            ask,
                "entry_delta":          float(fl.get("delta", 0) or 0),
                "entry_gamma":          float(fl.get("gamma", 0) or 0),
                "entry_vega":           float(fl.get("vega",  0) or 0),
                "entry_theta":          float(fl.get("theta", 0) or 0),
                "entry_iv":             float(fl.get("iv",    0) or 0),
                "entry_oi":             int(fl.get("oi",      0) or 0),
                "exit_delta":           None,
                "broker_order_id_entry":fl["fill"]["order_id"],
                "broker_order_id_exit": None,
                "quoted_mid_at_entry":  quoted_mid,
                "quoted_mid_at_exit":   None,
                "leg_status":           "OPEN",
            })

    def execute_entry(self, params: dict, signals: dict) -> Optional[str]:
        """
        Execute all legs of a new position.

        v61 Flow:
        1. Insert PENDING_ENTRY + attach position_id BEFORE any place
        2. Credit structures: SELL (short) legs first, then BUY hedges.
           Debit structures: BUY legs first, then SELL.
           Live 2026-10-01 BULL_PUT: BUY long filled then SELL short was
           RMS-rejected (naked-margin check before netting) → partial
           unwind → abort storm. Short-first lets the broker see defined
           risk when the long arrives.
        3. On failure: emergency unwind; ABORT only if broker flat
        4. Persist legs WHILE PENDING, then promote to OPEN
        """
        position_id = str(uuid.uuid4())
        lots        = int(params.get("final_lots", 1) or 1)
        chain       = self.market_engine.last_chain
        filled_legs: List[dict] = []
        now = now_ist()

        # Lot-size guard: the broker lists a different lot for the traded
        # series than the engine is sizing with (adoption waits for a flat
        # book - data_engine._sync_lot_size). Every leg would go out with the
        # wrong quantity, so refuse before any row or order exists.
        try:
            _broker_lot = int(
                (getattr(self.market_engine, "state", {}) or {})
                .get("broker_lot_size") or 0
            )
        except (TypeError, ValueError):
            _broker_lot = 0
        _cfg_lot = int(getattr(self.config, "lot_size", 0) or 0)
        if _broker_lot > 0 and _broker_lot != _cfg_lot:
            self.logger.error(
                f"Entry refused: broker lot size {_broker_lot} != engine lot "
                f"size {_cfg_lot} for {params.get('strategy_name')} "
                f"(waiting for a flat book to adopt {_broker_lot})"
            )
            return None

        # Replay live-parity: refuse paper fills at timestamps where the
        # live book recorded ABORTED for this strategy (e.g. Oct1 BPS RMS).
        _mirror = getattr(self, "abort_mirror", None)
        if _mirror is not None:
            _rej = _mirror.should_reject(
                str(params.get("strategy_name") or ""), now
            )
            if _rej:
                self.logger.error(f"Entry execution failed: {_rej}")
                try:
                    self.db.insert("positions", {
                        "position_id":      position_id,
                        "trading_date":     today_ist().isoformat(),
                        "strategy_name":    params["strategy_name"],
                        "strategy_type":    params.get("strategy_type"),
                        "selection_reason": params.get("selection_reason"),
                        "target_expiry":    params.get("target_expiry"),
                        "actual_dte":       params.get("actual_dte"),
                        "entry_time":       now.isoformat(),
                        "entry_spot":       params.get("entry_spot"),
                        "final_lots":       lots,
                        "status":           "ABORTED",
                        "exit_time":        now.isoformat(),
                        "exit_reason":      f"ENTRY_FAILED:{_rej}"[:240],
                        "paper_trade":      1,
                        "raw_params_json":  json.dumps(params, default=str),
                        "created_at":       now.isoformat(),
                        "updated_at":       now.isoformat(),
                    })
                except Exception:
                    pass
                return None

        # Intent-first durable draft so a crash mid-fill is recoverable.
        try:
            self.db.insert("positions", {
                "position_id":              position_id,
                "trading_date":             today_ist().isoformat(),
                "strategy_name":            params["strategy_name"],
                "strategy_type":            params.get("strategy_type"),
                "selection_reason":         params.get("selection_reason"),
                "target_expiry":            params.get("target_expiry"),
                "actual_dte":               params.get("actual_dte"),
                "entry_time":               now.isoformat(),
                "entry_spot":               params.get("entry_spot"),
                "final_lots":               lots,
                "status":                   "PENDING_ENTRY",
                "paper_trade":              1 if self.config.paper_trade_mode else 0,
                "raw_params_json":          json.dumps(params, default=str),
                "created_at":               now.isoformat(),
                "updated_at":               now.isoformat(),
            })
        except Exception as e:
            self.logger.critical(
                f"PENDING_ENTRY insert failed — refusing to place orders: {e}"
            )
            return None

        try:
            buy_legs  = [l for l in params["legs"] if l["action"] == "BUY"]
            sell_legs = [l for l in params["legs"] if l["action"] == "SELL"]
            _stype = str(params.get("strategy_type") or "").upper()
            try:
                _net_credit = float(
                    params.get("net_credit")
                    or params.get("entry_credit")
                    or params.get("total_credit")
                    or 0.0
                )
            except (TypeError, ValueError):
                _net_credit = 0.0
            _credit_first = (
                _stype in ("SELL", "CREDIT")
                or _net_credit > 0.0
            )
            _ordered = (
                sell_legs + buy_legs if _credit_first
                else buy_legs + sell_legs
            )

            for leg in _ordered:
                leg_with_id = {**leg, "position_id": position_id}
                fill = self.executor.execute_leg_entry(leg_with_id, lots, chain)
                filled_legs.append({**leg_with_id, "fill": fill})

        except Exception as e:
            self.logger.error(f"Entry execution failed: {e}")
            _ip_err = parse_static_ip_error(e)
            if _ip_err is not None:
                _reg, _orig = _ip_err
                if _reg:
                    self.registered_static_ip = _reg
                self.order_route_block = f"static_ip_mismatch_{_orig or 'unknown'}"
                self.logger.critical(
                    f"ORDER ROUTE BLOCKED: Upstox refused the order (UDAPI1154) "
                    f"— registered static IP {_reg or '?'}, request came from "
                    f"{_orig or '?'}. New entries held until the route is fixed."
                )
                self._alert(
                    "CRITICAL",
                    f"Upstox rejected {params.get('strategy_name')}: static IP "
                    f"mismatch (registered {_reg or '?'}, sent from "
                    f"{_orig or '?'}). Disconnect the VPN on the trading server.",
                )
            unwind_ok = True
            if filled_legs:
                self.logger.critical(
                    f"PARTIAL FILL on entry — {len(filled_legs)}/{len(params['legs'])} "
                    f"legs filled. Attempting emergency unwind."
                )
                unwind_ok = self._emergency_unwind(filled_legs, lots, chain)
            # P59-16: never ABORT while broker still holds filled legs
            if filled_legs and not unwind_ok:
                try:
                    self._persist_filled_legs(position_id, filled_legs, lots)
                    self.db.update(
                        "positions",
                        {
                            "status": "OPEN",
                            "exit_reason": None,
                            "selection_reason": (
                                f"{params.get('selection_reason') or ''}:"
                                f"PARTIAL_ENTRY_UNWIND_FAILED"
                            )[:200],
                            "updated_at": now_ist().isoformat(),
                        },
                        {"position_id": position_id},
                    )
                    self._alert(
                        "CRITICAL",
                        f"PARTIAL ENTRY {position_id[:16]} promoted OPEN "
                        f"after unwind failure — monitor will flatten",
                    )
                except Exception as pe:
                    self.logger.critical(
                        f"partial OPEN promote failed: {pe} — "
                        f"position {position_id} stays PENDING_ENTRY"
                    )
                    self._alert(
                        "CRITICAL",
                        f"PARTIAL ENTRY {position_id[:16]} unwind failed; "
                        f"stays PENDING — flatten by hand",
                    )
                return None
            try:
                self.db.update(
                    "positions",
                    {
                        "status": "ABORTED",
                        "exit_reason": f"ENTRY_FAILED:{e}"[:200],
                        "exit_time": now_ist().isoformat(),
                        "updated_at": now_ist().isoformat(),
                    },
                    {"position_id": position_id},
                )
            except Exception as ue:
                self.logger.critical(f"PENDING_ENTRY abort mark failed: {ue}")
            # Live Sep29: LONG_PUT aborted unfilled @11:02, then BCS booked
            # into the bounce 8m later (−₹1.7k). Latch debit aborts so the
            # opposite credit cannot fill the hole the debit was meant for.
            try:
                _ab_name = str(params.get("strategy_name") or "")
                if _ab_name in ("LONG_PUT", "LONG_CALL"):
                    self.market_engine.state["last_debit_abort"] = {
                        "strategy": _ab_name,
                        "t": now_ist().isoformat(),
                    }
            except Exception:
                pass
            return None

        # Build actual fill legs
        actual_fill_legs = [
            {**fl, "entry_price": fl["fill"]["fill_price"],
             "exec_price": fl["fill"]["fill_price"]}
            for fl in filled_legs
        ]

        # Compute actual entry costs
        entry_costs = self._compute_transaction_costs(actual_fill_legs, lots, "ENTRY")
        actual_entry_costs_rs = entry_costs["total_rupees"]

        now = now_ist()

        # P59-06: legs first (still PENDING), then promote — never OPEN w/ 0 legs
        self._persist_filled_legs(position_id, filled_legs, lots)

        # ── Promote PENDING_ENTRY → OPEN ──────────────────────────────────
        _sel = str(params.get("selection_reason") or "")
        if _sel.startswith("clean_long_v1:") and ":rev=1" in _sel:
            self._alert(
                "WARNING",
                f"clean_long REVERSE OPEN {_sel} lots={lots} "
                f"{params.get('strategy_name')} — second budget of the day",
            )
        self.db.update("positions", {
            "trading_date":             today_ist().isoformat(),
            "strategy_name":            params["strategy_name"],
            "strategy_type":            params["strategy_type"],
            "selection_reason":         params["selection_reason"],
            "target_expiry":            params["target_expiry"],
            "actual_dte":               params["actual_dte"],
            "entry_time":               now.isoformat(),
            "entry_spot":               params.get("entry_spot"),
            "entry_vix":                params.get("entry_vix"),
            "entry_vrp":                params.get("entry_vrp"),
            "entry_vrp_smoothed":       params.get("entry_vrp_smoothed"),
            "entry_credit":             params.get("entry_credit"),
            "gross_credit":             params.get("gross_credit"),
            "opening_straddle_at_entry":params.get("opening_straddle_at_entry"),
            "total_slippage":           params.get("total_slippage"),
            "entry_costs_rupees":       actual_entry_costs_rs,
            "stop_premium":             params.get("stop_premium"),
            "target_premium":           params.get("target_premium"),
            "price_stop_pts":           params.get("price_stop_pts"),
            "price_stop_level_call":    params.get("price_stop_level_call"),
            "price_stop_level_put":     params.get("price_stop_level_put"),
            "hard_exit_time":           params.get("hard_exit_time"),
            "final_lots":               lots,
            "max_loss_per_lot":         params.get("max_loss_per_lot"),
            "total_max_risk":           params.get("total_max_risk"),
            "estimated_margin":         params.get("estimated_margin"),
            "status":                   "OPEN",
            "last_known_premium":       params.get("last_known_premium"),
            "profit_lock_activated":    0,
            "profit_lock_stop_level":   None,
            "paper_trade":              1 if self.config.paper_trade_mode else 0,
            "raw_params_json":          json.dumps(params, default=str),
            "vol_regime_at_entry":      params.get("vol_regime_at_entry"),
            "price_regime_at_entry":    params.get("price_regime_at_entry"),
            "positioning_at_entry":     params.get("positioning_at_entry"),
            "confidence_at_entry":      params.get("confidence_level_at_entry"),
            "confidence_score_at_entry":params.get("confidence_score_at_entry"),
            "final_regime_at_entry":    params.get("final_regime_at_entry"),
            "event_day":                int(bool(params.get("event_day", False))),
            "event_name":               params.get("event_name", ""),
            "defined_risk_only":        int(bool(params.get("defined_risk_only", False))),
            "is_borderline_sell":       int(bool(params.get("is_borderline_sell", False))),
            "updated_at":               now.isoformat(),
        }, {"position_id": position_id})

        # ── Persist trade entry ───────────────────────────────────────────
        self._persist_trade_entry(position_id, params, signals, actual_entry_costs_rs)

        # ── Update session state ──────────────────────────────────────────
        state = self.market_engine.state
        state["entry_count"]       = state.get("entry_count", 0) + 1
        state["consecutive_stops"] = 0
        state["last_entry_time"]   = now.isoformat()
        # Momentum daily cap: count fills only (not decide()-time selects).
        _sname = str(params.get("strategy_name") or "")
        if _sname in ("LONG_CALL", "LONG_PUT"):
            state["momentum_entries"] = int(
                state.get("momentum_entries", 0) or 0
            ) + 1
        # P59-07: latch calendar mode at first successful entry only
        if not state.get("day_mode_latched"):
            state["day_mode_latched"] = (
                state.get("day_mode")
                or (signals or {}).get("day_mode")
                or "NORMAL"
            )
            state["event_day_latched"] = bool(
                (signals or {}).get("event_day", params.get("event_day", False))
            )
        self.market_engine._save_session_state()

        print_section(f"POSITION OPENED: {params['strategy_name']}")
        print_kv_table({
            "Position ID":       position_id[:16] + "...",
            "Lots":              lots,
            "Net Credit (pts)":  params.get("entry_credit"),
            "Stop (pts)":        params.get("stop_premium"),
            "Target (pts)":      params.get("target_premium"),
            "Price Stop (pts)":  params.get("price_stop_pts"),
            "Max Risk (Rs)":     params.get("total_max_risk"),
            "DTE":               params.get("actual_dte"),
            "Vol Regime":        params.get("vol_regime_at_entry"),
            "Price Regime":      params.get("price_regime_at_entry"),
            "Confidence":        params.get("confidence_level_at_entry"),
            "Borderline Sell":   params.get("borderline_sell"),
            "Paper Trade":       self.config.paper_trade_mode,
        })
        self.logger.info(
            f"ENTRY EXECUTED: {params['strategy_name']} "
            f"position_id={position_id} "
            f"lots={lots} "
            f"credit={params.get('entry_credit'):.2f}pts "
            f"paper={self.config.paper_trade_mode}"
        )
        return position_id

    def _persist_trade_entry(
        self,
        position_id:        str,
        params:             dict,
        signals:            dict,
        actual_costs_rs:    float,
    ) -> None:
        """Persist trade entry record to trade_entries table."""
        try:
            self.db.insert("trade_entries", {
                "trade_id":                 position_id,
                "position_id":              position_id,
                "strategy_name":            params["strategy_name"],
                "entry_time":               now_ist().isoformat(),
                "trading_date":             today_ist().isoformat(),
                "day_label":                self.market_engine.state.get("day_label"),
                "entry_spot":               params.get("entry_spot"),
                "entry_vix":                params.get("entry_vix"),
                "entry_vrp_raw":            signals.get("vrp_raw"),
                "entry_vrp_smoothed":       params.get("entry_vrp_smoothed"),
                "entry_atm_iv":             signals.get("atm_iv"),
                "entry_parkinson_rv":       signals.get("parkinson_rv"),
                "entry_adx_15":             signals.get("adx_15"),
                "entry_vwap":               signals.get("vwap"),
                "entry_vwap_dist_pct":      signals.get("vwap_dist_pct"),
                "entry_pcr":                signals.get("pcr"),
                "entry_skew_ratio":         signals.get("skew_ratio"),
                "or_width":                 signals.get("or_width"),
                "or_condition":             signals.get("or_condition"),
                "iv_behavior":              signals.get("iv_behavior"),
                "iv_change_pct_from_open":  signals.get("iv_change_pct_from_open"),
                "day_move_used_at_entry":   signals.get("day_move_used_pct"),
                "opening_straddle_at_entry":params.get("opening_straddle_at_entry"),
                "vol_regime_at_entry":      params.get("vol_regime_at_entry"),
                "price_regime_at_entry":    params.get("price_regime_at_entry"),
                "positioning_at_entry":     params.get("positioning_at_entry"),
                "confidence_level_at_entry":params.get("confidence_level_at_entry"),
                "confidence_score_at_entry":params.get("confidence_score_at_entry"),
                "final_regime_at_entry":    params.get("final_regime_at_entry"),
                "target_expiry":            params.get("target_expiry"),
                "actual_dte":               params.get("actual_dte"),
                "legs_json":                json.dumps(params.get("legs", []), default=str),
                "entry_credit":             params.get("entry_credit"),
                "gross_credit":             params.get("gross_credit"),
                "total_slippage":           params.get("total_slippage"),
                "entry_costs_pts":          params.get("total_costs_pts"),
                "entry_costs_rupees":       actual_costs_rs,
                "stop_premium":             params.get("stop_premium"),
                "target_premium":           params.get("target_premium"),
                "price_stop_pts":           params.get("price_stop_pts"),
                "hard_exit_time":           params.get("hard_exit_time"),
                "final_lots":               params.get("final_lots"),
                "max_loss_per_lot":         params.get("max_loss_per_lot"),
                "total_max_risk":           params.get("total_max_risk"),
                "capital_at_entry":         self.market_engine.state.get("current_capital"),
                "daily_pnl_at_entry":       self.market_engine.state.get("daily_pnl"),
                "paper_trade":              1 if self.config.paper_trade_mode else 0,
                "selection_reason":         params.get("selection_reason"),
                "is_borderline_sell":       int(bool(params.get("is_borderline_sell", False))),
                "event_day":                int(bool(params.get("event_day", False))),
                "event_name":               params.get("event_name", ""),
                "calibration_tier_at_entry":params.get("calibration_tier_at_entry", 0),
                "created_at":               now_ist().isoformat(),
            })
        except Exception as e:
            self.logger.warning(f"trade_entries insert error: {e}")

    def process_entry_decision(
        self, decision: dict, signals: dict
    ) -> Optional[str]:
        """
        Process an ENTER decision from strategy_engine.
        1. Run pre-trade validation
        2. Execute entry if validation passes
        Returns position_id or None.
        """
        self.last_entry_block = None   # read by main.py's readings board
        if decision.get("action") != "ENTER":
            return None

        # LONG_ONLY_MODE: execute only final-approved LONG_CALL / LONG_PUT.
        # Every other structure (BPS/BCS/IC/...) is skipped at the door; the
        # decision itself is left exactly as the strategy engine made it.
        _sname = str(
            decision.get("strategy_name")
            or (decision.get("params") or {}).get("strategy_name")
            or ""
        )
        if (
            bool(getattr(self.config, "long_only_mode", False))
            and _sname not in ("LONG_CALL", "LONG_PUT")
        ):
            self.logger.info(f"ENTER_SKIPPED:long_only_mode:{_sname}")
            self.last_entry_block = f"long_only_credit_not_tradeable:{_sname}"
            return None

        go, result = self.validate_pre_trade(decision["params"], signals)

        if go != "GO":
            reason = result.get("reason", "unknown")
            self.last_entry_block = str(reason)
            print_section("PRE-TRADE VALIDATION: NO_GO")
            print(f"  Reason: {reason}")
            self.logger.warning(f"ENTER_BLOCKED:pre_trade:{reason}")
            return None

        print_section("PRE-TRADE VALIDATION: GO")
        return self.execute_entry(result, signals)

    # ─────────────────────────────────────────────────────────────────────
    # POSITION MONITORING — 7-PRIORITY EXIT SYSTEM
    # ─────────────────────────────────────────────────────────────────────

    # ─────────────────────────────────────────────────────────────────────
    # v5 — NET-DEBIT (LONG-PREMIUM) EXIT LADDER
    # ─────────────────────────────────────────────────────────────────────

    def _hard_profit_take_exit(
        self,
        position: dict,
        liq_premium: float,
        current_premium: float,
    ) -> Optional[Tuple[str, int, dict]]:
        """Close any open ticket once liquidation profit hits the hard bar.

        Measured on the mark you can actually trade (liq), not mid. Credit
        books: (gross_credit - liq) / gross_credit. Debit books:
        (owned_value - entry_value) / entry_value. Fires before trail,
        persist, delta, and time-ladder so a hard-profit print is always banked.
        """
        thresh = float(getattr(self.config, "hard_profit_take_pct", 0.25) or 0.25)
        thresh = min(max(thresh, 0.05), 1.00)
        entry_credit = float(position.get("entry_credit") or 0.0)
        is_debit = (
            entry_credit < 0
            or str(position.get("strategy_type") or "").upper() == "BUY"
        )
        if is_debit:
            entry_value = abs(entry_credit)
            if entry_value <= 0:
                return None
            value = -float(liq_premium)
            profit_pct = (value - entry_value) / entry_value
        else:
            gross_credit = float(position.get("gross_credit") or entry_credit)
            if gross_credit <= 0:
                return None
            profit_pct = (gross_credit - float(liq_premium)) / gross_credit
        if profit_pct + 1e-12 < thresh:
            return None
        self.logger.info(
            f"HARD PROFIT TAKE: {position.get('strategy_name')} "
            f"profit={profit_pct*100:.1f}% >= {thresh*100:.0f}% "
            f"liq={float(liq_premium):.2f}"
        )
        return "CLOSE_TARGET", EXIT_PRIORITY_PROFIT_LOCK, {
            "current_premium": current_premium,
            "liquidation_premium": liq_premium,
            "profit_pct": profit_pct,
            "hard_profit_take_pct": thresh,
            "reason_detail": f"hard_profit_take_{thresh*100:.0f}pct",
        }

    # PATCH_V12: the debit ladder takes the live signals (optional,
    # so every existing caller keeps working) for the trend-persist
    # hold below.
    def _monitor_debit_position(
        self,
        position:         dict,
        open_legs:        List[dict],
        chain:            dict,
        current_time:     dtime,
        spot:             float,
        current_premium:  float,
        liq_premium:      float,
        signals: Optional[dict] = None,
    ) -> Tuple[str, int, dict]:
        """Exit ladder for a net-debit structure (the engine's own premium).

        The 7-priority ladder in monitor_position is written for a SOLD
        structure: it stops when the premium EXPANDS, targets when it DECAYS,
        locks profit against a credit, and derives its spot backstop from a
        short strike. A bought option inverts every one of those, and
        leaving a debit position to fall through that ladder means it has no
        stop at all — which is how a Rs 6,000 breakout ticket becomes a
        lottery ticket. So a long position is managed on the value of what is
        owned: liquidation value for decisions the engine can act on, mid
        value for the ratchet, so one wide print cannot lock in a fake gain.

        Priorities: premium stop (loss), ratcheted profit lock (free trade),
        target (planned capture), late-window flatten (never carry a long
        option into the close), hard exit.
        """
        cfg = self.config

        # The credit ladder's marks are "cash needed to close". For a net
        # debit position the position's own value is therefore their
        # negative, and entry_credit is stored negative (the premium paid).
        entry_value = abs(float(position.get("entry_credit") or 0.0))
        value       = -float(liq_premium)
        value_mid   = -float(current_premium)
        if entry_value <= 0:
            return "HOLD", 0, {"reason_detail": "debit_position_no_entry_value"}

        raw = {}
        try:
            raw = json.loads(position.get("raw_params_json") or "{}")
        except Exception:
            raw = {}

        stop   = float(position.get("stop_premium") or raw.get("stop_premium") or 0.0)
        target = float(position.get("target_premium") or raw.get("target_premium") or 0.0)
        lock   = float(raw.get("profit_lock_trigger") or
                       (entry_value * (1.0 + float(getattr(cfg, "momentum_lock_trigger", 0.25)))))
        rt_cost = self._round_trip_cost_pts(open_legs, chain)
        activated = bool(position.get("profit_lock_activated"))
        locked    = position.get("profit_lock_stop_level")

        # ── D1: premium stop / trail breach ───────────────────────────────
        # Once the profit lock has armed, the raised stop_premium IS the
        # trail. Hitting it is a give-back exit (CLOSE_TARGET), not a
        # failed-thesis loss stop — operators must not confuse the two.
        # Live Sep22 LONG_PUT: profit_lock_activated=1 with free-trade
        # stop_premium set, but profit_lock_stop_level null → D1 fell
        # through to CLOSE_STOP and spent the stop budget on a managed
        # trail exit. If the lock is armed, the active stop IS the trail.
        if stop > 0 and value <= stop:
            _trail_lvl = None
            if activated:
                try:
                    _trail_lvl = (
                        float(locked)
                        if locked is not None
                        else float(stop)
                    )
                except (TypeError, ValueError):
                    _trail_lvl = float(stop) if stop else None
            if (
                activated
                and _trail_lvl is not None
                and value <= float(_trail_lvl) + 1e-9
            ):
                self.logger.info(
                    f"DEBIT TRAIL GIVE-BACK: {position['strategy_name']} "
                    f"value={value:.2f} <= lock={float(_trail_lvl):.2f} "
                    f"(entry {entry_value:.2f})"
                )
                return "CLOSE_TARGET", EXIT_PRIORITY_PROFIT_LOCK, {
                    "reason_detail": (
                        f"momentum_lock_given_back_{value:.2f}"
                        f"<={float(_trail_lvl):.2f}"
                    ),
                    "locked_level": float(_trail_lvl),
                    "current_premium": current_premium,
                    "liquidation_premium": liq_premium,
                }
            self.logger.warning(
                f"DEBIT PREMIUM STOP: {position['strategy_name']} "
                f"value={value:.2f} <= stop={stop:.2f} (entry {entry_value:.2f})"
            )
            return "CLOSE_STOP", EXIT_PRIORITY_PRICE_STOP, {
                "reason_detail": f"momentum_premium_stop_{value:.2f}<={stop:.2f}",
                "current_premium": current_premium,
                "liquidation_premium": liq_premium,
            }

        # ── D1b: underlying thesis invalidation ─────────────────────────
        # The premium stop is a % of what was paid, so a fat 12-lot ticket
        # could give back 35% of premium (≈120 spot pts) before it fired
        # (Oct22 LONG_CALL −₹48.7k). Measure the thesis on the underlying:
        # once spot has moved momentum_spot_stop_pct against the side and
        # the profit lock has not armed, the breakout has failed.
        try:
            _ss_pct = float(getattr(cfg, "momentum_spot_stop_pct", 0.0) or 0.0)
            _ss_esp = float(position.get("entry_spot") or 0.0)
            _ss_name = str(position.get("strategy_name") or "")
            _ss_dir = -1 if "PUT" in _ss_name else (1 if "CALL" in _ss_name else 0)
        except (TypeError, ValueError):
            _ss_pct, _ss_esp, _ss_dir = 0.0, 0.0, 0
        if (
            _ss_pct > 0 and _ss_esp > 0 and spot > 0 and _ss_dir != 0
            and not activated
            and (_ss_esp - spot) * _ss_dir >= _ss_esp * _ss_pct
        ):
            self.logger.warning(
                f"DEBIT SPOT INVALIDATION: {_ss_name} spot={spot:.1f} "
                f"entry_spot={_ss_esp:.1f} limit={_ss_esp * _ss_pct:.1f}pts"
            )
            return "CLOSE_STOP", EXIT_PRIORITY_PRICE_STOP, {
                "reason_detail": (
                    f"momentum_spot_invalidation_{(_ss_esp - spot) * _ss_dir:.0f}"
                    f"pts_ge_{_ss_esp * _ss_pct:.0f}"
                ),
                "current_premium": current_premium,
                "liquidation_premium": liq_premium,
            }

        # ── D2: high-water-mark profit management ────────────────────────
        # Wrong approaches (both failed Sep22 LONG_PUT):
        #   * Clamp trail to breakeven while "trend persist" → held through
        #     ₹13k peak at 14:01, gave it all back, CLOSE_STOP −₹912.
        #   * Soft mid-trail while trend still alive → scalp-exit mid-climb
        #     (v65m35: Sep22 LP +₹2.4k at 11:57 / Oct1 +₹9.7k at 13:46,
        #     both missed the real peak).
        # Correct shape (v65m36):
        #   Phase A: while trend persists, free-trade floor only after lock
        #     so the runner can develop.
        #   Phase A fade: once soft HWM is in hand AND persist is OFF, trail
        #     loosely — bank mid-peaks that would otherwise wait for a
        #     labelled flip (Sep21 LONG_CALL 54% give-back to 14:30 flat).
        #   Phase B: fat HWM / target → tight trail.
        #   D3: at planned target, bank on HWM pullback (don't wait for flip).
        #
        # Persist = labelled trend STILL WITH US. RANGE is weaken, not
        # alive — counting RANGE as persist (pre-v65m56) free-traded through
        # mid-day soften and blocked soft trail until a flip that never
        # came. Adverse labels clear persist immediately.
        _persist = False
        _trend_against = False
        try:
            _sig = signals or {}
            _sname = str(position.get("strategy_name") or "")
            if "PUT" in _sname:
                _dir = -1
            elif "CALL" in _sname:
                _dir = 1
            else:
                _dir = int(
                    raw.get("momentum_direction")
                    or position.get("momentum_direction")
                    or 0
                )
            _px = str(_sig.get("price_regime") or "")
            _adx = float(_sig.get("adx_15") or 0.0)
            _mat = bool(_sig.get("adx_15_mature", False))
            _orh = float(_sig.get("or_high") or 0.0)
            _orl = float(_sig.get("or_low") or 0.0)
            _ormid = (_orh + _orl) / 2.0 if (_orh > 0 and _orl > 0) else 0.0
            _trend_side_ok = (
                (_dir > 0 and _px in ("UPTREND", "STRONG_UPTREND"))
                or (_dir < 0 and _px in ("DOWNTREND", "STRONG_DOWNTREND"))
            )
            _trend_against = (
                (_dir > 0 and _px in ("DOWNTREND", "STRONG_DOWNTREND"))
                or (_dir < 0 and _px in ("UPTREND", "STRONG_UPTREND"))
            )
            _brk_ok = (
                _ormid <= 0
                or (_dir > 0 and spot >= _ormid)
                or (_dir < 0 and spot <= _ormid)
            )
            _death = float(getattr(cfg, "momentum_trend_death_adx", 15.0))
            _adx_strong = float(getattr(cfg, "adx_strong_threshold", 28.0) or 28.0)
            # Strong ADX without the mature flag is still a live trend —
            # requiring mat alone scalp-exited Oct6 LONG_CALL at +1pt while
            # ADX printed 41-44 UPTREND and spot ran another +100pt.
            _mat_ok = _mat or _adx >= _adx_strong
            try:
                _dn_used = float(_sig.get("day_down_used_pct") or 0.0)
            except (TypeError, ValueError):
                _dn_used = 0.0
            try:
                _up_used = float(_sig.get("day_up_used_pct") or 0.0)
            except (TypeError, ValueError):
                _up_used = 0.0
            # Strong ADX + spent session on our side is still the trend even
            # when the 15-min label flickers RANGE (0DTE dumps were being
            # peak-faded at +10% with the move unfinished).
            try:
                _esp = float(position.get("entry_spot") or 0.0)
            except (TypeError, ValueError):
                _esp = 0.0
            _spent_with_us = (
                (_dir < 0 and _dn_used >= 50.0)
                or (_dir > 0 and _up_used >= 50.0)
            ) and _adx >= 22.0
            _follow_through = (
                _adx >= 18.0
                and _esp > 0
                and spot > 0
                and (
                    (_dir < 0 and spot <= _esp - 20.0)
                    or (_dir > 0 and spot >= _esp + 20.0)
                )
            )
            _persist = bool(
                _dir != 0 and _brk_ok and _adx >= _death
                and (_mat_ok or _follow_through)
                and (_trend_side_ok or _spent_with_us or _follow_through)
            )
        except Exception:
            _persist = False
            _trend_against = False

        try:
            prev_hwm = float(position.get("peak_debit_value") or 0.0)
        except (TypeError, ValueError):
            prev_hwm = 0.0
        hwm = max(prev_hwm, float(value_mid or 0.0))
        hwm_up = hwm > prev_hwm + 1e-9
        be_level = entry_value + rt_cost
        large_frac = float(getattr(cfg, "momentum_hwm_large_frac", 0.60))
        giveback = float(getattr(cfg, "momentum_hwm_giveback_frac", 0.15))
        soft_frac = float(getattr(cfg, "momentum_hwm_soft_frac", 0.25))
        soft_gb = float(getattr(cfg, "momentum_hwm_soft_giveback_frac", 0.40))
        pull_frac = float(getattr(cfg, "momentum_hwm_pullback_frac", 0.03))
        fade_pull_frac = float(
            getattr(cfg, "momentum_hwm_fade_pullback_frac", 0.08)
        )
        peak_age_min = float(getattr(cfg, "momentum_hwm_peak_age_min", 10.0))
        large_frac = min(max(large_frac, 0.25), 2.0)
        giveback = min(max(giveback, 0.05), 0.50)
        soft_frac = min(max(soft_frac, 0.10), 1.0)
        soft_gb = min(max(soft_gb, 0.10), 0.60)
        pull_frac = min(max(pull_frac, 0.01), 0.15)
        fade_pull_frac = min(max(fade_pull_frac, 0.03), 0.25)
        peak_age_min = min(max(peak_age_min, 3.0), 45.0)
        fat_hwm = entry_value * (1.0 + large_frac)
        soft_hwm = entry_value * (1.0 + soft_frac)
        # Never require a fatter HWM than the ticket's own target — otherwise
        # persist-suppressed D3 + free-trade-only D2 give the peak back.
        if target > entry_value > 0:
            fat_hwm = min(fat_hwm, float(target))
        # Late-afternoon progressive fat: optional via env (default OFF).
        _aft_partial = float(
            getattr(cfg, "momentum_hwm_afternoon_partial_frac", 0.0) or 0.0
        )
        _aft_partial = min(max(_aft_partial, 0.0), 1.0)
        if (
            current_time >= dtime(13, 45)
            and _aft_partial > 0.0
            and target > entry_value > 0
        ):
            _partial_hwm = entry_value + _aft_partial * (
                float(target) - entry_value
            )
            fat_hwm = min(fat_hwm, _partial_hwm)
        stale_gb = float(
            getattr(cfg, "momentum_hwm_stale_giveback_frac", 0.25) or 0.25
        )
        stale_gb = min(max(stale_gb, 0.10), 0.50)
        # After 14:00, lower the soft-HWM bar so modest peaks that never
        # reached +30% still get stale/soft trail (Sep21 engine HWM sat
        # ~1.22–1.28× while soft_frac=0.30 required 1.30× — trail never
        # armed, free-trade gave the spike back). Morning keeps the
        # higher bar so Sep22 mid-day local peaks stay free-trade.
        if current_time >= dtime(14, 0) and entry_value > 0:
            soft_hwm = min(soft_hwm, entry_value * 1.20)

        _now = now_ist()
        _peak_at_raw = position.get("peak_debit_at")
        if hwm_up or not _peak_at_raw:
            _peak_at = _now
        else:
            try:
                _peak_at = datetime.fromisoformat(str(_peak_at_raw))
                if getattr(_peak_at, "tzinfo", None) is not None:
                    _peak_at = _peak_at.replace(tzinfo=None)
            except Exception:
                _peak_at = _now
        try:
            _peak_age = max((_now - _peak_at).total_seconds() / 60.0, 0.0)
        except Exception:
            _peak_age = 0.0
        # After 14:00 / adverse flip, age the peak faster so a just-printed
        # soft HWM is not free-traded for another full 10 minutes.
        _age_need = peak_age_min
        if current_time >= dtime(14, 0) or _trend_against:
            _age_need = min(peak_age_min, 6.0)
        _peak_aged = _peak_age >= _age_need - 1e-9

        # Soft trail / fade after fat HWM, final stretch, OR thesis dead
        # (trend weakened to RANGE / flipped / ADX died). Requiring 14:00
        # or fat alone held soft peaks through mid-day weaken until a
        # labelled flip that often never printed.
        _thesis_dead = (not _persist) or _trend_against
        # Lock-level HWM counts as soft enough to enter management. Soft
        # frac alone (0.30) left Oct14 LONG_PUT peak +26% (HWM 210 vs soft
        # 217) outside the ratchet while persist stayed ON — free-trade
        # giveback. lock trigger and soft_frac are now aligned at 0.25;
        # keep hwm>=lock here so a future soft raise cannot re-open the hole.
        _hwm_soft_ok = (
            hwm >= soft_hwm - 1e-9
            or (lock > 0 and hwm >= lock - 1e-9)
        )
        # Pullback proof before treating a soft peak as mature under persist
        # (Sep22 mid-climb scalp if age alone matured the trail).
        _fade_pts_pre = max(fade_pull_frac * hwm, 1.0) if hwm > 0 else 1.0
        _faded_pre = (
            hwm > entry_value
            and float(value_mid or 0.0) <= (hwm - _fade_pts_pre)
        )
        _mature = (
            hwm >= fat_hwm - 1e-9
            or current_time >= dtime(14, 0)
            or (
                _thesis_dead
                and _hwm_soft_ok
                and _peak_aged
            )
            or (
                # Aged soft/lock peak that has already given back fade_pull
                # — bank under persist without waiting for 14:00 / fat
                # (Oct14 LONG_PUT 13:15 peak → free-trade to 14:00 loss).
                _hwm_soft_ok
                and _peak_aged
                and _faded_pre
            )
        )

        new_level = None
        ratchet_reason = None
        peak_gain = max(hwm - entry_value, 0.0)
        if hwm >= fat_hwm - 1e-9:
            new_level = hwm - peak_gain * giveback
            new_level = max(new_level, be_level)
            ratchet_reason = "momentum_hwm_trail"
        elif (
            activated
            or value_mid >= lock
            or _hwm_soft_ok
        ):
            # Arm from HWM once a soft/lock peak has printed — not only when
            # *current* mid is still above the lock trigger. Sep21 LONG_CALL
            # printed ~1.22–1.28× HWM then pulled below the 1.25× trigger;
            # the old `value_mid >= lock or activated` gate skipped the
            # entire ratchet and free-traded the giveback.
            if (
                _hwm_soft_ok
                and _peak_aged
                and _mature
                and _persist
                and (not _trend_against)
            ):
                # Stale-peak harvest under persist after 14:00 / fat:
                # medium giveback banks an aged soft HWM without waiting
                # for trend death (Sep21 LONG_CALL free-traded 104→92
                # while soft trail required persist OFF).
                new_level = hwm - peak_gain * stale_gb
                new_level = max(new_level, be_level)
                ratchet_reason = "momentum_stale_peak_trail"
            elif (
                _thesis_dead
                and _hwm_soft_ok
                and _peak_aged
                and _mature
            ):
                new_level = hwm - peak_gain * soft_gb
                new_level = max(new_level, be_level)
                ratchet_reason = (
                    "momentum_adverse_flip_trail"
                    if _trend_against
                    else "momentum_soft_hwm_trail"
                )
            elif value_mid >= lock or activated:
                # While trend still persists and we have not printed a soft
                # HWM, ignore a one-tick lock touch — arming free-trade BE
                # there scalp-exits runners (Oct6 LONG_CALL +1pt / 17m while
                # spot continued +100pt). Once soft HWM exists or persist
                # dies, free-trade BE is correct.
                # Morning: even an armed BE lock is not allowed to harvest
                # while the directional thesis is still live — 0DTE dumps
                # were being scaled out at +10% with 200pts of trend left.
                if (
                    _persist
                    and (not _trend_against)
                    and current_time < dtime(13, 0)
                ):
                    new_level = None
                    ratchet_reason = None
                elif (
                    _persist
                    and (not activated)
                    and (not _hwm_soft_ok)
                    and (not _trend_against)
                ):
                    new_level = None
                    ratchet_reason = None
                else:
                    new_level = be_level
                    ratchet_reason = "momentum_free_trade"
            else:
                # Soft HWM seen but not yet mature/aged — hold without
                # clamping to BE so a brief pullback under the lock
                # trigger cannot disable management on the next print.
                new_level = None
                ratchet_reason = None

        if new_level is not None:
            cur_level = float(locked or 0.0)
            raised = (not activated) or (new_level > cur_level + 1e-9)
            if raised or hwm_up or not activated:
                _lock_out = max(new_level, cur_level) if activated else new_level
                self.db.update(
                    "positions",
                    {
                        "peak_debit_value":       hwm,
                        "peak_debit_at":          _peak_at.isoformat(),
                        "profit_lock_activated":  1,
                        "profit_lock_stop_level": _lock_out,
                        "stop_premium":           max(stop, _lock_out),
                        "updated_at":             _now.isoformat(),
                    },
                    {"position_id": position["position_id"]},
                )
                if (
                    ratchet_reason in (
                        "momentum_hwm_trail",
                        "momentum_soft_hwm_trail",
                        "momentum_stale_peak_trail",
                        "momentum_adverse_flip_trail",
                    )
                    and value <= float(_lock_out) + 1e-9
                ):
                    return "CLOSE_TARGET", EXIT_PRIORITY_PROFIT_LOCK, {
                        "reason_detail": (
                            f"{ratchet_reason}_hit_{value:.2f}"
                            f"<={float(_lock_out):.2f}"
                        ),
                        "locked_level": float(_lock_out),
                        "peak_debit_value": hwm,
                        "fat_winner": hwm >= fat_hwm - 1e-9,
                    }
                return "TIGHTEN_STOP", EXIT_PRIORITY_PROFIT_LOCK, {
                    "reason_detail": ratchet_reason or "momentum_profit_lock",
                    "new_level": _lock_out,
                    "peak_debit_value": hwm,
                    "fat_winner": hwm >= fat_hwm - 1e-9,
                }
            if value <= float(locked or new_level):
                return "CLOSE_TARGET", EXIT_PRIORITY_PROFIT_LOCK, {
                    "reason_detail": "momentum_lock_given_back",
                    "locked_level": float(locked or new_level),
                    "peak_debit_value": hwm,
                }
        elif hwm_up:
            self.db.update(
                "positions",
                {
                    "peak_debit_value": hwm,
                    "peak_debit_at":    _peak_at.isoformat(),
                    "updated_at":       _now.isoformat(),
                },
                {"position_id": position["position_id"]},
            )

        # ── D2b: aged-peak fade harvest ──────────────────────────────────
        # HWM must sit ≥ peak_age_min without a new high, then pull ≥
        # fade_pull_frac — blocks mid-climb scalp (Sep22/Oct1).
        _fade_pts = max(fade_pull_frac * hwm, 1.0) if hwm > 0 else 1.0
        _pull_pts = max(pull_frac * hwm, 0.50) if hwm > 0 else 0.50
        _faded = hwm > entry_value and float(value_mid or 0.0) <= (hwm - _fade_pts)
        _pulled = hwm > entry_value and float(value_mid or 0.0) <= (hwm - _pull_pts)
        if (
            activated
            and hwm >= soft_hwm - 1e-9
            and value >= be_level - 1e-9
            and _peak_aged
            and _faded
            and _mature
            and not (
                _persist
                and (not _trend_against)
                and current_time < dtime(13, 0)
            )
        ):
            self.logger.info(
                f"DEBIT PEAK-FADE HARVEST: {position['strategy_name']} "
                f"value={value:.2f} hwm={hwm:.2f} age={_peak_age:.0f}m "
                f"persist={int(_persist)} fade>={_fade_pts:.2f}"
            )
            return "CLOSE_TARGET", EXIT_PRIORITY_PROFIT_LOCK, {
                "reason_detail": (
                    f"momentum_peak_fade_hwm_{hwm:.2f}"
                    f"_value_{value:.2f}"
                    f"_age_{_peak_age:.0f}m"
                    f"_persist_{int(_persist)}"
                ),
                "peak_debit_value": hwm,
                "persist": _persist,
            }

        # ── D3: planned target ───────────────────────────────────────────
        # Persist may still ride fresh highs at/above target under Phase B
        # trail — but on any measurable pullback from HWM, bank the target
        # now. Waiting for trend flip is how Oct1/Sep11 gave 21–30% back.
        if target > 0 and value >= target:
            _bank_now = (not _persist) or _pulled or (hwm < fat_hwm - 1e-9)
            if _bank_now:
                self.logger.info(
                    f"DEBIT TARGET: {position['strategy_name']} value={value:.2f} "
                    f">= target={target:.2f} persist={_persist} pulled={_pulled}"
                )
                return "CLOSE_TARGET", EXIT_PRIORITY_TIME_TARGET, {
                    "reason_detail": (
                        "momentum_target_reached"
                        + ("_pullback" if _pulled else "")
                        + ("_persist_off" if not _persist else "")
                    ),
                    "value": value,
                }

        # ── D4: never carry a long option into the closing bell ──────────
        try:
            hard_exit = datetime.strptime(
                position.get("hard_exit_time") or "15:00", "%H:%M").time()
        except Exception:
            hard_exit = cfg.hard_exit_time
        mins_left = (
            datetime.combine(now_ist().date(), hard_exit)
            - datetime.combine(now_ist().date(), current_time)
        ).total_seconds() / 60.0
        window = float(getattr(cfg, "momentum_final_window_min", 45))
        # PATCH_V13: a ticket OPENED inside the final window is exempt from
        # the flatten-at-breakeven rule - it was bought with 25-45 minutes
        # left, so D4 would bank it on its first profitable cycle and the
        # closing-hour route could never earn the move it exists for. Its
        # risk is still bounded three ways: the premium stop (D1), the
        # ratchet once it is free (D2), and the hard exit (D5).
        _late_ticket = bool(raw.get("momentum_late")) or (
            "late_window" in str(position.get("selection_reason") or "")
        )
        # D4b: final-hour cut. A long option still below what was paid with
        # momentum_final_cut_min left has had its trend window; theta now
        # accelerates and the close only bleeds it (Sep23 −7% at 60m left →
        # −20% at the bell, Oct16 −14% → −21%). Tickets opened inside the
        # cut window are exempt so the entry spread cannot trigger it.
        _cut_min = float(getattr(cfg, "momentum_final_cut_min", 0) or 0)
        if _cut_min > 0 and mins_left <= _cut_min and not _late_ticket:
            try:
                _et = datetime.fromisoformat(str(position.get("entry_time")))
                _entry_left = (
                    datetime.combine(_et.date(), hard_exit)
                    - datetime.combine(_et.date(), _et.time())
                ).total_seconds() / 60.0
            except Exception:
                _entry_left = _cut_min + 1.0
            if _entry_left > _cut_min and value < entry_value:
                return "CLOSE_STOP", EXIT_PRIORITY_PRICE_STOP, {
                    "reason_detail": (
                        f"momentum_final_hour_cut_{value:.2f}"
                        f"<{entry_value:.2f}_{mins_left:.0f}m_left"
                    ),
                    "minutes_left": mins_left,
                }
        if mins_left <= window and not _late_ticket:
            if value >= entry_value + rt_cost:
                return "CLOSE_TARGET", EXIT_PRIORITY_TIME_TARGET, {
                    "reason_detail": "momentum_flat_before_close",
                    "minutes_left": mins_left,
                }
        if current_time >= hard_exit:
            return "HARD_EXIT_15:00", EXIT_PRIORITY_HARD_EXIT, {
                # PATCH_V14: the action string stays the literal the close
                # bookkeeping classifies on; the reason detail now says WHICH
                # hard exit fired. A weekly squared at 15:15 used to be
                # reported, persisted and attributed as "HARD_EXIT_15:00",
                # which is the kind of label that gets an operator to believe
                # a config value is being honoured when it is not.
                "reason_detail": f"hard_exit_{hard_exit:%H:%M}",
                "hard_exit_time": str(hard_exit),
                "current_time": str(current_time),
            }

        return "HOLD", 0, {
            "current_premium":     current_premium,
            "liquidation_premium": liq_premium,
            "debit_value":         value,
            "entry_value":         entry_value,
        }

    def _monitor_clean_long(
        self, position: dict, spot: float, liq_premium: float
    ) -> Tuple[str, int, dict]:
        """Misc/clean_long_v1_preregistration.md, v1b exits, on spot:
        stop at the stop-anchor (OR midpoint, or far OR extreme on a
        failed-breakout mid-flip); once spot is +1R in favour the stop
        trails at max(entry, best - 1R) (mirrored for puts); flat at
        15:00. R = |entry spot - stop-anchor|.

        v4 premium trail (CLEAN_LONG_PREM_TRAIL): 0DTE only, and only at
        or after CLEAN_LONG_PREM_AFTER (default 14:00). After the +1R spot
        trail has armed, also exit when liquidation value gives back
        CLEAN_LONG_PREM_GIVEBACK of (peak − entry), once peak ≥
        CLEAN_LONG_PREM_ARM_MULT × entry. Afternoon-only avoids cutting
        Sep15/Sep22 morning runners; still banks Nov3 expiry bleed.
        DTE1+ keeps spot-only exits."""
        reason = str(position.get("selection_reason") or "")
        try:
            kv = dict(p.split("=", 1) for p in reason.split(":")[1:] if "=" in p)
            direction = 1 if int(kv.get("dir", "1")) > 0 else -1
            or_mid = float(kv["or_mid"])
            # Prefer explicit stop= (flip trades); fall back to or_mid.
            stop_anchor = float(kv["stop"]) if "stop" in kv else or_mid
            es = float(position.get("entry_spot") or 0.0)
        except (KeyError, TypeError, ValueError):
            self.logger.error(f"clean_long: unparseable reason {reason!r}")
            return "HOLD", 0, {"reason_detail": "clean_long_unparseable"}
        if es <= 0 or spot <= 0:
            return "HOLD", 0, {"reason_detail": "clean_long_no_spot"}
        pid = str(position.get("position_id"))
        st = self.market_engine.state
        best_map = dict(st.get("clean_long_best") or {})
        best = float(best_map.get(pid, es))
        best = max(best, spot) if direction > 0 else min(best, spot)
        best_map[pid] = best
        st["clean_long_best"] = best_map
        R = abs(es - stop_anchor)
        stop = stop_anchor
        if R > 0 and (best - es) * direction >= R:
            trail = best - direction * R
            stop = (
                max(stop_anchor, es, trail) if direction > 0
                else min(stop_anchor, es, trail)
            )
        # Breakeven (CLEAN_LONG_BE_R): once spot has gone be_r x R in favour,
        # the stop is never worse than the entry spot.
        _be_r = float(getattr(self.config, "clean_long_be_r", 0.0) or 0.0)
        if _be_r > 0 and R > 0 and (best - es) * direction >= _be_r * R:
            stop = max(stop, es) if direction > 0 else min(stop, es)
        # Same sign convention as the debit ladder: a long's liquidation
        # premium is stored negative, its entry_credit is -debit.
        try:
            entry_value = abs(float(position.get("entry_credit") or 0.0))
            value = -float(liq_premium or 0.0)
        except (TypeError, ValueError):
            entry_value, value = 0.0, 0.0
        winning = entry_value > 0 and value > entry_value
        ctx = {
            "stop_spot": round(stop, 2),
            "best_spot": round(best, 2),
            "R": round(R, 2),
            "stop_anchor": round(stop_anchor, 2),
        }
        # Per-trade rupee backstop (CLEAN_LONG_RISK_RS): open loss at the
        # liquidation bid plus entry and estimated exit costs. Prefer the
        # per-ticket :risk= stamped at entry (residual / event-gap size).
        _risk_rs = float(getattr(self.config, "clean_long_risk_rs", 0.0) or 0.0)
        try:
            _rk = dict(
                x.split("=", 1) for x in reason.split(":")[1:] if "=" in x
            ).get("risk")
            if _rk is not None:
                _risk_rs = max(float(_rk), 0.0)
        except (TypeError, ValueError):
            pass
        if _risk_rs > 0 and entry_value > 0:
            try:
                _qty = int(position.get("final_lots") or 0) * float(self.config.lot_size or 65)
                _costs = 2.0 * float(position.get("entry_costs_rupees") or 0.0)
            except (TypeError, ValueError):
                _qty, _costs = 0.0, 0.0
            _open_loss = (entry_value - value) * _qty + _costs
            ctx["open_loss_rs"] = round(_open_loss, 0)
            if _qty > 0 and _open_loss >= _risk_rs:
                ctx["reason_detail"] = "clean_long_risk_cap"
                _msg = (
                    f"clean_long RISK_CAP: open_loss=Rs{_open_loss:.0f} "
                    f">= budget=Rs{_risk_rs:.0f} pid={pid} "
                    f"{str(position.get('strategy_name') or '')} "
                    f"— reverse only if narrow-OR / residual allows"
                )
                self._alert("WARNING", _msg)
                return "CLOSE_STOP", EXIT_PRIORITY_PRICE_STOP, ctx
        if (spot - stop) * direction <= 0:
            ctx["reason_detail"] = (
                "clean_long_trail_stop" if stop != stop_anchor else "clean_long_or_mid_stop"
            )
            if winning:
                return "CLOSE_TARGET", EXIT_PRIORITY_PROFIT_LOCK, ctx
            return "CLOSE_STOP", EXIT_PRIORITY_PRICE_STOP, ctx
        # Premium giveback (v4): 0DTE only, at/after CLEAN_LONG_PREM_AFTER
        # (default 14:00), and only after the +1R spot trail has armed.
        # Earlier-day evaluation cut Sep15/Sep22 morning runners
        # (−₹80k vs baseline). Afternoon window still banks Nov3 bleed
        # while spot held above the trail. DTE1+ stays spot-only.
        try:
            _dte = int(position.get("actual_dte") if position.get("actual_dte") is not None else -1)
        except (TypeError, ValueError):
            _dte = -1
        trail_armed = R > 0 and (best - es) * direction >= R
        _prem_on = bool(getattr(self.config, "clean_long_prem_trail", True))
        _gb = float(getattr(self.config, "clean_long_prem_giveback", 0.25) or 0.0)
        _after = str(getattr(self.config, "clean_long_prem_after", "14:00") or "14:00")
        _now_hm = now_ist().strftime("%H:%M")
        if (
            _prem_on and _gb > 0 and _dte == 0 and trail_armed
            and _now_hm >= _after
            and entry_value > 0 and value > 0
        ):
            try:
                peak_val = abs(float(position.get("peak_credit_liq") or 0.0))
            except (TypeError, ValueError):
                peak_val = 0.0
            peak_val = max(peak_val, value)
            _arm = float(getattr(self.config, "clean_long_prem_arm_mult", 1.50) or 1.50)
            if peak_val >= entry_value * _arm:
                floor = peak_val - _gb * (peak_val - entry_value)
                ctx["prem_peak"] = round(peak_val, 2)
                ctx["prem_floor"] = round(floor, 2)
                ctx["prem_after"] = _after
                if value <= floor + 1e-9:
                    ctx["reason_detail"] = "clean_long_prem_trail"
                    return (
                        ("CLOSE_TARGET" if winning else "CLOSE_STOP"),
                        EXIT_PRIORITY_PROFIT_LOCK,
                        ctx,
                    )
        if now_ist().time() >= dtime(15, 0):
            ctx["reason_detail"] = "clean_long_time_15:00"
            return ("CLOSE_TARGET" if winning else "CLOSE_STOP"), EXIT_PRIORITY_TIME_TARGET, ctx
        return "HOLD", 0, ctx

    def monitor_position(
        self, position: dict, signals: dict
    ) -> Tuple[str, int, dict]:
        """
        Monitor one open position and determine exit action.

        Returns (action, priority, context) where:
        action: "HOLD", "TIGHTEN_STOP", "CLOSE_STOP", "CLOSE_TARGET",
                "HARD_EXIT_15:00"
        priority: exit priority number (1-7) or 0 for HOLD
        context: dict with details

        Exit priorities checked in strict order:
        1. Delta breach (immediate risk)
        2. Spot proximity (structural risk)
        3. Price stop (predefined loss limit)
        4. Profit lock (convert winning trade to free trade)
        5. Cheap buyback (eliminate tail risk)
        6. Time-based target (take profit at scheduled times)
        7. Hard exit (time-based forced close)
        """
        # PATCH_V13: remember the tape the position was last marked on, so
        # the close bookkeeping below can record WHERE the session exited.
        # The anti-churn gate in the strategy engine measures the re-entry
        # from this spot, and without it the engine re-sold the same regime
        # at the same price fifteen seconds after banking a winner
        # (measured 2026-09-09: +625 banked at 12:30:01 on spot 23,511, a
        # four-leg condor entered at 12:31:01 on spot 23,516).
        try:
            self.market_engine.state["_last_monitor_spot"] = float(
                signals.get("spot") or 0.0)
        except (TypeError, ValueError, AttributeError):
            pass

        legs         = self._get_position_legs(position["position_id"])
        open_legs    = [l for l in legs if l.get("leg_status") == "OPEN"]
        # P62: OPEN with zero live legs = bookkeeping zombie (close crashed
        # after legs were marked CLOSED, or broker flat while local OPEN).
        if not open_legs:
            self.logger.critical(
                f"OPEN {position['position_id'][:16]} has 0 OPEN legs — "
                f"finalizing local CLOSED (LEGS_ALREADY_FLAT)"
            )
            return self._finalize_empty_open_position(position)

        chain        = self.market_engine.last_chain
        current_time = now_ist().time()
        spot         = float(signals.get("spot") or 0)

        # Get chain for the correct expiry
        chain_expiry = self.market_engine.last_chain_expiry
        # PATCH_V12: keep the last chain per expiry so a position is
        # always marked on its OWN series. Without this, a Tuesday
        # session whose active expiry flips mid-position (0DTE listed
        # at midday) marks the morning's weekly spread on 0DTE quotes
        # — or, with the guard below, goes blind and holds everything
        # to the bell. (The strategy layer now refuses Tuesday
        # pre-0DTE entries, so this is defence in depth — and it is
        # what makes replayed marks honest whenever series coverage
        # is partial.)
        try:
            _cache = getattr(self, "_chain_by_expiry", None)
            if _cache is None:
                _cache = {}
                self._chain_by_expiry = _cache
            if chain and chain_expiry is not None:
                try:
                    _cache[str(chain_expiry.isoformat())] = dict(chain)
                    while len(_cache) > 3:
                        _cache.pop(next(iter(_cache)))
                except Exception:
                    pass
            _want = str(position.get("target_expiry") or "")[:10]
            if _want and chain_expiry is not None and str(chain_expiry.isoformat())[:10] != _want:
                _cached = _cache.get(_want)
                if _cached:
                    chain = _cached
                    chain_expiry = None  # already the position's own chain
        except Exception:
            pass
        if chain_expiry and chain_expiry.isoformat() != position.get("target_expiry"):
            chain = {}  # Wrong expiry chain — use empty dict (falls back to entry price)

        # v3.1: two marks are now maintained. current_premium is the MID —
        # the right number to report and to trigger a stop on (it is not
        # jumpy). liq_premium is the LIQUIDATION value — what it actually
        # costs to get out — and it is the only honest basis for a
        # profit-taking decision.
        current_premium = self._compute_current_premium(open_legs, chain)
        liq_premium     = self._liquidation_premium(open_legs, chain)
        if not chain:
            liq_premium = current_premium

        # Credit peak: lowest liquidation mark seen (most profitable).
        _peak_credit_liq = None
        try:
            _prev_peak = position.get("peak_credit_liq")
            if _prev_peak is not None:
                _peak_credit_liq = min(float(_prev_peak), float(liq_premium))
            else:
                _peak_credit_liq = float(liq_premium)
        except (TypeError, ValueError):
            _peak_credit_liq = None
        _upd_mark = {
            "last_known_premium":       current_premium,
            "last_liquidation_premium": liq_premium,
            "updated_at":               now_ist().isoformat(),
        }
        if _peak_credit_liq is not None:
            _upd_mark["peak_credit_liq"] = _peak_credit_liq
            position["peak_credit_liq"] = _peak_credit_liq
        self.db.update(
            "positions",
            _upd_mark,
            {"position_id": position["position_id"]},
        )

        # v3.2: actual_dte is read by the priority-1 delta gate below, so
        # it is resolved before the exit ladder rather than half way down.
        actual_dte = int(position.get("actual_dte") or 0)
        entry_credit = float(position.get("entry_credit") or 0)
        gross_credit = float(position.get("gross_credit") or entry_credit)
        stop_premium = float(position.get("stop_premium") or 0)
        target_premium = float(position.get("target_premium") or 0)
        opening_straddle = float(position.get("opening_straddle_at_entry") or 0)
        profit_lock_activated = bool(position.get("profit_lock_activated"))
        profit_lock_stop_level = position.get("profit_lock_stop_level")

        # CLEAN_LONG_V1 positions run only the pre-registered exits.
        if str(position.get("selection_reason") or "").startswith("clean_long_v1:"):
            return self._monitor_clean_long(position, spot, liq_premium)

        _hard_take = self._hard_profit_take_exit(
            position, liq_premium, current_premium)
        if _hard_take is not None:
            return _hard_take

        # ── v5: a net-debit position runs its own ladder ─────────────────
        # Everything below is written for a structure that was SOLD: premium
        # stops on expansion, targets on decay, a spot backstop derived from a
        # short strike, a cheap-buyback on the short legs. A bought option
        # inverts all of it, and falling through would leave a long position
        # with no stop at all until the hard exit.
        if entry_credit < 0 or str(position.get("strategy_type") or "").upper() == "BUY":
            return self._monitor_debit_position(
                position, open_legs, chain, current_time, spot,
                current_premium, liq_premium,
                signals=signals,  # PATCH_V12: trend-persist hold
            )

        # ── Trend-first flip: the strategy engine qualified a trend long
        # against this credit (MOMENTUM_TREND_FIRST) and asked for a flat book.
        _flat_ids = self.market_engine.state.get("trend_first_flatten") or []
        if str(position.get("position_id")) in [str(x) for x in _flat_ids]:
            _rest = [x for x in _flat_ids if str(x) != str(position.get("position_id"))]
            if _rest:
                self.market_engine.state["trend_first_flatten"] = _rest
            else:
                self.market_engine.state.pop("trend_first_flatten", None)
            _ctx = {"reason_detail": "trend_first_flip", "liq_premium": liq_premium}
            self.market_engine.state["_tf_flip_closing"] = True
            if liq_premium <= entry_credit:
                return "CLOSE_TARGET", EXIT_PRIORITY_TIME_TARGET, _ctx
            return "CLOSE_STOP", EXIT_PRIORITY_PRICE_STOP, _ctx

        # Soft-stop grace disabled: holding micro WIDE stops deepened reds
        # (Nov3 −₹168 → −₹1,058). Structural stops remain authoritative.
        _grace_fire = False
        _grace_age = 99.0
        _grace_adverse = 0.0

        # ── Priority 1: Delta breach ──────────────────────────────────────
        # Short leg delta > 0.40 → close immediately
        for leg in open_legs:
            if leg["action"] != "SELL":
                continue
            strike   = float(leg.get("strike", 0))
            opt_type = str(leg.get("option_type", ""))
            opt      = chain.get(strike, {}).get(opt_type, {}) if chain else {}
            cur_delta = abs(float(opt.get("delta", leg.get("entry_delta", 0)) or 0))

            strategy_name_p1 = position.get("strategy_name", "")
            # v3.2: a single flat 0.28 delta exit for every DTE is barely
            # above the 0.15-0.22 delta the engine sells at, so ordinary
            # drift - not a threat to the structure - closes winners at a
            # scratch and pays the round trip for nothing. Expiry day
            # needs the widest band precisely because delta moves fastest
            # there and mean-reverts just as fast; the premium stop and
            # the spot backstop remain the real risk controls.
            #
            # Entry-relative breach: the absolute thresholds below are
            # FLOORS, and the live threshold is the short's own entry
            # delta plus a buffer. A flat 0.30 exit against a 0.43 entry
            # is a stop-loss placed through the entry price — measured
            # 2026-09-09, three bear-call spreads stopped out 15 seconds
            # after entry with no adverse move at all. EM-clamped DTE>=1
            # shorts legitimately carry higher delta (delta prices days
            # of risk; the hold is hours), so the exit must adapt to what
            # was sold: entry + 0.15 is roughly the same adverse spot
            # move the backstop defends, which is exactly when this
            # ladder rung should fire. 0DTE behaviour is unchanged in
            # practice (0.22 + 0.15 = 0.37 against the old 0.35).
            if "BUTTERFLY" in strategy_name_p1:
                delta_thresh_p1 = 0.72
            else:
                # v44: floor blended on sqrt-life (0.45 DTE0 -> ~0.36 DTE1
                # -> 0.30 DTE2+), replacing the DTE0 / DTE1+ step.
                _abs_p1 = self.config.delta_close_for_dte(actual_dte)
                try:
                    _entry_d_p1 = abs(float(leg.get("entry_delta", 0) or 0))
                except (TypeError, ValueError):
                    _entry_d_p1 = 0.0
                if _entry_d_p1 > 0:
                    _buf_p1 = float(getattr(
                        self.config, "delta_breach_buffer", 0.15
                    ))
                    _cap_p1 = float(getattr(
                        self.config, "delta_breach_cap", 0.65
                    ))
                    delta_thresh_p1 = min(
                        max(_entry_d_p1 + _buf_p1, _abs_p1), _cap_p1
                    )
                else:
                    delta_thresh_p1 = _abs_p1
            if cur_delta > delta_thresh_p1:
                if _grace_fire:
                    self.logger.info(
                        f"ENTRY GRACE skip delta breach "
                        f"{opt_type} {strike:.0f} age={_grace_age:.1f}m "
                        f"adverse={_grace_adverse:.2f}"
                    )
                    continue
                self.logger.warning(
                    f"PRIORITY 1 DELTA BREACH: {leg['action']} {opt_type} "
                    f"{strike:.0f} delta={cur_delta:.3f} > {delta_thresh_p1}"
                )
                return "CLOSE_STOP", EXIT_PRIORITY_DELTA_BREACH, {
                    "reason_detail": f"delta_breach_{cur_delta:.3f}",
                    "strike": strike,
                    "opt_type": opt_type,
                    "cur_delta": cur_delta,
                }

        # ── Priority 2: Spot proximity ────────────────────────────────────
        # Spot within 40pts of any short strike
        strategy_name_p2 = position.get("strategy_name", "")
        raw_params_p2 = json.loads(position.get("raw_params_json") or "{}")
        wing_width_p2 = float(raw_params_p2.get("wing_width") or 150)
        # v3.1: a flat 40pt proximity is 0.22% of an 18,000 index and only
        # 0.15% of a 26,000 one — the structural protection silently weakened
        # as NIFTY rose, so by 2026 the engine was sitting closer to its short
        # strikes than it was designed to. Scaled to spot, with the configured
        # absolute value kept as a floor.
        _prox_base = float(self.config.spot_proximity_pts or 40)
        _prox_pct  = float(getattr(self.config, "spot_proximity_pct", 0.0016))
        _prox_scaled = max(_prox_base, spot * _prox_pct) if spot > 0 else _prox_base
        proximity_pts = (
            max(int(wing_width_p2 * 0.55), int(_prox_scaled))
            if "BUTTERFLY" in strategy_name_p2
            else _prox_scaled
        )
        # ── v3.2: proximity to a short strike is the wrong test for an ─
        # at-the-money structure. An iron butterfly is SOLD at the money:
        # spot sits on the short strike from the first tick, so
        # abs(spot - strike) was ~0 against a proximity band of
        # 0.55 x wing and the position was closed for "structural risk"
        # on its own entry cycle - every time, before it could earn a
        # rupee of the theta it was opened to collect. What actually
        # threatens a fly is spot reaching the LONG wings, where the
        # structure is at max loss, so that is what is measured.
        if spot > 0:
            _prox_action = "SELL"
            if "BUTTERFLY" in strategy_name_p2:
                _prox_action = "BUY"
            # v3.9: on expiry-day verticals the absolute proximity band
            # can exceed the whole gap to the short strike (a delta-0.3+
            # short ~45 points away against a 40pt band), which would
            # flatten the trade at entry+5pts regardless of structure.
            # The band is then bounded by (1 - prox_gap_frac) of the
            # entry gap for each short leg - the same line the EV gate
            # now prices - so the defense is where the risk model said
            # it would be when the trade was approved.
            # v44: the gap-relative bound is structural (a band can never
            # be wider than the room the trade was approved with) and is
            # applied on every DTE, not only expiry day. On weeklies the
            # short sits 150-300pts out, so 0.30 x gap exceeds the
            # absolute band and the min() leaves it unchanged; the rule
            # only bites where the gap is small enough that it should.
            _prox_dte0 = ("BUTTERFLY" not in strategy_name_p2)
            _prox_gap_frac = float(getattr(self.config, "prox_gap_frac_dte0", 0.70))
            _entry_spot_p2 = float(position.get("entry_spot") or 0)
            # 0DTE with-trend HIGH credits park the short inside the
            # proximity band by design (fat tip). Priority-2 then fires on
            # noise and kills theta (Oct6 BPS → −₹190). Skip P2 for that
            # entry structure; premium + delta stops remain. (Live px gate
            # is wrong here: tip BPS often maps under RANGE while
            # PREMIUM_SELL_BULL is the thesis — that re-armed P2 at +15s.)
            _prox_skip = False
            try:
                _prox_conf = str(
                    position.get("confidence_at_entry")
                    or position.get("confidence_level_at_entry")
                    or ""
                ).upper()
                _prox_fr = str(position.get("final_regime_at_entry") or "")
                _prox_with_trend = (
                    (
                        strategy_name_p2 == "BULL_PUT_SPREAD"
                        and _prox_fr == "PREMIUM_SELL_BULL"
                    )
                    or (
                        strategy_name_p2 == "BEAR_CALL_SPREAD"
                        and _prox_fr == "PREMIUM_SELL_BEAR"
                    )
                )
                _prox_skip = (
                    actual_dte == 0
                    and _prox_conf == "HIGH"
                    and _prox_with_trend
                    and bool(
                        getattr(self.config, "prox_skip_dte0_with_trend", True)
                    )
                )
            except Exception:
                _prox_skip = False
            if not _prox_skip:
                for leg in open_legs:
                    if leg["action"] != _prox_action:
                        continue
                    strike = float(leg.get("strike", 0))
                    _band = proximity_pts
                    if _prox_dte0 and _entry_spot_p2 > 0:
                        _gap = abs(strike - _entry_spot_p2)
                        if _gap > 0:
                            _band = min(
                                proximity_pts,
                                max((1.0 - _prox_gap_frac) * _gap, 10.0),
                            )
                    if abs(spot - strike) <= _band:
                        if _grace_fire:
                            self.logger.info(
                                f"ENTRY GRACE skip spot proximity "
                                f"age={_grace_age:.1f}m "
                                f"adverse={_grace_adverse:.2f}"
                            )
                            continue
                        self.logger.warning(
                            f"PRIORITY 2 SPOT PROXIMITY: spot={spot:.0f} "
                            f"within {_band:.0f}pts of {_prox_action} "
                            f"{leg['option_type']} {strike:.0f}"
                        )
                        return "CLOSE_STOP", EXIT_PRIORITY_SPOT_PROXIMITY, {
                            "reason_detail": f"spot_proximity_{abs(spot - strike):.0f}pts",
                            "strike": strike,
                            "spot": spot,
                        }

        # ── TapeState WHEN flatten: adverse impulse / force_flat (additive)
        # Fires before trend-flip so a surprise bounce cuts wrong-side
        # credit/debit without rewriting Priority 1–7 or profit-lock math.
        try:
            if bool(getattr(self.config, "tape_state_exit_gate", False)):
                _ti_name = str(position.get("strategy_name") or "")
                _ti_hold = 9999.0
                try:
                    _ti_et = position.get("entry_time")
                    if _ti_et:
                        _ti_hold = (
                            now_ist() - datetime.fromisoformat(str(_ti_et))
                        ).total_seconds() / 60.0
                except Exception:
                    _ti_hold = 9999.0
                _ti_min = float(getattr(
                    self.config, "surprise_impulse_exit_min_hold_min", 1.0) or 1.0)
                _ti_raw = {}
                try:
                    _ti_raw = json.loads(position.get("raw_params_json") or "{}")
                except Exception:
                    _ti_raw = {}
                _ti_fade = bool(
                    _ti_raw.get("afternoon_high_fade")
                    or _ti_raw.get("afternoon_low_fade")
                )
                # Never flatten a winner (same discipline as trend-flip).
                if entry_credit > 0:
                    _ti_under = liq_premium > entry_credit * 1.05
                elif entry_credit < 0:
                    _ti_under = (
                        abs(float(liq_premium or 0.0))
                        < abs(entry_credit) * 0.95
                    )
                else:
                    _ti_under = False
                if (not _ti_fade) and _ti_hold >= _ti_min and _ti_under:
                    _ti_up = float(signals.get("spot_impulse_up_pts") or 0.0)
                    _ti_dn = float(signals.get("spot_impulse_down_pts") or 0.0)
                    try:
                        _ti_spot = float(signals.get("spot") or 0.0)
                        _ti_vix = float(signals.get("vix") or 12.0)
                        _ti_pct = float(getattr(
                            self.config, "spot_velocity_pct", 0.0014) or 0.0014)
                        _ti_lim = max(
                            (_ti_spot * _ti_pct * (
                                1.0 + max(0.0, (_ti_vix - 12.0)) / 24.0
                            )) if _ti_spot > 0 else 35.0,
                            25.0,
                        )
                    except (TypeError, ValueError):
                        _ti_lim = 25.0
                    _ti_force = bool(signals.get("tape_force_flat"))
                    _ti_state = str(signals.get("tape_state") or "")
                    try:
                        _ti_tside = int(signals.get("tape_side") or 0)
                    except (TypeError, ValueError):
                        _ti_tside = 0
                    # force_flat only when TURN is against THIS position
                    # (tape_side = stale regime being attacked).
                    _ti_against = False
                    _ti_detail = ""
                    if _ti_name == "BEAR_CALL_SPREAD" and (
                        _ti_up > _ti_lim
                        or (
                            _ti_force and _ti_state == "TURN_STARTING"
                            and _ti_tside <= 0 and _ti_up >= _ti_dn
                        )
                    ):
                        _ti_against = True
                        _ti_detail = f"impulse_up_{_ti_up:.0f}_gt_{_ti_lim:.0f}"
                    elif _ti_name == "BULL_PUT_SPREAD" and (
                        _ti_dn > _ti_lim
                        or (
                            _ti_force and _ti_state == "TURN_STARTING"
                            and _ti_tside >= 0 and _ti_dn >= _ti_up
                        )
                    ):
                        _ti_against = True
                        _ti_detail = f"impulse_dn_{_ti_dn:.0f}_gt_{_ti_lim:.0f}"
                    elif _ti_name == "LONG_PUT" and (
                        _ti_up > _ti_lim
                        or (
                            _ti_force and _ti_state == "TURN_STARTING"
                            and _ti_tside <= 0 and _ti_up >= _ti_dn
                        )
                    ):
                        _ti_against = True
                        _ti_detail = f"impulse_up_{_ti_up:.0f}_gt_{_ti_lim:.0f}"
                    elif _ti_name == "LONG_CALL" and (
                        _ti_dn > _ti_lim
                        or (
                            _ti_force and _ti_state == "TURN_STARTING"
                            and _ti_tside >= 0 and _ti_dn >= _ti_up
                        )
                    ):
                        _ti_against = True
                        _ti_detail = f"impulse_dn_{_ti_dn:.0f}_gt_{_ti_lim:.0f}"
                    if _ti_against:
                        if _grace_fire:
                            self.logger.info(
                                f"SOFT-STOP GRACE skip tape impulse "
                                f"{_ti_detail} adverse={_grace_adverse:.2f}"
                            )
                        else:
                            self.logger.warning(
                                f"TAPE ADVERSE IMPULSE: {_ti_name} {_ti_detail} "
                                f"hold={_ti_hold:.1f}m state={_ti_state}"
                            )
                            return "CLOSE_STOP", EXIT_PRIORITY_PRICE_STOP, {
                                "reason_detail": (
                                    f"tape_adverse_impulse_{_ti_detail}"
                                    f"_state_{_ti_state or 'na'}"
                                ),
                            }
        except Exception as _ti_exc:
            self.logger.debug(f"tape impulse exit skipped: {_ti_exc}")

        # ── PATCH_V12 Priority 2.5: trend-flip exit for verticals ─────────
        # A BEAR_CALL held into a MEASURED uptrend (or BULL_PUT into a
        # measured downtrend) is no longer the trade that was approved
        # — the premium stop will take it eventually, at a worse
        # price. Measured 2026-09-11: a bear call held 85 minutes
        # into a CPI rally to a -Rs 3,924 premium stop; the flip was
        # measurable ~25 minutes earlier at roughly half the loss.
            # Fires only when the flip is measured (mature ADX >= 20),
            # the position is underwater (never cut a winner on a regime
            # flicker), and the trade has cleared trend_flip_min_hold_min.
            # Condors/flys are exempt: a trend does not invalidate both
            # sides at once.
        #
        # Sticky latch: Sep18 BCS saw UPTREND↔RANGE flicker while slowly
        # bleeding — flip never armed on RANGE bars. Latch the adverse
        # label for 25m so underwater exits still fire through flicker.
        try:
            _flip_name = str(position.get("strategy_name") or "")
            _flip_px   = str(signals.get("price_regime") or "")
            _flip_adx  = float(signals.get("adx_15") or 0.0)
            _flip_mat  = bool(signals.get("adx_15_mature", False))
            _flip_hold_min = 9999.0
            try:
                _flip_entry_t = position.get("entry_time")
                if _flip_entry_t:
                    _flip_hold_min = (
                        now_ist() - datetime.fromisoformat(str(_flip_entry_t))
                    ).total_seconds() / 60.0
            except Exception:
                _flip_hold_min = 9999.0
            _flip_against = (
                (_flip_name == "BEAR_CALL_SPREAD" and
                 _flip_px in ("UPTREND", "STRONG_UPTREND"))
                or (_flip_name == "BULL_PUT_SPREAD" and
                    _flip_px in ("DOWNTREND", "STRONG_DOWNTREND"))
            )
            _flip_pid = str(position.get("position_id") or "")
            _flip_latch_key = f"adverse_flip_latch_{_flip_pid}"
            if (
                _flip_against and _flip_mat and _flip_adx >= 20.0
                and _flip_pid
            ):
                self.market_engine.state[_flip_latch_key] = {
                    "px": _flip_px,
                    "adx": _flip_adx,
                    "t": now_ist().isoformat(),
                }
            # Sticky adverse latch: Sep18 BCS flickered UPTREND↔RANGE while
            # bleeding — labelled flip never armed on RANGE bars. Only extend
            # the underwater stop through flicker when location is also
            # against the credit side (avoids Sep16 mild-bleed false stops).
            _flip_sticky = False
            _flip_sticky_px = _flip_px
            _latch = self.market_engine.state.get(_flip_latch_key) or {}
            if (not _flip_against) and isinstance(_latch, dict) and _latch.get("t"):
                try:
                    _latch_age = (
                        now_ist() - datetime.fromisoformat(str(_latch["t"]))
                    ).total_seconds() / 60.0
                    _sp_s = float(signals.get("spot") or 0.0)
                    _dh_s = float(
                        signals.get("day_high_so_far")
                        or signals.get("day_high") or 0.0
                    )
                    _dl_s = float(
                        signals.get("day_low_so_far")
                        or signals.get("day_low") or 0.0
                    )
                    _rr_s = (_dh_s - _dl_s) if (_dh_s > _dl_s > 0) else 0.0
                    _loc_s = (
                        (_sp_s - _dl_s) / _rr_s
                        if _rr_s > 1.0 and _sp_s > 0 else 0.5
                    )
                    _loc_against = (
                        (_flip_name == "BEAR_CALL_SPREAD"
                         and _rr_s >= 85.0 and _loc_s >= 0.60)
                        or (_flip_name == "BULL_PUT_SPREAD"
                            and _rr_s >= 85.0 and _loc_s <= 0.40)
                    )
                    if (
                        _latch_age <= 20.0
                        and _flip_mat
                        and _flip_adx >= 22.0
                        and _flip_px in ("RANGE", "CHOPPY")
                        and _loc_against
                    ):
                        _flip_sticky = True
                        _flip_sticky_px = str(_latch.get("px") or _flip_px)
                except Exception:
                    _flip_sticky = False
            _flip_raw = {}
            try:
                _flip_raw = json.loads(position.get("raw_params_json") or "{}")
            except Exception:
                _flip_raw = {}
            _flip_is_fade = bool(
                _flip_raw.get("afternoon_high_fade")
                or _flip_raw.get("afternoon_low_fade")
            )
            _flip_under_need = (
                entry_credit * 1.12 if _flip_sticky else entry_credit * 1.05
            )
            _flip_hold_floor = float(
                getattr(self.config, "trend_flip_min_hold_min", 5.0) or 5.0
            )
            _flip_hold_floor = min(max(_flip_hold_floor, 3.0), 15.0)
            if (
                (_flip_against or _flip_sticky)
                and (not _flip_is_fade)
                and _flip_mat
                and _flip_adx >= 20.0
                and entry_credit > 0
                and liq_premium > _flip_under_need
                and _flip_hold_min >= _flip_hold_floor
            ):
                if _grace_fire:
                    self.logger.info(
                        f"SOFT-STOP GRACE skip trend flip "
                        f"adverse={_grace_adverse:.2f}"
                    )
                else:
                    _flip_tag = _flip_sticky_px if _flip_sticky else _flip_px
                    self.logger.warning(
                        f"PATCH_V12 TREND FLIP: {_flip_name} held into "
                        f"{_flip_tag} (adx={_flip_adx:.0f} mature"
                        f"{', sticky' if _flip_sticky else ''}), "
                        f"liq={liq_premium:.2f} vs credit={entry_credit:.2f} — closing early"
                    )
                    return "CLOSE_STOP", EXIT_PRIORITY_PRICE_STOP, {
                        "reason_detail": (
                            f"trend_flip_exit_{_flip_tag}_adx_{_flip_adx:.0f}_"
                            f"liq_{liq_premium:.2f}_vs_credit_{entry_credit:.2f}"
                            f"{'_sticky' if _flip_sticky else ''}"
                        ),
                    }
            # v65m35/56: winner harvest on adverse labelled trend — require a
            # real peak (≥10% of credit) then ≥25% give-back of that peak
            # (was 45%: waited too long for the flip and lost the max).
            # Sticky latch included: Sep17 BCS peaked in RANGE after the
            # adverse UPTREND latch — labelled `_flip_against` alone missed
            # the harvest and free-traded the give-back.
            if (
                (_flip_against or _flip_sticky)
                and (not _flip_is_fade)
                and _flip_mat
                and _flip_adx >= 22.0
                and entry_credit > 0
                and liq_premium < entry_credit
                and _flip_hold_min >= max(15.0, _flip_hold_floor)
            ):
                _peak_l = float(
                    position.get("peak_credit_liq")
                    if position.get("peak_credit_liq") is not None
                    else liq_premium
                )
                _peak_gain = max(entry_credit - _peak_l, 0.0)
                _cur_gain = max(entry_credit - liq_premium, 0.0)
                _gave_back = (
                    _peak_gain >= 0.10 * entry_credit
                    and _cur_gain <= 0.75 * _peak_gain
                )
                if _gave_back:
                    _harv_tag = _flip_sticky_px if _flip_sticky else _flip_px
                    self.logger.info(
                        f"ADVERSE-FLIP WINNER HARVEST: {_flip_name} into "
                        f"{_harv_tag} adx={_flip_adx:.0f} hold={_flip_hold_min:.0f}m "
                        f"gain={_cur_gain:.2f} peak={_peak_gain:.2f}"
                        f"{' sticky' if _flip_sticky else ''}"
                    )
                    return "CLOSE_TARGET", EXIT_PRIORITY_PROFIT_LOCK, {
                        "reason_detail": (
                            f"adverse_flip_winner_harvest_{_harv_tag}"
                            f"_adx_{_flip_adx:.0f}_hold_{_flip_hold_min:.0f}m"
                            f"_gain_{_cur_gain:.2f}_peak_{_peak_gain:.2f}"
                            f"{'_sticky' if _flip_sticky else ''}"
                        ),
                    }
        except Exception as _flip_exc:
            self.logger.debug(f"trend-flip check skipped: {_flip_exc}")

        # ── Put-fade thesis break (Oct1 chart: −122pt day) ────────────────
        # Low-fade BPS that prints a NEW session low while already red has
        # failed the bounce thesis (BT Oct1 11:03→12:26 −₹6.3k). Require
        # underwater credit too — Sep17 green fades that tick a new low
        # then reverse must not be scratched (v65m18 −₹8.5k regression).
        try:
            _pf_name = str(position.get("strategy_name") or "")
            if (
                _pf_name == "BULL_PUT_SPREAD"
                and entry_credit > 0
                and liq_premium > entry_credit * 1.05
            ):
                _pf_raw = {}
                try:
                    _pf_raw = json.loads(
                        position.get("raw_params_json") or "{}"
                    )
                except Exception:
                    _pf_raw = {}
                _pf_fade = bool(
                    _pf_raw.get("afternoon_low_fade")
                    or position.get("afternoon_low_fade")
                )
                if _pf_fade:
                    _pf_hold = 9999.0
                    try:
                        _pf_et = position.get("entry_time")
                        if _pf_et:
                            _pf_hold = (
                                now_ist()
                                - datetime.fromisoformat(str(_pf_et))
                            ).total_seconds() / 60.0
                    except Exception:
                        _pf_hold = 9999.0
                    try:
                        _pf_entry = float(position.get("entry_spot") or 0.0)
                        _pf_dl = float(
                            signals.get("day_low_so_far")
                            or signals.get("day_low")
                            or 0.0
                        )
                        _pf_spot = float(signals.get("spot") or 0.0)
                        _pf_open = float(
                            signals.get("day_open_spot")
                            or signals.get("day_open")
                            or signals.get("spot_open")
                            or 0.0
                        )
                    except (TypeError, ValueError):
                        _pf_entry = _pf_dl = _pf_spot = _pf_open = 0.0
                    _pf_buf = float(
                        getattr(
                            self.config, "put_fade_new_low_break_pts", 40.0
                        ) or 40.0
                    )
                    _pf_down = float(
                        getattr(
                            self.config, "put_fade_session_down_pts", 50.0
                        ) or 50.0
                    )
                    # Sep17 UP-day fades retest lows without the session
                    # being red vs open — do not scratch those (v65m18b).
                    _session_red = (
                        _pf_open > 0
                        and _pf_spot > 0
                        and _pf_spot <= (_pf_open - _pf_down)
                    )
                    if (
                        _pf_hold >= 12.0
                        and _session_red
                        and _pf_entry > 0
                        and _pf_dl > 0
                        and _pf_dl <= (_pf_entry - _pf_buf)
                    ):
                        self.logger.warning(
                            f"PUT-FADE THESIS BREAK (down day): spot "
                            f"{_pf_spot:.0f}<=open {_pf_open:.0f}-"
                            f"{_pf_down:.0f}; day_low {_pf_dl:.0f}<="
                            f"entry {_pf_entry:.0f}-{_pf_buf:.0f}"
                        )
                        return "CLOSE_STOP", EXIT_PRIORITY_PRICE_STOP, {
                            "reason_detail": (
                                f"put_fade_down_day_new_low_dl_{_pf_dl:.0f}"
                                f"_open_{_pf_open:.0f}_spot_{_pf_spot:.0f}"
                                f"_hold_{_pf_hold:.0f}m"
                            ),
                        }
        except Exception as _pf_exc:
            self.logger.debug(f"put-fade thesis check skipped: {_pf_exc}")

        # ── v65m7z: adverse occupancy scratch (spot-path wrong-side hold) ─
        # Spot-leg hunt: Sep18/23 held BEAR credit through +20–40pt BULL
        # legs; trend-flip needs underwater and never frees a green wrong-
        # side ticket. Scratch/rotate when impulse+location run against the
        # credit side long enough that the slot is the P&L problem.
        try:
            _ao_name = str(position.get("strategy_name") or "")
            _ao_px = str(signals.get("price_regime") or "")
            _ao_adx = float(signals.get("adx_15") or 0.0)
            _ao_mat = bool(signals.get("adx_15_mature", False))
            _ao_hold = 9999.0
            try:
                _ao_et = position.get("entry_time")
                if _ao_et:
                    _ao_hold = (
                        now_ist() - datetime.fromisoformat(str(_ao_et))
                    ).total_seconds() / 60.0
            except Exception:
                _ao_hold = 9999.0
            _ao_raw = {}
            try:
                _ao_raw = json.loads(position.get("raw_params_json") or "{}")
            except Exception:
                _ao_raw = {}
            _ao_fade = bool(
                _ao_raw.get("afternoon_high_fade")
                or _ao_raw.get("afternoon_low_fade")
            )
            try:
                _ao_up = float(signals.get("spot_impulse_up_pts") or 0.0)
                _ao_dn = float(signals.get("spot_impulse_down_pts") or 0.0)
            except (TypeError, ValueError):
                _ao_up = _ao_dn = 0.0
            try:
                _sp_a = float(signals.get("spot") or 0.0)
                _dh_a = float(
                    signals.get("day_high_so_far")
                    or signals.get("day_high") or 0.0
                )
                _dl_a = float(
                    signals.get("day_low_so_far")
                    or signals.get("day_low") or 0.0
                )
                _rr_a = (_dh_a - _dl_a) if (_dh_a > _dl_a > 0) else 0.0
                _loc_a = (
                    (_sp_a - _dl_a) / _rr_a
                    if _rr_a > 1.0 and _sp_a > 0 else 0.5
                )
            except (TypeError, ValueError, ZeroDivisionError):
                _rr_a, _loc_a = 0.0, 0.5
            try:
                _ao_lim = max(
                    25.0,
                    float(signals.get("spot") or 0.0) * 0.0012,
                )
            except (TypeError, ValueError):
                _ao_lim = 25.0
            _ao_against = (
                (
                    _ao_name == "BEAR_CALL_SPREAD"
                    and _ao_up >= _ao_lim
                    and _rr_a >= 85.0
                    and _loc_a >= 0.60
                    and _ao_px in (
                        "UPTREND", "STRONG_UPTREND", "RANGE", "CHOPPY"
                    )
                )
                or (
                    _ao_name == "BULL_PUT_SPREAD"
                    and _ao_dn >= _ao_lim
                    and _rr_a >= 85.0
                    and _loc_a <= 0.40
                    and _ao_px in (
                        "DOWNTREND", "STRONG_DOWNTREND", "RANGE", "CHOPPY"
                    )
                )
            )
            _ao_under = entry_credit > 0 and liq_premium > entry_credit * 1.05
            _ao_banked = (
                entry_credit > 0
                and (entry_credit - liq_premium) >= 0.10 * entry_credit
            )
            _ao_long = _ao_hold >= 55.0
            if (
                _ao_against
                and (not _ao_fade)
                and _ao_mat
                and _ao_adx >= 22.0
                and entry_credit > 0
                and _ao_hold >= 30.0
                and (_ao_under or _ao_banked or _ao_long)
            ):
                self.logger.info(
                    f"ADVERSE OCCUPANCY: {_ao_name} loc={_loc_a:.2f} "
                    f"px={_ao_px} adx={_ao_adx:.0f} hold={_ao_hold:.0f}m "
                    f"imp_up={_ao_up:.0f}/dn={_ao_dn:.0f} — freeing slot"
                )
                return "CLOSE_TARGET", EXIT_PRIORITY_TIME_TARGET, {
                    "reason_detail": (
                        f"adverse_occupancy_{_ao_name}_loc_{_loc_a:.2f}"
                        f"_px_{_ao_px}_hold_{_ao_hold:.0f}m"
                    ),
                }
        except Exception as _ao_exc:
            self.logger.debug(f"adverse occupancy skipped: {_ao_exc}")

        # ── v65m7v: grind-over exit (credit vertical, no full DOWNTREND) ──
        # Trend-flip waits for a labelled DOWNTREND/UPTREND. A slow rollover
        # often stays RANGE until the price stop. If the vertical is clearly
        # underwater, hold≥15m, ADX is alive, and session location has
        # flipped against the credit side, scratch via CLOSE_STOP before the
        # wing stop — frees the slot without needing the full trend label.
        try:
            _gr_name = str(position.get("strategy_name") or "")
            _gr_px = str(signals.get("price_regime") or "")
            _gr_adx = float(signals.get("adx_15") or 0.0)
            _gr_hold = 9999.0
            try:
                _gr_et = position.get("entry_time")
                if _gr_et:
                    _gr_hold = (
                        now_ist() - datetime.fromisoformat(str(_gr_et))
                    ).total_seconds() / 60.0
            except Exception:
                _gr_hold = 9999.0
            _gr_raw = {}
            try:
                _gr_raw = json.loads(position.get("raw_params_json") or "{}")
            except Exception:
                _gr_raw = {}
            _gr_fade = bool(
                _gr_raw.get("afternoon_high_fade")
                or _gr_raw.get("afternoon_low_fade")
            )
            try:
                _sp_g = float(signals.get("spot") or 0.0)
                _dh_g = float(
                    signals.get("day_high_so_far")
                    or signals.get("day_high") or 0.0
                )
                _dl_g = float(
                    signals.get("day_low_so_far")
                    or signals.get("day_low") or 0.0
                )
                _rr_g = (_dh_g - _dl_g) if (_dh_g > _dl_g > 0) else 0.0
                _loc_g = (
                    (_sp_g - _dl_g) / _rr_g
                    if _rr_g > 1.0 and _sp_g > 0 else 0.5
                )
            except (TypeError, ValueError, ZeroDivisionError):
                _rr_g, _loc_g = 0.0, 0.5
            _gr_against = (
                (_gr_name == "BULL_PUT_SPREAD"
                 and _rr_g >= 85.0 and _loc_g <= 0.40
                 and _gr_px in ("RANGE", "CHOPPY", "DOWNTREND", "STRONG_DOWNTREND"))
                or (_gr_name == "BEAR_CALL_SPREAD"
                    and _rr_g >= 85.0 and _loc_g >= 0.60
                    and _gr_px in ("RANGE", "CHOPPY", "UPTREND", "STRONG_UPTREND"))
            )
            if (
                _gr_against
                and (not _gr_fade)
                and _gr_adx >= 18.0
                and entry_credit > 0
                and liq_premium > entry_credit * 1.15
                and _gr_hold >= 15.0
            ):
                self.logger.warning(
                    f"GRIND-OVER EXIT: {_gr_name} loc={_loc_g:.2f} "
                    f"px={_gr_px} adx={_gr_adx:.0f} hold={_gr_hold:.0f}m "
                    f"liq={liq_premium:.2f} vs credit={entry_credit:.2f}"
                )
                return "CLOSE_STOP", EXIT_PRIORITY_PRICE_STOP, {
                    "reason_detail": (
                        f"grind_over_exit_{_gr_name}_loc_{_loc_g:.2f}_"
                        f"px_{_gr_px}_adx_{_gr_adx:.0f}"
                    ),
                }
        except Exception as _gr_exc:
            self.logger.debug(f"grind-over exit skipped: {_gr_exc}")

        # ── PATCH_V45: regime-rotation exit (free the single slot) ────────
        # Trend-flip above only fires when the vertical is already
        # underwater. A morning bull put that is still green while the
        # session flips to a measured bear (or the reverse) occupies the
        # only slot through the next leg. Professionals scratch/rotate on
        # the regime change and re-express on the new side; this exit is
        # CLOSE_TARGET so it does not spend the day's stop budget.
        try:
            if bool(getattr(self.config, "regime_rotation_enabled", True)):
                _rot_name = str(position.get("strategy_name") or "")
                _rot_final = str(signals.get("final_regime") or "")
                _rot_px = str(signals.get("price_regime") or "")
                _rot_adx = float(signals.get("adx_15") or 0.0)
                _rot_mat = bool(signals.get("adx_15_mature", False))
                _rot_hold = 9999.0
                try:
                    _rot_et = position.get("entry_time")
                    if _rot_et:
                        _rot_hold = (
                            now_ist() - datetime.fromisoformat(str(_rot_et))
                        ).total_seconds() / 60.0
                except Exception:
                    _rot_hold = 9999.0
                _rot_min = float(getattr(
                    self.config, "regime_rotation_min_hold_min", 25) or 25)
                _rot_adx_need = float(getattr(
                    self.config, "regime_rotation_adx_min", 22) or 22)
                _rot_raw = {}
                try:
                    _rot_raw = json.loads(position.get("raw_params_json") or "{}")
                except Exception:
                    _rot_raw = {}
                _rot_is_fade = bool(
                    _rot_raw.get("afternoon_high_fade")
                    or _rot_raw.get("afternoon_low_fade")
                )
                _rot_opp_fade = (
                    bool(_rot_raw.get("afternoon_low_fade"))
                    and bool(signals.get("afternoon_high_fade"))
                ) or (
                    bool(_rot_raw.get("afternoon_high_fade"))
                    and bool(signals.get("afternoon_low_fade"))
                )
                try:
                    _sp_r = float(signals.get("spot") or 0.0)
                    _dh_r = float(
                        signals.get("day_high_so_far")
                        or signals.get("day_high") or 0.0
                    )
                    _dl_r = float(
                        signals.get("day_low_so_far")
                        or signals.get("day_low") or 0.0
                    )
                    _rr_r = (_dh_r - _dl_r) if (_dh_r > _dl_r > 0) else 0.0
                    _lp_r = (
                        (_sp_r - _dl_r) / _rr_r
                        if _rr_r > 1.0 and _sp_r > 0 else 0.5
                    )
                except (TypeError, ValueError, ZeroDivisionError):
                    _rr_r, _lp_r = 0.0, 0.5
                _loc_high = _rr_r >= 85.0 and _lp_r >= 0.80
                _loc_low = _rr_r >= 85.0 and _lp_r <= 0.20
                # After fading one extreme, the other extreme of a real
                # range is the next ticket — even if the 15-min label
                # still says UPTREND (the label is what is being faded).
                _open_low_at_high = (
                    bool(_rot_raw.get("afternoon_low_fade")) and _loc_high
                )
                _open_high_at_low = (
                    bool(_rot_raw.get("afternoon_high_fade")) and _loc_low
                )
                # A fade overlay on a ONE-WAY tape is not a regime change:
                # rotating a with-trend vertical into that fade is selling
                # the wrong side. Opposite-extreme rotation is only for a
                # tagged fade that is now sitting at the other edge.
                _rot_fade_label = bool(
                    signals.get("afternoon_high_fade")
                    or signals.get("afternoon_low_fade")
                )
                _rot_two_way = bool(signals.get("two_way_auction"))
                _ignore_fade_rewrite = _rot_fade_label and not (
                    _rot_two_way or _open_low_at_high or _open_high_at_low
                )
                _bull_to_bear = (
                    "BULL_PUT" in _rot_name
                    and (
                        (_rot_final == "PREMIUM_SELL_BEAR"
                         and not _ignore_fade_rewrite)
                        or _rot_px in ("DOWNTREND", "STRONG_DOWNTREND")
                        or _open_low_at_high
                    )
                )
                _bear_to_bull = (
                    "BEAR_CALL" in _rot_name
                    and (
                        (_rot_final == "PREMIUM_SELL_BULL"
                         and not _ignore_fade_rewrite)
                        or _rot_px in ("UPTREND", "STRONG_UPTREND")
                        or _open_high_at_low
                    )
                )
                # Two-way / fade rotation is a location trade: ADX is
                # often mid-teens on a swinging tape. Trend rotation
                # still needs a measured ADX.
                _rot_trend_ok = _rot_mat and _rot_adx >= _rot_adx_need
                _rot_loc_ok = (
                    _rot_fade_label or _rot_two_way
                    or _open_low_at_high or _open_high_at_low
                )
                _rot_hold_need = (
                    min(_rot_min, 15.0) if _rot_loc_ok else _rot_min
                )
                # v63: IC/fly has no directional side — rotate when a measured
                # trend develops and the pin is underwater (free the slot for
                # the correct vertical/debit). Live 21-Sep IC sat through
                # UPTREND for ~2m then stopped; BT booked LONG_CALL instead.
                _ic_to_trend = (
                    ("CONDOR" in _rot_name or "BUTTERFLY" in _rot_name)
                    and _rot_px in (
                        "UPTREND", "STRONG_UPTREND",
                        "DOWNTREND", "STRONG_DOWNTREND",
                    )
                    and _rot_trend_ok
                )
                # Extreme fade while an IC still owns both sides: free the
                # slot. loc_high/low already require session rng≥85; do not
                # also require two_way (Sep25: open-spike cleared two_way
                # while loc≤0.22 from 12:49 — IC sat green). Only fires on
                # CONDOR/BUTTERFLY so one-way BCS days are untouched.
                _ic_to_fade = (
                    ("CONDOR" in _rot_name or "BUTTERFLY" in _rot_name)
                    and _rot_fade_label
                    and (_loc_high or _loc_low)
                )
                # Only rotate when the thesis is broken (underwater) or the
                # position has already banked enough that freeing the slot
                # is not abandoning unpaid edge. Flat morning winners must
                # not be scratched into a midday credit that then blocks
                # the closing-hour route (measured Sep-9) — EXCEPT a
                # location fade, which is a different trade at the edge.
                # A scratch (flat to modestly green/red) is the professional
                # two-way book: do not sit a bull put through a day-high fade.
                _underwater = (
                    entry_credit > 0 and liq_premium > entry_credit * 1.02
                )
                _banked = (
                    entry_credit > 0
                    and (entry_credit - liq_premium) >= 0.15 * entry_credit
                )
                _is_sym = ("CONDOR" in _rot_name or "BUTTERFLY" in _rot_name)
                _fade_scratch = (
                    (_rot_fade_label or _open_low_at_high or _open_high_at_low)
                    and entry_credit > 0
                    and liq_premium <= entry_credit * 1.10
                    and (
                        _is_sym
                        or self._credit_capture_covers_friction(
                            entry_credit, liq_premium, open_legs, chain
                        )
                    )
                )
                _ic_rotate = (
                    (_ic_to_trend and _underwater)
                    or (_ic_to_fade and (_banked or _fade_scratch or _underwater))
                )
                if (
                    (not _rot_raw.get("failed_break_scalp"))
                    and (not _rot_raw.get("neutral_range_vertical"))
                    and ((not _rot_is_fade) or _rot_opp_fade)
                    and (_bull_to_bear or _bear_to_bull or _ic_rotate)
                    and (_rot_trend_ok or _rot_loc_ok or _ic_rotate)
                    and _rot_hold >= (
                        min(_rot_min, 20.0) if _ic_rotate else _rot_hold_need
                    )
                    and (_underwater or _banked or _fade_scratch)
                ):
                    self.market_engine.state["_closing_regime_rotation"] = True
                    self.logger.info(
                        f"PATCH_V45 REGIME_ROTATION: {_rot_name} → "
                        f"{_rot_final or _rot_px} (adx={_rot_adx:.0f} "
                        f"held={_rot_hold:.0f}m) — freeing single slot"
                    )
                    return "CLOSE_TARGET", EXIT_PRIORITY_TIME_TARGET, {
                        "current_premium": current_premium,
                        "liquidation_premium": liq_premium,
                        "reason_detail": (
                            f"regime_rotation_{_rot_name}_to_"
                            f"{_rot_final or _rot_px}_adx_{_rot_adx:.0f}"
                        ),
                    }
        except Exception as _rot_exc:
            self.logger.debug(f"regime-rotation check skipped: {_rot_exc}")

        # ── Priority 3: Price stop ────────────────────────────────────────
        # Price stop = 0.30 × opening straddle from short strike level
        # Also check the stored price_stop_level_call and price_stop_level_put
        if spot > 0 and opening_straddle > 20:
            price_stop_pts = int(opening_straddle * self.config.price_stop_straddle_mult)

            price_stop_call = position.get("price_stop_level_call")
            price_stop_put  = position.get("price_stop_level_put")

            if price_stop_call and spot >= price_stop_call:
                self.logger.warning(
                    f"PRIORITY 3 PRICE STOP (call): spot={spot:.0f} >= "
                    f"price_stop_call={price_stop_call:.0f}"
                )
                return "CLOSE_STOP", EXIT_PRIORITY_PRICE_STOP, {
                    "reason_detail": f"price_stop_call_breached_{spot:.0f}>={price_stop_call:.0f}",
                    "spot": spot,
                    "price_stop_level": price_stop_call,
                }

            if price_stop_put and spot <= price_stop_put:
                self.logger.warning(
                    f"PRIORITY 3 PRICE STOP (put): spot={spot:.0f} <= "
                    f"price_stop_put={price_stop_put:.0f}"
                )
                return "CLOSE_STOP", EXIT_PRIORITY_PRICE_STOP, {
                    "reason_detail": f"price_stop_put_breached_{spot:.0f}<={price_stop_put:.0f}",
                    "spot": spot,
                    "price_stop_level": price_stop_put,
                }

        # Also check premium-based stop (for cases without price stop levels).
        # v3.1: the trigger deliberately stays on the MID so that a single
        # wide print cannot stop the position out on quote noise — but a hard
        # guard now fires if the price we could genuinely get out at has run
        # well past the stop. That is a real loss, not a quoting artefact, and
        # previously the engine would sit through it.
        if entry_credit > 0 and stop_premium > 0:
            if current_premium >= stop_premium:
                # When the stop was moved by the profit lock, hitting it is a
                # give-back bank (CLOSE_TARGET), not a hard stop. Checking
                # premium-stop HERE (before Priority 4) used to mis-label
                # locked winners as CLOSE_STOP and spend the stop budget
                # (Sep11 BPS locked then "stopped" +₹89 instead of banking).
                if profit_lock_activated:
                    return "CLOSE_TARGET", EXIT_PRIORITY_PROFIT_LOCK, {
                        "reason_detail": (
                            f"profit_lock_stop_hit_mid_"
                            f"{current_premium:.2f}>={stop_premium:.2f}"
                        ),
                        "current_premium": current_premium,
                        "profit_lock_stop": stop_premium,
                    }
                return "CLOSE_STOP", EXIT_PRIORITY_PRICE_STOP, {
                    "reason_detail": f"premium_stop_{current_premium:.2f}>={stop_premium:.2f}",
                    "current_premium": current_premium,
                    "stop_premium": stop_premium,
                }
            if liq_premium >= stop_premium * 1.20:
                if profit_lock_activated:
                    return "CLOSE_TARGET", EXIT_PRIORITY_PROFIT_LOCK, {
                        "reason_detail": (
                            f"profit_lock_stop_hit_liq_"
                            f"{liq_premium:.2f}>={stop_premium * 1.20:.2f}"
                        ),
                        "current_premium": current_premium,
                        "liquidation_premium": liq_premium,
                        "profit_lock_stop": stop_premium,
                    }
                return "CLOSE_STOP", EXIT_PRIORITY_PRICE_STOP, {
                    "reason_detail": (
                        f"liquidation_stop_{liq_premium:.2f}>="
                        f"{stop_premium * 1.20:.2f}"
                    ),
                    "current_premium": current_premium,
                    "liquidation_premium": liq_premium,
                    "stop_premium": stop_premium,
                }

        # PATCH_V26: scratch a weekly IC that is not capturing while the
        # tape is printing a two-way afternoon extreme. Measured 17-Sep:
        # IC +0.5pts at 11:30, -5pts at the 12:20 high, +4.6pts EOD
        # (Rs 650). 16-Sep 12:20 spot was 60pts inside the range, so
        # this does not fire.
        try:
            _sname = str(position.get("strategy_name") or "")
            _sdte = int(actual_dte if actual_dte is not None else 0)
            _held_stale = 0.0
            try:
                _et_raw = position.get("entry_time")
                if _et_raw:
                    _et_st = datetime.fromisoformat(str(_et_raw))
                    _now_st = now_ist()
                    if _et_st.tzinfo is None and _now_st.tzinfo is not None:
                        _et_st = _et_st.replace(tzinfo=_now_st.tzinfo)
                    elif _et_st.tzinfo is not None and _now_st.tzinfo is None:
                        _now_st = _now_st.replace(tzinfo=_et_st.tzinfo)
                    _held_stale = (_now_st - _et_st).total_seconds() / 60.0
            except Exception:
                _held_stale = 0.0
            _min_hold_st = float(getattr(self.config, "stale_weekly_min_hold_min", 45) or 45)
            _stale_after = dtime(12, 15)
            try:
                _stale_after = datetime.strptime(
                    str(getattr(self.config, "stale_weekly_after_hhmm", "12:15")),
                    "%H:%M",
                ).time()
            except Exception:
                pass
            _ach_st = (entry_credit - liq_premium) if entry_credit > 0 else 0.0
            _need_st = entry_credit * float(
                getattr(self.config, "stale_weekly_min_frac", 0.12) or 0.12)
            _dh_st = float(signals.get("day_high_so_far") or 0.0)
            _dl_st = float(signals.get("day_low_so_far") or 0.0)
            _rng_st = (_dh_st - _dl_st) if (_dh_st > 0 and _dl_st > 0) else 0.0
            _band_st = max(25.0, spot * 0.0010 if spot > 0 else 25.0)
            _at_hi = _dh_st > 0 and spot >= _dh_st - _band_st
            _at_lo = _dl_st > 0 and spot <= _dl_st + _band_st
            if (
                _sname == "IRON_CONDOR"
                and dte_blend(_sdte) < 0.35
                and _held_stale >= _min_hold_st
                and current_time >= _stale_after
                and _ach_st <= 0.5
                and _rng_st >= 100.0
                and (_at_hi or _at_lo)
            ):
                self.market_engine.state["_closing_stale_weekly"] = True
                self.logger.info(
                    f"PATCH_V26 STALE_WEEKLY_SCRATCH: {_sname} held={_held_stale:.0f}m "
                    f"ach={_ach_st:.2f} need={_need_st:.2f} spot={spot:.0f}"
                )
                return "CLOSE_TARGET", EXIT_PRIORITY_TIME_TARGET, {
                    "current_premium": current_premium,
                    "liquidation_premium": liq_premium,
                    "reason_detail": "stale_weekly_credit_scratch",
                }
        except Exception as _stale_exc:
            self.logger.debug(f"stale weekly check skipped: {_stale_exc}")

        # ── PATCH_V25: failed-LOW scalp harvest ──────────────────────────
        # Take 15% of credit, or 2x round-trip once 70 minutes are up.
        # Measured 2026-09-16: +9.8 pts by ~10:50, leftover if held to EOD.
        _fb_raw = {}
        try:
            _fb_raw = json.loads(position.get("raw_params_json") or "{}")
        except Exception:
            _fb_raw = {}
        _is_fb_scalp = bool(_fb_raw.get("failed_break_scalp"))
        if _is_fb_scalp and entry_credit > 0:
            _fb_pct = float(getattr(self.config, "failed_break_target_pct", 0.15) or 0.15)
            _fb_pct = min(max(_fb_pct, 0.10), 0.28)
            _fb_tgt = entry_credit * (1.0 - _fb_pct)
            _held_fb = 0.0
            try:
                _et_fb = parse_ist_timestamp(position.get("entry_time"))
                if _et_fb is not None:
                    _held_fb = (now_ist() - _et_fb).total_seconds() / 60.0
            except Exception:
                _held_fb = 0.0
            _max_hold_fb = float(_fb_raw.get("max_hold_min") or
                                 getattr(self.config, "failed_break_max_hold_min", 70)
                                 or 70)
            _rt_fb = self._round_trip_cost_pts(open_legs, chain)
            _ach_fb = entry_credit - liq_premium
            _harvest = liq_premium <= _fb_tgt
            if (not _harvest) and _held_fb >= _max_hold_fb:
                _harvest = _ach_fb >= max(2.0 * _rt_fb, 0.08 * entry_credit)
            if (not _harvest) and _held_fb >= (_max_hold_fb + 20.0):
                _harvest = liq_premium <= (entry_credit + _rt_fb)
            if _harvest:
                self.market_engine.state["_closing_failed_break_scalp"] = True
                if bool(_fb_raw.get("afternoon_low_fade")):
                    self.market_engine.state["_closing_afternoon_low_fade"] = True
                if bool(_fb_raw.get("afternoon_high_fade")):
                    # Same rule as hard-exit close: OR-high reject ≠ MR fade.
                    if not bool(_fb_raw.get("or_high_reject_fade")):
                        self.market_engine.state["_closing_afternoon_high_fade"] = True
                    else:
                        self.market_engine.state["_closing_or_high_reject"] = True
                self.logger.info(
                    f"PATCH_V25 FAILED_BREAK_SCALP: {position.get('strategy_name')} "
                    f"liq={liq_premium:.2f} tgt={_fb_tgt:.2f} held={_held_fb:.0f}m "
                    f"ach={_ach_fb:.2f}pts"
                )
                return "CLOSE_TARGET", EXIT_PRIORITY_TIME_TARGET, {
                    "current_premium": current_premium,
                    "liquidation_premium": liq_premium,
                    "target_premium": _fb_tgt,
                    "reason_detail": "failed_break_scalp_harvest",
                }

        # ── Priority 4: Profit lock ───────────────────────────────────────
        # Move stop to breakeven when profit reaches threshold
        # v10 [T2]: set when the trail is armed/ratcheted on THIS cycle; the
        # TIGHTEN_STOP it implies is returned at the bottom of the ladder, so
        # that an available target below is still taken in the same cycle.
        _lock_armed_ctx: Optional[dict] = None
        if entry_credit > 0 and gross_credit > 0:
            # v3.1: measured on the liquidation mark — profit you cannot
            # actually take is not profit, and locking against a mid you
            # cannot trade at is how a "free trade" becomes a loser.
            profit_pct = (gross_credit - liq_premium) / gross_credit

            # Profit lock threshold: 40% on expiry day, 22% on a fresh
            # weekly. v44: blended on sqrt-life, so DTE1 arms at ~29%
            # instead of inheriting the DTE4 bar.
            lock_thresh = self.config.profit_lock_pct_for_dte(actual_dte)
            # ── v41: the weekly arming bar steps down with the clock ──────
            # After 13:30 a weekly credit vertical has 1-2 pts of same-day
            # theta left against a 50-70pt afternoon leg it cannot survive
            # before the 15:15 flat. Arm the trail on a smaller achieved
            # profit as the session ages (same philosophy as the Priority-6
            # time-target ladder). The bar only ever steps DOWN, and the
            # ratchet / keep_frac / round-trip floor below are unchanged.
            # Measured 2026-09-18 live: +17.5% at 13:45 never armed the 22%
            # bar, hard-exited -1.6pts at 15:15 after the 14:10 ramp.
            # v44: the afternoon rungs are blended too. The expiry-day
            # anchor is the unstepped 40% (DTE0 afternoons are governed by
            # the Priority-6 gamma ladder, 35%/25%), so on DTE0 the min()
            # is a no-op and on DTE1 the rungs land at ~25% / ~22%.
            try:
                _pl0 = float(self.config.profit_lock_pct_dte0)
                if current_time >= dtime(14, 15):
                    lock_thresh = min(lock_thresh, by_dte(
                        actual_dte, _pl0, float(getattr(
                            self.config,
                            "profit_lock_pct_dte1plus_after_1415", 0.10))))
                elif current_time >= dtime(13, 30):
                    lock_thresh = min(lock_thresh, by_dte(
                        actual_dte, _pl0, float(getattr(
                            self.config,
                            "profit_lock_pct_dte1plus_after_1330", 0.15))))
            except (TypeError, ValueError):
                pass

            # Symmetric pin structures rarely print vertical-class decay
            # intraday (live Sep16/17 IC ~7–11% of credit to the bell,
            # lock never armed, was_exit_late). Arm earlier so the trail
            # and the soft P6 ladder below can harvest a real pin print.
            try:
                _s_sym = str(position.get("strategy_name") or "")
            except Exception:
                _s_sym = ""
            if _s_sym in ("IRON_CONDOR", "IRON_BUTTERFLY"):
                _sym_lock = float(
                    getattr(self.config, "profit_lock_pct_symmetric", 0.10)
                    or 0.10
                )
                lock_thresh = min(lock_thresh, max(0.06, _sym_lock))

            # ── v10 [T1]: the give-back is now DTE-aware and RATCHETS ──────
            # Two defects, both measured on the recorded sessions.
            #
            # (a) NO RATCHET. The lock armed exactly once — the first cycle
            #     on which profit crossed the threshold — and the stop it set
            #     then never moved again, however much further the trade ran.
            #     A trailing stop that does not trail is a breakeven stop with
            #     extra steps: everything earned after the arming cycle was
            #     unprotected and was routinely handed back on the afternoon
            #     retracement. The lock now re-evaluates every cycle and RAISES
            #     (never lowers) the stop as achieved profit grows. The peak is
            #     recovered from the stored stop itself — stop == credit -
            #     keep_frac x achieved — so no schema change is needed and the
            #     arithmetic is exact as long as keep_frac is fixed per DTE.
            #
            # (b) FLAT 0.50 GIVE-BACK ON EXPIRY DAY. Half of achieved profit is
            #     a sane trail for a weekly whose premium moves slowly. On 0DTE
            #     the last two hours are pure gamma: the 2026-09-08 bear call
            #     printed +8.37 pts (44% of credit) at 13:52 and was worth
            #     +0.42 pts by 14:29 — a 95% give-back inside 37 minutes, with
            #     no adverse spot move at all (spot moved 29 points). Expiry-day
            #     winners therefore keep 0.65 of what they achieved; weeklies
            #     keep the existing 0.50, which the 2026-09-10 measurement
            #     below already justified.
            #     v41: weeklies now keep 0.35 (see Config) - the ratchet is
            #     live for the first time and 0.50 sat inside premium noise.
            #
            # The v3.1 floor is retained unchanged: a locked trade can never be
            # stopped for worse than covering its own round trip.
            #     v44: blended on sqrt-life (0.65 -> ~0.47 on DTE1 -> 0.35).
            _keep_frac = self.config.profit_lock_keep_frac_for_dte(actual_dte)
            _keep_frac = min(max(_keep_frac, 0.05), 0.90)
            _rt_cost = self._round_trip_cost_pts(open_legs, chain)
            _stop_floor = max(entry_credit - _rt_cost, 0.05)
            _max_gb = None
            try:
                _max_gb = self.config.profit_lock_max_giveback_pts_for_dte(
                    actual_dte
                )
            except AttributeError:
                _max_gb = None

            def _trail_stop(_liq: float, _achieved: float) -> float:
                # Fractional keep, then optional near-expiry point cap so a
                # deep peak cannot unlock more give-back than max_gb pts.
                _gb = (1.0 - _keep_frac) * _achieved
                if _max_gb is not None:
                    _gb = min(_gb, float(_max_gb))
                return min(_liq + _gb, _stop_floor)

            def _persist_lock(_lvl: float) -> None:
                self.db.update(
                    "positions",
                    {
                        "stop_premium":           _lvl,
                        "profit_lock_activated":  1,
                        "profit_lock_stop_level": _lvl,
                        "updated_at":             now_ist().isoformat(),
                    },
                    {"position_id": position["position_id"]},
                )

            if profit_pct >= lock_thresh and not profit_lock_activated:
                # v3.1: the old lock gave back HALF of everything achieved and
                # then floored the stop at 0.80 x entry_credit — i.e. it was
                # willing to hand back 20% of the credit from a position that
                # was already comfortably in profit, and max() made that floor
                # the binding constraint. Together with the inverted target
                # ladder (F1) this is exactly why winners round-tripped to
                # scratch. The give-back is cut to a quarter and the lock is
                # floored so a locked trade cannot finish worse than covering
                # its own round trip.
                # v1: a quarter give-back chokes weekly winners on normal
                # afternoon retracements - the stop sits inside routine
                # premium noise and converts it into stop-outs (measured
                # 2026-09-10: locked win stopped at +873, held-to-close
                # worth +1,500+). Widen to one HALF of achieved profit -
                # the professional trail for intraday premium - while the
                # v3.1 entry-minus-round-trip floor below still guarantees
                # a locked trade cannot finish red. The time-target ladder
                # (P6) and the 15:20 hard exit bound the ride.
                _achieved = entry_credit - liq_premium
                new_stop = _trail_stop(liq_premium, _achieved)
                _persist_lock(new_stop)
                self.logger.info(
                    f"PRIORITY 4 PROFIT LOCK: {position['strategy_name']} "
                    f"profit={profit_pct*100:.0f}% >= {lock_thresh*100:.0f}% — "
                    f"stop moved to {new_stop:.2f}pts "
                    f"(keep {_keep_frac*100:.0f}% of achieved)"
                )
                # ── v10 [T2]: arming the trail must not SKIP the ladder ─────
                # This branch used to `return "TIGHTEN_STOP"` immediately, which
                # abandoned the rest of the exit ladder for that cycle. Priority
                # 6's time target is evaluated on the SAME liquidation mark, so
                # on the very cycle a trade became lock-worthy it was also very
                # often already inside its take-profit target — and the engine
                # tightened a stop instead of taking the money that was on the
                # screen. One monitoring cycle later the mark had moved and the
                # target was gone. Measured 2026-09-08: the spread reached
                # +8.37 pts (44% of credit) at 13:52, armed the lock, and the
                # 13:30 ladder rung (take 35% of credit) never got to fire.
                # Arming is now recorded and returned only if no lower rung
                # fires first — a stop tighten is a no-op, a target is cash.
                _lock_armed_ctx = {
                    "profit_pct": profit_pct,
                    "new_stop": new_stop,
                }

            elif profit_lock_activated and profit_lock_stop_level:
                # ── v10 [T1]: ratchet the trail as profit grows ────────────
                try:
                    _stop_now = float(profit_lock_stop_level)
                except (TypeError, ValueError):
                    _stop_now = 0.0
                _achieved_now = entry_credit - liq_premium
                if _achieved_now > 0:
                    # Recompute the stop from the live mark. Do NOT invert
                    # stop→locked via keep_frac alone: when a near-expiry
                    # point cap is binding, that inversion overstates the
                    # locked peak and can skip a real ratchet.
                    _cand = _trail_stop(liq_premium, _achieved_now)
                    # monotone: a trail only ever moves in our favour.
                    # v41: for a SOLD structure "in our favour" is a LOWER
                    # stop premium (stop = credit - keep_frac x achieved
                    # falls as achieved grows). The test was written
                    # `_cand > _stop_now`, which is the direction for a
                    # bought option, so this branch never fired: the trail
                    # armed once and never tightened, and everything earned
                    # after the arming cycle was unprotected - exactly the
                    # defect (a) above says it fixes. Measured 2026-09-18
                    # replay: armed at 24.35 (15%), achieved grew to 6.2pts
                    # (23%), stop stayed 24.35, exit +1.9pts instead of the
                    # +2.9pts the ratchet was supposed to protect.
                    if _cand < _stop_now - 1e-9:
                        _persist_lock(_cand)
                        self.logger.info(
                            f"PRIORITY 4 PROFIT LOCK RATCHET: "
                            f"{position['strategy_name']} achieved "
                            f"{_achieved_now:.2f}pts — stop {_stop_now:.2f} "
                            f"-> {_cand:.2f}pts"
                        )

            # If profit lock is active, check if we've given back too much
            if profit_lock_activated and profit_lock_stop_level:
                if liq_premium >= float(profit_lock_stop_level):
                    return "CLOSE_TARGET", EXIT_PRIORITY_PROFIT_LOCK, {
                        "reason_detail": "profit_lock_stop_hit",
                        "current_premium": current_premium,
                        "profit_lock_stop": profit_lock_stop_level,
                    }

        # ── Priority 5: Cheap buyback ─────────────────────────────────────
        # Buy back any short leg ≤ 2pts after 13:00
        cheap_thresh = self.config.cheap_buyback_pts  # default 2.0
        cheap_after  = self.config.cheap_buyback_after_time  # default 13:00

        # ── v3.2: cheap buyback must not liquidate the TESTED side ────
        # v3.1 closed the ENTIRE position the moment any one short leg
        # printed below the threshold. On a condor that leg is cheap for
        # exactly one reason - the other side is being tested - so the
        # rule fired precisely when the remaining short was at its most
        # expensive, and crystallised the worst available price on the
        # side that mattered. It converted a manageable one-sided test
        # into a realised loss, repeatedly, and logged it as a target.
        #
        # A full close is now taken only when it is genuinely protective:
        # a single-short structure (vertical), or a multi-leg structure
        # where EVERY short is cheap, or where the whole position can be
        # liquidated at a small fraction of the credit taken in - i.e.
        # the trade has already made essentially all of its money.
        if current_time >= cheap_after:
            short_legs_cb = [l for l in open_legs if l["action"] == "SELL"]
            cheap_marks = []
            for leg in short_legs_cb:
                strike   = float(leg.get("strike", 0))
                opt_type = str(leg.get("option_type", ""))
                opt      = chain.get(strike, {}).get(opt_type, {}) if chain else {}
                bid      = float(opt.get("bid", 0) or 0)
                ask      = float(opt.get("ask", 0) or 0)
                mark     = (bid + ask) / 2.0 if (bid > 0 and ask > 0) else bid
                cheap_marks.append((strike, opt_type, mark))

            _priced = [m for m in cheap_marks if m[2] > 0]
            _all_cheap = bool(_priced) and all(
                m[2] <= cheap_thresh for m in _priced
            ) and len(_priced) == len(short_legs_cb)
            _single_short = len(short_legs_cb) <= 1 and bool(_priced) and (
                _priced[0][2] <= cheap_thresh
            )
            _near_max_profit = (
                gross_credit > 0 and 0 <= liq_premium <= gross_credit * 0.20
            )

            if _all_cheap or _single_short or _near_max_profit:
                # Net credit must still be winning on the liquidation mark.
                # 10-22 BCS printed CLOSE_TARGET at liq 41 > entry 36.8
                # (−₹384) when a single short looked "cheap".
                if float(entry_credit or 0.0) > 0 and float(liq_premium) >= float(
                    entry_credit
                ):
                    pass
                else:
                    _detail = ",".join(
                        f"{t}{s:.0f}={m:.2f}" for s, t, m in cheap_marks
                    )
                    self.logger.info(
                        f"PRIORITY 5 CHEAP BUYBACK: shorts [{_detail}] "
                        f"liq={liq_premium:.2f} credit={gross_credit:.2f}"
                    )
                    return "CLOSE_TARGET", EXIT_PRIORITY_CHEAP_BUYBACK, {
                        "reason_detail": f"cheap_buyback[{_detail}]",
                        "liquidation_premium": liq_premium,
                    }

        # ── Priority 6: Time-based target ─────────────────────────────────
        if entry_credit > 0:
            # Two anchor ladders. Expiry day: gamma decay is the whole
            # session, so the bar falls fast. Fresh weekly (PATCH_V12:
            # 48/40/32 -> 40/32/24): a DTE2-4 structure decays ~5-15% of
            # credit intraday; the old ladder never fired (measured
            # 09/10-Sep: both winners held to the bell, +Rs 1,121 and
            # +Rs 92). The ladder still demands real decay - it just no
            # longer demands the impossible.
            # v44: one ladder for every DTE, each rung's percentage
            # blended on sqrt-life between the two anchors. On DTE0 and
            # DTE>=2 this reproduces the anchor ladders exactly; on DTE1
            # the rungs land between them (44/41/36/33/29/24%) instead of
            # inheriting the DTE4 ladder. A rung is live once the weekly
            # anchor has one (12:00), except on expiry day itself.
            #
            # v65f: DTE1 (Mon / holiday-shifted Fri) was still blending
            # toward the expiry ladder, so the 12:00 bar sat near ~40%
            # while lock arms at 22%. Measured Sep11: peak liq ~13.57
            # (~25% of credit) never reached the ~41% time target; the
            # only exit was a wide lock give-back for scraps, and the
            # open slot blocked a same-direction re-entry. DTE1 now uses
            # a lock-anchored ladder that can harvest a lock-class peak
            # after noon without demanding expiry-day gamma.
            _ladder_expiry = [
                (dtime(11, 30), 0.50),
                (dtime(12, 30), 0.42),
                (dtime(13, 30), 0.35),
                (dtime(14, 15), 0.25),
            ]
            _ladder_weekly = [
                (dtime(12, 0),  0.40),
                (dtime(13, 0),  0.32),
                (dtime(14, 0),  0.24),
            ]
            try:
                _dte_i = int(actual_dte) if actual_dte is not None else 2
            except (TypeError, ValueError):
                _dte_i = 2
            _lock_arm = float(
                self.config.profit_lock_pct_for_dte(actual_dte)
            )
            _ladder_dte1 = [
                # After noon, harvest near the lock-arm print. Demanding
                # lock_arm+3pp left Sep11 sitting through a ~18-20%
                # fill-model peak until the 13:00 rung; the open slot
                # then missed the live-class same-direction re-entry.
                (dtime(12, 0),  min(0.40, max(0.15, _lock_arm - 0.04))),
                (dtime(13, 0),  min(0.32, max(0.12, _lock_arm - 0.06))),
                (dtime(14, 0),  min(0.24, max(0.10, _lock_arm - 0.08))),
            ]
            # Pin/condor: modest premium decay is the whole edge. Vertical
            # ladders (40/32/24) never fire on a settled IC (Sep16/17 held
            # ~10% winners to HARD_EXIT). Soft rungs bank a pin print.
            _ladder_symmetric = [
                (dtime(12, 0),  0.12),
                (dtime(13, 0),  0.10),
                (dtime(14, 0),  0.08),
            ]

            def _step(_ladder, _t):
                _v = None
                for _tt, _p in _ladder:
                    if _t >= _tt:
                        _v = _p
                return _v

            try:
                _s_for_ladder = str(position.get("strategy_name") or "")
            except Exception:
                _s_for_ladder = ""
            # A high-confidence directional credit entry has a stronger
            # continuation case than a range harvest. Ask it to reach a
            # larger profit before the close-time ladder loosens; keep the
            # original, faster ladder for range trades and debits.
            _entry_regime = str(position.get("final_regime_at_entry") or "")
            _entry_conf = str(position.get("confidence_at_entry") or "").upper()
            _measured_trend_credit = (
                _entry_conf == "HIGH"
                and (
                    (_s_for_ladder == "BULL_PUT_SPREAD"
                     and _entry_regime == "PREMIUM_SELL_BULL")
                    or (_s_for_ladder == "BEAR_CALL_SPREAD"
                        and _entry_regime == "PREMIUM_SELL_BEAR")
                )
            )
            if _measured_trend_credit:
                _ladder_weekly = [
                    (dtime(12, 0),  0.50),
                    (dtime(13, 0),  0.40),
                    (dtime(14, 0),  0.30),
                ]
            if _s_for_ladder in ("IRON_CONDOR", "IRON_BUTTERFLY"):
                time_targets = list(_ladder_symmetric)
            elif _dte_i == 1:
                time_targets = list(_ladder_dte1)
            else:
                _w_dte = dte_blend(actual_dte)
                time_targets = []
                for _tt in sorted({t for t, _ in _ladder_expiry} |
                                  {t for t, _ in _ladder_weekly}):
                    _pe = _step(_ladder_expiry, _tt)
                    _pw = _step(_ladder_weekly, _tt)
                    if _w_dte >= 1.0 - 1e-9:
                        _p = _pe
                    elif _pw is None:
                        _p = None
                    else:
                        _p = by_dte(
                            actual_dte,
                            _pe if _pe is not None else _pw,
                            _pw,
                        )
                    if _p is not None:
                        time_targets.append((_tt, float(_p)))

            # ── v3.1 [F1]: the ladder was inverted by a min() ──────────
            # These are PREMIUM LEVELS the position must fall BELOW to take
            # profit, so a LOWER number is a HARDER target. Taking
            # min(target_premium, time_target) therefore always selected the
            # harder of the two — and since the stored entry target
            # (credit x (1 - target_pct)) is almost always the lower one, it
            # always won and the entire "accept less profit as the clock runs
            # down" ladder was dead code. Winners were never harvested late:
            # they were carried into the 15:00 hard exit or handed back to a
            # stop. max() restores the intended behaviour — the target LOOSENS
            # with time. This is the highest-impact single change to realised
            # P&L in this patch.
            #
            # [F2] The comparison is made on the LIQUIDATION mark, because a
            # target you can only reach at the mid is not a target.
            _best_target = None
            for time_threshold, target_pct in time_targets:
                if current_time >= time_threshold:
                    time_target = entry_credit * (1.0 - target_pct)
                    _best_target = (
                        time_target if _best_target is None
                        else max(_best_target, time_target)
                    )

            if _best_target is not None:
                effective_target = (
                    max(target_premium, _best_target)
                    if target_premium > 0
                    else _best_target
                )
                if (
                    liq_premium <= effective_target
                    and (
                        float(entry_credit or 0.0) <= 0
                        or float(liq_premium) < float(entry_credit)
                    )
                ):
                    self.logger.info(
                        f"PRIORITY 6 TIME TARGET: {position['strategy_name']} "
                        f"liq={liq_premium:.2f} <= target={effective_target:.2f}"
                    )
                    return "CLOSE_TARGET", EXIT_PRIORITY_TIME_TARGET, {
                        "current_premium": current_premium,
                        "liquidation_premium": liq_premium,
                        "time_target": effective_target,
                        "reason_detail": "time_decayed_target_reached",
                    }

            # Also check stored target_premium (set at entry)
            if (
                target_premium > 0
                and liq_premium <= target_premium
                and (
                    float(entry_credit or 0.0) <= 0
                    or float(liq_premium) < float(entry_credit)
                )
            ):
                return "CLOSE_TARGET", EXIT_PRIORITY_TIME_TARGET, {
                    "current_premium": current_premium,
                    "liquidation_premium": liq_premium,
                    "target_premium": target_premium,
                    "reason_detail": "entry_target_reached",
                }

            # ── v3.1 [F4]: 0DTE gamma-time de-risk ladder ─────────────────
            # After roughly 13:30 on NIFTY expiry day the remaining theta on a
            # short structure is small while gamma is vertical: the position
            # is risking the full width of the wing to earn a handful of
            # residual points. There was no management of that at all — the
            # engine simply held to the 15:00 bell. Professionals flatten into
            # that window. From 13:30 any meaningful profit is taken; from
            # 14:15 anything better than covering the round trip is taken.
            # Losing positions remain governed by the stop logic above.
            #
            # ── v10 [T3]: the 13:30 rung was looser than the ladder it ─────
            #      lives inside, and it fired first.
            # `entry_credit * 0.88` means "close once 12% of the credit has
            # been captured". But the time-target ladder immediately above —
            # the engine's own, deliberate schedule — asks for 35% of the
            # credit from 13:30 onwards (target = credit x 0.65). So the
            # de-risk rung, sitting a few lines below it, was pre-empting the
            # ladder with a bar almost three times weaker, and it did exactly
            # that on every expiry-day winner.
            #
            # Measured 2026-09-08 (bear call 23700/23800, credit 19.07, spot
            # pinned 40-70 points BELOW the short strike all afternoon): the
            # rung closed the position at 13:32 for +4.45 pts (23% of credit).
            # The same structure printed +8.37 pts (44% of credit) at 13:52 —
            # inside the ladder's own 35% target — and the engine was no longer
            # in the trade to see it. Spot never threatened the short strike;
            # the give-up was pure exit-rule miscalibration, worth about
            # Rs 1,000 on a single four-lot position.
            #
            # The rung is therefore re-anchored on the ladder's own 13:30
            # number: it must never accept a smaller profit than the schedule
            # it is part of. It stays as an explicit gamma-window flatten (and
            # still costs the round trip off the top), but it can no longer
            # undercut the target the engine already set for itself.
            if actual_dte == 0 and entry_credit > 0:
                _rt = self._round_trip_cost_pts(open_legs, chain)
                if current_time >= dtime(14, 15):
                    if liq_premium <= entry_credit - _rt:
                        return "CLOSE_TARGET", EXIT_PRIORITY_TIME_TARGET, {
                            "current_premium": current_premium,
                            "liquidation_premium": liq_premium,
                            "reason_detail": "gamma_window_scratch_or_better_1415",
                        }
                elif current_time >= dtime(13, 30):
                    _derisk_keep = float(getattr(
                        self.config, "gamma_derisk_credit_kept_frac", 0.65
                    ))
                    # never ask for less than the 13:30 ladder rung above
                    _derisk_keep = max(_derisk_keep, 0.65)
                    if liq_premium <= entry_credit * _derisk_keep - _rt:
                        return "CLOSE_TARGET", EXIT_PRIORITY_TIME_TARGET, {
                            "current_premium": current_premium,
                            "liquidation_premium": liq_premium,
                            "reason_detail": "gamma_window_derisk_1330",
                        }

        # ── Priority 7: Hard exit ─────────────────────────────────────────
        try:
            hard_exit = datetime.strptime(
                position.get("hard_exit_time", "15:00"), "%H:%M"
            ).time()
        except Exception:
            hard_exit = self.config.hard_exit_time

        if current_time >= hard_exit:
            self.logger.info(
                f"PRIORITY 7 HARD EXIT: {position['strategy_name']} "
                f"time={current_time} >= hard_exit={hard_exit}"
            )
            return "HARD_EXIT_15:00", EXIT_PRIORITY_HARD_EXIT, {
                # PATCH_V14: the action string stays the literal the close
                # bookkeeping classifies on; the reason detail now says WHICH
                # hard exit fired. A weekly squared at 15:15 used to be
                # reported, persisted and attributed as "HARD_EXIT_15:00",
                # which is the kind of label that gets an operator to believe
                # a config value is being honoured when it is not.
                "reason_detail": f"hard_exit_{hard_exit:%H:%M}",
                "hard_exit_time": str(hard_exit),
                "current_time": str(current_time),
            }

        # ── v10 [T2]: deferred stop tighten ───────────────────────────────
        # The trail was armed or ratcheted on this cycle (Priority 4) but no
        # rung below it found a target or a stop. Report the tighten now,
        # exactly as before — the only change is that it no longer pre-empts
        # the rungs underneath it. A forced flatten at the bell still wins,
        # because closing the position supersedes protecting it.
        if _lock_armed_ctx is not None:
            return "TIGHTEN_STOP", EXIT_PRIORITY_PROFIT_LOCK, _lock_armed_ctx

        return "HOLD", 0, {"current_premium": current_premium}

    def _vol_explosion_hurts_position(self, position: dict, signals: dict) -> bool:
        """True when an ATM-straddle explosion is against this book.

        Symmetric shorts are always hurt. Directional credit is hurt only
        when spot has moved into the short (BPS in a dump, BCS in a rally).
        Long premium benefits from the vol event. Live 2026-09-24 flattened
        a winning BCS (entry 23198 → 23120 dump) at +₹744 and then wiped
        the debit path — the explosion was put-vol, not call-vol.
        """
        name = str(position.get("strategy_name") or "").upper()
        if name in ("LONG_CALL", "LONG_PUT"):
            return False
        if name in ("IRON_CONDOR", "IRON_BUTTERFLY"):
            return True
        try:
            spot = float(signals.get("spot") or 0.0)
            entry = float(position.get("entry_spot") or 0.0)
        except (TypeError, ValueError):
            return True
        if spot <= 0.0 or entry <= 0.0:
            return True
        buf = 5.0
        if name == "BULL_PUT_SPREAD":
            return spot < entry - buf
        if name == "BEAR_CALL_SPREAD":
            return spot > entry + buf
        return True

    def monitor_all_positions(self, signals: dict) -> None:
        """
        Monitor all open positions and execute exits as needed.

        IMPORTANT: ABORT signal only blocks new entries.
        It does NOT close existing positions.
        Existing positions are always managed by their own exit rules.
        """
        # ABORT only blocks new entries — positions continue to be managed
        if signals.get("block_new_entries"):
            self.logger.info(
                "ABORT active — blocking new entries only. "
                "Existing positions managed by own exit rules."
            )


        _open = self._get_open_positions()
        if _open:
            _cur_straddle = float(signals.get("atm_straddle_price") or 0)
            _open_straddle = float(self.market_engine.state.get("_straddle_open_for_regime") or 0)
            if (_cur_straddle > 0 and _open_straddle > 0 and
                    _cur_straddle > _open_straddle * 1.18):
                _hurt = [
                    p for p in _open
                    if self._vol_explosion_hurts_position(p, signals)
                ]
                if _hurt:
                    self.logger.warning(
                        f"STRADDLE EXPLOSION EXIT: straddle {_cur_straddle:.0f} > "
                        f"1.18x opening {_open_straddle:.0f} — closing "
                        f"{len(_hurt)} hurt position(s), keeping "
                        f"{len(_open) - len(_hurt)} with-move credit(s)"
                    )
                    for _pos in _hurt:
                        try:
                            self.execute_close(_pos, "STRADDLE_EXPLOSION_EXIT")
                        except Exception as _exc:
                            self.logger.critical(
                                f"explosion close failed for "
                                f"{_pos.get('position_id')}: {_exc}"
                            )
                    return
        for position in self._get_open_positions():
            action, priority, context = self.monitor_position(position, signals)

            if action == "HOLD":
                continue

            if action == "TIGHTEN_STOP":
                self.logger.info(
                    f"Stop tightened for {position['strategy_name']} "
                    f"({position['position_id'][:16]})"
                )
                continue

            # Credit CLOSE_TARGET must be a real harvest. 10-22 BCS exited
            # CLOSE_TARGET with liq 41 ≥ entry 36.8 (−₹384) via a path that
            # never checked net P&L.
            if action == "CLOSE_TARGET":
                _sn_t = str(position.get("strategy_name") or "")
                _is_credit_t = (
                    "BEAR_CALL" in _sn_t
                    or "BULL_PUT" in _sn_t
                    or "CONDOR" in _sn_t
                    or "IRON" in _sn_t
                    or "BUTTERFLY" in _sn_t
                )
                try:
                    _ec_t = float(position.get("entry_credit") or 0.0)
                except (TypeError, ValueError):
                    _ec_t = 0.0
                try:
                    _liq_t = float(
                        (context or {}).get("liquidation_premium")
                        or (context or {}).get("current_premium")
                        or 0.0
                    )
                except (TypeError, ValueError):
                    _liq_t = 0.0
                if _is_credit_t and _ec_t > 0 and _liq_t >= _ec_t:
                    self.logger.info(
                        f"Skip underwater CLOSE_TARGET for {_sn_t}: "
                        f"liq={_liq_t:.2f} >= entry={_ec_t:.2f}"
                    )
                    continue
                # Thin TARGET harvest that cannot clear round-trip costs
                # prints CLOSE_TARGET reds (Nov13/Sep23 IC class). Hold.
                if _is_credit_t and _ec_t > 0 and _liq_t > 0:
                    _harv_pts = _ec_t - _liq_t
                    if _harv_pts < max(2.0, 0.06 * _ec_t):
                        self.logger.info(
                            f"Skip thin CLOSE_TARGET for {_sn_t}: "
                            f"harvest={_harv_pts:.2f}pts "
                            f"(<{max(2.0, 0.06 * _ec_t):.2f} min)"
                        )
                        continue

            if action in (
                "CLOSE_STOP", "CLOSE_TARGET",
                "HARD_EXIT_15:00", "EOD_CLOSE",
                "SHUTDOWN_CLOSE", "STALE_PRIOR_DAY_CLOSE",
            ):
                exit_reason = EXIT_REASON_MAP.get(priority, action)
                if action == "HARD_EXIT_15:00":
                    exit_reason = "HARD_EXIT_15:00"
                elif action in ("EOD_CLOSE", "SHUTDOWN_CLOSE", "STALE_PRIOR_DAY_CLOSE"):
                    exit_reason = action

                self.execute_close(position, exit_reason, priority, context)

    # ─────────────────────────────────────────────────────────────────────
    # EXIT EXECUTION
    # ─────────────────────────────────────────────────────────────────────

    def _finalize_empty_open_position(self, position: dict) -> Tuple[str, int, dict]:
        """Heal OPEN rows whose legs are already CLOSED / missing (P62).

        Never fabricates broker fills — only books what position_legs already
        records. Returns HOLD-shaped tuple so monitor_all does not re-exit.
        """
        pid = position["position_id"]
        legs = self._get_position_legs(pid) or []
        still_open = [l for l in legs if str(l.get("leg_status") or "").upper() == "OPEN"]
        if still_open:
            return "HOLD", 0, {"reason_detail": "legs_reappeared"}

        lots = int(position.get("final_lots", 1) or 1)
        C02 = float(self.config.lot_size or 1)
        entry_credit = float(position.get("entry_credit") or 0)
        realised_credit, _ = realised_entry_credit(position, legs)
        exit_premium, _ = realised_exit_debit(position, legs)
        gross_pnl_pts = realised_credit - exit_premium
        gross_pnl_rs = gross_pnl_pts * C02 * lots
        entry_costs_rs = float(position.get("entry_costs_rupees") or 0)
        exit_costs_rs = float(position.get("exit_costs_rupees") or 0)
        net_pnl_rs = gross_pnl_rs - entry_costs_rs - exit_costs_rs
        now = now_ist()
        reason = "LEGS_ALREADY_FLAT"
        try:
            self.db.update(
                "positions",
                {
                    "status": "CLOSED",
                    "exit_time": now.isoformat(),
                    "exit_reason": reason,
                    "exit_premium": exit_premium,
                    "gross_pnl_rupees": gross_pnl_rs,
                    "net_pnl_rupees": net_pnl_rs,
                    "entry_credit_realised": realised_credit,
                    "updated_at": now.isoformat(),
                },
                {"position_id": pid},
            )
        except Exception as e:
            self.logger.critical(f"empty-OPEN finalize failed for {pid}: {e}")
            try:
                self.db.update(
                    "positions",
                    {
                        "status": "CLOSED",
                        "exit_time": now.isoformat(),
                        "exit_reason": reason,
                        "updated_at": now.isoformat(),
                    },
                    {"position_id": pid},
                )
            except Exception as e2:
                self.logger.critical(f"empty-OPEN force CLOSED failed: {e2}")
                return "HOLD", 0, {"reason_detail": "finalize_failed"}

        self._alert(
            "CRITICAL",
            f"OPEN {pid[:16]} had 0 live legs — local CLOSED as {reason} "
            f"net≈₹{net_pnl_rs:,.0f} (verify broker flat)",
        )
        try:
            self._update_state_after_close(reason, net_pnl_rs, 0)
        except Exception as se:
            self.logger.warning(f"state after empty-OPEN finalize: {se}")
        return "HOLD", 0, {"reason_detail": reason, "net_pnl_rs": net_pnl_rs}

    def execute_close(
        self,
        position:    dict,
        reason:      str,
        priority:    int = 0,
        context:     Optional[dict] = None,
    ) -> None:
        """
        Execute the close of all open legs in a position.

        Flow:
        1. Execute SELL legs first (buy back shorts), then BUY legs (sell longs)
        2. Compute exit costs
        3. Compute gross and net P&L
        4. Persist to positions, trade_exits tables
        5. Update session state (daily P&L, capital, consecutive stops)
        6. Log exit quality for calibration feedback
        """
        legs      = self._get_position_legs(position["position_id"])
        open_legs = sorted(
            [l for l in legs if l.get("leg_status") == "OPEN"],
            # Close SELL legs first (buy back shorts to reduce risk)
            key=lambda l: 0 if l["action"] == "SELL" else 1,
        )
        if not open_legs:
            # All legs already flat — settle the OPEN row instead of no-op
            self._finalize_empty_open_position(position)
            return

        lots  = int(position.get("final_lots", 1) or 1)
        chain = self._chain_for_position(position)
        urgent = int(priority or 0) in (1, 2, 3, 7)

        exit_legs_info: List[dict] = []
        exit_premium = 0.0

        try:
            for leg in open_legs:
                leg_x = dict(leg)
                if urgent:
                    leg_x["_urgent_exit"] = True
                fill = self.executor.execute_leg_exit(leg_x, chain, lots)
                exit_price = float(fill["fill_price"])

                # Get quoted mid at exit for slippage analysis
                strike   = float(leg.get("strike", 0))
                opt_type = str(leg.get("option_type", ""))
                opt      = chain.get(strike, {}).get(opt_type, {}) if chain else {}
                bid      = float(opt.get("bid", 0) or 0)
                ask      = float(opt.get("ask", 0) or 0)
                quoted_mid_exit = (bid + ask) / 2.0 if (bid > 0 and ask > 0) else exit_price

                self.db.update(
                    "position_legs",
                    {
                        "exit_price":           exit_price,
                        "leg_status":           "CLOSED",
                        "broker_order_id_exit": fill["order_id"],
                        "quoted_mid_at_exit":   quoted_mid_exit,
                        "exit_delta":           float(opt.get("delta", 0) or 0),
                    },
                    {"leg_id": leg["leg_id"]},
                )

                # v7: the fill alone is not an audit. quoted_mid_exit is
                # already computed above and written to position_legs, but it
                # never made it into this dict, so the exit_slippage sum below
                # filtered every leg out and trade_exits booked 0.0 slippage
                # for every close the system ever made - the one number that
                # says whether the exits are being taken at fair value was
                # permanently zero.
                exit_legs_info.append({
                    **leg,
                    "exit_price":         exit_price,
                    "quoted_mid_at_exit": quoted_mid_exit,
                    "exit_delta":         float(opt.get("delta", 0) or 0),
                    "fill":               fill,
                })

                # Accumulate exit premium
                # For SELL legs: we pay to close (cost)
                # For BUY legs: we receive to close (income)
                if leg["action"] == "SELL":
                    exit_premium += exit_price
                else:
                    exit_premium -= exit_price

        except Exception as e:
            self.logger.critical(
                f"EXIT EXECUTION FAILED for {position['position_id']}: {e}. "
                f"MANUAL INTERVENTION MAY BE REQUIRED."
            )
            return

        # ── Compute P&L ───────────────────────────────────────────────────
        C02          = self.config.lot_size
        entry_credit = float(position.get("entry_credit") or 0)

        # v7: settle on the FILLS, not on the plan.
        #
        # positions.entry_credit is the strategy engine's planned NET credit:
        # gross credit minus an ESTIMATED slippage and the entry charges
        # converted to points (StrategyEngine: net_credit = gross_credit -
        # total_slippage - entry_costs_pts). Using it here did two wrong
        # things at once - it booked a modelled slippage as though it had
        # happened, and it removed the entry charges in points before the
        # lines below removed them again in rupees, because total_costs_rs
        # includes entry_costs_rupees.
        #
        # Measured on the 2026-09-11 paper book: BULL_PUT_SPREAD 2 lots,
        # planned credit 18.58 pts, fills 47.65 / 28.60 = 19.05 pts, exit
        # 15.50 pts, entry charges Rs 57.67, exit charges Rs 56.05.
        #   booked : (18.58 - 15.50) x 130 - 113.72 = Rs 286.68
        #   correct: (19.05 - 15.50) x 130 - 113.72 = Rs 347.78
        # Rs 61.10 of a real profit never existed - Rs 57.67 charged twice
        # and Rs 3.38 of estimated slippage charged as real. The day was
        # reported Rs 125 (10%) worse than the fills say, and since the
        # replay harness settles on filled prices, the live book and the
        # backtest could never be reconciled on the same trade.
        #
        # The exit ladder is untouched: stop_premium, target_premium and the
        # profit lock keep comparing against the stored entry_credit exactly
        # as before, so no exit decision changes. Only the money that is
        # booked, reported and fed to calibration becomes the money that was
        # actually made.
        realised_credit, credit_basis = realised_entry_credit(position, legs)
        if abs(realised_credit - entry_credit) > 1e-9:
            self.logger.info(
                f"entry credit settled on {credit_basis}: "
                f"planned {entry_credit:+.3f} pts vs realised "
                f"{realised_credit:+.3f} pts "
                f"({(realised_credit - entry_credit) * C02 * lots:+,.2f} Rs "
                f"on {lots} lot(s))"
            )

        # Gross P&L = realised entry credit - what it cost to close
        gross_pnl_pts = realised_credit - exit_premium
        gross_pnl_rs  = gross_pnl_pts * C02 * lots

        # Costs
        exit_costs_dict    = self._compute_transaction_costs(exit_legs_info, lots, "EXIT")
        exit_costs_rs      = exit_costs_dict["total_rupees"]
        entry_costs_rs     = float(position.get("entry_costs_rupees") or 0)
        total_costs_rs     = entry_costs_rs + exit_costs_rs

        # Net P&L
        net_pnl_rs         = gross_pnl_rs - total_costs_rs
        net_pnl_pts        = net_pnl_rs / (C02 * lots) if (C02 * lots) > 0 else 0.0
        current_capital    = float(self.market_engine.state.get("current_capital",
                                                                  self.config.starting_capital) or 0)
        net_pnl_pct        = (net_pnl_rs / current_capital * 100.0) if current_capital else 0.0
        result             = "WIN" if net_pnl_rs > 0 else ("LOSS" if net_pnl_rs < 0 else "BREAKEVEN")
        credit_or_debit    = entry_credit or 1.0
        profit_pct_credit  = (net_pnl_pts / credit_or_debit * 100.0) if credit_or_debit else 0.0

        # Hold time
        now        = now_ist()
        entry_time = datetime.fromisoformat(position["entry_time"]) if position.get("entry_time") else now
        hold_minutes = (now - entry_time).total_seconds() / 60.0

        # ── Update position ───────────────────────────────────────────────
        _close_update = {
            "status":            "CLOSED",
            "exit_time":         now.isoformat(),
            "exit_reason":       reason,
            "exit_priority":     priority,
            "exit_premium":      exit_premium,
            "gross_pnl_rupees":  gross_pnl_rs,
            "exit_costs_rupees": exit_costs_rs,
            "net_pnl_rupees":    net_pnl_rs,
            # v7: kept next to the planned figure in entry_credit so the two
            # can be compared on any closed trade, forever.
            "entry_credit_realised": realised_credit,
            "updated_at":        now.isoformat(),
        }
        try:
            self.db.update(
                "positions", _close_update,
                {"position_id": position["position_id"]},
            )
        except Exception as _cue:
            # An audit column that could not be added must never cost the
            # close itself: retry without it and say so.
            self.logger.warning(
                f"positions close update failed ({_cue}); retrying without "
                f"entry_credit_realised"
            )
            _close_update.pop("entry_credit_realised", None)
            self.db.update(
                "positions", _close_update,
                {"position_id": position["position_id"]},
            )

        # ── Persist trade exit ────────────────────────────────────────────
        priority_name = EXIT_PRIORITY_NAMES.get(priority, reason)
        try:
            self.db.insert("trade_exits", {
                "trade_id":             position["position_id"],
                "position_id":          position["position_id"],
                "strategy_name":        position["strategy_name"],
                "exit_time":            now.isoformat(),
                "hold_minutes":         hold_minutes,
                "exit_reason":          reason,
                "exit_priority":        priority,
                "exit_priority_name":   priority_name,
                "exit_spot":            self.market_engine.state.get("prev_spot"),
                "exit_vix":             self.market_engine.state.get("prev_vix"),
                "exit_adx":             (context or {}).get("adx"),
                "exit_vwap_dist":       (context or {}).get("vwap_dist"),
                "exit_legs_json":       json.dumps(exit_legs_info, default=str),
                "exit_premium":         exit_premium,
                "gross_pnl_pts":        gross_pnl_pts,
                "gross_pnl_rupees":     gross_pnl_rs,
                "exit_slippage":        round(sum(
                    abs(float(l.get("exit_price") or 0) - float(l.get("quoted_mid_at_exit") or l.get("exit_price") or 0))
                    for l in exit_legs_info
                    if l.get("exit_price") and l.get("quoted_mid_at_exit")
                ), 3),
                "exit_costs_pts":       exit_costs_rs / C02 if C02 else None,
                "exit_costs_rupees":    exit_costs_rs,
                "total_costs_rupees":   total_costs_rs,
                "net_pnl_pts":          net_pnl_pts,
                "net_pnl_rupees":       net_pnl_rs,
                "net_pnl_pct":          net_pnl_pct,
                "result":               result,
                "profit_pct_of_credit": profit_pct_credit,
                "pnl_15min_after_exit": None,  # Filled by calibration engine EOD
                "created_at":           now.isoformat(),
            })
        except Exception as e:
            self.logger.warning(f"trade_exits insert error: {e}")

        # ── Log exit quality for calibration feedback ─────────────────────
        try:
            self.cal_engine.log_exit_quality(
                position_id=position["position_id"],
                trading_date=today_ist().isoformat(),
                exit_priority=priority,
                exit_time=now.isoformat(),
                exit_pnl_rupees=net_pnl_rs,
            )
        except Exception as e:
            self.logger.debug(f"Exit quality log error: {e}")

        # PATCH_V33: ANY close of a fade ticket (target, stop, harvest)
        # must remember the fade so the opposite extreme can unlock.
        # 18-Sep live banked the low-fade via CLOSE_TARGET (priority 6);
        # only the failed-break harvest path tagged the fade, so the
        # high-fade sat behind material_change until the 45-min clock
        # expired at 12:38 — 35 minutes of dead zone at the day high.
        try:
            _rp = json.loads(position.get("raw_params_json") or "{}")
        except Exception:
            _rp = {}
        try:
            _close_adx = float(
                position.get("entry_adx_15")
                or _rp.get("entry_adx_15")
                or _rp.get("adx_15")
                or 0.0
            )
        except (TypeError, ValueError):
            _close_adx = 0.0
        _close_conf = str(
            position.get("confidence_at_entry")
            or _rp.get("confidence_level")
            or _rp.get("confidence_level_at_entry")
            or ""
        ).upper()
        _immature_fade_close = (_close_adx < 18.0) or (_close_conf == "LOW")
        if bool(_rp.get("afternoon_low_fade")
                or position.get("afternoon_low_fade")):
            # Immature CHOPPY knife-fades must not own the session fade latch
            # (Oct8 ADX0 LOW BPS → blocked dump LONG_PUT all day).
            if _immature_fade_close:
                self.logger.info(
                    "immature low-fade close: skip afternoon_low_fade latch "
                    f"(adx={_close_adx:.1f}, conf={_close_conf or '?'})"
                )
            else:
                # OR-low reclaim / mature fade — opposite-fade discipline OK.
                self.market_engine.state["_closing_afternoon_low_fade"] = True
        _is_or_high = bool(
            _rp.get("or_high_reject_fade")
            or position.get("or_high_reject_fade")
        )
        if bool(_rp.get("afternoon_high_fade")
                or position.get("afternoon_high_fade")):
            # OR-high reject is a morning dump continuation setup, NOT a
            # two-way extreme scalp. Tagging it as afternoon_high_fade was
            # latching session_mean_reversion_book and killing the dump
            # LONG_PUT (Oct5 post_fix5: 976× momentum_skipped_after_extreme_fade).
            if _is_or_high:
                self.market_engine.state["_closing_or_high_reject"] = True
                self.logger.info(
                    "OR-high reject close: skip mean-reversion fade latch "
                    "(keep dump momentum open)"
                )
            elif _immature_fade_close:
                self.logger.info(
                    "immature high-fade close: skip afternoon_high_fade latch "
                    f"(adx={_close_adx:.1f}, conf={_close_conf or '?'})"
                )
            else:
                self.market_engine.state["_closing_afternoon_high_fade"] = True
        # v64: same tags monitor sets on harvest paths — hard-exit / EOD
        # closes of these tickets must still latch session_mean_reversion.
        if bool(_rp.get("neutral_range_vertical")
                or _rp.get("failed_break_scalp")):
            self.market_engine.state["_closing_failed_break_scalp"] = True
        if bool(_rp.get("stale_weekly_vertical")):
            self.market_engine.state["_closing_stale_weekly"] = True
        if "regime_rotation" in str(reason or ""):
            self.market_engine.state["_closing_regime_rotation"] = True

        # PATCH_V45: stash strategy name for side classification in
        # _update_state_after_close (which does not receive the position).
        try:
            self.market_engine.state["_closing_strategy_name"] = str(
                position.get("strategy_name") or ""
            )
        except Exception:
            pass
        # Immature-fade MR latch skip reads these in _update_state_after_close.
        try:
            self.market_engine.state["_closing_entry_adx"] = float(
                position.get("entry_adx_15")
                or _rp.get("entry_adx_15")
                or _rp.get("adx_15")
                or 0.0
            )
        except (TypeError, ValueError):
            self.market_engine.state["_closing_entry_adx"] = 0.0
        try:
            self.market_engine.state["_closing_entry_confidence"] = str(
                position.get("confidence_at_entry")
                or _rp.get("confidence_level")
                or _rp.get("confidence_level_at_entry")
                or ""
            )
        except Exception:
            self.market_engine.state["_closing_entry_confidence"] = ""

        # ── Update session state ──────────────────────────────────────────
        self._update_state_after_close(reason, net_pnl_rs, priority)

        print_section(f"POSITION CLOSED: {position['strategy_name']} — {reason}")
        print_kv_table({
            "Position ID":     position["position_id"][:16] + "...",
            "Hold Time (min)": f"{hold_minutes:.1f}",
            "Exit Reason":     reason,
            "Exit Detail":     str((context or {}).get("reason_detail") or ""),
            "Exit Priority":   f"{priority} ({priority_name})",
            "Exit Premium":    f"{exit_premium:.2f}pts",
            "Entry Credit":    f"{realised_credit:.2f}pts realised "
                               f"({credit_basis}) vs {entry_credit:.2f}pts "
                               f"planned",
            "Gross P&L (Rs)":  f"{gross_pnl_rs:,.0f}",
            "Total Costs (Rs)":f"{total_costs_rs:,.0f}",
            "Net P&L (Rs)":    f"{net_pnl_rs:,.0f}",
            "Net P&L (%)":     f"{net_pnl_pct:.3f}%",
            "Result":          result,
        })
        self.logger.info(
            f"POSITION CLOSED: {position['strategy_name']} "
            f"reason={reason} priority={priority} "
            f"detail={(context or {}).get('reason_detail')} "
            f"net_pnl=Rs{net_pnl_rs:.2f} result={result} "
            f"hold={hold_minutes:.1f}min"
        )

    # Entry-gate memory a trend-first flip close must not overwrite.
    _FLIP_KEEP_PREFIXES = ("last_exit_", "last_stop_")
    _FLIP_KEEP_KEYS = (
        "consecutive_stops", "session_mean_reversion_book",
        "post_bear_debit_bounce_unlock", "post_bull_debit_bounce_unlock",
        "or_low_reclaim_used", "or_high_reject_used",
    )

    def _update_state_after_close(
        self, reason: str, net_pnl_rs: float, priority: int
    ) -> None:
        """A trend-first flip close books P&L like any close, but restores
        pre-flip last_exit_*/stop-budget keys so the long that asked for the
        flatten is not blocked by entry_cooldown / stop clocks (Sep24 put).

        Same-side chase still needs to know which credit was flattened, so
        after the restore we stamp last_flat_credit_* crumbs only — never
        last_exit_time (that would re-arm anti-churn and kill the long)."""
        state = self.market_engine.state
        if not state.pop("_tf_flip_closing", False):
            return self._update_state_after_close_core(reason, net_pnl_rs, priority)
        _keep = {
            k: v for k, v in state.items()
            if k.startswith(self._FLIP_KEEP_PREFIXES) or k in self._FLIP_KEEP_KEYS
        }
        try:
            return self._update_state_after_close_core(reason, net_pnl_rs, priority)
        finally:
            _flat_side = state.get("last_exit_strategy_side")
            _flat_xr = state.get("last_exit_reason")
            _flat_name = state.get("last_exit_strategy_name")
            _flat_spot = state.get("last_exit_spot")
            for k in [
                k for k in list(state.keys())
                if (k.startswith(self._FLIP_KEEP_PREFIXES) or k in self._FLIP_KEEP_KEYS)
                and k not in _keep
            ]:
                state.pop(k, None)
            state.update(_keep)
            # Chase crumbs only after a protective STOP flatten. A TARGET
            # flip (Sep24 BCS) must not leave a sticky BEAR harvest/stop
            # memory that blocks the afternoon same-side reload while the
            # long that asked for the flatten is still working.
            if _flat_side and str(_flat_xr or "").startswith("CLOSE_STOP"):
                state["last_flat_credit_side"] = _flat_side
                state["last_flat_credit_reason"] = _flat_xr
                if _flat_name:
                    state["last_flat_credit_name"] = _flat_name
                if _flat_spot:
                    state["last_flat_credit_spot"] = _flat_spot

    def _update_state_after_close_core(
        self, reason: str, net_pnl_rs: float, priority: int
    ) -> None:
        """
        Update session state after a position close.
        Handles: daily P&L, capital, consecutive stops, daily halt check.
        """
        state = self.market_engine.state

        state["daily_pnl"]       = float(state.get("daily_pnl", 0.0) or 0.0) + net_pnl_rs
        state["current_capital"] = float(state.get("current_capital",
                                                     self.config.starting_capital) or 0) + net_pnl_rs

        # ── PATCH_V13: record the exit itself, not only the stop ─────────
        # The anti-churn gate needs to know where and when the book last
        # went flat; the stop machinery needs to know whether the exit was a
        # loss. Both are recorded here so the replay harness can mirror this
        # method exactly instead of keeping its own, divergent, copy.
        _now_iso = now_ist().isoformat()
        state["last_exit_time"]   = _now_iso
        state["last_exit_reason"] = reason
        state["last_exit_priority"] = int(priority or 0)
        state["last_exit_pnl_rs"] = float(net_pnl_rs or 0.0)
        # P59-14: live same-cycle reentry gate reads this flag
        state["_closed_this_cycle"] = True
        try:
            _xspot = float(state.get("_last_monitor_spot") or 0.0)
        except (TypeError, ValueError):
            _xspot = 0.0
        if _xspot <= 0:
            try:
                _xspot = float(state.get("spot") or 0.0)
            except (TypeError, ValueError):
                _xspot = 0.0
        if _xspot > 0:
            state["last_exit_spot"] = _xspot

        # PATCH_V25: remember FB scalp close so range condor can re-enter.
        # A two-way low fade is harvested the same way but must NOT unlock
        # a weekly condor (17-Sep: 11:40 IC then scratched into the high).
        # PATCH_V30: still remember the low/high fade so the opposite
        # extreme fade can unlock early without unlocking the IC.
        _fb_closed = bool(state.pop("_closing_failed_break_scalp", False))
        _low_fade_closed = bool(state.pop("_closing_afternoon_low_fade", False))
        _high_fade_closed = bool(state.pop("_closing_afternoon_high_fade", False))
        state["last_exit_is_afternoon_low_fade"] = _low_fade_closed
        state["last_exit_is_afternoon_high_fade"] = _high_fade_closed
        state["last_exit_is_failed_break_scalp"] = (
            _fb_closed and not _low_fade_closed and not _high_fade_closed
        )
        state["last_exit_is_stale_weekly"] = bool(
            state.pop("_closing_stale_weekly", False)
        )
        # PATCH_V45: remember a regime-rotation close so the opposite-side
        # re-entry gate can waive the 45-minute same-thesis lock. Side is
        # stashed by execute_close as _closing_strategy_name.
        _rot_closed = bool(state.pop("_closing_regime_rotation", False))
        if not _rot_closed:
            _rot_closed = "regime_rotation" in str(reason or "")
        state["last_exit_is_regime_rotation"] = _rot_closed
        _sname_x = str(state.pop("_closing_strategy_name", "") or "")
        state["last_exit_strategy_name"] = _sname_x
        if "BULL_PUT" in _sname_x:
            state["last_exit_strategy_side"] = "BULL"
        elif "BEAR_CALL" in _sname_x:
            state["last_exit_strategy_side"] = "BEAR"
        elif "LONG_PUT" in _sname_x:
            # Debit put is a BEAR book — opposite credit is put-spread bounce.
            state["last_exit_strategy_side"] = "BEAR"
        elif "LONG_CALL" in _sname_x:
            state["last_exit_strategy_side"] = "BULL"
        elif "CONDOR" in _sname_x or "BUTTERFLY" in _sname_x:
            state["last_exit_strategy_side"] = "RANGE"
        elif _sname_x:
            state["last_exit_strategy_side"] = "OTHER"
        # Afternoon RANGE verticals need a prior banked credit (see
        # StrategyEngine._afternoon_range_credit_refusal).
        try:
            _banked_credit_tgt = (
                (
                    reason == "CLOSE_TARGET"
                    or str(reason or "").startswith("CLOSE_PROFIT")
                )
                and float(net_pnl_rs or 0.0) > 0.0
                and (
                    "BULL_PUT" in _sname_x
                    or "BEAR_CALL" in _sname_x
                    or "CONDOR" in _sname_x
                    or "BUTTERFLY" in _sname_x
                )
            )
        except (TypeError, ValueError):
            _banked_credit_tgt = False
        if _banked_credit_tgt:
            state["session_credit_target_count"] = int(
                state.get("session_credit_target_count", 0) or 0
            ) + 1
        # After a banked bear debit, clear a burned OR-low latch and arm one
        # opposite put-credit (Oct5: LONG_PUT target at 12:21 then 13:40
        # reclaim was dead because morning false reclaim set used, and LP
        # side was OTHER so opposite OR cooldown never fired).
        try:
            _banked_debit = float(net_pnl_rs or 0.0) > 0.0
        except (TypeError, ValueError):
            _banked_debit = False
        if _banked_debit and "LONG_PUT" in _sname_x:
            state.pop("or_low_reclaim_used", None)
            state["post_bear_debit_bounce_unlock"] = True
            self.logger.info(
                "post_bear_debit_bounce_unlock: armed after banked LONG_PUT"
            )
        if _banked_debit and "LONG_CALL" in _sname_x:
            state.pop("or_high_reject_used", None)
            state["post_bull_debit_bounce_unlock"] = True
            self.logger.info(
                "post_bull_debit_bounce_unlock: armed after banked LONG_CALL"
            )
        # Sticky session latch: once any extreme fade / failed-break scalp
        # closes, the day is a mean-reversion book for momentum purposes.
        # last_exit_* flags are overwritten by the next close (18-Sep high
        # fade replaced the low-fade latch, then late LONG_CALL slipped in).
        # Immature / LOW-confidence fades must NOT latch the MR book —
        # they are knife-catch noise, not a harvested two-way extreme
        # (live 2026-10-08: ADX0 CHOPPY BPS → MR latch → dump LONG_PUT dark).
        _immature_fade_latch = False
        if _low_fade_closed or _high_fade_closed:
            try:
                _eadx = float(
                    state.get("_closing_entry_adx")
                    or 0.0
                )
            except (TypeError, ValueError):
                _eadx = 0.0
            _econf = str(
                state.get("_closing_entry_confidence") or ""
            ).upper()
            _immature_fade_latch = (_eadx < 18.0) or (_econf == "LOW")
        if (
            (_fb_closed or _low_fade_closed or _high_fade_closed)
            and not _immature_fade_latch
        ):
            state["session_mean_reversion_book"] = True
        elif _immature_fade_latch:
            self.logger.info(
                "immature fade close: skip session_mean_reversion_book "
                f"(adx={state.get('_closing_entry_adx')}, "
                f"conf={state.get('_closing_entry_confidence')})"
            )
        state.pop("_closing_entry_adx", None)
        state.pop("_closing_entry_confidence", None)

        # ── PATCH_V13: a protective exit that BANKS profit is not a stop ──
        # The ratcheted profit lock and an in-the-money price stop both come
        # back as CLOSE_TARGET/CLOSE_STOP on a priority-1..3 rung, and the
        # bookkeeping below counted every one of them against the day's stop
        # budget regardless of the P&L - so two WINNERS taken by the trail
        # halted the session (consecutive_stops >= 2 -> daily_halted) and a
        # single banked winner locked the sell side out for the 30-minute
        # CLOSE_STOP cooldown. What the stop budget exists to stop is
        # re-selling a tape that has just punished the structure, and a trade
        # that closed green did not.
        _protective = reason == "CLOSE_STOP" or priority in (
            EXIT_PRIORITY_DELTA_BREACH,
            EXIT_PRIORITY_SPOT_PROXIMITY,
            EXIT_PRIORITY_PRICE_STOP,
            EXIT_PRIORITY_PROFIT_LOCK,
        )
        _banked = bool(getattr(self.config, "banked_exit_is_not_a_stop", True)) \
            and _protective and float(net_pnl_rs or 0.0) > 0.0
        if _protective and _banked:
            state["last_stop_time"]   = None
            state["last_stop_reason"] = ""
            state["last_stop_signal_combo"] = ""
            state["consecutive_stops"] = 0
        elif _protective:
            state["last_stop_time"]   = _now_iso
            state["last_stop_reason"] = reason
            state["consecutive_stops"] = int(state.get("consecutive_stops", 0) or 0) + 1

            # Record the signal combo that caused the stop
            open_pos = self._get_open_positions()
            if not open_pos:
                sig   = self.market_engine.state
                combo = (
                    f"{sig.get('vol_regime', '')}_"
                    f"{sig.get('price_regime', '')}_"
                    f"{sig.get('direction', '')}"
                )
                state["last_stop_signal_combo"] = combo

            # Dual-rail: record which rail stopped. Hard-halt after the first
            # protective stop — a second ticket trying to "make it back" is
            # how green mornings become red days. Opposite-rail retry is
            # armed only while day_pnl is still ≥ 0 (scratch/near-scratch).
            _streak_now = int(state.get("consecutive_stops", 0) or 0)
            if "LONG_" in _sname_x:
                state["last_stop_rail"] = "debit"
            elif _sname_x:
                state["last_stop_rail"] = "credit"
            try:
                _dp_halt = float(state.get("daily_pnl") or 0.0)
            except (TypeError, ValueError):
                _dp_halt = 0.0
            if _streak_now >= 1 and _dp_halt < 0:
                state["daily_halted"] = True
                self.logger.warning(
                    "stop left day red — halting trading for the day"
                )
            elif _streak_now >= 2:
                state["daily_halted"] = True
                self.logger.warning(
                    "2 consecutive stops — halting trading for the day"
                )
            elif _streak_now == 1 and _dp_halt >= 0:
                state["unbanked_stop_retry_armed"] = True
                self.logger.info(
                    "1 near-scratch stop — opposite-rail micro retry armed "
                    f"(rail={state.get('last_stop_rail')})"
                )

        elif reason in (
            "CLOSE_TARGET", "HARD_EXIT_15:00", "EOD_CLOSE",
            "SHUTDOWN_CLOSE", "STALE_PRIOR_DAY_CLOSE",
        ):
            # Winning exits reset consecutive stops
            if net_pnl_rs > 0:
                state["consecutive_stops"] = 0

        # Daily loss limit check
        # v7: measured against capital AT THE START OF THE DAY, the basis
        # main.check_daily_loss_halt() and the replay harness both use. The
        # denominator here was the post-loss capital, which made one
        # configured limit mean two different things inside a single process:
        # the deeper the loss, the smaller this denominator, so this copy of
        # the check tripped earlier than the one that pages the operator and
        # flattens the book - and it tripped silently, with no alert and no
        # risk_halt row to explain why entries had stopped.
        current_cap = float(state.get("current_capital", self.config.starting_capital) or 0)
        daily_pnl   = float(state.get("daily_pnl", 0.0) or 0.0)
        day_start_cap = current_cap - daily_pnl
        if day_start_cap <= 0:
            day_start_cap = current_cap
        if day_start_cap > 0:
            daily_loss_pct = max(0.0, -daily_pnl) / day_start_cap
            if daily_loss_pct >= self.config.max_daily_loss_pct:
                state["daily_halted"] = True
                self.logger.warning(
                    f"DAILY LOSS LIMIT: {daily_loss_pct*100:.2f}% — halting trading"
                )

        # Persist state
        self.db.update(
            "session_state",
            {
                "daily_pnl":       state["daily_pnl"],
                "current_capital": state["current_capital"],
                "daily_halted":    int(bool(state.get("daily_halted", False))),
                "consecutive_stops": int(state.get("consecutive_stops", 0) or 0),
            },
            {"trading_date": today_ist().isoformat()},
        )
        self.market_engine._save_session_state()

    def close_all_positions(self, reason: str, force: bool = False) -> None:
        """Close all open positions with the given reason.

        force=True is the kill-switch contract: a position that is still open
        after the first pass is retried, because every live path that lands
        here (hard-exit sweep, EOD, watchdog, risk halt) is a path where being
        flat matters more than the price. Without it the behaviour is exactly
        what it always was.
        """
        open_positions = self._get_open_positions()
        if not open_positions:
            return

        ids = [p["position_id"] for p in open_positions]
        self.logger.info(
            f"Closing all {len(open_positions)} open position(s): {reason}"
        )
        for position in open_positions:
            try:
                self.execute_close(position, reason, 0, {})
            except Exception as e:
                # One row whose bookkeeping failed must not strand the rest of
                # the book: the sweep exists to get everything flat.
                self.logger.critical(
                    f"close failed for {position['position_id']} ({reason}): {e}"
                )

        if not force or self.config.paper_trade_mode:
            return

        remaining = self._still_open_positions(ids)
        attempts  = 1
        while remaining and attempts < 3:
            attempts += 1
            self._alert(
                "CRITICAL",
                f"{len(remaining)} position(s) still open after {reason} "
                f"(pass {attempts - 1}): {', '.join(p['position_id'] for p in remaining)}"
                f" — retrying with escalated exit pricing",
            )
            for position in remaining:
                try:
                    self.execute_close(position, f"{reason}_RETRY{attempts - 1}", 7, {})
                except Exception as e:
                    self.logger.critical(
                        f"flatten pass {attempts} failed for "
                        f"{position['position_id']}: {e}"
                    )
            remaining = self._still_open_positions(ids)

        if not remaining:
            self.logger.info(f"flatten confirmed: {len(ids)} position(s) closed")
            return

        self._report_unflattened(remaining, reason)

    def _still_open_positions(self, position_ids: List[str]) -> List[dict]:
        if not position_ids:
            return []
        marks = ",".join("?" * len(position_ids))
        try:
            return self.db.query(
                f"SELECT * FROM positions WHERE status='OPEN' "
                f"AND position_id IN ({marks})",
                tuple(position_ids),
            )
        except Exception as e:
            self.logger.warning(f"flatten verification query failed: {e}")
            return []

    def _report_unflattened(self, positions: List[dict], reason: str) -> None:
        """Tell the operator what the broker still holds, and what it costs.

        The rows are deliberately left OPEN: closing them locally would book a
        fabricated P&L and hide a live exposure. The next cycle retries, and
        Upstox squares the position off itself at 15:20 with the intraday
        penalty, so the alert is the only thing standing between a stuck order
        and an unplanned overnight-ish risk.
        """
        # position_legs carries no instrument key, so the broker side is
        # reported as a count rather than matched leg by leg: enough for the
        # operator to tell "still held" from "already flat, bookkeeping stale".
        broker_open: Optional[int] = None
        try:
            rows = self.client.get_positions() or []
            broker_open = 0
            for row in rows:
                try:
                    if float(row.get("quantity") or 0.0) != 0.0:
                        broker_open += 1
                except (TypeError, ValueError):
                    broker_open += 1
        except Exception as e:
            self.logger.warning(f"broker position reconcile failed: {e}")

        detail = []
        for position in positions:
            legs = [
                l for l in self._get_position_legs(position["position_id"])
                if l.get("leg_status") == "OPEN"
            ]
            leg_txt = ",".join(
                f"{l.get('action')} {l.get('strike')}{str(l.get('option_type', '')).upper()}"
                for l in legs
            )
            detail.append(f"{position['position_id']} [{leg_txt}]")

        broker_txt = (
            f"; broker reports {broker_open} non-zero F&O position(s)"
            if broker_open is not None else "; broker state unavailable"
        )
        msg = (
            f"{len(positions)} position(s) NOT flattened by '{reason}': "
            + "; ".join(detail)
            + broker_txt
            + " — rows left OPEN so P&L is not fabricated; MANUAL FLATTEN"
            " REQUIRED (Upstox auto-squares-off intraday F&O at 15:20 with a"
            " per-order penalty)"
        )
        if broker_open == 0:
            msg = (
                f"{len(positions)} position(s) still OPEN locally after "
                f"'{reason}' while the broker reports none — healing local book"
            )
            self._alert("CRITICAL", msg)
            for position in positions:
                try:
                    self._heal_local_open_broker_flat(position, reason)
                except Exception as e:
                    self.logger.critical(
                        f"broker-flat heal failed for "
                        f"{position.get('position_id')}: {e}"
                    )
            return
        self._alert("CRITICAL", msg)

        if bool(getattr(self.config, "exit_all_positions_fallback", False)):
            self._exit_all_positions_fallback(reason)

    def _heal_local_open_broker_flat(self, position: dict, reason: str) -> None:
        """Broker flat, local still OPEN — close legs in DB then finalize (P62)."""
        pid = position["position_id"]
        legs = self._get_position_legs(pid) or []
        for leg in legs:
            if str(leg.get("leg_status") or "").upper() != "OPEN":
                continue
            # Prefer already-known exit; else entry (0 premium PnL on that leg)
            # so we never invent a mark — operator verifies via alert.
            exit_px = leg.get("exit_price")
            if exit_px is None or exit_px == "":
                exit_px = leg.get("entry_price") or 0
            try:
                self.db.update(
                    "position_legs",
                    {
                        "leg_status": "CLOSED",
                        "exit_price": float(exit_px or 0),
                        "quoted_mid_at_exit": float(exit_px or 0),
                    },
                    {"leg_id": leg["leg_id"]},
                )
            except Exception as e:
                self.logger.critical(f"leg heal failed {leg.get('leg_id')}: {e}")
        self._finalize_empty_open_position(position)
        self._alert(
            "CRITICAL",
            f"{pid[:16]} healed BROKER_ALREADY_FLAT after '{reason}' — "
            f"verify P&L (exit marks may be entry-fallback)",
        )

    def _exit_all_positions_fallback(self, reason: str) -> None:
        """Last resort: the broker's own flatten.

        Exit-All-Positions sweeps the whole NSE_FO segment, so it is opt-in and
        only ever reached after the engine's own priced exits failed.
        """
        self._alert(
            "CRITICAL",
            f"invoking broker Exit-All-Positions for NSE_FO after '{reason}' — "
            "this flattens every intraday F&O order in the account, not just "
            "this strategy's",
        )
        try:
            self.client.exit_all_positions(segment="NSE_FO")
        except Exception as e:
            self._alert(
                "CRITICAL",
                f"broker Exit-All-Positions failed after '{reason}': {e} — "
                "flatten by hand immediately",
            )
            return
        time_module.sleep(2.0)
        self.logger.critical(
            "broker Exit-All-Positions dispatched; open rows stay OPEN until a "
            "cycle reconciles them"
        )

    def _position_hard_exit(self, position: dict) -> dtime:
        """PATCH_V14: the square-off time THIS position was written with.

        positions.hard_exit_time is captured at entry from the session state
        (15:00 on a DTE-0 session, HARD_EXIT_TIME otherwise) and it is the
        value Priority 7 of the credit ladder and D5 of the debit ladder both
        read. The sweep used to ignore it and clamp to min(15:00,
        HARD_EXIT_TIME), which made HARD_EXIT_TIME unreadable on the one path
        that carries the force flag.
        """
        raw = str(position.get("hard_exit_time") or "").strip()
        for cand in (raw[:8], raw[:5]):
            for fmt in ("%H:%M:%S", "%H:%M"):
                try:
                    return datetime.strptime(cand, fmt).time()
                except Exception:
                    continue
        try:
            cfg = self.config.hard_exit_time
            if isinstance(cfg, dtime):
                return cfg
        except Exception:
            pass
        return dtime(15, 0)

    def perform_hard_exit_sweep(self) -> None:
        """
        Force every position out at its OWN hard exit, whatever the P&L.
        Called from main.py every cycle.

        PATCH_V14: this used to fire at min(15:00, HARD_EXIT_TIME) against the
        whole book. Two consequences, both measured.

        (a) HARD_EXIT_TIME was dead. Every non-expiry position carries a
            position-level hard exit of HARD_EXIT_TIME - Priority 7 of the
            ladder reads it, and so does the debit ladder's D5 - and the sweep
            flattened the book twenty minutes before it. Live and replay
            disagreed by exactly that gap, because the replay harness drives
            the ladder and never called the sweep: on 2026-09-09 the harness
            held a closing-hour long put to 15:20 and booked +Rs 3,284, while
            the live loop it claims to simulate had already force-flattened at
            15:00 and - because the closing-hour entry window is defined as
            hard_exit minus 25 minutes - would never have opened the ticket at
            all. Across the five recorded sessions that gap was Rs 5,711 of
            P&L production could not have earned.
        (b) An expiry-day position and a weekly position were squared off at
            the same minute, because the clamp is one global time.

        The sweep now reads each position's own hard exit and keeps a single
        global backstop at SQUARE_OFF_DEADLINE for anything still open past
        it - the ordering the config always described: position ladder,
        in-loop sweep, watchdog, then the broker's 15:20 RMS square-off on a
        product="I" order. The action string is unchanged because
        _update_state_after_close() classifies non-stop exits by it; the real
        time goes into the context and the log.
        """
        current_time   = now_ist().time()
        open_positions = self._get_open_positions()
        if not open_positions:
            return

        backstop = dtime(15, 18)
        try:
            _so = getattr(self.config, "square_off_deadline", None)
            if isinstance(_so, dtime):
                backstop = _so
        except Exception:
            pass

        for position in open_positions:
            _hx = self._position_hard_exit(position)
            if current_time < _hx:
                continue
            self.logger.info(
                f"HARD EXIT SWEEP: {position.get('strategy_name')} "
                f"{position['position_id'][:16]}... due {_hx:%H:%M}, "
                f"now {current_time:%H:%M:%S}"
            )
            try:
                self.execute_close(
                    position, "HARD_EXIT_15:00", EXIT_PRIORITY_HARD_EXIT,
                    {
                        "reason_detail": f"hard_exit_sweep_{_hx:%H:%M}",
                        "hard_exit_time": f"{_hx:%H:%M}",
                        "current_time": f"{current_time:%H:%M:%S}",
                    },
                )
            except Exception as e:
                self.logger.critical(
                    f"hard-exit sweep close failed for "
                    f"{position['position_id']}: {e}"
                )

        if current_time >= backstop:
            remaining = self._get_open_positions()
            if remaining:
                self.logger.warning(
                    f"SQUARE-OFF BACKSTOP @ {backstop:%H:%M} - "
                    f"{len(remaining)} position(s) still open past their own "
                    f"hard exit; forcing flat before the broker's RMS sweep"
                )
                self.close_all_positions("HARD_EXIT_15:00", force=True)

    def flatten_now(self, reason: str) -> None:
        """Kill-switch entry point: cancel resting orders, then flatten.

        v62: also abort/flatten PENDING_ENTRY (broker may hold fills while
        local book has no OPEN rows — /stop must not leave that ghost).
        """
        if not self.config.paper_trade_mode:
            try:
                result = self.client.cancel_all_open_orders()
                state = str((result or {}).get("status") or "cancelled")
                self.logger.warning(f"cancel-all before flatten: {state}")
            except Exception as e:
                self.logger.warning(
                    f"cancel-all before flatten failed (continuing): {e}"
                )
            # PENDING_ENTRY: Exit-All by dispatch tags, then mark ABORTED
            try:
                pending = self.db.query(
                    "SELECT * FROM positions WHERE status='PENDING_ENTRY'"
                ) or []
            except Exception:
                pending = []
            for pos in pending:
                pid = str(pos.get("position_id") or "")
                tags: list = []
                if pid:
                    try:
                        rows = self.db.query(
                            "SELECT tag FROM order_dispatch WHERE position_id=?",
                            (pid,),
                        ) or []
                        tags = [str(r.get("tag") or "") for r in rows if r.get("tag")]
                    except Exception:
                        tags = []
                for tag in tags or [None]:
                    try:
                        if tag:
                            self.client.exit_all_positions(
                                segment="NSE_FO", tag=tag
                            )
                        else:
                            self.client.exit_all_positions(segment="NSE_FO")
                    except Exception as e:
                        self.logger.critical(
                            f"PENDING flatten tag={tag} failed: {e}"
                        )
                try:
                    self.db.update(
                        "positions",
                        {
                            "status": "ABORTED",
                            "exit_reason": f"FLATTEN_PENDING:{reason}"[:200],
                            "exit_time": now_ist().isoformat(),
                            "updated_at": now_ist().isoformat(),
                        },
                        {"position_id": pid},
                    )
                except Exception as e:
                    self.logger.critical(f"PENDING abort on flatten failed: {e}")
                self._alert(
                    "CRITICAL",
                    f"flatten_now aborted PENDING_ENTRY {pid[:16]} ({reason})",
                )
        self.close_all_positions(reason, force=True)



# ─────────────────────────────────────────────────────────────────────────────
# SELF TEST
# ─────────────────────────────────────────────────────────────────────────────

def _self_test() -> None:
    import tempfile as _tf3
    from core import load_env_file, ENV_FILE, BASE_DIR
    _env3 = load_env_file(ENV_FILE)
    _prod3 = str(BASE_DIR / _env3.get("DB_PATH", "data/nifty_algo_v3.db"))
    print_section("NIFTY ALGO v3.0 — EXECUTION ENGINE SELF-TEST", char="#")

    from core import load_config, Database, RateLimiter, UpstoxClient, setup_logging

    config        = load_config()
    # v3.8: isolate this self-test from the live production
    # database. The State Update Tests below drive
    # _update_state_after_close through a win then two stops, and
    # that method PERSISTS daily_pnl, consecutive_stops and
    # daily_halted into session_state; its "reset" block at the
    # end only clears the in-memory dict. Pointing those writes at
    # config.db_path left the live book with a fabricated halt
    # (daily_halted=1, consecutive_stops=2, daily_pnl=-1000,
    # last_stop_reason=CLOSE_STOP) and zero matching trades. A
    # test must never write to production. config is left as it
    # is; only the scratch Database is handed in.
    from pathlib import Path as _scratch_path
    db = Database(_scratch_path(_tf3.mkdtemp(
        prefix="exec_selftest_")) / "exec_selftest.db")

    logger        = setup_logging(db, config.log_dir)
    rate_limiter  = RateLimiter(config.rate_limits)
    client        = UpstoxClient(config, rate_limiter, db, logger)
    market_engine = MarketDataEngine(config, db, client, rate_limiter, logger)
    cal_engine    = CalibrationEngine(db, config, logger)

    engine = ExecutionEngine(config, db, market_engine, cal_engine, client, logger)

    # ── Test 1: Transaction cost computation ─────────────────────────────
    print_section("Transaction Cost Tests")

    # 4-leg Iron Condor, 2 lots
    ic_legs = [
        {"action": "SELL", "option_type": "call", "exec_price": 45.0},
        {"action": "SELL", "option_type": "put",  "exec_price": 42.0},
        {"action": "BUY",  "option_type": "call", "exec_price": 12.0},
        {"action": "BUY",  "option_type": "put",  "exec_price": 11.0},
    ]

    costs_ic = engine._compute_transaction_costs(ic_legs, 2, "ENTRY")
    print(f"  Iron Condor 2 lots: total=Rs{costs_ic['total_rupees']:.2f}")
    print(f"  Breakdown: {costs_ic['breakdown']}")
    assert costs_ic["total_rupees"] > 0, "Costs should be positive"
    assert "stt" in costs_ic["breakdown"], "Should have STT"
    assert "brokerage" in costs_ic["breakdown"], "Should have brokerage"

    # Verify STT is only on sell side
    sell_value = (45.0 + 42.0) * 2 * config.lot_size
    expected_stt = sell_value * config.stt_options_sell
    assert abs(costs_ic["breakdown"]["stt"] - expected_stt) < 0.01, \
        f"STT should be {expected_stt:.2f}, got {costs_ic['breakdown']['stt']:.2f}"

    # 2-leg Bull Put Spread, 1 lot
    bps_legs = [
        {"action": "SELL", "option_type": "put", "exec_price": 35.0},
        {"action": "BUY",  "option_type": "put", "exec_price": 12.0},
    ]
    costs_bps = engine._compute_transaction_costs(bps_legs, 1, "ENTRY")
    print(f"  Bull Put Spread 1 lot: total=Rs{costs_bps['total_rupees']:.2f}")
    assert costs_bps["total_rupees"] > 0, "BPS costs should be positive"
    assert costs_bps["total_rupees"] < costs_ic["total_rupees"], \
        "2-leg should cost less than 4-leg"

    # Cost per point check
    cost_pts_ic  = costs_ic["total_rupees"] / config.lot_size
    cost_pts_bps = costs_bps["total_rupees"] / config.lot_size
    print(f"  IC cost per point: {cost_pts_ic:.4f}pts")
    print(f"  BPS cost per point: {cost_pts_bps:.4f}pts")
    assert 0.5 < cost_pts_ic < 15.0, f"IC cost/pt should be reasonable, got {cost_pts_ic:.4f}"

    print("  [OK] Transaction cost tests passed")

    # ── Test 2: Mark price computation ───────────────────────────────────
    print_section("Mark Price Tests")

    mock_chain = {
        24000.0: {
            "call": {"bid": 44.0, "ask": 46.0, "ltp": 45.0, "delta": 0.50},
            "put":  {"bid": 41.0, "ask": 43.0, "ltp": 42.0, "delta": -0.50},
        },
        24100.0: {
            "call": {"bid": 0, "ask": 0, "ltp": 20.0, "delta": 0.30},
            "put":  {"bid": 0, "ask": 0, "ltp": 0, "delta": -0.30},
        },
    }

    # With bid/ask: should use mid
    leg1 = {"strike": 24000.0, "option_type": "call", "entry_price": 45.0}
    mark1 = engine._get_mark_price(leg1, mock_chain)
    print(f"  ATM call with bid/ask: mark={mark1:.2f} (expect 45.00)")
    assert abs(mark1 - 45.0) < 0.01, f"Expected 45.00, got {mark1}"

    # With LTP only: should use LTP
    leg2 = {"strike": 24100.0, "option_type": "call", "entry_price": 20.0}
    mark2 = engine._get_mark_price(leg2, mock_chain)
    print(f"  OTM call with LTP only: mark={mark2:.2f} (expect 20.00)")
    assert abs(mark2 - 20.0) < 0.01, f"Expected 20.00, got {mark2}"

    # No chain data: should use entry price
    leg3 = {"strike": 24000.0, "option_type": "call", "entry_price": 45.0}
    mark3 = engine._get_mark_price(leg3, {})
    print(f"  No chain data: mark={mark3:.2f} (expect 45.00 from entry_price)")
    assert abs(mark3 - 45.0) < 0.01, f"Expected 45.00, got {mark3}"

    print("  [OK] Mark price tests passed")

    # ── Test 3: Current premium computation ──────────────────────────────
    print_section("Current Premium Tests")

    # Iron Condor: short call + short put - long call - long put
    ic_open_legs = [
        {"leg_status": "OPEN", "action": "SELL", "option_type": "call",
         "strike": 24000.0, "entry_price": 45.0},
        {"leg_status": "OPEN", "action": "SELL", "option_type": "put",
         "strike": 24000.0, "entry_price": 42.0},
        {"leg_status": "OPEN", "action": "BUY",  "option_type": "call",
         "strike": 24100.0, "entry_price": 12.0},
        {"leg_status": "OPEN", "action": "BUY",  "option_type": "put",
         "strike": 24100.0, "entry_price": 0.0},
    ]

    # Add 24100 put to chain
    mock_chain[24100.0]["put"] = {"bid": 9.0, "ask": 11.0, "ltp": 10.0}

    premium = engine._compute_current_premium(ic_open_legs, mock_chain)
    # Expected: sell_call(45) + sell_put(42) - buy_call(20) - buy_put(10) = 57
    print(f"  IC current premium: {premium:.2f} (expect ~57.00)")
    assert 50 < premium < 65, f"IC premium should be ~57, got {premium:.2f}"

    # Closed leg should not contribute
    ic_legs_with_closed = ic_open_legs + [
        {"leg_status": "CLOSED", "action": "SELL", "option_type": "call",
         "strike": 24000.0, "entry_price": 45.0}
    ]
    premium2 = engine._compute_current_premium(ic_legs_with_closed, mock_chain)
    assert abs(premium2 - premium) < 0.01, "Closed leg should not affect premium"

    print("  [OK] Current premium tests passed")

    # ── Test 4: Exit priority system ─────────────────────────────────────
    print_section("Exit Priority System Tests")

    # Set up market engine state
    market_engine.state["prev_spot"] = 24000.0
    market_engine.state["prev_vix"]  = 11.5
    market_engine.last_chain         = mock_chain
    market_engine.last_chain_expiry  = today_ist()

    # Build a mock position
    def make_position(**overrides) -> dict:
        base = {
            "position_id":              "test-pos-001",
            "trading_date":             today_ist().isoformat(),
            "strategy_name":            "IRON_CONDOR",
            "strategy_type":            "SELL",
            "target_expiry":            today_ist().isoformat(),
            "actual_dte":               0,
            "entry_time":               now_ist().isoformat(),
            "entry_spot":               24000.0,
            "entry_credit":             35.0,
            "gross_credit":             38.0,
            "opening_straddle_at_entry":175.0,
            "stop_premium":             52.5,  # 1.5× credit
            "target_premium":           19.25,  # 45% of credit
            "price_stop_pts":           52,
            "price_stop_level_call":    24200.0,  # short_call - 52pts
            "price_stop_level_put":     23800.0,  # short_put + 52pts
            "hard_exit_time":           "15:00",
            "final_lots":               2,
            "max_loss_per_lot":         3000.0,
            "entry_costs_rupees":       520.0,
            "last_known_premium":       30.0,
            "profit_lock_activated":    0,
            "profit_lock_stop_level":   None,
            "status":                   "OPEN",
        }
        base.update(overrides)
        return base

    mock_signals = {
        "spot": 24000.0,
        "vix":  11.5,
        "adx_15": 14.0,
        "vol_regime": "SELL_PREMIUM",
        "price_regime": "RANGE",
    }

    # Mock legs for monitoring
    mock_open_legs = [
        {"leg_id": 1, "leg_status": "OPEN", "action": "SELL",
         "option_type": "call", "strike": 24150.0, "entry_price": 22.0,
         "entry_delta": 0.25},
        {"leg_id": 2, "leg_status": "OPEN", "action": "SELL",
         "option_type": "put",  "strike": 23850.0, "entry_price": 20.0,
         "entry_delta": -0.25},
        {"leg_id": 3, "leg_status": "OPEN", "action": "BUY",
         "option_type": "call", "strike": 24300.0, "entry_price": 8.0,
         "entry_delta": 0.10},
        {"leg_id": 4, "leg_status": "OPEN", "action": "BUY",
         "option_type": "put",  "strike": 23700.0, "entry_price": 7.0,
         "entry_delta": -0.10},
    ]

    # Add these strikes to mock chain
    for strike in [24150.0, 23850.0, 24300.0, 23700.0]:
        mock_chain[strike] = {
            "call": {"bid": 10.0, "ask": 12.0, "ltp": 11.0, "delta": 0.20, "oi": 5000},
            "put":  {"bid": 9.0,  "ask": 11.0, "ltp": 10.0, "delta": -0.20, "oi": 5000},
        }

    # Test Priority 1: Delta breach
    # Modify chain to show a short-call delta clearly above the expiry-day
    # close threshold. v3.9 raised delta_close_dte0 to 0.45 (the engine now
    # sells 0.32/0.30/0.28 delta, so the old 0.35 line sat below the entry
    # delta of a 0.30-delta short and self-closed it on entry), which made a
    # hardcoded 0.45 test value a non-breach. Derive the test delta from the
    # live threshold so this assertion stays valid if the knob is retuned.
    _dte0_close_p1 = float(getattr(config, "delta_close_dte0", 0.45))
    mock_chain[24150.0]["call"]["delta"] = round(min(_dte0_close_p1 + 0.15, 0.99), 2)

    # We need to mock _get_position_legs
    original_get_legs = engine._get_position_legs

    def mock_get_legs(position_id):
        return mock_open_legs

    engine._get_position_legs = mock_get_legs

    pos = make_position()
    action1, priority1, ctx1 = engine.monitor_position(pos, mock_signals)
    print(f"  Priority 1 (delta breach): action={action1} priority={priority1}")
    assert action1 == "CLOSE_STOP", f"Expected CLOSE_STOP for delta breach, got {action1}"
    assert priority1 == EXIT_PRIORITY_DELTA_BREACH, \
        f"Expected priority {EXIT_PRIORITY_DELTA_BREACH}, got {priority1}"

    # Reset delta
    mock_chain[24150.0]["call"]["delta"] = 0.25

    # Test Priority 2: Spot proximity
    mock_signals_prox = {**mock_signals, "spot": 24115.0}  # Within 40pts of 24150
    action2, priority2, ctx2 = engine.monitor_position(pos, mock_signals_prox)
    print(f"  Priority 2 (spot proximity): action={action2} priority={priority2}")
    assert action2 == "CLOSE_STOP", f"Expected CLOSE_STOP for spot proximity, got {action2}"
    assert priority2 == EXIT_PRIORITY_SPOT_PROXIMITY, \
        f"Expected priority {EXIT_PRIORITY_SPOT_PROXIMITY}, got {priority2}"

    # Test Priority 3: Price stop
    pos_price_stop = make_position(price_stop_level_call=24050.0)  # Below current spot
    mock_signals_ps = {**mock_signals, "spot": 24060.0}  # Above price_stop_call
    action3, priority3, ctx3 = engine.monitor_position(pos_price_stop, mock_signals_ps)
    print(f"  Priority 3 (price stop): action={action3} priority={priority3}")
    assert action3 == "CLOSE_STOP", f"Expected CLOSE_STOP for price stop, got {action3}"
    assert priority3 == EXIT_PRIORITY_PRICE_STOP, \
        f"Expected priority {EXIT_PRIORITY_PRICE_STOP}, got {priority3}"

    # Test Priority 7: Hard exit (time-based)
    # We can't easily mock time, but we can test the logic
    pos_hard = make_position(
        hard_exit_time="00:01",
        price_stop_level_call=99999.0,
        price_stop_level_put=0.0,
        stop_premium=9999.0,
        target_premium=0.0,
        profit_lock_activated=1,
        profit_lock_stop_level=None,
        entry_credit=0.0,
        gross_credit=0.0,
    )
    action7, priority7, ctx7 = engine.monitor_position(pos_hard, mock_signals)
    print(f"  Priority 7 (hard exit): action={action7} priority={priority7}")
    assert action7 == "HARD_EXIT_15:00", f"Expected HARD_EXIT_15:00, got {action7}"
    assert priority7 == EXIT_PRIORITY_HARD_EXIT, \
        f"Expected priority {EXIT_PRIORITY_HARD_EXIT}, got {priority7}"

    # Test HOLD: all conditions normal
    pos_hold = make_position(
        price_stop_level_call=24500.0,
        price_stop_level_put=23500.0,
        hard_exit_time="23:59",
        profit_lock_activated=1,
        profit_lock_stop_level=None,
        entry_credit=0.0,
        gross_credit=0.0,
        stop_premium=9999.0,
        target_premium=0.0,
    )
    action_hold, priority_hold, ctx_hold = engine.monitor_position(pos_hold, mock_signals)
    print(f"  HOLD (normal conditions): action={action_hold}")
    assert action_hold == "HOLD", f"Expected HOLD for normal conditions, got {action_hold}"

    # Restore original method
    engine._get_position_legs = original_get_legs

    print("  [OK] Exit priority system tests passed")

    # ── Test 5: P&L computation ───────────────────────────────────────────
    print_section("P&L Computation Tests")

    C02 = config.lot_size
    lots = 2

    # Winning trade: collected 35pts, exit at 15pts
    entry_credit_test = 35.0
    exit_premium_test = 15.0
    gross_pnl_pts = entry_credit_test - exit_premium_test  # 20pts
    gross_pnl_rs  = gross_pnl_pts * C02 * lots
    print(f"  Winning trade: gross_pnl={gross_pnl_pts:.1f}pts = Rs{gross_pnl_rs:,.0f}")
    assert gross_pnl_pts == 20.0, f"Expected 20pts, got {gross_pnl_pts}"
    assert gross_pnl_rs == 20.0 * C02 * lots, f"Gross P&L Rs mismatch"

    # Losing trade: collected 35pts, exit at 55pts
    exit_premium_loss = 55.0
    gross_pnl_loss_pts = entry_credit_test - exit_premium_loss  # -20pts
    gross_pnl_loss_rs  = gross_pnl_loss_pts * C02 * lots
    print(f"  Losing trade: gross_pnl={gross_pnl_loss_pts:.1f}pts = Rs{gross_pnl_loss_rs:,.0f}")
    assert gross_pnl_loss_pts == -20.0, f"Expected -20pts, got {gross_pnl_loss_pts}"
    assert gross_pnl_loss_rs < 0, "Losing trade should have negative P&L"

    # Net P&L after costs
    test_costs = 800.0  # Rs800 round trip
    net_pnl_win  = gross_pnl_rs - test_costs
    net_pnl_loss = gross_pnl_loss_rs - test_costs
    print(f"  Net P&L win: Rs{net_pnl_win:,.0f}")
    print(f"  Net P&L loss: Rs{net_pnl_loss:,.0f}")
    assert net_pnl_win > 0, "Net P&L should be positive for winning trade"
    assert net_pnl_loss < 0, "Net P&L should be negative for losing trade"

    print("  [OK] P&L computation tests passed")

    # ── Test 6: State update after close ─────────────────────────────────
    print_section("State Update Tests")

    # Set initial state
    market_engine.state["daily_pnl"]        = 0.0
    market_engine.state["current_capital"]  = config.starting_capital
    market_engine.state["consecutive_stops"] = 0
    market_engine.state["daily_halted"]     = False

    # Simulate a winning close
    engine._update_state_after_close("CLOSE_TARGET", 5000.0, EXIT_PRIORITY_TIME_TARGET)
    assert market_engine.state["daily_pnl"] == 5000.0, \
        f"Daily P&L should be 5000, got {market_engine.state['daily_pnl']}"
    assert market_engine.state["consecutive_stops"] == 0, \
        "Winning trade should not increment consecutive stops"
    print(f"  After win: daily_pnl={market_engine.state['daily_pnl']:,.0f}")

    # Simulate a stop loss
    engine._update_state_after_close("CLOSE_STOP", -3000.0, EXIT_PRIORITY_PRICE_STOP)
    assert market_engine.state["daily_pnl"] == 2000.0, \
        f"Daily P&L should be 2000, got {market_engine.state['daily_pnl']}"
    assert market_engine.state["consecutive_stops"] == 1, \
        f"Should have 1 consecutive stop, got {market_engine.state['consecutive_stops']}"
    print(f"  After stop: daily_pnl={market_engine.state['daily_pnl']:,.0f} "
          f"consecutive_stops={market_engine.state['consecutive_stops']}")

    # Second stop → should halt
    engine._update_state_after_close("CLOSE_STOP", -3000.0, EXIT_PRIORITY_PRICE_STOP)
    assert market_engine.state["consecutive_stops"] == 2, \
        f"Should have 2 consecutive stops, got {market_engine.state['consecutive_stops']}"
    assert market_engine.state["daily_halted"] == True, \
        "Should be halted after 2 consecutive stops"
    print(f"  After 2nd stop: halted={market_engine.state['daily_halted']}")

    # Reset state
    market_engine.state["daily_pnl"]        = 0.0
    market_engine.state["current_capital"]  = config.starting_capital
    market_engine.state["consecutive_stops"] = 0
    market_engine.state["daily_halted"]     = False

    print("  [OK] State update tests passed")

    # ── Test 7: Paper order executor ─────────────────────────────────────
    print_section("Paper Order Executor Tests")

    paper_exec = PaperOrderExecutor(config, logger)

    # Entry fill
    test_leg = {
        "action": "SELL", "option_type": "call", "strike": 24150.0,
        "exec_price": 22.0, "bid": 21.5, "ask": 22.5,
    }
    fill1 = paper_exec.execute_leg_entry(test_leg, 2, mock_chain)
    print(f"  Paper entry fill: {fill1}")
    assert fill1["status"] == "FILLED", "Paper entry should be FILLED"
    assert fill1["fill_price"] == 22.0, f"Fill price should be exec_price 22.0, got {fill1['fill_price']}"
    assert fill1["order_id"].startswith("PAPER-"), "Order ID should start with PAPER-"

    # Exit fill (buying back a short)
    test_exit_leg = {
        "action": "SELL", "option_type": "call", "strike": 24150.0,
        "entry_price": 22.0,
    }
    fill2 = paper_exec.execute_leg_exit(test_exit_leg, mock_chain, 2)
    print(f"  Paper exit fill: {fill2}")
    assert fill2["status"] == "FILLED", "Paper exit should be FILLED"
    # For SELL leg exit: should use ask price from chain
    expected_exit = mock_chain[24150.0]["call"]["ask"]
    assert abs(fill2["fill_price"] - expected_exit) < 0.01, \
        f"Exit fill should be ask {expected_exit}, got {fill2['fill_price']}"

    print("  [OK] Paper order executor tests passed")

    # ── Test 8: Pre-trade validation ─────────────────────────────────────
    print_section("Pre-Trade Validation Tests")

    # Set up valid state
    market_engine.state["daily_pnl"]       = 0.0
    market_engine.state["current_capital"] = config.starting_capital
    market_engine.state["entry_start"]     = (
        config.trading_window_start.strftime("%H:%M")
        if getattr(config, "trading_window_start", None) is not None
        else "09:30"
    )
    market_engine.state["entry_end"]       = "14:00"
    market_engine.state["hard_exit_time"]  = "15:00"
    market_engine.last_chain               = mock_chain

    # Add required strikes to mock chain with proper data
    for strike in [24150.0, 23850.0, 24300.0, 23700.0]:
        mock_chain[float(strike)] = {
            "call": {
                "bid": 10.0, "ask": 12.0, "ltp": 11.0,
                "delta": 0.20, "oi": 5000,
                "instrument_key": f"NSE_FO|NIFTY{int(strike)}CE",
            },
            "put": {
                "bid": 9.0, "ask": 11.0, "ltp": 10.0,
                "delta": -0.20, "oi": 5000,
                "instrument_key": f"NSE_FO|NIFTY{int(strike)}PE",
            },
        }

    test_params = {
        "final_lots":     2,
        "max_loss_per_lot": 3000.0,
        "total_max_risk": 6000.0,
        "entry_credit":   35.0,
        "legs": [
            {"strike": 24150.0, "option_type": "call", "action": "SELL", "exec_price": 22.0},
            {"strike": 23850.0, "option_type": "put",  "action": "SELL", "exec_price": 20.0},
            {"strike": 24300.0, "option_type": "call", "action": "BUY",  "exec_price": 8.0},
            {"strike": 23700.0, "option_type": "put",  "action": "BUY",  "exec_price": 7.0},
        ],
        "hard_exit_time": "15:00",
    }

    test_signals_ptv = {
        "actual_dte": 0,
        "spot": 24000.0,
        "vix": 11.5,
    }

    go, result = engine.validate_pre_trade(test_params, test_signals_ptv)
    print(f"  Valid params: go={go}")
    if go != "GO":
        print(f"  Reason: {result.get('reason')}")
    # Note: may fail timing check if run outside market hours — that's expected

    # Daily loss limit exceeded
    market_engine.state["daily_pnl"] = -(config.starting_capital * config.max_daily_loss_pct + 1)
    go2, result2 = engine.validate_pre_trade(test_params, test_signals_ptv)
    print(f"  Daily loss exceeded: go={go2} reason={result2.get('reason', '')[:40]}")
    assert go2 == "NO_GO", f"Expected NO_GO for daily loss exceeded, got {go2}"
    assert "daily_loss" in result2.get("reason", ""), \
        f"Expected daily_loss in reason, got {result2.get('reason')}"

    market_engine.state["daily_pnl"] = 0.0  # Reset

    print("  [OK] Pre-trade validation tests passed")

    # ── Test 9: Exit priority names ───────────────────────────────────────
    print_section("Exit Priority Names Tests")

    for priority, name in EXIT_PRIORITY_NAMES.items():
        reason = EXIT_REASON_MAP.get(priority, "UNKNOWN")
        print(f"  Priority {priority}: {name} → {reason}")
        assert name, f"Priority {priority} should have a name"
        assert reason, f"Priority {priority} should have a reason"

    print("  [OK] Exit priority names tests passed")

    # ── Test 10: Hard exit sweep ──────────────────────────────────────────
    print_section("Hard Exit Sweep Test")

    # Should not close anything (no open positions in test DB for today)
    engine.perform_hard_exit_sweep()
    print("  Hard exit sweep ran without error")
    print("  [OK] Hard exit sweep test passed")

    # ── Test 11: v7 close settlement — the fills, not the plan ─────────
    # Reproduces the 2026-09-11 BULL_PUT_SPREAD that exposed the bug: the
    # strategy engine books entry_credit as the PLANNED net credit (gross
    # minus an estimated slippage minus the entry charges in points), and
    # execute_close used to settle against that figure while subtracting the
    # same entry charges again in rupees. The leg rows carry what the fills
    # actually did, so they are the basis now.
    print_section("Close Settlement Tests (v7)")
    import contextlib as _ctxlib11
    import io as _io11

    _pid11 = "selftest-close-v7"
    _lots11 = 2
    _units11 = config.lot_size * _lots11
    db.insert("positions", {
        "position_id": _pid11, "trading_date": today_ist().isoformat(),
        "strategy_name": "BULL_PUT_SPREAD", "strategy_type": "SELL",
        "entry_time": now_ist().isoformat(),
        # planned: 19.05 gross - 0.026 estimated slippage - 0.4436 costs
        "entry_credit": 18.58,
        "gross_credit": 19.05,
        "entry_costs_rupees": 57.67,
        "final_lots": _lots11, "estimated_margin": 15730.0,
        "total_max_risk": 5693.0, "status": "OPEN",
    })
    for _k11, _a11, _px11 in ((23150.0, "SELL", 47.65), (23050.0, "BUY", 28.60)):
        db.insert("position_legs", {
            "position_id": _pid11, "strike": _k11, "option_type": "put",
            "action": _a11, "qty": _units11, "entry_price": _px11,
            "leg_status": "OPEN",
        })

    # The paper executor fills a buy-back at the ask and a sale at the bid,
    # so this chain IS the fill: 40.10 and 24.60, as on 2026-09-11.
    _chain11 = {
        23150.0: {"put": {"bid": 40.00, "ask": 40.10, "ltp": 40.05,
                          "delta": -0.30}},
        23050.0: {"put": {"bid": 24.60, "ask": 24.70, "ltp": 24.65,
                          "delta": -0.22}},
    }
    _saved_chain11 = market_engine.last_chain
    market_engine.last_chain = _chain11

    _pos11 = db.query_one(
        "SELECT * FROM positions WHERE position_id=?", (_pid11,))
    _legs11 = engine._get_position_legs(_pid11)

    # (a) the realised credit is the fills, and it is not the planned figure
    _rc11, _basis11 = realised_entry_credit(_pos11, _legs11)
    print(f"  entry credit: planned {float(_pos11['entry_credit']):.3f} pts, "
          f"realised {_rc11:.3f} pts (basis={_basis11})")
    assert _basis11 == "fills", \
        f"expected the fills to be the basis, got {_basis11}"
    assert abs(_rc11 - (47.65 - 28.60)) < 1e-9, \
        f"realised credit should be 19.05, got {_rc11}"
    assert abs(_rc11 - float(_pos11["entry_credit"])) > 0.01, \
        "this test is pointless if the planned and realised credit agree"

    # (b) exit charges land on the leg SOLD at exit, not on the buy-back
    _exit_costs11 = engine._compute_transaction_costs(
        [{"action": "SELL", "exit_price": 40.10},
         {"action": "BUY",  "exit_price": 24.60}], _lots11, "EXIT")
    _expect_stt11 = 24.60 * _units11 * config.stt_options_sell
    print(f"  exit STT: Rs{_exit_costs11['breakdown']['stt']:.2f} "
          f"(due Rs{_expect_stt11:.2f}, on the leg sold at exit)")
    assert abs(_exit_costs11["breakdown"]["stt"] - _expect_stt11) < 0.01, \
        f"exit STT should be {_expect_stt11:.2f}, got " \
        f"{_exit_costs11['breakdown']['stt']:.2f}"
    # ...and the entry side is untouched by the exit-side fix
    _entry_costs11 = engine._compute_transaction_costs(
        [{"action": "SELL", "exec_price": 47.65},
         {"action": "BUY",  "exec_price": 28.60}], _lots11, "ENTRY")
    assert abs(_entry_costs11["breakdown"]["stt"]
               - 47.65 * _units11 * config.stt_options_sell) < 0.01, \
        "entry STT must still be charged on the leg sold at entry"

    # (c) close through the real path and read the book back
    _state11 = dict(market_engine.state)
    try:
        engine.execute_close(
            _pos11, "CLOSE_TARGET", EXIT_PRIORITY_TIME_TARGET, {})
    finally:
        market_engine.last_chain = _saved_chain11

    _row11 = db.query_one(
        "SELECT * FROM positions WHERE position_id=?", (_pid11,))
    _expect_gross11 = ((47.65 - 28.60) - (40.10 - 24.60)) * _units11
    _expect_net11 = _expect_gross11 - 57.67 - float(_row11["exit_costs_rupees"])
    # What the pre-v7 code booked for the very same trade: it settled on the
    # PLANNED credit and charged the exit STT/stamp on the entry-side legs
    # (the old call passed no side, so the entry rules applied at exit too).
    _old_exit_costs11 = engine._compute_transaction_costs(
        [{"action": "SELL", "exit_price": 40.10},
         {"action": "BUY",  "exit_price": 24.60}],
        _lots11, "ENTRY")["total_rupees"]
    _old_net11 = (18.58 - 15.50) * _units11 - 57.67 - _old_exit_costs11
    print(f"  gross P&L: Rs{float(_row11['gross_pnl_rupees']):,.2f} "
          f"(the fills say Rs{_expect_gross11:,.2f}; the planned credit "
          f"would have said Rs{(18.58 - 15.50) * _units11:,.2f})")
    print(f"  net P&L:   Rs{float(_row11['net_pnl_rupees']):,.2f} "
          f"(pre-v7 booked Rs{_old_net11:,.2f} for this trade), charges "
          f"Rs{57.67 + float(_row11['exit_costs_rupees']):,.2f}")
    assert _row11["status"] == "CLOSED", "position not closed"
    assert abs(float(_row11["exit_premium"]) - 15.50) < 1e-9, \
        f"exit premium should be 15.50, got {_row11['exit_premium']}"
    assert abs(float(_row11["gross_pnl_rupees"]) - _expect_gross11) < 0.01, \
        f"gross P&L must settle on the fills: {_expect_gross11:.2f}"
    assert abs(float(_row11["net_pnl_rupees"]) - _expect_net11) < 0.01, \
        "net P&L is not gross minus the charges actually booked"
    assert abs(float(_row11["entry_credit_realised"]) - 19.05) < 1e-9, \
        "entry_credit_realised not persisted"
    assert abs(float(_row11["net_pnl_rupees"]) - _old_net11) > 1.0, \
        "still settling on the planned credit and the wrong exit leg"

    _exit_row11 = db.query_one(
        "SELECT * FROM trade_exits WHERE position_id=?", (_pid11,))
    # v7: this row used never to exist. execute_close() writes exit_adx and
    # exit_vwap_dist, no schema declared them, the INSERT raised, and the
    # warning was swallowed - so the whole exit audit table stayed empty
    # (2026-09-11 book: 2 CLOSED positions, 0 trade_exits rows).
    assert _exit_row11 is not None, (
        "trade_exits row missing - the exit INSERT is failing again; check "
        "that every column execute_close() writes is declared in core.py")
    for _col11 in ("exit_adx", "exit_vwap_dist", "exit_priority",
                   "exit_priority_name", "exit_slippage"):
        assert _col11 in _exit_row11.keys(), \
            f"trade_exits is missing the {_col11} column"
    assert abs(float(_exit_row11["gross_pnl_pts"]) - 3.55) < 1e-9, \
        f"trade_exits.gross_pnl_pts should be 3.55, got " \
        f"{_exit_row11['gross_pnl_pts']}"
    assert abs(float(_exit_row11["net_pnl_rupees"])
               - float(_row11["net_pnl_rupees"])) < 0.01, \
        "trade_exits and positions disagree on what the trade made"
    assert _exit_row11["exit_priority_name"] == "TIME_TARGET", \
        f"exit priority name wrong: {_exit_row11['exit_priority_name']!r}"
    _legs_back11 = json.loads(_exit_row11["exit_legs_json"] or "[]")
    assert len(_legs_back11) == 2, "both exit legs must be in exit_legs_json"
    assert all(_l.get("exit_price") and _l.get("quoted_mid_at_exit")
               for _l in _legs_back11), \
        "exit legs must carry the fill and the quoted mid it was taken against"
    # v7: exit_slippage was 0.0 on every close the system ever made, because
    # the quoted mid never reached the audit dict the sum is built from. Both
    # legs here fill one tick away from the mid, so it must now be measured.
    _expect_slip11 = sum(
        abs(float(_l["exit_price"]) - float(_l["quoted_mid_at_exit"]))
        for _l in _legs_back11)
    assert _expect_slip11 > 0, "the test chain should not fill exactly on the mid"
    assert abs(float(_exit_row11["exit_slippage"]) - _expect_slip11) < 0.01, \
        f"exit_slippage should be {_expect_slip11:.3f}, got " \
        f"{_exit_row11['exit_slippage']}"
    print(f"  exit slippage measured: {_expect_slip11:.3f} pts "
          f"(booked {float(_exit_row11['exit_slippage']):.3f}; pre-v7 always 0.000)")
    print(f"  trade_exits row written: gross {float(_exit_row11['gross_pnl_pts']):.2f}pts "
          f"net Rs{float(_exit_row11['net_pnl_rupees']):,.2f} "
          f"({_exit_row11['result']})")

    # (d) and the console block reports the same money
    _rep11 = TradeConsoleReporter(db, config, logger, source="SELFTEST")
    _buf11 = _io11.StringIO()
    with _ctxlib11.redirect_stdout(_buf11):
        _n11 = _rep11.report_cycle(
            trading_date=today_ist().isoformat(), chain={}, as_of=now_ist())
    _text11 = _buf11.getvalue()
    assert _n11 == 1, f"expected 1 trade block, got {_n11}"
    for _frag11 in (
        "Trade-1", "Strategy: BULL_PUT_SPREAD",
        "Sold: 2 lot of PE with premium: 47.65 at strike: 23150",
        "Bought: 2 lot of PE with premium: 28.60 at strike: 23050",
        "Closed - CLOSE_TARGET", "Position Status: Close",
        f"Rs {float(_row11['net_pnl_rupees']):+,.2f} realised",
    ):
        assert _frag11 in _text11, f"trade block is missing {_frag11!r}"
    assert "the book says" not in _text11, \
        "the block and the book must agree on a freshly closed trade"

    market_engine.state.clear()
    market_engine.state.update(_state11)
    print("  [OK] Close settlement tests passed (v7)")

    db.close()
    print_section("EXECUTION ENGINE SELF-TEST COMPLETE", char="#")
    print("  All tests passed")
    print(f"  Database: {db.db_path}")
    print()


if __name__ == "__main__":
    _self_test()
