"""The live Under decision engine: evaluate() turns a match state and a market price into ENTER, SKIP or WATCH.

It is pure and fast (a few dozen arithmetic steps) and never raises: a bad input gives SKIP with the reason.
All parameters live in one file, under_model.json next to this module (missing or broken file = the defaults below).
The engine runs in SHADOW MODE for now: under_shadow.py logs what it would have said and nothing is sent.
"""
import html
import json
import math
from dataclasses import asdict, dataclass
from pathlib import Path

from goals_model import remaining_mean, under_probability

CONFIG_PATH = Path(__file__).with_name("under_model.json")
ENTER, SKIP, WATCH = "ENTER", "SKIP", "WATCH"


@dataclass(frozen=True)
class EngineConfig:
    """Every tunable number of the engine. The fitted ones come from scripts/fit_goals_model.py."""
    prior_strength_a: float = 128.0   # Gamma prior shape; larger = trust the pre-game total more
    dispersion_r: float = 40.0        # negative binomial dispersion; larger = closer to Poisson
    total_minutes: float = 93.0       # 90 minutes plus the stoppage time
    edge_threshold_points: float = 5.0  # ENTER needs at least this edge, to cover the model's own error
    kelly_fraction: float = 0.25      # quarter Kelly
    max_stake_pct: float = 5.0        # hard cap of one position, percent of the bankroll
    fee: float = 0.0                  # cost per share on top of the price, as a probability (0.01 = 1 cent)
    spread: float = 0.0               # extra cost per share for crossing the spread, as a probability
    shadow_mode: bool = True          # True: log only, send nothing

    def __post_init__(self):
        """Reject values the maths cannot use, so a typo in the file falls back to the defaults at load time."""
        numbers = (self.prior_strength_a, self.dispersion_r, self.total_minutes, self.edge_threshold_points,
                   self.kelly_fraction, self.max_stake_pct, self.fee, self.spread)
        if not all(isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
                   for value in numbers):
            raise ValueError("every number in the config must be a finite number")
        if min(self.prior_strength_a, self.dispersion_r, self.total_minutes) <= 0:
            raise ValueError("prior_strength_a, dispersion_r and total_minutes must be positive")
        if not 0 <= self.kelly_fraction <= 1 or not 0 <= self.max_stake_pct <= 100 or min(self.fee, self.spread) < 0:
            raise ValueError("kelly_fraction is 0..1, max_stake_pct 0..100, fee and spread not negative")


def load_config(path: Path = CONFIG_PATH) -> EngineConfig:
    """The config file's values over the defaults; a missing, unreadable or invalid file gives the defaults."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        known = {key: raw[key] for key in raw if key in EngineConfig.__dataclass_fields__}
        return EngineConfig(**known)
    except (OSError, ValueError, TypeError, AttributeError):
        return EngineConfig()


@dataclass(frozen=True)
class Evaluation:
    decision: str
    reason: str = ""
    match_id: str = ""
    minute: float = 0.0
    goals: int = 0
    line: float = 0.0
    market_price: float = 0.0   # probability, 0..1
    pregame_total: float = 0.0
    mu: float = 0.0             # expected goals still to come
    fair_nb: float = 0.0        # fair Under probability, negative binomial
    fair_poisson: float = 0.0   # the Poisson benchmark
    edge_points: float = 0.0    # (fair NB - cost) in percentage points
    stake_pct: float = 0.0      # percent of the bankroll


def _skip(reason: str, **known) -> Evaluation:
    return Evaluation(SKIP, reason=reason, **known)


def evaluate(match_id, minute, home_goals, away_goals, line, market_price_cents, pregame_total,
             config: EngineConfig | None = None) -> Evaluation:
    """Decide on buying the Under of `line` at `market_price_cents` after `minute` minutes with this score.

    ENTER: the edge (fair probability minus what the share costs) reaches the threshold.
    WATCH: the edge is positive but below the threshold.   SKIP: no edge, or the input cannot be used.
    """
    config = config or load_config()
    try:
        minute, line, cents, prior = float(minute), float(line), float(market_price_cents), float(pregame_total)
        if int(home_goals) != float(home_goals) or int(away_goals) != float(away_goals):
            return Evaluation(SKIP, reason="goals are not whole numbers", match_id=str(match_id))
        goals = int(home_goals) + int(away_goals)
        known = dict(match_id=str(match_id), minute=minute, goals=goals, line=line,
                     market_price=cents / 100, pregame_total=prior)
        if not all(math.isfinite(value) for value in (minute, line, cents, prior)):
            return _skip("an input is not a finite number", **known)
        if int(home_goals) < 0 or int(away_goals) < 0:
            return _skip("negative goals", **known)
        if not 0 <= minute <= 150:
            return _skip("minute outside 0..150", **known)
        if not 0 < cents < 100:
            return _skip("market price outside 0..100 cents", **known)
        if prior <= 0:
            return _skip("no usable pre-game total", **known)
        if line < 0.5 or line % 1 != 0.5:
            return _skip("not a half-goal line (a whole line can be a push)", **known)

        mu = remaining_mean(prior, goals, minute, config.prior_strength_a, config.total_minutes)
        fair_nb = under_probability(line, goals, mu, config.dispersion_r)
        fair_poisson = under_probability(line, goals, mu, None)
        cost = cents / 100 + config.fee + config.spread
        edge = fair_nb - cost
        stake = 0.0
        if edge > 0 and cost < 1:
            stake = min(config.kelly_fraction * edge / (1 - cost) * 100, config.max_stake_pct)
        full = dict(known, mu=mu, fair_nb=fair_nb, fair_poisson=fair_poisson, edge_points=edge * 100)
        if goals > math.floor(line):
            return _skip("the Under has already lost", **full)
        if edge * 100 >= config.edge_threshold_points:
            return Evaluation(ENTER, stake_pct=stake, **full)
        if edge > 0:
            return Evaluation(WATCH, reason="edge below the threshold", **full)
        return _skip("no edge", **full)
    except Exception as exc:  # the live bot must never fail because of the engine
        return Evaluation(SKIP, reason=f"engine error: {exc}", match_id=str(match_id))


def format_message(evaluation: Evaluation, title: str, config: EngineConfig | None = None,
                   segment: str | None = None) -> str:
    """The Telegram text, readable in five seconds. `segment` is a proven-segment description, None = unproven."""
    config = config or load_config()
    lines = [
        f"MATCH: {html.escape(title)} | Min {evaluation.minute:g} | Goals {evaluation.goals}",
        f"LINE: Under {evaluation.line:g} | Market: {evaluation.market_price * 100:g}c",
        f"FAIR (NegBin): {evaluation.fair_nb * 100:.0f}c | Poisson: {evaluation.fair_poisson * 100:.0f}c",
        f"EDGE: {evaluation.edge_points:+.1f} pts",
        f"SIZE: {evaluation.stake_pct:.1f}% of bankroll ({config.kelly_fraction:g} Kelly)",
        f"DECISION: {evaluation.decision}" + (f" ({evaluation.reason})" if evaluation.reason else ""),
        f"Confidence: {segment}" if segment else "Confidence: UNPROVEN SEGMENT (the edge is only theoretical)",
    ]
    if config.shadow_mode:
        lines.insert(0, "SHADOW MODE: logged only, not sent")
    return "\n".join(lines)


def config_as_dict(config: EngineConfig) -> dict:
    return asdict(config)
