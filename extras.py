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


def structure_events(df, lookback=10):
    """Replay unchanged BOS/CHoCH rules on a closed-candle DataFrame."""
    state = {}
    for i,(h,l,c) in enumerate(zip(df["high"],df["low"],df["close"])):
        event = structure_step(state,float(h),float(l),float(c),lookback)
        if event:
            yield i,*event


BTC_PRICE_BUTTONS = {
    "BTC Break Up Alert": "up",
    "BTC Break Down Alert": "down",
    "BTC Bullish Liquidity Sweep": "bull_sweep",
    "BTC Bearish Liquidity Sweep": "bear_sweep",
}
PRICE_DIRECTIONS = {
    "up": "Break Up", "down": "Break Down",
    "bull_sweep": "Bullish Liquidity Sweep",
    "bear_sweep": "Bearish Liquidity Sweep",
    "either": "Either Direction (legacy)",
}
# Give the longer sweep button labels their own rows.
MENU = {"keyboard": [
    ["BTC Break Up Alert", "BTC Break Down Alert"],
    ["BTC Bullish Liquidity Sweep"],
    ["BTC Bearish Liquidity Sweep"],
    ["My Alerts", "Clear My Alerts"],
], "resize_keyboard": True}


def migrate_price_alerts(state, save):
    """Retire ETH price alerts, preserve saved BTC alerts and their legacy behavior.

    An old pending symbol-only selection is ambiguous with the new menu,
    so cancel it and require a fresh direction selection.
    """
    changed = False
    for alerts in state.get("price_alerts", {}).values():
        remaining = [a for a in alerts if a.get("symbol") == "BTCUSDT"]
        if len(remaining) != len(alerts):
            alerts[:] = remaining
            changed = True
    pending = state.get("price_pending", {})
    for chat, selection in list(pending.items()):
        if selection not in BTC_PRICE_BUTTONS.values():
            pending.pop(chat)
            changed = True
    if changed:
        save(state)


def send(token,chat,msg,menu=False):
    try:
        data={'chat_id':chat,'text':msg}
        if menu: data['reply_markup']=MENU
        r=requests.post(f'https://api.telegram.org/bot{token}/sendMessage',json=data,timeout=8)
        return r.ok and r.json().get('ok',False)
    except requests.RequestException: return False


def telegram_poll(state,token,allowed,save):
    if not token: return
    migrate_price_alerts(state,save)
    try:
        r=requests.get(f'https://api.telegram.org/bot{token}/getUpdates',params={'offset':state.get('tg_offset',0),'timeout':0,'allowed_updates':'["message"]'},timeout=5)
        r.raise_for_status()
        for u in r.json().get('result',[]):
            m=u.get('message',{}); chat=str(m.get('chat',{}).get('id','')); text=m.get('text','').strip()
            if chat in allowed and m.get('chat',{}).get('type')=='private':
                alerts=state.setdefault('price_alerts',{}).setdefault(chat,[])
                pending=state.setdefault('price_pending',{})
                if text in ('/start','/menu','/cancel'):
                    pending.pop(chat,None)
                    from discord_alerts import enabled
                    welcome='15M alerts menu. Choose a button.'
                    if enabled("ALERTS"):
                        welcome += '\nTriggered BTC alert levels are also posted anonymously to Discord.'
                    send(token,chat,welcome,True)
                elif text in BTC_PRICE_BUTTONS:
                    pending[chat]=BTC_PRICE_BUTTONS[text]
                    send(token,chat,'/cancel')
                elif text in ('BTC Price Alert','ETH Price Alert'):
                    # A client may still show the old Telegram keyboard.
                    pending.pop(chat,None)
                    send(token,chat,'Choose BTC Break Up Alert, BTC Break Down Alert, or a liquidity sweep alert.',True)
                elif text=='My Alerts':
                    send(token,chat,'\n'.join(
                        f"BTC {PRICE_DIRECTIONS[a.get('direction','either')]}: {a['price']:g}"
                        for a in alerts) or 'No active price alerts.',True)
                elif text=='Clear My Alerts':
                    alerts.clear(); pending.pop(chat,None); send(token,chat,'Your alerts cleared.',True)
                elif chat in pending:
                    try:
                        price=float(text)
                        if not math.isfinite(price) or price<=0: raise ValueError()
                        if len(alerts)>=100: raise ValueError()
                        direction=pending.pop(chat)
                        alerts.append({'symbol':'BTCUSDT','direction':direction,'price':price,
                                       'created':int(time.time()*1000)})
                        send(token,chat,f'BTC {PRICE_DIRECTIONS[direction]} alert set at {price:g}. Confirmed 15M candle close only.',True)
                    except ValueError: send(token,chat,'Enter a positive finite price (maximum 100 active alerts).')
            state['tg_offset']=u['update_id']+1; save(state)
    except (requests.RequestException,ValueError) as e:
        logging.warning('Telegram polling failed: %s',type(e).__name__)


