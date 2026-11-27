"""Phase 5: turn logged samples into plain-English statements about the WiFi.

This is the part that makes the project more than a graph viewer. It takes the
rows the logger wrote and answers the questions from the brief:

    when did things go wrong, and for how long?
    do the bad periods cluster at particular times of day?
    does a signal drop go with a latency spike, or are they independent?
    does congestion on our channel go with bad performance?
    for each bad period -- WHICH of the five problems was it?

THE RULE THIS FILE IS BUILT AROUND: it is easy to write code that always
finds a pattern. Point it at pure noise and it will report a bad hour, a
correlation, a trend -- all of them real-looking and all of them false. So
every claim here has to get past a test in significance.py first, and the
output distinguishes four different states that are usually collapsed into
one:

    supported     we looked, and the data backs this up
    tentative     we looked, it passed, but the effect is small
    none          WE LOOKED AND FOUND NOTHING -- a real and useful answer
    insufficient  we could not look yet; here is what would be needed

"No pattern found" and "not enough data to tell" are completely different
statements, and a tool that says "no problems detected" for both is lying
about one of them.

Nothing here touches the database or the network: rows in, findings out.
"""

import statistics
from dataclasses import asdict, dataclass, field
from datetime import datetime
from enum import StrEnum

from . import advice as advice_module
from .airwaves import assess_5ghz, recommend_channel
from .significance import (
    ALPHA,
    binomial_p_value,
    bonferroni,
    correlation_p_value,
    describe_strength,
    spearman,
)

# --------------------------------------------------------------------------
# What counts as "bad"
#
# These are OPERATIONAL DEFINITIONS, not discoveries -- they are choices, and
# they are gathered here so they can be argued with rather than buried in an
# if-statement. Each is a round number chosen for a reason, and the findings
# quote your own typical values alongside so you can see how far from normal
# a bad period really was.
# --------------------------------------------------------------------------

# A router in the same building is a single network hop away. Healthy is
# single-digit milliseconds; 50 ms to your own router means the WiFi link
# itself is struggling, because there is nothing else in the path.
GATEWAY_LATENCY_BAD_MS = 50.0

# Beyond roughly a quarter second, interactive things (video calls, typing
# into a remote terminal, games) start to feel broken.
INTERNET_LATENCY_BAD_MS = 250.0

# A name lookup this slow is a visible pause before a page even starts to
# load, and it happens before any connection is made.
DNS_SLOW_MS = 200.0

# We send four packets, so 25% is one lost packet. Enough to notice, and the
# smallest amount this sampling can actually measure.
LOSS_BAD_PERCENT = 25.0

# Roughly -80 dBm. Below this, throughput falls off a cliff and retries climb.
WEAK_SIGNAL_PERCENT = 40

# Other radios sharing our exact channel. Three or more and airtime is being
# divided several ways.
CROWDED_CHANNEL_RADIOS = 3

# --------------------------------------------------------------------------
# How much evidence is required before speaking
# --------------------------------------------------------------------------

# Consecutive samples are not independent -- if the WiFi is bad now it is
# probably still bad in 30 seconds. Averaging into blocks before testing any
# correlation spreads the observations out so the statistics are less wrong.
BLOCK_SECONDS = 300
MIN_SAMPLES_PER_BLOCK = 3
MIN_BLOCKS_FOR_CORRELATION = 30        # about 2.5 hours of logging

MIN_SPAN_HOURS_FOR_TIME_OF_DAY = 24    # a day-of-week claim needs a day
MIN_SAMPLES_PER_HOUR = 20

# A run of bad samples is one event; a gap longer than this splits it in two.
EVENT_GAP_SECONDS = 180

# When the second-biggest cause explains at least this fraction of what the
# biggest does, both get reported as real rather than only the winner.
NEAR_TIE = 0.6


class Problem(StrEnum):
    """The five explanations from the brief, plus outright disconnection."""

    DISCONNECTED = "disconnected"
    WEAK_SIGNAL = "weak_signal"    # 1. the radio link is too faint
    LOCAL_LINK = "local_link"      # 2. signal fine, the router is struggling
    CONGESTION = "congestion"      # 5. the airwaves are crowded
    DNS = "dns"                    # 3. name lookups are slow
    UPSTREAM = "upstream"          # 4. the problem is past the router


PROBLEM_LABELS = {
    Problem.DISCONNECTED: "not connected to WiFi",
    Problem.WEAK_SIGNAL: "weak radio signal",
    Problem.LOCAL_LINK: "the local WiFi link or the router struggling",
    Problem.CONGESTION: "a crowded channel",
    Problem.DNS: "slow DNS lookups",
    Problem.UPSTREAM: "a problem beyond your router",
}


class Confidence(StrEnum):
    SUPPORTED = "supported"        # tested, passed, and the effect is worth mentioning
    TENTATIVE = "tentative"        # tested and passed, but the effect is small
    NONE = "none"                  # tested and found nothing
    INSUFFICIENT = "insufficient"  # could not test yet


@dataclass
class Finding:
    """One plain-English statement, with the numbers that justify it."""

    topic: str
    headline: str
    detail: str
    confidence: Confidence
    evidence: dict = field(default_factory=dict)


@dataclass
class Event:
    """A continuous run of bad samples."""

    started_at: str
    ended_at: str
    samples: int
    duration_seconds: int
    duration_text: str
    category: str
    label: str
    worst: dict = field(default_factory=dict)


# --------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------

def parse_time(text: str) -> datetime:
    """Read a stored timestamp back into a datetime (they are UTC)."""
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def local_hour(text: str) -> int:
    """The hour of the day, in the viewer's own timezone.

    Time-of-day claims are about human routines -- the neighbours streaming
    in the evening -- so they have to be expressed in local time even though
    everything is stored in UTC.
    """
    return parse_time(text).astimezone().hour


def _median(values: list[float]) -> float | None:
    clean = [v for v in values if v is not None]
    return statistics.median(clean) if clean else None


