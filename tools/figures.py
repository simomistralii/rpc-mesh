"""Draw the README's figures, and its demo block, by running the mesh.

Nothing in these pictures is typed by hand. Each one runs rpc-mesh against
the deterministic fake nodes in ``tools/fakenode.py`` (in process, with a fake
clock, so no timing leaks in) and draws what the mesh decided:

* ``banner.svg``   eight nodes, each coloured by the verdict ``Mesh.status``
                   gave it, and the quorum answer the honest ones agreed on;
* ``failover.svg`` one ``Mesh.call``: every node it skipped or tried, and why,
                   from ``Mesh.provenance()``;
* ``quorum.svg``   the same question with and without block pinning, and a
                   liar being outvoted, then quarantined;
* ``breaker.svg``  a node going down and coming back, its cooldowns doubling,
                   stepped through on the fake clock;
* ``policy.svg``   ``check_endpoint`` run on each URL shown.

The README's demo block (between the ``demo`` markers) is the text output of
the same banner scenario.

    python tools/figures.py           # rewrite docs/assets/*.svg and the README block
    python tools/figures.py --check   # exit 1 if anything committed is stale

``tests/test_figures.py`` runs the check, so a change to the code that would
change a picture fails CI until the picture is regenerated.
"""

from __future__ import annotations

import argparse
import re
import sys
from html import escape
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tools"))

from fakenode import FakeNode  # noqa: E402

from rpcmesh import Mesh, QuorumFailed, __version__  # noqa: E402
from rpcmesh.chains import builtin_registry  # noqa: E402
from rpcmesh.errors import PolicyError  # noqa: E402
from rpcmesh.policy import BLOCKED_HOST_PATTERNS, check_endpoint  # noqa: E402

ASSETS = ROOT / "docs" / "assets"
README = ROOT / "README.md"
ADDR = "0x00000000000000000000000000000000000000aa"

BG_0, BG_1 = "#060a14", "#0e1730"
GRID = "#15213b"
INK = "#eef2ff"
INK_2 = "#97a3c2"
INK_3 = "#5d6a8c"
CYAN = "#22d3ee"
VIOLET = "#a78bfa"
GREEN = "#34d399"
RED = "#fb7185"
AMBER = "#fbbf24"
GREY = "#64748b"
MONO = "ui-monospace, SFMono-Regular, Menlo, Consolas, 'Liberation Mono', monospace"
SANS = "-apple-system, 'Segoe UI', Inter, Helvetica, Arial, sans-serif"

STATE_COLOR = {
    "healthy": GREEN,
    "quarantined": RED,
    "lagging": AMBER,
    "unreachable": GREY,
    "down": GREY,
    "retrying": AMBER,
    "unverified": INK_3,
}


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


# ------------------------------------------------------------------- scenarios
BANNER_NODES = [
    ("node-a", "honest"),
    ("node-b", "slow"),
    ("node-c", "lying"),
    ("node-d", "wrong-chain"),
    ("node-e", "lagging"),
    ("node-f", "down"),
    ("node-g", "garbage"),
    ("node-h", "honest"),
]


def banner_scenario() -> dict[str, Any]:
    clock = Clock()
    nodes = [FakeNode("evm", b, name=n, sleep=clock.sleep) for n, b in BANNER_NODES]
    mesh = Mesh("anvil", nodes, strategy="priority", clock=clock, max_disagreements=2)
    status = mesh.status()
    first = mesh.quorum("eth_getBalance", ADDR)
    second = mesh.quorum("eth_getBalance", ADDR)
    after = mesh.status(refresh=False)
    return {"mesh": mesh, "status": status, "quorum": first, "second": second, "after": after}


