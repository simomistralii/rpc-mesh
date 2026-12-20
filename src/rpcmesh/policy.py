"""The self-hosted-only rule, in one place.

Before any socket opens, :func:`check_endpoint` refuses:

* any scheme other than ``http`` or ``https``;
* hosted RPC providers and block explorers, even with ``allow_nonlocal``;
* any host that is not this machine, unless ``allow_nonlocal`` is set for that
  chain (a node on another box in your own network).

The method lists decide what may be asked of several nodes at once (quorum is
read-only by construction) and what must go through :meth:`Mesh.send`.
"""

from __future__ import annotations

import ipaddress
import urllib.parse
from dataclasses import dataclass

from rpcmesh.errors import PolicyError

LOCAL_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "localhost", "::1", "0.0.0.0"})

#: Hosted blockchain APIs and explorers. Refused whatever the config says: the
#: point of the project is that these are never used.
BLOCKED_HOST_PATTERNS: tuple[str, ...] = (
    # hosted RPC providers
    "infura.io",
    "alchemy.com",
    "alchemyapi.io",
    "quicknode.com",
    "quiknode.pro",
    "moralis.io",
    "chainstack.com",
    "ankr.com",
    "publicnode.com",
    "llamarpc.com",
    "blockpi.network",
    "getblock.io",
    "nodereal.io",
    "onfinality.io",
    "gateway.fm",
    "drpc.org",
    "blastapi.io",
    "nownodes.io",
    "cryptoapis.io",
    "helius.xyz",
    "helius-rpc.com",
    "genesysgo.net",
    "triton.one",
    "pokt.network",
    "chainnodes.org",
    "1rpc.io",
    "omniatech.io",
    "rpc.thirdweb.com",
    "tenderly.co",
    "binance.org",
    "bnbchain.org",
    "polygon-rpc.com",
    "cloudflare-eth.com",
    "mainnet.solana.com",
    "api.mainnet-beta.solana.com",
    "api.devnet.solana.com",
    "api.testnet.solana.com",
    # explorers
    "etherscan.io",
    "bscscan.com",
    "solscan.io",
    "blockchair.com",
    "mempool.space",
    "blockstream.info",
    "blockchain.info",
    "blockscout.com",
    "polygonscan.com",
    "snowtrace.io",
    "arbiscan.io",
    "basescan.org",
    "solana.fm",
    "solanaexplorer.org",
    "explorer.solana.com",
    "blockexplorer.com",
    "btc.com",
)

#: Methods that change the chain. ``Mesh.call`` and ``Mesh.quorum`` refuse
#: them; only ``Mesh.send`` broadcasts, to one node, with no ambiguous resend.
WRITE_METHODS: frozenset[str] = frozenset(
    {
        "eth_sendRawTransaction",
        "eth_sendTransaction",
        "eth_sign",
        "eth_signTransaction",
        "personal_sendTransaction",
        "sendrawtransaction",
        "submitpackage",
        "sendtoaddress",
        "sendmany",
        "sendTransaction",
        "requestAirdrop",
    }
)

#: Methods quorum mode may ask. Everything here reads.
READ_ONLY_METHODS: frozenset[str] = frozenset(
    {
        # EVM
        "web3_clientVersion",
        "net_version",
        "eth_chainId",
        "eth_blockNumber",
        "eth_getBlockByNumber",
        "eth_getBlockByHash",
        "eth_getBlockTransactionCountByNumber",
        "eth_getTransactionByHash",
        "eth_getTransactionReceipt",
        "eth_getBalance",
        "eth_getCode",
        "eth_getStorageAt",
        "eth_getTransactionCount",
        "eth_getLogs",
        "eth_call",
        "eth_gasPrice",
        "eth_feeHistory",
        "eth_syncing",
        # Bitcoin Core
        "getblockchaininfo",
        "getnetworkinfo",
        "getblockcount",
        "getbestblockhash",
        "getblockhash",
        "getblock",
        "getblockheader",
        "getblockstats",
        "getrawtransaction",
        "gettxout",
        "getmempoolinfo",
        "scantxoutset",
        "decoderawtransaction",
        "estimatesmartfee",
        # Solana
        "getVersion",
        "getHealth",
        "getGenesisHash",
        "getSlot",
        "getBlockHeight",
        "getEpochInfo",
        "getBlock",
        "getTransaction",
        "getBalance",
        "getAccountInfo",
        "getSignaturesForAddress",
        "getFeeForMessage",
        "getLatestBlockhash",
        "getSupply",
        "getTokenAccountBalance",
    }
)


@dataclass(frozen=True)
class Endpoint:
    """A checked endpoint. ``label`` never contains credentials or a query."""

    url: str
    scheme: str
    host: str
    port: int | None
    path: str

    @property
    def label(self) -> str:
        host = f"[{self.host}]" if ":" in self.host else self.host
        port = f":{self.port}" if self.port else ""
        return f"{host}{port}{self.path}".rstrip("/")


def parse_endpoint(url: str) -> Endpoint:
    if not isinstance(url, str) or not url.strip():
        raise PolicyError(f"endpoint {url!r} is empty")
    if any(ord(ch) < 0x21 for ch in url):
        raise PolicyError(f"endpoint {url!r} contains whitespace or control characters")
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError as exc:
        raise PolicyError(f"unparseable endpoint {url!r}: {exc}") from exc
    scheme = parsed.scheme.lower()
    # "infura.io." is the same name as "infura.io" to DNS; drop the trailing
    # dot so it cannot step around the denylist.
    host = (parsed.hostname or "").lower().rstrip(".")
    if not scheme:
        raise PolicyError(f"endpoint {url!r} has no scheme; use http:// or https://")
    try:
        port = parsed.port
    except ValueError as exc:
        raise PolicyError(f"endpoint {url!r} has an invalid port: {exc}") from exc
    return Endpoint(url=url, scheme=scheme, host=host, port=port, path=parsed.path.rstrip("/"))


def is_local(host: str) -> bool:
    if host in LOCAL_HOSTS:
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def check_endpoint(url: str, *, allow_nonlocal: bool = False) -> Endpoint:
    """Return the parsed endpoint, or raise :class:`PolicyError` with the reason."""
    endpoint = parse_endpoint(url)
    if endpoint.scheme not in {"http", "https"}:
        raise PolicyError(f"endpoint {url!r} uses {endpoint.scheme!r}; only http and https are allowed")
    if not endpoint.host:
        raise PolicyError(f"endpoint {url!r} has no host")
    for pattern in BLOCKED_HOST_PATTERNS:
        if endpoint.host == pattern or endpoint.host.endswith("." + pattern):
            raise PolicyError(
                f"endpoint {endpoint.label!r} is a hosted blockchain API or explorer ({pattern}); "
                "rpc-mesh talks only to nodes you run yourself"
            )
    if not is_local(endpoint.host) and not allow_nonlocal:
        raise PolicyError(
            f"endpoint {endpoint.label!r} is not on this machine; set allow_nonlocal for that chain "
            "if it is a node you run on your own network"
        )
    return endpoint


def check_read_method(method: str) -> None:
    if method in WRITE_METHODS:
        raise PolicyError(f"{method} changes the chain; use Mesh.send, which never re-sends")


def check_quorum_method(method: str) -> None:
    if method not in READ_ONLY_METHODS:
        raise PolicyError(f"quorum is read-only: {method!r} is not on the allowlist, so it is refused")
