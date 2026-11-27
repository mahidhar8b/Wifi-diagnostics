"""Read-only queries against the sample database.

Kept apart from storage.py (which writes) and from the web app (which serves).
Route handlers that contain SQL are hard to test and hard to reuse; with the
queries here, the Flask endpoints become three lines each, and Phase 5 can
call the same functions without going near a web server.

Everything returns plain dicts and lists -- the kinds of thing json.dumps
handles without help.
"""

import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .storage import to_iso

# The three ranges the dashboard offers, and how much detail each keeps.
#
# BUCKETING, and why it is not optional: at one sample every 30 seconds a
# week holds about 20,000 points. Sending them all to the browser would be a
# few megabytes of JSON to draw a line a few hundred pixels wide -- most
# points would land on a pixel that already had one. So longer ranges are
# grouped into time buckets and summarised.
#
# The summary is deliberately asymmetric, because averaging hides exactly
# what a diagnostics tool exists to find:
#
#   latency and signal -> AVERAGE, which is what "normal" looks like
#   packet loss        -> MAXIMUM, the worst moment in the bucket
#
# A 60-second outage inside a 30-minute bucket averages away to 3% loss,
# which reads as "basically fine". As a maximum it stays 100%, which reads
# as "everything stopped", because it did. The UI says which it is showing.
RANGES = {
    "hour": {"window": timedelta(hours=1), "bucket_seconds": None},   # raw
    "day": {"window": timedelta(days=1), "bucket_seconds": 300},      # 5 minutes
    "week": {"window": timedelta(days=7), "bucket_seconds": 1800},    # 30 minutes
}
DEFAULT_RANGE = "hour"


def connect(path: str | Path) -> sqlite3.Connection:
    """Open the database READ-ONLY.

    "mode=ro" in a URI makes SQLite refuse writes at the driver level. The
    dashboard has no business writing samples, and a bug that tried to would
    fail loudly here instead of quietly corrupting the logger's data.

    check_same_thread=False because Flask serves requests on several threads.
    That is safe for reading; it would need real care if we were writing.
    """
    connection = sqlite3.connect(f"file:{Path(path).as_posix()}?mode=ro", uri=True,
                                 check_same_thread=False)
    connection.row_factory = sqlite3.Row
    return connection


def _since(range_key: str) -> tuple[str, dict]:
    """Turn "day" into the timestamp a day ago, plus that range's settings."""
    settings = RANGES.get(range_key) or RANGES[DEFAULT_RANGE]
    cutoff = datetime.now(timezone.utc) - settings["window"]
    return to_iso(cutoff), settings


def latest_status(connection: sqlite3.Connection) -> dict | None:
    """The most recent sample: what the dashboard shows at the top."""
    row = connection.execute(
        """
        SELECT sampled_at, status, ssid, bssid, signal_percent, signal_dbm,
               signal_dbm_measured, channel, band_ghz, radio_type,
               receive_rate_mbps, transmit_rate_mbps,
               gateway_ip, gateway_avg_ms, gateway_loss_percent,
               internet_avg_ms, internet_loss_percent,
               dns_hostname, dns_ms, dns_resolved, dns_likely_cached,
               warnings
        FROM samples
        ORDER BY sampled_at DESC
        LIMIT 1
        """
    ).fetchone()

    if row is None:
        return None

    status = dict(row)

    # How stale is this? If the logger has stopped, the dashboard would
    # otherwise keep showing the last reading as though it were live -- which
    # is the most misleading thing a monitoring page can do.
    sampled_at = datetime.fromisoformat(row["sampled_at"].replace("Z", "+00:00"))
    status["age_seconds"] = round((datetime.now(timezone.utc) - sampled_at).total_seconds())

    return status


