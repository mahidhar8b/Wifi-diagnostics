"""Tests for Phase 5: the analysis and the statistics behind it.

The most important tests in this project are in this file, and they are the
negative ones. Anything can find a pattern; the hard part is NOT finding one
when there is nothing there. So alongside the usual "does it detect a real
effect" tests, TestDoesNotInventPatterns feeds the analysis pure random noise
under many different seeds and asserts that it stays quiet.

If those tests ever fail, the tool has started making things up.

Run with:   python -m unittest discover -s tests -v
"""

import math
import random
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from wifidiag import significance  # noqa: E402
from wifidiag.analysis import (  # noqa: E402
    BLOCK_SECONDS,
    Confidence,
    Problem,
    analyse,
    block_average,
    classify_sample,
    congestion_versus_latency,
    describe_duration,
    find_events,
    local_hour,
    signal_versus_latency,
    time_of_day,
)
from wifidiag.storage import to_iso  # noqa: E402

START = datetime(2026, 8, 20, 0, 0, 0, tzinfo=timezone.utc)


def make_row(seconds_in: int, *, status="connected", signal=80, gateway_ms=3.0,
             gateway_loss=0.0, internet_ms=50.0, internet_loss=0.0,
             dns_ms=20.0, dns_resolved=1, dns_cached=0, co_channel=1):
    """One synthetic sample. Healthy unless told otherwise."""
    return {
        "sampled_at": to_iso(START + timedelta(seconds=seconds_in)),
        "status": status,
        "signal_percent": signal,
        "gateway_avg_ms": gateway_ms,
        "gateway_loss_percent": gateway_loss,
        "internet_avg_ms": internet_ms,
        "internet_loss_percent": internet_loss,
        "dns_ms": dns_ms,
        "dns_resolved": dns_resolved,
        "dns_likely_cached": dns_cached,
        "co_channel_radios": co_channel,
        "channel": 6,
        "bssid": "aa:bb:cc:dd:ee:ff",
    }


def finding_for(result: dict, topic: str) -> dict:
    return next(f for f in result["findings"] if f["topic"] == topic)


# ==========================================================================
# The statistics themselves
# ==========================================================================

class TestSignificance(unittest.TestCase):
    def test_normal_cdf_matches_known_values(self):
        self.assertAlmostEqual(significance.normal_cdf(0), 0.5, places=6)
        self.assertAlmostEqual(significance.normal_cdf(1.96), 0.975, places=3)
        self.assertAlmostEqual(significance.normal_cdf(-1.96), 0.025, places=3)

    def test_two_sided_p_is_symmetric(self):
        self.assertAlmostEqual(significance.two_sided_p(1.96), 0.05, places=3)
        self.assertAlmostEqual(significance.two_sided_p(-1.96), 0.05, places=3)

    def test_spearman_ranks_rather_than_fits_a_line(self):
        xs = list(range(20))
        # A perfect but very much not-straight relationship. Rank correlation
        # sees it as perfect; an ordinary correlation would not.
        ys = [x ** 3 for x in xs]
        self.assertAlmostEqual(significance.spearman(xs, ys), 1.0, places=6)

    def test_spearman_handles_an_inverse_relationship(self):
        xs = list(range(20))
        self.assertAlmostEqual(significance.spearman(xs, xs[::-1]), -1.0, places=6)

    def test_spearman_returns_none_for_a_constant_series(self):
        # This is the congestion case: if the number of radios never changes,
        # the honest answer is "cannot tell", not a coefficient.
        self.assertIsNone(significance.spearman([5] * 20, list(range(20))))

    def test_spearman_returns_none_when_there_is_almost_no_data(self):
        self.assertIsNone(significance.spearman([1, 2], [1, 2]))

    def test_a_strong_correlation_with_plenty_of_data_is_significant(self):
        self.assertLess(significance.correlation_p_value(0.8, 100), 0.0001)

    def test_the_same_correlation_from_few_points_is_not(self):
        # Identical effect size, far less evidence. This is the distinction
        # the whole file exists to enforce.
        self.assertGreater(significance.correlation_p_value(0.8, 5), 0.01)

    def test_a_tiny_correlation_is_not_significant_even_with_lots_of_data(self):
        self.assertGreater(significance.correlation_p_value(0.03, 200), 0.01)

    def test_binomial_refuses_when_the_approximation_would_be_unreliable(self):
        # Expecting fewer than 5 successes: the normal approximation does not
        # hold, so it declines rather than returning an authoritative-looking
        # number that is wrong.
        self.assertIsNone(significance.binomial_p_value(2, 20, 0.01))

    def test_binomial_detects_a_clearly_unusual_rate(self):
        # 60 bad out of 100 when 10% was expected.
        self.assertLess(significance.binomial_p_value(60, 100, 0.10), 0.0001)

    def test_binomial_is_unsurprised_by_the_expected_rate(self):
        self.assertGreater(significance.binomial_p_value(10, 100, 0.10), 0.5)

    def test_bonferroni_tightens_with_the_number_of_tests(self):
        self.assertAlmostEqual(significance.bonferroni(0.01, 24), 0.01 / 24)
        self.assertAlmostEqual(significance.bonferroni(0.01, 0), 0.01)

    def test_strength_words_describe_size_not_significance(self):
        self.assertEqual(significance.describe_strength(0.9), "strong")
        self.assertEqual(significance.describe_strength(-0.55), "moderate")
        self.assertEqual(significance.describe_strength(0.35), "weak")
        self.assertEqual(significance.describe_strength(0.05), "very weak")


