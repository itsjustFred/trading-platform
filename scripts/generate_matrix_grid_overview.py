"""Build the overview artifact of the Matrix page from a matrix output directory."""

from __future__ import annotations

import argparse
import json
import math
from datetime import datetime, timezone
from pathlib import Path
from statistics import mean, pstdev
from typing import Any

DEFAULT_BASE = Path('/mnt/block-volume-data/backtests/matrix_runner_v2')
DEFAULT_OUT = Path(__file__).resolve().parents[1] / 'frontend' / 'public' / 'matrix-grid-overview.json'
_TRADES_SUFFIX = '.trades.json'

TF_ORDER = {'1m': 1, '5m': 2, '15m': 3, '1h': 4, '4h': 5, '1d': 6}


def as_float(value, default=None):
    try:
        if value is None or isinstance(value, bool):
            return default
        out = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return out if math.isfinite(out) else default


def parse_minutes(started_at, finished_at):
    if not started_at or not finished_at:
        return None
    try:
        sd = datetime.fromisoformat(started_at.replace('+00:00', 'Z'))
        fd = datetime.fromisoformat(finished_at.replace('+00:00', 'Z'))
        return max(0, (fd - sd).total_seconds() / 60)
    except Exception:
        return None


def normal_cdf(x):
    sign = 1 if x >= 0 else -1
    ax = abs(x) / math.sqrt(2)
    t = 1 / (1 + 0.3275911 * ax)
    erf = 1 - (((((1.061405429 * t - 1.453152027) * t) + 1.421413741) * t - 0.284496736) * t + 0.254829592) * math.exp(-ax * ax)
    return 0.5 * (1 + sign * erf)


#: Statuses of a cell that has numbers; one reused by a resumed run does too.
RESULT_STATUSES = frozenset({'ok', 'skipped_existing'})


def compute_psr_from_trades(output_path: str, capital: float | None) -> float | None:
    path = Path(output_path)
    if not path.exists():
        return None
    try:
        with path.open('r', encoding='utf-8') as fh:
            payload = json.load(fh)
    except Exception:
        return None
    if not isinstance(payload, dict):
        return None
    # The run's own PSR (computed by the engine stats from the equity curve)
    # is the number the backtest page shows; the per-trade estimate below
    # annualises trade returns with a daily sqrt(252) and saturates near 1.0,
    # so it is only a fallback for artifacts written without a PSR.
    stats = payload.get('stats')
    if isinstance(stats, dict):
        undefined = stats.get('undefined_metrics')
        if 'psr' in stats or (isinstance(undefined, list) and 'psr' in undefined):
            # The engine either measured PSR or declared it undefined; an
            # estimate must not replace a declared "unknown".
            own_psr = as_float(stats.get('psr'), None)
            return own_psr if own_psr is not None and 0.0 <= own_psr <= 1.0 else None
    trades = payload.get('trades')
    if not isinstance(trades, list):
        return None
    meta_value = payload.get('meta')
    meta = meta_value if isinstance(meta_value, dict) else {}
    base_capital = as_float(meta.get('initial_capital'), None) or as_float(capital, 100000.0) or 1.0
    returns = []
    for trade in trades:
        if not isinstance(trade, dict):
            continue
        pnl = as_float(trade.get('pnl'), None)
        if pnl is None:
            continue
        returns.append(pnl / base_capital)
    n = len(returns)
    if n < 3:
        return None
    avg = mean(returns)
    std = pstdev(returns)
    if std == 0 or not math.isfinite(std):
        return None
    sharpe = avg / std * math.sqrt(252)
    skew = sum(((r - avg) / std) ** 3 for r in returns) / n
    kurt = sum(((r - avg) / std) ** 4 for r in returns) / n
    variance = (1 - skew * sharpe + ((kurt - 1) * sharpe * sharpe) / 4) / n
    if variance <= 0 or not math.isfinite(variance):
        return None
    psr = normal_cdf(sharpe / math.sqrt(variance))
    return psr if math.isfinite(psr) else None


def rejected_signal_count(output_path: str) -> int | None:
    """Entries the run refused because their stop equalled the entry price (#801).

    The engine writes ``stats.rejected_signals`` only when it refused one, so a
    readable artifact without it means 0; an unreadable one means unknown.
    """
    try:
        with Path(output_path).open('r', encoding='utf-8') as fh:
            payload = json.load(fh)
    except (OSError, json.JSONDecodeError):
        return None
    stats = payload.get('stats') if isinstance(payload, dict) else None
    if not isinstance(stats, dict):
        return None
    rejected = stats.get('rejected_signals')
    if rejected is None:
        return 0
    count = rejected.get('count') if isinstance(rejected, dict) else None
    return count if isinstance(count, int) and not isinstance(count, bool) and count >= 0 else None