def demo_text() -> str:
    """The README's demo block: what the banner scenario prints."""
    data = banner_scenario()
    lines = [
        '>>> mesh = Mesh("anvil", fleet, max_disagreements=2)   # 8 fake nodes, 5 of them bad',
        ">>> mesh.status()",
        f"{'endpoint':<9} {'behaves':<12} {'state':<12} {'height':>6} {'lag':>4}  detail",
    ]
    for (name, behaviour), node in zip(BANNER_NODES, data["status"], strict=True):
        detail = node["quarantine"] or node["last_error"] or ""
        detail = detail.replace("fake://", "")
        height = "" if node["height"] is None else str(node["height"])
        lag = "" if node["lag"] is None else str(node["lag"])
        lines.append(
            f"{name:<9} {behaviour:<12} {node['state']:<12} {height:>6} {lag:>4}  {detail[:58]}".rstrip()
        )
    q = data["quorum"]
    lines += [
        "",
        '>>> result = mesh.quorum("eth_getBalance", addr)   # "latest" is pinned to one block',
        f"value {q.value}: {len(q.agreeing)}/{len(q.answers)} nodes agree at block {q.pinned_height}, "
        f"outvoted: {', '.join(q.dissenting)}",
        '>>> mesh.quorum("eth_getBalance", addr)            # the liar disagrees again',
        f"{len(data['second'].agreeing)}/{len(data['second'].answers)} agree; "
        + next(
            n["endpoint"] + " " + str(n["quarantine"]) for n in data["after"] if n["endpoint"] == "node-c"
        ),
    ]
    return "\n".join(lines)


def failover_scenario() -> tuple[list[dict[str, Any]], Any]:
    clock = Clock()
    behaviours = [
        ("node-1", "down"),
        ("node-2", "wrong-chain"),
        ("node-3", "lagging"),
        ("node-4", "garbage"),
        ("node-5", "honest"),
    ]
    nodes = [FakeNode("evm", b, name=n, sleep=clock.sleep) for n, b in behaviours]
    mesh = Mesh("anvil", nodes, strategy="priority", clock=clock)
    # The garbage node only fails when asked; keep it in the line-up for this call.
    value = mesh.call("eth_getBlockByNumber", "latest", False)
    return mesh.provenance()["attempts"], value


def pinning_scenario() -> tuple[Any, Any]:
    clock = Clock()
    nodes = [
        FakeNode("evm", "honest", name="node-a", sleep=clock.sleep),
        FakeNode("evm", "lagging", name="node-b", lag=1, sleep=clock.sleep),
        FakeNode("evm", "lagging", name="node-c", lag=2, sleep=clock.sleep),
    ]
    mesh = Mesh("anvil", nodes, clock=clock)
    try:
        mesh.quorum("eth_getBalance", ADDR, "latest", pin=False)
        raise AssertionError("unpinned quorum was expected to split")  # pragma: no cover
    except QuorumFailed as exc:
        unpinned = exc.result
    pinned = mesh.quorum("eth_getBalance", ADDR, "latest")
    return unpinned, pinned


def breaker_scenario() -> list[dict[str, Any]]:
    """A node down for 60 s, probed every 2 s, then back up."""
    clock = Clock()
    flaky = FakeNode("evm", "down", name="node-x", sleep=clock.sleep)
    mesh = Mesh(
        "anvil",
        [flaky, FakeNode("evm", name="node-y", sleep=clock.sleep)],
        clock=clock,
        failure_threshold=3,
        cooldown=4,
        max_cooldown=30,
        height_ttl=1,
    )
    timeline = []
    for step in range(0, 81, 2):
        clock.now = float(step)
        if step == 60:
            flaky.behaviour = "honest"
        before = len(flaky.calls), mesh.nodes[0].failures
        mesh.call("eth_chainId")
        node = mesh.nodes[0]
        state = node.state(clock.now, mesh.cooldown, mesh.max_cooldown, mesh.max_lag)
        tried = (len(flaky.calls), node.failures) != before
        timeline.append({"t": step, "state": state, "tried": tried, "trips": node.trips})
    return timeline


POLICY_URLS = [
    ("http://127.0.0.1:8545", False),
    ("http://localhost:8332", False),
    ("https://[::1]:8899", False),
    ("http://192.168.1.20:8545", False),
    ("http://192.168.1.20:8545", True),
    ("https://mainnet.infura.io/v3/KEY", True),
    ("https://eth-mainnet.g.alchemy.com/v2/KEY", True),
    ("https://api.mainnet-beta.solana.com", True),
    ("https://rpc.ankr.com/eth", True),
    ("ws://127.0.0.1:8546", False),
]


