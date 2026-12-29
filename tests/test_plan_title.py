"""A plan in Briefing is listed by what it is about."""

import tempfile
import unittest
from pathlib import Path

from backend.api.routers import jobs


class PlanTitle(unittest.TestCase):
    def plan(self, text):
        path = Path(tempfile.mkdtemp()) / "2026-11-22-briefing-plan.md"
        path.write_text(text, encoding="utf-8")
        return path

    def test_the_first_heading_is_the_title(self):
        text = "---\nowner: a\n---\n\nIntro line\n\n## Make Briefing faster\n\nBody"
        self.assertEqual(jobs.plan_title(self.plan(text)), "Make Briefing faster")

    def test_no_heading_falls_back_to_the_first_line(self):
        self.assertEqual(
            jobs.plan_title(self.plan("\nSpeed up the cold read.\nMore")),
            "Speed up the cold read.",
        )

    def test_an_empty_or_missing_file_has_no_title(self):
        self.assertEqual(jobs.plan_title(self.plan("")), "")
        self.assertEqual(jobs.plan_title(Path("/nonexistent/plan.md")), "")


if __name__ == "__main__":
    unittest.main()
