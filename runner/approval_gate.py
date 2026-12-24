"""SHA256-bound human review gate for LLM-generated strategy code.

Decision Record (2026-08-31): "LLM-generated strategy code requires a human
review gate before the first run. The approval must be bound to the generated
file's SHA256 hash; if the file changes after approval, it is no longer
approved."

The gate lives next to the reviewed code: approving ``strategies/<slug>/<slug>.py``
writes ``strategies/<slug>/<slug>.py.approved.json`` containing the file's
SHA256 hash, the reviewer and the timestamp. ``is_strategy_approved`` re-reads
the file at check time, so any change after approval — including a regeneration
or a hand-edit — silently invalidates the approval.
"""

from __future__ import annotations

import ast
import hashlib
import importlib.util
import json
import os
import sys
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path
from types import ModuleType
from typing import Any

from runner.codegen_safety import screen_strategy_source
from shared import loaded_code
from shared.strategy_registry import DEFAULT_STRATEGIES_DIR, strategy_slug_for_path

LEDGER_SUFFIX = ".approved.json"
GENERATED_MARKER_SUFFIX = ".generated.json"


class StrategyNotApprovedError(RuntimeError):
    """Raised when generated strategy code is not covered by a valid approval."""


def approve_strategy(
    strategy_path: Path | str,
    *,
    approved_by: str | None = None,
    strategies_root: Path | str | None = None,
) -> dict[str, Any]:
    """Record a human approval for the current content of ``strategy_path``."""
    path = Path(strategy_path)
    if not path.exists():
        raise FileNotFoundError(f"Cannot approve missing strategy file: {path}")

    reviewer = str(approved_by or "").strip()
    if not reviewer or reviewer.casefold() == "unspecified":
        raise ValueError("approved_by must identify the human reviewer")

    digest = sha256_of(path)
    generated = _has_generated_provenance(path, strategies_root)
    if generated and not _valid_generated_marker(path, strategies_root):
        raise StrategyNotApprovedError(
            f"Generated strategy provenance is missing or invalid: {path}"
        )
    record: dict[str, Any] = {
        "file": relative_name(path, strategies_root),
        "sha256": digest,
        "approved_by": reviewer,
        "approved_at": datetime.now(timezone.utc).isoformat(),
        "generated": generated,
    }
    ledger = path.with_name(path.name + LEDGER_SUFFIX)
    atomic_write_json(ledger, record)
    return record


def is_strategy_approved(
    strategy_path: Path | str,
    *,
    strategies_root: Path | str | None = None,
) -> bool:
    """True only if the file's current SHA256 hash matches the recorded approval."""
    path = Path(strategy_path)
    ledger_generated = _approval_record_declares_generated(approval_path_for(path))
    if (
        _source_declares_generated(path)
        or generated_marker_path_for(path).exists()
        or ledger_generated is True
    ):
        try:
            _valid_generated_marker(path, strategies_root)
        except StrategyNotApprovedError:
            return False
    return _matching_record(path, strategies_root) is not None


def require_approval(
    strategy_path: Path | str,
    *,
    strategies_root: Path | str | None = None,
    source_bytes: bytes | None = None,
) -> dict[str, Any]:
    """Return the matching approval record or raise ``StrategyNotApprovedError``.

    ``source_bytes`` is the snapshot a loader is about to execute; without it
    the file is hashed from disk.
    """
    path = Path(strategy_path)
    record = _matching_record(path, strategies_root, source_bytes=source_bytes)
    if record is None:
        raise StrategyNotApprovedError(
            "Strategy file is not covered by a human review approval "
            f"(approval is bound to the file's SHA256 hash): {path}"
        )
    return record


def approval_path_for(strategy_path: Path | str) -> Path:
    """Ledger path for ``strategy_path``: the file name plus ``LEDGER_SUFFIX``."""
    path = Path(strategy_path)
    return path.with_name(path.name + LEDGER_SUFFIX)


def generated_marker_path_for(strategy_path: Path | str) -> Path:
    path = Path(strategy_path)
    return path.with_name(path.name + GENERATED_MARKER_SUFFIX)