def policy_rows() -> list[tuple[str, bool, bool, str]]:
    rows = []
    for url, allow in POLICY_URLS:
        try:
            check_endpoint(url, allow_nonlocal=allow)
            rows.append((url, allow, True, "allowed"))
        except PolicyError as exc:
            text = str(exc)
            if "hosted" in text:
                reason = "hosted API, refused by name"
            elif "allow_nonlocal" in text:
                reason = "not this machine"
            else:
                reason = "only http and https"
            rows.append((url, allow, False, reason))
    return rows


# ------------------------------------------------------------------- drawing
def _text(x: float, y: float, body: str, *, size: float = 14, fill: str = INK, **attrs: str) -> str:
    extra = "".join(f' {key.replace("_", "-")}="{value}"' for key, value in attrs.items())
    return f'<text x="{x:g}" y="{y:g}" font-size="{size:g}" fill="{fill}"{extra}>{escape(body)}</text>'


def _open(width: int, height: int, label: str, styles: list[str]) -> list[str]:
    return [
        (
            f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
            f'viewBox="0 0 {width} {height}" role="img" aria-label="{escape(label)}">'
        ),
        f"<title>{escape(label)}</title>",
        "<defs>",
        (
            '<linearGradient id="bg" x1="0" y1="0" x2="1" y2="1">'
            f'<stop offset="0" stop-color="{BG_0}"/><stop offset="1" stop-color="{BG_1}"/></linearGradient>'
        ),
        (
            '<pattern id="grid" width="26" height="26" patternUnits="userSpaceOnUse">'
            f'<path d="M26 0H0V26" fill="none" stroke="{GRID}" stroke-width="1"/></pattern>'
        ),
        (
            '<linearGradient id="beam" x1="0" x2="1">'
            f'<stop offset="0" stop-color="{CYAN}"/><stop offset="1" stop-color="{VIOLET}"/></linearGradient>'
        ),
        (
            '<filter id="glow" x="-50%" y="-50%" width="200%" height="200%">'
            '<feGaussianBlur stdDeviation="4" result="b"/><feMerge><feMergeNode in="b"/>'
            '<feMergeNode in="SourceGraphic"/></feMerge></filter>'
        ),
        "</defs>",
        "<style>",
        "@keyframes dash{to{stroke-dashoffset:-56}}",
        "@keyframes pulse{0%,100%{opacity:.35}50%{opacity:1}}",
        "@keyframes ring{0%{r:6;opacity:.9}100%{r:17;opacity:0}}",
        "@keyframes rise{from{opacity:0;transform:translateY(6px)}to{opacity:1;transform:none}}",
        "@keyframes blink{0%,100%{opacity:1}50%{opacity:.25}}",
        ".wire{stroke-dasharray:8 20;animation:dash 1.8s linear infinite}",
        ".pulse{animation:pulse 2.6s ease-in-out infinite}",
        ".ring{animation:ring 2.2s ease-out infinite}",
        ".rise{opacity:0;animation:rise .6s ease-out forwards}",
        ".blink{animation:blink 1.4s steps(2) infinite}",
        *styles,
        "@media (prefers-reduced-motion: reduce){.wire,.pulse,.ring,.blink{animation:none}"
        ".rise{animation:none;opacity:1}}",
        "</style>",
        f'<rect width="{width}" height="{height}" rx="18" fill="url(#bg)"/>',
        f'<rect width="{width}" height="{height}" rx="18" fill="url(#grid)" opacity=".55"/>',
    ]


def _short(value: str, size: int = 18) -> str:
    return value if len(value) <= size else value[: size - 6] + "…" + value[-5:]


