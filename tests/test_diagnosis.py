"""Tests for Phase 6: the parts that make the tool decisive.

Phase 5 could say "DNS was slow". These tests cover the machinery that turns
that into "your router's DNS is slow, here are the six clicks that fix it":

    dnsprobe   asking a NAMED server, so blame has somewhere to land
    airwaves   channel overlap maths, and not mistaking your own router
               for a neighbour
    advice     instructions specific enough to follow without research
    analysis   thresholds that adapt to the network, and ranked fixes

No DNS query leaves the machine and no scan is performed: the socket is
replaced with a fake, and the radios are dictionaries.

Run with:   python -m unittest discover -s tests -v
"""

import struct
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from wifidiag import advice, airwaves, dnsprobe  # noqa: E402
from wifidiag.analysis import (  # noqa: E402
    Confidence,
    Problem,
    Thresholds,
    analyse,
    build_fixes,
    classify_sample,
    dns_verdict,
    find_events,
    resolver_comparison,
)
from wifidiag.parsing import parse_dns_servers  # noqa: E402
from wifidiag.storage import to_iso  # noqa: E402

START = datetime(2026, 8, 20, 0, 0, 0, tzinfo=timezone.utc)


def row(seconds_in: int, **kwargs):
    """A healthy sample unless told otherwise."""
    base = {
        "sampled_at": to_iso(START + timedelta(seconds=seconds_in)),
        "status": "connected",
        "signal_percent": 80,
        "signal_dbm": -60,
        "gateway_avg_ms": 5.0,
        "gateway_loss_percent": 0.0,
        "internet_avg_ms": 50.0,
        "internet_loss_percent": 0.0,
        "dns_ms": 20.0,
        "dns_resolved": 1,
        "dns_likely_cached": 0,
        "co_channel_radios": 0,
        "channel": 6,
        "bssid": "aa:bb:cc:dd:ee:ff",
        "gateway_ip": "192.168.1.1",
        "dns_configured_server": "192.168.1.1",
        "dns_configured_ms": 30.0,
        "dns_configured_ok": 1,
        "dns_cloudflare_ms": 25.0,
        "dns_cloudflare_ok": 1,
        "dns_google_ms": 28.0,
        "dns_google_ok": 1,
    }
    base.update(kwargs)
    return base


def radio(bssid, channel, band=2.4, signal=60, ssid="Neighbour"):
    return {"bssid": bssid, "channel": channel, "band_ghz": band,
            "signal_percent": signal, "ssid": ssid}


# ==========================================================================
# Asking a named DNS server
# ==========================================================================

class TestDnsQueryFormat(unittest.TestCase):
    """The packet is built by hand, so its shape is worth pinning down."""

    def test_header_is_twelve_bytes_with_our_id_and_one_question(self):
        identifier, packet = dnsprobe.build_query("www.github.com")
        reply_id, flags, questions, answers, _, _ = struct.unpack(">HHHHHH", packet[:12])

        self.assertEqual(reply_id, identifier)
        self.assertEqual(flags, 0x0100)     # "recursion desired"
        self.assertEqual(questions, 1)
        self.assertEqual(answers, 0)

    def test_the_name_is_length_prefixed_not_dotted(self):
        # DNS does not store "www.github.com". Each label carries its own
        # length byte, and a zero ends the name.
        _identifier, packet = dnsprobe.build_query("www.github.com")
        name = packet[12:]
        self.assertEqual(name[0], 3)                       # len("www")
        self.assertEqual(name[1:4], b"www")
        self.assertEqual(name[4], 6)                       # len("github")
        self.assertEqual(name[5:11], b"github")
        self.assertEqual(name[11], 3)                      # len("com")
        self.assertEqual(name[12:15], b"com")
        self.assertEqual(name[15], 0)                      # end of name
        self.assertEqual(struct.unpack(">HH", name[16:20]), (1, 1))   # A, IN

    def test_each_query_gets_a_different_id(self):
        # The id is how we tell our own reply from a stray packet.
        ids = {dnsprobe.build_query("example.com")[0] for _ in range(50)}
        self.assertGreater(len(ids), 1)


