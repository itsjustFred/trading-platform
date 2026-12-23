"""How often an account may rotate the token pair all cTrader accounts share.

A cTrader refresh gives every account on the pair a new token and ends their
sessions. It answers an expired token. It does not answer a broker that refuses
the account itself, and the broker's wording does not tell the two apart
reliably, whichever request it refuses. So the budget does not look at the
error: a refresh that worked is spent until the account has been quiet, that is
without a refusal, for ``AUTH_SETTLE_SECONDS``.
"""

from __future__ import annotations

import time

#: How long an account has to run without a refusal until its outage is over.
#: Not shorter than the longest wait between two connect attempts.
AUTH_SETTLE_SECONDS = 15 * 60.0

#: A spent budget allows another refresh after this time even if the account
#: never became quiet: the token of an account that stays refused for weeks can
#: expire meanwhile, and nothing else would replace it.
REFRESH_REOPEN_SECONDS = 24 * 60 * 60.0


class TokenRefreshBudget:
    """One successful token refresh per auth outage of one account."""

    def __init__(self) -> None:
        self._spent_at: float | None = None
        self._quiet_since = time.monotonic()
        #: The refresh token of the last refresh, to recognise our own pair.
        self.granted_refresh_token = ""

    def available(self) -> bool:
        return (
            self._spent_at is None
            or time.monotonic() - self._spent_at >= REFRESH_REOPEN_SECONDS
        )

    def spend(self, refresh_token: str) -> None:
        """The broker granted a new pair."""
        self.granted_refresh_token = refresh_token
        self._spent_at = time.monotonic()
        self.restart_quiet_period()

    def restart_quiet_period(self) -> None:
        """The account connected, was refused, or stops being blocked."""
        self._quiet_since = time.monotonic()

    def is_settled(self) -> bool:
        return time.monotonic() - self._quiet_since >= AUTH_SETTLE_SECONDS

    def reset(self) -> None:
        self._spent_at = None
