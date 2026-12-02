"""Tests for tools/mt5_ci/inject_trade_export.py.

The injector edits a *copy* of an .mq5 so the parity workflow can compile the
EA with TradeExport.mqh wired in. MQL5 cannot be compiled here, so these tests
pin the text transformation: include placement, OnDeinit hook insertion vs
append, idempotency, and the cases that must be refused or left alone.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "tools" / "mt5_ci" / "inject_trade_export.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("mt5_ci_inject_trade_export", str(SCRIPT))
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


inject_mod = _load_module()

EA_WITH_ONDEINIT = """#property copyright "x"
#property version   "1.00"
#property strict

#include <Trade\\Trade.mqh>

input int Magic_Number = 1;

int OnInit()
{
   return INIT_SUCCEEDED;
}

void OnDeinit(const int reason)
{
   IndicatorRelease(g_handle);
}

void OnTick()
{
}
"""

EA_NO_ONDEINIT = """#property strict

input int Magic_Number = 1;

int OnInit()
{
   return INIT_SUCCEEDED;
}

void OnTick()
{
}
"""

EA_BRACE_NEXT_LINE = """#include <Trade\\Trade.mqh>

void OnDeinit(const int reason)
{
   Cleanup();
}
"""

EA_ONDEINIT_IN_COMMENT = """#include <Trade\\Trade.mqh>

// void OnDeinit(const int reason) { } -- documentation only
void OnTick()
{
}
"""


def test_include_inserted_after_last_include() -> None:
    out, report = inject_mod.inject(EA_WITH_ONDEINIT)
    assert report.include_added
    assert '#include "TradeExport.mqh"' in out
    lines = out.splitlines()
    trade_include = lines.index('#include "TradeExport.mqh"')
    trade_mqh = lines.index("#include <Trade\\Trade.mqh>")
    assert trade_include == trade_mqh + 1


def test_hook_inserted_into_existing_ondeinit() -> None:
    out, report = inject_mod.inject(EA_WITH_ONDEINIT)
    assert report.ondeinit_hooked
    assert not report.ondeinit_appended
    body = out.split("void OnDeinit(const int reason)", 1)[1]
    assert "TE_OnDeinit();" in body.split("}", 1)[0]
    # The original body statement survives.
    assert "IndicatorRelease(g_handle);" in out


def test_ondeinit_appended_when_absent() -> None:
    out, report = inject_mod.inject(EA_NO_ONDEINIT)
    assert report.ondeinit_appended
    assert "void OnDeinit(const int reason)" in out
    assert "TE_OnDeinit();" in out
    # Include lands after the #property block (no #include present).
    assert '#include "TradeExport.mqh"' in out


def test_brace_on_next_line() -> None:
    out, report = inject_mod.inject(EA_BRACE_NEXT_LINE)
    assert report.ondeinit_hooked
    assert "TE_OnDeinit();" in out


def test_ondeinit_in_comment_does_not_count() -> None:
    out, report = inject_mod.inject(EA_ONDEINIT_IN_COMMENT)
    assert report.ondeinit_appended
    # Exactly one real OnDeinit definition was appended.
    assert out.count("void OnDeinit(const int reason)") == 2  # comment + appended


def test_idempotent_include() -> None:
    once, _ = inject_mod.inject(EA_WITH_ONDEINIT)
    twice, report = inject_mod.inject(once)
    assert not report.include_added
    assert twice.count("TradeExport.mqh") == once.count("TradeExport.mqh")


def test_hook_not_double_inserted() -> None:
    once, _ = inject_mod.inject(EA_WITH_ONDEINIT)
    twice, report = inject_mod.inject(once)
    assert not report.ondeinit_hooked
    assert not report.ondeinit_appended
    assert twice.count("TE_OnDeinit();") == 1
    assert any("already present" in note for note in report.notes)


def test_block_comment_ondeinit_ignored() -> None:
    src = "/*\nvoid OnDeinit(const int reason)\n{\n}\n*/\nvoid OnTick() {}\n"
    _, report = inject_mod.inject(src)
    assert report.ondeinit_appended


def test_inject_file_writes_mq5_and_mqh(tmp_path: Path) -> None:
    src = tmp_path / "MyEA.mq5"
    src.write_text(EA_WITH_ONDEINIT, encoding="utf-8")
    out_dir = tmp_path / "build"
    mq5_out, mqh_out, report = inject_mod.inject_file(src, out_dir)
    assert mq5_out == out_dir / "MyEA.mq5"
    assert mqh_out == out_dir / "TradeExport.mqh"
    assert mqh_out.read_text(encoding="utf-8").startswith("//+---")
    assert "TE_OnDeinit();" in mq5_out.read_text(encoding="utf-8")
    assert report.ondeinit_hooked


def test_utf8_bom_source(tmp_path: Path) -> None:
    src = tmp_path / "BomEA.mq5"
    src.write_text("\ufeff" + EA_NO_ONDEINIT, encoding="utf-8")
    out_dir = tmp_path / "build"
    mq5_out, _, _ = inject_mod.inject_file(src, out_dir)
    text = mq5_out.read_text(encoding="utf-8")
    assert not text.startswith("\ufeff")
    assert "TE_OnDeinit();" in text
