"""Guard for the typing-only host-member stubs on ``CTraderBrokerCloseScan``.

The stubs exist only so mypy can check ``self._…`` accesses inside the moved
scan code; at runtime ``CTraderLiveAdapter``'s own definitions must win the
MRO. If the adapter ever drops one of these helpers, attribute lookup would
silently fall through to the mixin stub and its ``NotImplementedError`` body
would become the implementation - and mypy would not object, because the stub
declares the same signature.
"""

from __future__ import annotations

from live_runner.ctrader_adapter import CTraderLiveAdapter
from live_runner.reconciliation.ctrader_scan import CTraderBrokerCloseScan

#: The helper methods the scan code calls on ``self`` that stayed on the
#: adapter (signatures copied verbatim onto the mixin for typing only).
_HOST_MEMBER_STUBS = frozenset(
    {
        "_raise_terminal_auth_from_api_error",
        "_send_request_with_refresh_retry",
        "_scale_for",
        "_symbol_name_for_id",
        "_pending_close_position_active",
        "_oldest_open_exposure_ms",
        "_positive_int",
        "_resolve_execution_price",
        "_execution_price_presence",
        "_resolve_filled_volume",
        "_resolve_execution_timestamp_ms",
        "_resolve_order_cumulative_volume",
    }
)


def test_no_scan_stub_resolves_from_the_mixin() -> None:
    for name in sorted(_HOST_MEMBER_STUBS):
        mixin_member = getattr(CTraderBrokerCloseScan, name, None)
        assert mixin_member is not None, f"{name} stub missing from the mixin"
        resolved = getattr(CTraderLiveAdapter, name)
        assert resolved is not mixin_member, (
            f"CTraderLiveAdapter.{name} resolves to the mixin typing stub; "
            "the adapter's own definition is gone"
        )
        assert resolved.__module__ == "live_runner.ctrader_adapter", (
            f"CTraderLiveAdapter.{name} resolves outside the adapter "
            f"({resolved.__module__})"
        )
