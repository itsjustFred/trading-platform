"""Hand-computed vectors and property tests for ``shared.indicators.core``.

The vectors below are computed by hand (see the arithmetic in each
test); the property tests pin the module contract from the issue:
warm-up bars are NaN (never 0), there is no internal shift, and NaN
inputs are handled per each function's documented semantics.
"""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from shared.indicators.core import (
    atr,
    atr_from_tr,
    bbands,
    ema,
    forming_group_atr,
    forming_group_true_range,
    lagged,
    macd,
    rma,
    rolling_max,
    rolling_min,
    rsi,
    sma,
    supertrend,
    true_range,
)


def _ohlc(n: int = 60, seed: int = 7) -> tuple[pd.Series, pd.Series, pd.Series]:
    rng = np.random.default_rng(seed)
    close = 100.0 + np.cumsum(rng.normal(0.0, 1.0, n))
    open_ = close + rng.normal(0.0, 0.3, n)
    high = np.maximum(open_, close) + rng.uniform(0.2, 1.5, n)
    low = np.minimum(open_, close) - rng.uniform(0.2, 1.5, n)
    idx = pd.date_range("2024-01-01", periods=n, freq="h")
    return (
        pd.Series(high, index=idx),
        pd.Series(low, index=idx),
        pd.Series(close, index=idx),
    )


def _assert_close(actual: pd.Series, expected, rtol: float = 1e-12) -> None:
    expected = pd.Series(np.asarray(expected, dtype=float), index=actual.index)
    pd.testing.assert_series_equal(
        actual, expected, check_names=False, rtol=rtol, atol=rtol
    )


class TestTrueRange:
    def test_hand_computed(self):
        high = pd.Series([5.0, 6.0, 7.0])
        low = pd.Series([4.0, 5.0, 6.0])
        close = pd.Series([4.5, 5.5, 6.5])
        # bar0: prev close NaN -> high-low = 1
        # bar1: max(1, |6-4.5|=1.5, |5-4.5|=0.5) = 1.5
        # bar2: max(1, |7-5.5|=1.5, |6-5.5|=0.5) = 1.5
        _assert_close(
            true_range(high, low, close, first_bar="hl"), [1.0, 1.5, 1.5]
        )

    @pytest.mark.parametrize(
        ("first_bar", "expected"),
        [
            ("hl", [1.0, 1.5, 1.5]),
            ("zero", [0.0, 1.5, 1.5]),
            ("nan", [np.nan, 1.5, 1.5]),
        ],
    )
    def test_first_bar_seeds(self, first_bar, expected):
        high = pd.Series([5.0, 6.0, 7.0])
        low = pd.Series([4.0, 5.0, 6.0])
        close = pd.Series([4.5, 5.5, 6.5])
        _assert_close(
            true_range(high, low, close, first_bar=first_bar), expected
        )

    def test_nan_inputs_skip_gap_terms(self):
        high = pd.Series([5.0, np.nan, 7.0])
        low = pd.Series([4.0, 5.0, 6.0])
        close = pd.Series([4.5, 5.5, np.nan])
        tr = true_range(high, low, close, first_bar="hl")
        # bar1: h-l and |h-prev_close| are NaN; |low - prev_close| = |5-4.5|
        # is the only finite term -> 0.5
        assert tr.iloc[1] == pytest.approx(0.5)
        # bar2: prev_close is close[1]=5.5 (the NaN close[2] is irrelevant);
        # max(1, |7-5.5|=1.5, |6-5.5|=0.5) = 1.5
        assert tr.iloc[2] == pytest.approx(1.5)


class TestSma:
    def test_hand_computed(self):
        _assert_close(sma(pd.Series([1.0, 2.0, 3.0, 4.0, 5.0]), 3),
                      [np.nan, np.nan, 2.0, 3.0, 4.0])

    def test_window_one_is_identity(self):
        s = pd.Series([1.0, np.nan, 3.0])
        _assert_close(sma(s, 1), s)


