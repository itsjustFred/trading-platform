"""``runner.ratio_kernels`` against the packages it stands in for, bit for bit."""

from __future__ import annotations

import json
import subprocess
import sys

import numpy as np
import pandas as pd
import pytest

from runner import ratio_kernels
from tests.conftest import sandboxed_env

RNG = np.random.default_rng(20261228)


def _series(values) -> pd.Series:
    index = pd.date_range("2024-01-01", periods=len(values), freq="D", tz="UTC")
    return pd.Series(np.asarray(values, dtype=float), index=index)


CASES = {
    **{
        f"random_{n}_{scale:g}": RNG.normal(scale / 20, scale, n)
        for n in (2, 3, 7, 8, 9, 31, 129, 252, 1000, 5000)
        for scale in (1e-9, 1e-4, 0.01, 0.4)
    },
    "sparse": np.where(RNG.random(300) < 0.9, 0.0, RNG.normal(0, 0.02, 300)),
    "all_zero": np.zeros(20),
    "constant": np.full(50, 0.001),
    "only_gains": np.abs(RNG.normal(0, 0.01, 60)),
    "only_losses": -np.abs(RNG.normal(0, 0.01, 60)),
    "gains_above_one": np.abs(RNG.normal(1, 0.5, 40)),
    "with_nan_and_inf": np.r_[RNG.normal(0, 0.01, 30), np.nan, np.inf, -np.inf],
    "one_value": np.array([0.01]),
    "huge": RNG.normal(0, 1e200, 20),
}


def _bits(value: float) -> str:
    value = float(value)
    return "nan" if np.isnan(value) else value.hex()


@pytest.mark.parametrize("name", CASES)
@pytest.mark.parametrize("rf", [0.0, 0.02, 0.05, -0.01])
@pytest.mark.parametrize("periods", [252, 365, 252.0, 251.37])
@pytest.mark.filterwarnings("ignore::RuntimeWarning")
def test_ratios_match_quantstats(name, rf, periods):
    original = pytest.importorskip("quantstats.stats")
    returns = _series(CASES[name])

    for metric in ("sharpe", "sortino"):
        expected = getattr(original, metric)(returns.copy(), rf=rf, periods=periods)
        actual = getattr(ratio_kernels, metric)(returns.copy(), rf=rf, periods=periods)
        assert _bits(actual) == _bits(expected), metric


@pytest.mark.parametrize("metric", ["sharpe", "sortino"])
@pytest.mark.parametrize("values", [[], [np.nan, np.nan]])
def test_unusable_returns_raise_like_quantstats(metric, values):
    original = pytest.importorskip("quantstats.stats")
    with pytest.raises(Exception):  # noqa: B017 - quantstats has its own error type
        getattr(original, metric)(_series(values), rf=0.02, periods=252)
    with pytest.raises(ValueError, match="no values"):
        getattr(ratio_kernels, metric)(_series(values), rf=0.02, periods=252)


@pytest.mark.parametrize("name", CASES)
@pytest.mark.filterwarnings("ignore::RuntimeWarning")
def test_p_value_matches_scipy(name):
    from scipy.stats import ttest_1samp

    values = [float(v) for v in CASES[name] if not np.isnan(v)]
    expected = ttest_1samp(values, popmean=0.0, alternative="greater").pvalue
    assert _bits(ratio_kernels.mean_above_zero_p_value(values)) == _bits(expected)


def test_normal_cdf_matches_scipy():
    from scipy.stats import norm

    for z in [*np.linspace(-40, 40, 4001), *RNG.normal(0, 3, 2000), 0.0, -0.0]:
        assert _bits(ratio_kernels.normal_cdf(float(z))) == _bits(norm.cdf(float(z)))


def test_stats_import_leaves_the_heavy_packages_out():
    code = (
        "import json, sys, runner.stats;"
        "heavy = ('quantstats', 'scipy.stats', 'matplotlib', 'IPython', 'yfinance');"
        "print(json.dumps([m for m in heavy if m in sys.modules]))"
    )
    output = subprocess.run(
        [sys.executable, "-c", code],
        env=sandboxed_env(),
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert json.loads(output.splitlines()[-1]) == []
