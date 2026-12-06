"""Official reward rule (participant guide), computed independently of the in-container verifier."""

from __future__ import annotations

import math
from typing import Iterable

REWARD_TOLERANCE = 1e-9
PASSING = "passed"


class InvalidInventory(ValueError):
    pass


def compute_reward(feature_outcomes: Iterable[str], regression_outcomes: Iterable[str],
                   environment_error: bool = False) -> float | None:
    """1. environment crash -> None (null reward); 2. any regression not passed -> 0.0;
    3. all features pass -> 1.0; 4. otherwise passed_features / required_features.
    Skipped, xfailed, xpassed, missing and collection-error outcomes never count as passed."""
    feature = list(feature_outcomes)
    regression = list(regression_outcomes)
    if not feature:
        raise InvalidInventory("feature-test inventory is empty")
    if environment_error:
        return None
    if any(o != PASSING for o in regression):
        return 0.0
    passed = sum(o == PASSING for o in feature)
    return 1.0 if passed == len(feature) else passed / len(feature)


def rewards_match(a: float | None, b: float | None, tolerance: float = REWARD_TOLERANCE) -> bool:
    if a is None or b is None:
        return a is None and b is None
    if not (math.isfinite(a) and math.isfinite(b)):
        return False
    return abs(a - b) <= tolerance
