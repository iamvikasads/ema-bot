"""Closed-candle market structure and private Telegram price alerts."""
import math
import time
import logging
import requests


def structure_step(state, high, low, close, lookback=10):
    """Advance the existing close-break structure engine by one closed bar.

    Only the current levels, absolute indices and a bounded OHLC tail are
    needed to resume it after restart. Returns (event, level) or None.
    """
    history = state.setdefault("history", [])
    history.append([float(high), float(low), float(close)])
    del history[:-max(lookback + 2, 4)]
    i = state.get("i", -1) + 1
    state["i"] = i
    if i == 0:
        state.update(sh=float(high), sl=float(low), hi=0, li=0, d=0)
        return None

    sh, sl, hi, li, d = (state[k] for k in ("sh","sl","hi","li","d"))
    n = len(history)
    start = max(0, n-lookback)
    hh = max(range(start,n), key=lambda j: (history[j][0],j))
    ll = min(range(start,n), key=lambda j: (history[j][1],-j))
    max_bar, min_bar = hh, ll
    for k in range(lookback):
        j = n-k-2
        if j < 1:
            break
        if history[j][0] > history[j-1][0] and history[j+1][0] <= history[j][0] and j >= max_bar:
            hh = j
        if history[j][1] < history[j-1][1] and history[j+1][1] >= history[j][1] and j >= min_bar:
            ll = j

    previous_closes = [row[2] for row in history[-4:-1]]
    bear = ((i>=3 and i-3>li and close<sl and all(x>=sl for x in previous_closes))
            or (d==2 and close<sl))
    bull = ((i>=3 and i-3>hi and close>sh and all(x<=sh for x in previous_closes))
            or (d==1 and close>sh))
    event = None
    if bear:
        event = ("Bearish BOS" if d==1 else "Bearish CHoCH", sl)
        d,hi,li,sh,sl = 1,i-n+1+hh,i,history[hh][0],float(low)
    elif bull:
        event = ("Bullish BOS" if d==2 else "Bullish CHoCH", sh)
        d,hi,li,sh,sl = 2,i,i-n+1+ll,float(high),history[ll][1]
    elif high>sh and d in (0,2):
        if i-3<=hi:
            sh,hi=float(high),i
    elif low<sl and d in (0,1):
        if i-3<=li:
            sl,li=float(low),i

    state.update(sh=sh,sl=sl,hi=hi,li=li,d=d)
    return event


