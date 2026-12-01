"""Guest controller of the firm's Linux VM, installed root-owned; JSON over the control channel.

One request on stdin, one ``ok``/``error`` reply on stdout, under a global lock, which
``sample``, ``export`` and ``storage`` skip; only ``export`` replies with a tar stream
instead of JSON. An error reply is only ever a ``Refused``; any other failure exits
non-zero with its traceback on stderr. Every role is a Linux account whose work runs
inside one systemd slice; the file server's steps are the ``files`` operation of the
same controller. It imports only the standard library, so the guest needs nothing but
its Python and the decoder installed beside this file.

Every privileged step (accounts, systemd, mounts, processes) goes through ``Privileged``.
The test suites' stand-in for the Linux VM (``tools.test_support.linux_stand_in``) replaces it
with a recorder: those steps are recorded, not run, and every pure step (journal, ledger,
fingerprint, subordinate ranges, unit files, cgroup check, the file server's trees) runs
for real against a temporary tree; requests reach this file's own ``serve``. Nothing of
that harness is installed with this file.

JSON a role can shape (its Docker settings, its daemon's replies, the file server's
session listing) is read only through ``strict_json``, the sandbox's one decoder: imported
on the host, and in the guest loaded by path from ``strict_json.py``, which the install
puts root-owned beside this file.
"""

from __future__ import annotations

import base64
import ctypes
import errno
import fcntl
import hashlib
import json
import math
import os
import pwd
import re
import runpy
import shutil
import stat
import subprocess
import sys
import tarfile
import time
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote

if __package__:
    from . import strict_json
else:  # Run by path in the guest, where no package is installed.
    strict_json = SimpleNamespace(**runpy.run_path(str(Path(__file__).with_name("strict_json.py"))))

STATE = Path("/var/lib/firm")  # ledger, run journals
SESSIONS = Path("/var/lib/firm-sessions")  # per-role provider and guest CLI sessions
RUN_ROOT = Path("/run/firm")  # per-role state and credentials; tmpfs, gone on reboot
HOMES = Path("/home")
SUBID = Path("/etc")  # subuid and subgid
UNITS = Path("/etc/systemd/system")
LOGIND_CONF = Path("/etc/systemd/logind.conf.d/firm.conf")
CGROUP = Path("/sys/fs/cgroup")
PROC = Path("/proc")
ROOT_FILESYSTEM = "/"
SMB_CONF = Path("/etc/samba/smb.conf")
PYTHON = "/usr/bin/python3"
CONTROLLER = "/usr/local/libexec/firm-controller.py"
# Playwright's browsers in the base image, read-only to roles; absent from older images.
SHARED_BROWSERS = Path("/opt/firm/ms-playwright")
LIMIT = 8 * 1024 * 1024
FILE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,119}\.[a-z0-9]{1,8}")
MAX_LOG_BYTES = 64 * 1024 * 1024
CLOCK_TOLERANCE = 2.0  # Guest and host clocks further apart than this are stepped at launch.
SETTLE_TIMEOUT = 20.0
DISPOSE_DAEMON_TIMEOUT = 15.0  # User manager, daemon and socket share this budget.
DOCKER_PRUNE_BUDGET = 30.0
MAX_RECLAIMED_BYTES = 2**64 - 1  # The daemon reports SpaceReclaimed as an unsigned 64-bit count.
DISPOSE_SCRATCH_TIMEOUT = 30.0
STORAGE_TIMEOUT = 60.0  # Fits inside the host storage RPC's 90 seconds.
SCRATCH_REPORT_MARGIN = 0.2
SCRATCH_MAX_DEPTH = 32  # Each level holds a directory fd and a scandir fd, plus the home fd.
EXPORT_MAX_DEPTH = 128  # Path segments in an export member name, "drive" or "homes" first.
ACCOUNT_PREFIX = "firmrole-"
UID_START, UID_COUNT = 2000, 48000
SUBID_START, SUBID_COUNT = 100000, 65536
# Firm assigns role ranges itself; Samba identities need none.
USERADD_NO_SUBIDS = ("-K", "SUB_UID_COUNT=0", "-K", "SUB_GID_COUNT=0")
# The role's drive mount: files appear owned by the account, and the server's ACLs,
# not client-side mode checks, decide access. uid= and gid= are added per role.
CIFS_OPTIONS = (
    "vers=3.1.1,sec=ntlmssp,forceuid,forcegid,file_mode=0700,dir_mode=0700,"
    "noperm,mfsymlinks,actimeo=1"
)


# ---- refusals -------------------------------------------------------------------------


class Refused(Exception):
    """This controller's own refusal: the request does not apply to the guest as it stands.

    ``serve`` replies with it as ``ok: false``: its message, and its ``code`` when the
    host acts on which refusal it is. Anything else this controller raises is its own
    fault, never a reply: the process exits non-zero with the traceback on stderr.
    """

    def __init__(self, message, *, code=None):
        super().__init__(message)
        self.code = code


# The one refusal code of this controller, for the host's stop to read: a role's
# processes were not stopped and confirmed gone, so its run or role is as it was.
UNSETTLED = "unsettled"


class Unsettled(Refused):
    """A role's processes were not stopped and confirmed gone within ``SETTLE_TIMEOUT``."""

    def __init__(self, message):
        super().__init__(message, code=UNSETTLED)


# ---- identity -------------------------------------------------------------------------


def identifier(value):
    if not isinstance(value, str) or not re.fullmatch(r"[a-z][a-z0-9-]{0,39}", value):
        raise ValueError("Invalid identifier")
    return value


def firm_identifier(value):
    if (
        not isinstance(value, str)
        or len(value) > 64
        or not re.fullmatch(r"[a-z0-9]+(?:[-_][a-z0-9]+)*", value)
    ):
        raise ValueError("Invalid firm identifier")
    return value


def role_address(value):
    """An organization address, as ``models.role_address`` accepts it."""
    if (
        not isinstance(value, str)
        or len(value) > 1024
        or len(value.split("/")) > 16
        or any(
            part == "work" or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", part)
            for part in value.split("/")
        )
    ):
        raise ValueError("Invalid organization address")
    return value


def allocate_identity(seed, *, account_prefix, uid_start, uid_count, used_uids):
    """A deterministic account name and UID; callers reserve retired UIDs in used_uids."""
    if uid_count <= 0:
        raise ValueError("Identity UID range must contain at least one UID")
    digest = hashlib.sha256(seed.encode()).hexdigest()
    uid = uid_start + int(digest[:8], 16) % uid_count
    for _ in range(uid_count):
        if uid not in used_uids:
            return account_prefix + digest[:12], uid
        uid = uid_start + (uid - uid_start + 1) % uid_count
    raise Refused("Identity UID range is exhausted")


def role_account(role_id):
    """The execution account of a role; ``Layout.for_role`` derives the home from it."""
    return ACCOUNT_PREFIX + hashlib.sha256(identifier(role_id).encode()).hexdigest()[:12]


# ---- the privileged seam ----------------------------------------------------------------


class Privileged:
    """Every step that needs root: commands, account lookups, ownership, mounts, spawning,
    and the processes that bound work as root.

    ``commands`` records each command's argv, which the file server's replies carry.
    Contract tests substitute a recording subclass for ``privileged``; it lives with
    them, never in this installed file.
    """

    def __init__(self):
        self.commands = []

    def run(self, argv, *, input=None, env=None, check=True, timeout=None, pass_fds=()):
        argv = [str(item) for item in argv]
        self.commands.append(argv)
        return subprocess.run(
            argv,
            input=input,
            env=env,
            check=check,
            capture_output=True,
            text=True,
            timeout=timeout,
            pass_fds=pass_fds,
        )

    def lookup(self, *, name=None, uid=None):
        try:
            return pwd.getpwnam(name) if name is not None else pwd.getpwuid(uid)
        except KeyError:
            return None

    def chown(self, fd, uid, gid):
        os.fchown(fd, uid, gid)

    def owner(self, fd):
        return os.fstat(fd).st_uid

    def mounted(self, point):
        """Whether the kernel lists exactly ``point`` as a mount point.

        Not ``os.path.ismount``: it reads a substituted link itself and misses the
        mount behind it.
        """
        return str(point) in mount_points()

    def reclaim_worker(self, request, timeout):
        """``reclaim_scratch`` in its own controller process, which also bounds a
        filesystem call that never returns."""
        result = self.run(
            [PYTHON, "-I", CONTROLLER, "--reclaim-scratch"],
            input=json.dumps(request),
            timeout=timeout,
        )
        return json.loads(result.stdout)

    def wait_for_socket(self, path, deadline):
        """Wait until ``path`` is a socket or the monotonic ``deadline`` passes."""
        while not path.is_socket() and time.monotonic() < deadline:
            time.sleep(0.05)

    @contextmanager
    def as_user(self, info):
        groups = os.getgroups()
        os.setgroups([info["gid"]])
        try:
            os.setegid(info["gid"])
            os.seteuid(info["uid"])
            yield
        finally:
            os.seteuid(0)
            os.setegid(0)
            os.setgroups(groups)

    def spawn(self, argv, **options):
        return subprocess.Popen([str(item) for item in argv], **options)


privileged = Privileged()


# ---- ledger and journal ----------------------------------------------------------------


def save(path, value):
    temporary = path.with_name(path.name + ".new")
    with temporary.open("w") as stream:
        json.dump(value, stream)
        stream.flush()
        os.fsync(stream.fileno())
    temporary.replace(path)


@contextmanager
def lock():
    STATE.mkdir(mode=0o700, exist_ok=True)
    with (STATE / "lock").open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def database():
    path = STATE / "firm.json"
    return json.loads(path.read_text()) if path.exists() else {"roles": {}, "next": 0}


def boot():
    return (PROC / "sys/kernel/random/boot_id").read_text().strip()


def role_record(role):
    record = database()["roles"].get(identifier(role))
    if record is None:
        raise Refused(f"No role {role} on this guest")
    return record


def initialize(request):
    firm_id = firm_identifier(request["firm_id"])
    data = database()
    if data.get("firm_id", firm_id) != firm_id:
        raise Refused("This guest is already bound to another firm")
    # The guest controller owns manager lifetime. Do not let logind stop Docker after
    # its short administrative sessions end; lingering remains disabled.
    config = "[Login]\nUserStopDelaySec=infinity\n"
    if not LOGIND_CONF.exists() or LOGIND_CONF.read_text() != config:
        LOGIND_CONF.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
        LOGIND_CONF.write_text(config)
        LOGIND_CONF.chmod(0o644)
    # Retry the reload even when the file survived an interrupted initialization.
    privileged.run(["systemctl", "reload", "systemd-logind"])
    data["firm_id"] = firm_id
    STATE.mkdir(mode=0o700, exist_ok=True)
    (STATE / "runs").mkdir(mode=0o700, exist_ok=True)
    save(STATE / "firm.json", data)
    return {"firm_id": firm_id, "state": str(STATE)}


def run_path(run_id):
    return STATE / "runs" / identifier(run_id)


def known_run(run_id):
    """The journal of a run this guest launched; any other run ID is refused."""
    path = run_path(run_id)
    if not (path / "record.json").exists():
        raise Refused(f"No run {run_id} on this guest")
    return path


@contextmanager
def run_lock(run_id):
    with (run_path(run_id) / "lock").open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


# ---- accounts, ranges and units --------------------------------------------------------

DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


def mount_points():
    """Every mount point the kernel lists for this namespace, unescaped."""
    points = set()
    for line in (PROC / "self/mountinfo").read_text().splitlines():
        fields = line.split()
        if len(fields) > 4:
            points.add(re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), fields[4]))
    return points


