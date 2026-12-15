#!/usr/bin/env python
"""
checkall.py - one-stop, READ-ONLY troubleshooting report for the NIFTY engine.

Run it whenever something looks wrong: the engine did not start, the log has
errors, trades were refused, the VPN changed the IP, a backtest refused to run,
or you just want to know "is everything OK for tomorrow?".

    python checkall.py                    full report for today
    python checkall.py --date 2026-12-08  look at a past session (logs + DB)
    python checkall.py --offline          skip internet / broker checks
    python checkall.py --deep             also slow checks (all day files,
                                          backtest data audit)
    python checkall.py --selftest         also run every module's self-test
                                          (what verify_all.py used to do)
    python checkall.py --only logs,db     run only some sections
    python checkall.py --explain "text"   explain one log/error line

Sections: setup, calendar, scheduler, broker, logs, db, shards, backtest,
selftest.

WHAT IT NEVER DOES
  * It changes nothing. Databases are opened read-only, no file is written
    (not even .pyc), no setting is edited, no process is started or stopped,
    no order is placed. Every problem is reported with what it means and what
    YOU can do about it; fixing is left to you.
  * The broker section only READS from Upstox (profile, funds, today's
    orders, positions) with the token in env.txt. The token is never printed.
  * --selftest is the one exception to "writes nothing": the module
    self-tests create scratch databases in the temp folder and write test
    lines into the live audit log. Run it after market hours.

Exit code: 0 = all OK, 1 = warnings only, 2 = at least one failure.
"""
import sys

sys.dont_write_bytecode = True          # no __pycache__ writes from imports

import argparse
import contextlib
import io
import json
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import time
import traceback
from collections import Counter, defaultdict
from datetime import date, datetime, time as dtime, timedelta, timezone
from pathlib import Path

try:
    sys.stdout.reconfigure(errors="replace")
    sys.stderr.reconfigure(errors="replace")
except Exception:
    pass

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE))
IST_TZ = timezone(timedelta(hours=5, minutes=30))
PY = sys.executable

ENGINE_MODULES = [
    "core.py", "data_engine.py", "regime_engine.py", "strategy_engine.py",
    "execution_engine.py", "calibration_engine.py", "backtest_engine.py",
    "telegram_reporter.py", "bot_controller.py", "split_db_per_day.py",
    "tape_state_engine.py", "session_trend.py", "readings_board.py",
    "upstox_token.py", "main.py", "Misc/clean-db.py",
]
# Module self-tests (from verify_all.py). main.py is deliberately absent:
# running it starts the live loop.
SELF_TESTS = [
    ("core.py",               ["core.py"],                      120),
    ("data_engine.py",        ["data_engine.py"],               120),
    ("regime_engine.py",      ["regime_engine.py"],             120),
    ("execution_engine.py",   ["execution_engine.py"],          120),
    ("strategy_engine.py",    ["strategy_engine.py"],           300),
    ("calibration_engine.py", ["calibration_engine.py"],        120),
    ("backtest_engine.py",    ["backtest_engine.py", "--test"], 120),
    ("telegram_reporter.py",  ["telegram_reporter.py", "--test"], 120),
]
ENGINE_TASK = "NiftyAlgo-Daily830Interactive"
BOT_TASK = "TelegramAlgoBot"
VPN_ADAPTER_RE = re.compile(
    r"protun|proton|wireguard|\bwg\d*|openvpn|\btap\b|tap-|\btun\b|tun\d|"
    r"nordlynx|nordvpn|expressvpn|surfshark|mullvad|windscribe|vpn",
    re.IGNORECASE,
)
LOG_LINE_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2}) (\d{2}:\d{2}:\d{2}),?\d* \| (\w+)\s*\| ([^|]*)\| (.*)$"
)
UNRESOLVED_DISPATCH = ("DISPATCHED", "UNRESOLVED", "PLACED", "BROKER_FILLED_UNBOOKED")


# ═══════════════════════════════════════════════════════════════════════════
#  KNOWLEDGE BASE: log / error text -> meaning + what to do
#  Built from the messages this engine actually writes. Order matters: the
#  first pattern that matches a line wins.
# ═══════════════════════════════════════════════════════════════════════════
KB = [
    # ── broker access ─────────────────────────────────────────────────────
    (r"UDAPI1154|static IP restrictions|static_ip_mismatch",
     "fail", "Orders blocked: request came from the wrong IP (VPN?)",
     "Upstox accepts orders only from the static IP registered on your app. "
     "Market data still works, so the engine looks healthy but every order "
     "is refused. The log line shows the registered IP and the IP the order "
     "came from. A VPN (Proton 'ProTUN' caused this on 11-27..12-08) or an "
     "ISP/IP change is the usual cause.",
     "Disconnect the VPN (or exclude this server's traffic), check the public "
     "IP shown in the BROKER section matches the registered one, and if your "
     "ISP really changed the IP, update the static IP in the Upstox developer "
     "console. The engine re-checks the route itself and resumes entries."),
    (r"Invalid token|token is invalid|access token is invalid|UDAPI100050|"
     r"token validation FAILED|UPSTOX_ACCESS_TOKEN not set",
     "fail", "Upstox access token missing, expired or invalid",
     "Upstox tokens expire every day around 03:30 IST. The 08:00 launcher "
     "runs upstox_token.py first; if that failed or was skipped, main.py "
     "refuses to start (or calls fail with 401).",
     "Run:  python upstox_token.py   then start the engine again. If token "
     "generation itself fails, check UPSTOX_API_KEY / SECRET / REDIRECT_URI "
     "and the login details used by upstox_token.py."),
    (r"HTTP 429|rate.?limit|Too Many Requests",
     "warn", "Broker rate limit hit",
     "Too many API calls in a short time; Upstox answered 429.",
     "Usually transient. If it repeats, make sure only ONE main.py is "
     "running (SCHEDULER section) and no other script polls the API."),
    (r"Read timed out|Connection aborted|ConnectionError|Max retries exceeded|"
     r"NameResolutionError|getaddrinfo failed|ConnectTimeout|"
     r"RemoteDisconnected|SSLError|10054|10060",
     "warn", "Network problem talking to Upstox",
     "A request to api.upstox.com timed out or the connection dropped.",
     "Check internet/VPN on the server. Single occurrences are retried by "
     "the engine; many in a row mean the server's network is down."),
    # ── orders ────────────────────────────────────────────────────────────
    (r"EXIT EXECUTION FAILED|MANUAL INTERVENTION",
     "fail", "An EXIT order failed - position may still be open at the broker",
     "The engine tried to close a position and the broker refused or the "
     "order did not complete.",
     "Open the Upstox app NOW and check positions. Square off manually if "
     "anything is still open. The BROKER section lists today's rejected "
     "orders with the broker's reason."),
    (r"terminated as 'rejected'|order .* rejected",
     "fail", "Broker REJECTED an order",
     "The engine's log only says 'rejected'; the reason is in the broker's "
     "order book. Common reasons: wrong IP (VPN), not enough funds/margin, "
     "price outside the allowed band, quantity not a multiple of the lot "
     "size, or the contract is not tradeable.",
     "See 'Rejected orders today' in the BROKER section (needs network), or "
     "Upstox app > Orders > the rejected order > reason."),
    (r"long_funds_insufficient|broker available margin|insufficient funds|"
     r"RMS|margin shortfall|Insufficient",
     "warn", "Not enough funds / margin for the planned trade",
     "The account's available margin is below what the trade needs, so the "
     "entry was skipped or the broker refused it.",
     "Add funds, or lower capital/lots in env.txt. LONG_FUNDS_FIT lines mean "
     "the engine already shrank the lot count to fit."),
    (r"LONG_FUNDS_FIT",
     "info", "Lots reduced to fit available funds",
     "The engine cut the number of lots so the order fits the available "
     "margin.", "Nothing unless you expected the full size; add funds."),
    (r"LOT SIZE CHANGED|Entry refused: broker lot size|LOT SIZE:",
     "warn", "NIFTY lot size changed at the broker",
     "Upstox lists a different lot size for the traded series than "
     "NIFTY_LOT_SIZE. The engine adopts the broker's size automatically "
     "once no position is open, and refuses entries until then.",
     "Update NIFTY_LOT_SIZE in env.txt to the new size when convenient."),
    (r"unresolved dispatch tag .* never reached the broker",
     "info", "Order ledger cleanup (harmless)",
     "At startup the engine found an order record from an earlier run that "
     "never reached the broker; nothing needed undoing.",
     "Nothing to do."),
    (r"still open after SQUARE_OFF_DEADLINE|watchdog flatten",
     "fail", "Positions still open after the square-off deadline",
     "The engine had to force-close positions late; the broker's own 15:20 "
     "auto square-off may have closed them at a bad price.",
     "Check the Upstox app that the account is flat and compare P&L."),
    (r"healed BROKER_ALREADY_FLAT|LEGS_ALREADY_FLAT|healing local book",
     "warn", "Local book corrected to match the broker",
     "The engine's database said a position was open but the broker had "
     "none, so the local record was closed. Exit prices may be estimates.",
     "Compare that trade's P&L with the Upstox P&L statement."),
    # ── engine health ─────────────────────────────────────────────────────
    (r"WATCHDOG: stale .* book is flat",
     "info", "Watchdog note after force-exit time (harmless when flat)",
     "After the forced exit time the watchdog saw a quiet loop but no open "
     "positions, so it did nothing.", "Nothing to do."),
    (r"WATCHDOG: no completed trading cycle|cycle in progress stuck|treating as hung",
     "fail", "Engine loop stalled / hung",
     "The trading loop stopped completing cycles (slow network, slow DB, or "
     "a hang). New entries are blocked while this lasts.",
     "Check network errors and 'Main loop iteration took' lines near the same "
     "time, WAL size in the DB section, and free disk. Restart the engine if "
     "it never recovers."),
    (r"Main loop iteration took|CYCLE_SLOW",
     "warn", "Slow engine cycles",
     "A cycle took much longer than normal (feed_stale=True means market data "
     "was late).",
     "Occasional is fine. Many in a row: check internet, CPU/disk load, and "
     "the WAL size (DB section)."),
    (r"FATAL ERROR in main loop|Traceback \(most recent call last\)",
     "fail", "Engine crashed with a Python error",
     "Code raised an exception the loop could not handle.",
     "Read the traceback lines printed under 'Last traceback'. The last line "
     "names the error and the file/line. Restart after fixing."),
    (r"Stop request file found",
     "info", "Engine stopped by a stop request (/stop or algo.stop file)",
     "Someone asked the engine to flatten and exit.", "Nothing, if intended."),
    (r"NOT STARTING:|Non-trading day",
     "info", "Engine refused to run on a non-trading day",
     "Today is a weekend or listed in nse_holidays.json.",
     "If the market is actually open today, remove today's date from "
     "nse_holidays.json and start again."),
    (r"daily_halted|2_consecutive_stops_halt|risk_halt|DAILY HALT|daily loss cap",
     "warn", "Trading halted for the day by a risk rule",
     "A loss limit or consecutive-stop rule stopped new entries for today.",
     "By design. It resets next session."),
    (r"ABORT: VIX|Real VIX spike",
     "info", "Day aborted by the VIX safety rule",
     "VIX was too high or spiked, so the engine stood aside by design.",
     "Nothing to do."),
    (r"LIVE TRADING mode",
     "info", "Engine started in LIVE mode (real orders)",
     "Printed at every start when PAPER_TRADE_MODE=false.", "Nothing, if intended."),
    (r"Core self-test|self-test",
     "info", "A module self-test wrote this line (harmless)",
     "checkall --selftest (or the old verify_all.py) runs module self-tests that log "
     "into the same audit log. Neighbouring test lines (e.g. a 2026-09-08 expiry) are "
     "test data, not the live engine.", "Nothing to do."),
    (r"Expiry-day active series .* forcing re-discovery",
     "info", "Expiry day: engine re-checked which series to trade",
     "On expiry day the cached series was not today's, so it asked the broker again.",
     "Nothing to do."),
    # ── data quality ──────────────────────────────────────────────────────
    (r"Straddle ROC alert",
     "info", "ATM straddle price moved fast",
     "Informational alert: option premiums rose/fell quickly (volatility pickup).",
     "Nothing to do."),
    (r"Parkinson RV spike|realised vol .* floor|VRP spike|VRP=.*limit",
     "info", "Bad market-data candle ignored",
     "A suspicious value was replaced with the previous good value.",
     "Nothing, unless it appears all day (then the data feed is broken)."),
    (r"only \d+ strikes|chain may be stale|Failed to fetch option chain",
     "warn", "Option chain data incomplete or stale",
     "The option chain from Upstox had too few strikes or old prices.",
     "Usually transient. If constant: check network/token and the BROKER "
     "section."),
    (r"Failed to discover active expiry",
     "fail", "Could not find the expiry to trade",
     "The option-contracts call failed, so the engine does not know which "
     "series to trade.", "Check token and network (BROKER section)."),
    (r"DTE INTEGRITY",
     "warn", "Broker expiry/DTE disagrees with the holiday calendar",
     "nse_holidays.json does not match the expiry Upstox lists (often a "
     "missing or wrong holiday).",
     "Correct nse_holidays.json from the official NSE holiday circular."),
    (r"CALENDAR COVERAGE",
     "warn", "Holiday or event calendar runs out soon",
     "nse_holidays.json / high_impact_events.json do not cover the coming "
     "weeks.", "Add the missing dates (see CALENDAR section)."),
    (r"Session state integrity: (saved )?current_capital",
     "info", "Capital reset at startup, then carried forward (harmless)",
     "Seen on mid-day restarts when capital is below STARTING_CAPITAL. The "
     "engine first resets to STARTING_CAPITAL, then the 'Capital carried "
     "forward' line right after sets the real figure from the last daily "
     "summary.",
     "Nothing, if a 'Capital carried forward' line follows with the expected "
     "amount. If it does not, check daily_summary in the DB section."),
    # ── database ──────────────────────────────────────────────────────────
    (r"database is locked|SQLITE_BUSY",
     "fail", "Database locked by another program",
     "Another process (a backtest, split, DB browser, a second main.py) held "
     "the database while the engine needed to write.",
     "Close DB browsers / extra scripts during market hours. See running "
     "processes in the SCHEDULER section."),
    (r"malformed|disk I/O error|database disk image|file is not a database",
     "fail", "Database file damaged or unreadable",
     "SQLite reports corruption or a disk error.",
     "Stop the engine, copy the data folder somewhere safe, and restore "
     "from the Google Drive backup (Misc/restore_primary_db.py helps). Do "
     "not keep trading on a damaged DB."),
    (r"PENDING_ENTRY insert failed|refusing to place orders",
     "fail", "Engine could not write to its database, so it placed no order",
     "The write that must happen before any order failed.",
     "Check disk space and DB lock (DB section)."),
    # ── backtest ──────────────────────────────────────────────────────────
    (r"REFUSING TO REPLAY",
     "fail", "Backtest refused: inputs are not live-faithful",
     "A day is missing yesterday's VIX / close or the live DB is missing, so "
     "the replay would not match what live would do.",
     "Re-split the day (python split_db_per_day.py --dates YYYY-MM-DD), check "
     "DB_PATH in env.txt, or run with --allow-unfaithful only for research."),
    (r"NOT LIVE-FAITHFUL|no previous-session candle|gap detection DISABLED",
     "warn", "Backtest day missing previous-day data",
     "Gap detection is off for that day, so results can differ from live.",
     "Re-split that day with split_db_per_day.py."),
    (r"fingerprint mismatch",
     "fail", "Day file does not match the live database",
     "The per-day file is out of date or was built from different data.",
     "Rebuild it: python split_db_per_day.py --dates YYYY-MM-DD"),
    (r"only \d+ snapshots .* skipped",
     "warn", "Backtest skipped a day with too little data", "",
     "Check that day's file in the SHARDS section."),
]
KB_COMPILED = [(re.compile(p, re.IGNORECASE), sev, title, why, fix)
               for (p, sev, title, why, fix) in KB]