class TestEma:
    def test_seed_first_hand_computed(self):
        # span=2 -> alpha=2/3; y[i] = (2*x[i] + y[i-1]) / 3
        # y0=1, y1=(4+1)/3=5/3, y2=(6+5/3)/3=23/9, y3=(8+23/9)/3=95/27
        _assert_close(
            ema(pd.Series([1.0, 2.0, 3.0, 4.0]), 2, seed="first",
                min_periods=0),
            [1.0, 5 / 3, 23 / 9, 95 / 27],
        )

    def test_seed_sma_hand_computed(self):
        # span=3 -> alpha=1/2; seed = SMA(1,2,3)=2 at index 2
        # y3 = 0.5*4 + 0.5*2 = 3; y4 = 0.5*5 + 0.5*3 = 4
        _assert_close(
            ema(pd.Series([1.0, 2.0, 3.0, 4.0, 5.0]), 3, seed="sma"),
            [np.nan, np.nan, 2.0, 3.0, 4.0],
        )

    def test_seed_first_min_periods_zero_matches_ewm(self):
        s = pd.Series(np.arange(30, dtype=float) + 1)
        _assert_close(
            ema(s, 5, seed="first", min_periods=0),
            s.ewm(span=5, adjust=False).mean(),
            rtol=1e-15,
        )

    def test_seed_first_default_min_periods_is_span(self):
        s = pd.Series(np.arange(30, dtype=float) + 1)
        _assert_close(
            ema(s, 5, seed="first"),
            s.ewm(span=5, min_periods=5, adjust=False).mean(),
            rtol=1e-15,
        )
        assert ema(s, 5, seed="first").iloc[:4].isna().all()

    def test_seed_first_skipna_keeps_historical_step_law(self):
        """``seed="first"`` + ``skipna=True`` must stay bit-identical to the
        pre-P3 ``alpha * x + (1 - alpha) * prev`` recursion: the Pine
        ``prev + alpha * (x - prev)`` step is scoped to ``seed="sma"``.
        The literals below were computed with the historical form on an
        input (with NaN gaps) where the two forms differ in the last bits;
        an exact comparison is required — ``rtol`` would hide the drift."""
        values = pd.Series(
            [
                515908.805880605, -158856.83833831002, -482166.4994140733,
                22549.44273721706, np.nan, 567597.1780695452,
                -393374.5478421451, np.nan, 166764.07891006232,
                816225.7703906703, 9373.711634780513, -436324.3112005923,
                511608.40831444785,
            ],
            dtype=float,
        )
        out = ema(values, 5, seed="first", skipna=True)
        expected = pd.Series(
            [
                np.nan, np.nan, np.nan, np.nan, np.nan,
                208996.32063656728, 8206.03114366319, np.nan,
                61058.7137324629, 312781.06595186534, 211645.28117950374,
                -4344.5829471949255, 167639.74747335265,
            ],
            index=out.index,
            dtype=float,
        )
        pd.testing.assert_series_equal(out, expected, check_exact=True)


class TestRma:
    def test_seed_sma_hand_computed(self):
        # length=3 -> alpha=1/3; seed = mean(2,4,6)=4 at index 2
        # y3 = (4*2 + 8)/3 = 16/3; y4 = (16/3*2 + 10)/3 = 62/9
        _assert_close(
            rma(pd.Series([2.0, 4.0, 6.0, 8.0, 10.0]), 3, seed="sma"),
            [np.nan, np.nan, 4.0, 16 / 3, 62 / 9],
        )

    def test_seed_first_min_periods_matches_ewm(self):
        s = pd.Series(np.arange(30, dtype=float) + 1)
        _assert_close(
            rma(s, 4, seed="first", min_periods=4),
            s.ewm(alpha=0.25, min_periods=4, adjust=False).mean(),
            rtol=1e-15,
        )

    def test_seed_first_min_periods_zero_from_bar_zero(self):
        s = pd.Series([2.0, 4.0, 6.0, 8.0, 10.0])
        out = rma(s, 3, seed="first", min_periods=0)
        assert out.iloc[0] == pytest.approx(2.0)
        _assert_close(
            out,
            [2.0, 8 / 3, 34 / 9, 140 / 27, 550 / 81],
        )

    def test_seed_first_default_min_periods_is_length(self):
        s = pd.Series(np.arange(30, dtype=float) + 1)
        _assert_close(
            rma(s, 4, seed="first"),
            s.ewm(alpha=0.25, min_periods=4, adjust=False).mean(),
            rtol=1e-15,
        )
        assert rma(s, 4, seed="first").iloc[:3].isna().all()

    def test_seed_first_skipna_emits_from_first_valid(self):
        # Regression: seed="first" must not wait for `length` valid bars;
        # that guard is only for seed="sma".
        out = rma(pd.Series([1.0, 2.0, 4.0]), 3, seed="first", skipna=True)
        _assert_close(out, [1.0, 4.0 / 3.0, 20.0 / 9.0])


