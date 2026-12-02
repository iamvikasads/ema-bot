#!/usr/bin/env python3
"""
EMA Combined scanner (V4 Long / V4 Short / V3 Long / V3 Short)
Python port of the TradingView strategy "EMA Combined - V2 + V3 Long (15m)".

- Scans BTCUSDT and ETHUSDT on every closed 15m candle, 24x7
- Sends a Telegram message when a setup forms
- Sends start / stop messages and 2 heartbeats per day
- Cleans logs / old state once a day automatically
"""

import gc
import json
import logging
import os
import signal
import sys
import threading
import time
from datetime import datetime, timedelta
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import requests
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")

# ═════════════════════════════════════════════
# CONFIG  (names mirror the Pine inputs)
# ═════════════════════════════════════════════
TELEGRAM_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")

SYMBOLS = ["BTCUSDT", "ETHUSDT"]
INTERVAL = "15m"
INTERVAL_SEC = 15 * 60
SCAN_DELAY_SEC = 5            # wait a few seconds after candle close before scanning
CANDLES = 1000                # history used so EMA200 / ADX are fully warmed up

TZ = ZoneInfo("Asia/Kolkata")
HEARTBEAT_TIMES = ["09:00", "21:00"]   # 2 heartbeats a day (TZ above)
LOG_KEEP_DAYS = 7                     # log files older than this are deleted
CLEANUP_LOG_MAX_AGE_H = LOG_KEEP_DAYS * 24

SEND_LEVELS = True            # include entry / SL / TP in the alert message

BINANCE_URLS = [
    "https://api.binance.com",
    "https://api1.binance.com",
    "https://api2.binance.com",
    "https://data-api.binance.vision",
]

# --- model switches ---
ENABLE_V4_LONG = True
ENABLE_V4_SHORT = True
ENABLE_V3_SHORT = True
ENABLE_V3_LONG = True

# --- EMA ---
FAST_LEN, SLOW_LEN, ANCHOR_LEN, ATR_LEN = 9, 20, 200, 14

# --- filters ---
USE_ANCHOR = True
USE_ADX = True
ADX_LEN = 14
USE_FLAT = True
SLOPE_LOOKBACK = 6

# --- V4 Long ---
V4L_MAX_ENTRIES = 99
V4L_TOUCH_ATR = 0.5
V4L_PREV_COLOR = True
V4L_CLOSE_BREAK = True
V4L_WICK_RULE = True
V4L_USE_FILTERS = True
V4L_ADX_MIN = 20.0
V4L_MIN_MOVE = 0.5
V4L_SLOPE_ON = True
V4L_SLOPE_BARS = 20
V4L_RR, V4L_SL_BUF, V4L_MIN_RISK, V4L_MAX_RISK = 1.0, 0.0, 0.0, 99.0

# --- V4 Short ---
V4S_MAX_ENTRIES = 99
V4S_TOUCH_ATR = 0.5
V4S_PREV_COLOR = True
V4S_CLOSE_BREAK = True
V4S_WICK_RULE = True
V4S_USE_FILTERS = True
V4S_ADX_MIN = 18.0
V4S_MIN_MOVE = 0.4
V4S_RR, V4S_SL_BUF, V4S_MIN_RISK, V4S_MAX_RISK = 1.5, 0.0, 0.0, 99.0

# --- V3 Short ---
V3S_BUFFER_ATR = 0.25
V3S_USE_FILTERS = True
V3S_ADX_MIN = 20.0
V3S_MIN_MOVE = 0.5
V3S_RR, V3S_SL_BUF, V3S_MIN_RISK, V3S_MAX_RISK = 1.0, 0.0, 0.0, 99.0

# --- V3 Long ---
V3L_BUFFER_ATR = 0.25
V3L_USE_FILTERS = True
V3L_ADX_MIN = 20.0
V3L_MIN_MOVE = 0.5
V3L_RR, V3L_SL_BUF, V3L_MIN_RISK, V3L_MAX_RISK = 1.0, 0.0, 0.0, 99.0

# --- same-candle priority: "V4", "V3" or "SKIP" ---
LONG_PRIORITY = "V4"
SHORT_PRIORITY = "V4"

