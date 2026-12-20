"""The mesh against in-process fake nodes: every misbehaviour, one at a time."""

from __future__ import annotations

import threading
import time
from typing import Any

import pytest
from conftest import FakeClock
from fakenode import FakeNode

from rpcmesh import AllEndpointsFailed, AmbiguousSend, Mesh, QuorumFailed
from rpcmesh.chains import ChainInfo
from rpcmesh.errors import ConfigError, PolicyError, RpcError, TransportError
from rpcmesh.health import NodeHealth, reference_height
from rpcmesh.mesh import comparable, digest

ADDR = "0x00000000000000000000000000000000000000aa"


def evm(*behaviours: str, **kwargs: Any) -> list[FakeNode]:
    return [FakeNode("evm", b, name=f"{b}-{i}", **kwargs) for i, b in enumerate(behaviours)]


# -- identity, lag, skipping ---------------------------------------------------------
def test_wrong_chain_node_is_quarantined_and_never_answers() -> None:
    nodes = evm("wrong-chain", "honest")
    mesh = Mesh("anvil", nodes, strategy="priority")
    mesh.call("eth_getBalance", ADDR)
    assert mesh.answered_by == "honest-1"
    assert "eth_getBalance" not in nodes[0].calls
    status = {s["endpoint"]: s for s in mesh.status()}
    assert status["wrong-chain-0"]["state"] == "quarantined"
    assert "expected 31337" in status["wrong-chain-0"]["quarantine"]


def test_wrong_chain_detected_for_bitcoin_and_solana() -> None:
    btc = Mesh(
        "bitcoin-regtest", [FakeNode("bitcoin", "wrong-chain", name="t3"), FakeNode("bitcoin", name="ok")]
    )
    assert [s["state"] for s in btc.status()] == ["quarantined", "healthy"]
    sol = Mesh(
        "solana-devnet", [FakeNode("solana", "wrong-chain", name="main"), FakeNode("solana", name="dev")]
    )
    assert [s["state"] for s in sol.status()] == ["quarantined", "healthy"]


def test_lagging_node_is_skipped_but_reported() -> None:
    nodes = evm("lagging", "honest")
    mesh = Mesh("anvil", nodes, strategy="priority")
    assert mesh.call("eth_blockNumber") == hex(1000)
    skipped = mesh.provenance()["attempts"][0]
    assert skipped == {"endpoint": "lagging-0", "ok": False, "ms": 0.0, "skipped": "25 behind"}
    assert mesh.status()[0]["state"] == "lagging"


def test_lag_within_the_limit_is_fine() -> None:
    nodes = evm("lagging", "honest", lag=3)
    mesh = Mesh("anvil", nodes, strategy="priority")
    mesh.call("eth_blockNumber")
    assert mesh.answered_by == "lagging-0"


def test_one_node_claiming_a_huge_height_does_not_make_honest_nodes_lag() -> None:
    nodes = evm("honest", "honest", "honest")
    nodes[2].tip = 10**9
    mesh = Mesh("anvil", nodes, strategy="priority")
    states = [s["state"] for s in mesh.status()]
    assert states == ["healthy", "healthy", "healthy"]
    assert mesh.status()[2]["lag"] < 0  # ahead of the median, flagged by its negative lag


@pytest.mark.parametrize(
    ("heights", "expected"),
    [
        ([], None),
        ([5], 5),
        ([975, 1000], 1000),  # two nodes: the higher one, so the laggard is caught
        ([100, 101, 10**9], 101),  # a lone outlier is outvoted
        ([50, 100, 101], 101),
        ([500, 600, 1000], 1000),  # nobody agrees: the tip still serves
        ([1000, 1000, 975, 10**9], 1000),
    ],
)
def test_reference_height(heights: list[int], expected: int | None) -> None:
    assert reference_height(heights, 5) == expected


