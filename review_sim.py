"""Simulation only. One immutable closing decision; execution at the NEXT session."""
from datetime import date
from copy import deepcopy
import math

import ai_fund as old
from review_finance import fields, progress_note


def fill(order: dict, bar: dict, prev: float | None) -> float | None:
    o, h, l = (bar[k] for k in 'ohl')
    if not 0 < l <= o <= h:
        raise ValueError('bar')
    buy = order['side'] == 'buy'
    if h == l and (not prev or (o/prev-1)*100*(1 if buy else -1) >= old.STOP_LOCK_PCT - 1e-8):
        return None
    lp = order.get('limit')
    if lp is None:
        if buy and order.get('reference') and o>order['reference']*1.15:
            return None
        return o
    if buy:
        return min(o, lp) if l <= lp else None
    return max(o, lp) if h >= lp else None


def shortlist(rows: dict, signals: dict, held: list, context=None) -> dict:
    # Limit the history fetch before applying the original slope and 5-session tests.
    pool={c:s for c,s in signals.items() if c in rows and (s[5] or 0)>=3
          and 300<=rows[c][2]<=24000 and (rows[c][21] or 0)>=15e9 and s[1] is not None and s[1]<85}
    result={c:[] for c in held}
    for tag,sortkey,qualify,cap in [
        ('momentum',lambda s:-s[2],lambda s:s[2] is not None and s[2]>=10 and (s[3] or 0)>0,40),
        ('dip',lambda s:s[1],lambda s:s[1]<45 and s[2] is not None and s[2]>-12,60),
        ('breakout',lambda s:-s[4],lambda s:s[6] is not None and s[6]>=-1 and (s[4] or 0)>=1.3,12)]:
        for c in sorted((k for k,v in pool.items() if qualify(v)),key=lambda c:sortkey(pool[c]))[:cap]:
            result.setdefault(c,[]).append(tag)
    if context:
        leaders,slow=[],[]
        flagged=set()
        for item in context.get('notices',[]):
            c=item['code']
            if c not in pool or c in flagged or len(flagged)>=22:
                continue
            s=pool[c]
            if '自己株式' in item['title']:
                if s[2] is None or s[2]<=-12 or s[1]>=78:
                    continue
                tag='buyback'
            elif s[6] is not None and s[6]>=-15:
                tag='event'
            else:
                continue
            flagged.add(c)
            result.setdefault(c,[]).append(tag)
        for name,ids in context['groups']:
            liquid=[c for c in ids if c in rows and c in signals and (signals[c][5] or 0)>=3
                    and 300<=rows[c][2]<=24000 and signals[c][2] is not None]
            if len(liquid)<8:
                continue
            move=sum(signals[c][2] for c in liquid)/len(liquid)
            if move>=10:
                leaders.append((move,name,[c for c in liquid if c in pool and (pool[c][3] or 0)>0]))
            if name in context['flows'] and sum(rows[c][2]*rows[c][3] for c in liquid)>=1e10:
                slow.append((sum(rows[c][2]*rows[c][3] for c in liquid),name,
                             [c for c in liquid if c in pool and pool[c][2]<12 and pool[c][1]<65]))
        for tag,groups,idx in [('theme_leader',leaders,2),('laggard',slow,5)]:
            for _,name,tickers in sorted(groups,reverse=True)[:5]:
                for c in sorted(tickers,key=lambda c:pool[c][idx],reverse=True)[:5]:
                    result.setdefault(c,[]).append(tag+':'+name)
    return result


