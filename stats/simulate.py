"""Part 2 statistics: exact p95 batch latencies and a Monte Carlo check (see STATISTICS.md).

Model, all times in ms: each original takes T ~ Uniform(50, 400). At 200 ms, every original
still running (T > 200) gets one duplicate, which takes D ~ Uniform(50, 400) from its own
start. A request completes at C = T if T <= 200, else min(T, 200 + D). The GPU starts when
every request has completed and takes 1000 ms, so batch latency is max_i C_i + 1000.

Run from the repo root:
    .venv/bin/python stats/simulate.py --batches 100000 --seed 2026
"""

from __future__ import annotations

import argparse
import math
import time
from fractions import Fraction

import numpy as np

LOW, HIGH = 50, 400  # preprocessing time bounds, ms
SPAN = HIGH - LOW
DUPLICATE_AT = 200  # ms
GPU_MS = 1000
P = 0.95
Z = 1.959963984540054  # standard normal 0.975 quantile, for two-sided 95% intervals
SIZES = (100, 10_000)
CHUNK_REQUESTS = 1_000_000  # requests simulated at once; keeps peak memory under 100 MB


def survival(t: float, duplicates: bool) -> float:
    """P(C > t) for one request, for LOW <= t <= HIGH."""
    s = (HIGH - t) / SPAN
    if duplicates and t >= DUPLICATE_AT + LOW:
        # From 250 ms on, the request is still running exactly when both copies are.
        s *= (DUPLICATE_AT + HIGH - t) / SPAN
    return s


def exact_p95(n: int, duplicates: bool) -> float:
    """Batch p95 in ms: solve P(max C <= t) = (1 - S(t))^n = 0.95 for t by bisection."""
    target = -math.expm1(math.log(P) / n)  # 1 - 0.95^(1/n) without cancellation
    lo, hi = float(LOW), float(HIGH)
    for _ in range(100):
        mid = (lo + hi) / 2
        if survival(mid, duplicates) > target:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2 + GPU_MS


def exact_probabilities() -> tuple[Fraction, Fraction, Fraction]:
    """P(duplicated), P(duplicate first), and P(duplicate first | duplicated), exactly.

    The duplicate finishes first when 200 + D < T, which needs T > 250:
    integral from 250 to 400 of P(D < t - 200) dt/350 = integral of (t - 250)/350^2 dt
    = 150^2 / (2 * 350^2).
    """
    duplicated = Fraction(HIGH - DUPLICATE_AT, SPAN)
    duplicate_first = Fraction((HIGH - DUPLICATE_AT - LOW) ** 2, 2 * SPAN**2)
    return duplicated, duplicate_first, duplicate_first / duplicated