def kb_lookup(text: str):
    for rx, sev, title, why, fix in KB_COMPILED:
        if rx.search(text or ""):
            return sev, title, why, fix
    return None


# ═══════════════════════════════════════════════════════════════════════════
#  REPORTING
# ═══════════════════════════════════════════════════════════════════════════
class Report:
    TAGS = {"ok": "[ OK ]", "info": "[INFO]", "warn": "[WARN]", "fail": "[FAIL]"}

    def __init__(self, verbose: bool = False):
        self.findings = []      # (severity, section, title, why, fix)
        self.section = ""
        self.verbose = verbose

    def head(self, title: str):
        self.section = title
        print()
        print("=" * 78)
        print(f" {title}")
        print("=" * 78)

    def sub(self, title: str):
        print(f"\n  -- {title}")

    def _emit(self, sev, title, detail="", why="", fix=""):
        line = f"  {self.TAGS[sev]} {title}"
        if detail:
            line += f"  :  {detail}"
        print(line)
        if sev in ("warn", "fail"):
            if why:
                print(f"         why : {why}")
            if fix:
                print(f"         do  : {fix}")
            self.findings.append((sev, self.section, title, detail, fix))

    def ok(self, t, d=""):
        self._emit("ok", t, d)

    def info(self, t, d=""):
        self._emit("info", t, d)

    def warn(self, t, d="", why="", fix=""):
        self._emit("warn", t, d, why, fix)

    def fail(self, t, d="", why="", fix=""):
        self._emit("fail", t, d, why, fix)

    def check(self, cond, t, d="", why="", fix="", level="fail"):
        if cond:
            self.ok(t, d)
        else:
            (self.fail if level == "fail" else self.warn)(t, d, why, fix)
        return bool(cond)

    def text(self, s: str, indent: int = 9):
        for ln in str(s).splitlines():
            print(" " * indent + ln)


def short(s, n=160) -> str:
    s = " ".join(str(s).split())
    return s if len(s) <= n else s[: n - 3] + "..."


def human_bytes(n) -> str:
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:,.1f} {unit}" if unit != "B" else f"{int(n)} B"
        n /= 1024
    return f"{n:.1f} TB"


def ago(seconds: float) -> str:
    s = int(max(0, seconds))
    if s < 90:
        return f"{s}s ago"
    if s < 5400:
        return f"{s // 60} min ago"
    if s < 172800:
        return f"{s / 3600:.1f} h ago"
    return f"{s / 86400:.1f} days ago"


def now_ist() -> datetime:
    return datetime.now(IST_TZ)


def read_env_file(path: Path) -> dict:
    """Parse env.txt without core (never writes, never prints values)."""
    out = {}
    try:
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            v = v.strip()
            if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
                v = v[1:-1]
            out[k.strip()] = v
    except OSError:
        pass
    return out


def ro_connect(path: Path, timeout: float = 5.0) -> sqlite3.Connection:
    con = sqlite3.connect(
        f"file:{Path(path).resolve().as_posix()}?mode=ro", uri=True,
        timeout=timeout,
    )
    con.row_factory = sqlite3.Row
    try:
        con.execute("PRAGMA query_only=1")
    except sqlite3.Error:
        pass
    return con


def q(con, sql, params=()):
    return [dict(r) for r in con.execute(sql, params).fetchall()]


def q1(con, sql, params=()):
    r = con.execute(sql, params).fetchone()
    return dict(r) if r is not None else None


def table_exists(con, name) -> bool:
    return q1(con, "SELECT 1 AS x FROM sqlite_master WHERE type='table' AND name=?",
              (name,)) is not None


def run_cmd(args, timeout=30):
    """Run a read-only system command; returns (rc, stdout)."""
    try:
        r = subprocess.run(args, capture_output=True, text=True, timeout=timeout,
                           encoding="utf-8", errors="replace", cwd=str(BASE))
        return r.returncode, (r.stdout or "") + (r.stderr or "")
    except Exception as e:
        return -1, f"{type(e).__name__}: {e}"


# ═══════════════════════════════════════════════════════════════════════════
#  CONTEXT (shared facts collected once)
# ═══════════════════════════════════════════════════════════════════════════
class Ctx:
    def __init__(self, args):
        self.args = args
        self.today = now_ist().date()
        self.day = date.fromisoformat(args.date) if args.date else self.today
        self.is_today = self.day == self.today
        self.env = read_env_file(BASE / "env.txt")
        self.core = None
        self.core_error = ""
        self.cfg = None
        self.cfg_error = ""
        self.cfg_messages = ""
        self.trading_day = None          # bool or None if unknown
        self.closed_reason = ""
        self.procs = {}                  # role -> list of psutil procs
        self.log_lines = []              # parsed lines of self.day
        self.db_path = BASE / "data" / "nifty_algo_v3.db"
        self.log_dir = BASE / "logs"
        self.registered_ip = ""

    # core is imported lazily and defensively: a syntax error in core.py must
    # not stop the rest of the report.
    def load_core(self):
        if self.core is not None or self.core_error:
            return self.core
        try:
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                import core  # noqa
            self.core = core
        except Exception as e:
            self.core_error = f"{type(e).__name__}: {e}"
        return self.core

    def load_cfg(self):
        if self.cfg is not None or self.cfg_error:
            return self.cfg
        if not (BASE / "env.txt").exists():
            self.cfg_error = "env.txt missing"      # load_config would create it
            return None
        core = self.load_core()
        if core is None:
            self.cfg_error = f"core.py does not import ({self.core_error})"
            return None
        try:
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                self.cfg = core.load_config()
            self.cfg_messages = buf.getvalue()
            self.db_path = Path(self.cfg.db_path)
            if not self.db_path.is_absolute():
                self.db_path = BASE / self.db_path
            self.log_dir = Path(self.cfg.log_dir)
            if not self.log_dir.is_absolute():
                self.log_dir = BASE / self.log_dir
        except Exception as e:
            self.cfg_error = f"{type(e).__name__}: {e}"
        return self.cfg


def market_phase(t: dtime) -> str:
    if t < dtime(8, 0):
        return "early"
    if t < dtime(9, 15):
        return "pre-open"
    if t <= dtime(15, 30):
        return "market"
    if t <= dtime(15, 45):
        return "closing"
    return "after"