def _measured(row: dict, key: str) -> bool:
    """Was this actually measured? NULL means "not attempted", not "zero"."""
    return row.get(key) is not None


def describe_duration(seconds: int, samples: int) -> str:
    """Say how long an event lasted, honestly.

    An event's span is measured between its first and last sample, so a
    single bad sample spans zero seconds. Printing "0 minutes" makes it look
    like nothing happened, when what actually happened is that we caught one
    reading and cannot say how long the problem really lasted -- it could
    have been two seconds or twenty-nine.
    """
    if samples <= 1:
        return "a single sample"
    if seconds < 60:
        return f"{seconds} seconds"
    if seconds < 5400:
        return f"{seconds / 60:.0f} minutes"
    return f"{seconds / 3600:.1f} hours"


# --------------------------------------------------------------------------
# Thresholds that adapt to the network being measured
# --------------------------------------------------------------------------

# How many times worse than this network's own normal counts as a problem.
BASELINE_MULTIPLIER = 4.0
DNS_BASELINE_MULTIPLIER = 3.0

# Floors, so a very fast network does not flag every tiny wobble. A router
# that normally answers in 1 ms is not in trouble at 4 ms.
GATEWAY_FLOOR_MS = 15.0
INTERNET_FLOOR_MS = 100.0
DNS_FLOOR_MS = 80.0


@dataclass(frozen=True)
class Thresholds:
    """What counts as "bad" ON THIS PARTICULAR NETWORK.

    Fixed numbers alone are a poor fit. Phase 5 called the gateway bad above
    50 ms for everyone -- but this machine's router normally answers in
    6.5 ms, so a creep to 30 ms is nearly five times worse than normal and
    passed completely unnoticed. Meanwhile a network that genuinely runs at
    45 ms would have been flagged constantly for behaving normally.

    So each threshold is the MORE SENSITIVE of two rules:

        the absolute ceiling   past this, it is bad for anybody
        this network's normal, multiplied

    taking whichever triggers first, then held above a floor so a very fast
    network does not cry wolf. That way a fast network gets held to its own
    high standard, and a slow one still gets caught by the absolute limit.
    """

    gateway_bad_ms: float = GATEWAY_LATENCY_BAD_MS
    internet_bad_ms: float = INTERNET_LATENCY_BAD_MS
    dns_slow_ms: float = DNS_SLOW_MS
    weak_signal_percent: int = WEAK_SIGNAL_PERCENT
    # Kept for display, so findings can say "normally 6.5 ms".
    baseline_gateway_ms: float | None = None
    baseline_internet_ms: float | None = None
    baseline_dns_ms: float | None = None

    @classmethod
    def from_rows(cls, rows: list[dict]) -> "Thresholds":
        """Derive thresholds from what this network normally does."""
        if len(rows) < 20:
            # Too little history to know what normal is. Fall back to the
            # absolute limits rather than inventing a baseline from noise.
            return cls()

        gateway = _median([r.get("gateway_avg_ms") for r in rows])
        internet = _median([r.get("internet_avg_ms") for r in rows])
        # Cached lookups are served from memory and would drag the baseline
        # toward zero, making the threshold absurdly strict.
        dns = _median([r["dns_ms"] for r in rows
                       if r.get("dns_ms") is not None and not r.get("dns_likely_cached")])

        def blend(baseline, multiplier, ceiling, floor):
            if baseline is None or baseline <= 0:
                return ceiling
            return max(floor, min(ceiling, baseline * multiplier))

        return cls(
            gateway_bad_ms=blend(gateway, BASELINE_MULTIPLIER,
                                 GATEWAY_LATENCY_BAD_MS, GATEWAY_FLOOR_MS),
            internet_bad_ms=blend(internet, BASELINE_MULTIPLIER,
                                  INTERNET_LATENCY_BAD_MS, INTERNET_FLOOR_MS),
            dns_slow_ms=blend(dns, DNS_BASELINE_MULTIPLIER, DNS_SLOW_MS, DNS_FLOOR_MS),
            baseline_gateway_ms=gateway,
            baseline_internet_ms=internet,
            baseline_dns_ms=dns,
        )


DEFAULT_THRESHOLDS = Thresholds()


# --------------------------------------------------------------------------
# Classifying one sample
# --------------------------------------------------------------------------

def classify_sample(row: dict, thresholds: Thresholds = DEFAULT_THRESHOLDS) -> Problem | None:
    """Which of the five problems does this sample look like? None means fine.

    The order of these checks IS the diagnostic logic, and it works by
    elimination -- each step rules out everything closer to home before
    blaming something further away:

        not connected            -> nothing else can be measured
        the first hop is bad     -> the problem is here, in this room
              ... and signal weak    -> the radio cannot hear the router
              ... and channel busy   -> the air is shared with too many others
              ... otherwise          -> the link or the router itself
        the first hop is fine    -> whatever is wrong is past the router
              ... internet bad       -> upstream, your ISP or beyond
              ... only DNS slow      -> name lookups, nothing else

    A slow gateway explains a slow internet reading (the internet ping goes
    through the gateway), so the local check must come first. Reversing these
    two would blame the ISP for your own WiFi.
    """
    if row.get("status") != "connected":
        return Problem.DISCONNECTED

    # -- is the first hop, this machine to the router, healthy? --
    gateway_measured = _measured(row, "gateway_loss_percent")
    gateway_bad = gateway_measured and (
        row["gateway_loss_percent"] >= LOSS_BAD_PERCENT
        or (row.get("gateway_avg_ms") or 0) > thresholds.gateway_bad_ms
        # Loss below the threshold but no timing at all means every packet
        # went missing.
        or row.get("gateway_avg_ms") is None
    )

    if gateway_bad:
        signal = row.get("signal_percent")
        if signal is not None and signal < thresholds.weak_signal_percent:
            return Problem.WEAK_SIGNAL
        if (row.get("co_channel_radios") or 0) >= CROWDED_CHANNEL_RADIOS:
            return Problem.CONGESTION
        return Problem.LOCAL_LINK

    # -- the local hop is fine, so look further out --
    internet_measured = _measured(row, "internet_loss_percent")
    internet_bad = internet_measured and (
        row["internet_loss_percent"] >= LOSS_BAD_PERCENT
        or (row.get("internet_avg_ms") or 0) > thresholds.internet_bad_ms
        or row.get("internet_avg_ms") is None
    )
    if internet_bad:
        return Problem.UPSTREAM

    # -- packets are fine both ways; is it only name lookups? --
    if row.get("dns_resolved") == 0:
        return Problem.DNS
    if (row.get("dns_ms") or 0) > thresholds.dns_slow_ms:
        # A cached lookup is served from memory and cannot be slow, so a slow
        # one is a real question that went to a server and struggled.
        return Problem.DNS

    return None