# ═════════════════════════════════════════════
# LOGGING
# ═════════════════════════════════════════════
LOG_DIR = BASE_DIR / "logs"
LOG_DIR.mkdir(exist_ok=True)
STATE_FILE = BASE_DIR / "state.json"

log = logging.getLogger("emabot")
log.setLevel(logging.INFO)
_fmt = logging.Formatter("%(asctime)s | %(levelname)s | %(message)s")
_fh = TimedRotatingFileHandler(LOG_DIR / "bot.log", when="midnight", backupCount=LOG_KEEP_DAYS, utc=False)
_fh.setFormatter(_fmt)
_sh = logging.StreamHandler(sys.stdout)
_sh.setFormatter(_fmt)
log.addHandler(_fh)
log.addHandler(_sh)

stop_event = threading.Event()
START_TS = time.time()


# ═════════════════════════════════════════════
# TELEGRAM
# ═════════════════════════════════════════════
def send_telegram(text: str) -> bool:
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        log.error("Telegram token/chat id missing in .env")
        return False
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    for attempt in range(3):
        try:
            r = requests.post(url, data={"chat_id": TELEGRAM_CHAT_ID, "text": text}, timeout=15)
            if r.status_code == 200:
                return True
            log.warning("Telegram HTTP %s: %s", r.status_code, r.text[:200])
        except Exception as e:  # noqa: BLE001
            log.warning("Telegram error: %s", e)
        time.sleep(2 * (attempt + 1))
    return False


# ═════════════════════════════════════════════
# STATE (dedupe + heartbeat bookkeeping)
# ═════════════════════════════════════════════
def load_state() -> dict:
    try:
        return json.loads(STATE_FILE.read_text())
    except Exception:  # noqa: BLE001
        return {"alerts": {}, "hb_sent": {}, "last_cleanup": "", "signals_today": {}}


def save_state(state: dict) -> None:
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state))
    tmp.replace(STATE_FILE)


# ═════════════════════════════════════════════
# DATA
# ═════════════════════════════════════════════
def fetch_candles(symbol: str) -> pd.DataFrame:
    last_err = None
    for base in BINANCE_URLS:
        try:
            r = requests.get(
                f"{base}/api/v3/klines",
                params={"symbol": symbol, "interval": INTERVAL, "limit": CANDLES},
                timeout=15,
            )
            if r.status_code != 200:
                last_err = f"{base} -> HTTP {r.status_code}: {r.text[:120]}"
                continue
            raw = r.json()
            df = pd.DataFrame(
                raw,
                columns=["open_time", "open", "high", "low", "close", "volume",
                         "close_time", "qav", "trades", "tbb", "tbq", "ignore"],
            )
            for col in ("open", "high", "low", "close"):
                df[col] = df[col].astype(float)
            df["open_time"] = df["open_time"].astype("int64")
            df["close_time"] = df["close_time"].astype("int64")
            # drop the still-forming candle  (Pine: barstate.isconfirmed)
            now_ms = int(time.time() * 1000)
            df = df[df["close_time"] < now_ms].reset_index(drop=True)
            return df
        except Exception as e:  # noqa: BLE001
            last_err = f"{base} -> {e}"
    raise RuntimeError(f"All data endpoints failed for {symbol}: {last_err}")


# ═════════════════════════════════════════════
# INDICATORS  (match TradingView ta.* functions)
# ═════════════════════════════════════════════
def rma(s: pd.Series, n: int) -> pd.Series:
    return s.ewm(alpha=1.0 / n, adjust=False).mean()


