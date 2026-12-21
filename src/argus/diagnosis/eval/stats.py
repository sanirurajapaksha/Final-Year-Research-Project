"""The statistics an M2 experiment table needs, in plain Python (no new dependency).

- wilson: a pass rate's 95% interval. With few problems it stays honest where rate +/- 2 s.e. breaks.
- mcnemar: are two versions of M2 really different on the same problems? Only the problems where one
  passed and the other failed count; the exact two-sided binomial test, no large-sample shortcut.
- bootstrap_mean: a 95% interval for a mean difference, from resampling the problems with a fixed
  seed, so the same results always give the same interval.
"""

import math
import random

Z95 = 1.959963984540054  # the 97.5th percentile of the standard normal
SEED = 20261221  # fixed: the same results must give the same intervals
RESAMPLES = 10_000


def wilson(passes: int, n: int) -> tuple[float, float] | None:
    """The 95% Wilson score interval for passes out of n. None when nothing was evaluated."""
    if n <= 0:
        return None
    p = passes / n
    z2 = Z95 * Z95
    centre = (p + z2 / (2 * n)) / (1 + z2 / n)
    half = Z95 * math.sqrt(p * (1 - p) / n + z2 / (4 * n * n)) / (1 + z2 / n)
    return max(0.0, centre - half), min(1.0, centre + half)  # the clamp only catches float error


def mcnemar(only_a: int, only_b: int) -> float:
    """Exact two-sided McNemar p-value: only_a problems passed only under A, only_b only under B.

    1.0 when no problem split the two, so "no difference seen" never looks significant.
    """
    n = only_a + only_b
    tail = sum(math.comb(n, i) for i in range(min(only_a, only_b) + 1)) / 2**n
    return min(1.0, 2 * tail)


def bootstrap_mean(
    values: list[float], resamples: int = RESAMPLES, seed: int = SEED
) -> tuple[float, float] | None:
    """The 95% percentile bootstrap interval of the mean of values. None when there are none."""
    if not values:
        return None
    rng = random.Random(seed)
    n = len(values)
    means = sorted(sum(rng.choice(values) for _ in range(n)) / n for _ in range(resamples))
    return means[int(0.025 * resamples)], means[min(resamples - 1, int(0.975 * resamples))]
