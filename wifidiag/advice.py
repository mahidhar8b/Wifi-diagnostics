"""Turn a diagnosis into exact steps.

Everything before this file measures and classifies. This one answers the
only question a user actually has: WHAT DO I DO?

Two rules govern what may be written here.

RULE 1 -- No "try this, and if that does not work try that". A list of
maybes is what you already get from searching the internet, and the whole
point of collecting a week of measurements is to be able to skip it. If the
data cannot single out one cause, this file says so plainly and names the one
action most likely to help, rather than listing five.

RULE 2 -- Every instruction must be specific enough to follow without
thinking. Not "change your DNS settings" but the actual menu path, the actual
numbers to type, and the address of the user's own router, which we know
because we measured it.

Where the data genuinely cannot decide -- and there is exactly one such case,
the router that is slow for reasons netsh cannot see -- the honest answer is
to say so and give the single highest-value action. Pretending to certainty
we do not have would be worse than admitting the gap.
"""

from dataclasses import dataclass, field


@dataclass
class Fix:
    """One problem, its evidence, and exactly what to do about it."""

    problem: str
    # One sentence, plain English, no jargon: what is wrong.
    summary: str
    # The measurement that proves it. Numbers, not adjectives.
    evidence: str
    # Numbered actions, precise enough to follow without further research.
    steps: list[str] = field(default_factory=list)
    # "certain"  the measurements single this out
    # "likely"   consistent with the data, other causes not fully excluded
    # "unknown"  we know WHERE it is but not WHY; netsh cannot see further
    certainty: str = "likely"
    # How to confirm the fix worked, so the user is not left guessing.
    verify: str = ""


def dns_fix(configured_server: str | None, configured_ms: float | None,
            public_ms: float | None, worst_ms: float | None,
            gateway_ip: str | None) -> Fix:
    """Your DNS resolver is slower than the public ones. Change it."""
    server_label = configured_server or "your router"
    is_router = bool(configured_server and gateway_ip and configured_server == gateway_ip)

    evidence = (
        f"Asked at the same moment, from this machine: {server_label} answered in "
        f"{configured_ms:.0f} ms on average while Cloudflare answered in "
        f"{public_ms:.0f} ms."
    )
    if worst_ms and worst_ms > 1000:
        evidence += (f" At its worst {server_label} took {worst_ms / 1000:.1f} SECONDS "
                     f"to answer a single lookup.")
    if is_router:
        evidence += (" That server is your own router, which is doing the DNS work "
                     "itself and is not keeping up.")

    return Fix(
        problem="dns",
        summary=f"Name lookups are slow because {server_label} is slow at them. "
                f"Every website you open waits for this before anything loads.",
        evidence=evidence,
        certainty="certain",
        steps=[
            "Open Windows Settings (press Windows key + I).",
            "Go to Network & Internet, then Wi-Fi.",
            "Click on the name of the network you are connected to.",
            'Scroll down to "DNS server assignment" and click Edit.',
            'Change the dropdown from "Automatic (DHCP)" to "Manual".',
            "Turn the IPv4 switch on.",
            'In "Preferred DNS" type:  1.1.1.1',
            'In "Alternate DNS" type:  8.8.8.8',
            "Click Save. There is nothing to restart.",
            (f"Optional, fixes every device in the house rather than just this "
             f"laptop: open http://{gateway_ip} in a browser, log in (the password "
             f"is usually printed on a sticker on the router), find the DHCP or "
             f"Internet settings, and set the same two DNS addresses there."
             if gateway_ip else
             "Optional: set the same two addresses in your router's settings to fix "
             "every device in the house."),
        ],
        verify="Leave the logger running. Within an hour the DNS line on this page "
               "should sit near the Cloudflare figure, and 'slow DNS lookups' should "
               "stop appearing in the degraded periods table.",
    )


def channel_fix(current_channel: int, best_channel: int, overlapping: int,
                gateway_ip: str | None) -> Fix:
    """Your channel is crowded and a measurably quieter one exists."""
    return Fix(
        problem="congestion",
        summary=f"Your WiFi is on channel {current_channel}, which {overlapping} nearby "
                f"networks are also using or overlapping. They all have to take turns "
                f"with you, which slows everyone down.",
        evidence=f"Channel {best_channel} is measurably quieter from where you are "
                 f"sitting, based on how many radios overlap it and how loud each one is.",
        certainty="certain",
        steps=[
            f"Open http://{gateway_ip} in your browser." if gateway_ip
            else "Open your router's admin page in a browser.",
            "Log in. The password is usually printed on a sticker on the router itself.",
            "Find the wireless settings (often called Wireless, WiFi, or 2.4 GHz).",
            f'Change "Channel" from Auto or {current_channel} to {best_channel}.',
            "Save. Your WiFi will disconnect for about 30 seconds and come back.",
            "Only 1, 6 and 11 are worth using on 2.4 GHz. Any other number partly "
            "overlaps two channels at once and makes things worse for everyone.",
        ],
        verify="After the router restarts, the Channel tile on this page should read "
               f"{best_channel}, and the channel crowding chart should show you on a "
               f"quieter bar.",
    )


