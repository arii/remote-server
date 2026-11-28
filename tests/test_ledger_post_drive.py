"""Direct Sheet append for the Agent Ledger poster (no network; all IO faked)."""

import importlib.util
import io
import json
import os
import tempfile
import unittest
from unittest import mock

_SCRIPT = os.path.join(os.path.dirname(__file__), "..", "scripts", "ledger_post.py")
_spec = importlib.util.spec_from_file_location("ledger_post_under_test", _SCRIPT)
ledger_post = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ledger_post)


def _token_file():
    handle = tempfile.NamedTemporaryFile(
        mode="w", suffix=".json", delete=False, encoding="utf-8"
    )
    json.dump(
        {
            "client_id": "cid",
            "client_secret": "csec",
            "refresh_token": "rtok",
        },
        handle,
    )
    handle.close()
    return handle.name


class _FakeResponse:
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status = status

    def read(self):
        if isinstance(self._payload, str):
            return self._payload.encode("utf-8")
        return json.dumps(self._payload).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class AppendDirect(unittest.TestCase):
    def test_appends_row_with_sheet_columns(self):
        token_path = _token_file()
        self.addCleanup(os.unlink, token_path)
        calls = []

        def fake_urlopen(request, timeout=None):
            calls.append(request)
            url = request.full_url
            if "oauth2.googleapis.com" in url:
                return _FakeResponse({"access_token": "tok"})
            if "/v4/spreadsheets/" in url and ":append" not in url:
                return _FakeResponse({"sheets": [{"properties": {"title": "Ledger"}}]})
            return _FakeResponse({"updates": {"updatedCells": 6}})

        with mock.patch.object(
            ledger_post.urllib.request, "urlopen", side_effect=fake_urlopen
        ):
            cells = ledger_post.append_entry_direct(
                "S5-Queue",
                "claimed by queue run r1",
                status="Act",
                link="https://github.com/arii/remote-server/issues/1",
                sheet="SHEETID",
                token_path=token_path,
            )
        self.assertEqual(cells, 6)
        append = calls[-1]
        self.assertIn(":append?valueInputOption=USER_ENTERED", append.full_url)
        self.assertIn("SHEETID", append.full_url)
        self.assertEqual(append.get_header("Authorization"), "Bearer tok")
        row = json.loads(append.data)["values"][0]
        # Column order matches the live Sheet: Timestamp, Email, Agent,
        # Note, Status, Link.
        self.assertEqual(row[2], "S5-Queue")
        self.assertEqual(row[3], "claimed by queue run r1")
        self.assertEqual(row[4], "Act")
        self.assertEqual(row[5], "https://github.com/arii/remote-server/issues/1")
        self.assertTrue(row[0])  # Timestamp filled, not blank

    def test_empty_sheet_list_fails_closed(self):
        token_path = _token_file()
        self.addCleanup(os.unlink, token_path)

        def fake_urlopen(request, timeout=None):
            if "oauth2.googleapis.com" in request.full_url:
                return _FakeResponse({"access_token": "tok"})
            return _FakeResponse({"sheets": []})

        with mock.patch.object(
            ledger_post.urllib.request, "urlopen", side_effect=fake_urlopen
        ):
            with self.assertRaises(RuntimeError):
                ledger_post.append_entry_direct(
                    "S5-Queue", "note", sheet="SHEETID", token_path=token_path
                )

    def test_missing_token_file_goes_straight_to_form(self):
        with mock.patch.dict(os.environ, {"GOOGLE_TOKEN_FILE": "/nonexistent/t.json"}):
            with mock.patch.object(
                ledger_post.urllib.request,
                "urlopen",
                return_value=_FakeResponse("recorded", status=200),
            ) as opened:
                code = ledger_post.post_entry("A", "note", status="Later", link="L")
        self.assertEqual(code, 200)
        (request,), _ = opened.call_args
        self.assertIn("docs.google.com/forms", request.full_url)

    def test_failed_direct_append_falls_back_to_form(self):
        token_path = _token_file()
        self.addCleanup(os.unlink, token_path)

        def fake_urlopen(request, timeout=None):
            if "oauth2.googleapis.com" in request.full_url:
                return _FakeResponse({"access_token": "tok"})
            if "sheets.googleapis.com" in request.full_url:
                raise OSError("network down")
            return _FakeResponse("recorded", status=200)

        with mock.patch.object(
            ledger_post.urllib.request, "urlopen", side_effect=fake_urlopen
        ):
            with mock.patch.dict(os.environ, {"GOOGLE_TOKEN_FILE": token_path}):
                code = ledger_post.post_entry("A", "note")
        self.assertEqual(code, 200)


class Helpers(unittest.TestCase):
    def test_token_file_and_sheet_id_env_overrides(self):
        with mock.patch.dict(
            os.environ,
            {"GOOGLE_TOKEN_FILE": "/tmp/t.json", "AGENT_LEDGER_SHEET_ID": "SID"},
        ):
            self.assertEqual(ledger_post.token_file(), "/tmp/t.json")
            self.assertEqual(ledger_post.sheet_id(), "SID")
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("GOOGLE_TOKEN_FILE", None)
            os.environ.pop("AGENT_LEDGER_SHEET_ID", None)
            self.assertEqual(ledger_post.token_file(), ledger_post.DEFAULT_TOKEN_PATH)
            self.assertEqual(ledger_post.sheet_id(), ledger_post.DEFAULT_SHEET_ID)


if __name__ == "__main__":
    stream = io.StringIO()
    runner = unittest.TextTestRunner(stream=stream, verbosity=0)
    with mock.patch.dict(os.environ, {"GOOGLE_TOKEN_FILE": "/nonexistent/t.json"}):
        program = runner.run(unittest.defaultTestLoader.loadTestsFromName(__name__))
    print(stream.getvalue(), end="")
    if not program.wasSuccessful():
        raise SystemExit(1)
