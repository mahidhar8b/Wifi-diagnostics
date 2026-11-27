"""Phase 2: measure what actually happens to packets.

The Phase 1 collector describes the RADIO. That is only half the story -- the
signal bar can read full while nothing gets through. These probes measure the
network itself, and they are chosen so that comparing them tells you WHERE a
problem lives:

    ping the gateway    the WiFi hop only: this machine <-> the router
    ping 1.1.1.1        that same hop PLUS everything past the router
    time a DNS lookup   the name-to-address step, which happens before any
                        connection and is invisible to both pings

Each measurement on its own says little. Side by side they separate a weak
radio from a struggling router from a dead ISP from slow DNS.

This module runs things; the text it gets back is handed to parsing.py.
"""

import random
import socket
import statistics
import time
from datetime import datetime, timezone

from .dnsprobe import CLOUDFLARE, GOOGLE, TEST_HOSTS, compare_resolvers
from .models import DnsResult, PingResult, ProbeSample
from .parsing import parse_default_gateway, parse_dns_servers, parse_ping
from .shell import CommandError, run_command

# We ping a raw IP address, never a hostname. Pinging "google.com" would make
# every ping include a DNS lookup, quietly mixing the two things we are
# trying to keep apart. 1.1.1.1 is Cloudflare's public resolver: a stable,
# well-connected address that answers pings.
INTERNET_TARGET = "1.1.1.1"

# Four packets is the Windows default. Enough for loss to be visible (each
# lost packet is 25%), few enough to finish in about a second when healthy.
PING_COUNT = 4

# Per-reply timeout in milliseconds. Anything slower than a second on a home
# network is already a failure for our purposes, and waiting the Windows
# default of 4s would make a bad sample take 16 seconds.
PING_TIMEOUT_MS = 1000

# Names to resolve when timing DNS. We rotate through them because of
# CACHING -- see resolve_hostname() for the full story.
DNS_TEST_HOSTS = (
    "www.google.com",
    "www.cloudflare.com",
    "www.wikipedia.org",
    "www.github.com",
    "www.microsoft.com",
)

# A lookup faster than this almost certainly came from a cache rather than
# from a DNS server over the network. A heuristic, not a fact.
DNS_CACHE_HIT_MS = 2.0


def _now() -> datetime:
    """UTC, timezone-aware -- same reasoning as in collector.py."""
    return datetime.now(timezone.utc)


# --------------------------------------------------------------------------
# Finding the router
# --------------------------------------------------------------------------

def find_default_gateway(timeout: float = 10) -> str | None:
    """Ask Windows which router this machine sends traffic to.

    We cannot hardcode 192.168.1.1: home routers use several different
    address ranges, and the tool should work on any network it is carried to.
    """
    try:
        result = run_command(["route", "print", "-4"], timeout=timeout)
    except CommandError:
        return None
    return parse_default_gateway(result.stdout)


# --------------------------------------------------------------------------
# Ping
# --------------------------------------------------------------------------

def ping(
    target: str,
    label: str,
    count: int = PING_COUNT,
    timeout_ms: int = PING_TIMEOUT_MS,
) -> PingResult:
    """Ping a target and summarise what came back.

    Returns a PingResult in every case, including total failure. "Nothing
    replied" is not an error to be raised -- it is the single most important
    measurement this tool can take, and it must end up in the database like
    any other.
    """
    # -n how many packets, -w how long to wait for each reply (ms).
    args = ["ping", "-n", str(count), "-w", str(timeout_ms), target]

    # Worst case is every packet timing out, plus a margin for the process
    # itself. Without this the subprocess could outlive the sample interval.
    budget = (count * timeout_ms / 1000) + 5

    try:
        result = run_command(args, timeout=budget)
    except CommandError as exc:
        return PingResult(
            label=label,
            target=target,
            sent=count,
            received=0,
            loss_percent=100.0,
            error=str(exc),
        )

    rtts, received = parse_ping(result.stdout, sent=count)

    # Loss is computed from what we asked for versus what arrived. Note that
    # ping exits non-zero on total loss -- which is a FAILED command and a
    # SUCCESSFUL measurement, so we do not treat the exit code as an error.
    loss_percent = (count - received) / count * 100 if count else 100.0

    return PingResult(
        label=label,
        target=target,
        sent=count,
        received=received,
        loss_percent=round(loss_percent, 1),
        # min/avg/max stay None when nothing replied, rather than becoming 0.
        # A zero would average into later analysis as "extremely fast", which
        # is the exact opposite of what happened.
        min_ms=min(rtts) if rtts else None,
        avg_ms=round(statistics.fmean(rtts), 2) if rtts else None,
        max_ms=max(rtts) if rtts else None,
        rtts_ms=rtts,
    )


# --------------------------------------------------------------------------
# DNS
# --------------------------------------------------------------------------

