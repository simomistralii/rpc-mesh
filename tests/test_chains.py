from __future__ import annotations

import hashlib
import json
import struct
from pathlib import Path
from types import SimpleNamespace

import pytest

from rpcmesh.chains import (
    BITCOIN_GENESIS,
    ChainInfo,
    IdentityCheck,
    StaticRegistry,
    as_int,
    builtin_registry,
    chain_from,
    from_registry,
    load_bundle,
)
from rpcmesh.errors import ConfigError

MAINNET_MERKLE = "4a5e1e4baab89f3a32518a88c31bc87f618f76673e2cc77ab2127b7afdeda33b"

# The published genesis header fields of each chain: version 1, no parent,
# merkle root, time, bits, nonce. Hashing them must give the hash in chains.py.
GENESIS_HEADERS = {
    "bitcoin": (MAINNET_MERKLE, 1231006505, 0x1D00FFFF, 2083236893),
    "bitcoin-testnet3": (MAINNET_MERKLE, 1296688602, 0x1D00FFFF, 414098458),
    "bitcoin-testnet4": (
        "7aa0a7ae1e223414cb807e40cd57e667b718e42aaf9306db9102fe28912b7b4e",
        1714777860,
        0x1D00FFFF,
        393743547,
    ),
    "bitcoin-signet": (MAINNET_MERKLE, 1598918400, 0x1E0377AE, 52613770),
    "bitcoin-regtest": (MAINNET_MERKLE, 1296688602, 0x207FFFFF, 2),
    "litecoin": (
        "97ddfbbae6be97fd6cdf3e7ca13232a3afff2353e29badfab7f73011edd4ced9",
        1317972665,
        0x1E0FFFF0,
        2084524493,
    ),
    "dogecoin": (
        "5b2a3f53f605d62c53e62932dac6925e3d74afa5a4b459745c36d42d0ed26a69",
        1386325540,
        0x1E0FFFF0,
        99943,
    ),
}


@pytest.mark.parametrize("chain", sorted(GENESIS_HEADERS))
def test_bitcoin_family_genesis_hashes_are_recomputed_from_the_header(chain: str) -> None:
    merkle, timestamp, bits, nonce = GENESIS_HEADERS[chain]
    header = (
        struct.pack("<I", 1)
        + bytes(32)
        + bytes.fromhex(merkle)[::-1]
        + struct.pack("<III", timestamp, bits, nonce)
    )
    block_hash = hashlib.sha256(hashlib.sha256(header).digest()).digest()[::-1].hex()
    assert block_hash == BITCOIN_GENESIS[chain]


def test_every_builtin_chain_has_an_identity_check() -> None:
    registry = builtin_registry()
    assert len(registry.keys()) >= 20
    for chain in registry.chains():
        assert chain.identity_checks(), chain.key


def test_aliases_and_unknown_chain() -> None:
    registry = builtin_registry()
    assert registry.get("BSC").key == "bnb"
    assert registry.get("regtest").key == "bitcoin-regtest"
    with pytest.raises(ConfigError, match="unknown chain 'nope'"):
        registry.get("nope")


def test_duplicate_keys_are_refused() -> None:
    chain = ChainInfo("x", "evm", chain_id=1)
    with pytest.raises(ConfigError, match="twice"):
        StaticRegistry([chain, chain])


def test_bad_family_is_refused() -> None:
    with pytest.raises(ConfigError, match="family"):
        ChainInfo("x", "cosmos")


