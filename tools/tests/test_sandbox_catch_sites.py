"""Handlers around the sandbox's operations catch its named errors, never a bug's family.

Every operation the sandbox offers fails with ``SandboxError`` or one of its kinds
(``firm_sandbox/errors.py``), raised where the fact is known; a builtin such as
``OSError`` or ``ValueError`` that leaves one is a bug. Those contracts are tested in the
sandbox suite (test_errors.py, test_mac_station.py, test_sandbox.py); this reads the
source of both packages. Each exception below says why it is one.

The runtime: a ``try`` around a call into the sandbox whose handler names a builtin
exception family fails. A call is into the sandbox when its callee is reached through
the sandbox facade: an attribute chain through a name ``sandbox`` (``self.sandbox.up``,
``sandbox.file_server.browse_list``), a ``Sandbox(...)`` the runtime builds, or one of
the handles the execution host installs a sandbox object under, listed in ``HANDLES``.

The sandbox itself, on the host: a handler catches ``(SandboxError, *HOST_FAILURES)``,
its own errors and the host failures it names, or one precise fact. It never names a
family a bug raises: ``Exception``, ``BaseException`` or ``RuntimeError`` (every
``SandboxError``'s base, so naming it catches the sandbox's errors and every bug alike)
anywhere, and ``ValueError`` or its kin only around a body that does nothing but decode
(``VALIDATORS``). The guest controllers answer through their own reply boundary instead
(``Refused``, or a non-zero exit), which the sandbox suite pins.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from firm_sandbox.errors import HOST_FAILURES

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / "packages/firm-runtime/src/firm_runtime"
# Code that runs inside a VM, not on the host: it never holds a sandbox.
GUEST = "firm_runtime/guest/"
# Builtin families a handler must not catch around a sandbox call. A precise builtin
# (FileNotFoundError, BlockingIOError) names one fact, and is not a family.
FAMILIES = {
    "BaseException", "Exception", "OSError", "IOError", "EnvironmentError", "RuntimeError",
    "ValueError", "TypeError", "LookupError", "KeyError", "IndexError", "AttributeError",
    "SubprocessError",
}
# Names under which the execution host hands the runtime a sandbox object, by module:
# what ``SandboxDispatcher`` installs (``_install(..., "files", file_server)`` and the
# Mac's calls given to ``MacLease.open``), and the relay connection those calls return.
HANDLES = {
    "firm_runtime/discovery.py": {"files"},
    "firm_runtime/messaging.py": {"files"},
    "firm_runtime/workspaces.py": {"files"},
    "firm_runtime/mac_lease.py": {
        "_acquire", "_release_station", "_status", "_connect", "_write_work_file",
        "connect", "probe", "connection",
    },
}
# Where a builtin family is right around a sandbox call, as (module, function). A
# handler that ends by raising what it caught (cleanup, then ``raise``) needs no entry.
ALLOWED = {
    ("firm_runtime/summary_runner.py", "SandboxSummaryRunner._execute"):
        "the summary's own thread hands whatever ended it, unchanged, to the future its "
        "caller waits on, which raises it there",
    ("firm_runtime/analysis_observer.py", "AnalysisObserver.resources"):
        "an observation, never a step: the host loop samples outside its step guards, so "
        "a failed read, a bug included, is logged with its traceback as the observer's "
        "writes are, rather than ending the host while the firm's VMs run",
}


def _runtime_modules(source=SOURCE):
    for path in sorted(source.rglob("*.py")):
        name = path.relative_to(source.parent).as_posix()
        if not name.startswith(GUEST):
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


def _chain(node):
    """The names a callee is reached through, outermost first: ``self.sandbox.up`` gives
    ``["self", "sandbox", "up"]``; a call in the chain contributes its callee's names."""
    names = []
    while True:
        if isinstance(node, ast.Attribute):
            names.append(node.attr)
            node = node.value
        elif isinstance(node, ast.Call):
            node = node.func
        elif isinstance(node, ast.Name):
            names.append(node.id)
            return names[::-1]
        else:
            return names[::-1]


def _sandbox_rooted(node, handles):
    names = _chain(node)
    return "sandbox" in names or "Sandbox" in names[:1] or bool(handles & set(names))


def _into_sandbox(call, handles):
    """A call of a sandbox callee, or one handing a sandbox callee to a runner
    (``ctx.run_files(sandbox.file_server.browse_list, path)``)."""
    return _sandbox_rooted(call.func, handles) or any(
        isinstance(argument, ast.Attribute) and _sandbox_rooted(argument, handles)
        for argument in call.args
    )


