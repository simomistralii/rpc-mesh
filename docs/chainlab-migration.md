# Moving chainlab onto rpc-mesh

chainlab keeps its own fallback and quorum today, in `src/chainlab/endpoints.py`
(`FallbackClient`, `quorum_call`, `build_clients`) on top of `src/chainlab/rpc.py`
(`JsonRpcClient`, `check_endpoint`). explorerlab imports those directly. This page
lists what a later chainlab PR would swap, and what each swap fixes. Nothing in
chainlab was changed by rpc-mesh's first release.

## What chainlab's code does not do, and rpc-mesh does

| chainlab today | effect | rpc-mesh |
| --- | --- | --- |
| no chain-identity check | a node pointed at the wrong network is served like any other | identity checks (chain ID, genesis hash) before a node answers; quarantine on mismatch |
| no health state | a dead first endpoint is tried, and times out, on every call | circuit breaker with doubling cooldowns; skipped nodes cost no request |
| no lag check | a node far behind answers `"latest"` | `max_lag` against a reference height a lone outlier cannot move |
| config order only | the first endpoint takes all the load | `priority`, `round_robin`, `fastest` |
| quorum: `agree` only when every node matches | one liar turns the result into "disagree" with no answer | strict majority (or `min_agree`), ties never win, liars quarantined |
| quorum compares `"latest"` across nodes at different heights | honest nodes a block apart "disagree" | `"latest"` pinned to one block every participant has |
| quorum joins each thread with its own timeout | N hung nodes cost up to N × (timeout + 5 s) | one shared deadline |
| a send fails over like a read | a timed-out broadcast can be sent again to another node | `Mesh.send`: one node, `AmbiguousSend` instead of a re-send |

## The swap, file by file

* `src/chainlab/endpoints.py`: `client_for(config)` returns
  `rpcmesh.Mesh.from_urls(chain, config.endpoints or (config.endpoint,), allow_nonlocal=..., username=..., password=..., cookie_file=..., timeout=...)`.
  `Mesh` has the same `call(method, *params)` and `batch(calls)` the adapters use;
  `FallbackClient.provenance()` becomes `Mesh.provenance()` (same keys: `chain`,
  `answered_by`, `attempts`, where an attempt can now also carry `skipped`).
* `quorum_call(chain, method, params, clients=...)` becomes `mesh.quorum(method, *params)`.
  `Quorum.agree` maps to `QuorumResult.ok`; `groups` keeps its shape.
* `AllEndpointsFailed` keeps its name and its `attempts`.
* chainlab's `ChainSpec` would declare its identity (EVM chain ID, Bitcoin genesis hash)
  or take it from registry-lab, so the adapters get the wrong-chain check for free.
* `src/chainlab/rpc.py`'s `check_endpoint` and denylist can be imported from
  `rpcmesh.policy`, so the rule lives in one place.
* The adapters read `client.endpoint.label` in a few messages: `Mesh` exposes
  `mesh.nodes[i].label`; a one-line property returning the first node keeps them working.

## What stays in chainlab

* The Cosmos adapter's REST client (`HttpJsonClient.get`): rpc-mesh speaks JSON-RPC only.
* Writes that chainlab builds and signs: they go through `Mesh.send`, which is
  deliberately stricter than a read.

explorerlab follows chainlab: once chainlab switches, explorerlab's status probe
can read `mesh.status()` (identity, breaker, lag per node) instead of inferring
fallback from the attempt list.
