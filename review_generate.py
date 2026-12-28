"""Private review jobs. No production SQL connection or securities API."""
import json
import os
import re
import time
from datetime import datetime, timedelta

import requests
from review_line import JST
from review_delivery import week_end, feed as rss_feed
from review_monthly import monthly, fund_watch
from review_finance import same_close
from review_sim import simulate, shortlist


def call(action: str, **args):
    base=os.environ['REVIEW_BASE_URL'].rstrip('/')
    key=os.environ['REVIEW_DELIVERY_KEY']
    if not re.fullmatch(r'https://[a-z0-9-]+\.[a-z0-9-]+\.workers\.dev',base) or not re.fullmatch('[a-f0-9]{64}',key):
        raise ValueError('configuration')
    raw=json.dumps(dict(action=action,**args),ensure_ascii=False,allow_nan=False,separators=(',',':')).encode()
    if len(raw)>99000:
        raise ValueError('request size')
    res=requests.post(base+'/internal/generation',data=raw,headers={'Authorization':'Bearer '+key,
                     'Content-Type':'application/json'},allow_redirects=False,timeout=25)
    if res.status_code!=200:
        raise RuntimeError('generation '+str(res.status_code))
    return res.json()


def diagnosis(exc: Exception) -> str:
    # No URL, prompt, video identifiers or raw exception text in the public log.
    if type(exc) is RuntimeError and re.fullmatch(r'(generation|model) [1-5][0-9]{2}',str(exc)):
        return str(exc)
    if type(exc) is ValueError and str(exc) in ('clip','truncated','summary','request size'):
        return str(exc)
    return type(exc).__name__


def quota_window(response) -> str:
    # Never print API error messages, request data or unrecognised identifiers.
    windows=set()
    try:
        for detail in response.json()['error']['details']:
            for rule in detail.get('violations',[]):
                name=rule.get('quotaId','').lower()
                for unit in ('minute','day','hour'):
                    if 'per'+unit in name:
                        windows.add(unit)
    except (TypeError,ValueError,AttributeError,KeyError):
        pass
    return ','.join(sorted(windows)) or 'unknown'


class Model:
    def __init__(self, cap: int):
        self.left=cap

    def __call__(self, prompt: str, video: str | None=None) -> dict:
        if self.left<1 or os.environ.get('REVIEW_FREE_CONFIRMED')!='yes':
            raise RuntimeError('model disabled')
        self.left-=1
        parts=[{'text':prompt}]
        if video:
            if not re.fullmatch(r'[-\w]{11}',video,re.ASCII):
                raise ValueError('id')
            parts.insert(0,{'fileData':{'fileUri':'https://www.youtube.com/watch?v='+video}})
        if getattr(self,'after_video',False):
            time.sleep(20)
        self.after_video=bool(video)
        return self.generate(parts)

    def settings(self, parts):
        return {'responseMimeType':'application/json','temperature':0.1}

    def parse(self, text):
        return json.loads(text)

    def generate(self,parts: list) -> dict:
        for attempt in range(2):
            res=requests.post('https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent',
                headers={'x-goog-api-key':os.environ['GEMINI_API_KEY']},allow_redirects=False,timeout=150,
                json={'contents':[{'parts':parts}],'generationConfig':self.settings(parts)})
            if res.status_code not in (500,502,503,504) or attempt or getattr(self,'retried',False):
                break
            print('temporary model response',res.status_code,flush=True)
            self.retried=True
            time.sleep(8)
        if res.status_code!=200:
            if res.status_code==429:
                print('quota window',quota_window(res),flush=True)
            if res.status_code in (403,429):
                self.left=0
            raise RuntimeError('model '+str(res.status_code))
        result=res.json()['candidates'][0]
        if result.get('finishReason')!='STOP':
            raise ValueError('truncated')
        return self.parse(''.join(p.get('text','') for p in result['content']['parts'] if not p.get('thought')))


class VideoModel(Model):
    def settings(self,parts):
        import youtube_insights as yt
        config={'mediaResolution':'MEDIA_RESOLUTION_LOW'}
        if not any('fileData' in p for p in parts):
            config.update(responseMimeType='application/json',responseJsonSchema=yt.AGGREGATE_JSON_SCHEMA)
        return config

    def parse(self,text):
        import youtube_insights as yt
        obj=yt._parse_json(text)
        if not isinstance(obj,dict):
            raise ValueError('invalid response')
        return obj


def funds(today, api=call):
    saved=api('funds')
    errors=0
    for f in fund_watch.FUND_DEFS:
        k=f['fund_key']
        try:
            r=monthly(f,saved[k],today)
            if r:
                api('publish',k=k,data=dict(r,day=r['date']),previous=saved[k].get('day'))
        except Exception as exc:
            print('month',k,type(exc).__name__)
            errors+=1
    if errors:
        raise ValueError('month source')


