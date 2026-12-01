"""Foreground owner host: local console, role MCP, and the sandbox dispatcher."""

import json
import os
import signal
import sqlite3
import stat
import subprocess
import sys
import threading
import time
import urllib.error
import webbrowser
from pathlib import Path

from firm_sandbox import Config, Sandbox, SandboxError
from firm_sandbox.firm_paths import HOST_LOCK, LAUNCH_LOCK, FirmDirectory
from firm_sandbox.host_paths import atomic_write_json
from firm_sandbox.locking import locked, locked_if_free
from firm_sandbox.strict_json import json_value

from .analysis_observer import AnalysisObserver
from .console import build_console_app
from .console_context import (
    console_cookie_name,
    console_scope,
    read_console_key,
    read_owner_only_text,
)
from .errors import FirmError
from .execution_activity import DEFAULT_IDLE_TIMEOUT
from .hosting import LocalServer
from .loopback import open_loopback
from .mcp_http import build_http_app
from .notify import OwnerNotifier
from .providers import Providers
from .runtime import Runtime
from .sandbox_dispatcher import HostStepFailed, SandboxDispatcher
from .store import Store

HOST_RECORD = "owner-host.json"
HOST_LOG = "owner-host.log"
HOST_LOG_MAX = 1024 * 1024
HOST_LOG_ENV = "FIRM_OWNER_HOST_LOG"


class BoundedHostLog:
    """Process-owned rotating stdout/stderr for the detached local host."""

    encoding = "utf-8"

    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.Lock()
        self._fd = None

    def _open(self):
        descriptor = os.open(
            self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600
        )
        info = os.fstat(descriptor)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) & 0o077
        ):
            os.close(descriptor)
            raise FirmError("Detached host log is not a private owner file")
        self._fd = descriptor

    def _rotate(self):
        if self._fd is not None:
            os.close(self._fd)
            self._fd = None
        second = self.path.with_name(self.path.name + ".2")
        first = self.path.with_name(self.path.name + ".1")
        second.unlink(missing_ok=True)
        if first.exists() or first.is_symlink():
            os.replace(first, second)
        if self.path.exists() or self.path.is_symlink():
            os.replace(self.path, first)
        self._open()

    def write(self, text):
        if not isinstance(text, str):
            text = str(text)
        data = text.encode("utf-8", errors="replace")
        with self._lock:
            offset = 0
            while offset < len(data):
                if self._fd is None:
                    self._open()
                size = os.fstat(self._fd).st_size
                if size >= HOST_LOG_MAX:
                    self._rotate()
                    size = 0
                chunk = data[offset : offset + HOST_LOG_MAX - size]
                offset += os.write(self._fd, chunk)
        return len(text)

    def flush(self):
        return None

    def isatty(self):
        return False

    def writable(self):
        return True

    def close(self):
        with self._lock:
            if self._fd is not None:
                os.close(self._fd)
                self._fd = None


class HostControl:
    """The authenticated local console's handle on this host's loop.

    A start is the runtime's durable request (``Runtime.request_start``), which the loop
    reads every pass whoever made it; ``wake`` only spares the console's request the wait
    for the next pass. Closing the host is this process's own decision, so it lives here.
    """

    def __init__(self, stop):
        self._stop = stop
        self._lock = threading.Lock()
        self._wakeup = threading.Event()
        self._close = False
        self._startup_error = None

    def wake(self):
        self._wakeup.set()

    def set_startup_error(self, message):
        with self._lock:
            self._startup_error = message

    def clear_startup_error(self):
        with self._lock:
            self._startup_error = None

    def startup_error(self):
        with self._lock:
            return self._startup_error

    def request_close(self):
        with self._lock:
            self._close = True
        self._wakeup.set()

    def consume(self, timeout=1.0):
        """Wait up to ``timeout`` for a wakeup; whether the owner asked to close the host."""
        self._wakeup.wait(timeout)
        self._wakeup.clear()
        with self._lock:
            close, self._close = self._close, False
        return close

    def stop(self, force=False):
        return self._stop(force=force)


def _read_host_record(path: Path) -> dict | None:
    text = read_owner_only_text(path, 64 * 1024)
    if text is None:
        return None
    try:
        value = json.loads(text)
    except ValueError:
        return None
    if (
        not isinstance(value, dict)
        or not all(type(value.get(key)) is int for key in ("pid", "mcp_port", "console_port"))
        or not isinstance(value.get("firm_id"), str)
        or not isinstance(value.get("console_scope"), str)
    ):
        return None
    return value


