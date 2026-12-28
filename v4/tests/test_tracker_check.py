import unittest

from ai_job_engine.tracker_check import check


class TrackerCheckTests(unittest.TestCase):
    def test_reports_missing_duplicate_and_blank_but_not_awaited_columns(self):
        row = {'Application ID': 'a', 'Company': 'Alder', 'Salary Min': '', 'Response Type': ''}
        result = check([row, dict(row)], {'a': 'Alder, Engineer', 'b': 'Birch, Analyst'})
        self.assertEqual(result, {'missing': ['Birch, Analyst'], 'duplicates': ['a'],
                                  'blank': {'Salary Min': ['Alder', 'Alder']}})


if __name__ == '__main__':
    unittest.main()