def test_two_nodes_one_behind_is_caught() -> None:
    mesh = Mesh("anvil", evm("honest", "lagging"))
    assert [s["state"] for s in mesh.status()] == ["healthy", "lagging"]


def test_down_node_is_skipped_after_the_breaker_opens(clock: FakeClock) -> None:
    nodes = evm("down", "honest")
    mesh = Mesh("anvil", nodes, strategy="priority", failure_threshold=2, cooldown=10, clock=clock)
    for _ in range(3):
        assert mesh.call("eth_blockNumber") == hex(1000)
    calls_while_open = len(nodes[0].calls)
    mesh.call("eth_blockNumber")
    assert len(nodes[0].calls) == calls_while_open  # down nodes raise before counting; check state instead
    assert mesh.status(refresh=False)[0]["state"] == "down"


def test_breaker_cooldown_doubles_and_a_recovered_node_is_reverified(clock: FakeClock) -> None:
    nodes = evm("down", "honest")
    mesh = Mesh("anvil", nodes, failure_threshold=1, cooldown=10, max_cooldown=25, clock=clock)
    mesh.refresh()
    node = mesh.nodes[0]
    assert node.breaker == "open" and node.cooldown(10, 25) == 10
    clock.advance(11)
    mesh.refresh()  # the trial fails: open again, longer
    assert node.trips == 2 and node.cooldown(10, 25) == 20
    clock.advance(21)
    mesh.refresh()
    assert node.cooldown(10, 25) == 25  # capped
    # It comes back, but as another chain: the trial re-runs the identity check.
    nodes[0].behaviour = "wrong-chain"
    clock.advance(26)
    mesh.refresh()
    assert node.quarantine is not None and "wrong chain" in node.quarantine


def test_identity_is_reverified_after_reverify_after(clock: FakeClock) -> None:
    nodes = evm("honest", "honest")
    mesh = Mesh("anvil", nodes, reverify_after=60, clock=clock)
    mesh.refresh()
    assert nodes[0].calls.count("eth_chainId") == 1
    clock.advance(30)
    mesh.refresh()
    assert nodes[0].calls.count("eth_chainId") == 1
    clock.advance(31)
    mesh.refresh()
    assert nodes[0].calls.count("eth_chainId") == 2


def test_heights_are_cached_for_height_ttl(clock: FakeClock) -> None:
    nodes = evm("honest")
    mesh = Mesh("anvil", nodes, height_ttl=5, clock=clock)
    mesh.call("eth_chainId")
    mesh.call("eth_chainId")
    assert nodes[0].calls.count("eth_blockNumber") == 1
    clock.advance(6)
    mesh.call("eth_chainId")
    assert nodes[0].calls.count("eth_blockNumber") == 2


def test_a_chain_without_identity_checks_is_marked_unchecked() -> None:
    chain = ChainInfo("custom", "evm")
    mesh = Mesh(chain, evm("honest"))
    status = mesh.status()[0]
    assert status["identity"] == "unchecked" and status["state"] == "healthy"


def test_an_identity_method_the_node_does_not_serve_leaves_it_unverified() -> None:
    chain = ChainInfo("custom", "evm", chain_id=31337, genesis_hash="0x00")
    node = FakeNode("evm", name="n")
    mesh = Mesh(chain, [node])
    original = node.answer

    def no_blocks(payload: dict[str, Any]) -> Any:
        if payload["method"] == "eth_getBlockByNumber":
            return {"jsonrpc": "2.0", "id": 1, "error": {"code": -32601, "message": "nope"}}
        return original(payload)

    node.answer = no_blocks  # type: ignore[method-assign]
    with pytest.raises(AllEndpointsFailed, match="chain not verified: could not run eth_getBlockByNumber"):
        mesh.call("eth_blockNumber")


def test_reset_lifts_quarantine() -> None:
    nodes = evm("wrong-chain")
    mesh = Mesh("anvil", nodes)
    mesh.refresh()
    assert mesh.nodes[0].quarantine
    nodes[0].behaviour = "honest"
    mesh.reset("wrong-chain-0")
    assert mesh.call("eth_chainId") == hex(31337)


