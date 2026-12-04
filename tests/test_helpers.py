"""Unit tests for shared test helpers."""

from __future__ import annotations

from types import SimpleNamespace

from tests.helpers import protective_stop_price


def test_protective_stop_price_returns_finite_stop_loss():
    trade = SimpleNamespace(stop_loss=1.5, meta={})
    assert protective_stop_price(trade) == 1.5


def test_protective_stop_price_returns_finite_sizing_fallback():
    trade = SimpleNamespace(stop_loss=None, meta={"sizing_stop_loss": 2.5})
    assert protective_stop_price(trade) == 2.5


def test_protective_stop_price_rejects_nan_stop_loss():
    trade = SimpleNamespace(stop_loss=float("nan"), meta={})
    assert protective_stop_price(trade) is None


def test_protective_stop_price_rejects_nonfinite_sizing_fallback():
    trade = SimpleNamespace(stop_loss=None, meta={"sizing_stop_loss": float("inf")})
    assert protective_stop_price(trade) is None
