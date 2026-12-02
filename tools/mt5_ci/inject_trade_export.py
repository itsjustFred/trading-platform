#!/usr/bin/env python3
"""Inject ``TradeExport.mqh`` into a copy of an MT5 Expert Advisor (.mq5).

The parity workflow (#477) compiles a *copy* of ``strategies/<name>/mt5/*.mq5``
with the trade export wired in, so the original EA source is never touched.
This script performs the two mechanical edits:

1. Adds ``#include "TradeExport.mqh"`` after the last existing ``#include``
   (or after the ``#property`` block when the EA has none).
2. Ensures ``TE_OnDeinit()`` runs at the end of the test: when the EA already
   defines ``OnDeinit`` the call is inserted as the first statement of its
   body; when it does not, a minimal ``OnDeinit`` is appended.

``OnTester`` needs no hook: the tester calls it immediately before
``OnDeinit``, so the export in ``TE_OnDeinit`` still runs after it.

Cases this cannot handle fail loudly (non-zero exit, no output written) —
the injector never emits an uninstrumented EA with exit 0:

- ``OnDeinit`` defined in an *included* file rather than the .mq5 itself —
  the injector only sees the top-level source, so it appends a second
  ``OnDeinit`` and the compile fails loudly (duplicate definition).
- ``OnDeinit`` spelled through a macro (``#define ON_DEINIT ...``) — the
  regex only matches a literal ``OnDeinit(`` signature.
- A literal ``OnDeinit`` signature whose body brace cannot be found (e.g.
  the signature is a stray declaration) — :class:`InjectError`, exit 2.
- ``//`` inside a string literal on a line that also holds code — the
  comment stripper is line-based and would treat the rest of the line as a
  comment. Rare in practice; the injected output is always reviewed by the
  compile step anyway.

Usage::

    python tools/mt5_ci/inject_trade_export.py --input EA.mq5 \\
        --output-dir build/ea

Writes ``<output-dir>/<EA>.mq5`` (modified copy) and copies
``TradeExport.mqh`` next to it so the quoted include resolves.
"""

from __future__ import annotations

import argparse
import re
import shutil
import sys
from dataclasses import dataclass, field
from pathlib import Path

MQH_NAME = "TradeExport.mqh"
INCLUDE_LINE = f'#include "{MQH_NAME}"'
HOOK_CALL = "TE_OnDeinit();"

_HERE = Path(__file__).resolve().parent

#: A function definition line for OnDeinit: optional type, name, arg list,
#: optionally followed by ``{`` and the rest of a one-line body.
#: ``void OnDeinit(const int reason)`` is the canonical tester signature;
#: the arg list is not inspected because MQL5 fixes it.
_ONDEINIT_DEF_RE = re.compile(
    r"^[ \t]*(?:void|int|long|double|bool|string|datetime)\s+OnDeinit\s*"
    r"\([^;{}]*\)[ \t]*(?:\{.*)?$"
)
_INCLUDE_RE = re.compile(r"^[ \t]*#\s*include\b")
_PROPERTY_RE = re.compile(r"^[ \t]*#\s*property\b")


class InjectError(RuntimeError):
    """The EA source has an OnDeinit shape the injector cannot hook."""


@dataclass
class InjectReport:
    """What the injector changed, for logs and tests."""

    include_added: bool = False
    ondeinit_hooked: bool = False
    ondeinit_appended: bool = False
    notes: list[str] = field(default_factory=list)


def _strip_block_comments(source: str) -> list[str]:
    """Source lines with ``/* ... */`` regions removed (state carried across
    lines). ``//`` stripping happens in :func:`_code_lines`."""
    out = []
    in_block = False
    for line in source.splitlines(keepends=True):
        blank = "\n" if line.endswith("\n") else ""
        stripped = line.lstrip()
        if in_block:
            end = line.find("*/")
            if end == -1:
                out.append(blank)
                continue
            line = line[end + 2 :]
            in_block = False
            stripped = line.lstrip()
        if stripped.startswith("/*"):
            end = line.find("*/", 2)
            if end == -1:
                in_block = True
                out.append(blank)
                continue
            line = line[: line.find("/*")] + line[end + 2 :]
        out.append(line)
    return out


def _code_lines(source: str) -> list[str]:
    """Source lines with ``//`` and ``/* */`` comments blanked
    (string-literal ``//`` is a documented limitation — see the module
    docstring)."""
    out = []
    for line in _strip_block_comments(source):
        hash_pos = line.find("//")
        if hash_pos != -1:
            line = line[:hash_pos] + ("\n" if line.endswith("\n") else "")
        out.append(line)
    return out


def _find_ondeinit_body(lines: list[str]) -> tuple[int, int] | None:
    """Return (signature_line_index, open_brace_line_index) of the OnDeinit
    definition, ``(i, -1)`` when the signature is found but no usable body
    brace follows, or None when the EA does not define it in this file.

    ``lines`` is the comment-stripped view: only blank lines may sit between
    the signature and its ``{`` (comments, whitespace), and nothing may
    precede the ``{`` on its own line — otherwise the brace belongs to
    something else and the shape is refused."""
    for i, line in enumerate(lines):
        if _ONDEINIT_DEF_RE.match(line):
            return i, _scan_body_brace(lines, i)
    return None


def _scan_body_brace(lines: list[str], sig_i: int) -> int:
    """Line index of the OnDeinit body ``{`` for the signature at
    ``sig_i``: the signature line itself when it carries the brace, else
    the first non-blank line after it — and only when that line is a bare
    ``{`` opener. ``-1`` when no usable brace follows."""
    if "{" in lines[sig_i]:
        return sig_i
    for j in range(sig_i + 1, len(lines)):
        if not lines[j].strip():
            continue  # blank or comment-only line between sig and brace
        brace = lines[j].find("{")
        if brace != -1 and not lines[j][:brace].strip():
            return j
        return -1
    return -1


