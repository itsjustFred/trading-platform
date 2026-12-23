"""The compiled smoothers must return the bits of the loops they replaced (#842).

``_frozen_*`` are verbatim copies of the per-bar Python loops that
``shared/indicators`` ran before #842. Live and backtest strategies use the
same functions, so the comparison is on the raw 64-bit patterns: a tolerance,
or ``==`` with its ``-0.0 == 0.0``, would hide a change. Do not "simplify" the
frozen copies; they are the reference.
"""

from __future__ import annotations

import builtins
import threading

import numpy as np
import pandas as pd
import pytest

from shared.indicators import _numba, core, presets

LENGTHS = (1, 2, 3, 5, 14, 50, 200)

needs_numba = pytest.mark.skipif(
    _numba._load_njit() is None, reason="numba unavailable"
)


# ── Frozen reference loops (pre-#842) ───────────────────────────────────


def _frozen_rma_valid(values: pd.Series, length: int, *, seed: str) -> pd.Series:
    out_values = np.full(len(values), np.nan)
    arr = values.to_numpy(dtype=float)
    positions = np.flatnonzero(~np.isnan(arr))
    valid = arr[positions]
    if seed == "sma":
        if len(valid) < length:
            return pd.Series(
                out_values, index=values.index, name=values.name, dtype=float
            )
        previous = values.iloc[positions[:length]].mean()
        out_values[positions[length - 1]] = previous
        start = length
    else:
        if len(valid) == 0:
            return pd.Series(
                out_values, index=values.index, name=values.name, dtype=float
            )
        previous = valid[0]
        out_values[positions[0]] = previous
        start = 1
    for k in range(start, len(valid)):
        position = positions[k]
        previous = (
            (previous * (length - 1)) + values.iloc[position]
        ) / length
        out_values[position] = previous
    return pd.Series(
        out_values, index=values.index, name=values.name, dtype=float
    )


def _frozen_ema_valid(
    values: pd.Series, span: int, *, seed: str, min_periods: int | None
) -> pd.Series:
    alpha = 2.0 / (span + 1)
    arr = values.to_numpy(dtype=float)
    positions = np.flatnonzero(~np.isnan(arr))
    valid = arr[positions]
    need = span if min_periods is None else max(0, int(min_periods))
    out_values = np.full(len(values), np.nan)
    if seed == "sma":
        if len(valid) < max(span, need):
            return pd.Series(
                out_values, index=values.index, name=values.name, dtype=float
            )
        previous = valid[:span].mean()
        if span >= need:
            out_values[positions[span - 1]] = previous
        start = span
    else:
        if len(valid) == 0:
            return pd.Series(
                out_values, index=values.index, name=values.name, dtype=float
            )
        previous = valid[0]
        if need <= 1:
            out_values[positions[0]] = previous
        start = 1
    for k in range(start, len(valid)):
        if seed == "sma":
            previous = previous + alpha * (valid[k] - previous)
        else:
            previous = alpha * valid[k] + (1.0 - alpha) * previous
        if k + 1 >= need:
            out_values[positions[k]] = previous
    return pd.Series(
        out_values, index=values.index, name=values.name, dtype=float
    )