def _open_relative_dir(root, parts, *, same_device=False):
    """A descriptor for ``root/parts...``, never following a link at any component.

    Root opens role- and SMB-writable trees only through this. With ``same_device``
    no component may be another filesystem's mount. The caller closes the descriptor.
    """
    fd = os.open(root, DIRECTORY_FLAGS)
    try:
        device = os.fstat(fd).st_dev
        for part in parts:
            if not isinstance(part, str) or part in {"", ".", ".."} or "/" in part:
                raise ValueError("Invalid relative directory")
            child = os.open(part, DIRECTORY_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child
            if same_device and os.fstat(fd).st_dev != device:
                raise OSError(f"Directory crosses a mount: {part}")
    except BaseException:
        os.close(fd)
        raise
    return fd


def relative_parts(relative):
    """The components of a tree-relative path, refusing absolute, empty and dot parts."""
    parts = relative.split("/") if isinstance(relative, str) else []
    if not parts or any(part in {"", ".", ".."} or "\0" in part for part in parts):
        raise ValueError("Invalid relative path")
    return parts


def make_relative_dirs(root, relative, mode):
    """``mkdir -p root/relative`` without following a link at any component."""
    fd = os.open(root, DIRECTORY_FLAGS)
    try:
        for part in relative_parts(relative):
            try:
                os.mkdir(part, mode, dir_fd=fd)
            except FileExistsError:
                pass
            child = os.open(part, DIRECTORY_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child
    finally:
        os.close(fd)


def managed_directory(path, uid, gid, mode):
    """Create a trusted directory without following a substituted ancestor."""
    path = Path(path)
    parent = os.open(path.anchor, DIRECTORY_FLAGS)
    try:
        for component in path.parent.parts[1:]:
            child = os.open(component, DIRECTORY_FLAGS, dir_fd=parent)
            os.close(parent)
            parent = child
        try:
            os.mkdir(path.name, mode=mode, dir_fd=parent)
        except FileExistsError:
            pass
        fd = os.open(path.name, DIRECTORY_FLAGS, dir_fd=parent)
        try:
            if privileged.owner(fd) not in (0, uid):
                raise ValueError(f"Managed directory has an unexpected owner: {path}")
            privileged.chown(fd, uid, gid)
            os.fchmod(fd, mode)
        finally:
            os.close(fd)
    finally:
        os.close(parent)


def subordinate_range(account, index):
    """Reserve ``65536`` subordinate IDs per role, written to subuid and subgid."""
    start = SUBID_START + index * SUBID_COUNT
    line = f"{account}:{start}:{SUBID_COUNT}\n"
    missing = []
    for name in ("subuid", "subgid"):
        path = SUBID / name
        lines = path.read_text().splitlines(keepends=True) if path.exists() else []
        assigned = False
        for entry in lines:
            if not entry.strip():
                continue
            owner, first, count = entry.strip().split(":")
            first, count = int(first), int(count)
            if owner == account:
                if (first, count) != (start, SUBID_COUNT):
                    raise ValueError(f"{account} already has another subordinate range in {name}")
                assigned = True
            elif first < start + SUBID_COUNT and start < first + count:
                raise ValueError(f"Subordinate range for {account} overlaps {owner} in {name}")
        if not assigned:
            missing.append(path)
    # Validate both files before writing either; a partial write can be retried.
    for path in missing:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o644)
        with os.fdopen(fd, "a") as stream:
            stream.write(line)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(path, 0o644)
    return [start, SUBID_COUNT]


def slice_unit(uid):
    # systemd and runc derive OwnerUID from this exact slice name. A dedicated
    # account per role makes the standard user slice its complete boundary.
    return f"user-{int(uid)}.slice"


def slice_cgroup(uid):
    """The slice's cgroup; systemd nests ``a-b-c.slice`` under ``a-b.slice`` under ``a.slice``."""
    parts = slice_unit(uid).removesuffix(".slice").split("-")
    units = ("-".join(parts[:count]) + ".slice" for count in range(1, len(parts) + 1))
    return CGROUP.joinpath(*units)


def slice_empty(uid):
    """Trust only the kernel's recursive populated signal, or an absent slice.

    Enumerating descendant cgroups can miss processes moving between them. Missing
    or unreadable events on an existing cgroup never prove quiescence.
    """
    root = slice_cgroup(uid)
    try:
        events = (root / "cgroup.events").read_text()
    except FileNotFoundError:
        try:
            root.stat()
        except FileNotFoundError:
            return True
        except OSError:
            pass
        return False
    except OSError:
        return False
    return [line.split() for line in events.splitlines() if line.startswith("populated")] == [
        ["populated", "0"]
    ]


def read_number(path):
    """The first integer of a one-value kernel file; ``None`` when it cannot be read."""
    try:
        return int(path.read_text().split()[0])
    except (OSError, ValueError, IndexError):
        return None


def read_field(path, key):
    """One ``<key> <integer>`` line of a kernel file; ``None`` when it cannot be read."""
    try:
        for line in path.read_text().splitlines():
            name, _, value = line.partition(" ")
            if name == key:
                return int(value)
    except (OSError, ValueError):
        return None
    return None


def slice_usage(uid):
    """What the role's slice used, read while it still exists; ``None`` once it is gone.

    ``memory.peak`` counts page cache, so it is an upper bound on demand, not demand.
    The counters cover the whole run, including containers that already exited, because
    the slice is created at run start and removed when it stops.
    """
    root = slice_cgroup(uid)
    if not root.is_dir():
        return None
    return {
        "memory_peak_bytes": read_number(root / "memory.peak"),
        "cpu_usec": read_field(root / "cpu.stat", "usage_usec"),
        "oom_kills": read_field(root / "memory.events", "oom_kill"),
    }


def write_units(role, uid):
    """Name the dedicated user's standard slice without relocating its manager."""
    for path, text in ((UNITS / slice_unit(uid), f"[Unit]\nDescription=Firm role {role}\n"),):
        path.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
        os.chmod(path.parent, 0o755)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o644)
        with os.fdopen(fd, "w") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(path, 0o644)


ENTER_DIRECTORY = 'cd -- "$1" && shift && exec "$@"'


def role_scope(info, argv, cwd=None):
    """Enter the role's slice as its account: the one seam for the scope command.

    With ``cwd`` the account itself enters the directory once systemd-run has dropped
    to it, so root never resolves a path the role can rewrite.

    ``systemd-run --scope`` changes only the user and primary group, so the role would
    keep the controller's supplementary groups, root's group 0 among them. They are
    cleared first, while still root: a role account holds only its own group.
    """
    enter = ["/bin/sh", "-c", ENTER_DIRECTORY, "sh", cwd] if cwd is not None else []
    return [
        "/usr/bin/setpriv",
        "--clear-groups",
        "--",
        "systemd-run",
        "--quiet",
        "--collect",
        "--scope",
        f"--slice={slice_unit(info['uid'])}",
        f"--uid={info['uid']}",
        f"--gid={info['gid']}",
        "--",
        *enter,
        *argv,
    ]


def stateless_command(info, request, environment, cwd):
    """A private mount/IPC namespace with only the slot and run state writable.

    Unlike a scope, a service can apply filesystem restrictions before dropping
    privileges. Environment values travel over systemd's private bus, never argv.
    """
    properties = (
        "ProtectSystem=strict", "ProtectHome=tmpfs",
        f"BindPaths={info['home']} {info['state']} {info['credentials']}",
        f"ReadWritePaths={info['home']} {info['state']} {info['credentials']}",
        "PrivateTmp=yes", "PrivateIPC=yes", "PrivateDevices=yes",
        "TemporaryFileSystem=/run:ro /dev/shm:rw,nosuid,nodev,mode=1777",
        # Other accounts' processes, their argv included, vanish from /proc. Not
        # ProcSubset=pid: Python and V8 read /proc/meminfo and /proc/cpuinfo.
        "ProtectProc=invisible",
        "ProtectControlGroups=yes", "ProtectKernelTunables=yes",
        "ProtectKernelModules=yes", "RestrictNamespaces=yes",
        # PrivateIPC does not isolate abstract Unix sockets. Internal socketpairs
        # support native event loops, but SCM_RIGHTS in either direction is denied.
        # io_uring must not bypass these socket syscall restrictions.
        "RestrictAddressFamilies=AF_INET AF_INET6",
        "SystemCallArchitectures=native",
        "SystemCallFilter=~sendmsg sendmmsg recvmsg recvmmsg "
        "io_uring_setup io_uring_enter io_uring_register "
        "add_key request_key keyctl",
        "SystemCallErrorNumber=EPERM",
        "NoNewPrivileges=yes", "RestrictSUIDSGID=yes", "CapabilityBoundingSet=",
        "KillMode=control-group", "KillSignal=SIGKILL", "TimeoutStopSec=2s",
        "SendSIGKILL=yes", "UMask=0077",
    )
    return [
        "systemd-run", "--quiet", "--collect", "--wait", "--pipe", "--service-type=exec",
        f"--unit=firm-stateless-{request['run_id']}", f"--slice={slice_unit(info['uid'])}",
        f"--uid={info['uid']}", f"--gid={info['gid']}", f"--working-directory={cwd}",
        *(f"--property={value}" for value in properties),
        *(f"--setenv={name}" for name in sorted(environment)),
        "--", *request["argv"],
    ]


def user_systemctl(info, *args):
    return ["systemctl", "--user", "--machine", f"{info['account']}@.host", *args]


def role_environment(info):
    return {
        "HOME": info["home"],
        "USER": info["account"],
        "LOGNAME": info["account"],
        "SHELL": "/bin/bash",
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "TMPDIR": f"{info['home']}/scratch/.tmp",
        "XDG_RUNTIME_DIR": f"/run/user/{info['uid']}",
        "DBUS_SESSION_BUS_ADDRESS": f"unix:path=/run/user/{info['uid']}/bus",
        "DOCKER_HOST": f"unix:///run/user/{info['uid']}/docker.sock",
        # Named so guest sessions whose HOME is overridden still use the role's proxy settings.
        "DOCKER_CONFIG": f"{info['home']}/.docker",
        # Playwright's default cache, named for the same reason.
        "PLAYWRIGHT_BROWSERS_PATH": f"{info['home']}/.cache/ms-playwright",
        # Installing another Playwright version would otherwise delete the links to the
        # shared browsers, which no install of the role's recorded.
        "PLAYWRIGHT_SKIP_BROWSER_GC": "1",
    }


PROXY_VARIABLES = ("HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy")


def start_services(info, environment=None, *, timeout=None):
    """The user manager and the rootless daemon, started at run start under the slice.

    The daemon pulls images through the run's egress proxy, imported into the user
    manager from this call's environment.
    """
    deadline = time.monotonic() + timeout if timeout is not None else None

    def remaining():
        return max(0.001, deadline - time.monotonic()) if deadline is not None else None

    privileged.run(["systemctl", "start", f"user@{info['uid']}.service"], timeout=remaining())
    proxy = {name: value for name, value in (environment or {}).items() if name in PROXY_VARIABLES}
    if proxy:
        privileged.run(
            user_systemctl(info, "import-environment", *sorted(proxy)),
            env={**os.environ, **proxy},
        )
        write_docker_proxies(info, proxy)
    privileged.run(user_systemctl(info, "start", "docker.service"), timeout=remaining())


# Nothing answers DNS here, inside a container as in the guest: a lookup is refused at
# once instead of timing out on Docker's public fallback, which the filter drops.
CONTAINER_RESOLVER = "127.0.0.1"


def write_docker_proxies(info, proxy):
    """Docker's own settings for the run's egress proxy, in the role's home.

    ``~/.docker/config.json`` ``proxies``: the Docker CLI injects them into every
    container it runs and every build. ``~/.config/docker/daemon.json`` ``dns``: the
    rootless daemon gives containers a resolver that refuses at once. Other settings in
    both files are kept.
    """
    url = proxy.get("HTTPS_PROXY") or proxy.get("https_proxy")
    if not url:
        return
    settings = {
        "httpProxy": proxy.get("HTTP_PROXY") or proxy.get("http_proxy") or url,
        "httpsProxy": url,
        "noProxy": proxy.get("NO_PROXY") or proxy.get("no_proxy") or "",
    }

    def proxies(config):
        current = config.get("proxies")
        config["proxies"] = {**(current if isinstance(current, dict) else {}), "default": settings}

    update_role_json(info, (".docker",), "config.json", proxies)
    update_role_json(
        info,
        (".config", "docker"),
        "daemon.json",
        lambda config: config.update(dns=[CONTAINER_RESOLVER]),
    )


def link_shared_browsers(info):
    """Link the base image's browsers into a new role's own Playwright cache.

    Playwright then launches a matching browser without downloading it, while its
    markers and any other version it installs stay in the role's cache. Done as the
    account, so nothing here can steer a root write.
    """
    try:
        # Browser folders only: Playwright's own `.links` and `__dirlock` must stay
        # the role's, or its installs would write into the shared folder.
        names = sorted(
            entry.name for entry in SHARED_BROWSERS.iterdir()
            if entry.is_dir() and not entry.name.startswith((".", "_"))
        )
    except FileNotFoundError:
        return
    flags = DIRECTORY_FLAGS
    with privileged.as_user(info):
        directory = os.open(info["home"], flags)
        try:
            for part in (".cache", "ms-playwright"):
                try:
                    os.mkdir(part, 0o700, dir_fd=directory)
                except FileExistsError:
                    pass
                child = os.open(part, flags, dir_fd=directory)
                os.close(directory)
                directory = child
            for name in names:
                try:
                    os.symlink(SHARED_BROWSERS / name, name, dir_fd=directory)
                except FileExistsError:
                    pass
        finally:
            os.close(directory)


def strip_docker_proxies(info):
    """Remove the run proxy Docker would keep injecting at retirement."""

    def strip(config):
        proxies = config.get("proxies")
        if isinstance(proxies, dict):
            proxies.pop("default", None)
            if not proxies:
                config.pop("proxies")

    update_role_json(info, (".docker",), "config.json", strip, create=False)