def mark_generated_strategy(
    strategy_path: Path | str,
    *,
    strategies_root: Path | str | None = None,
) -> dict[str, Any]:
    path = Path(strategy_path)
    record = {
        "file": relative_name(path, strategies_root),
        "marked_at": datetime.now(timezone.utc).isoformat(),
        "state": "awaiting_approval",
        "provenance": "auto_agent",
    }
    atomic_write_json(generated_marker_path_for(path), record)
    return record


def is_generated_strategy(strategy_path: Path | str) -> bool:
    path = Path(strategy_path)
    return generated_marker_path_for(path).exists() or _source_declares_generated(path)


def require_generated_strategy_approval(
    strategy_path: Path | str,
    *,
    strategies_root: Path | str | None = None,
    force: bool = False,
    source_bytes: bytes | None = None,
) -> dict[str, Any] | None:
    """Refuse generated strategy code that no valid approval covers.

    Provenance detection, safety screening and the hash comparison all work on
    one snapshot of the source: ``source_bytes`` when the caller is going to
    execute exactly that buffer, otherwise a single read here.
    """
    path = Path(strategy_path)
    if source_bytes is None and path.is_file():
        source_bytes = read_strategy_bytes(path)
    marker_path = generated_marker_path_for(path)
    ledger_path = approval_path_for(path)
    has_marker = marker_path.exists()
    has_ledger = ledger_path.exists()
    source_generated = _source_declares_generated(path, source_bytes)
    ledger_generated = _approval_record_declares_generated(ledger_path)
    generated_evidence = (
        has_marker
        or source_generated
        or ledger_generated is True
        or (has_ledger and ledger_generated is None)
    )

    if not generated_evidence and not force:
        return None
    if source_bytes is None:
        raise StrategyNotApprovedError(f"Generated strategy file is missing: {path}")
    if not has_marker:
        if force or source_generated or ledger_generated is not False:
            raise StrategyNotApprovedError(
                f"Generated strategy marker or provenance record is missing: {path}"
            )
        return None

    marker = _valid_generated_marker(path, strategies_root)
    if path.suffix.casefold() == ".py":
        screening = screen_strategy_source(source_bytes)
        if not screening.allowed:
            raise StrategyNotApprovedError(
                "Generated strategy failed safety screening: "
                + "; ".join(screening.messages)
            )

    effective_root = strategies_root
    if effective_root is None:
        effective_root = _marker_strategies_root(path, marker)
    return require_approval(path, strategies_root=effective_root, source_bytes=source_bytes)


def read_strategy_bytes(path: Path | str) -> bytes:
    """The one snapshot of a strategy file that is checked and then executed."""
    try:
        return Path(path).read_bytes()  # NOSONAR - operator-named strategy file
    except OSError as exc:
        raise StrategyNotApprovedError(f"Could not read strategy source: {path}") from exc


#: Module attribute holding the bytes ``execute_strategy_module`` executed.
_SOURCE_BYTES_ATTRIBUTE = "__strategy_source_bytes__"


def strategy_source_bytes(module: object) -> bytes | None:
    """The checked snapshot ``module`` was executed from.

    ``None`` for a module that did not come from ``execute_strategy_module``.
    """
    source_bytes = getattr(module, _SOURCE_BYTES_ATTRIBUTE, None)
    return source_bytes if isinstance(source_bytes, bytes) else None


#: One lock per module name, held while that module executes: two threads
#: loading the same file must not swap each other's ``sys.modules`` entry.
_MODULE_LOCKS: dict[str, threading.RLock] = {}
_MODULE_LOCKS_GUARD = threading.Lock()


def _module_lock(name: str) -> threading.RLock:
    with _MODULE_LOCKS_GUARD:
        return _MODULE_LOCKS.setdefault(name, threading.RLock())