class TestQueryServer(unittest.TestCase):
    """The socket is faked, so nothing is sent anywhere."""

    def _fake_socket(self, reply_builder):
        sock = MagicMock()
        sock.recvfrom.side_effect = lambda size: (reply_builder(), ("1.1.1.1", 53))
        return sock

    def test_a_good_reply_is_timed_and_marked_ok(self):
        captured = {}

        def build_reply():
            # Echo back the id we sent, with response code 0 (success).
            return struct.pack(">HHHHHH", captured["id"], 0x8180, 1, 1, 0, 0)

        sock = self._fake_socket(build_reply)

        def remember(packet, _address):
            captured["id"] = struct.unpack(">H", packet[:2])[0]

        sock.sendto.side_effect = remember

        with patch.object(dnsprobe.socket, "socket", return_value=sock):
            result = dnsprobe.query_server("1.1.1.1", "example.com")

        self.assertTrue(result.ok)
        self.assertEqual(result.server, "1.1.1.1")
        self.assertIsNotNone(result.duration_ms)
        self.assertGreaterEqual(result.duration_ms, 0)

    def test_a_reply_with_the_wrong_id_is_rejected(self):
        # A stray packet from something else must not be counted as our
        # answer, or the timing would be meaningless.
        sock = self._fake_socket(lambda: struct.pack(">HHHHHH", 0xDEAD, 0x8180, 1, 1, 0, 0))
        with patch.object(dnsprobe.socket, "socket", return_value=sock):
            result = dnsprobe.query_server("1.1.1.1", "example.com")

        self.assertFalse(result.ok)
        self.assertIn("did not match", result.error)

    def test_a_server_error_code_is_not_success(self):
        captured = {}
        sock = MagicMock()
        sock.sendto.side_effect = lambda p, a: captured.__setitem__(
            "id", struct.unpack(">H", p[:2])[0])
        # Response code 2 = server failure, in the low four bits of the flags.
        sock.recvfrom.side_effect = lambda size: (
            struct.pack(">HHHHHH", captured["id"], 0x8182, 1, 0, 0, 0), ("1.1.1.1", 53))

        with patch.object(dnsprobe.socket, "socket", return_value=sock):
            result = dnsprobe.query_server("1.1.1.1", "example.com")

        self.assertFalse(result.ok)
        self.assertIn("code 2", result.error)

    def test_a_timeout_records_no_duration_rather_than_a_fake_one(self):
        # "Never answered" is a different fact from "answered in 1500 ms" and
        # must not be averaged in as though it were a timing.
        sock = MagicMock()
        sock.recvfrom.side_effect = dnsprobe.socket.timeout()
        with patch.object(dnsprobe.socket, "socket", return_value=sock):
            result = dnsprobe.query_server("1.1.1.1", "example.com", timeout=0.01)

        self.assertFalse(result.ok)
        self.assertIsNone(result.duration_ms)
        self.assertIn("no reply", result.error)


class TestParseDnsServers(unittest.TestCase):
    RUSSIAN = """
Настройка интерфейса "Ethernet"
    DNS-серверы с настройкой через DHCP:  Нет

Настройка интерфейса "Беспроводная сеть 2"
    DNS-серверы с настройкой через DHCP:  192.168.1.1
    Зарегистрировать с суффиксом:           Только основной
"""

    def test_finds_the_server_despite_translated_labels(self):
        # The interface name is quoted and the server is an IP address.
        # Neither is ever translated, so the Russian labels do not matter.
        self.assertEqual(parse_dns_servers(self.RUSSIAN), ["192.168.1.1"])

    def test_can_be_scoped_to_one_interface(self):
        # A laptop lists Ethernet, Bluetooth and virtual adapters too.
        self.assertEqual(parse_dns_servers(self.RUSSIAN, "Ethernet"), [])
        self.assertEqual(
            parse_dns_servers(self.RUSSIAN, "Беспроводная сеть 2"), ["192.168.1.1"])

    def test_garbage_input_does_not_crash(self):
        for junk in ("", "\n\n", "no addresses here"):
            self.assertEqual(parse_dns_servers(junk), [])


