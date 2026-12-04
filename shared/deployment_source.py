"""The one normaliser for the two live-deployment signal-source columns.

``live_deployments`` stores the signal source twice — ``signal_source`` and
``signal_source_type`` — and before improvement-run G05 three copies of the
reconciliation rule lived in ``shared.database`` (the write path, the row
serializer and the read path), each free to drift. This module holds the single
definition; every reader and writer of the pair goes through it.

The rule is the historical *write* semantics: an unrecognised ``type`` falls
back to a recognised ``name`` (else ``internal``); an ``internal`` type with a
``discord`` name is promoted to ``discord`` (the name is the explicit choice);
a ``name`` outside the vocabulary falls back to the reconciled type. The two
columns can still disagree in stored rows (e.g. ``discord``/``internal``);
callers that need one fact read ``signal_source``, exactly as the daemon's
routing gates always have.
"""

from __future__ import annotations

#: The values the two columns recognise. ``discord`` is retired (no runner
#: ingests it) but stored rows still carry it, so it stays recognised here.
KNOWN_SIGNAL_SOURCE_VALUES = frozenset({"internal", "discord"})


def resolve_signal_source_columns(
    signal_source_name: object, signal_source_type: object
) -> tuple[str, str]:
    """Reconcile ``(signal_source, signal_source_type)`` into ``(type, name)``.

    ``signal_source_name`` is the ``signal_source`` column (the source *name*),
    ``signal_source_type`` the ``signal_source_type`` column (the *type*); the
    parameter names say which is which because the columns alone do not.

    Both return values are guaranteed members of
    :data:`KNOWN_SIGNAL_SOURCE_VALUES`; unrecognised spellings collapse to
    ``internal`` rather than raising, because stored rows are rehydrated
    through this on every read and one bad row must not break the listing.
    """
    source_type = str(signal_source_type or "").lower()
    source_name = str(signal_source_name or "").lower()
    if source_type not in KNOWN_SIGNAL_SOURCE_VALUES:
        source_type = (
            source_name
            if source_name in KNOWN_SIGNAL_SOURCE_VALUES
            else "internal"
        )
    elif source_type == "internal" and source_name == "discord":
        source_type = "discord"
    source_name = (
        source_name if source_name in KNOWN_SIGNAL_SOURCE_VALUES else source_type
    )
    return source_type, source_name