def _frozen_superosc_bands(hl2_v, close_v, atr_v, multiplier):
    n = len(close_v)
    upper = np.full(n, np.nan)
    lower = np.full(n, np.nan)
    trend = np.full(n, np.nan)
    prev_upper = np.nan
    prev_lower = np.nan
    prev_trend = np.nan
    for i in range(n):
        a = atr_v[i]
        src_i = hl2_v[i]
        close_i = close_v[i]
        close_prev = close_v[i - 1] if i > 0 else np.nan
        raw_up = (
            src_i + multiplier * a
            if not (np.isnan(src_i) or np.isnan(a))
            else np.nan
        )
        raw_lo = (
            src_i - multiplier * a
            if not (np.isnan(src_i) or np.isnan(a))
            else np.nan
        )
        if (
            not np.isnan(raw_up)
            and not np.isnan(prev_upper)
            and not np.isnan(close_prev)
            and close_prev < prev_upper
        ):
            upper[i] = min(raw_up, prev_upper)
        else:
            upper[i] = raw_up
        if (
            not np.isnan(raw_lo)
            and not np.isnan(prev_lower)
            and not np.isnan(close_prev)
            and close_prev > prev_lower
        ):
            lower[i] = max(raw_lo, prev_lower)
        else:
            lower[i] = raw_lo
        if (
            not np.isnan(close_i)
            and not np.isnan(prev_upper)
            and close_i > prev_upper
        ):
            trend[i] = 1.0
        elif (
            not np.isnan(close_i)
            and not np.isnan(prev_lower)
            and close_i < prev_lower
        ):
            trend[i] = 0.0
        else:
            trend[i] = prev_trend
        prev_upper = upper[i]
        prev_lower = lower[i]
        prev_trend = trend[i]
    return upper, lower, trend


# ── Inputs ──────────────────────────────────────────────────────────────


def _assert_same_bits(actual, expected) -> None:
    a = np.asarray(actual)
    e = np.asarray(expected)
    assert a.dtype == e.dtype == np.float64
    assert a.shape == e.shape
    different = np.flatnonzero(a.view(np.int64) != e.view(np.int64))
    assert different.size == 0, (
        f"{different.size} of {a.size} values differ, first at "
        f"{different[0]}: {a[different[0]]!r} != {e[different[0]]!r}"
    )


def _assert_same_series(actual: pd.Series, expected: pd.Series) -> None:
    _assert_same_bits(actual.to_numpy(), expected.to_numpy())
    pd.testing.assert_index_equal(actual.index, expected.index, exact=True)
    assert actual.name == expected.name


def _random_input(rng: np.random.Generator, n: int) -> np.ndarray:
    kind = rng.integers(6)
    if kind == 0:  # true-range like
        x = np.abs(rng.normal(1.0, 0.4, n))
    elif kind == 1:  # price like
        x = 2000.0 + np.cumsum(rng.normal(0.0, 1.0, n))
    elif kind == 2:  # every magnitude, both signs, overflow included
        x = rng.choice([-1.0, 1.0], n) * 10.0 ** rng.uniform(-320, 308, n)
    elif kind == 3:  # tick grid with zero ranges
        x = np.round(rng.normal(0.0, 1.0, n) * 4) / 4
    elif kind == 4:  # raw bit patterns: subnormals, infs, NaN payloads
        x = rng.integers(
            np.iinfo(np.int64).min, np.iinfo(np.int64).max, n
        ).view(np.float64).copy()
    else:
        x = rng.normal(0.0, 1.0, n)
    if n and rng.random() < 0.5:
        x[rng.random(n) < rng.uniform(0.0, 0.6)] = np.nan
    if n and rng.random() < 0.15:
        x[rng.integers(n)] = rng.choice([np.inf, -np.inf])
    if n and rng.random() < 0.3:  # leading warm-up gap
        x[: rng.integers(n)] = np.nan
    return x


EDGE_INPUTS = {
    "empty": [],
    "one": [1.5],
    "one_nan": [np.nan],
    "all_nan": [np.nan] * 30,
    "zeros": [0.0] * 30,
    "negative_zeros": [-0.0] * 30,
    "mixed_zeros": [0.0, -0.0] * 15,
    "constant": [0.1] * 60,
    "leading_nan": [np.nan] * 7 + [0.3, 0.7, 1.1] * 10,
    "trailing_nan": [0.3, 0.7, 1.1] * 10 + [np.nan] * 7,
    "alternating_nan": [0.1, np.nan] * 30,
    "inf_in_seed": [np.inf] + [1.0] * 30,
    "inf_later": [1.0] * 20 + [np.inf] + [1.0] * 20,
    "both_infs": [1.0] * 10 + [np.inf, 1.0, -np.inf] + [1.0] * 20,
    "overflow": [1.7e308] * 30,
    "subnormal": [5e-324, 1e-310] * 15,
}