# ==========================================================================
# Classifying one sample
# ==========================================================================

class TestClassifySample(unittest.TestCase):
    def test_a_healthy_sample_is_not_a_problem(self):
        self.assertIsNone(classify_sample(make_row(0)))

    def test_disconnected(self):
        self.assertIs(classify_sample(make_row(0, status="disconnected")), Problem.DISCONNECTED)

    def test_weak_signal_when_the_local_hop_suffers_and_signal_is_low(self):
        row = make_row(0, signal=20, gateway_ms=180.0)
        self.assertIs(classify_sample(row), Problem.WEAK_SIGNAL)

    def test_local_link_when_the_hop_suffers_but_signal_is_fine(self):
        # Strong signal and a slow router: the radio can hear fine, so the
        # problem is the link or the router, not the distance.
        row = make_row(0, signal=90, gateway_ms=180.0, co_channel=0)
        self.assertIs(classify_sample(row), Problem.LOCAL_LINK)

    def test_congestion_when_the_hop_suffers_on_a_crowded_channel(self):
        row = make_row(0, signal=90, gateway_ms=180.0, co_channel=6)
        self.assertIs(classify_sample(row), Problem.CONGESTION)

    def test_upstream_when_the_router_is_fine_but_the_internet_is_not(self):
        row = make_row(0, gateway_ms=3.0, internet_ms=900.0)
        self.assertIs(classify_sample(row), Problem.UPSTREAM)

    def test_upstream_on_internet_packet_loss(self):
        row = make_row(0, gateway_ms=3.0, internet_ms=None, internet_loss=100.0)
        self.assertIs(classify_sample(row), Problem.UPSTREAM)

    def test_dns_when_packets_are_fine_but_lookups_are_slow(self):
        self.assertIs(classify_sample(make_row(0, dns_ms=800.0)), Problem.DNS)

    def test_dns_when_a_lookup_fails_outright(self):
        row = make_row(0, dns_ms=None, dns_resolved=0)
        self.assertIs(classify_sample(row), Problem.DNS)

    def test_a_slow_router_is_blamed_before_the_isp(self):
        # THE ORDERING TEST. The internet ping travels THROUGH the gateway, so
        # a slow gateway makes the internet look slow too. Checking upstream
        # first would blame the ISP for your own WiFi.
        row = make_row(0, gateway_ms=400.0, internet_ms=900.0, signal=90, co_channel=0)
        self.assertIs(classify_sample(row), Problem.LOCAL_LINK)

    def test_unmeasured_probes_are_not_treated_as_failures(self):
        # NULL means "not attempted", not "zero" and not "lost".
        row = make_row(0)
        row["gateway_loss_percent"] = None
        row["gateway_avg_ms"] = None
        row["internet_loss_percent"] = None
        row["internet_avg_ms"] = None
        self.assertIsNone(classify_sample(row))

    def test_total_gateway_loss_counts_as_bad_even_with_no_timing(self):
        row = make_row(0, gateway_ms=None, gateway_loss=100.0, signal=90, co_channel=0)
        self.assertIs(classify_sample(row), Problem.LOCAL_LINK)