def load_backtest_id(output_path: str, fallback: str | None = None) -> str:
    if not output_path:
        return fallback or ''
    path = Path(output_path)
    try:
        with path.open('r', encoding='utf-8') as fh:
            payload = json.load(fh)
    except (OSError, json.JSONDecodeError):
        return fallback or path.name.removesuffix(_TRADES_SUFFIX)
    if not isinstance(payload, dict):
        return fallback or path.name.removesuffix(_TRADES_SUFFIX)
    meta = payload.get('meta')
    if isinstance(meta, dict):
        backtest_id = str(meta.get('id') or '').strip()
        if backtest_id:
            return backtest_id
    return fallback or path.name.removesuffix(_TRADES_SUFFIX)


def safe_round(value, digits=4):
    return round(value, digits) if value is not None and math.isfinite(value) else None


def build_summary(rows):
    if not rows:
        return None
    valid_sharpe = [r['sharpe'] for r in rows if r.get('sharpe') is not None and math.isfinite(r['sharpe'])]
    valid_cagr = [r['cagr'] for r in rows if r.get('cagr') is not None and math.isfinite(r['cagr'])]
    valid_psr = [r['psr'] for r in rows if r.get('psr') is not None and math.isfinite(r['psr'])]
    valid_dd = [r['max_drawdown_pct'] for r in rows if r.get('max_drawdown_pct') is not None and math.isfinite(r['max_drawdown_pct'])]
    valid_profit = [r['net_profit_pct'] for r in rows if r.get('net_profit_pct') is not None and math.isfinite(r['net_profit_pct'])]
    best_sharpe_row = max(rows, key=lambda r: r['sharpe'] if r['sharpe'] is not None else -1e99)
    best_cagr_row = max(rows, key=lambda r: r['cagr'] if r['cagr'] is not None else -1e99)
    best_psr_row = max(rows, key=lambda r: r['psr'] if r['psr'] is not None else -1e99)
    worst_dd_row = min(rows, key=lambda r: r['max_drawdown_pct'] if r['max_drawdown_pct'] is not None else 1e99)
    best_profit_row = max(rows, key=lambda r: r['net_profit_pct'] if r['net_profit_pct'] is not None else -1e99)
    # A cell that never measured total_pnl must not be folded in as 0: the
    # sum of a subset presented as the whole is a fabricated measurement.
    pnl_total = None
    if all(
        isinstance(r.get('total_pnl'), (int, float))
        and not isinstance(r.get('total_pnl'), bool)
        and math.isfinite(r['total_pnl'])
        for r in rows
    ):
        pnl_total = safe_round(sum(float(r['total_pnl']) for r in rows), 2)
    # Same rule as total_pnl: a cell that never recorded a trade count must
    # not be folded into the headline sum as a measured zero.
    trades_total = None
    if all(
        isinstance(r.get('total_trades'), (int, float))
        and not isinstance(r.get('total_trades'), bool)
        and math.isfinite(r['total_trades'])
        for r in rows
    ):
        trades_total = sum(int(r['total_trades']) for r in rows)
    return {
        'count': len(rows),
        'total_trades': trades_total,
        'total_pnl': pnl_total,
        'avg_sharpe': safe_round(mean(valid_sharpe), 4) if valid_sharpe else None,
        'best_sharpe': safe_round(max(valid_sharpe), 4) if valid_sharpe else None,
        'best_sharpe_combo': {'symbol': best_sharpe_row['symbol'], 'timeframe': best_sharpe_row['timeframe']},
        'avg_cagr': safe_round(mean(valid_cagr), 4) if valid_cagr else None,
        'best_cagr': safe_round(max(valid_cagr), 4) if valid_cagr else None,
        'best_cagr_combo': {'symbol': best_cagr_row['symbol'], 'timeframe': best_cagr_row['timeframe']},
        'avg_psr': safe_round(mean(valid_psr), 4) if valid_psr else None,
        'best_psr': safe_round(max(valid_psr), 4) if valid_psr else None,
        'best_psr_combo': {'symbol': best_psr_row['symbol'], 'timeframe': best_psr_row['timeframe']},
        'avg_max_drawdown_pct': safe_round(mean(valid_dd), 4) if valid_dd else None,
        'worst_max_drawdown_pct': safe_round(min(valid_dd), 4) if valid_dd else None,
        'worst_drawdown_combo': {'symbol': worst_dd_row['symbol'], 'timeframe': worst_dd_row['timeframe']},
        'avg_net_profit_pct': safe_round(mean(valid_profit), 4) if valid_profit else None,
        'best_net_profit_pct': safe_round(max(valid_profit), 4) if valid_profit else None,
        'best_profit_combo': {'symbol': best_profit_row['symbol'], 'timeframe': best_profit_row['timeframe']},
        # The avg_*/best_* figures are means/extremes over the MEASURED cells
        # only; this count says how many cells contributed so a reader cannot
        # mistake a subset mean for the whole grid's.
        'measured_cells': {
            'sharpe': len(valid_sharpe),
            'cagr': len(valid_cagr),
            'psr': len(valid_psr),
            'max_drawdown_pct': len(valid_dd),
            'net_profit_pct': len(valid_profit),
        },
    }