class TestAtr:
    def test_sma_smoothed_hand_computed(self):
        high = pd.Series([5.0, 6.0, 7.0, 8.0])
        low = pd.Series([4.0, 5.0, 6.0, 7.0])
        close = pd.Series([4.5, 5.5, 6.5, 7.5])
        tr = true_range(high, low, close, first_bar="hl")  # [1, 1.5, 1.5, 1.5]
        _assert_close(
            atr(high, low, close, 2, smoothing="sma", seed="sma",
                first_bar="hl"),
            [np.nan, 1.25, 1.5, 1.5],
        )
        assert tr.tolist() == pytest.approx([1.0, 1.5, 1.5, 1.5])

    def test_wilder_sma_seed_hand_computed(self):
        high = pd.Series([5.0, 6.0, 7.0, 8.0])
        low = pd.Series([4.0, 5.0, 6.0, 7.0])
        close = pd.Series([4.5, 5.5, 6.5, 7.5])
        # tr = [1, 1.5, 1.5, 1.5]; SMA seed over tr[0..1] = 1.25 at idx1;
        # y2 = (1.25*1 + 1.5)/2 = 1.375; y3 = (1.375 + 1.5)/2 = 1.4375
        _assert_close(
            atr(high, low, close, 2, smoothing="wilder", seed="sma",
                first_bar="hl"),
            [np.nan, 1.25, 1.375, 1.4375],
        )

    def test_first_bar_zero_counts_in_sma_window(self):
        high = pd.Series([5.0, 6.0, 7.0])
        low = pd.Series([4.0, 5.0, 6.0])
        close = pd.Series([4.5, 5.5, 6.5])
        # tr with first_bar="zero": [0, 1.5, 1.5]; rolling(2).mean ->
        # [nan, 0.75, 1.5]
        _assert_close(
            atr(
                high, low, close, 2,
                smoothing="sma", seed="sma", first_bar="zero",
            ),
            [np.nan, 0.75, 1.5],
        )

    def test_skipna_skips_nan_tr_positions(self):
        tr = pd.Series([1.0, np.nan, 3.0, 4.0, 5.0])
        out = atr_from_tr(tr, 2, smoothing="sma", seed="sma", skipna=True)
        # valid values [1,3,4,5]; window 2 -> means at positions 2,3,4
        _assert_close(out, [np.nan, np.nan, 2.0, 3.5, 4.5])
        out_w = atr_from_tr(tr, 2, smoothing="wilder", seed="sma", skipna=True)
        # seed mean(1,3)=2 at pos2; y3=(2+4)/2=3; y4=(3+5)/2=4
        _assert_close(out_w, [np.nan, np.nan, 2.0, 3.0, 4.0])

    @pytest.mark.parametrize(
        ("kwargs", "match"),
        [
            ({"smoothing": "sma", "seed": "sma", "skipna": True,
              "min_periods": 2}, "min_periods"),
            ({"smoothing": "wilder", "seed": "sma", "skipna": True,
              "min_periods": 2}, "min_periods"),
            ({"smoothing": "sma", "seed": "sma", "skipna": False,
              "min_periods": 2}, "min_periods"),
        ],
    )
    def test_min_periods_rejected_where_ignored(self, kwargs, match):
        with pytest.raises(ValueError, match=match):
            atr_from_tr(pd.Series([1.0, 2.0, 3.0]), 2, **kwargs)

    def test_atr_ema_seed_first_skipna_keeps_historical_step_law(self):
        """Same pin as ``TestEma.test_seed_first_skipna_keeps_historical_step_law``
        for the ``atr_from_tr(smoothing="ema", seed="first", skipna=True)``
        route into ``_ema_valid``."""
        tr = pd.Series(
            [
                515908.805880605, -158856.83833831002, np.nan,
                22549.44273721706, -190131.7250991714, 567597.1780695452,
                -393374.5478421451, -46806.09169528843, 166764.07891006232,
                816225.7703906703, 9373.711634780513, -436324.3112005923,
                511608.40831444785,
            ],
            dtype=float,
        )
        out = atr_from_tr(
            tr, 3, smoothing="ema", seed="first", skipna=True
        )
        expected = pd.Series(
            [
                np.nan, np.nan, np.nan, 100537.71325418228,
                -44797.00592249456, 261400.0860735253, -65987.23088430989,
                -56396.66128979916, 55183.70881013158, 435704.7396004009,
                222539.2256175907, -106892.5427915008, 202357.93276147352,
            ],
            index=out.index,
            name=out.name,
            dtype=float,
        )
        pd.testing.assert_series_equal(out, expected, check_exact=True)

    def test_rma_rejects_min_periods_for_sma_seed_and_skipna(self):
        s = pd.Series([1.0, 2.0, 3.0, 4.0])
        with pytest.raises(ValueError, match="min_periods"):
            rma(s, 2, seed="sma", min_periods=1)
        with pytest.raises(ValueError, match="min_periods"):
            rma(s, 2, seed="first", skipna=True, min_periods=1)


class TestBollingerBands:
    def test_warmup_nan_and_legs(self):
        close = pd.Series([1.0, 2.0, 3.0, 4.0, 5.0])
        result = bbands(close, 3, std_mult=2.0)

        assert result.mid.iloc[:2].isna().all()
        assert result.upper.iloc[:2].isna().all()
        assert result.lower.iloc[:2].isna().all()

        expected_mid = close.rolling(3, min_periods=3).mean()
        expected_std = close.rolling(3, min_periods=3).std()
        pd.testing.assert_series_equal(
            result.mid, expected_mid, check_names=False
        )
        pd.testing.assert_series_equal(
            result.upper, expected_mid + 2.0 * expected_std, check_names=False
        )
        pd.testing.assert_series_equal(
            result.lower, expected_mid - 2.0 * expected_std, check_names=False
        )
        # window=3, ddof=1: mid=2, std=1 -> upper=4, lower=0 at bar 2.
        assert result.upper.iloc[2] == pytest.approx(4.0)
        assert result.lower.iloc[2] == pytest.approx(0.0)


