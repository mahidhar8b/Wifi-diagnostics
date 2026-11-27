"""Tests for the Phase 2 network probes.

Same rule as Phase 1: the parsing runs against SAVED command output, so the
suite passes with the WiFi switched off and never depends on whether the
internet happens to be up while the tests run.

The few tests that exercise the probe functions themselves replace the
command runner with a fake, so they do not send a single packet either.

Run with:   python -m unittest discover -s tests -v
"""

import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from wifidiag import probes  # noqa: E402
from wifidiag.parsing import parse_default_gateway, parse_ping  # noqa: E402
from wifidiag.shell import CommandError, CommandResult  # noqa: E402

SAMPLES = Path(__file__).resolve().parent / "samples"


def load(name: str) -> str:
    return (SAMPLES / name).read_text(encoding="utf-8")


class TestParsePing(unittest.TestCase):
    def test_healthy_english_ping(self):
        rtts, received = parse_ping(load("ping_en_ok.txt"), sent=4)
        self.assertEqual(received, 4)
        self.assertEqual(rtts, [2.0, 4.0, 2.0, 2.0])

    def test_healthy_russian_ping(self):
        # "Ответ от ... время=54мс TTL=54" -- no English words except TTL,
        # which is the acronym we anchor on.
        rtts, received = parse_ping(load("ping_ru_ok.txt"), sent=4)
        self.assertEqual(received, 4)
        self.assertEqual(rtts, [54.0, 48.0, 50.0, 52.0])

    def test_does_not_double_count_the_summary(self):
        # The trailing "Minimum = 2ms, Maximum = 4ms, Average = 2ms" line
        # looks exactly like a timing to a naive regex. Four packets were
        # sent, so four times is the only correct answer.
        rtts, _ = parse_ping(load("ping_en_ok.txt"), sent=4)
        self.assertEqual(len(rtts), 4)

    def test_does_not_double_count_the_russian_summary(self):
        rtts, _ = parse_ping(load("ping_ru_ok.txt"), sent=4)
        self.assertEqual(len(rtts), 4)

    def test_does_not_mistake_byte_counts_or_ttl_for_a_time(self):
        # "bytes=32" and "TTL=64" are numbers after an "=" too. Only the ms
        # unit distinguishes a timing, which is why the regex requires it.
        rtts, _ = parse_ping("Reply from 10.0.0.1: bytes=32 time=7ms TTL=64", sent=1)
        self.assertEqual(rtts, [7.0])

    def test_partial_loss(self):
        rtts, received = parse_ping(load("ping_en_partial_loss.txt"), sent=4)
        self.assertEqual(received, 2)
        self.assertEqual(rtts, [48.0, 51.0])

    def test_partial_loss_russian(self):
        rtts, received = parse_ping(load("ping_ru_partial_loss.txt"), sent=4)
        self.assertEqual(received, 1)
        self.assertEqual(rtts, [120.0])

    def test_sub_millisecond_replies(self):
        # Windows prints "time<1ms" rather than a number below 1. The "<" has
        # to be accepted or fast local links would parse as no data at all.
        rtts, received = parse_ping(load("ping_en_sub_millisecond.txt"), sent=2)
        self.assertEqual(received, 2)
        self.assertEqual(rtts, [1.0, 1.0])

    def test_total_failure(self):
        rtts, received = parse_ping(load("ping_en_total_failure.txt"), sent=4)
        self.assertEqual(received, 0)
        self.assertEqual(rtts, [])

    def test_unreachable_replies_do_not_count_as_received(self):
        # This is the case that justifies not trusting ping's own summary.
        # Windows reports "Received = 4, Lost = 0 (0% loss)" here, because
        # four ICMP messages did come back -- but every one of them says the
        # host could not be reached. Counting TTL-bearing replies gives the
        # honest answer: nothing got through.
        text = load("ping_en_unreachable.txt")
        self.assertIn("Received = 4", text)   # what ping claims
        rtts, received = parse_ping(text, sent=4)
        self.assertEqual(received, 0)         # what actually happened
        self.assertEqual(rtts, [])

    def test_never_reports_more_replies_than_were_sent(self):
        rtts, received = parse_ping(load("ping_en_ok.txt"), sent=2)
        self.assertEqual(received, 2)

    def test_garbage_input_does_not_crash(self):
        for junk in ("", "\n\n", "General failure.", "TTL="):
            self.assertIsInstance(parse_ping(junk, sent=4), tuple)