# ==========================================================================
# Events
# ==========================================================================

class TestFindEvents(unittest.TestCase):
    def test_no_events_when_everything_is_healthy(self):
        rows = [make_row(i * 30) for i in range(20)]
        self.assertEqual(find_events(rows), [])

    def test_consecutive_bad_samples_become_one_event(self):
        # Otherwise a ten-minute outage would be reported as twenty problems.
        rows = [make_row(i * 30) for i in range(5)]
        rows += [make_row((5 + i) * 30, status="disconnected") for i in range(6)]
        rows += [make_row((11 + i) * 30) for i in range(5)]

        events = find_events(rows)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].samples, 6)
        self.assertEqual(events[0].category, "disconnected")

    def test_a_gap_in_the_log_splits_an_event(self):
        # A laptop asleep overnight must not become one enormous fault.
        rows = [make_row(0, status="disconnected"), make_row(30, status="disconnected")]
        rows += [make_row(9000, status="disconnected")]   # 2.5 hours later
        self.assertEqual(len(find_events(rows)), 2)

    def test_the_event_takes_its_most_common_cause(self):
        # One odd sample inside a longer outage does not rename the whole.
        rows = [make_row(i * 30, dns_ms=900.0) for i in range(5)]
        rows[2] = make_row(60, status="disconnected")
        events = find_events(rows)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].category, "dns")

    def test_records_the_worst_readings(self):
        rows = [make_row(0, gateway_ms=60.0, signal=90, co_channel=0),
                make_row(30, gateway_ms=250.0, signal=70, co_channel=0)]
        event = find_events(rows)[0]
        self.assertEqual(event.worst["max_gateway_ms"], 250.0)
        self.assertEqual(event.worst["min_signal_percent"], 70)

    def test_a_single_bad_sample_is_not_reported_as_zero_minutes(self):
        # Its span really is zero seconds, but that reads as "nothing
        # happened" rather than "we only caught one reading".
        rows = [make_row(0), make_row(30, dns_ms=900.0), make_row(60)]
        event = find_events(rows)[0]
        self.assertEqual(event.samples, 1)
        self.assertEqual(event.duration_text, "a single sample")

    def test_duration_wording(self):
        self.assertEqual(describe_duration(0, 1), "a single sample")
        self.assertEqual(describe_duration(30, 2), "30 seconds")
        self.assertEqual(describe_duration(600, 21), "10 minutes")
        self.assertEqual(describe_duration(7200, 241), "2.0 hours")


# ==========================================================================
# Blocking
# ==========================================================================

class TestBlockAverage(unittest.TestCase):
    def test_averages_within_a_block(self):
        rows = [make_row(i * 30, gateway_ms=float(i)) for i in range(10)]
        blocks = block_average(rows, ["gateway_avg_ms"], seconds=BLOCK_SECONDS)
        self.assertEqual(len(blocks), 1)
        self.assertAlmostEqual(blocks[0]["gateway_avg_ms"], 4.5)

    def test_skips_blocks_with_too_few_samples(self):
        # One reading is not an average.
        rows = [make_row(0), make_row(30)]
        self.assertEqual(block_average(rows, ["gateway_avg_ms"]), [])

    def test_reduces_the_sample_count_substantially(self):
        # This is the whole point: 600 readings 30 seconds apart are not 600
        # independent facts, and treating them as such would make almost
        # anything look significant.
        rows = [make_row(i * 30) for i in range(600)]
        blocks = block_average(rows, ["gateway_avg_ms"])
        self.assertLess(len(blocks), len(rows) / 5)


# ==========================================================================
# THE IMPORTANT ONES: it must not invent patterns
# ==========================================================================

