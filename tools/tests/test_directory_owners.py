"""Firm directories, private host directories and host locks each have one owner.

``firm_paths.FirmDirectory`` owns a firm's layout: its root, ``durable/``, the database,
``locks/`` and the sandbox configuration, each name spelled once there, with the names of
the runtime's host locks. ``host_paths.private_directory`` owns every host directory Firm
makes or checks, and ``locking`` takes every host lock. Their contracts are tested in the
sandbox suite (test_firm_paths.py, test_host_paths.py, test_locking.py); this reads the
host source of both packages and of tools/, and fails on a directory made, a firm path
literal spelled or a lock taken any other way.

Each exception names one ``(module, function)`` with why it is one. Directories are held
to their owner in the packages only: tools/ makes the owner's own output directories
(evidence, screenshots, release builds), which are no host state of Firm's.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
PACKAGES = (
    ROOT / "packages/firm-runtime/src/firm_runtime",
    ROOT / "packages/firm-sandbox/src/firm_sandbox",
)
TOOLS = ROOT / "tools"
SOURCES = (*PACKAGES, TOOLS)
# Code that runs inside a VM, as root or as a role, not on the host: the host's
# directory policy is not its policy, and it imports neither owner. tools/tests are
# the tests' own fixtures, as the packages' tests are.
SKIPPED = ("firm_runtime/guest/", "firm_sandbox/assets/", "firm_sandbox/linux_vm_guest.py",
           "firm_sandbox/mac_vm_guest.py", "tools/tests/")
CONFIG = "sandbox.toml"  # firm_paths.CONFIG
# firm_paths.DURABLE, LOCKS, DATABASE, CONFIG
LAYOUT = {"durable", "locks", "firm.sqlite3", CONFIG}
FIRM_PATHS = "firm_sandbox/firm_paths.py"
LOCKING = "firm_sandbox/locking.py"

# Where a directory is made, as (module, function): the owner, then each exception.
MKDIR_ALLOWED = {
    ("firm_sandbox/host_paths.py", "_make_owner_only"):
        "private_directory's own mkdir -p",
    ("firm_sandbox/host_paths.py", "move_durably"):
        "the parent of a move's destination, which the caller chose and made",
    ("firm_runtime/store.py", "Store.scratch"):
        "disposable standalone state for tests and examples, no firm's, never checked",
    ("firm_runtime/export.py", "write"):
        "the owner's chosen export location and the guest tree inside fresh mkdtemp staging",
    ("firm_runtime/export.py", "_copy_host_records"):
        "a scratch tree inside the export's private mkdtemp staging",
    ("firm_sandbox/sandbox.py", "Sandbox.export"):
        "the drive tree inside the caller's private export staging",
    ("firm_sandbox/export_unpack.py", "_Tree._parent"):
        "the guest export's tree, extracted descriptor-relative inside the private staging",
    ("firm_sandbox/export_unpack.py", "_Tree.add"):
        "the guest export's tree, extracted descriptor-relative inside the private staging",
    ("firm_sandbox/linux_base.py", "_build"):
        "build-logs, made exclusively (no exist_ok) inside the private cache just after "
        "the old logs are removed",
    ("firm_sandbox/mac_vm.py", "MacVM._clone"):
        "the new instance, made exclusively (no exist_ok) inside the private Lima home",
    ("firm_sandbox/mac_image.py", "seal_enrolled_image"):
        "the new image, made exclusively (no exist_ok) and then checked by "
        "private_directory",
    ("firm_sandbox/host_network.py", "HostNetwork.publish_lima_pid"):
        "Lima's own _networks/user-v2, which Lima also makes and owns",
    ("firm_sandbox/host_network.py", "HostNetwork.start"):
        "Lima's own _networks/user-v2, which Lima also makes and owns",
    ("firm_sandbox/linux_vm.py", "LinuxVM._prepare_network_definition"):
        "Lima's own _config; under a short runtime it is a link to durable state that "
        "LimaPaths.prepare made private, which private_directory would refuse",
    ("firm_sandbox/linux_stand_in.py", "_make_tree"):
        "the test stand-in's guest tree, the directories a guest has, no host state",
    ("firm_sandbox/linux_stand_in.py", "BootedGuest._start_slice"):
        "a role slice's cgroup in the test stand-in's guest tree, as systemd makes it",
    ("firm_sandbox/mac_stand_in.py", "_directory"):
        "the Mac stand-in's guest tree, the directories a Mac has, no host state",
}
# Where a firm layout literal is joined or spelled, as (module, function), with why.
LAYOUT_ALLOWED = {
    ("tools/acceptance/provider.py", "main"):
        "the check's own scratch database under its evidence, which --resume reopens",
}


def _modules(sources=SOURCES):
    """Each module of the directories in ``sources``, and each module file named there."""
    for source in sources:
        if source.is_file():
            yield source.relative_to(ROOT).as_posix(), ast.parse(source.read_text("utf-8"))
            continue
        for path in sorted(source.rglob("*.py")):
            name = path.relative_to(source.parent).as_posix()
            if not name.startswith(SKIPPED) and name != FIRM_PATHS:
                yield name, ast.parse(path.read_text(encoding="utf-8"))


def _scoped(tree):
    """Every node with the qualified name of the function it is in, or ``<module>``."""

    def walk(node, scope):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
                inner = child.name if scope == "<module>" else f"{scope}.{child.name}"
                yield from walk(child, inner)
            else:
                yield child, scope
                yield from walk(child, scope)

    yield from walk(tree, "<module>")


def _called(node) -> str | None:
    if isinstance(node, ast.Call):
        if isinstance(node.func, ast.Attribute):
            return node.func.attr
        if isinstance(node.func, ast.Name):
            return node.func.id
    return None


def _joined(node):
    """The operands a path is built from at ``node``: ``a / b``, ``joinpath``, ``Path()``."""
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
        return [node.left, node.right]
    if _called(node) in {"joinpath", "join", "Path"}:
        return list(node.args)
    return []


def _found(found, module, scope, node):
    found.setdefault((module, scope), []).append(node.lineno)


def directories_made(sources=PACKAGES):
    found = {}
    for module, tree in _modules(sources):
        for node, scope in _scoped(tree):
            if _called(node) in {"mkdir", "makedirs"}:
                _found(found, module, scope, node)
    return found


def _spells_a_layout_path(text: str) -> bool:
    """A string holding a layout name as one segment of a path: "durable/firm.sqlite3",
    or the "/durable" an f-string joins onto a root."""
    return "/" in text and any(part in LAYOUT for part in text.split("/"))


def layout_spelled(sources=SOURCES):
    """Every place a firm layout literal is joined or spelled, or a lock file taken
    outside ``locking``."""
    found = {}
    for module, tree in _modules(sources):
        docstrings = {
            id(node.value) for node in ast.walk(tree)
            if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)
        }
        # Scratch state is no firm's: a database Store.scratch is given is named freely.
        scratch = {
            id(argument) for node in ast.walk(tree) if _called(node) == "scratch"
            for argument in node.args
        }
        for node, scope in _scoped(tree):
            if id(node) in scratch:
                continue
            if any(
                isinstance(operand, ast.Constant) and operand.value in LAYOUT
                for operand in _joined(node)
            ):
                _found(found, module, scope, node)
            elif (
                isinstance(node, ast.Constant) and isinstance(node.value, str)
                and id(node) not in docstrings
                and (node.value == CONFIG or _spells_a_layout_path(node.value))
            ):
                # The configuration's name, unlike "durable", is never a word of its own.
                _found(found, module, scope, node)
            elif _called(node) in {"flock", "lockf"} and module != LOCKING:
                # A lock file opened and locked by hand, beside the one owner.
                _found(found, module, scope, node)
    return found


def unexplained(found, allowed):
    """Every location found that no exception names."""
    return {where: lines for where, lines in found.items() if where not in allowed}


def test_host_source_is_found_and_guest_code_and_test_fixtures_are_left_out():
    modules = {module for module, _ in _modules()}
    assert {"firm_runtime/fleet.py", "firm_sandbox/locking.py", "firm_sandbox/host_paths.py",
            "firm_sandbox/linux_stand_in.py", "tools/acceptance/console_browser.py",
            "tools/acceptance/network.py", "tools/acceptance/requests.py",
            "tools/loc.py"} <= modules
    assert not any(module.startswith(SKIPPED) for module in modules)


def _planted(tmp_path, source, package="firm_runtime"):
    root = tmp_path / package
    root.mkdir()
    (root / "probe.py").write_text(source)
    return root


@pytest.mark.parametrize(
    ("source", "spelled"),
    [
        ("def f(root):\n    return root / 'durable'\n", True),
        ("def f(root):\n    return root.joinpath('locks', 'x')\n", True),
        ("import os\ndef f(root):\n    return os.path.join(root, 'firm.sqlite3')\n", True),
        # f-strings and one literal holding the path.
        ("def f(root):\n    return f'{root}/durable/firm.sqlite3'\n", True),
        ("def f(root):\n    return f'{root}/locks'\n", True),
        ("def f(root):\n    return root / 'durable/firm.sqlite3'\n", True),
        ("def f(root):\n    return str(root) + '/durable'\n", True),
        # A lock taken by hand outside locking.
        ("import fcntl\ndef f(handle):\n    fcntl.flock(handle, fcntl.LOCK_EX)\n", True),
        # The sandbox configuration, joined, spelled as a path or named at all.
        ("def f(firm):\n    return firm.root / 'sandbox.toml'\n", True),
        ("def f(root):\n    return f'{root}/sandbox.toml'\n", True),
        ("FILES = ('mandate.md', 'sandbox.toml')\n", True),
        ("def f(path):\n    return path.name == 'sandbox.toml'\n", True),
        ("def f(firm):\n    return firm.config\n", False),
        ("from firm_sandbox.firm_paths import config_file\ndef f(d):\n"
         "    return config_file(d)\n", False),
        ("def f():\n    raise ValueError('sandbox.toml must be valid TOML')\n", False),
        # What is not a firm path.
        ("def f(terms):\n    return terms['kind'] == 'durable'\n", False),
        ("def f(firm):\n    return firm.durable / 'linux'\n", False),
        ("def f(path):\n    return path.parent\n", False),
        ("def f(firm):\n    raise ValueError(f'the durable directory {firm} is not private')\n",
         False),
        ("def f():\n    '''Records under durable/ and locks/.'''\n", False),
        ("def f(store, evidence):\n    return store.scratch(evidence / 'firm.sqlite3')\n", False),
        ("def f(path):\n    return path.with_suffix('.json')\n", False),
    ],
)
def test_the_check_sees_each_way_to_spell_the_layout(tmp_path, source, spelled):
    assert bool(layout_spelled((_planted(tmp_path, source),))) is spelled


def test_tools_are_held_to_the_layout_as_the_packages_are(tmp_path):
    planted = _planted(tmp_path, "def main(args):\n    return args.root / 'durable'\n", "tools")
    assert set(layout_spelled((planted,))) == {("tools/probe.py", "main")}


def test_every_host_directory_is_made_by_its_owner_or_a_named_exception():
    found = directories_made()
    assert not unexplained(found, MKDIR_ALLOWED), (
        "make host directories with host_paths.private_directory (or FirmDirectory), "
        f"or add a reasoned exception: {unexplained(found, MKDIR_ALLOWED)}"
    )
    assert not set(MKDIR_ALLOWED) - set(found), "stale exceptions"


def test_the_firm_layout_roots_and_locks_have_their_owners():
    found = layout_spelled()
    assert not unexplained(found, LAYOUT_ALLOWED), (
        "build firm paths from a FirmDirectory (firm.root, firm.durable, firm.database, "
        "firm.locks, firm.config, or firm_paths.config_file for a firm not yet held as "
        "one) and take host locks through locking, or add a reasoned exception: "
        f"{unexplained(found, LAYOUT_ALLOWED)}"
    )
    assert not set(LAYOUT_ALLOWED) - set(found), "stale exceptions"
