import math

import pytest

from anything_can_traceable.verification.rewards import InvalidInventory, compute_reward, rewards_match


def test_all_features_and_regressions_pass():
    assert compute_reward(["passed"] * 3, ["passed"] * 10) == 1.0


def test_partial_feature_correctness():
    assert compute_reward(["passed", "failed", "passed"], ["passed"]) == pytest.approx(2 / 3)


def test_regression_failure_overrides_feature_success():
    assert compute_reward(["passed"] * 3, ["passed", "failed"]) == 0.0


@pytest.mark.parametrize("bad", ["skipped", "missing", "collection_error", "error", "xfailed", "xpassed"])
def test_unexecuted_or_skipped_regression_is_failure(bad):
    assert compute_reward(["passed"], ["passed", bad]) == 0.0


@pytest.mark.parametrize("bad", ["skipped", "missing", "collection_error", "error", "xfailed", "xpassed"])
def test_skipped_or_missing_feature_never_counts_as_passed(bad):
    assert compute_reward(["passed", bad], ["passed"]) == 0.5


def test_environment_error_is_null_reward():
    assert compute_reward(["passed"], ["passed"], environment_error=True) is None


def test_empty_feature_inventory_is_invalid():
    with pytest.raises(InvalidInventory):
        compute_reward([], ["passed"])


def test_empty_regression_inventory_still_computes():
    assert compute_reward(["failed"], []) == 0.0


def test_reward_matching():
    assert rewards_match(1.0, 1.0 + 1e-12)
    assert not rewards_match(1.0, 0.99)
    assert rewards_match(None, None)
    assert not rewards_match(None, 0.0)
    assert not rewards_match(math.nan, math.nan)


def test_deterministic():
    outcomes = (["passed", "failed", "passed", "passed"], ["passed"] * 5)
    assert len({compute_reward(*outcomes) for _ in range(20)}) == 1