def _own_nodes(statements):
    """The nodes a ``try`` body runs itself, leaving out functions it only defines."""
    pending = list(statements)
    while pending:
        node = pending.pop()
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda):
            continue
        yield node
        pending.extend(ast.iter_child_nodes(node))


def _reraises(handler):
    """A handler that cleans up and raises what it caught, unchanged, swallows nothing."""
    last = handler.body[-1]
    return isinstance(last, ast.Raise) and last.exc is None


def _name(node):
    return node.attr if isinstance(node, ast.Attribute) else getattr(node, "id", "")


def _caught(handler):
    """The exception names a handler catches; a bare ``except`` catches everything, and
    a spread ``*HOST_FAILURES`` the builtin families the sandbox names in it."""
    if handler.type is None:
        return {"BaseException"}
    kinds = handler.type.elts if isinstance(handler.type, ast.Tuple) else [handler.type]
    caught = set()
    for kind in kinds:
        if isinstance(kind, ast.Starred) and _name(kind.value) == "HOST_FAILURES":
            caught |= {failure.__name__ for failure in HOST_FAILURES}
        else:
            caught.add(_name(kind))
    return caught


def builtin_catches(source=SOURCE):
    """``(module, function) -> [line]`` for each handler catching a builtin family
    around a call into the sandbox."""
    found = {}
    for module, tree in _runtime_modules(source):
        handles = HANDLES.get(module, set())
        for node, scope in _scoped(tree):
            if not isinstance(node, ast.Try):
                continue
            calls = any(
                isinstance(inner, ast.Call) and _into_sandbox(inner, handles)
                for inner in _own_nodes(node.body)
            )
            if not calls:
                continue
            for handler in node.handlers:
                if _caught(handler) & FAMILIES and not _reraises(handler):
                    found.setdefault((module, scope), []).append(handler.lineno)
    return found


def test_the_runtimes_source_is_found_and_guest_code_left_out():
    modules = {module for module, _ in _runtime_modules()}
    assert {"firm_runtime/mac_lease.py", "firm_runtime/sandbox_dispatcher.py"} <= modules
    assert not any(module.startswith(GUEST) for module in modules)
    assert set(HANDLES) <= modules


@pytest.mark.parametrize(
    ("source", "flagged"),
    [
        ("def f(self):\n    try:\n        self.sandbox.up()\n    except OSError:\n"
         "        pass\n", True),
        ("def f(sandbox):\n    try:\n        sandbox.file_server.browse_list('x')\n"
         "    except (RuntimeError, KeyError):\n        pass\n", True),
        ("def f(config):\n    try:\n        Sandbox(config).export(None)\n"
         "    except Exception:\n        pass\n", True),
        ("def f(self):\n    try:\n        self.sandbox.up()\n    except:\n        pass\n",
         True),
        ("def f(self):\n    try:\n        self.sandbox.up()\n"
         "    except SandboxError:\n        pass\n", False),
        ("def f(self):\n    try:\n        self.sandbox.up()\n"
         "    except firm_sandbox.RequestRefused:\n        pass\n", False),
        ("def f(self):\n    try:\n        self.store.read()\n    except OSError:\n"
         "        pass\n", False),
        ("def f(self):\n    try:\n        later = lambda: self.sandbox.up()\n"
         "    except ValueError:\n        pass\n", False),
        ("def f(self):\n    try:\n        self.sandbox.inventory()\n"
         "    except FileNotFoundError:\n        pass\n", False),
        ("async def f(ctx, sandbox, path):\n    try:\n"
         "        await ctx.run_files(sandbox.file_server.browse_list, path)\n"
         "    except ValueError:\n        pass\n", True),
        ("def f(self):\n    try:\n        self.sandbox.up()\n    except BaseException:\n"
         "        self.close()\n        raise\n", False),
        ("def f(self):\n    try:\n        self.sandbox.up()\n    except Exception as exc:\n"
         "        raise FirmError(str(exc)) from exc\n", True),
        ("def f(self):\n    try:\n        self.sandbox.up()\n"
         "    except (SandboxError, *HOST_FAILURES):\n        pass\n", True),
        ("def f(self):\n    try:\n        self.sandbox.up()\n"
         "    except (RequestRefused, *STORE_REFUSALS):\n        pass\n", False),
    ],
)
def test_the_check_sees_each_way_to_catch_a_builtin_around_the_sandbox(
    tmp_path, source, flagged
):
    package = tmp_path / "firm_runtime"
    package.mkdir()
    (package / "probe.py").write_text(source)
    assert bool(builtin_catches(package)) is flagged


