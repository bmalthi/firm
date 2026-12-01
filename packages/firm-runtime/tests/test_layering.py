"""The runtime's import layering, read from source: no cycles, a standard-library guest,
and a declared surface of the sandbox package."""

import ast
import sys
from pathlib import Path

import firm_runtime
import firm_sandbox

PACKAGE = Path(firm_runtime.__file__).parent
GUEST = {"guest_support", "credential_mirror", "github_credential", "llm_cli", "agy_launch",
         "claude_launch", "codex_launch"}
SANDBOX_MODULES = {"firm_paths", "host_paths", "locking", "file_grants", "models", "linux_base",
                   "mac_station"}
MODULES = {
    ".".join(("firm_runtime", *path.relative_to(PACKAGE).with_suffix("").parts))
    .removesuffix(".__init__"): path
    for path in PACKAGE.rglob("*.py")
}


def imports(name):
    """(module, names) for each import at any depth; TYPE_CHECKING blocks are skipped."""
    tree = ast.parse(MODULES[name].read_text(encoding="utf-8"))
    hidden = {id(inner) for node in ast.walk(tree) if isinstance(node, ast.If)
              and "TYPE_CHECKING" in ast.unparse(node.test) for inner in ast.walk(node)}
    package = name if MODULES[name].name == "__init__.py" else name.rpartition(".")[0]
    for node in ast.walk(tree):
        if isinstance(node, ast.Import) and id(node) not in hidden:
            yield from ((alias.name, []) for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and id(node) not in hidden:
            base = package.split(".")[: len(package.split(".")) - node.level + 1]
            module = ".".join(base + [node.module or ""]).strip(".") if node.level else node.module
            yield module, [alias.name for alias in node.names]


def test_runtime_imports_form_no_cycle_counting_function_level_imports():
    edges = {name: {target for module, names in imports(name)
                    for target in [module, *(f"{module}.{n}" for n in names)]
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
            else:
                assert module.partition(".")[0] in sys.stdlib_module_names, (name, module)


def test_runtime_imports_only_the_declared_sandbox_surface():
    for name in MODULES:
        for module, names in imports(name):
            if module == "firm_sandbox":
                assert set(names) <= set(firm_sandbox.__all__) | SANDBOX_MODULES, (name, names)
            elif module.startswith("firm_sandbox."):
                assert module.removeprefix("firm_sandbox.") in SANDBOX_MODULES, (name, module)
                assert not any(n.startswith("_") for n in names), (name, module, names)
