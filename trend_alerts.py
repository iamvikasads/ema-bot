"""BTC-only confirmed CHoCH trends from the existing closed 15m scan."""
from __future__ import annotations

import logging
from copy import deepcopy
from collections.abc import Callable

import numpy as np
import pandas as pd

from extras import structure_step

log = logging.getLogger("emabot.trend")
QUARTER_MS = 900_000
FRAMES = {"15M": QUARTER_MS, "1H": 4 * QUARTER_MS, "4H": 16 * QUARTER_MS}
MIN_HISTORY = 50
LOOKBACK = 10
LOGIC_VERSION = "choch-v1"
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


def contiguous_tail(df: pd.DataFrame, frame_ms: int) -> pd.DataFrame:
    if df.empty:
        return df
    delta = df["open_time"].to_numpy(dtype=np.int64)
    breaks = np.flatnonzero(np.diff(delta) != frame_ms)
    start = int(breaks[-1] + 1) if len(breaks) else 0
    return df.iloc[start:].reset_index(drop=True)


def trend_snapshot(df: pd.DataFrame, previous: dict, now_ms: int) -> dict:
    """Process only confirmed, newly closed candles on each timeframe.

    A CHoCH changes the corresponding status; continuation BOS events
    maintain it. Retain structure levels and direction across rolling
    windows and restarts instead of reinitializing on every scan.
    """
    latest = now_ms // QUARTER_MS * QUARTER_MS
    if df.empty or int(df["close_time"].iloc[-1])+1 != latest:
        raise ValueError("BTC 15m candle is stale")
    result = {}
    for label,width in FRAMES.items():
        expected = latest // width * width
        old = previous.get(label, {})
        valid_old = (isinstance(old,dict)
                     and isinstance(old.get("close_ms"),int)
                     and isinstance(old.get("structure"),dict)
                     and old.get("status") in LABELS)
        if valid_old and old["close_ms"] > expected:
            raise ValueError(f"Older {label} snapshot")
        if valid_old and old["close_ms"] == expected:
            result[label] = old
            continue

        # For 15M, keep the original fast path if all rows are contiguous.
        if width == QUARTER_MS:
            raw = df[CANDLE_COLS].copy()
            opens = raw["open_time"].to_numpy(dtype=np.int64)
            closes = raw["close_time"].to_numpy(dtype=np.int64)
            valid = (np.all(opens % QUARTER_MS == 0)
                     and np.array_equal(closes,opens+QUARTER_MS-1)
                     and np.all(np.diff(opens)==QUARTER_MS)
                     and np.isfinite(raw[OHLC].to_numpy(dtype=float)).all())
            candles = raw if valid else contiguous_tail(aggregate_closed(df,width),width)
        else:
            candles = contiguous_tail(aggregate_closed(df,width),width)

        if candles.empty or int(candles["close_time"].iloc[-1])+1 != expected:
            raise ValueError(f"Missing confirmed {label} candles")

        # Resume with the next chronological candle if all elapsed
        # candles are present. Never process an already saved candle.
        if valid_old:
            new = candles[candles["open_time"] >= old["close_ms"]]
            can_resume = (not new.empty
                          and int(new["open_time"].iloc[0])==old["close_ms"])
        else:
            can_resume = False
        if can_resume:
            engine = deepcopy(old["structure"])
            status = old["status"]
            last_choch_ms = old.get("last_choch_ms")
        else:
            # Initial seed, migration from old EMA/ST status, or a gap
            # beyond recoverable history. Do not carry a guessed trend
            # through candles we cannot reconstruct.
            if len(candles) < MIN_HISTORY:
                raise ValueError(f"Missing confirmed {label} history")
            if valid_old:
                log.warning("Rebuilding %s CHoCH trend after unavailable history",label)
            new = candles
            engine = {}
            status = "Neutral"
            last_choch_ms = None

        for row in new.itertuples(index=False):
            event = structure_step(engine,row.high,row.low,row.close,LOOKBACK)
            if event and event[0] in ("Bullish CHoCH","Bearish CHoCH"):
                status = event[0].split()[0]
                last_choch_ms = int(row.close_time)+1
        result[label] = {"close_ms":expected,"status":status,
                         "last_choch_ms":last_choch_ms,"structure":engine}
    return result


def format_snapshot(statuses: dict) -> str:
    return ("📊 BTCUSDT — Current market trend\n\n"
            + "\n".join(f"{label} — {LABELS[statuses[label]]}" for label in FRAMES))


def update_snapshot(df: pd.DataFrame, state: dict, now_ms: int, chat_ids: list[str],
                    startup_pending: set[str], deliver: Callable, save: Callable) -> bool:
    """Persist observed statuses and per-chat delivery; no duplicate on unchanged trend."""
    chats = list(dict.fromkeys(str(chat) for chat in chat_ids))
    if not chats:
        return False
    # Separate from signal state; daily/weekly cleanup preserves this key.
    existing = state.get("btc_trend")
    if not isinstance(existing, dict) or existing.get("logic") != LOGIC_VERSION:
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
    frames = trend_snapshot(df, previous, now_ms)
    statuses = {label: frames[label]["status"] for label in FRAMES}
    sent = {chat: sent[chat] for chat in chats if chat in sent}
    saved = {"logic": LOGIC_VERSION, "frames": frames, "sent": sent}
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
