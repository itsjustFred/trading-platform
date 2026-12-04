"""Static MQL5 guards for ``tools/mt5_ci/*.mqh``.

MQL5 cannot be compiled on this host (the MetaEditor compile is a Windows
step), so the include is guarded textually. The checks pin the constructs
that broke or would break the last revision:

- **No local reference variables.** MQL5 allows ``&`` references only on
  function parameters — ``TE_Position &p = positions[i];`` inside a body
  is a compile error ("a reference cannot be declared in this place").
- **The trace CSV is truncated, not appended.** ``TE_TraceOpen`` must open
  with ``FILE_WRITE`` (which recreates the file at zero size) and must not
  seek to ``SEEK_END`` — a reused tester agent must never append a new
  run's rows to a previous run's file.
- **Exit price is exported on the platform's basis.** ``close_price`` is
  the volume-weighted mean of the exit deals (``exit_value`` /
  ``exit_volume``), matching ``runner.job``'s ``trades.parquet``, and the
  row carries ``contract_size`` so the reader can convert lots to units.
"""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
MQH_DIR = REPO_ROOT / "tools" / "mt5_ci"

_BLOCK_COMMENT_RE = re.compile(r"/\*.*?\*/", re.DOTALL)
_LINE_COMMENT_RE = re.compile(r"//[^\n]*")

#: ``Type &name =`` or ``Type &name =`` at end of line (init on the next
#: line). Function *parameters* never match: a reference parameter cannot
#: carry an initializer, so ``&`` followed by ``=`` only occurs in a local
#: declaration — which MQL5 does not have.
_LOCAL_REF_DECL_RE = re.compile(r"[A-Za-z_]\w*\s*&\s*[A-Za-z_]\w*\s*=(?!=)")
_LOCAL_REF_DECL_EOL_RE = re.compile(r"[A-Za-z_]\w*\s*&\s*[A-Za-z_]\w*\s*=\s*$")


def _strip_comments(text: str) -> str:
    text = _BLOCK_COMMENT_RE.sub("", text)
    return _LINE_COMMENT_RE.sub("", text)


def _mqh_files() -> list[Path]:
    return sorted(MQH_DIR.glob("*.mqh"))


def test_mqh_dir_is_not_empty() -> None:
    assert _mqh_files(), f"no .mqh files under {MQH_DIR}"


def test_no_local_reference_declarations() -> None:
    """MQL5 has no local ``&`` reference variables — fail if one appears."""
    offenders: list[str] = []
    for path in _mqh_files():
        code = _strip_comments(path.read_text(encoding="utf-8"))
        for lineno, line in enumerate(code.splitlines(), 1):
            if _LOCAL_REF_DECL_RE.search(line) or _LOCAL_REF_DECL_EOL_RE.search(line):
                offenders.append(f"{path.name}:{lineno}: {line.strip()}")
    assert not offenders, (
        "local reference declarations are not valid MQL5 (references are "
        "only allowed on function parameters):\n" + "\n".join(offenders)
    )


def test_trade_export_truncates_trace_csv() -> None:
    """The trace file must be recreated each run, never appended to."""
    text = _strip_comments((MQH_DIR / "TradeExport.mqh").read_text(encoding="utf-8"))
    assert "SEEK_END" not in text, (
        "TE_TraceOpen must not seek to end-of-file; FILE_WRITE already "
        "recreates the trace CSV at zero size"
    )
    # The lazy open must go through FILE_WRITE (truncate), not the old
    # create-then-append READ|WRITE path.
    assert re.search(r"FileOpen\(\s*name\s*,\s*FILE_WRITE", text), (
        "TE_TraceOpen must open the trace CSV with FILE_WRITE so a stale "
        "file from a previous run is truncated"
    )


def test_trade_export_exit_price_is_volume_weighted() -> None:
    """close_price must be the quantity-weighted mean of exit deals, the
    same basis runner.job uses for trades.parquet's exit_price."""
    text = (MQH_DIR / "TradeExport.mqh").read_text(encoding="utf-8")
    assert "exit_value" in text
    assert "exit_volume" in text
    assert re.search(r"exit_value\s*/\s*\w+\.exit_volume", text), (
        "exit deals must accumulate price*volume into exit_value and the "
        "emitted close_price must be exit_value / exit_volume"
    )


def test_trade_export_exports_contract_size() -> None:
    """The deals CSV must carry the symbol's contract size so the reader
    can convert MT5 lots to the platform's unit quantity."""
    text = (MQH_DIR / "TradeExport.mqh").read_text(encoding="utf-8")
    assert "SYMBOL_TRADE_CONTRACT_SIZE" in text
    assert "contract_size" in text
