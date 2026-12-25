#!/usr/bin/env python3
"""
BTC-only EMA + Supertrend scanner; 15m 1R / 15m 2R / 5m 1R.

- Scans confirmed 5m and 15m candles at their respective closes, 24x7
- Sends a Telegram alert (entry / SL / TP) when a setup forms, one open trade per profile
- Tracks TP / SL, sends heartbeats and daily / weekly reports
- Alerts only: it does not place orders
"""

import gc
import json
import shutil
from queue import SimpleQueue, Empty
import logging
import os
import signal
import sys
import threading
import time
from datetime import date, datetime, timedelta, time as dtime
from dataclasses import dataclass, field, replace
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
# News reminders use their own clock/cache; trading alerts are unaffected.
NEWS_ALERTS_ENABLED = os.getenv("NEWS_ALERTS_ENABLED", "true").strip().lower() in {"1", "true", "yes", "on"}
# Enable sending calendar data to groups only if you have distribution permission.
NEWS_SHARE_GROUPS = os.getenv("NEWS_SHARE_GROUPS", "false").strip().lower() in {"1", "true", "yes", "on"}

SYMBOLS = ["BTCUSDT"]
INTERVAL = "15m"
INTERVAL_SEC = 15 * 60
SCAN_INTERVAL_SEC = 5 * 60
FRAME_SECONDS = {"5m": 300, "15m": 900}
SCAN_DELAY_SEC = 5            # wait a few seconds after candle close before scanning
CANDLES = 1000                # each timeframe; complete hourly candles reconstructed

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

# --- Independent strategy profiles (input defaults from supplied Pine files) ---
# Keep report categories / IDs compatible with previously saved trades.
MODEL_LONG, MODEL_SHORT = "EMA-ST Long", "EMA-ST Short"


@dataclass(frozen=True)
class IndicatorSettings:
    ema_len: int = 20
    st_atr_len: int = 10
    st_factor: float = 3.0
    atr_len: int = 14
    adx_len: int = 14
    adx_smoothing: int = 14
    htf_ema_len: int = 50


@dataclass(frozen=True)
class EntryFilters:
    previous_break: bool
    min_adx: float
    use_htf: bool
    use_adx: bool = True


@dataclass(frozen=True)
class StrategySettings:
    pullback: EntryFilters
    ema_break: EntryFilters
    use_ema_slope: bool
    indicators: IndicatorSettings = field(default_factory=IndicatorSettings)
    allow_ema_break: bool = True
    slope_bars: int = 5
    touch_buffer_atr: float = 0.1
    setup_expiry: int = 3
    min_body_pct: float = 55.0
    min_range_atr: float = 0.5
    close_strength_pct: float = 70.0
    rr: float = 1.0
    sl_buffer_atr: float = 0.1
    max_sl_points: float = 800.0
    use_max_sl_pct: bool = False
    max_sl_pct: float = 2.0
    min_tick: float = 0.01
    use_time_filter: bool = False
    block_start: int = 8 * 60
    block_end: int = 12 * 60 + 30


BTC_STRATEGY = StrategySettings(
    pullback=EntryFilters(previous_break=False, min_adx=20.0, use_htf=True),
    ema_break=EntryFilters(previous_break=True, min_adx=25.0, use_htf=False),
    use_ema_slope=False,
)
STRATEGIES = {"BTCUSDT": BTC_STRATEGY}

@dataclass(frozen=True)
class Profile:
    key: str
    interval: str
    settings: StrategySettings
    route: str

    @property
    def label(self):
        return f"{self.interval.upper()} 1:{self.settings.rr:g}"

TELEGRAM_PROFILE = "15M_1R"

PROFILES = {
    "15M_1R": Profile("15M_1R", "15m", BTC_STRATEGY, "15M_1R"),
    "15M_2R": Profile("15M_2R", "15m", replace(BTC_STRATEGY, rr=2.0), "15M_2R"),
    "5M": Profile("5M", "5m", BTC_STRATEGY, "5M"),
}

# Open and closed trades from the old bot remain identifiable without changing
# their saved targets. Non-1R legacy trades cannot block a new profile.
def trade_profile(t):
    if t.get("profile") in PROFILES or t.get("profile") == "LEGACY":
        return t["profile"]
    return "15M_1R" if abs(float(t.get("rr", 0)) - 1.0) < 1e-6 else "LEGACY"

def profile_label(t):
    key = trade_profile(t)
    return PROFILES[key].label if key in PROFILES else "15M legacy"

def upgrade_state(st):
    st["trades"] = [t for t in st.get("trades", []) if t.get("symbol") == "BTCUSDT"
                    and t.get("model") in (MODEL_LONG, MODEL_SHORT)]
    for t in st["trades"]:
        t["profile"] = trade_profile(t)
        t["interval"] = PROFILES[t["profile"]].interval if t["profile"] in PROFILES else "15m"
    return st

