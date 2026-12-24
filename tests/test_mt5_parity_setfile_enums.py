"""``scripts/mt5_parity.py::_SETFILE_ENUM_VALUES`` against the EAs and strategies (#761).

The map repeats by hand what the EA source (input names, enum members, codes) and
the native normaliser (accepted spellings) already say. These tests read both real
sides, so a new enum-typed EA input or a renamed native value fails here.

What is scanned, and what is left out:

* Only the ``.mq5``/``.mqh`` sources under ``strategies/<name>/``. A ``.set`` file
  can only set inputs the EA declares, and does not say which are enums.
* A strategy without an EA has no MT5 setfile, so the map cannot apply to it.
* An EA without enum inputs (``donchian_breakout_atr``) needs no map entry and no
  normaliser. It is still scanned, so an enum input added later is caught.
* ``ENUM_TIMEFRAMES`` inputs are translated by ``_setfile_timeframe``, not the map,
  and have no native normaliser. Only the translation is checked.
"""

from __future__ import annotations

import importlib
import re
from collections.abc import Callable
from pathlib import Path
from typing import NamedTuple

import pytest

from scripts import mt5_parity
from tools.mt5_ci import convert_setfile

STRATEGIES = Path(__file__).resolve().parents[1] / "strategies"

#: Strings are matched too, so a ``//`` or ``/*`` inside one starts no comment.
_STRING_OR_COMMENT = re.compile(
    r'"(?:\\.|[^"\\\n])*"|/\*.*?\*/|//[^\n]*', re.DOTALL
)
#: One name per declaration; the comma in a colour literal (``C'1,2,3'``) is fine.
_INPUT = re.compile(
    r"^\s*s?input\s+(?!group\b)(\w+)\s+(\w+)\s*(?:=(?:C'[^']*'|[^,;])*)?;", re.MULTILINE
)
_INPUT_KEYWORD = re.compile(r"\bs?input\b(?!\s+group\b)")
_ENUM = re.compile(r"\benum\s+(\w+)\s*\{(.*?)\}", re.DOTALL)
#: Every non-enum type MQL5 allows for an input. Any other type counts as an enum,
#: so an enum declared where this test does not look is reported, not skipped.
_PLAIN_TYPES = frozenset(
    "bool char uchar short ushort int uint long ulong float double string color datetime".split()
)


class EaInput(NamedTuple):
    strategy: str
    name: str
    type: str
    members: dict[str, int]  # empty for a type the EA source does not declare


def _enum_members(body: str) -> dict[str, int]:
    """``NAME = code`` pairs; a member without a code is the previous one plus 1."""
    members: dict[str, int] = {}
    code = -1
    for item in filter(None, map(str.strip, body.split(","))):
        name, _, value = item.partition("=")
        code = int(value) if value else code + 1
        members[name.strip()] = code
    return members


def _code(text: str) -> str:
    """The source without comments, every string emptied."""
    return _STRING_OR_COMMENT.sub(lambda m: '""' if m[0][0] == '"' else "", text)


def _inputs(text: str) -> list[tuple[str, str]]:
    """``(type, name)`` per input; refuses a source with one ``_INPUT`` cannot read."""
    found = _INPUT.findall(text)
    keywords = len(_INPUT_KEYWORD.findall(text))
    assert len(found) == keywords, (
        f"{keywords} input declarations, but only {len(found)} could be read: "
        "write one `input <type> <name> = <value>;` per line, or extend _INPUT"
    )
    return found


def _scan() -> list[EaInput]:
    sources: dict[str, str] = {}
    for path in sorted(STRATEGIES.rglob("*.mq[5h]")):
        strategy = path.relative_to(STRATEGIES).parts[0]
        text = convert_setfile.decode_setfile(path.read_bytes())
        sources[strategy] = sources.get(strategy, "") + _code(text) + "\n"
    inputs = []
    for strategy, text in sources.items():
        enums = {name: _enum_members(body) for name, body in _ENUM.findall(text)}
        inputs += [
            EaInput(strategy, name, type_, enums.get(type_, {}))
            for type_, name in _inputs(text)
        ]
    return inputs


INPUTS = _scan()
TIMEFRAME_INPUTS = [i for i in INPUTS if i.type == "ENUM_TIMEFRAMES"]
ENUM_INPUTS = [
    i for i in INPUTS if i.type not in _PLAIN_TYPES and i.type != "ENUM_TIMEFRAMES"
]


def _id(ea_input: EaInput) -> str:
    return f"{ea_input.strategy}-{ea_input.name}"


def _normaliser(ea_input: EaInput) -> Callable[[object], str]:
    """``_normalize_<input>`` in ``strategies/<name>/<name>.py``."""
    module = importlib.import_module(f"strategies.{ea_input.strategy}.{ea_input.strategy}")
    name = f"_normalize_{ea_input.name.lower()}"
    normaliser = getattr(module, name, None)
    assert normaliser is not None, (
        f"{module.__name__} has no {name}() for the EA's enum input {ea_input.name}"
    )
    return normaliser


