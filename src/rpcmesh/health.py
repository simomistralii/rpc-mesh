"""What the mesh knows about each node, and when it stops trusting one.

Each node carries:

* an **identity** verdict: ``unknown`` until its identity checks run, then
  ``ok``, ``unchecked`` (the chain declares no checks) or ``wrong-chain``;
* a **circuit breaker**: after ``failure_threshold`` failures in a row the
  node is skipped for a cooldown that doubles each time it trips again (up to
  ``max_cooldown``); the first call after the cooldown is a trial, and a
  recovered node has its identity checked again, since a restarted node may
  be a different chain;
* a **height** and a **lag** verdict, against a reference height chosen so one
  node claiming a huge height cannot make every honest node look behind (see
  :func:`reference_height`);
* a latency **EWMA** for the ``fastest`` strategy;
* a count of quorum **disagreements** in a row: past ``max_disagreements`` the
  node is quarantined, as a node on the wrong chain is.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

UNKNOWN = "unknown"
OK = "ok"
UNCHECKED = "unchecked"
WRONG_CHAIN = "wrong-chain"

CLOSED = "closed"
OPEN = "open"

EWMA_ALPHA = 0.3


@dataclass
class NodeHealth:
    label: str
    index: int
    identity: str = UNKNOWN
    identity_detail: str = ""
    verified_at: float | None = None
    height: int | None = None
    height_at: float | None = None
    lag: int | None = None
    ewma_ms: float | None = None
    calls: int = 0
    failures: int = 0
    consecutive_failures: int = 0
    breaker: str = CLOSED
    opened_at: float | None = None
    trips: int = 0
    last_error: str | None = None
    disagreements: int = 0
    quarantine: str | None = None

    # -- verdicts ---------------------------------------------------------
    def cooldown(self, base: float, cap: float) -> float:
        return min(cap, base * (2 ** max(0, self.trips - 1)))

    def retry_at(self, base: float, cap: float) -> float | None:
        if self.breaker != OPEN or self.opened_at is None:
            return None
        return self.opened_at + self.cooldown(base, cap)

    def cooling(self, now: float, base: float, cap: float) -> bool:
        """True while the breaker is open and its cooldown has not run out."""
        retry = self.retry_at(base, cap)
        return retry is not None and now < retry

    def trusted(self) -> bool:
        return self.quarantine is None and self.identity in (OK, UNCHECKED)

    def state(self, now: float, base: float, cap: float, max_lag: int) -> str:
        """One word for the status table."""
        if self.quarantine is not None:
            return "quarantined"
        if self.breaker == OPEN:
            return "down" if self.cooling(now, base, cap) else "retrying"
        if self.identity == UNKNOWN:
            return "unreachable" if self.consecutive_failures else "unverified"
        if self.lag is not None and self.lag > max_lag:
            return "lagging"
        return "healthy"

    # -- events -----------------------------------------------------------
    def record_success(self, ms: float) -> bool:
        """Count an answer. Returns True when this closed an open breaker."""
        self.calls += 1
        self.consecutive_failures = 0
        self.last_error = None
        self.ewma_ms = ms if self.ewma_ms is None else (1 - EWMA_ALPHA) * self.ewma_ms + EWMA_ALPHA * ms
        if self.breaker == OPEN:
            self.breaker = CLOSED
            self.opened_at = None
            return True
        return False

    def record_failure(self, error: str, now: float, threshold: int) -> None:
        self.calls += 1
        self.failures += 1
        self.consecutive_failures += 1
        self.last_error = error
        if self.breaker == OPEN:
            # A failed trial: open again for a longer cooldown.
            self.trips += 1
            self.opened_at = now
        elif self.consecutive_failures >= threshold:
            self.breaker = OPEN
            self.trips += 1
            self.opened_at = now

    def as_dict(self, now: float, base: float, cap: float, max_lag: int) -> dict[str, Any]:
        retry = self.retry_at(base, cap)
        return {
            "endpoint": self.label,
            "state": self.state(now, base, cap, max_lag),
            "identity": self.identity,
            "identity_detail": self.identity_detail,
            "height": self.height,
            "lag": self.lag,
            "ewma_ms": None if self.ewma_ms is None else round(self.ewma_ms, 1),
            "calls": self.calls,
            "failures": self.failures,
            "breaker": self.breaker,
            "retry_in_s": None if retry is None else max(0.0, round(retry - now, 1)),
            "disagreements": self.disagreements,
            "quarantine": self.quarantine,
            "last_error": self.last_error,
        }


def reference_height(heights: list[int], max_lag: int) -> int | None:
    """The height the others are measured against.

    The highest height that at least half of the nodes are within ``max_lag``
    of. With two nodes that is simply the higher one, so a node that fell
    behind is caught. With three or more, a lone node far above the rest is
    outvoted: honest nodes do not all become "lagging" because one node claims
    a height nobody else has. When no height has that much company (most nodes
    still syncing) the highest one is used, so the node at the tip still serves.
    """
    if not heights:
        return None
    need = max(1, -(-len(heights) // 2))
    for height in sorted(set(heights), reverse=True):
        support = sum(1 for other in heights if abs(other - height) <= max_lag)
        if support >= need:
            return height
    return max(heights)  # pragma: no cover - the lowest height always has itself
