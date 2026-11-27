"""Turn the text that Windows commands print into structured data.

Phase 1 parses netsh (the radio); Phase 2 adds ping and route (the packets).
They live together because they share one problem and one solution.

Nothing in this file runs a command or touches the network. It takes a string
in and gives structured data out, which is exactly what makes it testable
against saved sample files instead of live WiFi.

THE HARD PART: netsh translates its labels into the machine's display
language. On a Russian Windows the channel line reads "Канал : 2", on a
German one "Kanal : 2". Matching on the English word "Channel" would work on
exactly one kind of machine.

So we identify fields two ways, preferring the sturdier one:

  1. By the SHAPE OF THE VALUE. "55%" can only be signal strength; "802.11ac"
     can only be a radio type; "5 GHz" can only be a band. These look the same
     in every language, so this needs no translation table at all.

  2. By a LIST OF LABEL SPELLINGS, when the value alone is ambiguous. A
     channel is just a bare number, indistinguishable from other numbers, so
     there we do have to recognise the word -- in as many languages as we can.

Anything we cannot identify is ignored rather than treated as an error.
"""

import re

from .models import AccessPoint, Connection

# --------------------------------------------------------------------------
# Decoding bytes from netsh
# --------------------------------------------------------------------------


def decode_output(raw: bytes) -> str:
    """Turn netsh's raw bytes into text, guessing the encoding carefully.

    Windows is inconsistent here. On the machine this was written for, netsh
    emits UTF-8 when its output is piped, but the console codepage is 866
    (OEM Cyrillic), and older systems really do emit the OEM codepage.
    Decoding with the wrong one turns "Описание" into "╨Ю╨┐╨╕╤Б╨░╨╜╨╕╨╡".

    We try candidates strictly, in order, and take the first that decodes
    cleanly. UTF-8 goes first because it is self-validating: text that is not
    UTF-8 almost always raises rather than silently producing nonsense.

    "oem" is a Windows-only codec name meaning "whatever the OEM codepage is".
    It does not exist on Linux/macOS, hence the LookupError guard.
    """
    for encoding in ("utf-8", "oem", "mbcs"):
        try:
            return raw.decode(encoding)
        except (UnicodeDecodeError, LookupError):
            continue
    # Last resort: never let an encoding problem crash a measurement.
    return raw.decode("utf-8", errors="replace")


# --------------------------------------------------------------------------
# Small shared helpers
# --------------------------------------------------------------------------

# Matches aa:bb:cc:11:22:33 and also the dash-separated form some tools print.
MAC_RE = re.compile(r"^[0-9a-f]{2}([:-][0-9a-f]{2}){5}$", re.IGNORECASE)

# A dotted IPv4 address. Loose on purpose: we only need to tell an address
# apart from a word like "On-link", not to validate every octet.
IPV4_RE = re.compile(r"^\d{1,3}(\.\d{1,3}){3}$")

# Value shapes. These carry the meaning on their own, in any language.
PERCENT_RE = re.compile(r"^(\d{1,3})\s*%$")
RADIO_TYPE_RE = re.compile(r"^802\.11[a-z]*$", re.IGNORECASE)
# "5 GHz", "2,4 ГГц", "6 GHz" -- note the comma decimal separator.
BAND_RE = re.compile(r"^(\d{1,2}(?:[.,]\d)?)\s*(?:ghz|ггц)$", re.IGNORECASE)

# Label spellings, for the fields whose values are just bare numbers or words.
# Substrings are enough; we match case-insensitively against the stripped key.
CHANNEL_LABELS = re.compile(
    r"^(channel|канал|kanal|kanał|canal|canale|kanaal|kanava|csatorna|信道|通道|채널)",
    re.IGNORECASE,
)
STATE_LABELS = re.compile(
    r"^(state|status|состояние|zustand|estado|état|etat|stato|stan|durum|状態)",
    re.IGNORECASE,
)
NAME_LABELS = re.compile(
    r"^(name|имя|nom|nombre|nome|nazwa|navn|namn|名前)\b",
    re.IGNORECASE,
)
DESCRIPTION_LABELS = re.compile(
    r"^(description|описание|beschreibung|descripci|descrizione|opis)",
    re.IGNORECASE,
)
# Receive vs transmit. Both values are plain numbers, so only the word tells
# them apart. If neither matches (a language we did not list), the caller
# falls back to document order, which is receive-then-transmit on every
# Windows build we have seen.
RECEIVE_LABELS = re.compile(r"(receive|recep|ricez|empfang|прием|приём)", re.IGNORECASE)
TRANSMIT_LABELS = re.compile(r"(transmit|transm|übertrag|ubertrag|trasmiss|передач)", re.IGNORECASE)
RATE_LABELS = re.compile(r"(mbps|mbit|мбит|kbps|кбит)", re.IGNORECASE)


