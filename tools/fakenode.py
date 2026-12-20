"""Deterministic fake nodes that misbehave on purpose.

The tests, the figures and the README's demo all run the mesh against these:
honest nodes, and nodes that are slow, lying, on the wrong chain, behind,
down, flaky, or answering garbage. Each node serves a tiny deterministic
chain, so two honest nodes at the same height give byte-identical answers and
a liar is a liar by construction.

In process (no sockets)::

    node = FakeNode("evm", "lying")
    mesh = Mesh("anvil", [node, FakeNode("evm"), FakeNode("evm")])

Over HTTP (what the end-to-end tests start)::

    python tools/fakenode.py --family evm --behaviour wrong-chain --port 0

prints ``listening http://127.0.0.1:PORT`` and serves until killed.

Behaviours: honest, slow, hang, lying, wrong-chain, lagging, flaky, down,
garbage, http500, redirect.
"""

from __future__ import annotations

import argparse
import hashlib
import itertools
import json
import sys
import threading
import time
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
try:  # an installed rpc-mesh (the wheel test) wins over the checkout
    import rpcmesh  # noqa: F401
except ImportError:  # pragma: no cover - only when nothing is installed
    sys.path.insert(0, str(ROOT / "src"))

from rpcmesh.chains import BITCOIN_GENESIS, SOLANA_GENESIS  # noqa: E402
from rpcmesh.errors import TransportError  # noqa: E402
from rpcmesh.policy import Endpoint  # noqa: E402

BEHAVIOURS = (
    "honest",
    "slow",
    "hang",
    "lying",
    "wrong-chain",
    "lagging",
    "flaky",
    "down",
    "garbage",
    "http500",
    "redirect",
)

TIP = 1_000  # every honest node's height
EVM_CHAIN_ID = 31337  # anvil's, so the built-in "anvil" chain verifies it
WRONG_EVM_CHAIN_ID = 1
ONE_ETHER = 10**18
_counter = itertools.count(1)


class FakeRpcError(Exception):
    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _h(*parts: object) -> str:
    return hashlib.sha256(":".join(str(p) for p in parts).encode()).hexdigest()


