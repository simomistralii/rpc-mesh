"""JSON-RPC over HTTP to one node, with the policy applied before a socket opens.

A transport is anything with an ``endpoint`` and a ``post(payload)`` method
that returns the decoded JSON body. :class:`HttpTransport` is the real one;
tests and the figures use in-process ones with the same surface, so the mesh
cannot tell them apart.
"""

from __future__ import annotations

import base64
import http.client
import json
import socket
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Protocol

from rpcmesh import __version__
from rpcmesh.errors import RpcError, TransportError
from rpcmesh.policy import Endpoint, check_endpoint

#: A node answer larger than this is refused rather than read into memory.
MAX_RESPONSE_BYTES = 32 * 1024 * 1024


class Transport(Protocol):
    endpoint: Endpoint

    def post(self, payload: Any) -> Any: ...


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect would carry the request, and its credentials, to a host the
    policy never saw, so it is reported instead of followed."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]
        target = urllib.parse.urlsplit(newurl).hostname or "another address"
        raise TransportError(
            f"the node answered HTTP {code}, a redirect to {target}; rpc-mesh does not follow redirects"
        )


# No proxies: a request for your own node must not go to whatever HTTP(S)_PROXY
# the environment names, which would carry the node's credentials elsewhere.
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())


def _never_delivered(reason: object) -> bool:
    """True when the request provably never reached a node."""
    return isinstance(reason, (ConnectionRefusedError, socket.gaierror))


def read_cookie(path: str) -> tuple[str, str]:
    """Bitcoin Core's ``.cookie`` file: ``user:password`` on one line."""
    try:
        text = Path(path).expanduser().read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise TransportError(f"cannot read RPC cookie file {path}: {exc}", delivered=False) from exc
    if ":" not in text:
        raise TransportError(f"RPC cookie file {path} is not in user:password form", delivered=False)
    user, _, password = text.partition(":")
    return user, password


class HttpTransport:
    """One node over HTTP(S). Stdlib only, no proxy, no redirects, size-capped."""

    def __init__(
        self,
        url: str,
        *,
        allow_nonlocal: bool = False,
        timeout: float = 10.0,
        username: str | None = None,
        password: str | None = None,
        cookie_file: str | None = None,
    ) -> None:
        self.endpoint = check_endpoint(url, allow_nonlocal=allow_nonlocal)
        if timeout <= 0:
            raise ValueError("timeout must be positive")
        self.timeout = timeout
        self._cookie_file = cookie_file
        self._auth: str | None = None
        if username is not None:
            self._auth = self._basic(username, password or "")

    @staticmethod
    def _basic(user: str, password: str) -> str:
        return "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode("ascii")

    def _authorization(self) -> str | None:
        if self._cookie_file:
            # Re-read each time: bitcoind rewrites the cookie on every restart.
            return self._basic(*read_cookie(self._cookie_file))
        return self._auth

    def post(self, payload: Any) -> Any:
        body = json.dumps(payload).encode("utf-8")
        request = urllib.request.Request(self.endpoint.url, data=body, method="POST")
        request.add_header("Content-Type", "application/json")
        request.add_header("Accept", "application/json")
        request.add_header("User-Agent", f"rpc-mesh/{__version__}")
        auth = self._authorization()
        if auth:
            request.add_header("Authorization", auth)
        label = self.endpoint.label
        try:
            with _OPENER.open(request, timeout=self.timeout) as response:
                raw = response.read(MAX_RESPONSE_BYTES + 1)
        except urllib.error.HTTPError as exc:
            # Bitcoin Core answers a bad call with HTTP 500 and a JSON-RPC
            # error body; that body is the answer.
            raw = exc.read(MAX_RESPONSE_BYTES + 1) if exc.fp is not None else b""
            exc.close()
            try:
                parsed = json.loads(raw.decode("utf-8")) if raw else None
            except (ValueError, UnicodeDecodeError):
                parsed = None
            if isinstance(parsed, dict) and parsed.get("error") is not None:
                return parsed
            raise TransportError(f"{label}: HTTP {exc.code} {exc.reason}") from None
        except urllib.error.URLError as exc:
            raise TransportError(
                f"cannot reach {label}: {exc.reason}", delivered=not _never_delivered(exc.reason)
            ) from None
        except TimeoutError:
            raise TransportError(f"{label} timed out after {self.timeout:g}s") from None
        except (ConnectionError, http.client.HTTPException, OSError) as exc:
            delivered = not isinstance(exc, ConnectionRefusedError)
            raise TransportError(f"{label}: {exc.__class__.__name__}: {exc}", delivered=delivered) from None
        if len(raw) > MAX_RESPONSE_BYTES:
            raise TransportError(f"{label} answered more than {MAX_RESPONSE_BYTES} bytes")
        try:
            return json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise TransportError(f"{label} answered something that is not JSON") from None

    def __repr__(self) -> str:
        return f"HttpTransport({self.endpoint.label!r})"


def unpack(parsed: Any, method: str) -> Any:
    """The ``result`` of a JSON-RPC response, or :class:`RpcError` for its ``error``."""
    if not isinstance(parsed, dict):
        raise TransportError(f"{method}: the node's answer is not a JSON-RPC object")
    error = parsed.get("error")
    if error is not None:
        if isinstance(error, dict):
            code = error.get("code")
            raise RpcError(
                method,
                code if isinstance(code, int) and not isinstance(code, bool) else None,
                str(error.get("message", "rpc error"))[:500],
                error.get("data"),
            )
        raise RpcError(method, None, str(error)[:500])
    if "result" not in parsed:
        raise TransportError(f"{method}: the node's answer has neither result nor error")
    return parsed["result"]
