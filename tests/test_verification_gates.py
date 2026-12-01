"""Verification gates: static-only edits must be verifiable, and stale
spec-derived commands (naming deleted test files) must be filtered.

Regression tests for the #1489 class (config-only changes blocked as
"targeted checks did not verify the current edits" because non-test
check results were never recorded) and the #1814 class (specs naming
test files culled in #1827 hard-blocked pytest with exit 4).
"""

import importlib.util
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from backend.shared.cli import repo_root

_SCRIPT = os.path.join(repo_root(), "deep-agent", "coder.py")
_spec = importlib.util.spec_from_file_location("coder_under_test", _SCRIPT)
coder = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(coder)


def make_worktree(tmp, files):
    root = Path(tmp) / "wt"
    root.mkdir()
    for name, content in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    return str(root)


class RecordCheck(unittest.TestCase):
    def test_failed_check_only_runs_again_after_edit(self):
        tracker = coder.WriteTracker()
        with tempfile.TemporaryDirectory() as tmp:
            check = coder.build_check_tool(tmp, tracker, "arii/remote-server")
            args = {"command": "git diff --check"}
            with mock.patch.object(
                coder.subprocess,
                "run",
                return_value=mock.Mock(returncode=1, stdout="", stderr="bad diff"),
            ) as run:
                self.assertIn("bad diff", check.invoke(args))
                self.assertIn("bad diff", check.invoke(args))
                self.assertEqual(run.call_count, 1)
                tracker.mutations += 1
                self.assertIn("bad diff", check.invoke(args))
                self.assertEqual(run.call_count, 2)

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
    def test_static_only_edit_verifies(self):
        with tempfile.TemporaryDirectory() as tmp:
            worktree = make_worktree(tmp, {"AGENTS.md": "# hi\n"})
            tracker = coder.WriteTracker()
            tracker.add("AGENTS.md")
            targets = coder.targeted_checks(
                worktree, ["AGENTS.md"], "arii/remote-server"
            )
            self.assertEqual(len(targets), 1)
            argv = tuple(targets[0].split())
            tracker.record_check(argv, True, tracker.mutations)
            self.assertTrue(tracker.verified(worktree, "arii/remote-server"))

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


class StaleSpecCommands(unittest.TestCase):
    BRIEF = """# Spec

## Verification Commands

```sh
python3 -m pytest tests/test_keep.py tests/test_gone.py
python3 -m pytest tests/test_keep.py
python3 -m unittest tests.test_gone.TestThing
python3 -m unittest tests.test_keep
git diff --stat
```
"""

    def test_drops_commands_naming_deleted_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            worktree = make_worktree(
                tmp, {"tests/test_keep.py": "def test_x(): pass\n"}
            )
            commands = coder._brief_verification_commands(
                worktree, self.BRIEF, "arii/remote-server"
            )
            self.assertIn("python3 -m pytest tests/test_keep.py", commands)
            self.assertIn("python3 -m unittest tests.test_keep", commands)
            self.assertIn("git diff --stat", commands)
            self.assertNotIn(
                "python3 -m pytest tests/test_keep.py tests/test_gone.py",
                commands,
            )
            self.assertNotIn("python3 -m unittest tests.test_gone.TestThing", commands)


if __name__ == "__main__":
    unittest.main()
