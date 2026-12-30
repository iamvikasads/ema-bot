#!/usr/bin/env python3
import json, logging, math, os, signal, threading, time, uuid
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo
from logging.handlers import RotatingFileHandler
import requests
from dotenv import load_dotenv
from telegram_api import call,send
from sweep import step,crossing
from extras import structure_step
from trend_alerts import update_trends, trend_message
from news_alerts import start_news_worker, digest_message
BASE=Path(__file__).resolve().parent
load_dotenv(BASE/'.env')
TOKEN=os.getenv('TELEGRAM_BOT_TOKEN','')
CHATS=list(dict.fromkeys(x.strip() for x in os.getenv('TELEGRAM_CHAT_ID','').replace(';',',').split(',') if x.strip()))
IST=ZoneInfo('Asia/Kolkata'); STOP=threading.Event()
PATH=BASE/'alert_state.json'; NEWS=BASE/'news_state.json'
SOURCES={'BTCUSDT':'https://api.binance.com/api/v3/klines','XAUUSDT':'https://fapi.binance.com/fapi/v1/klines'}
BUTTONS={'🟠 BTC Alert':'BTCUSDT','🟡 GOLD Alert':'XAUUSDT'}
log=logging.getLogger('alertbot')
def save(s):
    tmp=PATH.with_suffix('.tmp'); tmp.write_text(json.dumps(s,allow_nan=False)); tmp.replace(PATH)
def load():
    if PATH.exists(): return json.loads(PATH.read_text())
    return {'markets':{},'alerts':{},'pending':{},'offset':0,'outbox':[],'heartbeat':{},'cleanup':''}
def fetch(symbol,start=None,interval="15m"):
    params={'symbol':symbol,'interval':interval,'limit':1000}
    if start is not None: params['startTime']=start
    r=requests.get(SOURCES[symbol],params=params,timeout=(5,12)); r.raise_for_status()
    rows=r.json(); now=int(time.time()*1000)
    if not isinstance(rows,list): raise ValueError('Invalid candle response')
    return sorted([r for r in rows if int(r[6])<now],key=lambda r:int(r[0]))
def enqueue(s,chat,msg):
    s['outbox'].append({'chat':chat,'text':msg,'at':time.time()})
def broadcast(s,msg):
    for chat in CHATS: enqueue(s,chat,msg)
def flush(s):
    for item in s['outbox'][:30]:
        if send(TOKEN,item['chat'],item['text']):
            s['outbox'].remove(item); save(s)
def scan(s,symbol):
    m=s['markets'].setdefault(symbol,{})
    warm='last' not in m
    rows=fetch(symbol,None if warm else m['last']+1)
    for r in rows:
        end=int(r[6]); c,h,l=map(float,(r[4],r[2],r[3]))
        if end<=m.get('last',-1): continue
        if not all(math.isfinite(x) and x>0 for x in (c,h,l)): raise ValueError('Invalid OHLC')
        prev=m.get('close'); events=step(m,h,l,c)
        stamp=datetime.fromtimestamp((end+1)/1000,IST).strftime('%d %b %H:%M IST')
        if not warm:
            for name,p,kind in events:
                color='🟢' if name.startswith('Bullish') else '🔴'
                broadcast(s,f'{color} {symbol} — {name.upper()}\nTimeframe: 15M\nLevel: {p:g}\n'+(f'Type: {kind}\n' if kind else '')+f'Close: {c:g}\nTime: {stamp}')
            for chat,alerts in s['alerts'].items():
                for a in alerts[:]:
                    if a['symbol']==symbol and a['created']<=end and prev is not None and crossing(prev,c,a['price']):
                        enqueue(s,chat,f'🔔 {symbol} — PRICE CROSS\nTarget: {a["price"]:g}\nClose: {c:g}\nTimeframe: 15M\nTime: {stamp}'); alerts.remove(a)
        m.update(last=end,close=c)
        if not warm: save(s)
    if warm and rows: save(s)
def status(s):
    lines=[]
    for sym in SOURCES:
        m=s['markets'].get(sym,{})
        direction={1:'🔴 Bearish',2:'🟢 Bullish'}.get(m.get('d'),'Unknown')
        age=(time.time()*1000-m.get('last',0))/60000
        lines.append(f'{sym}: {direction} | '+(f'last candle {age:.0f} min ago' if 'last' in m else 'waiting for data'))
    return '\n'.join(lines)
def news_text():
    now=time.time(); slot=datetime.now(IST).replace(hour=9,minute=0,second=0,microsecond=0)
    from datetime import timedelta
    try: n=json.loads(NEWS.read_text())
    except (OSError,ValueError): n={}
    return digest_message(n.get('events',[]),now,slot,(slot+timedelta(days=1)).replace(hour=0),0<=now-n.get('last_success',0)<=7200)
