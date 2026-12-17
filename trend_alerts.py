"""BTC-only three-timeframe trend snapshots from the existing closed 15m scan."""
from __future__ import annotations

import logging
import math
from collections.abc import Callable

import numpy as np
import pandas as pd

log = logging.getLogger("emabot.trend")
QUARTER_MS = 900_000
FRAMES = {"15M": QUARTER_MS, "1H": 4 * QUARTER_MS, "4H": 16 * QUARTER_MS}
MIN_HISTORY = 50
LABELS = {"Bullish": "🟢 Bullish", "Bearish": "🔴 Bearish", "Neutral": "🟡 Neutral"}
OHLC = ["open", "high", "low", "close"]
CANDLE_COLS = ["open_time", "close_time", *OHLC]


def aggregate_closed(df: pd.DataFrame, frame_ms: int) -> pd.DataFrame:
    """Build exchange-aligned, complete higher-timeframe OHLC candles.

    Binance spot timestamps are UTC milliseconds. Drop partial buckets and
    any bucket with missing or duplicate 15m candles.
    """
    if frame_ms not in FRAMES.values():
        raise ValueError("Unsupported timeframe")
    if df.empty:
        return pd.DataFrame(columns=CANDLE_COLS)
    raw = df[CANDLE_COLS].copy().sort_values("open_time").reset_index(drop=True)
    raw["bucket"] = raw["open_time"] // frame_ms * frame_ms
    rows = []
    for start, group in raw.groupby("bucket", sort=True):
        expected = np.arange(start, start + frame_ms, QUARTER_MS, dtype=np.int64)
        if (len(group) != frame_ms // QUARTER_MS
            or not np.array_equal(group["open_time"].to_numpy(), expected)
            or not np.array_equal(group["close_time"].to_numpy(), expected + QUARTER_MS - 1)
            or not np.isfinite(group[OHLC].to_numpy(dtype=float)).all()):
            continue
        rows.append({"open_time": int(start), "close_time": int(start + frame_ms - 1),
                     "open": float(group["open"].iloc[0]), "high": float(group["high"].max()),
                     "low": float(group["low"].min()), "close": float(group["close"].iloc[-1])})
    return pd.DataFrame(rows, columns=CANDLE_COLS)


def classify_trend(close: float, ema: float, st_dir: float, adx: float) -> str:
    """EMA 20 + Supertrend 10/3 + ADX(14,14); not an entry condition."""
    if not all(math.isfinite(float(x)) for x in (close, ema, st_dir, adx)):
        raise ValueError("Indicator warmup incomplete")
    if st_dir not in (-1, 1):
        raise ValueError("Invalid Supertrend direction")
    if adx < 20 or close == ema:
        return "Neutral"
    if st_dir == -1 and close > ema:
        return "Bullish"
    if st_dir == 1 and close < ema:
        return "Bearish"
    return "Neutral"


def contiguous_tail(df: pd.DataFrame, frame_ms: int) -> pd.DataFrame:
    if df.empty:
        return df
    delta = df["open_time"].to_numpy(dtype=np.int64)
    breaks = np.flatnonzero(np.diff(delta) != frame_ms)
    start = int(breaks[-1] + 1) if len(breaks) else 0
    return df.iloc[start:].reset_index(drop=True)


def trend_snapshot(df: pd.DataFrame, previous: dict, indicator_fn: Callable,
                   now_ms: int) -> dict:
    """Return all three statuses or raise for stale/incomplete data.

    The latest 1H/4H bucket is selected by its real closing time, not by
    the V5 entry engine's distinct previous-hour alignment. A confirmed
    timeframe is not recalculated until its next candle closes.
    """
    latest = now_ms // QUARTER_MS * QUARTER_MS
    if df.empty or int(df["close_time"].iloc[-1]) + 1 != latest:
        raise ValueError("BTC 15m candle is stale")
    result = {}
    for label, width in FRAMES.items():
        expected = latest // width * width
        old = previous.get(label, {})
        if (isinstance(old, dict) and old.get("close_ms") == expected
            and old.get("status") in LABELS):
            result[label] = {"close_ms": expected, "status": old["status"]}
            continue
        if width == QUARTER_MS:
            candles = df.copy()
            # Reuse current indicator columns if the entire source is valid.
            opens = candles["open_time"].to_numpy(dtype=np.int64)
            closes = candles["close_time"].to_numpy(dtype=np.int64)
            valid = (np.all(opens % QUARTER_MS == 0)
                     and np.array_equal(closes, opens + QUARTER_MS - 1)
                     and np.all(np.diff(opens) == QUARTER_MS)
                     and np.isfinite(candles[OHLC].to_numpy(dtype=float)).all())
            if not valid:
                candles = aggregate_closed(df, width)
                candles = contiguous_tail(candles, width)
                reuse = False
            else:
                reuse = all(col in candles for col in ("ema", "st_dir", "adx"))
        else:
            candles = contiguous_tail(aggregate_closed(df, width), width)
            reuse = False
        if (len(candles) < MIN_HISTORY
            or int(candles["close_time"].iloc[-1]) + 1 != expected):
            raise ValueError(f"Missing confirmed {label} candles or warmup")
        if not reuse:
            candles = indicator_fn(candles.copy())
        last = candles.iloc[-1]
        result[label] = {"close_ms": expected, "status": classify_trend(
            last["close"], last["ema"], last["st_dir"], last["adx"])}
    return result


def format_snapshot(statuses: dict) -> str:
    return ("📊 BTCUSDT — Current market trend\n\n"
            + "\n".join(f"{label} — {LABELS[statuses[label]]}" for label in FRAMES))


def update_snapshot(df: pd.DataFrame, state: dict, indicator_fn: Callable,
                    now_ms: int, chat_ids: list[str],
                    startup_pending: set[str], deliver: Callable, save: Callable) -> bool:
    """Persist observed statuses and per-chat delivery; no duplicate on unchanged trend."""
    chats = list(dict.fromkeys(str(chat) for chat in chat_ids))
    if not chats:
        return False
    # Separate from signal state; daily/weekly cleanup preserves this key.
    existing = state.get("btc_trend")
    if not isinstance(existing, dict):
        existing = {}
    previous = existing.get("frames", {})
    sent = existing.get("sent", {})
    if not isinstance(previous, dict):
        previous = {}
    if not isinstance(sent, dict):
        sent = {}
    # Reject late startup results older than a regular scan we already processed.
    latest = now_ms // QUARTER_MS * QUARTER_MS
    old_15m = previous.get("15M", {})
    if isinstance(old_15m, dict) and isinstance(old_15m.get("close_ms"), int):
        if old_15m["close_ms"] > latest:
            return False
    frames = trend_snapshot(df, previous, indicator_fn, now_ms)
    statuses = {label: frames[label]["status"] for label in FRAMES}
    sent = {chat: sent[chat] for chat in chats if chat in sent}
    saved = {"frames": frames, "sent": sent}
    if saved != existing:
        state["btc_trend"] = saved
        save(state)
    else:
        state["btc_trend"] = saved
    message = format_snapshot(statuses)
    for chat in chats:
        if chat not in startup_pending and sent.get(chat) == statuses:
            continue
        if deliver(chat, message):
            sent[chat] = statuses.copy()
            startup_pending.discard(chat)
            save(state)
            log.info("BTC trend snapshot sent | %s", statuses)
    return True