# ==========================================================================
# Channel maths
# ==========================================================================

class TestOverlap(unittest.TestCase):
    def test_same_channel_fully_overlaps(self):
        self.assertEqual(airwaves.overlap_weight(6, 6), 1.0)

    def test_five_apart_does_not_overlap_at_all(self):
        # The reason 1, 6 and 11 are the three usable channels.
        self.assertEqual(airwaves.overlap_weight(1, 6), 0.0)
        self.assertEqual(airwaves.overlap_weight(6, 11), 0.0)

    def test_adjacent_channels_partly_overlap(self):
        # The case the old exact-match count missed entirely: a neighbour on
        # channel 3 genuinely interferes with us on channel 2.
        self.assertAlmostEqual(airwaves.overlap_weight(2, 3), 0.8)
        self.assertAlmostEqual(airwaves.overlap_weight(2, 4), 0.6)

    def test_a_loud_neighbour_counts_more_than_a_faint_one(self):
        self.assertGreater(airwaves.signal_weight(90), airwaves.signal_weight(30))
        self.assertLess(airwaves.signal_weight(5), 0.2)


class TestSamePhysicalRouter(unittest.TestCase):
    """The check that stopped the tool blaming a user's own guest network."""

    def test_recognises_virtual_networks_on_one_box(self):
        # Real addresses from the machine this was built on: one router
        # broadcasting a main, a guest and a smart-home network.
        main = "aa:bb:cc:11:22:33"
        self.assertTrue(airwaves.same_physical_router(main, "ac:bb:cc:31:22:33"))
        self.assertTrue(airwaves.same_physical_router(main, "ac:bb:cc:41:22:33"))

    def test_recognises_the_5ghz_radio_of_the_same_box(self):
        # The 5 GHz radio differs in the LAST byte, which is why the check
        # cannot require the whole tail to match.
        self.assertTrue(
            airwaves.same_physical_router("aa:bb:cc:11:22:33", "aa:bb:cc:11:22:35"))

    def test_a_real_neighbour_is_not_confused_with_us(self):
        self.assertFalse(
            airwaves.same_physical_router("aa:bb:cc:11:22:33", "5c:e9:1a:9f:20:04"))

    def test_missing_or_malformed_addresses_are_safe(self):
        self.assertFalse(airwaves.same_physical_router(None, "aa:bb:cc:11:22:33"))
        self.assertFalse(airwaves.same_physical_router("nonsense", "aa:bb:cc:11:22:33"))


class TestChannelRecommendation(unittest.TestCase):
    def test_recommends_moving_off_a_genuinely_crowded_channel(self):
        radios = [radio(f"aa:bb:cc:00:00:{n:02x}", 1, signal=80) for n in range(5)]
        result = airwaves.recommend_channel(radios, current_channel=1,
                                            our_bssid="11:22:33:44:55:66")
        self.assertTrue(result.worth_moving)
        # 6 and 11 are both completely clear of channel 1, so either is a
        # correct answer -- the point is that it moves off the crowded one.
        self.assertIn(result.best_channel, (6, 11))
        self.assertEqual(result.scores[result.best_channel], 0.0)

    def test_only_ever_recommends_1_6_or_11(self):
        radios = [radio(f"aa:bb:cc:00:00:{n:02x}", 1, signal=80) for n in range(5)]
        result = airwaves.recommend_channel(radios, 1, "11:22:33:44:55:66")
        self.assertIn(result.best_channel, airwaves.NON_OVERLAPPING_24)

    def test_does_not_recommend_moving_for_a_trivial_gain(self):
        # Changing channel drops every device in the house for half a minute.
        # It has to be worth it.
        radios = [radio("aa:bb:cc:00:00:01", 11, signal=20)]
        result = airwaves.recommend_channel(radios, 6, "11:22:33:44:55:66")
        self.assertFalse(result.worth_moving)

    def test_our_own_guest_networks_are_not_counted_as_congestion(self):
        # Without this the tool tells you to change channel to escape
        # yourself. The scenario is from real captured data.
        ours = "aa:bb:cc:11:22:33"
        radios = [
            radio(ours, 2, signal=70, ssid="Home"),
            radio("ac:bb:cc:31:22:33", 2, signal=50, ssid=None),
            radio("ac:bb:cc:41:22:33", 2, signal=45, ssid=None),
        ]
        result = airwaves.recommend_channel(radios, 2, ours)
        self.assertEqual(result.radios_on_current, 0)
        self.assertEqual(result.current_score, 0.0)
        self.assertFalse(result.worth_moving)

    def test_counts_partially_overlapping_neighbours(self):
        # Two radios on channel 4 while we sit on 2: not an exact match, but
        # genuine interference the old count would have reported as zero.
        radios = [radio("aa:bb:cc:00:00:01", 4, signal=80),
                  radio("aa:bb:cc:00:00:02", 3, signal=80)]
        result = airwaves.recommend_channel(radios, 2, "11:22:33:44:55:66")
        self.assertEqual(result.radios_on_current, 2)
        self.assertGreater(result.current_score, 0)


