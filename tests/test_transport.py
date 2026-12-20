"""HttpTransport against real sockets on 127.0.0.1."""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any

import pytest
from conftest import free_port
from fakenode import QuietServer

from rpcmesh import transport as transport_module
from rpcmesh.errors import PolicyError, RpcError, TransportError
from rpcmesh.transport import HttpTransport, read_cookie, unpack

PAYLOAD = {"jsonrpc": "2.0", "id": 1, "method": "eth_chainId", "params": []}


def test_honest_node(http_node: Any) -> None:
    _, url = http_node("evm")
    answer = HttpTransport(url).post(PAYLOAD)
    assert unpack(answer, "eth_chainId") == hex(31337)


@pytest.mark.parametrize(
    ("behaviour", "message"),
    [("garbage", "not JSON"), ("http500", "HTTP 500"), ("redirect", "does not follow redirects")],
)
def test_broken_nodes_are_transport_errors(http_node: Any, behaviour: str, message: str) -> None:
    _, url = http_node("evm", behaviour)
    with pytest.raises(TransportError, match=message) as info:
        HttpTransport(url).post(PAYLOAD)
    assert info.value.delivered is True


def test_redirect_target_is_never_contacted(http_node: Any) -> None:
    # The fake redirects to 198.51.100.7; the loopback guard in conftest would
    # fail the test if the transport tried to follow it.
    _, url = http_node("evm", "redirect")
    with pytest.raises(TransportError, match="198.51.100.7"):
        HttpTransport(url).post(PAYLOAD)


def test_refused_connection_is_marked_not_delivered() -> None:
    url = f"http://127.0.0.1:{free_port()}"
    with pytest.raises(TransportError, match="cannot reach") as info:
        HttpTransport(url, timeout=2).post(PAYLOAD)
    assert info.value.delivered is False


def test_a_slow_node_times_out_and_counts_as_delivered(http_node: Any) -> None:
    _, url = http_node("evm", "slow", delay=1.0)
    with pytest.raises(TransportError, match="timed out") as info:
        HttpTransport(url, timeout=0.2).post(PAYLOAD)
    assert info.value.delivered is True


def test_environment_proxies_are_ignored(http_node: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    _, url = http_node("evm")
    monkeypatch.setenv("HTTP_PROXY", "http://203.0.113.9:3128")
    monkeypatch.setenv("http_proxy", "http://203.0.113.9:3128")
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)
    assert unpack(HttpTransport(url).post(PAYLOAD), "eth_chainId") == hex(31337)


def test_the_policy_runs_before_any_socket() -> None:
    with pytest.raises(PolicyError):
        HttpTransport("https://mainnet.infura.io/v3/x")
    with pytest.raises(ValueError):
        HttpTransport("http://127.0.0.1:1", timeout=0)


class _Recorder(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return None

    def do_POST(self) -> None:  # noqa: N802
        server: Any = self.server
        server.seen.append(dict(self.headers))
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        status, body = server.reply
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture
def recorder() -> Iterator[Any]:
    server: Any = QuietServer(("127.0.0.1", 0), _Recorder)
    server.seen = []
    server.reply = (200, b'{"jsonrpc":"2.0","id":1,"result":"0x1"}')
    threading.Thread(target=server.serve_forever, daemon=True).start()
    server.url = f"http://127.0.0.1:{server.server_address[1]}"
    yield server
    server.shutdown()
    server.server_close()


def test_basic_auth_and_user_agent(recorder: Any) -> None:
    HttpTransport(recorder.url, username="alice", password="pw").post(PAYLOAD)
    headers = recorder.seen[0]
    assert headers["Authorization"] == "Basic YWxpY2U6cHc="
    assert headers["User-Agent"].startswith("rpc-mesh/")


def test_cookie_file_is_reread_each_call(recorder: Any, tmp_path: Path) -> None:
    cookie = tmp_path / ".cookie"
    cookie.write_text("__cookie__:one")
    transport = HttpTransport(recorder.url, cookie_file=str(cookie))
    transport.post(PAYLOAD)
    cookie.write_text("__cookie__:two")  # bitcoind restarted
    transport.post(PAYLOAD)
    assert recorder.seen[0]["Authorization"] != recorder.seen[1]["Authorization"]


def test_cookie_errors(tmp_path: Path) -> None:
    with pytest.raises(TransportError, match="cannot read") as info:
        read_cookie(str(tmp_path / "missing"))
    assert info.value.delivered is False
    bad = tmp_path / "bad"
    bad.write_text("nocolon")
    with pytest.raises(TransportError, match="user:password"):
        read_cookie(str(bad))


def test_bitcoin_core_error_bodies_on_http_500_are_answers(recorder: Any) -> None:
    body = json.dumps(
        {"result": None, "error": {"code": -8, "message": "Block height out of range"}, "id": 1}
    )
    recorder.reply = (500, body.encode())
    answer = HttpTransport(recorder.url).post(PAYLOAD)
    with pytest.raises(RpcError, match="out of range") as info:
        unpack(answer, "getblockhash")
    assert info.value.code == -8


def test_http_500_with_a_non_error_body_is_a_node_failure(recorder: Any) -> None:
    recorder.reply = (503, b'{"result": 1}')
    with pytest.raises(TransportError, match="HTTP 503"):
        HttpTransport(recorder.url).post(PAYLOAD)


def test_oversized_answers_are_refused(recorder: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(transport_module, "MAX_RESPONSE_BYTES", 10)
    with pytest.raises(TransportError, match="more than 10 bytes"):
        HttpTransport(recorder.url).post(PAYLOAD)


@pytest.mark.parametrize(
    ("raw", "error"),
    [
        ([], "not a JSON-RPC object"),
        ({"id": 1}, "neither result nor error"),
        ({"error": "plain"}, "plain"),
        ({"error": {"code": True, "message": "x"}}, "x"),
    ],
)
def test_unpack_edge_cases(raw: Any, error: str) -> None:
    with pytest.raises((TransportError, RpcError), match=error):
        unpack(raw, "m")
    if isinstance(raw, dict) and isinstance(raw.get("error"), dict):
        try:
            unpack(raw, "m")
        except RpcError as exc:
            assert exc.code is None  # a boolean is not an error code


def test_repr() -> None:
    assert "127.0.0.1:8545" in repr(HttpTransport("http://127.0.0.1:8545"))