class TestParseDefaultGateway(unittest.TestCase):
    def test_english_route_table(self):
        self.assertEqual(parse_default_gateway(load("route_en.txt")), "192.168.1.1")

    def test_russian_route_table(self):
        # The headers are translated; the rows are pure numbers. We read the
        # rows, so the translation never matters.
        self.assertEqual(parse_default_gateway(load("route_ru.txt")), "192.168.1.1")

    def test_picks_the_lowest_metric_and_skips_on_link(self):
        # Three default routes. The lowest metric (5) is an "On-link" entry
        # with no gateway address to ping, so it is skipped; of the two real
        # ones, metric 25 wins over metric 55.
        self.assertEqual(parse_default_gateway(load("route_two_defaults.txt")), "10.20.30.254")

    def test_no_default_route(self):
        self.assertIsNone(parse_default_gateway(load("route_no_default.txt")))

    def test_ignores_the_interface_list(self):
        # The "Interface List" section at the top has rows too, and they must
        # not be mistaken for routes.
        self.assertEqual(parse_default_gateway(load("route_en.txt")), "192.168.1.1")

    def test_garbage_input_does_not_crash(self):
        for junk in ("", "\n\n", "0.0.0.0", "a b c d e"):
            self.assertIsNone(parse_default_gateway(junk))


class TestPingFunction(unittest.TestCase):
    """The probe wrapper, with the real `ping` command replaced by a fake.

    `patch` swaps out a name for the duration of one test. Here it means the
    test can check how ping() behaves on 50% packet loss without needing a
    network that actually drops half its packets on demand.
    """

    def test_computes_loss_and_summary_statistics(self):
        fake = CommandResult(load("ping_en_partial_loss.txt"), "", 0)
        with patch.object(probes, "run_command", return_value=fake):
            result = probes.ping("1.1.1.1", label="internet", count=4)

        self.assertEqual(result.label, "internet")
        self.assertEqual(result.sent, 4)
        self.assertEqual(result.received, 2)
        self.assertEqual(result.loss_percent, 50.0)
        self.assertEqual(result.min_ms, 48.0)
        self.assertEqual(result.avg_ms, 49.5)
        self.assertEqual(result.max_ms, 51.0)
        self.assertTrue(result.reachable)

    def test_total_loss_is_a_measurement_not_an_error(self):
        # ping exits non-zero here. That is a failed command and a perfectly
        # good measurement, and it must still produce a usable record.
        fake = CommandResult(load("ping_en_total_failure.txt"), "", 1)
        with patch.object(probes, "run_command", return_value=fake):
            result = probes.ping("1.1.1.1", label="internet", count=4)

        self.assertEqual(result.received, 0)
        self.assertEqual(result.loss_percent, 100.0)
        self.assertFalse(result.reachable)
        self.assertIsNone(result.error)

    def test_missing_timings_stay_none_rather_than_zero(self):
        # A zero would later average in as "extremely fast", which is the
        # opposite of what happened.
        fake = CommandResult(load("ping_en_total_failure.txt"), "", 1)
        with patch.object(probes, "run_command", return_value=fake):
            result = probes.ping("1.1.1.1", label="internet", count=4)

        self.assertIsNone(result.min_ms)
        self.assertIsNone(result.avg_ms)
        self.assertIsNone(result.max_ms)

    def test_a_command_that_cannot_run_still_returns_a_result(self):
        with patch.object(probes, "run_command", side_effect=CommandError("ping is missing")):
            result = probes.ping("1.1.1.1", label="internet", count=4)

        self.assertEqual(result.loss_percent, 100.0)
        self.assertEqual(result.error, "ping is missing")