def update_role_json(info, directories, name, update, *, create=True):
    """Apply ``update`` to a JSON object under the role's home, creating what is missing.

    Done as the account without following links, so the role's own home can never steer
    a root write; the file is 0600, private to the account (``~/.docker/config.json``
    also holds registry logins). The
    role writes this file, so it is read with ``strict_json``: an unreadable file, or one
    that is not a strict JSON object, starts from an empty object. Without ``create`` a
    missing file or directory is left missing.
    """
    flags = DIRECTORY_FLAGS
    with privileged.as_user(info):
        try:
            directory = os.open(info["home"], flags)
        except FileNotFoundError:
            if create:
                raise
            return
        try:
            for part in directories:
                if create:
                    try:
                        os.mkdir(part, 0o700, dir_fd=directory)
                    except FileExistsError:
                        pass
                try:
                    child = os.open(part, flags, dir_fd=directory)
                except FileNotFoundError:
                    if create:
                        raise
                    return
                os.close(directory)
                directory = child
            try:
                # Nonblocking, so a FIFO the role planted here cannot hold the open.
                fd = os.open(
                    name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory
                )
                with os.fdopen(fd, "rb") as stream:
                    if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                        raise FileNotFoundError(name)  # Anything but a file counts as none.
                    data = stream.read(LIMIT + 1)
                if len(data) > LIMIT:
                    raise ValueError("Settings file is too large")
                config = strict_json.json_value(data)
            except FileNotFoundError:
                if not create:
                    return
                config = {}
            except (OSError, ValueError):
                config = {}
            if not isinstance(config, dict):
                config = {}
            update(config)
            staged = f".{name}.{os.getpid()}"
            fd = os.open(
                staged,
                os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW,
                0o600,
                dir_fd=directory,
            )
            with os.fdopen(fd, "w") as stream:
                os.fchmod(stream.fileno(), 0o600)
                stream.write(strict_json.json_text(config))
            os.replace(staged, name, src_dir_fd=directory, dst_dir_fd=directory)
        finally:
            os.close(directory)


def reclaim_counts():
    return {"count": 0, "bytes": 0, "skipped": {}, "completed": False, "timed_out": False}


def reclaim_skipped(reason, *, timed_out=False):
    # A lost reply may have removed something. Unknown must not read as zero reclaimed.
    return {
        "count": None,
        "bytes": None,
        "skipped": {reason: 1},
        "completed": False,
        "timed_out": timed_out,
    }


def docker_request(info, endpoint, deadline, method="POST"):
    timeout = deadline - time.monotonic()
    if timeout <= 0:
        raise subprocess.TimeoutExpired(endpoint, 0)
    return privileged.run(
        ["/usr/bin/setpriv", f"--reuid={info['uid']}", f"--regid={info['gid']}",
         "--clear-groups", "--", "/usr/bin/curl", "--disable", "--silent", "--show-error",
         "--fail", "--globoff", "--noproxy", "*", "--max-time", str(timeout),
         "--unix-socket", f"/run/user/{info['uid']}/docker.sock", "--request", method,
         "http://localhost/" + endpoint],
        env=role_environment(info), timeout=timeout,
    )


def reclaim_docker(info, deadline, *, purge_all=False):
    """The daemon's prune API gives exact byte counts without parsing CLI prose.

    Stop running containers first; active/expiring roles never prune volumes, networks or
    `all` images/cache, whereas an already-retired role purges unused images, cache and
    volumes too. A request that times out can still be in flight until the slice is
    stopped below.
    """
    stop_failed = False
    # The replies come from the role's own daemon, so they are read with strict_json.
    # Whatever one holds, a reply that is not the documented shape counts as an error
    # here and never skips the slice stop; so does a call that fails or cannot start.
    try:
        containers = strict_json.json_value(
            docker_request(info, "containers/json", deadline, "GET").stdout
        )
        if not isinstance(containers, list):
            raise ValueError("Invalid container list")
    except (ValueError, OSError, subprocess.SubprocessError):
        containers, stop_failed = [], True
    for container in containers:
        try:
            container_id = strict_json.text(container, "Id")
            if container_id is None or not re.fullmatch(r"[0-9a-f]{64}", container_id):
                raise ValueError("Invalid container ID")
            docker_request(info, f"containers/{container_id}/stop?t=2", deadline)
        except (ValueError, OSError, subprocess.SubprocessError):
            stop_failed = True
    prunes = [
        ("docker_containers", "containers/prune", "ContainersDeleted"),
        (
            "docker_image_deletion_records",
            "images/prune?filters="
            + quote('{"dangling":["false"]}' if purge_all else '{"dangling":["true"]}'),
            "ImagesDeleted",
        ),
        (
            "docker_build_cache",
            "build/prune?all=true" if purge_all else "build/prune?all=false",
            "CachesDeleted",
        ),
    ]
    if purge_all:
        prunes.append(
            (
                "docker_volumes",
                "volumes/prune?filters=" + quote('{"all":["true"]}'),
                "VolumesDeleted",
            )
        )
    categories = {}
    for category, endpoint, field in prunes:
        timeout = deadline - time.monotonic()
        if timeout <= 0:
            categories[category] = reclaim_skipped("deadline", timed_out=True)
            continue
        try:
            result = docker_request(info, endpoint, deadline)
            report = strict_json.json_value(result.stdout)
            if not isinstance(report, dict) or field not in report:
                raise ValueError("Invalid prune report")
            removed = report[field] or []  # The daemon's null for none.
            size = strict_json.integer(report, "SpaceReclaimed", MAX_RECLAIMED_BYTES)
            if not isinstance(removed, list) or size is None:
                raise ValueError("Invalid prune counters")
            categories[category] = {
                **reclaim_counts(),
                "count": len(removed),
                "bytes": size,
                "completed": True,
            }
        except subprocess.TimeoutExpired:
            categories[category] = reclaim_skipped("deadline", timed_out=True)
        except subprocess.CalledProcessError as exc:
            categories[category] = reclaim_skipped(
                "deadline" if exc.returncode == 28 else (
                    "docker_unavailable" if exc.returncode == 7 else "docker_error"),
                timed_out=exc.returncode == 28,
            )
        except (ValueError, OSError):  # A reply off its shape, or curl could not start.
            categories[category] = reclaim_skipped("docker_error")
    if stop_failed:
        categories["docker_containers"]["skipped"]["stop_failed"] = 1
        categories["docker_containers"]["completed"] = False
    return categories


def _clear_tree_fd(
    parent,
    name,
    device,
    *,
    check_deadline=lambda: None,
    on_unlink=lambda _entry: None,
    on_rmdir=lambda: None,
    mount_error=lambda: OSError("mount"),
):
    """Iteratively remove ``name`` under ``parent`` without following links or mounts."""
    check_deadline()
    entry = os.stat(name, dir_fd=parent, follow_symlinks=False)
    if entry.st_dev != device:
        raise mount_error()
    if not stat.S_ISDIR(entry.st_mode):
        os.unlink(name, dir_fd=parent)
        on_unlink(entry)
        return

    def open_directory(dir_parent, dir_name):
        fd = os.open(dir_name, DIRECTORY_FLAGS, dir_fd=dir_parent)
        try:
            return dir_name, fd, os.scandir(fd)
        except BaseException:
            os.close(fd)
            raise

    stack = [open_directory(parent, name)]
    promoted = False
    try:
        while stack:
            check_deadline()
            current, fd, children = stack[-1]
            child = next(children, None)
            if child is None:
                if len(stack) == 1 and promoted:
                    # Directory iteration need not see names added during this pass.
                    children.close()
                    stack[-1] = current, fd, os.scandir(fd)
                    promoted = False
                    continue
                children.close()
                os.close(fd)
                stack.pop()
                os.rmdir(current, dir_fd=stack[-1][1] if stack else parent)
                on_rmdir()
                continue
            entry = os.stat(child.name, dir_fd=fd, follow_symlinks=False)
            if entry.st_dev != device:
                raise mount_error()
            if not stat.S_ISDIR(entry.st_mode):
                os.unlink(child.name, dir_fd=fd)
                on_unlink(entry)
            elif len(stack) < SCRATCH_MAX_DEPTH:
                stack.append(open_directory(fd, child.name))
            else:
                # No writers remain. Lift the subtree within the root so even an
                # interrupted attempt reduces depth, without opening more fds.
                root_fd = stack[0][1]
                while True:
                    check_deadline()
                    fresh = ".firm-reclaim-" + os.urandom(16).hex()
                    try:
                        os.stat(fresh, dir_fd=root_fd, follow_symlinks=False)
                    except FileNotFoundError:
                        break
                os.rename(child.name, fresh, src_dir_fd=fd, dst_dir_fd=root_fd)
                promoted = True
    finally:
        for _, fd, children in reversed(stack):
            children.close()
            os.close(fd)


def reclaim_scratch(info, deadline, *, entire_home=False, target="scratch", recreate=True):
    """Wipe scratch, or an explicitly selected whole tree, without links or mounts.

    The slice is empty. Root can remove files a container wrote with subordinate IDs;
    descriptor-relative traversal keeps that authority inside the named category.
    Stateless cleanup selects the entire home or per-role run root, then verifies
    emptiness before reuse. When ``recreate`` is true, the directory is recreated as the
    execution account; retired cleanup clears ``work`` and ``.firm`` without recreating.
    """
    if not entire_home and target not in {"scratch", "work", ".firm"}:
        raise ValueError("Invalid reclaim target")
    counts = reclaim_counts()
    home = Path(info["home"])
    parent = home.parent if entire_home else home
    name = home.name if entire_home else target

    def check_deadline():
        if time.monotonic() >= deadline:
            counts["timed_out"] = True
            raise TimeoutError

    def on_unlink(entry):
        # Unlinking a hard link does not reclaim its other names' bytes.
        if entry.st_nlink == 1:
            counts["bytes"] += entry.st_size
        counts["count"] += 1

    def on_rmdir():
        counts["count"] += 1

    try:
        # st_dev alone misses bind mounts on the same filesystem.
        mounts = mount_points()
        fd = os.open(parent, DIRECTORY_FLAGS)
        try:
            scratch = parent / name
            for mount in mounts:
                check_deadline()
                path = Path(mount)
                if path == home or path == scratch or scratch in path.parents:
                    counts["skipped"]["mount"] = 1
                    return counts
            try:
                _clear_tree_fd(
                    fd,
                    name,
                    os.fstat(fd).st_dev,
                    check_deadline=check_deadline,
                    on_unlink=on_unlink,
                    on_rmdir=on_rmdir,
                )
            except FileNotFoundError:
                pass
            if recreate:
                os.mkdir(name, mode=0o700, dir_fd=fd)
                child = os.open(name, DIRECTORY_FLAGS, dir_fd=fd)
                try:
                    privileged.chown(child, info["uid"], info["gid"])
                finally:
                    os.close(child)
        finally:
            os.close(fd)
        counts["completed"] = True
    except TimeoutError:
        counts["skipped"]["deadline"] = 1
    except OSError as exc:
        counts["skipped"][f"errno:{exc.errno}"] = 1
    return counts


def scratch_worker(info, deadline, *, entire_home=False, target="scratch", recreate=True):
    worker_deadline = deadline - SCRATCH_REPORT_MARGIN
    timeout = worker_deadline - time.monotonic()
    if timeout <= 0:
        return reclaim_skipped("deadline", timed_out=True)
    try:
        return privileged.reclaim_worker(
            {
                "info": info,
                "deadline": worker_deadline - 0.1,
                "entire_home": entire_home,
                "target": target,
                "recreate": recreate,
            },
            timeout,
        )
    except subprocess.TimeoutExpired:
        return reclaim_skipped("deadline", timed_out=True)
    except (OSError, ValueError, subprocess.CalledProcessError):
        return reclaim_skipped("worker_failed")


def storage_unknown(reason, *, timed_out=False):
    return {"bytes": None, "completed": False, "timed_out": timed_out, "skipped": {reason: 1}}


def storage(role_id=None):
    """Estimate retained storage without execution locks, within one request budget."""
    deadline = time.monotonic() + STORAGE_TIMEOUT
    roles = database()["roles"]
    if role_id is not None:
        identifier(role_id)
        roles = {role_id: roles[role_id]} if role_id in roles else {}
    result = {}
    for role, info in sorted(roles.items()):
        if "uid" not in info:
            continue
        row = {"retired": bool(info.get("retired"))}
        for category, relative in (
            ("scratch", "scratch"),
            ("docker", ".local/share/docker"),
            ("work", "work"),
            ("firm", ".firm"),
        ):
            remaining = deadline - time.monotonic()
            row[category] = storage_unknown("deadline", timed_out=True)
            if remaining <= 0:
                continue
            try:
                # du measures the directory this descriptor pinned, not whatever a
                # role-writable path names by the time du resolves it.
                fd = _open_relative_dir(info["home"], relative.split("/"), same_device=True)
                try:
                    measured = privileged.run(
                        ["du", "-s", "-x", "-B1", f"/proc/self/fd/{fd}/."],
                        timeout=remaining, check=False, pass_fds=(fd,),
                    )
                finally:
                    os.close(fd)
                total = int(measured.stdout.split()[0])
                row[category] = {"bytes": total, "completed": measured.returncode == 0,
                                 "timed_out": False,
                                 "skipped": {} if measured.returncode == 0 else {"du_error": 1}}
            except FileNotFoundError:
                row[category] = {"bytes": 0, "completed": True, "timed_out": False, "skipped": {}}
            except subprocess.TimeoutExpired:
                pass
            except (OSError, ValueError, IndexError):
                row[category] = storage_unknown("du_error")
        result[role] = row
    return {"roles": result}


