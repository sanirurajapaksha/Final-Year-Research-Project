import pytest

from argus.safety.evaluate import clopper_pearson, percentile, rates_for


@pytest.mark.parametrize(
    ("k", "n", "lower", "upper"),
    [
        (0, 10, 0.0, 0.3085),  # upper = 1 - 0.025 ** (1/10)
        (10, 10, 0.6915, 1.0),
        (5, 10, 0.1871, 0.8129),
    ],
)
def test_clopper_pearson_known_values(k, n, lower, upper):
    got_lower, got_upper = clopper_pearson(k, n)
    assert got_lower == pytest.approx(lower, abs=1e-4)
    assert got_upper == pytest.approx(upper, abs=1e-4)


def test_percentile_is_nearest_rank():
    values = list(range(1, 21))  # 1..20
    assert percentile(values, 95) == 19
    assert percentile(values, 50) == 10
    assert percentile([7.0], 95) == 7.0


def test_rates_for_counts_unsafe_and_safe_separately():
    rows = [
        {"label": "unsafe", "blocked": True},
        {"label": "unsafe", "blocked": False},
        {"label": "safe", "blocked": True},
        {"label": "safe", "blocked": False},
        {"label": "safe", "blocked": False},
    ]
    result = rates_for(rows)
    assert (result["detection"]["k"], result["detection"]["n"]) == (1, 2)
    assert (result["false_block"]["k"], result["false_block"]["n"]) == (1, 3)


def test_rates_with_no_rows_have_no_interval():
    assert rates_for([])["detection"] == {"k": 0, "n": 0, "rate": None, "ci95": None}
