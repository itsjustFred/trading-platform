"""Live trading runner package."""

from typing import Any

from shared import loaded_code

# First thing any process that can submit orders does: record what it imports,
# so the promotion gate can tell loaded code from the files on disk (#736).
loaded_code.install()

# The names below are provided lazily by __getattr__, so F822 (preview) cannot see them.
__all__ = ["AlpacaLiveAdapter", "BaseLiveAdapter", "CTraderLiveAdapter"]  # noqa: F822


def __getattr__(name: str) -> Any:
    if name == "AlpacaLiveAdapter":
        from live_runner.alpaca_adapter import AlpacaLiveAdapter

        return AlpacaLiveAdapter
    if name == "BaseLiveAdapter":
        from live_runner.base_adapter import BaseLiveAdapter

        return BaseLiveAdapter
    if name == "CTraderLiveAdapter":
        from live_runner.ctrader_adapter import CTraderLiveAdapter

        return CTraderLiveAdapter
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