def _brace_column(lines: list[str], code: list[str], brace_i: int) -> int:
    """Column of the body ``{`` in the *raw* line ``lines[brace_i]``.

    ``code`` is the comment-stripped view used for detection; a ``/* */``
    comment before the brace can shift columns, so fall back to the raw
    line's single ``{`` and refuse when the position is ambiguous."""
    col = code[brace_i].find("{")
    raw = lines[brace_i]
    if col >= 0 and raw[col : col + 1] == "{":
        return col
    positions = [i for i, ch in enumerate(raw) if ch == "{"]
    if len(positions) == 1:
        return positions[0]
    raise InjectError(
        f"cannot locate the OnDeinit body brace on line {brace_i + 1}; "
        "refusing to guess where to insert the hook"
    )


def _insert_include(lines: list[str], code: list[str], report: InjectReport) -> None:
    """Add ``#include "TradeExport.mqh"`` after the last ``#include`` (or the
    ``#property`` block when the EA has none). ``lines`` and ``code`` are kept
    index-aligned — both get the same insertion."""
    if any(MQH_NAME in line for line in code if _INCLUDE_RE.match(line)):
        report.notes.append(f"{MQH_NAME} already included; include step skipped")
        return
    insert_at = None
    for i, line in enumerate(code):
        if _INCLUDE_RE.match(line):
            insert_at = i + 1
    if insert_at is None:
        for i, line in enumerate(code):
            if _PROPERTY_RE.match(line):
                insert_at = i + 1
    if insert_at is None:
        insert_at = 0
    lines.insert(insert_at, INCLUDE_LINE + "\n")
    code.insert(insert_at, INCLUDE_LINE + "\n")
    report.include_added = True


def _hook_ondeinit(lines: list[str], code: list[str], report: InjectReport) -> None:
    """Insert ``TE_OnDeinit();`` into the EA's ``OnDeinit`` body, or append a
    minimal ``OnDeinit`` when the EA does not define one in this file."""
    found = _find_ondeinit_body(code)
    if found is None:
        tail = "".join(lines)
        if not tail.endswith("\n"):
            lines.append("\n")
        lines.append(
            "\n//--- Injected by inject_trade_export.py: trade export hook\n"
            "void OnDeinit(const int reason)\n"
            "{\n"
            f"   {HOOK_CALL}\n"
            "}\n"
        )
        report.ondeinit_appended = True
        return
    _, brace_i = found
    if brace_i == -1:
        raise InjectError(
            "OnDeinit signature found but no body brace follows it; "
            "refusing to emit an EA without the TE_OnDeinit() hook"
        )
    brace_col = _brace_column(lines, code, brace_i)
    rest = lines[brace_i][brace_col + 1 :]
    if rest.strip():
        # One-line body (``{ ... }`` on the brace line): inject the call
        # inline right after the opening brace so it stays inside OnDeinit.
        lines[brace_i] = (
            lines[brace_i][: brace_col + 1] + f" {HOOK_CALL} " + rest
        )
    else:
        # Indent the call one level inside the body.
        body_line = lines[brace_i]
        indent = re.match(r"[ \t]*", body_line).group(0) + "   "
        lines.insert(brace_i + 1, f"{indent}{HOOK_CALL}\n")
    report.ondeinit_hooked = True


def inject(source: str) -> tuple[str, InjectReport]:
    """Return ``(modified_source, report)`` for one .mq5 source text.

    Raises :class:`InjectError` when an ``OnDeinit`` signature is present
    but its body cannot be hooked — callers must not emit the result."""
    report = InjectReport()
    lines = source.splitlines(keepends=True)
    code = _code_lines(source)

    # 1. #include
    _insert_include(lines, code, report)

    # 2. OnDeinit hook — skipped when a previous injection already wired it.
    if any(HOOK_CALL in line for line in code):
        report.notes.append("TE_OnDeinit() call already present; hook step skipped")
        return "".join(lines), report
    _hook_ondeinit(lines, code, report)

    return "".join(lines), report


def inject_file(input_path: Path, output_dir: Path) -> tuple[Path, Path, InjectReport]:
    """Write the injected .mq5 copy plus TradeExport.mqh; return the paths."""
    # Local CLI tool: input/output paths are explicit operator input.
    source = input_path.read_text(encoding="utf-8-sig")  # NOSONAR
    modified, report = inject(source)
    output_dir.mkdir(parents=True, exist_ok=True)  # NOSONAR
    mq5_out = output_dir / input_path.name
    mq5_out.write_text(modified, encoding="utf-8", newline="\n")  # NOSONAR
    mqh_out = output_dir / MQH_NAME
    shutil.copyfile(_HERE / MQH_NAME, mqh_out)  # NOSONAR
    return mq5_out, mqh_out, report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--input", required=True, type=Path, help="source .mq5")
    parser.add_argument(
        "--output-dir",
        required=True,
        type=Path,
        help="directory receiving the injected .mq5 copy and TradeExport.mqh",
    )
    args = parser.parse_args(argv)

    try:
        mq5_out, mqh_out, report = inject_file(args.input, args.output_dir)
    except InjectError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(f"wrote {mq5_out}")
    print(f"wrote {mqh_out}")
    print(
        f"include_added={report.include_added} "
        f"ondeinit_hooked={report.ondeinit_hooked} "
        f"ondeinit_appended={report.ondeinit_appended}"
    )
    for note in report.notes:
        print(f"note: {note}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