def _console_read(record: dict, firm: FirmDirectory, endpoint: str) -> dict | None:
    try:
        os.kill(record["pid"], 0)
    except (OSError, TypeError):
        return None
    key = read_console_key(firm.durable)
    if key is None:
        return None
    expected_scope = console_scope(firm.database, record["firm_id"])
    if record.get("console_scope") != expected_scope:
        return None
    port = record["console_port"]
    cookie = f"{console_cookie_name(f'127.0.0.1:{port}')}={key}"
    try:
        # No proxy and no redirect: the console cookie stays on the probed port.
        with open_loopback(port, endpoint, headers={"Cookie": cookie}, timeout=0.5) as response:
            # A startup error carries its cause's text, such as a command's stderr.
            # Whatever process now holds the recorded port answers, so the reply is untrusted.
            value = json_value(response.read(256 * 1024))
            return value if response.status == 200 and isinstance(value, dict) else None
    except urllib.error.HTTPError:
        return None
    except (OSError, TimeoutError, ValueError, AttributeError):
        return None


def _console_alive(record: dict, firm: FirmDirectory) -> bool:
    value = _console_read(record, firm, "/api/session")
    return bool(
        value
        and value.get("principal") == "owner"
        and value.get("firm_id") == record["firm_id"]
        and value.get("console_scope") == record["console_scope"]
    )


def startup_error(directory: Path) -> str | None:
    """Read the live host's startup failure from its authenticated console."""
    firm = FirmDirectory(directory)
    record = _read_host_record(firm.durable / HOST_RECORD)
    if record is None or not _console_alive(record, firm):
        return None
    value = _console_read(record, firm, "/api/control/status")
    error = value.get("startup_error") if value else None
    return error if isinstance(error, str) else None


def _host_lock_active(firm: FirmDirectory) -> bool:
    """Whether an execution host holds the firm's host lock now; never waits."""
    with locked_if_free(firm.locks, HOST_LOCK) as free:
        return not free


def configured_providers(runtime):
    return Providers(runtime)


def drive_announcement(access: dict) -> str:
    """The shared-files block the foreground host prints once the drive is up."""
    return "\n".join(
        [
            f"Drive: {access['url']}",
            f"  Log in as {access['user']} with password {access['password']}",
            '  Press ⌘K in Finder, paste the address, then Connect; tick "Remember this',
            '  password in my keychain". Eject the drive before stopping the firm.',
            "  The address and password stay the same across restarts, so reconnect from",
            "  Go › Connect to Server › Recent Servers.",
            "  A server named \"127.0.0.1\" in Finder's sidebar is only Finder's memory of a",
            "  server, not the firm drive: clicking it browses that server rather than the",
            '  share and can sit on "Connecting…". Always connect with the address above.',
        ]
    )


def console_announcement(port: int, key: str) -> str:
    """The console block `firm start` prints. The address and key are stable across restarts."""
    return "\n".join(
        [
            f"Console: http://127.0.0.1:{port}/",
            "  Bookmark that address. A browser that has not opened this firm's console",
            "  before — or one whose cookies were cleared — unlocks it once with",
            f"  http://127.0.0.1:{port}/unlock/{key}",
            "  The key lives in the firm's durable directory and does not change.",
        ]
    )


