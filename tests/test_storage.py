"""Tests for the Phase 3 storage layer.

Each test gets its own database in a temporary directory, created fresh and
deleted afterwards by tempfile. Tests that share state pass or fail depending
on the order they run in, which is the worst kind of test to debug.

We use a real file rather than SQLite's ":memory:" database on purpose: WAL
mode and the on-disk footprint only exist for real files, and those are part
of what is being tested.

Run with:   python -m unittest discover -s tests -v
"""

import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from wifidiag.models import (  # noqa: E402
    AccessPoint,
    Connection,
    DnsResult,
    PingResult,
    ProbeSample,
    Status,
    WifiSample,
)
from wifidiag.storage import SCHEMA_VERSION, Database, to_iso  # noqa: E402

MOMENT = datetime(2026, 8, 28, 19, 15, 12, tzinfo=timezone.utc)


def make_wifi(moment=MOMENT, status=Status.CONNECTED, access_points=None) -> WifiSample:
    return WifiSample(
        timestamp=moment,
        status=status,
        connection=Connection(
            connected=status is Status.CONNECTED,
            ssid="HomeNet",
            bssid="3c:84:6a:9b:1d:e0",
            signal_percent=82,
            signal_dbm=-59,
            signal_dbm_measured=False,
            channel=44,
            band_ghz=5.0,
            radio_type="802.11ac",
            receive_rate_mbps=400.5,
            transmit_rate_mbps=433.3,
        ),
        access_points=access_points if access_points is not None else [
            AccessPoint("3c:84:6a:9b:1d:e0", "HomeNet", 82, -59, 44, 5.0, "802.11ac"),
            AccessPoint("00:aa:bb:cc:dd:ee", None, 40, -80, 6, 2.4, "802.11n"),
        ],
    )


def make_probes(moment=MOMENT, gateway_avg=2.5, internet_avg=50.25) -> ProbeSample:
    return ProbeSample(
        timestamp=moment,
        gateway_ip="192.168.1.1",
        gateway=PingResult("gateway", "192.168.1.1", 4, 4, 0.0, 2.0, gateway_avg, 4.0),
        internet=PingResult("internet", "1.1.1.1", 4, 4, 0.0, 46.0, internet_avg, 53.0),
        dns=DnsResult("www.google.com", True, 17.27, "142.250.1.1"),
    )


class DatabaseTestCase(unittest.TestCase):
    """Shared setup: a throwaway database per test."""

    def setUp(self):
        self._directory = tempfile.TemporaryDirectory()
        self.path = Path(self._directory.name) / "test.db"
        self.database = Database(self.path)
        # addCleanup runs even if the test fails partway, unlike code at the
        # end of the test body.
        self.addCleanup(self._directory.cleanup)
        self.addCleanup(self.database.close)

    def query(self, sql: str, *params):
        return self.database.connection.execute(sql, params).fetchall()


class TestSchema(DatabaseTestCase):
    def test_creates_both_tables(self):
        rows = self.query("SELECT name FROM sqlite_master WHERE type = 'table'")
        names = {row["name"] for row in rows}
        self.assertIn("samples", names)
        self.assertIn("scan_results", names)

    def test_records_its_schema_version(self):
        # Stored in the file header, so a future version can recognise an old
        # database and migrate it instead of misreading it.
        row = self.query("PRAGMA user_version")[0]
        self.assertEqual(row[0], SCHEMA_VERSION)

    def test_indexes_the_timestamp(self):
        rows = self.query("SELECT name FROM sqlite_master WHERE type = 'index'")
        names = {row["name"] for row in rows}
        self.assertIn("idx_samples_sampled_at", names)

    def test_uses_write_ahead_logging(self):
        # Without WAL, the Phase 4 dashboard reading while the logger writes
        # produces "database is locked".
        row = self.query("PRAGMA journal_mode")[0]
        self.assertEqual(row[0].lower(), "wal")

    def test_foreign_keys_are_switched_on(self):
        # Off by default in SQLite, and per connection rather than stored in
        # the file. If this is off, ON DELETE CASCADE silently does nothing.
        row = self.query("PRAGMA foreign_keys")[0]
        self.assertEqual(row[0], 1)

    def test_opening_an_existing_database_is_safe(self):
        self.database.insert_sample(make_wifi(), make_probes())
        self.database.close()

        # Everything is CREATE IF NOT EXISTS, so startup can always run it.
        reopened = Database(self.path)
        self.addCleanup(reopened.close)
        self.assertEqual(reopened.count_samples(), 1)