def test_scan_finds_the_inputs_known_today() -> None:
    """Without this, a broken scan would parametrize the tests below with nothing."""
    ivb = "intraday_volatility_breakout"
    assert {(i.strategy, i.name) for i in ENUM_INPUTS} >= {
        (ivb, "Regime_Filter_Mode"),
        (ivb, "Trade_Direction"),
    }
    assert (ivb, "Confirmation_Timeframe") in {(i.strategy, i.name) for i in TIMEFRAME_INPUTS}
    # No enum inputs, but its plain ones prove that the EA was read.
    assert ("donchian_breakout_atr", "InpBreakout") in {(i.strategy, i.name) for i in INPUTS}
    with_ea = {p.relative_to(STRATEGIES).parts[0] for p in STRATEGIES.rglob("*.mq5")}
    assert {i.strategy for i in INPUTS} == with_ea, "an EA was read without finding any input"


@pytest.mark.parametrize(
    "source",
    [
        "input int A = 1; input ENUM_MODE B = X;",
        "input ENUM_MODE A = X, B = Y;",
        "input const ENUM_MODE B = X;",
        "input MODE_MACRO(B);",
    ],
    ids=["two-on-a-line", "comma-list", "const", "macro"],
)
def test_an_input_the_scan_cannot_read_is_refused(source: str) -> None:
    """Skipped silently, it would be missing from the map without a failure."""
    with pytest.raises(AssertionError, match="could be read"):
        _inputs(_code(source))


def test_comments_and_strings_do_not_hide_or_add_inputs() -> None:
    source = '''
input group "input settings"
// input int Old = 1;
input string Url = "http://x/*"; // input comment
input ENUM_MODE Mode = X; /* input */
input color Line = C'1,2,3';
'''
    assert _inputs(_code(source)) == [
        ("string", "Url"),
        ("ENUM_MODE", "Mode"),
        ("color", "Line"),
    ]


@pytest.mark.parametrize("ea_input", ENUM_INPUTS, ids=_id)
def test_map_covers_the_ea_enum(ea_input: EaInput) -> None:
    where = f"{ea_input.strategy}: EA input {ea_input.name} ({ea_input.type})"
    assert ea_input.members, f"{where}: enum declaration not found in the EA source"
    assert ea_input.name in mt5_parity._SETFILE_ENUM_VALUES, (
        f"{where} is missing from _SETFILE_ENUM_VALUES in scripts/mt5_parity.py"
    )
    mapped = set(mt5_parity._SETFILE_ENUM_VALUES[ea_input.name])
    # Translation looks names up in upper case.
    assert mapped == {member.upper() for member in ea_input.members}, (
        f"{where}: _SETFILE_ENUM_VALUES names differ from the EA's enum"
    )
    codes = mt5_parity._SETFILE_ENUM_CODES.get(ea_input.name, frozenset())
    assert codes == set(ea_input.members.values()), (
        f"{where}: _SETFILE_ENUM_CODES differs from the EA's enum"
    )


@pytest.mark.parametrize("ea_input", ENUM_INPUTS, ids=_id)
def test_native_normaliser_accepts_the_mapped_values(ea_input: EaInput) -> None:
    """The mapped name and the EA's code must normalise to the same native value.

    The normalisers return unknown input verbatim instead of raising, so "accepted"
    is shown by agreement with the code, which also catches two swapped entries.
    """
    normalise = _normaliser(ea_input)
    # By code, not by name: an MQL5 enum may give two names the same code.
    natives = {code: normalise(str(code)) for code in ea_input.members.values()}
    assert len(set(natives.values())) == len(natives), (
        f"{ea_input.strategy}: the native normaliser reads two {ea_input.name} codes "
        f"as the same value: {natives}"
    )
    enum_map = mt5_parity._SETFILE_ENUM_VALUES.get(ea_input.name, {})
    for member, code in ea_input.members.items():
        native = normalise(str(code))
        assert native != str(code), (
            f"{ea_input.strategy}: native {ea_input.name} does not know code {code} ({member})"
        )
        mapped = enum_map.get(member.upper())
        assert mapped is not None, f"{ea_input.name}: {member} is not in _SETFILE_ENUM_VALUES"
        assert normalise(mapped) == native, (
            f"{ea_input.strategy}: _SETFILE_ENUM_VALUES maps {ea_input.name}={member} to "
            f"{mapped!r}, but the native normaliser reads code {code} as {native!r}"
        )


def test_map_has_no_entry_without_an_ea_input() -> None:
    used = {i.name for i in ENUM_INPUTS}
    assert set(mt5_parity._SETFILE_ENUM_VALUES) <= used, "_SETFILE_ENUM_VALUES: input in no EA"
    assert set(mt5_parity._SETFILE_ENUM_CODES) <= used, "_SETFILE_ENUM_CODES: input in no EA"


@pytest.mark.parametrize("ea_input", TIMEFRAME_INPUTS, ids=_id)
def test_timeframe_inputs_are_translated(ea_input: EaInput) -> None:
    for value in ("PERIOD_M15", "15"):
        assert mt5_parity._setfile_native_value(ea_input.name, value) == "15m", (
            f"{ea_input.strategy}: ENUM_TIMEFRAMES input {ea_input.name} is not translated "
            "by _setfile_native_value in scripts/mt5_parity.py"
        )
