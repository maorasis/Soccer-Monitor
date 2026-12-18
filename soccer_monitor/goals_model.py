"""The maths of the Under probability model (pure functions, no network, no database, no dependencies).

Layer 1, the scoring rate. The pre-game expected total is turned into a goals-per-minute rate and given a
Gamma prior of strength `a` (a is the shape; the prior acts like `a` goals seen in `b` minutes, with
b = a / (prior_total / 90)). After G goals in t minutes the posterior mean rate is (a + G) / (b + t).

Layer 2, the remaining goals. They follow a negative binomial with mean mu = rate * minutes left and
dispersion r (a small r means fatter tails). The Poisson distribution is the r -> infinity limit and is
computed as a benchmark.

The Under line L (for example 4.5) wins when the final total is at most floor(L), so with G goals already
scored it wins when at most floor(L) - G more arrive.
"""
import math

PRIOR_MINUTES = 90.0  # the pre-game total is for 90 minutes; the rate is per minute of that


def prior_rate_parameter(prior_total: float, a: float) -> float:
    """b of the Gamma prior: a / (goals per minute expected before the game)."""
    return a / (prior_total / PRIOR_MINUTES)


def posterior_rate(prior_total: float, goals: int, minute: float, a: float) -> float:
    """Posterior mean of the goals-per-minute rate after `goals` goals in `minute` minutes."""
    return (a + goals) / (prior_rate_parameter(prior_total, a) + minute)


def remaining_mean(prior_total: float, goals: int, minute: float, a: float, total_minutes: float) -> float:
    """Expected goals still to come: the posterior rate times the minutes left (stoppage time included)."""
    left = max(total_minutes - minute, 0.0)
    return posterior_rate(prior_total, goals, minute, a) * left


def poisson_cdf(k: int, mean: float) -> float:
    """P(X <= k) for a Poisson variable."""
    if k < 0:
        return 0.0
    if mean <= 0:
        return 1.0
    term = math.exp(-mean)
    total = term
    for i in range(1, k + 1):
        term *= mean / i
        total += term
    return min(total, 1.0)


def nbinom_pmf(k: int, mean: float, r: float) -> float:
    """P(X = k) for a negative binomial with the given mean and dispersion r (variance mean + mean^2 / r)."""
    if k < 0:
        return 0.0
    if mean <= 0:
        return 1.0 if k == 0 else 0.0
    # log(p) and log(1 - p) with p = r / (r + mean), written so that a tiny mean (the last instant of the
    # match) cannot round p up to exactly 1 and break log(1 - p).
    log_p = math.log(r) - math.log(r + mean)
    log_q = math.log(mean) - math.log(r + mean)
    log_pmf = (math.lgamma(k + r) - math.lgamma(r) - math.lgamma(k + 1) + r * log_p + k * log_q)
    return math.exp(log_pmf)


def nbinom_cdf(k: int, mean: float, r: float) -> float:
    """P(X <= k) for a negative binomial with the given mean and dispersion r."""
    if k < 0:
        return 0.0
    if mean <= 0:
        return 1.0
    return min(sum(nbinom_pmf(i, mean, r) for i in range(k + 1)), 1.0)


def under_probability(line: float, goals: int, mean: float, r: float | None) -> float:
    """Fair probability that the Under of `line` wins; r=None means Poisson. Goals above the line give 0."""
    allowed = math.floor(line) - goals
    if allowed < 0:
        return 0.0
    return poisson_cdf(allowed, mean) if r is None else nbinom_cdf(allowed, mean, r)


def nbinom_log_likelihood(remaining: int, mean: float, r: float | None) -> float:
    """Log-probability of `remaining` goals; r=None means Poisson."""
    if r is None:
        if mean <= 0:
            return 0.0 if remaining == 0 else -math.inf
        return remaining * math.log(mean) - mean - math.lgamma(remaining + 1)
    pmf = nbinom_pmf(remaining, mean, r)
    return math.log(pmf) if pmf > 0 else -math.inf


def expected_total_from_unders(unders: list) -> float:
    """Expected final total from the Under prices of the lines 0.5, 1.5, ... 8.5 (in that order).

    P(total >= n) = 1 - Under(n - 0.5) and the mean of a count is the sum of P(total >= n) over n >= 1.
    A stale price can break the order (P(total <= line) never falls as the line grows), so it is repaired
    first. The tail above 8.5 goals is ignored (a few hundredths of a goal) and the prices carry a small margin.
    """
    ordered = list(unders)
    for index in range(1, len(ordered)):
        ordered[index] = max(ordered[index], ordered[index - 1])
    return sum(1 - price for price in ordered)