class Test5GHz(unittest.TestCase):
    def test_recommends_a_strong_5ghz_network(self):
        radios = [radio("aa:bb:cc:00:00:b2", 48, band=5.0, signal=75, ssid="Home")]
        result = airwaves.assess_5ghz(radios, "Home", current_band=2.4)
        self.assertTrue(result.worth_switching)

    def test_refuses_to_recommend_a_faint_5ghz_network(self):
        # 5 GHz travels less far. Recommending a 15% signal would be bad
        # advice however empty the band is -- the real captured case.
        radios = [radio("aa:bb:cc:00:00:b2", 48, band=5.0, signal=15, ssid="Home")]
        result = airwaves.assess_5ghz(radios, "Home", current_band=2.4)
        self.assertTrue(result.available)
        self.assertFalse(result.worth_switching)
        self.assertIn("move closer", result.reason)

    def test_says_so_when_there_is_no_5ghz_at_all(self):
        result = airwaves.assess_5ghz([radio("aa:bb:cc:00:00:01", 6)], "Home", 2.4)
        self.assertFalse(result.available)

    def test_says_nothing_when_already_on_5ghz(self):
        result = airwaves.assess_5ghz([], "Home", current_band=5.0)
        self.assertFalse(result.worth_switching)


# ==========================================================================
# Adaptive thresholds
# ==========================================================================

class TestThresholds(unittest.TestCase):
    def test_a_fast_network_is_held_to_its_own_standard(self):
        # The Phase 5 flaw: a fixed 50 ms limit meant a router that normally
        # answers in 6 ms could quadruple to 25 ms unnoticed.
        rows = [row(i * 30, gateway_avg_ms=6.0) for i in range(50)]
        thresholds = Thresholds.from_rows(rows)
        self.assertLess(thresholds.gateway_bad_ms, 50.0)
        self.assertGreater(thresholds.gateway_bad_ms, 15.0)

    def test_a_slow_network_is_still_caught_by_the_absolute_limit(self):
        # Four times a 40 ms baseline would be 160 ms, which would excuse
        # genuinely bad behaviour. The absolute ceiling stops that.
        rows = [row(i * 30, gateway_avg_ms=40.0) for i in range(50)]
        self.assertLessEqual(Thresholds.from_rows(rows).gateway_bad_ms, 50.0)

    def test_a_very_fast_network_does_not_become_hair_trigger(self):
        # Four times 1 ms is 4 ms, which would flag constantly.
        rows = [row(i * 30, gateway_avg_ms=1.0) for i in range(50)]
        self.assertGreaterEqual(Thresholds.from_rows(rows).gateway_bad_ms, 15.0)

    def test_falls_back_to_fixed_limits_without_enough_history(self):
        self.assertEqual(Thresholds.from_rows([row(0)]).gateway_bad_ms, 50.0)

    def test_the_dns_baseline_ignores_cached_lookups(self):
        # Cached lookups are served from memory in a fraction of a
        # millisecond. Including them would drag the baseline to near zero
        # and make the threshold absurd.
        rows = [row(i * 30, dns_ms=0.3, dns_likely_cached=1) for i in range(40)]
        rows += [row((40 + i) * 30, dns_ms=60.0, dns_likely_cached=0) for i in range(40)]
        self.assertAlmostEqual(Thresholds.from_rows(rows).baseline_dns_ms, 60.0)

    def test_the_adaptive_threshold_actually_changes_classification(self):
        rows = [row(i * 30, gateway_avg_ms=5.0) for i in range(50)]
        thresholds = Thresholds.from_rows(rows)
        creeping = row(0, gateway_avg_ms=25.0, signal_percent=90, co_channel_radios=0)

        # Five times the normal, but under the old fixed 50 ms limit.
        self.assertIsNone(classify_sample(creeping))
        self.assertIs(classify_sample(creeping, thresholds), Problem.LOCAL_LINK)