def add_indicators(df: pd.DataFrame) -> pd.DataFrame:
    c, h, l = df["close"], df["high"], df["low"]
    df["ema9"] = c.ewm(span=FAST_LEN, adjust=False).mean()
    df["ema20"] = c.ewm(span=SLOW_LEN, adjust=False).mean()
    df["ema200"] = c.ewm(span=ANCHOR_LEN, adjust=False).mean()

    prev_c = c.shift(1)
    tr = pd.concat([h - l, (h - prev_c).abs(), (l - prev_c).abs()], axis=1).max(axis=1)
    df["atr"] = rma(tr, ATR_LEN)

    # ta.dmi(adxLen, adxLen)
    up = h.diff()
    down = -l.diff()
    plus_dm = pd.Series(np.where((up > down) & (up > 0), up, 0.0), index=df.index)
    minus_dm = pd.Series(np.where((down > up) & (down > 0), down, 0.0), index=df.index)
    trur = rma(tr, ADX_LEN)
    plus = 100 * rma(plus_dm, ADX_LEN) / trur
    minus = 100 * rma(minus_dm, ADX_LEN) / trur
    total = (plus + minus).replace(0, 1)
    df["adx"] = 100 * rma((plus - minus).abs() / total, ADX_LEN)
    return df


# ═════════════════════════════════════════════
# STRATEGY LOGIC  (bar-by-bar, same as Pine)
# ═════════════════════════════════════════════
def iter_signals(df: pd.DataFrame):
    """Walk bar by bar (same as Pine). Yields (bar_index, [signals]) for every bar that has a signal."""
    n = len(df)
    o, h, l, c = (df[k].values for k in ("open", "high", "low", "close"))
    e9, e20, e200 = df["ema9"].values, df["ema20"].values, df["ema200"].values
    atr, adx = df["atr"].values, df["adx"].values

    bull_run = False
    bear_run = False
    v4l_count = 0
    v4s_count = 0
    start = max(V4L_SLOPE_BARS, SLOPE_LOOKBACK, 2) + 2

    for i in range(start, n):
        body = abs(c[i] - o[i])
        upper_wick = h[i] - max(o[i], c[i])
        lower_wick = min(o[i], c[i]) - l[i]
        prev_red = c[i - 1] < o[i - 1]
        prev_green = c[i - 1] > o[i - 1]

        bull_state = e9[i] > e20[i]
        bear_state = e9[i] < e20[i]
        bull_cross = e9[i] > e20[i] and e9[i - 1] <= e20[i - 1]
        bear_cross = e9[i] < e20[i] and e9[i - 1] >= e20[i - 1]

        # V4 crossover validity tracker
        if bull_cross:
            bull_run = c[i] >= e20[i]
            bear_run = False
            v4l_count = 0
        elif bear_cross:
            bear_run = c[i] <= e20[i]
            bull_run = False
            v4s_count = 0
        else:
            if c[i] < e20[i]:
                bull_run = False
            if c[i] > e20[i]:
                bear_run = False

        # filters
        long_trend = (not USE_ANCHOR) or c[i] > e200[i]
        short_trend = (not USE_ANCHOR) or c[i] < e200[i]
        adx_ok = lambda m: (not USE_ADX) or adx[i] >= m  # noqa: E731
        not_flat = lambda m: (not USE_FLAT) or abs(e20[i] - e20[i - SLOPE_LOOKBACK]) >= m * atr[i]  # noqa: E731
        anchor_rising = (not V4L_SLOPE_ON) or e200[i] > e200[i - V4L_SLOPE_BARS]

        v4l_filter = (not V4L_USE_FILTERS) or (long_trend and anchor_rising and adx_ok(V4L_ADX_MIN) and not_flat(V4L_MIN_MOVE))
        v4s_filter = (not V4S_USE_FILTERS) or (short_trend and adx_ok(V4S_ADX_MIN) and not_flat(V4S_MIN_MOVE))
        v3s_filter = (not V3S_USE_FILTERS) or (short_trend and adx_ok(V3S_ADX_MIN) and not_flat(V3S_MIN_MOVE))
        v3l_filter = (not V3L_USE_FILTERS) or (long_trend and adx_ok(V3L_ADX_MIN) and not_flat(V3L_MIN_MOVE))

        ready = {}

        # ---- V4 LONG ----
        if ENABLE_V4_LONG:
            buf = V4L_TOUCH_ATR * atr[i]
            touch = l[i] <= e20[i] + buf and h[i] >= e20[i] - buf
            strict = ((not V4L_PREV_COLOR or prev_red)
                      and (not V4L_CLOSE_BREAK or c[i] > h[i - 1])
                      and (not V4L_WICK_RULE or body > upper_wick))
            cond = (bull_state and bull_run and v4l_count < V4L_MAX_ENTRIES and not bull_cross
                    and v4l_filter and touch and c[i] > e9[i] and c[i] > o[i] and strict)
            sl = l[i] - V4L_SL_BUF
            risk = c[i] - sl
            if cond and risk > 0 and risk >= V4L_MIN_RISK * atr[i] and risk <= V4L_MAX_RISK * atr[i]:
                ready["V4_LONG"] = ("LONG", "V4 Long", c[i], sl, c[i] + risk * V4L_RR)

        # ---- V4 SHORT ----
        if ENABLE_V4_SHORT:
            buf = V4S_TOUCH_ATR * atr[i]
            touch = h[i] >= e20[i] - buf and l[i] <= e20[i] + buf
            strict = ((not V4S_PREV_COLOR or prev_green)
                      and (not V4S_CLOSE_BREAK or c[i] < l[i - 1])
                      and (not V4S_WICK_RULE or body > lower_wick))
            cond = (bear_state and bear_run and v4s_count < V4S_MAX_ENTRIES and not bear_cross
                    and v4s_filter and touch and c[i] < e9[i] and c[i] < o[i] and strict)
            sl = h[i] + V4S_SL_BUF
            risk = sl - c[i]
            if cond and risk > 0 and risk >= V4S_MIN_RISK * atr[i] and risk <= V4S_MAX_RISK * atr[i]:
                ready["V4_SHORT"] = ("SHORT", "V4 Short", c[i], sl, c[i] - risk * V4S_RR)

        # ---- V3 SHORT ----
        if ENABLE_V3_SHORT:
            buf = V3S_BUFFER_ATR * atr[i - 1]
            t9 = l[i - 1] <= e9[i - 1] + buf and h[i - 1] >= e9[i - 1] - buf
            t20 = l[i - 1] <= e20[i - 1] + buf and h[i - 1] >= e20[i - 1] - buf
            cond = (bear_state and v3s_filter and prev_green and (t9 or t20)
                    and c[i] < o[i] and c[i] < e9[i] and c[i] < l[i - 1] and body > lower_wick)
            sl = h[i - 1] + V3S_SL_BUF
            risk = sl - c[i]
            if cond and risk > 0 and risk >= V3S_MIN_RISK * atr[i] and risk <= V3S_MAX_RISK * atr[i]:
                ready["V3_SHORT"] = ("SHORT", "V3 Short", c[i], sl, c[i] - risk * V3S_RR)

        # ---- V3 LONG ----
        if ENABLE_V3_LONG:
            buf = V3L_BUFFER_ATR * atr[i - 1]
            t9 = l[i - 1] <= e9[i - 1] + buf and h[i - 1] >= e9[i - 1] - buf
            t20 = l[i - 1] <= e20[i - 1] + buf and h[i - 1] >= e20[i - 1] - buf
            cond = (bull_state and v3l_filter and prev_red and (t9 or t20)
                    and c[i] > o[i] and c[i] > e9[i] and c[i] > h[i - 1] and body > upper_wick)
            sl = l[i - 1] - V3L_SL_BUF
            risk = c[i] - sl
            if cond and risk > 0 and risk >= V3L_MIN_RISK * atr[i] and risk <= V3L_MAX_RISK * atr[i]:
                ready["V3_LONG"] = ("LONG", "V3 Long", c[i], sl, c[i] + risk * V3L_RR)

        # ---- same-candle priority ----
        picks = {}
        if "V4_LONG" in ready and "V3_LONG" in ready:
            if LONG_PRIORITY == "V4":
                picks["V4_LONG"] = ready["V4_LONG"]
            elif LONG_PRIORITY == "V3":
                picks["V3_LONG"] = ready["V3_LONG"]
        else:
            for k in ("V4_LONG", "V3_LONG"):
                if k in ready:
                    picks[k] = ready[k]
        if "V4_SHORT" in ready and "V3_SHORT" in ready:
            if SHORT_PRIORITY == "V4":
                picks["V4_SHORT"] = ready["V4_SHORT"]
            elif SHORT_PRIORITY == "V3":
                picks["V3_SHORT"] = ready["V3_SHORT"]
        else:
            for k in ("V4_SHORT", "V3_SHORT"):
                if k in ready:
                    picks[k] = ready[k]

        if "V4_LONG" in picks:
            v4l_count += 1
        if "V4_SHORT" in picks:
            v4s_count += 1

        if picks:
            out = []
            for key, (side, name, entry, sl, tp) in picks.items():
                out.append({"key": key, "side": side, "model": name,
                            "entry": entry, "sl": sl, "tp": tp,
                            "open_time": int(df["open_time"].iloc[i])})
            yield i, out


