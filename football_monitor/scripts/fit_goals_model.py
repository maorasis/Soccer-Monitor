"""Fit the Under probability model on the per-match table (offline research tool; step 2 of the build prompt).

Input: the table of build_match_dataset.py (only rows with keep=true are used). Steps, all reported:
  1. r by maximum likelihood on the remaining goals at several minutes of every match, with a bootstrap
     interval over matches;
  2. a by log loss in a minute-by-minute replay (every minute 0..89, every Under line still alive), for a
     fixed grid of candidate values decided before looking at any result;
  3. Poisson against negative binomial on held-out games: fitted on the older 70% of the matches by kickoff,
     tested on the newer 30% (never a random split);
  4. a pooled model against each league (a league gets its own parameters only with at least 300 matches).

    python fit_goals_model.py --matches matches.json [--out fit.json]
"""
import argparse
import json
import math
import random
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from goals_model import nbinom_log_likelihood, nbinom_pmf, poisson_cdf, remaining_mean  # noqa: E402

TOTAL_MINUTES = 93.0
A_GRID = (2, 4, 6, 8, 12, 16, 24, 32, 64, 128, 256, 1000)  # 128+ added after the first run put the best a at the old edge (64)
R_GRID = tuple(round(1.0 + 0.5 * i, 2) for i in range(0, 59)) + (40.0, 60.0, 100.0)  # 1.0 .. 30.0, then a few large
LINES = tuple(n + 0.5 for n in range(1, 9))  # 1.5 ... 8.5
CHECKPOINTS = (0, 15, 30, 45, 60, 75)  # minutes at which the remaining goals are scored for the r fit
MIN_LEAGUE_MATCHES = 300
BOOTSTRAPS = 300
EPS = 1e-12


def goals_at(row: dict, minute: float) -> int:
    """Goals scored by the minute (each goal is dated by the latest moment it can have happened)."""
    return sum(1 for stamp in row["goal_times_min"] if stamp <= minute)


def r_loglik_by_match(rows: list, a: float) -> list:
    """For each match, the log-likelihood of its remaining goals at the checkpoints, for every r in R_GRID
    (the last column is the Poisson limit)."""
    result = []
    for row in rows:
        sums = [0.0] * (len(R_GRID) + 1)
        for minute in CHECKPOINTS:
            goals = goals_at(row, minute)
            remaining = row["final_total"] - goals
            mean = remaining_mean(row["pregame_total"], goals, minute, a, TOTAL_MINUTES)
            for index, r in enumerate(R_GRID):
                sums[index] += nbinom_log_likelihood(remaining, mean, r)
            sums[-1] += nbinom_log_likelihood(remaining, mean, None)
        result.append(sums)
    return result


def best_r(columns: list) -> tuple[float | None, list]:
    """Total log-likelihood per r over the matches in `columns`; the maximising r (None = Poisson)."""
    totals = [sum(match[i] for match in columns) for i in range(len(R_GRID) + 1)]
    best = max(range(len(totals)), key=lambda i: totals[i])
    return (R_GRID[best] if best < len(R_GRID) else None), totals


def bootstrap_r(columns: list, seed: int = 7) -> tuple[float, float]:
    """5th and 95th percentile of the fitted r over resamples of the matches (Poisson counts as 1000)."""
    rng = random.Random(seed)
    fitted = []
    for _ in range(BOOTSTRAPS):
        sample = [columns[rng.randrange(len(columns))] for _ in columns]
        r, _ = best_r(sample)
        fitted.append(1000.0 if r is None else r)
    fitted.sort()
    return fitted[int(0.05 * len(fitted))], fitted[int(0.95 * len(fitted)) - 1]


def replay_scores(rows: list, a: float, r: float | None) -> tuple[float, float, int]:
    """Mean log loss and Brier score of the Under probability over every (match, minute, alive line)."""
    log_loss = brier = 0.0
    count = 0
    for row in rows:
        final = row["final_total"]
        for minute in range(0, 90):
            goals = goals_at(row, minute)
            mean = remaining_mean(row["pregame_total"], goals, minute, a, TOTAL_MINUTES)
            if r is None:
                cdf = [poisson_cdf(k, mean) for k in range(9)]
            else:
                cdf, running = [], 0.0
                for k in range(9):
                    running += nbinom_pmf(k, mean, r)
                    cdf.append(min(running, 1.0))
            for line in LINES:
                allowed = math.floor(line) - goals
                if allowed < 0:
                    continue  # the Under has already lost: nothing to forecast
                p = min(max(cdf[allowed], EPS), 1 - EPS)
                won = 1.0 if final <= math.floor(line) else 0.0
                log_loss -= math.log(p) if won else math.log(1 - p)
                brier += (p - won) ** 2
                count += 1
    return log_loss / count, brier / count, count


