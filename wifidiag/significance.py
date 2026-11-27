"""Is this pattern real, or is it noise?

Phase 5 exists to find patterns, and the easy way to do that is to find them
whether or not they are there. Every number in analysis.py passes through
this file first, so that "there is a pattern" is a claim the data has to earn.

There is no scipy here. These are the two tests the analysis needs, built out
of `math` and `statistics`:

    correlation_p_value   does this relationship differ from no relationship?
    binomial_p_value      is this hour worse than the overall rate?

A p-value answers one narrow question: IF there were no real effect, how
often would chance alone produce a result at least this strong? Small means
"chance alone rarely does this". It does NOT mean the effect is large or that
it matters -- which is why analysis.py reports the effect size alongside, and
why a tiny correlation is called weak no matter how many samples support it.
"""

import math
import statistics

# The bar a p-value must clear. 0.01 rather than the customary 0.05 because
# this tool runs many tests over the same data, and the more questions you
# ask, the more often chance answers yes to one of them.
ALPHA = 0.01


def normal_cdf(z: float) -> float:
    """Probability that a standard normal draw is below z.

    math.erf is the error function, which is this curve in a different
    costume; the identity below converts one into the other. It is the whole
    reason no statistics library is needed here.
    """
    return 0.5 * (1.0 + math.erf(z / math.sqrt(2.0)))


def two_sided_p(z: float) -> float:
    """Probability of a result at least this far from zero, in either direction."""
    return 2.0 * (1.0 - normal_cdf(abs(z)))


def spearman(xs: list[float], ys: list[float]) -> float | None:
    """Rank correlation between two series, or None if it cannot be computed.

    RANK correlation, not the ordinary kind, because it asks "when one goes
    up, does the other tend to go up?" rather than "do they move in a
    straight line?". Network data is full of outliers -- one 2000 ms sample
    among a hundred 3 ms ones would dominate an ordinary correlation and
    barely move this one.

    Returns None rather than raising when a series never changes. That is not
    a failure, it is an answer: if the number of radios on your channel was 6
    all week, its relationship to anything else is untestable, and the honest
    output is "cannot tell", not a coefficient.
    """
    if len(xs) != len(ys) or len(xs) < 3:
        return None
    try:
        return statistics.correlation(xs, ys, method="ranked")
    except statistics.StatisticsError:
        # Raised when one of the inputs is constant.
        return None


def correlation_p_value(r: float, n: int) -> float | None:
    """How surprising is a correlation of r, from n independent observations?

    Uses the Fisher transformation: atanh(r) is approximately normal with a
    standard error that depends only on n, which turns "how likely is this
    correlation" into "how many standard deviations out is this", and that we
    can answer with normal_cdf. The 1.06 factor is the standard adjustment
    for rank correlation.

    THE BIG CAVEAT, and analysis.py repeats it to the user rather than hiding
    it here: this assumes the observations are INDEPENDENT. Samples taken 30
    seconds apart are not -- if the WiFi is bad now it is probably still bad
    in 30 seconds. Treating 2,000 such samples as 2,000 independent
    observations would make almost anything look significant. analysis.py
    averages into time blocks before calling this, which spreads the
    observations out and makes the assumption less wrong. Less wrong is not
    the same as right, so the findings say so out loud.
    """
    if n < 4 or abs(r) >= 1.0:
        return None
    z = math.atanh(r) * math.sqrt((n - 3) / 1.06)
    return two_sided_p(z)


def binomial_p_value(successes: int, trials: int, expected_rate: float) -> float | None:
    """Is `successes` out of `trials` different from the expected rate?

    Used for "are bad samples unusually common during this hour of the day?",
    where the expected rate is how often samples are bad across the whole
    dataset.

    Returns None when the normal approximation does not hold. The usual rule
    is that both the expected number of successes and of failures should be
    at least 5; below that the approximation is unreliable and the honest
    answer is "not enough data for this hour" rather than a number that looks
    authoritative and is not.
    """
    if trials <= 0 or not 0.0 < expected_rate < 1.0:
        return None

    expected = trials * expected_rate
    if expected < 5 or trials - expected < 5:
        return None

    spread = math.sqrt(trials * expected_rate * (1 - expected_rate))
    if spread == 0:
        return None

    # The continuity correction (the 0.5) compensates for approximating a
    # count, which comes in whole numbers, with a smooth curve. Without it
    # the p-value comes out slightly too small -- in the direction of
    # claiming an effect.
    distance = abs(successes - expected) - 0.5
    if distance <= 0:
        return 1.0
    return two_sided_p(distance / spread)


def bonferroni(alpha: float, tests: int) -> float:
    """Tighten the threshold when several questions are asked of one dataset.

    Ask 24 independent questions at a 1-in-100 threshold and you should
    expect roughly a quarter of a false answer; ask enough and a false one is
    near certain. This is why a tool that checks every hour of the day for
    unusual behaviour will "discover" a bad hour in perfectly random data
    unless it corrects for how many times it looked.

    Dividing the threshold by the number of tests is the bluntest correction
    there is, and deliberately so: it errs toward saying nothing.
    """
    return alpha / max(tests, 1)


def describe_strength(r: float) -> str:
    """Plain words for a correlation coefficient.

    Significance and strength are different things and get confused
    constantly. With enough data a correlation of 0.05 can be highly
    significant and still mean the two things are, for practical purposes,
    unrelated. These words describe the SIZE; the p-value decides whether we
    mention it at all.
    """
    size = abs(r)
    if size >= 0.7:
        return "strong"
    if size >= 0.5:
        return "moderate"
    if size >= 0.3:
        return "weak"
    return "very weak"