@pytest.mark.parametrize(
    ("check", "answer", "ok"),
    [
        (IdentityCheck("eth_chainId", (), 1), "0x1", True),
        (IdentityCheck("eth_chainId", (), 1), "0X01", True),
        (IdentityCheck("eth_chainId", (), 1), "0x38", False),
        (IdentityCheck("eth_chainId", (), 1), True, False),
        (IdentityCheck("eth_chainId", (), 1), "0x", False),
        (IdentityCheck("eth_chainId", (), 1), None, False),
        (IdentityCheck("getblockhash", (0,), "AB" * 32), "ab" * 32, True),
        (IdentityCheck("getblockhash", (0,), "ab" * 32), "cd" * 32, False),
        (IdentityCheck("eth_getBlockByNumber", ("0x0", False), "0xAA", "hash"), {"hash": "0xaa"}, True),
        (IdentityCheck("eth_getBlockByNumber", ("0x0", False), "0xaa", "hash"), {"hash": "0xbb"}, False),
        (IdentityCheck("x", (), "0xaa", "hash"), "0xaa", False),
        # base58 genesis hashes are case-sensitive
        (IdentityCheck("getGenesisHash", (), "EtWTRABZ"), "EtWTRABZ", True),
        (IdentityCheck("getGenesisHash", (), "EtWTRABZ"), "etwtrabz", False),
    ],
)
def test_identity_check_matching(check: IdentityCheck, answer: object, ok: bool) -> None:
    assert check.matches(answer) is ok


def test_as_int() -> None:
    assert as_int("0x10") == 16 and as_int(5) == 5 and as_int("12") == 12
    assert as_int(True) is None and as_int("0xzz") is None and as_int(1.5) is None


def test_evm_genesis_hash_adds_a_second_check() -> None:
    chain = ChainInfo("c", "evm", chain_id=5, genesis_hash="0xabc")
    methods = [c.method for c in chain.identity_checks()]
    assert methods == ["eth_chainId", "eth_getBlockByNumber"]


class RegistryLabShaped:
    """What registry-lab's draft interface looks like: chain(key) returning an
    object with fields and an identity_checks() method."""

    def __init__(self) -> None:
        self._chains = {
            "eth": SimpleNamespace(
                key="eth",
                name="Ethereum",
                family="evm",
                network="mainnet",
                caip2="eip155:1",
                chain_id=1,
                genesis_hash="0xd4e56740f876aef8c010b86a40d5f56745a118d0906a34e69aec8c0db1cb8fa3",
                aliases=["ethereum"],
                identity_checks=lambda: [
                    {"method": "eth_chainId", "params": [], "expect": "0x1"},
                    {
                        "method": "eth_getBlockByNumber",
                        "params": ["0x0", False],
                        "expect": "0xd4e56740f876aef8c010b86a40d5f56745a118d0906a34e69aec8c0db1cb8fa3",
                    },
                ],
            )
        }

    def chain(self, key: str) -> object:
        if key not in self._chains:
            raise KeyError(key)
        return self._chains[key]

    def chains(self, **_: object) -> list[object]:
        return list(self._chains.values())


def test_a_registry_lab_shaped_object_plugs_in_without_importing_it() -> None:
    registry = from_registry(RegistryLabShaped())
    chain = registry.get("eth")
    assert chain.family == "evm" and chain.chain_id == 1
    checks = chain.identity_checks()
    assert [c.method for c in checks] == ["eth_chainId", "eth_getBlockByNumber"]
    assert checks[0].matches("0x1") and not checks[0].matches("0x38")
    assert checks[1].matches({"hash": checks[1].expect})
    assert registry.keys() == ["eth"]
    with pytest.raises(ConfigError, match="unknown chain"):
        registry.get("nope")


def test_from_registry_needs_a_chain_method() -> None:
    with pytest.raises(ConfigError, match="chain"):
        from_registry(object())
    static = builtin_registry()
    assert from_registry(static) is static


@pytest.mark.parametrize("shape", ["object", "list", "mapping"])
def test_load_bundle_shapes(tmp_path: Path, shape: str) -> None:
    entry = {"key": "mynet", "family": "evm", "chain_id": "0x539", "aliases": ["mn"]}
    data: object = {"chains": [entry]}
    if shape == "list":
        data = [entry]
    if shape == "mapping":
        data = {"chains": {"mynet": {k: v for k, v in entry.items() if k != "key"}}}
    path = tmp_path / "bundle.json"
    path.write_text(json.dumps(data))
    chain = load_bundle(path).get("mn")
    assert chain.chain_id == 1337