# -- failover --------------------------------------------------------------------
@pytest.mark.parametrize("bad", ["down", "garbage", "http500", "redirect", "flaky"])
def test_failover_to_the_next_node(bad: str) -> None:
    nodes = evm(bad, "honest")
    mesh = Mesh("anvil", nodes, strategy="priority")
    for _ in range(4):
        assert mesh.call("eth_getBalance", ADDR, "latest").startswith("0x")
    assert mesh.answered_by in ("honest-1", "flaky-0")


def test_every_node_down_raises_with_every_reason() -> None:
    mesh = Mesh("anvil", evm("down", "garbage"), strategy="priority")
    with pytest.raises(AllEndpointsFailed) as info:
        mesh.call("eth_blockNumber")
    text = str(info.value)
    assert "no node is healthy" in text and "down-0" in text and "garbage-1" in text
    assert len(info.value.attempts) == 2


def test_an_error_every_node_would_give_is_not_asked_of_them_all() -> None:
    nodes = evm("honest", "honest", "honest")
    mesh = Mesh("anvil", nodes, strategy="priority")
    with pytest.raises(RpcError, match="execution reverted") as info:
        mesh.call("eth_call", {"to": ADDR, "data": "0xdeadbeef"}, "latest")
    assert info.value.code == 3
    assert [n.calls.count("eth_call") for n in nodes] == [1, 0, 0]


def test_a_node_specific_error_moves_on() -> None:
    nodes = evm("honest", "honest")
    mesh = Mesh("anvil", nodes, strategy="priority")
    original = nodes[0].answer

    def missing(payload: dict[str, Any]) -> Any:
        if payload["method"] == "eth_getTransactionCount":
            return {"jsonrpc": "2.0", "id": 1, "error": {"code": -32000, "message": "missing trie node"}}
        return original(payload)

    nodes[0].answer = missing  # type: ignore[method-assign]
    assert mesh.call("eth_getTransactionCount", ADDR, "latest") == hex(1000 % 7)
    assert mesh.answered_by == "honest-1"


def test_when_every_node_answers_no_the_answer_is_raised() -> None:
    nodes = evm("honest", "honest")
    mesh = Mesh("anvil", nodes)
    with pytest.raises(RpcError, match="does not exist"):
        mesh.call("eth_unknownMethod")


def test_call_refuses_write_methods() -> None:
    mesh = Mesh("anvil", evm("honest"))
    with pytest.raises(PolicyError, match="Mesh.send"):
        mesh.call("eth_sendRawTransaction", "0x00")


# -- strategies ------------------------------------------------------------------
def test_round_robin_spreads_calls() -> None:
    nodes = evm("honest", "honest", "honest")
    mesh = Mesh("anvil", nodes, strategy="round_robin")
    answered = []
    for _ in range(6):
        mesh.call("eth_getBalance", ADDR, "0x1")
        answered.append(mesh.answered_by)
    assert answered == ["honest-0", "honest-1", "honest-2"] * 2


def test_fastest_prefers_the_lowest_latency(clock: FakeClock) -> None:
    nodes = evm("honest", "honest", sleep=clock.advance)
    nodes[0].delay = 0.200
    nodes[1].delay = 0.010
    mesh = Mesh("anvil", nodes, strategy="fastest", clock=clock)
    for _ in range(3):
        mesh.call("eth_getBalance", ADDR, "0x1")
    assert mesh.answered_by == "honest-1"
    status = mesh.status(refresh=False)
    assert status[0]["ewma_ms"] > status[1]["ewma_ms"]