def evaluate(df: pd.DataFrame) -> list[dict]:
    """Signals on the LAST closed bar only (used by the live scanner)."""
    last = len(df) - 1
    for i, sigs in iter_signals(df):
        if i == last:
            return sigs
    return []


# ═════════════════════════════════════════════
# SCAN
# ═════════════════════════════════════════════
fail_count = {s: 0 for s in SYMBOLS}
last_price = {}


def fmt_price(x: float) -> str:
    return f"{x:,.2f}"


def scan_symbol(symbol: str, state: dict) -> None:
    try:
        df = fetch_candles(symbol)
        if len(df) < ANCHOR_LEN + 50:
            raise RuntimeError(f"Not enough candles ({len(df)})")
        df = add_indicators(df)
        fail_count[symbol] = 0
    except Exception as e:  # noqa: BLE001
        fail_count[symbol] += 1
        log.error("%s data error (%d in a row): %s", symbol, fail_count[symbol], e)
        if fail_count[symbol] == 3:
            send_telegram(f"⚠️ {symbol}: data fetch failing 3 scans in a row.\n{str(e)[:200]}")
        return

    last_price[symbol] = float(df["close"].iloc[-1])
    signals = evaluate(df)
    candle_close = datetime.fromtimestamp(int(df["close_time"].iloc[-1]) / 1000, TZ)
    log.info("%s scanned | candle close %s | close %.2f | signals: %s",
             symbol, candle_close.strftime("%H:%M"), last_price[symbol],
             [s["key"] for s in signals] or "none")

    for s in signals:
        akey = f"{symbol}|{s['key']}"
        if state["alerts"].get(akey) == s["open_time"]:
            continue  # already alerted for this candle
        emoji = "🟢" if s["side"] == "LONG" else "🔴"
        msg = (f"{emoji} SETUP FOUND: {symbol}\n"
               f"Side: {s['side']}  ({s['model']})\n"
               f"Timeframe: {INTERVAL}\n"
               f"Candle close: {candle_close.strftime('%d %b %H:%M')} IST")
        if SEND_LEVELS:
            msg += (f"\nEntry: {fmt_price(s['entry'])}\n"
                    f"SL: {fmt_price(s['sl'])}\n"
                    f"TP: {fmt_price(s['tp'])}")
        if send_telegram(msg):
            state["alerts"][akey] = s["open_time"]
            today = datetime.now(TZ).strftime("%Y-%m-%d")
            sd = state.setdefault("signals_today", {})
            sd[today] = sd.get(today, 0) + 1
            save_state(state)
            log.info("ALERT sent: %s", akey)