class _HostLoop:
    """The foreground host's lifecycle state and the passes of its loop."""

    def __init__(
        self, runtime, sandbox, dispatcher, observer, host_control, wait_for_resume,
    ):
        self.runtime = runtime
        self.sandbox = sandbox
        self.dispatcher = dispatcher
        self.observer = observer
        self.host_control = host_control
        self.wait_for_resume = wait_for_resume
        self.shutdown = False
        self.signal_drain_applied = False
        self.drive_announced = False
        self.startup_failure = None
        self.last_error = None

    def interrupt(self, signum, frame):
        # A signal can interrupt BEGIN before Store records its active connection.
        # Never reenter SQLite (or other blocking work) from the signal handler.
        self.shutdown = True

    def apply_signal_request(self):
        """Drain once after a signal; the stop cancels a start request not yet taken."""
        if self.shutdown and not self.signal_drain_applied:
            self.dispatcher.stop()
            self.signal_drain_applied = True
            print(
                "Draining before closing the host. "
                "Use firm stop <directory> --force in another terminal to hard stop.",
                flush=True,
            )

    def announce_drive(self):
        """Print the drive's connection details once, as soon as the drive reports them."""
        # The address, login and password are stable for the life of the firm.
        if self.drive_announced:
            return
        try:
            access = self.sandbox.data_status()
        except SandboxError:
            return
        self.drive_announced = True
        print(drive_announcement(access), flush=True)

    def run(self):
        """Run passes until the firm is stopped and the host should close.

        A launching host asks for its own first start, unless it is resuming a stop, so
        that start is the same durable request a later one is and a stop cancels it alike.
        """
        if self.runtime.status()["state"] not in {"draining", "stopping"}:
            self.runtime.request_start(launching=True)
        self.last_error = None
        while True:
            try:
                firm_state = self.runtime.status()["state"]
                infrastructure_state = None
                if self.startup_failure:
                    infrastructure_state = self._infrastructure_state()
                waited, close = self._wait_for_owner(firm_state, infrastructure_state)
                if close:
                    print("The owner closed the Firm host.", flush=True)
                    return
                self._retry_failed_start_shutdown(firm_state, infrastructure_state)
                self._step()
                # Resource history is independent of the tick's outcome: a failing
                # tick is exactly when the machines' counters are worth having.
                self.observer.resources()
                # A local or external drain has finished; release the host's ports.
                if (
                    self.runtime.status()["state"] == "stopped"
                    and not self.runtime.start_requested()
                ):
                    if self.shutdown:
                        print(
                            "The Firm is stopped; closing the host after the signal.",
                            flush=True,
                        )
                        return
                    if not self.wait_for_resume:
                        print("The firm is stopped; closing the host.", flush=True)
                        return
                    if waited:
                        continue  # consume() already paced this pass.
            except (FirmError, sqlite3.Error) as exc:
                if isinstance(exc, HostStepFailed):
                    raise  # Non-persistent startup failure re-raised from _step().
                self._report_tick_error(HostStepFailed.of(exc))
            time.sleep(1)

    def _infrastructure_state(self):
        """The execution host's recorded infrastructure state; no row reads as stopped."""
        with self.runtime.store.read() as db:
            host = db.execute(
                "SELECT infrastructure_state FROM execution_host "
                "WHERE singleton=1"
            ).fetchone()
        return host["infrastructure_state"] if host is not None else "stopped"

    def _wait_for_owner(self, firm_state, infrastructure_state):
        """Wait for the owner's start request or close while a resumable host is stopped.

        The start request is durable, so one made by ``firm start`` in another process is
        answered as the console's is, on the next pass. Returns whether this pass waited
        and whether the owner closed the host.
        """
        if (
            self.wait_for_resume
            and not self.shutdown
            and firm_state == "stopped"
            and (not self.startup_failure or infrastructure_state == "stopped")
            and not self.runtime.start_requested()
        ):
            if self.startup_failure:
                self.host_control.set_startup_error(
                    f"{self.startup_failure}. VM shutdown is confirmed; correct the "
                    "cause, then retry."
                )
            return True, self.host_control.consume()
        return False, False

    def _retry_failed_start_shutdown(self, firm_state, infrastructure_state):
        """After a failed start, ask again for a forced stop until VM shutdown is confirmed."""
        # A forced stop already in progress finishes through tick(); asking
        # again every second would only rewrite the same stopping state.
        if (
            self.startup_failure
            and firm_state != "stopping"
            and (firm_state != "stopped" or infrastructure_state != "stopped")
        ):
            try:
                self.dispatcher.stop(force=True)
            except HostStepFailed as stop_error:
                self.host_control.set_startup_error(
                    f"{self.startup_failure}. The host could not close admission: "
                    f"{stop_error}. VM shutdown is not confirmed, so retry "
                    "remains disabled."
                )

    def _step(self):
        """Apply a signal, start if asked, then tick the dispatcher and sample once.

        Each step raises ``HostStepFailed`` whatever went wrong in it, which is reported
        and retried so no failure of one pass ends the host while the firm's VMs run.
        """
        starting = False
        try:
            self.apply_signal_request()
            if self.runtime.start_requested():
                starting = True
                started = self.dispatcher.start(answering=True)
                starting = False
                if started is not None:
                    self.startup_failure = None
                    self.host_control.clear_startup_error()
                    self.announce_drive()
            self.apply_signal_request()
        except HostStepFailed as exc:
            if starting and not self.shutdown:
                if not self.wait_for_resume:
                    raise  # Non-persistent serve reports to its caller.
                self._record_startup_failure(exc)
            else:
                self._report_tick_error(exc)
            return
        try:
            self.dispatcher.tick()
        except HostStepFailed as exc:
            self._report_tick_error(exc)
            return
        self.observer.sample()
        self.last_error = None

    def _record_startup_failure(self, exc):
        """Show the failed start and force a stop, so retry waits for VM shutdown."""
        self.startup_failure = f"Firm startup failed: {exc}"
        status_message = (
            f"{self.startup_failure}. The host is confirming VM shutdown "
            "before allowing retry."
        )
        self.host_control.set_startup_error(status_message)
        print(status_message, flush=True)
        try:
            self.dispatcher.stop(force=True)
        except HostStepFailed as stop_error:
            self.host_control.set_startup_error(
                f"{self.startup_failure}. The shutdown request failed: "
                f"{stop_error}. Resume remains disabled until VM "
                "shutdown is confirmed."
            )

    def _firm_stopped(self) -> bool:
        try:
            return self.runtime.status()["state"] == "stopped"
        except (FirmError, sqlite3.Error):
            return False

    def _report_tick_error(self, exc):
        """Print a changed tick error, and keep retry disabled while shutdown is unconfirmed."""
        message = f"Execution host: {exc}"
        if self.startup_failure and not self._firm_stopped():
            self.host_control.set_startup_error(
                f"{self.startup_failure}. VM shutdown is not yet confirmed: "
                f"{exc}. Resume remains disabled."
            )
        if message != self.last_error:
            print(message, flush=True)
            self.last_error = message


