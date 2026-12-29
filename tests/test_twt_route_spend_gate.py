"""TwT over its socket skips the lifetime gate; every other route keeps it."""

import unittest
from unittest import mock

from backend.shared import model_router


class TwtRouteSpendGate(unittest.TestCase):
    def setUp(self):
        over_cap = {"spent": 29.88, "unknown": 1224}
        for patcher in (
            mock.patch.object(model_router.pricing, "spend_cap", return_value=2.0),
            mock.patch.object(
                model_router.runs, "total_metered_spend", return_value=over_cap
            ),
            mock.patch.dict("os.environ", {"NEBIUS_API_KEY": "test-key"}),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_twt_route_resolves_over_the_lifetime_cap(self):
        with mock.patch.dict(
            "os.environ", {"TWT_UDS": "/run/twt/gateway.sock"}
        ):
            spec = model_router._twt_spec()
        self.assertEqual(spec["provider"], "twt")
        self.assertEqual(spec["model"], model_router.TWT_DEFAULT_MODEL)

    def test_twt_without_the_socket_stays_blocked(self):
        with mock.patch.dict("os.environ", {}, clear=True):
            with self.assertRaisesRegex(RuntimeError, "spend cap unverifiable"):
                model_router._twt_spec()

    def test_direct_nebius_route_stays_blocked(self):
        with self.assertRaisesRegex(RuntimeError, "spend cap unverifiable"):
            model_router._remote_spec("nebius", "any-model", "http://nebius.test/v1")

    def test_direct_nebius_route_blocks_at_the_cap_with_rated_spend(self):
        rated = {"spent": 29.88, "unknown": 0}
        with mock.patch.object(
            model_router.runs, "total_metered_spend", return_value=rated
        ):
            with self.assertRaisesRegex(RuntimeError, "spend cap hit"):
                model_router._remote_spec(
                    "nebius", "any-model", "http://nebius.test/v1"
                )


if __name__ == "__main__":
    unittest.main()
