"""Per-firm SMB file server inside the firm's Linux VM.

The shared trees ``org/`` and ``shared/`` live on the Linux VM's disk
under ``/srv/firm``, root-owned. Each role is a Samba login there, separate from its
execution account; the kernel enforces POSIX ACLs on every SMB operation. smbd
listens on the guest's loopback only: roles mount it there directly, the sandbox
forwards it into the shared Mac's loopback and to host loopback over its own SSH
channels. The owner account is a Samba admin user, so Finder sees the whole tree.

The ledger lives on the host and is written before each guest side effect; every
remote step is repeatable, so an interrupted operation converges on the next call.
The steps themselves are the ``files`` operation of the Linux guest controller.

Failures are the sandbox's named errors: a request that does not apply to the role or
its address as they stand is ``RequestRefused``; a server that is not started, a
ledger that cannot be read or written, a forward that does not answer (its tunnel says
so itself), or a guest step that did not reply is ``SandboxUnavailable``. A malformed
argument (a path, a name, a size) is a ``ValueError``.
"""

from __future__ import annotations

import base64
import secrets
import socket
from dataclasses import dataclass

from .errors import (
    INVALID_PATH,
    RequestRefused,
    SandboxUnavailable,
    failing_as_unavailable,
)
from .file_grants import (
    GROUP,
    TREE,
    Grant,
    firm_grants,
    in_line,
    role_grants,
    strip,
    vacated_grants,
)
from .guest_control import read_record, save
from .host_paths import private_directory
from .linux_vm_guest import allocate_identity
from .locking import lifecycle_locked, locked
from .models import Config, Organization, identifier, role_address

SHARE = "firm"
OWNER = "firmowner"
SERVER_PORT = 445
# The host loopback port the drive is forwarded to: below macOS's and Linux's ephemeral
# ranges, so an outgoing connection never takes it between firm starts.
PORT_RANGE = range(41000, 49000)
LEDGER = "file-server.json"
PROFILE_LIMIT = 1024 * 1024
# Base64 in one guest request (at most 2 * MAX_FILE); covers the station helper's
# largest window capture (11.5 MB).
WORK_FILE_LIMIT = 11 * 1024 * 1024
BROWSE_LIST_LIMIT = 200
BROWSE_FILE_LIMIT = 6 * 1024 * 1024

# The only Samba configuration; setup writes it to the guest. ``create mask`` drops
# world access and keeps the group bits rwx: under a default ACL those bits become the
# new file's ACL mask, which caps every named user's grant, so 0640 would leave the
# reporting line unable to write what a role creates.
SMB_CONF = f"""[global]
  server role = standalone server
  passdb backend = tdbsam
  interfaces = 127.0.0.1
  bind interfaces only = yes
  smb ports = {SERVER_PORT}
  disable netbios = yes
  load printers = no
  printing = bsd
  printcap name = /dev/null
  disable spoolss = yes
  server min protocol = SMB3
  server multi channel support = no
  admin users = {OWNER}
  inherit acls = yes
  inherit owner = yes
  create mask = 0770
  directory mask = 0777
  nt acl support = no
  map readonly = no
  map archive = no
  map hidden = no
  map system = no
  store dos attributes = no
  ea support = yes
  vfs objects = fruit streams_xattr
  fruit:nfs_aces = no
[{SHARE}]
  path = {TREE}
  read only = no
  browseable = no
"""


@dataclass(frozen=True)
class Credentials:
    user: str
    password: str
    port: int
    share: str = SHARE

    def request(self) -> dict:
        return {
            "user": self.user,
            "password": self.password,
            "port": self.port,
            "share": self.share,
        }


def _port_free(port: int) -> bool:
    with socket.socket() as probe:
        try:
            probe.bind(("127.0.0.1", port))
        except OSError:
            return False
    return True