# ═══════════════════════════════════════════════════════════════════════════
#  1. SETUP: python, packages, files, compile, env.txt, config rules
#     (includes verify_all.py's static pre-flight)
# ═══════════════════════════════════════════════════════════════════════════
def sec_setup(R: Report, C: Ctx):
    R.head("1. SETUP  (python, packages, code, env.txt, config rules)")
    R.info("Python", f"{sys.version.split()[0]}  {PY}")
    R.check(sys.version_info >= (3, 10), "Python 3.10 or newer",
            sys.version.split()[0], fix="Install Python 3.13 (the one the launcher uses).")

    R.sub("packages")
    for mod, why in (("requests", "broker API calls"), ("psutil", "process checks"),
                     ("pandas", "indicators"), ("numpy", "maths"),
                     ("telegram", "Telegram bot (python-telegram-bot)")):
        try:
            __import__(mod)
            R.ok(f"import {mod}", why)
        except Exception as e:
            R.fail(f"import {mod}", short(e, 80), why=f"needed for {why}",
                   fix=f"pip install {'python-telegram-bot' if mod == 'telegram' else mod}")

    R.sub("engine files compile (no file is written)")
    for mod in ENGINE_MODULES:
        p = BASE / mod
        if not p.exists():
            if mod in ("main.py", "core.py", "data_engine.py", "execution_engine.py",
                       "strategy_engine.py", "regime_engine.py"):
                R.fail(f"{mod} present", "file missing", fix="Restore it from git: git checkout -- " + mod)
            continue
        try:
            compile(p.read_text(encoding="utf-8"), str(p), "exec")
            if C.args.verbose:
                R.ok(f"compile {mod}")
        except SyntaxError as e:
            R.fail(f"compile {mod}", f"line {e.lineno}: {e.msg}",
                   why="A syntax error stops the engine from starting at all.",
                   fix=f"Fix line {e.lineno} of {mod}, or undo the change (git diff {mod}).")
        except Exception as e:
            R.fail(f"compile {mod}", short(e, 100))
    if not C.args.verbose:
        R.ok("all present engine files compile" if not any(
            f[0] == "fail" and f[2].startswith("compile") for f in R.findings) else
            "compile check done (see failures above)")

    core = C.load_core()
    if core is None:
        R.fail("import core.py", C.core_error,
               why="Almost everything depends on core.py.",
               fix="Fix the error shown (file and line are in the message).")
    else:
        R.ok("import core.py")

    R.sub("calendar / data files")
    for fname in ("nse_holidays.json", "high_impact_events.json"):
        p = BASE / fname
        if not p.exists():
            R.fail(f"{fname} present", "missing",
                   why="Without it every weekday looks tradeable / no event days.",
                   fix=f"Restore it: git checkout -- {fname}")
            continue
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            years = sorted({str(k)[:4] for k in data})
            yr = str(C.today.year)
            R.check(yr in years, f"{fname} parses and covers {yr}",
                    f"{len(data)} entries, years {years[0] if years else '-'}-{years[-1] if years else '-'}",
                    fix=f"Add {yr} dates to {fname}.")
        except Exception as e:
            R.fail(f"{fname} is valid JSON", short(e, 100),
                   why="A broken file is treated as empty: holidays/events vanish.",
                   fix="Fix the JSON syntax (missing comma/quote) or git checkout the file.")

    R.sub("env.txt")
    envp = BASE / "env.txt"
    if not envp.exists():
        R.fail("env.txt present", "missing",
               why="Holds the broker keys and all settings; nothing runs without it.",
               fix="Restore env.txt from your backup (it is not in git).")
    else:
        e = C.env
        # upstox_token.py accepts either name of each credential pair.
        for names, need in ((("UPSTOX_CLIENT_ID", "UPSTOX_API_KEY"), "fail"),
                            (("UPSTOX_CLIENT_SECRET", "UPSTOX_API_SECRET"), "fail"),
                            (("UPSTOX_REDIRECT_URI",), "fail"),
                            (("UPSTOX_ACCESS_TOKEN",), "fail"),
                            (("UPSTOX_USERNAME",), "warn"), (("UPSTOX_PASSWORD",), "warn"),
                            (("UPSTOX_PIN_CODE",), "warn"), (("UPSTOX_TOTP_SECRET",), "warn")):
            have = [k for k in names if e.get(k)]
            R.check(bool(have), " or ".join(names) + " set", "(value not shown)",
                    why="" if need == "fail" else "Needed by upstox_token.py for the automatic "
                                                   "08:00 login.",
                    fix=f"Add {names[0]}=... to env.txt.", level=need)
        mode = str(e.get("PAPER_TRADE_MODE", "true")).lower()
        R.info("PAPER_TRADE_MODE", f"{mode}  ->  "
               + ("PAPER (no real orders)" if mode in ("1", "true", "yes") else "LIVE: REAL ORDERS"))
        for k in ("NIFTY_LOT_SIZE", "STARTING_CAPITAL", "DB_PATH", "LOG_DIR",
                  "UPSTOX_STATIC_IP"):
            if e.get(k):
                R.info(k, e.get(k))
        dup = [k for k, n in Counter(
            ln.split("=", 1)[0].strip() for ln in envp.read_text(encoding="utf-8", errors="replace").splitlines()
            if "=" in ln and not ln.strip().startswith("#")).items() if n > 1]
        if dup:
            R.warn("duplicate keys in env.txt", ", ".join(dup[:8]),
                   why="Only one value is used; the other is silently ignored.",
                   fix="Keep one line per key.")

    R.sub("configuration rules (from verify_all.py)")
    cfg = C.load_cfg()
    if cfg is None:
        R.fail("load_config()", C.cfg_error, fix="Fix env.txt / core.py as the message says.")
        return
    R.ok("load_config()")
    for ln in C.cfg_messages.splitlines():
        if ln.strip():
            R.warn("config loader message", short(ln, 150),
                   fix="Correct that value in env.txt.")

    def hm(x):
        return x.strftime("%H:%M") if hasattr(x, "strftime") else str(x)

    hx = getattr(cfg, "hard_exit_time", None)
    so = getattr(cfg, "square_off_deadline", None)
    R.check(hx is not None, "hard_exit_time set", hm(hx) if hx else "")
    R.check(so is not None, "square_off_deadline set", hm(so) if so else "")
    if hx and so:
        R.check(hx <= so, "hard exit <= watchdog deadline", f"{hm(hx)} vs {hm(so)}",
                why="Positions must be flat before the watchdog forces them.",
                fix="Set HARD_EXIT_TIME earlier than SQUARE_OFF_DEADLINE.")
        R.check(so < dtime(15, 20), "watchdog before broker's 15:20 auto square-off",
                hm(so), why="After 15:20 the broker, not the engine, picks the exit price.",
                fix="Set SQUARE_OFF_DEADLINE before 15:20.")
    R.check(int(getattr(cfg, "lot_size", 0) or 0) > 0, "lot_size positive",
            str(getattr(cfg, "lot_size", None)))
    R.check(float(getattr(cfg, "starting_capital", 0) or 0) > 0, "starting_capital positive",
            f"{float(getattr(cfg, 'starting_capital', 0) or 0):,.0f}")
    R.check(0 < float(getattr(cfg, "max_daily_loss_pct", 0) or 0) <= 1.0,
            "max_daily_loss_pct in (0, 1]", str(getattr(cfg, "max_daily_loss_pct", None)))
    src = ""
    for mod in ("strategy_engine.py", "regime_engine.py", "execution_engine.py", "data_engine.py"):
        try:
            src += (BASE / mod).read_text(encoding="utf-8")
        except Exception:
            pass
    R.check(bool(re.search(r"\bmax_dte_tradeable\b", src)),
            "config.max_dte_tradeable is read by the engines",
            "" if re.search(r"\bmax_dte_tradeable\b", src) else "no reference - the knob does nothing",
            level="warn")
    hits = {}
    for marker in ("PATCH_V12", "PATCH_V13", "PATCH_V14"):
        hits[marker] = sum(1 for mod in ENGINE_MODULES if (BASE / mod).exists()
                           and marker in (BASE / mod).read_text(encoding="utf-8", errors="replace"))
    R.check(all(hits.values()), "patch markers present (tree not half-applied)",
            ", ".join(f"{k}:{v}" for k, v in hits.items()), level="warn")
    if C.db_path.resolve() != (BASE / "data" / "nifty_algo_v3.db").resolve():
        R.warn("DB_PATH is not the standard live database", str(C.db_path),
               why="The engine and backtests will read/write this file instead of "
                   "data/nifty_algo_v3.db. An old copy here means trading on stale state.",
               fix="Remove DB_PATH from env.txt unless you meant it.")

    R.sub("code version")
    rc, out = run_cmd(["git", "--no-optional-locks", "status", "--porcelain"], 20)
    if rc == 0:
        changed = [ln[3:] + (" (deleted)" if "D" in ln[:2] else "")
                   for ln in out.splitlines() if ln.strip()]
        eng = [c for c in changed
               if c.replace(" (deleted)", "").endswith((".py", ".json", ".ps1", ".cmd"))]
        if eng:
            R.info("uncommitted changes", ", ".join(eng[:10]) + (" ..." if len(eng) > 10 else ""))
        else:
            R.ok("working tree matches last commit")
        rc2, out2 = run_cmd(["git", "--no-optional-locks", "log", "-1", "--format=%h %ad %s",
                             "--date=short"], 10)
        if rc2 == 0:
            R.info("last commit", out2.strip())


