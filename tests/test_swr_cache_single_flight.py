"""Concurrent cold reads of one SWRCache key share a single fetch."""

import threading
import time
import unittest

from backend.api.cache import SWRCache


class SingleFlight(unittest.TestCase):
    def test_concurrent_cold_reads_fetch_once(self):
        cache = SWRCache(ttl=45.0, max_stale=300.0)
        calls = []
        started = threading.Event()

        def fetch():
            calls.append(1)
            started.set()
            time.sleep(0.3)
            return {"value": len(calls)}

        results = []
        threads = [
            threading.Thread(target=lambda: results.append(cache.read("all", fetch)))
            for _ in range(6)
        ]
        threads[0].start()
        started.wait(2)
        for thread in threads[1:]:
            thread.start()
        for thread in threads:
            thread.join(5)
        self.assertEqual(len(calls), 1)
        self.assertEqual([r["value"] for r in results], [1] * 6)
        self.assertEqual(sorted(r["cached"] for r in results), [False] + [True] * 5)

    def test_different_keys_do_not_wait_for_each_other(self):
        cache = SWRCache()
        release = threading.Event()
        slow = threading.Thread(
            target=lambda: cache.read("slow", lambda: release.wait(5) and {"k": "slow"})
        )
        slow.start()
        try:
            self.assertEqual(cache.read("fast", lambda: {"k": "fast"})["k"], "fast")
        finally:
            release.set()
            slow.join(5)

    def test_a_failed_cold_fetch_raises_and_caches_nothing(self):
        cache = SWRCache()

        def boom():
            raise RuntimeError("gh down")

        with self.assertRaisesRegex(RuntimeError, "gh down"):
            cache.read("all", boom)
        self.assertEqual(cache.read("all", lambda: {"ok": 1})["cached"], False)


if __name__ == "__main__":
    unittest.main()