def load_report(base: Path) -> dict[str, Any]:
    """The run report of ``base``, or one derived from its strategy directories.

    ``runner.cli matrix`` writes no ``matrix_run_report.json``; each strategy
    directory with a ``grid_summary.json`` is then a finished strategy, and the
    strategies ``matrix_summary.json`` names as skipped are listed as blocked.
    """
    path = base / 'matrix_run_report.json'
    if path.exists():
        with path.open('r', encoding='utf-8') as fh:
            return json.load(fh)
    items: list[dict[str, Any]] = []
    started: list[str] = []
    for summary_path in sorted(base.glob('*/grid_summary.json')):
        with summary_path.open('r', encoding='utf-8') as fh:
            runs = [run for run in json.load(fh).get('runs', []) if isinstance(run, dict)]
        good = sum(run.get('status') in RESULT_STATUSES for run in runs)
        started.extend(run['started_at'] for run in runs if run.get('started_at'))
        finished = max((run.get('finished_at') or '' for run in runs), default='') or None
        items.append({
            'strategy': summary_path.parent.name,
            'status': 'done',
            'ok': good,
            'failed': len(runs) - good,
            'skipped_existing': sum(run.get('status') == 'skipped_existing' for run in runs),
            'requested': len(runs),
            'trades': len(list(summary_path.parent.glob(f'*{_TRADES_SUFFIX}'))),
            'completed_at': finished,
            'updated_at': finished,
        })
    if not items:
        raise SystemExit(f'{base} holds neither a matrix_run_report.json nor a */grid_summary.json')
    matrix_summary = base / 'matrix_summary.json'
    if matrix_summary.exists():
        with matrix_summary.open('r', encoding='utf-8') as fh:
            skipped = json.load(fh).get('skipped_strategies') or []
        items.extend(
            {'strategy': entry.get('strategy'), 'status': entry.get('status'), 'blocked_reason': entry.get('error')}
            for entry in skipped
        )
    updated_at = max((item.get('updated_at') or '' for item in items), default='') or None
    return {'strategies': items, 'started_at': min(started, default=None), 'updated_at': updated_at}