class TestInsertSample(DatabaseTestCase):
    def test_stores_the_radio_fields(self):
        self.database.insert_sample(make_wifi(), make_probes())
        row = self.query("SELECT * FROM samples")[0]

        self.assertEqual(row["status"], "connected")
        self.assertEqual(row["ssid"], "HomeNet")
        self.assertEqual(row["bssid"], "3c:84:6a:9b:1d:e0")
        self.assertEqual(row["signal_percent"], 82)
        self.assertEqual(row["channel"], 44)
        self.assertEqual(row["band_ghz"], 5.0)
        self.assertEqual(row["radio_type"], "802.11ac")

    def test_stores_the_probe_fields(self):
        self.database.insert_sample(make_wifi(), make_probes())
        row = self.query("SELECT * FROM samples")[0]

        self.assertEqual(row["gateway_ip"], "192.168.1.1")
        self.assertEqual(row["gateway_avg_ms"], 2.5)
        self.assertEqual(row["internet_avg_ms"], 50.25)
        self.assertEqual(row["dns_ms"], 17.27)
        self.assertEqual(row["dns_resolved"], 1)

    def test_gateway_and_internet_are_comparable_in_one_row(self):
        # The reason those columns are denormalised: this is the question the
        # whole tool exists to answer, and it should not need a join.
        self.database.insert_sample(make_wifi(), make_probes())
        row = self.query(
            "SELECT internet_avg_ms - gateway_avg_ms AS beyond_the_router FROM samples"
        )[0]
        self.assertAlmostEqual(row["beyond_the_router"], 47.75)

    def test_booleans_become_integers(self):
        # SQLite has no boolean type.
        self.database.insert_sample(make_wifi(), make_probes())
        row = self.query("SELECT signal_dbm_measured, dns_likely_cached FROM samples")[0]
        self.assertEqual(row["signal_dbm_measured"], 0)
        self.assertEqual(row["dns_likely_cached"], 0)

    def test_stores_one_row_per_visible_radio(self):
        sample_id = self.database.insert_sample(make_wifi(), make_probes())
        rows = self.query("SELECT * FROM scan_results WHERE sample_id = ?", sample_id)

        self.assertEqual(len(rows), 2)
        self.assertEqual({row["channel"] for row in rows}, {44, 6})
        # A hidden network keeps its row; only its name is unknown.
        self.assertIn(None, {row["ssid"] for row in rows})

    def test_returns_the_new_sample_id(self):
        first = self.database.insert_sample(make_wifi(), make_probes())
        second = self.database.insert_sample(make_wifi(), make_probes())
        self.assertEqual(second, first + 1)

    def test_a_sample_with_no_probes(self):
        # collect_sample() and run_probes() are independent, so a caller may
        # legitimately store one without the other.
        self.database.insert_sample(make_wifi(), None)
        row = self.query("SELECT * FROM samples")[0]
        self.assertEqual(row["ssid"], "HomeNet")
        self.assertIsNone(row["gateway_avg_ms"])

    def test_a_disconnected_sample_still_gets_stored(self):
        # The outage is the thing worth recording, so it must not be skipped.
        wifi = WifiSample(timestamp=MOMENT, status=Status.DISCONNECTED)
        self.database.insert_sample(wifi, None)
        row = self.query("SELECT * FROM samples")[0]

        self.assertEqual(row["status"], "disconnected")
        self.assertIsNone(row["ssid"])
        self.assertIsNone(row["signal_percent"])

    def test_lost_pings_store_null_not_zero(self):
        # A zero would later average in as "extremely fast", turning an
        # outage into the best reading of the day.
        probes = ProbeSample(
            timestamp=MOMENT,
            gateway_ip="192.168.1.1",
            internet=PingResult("internet", "1.1.1.1", 4, 0, 100.0),
        )
        self.database.insert_sample(make_wifi(), probes)
        row = self.query("SELECT internet_avg_ms, internet_loss_percent FROM samples")[0]

        self.assertIsNone(row["internet_avg_ms"])
        self.assertEqual(row["internet_loss_percent"], 100.0)

    def test_warnings_are_kept(self):
        wifi = WifiSample(timestamp=MOMENT, status=Status.ERROR, warnings=["netsh timed out"])
        self.database.insert_sample(wifi, None)
        row = self.query("SELECT warnings FROM samples")[0]
        self.assertIn("netsh timed out", row["warnings"])

    def test_no_warnings_stores_null(self):
        self.database.insert_sample(make_wifi(), make_probes())
        row = self.query("SELECT warnings FROM samples")[0]
        self.assertIsNone(row["warnings"])

    def test_an_ssid_that_looks_like_sql_is_stored_literally(self):
        # Network names are text a stranger chose. Using "?" placeholders
        # rather than string formatting is what makes this harmless.
        hostile = "'); DROP TABLE samples;--"
        wifi = make_wifi()
        wifi = WifiSample(
            timestamp=wifi.timestamp,
            status=wifi.status,
            connection=Connection(connected=True, ssid=hostile, bssid="00:11:22:33:44:55"),
            access_points=[],
        )
        self.database.insert_sample(wifi, None)

        row = self.query("SELECT ssid FROM samples")[0]
        self.assertEqual(row["ssid"], hostile)
        self.assertEqual(self.database.count_samples(), 1)  # table still there