def resolve_hostname(hostname: str | None = None) -> DnsResult:
    """Time how long it takes to turn a name into an IP address.

    THE CACHING PROBLEM, which decides the design here: Windows remembers
    recent lookups. Ask for the same name every 30 seconds and after the
    first time you are timing a lookup in local memory -- a fraction of a
    millisecond -- not a question asked over the network. The graph would be
    a flat line at zero no matter how broken DNS actually was.

    So we rotate through several real hostnames. With a sample every 30
    seconds and five names, each one comes round every couple of minutes,
    which is longer than many DNS records stay cached. That gives a healthy
    mix of cache hits and real lookups instead of only hits.

    We do not try to defeat the cache completely. The cache is part of what
    you experience when you browse, so timing through it is honest -- as long
    as we record WHICH lookups were probably cached, so later analysis can
    tell the two populations apart rather than averaging them into mush.
    """
    hostname = hostname or random.choice(DNS_TEST_HOSTS)

    # perf_counter is a monotonic high-resolution clock. Unlike the wall
    # clock it cannot jump backwards when the system time is corrected or
    # daylight saving changes, which would otherwise produce negative
    # durations. It is the right clock for measuring elapsed time.
    start = time.perf_counter()
    try:
        infos = socket.getaddrinfo(hostname, None, family=socket.AF_INET)
    except socket.gaierror as exc:
        # The lookup failed. How long it took to fail is still interesting:
        # instant means "no server reachable", slow means "server there but
        # not answering".
        return DnsResult(
            hostname=hostname,
            resolved=False,
            duration_ms=round((time.perf_counter() - start) * 1000, 2),
            error=str(exc),
        )
    except OSError as exc:
        return DnsResult(hostname=hostname, resolved=False, error=str(exc))

    duration_ms = round((time.perf_counter() - start) * 1000, 2)

    # getaddrinfo returns a list of tuples; the address is the first element
    # of the last one. [0][4][0] is opaque, hence the unpacking below.
    _family, _type, _proto, _canonname, sockaddr = infos[0]
    address = sockaddr[0]

    return DnsResult(
        hostname=hostname,
        resolved=True,
        duration_ms=duration_ms,
        address=address,
        likely_cached=duration_ms < DNS_CACHE_HIT_MS,
    )


# --------------------------------------------------------------------------
# All of it together
# --------------------------------------------------------------------------

def find_dns_servers(interface_name: str | None = None, timeout: float = 10) -> list[str]:
    """Which DNS servers is Windows configured to use?

    Worth knowing because it makes the diagnosis concrete. If the answer is
    the router's own address, then DNS is being handled by the router, and
    that is a thing the user can change in one settings screen.
    """
    try:
        result = run_command(["netsh", "interface", "ipv4", "show", "dnsservers"],
                             timeout=timeout)
    except CommandError:
        return []
    return parse_dns_servers(result.stdout, interface_name)


def run_probes(
    gateway_ip: str | None = None,
    internet_target: str = INTERNET_TARGET,
    count: int = PING_COUNT,
    timeout_ms: int = PING_TIMEOUT_MS,
    interface_name: str | None = None,
) -> ProbeSample:
    """Take one round of network measurements.

    The three probes run back to back so they describe the same moment. Order
    matters a little: the gateway ping goes first, because if the local link
    is broken everything after it will fail too and we want that recorded in
    the right sequence.

    `gateway_ip` can be passed in to skip the route lookup -- the gateway
    rarely changes, so a long-running logger need not ask every time.
    """
    timestamp = _now()
    warnings: list[str] = []

    if gateway_ip is None:
        gateway_ip = find_default_gateway()
        if gateway_ip is None:
            # No default route usually means no working network connection at
            # all. We still probe the internet and DNS, so the sample records
            # that everything failed rather than recording nothing.
            warnings.append("no default gateway found -- is this machine on a network?")

    gateway_result = (
        ping(gateway_ip, label="gateway", count=count, timeout_ms=timeout_ms)
        if gateway_ip
        else None
    )
    internet_result = ping(internet_target, label="internet", count=count, timeout_ms=timeout_ms)

    # The system resolver, measured the way an application would experience
    # it -- Windows cache included, because that is what a browser gets.
    dns_result = resolve_hostname()

    # Then the same question put directly to several servers, cache bypassed.
    # This is the measurement that assigns blame rather than just noticing.
    configured = find_dns_servers(interface_name)
    servers = [*configured, CLOUDFLARE, GOOGLE]
    # dict.fromkeys keeps the order while removing duplicates -- if the
    # machine is already configured to use 1.1.1.1 we must not test it twice.
    servers = list(dict.fromkeys(servers))

    hostname = random.choice(TEST_HOSTS)
    try:
        resolvers = compare_resolvers(servers, hostname=hostname)
    except OSError as exc:
        resolvers = {}
        warnings.append(f"resolver comparison failed: {exc}")

    return ProbeSample(
        timestamp=timestamp,
        gateway_ip=gateway_ip,
        gateway=gateway_result,
        internet=internet_result,
        dns=dns_result,
        resolvers=resolvers,
        configured_dns=configured,
        warnings=warnings,
    )