class TestDoesNotInventPatterns(unittest.TestCase):
    """Feed the analysis noise and check that it stays quiet.

    Random data contains no time-of-day pattern and no relationship between
    signal and latency, by construction. Any "finding" here is a false one.
    Several seeds are tried because a single lucky seed proves nothing.
    """

    SEEDS = range(12)

    def noisy_rows(self, seed: int, count: int = 2000, interval: int = 60):
        rng = random.Random(seed)
        rows = []
        for i in range(count):
            # Everything drawn independently: no trend, no daily cycle, no
            # link between any two measurements.
            bad = rng.random() < 0.10
            rows.append(make_row(
                i * interval,
                signal=rng.randint(35, 95),
                gateway_ms=rng.uniform(80.0, 300.0) if bad else rng.uniform(1.0, 8.0),
                internet_ms=rng.uniform(40.0, 70.0),
                dns_ms=rng.uniform(5.0, 60.0),
                co_channel=rng.randint(0, 5),
            ))
        return rows

    def test_the_noise_fixture_really_does_reach_the_statistics(self):
        # Guards the tests below from passing for the wrong reason. If the
        # fixture were too small, every one of them would "pass" by saying
        # "not enough data" and would prove nothing at all.
        result = analyse(self.noisy_rows(0))
        self.assertGreater(result["blocks_analysed"], 100)
        self.assertGreaterEqual(result["coverage"]["span_hours"], 24)
        self.assertEqual(finding_for(result, "time_of_day")["evidence"]["hours_tested"], 24)

    def test_finds_no_time_of_day_pattern_in_noise(self):
        for seed in self.SEEDS:
            with self.subTest(seed=seed):
                finding = finding_for(analyse(self.noisy_rows(seed)), "time_of_day")
                # NONE specifically, not merely "not SUPPORTED": every hour
                # was actually tested and none of them stood out.
                self.assertEqual(
                    finding["confidence"], Confidence.NONE,
                    f"invented a time-of-day pattern in random data: {finding['headline']}")

    def test_finds_no_signal_latency_link_in_noise(self):
        for seed in self.SEEDS:
            with self.subTest(seed=seed):
                finding = finding_for(analyse(self.noisy_rows(seed)), "signal_latency")
                self.assertIn(
                    finding["confidence"], (Confidence.NONE, Confidence.INSUFFICIENT),
                    f"invented a correlation in random data: {finding['headline']}")

    def test_finds_no_congestion_link_in_noise(self):
        for seed in self.SEEDS:
            with self.subTest(seed=seed):
                finding = finding_for(analyse(self.noisy_rows(seed)), "congestion")
                self.assertIn(
                    finding["confidence"], (Confidence.NONE, Confidence.INSUFFICIENT),
                    f"invented a congestion effect in random data: {finding['headline']}")

    def test_says_nothing_at_all_from_a_handful_of_samples(self):
        # Ten samples cannot support any claim about anything.
        result = analyse([make_row(i * 30) for i in range(10)])
        for topic in ("time_of_day", "signal_latency", "congestion"):
            finding = finding_for(result, topic)
            self.assertEqual(finding["confidence"], Confidence.INSUFFICIENT, topic)

    def test_distinguishes_no_pattern_from_not_enough_data(self):
        # The distinction that a tool saying "no problems detected" for both
        # would destroy.
        plenty = finding_for(analyse(self.noisy_rows(0)), "signal_latency")
        scarce = finding_for(analyse(self.noisy_rows(0, count=20)), "signal_latency")

        self.assertEqual(plenty["confidence"], Confidence.NONE)          # we looked
        self.assertEqual(scarce["confidence"], Confidence.INSUFFICIENT)  # we could not
        self.assertIn("independent", plenty["headline"].lower())
        self.assertIn("not enough", scarce["headline"].lower())

    def test_constant_congestion_is_reported_as_untestable_not_as_zero(self):
        # The realistic case: the neighbours never move channel. A tool that
        # reported a correlation here would be inventing one.
        rows = [make_row(i * 60, co_channel=4, gateway_ms=float(i % 17))
                for i in range(2000)]
        finding = finding_for(analyse(rows), "congestion")
        self.assertEqual(finding["confidence"], Confidence.INSUFFICIENT)
        self.assertIn("barely changed", finding["headline"])


# ==========================================================================
# ...but it must still find patterns that ARE there
# ==========================================================================