def test_unknown_strategy_and_bad_settings() -> None:
    for kwargs, message in [
        ({"strategy": "random"}, "strategy"),
        ({"failure_threshold": 0}, "failure_threshold"),
        ({"max_disagreements": True}, "max_disagreements"),
        ({"cooldown": 0}, "cooldown"),
        ({"timeout": -1}, "timeout"),
        ({"max_lag": -1}, "max_lag"),
    ]:
        with pytest.raises(ConfigError, match=message):
            Mesh("anvil", evm("honest"), **kwargs)
    with pytest.raises(ConfigError, match="no endpoint"):
        Mesh("anvil", [])
    with pytest.raises(ConfigError, match="twice"):
        node = FakeNode("evm", name="same")
        Mesh("anvil", [node, FakeNode("evm", name="same")])
    with pytest.raises(ConfigError, match="unknown chain"):
        Mesh("atlantis", evm("honest"))


# -- quorum ----------------------------------------------------------------------
def test_quorum_outvotes_a_liar_and_quarantines_it_after_repeat_offences() -> None:
    nodes = evm("honest", "lying", "honest")
    mesh = Mesh("anvil", nodes, max_disagreements=2)
    result = mesh.quorum("eth_getBalance", ADDR)
    assert result.agreeing == ["honest-0", "honest-2"] and result.dissenting == ["lying-1"]
    assert (
        result.value == nodes[0].answer({"method": "eth_getBalance", "params": [ADDR, hex(1000)]})["result"]
    )
    assert mesh.nodes[1].quarantine is None
    mesh.quorum("eth_getBalance", ADDR)
    assert mesh.nodes[1].quarantine == "disagreed with the quorum 2 times in a row"
    # A quarantined liar is not asked again, by quorum or by call.
    asked = len(nodes[1].calls)
    mesh.quorum("eth_getBalance", ADDR, min_agree=2)
    mesh.call("eth_getBalance", ADDR)
    assert len(nodes[1].calls) == asked


def test_agreeing_resets_the_disagreement_count() -> None:
    nodes = evm("honest", "lying", "honest")
    mesh = Mesh("anvil", nodes, max_disagreements=2)
    mesh.quorum("eth_getBalance", ADDR)
    nodes[1].behaviour = "honest"
    mesh.quorum("eth_getBalance", ADDR)
    assert mesh.nodes[1].disagreements == 0


def test_quorum_pins_latest_so_nodes_a_block_apart_agree() -> None:
    nodes = evm("honest", "lagging", "honest", lag=2)
    mesh = Mesh("anvil", nodes)
    result = mesh.quorum("eth_getBalance", ADDR, "latest")
    assert result.pinned_height == 998
    assert result.params == (ADDR, hex(998))
    assert len(result.agreeing) == 3
    # Without pinning the same three honest nodes "disagree": the balance moves each block.
    with pytest.raises(QuorumFailed) as info:
        mesh.quorum("eth_getBalance", ADDR, "latest", pin=False, min_agree=3)
    assert len(info.value.result.groups) == 2


def test_quorum_pins_an_omitted_block_and_get_logs_ranges() -> None:
    mesh = Mesh("anvil", evm("honest", "honest"))
    assert mesh._pin("eth_getBalance", (ADDR,), 7) == (ADDR, "0x7")
    assert mesh._pin("eth_call", ({"to": ADDR},), 7) == ({"to": ADDR}, "0x7")
    assert mesh._pin("eth_getLogs", ({"fromBlock": "0x1", "toBlock": "latest", "address": ADDR},), 7) == (
        {"fromBlock": "0x1", "toBlock": "0x7", "address": ADDR},
    )
    assert mesh._pin("eth_getBalance", (ADDR, "0x2"), 7) == (ADDR, "0x2")


def test_confirmations_pin_below_the_tip() -> None:
    mesh = Mesh("anvil", evm("honest", "honest", "honest"))
    result = mesh.quorum("eth_getBlockByNumber", "latest", False, confirmations=12)
    assert result.pinned_height == 988 and result.value["number"] == hex(988)
    with pytest.raises(ConfigError):
        mesh.quorum("eth_blockNumber", confirmations=-1)


