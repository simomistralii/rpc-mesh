"""A local JSON-RPC endpoint in front of the mesh.

Point a wallet, an explorer or a script at ``http://127.0.0.1:8645/ethereum``
and every call it makes goes through fallback, health checks and rotation.

* ``POST /<chain>``  a JSON-RPC request or batch. Reads go through
  :meth:`Mesh.call`. Writes are refused unless the server was started with
  ``allow_send``, and then go through :meth:`Mesh.send`, which never
  re-sends after an ambiguous failure.
* ``GET /health``  every chain's node table; HTTP 503 if a chain has no
  healthy node.
* ``GET /<chain>/health``  one chain's table.

It binds to 127.0.0.1 by default. Requests whose ``Host`` is not a name this
server answers to are refused (a DNS-rebinding page cannot reach it), a
browser ``Origin`` is refused unless allowed, POST bodies must be
``application/json`` (so a page cannot send a no-preflight ``text/plain``
request) and are capped at 1 MiB.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Iterable, Mapping
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from rpcmesh import __version__
from rpcmesh.errors import AllEndpointsFailed, AmbiguousSend, MeshError, PolicyError, RpcError, TransportError
from rpcmesh.mesh import Mesh
from rpcmesh.policy import WRITE_METHODS

MAX_BODY = 1024 * 1024
MAX_BATCH = 100


def _rpc_error(request_id: Any, code: int, message: str, data: Any = None) -> dict[str, Any]:
    error: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        error["data"] = data
    return {"jsonrpc": "2.0", "id": request_id, "error": error}


class MeshServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(
        self,
        address: tuple[str, int],
        meshes: Mapping[str, Mesh],
        *,
        allow_send: bool = False,
        allowed_hosts: Iterable[str] = (),
        allowed_origins: Iterable[str] = (),
    ) -> None:
        self.meshes = dict(meshes)
        self.allow_send = allow_send
        self.allowed_origins = {o.rstrip("/").lower() for o in allowed_origins}
        super().__init__(address, MeshHandler)
        host = address[0].lower()
        self.allowed_hosts = {"localhost", "127.0.0.1", "[::1]", host, *(h.lower() for h in allowed_hosts)}
        self.lock = threading.Lock()

    @property
    def url(self) -> str:
        host, port = self.server_address[:2]
        name = host.decode() if isinstance(host, bytes) else str(host)
        return f"http://{name}:{port}"

    def handle_one(self, mesh: Mesh, request: Any) -> dict[str, Any] | None:
        if not isinstance(request, dict) or request.get("jsonrpc") != "2.0":
            return _rpc_error(None, -32600, "invalid request: expected a JSON-RPC 2.0 object")
        request_id = request.get("id")
        method = request.get("method")
        params = request.get("params", [])
        if not isinstance(method, str):
            return _rpc_error(request_id, -32600, "invalid request: method must be a string")
        if not isinstance(params, list):
            return _rpc_error(request_id, -32602, "rpc-mesh forwards positional params only")
        try:
            if method in WRITE_METHODS:
                if not self.allow_send:
                    raise PolicyError(f"{method} is off: start rpc-mesh serve with --allow-send to broadcast")
                result = mesh.send(method, *params)
            else:
                result = mesh.call(method, *params)
        except RpcError as exc:
            response = _rpc_error(
                request_id, exc.code if exc.code is not None else -32000, exc.message, exc.data
            )
        except PolicyError as exc:
            response = _rpc_error(request_id, -32601, str(exc))
        except AmbiguousSend as exc:
            response = _rpc_error(request_id, -32000, str(exc), {"endpoint": exc.endpoint, "resent": False})
        except AllEndpointsFailed as exc:
            response = _rpc_error(request_id, -32000, str(exc), {"attempts": list(exc.attempts)})
        except (TransportError, MeshError) as exc:
            response = _rpc_error(request_id, -32000, str(exc))
        else:
            response = {"jsonrpc": "2.0", "id": request_id, "result": result}
        if "id" not in request:
            return None  # a notification gets no answer
        return response


class MeshHandler(BaseHTTPRequestHandler):
    server: MeshServer
    server_version = f"rpc-mesh/{__version__}"
    sys_version = ""

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - stdlib signature
        return None

    def _send(self, status: int, payload: Any) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def _guard(self) -> bool:
        host = (self.headers.get("Host") or "").strip().lower()
        if host.startswith("["):
            name = host.split("]")[0] + "]"
        else:
            name = host.rsplit(":", 1)[0] if host.count(":") == 1 else host
        if name not in self.server.allowed_hosts:
            self._send(403, {"error": f"Host {host!r} is not one this server answers to"})
            return False
        origin = self.headers.get("Origin")
        if origin is not None and origin.rstrip("/").lower() not in self.server.allowed_origins:
            self._send(403, {"error": "requests from web pages are refused (Origin not allowed)"})
            return False
        return True

    def _chain(self) -> tuple[str, str]:
        path = self.path.split("?", 1)[0].strip("/")
        head, _, rest = path.partition("/")
        return head, rest

    def do_GET(self) -> None:  # noqa: N802 - stdlib name
        if not self._guard():
            return
        name, rest = self._chain()
        if name == "health" and not rest:
            chains = {key: mesh.status() for key, mesh in self.server.meshes.items()}
            healthy = all(any(n["state"] == "healthy" for n in nodes) for nodes in chains.values())
            self._send(200 if healthy else 503, {"healthy": healthy, "chains": chains})
            return
        if name in self.server.meshes and rest == "health":
            nodes = self.server.meshes[name].status()
            healthy = any(n["state"] == "healthy" for n in nodes)
            self._send(200 if healthy else 503, {"healthy": healthy, "chain": name, "nodes": nodes})
            return
        if not name:
            self._send(200, {"rpc-mesh": __version__, "chains": sorted(self.server.meshes)})
            return
        self._send(404, {"error": f"no such path; chains: {', '.join(sorted(self.server.meshes))}"})

    def do_POST(self) -> None:  # noqa: N802 - stdlib name
        if not self._guard():
            return
        name, rest = self._chain()
        mesh = self.server.meshes.get(name)
        if mesh is None or rest:
            self._send(
                404, {"error": f"unknown chain {name!r}; chains: {', '.join(sorted(self.server.meshes))}"}
            )
            return
        content_type = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if content_type != "application/json":
            self._send(415, {"error": "POST bodies must be application/json"})
            return
        try:
            length = int(self.headers.get("Content-Length") or "-1")
        except ValueError:
            length = -1
        if length < 0:
            self._send(411, {"error": "Content-Length is required"})
            return
        if length > MAX_BODY:
            self._send(413, {"error": f"request body over {MAX_BODY} bytes"})
            return
        raw = self.rfile.read(length)
        try:
            request = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            self._send(200, _rpc_error(None, -32700, "parse error"))
            return
        if isinstance(request, list):
            if not request or len(request) > MAX_BATCH:
                self._send(200, _rpc_error(None, -32600, f"a batch holds 1 to {MAX_BATCH} requests"))
                return
            answers = [a for a in (self.server.handle_one(mesh, item) for item in request) if a is not None]
            if answers:
                self._send(200, answers)
            else:
                self.send_response(204)
                self.end_headers()
            return
        answer = self.server.handle_one(mesh, request)
        if answer is None:
            self.send_response(204)
            self.end_headers()
            return
        self._send(200, answer)
