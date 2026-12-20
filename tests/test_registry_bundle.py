"""rpc-mesh reads registry-lab's export bundle without importing registry-lab."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fakenode import FakeNode

from rpcmesh import Mesh
from rpcmesh.chains import BUNDLE_FORMAT, builtin_registry, load_bundle
from rpcmesh.config import parse_config
from rpcmesh.errors import ConfigError

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "registry-lab-export.json"


def test_the_export_loads_with_every_identity_check_registry_lab_would_run() -> None:
    registry = load_bundle(FIXTURE)
    assert registry.keys() == sorted(
        ["arbitrum-sepolia", "bitcoin", "bitcoin-regtest", "ethereum", "polygon", "solana-devnet"]
    )
    eth = [(c.method, c.params, c.expect, c.field) for c in registry.get("ethereum").identity_checks()]
    assert eth == [
        ("eth_chainId", (), 1, None),
        (
            "eth_getBlockByNumber",
            ("0x0", False),
            "0xd4e56740f876aef8c010b86a40d5f56745a118d0906a34e69aec8c0db1cb8fa3",
            "hash",
        ),
    ]
    btc = [(c.method, c.expect, c.field) for c in registry.get("btc").identity_checks()]
    assert btc == [
        ("getblockhash", "000000000019d6689c085ae165831e934ff763ae46a2a6c172b3f1b60a8ce26f", None),
        ("getblockchaininfo", "main", "chain"),
    ]
    sol = registry.get("solana-devnet").identity_checks()
    assert [(c.method, c.expect) for c in sol] == [
        ("getGenesisHash", "EtWTRABZaYq6iMfeYKouRu166VU2xqa1wcaWoxPkrZBG")
    ]
    # a chain the registry knows no genesis for still gets its chain ID check
    assert [c.method for c in registry.get("arbitrum-sepolia").identity_checks()] == ["eth_chainId"]


def test_the_bundle_agrees_with_the_built_in_chains() -> None:
    bundle = load_bundle(FIXTURE)
    builtin = builtin_registry()
    for key in ("bitcoin", "bitcoin-regtest", "ethereum", "polygon", "solana-devnet"):
        ours, theirs = builtin.get(key), bundle.get(key)
        assert ours.family == theirs.family and ours.chain_id == theirs.chain_id, key
        if ours.genesis_hash:
            assert ours.genesis_hash == theirs.genesis_hash, key
        assert ours.chain_name == theirs.chain_name, key


def test_a_mesh_on_a_bundle_chain_quarantines_the_wrong_network() -> None:
    registry = load_bundle(FIXTURE)
    btc = Mesh(
        "bitcoin-regtest",
        [FakeNode("bitcoin", name="ok"), FakeNode("bitcoin", "wrong-chain", name="t3")],
        registry=registry,
    )
    assert [s["state"] for s in btc.status()] == ["healthy", "quarantined"]
    sol = Mesh(
        "solana-devnet",
        [FakeNode("solana", name="dev"), FakeNode("solana", "wrong-chain", name="main")],
        registry=registry,
    )
    assert [s["state"] for s in sol.status()] == ["healthy", "quarantined"]


def test_a_node_with_the_right_genesis_but_another_network_name_is_refused() -> None:
    node = FakeNode("bitcoin", name="renamed")
    original = node.answer

    def other_name(payload: dict) -> object:
        answer = original(payload)
        if payload["method"] == "getblockchaininfo":
            answer["result"]["chain"] = "test"
        return answer

    node.answer = other_name  # type: ignore[method-assign]
    mesh = Mesh("bitcoin-regtest", [node], registry=load_bundle(FIXTURE))
    status = mesh.status()[0]
    assert status["state"] == "quarantined" and "getblockchaininfo" in status["quarantine"]


def test_the_config_takes_the_export_as_its_registry(tmp_path: Path) -> None:
    bundle = tmp_path / "chains.json"
    bundle.write_text(FIXTURE.read_text())
    config = parse_config(
        {"registry": "chains.json", "chains": {"arbitrum-sepolia": {"endpoints": ["http://127.0.0.1:8547"]}}},
        base_dir=tmp_path,
        environ={},
    )
    assert config.mesh("arbitrum-sepolia").chain.chain_id == 421614


def test_another_bundle_format_is_refused(tmp_path: Path) -> None:
    data = json.loads(FIXTURE.read_text())
    data["format"] = "registry-lab/2"
    path = tmp_path / "future.json"
    path.write_text(json.dumps(data))
    with pytest.raises(ConfigError, match="registry-lab/2"):
        load_bundle(path)
    assert BUNDLE_FORMAT == "registry-lab/1"


def test_a_bad_genesis_number_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "bad.json"
    path.write_text(json.dumps([{"key": "x", "family": "evm", "genesis": {"number": -1, "hash": "0xaa"}}]))
    with pytest.raises(ConfigError, match="genesis.number"):
        load_bundle(path)


def test_a_genesis_above_block_zero_is_asked_for_at_its_own_number(tmp_path: Path) -> None:
    path = tmp_path / "late.json"
    path.write_text(
        json.dumps(
            [{"key": "late", "family": "evm", "chain_id": 5, "genesis": {"number": 16, "hash": "0xab"}}]
        )
    )
    checks = load_bundle(path).get("late").identity_checks()
    assert checks[1].params == ("0x10", False)
