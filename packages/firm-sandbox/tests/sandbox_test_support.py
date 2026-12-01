"""Fakes the firm-sandbox tests share: the two VMs as Sandbox and MacStation reach them, the
file server, a station's helper relay and the SSH tunnels.

Pass the VM fakes to ``Sandbox(config, linux_vm_factory=FakeLinux, mac_vm_factory=FakeMacVM)``.
"""

from __future__ import annotations

import base64
import json
from pathlib import Path
from types import SimpleNamespace

# What the guest reads back from a desktop that will neither lock nor sleep.
AWAKE = {
    "screen_lock": "screenLock is off",
    "screen_saver_idle": 0,
    "relock_at_login": False,
    "power": {"displaysleep": 0, "sleep": 0, "disksleep": 0},
}


def session_reply(station):
    """A station account's desktop session, ready and already there."""
    return {
        "station": station,
        "user": f"firmstation{station}",
        "uid": 501 + station,
        "ready": True,
        "created": False,
        "helper": {"ready": True},
    }


def guest_reply(operation, payload):
    """What a booted Mac's guest controller answers when nothing more specific is asked of it."""
    if operation == "station-session-ensure":
        return session_reply(payload["station"])
    if operation == "station-keep-awake":
        return dict(AWAKE)
    return {}


class FakeNetwork:
    """A VM's filter and proxy: a confirmed boundary, a role's proxy URL, and what was asked."""

    def __init__(self):
        self.calls = []
        self.timeouts = []
        self.fail = None
        self.live = True  # whether a filter runs to answer

    def ready(self, **_):
        return True

    def proxy_url(self, role_id):
        return f"http://{role_id}:token-{role_id}@192.168.5.2:23456"

    def reload_hosts(self, timeout):
        if not self.live:
            return None
        self.calls.append("hosts")
        self.timeouts.append(timeout)
        if self.fail:
            raise RuntimeError(self.fail)
        return {}


class FakeLinux:
    """The Linux VM boots with the firm; the guest controller answers run requests.

    Every guest call is recorded in ``calls`` and answered by ``respond``, which a test may
    replace to change an answer.
    """

    def __init__(self, settings):
        root = self.root = settings.root
        self.firm_locks = settings.firm_locks
        self.settings = settings
        self.commands = object()
        self.ssh_config = root / "lima" / "linux" / "ssh.config"
        self.paths = SimpleNamespace(verify_runtime=lambda: None)
        self.socket_root = root
        self.network = FakeNetwork()
        self.calls = []
        self.running = False
        self.flushed = True
        self.rows = []
        self.logs = {}
        self.generation = "a" * 32

    def _state(self):
        return {"generation": self.generation, "ready": True}

    def _running(self):
        return self.running

    def _check_run(self, run):
        if run.vm_generation != self.generation:
            raise ValueError("Run belongs to a discarded VM generation")

    def up(self, *, checkpoint=lambda: None):
        checkpoint()
        self.calls.append("up")
        self.running = True
        return {"running": True}

    def down(self):
        self.calls.append("down")
        self.running = False

    def force_down(self):
        self.calls.append("force-down")
        self.running = False

    def flush(self, *, timeout=15):
        self.calls.append("flush")
        return self.flushed

    def remove(self):
        self.calls.append("remove")

    def _rpc(self, operation, **payload):
        self.calls.append((operation, payload))
        return self.respond(operation, **payload)

    def respond(self, operation, **payload):
        if operation == "runs":
            return self.rows
        if operation == "start":
            if not any(row["run_id"] == payload["run_id"] for row in self.rows):
                self.rows.append(
                    dict(role_id=payload["role_id"], run_id=payload["run_id"], running=True)
                )
            return {}
        if operation in {"status", "stop"}:
            row = next(row for row in self.rows if row["run_id"] == payload["run_id"])
            if operation == "stop":
                row.update(running=False, exit_code=137)
            return row
        if operation == "logs":
            data = self.logs.get(payload["run_id"], b"")
            chunk = data[payload["offset"] : payload["offset"] + payload["limit"]]
            return {"data": base64.b64encode(chunk).decode()}
        if operation == "write-credential":
            return {"path": f"/run/firm/{payload['role_id']}/credentials/{payload['name']}"}
        return {}

    def storage(self, role_id=None):
        from firm_sandbox.guest_control import GuestControl

        return GuestControl.storage(self, role_id)

    def dispose(self, role_id):
        from firm_sandbox.guest_control import GuestControl

        return GuestControl.dispose(self, role_id)

    def rpc(self, operation, **payload):
        return self._rpc(operation, **payload)