def decision(model, api=call):
    ready=api('start')
    if not ready:
        print('No new confirmed session')
        return
    dh=dict(day=ready['day'],fin=ready['fin'])
    rows,bars,signals={},{},{}
    for start in range(0,ready['parts'],20):
        for page,values in api('pages',part=start,**dh):
            rows.update({r[0]:r for r in page})
            signals.update(values)
    if len(rows)!=ready['n'] or len(signals)<3800:
        raise ValueError('partial prices')
    if ready['state'].get('orders'):
        for start in range(0,320,20):
            pages=api('quotes',part=start,**dh)
            for page in pages:
                bars.update({r['code']:r for r in page if r['state']=='observed'})
            if len(pages)<20:
                break
        if any(not same_close(bars.get(c,{}).get('c'),r[2]) for c,r in rows.items()):
            raise ValueError('quote mismatch')
    context=api('context',**dh)
    ids=list(shortlist(rows,signals,[r[0] for r in ready['state']['pos']]+[o['code'] for o in ready['state'].get('orders',[])]+['1306'],context))
    if len(ids)>210:
        raise ValueError('history budget')
    histories={}
    for i in range(0,len(ids),12):
        histories.update(api('history',ids=ids[i:i+12],**dh))
    result=simulate(ready['state'],ready['day'],rows,bars,signals,model,histories,context)
    api('publish',k='ai',previous=ready['previous'],data=result,**dh)
    print('Simulation saved')


def provisional_report(digest):
    from collections import Counter
    themes=Counter()
    lines=[]
    for v in digest:
        themes.update({t.strip()[:40] for t in (v.get('themes') or []) if isinstance(t,str) and t.strip()})
        points=[x.strip()[:185] for x in v.get('key_points',[]) if isinstance(x,str) and x.strip()]
        lines.extend(['## '+str(v['channel'])+'　'+str(v['title'])[:90],str(v['market'])[:180],*points[:2]])
    repeated=[f'{t}（{n}本）' for t,n in sorted(themes.items(),key=lambda x:(-x[1],x[0])) if n>=2][:8]
    if repeated:
        lines[:0]=['## 複数の動画で言及されたテーマ','、'.join(repeated)]
    return dict(summary=f'暫定集計　動画別AI分析 {len(digest)}本。横断AI分析は未完了です。',
                report_md=chr(10).join(lines)[:12000],hot_themes=[],hot_stocks=[])


