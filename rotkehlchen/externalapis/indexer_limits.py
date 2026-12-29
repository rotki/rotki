import logging
import math
import time
from typing import TYPE_CHECKING, Final

from urllib3.exceptions import InvalidHeader
from urllib3.util import Retry

from rotkehlchen.concurrency import cancellable_sleep
from rotkehlchen.constants.timing import DAY_IN_SECONDS
from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.misc import RecoverableRemoteError, RemoteError
from rotkehlchen.logging import RotkehlchenLogsAdapter
from rotkehlchen.utils.rate_limiter import TokenBucket

if TYPE_CHECKING:
    from requests import Response

logger = logging.getLogger(__name__)
log = RotkehlchenLogsAdapter(logger)

# Bound cumulative sleep before handing the query to the next indexer. A provider can
# ask for a longer cooldown without holding up the caller for that whole interval.
MAX_INDEXER_BACKOFF: Final = 5
DAILY_LIMIT_PROBE_INTERVAL: Final = 600
# The urllib3 stubs predate retry_after_max in the pinned version.
_RETRY: Final = Retry(retry_after_max=DAY_IN_SECONDS)  # type: ignore[call-arg]


class IndexerRateLimiter(TokenBucket):
    """One quota per API key, shared across chains. A new key gets a new limiter so
    late responses from the previous key cannot throttle it.
    """

    _cooldown_until = 0.0
    _daily_limit = False
    overloaded_until = 0.0

    def _burst_limit(self) -> float:
        # Refilling a full burst during idle periods can immediately trigger another
        # 429 even at a very low steady rate. Pace requests until the rate recovers.
        return 1.0 if self.rps < self._target_rps else self.capacity

    def _refill(self) -> None:
        """Check the cooldown on every wakeup under the lock that consumes the token."""
        if time.monotonic() < self._cooldown_until:
            error = RemoteError if self._daily_limit else RecoverableRemoteError
            raise error(
                'Indexer is cooling down after reaching its rate limit.',
                cause=FailureCause.RATE_LIMITED,
            )

        if self._cooldown_until:
            # Allow a probe even when the cooldown is shorter than one refill.
            self.tokens = 1.0
            self.last_refill = self._cooldown_until
            self._cooldown_until = 0.0

        super()._refill()

    def pause(self, seconds: int, daily: bool) -> None:
        with self._lock:
            now = time.monotonic()
            if now >= self._cooldown_until:
                self._daily_limit = daily
                if not daily:
                    self._shrink_after_429()
            elif daily:
                self._daily_limit = True

            self._cooldown_until = max(self._cooldown_until, now + min(seconds, DAY_IN_SECONDS))


class IndexerRetry:
    """One query's retry budget, shared by HTTP 429s and throttling in HTTP 200 bodies."""

    def __init__(self, limiter: IndexerRateLimiter, retries: int) -> None:
        self.limiter = limiter
        self.retries_left = retries
        self.seconds_left = MAX_INDEXER_BACKOFF
        self.backoff = 1

    def wait(self, delay: int) -> bool:
        if self.retries_left <= 0 or delay > self.seconds_left:
            return False

        self.retries_left -= 1
        self.seconds_left -= delay
        self.backoff *= 2
        cancellable_sleep(delay)
        return True

    def rate_limited(
            self,
            message: str,
            response: Response,
            reset_after: int = 0,
            daily: bool = False,
    ) -> None:
        """Respect both Retry-After formats and any provider-specific reset interval."""
        try:
            retry_after = math.ceil(_RETRY.parse_retry_after(
                response.headers.get('Retry-After', '0'),
            ))
        except (InvalidHeader, ValueError, OverflowError, OSError):
            retry_after = 0

        if daily and max(reset_after, retry_after) <= 0:
            reset_after = DAILY_LIMIT_PROBE_INTERVAL

        delay = max(self.backoff, reset_after, retry_after)
        self.limiter.pause(delay, daily=daily)
        if daily:
            raise RemoteError(message, cause=FailureCause.RATE_LIMITED)

        if not self.wait(delay):
            raise RecoverableRemoteError(message, cause=FailureCause.RATE_LIMITED)

        log.debug('%s Retrying after %ss.', message, delay)
