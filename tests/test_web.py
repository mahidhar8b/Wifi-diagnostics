"""Tests for the Phase 4 queries and JSON endpoints.

Flask ships a TEST CLIENT: it calls the routes directly, in-process, with no
server listening and no network involved. So these tests check the real
endpoints without anything to start up or shut down.

Each test builds its own database with samples at known times, which is what
lets us assert exactly which ones a time range should return.

Run with:   python -m unittest discover -s tests -v
"""

import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from wifidiag import queries  # noqa: E402
from wifidiag.models import (  # noqa: E402
    AccessPoint,
    Connection,
    DnsResult,
    PingResult,
    ProbeSample,
    Status,
    WifiSample,
)
from wifidiag.storage import Database  # noqa: E402
from wifidiag.web import create_app  # noqa: E402


def wifi_at(moment, signal=82, channel=44, access_points=None, status=Status.CONNECTED):
    return WifiSample(
        timestamp=moment,
        status=status,
        connection=Connection(
            connected=status is Status.CONNECTED,
            ssid="HomeNet" if status is Status.CONNECTED else None,
            bssid="3c:84:6a:9b:1d:e0" if status is Status.CONNECTED else None,
            signal_percent=signal if status is Status.CONNECTED else None,
            signal_dbm=-59,
            channel=channel if status is Status.CONNECTED else None,
            band_ghz=5.0,
            radio_type="802.11ac",
        ),
        access_points=access_points or [],
    )


def probes_at(moment, gateway_ms=2.5, internet_ms=50.0, gateway_loss=0.0, internet_loss=0.0):
    return ProbeSample(
        timestamp=moment,
        gateway_ip="192.168.1.1",
        gateway=PingResult("gateway", "192.168.1.1", 4, 4, gateway_loss, 2.0, gateway_ms, 4.0),
        internet=PingResult("internet", "1.1.1.1", 4, 4, internet_loss, 46.0, internet_ms, 53.0),
        dns=DnsResult("www.google.com", True, 17.27, "142.250.1.1"),
    )


class WebTestCase(unittest.TestCase):
    def setUp(self):
        self._directory = tempfile.TemporaryDirectory()
        self.path = Path(self._directory.name) / "test.db"
        self.addCleanup(self._directory.cleanup)

        self.now = datetime.now(timezone.utc)
        self.database = Database(self.path)
        self.addCleanup(self.database.close)

        self.app = create_app(self.path)
        self.client = self.app.test_client()

    def add(self, minutes_ago: float, **kwargs):
        """Add a sample that far in the past."""
        moment = self.now - timedelta(minutes=minutes_ago)
        probe_keys = {"gateway_ms", "internet_ms", "gateway_loss", "internet_loss"}
        probes = probes_at(moment, **{k: v for k, v in kwargs.items() if k in probe_keys})
        wifi = wifi_at(moment, **{k: v for k, v in kwargs.items() if k not in probe_keys})
        return self.database.insert_sample(wifi, probes)

    def get(self, path: str):
        response = self.client.get(path)
        self.assertEqual(response.status_code, 200)
        return response.get_json()


class TestStatusEndpoint(WebTestCase):
    def test_returns_the_most_recent_sample(self):
        self.add(minutes_ago=10, signal=40)
        self.add(minutes_ago=1, signal=90)

        payload = self.get("/api/status")
        self.assertTrue(payload["database"])
        self.assertEqual(payload["status"]["signal_percent"], 90)
        self.assertEqual(payload["status"]["ssid"], "HomeNet")

    def test_reports_how_stale_the_reading_is(self):
        # Without this the page would show a reading from three hours ago as
        # though it were live, which is the worst thing a monitor can do.
        self.add(minutes_ago=5)
        payload = self.get("/api/status")
        self.assertAlmostEqual(payload["status"]["age_seconds"], 300, delta=5)

    def test_includes_a_summary_of_coverage(self):
        for minutes in (30, 20, 10):
            self.add(minutes_ago=minutes)
        payload = self.get("/api/status")
        self.assertEqual(payload["summary"]["samples"], 3)

    def test_empty_database(self):
        payload = self.get("/api/status")
        self.assertTrue(payload["database"])
        self.assertIsNone(payload["status"])


