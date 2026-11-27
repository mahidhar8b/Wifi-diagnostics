"""Data shapes for one WiFi sample.

Everything in this file is a *container*: it holds numbers and strings and
does no work. Keeping the shapes separate from the code that fills them in
makes both easier to read and to test.

`@dataclass` is a standard-library decorator that writes the boring parts of
a class for you (__init__, __repr__, __eq__). `frozen=True` makes instances
read-only -- appropriate here, because a measurement should never be edited
after it was taken.
"""

from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum


class Status(StrEnum):
    """What we found when we asked Windows about the WiFi.

    StrEnum members behave like plain strings (Status.CONNECTED == "connected"),
    which keeps them easy to store in SQLite and easy to print, while still
    giving us one canonical spelling instead of scattered magic strings.
    """

    CONNECTED = "connected"        # associated with an access point
    DISCONNECTED = "disconnected"  # adapter exists, but not joined to a network
    NO_ADAPTER = "no_adapter"      # no WiFi hardware, or the WLAN service is off
    ERROR = "error"                # netsh failed or produced something unusable


@dataclass(frozen=True)
class AccessPoint:
    """One radio we can *see* during a scan.

    Note this is a BSSID, not an SSID. A single network name (SSID) is often
    broadcast by several radios -- a 2.4 GHz one and a 5 GHz one, or several
    mesh nodes. Congestion analysis cares about individual radios and the
    channels they sit on, so that is the level we record.
    """

    bssid: str
    ssid: str | None = None            # None means the network hides its name
    signal_percent: int | None = None
    signal_dbm: int | None = None      # APPROXIMATE -- see percent_to_dbm()
    channel: int | None = None
    band_ghz: float | None = None
    radio_type: str | None = None      # e.g. "802.11ac"


@dataclass(frozen=True)
class Connection:
    """The network this machine is currently joined to (if any)."""

    interface_name: str | None = None
    adapter: str | None = None         # driver/hardware name, useful when debugging
    state_raw: str | None = None       # untranslated state text, kept as-is
    connected: bool = False

    ssid: str | None = None
    bssid: str | None = None

    signal_percent: int | None = None
    signal_dbm: int | None = None
    # True  -> the adapter reported a real RSSI in dBm and we used it.
    # False -> we converted from the percentage, so the value is an estimate.
    signal_dbm_measured: bool = False

    channel: int | None = None
    band_ghz: float | None = None
    radio_type: str | None = None

    receive_rate_mbps: float | None = None
    transmit_rate_mbps: float | None = None


@dataclass(frozen=True)
class WifiSample:
    """One complete observation: the connection plus everything visible nearby."""

    timestamp: datetime
    status: Status
    connection: Connection | None = None
    access_points: list[AccessPoint] = field(default_factory=list)
    # Non-fatal problems worth recording rather than raising. A sample with a
    # failed scan is still a useful sample, so we keep the note and move on.
    warnings: list[str] = field(default_factory=list)


# --------------------------------------------------------------------------
# Phase 2: network probes
#
# The WiFi sample above describes the RADIO. These describe what actually
# happens to packets, which is a different question: the radio can look
# perfect while nothing gets through.
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class PingResult:
    """The outcome of pinging one target.

    `label` says what this measurement MEANS rather than what it hit:
    "gateway" is the local WiFi link only, "internet" is that same link plus
    everything beyond the router. Comparing the two is what separates a local
    problem from an upstream one.
    """

    label: str
    target: str
    sent: int
    received: int
    loss_percent: float
    min_ms: float | None = None
    avg_ms: float | None = None
    max_ms: float | None = None
    # Every individual round trip, in the order they came back. Kept because
    # four separate numbers say more than their average: 2, 2, 2, 400 and
    # 101, 101, 101, 101 have the same mean and mean very different things.
    rtts_ms: list[float] = field(default_factory=list)
    error: str | None = None

    @property
    def reachable(self) -> bool:
        """Did anything at all come back?"""
        return self.received > 0


@dataclass(frozen=True)
class DnsResult:
    """How long it took to turn a name into an address.

    Measured separately from ping on purpose. A name lookup happens before
    any connection is made, so slow DNS feels exactly like a slow internet
    connection to a user, while every ping in the world stays fast.
    """

    hostname: str
    resolved: bool
    duration_ms: float | None = None
    address: str | None = None
    # Heuristic, not a fact: a lookup that returns almost instantly was
    # almost certainly served from a cache rather than from a DNS server.
    # See probes.py for why this matters.
    likely_cached: bool = False
    error: str | None = None


@dataclass(frozen=True)
class ProbeSample:
    """One round of network measurements, taken together so they compare."""

    timestamp: datetime
    gateway_ip: str | None = None
    gateway: PingResult | None = None
    internet: PingResult | None = None
    dns: DnsResult | None = None
    # Phase 6: the same DNS question put to several servers at once, which is
    # what turns "DNS was slow" into "YOUR resolver is slow and this one is
    # not". Keyed by server address.
    resolvers: dict = field(default_factory=dict)
    configured_dns: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class ResolverTiming:
    """How one specific DNS server answered one specific question."""

    server: str
    hostname: str
    ok: bool
    duration_ms: float | None = None
    error: str | None = None
