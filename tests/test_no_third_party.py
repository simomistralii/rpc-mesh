"""No hosted RPC provider or explorer is reachable from this package."""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

from rpcmesh import Mesh
from rpcmesh.errors import PolicyError
from rpcmesh.policy import BLOCKED_HOST_PATTERNS

SRC = Path(__file__).resolve().parents[1] / "src" / "rpcmesh"


def test_no_hosted_name_outside_the_denylist() -> None:
    pattern = re.compile("|".join(re.escape(p) for p in BLOCKED_HOST_PATTERNS))
    for path in SRC.glob("*.py"):
        if path.name == "policy.py":
            continue
        hits = [m.group(0) for m in pattern.finditer(path.read_text(encoding="utf-8").lower())]
        assert not hits, f"{path.name} mentions {hits}"


def test_the_only_network_code_is_the_transport_and_the_local_server() -> None:
    networking = {"urllib.request", "http.client", "socket", "http.server"}
    for path in SRC.glob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported |= {alias.name for alias in node.names}
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module)
        if imported & networking:
            assert path.name in {"transport.py", "server.py"}, path.name


@pytest.mark.parametrize(
    "url",
    [
        "https://mainnet.infura.io/v3/x",
        "https://eth-mainnet.g.alchemy.com/v2/x",
        "https://rpc.ankr.com/eth",
        "https://bsc-dataseed.binance.org",
        "https://api.mainnet-beta.solana.com",
        "https://ethereum-rpc.publicnode.com",
        "https://api.etherscan.io/api",
    ],
)
def test_a_mesh_cannot_be_built_on_a_hosted_endpoint(url: str) -> None:
    with pytest.raises(PolicyError):
        Mesh.from_urls("ethereum", ["http://127.0.0.1:8545", url], allow_nonlocal=True)