def banner() -> str:
    data = banner_scenario()
    width, height = 1200, 380
    label = "rpc-mesh: many nodes in, health-checked, verified and outvoted, one answer out"
    out = _open(width, height, label, [])
    q = data["quorum"]
    out += [
        f'<g font-family="{SANS}">',
        _text(48, 76, "rpc-mesh", size=52, font_weight="800", letter_spacing="-1"),
        _text(
            50,
            106,
            "Many nodes you run, used as one: fallback · quorum · health checks · rotation.",
            size=17,
            fill=INK_2,
        ),
        _text(width - 48, 76, f"v{__version__}", size=15, fill=INK_3, text_anchor="end", font_family=MONO),
        "</g>",
        _text(
            48,
            140,
            "YOUR NODES · VERDICT FROM Mesh.status()",
            size=10.5,
            fill=INK_3,
            font_family=MONO,
            letter_spacing="2",
        ),
    ]
    top, row = 152, 27
    for index, ((name, behaviour), node) in enumerate(zip(BANNER_NODES, data["after"], strict=True)):
        y = top + index * row
        state = node["state"]
        color = STATE_COLOR.get(state, INK_2)
        delay = f"{index * 0.25:.2f}s"
        verdict = state
        if node["endpoint"] in q.dissenting:
            verdict = "outvoted"
        out += [
            f'<g class="rise" style="animation-delay:{delay}">',
            f'<rect x="48" y="{y}" width="300" height="22" rx="11" fill="#0b1328" stroke="{color}" stroke-opacity=".6"/>',
            f'<circle cx="62" cy="{y + 11}" r="4" fill="{color}" class="pulse" style="animation-delay:{delay}"/>',
            _text(74, y + 15.5, name, size=12.5, font_family=MONO),
            _text(150, y + 15.5, behaviour, size=11.5, fill=INK_2, font_family=MONO),
            _text(
                340,
                y + 15.5,
                verdict,
                size=11.5,
                fill=color,
                text_anchor="end",
                font_family=MONO,
                font_weight="600",
            ),
            "</g>",
        ]
        if state == "healthy":
            out.append(
                f'<path d="M348 {y + 11} C 410 {y + 11}, 420 250, 470 250" fill="none" stroke="{color}" '
                f'stroke-opacity=".75" stroke-width="1.5" class="wire" style="animation-delay:{delay}"/>'
            )
        else:
            out.append(
                f'<path d="M348 {y + 11} L 372 {y + 11}" fill="none" stroke="{color}" stroke-opacity=".5" '
                'stroke-width="1.5" stroke-dasharray="2 4"/>'
            )
            out.append(_text(380, y + 15.5, "×", size=13, fill=color, font_family=MONO, **{"class": "blink"}))
    gx, gy, gw, gh = 470, 156, 330, 190
    checks = [
        ("identity", "chain ID or genesis hash, per node"),
        ("breaker", f"{data['mesh'].failure_threshold} failures → cooldown, doubling"),
        ("lag", f"> {data['mesh'].max_lag} blocks behind → skipped"),
        ("quorum", "majority, pinned to one block"),
        ("send", "one node, no ambiguous re-send"),
    ]
    out += [
        f'<rect x="{gx}" y="{gy}" width="{gw}" height="{gh}" rx="16" fill="#0a1124" stroke="url(#beam)" '
        'stroke-width="1.6" filter="url(#glow)"/>',
        _text(gx + 20, gy + 30, "THE MESH", size=10.5, fill=CYAN, font_family=MONO, letter_spacing="2"),
    ]
    for index, (name, detail) in enumerate(checks):
        y = gy + 58 + index * 26
        out += [
            _text(gx + 20, y, name, size=13, fill=VIOLET, font_family=MONO, font_weight="600"),
            _text(gx + 100, y, detail, size=12, fill=INK_2, font_family=SANS),
        ]
    ox = 880
    out += [
        f'<path d="M{gx + gw} 250 C {gx + gw + 40} 250, 840 250, {ox} 250" fill="none" stroke="url(#beam)" '
        'stroke-width="2" class="wire"/>',
        _text(ox, 140, "ONE ANSWER", size=10.5, fill=INK_3, font_family=MONO, letter_spacing="2"),
        f'<rect x="{ox}" y="200" width="272" height="100" rx="12" fill="#0b1328" stroke="{GREEN}" stroke-opacity=".6"/>',
        f'<circle cx="{ox + 20}" cy="222" r="6" fill="none" stroke="{GREEN}" class="ring"/>',
        f'<circle cx="{ox + 20}" cy="222" r="3.5" fill="{GREEN}"/>',
        _text(
            ox + 34,
            227,
            f"{len(q.agreeing)} of {len(q.answers)} nodes agree",
            size=14,
            font_weight="600",
            font_family=SANS,
        ),
        _text(
            ox + 20,
            252,
            f"eth_getBalance at block {q.pinned_height}",
            size=11.5,
            fill=INK_2,
            font_family=MONO,
        ),
        _text(ox + 20, 272, _short(str(q.value), 30), size=12.5, fill=GREEN, font_family=MONO),
        _text(ox + 20, 290, f"outvoted: {', '.join(q.dissenting)}", size=11, fill=RED, font_family=MONO),
        _text(ox, 330, "excluded before asking:", size=11, fill=INK_3, font_family=SANS),
        _text(ox, 348, ", ".join(e["endpoint"] for e in q.excluded), size=11, fill=INK_2, font_family=MONO),
        "</svg>",
    ]
    return "\n".join(out) + "\n"