def test_a_handle_the_host_installs_is_a_sandbox_call(tmp_path):
    package = tmp_path / "firm_runtime"
    package.mkdir()
    (package / "mac_lease.py").write_text(
        "def f(self):\n    try:\n        self._release_station('x')\n"
        "    except ValueError:\n        pass\n"
    )
    assert builtin_catches(package) == {("firm_runtime/mac_lease.py", "f"): [4]}


def test_the_runtime_catches_only_named_sandbox_errors_around_sandbox_calls():
    found = builtin_catches()
    unexplained = {where: lines for where, lines in found.items() if where not in ALLOWED}
    assert not unexplained, (
        "catch SandboxError or one of its kinds around a sandbox call, have the sandbox "
        f"name the failure where it is known, or add a reasoned exception: {unexplained}"
    )
    assert not set(ALLOWED) - set(found), "stale exceptions"


# ---- the sandbox's own handlers ------------------------------------------------------

PACKAGE = ROOT / "packages/firm-sandbox/src/firm_sandbox"
# Code that runs inside a VM: the guest controllers (their refusals are pinned by
# test_guest_refusals.py in the sandbox suite) and the scripts a Mac guest runs.
INSIDE_A_VM = {"firm_sandbox/linux_vm_guest.py", "firm_sandbox/mac_vm_guest.py"}
GUEST_SCRIPTS = "firm_sandbox/assets/"
# Families no failure of the sandbox's is named by: a handler naming one catches bugs.
BUG_FAMILIES = {"BaseException", "Exception", "RuntimeError"}
# Families that are one fact only from a call that decodes what it is given.
VALUE_FAMILIES = {
    "ValueError", "TypeError", "LookupError", "KeyError", "IndexError", "AttributeError",
    "ArithmeticError",
}
# The callees whose ValueError (a KeyError or TypeError reading what they decoded) is
# their documented answer about the value they were given: a parser or a validator, never
# an operation. A handler of such a family around anything else catches that call's bugs.
VALIDATORS = {
    # builtins and the str and bytes methods a decode calls
    "int", "isinstance", "decode", "strip", "lower", "startswith", "splitlines",
    # a file read whole, then decoded
    "Path", "read_text", "read_private_json", "read_private_text",
    # decoders
    "loads", "json_value", "safe_load", "b64decode", "text",
    # names, addresses and lists the sandbox validates
    "identifier", "firm_identifier", "hostname", "host_entries", "IPv4Address", "ip_address",
    "ip_network", "inet_aton", "usernet_subnet",
    # the egress proxy's parsers of a request's head
    "parse_head", "parse_target", "body_length",
    # a descriptor limit the kernel refuses
    "setrlimit",
}
# Where a handler of a bug's family is right in the sandbox, as (module, function).
PACKAGE_ALLOWED = {
    ("firm_sandbox/errors.py", "Attempts.step"):
        "the one owner of attempting every step: a defect is kept apart from the "
        "failures and finish() raises it as itself once every step has run",
    ("firm_sandbox/egress_proxy.py", "EgressProxy.start.run"):
        "the proxy's own thread hands whatever ended its listener or its loop, unchanged, "
        "to `error`, which start() and the filter raise through failing_as_unavailable: "
        "a host failure named, a bug as itself",
    ("firm_sandbox/egress_proxy.py", "EgressProxy._watch_hosts"):
        "an observer on a timer: a failed hosts check, a bug included, is logged with its "
        "traceback and the next one runs, as every request re-checks the file itself; "
        "ending it would freeze the grants idle tunnels hold",
    ("firm_sandbox/egress_proxy.py", "EgressProxy._close_relays"):
        "asyncio says the loop closed meanwhile only with a plain RuntimeError from "
        "call_soon_threadsafe, the one call inside",
    ("firm_sandbox/egress_proxy.py", "EgressProxy.stop"):
        "asyncio says the loop closed meanwhile only with a plain RuntimeError from "
        "call_soon_threadsafe, the one call inside",
    ("firm_sandbox/export_unpack.py", "_header"):
        "tarfile parsing the guest's untrusted header bytes raises more than TarError (a "
        "malformed GNU sparse map raises ValueError): whatever it raises there, the stream "
        "is broken; what the caller's own stream raised passes unchanged",
    ("firm_sandbox/linux_stand_in.py", "_serve"):
        "stands in for the guest controller's process, which ends with whatever the "
        "controller raised; the channel reports that as a real guest's non-zero exit",
    ("firm_sandbox/mac_stand_in.py", "SimulatedMac.channel.answer"):
        "stands in for the Mac guest controller's process, which ends with whatever the "
        "controller raised; the channel reports that as a real guest's non-zero exit",
    ("firm_sandbox/cli.py", "main"):
        "the owner CLI's error line, where the owner's arguments enter: a ValueError is "
        "one the sandbox refused as malformed; every failure besides is a SandboxError or "
        "a host failure, and nothing else is caught",
}


