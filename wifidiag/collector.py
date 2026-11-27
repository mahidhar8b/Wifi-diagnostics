"""The public entry point of Phase 1: take one WiFi sample.

    from wifidiag.collector import collect_sample
    sample = collect_sample()

This layer glues netsh.py (get the text) to parsing.py (make sense of it) and
decides the overall status. Its job is to ALWAYS return a WifiSample. Failures
become a status plus a warning string, never an exception, because the
background logger in Phase 3 must keep running through a WiFi outage -- and an
outage is precisely the thing we are trying to record.
"""

from datetime import datetime, timezone

from .models import AccessPoint, Connection, Status, WifiSample
from .netsh import show_interfaces, show_networks
from .shell import CommandError
from .parsing import parse_interfaces, parse_networks


def _now() -> datetime:
    """Timestamp in UTC, timezone-aware.

    Storing UTC avoids a nasty class of bug: with local time, the hour before
    a daylight-saving change repeats itself, so an evening of logging can end
    up with two 02:30s and no way to order them. We convert to local time only
    when displaying.
    """
    return datetime.now(timezone.utc)


def _pick_connection(connections: list[Connection]) -> Connection | None:
    """Choose which interface to report on.

    Most machines have exactly one WiFi adapter, but virtual adapters (VPNs,
    Hyper-V, phone tethering) do show up here. Prefer whichever one is
    actually connected; otherwise report the first, so a disconnected adapter
    is still visible in the sample.
    """
    for connection in connections:
        if connection.connected:
            return connection
    return connections[0] if connections else None


def collect_sample(include_scan: bool = True) -> WifiSample:
    """Take one complete reading of the WiFi state.

    `include_scan` exists because the scan is the slow half (the adapter has
    to sweep the channels, which can take a second or two and briefly disturbs
    traffic). Later phases may want to sample the connection often and scan
    the airwaves rarely.
    """
    timestamp = _now()
    warnings: list[str] = []

    # --- 1. The connection we are on -------------------------------------
    try:
        interfaces_result = show_interfaces()
    except CommandError as exc:
        # We could not run netsh at all: no adapter info, no scan, no point
        # continuing. This is the one case that ends the sample early.
        return WifiSample(
            timestamp=timestamp,
            status=Status.ERROR,
            warnings=[str(exc)],
        )

    if not interfaces_result.ok:
        # A non-zero exit is usually "the WLAN AutoConfig service is not
        # running" -- i.e. WiFi is switched off at the system level. netsh
        # still prints an explanation, so keep it.
        message = (interfaces_result.stderr or interfaces_result.stdout).strip()
        warnings.append(f"netsh wlan show interfaces failed: {message or 'no output'}")

    connections = parse_interfaces(interfaces_result.stdout)
    connection = _pick_connection(connections)

    if connection is None:
        # No wireless interface was described at all: no WiFi hardware, the
        # adapter is disabled in Device Manager, or the WLAN service is off.
        return WifiSample(
            timestamp=timestamp,
            status=Status.NO_ADAPTER,
            warnings=warnings or ["no wireless interface reported by netsh"],
        )

    status = Status.CONNECTED if connection.connected else Status.DISCONNECTED

    # --- 2. What else is on the air --------------------------------------
    access_points: list[AccessPoint] = []
    if include_scan:
        try:
            networks_result = show_networks()
            if networks_result.ok:
                access_points = parse_networks(networks_result.stdout)
            else:
                message = (networks_result.stderr or networks_result.stdout).strip()
                warnings.append(f"scan failed: {message or 'no output'}")
        except CommandError as exc:
            # A failed scan does not invalidate the connection reading, so we
            # note it and return the sample we do have.
            warnings.append(f"scan failed: {exc}")

    return WifiSample(
        timestamp=timestamp,
        status=status,
        connection=connection,
        access_points=access_points,
        warnings=warnings,
    )
