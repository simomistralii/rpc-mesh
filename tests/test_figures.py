"""The figures and numbers on the front page come from the code, and stay that way."""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
README = (ROOT / "README.md").read_text(encoding="utf-8")


def _run(*argv: str, cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, *argv], cwd=cwd, capture_output=True, text=True, check=False, timeout=600
    )


def test_committed_figures_and_readme_blocks_match_the_code(tmp_path: Path) -> None:
    result = _run(str(ROOT / "tools" / "figures.py"), "--check", cwd=tmp_path)
    assert result.returncode == 0, result.stderr


def test_readme_images_exist() -> None:
    names = set(re.findall(r"docs/assets/([\w-]+\.svg)", README))
    assert names == {"banner.svg", "failover.svg", "quorum.svg", "breaker.svg", "policy.svg"}
    for name in names:
        svg = (ROOT / "docs" / "assets" / name).read_text(encoding="utf-8")
        assert svg.startswith("<svg") and "prefers-reduced-motion" in svg, name


def test_the_test_count_in_the_readme_is_the_real_one() -> None:
    claimed = {int(n.replace(",", "")) for n in re.findall(r"\b([\d,]+) tests\b", README)}
    assert claimed, "the README should say how many tests there are"
    result = _run("-m", "pytest", "--collect-only", "-q", "-o", "addopts=", str(ROOT / "tests"), cwd=ROOT)
    match = re.search(r"(\d+) tests? collected", result.stdout)
    assert match, result.stdout[-500:]
    assert claimed == {int(match.group(1))}, f"README says {claimed}, pytest collects {match.group(1)}"


def test_the_builtin_chain_count_in_the_readme_is_the_real_one() -> None:
    sys.path.insert(0, str(ROOT / "src"))
    from rpcmesh.chains import builtin_registry

    count = len(builtin_registry().keys())
    assert f"{count} built in" in README


def test_the_readme_python_example_names_only_real_methods() -> None:
    sys.path.insert(0, str(ROOT / "src"))
    from rpcmesh import Mesh

    for name in re.findall(r"mesh\.(\w+)\(", README):
        assert hasattr(Mesh, name), name