def _package_modules(source=PACKAGE):
    for path in sorted(source.rglob("*.py")):
        name = path.relative_to(source.parent).as_posix()
        if name not in INSIDE_A_VM and not name.startswith(GUEST_SCRIPTS):
            yield name, ast.parse(path.read_text(encoding="utf-8"))


def _decodes_only(statements):
    """Whether every call a ``try`` body makes itself is one of ``VALIDATORS``."""
    return all(
        _name(node.func) in VALIDATORS
        for node in _own_nodes(statements) if isinstance(node, ast.Call)
    )


def package_catches(source=PACKAGE):
    """``(module, function) -> [line]`` for each sandbox handler that catches a bug's
    family: one of ``BUG_FAMILIES``, or one of ``VALUE_FAMILIES`` around a body that does
    more than decode. A handler that ends by raising what it caught swallows nothing."""
    found = {}
    for module, tree in _package_modules(source):
        for node, scope in _scoped(tree):
            if not isinstance(node, ast.Try):
                continue
            for handler in node.handlers:
                caught = _caught(handler)
                if _reraises(handler) or not (
                    caught & BUG_FAMILIES
                    or (caught & VALUE_FAMILIES and not _decodes_only(node.body))
                ):
                    continue
                found.setdefault((module, scope), []).append(handler.lineno)
    return found


def test_the_sandboxs_host_source_is_found_and_code_inside_a_vm_left_out():
    modules = {module for module, _ in _package_modules()}
    assert {"firm_sandbox/sandbox.py", "firm_sandbox/mac_station.py"} <= modules
    assert not modules & INSIDE_A_VM
    assert not any(module.startswith(GUEST_SCRIPTS) for module in modules)
    assert INSIDE_A_VM <= {
        path.relative_to(PACKAGE.parent).as_posix() for path in PACKAGE.glob("*.py")
    }


@pytest.mark.parametrize(
    ("source", "flagged"),
    [
        # The sandbox's own errors and the host failures it names.
        ("def f(vm):\n    try:\n        vm._rpc('sample')\n"
         "    except (SandboxError, *HOST_FAILURES):\n        pass\n", False),
        ("def f(vm):\n    try:\n        vm._rpc('sample')\n"
         "    except (OSError, subprocess.SubprocessError):\n        pass\n", False),
        ("def f(vm):\n    try:\n        vm._rpc('sample')\n"
         "    except (CommandError, subprocess.TimeoutExpired):\n        pass\n", False),
        # A bug's family, whatever the body.
        ("def f(vm):\n    try:\n        vm._rpc('sample')\n"
         "    except (OSError, RuntimeError):\n        pass\n", True),
        ("def f(text):\n    try:\n        int(text)\n    except Exception:\n        pass\n", True),
        ("def f(vm):\n    try:\n        vm.up()\n    except:\n        pass\n", True),
        ("def f(vm):\n    try:\n        vm.up()\n    except BaseException as exc:\n"
         "        raise SandboxUnavailable(str(exc)) from exc\n", True),
        # ...unless the handler raises what it caught.
        ("def f(vm):\n    try:\n        vm.up()\n    except BaseException:\n"
         "        vm.down()\n        raise\n", False),
        # A value's family: one fact around a decode, a bug's around an operation.
        ("def f(raw):\n    try:\n        return json.loads(raw.decode())\n"
         "    except ValueError:\n        pass\n", False),
        ("def f(path):\n    try:\n        return json.loads(path.read_text())['egress']\n"
         "    except (ValueError, KeyError, TypeError):\n        pass\n", False),
        ("def f(vm):\n    try:\n        return vm._rpc('station-reclaim')\n"
         "    except (OSError, ValueError):\n        pass\n", True),
        ("def f(vm, raw):\n    try:\n        vm.network.reload_hosts(json.loads(raw))\n"
         "    except KeyError:\n        pass\n", True),
        # A function the body only defines is not run by it.
        ("def f(vm):\n    try:\n        later = lambda: vm.up()\n"
         "    except ValueError:\n        pass\n", False),
    ],
)
def test_the_check_sees_each_way_the_sandbox_could_catch_a_bug(tmp_path, source, flagged):
    package = tmp_path / "firm_sandbox"
    package.mkdir()
    (package / "probe.py").write_text(source)
    assert bool(package_catches(package)) is flagged