# --------------------------------------------------------------------------
# Grouping bad samples into events
# --------------------------------------------------------------------------

def find_events(rows: list[dict],
                thresholds: Thresholds = DEFAULT_THRESHOLDS) -> list[Event]:
    """Collapse runs of consecutive bad samples into events.

    Reporting each bad sample separately would turn a ten-minute outage into
    twenty "problems". An event ends when a good sample appears, or when
    there is a gap in the log longer than EVENT_GAP_SECONDS -- otherwise a
    laptop that was asleep overnight would look like one enormous fault.
    """
    events: list[Event] = []
    current: list[tuple[dict, Problem]] = []

    def flush() -> None:
        if not current:
            return

        rows_in_event = [r for r, _ in current]
        problems = [p for _, p in current]
        started = parse_time(rows_in_event[0]["sampled_at"])
        ended = parse_time(rows_in_event[-1]["sampled_at"])

        # The event's category is whichever problem dominated it. A single
        # odd sample inside a longer outage does not rename the whole thing.
        category = statistics.mode(problems)

        events.append(Event(
            started_at=rows_in_event[0]["sampled_at"],
            ended_at=rows_in_event[-1]["sampled_at"],
            samples=len(rows_in_event),
            duration_seconds=int((ended - started).total_seconds()),
            duration_text=describe_duration(
                int((ended - started).total_seconds()), len(rows_in_event)),
            category=str(category),
            label=PROBLEM_LABELS[category],
            worst={
                "min_signal_percent": min(
                    (r["signal_percent"] for r in rows_in_event
                     if r.get("signal_percent") is not None), default=None),
                "max_gateway_ms": max(
                    (r["gateway_avg_ms"] for r in rows_in_event
                     if r.get("gateway_avg_ms") is not None), default=None),
                "max_internet_ms": max(
                    (r["internet_avg_ms"] for r in rows_in_event
                     if r.get("internet_avg_ms") is not None), default=None),
                "max_loss_percent": max(
                    (r[key] for r in rows_in_event
                     for key in ("gateway_loss_percent", "internet_loss_percent")
                     if r.get(key) is not None), default=None),
                "max_dns_ms": max(
                    (r["dns_ms"] for r in rows_in_event
                     if r.get("dns_ms") is not None), default=None),
            },
        ))

    previous_time: datetime | None = None
    for row in rows:
        moment = parse_time(row["sampled_at"])
        gap = (moment - previous_time).total_seconds() if previous_time else 0
        previous_time = moment

        problem = classify_sample(row, thresholds)
        if problem is None:
            flush()
            current = []
            continue

        if current and gap > EVENT_GAP_SECONDS:
            flush()
            current = []
        current.append((row, problem))

    flush()
    return events


# --------------------------------------------------------------------------
# Blocking, so the statistics are not fooled by dense sampling
# --------------------------------------------------------------------------