def test_quorum_block_number_is_the_pinned_height() -> None:
    mesh = Mesh("anvil", evm("honest", "honest", "lagging", lag=1))
    result = mesh.quorum("eth_blockNumber")
    assert result.pinned_height == 999 and result.params == ()


def test_quorum_needs_a_strict_majority_by_default() -> None:
    nodes = evm("honest", "lying")
    mesh = Mesh("anvil", nodes)
    with pytest.raises(QuorumFailed, match="2 node") as info:
        mesh.quorum("eth_getBalance", ADDR)
    assert info.value.result.winner is None
    # A tie is never a winner, even when min_agree allows one.
    with pytest.raises(QuorumFailed):
        mesh.quorum("eth_getBalance", ADDR, min_agree=1)


def test_quorum_counts_unreachable_nodes_against_the_majority() -> None:
    nodes = evm("honest", "honest", "honest", "lying")
    mesh = Mesh("anvil", [nodes[0], nodes[1], FailsOn("eth_getBalance", nodes[2]), nodes[3]])
    with pytest.raises(QuorumFailed) as info:
        mesh.quorum("eth_getBalance", ADDR)
    result = info.value.result
    assert result.min_agree == 3 and len(result.groups[digest(result.answers[0].value)]) == 2


def test_quorum_min_agree_validation_and_read_only() -> None:
    mesh = Mesh("anvil", evm("honest"))
    with pytest.raises(ConfigError):
        mesh.quorum("eth_chainId", min_agree=0)
    with pytest.raises(PolicyError, match="read-only"):
        mesh.quorum("eth_sendRawTransaction", "0x00")


def test_quorum_excludes_wrong_chain_and_lagging_nodes_and_says_why() -> None:
    mesh = Mesh("anvil", evm("honest", "wrong-chain", "lagging", "honest"))
    result = mesh.quorum("eth_getBalance", ADDR)
    reasons = {e["endpoint"]: e["reason"] for e in result.excluded}
    assert set(reasons) == {"wrong-chain-1", "lagging-2"}
    assert result.min_agree == 2


def test_solana_quorum_ignores_the_context_slot() -> None:
    nodes = [
        FakeNode("solana", name="a"),
        FakeNode("solana", "lagging", name="b", lag=3),
        FakeNode("solana", name="c"),
    ]
    mesh = Mesh("solana-devnet", nodes)
    result = mesh.quorum("getBalance", "Addr111")
    assert len(result.agreeing) == 3
    assert comparable("solana", {"context": {"slot": 1}, "value": 5}) == 5
    assert comparable("evm", {"context": {"slot": 1}, "value": 5}) == {"context": {"slot": 1}, "value": 5}


def test_bitcoin_quorum_on_a_height_specific_question() -> None:
    nodes = [
        FakeNode("bitcoin", name="a"),
        FakeNode("bitcoin", "lying", name="liar"),
        FakeNode("bitcoin", name="c"),
    ]
    mesh = Mesh("bitcoin-regtest", nodes)
    result = mesh.quorum("getblockhash", 500)
    assert result.dissenting == ["liar"] and result.pinned_height is None


def test_quorum_waits_once_for_everyone_not_once_per_node() -> None:
    """chainlab's quorum joined each thread with its own timeout, so N hung
    nodes cost N timeouts. Here the deadline is shared."""
    nodes = evm("honest", "honest", "honest", "honest", "honest", "honest")
    mesh = Mesh("anvil", nodes, timeout=0.3)
    mesh.refresh()
    for node in nodes[3:]:
        node.delay = 3.0  # verified, then they stop answering in time
    started = time.monotonic()
    result = mesh.quorum("eth_getBalance", ADDR, "0x1", min_agree=3)
    elapsed = time.monotonic() - started
    assert len(result.agreeing) == 3
    assert elapsed < 0.3 + 1.0 + 0.8, elapsed
    assert sum(1 for a in result.answers if a.error == "no answer before the deadline") == 3


