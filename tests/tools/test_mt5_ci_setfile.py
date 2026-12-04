"""Tests for tools/mt5_ci/convert_setfile.py and path_guard.py (#477/#564).

``parse_inputs``/``read_inputs`` are the seam that lets the MT5 setfile drive
BOTH sides of a parity run: the same ``{name: value}`` map feeds the native
job spec and ``inspect_report --expect-input``. ``path_guard`` confines every
CLI path to caller-approved roots.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tools.mt5_ci import convert_setfile, path_guard

_SETFILE = """\
[Tester]
Expert=demo\\DemoEA
Symbol=EURUSD_CI

; a comment inside TesterInputs is preserved by convert() but skipped here
[TesterInputs]
ATR_Period=5||5||1||50||N
Use_Candle_Close=false||false||0||true||N
Confirmation_Timeframe=15||15||1||49153||N
Entry_Time="16:30"||16:30||0||23:59||N
"""


def _utf16(text: str) -> bytes:
    return b"\xff\xfe" + text.encode("utf-16-le")


def test_decode_setfile_utf16_bom() -> None:
    assert convert_setfile.decode_setfile(_utf16(_SETFILE)) == _SETFILE


def test_decode_setfile_utf8() -> None:
    assert convert_setfile.decode_setfile(_SETFILE.encode("utf-8")) == _SETFILE


def test_parse_inputs_returns_plain_values() -> None:
    inputs = convert_setfile.parse_inputs(_SETFILE)
    assert inputs == {
        "ATR_Period": "5",
        "Use_Candle_Close": "false",
        # The optimisation tail is dropped: only the applied value remains.
        "Confirmation_Timeframe": "15",
        "Entry_Time": "16:30",
    }


def test_parse_inputs_rejects_missing_section() -> None:
    with pytest.raises(convert_setfile.SetfileError, match="TesterInputs"):
        convert_setfile.parse_inputs("[Tester]\nExpert=x\n")


def test_read_inputs_from_disk(tmp_path: Path) -> None:
    target = tmp_path / "demo.set"
    target.write_bytes(_utf16(_SETFILE))
    assert convert_setfile.read_inputs(target)["ATR_Period"] == "5"


def test_convert_still_writes_set_file(tmp_path: Path) -> None:
    out = tmp_path / "out" / "demo.set"
    convert_setfile.write_setfile(convert_setfile.convert(_SETFILE), out)
    raw = out.read_bytes()
    assert not raw.startswith(b"\xff\xfe")  # ASCII, no BOM
    assert b"ATR_Period=5\r\n" in raw
    assert b"||" not in raw


# ─── path_guard ────────────────────────────────────────────────────────────────


def test_allowed_roots_defaults_to_cwd(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.chdir(tmp_path)
    roots = path_guard.allowed_roots([])
    assert roots == (tmp_path.resolve(),)


def test_resolve_cli_path_accepts_inside_root(tmp_path: Path) -> None:
    target = tmp_path / "sub" / "file.txt"
    resolved = path_guard.resolve_cli_path(target, (tmp_path.resolve(),), "--x")
    assert resolved == target.resolve()


def test_resolve_cli_path_rejects_parent_escape(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    outside = tmp_path.parent / "outside.txt"
    with pytest.raises(path_guard.PathOutsideRoots, match="outside"):
        path_guard.resolve_cli_path(outside, (root,), "--x")


def test_resolve_cli_path_rejects_dotdot(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    target = tmp_path / ".." / "sibling.txt"
    with pytest.raises(path_guard.PathOutsideRoots):
        path_guard.resolve_cli_path(target, (root,), "--x")


def test_resolve_cli_path_custom_error_type(tmp_path: Path) -> None:
    class Custom(ValueError):
        pass

    root = tmp_path.resolve()
    target = tmp_path.parent / "nope"
    with pytest.raises(Custom):
        path_guard.resolve_cli_path(target, (root,), "--x", error=Custom)
