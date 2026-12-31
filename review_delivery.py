"""Isolated dispatch. Do not log response bodies, message content or credentials."""
from datetime import timedelta, datetime
import json
import os
import re
import uuid
import time
from http.client import HTTPSConnection, HTTPException
from urllib.parse import urlsplit
from urllib.error import HTTPError
import xml.etree.ElementTree as ET
from urllib.request import Request, build_opener
from review_line import api, JST, LINE, NoRedirect


def week_end(now):
    local = now.astimezone(JST) - timedelta(hours=22)
    return (local - timedelta(days=(local.weekday()+1) % 7)).date()


def feed(channel):
    if not re.fullmatch(r'UC[-\w]{22}', channel):
        raise ValueError('channel')
    url = 'https://www.youtube.com/feeds/videos.xml?channel_id=' + channel
    request = Request(url, headers={'User-Agent':'StockReviewNotifier/1.0 (GitHub Actions)'})
    with build_opener(NoRedirect).open(request, timeout=5) as response:
        root = ET.fromstring(response.read(512000))
    if not root.tag.endswith('}feed'):
        raise ValueError('feed')
    rows = []
    for entry in root.findall('{*}entry'):
        if entry.findtext('{*}channelId') != channel:
            raise ValueError('channel')
        title = ' '.join(entry.findtext('{*}title').split())
        if not title or re.search('https?:',title,re.I):
            continue
        rows.append((datetime.fromisoformat(entry.findtext('{*}published').replace('Z','+00:00')),
                     entry.findtext('{*}videoId'), title[:130]))
    return rows


def weekly(channels, now, fetch=feed, buffer=None):
    if len(set(channels)) != 10:
        raise ValueError('channels')
    day = week_end(now)
    end = datetime(day.year, day.month, day.day, 22, tzinfo=JST)
    saved = buffer('cache', day=str(day)) if buffer else {}
    saved = {k:v for k,v in saved.items() if k in channels}
    initial = len(saved)
    pending = [c for c in channels if c not in saved]
    for delay in (0, 3, 10):
        if not pending:
            break
        if delay and fetch is feed:
            time.sleep(delay)
        failed = []
        reasons = {}
        for channel in pending:
            try:
                rows = sorted(fetch(channel), reverse=True)
                available = [r for r in rows if end-timedelta(days=8) <= r[0] <= end]
                saved[channel] = [{'id':vid,'title':title} for _,vid,title in available[:2]]
            except Exception as exc:
                label = str(exc.code) if isinstance(exc, HTTPError) else type(exc).__name__
                reasons[label] = reasons.get(label, 0) + 1
                if not isinstance(exc, HTTPError) or exc.code in (500,502,503,504):
                    failed.append(channel)
        if reasons:
            print('RSS unavailable',reasons)
        pending = failed
    good = len(saved)
    if buffer and good>initial:
        buffer('store',day=str(day),channels=saved)
    items = {v['id']:v for ch in channels for v in saved.get(ch,[])}
    if not items or good < 8:
        print('RSS coverage',good,'videos',len(items))
        raise RuntimeError('coverage')
    return dict(day=str(day),items=list(items.values()),coverage=good)


def advance_daily(base, key, now, connection=HTTPSConnection, clock=time.monotonic):
    """Only resume already staged work. No securities, dates or SQL cross this interface."""
    local = now.astimezone(JST)
    seconds = (local.hour*60 + local.minute - 1230)*60 + local.second
    if local.weekday() >= 5 or not 0 <= seconds < 305:
        return
    end = clock() + 305 - seconds
    client = connection(urlsplit(base).hostname, timeout=10)
    try:
        for index in range(130):
            if clock() >= end:
                break
            client.request('POST', '/internal/line-delivery',
                           body=b'{"kind":"daily","action":"advance"}',
                           headers={'Authorization': 'Bearer '+key, 'Content-Type': 'application/json'})
            response = client.getresponse()
            if response.status != 200:
                break
            result = json.loads(response.read(1024))
            if result.get('state') == 'idle' and index < 4:
                time.sleep(6)
                continue
            if result.get('state') != 'calculating':
                print('Evening calculation', index+1, 'requests, published', result.get('state') == 'ready')
                break
    except (OSError, ValueError, HTTPException):
        print('Calculation interrupted. Scheduled recovery will resume.')
    finally:
        client.close()


