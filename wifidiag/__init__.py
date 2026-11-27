"""wifidiag -- a WiFi diagnostics tool for Windows.

The pieces:

    models.py     the shapes of the data (dataclasses)
    shell.py      runs an external command, returns decoded text
    netsh.py      the two netsh commands (the radio)
    probes.py     ping and DNS timing (the packets)
    dnsprobe.py   times a NAMED DNS server, so blame can be assigned
    parsing.py    text in, dataclasses out -- no OS calls, so it is testable
    collector.py  glues netsh + parsing into collect_sample()
    storage.py    the SQLite schema and how a sample is written to it
    runner.py     the background loop: sample, store, repeat
    queries.py    read-only queries for the dashboard and the analysis
    significance.py  the statistics: is this pattern real, or noise?
    airwaves.py   channel overlap maths and the channel recommendation
    analysis.py   samples in, plain-English findings out
    advice.py     a diagnosis in, exact steps out
    web/          the Flask dashboard: JSON endpoints plus one HTML page

The presence of this file is what makes the folder a "package", so that
`from wifidiag.collector import collect_sample` works.
"""

from .collector import collect_sample
from .models import (
    AccessPoint,
    Connection,
    DnsResult,
    PingResult,
    ProbeSample,
    Status,
    WifiSample,
)
from .analysis import analyse
from .probes import run_probes

# __all__ names the public surface: what `from wifidiag import *` exports, and
# a hint to readers about which names are meant to be used from outside.
__all__ = [
    "collect_sample",
    "run_probes",
    "analyse",
    "AccessPoint",
    "Connection",
    "DnsResult",
    "PingResult",
    "ProbeSample",
    "Status",
    "WifiSample",
]
