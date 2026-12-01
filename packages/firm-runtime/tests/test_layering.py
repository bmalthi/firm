"""The runtime's import layering, read from source: no cycles, a standard-library guest,
and a declared surface of the sandbox package."""

import ast
import sys
from pathlib import Path

import pytest

import firm_runtime
import firm_sandbox

PACKAGE = Path(firm_runtime.__file__).parent
GUEST = {"guest_support", "credential_mirror", "github_credential", "llm_cli", "agy_launch",
         "claude_launch", "codex_launch"}
SANDBOX_MODULES = {"firm_paths", "host_paths", "locking", "file_grants", "models", "linux_base",
                   "errors", "strict_json", "events"}
MODULES = {
    ".".join(("firm_runtime", *path.relative_to(PACKAGE).with_suffix("").parts))
    .removesuffix(".__init__"): path
    for path in PACKAGE.rglob("*.py")
}
TYPE_CHECKING = {"TYPE_CHECKING", "typing.TYPE_CHECKING"}


def imports(name):
    """(module, names) for each import of a runtime module; see `imports_in`."""
    package = name if MODULES[name].name == "__init__.py" else name.rpartition(".")[0]
    return imports_in(MODULES[name].read_text(encoding="utf-8"), package)


def imports_in(source, package):
    """(module, names) for each import at any depth that runs when the module runs.

    Only the body of `if TYPE_CHECKING:` (or `typing.TYPE_CHECKING`) is skipped: its
    `else:` and any other test still run. `import a.b` gives names None, a whole module.
    """
    tree = ast.parse(source)
    hidden = {id(inner) for node in ast.walk(tree)
              if isinstance(node, ast.If) and ast.unparse(node.test) in TYPE_CHECKING
              for statement in node.body for inner in ast.walk(statement)}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import) and id(node) not in hidden:
            yield from ((alias.name, None) for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and id(node) not in hidden:
            base = package.split(".")[: len(package.split(".")) - node.level + 1]
            module = ".".join(base + [node.module or ""]).strip(".") if node.level else node.module
            yield module, [alias.name for alias in node.names]


def outside_sandbox_surface(module, names):
    """Whether an import reaches past the sandbox package's declared surface.

    Every ``import firm_sandbox…`` statement does: even ``import firm_sandbox.models``
    binds the whole package, which is every attribute, declared or not. Only ``from``
    imports of declared names and modules stay inside.
    """
    if module != "firm_sandbox" and not module.startswith("firm_sandbox."):
        return False
    if names is None:
        return True
    if module == "firm_sandbox":
        return not set(names) <= set(firm_sandbox.__all__) | SANDBOX_MODULES
    return module.removeprefix("firm_sandbox.") not in SANDBOX_MODULES or any(
        n.startswith("_") for n in names)


def test_only_a_type_checking_body_is_skipped():
    source = (
        "from typing import TYPE_CHECKING\nimport typing\n"
        "if TYPE_CHECKING:\n    from . import hidden\nelse:\n    from . import shown\n"
        "if typing.TYPE_CHECKING:\n    import hidden_too\n"
        "if not TYPE_CHECKING:\n    import runs\n"
    )
    found = {module for module, _ in imports_in(source, "firm_runtime")}
    assert found == {"typing", "firm_runtime", "runs"}
    assert ("firm_runtime", ["shown"]) in list(imports_in(source, "firm_runtime"))


@pytest.mark.parametrize("source", [
    "import firm_sandbox\n",
    "import firm_sandbox as sandbox\n",
    "import firm_sandbox.linux_vm\n",
    # Declared modules too: the statement binds the whole package.
    "import firm_sandbox.models\n",
    "import firm_sandbox.host_paths as host_paths\n",
    "import json, firm_sandbox.locking\n",
    "def later():\n    import firm_sandbox.file_grants\n",
    "from firm_sandbox import *\n",
    "from firm_sandbox import _private\n",
    "from firm_sandbox.models import _private\n",
    "from firm_sandbox.linux_vm import LinuxVM\n",
])
def test_every_import_statement_form_past_the_surface_is_refused(source):
    found = [found for found in imports_in(source, "firm_runtime")
             if found[0].startswith("firm_sandbox")]
    assert found and all(outside_sandbox_surface(*each) for each in found), found


@pytest.mark.parametrize("source", [
    "from firm_sandbox import Config\n",
    "from firm_sandbox import models, host_paths\n",
    "from firm_sandbox.models import FirmId\n",
    "import firm_sandboxed\n",
])
def test_from_imports_of_the_declared_surface_are_inside_it(source):
    for found in imports_in(source, "firm_runtime"):
        assert not outside_sandbox_surface(*found), found


def test_runtime_imports_form_no_cycle_counting_function_level_imports():
    edges = {name: {target for module, names in imports(name)
                    for target in [module, *(f"{module}.{n}" for n in names or ())]
                    if target in MODULES and target != name} for name in MODULES}
    state = {}

    def visit(name, path):
        state[name] = "open"
        for target in sorted(edges[name]):
            assert state.get(target) != "open", " -> ".join([*path, target])
            if target not in state:
                visit(target, [*path, target])
        state[name] = "done"

    for name in sorted(MODULES):
        if name not in state:
            visit(name, [name])


def test_guest_scripts_import_only_the_standard_library_and_guest_support():
    guest = sorted(name for name in MODULES if name.startswith("firm_runtime.guest."))
    assert guest == [f"firm_runtime.guest.{stem}" for stem in sorted(GUEST)]
    for name in guest:
        for module, names in imports(name):
            if module == "firm_runtime.guest":
                assert names == ["guest_support"], (name, module, names)
            elif module == "firm_sandbox":
                # Staged beside guest_support as strict-json, the guest's one decoder.
                assert (name, names) == ("firm_runtime.guest.guest_support", ["strict_json"])
            else:
                assert module.partition(".")[0] in sys.stdlib_module_names, (name, module)


def test_the_shared_json_decoder_imports_only_the_standard_library():
    # The guest loads it by path, so it can reach no other module of either package.
    source = Path(firm_sandbox.__file__).with_name("strict_json.py").read_text(encoding="utf-8")
    modules = [module for module, _ in imports_in(source, "firm_sandbox")]
    assert modules and all(
        module.partition(".")[0] in sys.stdlib_module_names for module in modules
    ), modules


def test_runtime_imports_only_the_declared_sandbox_surface():
    for name in MODULES:
        for module, names in imports(name):
            assert not outside_sandbox_surface(module, names), (name, module, names)
