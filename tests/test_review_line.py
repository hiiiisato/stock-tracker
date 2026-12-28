import unittest
from datetime import datetime, timedelta
from unittest.mock import patch
from urllib.error import HTTPError
import review_line as r


class Notification(unittest.TestCase):
    def setUp(self):
        self.env = dict(REVIEW_BASE_URL="https://sample.example.workers.dev",
                        REVIEW_STATUS_KEY="b"*64, LINE_CHANNEL_ACCESS_TOKEN="fake",
                        LINE_USER_ID="U"+"0"*32)
        self.now = datetime(2026, 12, 28, 22, tzinfo=r.JST)
        self.ready = dict(day="2026-12-28", fin="2026-12-24")
        self.quota = dict(type="limited", value=200)
        self.used = 22
        self.sent = []

    def call(self, url, token, body=None, retry=None):
        if url.endswith("/internal/line-ready"):
            self.assertEqual(token, self.env["REVIEW_STATUS_KEY"])
            return self.ready
        self.assertEqual(token, "fake")
        if url.endswith("/quota"):
            return self.quota
        if url.endswith("/consumption"):
            return dict(totalUsage=self.used)
        self.assertEqual(url, r.LINE+"push")
        self.sent.append((body, retry))
        return {}

    def notify(self, mode="daily"):
        return r.run(mode, self.env, self.now, self.call)

    def test_retry(self):
        self.notify()
        self.now += timedelta(hours=17, minutes=29)
        self.notify()
        self.assertEqual(self.sent[0], self.sent[1])
        body, key = self.sent[0]
        self.assertEqual(body["to"], self.env["LINE_USER_ID"])
        self.assertIn("/daily/2026-12-28", body["messages"][0]["text"])
        self.assertIn("2026-12-24", body["messages"][0]["text"])
        self.assertTrue(key)
        self.now += timedelta(minutes=1)
        self.notify()
        self.assertEqual(len(self.sent), 2)

    def test_modes(self):
        self.notify("check")
        self.assertFalse(self.sent)
        self.notify("test")
        self.assertEqual(len(self.sent), 1)
        self.assertNotIn("https", str(self.sent))

    def test_no_quota(self):
        for self.used in [190, 500, -2, None, False]:
            with self.assertRaises(ValueError):
                self.notify()
        self.used = 0
        self.quota = {"type":"none"}
        with self.assertRaises(ValueError):
            self.notify()
        self.assertFalse(self.sent)

    def test_invalid(self):
        self.ready["day"] = "2026-12-25"
        self.notify()
        self.ready["day"] = "2026-12-29"
        with self.assertRaises(ValueError):
            self.notify()
        self.env["REVIEW_BASE_URL"] += "@example.org"
        with self.assertRaises(ValueError):
            self.notify()
        self.assertFalse(self.sent)

    @patch("review_line.build_opener")
    def test_duplicate(self, opener):
        headers = {}
        opener.return_value.open.side_effect = HTTPError(r.LINE+"push",409,"",headers,None)
        with self.assertRaisesRegex(SystemExit, "push HTTP 409"):
            r.api(r.LINE+"push","key",{},"retry")
        headers["x-line-accepted-request-id"] = "accepted"
        self.assertTrue(r.api(r.LINE+"push","key",{},"retry")["duplicate"])
