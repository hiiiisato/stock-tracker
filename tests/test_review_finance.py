import unittest
from review_finance import fields, progress_note, same_close


class FinanceCompatibility(unittest.TestCase):
    def test_precision(self):
        self.assertTrue(same_close(764.799987792969, 764.7999877929688))
        for value in (764.8001, 0, None, float("nan"), float("inf")):
            self.assertFalse(same_close(value, 764.8))

    def test_disclosure(self):
        self.assertEqual(fields([]), {})
        self.assertEqual(progress_note([], "2026-12-28"), "")
        row = [None]*30 + [{"fields": {"fscore": 0, "roe": None},
                            "progress": [2, -49.33, "2026-11-30", "2027-05-31"]}]
        self.assertEqual(fields(row)["fscore"], 0)
        self.assertIn("-49.3%", progress_note(row, "2026-12-28"))
        for day in ("2026-11-29", "2027-05-31"):
            self.assertEqual(progress_note(row, day), "")
