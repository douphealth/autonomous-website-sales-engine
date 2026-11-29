"""Small, dependency-free statistics used for calibrated claims."""
from __future__ import annotations

import math


def wilson(successes: int, n: int, z: float = 1.96) -> tuple[float, float]:
    if n <= 0:
        return 0.0, 1.0
    p = successes / n
    denom = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return max(0.0, centre - half), min(1.0, centre + half)


def mcnemar_p(b: int, c: int) -> float:
    """Exact two-sided McNemar test on discordant pairs (b: only A right, c: only B right)."""
    n = b + c
    if n == 0:
        return 1.0
    k = min(b, c)
    tail = sum(math.comb(n, i) for i in range(0, k + 1)) / 2 ** n
    return min(1.0, 2 * tail)


def beta_mean_interval(successes: float, failures: float, prior_a: float = 1, prior_b: float = 1,
                       z: float = 1.96) -> tuple[float, float, float]:
    a, b = successes + prior_a, failures + prior_b
    mean = a / (a + b)
    var = a * b / ((a + b) ** 2 * (a + b + 1))
    sd = math.sqrt(var)
    return mean, max(0.0, mean - z * sd), min(1.0, mean + z * sd)


def residual_probability(prior: float, recall: float) -> float:
    """P(has website | every strategy missed it) given prior P(has website) and joint recall."""
    prior = min(max(prior, 0.0), 1.0)
    recall = min(max(recall, 0.0), 1.0)
    denom = 1 - prior * recall
    return 0.0 if denom <= 0 else prior * (1 - recall) / denom