def commands(s):
    updates=call(TOKEN,'getUpdates',{'offset':s['offset'],'timeout':0,'allowed_updates':['message']})
    for u in updates:
        m=u.get('message',{}); chat=str(m.get('chat',{}).get('id','')); text=m.get('text','').strip()
        if chat in CHATS and m.get('chat',{}).get('type')=='private':
            alerts=s['alerts'].setdefault(chat,[]); pending=s['pending']; reply=''; menu=False
            if text in ('/start','/menu'):
                pending.pop(chat,None); reply='Select an asset to set a 15M price alert.'; menu=True
            elif text in BUTTONS: pending[chat]=BUTTONS[text]; reply='Enter target price. /cancel'
            elif text=='/alerts': reply='\n'.join(f'{a["id"]}: {a["symbol"]} CROSS {a["price"]:g}' for a in alerts) or 'No active alerts.'
            elif text.startswith('/cancel'):
                arg=text.split(maxsplit=1); pending.pop(chat,None)
                if len(arg)>1:
                    before=len(alerts); alerts[:]=[a for a in alerts if a['id']!=arg[1]]; reply='Alert cancelled.' if len(alerts)<before else 'Alert ID not found.'
                else: reply='Input cancelled. Use /alerts and /cancel ID to remove an alert.'
            elif text=='/status': reply='\n\n'.join(trend_message(sym,s.get('trends',{}).get(sym,{})) for sym in SOURCES)
            elif text=='/news': reply=news_text()
            elif chat in pending:
                try:
                    p=float(text); sym=pending[chat]; market=s['markets'].get(sym,{})
                    if not math.isfinite(p) or p<=0 or len(alerts)>=100: raise ValueError()
                    if time.time()*1000-market.get('last',0)>1800000: reply='Market data unavailable or stale. Try again later.'
                    else:
                        alerts.append(dict(id=uuid.uuid4().hex[:8],symbol=sym,price=p,created=int(time.time()*1000))); pending.pop(chat); reply=f'{sym} price cross alert set at {p:g}. Either direction. 15M close only.'
                except ValueError: reply='Enter a positive price (max 100 alerts).'
            if reply: send(TOKEN,chat,reply,menu)
        s['offset']=u['update_id']+1; save(s)
def maintenance(s):
    now=datetime.now(IST); day=now.date().isoformat()
    if now.hour>=9 and s['heartbeat'].get('day')!=day:
        for chat in CHATS: enqueue(s,chat,'💓 DAILY HEARTBEAT\nBot online\n'+status(s)+f'\nYour active alerts: {len(s["alerts"].get(chat,[]))}')
        s['heartbeat']={'day':day}; save(s)
    week=now.strftime('%G-%V')
    if (now.weekday()>0 or (now.hour,now.minute)>=(0,5)) and s['cleanup']!=week:
        removed=0
        for folder in (BASE/'logs',BASE/'__pycache__'):
            if not folder.is_dir() or folder.is_symlink(): continue
            for p in folder.iterdir():
                if p.is_file() and not p.is_symlink() and (p.name.endswith('.pyc') or (p.name.startswith('bot.log.') and time.time()-p.stat().st_mtime>7*86400)):
                    p.unlink(); removed+=1
        s['outbox'][:]=[x for x in s['outbox'] if time.time()-x['at']<7*86400]
        s['cleanup']=week; save(s); log.info('Weekly cleanup: %d expired files',removed)
def main():
    if not TOKEN or not CHATS: raise SystemExit('Configure Telegram credentials in .env')
    (BASE/'logs').mkdir(exist_ok=True)
    logging.basicConfig(level=logging.INFO,handlers=[RotatingFileHandler(BASE/'logs'/'bot.log',maxBytes=1024*1024,backupCount=3),logging.StreamHandler()])
    s=load(); signal.signal(signal.SIGTERM,lambda *_:STOP.set()); signal.signal(signal.SIGINT,lambda *_:STOP.set())
    if os.getenv('NEWS_ALERTS_ENABLED','true').lower() in ('true','1','yes'): start_news_worker(STOP,NEWS,TOKEN,CHATS,allow_groups=os.getenv('NEWS_SHARE_GROUPS','false').lower()=='true')
    last_scan={}; announced=set()
    while not STOP.is_set():
        for sym in SOURCES:
            slot=int((time.time()-5)//900)
            if last_scan.get(sym)!=slot:
                try:
                    scan(s,sym)
                    if s['markets'].get(sym,{}).get('last',0)>=slot*900000-1: last_scan[sym]=slot
                except Exception as e: log.warning('%s scan failed: %s',sym,type(e).__name__)
        for sym in SOURCES:
            try:
                update_trends(s,sym,fetch,broadcast,save,announced)
            except Exception as e: log.warning("%s trend failed: %s",sym,type(e).__name__)
        try: commands(s); maintenance(s); flush(s)
        except Exception as e: log.warning('Loop failed: %s',type(e).__name__)
        STOP.wait(10)
if __name__=='__main__': main()
