"""Verification gate regression tests."""

import tempfile
import unittest
from pathlib import Path

from backend.shared.cli import bootstrap

bootstrap()

import coder_verification as coder  # noqa: E402
from pipeline import BLOCKED, Pipeline  # noqa: E402


class SubmissionGate(unittest.TestCase):
    def test_standalone_submit_blocks_before_initializing(self):
        result = Pipeline(
            ".", "Submit the verified patch", issue_id=1, submit_pr=True
        ).run()
        self.assertEqual(result["status"], BLOCKED)
        self.assertIn("active queue claim", result["detail"])


def make_worktree(tmp, files):
    root = Path(tmp) / "wt"
    root.mkdir()
    for name, content in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    return str(root)


class RecordCheck(unittest.TestCase):
    def test_records_static_check_pass(self):
        tracker = coder.WriteTracker()
        tracker.add("AGENTS.md")
        argv = ("git", "diff", "--check", "--", "AGENTS.md")
        self.assertTrue(tracker.record_check(argv, True, tracker.mutations))
        self.assertEqual(tracker.checks[tuple(argv)], True)

    def test_ignores_stale_generation(self):
        tracker = coder.WriteTracker()
        tracker.add("AGENTS.md")
        tracker.mutations += 1  # edit after the check ran
        argv = ("git", "diff", "--check", "--", "AGENTS.md")
        self.assertFalse(tracker.record_check(argv, True, 0))
        self.assertEqual(tracker.checks, {})


class VerifiedStaticOnly(unittest.TestCase):
    def test_uncovered_py_file_still_blocks(self):
        with tempfile.TemporaryDirectory() as tmp:
            worktree = make_worktree(
                tmp,
                {
                    "AGENTS.md": "# hi\n",
                    "backend/shared/foo.py": "X = 1\n",
                    "backend/tests/test_foo.py": "def test_x(): pass\n",
                },
            )
            tracker = coder.WriteTracker()
            tracker.add("AGENTS.md")
            tracker.add("backend/shared/foo.py")
            static_argv = ("git", "diff", "--check", "--", "AGENTS.md")
            tracker.record_check(static_argv, True, tracker.mutations)
            # The .py file has a mapped test that never ran: still blocked.
            self.assertFalse(tracker.verified(worktree, "arii/remote-server"))


if __name__ == "__main__":
    unittest.main()