# ==========================================================================
# Which resolver is slow
# ==========================================================================

class TestResolverVerdict(unittest.TestCase):
    def test_names_the_configured_server_when_it_is_much_slower(self):
        rows = [row(i * 30, dns_configured_ms=300.0, dns_cloudflare_ms=25.0,
                    dns_google_ms=30.0) for i in range(40)]
        finding, fix = dns_verdict(rows, gateway_ip="192.168.1.1")

        self.assertEqual(finding.confidence, Confidence.SUPPORTED)
        self.assertIn("192.168.1.1", finding.headline)
        self.assertIsNotNone(fix)
        self.assertEqual(fix.certainty, "certain")

    def test_the_fix_contains_the_actual_numbers_to_type(self):
        # "Change your DNS settings" is useless. The steps have to be
        # followable without further research.
        rows = [row(i * 30, dns_configured_ms=300.0, dns_cloudflare_ms=25.0)
                for i in range(40)]
        _finding, fix = dns_verdict(rows, gateway_ip="192.168.1.1")
        joined = " ".join(fix.steps)

        self.assertIn("1.1.1.1", joined)
        self.assertIn("8.8.8.8", joined)
        self.assertIn("192.168.1.1", joined)     # their own router address
        self.assertTrue(fix.verify)

    def test_stays_quiet_when_the_configured_server_is_fine(self):
        rows = [row(i * 30, dns_configured_ms=28.0, dns_cloudflare_ms=25.0)
                for i in range(40)]
        finding, fix = dns_verdict(rows, "192.168.1.1")

        self.assertEqual(finding.confidence, Confidence.NONE)
        self.assertIsNone(fix)

    def test_does_not_fire_on_a_large_ratio_of_tiny_numbers(self):
        # 4 ms against 1 ms is "four times slower" and completely irrelevant.
        rows = [row(i * 30, dns_configured_ms=4.0, dns_cloudflare_ms=1.0)
                for i in range(40)]
        _finding, fix = dns_verdict(rows, "192.168.1.1")
        self.assertIsNone(fix)

    def test_says_dns_is_not_the_cause_when_every_server_is_slow(self):
        # Then the delay is in the network carrying the queries, and
        # switching provider would achieve nothing.
        rows = [row(i * 30, dns_configured_ms=400.0, dns_cloudflare_ms=380.0,
                    dns_google_ms=390.0) for i in range(40)]
        finding, fix = dns_verdict(rows, "192.168.1.1")

        self.assertIsNone(fix)
        self.assertIn("not the cause", finding.headline)

    def test_detects_a_network_that_blocks_public_resolvers(self):
        # Changing DNS here would break lookups entirely.
        rows = [row(i * 30, dns_cloudflare_ms=None, dns_cloudflare_ok=0)
                for i in range(40)]
        finding, fix = dns_verdict(rows, "192.168.1.1")

        self.assertIsNone(fix)
        self.assertIn("blocks", finding.headline)

    def test_admits_when_there_is_not_enough_data(self):
        finding, fix = dns_verdict([row(0)], "192.168.1.1")
        self.assertEqual(finding.confidence, Confidence.INSUFFICIENT)
        self.assertIsNone(fix)

    def test_comparison_reports_the_worst_case_not_just_the_median(self):
        rows = [row(i * 30, dns_configured_ms=30.0) for i in range(20)]
        rows.append(row(9999, dns_configured_ms=11000.0))
        self.assertEqual(resolver_comparison(rows)["configured_worst_ms"], 11000.0)


