"""Indicators a strategy really uses, resolved against the run's own parameters.

The trade viewer used to guess indicators with regexes over the strategy source
and default periods (``SMA(20)``, ``EMA(12)``...), which drew lines the strategy
never computed. This module reads the strategy source with ``ast`` instead:

* calls to the shared indicator presets (``presets.donchian_channel(high, low,
  breakout)``, ``presets.ema_first_seed(close, ema_period)``...) and the
  ``close.ewm(span=N).mean()`` / ``close.rolling(N).mean()`` idioms are mapped
  to a chart series built by the *same* preset, so the line is the one the
  strategy computed;
* every numeric argument is resolved through the run's parameters
  (``params.get("atr_period", 10)`` -> the value the backtest ran with, falling
  back to the default written in the source).

It is a best-effort reading of the source, not a record of what ran: the specs
are returned for the viewer to label as *auto-detected*. The exact fix (the
strategy declaring its own plot series) needs engine changes and is out of
scope here. Only static analysis and ``shared.indicators`` run in this module;
the strategy is never imported or executed.
"""

from __future__ import annotations

import ast
import inspect
import math
from collections.abc import Callable
from typing import Any, NamedTuple

import pandas as pd

from shared.indicators import core as indicators
from shared.indicators import presets as indicator_presets


class SeriesRow(NamedTuple):
    """One chart line, as a Series so the caller owns the timestamp pairing."""

    label: str
    series: pd.Series
    pane: str
    color: str
    line_style: int = 0
    # 1 (up) / -1 (down) per bar for a line that switches sides, e.g. Supertrend.
    direction: pd.Series | None = None


STRATEGY_KIND = "STRATEGY"

# preset name -> (builder, positional index of each numeric argument)
_PRESET_BUILDERS: dict[str, tuple[str, dict[str, int]]] = {
    "donchian_channel": ("donchian", {"period": 2}),
    "ema_first_seed": ("ema", {"period": 1}),
    "ema_pine_ta": ("ema", {"period": 1}),
    "dema_pine_ta": ("dema", {"period": 1}),
    "atr_mt5_iatr": ("atr_tr", {"period": 1}),
    "atr_wilder_sma_seed": ("atr_tr", {"period": 1}),
    "atr_qc_wilder": ("atr_hlc", {"period": 3}),
    "atr_pine_ta": ("atr_hlc", {"period": 3}),
    "rsi_wilder": ("rsi", {"period": 1}),
    "rsi_wilder_masked": ("rsi", {"period": 1}),
    "rsi_wilder_fill50": ("rsi", {"period": 1}),
    "supertrend_pine_ta": ("supertrend", {"period": 3, "multiplier": 4}),
    "supertrend_pine_dema": ("supertrend", {"period": 3, "multiplier": 4}),
    "supertrend_ramjet": ("supertrend", {"period": 3, "multiplier": 4}),
    "supertrend_chart": ("supertrend", {"period": 3, "multiplier": 4}),
    "supertrend_custom_swings": ("supertrend", {"period": 3, "multiplier": 4}),
}

# Builders whose first argument is a price series that must be the close.
_CLOSE_SERIES_BUILDERS = {"ema", "dema", "rsi"}

_COLORS = {
    "donchian": "#58a6ff",
    "ema": "#f97316",
    "dema": "#f97316",
    "sma": "#d29922",
    "atr": "#fb923c",
    "rsi": "#a78bfa",
    "supertrend": "#22c55e",
}

# For a second, third ... indicator that would repeat an earlier one's colour.
_EXTRA_COLORS = ("#22d3ee", "#e879f9", "#facc15", "#94a3b8")


def distinct_color(color: str, used: set[str]) -> str:
    """``color``, or the first spare one when another indicator already has it."""
    if color not in used:
        return color
    return next((extra for extra in _EXTRA_COLORS if extra not in used), color)


def _numeric(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value) if math.isfinite(value) else None
    if isinstance(value, str) and value.strip():
        try:
            number = float(value)
        except ValueError:
            return None
        return number if math.isfinite(number) else None
    return None