class TestMacd:
    def test_warmup_nan_and_ema_legs(self):
        close = pd.Series(np.linspace(10.0, 20.0, 40))
        result = macd(close, 3, 5, 2)

        expected_macd = close.ewm(
            span=3, min_periods=3, adjust=False
        ).mean() - close.ewm(span=5, min_periods=5, adjust=False).mean()
        expected_signal = expected_macd.ewm(
            span=2, min_periods=2, adjust=False
        ).mean()
        pd.testing.assert_series_equal(
            result.macd, expected_macd, check_names=False, rtol=1e-12, atol=1e-12
        )
        pd.testing.assert_series_equal(
            result.signal,
            expected_signal,
            check_names=False,
            rtol=1e-12,
            atol=1e-12,
        )
        pd.testing.assert_series_equal(
            result.histogram,
            result.macd - result.signal,
            check_names=False,
            rtol=1e-12,
            atol=1e-12,
        )

        # ADR warm-up: the slow leg needs 5 bars, the signal needs two
        # defined MACD values after that.
        assert result.macd.iloc[:4].isna().all()
        assert result.macd.iloc[4:].notna().all()
        assert pd.isna(result.signal.iloc[4])
        assert result.signal.iloc[5:].notna().all()


class TestPeriodValidation:
    @pytest.mark.parametrize(
        "call",
        [
            lambda: sma(pd.Series([1.0, 2.0]), 0),
            lambda: ema(pd.Series([1.0, 2.0]), 0, seed="first"),
            lambda: rma(pd.Series([1.0, 2.0]), 0, seed="first"),
            lambda: rsi(pd.Series([1.0, 2.0, 3.0]), 0, flat="none"),
            lambda: bbands(pd.Series([1.0, 2.0, 3.0]), 0, std_mult=2.0),
            lambda: macd(pd.Series(np.arange(10, dtype=float)), 0, 5, 2),
        ],
    )
    def test_non_positive_periods_raise(self, call):
        with pytest.raises(ValueError, match=r"positive|>= 1|period|span|window|length"):
            call()

    def test_atr_from_tr_rejects_non_positive_period(self):
        with pytest.raises(ValueError, match="period"):
            atr_from_tr(
                pd.Series([1.0, 2.0, 3.0]),
                0,
                smoothing="wilder",
                seed="first",
            )

    def test_supertrend_rejects_non_positive_period(self):
        high, low, close = _ohlc(10, seed=1)
        with pytest.raises(ValueError, match="period"):
            supertrend(
                high,
                low,
                close,
                0,
                1.0,
                atr_smoothing="wilder",
                atr_seed="first",
                rule="ta",
                atr_first_bar="hl",
            )


class TestRsi:
    def test_hand_computed_wilder(self):
        # period=2, ewm alpha=1/2, min_periods=2:
        # close=[10,11,10,12,11]; gain=[nan,1,0,2,0]; loss=[nan,0,1,0,1]
        # avg_gain (first emit idx2): [_,_,0.5,1.25,0.625]
        # avg_loss:                     [_,_,0.5,0.25,0.625]
        # rs: idx2=1->50, idx3=5->83.33, idx4=1->50
        close = pd.Series([10.0, 11.0, 10.0, 12.0, 11.0])
        _assert_close(
            rsi(close, 2, min_periods=2, flat="none"),
            [np.nan, np.nan, 50.0, 100 - 100 / 6, 50.0],
        )

    def test_flat_none_stays_nan(self):
        close = pd.Series(np.full(10, 5.0))
        out = rsi(close, 3, min_periods=3, flat="none")
        assert out.isna().all()

    def test_flat_mask_reports_50_and_100(self):
        close = pd.Series(np.full(10, 5.0))
        out = rsi(close, 3, min_periods=0, flat="mask")
        assert pd.isna(out.iloc[0])
        assert (out.iloc[1:] == 50.0).all()
        # strictly rising: no losses -> 100 from the first defined bar
        up = pd.Series(np.arange(20, dtype=float))
        out_up = rsi(up, 3, min_periods=0, flat="mask")
        assert (out_up.iloc[1:] == 100.0).all()

    def test_fill50_masks_warmup_and_flat(self):
        close = pd.Series(np.full(10, 5.0))
        out = rsi(close, 3, min_periods=3, flat="fill50")
        assert (out == 50.0).all()
        up = pd.Series(np.arange(20, dtype=float))
        out_up = rsi(up, 3, min_periods=3, flat="fill50")
        # codegen semantics: warm-up AND the no-loss rs=NaN case both fill 50
        assert (out_up == 50.0).all()

    def test_default_min_periods_is_period(self):
        s = _ohlc(40, seed=5)[2]
        _assert_close(
            rsi(s, 14, flat="none"),
            rsi(s, 14, min_periods=14, flat="none"),
        )

    def test_flat_is_required(self):
        with pytest.raises(TypeError):
            rsi(pd.Series([1.0, 2.0, 3.0]), 2)


