import re
import unittest
from pathlib import Path

from decisions import DECISIONS, explain

FOLDER = Path(__file__).resolve().parents[1]


class DecisionTests(unittest.TestCase):
    def test_every_decision_the_code_logs_is_explained(self):
        code = ''.join((FOLDER / name).read_text(encoding='utf-8') for name in ('trader.py', 'rules.py'))
        used = set(re.findall(r"'((?:REJECT|SKIP)_[A-Z_]+|EXECUTED[A-Z_]*)'", code))
        self.assertTrue(used)
        self.assertEqual(sorted(used - set(DECISIONS)), [], 'add these to decisions.py')

    def test_unknown_decisions_are_shown_as_they_are(self):
        self.assertEqual(explain('SOMETHING_NEW'), ('❔', 'SOMETHING_NEW'))


if __name__ == '__main__':
    unittest.main()