def simulate(
    n: int, batches: int, rng: np.random.Generator
) -> tuple[np.ndarray, np.ndarray, int, int]:
    """Per-batch latencies without and with duplicates, from the same original times."""
    latency_no_dup = np.empty(batches)
    latency_dup = np.empty(batches)
    duplicated = duplicate_first = 0
    per_chunk = max(1, CHUNK_REQUESTS // n)
    for start in range(0, batches, per_chunk):
        k = min(per_chunk, batches - start)
        t = rng.uniform(LOW, HIGH, size=(k, n))
        d = rng.uniform(LOW, HIGH, size=(k, n))
        gets_duplicate = t > DUPLICATE_AT
        duplicate_done = DUPLICATE_AT + d
        c = np.where(gets_duplicate, np.minimum(t, duplicate_done), t)
        latency_no_dup[start : start + k] = t.max(axis=1) + GPU_MS
        latency_dup[start : start + k] = c.max(axis=1) + GPU_MS
        duplicated += np.count_nonzero(gets_duplicate)
        duplicate_first += np.count_nonzero(gets_duplicate & (duplicate_done < t))
    return latency_no_dup, latency_dup, duplicated, duplicate_first


def quantile_ci(samples: np.ndarray) -> tuple[float, float, float]:
    """Sample p95 and a distribution-free 95% interval from order statistics.

    The number K of samples at or below the true p95 is Binomial(B, 0.95). With
    h = 1.96 * sqrt(B * 0.95 * 0.05), the order statistics at ranks floor(0.95B - h) and
    ceil(0.95B + h) + 1 contain the true p95 exactly when floor(0.95B - h) <= K <= ceil(0.95B + h),
    which has probability slightly above 95%.
    """
    x = np.sort(samples)
    b = len(x)
    half = Z * math.sqrt(b * P * (1 - P))
    point = x[math.ceil(b * P) - 1]
    lo = x[max(math.floor(b * P - half), 1) - 1]
    hi = x[min(math.ceil(b * P + half) + 1, b) - 1]
    return float(point), float(lo), float(hi)


def proportion_ci(hits: int, total: int) -> tuple[float, float, float]:
    """Share and its normal-approximation 95% interval."""
    p = hits / total
    half = Z * math.sqrt(p * (1 - p) / total)
    return p, p - half, p + half


def print_row(label: str, estimate: str, ci: str, exact: str, note: str = "") -> None:
    print(f"    {label:<16}{estimate:>12}  {ci:<28}{exact:>12}{note}")


def print_closed_form() -> None:
    print("Closed form")
    print(f"  {'n':>7}  {'p95 no dup, ms':>14}  {'p95 dup, ms':>12}  {'gain, ms':>9}")
    for n in (1, 10, 100, 1_000, 10_000):
        no_dup, dup = exact_p95(n, False), exact_p95(n, True)
        print(f"  {n:>7,}  {no_dup:>14.6f}  {dup:>12.6f}  {no_dup - dup:>9.6f}")
    duplicated, duplicate_first, conditional = exact_probabilities()
    rows = [
        ("got a duplicate", duplicated, "all originals"),
        ("duplicate first", duplicate_first, "all originals"),
        ("duplicate first", conditional, "originals with a duplicate"),
    ]
    for label, p, denominator in rows:
        print(f"  {label:<16}{str(p):>5} = {float(p):>7.3%} of {denominator}")


def print_simulation(n: int, batches: int, rng: np.random.Generator) -> None:
    latency_no_dup, latency_dup, duplicated, duplicate_first = simulate(n, batches, rng)
    originals = n * batches
    print(f"  n = {n:,}: {batches:,} batches, {originals:,} originals")
    print_row("", "estimate", "95% CI", "exact")
    inside = []
    p95s = []
    for label, samples, duplicates in (
        ("p95 no dup, ms", latency_no_dup, False),
        ("p95 dup, ms", latency_dup, True),
    ):
        point, lo, hi = quantile_ci(samples)
        exact = exact_p95(n, duplicates)
        inside.append(lo <= exact <= hi)
        p95s.append((point, lo, hi, exact))
        print_row(label, f"{point:.6f}", f"[{lo:.6f}, {hi:.6f}]", f"{exact:.6f}")
    (p0, lo0, hi0, exact0), (p1, lo1, hi1, exact1) = p95s
    gain_range = f"[{lo0 - hi1:.6f}, {hi0 - lo1:.6f}]*"
    print_row("gain, ms", f"{p0 - p1:.6f}", gain_range, f"{exact0 - exact1:.6f}")

    exact_duplicated, exact_first, exact_conditional = exact_probabilities()
    rows = [
        ("got a duplicate", duplicated, originals, exact_duplicated, "originals"),
        ("duplicate first", duplicate_first, originals, exact_first, "originals"),
        ("duplicate first", duplicate_first, duplicated, exact_conditional, "originals with a duplicate"),
    ]
    for label, hits, total, exact, denominator in rows:
        share, lo, hi = proportion_ci(hits, total)
        inside.append(lo <= exact <= hi)
        print_row(
            label,
            f"{share:.4%}",
            f"[{lo:.4%}, {hi:.4%}]",
            f"{float(exact):.4%}",
            f"  of {total:,} {denominator}",
        )
    print("    * holds whenever both p95 CIs hold, so with probability at least 90%")
    print(f"    exact p95s and shares inside their 95% CIs: {'yes' if all(inside) else 'NO'}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--batches", type=int, default=100_000, help="simulated batches per size")
    parser.add_argument("--seed", type=int, default=2026)
    args = parser.parse_args()

    started = time.perf_counter()
    print_closed_form()
    print(f"Simulation, seed {args.seed}")
    rng = np.random.default_rng(args.seed)
    for n in SIZES:
        print_simulation(n, args.batches, rng)
    print(f"Run time {time.perf_counter() - started:.1f} s")


if __name__ == "__main__":
    main()
