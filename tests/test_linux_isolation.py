"""The Linux bundle's isolation file stays pinned, documented and out of the Windows path."""

import ast
import hashlib
import re
import shutil
from types import SimpleNamespace

import pytest

from balatro_horizons.config import ROOT
from balatro_horizons.evidence.collect import connection

LINUX_ISOLATION = ROOT / "native/linux/isolation.lua"
# This is the certified Linux bundle's HorizonsIsolation/isolation.lua. Changing it
# changes that bundle's mod tree, so a change needs a recertify plan first.
LINUX_ISOLATION_SHA256 = "2dad2e35ee5b18709fffea49e780ef716f0f2beea39e0cbd1901086f785384ff"


def bootstrap_constants():
    """The bootstrap's pinned upstream commits, read without running the script."""
    tree = ast.parse((ROOT / "scripts/bootstrap_native.py").read_text())
    return {target.id: node.value.value for node in tree.body if isinstance(node, ast.Assign)
            for target in node.targets if isinstance(target, ast.Name)
            and isinstance(node.value, ast.Constant)}


def recipe_pins():
    """The shell variables the staging recipe in docs/cloud-runner.md pins."""
    text = (ROOT / "docs/cloud-runner.md").read_text()
    section = text.split("### The bundle's mod tree\n", 1)[1].split("\n### ", 1)[0]
    return dict(re.findall(r"^(BOT|SMODS|OVERLAY)=([0-9a-f]+)$", section, re.MULTILINE))


def test_the_linux_isolation_file_is_pinned():
    assert hashlib.sha256(LINUX_ISOLATION.read_bytes()).hexdigest() == LINUX_ISOLATION_SHA256


def test_the_staging_recipe_pins_the_bootstrap_s_commits_and_the_file_s_hash():
    constants = bootstrap_constants()
    assert recipe_pins() == {
        "BOT": constants["BOT"], "SMODS": constants["SMODS"],
        "OVERLAY": hashlib.sha256(LINUX_ISOLATION.read_bytes()).hexdigest()}


def test_no_code_reads_the_linux_isolation_file():
    # The Windows bootstrap and its instrumentation check stage native/isolation only.
    readers = [path for folder in ("src", "scripts") for path in (ROOT / folder).rglob("*.py")
               if "native/linux" in path.read_text()]
    assert readers == []
    assert 'ROOT / "native/isolation"' in (ROOT / "scripts/bootstrap_native.py").read_text()


def windows_runtime(root):
    """Lay out a Windows runtime's instrumentation as the bootstrap installs it."""
    shutil.copy2(ROOT / "native/bridge.ps1", root / "bridge.ps1")
    (root / "Mods/balatrobot").mkdir(parents=True)
    for patch in (ROOT / "native/patches").glob("*.lua"):
        shutil.copy2(patch, root / "Mods/balatrobot" / patch.name)
    shutil.copytree(ROOT / "native/isolation", root / "Mods/HorizonsIsolation")
    return SimpleNamespace(root=root)


def test_the_instrumentation_check_compares_against_native_isolation(tmp_path):
    bridge = windows_runtime(tmp_path)
    connection.require_source_instrumentation(bridge)
    shutil.copy2(LINUX_ISOLATION, tmp_path / "Mods/HorizonsIsolation/isolation.lua")
    with pytest.raises(ValueError, match="^CONNECTION_INSTRUMENTATION_SOURCE_MISMATCH$"):
        connection.require_source_instrumentation(bridge)
