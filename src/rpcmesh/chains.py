"""Which chain a node must be on, and how to ask it.

A :class:`ChainInfo` names a chain's family and what proves a node is on it:
an EVM chain ID, a Bitcoin-family genesis block hash, a Solana genesis hash.
The mesh runs those :class:`IdentityCheck` calls against every node before it
serves a single answer from it, so a node pointed at the wrong network is
quarantined instead of believed.

Chains come from a registry. rpc-mesh ships a small built-in one; any object
with a ``chain(key)`` method (registry-lab's ``load()`` is meant to be one)
or a JSON bundle file can stand in for it, through :func:`from_registry` and
:func:`load_bundle`. Nothing here imports registry-lab.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from rpcmesh.errors import ConfigError

FAMILIES = ("evm", "bitcoin", "solana")

#: How each family reports its height. EVM block number, Bitcoin block count,
#: Solana slot: each is "how far along is this node", which is all lag needs.
HEIGHT_METHOD = {"evm": "eth_blockNumber", "bitcoin": "getblockcount", "solana": "getSlot"}


def as_int(value: Any) -> int | None:
    """A height or chain ID as an int, from an int or a 0x hex string."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        text = value.strip().lower()
        try:
            if text.startswith("0x"):
                return int(text, 16) if len(text) > 2 else None
            return int(text, 10)
        except ValueError:
            return None
    return None


def _hex_or_none(text: str) -> int | None:
    body = text.strip()
    prefixed = body[:2] in ("0x", "0X")
    body = body[2:] if prefixed else body
    # Unprefixed text counts as hex only at hash length, so a base58 string
    # that happens to use only hex letters is not lowered by accident.
    if not body or (not prefixed and len(body) != 64):
        return None
    try:
        return int(body, 16)
    except ValueError:
        return None


@dataclass(frozen=True)
class IdentityCheck:
    """One call whose answer proves which chain a node is on."""

    method: str
    params: tuple[Any, ...] = ()
    expect: Any = None
    field: str | None = None

    def matches(self, answer: Any) -> bool:
        actual = answer
        if isinstance(actual, Mapping):
            actual = actual.get(self.field or "hash")
        elif self.field is not None:
            return False
        if isinstance(self.expect, int) and not isinstance(self.expect, bool):
            return as_int(actual) == self.expect
        if isinstance(self.expect, str) and isinstance(actual, str):
            want, got = _hex_or_none(self.expect), _hex_or_none(actual)
            if want is not None and got is not None:
                return want == got  # hex: case and 0x prefix do not matter
            return self.expect.strip() == actual.strip()  # base58 is case-sensitive
        return bool(actual == self.expect)

    def describe(self) -> str:
        return f"{self.method} = {self.expect}"

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> IdentityCheck:
        method = raw.get("method")
        if not isinstance(method, str) or not method:
            raise ConfigError(f"identity check {dict(raw)!r} has no method")
        params = raw.get("params", ())
        if not isinstance(params, (list, tuple)):
            raise ConfigError(f"identity check {method}: params must be a list")
        if "expect" not in raw:
            raise ConfigError(f"identity check {method}: expect is missing")
        fld = raw.get("field")
        return cls(method, tuple(params), raw["expect"], fld if isinstance(fld, str) else None)


@dataclass(frozen=True)
class ChainInfo:
    key: str
    family: str
    name: str = ""
    network: str = ""
    chain_id: int | None = None
    genesis_hash: str | None = None
    aliases: tuple[str, ...] = ()
    checks: tuple[IdentityCheck, ...] = field(default=())
    #: The block the genesis hash belongs to (EVM chains that start above 0).
    genesis_number: int = 0
    #: Bitcoin Core's own name for the network (``getblockchaininfo().chain``).
    chain_name: str | None = None

    def __post_init__(self) -> None:
        if self.family not in FAMILIES:
            raise ConfigError(f"chain {self.key!r}: family must be one of {', '.join(FAMILIES)}")

    @property
    def height_method(self) -> str:
        return HEIGHT_METHOD[self.family]

    def identity_checks(self) -> tuple[IdentityCheck, ...]:
        """The explicit checks, or the ones the family implies."""
        if self.checks:
            return self.checks
        derived: list[IdentityCheck] = []
        if self.family == "evm" and self.chain_id is not None:
            derived.append(IdentityCheck("eth_chainId", (), self.chain_id))
        if self.family == "evm" and self.genesis_hash:
            block = (hex(self.genesis_number), False)
            derived.append(IdentityCheck("eth_getBlockByNumber", block, self.genesis_hash, "hash"))
        if self.family == "bitcoin" and self.genesis_hash:
            derived.append(IdentityCheck("getblockhash", (self.genesis_number,), self.genesis_hash))
        if self.family == "bitcoin" and self.chain_name:
            derived.append(IdentityCheck("getblockchaininfo", (), self.chain_name, "chain"))
        if self.family == "solana" and self.genesis_hash:
            derived.append(IdentityCheck("getGenesisHash", (), self.genesis_hash))
        return tuple(derived)