def _free_port() -> int:
    start = secrets.randbelow(len(PORT_RANGE))
    for offset in range(len(PORT_RANGE)):
        port = PORT_RANGE[(start + offset) % len(PORT_RANGE)]
        if _port_free(port):
            return port
    raise SandboxUnavailable("No free loopback port for the file server")


class FileServer:
    """``runner({"root", "steps"}) -> [reply, ...]`` runs the guest's file steps as root."""

    def __init__(self, config: Config, runner, *, forwards=lambda port: ()):
        self.config = config
        self.run = runner
        self.forwards = forwards
        self.record = config.durable / LEDGER
        # The write-ahead ledger alone cannot prove its guest steps completed.
        # Only this live instance's successful provision/start replay can do so.
        self._ready_roles: set[str] = set()

    # ---- ledger -------------------------------------------------------------

    def _lock(self):
        return locked(self.config.locks, "file-server")

    def _load(self) -> dict:
        if self.record.exists():
            # A ledger whose bytes are not a record is already SandboxUnavailable.
            with failing_as_unavailable("The file server's ledger is unreadable"):
                return read_record(self.record)
        return {
            "port": None,
            "database_identity": None,
            "owner_password": secrets.token_urlsafe(24),
            "accounts": {},
            "roles": {},
            "addresses": {},
            "pending_archive": None,
        }

    def _save(self, ledger: dict) -> None:
        # An unsafe directory or ledger is refused as it is.
        with failing_as_unavailable("The file server's ledger was not written"):
            private_directory(self.config.durable)
            save(self.record, ledger)

    def _remote(self, *steps: dict) -> list[dict]:
        try:
            return self.run({"root": TREE, "steps": list(steps)})
        except BaseException:
            # A partial grants operation can affect other roles as well as its
            # target. Replay before trusting any prior success after guest failure.
            if any(
                step["action"] in {"setup", "provision", "account", "grants", "archive", "retire"}
                for step in steps
            ):
                self._ready_roles.clear()
            raise

    # ---- lifecycle ----------------------------------------------------------

    def start(self) -> dict:
        with self._lock():
            self._ready_roles.clear()
            ledger = self._load()
            port = ledger["port"]
            if port is None:
                ledger["port"] = _free_port()
            elif type(port) is not int or not 1 <= port <= 65535:
                raise SandboxUnavailable(f"Invalid file server port in {self.record}")
            self._save(ledger)
            # Replay every current role's directories and account before the
            # grants, so a provisioning step lost to the guest converges here.
            steps = [
                {
                    "action": "setup",
                    "group": GROUP,
                    "owner": OWNER,
                    "owner_password": ledger["owner_password"],
                    "smb_conf": SMB_CONF,
                },
            ]
            # A file moved between areas keeps the entries of where it came from;
            # nobody runs at boot, so strip every extended entry and recompute.
            grants = [strip(f"{TREE}/org"), strip(f"{TREE}/shared"), *firm_grants()]
            vacated = self._vacated(ledger)
            if vacated:
                steps.append(
                    {
                        "action": "provision",
                        "directories": [directory + "/work" for _, directory in vacated],
                    }
                )
            # A retirement whose guest step was interrupted finishes here.
            owed = [entry for entry in ledger["accounts"].values() if entry.get("retiring")]
            steps += [self._retire_step(entry) for entry in owed]
            for role_id, record in ledger["roles"].items():
                entry = ledger["accounts"].get(role_id)
                if record["archived"] or not self._login(entry):
                    continue
                steps.append({"action": "provision", "directories": self._directories(record)})
                steps.append(self._account_step(entry))
                grants.extend(self._role_grants(ledger, role_id))
            grants = list(dict.fromkeys(grants))
            steps.append({"action": "grants", "grants": [grant.argv for grant in grants]})
            self._remote(*steps)
            if owed:
                for entry in owed:
                    self._retired(entry)
                self._save(ledger)
            for tunnel in self.forwards(ledger["port"]):
                tunnel.start()
            if not ledger["pending_archive"]:
                self._ready_roles.update(
                    role_id for role_id, record in ledger["roles"].items()
                    if not record["archived"] and self._login(ledger["accounts"].get(role_id))
                )
            return self.owner_access()

    def stop(self) -> None:
        with self._lock():
            self._ready_roles.clear()
            if not self.record.exists():
                return
            port = self._load()["port"]
            if port is not None:
                for tunnel in self.forwards(port):
                    tunnel.close()

    def reconnect(self) -> None:
        """Restore forwards after a Mac reboot without rewriting live Linux grants."""
        with self._lock():
            port = self._load()["port"]
            if port is None:
                raise SandboxUnavailable("File server is not started")
            for tunnel in self.forwards(port):
                tunnel.start()

    def require_ready(self) -> None:
        port = self._load()["port"]
        if port is None:
            raise SandboxUnavailable("File server is not started")
        for tunnel in self.forwards(port):
            tunnel.require_ready()

    def discard(self) -> None:
        """Forget every account and address; the guest disk is gone with them."""
        with self._lock():
            self._ready_roles.clear()
            self.record.unlink(missing_ok=True)

    def owner_access(self) -> dict:
        ledger = self._load()
        if ledger["port"] is None:
            raise SandboxUnavailable("File server is not started")
        # macOS keeps one SMB session per server name and user, not per port: a second
        # firm's drive at 127.0.0.1 would be refused while the first is mounted. Every
        # *.localhost name is loopback, so a name per firm's port keeps them apart.
        return {
            "url": f"smb://{OWNER}@firm-{ledger['port']}.localhost:{ledger['port']}/{SHARE}",
            "user": OWNER,
            "password": ledger["owner_password"],
            "path": TREE,
        }

    # ---- accounts -----------------------------------------------------------

    def credentials(self, role_id: str) -> Credentials:
        """The credentials a run mounts with; provisioning created them."""
        identifier(role_id)
        ledger = self._load()
        entry = ledger["accounts"].get(role_id)
        if not self._login(entry):
            raise RequestRefused(f"Role {role_id} has no file server login")
        return Credentials(entry["account"], entry["password"], ledger["port"])

    @staticmethod
    def _login(entry) -> bool:
        """Whether an account entry is a live login; retiring or revoking drops its password."""
        return bool(
            entry and entry.get("account") and entry.get("password") and not entry.get("retired")
        )

    def _account(self, ledger, role_id) -> dict:
        if ledger["port"] is None:
            raise SandboxUnavailable("Start the file server before provisioning roles")
        entry = ledger["accounts"].get(role_id)
        if entry is not None and (entry.get("retired") or entry.get("retiring")):
            raise RequestRefused("File server role has been retired")
        if entry is not None and not entry.get("password"):
            raise RequestRefused("File server login was revoked with its archived workspace")
        if entry is None:
            used = {item.get("uid") for item in ledger["accounts"].values()}
            account, uid = allocate_identity(
                f"{self.config.firm_id}:{role_id}",
                account_prefix="firmfile-",
                uid_start=50000,
                uid_count=10000,
                used_uids=used,
            )
            entry = {
                "account": account,
                "uid": uid,
                "password": secrets.token_urlsafe(24),
                "retired": False,
            }
            ledger["accounts"][role_id] = entry
            self._save(ledger)
        return entry

    @staticmethod
    def _account_step(entry) -> dict:
        return {
            "action": "account",
            "account": entry["account"],
            "uid": entry["uid"],
            "password": entry["password"],
            "group": GROUP,
        }

    def retired_roles(self) -> set[str]:
        """Atomic local ledger read; no guest call is needed."""
        return {role for role, account in self._load()["accounts"].items()
                if account.get("retired")}

    @staticmethod
    def _retire_step(entry) -> dict:
        return {"action": "retire", "account": entry["account"], "group": GROUP}

    @staticmethod
    def _retired(entry) -> None:
        entry.pop("retiring", None)
        entry.update({"retired": True, "password": None})

    def retire_role(self, role_id: str) -> dict:
        identifier(role_id)
        with self._lock():
            self._ready_roles.discard(role_id)
            ledger = self._load()
            entry = ledger["accounts"].get(role_id)
            if entry is None:
                ledger["accounts"][role_id] = {"account": None, "uid": None, "retired": True}
            elif not entry.get("retired"):
                # Write-ahead: the password is gone before the guest step, and an
                # interrupted step is owed, so this call or the next start finishes it.
                entry.update({"retiring": True, "password": None})
                self._save(ledger)
                steps = [self._retire_step(entry)]
                record = ledger["roles"].get(role_id)
                if record is not None and not record["archived"]:
                    # Strict ancestors keep write access to curate or clean up vacated work;
                    # every other prior write entry is stripped first.
                    work = record["directory"] + "/work"
                    grants = [
                        strip(f"{TREE}/{work}"),
                        *vacated_grants(record["address"], record["directory"],
                                        self._members(ledger)),
                    ]
                    steps += [
                        {"action": "provision", "directories": [work]},
                        {"action": "grants", "grants": [grant.argv for grant in grants]},
                    ]
                self._remote(*steps)
                self._retired(entry)
            self._save(ledger)
            return {"role_id": role_id, "retired": True}

    # ---- organization -------------------------------------------------------

    def ready_workspace(
        self, role_id: str, grant: Organization, *, database_identity: str
    ) -> str | None:
        """Read an already replayed workspace locally, without waiting for guest I/O."""
        identifier(role_id)
        if role_id not in self._ready_roles:
            return None
        ledger = self._load()
        record = ledger["roles"].get(role_id)
        account = ledger["accounts"].get(role_id) or {}
        if (
            ledger["database_identity"] != database_identity
            or ledger["port"] is None
            or ledger["pending_archive"] is not None
            or ledger["addresses"].get(grant.address) != role_id
            or record is None or record["archived"]
            or record["address"] != grant.address
            or record["directory"] != "org/" + grant.address
            or account.get("retired") or not account.get("account")
            or not account.get("password") or account.get("uid") is None
            or role_id not in self._ready_roles
        ):
            return None
        return record["directory"] + "/work"

    def bind_identity(self, identity: str) -> None:
        if (
            not isinstance(identity, str)
            or len(identity) != 64
            or set(identity) - set("0123456789abcdef")
        ):
            raise ValueError("Invalid runtime database identity")
        with self._lock():
            ledger = self._load()
            bound = ledger["database_identity"]
            if bound is not None and bound != identity:
                raise RequestRefused("File server belongs to a different runtime database")
            ledger["database_identity"] = identity
            self._save(ledger)

    def database_identity(self) -> str | None:
        """The runtime database this file server is bound to, if it has served one."""
        return self._load()["database_identity"]

    def role_at(self, address: str) -> str | None:
        """The role currently holding an organization address, if any."""
        role_address(address)
        return self._load()["addresses"].get(address)

    def address(self, role_id: str) -> str:
        identifier(role_id)
        record = self._load()["roles"].get(role_id)
        if record is None:
            raise RequestRefused(f"Role {role_id} has no organization address")
        return record["address"]

    def workspace_path(self, role_id: str) -> str | None:
        """Drive-relative workspace, current or archived."""
        identifier(role_id)
        record = self._load()["roles"].get(role_id)
        return None if record is None else record["directory"] + "/work"

    def browse_roots(self) -> list[dict]:
        """Current owner-visible workspaces plus shared deliverables, from the file ledger."""
        ledger = self._load()
        roots = [{"path": "shared", "label": "Shared deliverables", "address": None}]
        entries = []
        for role_id, record in ledger["roles"].items():
            account = ledger["accounts"].get(role_id) or {}
            retired = bool(account.get("retired") or account.get("retiring"))
            archived = bool(record["archived"])
            if archived:
                label = f"{record['address']} (archived {role_id})"
            elif retired:
                label = f"{record['address']} (retired)"
            else:
                label = record["address"]
            entries.append(
                (
                    (1 if (retired or archived) else 0, record["address"], role_id),
                    {
                        "path": record["directory"] + "/work",
                        "label": label,
                        "address": record["address"],
                        "role_id": role_id,
                        "retired": retired,
                        "archived": archived,
                    },
                )
            )
        entries.sort(key=lambda item: item[0])
        roots.extend(item[1] for item in entries)
        return roots

    def purge_workspace(self, role_id: str) -> dict:
        """Delete a retired or archived role's workspace tree on the file server."""
        identifier(role_id)
        with self._lock():
            self._ready_roles.discard(role_id)
            ledger = self._load()
            if ledger["port"] is None:
                raise SandboxUnavailable("Start the file server before purging workspaces")
            if ledger["pending_archive"] is not None:
                raise RequestRefused(
                    "An organization replacement must finish before purging workspaces"
                )
            account = ledger["accounts"].get(role_id) or {}
            record = ledger["roles"].get(role_id)
            if not (account.get("retired") or (record and record["archived"])):
                raise RequestRefused("Retire a role before purging its workspace")
            if record is None:
                return {"role_id": role_id, "purged": False, "path": None}
            prefix = record["directory"] + "/"
            if any(
                other_id != role_id and other["directory"].startswith(prefix)
                for other_id, other in ledger["roles"].items()
            ):
                raise RequestRefused("Purge child workspaces before purging this workspace")
            work = record["directory"] + "/work"
            (reply,) = self._remote(
                {"action": "purge", "work": work, "directory": record["directory"]}
            )
            del ledger["roles"][role_id]
            if ledger["addresses"].get(record["address"]) == role_id:
                del ledger["addresses"][record["address"]]
            self._save(ledger)
            return {"role_id": role_id, "purged": bool(reply.get("purged")), "path": work}

    def _browse_path(self, path: str) -> str:
        """The owner's or a role's path, refused (``INVALID_PATH``) unless it is one."""
        if not isinstance(path, str) or not path or path.startswith("/"):
            raise RequestRefused("Invalid file browser path", code=INVALID_PATH)
        parts = path.split("/")
        if any(not part or part in {".", ".."} or "\\" in part or "\x00" in part for part in parts):
            raise RequestRefused("Invalid file browser path", code=INVALID_PATH)
        roots = {root["path"] for root in self.browse_roots()}
        if not any(path == root or path.startswith(root + "/") for root in roots):
            raise RequestRefused(
                "File browser path is outside role workspaces and shared files",
                code=INVALID_PATH,
            )
        return path

    def validate_browse_file(self, path: str, name: str) -> tuple[str, str]:
        """Validate a browser file reference without contacting the guest."""
        relative = self._browse_path(path)
        if (
            not isinstance(name, str)
            or not name
            or name in {".", ".."}
            or "/" in name
            or "\\" in name
            or "\x00" in name
        ):
            raise RequestRefused("Invalid file browser name", code=INVALID_PATH)
        return relative, name

    def validate_role_file(self, role_id: str, path: str, name: str) -> tuple[str, str]:
        """Validate a reference against the role's ledger grants, without guest I/O."""
        relative, name = self.validate_browse_file(path, name)
        ledger = self._load()
        record = ledger["roles"].get(role_id)
        if record is None or record["archived"] or not self._login(ledger["accounts"].get(role_id)):
            raise RequestRefused("Attachment sender has no file access", code=INVALID_PATH)
        roots = ["shared"]
        workspaces = [(address, "org/" + address) for address in self._members(ledger)]
        workspaces.extend(self._vacated(ledger))
        roots.extend(
            directory + "/work" for address, directory in workspaces
            if in_line(record["address"], address)
        )
        if not any(relative == root or relative.startswith(root + "/") for root in roots):
            raise RequestRefused(
                "Attachment is outside the sender's readable workspaces", code=INVALID_PATH
            )
        return relative, name

    def browse_list(self, path: str) -> dict:
        """List one bounded directory through the live guest file-server boundary."""
        relative = self._browse_path(path)
        self.require_ready()
        result = self._remote(
            {"action": "browse-list", "path": relative, "limit": BROWSE_LIST_LIMIT}
        )[0]
        return {"entries": result.get("entries", []), "truncated": result.get("truncated", False)}

    def browse_read(self, path: str, name: str, *, limit: int = BROWSE_FILE_LIMIT) -> dict:
        """Read one bounded regular file without following any guest-side links."""
        relative, name = self.validate_browse_file(path, name)
        if type(limit) is not int or not 1 <= limit <= BROWSE_FILE_LIMIT:
            raise ValueError("Invalid file browser size limit")
        self.require_ready()
        result = self._remote(
            {"action": "browse-read", "path": relative, "name": name, "limit": limit}
        )[0]
        return {key: result[key] for key in ("status", "data", "size") if key in result}

    @staticmethod
    def _members(ledger) -> dict[str, str]:
        """Current address -> account for every provisioned role."""
        members = {}
        for role_id, record in ledger["roles"].items():
            entry = ledger["accounts"].get(role_id)
            if not record["archived"] and FileServer._login(entry):
                members[record["address"]] = entry["account"]
        return members

    @staticmethod
    def _vacated(ledger) -> list[tuple[str, str]]:
        """Address and directory of the work of every archived, retired or retiring role.

        A role retired before its login existed never had a directory on the server.
        """
        vacated = []
        for role_id, record in ledger["roles"].items():
            entry = ledger["accounts"].get(role_id) or {}
            leaving = entry.get("retired") or entry.get("retiring")
            if record["archived"] or (leaving and entry.get("account")):
                vacated.append((record["address"], record["directory"]))
        return vacated

    @staticmethod
    def _directories(record) -> list[str]:
        return [record["directory"] + "/work", "shared"]

    def provision(self, role_id: str, grant: Organization, *, replace_role_id=None) -> str:
        """Bind a role to its address; a replacement archives the previous subtree."""
        identifier(role_id)
        if replace_role_id is not None:
            identifier(replace_role_id)
        # Lifecycle before the ledger, as every other path takes them: the guest steps
        # below take the lifecycle lock, so the opposite order deadlocks against an
        # exclusive lifecycle operation waiting on the ledger.
        with lifecycle_locked(self.config.locks), self._lock():
            self._ready_roles.discard(role_id)
            ledger = self._load()
            pending = ledger["pending_archive"]
            if pending:
                if pending["replacement"] != role_id or pending["role"] != replace_role_id:
                    raise RequestRefused(
                        "An organization replacement must finish before provisioning"
                    )
                self._finish_archive(ledger)
            current = ledger["addresses"].get(grant.address)
            if current is not None and current != role_id:
                if current != replace_role_id:
                    raise RequestRefused("Organization address belongs to another role")
                ledger["pending_archive"] = {
                    "role": current,
                    "replacement": role_id,
                    "source": ledger["roles"][current]["directory"],
                }
                self._save(ledger)
                self._finish_archive(ledger)
            record = ledger["roles"].get(role_id)
            if record is not None:
                if record["address"] != grant.address or record["archived"]:
                    raise RequestRefused("Role storage cannot change organization identity")
            else:
                record = {
                    "address": grant.address,
                    "directory": "org/" + grant.address,
                    "archived": False,
                }
                ledger["roles"][role_id] = record
                ledger["addresses"][grant.address] = role_id
                self._save(ledger)
            entry = self._account(ledger, role_id)
            self._remote(
                {"action": "provision", "directories": self._directories(record)},
                self._account_step(entry),
                {
                    "action": "grants",
                    "grants": [g.argv for g in self._role_grants(ledger, role_id)],
                },
            )
            self._ready_roles.add(role_id)
            return record["directory"] + "/work"

    def _finish_archive(self, ledger) -> None:
        pending = ledger["pending_archive"]
        source = pending["source"]
        destination = "org/.retired/" + pending["role"]
        archived = [
            role_id for role_id, record in ledger["roles"].items()
            if record["directory"] == source or record["directory"].startswith(source + "/")
        ]
        # The replaced role and every report under it lose their logins with their
        # workspace. Write-ahead, before any record moves: a replay finds them again by
        # place, and the passwords are already gone.
        revoked = [
            entry for role_id in archived
            if (entry := ledger["accounts"].get(role_id))
            and entry.get("account") and not entry.get("retired")
        ]
        if any(entry.get("password") for entry in revoked):
            for entry in revoked:
                entry["password"] = None
            self._save(ledger)
        moved = []
        for role_id in archived:
            record = ledger["roles"][role_id]
            self._ready_roles.discard(role_id)
            record["directory"] = destination + record["directory"][len(source) :]
            record["archived"] = True
            moved.append(record)
            if ledger["addresses"].get(record["address"]) == role_id:
                del ledger["addresses"][record["address"]]
        # Only the address's current reporting line reads the archive, and nobody writes it.
        members = self._members(ledger)
        grants = [strip(f"{TREE}/{destination}")]
        for record in moved:
            grants += vacated_grants(record["address"], record["directory"], members)
        self._remote(
            *(self._retire_step(entry) for entry in revoked),
            {"action": "archive", "source": source, "destination": destination},
            {"action": "provision", "directories": [item["directory"] + "/work" for item in moved]},
            {"action": "grants", "grants": [grant.argv for grant in dict.fromkeys(grants)]},
        )
        for entry in revoked:
            if entry.get("retiring"):
                self._retired(entry)  # A retirement that was owed is done too.
        ledger["pending_archive"] = None
        self._save(ledger)

    # ---- grants and profiles ------------------------------------------------

    def _role_grants(self, ledger, role_id) -> list[Grant]:
        record = ledger["roles"][role_id]
        entry = ledger["accounts"].get(role_id)
        if record["archived"] or not self._login(entry):
            return []
        return role_grants(
            entry["account"],
            Organization(record["address"]),
            self._members(ledger),
            self._vacated(ledger),
        )

    def profiles(self) -> dict[str, dict]:
        """Every current role's bounded ``profile.md``, keyed by role ID."""
        ledger = self._load()
        paths = {
            role_id: record["directory"] + "/work"
            for role_id, record in ledger["roles"].items()
            if not record["archived"] and self._login(ledger["accounts"].get(role_id))
        }
        if not paths:
            return {}
        (reply,) = self._remote({"action": "profiles", "paths": paths, "limit": PROFILE_LIMIT})
        return {role_id: reply.get(role_id, {"status": "missing"}) for role_id in paths}

    # ---- files written for a role ------------------------------------------

    def write_work_file(self, role_id: str, directory: str, name: str, data: bytes) -> str:
        """Create a new file in a directory of the role's current workspace.

        A taken name gets a numeric suffix; nothing is replaced. Returns the file's
        drive-relative path.
        """
        identifier(role_id)
        identifier(directory)
        if not isinstance(data, bytes):
            raise ValueError("A work file's contents are bytes")
        if len(data) > WORK_FILE_LIMIT:
            # The contents come from what a role made (a desktop capture): a refusal.
            raise RequestRefused("Work file exceeds its size limit")
        record = self._load()["roles"].get(role_id)
        if record is None or record["archived"]:
            raise RequestRefused(f"Role {role_id} has no current workspace")
        path = f"{record['directory']}/work/{directory}"
        (reply,) = self._remote(
            {
                "action": "write",
                "directory": path,
                "name": name,
                "data": base64.b64encode(data).decode(),
            }
        )
        return f"{path}/{reply['name']}"