# Shared default indicator values; individual strategy profiles may override.
DEFAULT_INDICATORS = IndicatorSettings()

# --- position size ---
RISK_USD = 30.0               # money lost if SL is hit
INCLUDE_FEES = True           # True = SL loss + fees stays within RISK_USD
FEE_PCT = 0.05                # exchange fee per side, % (check your exchange)
# Coins in 1 lot on YOUR exchange, e.g. {"BTCUSDT": 0.001}.
# Check the contract details first. None = show only the quantity in coins.
LOT_SIZE = {"BTCUSDT": None}
QTY_DECIMALS = 3              # quantity is rounded DOWN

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
trend_startup_pending: set[str] = set()
startup_trend_queue = SimpleQueue()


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
                    log.warning("Telegram error (chat %s): %s", chat_id, type(e).__name__)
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
    return upgrade_state(st)


def save_state(state: dict) -> None:
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state))
    tmp.replace(STATE_FILE)


# ═════════════════════════════════════════════
# DATA
# ═════════════════════════════════════════════
def fetch_candles(symbol: str, interval: str = INTERVAL) -> pd.DataFrame:
    last_err = None
    for base in BINANCE_URLS:
        try:
            r = requests.get(
                f"{base}/api/v3/klines",
                params={"symbol": symbol, "interval": interval, "limit": CANDLES},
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
    """Wilder RMA, seeded with the first n valid observations' SMA (Pine ta.rma)."""
    values = s.to_numpy(dtype=float)
    out = np.full(len(values), np.nan)
    seed, count, last = 0.0, 0, np.nan
    for i, val in enumerate(values):
        if np.isfinite(val):
            if count < n:
                seed += val
                count += 1
                if count == n:
                    last = seed / n
            else:
                last = (val + (n - 1) * last) / n
        out[i] = last
    return pd.Series(out, index=s.index)


def previous_hour_context(df: pd.DataFrame, ema_len: int = 50, interval: str = INTERVAL) -> tuple[pd.Series, pd.Series]:
    """Pine security("60", close[1]/EMA50[1], lookahead_on).

    Build full UTC hourly candles from the same 5m or 15m fetch. For each
    bar, use ONLY the hour preceding its OPEN time (not its close time).
    Thus the 10:45 bar closing at 11:00 still uses the 09:00-10:00 hour.
    Missing / incomplete hours are not used as valid higher-timeframe data.
    """
    hour_ms = 3_600_000
    quarter_ms = FRAME_SECONDS[interval] * 1000
    opening = df["open_time"].astype("int64")
    hour = opening // hour_ms * hour_ms
    data = pd.DataFrame({"hour": hour, "open_time": opening,
                         "close_time": df["close_time"], "close": df["close"]})
    hourly = {}
    for start, group in data.groupby("hour", sort=True):
        group = group.sort_values("open_time")
        expected = np.arange(start, start + hour_ms, quarter_ms)
        if (len(group) == hour_ms // quarter_ms
                and np.array_equal(group["open_time"].to_numpy(), expected)
                and np.array_equal(group["close_time"].to_numpy(), expected + quarter_ms - 1)):
            hourly[start] = float(group["close"].iloc[-1])
    closes = pd.Series(hourly, dtype=float).sort_index()
    ema50 = closes.ewm(span=ema_len, adjust=False).mean()
    previous_hour = hour - hour_ms
    return previous_hour.map(closes), previous_hour.map(ema50)


def add_indicators(df: pd.DataFrame, settings: IndicatorSettings = DEFAULT_INDICATORS, interval: str = INTERVAL) -> pd.DataFrame:
    c, h, l = df["close"], df["high"], df["low"]
    df["ema"] = c.ewm(span=settings.ema_len, adjust=False).mean()
    prev_c = c.shift(1)
    tr = pd.concat([h - l, (h - prev_c).abs(), (l - prev_c).abs()], axis=1).max(axis=1)
    df["atr"] = rma(tr, settings.atr_len)

    # ta.supertrend: direction -1 = green, +1 = red.
    st_atr = rma(tr, settings.st_atr_len).to_numpy()
    hl2 = ((h + l) / 2).to_numpy()
    upper, lower = hl2 + settings.st_factor * st_atr, hl2 - settings.st_factor * st_atr
    close = c.to_numpy()
    line = np.full(len(df), np.nan)
    direction = np.ones(len(df))
    for i in range(len(df)):
        if not np.isfinite(st_atr[i]):
            continue
        if i == 0 or not np.isfinite(st_atr[i - 1]):
            line[i] = upper[i]
            continue
        if not (lower[i] > lower[i - 1] or close[i - 1] < lower[i - 1]):
            lower[i] = lower[i - 1]
        if not (upper[i] < upper[i - 1] or close[i - 1] > upper[i - 1]):
            upper[i] = upper[i - 1]
        if direction[i - 1] == 1:
            direction[i] = -1 if close[i] > upper[i] else 1
        else:
            direction[i] = 1 if close[i] < lower[i] else -1
        line[i] = lower[i] if direction[i] == -1 else upper[i]
    df["st"], df["st_dir"] = line, direction

    # ta.dmi(14, 14): first directional movement is undefined.
    up, down = h.diff(), -l.diff()
    plus_dm = pd.Series(np.where((up > down) & (up > 0), up, 0.0), index=df.index).where(up.notna())
    minus_dm = pd.Series(np.where((down > up) & (down > 0), down, 0.0), index=df.index).where(down.notna())
    trur = rma(tr.where(prev_c.notna()), settings.adx_len)
    plus = (100 * rma(plus_dm, settings.adx_len) / trur).mask(trur == 0, 0)
    minus = (100 * rma(minus_dm, settings.adx_len) / trur).mask(trur == 0, 0)
    total = (plus + minus).replace(0, 1)
    df["adx"] = 100 * rma((plus - minus).abs() / total, settings.adx_smoothing)
    df["htf_close"], df["htf_ema"] = previous_hour_context(df, settings.htf_ema_len, interval)
    return df


# ═════════════════════════════════════════════
# STRATEGY LOGIC  (bar-by-bar, same as Pine)
# ═════════════════════════════════════════════
def trade_closed(pos, o: float, h: float, l: float) -> bool:
    d, sl, tp = pos
    if d * (o - sl) <= 0 or d * (o - tp) >= 0:
        return True
    return (l <= sl or h >= tp) if d == 1 else (h >= sl or l <= tp)


def iter_signals(df: pd.DataFrame, symbol: str, cfg: StrategySettings | None = None):
    """Replay the candles like the Pine strategy (including its one open position).
    Yields (bar_index, [signal]) for every bar where Pine would enter."""
    o, h, l, c = (df[k].values for k in ("open", "high", "low", "close"))
    ema, atr, adx = df["ema"].values, df["atr"].values, df["adx"].values
    st, st_dir = df["st"].values, df["st_dir"].values
    close_ms = df["close_time"].values
    htf_close, htf_ema = df["htf_close"].values, df["htf_ema"].values
    cfg = cfg or STRATEGIES[symbol]
    armed = {1: None, -1: None}      # bar where the pullback was seen
    pos = None                       # (direction, sl, tp)

    for i in range(1, len(df)):
        if pos and trade_closed(pos, o[i], h[i], l[i]):
            pos = None

        if not (np.isfinite(st[i]) and np.isfinite(atr[i])):
            continue
        d = 1 if st_dir[i] < 0 else -1
        if st_dir[i] != st_dir[i - 1]:
            armed = {1: None, -1: None}

        buf = atr[i] * cfg.touch_buffer_atr
        near = l[i] <= ema[i] + buf and h[i] >= ema[i] - buf
        if pos is None and near and d * (c[i - 1] - ema[i - 1]) > 0:
            armed[d] = i

        for k in (1, -1):
            if armed[k] is not None and (i - armed[k] > cfg.setup_expiry or k != d or k * (c[i] - st[i]) <= 0):
                armed[k] = None

        if pos:
            continue
        if cfg.use_time_filter:
            t = datetime.fromtimestamp((int(close_ms[i]) + 1) / 1000, TZ)
            minute = t.hour * 60 + t.minute
            blocked = ((cfg.block_start <= minute < cfg.block_end) if cfg.block_start < cfg.block_end
                       else (minute >= cfg.block_start or minute < cfg.block_end) if cfg.block_start > cfg.block_end
                       else False)
            if blocked:
                continue
        if cfg.use_ema_slope and (i < cfg.slope_bars or not d * (ema[i] - ema[i - cfg.slope_bars]) > 0):
            continue

        # Pine: independent filters for each model; do NOT require both
        # models to pass the same ADX / HTF / previous-candle conditions.
        prev_break = c[i] > h[i - 1] if d == 1 else c[i] < l[i - 1]

        def passes(filters: EntryFilters) -> bool:
            return ((not filters.previous_break or prev_break)
                    and (not filters.use_adx or adx[i] >= filters.min_adx)
                    and (not filters.use_htf or d * (htf_close[i] - htf_ema[i]) > 0))

        pullback = armed[d] is not None and passes(cfg.pullback)
        ema_break = (cfg.allow_ema_break
                     and d * (c[i - 1] - ema[i - 1]) <= 0
                     and passes(cfg.ema_break))
        setup = pullback or ema_break
        touched = (l[i] <= ema[i] <= h[i]) or (l[i - 1] <= ema[i - 1] <= h[i - 1])
        rng = h[i] - l[i]
        if not (setup and touched and rng > 0):
            continue
        close_pos = (c[i] - l[i]) / rng if d == 1 else (h[i] - c[i]) / rng
        strong = (d * (c[i] - o[i]) > 0
                  and abs(c[i] - o[i]) / rng * 100 >= cfg.min_body_pct
                  and close_pos * 100 >= cfg.close_strength_pct
                  and rng >= atr[i] * cfg.min_range_atr)
        if not (strong and d * (c[i] - ema[i]) > 0):
            continue

        sl = st[i] - d * atr[i] * cfg.sl_buffer_atr
        risk = d * (c[i] - sl)
        if not cfg.min_tick < risk <= cfg.max_sl_points:
            continue
        if cfg.use_max_sl_pct and not risk / c[i] * 100 <= cfg.max_sl_pct:
            continue

        tp = c[i] + d * risk * cfg.rr
        pos = (d, sl, tp)
        armed = {1: None, -1: None}
        yield i, [{"key": "ST_LONG" if d == 1 else "ST_SHORT",
                   "side": "LONG" if d == 1 else "SHORT",
                   "model": MODEL_LONG if d == 1 else MODEL_SHORT,
                   "entry_model": "EMA Pullback + EMA Break" if pullback and ema_break else
                                  "EMA Pullback" if pullback else "EMA Break",
                   "entry": c[i], "sl": sl, "tp": tp,
                   "open_time": int(df["open_time"].iloc[i])}]


def evaluate(df: pd.DataFrame, symbol: str, cfg: StrategySettings | None = None) -> list[dict]:
    """Signals on the LAST closed bar only (used by the live scanner)."""
    last = len(df) - 1
    for i, sigs in iter_signals(df, symbol, cfg):
        if i == last:
            return sigs
    return []


def size_lines(symbol: str, entry: float, sl: float) -> str:
    """Position size so that hitting SL costs RISK_USD."""
    coin = symbol.replace("USDT", "")
    per_coin = abs(entry - sl)
    if INCLUDE_FEES:
        per_coin += (entry + sl) * FEE_PCT / 100
    qty = RISK_USD / per_coin
    lot = LOT_SIZE.get(symbol)
    if lot:
        lots = int(qty / lot + 1e-9)
        qty = lots * lot
        size = f"Lots: {lots}  ({qty:g} {coin})"
    else:
        step = 10 ** QTY_DECIMALS
        qty = int(qty * step + 1e-9) / step
        size = f"Qty: {qty:.{QTY_DECIMALS}f} {coin}"
    if qty <= 0:
        return f"Size: SL too wide for ${RISK_USD:g} risk, skip this trade"
    fees = "incl. fees" if INCLUDE_FEES else "before fees"
    return (f"SL points: {abs(entry - sl):,.2f}\n"
            f"{size}\n"
            f"Loss at SL: ${qty * per_coin:.2f} ({fees})")


# ═════════════════════════════════════════════
# SCAN
# ═════════════════════════════════════════════
fail_count = {f: 0 for f in FRAME_SECONDS}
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
def check_open_trades(symbol: str, df: pd.DataFrame, state: dict, interval: str = INTERVAL) -> None:
    first_open = int(df["open_time"].iloc[0])
    last_close = int(df["close_time"].iloc[-1]) + 1
    changed = False

    for t in state["trades"]:
        if t["symbol"] != symbol or t["status"] != "OPEN" or t.get("interval", "15m") != interval:
            continue

        # candles after the entry candle are no longer in our history window
        if first_open > t["open_time"] + FRAME_SECONDS[interval] * 1000:
            t.update(status="EXPIRED", close_time=last_close, r=0.0)
            trade_update(t, f"⚠️ {symbol} {profile_label(t)} {t['side']} opened {fmt_time(t['entry_time'])} IST "
                         "could not be tracked (bot was offline too long). Result unknown.")
            changed = True
            continue

        is_long = t["side"] == "LONG"
        later = df[df["open_time"] > t["open_time"]]
        for row in later.itertuples(index=False):
            hit_sl = row.low <= t["sl"] if is_long else row.high >= t["sl"]
            hit_tp = row.high >= t["tp"] if is_long else row.low <= t["tp"]
            # Compatibility: already-open V10 trades keep their saved soft stop.
            soft_hit = "soft" in t and (row.close < t["soft"] if is_long else row.close > t["soft"])
            if not (hit_sl or hit_tp or soft_hit):
                continue

            result = "SL" if hit_sl or (soft_hit and not hit_tp) else "TP"   # both in same candle -> SL (conservative)
            both = hit_sl and hit_tp
            exit_price = (t["sl"] if hit_sl else row.close) if result == "SL" else t["tp"]
            r = (exit_price - t["entry"]) * (1 if is_long else -1) / abs(t["entry"] - t["sl"])
            pct = (exit_price - t["entry"]) / t["entry"] * 100 * (1 if is_long else -1)
            close_ms = int(row.close_time) + 1
            t.update(status=result, close_time=close_ms, close_price=float(exit_price), r=round(r, 2))

            icon = "✅ TP HIT" if result == "TP" else "❌ SL HIT"
            msg = (f"{icon}: {symbol} {t['side']} ({t['model']})\n"
                   f"Strategy: {profile_label(t)} | Trade ID: {t['id']}\n"
                   f"Entry: {fmt_price(t['entry'])}\n"
                   f"{'TP' if result == 'TP' else 'SL'}: {fmt_price(exit_price)}\n"
                   f"Result: {fmt_r(t['r'])} ({pct:+.2f}%)\n"
                   f"Closed: {fmt_time(close_ms)} IST\n"
                   f"Duration: {fmt_dur(close_ms - t['entry_time'])}")
            if both:
                msg += "\nNote: SL and TP both touched in the same candle, counted as SL."
            trade_update(t, msg)
            log.info("TRADE CLOSED %s -> %s (%s)", t["id"], result, fmt_r(t["r"]))
            changed = True
            break

    if changed:
        save_state(state)


def notify(route: str, msg: str, event_key=None, *, telegram=True, telegram_text=None) -> bool:
    """Discord retains every profile; only 15M 1R strategy alerts go to Telegram."""
    discord_ok = enqueue(route, msg, event_key)
    telegram_ok = False
    if telegram and (route not in PROFILES or route == TELEGRAM_PROFILE):
        telegram_ok = send_telegram(msg if telegram_text is None else telegram_text)
    return discord_ok or telegram_ok


def trade_update(t, msg):
    key = f"result|{t['id']}|{t['status']}"
    profile = trade_profile(t)
    if profile in PROFILES:
        enqueue(PROFILES[profile].route, msg, key)
    notify("TRADES", msg, key, telegram=profile == TELEGRAM_PROFILE)


def scan_profile(profile: Profile, df: pd.DataFrame, state: dict):
    symbol = "BTCUSDT"
    signals = evaluate(df, symbol, profile.settings)
    close_ms = int(df["close_time"].iloc[-1]) + 1
    log.info("%s %s scanned | candle close %s | close %.2f | signals: %s",
             symbol, profile.label, fmt_time(close_ms, "%H:%M"), df.close.iloc[-1],
             [s["key"] for s in signals] or "none")
    for s in signals:
        tid = f"{symbol}|{profile.key}|{s['key']}|{s['open_time']}"
        if any(t["id"] == tid or (
                trade_profile(t) == profile.key and
                (t["status"] == "OPEN" or t["open_time"] == s["open_time"]))
                for t in state["trades"]):
            continue
        t = {
            "id": tid, "symbol": symbol, "profile": profile.key, "interval": profile.interval,
            "key": s["key"], "model": s["model"], "side": s["side"],
            "entry_model": s["entry_model"], "entry": float(s["entry"]),
            "sl": float(s["sl"]), "tp": float(s["tp"]), "rr": profile.settings.rr,
            "open_time": int(s["open_time"]), "entry_time": close_ms,
            "status": "OPEN", "close_time": None, "close_price": None, "r": None,
        }
        state["trades"].append(t)
        today = datetime.fromtimestamp(close_ms / 1000, TZ).strftime("%Y-%m-%d")
        sd = state.setdefault("signals_today", {})
        sd[today] = sd.get(today, 0) + 1
        save_state(state)
        emoji = "🟢" if s["side"] == "LONG" else "🔴"
        msg = (f"{emoji} SETUP FOUND: {symbol}\n"
               f"Strategy: {profile.label}\n"
               f"Side: {s['side']}  ({s['model']})\n"
               f"Entry model: {s['entry_model']}\n"
               f"Timeframe: {profile.interval}\n"
               f"Risk reward: 1:{profile.settings.rr:g}\n"
               f"Candle close: {fmt_time(close_ms)} IST\n"
               f"Trade ID: {tid}")
        if SEND_LEVELS:
            msg += (f"\nEntry: {fmt_price(s['entry'])}\n"
                    f"SL: {fmt_price(s['sl'])}\nTP: {fmt_price(s['tp'])}")
        msg += "\n" + size_lines(symbol, s["entry"], s["sl"])
        notify(profile.route, msg, "setup|" + tid)


def scan_interval(interval: str, state: dict, expected_close_ms: int):
    """One fetch per due timeframe, shared indicators for its profiles."""
    try:
        df = fetch_candles("BTCUSDT", interval)
        width = FRAME_SECONDS[interval] * 1000
        # If a scheduled scan runs late, do not accidentally use future bars.
        df = df[df["close_time"] < expected_close_ms].reset_index(drop=True)
        if len(df) < 300 or int(df.close_time.iloc[-1]) + 1 != expected_close_ms:
            raise ValueError("Latest expected closed candle unavailable")
        opens = df.open_time.to_numpy(dtype=np.int64)
        if (not np.all(opens % width == 0) or not np.all(np.diff(opens) == width)
                or not np.array_equal(df.close_time.to_numpy(), opens + width - 1)
                or not np.isfinite(df[["open","high","low","close"]].to_numpy()).all()):
            raise ValueError("Incomplete or malformed candle history")
        df = add_indicators(df, interval=interval)
        fail_count[interval] = 0
    except Exception as e:
        fail_count[interval] += 1
        log.error("BTCUSDT %s data error (%d in a row): %s", interval, fail_count[interval], type(e).__name__)
        if fail_count[interval] == 3:
            notify("GENERAL", f"⚠️ BTCUSDT {interval}: data fetch/validation failed 3 scans in a row.",
                   telegram=interval == "15m")
        return
    last_price["BTCUSDT"] = float(df.close.iloc[-1])
    if interval == "15m":
        extra_scan("BTCUSDT", df, state)
        update_btc_trends(df, state)
    check_open_trades("BTCUSDT", df, state, interval)
    for profile in PROFILES.values():
        if profile.interval == interval:
            scan_profile(profile, df, state)


def due_intervals(close_seconds: int):
    return [frame for frame in ("15m", "5m") if close_seconds % FRAME_SECONDS[frame] == 0]


def run_scan(close_seconds: int, state: dict):
    for interval in due_intervals(close_seconds):
        if stop_event.is_set():
            break
        scan_interval(interval, state, close_seconds * 1000)

# ═════════════════════════════════════════════
# DAILY / WEEKLY REPORTS
# ═════════════════════════════════════════════
MODEL_NAMES = [MODEL_LONG, MODEL_SHORT]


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


def telegram_trades(state):
    return [t for t in state["trades"] if trade_profile(t) == TELEGRAM_PROFILE]


def report_state(state, profiles):
    if profiles is None:
        return state
    return {**state, "trades": [t for t in state["trades"] if trade_profile(t) in profiles]}


def profile_report_lines(setups, closed, profiles=None):
    rows = []
    for key in ([*PROFILES, "LEGACY"] if profiles is None else profiles):
        su = [t for t in setups if trade_profile(t) == key]
        cl = [t for t in closed if trade_profile(t) == key]
        if key == "LEGACY" and not (su or cl):
            continue
        stats = summarize(cl)
        label = PROFILES[key].label if key in PROFILES else "15M legacy"
        rows.append(f"{label}: setups {len(su)} | TP {stats['tp']} | SL {stats['sl']} | "
                    f"WR {fmt_wr(stats['wr'])} | {fmt_r(stats['net'])}")
    return rows


def open_lines(state: dict) -> list:
    op = [t for t in state["trades"] if t["status"] == "OPEN"]
    lines = [f"Open trades now: {len(op)}"]
    for t in op[:10]:
        lines.append(f"• {t['symbol']} {profile_label(t)} {t['side']} ({t['model']}) entry {fmt_price(t['entry'])} | "
                     f"SL {fmt_price(t['sl'])} | TP {fmt_price(t['tp'])}")
    return lines


def daily_report(state: dict, day: date, profiles=None) -> str:
    state = report_state(state, profiles)
    start_ms, end_ms = day_range(day, day + timedelta(days=1))
    setups, closed = split_trades(state, start_ms, end_ms)
    s = summarize(closed)
    lines = ["📊 DAILY REPORT" if profiles is None else "📊 DAILY REPORT — BTC 15M 1:1", f"Date: {day:%d %b %Y} (IST)", "",
             f"Setups found: {len(setups)}",
             f"Trades closed: {s['n']}  (✅ TP {s['tp']} | ❌ SL {s['sl']})",
             f"Win rate: {fmt_wr(s['wr'])}",
             f"Net result: {fmt_r(s['net'])}", "",
             "By strategy:"]
    lines += profile_report_lines(setups, closed, profiles)
    lines += ["", "Long vs Short:"]
    lines += group_lines(setups, closed, lambda t: t["model"], MODEL_NAMES)
    lines += [""] + open_lines(state)
    lines += ["", "Closed = trades that hit TP/SL that day (may include setups from earlier days)."
              + (" Combined R sums simulated profiles, not one account." if profiles is None else "")]
    return "\n".join(lines)


def weekly_report(state: dict, week_start: date, profiles=None) -> str:
    state = report_state(state, profiles)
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
    lines = ["📅 WEEKLY REPORT" if profiles is None else "📅 WEEKLY REPORT — BTC 15M 1:1", f"Week: {week_start:%d %b} – {last_day:%d %b %Y} (IST)", "",
             f"Total setups captured: {len(setups)}",
             f"Trades closed: {s['n']}  (✅ TP {s['tp']} | ❌ SL {s['sl']})",
             f"Still open: {open_n}",
             f"Win rate: {fmt_wr(s['wr'])}",
             f"Net result: {fmt_r(s['net'])}",
             f"Profit factor: {pf_txt}",
             f"Avg win: {avg_win_txt} | Avg loss: {avg_loss_txt}",
             f"Avg trade duration: {avg_dur_txt}",
             f"Longest losing streak: {best}", "",
             "By strategy:"]
    lines += profile_report_lines(setups, closed, profiles)
    lines += ["", "Long vs Short:"]
    lines += group_lines(setups, closed, lambda t: t["model"], MODEL_NAMES)
    lines += ["", "Day by day:"]
    for i in range(7):
        d = week_start + timedelta(days=i)
        ds, de = day_range(d, d + timedelta(days=1))
        su = [t for t in setups if ds <= t["entry_time"] < de]
        cl = [t for t in closed if ds <= t["close_time"] < de]
        sd = summarize(cl)
        lines.append(f"{d:%a %d %b}: setups {len(su)} | TP {sd['tp']} | SL {sd['sl']} | {fmt_r(sd['net'])}")
    lines += ["", "Result in R (1R = distance from entry to SL). Win rate counts trades closed in the week."
              + (" Combined R sums simulated profiles." if profiles is None else "")]
    return "\n".join(lines)


def weekly_cleanup(state: dict, cutoff_ms: int) -> None:
    """Wipe old data after the weekly report. Open trades and report markers are kept."""
    before = len(state["trades"])
    telegram_before = len(telegram_trades(state))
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
    tg_trades = telegram_trades(state)
    notify("GENERAL", f"🧹 Weekly cleanup done\n"
                  f"Old trades deleted: {trades_removed}\n"
                  f"Log files deleted: {files_removed + 1}\n"
                  f"Open trades kept: {sum(1 for t in state['trades'] if t['status'] == 'OPEN')}",
           telegram_text=f"🧹 Weekly cleanup done — BTC 15M 1:1\n"
                         f"Old trades deleted: {telegram_before - len(tg_trades)}\n"
                         f"Log files deleted: {files_removed + 1}\n"
                         f"Open trades kept: {sum(1 for t in tg_trades if t['status'] == 'OPEN')}")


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
        if notify("TRADES", daily_report(state, yday), f"daily|{yday}",
                  telegram_text=daily_report(state, yday, [TELEGRAM_PROFILE])):
            state["last_daily"] = yday.isoformat()
            save_state(state)
            log.info("Daily report sent for %s", yday)

    week_start = today - timedelta(days=today.weekday() + 7)   # last full Mon-Sun week
    if state.get("last_weekly") != week_start.isoformat():
        if notify("TRADES", weekly_report(state, week_start), f"weekly|{week_start}",
                  telegram_text=weekly_report(state, week_start, [TELEGRAM_PROFILE])):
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
            tg_trades = telegram_trades(state)
            start, end = day_range(now.date(), now.date() + timedelta(days=1))
            tg_count = sum(1 for t in tg_trades if start <= t["entry_time"] < end)
            tg_msg = (f"💚 Bot is running — BTC 15M 1:1\n"
                      f"Time: {now:%d %b %H:%M} IST\n"
                      f"Uptime: {uptime_str()}\n"
                      f"Setups today: {tg_count}\n"
                      f"Open trades: {sum(1 for t in tg_trades if t['status'] == 'OPEN')}\n"
                      f"{prices}")
            if notify("GENERAL", msg, f"heartbeat|{key}", telegram_text=tg_msg):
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
    return ((now - SCAN_DELAY_SEC) // SCAN_INTERVAL_SEC + 1) * SCAN_INTERVAL_SEC + SCAN_DELAY_SEC


def trend_destinations():
    chats = list(TELEGRAM_CHAT_IDS) if TELEGRAM_TOKEN else []
    if discord_enabled("GENERAL"):
        chats.append("discord:general")
    return chats


def update_btc_trends(df: pd.DataFrame, state: dict) -> None:
    chats = trend_destinations()
    if not chats:
        return
    def deliver(chat, msg):
        if chat == "discord:general":
            return enqueue("GENERAL", msg)
        return send_one(TELEGRAM_TOKEN, chat, msg)
    try:
        update_snapshot(df, state, int(time.time() * 1000),
                        chats, trend_startup_pending, deliver, save_state)
    except Exception as exc:
        log.warning("BTC market trend deferred (%s)", type(exc).__name__)


def start_btc_snapshot() -> None:
    """One initialization-only fetch; regular strategies stay on schedule."""
    trend_startup_pending.update(trend_destinations())
    if not trend_startup_pending:
        return
    now = time.time()
    next_15 = ((now - SCAN_DELAY_SEC) // INTERVAL_SEC + 1) * INTERVAL_SEC + SCAN_DELAY_SEC
    if next_15 - now <= 30:
        return
    def fetch_startup():
        try:
            startup_trend_queue.put(fetch_candles("BTCUSDT"))
        except Exception as exc:
            log.warning("BTC startup snapshot deferred (%s)", type(exc).__name__)
    threading.Thread(target=fetch_startup, name="btc-startup-trend", daemon=True).start()


def poll_startup_snapshot(state: dict) -> None:
    try:
        df = startup_trend_queue.get_nowait()
    except Empty:
        return
    if trend_startup_pending:
        update_btc_trends(df, state)


def main() -> None:
    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)

    state = load_state()
    mark_past_heartbeats(state)
    init_reports(state)
    save_state(state)

    start_discord_worker(stop_event)
    notify("GENERAL", f"🚀 EMA + Supertrend scanner STARTED\n"
                  f"Pairs: {', '.join(SYMBOLS)}\n"
                  "Strategies: 15M 1:1 | 15M 1:2 | 5M 1:1\n"
                  "Confirmed candle scans: every 5m / 15m\n"
                  f"Open trades being tracked: {sum(1 for t in state['trades'] if t['status'] == 'OPEN')}\n"
                  f"Time: {datetime.now(TZ):%d %b %H:%M} IST",
           telegram_text=f"🚀 EMA + Supertrend scanner STARTED\n"
                         "Strategy: BTCUSDT 15M 1:1\n"
                         "Telegram signals: confirmed 15m candles\n"
                         f"Open trades being tracked: {sum(1 for t in telegram_trades(state) if t['status'] == 'OPEN')}\n"
                         f"Time: {datetime.now(TZ):%d %b %H:%M} IST")
    log.info("Bot started")

    if NEWS_ALERTS_ENABLED:
        start_news_worker(stop_event, BASE_DIR / "news_state.json",
                          TELEGRAM_TOKEN, TELEGRAM_CHAT_IDS, NEWS_SHARE_GROUPS,
                          discord=discord_enabled("NEWS") and NEWS_SHARE_DISCORD)

    # Startup trend snapshot only; trade scans still follow the original schedule.
    start_btc_snapshot()
    show_next_scan()

    try:
        while not stop_event.is_set():
            target = next_scan_ts()
            while not stop_event.is_set() and time.time() < target:
                poll_startup_snapshot(state)
                poll_commands(state)
                stop_event.wait(min(2, max(0.1, target - time.time())))
            if stop_event.is_set():
                break

            clear_screen()
            daily_cleanup(state)
            run_scan(int(target - SCAN_DELAY_SEC), state)
            check_heartbeat(state)
            check_reports(state)
            show_next_scan()
    except Exception as e:  # noqa: BLE001
        log.exception("Fatal error")
        notify("GENERAL", f"❌ Bot CRASHED: {type(e).__name__}\nsystemd will restart it.")
        sys.exit(1)
    finally:
        if stop_event.is_set():
            notify("GENERAL", f"🔴 EMA scanner STOPPED\n"
                          f"Time: {datetime.now(TZ):%d %b %H:%M} IST\n"
                          f"Uptime: {uptime_str()}")
            log.info("Bot stopped")


from extras import structure_events, telegram_poll, scan_extras, send as send_one
from news_alerts import start_news_worker
from trend_alerts import update_snapshot
from discord_alerts import enqueue, enabled as discord_enabled, start_worker as start_discord_worker
NEWS_SHARE_DISCORD = os.getenv("NEWS_SHARE_DISCORD", "false").strip().lower() in {"1", "true", "yes", "on"}

def poll_commands(state):
    telegram_poll(state, TELEGRAM_TOKEN, TELEGRAM_CHAT_IDS, save_state)

def extra_scan(symbol, df, state):
    scan_extras(symbol, df, state, TELEGRAM_TOKEN, TELEGRAM_CHAT_IDS, save_state, enqueue)

if __name__ == "__main__":
    main()