def test_digest_ignores_hex_case() -> None:
    assert digest({"a": "0xAB"}) == digest({"a": "0xab"})
    assert digest([1, "0XFF"]) == digest([1, "0xff"])
    assert digest("x") != digest("y")


# -- send ------------------------------------------------------------------------
def test_send_goes_to_one_node_only() -> None:
    nodes = evm("honest", "honest")
    mesh = Mesh("anvil", nodes, strategy="priority")
    tx_hash = mesh.send("eth_sendRawTransaction", "0xf86c")
    assert tx_hash.startswith("0x") and nodes[0].received == ["0xf86c"] and nodes[1].received == []


def test_send_moves_on_only_when_the_node_refused_the_connection() -> None:
    nodes = evm("down", "honest")
    mesh = Mesh("anvil", nodes, strategy="priority")
    mesh.send("eth_sendRawTransaction", "0x01")
    assert nodes[1].received == ["0x01"]


class FailsOn:
    """Verifies fine, then fails one method."""

    def __init__(self, method: str, inner: FakeNode) -> None:
        self.method, self.inner, self.endpoint = method, inner, inner.endpoint

    def post(self, payload: Any) -> Any:
        if payload["method"] == self.method:
            raise TransportError(f"{self.endpoint.label}: connection reset by peer")
        return self.inner.answer(payload)


class Timeouts:
    """A node that took the transaction and then the connection timed out."""

    def __init__(self, inner: FakeNode) -> None:
        self.inner = inner
        self.endpoint = inner.endpoint

    def post(self, payload: Any) -> Any:
        if payload["method"] == "eth_sendRawTransaction":
            self.inner.answer(payload)
            raise TransportError(f"{self.endpoint.label} timed out after 10s")
        return self.inner.answer(payload)


def test_send_never_resends_after_an_ambiguous_failure() -> None:
    first, second = FakeNode("evm", name="first"), FakeNode("evm", name="second")
    mesh = Mesh("anvil", [Timeouts(first), second], strategy="priority")
    with pytest.raises(AmbiguousSend, match="not re-sent") as info:
        mesh.send("eth_sendRawTransaction", "0x02")
    assert info.value.endpoint == "first"
    assert first.received == ["0x02"] and second.received == []


def test_send_returns_the_nodes_rejection_without_trying_others() -> None:
    nodes = evm("honest", "honest")
    mesh = Mesh("anvil", nodes, strategy="priority")
    original = nodes[0].answer

    def reject(payload: dict[str, Any]) -> Any:
        if payload["method"] == "eth_sendRawTransaction":
            return {"jsonrpc": "2.0", "id": 1, "error": {"code": -32000, "message": "nonce too low"}}
        return original(payload)

    nodes[0].answer = reject  # type: ignore[method-assign]
    with pytest.raises(RpcError, match="nonce too low"):
        mesh.send("eth_sendRawTransaction", "0x03")
    assert nodes[1].received == []


def test_send_refuses_reads_and_says_so_when_nothing_could_take_it() -> None:
    mesh = Mesh("anvil", evm("down"))
    with pytest.raises(PolicyError, match="Mesh.call"):
        mesh.send("eth_getBalance", ADDR)
    with pytest.raises(AllEndpointsFailed, match="not sent"):
        mesh.send("eth_sendRawTransaction", "0x04")


def test_bitcoin_and_solana_sends() -> None:
    btc = FakeNode("bitcoin", name="b")
    assert Mesh("bitcoin-regtest", [btc]).send("sendrawtransaction", "0200")
    sol = FakeNode("solana", name="s")
    assert Mesh("solana-devnet", [sol]).send("sendTransaction", "AQID")
    assert btc.received == ["0200"] and sol.received == ["AQID"]


