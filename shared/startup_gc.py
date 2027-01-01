"""Keep the garbage collector away from imported code in a short-lived command.

A backtest process loads several hundred thousand objects with pandas, numpy
and our own modules. They live until the process ends, but every full
collection walks through all of them again. An entry point pauses collection
while it imports, then moves what it has loaded out of the collector's reach.
Everything the run itself creates is collected as usual.

Only for a module that runs as ``__main__``: an importer such as the viewer
decides about its own process.
"""

from __future__ import annotations

import gc


def pause_collection() -> None:
    """Call before the heavy imports."""
    gc.disable()


def resume_without_loaded_objects() -> None:
    """Call after the imports: exempt what exists now, collect the rest again."""
    gc.freeze()
    gc.enable()
