"""Read-only quote compatibility check. No database, artifacts, or quote output."""
import contextlib
from datetime import date, timedelta
import io
import os
from pathlib import Path
import sys
import time
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


class StopCheck(BaseException):
    pass


def check():
    import prices_yahoo
    target = date(2026, 12, 18)
    start = target - timedelta(days=prices_yahoo.ROLLING_REPAIR_DAYS-1)
    original = prices_yahoo.requests.get
    attempted = set()

    def once(url, **kwargs):
        if url in attempted or url != f'https://query1.finance.yahoo.com/v8/finance/chart/{code}.T':
            raise StopCheck()
        attempted.add(url)
        try:
            response = original(url, allow_redirects=False, **kwargs)
        except prices_yahoo.requests.RequestException:
            raise StopCheck()
        if response.status_code != 200:
            raise StopCheck()
        return response

    with patch.object(prices_yahoo.requests, 'get', once):
        for code in ('7203', '1306', '285A'):
            if attempted:
                time.sleep(2)
            rows = prices_yahoo._fetch_yahoo(code, start, target)
            bars = [x for x in rows if x['date'] == target.isoformat()]
            if len(bars) != 1:
                raise StopCheck()
            bar = bars[0]
            if not (bar['volume'] > 0 and 0 < bar['low'] <= min(bar['open'], bar['close'])
                    <= max(bar['open'], bar['close']) <= bar['high']):
                raise StopCheck()


if __name__ == '__main__':
    os.environ.clear()
    os.environ.update(dict.fromkeys(['JQUANTS_API_KEY','TIDB_HOST','TIDB_USER','TIDB_PASSWORD'], 'unused'))
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        try:
            with patch('dotenv.load_dotenv', return_value=False):
                check()
        except (StopCheck, Exception):
            sys.exit(1)
    print('Quote compatibility check passed.')
