"""rpc-mesh: fallback, quorum, health checks and rotation for nodes you run yourself.

The public surface is small:

* :class:`~rpcmesh.mesh.Mesh` routes calls for one chain across several
  endpoints, checks each node is on the right chain and not far behind, and
  rotates between the healthy ones;
* :meth:`Mesh.quorum <rpcmesh.mesh.Mesh.quorum>` asks several nodes the same
  read-only question, pinned to one block, and returns the answer a majority
  agrees on;
* :meth:`Mesh.send <rpcmesh.mesh.Mesh.send>` broadcasts a signed transaction
  to one node and never re-sends it after an ambiguous failure.

Everything goes through :func:`~rpcmesh.policy.check_endpoint`: hosted RPC
providers and explorers are refused, and anything off this machine needs
``allow_nonlocal``.
"""

from __future__ import annotations

__version__ = "0.1.0"

from rpcmesh.chains import ChainInfo, IdentityCheck, StaticRegistry, builtin_registry
from rpcmesh.errors import (
    AllEndpointsFailed,
    AmbiguousSend,
    ConfigError,
    MeshError,
    PolicyError,
    QuorumFailed,
    RpcError,
    TransportError,
)
from rpcmesh.mesh import Mesh, QuorumResult

__all__ = [
    "AllEndpointsFailed",
    "AmbiguousSend",
    "ChainInfo",
    "ConfigError",
    "IdentityCheck",
    "Mesh",
    "MeshError",
    "PolicyError",
    "QuorumFailed",
    "QuorumResult",
    "RpcError",
    "StaticRegistry",
    "TransportError",
    "__version__",
    "builtin_registry",
]
