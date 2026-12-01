"""Token bucket rate limiter for MeshCore requests."""
from __future__ import annotations

import asyncio
import logging
import time

_LOGGER = logging.getLogger(__name__)


class TokenBucket:
    """Token bucket rate limiter for controlling mesh request frequency.

    Allows bursts up to capacity, then enforces average rate over time.
    """

    def __init__(self, capacity: int, refill_rate_seconds: float):
        """Initialize token bucket.

        Args:
            capacity: Maximum number of tokens (burst tolerance)
            refill_rate_seconds: Seconds to add one token
        """
        self.capacity = capacity
        self.tokens: float = float(capacity)
        self.refill_rate = refill_rate_seconds
        self.last_refill = self.now()

    def now(self) -> float:
        """Return the bucket's clock; restore paths must stamp with this, not their own."""
        return time.monotonic()

    def _refill(self) -> None:
        """Refill tokens based on elapsed time since last refill.

        Runs on the monotonic clock so a system time correction cannot hand out
        a bucket's worth of credit or freeze refills. The part of the elapsed
        time that did not buy a whole token is carried forward rather than
        discarded, so repeated checks cannot starve the bucket.
        """
        elapsed = time.monotonic() - self.last_refill
        tokens_to_add = int(elapsed / self.refill_rate)
        if tokens_to_add > 0:
            self.tokens = min(float(self.capacity), round(self.tokens + tokens_to_add, 6))
            self.last_refill += tokens_to_add * self.refill_rate

    def get_tokens(self) -> int:
        """Get current whole token count (with refill applied).

        Returns:
            Current number of whole tokens available
        """
        self._refill()
        return int(self.tokens)

    def try_consume(self, tokens: float = 1, *, reserve: float = 0.0) -> bool:
        """Try to consume tokens without waiting.

        Args:
            tokens: Number of tokens to consume (default 1)
            reserve: Minimum balance that must remain after consuming

        Returns:
            True if tokens were consumed, False if not enough tokens available
        """
        self._refill()

        if self.tokens - tokens >= reserve - 1e-9:
            self.tokens = max(0.0, round(self.tokens - tokens, 6))
            return True

        return False

    async def consume(self, tokens: float = 1) -> None:
        """Consume tokens, waiting if necessary.

        If enough tokens are available, consumes immediately.
        Otherwise, waits until enough tokens have been refilled.

        Args:
            tokens: Number of tokens to consume (default 1)
        """
        self._refill()

        if self.tokens >= tokens - 1e-9:
            self.tokens = max(0.0, round(self.tokens - tokens, 6))
            return

        # Not enough tokens - calculate wait time
        tokens_needed = tokens - self.tokens
        wait_time = tokens_needed * self.refill_rate
        _LOGGER.debug(
            f"Rate limiter: need {tokens} tokens but only have {self.tokens}, "
            f"waiting {wait_time:.1f}s"
        )
        await asyncio.sleep(wait_time)

        # After waiting, refill and consume
        self._refill()
        self.tokens = max(0.0, round(self.tokens - tokens, 6))