class TestSupertrend:
    def test_hand_computed_pine_rule(self):
        # 3 bars, period=1, multiplier=1, SMA ATR -> atr == tr == [2,2,2]
        # src = hl2 = [9,10,11]
        # i=0: raw_low=7, raw_high=11; no previous bands -> nz fallback makes
        #       up1=7/dn1=11; close[-1] is NaN so bands stay raw (7/11);
        #       close=9 is not < up1=7 -> trend stays +1.
        # i=1: raw_low=8, raw_high=12; close[0]=9 > up1=7 ->
        #       lower=max(8,7)=8; close[0]=9 < dn1=11 -> upper=min(12,11)=11;
        #       close[1]=10 not < up1=7 -> +1.
        # i=2: raw_low=9, raw_high=13; close[1]=10 > up1=8 ->
        #       lower=max(9,8)=9; close[1]=10 < dn1=11 -> upper=min(13,11)=11;
        #       close[2]=11 not < up1=8 -> +1.
        idx = pd.RangeIndex(3)
        high = pd.Series([10.0, 11.0, 12.0], index=idx)
        low = pd.Series([8.0, 9.0, 10.0], index=idx)
        close = pd.Series([9.0, 10.0, 11.0], index=idx)
        result = supertrend(
            high, low, close, 1, 1.0,
            atr_smoothing="sma", atr_seed="sma", rule="pine",
            atr_first_bar="hl",
        )
        _assert_close(result.trend, [1.0, 1.0, 1.0])
        _assert_close(result.lower_band, [7.0, 8.0, 9.0])
        _assert_close(result.upper_band, [11.0, 11.0, 11.0])
        _assert_close(result.atr, [2.0, 2.0, 2.0])
        assert result.ready.tolist() == [True, True, True]

    def test_bands_ordered_and_trend_binary(self):
        high, low, close = _ohlc(80, seed=3)
        result = supertrend(
            high, low, close, 5, 2.0,
            atr_smoothing="wilder", atr_seed="sma", rule="pine",
            atr_first_bar="hl",
        )
        valid = result.lower_band.notna() & result.upper_band.notna()
        assert (result.lower_band[valid] < result.upper_band[valid]).all()
        assert result.trend.dropna().isin([-1.0, 1.0]).all()

    def test_ta_ready_false_when_atr_never_valid(self):
        high, low, close = _ohlc(15, seed=9)
        result = supertrend(
            high, low, close, 10, 3.0,
            atr_smoothing="wilder", atr_seed="first", rule="ta",
            atr_first_bar="hl", atr_min_periods=20,
        )
        assert result.ready.notna().all()
        assert not result.ready.any()
        assert result.upper_band.isna().all()
        assert result.lower_band.isna().all()

    def test_ta_rule_nan_close_reads_bearish(self):
        """Legacy parity: ``NaN > x``/``NaN >= x`` are both False, so a NaN
        close forces the bearish direction for that bar (P1 swap evidence)."""
        high, low, close = _ohlc(30, seed=5)
        close = close.copy()
        close.iloc[10] = np.nan
        result = supertrend(
            high, low, close, 5, 2.0,
            atr_smoothing="wilder", atr_seed="first", rule="ta",
            atr_first_bar="hl", atr_min_periods=0,
        )
        assert result.trend.iloc[10] == -1.0
        assert bool(result.ready.iloc[10])

    def test_supplied_atr_must_be_index_aligned(self):
        high, low, close = _ohlc(20, seed=4)
        bad_atr = pd.Series(1.0, index=close.index[:-1])
        with pytest.raises(ValueError, match="index-aligned"):
            supertrend(
                high, low, close, 5, 2.0,
                atr_smoothing="wilder", atr_seed="sma", rule="ta",
                atr_first_bar="hl", atr=bad_atr,
            )


class TestLagged:
    def test_shift(self):
        s = pd.Series([1.0, 2.0, 3.0])
        _assert_close(lagged(s), [np.nan, 1.0, 2.0])
        _assert_close(lagged(s, 2), [np.nan, np.nan, 1.0])


# ── Property tests ─────────────────────────────────────────────────────


def _property_frames(n: int = 60) -> dict[str, tuple[pd.Series, ...]]:
    high, low, close = _ohlc(n, seed=11)
    clean = (high, low, close)
    nan_positions = [7, 23, 24]
    h_nan = high.copy()
    l_nan = low.copy()
    c_nan = close.copy()
    h_nan.iloc[nan_positions] = np.nan
    l_nan.iloc[nan_positions] = np.nan
    c_nan.iloc[nan_positions] = np.nan
    return {"clean": clean, "nan": (h_nan, l_nan, c_nan)}


