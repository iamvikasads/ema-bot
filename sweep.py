from extras import structure_step

def step(s,h,l,c):
    """V3 order: EMA reset, structure update, then existing eligible sweeps."""
    s['ema']=c if 'ema' not in s else c*(2/36)+s['ema']*(34/36)
    levels=s.setdefault('levels',[])
    d=s.get('d',0)
    if d:
        opposite=(d==1 and c>s['ema']) or (d==2 and c<s['ema'])
        aligned=(d==1 and c<s['ema']) or (d==2 and c>s['ema'])
        if opposite: s['excursion']=True
        elif aligned and s.get('excursion'):
            s.update(next_bos=True,excursion=False)
            for a in levels: a.update(eligible=False,pending=False)
    event=structure_step(s,h,l,c)
    result=[]
    if event:
        name,price=event
        choch=name.endswith('CHoCH')
        result.append((name,price,''))
        if choch:
            levels.clear(); s.update(next_bos=True,excursion=False)
        eligible=choch or s.get('next_bos',False)
        if not choch: s['next_bos']=False
        levels.append(dict(price=price,kind='CHoCH' if choch else 'BOS',eligible=eligible,pending=False,i=s['i']))
        # TradingView has a shared 500 line limit; history normally occupies 100.
        del levels[:-500]
        if choch: return result
    for a in levels:
        if not a['eligible'] or a['i']==s['i']: continue
        p=a['price']; bullish=s['d']==2
        breach=l<p if bullish else h>p
        reclaim=c>p if bullish else c<p
        if reclaim:
            kind='S2' if a['pending'] else 'S1' if breach else ''
            if kind: result.append(('Bullish sweep' if bullish else 'Bearish sweep',p,kind+' '+a['kind']))
            a['pending']=False
        elif breach: a['pending']=True
    return result

def crossing(prev,close,p,direction=None):
    up=prev<=p<close
    down=prev>=p>close
    return up if direction=="up" else down if direction=="down" else up or down