def failover() -> str:
    attempts, value = failover_scenario()
    width = 1200
    height = 120 + len(attempts) * 46 + 40
    out = _open(width, height, "One Mesh.call: the nodes it skipped, tried and the one that answered", [])
    out += [
        _text(
            48, 52, "ONE CALL · Mesh.provenance()", size=11, fill=CYAN, font_family=MONO, letter_spacing="2"
        ),
        _text(48, 82, 'eth_getBlockByNumber("latest") with strategy=priority', size=18, font_family=MONO),
    ]
    for index, attempt in enumerate(attempts):
        y = 110 + index * 46
        delay = f"{index * 0.45:.2f}s"
        if attempt["ok"]:
            color, verb, why = GREEN, "answered", f"block {int(value['number'], 16)}"
        elif "skipped" in attempt:
            color, verb, why = AMBER if "behind" in attempt["skipped"] else RED, "skipped", attempt["skipped"]
        else:
            color, verb, why = GREY, "failed", attempt["error"]
        out += [
            f'<g class="rise" style="animation-delay:{delay}">',
            f'<rect x="48" y="{y}" width="{width - 96}" height="36" rx="10" fill="#0b1328" stroke="{color}" stroke-opacity=".55"/>',
            _text(66, y + 23, f"{index + 1}", size=13, fill=INK_3, font_family=MONO),
            _text(
                92,
                y + 23,
                attempt["endpoint"].replace("fake://", ""),
                size=14,
                font_family=MONO,
                font_weight="600",
            ),
            _text(210, y + 23, verb, size=13, fill=color, font_family=MONO, font_weight="600"),
            _text(310, y + 23, why.replace("fake://", "")[:110], size=12.5, fill=INK_2, font_family=SANS),
            "</g>",
        ]
    out.append(
        _text(
            48,
            height - 24,
            "Skipped nodes cost nothing: the mesh knew before asking. Failed ones are counted toward their breaker.",
            size=12,
            fill=INK_3,
            font_family=SANS,
        )
    )
    out.append("</svg>")
    return "\n".join(out) + "\n"