def _assert_no_lookahead(make, inputs: tuple[pd.Series, ...]) -> None:
    """Appending future bars must not change past indicator values."""
    full = make(*inputs)
    n = len(inputs[0])
    for cut in range(1, n):
        prefix_inputs = tuple(x.iloc[:cut] for x in inputs)
        prefix = make(*prefix_inputs)
        if isinstance(full, pd.Series):
            pd.testing.assert_series_equal(
                full.iloc[:cut], prefix, check_names=False,
                rtol=1e-12, atol=1e-12,
            )
            continue
        for field in ("trend", "upper_band", "lower_band", "atr", "ready"):
            pd.testing.assert_series_equal(
                getattr(full, field).iloc[:cut],
                getattr(prefix, field),
                check_names=False,
                rtol=1e-12,
                atol=1e-12,
            )


_ATR_CASES = [
    ("sma", "sma", False, None),
    ("sma", "first", False, None),
    ("sma", "sma", True, None),
    ("sma", "first", True, None),
    ("wilder", "first", False, None),
    ("wilder", "first", False, 7),
    ("wilder", "sma", False, None),
    ("wilder", "first", True, None),
    ("wilder", "sma", True, None),
    ("ema", "first", False, None),
    ("ema", "first", False, 7),
    ("ema", "sma", False, None),
    ("ema", "sma", False, 7),
    ("ema", "first", True, None),
    ("ema", "first", True, 7),
    ("ema", "sma", True, None),
    ("ema", "sma", True, 7),
]

_RMA_CASES = [
    ("first", False, None),
    ("first", False, 7),
    ("first", False, 0),
    ("first", True, None),
    ("sma", False, None),
    ("sma", True, None),
]

_EMA_CASES = [
    ("first", False, None),
    ("first", False, 7),
    ("first", False, 0),
    ("first", True, None),
    ("first", True, 7),
    ("sma", False, None),
    ("sma", False, 7),
    ("sma", True, None),
    ("sma", True, 7),
]

_RSI_CASES = [
    ("none", None),
    ("none", 7),
    ("mask", None),
    ("mask", 7),
    ("fill50", None),
    ("fill50", 7),
]

_SUPERTREND_ATR_CASES = [
    ("wilder", "sma", None, False),
    ("wilder", "first", None, False),
    ("wilder", "first", 20, False),
    ("ema", "first", None, False),
    ("ema", "sma", None, False),
    ("sma", "sma", None, False),
    ("sma", "sma", None, True),
]


class TestNoLookahead:
    @pytest.mark.parametrize("frame_kind", ["clean", "nan"])
    def test_atr(self, frame_kind):
        high, low, close = _property_frames()[frame_kind]
        for smoothing, seed, skipna, min_periods in _ATR_CASES:
            _assert_no_lookahead(
                lambda h, lo, c, smoothing=smoothing, seed=seed, min_periods=min_periods, skipna=skipna: atr(
                    h, lo, c, 14,
                    smoothing=smoothing, seed=seed, first_bar="hl",
                    min_periods=min_periods, skipna=skipna,
                ),
                (high, low, close),
            )

    @pytest.mark.parametrize("frame_kind", ["clean", "nan"])
    @pytest.mark.parametrize("seed,skipna,min_periods", _RMA_CASES)
    def test_rma(self, frame_kind, seed, skipna, min_periods):
        _, _, close = _property_frames()[frame_kind]
        _assert_no_lookahead(
            lambda c: rma(c, 10, seed=seed, min_periods=min_periods,
                          skipna=skipna),
            (close,),
        )

    @pytest.mark.parametrize("frame_kind", ["clean", "nan"])
    @pytest.mark.parametrize("seed,skipna,min_periods", _EMA_CASES)
    def test_ema(self, frame_kind, seed, skipna, min_periods):
        _, _, close = _property_frames()[frame_kind]
        _assert_no_lookahead(
            lambda c: ema(c, 10, seed=seed, min_periods=min_periods,
                          skipna=skipna),
            (close,),
        )

    @pytest.mark.parametrize("frame_kind", ["clean", "nan"])
    @pytest.mark.parametrize("flat,min_periods", _RSI_CASES)
    def test_rsi(self, frame_kind, flat, min_periods):
        _, _, close = _property_frames()[frame_kind]
        _assert_no_lookahead(
            lambda c: rsi(c, 14, min_periods=min_periods, flat=flat),
            (close,),
        )

    @pytest.mark.parametrize("frame_kind", ["clean", "nan"])
    @pytest.mark.parametrize(
        "rule", ["pine", "ta"]
    )
    @pytest.mark.parametrize(
        "atr_smoothing,atr_seed,atr_min_periods,atr_skipna",
        _SUPERTREND_ATR_CASES,
    )
    def test_supertrend(
        self, frame_kind, rule, atr_smoothing, atr_seed,
        atr_min_periods, atr_skipna,
    ):
        high, low, close = _property_frames()[frame_kind]
        _assert_no_lookahead(
            lambda h, lo, c: supertrend(
                h, lo, c, 10, 3.0,
                atr_smoothing=atr_smoothing, atr_seed=atr_seed,
                rule=rule, atr_first_bar="hl",
                atr_min_periods=atr_min_periods, atr_skipna=atr_skipna,
            ),
            (high, low, close),
        )

    @pytest.mark.parametrize("frame_kind", ["clean", "nan"])
    def test_true_range_sma_and_lagged(self, frame_kind):
        high, low, close = _property_frames()[frame_kind]
        _assert_no_lookahead(
            lambda h, lo, c: true_range(h, lo, c, first_bar="hl"),
            (high, low, close),
        )
        _assert_no_lookahead(lambda c: sma(c, 10), (close,))
        full = lagged(close)
        for cut in range(1, len(close)):
            prefix = lagged(close.iloc[:cut])
            pd.testing.assert_series_equal(
                full.iloc[:cut], prefix, check_names=False,
                rtol=1e-12, atol=1e-12,
            )


