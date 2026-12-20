from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from rpcmesh.config import load_config, parse_config
from rpcmesh.errors import ConfigError, PolicyError


def write(tmp_path: Path, data: Any, name: str = "mesh.json") -> Path:
    path = tmp_path / name
    path.write_text(json.dumps(data))
    return path


def test_a_full_config(tmp_path: Path) -> None:
    bundle = write(tmp_path, {"chains": [{"key": "mynet", "family": "evm", "chain_id": 1337}]}, "chains.json")
    config = load_config(
        write(
            tmp_path,
            {
                "registry": bundle.name,
                "chains": {
                    "ethereum": {
                        "endpoints": ["http://127.0.0.1:8545", "http://127.0.0.1:8546"],
                        "strategy": "round_robin",
                        "max_lag": 3,
                        "timeout": 2,
                        "cooldown": 1.5,
                        "failure_threshold": 2,
                    },
                    "mynet": {"endpoints": ["http://127.0.0.1:9545"]},
                    "inline": {
                        "chain": {"family": "solana", "genesis_hash": "abc"},
                        "endpoints": ["http://127.0.0.1:8899"],
                    },
                },
            },
        )
    )
    mesh = config.mesh("ethereum")
    assert mesh.strategy == "round_robin" and mesh.max_lag == 3 and mesh.cooldown == 1.5
    assert [n.label for n in mesh.nodes] == ["127.0.0.1:8545", "127.0.0.1:8546"]
    assert config.mesh("mynet").chain.chain_id == 1337
    assert config.mesh("inline").chain.family == "solana"
    with pytest.raises(ConfigError, match="not in the config"):
        config.mesh("bitcoin")


def test_environment_replaces_endpoints() -> None:
    config = parse_config(
        {"chains": {"bitcoin-regtest": {"endpoints": ["http://127.0.0.1:1"]}}},
        environ={"RPCMESH_BITCOIN_REGTEST_ENDPOINTS": "http://127.0.0.1:18443, http://127.0.0.1:18444"},
    )
    assert config.chains["bitcoin-regtest"].endpoints == ["http://127.0.0.1:18443", "http://127.0.0.1:18444"]


def test_hosted_endpoints_are_refused_when_the_mesh_is_built() -> None:
    config = parse_config({"chains": {"ethereum": {"endpoints": ["https://eth-mainnet.alchemy.com/v2/k"]}}})
    with pytest.raises(PolicyError, match="hosted"):
        config.mesh("ethereum")


def test_password_env(monkeypatch: pytest.MonkeyPatch) -> None:
    config = parse_config(
        {
            "chains": {
                "bitcoin": {"endpoints": ["http://127.0.0.1:8332"], "username": "u", "password_env": "BTC_PW"}
            }
        }
    )
    with pytest.raises(ConfigError, match="BTC_PW"):
        config.mesh("bitcoin")
    monkeypatch.setenv("BTC_PW", "secret")
    assert config.mesh("bitcoin")


@pytest.mark.parametrize(
    ("data", "message"),
    [
        ([], "JSON object"),
        ({"chains": {}}, "non-empty chains"),
        ({"chainz": {}}, "unknown top-level"),
        ({"registry": 3, "chains": {"ethereum": {}}}, "path to a chain bundle"),
        ({"chains": {"ethereum": []}}, "must be an object"),
        ({"chains": {"ethereum": {"endpoint": "x"}}}, "unknown setting"),
        ({"chains": {"ethereum": {"endpoints": []}}}, "non-empty list"),
        ({"chains": {"ethereum": {"endpoints": [1]}}}, "non-empty list"),
        (
            {"chains": {"ethereum": {"endpoints": ["http://127.0.0.1:1"], "allow_nonlocal": "yes"}}},
            "true or false",
        ),
        ({"chains": {"ethereum": {"endpoints": ["http://127.0.0.1:1"], "strategy": "x"}}}, "strategy"),
        ({"chains": {"ethereum": {"endpoints": ["http://127.0.0.1:1"], "max_lag": -1}}}, "max_lag"),
        ({"chains": {"ethereum": {"endpoints": ["http://127.0.0.1:1"], "max_lag": 1.5}}}, "max_lag"),
        (
            {"chains": {"ethereum": {"endpoints": ["http://127.0.0.1:1"], "failure_threshold": 0}}},
            "failure_threshold",
        ),
        ({"chains": {"ethereum": {"endpoints": ["http://127.0.0.1:1"], "timeout": 0}}}, "timeout"),
        ({"chains": {"ethereum": {"endpoints": ["http://127.0.0.1:1"], "cooldown": True}}}, "cooldown"),
        ({"chains": {"ethereum": {"endpoints": ["http://127.0.0.1:1"], "username": 5}}}, "username"),
        (
            {"chains": {"ethereum": {"endpoints": ["http://127.0.0.1:1"], "chain": 5}}},
            "chain must be an object",
        ),
        ({"chains": {"atlantis": {"endpoints": ["http://127.0.0.1:1"]}}}, "unknown chain"),
    ],
)
def test_bad_configs(data: Any, message: str) -> None:
    with pytest.raises(ConfigError, match=message):
        parse_config(data, environ={})


def test_bad_files(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="does not exist"):
        load_config(tmp_path / "missing.json")
    path = tmp_path / "broken.json"
    path.write_text("{")
    with pytest.raises(ConfigError, match="not valid JSON"):
        load_config(path)
    path.write_bytes(b"\xff\xfe")
    with pytest.raises(ConfigError):
        load_config(path)
