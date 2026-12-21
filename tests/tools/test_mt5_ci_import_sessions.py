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


def _squeezed(pattern: str) -> str:
    match = re.search(pattern, _code(), re.DOTALL)
    assert match, f"ImportCustomSymbol.mq5 has no match for {pattern!r}"
    return re.sub(r"\s+", "", match.group(0))


def test_sessions_are_set_for_every_day_and_a_rejection_is_an_error() -> None:
    """Quote AND trade sessions, Sunday through Saturday (a Sunday-open bar is
    what a Mon-Fri schedule would still drop), and either setter's refusal
    makes ``SetSessions`` return false."""
    body = _squeezed(r"bool SetSessions\(.*?\n\}")
    call = "(symbol,(ENUM_DAY_OF_WEEK)day,0,session_from,session_to)"
    assert "for(intday=SUNDAY;day<=SATURDAY;day++)" in body
    assert (
        f"if(!CustomSymbolSetSessionQuote{call}||!CustomSymbolSetSessionTrade{call})" in body
    )
    refusal = body.split(f"CustomSymbolSetSessionTrade{call})", 1)[1]
    assert re.match(r"\{error=.*?;returnfalse;\}", refusal)


def test_a_rejected_session_fails_the_import() -> None:
    """The caller writes the FAIL status the workflow asserts on and stops."""
    caller = _squeezed(r"if\(!SetSessions\(symbol, session_error\)\).*?\n   \}")
    assert 'WriteStatus(InpStatusFile,"FAIL"+session_error);' in caller
    assert caller.endswith("TerminalClose(1);return;}")
