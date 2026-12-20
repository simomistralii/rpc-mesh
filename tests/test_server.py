"""The local JSON-RPC endpoint: forwarding, batches, sends and its guards."""

from __future__ import annotations

import http.client
import json
import threading
from collections.abc import Iterator
from typing import Any

import pytest
from fakenode import FakeNode

from rpcmesh import Mesh
from rpcmesh.server import MAX_BODY, MeshServer


@pytest.fixture
def started() -> Iterator[Any]:
    servers: list[MeshServer] = []

    def start(nodes: list[FakeNode], **kwargs: Any) -> tuple[MeshServer, list[FakeNode]]:
        mesh = Mesh("anvil", nodes, strategy="priority")
        server = MeshServer(("127.0.0.1", 0), {"anvil": mesh}, **kwargs)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        servers.append(server)
        return server, nodes

    yield start
    for server in servers:
        server.shutdown()
        server.server_close()


def request(
    server: MeshServer,
    method: str,
    path: str,
    body: Any = None,
    *,
    headers: dict[str, str] | None = None,
    raw: bytes | None = None,
) -> tuple[int, Any]:
    port = server.server_address[1]
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    data = raw if raw is not None else (None if body is None else json.dumps(body).encode())
    sent = {"Content-Type": "application/json"}
    sent.update(headers or {})
    conn.request(method, path, body=data, headers=sent)
    response = conn.getresponse()
    text = response.read()
    conn.close()
    return response.status, (json.loads(text) if text else None)


def rpc(method: str, *params: Any, request_id: Any = 1) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "method": method, "params": list(params)}


def test_reads_fail_over_behind_one_url(started: Any) -> None:
    server, _ = started(
        [
            FakeNode("evm", "down", name="d"),
            FakeNode("evm", "wrong-chain", name="w"),
            FakeNode("evm", name="h"),
        ]
    )
    status, body = request(server, "POST", "/anvil", rpc("eth_chainId"))
    assert status == 200 and body == {"jsonrpc": "2.0", "id": 1, "result": hex(31337)}


def test_batches_and_notifications(started: Any) -> None:
    server, _ = started([FakeNode("evm", name="h")])
    status, body = request(
        server, "POST", "/anvil", [rpc("eth_chainId", request_id=1), rpc("eth_blockNumber", request_id="b")]
    )
    assert status == 200 and [item["id"] for item in body] == [1, "b"]
    note = {"jsonrpc": "2.0", "method": "eth_chainId", "params": []}
    assert request(server, "POST", "/anvil", note)[0] == 204
    assert request(server, "POST", "/anvil", [note])[0] == 204
    status, body = request(server, "POST", "/anvil", [])
    assert body["error"]["code"] == -32600
    status, body = request(server, "POST", "/anvil", [rpc("eth_chainId")] * 101)
    assert "1 to 100" in body["error"]["message"]


def test_node_errors_and_bad_requests_come_back_as_json_rpc_errors(started: Any) -> None:
    server, _ = started([FakeNode("evm", name="h")])
    _, body = request(server, "POST", "/anvil", rpc("eth_call", {"data": "0xdeadbeef"}, "latest"))
    assert body["error"] == {"code": 3, "message": "execution reverted"}
    _, body = request(server, "POST", "/anvil", {"jsonrpc": "1.0", "id": 1, "method": "x"})
    assert body["error"]["code"] == -32600
    _, body = request(server, "POST", "/anvil", {"jsonrpc": "2.0", "id": 1, "method": 5})
    assert body["error"]["code"] == -32600
    _, body = request(
        server, "POST", "/anvil", {"jsonrpc": "2.0", "id": 1, "method": "eth_chainId", "params": {}}
    )
    assert body["error"]["code"] == -32602
    _, body = request(server, "POST", "/anvil", raw=b"{nope")
    assert body["error"]["code"] == -32700


def test_no_healthy_node_is_reported_with_every_attempt(started: Any) -> None:
    server, _ = started([FakeNode("evm", "down", name="d")])
    _, body = request(server, "POST", "/anvil", rpc("eth_chainId"))
    assert body["error"]["code"] == -32000 and body["error"]["data"]["attempts"][0]["endpoint"] == "d"


def test_sending_is_off_unless_allowed(started: Any) -> None:
    server, nodes = started([FakeNode("evm", name="h")])
    _, body = request(server, "POST", "/anvil", rpc("eth_sendRawTransaction", "0x01"))
    assert body["error"]["code"] == -32601 and "--allow-send" in body["error"]["message"]
    assert nodes[0].received == []
    server2, nodes2 = started([FakeNode("evm", name="h2")], allow_send=True)
    _, body = request(server2, "POST", "/anvil", rpc("eth_sendRawTransaction", "0x01"))
    assert body["result"].startswith("0x") and nodes2[0].received == ["0x01"]


def test_health_endpoints(started: Any) -> None:
    server, _ = started([FakeNode("evm", name="h"), FakeNode("evm", "wrong-chain", name="w")])
    status, body = request(server, "GET", "/health")
    assert status == 200 and body["healthy"] is True
    assert [n["state"] for n in body["chains"]["anvil"]] == ["healthy", "quarantined"]
    status, body = request(server, "GET", "/anvil/health")
    assert status == 200 and body["chain"] == "anvil"
    status, body = request(server, "GET", "/")
    assert body["chains"] == ["anvil"]
    assert request(server, "GET", "/nope")[0] == 404
    assert request(server, "POST", "/nope", rpc("eth_chainId"))[0] == 404
    down, _ = started([FakeNode("evm", "down", name="d")])
    assert request(down, "GET", "/health")[0] == 503
    assert request(down, "GET", "/anvil/health")[0] == 503


def test_dns_rebinding_and_web_pages_are_refused(started: Any) -> None:
    server, nodes = started([FakeNode("evm", name="h")])
    before = len(nodes[0].calls)
    status, _ = request(
        server, "POST", "/anvil", rpc("eth_chainId"), headers={"Host": "attacker.example:8645"}
    )
    assert status == 403
    status, _ = request(
        server, "POST", "/anvil", rpc("eth_chainId"), headers={"Origin": "https://evil.example"}
    )
    assert status == 403
    status, _ = request(server, "POST", "/anvil", rpc("eth_chainId"), headers={"Content-Type": "text/plain"})
    assert status == 415
    assert len(nodes[0].calls) == before  # none of the three reached a node
    assert request(server, "GET", "/health", headers={"Host": "[::1]:1"})[0] == 200
    allowed, _ = started(
        [FakeNode("evm", name="h")], allowed_origins=["http://localhost:3000"], allowed_hosts=["node.lan"]
    )
    assert (
        request(allowed, "POST", "/anvil", rpc("eth_chainId"), headers={"Origin": "http://localhost:3000"})[0]
        == 200
    )
    assert request(allowed, "POST", "/anvil", rpc("eth_chainId"), headers={"Host": "node.lan:8645"})[0] == 200


def test_body_limits(started: Any) -> None:
    server, _ = started([FakeNode("evm", name="h")])
    port = server.server_address[1]
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    conn.putrequest("POST", "/anvil")
    conn.putheader("Content-Type", "application/json")
    conn.putheader("Content-Length", str(MAX_BODY + 1))
    conn.endheaders()
    response = conn.getresponse()
    assert response.status == 413
    conn.close()
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    conn.putrequest("POST", "/anvil")
    conn.putheader("Content-Type", "application/json")
    conn.endheaders()
    assert conn.getresponse().status == 411
    conn.close()
    assert server.url.startswith("http://127.0.0.1:")