@pytest.mark.parametrize(
    ("content", "message"),
    [
        ("{", "not JSON"),
        ('{"chains": 3}', "no list"),
        ('[{"family": "evm"}]', "no key"),
        ('[{"key": "a", "family": "cosmos"}]', "unsupported family"),
        ('[{"key": "a", "family": "evm", "chain_id": "abc"}]', "not a number"),
        ('[{"key": "a", "family": "evm", "identity_checks": "x"}]', "must be a list"),
        ('[{"key": "a", "family": "evm", "identity_checks": [{"params": []}]}]', "no method"),
        ('[{"key": "a", "family": "evm", "identity_checks": [{"method": "m"}]}]', "expect is missing"),
        (
            '[{"key": "a", "family": "evm", "identity_checks": [{"method": "m", "params": 1, "expect": 1}]}]',
            "params must be a list",
        ),
    ],
)
def test_bad_bundles(tmp_path: Path, content: str, message: str) -> None:
    path = tmp_path / "bundle.json"
    path.write_text(content)
    with pytest.raises(ConfigError, match=message):
        load_bundle(path)


def test_missing_bundle(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="cannot read"):
        load_bundle(tmp_path / "nope.json")


def test_overlay_replaces_by_key() -> None:
    registry = builtin_registry().overlay([ChainInfo("ethereum", "evm", chain_id=999)])
    assert registry.get("ethereum").chain_id == 999
    assert (
        chain_from({"key": "z", "family": "solana", "genesis_hash": "abc"}).identity_checks()[0].method
        == "getGenesisHash"
    )


def test_quantities_compare_by_value_whatever_the_padding() -> None:
    check = IdentityCheck("eth_chainId", (), "0x1")
    assert check.matches("0x01") and check.matches("0x1") and not check.matches("0x2")


class _Check:
    """registry-lab's IdentityCheck is an object with attributes, not a mapping."""

    def __init__(
        self, method: str, params: tuple[object, ...], expect: object, field: str | None, what: str
    ) -> None:
        self.method, self.params, self.expect, self.field, self.what = method, params, expect, field, what


def test_registry_lab_check_objects_including_a_field_of_a_result_object() -> None:
    regtest = SimpleNamespace(
        key="bitcoin-regtest",
        family="bitcoin",
        chain_id=None,
        genesis_hash=BITCOIN_GENESIS["bitcoin-regtest"],
        aliases=("regtest",),
        identity_checks=lambda: (
            _Check("getblockhash", (0,), BITCOIN_GENESIS["bitcoin-regtest"], None, "genesis block"),
            _Check("getblockchaininfo", (), "regtest", "chain", "chain name"),
        ),
    )

    class Reg:
        def chain(self, key: str) -> object:
            if key not in ("bitcoin-regtest", "regtest"):
                raise KeyError(f"unknown chain {key!r}; known: bitcoin-regtest")
            return regtest

    chain = from_registry(Reg()).get("regtest")
    first, second = chain.identity_checks()
    assert first.matches(BITCOIN_GENESIS["bitcoin-regtest"])
    assert second.matches({"chain": "regtest", "blocks": 5}) and not second.matches({"chain": "main"})


def test_from_registrylab_reads_their_data_without_copying_it():
    """The bridge: registry-lab's checked chains, no second list in rpc-mesh."""
    pytest = __import__("pytest")
    registrylab = pytest.importorskip("registrylab")
    from rpcmesh.chains import from_registrylab

    registry = from_registrylab()
    expected = {chain.key for chain in registrylab.load()}
    assert set(registry.keys()) == expected
    bitcoin = registry.get("bitcoin-regtest")
    assert bitcoin.family == "bitcoin"
    assert bitcoin.genesis_hash == registrylab.load().chain("bitcoin-regtest").genesis_hash
    assert bitcoin.identity_checks(), "an identity check has to come through the bridge"


def test_from_registrylab_accepts_an_overlay_and_names_a_missing_chain():
    pytest = __import__("pytest")
    pytest.importorskip("registrylab")
    from rpcmesh.chains import from_registrylab
    from rpcmesh.errors import ConfigError

    registry = from_registrylab()
    with pytest.raises(ConfigError):
        registry.get("no-such-chain-anywhere")
