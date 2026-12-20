from __future__ import annotations

import pytest

from rpcmesh.errors import PolicyError
from rpcmesh.policy import (
    BLOCKED_HOST_PATTERNS,
    READ_ONLY_METHODS,
    WRITE_METHODS,
    check_endpoint,
    check_quorum_method,
    check_read_method,
    parse_endpoint,
)


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:8545",
        "http://localhost:8332",
        "https://[::1]:8899/",
        "http://127.0.0.2:1",
        "http://0.0.0.0:9",
    ],
)
def test_local_endpoints_pass(url: str) -> None:
    assert check_endpoint(url).scheme in ("http", "https")


@pytest.mark.parametrize("pattern", BLOCKED_HOST_PATTERNS)
def test_every_hosted_provider_and_explorer_is_refused_even_when_nonlocal_is_allowed(pattern: str) -> None:
    for url in (f"https://{pattern}/v3/key", f"https://mainnet.{pattern}", f"https://{pattern.upper()}./"):
        with pytest.raises(PolicyError, match="hosted blockchain API or explorer"):
            check_endpoint(url, allow_nonlocal=True)


def test_lookalike_hosts_are_not_caught_by_suffix_matching() -> None:
    # "notinfura.io" is not infura.io; it is only refused because it is not local.
    assert check_endpoint("https://notinfura.io", allow_nonlocal=True).host == "notinfura.io"
    with pytest.raises(PolicyError, match="not on this machine"):
        check_endpoint("https://notinfura.io")


def test_lan_node_needs_allow_nonlocal() -> None:
    with pytest.raises(PolicyError, match="allow_nonlocal"):
        check_endpoint("http://192.168.1.20:8545")
    assert check_endpoint("http://192.168.1.20:8545", allow_nonlocal=True).port == 8545


@pytest.mark.parametrize(
    ("url", "reason"),
    [
        ("ws://127.0.0.1:8546", "only http and https"),
        ("file:///etc/passwd", "only http and https"),
        ("127.0.0.1:8545", "no scheme|only http and https"),
        ("//127.0.0.1:8545", "no scheme"),
        ("http://", "no host"),
        ("http://127.0.0.1:99999", "invalid port"),
        ("http://127.0.0.1:8545 ", "whitespace"),
        ("http://127.0.0.1\n:8545", "whitespace"),
        ("", "empty"),
    ],
)
def test_malformed_endpoints_are_refused(url: str, reason: str) -> None:
    with pytest.raises(PolicyError, match=reason):
        check_endpoint(url)


def test_label_hides_credentials_and_query() -> None:
    endpoint = parse_endpoint("http://user:secret@127.0.0.1:8332/wallet/x?token=abc")
    assert endpoint.label == "127.0.0.1:8332/wallet/x"
    assert "secret" not in endpoint.label and "token" not in endpoint.label
    assert parse_endpoint("http://[::1]:8899").label == "[::1]:8899"


def test_write_methods_never_go_through_reads_or_quorum() -> None:
    assert not WRITE_METHODS & READ_ONLY_METHODS
    for method in WRITE_METHODS:
        with pytest.raises(PolicyError, match="Mesh.send"):
            check_read_method(method)
        with pytest.raises(PolicyError, match="read-only"):
            check_quorum_method(method)
    check_read_method("eth_getBalance")
    with pytest.raises(PolicyError):
        check_quorum_method("debug_traceTransaction")
