"""Time DNS lookups against SPECIFIC servers, so blame can be assigned.

Phase 2 timed one DNS lookup using socket.getaddrinfo(), which asks whichever
resolver Windows is configured to use. That measures what your applications
experience, which is the right thing to measure -- but when it comes back
slow it cannot say WHY, because only one server was ever asked.

This module asks several at the same moment:

    your configured resolver   usually your router
    1.1.1.1                    Cloudflare
    8.8.8.8                    Google

Now a slow lookup has an answer instead of a shrug:

    yours slow, public fast  -> your resolver is the problem. Change it.
    all three slow           -> the network is the problem, not DNS.
    public unreachable       -> something is blocking outside DNS servers.

That is the difference between "DNS was slow" and "your router's DNS is
stalling, here is what to change" -- so it needs its own module.

Everything here is standard library. A DNS query is a small, well-documented
UDP packet, and building one by hand is about thirty lines.
"""

import concurrent.futures
import random
import socket
import struct
import time

from .models import ResolverTiming

# The public resolvers we compare against. Two of them, so that one having a
# bad moment cannot be mistaken for "the public internet is slow".
CLOUDFLARE = "1.1.1.1"
GOOGLE = "8.8.8.8"

# Short on purpose. We are measuring whether a server is quick, and anything
# past a second and a half is already a failure from a user's point of view.
# It also caps how long a sample can take when a server is dead.
DNS_TIMEOUT = 1.5

# Names to look up, rotated so we are not measuring a cache. Kept separate
# from probes.py's list so the two measurements stay independent.
TEST_HOSTS = (
    "www.wikipedia.org",
    "www.github.com",
    "www.bbc.co.uk",
    "www.python.org",
    "www.mozilla.org",
)


def build_query(hostname: str) -> tuple[int, bytes]:
    """Assemble a DNS question packet by hand.

    The format is fixed and old, and looks like this:

        header    12 bytes: an ID we choose, some flags, and four counts
        question  the name, then the type (1 = "A", an IPv4 address)

    A name is not stored as "www.github.com". Each part is written with its
    length in front and the whole thing ends with a zero:

        3 w w w 6 g i t h u b 3 c o m 0

    The ID is random so we can check that the reply we get back is a reply to
    OUR question and not a stray packet from something else.
    """
    identifier = random.randint(0, 0xFFFF)

    # 0x0100 sets the "recursion desired" flag -- please do the work of
    # finding the answer rather than telling me who to ask next.
    header = struct.pack(">HHHHHH", identifier, 0x0100, 1, 0, 0, 0)

    labels = b"".join(
        bytes([len(part)]) + part.encode("ascii")
        for part in hostname.split(".")
        if part
    )
    question = labels + b"\x00" + struct.pack(">HH", 1, 1)   # type A, class IN

    return identifier, header + question


def query_server(server: str, hostname: str, timeout: float = DNS_TIMEOUT) -> ResolverTiming:
    """Ask one DNS server one question, and time it.

    Uses UDP, which is what DNS normally uses: send a packet, wait for one
    back, no connection to set up. That also means nothing is guaranteed to
    arrive, which is why the timeout matters.

    This deliberately BYPASSES the Windows DNS cache. getaddrinfo() would
    happily answer from memory in a fraction of a millisecond and tell us
    nothing about the server; here we are testing the server itself.
    """
    identifier, packet = build_query(hostname)
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.settimeout(timeout)

    start = time.perf_counter()
    try:
        sock.sendto(packet, (server, 53))
        data, _address = sock.recvfrom(4096)
        elapsed_ms = round((time.perf_counter() - start) * 1000, 2)

        if len(data) < 4:
            return ResolverTiming(server=server, hostname=hostname, ok=False,
                                  duration_ms=elapsed_ms, error="truncated reply")

        reply_id, flags = struct.unpack(">HH", data[:4])
        # The bottom four bits of the flags are the response code. 0 means
        # success; anything else is the server saying it could not answer.
        rcode = flags & 0x0F

        if reply_id != identifier:
            return ResolverTiming(server=server, hostname=hostname, ok=False,
                                  duration_ms=elapsed_ms, error="reply did not match query")
        if rcode != 0:
            return ResolverTiming(server=server, hostname=hostname, ok=False,
                                  duration_ms=elapsed_ms, error=f"server returned code {rcode}")

        return ResolverTiming(server=server, hostname=hostname, ok=True, duration_ms=elapsed_ms)

    except socket.timeout:
        # No answer at all. Distinct from a slow answer, and worth recording:
        # a resolver that never replies is broken, not merely sluggish.
        return ResolverTiming(server=server, hostname=hostname, ok=False,
                              duration_ms=None, error=f"no reply within {timeout}s")
    except OSError as exc:
        return ResolverTiming(server=server, hostname=hostname, ok=False,
                              duration_ms=None, error=str(exc))
    finally:
        sock.close()


def compare_resolvers(servers: list[str], hostname: str | None = None,
                      timeout: float = DNS_TIMEOUT) -> dict[str, ResolverTiming]:
    """Ask several servers the same question at the same moment.

    SAME QUESTION and SAME MOMENT both matter. Different hostnames would
    measure different things, and asking one server after another would let
    the network change in between -- so a "slow" result might just mean it
    was asked during a bad second. Run together, the comparison is fair.

    They run in parallel threads. Waiting on a network reply is almost
    entirely waiting, not computing, so three at once takes about as long as
    one -- which keeps the whole sample fast.
    """
    hostname = hostname or random.choice(TEST_HOSTS)
    results: dict[str, ResolverTiming] = {}

    with concurrent.futures.ThreadPoolExecutor(max_workers=len(servers) or 1) as pool:
        futures = {
            pool.submit(query_server, server, hostname, timeout): server
            for server in servers
        }
        for future in concurrent.futures.as_completed(futures):
            server = futures[future]
            try:
                results[server] = future.result()
            except Exception as exc:  # noqa: BLE001 - a probe must never crash a sample
                results[server] = ResolverTiming(
                    server=server, hostname=hostname, ok=False, error=str(exc))

    return results
