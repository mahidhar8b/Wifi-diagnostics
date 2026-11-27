"""Which WiFi channel should you actually be on?

Phase 4 counted radios sitting on the exact same channel as us. That count is
misleading on 2.4 GHz, and understanding why is the whole point of this file.

2.4 GHz channels are numbered 1 to 13, spaced 5 MHz apart -- but each one is
20 MHz WIDE. So a network on channel 2 physically occupies roughly the space
of channels 1 to 4 as well. Channels only stop overlapping when their numbers
are at least 5 apart:

    ch 1  ####################
    ch 2      ####################        <- overlaps 1 badly
    ch 3          ####################
    ch 6                  ####################   <- first one clear of ch 1
    ch 11                             ####################

That is why 1, 6 and 11 are the famous "good" channels: they are the only
three that fit side by side without treading on each other.

The consequence: counting only exact matches UNDERSTATES congestion. A
network on channel 3 interferes with you on channel 2 almost as much as one
sitting directly on top of you, and the old count ignored it completely.

Worse, partial overlap is more harmful than sharing. Two networks on the SAME
channel can hear each other, so they take turns politely. Two networks on
channels 2 and 4 cannot decode each other -- they just hear noise, transmit
over each other, and both sides have to retry.

5 GHz does not have this problem: its channels are numbered so that the
standard 20 MHz ones (36, 40, 44, 48...) do not overlap at all. There,
counting exact matches is correct.
"""

from dataclasses import dataclass

# The three channels that do not overlap each other. A recommendation should
# always be one of these -- suggesting channel 4 would just create a new
# partial-overlap problem for everyone nearby.
NON_OVERLAPPING_24 = (1, 6, 11)

# Channel numbers this far apart or more do not interfere at all on 2.4 GHz.
CHANNEL_SEPARATION = 5

# Below this signal strength a neighbour is too faint to matter much. Not
# zero -- a weak interferer still costs a little airtime.
FAINT_SIGNAL_PERCENT = 15


def same_physical_router(bssid_a: str | None, bssid_b: str | None) -> bool:
    """Are these two radios the same physical box broadcasting twice?

    A modern router advertises several networks at once -- your main one, a
    guest one, sometimes one for smart-home devices. Each gets its own BSSID,
    so a scan shows three "networks" where there is one device:

        aa:bb:cc:11:22:33    your network
        ac:bb:cc:31:22:33    the guest network, same box
        ac:bb:cc:41:22:33    the IoT network, same box

    These share one radio and coordinate internally, so they do NOT interfere
    with each other the way two separate routers would. Counting them as
    congestion would blame your own guest network for your problems and
    recommend changing channel to escape yourself.

    The giveaway is the address pattern. Virtual BSSIDs on one device keep
    the manufacturer's middle bytes and the last bytes, and vary only a
    nibble in between -- the first octet differs because of the
    "locally administered" bit that marks an address as generated rather
    than burned in, and the LAST byte usually differs between the 2.4 GHz
    and 5 GHz radios of the same box (…22:33 and …22:35 here). So the stable
    signature is: same bytes 2-3, and same byte 5.

    A heuristic, not a guarantee -- two different routers from the same
    vendor could in principle collide. It is right far more often than
    counting every BSSID separately, which is wrong for almost every home
    router sold today.
    """
    if not bssid_a or not bssid_b:
        return False
    a = bssid_a.lower().replace("-", ":").split(":")
    b = bssid_b.lower().replace("-", ":").split(":")
    if len(a) != 6 or len(b) != 6:
        return False
    return a[1:3] == b[1:3] and a[4] == b[4]


@dataclass(frozen=True)
class ChannelAdvice:
    """The verdict on channel choice."""

    current_channel: int | None
    current_score: float
    best_channel: int | None
    best_score: float
    scores: dict            # every candidate channel -> its score
    radios_on_current: int  # how many radios overlap us right now
    worth_moving: bool
    reason: str


def overlap_weight(channel_a: int, channel_b: int) -> float:
    """How much two 2.4 GHz channels interfere, from 0.0 to 1.0.

    Same channel is 1.0. Each step apart removes a fifth of the overlap, so
    5 or more apart is 0.0 -- no interference at all.

    Note this is a linear approximation of what is really a messy
    radio-frequency question involving transmit masks and modulation. It is
    the model everyone uses for channel planning because it is close enough
    to make the right decision, and the decision here is only ever "which of
    1, 6 and 11 is emptiest".
    """
    separation = abs(channel_a - channel_b)
    if separation >= CHANNEL_SEPARATION:
        return 0.0
    return 1.0 - (separation / CHANNEL_SEPARATION)


def signal_weight(signal_percent: int | None) -> float:
    """How much a radio's loudness should count toward interference.

    A neighbour blasting at 90% steals far more airtime than one barely
    audible at 10%, so counting both as "one network" would be wrong. A faint
    radio still counts for a little, because it can still collide with us.
    """
    if signal_percent is None:
        return 0.5     # seen but unmeasured: assume middling
    if signal_percent < FAINT_SIGNAL_PERCENT:
        return 0.15
    return signal_percent / 100.0