def build_overview(base: Path) -> dict[str, Any]:
    """The overview payload for the matrix output directory ``base``."""
    report = load_report(base)

    symbols_seen: set[str] = set()
    strategy_summaries = {}
    rows = []
    blocked = []

    for item in report.get('strategies', []):
        strategy = item.get('strategy')
        if not strategy:
            continue
        status = item.get('status')
        if status != 'done':
            blocked.append({
                'strategy': strategy,
                'status': status,
                'ok': item.get('ok'),
                'failed': item.get('failed'),
                'requested': item.get('requested'),
                'trades': item.get('trades'),
                'blocked_reason': item.get('blocked_reason'),
                'updated_at': item.get('updated_at'),
            })
            continue
        summary_path = base / strategy / 'grid_summary.json'
        if not summary_path.exists():
            blocked.append({
                'strategy': strategy,
                'status': 'missing_grid_summary',
                'ok': item.get('ok'),
                'failed': item.get('failed'),
                'requested': item.get('requested'),
                'trades': item.get('trades'),
                'blocked_reason': f'{summary_path} not found',
                'updated_at': item.get('updated_at'),
            })
            continue
        with summary_path.open('r', encoding='utf-8') as fh:
            grid = json.load(fh)
        capital = as_float(grid.get('capital'), 100000.0)
        strategy_rows = []
        for run in grid.get('runs', []):
            if not isinstance(run, dict):
                continue
            symbol = run.get('symbol') or ''
            tf = run.get('timeframe') or ''
            symbols_seen.add(symbol)
            duration = parse_minutes(run.get('started_at'), run.get('finished_at'))
            # A failed re-run leaves the previous run's artifact in place; its
            # numbers are not this cell's.
            artifact = (run.get('output') or '') if run.get('status') in RESULT_STATUSES else ''
            psr = compute_psr_from_trades(artifact, capital)
            # grid_summary.json rows carry the canonical ``sharpe_ratio`` spelling
            # (runner/backtest_grid.py::read_backtest_stats); ``sharpe`` is only a
            # legacy fallback for artifacts written before the rename.
            sharpe = run.get('sharpe_ratio')
            if sharpe is None:
                sharpe = run.get('sharpe')
            backtest_id = str(run.get('backtest_id') or '').strip() or load_backtest_id(run.get('output') or '', run.get('run_id'))
            row = {
                'strategy': strategy,
                'status': run.get('status'),
                'symbol': symbol,
                'timeframe': tf,
                'run_id': run.get('run_id'),
                'backtest_id': backtest_id,
                'output': run.get('output'),
                'trade_data_available': bool(run.get('trade_data_available', True) and artifact),
                'started_at': run.get('started_at'),
                'finished_at': run.get('finished_at'),
                'duration_minutes': round(duration, 2) if duration is not None else None,
                'total_trades': (
                    int(run['total_trades'])
                    if isinstance(run.get('total_trades'), (int, float))
                    and not isinstance(run.get('total_trades'), bool)
                    and math.isfinite(run['total_trades'])
                    else None
                ),
                'rejected_signals': rejected_signal_count(artifact),
                'total_pnl': safe_round(as_float(run.get('total_pnl'), None), 2),
                # None, not 0: a failed cell never measured these, and a stored 0
                # would print "+0.00%" beside the cell's other em-dashes (G22).
                'net_profit_pct': safe_round(as_float(run.get('net_profit_pct'), None), 4),
                'sharpe': safe_round(as_float(sharpe, None), 4),
                'cagr': safe_round(as_float(run.get('cagr'), None), 4),
                'max_drawdown_pct': safe_round(as_float(run.get('max_drawdown_pct'), None), 4),
                'win_rate': safe_round(as_float(run.get('win_rate'), None), 4),
                'psr': safe_round(psr, 4),
                'daily_return_count': run.get('daily_return_count'),
                'returncode': run.get('returncode'),
                'matrix_csv': grid.get('matrix_csv'),
            }
            rows.append(row)
            strategy_rows.append(row)
        summary = build_summary(strategy_rows)
        if summary:
            summary.update({
                'strategy': strategy,
                'status': status,
                'ok': item.get('ok'),
                'failed': item.get('failed'),
                'skipped_existing': item.get('skipped_existing'),
                'requested': item.get('requested'),
                'trades': item.get('trades'),
                'completed_at': item.get('completed_at'),
                'updated_at': item.get('updated_at'),
                'matrix_csv': strategy_rows[0].get('matrix_csv') if strategy_rows else None,
            })
        strategy_summaries[strategy] = summary

    symbol_order = {symbol: idx for idx, symbol in enumerate(sorted(symbols_seen))}
    strategy_order = [s['strategy'] for s in strategy_summaries.values()]
    rows.sort(key=lambda r: (strategy_order.index(r['strategy']), symbol_order.get(r['symbol'], 999), TF_ORDER.get(r['timeframe'], 99), r['symbol'], r['timeframe']))
    summaries = [strategy_summaries[k] for k in sorted(strategy_summaries, key=lambda s: strategy_order.index(s))]

    return {
        'generated_at': datetime.now(timezone.utc).replace(microsecond=0, tzinfo=None).isoformat() + 'Z',
        'source': str(base),
        'report_started_at': report.get('started_at'),
        'report_updated_at': report.get('updated_at'),
        'counts': {
            'strategies_done': len(summaries),
            'strategies_blocked': len(blocked),
            'rows': len(rows),
            # A cell reused by a resumed run is a good result too.
            'ok_rows': sum(1 for r in rows if r.get('status') in RESULT_STATUSES),
            'failed_rows': sum(1 for r in rows if r.get('status') == 'failed'),
            'symbols': sorted(symbols_seen),
        },
        'strategy_summaries': summaries,
        'blocked_strategies': blocked,
        'rows': rows,
    }


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--base', type=Path, default=DEFAULT_BASE, help='matrix output directory (default: %(default)s)')
    parser.add_argument('--out', type=Path, default=DEFAULT_OUT, help='overview file to write (default: %(default)s)')
    args = parser.parse_args(argv)

    overview = build_overview(args.base)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    with args.out.open('w', encoding='utf-8') as fh:
        json.dump(overview, fh, indent=2, ensure_ascii=False)

    top = sorted(overview['rows'], key=lambda r: r['sharpe'] if r['sharpe'] is not None else -1e99, reverse=True)[:5]
    print(json.dumps({'out': str(args.out), 'counts': overview['counts'], 'top_by_sharpe': top, 'blocked': overview['blocked_strategies']}, indent=2, ensure_ascii=False))


if __name__ == '__main__':
    main()
