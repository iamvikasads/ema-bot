"""Closed-candle market structure and private Telegram price alerts."""
import math
import time
import logging
import requests


def structure_events(df, lookback=10):
    h,l,c = (df[k].tolist() for k in ('high','low','close'))
    if not c: return
    sh,sl,hi,li,d = h[0],l[0],0,0,0
    for i in range(1,len(c)):
        start=max(0,i-lookback+1)
        hh=max(range(start,i+1),key=lambda j:(h[j],j))
        ll=min(range(start,i+1),key=lambda j:(l[j],-j))
        for k in range(lookback):
            j=i-k-1
            if j<1: break
            if h[j]>h[j-1] and h[j+1]<=h[j] and j>=max(range(start,i+1),key=lambda x:(h[x],x)): hh=j
            if l[j]<l[j-1] and l[j+1]>=l[j] and j>=min(range(start,i+1),key=lambda x:(l[x],-x)): ll=j
        bear=(i>=3 and i-3>li and c[i]<sl and all(x>=sl for x in c[i-3:i])) or (d==2 and c[i]<sl)
        bull=(i>=3 and i-3>hi and c[i]>sh and all(x<=sh for x in c[i-3:i])) or (d==1 and c[i]>sh)
        if bear:
            yield i, 'Bearish BOS' if d==1 else 'Bearish CHoCH',sl
            d,hi,li,sh,sl=1,hh,i,h[hh],l[i]
        elif bull:
            yield i, 'Bullish BOS' if d==2 else 'Bullish CHoCH',sh
            d,hi,li,sh,sl=2,i,ll,h[i],l[ll]
        elif h[i]>sh and d in (0,2):
            if i-3<=hi: sh,hi=h[i],i
        elif l[i]<sl and d in (0,1):
            if i-3<=li: sl,li=l[i],i

MENU={'keyboard':[['BTC Price Alert','ETH Price Alert'],['My Alerts','Clear My Alerts']], 'resize_keyboard':True}
def send(token,chat,msg,menu=False):
    try:
        data={'chat_id':chat,'text':msg}
        if menu: data['reply_markup']=MENU
        r=requests.post(f'https://api.telegram.org/bot{token}/sendMessage',json=data,timeout=8)
        return r.ok and r.json().get('ok',False)
    except requests.RequestException: return False


def telegram_poll(state,token,allowed,save):
    if not token: return
    try:
        r=requests.get(f'https://api.telegram.org/bot{token}/getUpdates',params={'offset':state.get('tg_offset',0),'timeout':0,'allowed_updates':'["message"]'},timeout=5)
        r.raise_for_status()
        for u in r.json().get('result',[]):
            m=u.get('message',{}); chat=str(m.get('chat',{}).get('id','')); text=m.get('text','').strip()
            if chat in allowed and m.get('chat',{}).get('type')=='private':
                alerts=state.setdefault('price_alerts',{}).setdefault(chat,[])
                pending=state.setdefault('price_pending',{})
                if text in ('/start','/menu','/cancel'):
                    pending.pop(chat,None); send(token,chat,'15M alerts menu. Choose a button.',True)
                elif text in ('BTC Price Alert','ETH Price Alert'):
                    pending[chat]=text[:3]+'USDT'; send(token,chat,'Enter target price in USDT, e.g. 95000. Either crossing direction triggers once. /cancel to cancel.')
                elif text=='My Alerts':
                    send(token,chat,'\n'.join(f"{a['symbol']}: {a['price']:g}" for a in alerts) or 'No active price alerts.',True)
                elif text=='Clear My Alerts':
                    alerts.clear(); pending.pop(chat,None); send(token,chat,'Your alerts cleared.',True)
                elif chat in pending:
                    try:
                        price=float(text)
                        if not math.isfinite(price) or price<=0: raise ValueError()
                        if len(alerts)>=100: raise ValueError()
                        alerts.append({'symbol':pending.pop(chat),'price':price,'created':int(time.time()*1000)})
                        send(token,chat,f'Alert set at {price:g}. Confirmed 15M close crossing only.',True)
                    except ValueError: send(token,chat,'Enter a positive finite price (maximum 100 active alerts).')
            state['tg_offset']=u['update_id']+1; save(state)
    except (requests.RequestException,ValueError) as e:
        logging.warning('Telegram polling failed: %s',type(e).__name__)


def scan_extras(symbol,df,state,token,allowed,save):
    if len(df)<2: return
    i=len(df)-1; end=int(df.close_time.iloc[i])+1; prev=float(df.close.iloc[i-1]); close=float(df.close.iloc[i])
    if end != int(time.time()//900)*900000: return
    for j,event,level in structure_events(df):
        if j!=i: continue
        for chat in allowed:
            key=f'{chat}|{symbol}|structure'; seen=state.setdefault('structure_seen',{})
            if seen.get(key)!=end and send(token,chat,f'{symbol} | 15M | {event}\nBroken level: {level:.2f}\nConfirmed close: {close:.2f}'):
                seen[key]=end; save(state)
    for chat,alerts in state.get('price_alerts',{}).items():
        if chat not in allowed: continue
        for a in alerts[:]:
            if a['symbol']!=symbol or a['created']>=end: continue
            p=a['price']; up=prev<p<=close; down=prev>p>=close
            if (up or down) and send(token,chat,f'{symbol} | 15M PRICE ALERT\nCrossed {"above" if up else "below"} {p:g}\nConfirmed close: {close:.2f}'):
                alerts.remove(a); save(state)