def split_key_value(line: str) -> tuple[str, str] | None:
    """Split "Канал   : 2" into ("Канал", "2"). Returns None if there is no pair.

    We split on the FIRST colon only. That matters: a BSSID value is full of
    colons ("AP BSSID : aa:bb:cc:11:22:33") and splitting on all of them would
    shred it.
    """
    if ":" not in line:
        return None
    key, _, value = line.partition(":")
    return key.strip(), value.strip()


def to_int(value: str) -> int | None:
    """Parse an integer, returning None instead of raising on junk."""
    try:
        return int(value.strip())
    except (TypeError, ValueError, AttributeError):
        return None


def to_float(value: str) -> float | None:
    """Parse a number, tolerating the comma decimal separator ("130,5")."""
    try:
        return float(value.strip().replace(",", "."))
    except (TypeError, ValueError, AttributeError):
        return None


def percent_to_dbm(percent: int | None) -> int | None:
    """Convert netsh's signal PERCENTAGE to an APPROXIMATE dBm value.

    IMPORTANT: netsh does not report dBm. It reports "signal quality", a
    0-100 number that Windows derives from the real RSSI. The widely used
    inverse is:

        dBm = (percent / 2) - 100

    so 100% is about -50 dBm and 0% is about -100 dBm.

    THIS IS AN ESTIMATE, NOT A MEASUREMENT. The mapping is lossy -- each 1%
    step covers 0.5 dBm and drivers round differently -- so treat the result
    as "roughly this strong", never as a precise reading. Where the adapter
    reports a true RSSI we use that instead and flag it as measured.

    Sanity check on the machine this was written for: netsh reported 55% and
    separately reported a true Rssi of -73. The formula gives
    55/2 - 100 = -72.5, and this function returns -72 for it.

    Why -72 and not -73? Python's round() breaks exact .5 ties toward the
    EVEN number ("banker's rounding"), so -72.5 becomes -72. Landing one dBm
    away from the driver's own figure is fine here -- it says the formula has
    the right shape, and it is a useful reminder that this number is an
    estimate with about a 1 dBm resolution floor built into it.
    """
    if percent is None:
        return None
    return round(percent / 2 - 100)


def band_from_channel(channel: int | None) -> float | None:
    """Infer the band from a channel number, for builds that omit the band line.

    Windows 10 often prints no "Band" line at all, so we fall back to the
    channel plan. Note the ambiguity: 6 GHz (WiFi 6E) also numbers its
    channels from 1, so a low number could in principle be either. netsh does
    report the band explicitly on 6E-capable builds, so this fallback only
    runs on older ones where 6 GHz is not a possibility.
    """
    if channel is None:
        return None
    if 1 <= channel <= 14:
        return 2.4
    if 32 <= channel <= 177:
        return 5.0
    return None


# --------------------------------------------------------------------------
# `netsh wlan show interfaces`
# --------------------------------------------------------------------------


def split_interface_blocks(text: str) -> list[list[tuple[str, str]]]:
    """Group the key/value lines into one list per wireless interface.

    Rather than looking for a header in a particular language, we use a
    structural rule: netsh lists each interface's fields in a fixed order, so
    the moment a key REPEATS we must have rolled over into the next
    interface's block.

    The one-line preamble ("There is 1 interface on the system:") parses as a
    pair with an empty value, so we drop blocks that never produced enough
    populated fields to be a real interface.
    """
    blocks: list[list[tuple[str, str]]] = []
    current: list[tuple[str, str]] = []
    seen: set[str] = set()

    for line in text.splitlines():
        pair = split_key_value(line)
        if pair is None:
            continue
        key, value = pair
        lowered = key.lower()
        if lowered in seen:
            blocks.append(current)
            current, seen = [], set()
        seen.add(lowered)
        current.append((key, value))

    if current:
        blocks.append(current)

    return [block for block in blocks if sum(1 for _, v in block if v) >= 3]


