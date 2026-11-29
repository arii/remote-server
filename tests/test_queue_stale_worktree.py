"""Pre-dispatch stale worktree sweep: dead runs must not block redispatch.

A crashed run leaves .worktrees/issue-N (and its agent/issue-N branch)
behind, which fails the next dispatch inside `td worktree create`.
clear_stale_issue_worktree salvages tracked edits as a patch plus an
untracked inventory into the job dir, refuses primary/shared trees,
and frees path and branch together (proven by re-running td's exact
`worktree add -b` afterwards).
"""

import importlib.util
import os
import subprocess
import unittest
from pathlib import Path

from backend.shared.cli import repo_root

_SCRIPT = os.path.join(repo_root(), "scripts", "queue_runner.py")
_spec = importlib.util.spec_from_file_location("queue_runner_under_test", _SCRIPT)
qr = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(qr)


def git(*args, cwd):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)


def make_repo(path):
    path.mkdir(parents=True, exist_ok=True)
    git("init", "-q", "-b", "main", cwd=path)
    git("config", "user.email", "t@t", cwd=path)
    git("config", "user.name", "t", cwd=path)
    (path / "file.txt").write_text("v1\n", encoding="utf-8")
    git("add", ".", cwd=path)
    git("commit", "-qm", "init", cwd=path)
    git("remote", "add", "origin", str(path), cwd=path)
    git("fetch", "-q", "origin", cwd=path)
    git(
        "update-ref",
        "refs/remotes/origin/HEAD",
        "refs/remotes/origin/main",
        cwd=path,
    )
    return path


class ClearStaleIssueWorktree(unittest.TestCase):
    def setUp(self):
        import tempfile

        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "repo"
        make_repo(self.root)
        self.job_dir = Path(self.tmp.name) / "job"
        self.job_dir.mkdir()
        self.job = {
            "checkout": str(self.root),
            "issue": {"number": 7, "repo": "o/r", "title": "t", "body": "b"},
        }

    def worktree(self, branch="agent/issue-7", dirty=True):
        wt = self.root / ".worktrees" / "issue-7"
        git("worktree", "add", str(wt), "-b", branch, cwd=self.root)
        if dirty:
            (wt / "file.txt").write_text("v2\n", encoding="utf-8")
            (wt / "notes.txt").write_text("scratch\n", encoding="utf-8")
        return wt

    def test_missing_worktree_is_noop(self):
        self.assertIsNone(
            qr.clear_stale_issue_worktree(self.job, str(self.job_dir), None)
        )

    def test_dirty_worktree_salvaged_and_freed(self):
        self.worktree()
        patch = qr.clear_stale_issue_worktree(self.job, str(self.job_dir), None)
        self.assertEqual(patch, str(self.job_dir / "stale-worktree.patch"))
        saved = (self.job_dir / "stale-worktree.patch").read_text(encoding="utf-8")
        self.assertIn("-v1", saved)
        self.assertIn("+v2", saved)
        inventory = (self.job_dir / "stale-worktree-files.txt").read_text(
            encoding="utf-8"
        )
        self.assertIn("notes.txt", inventory)
        self.assertFalse((self.root / ".worktrees" / "issue-7").exists())
        # Commits survive under a renamed-aside branch.
        renamed = subprocess.run(
            ["git", "branch", "--list", "agent/issue-7-stale-*"],
            cwd=self.root,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        self.assertTrue(renamed, "stale branch must be renamed aside, not lost")
        # td's exact follow-up command now succeeds.
        subprocess.run(
            [
                "git",
                "worktree",
                "add",
                str(self.root / ".worktrees" / "issue-7"),
                "-b",
                "agent/issue-7",
            ],
            cwd=self.root,
            check=True,
            capture_output=True,
            text=True,
        )

    def test_clean_worktree_removed_silently(self):
        self.worktree(dirty=False)
        patch = qr.clear_stale_issue_worktree(self.job, str(self.job_dir), None)
        self.assertTrue(Path(patch).exists())
        self.assertFalse((self.root / ".worktrees" / "issue-7").exists())

    def test_primary_branch_refused(self):
        # A worktree checked out on the default branch is never removed,
        # even when it sits at the issue path.
        self.worktree(branch="agent/issue-7", dirty=True)
        git("checkout", "--detach", "HEAD", cwd=self.root)
        git("branch", "-D", "main", cwd=self.root)
        git("branch", "-m", "agent/issue-7", "main", cwd=self.root)
        with self.assertRaises(qr.SafetyStop):
            qr.clear_stale_issue_worktree(self.job, str(self.job_dir), None)
        # Nothing was touched: the tree and its edits survive.
        self.assertTrue((self.root / ".worktrees" / "issue-7").exists())

    def test_symlink_refused(self):
        link = self.root / ".worktrees" / "issue-7"
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to(self.root / "file.txt")
        with self.assertRaises(qr.SafetyStop):
            qr.clear_stale_issue_worktree(self.job, str(self.job_dir), None)

    def test_plain_directory_refused(self):
        # A stray non-worktree dir at the issue path is never deleted.
        stray = self.root / ".worktrees" / "issue-7"
        stray.mkdir(parents=True)
        (stray / "data.txt").write_text("x", encoding="utf-8")
        with self.assertRaises(qr.SafetyStop):
            qr.clear_stale_issue_worktree(self.job, str(self.job_dir), None)
        self.assertTrue((stray / "data.txt").exists())


if __name__ == "__main__":
    unittest.main()
