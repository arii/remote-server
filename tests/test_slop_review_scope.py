"""Submit-time slop review runs under its own receipt scope.

The pipeline settles its TwT receipt run before stage_submit, so a review
call reusing that run is refused ("Pipeline stopped") and fails the review
without looking at the diff (#1786, #1828). gated_submit must open a fresh
scope around review_diff.
"""

import importlib.util
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from backend.shared import ledger, twt_receipts
from backend.shared.cli import repo_root

_SCRIPT = os.path.join(repo_root(), "scripts", "slop_review.py")
_spec = importlib.util.spec_from_file_location("slop_review_under_test", _SCRIPT)
slop_review = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(slop_review)


class SlopReviewScope(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.object(ledger, "state_dir", return_value=root))
        self.ambient = twt_receipts.ReceiptRun("ambient-stopped")
        self.ambient.reconcile()
        self.assertTrue(self.ambient.stopped)
        token = twt_receipts.current.set(self.ambient)
        self.addCleanup(twt_receipts.current.reset, token)
        self.seen = []

    def fake_review(self, diff, skill, model_fn, ledger_fn):
        reply = model_fn("prompt")
        assert reply == "model says PASS"
        return {
            "status": "PASS",
            "verdict": None,
            "findings": [],
            "truncated": False,
            "detail": "clean",
        }

    def test_review_runs_under_a_live_scope(self):
        def model_factory():
            def model_fn(prompt):
                scope = twt_receipts.current.get()
                # Record liveness now: the scope settles when review_diff
                # returns, so asserting afterwards always sees stopped.
                self.seen.append((scope, scope is not None and scope.stopped))
                if scope is not None and scope.stopped:
                    raise RuntimeError("Pipeline stopped; refusing a new TwT request")
                return "model says PASS"

            return model_fn, lambda: None

        state = {}
        submit = slop_review.gated_submit(
            lambda *args, **kwargs: (True, "https://github.com/o/r/pull/1"),
            state,
            root=Path("/tmp"),
            gh=["gh"],
            model_factory=model_factory,
            diff_fn=lambda worktree_root: "some diff",
        )
        with (
            mock.patch.object(slop_review, "load_skill", return_value={}),
            mock.patch.object(slop_review, "post_comment", return_value=(True, "")),
            mock.patch.object(slop_review, "review_diff", side_effect=self.fake_review),
        ):
            ok, url = submit(object(), Path("/tmp"))
        self.assertTrue(ok)
        self.assertEqual(url, "https://github.com/o/r/pull/1")
        self.assertEqual(len(self.seen), 1)
        scope, was_stopped = self.seen[0]
        self.assertIsNot(scope, self.ambient)
        self.assertFalse(was_stopped)


if __name__ == "__main__":
    unittest.main()
