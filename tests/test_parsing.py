"""Tests for the netsh parsers.

Everything here runs against SAVED netsh output in tests/samples/. Nothing
touches the WiFi adapter, so the suite passes on a machine with the WiFi
switched off, on a wired desktop, or in CI.

That is the reason parsing.py contains no subprocess calls: text-in /
data-out functions are the easy things to test, and separating them from the
OS is what makes the easy version possible.

Run with:   python -m unittest discover -s tests -v

`unittest` is in the standard library, so the test suite adds no dependency.
"""

import sys
import unittest
from pathlib import Path

# Make the project root importable so `import wifidiag` works when the tests
# are run from anywhere. Path(__file__) is this file; .parent is tests/;
# .parent.parent is the project root.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from wifidiag.collector import _pick_connection  # noqa: E402
from wifidiag.models import Connection  # noqa: E402
from wifidiag.parsing import (  # noqa: E402
    band_from_channel,
    decode_output,
    parse_interfaces,
    parse_networks,
    percent_to_dbm,
    split_key_value,
    to_float,
)

SAMPLES = Path(__file__).resolve().parent / "samples"


def load(name: str) -> str:
    """Read a saved netsh capture.

    encoding="utf-8" is not optional here. Without it Python uses the
    machine's locale encoding, so these files would load as garbage (or raise)
    on a Russian or Japanese Windows -- the exact machines this tool targets.
    """
    return (SAMPLES / name).read_text(encoding="utf-8")


class TestHelpers(unittest.TestCase):
    """The small pieces the parsers are built from."""

    def test_split_key_value_keeps_colons_inside_the_value(self):
        # The trap: a MAC address is mostly colons. Splitting on all of them
        # would destroy the value, so we split on the first one only.
        self.assertEqual(
            split_key_value("    AP BSSID               : aa:bb:cc:11:22:33"),
            ("AP BSSID", "aa:bb:cc:11:22:33"),
        )

    def test_split_key_value_returns_none_without_a_colon(self):
        self.assertIsNone(split_key_value("There is 1 interface on the system"))

    def test_to_float_accepts_a_comma_decimal_separator(self):
        # Russian, German and French Windows print "2,4" where en-US prints "2.4".
        self.assertEqual(to_float("130,5"), 130.5)
        self.assertEqual(to_float("130.5"), 130.5)
        self.assertIsNone(to_float("not a number"))

    def test_percent_to_dbm_uses_the_documented_approximation(self):
        # dBm = percent/2 - 100. These are ESTIMATES, not measurements.
        self.assertEqual(percent_to_dbm(100), -50)
        self.assertEqual(percent_to_dbm(82), -59)
        self.assertEqual(percent_to_dbm(0), -100)
        self.assertIsNone(percent_to_dbm(None))

    def test_band_from_channel(self):
        self.assertEqual(band_from_channel(6), 2.4)
        self.assertEqual(band_from_channel(44), 5.0)
        self.assertIsNone(band_from_channel(None))
        self.assertIsNone(band_from_channel(999))


class TestDecoding(unittest.TestCase):
    """netsh does not agree with itself about encodings."""

    def test_decodes_utf8(self):
        self.assertEqual(decode_output("Канал".encode("utf-8")), "Канал")

    @unittest.skipUnless(sys.platform == "win32", "the 'oem' codec is Windows-only")
    def test_decodes_legacy_oem_codepage(self):
        # Older Windows emits the OEM codepage instead of UTF-8. Those bytes
        # are not valid UTF-8, so the strict first attempt fails and we fall
        # through to the OEM codec rather than producing mojibake.
        self.assertEqual(decode_output("Канал".encode("cp866")), "Канал")

    def test_never_raises_on_undecodable_bytes(self):
        # A measurement must not die because of a stray byte.
        self.assertIsInstance(decode_output(b"\xff\xfe\x00rubbish"), str)


