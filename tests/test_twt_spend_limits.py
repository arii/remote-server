"""The stack health probe checks the spend limits twt will start with."""

import importlib.util
import tempfile
import unittest
from pathlib import Path

# Tests run from the repo root.
ROOT = Path(".")
spec = importlib.util.spec_from_file_location(
    "s5_stack_health", "scripts/s5-stack-health.py"
)
health = importlib.util.module_from_spec(spec)
spec.loader.exec_module(health)


class SpendLimits(unittest.TestCase):
    def root(self, defaults, override=None):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / "twt.defaults.env").write_text(defaults)
        if override is not None:
            (root / "twt.env").write_text(override)
        return root

    def failure(self, *files):
        with self.assertRaises(health.CheckFailure) as caught:
            health.twt_spend_limits(self.root(*files))
        return str(caught.exception)

    DEFAULTS = "# defaults\nTWT_DAILY_BUDGET_USD=5.00\nTWT_SESSION_CAP_USD=1.00\n"

    def test_the_tracked_defaults_pass(self):
        self.assertEqual(health.twt_spend_limits(ROOT), {})
        self.assertEqual(health.twt_spend_limits(self.root(self.DEFAULTS)), {})

    def test_twt_env_replaces_a_default(self):
        root = self.root(
            self.DEFAULTS,
            "OTHER_KEY=x\nTWT_DAILY_BUDGET_USD=2.50\nTWT_SESSION_CAP_USD='0.25'\n",
        )
        self.assertEqual(health.twt_spend_limits(root), {})

    def test_a_limit_that_is_not_a_positive_number_fails(self):
        for bad in ("five", "", "-1", "0", "nan", "inf", "$5"):
            message = self.failure(self.DEFAULTS, f"TWT_DAILY_BUDGET_USD={bad}\n")
            self.assertIn(
                "TWT_DAILY_BUDGET_USD must be a dollar amount above 0", message
            )

    def test_a_missing_limit_fails(self):
        self.assertIn("TWT_SESSION_CAP_USD", self.failure("TWT_DAILY_BUDGET_USD=5\n"))

    def test_a_session_cap_above_the_daily_budget_fails(self):
        message = self.failure(self.DEFAULTS, "TWT_SESSION_CAP_USD=9\n")
        self.assertIn("TWT_SESSION_CAP_USD is above TWT_DAILY_BUDGET_USD", message)


if __name__ == "__main__":
    unittest.main()