def videos(now, kind, model, api=call, cached_only=False):
    import youtube_insights as yt
    daily=kind=='daily'
    day=now.date() if daily else week_end(now)
    end=datetime(day.year,day.month,day.day,19 if daily else 22,tzinfo=JST)
    if daily and now<end:
        end-=timedelta(days=1)
        day=end.date()
    prev=api('report',k=kind) or {}
    if prev.get('day','')>str(day):
        return
    start=end-timedelta(days=1 if daily else yt.LOOKBACK_DAYS)
    channels={r['name'] for r in (yt.DAILY_CHANNELS if daily else yt.CHANNELS)}
    items={}
    picked=[]
    refreshed=set()
    for name,feed,*source in api('videos'):
        if name in channels and source:
            try:
                fresh=[[vid,title,ts.isoformat()] for ts,vid,title in rss_feed(source[0])]
                if fresh:
                    refreshed.add(name)
                feed=list({item[0]:item for item in feed+fresh}.values())
            except Exception:
                pass
        take=0
        for vid,title,stamp in sorted(feed,key=lambda r:r[2],reverse=True):
            if not start<=datetime.fromisoformat(stamp.replace('Z','+00:00'))<=end or yt.SKIP_TITLE.search(title):
                continue
            items[vid]=dict(title=title,channel=name,id=vid,published=stamp)
            if name in channels and take<(yt.DAILY_MAX_PER_CHANNEL if daily else yt.MAX_PER_CHANNEL):
                picked.append(vid)
                take+=1
    ids=list(items)
    if len(ids)>360:
        raise ValueError("feed budget")
    cache={x['id']:x for i in range(0,len(ids),40) for x in api('clips',ids=ids[i:i+40])}
    if not daily:
        for x in api('archive',day=str(day)):
            if start<=datetime.fromisoformat(x['published'].replace('Z','+00:00'))<=end:
                cache[x['id']]=x
    failures=0
    picked=sorted(set(picked),key=lambda v:(items[v]['published'],v),reverse=True)
    # Keep the weekly budget shared with the original account. Do not repeat
    # inference for any clip already present in the previous report.
    if str(day)==prev.get('day'):
        pending=[v['id'] for v in prev['videos'] if v['id'] not in cache]
        for i in range(0,len(pending),40):
            for clip in api('clips',ids=pending[i:i+40]):
                cache[clip['id']]=clip
        if any(vid not in cache for vid in pending):
            raise ValueError('clip cache incomplete')
    for vid in picked:
        if vid in cache or model.left<=1:
            continue
        try:
            analysis=model(yt.ANALYZE_PROMPT,vid)
            data={k:analysis.get(k) for k in ('market','stance','themes','stocks','key_points','actionable')}
            if not data['market'] or not isinstance(data['stocks'],list) or not isinstance(data['key_points'],list):
                raise ValueError('clip')
            data.update(items[vid],day=str(day))
            api('publish',k='clip:'+vid,data=data,previous=None)
            cache[vid]=data
        except Exception as exc:
            print('clip unavailable',diagnosis(exc),flush=True)
            failures+=1
    missing=sum(vid not in cache for vid in picked)
    digest=sorted((x for x in cache.values() if not daily or x['channel'] in channels),
                  key=lambda x:x['published'],reverse=True)[:100]
    print('video coverage',kind,'channels',len(refreshed),'analyzed',len(digest),'pending',missing,flush=True)
    if not digest:
        if daily and not picked and channels==refreshed:
            print('No videos in daily window')
            return
        raise ValueError('empty')
    same=str(day)==prev.get('day')
    if same and not {v['id'] for v in prev['videos']}.issubset({v['id'] for v in digest}):
        raise ValueError('report regression')
    equal=same and len(digest)==len(prev['videos'])
    if equal and (not prev.get('provisional') or cached_only):
        if failures:
            raise ValueError('retry')
        return
    # Use the same seven inputs, order and text limits as the legacy aggregator.
    material=[dict(channel=x['channel'],title=x['title'][:300],market=str(x['market'])[:500],
                   stance=str(x.get('stance') or '')[:300],themes=(x.get('themes') or [])[:6],
                   stocks=x.get('stocks') or [],
                   key_points=[str(k)[:200] for k in (x.get('key_points') or [])[:10]]) for x in digest]
    prompt=(yt.DAILY_PROMPT if daily else yt.WEEKLY_PROMPT).replace('{n}',str(len(digest))).replace(
        '{videos}',json.dumps(material,ensure_ascii=False))
    provisional=not model.left or cached_only
    if not provisional:
        try:
            out=model(prompt)
        except RuntimeError as exc:
            if diagnosis(exc) not in ('model 429','model 500','model 502','model 503','model 504'):
                raise
            print('report unavailable',diagnosis(exc),flush=True)
            provisional=True
    if provisional:
        if equal:
            raise ValueError('retry')
        out=provisional_report(digest)
        if same and not prev.get('provisional'):
            out['report_md']+='\n## 前回の横断分析（'+str(len(prev['videos']))+'本分）\n'+prev['report_md']
    if not all(isinstance(out.get(k),list) for k in ('hot_themes','hot_stocks')):
        raise ValueError('invalid report')
    if not all(isinstance(out.get(k),str) and out[k].strip() for k in ('summary','report_md')):
        raise ValueError('summary')
    data={k:out.get(k) for k in ('summary','report_md','hot_stocks','hot_themes','consensus','divergence')}
    if channels-refreshed:
        data['summary']=f'一部集計　未再確認{len(channels-refreshed)}チャンネル。'+data['summary']
    data.update(day=str(day),provisional=provisional,videos=[{k:v[k] for k in ('id','title','channel','published','market')} for v in digest],
                missingChannels=len(channels-refreshed),unavailable=missing,requested=len(set(picked)))
    api('publish',k=kind,data=data,previous=prev.get('day'))
    print('report saved',kind,'provisional',provisional,flush=True)
    if not cached_only and (failures or missing or provisional):
        raise ValueError('partial analysis')


def main():
    now=datetime.now(JST)
    mode=os.environ['MODE']
    if mode=='weekly_cached':
        return videos(now,'weekly',Model(0),cached_only=True)
    if mode!='funds' and os.environ.get('REVIEW_FREE_CONFIRMED')!='yes':
        raise RuntimeError('free tier unconfirmed')
    if mode=='funds':
        funds(now.date())
    elif mode=='ai':
        decision(Model(1))
    elif mode in ('daily','weekly'):
        import youtube_insights as yt
        videos(now,mode,VideoModel(1+(yt.DAILY_MAX_ANALYZE if mode=='daily' else yt.MAX_ANALYZE)))
    else:
        raise ValueError('mode')


if __name__=='__main__':
    try:
        main()
    except Exception as exc:
        reason=str(exc) if type(exc) in (RuntimeError,ValueError) and re.fullmatch(r'[a-z0-9 ]{1,45}',str(exc)) else ''
        print('Generation paused:',type(exc).__name__,reason)
        raise SystemExit(1) from None
