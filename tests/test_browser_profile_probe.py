import io
import json
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from backend.api.routers import browser_view


class BrowserProfileProbeTest(unittest.TestCase):
    def test_marker_is_checked_only_after_session_recreation(self):
        for present in (True, False):
            with self.subTest(present=present):
                calls = []
                marker = None

                def command(path, *, method="GET", payload=None):
                    nonlocal marker
                    calls.append((path, method))
                    if path == "/status":
                        return {
                            "ready": True,
                            "nodes": [{"slots": [{"session": None}]}],
                        }
                    if path.endswith("/title"):
                        return browser_view.PROFILE_PROBE_TITLE
                    if path.endswith("/cookie"):
                        self.assertEqual(method, "POST")
                        marker = payload["cookie"]["name"]
                    if marker and path == f"/session/second/cookie/{marker}":
                        if method == "GET" and not present:
                            body = json.dumps({"value": {"error": "no such cookie"}})
                            raise HTTPError(
                                path, 404, "", {}, io.BytesIO(body.encode())
                            )

                with (
                    patch.object(
                        browser_view, "_profile_grid_command", side_effect=command
                    ),
                    patch.object(
                        browser_view,
                        "_grid_session_create",
                        side_effect=["first", "second"],
                    ),
                    patch.object(browser_view, "_grid_session_delete") as stop,
                ):
                    self.assertEqual(
                        browser_view.probe_profile_persistence(),
                        "present" if present else "absent",
                    )
                self.assertEqual(
                    [call.args[0] for call in stop.call_args_list], ["first", "second"]
                )
                self.assertEqual(
                    calls[-2:],
                    [
                        (f"/session/second/cookie/{marker}", "GET"),
                        (f"/session/second/cookie/{marker}", "DELETE"),
                    ],
                )

    def test_cleanup_failure_is_not_absence_and_releases_probe_lock(self):
        def command(path, *, method="GET", payload=None):
            if method == "DELETE":
                raise OSError("cookie cleanup failed")

        with (
            patch.object(
                browser_view, "_idle_profile_session", side_effect=["first", "second"]
            ),
            patch.object(browser_view, "_open_profile_fixture", return_value="/cookie"),
            patch.object(browser_view, "_profile_grid_command", side_effect=command),
            patch.object(browser_view, "_grid_session_delete") as stop,
        ):
            with self.assertRaisesRegex(OSError, "cookie cleanup failed"):
                browser_view.probe_profile_persistence()
        self.assertEqual(stop.call_count, 2)
        self.assertFalse(browser_view._profile_probe_lock.locked())

    def test_busy_grid_is_not_touched(self):
        with (
            patch.object(
                browser_view,
                "_profile_grid_command",
                return_value={
                    "ready": False,
                    "nodes": [{"slots": [{"session": {"sessionId": "live"}}]}],
                },
            ),
            patch.object(browser_view, "_grid_session_create") as start,
            patch.object(browser_view, "_grid_session_delete") as stop,
        ):
            with self.assertRaises(browser_view.ProfileProbeBusy):
                browser_view.probe_profile_persistence()
            start.assert_not_called()
            stop.assert_not_called()
