"""Tests for the local intake filer (all IO faked: no Sheet, no gh)."""

import importlib.util
import os
import unittest

from backend.shared.cli import repo_root

_SCRIPT = os.path.join(repo_root(), "scripts", "ledger_intake_filer.py")
_spec = importlib.util.spec_from_file_location(
    "ledger_intake_filer_under_test", _SCRIPT
)
filer = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(filer)


def row(source="Gemini", note="", status="Act", link="", intake_id="", status_col=""):
    return {
        "Timestamp": "11/28/2026 11:42:00",
        "Email Address": "",
        "Agent / Source": source,
        "Item / Note": note,
        "Status": status,
        "Link": link,
        "intake_id": intake_id,
        "dedupe_hash": "",
        "missing_fields": "",
        "status": status_col,
    }


GOOD_NOTE = (
    "[issue] arii/boomtick: Fix the thing\n"
    "Problem: it breaks\n"
    "Done when: it works\n"
    "Out of scope: Nothing."
)

HEADERS = [
    "Timestamp",
    "Email Address",
    "Agent / Source",
    "Item / Note",
    "Status",
    "Link",
    "intake_id",
    "dedupe_hash",
    "missing_fields",
    "status",
]


class Eligibility(unittest.TestCase):
    def test_rejects_non_act(self):
        self.assertFalse(
            filer.eligible(
                {"source": "Gemini", "note": GOOD_NOTE, "status": "Later", "link": ""}
            )
        )

    def test_single_line_note_validates(self):
        one_line = (
            "[issue] arii/boomtick: Fix it, Problem: it breaks, "
            "Done when: it works, Out of scope: Nothing."
        )
        self.assertTrue(
            filer.eligible(
                {"source": "Gemini", "note": one_line, "status": "Act", "link": ""}
            )
        )
        record = filer.task_record(one_line)
        self.assertEqual(record["title"], "Fix it")
        self.assertEqual(record["repo"], "boomtick")
        self.assertEqual(record["problem"], "it breaks")

    def test_rejects_unknown_repo(self):
        self.assertFalse(
            filer.eligible(
                {
                    "source": "Gemini",
                    "note": GOOD_NOTE.replace("arii/boomtick", "arii/other"),
                    "status": "Act",
                    "link": "",
                }
            )
        )

    def test_rejects_bad_link(self):
        self.assertFalse(
            filer.eligible(
                {
                    "source": "Gemini",
                    "note": GOOD_NOTE,
                    "status": "Act",
                    "link": "not a link",
                }
            )
        )

    def test_accepts_task_key_link(self):
        self.assertTrue(
            filer.eligible(
                {
                    "source": "Gemini",
                    "note": GOOD_NOTE,
                    "status": "Act",
                    "link": "task-abc-123",
                }
            )
        )

    def test_accepts_owner_prefixed_repo(self):
        self.assertTrue(
            filer.eligible(
                {"source": "Kiro", "note": GOOD_NOTE, "status": "Act", "link": ""}
            )
        )

    def test_rejects_foreign_owner(self):
        self.assertFalse(
            filer.eligible(
                {
                    "source": "Gemini",
                    "note": GOOD_NOTE.replace("arii/boomtick", "evil/boomtick"),
                    "status": "Act",
                    "link": "",
                }
            )
        )


