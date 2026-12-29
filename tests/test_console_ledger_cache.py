"""ledger.read parses the console file once per change, not once per call."""

import json
import os
import tempfile
import unittest
from unittest import mock

from backend import ledger


class ConsoleLedgerCache(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.path = os.path.join(self.dir.name, "ledger.jsonl")
        env = {
            "BUTTONS_LEDGER_PATH": self.path,
            "EVAL_LEDGER": os.path.join(self.dir.name, "no-cli-ledger.jsonl"),
        }
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        ledger._console_cache = (None, [])
        with open(self.path, "w") as f:
            f.write(json.dumps({"kind": "webhook", "ts": 1, "repo": "a"}) + "\n")
            f.write("not json\n")
            f.write(json.dumps({"kind": "job", "ts": 2, "tags": ["x"]}) + "\n")

    def test_repeat_reads_parse_the_file_once(self):
        with mock.patch.object(ledger.json, "loads", wraps=json.loads) as loads:
            first = ledger.read(kind="webhook")
            parsed = loads.call_count
            second = ledger.read(kind="all")
            self.assertEqual(loads.call_count, parsed)
        self.assertEqual([e["repo"] for e in first], ["a"])
        self.assertEqual([e["ts"] for e in second], [2, 1])

    def test_an_append_shows_up_on_the_next_read(self):
        self.assertEqual(len(ledger.read(kind="all")), 2)
        ledger.append({"kind": "webhook", "repo": "b"})
        rows = ledger.read(kind="webhook")
        self.assertEqual([e["repo"] for e in rows], ["b", "a"])

    def test_a_caller_cannot_change_cached_rows(self):
        ledger.read(kind="job")[0]["tags"].append("changed")
        self.assertEqual(ledger.read(kind="job")[0]["tags"], ["x"])


if __name__ == "__main__":
    unittest.main()
