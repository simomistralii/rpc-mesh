"""Route one chain's calls across several nodes you run.

:class:`Mesh` holds one :class:`~rpcmesh.health.NodeHealth` per node and uses
it three ways:

``call`` and ``batch``
    a read (or several, answered together by one node), answered by the first
    healthy node in strategy order. A node that is down, cooling off, on the
    wrong chain, quarantined or more than ``max_lag`` behind is skipped; a
    node that fails is recorded and the next one is tried. An error that would
    be the same on any node (invalid params, a revert) is returned at once
    instead of being asked of them all.

``quorum``
    the same read-only question asked of every trusted, in-sync node in
    parallel, with one deadline for all of them. On EVM chains ``"latest"`` is
    pinned to one block number every participant has, so nodes a block apart
    do not "disagree". The answer a strict majority (or ``min_agree``) returns
    is the result; nodes in the minority are counted, and quarantined after
    ``max_disagreements`` in a row.

``send``
    a signed transaction, to one node. If the request may have reached that
    node (a timeout, a reset) it is never re-sent elsewhere:
    :class:`~rpcmesh.errors.AmbiguousSend` is raised so the caller can look the
    transaction up first. Only a connection that was refused moves on.
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

from rpcmesh.chains import ChainInfo, Registry, as_int, builtin_registry
from rpcmesh.errors import (
    AllEndpointsFailed,
    AmbiguousSend,
    ConfigError,
    PolicyError,
    QuorumFailed,
    RpcError,
    TransportError,
)
from rpcmesh.health import OK, OPEN, UNCHECKED, UNKNOWN, WRONG_CHAIN, NodeHealth, reference_height
from rpcmesh.policy import WRITE_METHODS, check_quorum_method, check_read_method
from rpcmesh.transport import HttpTransport, Transport, unpack

STRATEGIES = ("priority", "round_robin", "fastest")

#: How far behind (in the family's own unit) a node may be and still answer.
DEFAULT_MAX_LAG = {"evm": 5, "bitcoin": 2, "solana": 150}

#: JSON-RPC errors that every honest node would return for the same request:
#: asking the next node only repeats the question.
DETERMINISTIC_CODES = frozenset({-32700, -32600, -32602, 3})

#: EVM block tags that quorum pins to one number.
_PINNED_TAGS = frozenset({"latest"})


def _normalise(value: Any) -> Any:
    """Make equal answers compare equal: hex is case-insensitive."""
    if isinstance(value, str) and value[:2] in ("0x", "0X"):
        return value.lower()
    if isinstance(value, list):
        return [_normalise(v) for v in value]
    if isinstance(value, dict):
        return {k: _normalise(v) for k, v in value.items()}
    return value


def comparable(family: str, value: Any) -> Any:
    """The part of an answer two honest nodes must agree on.

    Solana wraps most answers as ``{"context": {"slot": n}, "value": ...}``;
    two honest nodes a few slots apart report different context slots for the
    same balance, so only ``value`` is compared.
    """
    if family == "solana" and isinstance(value, dict) and set(value) == {"context", "value"}:
        return value["value"]
    return value


def digest(value: Any) -> str:
    """A short, stable fingerprint of an answer, for grouping equal ones."""
    canonical = json.dumps(_normalise(value), sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


@dataclass(frozen=True)
class Attempt:
    endpoint: str
    ok: bool
    ms: float
    error: str | None = None
    skipped: str | None = None

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"endpoint": self.endpoint, "ok": self.ok, "ms": round(self.ms, 1)}
        if self.error is not None:
            out["error"] = self.error
        if self.skipped is not None:
            out["skipped"] = self.skipped
        return out


@dataclass(frozen=True)
class Answer:
    endpoint: str
    ok: bool
    ms: float
    digest: str | None = None
    value: Any = None
    error: str | None = None

    def as_dict(self, *, include_value: bool = False) -> dict[str, Any]:
        out: dict[str, Any] = {
            "endpoint": self.endpoint,
            "ok": self.ok,
            "ms": round(self.ms, 1),
            "digest": self.digest,
        }
        if self.error is not None:
            out["error"] = self.error
        if include_value:
            out["value"] = self.value
        return out


@dataclass(frozen=True)
class QuorumResult:
    chain: str
    method: str
    params: tuple[Any, ...]
    pinned_height: int | None
    min_agree: int
    answers: tuple[Answer, ...]
    winner: str | None = None
    value: Any = None
    excluded: tuple[dict[str, str], ...] = field(default=())

    @property
    def groups(self) -> dict[str, list[str]]:
        grouped: dict[str, list[str]] = {}
        for answer in self.answers:
            if answer.ok and answer.digest:
                grouped.setdefault(answer.digest, []).append(answer.endpoint)
        return grouped

    @property
    def agreeing(self) -> list[str]:
        return self.groups.get(self.winner or "", [])

    @property
    def dissenting(self) -> list[str]:
        return [a.endpoint for a in self.answers if a.ok and a.digest != self.winner]

    @property
    def ok(self) -> bool:
        return self.winner is not None

    def as_dict(self, *, include_values: bool = False) -> dict[str, Any]:
        return {
            "chain": self.chain,
            "method": self.method,
            "params": list(self.params),
            "pinned_height": self.pinned_height,
            "min_agree": self.min_agree,
            "ok": self.ok,
            "value": self.value,
            "agreeing": self.agreeing,
            "dissenting": self.dissenting,
            "groups": self.groups,
            "excluded": list(self.excluded),
            "answers": [a.as_dict(include_value=include_values) for a in self.answers],
        }


class Mesh:
    """Several nodes for one chain, used as one."""

    def __init__(
        self,
        chain: ChainInfo | str,
        transports: Sequence[Transport],
        *,
        registry: Registry | None = None,
        strategy: str = "fastest",
        max_lag: int | None = None,
        failure_threshold: int = 3,
        cooldown: float = 5.0,
        max_cooldown: float = 120.0,
        reverify_after: float = 300.0,
        height_ttl: float = 5.0,
        max_disagreements: int = 3,
        timeout: float = 10.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if isinstance(chain, str):
            chain = (registry or builtin_registry()).get(chain)
        if not transports:
            raise ConfigError(f"chain {chain.key!r} has no endpoint configured")
        if strategy not in STRATEGIES:
            raise ConfigError(f"strategy must be one of {', '.join(STRATEGIES)}, not {strategy!r}")
        for name, number in (
            ("failure_threshold", failure_threshold),
            ("max_disagreements", max_disagreements),
        ):
            if not isinstance(number, int) or isinstance(number, bool) or number < 1:
                raise ConfigError(f"{name} must be a whole number of at least 1")
        for name, seconds in (
            ("cooldown", cooldown),
            ("max_cooldown", max_cooldown),
            ("timeout", timeout),
        ):
            if not seconds > 0:
                raise ConfigError(f"{name} must be positive")
        if max_lag is not None and (not isinstance(max_lag, int) or isinstance(max_lag, bool) or max_lag < 0):
            raise ConfigError("max_lag must be a whole number of at least 0")
        self.chain = chain
        self.transports = list(transports)
        labels = [t.endpoint.label for t in self.transports]
        if len(set(labels)) != len(labels):
            raise ConfigError(f"chain {chain.key!r} lists the same endpoint twice")
        self.nodes = [NodeHealth(label, i) for i, label in enumerate(labels)]
        self.strategy = strategy
        self.max_lag = DEFAULT_MAX_LAG[chain.family] if max_lag is None else max_lag
        self.failure_threshold = failure_threshold
        self.cooldown = cooldown
        self.max_cooldown = max(max_cooldown, cooldown)
        self.reverify_after = reverify_after
        self.height_ttl = height_ttl
        self.max_disagreements = max_disagreements
        self.timeout = timeout
        self._clock = clock
        self._lock = threading.RLock()
        self._cursor = 0
        self._last: tuple[Attempt, ...] = ()
        self._answered_by: str | None = None

    @classmethod
    def from_urls(
        cls,
        chain: ChainInfo | str,
        urls: Sequence[str],
        *,
        allow_nonlocal: bool = False,
        timeout: float = 10.0,
        username: str | None = None,
        password: str | None = None,
        cookie_file: str | None = None,
        **options: Any,
    ) -> Mesh:
        """Every URL is policy-checked here, before any socket opens."""
        transports = [
            HttpTransport(
                url,
                allow_nonlocal=allow_nonlocal,
                timeout=timeout,
                username=username,
                password=password,
                cookie_file=cookie_file,
            )
            for url in urls
        ]
        return cls(chain, transports, timeout=timeout, **options)

    # -- low level ----------------------------------------------------------
    def _ask(self, index: int, method: str, params: Sequence[Any]) -> tuple[Any, float]:
        """One call to one node; returns the result and how long it took."""
        transport = self.transports[index]
        started = self._clock()
        payload = {"jsonrpc": "2.0", "id": 1, "method": method, "params": list(params)}
        try:
            raw = transport.post(payload)
            result = unpack(raw, method)
        except RpcError:
            with self._lock:
                self.nodes[index].record_success((self._clock() - started) * 1000)
            raise
        except TransportError as exc:
            with self._lock:
                self.nodes[index].record_failure(str(exc), self._clock(), self.failure_threshold)
            raise
        ms = (self._clock() - started) * 1000
        with self._lock:
            reopened = self.nodes[index].record_success(ms)
            if reopened:
                # Back from the dead: it may have come back as another chain.
                self.nodes[index].identity = UNKNOWN
                self.nodes[index].verified_at = None
        return result, ms

    def _parallel(self, indices: Sequence[int], work: Callable[[int], Any]) -> dict[int, Any]:
        """Run ``work`` for every index at once; one deadline for all."""
        results: dict[int, Any] = {}

        def run(i: int) -> None:
            results[i] = work(i)

        threads = [threading.Thread(target=run, args=(i,), daemon=True) for i in indices]
        for thread in threads:
            thread.start()
        deadline = time.monotonic() + self.timeout + 1.0
        for thread in threads:
            thread.join(max(0.0, deadline - time.monotonic()))
        return dict(results)

    # -- health -------------------------------------------------------------
    def _probe(self, index: int, *, identity: bool) -> None:
        node = self.nodes[index]
        if identity:
            checks = self.chain.identity_checks()
            if not checks:
                with self._lock:
                    node.identity, node.identity_detail = UNCHECKED, "the chain declares no identity check"
                    node.verified_at = self._clock()
            for check in checks:
                try:
                    answer, _ = self._ask(index, check.method, check.params)
                except RpcError as exc:
                    with self._lock:
                        node.identity = UNKNOWN
                        node.identity_detail = f"could not run {check.method}: {exc.message}"
                    return
                except TransportError:
                    return
                if not check.matches(answer):
                    shown = answer.get(check.field or "hash") if isinstance(answer, dict) else answer
                    with self._lock:
                        node.identity = WRONG_CHAIN
                        node.identity_detail = (
                            f"{check.method} answered {str(shown)[:80]}, expected {check.expect}"
                        )
                        node.quarantine = f"wrong chain: {node.identity_detail}"
                    return
            if checks:
                with self._lock:
                    node.identity = OK
                    node.identity_detail = "; ".join(c.describe() for c in checks)
                    node.verified_at = self._clock()
        try:
            height, _ = self._ask(index, self.chain.height_method, ())
        except (RpcError, TransportError):
            return
        value = as_int(height)
        with self._lock:
            node.height = value
            node.height_at = self._clock()

    def _needs_identity(self, node: NodeHealth, now: float) -> bool:
        if node.identity == UNKNOWN:
            return True
        return node.verified_at is not None and now - node.verified_at > self.reverify_after

    def _update_lag(self) -> None:
        with self._lock:
            heights = [n.height for n in self.nodes if n.trusted() and n.height is not None]
            reference = reference_height(heights, self.max_lag)
            for node in self.nodes:
                node.lag = None if reference is None or node.height is None else reference - node.height

    def refresh(self, *, force: bool = False) -> None:
        """Run identity checks where due and refresh stale heights, in parallel."""
        now = self._clock()
        todo: dict[int, bool] = {}
        with self._lock:
            for node in self.nodes:
                if node.quarantine is not None:
                    continue
                if node.cooling(now, self.cooldown, self.max_cooldown) and not force:
                    continue
                identity = force or self._needs_identity(node, now) or node.breaker == OPEN
                stale = node.height_at is None or now - node.height_at > self.height_ttl
                if identity or stale or force:
                    todo[node.index] = identity
        if todo:
            self._parallel(list(todo), lambda i: self._probe(i, identity=todo[i]))
        self._update_lag()

    def status(self, *, refresh: bool = True) -> list[dict[str, Any]]:
        if refresh:
            self.refresh(force=True)
        now = self._clock()
        with self._lock:
            return [n.as_dict(now, self.cooldown, self.max_cooldown, self.max_lag) for n in self.nodes]

    def reset(self, endpoint: str | None = None) -> None:
        """Lift quarantines and breakers (all, or one node's) and re-verify."""
        with self._lock:
            for node in self.nodes:
                if endpoint is None or node.label == endpoint:
                    node.quarantine = None
                    node.disagreements = 0
                    node.identity = UNKNOWN
                    node.breaker = "closed"
                    node.opened_at = None
                    node.consecutive_failures = 0

    # -- routing ------------------------------------------------------------
    def _skip_reason(self, node: NodeHealth, now: float) -> str | None:
        if node.quarantine is not None:
            return node.quarantine
        if node.identity == UNKNOWN:
            if node.consecutive_failures:
                return f"unreachable: {node.last_error}"
            return (
                f"chain not verified: {node.identity_detail}"
                if node.identity_detail
                else "chain not verified"
            )
        if node.lag is not None and node.lag > self.max_lag:
            return f"{node.lag} behind"
        if node.cooling(now, self.cooldown, self.max_cooldown):
            return "cooling off after failures"
        return None

    def _order(self, eligible: list[NodeHealth]) -> list[NodeHealth]:
        if self.strategy == "priority" or len(eligible) < 2:
            return eligible
        if self.strategy == "round_robin":
            with self._lock:
                start = self._cursor % len(eligible)
                self._cursor += 1
            return eligible[start:] + eligible[:start]
        # fastest: unmeasured nodes first, so they get measured, then by EWMA.
        return sorted(eligible, key=lambda n: (-1.0 if n.ewma_ms is None else n.ewma_ms, n.index))

    def plan(self) -> tuple[list[NodeHealth], list[Attempt]]:
        """The nodes a read would try, in order, and the ones it would skip."""
        self.refresh()
        now = self._clock()
        eligible: list[NodeHealth] = []
        skipped: list[Attempt] = []
        with self._lock:
            for node in self.nodes:
                reason = self._skip_reason(node, now)
                if reason is None:
                    eligible.append(node)
                else:
                    skipped.append(Attempt(node.label, False, 0.0, skipped=reason))
        return self._order(eligible), skipped

    @property
    def answered_by(self) -> str | None:
        return self._answered_by

    def provenance(self) -> dict[str, Any]:
        return {
            "chain": self.chain.key,
            "answered_by": self._answered_by,
            "attempts": [a.as_dict() for a in self._last],
        }

    def _finish(self, attempts: list[Attempt], answered_by: str | None) -> None:
        with self._lock:
            self._last = tuple(attempts)
            self._answered_by = answered_by

    # -- public API -----------------------------------------------------------
    def call(self, method: str, *params: Any) -> Any:
        """A read, from the first healthy node that answers."""
        check_read_method(method)
        order, skipped = self.plan()
        attempts: list[Attempt] = list(skipped)
        answered_with: RpcError | None = None
        for node in order:
            started = self._clock()
            try:
                value, ms = self._ask(node.index, method, params)
            except RpcError as exc:
                attempts.append(Attempt(node.label, False, (self._clock() - started) * 1000, str(exc)))
                answered_with = exc
                if exc.code in DETERMINISTIC_CODES:
                    break
                continue
            except TransportError as exc:
                attempts.append(Attempt(node.label, False, (self._clock() - started) * 1000, str(exc)))
                continue
            attempts.append(Attempt(node.label, True, ms))
            self._finish(attempts, node.label)
            return value
        self._finish(attempts, None)
        if answered_with is not None:
            # Something answered, and said no: that is the call's result.
            raise answered_with
        reason = "" if order else "no node is healthy"
        raise AllEndpointsFailed(self.chain.key, [a.as_dict() for a in attempts], reason=reason)

    def batch(self, calls: Sequence[tuple[str, Sequence[Any]]]) -> list[Any]:
        """Several reads in one request, all answered by the same node.

        One node answers the whole batch so the rows are consistent with each
        other (the same tip, the same view). If that node fails the batch moves
        to the next; an error inside the batch is raised as the call's result.
        """
        if not calls:
            return []
        for method, _ in calls:
            check_read_method(method)
        payload = [
            {"jsonrpc": "2.0", "id": i, "method": method, "params": list(params)}
            for i, (method, params) in enumerate(calls)
        ]
        order, skipped = self.plan()
        attempts: list[Attempt] = list(skipped)
        for node in order:
            started = self._clock()
            try:
                raw = self.transports[node.index].post(payload)
                if not isinstance(raw, list):
                    raise TransportError(f"{node.label} did not answer the batch as a list")
                by_id = {item.get("id"): item for item in raw if isinstance(item, dict)}
                missing = [i for i in range(len(calls)) if i not in by_id]
                if missing:
                    raise TransportError(
                        f"{node.label} left {len(missing)} request(s) of the batch unanswered"
                    )
            except TransportError as exc:
                with self._lock:
                    node.record_failure(str(exc), self._clock(), self.failure_threshold)
                attempts.append(Attempt(node.label, False, (self._clock() - started) * 1000, str(exc)))
                continue
            ms = (self._clock() - started) * 1000
            with self._lock:
                node.record_success(ms)
            attempts.append(Attempt(node.label, True, ms))
            self._finish(attempts, node.label)
            return [unpack(by_id[i], method) for i, (method, _) in enumerate(calls)]
        self._finish(attempts, None)
        reason = "" if order else "no node is healthy"
        raise AllEndpointsFailed(self.chain.key, [a.as_dict() for a in attempts], reason=reason)

    def _pin(self, method: str, params: Sequence[Any], height: int) -> tuple[Any, ...]:
        tag = hex(height)

        def swap(value: Any) -> Any:
            return tag if isinstance(value, str) and value in _PINNED_TAGS else value

        pinned: list[Any] = []
        for param in params:
            if isinstance(param, dict) and method == "eth_getLogs":
                pinned.append({k: swap(v) if k in ("fromBlock", "toBlock") else v for k, v in param.items()})
            else:
                pinned.append(swap(param))
        # eth_getBalance(addr) with the block left out means "latest" too.
        if method in ("eth_getBalance", "eth_getCode", "eth_getTransactionCount") and len(pinned) == 1:
            pinned.append(tag)
        if method == "eth_call" and len(pinned) == 1:
            pinned.append(tag)
        if method == "eth_blockNumber":
            return ()
        return tuple(pinned)

    def quorum(
        self,
        method: str,
        *params: Any,
        min_agree: int | None = None,
        pin: bool = True,
        confirmations: int = 0,
    ) -> QuorumResult:
        """Ask every trusted, in-sync node; return what a majority agrees on.

        Raises :class:`QuorumFailed` (carrying the full result) when no answer
        reaches ``min_agree`` nodes, which defaults to a strict majority of
        the nodes asked.
        """
        check_quorum_method(method)
        if confirmations < 0:
            raise ConfigError("confirmations must be 0 or more")
        self.refresh()
        now = self._clock()
        excluded: list[dict[str, str]] = []
        participants: list[NodeHealth] = []
        with self._lock:
            for node in self.nodes:
                reason = self._skip_reason(node, now)
                if reason is None:
                    participants.append(node)
                else:
                    excluded.append({"endpoint": node.label, "reason": reason})
        need = len(participants) // 2 + 1 if min_agree is None else min_agree
        if need < 1:
            raise ConfigError("min_agree must be at least 1")
        pinned_height: int | None = None
        call_params: tuple[Any, ...] = tuple(params)
        if pin and self.chain.family == "evm":
            heights = [n.height for n in participants if n.height is not None]
            if heights:
                pinned_height = max(0, min(heights) - confirmations)
                call_params = self._pin(method, params, pinned_height)
        if method == "eth_blockNumber" and pinned_height is not None:
            # Every participant has this block; asking "what is your height"
            # again would only measure who is fastest.
            call_params = ()

        def ask(index: int) -> Answer:
            label = self.nodes[index].label
            started = self._clock()
            try:
                value, ms = self._ask(index, method, call_params)
            except (RpcError, TransportError) as exc:
                return Answer(label, False, (self._clock() - started) * 1000, error=str(exc))
            return Answer(label, True, ms, digest=digest(comparable(self.chain.family, value)), value=value)

        got = self._parallel([n.index for n in participants], ask)
        answers = tuple(
            got.get(n.index)
            or Answer(n.label, False, self.timeout * 1000, error="no answer before the deadline")
            for n in participants
        )
        groups: dict[str, list[Answer]] = {}
        for answer in answers:
            if answer.ok and answer.digest is not None:
                groups.setdefault(answer.digest, []).append(answer)
        winner: str | None = None
        value: Any = None
        if groups:
            ranked = sorted(groups.items(), key=lambda kv: len(kv[1]), reverse=True)
            top, members = ranked[0]
            tied = len(ranked) > 1 and len(ranked[1][1]) == len(members)
            if len(members) >= need and not tied:
                winner, value = top, members[0].value
        result = QuorumResult(
            chain=self.chain.key,
            method=method,
            params=call_params,
            pinned_height=pinned_height,
            min_agree=need,
            answers=answers,
            winner=winner,
            value=value,
            excluded=tuple(excluded),
        )
        if winner is None:
            raise QuorumFailed(
                f"{self.chain.key} {method}: no answer was returned by {need} node(s) "
                f"({len(answers)} asked, {sum(a.ok for a in answers)} answered, "
                f"{len(groups)} distinct answers)",
                result,
            )
        with self._lock:
            for answer in answers:
                if not answer.ok:
                    continue
                node = self.nodes[self._index_of(answer.endpoint)]
                if answer.digest == winner:
                    node.disagreements = 0
                else:
                    node.disagreements += 1
                    if node.disagreements >= self.max_disagreements:
                        node.quarantine = f"disagreed with the quorum {node.disagreements} times in a row"
        return result

    def _index_of(self, label: str) -> int:
        for node in self.nodes:
            if node.label == label:
                return node.index
        raise KeyError(label)  # pragma: no cover - labels come from self.nodes

    def send(self, method: str, *params: Any) -> Any:
        """Broadcast through one node. Never re-sent after an ambiguous failure."""
        if method not in WRITE_METHODS:
            raise PolicyError(f"{method} does not change the chain; use Mesh.call for reads")
        order, skipped = self.plan()
        attempts: list[Attempt] = list(skipped)
        for node in order:
            started = self._clock()
            try:
                value, ms = self._ask(node.index, method, params)
            except TransportError as exc:
                attempts.append(Attempt(node.label, False, (self._clock() - started) * 1000, str(exc)))
                if exc.delivered:
                    self._finish(attempts, None)
                    raise AmbiguousSend(node.label, exc) from exc
                continue
            except RpcError as exc:
                attempts.append(Attempt(node.label, False, (self._clock() - started) * 1000, str(exc)))
                self._finish(attempts, None)
                raise
            attempts.append(Attempt(node.label, True, ms))
            self._finish(attempts, node.label)
            return value
        self._finish(attempts, None)
        raise AllEndpointsFailed(
            self.chain.key, [a.as_dict() for a in attempts], reason="the transaction was not sent"
        )

    def __repr__(self) -> str:
        return f"Mesh({self.chain.key}, {[n.label for n in self.nodes]}, strategy={self.strategy})"


__all__ = ["Answer", "Attempt", "Mesh", "QuorumResult", "digest", "OK", "OPEN", "UNCHECKED", "WRONG_CHAIN"]
