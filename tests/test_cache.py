import tempfile
import unittest
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock

import requests
from dorcbot.cache import DataCache, warnings


class TestDataCache(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "cache.sqlite3"
        self.now = 1000
        self.cache = DataCache(self.path, max_entries=2, clock=lambda: self.now)

    def test_restart_and_expiry(self):
        fetch = Mock(return_value={"x": 1})
        self.cache.get("test", fetch, 60)
        restarted = DataCache(self.path, clock=lambda: self.now)
        self.assertEqual(restarted.get("test", fetch, 60), {"x": 1})
        fetch.assert_called_once()
        self.now += 61
        restarted.get("test", fetch, 60)
        self.assertEqual(fetch.call_count, 2)

    def test_stale_fallback_and_limit(self):
        self.cache.get("solar", lambda: 42, 10, 60)
        self.now += 11
        fail = Mock(side_effect=requests.Timeout())
        token = warnings.set(set())
        try:
            self.assertEqual(self.cache.get("solar", fail, 10, 60), 42)
            self.assertTrue(warnings.get())
        finally:
            warnings.reset(token)
        self.now += 60
        with self.assertRaises(requests.Timeout):
            self.cache.get("solar", fail, 10, 60)

    def test_coalescing(self):
        entered = threading.Event()
        release = threading.Event()
        def fetch():
            entered.set()
            release.wait(3)
            return 42
        loader = Mock(side_effect=fetch)
        with ThreadPoolExecutor(2) as executor:
            first = executor.submit(self.cache.get, "key", loader, 60)
            self.assertTrue(entered.wait(2))
            second = executor.submit(self.cache.get, "key", loader, 60)
            release.set()
            self.assertEqual(first.result(), second.result())
        loader.assert_called_once()

    def test_negative_and_eviction(self):
        fetch = Mock(return_value=None)
        self.cache.get("none", fetch, 60, negative_ttl=5)
        self.cache.get("none", fetch, 60, negative_ttl=5)
        fetch.assert_called_once()
        self.now += 6
        self.cache.get("none", fetch, 60, negative_ttl=5)
        self.assertEqual(fetch.call_count, 2)
        self.now += 1
        self.cache.get("two", lambda: 2, 60)
        self.now += 1
        self.cache.get("three", lambda: 3, 60)
        self.assertIsNone(self.cache.read("none"))