def history(connection: sqlite3.Connection, range_key: str = DEFAULT_RANGE) -> dict:
    """Time series for the charts, bucketed according to the range."""
    since, settings = _since(range_key)
    bucket_seconds = settings["bucket_seconds"]

    if bucket_seconds is None:
        # Short range: every sample, exactly as recorded.
        rows = connection.execute(
            """
            SELECT sampled_at AS bucket, 1 AS samples, status,
                   signal_percent,
                   gateway_avg_ms, internet_avg_ms,
                   gateway_loss_percent, internet_loss_percent
            FROM samples
            WHERE sampled_at >= ?
            ORDER BY sampled_at
            """,
            (since,),
        ).fetchall()
    else:
        # Longer range: group into buckets.
        #
        # The bucket expression converts the stored text to a Unix timestamp,
        # divides by the bucket size using INTEGER division (which throws away
        # the remainder, snapping the time backwards to the start of its
        # bucket), multiplies back, and formats it as a timestamp again.
        rows = connection.execute(
            """
            SELECT strftime('%Y-%m-%dT%H:%M:%SZ',
                       (CAST(strftime('%s', sampled_at) AS INTEGER) / ?) * ?,
                       'unixepoch') AS bucket,
                   COUNT(*) AS samples,
                   -- Any sample in the bucket that was not connected makes
                   -- the whole bucket suspect, so keep the worst status.
                   MIN(status) AS status,
                   AVG(signal_percent) AS signal_percent,
                   AVG(gateway_avg_ms) AS gateway_avg_ms,
                   AVG(internet_avg_ms) AS internet_avg_ms,
                   MAX(gateway_loss_percent) AS gateway_loss_percent,
                   MAX(internet_loss_percent) AS internet_loss_percent
            FROM samples
            WHERE sampled_at >= ?
            GROUP BY bucket
            ORDER BY bucket
            """,
            (bucket_seconds, bucket_seconds, since),
        ).fetchall()

    points = [dict(row) for row in rows]
    for point in points:
        # Averages come back with a long tail of decimals that mean nothing.
        for key in ("signal_percent", "gateway_avg_ms", "internet_avg_ms"):
            if point[key] is not None:
                point[key] = round(point[key], 1)

    return {
        "range": range_key if range_key in RANGES else DEFAULT_RANGE,
        "since": since,
        "bucket_seconds": bucket_seconds,
        "point_count": len(points),
        "points": points,
    }


# How far back to look when building the picture of nearby radios.
SCAN_WINDOW = timedelta(minutes=15)


def nearby_networks(connection: sqlite3.Connection,
                    window: timedelta = SCAN_WINDOW) -> dict:
    """The radios around us, merged across the last few scans.

    Using only the single most recent scan looks obvious and is wrong. netsh
    reports whatever the adapter happened to hear during its last sweep, and
    that varies a lot from scan to scan -- observed on this machine going
    from seven radios to one and back within a couple of minutes, with no
    neighbour actually switching anything off. A dashboard built on one scan
    would show the neighbourhood emptying and refilling at random.

    So we merge every scan in a short window and keep each radio once. That
    answers the real question ("what is around me?") instead of the literal
    one ("what did the adapter hear in the last two seconds?").
    """
    since = to_iso(datetime.now(timezone.utc) - window)

    # A SQLite speciality worth knowing: in a GROUP BY query that uses MAX()
    # or MIN(), the other "bare" columns are taken FROM THE ROW THAT MATCHED.
    # So ssid, channel and band here all come from the observation where this
    # radio was strongest, rather than from an arbitrary one. Most SQL
    # databases reject this query outright; SQLite defines it.
    networks = [
        dict(entry)
        for entry in connection.execute(
            """
            SELECT r.bssid,
                   MAX(r.signal_percent) AS signal_percent,
                   r.ssid, r.channel, r.band_ghz, r.radio_type,
                   COUNT(*) AS times_seen
            FROM scan_results r
            JOIN samples s ON s.id = r.sample_id
            WHERE s.sampled_at >= ?
            GROUP BY r.bssid
            ORDER BY signal_percent DESC
            """,
            (since,),
        ).fetchall()
    ]

    # How many radios sit on each channel. This is the "crowded" view: a
    # channel carrying six radios is six networks taking turns to talk.
    channels: dict[tuple, dict] = {}
    for network in networks:
        if network["channel"] is None:
            continue
        key = (network["band_ghz"], network["channel"])
        entry = channels.setdefault(
            key, {"channel": network["channel"], "band_ghz": network["band_ghz"], "radios": 0}
        )
        entry["radios"] += 1

    latest = connection.execute(
        """
        SELECT channel, sampled_at
        FROM samples
        ORDER BY sampled_at DESC
        LIMIT 1
        """
    ).fetchone()

    scans = connection.execute(
        """
        SELECT COUNT(DISTINCT r.sample_id) AS scans
        FROM scan_results r
        JOIN samples s ON s.id = r.sample_id
        WHERE s.sampled_at >= ?
        """,
        (since,),
    ).fetchone()["scans"]

    return {
        "since": since,
        "window_minutes": round(window.total_seconds() / 60),
        "scans_merged": scans,
        "our_channel": latest["channel"] if latest else None,
        "networks": networks,
        # Sorted by band then channel, so the 2.4 GHz group reads left to right.
        "channels": sorted(channels.values(), key=lambda c: (c["band_ghz"] or 0, c["channel"])),
    }