class FakeNode:
    """One node. Also a transport: it has ``endpoint`` and ``post``."""

    def __init__(
        self,
        family: str = "evm",
        behaviour: str = "honest",
        *,
        name: str | None = None,
        delay: float = 0.0,
        lag: int = 25,
        tip: int = TIP,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if family not in ("evm", "bitcoin", "solana"):
            raise ValueError(f"unknown family {family!r}")
        if behaviour not in BEHAVIOURS:
            raise ValueError(f"unknown behaviour {behaviour!r}; one of {', '.join(BEHAVIOURS)}")
        self.family = family
        self.behaviour = behaviour
        self.delay = delay or {"slow": 0.25, "hang": 30.0}.get(behaviour, 0.0)
        self.lag = lag
        self.tip = tip
        self.sleep = sleep
        label = name or f"{behaviour}-{next(_counter)}"
        self.endpoint = Endpoint(url=f"fake://{label}", scheme="fake", host=label, port=None, path="")
        self.calls: list[str] = []
        self.received: list[str] = []  # raw transactions this node was sent
        self._lock = threading.Lock()

    # -- chain ----------------------------------------------------------------
    @property
    def height(self) -> int:
        return self.tip - self.lag if self.behaviour == "lagging" else self.tip

    def _evm_chain_id(self) -> int:
        return WRONG_EVM_CHAIN_ID if self.behaviour == "wrong-chain" else EVM_CHAIN_ID

    def _block_number(self, tag: Any) -> int:
        if tag in (None, "latest", "safe", "finalized", "pending"):
            return self.height
        if tag == "earliest":
            return 0
        if isinstance(tag, str) and tag.startswith("0x"):
            number = int(tag, 16)
            if number > self.height:
                raise FakeRpcError(-32001, f"block {number} not found")
            return number
        raise FakeRpcError(-32602, f"invalid block tag {tag!r}")

    def _evm_block_hash(self, number: int) -> str:
        honest = "0x" + _h("evm", self._evm_chain_id(), number)
        return "0x" + _h("forged", number) if self.behaviour == "lying" and number > 0 else honest

    def _evm(self, method: str, params: list[Any]) -> Any:
        if method == "eth_chainId":
            return hex(self._evm_chain_id())
        if method == "net_version":
            return str(self._evm_chain_id())
        if method == "eth_blockNumber":
            return hex(self.height)
        if method == "eth_getBlockByNumber":
            number = self._block_number(params[0] if params else "latest")
            return {
                "number": hex(number),
                "hash": self._evm_block_hash(number),
                "parentHash": self._evm_block_hash(number - 1) if number else "0x" + "0" * 64,
                "transactions": [],
            }
        if method == "eth_getBalance":
            if not params or not isinstance(params[0], str):
                raise FakeRpcError(-32602, "missing address")
            number = self._block_number(params[1] if len(params) > 1 else "latest")
            # The balance grows one wei per block, so two nodes at different
            # heights honestly disagree about "latest": that is what pinning fixes.
            base = int(_h("bal", params[0].lower())[:8], 16) * 10**9
            value = base + number
            if self.behaviour == "lying":
                value += 1000 * ONE_ETHER
            return hex(value)
        if method == "eth_getTransactionCount":
            number = self._block_number(params[1] if len(params) > 1 else "latest")
            return hex(number % 7)
        if method == "eth_call":
            data = params[0].get("data", "") if params and isinstance(params[0], dict) else ""
            if data == "0xdeadbeef":
                raise FakeRpcError(3, "execution reverted")
            return "0x" + _h("call", data)
        if method == "eth_sendRawTransaction":
            raw = str(params[0]) if params else ""
            with self._lock:
                self.received.append(raw)
            return "0x" + _h("tx", raw)
        raise FakeRpcError(-32601, f"the method {method} does not exist/is not available")

    def _bitcoin(self, method: str, params: list[Any]) -> Any:
        genesis = BITCOIN_GENESIS["bitcoin-regtest"]
        if self.behaviour == "wrong-chain":
            genesis = BITCOIN_GENESIS["bitcoin-testnet3"]
        if method == "getblockcount":
            return self.height
        if method == "getblockhash":
            number = params[0] if params else None
            if not isinstance(number, int) or number < 0 or number > self.height:
                raise FakeRpcError(-8, "Block height out of range")
            if number == 0:
                return genesis
            return _h("forged", number) if self.behaviour == "lying" else _h("btc", genesis, number)
        if method == "getbestblockhash":
            return self._bitcoin("getblockhash", [self.height])
        if method == "getblockchaininfo":
            return {"chain": "test" if self.behaviour == "wrong-chain" else "regtest", "blocks": self.height}
        if method == "sendrawtransaction":
            raw = str(params[0]) if params else ""
            with self._lock:
                self.received.append(raw)
            return _h("btctx", raw)
        raise FakeRpcError(-32601, "Method not found")

    def _solana(self, method: str, params: list[Any]) -> Any:
        genesis = SOLANA_GENESIS["solana-devnet"]
        if self.behaviour == "wrong-chain":
            genesis = SOLANA_GENESIS["solana"]
        if method == "getGenesisHash":
            return genesis
        if method in ("getSlot", "getBlockHeight"):
            return self.height
        if method == "getHealth":
            return "ok"
        if method == "getBalance":
            lamports = int(_h("sol", params[0] if params else "")[:8], 16)
            if self.behaviour == "lying":
                lamports += 10**12
            return {"context": {"slot": self.height}, "value": lamports}
        if method == "sendTransaction":
            raw = str(params[0]) if params else ""
            with self._lock:
                self.received.append(raw)
            return _h("soltx", raw)[:64]
        raise FakeRpcError(-32601, "Method not found")

    # -- one request ---------------------------------------------------------
    def answer(self, payload: Any) -> Any:
        """The JSON body this node sends back, or raise for a broken node."""
        if isinstance(payload, list):
            return [self.answer(item) for item in payload]
        method = str(payload.get("method"))
        params = payload.get("params") or []
        with self._lock:
            self.calls.append(method)
            count = len(self.calls)
        if self.behaviour == "flaky" and count % 2 == 0:
            raise TransportError(f"{self.endpoint.label}: connection reset by peer")
        if self.delay:
            self.sleep(self.delay)
        try:
            handler = {"evm": self._evm, "bitcoin": self._bitcoin, "solana": self._solana}[self.family]
            result = handler(method, list(params))
        except FakeRpcError as exc:
            return {
                "jsonrpc": "2.0",
                "id": payload.get("id"),
                "error": {"code": exc.code, "message": exc.message},
            }
        return {"jsonrpc": "2.0", "id": payload.get("id"), "result": result}

    def post(self, payload: Any) -> Any:
        """In-process transport: the mesh calls this as it would HttpTransport.post."""
        if self.behaviour == "down":
            raise TransportError(f"cannot reach {self.endpoint.label}: connection refused", delivered=False)
        if self.behaviour == "garbage":
            raise TransportError(f"{self.endpoint.label} answered something that is not JSON")
        if self.behaviour == "http500":
            raise TransportError(f"{self.endpoint.label}: HTTP 500 Internal Server Error")
        if self.behaviour == "redirect":
            raise TransportError(f"{self.endpoint.label}: a redirect; rpc-mesh does not follow redirects")
        return self.answer(payload)

    def __repr__(self) -> str:
        return f"FakeNode({self.family}, {self.behaviour}, {self.endpoint.label})"


# -- over HTTP ---------------------------------------------------------------------
class _Handler(BaseHTTPRequestHandler):
    node: FakeNode

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return None

    def do_POST(self) -> None:  # noqa: N802
        node = self.server.node  # type: ignore[attr-defined]
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length)
        if node.behaviour == "http500":
            self.send_response(500)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if node.behaviour == "redirect":
            self.send_response(302)
            self.send_header("Location", "http://198.51.100.7:8545/")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if node.behaviour == "garbage":
            body = b"<html>not a node</html>"
        else:
            try:
                body = json.dumps(node.answer(json.loads(raw))).encode()
            except TransportError:
                # flaky: drop the connection without an answer
                self.close_connection = True
                self.wfile.flush()
                self.connection.shutdown(2)
                return
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class QuietServer(ThreadingHTTPServer):
    """A client that gave up (a timeout test) is not an error worth a traceback."""

    daemon_threads = True

    def handle_error(self, request: Any, client_address: Any) -> None:
        error = sys.exc_info()[1]
        if isinstance(error, (BrokenPipeError, ConnectionResetError)):
            return
        super().handle_error(request, client_address)  # pragma: no cover


def serve(node: FakeNode, port: int = 0) -> tuple[ThreadingHTTPServer, str]:
    """Start ``node`` on 127.0.0.1 in a daemon thread; returns the server and its URL."""
    server = QuietServer(("127.0.0.1", port), _Handler)
    server.daemon_threads = True
    server.node = node  # type: ignore[attr-defined]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_address[1]}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--family", choices=("evm", "bitcoin", "solana"), default="evm")
    parser.add_argument("--behaviour", choices=BEHAVIOURS, default="honest")
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--delay", type=float, default=0.0)
    parser.add_argument("--lag", type=int, default=25)
    args = parser.parse_args(argv)
    node = FakeNode(args.family, args.behaviour, delay=args.delay, lag=args.lag)
    server, url = serve(node, args.port)
    print(f"listening {url}", flush=True)
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        server.shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main())