class TestParseInterfacesEnglish(unittest.TestCase):
    def setUp(self):
        self.connection = parse_interfaces(load("interfaces_en_connected.txt"))[0]

    def test_identifies_the_connection(self):
        c = self.connection
        self.assertTrue(c.connected)
        self.assertEqual(c.ssid, "HomeNet-5G")
        self.assertEqual(c.bssid, "3c:84:6a:9b:1d:e0")
        self.assertEqual(c.interface_name, "Wi-Fi")
        self.assertEqual(c.adapter, "Intel(R) Wi-Fi 6 AX201 160MHz")
        self.assertEqual(c.state_raw, "connected")

    def test_reads_the_radio_details(self):
        c = self.connection
        self.assertEqual(c.channel, 44)
        self.assertEqual(c.band_ghz, 5.0)
        self.assertEqual(c.radio_type, "802.11ac")

    def test_keeps_receive_and_transmit_rates_apart(self):
        # They are different numbers on purpose: swapping them would pass a
        # test that used the same value for both.
        self.assertEqual(self.connection.receive_rate_mbps, 400.5)
        self.assertEqual(self.connection.transmit_rate_mbps, 433.3)

    def test_estimates_dbm_when_the_driver_reports_no_rssi(self):
        c = self.connection
        self.assertEqual(c.signal_percent, 82)
        self.assertEqual(c.signal_dbm, -59)
        self.assertFalse(c.signal_dbm_measured)  # converted, not measured

    def test_does_not_mistake_the_physical_address_for_the_bssid(self):
        # Both are MAC addresses and the physical address is printed FIRST,
        # so a naive "value looks like a MAC" rule would grab the wrong one.
        self.assertNotEqual(self.connection.bssid, "aa:bb:cc:11:22:33")


class TestParseInterfacesRussian(unittest.TestCase):
    """The same fields, on a Windows that translates every label.

    This is the case the whole design exists for. "Канал", "Сигнал" and
    "Скорость приема" carry no English words at all.
    """

    def setUp(self):
        self.connection = parse_interfaces(load("interfaces_ru_connected.txt"))[0]

    def test_reads_localised_labels(self):
        c = self.connection
        self.assertTrue(c.connected)
        self.assertEqual(c.ssid, "HomeRouter_2G")
        self.assertEqual(c.bssid, "10:20:30:40:50:60")
        self.assertEqual(c.channel, 2)             # from "Канал"
        self.assertEqual(c.signal_percent, 55)     # from "Сигнал"
        self.assertEqual(c.radio_type, "802.11n")
        self.assertEqual(c.interface_name, "Беспроводная сеть 2")

    def test_parses_a_comma_decimal_band(self):
        # "2,4 ГГц" -- comma separator and a non-Latin unit.
        self.assertEqual(self.connection.band_ghz, 2.4)

    def test_reads_localised_receive_and_transmit_rates(self):
        self.assertEqual(self.connection.receive_rate_mbps, 130.0)
        self.assertEqual(self.connection.transmit_rate_mbps, 130.0)

    def test_prefers_a_real_rssi_over_the_estimate(self):
        # This adapter reports Rssi directly, so we use the measured value
        # and mark it as such.
        c = self.connection
        self.assertEqual(c.signal_dbm, -73)
        self.assertTrue(c.signal_dbm_measured)

    def test_the_estimate_lands_within_1_dbm_of_the_measurement(self):
        # The driver reported -73. The formula gives 55/2 - 100 = -72.5, and
        # Python's round() resolves that tie to the even number, -72.
        # One dBm apart: evidence the approximation is sane, not proof that
        # it is exact. This is why signal_dbm_measured exists.
        self.assertEqual(percent_to_dbm(55), -72)
        self.assertLessEqual(abs(percent_to_dbm(55) - self.connection.signal_dbm), 1)


class TestParseInterfacesEdgeCases(unittest.TestCase):
    def test_disconnected_adapter(self):
        connection = parse_interfaces(load("interfaces_en_disconnected.txt"))[0]
        self.assertFalse(connection.connected)
        self.assertIsNone(connection.ssid)
        self.assertIsNone(connection.signal_percent)
        self.assertEqual(connection.state_raw, "disconnected")

    def test_wlan_service_off_yields_no_interfaces(self):
        # netsh prints one sentence and no key/value pairs at all.
        self.assertEqual(parse_interfaces(load("interfaces_service_off.txt")), [])

    def test_infers_the_band_when_windows_omits_it(self):
        # Windows 10 often prints no "Band" line, so we fall back to the
        # channel number.
        connection = parse_interfaces(load("interfaces_win10_no_band.txt"))[0]
        self.assertEqual(connection.channel, 11)
        self.assertEqual(connection.band_ghz, 2.4)
        self.assertEqual(connection.signal_dbm, -70)  # 60% estimated
        self.assertFalse(connection.signal_dbm_measured)

    def test_splits_multiple_adapters(self):
        connections = parse_interfaces(load("interfaces_two_adapters.txt"))
        self.assertEqual(len(connections), 2)
        self.assertFalse(connections[0].connected)
        self.assertTrue(connections[1].connected)

    def test_picks_the_connected_adapter_not_the_first(self):
        # Virtual adapters (VPN, Hyper-V) show up alongside the real one.
        connections = parse_interfaces(load("interfaces_two_adapters.txt"))
        chosen = _pick_connection(connections)
        self.assertEqual(chosen.ssid, "HomeNet-5G")

    def test_picks_something_when_nothing_is_connected(self):
        # A disconnected adapter is still worth reporting.
        connections = parse_interfaces(load("interfaces_en_disconnected.txt"))
        self.assertIsInstance(_pick_connection(connections), Connection)

    def test_no_adapters_at_all(self):
        self.assertIsNone(_pick_connection([]))

    def test_garbage_input_does_not_crash(self):
        # Fail gracefully: an unrecognised format gives no data, not a
        # traceback that would kill a long-running logger.
        for junk in ("", "\n\n\n", "!!! ???", "a: b"):
            self.assertIsInstance(parse_interfaces(junk), list)