def band_fix(ssid: str | None, channel: int | None, signal: int | None) -> Fix:
    """A strong 5 GHz network is available and would be far less crowded."""
    return Fix(
        problem="congestion",
        summary="Your router also broadcasts a 5 GHz network, which reaches you well "
                "and is almost certainly far less crowded than 2.4 GHz.",
        evidence=f"The 5 GHz radio for {ssid or 'your network'} is on channel {channel} "
                 f"and reaches {signal}% signal strength from where you are.",
        certainty="certain",
        steps=[
            "Click the WiFi icon in the Windows taskbar.",
            f'Look for a network named "{ssid}" with 5G or 5GHz in the name, or a '
            f'second entry with the same name.' if ssid else
            "Look for a network with 5G or 5GHz in its name.",
            "Connect to it and tick 'Connect automatically'.",
            "If both bands share one name, your router has 'band steering' on and "
            "chooses for you. In that case log into the router and give the 5 GHz "
            "network its own name so you can pick it directly.",
            "5 GHz is faster but travels less far and goes through walls poorly. If "
            "you move to another room and it gets worse, switch back.",
        ],
        verify="The Channel tile should show a channel of 36 or higher and the band "
               "should read 5.0 GHz.",
    )


def weak_signal_fix(median_signal: int, median_dbm: int | None) -> Fix:
    """The radio link itself is too faint."""
    return Fix(
        problem="weak_signal",
        summary="Your laptop is too far from the router, or there is too much in the "
                "way. The radio link is weak, so data has to be sent repeatedly before "
                "it gets through.",
        evidence=f"Signal strength is typically {median_signal}%"
                 + (f" (about {median_dbm} dBm)" if median_dbm else "")
                 + ", and the slowdowns happen when it is at its weakest.",
        certainty="certain",
        steps=[
            "Move the laptop closer to the router, or move the router somewhere more "
            "central and higher up — on a shelf rather than on the floor or behind a TV.",
            "Take it out of a cupboard or off a metal surface if it is on one. Metal "
            "and water block WiFi badly; brick and concrete walls are the worst "
            "obstacles in a home.",
            "Keep it away from the microwave — microwaves transmit on the same 2.4 GHz "
            "frequencies and will interfere while running.",
            "If the router cannot move and the distance cannot change, a mesh extender "
            "placed roughly halfway between you and the router is the real fix.",
        ],
        verify="Watch the Signal tile as you move. Above about 60% is comfortable; "
               "below 40% is where problems start.",
    )


def upstream_fix(gateway_ms: float | None, internet_ms: float | None,
                 worst_loss: float | None) -> Fix:
    """The problem is past your router. Nothing local will fix it."""
    evidence = "Your router answers quickly"
    if gateway_ms is not None:
        evidence += f" ({gateway_ms:.1f} ms)"
    evidence += ", but the connection beyond it is slow or dropping packets"
    if internet_ms is not None:
        evidence += f" ({internet_ms:.0f} ms to the internet)"
    if worst_loss:
        evidence += f", losing up to {worst_loss:.0f}% of packets"
    evidence += ". Your WiFi is working correctly."

    return Fix(
        problem="upstream",
        summary="The problem is not your WiFi — it is the connection between your "
                "router and the wider internet. That is your internet provider's side.",
        evidence=evidence,
        certainty="certain",
        steps=[
            "Nothing you change on this laptop or in your router settings will fix "
            "this. Do not bother changing channels or DNS.",
            "Check the cable going into your router from the wall or the street, and "
            "reseat it at both ends.",
            "Restart the router once — this occasionally re-establishes a bad line.",
            "If it continues, contact your internet provider and tell them: 'my router "
            "responds in a few milliseconds but I have high latency and packet loss to "
            "the wider internet'. Give them the dates and times from the degraded "
            "periods table on this page — that is exactly the evidence they will ask for "
            "and usually cannot get from customers.",
        ],
        verify="If the provider fixes their side, the orange Internet line on the "
               "latency chart will drop while the blue Gateway line stays where it is.",
    )


