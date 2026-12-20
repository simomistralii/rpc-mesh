<p align="center">
  <img src="docs/assets/banner.svg" alt="rpc-mesh: many nodes in, health-checked, verified and outvoted, one answer out" width="100%">
</p>

<p align="center">
  <a href="https://github.com/simomistralii/rpc-mesh/actions/workflows/ci.yml"><img alt="CI" src="https://github.com/simomistralii/rpc-mesh/actions/workflows/ci.yml/badge.svg"></a>
  <a href="https://github.com/simomistralii/rpc-mesh/actions/workflows/codeql.yml"><img alt="CodeQL" src="https://github.com/simomistralii/rpc-mesh/actions/workflows/codeql.yml/badge.svg"></a>
  <img alt="Python 3.10 to 3.14" src="https://img.shields.io/badge/python-3.10%20%E2%80%93%203.14-3776ab">
  <img alt="Runtime dependencies: none" src="https://img.shields.io/badge/runtime%20deps-0-34d399">
  <img alt="Hosted RPC and explorers: refused" src="https://img.shields.io/badge/hosted%20RPC%20%26%20explorers-refused-fb7185">
  <img alt="Typed: mypy clean" src="https://img.shields.io/badge/typing-mypy%20clean-2a6db2">
  <a href="LICENSE"><img alt="License: MIT" src="https://img.shields.io/badge/license-MIT-blue"></a>
</p>

<p align="center">
  <a href="#quick-start">Quick start</a> ·
  <a href="#what-the-mesh-decides">What it decides</a> ·
  <a href="#failover">Failover</a> ·
  <a href="#quorum">Quorum</a> ·
  <a href="#circuit-breaker">Breaker</a> ·
  <a href="#the-rule-enforced-in-code">The rule</a> ·
  <a href="#one-local-url-for-every-app">Local endpoint</a> ·
  <a href="#honest-limits">Limits</a>
</p>

# rpc-mesh

You run more than one node for a chain, because nodes go down, fall behind,
get pointed at the wrong network, or are simply wrong. **rpc-mesh** turns that
list of nodes into one dependable endpoint: it checks each node is on the
chain you asked for, keeps track of which ones are healthy, rotates between
them, fails over when one breaks, and, when it matters, asks several of them
the same question and only believes what a majority agrees on.