def simulate(previous: dict, day: str, rows: dict, bars: dict, signals: dict, ask, histories=None, context=None) -> dict:
    if previous['day'] >= day:
        raise ValueError('stale')
    state = deepcopy(previous)
    pos = {r[0]: r for r in state['pos']}
    cash = state['cash']
    details = state.setdefault('details', {})
    highs = state.setdefault('highs', {})
    trades = state.setdefault('trades', [])
    for order in sorted(state.get('orders', []), key=lambda r:r['side']=='buy'):
        c = order['code']
        if c not in rows or c not in bars:
            raise ValueError('unpriced order')
        price = fill(order,bars[c],rows[c][27] if len(rows[c])>27 else None)
        n = 0
        if price and order['side']=='sell':
            n = pos.pop(c)[2]
            cash += price*n*(1-old.COST_RATE)
            details.pop(c,None)
            highs.pop(c,None)
        elif price and len(pos)<old.N_POSITIONS and c not in pos:
            n = 100*int(min(order['budget'],cash/(1+old.COST_RATE))//(price*100))
            if n:
                cash -= n*price*(1+old.COST_RATE)
                pos[c]=[c,rows[c][1],n,round(price*(1+old.COST_RATE),2),day,order['reason']]
                details[c]={k:order.get(k) for k in ('style','catalyst','strategy','thesis')}
        trades.append(dict(code=c,side=order['side'],day=day,shares=n,price=price if n else None,reason=order['reason'][:120]))
    trades[:]=trades[-60:]
    if cash < -0.001:
        raise ValueError('cash')
    state.update(cash=cash,pos=list(pos.values()))
    today=date.fromisoformat(day)
    cooldown={x['code'] for x in trades if x['side']=='sell' and x['shares'] and
              (today-date.fromisoformat(x['day'])).days < old.REBUY_COOLDOWN}
    cooldown.update(c for c,d in state.get('cooldown',{}).items()
                    if (today-date.fromisoformat(d)).days<old.REBUY_COOLDOWN)
    forced, held, options=[],[],[]
    nav=cash
    for c,name,n,cost,bought,why,*_ in pos.values():
        p=rows[c][2]
        if not p>0 or not cost>0:
            raise ValueError('unpriced')
        nav+=p*n
        high=highs[c]=max(p,highs.get(c,p))
        gain=(p/cost-1)*100
        hi=(high/cost-1)*100
        if gain<=old.LOSSCUT_PCT+1e-8 or (hi>=old.PROFIT_ARM_PCT and p<=high*(1-old._trail_pct(hi)/100)):
            forced.append(dict(code=c,side='sell',reason='損切り規律' if gain<0 else '利益保全規律'))
        sig=signals.get(c,[None]*3)
        held.append(dict({'thesis':''},**details.get(c,{}),code=c,name=name,avg_cost=cost,
                         buy_date=bought,close=p,pnl_pct=gain,hold_days=(today-date.fromisoformat(bought)).days,
                         rsi14=sig[1],chg25d=sig[2],chg5d=None,buy_reason=why))
    history=histories or {}
    def change(c,n):
        a=history.get(c,[])
        if len(a)>n and a[-1]==rows[c][2] and a[-n-1]>0:
            return round((a[-1]/a[-n-1]-1)*100,2)
    for h in held:
        h['chg5d']=change(h['code'],5)
    counts={'momentum':8,'dip':6,'breakout':8,'buyback':6,'event':8}
    benchmark=history.get(old.BENCH_CODE,[])
    up=len(benchmark)>=200 and benchmark[-1]>=sum(benchmark[-200:])/200
    for c,tags in shortlist(rows,signals,pos,context).items():
        s=signals.get(c)
        if not s:
            continue
        if c in pos or c in cooldown or c not in rows:
            continue
        r=rows[c]
        a=history.get(c,[])
        ch=change(c,5)
        accepted=[]
        for t in tags:
            if t=='event' and (ch is None or not 6<=ch<=18):
                continue
            if t.startswith('theme_leader:') and (not up or ch is None or ch<=-4):
                continue
            if t.startswith('laggard:') and (ch is None or ch<=-5 or len(a)<220 or sum(a[-200:])<sum(a[-220:-20])):
                continue
            if not counts.setdefault(t,3):
                continue
            if t=='momentum' and (ch is None or ch<=-4):
                continue
            if t=='dip' and (ch is None or ch<=2 or len(a)<220 or not sum(a[-220:-20])<sum(a[-200:])<200*r[2]):
                continue
            counts[t]-=1
            accepted.append(t)
        if not accepted:
            continue
        event=next((v['day']+' '+v['title'][:90] for v in (context or {}).get('notices',[]) if v['code']==c),'')
        fm=fields(r)
        options.append(dict(code=c,name=r[1],tags=accepted,event=event,
                    close=r[2],chg5d=ch,chg25d=s[2],chg75d=change(c,75),rsi14=s[1],dev_high52w=s[6],
                    vol20_ratio=s[4],turnover_20d=s[5],per=fm.get('per',r[4]),roe=fm.get('roe',None if r[11] is None else r[11]*100),
                    fscore=fm.get('fscore'),
                    theo_ratio=r[6][0]/r[2] if r[6] else None,op_growth=fm.get('op_growth')))
    options=options[:44]
    allowed={o['code'] for o in options}
    if not allowed and not forced:
        raise ValueError('incomplete candidates')
    slots=old.N_POSITIONS-len(pos)+len(forced)
    available=cash+sum(rows[x['code']][2]*pos[x['code']][2]*.98 for x in forced)
    prompt=old._build_prompt(state,held,options,day+' 終値。欠損情報を推測しない。強制売却予定 '+','.join(x['code'] for x in forced),
           slots,available,state.get('policy'),str(trades[-4:]),
           '、'.join((context or {}).get('flows',[])[:5]),'',prog_map={c:progress_note(rows[c],day) for c in set(pos)|allowed})
    out=ask(prompt)
    if not isinstance(out.get('market_view'),str) or not out.get('market_view') or not out.get('policy') or not isinstance(out.get('sells'),list) or not isinstance(out.get('buys'),list):
        raise ValueError('decision missing')
    orders=forced[:]
    seen={o['code'] for o in forced}
    for side,items in [('sell',out['sells']),('buy',out['buys'])]:
        for x in items:
            c=str(x['code'])
            if c in seen or not x.get('reason'):
                continue
            if side=='sell':
                if c not in pos or len(orders)>=old.MAX_SWAPS:
                    continue
                available+=rows[c][2]*pos[c][2]*.98
                slots+=1
            else:
                if c not in allowed or slots<=0 or not x.get('catalyst'):
                    continue
                if x.get('style')=='先回り' and sum(details.get(v,{}).get('style')=='先回り' for v in pos if v not in seen)+sum(o.get('style')=='先回り' for o in orders if o['side']=='buy')>=old.MAX_ANTICIPATE:
                    continue
                budget=min(available,old.BUDGET_MAX,max(old.BUDGET_MIN,float(x['budget'])))
                if not math.isfinite(budget) or budget<max(old.BUDGET_MIN*.8,rows[c][2]*100):
                    continue
                available-=budget
                slots-=1
            _,limit=old._parse_order(x,rows[c][2])
            order={k:str(x.get(k) or '')[:400] for k in ('reason','catalyst','strategy','thesis','style')}
            orders.append(dict(order,code=c,side=side,reference=rows[c][2],limit=limit,budget=int(budget) if side=='buy' else None))
            seen.add(c)
    bench=[]
    for x in out.get('bench',[]):
        c=str(x['code'])
        if c in allowed-seen and len(bench)<old.N_BENCH:
            bench.append(dict(code=c,reason=str(x.get('reason',''))[:160]))
            seen.add(c)
    state.update(day=day,nav=round(nav),orders=orders,bench=bench,policy=str(out['policy'])[:1600],
                 view=str(out['market_view'])[:800],history=[[day,round(nav),round(cash),len(pos),rows.get(old.BENCH_CODE,[None]*3)[2]]]+state['history'][:119])
    return state