class Registry(Protocol):
    def get(self, key: str) -> ChainInfo: ...

    def keys(self) -> list[str]: ...


class StaticRegistry:
    """Chains held in memory, found by key or alias."""

    def __init__(self, chains: Iterable[ChainInfo]) -> None:
        self._chains: dict[str, ChainInfo] = {}
        self._alias: dict[str, str] = {}
        for chain in chains:
            key = chain.key.lower()
            if key in self._chains or key in self._alias:
                raise ConfigError(f"chain {chain.key!r} is defined twice")
            self._chains[key] = chain
            for alias in chain.aliases:
                self._alias.setdefault(alias.lower(), key)

    def get(self, key: str) -> ChainInfo:
        wanted = key.lower()
        wanted = self._alias.get(wanted, wanted)
        try:
            return self._chains[wanted]
        except KeyError:
            raise ConfigError(f"unknown chain {key!r}; known: {', '.join(sorted(self._chains))}") from None

    def keys(self) -> list[str]:
        return sorted(self._chains)

    def chains(self) -> list[ChainInfo]:
        return [self._chains[k] for k in self.keys()]

    def overlay(self, other: Iterable[ChainInfo]) -> StaticRegistry:
        """A new registry where ``other`` replaces chains with the same key."""
        merged = {c.key.lower(): c for c in self.chains()}
        for chain in other:
            merged[chain.key.lower()] = chain
        return StaticRegistry(merged.values())


def _evm(key: str, name: str, chain_id: int, network: str = "mainnet", *aliases: str) -> ChainInfo:
    return ChainInfo(key, "evm", name, network, chain_id=chain_id, aliases=aliases)


#: Bitcoin-family genesis block hashes. ``tests/test_chains.py`` rebuilds each
#: genesis header from its published fields and hashes it, so a typo here fails.
BITCOIN_GENESIS = {
    "bitcoin": "000000000019d6689c085ae165831e934ff763ae46a2a6c172b3f1b60a8ce26f",
    "bitcoin-testnet3": "000000000933ea01ad0ee984209779baaec3ced90fa3f408719526f8d77f4943",
    "bitcoin-testnet4": "00000000da84f2bafbbc53dee25a72ae507ff4914b867c565be350b0da8bf043",
    "bitcoin-signet": "00000008819873e925422c1ff0f99f7cc9bbb232af63a077a480a3633bee1ef6",
    "bitcoin-regtest": "0f9188f13cb7b2c71f2a335e3a4fc328bf5beb436012afca590b1a11466e2206",
    "litecoin": "12a765e31ffd4059bada1e25190f6e98c99d9714d334efa41a195a7e7e04bfe2",
    "dogecoin": "1a91e3dace36e2be3bf030a65679fe821aa1d6ef92e7c9902eb318182c355691",
}

#: Solana cluster genesis hashes, as each cluster reports from getGenesisHash.
#: Unlike the Bitcoin ones these cannot be recomputed offline.
SOLANA_GENESIS = {
    "solana": "5eykt4UsFv8P8NJdTREpY1vzqKqZKvdpKuc147dw2N9d",
    "solana-devnet": "EtWTRABZaYq6iMfeYKouRu166VU2xqa1wcaWoxPkrZBG",
    "solana-testnet": "4uhcVJyU9pJkvQyS88uRDiswHXSCkY3zQawwpjk2NsNY",
}


