"""Independent confirmed CHoCH structure for each native Binance timeframe."""
import time, math
from copy import deepcopy
from extras import structure_step
FRAMES={'15M':('15m',900000),'1H':('1h',3600000),'4H':('4h',14400000)}
LABELS={0:'🟡 Neutral',1:'🔴 Bearish',2:'🟢 Bullish'}
def trend_message(symbol,frames):
    return '📊 '+symbol+' — Current market trend\n\n'+'\n'.join(f'{label} — {LABELS.get(frames.get(label,{}).get("d"),"Unavailable")}' for label in FRAMES)
def update_trends(s,symbol,fetch,broadcast,save,announced):
    old=s.setdefault('trends',{}).get(symbol,{})
    new=deepcopy(old)
    now=int((time.time()-5)*1000)
    for label,(interval,width) in FRAMES.items():
        expected=now//width*width-1
        m=new.get(label,{})
        if m.get('last')==expected: continue
        rows=fetch(symbol,None if 'last' not in m else m['last']+1,interval=interval)
        rows=[r for r in rows if int(r[6])<=expected and int(r[6])>m.get('last',-1)]
        if not rows or int(rows[-1][6])!=expected: raise ValueError('Missing latest '+label)
        last=m.get('last',int(rows[0][0])-1)
        for r in rows:
            if int(r[0])!=last+1 or int(r[6])!=int(r[0])+width-1: raise ValueError('Candle gap '+label)
            h,l,c=map(float,(r[2],r[3],r[4]))
            if not all(math.isfinite(x) and x>0 for x in (h,l,c)): raise ValueError('Invalid OHLC')
            structure_step(m,h,l,c); last=int(r[6]); m['last']=last
        new[label]=m
    changed=any(old.get(k,{}).get('d')!=new[k].get('d') for k in FRAMES)
    if new!=old or symbol not in announced:
        s['trends'][symbol]=new
        if changed or symbol not in announced: broadcast(s,trend_message(symbol,new))
        save(s); announced.add(symbol)