def parse_interface_block(pairs: list[tuple[str, str]]) -> Connection:
    """Build a Connection from one interface's key/value pairs."""
    fields: dict = {}
    rates: list[float] = []  # rate values in the order netsh printed them
    receive = transmit = None

    for key, value in pairs:
        if not value:
            continue
        lowered = key.lower()

        # --- shape-based matches (language independent) ---
        if "bssid" in lowered and MAC_RE.match(value):
            fields.setdefault("bssid", value.lower())
            continue
        percent = PERCENT_RE.match(value)
        if percent:
            fields.setdefault("signal_percent", to_int(percent.group(1)))
            continue
        if RADIO_TYPE_RE.match(value):
            fields.setdefault("radio_type", value)
            continue
        band = BAND_RE.match(value)
        if band:
            fields.setdefault("band_ghz", to_float(band.group(1)))
            continue

        # --- exact keys that are acronyms, so never translated ---
        if lowered == "ssid":
            fields.setdefault("ssid", value)
            continue
        if lowered == "rssi":
            fields.setdefault("rssi", to_int(value))
            continue

        # --- label-based matches (need the translation lists) ---
        if CHANNEL_LABELS.match(lowered):
            fields.setdefault("channel", to_int(value))
            continue
        if STATE_LABELS.match(lowered):
            fields.setdefault("state_raw", value)
            continue
        if NAME_LABELS.match(lowered):
            fields.setdefault("interface_name", value)
            continue
        if DESCRIPTION_LABELS.match(lowered):
            fields.setdefault("adapter", value)
            continue
        if RATE_LABELS.search(lowered):
            number = to_float(value)
            if number is None:
                continue
            if RECEIVE_LABELS.search(lowered):
                receive = number
            elif TRANSMIT_LABELS.search(lowered):
                transmit = number
            rates.append(number)

    # Fallback for languages missing from our receive/transmit lists: netsh
    # prints receive first, transmit second.
    if receive is None and transmit is None and len(rates) >= 2:
        receive, transmit = rates[0], rates[1]

    # We count as connected if we have a network name AND a radio to talk to.
    # This is deliberately NOT based on the state text, which is translated
    # ("Подключено", "verbunden", "conectado") and would need yet another
    # word list to interpret.
    connected = bool(fields.get("ssid")) and bool(fields.get("bssid"))

    # Prefer a real RSSI when the driver gives us one; otherwise estimate.
    measured_rssi = fields.get("rssi")
    if isinstance(measured_rssi, int):
        signal_dbm, measured = measured_rssi, True
    else:
        signal_dbm, measured = percent_to_dbm(fields.get("signal_percent")), False

    channel = fields.get("channel")
    return Connection(
        interface_name=fields.get("interface_name"),
        adapter=fields.get("adapter"),
        state_raw=fields.get("state_raw"),
        connected=connected,
        ssid=fields.get("ssid"),
        bssid=fields.get("bssid"),
        signal_percent=fields.get("signal_percent"),
        signal_dbm=signal_dbm,
        signal_dbm_measured=measured,
        channel=channel,
        band_ghz=fields.get("band_ghz") or band_from_channel(channel),
        radio_type=fields.get("radio_type"),
        receive_rate_mbps=receive,
        transmit_rate_mbps=transmit,
    )


def parse_interfaces(text: str) -> list[Connection]:
    """Parse the full output of `netsh wlan show interfaces`."""
    return [parse_interface_block(block) for block in split_interface_blocks(text)]


# --------------------------------------------------------------------------
# `netsh wlan show networks mode=bssid`
# --------------------------------------------------------------------------

