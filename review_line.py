"""Notify one existing recipient when a new independently published report is ready."""
import json
import os
import re
import uuid
from datetime import date, datetime, timedelta, timezone
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, Request, build_opener

JST = timezone(timedelta(hours=9))
LINE = "https://api.line.me/v2/bot/message/"


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def api(url, key, body=None, retry=None):
    headers = {"User-Agent": "StockReviewNotifier/1.0 (GitHub Actions)",
               "Authorization": "Bearer " + key, "Content-Type": "application/json"}
    if retry:
        headers["X-Line-Retry-Key"] = retry
    request = Request(url, None if body is None else json.dumps(body).encode(), headers)
    try:
        with build_opener(NoRedirect).open(request, timeout=12) as response:
            if response.status != 200:
                raise ValueError()
            return json.loads(response.read(8192))
    except HTTPError as error:
        if retry and error.code == 409 and error.headers.get("x-line-accepted-request-id"):
            return {"duplicate": True}
        stage = url.rsplit("/", 1)[-1]
        raise SystemExit(f"Notification stopped: {stage} HTTP {error.code}") from None


def run(mode, env, now, call=api):
    if mode not in ("test", "daily", "check"):
        raise ValueError()
    base = env["REVIEW_BASE_URL"]
    key = env["REVIEW_STATUS_KEY"]
    channel = env["LINE_CHANNEL_ACCESS_TOKEN"].strip()
    recipient = env["LINE_USER_ID"].strip()
    if not (re.fullmatch(r"https://[a-z0-9-]+\.[a-z0-9-]+\.workers\.dev", base)
            and re.fullmatch("[a-f0-9]{64}", key) and channel
            and re.fullmatch("U[a-fA-F0-9]{32}", recipient)):
        raise ValueError()
    ready = call(base + "/internal/line-ready", key)
    day, fin = (date.fromisoformat(ready[k]) for k in ("day", "fin"))
    local = now.astimezone(JST)
    if fin > day or day > local.date():
        raise ValueError()
    if mode == "daily":
        age = local - datetime(day.year, day.month, day.day, 15, 30, tzinfo=JST)
        if day.weekday() >= 5 or not timedelta() <= age < timedelta(hours=24):
            return "no fresh publication"
    quota = call(LINE + "quota", channel)
    used = call(LINE + "quota/consumption", channel)["totalUsage"]
    cap = quota.get("value")
    if (quota.get("type") != "limited" or type(cap) is not int or type(used) is not int
            or used < 0 or min(cap, 200) - used <= 10):
        raise ValueError("quota")
    if mode == "check":
        return "ready, no message"
    text = "【株式分析・新サイト】接続確認"
    if mode == "daily":
        text = f"【株式分析・新サイト】日次レポート\n終値 {day} ／ 財務基準日 {fin}\n{base}/daily/{day}"
    retry = str(uuid.uuid5(uuid.NAMESPACE_URL, f"{base}/line/{mode}/{day}"))
    result = call(LINE + "push", channel, {"to": recipient, "messages": [
        {"type": "text", "text": text}]}, retry)
    return "already accepted" if result.get("duplicate") else "accepted"


if __name__ == "__main__":
    try:
        print(run(os.environ["MODE"], os.environ, datetime.now(JST)))
    except Exception as exc:
        # Never log a URL, recipient, HTTP response or token.
        raise SystemExit("Notification stopped: " + type(exc).__name__) from None