class TestMissingDatabase(unittest.TestCase):
    def test_says_so_instead_of_failing(self):
        # Opening the dashboard before ever running the logger is normal, not
        # an error. Every endpoint should answer politely.
        app = create_app("definitely-not-a-real-file.db")
        client = app.test_client()
        for path in ("/api/status", "/api/history", "/api/channels"):
            response = client.get(path)
            self.assertEqual(response.status_code, 200)
            self.assertFalse(response.get_json()["database"])

    def test_the_page_itself_still_loads(self):
        app = create_app("definitely-not-a-real-file.db")
        response = app.test_client().get("/")
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"No samples yet", response.data)


class TestHistoryEndpoint(WebTestCase):
    def test_hour_range_is_not_bucketed(self):
        # 120 samples in an hour is few enough to draw honestly.
        for minutes in range(0, 30):
            self.add(minutes_ago=minutes)
        payload = self.get("/api/history?range=hour")

        self.assertIsNone(payload["bucket_seconds"])
        self.assertEqual(payload["point_count"], 30)

    def test_hour_range_excludes_older_samples(self):
        self.add(minutes_ago=5)
        self.add(minutes_ago=120)   # two hours ago
        payload = self.get("/api/history?range=hour")
        self.assertEqual(payload["point_count"], 1)

    def test_day_range_buckets_into_five_minutes(self):
        # Twelve samples spread over an hour land in twelve 5-minute buckets
        # only if each is in its own; here they are 5 minutes apart.
        for minutes in range(0, 60, 5):
            self.add(minutes_ago=minutes)
        payload = self.get("/api/history?range=day")

        self.assertEqual(payload["bucket_seconds"], 300)
        self.assertLessEqual(payload["point_count"], 13)
        self.assertGreater(payload["point_count"], 0)

    def test_a_bucket_averages_the_samples_inside_it(self):
        # Three samples inside one 5-minute bucket, gateway 10/20/30.
        #
        # Anchored to an EXPLICIT bucket-aligned moment rather than to
        # "100 minutes ago". history() buckets by
        # floor(unix_epoch / 300) * 300, which has nothing to do with the
        # wall-clock second this test happens to run at. Offsetting from
        # self.now let the three one-minute-apart samples occasionally
        # straddle a real bucket boundary -- rare, but a test that is only
        # sometimes true is worse than one that is reliably false, because
        # it hides instead of announcing the problem.
        bucket_start = int(self.now.timestamp()) // 300 * 300 - 3600  # an hour ago
        base = datetime.fromtimestamp(bucket_start, tz=timezone.utc)

        # 60s, 90s, 120s into the bucket: comfortably clear of both edges,
        # so no wall-clock second this test starts at can push them apart.
        for offset_seconds, latency in zip((60, 90, 120), (10.0, 20.0, 30.0)):
            moment = base + timedelta(seconds=offset_seconds)
            self.database.insert_sample(wifi_at(moment), probes_at(moment, gateway_ms=latency))

        payload = self.get("/api/history?range=day")
        buckets = [p for p in payload["points"] if p["gateway_avg_ms"] is not None]
        self.assertTrue(any(abs(p["gateway_avg_ms"] - 20.0) < 0.01 for p in buckets))

    def test_a_bucket_keeps_the_WORST_packet_loss(self):
        # This is the honesty rule. One 100%-loss sample among three would
        # average to 33% and read as "a bit lossy"; as a maximum it stays
        # 100% and reads as "everything stopped", because it did.
        base = 200
        for offset, loss in zip((0, 1, 2), (0.0, 0.0, 100.0)):
            self.add(minutes_ago=base + offset, internet_loss=loss)

        payload = self.get("/api/history?range=day")
        worst = max(p["internet_loss_percent"] for p in payload["points"]
                    if p["internet_loss_percent"] is not None)
        self.assertEqual(worst, 100.0)

    def test_week_range_buckets_into_half_hours(self):
        for hours in range(0, 12):
            self.add(minutes_ago=hours * 60)
        payload = self.get("/api/history?range=week")

        self.assertEqual(payload["bucket_seconds"], 1800)
        self.assertEqual(payload["point_count"], 12)

    def test_an_unknown_range_falls_back_instead_of_erroring(self):
        # A hand-edited URL should not be able to break the page.
        self.add(minutes_ago=1)
        payload = self.get("/api/history?range=fortnight")
        self.assertEqual(payload["range"], "hour")

    def test_a_disconnected_sample_leaves_a_gap_not_a_zero(self):
        # NULL draws as a break in the line. A zero would draw as "signal
        # dropped to nothing but the adapter was fine", which is a different
        # and untrue story.
        self.add(minutes_ago=2)
        self.add(minutes_ago=1, status=Status.DISCONNECTED)

        payload = self.get("/api/history?range=hour")
        self.assertIsNone(payload["points"][-1]["signal_percent"])
        self.assertEqual(payload["points"][-1]["status"], "disconnected")