def quorum_figure() -> str:
    unpinned, pinned = pinning_scenario()
    liar = banner_scenario()
    width, height = 1200, 330
    out = _open(
        width,
        height,
        "Quorum: block pinning turns false disagreement into agreement, and a liar is outvoted",
        [],
    )
    out += [_text(48, 52, "QUORUM · Mesh.quorum()", size=11, fill=CYAN, font_family=MONO, letter_spacing="2")]

    def panel(x: float, title: str, subtitle: str, result: Any, good: bool) -> None:
        nonlocal out
        color = GREEN if good else RED
        out += [
            f'<rect x="{x}" y="72" width="530" height="226" rx="14" fill="#0b1328" stroke="{color}" stroke-opacity=".5"/>',
            _text(x + 20, 102, title, size=16, font_weight="700", font_family=SANS),
            _text(x + 20, 124, subtitle, size=12, fill=INK_2, font_family=MONO),
        ]
        for index, (digest_, endpoints) in enumerate(
            sorted(result.groups.items(), key=lambda kv: -len(kv[1]))
        ):
            y = 148 + index * 34
            bar = 40 * len(endpoints)
            winner = digest_ == result.winner
            fill = GREEN if winner else (RED if result.winner else AMBER)
            out += [
                f'<g class="rise" style="animation-delay:{index * 0.3 + (0 if good else 0.2):.1f}s">',
                f'<rect x="{x + 20}" y="{y}" width="{bar}" height="22" rx="6" fill="{fill}" fill-opacity=".85"/>',
                _text(
                    x + 30 + bar,
                    y + 16,
                    f"answer {digest_[:8]}  ←  {', '.join(e.replace('fake://', '') for e in endpoints)}",
                    size=12,
                    fill=INK,
                    font_family=MONO,
                ),
                "</g>",
            ]
        verdict = (
            f"{len(result.agreeing)}/{len(result.answers)} agree"
            + (f" at block {result.pinned_height}" if result.pinned_height else "")
            if result.winner
            else f"no majority: {len(result.groups)} different answers"
        )
        out.append(_text(x + 20, 284, verdict, size=13, fill=color, font_family=MONO, font_weight="600"))

    panel(
        48,
        "Three honest nodes, 0–2 blocks apart",
        'eth_getBalance(addr, "latest"), pin=False',
        unpinned,
        False,
    )
    panel(
        622,
        "Same nodes, pinned to one block",
        f'"latest" → {hex(pinned.pinned_height or 0)} (lowest tip)',
        pinned,
        True,
    )
    q = liar["quorum"]
    out.append(
        _text(
            48,
            318,
            f"With a liar among 3 honest nodes: {len(q.agreeing)}/{len(q.answers)} agree, "
            f"{', '.join(q.dissenting)} outvoted; quarantined after 2 disagreements in a row.",
            size=12,
            fill=INK_3,
            font_family=SANS,
        )
    )
    out.append("</svg>")
    return "\n".join(out) + "\n"


def breaker() -> str:
    timeline = breaker_scenario()
    width, height = 1200, 260
    out = _open(
        width, height, "Circuit breaker: a node down for 60 seconds, cooldowns doubling, then reverified", []
    )
    out += [
        _text(
            48,
            52,
            "CIRCUIT BREAKER · cooldown 4 s, doubling, cap 30 s",
            size=11,
            fill=CYAN,
            font_family=MONO,
            letter_spacing="2",
        ),
        _text(
            48,
            80,
            "node-x is down from t=0 to t=60 s; the mesh calls every 2 s on the fake clock.",
            size=14,
            fill=INK_2,
            font_family=SANS,
        ),
    ]
    x0, x1 = 80, width - 60
    span = timeline[-1]["t"] or 1

    def xpos(t: float) -> float:
        return x0 + (x1 - x0) * t / span

    out.append(f'<line x1="{x0}" y1="190" x2="{x1}" y2="190" stroke="{INK_3}" stroke-width="1"/>')
    for point in timeline:
        x = xpos(point["t"])
        color = STATE_COLOR.get(point["state"], INK_2)
        if point["state"] == "healthy":
            color = GREEN
        out.append(
            f'<rect x="{x - 9}" y="120" width="18" height="40" rx="4" fill="{color}" fill-opacity=".8"/>'
        )
        if point["tried"]:
            out.append(f'<circle cx="{x}" cy="174" r="3.5" fill="{CYAN}"/>')
        if point["t"] % 10 == 0:
            out.append(
                _text(x, 208, f"{point['t']}s", size=11, fill=INK_3, text_anchor="middle", font_family=MONO)
            )
    trips = max(p["trips"] for p in timeline)
    tried = sum(1 for p in timeline if p["tried"])
    out += [
        _text(
            48,
            236,
            f"{tried} of {len(timeline)} calls touched node-x ",
            size=12,
            fill=INK_2,
            font_family=SANS,
        ),
        _text(
            300,
            236,
            f"· breaker tripped {trips} times · back to healthy after its identity was checked again",
            size=12,
            fill=INK_2,
            font_family=SANS,
        ),
        f'<circle cx="{width - 330}" cy="76" r="3.5" fill="{CYAN}"/>',
        _text(width - 320, 80, "node-x was asked", size=11, fill=INK_3, font_family=SANS),
        f'<rect x="{width - 200}" y="70" width="12" height="12" rx="2" fill="{GREY}"/>',
        _text(width - 182, 80, "down", size=11, fill=INK_3, font_family=SANS),
        f'<rect x="{width - 120}" y="70" width="12" height="12" rx="2" fill="{GREEN}"/>',
        _text(width - 102, 80, "healthy", size=11, fill=INK_3, font_family=SANS),
        "</svg>",
    ]
    return "\n".join(out) + "\n"


