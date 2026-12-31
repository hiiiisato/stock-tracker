from datetime import datetime
from unittest import TestCase
from unittest.mock import MagicMock
from review_delivery import advance_daily, JST


class Evening(TestCase):
    def drive(self, t, states):
        client = MagicMock()
        r = client.return_value.getresponse.return_value
        r.status = 200
        r.read.side_effect = states
        advance_daily('https://example.invalid', 'test', datetime.fromisoformat(t).replace(tzinfo=JST), client)
        if client.called:
            client.return_value.close.assert_called_once()
        return client.return_value.request

    def test_progress(self):
        more = b'{"state":"calculating"}'
        req = self.drive('2026-12-30T20:30:30', [more]*104+[b'{"state":"ready"}'])
        self.assertEqual(req.call_count, 105)
        self.assertEqual(req.call_args.kwargs['body'], b'{"kind":"daily","action":"advance"}')
        self.assertEqual(self.drive('2026-12-30T20:31', [more]*140).call_count, 130)

    def test_limits(self):
        for t in ['2026-12-30T20:29','2026-12-30T20:36','2027-01-03T20:31']:
            self.assertFalse(self.drive(t, []).called)
        for state in [TimeoutError(), b'{"state":"held"}', b'{}', b'bad']:
            self.assertEqual(self.drive('2026-12-30T20:31', [state]).call_count, 1)
