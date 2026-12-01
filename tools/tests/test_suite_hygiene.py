"""Static checks that keep the package test suites self-contained and deterministic.

Each package's tests must run from its unpacked sdist against installed wheels: they
import only their own directory and installed packages, read resources through
``importlib.resources``, and wait on conditions rather than on elapsed time.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
PACKAGE_TESTS = sorted(ROOT.glob("packages/*/tests"))
TEST_DIRECTORIES = [*PACKAGE_TESTS, ROOT / "tools" / "tests"]

# Sleeps outside a polling loop, each because elapsed time is itself what is tested.
SLEEP_ALLOWLIST = {
    # Pings paced under a real idle timer keep a tunnel open past its idle time.
    ("packages/firm-sandbox/tests/test_egress_proxy.py",
     "test_a_silent_tunnel_closes_after_the_idle_time"),
}
DARWIN_SKIPIF = re.compile(r"skipif\([^)]*sys\.platform[^)]*darwin", re.DOTALL)


def _relative(path: Path) -> str:
    return path.relative_to(ROOT).as_posix()


def _python_files(directories) -> list[Path]:
    return sorted(path for directory in directories for path in directory.rglob("*.py"))


def _tests(directories) -> list[Path]:
    return [path for path in _python_files(directories) if path.name.startswith("test_")]


def _tree(source: str) -> ast.Module:
    tree = ast.parse(source)
    for node in ast.walk(tree):
        for child in ast.iter_child_nodes(node):
            child.parent = node
    return tree


def _parse(path: Path) -> ast.Module:
    return _tree(path.read_text(encoding="utf-8"))


def _test_imports(tree: ast.Module) -> list[str]:
    """Absolute imports of ``test_*`` modules."""
    imported = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported += [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            imported.append(node.module)
    return [name for name in imported if name.split(".")[0].startswith("test_")]


def _escapes(tree: ast.Module) -> list[int]:
    """Lines climbing out of where a file is installed.

    From the test's own ``__file__``: past the package's sdist root, or into its ``src``
    tree. From a module's ``__file__``: out of its package, which in a wheel install is
    ``site-packages``.
    """
    lines = []
    for node in ast.walk(tree):
        if not (
            isinstance(node, ast.Subscript)
            and isinstance(node.value, ast.Attribute)
            and node.value.attr == "parents"
            and isinstance(node.slice, ast.Constant)
            and isinstance(node.slice.value, int)
        ):
            continue
        inner = list(ast.walk(node.value))
        own = any(isinstance(n, ast.Name) and n.id == "__file__" for n in inner)
        module = any(isinstance(n, ast.Attribute) and n.attr == "__file__" for n in inner)
        parent = node.parent
        into_source = (
            isinstance(parent, ast.BinOp)
            and isinstance(parent.op, ast.Div)
            and parent.left is node
            and isinstance(parent.right, ast.Constant)
            and str(parent.right.value).split("/")[0] == "src"
        )
        if (own and (node.slice.value >= 2 or into_source)) or (
            module and node.slice.value >= 1
        ):
            lines.append(node.lineno)
    return lines


def _sleeps_outside_polling(tree: ast.Module) -> list[tuple[str, int]]:
    """``time.sleep`` calls, under any alias, that no ``while`` loop encloses."""
    modules, functions = set(), set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules |= {alias.asname or alias.name for alias in node.names if alias.name == "time"}
        elif isinstance(node, ast.ImportFrom) and node.module == "time":
            functions |= {
                alias.asname or alias.name for alias in node.names if alias.name == "sleep"
            }
    found = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        call = node.func
        if not (
            (isinstance(call, ast.Attribute) and call.attr == "sleep"
             and isinstance(call.value, ast.Name) and call.value.id in modules)
            or (isinstance(call, ast.Name) and call.id in functions)
        ):
            continue
        ancestors = []
        current = node
        while (current := getattr(current, "parent", None)) is not None:
            ancestors.append(current)
        if any(isinstance(ancestor, ast.While) for ancestor in ancestors):
            continue  # Polling a condition with a bounded wait.
        function = next(
            (a.name for a in ancestors if isinstance(a, ast.FunctionDef | ast.AsyncFunctionDef)),
            "<module>",
        )
        found.append((function, node.lineno))
    return found


def test_the_checks_see_the_suites():
    assert {path.parent.name for path in PACKAGE_TESTS} == {"firm-runtime", "firm-sandbox"}
    assert all(_tests([directory]) for directory in TEST_DIRECTORIES)


@pytest.mark.parametrize("path", _tests(TEST_DIRECTORIES), ids=_relative)
def test_no_test_module_imports_another(path):
    offenders = _test_imports(_parse(path))
    assert not offenders, (
        f"{_relative(path)} imports {offenders}; share helpers through a support module"
    )


@pytest.mark.parametrize("path", _python_files(PACKAGE_TESTS), ids=_relative)
def test_package_tests_stay_inside_their_sdist(path):
    lines = _escapes(_parse(path))
    assert not lines, (
        f"{_relative(path)}:{lines} reaches outside the package's tests or into src/; "
        "use the tests directory, importlib.resources, or move the check to tools/tests"
    )


@pytest.mark.parametrize("path", _tests(PACKAGE_TESTS), ids=_relative)
def test_package_tests_wait_on_conditions_not_elapsed_time(path):
    sleeps = [
        (function, line)
        for function, line in _sleeps_outside_polling(_parse(path))
        if (_relative(path), function) not in SLEEP_ALLOWLIST
    ]
    assert not sleeps, (
        f"{_relative(path)} sleeps outside a polling loop at {sleeps}; wait on an event, "
        "a deadline-bounded poll or a fake clock"
    )


def test_every_allowlisted_sleep_still_exists():
    present = {
        (_relative(path), function)
        for path in _tests(PACKAGE_TESTS)
        for function, _ in _sleeps_outside_polling(_parse(path))
    }
    assert present >= SLEEP_ALLOWLIST


@pytest.mark.parametrize(
    "path", _python_files([ROOT / "packages/firm-sandbox/tests"]), ids=_relative
)
def test_sandbox_tests_mark_darwin_instead_of_skipping_by_platform(path):
    assert not DARWIN_SKIPIF.search(path.read_text(encoding="utf-8")), (
        f"{_relative(path)} skips on sys.platform; mark it @pytest.mark.darwin"
    )


def test_the_checks_recognize_what_they_forbid():
    assert _test_imports(_tree("from test_other import helper\nimport test_more.sub\n")) == [
        "test_other", "test_more.sub",
    ]
    assert _test_imports(_tree("from runtime_test_support import helper\n")) == []
    assert _escapes(_tree(
        "from pathlib import Path\n"
        "a = Path(__file__).resolve().parents[3] / 'tools'\n"
        "b = Path(__file__).parents[1] / 'src/firm_runtime'\n"
        "c = Path(__file__).resolve().parent / 'fixtures'\n"
        "d = Path(__file__).parents[1] / 'README.md'\n"
        "e = tmp_path.parents[2]\n"
        "f = Path(image.__file__).resolve().parents[4] / 'images'\n"
        "g = Path(image.__file__).parent / 'assets'\n"
    )) == [2, 3, 7]
    assert _sleeps_outside_polling(_tree(
        "import time as clock\n"
        "from time import sleep\n"
        "def test_guess():\n"
        "    clock.sleep(1)\n"
        "    sleep(1)\n"
        "def test_poll():\n"
        "    while not ready():\n"
        "        clock.sleep(0.01)\n"
    )) == [("test_guess", 4), ("test_guess", 5)]
    assert DARWIN_SKIPIF.search(
        '@pytest.mark.skipif(\n    sys.platform != "darwin", reason="macOS")\n'
    )
