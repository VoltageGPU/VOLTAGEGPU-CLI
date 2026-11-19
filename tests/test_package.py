"""Package-level guards: branding, Python support, version consistency, archive content."""

import ast
import re
import sys
from pathlib import Path

import pytest

import volt

from .conftest import ADJECTIVE_STEM, SUPPLIER_NAMES, plain

ROOT = Path(__file__).resolve().parent.parent
# Everything public, on PyPI or on GitHub: the package and its scripts, README, changelog, example and tests.
PUBLIC_FILES = sorted(
    [*(p for p in ROOT.joinpath("volt").rglob("*") if p.is_file() and "__pycache__" not in p.parts),
     *ROOT.joinpath("tests").rglob("*.py"), ROOT / "README.md", ROOT / "CHANGELOG.md", ROOT / "pyproject.toml",
     *ROOT.joinpath("examples").rglob("*.py")]
)
# No exception, not even the scrubber (it keeps the names base64-encoded). Any case, even inside a word:
# the supplier names, their adjective and two more terms that are never published.
FORBIDDEN = re.compile(
    "|".join(re.escape(w) for w in (*SUPPLIER_NAMES, ADJECTIVE_STEM, plain("Y2h1dGVz"), plain("Z3B1IGNsb3Vk"))), re.IGNORECASE)


@pytest.mark.parametrize("path", PUBLIC_FILES, ids=lambda p: str(p.relative_to(ROOT)))
def test_no_internal_supplier_name_in_public_files(path):
    match = FORBIDDEN.search(path.read_text(encoding="utf-8"))
    offset = match.start() if match else None
    # The offset, not the match object (pytest would print the word): CI logs are public too.
    assert offset is None, f"{path.name} spells a forbidden word at offset {offset}"


def test_no_package_named_after_a_supplier():
    names = {p.name.lower() for p in ROOT.joinpath("volt").rglob("*")}
    assert not any(word in n for n in names for word in SUPPLIER_NAMES)


def test_archives_ship_only_the_package():
    """The sdist holds what builds the wheel (hatchling adds PKG-INFO and .gitignore), the wheel holds volt/."""
    tomllib = pytest.importorskip("tomllib")  # Python 3.11 or newer
    targets = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["tool"]["hatch"]["build"]["targets"]
    assert sorted(targets["sdist"]["include"]) == ["/LICENSE", "/README.md", "/pyproject.toml", "/volt"]
    assert targets["wheel"]["packages"] == ["volt"]


def test_verify_extra_installs_the_verifier_that_names_offline_limits():
    """2.0.3 reads Report.limits and passes accept_offline_tcb, both from voltage-verify 0.3.0."""
    tomllib = pytest.importorskip("tomllib")  # Python 3.11 or newer
    extras = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["optional-dependencies"]
    assert extras["verify"] == ["voltage-verify>=0.3.0"]


@pytest.mark.parametrize("path", sorted(ROOT.joinpath("volt").rglob("*.py")), ids=lambda p: p.name)
def test_sources_parse_as_python_3_10(path):
    ast.parse(path.read_text(encoding="utf-8"), feature_version=(3, 10))


def test_version_is_consistent():
    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert f'version = "{volt.__version__}"' in pyproject
    assert f"## [{volt.__version__}]" in (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")


def test_cli_strings_are_ascii():
    """Legacy Windows consoles print anything else as replacement characters."""
    for path in ROOT.joinpath("volt", "cli").rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        assert text.isascii(), f"non-ASCII character in {path.name}"


def test_python_version_supported():
    assert sys.version_info >= (3, 10)


MCP_SERVER_NAME = "io.github.VoltageGPU/voltagegpu-cli"


def test_package_named_script_starts_the_same_program_as_vgpu():
    """MCP clients run `uvx voltagegpu-cli mcp`: uvx needs an executable named after the package."""
    tomllib = pytest.importorskip("tomllib")  # Python 3.11 or newer
    scripts = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["scripts"]
    assert scripts["voltagegpu-cli"] == scripts["vgpu"] == "volt.cli.vgpu:main"


def test_readme_carries_the_mcp_registry_ownership_mark():
    """The MCP registry reads the PyPI description for this exact line before it accepts the package."""
    lines = [line.strip() for line in (ROOT / "README.md").read_text(encoding="utf-8").splitlines()]
    assert f"<!-- mcp-name: {MCP_SERVER_NAME} -->" in lines
