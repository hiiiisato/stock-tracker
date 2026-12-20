import unittest
from next.filings import compare


def doc(digest, value, start='2026-01-01', title='決算短信'):
    return dict(code='1234', published='2026-12-18T15:30:00', title=title,
                digest=digest, source=digest, standard='JP',
                entries=[dict(kind='forecast_annual', context='f', start=start,
                              end='2026-12-31', values={'dps': value})])


class Comparison(unittest.TestCase):
    def test_same_time_same_estimate(self):
        row, = compare([doc('q2', 0), doc('q3', 0)])
        self.assertEqual(len(row['sources']), 2)
        self.assertEqual(row['entry']['values']['dps'], 0)
        self.assertEqual(row['hold'], [])

    def test_inconsistent_records_are_never_selected_by_input_order(self):
        a, b = doc('q2', 2), doc('q3', None)
        for docs in ([a, b], [b, a]):
            row, = compare(docs)
            self.assertEqual(row['hold'], ['conflict'])
            self.assertIsNone(row['entry']['values'])
        self.assertEqual(a['entries'][0]['values']['dps'], 2)

    def test_short_reit_results_isolated(self):
        row, = compare([doc('r', 2, '2026-07-01', '決算短信（ＲＥＩＴ）')])
        self.assertEqual(row['hold'], ['nonstandard_period', 'reit'])