def channel_score(candidate: int, radios: list[dict], exclude_bssid: str | None = None) -> float:
    """How congested a given 2.4 GHz channel would be for us.

    Higher is worse. The number has no unit -- it is only meaningful when
    compared with the score of another channel, which is exactly how it is
    used.
    """
    score = 0.0
    for radio in radios:
        if radio.get("band_ghz") != 2.4 or radio.get("channel") is None:
            continue
        if exclude_bssid and same_physical_router(radio.get("bssid"), exclude_bssid):
            # Our own router -- including its guest and IoT networks, which
            # ride on the same radio and do not fight us for airtime.
            continue
        score += overlap_weight(candidate, radio["channel"]) * signal_weight(
            radio.get("signal_percent"))
    return round(score, 2)


def recommend_channel(radios: list[dict], current_channel: int | None,
                      our_bssid: str | None = None) -> ChannelAdvice:
    """Work out whether moving channel would actually help, and to which one.

    Only 1, 6 and 11 are considered. Recommending anything else would put us
    partially on top of two other channels, which is worse for us and worse
    for the neighbours.
    """
    scores = {
        candidate: channel_score(candidate, radios, exclude_bssid=our_bssid)
        for candidate in NON_OVERLAPPING_24
    }

    current_score = (channel_score(current_channel, radios, exclude_bssid=our_bssid)
                     if current_channel is not None else 0.0)

    overlapping = sum(
        1 for radio in radios
        if radio.get("band_ghz") == 2.4
        and radio.get("channel") is not None
        and current_channel is not None
        and not same_physical_router(radio.get("bssid"), our_bssid)
        and overlap_weight(current_channel, radio["channel"]) > 0
    )

    best_channel = min(scores, key=lambda channel: scores[channel])
    best_score = scores[best_channel]

    if current_channel is None:
        return ChannelAdvice(None, 0.0, best_channel, best_score, scores, 0, False,
                             "not connected to a 2.4 GHz network")

    if current_channel in NON_OVERLAPPING_24 and scores[current_channel] <= best_score + 0.5:
        return ChannelAdvice(current_channel, current_score, best_channel, best_score,
                             scores, overlapping, False,
                             "already on one of the three non-overlapping channels, "
                             "and no clearly better one exists")

    # Require a real improvement, not a rounding difference. Changing channel
    # drops every device for half a minute, so it has to be worth it.
    improvement = current_score - best_score
    if improvement < 1.0:
        return ChannelAdvice(current_channel, current_score, best_channel, best_score,
                             scores, overlapping, False,
                             "no other channel is meaningfully quieter")

    return ChannelAdvice(current_channel, current_score, best_channel, best_score,
                         scores, overlapping, True,
                         f"channel {best_channel} is measurably quieter")


@dataclass(frozen=True)
class BandAdvice:
    """Is there a 5 GHz network available, and is it worth using?"""

    available: bool
    ssid: str | None = None
    channel: int | None = None
    signal_percent: int | None = None
    worth_switching: bool = False
    reason: str = ""


# 5 GHz travels less far and goes through walls badly. Below this it will
# probably be worse than a crowded 2.4 GHz, so recommending it would be bad
# advice however quiet the band is.
MIN_5GHZ_SIGNAL = 40


def assess_5ghz(radios: list[dict], our_ssid: str | None,
                current_band: float | None) -> BandAdvice:
    """Would moving to the 5 GHz band help?

    5 GHz is usually far emptier -- most neighbours' devices are on 2.4 GHz,
    and the band has many more non-overlapping channels. But it is also
    shorter range. So the honest answer depends on how strong OUR router's
    5 GHz radio is from where we are sitting, which we can measure directly:
    it shows up in the scan like any other radio.
    """
    if current_band == 5.0:
        return BandAdvice(available=True, worth_switching=False,
                          reason="already on the 5 GHz band")

    ours = [
        radio for radio in radios
        if radio.get("band_ghz") == 5.0 and radio.get("ssid") and radio["ssid"] == our_ssid
    ]
    if not ours:
        return BandAdvice(available=False,
                          reason="your router does not appear to broadcast a 5 GHz network, "
                                 "or it is out of range from here")

    strongest = max(ours, key=lambda radio: radio.get("signal_percent") or 0)
    signal = strongest.get("signal_percent") or 0

    if signal < MIN_5GHZ_SIGNAL:
        return BandAdvice(
            available=True, ssid=strongest.get("ssid"), channel=strongest.get("channel"),
            signal_percent=signal, worth_switching=False,
            reason=f"5 GHz is available but only reaches {signal}% from where you are, "
                   f"which would likely be worse than a busy 2.4 GHz. It would only help "
                   f"if you move closer to the router")

    return BandAdvice(
        available=True, ssid=strongest.get("ssid"), channel=strongest.get("channel"),
        signal_percent=signal, worth_switching=True,
        reason=f"5 GHz reaches {signal}% here and is almost always far less crowded")