def test_code_inside_a_vm_is_left_to_its_own_boundary(tmp_path):
    package = tmp_path / "firm_sandbox"
    (package / "assets").mkdir(parents=True)
    bare = "def f(vm):\n    try:\n        vm.up()\n    except Exception:\n        pass\n"
    for module in (*INSIDE_A_VM, f"{GUEST_SCRIPTS}seal.py"):
        (tmp_path / module).write_text(bare)
    assert package_catches(package) == {}
    (package / "sandbox.py").write_text(bare)
    assert package_catches(package) == {("firm_sandbox/sandbox.py", "f"): [4]}


def test_the_sandbox_catches_only_its_named_errors_and_precise_facts():
    found = package_catches()
    unexplained = {
        where: lines for where, lines in found.items() if where not in PACKAGE_ALLOWED
    }
    assert not unexplained, (
        "catch (SandboxError, *HOST_FAILURES) or one precise fact, name the failure "
        f"where it is known, or add a reasoned exception: {unexplained}"
    )
    assert not set(PACKAGE_ALLOWED) - set(found), "stale exceptions"


def test_the_owner_clis_error_line_catches_no_bugs_family():
    """Its entry above is for ValueError alone: a RuntimeError there would print any bug,
    and any failure a module forgot to name, as one more error line."""
    tree = ast.parse((PACKAGE / "cli.py").read_text(encoding="utf-8"))
    handlers = [
        handler
        for node, scope in _scoped(tree)
        if scope == "main" and isinstance(node, ast.Try)
        for handler in node.handlers
    ]
    assert handlers
    caught = set().union(*(_caught(handler) for handler in handlers))
    assert not caught & BUG_FAMILIES
    assert "ValueError" in caught


# ---- the sandbox's own raises --------------------------------------------------------

# Where the host side raises a bug's family itself, as (module, function): an invariant
# no operation's failure can break, so it stays a bug rather than one of the named kinds.
PLAIN_RAISES = {
    ("firm_sandbox/release.py", "release_identifier"):
        "the package's own metadata missing is a broken installation, as a failed import "
        "is; no operation of the sandbox's has run",
    ("firm_sandbox/locking.py", "lifecycle_locked"):
        "a shared holder asking to upgrade to exclusive is code nesting locks wrongly",
    ("firm_sandbox/host_paths.py", "remove_directory"):
        "a platform without symlink-safe deletion is one the sandbox does not run on",
    ("firm_sandbox/host_network.py", "HostNetwork.proxy_url"):
        "only the Linux VM's runs ask for proxy credentials; asking the Mac's proxy, "
        "which names its one role itself, is a bug",
}


def plain_raises(source=PACKAGE):
    """``(module, function) -> [line]`` for each ``raise`` of a bug's family on the host."""
    found = {}
    for module, tree in _package_modules(source):
        for node, scope in _scoped(tree):
            if isinstance(node, ast.Raise) and node.exc is not None:
                kind = node.exc.func if isinstance(node.exc, ast.Call) else node.exc
                if _name(kind) in BUG_FAMILIES:
                    found.setdefault((module, scope), []).append(node.lineno)
    return found


@pytest.mark.parametrize(
    ("source", "flagged"),
    [
        ("def f():\n    raise RuntimeError('Destination already exists')\n", True),
        ("def f():\n    raise Exception\n", True),
        ("def f():\n    raise SandboxUnavailable('Upstream usernet failed to start')\n", False),
        ("def f():\n    raise RequestRefused('Start the VM', code=NEEDS_RECOVERY)\n", False),
        ("def f(self):\n    raise self.error\n", False),
        ("def f(text):\n    raise ValueError(text)\n", False),
    ],
)
def test_the_check_sees_a_plain_raise_on_the_host(tmp_path, source, flagged):
    package = tmp_path / "firm_sandbox"
    (package / "assets").mkdir(parents=True)
    (package / "probe.py").write_text(source)
    # A guest controller's or guest script's raise is its own boundary's.
    (package / "assets" / "seal.py").write_text("raise RuntimeError('in the guest')\n")
    assert bool(plain_raises(package)) is flagged


def test_every_failure_the_host_side_raises_is_one_of_the_sandboxs_kinds():
    found = plain_raises()
    unexplained = {where: lines for where, lines in found.items() if where not in PLAIN_RAISES}
    assert not unexplained, (
        "raise SandboxUnavailable, RequestRefused (with a code where a caller acts on it) "
        f"or a precise named error, or add a reasoned invariant: {unexplained}"
    )
    assert not set(PLAIN_RAISES) - set(found), "stale exceptions"
