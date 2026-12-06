"""Path containment in one place: join a caller-supplied path beneath a base.

A viewer route that turns a request value into a file path, and a script that
writes to a path an operator (or a runbook an LLM wrote) supplied, both need the
same answer to the same question: *does this value, once joined and resolved,
still name something inside the directory I meant?* Hand-written answers drifted
apart -- one checked the lexical string, another the resolved path, a third
served a path it had not checked -- and each hardening round found an alias the
previous guard missed. :func:`safe_join` is the one implementation.

What it refuses, and why:

* an **absolute** ``user_path``, because "absolute" is not the same as
  "intended": pathlib silently drops the base when joining one. Callers that
  must accept an operator-supplied absolute path (the viewer's data-file routes
  take one from the client) opt in with ``allow_absolute=True``; containment is
  then still checked against ``base``.
* **``..`` segments** in any position, even ones that would resolve back inside
  the base. A path whose written form climbs is a path whose author was
  reasoning about a directory they did not name; refusing is cheaper than
  guessing which parts were meant.
* **NUL bytes**, empty/blank paths, and ``.``: they either raise inside the
  filesystem layer or name the base itself, which is a directory, not a file.
* a result **equal to ``base``**, unless the caller passes ``allow_base=True``
  because it really does mean the directory.

Backslashes are *not* special here. On POSIX a backslash is an ordinary
filename character, so ``..\\x`` is a plain file name that cannot escape the
base; on Windows the same string is two parts, ``..`` and ``x``, and the ``..``
rule refuses it. The parts are what decide, which is why the check is written
in terms of :class:`pathlib.PurePath.parts` rather than string prefixes. Callers
that need the *same* input rejected identically on every platform (the matrix
and asset-id routes refuse separators outright) keep that as their own naming
rule before calling here.

Symlinks: the candidate is resolved, so a symlink inside ``base`` that points
outside it resolves outside and is refused. A symlink that stays inside is
accepted -- it names the same tree the caller confined itself to. Callers that
write to or delete the result refuse symlinks outright with
``refuse_symlinks=True``: a swap between check and use is then not a question of
where the link pointed. That refusal covers components *below* the base only;
``base`` and its ancestors may be symlinks, because production reaches the data
directory through one.

Rejections raise :class:`PathContainmentError`, a ``ValueError``, so callers
that already translate ``ValueError`` into their own error keep working.
"""

from __future__ import annotations

import os
import re
from pathlib import Path


class PathContainmentError(ValueError):
    """Raised when a caller-supplied path does not stay inside its base directory."""


def _refuse_symlinked_components(base: Path, parts: tuple[str, ...]) -> None:
    """Raise if any component of ``parts`` below ``base`` is a symlink."""
    current = base
    for part in parts:
        if part in {".", "..", ""}:
            continue
        current = current / part
        if current.is_symlink():
            raise PathContainmentError(
                f"refusing a path that runs through a symlink: {current}"
            )


def _below_base_parts(base: Path, resolved_base: Path, candidate: Path) -> tuple[str, ...] | None:
    """Components of ``candidate`` below the base, or None when it has none to walk.

    Lexical by necessity: the walk has to happen before ``resolve()`` or every
    symlink is already followed and the check sees nothing. A relative candidate
    is entirely below the base. An absolute one is accepted when it is spelled
    beneath the resolved base *or* beneath the base as given (a caller that
    passes ``base / name`` verbatim); anything else is outside the base, and the
    containment check refuses it without needing the walk.
    """
    if not candidate.is_absolute():
        return candidate.parts
    for root in (resolved_base, base):
        try:
            return candidate.relative_to(root).parts
        except ValueError:
            continue
    return None


