"""Default-branch discovery for repo_sync (non-main defaults like hrm/leader)."""

import unittest
from pathlib import Path

from backend.core.git_helpers import _default_branch_ref


class FakeResult:
    def __init__(self, returncode=0, stdout=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = ""


def fake_run_factory(stdout="", returncode=0, exc=None):
    def fake_run(cmd, **kwargs):
        if exc is not None:
            raise exc
        assert cmd[:2] == ["git", "-c"] or cmd[0] == "git"
        return FakeResult(returncode, stdout)

    return fake_run


class DefaultBranchRef(unittest.TestCase):
    def test_discovers_leader(self):
        run = fake_run_factory("refs/remotes/origin/leader\n")
        self.assertEqual(_default_branch_ref(run, Path("/tmp")), "origin/leader")

    def test_falls_back_on_failure(self):
        run = fake_run_factory("", returncode=1)
        self.assertEqual(_default_branch_ref(run, Path("/tmp")), "origin/main")

    def test_falls_back_on_garbage(self):
        run = fake_run_factory("not-a-ref\n")
        self.assertEqual(_default_branch_ref(run, Path("/tmp")), "origin/main")

    def test_falls_back_on_timeout(self):
        import subprocess

        run = fake_run_factory(exc=subprocess.TimeoutExpired("git", 30))
        self.assertEqual(_default_branch_ref(run, Path("/tmp")), "origin/main")


if __name__ == "__main__":
    unittest.main()