def execute_strategy_module(
    path: Path | str,
    name_prefix: str,
    *,
    strategies_root: Path | str | None = None,
) -> ModuleType:
    """Check the approval of one source snapshot, then compile and execute it.

    The file is read once. No second disk read and no ``__pycache__`` lookup can
    put other code into the module than the bytes that were hashed.

    The module stays registered in ``sys.modules`` (``dataclasses`` and
    ``typing`` resolve annotations through it) as ``<name_prefix>_<path
    digest>``: stable per file, so reloads replace the entry instead of
    accumulating, and distinct per file, so two strategies never share one. A
    load that fails puts the previous entry back.
    """
    source_path = Path(path)
    source_bytes = read_strategy_bytes(source_path)
    require_generated_strategy_approval(
        source_path, strategies_root=strategies_root, source_bytes=source_bytes
    )
    resolved = source_path.resolve()
    digest = hashlib.sha256(os.fsencode(resolved)).hexdigest()[:8]
    module_name = f"{name_prefix}_{digest}"
    spec = importlib.util.spec_from_file_location(module_name, resolved)
    if spec is None:
        raise ImportError(f"Could not load strategy module from {source_path}")
    module = importlib.util.module_from_spec(spec)
    # dont_inherit: this module's ``from __future__`` flags must not leak into
    # the strategy.
    code = compile(source_bytes, str(resolved), "exec", dont_inherit=True)
    with _module_lock(module_name):
        previous = sys.modules.get(module_name)
        sys.modules[module_name] = module
        try:
            exec(code, module.__dict__)  # noqa: S102 - the approved snapshot
        except BaseException:  # except-kind: propagate - restore sys.modules, re-raise
            if previous is None:
                sys.modules.pop(module_name, None)
            else:
                sys.modules[module_name] = previous
            raise
        # What the promotion gate compares with the file on disk (#736).
        loaded_code.record_executed(resolved, source_bytes)
    # Set last, so strategy code cannot leave another value here.
    setattr(module, _SOURCE_BYTES_ATTRIBUTE, source_bytes)
    return module


def load_strategy_module(path: Path, strategies_dir: Path = DEFAULT_STRATEGIES_DIR) -> ModuleType:
    """Explicitly import a strategy module (executes the file) behind the approval gate.

    Only real backtest/engine runs should call this: listing or looking up
    strategies uses :func:`shared.strategy_registry.load_strategy_meta`, which parses instead.
    """
    module_name = f"strategy_{strategy_slug_for_path(path, strategies_dir).replace('-', '_')}"
    return execute_strategy_module(path, module_name, strategies_root=strategies_dir)


def _source_declares_generated(path: Path, source_bytes: bytes | None = None) -> bool:
    if path.suffix.casefold() != ".py":
        return False
    try:
        if source_bytes is None:
            source_bytes = path.read_bytes()  # NOSONAR - operator-named strategy file
        tree = ast.parse(source_bytes)
    except (OSError, SyntaxError, LookupError, ValueError):
        return False
    for node in tree.body:
        targets: list[ast.expr] = []
        if isinstance(node, ast.Assign):
            targets = node.targets
        elif isinstance(node, ast.AnnAssign):
            targets = [node.target]
        if not any(
            isinstance(target, ast.Name) and target.id == "STRATEGY_META" for target in targets
        ):
            continue
        try:
            metadata = ast.literal_eval(node.value)
        except (ValueError, TypeError, SyntaxError):
            return False
        if not isinstance(metadata, dict):
            return False
        provenance = metadata.get("provenance")
        return isinstance(provenance, dict) and provenance.get("generated") is True
    return False


def _approval_record_declares_generated(path: Path) -> bool | None:
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None
    if not isinstance(record, dict):
        return None
    value = record.get("generated")
    return value if isinstance(value, bool) else None


def _has_generated_provenance(path: Path, strategies_root: Path | str | None) -> bool:
    return generated_marker_path_for(path).exists() or _source_declares_generated(path)


