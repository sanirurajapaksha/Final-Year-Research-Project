import pytest

from argus.diagnosis.eval.stats import bootstrap_mean, mcnemar, wilson


def test_wilson_matches_known_intervals():
    low, high = wilson(0, 10)
    assert low == 0.0 and high == pytest.approx(0.2775, abs=1e-4)
    low, high = wilson(10, 10)
    assert (low, high) == (pytest.approx(0.7225, abs=1e-4), pytest.approx(1.0))
    low, high = wilson(5, 10)
    assert (low, high) == (pytest.approx(0.2366, abs=1e-4), pytest.approx(0.7634, abs=1e-4))


def test_wilson_has_no_interval_when_nothing_was_graded():
    assert wilson(0, 0) is None


def test_mcnemar_is_exact_and_two_sided():
    assert mcnemar(0, 6) == pytest.approx(2 / 64)  # 6 problems, all one way
    assert mcnemar(6, 0) == mcnemar(0, 6)
    assert mcnemar(1, 4) == pytest.approx(2 * (1 + 5) / 32)


def test_mcnemar_never_finds_a_difference_where_none_split_or_both_split_evenly():
    assert mcnemar(0, 0) == 1.0
    assert mcnemar(3, 3) == 1.0  # the doubled tail is over 1: capped


def test_bootstrap_is_repeatable_and_brackets_the_mean():
    values = [0.1, -0.2, 0.4, 0.0, 0.3, 0.2]
    first = bootstrap_mean(values)
    assert first == bootstrap_mean(values)  # a fixed seed: the same results give the same interval
    low, high = first
    assert low < sum(values) / len(values) < high


def test_bootstrap_of_one_value_or_none():
    assert bootstrap_mean([0.25]) == (0.25, 0.25)
    assert bootstrap_mean([]) is None


def test_bootstrap_gives_a_95_percent_interval_not_a_narrower_one():
    low, high = bootstrap_mean([0.0, 1.0] * 50)  # mean 0.5, standard error 0.05: about 0.40 to 0.60
    assert low == pytest.approx(0.40, abs=0.02) and high == pytest.approx(0.60, abs=0.02)
