"""Phase 3: keep samples on disk so patterns can show up over time.

One sample tells you almost nothing. "Latency is 40 ms" -- is that normal for
this network? Only weeks of samples can answer that, so they have to be
stored somewhere, and SQLite is the obvious choice: it is a real SQL database
that lives in a single file, it needs no server, and `sqlite3` ships with
Python. Nothing to install and nothing to run.

SCHEMA DESIGN -- two tables, and the reason there are exactly two:

    samples        one row per moment we measured
    scan_results   one row per radio visible AT that moment

Everything that happens EXACTLY ONCE per sample -- the connection, the
gateway ping, the internet ping, the DNS lookup -- lives in one wide row in
`samples`. That is a deliberate denormalisation. A purist would give pings
their own table, since gateway and internet measurements have identical
shape. But the entire point of this tool is comparing them:

    SELECT gateway_avg_ms, internet_avg_ms FROM samples WHERE ...

is one row and no join. In a separate pings table the same question needs a
self-join, on every chart, forever. Two fixed targets do not justify that.
(If targets ever became user-configurable, this trade would flip and a
`pings` table would be right.)

The visible radios CANNOT go in that row, because there is a variable number
of them -- sometimes 4, sometimes 30. A column cannot hold a list, so they
get their own table with a `sample_id` pointing back. That is the classic
one-to-many split, and it is the one place normalisation is not optional.
"""

import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from .models import ProbeSample, WifiSample

# Bumped whenever the tables change, so a future version can tell an old file
# apart from a new one and migrate it. SQLite stores this number in the file
# header itself (PRAGMA user_version), so it needs no table of its own.
SCHEMA_VERSION = 2

SCHEMA = """
CREATE TABLE IF NOT EXISTS samples (
    -- INTEGER PRIMARY KEY is special in SQLite: it becomes an alias for the
    -- built-in rowid and fills itself in. No AUTOINCREMENT keyword needed.
    id                     INTEGER PRIMARY KEY,

    -- SQLite HAS NO DATE TYPE. Dates are stored as ISO 8601 text in UTC,
    -- e.g. "2026-08-28T19:15:12Z". The format is chosen so that sorting the
    -- strings alphabetically sorts them chronologically -- fixed-width
    -- fields, biggest unit first. That is what makes ORDER BY and BETWEEN
    -- work on a plain text column.
    sampled_at             TEXT    NOT NULL,
    status                 TEXT    NOT NULL,

    -- The radio, from netsh.
    ssid                   TEXT,
    bssid                  TEXT,
    signal_percent         INTEGER,
    signal_dbm             INTEGER,
    -- SQLite HAS NO BOOLEAN TYPE either. 0 and 1 in an INTEGER column.
    signal_dbm_measured    INTEGER,
    channel                INTEGER,
    band_ghz               REAL,
    radio_type             TEXT,
    receive_rate_mbps      REAL,
    transmit_rate_mbps     REAL,

    -- The packets, from ping and DNS. NULL means "not measured", which is
    -- different from 0 and must stay different: a lost ping has no latency,
    -- and storing 0 would make an outage look instantaneous.
    gateway_ip             TEXT,
    gateway_loss_percent   REAL,
    gateway_min_ms         REAL,
    gateway_avg_ms         REAL,
    gateway_max_ms         REAL,
    internet_loss_percent  REAL,
    internet_min_ms        REAL,
    internet_avg_ms        REAL,
    internet_max_ms        REAL,
    dns_hostname           TEXT,
    dns_resolved           INTEGER,
    dns_ms                 REAL,
    dns_likely_cached      INTEGER,

    -- Schema v2. The same DNS question asked of several servers at the same
    -- moment, which is what lets the analysis say WHICH resolver is slow
    -- instead of only that DNS was slow.
    dns_configured_server  TEXT,
    dns_configured_ms      REAL,
    dns_configured_ok      INTEGER,
    dns_cloudflare_ms      REAL,
    dns_cloudflare_ok      INTEGER,
    dns_google_ms          REAL,
    dns_google_ok          INTEGER,

    warnings               TEXT
);

-- Every dashboard query filters by time ("the last hour", "the last week").
-- Without an index SQLite would read every row of a table that grows by
-- thousands per day; with one it jumps straight to the range.
CREATE INDEX IF NOT EXISTS idx_samples_sampled_at ON samples (sampled_at);

CREATE TABLE IF NOT EXISTS scan_results (
    id              INTEGER PRIMARY KEY,
    -- REFERENCES ties each radio to the moment it was seen. ON DELETE CASCADE
    -- means deleting an old sample takes its radios with it, so pruning
    -- cannot leave orphaned rows behind.
    sample_id       INTEGER NOT NULL REFERENCES samples (id) ON DELETE CASCADE,
    bssid           TEXT    NOT NULL,
    ssid            TEXT,
    signal_percent  INTEGER,
    channel         INTEGER,
    band_ghz        REAL,
    radio_type      TEXT
);

CREATE INDEX IF NOT EXISTS idx_scan_sample_id ON scan_results (sample_id);
"""