def settle(info, *, reclaim=None, purge=False):
    """Stop everything of the role and confirm its slice is empty.

    The daemon stop may fail; the slice stop is what kills the containers. A slice
    still holding processes after the timeout leaves the run unresolved.
    """
    purge_retired = bool(purge) and bool(info.get("retired")) and not info.get("stateless")
    if reclaim is not None:
        reclaim["categories"] = reclaim_docker(
            info, time.monotonic() + DOCKER_PRUNE_BUDGET, purge_all=purge_retired
        )
        reclaim["categories"]["scratch"] = reclaim_skipped("slice_not_empty")
        if purge_retired:
            reclaim["categories"]["work"] = reclaim_skipped("slice_not_empty")
            reclaim["categories"]["firm"] = reclaim_skipped("slice_not_empty")
    deadline = time.monotonic() + SETTLE_TIMEOUT
    if not info.get("stateless"):
        try:
            privileged.run(
                user_systemctl(info, "stop", "docker.service"),
                check=False,
                timeout=max(0.001, min(2, deadline - time.monotonic())),
            )
        except (OSError, subprocess.TimeoutExpired):
            pass  # A daemon failure never skips the slice stop or its verification.
    timeout = deadline - time.monotonic()
    if timeout <= 0:
        raise Unsettled("Role slice stop deadline expired")
    try:
        # Wait for the stop job itself; queued or failed stops do not authorize cleanup.
        privileged.run(["systemctl", "stop", slice_unit(info["uid"])], timeout=timeout)
    except (OSError, subprocess.SubprocessError) as exc:
        raise Unsettled("Role slice stop did not complete") from exc
    while time.monotonic() < deadline:
        if slice_empty(info["uid"]):
            if reclaim is not None:
                reclaim["categories"]["scratch"] = scratch_worker(
                    info, time.monotonic() + DISPOSE_SCRATCH_TIMEOUT
                )
                if purge_retired:
                    reclaim["categories"]["work"] = scratch_worker(
                        info,
                        time.monotonic() + DISPOSE_SCRATCH_TIMEOUT,
                        target="work",
                        recreate=False,
                    )
                    reclaim["categories"]["firm"] = scratch_worker(
                        info,
                        time.monotonic() + DISPOSE_SCRATCH_TIMEOUT,
                        target=".firm",
                        recreate=False,
                    )
            return
        time.sleep(min(0.05, max(0, deadline - time.monotonic())))
    raise Unsettled("Role slice emptiness could not be confirmed")


def install_docker(info):
    """Rootless Docker for the account; the unit is never enabled and nothing lingers."""
    privileged.run(["systemctl", "start", f"user@{info['uid']}.service"])
    privileged.run(
        role_scope(info, ["dockerd-rootless-setuptool.sh", "install"]), env=role_environment(info)
    )
    privileged.run(user_systemctl(info, "disable", "docker.service"))
    settle(info)
    # The installer does not fsync its user unit. Commit its files before recording
    # the role: a later emergency power-off must not leave an empty (masked) unit.
    privileged.run(["sync", "-f", info["home"]])


def provision(role, *, stateless=False):
    identifier(role)
    data = database()
    existing = data["roles"].get(role)
    if existing is not None:
        if bool(existing.get("stateless")) != stateless:
            raise Refused("A role's execution profile cannot change")
        if existing.get("retired"):
            raise Refused("Retired role IDs cannot be reused; use a new role ID")
        if existing.get("retiring"):
            raise Refused("Role retirement must finish before further use")
        return existing
    pending = data.get("pending")
    if pending is not None and pending["role_id"] != role:
        raise Refused("Finish provisioning the pending role first")
    if pending is not None and bool(pending.get("stateless")) != stateless:
        raise Refused("Pending role execution profile cannot change")
    if pending is None:
        used = {item.get("uid") for item in data["roles"].values()}
        account, uid = allocate_identity(
            role,
            account_prefix=ACCOUNT_PREFIX,
            uid_start=UID_START,
            uid_count=UID_COUNT,
            used_uids=used,
        )
        # Persist intent first: an interrupted creation can only finish for this role,
        # and its UID and subordinate range stay reserved with the retired ones.
        pending = {"role_id": role, "account": account, "uid": uid, "index": data["next"]}
        if stateless:
            pending["stateless"] = True
        data["pending"] = pending
        save(STATE / "firm.json", data)
    account, uid, index = pending["account"], pending["uid"], pending["index"]
    home = HOMES / account
    entry = privileged.lookup(name=account)
    if entry is None:
        if privileged.lookup(uid=uid) is not None:
            raise Refused("Reserved role UID is occupied by an unrelated account")
        privileged.run(["groupadd", "-g", str(uid), account])
        privileged.run(
            [
                "useradd",
                *USERADD_NO_SUBIDS,
                "-M",
                "-d",
                str(home),
                "-s",
                "/bin/bash",
                "-u",
                str(uid),
                "-g",
                str(uid),
                account,
            ]
        )
        entry = privileged.lookup(name=account)
        if entry is None:
            raise RuntimeError(f"Created role account is not visible: {account}")
    if entry.pw_uid != uid or entry.pw_dir != str(home):
        raise Refused("Reserved role account name is occupied by an unrelated account")
    gid = entry.pw_gid
    managed_directory(home, uid, gid, 0o700)
    for name in ("scratch", "work", "drive"):
        managed_directory(home / name, uid, gid, 0o700)
    if not stateless:
        link_shared_browsers({"home": str(home), "uid": uid, "gid": gid})
    info = {
        "role_id": role,
        "account": account,
        "uid": uid,
        "gid": gid,
        "index": index,
        "slice": slice_unit(uid),
        "home": str(home),
        "drive": str(home / "drive"),
        "state": str(RUN_ROOT / role / "state"),
        "credentials": str(RUN_ROOT / role / "credentials"),
    }
    if stateless:
        info["stateless"] = True
        info["sessions"] = str(RUN_ROOT / role / "state" / "sessions")
    else:
        managed_directory(SESSIONS, 0, 0, 0o711)
        managed_directory(SESSIONS / role, uid, gid, 0o700)
        info["sessions"] = str(SESSIONS / role)
        info["subordinate"] = subordinate_range(account, index)
        # The account's TMPDIR (role_environment) exists from creation, so every command run
        # as the role, the Docker installer below included, has it; each run re-heals it.
        prepare_role_tmpdir(info)
    write_units(role, uid)
    privileged.run(["systemctl", "daemon-reload"])
    if not stateless:
        install_docker(info)
    data = database()
    data["roles"][role] = info
    data["next"] = index + 1
    data.pop("pending", None)
    save(STATE / "firm.json", data)
    return info


# ---- runs ------------------------------------------------------------------------------


def request_fingerprint(request):
    value = {
        "role_id": request["role_id"],
        "argv": request["argv"],
        "env": request.get("env", {}),
        "stdin": request.get("stdin", ""),
        "organization": request.get("organization"),
        "drive": request.get("drive"),
        "secrets": request.get("secrets", {}),
        "secret_env": request.get("secret_env", {}),
        "clean_up": request.get("clean_up", False),
        "stateless": request.get("stateless", False),
    }
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def supervisor_identity(pid, run_id):
    """Whether ``pid`` is root running exactly this run's supervisor with the guest's Python.

    A role can name its own process anything; it cannot run as root or make its
    executable the system interpreter's inode.
    """
    try:
        result = privileged.run(["ps", "-p", str(pid), "-o", "uid=,args="], check=False)
    except OSError:
        return False
    if result.returncode != 0:
        return False
    uid, _, command = result.stdout.strip().partition(" ")
    if uid != "0" or command.strip() != f"{PYTHON} -I {CONTROLLER} --supervise {run_id}":
        return False
    try:
        executable = (PROC / str(pid) / "exe").stat()
        interpreter = Path(PYTHON).stat()
    except OSError:
        return False
    return (executable.st_dev, executable.st_ino) == (interpreter.st_dev, interpreter.st_ino)


def status(run_id):
    path = known_run(run_id)
    record = json.loads((path / "record.json").read_text())
    # A cheap stat, not a read: the dispatcher uses this to skip re-fetching a log
    # that has not grown, so it must be honest even before the log file exists.
    try:
        log_bytes = (path / "log").stat().st_size
    except FileNotFoundError:
        log_bytes = 0
    result = path / "exit.json"
    if result.exists():
        finished = {
            **record,
            **json.loads(result.read_text()),
            "running": False,
            "log_bytes": log_bytes,
        }
        if finished.get("cleanup_error"):
            finished.update({"status": "unresolved", "unresolved": True})
        return finished
    if record["boot"] != boot():
        # Processes and /run/firm are gone; a stateless home still needs erasure.
        for name in ("request.json", "stdin"):
            (path / name).unlink(missing_ok=True)
        settlement = read_settlement(path)
        return {
            **record,
            "running": False,
            "exit_code": 125,
            "status": "unresolved" if record.get("stateless") else "interrupted",
            "interrupted": True,
            "unresolved": bool(record.get("stateless")),
            "log_bytes": log_bytes,
            "usage": settlement.get("usage"),
        }
    supervisor = record.get("supervisor")
    if supervisor and supervisor_identity(supervisor, run_id):
        try:
            os.kill(supervisor, 0)
        except (ProcessLookupError, PermissionError):
            return {
                **record,
                "running": False,
                "exit_code": 125,
                "status": "unresolved",
                "unresolved": True,
                "error": "Supervisor disappeared before exit journal was written",
                "log_bytes": log_bytes,
            }
        return {
            **record,
            "running": True,
            "status": "running",
            "unresolved": False,
            "log_bytes": log_bytes,
        }
    return {
        **record,
        "running": False,
        "exit_code": 125,
        "status": "unresolved",
        "unresolved": True,
        "error": "Supervisor identity could not be verified",
        "log_bytes": log_bytes,
    }


def runs():
    directory = STATE / "runs"
    return [status(p.name) for p in directory.iterdir()] if directory.exists() else []


def validate_secrets(request):
    secrets = request.get("secrets", {})
    mapping = request.get("secret_env", {})
    if not isinstance(secrets, dict) or not isinstance(mapping, dict):
        raise ValueError("Invalid secret transport")
    decoded = {}
    for name, value in secrets.items():
        identifier(name)
        try:
            decoded[name] = base64.b64decode(value, validate=True)
        except (ValueError, TypeError) as exc:
            raise ValueError("Invalid secret encoding") from exc
    for variable, name in mapping.items():
        if (
            not isinstance(variable, str)
            or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", variable)
            or not isinstance(name, str)
            or name not in decoded
        ):
            raise ValueError("Invalid secret environment mapping")
        try:
            value = decoded[name].decode()
        except UnicodeDecodeError as exc:
            raise ValueError("Secret environment values must be text") from exc
        if "\0" in value:
            raise ValueError("Secret environment values must not contain NUL bytes")
    return decoded


def validate_drive(request):
    drive = request.get("drive")
    if drive is None:
        return None
    if (
        not isinstance(drive, dict)
        or set(drive) != {"user", "password", "port", "share"}
        or not all(
            isinstance(drive[key], str) and drive[key] and not set(drive[key]) & set("\0\n/@:,")
            for key in ("user", "password", "share")
        )
        or type(drive["port"]) is not int
        or not 1 <= drive["port"] <= 65535
    ):
        raise ValueError("Invalid drive credentials")
    return drive


HEALED_DIRECTORIES = ("scratch", "work", "drive")