class TestFindsRealPatterns(unittest.TestCase):
    """The other half. A test suite that only checks for silence would pass
    with an analysis that never says anything at all."""

    def test_detects_an_injected_time_of_day_cluster(self):
        rng = random.Random(7)
        rows = []
        for i in range(4000):                      # about 2.8 days at 60s
            row = make_row(i * 60)
            hour = local_hour(row["sampled_at"])
            evening = 19 <= hour <= 21
            if rng.random() < (0.75 if evening else 0.02):
                row["gateway_avg_ms"] = rng.uniform(120.0, 400.0)
            rows.append(row)

        finding = finding_for(analyse(rows), "time_of_day")
        self.assertEqual(finding["confidence"], Confidence.SUPPORTED)
        flagged = {entry["hour"] for entry in finding["evidence"]["hours"]}
        self.assertTrue(flagged & {19, 20, 21}, f"missed the evening cluster: {flagged}")

    def test_detects_an_injected_signal_latency_relationship(self):
        rng = random.Random(3)
        rows = []
        for i in range(3000):
            signal = rng.randint(20, 95)
            # Latency driven by signal, plus noise: weaker signal, slower hop.
            gateway = max(1.0, (100 - signal) * 1.5 + rng.uniform(-8, 8))
            rows.append(make_row(i * 30, signal=signal, gateway_ms=gateway))

        finding = finding_for(analyse(rows), "signal_latency")
        self.assertEqual(finding["confidence"], Confidence.SUPPORTED)
        self.assertLess(finding["evidence"]["correlation"], -0.5)
        self.assertIn("weaker signal", finding["headline"])

    def test_detects_an_injected_congestion_relationship(self):
        rng = random.Random(11)
        rows = []
        for i in range(3000):
            crowd = rng.randint(0, 8)
            gateway = 2.0 + crowd * 6.0 + rng.uniform(-4, 4)
            rows.append(make_row(i * 30, gateway_ms=max(1.0, gateway), co_channel=crowd))

        finding = finding_for(analyse(rows), "congestion")
        self.assertEqual(finding["confidence"], Confidence.SUPPORTED)
        self.assertGreater(finding["evidence"]["correlation"], 0.5)

    def test_reports_a_clean_network_as_no_problems_not_as_no_data(self):
        rows = [make_row(i * 30) for i in range(500)]
        finding = finding_for(analyse(rows), "events")
        self.assertEqual(finding["confidence"], Confidence.NONE)
        self.assertIn("No problems detected", finding["headline"])

    def test_summarises_events_by_cause(self):
        rows = [make_row(i * 30) for i in range(100)]
        for i in range(10, 14):
            rows[i] = make_row(i * 30, dns_ms=900.0)
        for i in range(50, 54):
            rows[i] = make_row(i * 30, status="disconnected")

        finding = finding_for(analyse(rows), "events")
        self.assertEqual(finding["confidence"], Confidence.SUPPORTED)
        self.assertEqual(finding["evidence"]["events"], 2)
        self.assertIn("slow DNS lookups", finding["detail"])

    def test_baseline_excludes_cached_dns_lookups(self):
        # A cached lookup is served from memory and measures nothing about
        # the network, so including it would drag the typical figure toward
        # zero and hide genuinely slow DNS.
        rows = [make_row(i * 30, dns_ms=0.3, dns_cached=1) for i in range(50)]
        rows += [make_row((50 + i) * 30, dns_ms=120.0, dns_cached=0) for i in range(50)]

        finding = finding_for(analyse(rows), "baseline")
        self.assertEqual(finding["evidence"]["median_uncached_dns_ms"], 120.0)


class TestAnalyseShape(unittest.TestCase):
    def test_empty_input_is_safe(self):
        result = analyse([])
        self.assertEqual(result["coverage"]["samples"], 0)
        self.assertEqual(result["events"], [])
        self.assertTrue(all(f["confidence"] == Confidence.INSUFFICIENT
                            for f in result["findings"]))

    def test_rows_out_of_order_are_sorted(self):
        rows = [make_row(300), make_row(0), make_row(150)]
        self.assertEqual(analyse(rows)["coverage"]["first"], to_iso(START))

    def test_events_come_back_newest_first(self):
        rows = [make_row(i * 30) for i in range(60)]
        rows[5] = make_row(150, status="disconnected")
        rows[40] = make_row(1200, status="disconnected")

        events = analyse(rows)["events"]
        self.assertEqual(len(events), 2)
        self.assertGreater(events[0]["started_at"], events[1]["started_at"])

    def test_every_finding_carries_a_headline_and_a_confidence(self):
        result = analyse([make_row(i * 30) for i in range(50)])
        for finding in result["findings"]:
            self.assertTrue(finding["headline"])
            self.assertTrue(finding["detail"])
            self.assertIn(finding["confidence"], list(Confidence))


if __name__ == "__main__":
    unittest.main()