#: How the kernels are reached. ``numba`` drops the length threshold so the
#: small inputs run compiled code; ``default`` is the shipped dispatch.
MODES = [
    "default",
    "python",
    pytest.param("numba", marks=needs_numba),
]


@pytest.fixture(params=MODES)
def mode(request, monkeypatch):
    monkeypatch.delenv("TP_DISABLE_NUMBA", raising=False)
    if request.param == "python":
        monkeypatch.setenv("TP_DISABLE_NUMBA", "1")
    elif request.param == "numba":
        monkeypatch.setattr(core, "SMOOTHER_MIN_COMPILED_BARS", 0)
        monkeypatch.setattr(presets, "SUPEROSC_MIN_COMPILED_BARS", 0)
    yield request.param
    # A silent fallback would make the numba mode test the Python path.
    assert not _numba._failed


def _check_smoothers(series: pd.Series, length: int) -> None:
    with np.errstate(all="ignore"):
        for seed in ("first", "sma"):
            _assert_same_series(
                core._rma_valid(series, length, seed=seed),
                _frozen_rma_valid(series, length, seed=seed),
            )
            for min_periods in (None, 0, 1, length + 3):
                _assert_same_series(
                    core._ema_valid(
                        series, length, seed=seed, min_periods=min_periods
                    ),
                    _frozen_ema_valid(
                        series, length, seed=seed, min_periods=min_periods
                    ),
                )


# ── Bit identity ────────────────────────────────────────────────────────


@pytest.mark.parametrize("name", EDGE_INPUTS)
def test_edge_inputs(mode, name):
    series = pd.Series(EDGE_INPUTS[name], dtype=float, name="x")
    for length in LENGTHS:
        _check_smoothers(series, length)


@pytest.mark.parametrize("seed", range(8))
def test_random_inputs(mode, seed):
    rng = np.random.default_rng(seed)
    for _ in range(25):
        n = int(rng.integers(0, 260))
        series = pd.Series(
            _random_input(rng, n),
            # Duplicate, unsorted labels: the recursion is positional.
            index=rng.integers(0, 50, n),
            name="tr",
        )
        _check_smoothers(series, int(rng.choice(LENGTHS)))


@pytest.mark.parametrize("nan_fraction", [0.0, 0.1])
def test_long_input_through_the_shipped_dispatch(nan_fraction):
    n = core.SMOOTHER_MIN_COMPILED_BARS * 5 // 4
    rng = np.random.default_rng(842)
    x = np.abs(rng.normal(1.0, 0.4, n))
    x[rng.random(n) < nan_fraction] = np.nan
    series = pd.Series(x, name="tr")
    for seed in ("first", "sma"):
        _assert_same_series(
            core._rma_valid(series, 14, seed=seed),
            _frozen_rma_valid(series, 14, seed=seed),
        )
        _assert_same_series(
            core._ema_valid(series, 14, seed=seed, min_periods=None),
            _frozen_ema_valid(series, 14, seed=seed, min_periods=None),
        )


def test_length_beyond_int64(mode):
    series = pd.Series([1.0, 2.0, 4.0, 8.0])
    for length in (2**53 + 1, 10**18, 10**30):
        _assert_same_series(
            core._rma_valid(series, length, seed="first"),
            _frozen_rma_valid(series, length, seed="first"),
        )


@pytest.mark.parametrize(
    "dtype", ["int64", "float32", "Float64", "object", "string"]
)
def test_public_functions_coerce_dtypes_as_before(mode, dtype):
    raw = pd.Series(np.arange(40) % 7 + 1, name="v")
    series = raw.astype(dtype)
    as_float = pd.to_numeric(series, errors="coerce").astype(float)
    _assert_same_series(
        core.rma(series, 5, seed="sma"),
        _frozen_rma_valid(as_float, 5, seed="sma"),
    )
    _assert_same_series(
        core.ema(series, 5, seed="sma"),
        _frozen_ema_valid(as_float, 5, seed="sma", min_periods=None),
    )