def fmt_r(r) -> str:
    return "Poisson" if r is None else f"{r:g}"


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--matches", required=True)
    parser.add_argument("--out")
    args = parser.parse_args()
    rows = [row for row in json.load(open(args.matches, encoding="utf-8")) if row["keep"]]
    rows.sort(key=lambda row: row["kickoff"])
    cut = int(len(rows) * 0.7)
    train, test = rows[:cut], rows[cut:]
    print(f"matches used: {len(rows)}; train {len(train)} ({train[0]['kickoff'][:10]} .. {train[-1]['kickoff'][:10]}), "
          f"test {len(test)} ({test[0]['kickoff'][:10]} .. {test[-1]['kickoff'][:10]})")
    resolution = sum(1 for row in rows if row["bucket_seconds"] and row["bucket_seconds"] > 60)
    print(f"goal times at 5-minute resolution in {resolution} of {len(rows)} matches (each goal is dated by the latest "
          f"minute it can have happened)\n")

    report = {"a_grid": {}}
    print("1+2. For each prior strength a: r by maximum likelihood on the train matches, then the replay log loss on train")
    print(f"{'a':>5} {'r (MLE)':>9} {'train log loss':>15} {'train Brier':>12}")
    fits = {}
    for a in A_GRID:
        columns = r_loglik_by_match(train, a)
        r, _ = best_r(columns)
        loss, brier, _ = replay_scores(train, a, r)
        fits[a] = (r, loss, brier, columns)
        report["a_grid"][a] = {"r": r, "train_log_loss": loss, "train_brier": brier}
        print(f"{a:>5} {fmt_r(r):>9} {loss:>15.5f} {brier:>12.5f}")
    a_best = min(fits, key=lambda a: fits[a][1])
    r_best, _, _, columns = fits[a_best]
    low, high = bootstrap_r(columns)
    print(f"\nchosen on the train matches: a = {a_best}, r = {fmt_r(r_best)} (90% bootstrap interval of r over matches: "
          f"{low:g} .. {high:g}{'; 1000 means Poisson' if high >= 1000 else ''})")
    edge = [a for a in (A_GRID[0], A_GRID[-1]) if a == a_best]
    if edge:
        print(f"WARNING: the best a sits at the edge of the grid ({a_best}); the grid may be too narrow")
    report.update(a=a_best, r=r_best, r_interval=[low, high])

    print("\n3. Held-out comparison on the newer matches (parameters fixed from the train matches)")
    print(f"{'model':>22} {'test log loss':>14} {'test Brier':>11} {'points':>9}")
    rows_out = {}
    for name, a, r in (("negative binomial", a_best, r_best), ("Poisson", a_best, None),
                       ("NB, defaults a=8 r=6", 8, 6.0), ("NB, no learning a=64", 64, r_best)):
        loss, brier, count = replay_scores(test, a, r)
        rows_out[name] = {"log_loss": loss, "brier": brier}
        print(f"{name:>22} {loss:>14.5f} {brier:>11.5f} {count:>9}")
    report["test"] = rows_out

    print("\n4. Leagues against the pooled model (all matches; a league keeps its own parameters only with "
          f">= {MIN_LEAGUE_MATCHES} matches)")
    by_league = defaultdict(list)
    for row in rows:
        by_league[row["league"]].append(row)
    pooled_loss, _, _ = replay_scores(rows, a_best, r_best)
    print(f"pooled log loss on all matches: {pooled_loss:.5f}")
    print(f"{'league':>26} {'n':>4} {'goals':>6} {'prior':>6} {'log loss':>9} {'own params?':>12}")
    for league, items in sorted(by_league.items(), key=lambda item: -len(item[1])):
        goals = sum(row["final_total"] for row in items) / len(items)
        prior = sum(row["pregame_total"] for row in items) / len(items)
        loss, _, _ = replay_scores(items, a_best, r_best)
        print(f"{league:>26} {len(items):>4} {goals:>6.2f} {prior:>6.2f} {loss:>9.4f} "
              f"{'eligible' if len(items) >= MIN_LEAGUE_MATCHES else 'no (too few)':>12}")
    if args.out:
        Path(args.out).write_text(json.dumps(report, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main()
