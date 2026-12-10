"""Confidence intervals for a count of successes in a number of trials."""

import math


def wilson(k, n, z=1.96):
    if n == 0:
        return (None, None)
    p = k / n
    centre, spread = p + z * z / (2 * n), z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    return ((centre - spread) / (1 + z * z / n), (centre + spread) / (1 + z * z / n))
