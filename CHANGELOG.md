# Changelog

## 0.1.2 (2026-12-21)

`rpc-mesh --version` reports the installed version again: 0.1.1 shipped the
0.1.0 string in `__version__`. No other change.

## 0.1.1 (2026-12-21)

Documentation only. 0.1.0 was built while the README still said the package was
not on PyPI, so its PyPI page described an install from git. No code changed.

## Unreleased

* Reads the bundle `registry-lab export` writes (format `registry-lab/1`): genesis
  hashes, genesis block numbers and Bitcoin network names become identity checks.
  A bundle in another format is refused instead of half-read.
* Built-in Bitcoin-family chains also check `getblockchaininfo().chain`.

## 0.1.0 (2026-12-20)

First release, pulled out of chainlab's `endpoints.py` and rebuilt as a component.

* `Mesh`: fallback with provenance, `priority` / `round_robin` / `fastest` rotation,
  identity checks (EVM chain ID, Bitcoin-family and Solana genesis hashes),
  circuit breaker with doubling cooldowns, lag detection, `batch`.
* `Mesh.quorum`: strict majority of in-sync nodes, `"latest"` pinned to one block
  on EVM, one shared deadline, liars quarantined after repeat disagreements.
* `Mesh.send`: one node, never re-sent after an ambiguous failure.
* 20 built-in chains; a registry adapter for registry-lab and JSON bundles.
* CLI: `chains`, `status`, `call`, `quorum`, `serve`.
* `rpc-mesh serve`: a local JSON-RPC endpoint per chain with `/health`.
* Fake misbehaving nodes (`tools/fakenode.py`) and figures drawn from the code.