def to_iso(moment: datetime) -> str:
    """Format a timestamp the way the schema expects: UTC, seconds, "Z".

    Everything is converted to UTC first. Storing local time would be a trap:
    when the clocks go back, the same hour happens twice, and an evening of
    logging ends up with two 02:30s and no way to order them.
    """
    return (
        moment.astimezone(timezone.utc)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )


class Database:
    """A connection to the sample database.

    Usable as a context manager, so the file is always closed even if
    something raises:

        with Database("wifi.db") as db:
            db.insert_sample(wifi, probes)
    """

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.connection = sqlite3.connect(self.path)

        # Rows come back as objects you can index BY NAME (row["ssid"]) rather
        # than by position (row[3]). Position-based access breaks silently the
        # first time a column is added in the middle.
        self.connection.row_factory = sqlite3.Row

        # Foreign keys are OFF BY DEFAULT in SQLite, for backwards
        # compatibility with very old versions, and the setting is per
        # connection rather than stored in the file. Without this line the
        # ON DELETE CASCADE above is silently ignored.
        self.connection.execute("PRAGMA foreign_keys = ON")

        # Write-Ahead Logging. Readers and the writer stop blocking each
        # other, which is exactly the Phase 4 situation: the logger writes
        # every 30 seconds while the dashboard reads whenever the page is
        # open. Without WAL that combination produces "database is locked".
        self.connection.execute("PRAGMA journal_mode = WAL")

        self._create_schema()

    def _create_schema(self) -> None:
        """Create the tables if they are not there yet, then migrate if needed.

        executescript runs several statements at once. Every statement says
        IF NOT EXISTS, so this is safe to run at every startup -- which means
        there is no separate "set up the database" step to forget.
        """
        self.connection.executescript(SCHEMA)
        self._migrate()
        self.connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        self.connection.commit()

    def _migrate(self) -> None:
        """Bring an older database up to the current schema, keeping its data.

        CREATE TABLE IF NOT EXISTS does nothing to a table that already
        exists, so a database written by an earlier version keeps its old
        columns and silently misses the new ones. Deleting it and starting
        again would be easy and would throw away weeks of logging -- exactly
        the data this tool exists to collect.

        So: ask SQLite which columns the table actually has, and add whatever
        is missing. ALTER TABLE ADD COLUMN is cheap and keeps every existing
        row, with NULL in the new fields -- which reads correctly as "this
        was not measured back then".
        """
        existing = {
            row["name"]
            for row in self.connection.execute("PRAGMA table_info(samples)")
        }
        added = []
        for column, column_type in (
            ("dns_configured_server", "TEXT"),
            ("dns_configured_ms", "REAL"),
            ("dns_configured_ok", "INTEGER"),
            ("dns_cloudflare_ms", "REAL"),
            ("dns_cloudflare_ok", "INTEGER"),
            ("dns_google_ms", "REAL"),
            ("dns_google_ok", "INTEGER"),
        ):
            if column not in existing:
                self.connection.execute(
                    f"ALTER TABLE samples ADD COLUMN {column} {column_type}")
                added.append(column)

        if added:
            print(f"database upgraded: added {len(added)} columns, "
                  f"{self.count_samples()} existing samples kept")

    # -- writing ----------------------------------------------------------

    def insert_sample(self, wifi: WifiSample, probes: ProbeSample | None = None) -> int:
        """Store one round of measurements. Returns the new sample id.

        The `with self.connection` block is a TRANSACTION: either the sample
        row and all of its radios land together, or none of them do. Without
        it, a crash midway could leave a sample whose scan is half written --
        and half a scan looks exactly like "the airwaves emptied out", which
        would be a lie in the data.
        """
        connection = wifi.connection
        gateway = probes.gateway if probes else None
        internet = probes.internet if probes else None
        dns = probes.dns if probes else None

        warnings = [*wifi.warnings, *(probes.warnings if probes else [])]

        # Pull the three resolver timings out of the dict the probe returned.
        # The configured one is whichever server Windows is set to use --
        # usually the router, which is the whole point of measuring it.
        resolvers = probes.resolvers if probes else {}
        configured_list = probes.configured_dns if probes else []
        configured_server = configured_list[0] if configured_list else None
        configured_timing = resolvers.get(configured_server) if configured_server else None
        cloudflare = resolvers.get("1.1.1.1")
        google = resolvers.get("8.8.8.8")

        with self.connection:
            cursor = self.connection.execute(
                """
                INSERT INTO samples (
                    sampled_at, status,
                    ssid, bssid, signal_percent, signal_dbm, signal_dbm_measured,
                    channel, band_ghz, radio_type,
                    receive_rate_mbps, transmit_rate_mbps,
                    gateway_ip, gateway_loss_percent,
                    gateway_min_ms, gateway_avg_ms, gateway_max_ms,
                    internet_loss_percent,
                    internet_min_ms, internet_avg_ms, internet_max_ms,
                    dns_hostname, dns_resolved, dns_ms, dns_likely_cached,
                    dns_configured_server, dns_configured_ms, dns_configured_ok,
                    dns_cloudflare_ms, dns_cloudflare_ok,
                    dns_google_ms, dns_google_ok,
                    warnings
                ) VALUES (
                    ?, ?,
                    ?, ?, ?, ?, ?,
                    ?, ?, ?,
                    ?, ?,
                    ?, ?,
                    ?, ?, ?,
                    ?,
                    ?, ?, ?,
                    ?, ?, ?, ?,
                    ?, ?, ?,
                    ?, ?,
                    ?, ?,
                    ?
                )
                """,
                # Every value is a "?" placeholder rather than being pasted
                # into the string. That is not a style preference: building
                # SQL with f-strings is how SQL injection happens, and an SSID
                # is text a stranger chose -- naming a network
                # "'); DROP TABLE samples;--" is a thing people do for fun.
                (
                    to_iso(wifi.timestamp),
                    str(wifi.status),
                    connection.ssid if connection else None,
                    connection.bssid if connection else None,
                    connection.signal_percent if connection else None,
                    connection.signal_dbm if connection else None,
                    int(connection.signal_dbm_measured) if connection else None,
                    connection.channel if connection else None,
                    connection.band_ghz if connection else None,
                    connection.radio_type if connection else None,
                    connection.receive_rate_mbps if connection else None,
                    connection.transmit_rate_mbps if connection else None,
                    probes.gateway_ip if probes else None,
                    gateway.loss_percent if gateway else None,
                    gateway.min_ms if gateway else None,
                    gateway.avg_ms if gateway else None,
                    gateway.max_ms if gateway else None,
                    internet.loss_percent if internet else None,
                    internet.min_ms if internet else None,
                    internet.avg_ms if internet else None,
                    internet.max_ms if internet else None,
                    dns.hostname if dns else None,
                    int(dns.resolved) if dns else None,
                    dns.duration_ms if dns else None,
                    int(dns.likely_cached) if dns else None,
                    configured_server,
                    configured_timing.duration_ms if configured_timing else None,
                    int(configured_timing.ok) if configured_timing else None,
                    cloudflare.duration_ms if cloudflare else None,
                    int(cloudflare.ok) if cloudflare else None,
                    google.duration_ms if google else None,
                    int(google.ok) if google else None,
                    "\n".join(warnings) or None,
                ),
            )
            sample_id = cursor.lastrowid

            if wifi.access_points:
                # executemany sends the whole list in one go rather than one
                # round trip per radio.
                self.connection.executemany(
                    """
                    INSERT INTO scan_results (
                        sample_id, bssid, ssid, signal_percent,
                        channel, band_ghz, radio_type
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    [
                        (
                            sample_id,
                            ap.bssid,
                            ap.ssid,
                            ap.signal_percent,
                            ap.channel,
                            ap.band_ghz,
                            ap.radio_type,
                        )
                        for ap in wifi.access_points
                    ],
                )

        return sample_id

    # -- reading ----------------------------------------------------------

    def count_samples(self) -> int:
        row = self.connection.execute("SELECT COUNT(*) AS n FROM samples").fetchone()
        return row["n"]

    def size_bytes(self) -> int:
        """How large the database file has grown.

        Reported by the shutdown summary so the growth is visible from day
        one rather than discovered as a full disk in week six.
        """
        total = 0
        # WAL mode adds -wal and -shm files alongside the database; the real
        # footprint is all of them together.
        for suffix in ("", "-wal", "-shm"):
            candidate = Path(str(self.path) + suffix)
            if candidate.exists():
                total += candidate.stat().st_size
        return total

    # -- lifecycle --------------------------------------------------------

    def close(self) -> None:
        self.connection.close()

    def __enter__(self) -> "Database":
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()


# --------------------------------------------------------------------------
# ABOUT GROWTH -- options, not decisions
#
# This database only ever gets bigger. Measured on the machine this was
# written for -- 6 visible radios per scan, one sample every 30 seconds, so
# 2,880 samples a day:
#
#       587 bytes per sample
#      1.6 MB per day
#     11.3 MB per week
#     48.4 MB per month
#     0.58 GB per year
#
# So this is a slow problem, not an urgent one, and the honest summary is
# that a few months of logging costs less disk than a couple of photographs.
# It is still worth knowing the options before the disk fills rather than
# after. None of these are built yet; picking one is a later decision:
#
#   1. RETENTION. DELETE samples older than N days. Simplest thing that
#      works. Note that DELETE alone does not shrink the file -- SQLite keeps
#      the freed pages for reuse -- so it needs an occasional VACUUM to give
#      the space back to the operating system.
#
#   2. DOWNSAMPLING. Keep every sample for a couple of days, then roll older
#      ones up into hourly averages. Weeks of history at a fraction of the
#      size. Costs detail: a 40-second outage disappears into an hourly mean.
#
#   3. SCAN LESS OFTEN. The scan is most of the volume -- one row per radio,
#      every sample, and a busy flat can see thirty of them. The airwaves
#      change far more slowly than latency does, so scanning every tenth
#      sample would cut the size several-fold and lose very little.
#
#   4. DEDUPLICATE THE SCAN. Every scan repeats the same BSSID and SSID
#      strings. A lookup table of radios, referenced by id, would shrink
#      those rows to a handful of numbers.
#
#   5. LEAVE IT. At 48 MB a month, doing nothing is a perfectly respectable
#      engineering decision for a personal tool -- and it is the option that
#      keeps every sample available for the Phase 5 analysis.
# --------------------------------------------------------------------------
