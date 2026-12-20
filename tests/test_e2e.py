"""End to end: the real CLI and the real server, as subprocesses, against fake
nodes that are themselves separate processes on 127.0.0.1.

Run from a temporary directory, so nothing leans on the checkout being the
working directory. With RPCMESH_E2E_INSTALLED=1 (CI's wheel job) the commands
come from the installed package and its ``rpc-mesh`` script.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import urllib.request
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from conftest import free_port

ROOT = Path(__file__).resolve().parents[1]
FAKENODE = ROOT / "tools" / "fakenode.py"
INSTALLED = os.environ.get("RPCMESH_E2E_INSTALLED") == "1"
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def cli(*args: str) -> list[str]:
    if INSTALLED:
        return ["rpc-mesh", *args]
    return [sys.executable, "-m", "rpcmesh", *args]


def env() -> dict[str, str]:
    out = dict(os.environ)
    if not INSTALLED:
        out["PYTHONPATH"] = str(ROOT / "src") + os.pathsep + out.get("PYTHONPATH", "")
    for key in list(out):
        if key.startswith("RPCMESH_") and key.endswith("_ENDPOINTS"):
            del out[key]
    return out


def wait_line(proc: subprocess.Popen[str], prefix: str, timeout: float = 20.0) -> str:
    deadline = time.monotonic() + timeout
    assert proc.stdout is not None
    while time.monotonic() < deadline:
        line = proc.stdout.readline()
        if line.startswith(prefix):
            return line.strip()
        if not line and proc.poll() is not None:
            break
    raise AssertionError(f"no {prefix!r} line; stderr: {proc.stderr.read() if proc.stderr else ''}")


@pytest.fixture
def fleet(tmp_path: Path) -> Iterator[Any]:
    procs: list[subprocess.Popen[str]] = []

    def start(family: str, behaviour: str, *extra: str) -> str:
        if behaviour == "down":
            return f"http://127.0.0.1:{free_port()}"
        proc = subprocess.Popen(
            [sys.executable, str(FAKENODE), "--family", family, "--behaviour", behaviour, *extra],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            cwd=tmp_path,
            env=env(),
        )
        procs.append(proc)
        return wait_line(proc, "listening ").split()[1]

    def config(chain: str, family: str, behaviours: list[str], **settings: Any) -> Path:
        urls = [start(family, b) for b in behaviours]
        path = tmp_path / f"{chain}.json"
        path.write_text(json.dumps({"chains": {chain: {"endpoints": urls, "timeout": 3, **settings}}}))
        return path

    yield config
    for proc in procs:
        proc.terminate()
    for proc in procs:
        try:
            proc.wait(5)
        except subprocess.TimeoutExpired:  # pragma: no cover
            proc.kill()
        for stream in (proc.stdout, proc.stderr):
            if stream:
                stream.close()


def run(tmp_path: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cli(*args), capture_output=True, text=True, cwd=tmp_path, env=env(), timeout=120, check=False
    )


def test_the_package_comes_from_where_it_should(tmp_path: Path) -> None:
    probe = "import rpcmesh, sys; print(rpcmesh.__file__)"
    command = [sys.executable, "-c", probe]
    result = subprocess.run(command, capture_output=True, text=True, cwd=tmp_path, env=env(), check=True)
    if INSTALLED:
        assert "site-packages" in result.stdout, result.stdout
    assert run(tmp_path, "--version").stdout.strip() == "rpc-mesh 0.1.0"


def test_status_sees_every_kind_of_bad_node(fleet: Any, tmp_path: Path) -> None:
    behaviours = [
        "honest",
        "slow",
        "lying",
        "wrong-chain",
        "lagging",
        "garbage",
        "http500",
        "redirect",
        "down",
        "honest",
    ]
    path = fleet("anvil", "evm", behaviours)
    result = run(tmp_path, "status", "-c", str(path), "--json")
    assert result.returncode == 0, result.stderr
    states = [node["state"] for node in json.loads(result.stdout)["chains"]["anvil"]]
    assert states == [
        "healthy",
        "healthy",  # slow is still healthy, just slow
        "healthy",  # a liar looks fine until quorum
        "quarantined",
        "lagging",
        "unreachable",
        "unreachable",
        "unreachable",
        "unreachable",
        "healthy",
    ]
    table = run(tmp_path, "status", "-c", str(path)).stdout
    assert "expected 31337" in table and "not JSON" in table and "redirect" in table


def test_call_fails_over_past_broken_nodes(fleet: Any, tmp_path: Path) -> None:
    path = fleet("anvil", "evm", ["down", "garbage", "wrong-chain", "honest"], strategy="priority")
    result = run(
        tmp_path, "call", "-c", str(path), "anvil", "eth_getBlockByNumber", "0x10", "false", "--json"
    )
    assert result.returncode == 0, result.stderr
    data = json.loads(result.stdout)
    assert data["result"]["number"] == "0x10"
    attempts = data["provenance"]["attempts"]
    assert [a["ok"] for a in attempts] == [False, False, False, True]
    assert "wrong chain" in attempts[2]["skipped"]


def test_quorum_outvotes_a_liar_across_processes(fleet: Any, tmp_path: Path) -> None:
    path = fleet("anvil", "evm", ["honest", "lying", "honest"])
    result = run(tmp_path, "quorum", "-c", str(path), "anvil", "eth_getBalance", "0xab", "--json")
    assert result.returncode == 0, result.stderr
    data = json.loads(result.stdout)
    assert len(data["agreeing"]) == 2 and len(data["dissenting"]) == 1 and data["pinned_height"] == 1000


def test_quorum_exits_3_when_nobody_wins(fleet: Any, tmp_path: Path) -> None:
    path = fleet("anvil", "evm", ["honest", "lying"])
    result = run(tmp_path, "quorum", "-c", str(path), "anvil", "eth_getBalance", "0xab")
    assert result.returncode == 3 and "no answer was returned by 2 node(s)" in result.stderr


@pytest.mark.parametrize(
    ("chain", "family", "method", "params"),
    [
        ("bitcoin-regtest", "bitcoin", "getblockhash", ["7"]),
        ("solana-devnet", "solana", "getBalance", ["Addr1"]),
    ],
)
def test_bitcoin_and_solana(
    fleet: Any, tmp_path: Path, chain: str, family: str, method: str, params: list[str]
) -> None:
    path = fleet(chain, family, ["wrong-chain", "honest", "lying", "honest"])
    status = json.loads(run(tmp_path, "status", "-c", str(path), "--json").stdout)
    assert [n["state"] for n in status["chains"][chain]][0] == "quarantined"
    result = run(tmp_path, "quorum", "-c", str(path), chain, method, *params, "--json")
    assert result.returncode == 0, result.stderr
    assert len(json.loads(result.stdout)["agreeing"]) == 2


def test_policy_refusals_exit_2(tmp_path: Path) -> None:
    path = tmp_path / "hosted.json"
    path.write_text(json.dumps({"chains": {"ethereum": {"endpoints": ["https://rpc.ankr.com/eth"]}}}))
    result = run(tmp_path, "status", "-c", str(path))
    assert result.returncode == 2 and "hosted blockchain API" in result.stderr
    path.write_text(json.dumps({"chains": {"ethereum": {"endpoints": ["http://10.0.0.5:8545"]}}}))
    result = run(tmp_path, "call", "-c", str(path), "ethereum", "eth_chainId")
    assert result.returncode == 2 and "allow_nonlocal" in result.stderr


def _post(url: str, body: Any, content_type: str = "application/json") -> tuple[int, Any]:
    request = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST")
    request.add_header("Content-Type", content_type)
    try:
        with OPENER.open(request, timeout=20) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read() or b"null")


def _serve(tmp_path: Path, path: Path, *extra: str) -> tuple[subprocess.Popen[str], str]:
    port = free_port()
    proc = subprocess.Popen(
        cli("serve", "-c", str(path), "--port", str(port), *extra),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        cwd=tmp_path,
        env=env(),
    )
    wait_line(proc, "rpc-mesh ")
    return proc, f"http://127.0.0.1:{port}"


def test_serve_puts_one_url_in_front_of_the_mesh(fleet: Any, tmp_path: Path) -> None:
    path = fleet("anvil", "evm", ["down", "wrong-chain", "honest", "honest"])
    proc, base = _serve(tmp_path, path)
    try:
        status, body = _post(
            f"{base}/anvil", {"jsonrpc": "2.0", "id": 7, "method": "eth_chainId", "params": []}
        )
        assert status == 200 and body == {"jsonrpc": "2.0", "id": 7, "result": hex(31337)}
        status, body = _post(
            f"{base}/anvil",
            {"jsonrpc": "2.0", "id": 8, "method": "eth_sendRawTransaction", "params": ["0x01"]},
        )
        assert body["error"]["code"] == -32601
        status, _ = _post(f"{base}/anvil", {"jsonrpc": "2.0", "id": 9, "method": "eth_chainId"}, "text/plain")
        assert status == 415
        with OPENER.open(f"{base}/health", timeout=20) as response:
            health = json.loads(response.read())
        assert health["healthy"] is True
        assert [n["state"] for n in health["chains"]["anvil"]] == [
            "unreachable",
            "quarantined",
            "healthy",
            "healthy",
        ]
    finally:
        proc.terminate()
        proc.communicate(timeout=10)


def test_serve_with_allow_send_broadcasts_once(fleet: Any, tmp_path: Path) -> None:
    path = fleet("anvil", "evm", ["honest"])
    proc, base = _serve(tmp_path, path, "--allow-send")
    assert proc.stdout is not None
    assert "broadcasting is ON" in proc.stdout.readline()
    try:
        status, body = _post(
            f"{base}/anvil",
            {"jsonrpc": "2.0", "id": 1, "method": "eth_sendRawTransaction", "params": ["0x02"]},
        )
        assert status == 200 and body["result"].startswith("0x")
    finally:
        proc.terminate()
        proc.communicate(timeout=10)