def scan_extras(symbol,df,state,token,allowed,save,discord=None):
    if symbol != "BTCUSDT" or len(df)<2: return
    i=len(df)-1; end=int(df.close_time.iloc[i])+1; prev=float(df.close.iloc[i-1]); close=float(df.close.iloc[i])
    if end != int(time.time()//900)*900000: return
    for j,event,level in structure_events(df):
        if j!=i: continue
        message = f'{symbol} | 15M | {event}\nBroken level: {level:.2f}\nConfirmed close: {close:.2f}'
        seen=state.setdefault('structure_seen',{})
        if discord and seen.get("discord|BTCUSDT|structure") != end:
            if discord("BOS", message, f"structure|{end}|{event}"):
                seen["discord|BTCUSDT|structure"] = end
                save(state)
        for chat in allowed:
            key=f'{chat}|{symbol}|structure'
            if seen.get(key)!=end and send(token,chat,message):
                seen[key]=end; save(state)
    opening=float(df.open.iloc[i]); high=float(df.high.iloc[i]); low=float(df.low.iloc[i])
    for chat,alerts in state.get('price_alerts',{}).items():
        if chat not in allowed: continue
        for a in alerts[:]:
            if a['symbol']!=symbol or a['created']>=end: continue
            p=a['price']
            direction=a.get('direction','either')
            # Strictly beyond the target at the confirmed close. A close
            # exactly at the target or an intrabar wick is not a breakout.
            up=direction=="up" and prev<=p<close
            down=direction=="down" and prev>=p>close
            # Preserve the previous either-direction crossing semantics for
            # saved BTC alerts created before the menu upgrade.
            if direction=="either":
                up=prev<p<=close
                down=prev>p>=close
            # A wick-only sweep penetrates the level, then the SAME 15M
            # candle closes back on the side where its body opened.
            bull_sweep = direction=="bull_sweep" and opening>=p and low<p<close
            bear_sweep = direction=="bear_sweep" and opening<=p and high>p>close
            if bull_sweep:
                label="BULLISH LIQUIDITY SWEEP"
                detail=f"Swept below {p:g} | Low: {low:.2f}"
            elif bear_sweep:
                label="BEARISH LIQUIDITY SWEEP"
                detail=f"Swept above {p:g} | High: {high:.2f}"
            elif up or down:
                label="BREAK UP" if up else "BREAK DOWN"
                detail=f'Crossed {"above" if up else "below"} {p:g}'
            else:
                continue
            message=f'{symbol} | 15M {label} ALERT\n{detail}\nConfirmed close: {close:.2f}'
            # Telegram retains individual one-shot delivery semantics; Discord
            # queues a single anonymous notification per target/event/candle.
            if discord:
                discord("ALERTS", message, f"price|{end}|{label}|{float(p)!r}")
            if send(token,chat,message):
                alerts.remove(a); save(state)