class TestTimestamps(DatabaseTestCase):
    def test_stored_as_utc_iso_text(self):
        self.assertEqual(to_iso(MOMENT), "2026-08-28T19:15:12Z")

    def test_local_times_are_converted_to_utc(self):
        # Storing local time would produce two 02:30s on the night the clocks
        # go back, with no way to order them.
        local = datetime(2026, 8, 28, 21, 15, 12, tzinfo=timezone(timedelta(hours=2)))
        self.assertEqual(to_iso(local), "2026-08-28T19:15:12Z")

    def test_text_sorting_is_chronological_sorting(self):
        # The whole reason for this format: SQLite has no date type, so the
        # strings themselves have to sort correctly.
        moments = [MOMENT + timedelta(minutes=offset) for offset in (0, 100, 5, 61)]
        for moment in moments:
            self.database.insert_sample(make_wifi(moment=moment), None)

        rows = self.query("SELECT sampled_at FROM samples ORDER BY sampled_at")
        stamps = [row["sampled_at"] for row in rows]
        self.assertEqual(stamps, sorted(to_iso(m) for m in moments))
        self.assertEqual(stamps[0], to_iso(MOMENT))

    def test_a_time_range_query_selects_the_right_rows(self):
        # This is the shape of every Phase 4 dashboard query.
        for offset in range(0, 120, 10):
            self.database.insert_sample(make_wifi(moment=MOMENT + timedelta(minutes=offset)), None)

        rows = self.query(
            "SELECT sampled_at FROM samples WHERE sampled_at >= ? ORDER BY sampled_at",
            to_iso(MOMENT + timedelta(minutes=60)),
        )
        self.assertEqual(len(rows), 6)


class TestCascadeDelete(DatabaseTestCase):
    def test_deleting_a_sample_removes_its_radios(self):
        # Matters for the retention option: pruning old samples must not
        # leave orphaned scan rows behind, silently growing forever.
        sample_id = self.database.insert_sample(make_wifi(), make_probes())
        self.assertEqual(len(self.query("SELECT * FROM scan_results")), 2)

        with self.database.connection:
            self.database.connection.execute("DELETE FROM samples WHERE id = ?", (sample_id,))

        self.assertEqual(len(self.query("SELECT * FROM scan_results")), 0)


class TestBookkeeping(DatabaseTestCase):
    def test_counts_samples(self):
        self.assertEqual(self.database.count_samples(), 0)
        for _ in range(3):
            self.database.insert_sample(make_wifi(), make_probes())
        self.assertEqual(self.database.count_samples(), 3)

    def test_reports_a_size(self):
        self.database.insert_sample(make_wifi(), make_probes())
        self.assertGreater(self.database.size_bytes(), 0)


if __name__ == "__main__":
    unittest.main()