def block_average(rows: list[dict], keys: list[str],
                  seconds: int = BLOCK_SECONDS) -> list[dict]:
    """Average the rows into fixed time blocks.

    Correlating raw samples would treat 2,000 readings taken 30 seconds apart
    as 2,000 independent facts. They are not: consecutive readings largely
    repeat each other, so that inflates the apparent evidence enormously and
    makes weak patterns look certain. Averaging into five-minute blocks trades
    a lot of that away.
    """
    blocks: dict[int, list[dict]] = {}
    for row in rows:
        stamp = int(parse_time(row["sampled_at"]).timestamp())
        blocks.setdefault(stamp // seconds, []).append(row)

    averaged = []
    for bucket in sorted(blocks):
        members = blocks[bucket]
        if len(members) < MIN_SAMPLES_PER_BLOCK:
            continue  # a block with one sample in it is not an average
        entry = {"block": bucket, "samples": len(members)}
        for key in keys:
            values = [r[key] for r in members if r.get(key) is not None]
            entry[key] = statistics.fmean(values) if values else None
        averaged.append(entry)
    return averaged


def _paired(blocks: list[dict], x_key: str, y_key: str) -> tuple[list[float], list[float]]:
    """Pull out the blocks where BOTH values exist."""
    xs, ys = [], []
    for block in blocks:
        if block.get(x_key) is not None and block.get(y_key) is not None:
            xs.append(block[x_key])
            ys.append(block[y_key])
    return xs, ys


def _correlate(blocks: list[dict], x_key: str, y_key: str,
               alpha: float = ALPHA) -> tuple[float | None, float | None, int]:
    """Rank correlation plus its p-value, or (None, None, n) if untestable."""
    xs, ys = _paired(blocks, x_key, y_key)
    r = spearman(xs, ys)
    if r is None:
        return None, None, len(xs)
    return r, correlation_p_value(r, len(xs)), len(xs)


# --------------------------------------------------------------------------
# The analyses
# --------------------------------------------------------------------------

def coverage(rows: list[dict]) -> dict:
    """How much data there is -- the gate every other finding depends on."""
    if not rows:
        return {"samples": 0, "span_hours": 0.0, "first": None, "last": None, "days": 0}

    first = parse_time(rows[0]["sampled_at"])
    last = parse_time(rows[-1]["sampled_at"])
    local_days = {parse_time(r["sampled_at"]).astimezone().date() for r in rows}
    return {
        "samples": len(rows),
        "span_hours": round((last - first).total_seconds() / 3600, 1),
        "first": rows[0]["sampled_at"],
        "last": rows[-1]["sampled_at"],
        "days": len(local_days),
    }


def summarise_events(rows: list[dict], events: list[Event], span_hours: float) -> Finding:
    """How much of the time things were bad, and what kind of bad."""
    if not rows:
        return Finding(
            topic="events",
            headline="No samples logged yet.",
            detail="Start the logger with `python -m wifidiag.runner`.",
            confidence=Confidence.INSUFFICIENT,
        )

    bad_samples = sum(event.samples for event in events)
    share = bad_samples / len(rows) * 100

    if not events:
        return Finding(
            topic="events",
            headline=f"No problems detected in {span_hours:g} hours of logging.",
            detail=(f"All {len(rows)} samples were connected, with the router answering "
                    f"under {GATEWAY_LATENCY_BAD_MS:g} ms, no meaningful packet loss, and "
                    f"DNS under {DNS_SLOW_MS:g} ms."),
            confidence=Confidence.NONE,
            evidence={"samples": len(rows), "events": 0},
        )

    counts: dict[str, int] = {}
    for event in events:
        counts[event.label] = counts.get(event.label, 0) + 1
    ranked = sorted(counts.items(), key=lambda item: -item[1])
    breakdown = ", ".join(f"{count}x {label}" for label, count in ranked)

    longest = max(events, key=lambda e: (e.duration_seconds, e.samples))
    brief = sum(1 for event in events if event.samples == 1)
    brief_note = (f" {brief} of them lasted a single sample, so how long those really "
                  f"went on is unknown." if brief else "")

    return Finding(
        topic="events",
        headline=(f"{len(events)} degraded period{'s' if len(events) != 1 else ''} "
                  f"in {span_hours:g} hours - {share:.1f}% of samples were bad."),
        detail=(f"By cause: {breakdown}. "
                f"The longest lasted {describe_duration(longest.duration_seconds, longest.samples)} "
                f"from {parse_time(longest.started_at).astimezone():%H:%M on %d %b}, "
                f"and looked like {longest.label}.{brief_note}"),
        confidence=Confidence.SUPPORTED,
        evidence={"events": len(events), "bad_samples": bad_samples,
                  "bad_share_percent": round(share, 1), "by_cause": counts},
    )


def time_of_day(rows: list[dict], span_hours: float, days: int) -> Finding:
    """Do bad samples cluster at particular hours?

    Tests each hour separately: given how often samples are bad overall, is
    this hour's rate surprising? Because that asks up to 24 questions of one
    dataset, the threshold is tightened for the number asked -- without that
    correction, random data reliably produces a "bad hour".
    """
    if span_hours < MIN_SPAN_HOURS_FOR_TIME_OF_DAY or days < 2:
        return Finding(
            topic="time_of_day",
            headline="Not enough data yet to look for time-of-day patterns.",
            detail=(f"There are {span_hours:g} hours of logging across {days} "
                    f"calendar day{'s' if days != 1 else ''}. Comparing 19:00 with "
                    f"03:00 needs at least a full day, and several days before a "
                    f"repeating daily pattern can be told apart from one bad evening."),
            confidence=Confidence.INSUFFICIENT,
            evidence={"span_hours": span_hours, "days": days,
                      "needed_hours": MIN_SPAN_HOURS_FOR_TIME_OF_DAY},
        )

    # Classify directly rather than reading it off the events: an event knows
    # its start and end, not which individual samples inside it were bad.
    bad_stamps = {r["sampled_at"] for r in rows if classify_sample(r) is not None}
    overall_rate = len(bad_stamps) / len(rows)

    if overall_rate == 0:
        return Finding(
            topic="time_of_day",
            headline="No bad samples to cluster - nothing went wrong in this window.",
            detail=f"All {len(rows)} samples were healthy, so there is no pattern to find.",
            confidence=Confidence.NONE,
        )

    per_hour: dict[int, dict] = {}
    for row in rows:
        entry = per_hour.setdefault(local_hour(row["sampled_at"]), {"total": 0, "bad": 0})
        entry["total"] += 1
        if row["sampled_at"] in bad_stamps:
            entry["bad"] += 1

    testable = {hour: entry for hour, entry in per_hour.items()
                if entry["total"] >= MIN_SAMPLES_PER_HOUR}
    if not testable:
        return Finding(
            topic="time_of_day",
            headline="Not enough samples in any single hour to test for clustering.",
            detail=f"Each hour needs at least {MIN_SAMPLES_PER_HOUR} samples.",
            confidence=Confidence.INSUFFICIENT,
        )

    threshold = bonferroni(ALPHA, len(testable))
    flagged = []
    for hour, entry in sorted(testable.items()):
        p_value = binomial_p_value(entry["bad"], entry["total"], overall_rate)
        if p_value is None or p_value >= threshold:
            continue
        rate = entry["bad"] / entry["total"]
        if rate > overall_rate:      # only report hours that are WORSE
            flagged.append({"hour": hour, "rate_percent": round(rate * 100, 1),
                            "samples": entry["total"], "p_value": p_value})

    if not flagged:
        return Finding(
            topic="time_of_day",
            headline="Problems do not cluster at any particular time of day.",
            detail=(f"Every hour with enough data was tested against the overall bad-sample "
                    f"rate of {overall_rate * 100:.1f}%, and none stood out once the "
                    f"threshold was tightened for testing {len(testable)} hours at once. "
                    f"That is a real result, not a shortage of data."),
            confidence=Confidence.NONE,
            evidence={"hours_tested": len(testable),
                      "overall_bad_rate_percent": round(overall_rate * 100, 1)},
        )

    worst = max(flagged, key=lambda f: f["rate_percent"])
    hours_text = ", ".join(f"{f['hour']:02d}:00" for f in flagged)
    return Finding(
        topic="time_of_day",
        headline=(f"Problems cluster around {hours_text} "
                  f"(local time)."),
        detail=(f"At {worst['hour']:02d}:00, {worst['rate_percent']}% of samples were bad "
                f"against {overall_rate * 100:.1f}% overall. Tested across {days} days, "
                f"with the threshold tightened for checking {len(testable)} hours."),
        confidence=Confidence.SUPPORTED,
        evidence={"hours": flagged, "overall_bad_rate_percent": round(overall_rate * 100, 1),
                  "hours_tested": len(testable)},
    )


def signal_versus_latency(blocks: list[dict]) -> Finding:
    """Does the signal dropping go with latency rising, or are they unrelated?

    This is the question that decides whether the answer is "move the router"
    or "the router is fine and something else is wrong", so it is worth being
    careful about. Note it can only ever show that the two move TOGETHER --
    correlation is not proof that one causes the other.
    """
    r, p_value, n = _correlate(blocks, "signal_percent", "gateway_avg_ms")

    if n < MIN_BLOCKS_FOR_CORRELATION:
        return Finding(
            topic="signal_latency",
            headline="Not enough data yet to tell whether signal and latency move together.",
            detail=(f"There are {n} five-minute blocks with both measurements; "
                    f"{MIN_BLOCKS_FOR_CORRELATION} is the minimum "
                    f"(about {MIN_BLOCKS_FOR_CORRELATION * BLOCK_SECONDS / 3600:.1f} hours)."),
            confidence=Confidence.INSUFFICIENT,
            evidence={"blocks": n, "needed": MIN_BLOCKS_FOR_CORRELATION},
        )

    if r is None:
        return Finding(
            topic="signal_latency",
            headline="Signal strength never changed, so its effect cannot be measured.",
            detail="A value that does not vary cannot be correlated with anything.",
            confidence=Confidence.INSUFFICIENT,
            evidence={"blocks": n},
        )

    if p_value is None or p_value >= ALPHA:
        return Finding(
            topic="signal_latency",
            headline="Signal strength and latency to the router look independent.",
            detail=(f"Across {n} five-minute blocks the rank correlation is {r:+.2f}, "
                    f"which is within what chance produces. When latency rises here, it "
                    f"is not because the signal dropped - so a better signal would "
                    f"probably not fix it."),
            confidence=Confidence.NONE,
            evidence={"correlation": round(r, 3), "p_value": p_value, "blocks": n},
        )

    direction = ("weaker signal goes with higher latency" if r < 0
                 else "stronger signal goes with higher latency, which is unusual")
    strength = describe_strength(r)
    return Finding(
        topic="signal_latency",
        headline=f"Signal and latency move together: {direction}.",
        detail=(f"A {strength} rank correlation of {r:+.2f} across {n} five-minute blocks. "
                f"Blocks rather than raw samples because readings 30 seconds apart repeat "
                f"each other, and treating them as independent would overstate this. "
                f"Moving together is not proof that one causes the other."),
        confidence=Confidence.SUPPORTED if abs(r) >= 0.3 else Confidence.TENTATIVE,
        evidence={"correlation": round(r, 3), "p_value": p_value, "blocks": n,
                  "strength": strength},
    )


def congestion_versus_latency(blocks: list[dict]) -> Finding:
    """Does a busier channel go with worse performance?"""
    r, p_value, n = _correlate(blocks, "co_channel_radios", "gateway_avg_ms")

    if n < MIN_BLOCKS_FOR_CORRELATION:
        return Finding(
            topic="congestion",
            headline="Not enough data yet to test whether channel congestion hurts.",
            detail=(f"There are {n} five-minute blocks with both a scan and a latency "
                    f"reading; {MIN_BLOCKS_FOR_CORRELATION} is the minimum."),
            confidence=Confidence.INSUFFICIENT,
            evidence={"blocks": n, "needed": MIN_BLOCKS_FOR_CORRELATION},
        )

    if r is None:
        # The common case, and easy to get wrong: your neighbours do not
        # switch their routers off, so the count barely moves. There is
        # nothing to correlate, and reporting a number here would be invented.
        return Finding(
            topic="congestion",
            headline="The number of radios on your channel barely changed, so its effect cannot be measured.",
            detail=("Congestion can only be tested against performance if it varies. "
                    "Your neighbours' routers stayed on the same channels throughout, "
                    "so this needs a different approach - such as comparing performance "
                    "before and after moving your own router to a quieter channel."),
            confidence=Confidence.INSUFFICIENT,
            evidence={"blocks": n},
        )

    if p_value is None or p_value >= ALPHA:
        return Finding(
            topic="congestion",
            headline="Channel congestion shows no measurable link to performance here.",
            detail=(f"Rank correlation {r:+.2f} across {n} five-minute blocks, within what "
                    f"chance produces. Note this measures how many radios are VISIBLE, "
                    f"not how much they are actually transmitting - a busy neighbour and "
                    f"an idle one look identical to a scan."),
            confidence=Confidence.NONE,
            evidence={"correlation": round(r, 3), "p_value": p_value, "blocks": n},
        )

    strength = describe_strength(r)
    direction = "more" if r > 0 else "fewer"
    return Finding(
        topic="congestion",
        headline=f"{direction.capitalize()} radios on your channel goes with higher latency.",
        detail=(f"A {strength} rank correlation of {r:+.2f} across {n} five-minute blocks. "
                f"This counts radios that are VISIBLE, not ones actually transmitting, so "
                f"it is a rough proxy for how busy the air really is."),
        confidence=Confidence.SUPPORTED if abs(r) >= 0.3 else Confidence.TENTATIVE,
        evidence={"correlation": round(r, 3), "p_value": p_value, "blocks": n,
                  "strength": strength},
    )


def baseline(rows: list[dict]) -> Finding:
    """What normal looks like on this network, for context on everything else."""
    if len(rows) < 10:
        return Finding(
            topic="baseline",
            headline="Not enough samples yet to describe what normal looks like.",
            detail="At least 10 samples are needed.",
            confidence=Confidence.INSUFFICIENT,
            evidence={"samples": len(rows)},
        )

    gateway = _median([r.get("gateway_avg_ms") for r in rows])
    internet = _median([r.get("internet_avg_ms") for r in rows])
    signal = _median([r.get("signal_percent") for r in rows])
    dns_values = [r["dns_ms"] for r in rows
                  if r.get("dns_ms") is not None and not r.get("dns_likely_cached")]
    dns = statistics.median(dns_values) if dns_values else None

    parts = []
    if signal is not None:
        parts.append(f"signal {signal:.0f}%")
    if gateway is not None:
        parts.append(f"router {gateway:.1f} ms")
    if internet is not None:
        parts.append(f"internet {internet:.0f} ms")
    if dns is not None:
        parts.append(f"DNS {dns:.0f} ms")

    beyond = (internet - gateway) if (internet is not None and gateway is not None) else None
    detail = (f"Typical values across {len(rows)} samples. "
              + (f"About {beyond:.0f} ms of the internet latency is beyond your router, "
                 f"and {gateway:.1f} ms is your own WiFi hop. " if beyond is not None else "")
              + ("DNS timings exclude cached lookups, which are served from memory and "
                 "measure nothing about your network." if dns is not None else ""))

    return Finding(
        topic="baseline",
        headline="Normal for this network: " + ", ".join(parts) + ".",
        detail=detail,
        confidence=Confidence.SUPPORTED,
        evidence={"median_gateway_ms": gateway, "median_internet_ms": internet,
                  "median_signal_percent": signal, "median_uncached_dns_ms": dns,
                  "samples": len(rows)},
    )




# --------------------------------------------------------------------------
# Phase 6: which DNS server is actually slow?
# --------------------------------------------------------------------------

# Below this many paired measurements the comparison is not worth making.
MIN_RESOLVER_SAMPLES = 15

# The configured resolver has to be this much worse than the best public one
# before we tell someone to change it -- both a ratio and an absolute gap, so
# that "twice as slow" cannot fire on 2 ms versus 4 ms.
RESOLVER_RATIO = 1.8
RESOLVER_GAP_MS = 25.0


def resolver_comparison(rows: list[dict]) -> dict:
    """Compare the configured DNS server against the public ones.

    This is the measurement that turns "DNS was slow" into an accusation with
    a name attached. All three servers were asked the same question at the
    same moment, so the comparison is fair: a slow result cannot be explained
    away by the network having a bad second, because the other two answered
    during that same second.
    """
    def series(key):
        return [r[key] for r in rows if r.get(key) is not None]

    configured = series("dns_configured_ms")
    cloudflare = series("dns_cloudflare_ms")
    google = series("dns_google_ms")

    servers = {r["dns_configured_server"] for r in rows if r.get("dns_configured_server")}
    public_medians = [m for m in (_median(cloudflare), _median(google)) if m is not None]

    return {
        "server": sorted(servers)[0] if servers else None,
        "configured_median_ms": _median(configured),
        "configured_worst_ms": max(configured) if configured else None,
        "cloudflare_median_ms": _median(cloudflare),
        "google_median_ms": _median(google),
        "best_public_median_ms": min(public_medians) if public_medians else None,
        "samples": min(len(configured), len(cloudflare)) if configured and cloudflare else 0,
        # Attempts, not answers. A resolver that never replies produces no
        # timing at all, so counting timings would make a totally blocked
        # server look like "no data yet" rather than like a blocked server.
        "attempts": sum(1 for r in rows if r.get("dns_cloudflare_ok") is not None),
        # A resolver that never answers is broken rather than slow, and the
        # two need different advice.
        "configured_failures": sum(1 for r in rows if r.get("dns_configured_ok") == 0),
        "public_failures": sum(1 for r in rows if r.get("dns_cloudflare_ok") == 0),
    }


def dns_verdict(rows: list[dict], gateway_ip: str | None) -> tuple[Finding, object | None]:
    """Decide whether the DNS server is the problem, and say what to do."""
    comparison = resolver_comparison(rows)
    paired = comparison["samples"]
    attempts = comparison["attempts"]

    # CHECKED FIRST, and the order matters: a network that blocks public DNS
    # produces no Cloudflare timings at all, so there are no paired
    # measurements to gate on. Testing "enough pairs" before this would
    # report "not enough data" forever and never notice the block.
    if attempts >= MIN_RESOLVER_SAMPLES and comparison["public_failures"] > attempts * 0.5:
        return Finding(
            topic="dns_server",
            headline="Your network blocks or intercepts public DNS servers.",
            detail=(f"Cloudflare failed to answer in {comparison['public_failures']} of "
                    f"{attempts} attempts. Changing DNS server would therefore not help, "
                    f"and might stop name lookups working entirely -- something on this "
                    f"network is intercepting DNS traffic."),
            confidence=Confidence.SUPPORTED,
            evidence=comparison,
        ), None

    if paired < MIN_RESOLVER_SAMPLES:
        return Finding(
            topic="dns_server",
            headline="Not enough measurements yet to judge your DNS server.",
            detail=(f"There are {paired} moments where your resolver and a public one "
                    f"were both timed; {MIN_RESOLVER_SAMPLES} is the minimum. If the "
                    f"tool was just updated, the logger needs restarting to start "
                    f"collecting this."),
            confidence=Confidence.INSUFFICIENT,
            evidence=comparison,
        ), None

    configured = comparison["configured_median_ms"]
    public = comparison["best_public_median_ms"]

    if configured is None or public is None:
        return Finding(
            topic="dns_server",
            headline="Could not compare DNS servers.",
            detail="One of the servers never answered, so there is nothing to compare.",
            confidence=Confidence.INSUFFICIENT,
            evidence=comparison,
        ), None

    slower_by = configured - public
    ratio = configured / public if public > 0 else 1.0

    if ratio >= RESOLVER_RATIO and slower_by >= RESOLVER_GAP_MS:
        fix = advice_module.dns_fix(
            configured_server=comparison["server"],
            configured_ms=configured,
            public_ms=public,
            worst_ms=comparison["configured_worst_ms"],
            gateway_ip=gateway_ip,
        )
        return Finding(
            topic="dns_server",
            headline=(f"Your DNS server ({comparison['server']}) is "
                      f"{ratio:.1f}x slower than a public one."),
            detail=(f"Median {configured:.0f} ms against {public:.0f} ms for Cloudflare, "
                    f"measured at the same moments across {paired} samples so the "
                    f"comparison is like for like. Worst single lookup: "
                    f"{comparison['configured_worst_ms']:.0f} ms."),
            confidence=Confidence.SUPPORTED,
            evidence=comparison,
        ), fix

    if configured > DNS_SLOW_MS and public > DNS_SLOW_MS:
        return Finding(
            topic="dns_server",
            headline="All DNS servers are slow, so the servers are not the cause.",
            detail=(f"Yours takes {configured:.0f} ms and Cloudflare {public:.0f} ms. "
                    f"When every server is slow, the delay is in the network carrying "
                    f"the queries rather than in the servers, so switching provider "
                    f"would not help."),
            confidence=Confidence.SUPPORTED,
            evidence=comparison,
        ), None

    return Finding(
        topic="dns_server",
        headline="Your DNS server is keeping up fine.",
        detail=(f"Median {configured:.0f} ms against {public:.0f} ms for the best public "
                f"server, across {paired} paired measurements. Not worth changing."),
        confidence=Confidence.NONE,
        evidence=comparison,
    ), None


def channel_verdict(radios: list[dict], latest: dict | None,
                    gateway_ip: str | None) -> tuple[Finding, object | None]:
    """Decide whether changing WiFi channel or band would help."""
    if not radios or not latest:
        return Finding(
            topic="channel",
            headline="No scan data yet, so channel crowding cannot be assessed.",
            detail="The logger records nearby networks alongside each sample.",
            confidence=Confidence.INSUFFICIENT,
        ), None

    channel = recommend_channel(radios, latest.get("channel"), latest.get("bssid"))
    band = assess_5ghz(radios, latest.get("ssid"), latest.get("band_ghz"))

    if channel.worth_moving:
        fix = advice_module.channel_fix(
            current_channel=channel.current_channel,
            best_channel=channel.best_channel,
            overlapping=channel.radios_on_current,
            gateway_ip=gateway_ip,
        )
        return Finding(
            topic="channel",
            headline=(f"Channel {channel.current_channel} is crowded; channel "
                      f"{channel.best_channel} is clearly quieter."),
            detail=(f"{channel.radios_on_current} neighbouring radios overlap your "
                    f"channel. Crowding scores: "
                    + ", ".join(f"ch{c} {v}" for c, v in channel.scores.items())
                    + f" (lower is better; yours is {channel.current_score})."),
            confidence=Confidence.SUPPORTED,
            evidence={"scores": channel.scores, "current": channel.current_score,
                      "overlapping": channel.radios_on_current},
        ), fix

    if band.worth_switching:
        fix = advice_module.band_fix(band.ssid, band.channel, band.signal_percent)
        return Finding(
            topic="channel",
            headline="Switching to your 5 GHz network would likely help.",
            detail=band.reason,
            confidence=Confidence.SUPPORTED,
            evidence={"band_signal": band.signal_percent, "band_channel": band.channel},
        ), fix

    return Finding(
        topic="channel",
        headline=(f"Your channel is not crowded - {channel.radios_on_current} "
                  f"neighbouring radio(s) overlap it."),
        detail=(f"{channel.reason.capitalize()}. Networks broadcast by your OWN router "
                f"(guest or smart-home ones) are excluded from this count: they share a "
                f"single radio and do not compete with you for airtime. {band.reason}."),
        confidence=Confidence.NONE,
        evidence={"scores": channel.scores, "current": channel.current_score,
                  "overlapping": channel.radios_on_current},
    ), None


# --------------------------------------------------------------------------
# The verdict: one answer, ranked, with steps
# --------------------------------------------------------------------------

def build_fixes(rows: list[dict], events: list[Event], thresholds: Thresholds,
                latest: dict | None, extra_fixes: list) -> list:
    """Rank every applicable fix by how much of the trouble it accounts for.

    Five equally weighted suggestions are barely better than none. What a
    user needs is: here is the biggest one, do this. So causes are ranked by
    the share of bad samples they explain, and the fix for the largest
    becomes the headline.
    """
    if not rows:
        return []

    # Group the rows BY CAUSE, not just count them. Each fix then quotes the
    # numbers from the samples it is actually about.
    #
    # Using the overall median for every fix produced a flat contradiction:
    # the local-link advice said "signal is fine (45%)" while the weak-signal
    # advice, on the same page, called 45% too weak. Both were quoting the
    # median of ALL samples. But local-link samples are by definition ones
    # where the signal was ABOVE the weak threshold, so their own median is
    # the honest figure to quote.
    grouped: dict[str, list[dict]] = {}
    for row in rows:
        problem = classify_sample(row, thresholds)
        if problem is not None:
            grouped.setdefault(str(problem), []).append(row)
    counts = {problem: len(members) for problem, members in grouped.items()}

    gateway_ip = latest.get("gateway_ip") if latest else None

    fixes = []
    for problem, count in sorted(counts.items(), key=lambda item: -item[1]):
        share = count / len(rows) * 100

        members = grouped[problem]
        signal_median = _median([r.get("signal_percent") for r in members])
        dbm_median = _median([r.get("signal_dbm") for r in members])

        if problem == Problem.DNS:
            # The DNS fix comes from the resolver comparison, which is far
            # more specific than anything timings alone could support. If that
            # comparison did not fire, there is no fix worth giving here.
            fix = next((f for f in extra_fixes if f.problem == "dns"), None)
        elif problem == Problem.CONGESTION:
            fix = next((f for f in extra_fixes if f.problem == "congestion"), None)
        elif problem == Problem.WEAK_SIGNAL:
            fix = advice_module.weak_signal_fix(
                int(signal_median) if signal_median else 0,
                int(dbm_median) if dbm_median else None)
        elif problem == Problem.UPSTREAM:
            fix = advice_module.upstream_fix(
                _median([r.get("gateway_avg_ms") for r in members]),
                _median([r.get("internet_avg_ms") for r in members]),
                max((r["internet_loss_percent"] for r in members
                     if r.get("internet_loss_percent") is not None), default=None))
        elif problem == Problem.LOCAL_LINK:
            fix = advice_module.local_link_fix(
                thresholds.baseline_gateway_ms,
                max((r["gateway_avg_ms"] for r in members
                     if r.get("gateway_avg_ms") is not None), default=None),
                int(signal_median) if signal_median else None,
                gateway_ip)
        elif problem == Problem.DISCONNECTED:
            fix = advice_module.disconnection_fix(
                sum(1 for e in events if e.category == "disconnected"))
        else:
            fix = None

        if fix is not None:
            entry = asdict(fix)
            entry["share_percent"] = round(share, 1)
            entry["bad_samples"] = count
            entry["label"] = PROBLEM_LABELS.get(Problem(problem), problem)
            fixes.append(entry)

    # Fixes that apply even though nothing was classified that way -- a
    # crowded channel is worth leaving before it causes visible trouble.
    already = {f["problem"] for f in fixes}
    for fix in extra_fixes:
        if fix.problem not in already:
            entry = asdict(fix)
            entry["share_percent"] = 0.0
            entry["bad_samples"] = 0
            entry["label"] = "worth doing anyway"
            fixes.append(entry)

    return fixes


# --------------------------------------------------------------------------
# Everything together
# --------------------------------------------------------------------------

def analyse(rows: list[dict], radios: list[dict] | None = None,
            latest: dict | None = None) -> dict:
    """Run every analysis over the given samples. Rows must be in time order.

    `radios` is the recent scan (for the channel verdict) and `latest` is the
    most recent sample (for the current channel, SSID and gateway address).
    Both are optional so the analysis stays testable with rows alone.
    """
    rows = sorted(rows, key=lambda r: r["sampled_at"])
    stats = coverage(rows)

    # Thresholds first: everything downstream depends on what counts as bad
    # for THIS network, not for networks in general.
    thresholds = Thresholds.from_rows(rows)
    events = find_events(rows, thresholds)

    if latest is None and rows:
        latest = rows[-1]
    gateway_ip = latest.get("gateway_ip") if latest else None

    blocks = block_average(
        rows,
        keys=["signal_percent", "gateway_avg_ms", "internet_avg_ms", "co_channel_radios"],
    )

    dns_finding, dns_fix = dns_verdict(rows, gateway_ip)
    channel_finding, channel_fix = channel_verdict(radios or [], latest, gateway_ip)
    extra_fixes = [fix for fix in (dns_fix, channel_fix) if fix is not None]

    findings = [
        baseline(rows),
        summarise_events(rows, events, stats["span_hours"]),
        dns_finding,
        channel_finding,
        time_of_day(rows, stats["span_hours"], stats["days"]),
        signal_versus_latency(blocks),
        congestion_versus_latency(blocks),
    ]

    fixes = build_fixes(rows, events, thresholds, latest, extra_fixes)

    # The headline. One sentence naming the single biggest problem, so the
    # page opens with an answer rather than with a list to interpret.
    if fixes and fixes[0]["bad_samples"] > 0:
        top = fixes[0]
        headline = top["summary"]
        subhead = (f"This accounts for {top['share_percent']}% of all samples "
                   f"({top['bad_samples']} of {len(rows)}).")

        # A CLOSE SECOND is not the same as a maybe. If two causes each
        # explain a comparable share, the honest reading is that there are
        # genuinely two problems, and saying only the larger one would send
        # someone to fix half of it and conclude the tool was wrong. This is
        # still a definite statement -- "you have both" -- rather than a
        # hedge between them.
        runners_up = [f for f in fixes[1:] if f["bad_samples"] > 0]
        if runners_up and runners_up[0]["share_percent"] >= top["share_percent"] * NEAR_TIE:
            second = runners_up[0]
            subhead += (f" A second, almost as common cause is {second['label']} "
                        f"({second['share_percent']}%) - you have both, and both are "
                        f"worth fixing. Steps for each are below.")
    elif fixes:
        headline = fixes[0]["summary"]
        subhead = "Nothing is currently failing, but this is worth doing."
    elif rows:
        clear = advice_module.all_clear_fix(stats["span_hours"])
        fixes = [{**asdict(clear), "share_percent": 0.0, "bad_samples": 0,
                  "label": "all clear"}]
        headline = clear.summary
        subhead = clear.evidence
    else:
        headline = "No samples yet."
        subhead = "Start the logger to begin measuring."

    return {
        "coverage": stats,
        "blocks_analysed": len(blocks),
        "verdict": {"headline": headline, "detail": subhead},
        "fixes": fixes,
        "thresholds": {
            "gateway_bad_ms": round(thresholds.gateway_bad_ms, 1),
            "internet_bad_ms": round(thresholds.internet_bad_ms, 1),
            "dns_slow_ms": round(thresholds.dns_slow_ms, 1),
            "baseline_gateway_ms": thresholds.baseline_gateway_ms,
            "baseline_internet_ms": thresholds.baseline_internet_ms,
            "baseline_dns_ms": thresholds.baseline_dns_ms,
        },
        "findings": [asdict(finding) for finding in findings],
        # Newest first: the most recent problem is usually the one being
        # investigated right now.
        "events": [asdict(event) for event in sorted(
            events, key=lambda e: e.started_at, reverse=True)],
    }
