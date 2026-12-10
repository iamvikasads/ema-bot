#!/usr/bin/env python3
"""
EMA Combined scanner (V4 Long / V4 Short / V3 Long / V3 Short / TL Long / TL Short)
Python port of the TradingView strategy "EMA Combined - V2 + V3 Long (15m)"
plus the "EMA 200 + Trendline Breakout Strategy" Pine script (TL Long / TL Short).

- Scans BTCUSDT and ETHUSDT on every closed 15m candle, 24x7
- Sends a Telegram message when a setup forms
- Sends start / stop messages and 2 heartbeats per day
- Cleans logs / old state once a day automatically
"""

import gc
import json
import shutil
import logging
import os
import signal
import sys
import threading
import time
from datetime import date, datetime, timedelta, time as dtime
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
# several people: TELEGRAM_CHAT_ID=111111111,222222222 in .env
TELEGRAM_CHAT_IDS = [c.strip() for c in os.getenv("TELEGRAM_CHAT_ID", "").replace(";", ",").split(",") if c.strip()]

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
REPORT_TIME = "00:00"         # daily report (yesterday) + weekly report (every Monday, last Mon-Sun)
TRADE_HISTORY_DAYS = 14       # safety net: closed trades older than this are always deleted
# Every Monday, right after the weekly report is sent, ALL old data is wiped (see weekly_cleanup)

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
ENABLE_TL_LONG = True         # trendline breakout above downtrend line
ENABLE_TL_SHORT = True        # trendline breakdown below uptrend line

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

# --- Trendline Breakout (port of Pine "EMA 200 + Trendline Breakout Strategy", TL-RR1.2) ---
# Ascending line = 2 pivot lows (higher low) -> alert when close breaks DOWN through it (TL Short)
# Descending line = 2 pivot highs (lower high) -> alert when close breaks UP through it (TL Long)
# No EMA / candle / momentum filters (same as the Pine script).
TL_PIVOT_LEFT = 3             # pivot left bars
TL_PIVOT_RIGHT = 3            # pivot right bars (pivot is confirmed this many bars late)
TL_MIN_GAP = 8                # min trendline length (candles between the 2 pivots)
TL_MAX_GAP = 80               # max trendline length
TL_MAX_AGE = 100              # a line is dropped this many bars after it was created
TL_MIN_SLOPE_PCT = 0.005      # min slope, % per bar
TL_TOLERANCE_ATR = 0.15       # closes may sit this far (x ATR) on the wrong side of the line
TL_ATR_LEN = 14
TL_RR = 1.2                   # TP = TL_RR x risk
TL_SL_BUF_ATR = 0.05          # SL = last swing +/- ATR x this
TL_MIN_TICK = 0.01            # min risk (Pine: syminfo.mintick; BTCUSDT / ETHUSDT = 0.01)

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
    """Send to every chat id. Returns True if at least one recipient got it."""
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_IDS:
        log.error("Telegram token/chat id missing in .env")
        return False
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    parts = [text[i:i + 4000] for i in range(0, len(text), 4000)] or [text]
    any_ok = False
    for chat_id in TELEGRAM_CHAT_IDS:
        ok = True
        for part in parts:
            sent = False
            for attempt in range(3):
                try:
                    r = requests.post(url, data={"chat_id": chat_id, "text": part}, timeout=15)
                    if r.status_code == 200:
                        sent = True
                        break
                    log.warning("Telegram HTTP %s for chat %s: %s", r.status_code, chat_id, r.text[:150])
                    if r.status_code in (400, 401, 403):
                        break  # permanent error (user never pressed Start / wrong id), no retry
                except Exception as e:  # noqa: BLE001
                    log.warning("Telegram error (chat %s): %s", chat_id, e)
                time.sleep(2 * (attempt + 1))
            ok = ok and sent
        any_ok = any_ok or ok
    return any_ok


