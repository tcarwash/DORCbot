"""Filtered, read-only PSK Reporter MQTT client and bounded latest-spot store."""
import json
import logging
import math
import re
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

import paho.mqtt.client as mqtt

logger = logging.getLogger("dorcbot.pskreporter")
CREDIT = "PSK Reporter by Philip Gladstone; MQTT feed by Tom Fanning M0LTE."
CALL = re.compile(r"[A-Z0-9]+(?:/[A-Z0-9]+)*\Z")


def valid_call(value):
    return isinstance(value, str) and len(value) <= 32 and CALL.fullmatch(value)


def normalize_report(data, source, now=None):
    """Convert the published compact JSON to our common spot format."""
    now = time.time() if now is None else now
    try:
        call = data["sc"].upper()
        receiver = data["rc"].upper()
        stamp = float(data.get("t_tx") or data["t"])
        hz = float(data["f"])
        if not valid_call(call) or not valid_call(receiver):
            return None
        if not math.isfinite(stamp) or not now - 86400 <= stamp <= now + 60:
            return None
        if not math.isfinite(hz) or hz <= 0:
            return None
        snr = data.get("rp")
        snr = float(snr) if snr is not None else None
        if snr is not None and not math.isfinite(snr):
            snr = None
        return {
            "dxcall": call, "spotter": receiver, "freq": f"{hz / 1000:.3f}",
            "time": datetime.fromtimestamp(stamp, timezone.utc).isoformat(),
            "mode": str(data.get("md") or ("WSPR" if source == "WSPR" else "?"))[:16],
            "source": source, "snr": snr,
            "receiver_grid": str(data.get("rl") or "")[:12],
            "sender_grid": str(data.get("sl") or "")[:12],
            "timestamp": stamp,
        }
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError, OSError):
        return None


class ReceptionStore:
    def __init__(self, path):
        self.path = Path(path)
        self.lock = threading.Lock()

    def connect(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self.path, timeout=5)
        db.execute("""CREATE TABLE IF NOT EXISTS latest_reception (
            callsign TEXT PRIMARY KEY, stamp REAL NOT NULL, data TEXT NOT NULL)""")
        return db

    def save(self, reports):
        with self.lock:
            db = self.connect()
            try:
                with db:
                    db.executemany("""INSERT INTO latest_reception VALUES (?, ?, ?)
                        ON CONFLICT(callsign) DO UPDATE SET stamp=excluded.stamp,data=excluded.data
                        WHERE excluded.stamp > latest_reception.stamp""",
                        [(r["dxcall"], r["timestamp"], json.dumps(r)) for r in reports])
                    db.execute("DELETE FROM latest_reception WHERE stamp < ?", (time.time() - 86400,))
            finally:
                db.close()

    def latest(self, calls, cutoff):
        if not calls:
            return []
        with self.lock:
            db = self.connect()
            try:
                rows = db.execute("SELECT callsign,data FROM latest_reception WHERE stamp >= ?", (cutoff,)).fetchall()
            finally:
                db.close()
        return [json.loads(value) for call, value in rows if call in calls]


class Reporter:
    def __init__(self, path, enabled=True, wspr=True, contact=""):
        self.enabled = enabled
        self.wspr = wspr
        self.store = ReceptionStore(path)
        self.lock = threading.RLock()
        self.calls = set()
        self.pending = {}
        self.connected = False
        self.started = False
        self.coverage_since = None
        self.received = 0
        contact = re.sub(r"[^A-Za-z0-9-]", "", contact)[:20]
        self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2,
                                  client_id=f"DORCbot-{contact}-{uuid.uuid4().hex[:8]}")
        self.client.on_connect = self.on_connect
        self.client.on_disconnect = self.on_disconnect
        self.client.on_message = self.on_message
        self.client.on_subscribe = self.on_subscribe
        self.client.reconnect_delay_set(min_delay=5, max_delay=120)
        self.client.tls_set()

    def topics(self, calls):
        prefixes = ["pskr/filter/v2"]
        if self.wspr:
            prefixes.append("wspr/filter/v2")
        return [f"{prefix}/+/+/{call.replace('/', '.')}/#"
                for call in sorted(calls) for prefix in prefixes]

    def start(self):
        if self.enabled and not self.started:
            self.client.connect_async("mqtt.pskreporter.info", 1884, keepalive=60)
            self.client.loop_start()
            self.started = True

    def set_calls(self, calls):
        new = {call.upper() for call in calls if isinstance(call, str) and valid_call(call.upper())}
        with self.lock:
            added, removed = new - self.calls, self.calls - new
            self.calls = new
            if self.connected:
                if removed:
                    self.client.unsubscribe(self.topics(removed))
                if added:
                    self.client.subscribe([(topic, 0) for topic in self.topics(added)])
                    self.coverage_since = time.time()
            if added or removed:
                logger.info("Reception watch list: %d callsigns (+%d -%d)", len(new), len(added), len(removed))

    def on_connect(self, client, userdata, flags, reason_code, properties):
        with self.lock:
            if reason_code.is_failure:
                logger.warning("PSK Reporter MQTT connection refused: %s", reason_code)
                return
            self.connected = True
            self.coverage_since = time.time()
            topics = self.topics(self.calls)
            if topics:
                client.subscribe([(topic, 0) for topic in topics])
            logger.info("PSK Reporter MQTT connected (TLS); %d filtered subscriptions", len(topics))

    def on_subscribe(self, client, userdata, mid, reason_codes, properties):
        denied = sum(code.is_failure for code in reason_codes)
        if denied:
            logger.warning("PSK Reporter refused %d subscriptions", denied)
        else:
            logger.info("PSK Reporter acknowledged %d subscriptions", len(reason_codes))

    def on_disconnect(self, client, userdata, disconnect_flags, reason_code, properties):
        with self.lock:
            self.connected = False
            self.coverage_since = None
        logger.warning("PSK Reporter MQTT disconnected: %s", reason_code)

    def on_message(self, client, userdata, message):
        try:
            data = json.loads(message.payload)
        except (ValueError, UnicodeError):
            return
        source = "WSPR" if message.topic.startswith("wspr/") else "PSKR"
        report = normalize_report(data, source)
        if not report:
            return
        with self.lock:
            call = report["dxcall"]
            if call not in self.calls:
                return
            previous = self.pending.get(call)
            if not previous or report["timestamp"] > previous["timestamp"]:
                self.pending[call] = report
            self.received += 1

    def flush(self):
        with self.lock:
            reports = list(self.pending.values())
            self.pending.clear()
        try:
            self.store.save(reports)
        except (sqlite3.Error, OSError):
            with self.lock:
                for report in reports:
                    call = report["dxcall"]
                    if call not in self.pending or report["timestamp"] > self.pending[call]["timestamp"]:
                        self.pending[call] = report
            raise

    def latest(self, calls, cutoff):
        if not self.enabled:
            return []
        self.flush()
        return self.store.latest(set(calls), cutoff)

    def status(self, cutoff):
        if not self.enabled:
            return None
        with self.lock:
            if not self.connected:
                return "PSK Reporter live feed disconnected; stored reception reports may be incomplete."
            if self.coverage_since is None or self.coverage_since > cutoff:
                return "PSK Reporter is live-only; requested history may include gaps before subscription or reconnect."
        return None