def process(mode, env, now, call=api, collect=weekly):
    base = env['REVIEW_BASE_URL']
    key = env['REVIEW_DELIVERY_KEY']
    channel = env['LINE_CHANNEL_ACCESS_TOKEN'].strip()
    to = env['LINE_USER_ID'].strip()
    if not (re.fullmatch(r'https://[a-z0-9-]+\.[a-z0-9-]+\.workers\.dev',base)
            and re.fullmatch('[a-f0-9]{64}',key) and channel and re.fullmatch('U[a-fA-F0-9]{32}',to)):
        raise ValueError('config')

    def send(kind, action, **fields):
        return call(base+'/internal/line-delivery',key,dict(kind=kind,action=action,**fields))

    def gather():
        channels = json.loads(env['REVIEW_CHANNELS'])
        if collect is weekly:
            return collect(channels,now,buffer=lambda action,**f: send('weekly',action,**f))
        return collect(channels,now)

    kinds = ('daily','prices','weekly')
    if mode == 'inspect':
        for kind in kinds:
            send(kind,'inspect')
        return 'ledger ready'
    if mode == 'feeds':
        data = gather()
        print('RSS coverage',data['coverage'],'videos',len(data['items']))
        return 'feeds ready'
    if mode not in (*kinds, 'automatic', 'recovery'):
        raise ValueError('mode')
    if mode == 'daily' and call is api:
        advance_daily(base, key, now)
    failures = []
    outcomes = []
    local = now.astimezone(JST)
    for kind in (kinds if mode in ('automatic', 'recovery') else (mode,)):
        try:
            # Outside the primary trigger only retry already queued prices/weekly.
            # Daily can also be published after a failed publication callback.
            if mode == 'recovery' and kind != 'daily' and not send(kind,'inspect')['pending']:
                continue
            if kind == 'weekly' and mode != 'recovery':
                week = week_end(now)
                end = datetime(week.year,week.month,week.day,22,tzinfo=JST)
                status = send(kind,'inspect')
                if (str(week)>='2026-12-28' and local-end < timedelta(hours=18)
                        and not status['pending'] and (status['last'] or 0)<end.timestamp()*1000):
                    send(kind,'publish',**gather())
            quota = call(LINE+'quota',channel)
            used = call(LINE+'quota/consumption',channel)['totalUsage']
            cap = quota.get('value')
            if (quota.get('type')!='limited' or type(cap) is not int or type(used) is not int
                    or used<0 or min(cap,200)-used<=10):
                raise RuntimeError('quota')
            item = send(kind,'next')
            if item.get('empty'):
                outcomes.append(kind+'=no-due-item')
                continue
            token = item['id']
            msg = item['text']
            if not re.fullmatch('[0-9a-f]{64}',token) or not msg.startswith('【株式分析・新サイト】'):
                raise ValueError('payload')
            path = item['path']
            if not (kind=='daily' and re.fullmatch(r'/daily/\d{4}-\d\d-\d\d',path)
                    or kind=='prices' and path=='/watchlist' or kind=='weekly' and not path):
                raise ValueError('route')
            if path:
                msg += '\n'+base+path
            if len(msg.encode('utf-16-le'))>10000:
                raise ValueError('length')
            retry = str(uuid.uuid5(uuid.NAMESPACE_URL,base+'/delivery/'+token))
            try:
                call(LINE+'push',channel,{'to':to,'messages':[{'type':'text','text':msg}]},retry)
            except (Exception,SystemExit):
                send(kind,'fail',id=token)
                raise
            send(kind,'ack',id=token)
            outcomes.append(kind+'=accepted')
        except (Exception,SystemExit) as exc:
            failures.append(kind+' '+type(exc).__name__)
    if outcomes:
        print(' '.join(outcomes))
    if failures:
        raise SystemExit('Delivery incomplete: '+', '.join(failures))
    return 'delivery cycle complete'


if __name__ == '__main__':
    try:
        print(process(os.environ['MODE'], os.environ, datetime.now(JST)))
    except Exception as exc:
        raise SystemExit('Review stopped: '+type(exc).__name__) from None