# ==========================================================================
# The advice itself
# ==========================================================================

class TestAdviceQuality(unittest.TestCase):
    """Rules the instructions must obey to be worth printing."""

    def all_fixes(self):
        return [
            advice.dns_fix("192.168.1.1", 300.0, 25.0, 9000.0, "192.168.1.1"),
            advice.channel_fix(2, 11, 5, "192.168.1.1"),
            advice.band_fix("Home", 48, 70),
            advice.weak_signal_fix(30, -85),
            advice.upstream_fix(5.0, 400.0, 50.0),
            advice.local_link_fix(6.0, 900.0, 70, "192.168.1.1"),
            advice.disconnection_fix(3),
        ]

    def test_every_fix_has_steps_and_evidence(self):
        for fix in self.all_fixes():
            with self.subTest(problem=fix.problem):
                self.assertTrue(fix.steps, "a fix with no steps is not advice")
                self.assertTrue(fix.evidence)
                self.assertTrue(fix.summary)

    def test_no_fix_hedges_between_alternatives(self):
        # The brief was explicit: no "it might be this, so try that to find
        # out". Every step must be an instruction, not a hypothesis.
        banned = ("might be", "may be", "could be the reason", "if not, try")
        for fix in self.all_fixes():
            for step in fix.steps:
                for phrase in banned:
                    self.assertNotIn(phrase, step.lower(),
                                     f"{fix.problem} hedges: {step}")

    def test_router_advice_uses_the_real_router_address(self):
        for fix in (advice.channel_fix(2, 11, 5, "10.0.0.138"),
                    advice.dns_fix("10.0.0.138", 300.0, 25.0, None, "10.0.0.138")):
            self.assertIn("10.0.0.138", " ".join(fix.steps))

    def test_the_upstream_fix_says_not_to_bother_with_local_changes(self):
        # The most valuable thing this fix does is stop someone wasting an
        # evening changing channels over a fault at their ISP.
        fix = advice.upstream_fix(5.0, 400.0, 50.0)
        self.assertIn("nothing you change", " ".join(fix.steps).lower())

    def test_the_unexplainable_case_is_marked_unknown_not_guessed(self):
        # We can prove WHERE it is but not WHY. Saying "certain" would be a
        # lie, and listing four possibilities would be the hedging the brief
        # ruled out. One action, honestly labelled.
        fix = advice.local_link_fix(6.0, 900.0, 70, "192.168.1.1")
        self.assertEqual(fix.certainty, "unknown")
        self.assertIn("cannot be measured", fix.evidence)

    def test_fixes_say_how_to_confirm_they_worked(self):
        for fix in self.all_fixes():
            with self.subTest(problem=fix.problem):
                self.assertTrue(fix.verify, "a user should not have to guess")


# ==========================================================================
# Ranking, and the verdict
# ==========================================================================