def local_link_fix(gateway_ms: float | None, worst_gateway_ms: float | None,
                   median_signal: int | None, gateway_ip: str | None) -> Fix:
    """The WiFi hop is bad, and the data cannot say why.

    THE ONE HONEST GAP in this tool. We can prove the problem is between the
    laptop and the router: the signal is fine, the channel is clear, and the
    internet beyond is fine, yet the first hop is slow. What we cannot see is
    WHICH of the remaining causes it is, because netsh does not expose the
    retry counts, error rates or airtime figures that would separate them.

    So rather than list four possibilities and let the user guess, this names
    the single action that resolves this pattern most often, and says plainly
    that it is not certain.
    """
    evidence = "The first hop — this laptop to your router — is slow"
    if worst_gateway_ms:
        evidence += f", reaching {worst_gateway_ms:.0f} ms at its worst"
    if gateway_ms:
        evidence += f" against a normal {gateway_ms:.1f} ms"
    evidence += ". "
    if median_signal is not None:
        # Only claim the signal is FINE when it comfortably is. These samples
        # are all above the weak-signal threshold by definition, but "above
        # the threshold" and "healthy" are not the same thing, and saying the
        # wrong one here contradicts the weak-signal advice on the same page.
        if median_signal >= 55:
            evidence += f"Signal is fine ({median_signal}%) and the channel is clear, "
        else:
            evidence += (f"Signal during these periods was {median_signal}% -- adequate "
                         f"rather than good -- and the channel is clear, ")
    evidence += ("so this is not mainly distance and not interference from neighbours. "
                 "Windows does not report the retry and error counters that would "
                 "narrow it further, so the exact cause cannot be measured from here.")

    return Fix(
        problem="local_link",
        summary="Your router is intermittently slow to answer, even though your signal "
                "is good and nothing nearby is competing for the airwaves. The router "
                "itself is struggling.",
        evidence=evidence,
        certainty="unknown",
        steps=[
            "Restart the router: unplug it, wait 10 seconds, plug it back in. This "
            "resolves the majority of cases like yours, because cheap routers leak "
            "memory and slow down over weeks of uptime.",
            "If it comes back within a few days, the router needs a firmware update or "
            "is simply underpowered for the number of devices on it. Check for firmware "
            + (f"at http://{gateway_ip}." if gateway_ip else "in its admin page."),
            "Count the devices connected to it. Cheap routers degrade noticeably past "
            "roughly 15-20 active devices.",
        ],
        verify="Note the time you restart it. If the blue Gateway line on the latency "
               "chart settles and stays low afterwards, that was the cause — and if it "
               "creeps back up over the following days, the router is the problem and "
               "needs replacing.",
    )


def disconnection_fix(count: int) -> Fix:
    """The adapter keeps dropping the connection entirely."""
    return Fix(
        problem="disconnected",
        summary=f"Your laptop lost its WiFi connection completely {count} "
                f"time{'s' if count != 1 else ''}, not merely slowed down.",
        evidence="During these periods Windows reported no connection at all, so "
                 "nothing could be measured.",
        certainty="likely",
        steps=[
            "Update the WiFi adapter driver, which is the usual cause of repeated "
            "drops: right-click the Start button, choose Device Manager, expand "
            "Network adapters, right-click your WiFi adapter, choose Update driver.",
            "Then stop Windows switching the adapter off to save power: in the same "
            "Device Manager entry, open Properties, go to the Power Management tab, "
            "and untick 'Allow the computer to turn off this device to save power'.",
            "If the drops happen at the same times each day, something on a timer is "
            "involved — check the degraded periods table on this page for a pattern.",
        ],
        verify="The signal chart should stop showing gaps. Each gap on that chart is "
               "one disconnection.",
    )


def all_clear_fix(span_hours: float) -> Fix:
    """Nothing is wrong, which is itself a useful finding."""
    return Fix(
        problem="none",
        summary="Nothing is wrong with your WiFi in the period measured.",
        evidence=f"Across {span_hours:g} hours of continuous sampling, the router "
                 f"answered quickly, no meaningful packets were lost, and name lookups "
                 f"were fast.",
        certainty="certain",
        steps=[
            "No action needed. Leave the logger running — if the problem is "
            "intermittent it will be caught the next time it happens, with the exact "
            "time and cause recorded.",
        ],
    )