def heal_role_directory(info, name):
    """Make ``~/<name>`` a real directory of the account again, keeping its contents.

    The role could replace it while it ran, even during disposal through its own user
    units; the account later enters ``work`` and root mounts over ``drive``. Caller
    holds the global lock and has verified that the role slice is empty.
    """
    if name not in HEALED_DIRECTORIES:
        raise ValueError("Unknown role directory")
    home = _open_relative_dir(info["home"], ())
    action = None
    try:
        try:
            entry = os.stat(name, dir_fd=home, follow_symlinks=False)
        except FileNotFoundError:
            entry = None
        if entry is not None:
            if not stat.S_ISDIR(entry.st_mode):
                os.unlink(name, dir_fd=home)
                action = "replaced_non_directory"
            elif entry.st_dev == os.fstat(home).st_dev:
                fd = os.open(name, DIRECTORY_FLAGS, dir_fd=home)
                try:
                    if privileged.owner(fd) != info["uid"]:
                        privileged.chown(fd, info["uid"], info["gid"])
                        os.fchmod(fd, 0o700)
                        action = "reowned_directory"
                finally:
                    os.close(fd)
            else:
                return  # A drive left mounted; mount_drive unmounts and checks it again.
        managed_directory(Path(info["home"]) / name, info["uid"], info["gid"], 0o700)
    finally:
        os.close(home)
    if action:
        label = name.capitalize()
        print(f"{label} repaired for {info['role_id']}: {action}", file=sys.stderr)


def prepare_role_tmpdir(info):
    """Ensure ``~/scratch/.tmp`` is a 0700 directory owned by the role."""
    scratch = _open_relative_dir(info["home"], ("scratch",), same_device=True)
    try:
        try:
            entry = os.stat(".tmp", dir_fd=scratch, follow_symlinks=False)
        except FileNotFoundError:
            entry = None
        if entry is not None and not stat.S_ISDIR(entry.st_mode):
            os.unlink(".tmp", dir_fd=scratch)
        try:
            os.mkdir(".tmp", 0o700, dir_fd=scratch)
        except FileExistsError:
            pass
        fd = os.open(".tmp", DIRECTORY_FLAGS, dir_fd=scratch)
        try:
            if privileged.owner(fd) != info["uid"]:
                privileged.chown(fd, info["uid"], info["gid"])
            os.fchmod(fd, 0o700)
        finally:
            os.close(fd)
    finally:
        os.close(scratch)


def prepare_run_state(info):
    """Fresh tmpfs state and credentials directories owned by the account."""
    clean_run_state(info)
    # Scratch must exist with the role's ownership before launch.
    managed_directory(Path(info["home"]) / "scratch", info["uid"], info["gid"], 0o700)
    role_root = RUN_ROOT / info["role_id"]
    managed_directory(RUN_ROOT, 0, 0, 0o755)
    managed_directory(role_root, 0, 0, 0o711)
    for name in ("state", "credentials"):
        managed_directory(role_root / name, info["uid"], info["gid"], 0o700)
    if info.get("stateless"):
        managed_directory(role_root / "state" / "sessions", info["uid"], info["gid"], 0o700)
    else:
        prepare_role_tmpdir(info)
        managed_directory(SESSIONS, 0, 0, 0o711)
        managed_directory(SESSIONS / info["role_id"], info["uid"], info["gid"], 0o700)


def clean_run_state(info):
    role_root = RUN_ROOT / info["role_id"]
    if info.get("stateless"):
        if not slice_empty(info["uid"]):
            raise Unsettled("Stateless slot still has processes")
        if not os.path.lexists(role_root):
            return
        result = scratch_worker(
            {**info, "home": str(role_root)},
            time.monotonic() + DISPOSE_SCRATCH_TIMEOUT, entire_home=True,
        )
        if not result["completed"] or result["skipped"]:
            raise Unsettled("Stateless slot run-state cleanup could not be confirmed")
        os.rmdir(role_root)  # Fails closed if the bounded worker left anything behind.
        return
    if role_root.is_symlink():
        raise RuntimeError("Run state root must not be a symlink")
    if role_root.is_dir():
        shutil.rmtree(role_root)


def clean_stateless_home(info):
    """An empty slice plus successful whole-home wipe is the reuse barrier.

    The stateless service's private tmp/shm namespaces vanish with its processes;
    no persistent location outside this home and run state is writable.
    """
    if not info.get("stateless"):
        return
    if not slice_empty(info["uid"]):
        raise Unsettled("Stateless slot still has processes")
    result = scratch_worker(
        info, time.monotonic() + DISPOSE_SCRATCH_TIMEOUT, entire_home=True,
    )
    if not result["completed"] or result["skipped"]:
        raise Unsettled("Stateless slot home cleanup could not be confirmed")
    home = os.open(info["home"], DIRECTORY_FLAGS)
    try:
        if os.listdir(home) or privileged.owner(home) != info["uid"]:
            raise Unsettled("Stateless slot home is not empty and owned by its account")
    finally:
        os.close(home)