def serve(
    runtime,
    *,
    sandbox_config: Path,
    mcp_port=8765,
    console_port=8766,
    timeout=DEFAULT_IDLE_TIMEOUT,
    wait_for_resume=False,
):
    # The firm the database belongs to is the one this host serves: its sandbox, its
    # host record and its log are that firm's.
    firm = runtime.store.directory
    host_log = os.environ.get(HOST_LOG_ENV)
    if host_log:
        requested_log = Path(host_log).resolve()
        if requested_log.parent != firm.durable:
            raise FirmError("Detached host log must be inside this firm's durable directory")
        bounded_log = BoundedHostLog(requested_log)
        sys.stdout = sys.stderr = bounded_log
    config = Config.load(firm, sandbox_config)
    if config.firm_id != runtime.status()["firm_id"]:
        raise FirmError("sandbox firm.id must match the initialized firm's id")
    providers = configured_providers(runtime)
    runtime.messaging.notifier = OwnerNotifier()
    sandbox = Sandbox(config)
    host_address = sandbox.host_address()
    endpoint = f"{host_address}:{mcp_port}"
    sandbox.configure_runtime(mcp_port)
    host_control = None
    host_record = firm.durable / HOST_RECORD

    def console_app(port):
        app = build_console_app(
            runtime,
            allowed_host=f"127.0.0.1:{port}",
            sandbox=sandbox,
            control=host_control,
        )
        print(console_announcement(port, app.state.console_key), flush=True)
        return app

    def mcp_app(port):
        return build_http_app(
            runtime,
            allowed_hosts=[f"127.0.0.1:{port}", f"{host_address}:{port}"],
            allowed_origins=[f"http://127.0.0.1:{port}"],
        )

    with SandboxDispatcher(
        runtime, sandbox, providers, mcp_url=f"http://{endpoint}/mcp", execution_timeout=timeout
    ) as dispatcher:
        host_control = HostControl(dispatcher.stop)
        observer = AnalysisObserver(
            runtime.store, sandbox, messaging=runtime.messaging,
            sandbox_toml=Path(sandbox_config).resolve(),
        )
        observer.start()
        try:
            with (
                LocalServer(mcp_app, port=mcp_port) as mcp_server,
                LocalServer(console_app, port=console_port) as console_server,
            ):
                atomic_write_json(
                    host_record,
                    {
                        "pid": os.getpid(),
                        "mcp_port": getattr(mcp_server, "port", mcp_port),
                        "console_port": getattr(console_server, "port", console_port),
                        "firm_id": runtime.status()["firm_id"],
                        "console_scope": console_scope(
                            runtime.store.path, runtime.status()["firm_id"]
                        ),
                    },
                )
                loop = _HostLoop(
                    runtime, sandbox, dispatcher, observer, host_control, wait_for_resume,
                )
                previous = {
                    sig: signal.signal(sig, loop.interrupt)
                    for sig in (signal.SIGINT, signal.SIGTERM)
                }
                try:
                    loop.run()
                finally:
                    for sig, handler in previous.items():
                        signal.signal(sig, handler)
        finally:
            observer.stop()
            host_record.unlink(missing_ok=True)