# ═════════════════════════════════════════════
# STATE (dedupe + heartbeat bookkeeping)
# ═════════════════════════════════════════════
def load_state() -> dict:
    try:
        st = json.loads(STATE_FILE.read_text())
    except Exception:  # noqa: BLE001
        st = {}
    defaults = {"alerts": {}, "hb_sent": {}, "last_cleanup": "", "signals_today": {},
                "trades": [], "last_daily": "", "last_weekly": ""}
    for k, v in defaults.items():
        st.setdefault(k, v)
    return st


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
    df["tl_atr"] = rma(tr, TL_ATR_LEN)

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
# TRENDLINE BREAKOUT  (port of the Pine pivot / trendline logic)
# ═════════════════════════════════════════════
def trendline_breaks(df: pd.DataFrame) -> dict:
    """Walk the candles exactly like the Pine strategy and return
    {bar_index: {"TL_LONG"/"TL_SHORT": (side, model, entry, sl, tp, note)}}.

    Per bar, in the same order as Pine:
      1. confirm pivots (ta.pivothigh / ta.pivotlow, left/right bars)
      2. try to create a new line from the previous pivot to this one (only if none active)
      3. detect the first close through an active line (and line age ok)
      4. build entry / SL (last swing +/- ATR buffer) / TP (RR)
      5. deactivate the line once broken or too old
    """
    n = len(df)
    L, R = TL_PIVOT_LEFT, TL_PIVOT_RIGHT
    c, h, l = df["close"].values, df["high"].values, df["low"].values
    atr = df["tl_atr"].values
    out: dict = {}

    last_ph = last_pl = None
    last_ph_bar = last_pl_bar = None
    asc = None     # {"x1","y1","slope","created"}  support line (pivot lows)
    desc = None    # resistance line (pivot highs)

    def line_ok(x1, y1, x2, y2, i, ascending, tol):
        """Pine f_validateLine: every close from x1..i must stay on the right side of the line."""
        lookback = i - x1
        if not (0 < lookback <= 500):
            return False
        slope = (y2 - y1) / (x2 - x1)
        proj = y1 + slope * (np.arange(x1, i + 1) - x1)
        cl = c[x1:i + 1]
        return not np.any(cl < proj - tol) if ascending else not np.any(cl > proj + tol)

    for i in range(L + R, n):
        cb = i - R                                   # the bar the pivot sits on
        wl, wh = l[cb - L:cb + R + 1], h[cb - L:cb + R + 1]
        is_pl = l[cb] < wl[:L].min() and l[cb] <= wl[L + 1:].min()
        is_ph = h[cb] > wh[:L].max() and h[cb] >= wh[L + 1:].max()
        tol = atr[i] * TL_TOLERANCE_ATR

        # ---- ascending support line from pivot lows ----
        if is_pl:
            nb, npz = cb, l[cb]
            if last_pl is not None:
                gap = nb - last_pl_bar
                slope_pct = (npz - last_pl) / last_pl / gap * 100 if gap > 0 else 0.0
                if (npz > last_pl and TL_MIN_GAP <= gap <= TL_MAX_GAP
                        and slope_pct >= TL_MIN_SLOPE_PCT and asc is None):
                    proj = npz + (npz - last_pl) / gap * (i - nb)
                    if line_ok(last_pl_bar, last_pl, nb, npz, i, True, tol) and c[i] >= proj:
                        asc = {"x1": last_pl_bar, "y1": last_pl,
                               "slope": (npz - last_pl) / (nb - last_pl_bar), "created": i}
            last_pl, last_pl_bar = npz, nb

        # ---- descending resistance line from pivot highs ----
        if is_ph:
            nb, npz = cb, h[cb]
            if last_ph is not None:
                gap = nb - last_ph_bar
                slope_pct = (last_ph - npz) / last_ph / gap * 100 if gap > 0 else 0.0
                if (npz < last_ph and TL_MIN_GAP <= gap <= TL_MAX_GAP
                        and slope_pct >= TL_MIN_SLOPE_PCT and desc is None):
                    proj = npz + (npz - last_ph) / gap * (i - nb)
                    if line_ok(last_ph_bar, last_ph, nb, npz, i, False, tol) and c[i] <= proj:
                        desc = {"x1": last_ph_bar, "y1": last_ph,
                                "slope": (npz - last_ph) / (nb - last_ph_bar), "created": i}
            last_ph, last_ph_bar = npz, nb

        asc_p = asc["y1"] + asc["slope"] * (i - asc["x1"]) if asc else None
        desc_p = desc["y1"] + desc["slope"] * (i - desc["x1"]) if desc else None

        # ---- breakouts ----
        sigs = {}
        if (ENABLE_TL_SHORT and asc and i - asc["created"] <= TL_MAX_AGE and i > asc["created"]
                and c[i - 1] >= asc["y1"] + asc["slope"] * (i - 1 - asc["x1"]) and c[i] < asc_p
                and last_ph is not None):
            sl = last_ph + atr[i] * TL_SL_BUF_ATR
            risk = sl - c[i]
            if risk > TL_MIN_TICK:
                sigs["TL_SHORT"] = ("SHORT", "TL Short", c[i], sl, c[i] - risk * TL_RR,
                                    f"Broke below ascending trendline ({fmt_price(asc_p)})")
        if (ENABLE_TL_LONG and desc and i - desc["created"] <= TL_MAX_AGE and i > desc["created"]
                and c[i - 1] <= desc["y1"] + desc["slope"] * (i - 1 - desc["x1"]) and c[i] > desc_p
                and last_pl is not None):
            sl = last_pl - atr[i] * TL_SL_BUF_ATR
            risk = c[i] - sl
            if risk > TL_MIN_TICK:
                sigs["TL_LONG"] = ("LONG", "TL Long", c[i], sl, c[i] + risk * TL_RR,
                                   f"Broke above descending trendline ({fmt_price(desc_p)})")
        if sigs:
            out[i] = sigs

        # ---- deactivate broken / expired lines ----
        if asc and (i - asc["created"] > TL_MAX_AGE or (i > asc["created"] and c[i] < asc_p)):
            asc = None
        if desc and (i - desc["created"] > TL_MAX_AGE or (i > desc["created"] and c[i] > desc_p)):
            desc = None
    return out