class TestWarmupNaN:
    """Warm-up bars are NaN, never 0 — per variant contract."""

    def test_sma(self):
        s = pd.Series(np.arange(30, dtype=float))
        assert sma(s, 10).iloc[:9].isna().all()
        assert sma(s, 10).iloc[9:].notna().all()

    def test_rma_seed_sma(self):
        s = pd.Series(np.arange(30, dtype=float))
        assert rma(s, 10, seed="sma").iloc[:9].isna().all()
        assert rma(s, 10, seed="sma").iloc[9:].notna().all()

    def test_atr_qc_variant(self):
        high, low, close = _ohlc(60)
        out = atr(high, low, close, 14, smoothing="wilder", seed="first",
                  first_bar="hl", min_periods=14)
        assert out.iloc[:13].isna().all()
        assert out.iloc[13:].notna().all()

    def test_atr_sma_variant(self):
        high, low, close = _ohlc(60)
        out = atr(high, low, close, 14, smoothing="sma", seed="sma",
                  first_bar="hl")
        assert out.iloc[:13].isna().all()
        assert out.iloc[13:].notna().all()

    def test_rsi_min_periods(self):
        _, _, close = _ohlc(60)
        out = rsi(close, 14, min_periods=14, flat="none")
        # delta[0] is NaN, so the 14th non-NaN gain/loss lands at index 14
        assert out.iloc[:14].isna().all()
        assert out.iloc[14:].notna().all()

    def test_ready_is_false_wherever_bands_are_nan(self):
        high, low, close = _ohlc(80, seed=6)
        for rule in ("pine", "ta"):
            result = supertrend(
                high, low, close, 10, 3.0,
                atr_smoothing="wilder", atr_seed="first", rule=rule,
                atr_first_bar="hl", atr_min_periods=15,
            )
            bandless = result.upper_band.isna() | result.lower_band.isna()
            assert not (result.ready & bandless).any()

    def test_supertrend_direction_never_zero_filled(self):
        high, low, close = _ohlc(60)
        for rule in ("pine", "ta"):
            result = supertrend(
                high, low, close, 10, 3.0,
                atr_smoothing="wilder", atr_seed="sma", rule=rule,
                atr_first_bar="hl",
            )
            assert not (result.lower_band == 0.0).any()
            assert not (result.upper_band == 0.0).any()
            assert result.trend.dropna().isin([-1.0, 1.0]).all()


class TestRollingMinMax:
    def test_rolling_min_max_warm_up_and_values(self):
        s = pd.Series([3.0, 1.0, 4.0, 1.5, 5.0, 2.0])
        assert rolling_min(s, 3).iloc[:2].isna().all()
        assert rolling_min(s, 3).iloc[2:].tolist() == [1.0, 1.0, 1.5, 1.5]
        assert rolling_max(s, 3).iloc[2:].tolist() == [4.0, 4.0, 5.0, 5.0]
        assert rolling_min(s, 1).tolist() == s.tolist()
        assert rolling_max(s, 1).tolist() == s.tolist()

    def test_rolling_min_max_reject_non_positive_window(self):
        s = pd.Series([1.0, 2.0])
        for bad in (0, -1):
            with pytest.raises(ValueError):
                rolling_min(s, bad)
            with pytest.raises(ValueError):
                rolling_max(s, bad)


def _day_frame():
    """Three existing UTC days, 6 four-hour bars each.

    Each day keeps a constant high/low across its bars (the running day range
    is then constant all day) and the closes step up through the day, so the
    day true ranges and the window means are easy to state by hand:
    day 0 TR = 0.6 (no previous day), day 1 TR = 0.9, day 2 TR = 1.5.
    """
    specs = [
        # (first close, close step, high, low)
        (100.0, 0.1, 100.4, 99.8),
        (100.6, 0.1, 101.4, 100.7),
        (101.2, 0.1, 102.0, 100.5),
    ]
    stamps, bars = [], []
    for day, (first, step, high, low) in enumerate(specs):
        for i in range(6):
            close = first + step * i
            stamps.append(pd.Timestamp(f"2024-01-{2 + day:02d} {4 * i:02d}:00", tz="UTC"))
            bars.append((close, high, low, close))
    frame = pd.DataFrame(
        {
            "timestamp": stamps,
            "open": [b[0] for b in bars],
            "high": [b[1] for b in bars],
            "low": [b[2] for b in bars],
            "close": [b[3] for b in bars],
        }
    )
    day = pd.Series(
        pd.to_datetime(frame["timestamp"], utc=True).dt.normalize().to_numpy(),
        index=frame.index,
    )
    return (
        pd.Series(frame["high"].astype(float).to_numpy(), index=frame.index),
        pd.Series(frame["low"].astype(float).to_numpy(), index=frame.index),
        pd.Series(frame["close"].astype(float).to_numpy(), index=frame.index),
        day,
    )


