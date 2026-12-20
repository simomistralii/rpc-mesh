"""``rpc-mesh``: check, call, compare and serve your nodes from the shell.

Exit codes: 0 ok; 1 a chain has no healthy node or every node failed;
2 bad usage or config; 3 the nodes did not agree (quorum).
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from typing import Any

from rpcmesh import __version__
from rpcmesh.chains import StaticRegistry, builtin_registry, load_bundle
from rpcmesh.config import MeshConfig, load_config
from rpcmesh.errors import AllEndpointsFailed, ConfigError, MeshError, PolicyError, QuorumFailed, RpcError

EXIT_OK, EXIT_FAIL, EXIT_USAGE, EXIT_DISAGREE = 0, 1, 2, 3


def _param(text: str) -> Any:
    """A CLI parameter: JSON when it parses (numbers, true, objects), else a string."""
    try:
        return json.loads(text)
    except ValueError:
        return text


def _print(payload: Any) -> None:
    print(json.dumps(payload, indent=2, default=str))


def _registry(path: str | None) -> StaticRegistry:
    registry = builtin_registry()
    if path:
        registry = registry.overlay(load_bundle(path).chains())
    return registry


def cmd_chains(args: argparse.Namespace) -> int:
    registry = _registry(args.registry)
    rows: list[dict[str, Any]] = []
    for chain in registry.chains():
        checks = [c.describe() for c in chain.identity_checks()]
        rows.append(
            {
                "key": chain.key,
                "family": chain.family,
                "network": chain.network,
                "name": chain.name,
                "chain_id": chain.chain_id,
                "genesis_hash": chain.genesis_hash,
                "aliases": list(chain.aliases),
                "identity_checks": checks,
            }
        )
    if args.json:
        _print(rows)
        return EXIT_OK
    print(f"{'chain':<18} {'family':<8} {'network':<8} identity check")
    for row in rows:
        check = row["identity_checks"][0] if row["identity_checks"] else "(none)"
        print(f"{row['key']:<18} {row['family']:<8} {row['network']:<8} {check[:60]}")
    return EXIT_OK


def _selected(config: MeshConfig, chain: str | None) -> list[str]:
    if chain is None:
        return list(config.chains)
    if chain not in config.chains:
        raise ConfigError(f"chain {chain!r} is not in the config; configured: {', '.join(config.chains)}")
    return [chain]


def cmd_status(args: argparse.Namespace) -> int:
    config = load_config(args.config)
    report: dict[str, list[dict[str, Any]]] = {}
    for name in _selected(config, args.chain):
        report[name] = config.mesh(name).status()
    healthy = all(any(n["state"] == "healthy" for n in nodes) for nodes in report.values())
    if args.json:
        _print({"healthy": healthy, "chains": report})
        return EXIT_OK if healthy else EXIT_FAIL
    print(f"{'chain':<12} {'endpoint':<26} {'state':<12} {'height':>10} {'lag':>5} {'ms':>7}  detail")
    for name, nodes in report.items():
        for node in nodes:
            detail = node["quarantine"] or node["last_error"] or node["identity_detail"] or ""
            height = "" if node["height"] is None else str(node["height"])
            lag = "" if node["lag"] is None else str(node["lag"])
            ms = "" if node["ewma_ms"] is None else f"{node['ewma_ms']:.0f}"
            print(
                f"{name:<12} {node['endpoint'][:26]:<26} {node['state']:<12} {height:>10} {lag:>5} {ms:>7}  "
                f"{detail[:70]}"
            )
    return EXIT_OK if healthy else EXIT_FAIL


def cmd_call(args: argparse.Namespace) -> int:
    config = load_config(args.config)
    mesh = config.mesh(args.chain)
    params = [_param(p) for p in args.params]
    try:
        result = mesh.call(args.method, *params)
    except RpcError as exc:
        if args.json:
            _print({"error": {"code": exc.code, "message": exc.message}, "provenance": mesh.provenance()})
        else:
            print(f"rpc-mesh: the node answered with an error: {exc}", file=sys.stderr)
        return EXIT_FAIL
    if args.json:
        _print({"result": result, "provenance": mesh.provenance()})
    else:
        print(json.dumps(result, indent=2) if isinstance(result, (dict, list)) else result)
        print(f"answered by {mesh.answered_by}", file=sys.stderr)
    return EXIT_OK


def cmd_quorum(args: argparse.Namespace) -> int:
    config = load_config(args.config)
    mesh = config.mesh(args.chain)
    params = [_param(p) for p in args.params]
    try:
        result = mesh.quorum(
            args.method,
            *params,
            min_agree=args.min_agree,
            pin=not args.no_pin,
            confirmations=args.confirmations,
        )
    except QuorumFailed as exc:
        if args.json:
            _print(exc.result.as_dict(include_values=True))
        else:
            print(f"rpc-mesh: {exc}", file=sys.stderr)
            for digest_, endpoints in exc.result.groups.items():
                print(f"  answer {digest_}: {', '.join(endpoints)}", file=sys.stderr)
            for answer in exc.result.answers:
                if not answer.ok:
                    print(f"  {answer.endpoint}: {answer.error}", file=sys.stderr)
        return EXIT_DISAGREE
    if args.json:
        _print(result.as_dict())
    else:
        value = result.value
        print(json.dumps(value, indent=2) if isinstance(value, (dict, list)) else value)
        pinned = f" at block {result.pinned_height}" if result.pinned_height is not None else ""
        print(
            f"{len(result.agreeing)}/{len(result.answers)} nodes agree{pinned}"
            + (f"; disagreeing: {', '.join(result.dissenting)}" if result.dissenting else ""),
            file=sys.stderr,
        )
    return EXIT_OK


def cmd_serve(args: argparse.Namespace) -> int:
    from rpcmesh.server import MeshServer

    config = load_config(args.config)
    meshes = {name: config.mesh(name) for name in config.chains}
    try:
        server = MeshServer(
            (args.host, args.port),
            meshes,
            allow_send=args.allow_send,
            allowed_hosts=args.allow_host,
            allowed_origins=args.allow_origin,
        )
    except OSError as exc:
        raise ConfigError(f"cannot listen on {args.host}:{args.port}: {exc}") from None
    print(f"rpc-mesh {__version__} serving {', '.join(sorted(meshes))} on {server.url}", flush=True)
    if args.allow_send:
        print("broadcasting is ON: sendRawTransaction and friends go to one node, never re-sent", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return EXIT_OK


def _port(text: str) -> int:
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{text!r} is not a port number") from None
    if not 0 <= value <= 65535:
        raise argparse.ArgumentTypeError("port must be between 0 and 65535")
    return value


def _positive_int(text: str) -> int:
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{text!r} is not a whole number") from None
    if value < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return value


def _count(text: str) -> int:
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{text!r} is not a whole number") from None
    if value < 0:
        raise argparse.ArgumentTypeError("must be 0 or more")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="rpc-mesh",
        description="Fallback, quorum, health checks and rotation over nodes you run yourself.",
    )
    parser.add_argument("--version", action="version", version=f"rpc-mesh {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    chains = sub.add_parser("chains", help="list the chains rpc-mesh can verify")
    chains.add_argument("--registry", help="a chain bundle JSON to overlay on the built-in chains")
    chains.add_argument("--json", action="store_true")
    chains.set_defaults(func=cmd_chains)

    def with_config(p: argparse.ArgumentParser) -> None:
        p.add_argument("--config", "-c", required=True, help="the rpc-mesh JSON config")
        p.add_argument("--json", action="store_true", help="machine-readable output")

    status = sub.add_parser("status", help="probe every node: chain, height, lag, breaker")
    with_config(status)
    status.add_argument("--chain", help="only this chain")
    status.set_defaults(func=cmd_status)

    call = sub.add_parser("call", help="one read, through fallback and rotation")
    with_config(call)
    call.add_argument("chain")
    call.add_argument("method")
    call.add_argument("params", nargs="*", help="each parsed as JSON when it can be")
    call.set_defaults(func=cmd_call)

    quorum = sub.add_parser("quorum", help="ask every in-sync node; print what a majority agrees on")
    with_config(quorum)
    quorum.add_argument("chain")
    quorum.add_argument("method")
    quorum.add_argument("params", nargs="*")
    quorum.add_argument(
        "--min-agree", type=_positive_int, help="default: a strict majority of the nodes asked"
    )
    quorum.add_argument("--no-pin", action="store_true", help="do not pin 'latest' to one block (EVM)")
    quorum.add_argument("--confirmations", type=_count, default=0, help="pin this many blocks below the tip")
    quorum.set_defaults(func=cmd_quorum)

    serve = sub.add_parser("serve", help="a local JSON-RPC endpoint per chain, in front of the mesh")
    serve.add_argument("--config", "-c", required=True)
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=_port, default=8645)
    serve.add_argument(
        "--allow-send", action="store_true", help="forward signed transactions (off by default)"
    )
    serve.add_argument("--allow-host", action="append", default=[], help="another Host name to answer to")
    serve.add_argument("--allow-origin", action="append", default=[], help="a web Origin allowed to call it")
    serve.set_defaults(func=cmd_serve)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except (ConfigError, PolicyError) as exc:
        print(f"rpc-mesh: {exc}", file=sys.stderr)
        return EXIT_USAGE
    except AllEndpointsFailed as exc:
        print(f"rpc-mesh: {exc}", file=sys.stderr)
        return EXIT_FAIL
    except MeshError as exc:
        print(f"rpc-mesh: {exc}", file=sys.stderr)
        return EXIT_FAIL
    except BrokenPipeError:  # pragma: no cover - `rpc-mesh ... | head`
        return EXIT_OK


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