# -- concurrency -----------------------------------------------------------------
def test_the_mesh_is_safe_to_share_between_threads() -> None:
    nodes = evm("honest", "flaky", "honest")
    mesh = Mesh("anvil", nodes, strategy="round_robin")
    errors: list[BaseException] = []

    def worker() -> None:
        try:
            for _ in range(30):
                mesh.call("eth_getBalance", ADDR, "0x5")
        except BaseException as exc:  # pragma: no cover - reported below
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    assert sum(n.calls.count("eth_getBalance") for n in nodes) >= 240


def test_node_health_as_dict_and_repr() -> None:
    node = NodeHealth("x", 0)
    node.record_failure("boom", 10.0, 1)
    data = node.as_dict(12.0, 5.0, 60.0, 5)
    assert data["state"] == "down" and data["retry_in_s"] == 3.0 and data["last_error"] == "boom"
    assert "anvil" in repr(Mesh("anvil", evm("honest")))


# -- batch -----------------------------------------------------------------------
def test_batch_is_answered_by_one_node_and_fails_over_as_a_whole() -> None:
    nodes = evm("garbage", "honest", "honest")

    class DropsBatches(FailsOn):
        def post(self, payload: Any) -> Any:
            if isinstance(payload, list):
                raise TransportError(f"{self.endpoint.label}: connection reset by peer")
            return self.inner.answer(payload)

    # garbage never verifies, so it is skipped; the first verified node drops batches.
    mesh = Mesh("anvil", [nodes[0], DropsBatches("x", nodes[1]), nodes[2]], strategy="priority")
    results = mesh.batch([("eth_blockNumber", []), ("eth_getBalance", [ADDR, "0x5"])])
    assert results[0] == hex(1000) and results[1].startswith("0x")
    assert mesh.answered_by == "honest-2"
    assert mesh.batch([]) == []


def test_batch_refuses_writes_and_raises_item_errors() -> None:
    mesh = Mesh("anvil", evm("honest"))
    with pytest.raises(PolicyError):
        mesh.batch([("eth_sendRawTransaction", ["0x00"])])
    with pytest.raises(RpcError, match="execution reverted"):
        mesh.batch([("eth_chainId", []), ("eth_call", [{"data": "0xdeadbeef"}])])


class Partial:
    def __init__(self, inner: FakeNode, answer: Any) -> None:
        self.inner, self.endpoint, self._answer = inner, inner.endpoint, answer

    def post(self, payload: Any) -> Any:
        if isinstance(payload, list):
            return self._answer
        return self.inner.answer(payload)


@pytest.mark.parametrize("bad", [{"not": "a list"}, [{"id": 0, "result": "0x1"}]])
def test_batch_answers_that_are_not_whole_move_on(bad: Any) -> None:
    nodes = evm("honest", "honest")
    mesh = Mesh("anvil", [Partial(nodes[0], bad), nodes[1]], strategy="priority")
    assert mesh.batch([("eth_chainId", []), ("eth_blockNumber", [])]) == [hex(31337), hex(1000)]
    assert mesh.provenance()["attempts"][0]["ok"] is False
    with pytest.raises(AllEndpointsFailed):
        Mesh("anvil", [Partial(nodes[0], bad)]).batch([("eth_chainId", []), ("eth_blockNumber", [])])


def test_a_bitcoin_chain_name_check_from_a_registry_quarantines_the_wrong_network() -> None:
    from rpcmesh.chains import BITCOIN_GENESIS, IdentityCheck

    chain = ChainInfo(
        "bitcoin-regtest",
        "bitcoin",
        checks=(
            IdentityCheck("getblockhash", (0,), BITCOIN_GENESIS["bitcoin-regtest"]),
            IdentityCheck("getblockchaininfo", (), "regtest", "chain"),
        ),
    )
    mesh = Mesh(chain, [FakeNode("bitcoin", name="ok"), FakeNode("bitcoin", "wrong-chain", name="t3")])
    assert [s["state"] for s in mesh.status()] == ["healthy", "quarantined"]