class TestRankedVerdict(unittest.TestCase):
    def test_the_biggest_cause_comes_first(self):
        rows = [row(i * 30) for i in range(100)]
        for i in range(0, 30):          # dominant: weak signal
            rows[i] = row(i * 30, signal_percent=20, gateway_avg_ms=300.0)
        for i in range(60, 65):         # minor: upstream
            rows[i] = row(i * 30, internet_avg_ms=900.0)

        result = analyse(rows)
        self.assertEqual(result["fixes"][0]["problem"], "weak_signal")
        self.assertGreater(result["fixes"][0]["share_percent"],
                           result["fixes"][1]["share_percent"])

    def test_the_verdict_names_a_close_second_cause(self):
        # Two comparable causes mean two real problems. Reporting only the
        # larger would send someone to fix half of it.
        rows = [row(i * 30) for i in range(100)]
        for i in range(0, 25):
            rows[i] = row(i * 30, signal_percent=20, gateway_avg_ms=300.0)
        for i in range(50, 73):
            rows[i] = row(i * 30, signal_percent=90, gateway_avg_ms=300.0,
                          co_channel_radios=0)

        detail = analyse(rows)["verdict"]["detail"]
        self.assertIn("second", detail.lower())
        self.assertIn("both", detail.lower())

    def test_a_healthy_network_gets_an_all_clear_not_an_empty_page(self):
        result = analyse([row(i * 30) for i in range(100)])
        self.assertIn("Nothing is wrong", result["verdict"]["headline"])
        self.assertEqual(result["fixes"][0]["problem"], "none")

    def test_each_fix_quotes_its_own_samples_not_the_overall_median(self):
        # The bug this prevents: the local-link advice said "signal is fine
        # (45%)" while the weak-signal advice on the same page called 45%
        # too weak, because both quoted the median of ALL samples.
        rows = [row(i * 30) for i in range(100)]
        for i in range(0, 25):          # weak signal periods
            rows[i] = row(i * 30, signal_percent=20, gateway_avg_ms=300.0)
        for i in range(50, 75):         # strong signal, slow router
            rows[i] = row(i * 30, signal_percent=95, gateway_avg_ms=300.0,
                          co_channel_radios=0)

        fixes = {f["problem"]: f for f in analyse(rows)["fixes"]}
        self.assertIn("20%", fixes["weak_signal"]["evidence"])
        self.assertIn("95%", fixes["local_link"]["evidence"])

    def test_a_crowded_channel_is_reported_even_with_no_bad_samples(self):
        # Worth moving off before it starts causing visible trouble.
        rows = [row(i * 30, channel=1, bssid="11:22:33:44:55:66") for i in range(60)]
        radios = [radio(f"aa:bb:cc:00:00:{n:02x}", 1, signal=85) for n in range(6)]
        latest = {**rows[-1], "band_ghz": 2.4, "ssid": "Home"}

        result = analyse(rows, radios=radios, latest=latest)
        problems = [f["problem"] for f in result["fixes"]]
        self.assertIn("congestion", problems)

    def test_thresholds_are_reported_so_the_numbers_can_be_checked(self):
        result = analyse([row(i * 30) for i in range(50)])
        self.assertIn("gateway_bad_ms", result["thresholds"])
        self.assertIsNotNone(result["thresholds"]["baseline_gateway_ms"])

    def test_empty_input_is_still_safe(self):
        result = analyse([])
        self.assertEqual(result["fixes"], [])
        self.assertIn("No samples", result["verdict"]["headline"])

    def test_build_fixes_on_no_rows(self):
        self.assertEqual(build_fixes([], [], Thresholds(), None, []), [])


class TestEndToEnd(unittest.TestCase):
    def test_a_realistic_mix_produces_a_usable_answer(self):
        """The whole pipeline: rows in, one verdict and ranked steps out."""
        rows = [row(i * 30) for i in range(200)]
        # A slow router DNS, the real captured fault.
        for i in range(200):
            rows[i]["dns_configured_ms"] = 400.0
            rows[i]["dns_cloudflare_ms"] = 25.0
        for i in range(20, 50):
            rows[i] = {**rows[i], "dns_ms": 900.0}

        ours = "aa:bb:cc:11:22:33"
        radios = [radio(ours, 2, signal=70, ssid="Home"),
                  radio("ac:bb:cc:31:22:33", 2, signal=50, ssid=None)]
        latest = {**rows[-1], "bssid": ours, "channel": 2, "band_ghz": 2.4,
                  "ssid": "Home", "gateway_ip": "192.168.1.1"}

        result = analyse(rows, radios=radios, latest=latest)

        self.assertTrue(result["verdict"]["headline"])
        self.assertTrue(result["fixes"])

        top = result["fixes"][0]
        self.assertEqual(top["problem"], "dns")
        self.assertIn("1.1.1.1", " ".join(top["steps"]))

        # And the channel verdict must NOT blame the user's own guest network.
        channel = next(f for f in result["findings"] if f["topic"] == "channel")
        self.assertEqual(channel["confidence"], Confidence.NONE)


if __name__ == "__main__":
    unittest.main()