class _Resolver:
    """Evaluates the small expression shapes strategies use for their parameters."""

    def __init__(self, tree: ast.AST, params: dict[str, Any]) -> None:
        self._params = params
        self._assigns: dict[str, list[ast.expr]] = {}
        self._signature = _signal_function_defaults(tree)
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        self._assigns.setdefault(target.id, []).append(node.value)
            elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value:
                self._assigns.setdefault(node.target.id, []).append(node.value)

    def resolve(self, node: ast.expr | None, depth: int = 0) -> float | None:
        if node is None or depth > 6:
            return None
        if isinstance(node, ast.Constant):
            return _numeric(node.value)
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
            inner = self.resolve(node.operand, depth + 1)
            if inner is None:
                return None
            return -inner if isinstance(node.op, ast.USub) else inner
        if isinstance(node, ast.Name):
            for candidate in self._assigns.get(node.id, []):
                value = self.resolve(candidate, depth + 1)
                if value is not None:
                    return value
            return self._resolve_argument(node.id, depth)
        if isinstance(node, ast.Subscript):
            key = _string_constant(node.slice)
            return _numeric(self._params.get(key)) if key is not None else None
        if isinstance(node, ast.Call):
            return self._resolve_call(node, depth)
        return None

    def _resolve_argument(self, name: str, depth: int) -> float | None:
        """A ``generate_signals(df, period=12)`` argument: the engine passes the
        run's parameter of that name, else the signature default applies."""
        if name not in self._signature:
            return None
        if name in self._params:
            return _numeric(self._params[name])
        return self.resolve(self._signature[name], depth + 1)

    def _resolve_call(self, node: ast.Call, depth: int) -> float | None:
        func = node.func
        name = func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else ""
        if name in {"int", "float", "abs"} and node.args:
            inner = self.resolve(node.args[0], depth + 1)
            if inner is None:
                return None
            if name == "int":
                return float(int(inner))
            return abs(inner) if name == "abs" else inner
        # params.get("k", default) / _param_int(p, "k", default): the first string
        # argument is the parameter key and the argument after it the default.
        for index, arg in enumerate(node.args):
            key = _string_constant(arg)
            if key is None:
                continue
            if key in self._params:
                value = _numeric(self._params[key])
                if value is not None:
                    return value
            default = node.args[index + 1] if index + 1 < len(node.args) else None
            if default is None:
                default = next((kw.value for kw in node.keywords if kw.arg == "default"), None)
            return self.resolve(default, depth + 1)
        return None


def _signal_function_defaults(tree: ast.AST) -> dict[str, ast.expr | None]:
    """Argument name -> default expression of the strategy's ``generate_signals``."""
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == "generate_signals":
            positional = [*node.args.posonlyargs, *node.args.args]
            defaults = node.args.defaults
            padded = [None] * (len(positional) - len(defaults)) + list(defaults)
            pairs = [*zip(positional, padded, strict=True), *zip(node.args.kwonlyargs, node.args.kw_defaults, strict=True)]
            return {argument.arg: default for argument, default in pairs}
    return {}


def _string_constant(node: ast.AST) -> str | None:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def _called_name(node: ast.Call) -> str:
    func = node.func
    if isinstance(func, ast.Attribute):
        return func.attr
    if isinstance(func, ast.Name):
        return func.id
    return ""


def _mentions_close(node: ast.AST | None) -> bool:
    return node is not None and "close" in ast.unparse(node).lower()


def _preset_spec(node: ast.Call, resolver: _Resolver) -> dict[str, Any] | None:
    name = _called_name(node)
    entry = _PRESET_BUILDERS.get(name)
    if entry is None:
        return None
    builder, positions = entry
    if builder in _CLOSE_SERIES_BUILDERS and not (node.args and _mentions_close(node.args[0])):
        return None
    keywords = {keyword.arg: keyword.value for keyword in node.keywords if keyword.arg}
    preset_fn = getattr(indicator_presets, name, None)
    preset_params = list(inspect.signature(preset_fn).parameters) if callable(preset_fn) else []
    args: dict[str, float] = {}
    for arg_name, position in positions.items():
        if position < len(node.args):
            arg_node: ast.expr | None = node.args[position]
        elif position < len(preset_params):
            arg_node = keywords.get(preset_params[position])
        else:
            arg_node = None
        value = resolver.resolve(arg_node)
        if value is None:
            return None
        args[arg_name] = value
    if args["period"] < 1 or ("multiplier" in args and args["multiplier"] <= 0):
        return None
    return {"kind": STRATEGY_KIND, "builder": builder, "preset": name, "args": args}


def _chained_mean_spec(node: ast.Call, resolver: _Resolver) -> dict[str, Any] | None:
    """``close.ewm(span=N, adjust=False).mean()`` and ``close.rolling(N).mean()``."""
    if _called_name(node) != "mean" or not isinstance(node.func, ast.Attribute):
        return None
    inner = node.func.value
    if not isinstance(inner, ast.Call) or not isinstance(inner.func, ast.Attribute):
        return None
    if not _mentions_close(inner.func.value):
        return None
    if inner.func.attr == "ewm":
        span_node = next((kw.value for kw in inner.keywords if kw.arg == "span"), None)
        span = resolver.resolve(span_node)
        if span is None or span < 1:
            return None
        adjust_node = next((kw.value for kw in inner.keywords if kw.arg == "adjust"), None)
        adjust = bool(adjust_node.value) if isinstance(adjust_node, ast.Constant) else True
        return {"kind": STRATEGY_KIND, "builder": "ewm", "preset": "ewm", "args": {"period": span}, "adjust": adjust}
    if inner.func.attr == "rolling":
        window_node = inner.args[0] if inner.args else next(
            (kw.value for kw in inner.keywords if kw.arg == "window"), None
        )
        window = resolver.resolve(window_node)
        if window is None or window < 1:
            return None
        return {"kind": STRATEGY_KIND, "builder": "sma", "preset": "rolling_mean", "args": {"period": window}}
    return None