def builtin_chains() -> list[ChainInfo]:
    chains = [
        _evm("ethereum", "Ethereum", 1, "mainnet", "eth"),
        _evm("bnb", "BNB Smart Chain", 56, "mainnet", "bsc"),
        _evm("polygon", "Polygon PoS", 137, "mainnet", "matic"),
        _evm("arbitrum", "Arbitrum One", 42161, "mainnet", "arb"),
        _evm("optimism", "OP Mainnet", 10, "mainnet", "op"),
        _evm("base", "Base", 8453, "mainnet"),
        _evm("avalanche", "Avalanche C-Chain", 43114, "mainnet", "avax"),
        _evm("sepolia", "Ethereum Sepolia", 11155111, "testnet"),
        _evm("holesky", "Ethereum Holesky", 17000, "testnet"),
        _evm("hoodi", "Ethereum Hoodi", 560048, "testnet"),
        _evm("bnb-testnet", "BNB Smart Chain testnet", 97, "testnet", "bsc-testnet"),
        _evm("polygon-amoy", "Polygon Amoy", 80002, "testnet", "amoy"),
        _evm("avalanche-fuji", "Avalanche Fuji", 43113, "testnet", "fuji"),
        _evm("anvil", "Local devnet (anvil, hardhat)", 31337, "devnet", "hardhat"),
    ]
    # The last field is what Bitcoin Core (or its fork) reports as getblockchaininfo().chain.
    btc_names = {
        "bitcoin": ("Bitcoin", "mainnet", ("btc",), "main"),
        "bitcoin-testnet3": ("Bitcoin testnet3", "testnet", ("btc-testnet3",), "test"),
        "bitcoin-testnet4": ("Bitcoin testnet4", "testnet", ("btc-testnet4",), "testnet4"),
        "bitcoin-signet": ("Bitcoin signet", "signet", ("btc-signet", "signet"), "signet"),
        "bitcoin-regtest": ("Bitcoin regtest", "regtest", ("btc-regtest", "regtest"), "regtest"),
        "litecoin": ("Litecoin", "mainnet", ("ltc",), "main"),
        "dogecoin": ("Dogecoin", "mainnet", ("doge",), "main"),
    }
    for key, genesis in BITCOIN_GENESIS.items():
        name, network, aliases, chain_name = btc_names[key]
        chains.append(
            ChainInfo(
                key, "bitcoin", name, network, genesis_hash=genesis, aliases=aliases, chain_name=chain_name
            )
        )
    sol_names = {
        "solana": ("Solana mainnet-beta", "mainnet", ("sol", "solana-mainnet")),
        "solana-devnet": ("Solana devnet", "devnet", ("sol-devnet",)),
        "solana-testnet": ("Solana testnet", "testnet", ("sol-testnet",)),
    }
    for key, genesis in SOLANA_GENESIS.items():
        name, network, aliases = sol_names[key]
        chains.append(ChainInfo(key, "solana", name, network, genesis_hash=genesis, aliases=aliases))
    return chains


def builtin_registry() -> StaticRegistry:
    return StaticRegistry(builtin_chains())


def _field(obj: Any, name: str) -> Any:
    if isinstance(obj, Mapping):
        return obj.get(name)
    return getattr(obj, name, None)


def chain_from(obj: Any) -> ChainInfo:
    """A :class:`ChainInfo` from a mapping or any object with the same fields.

    Reads ``key``, ``family``, ``name``, ``network``, ``chain_id``,
    ``genesis_hash`` and ``aliases``, and ``identity_checks`` either as a list
    of ``{"method", "params", "expect"}`` mappings or as a method returning one.
    """
    key = _field(obj, "key")
    family = _field(obj, "family")
    if not isinstance(key, str) or not key:
        raise ConfigError(f"registry entry {obj!r} has no key")
    if family not in FAMILIES:
        raise ConfigError(f"registry entry {key!r}: unsupported family {family!r}")
    chain_id = _field(obj, "chain_id")
    if chain_id is not None:
        chain_id = as_int(chain_id)
        if chain_id is None:
            raise ConfigError(f"registry entry {key!r}: chain_id is not a number")
    genesis = _field(obj, "genesis_hash")
    genesis_number: Any = 0
    nested = _field(obj, "genesis")  # registry-lab: {"number": n, "hash": h}
    if nested is not None:
        if genesis is None:
            genesis = _field(nested, "hash")
        genesis_number = _field(nested, "number") or 0
        if isinstance(genesis_number, bool) or not isinstance(genesis_number, int) or genesis_number < 0:
            raise ConfigError(f"registry entry {key!r}: genesis.number must be a block number")
    bitcoin = _field(obj, "bitcoin")  # registry-lab: {"chain_name": "main", ...}
    chain_name = _field(bitcoin, "chain_name") if bitcoin is not None else _field(obj, "chain_name")
    raw_checks = _field(obj, "identity_checks")
    if callable(raw_checks):
        raw_checks = raw_checks()
    checks: tuple[IdentityCheck, ...] = ()
    if raw_checks:
        if not isinstance(raw_checks, Sequence) or isinstance(raw_checks, (str, bytes)):
            raise ConfigError(f"registry entry {key!r}: identity_checks must be a list")
        checks = tuple(
            c if isinstance(c, IdentityCheck) else IdentityCheck.from_mapping(_as_mapping(c))
            for c in raw_checks
        )
    aliases = _field(obj, "aliases") or ()
    return ChainInfo(
        key=key,
        family=family,
        name=str(_field(obj, "name") or key),
        network=str(_field(obj, "network") or ""),
        chain_id=chain_id,
        genesis_hash=genesis if isinstance(genesis, str) else None,
        aliases=tuple(str(a) for a in aliases if isinstance(a, str)),
        checks=checks,
        genesis_number=genesis_number,
        chain_name=chain_name if isinstance(chain_name, str) and chain_name else None,
    )


