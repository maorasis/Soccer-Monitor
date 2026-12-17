"""wallet_check: a key that does not control its wallet, or that is the Under trader's, is named."""
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

import wallet_check
from wallet_check import parse_env, problems

MINE = "0x1111111111111111111111111111111111111111"
OTHER = "0x2222222222222222222222222222222222222222"
UNDER = "0x3333333333333333333333333333333333333333"
SIGNER = "0x4444444444444444444444444444444444444444"


class ProblemTests(unittest.TestCase):
    def test_a_wallet_the_key_does_not_control_is_named(self):
        found = problems(MINE, (SIGNER, {SIGNER.lower(), UNDER.lower()}), None)
        self.assertEqual(len(found), 1)
        self.assertIn("does not control", found[0])
        self.assertNotIn(MINE, found[0], "addresses are masked")

    def test_a_matching_pair_is_clean(self):
        self.assertEqual(problems(MINE, (SIGNER, {SIGNER.lower(), MINE.lower()}), UNDER), [])

    def test_the_under_traders_key_is_named_even_when_the_wallet_differs(self):
        found = problems(OTHER, (SIGNER, {OTHER.lower(), UNDER.lower()}), UNDER)
        self.assertEqual(len(found), 1)
        self.assertIn("Under trader's key", found[0])

    def test_the_under_traders_wallet_is_named_without_needing_the_sdk(self):
        found = problems(UNDER, None, UNDER)
        self.assertEqual(len(found), 1)
        self.assertIn("Under trader's wallet", found[0])

    def test_no_verdict_without_the_sdk(self):
        self.assertEqual(problems(MINE, None, UNDER), [])

    def test_a_key_that_is_not_a_key_gives_no_verdict_and_no_crash(self):
        self.assertIsNone(wallet_check.derived_wallets("not a key"))


class EnvTests(unittest.TestCase):
    def test_env_lines_are_read_quotes_and_comments_handled(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / ".env"
            path.write_text("# SOCCER_SELL_WALLET_ADDRESS=0xno\nA='x y'\nB = \"2\"\n\nBAD LINE\n", encoding="utf-8")
            self.assertEqual(parse_env(str(path)), {"A": "x y", "B": "2"})
        self.assertEqual(parse_env("does/not/exist"), {})

    def test_the_check_script_lists_what_is_missing_and_prints_no_key(self):
        script = Path(__file__).resolve().parent.parent / "scripts" / "check_sell_wallet.py"
        with TemporaryDirectory() as folder:
            path = Path(folder) / ".env"
            path.write_text("SOCCER_SELL_WALLET_ADDRESS=" + MINE + "\n", encoding="utf-8")
            done = subprocess.run([sys.executable, str(script), str(path)], capture_output=True, text=True)
        self.assertEqual(done.returncode, 1)
        self.assertIn("MISSING: SOCCER_SELL_PRIVATE_KEY", done.stdout)
        self.assertNotIn("MISSING: SOCCER_SELL_WALLET_ADDRESS", done.stdout)


if __name__ == "__main__":
    unittest.main()