def summary(connection: sqlite3.Connection) -> dict:
    """How much data exists, for the footer and for honesty about coverage."""
    row = connection.execute(
        """
        SELECT COUNT(*) AS samples,
               MIN(sampled_at) AS first_sample,
               MAX(sampled_at) AS last_sample
        FROM samples
        """
    ).fetchone()
    return dict(row)


# How far back the analysis looks by default. Long enough for weekly
# patterns, short enough that the whole thing stays fast.
ANALYSIS_WINDOW = timedelta(days=7)


def analysis_rows(connection: sqlite3.Connection,
                  window: timedelta = ANALYSIS_WINDOW) -> list[dict]:
    """Every sample in the window, with the co-channel radio count attached.

    `co_channel_radios` is the number of OTHER radios seen sharing our exact
    channel at that moment -- the raw material for the congestion question.
    Our own BSSID is excluded, or every sample would count itself.

    A LEFT JOIN rather than a subquery per row: with a week of samples the
    difference is one pass over the data instead of twenty thousand small
    lookups. LEFT (not INNER) so that samples with no scan, or no matching
    radios, still appear -- with a count of zero rather than vanishing.
    """
    since = to_iso(datetime.now(timezone.utc) - window)
    rows = connection.execute(
        """
        SELECT s.id, s.sampled_at, s.status,
               s.ssid, s.bssid, s.signal_percent, s.signal_dbm, s.channel, s.band_ghz,
               s.gateway_ip,
               s.gateway_avg_ms, s.gateway_loss_percent,
               s.internet_avg_ms, s.internet_loss_percent,
               s.dns_ms, s.dns_resolved, s.dns_likely_cached,
               -- Phase 6: the per-server DNS comparison. Added to the schema
               -- and to storage.py's INSERT when the resolver comparison was
               -- built, but missed here until this dashboard was checked
               -- against real data -- the analysis silently saw none of it.
               s.dns_configured_server, s.dns_configured_ms, s.dns_configured_ok,
               s.dns_cloudflare_ms, s.dns_cloudflare_ok,
               s.dns_google_ms, s.dns_google_ok,
               COUNT(r.id) AS co_channel_radios
        FROM samples s
        LEFT JOIN scan_results r
               ON r.sample_id = s.id
              AND r.channel = s.channel
              AND r.bssid <> s.bssid
        WHERE s.sampled_at >= ?
        GROUP BY s.id
        ORDER BY s.sampled_at
        """,
        (since,),
    ).fetchall()
    return [dict(row) for row in rows]