def _legacy_forming_group_atr(high, low, close, day, period):
    """Reference semantics: partial-day TR + the last ``period`` existing days."""
    keys = list(dict.fromkeys(day.tolist()))
    day_index = {key: i for i, key in enumerate(keys)}
    partial = []
    for bar in range(len(day)):
        current = day_index[day.iloc[bar]]
        seen = [
            (day.iloc[j], high.iloc[j], low.iloc[j], close.iloc[j])
            for j in range(bar + 1)
            if day.iloc[j] == keys[current]
        ]
        group_high = max(row[1] for row in seen)
        group_low = min(row[2] for row in seen)
        if current == 0:
            partial.append(group_high - group_low)
            continue
        prev_close = next(
            row[3]
            for row in reversed(list(zip(day, high, low, close, strict=True)))
            if row[0] == keys[current - 1]
        )
        partial.append(
            max(
                group_high - group_low,
                abs(group_high - prev_close),
                abs(group_low - prev_close),
            )
        )
    finals = {}
    for bar in range(len(day)):
        if bar + 1 == len(day) or day.iloc[bar + 1] != day.iloc[bar]:
            finals[day.iloc[bar]] = partial[bar]
    out = []
    for bar in range(len(day)):
        current = day_index[day.iloc[bar]]
        window = [
            finals[keys[i]] for i in range(max(0, current - period + 1), current)
        ]
        if len(window) < period - 1:
            out.append(np.nan)
        else:
            out.append((sum(window) + partial[bar]) / period)
    return pd.Series(out, index=day.index, dtype=float)


class TestFormingGroupAtr:
    @pytest.mark.parametrize("period", [1, 2, 3])
    def test_matches_the_reference_semantics(self, period):
        high, low, close, day = _day_frame()
        atr = forming_group_atr(high, low, close, day, period)
        reference = _legacy_forming_group_atr(high, low, close, day, period)
        pd.testing.assert_series_equal(atr, reference, check_names=False)

    def test_day_ranges_are_hand_checkable(self):
        high, low, close, day = _day_frame()
        atr = forming_group_atr(high, low, close, day, 1)
        # Day 0 TR = 0.6 (no previous day), day 1 TR = max(.7, .9, .2) = 0.9,
        # day 2 TR = max(1.5, .9, .6) = 1.5.
        for block, expected in ((slice(0, 6), 0.6), (slice(6, 12), 0.9), (slice(12, None), 1.5)):
            assert atr.iloc[block].tolist() == pytest.approx([expected] * 6)

    def test_window_spans_existing_groups_only(self):
        high, low, close, day = _day_frame()
        atr = forming_group_atr(high, low, close, day, 2)
        # Day 1 alone cannot fill a 2-group window.
        assert atr.iloc[:6].isna().all()
        # Day 2: mean(day0 TR 0.6, day1 partial 0.9) = 0.75;
        # day 3: mean(day1 TR 0.9, day2 partial 1.5) = 1.2.
        assert atr.iloc[6:12].tolist() == pytest.approx([0.75] * 6)
        assert atr.iloc[12:].tolist() == pytest.approx([1.2] * 6)

    def test_no_lookahead_across_group_boundary(self):
        high, low, close, day = _day_frame()
        full = forming_group_atr(high, low, close, day, 2)
        # The value at any bar must not depend on later bars: recomputing on
        # the prefix ending at that bar gives the same number.
        for cut in (6, 7, 12, 17):
            prefix = forming_group_atr(
                high.iloc[: cut + 1],
                low.iloc[: cut + 1],
                close.iloc[: cut + 1],
                day.iloc[: cut + 1],
                2,
            )
            assert prefix.iloc[-1] == pytest.approx(full.iloc[cut])

    def test_missing_group_key_is_refused(self):
        high, low, close, day = _day_frame()
        broken = day.copy()
        broken.iloc[3] = pd.NaT
        with pytest.raises(ValueError, match="group key"):
            forming_group_atr(high, low, close, broken, 2)
        with pytest.raises(ValueError, match="group key"):
            forming_group_true_range(high, low, close, broken)


class TestFormingGroupTrueRange:
    def test_partial_range_tracks_the_forming_group(self):
        high, low, close, day = _day_frame()
        tr = forming_group_true_range(high, low, close, day)
        assert tr.iloc[0:6].tolist() == pytest.approx([0.6] * 6)
        assert tr.iloc[6:12].tolist() == pytest.approx([0.9] * 6)
        assert tr.iloc[12:].tolist() == pytest.approx([1.5] * 6)