# ═════════════════════════════════════════════
# STRATEGY LOGIC  (bar-by-bar, same as Pine)
# ═════════════════════════════════════════════
def iter_signals(df: pd.DataFrame):
    """Walk bar by bar (same as Pine). Yields (bar_index, [signals]) for every bar that has a signal."""
    n = len(df)
    o, h, l, c = (df[k].values for k in ("open", "high", "low", "close"))
    e9, e20, e200 = df["ema9"].values, df["ema20"].values, df["ema200"].values
    atr, adx = df["atr"].values, df["adx"].values
    tl_breaks = trendline_breaks(df)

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
        notes = {}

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

        # trendline signals are independent of the EMA models (never suppressed by priority)
        for k, v in tl_breaks.get(i, {}).items():
            picks[k] = v[:5]
            notes[k] = v[5]

        if "V4_LONG" in picks:
            v4l_count += 1
        if "V4_SHORT" in picks:
            v4s_count += 1

        if picks:
            out = []
            for key, (side, name, entry, sl, tp) in picks.items():
                out.append({"key": key, "side": side, "model": name,
                            "entry": entry, "sl": sl, "tp": tp,
                            "open_time": int(df["open_time"].iloc[i]),
                            "note": notes.get(key, "")})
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


def fmt_time(ms: int, fmt: str = "%d %b %H:%M") -> str:
    return datetime.fromtimestamp(ms / 1000, TZ).strftime(fmt)