def publish_run(directory, record, request):
    """Publish complete private launch intent atomically, before any supervisor starts."""
    directory.parent.mkdir(mode=0o700, exist_ok=True)
    # main() serializes controller requests. Keep unpublished journals outside
    # runs(), including after SIGKILL when Python cleanup cannot execute.
    staging = STATE / "launch-staging"
    if staging.exists():
        shutil.rmtree(staging)
    staging.mkdir(mode=0o700)
    (staging / "lock").touch(mode=0o600)
    try:
        save(staging / "record.json", record)
        save(staging / "request.json", request)
        descriptor = os.open(staging, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        # Publish only after both journal files are durable. A crash before this
        # rename leaves private staging that can be swept without an incomplete
        # run visible to retry logic.
        os.rename(staging, directory)
        descriptor = os.open(directory.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise


def start(request):
    role, run_id = identifier(request["role_id"]), identifier(request["run_id"])
    argv = request["argv"]
    if (
        not isinstance(argv, list)
        or not argv
        or not all(isinstance(a, str) and "\0" not in a for a in argv)
    ):
        raise ValueError("Invalid command")
    environment = request.get("env", {})
    if not isinstance(environment, dict) or not all(
        isinstance(k, str)
        and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", k)
        and isinstance(v, str)
        and "\0" not in v
        for k, v in environment.items()
    ):
        raise ValueError("Invalid environment")
    validate_secrets(request)
    stateless = request.get("stateless", False)
    if type(stateless) is not bool:
        raise ValueError("stateless must be a boolean")
    if stateless and (request.get("organization") is not None or request.get("drive") is not None):
        raise ValueError("Stateless runs cannot receive organization or drive authority")
    if request.get("organization") is not None:
        role_address(request["organization"])  # The run's working directory is built from it.
    if validate_drive(request) is not None and request.get("organization") is None:
        raise ValueError("A drive requires an organization address")
    try:
        base64.b64decode(request.get("stdin", ""), validate=True)
    except (ValueError, TypeError) as exc:
        raise ValueError("Invalid stdin encoding") from exc
    fingerprint = request_fingerprint(request)
    directory = run_path(run_id)
    if directory.exists():
        try:
            record = json.loads((directory / "record.json").read_text())
        except (OSError, ValueError, KeyError) as exc:
            raise Refused(
                "Existing run journal is incomplete; reconcile it before reuse"
            ) from exc
        if record.get("fingerprint") != fingerprint or record.get("role_id") != role:
            raise Refused(f"Run ID {run_id} already exists for a different request")
        return status(run_id)
    info = provision(role, stateless=stateless)
    for existing in runs():
        if existing["role_id"] != role:
            continue
        if existing.get("running") or existing.get("unresolved"):
            raise Refused(f"Role already has an active or unresolved run: {existing['run_id']}")
    record = {
        "role_id": role,
        "run_id": run_id,
        "account": info["account"],
        "uid": info["uid"],
        "boot": boot(),
        "started": time.time(),
        "fingerprint": fingerprint,
        "phase": "launching",
    }
    if stateless:
        # Even a pre-launch cleanup failure must retain a visible reservation.
        # Replay returns this run; only stop/reconciliation may resolve it.
        record["stateless"] = True
        publish_run(directory, record, request)
    try:
        cleanup = dispose_account(info) if request.get("clean_up") and not stateless else None
        if cleanup is None:
            settle(info)
        elif any(not c["completed"] or c["skipped"] for c in cleanup["categories"].values()):
            print(f"Incomplete launch cleanup for {role}: {json.dumps(cleanup)}", file=sys.stderr)
        clean_stateless_home(info)
        if stateless:
            for name in ("work", "drive", ".runtime"):
                managed_directory(Path(info["home"]) / name, info["uid"], info["gid"], 0o700)
        # After disposal too: the role's own units ran during it.
        for name in HEALED_DIRECTORIES:
            heal_role_directory(info, name)
        prepare_run_state(info)
    except Exception as exc:
        if stateless:
            for name in ("request.json", "stdin"):
                (directory / name).unlink(missing_ok=True)
            save(directory / "exit.json", {
                "exit_code": 125, "ended": time.time(), "status": "unresolved",
                "unresolved": True, "error": type(exc).__name__,
                "cleanup_error": "Stateless slot preparation did not complete",
            })
        raise
    if not stateless:
        record["started"] = time.time()
        if cleanup is not None:
            record["cleanup"] = cleanup
        publish_run(directory, record, request)
    try:
        # The supervisor uses the same lock before it publishes its PID.  The
        # parent therefore cannot overwrite its phase/PID journal update.
        with run_lock(run_id):
            process = privileged.spawn(
                [PYTHON, "-I", CONTROLLER, "--supervise", run_id],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            record["supervisor"] = process.pid
            save(directory / "record.json", record)
    except Exception as exc:
        record.update({"phase": "launch_failed", "error": type(exc).__name__})
        save(directory / "record.json", record)
        for name in ("request.json", "stdin"):
            (directory / name).unlink(missing_ok=True)
        clean_run_state(info)
        clean_stateless_home(info)
        save(
            directory / "exit.json",
            {
                "exit_code": 125,
                "ended": time.time(),
                "status": "launch_failed",
                "unresolved": False,
            },
        )
        raise RuntimeError(f"Supervisor launch failed for run {run_id}") from exc
    return record


class LaunchError(RuntimeError):
    """A run that never started: the drive mount or the role's services failed."""


def mount_drive(info, drive):
    """Mount the shared trees at the role's drive, as root, owned by the account.

    The password travels in the mount helper's environment, never on a command line;
    on the guest disk only the launch journal holds it, until the child starts.
    mount.cifs resolves the mount point as root, so it must be the account's own real
    directory, and no role process may be left to replace it.
    """
    unmount_drive(info)
    if not slice_empty(info["uid"]):
        raise LaunchError("Shared drive mount refused: the role still has processes")
    try:
        point = _open_relative_dir(info["home"], ("drive",), same_device=True)
        try:
            if privileged.owner(point) != info["uid"]:
                raise OSError("Drive is not the account's directory")
        finally:
            os.close(point)
    except (OSError, ValueError) as exc:
        raise LaunchError(f"Shared drive mount refused: {exc}") from exc
    options = f"uid={info['uid']},gid={info['gid']},{CIFS_OPTIONS}"
    argv = [
        "mount.cifs",
        f"//127.0.0.1/{drive['share']}",
        info["drive"],
        "-o",
        options,
    ]
    environment = {
        "PATH": "/usr/sbin:/usr/bin:/sbin:/bin",
        "USER": drive["user"],
        "PASSWD": drive["password"],
    }
    result = privileged.run(argv, env=environment, check=False, timeout=120)
    if result.returncode or not privileged.mounted(info["drive"]):
        detail = (result.stderr or result.stdout or "").replace(drive["password"], "***")
        detail = detail.strip().splitlines()
        raise LaunchError(
            f"Shared drive mount failed ({result.returncode}): {detail[-1] if detail else ''}"
        )


def unmount_drive(info):
    """Best effort as root; the slice is already empty.

    Only a mount the kernel lists at exactly the drive, on a real directory: umount
    resolves its argument as root, and a substituted link would name another mount.
    """
    if not privileged.mounted(info["drive"]):
        return
    if not stat.S_ISDIR(os.lstat(info["drive"]).st_mode):
        raise Unsettled("The role's drive mount point is not a directory")
    privileged.run(["umount", "-f", info["drive"]], check=False)


def create_credentials(info, files):
    """Create-only 0600 files as the account, anchored under its credentials directory.

    Opening under the account's UID means even a substituted path can never trick the
    controller into writing a root file.
    """
    with privileged.as_user(info):
        parent = os.open(info["credentials"], DIRECTORY_FLAGS)
        try:
            for name, value in files.items():
                fd = os.open(
                    name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=parent
                )
                with os.fdopen(fd, "wb") as stream:
                    stream.write(value)
        finally:
            os.close(parent)


def stage_secrets(info, request):
    decoded = validate_secrets(request)
    # No role process exists yet.
    create_credentials(info, decoded)
    return {
        variable: decoded[name].decode() for variable, name in request.get("secret_env", {}).items()
    }


def write_credential(info, request):
    """One more credential for the role's active run, such as a Mac lease key."""
    name = identifier(request["name"])
    try:
        data = base64.b64decode(request["data"], validate=True)
    except (ValueError, TypeError) as exc:
        raise ValueError("Invalid credential encoding") from exc
    if len(data) > LIMIT:
        raise ValueError("Credential exceeds its size limit")
    try:
        create_credentials(info, {name: data})
    except FileNotFoundError as exc:
        raise Refused("The role has no active run to hold the credential") from exc
    return {"path": info["credentials"] + "/" + name}


def supervise(run_id):
    directory = run_path(run_id)
    request = json.loads((directory / "request.json").read_text())
    info = role_record(request["role_id"])
    environment = {
        **role_environment(info),
        **request.get("env", {}),
        "FIRM_CREDENTIALS_DIR": info["credentials"],
        "FIRM_RUN_ID": run_id,
        "FIRM_SESSIONS_DIR": info["sessions"],
        "FIRM_STATE_DIR": info["state"],
    }
    if info.get("stateless"):
        for name in ("DBUS_SESSION_BUS_ADDRESS", "DOCKER_HOST", "DOCKER_CONFIG", "TMPDIR"):
            environment.pop(name, None)
        environment["XDG_RUNTIME_DIR"] = info["home"] + "/.runtime"
    # An organizational run works in its workspace on the drive; anything else
    # stays in its private work directory.
    cwd = f"{info['home']}/work"
    if request.get("drive") is not None:
        cwd = f"{info['drive']}/org/{role_address(request['organization'])}/work"
    process = None
    code = 125
    error = None
    cleanup_error = None
    log_truncated = False
    launch_failed = False
    try:
        with run_lock(run_id):
            if (directory / "stop").exists():
                error = "Stop requested before the role's launch"
            else:
                environment.update(stage_secrets(info, request))
                try:
                    if request.get("drive") is not None:
                        mount_drive(info, request["drive"])
                    if not info.get("stateless"):
                        start_services(info, environment)
                except LaunchError:
                    launch_failed = True
                    raise
                except (OSError, subprocess.CalledProcessError) as exc:
                    launch_failed = True
                    raise LaunchError(f"Role services did not start: {exc}") from exc
                with (directory / "stdin").open("wb") as stream:
                    stream.write(base64.b64decode(request.get("stdin", ""), validate=True))
                record = json.loads((directory / "record.json").read_text())
                record.update({"supervisor": os.getpid(), "phase": "running"})
                save(directory / "record.json", record)
                with (directory / "stdin").open("rb") as source:
                    # systemd-run drops to the account before it execs the command, and
                    # the account enters the working directory itself: root resolves no
                    # path the role or the file server's clients can rewrite.
                    process = privileged.spawn(
                        (stateless_command(info, request, environment, cwd)
                         if info.get("stateless")
                         else role_scope(info, request["argv"], cwd)),
                        env=environment,
                        cwd="/",
                        stdin=source,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.STDOUT,
                        start_new_session=True,
                    )
                # The child holds its input open; the credential-bearing journal goes now.
                for name in ("stdin", "request.json"):
                    (directory / name).unlink(missing_ok=True)
        if process is not None:
            saved = 0
            with (directory / "log").open("wb") as log:
                while chunk := process.stdout.read1(65536):
                    keep = chunk[: max(0, MAX_LOG_BYTES - saved)]
                    log.write(keep)
                    log.flush()
                    saved += len(keep)
                    log_truncated |= len(keep) != len(chunk)
            process.stdout.close()
            code = process.wait()
    except LaunchError as exc:
        error = str(exc)
    except Exception as exc:
        # Exec exceptions can include argv or environment values. Journals are
        # metadata only; the credential-bearing request is removed below.
        error = type(exc).__name__
    finally:
        # Stop takes global lock -> run lock in the same order.  Keep the
        # settlement and exit journal publication together so a concurrent stop
        # cannot observe a half-cleaned run.
        with lock():
            with run_lock(run_id):
                try:
                    settle_run(info, directory)
                    unmount_drive(info)
                    clean_run_state(info)
                    clean_stateless_home(info)
                except Exception as exc:
                    cleanup_error = str(exc)
                settlement = read_settlement(directory)
                for name in ("stdin", "request.json"):
                    (directory / name).unlink(missing_ok=True)
                save(
                    directory / "exit.json",
                    {
                        "exit_code": code,
                        "ended": time.time(),
                        "status": "unresolved"
                        if cleanup_error
                        else "launch_failed"
                        if launch_failed
                        else "exited",
                        "error": error,
                        "cleanup_error": cleanup_error,
                        "unresolved": bool(cleanup_error),
                        "log_truncated": log_truncated,
                        "usage": settlement.get("usage"),
                    },
                )


# ---- guest clock -----------------------------------------------------------------------


def step_clock(request):
    """Set the guest clock to the host's ``host_time`` when the two differ by more than
    ``CLOCK_TOLERANCE`` seconds; the field is removed from the request, so a retried
    launch keeps its fingerprint. ``main`` calls it as the request arrives, before the
    global lock, so the time is only as old as its transport.

    Nothing else keeps this clock right: the guest runs no agent to sync it and reaches
    no time server. While the host sleeps the guest clock stops and then lags, and a
    launch reads credential lifetimes and deadlines against it.
    """
    host_time = request.pop("host_time", None)
    if host_time is None:
        return
    if type(host_time) not in (int, float) or not math.isfinite(host_time) or host_time <= 0:
        raise ValueError("Invalid host time")
    if abs(host_time - time.time()) > CLOCK_TOLERANCE:
        time.clock_settime(time.CLOCK_REALTIME, host_time)


def read_settlement(directory):
    try:
        return json.loads((directory / "settlement.json").read_text())
    except (OSError, ValueError):
        return {}


def settle_run(info, directory):
    """Stop and supervisor share one receipt, so neither loses the other's evidence."""
    (directory / "stop").touch(mode=0o600, exist_ok=True)
    previous = read_settlement(directory)
    if previous and not previous["error"]:
        return previous
    # Stopping the slice removes the cgroup that holds its usage counters.
    receipt = {
        "usage": previous.get("usage") or slice_usage(info["uid"]),
        "error": None,
    }
    try:
        settle(info)
    except Exception as exc:
        receipt["error"] = str(exc)
        raise
    finally:
        save(directory / "settlement.json", receipt)
    return receipt


def stop_run(run_id):
    """Settle the run and return its status; ``Unsettled`` when its processes outlive
    the settlement, which leaves the run as it was."""
    directory = known_run(run_id)
    # Publish intent before taking the per-run lock.  A supervisor that has
    # not spawned its child yet will observe this marker while holding the
    # same lock, and a stop racing a spawn will wait until the spawn is
    # complete before settling it.
    (directory / "stop").touch(mode=0o600, exist_ok=True)
    with run_lock(run_id):
        record = status(run_id)
        if record.get("running") or record.get("unresolved"):
            if record.get("unresolved"):
                # An orphaned pre-launch journal must not retain credential-bearing
                # input while a failed filesystem cleanup keeps the slot quarantined.
                for name in ("request.json", "stdin"):
                    (directory / name).unlink(missing_ok=True)
            info = role_record(record["role_id"])
            settlement = settle_run(info, directory)
            if record.get("unresolved"):
                unmount_drive(info)
                clean_run_state(info)
                clean_stateless_home(info)
                for name in ("request.json", "stdin"):
                    (directory / name).unlink(missing_ok=True)
                save(
                    directory / "exit.json",
                    {
                        "exit_code": record.get("exit_code", 125),
                        "ended": time.time(),
                        "status": "stopped",
                        "unresolved": False,
                        "cleanup_error": None,
                        "usage": settlement["usage"],
                    },
                )
    return status(run_id)


def remove_run(run_id):
    result = status(run_id)
    if result.get("running") or result.get("unresolved"):
        raise Refused("Stop and resolve a run before removing it")
    # Completed supervisors release both locks before another RPC may remove it.
    shutil.rmtree(run_path(run_id))
    return {"removed": run_id}


def retire_role(role_id):
    identifier(role_id)
    data = database()
    if data.get("pending", {}).get("role_id") == role_id:
        # Finish a partially created account so its UID and range stay reserved and
        # its home receives the same retirement treatment.
        provision(role_id)
        data = database()
    info = data["roles"].get(role_id)
    if info is None:
        # A role can be provisioned on the file server before its first run.
        # Reserve its identity without creating an account just to retire it.
        data["roles"][role_id] = {"role_id": role_id, "retired": True}
        save(STATE / "firm.json", data)
        return {"retired": role_id, "private_retained": False}
    if info.get("retired"):
        return {"retired": role_id, "private_retained": "uid" in info}
    if any(
        (run.get("running") or run.get("unresolved")) and run["role_id"] == role_id
        for run in runs()
    ):
        raise Refused("Stop and resolve a role's runs before retirement")
    data["roles"][role_id]["retiring"] = True
    save(STATE / "firm.json", data)
    settle(info)
    unmount_drive(info)
    clean_run_state(info)
    if not info.get("stateless"):
        strip_docker_proxies(info)
    # The home stays; the UID and subordinate range are tombstoned forever.
    data = database()
    data["roles"][role_id]["retired"] = True
    data["roles"][role_id].pop("retiring", None)
    save(STATE / "firm.json", data)
    return {"retired": role_id, "private_retained": True}


def dispose_account(info, *, purge=False):
    """Explicit disposal under the controller global lock."""
    receipt = {}
    if info is not None and info.get("stateless"):
        settle(info)
        clean_run_state(info)
        clean_stateless_home(info)
        return {"categories": {}}
    if info is not None and "uid" in info:
        try:
            deadline = time.monotonic() + DISPOSE_DAEMON_TIMEOUT
            start_services(info, timeout=DISPOSE_DAEMON_TIMEOUT)
            privileged.wait_for_socket(Path(f"/run/user/{info['uid']}/docker.sock"), deadline)
        except (OSError, subprocess.SubprocessError):
            pass  # The prune API reports docker_unavailable; scratch still clears.
        settle(info, reclaim=receipt, purge=purge)
    else:
        receipt["categories"] = {}
    return receipt


def dispose_role(role_id):
    if any(
        (run.get("running") or run.get("unresolved")) and run["role_id"] == role_id
        for run in runs()
    ):
        raise Refused("Stop and resolve a role's runs before disposal")
    return {"disposed": role_id, "reclaim": dispose_account(database()["roles"].get(role_id))}


def purge_role(role_id):
    """Permanently purge a retired role's private home dirs and all unused Docker assets."""
    identifier(role_id)
    if any(
        (run.get("running") or run.get("unresolved")) and run["role_id"] == role_id
        for run in runs()
    ):
        raise Refused("Stop and resolve a role's runs before purging its private data")
    info = database()["roles"].get(role_id)
    if info is None or not info.get("retired"):
        raise Refused("Retire a role before purging its private data")
    return {"purged": role_id, "reclaim": dispose_account(info, purge=True)}


# ---- resource sampling -----------------------------------------------------------------


def meminfo():
    """``/proc/meminfo`` in bytes."""
    values = {}
    try:
        lines = (PROC / "meminfo").read_text().splitlines()
    except OSError:
        return values
    for line in lines:
        name, _, rest = line.partition(":")
        fields = rest.split()
        if fields and fields[0].isdigit():
            values[name] = int(fields[0]) * (1024 if fields[1:2] == ["kB"] else 1)
    return values


def stall_usec(resource, kind):
    """The cumulative pressure stall of one PSI file, in microseconds."""
    try:
        for line in (PROC / "pressure" / resource).read_text().splitlines():
            fields = line.split()
            if fields[:1] == [kind]:
                return next(
                    int(field.partition("=")[2]) for field in fields if field.startswith("total=")
                )
    except (OSError, ValueError, StopIteration):
        return None
    return None


def cpu_usec():
    """Busy CPU time across every core, in microseconds."""
    try:
        fields = (PROC / "stat").read_text().split("\n", 1)[0].split()
        if fields[:1] != ["cpu"]:
            return None
        # user nice system idle iowait irq softirq steal; guest time is already in user.
        values = [int(value) for value in fields[1:9]]
    except (OSError, ValueError, IndexError):
        return None
    if len(values) < 5:
        return None
    return (sum(values) - values[3] - values[4]) * 10_000  # USER_HZ is 100


def disk_usage(path):
    try:
        info = os.statvfs(path)
    except OSError:
        return {"disk_used_bytes": None, "disk_total_bytes": None}
    return {
        "disk_used_bytes": (info.f_blocks - info.f_bfree) * info.f_frsize,
        "disk_total_bytes": info.f_blocks * info.f_frsize,
    }


def sample():
    """VM-wide counters for the host's resource history; cumulative where the kernel allows.

    Read without the global lock, so a sample never waits behind a long provisioning
    call, and never fails the request: an unreadable field is reported as unknown.
    """
    memory = meminfo()
    return {
        "boot": boot(),
        "cpus": os.cpu_count(),
        "memory_total_bytes": memory.get("MemTotal"),
        "memory_available_bytes": memory.get("MemAvailable"),
        "memory_stall_usec": stall_usec("memory", "some"),
        "memory_full_stall_usec": stall_usec("memory", "full"),
        "cpu_stall_usec": stall_usec("cpu", "some"),
        "cpu_usec": cpu_usec(),
        "oom_kills": read_field(PROC / "vmstat", "oom_kill"),
        "swapouts": read_field(PROC / "vmstat", "pswpout"),
        **disk_usage(ROOT_FILESYSTEM),
    }


# ---- the file server -------------------------------------------------------------------


def rename_exclusive(source, destination):
    libc = ctypes.CDLL(None, use_errno=True)
    if sys.platform == "darwin":  # Simulation also runs on a Mac.
        rename, at, flag = libc.renameatx_np, -2, 0x4  # AT_FDCWD, RENAME_EXCL
    else:
        rename, at, flag = libc.renameat2, -100, 1  # AT_FDCWD, RENAME_NOREPLACE
    rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    if rename(at, os.fsencode(source), at, os.fsencode(destination), flag):
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), destination)


def ensure_account(name, uid, *, extra=()):
    """Create a service identity once, refusing a pre-existing UID mismatch."""
    existing = privileged.lookup(name=name)
    if existing is None:
        privileged.run(
            [
                "useradd",
                *USERADD_NO_SUBIDS,
                "-M",
                "-s",
                "/usr/sbin/nologin",
                *(["-u", str(uid)] if uid is not None else []),
                *extra,
                name,
            ]
        )
    elif uid is not None and existing.pw_uid != uid:
        raise Refused(f"Account {name} exists with another UID")


def samba_account(name, uid, password, extra=()):
    ensure_account(name, uid, extra=extra)
    privileged.run(["smbpasswd", "-s", "-a", name], input=f"{password}\n{password}\n")


SMB_SESSION_GRACE = 3.0


def smb_session_pids(name):
    """The smbd processes serving ``name``, from smbstatus's own JSON.

    The listing carries what each role's client announced, so it is read with
    ``strict_json``: a listing off its shape, or one whose duplicate keys could hide a
    session, is no listing.
    """
    result = privileged.run(["smbstatus", "-p", "--json"], check=False)
    try:
        if result.returncode:
            raise ValueError(result.returncode)
        listing = strict_json.json_value(result.stdout)
        sessions = (listing.get("sessions") or {}) if isinstance(listing, dict) else None
        if not isinstance(sessions, dict):
            raise ValueError("Invalid session table")
        pids = set()
        for session in sessions.values():
            if not isinstance(session, dict):
                raise ValueError("Invalid session")
            if strict_json.text(session, "username") == name:
                pid = strict_json.text(strict_json.mapping(session, "server_id"), "pid")
                if pid is None or not re.fullmatch(r"[0-9]{1,10}", pid):
                    raise ValueError("Invalid smbd process")
                pids.add(int(pid))
        return pids
    except ValueError as exc:
        raise RuntimeError("smbstatus did not report the file server's sessions") from exc


def end_smb_sessions(name):
    """Terminate, then kill, every smbd serving ``name``; fail while any remains."""
    for signal_name in ("TERM", "KILL"):
        pids = smb_session_pids(name)
        deadline = time.monotonic() + SMB_SESSION_GRACE
        for pid in pids:
            privileged.run(["kill", "-s", signal_name, str(pid)], check=False)
        while pids and time.monotonic() < deadline:
            time.sleep(0.1)
            pids = smb_session_pids(name)
        if not pids:
            return
    raise Refused(f"File server sessions of {name} survived retirement")


def bind_shared(root):
    """Make ``shared`` its own mount, so a rename into or out of it fails with EXDEV.

    An SMB client then copies the file, and the copy takes the destination's default
    ACLs instead of keeping the entries of the area it came from.
    """
    shared = os.path.join(root, "shared")
    if privileged.mounted(shared):
        return
    if not stat.S_ISDIR(os.lstat(shared).st_mode):
        raise RuntimeError("The shared tree is not a directory")
    privileged.run(["mount", "--bind", shared, shared])


def write_new_file(root, directory, name, data):
    """Create ``name``, or ``<stem>-<n>.<suffix>`` beside it, in an ``org`` directory.

    Nothing is followed as a link and nothing is replaced; only the last directory
    component is created. The file inherits the directory's default ACL entries, as a
    file written over SMB does.
    """
    parts = directory.split("/") if isinstance(directory, str) else []
    if (
        not parts
        or parts[0] != "org"
        or any(part in {"", ".", ".."} for part in parts)
        or not isinstance(name, str)
        or not FILE_NAME.fullmatch(name)
    ):
        raise Refused("Invalid file server write")
    stem, _, suffix = name.rpartition(".")
    fd = os.open(root, DIRECTORY_FLAGS)
    try:
        for index, part in enumerate(parts):
            if index == len(parts) - 1:
                try:
                    os.mkdir(part, 0o770, dir_fd=fd)
                except FileExistsError:
                    pass
            child = os.open(part, DIRECTORY_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child
        for attempt in range(1, 100):
            candidate = name if attempt == 1 else f"{stem}-{attempt}.{suffix}"
            try:
                out = os.open(
                    candidate,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                    0o660,
                    dir_fd=fd,
                )
            except FileExistsError:
                continue
            try:
                with os.fdopen(out, "wb") as stream:
                    stream.write(data)
                    stream.flush()
                    os.fsync(stream.fileno())
            except BaseException:
                os.unlink(candidate, dir_fd=fd)
                raise
            return candidate
        raise Refused("Too many files with the same name")
    finally:
        os.close(fd)


def _purge_workspace_tree(root, work_relative, dir_relative):
    work_parts = relative_parts(work_relative)
    dir_parts = relative_parts(dir_relative)
    if (
        work_parts[0] != "org"
        or work_parts[-1] != "work"
        or len(work_parts) < 3
        or dir_parts != work_parts[:-1]
    ):
        raise Refused("Invalid workspace purge path")
    root_path = Path(root)
    dir_path = root_path.joinpath(*dir_parts)
    work_path = root_path.joinpath(*work_parts)
    for mount in mount_points():
        path = Path(mount)
        if path == dir_path or path == work_path or work_path in path.parents:
            raise Refused("Workspace tree crosses a mount")
    try:
        parent_fd = _open_relative_dir(root, dir_parts, same_device=True)
    except FileNotFoundError:
        return {"purged": False, "removed_directory": False}
    purged = False
    try:
        device = os.fstat(parent_fd).st_dev
        try:
            entry = os.stat("work", dir_fd=parent_fd, follow_symlinks=False)
            if entry.st_dev != device:
                raise Refused("Workspace tree crosses a mount")
            if not stat.S_ISDIR(entry.st_mode):
                raise Refused("Invalid workspace tree")
            _clear_tree_fd(
                parent_fd,
                "work",
                device,
                mount_error=lambda: Refused("Workspace tree crosses a mount"),
            )
            purged = True
        except FileNotFoundError:
            purged = False
    finally:
        os.close(parent_fd)
    removed_directory = False
    try:
        os.rmdir(dir_path)
        removed_directory = True
    except FileNotFoundError:
        removed_directory = True
    except OSError as exc:
        if dir_path.exists():
            raise Refused("Workspace directory is not empty") from exc
        removed_directory = True
    stop_depth = 3 if dir_parts[:2] == ["org", ".retired"] else 2
    for depth in range(len(dir_parts) - 1, stop_depth - 1, -1):
        try:
            os.rmdir(os.path.join(root, *dir_parts[:depth]))
        except OSError:
            break
    return {"purged": purged, "removed_directory": removed_directory}


def file_step(root, item):
    reply, action = {}, item["action"]
    if action == "setup":
        privileged.run(["groupadd", "-f", item["group"]])
        for path in (root, *(os.path.join(root, n) for n in ("org", "shared"))):
            os.makedirs(path, exist_ok=True)
            os.chmod(path, 0o700)
        bind_shared(root)
        samba_account(item["owner"], None, item["owner_password"])
        try:
            changed = SMB_CONF.read_text() != item["smb_conf"]
        except OSError:
            changed = True
        if changed:
            SMB_CONF.parent.mkdir(parents=True, exist_ok=True)
            temporary = SMB_CONF.with_name(SMB_CONF.name + ".new")
            temporary.write_text(item["smb_conf"])
            os.chmod(temporary, 0o644)
            temporary.replace(SMB_CONF)
        privileged.run(["systemctl", "disable", "--now", "nmbd"], check=False)
        privileged.run(["systemctl", "enable", "--now", "smbd"])
        if changed:
            privileged.run(["systemctl", "restart", "smbd"])
        reply = {"configured": changed}
    elif action == "account":
        samba_account(item["account"], item["uid"], item["password"], ("-G", item["group"]))
    elif action == "retire":
        name = item["account"]
        if privileged.lookup(name=name) is None:
            reply = {"absent": True}  # Provisioning never reached this guest.
        else:
            privileged.run(["smbpasswd", "-x", name], check=False)
            privileged.run(["gpasswd", "-d", name, item["group"]], check=False)
            # Without its password a new session cannot start; an open one ends here.
            end_smb_sessions(name)
            trees = [os.path.join(root, n) for n in ("org", "shared")]
            privileged.run(["setfacl", "-R", "-x", f"u:{name},d:u:{name}", *trees])
    elif action == "grants":
        for argv in item["grants"]:
            privileged.run(argv)
    elif action == "provision":
        os.makedirs(root, mode=0o770, exist_ok=True)  # Root's own path, before setup's.
        for relative in item["directories"]:
            make_relative_dirs(root, relative, 0o770)
    elif action == "archive":
        source_parts, destination_parts = (
            relative_parts(item[k]) for k in ("source", "destination")
        )
        source, destination = (
            os.path.join(root, *parts) for parts in (source_parts, destination_parts)
        )

        def is_directory(path):
            try:
                return stat.S_ISDIR(os.lstat(path).st_mode)
            except FileNotFoundError:
                return False

        if is_directory(destination) and not os.path.lexists(source):
            reply = {"archived": False}
        elif is_directory(source) and not os.path.lexists(destination):
            if destination_parts[:-1]:
                make_relative_dirs(root, "/".join(destination_parts[:-1]), 0o770)
            # Both parents are reached without following links before the rename.
            for parts in (source_parts[:-1], destination_parts[:-1]):
                os.close(_open_relative_dir(root, parts))
            rename_exclusive(source, destination)
            for parts in {tuple(source_parts[:-1]), tuple(destination_parts[:-1])}:
                fd = _open_relative_dir(root, parts)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
            reply = {"archived": True}
        else:
            raise Refused("Organization archive source and destination are inconsistent")
    elif action == "purge":
        reply = _purge_workspace_tree(root, item["work"], item["directory"])
    elif action == "write":
        data = base64.b64decode(item["data"], validate=True)
        reply = {"name": write_new_file(root, item["directory"], item["name"], data)}
    elif action == "profiles":
        for role, relative in item["paths"].items():
            parts = relative_parts(relative)
            try:
                directory = _open_relative_dir(root, parts)
            except FileNotFoundError:
                reply[role] = {"status": "missing"}
                continue
            except OSError:
                reply[role] = {"status": "unreadable"}
                continue
            try:
                fd = os.open(
                    "profile.md", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                    dir_fd=directory,
                )
            except FileNotFoundError:
                reply[role] = {"status": "missing"}
                continue
            except OSError:
                reply[role] = {"status": "unreadable"}
                continue
            finally:
                os.close(directory)
            try:
                # Checked before reading: a FIFO would block and a hard link could
                # name a file outside the workspace.
                info = os.fstat(fd)
                content = None
                if stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                    with os.fdopen(os.dup(fd), "rb") as stream:
                        content = stream.read(item["limit"] + 1)
            finally:
                os.close(fd)
            if content is None or len(content) > item["limit"]:
                reply[role] = {"status": "unreadable"}
            else:
                reply[role] = {
                    "status": "available",
                    "text": content.decode(errors="replace"),
                    "sha256": hashlib.sha256(content).hexdigest(),
                }
    elif action in {"browse-list", "browse-read"}:
        relative = item.get("path")
        if not isinstance(relative, str) or not relative or relative.startswith("/"):
            raise Refused("Invalid browse path")
        parts = relative.split("/")
        if any(not part or part in {".", ".."} or "\\" in part or "\x00" in part for part in parts):
            raise Refused("Invalid browse path")
        if not (
            parts[0] == "shared" or (parts[0] == "org" and "work" in parts[2:])
        ):
            raise Refused("Browse path is outside workspaces and shared files")
        # The host checks the workspace prefix against its ledger. Descendants
        # traverse the same descriptor-based, no-follow boundary as the root.

        def open_directory(parent, name):
            return os.open(name, DIRECTORY_FLAGS, dir_fd=parent)

        root_fd = os.open(root, DIRECTORY_FLAGS)
        directory_fd = root_fd
        try:
            for component in parts:
                next_fd = open_directory(directory_fd, component)
                if directory_fd != root_fd:
                    os.close(directory_fd)
                directory_fd = next_fd
            if action == "browse-list":
                limit = item.get("limit", 200)
                if type(limit) is not int or not 1 <= limit <= 200:
                    raise ValueError("Invalid browse listing limit")
                entries = []
                truncated = False
                with os.scandir(directory_fd) as iterator:
                    for entry in iterator:
                        if len(entries) >= limit:
                            truncated = True
                            break
                        try:
                            info = entry.stat(follow_symlinks=False)
                        except FileNotFoundError:
                            continue
                        if stat.S_ISDIR(info.st_mode):
                            kind = "directory"
                        elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                            kind = "file"
                        else:
                            kind = "unsupported"
                        entries.append(
                            {
                                "name": entry.name,
                                "type": kind,
                                "size": info.st_size if kind == "file" else None,
                            }
                        )
                reply = {"entries": entries, "truncated": truncated}
            else:
                name = item.get("name")
                limit = item.get("limit")
                if (
                    not isinstance(name, str)
                    or not name
                    or name in {".", ".."}
                    or "/" in name
                    or "\\" in name
                    or "\x00" in name
                    or type(limit) is not int
                    or not 1 <= limit <= 6 * 1024 * 1024
                ):
                    raise Refused("Invalid browse file request")
                try:
                    fd = os.open(
                        name,
                        os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                        dir_fd=directory_fd,
                    )
                except FileNotFoundError:
                    reply = {"status": "missing"}
                except OSError:
                    reply = {"status": "unsupported"}
                else:
                    info = os.fstat(fd)
                    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                        os.close(fd)
                        reply = {"status": "unsupported"}
                    else:
                        with os.fdopen(fd, "rb") as stream:
                            content = stream.read(limit + 1)
                        if len(content) > limit:
                            reply = {"status": "too_large"}
                        else:
                            reply = {
                                "status": "available",
                                "data": base64.b64encode(content).decode("ascii"),
                                "size": len(content),
                            }
        finally:
            if directory_fd != root_fd:
                os.close(directory_fd)
            os.close(root_fd)
    else:
        raise ValueError("Unknown file server action")
    return reply


def files(request):
    """The file server's steps; each reply carries the privileged commands it ran.

    The steps work in the shared trees, which the roles write over SMB: what a step
    meets there (a link, a file where a directory was, a name taken) is the trees'
    state, so a filesystem call that fails refuses the request.
    """
    root = request["root"]
    if not isinstance(root, str) or not root.startswith("/"):
        raise ValueError("File server root must be an absolute path")
    previous = os.umask(0o007)  # the shared trees are group-traversable for the roles
    try:
        replies = []
        for item in request["steps"]:
            first = len(privileged.commands)
            try:
                reply = file_step(root, item)
            except OSError as exc:
                raise Refused(f"File step {item['action']} failed: {exc}") from exc
            replies.append({**reply, "commands": privileged.commands[first:]})
        return replies
    finally:
        os.umask(previous)


# ---- export ----------------------------------------------------------------------------

EXPORT_FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC


class _BoundedStream:
    """A file's bytes as exactly the ``size`` its tar header records.

    Roles keep writing during an export. A file that grows is cut at that size; one that
    shrinks is padded with zeros, with its member named once on stderr, so a live copy
    never overflows its header or breaks the stream.
    """

    def __init__(self, stream, size, name):
        self.stream, self.remaining, self.name, self.padded = stream, size, name, False

    def read(self, size=-1):
        size = self.remaining if size < 0 else min(size, self.remaining)
        data = self.stream.read(size)
        if len(data) < size:
            if not self.padded:
                self.padded = True
                print(f"Export zero-padded a file that shrank: {self.name}", file=sys.stderr)
            data += b"\0" * (size - len(data))
        self.remaining -= size
        return data


def export_member(entry, arcname, kind):
    member = tarfile.TarInfo(arcname)
    member.type, member.mode, member.mtime = kind, stat.S_IMODE(entry.st_mode), entry.st_mtime
    member.uid, member.gid = entry.st_uid, entry.st_gid
    return member


def archive_directory(archive, fd, entry, arcname):
    archive.addfile(export_member(entry, arcname, tarfile.DIRTYPE))
    # Each level holds a descriptor and stack frames. A directory deeper than the
    # limit is archived but not walked, and the host lists it as refused.
    if arcname.count("/") < EXPORT_MAX_DEPTH:
        for child in sorted(os.listdir(fd)):
            archive_tree(archive, fd, child, f"{arcname}/{child}")


def archive_tree(archive, parent, name, arcname):
    """Add ``name`` in the directory descriptor ``parent``, and everything below it.

    Each entry is opened relative to its pinned directory and never followed, so a tree
    that changes during the copy cannot lead outside itself. An entry that is gone, has
    changed type or cannot be opened when it is reached is left out, as are FIFOs,
    sockets and devices.
    """
    try:
        entry = os.stat(name, dir_fd=parent, follow_symlinks=False)
        if stat.S_ISLNK(entry.st_mode):
            target = os.readlink(name, dir_fd=parent)
        elif stat.S_ISDIR(entry.st_mode):
            fd = os.open(name, DIRECTORY_FLAGS, dir_fd=parent)
        elif stat.S_ISREG(entry.st_mode):
            fd = os.open(name, EXPORT_FILE_FLAGS, dir_fd=parent)
        else:
            return
    except OSError as exc:
        if exc.errno in (errno.EMFILE, errno.ENFILE):
            raise  # not this entry's fault: everything after it would be left out too
        # Removed, replaced, turned into or out of a link since it was listed, or held
        # by a lease or swapped for a socket: one entry that cannot be read is left out.
        return
    if stat.S_ISLNK(entry.st_mode):
        member = export_member(entry, arcname, tarfile.SYMTYPE)
        member.linkname = target
        archive.addfile(member)
    elif stat.S_ISDIR(entry.st_mode):
        try:
            opened = os.fstat(fd)
            if (opened.st_dev, opened.st_ino) == (entry.st_dev, entry.st_ino):
                archive_directory(archive, fd, entry, arcname)
        finally:
            os.close(fd)
    else:
        try:
            # The nonblocking open succeeds on a FIFO and a read-only one on a directory,
            # so whatever was opened must be the very file that was looked at.
            opened = os.fstat(fd)
            same = stat.S_ISREG(opened.st_mode) and (opened.st_dev, opened.st_ino) == (
                entry.st_dev, entry.st_ino
            )
            stream = os.fdopen(fd, "rb") if same else None
        except BaseException:
            os.close(fd)
            raise
        if stream is None:
            os.close(fd)
            return
        with stream:
            member = export_member(opened, arcname, tarfile.REGTYPE)
            member.size = opened.st_size
            archive.addfile(member, _BoundedStream(stream, opened.st_size, arcname))


def export(request, stream):
    """Write the shared trees, and with ``homes`` each role's work and provider sessions,
    to ``stream`` as one tar archive.

    Members are ``drive/...`` and ``homes/<role>/work/...`` or ``homes/<role>/sessions/...``;
    links are archived as links, never followed, and every entry is opened relative to
    its already-open directory, so a role renaming its tree during the copy cannot steer
    root outside it. The host unpacks the stream with its own extraction filter; nothing
    here trusts the files the roles wrote.
    """
    root = request["root"]
    if not isinstance(root, str) or not root.startswith("/"):
        raise ValueError("Export root must be an absolute path")
    if not isinstance(request.get("homes"), bool):
        raise ValueError("Export homes must be a boolean")
    with tarfile.open(fileobj=stream, mode="w|", copybufsize=1024 * 1024) as archive:
        try:
            root_fd = os.open(root, DIRECTORY_FLAGS)
        except FileNotFoundError:
            pass  # provisioning may have failed before the shared drive existed
        else:
            try:
                archive_directory(archive, root_fd, os.fstat(root_fd), "drive")
            finally:
                os.close(root_fd)
        if request["homes"]:
            try:
                sessions_root = os.open(SESSIONS, DIRECTORY_FLAGS)
            except FileNotFoundError:
                sessions_root = None
            try:
                for role, info in sorted(database()["roles"].items()):
                    if "home" not in info:
                        continue  # retired before its account existed
                    prefix = f"homes/{identifier(role)}"
                    try:
                        home = os.open(info["home"], DIRECTORY_FLAGS)
                    except FileNotFoundError:
                        home = None
                    if home is not None:
                        try:
                            archive_tree(archive, home, "work", f"{prefix}/work")
                        finally:
                            os.close(home)
                    if sessions_root is not None and not info.get("stateless"):
                        archive_tree(archive, sessions_root, identifier(role), f"{prefix}/sessions")
            finally:
                if sessions_root is not None:
                    os.close(sessions_root)


# ---- dispatch --------------------------------------------------------------------------


def dispatch(request):
    operation = request["operation"]
    if operation == "initialize":
        return initialize(request)
    if operation == "info":
        data = database()
        return {"roles": data["roles"], "boot": boot(), "firm_id": data.get("firm_id")}
    if operation == "start":
        return start(request)
    if operation == "runs":
        return runs()
    if operation == "stop":
        return stop_run(request["run_id"])
    if operation == "remove":
        return remove_run(request["run_id"])
    if operation == "storage":
        return storage(request.get("role_id"))
    if operation == "dispose":
        return dispose_role(request["role_id"])
    if operation == "purge":
        return purge_role(request["role_id"])
    if operation == "retire":
        return retire_role(request["role_id"])
    if operation == "files":
        return files(request)
    if operation in ("status", "logs"):
        record = status(request["run_id"])
        if operation == "logs":
            path = run_path(request["run_id"]) / "log"
            offset = request.get("offset", 0)
            limit = request.get("limit", 1024 * 1024)
            if not isinstance(offset, int) or offset < 0 or not isinstance(limit, int) or limit < 0:
                raise ValueError("Invalid log range")
            try:
                with path.open("rb") as stream:
                    stream.seek(offset)
                    data = stream.read(min(limit, LIMIT))
            except FileNotFoundError:
                # The launch journal is durable before the supervisor is spawned; the
                # log exists only after it takes the run lock, so an early poll sees none.
                data = b""
            return {"data": base64.b64encode(data).decode()}
        return record
    if operation == "write-credential":
        return write_credential(role_record(request["role_id"]), request)
    raise ValueError("Unknown operation")


def main():
    if sys.platform != "linux" or os.getuid() != 0:
        raise RuntimeError("The guest controller runs only as root inside the firm's Linux VM")
    if subprocess.run(["systemd-detect-virt", "--vm", "--quiet"], check=False).returncode:
        raise RuntimeError("Refusing to run the guest controller outside a virtual machine")
    os.umask(0o077)
    if len(sys.argv) == 3 and sys.argv[1] == "--supervise":
        supervise(identifier(sys.argv[2]))
        return
    if sys.argv[1:] == ["--reclaim-scratch"]:
        request = json.load(sys.stdin)
        print(json.dumps(reclaim_scratch(
            request["info"],
            request["deadline"],
            entire_home=request.get("entire_home", False),
            target=request.get("target", "scratch"),
            recreate=request.get("recreate", True),
        )))
        return
    serve(sys.stdin.buffer, sys.stdout.buffer)


def serve(requests, replies):
    """Answer the one request read from ``requests`` on ``replies``, both binary streams.

    The reply is one ``ok``/``error`` JSON line, an error only for this controller's own
    ``Refused``; ``export`` replies with its tar stream instead. Anything else, and a
    refusal part-way through that stream, is raised: no reply is written, and the exit
    status and the traceback on stderr say what failed.
    """
    streaming = False
    try:
        raw = requests.read(2 * LIMIT + 1)
        if len(raw) > 2 * LIMIT:
            raise ValueError("Request is too large")
        request = json.loads(raw)
        if request["operation"] == "export":
            # The one reply that is not JSON: the tar stream itself. It reads files
            # without the global lock, so a running firm's requests are not held for
            # the whole copy.
            streaming = True
            export(request, replies)
            return
        if request["operation"] == "sample":
            # Read-only counters must not wait for long provisioning calls.
            result = sample()
        elif request["operation"] == "storage":
            # Read-only estimates must not queue behind unrelated role operations.
            result = dispatch(request)
        else:
            if request["operation"] == "start":
                # Before the global lock: a launch that waits there behind another
                # role's work would otherwise set the clock to when it was sent.
                step_clock(request)
            with lock():
                result = dispatch(request)
        reply = {"ok": True, "result": result}
    except Refused as exc:
        if streaming:
            raise  # A partial stream cannot carry a reply; the exit status and stderr do.
        reply = {"ok": False, "error": str(exc)}
        if exc.code is not None:
            reply["code"] = exc.code
    replies.write(json.dumps(reply).encode() + b"\n")


if __name__ == "__main__":
    main()
