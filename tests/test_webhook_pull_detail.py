"""A pull says what it brought in, not how many files changed."""

import os
import subprocess
import tempfile
import unittest

from backend.notify import webhook


class PullDetail(unittest.TestCase):
    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.origin = os.path.join(root, "origin")
        self.checkout = os.path.join(root, "checkout")
        self.git(root, "init", "-q", "-b", "main", self.origin)
        self.commit("first")
        self.git(root, "clone", "-q", self.origin, self.checkout)

    def git(self, path, *args):
        who = ["-c", "user.name=t", "-c", "user.email=t@example.com"]
        subprocess.run(["git", "-C", path, *who, *args], check=True)

    def commit(self, subject):
        with open(os.path.join(self.origin, "file"), "a") as f:
            f.write(subject + "\n")
        self.git(self.origin, "add", "file")
        self.git(self.origin, "commit", "-q", "-m", subject, "-m", "Body text")

    def pull(self):
        ok, detail, advanced, _ = webhook.webhook_pull(self.checkout)
        self.assertTrue(ok)
        return detail, advanced

    def test_one_commit_shows_its_subject(self):
        self.commit("fix(now): answer in time (#1)")
        self.assertEqual(self.pull(), ("fix(now): answer in time (#1)", True))

    def test_several_commits_show_the_newest_and_count_the_rest(self):
        for subject in ("one", "two", "three"):
            self.commit(subject)
        self.assertEqual(self.pull(), ("three and 2 more commits", True))

    def test_nothing_new_keeps_its_wording(self):
        self.assertEqual(self.pull(), ("Already up to date.", False))

    def test_a_pull_past_an_untracked_file_shows_the_subject(self):
        with open(os.path.join(self.checkout, "notes"), "w") as f:
            f.write("mine")
        self.commit("add a page")
        self.assertEqual(
            self.pull(), ("healed: add a page (untracked files kept)", True)
        )

    def test_a_long_subject_keeps_the_count(self):
        self.commit("small")
        self.commit("x" * 300)
        detail, _ = self.pull()
        self.assertTrue(detail.endswith("x and 1 more commit"))
        self.assertLessEqual(len(detail), 200)

    def test_a_pull_records_the_files_it_changed(self):
        self.commit("fix(now): answer in time (#1)")
        _, _, advanced, observed = webhook.webhook_pull(self.checkout)
        self.assertTrue(advanced)
        self.assertEqual(observed["files"], ["file"])
        self.assertEqual(observed["files_total"], 1)

    def test_a_pull_with_nothing_new_records_no_files(self):
        _, _, advanced, observed = webhook.webhook_pull(self.checkout)
        self.assertFalse(advanced)
        self.assertNotIn("files", observed)


if __name__ == "__main__":
    unittest.main()
