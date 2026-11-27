"""Print one sample, so you can see the collector working.

    python -m wifidiag

The file is named __main__.py because that is the name Python looks for when
you run a package with -m. This is a viewer, not part of the library: later
phases import collect_sample directly.
"""

import sys

from .collector import collect_sample
from .models import Status
from .probes import run_probes


def _fix_console_encoding() -> None:
    """Stop the terminal from crashing on non-ASCII network names.

    A Windows console often uses a legacy codepage (cp1251, cp866...) that has
    no room for characters outside its own language. Printing an SSID with an
    emoji or a different alphabet then raises UnicodeEncodeError -- the print
    fails even though nothing is wrong with the data. Switching stdout to
    UTF-8 with errors="replace" makes unprintable characters degrade to "?"
    instead of taking the program down.
    """
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, OSError):
        pass


def main() -> int:
    _fix_console_encoding()
    sample = collect_sample()

    print(f"time    : {sample.timestamp.astimezone():%Y-%m-%d %H:%M:%S %Z}")
    print(f"status  : {sample.status}")

    connection = sample.connection
    if connection is not None:
        print(f"adapter : {connection.adapter or '?'} ({connection.interface_name or '?'})")
        if sample.status is Status.CONNECTED:
            # "~" marks an estimate: a dBm we converted from the percentage
            # rather than one the adapter actually reported.
            marker = "" if connection.signal_dbm_measured else "~"
            band = f"{connection.band_ghz} GHz" if connection.band_ghz else "?"
            print(f"network : {connection.ssid}  [{connection.bssid}]")
            print(f"signal  : {connection.signal_percent}%  ({marker}{connection.signal_dbm} dBm)")
            print(f"radio   : channel {connection.channel} on {band}, {connection.radio_type}")
            print(f"rates   : rx {connection.receive_rate_mbps} / tx {connection.transmit_rate_mbps} Mbps")
        else:
            print(f"state   : {connection.state_raw or 'not connected'}")

    print(f"\nvisible radios: {len(sample.access_points)}")
    # Strongest first, so the interesting ones are at the top.
    ordered = sorted(sample.access_points, key=lambda ap: ap.signal_percent or 0, reverse=True)
    for ap in ordered:
        name = ap.ssid or "<hidden>"
        print(f"  ch {str(ap.channel or '?'):>3}  {str(ap.signal_percent or '?'):>3}%  {name}  ({ap.bssid})")

    # --- Phase 2: what happens to actual packets -------------------------
    probes = run_probes()
    print("\nnetwork probes")
    for result in (probes.gateway, probes.internet):
        if result is None:
            continue
        latency = f"{result.avg_ms} ms avg" if result.avg_ms is not None else "no reply"
        print(f"  {result.label:9} {result.target:15} {latency:14} loss {result.loss_percent}%")

    dns = probes.dns
    if dns is not None:
        if dns.resolved:
            note = " (cached)" if dns.likely_cached else ""
            print(f"  {'dns':9} {dns.hostname:15} {dns.duration_ms} ms{note}")
        else:
            print(f"  {'dns':9} {dns.hostname:15} FAILED: {dns.error}")

    for warning in [*sample.warnings, *probes.warnings]:
        print(f"\nwarning : {warning}")

    # Exit code 0 means success. Anything else lets a script or scheduled task
    # notice that the sample did not work.
    return 0 if sample.status is not Status.ERROR else 1


if __name__ == "__main__":
    raise SystemExit(main())
