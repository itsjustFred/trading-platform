"""Static guards for the session setup in ``ImportCustomSymbol.mq5`` (#747).

MQL5 cannot be compiled on this host (the MetaEditor compile is a Windows
step in ``.github/workflows/backtest-mt5.yml``), so the import script is
guarded textually. A fresh custom symbol has no quote/trade sessions, so
the Strategy Tester treats every bar as outside session hours and produces
no ticks — including the Sunday-open bars the Dukascopy export carries.
``CustomSymbolSetSessionQuote`` / ``CustomSymbolSetSessionTrade`` must be
called for every day of the week and a failure must fail the import
(``FAIL`` status), not pass silently.
"""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
MQ5 = REPO_ROOT / "tools" / "mt5_ci" / "ImportCustomSymbol.mq5"

_BLOCK_COMMENT_RE = re.compile(r"/\*.*?\*/", re.DOTALL)
_LINE_COMMENT_RE = re.compile(r"//[^\n]*")


def _code() -> str:
    text = MQ5.read_text(encoding="utf-8")
    text = _BLOCK_COMMENT_RE.sub("", text)
    return _LINE_COMMENT_RE.sub("", text)


def test_import_script_sets_quote_and_trade_sessions() -> None:
    """Every custom symbol needs quote AND trade sessions covering the
    exported bars, or the tester skips them all (MQL5 docs:
    CustomSymbolSetSessionQuote/Trade; trading sessions cannot exceed
    quote sessions)."""
    code = _code()
    assert "CustomSymbolSetSessionQuote(" in code
    assert "CustomSymbolSetSessionTrade(" in code
    # The sessions must cover every day of the week — a Sunday-open bar is
    # exactly what a Mon-Fri-only schedule would still drop.
    assert re.search(r"SUNDAY.*SATURDAY|for\s*\(.*day.*SUNDAY", code, re.DOTALL), (
        "session setup must iterate ENUM_DAY_OF_WEEK from SUNDAY to "
        "SATURDAY so Sunday-open bars are covered"
    )


def test_import_script_fails_when_session_setup_fails() -> None:
    """A rejected CustomSymbolSetSession* call must surface as a FAIL
    status the workflow asserts on, not a silent 'OK'."""
    code = _code()
    session_fn = re.search(r"bool\s+SetSessions.*?\n\}", code, re.DOTALL)
    assert session_fn, "ImportCustomSymbol.mq5 must have a SetSessions helper"
    body = session_fn.group(0)
    assert "return false" in body or re.search(
        r"if\s*\(\s*!\s*CustomSymbolSetSession", body
    ), "SetSessions must check the CustomSymbolSetSession* return values"
    assert "FAIL" in code and "session" in code.lower()
