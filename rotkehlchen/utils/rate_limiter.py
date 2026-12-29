import time
from threading import Semaphore
from typing import TYPE_CHECKING, Final, Self

from rotkehlchen.concurrency import cancellable_sleep, checkpoint

if TYPE_CHECKING:
    from types import TracebackType

# Hysteresis: don't churn the bucket on every response. Only update when the
# observed rate differs from the current by at least this fraction.
_UPDATE_THRESHOLD: Final = 0.10
# Floor that shrink_after_429 won't drop below. Stops a misbehaving upstream
# from pinning us at zero throughput.
_MIN_RPS_FLOOR: Final = 0.5
# Quiet window after a 429 before a successful call nudges rps back toward its target,
# and the multiplier applied per quiet window until the target is restored.
_RECOVERY_INTERVAL_S: Final = 60.0
_RECOVERY_FACTOR: Final = 1.5


class TokenBucket:
    """Token-bucket rate limiter.

    Think of it as a bucket holding `capacity` tokens. Each `acquire()` call
    consumes one token; if the bucket is empty, the caller sleeps until a
    token is available. The bucket refills
    continuously at `rps` (requests per second) tokens per second, up to
    `capacity`.

    The two parameters control different things:
    - `rps`: the steady-state rate — how many calls per second are allowed
      on average over time. This is the long-term throughput ceiling. For
      example, `rps=5` means after the bucket is drained, callers proceed
      at roughly one per 200ms.
    - `capacity`: the burst allowance — how many calls can fire back-to-back
      after a quiet period before pacing kicks in. A larger capacity lets
      short bursts (e.g. fanning out a parallel call across many chains)
      go through instantly; a smaller one spreads the same calls evenly.

    This gates operations across all greenlets that share the same instance
    — required when parallelizing calls against a shared upstream that has
    its own rate limit (e.g. etherscan-v2's single key across all EVM
    chains).

    Rates can be adjusted at runtime via widen() (when a probe reveals a
    higher tier), shrink_after_429() (when the upstream pushes back), and
    reset() (e.g. when the user changes their API key and we no longer
    trust the previously-discovered rate).
    """

    def __init__(self, rps: float, capacity: int, minimum_rps: float = _MIN_RPS_FLOOR) -> None:
        if rps <= 0:
            raise ValueError(f'rps must be positive, got {rps}')
        if capacity < 1:
            raise ValueError(f'capacity must be >= 1, got {capacity}')
        if minimum_rps <= 0:
            raise ValueError(f'minimum_rps must be positive, got {minimum_rps}')
        self.rps = rps
        self._target_rps = rps
        self._last_429_at: float | None = None
        self.minimum_rps = minimum_rps
        self.capacity = float(capacity)
        self.tokens = float(capacity)
        self.last_refill = time.monotonic()
        self._lock = Semaphore()

    def _burst_limit(self) -> float:
        """Maximum tokens available at once, checked under the bucket lock."""
        return self.capacity

    def _refill(self) -> None:
        now = time.monotonic()
        self.tokens = min(self._burst_limit(), self.tokens + (now - self.last_refill) * self.rps)
        self.last_refill = now

    def charge(self, weight: int) -> None:
        """Consume `weight` tokens without waiting, for a cost only known after the work is
        done. The balance may go negative, in which case the next acquire waits until it has
        refilled, so the debt is paid by whoever comes next instead of by the current caller."""
        with self._lock:
            self._refill()
            self.tokens -= weight

    def acquire(self, weight: int = 1) -> None:
        """Block until `weight` tokens are available, then consume them. Sleeping is a
        cancellation checkpoint, so a cancelled task does not wait for a token.
        The explicit checkpoint covers the fast path: with a full bucket a
        cancelled request loop would otherwise never sleep and keep querying.
        A weight above the capacity is capped to it, since it could never be satisfied."""
        checkpoint()
        while True:
            with self._lock:
                self._refill()
                if self.tokens >= (needed := min(weight, self._burst_limit())):
                    self.tokens -= needed
                    return
                wait_s = (needed - self.tokens) / self.rps

            cancellable_sleep(wait_s)

    def widen(self, observed_rps: float, observed_capacity: int | None = None) -> bool:
        """Raise rps and (optionally) capacity towards observed values.

        Never shrinks. Used when a probe reveals that the upstream allows
        more throughput than we are currently using. Returns True if
        anything actually changed.
        """
        if observed_rps <= 0:
            return False

        with self._lock:
            changed = False
            if observed_rps > self.rps * (1 + _UPDATE_THRESHOLD):
                self.rps = observed_rps
                self._target_rps = max(self._target_rps, observed_rps)
                changed = True
            if observed_capacity is not None and observed_capacity > self.capacity:
                self.capacity = float(observed_capacity)
                changed = True
            return changed

    def shrink_after_429(self) -> None:
        """Halve rps (with a floor) after a 429, never raising it. Capacity untouched."""
        with self._lock:
            self._shrink_after_429()

    def _shrink_after_429(self) -> None:
        """Apply the rate change while holding the bucket lock."""
        self.rps = min(self.rps, max(self.minimum_rps, self.rps / 2))
        self._last_429_at = time.monotonic()

    def note_success(self, recovery_interval_s: float = _RECOVERY_INTERVAL_S) -> None:
        """Step rps back toward the target rate after a quiet window without 429s."""
        with self._lock:
            if self._last_429_at is None or self.rps >= self._target_rps:
                self._last_429_at = None
                return
            now = time.monotonic()
            if now - self._last_429_at < recovery_interval_s:
                return
            self.rps = min(self._target_rps, self.rps * _RECOVERY_FACTOR)
            self._last_429_at = None if self.rps >= self._target_rps else now

    def reset(self, rps: float, capacity: int, minimum_rps: float | None = None) -> None:
        """Hard-set rps and capacity (e.g. after an API key change)."""
        if rps <= 0 or capacity < 1:
            raise ValueError(f'invalid reset values: {rps=}, {capacity=}')
        if minimum_rps is not None and minimum_rps <= 0:
            raise ValueError(f'invalid reset value: {minimum_rps=}')
        with self._lock:
            self.rps = rps
            self._target_rps = rps
            self._last_429_at = None
            if minimum_rps is not None:
                self.minimum_rps = minimum_rps
            self.capacity = float(capacity)
            self.tokens = min(self.tokens, self.capacity)

    def __enter__(self) -> Self:
        self.acquire()
        return self

    def __exit__(
            self,
            exc_type: type[BaseException] | None,
            exc_value: BaseException | None,
            traceback: TracebackType | None,
    ) -> None:
        return None