def _wait_for_foreign_host(firm: FirmDirectory, record: Path) -> dict | None:
    """Wait up to 20 s for the host holding this firm's lock to bring its console up.

    Returns its live record, or None if it released the lock first.
    """
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        existing = _read_host_record(record)
        if existing and _console_alive(existing, firm):
            return existing
        if not _host_lock_active(firm):
            return None
        time.sleep(0.05)
    raise FirmError(
        "A Firm host owns this firm but its console did not become reachable; "
        "inspect the existing host before starting another."
    )


def _spawn_host(
    firm: FirmDirectory,
    record: Path,
    *,
    sandbox_config: Path,
    mcp_port,
    console_port,
    timeout,
) -> dict:
    """Start a detached foreground host and wait up to 20 s for its console; return its record."""
    record.unlink(missing_ok=True)
    log_path = firm.durable / HOST_LOG
    command = [
        sys.executable,
        "-m",
        "firm_runtime.cli",
        "start",
        str(firm.root),
        "--foreground",
        "--no-browser",
        "--mcp-port",
        str(mcp_port),
        "--console-port",
        str(console_port),
        "--timeout",
        str(timeout),
        "--sandbox-config",
        str(Path(sandbox_config).resolve()),
    ]
    environment = os.environ.copy()
    environment[HOST_LOG_ENV] = str(log_path)
    process = subprocess.Popen(
        command,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        close_fds=True,
        env=environment,
    )
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        existing = _read_host_record(record)
        if existing and _console_alive(existing, firm):
            break
        if process.poll() is not None:
            raise FirmError(
                "The local host exited before its console was ready; "
                f"inspect {log_path}"
            )
        time.sleep(0.05)
    else:
        raise FirmError(f"The local host did not become ready; inspect {log_path}")
    return existing


def launch_local_host(
    directory: Path,
    *,
    sandbox_config: Path,
    mcp_port=8765,
    console_port=8766,
    timeout=DEFAULT_IDLE_TIMEOUT,
    open_browser=True,
) -> dict:
    """Start one detached host, or reconnect to the live one and ask it to start the firm.

    A new host starts the firm itself. A live host keeps serving its console after the
    firm stops, so reconnecting makes the owner's start request (``request`` is
    ``"start"``), the same one the console's Resume makes, and returns once it is
    recorded. When the request is refused, a stop still draining or a failed start's
    VM shutdown unconfirmed, the refusal names the console, where the owner sees why
    and can force the stop; the browser is not opened.
    """
    firm = FirmDirectory(directory, create=True)
    durable = firm.durable
    record = durable / HOST_RECORD
    request = refusal = None
    # One launcher at a time finds the live host or starts the one host.
    with locked(firm.locks, LAUNCH_LOCK):
        existing = _read_host_record(record)
        reused = bool(existing and _console_alive(existing, firm))
        if not reused:
            if _host_lock_active(firm):
                foreign = _wait_for_foreign_host(firm, record)
                if foreign is not None:
                    existing, reused = foreign, True
            if not reused:
                existing = _spawn_host(
                    firm,
                    record,
                    sandbox_config=sandbox_config,
                    mcp_port=mcp_port,
                    console_port=console_port,
                    timeout=timeout,
                )
        if reused:
            try:
                if Runtime(Store(firm)).request_start()["status"] == "requested":
                    request = "start"
            except FirmError as exc:
                refusal = exc
        pid, actual_mcp, actual_console = (
            existing["pid"],
            existing["mcp_port"],
            existing["console_port"],
        )
    url = f"http://127.0.0.1:{actual_console}/"
    key = read_console_key(durable)
    if key is None:
        raise FirmError(f"The console key in {durable} is missing or not a private owner file")
    result = {
        "pid": pid,
        "mcp_port": actual_mcp,
        "console_port": actual_console,
        "url": url,
        "unlock_url": f"{url}unlock/{key}",
        "reused": reused,
        "request": request,
    }
    if refusal is not None:
        raise FirmError(
            f"The firm was not started: {refusal}. Its host is running; open its console "
            f"to see why or to force the stop: {result['unlock_url']}"
        ) from refusal
    if open_browser:
        webbrowser.open(result["unlock_url"])
    return result
