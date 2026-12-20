"""The CLI, in process, against fake nodes on 127.0.0.1."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from conftest import free_port

from rpcmesh.cli import main


@pytest.fixture
def config(tmp_path: Path, http_node: Any) -> Any:
    def make(
        chain: str = "anvil", family: str = "evm", behaviours: tuple[str, ...] = ("honest",), **extra: Any
    ) -> tuple[str, list[Any]]:
        nodes, urls = [], []
        for behaviour in behaviours:
            node, url = http_node(family, behaviour)
            nodes.append(node)
            urls.append(url)
        path = tmp_path / f"{chain}-{len(behaviours)}.json"
        path.write_text(json.dumps({"chains": {chain: {"endpoints": urls, "timeout": 2, **extra}}}))
        return str(path), nodes

    return make


def run(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str, str]:
    code = main(list(argv))
    out, err = capsys.readouterr()
    return code, out, err


def test_version_and_chains(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as info:
        main(["--version"])
    assert info.value.code == 0 and "rpc-mesh 0.1.0" in capsys.readouterr().out
    code, out, _ = run(capsys, "chains")
    assert code == 0 and "bitcoin-regtest" in out and "eth_chainId = 1" in out
    code, out, _ = run(capsys, "chains", "--json")
    rows = json.loads(out)
    assert {r["key"] for r in rows} >= {"ethereum", "solana", "bitcoin"}


def test_chains_with_a_bundle(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    bundle = tmp_path / "b.json"
    bundle.write_text(json.dumps([{"key": "mynet", "family": "evm", "chain_id": 7}]))
    code, out, _ = run(capsys, "chains", "--registry", str(bundle))
    assert "mynet" in out


def test_status_table_and_exit_codes(capsys: pytest.CaptureFixture[str], config: Any) -> None:
    path, _ = config(behaviours=("honest", "wrong-chain", "lagging"))
    code, out, _ = run(capsys, "status", "--config", path)
    assert code == 0
    assert "healthy" in out and "quarantined" in out and "lagging" in out
    code, out, _ = run(capsys, "status", "--config", path, "--json", "--chain", "anvil")
    data = json.loads(out)
    assert data["healthy"] is True and len(data["chains"]["anvil"]) == 3
    bad, _ = config(behaviours=("wrong-chain",))
    assert run(capsys, "status", "-c", bad)[0] == 1
    assert run(capsys, "status", "-c", bad, "--json")[0] == 1
    code, _, err = run(capsys, "status", "-c", path, "--chain", "nope")
    assert code == 2 and "not in the config" in err


def test_call(capsys: pytest.CaptureFixture[str], config: Any) -> None:
    path, _ = config(behaviours=("down", "honest"))
    code, out, err = run(capsys, "call", "-c", path, "anvil", "eth_getBalance", "0xab", "latest")
    assert code == 0 and out.strip().startswith("0x") and "answered by" in err
    code, out, _ = run(capsys, "call", "-c", path, "anvil", "eth_getBlockByNumber", "0x5", "false", "--json")
    data = json.loads(out)
    assert data["result"]["number"] == "0x5" and data["provenance"]["answered_by"]
    code, out, err = run(capsys, "call", "-c", path, "anvil", "eth_call", '{"data": "0xdeadbeef"}')
    assert code == 1 and "execution reverted" in err
    code, out, _ = run(capsys, "call", "-c", path, "anvil", "eth_call", '{"data": "0xdeadbeef"}', "--json")
    assert json.loads(out)["error"]["code"] == 3
    code, _, err = run(capsys, "call", "-c", path, "anvil", "eth_sendRawTransaction", "0x00")
    assert code == 2 and "Mesh.send" in err


def test_call_with_every_node_down(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    path = tmp_path / "down.json"
    path.write_text(
        json.dumps({"chains": {"anvil": {"endpoints": [f"http://127.0.0.1:{free_port()}"], "timeout": 1}}})
    )
    code, _, err = run(capsys, "call", "-c", str(path), "anvil", "eth_chainId")
    assert code == 1 and "no endpoint for anvil could answer" in err


def test_quorum(capsys: pytest.CaptureFixture[str], config: Any) -> None:
    path, _ = config(behaviours=("honest", "lying", "honest"))
    code, out, err = run(capsys, "quorum", "-c", path, "anvil", "eth_getBalance", "0xab")
    assert code == 0 and "2/3 nodes agree at block 1000" in err and "disagreeing" in err
    code, out, _ = run(capsys, "quorum", "-c", path, "anvil", "eth_getBalance", "0xab", "--json")
    assert json.loads(out)["ok"] is True
    code, out, err = run(capsys, "quorum", "-c", path, "anvil", "eth_getBalance", "0xab", "--min-agree", "3")
    assert code == 3 and "answer" in err
    code, out, _ = run(
        capsys, "quorum", "-c", path, "anvil", "eth_getBalance", "0xab", "--min-agree", "3", "--json"
    )
    assert code == 3 and json.loads(out)["ok"] is False
    code, out, _ = run(
        capsys,
        "quorum",
        "-c",
        path,
        "anvil",
        "eth_getBlockByNumber",
        "latest",
        "false",
        "--confirmations",
        "10",
    )
    assert code == 0 and '"number": "0x3de"' in out


def test_quorum_reports_unreachable_nodes(capsys: pytest.CaptureFixture[str], config: Any) -> None:
    path, _ = config(behaviours=("honest", "lying"))
    code, _, err = run(capsys, "quorum", "-c", path, "anvil", "eth_getBalance", "0xab", "--no-pin")
    assert code == 3


def test_usage_errors(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    code, _, err = run(capsys, "status", "-c", str(tmp_path / "missing.json"))
    assert code == 2 and "does not exist" in err
    for argv in (
        ["quorum", "-c", "x", "a", "m", "--min-agree", "0"],
        ["serve", "-c", "x", "--port", "70000"],
        ["quorum", "-c", "x", "a", "m", "--confirmations", "-1"],
    ):
        with pytest.raises(SystemExit) as info:
            main(argv)
        assert info.value.code == 2
    capsys.readouterr()


def test_serve_reports_a_busy_port(capsys: pytest.CaptureFixture[str], config: Any) -> None:
    import socket

    path, _ = config()
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        port = sock.getsockname()[1]
        code, _, err = run(capsys, "serve", "-c", path, "--port", str(port))
    assert code == 2 and "cannot listen" in err
