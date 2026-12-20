"""The config file: which nodes serve which chain, and how strictly.

.. code-block:: json

    {
      "registry": "chains.json",
      "chains": {
        "ethereum": {
          "endpoints": ["http://127.0.0.1:8545", "http://127.0.0.1:8546"],
          "strategy": "fastest",
          "max_lag": 5
        },
        "bitcoin": {
          "endpoints": ["http://127.0.0.1:8332"],
          "cookie_file": "~/.bitcoin/.cookie"
        },
        "mydevnet": {
          "chain": {"family": "evm", "chain_id": 1337},
          "endpoints": ["http://127.0.0.1:9545"]
        }
      }
    }

``registry`` (optional) is a chain bundle overlaid on the built-in chains,
relative to the config file. ``chain`` declares or overrides one chain inline.
``RPCMESH_<CHAIN>_ENDPOINTS`` (comma separated) replaces a chain's endpoint
list. Unknown keys are refused, so a typo cannot silently drop a setting.
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from rpcmesh.chains import ChainInfo, StaticRegistry, builtin_registry, chain_from, load_bundle
from rpcmesh.errors import ConfigError
from rpcmesh.mesh import STRATEGIES, Mesh

_CHAIN_KEYS = {
    "endpoints",
    "allow_nonlocal",
    "strategy",
    "max_lag",
    "timeout",
    "failure_threshold",
    "cooldown",
    "max_cooldown",
    "reverify_after",
    "height_ttl",
    "max_disagreements",
    "username",
    "password_env",
    "cookie_file",
    "chain",
}
_TOP_KEYS = {"registry", "chains"}


@dataclass
class ChainSettings:
    name: str
    info: ChainInfo
    endpoints: list[str]
    allow_nonlocal: bool = False
    options: dict[str, Any] = field(default_factory=dict)
    timeout: float = 10.0
    username: str | None = None
    password_env: str | None = None
    cookie_file: str | None = None

    def build(self) -> Mesh:
        password = None
        if self.password_env:
            password = os.environ.get(self.password_env)
            if password is None:
                raise ConfigError(f"{self.name}: environment variable {self.password_env} is not set")
        cookie = None
        if self.cookie_file:
            cookie = str(Path(self.cookie_file).expanduser())
        return Mesh.from_urls(
            self.info,
            self.endpoints,
            allow_nonlocal=self.allow_nonlocal,
            timeout=self.timeout,
            username=self.username,
            password=password,
            cookie_file=cookie,
            **self.options,
        )


@dataclass
class MeshConfig:
    registry: StaticRegistry
    chains: dict[str, ChainSettings]

    def mesh(self, name: str) -> Mesh:
        try:
            return self.chains[name].build()
        except KeyError:
            raise ConfigError(
                f"chain {name!r} is not in the config; configured: {', '.join(sorted(self.chains)) or 'none'}"
            ) from None


def _env_name(chain: str) -> str:
    return "RPCMESH_" + "".join(c if c.isalnum() else "_" for c in chain.upper()) + "_ENDPOINTS"


def _whole(name: str, key: str, value: Any, minimum: int) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < minimum:
        raise ConfigError(f"{name}.{key} must be a whole number of at least {minimum}")
    return value


def _seconds(name: str, key: str, value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not value > 0:
        raise ConfigError(f"{name}.{key} must be a positive number of seconds")
    return float(value)


def _chain_settings(
    name: str, raw: Any, registry: StaticRegistry, environ: Mapping[str, str]
) -> ChainSettings:
    if not isinstance(raw, Mapping):
        raise ConfigError(f"chains.{name} must be an object")
    unknown = set(raw) - _CHAIN_KEYS
    if unknown:
        raise ConfigError(f"chains.{name}: unknown setting(s) {', '.join(sorted(unknown))}")
    inline = raw.get("chain")
    if inline is not None:
        if not isinstance(inline, Mapping):
            raise ConfigError(f"chains.{name}.chain must be an object")
        info = chain_from({"key": name, **inline})
    else:
        info = registry.get(name)
    endpoints: Any = raw.get("endpoints")
    env = environ.get(_env_name(name))
    if env is not None:
        endpoints = [part.strip() for part in env.split(",") if part.strip()]
    if not isinstance(endpoints, list) or not endpoints or not all(isinstance(e, str) for e in endpoints):
        raise ConfigError(f"chains.{name}.endpoints must be a non-empty list of URLs")
    allow = raw.get("allow_nonlocal", False)
    if not isinstance(allow, bool):
        raise ConfigError(f"chains.{name}.allow_nonlocal must be true or false")
    options: dict[str, Any] = {}
    if "strategy" in raw:
        if raw["strategy"] not in STRATEGIES:
            raise ConfigError(f"chains.{name}.strategy must be one of {', '.join(STRATEGIES)}")
        options["strategy"] = raw["strategy"]
    if "max_lag" in raw:
        options["max_lag"] = _whole(name, "max_lag", raw["max_lag"], 0)
    for key in ("failure_threshold", "max_disagreements"):
        if key in raw:
            options[key] = _whole(name, key, raw[key], 1)
    for key in ("cooldown", "max_cooldown", "reverify_after", "height_ttl"):
        if key in raw:
            options[key] = _seconds(name, key, raw[key])
    timeout = _seconds(name, "timeout", raw["timeout"]) if "timeout" in raw else 10.0
    strings: dict[str, str | None] = {}
    for key in ("username", "password_env", "cookie_file"):
        value = raw.get(key)
        if value is not None and not isinstance(value, str):
            raise ConfigError(f"chains.{name}.{key} must be a string")
        strings[key] = value
    return ChainSettings(
        name=name,
        info=info,
        endpoints=list(endpoints),
        allow_nonlocal=allow,
        options=options,
        timeout=timeout,
        username=strings["username"],
        password_env=strings["password_env"],
        cookie_file=strings["cookie_file"],
    )


def parse_config(
    data: Any, *, base_dir: Path | None = None, environ: Mapping[str, str] | None = None
) -> MeshConfig:
    if not isinstance(data, Mapping):
        raise ConfigError("the config must be a JSON object")
    unknown = set(data) - _TOP_KEYS
    if unknown:
        raise ConfigError(f"unknown top-level setting(s) {', '.join(sorted(unknown))}")
    registry = builtin_registry()
    if data.get("registry") is not None:
        if not isinstance(data["registry"], str):
            raise ConfigError("registry must be a path to a chain bundle")
        path = Path(data["registry"]).expanduser()
        if not path.is_absolute() and base_dir is not None:
            path = base_dir / path
        registry = registry.overlay(load_bundle(path).chains())
    chains = data.get("chains")
    if not isinstance(chains, Mapping) or not chains:
        raise ConfigError("the config needs a non-empty chains object")
    env = os.environ if environ is None else environ
    return MeshConfig(
        registry=registry,
        chains={str(name): _chain_settings(str(name), raw, registry, env) for name, raw in chains.items()},
    )


def load_config(path: str | Path, *, environ: Mapping[str, str] | None = None) -> MeshConfig:
    file = Path(path).expanduser()
    if not file.is_file():
        raise ConfigError(f"config file {file} does not exist")
    try:
        data = json.loads(file.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError) as exc:
        raise ConfigError(f"cannot read config file {file}: {exc}") from None
    except ValueError as exc:
        raise ConfigError(f"config file {file} is not valid JSON: {exc}") from None
    return parse_config(data, base_dir=file.parent, environ=environ)