class TestProbeComparison(unittest.TestCase):
    """The measurements are only useful side by side.

    These do not test new code -- they demonstrate the readings that Phase 5
    will turn into plain-English verdicts, and lock in that the fields needed
    to tell the cases apart are actually there.
    """

    def _ping_from(self, sample_file: str, label: str, count: int = 4):
        fake = CommandResult(load(sample_file), "", 0)
        with patch.object(probes, "run_command", return_value=fake):
            return probes.ping("x", label=label, count=count)

    def test_local_wifi_problem_shows_at_the_gateway(self):
        gateway = self._ping_from("ping_en_partial_loss.txt", "gateway")
        # Loss on the first hop means the trouble is between here and the
        # router -- nothing beyond it can be blamed.
        self.assertGreater(gateway.loss_percent, 0)

    def test_upstream_problem_leaves_the_gateway_clean(self):
        gateway = self._ping_from("ping_en_ok.txt", "gateway")
        internet = self._ping_from("ping_en_total_failure.txt", "internet")
        # Router answers perfectly, nothing past it does: the WiFi is fine
        # and the problem is the connection beyond the router.
        self.assertEqual(gateway.loss_percent, 0.0)
        self.assertTrue(gateway.reachable)
        self.assertFalse(internet.reachable)

    def test_both_healthy_means_look_elsewhere(self):
        gateway = self._ping_from("ping_en_ok.txt", "gateway")
        internet = self._ping_from("ping_ru_ok.txt", "internet")
        self.assertTrue(gateway.reachable)
        self.assertTrue(internet.reachable)
        # With both links healthy, a slow DNS lookup is the remaining
        # explanation -- which is why it is timed separately.
        self.assertLess(gateway.avg_ms, internet.avg_ms)


class TestDnsResolution(unittest.TestCase):
    def test_resolves_a_name_and_times_it(self):
        # getaddrinfo is replaced, so no DNS query leaves the machine.
        fake_infos = [(2, 1, 6, "", ("93.184.216.34", 0))]
        with patch.object(probes.socket, "getaddrinfo", return_value=fake_infos):
            result = probes.resolve_hostname("example.com")

        self.assertTrue(result.resolved)
        self.assertEqual(result.hostname, "example.com")
        self.assertEqual(result.address, "93.184.216.34")
        self.assertIsNotNone(result.duration_ms)
        self.assertGreaterEqual(result.duration_ms, 0)

    def test_a_failed_lookup_still_records_how_long_it_took(self):
        # Instant failure and slow failure mean different things, so the
        # duration is worth keeping even when there is no answer.
        with patch.object(probes.socket, "getaddrinfo", side_effect=probes.socket.gaierror("no such host")):
            result = probes.resolve_hostname("nope.invalid")

        self.assertFalse(result.resolved)
        self.assertIsNone(result.address)
        self.assertIsNotNone(result.duration_ms)
        self.assertIn("no such host", result.error)

    def test_rotates_through_several_hostnames(self):
        # Asking for one name repeatedly would measure the Windows DNS cache
        # instead of DNS. More than one candidate is the whole defence.
        self.assertGreater(len(probes.DNS_TEST_HOSTS), 1)

    def test_flags_a_suspiciously_fast_lookup_as_cached(self):
        fake_infos = [(2, 1, 6, "", ("93.184.216.34", 0))]
        # Freeze the clock so the "lookup" takes exactly 0 ms.
        with patch.object(probes.socket, "getaddrinfo", return_value=fake_infos), \
             patch.object(probes.time, "perf_counter", return_value=1.0):
            result = probes.resolve_hostname("example.com")

        self.assertEqual(result.duration_ms, 0.0)
        self.assertTrue(result.likely_cached)


if __name__ == "__main__":
    unittest.main()