# These two headers are the backbone of the scan output, and they are safe to
# match literally: "SSID" and "BSSID" are acronyms that netsh leaves in
# English in every locale, and each is followed by an index number.
#   ru: "SSID 1: TP-Link_1234"      en: "SSID 1 : HomeNet"
SSID_HEADER_RE = re.compile(r"^\s*SSID\s+\d+\s*:\s*(.*)$")
BSSID_HEADER_RE = re.compile(r"^\s*BSSID\s+\d+\s*:\s*(.*)$")


def parse_networks(text: str) -> list[AccessPoint]:
    """Parse `netsh wlan show networks mode=bssid` into one entry per radio.

    The output nests BSSIDs under SSIDs, so we walk the lines top to bottom,
    remembering the SSID we are currently underneath and attaching it to each
    radio we find below it.
    """
    access_points: list[AccessPoint] = []
    current_ssid: str | None = None
    pending: dict | None = None  # the radio we are still filling in

    def flush(radio: dict | None) -> None:
        """Finish the radio we were building and add it to the results."""
        if radio is None:
            return
        channel = radio.get("channel")
        access_points.append(
            AccessPoint(
                bssid=radio["bssid"],
                ssid=radio.get("ssid"),
                signal_percent=radio.get("signal_percent"),
                signal_dbm=percent_to_dbm(radio.get("signal_percent")),
                channel=channel,
                band_ghz=radio.get("band_ghz") or band_from_channel(channel),
                radio_type=radio.get("radio_type"),
            )
        )

    for line in text.splitlines():
        ssid_header = SSID_HEADER_RE.match(line)
        if ssid_header:
            flush(pending)
            pending = None
            name = ssid_header.group(1).strip()
            # An empty name is not a parse failure -- it is a hidden network,
            # which broadcasts beacons without advertising its name.
            current_ssid = name or None
            continue

        bssid_header = BSSID_HEADER_RE.match(line)
        if bssid_header:
            flush(pending)
            mac = bssid_header.group(1).strip()
            # Skip a malformed address rather than storing a broken record.
            pending = {"bssid": mac.lower(), "ssid": current_ssid} if MAC_RE.match(mac) else None
            continue

        if pending is None:
            continue

        pair = split_key_value(line)
        if pair is None:
            continue
        key, value = pair
        if not value:
            continue

        percent = PERCENT_RE.match(value)
        if percent:
            pending.setdefault("signal_percent", to_int(percent.group(1)))
            continue
        if RADIO_TYPE_RE.match(value):
            pending.setdefault("radio_type", value)
            continue
        band = BAND_RE.match(value)
        if band:
            pending.setdefault("band_ghz", to_float(band.group(1)))
            continue
        if CHANNEL_LABELS.match(key.lower()):
            pending.setdefault("channel", to_int(value))

    flush(pending)
    return access_points


# --------------------------------------------------------------------------
# `ping`
# --------------------------------------------------------------------------

# A successful ping reply line, in any language, contains "TTL=". TTL is a
# protocol acronym that Windows leaves in English everywhere, which makes it
# a reliable marker for "this line is a reply that arrived".
#   en: Reply from 1.1.1.1: bytes=32 time=46ms TTL=54
#   ru: Ответ от 1.1.1.1: число байт=32 время=46мс TTL=54
REPLY_LINE_RE = re.compile(r"\bttl\s*=", re.IGNORECASE)

# The round trip time inside such a line: an "=" or "<" (Windows prints
# "time<1ms" for anything under a millisecond), a number, then a unit.
# The unit is the discriminator -- it is what stops us matching "bytes=32"
# or "TTL=54", which have no unit after them.
RTT_RE = re.compile(r"[=<]\s*(\d+(?:[.,]\d+)?)\s*(?:ms|мс|мсек)", re.IGNORECASE)