def _valid_generated_marker(
    path: Path, strategies_root: Path | str | None
) -> dict[str, Any]:
    marker_path = generated_marker_path_for(path)
    if not marker_path.exists():
        raise StrategyNotApprovedError(
            f"Generated strategy marker or provenance record is missing: {path}"
        )
    try:
        record = json.loads(marker_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise StrategyNotApprovedError(
            f"Generated strategy marker is unreadable: {marker_path}"
        ) from exc
    if not isinstance(record, dict):
        raise StrategyNotApprovedError(
            f"Generated strategy marker is not a provenance record: {marker_path}"
        )
    relative = str(record.get("file") or "").strip().replace("\\", "/")
    if not relative or relative.endswith("/") or Path(relative).name != path.name:
        raise StrategyNotApprovedError(
            f"Generated strategy marker provenance does not match the file: {marker_path}"
        )
    if str(record.get("state") or "") != "awaiting_approval":
        raise StrategyNotApprovedError(
            f"Generated strategy marker has an invalid state: {marker_path}"
        )
    if str(record.get("provenance") or "") != "auto_agent":
        raise StrategyNotApprovedError(
            f"Generated strategy marker has invalid provenance: {marker_path}"
        )
    marked_at = str(record.get("marked_at") or "").strip()
    if not marked_at:
        raise StrategyNotApprovedError(
            f"Generated strategy marker has no timestamp: {marker_path}"
        )
    try:
        marked_timestamp = datetime.fromisoformat(marked_at.replace("Z", "+00:00"))
    except ValueError as exc:
        raise StrategyNotApprovedError(
            f"Generated strategy marker has an invalid timestamp: {marker_path}"
        ) from exc
    if marked_timestamp.tzinfo is None:
        raise StrategyNotApprovedError(
            f"Generated strategy marker has an invalid timestamp: {marker_path}"
        )
    if strategies_root is not None:
        if relative != relative_name(path, strategies_root):
            raise StrategyNotApprovedError(
                f"Generated strategy marker provenance does not match the file: {marker_path}"
            )
    elif len(relative.split("/")) > 1:
        derived_root = _marker_strategies_root(path, record)
        if derived_root is None or relative != relative_name(path, derived_root):
            raise StrategyNotApprovedError(
                f"Generated strategy marker provenance does not match the file: {marker_path}"
            )
    return record


def _matching_record(
    strategy_path: Path | str,
    strategies_root: Path | str | None,
    *,
    source_bytes: bytes | None = None,
) -> dict[str, Any] | None:
    path = Path(strategy_path)
    if not path.exists():
        return None

    ledger = approval_path_for(path)
    if not ledger.exists():
        return None

    try:
        record = json.loads(ledger.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(record, dict):
        return None

    # Provenance check: a ledger must name the file it is found beside. A
    # ledger copied (or left behind) for a different strategy file never
    # legitimizes this one, even if the hashes happen to match.
    reviewer = str(record.get("approved_by") or "").strip()
    if not reviewer or reviewer.casefold() == "unspecified":
        return None

    if str(record.get("file") or "") != relative_name(path, strategies_root):
        return None

    digest = (
        hashlib.sha256(source_bytes).hexdigest()
        if source_bytes is not None
        else sha256_of(path)
    )
    if str(record.get("sha256") or "") != digest:
        return None
    return record


def sha256_of(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()  # NOSONAR - operator-named strategy file


def relative_name(path: Path, strategies_root: Path | str | None) -> str:
    if strategies_root is None:
        return path.name
    try:
        return path.resolve().relative_to(Path(strategies_root).resolve()).as_posix()
    except ValueError:
        return path.name


def _marker_strategies_root(
    path: Path, record: dict[str, Any] | None = None
) -> Path | None:
    if record is None:
        marker = generated_marker_path_for(path)
        try:
            record = json.loads(marker.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            return None
    if not isinstance(record, dict):
        return None
    relative = str(record.get("file") or "").strip().replace("\\", "/")
    parts = [part for part in relative.split("/") if part]
    if len(parts) < 2:
        return None
    root = path.resolve()
    for _ in parts:
        root = root.parent
    return root


def atomic_write_json(path: Path, record: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(path.parent),
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            temporary_path = Path(handle.name)
            handle.write(json.dumps(record, indent=2, sort_keys=True) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_path, path)
        _fsync_directory(path.parent)
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


def _fsync_directory(directory: Path) -> None:
    directory_flag = getattr(os, "O_DIRECTORY", None)
    if directory_flag is None:
        return
    try:
        descriptor = os.open(str(directory), os.O_RDONLY | directory_flag)
    except OSError:
        return
    try:
        os.fsync(descriptor)
    except OSError:
        pass
    finally:
        os.close(descriptor)
