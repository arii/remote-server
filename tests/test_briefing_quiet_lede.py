"""A repo with nothing wrong gets a lede built from facts, not from a model."""

import unittest
from unittest import mock

from backend.api.routers import briefing

QUIET = {
    "repo": "remote-server",
    "attention": [],
    "failing_runs": [],
    "conflicts_lines": [],
    "prs": [
        {
            "number": 2108,
            "title": "tidy up how the all-repos feed reads GitHub",
            "draft": True,
        }
    ],
}
SPEC = {"provider": "ollama", "model": "m", "url": "u"}


class QuietLede(unittest.TestCase):
    def test_a_quiet_repo_never_reaches_the_model(self):
        with (
            mock.patch.object(briefing, "narrator_spec", return_value=SPEC),
            mock.patch.object(briefing, "_narrate_ollama") as model,
        ):
            text = briefing.narrate_briefing(QUIET)
        model.assert_not_called()
        self.assertEqual(text, "Nothing is failing or conflicted. 1 draft.")

    def test_counts_open_and_draft_pull_requests(self):
        prs = [{"number": 1}, {"number": 2}, {"number": 3, "draft": True}]
        self.assertEqual(
            briefing.quiet_lede({"prs": prs}),
            "Nothing is failing or conflicted. 2 open pull requests and 1 draft.",
        )
        self.assertEqual(
            briefing.quiet_lede({}),
            "Nothing is failing or conflicted. No pull requests are open.",
        )

    def test_trouble_still_goes_to_the_model(self):
        failing = {**QUIET, "failing_runs": ["deploy failed"]}
        with (
            mock.patch.object(briefing, "narrator_spec", return_value=SPEC),
            mock.patch.object(
                briefing, "_narrate_ollama", return_value=("Deploy failed.", False)
            ) as model,
        ):
            self.assertEqual(briefing.narrate_briefing(failing), "Deploy failed.")
        model.assert_called_once()

    def test_no_narrator_stays_silent(self):
        with mock.patch.object(briefing, "narrator_spec", return_value=None):
            self.assertIsNone(briefing.narrate_briefing(QUIET))


if __name__ == "__main__":
    unittest.main()