# ═════════════════════════════════════════════
# HEARTBEAT + DAILY CLEANUP
# ═════════════════════════════════════════════
def uptime_str() -> str:
    d = timedelta(seconds=int(time.time() - START_TS))
    return f"{d.days}d {d.seconds // 3600}h {(d.seconds % 3600) // 60}m"


def mark_past_heartbeats(state: dict) -> None:
    """On startup, don't fire heartbeats whose time already passed today."""
    now = datetime.now(TZ)
    for hb in HEARTBEAT_TIMES:
        hh, mm = map(int, hb.split(":"))
        if now >= now.replace(hour=hh, minute=mm, second=0, microsecond=0):
            state["hb_sent"][f"{now:%Y-%m-%d} {hb}"] = True


def check_heartbeat(state: dict) -> None:
    now = datetime.now(TZ)
    for hb in HEARTBEAT_TIMES:
        hh, mm = map(int, hb.split(":"))
        key = f"{now:%Y-%m-%d} {hb}"
        if now >= now.replace(hour=hh, minute=mm, second=0, microsecond=0) and key not in state["hb_sent"]:
            today = now.strftime("%Y-%m-%d")
            prices = " | ".join(f"{s} {fmt_price(p)}" for s, p in last_price.items()) or "n/a"
            msg = (f"💚 Bot is running\n"
                   f"Time: {now:%d %b %H:%M} IST\n"
                   f"Uptime: {uptime_str()}\n"
                   f"Setups today: {state.get('signals_today', {}).get(today, 0)}\n"
                   f"{prices}")
            if send_telegram(msg):
                state["hb_sent"][key] = True
                save_state(state)
                log.info("Heartbeat sent (%s)", hb)


