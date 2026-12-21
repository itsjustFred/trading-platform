"""Helper-namespace containment tests for the PyneCore adapter (F26).

Seam under test: ``runner.engines.pynecore_adapter._compile_helper_namespace``.
The runner process must never ``exec`` arbitrary imports from generated or
user-supplied helper code; only whitelisted data-science imports are allowed.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from runner.approval_gate import (
    StrategyNotApprovedError,
    approve_strategy,
    mark_generated_strategy,
)
from runner.engines.pynecore_adapter import (
    HELPER_ALLOWED_IMPORT_ROOTS,
    HELPER_BANNED_CALL_NAMES,
    _compile_helper_namespace,
)


def test_helper_import_allowlist_is_pinned():
    """The in-process helper import whitelist is the real trust boundary.

    A new entry transitively widens what helper code can reach inside the
    runner process; this test fails on any silent addition so the change is a
    conscious, reviewed decision.
    """
    assert HELPER_ALLOWED_IMPORT_ROOTS == frozenset(
        {
            "__future__",
            "pandas",
            "numpy",
            "math",
            "statistics",
            "decimal",
            "datetime",
            "typing",
            "collections",
            "itertools",
            "functools",
            "dataclasses",
        }
    )
    # Filesystem / process / network roots must never enter the whitelist.
    assert HELPER_ALLOWED_IMPORT_ROOTS.isdisjoint(
        {"os", "sys", "pathlib", "io", "shutil", "subprocess", "socket", "json", "csv"}
    )


def test_helper_banned_call_names_are_pinned():
    """The banned-call fence must keep the reflection/IO escape hatches.

    The helper screen shares its deny list with runner.codegen_safety (the
    two lists must not drift apart), so this also pins the shared constant —
    which is a superset that also bans `input` for generated strategy code.
    """
    from runner.codegen_safety import BANNED_CALL_NAMES

    assert HELPER_BANNED_CALL_NAMES is BANNED_CALL_NAMES
    assert HELPER_BANNED_CALL_NAMES >= frozenset(
        {"eval", "exec", "compile", "open", "__import__", "globals", "locals", "vars", "breakpoint"}
    )


def test_helper_allows_pandas_import():
    source = "import pandas as pd\n\n\ndef build_trade_context(df, params):\n    return {}\n"
    namespace = _compile_helper_namespace(Path('demo_context.py'), source, strict_structure=True)
    assert callable(namespace["build_trade_context"])


def test_helper_rejects_subprocess_import():
    source = "import subprocess\n\n\ndef build_trade_context(df, params):\n    return {}\n"
    with pytest.raises(RuntimeError, match="not allowed in strategy helper code"):
        _compile_helper_namespace(Path('demo_context.py'), source, strict_structure=True)


def test_helper_rejects_every_alias_of_a_multi_alias_import():
    """`import numpy, os` must not slip through on numpy's root alone.

    import_root only returns the first alias of an ast.Import, so the helper
    screen must check every alias against the whitelist itself.
    """
    for source in (
        "import numpy, os\n",
        "import os, numpy\n",
        "import pandas as pd, socket\n",
    ):
        with pytest.raises(RuntimeError, match=r"'os'|'socket'"):
            _compile_helper_namespace(Path('demo_context.py'), source, strict_structure=True)


def test_helper_rejects_socket_and_urllib_imports():
    for source in (
        "import socket\n",
        "from urllib.request import urlopen\n",
        "import requests\n",
        "from pathlib import Path\n",
    ):
        with pytest.raises(RuntimeError, match="not allowed in strategy helper code"):
            _compile_helper_namespace(Path('demo_context.py'), source, strict_structure=True)


def test_helper_rejects_eval_and_open_calls():
    for source in (
        "def build_trade_context(df, params):\n    return {'x': eval('1+1')}\n",
        "def build_trade_context(df, params):\n    return {'x': open('/etc/passwd').read()}\n",
    ):
        with pytest.raises(RuntimeError, match="not allowed in strategy helper code"):
            _compile_helper_namespace(Path('demo_context.py'), source, strict_structure=True)


def test_helper_rejects_dunder_traversal():
    source = (
        "def build_trade_context(df, params):\n"
        "    return {'x': df.__class__.__mro__[1].__subclasses__()}\n"
    )
    with pytest.raises(RuntimeError, match="not allowed in strategy helper code"):
        _compile_helper_namespace(Path('demo_context.py'), source, strict_structure=True)


def test_helper_rejects_unknown_top_level_statements():
    source = "x = open('/etc/passwd')\n\n\ndef build_trade_context(df, params):\n    return {}\n"
    with pytest.raises(RuntimeError, match="Only imports and helper functions"):
        _compile_helper_namespace(Path('demo_context.py'), source, strict_structure=True)


def test_helper_allows_future_import_and_module_docstring():
    """Helper files keep the standard header of real strategy modules.

    `from __future__ import annotations` is the compiler-flag pseudo-module
    (inert at runtime, no attribute surface) and a leading module docstring is
    a bare string expression — neither widens what helper code can reach, so
    strict_structure must not reject them (regression: the repo's own
    qg_30min_es_breakout strategy failed helper extraction on its future
    import).
    """
    source = (
        '"""Trade-context helpers."""\n'
        "from __future__ import annotations\n"
        "\n"
        "\n"
        "def build_trade_context(df, params):\n"
        "    return {}\n"
    )
    namespace = _compile_helper_namespace(Path('demo_context.py'), source, strict_structure=True)
    assert callable(namespace["build_trade_context"])
    assert namespace["build_drawings"] is None


def test_helper_rejects_docstring_outside_module_header():
    """Only the leading expression may be a docstring — not arbitrary code."""
    source = (
        "from __future__ import annotations\n"
        "\n"
        "\n"
        '"""not a docstring"""\n'
        "\n"
        "\n"
        "def build_trade_context(df, params):\n"
        "    return {}\n"
    )
    with pytest.raises(RuntimeError, match="Only imports and helper functions"):
        _compile_helper_namespace(Path('demo_context.py'), source, strict_structure=True)


def test_helper_rejects_non_string_top_level_expression():
    """A bare call at module level is still rejected under strict_structure."""
    source = "print('hello')\n\n\ndef build_trade_context(df, params):\n    return {}\n"
    with pytest.raises(RuntimeError, match="Only imports and helper functions"):
        _compile_helper_namespace(Path('demo_context.py'), source, strict_structure=True)


def test_helper_approval_is_bound_to_the_screened_snapshot(tmp_path):
    """Survivor #8: the helper-namespace approval must bind to the screened
    snapshot (``source_bytes``), not re-read the file from disk. A generated
    helper whose disk content differs from the snapshot must be refused,
    because the disk re-read would hide the change from the gate.
    """
    helper = tmp_path / "demo_context.py"
    helper.write_text("VALUE = 'on-disk'\n", encoding="utf-8")
    mark_generated_strategy(helper, strategies_root=tmp_path)
    approve_strategy(helper, approved_by="alice", strategies_root=tmp_path)

    snapshot = b"def build_trade_context(df, params):\n    return {}\n"
    with pytest.raises(StrategyNotApprovedError):
        _compile_helper_namespace(
            helper,
            snapshot.decode("utf-8"),
            source_bytes=snapshot,
            strict_structure=True,
        )


def test_helper_exec_does_not_inherit_future_annotation_flags():
    """Survivor #9: the helper ``exec(compile(..., dont_inherit=True))`` must not
    inherit the runner module's ``from __future__ import annotations``. With
    the flag inherited, annotated helpers would see stringized annotations
    (``__annotations__["x"] == "int"``) instead of live ones.
    """
    source = (
        "def build_trade_context(df, params, x: int):\n"
        "    return {'x': x}\n"
    )
    namespace = _compile_helper_namespace(
        Path("demo_context.py"), source, source_bytes=source.encode(), strict_structure=True
    )
    builder = namespace["build_trade_context"]
    assert builder.__annotations__["x"] is int