def parse_ping(text: str, sent: int) -> tuple[list[float], int]:
    """Pull the round trip times out of ping output.

    Returns (round trip times in ms, number of replies received).

    `sent` has to be passed in because we are the ones who chose it with the
    -n flag. That is deliberate: we compute packet loss from what we asked
    for versus what came back, rather than reading ping's own summary line.

    Why ignore the summary? It is the most heavily translated part of the
    output ("Пакетов: отправлено = 4, получено = 4, потеряно = 0"), and it
    repeats the timings in a form that would double-count if we scanned the
    whole document. Counting arrivals ourselves needs no translation table
    and is impossible to double-count.

    A reply that arrives without a usable time still counts as received --
    the packet made it back, which is what loss measures.
    """
    rtts: list[float] = []
    received = 0

    for line in text.splitlines():
        if not REPLY_LINE_RE.search(line):
            # Not a reply. This also correctly skips the failure lines --
            # "Destination host unreachable", "Request timed out",
            # "General failure" -- none of which carry a TTL.
            continue
        received += 1
        match = RTT_RE.search(line)
        if match:
            value = to_float(match.group(1))
            if value is not None:
                rtts.append(value)

    # Never report more replies than we sent. Nothing should produce that,
    # but a parser that can return nonsense will eventually return nonsense.
    received = min(received, sent)
    return rtts, received


# --------------------------------------------------------------------------
# `route print -4`
# --------------------------------------------------------------------------

def parse_default_gateway(text: str) -> str | None:
    """Find the default gateway -- the router this machine sends traffic to.

    We read the IPv4 routing table, whose data rows look like this:

        Network Destination  Netmask     Gateway      Interface  Metric
              0.0.0.0        0.0.0.0     192.168.1.1  192.168.1.9    55

    The default route is the one with destination AND netmask 0.0.0.0,
    meaning "anything not matched by a more specific rule". Its third column
    is the gateway.

    Note what we are NOT doing: reading the localised column headers, or
    looking for the words "Default Gateway" in ipconfig. The rows are pure
    numbers, identical on every Windows in every language, so matching on
    their SHAPE sidesteps translation entirely.

    If several default routes exist (Ethernet plugged in alongside WiFi, or
    a VPN), we take the one with the LOWEST METRIC, because that is the rule
    Windows itself uses to choose -- so it is the gateway our traffic
    actually goes through.
    """
    candidates: list[tuple[int, str]] = []

    for line in text.splitlines():
        columns = line.split()
        if len(columns) < 5:
            continue
        destination, netmask, gateway = columns[0], columns[1], columns[2]
        if destination != "0.0.0.0" or netmask != "0.0.0.0":
            continue
        if not IPV4_RE.match(gateway):
            # "On-link" appears here for directly attached networks, and a
            # default route via On-link is not something we can ping.
            continue
        metric = to_int(columns[4])
        candidates.append((metric if metric is not None else 9999, gateway))

    if not candidates:
        return None
    return min(candidates)[1]


# --------------------------------------------------------------------------
# `netsh interface ipv4 show dnsservers`
# --------------------------------------------------------------------------

# netsh prints each interface's name in QUOTES, in every language:
#   en: Configuration for interface "Wi-Fi"
#   ru: Настройка интерфейса "Беспроводная сеть 2"
# The quotes are the marker, so we never have to know the surrounding words.
INTERFACE_HEADER_RE = re.compile(r'"([^"]+)"')


def parse_dns_servers(text: str, interface_name: str | None = None) -> list[str]:
    """Find the DNS servers Windows is configured to use.

    Knowing this turns vague advice into specific advice. If the configured
    resolver is 192.168.1.1 then DNS is being handled by the router itself,
    and "your router's DNS is the bottleneck" becomes a statement we can
    make rather than a guess.

    Locale-proof by the usual method: the interface name is quoted, and the
    servers are IPv4 addresses. Neither gets translated. The label in between
    ("DNS-серверы с настройкой через DHCP") is ignored entirely.

    Pass `interface_name` to get only that adapter's servers -- a laptop
    lists Ethernet, Bluetooth and several virtual adapters too, and the WiFi
    one is the only relevant answer.
    """
    servers: list[str] = []
    in_wanted_block = interface_name is None

    for line in text.splitlines():
        header = INTERFACE_HEADER_RE.search(line)
        if header:
            # A new interface block starts here.
            in_wanted_block = interface_name is None or header.group(1) == interface_name
            continue

        if not in_wanted_block:
            continue

        for token in line.split():
            candidate = token.strip(",;")
            if IPV4_RE.match(candidate) and candidate not in servers:
                servers.append(candidate)

    return servers