def fmt_dur(ms: float) -> str:
    m = max(0, int(ms // 60000))
    h, m = divmod(m, 60)
    d, h = divmod(h, 24)
    if d:
        return f"{d}d {h}h {m}m"
    if h:
        return f"{h}h {m}m"
    return f"{m}m"


def fmt_r(x: float) -> str:
    return f"{x:+.2f}R"


def fmt_wr(x) -> str:
    return "-" if x is None else f"{x:.1f}%"


# ---------- open-trade monitor (checked on closed 15m candles only) ----------
def check_open_trades(symbol: str, df: pd.DataFrame, state: dict) -> None:
    first_open = int(df["open_time"].iloc[0])
    last_close = int(df["close_time"].iloc[-1]) + 1
    changed = False

    for t in state["trades"]:
        if t["symbol"] != symbol or t["status"] != "OPEN":
            continue

        # candles after the entry candle are no longer in our history window
        if first_open > t["open_time"] + INTERVAL_SEC * 1000:
            t.update(status="EXPIRED", close_time=last_close, r=0.0)
            send_telegram(f"⚠️ {symbol} {t['side']} ({t['model']}) opened {fmt_time(t['entry_time'])} IST "
                          f"could not be tracked (bot was offline too long). Result unknown.")
            changed = True
            continue

        is_long = t["side"] == "LONG"
        later = df[df["open_time"] > t["open_time"]]
        for row in later.itertuples(index=False):
            hit_sl = row.low <= t["sl"] if is_long else row.high >= t["sl"]
            hit_tp = row.high >= t["tp"] if is_long else row.low <= t["tp"]
            if not (hit_sl or hit_tp):
                continue

            result = "SL" if hit_sl else "TP"   # both in same candle -> SL (conservative)
            both = hit_sl and hit_tp
            exit_price = t["sl"] if result == "SL" else t["tp"]
            r = -1.0 if result == "SL" else float(t["rr"])
            pct = (exit_price - t["entry"]) / t["entry"] * 100 * (1 if is_long else -1)
            close_ms = int(row.close_time) + 1
            t.update(status=result, close_time=close_ms, close_price=float(exit_price), r=round(r, 2))

            icon = "✅ TP HIT" if result == "TP" else "❌ SL HIT"
            msg = (f"{icon}: {symbol} {t['side']} ({t['model']})\n"
                   f"Entry: {fmt_price(t['entry'])}\n"
                   f"{'TP' if result == 'TP' else 'SL'}: {fmt_price(exit_price)}\n"
                   f"Result: {fmt_r(t['r'])} ({pct:+.2f}%)\n"
                   f"Closed: {fmt_time(close_ms)} IST\n"
                   f"Duration: {fmt_dur(close_ms - t['entry_time'])}")
            if both:
                msg += "\nNote: SL and TP both touched in the same candle, counted as SL."
            send_telegram(msg)
            log.info("TRADE CLOSED %s -> %s (%s)", t["id"], result, fmt_r(t["r"]))
            changed = True
            break

    if changed:
        save_state(state)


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

    # 1) update trades that are already open (TP / SL check on closed candles)
    check_open_trades(symbol, df, state)

    # 2) look for new setups on the last closed candle
    signals = evaluate(df)
    close_ms = int(df["close_time"].iloc[-1]) + 1
    log.info("%s scanned | candle close %s | close %.2f | signals: %s",
             symbol, fmt_time(close_ms, "%H:%M"), last_price[symbol],
             [s["key"] for s in signals] or "none")

    known = {t["id"] for t in state["trades"]}
    for s in signals:
        tid = f"{symbol}|{s['key']}|{s['open_time']}"
        if tid in known:
            continue  # already alerted for this candle
        risk = abs(s["entry"] - s["sl"])
        rr = abs(s["tp"] - s["entry"]) / risk if risk > 0 else 0.0
        state["trades"].append({
            "id": tid, "symbol": symbol, "key": s["key"], "model": s["model"], "side": s["side"],
            "entry": float(s["entry"]), "sl": float(s["sl"]), "tp": float(s["tp"]), "rr": round(rr, 2),
            "open_time": int(s["open_time"]), "entry_time": close_ms,
            "status": "OPEN", "close_time": None, "close_price": None, "r": None,
        })

        emoji = "🟢" if s["side"] == "LONG" else "🔴"
        msg = (f"{emoji} SETUP FOUND: {symbol}\n"
               f"Side: {s['side']}  ({s['model']})\n"
               f"Timeframe: {INTERVAL}\n"
               f"Candle close: {fmt_time(close_ms)} IST")
        if SEND_LEVELS:
            msg += (f"\nEntry: {fmt_price(s['entry'])}\n"
                    f"SL: {fmt_price(s['sl'])}\n"
                    f"TP: {fmt_price(s['tp'])}")
        if s.get("note"):
            msg += f"\n{s['note']}"
        send_telegram(msg)
        today = datetime.now(TZ).strftime("%Y-%m-%d")
        sd = state.setdefault("signals_today", {})
        sd[today] = sd.get(today, 0) + 1
        save_state(state)
        log.info("ALERT sent + tracking: %s", tid)


# ═════════════════════════════════════════════
# DAILY / WEEKLY REPORTS
# ═════════════════════════════════════════════
MODEL_NAMES = ["V4 Long", "V4 Short", "V3 Long", "V3 Short", "TL Long", "TL Short"]


def day_range(d0: date, d1: date) -> tuple:
    s = datetime.combine(d0, dtime(0, 0), tzinfo=TZ)
    e = datetime.combine(d1, dtime(0, 0), tzinfo=TZ)
    return int(s.timestamp() * 1000), int(e.timestamp() * 1000)


def summarize(trs: list) -> dict:
    wins = [t for t in trs if t["status"] == "TP"]
    losses = [t for t in trs if t["status"] == "SL"]
    n = len(wins) + len(losses)
    gw = sum(t["r"] for t in wins)
    gl = -sum(t["r"] for t in losses)
    durs = [t["close_time"] - t["entry_time"] for t in wins + losses]
    return {
        "tp": len(wins), "sl": len(losses), "n": n,
        "wr": len(wins) * 100.0 / n if n else None,
        "net": gw - gl,
        "pf": gw / gl if gl > 0 else None,
        "avg_win": gw / len(wins) if wins else None,
        "avg_loss": -gl / len(losses) if losses else None,
        "avg_dur": sum(durs) / len(durs) if durs else None,
    }


def split_trades(state: dict, start_ms: int, end_ms: int) -> tuple:
    trades = state["trades"]
    setups = [t for t in trades if start_ms <= t["entry_time"] < end_ms]
    closed = [t for t in trades if t["status"] in ("TP", "SL") and t["close_time"]
              and start_ms <= t["close_time"] < end_ms]
    return setups, closed


def group_lines(setups: list, closed: list, keyfn, labels: list) -> list:
    lines = []
    for label in labels:
        su = [t for t in setups if keyfn(t) == label]
        cl = [t for t in closed if keyfn(t) == label]
        if not su and not cl:
            continue
        s = summarize(cl)
        lines.append(f"{label}: setups {len(su)} | TP {s['tp']} | SL {s['sl']} | "
                     f"WR {fmt_wr(s['wr'])} | {fmt_r(s['net'])}")
    return lines or ["-"]


def open_lines(state: dict) -> list:
    op = [t for t in state["trades"] if t["status"] == "OPEN"]
    lines = [f"Open trades now: {len(op)}"]
    for t in op[:10]:
        lines.append(f"• {t['symbol']} {t['side']} ({t['model']}) entry {fmt_price(t['entry'])} | "
                     f"SL {fmt_price(t['sl'])} | TP {fmt_price(t['tp'])}")
    return lines


def daily_report(state: dict, day: date) -> str:
    start_ms, end_ms = day_range(day, day + timedelta(days=1))
    setups, closed = split_trades(state, start_ms, end_ms)
    s = summarize(closed)
    lines = ["📊 DAILY REPORT", f"Date: {day:%d %b %Y} (IST)", "",
             f"Setups found: {len(setups)}",
             f"Trades closed: {s['n']}  (✅ TP {s['tp']} | ❌ SL {s['sl']})",
             f"Win rate: {fmt_wr(s['wr'])}",
             f"Net result: {fmt_r(s['net'])}", "",
             "By pair:"]
    lines += group_lines(setups, closed, lambda t: t["symbol"], SYMBOLS)
    lines += ["", "By model:"]
    lines += group_lines(setups, closed, lambda t: t["model"], MODEL_NAMES)
    lines += [""] + open_lines(state)
    lines += ["", "Closed = trades that hit TP/SL that day (may include setups from earlier days)."]
    return "\n".join(lines)


def weekly_report(state: dict, week_start: date) -> str:
    week_end = week_start + timedelta(days=7)
    start_ms, end_ms = day_range(week_start, week_end)
    setups, closed = split_trades(state, start_ms, end_ms)
    s = summarize(closed)

    streak = best = 0
    for t in sorted(closed, key=lambda x: x["close_time"]):
        if t["status"] == "SL":
            streak += 1
            best = max(best, streak)
        else:
            streak = 0

    open_n = sum(1 for t in state["trades"] if t["status"] == "OPEN")
    last_day = week_end - timedelta(days=1)
    pf_txt = "-" if s["pf"] is None else format(s["pf"], ".2f")
    avg_win_txt = "-" if s["avg_win"] is None else fmt_r(s["avg_win"])
    avg_loss_txt = "-" if s["avg_loss"] is None else fmt_r(s["avg_loss"])
    avg_dur_txt = "-" if s["avg_dur"] is None else fmt_dur(s["avg_dur"])
    lines = ["📅 WEEKLY REPORT", f"Week: {week_start:%d %b} – {last_day:%d %b %Y} (IST)", "",
             f"Total setups captured: {len(setups)}",
             f"Trades closed: {s['n']}  (✅ TP {s['tp']} | ❌ SL {s['sl']})",
             f"Still open: {open_n}",
             f"Win rate: {fmt_wr(s['wr'])}",
             f"Net result: {fmt_r(s['net'])}",
             f"Profit factor: {pf_txt}",
             f"Avg win: {avg_win_txt} | Avg loss: {avg_loss_txt}",
             f"Avg trade duration: {avg_dur_txt}",
             f"Longest losing streak: {best}", "",
             "By pair:"]
    lines += group_lines(setups, closed, lambda t: t["symbol"], SYMBOLS)
    lines += ["", "By model:"]
    lines += group_lines(setups, closed, lambda t: t["model"], MODEL_NAMES)
    lines += ["", "Long vs Short:"]
    lines += group_lines(setups, closed, lambda t: t["side"], ["LONG", "SHORT"])
    lines += ["", "Day by day:"]
    for i in range(7):
        d = week_start + timedelta(days=i)
        ds, de = day_range(d, d + timedelta(days=1))
        su = [t for t in setups if ds <= t["entry_time"] < de]
        cl = [t for t in closed if ds <= t["close_time"] < de]
        sd = summarize(cl)
        lines.append(f"{d:%a %d %b}: setups {len(su)} | TP {sd['tp']} | SL {sd['sl']} | {fmt_r(sd['net'])}")
    lines += ["", "Result in R (1R = distance from entry to SL). Win rate counts trades closed in the week."]
    return "\n".join(lines)


def weekly_cleanup(state: dict, cutoff_ms: int) -> None:
    """Wipe old data after the weekly report. Open trades and report markers are kept."""
    before = len(state["trades"])
    state["trades"] = [t for t in state["trades"]
                       if t["status"] == "OPEN" or (t["close_time"] or 0) >= cutoff_ms]
    trades_removed = before - len(state["trades"])

    files_removed, freed = 0, 0
    for f in LOG_DIR.iterdir():
        if f.name == "bot.log":
            continue
        try:
            if f.is_file():
                freed += f.stat().st_size
                f.unlink()
                files_removed += 1
        except Exception as e:  # noqa: BLE001
            log.warning("weekly cleanup could not delete %s: %s", f, e)
    try:  # empty the current log file too
        freed += (LOG_DIR / "bot.log").stat().st_size
        _fh.acquire()
        try:
            _fh.flush()
            _fh.stream.seek(0)
            _fh.stream.truncate()
        finally:
            _fh.release()
    except Exception as e:  # noqa: BLE001
        log.warning("weekly cleanup could not empty bot.log: %s", e)
    for name in ("data", "__pycache__"):   # backtest cache + python cache (regenerated when needed)
        shutil.rmtree(BASE_DIR / name, ignore_errors=True)

    today = datetime.now(TZ).strftime("%Y-%m-%d")
    state["alerts"] = {}
    state["hb_sent"] = {k: v for k, v in state["hb_sent"].items() if k.startswith(today)}
    state["signals_today"] = {k: v for k, v in state.get("signals_today", {}).items() if k == today}
    save_state(state)
    gc.collect()
    log.info("Weekly cleanup done: %d trades, %d log files (%.1f KB) removed", trades_removed, files_removed, freed / 1024)
    send_telegram(f"🧹 Weekly cleanup done\n"
                  f"Old trades deleted: {trades_removed}\n"
                  f"Log files deleted: {files_removed + 1}\n"
                  f"Open trades kept: {sum(1 for t in state['trades'] if t['status'] == 'OPEN')}")


def report_due(now: datetime) -> bool:
    hh, mm = map(int, REPORT_TIME.split(":"))
    return now >= now.replace(hour=hh, minute=mm, second=0, microsecond=0)


def init_reports(state: dict) -> None:
    """First start: don't send reports for periods the bot did not run."""
    today = datetime.now(TZ).date()
    if not state.get("last_daily"):
        state["last_daily"] = (today - timedelta(days=1)).isoformat()
    if not state.get("last_weekly"):
        state["last_weekly"] = (today - timedelta(days=today.weekday() + 7)).isoformat()


def check_reports(state: dict) -> None:
    now = datetime.now(TZ)
    if not report_due(now):
        return
    today = now.date()

    yday = today - timedelta(days=1)
    if state.get("last_daily") != yday.isoformat():
        if send_telegram(daily_report(state, yday)):
            state["last_daily"] = yday.isoformat()
            save_state(state)
            log.info("Daily report sent for %s", yday)

    week_start = today - timedelta(days=today.weekday() + 7)   # last full Mon-Sun week
    if state.get("last_weekly") != week_start.isoformat():
        if send_telegram(weekly_report(state, week_start)):
            state["last_weekly"] = week_start.isoformat()
            save_state(state)
            log.info("Weekly report sent for week starting %s", week_start)
            weekly_cleanup(state, day_range(week_start, week_start + timedelta(days=7))[1])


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
                   f"Open trades: {sum(1 for t in state['trades'] if t['status'] == 'OPEN')}\n"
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
    state["alerts"] = {}
    keep_ts = int((time.time() - TRADE_HISTORY_DAYS * 86400) * 1000)
    before = len(state["trades"])
    state["trades"] = [t for t in state["trades"]
                       if t["status"] == "OPEN" or (t["close_time"] or 0) >= keep_ts]
    log.info("Trade history pruned: %d -> %d", before, len(state["trades"]))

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
    init_reports(state)
    save_state(state)

    send_telegram(f"🚀 EMA scanner STARTED\n"
                  f"Pairs: {', '.join(SYMBOLS)}\n"
                  f"Timeframe: {INTERVAL}\n"
                  f"Open trades being tracked: {sum(1 for t in state['trades'] if t['status'] == 'OPEN')}\n"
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
            check_reports(state)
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