class FakeMacVM:
    """The shared Mac as Sandbox and MacStation reach it.

    Every guest call is recorded in ``calls`` and answered by ``respond``: a ``failures``
    entry raises (a message, or a list of messages used in turn); a ``replies`` entry
    answers (a reply, a function of the payload, or a list of either used in turn, the last
    one kept); otherwise a booted Mac's clean default. With a ``station-sweep`` reply and no
    ``station-verify`` one, verification reads back the current sweep, key, session and
    mount replies.
    """

    def __init__(self, settings, image=None):
        root = self.root = settings.root
        self.settings = settings
        self.image = image
        self.stations = (1,)
        self.firm_locks = settings.firm_locks
        self.instance = root / "lima" / "mac"
        self.commands = object()
        self.ssh_config = root / "lima" / "mac" / "ssh.config"
        self.paths = SimpleNamespace(verify_runtime=lambda: None)
        self.socket_root = root
        self.network = FakeNetwork()
        self.calls = []
        self.running = False
        self.controller_intact = True
        self.replies = {}
        self.failures = {}

    def _state(self):
        return {
            "generation": "m" * 32,
            "ready": True,
            "stations": len(self.stations),
            "enrolled": self.enrolled(),
        }

    def enrolled(self):
        image = self.image / "image.json" if self.image is not None else None
        return bool(image and image.is_file() and "enrollment" in json.loads(image.read_text()))

    def _running(self):
        return self.running

    def _image_base(self, image):
        return None

    def controller_installed(self):
        return self.controller_intact

    def boot_script_installed(self):
        return True

    def up(self, *, checkpoint=lambda: None):
        checkpoint()
        self.running = True

    def down(self):
        self.running = False

    def force_down(self):
        self.running = False

    def remove(self):
        self.calls.append("remove")

    def ssh_port(self):
        return 60022

    def rpc(self, operation, **payload):
        return self._rpc(operation, **payload)

    def _rpc(self, operation, **payload):
        self.calls.append((operation, payload))
        return self.respond(operation, **payload)

    def respond(self, operation, **payload):
        if operation in self.failures:
            failure = self.failures[operation]
            if isinstance(failure, list):
                failure = failure.pop(0)
                if not self.failures[operation]:
                    del self.failures[operation]
            raise RuntimeError(failure)
        if operation in self.replies:
            reply = self.replies[operation]
            if isinstance(reply, list):
                reply = reply.pop(0)
                if not self.replies[operation]:
                    self.replies[operation] = reply
            return reply(**payload) if callable(reply) else reply
        if operation == "station-verify" and "station-sweep" in self.replies:
            return {
                **self.replies["station-sweep"],
                "key_present": self.replies["station-key-remove"].get("present", False),
                "sessions": self.replies["station-kill-sessions"].get("remaining", []),
                "drive_mounted": self.replies["station-unmount"].get("mounted", False),
            }
        return guest_reply(operation, payload)


class FakeFiles:
    """The file server: what was asked of it, and one credential per role."""

    def __init__(self):
        self.calls = []
        self.ready = True

    def start(self):
        self.calls.append("start")

    def stop(self):
        self.calls.append("stop")

    def reconnect(self):
        self.calls.append("reconnect")

    def require_ready(self):
        if not self.ready:
            raise RuntimeError("files-mac connection is unavailable")

    def credentials(self, role_id):
        from firm_sandbox.file_server import Credentials

        return Credentials("firmfile-" + role_id, "secret-" + role_id, 4450)

    def address(self, role_id):
        return "founder/" + role_id

    def retire_role(self, role_id):
        self.calls.append(("retire", role_id))

    def discard(self):
        self.calls.append("discard")

    def owner_access(self):
        return {"url": "smb://firmowner@127.0.0.1:4450/firm"}


class FakeRelay:
    """A station's helper relay, connected from the start: ``status`` reports ``state``,
    ``list_apps`` the ``apps``, and every other request is clean."""

    def __init__(self, state=None, apps=None):
        self.state = (
            {"ready": True, "clean": True, "environment": "vm-session"} if state is None else state
        )
        self.apps = [] if apps is None else apps
        self.calls = []
        self.closed = False

    def wait_connected(self):
        pass

    def request(self, op, **arguments):
        self.calls.append(op)
        if op == "status":
            return {**self.state, "status": "ok"}
        if op == "list_apps":
            return {"apps": self.apps, "status": "ok"}
        return {"clean": True, "status": "ok"}

    def close(self):
        self.closed = True


class FakeTunnel:
    """Records lifecycle in the class-wide ``log``; the socket file exists while it is open."""

    log = []

    def __init__(self, **options):
        self.options = options
        self.socket = Path(options["socket_root"]) / f"{options['name']}.sock"
        self.record = Path(options["root"]) / f"{options['name']}.json"

    def start(self):
        FakeTunnel.log.append(("start", self.options["name"]))
        self.socket.parent.mkdir(parents=True, exist_ok=True)
        self.socket.touch()
        self.record.write_text("{}")

    def close(self):
        FakeTunnel.log.append(("close", self.options["name"]))
        self.socket.unlink(missing_ok=True)