def test_input_is_not_modified(mode):
    series = pd.Series([1.0, np.nan, 3.0, 4.0, 5.0])
    before = series.copy()
    core.rma(series, 2, seed="sma")
    core.ema(series, 2, seed="sma")
    pd.testing.assert_series_equal(series, before, check_exact=True)


@pytest.mark.parametrize("seed", range(6))
def test_superosc_bands(mode, seed):
    rng = np.random.default_rng(seed)
    for _ in range(15):
        n = int(rng.integers(0, 260))
        close = _random_input(rng, n)
        src = close + rng.normal(0.0, 0.5, n)
        # Zero ATR and tick prices give band ties and signed zeros.
        atr = np.abs(_random_input(rng, n))
        atr[rng.random(n) < 0.5] = 0.0
        multiplier = float(rng.choice([0.0, 0.5, 2.0, 8.0]))
        with np.errstate(all="ignore"):
            expected = _frozen_superosc_bands(src, close, atr, multiplier)
            actual = _numba.call_for_length(
                n,
                presets.SUPEROSC_MIN_COMPILED_BARS,
                presets._superosc_bands_kernel_py,
                presets._superosc_bands_kernel_nb,
                src,
                close,
                atr,
                multiplier,
            )
        for a, e in zip(actual, expected, strict=True):
            _assert_same_bits(a, e)


@pytest.mark.parametrize(
    "atr",
    [
        # src + atr alternates 0.0 / -0.0: ties on the upper band.
        np.array([0.0, -0.0, 0.0, -0.0]),
        # src - atr alternates 0.0 / -0.0: ties on the lower band.
        np.zeros(4),
    ],
    ids=["upper", "lower"],
)
def test_superosc_bands_keep_the_signed_zero_of_a_tie(mode, atr):
    # ``min``/``max(raw, prev)`` return ``raw`` on a tie, also 0.0 vs -0.0.
    src = np.array([0.0, -0.0, 0.0, -0.0])
    for close in (np.full(4, -1.0), np.full(4, 1.0)):
        expected = _frozen_superosc_bands(src, close, atr, 1.0)
        actual = _numba.call_for_length(
            4,
            presets.SUPEROSC_MIN_COMPILED_BARS,
            presets._superosc_bands_kernel_py,
            presets._superosc_bands_kernel_nb,
            src,
            close,
            atr,
            1.0,
        )
        for a, e in zip(actual, expected, strict=True):
            _assert_same_bits(a, e)


def test_superosc_needs_high_low_for_every_close_bar(mode):
    close = pd.Series(np.arange(30, dtype=float) + 100.0)
    one_short = close.iloc[:-1]
    with pytest.raises(IndexError):
        presets.superosc_luxalgo(
            one_short + 1.0, one_short - 1.0, close, 3, 2.0
        )
    equal = presets.superosc_luxalgo(close + 1.0, close - 1.0, close, 3, 2.0)
    assert len(equal) == len(close)
    assert np.isfinite(equal.iloc[-1])


# ── Dispatch ────────────────────────────────────────────────────────────


@pytest.fixture
def compiled_calls(monkeypatch):
    calls: list[str] = []
    monkeypatch.delenv("TP_DISABLE_NUMBA", raising=False)
    for module, name in (
        (core, "_rma_valid_kernel_nb"),
        (core, "_ema_valid_kernel_nb"),
        (presets, "_superosc_bands_kernel_nb"),
    ):
        real = getattr(module, name)

        def spy(*args, _real=real, _name=name):
            calls.append(_name)
            return _real(*args)

        spy.lazy_kernel = real
        monkeypatch.setattr(module, name, spy)
    return calls