def _validated_user_path(user_path: str | os.PathLike[str], *, allow_absolute: bool) -> Path:
    """Return ``user_path`` as a ``Path`` after the lexical checks.

    Everything here is decided from the written form, before the filesystem is
    consulted: text (not bytes), no NUL byte, not blank, absolute only when the
    caller asked for it, and no ``..`` segment.
    """
    if user_path is None or isinstance(user_path, bytes):
        raise PathContainmentError(f"path must be text, not {type(user_path).__name__}")
    raw = os.fspath(user_path)
    if isinstance(raw, bytes):  # pragma: no cover - os.fspath on a bytes path
        raise PathContainmentError("path must be text, not bytes")
    if "\x00" in raw:
        raise PathContainmentError(f"refusing a path containing a NUL byte: {raw!r}")
    if not raw.strip():
        raise PathContainmentError("refusing an empty path")

    try:
        candidate = Path(raw)
    except (OSError, ValueError) as exc:
        raise PathContainmentError(f"refusing an unparseable path: {raw!r}") from exc

    if candidate.is_absolute() and not allow_absolute:
        raise PathContainmentError(f"refusing an absolute path: {raw!r}")
    if ".." in candidate.parts:
        raise PathContainmentError(f"refusing a path containing '..': {raw!r}")
    return candidate


def _resolved_candidate(resolved_base: Path, candidate: Path) -> Path:
    """Resolve ``candidate`` (joined onto ``resolved_base`` when relative).

    A symlink loop or an unreadable component is a refusal, not a crash: the
    caller asked about a path this process cannot name.
    """
    joined = candidate if candidate.is_absolute() else resolved_base / candidate
    try:
        return joined.resolve()
    except (OSError, RuntimeError, ValueError) as exc:
        raise PathContainmentError(
            f"refusing a path that cannot be resolved: {candidate!s}"
        ) from exc


def safe_join(
    base: str | os.PathLike[str],
    user_path: str | os.PathLike[str],
    *,
    allow_absolute: bool = False,
    allow_base: bool = False,
    refuse_symlinks: bool = False,
) -> Path:
    """Resolve ``user_path`` beneath ``base``, refusing anything that leaves it.

    ``base`` is resolved once, so a symlinked or relative base compares
    correctly against the resolved candidate. The returned path is absolute,
    symlink-free in its final form (``resolve()`` followed it), and the same
    path the containment check approved -- callers must use it rather than
    joining again.
    """
    candidate = _validated_user_path(user_path, allow_absolute=allow_absolute)
    base_path = Path(base)
    resolved_base = base_path.resolve()
    if refuse_symlinks:
        # Only components *below* the resolved base are refused. The base
        # itself may be a symlink, and so may any of its ancestors: production
        # runs reach the data directory through one (``~/data`` -> another
        # mount), and resolving it first means that path is simply the base.
        # An absolute candidate is mapped onto the base first, so the walk
        # inspects the components that will actually be traversed.
        below = _below_base_parts(base_path, resolved_base, candidate)
        if below is not None:
            _refuse_symlinked_components(resolved_base, below)

    resolved = _resolved_candidate(resolved_base, candidate)
    if resolved == resolved_base and not allow_base:
        raise PathContainmentError(f"refusing the base directory itself: {user_path!r}")
    if not resolved.is_relative_to(resolved_base):
        raise PathContainmentError(
            f"refusing a path outside {resolved_base}: {user_path!r} resolves to {resolved}"
        )
    return resolved


_SAFE_PATH_SEGMENT_RE = re.compile(r"^[A-Za-z0-9._-]+$")


def safe_path_segment(raw_id: object) -> str:
    """Normalize a client-supplied id to a single safe path segment.

    The return value is a *segment* (never a ``Path``), and an **empty string
    means "refused"** — not "no id given". Callers treat ``""`` as "build no
    path" (:func:`shared.backtest_store.artifact_path` returns ``None`` for
    it), so an empty result is a security decision, not a value.

    Returns ``""`` for blank ids and for anything that could participate in
    path traversal: separators, ``.``/``..`` segments, and characters outside
    ``[A-Za-z0-9._-]``. The result is still only a *segment* — callers join it
    onto a base and containment-check the join (e.g. :func:`safe_join`),
    because a segment that passes here can still name a symlink.

    On the dots: ``.`` and ``..`` are refused only as *whole segments*, which
    is all a single-segment id can be — there is no separator left for them to
    mean "parent" or "self" with, and the join is contained anyway. A dot
    *inside* a name (``file.name``, ``a..b``) is a legitimate character and
    stays.
    """
    normalized = str(raw_id or "").strip()
    if not normalized or normalized in {".", ".."}:
        return ""
    if not _SAFE_PATH_SEGMENT_RE.match(normalized):
        return ""
    return normalized
