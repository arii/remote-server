"""Direct Sheet append for the Agent Ledger poster (no network; all IO faked)."""

import importlib.util
import json
import os
import tempfile
import unittest
from unittest import mock

from backend.shared.cli import repo_root

_SCRIPT = os.path.join(repo_root(), "scripts", "ledger_post.py")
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
        self.assertIn(
            "%27Bookkeeping%27%21A%3AF:append?valueInputOption=RAW", append.full_url
        )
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

    def test_append_without_updated_cells_fails_closed(self):
        token_path = _token_file()
        self.addCleanup(os.unlink, token_path)

        def fake_urlopen(request, timeout=None):
            if "oauth2.googleapis.com" in request.full_url:
                return _FakeResponse({"access_token": "tok"})
            return _FakeResponse({"updates": {}})

        with mock.patch.object(
            ledger_post.urllib.request, "urlopen", side_effect=fake_urlopen
        ):
            with self.assertRaises(RuntimeError):
                ledger_post.append_entry_direct(
                    "S5-Queue", "note", sheet="SHEETID", token_path=token_path
                )

    def test_missing_token_file_sends_only_intakes_to_form(self):
        with mock.patch.dict(os.environ, {"GOOGLE_TOKEN_FILE": "/nonexistent/t.json"}):
            with mock.patch.object(
                ledger_post.urllib.request,
                "urlopen",
                return_value=_FakeResponse("recorded", status=200),
            ) as opened:
                with self.assertRaisesRegex(RuntimeError, "Bookkeeping requires"):
                    ledger_post.post_entry("A", "note", status="Later", link="L")
                code = ledger_post.post_entry("A", "[issue] remote-server: Intake")
        self.assertEqual(code, 200)
        (request,), _ = opened.call_args
        self.assertIn("docs.google.com/forms", request.full_url)

    def test_failed_direct_append_does_not_pollute_intake_form(self):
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
        ) as opened:
            with mock.patch.dict(os.environ, {"GOOGLE_TOKEN_FILE": token_path}):
                with self.assertRaisesRegex(OSError, "network down"):
                    ledger_post.post_entry("A", "note")
        self.assertEqual(opened.call_count, 2)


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


class S5ContainerGuard(unittest.TestCase):
    def _patch_exists(self, existing):
        return mock.patch.object(
            ledger_post.os.path, "exists", side_effect=lambda p: p in existing
        )

    def test_refuses_on_s5_host_outside_docker(self):
        with self._patch_exists({"/home/ari/remote-server/docker-compose.yml"}):
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("S5_ALLOW_HOST_EXEC", None)
                with self.assertRaisesRegex(SystemExit, "remote-terminal-1"):
                    ledger_post.require_container_on_s5()

    def test_allows_inside_docker(self):
        with self._patch_exists(
            {"/.dockerenv", "/home/ari/remote-server/docker-compose.yml"}
        ):
            ledger_post.require_container_on_s5()

    def test_allows_non_s5_host(self):
        with self._patch_exists(set()):
            ledger_post.require_container_on_s5()

    def test_allows_explicit_override(self):
        with self._patch_exists({"/home/ari/remote-server/docker-compose.yml"}):
            with mock.patch.dict(os.environ, {"S5_ALLOW_HOST_EXEC": "1"}):
                ledger_post.require_container_on_s5()


if __name__ == "__main__":
    unittest.main()