def _as_mapping(raw: Any) -> Mapping[str, Any]:
    if isinstance(raw, Mapping):
        return raw
    return {k: getattr(raw, k) for k in ("method", "params", "expect", "field") if hasattr(raw, k)}


class _ForeignRegistry:
    """Wraps an object with ``chain(key)`` (and ``chains()``) as a registry."""

    def __init__(self, source: Any) -> None:
        if not callable(getattr(source, "chain", None)):
            raise ConfigError("a registry needs a chain(key) method")
        self._source = source

    def get(self, key: str) -> ChainInfo:
        try:
            found = self._source.chain(key)
        except (KeyError, LookupError) as exc:
            raise ConfigError(f"unknown chain {key!r} in the registry: {exc}") from None
        if found is None:
            raise ConfigError(f"unknown chain {key!r} in the registry")
        return chain_from(found)

    def keys(self) -> list[str]:
        lister = getattr(self._source, "chains", None)
        if not callable(lister):
            return []
        return sorted(str(_field(c, "key")) for c in lister())


def from_registry(source: Any) -> Registry:
    """Adapt registry-lab's registry (or anything shaped like it)."""
    if isinstance(source, StaticRegistry):
        return source
    return _ForeignRegistry(source)


def from_registrylab(*overlays: Any, strict: bool | None = None) -> Registry:
    """registry-lab's checked data, as this library's registry.

    registry-lab is where a chain's identity is a cited fact, and this is the
    bridge to it: no chain list is copied here, so a chain added there is known
    here without a second edit. It is an optional dependency, imported only when
    this is called, so rpc-mesh keeps working without it.

    ``overlays`` and ``strict`` are passed straight to ``registrylab.load``, which
    is how registry-lab documents a chain nothing upstream can cite (a devnet
    you just started).
    """
    import importlib

    try:
        registrylab = importlib.import_module("registrylab")
    except ImportError:
        raise ConfigError(
            "registry-lab is not installed; install it or pass a registry to Mesh yourself"
        ) from None
    return from_registry(registrylab.load(*overlays, strict=strict))


#: The bundle ``registry-lab export`` writes. Its chains carry ``genesis``
#: (``number``, ``hash``) and, on Bitcoin-family chains, ``bitcoin.chain_name``;
#: both become identity checks, the same ones registry-lab's own
#: ``identity_checks()`` returns. Its tokens, ABIs and sources are ignored.
BUNDLE_FORMAT = "registry-lab/1"


def load_bundle(path: str | Path) -> StaticRegistry:
    """A registry from a JSON file.

    Takes a ``registry-lab export`` bundle (``"format": "registry-lab/1"``),
    or ``{"chains": [...]}``, ``{"chains": {key: {...}}}`` or a bare list.
    Extra fields in each entry are ignored; a bundle that names another format
    is refused rather than half-read.
    """
    file = Path(path)
    try:
        data = json.loads(file.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ConfigError(f"cannot read chain bundle {file}: {exc}") from None
    except ValueError as exc:
        raise ConfigError(f"chain bundle {file} is not JSON: {exc}") from None
    if isinstance(data, Mapping) and "format" in data:
        fmt = data["format"]
        if fmt != BUNDLE_FORMAT:
            raise ConfigError(
                f"chain bundle {file} is in format {fmt!r}; rpc-mesh reads {BUNDLE_FORMAT!r} "
                "(registry-lab export) or a plain list of chains"
            )
    entries = data.get("chains") if isinstance(data, Mapping) else data
    if isinstance(entries, Mapping):
        entries = [{"key": k, **v} if isinstance(v, Mapping) else v for k, v in entries.items()]
    if not isinstance(entries, list):
        raise ConfigError(f"chain bundle {file} has no list of chains")
    return StaticRegistry(chain_from(entry) for entry in entries)