def policy() -> str:
    rows = policy_rows()
    width = 1200
    height = 110 + len(rows) * 30 + 30
    out = _open(width, height, "The endpoint policy: each verdict is check_endpoint run on that URL", [])
    out += [
        _text(
            48,
            52,
            "ENDPOINT POLICY · check_endpoint(), before any socket opens",
            size=11,
            fill=CYAN,
            font_family=MONO,
            letter_spacing="2",
        ),
        _text(
            48,
            80,
            f"{len(BLOCKED_HOST_PATTERNS)} hosted RPC providers and explorers refused by name, even with allow_nonlocal.",
            size=14,
            fill=INK_2,
            font_family=SANS,
        ),
    ]
    for index, (url, allow, ok, reason) in enumerate(rows):
        y = 104 + index * 30
        color = GREEN if ok else RED
        out += [
            f'<g class="rise" style="animation-delay:{index * 0.15:.2f}s">',
            _text(48, y + 16, "✓" if ok else "×", size=16, fill=color, font_family=MONO, font_weight="700"),
            _text(72, y + 16, url, size=13, font_family=MONO),
            _text(560, y + 16, "allow_nonlocal" if allow else "", size=11.5, fill=INK_3, font_family=MONO),
            _text(720, y + 16, reason, size=12.5, fill=color, font_family=SANS),
            "</g>",
        ]
    out.append("</svg>")
    return "\n".join(out) + "\n"


FIGURES = {
    "banner.svg": banner,
    "failover.svg": failover,
    "quorum.svg": quorum_figure,
    "breaker.svg": breaker,
    "policy.svg": policy,
}

DEMO_BLOCK = re.compile(r"(<!-- demo:start -->\n```console\n)(.*?)(\n```\n<!-- demo:end -->)", re.S)
CHAINS_BLOCK = re.compile(r"(<!-- chains:start -->\n)(.*?)(\n?<!-- chains:end -->)", re.S)


def chains_table() -> str:
    rows = ["| chain | family | checked with |", "| --- | --- | --- |"]
    for chain in builtin_registry().chains():
        check = chain.identity_checks()[0]
        expect = check.expect if isinstance(check.expect, int) else _short(str(check.expect), 22)
        rows.append(f"| `{chain.key}` | {chain.family} | `{check.method}` = `{expect}` |")
    return "\n".join(rows)


def render_readme(text: str) -> str:
    if not DEMO_BLOCK.search(text) or not CHAINS_BLOCK.search(text):
        raise SystemExit("README.md is missing the demo or chains markers")
    text = DEMO_BLOCK.sub(lambda m: m.group(1) + demo_text() + m.group(3), text)
    return CHAINS_BLOCK.sub(lambda m: m.group(1) + chains_table() + "\n<!-- chains:end -->", text)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Draw the README figures from the code.")
    parser.add_argument("--check", action="store_true", help="exit 1 if a committed figure is stale")
    args = parser.parse_args(argv)
    ASSETS.mkdir(parents=True, exist_ok=True)
    stale = []
    for name, draw in FIGURES.items():
        svg = draw()
        path = ASSETS / name
        if args.check:
            if not path.is_file() or path.read_text(encoding="utf-8") != svg:
                stale.append(name)
        else:
            path.write_text(svg, encoding="utf-8")
    readme = README.read_text(encoding="utf-8")
    rendered = render_readme(readme)
    if args.check:
        if rendered != readme:
            stale.append("README.md (demo or chains block)")
    else:
        README.write_text(rendered, encoding="utf-8")
    if stale:
        print("stale: " + ", ".join(stale) + "; run python tools/figures.py", file=sys.stderr)
        return 1
    print(
        "figures and README blocks match the code"
        if args.check
        else f"wrote {len(FIGURES)} figures and the README blocks"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
