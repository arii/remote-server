"""The cause shown for a failing workflow names the failure, not a warning."""

import unittest

from backend.api.routers import ops

WARNING = {
    "path": ".github",
    "start_line": 2,
    "annotation_level": "warning",
    "message": "Node.js 20 is deprecated.",
}
ERROR = {
    "path": "src/app.py",
    "start_line": 7,
    "annotation_level": "failure",
    "message": "NameError: x",
}
JOB = {"name": "test", "conclusion": "failure", "failed_steps": ["Run pytest"]}


class WorkflowCause(unittest.TestCase):
    def test_names_the_job_and_the_error_over_a_warning(self):
        self.assertEqual(
            ops._diagnose([JOB], [WARNING, ERROR]),
            "Job 'test' failed: Run pytest. [src/app.py:7] NameError: x",
        )

    def test_a_warning_alone_does_not_replace_the_failed_job(self):
        self.assertEqual(
            ops._diagnose([JOB], [WARNING]), "Job 'test' failed: Run pytest."
        )

    def test_a_lone_warning_is_quoted_without_the_github_path(self):
        self.assertEqual(ops._diagnose([], [WARNING]), "Node.js 20 is deprecated.")

    def test_nothing_known_gives_no_text(self):
        self.assertEqual(ops._diagnose([], []), "")


if __name__ == "__main__":
    unittest.main()