def detect_strategy_indicators(source: str, params: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Indicator specs for the shared-indicator calls found in ``source``.

    Specs are de-duplicated by label and keep source order. An unparseable
    source, or one without recognisable indicator calls, yields ``[]`` so the
    caller can fall back to the legacy name-based detection.
    """
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    resolver = _Resolver(tree, dict(params or {}))
    specs: list[dict[str, Any]] = []
    seen: set[str] = set()
    calls = sorted(
        (node for node in ast.walk(tree) if isinstance(node, ast.Call)),
        key=lambda node: (node.lineno, node.col_offset),
    )
    for node in calls:
        spec = _preset_spec(node, resolver) or _chained_mean_spec(node, resolver)
        if spec is None:
            continue
        label = spec_label(spec)
        if label in seen:
            continue
        seen.add(label)
        specs.append(spec)
    return specs


def _fmt(value: float) -> str:
    return f"{int(value)}" if float(value).is_integer() else f"{value:g}"


def spec_label(spec: dict[str, Any]) -> str:
    """Display name carrying the parameters, e.g. ``Donchian(20)`` or ``SuperTrend(10, 3)``."""
    args = spec["args"]
    period = _fmt(args["period"])
    builder = spec["builder"]
    if builder == "donchian":
        return f"Donchian({period})"
    if builder in {"ema", "ewm"}:
        return f"EMA({period})"
    if builder == "sma":
        return f"SMA({period})"
    if builder == "dema":
        return f"DEMA({period})"
    if builder in {"atr_tr", "atr_hlc"}:
        return f"ATR({period})"
    if builder == "rsi":
        return f"RSI({period})"
    if builder == "supertrend":
        return f"SuperTrend({period}, {_fmt(args['multiplier'])})"
    return builder


def _no_preset(*_args: Any, **_kwargs: Any) -> Any:
    raise ValueError("indicator spec has no shared preset")


def active_supertrend_band(result: Any) -> pd.Series:
    """Support in an uptrend, the ratcheted resistance otherwise.

    Masked to ready bars so warm-up never draws a fabricated line.
    """
    return result.lower_band.where(result.trend == 1, result.upper_band).where(result.ready)


def compute_strategy_indicator(df: pd.DataFrame, spec: dict[str, Any]) -> list[SeriesRow]:
    """Chart series for one spec, built by the preset the strategy itself calls."""
    builder = spec["builder"]
    args = spec["args"]
    period = int(args["period"])
    label = spec_label(spec)
    high, low, close = df["high"], df["low"], df["close"]
    color = _COLORS.get(builder.split("_")[0], "#79c0ff")
    preset: Callable[..., Any] = getattr(indicator_presets, spec["preset"], _no_preset)

    if builder == "donchian":
        upper, lower = indicator_presets.donchian_channel(high, low, period)
        return [
            SeriesRow(f"Donchian Upper ({period})", upper, "overlay", color, 0),
            SeriesRow(f"Donchian Lower ({period})", lower, "overlay", color, 0),
        ]
    if builder in {"ema", "dema", "rsi"}:
        pane = "panel" if builder == "rsi" else "overlay"
        return [SeriesRow(label, preset(close, period), pane, color, 0)]
    if builder == "ewm":
        # shared.indicators only has the recursive (adjust=False) EMA. A source
        # written with pandas' default adjust=True differs from it only over the
        # first bars, which is fine for an auto-detected chart line.
        return [SeriesRow(label, indicators.ema(close, period, seed="first", min_periods=1), "overlay", color, 0)]
    if builder == "sma":
        return [SeriesRow(label, indicators.sma(close, period), "overlay", color, 0)]
    if builder == "atr_tr":
        true_range = indicators.true_range(high, low, close, first_bar="hl")
        return [SeriesRow(label, preset(true_range, period), "panel", color, 0)]
    if builder == "atr_hlc":
        return [SeriesRow(label, preset(high, low, close, period), "panel", color, 0)]
    if builder == "supertrend":
        result = preset(high, low, close, period, float(args["multiplier"]))
        return [SeriesRow(label, active_supertrend_band(result), "overlay", color, 0, result.trend)]
    return []