class TestChannelsEndpoint(WebTestCase):
    def radios(self):
        return [
            AccessPoint("3c:84:6a:9b:1d:e0", "HomeNet", 82, -59, 44, 5.0, "802.11ac"),
            AccessPoint("00:aa:bb:cc:dd:ee", None, 40, -80, 6, 2.4, "802.11n"),
            AccessPoint("11:22:33:44:55:66", "Neighbour", 24, -88, 6, 2.4, "802.11ax"),
        ]

    def test_merges_scans_rather_than_trusting_one(self):
        # netsh hears a different subset of radios on each sweep. Observed on
        # a real machine: seven radios, then one, then seven again, with no
        # neighbour switching anything off. One scan is not a neighbourhood.
        everything = self.radios()
        self.add(minutes_ago=3, access_points=everything)
        self.add(minutes_ago=2, access_points=[everything[0]])   # a thin scan
        self.add(minutes_ago=1, access_points=[everything[0]])

        payload = self.get("/api/channels")
        self.assertEqual(len(payload["networks"]), 3)
        self.assertEqual(payload["scans_merged"], 3)

    def test_counts_radios_per_channel(self):
        self.add(minutes_ago=1, access_points=self.radios())
        payload = self.get("/api/channels")

        by_channel = {c["channel"]: c["radios"] for c in payload["channels"]}
        self.assertEqual(by_channel[6], 2)    # two radios crowding channel 6
        self.assertEqual(by_channel[44], 1)

    def test_reports_which_channel_we_are_on(self):
        self.add(minutes_ago=1, channel=6, access_points=self.radios())
        payload = self.get("/api/channels")
        self.assertEqual(payload["our_channel"], 6)

    def test_keeps_the_strongest_reading_for_each_radio(self):
        weak = [AccessPoint("00:aa:bb:cc:dd:ee", "Wobbly", 20, -90, 6, 2.4, "802.11n")]
        strong = [AccessPoint("00:aa:bb:cc:dd:ee", "Wobbly", 70, -65, 6, 2.4, "802.11n")]
        self.add(minutes_ago=3, access_points=weak)
        self.add(minutes_ago=1, access_points=strong)

        payload = self.get("/api/channels")
        self.assertEqual(len(payload["networks"]), 1)
        self.assertEqual(payload["networks"][0]["signal_percent"], 70)
        self.assertEqual(payload["networks"][0]["times_seen"], 2)

    def test_hidden_networks_still_occupy_a_channel(self):
        self.add(minutes_ago=1, access_points=self.radios())
        payload = self.get("/api/channels")
        hidden = [n for n in payload["networks"] if n["ssid"] is None]
        self.assertEqual(len(hidden), 1)
        self.assertEqual(hidden[0]["channel"], 6)

    def test_ignores_scans_outside_the_window(self):
        self.add(minutes_ago=180, access_points=self.radios())
        payload = self.get("/api/channels")
        self.assertEqual(payload["networks"], [])


class TestReadOnlyConnection(WebTestCase):
    def test_the_dashboard_cannot_write(self):
        # The web app has no business inserting samples. Opening read-only
        # means a bug that tried would fail here, loudly, instead of quietly
        # corrupting the logger's data.
        self.add(minutes_ago=1)
        connection = queries.connect(self.path)
        self.addCleanup(connection.close)

        import sqlite3
        with self.assertRaises(sqlite3.OperationalError):
            connection.execute("DELETE FROM samples")


class TestPage(WebTestCase):
    def test_serves_the_html(self):
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"WiFi Diagnostics", response.data)

    def test_chartjs_is_served_locally_not_from_a_cdn(self):
        # The whole point: this dashboard has to work when the internet does
        # not. A CDN link would blank the charts exactly when they matter.
        response = self.client.get("/")
        self.assertNotIn(b"//cdn.", response.data)
        self.assertNotIn(b"http://", response.data.replace(b"http://www.w3.org", b""))

        # close() matters here: serving a file keeps its handle open, and an
        # unclosed one produces a ResourceWarning in the test output.
        served = self.client.get("/static/chart.umd.min.js")
        self.assertEqual(served.status_code, 200)
        served.close()


if __name__ == "__main__":
    unittest.main()