class TestParseNetworks(unittest.TestCase):
    def test_english_scan(self):
        aps = parse_networks(load("networks_en.txt"))
        # 3 network names but 4 radios -- one network broadcasts on two bands.
        self.assertEqual(len(aps), 4)

        by_bssid = {ap.bssid: ap for ap in aps}
        five_ghz = by_bssid["3c:84:6a:9b:1d:e0"]
        self.assertEqual(five_ghz.ssid, "HomeNet")
        self.assertEqual(five_ghz.channel, 44)
        self.assertEqual(five_ghz.band_ghz, 5.0)
        self.assertEqual(five_ghz.radio_type, "802.11ac")
        self.assertEqual(five_ghz.signal_percent, 82)
        self.assertEqual(five_ghz.signal_dbm, -59)

    def test_the_same_ssid_can_own_several_radios(self):
        aps = parse_networks(load("networks_en.txt"))
        home = [ap for ap in aps if ap.ssid == "HomeNet"]
        self.assertEqual(len(home), 2)
        self.assertEqual({ap.band_ghz for ap in home}, {2.4, 5.0})

    def test_hidden_network_keeps_its_radio(self):
        # A blank name is a hidden network, not a parse failure. It still
        # occupies a channel, so congestion analysis must not drop it.
        aps = parse_networks(load("networks_en.txt"))
        hidden = [ap for ap in aps if ap.ssid is None]
        self.assertEqual(len(hidden), 1)
        self.assertEqual(hidden[0].channel, 6)

    def test_russian_scan(self):
        aps = parse_networks(load("networks_ru.txt"))
        self.assertEqual(len(aps), 4)
        self.assertEqual({ap.channel for ap in aps}, {2, 48})
        # Channel 48 comes with "5 ГГц"; channel 2 with "2,4 ГГц".
        bands = {ap.channel: ap.band_ghz for ap in aps}
        self.assertEqual(bands[2], 2.4)
        self.assertEqual(bands[48], 5.0)

    def test_russian_scan_finds_the_hidden_network(self):
        aps = parse_networks(load("networks_ru.txt"))
        self.assertEqual(sum(1 for ap in aps if ap.ssid is None), 2)

    def test_channel_counts_are_usable_for_congestion(self):
        # The point of the scan: how many radios share each channel.
        aps = parse_networks(load("networks_en.txt"))
        counts: dict[int, int] = {}
        for ap in aps:
            counts[ap.channel] = counts.get(ap.channel, 0) + 1
        self.assertEqual(counts[6], 2)   # two radios crowding channel 6
        self.assertEqual(counts[44], 1)

    def test_empty_scan(self):
        self.assertEqual(parse_networks(load("networks_empty.txt")), [])

    def test_malformed_entries_are_skipped_not_fatal(self):
        aps = parse_networks(load("networks_malformed.txt"))
        # The bogus MAC is dropped; the incomplete-but-valid entry survives
        # with None where fields were missing.
        self.assertEqual(len(aps), 1)
        self.assertEqual(aps[0].bssid, "de:ad:be:ef:00:01")
        self.assertIsNone(aps[0].signal_percent)
        self.assertIsNone(aps[0].channel)

    def test_garbage_input_does_not_crash(self):
        for junk in ("", "\n\n", "SSID", "BSSID 1 : "):
            self.assertIsInstance(parse_networks(junk), list)


if __name__ == "__main__":
    unittest.main()