It is the RPC layer of the [lab repos](https://github.com/simomistralii),
pulled out of [chainlab](https://github.com/simomistralii/chainlab) into a
component of its own. Like the rest of them it never talks to a hosted RPC
provider or a block explorer: every node is one you run, and the list of
refused hosts is enforced in code before a socket opens.

| | |
| --- | --- |
| **Fallback** | the first healthy node answers; a failure moves to the next, and every attempt is recorded with its reason |
| **Rotation** | `priority` (config order), `round_robin`, or `fastest` (latency EWMA) |
| **Health checks** | right chain (chain ID or genesis hash), height and lag, a circuit breaker with doubling cooldowns |
| **Quorum** | a strict majority of in-sync nodes, `"latest"` pinned to one block, liars quarantined after repeat offences |
| **Safe send** | a signed transaction goes to one node and is never re-sent after an ambiguous failure |
| **Chains** | Bitcoin family, EVM, Solana: 24 built in, more from a registry file or [registry-lab](https://github.com/simomistralii/registry-lab) |
| **Gives you** | a Python API, a CLI where every command takes `--json`, and a local JSON-RPC endpoint per chain |
| **Depends on** | nothing at runtime: the standard library only |
| **Tested by** | 270 tests against fake nodes that misbehave on purpose, with every socket outside 127.0.0.1 blocked |

## Quick start

rpc-mesh is not on PyPI. Install it from this repository:

```console
$ pip install git+https://github.com/simomistralii/rpc-mesh
$ rpc-mesh --version
rpc-mesh 0.1.0
```

Write a config with the nodes you run (see [`examples/mesh.json`](examples/mesh.json)):

```json
{
  "chains": {
    "ethereum": {
      "endpoints": ["http://127.0.0.1:8545", "http://127.0.0.1:8546", "http://192.168.1.20:8545"],
      "allow_nonlocal": true,
      "strategy": "fastest"
    },
    "bitcoin": {
      "endpoints": ["http://127.0.0.1:8332"],
      "cookie_file": "~/.bitcoin/.cookie"
    }
  }
}
```

Then:

```console
$ rpc-mesh status -c mesh.json                                  # every node: chain, height, lag, breaker
$ rpc-mesh call -c mesh.json ethereum eth_getBalance 0xYourAddress latest
$ rpc-mesh quorum -c mesh.json ethereum eth_getBalance 0xYourAddress --confirmations 2
$ rpc-mesh serve -c mesh.json                                   # http://127.0.0.1:8645/ethereum
```

Exit codes: `0` ok · `1` no healthy node, or every node failed · `2` bad usage,
bad config or a refused endpoint · `3` the nodes did not agree.

From Python:

```python
from rpcmesh import Mesh

mesh = Mesh.from_urls("ethereum", ["http://127.0.0.1:8545", "http://127.0.0.1:8546"])
balance = mesh.call("eth_getBalance", "0x…", "latest")   # fallback + rotation
print(mesh.provenance())                                   # who answered, who was skipped and why
agreed = mesh.quorum("eth_getBalance", "0x…")              # majority, pinned to one block
tx_hash = mesh.send("eth_sendRawTransaction", "0x02f8…")   # one node, never re-sent if unsure
```

## What the mesh decides

This is the scenario the banner is drawn from: eight fake nodes from
[`tools/fakenode.py`](tools/fakenode.py) behind one mesh, five of them bad.
`tools/figures.py` runs it and writes this block, and a test fails if the
block and the code ever disagree.

<!-- demo:start -->
```console
>>> mesh = Mesh("anvil", fleet, max_disagreements=2)   # 8 fake nodes, 5 of them bad
>>> mesh.status()
endpoint  behaves      state        height  lag  detail
node-a    honest       healthy        1000    0
node-b    slow         healthy        1000    0
node-c    lying        healthy        1000    0
node-d    wrong-chain  quarantined               wrong chain: eth_chainId answered 0x1, expected 31337
node-e    lagging      lagging         975   25
node-f    down         unreachable               cannot reach node-f: connection refused
node-g    garbage      unreachable               node-g answered something that is not JSON
node-h    honest       healthy        1000    0

>>> result = mesh.quorum("eth_getBalance", addr)   # "latest" is pinned to one block
value 0x9c2109d289549e8: 3/4 nodes agree at block 1000, outvoted: node-c
>>> mesh.quorum("eth_getBalance", addr)            # the liar disagrees again
3/4 agree; node-c disagreed with the quorum 2 times in a row
```
<!-- demo:end -->

Three things to notice. The wrong-chain node is never asked anything after
its identity check. The liar looks healthy (it answers fast and is at the tip)
until it is outvoted, and after two disagreements in a row it is quarantined
like the wrong-chain node. And the quorum asked four nodes, not eight: the
others were excluded with a reason before a single question went out.

## Failover

<p align="center"><img src="docs/assets/failover.svg" alt="One call: the nodes it skipped, tried and the one that answered" width="100%"></p>

`Mesh.call` walks the nodes in strategy order. Nodes the mesh already knows
are bad (wrong chain, quarantined, too far behind, cooling off after failures,
never verified) are skipped without a request. A node that fails is counted
toward its breaker and the next one is tried. An answer that every honest node
would give, such as a revert or invalid params (`3`, `-32602`, `-32600`,
`-32700`), is returned straight away instead of being asked of every node.
`Mesh.provenance()` says who answered and what happened to everyone else.

`Mesh.batch` sends several reads in one request and has **one** node answer
all of them, so the rows come from the same view of the chain.

## Quorum

<p align="center"><img src="docs/assets/quorum.svg" alt="Block pinning turns false disagreement into agreement" width="100%"></p>

`Mesh.quorum` asks every trusted, in-sync node at once, with **one deadline
for all of them**, and groups the answers. The result is the answer a strict
majority of the nodes asked returned (or `min_agree` of them); a tie is never
a winner. Nodes in the minority are counted, and quarantined after
`max_disagreements` disagreements in a row.

Two honest nodes a block apart give different balances for `"latest"`, which
is not a disagreement worth reporting. On EVM chains the mesh pins `"latest"`
(including an omitted block argument and `eth_getLogs` ranges) to the lowest
tip among the nodes asked, minus `confirmations`, so honest nodes compare the
same block. Solana answers are compared on their `value`, not their
`context.slot`. Only read-only methods are allowed in a quorum.

## Circuit breaker

<p align="center"><img src="docs/assets/breaker.svg" alt="A node down for 60 seconds, cooldowns doubling, then reverified" width="100%"></p>

After `failure_threshold` failures in a row a node is skipped for `cooldown`
seconds. The first call after that is a trial; a failed trial doubles the
cooldown, up to `max_cooldown`. A node that comes back has its identity checked
again before it serves anything, because a restarted node may be a different
chain. Heights are refreshed every `height_ttl` seconds and identities every
`reverify_after` seconds.

A node is **lagging** when it is more than `max_lag` behind a reference height
(5 blocks on EVM, 2 on Bitcoin, 150 slots on Solana by default). The reference
is the highest height that at least half the nodes are within `max_lag` of: with
two nodes the higher one wins, so a stalled node is caught; with three or more,
one node claiming a height nobody else has cannot make every honest node look
behind.

## The rule, enforced in code

<p align="center"><img src="docs/assets/policy.svg" alt="The endpoint policy: each verdict is check_endpoint run on that URL" width="100%"></p>

`check_endpoint` runs on every URL before a socket opens. It refuses any
scheme but `http` and `https`, refuses hosted RPC providers and explorers by
name (even with `allow_nonlocal`), and refuses anything off this machine
unless that chain's config says `allow_nonlocal` for a node on your own
network. The transport ignores `HTTP(S)_PROXY`, never follows redirects (a
redirect would carry your node's credentials to a host the policy never saw),
and caps answers at 32 MiB.

## One local URL for every app

```console
$ rpc-mesh serve -c mesh.json
rpc-mesh 0.1.0 serving bitcoin, ethereum on http://127.0.0.1:8645
```

Point a wallet, an explorer or a script at `http://127.0.0.1:8645/ethereum` and
every call goes through the mesh. `GET /health` returns every chain's node
table (HTTP 503 when a chain has no healthy node). Signed transactions are
refused unless you start it with `--allow-send`, and then go through
`Mesh.send`. It binds to 127.0.0.1, answers only to `localhost`-style `Host`
headers (so a DNS-rebinding page cannot reach it), refuses browser `Origin`s
unless you allow them, takes only `application/json` bodies up to 1 MiB, and
answers a JSON-RPC batch by running each request through the mesh.

## Chains

Every built-in chain has an identity check; the Bitcoin-family genesis hashes
are recomputed from their published block headers by a test.

<!-- chains:start -->
| chain | family | checked with |
| --- | --- | --- |
| `anvil` | evm | `eth_chainId` = `31337` |
| `arbitrum` | evm | `eth_chainId` = `42161` |
| `avalanche` | evm | `eth_chainId` = `43114` |
| `avalanche-fuji` | evm | `eth_chainId` = `43113` |
| `base` | evm | `eth_chainId` = `8453` |
| `bitcoin` | bitcoin | `getblockhash` = `000000000019d668…ce26f` |
| `bitcoin-regtest` | bitcoin | `getblockhash` = `0f9188f13cb7b2c7…e2206` |
| `bitcoin-signet` | bitcoin | `getblockhash` = `00000008819873e9…e1ef6` |
| `bitcoin-testnet3` | bitcoin | `getblockhash` = `000000000933ea01…f4943` |
| `bitcoin-testnet4` | bitcoin | `getblockhash` = `00000000da84f2ba…bf043` |
| `bnb` | evm | `eth_chainId` = `56` |
| `bnb-testnet` | evm | `eth_chainId` = `97` |
| `dogecoin` | bitcoin | `getblockhash` = `1a91e3dace36e2be…55691` |
| `ethereum` | evm | `eth_chainId` = `1` |
| `holesky` | evm | `eth_chainId` = `17000` |
| `hoodi` | evm | `eth_chainId` = `560048` |
| `litecoin` | bitcoin | `getblockhash` = `12a765e31ffd4059…4bfe2` |
| `optimism` | evm | `eth_chainId` = `10` |
| `polygon` | evm | `eth_chainId` = `137` |
| `polygon-amoy` | evm | `eth_chainId` = `80002` |
| `sepolia` | evm | `eth_chainId` = `11155111` |
| `solana` | solana | `getGenesisHash` = `5eykt4UsFv8P8NJd…w2N9d` |
| `solana-devnet` | solana | `getGenesisHash` = `EtWTRABZaYq6iMfe…krZBG` |
| `solana-testnet` | solana | `getGenesisHash` = `4uhcVJyU9pJkvQyS…2NsNY` |
<!-- chains:end -->

Add your own in the config (`"chain": {"family": "evm", "chain_id": 1337}`),
from a bundle file (`"registry": "chains.json"`), or from any object with a
`chain(key)` method. A bundle can be the file `registry-lab export` writes
(format `registry-lab/1`): each chain's genesis hash, genesis block and Bitcoin
network name become the same identity checks registry-lab itself runs.

```console
$ registry-lab export --out chains.json
$ rpc-mesh chains --registry chains.json
```

The object route is how
[registry-lab](https://github.com/simomistralii/registry-lab) plugs in from
Python, without rpc-mesh importing it:

```python
from rpcmesh.chains import from_registry
registry = from_registry(registrylab.load())       # each chain's identity_checks() become the mesh's
mesh = Mesh("eth", transports, registry=registry)
```

Its `rpc_urls()` are still URLs like any other: hosted ones are refused here.

## Where it sits

| repo | uses rpc-mesh for |
| --- | --- |
| [chainlab](https://github.com/simomistralii/chainlab) | today it has its own `FallbackClient` and `quorum_call`; [docs/chainlab-migration.md](docs/chainlab-migration.md) lists what a later PR would swap and what it would fix |
| [explorerlab](https://github.com/simomistralii/explorerlab) | reads through chainlab's fallback and quorum, so it would gain the same once chainlab switches |
| [registry-lab](https://github.com/simomistralii/registry-lab) | the canonical chain list the identity checks come from |

## What was verified, and what was not

Verified, by the test suite and CI:

* every behaviour of the fake fleet (slow, hung, lying, wrong chain, lagging,
  flaky, down, garbage, HTTP 500, redirects) in process and over real HTTP on
  127.0.0.1, with the CLI and the server as separate processes;
* the CLI and the server from an installed wheel, run outside the checkout;
* the Bitcoin, testnet3, testnet4, signet, regtest, Litecoin and Dogecoin genesis
  hashes, recomputed from their headers;
* that a quorum with hung nodes waits once for all of them, not once per node.

Not verified here: runs against real Bitcoin Core, Geth/Anvil or Solana nodes.
The fake nodes speak the same JSON-RPC shapes, but real clients have quirks the
fakes do not. The Solana cluster genesis hashes are the ones the clusters
publish; unlike the Bitcoin ones they cannot be recomputed offline.

## Honest limits

* **Two nodes cannot outvote anything.** With two nodes that disagree the mesh
  can tell you they disagree, not which one is right. Quorum needs three or more.
* **Agreement is only as good as independence.** Three nodes that sync from the
  same upstream, or run the same buggy client, can agree on the same wrong answer.
* **A liar can look healthy.** Health checks catch down, slow, behind and
  wrong-chain nodes. A node that is on the right chain and at the tip but lies
  about state is caught only by `quorum`, not by `call`.
* **Pinning is EVM only.** On Bitcoin and Solana ask height-specific questions
  (`getblockhash 840000`) when you want nodes to agree.
* **HTTP JSON-RPC only.** No WebSocket subscriptions, no Cosmos REST.
* **`send` is careful, not magic.** It will not re-send after an ambiguous
  failure; it does not track nonces or look the transaction up for you.

## Development

```console
$ pip install -e ".[dev]"
$ python -m pytest                   # sockets beyond 127.0.0.1 are blocked
$ ruff check src tests tools && mypy
$ python tools/figures.py            # redraw docs/assets/*.svg and the README blocks
$ python tools/fakenode.py --behaviour lying --port 9545   # a misbehaving node to play with
```

MIT licensed. See [SECURITY.md](SECURITY.md) to report a problem and
[CONTRIBUTING.md](CONTRIBUTING.md) to help.
