"""Every error rpc-mesh raises on purpose."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any


class MeshError(Exception):
    """Base class for every error rpc-mesh raises on purpose."""


class ConfigError(MeshError):
    """The configuration is unusable."""


class PolicyError(MeshError):
    """A request would break the self-hosted-only rule.

    Raised for hosted RPC providers, explorers, non-local endpoints that were
    not explicitly allowed, and write methods sent down a read-only path. It is
    a refusal, never a node being down, so the mesh never fails over on it.
    """


class TransportError(MeshError):
    """The node could not be reached, or answered with something unusable."""

    def __init__(self, message: str, *, delivered: bool = True) -> None:
        super().__init__(message)
        #: ``False`` only when the request provably never reached the node
        #: (connection refused, name not resolved). A timeout or a reset after
        #: connecting is ``True``: the node may have acted on it.
        self.delivered = delivered


class RpcError(MeshError):
    """The node answered with a JSON-RPC error object."""

    def __init__(self, method: str, code: int | None, message: str, data: object = None) -> None:
        self.method = method
        self.code = code
        self.message = message
        self.data = data
        text = f"{method}: {message} (code {code})" if code is not None else f"{method}: {message}"
        super().__init__(text)


def _why(attempt: Mapping[str, Any]) -> str:
    if attempt.get("error"):
        return str(attempt["error"])
    if attempt.get("skipped"):
        return f"skipped: {attempt['skipped']}"
    return "no answer"


class AllEndpointsFailed(TransportError):
    """No endpoint could answer; ``attempts`` says what happened to each."""

    def __init__(self, chain: str, attempts: Sequence[Mapping[str, Any]], *, reason: str = "") -> None:
        self.chain = chain
        self.attempts = tuple(dict(a) for a in attempts)
        detail = "; ".join(f"{a['endpoint']}: {_why(a)}" for a in self.attempts)
        head = f"no endpoint for {chain or 'this chain'} could answer"
        if reason:
            head += f" ({reason})"
        super().__init__(f"{head}: {detail}" if detail else head)


class QuorumFailed(MeshError):
    """Not enough nodes agreed; ``result`` holds every answer and the split."""

    def __init__(self, message: str, result: Any) -> None:
        super().__init__(message)
        self.result = result


class AmbiguousSend(MeshError):
    """A transaction may or may not have reached a node, so it was not re-sent.

    Re-sending a signed transaction is harmless on most chains (the same
    signature is the same transaction), but a node that half-received it and a
    second node that got it fresh can race, and a timed-out broadcast tells
    you nothing either way. rpc-mesh stops and lets the caller look the
    transaction up before deciding.
    """

    def __init__(self, endpoint: str, cause: BaseException) -> None:
        self.endpoint = endpoint
        super().__init__(
            f"the transaction may have reached {endpoint} ({cause}); it was not re-sent to another "
            "node. Look it up by hash before sending again."
        )