class ProcessRows(unittest.TestCase):
    def run_filer(self, rows, state=None, max_per_day=5):
        posted, updated = [], []

        def post(source, note, status, link):
            posted.append((source, note, status, link))

        def update(row_number, keys):
            updated.append((row_number, keys))

        real_has = filer.has_ledger_issue
        real_file = filer.file_issue
        filer.has_ledger_issue = lambda repo, key: False
        filer.file_issue = lambda repo, title, body: "https://github.com/x/y/issues/1"
        try:
            actions, new_state = filer.process_rows(
                rows,
                HEADERS,
                dict(state or {}),
                "2026-11-28",
                max_per_day,
                True,
                post,
                update,
            )
        finally:
            filer.has_ledger_issue = real_has
            filer.file_issue = real_file
        return actions, new_state, posted, updated

    def test_dry_run_lists_without_writing(self):
        def post(*args):
            raise AssertionError("dry run must not post")

        def update(*args):
            raise AssertionError("dry run must not update")

        actions, _ = filer.process_rows(
            [row(note=GOOD_NOTE)],
            HEADERS,
            {"watermark": 0},
            "2026-11-28",
            5,
            False,
            post,
            update,
        )
        kinds = [kind for kind, _, _ in actions]
        self.assertIn("claimed", kinds)
        self.assertIn("dry-run", kinds)

    def test_files_complete_manifest(self):
        actions, state, posted, updated = self.run_filer([row(note=GOOD_NOTE)])
        kinds = [kind for kind, _, _ in actions]
        self.assertIn("claimed", kinds)
        self.assertIn("filed", kinds)
        self.assertEqual(len(updated), 1)
        number, keys = updated[0]
        self.assertEqual(number, 2)
        self.assertTrue(keys["intake_id"].startswith("ledger-intake-"))
        self.assertEqual(keys["status"], "NEW")
        self.assertTrue(any(p[2] == "Done" for p in posted))
        self.assertEqual(state["filed"], 1)

    def test_missing_field_gets_later_not_issue(self):
        actions, _, posted, _ = self.run_filer(
            [row(note="[issue] arii/boomtick: T\nProblem: x\nOut of scope: y")]
        )
        kinds = [kind for kind, _, _ in actions]
        self.assertIn("later-missing", kinds)
        self.assertNotIn("filed", kinds)
        self.assertTrue(any(p[2] == "Later" and "Done when" in p[1] for p in posted))

    def test_skips_claimed_and_ineligible(self):
        actions, _, _, _ = self.run_filer(
            [
                row(note=GOOD_NOTE, intake_id="ledger-intake-x", status_col="NEW"),
                row(note="hello there"),
            ]
        )
        kinds = [kind for kind, _, _ in actions]
        self.assertIn("skipped", kinds)
        self.assertNotIn("filed", kinds)

    def test_cap_blocks_sixth_with_one_warning(self):
        rows = [
            row(
                note=GOOD_NOTE.replace("Fix the thing", f"Fix thing {i}"),
                link=f"task-cap-{i}",
            )
            for i in range(7)
        ]
        actions, state, posted, _ = self.run_filer(rows)
        filed = [a for a in actions if a[0] == "filed"]
        caps = [a for a in actions if a[0] == "later-cap"]
        self.assertEqual(len(filed), 5)
        self.assertEqual(len(caps), 1)
        self.assertEqual(state["filed"], 5)

    def test_later_not_reposted_on_rerun(self):
        bad = "[issue] arii/boomtick: T\nProblem: x\nOut of scope: y"
        actions, state, _, _ = self.run_filer([row(note=bad)])
        self.assertEqual(len([a for a in actions if a[0] == "later-missing"]), 1)
        actions2, _, posted2, _ = self.run_filer(
            [row(note="old news"), row(note=bad)], state=state
        )
        self.assertNotIn("later-missing", [k for k, _, _ in actions2])
        self.assertEqual(len(posted2), 0)

    def test_duplicate_title_repo_skipped(self):
        _, state, _, _ = self.run_filer([row(note=GOOD_NOTE)])
        # Same title+repo in a later scan is a duplicate: no filing.
        _, state2, _, _ = self.run_filer([row(note=GOOD_NOTE)], state=state)
        actions, _, _, _ = self.run_filer(
            [row(note=GOOD_NOTE), row(note=GOOD_NOTE)], state=state2
        )
        kinds = [kind for kind, _, _ in actions]
        self.assertNotIn("filed", kinds)


if __name__ == "__main__":
    unittest.main()