# ═══════════════════════════════════════════════════════════════════════════
#  2. CALENDAR: today, expiry, holiday + event coverage
# ═══════════════════════════════════════════════════════════════════════════
def sec_calendar(R: Report, C: Ctx):
    R.head("2. CALENDAR  (trading day, expiry, holidays, events)")
    core = C.load_core()
    n = now_ist()
    try:
        tzname = time.tzname[0]
    except Exception:
        tzname = "?"
    local = datetime.now()
    drift_min = abs((local - n.replace(tzinfo=None)).total_seconds()) / 60
    R.info("time now", f"IST {n:%Y-%m-%d %H:%M:%S %a}   server local {local:%H:%M} ({tzname})")
    if drift_min > 2:
        R.warn("server clock is not on IST", f"differs by {drift_min:.0f} min",
               why="The 08:00 scheduled task fires on the server's clock; the engine uses IST.",
               fix="Set the Windows time zone to (UTC+05:30) Chennai, Kolkata, Mumbai, New Delhi.")
    if core is None:
        R.fail("calendar checks", "core.py does not import")
        return
    EC = core.ExpiryCalendar
    for label, d in (("checked day", C.day),) if not C.is_today else (("today", C.day),):
        reason = EC.non_trading_reason(d) if hasattr(EC, "non_trading_reason") else (
            "holiday/weekend" if EC.is_holiday(d) else "")
        C.trading_day = not reason
        C.closed_reason = reason
        if reason:
            R.info(f"{label} {d} is NOT a trading day", reason)
        else:
            R.ok(f"{label} {d} is a trading day", d.strftime("%A"))
    try:
        nxt = EC.get_next_trading_day(C.day)
        exp = EC.get_next_expiry(C.day, after_close=False)
        dte = EC.get_dte(C.day)
        R.info("next trading day", f"{nxt} ({nxt:%a})" if nxt else "none in 14 days?")
        R.info("weekly expiry (calendar)", f"{exp} ({exp:%a}), DTE {dte}"
               + ("  - holiday-shifted" if exp.weekday() != 1 else ""))
        ev = EC.is_event_day(C.day)
        if ev:
            R.info("event day", ev)
    except Exception as e:
        R.fail("expiry calendar", short(e, 120))
    try:
        warns = core.calendar_coverage_warnings(C.today)
        if warns:
            for w in warns:
                R.warn("calendar coverage", short(w, 220),
                       why="Past the last listed holiday every weekday looks tradeable and "
                           "Tuesday expiries/DTE can be wrong; past the last event, event-day "
                           "rules switch off.",
                       fix="Edit nse_holidays.json / high_impact_events.json.")
        else:
            R.ok("calendars cover the next 45 days")
    except Exception as e:
        R.fail("calendar coverage check", short(e, 120))
    # Tentative entries and upcoming closures
    try:
        raw = json.loads((BASE / "nse_holidays.json").read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            soon = [(k, v) for k, v in sorted(raw.items())
                    if C.today.isoformat() <= k <= (C.today + timedelta(days=45)).isoformat()]
            for k, v in soon:
                d = date.fromisoformat(k)
                if d.weekday() < 5:
                    near = d <= C.today + timedelta(days=14)
                    tag = R.warn if ("TENTATIVE" in str(v).upper() and near) else R.info
                    if tag is R.warn:
                        tag(f"upcoming holiday {k} ({d:%a}) is TENTATIVE", short(v, 120),
                            why="Not yet confirmed by the NSE circular; a wrong date skips a "
                                "trading day or runs on a closed one.",
                            fix="Check the official NSE holiday list and edit nse_holidays.json.")
                    else:
                        tag(f"upcoming holiday {k} ({d:%a})", short(v, 120))
            tent = sum(1 for v in raw.values() if "TENTATIVE" in str(v).upper())
            if tent:
                R.info("tentative holiday entries in file", f"{tent} (replace when NSE publishes)")
    except Exception:
        pass


# ═══════════════════════════════════════════════════════════════════════════
#  3. SCHEDULER + PROCESSES + LAUNCHER LOG
# ═══════════════════════════════════════════════════════════════════════════
def _schtask(name):
    rc, out = run_cmd(["schtasks", "/query", "/tn", name, "/v", "/fo", "LIST"], 20)
    if rc != 0:
        return None
    info = {}
    for ln in out.splitlines():
        if ":" in ln:
            k, v = ln.split(":", 1)
            info.setdefault(k.strip(), v.strip())
    return info


def find_processes(C: Ctx):
    roles = defaultdict(list)
    try:
        import psutil
    except Exception:
        return roles
    me = os.getpid()
    for p in psutil.process_iter(["pid", "name", "cmdline", "create_time"]):
        try:
            if p.info["pid"] == me:
                continue
            cmd = " ".join(p.info.get("cmdline") or [])
            low = cmd.lower()
            if "python" not in (p.info.get("name") or "").lower() and "python" not in low:
                continue
            for role in ("main.py", "bot_controller.py", "backtest_engine.py",
                         "split_db_per_day.py", "upstox_token.py", "clean-db.py",
                         "restore_primary_db.py"):
                if re.search(r"[\\/\s\"']" + re.escape(role) + r"\b", " " + low):
                    roles[role].append(p)
        except Exception:
            continue
    # child-of-same-command duplicates (py launcher) collapse: keep leaf pids
    for role, lst in roles.items():
        pids = {p.pid for p in lst}
        keep = []
        for p in lst:
            try:
                if any(c.pid in pids for c in p.children()):
                    continue
            except Exception:
                pass
            keep.append(p)
        roles[role] = keep
    C.procs = roles
    return roles


def launcher_lines(day: date):
    p = BASE / "logs" / "scheduler_launch.log"
    if not p.exists():
        return None
    out = []
    for ln in p.read_text(encoding="utf-8", errors="replace").splitlines():
        if ln.startswith(day.isoformat()):
            out.append(ln)
    return out


def sec_scheduler(R: Report, C: Ctx):
    R.head("3. SCHEDULER & PROCESSES  (did the engine start? is it running?)")
    n = now_ist()
    phase = market_phase(n.time()) if C.is_today else "past day"
    C.load_cfg()

    R.sub("Windows scheduled tasks")
    if os.name != "nt":
        R.info("not Windows - skipped")
    else:
        for name, role in ((ENGINE_TASK, "starts the engine Mon-Fri 08:00 + at logon"),
                           (BOT_TASK, "Telegram bot at boot")):
            t = _schtask(name)
            if t is None:
                R.fail(f"task {name}", "not found",
                       why=f"This task {role}.",
                       fix=f"Register it: powershell -ExecutionPolicy Bypass -File "
                           f"Misc\\{'register_daily_session.ps1' if name == ENGINE_TASK else 'register_telegram_bot_task.ps1'}")
                continue
            status = t.get("Status", "?")
            state = t.get("Scheduled Task State", "")
            last = t.get("Last Run Time", "?")
            res = t.get("Last Result", "?")
            nxt = t.get("Next Run Time", "?")
            detail = f"status={status} last={last} result={res} next={nxt}"
            if state.lower() == "disabled":
                R.fail(f"task {name} is DISABLED", detail,
                       fix="Task Scheduler > right-click the task > Enable.")
            elif res not in ("0", "267009", "267011", "267014", "?") and status != "Running":
                R.warn(f"task {name} last result {res}", detail,
                       why="Non-zero means the launcher ended with an error code "
                           "(267009 = running, 267011 = never ran, 267014 = stopped by user).",
                       fix="Read the LAUNCHER LOG lines below for the step that failed.")
            else:
                R.ok(f"task {name}", detail)

    R.sub("running processes")
    roles = find_processes(C)
    mains = roles.get("main.py", [])
    if len(mains) > 1:
        R.fail("more than one main.py running", ", ".join(str(p.pid) for p in mains),
               why="Two engines would place duplicate orders and fight over the DB.",
               fix="Close the extra window, or: taskkill /PID <pid> for the newer one.")
    for p in mains:
        try:
            st = datetime.fromtimestamp(p.create_time(), IST_TZ)
            R.info("main.py running", f"pid {p.pid}, started {st:%Y-%m-%d %H:%M} ({ago(time.time() - p.create_time())})")
            if st.date() != C.today and C.is_today:
                R.warn("main.py was started on an earlier day", f"{st:%Y-%m-%d %H:%M}",
                       why="It did not get today's 08:00 token refresh and may be stuck.",
                       fix="Close it; let the 08:00 task (or Misc\\run_daily_session.ps1) start a fresh one.")
            newer = [m for m in ENGINE_MODULES if (BASE / m).exists()
                     and (BASE / m).stat().st_mtime > p.create_time() + 5
                     and m not in ("Misc/clean-db.py", "backtest_engine.py", "split_db_per_day.py",
                                   "bot_controller.py", "upstox_token.py")]
            if newer:
                R.warn("engine is running OLDER code than on disk", ", ".join(newer),
                       why="These files changed after main.py started; the running engine "
                           "still uses the old version.",
                       fix="Changes take effect at the next start (tomorrow 08:00 or a restart "
                           "while flat).")
        except Exception:
            pass
    if not mains:
        if C.is_today and C.trading_day and phase in ("pre-open", "market"):
            R.fail("main.py is NOT running during a trading session", f"now {n:%H:%M}",
                   why="No trades, no exits management, no monitoring.",
                   fix="Check the LAUNCHER LOG and LOG sections below for why it stopped, "
                       "then start: powershell -ExecutionPolicy Bypass -File Misc\\run_daily_session.ps1")
        else:
            R.info("main.py not running", "expected outside market hours / non-trading day"
                   if not (C.is_today and C.trading_day and phase in ("pre-open", "market")) else "")
    bots = roles.get("bot_controller.py", [])
    if not bots:
        R.warn("Telegram bot (bot_controller.py) not running", "",
               why="No /status, /run, /stop from Telegram.",
               fix=f"Start task {BOT_TASK} (Task Scheduler > Run) or reboot.")
    elif len(bots) > 1:
        R.warn("more than one Telegram bot running", ", ".join(str(p.pid) for p in bots),
               why="Telegram allows one poller per bot token; duplicates error out.",
               fix="Close the extra one.")
    else:
        R.ok("Telegram bot running", f"pid {bots[0].pid}")
    for role in ("backtest_engine.py", "split_db_per_day.py", "clean-db.py", "restore_primary_db.py"):
        if roles.get(role):
            lvl = R.warn if (mains and role in ("clean-db.py", "restore_primary_db.py")) else R.info
            msg = f"{role} running"
            if lvl is R.warn:
                lvl(msg, ", ".join(str(p.pid) for p in roles[role]),
                    why="DB maintenance while the engine trades can lock or replace its DB.",
                    fix="Let it finish after market hours.")
            else:
                lvl(msg, ", ".join(str(p.pid) for p in roles[role]))

    R.sub("locks and stop request")
    core = C.load_core()
    if core is not None and C.db_path.exists():
        try:
            held = core.live_writer_lock_held(C.db_path)
            if held and not mains:
                R.warn("DB writer lock held but no main.py found", str(C.db_path) + ".writer.lock",
                       why="Some other process (crashed engine? DB tool?) owns the live DB.",
                       fix="Check Task Manager for python.exe processes; close them.")
            elif mains and not held:
                R.warn("main.py running but does not hold the DB writer lock", "",
                       why="It may still be starting, or a second copy failed to get the lock.")
            else:
                R.ok("DB writer lock consistent with processes", "held" if held else "free")
        except Exception as e:
            R.info("writer lock probe", short(e, 80))
    tmp = Path(os.environ.get("TEMP", "")) / "nifty_algo_daily_session.lock"
    if tmp.exists():
        raw = tmp.read_text(encoding="ascii", errors="replace")
        m = re.search(r"pid=(\d+)", raw)
        alive = False
        if m:
            try:
                import psutil
                alive = psutil.pid_exists(int(m.group(1)))
            except Exception:
                pass
        if alive:
            R.info("launcher lock", f"held by running launcher pid {m.group(1)}")
        else:
            R.info("stale launcher lock file", f"{tmp} (removed automatically by the next launch)")
    stop = C.log_dir / "algo.stop"
    if stop.exists():
        if mains:
            R.warn("stop request file present while engine runs", str(stop),
                   why="The engine flattens positions and exits when it sees this file.",
                   fix="If you did not send /stop, delete logs\\algo.stop now.")
        else:
            R.fail("leftover stop request file", str(stop),
                   why="The next engine start will flatten and exit immediately.",
                   fix="Delete logs\\algo.stop before the next start.")
    else:
        R.ok("no stop request file")

    R.sub(f"launcher log for {C.day}  (logs\\scheduler_launch.log)")
    lines = launcher_lines(C.day)
    if lines is None:
        R.warn("scheduler_launch.log missing", "",
               why="The launcher has never run from this folder, or logs were deleted.")
        return
    if not lines:
        if C.trading_day and (not C.is_today or n.time() > dtime(8, 5)):
            R.fail(f"launcher did not run on {C.day}", "no entries",
                   why="The 08:00 task never started the launcher: task disabled, server "
                       "off/asleep, or user signed out (Interactive task needs a session).",
                   fix="Check task status above; on the VPS lock the screen (Win+L) instead of "
                       "signing out. Start manually: Misc\\run_daily_session.ps1")
        else:
            R.info("no launcher entries", "not expected yet / non-trading day")
        return
    for ln in lines[-14:]:
        R.text(ln, 6)
    joined = "\n".join(lines)
    if "SKIP" in joined:
        R.info("launcher skipped the day", short([l for l in lines if "SKIP" in l][-1], 120))
    for ln in lines:
        if "ABORT" in ln:
            R.fail("launcher aborted", short(ln, 140),
                   why="A step before main.py failed (token refresh, holiday check, or a "
                       "second launcher already running).",
                   fix="'upstox_token exit' -> run python upstox_token.py and read its error. "
                       "'live lock held' -> another launcher window is open.")
    for m in re.finditer(r"main\.py exited code=(-?\d+)", joined):
        code = int(m.group(1))
        if code != 0:
            R.fail("main.py exited with an error code", f"code={code}",
                   why="The engine stopped abnormally.",
                   fix="Look at the LOG section for FATAL / Traceback lines at that time.")
    if "split_db_per_day FAILED" in joined:
        R.warn("per-day split failed after the session", "",
               why="Today's day file for backtests was not written.",
               fix=f"After market: python split_db_per_day.py --dates {C.day}")
    m = re.findall(r"robocopy FAILED exit=(\d+)", joined)
    if m:
        R.warn("Google Drive backup failed", f"robocopy exit {m[-1]}",
               fix="Check that G:\\My Drive is mounted and has space.")
    if "SKIP gdrive sync" in joined:
        R.warn("Google Drive backup skipped (G:\\My Drive missing)", "",
               fix="Start Google Drive for desktop and sign in.")
    started = "Starting main.py" in joined
    if started and C.trading_day and not mains and C.is_today and phase in ("pre-open", "market"):
        R.fail("main.py started today but is no longer running", "",
               why="It exited or crashed during the session.",
               fix="LOG section shows the last lines before it stopped.")


# ═══════════════════════════════════════════════════════════════════════════
#  4. BROKER, TOKEN, NETWORK, IP / VPN
# ═══════════════════════════════════════════════════════════════════════════
def _upstox_get(token, path, params=None, timeout=10):
    import requests
    r = requests.get(f"https://api.upstox.com/v2{path}", params=params or {},
                     headers={"Authorization": f"Bearer {token}",
                              "Accept": "application/json"}, timeout=timeout)
    try:
        body = r.json()
    except Exception:
        body = {"raw": r.text[:300]}
    return r.status_code, body


def _broker_error(body) -> str:
    try:
        errs = body.get("errors") or []
        if errs:
            e = errs[0]
            return f"{e.get('errorCode') or e.get('error_code')}: {e.get('message')}"
    except Exception:
        pass
    return short(json.dumps(body)[:200], 160)


def sec_broker(R: Report, C: Ctx):
    R.head("5. BROKER, TOKEN & NETWORK  (token, IP / VPN, funds, orders, positions)")
    core = C.load_core()
    cfg = C.load_cfg()

    R.sub("access token")
    tok_env = C.env.get("UPSTOX_ACCESS_TOKEN", "")
    tfile = BASE / "Misc" / "token.json"
    if tfile.exists():
        try:
            data = json.loads(tfile.read_text(encoding="utf-8"))
            gen = datetime.fromisoformat(data["generated_at_ist"])
            if gen.tzinfo is None:
                gen = gen.replace(tzinfo=IST_TZ)
            n = now_ist()
            cutoff = n.replace(hour=3, minute=30, second=0, microsecond=0)
            if n < cutoff:
                cutoff -= timedelta(days=1)
            fresh = gen >= cutoff
            R.check(fresh, "token generated after the last 03:30 IST expiry",
                    f"generated {gen:%Y-%m-%d %H:%M} ({ago((n - gen).total_seconds())})",
                    why="Upstox tokens die daily around 03:30 IST.",
                    fix="python upstox_token.py", level="warn" if not C.trading_day else "fail")
            if tok_env and data.get("access_token") and data.get("access_token") != tok_env:
                R.warn("env.txt token differs from Misc\\token.json", "",
                       why="The engine reads env.txt; upstox_token.py writes both. One of them "
                           "was edited by hand or the write half-failed.",
                       fix="Run python upstox_token.py again.")
        except Exception as e:
            R.warn("Misc\\token.json unreadable", short(e, 100), fix="python upstox_token.py")
    else:
        R.warn("Misc\\token.json missing", "", fix="python upstox_token.py")

    if C.args.offline:
        R.info("network checks skipped (--offline)")
        return

    R.sub("internet and DNS")
    try:
        ip = socket.getaddrinfo("api.upstox.com", 443)[0][4][0]
        R.ok("DNS api.upstox.com", ip)
    except Exception as e:
        R.fail("DNS api.upstox.com", short(e, 100),
               why="The server cannot resolve the broker's address: no internet or DNS broken.",
               fix="Check the network adapter / VPN / DNS settings on the server.")
        return

    R.sub("public IP vs the static IP registered with Upstox  (VPN check)")
    learned = C.env.get("UPSTOX_STATIC_IP", "") or C.registered_ip
    if not learned:
        for p in sorted((C.log_dir).glob("nifty_algo_audit.log*"))[-10:]:
            try:
                m = None
                for m in re.finditer(r"configured static IP \(([\d.]+)\)",
                                     p.read_text(encoding="utf-8", errors="replace")):
                    pass
                if m:
                    learned = m.group(1)
            except OSError:
                pass
    if core is not None and hasattr(core, "check_order_route_ip"):
        try:
            ok, public_ip, detail = core.check_order_route_ip(learned)
            if ok:
                R.ok("order route", short(detail, 160))
            else:
                R.fail("order route: public IP is not the registered static IP", short(detail, 200),
                       why="Upstox will refuse every order (UDAPI1154) although prices still "
                           "load. Usual cause: a VPN is on, or the ISP changed the IP.",
                       fix="Turn the VPN off / exclude this server, then run checkall again. If "
                           "the ISP changed the IP permanently, update it in the Upstox developer "
                           "console and set UPSTOX_STATIC_IP in env.txt.")
            if learned:
                R.info("registered static IP", learned + ("  (from env.txt)" if C.env.get("UPSTOX_STATIC_IP")
                                                           else "  (learned from a past UDAPI1154 log line)"))
        except Exception as e:
            R.warn("route check failed to run", short(e, 120))
    try:
        import psutil
        vpn = [name for name, st in psutil.net_if_stats().items()
               if st.isup and VPN_ADAPTER_RE.search(name)]
        if vpn:
            R.warn("VPN-like network adapter is UP", ", ".join(vpn),
                   why="A VPN tunnel can carry the broker traffic out of a different IP.",
                   fix="If the route check above is not OK, disconnect this VPN.")
        else:
            R.ok("no VPN-like adapter up")
    except Exception:
        pass

    if not tok_env:
        R.fail("cannot query broker", "no UPSTOX_ACCESS_TOKEN in env.txt")
        return
    try:
        import requests  # noqa
    except Exception:
        R.fail("requests not installed - broker checks skipped")
        return

    R.sub("broker (read-only queries)")
    try:
        st, body = _upstox_get(tok_env, "/user/profile")
        if st == 200:
            d = body.get("data") or {}
            R.ok("token valid (profile)", f"user {d.get('user_id', '?')}  exchanges={','.join(d.get('exchanges') or [])}")
        else:
            R.fail("token rejected by Upstox", f"HTTP {st}  {_broker_error(body)}",
                   why="The engine cannot trade or even start with this token.",
                   fix="python upstox_token.py  (then restart the engine)")
            return
    except Exception as e:
        R.fail("Upstox not reachable", short(e, 140),
               fix="Check internet/VPN/firewall on the server.")
        return
    try:
        st, body = _upstox_get(tok_env, "/user/get-funds-and-margin", {"segment": "SEC"})
        if st == 200:
            eq = (body.get("data") or {}).get("equity") or {}
            avail = float(eq.get("available_margin") or 0)
            used = float(eq.get("used_margin") or 0)
            R.info("funds (F&O / equity segment)", f"available Rs {avail:,.0f}   used Rs {used:,.0f}")
            if cfg is not None:
                lot = int(getattr(cfg, "lot_size", 65) or 65)
                if avail < 250 * lot:
                    R.warn("available funds look too low for a 1-lot long", f"Rs {avail:,.0f}",
                           why="Long entries need roughly premium x lot size x lots.",
                           fix="Add funds or reduce lots.")
        else:
            R.info("funds query", f"HTTP {st} {_broker_error(body)} (Upstox funds API is down 00:00-05:30)")
    except Exception as e:
        R.info("funds query failed", short(e, 100))
    try:
        st, body = _upstox_get(tok_env, "/order/retrieve-all")
        if st == 200:
            orders = body.get("data") or []
            by = Counter(str(o.get("status")) for o in orders)
            R.info("orders today", f"{len(orders)}  " + ", ".join(f"{k}={v}" for k, v in by.most_common()))
            rej = [o for o in orders if str(o.get("status", "")).lower() == "rejected"]
            if rej:
                R.fail(f"{len(rej)} order(s) REJECTED by the broker today", "",
                       why="Reasons are listed below exactly as the broker gave them.",
                       fix="Match the reason: static IP -> VPN; margin -> funds; "
                           "lot/quantity -> lot size; price -> band/limit.")
                reasons = Counter(short(o.get("status_message") or o.get("status_message_raw") or "?", 140)
                                  for o in rej)
                for reason, cnt in reasons.most_common(8):
                    R.text(f"{cnt} x {reason}", 9)
                for o in rej[-5:]:
                    R.text(f"{str(o.get('order_timestamp', ''))[11:19]}  {o.get('transaction_type')} "
                           f"{o.get('quantity')} {o.get('trading_symbol') or o.get('tradingsymbol')}  "
                           f"-> {short(o.get('status_message') or '', 100)}", 11)
            else:
                R.ok("no rejected orders today")
        else:
            R.info("order book query", f"HTTP {st} {_broker_error(body)}")
    except Exception as e:
        R.info("order book query failed", short(e, 100))
    broker_open = None
    try:
        st, body = _upstox_get(tok_env, "/portfolio/short-term-positions")
        if st == 200:
            pos = [p for p in (body.get("data") or []) if int(p.get("quantity") or 0) != 0]
            broker_open = pos
            if pos:
                R.info("broker open positions", f"{len(pos)} leg(s)")
                for p in pos[:8]:
                    R.text(f"{p.get('trading_symbol') or p.get('tradingsymbol')}  qty {p.get('quantity')}  "
                           f"pnl {p.get('pnl')}", 9)
            else:
                R.ok("broker: no open positions")
    except Exception as e:
        R.info("positions query failed", short(e, 100))
    # Reconcile with the local book
    if broker_open is not None and C.db_path.exists():
        try:
            con = ro_connect(C.db_path)
            local = q(con, "SELECT p.position_id, p.strategy_name, COUNT(l.leg_id) AS legs "
                           "FROM positions p LEFT JOIN position_legs l ON l.position_id=p.position_id "
                           "WHERE p.status='OPEN' GROUP BY p.position_id")
            con.close()
            if broker_open and not local:
                R.fail("broker has open positions but the engine's DB has none",
                       f"{len(broker_open)} broker leg(s)",
                       why="These positions are not managed by the engine: no stop, no exit.",
                       fix="Close them in the Upstox app, or restart the engine so startup "
                           "reconciliation adopts/flags them.")
            elif local and not broker_open:
                R.warn("engine DB shows OPEN positions but the broker has none",
                       ", ".join(f"{r['strategy_name']}" for r in local),
                       why="Local book is out of sync (exits filled but not recorded?).",
                       fix="The engine heals this at startup; check that day's P&L against Upstox.")
            elif local or broker_open:
                R.ok("local OPEN positions and broker positions both present",
                     f"local {len(local)} position(s) / broker {len(broker_open)} leg(s)")
            else:
                R.ok("local book and broker both flat")
        except Exception as e:
            R.info("local/broker reconcile skipped", short(e, 100))


# ═══════════════════════════════════════════════════════════════════════════
#  5. LOGS
# ═══════════════════════════════════════════════════════════════════════════
def load_day_log(C: Ctx):
    """Every audit-log line of C.day, from the rotated file and the current one."""
    d = C.day.isoformat()
    files = [C.log_dir / f"nifty_algo_audit.log.{d}", C.log_dir / "nifty_algo_audit.log"]
    entries = []
    seen = set()
    for f in files:
        if not f.exists() or f in seen:
            continue
        seen.add(f)
        cur = None
        for raw in f.read_text(encoding="utf-8", errors="replace").splitlines():
            m = LOG_LINE_RE.match(raw)
            if m:
                if m.group(1) != d:
                    cur = None
                    continue
                cur = {"date": m.group(1), "time": m.group(2), "level": m.group(3).upper(),
                       "msg": m.group(5), "extra": []}
                entries.append(cur)
            elif cur is not None:
                cur["extra"].append(raw)
    entries.sort(key=lambda e: e["time"])
    C.log_lines = entries
    return entries


def norm_msg(s: str) -> str:
    s = re.sub(r"[0-9a-f]{8}-[0-9a-f-]{27,}", "<id>", s)
    s = re.sub(r"\bnav[0-9A-Za-z-]+", "<tag>", s)
    s = re.sub(r"\d+(\.\d+)?", "#", s)
    return s[:120]


# Messages the engine prints once at startup about its configuration/files.
STARTUP_ONLY_TITLES = {
    "Holiday or event calendar runs out soon",
}


def sec_logs(R: Report, C: Ctx):
    C.load_cfg()
    R.head(f"4. LOGS  ({C.log_dir}\\nifty_algo_audit.log for {C.day})")
    if not C.log_dir.exists():
        R.fail("log folder missing", str(C.log_dir))
        return
    entries = load_day_log(C)
    if not entries:
        if C.trading_day and (not C.is_today or now_ist().time() > dtime(8, 10)):
            R.fail(f"no engine log lines for {C.day}", "",
                   why="main.py never started that day (or logged nowhere).",
                   fix="See SCHEDULER section: launcher log and task status.")
        else:
            R.info(f"no engine log lines for {C.day}", "none expected")
        return
    levels = Counter(e["level"] for e in entries)
    first, last = entries[0]["time"], entries[-1]["time"]
    R.info("log lines", f"{len(entries)}  from {first} to {last}   "
           + "  ".join(f"{k}={levels.get(k, 0)}" for k in ("INFO", "WARNING", "ERROR", "CRITICAL")))
    started = [e for e in entries if "LIVE TRADING mode" in e["msg"] or "PAPER TRADING" in e["msg"].upper()]
    if started:
        R.ok("engine started", f"{started[0]['time']}  ({short(started[0]['msg'], 70)})")
        # "Press Ctrl+C to stop." is logged only by main.py's real run loop;
        # module self-tests also log "LIVE TRADING mode" and must not count.
        runs = [e["time"] for e in entries if e["msg"].startswith("Press Ctrl+C to stop")]
        if len(runs) > 1:
            R.info("engine (re)started later the same day",
                   ", ".join(runs[1:]) + "  - the latest one is the running engine; "
                   "see the launcher log for why")
    eod = [e for e in entries if re.search(r"Post-market|EOD tasks|Session state saved", e["msg"])]
    if eod:
        R.ok("end-of-day tasks ran", eod[-1]["time"])
    elif C.trading_day and (not C.is_today or now_ist().time() > dtime(15, 40)):
        R.warn("no end-of-day line", f"last line {last}",
               why="The engine stopped before 15:35 (crash, closed window, PC restart) "
                   "so the daily summary / calibration may be missing.",
               fix="Look at the last lines below to see how it ended.")
    if C.is_today and C.procs.get("main.py") and market_phase(now_ist().time()) == "market":
        lt = datetime.combine(C.day, dtime.fromisoformat(last), IST_TZ)
        idle = (now_ist() - lt).total_seconds()
        if idle > 600:
            R.fail("engine is running but has not logged for a while", ago(idle),
                   why="The loop may be hung (network call stuck, DB lock).",
                   fix="Check the DB section heartbeat; restart the engine if it does not move.")
        else:
            R.ok("engine is logging", f"last line {ago(idle)}")

    # Known patterns
    R.sub("known problems found in the log (WARNING and above)")
    hits = {}
    unknown = Counter()
    unknown_sample = {}
    for e in entries:
        if e["level"] not in ("WARNING", "ERROR", "CRITICAL"):
            continue
        text = e["msg"] + " " + " ".join(e["extra"][:3])
        k = kb_lookup(text)
        if k and k[1] == "Engine loop stalled / hung" and e["time"] < "09:16:00" \
                and "no completed trading cycle" in text:
            k = ("info", "Watchdog note at market open (harmless)",
                 "Counts the quiet time since the 08:00 start; normal at 09:15.", "")
        elif k and k[1].startswith("Broker expiry/DTE") and e["time"] >= "15:29:00":
            k = ("info", "DTE check after the close (harmless)",
                 "After 15:30 the calendar already points at next week's expiry.", "")
        if k:
            key = k[1]
            h = hits.setdefault(key, {"kb": k, "n": 0, "first": e["time"], "last": e["time"],
                                      "sample": e["msg"]})
            h["n"] += 1
            h["last"] = e["time"]
        else:
            nm = norm_msg(e["msg"])
            unknown[nm] += 1
            unknown_sample.setdefault(nm, f"{e['time']} {e['level']}: {e['msg']}")
        m = re.search(r"configured static IP \(([\d.]+)\)", text)
        if m:
            C.registered_ip = m.group(1)
    # Startup checks printed by an EARLIER process today and not repeated by
    # the latest start are already resolved for the engine running now.
    # A real run's startup begins at the "LIVE/PAPER TRADING mode" line just
    # before its "Press Ctrl+C to stop." line; its startup warnings follow it.
    real_starts = []
    for e in entries:
        if e["msg"].startswith("Press Ctrl+C to stop"):
            begin = [x["time"] for x in started if x["time"] <= e["time"]]
            real_starts.append(begin[-1] if begin else e["time"])
    if len(real_starts) > 1:
        last_start = real_starts[-1]
        for title, h in hits.items():
            if title in STARTUP_ONLY_TITLES and h["last"] < last_start and h["kb"][0] != "info":
                h["kb"] = ("info", h["kb"][1] + f" - earlier run only, not repeated at the "
                           f"{last_start} start", h["kb"][2], h["kb"][3])
    if not hits:
        R.ok("no known problem patterns")
    order = {"fail": 0, "warn": 1, "info": 2}
    for _key, h in sorted(hits.items(), key=lambda kv: (order[kv[1]["kb"][0]], -kv[1]["n"])):
        sev, title, why, fix = h["kb"]
        detail = f"{h['n']}x  {h['first']}..{h['last']}"
        if sev == "info":
            R.info(title, detail)
            if C.args.verbose:
                R.text("e.g. " + short(h["sample"], 200), 9)
        else:
            (R.fail if sev == "fail" else R.warn)(title, detail, why=why, fix=fix)
            R.text("e.g. " + short(h["sample"], 220), 9)
    if unknown:
        R.sub("other warnings/errors (no explanation on file - read them)")
        for nm, cnt in unknown.most_common(10):
            R.text(f"{cnt:>4}x  {short(unknown_sample[nm], 190)}", 4)

    tbs = [e for e in entries if any("Traceback" in x for x in e["extra"])
           or "Traceback" in e["msg"]]
    if tbs:
        R.sub("last traceback")
        e = tbs[-1]
        R.text(f"{e['time']} {e['level']}: {short(e['msg'], 200)}", 4)
        for x in e["extra"][-8:]:
            R.text(x.rstrip()[:200], 6)
    errs = [e for e in entries if e["level"] in ("ERROR", "CRITICAL")]
    if errs:
        R.sub("last 8 ERROR / CRITICAL lines")
        for e in errs[-8:]:
            R.text(f"{e['time']} {e['level']:<8} {short(e['msg'], 180)}", 4)
    R.sub("last 6 log lines")
    for e in entries[-6:]:
        R.text(f"{e['time']} {e['level']:<8} {short(e['msg'], 180)}", 4)

    # Disk space near logs
    try:
        du = shutil.disk_usage(str(C.log_dir))
        free_gb = du.free / 1024 ** 3
        R.check(free_gb > 15, "free disk space on the engine drive", f"{free_gb:,.1f} GB free",
                why="The live DB grows by ~200 MB/day and SQLite needs room for the WAL.",
                fix="Free space (old per-day files can be archived to Drive).",
                level="fail" if free_gb < 5 else "warn")
    except Exception:
        pass


# ═══════════════════════════════════════════════════════════════════════════
#  6. LIVE DATABASE (read-only)
# ═══════════════════════════════════════════════════════════════════════════
def sec_db(R: Report, C: Ctx):
    C.load_cfg()
    core = C.load_core()
    R.head(f"6. LIVE DATABASE  ({C.db_path}, opened read-only)")
    p = C.db_path
    if not p.exists():
        R.fail("live database file missing", str(p),
               why="The engine starts a brand-new empty DB: no calibration, no yesterday "
                   "VIX/close, backtests refuse to replay.",
               fix="Restore data\\nifty_algo_v3.db from the Google Drive backup "
                   "(Misc/restore_primary_db.py).")
        return
    size = p.stat().st_size
    wal = Path(str(p) + "-wal")
    wal_sz = wal.stat().st_size if wal.exists() else 0
    R.info("size", f"db {human_bytes(size)}   wal {human_bytes(wal_sz)}   "
           f"modified {datetime.fromtimestamp(p.stat().st_mtime):%Y-%m-%d %H:%M}")
    if wal_sz > 2 * 1024 ** 3:
        R.fail("WAL file is very large", human_bytes(wal_sz),
               why="A multi-GB WAL is replayed at every open: the engine 'hangs at "
                   "Starting main.py' for many minutes (11-23 incident).",
               fix="After the engine exits: python -c \"import core; core.compact_live_wal()\"")
    elif wal_sz > 512 * 1024 ** 2 and not C.procs.get("main.py"):
        R.warn("WAL large while engine is not running", human_bytes(wal_sz),
               why="End-of-day compaction did not shrink it.",
               fix="python -c \"import core; core.compact_live_wal()\"")
    if core is not None:
        try:
            strays = core.stray_live_siblings(p)
            if strays:
                R.warn("duplicate copies next to the live DB", ", ".join(s.name for s in strays),
                       why="Drive/Windows conflict copies ('(1)', 'Copy of'). Restoring or "
                           "backtesting from one of these uses OBSOLETE data.",
                       fix="Move them out of the data folder after checking which is newest.")
            else:
                R.ok("no duplicate/conflict copies of the live DB")
        except Exception:
            pass
    others = [x for x in p.parent.glob("*.db") if x.resolve() != p.resolve()]
    others += [x for x in BASE.glob("*.db")]
    if others:
        R.warn("other .db files near the live DB", ", ".join(x.name for x in others[:6]),
               why="An old database here is easy to point a backtest or DB_PATH at by mistake.",
               fix="Archive old databases outside the data folder.")
    try:
        con = ro_connect(p)
    except Exception as e:
        R.fail("open live DB read-only", short(e, 120),
               why="SQLite cannot read the file (locked by a tool, damaged, or permissions).",
               fix="Close DB browsers; if it persists see 'Database file damaged' advice.")
        return
    d = C.day.isoformat()
    try:
        trading_now = bool(C.procs.get("main.py")) and C.is_today and \
            market_phase(now_ist().time()) in ("pre-open", "market")
        if C.args.deep and trading_now:
            R.info("full integrity check skipped", "the engine is trading; it reads the whole "
                   f"{human_bytes(size)} file - run --deep after 15:45")
        elif C.args.deep:
            t0 = time.time()
            r = con.execute("PRAGMA quick_check(5)").fetchall()
            res = [x[0] for x in r]
            R.check(res == ["ok"], "SQLite quick_check", f"{', '.join(res)[:150]} ({time.time() - t0:.0f}s)",
                    why="The database structure is damaged.",
                    fix="Stop the engine and restore from backup (Misc/restore_primary_db.py).")
        else:
            hdr = p.open("rb").read(16)
            R.check(hdr.startswith(b"SQLite format 3"), "file header is SQLite", "(full check: --deep)")
        missing = [t for t in ("session_state", "positions", "position_legs", "trade_entries",
                               "trade_exits", "daily_summary", "cycle_log", "option_chain_snapshot",
                               "intraday_candles", "calibration_state", "order_dispatch", "risk_halt",
                               "audit_log", "api_call_log") if not table_exists(con, t)]
        R.check(not missing, "all engine tables present", ", ".join(missing),
                fix="Start main.py once (it creates/migrates tables) - after checking it's the right DB.")

        R.sub(f"session {d}")
        ss = q1(con, "SELECT * FROM session_state WHERE trading_date=?", (d,)) if table_exists(con, "session_state") else None
        if ss:
            R.info("session_state", f"entries={ss.get('entry_count')} daily_pnl=Rs {float(ss.get('daily_pnl') or 0):,.0f} "
                   f"capital=Rs {float(ss.get('current_capital') or 0):,.0f} expiry={ss.get('actual_expiry')} "
                   f"DTE={ss.get('actual_dte')} paper={ss.get('paper_trade_mode')} updated={str(ss.get('updated_at'))[11:19]}")
            if int(ss.get("daily_halted") or 0):
                R.warn("day is HALTED", f"consecutive_stops={ss.get('consecutive_stops')} "
                       f"last_stop={ss.get('last_stop_reason')}",
                       why="A risk rule stopped new entries for the rest of the day.",
                       fix="By design; resets next session.")
            envmode = str(C.env.get("PAPER_TRADE_MODE", "true")).lower() in ("1", "true", "yes")
            if ss.get("paper_trade_mode") is not None and bool(int(ss.get("paper_trade_mode") or 0)) != envmode:
                R.warn("session paper/live mode differs from env.txt now", "",
                       why="env.txt was changed after the session started.")
        elif C.trading_day and (not C.is_today or now_ist().time() > dtime(8, 15)):
            R.fail("no session_state row", d,
                   why="The engine never initialised this session in this DB.",
                   fix="See SCHEDULER and LOG sections for why it did not start.")
        else:
            R.info("no session_state row", "not expected yet / non-trading day")
        if table_exists(con, "risk_halt"):
            rh = q1(con, "SELECT * FROM risk_halt WHERE trading_date=? AND halted=1", (d,))
            if rh:
                R.warn("risk halt recorded", short(f"{rh.get('reason')} pnl={rh.get('total_pnl_rupees')}", 140))
        if table_exists(con, "cycle_log"):
            lc = q1(con, "SELECT MAX(cycle_time) AS t, COUNT(*) AS n FROM cycle_log WHERE trading_date=?", (d,))
            if lc and lc["t"]:
                R.info("trading cycles", f"{lc['n']} cycles, last {str(lc['t'])[11:19]}")
                if C.is_today and C.procs.get("main.py") and market_phase(now_ist().time()) == "market":
                    try:
                        lt = datetime.fromisoformat(str(lc["t"]))
                        idle = (now_ist() - lt).total_seconds()
                        R.check(idle < 300, "engine heartbeat (last cycle written)", ago(idle),
                                why="No cycle written for 5+ minutes: loop stalled or DB writes failing.",
                                fix="Check LOG section (WATCHDOG / database is locked).")
                    except Exception:
                        pass
            elif C.trading_day and C.is_today and market_phase(now_ist().time()) in ("market", "closing", "after"):
                R.warn("no trading cycles recorded today", "",
                       why="Engine not running, or stuck before the first cycle (token/expiry).")

        R.sub("positions and orders")
        rows = q(con, "SELECT status, COUNT(*) AS n, ROUND(SUM(COALESCE(net_pnl_rupees,0))) AS pnl "
                      "FROM positions WHERE trading_date=? GROUP BY status", (d,))
        if rows:
            R.info(f"positions {d}", "  ".join(f"{r['status']}={r['n']}" for r in rows)
                   + f"   net Rs {sum(float(r['pnl'] or 0) for r in rows if r['status'] == 'CLOSED'):,.0f}")
            for r in q(con, "SELECT strategy_name, status, entry_time, exit_reason, final_lots, "
                            "net_pnl_rupees FROM positions WHERE trading_date=? ORDER BY entry_time", (d,))[:12]:
                R.text(f"{str(r['entry_time'])[11:19]}  {r['strategy_name']:<18} {r['status']:<13} "
                       f"lots={r['final_lots']}  pnl={r['net_pnl_rupees']}  {short(r['exit_reason'] or '', 60)}", 9)
        else:
            R.info(f"no positions on {d}")
        aborted = q(con, "SELECT exit_reason FROM positions WHERE trading_date=? AND status='ABORTED'", (d,))
        if aborted:
            reasons = Counter(short(re.sub(r"\d+", "#", r["exit_reason"] or "?"), 90) for r in aborted)
            R.warn(f"{len(aborted)} entry attempt(s) ABORTED", "; ".join(f"{n}x {k}" for k, n in reasons.most_common(3)),
                   why="Orders were refused or failed; the engine recorded the attempt as ABORTED.",
                   fix="Read the reason: UDAPI1154 -> VPN/IP; rejected -> BROKER section reasons; "
                       "funds -> add margin.")
        stale = q(con, "SELECT position_id, trading_date, strategy_name FROM positions "
                       "WHERE status='OPEN' AND trading_date < ?", (C.today.isoformat(),))
        if stale:
            R.fail("OPEN positions from earlier days in the DB",
                   ", ".join(f"{r['trading_date']} {r['strategy_name']}" for r in stale[:5]),
                   why="Intraday positions should never stay open overnight. Either they are "
                       "really open at the broker (danger) or the local book missed the exit.",
                   fix="Check the Upstox app. The engine reconciles at startup; if the broker is "
                       "flat it heals the record.")
        else:
            R.ok("no OPEN positions left from earlier days")
        pend = q(con, "SELECT position_id, trading_date, strategy_name, entry_time FROM positions "
                      "WHERE status='PENDING_ENTRY'")
        if pend:
            R.warn("positions stuck in PENDING_ENTRY", ", ".join(f"{r['trading_date']} {r['strategy_name']}" for r in pend[:5]),
                   why="An entry started but never finished (crash mid-order). A leg may be open at the broker.",
                   fix="Check the Upstox app for an unexpected single leg; restart the engine so "
                       "startup reconciliation resolves it.")
        if table_exists(con, "order_dispatch"):
            since = (C.today - timedelta(days=7)).isoformat()
            od = q(con, "SELECT state, COUNT(*) AS n FROM order_dispatch WHERE state IN (%s) "
                        "AND created_at >= ? GROUP BY state" % ",".join("?" * len(UNRESOLVED_DISPATCH)),
                   (*UNRESOLVED_DISPATCH, since))
            if od:
                R.warn("unresolved order records (last 7 days)", "  ".join(f"{r['state']}={r['n']}" for r in od),
                       why="Orders whose outcome the engine never confirmed.",
                       fix="The engine reconciles these at startup against the broker; if they "
                           "persist, compare with Upstox order history.")
            else:
                R.ok("order ledger: nothing unresolved (7 days)")
        if table_exists(con, "trade_exits"):
            since = (C.day - timedelta(days=10)).isoformat()
            orphan = q(con, "SELECT p.trading_date, p.strategy_name FROM positions p "
                            "LEFT JOIN trade_exits x ON x.position_id=p.position_id "
                            "WHERE p.status='CLOSED' AND p.trading_date>=? AND x.position_id IS NULL", (since,))
            if orphan:
                R.warn("CLOSED positions without an exit record (10 days)",
                       ", ".join(f"{r['trading_date']} {r['strategy_name']}" for r in orphan[:5]),
                       why="P&L reports, calibration and the daily summary under-count these trades.",
                       fix="Compare those days with the Upstox P&L; report the dates if wrong.")
            else:
                R.ok("every CLOSED position has an exit record (10 days)")

        R.sub("history and calibration")
        if core is not None and table_exists(con, "daily_summary"):
            days, dd = [], C.day
            for _ in range(40):
                dd -= timedelta(days=1)
                if not core.ExpiryCalendar.is_holiday(dd):
                    days.append(dd.isoformat())
                if len(days) >= 10:
                    break
            have = {r["trading_date"] for r in q(con, "SELECT trading_date FROM daily_summary WHERE trading_date IN (%s)"
                                                  % ",".join("?" * len(days)), tuple(days))}
            miss = [x for x in days if x not in have]
            R.check(not miss, "daily summary for the last 10 trading days", ", ".join(miss) or "all present",
                    why="Missing days mean the engine did not run or did not finish EOD; "
                        "calibration and yesterday's VIX/close for the next day can be missing.",
                    fix="Nothing to repair automatically; avoid closing the engine before 15:35.",
                    level="warn")
            last = q(con, "SELECT trading_date, net_pnl_rupees, trades_executed FROM daily_summary "
                          "WHERE trading_date < ? ORDER BY trading_date DESC LIMIT 5", (d,))
            if last:
                R.info("recent daily P&L", "  ".join(f"{r['trading_date'][5:]}: {float(r['net_pnl_rupees'] or 0):+,.0f} ({r['trades_executed']}t)"
                                                     for r in last))
        if table_exists(con, "calibration_state"):
            cal = q1(con, "SELECT calibrated_at, calibration_tier, is_valid, n_trading_days "
                          "FROM calibration_state ORDER BY id DESC LIMIT 1")
            if cal:
                try:
                    age = (datetime.now() - datetime.fromisoformat(str(cal["calibrated_at"])[:19])).total_seconds()
                except Exception:
                    age = 0
                R.check(int(cal.get("is_valid") or 0) == 1 and age < 4 * 86400, "latest calibration",
                        f"tier {cal['calibration_tier']}, {cal['n_trading_days']} days, valid={cal['is_valid']}, {ago(age)}",
                        why="Old or invalid calibration means thresholds fall back to defaults.",
                        fix="It refreshes at engine start and hourly; check the engine ran recently.",
                        level="warn")
        if table_exists(con, "api_call_log"):
            st = q(con, "SELECT COUNT(*) AS n, SUM(CASE WHEN status_code>=400 OR error_message IS NOT NULL "
                        "THEN 1 ELSE 0 END) AS bad, SUM(COALESCE(rate_limited,0)) AS rl FROM api_call_log "
                        "WHERE call_time >= ? AND call_time < ?", (d, (C.day + timedelta(days=1)).isoformat()))
            if st and st[0]["n"]:
                s0 = st[0]
                frac = (s0["bad"] or 0) / max(1, s0["n"])
                R.check(frac < 0.05, "broker API calls", f"{s0['n']} calls, {s0['bad'] or 0} failed, "
                        f"{s0['rl'] or 0} rate-limited",
                        why="Many failed calls: token, network or IP problem.",
                        fix="See the BROKER section and the LOG section.", level="warn")
                top = q(con, "SELECT endpoint, status_code, COUNT(*) AS n FROM api_call_log WHERE call_time >= ? "
                             "AND call_time < ? AND (status_code>=400 OR error_message IS NOT NULL) "
                             "GROUP BY endpoint, status_code ORDER BY n DESC LIMIT 4",
                        (d, (C.day + timedelta(days=1)).isoformat()))
                for r in top:
                    R.text(f"{r['n']}x {r['endpoint']} HTTP {r['status_code']}", 9)
    except sqlite3.OperationalError as e:
        R.fail("database query failed", short(e, 140),
               why="'locked' = another process holds a write lock; 'malformed' = damage.",
               fix="Retry in a minute; if 'malformed', restore from backup.")
    finally:
        con.close()


# ═══════════════════════════════════════════════════════════════════════════
#  7. PER-DAY SHARDS (backtest data)
# ═══════════════════════════════════════════════════════════════════════════
SHARD_RE = re.compile(r"^nifty_algo_(\d{4}-\d{2}-\d{2})\.db$")


def sec_shards(R: Report, C: Ctx):
    C.load_cfg()
    core = C.load_core()
    d_dir = BASE / "data" / "per_day"
    R.head(f"7. PER-DAY DATA FILES  ({d_dir} - what backtests replay)")
    if not d_dir.exists():
        R.fail("per_day folder missing", str(d_dir),
               why="backtest_engine.py replays these files by default.",
               fix="python split_db_per_day.py   (after market hours)")
        return
    files = sorted(d_dir.iterdir())
    shards = {}
    junk = []
    for f in files:
        m = SHARD_RE.match(f.name)
        if m:
            shards[m.group(1)] = f
        elif f.is_file():
            junk.append(f.name)
    R.info("day files", f"{len(shards)}  ({min(shards) if shards else '-'} .. {max(shards) if shards else '-'})")
    if junk:
        bad = [j for j in junk if re.search(r"split_snap|-wal$|-shm$|\(\d+\)|copy", j, re.I)]
        R.warn("unexpected files in per_day", ", ".join(junk[:8]),
               why=("Leftovers of a crashed split or Drive conflict copies. "
                    if bad else "") + "Backtests given the folder may pick up the wrong file.",
               fix="Move them out of data\\per_day.")
    if not shards:
        R.fail("no day files", "", fix="python split_db_per_day.py")
        return
    if core is None:
        R.warn("calendar unavailable (core import failed) - skipping coverage checks")
        return
    EC = core.ExpiryCalendar
    # Expected trading days from the first file up to the last completed session
    last_done = C.today if now_ist().time() > dtime(15, 45) else C.today - timedelta(days=1)
    while EC.is_holiday(last_done):
        last_done -= timedelta(days=1)
    first = date.fromisoformat(min(shards))
    expected, dd = [], first
    while dd <= last_done:
        if not EC.is_holiday(dd):
            expected.append(dd.isoformat())
        dd += timedelta(days=1)
    missing = [x for x in expected if x not in shards]
    on_closed = [x for x in shards if EC.is_holiday(date.fromisoformat(x))]
    if max(shards) < last_done.isoformat():
        R.fail("latest day file is older than the last session", f"latest {max(shards)}, last session {last_done}",
               why="The after-market split did not run, so backtests do not include the newest "
                   "days (they replay OBSOLETE data).",
               fix=f"python split_db_per_day.py --dates {last_done}")
    else:
        R.ok("latest session has a day file", max(shards))
    if missing:
        has_data, no_data = [], []
        try:
            lcon = ro_connect(C.db_path) if C.db_path.exists() else None
        except Exception:
            lcon = None
        for x in missing:
            row = None
            if lcon is not None:
                try:
                    row = q1(lcon, "SELECT 1 AS x FROM cycle_log WHERE trading_date=? LIMIT 1", (x,))
                except Exception:
                    row = {"x": 1}          # unknown -> treat as splittable
            (has_data if (row or lcon is None) else no_data).append(x)
        if lcon is not None:
            lcon.close()
        if has_data:
            R.warn(f"{len(has_data)} trading day(s) without a day file, data IS in the live DB",
                   ", ".join(has_data[:12]) + (" ..." if len(has_data) > 12 else ""),
                   why="The after-market split was skipped. Backtests silently skip these days.",
                   fix="python split_db_per_day.py --dates " + " ".join(has_data[:6]))
        if no_data:
            R.info(f"{len(no_data)} trading day(s) with no data anywhere",
                   ", ".join(no_data[:12]) + "  (engine did not run / data removed; "
                   "nothing to split, backtests skip them)")
    if on_closed:
        R.warn("day files for non-trading days", ", ".join(on_closed[:6]),
               why="nse_holidays.json says closed; backtests skip them. Either the file or the "
                   "holiday list is wrong.")
    tiny = [k for k, f in shards.items() if f.stat().st_size < 2 * 1024 ** 2]
    if tiny:
        R.warn("suspiciously small day files (<2 MB)", ", ".join(tiny[:8]),
               why="A partial session (engine started late / crashed) or an empty split.",
               fix="Check that day's LOG; re-split if the live DB has more data.")

    # Content probe: shard vs live DB row counts (indexed, read-only)
    check_days = sorted(shards)[-10:] if not C.args.deep else sorted(shards)
    R.sub(f"content check: day file vs live DB ({'all' if C.args.deep else 'last 10'} days; --deep for all)")
    live = None
    if C.db_path.exists():
        try:
            live = ro_connect(C.db_path)
        except Exception as e:
            R.warn("live DB not readable for comparison", short(e, 100))
    stale, only_copy, broken, gapless = [], [], [], []
    for day in check_days:
        f = shards[day]
        try:
            con = ro_connect(f)
            snaps = q1(con, "SELECT COUNT(*) AS n, MAX(capture_time) AS t FROM option_chain_snapshot WHERE trading_date=?", (day,))
            cyc = q1(con, "SELECT COUNT(*) AS n FROM cycle_log WHERE trading_date=?", (day,))["n"]
            ss = q1(con, "SELECT 1 AS x FROM session_state WHERE trading_date=?", (day,))
            prev = q1(con, "SELECT 1 AS x FROM intraday_candles WHERE trading_date < ? LIMIT 1", (day,))
            con.close()
        except Exception as e:
            broken.append(f"{day} ({short(e, 50)})")
            continue
        problems = []
        if not snaps["n"]:
            problems.append("no option-chain snapshots")
        elif str(snaps["t"])[11:16] < "15:25":
            problems.append(f"data ends {str(snaps['t'])[11:16]}")
        if not ss:
            problems.append("no session_state (prev VIX)")
        if not prev:
            gapless.append(day)
        if live is not None:
            try:
                ls = q1(live, "SELECT COUNT(*) AS n FROM option_chain_snapshot WHERE trading_date=?", (day,))["n"]
                lc = q1(live, "SELECT COUNT(*) AS n FROM cycle_log WHERE trading_date=?", (day,))["n"]
                if ls == 0 and lc == 0:
                    only_copy.append(day)
                elif ls > snaps["n"] or lc > cyc:
                    stale.append(f"{day} (file {snaps['n']}/{cyc}, live {ls}/{lc})")
            except sqlite3.Error:
                pass
        if problems:
            R.warn(f"day file {day}", "; ".join(problems),
                   why="The replay of this day will not be faithful (missing yesterday VIX or "
                       "afternoon data); the backtest may refuse it.",
                   fix=f"Re-split it: python split_db_per_day.py --dates {day}")
    if broken:
        R.fail("day files that cannot be read", ", ".join(broken[:5]),
               why="Damaged or not a SQLite file; the backtest crashes or skips it.",
               fix="Delete and re-split: python split_db_per_day.py --dates <date>")
    if stale:
        R.fail("OBSOLETE day files: live DB has more data than the file", "; ".join(stale[:5]),
               why="The split ran before the session finished (or from an old copy); backtests "
                   "of these days use incomplete data.",
               fix="python split_db_per_day.py --dates " + " ".join(s.split()[0] for s in stale[:8]))
    elif live is not None:
        R.ok("day files match the live DB row counts", f"{len(check_days)} checked")
    if gapless:
        R.info("day files with no previous-day candle (gap detection off in replay)", ", ".join(gapless[:6]))
    if only_copy:
        R.info("days that exist ONLY in the day file (not in live DB)", ", ".join(only_copy[:8])
               + "  - keep these files backed up")
    if live is not None:
        live.close()


# ═══════════════════════════════════════════════════════════════════════════
#  8. BACKTEST READINESS
# ═══════════════════════════════════════════════════════════════════════════
def sec_backtest(R: Report, C: Ctx):
    C.load_cfg()
    R.head("8. BACKTEST READINESS")
    bt = BASE / "backtest_engine.py"
    if not bt.exists():
        R.fail("backtest_engine.py missing")
        return
    try:
        compile(bt.read_text(encoding="utf-8"), str(bt), "exec")
        R.ok("backtest_engine.py compiles")
    except SyntaxError as e:
        R.fail("backtest_engine.py has a syntax error", f"line {e.lineno}: {e.msg}")
        return
    R.info("default data source", "data\\per_day day files (see section 7)")
    R.info("live DB the preflight reads", f"{C.db_path} (yesterday VIX / prior close for day 1)")
    if not C.db_path.exists():
        R.fail("live DB missing - every backtest will refuse ('REFUSING TO REPLAY')",
               str(C.db_path), fix="Restore the live DB or set DB_PATH correctly in env.txt.")
    if C.args.deep:
        R.sub("backtest data audit (python backtest_engine.py --audit)")
        rc, out = run_cmd([PY, "-B", str(bt), "--audit"], 900)
        lines = [ln for ln in out.splitlines() if ln.strip()]
        for ln in lines[-25:]:
            R.text(ln[:200], 4)
        R.check(rc == 0, "backtest --audit finished", f"exit {rc}",
                why="The audit itself failed; the same error will stop a backtest.",
                fix="Read the last lines above; use --explain on the error line.")
    else:
        R.info("data audit skipped", "run with --deep to execute backtest_engine.py --audit")
    R.sub("how to read a failed backtest")
    R.text("REFUSING TO REPLAY      -> live DB missing / day lacks yesterday VIX: re-split the day", 4)
    R.text("NOT LIVE-FAITHFUL       -> day file incomplete: python split_db_per_day.py --dates D", 4)
    R.text("only N snapshots skipped-> engine ran briefly that day; nothing to replay", 4)
    R.text("database is locked      -> live engine or split was writing; run after market", 4)
    R.text("anything else           -> python checkall.py --explain \"<the error line>\"", 4)


# ═══════════════════════════════════════════════════════════════════════════
#  9. MODULE SELF-TESTS  (verify_all.py stage 2, opt-in)
# ═══════════════════════════════════════════════════════════════════════════
def sec_selftest(R: Report, C: Ctx):
    R.head("9. MODULE SELF-TESTS  (from verify_all.py)")
    R.info("note", "self-tests use scratch databases in the temp folder, but they log into "
                   "the live audit log (lines like 'Core self-test' and a 2026-09-08 expiry "
                   "are test data). Run after market hours.")
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    passed = 0
    for name, argv, tmo in SELF_TESTS:
        if not (BASE / argv[0]).exists():
            R.fail(f"self-test {name}", "file missing")
            continue
        t0 = time.time()
        try:
            r = subprocess.run([PY, "-B", *argv], capture_output=True, text=True, encoding="utf-8",
                               errors="replace", timeout=tmo, cwd=str(BASE), env=env)
            out = (r.stdout or "") + (r.stderr or "")
            if r.returncode == 0:
                passed += 1
                R.ok(f"self-test {name}", f"{time.time() - t0:.0f}s")
            else:
                lines = out.splitlines()
                start = next((i for i, ln in enumerate(lines) if "Traceback" in ln), max(0, len(lines) - 15))
                R.fail(f"self-test {name}", f"exit {r.returncode}",
                       why="This module's own test failed: the code is broken or inconsistent.",
                       fix="Read the lines below; undo the last change to that file if unsure.")
                for ln in lines[start:start + 20]:
                    R.text(ln[:200], 9)
        except subprocess.TimeoutExpired:
            R.fail(f"self-test {name}", f"timeout > {tmo}s")
        except Exception as e:
            R.fail(f"self-test {name}", short(e, 100))
    R.info("self-tests passed", f"{passed}/{len(SELF_TESTS)}")
    R.info("reminder", "passing tests mean the code runs, not that the strategy has an edge. "
                       "Go live through paper mode, then one lot.")


# ═══════════════════════════════════════════════════════════════════════════
#  MAIN
# ═══════════════════════════════════════════════════════════════════════════
SECTIONS = [
    ("setup", sec_setup), ("calendar", sec_calendar), ("scheduler", sec_scheduler),
    ("logs", sec_logs), ("broker", sec_broker), ("db", sec_db),
    ("shards", sec_shards), ("backtest", sec_backtest), ("selftest", sec_selftest),
]


def explain(text: str) -> int:
    print()
    k = kb_lookup(text)
    if not k:
        print("  No explanation on file for that text.")
        print("  Tips: look for the words 'error', 'failed', 'rejected', a file name and")
        print("  line number (Traceback), or an Upstox code like UDAPI1154 in the line.")
        return 1
    sev, title, why, fix = k
    print(f"  [{sev.upper()}] {title}")
    print(f"  why : {why}")
    print(f"  do  : {fix}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="Read-only troubleshooting report for the NIFTY engine.")
    ap.add_argument("--date", help="session to inspect (YYYY-MM-DD), default today")
    ap.add_argument("--offline", action="store_true", help="skip internet / broker checks")
    ap.add_argument("--deep", action="store_true", help="slow checks too (quick_check, all day files, backtest audit)")
    ap.add_argument("--selftest", action="store_true", help="also run module self-tests (verify_all)")
    ap.add_argument("--only", help="comma list of sections: " + ",".join(n for n, _ in SECTIONS))
    ap.add_argument("--explain", metavar="TEXT", help="explain one log/error line and exit")
    ap.add_argument("--verbose", action="store_true", help="more detail")
    args = ap.parse_args()
    if args.explain:
        return explain(args.explain)
    if args.date:
        try:
            date.fromisoformat(args.date)
        except ValueError:
            ap.error("--date must be YYYY-MM-DD")

    R = Report(verbose=args.verbose)
    C = Ctx(args)
    n = now_ist()
    print("=" * 78)
    print(f" CHECKALL - NIFTY engine troubleshooting   {n:%Y-%m-%d %H:%M:%S} IST")
    print(f" folder {BASE}")
    if not C.is_today:
        print(f" inspecting past session {C.day} (live process checks still describe NOW)")
    print(" read-only: nothing is changed, fixed, started or stopped")
    print("=" * 78)

    wanted = None
    if args.only:
        wanted = {s.strip().lower() for s in args.only.split(",") if s.strip()}
        unknown = wanted - {n for n, _ in SECTIONS}
        if unknown:
            ap.error(f"unknown section(s): {', '.join(sorted(unknown))}")
    for name, fn in SECTIONS:
        if wanted is not None and name not in wanted:
            continue
        if name == "selftest" and not args.selftest and (wanted is None or "selftest" not in wanted):
            continue
        if name == "broker" and not C.is_today:
            continue           # broker state is only meaningful for today
        if wanted is not None and name in ("scheduler", "logs", "db", "broker") and C.trading_day is None:
            # these depend on knowing whether the day trades
            core = C.load_core()
            if core is not None:
                try:
                    C.trading_day = not core.ExpiryCalendar.is_holiday(C.day)
                except Exception:
                    pass
        try:
            fn(R, C)
        except KeyboardInterrupt:
            print("\n  interrupted")
            break
        except Exception as e:
            R.fail(f"section '{name}' crashed", f"{type(e).__name__}: {e}",
                   why="checkall itself hit an unexpected situation; the other sections still ran.",
                   fix="Report this line with the traceback below.")
            R.text(traceback.format_exc()[-1500:], 6)

    fails = [f for f in R.findings if f[0] == "fail"]
    warns = [f for f in R.findings if f[0] == "warn"]
    print()
    print("=" * 78)
    print(f" SUMMARY   {len(fails)} failure(s), {len(warns)} warning(s)")
    print("=" * 78)
    if not fails and not warns:
        print("  Everything checked is OK.")
    for sev, sec, title, detail, fix in fails + warns:
        print(f"  [{sev.upper()}] {sec.split('(')[0].strip()}: {title}" + (f"  ({short(detail, 70)})" if detail else ""))
        if fix:
            print(f"         do: {short(fix, 160)}")
    print()
    print("  Paste any confusing log line into:  python checkall.py --explain \"<line>\"")
    return 2 if fails else (1 if warns else 0)


if __name__ == "__main__":
    sys.exit(main())