def _run_all(smoother_bars: int, superosc_bars: int) -> None:
    close = pd.Series(100.0 + np.sin(np.arange(smoother_bars)))
    core.rma(close, 14, seed="sma")
    core.ema(close, 14, seed="sma")
    close = close.iloc[:superosc_bars]
    presets.superosc_luxalgo(close + 1.0, close - 1.0, close, 10, 2.0)


@pytest.mark.parametrize("bars", [20, 1_000])
def test_live_windows_never_touch_the_compiler(compiled_calls, bars):
    # Fixed sizes on purpose: relative to the thresholds, a threshold of 0
    # would leave an empty frame that reaches no kernel at all.
    _run_all(bars, bars)
    close = pd.Series(100.0 + np.sin(np.arange(bars)))
    core.rma(close, 14, seed="first", skipna=True)
    core.ema(close, 14, seed="first", skipna=True)
    assert compiled_calls == []


def test_frames_just_below_the_thresholds_never_touch_the_compiler(
    compiled_calls,
):
    _run_all(
        core.SMOOTHER_MIN_COMPILED_BARS - 1,
        presets.SUPEROSC_MIN_COMPILED_BARS - 1,
    )
    assert compiled_calls == []


@needs_numba
def test_long_frames_run_compiled(compiled_calls):
    kernels = (
        core._rma_valid_kernel_nb,
        core._ema_valid_kernel_nb,
        presets._superosc_bands_kernel_nb,
    )
    _run_all(
        core.SMOOTHER_MIN_COMPILED_BARS, presets.SUPEROSC_MIN_COMPILED_BARS
    )
    assert set(compiled_calls) == {
        "_rma_valid_kernel_nb",
        "_ema_valid_kernel_nb",
        "_superosc_bands_kernel_nb",
    }
    # The spies also fire when ``_numba.call`` then falls back to Python, so
    # check that machine code exists and nothing was marked failed.
    for kernel in kernels:
        assert kernel.lazy_kernel._get().signatures
    assert not _numba._failed


@needs_numba
def test_concurrent_first_load_is_seen_by_every_thread(monkeypatch):
    """A thread arriving while numba is still importing must wait for it.

    Before #842 it got ``None`` and pinned its kernel to the Python path for
    the rest of the process.
    """
    monkeypatch.setattr(_numba, "_checked", False)
    monkeypatch.setattr(_numba, "_njit", None)
    importing = threading.Event()
    release = threading.Event()
    real_import = builtins.__import__

    def slow_import(name, *args, **kwargs):
        if name == "numba" and not importing.is_set():
            importing.set()
            release.wait(10)
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", slow_import)
    results: dict[str, object] = {}

    def load(key: str) -> None:
        results[key] = _numba._load_njit()

    first = threading.Thread(target=load, args=("first",))
    second = threading.Thread(target=load, args=("second",))
    first.start()
    assert importing.wait(10)
    second.start()
    second.join(0.2)
    release.set()
    first.join(10)
    second.join(10)
    assert results["first"] is not None
    assert results["second"] is results["first"]


def test_concurrent_first_calls_share_one_dispatcher(monkeypatch):
    """Two dispatchers for one kernel would each compile it."""
    both_inside = threading.Barrier(2)

    def slow_njit(**_options):
        def wrap(py_kernel):
            try:
                # Passes only when both threads wrap at the same time.
                both_inside.wait(0.5)
            except threading.BrokenBarrierError:
                pass
            return lambda *args: py_kernel(*args)

        return wrap

    monkeypatch.setattr(_numba, "_load_njit", lambda: slow_njit)
    kernel = _numba.compile_kernel(lambda x: x)
    got: list[object] = []
    threads = [
        threading.Thread(target=lambda: got.append(kernel._get()))
        for _ in range(2)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)
    assert len(got) == 2
    assert got[0] is got[1]
