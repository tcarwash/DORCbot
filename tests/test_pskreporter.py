import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock
from dorcbot.pskreporter import Reporter, ReceptionStore, normalize_report


class TestReception(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "reports.sqlite3"
        self.now = int(time.time())
        self.raw = {"sq": 123, "f": 14075528, "md": "FT8", "rp": -14,
                    "t": self.now - 10, "t_tx": self.now - 15, "sc": "AG7SU",
                    "rc": "W1AW", "sl": "CN85", "rl": "FN31"}

    def test_normalization(self):
        report = normalize_report(self.raw, "PSKR", self.now)
        self.assertEqual(report["freq"], "14075.528")
        self.assertEqual(report["timestamp"], self.now - 15)
        self.assertEqual(report["snr"], -14)
        self.assertEqual(report["spotter"], "W1AW")
        self.assertEqual(report["receiver_grid"], "FN31")
        self.assertIsNone(normalize_report({**self.raw, "f": "nan"}, "PSKR", self.now))
        self.assertIsNone(normalize_report({**self.raw, "t_tx": self.now - 90000}, "PSKR", self.now))

    def test_wspr_fallback_timestamp(self):
        data = dict(self.raw)
        del data["t_tx"]
        del data["md"]
        report = normalize_report(data, "WSPR", self.now)
        self.assertEqual(report["mode"], "WSPR")
        self.assertEqual(report["timestamp"], self.now - 10)

    def test_persistence_dedup_and_out_of_order(self):
        store = ReceptionStore(self.path)
        report = normalize_report(self.raw, "PSKR", self.now)
        store.save([report])
        old = normalize_report({**self.raw, "t_tx": self.now - 90}, "PSKR", self.now)
        store.save([old, report])
        restarted = ReceptionStore(self.path)
        self.assertEqual(restarted.latest({"AG7SU"}, self.now - 100), [report])
        self.assertEqual(restarted.latest({"W1AW"}, self.now - 100), [])
        self.assertEqual(restarted.latest({"AG7SU"}, self.now - 5), [])

    def test_filtered_subscriptions_and_reconnect(self):
        reporter = Reporter(self.path)
        reporter.client = Mock()
        reporter.set_calls(["ag7su", "F/M0LTE/P", "#"])
        reporter.on_connect(reporter.client, None, None, Mock(is_failure=False), None)
        subscriptions = reporter.client.subscribe.call_args.args[0]
        self.assertEqual(len(subscriptions), 4)
        self.assertIn(("pskr/filter/v2/+/+/F.M0LTE.P/#", 0), subscriptions)
        reporter.set_calls(["AG7SU"])
        reporter.client.unsubscribe.assert_called_once()
        reporter.on_disconnect(reporter.client, None, None, "closed", None)
        self.assertIn("disconnected", reporter.status(self.now))
        reporter.on_connect(reporter.client, None, None, Mock(is_failure=False), None)
        self.assertEqual(len(reporter.client.subscribe.call_args.args[0]), 2)

    def test_new_watched_callsign_receives_and_persists_future_spots(self):
        reporter = Reporter(self.path)
        reporter.client = Mock()
        reporter.set_calls(["AG7SU"])
        reporter.on_connect(reporter.client, None, None, Mock(is_failure=False), None)
        reporter.set_calls(["AG7SU", "N7ABC"])
        expected_topic = "pskr/filter/v2/+/+/N7ABC/#"
        self.assertIn((expected_topic, 0),
                      reporter.client.subscribe.call_args.args[0])
        msg = Mock(topic="pskr/filter/v2/20m/FT8/N7ABC/W1AW")
        msg.payload = json.dumps({**self.raw, "sc": "N7ABC"}).encode()
        reporter.on_message(None, None, msg)
        reporter.flush()
        self.assertEqual(len(ReceptionStore(self.path).latest(
            {"N7ABC"}, self.now - 100)), 1)

    def test_ingestion_only_watched_senders(self):
        reporter = Reporter(self.path)
        reporter.set_calls(["AG7SU"])
        msg = Mock(topic="pskr/filter/v2/20m/FT8/AG7SU/W1AW")
        msg.payload = json.dumps(self.raw).encode()
        reporter.on_message(None, None, msg)
        msg.payload = json.dumps({**self.raw, "sc": "K1ABC"}).encode()
        reporter.on_message(None, None, msg)
        self.assertEqual(len(reporter.latest(["AG7SU", "K1ABC"], self.now - 100)), 1)