def daily_cleanup(state: dict) -> None:
    now = datetime.now(TZ)
    today = now.strftime("%Y-%m-%d")
    if state.get("last_cleanup") == today:
        return

    removed = 0
    cutoff = time.time() - CLEANUP_LOG_MAX_AGE_H * 3600
    for f in LOG_DIR.iterdir():
        if f.name == "bot.log":
            continue
        try:
            if f.is_file() and f.stat().st_mtime < cutoff:
                f.unlink()
                removed += 1
        except Exception as e:  # noqa: BLE001
            log.warning("cleanup could not delete %s: %s", f, e)

    # prune old state entries
    state["hb_sent"] = {k: v for k, v in state["hb_sent"].items() if k.startswith(today)}
    state["signals_today"] = {k: v for k, v in state.get("signals_today", {}).items() if k == today}
    min_ts = int((time.time() - 2 * 86400) * 1000)
    state["alerts"] = {k: v for k, v in state["alerts"].items() if v >= min_ts}

    state["last_cleanup"] = today
    save_state(state)
    gc.collect()
    log.info("Daily cleanup done (old log files removed: %d)", removed)


# ═════════════════════════════════════════════
# MAIN
# ═════════════════════════════════════════════
def handle_signal(signum, _frame):
    log.info("Received signal %s, shutting down", signum)
    stop_event.set()


def clear_screen() -> None:
    """Clear the console (only when running in a real terminal, not under systemd)."""
    if sys.stdout.isatty():
        os.system("cls" if os.name == "nt" else "clear")


def show_next_scan() -> None:
    nxt = datetime.fromtimestamp(next_scan_ts(), TZ)
    print(f"\n--- Next scan at {nxt:%H:%M:%S} IST | Ctrl+C to stop ---", flush=True)


def next_scan_ts() -> float:
    now = time.time()
    return (now // INTERVAL_SEC + 1) * INTERVAL_SEC + SCAN_DELAY_SEC


def main() -> None:
    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)

    state = load_state()
    mark_past_heartbeats(state)
    save_state(state)

    send_telegram(f"🚀 EMA scanner STARTED\n"
                  f"Pairs: {', '.join(SYMBOLS)}\n"
                  f"Timeframe: {INTERVAL}\n"
                  f"Time: {datetime.now(TZ):%d %b %H:%M} IST")
    log.info("Bot started")

    # no scan at startup: wait for the next 15m candle close
    show_next_scan()

    try:
        while not stop_event.is_set():
            target = next_scan_ts()
            while not stop_event.is_set() and time.time() < target:
                stop_event.wait(min(30, max(0.5, target - time.time())))
            if stop_event.is_set():
                break

            clear_screen()
            daily_cleanup(state)
            for s in SYMBOLS:
                scan_symbol(s, state)
            check_heartbeat(state)
            show_next_scan()
    except Exception as e:  # noqa: BLE001
        log.exception("Fatal error")
        send_telegram(f"❌ Bot CRASHED: {str(e)[:300]}\nsystemd will restart it.")
        sys.exit(1)
    finally:
        if stop_event.is_set():
            send_telegram(f"🔴 EMA scanner STOPPED\n"
                          f"Time: {datetime.now(TZ):%d %b %H:%M} IST\n"
                          f"Uptime: {uptime_str()}")
            log.info("Bot stopped")


if __name__ == "__main__":
    main()