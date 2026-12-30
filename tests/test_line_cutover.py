from datetime import date
from pathlib import Path
import unittest
from unittest.mock import patch, Mock
import daily_report
import line_notify
import price_alerts


class LineCutover(unittest.TestCase):
    @patch.dict("os.environ", LINE_CHANNEL_ACCESS_TOKEN="token", LINE_USER_ID="me",
                LEGACY_LINE_DELIVERY="paused")
    def test_paused_before_network_and_notification_state(self):
        import youtube_insights
        with patch("line_notify.urllib.request.urlopen") as push, \
                patch("daily_report.ensure_table") as daily, \
                patch("price_alerts.ensure_schema") as alerts:
            cur = Mock()
            self.assertFalse(line_notify.is_configured())
            self.assertFalse(line_notify.push_text("test"))
            self.assertTrue(daily_report.notify_report_ready(date.today()))
            self.assertTrue(price_alerts.send_due_alerts(force=True))
            self.assertFalse(youtube_insights.notify_weekly(cur, date.today()))
            for mock in (push, daily, alerts, cur.execute):
                mock.assert_not_called()

    def test_old_jobs_never_receive_keys_by_default(self):
        path = Path(__file__).resolve().parents[1] / ".github/workflows"
        for name in ("daily", "price_alerts", "misc_batch"):
            workflow = (path / (name + ".yml")).read_text()
            for key in ("LINE_USER_ID", "LINE_CHANNEL_ACCESS_TOKEN"):
                self.assertIn("vars.LEGACY_LINE_DELIVERY == 'enabled' && secrets." + key, workflow)
                self.assertEqual(workflow.count("secrets." + key), 1)

    @patch.dict("os.environ", LEGACY_LINE_DELIVERY="")
    def test_paused_weekly_generation_and_recovery_never_set_notified(self):
        import youtube_insights as yt
        conn = Mock()
        conn.cursor.return_value.fetchone.return_value = (1,)
        with patch.object(yt,"GEMINI_API_KEY","test"), patch.object(yt,"get_conn",return_value=conn), \
                patch.object(yt,"ensure_tables"), patch.object(yt,"_gemini"), \
                patch.object(yt,"_gemini_json_preflight",return_value=True), \
                patch.object(yt,"_crawl_and_analyze",return_value={}), \
                patch.object(yt,"aggregate_weekly",return_value=True) as publish, \
                patch.object(yt,"notify_weekly") as notify:
            stats = yt.run_weekly(verbose=False)
            self.assertTrue(stats["report_generated"])
            self.assertTrue(stats["line_paused"])
            self.assertFalse(stats["notified"])
            self.assertTrue(yt.recover_weekly(verbose=False))
            publish.assert_called_once()
            notify.assert_not_called()

    @patch.dict("os.environ", {"LINE_CHANNEL_ACCESS_TOKEN":"dummy","LINE_USER_ID":"test"}, clear=True)
    def test_no_flag_means_paused_even_with_credentials(self):
        self.assertTrue(line_notify.paused())
        self.assertFalse(line_notify.is_configured())
        with patch("line_notify.urllib.request.urlopen") as post:
            self.assertFalse(line_notify.push_text("test"))
            post.assert_not_called()

    def test_review_delivery_switch_remains_independent(self):
        path = Path(__file__).resolve().parents[1] / ".github/workflows"
        workflow = (path / "review_line.yml").read_text()
        self.assertNotIn("LEGACY_LINE_DELIVERY", workflow)
        self.assertIn("vars.REVIEW_LINE_DAILY == 'enabled'", workflow)
