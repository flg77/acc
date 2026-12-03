"""Unit tests: the web GUI image installs what the web GUI imports.

No container runtime required.

``Containerfile.webgui`` installs its own short dependency list instead of the
package's (the image carries no torch and no LanceDB). An import that list does
not cover builds without complaint and then crash-loops at startup. 0.31.0
shipped that way: ``acc/webgui/mobile_auth.py`` imports ``jwt`` and PyJWT was
not on the list.

Rules enforced:
  WEBGUI-DEPS-001  Every third-party module that ``acc/webgui`` imports at module
                   level is installed by ``Containerfile.webgui``
  WEBGUI-DEPS-002  The image build imports every ``acc.webgui`` module as the
                   runtime user, so a missed dependency fails the build
"""

from __future__ import annotations

import ast
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).parent.parent.parent.parent
CONTAINERFILE = REPO_ROOT / "container" / "production" / "Containerfile.webgui"
WEBGUI_PACKAGE = REPO_ROOT / "acc" / "webgui"

# Import name -> distribution name, where the two differ.
DISTRIBUTION = {
    "jwt": "pyjwt",
    "multipart": "python-multipart",
    "nats": "nats-py",
    "starlette": "fastapi",  # installed with fastapi
    "yaml": "pyyaml",
}


def _installed_distributions() -> set[str]:
    """Distributions named in the Containerfile's ``pip install`` requirement strings."""
    text = CONTAINERFILE.read_text(encoding="utf-8")
    requirement = re.compile(r'"([A-Za-z0-9._-]+)(?:\[[^\]]*\])?\s*[<>=!~]=?[^"]*"')
    return {m.group(1).lower().replace("_", "-") for m in requirement.finditer(text)}


def _module_level_imports(path: Path) -> set[str]:
    """Top-level names a module imports when it is itself imported.

    Only statements directly in the module body count: an import inside a
    function, a ``try`` or ``if TYPE_CHECKING`` is optional by construction.
    """
    names: set[str] = set()
    for node in ast.parse(path.read_text(encoding="utf-8")).body:
        if isinstance(node, ast.Import):
            names |= {alias.name.split(".")[0] for alias in node.names}
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            names.add(node.module.split(".")[0])
    return names


def test_webgui_deps_001_module_level_imports_are_installed() -> None:
    """WEBGUI-DEPS-001: the image installs every third-party module acc/webgui imports."""
    installed = _installed_distributions()
    assert installed, f"no pip requirements found in {CONTAINERFILE.name}"
    missing: dict[str, list[str]] = {}
    for path in sorted(WEBGUI_PACKAGE.rglob("*.py")):
        for name in _module_level_imports(path):
            if name == "acc" or name in sys.stdlib_module_names:
                continue
            if DISTRIBUTION.get(name, name).lower().replace("_", "-") not in installed:
                missing.setdefault(name, []).append(path.relative_to(REPO_ROOT).as_posix())
    assert not missing, (
        f"{CONTAINERFILE.name} does not install what acc/webgui imports at module level: "
        f"{missing}. Add the distribution to its `pip install` list (and to DISTRIBUTION "
        "in this test when its name differs from the import), or the container "
        "crash-loops at startup."
    )


def test_webgui_deps_002_build_imports_every_webgui_module() -> None:
    """WEBGUI-DEPS-002: the build ends with an import of every acc.webgui module."""
    text = CONTAINERFILE.read_text(encoding="utf-8")
    final_stage = text[text.rindex("\nFROM "):]
    after_runtime_user = final_stage.split("\nUSER 1001", 1)
    assert len(after_runtime_user) == 2, f"{CONTAINERFILE.name}: no USER 1001 in the final stage"
    smoke = [
        line for line in after_runtime_user[1].splitlines()
        if line.startswith("RUN ") and "walk_packages" in line and "acc.webgui" in line
    ]
    assert smoke, (
        f"{CONTAINERFILE.name}: after USER 1001 there is no RUN step that imports every "
        "acc.webgui module. Without it a dependency missing from the pip list ships as a "
        "container that crash-loops instead of a build that fails."
    )
