"""The guest's one way out: an HTTP proxy on the host that reaches allowed hosts by name.

``network_main`` runs it on a thread beside the packet filter, which lets the guest open
TCP to the usernet gateway at the proxy's port and nothing else. Lima's usernet NATs the
gateway address to the host's ``127.0.0.1`` (the same rewrite Lima applies to proxy
settings it propagates), so a guest connection to ``gateway:port`` arrives here, on host
loopback, where no other machine can reach it.

``CONNECT host:443`` is tunnelled without TLS termination and ``http://host/...`` is
forwarded to port 80; nothing else is served. The proxy resolves names itself, so the
guest needs no DNS and cannot front one name with another's address, and it refuses
literal addresses and names that resolve only to private, loopback, link-local or host
addresses. Every request is logged and summarized by role and host.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import errno
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import re
import resource
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from http import HTTPStatus
from pathlib import Path
from urllib.parse import urlsplit

from .errors import SandboxUnavailable, failing_as_unavailable
from .models import EGRESS_MODES, host_entries, hostname, identifier
from .packet_policy import host_ipv4

LOGGER = logging.getLogger(__name__)

# Shipped with the sandbox and allowed in enforce mode; a firm adds names under
# [network] allow_hosts and the owner grants more at run time. Two tranches: the model
# providers every role needs to run at all, and the developer tooling a firm may drop.
PROVIDER_BASELINE_HOSTS = tuple(sorted({
    # Model providers: Claude Code and Codex, whose web search runs provider-side.
    "*.anthropic.com", "*.claude.com", "*.openai.com", "chatgpt.com", "*.chatgpt.com",
    # AGY subscription: access-token identity, inference and client/model services.
    # OAuth renewal stays on the host; avatar and telemetry hosts are unnecessary.
    "www.googleapis.com", "daily-cloudcode-pa.googleapis.com",
}))
TOOLING_BASELINE_HOSTS = tuple(sorted({
    # GitHub: git over HTTPS, the API, release downloads and raw content.
    "github.com", "*.github.com", "*.githubusercontent.com",
    # Language registries and uv's installer bootstrap plus its redirect download host.
    "astral.sh", "files.pythonhosted.org", "pypi.org", "registry.npmjs.org",
    "releases.astral.sh",
    # Container images and Docker installs: Docker Hub, get.docker.com and GitHub's registry.
    "*.docker.com", "*.docker.io", "ghcr.io",
    # Role container builds: Debian/Ubuntu apt mirrors, plus Node.js downloads.
    "*.debian.org", "*.ubuntu.com", "nodejs.org",
    # The Mac: Homebrew's formula API (bottles come from ghcr.io), and Apple's developer
    # downloads that mac-image-apply's simulator runtimes need.
    "*.apple.com", "*.cdn-apple.com", "formulae.brew.sh",
}))
BASELINE_HOSTS = tuple(sorted(set(PROVIDER_BASELINE_HOSTS) | set(TOOLING_BASELINE_HOSTS)))

UNKNOWN = "unknown"
PORTS = {"https": 443, "http": 80}
HEAD_LIMIT = 64 * 1024
HEAD_TIMEOUT = 30
CONNECT_TIMEOUT = 15
CONNECT_STAGGER = 0.25
CONNECT_PARALLEL = 4
# A relay with no bytes either way for this long is closed (record reason ``idle``).
IDLE_TIMEOUT = 300
# How often the proxy re-checks hosts.json without a request to prompt it.
HOSTS_CHECK = 1.0
# Name lookups run on threads of their own, at most this many at once; the others wait
# for one within their CONNECT_TIMEOUT. A lookup holds its thread until the resolver
# answers, even after the request it served gave up, so roles share the threads max-min
# fairly (EgressProxy._resolve): one role's slow names cost every other role at most a
# wait for the next lookup to end.
RESOLVERS = 8
# A client connection's descriptors at their most: its own and its parallel dials.
DESCRIPTORS_PER_CONNECTION = 1 + CONNECT_PARALLEL
# The proxy's descriptors outside its connections, at their most: its listener (1); the
# event loop's selector and wake-up pair (3); a client turned away at the cap (1); the
# request log or hosts.json open (1); and each lookup thread's resolver socket and
# configuration file (2 each).
PROXY_DESCRIPTORS = 1 + 3 + 1 + 1 + 2 * RESOLVERS
LOG_LIMIT = 10 * 1024 * 1024
SUMMARY_KEYS = 512
# Connection-scoped headers a proxy consumes (RFC 9110 section 7.6.1), as is every
# Proxy-* header and any the client's Connection names; the origin gets its own Host and
# Connection. Expect stays: 100-continue goes end to end through a forwarding proxy.
HOP_BY_HOP = {"connection", "keep-alive", "host", "te", "trailer", "upgrade"}


def connection_cap(reserve: int) -> int:
    """The client connections this process's descriptor limit holds, each at its most,
    beside the proxy's own descriptors and the ``reserve`` the rest of the process needs.

    Past the cap a client is turned away, so the reserve is never what runs out.
    """
    soft, _ = resource.getrlimit(resource.RLIMIT_NOFILE)
    cap = (soft - reserve - PROXY_DESCRIPTORS) // DESCRIPTORS_PER_CONNECTION
    if cap < 1:
        raise SandboxUnavailable(
            f"A descriptor limit of {soft} leaves the egress proxy no connection"
        )
    return cap


def read_hosts(path: Path) -> tuple[str, ...]:
    """The owner's granted hosts in ``hosts.json``; none until the first grant.

    The sandbox writes the file and nothing a role can reach does, so one that is not a
    list of allowlist entries is ``SandboxUnavailable``: the VM's network policy cannot be
    read until a grant or revocation writes the file again.
    """
    rewrite = "grant or revoke a host with `firm network` to write it again"
    try:
        value = json.loads(Path(path).read_text())["hosts"]
    except FileNotFoundError:
        return ()
    except (ValueError, KeyError, TypeError) as exc:
        raise SandboxUnavailable(f"Invalid granted hosts file {path}; {rewrite}") from exc
    try:
        return host_entries(value)
    except ValueError as exc:
        raise SandboxUnavailable(f"Invalid granted hosts file {path}: {exc}; {rewrite}") from exc


def matches(host: str, entry: str) -> bool:
    """``*.suffix`` matches any depth of subdomain, never the bare suffix."""
    return host.endswith(entry[1:]) if entry.startswith("*.") else host == entry


def permitted(host: str, entries) -> bool:
    return any(matches(host, entry) for entry in entries)


def token(key: bytes, identity: str) -> str:
    """The proxy password of ``identity``: HMAC-SHA256 under the VM's proxy key."""
    return hmac.new(key, identity.encode(), hashlib.sha256).hexdigest()


def public_address(address: str, local_addresses=host_ipv4) -> bool:
    """A global IPv4 unicast address that is none of this host's own.

    Egress is IPv4 only, so no IPv6 spelling of an address (mapped, NAT64, 6to4, Teredo)
    can stand in for a private one.
    """
    try:
        target = ipaddress.IPv4Address(address)
    except ValueError:
        return False
    special = (target.is_multicast or target.is_private or target.is_reserved
               or target.is_loopback or target.is_link_local or target.is_unspecified)
    return target.is_global and not special and target.packed not in local_addresses()


async def resolve(host: str, port: int) -> list[str]:
    rows = await asyncio.get_running_loop().getaddrinfo(
        host, port, family=socket.AF_INET, type=socket.SOCK_STREAM
    )
    return list(dict.fromkeys(row[4][0] for row in rows))


async def connect_public(addresses, port, opener):
    """Race only already-approved addresses, within one deadline and socket bound.

    No request bytes are sent here. A slow first address must not hold up a reachable
    alternative, and every connection except the winner is closed before returning.
    """
    loop = asyncio.get_running_loop()
    addresses = tuple(dict.fromkeys(addresses))
    batches = max(1, -(-len(addresses) // CONNECT_PARALLEL))
    attempt_timeout = CONNECT_TIMEOUT / batches
    stagger = min(CONNECT_STAGGER, attempt_timeout / CONNECT_PARALLEL)
    remaining = iter(addresses)
    address = next(remaining, None)
    pending, attempts, connections = set(), [], []
    finishing = False
    winner = None
    next_start = loop.time()

    async def open_address(address):
        connection = await opener(address, port)
        if finishing:
            connection[1].close()
        else:
            connections.append(connection)
        return connection

    async def attempt(address):
        return await asyncio.wait_for(open_address(address), attempt_timeout)

    try:
        try:
            async with asyncio.timeout(CONNECT_TIMEOUT):
                while address is not None or pending:
                    if (address is not None and len(pending) < CONNECT_PARALLEL
                            and (not pending or loop.time() >= next_start)):
                        task = asyncio.create_task(attempt(address))
                        pending.add(task)
                        attempts.append(task)
                        address = next(remaining, None)
                        next_start = loop.time() + stagger
                    delay = (max(0, next_start - loop.time())
                             if address is not None and len(pending) < CONNECT_PARALLEL
                             else None)
                    done, pending = await asyncio.wait(
                        pending, timeout=delay, return_when=asyncio.FIRST_COMPLETED,
                    )
                    for task in done:
                        try:
                            winner = task.result()
                        except OSError:
                            continue
                        break
                    if winner is not None:
                        break
                if winner is None:
                    raise OSError("No reachable public address")
        finally:
            finishing = True
            for task in attempts:
                if not task.done():
                    task.cancel()
            for connection in connections:
                if connection is not winner:
                    connection[1].close()
            await asyncio.gather(*attempts, return_exceptions=True)
    except BaseException:
        if winner is not None:
            winner[1].close()
        raise
    return winner


def literal(host: str) -> bool:
    """Any spelling of an address rather than a name: ``127.1``, ``0x7f.1``, ``1.1.1.0x1``.

    The resolver would read every form ``inet_aton`` accepts as that address.
    """
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        pass
    try:
        socket.inet_aton(host)
        return True
    except (OSError, ValueError):
        return host.rsplit(".", 1)[-1].isdigit()


TOKEN = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
TARGET = re.compile(r"[\x21-\x7e]+")  # visible ASCII: urlsplit would drop a tab silently
CONTROL = re.compile(r"[\x00-\x08\x0a-\x1f\x7f]")  # in a field value; HTAB is allowed
VERSIONS = ("HTTP/1.0", "HTTP/1.1")
TLS_RECORD = 16384 + 256  # the largest TLS record a peer may send, with its expansion
HELLO_LIMIT = 64 * 1024
MAX_HELLO_RECORDS = 16
HELLO_RAW_LIMIT = HELLO_LIMIT + MAX_HELLO_RECORDS * 5  # the hello and its record headers


def parse_head(head: bytes):
    """Request line and headers, read strictly: a bare CR or LF, a control character, or
    anything else the origin could read differently, is refused, never reinterpreted."""
    lines = head.decode("latin-1").split("\r\n")
    if any("\r" in line or "\n" in line for line in lines):
        raise ValueError("Bare CR or LF in the request head")
    parts = lines[0].split(" ")
    if (len(parts) != 3 or not TOKEN.fullmatch(parts[0]) or not TARGET.fullmatch(parts[1])
            or parts[2] not in VERSIONS):
        raise ValueError("Malformed request line")
    headers = []
    for line in lines[1:]:
        if not line:
            continue
        name, separator, value = line.partition(":")
        if not separator or not TOKEN.fullmatch(name):
            raise ValueError("Malformed header")
        value = value.strip(" \t")  # Only optional whitespace, never other characters.
        if CONTROL.search(value):
            raise ValueError("Control character in a header value")
        headers.append((name, value))
    return parts[0], parts[1], parts[2], headers


def end_to_end(headers):
    """The headers an origin gets: hop-by-hop ones, every ``Proxy-*`` header and any the
    client's ``Connection`` names are removed. ``Content-Length`` stays whatever names it,
    since it frames the one body forwarded."""
    nominated = {
        option.strip(" \t").lower()
        for name, value in headers if name.lower() == "connection"
        for option in value.split(",")
    } - {"content-length"}
    return [
        (name, value) for name, value in headers
        if not ((lower := name.lower()) in HOP_BY_HOP or lower in nominated
                or lower.startswith("proxy-"))
    ]


def body_length(headers) -> int:
    """The one request body a plain-HTTP forward carries: ``Content-Length`` bytes, else none.

    Any ``Transfer-Encoding``, or more than one ``Content-Length``, could frame the body
    differently here and at the origin, so it is refused rather than interpreted.
    """
    if any(name.lower() == "transfer-encoding" for name, _ in headers):
        raise ValueError("Transfer-Encoding is not forwarded; send Content-Length")
    lengths = [value for name, value in headers if name.lower() == "content-length"]
    if len(lengths) > 1:
        raise ValueError("More than one Content-Length")
    if lengths and not re.fullmatch(r"[0-9]{1,15}", lengths[0]):
        raise ValueError("Invalid Content-Length")
    return int(lengths[0]) if lengths else 0


class NotTLS(ValueError):
    """The client's first bytes in a tunnel are not a TLS ClientHello."""


async def client_hello(reader) -> tuple[bytes, str | None]:
    """The records that carry the client's ClientHello, and the host name it asks for.

    A ClientHello may span records: at most ``MAX_HELLO_RECORDS`` of them, holding at
    most ``HELLO_LIMIT`` bytes of it, each read once.
    """
    raw, handshake = bytearray(), bytearray()
    for _ in range(MAX_HELLO_RECORDS):
        header = await reader.readexactly(5)
        length = int.from_bytes(header[3:5], "big")
        if header[0] != 22 or not tls_version(header[1:3]) or not 0 < length <= TLS_RECORD:
            raise NotTLS("Not a TLS handshake record")
        if len(raw) + len(header) + length > HELLO_RAW_LIMIT:
            raise NotTLS("ClientHello too large")
        body = await reader.readexactly(length)
        raw += header
        raw += body
        handshake += body
        if len(handshake) >= 4:
            if handshake[0] != 1:
                raise NotTLS("The first handshake message is not a ClientHello")
            needed = 4 + int.from_bytes(handshake[1:4], "big")
            if needed > HELLO_LIMIT:
                raise NotTLS("ClientHello too large")
            if len(handshake) >= needed:
                return bytes(raw), server_name(bytes(handshake[4:needed]))
    raise NotTLS("ClientHello spread over too many records")


def tls_version(version: bytes) -> bool:
    """SSL 3.0 to TLS 1.3's (3, 4), as record layers and ClientHellos may name them."""
    return version[0] == 3 and version[1] <= 4


class _Fields:
    """Strict reading of TLS structures: every length must fit inside what encloses it."""

    def __init__(self, data: bytes):
        self.data, self.position = data, 0

    def take(self, size: int) -> bytes:
        end = self.position + size
        if end > len(self.data):
            raise NotTLS("A ClientHello length overruns its structure")
        chunk, self.position = self.data[self.position:end], end
        return chunk

    def number(self, size: int) -> int:
        return int.from_bytes(self.take(size), "big")

    def vector(self, size: int) -> _Fields:
        """A field prefixed by its length in ``size`` bytes."""
        return _Fields(self.take(self.number(size)))

    def done(self) -> bool:
        return self.position == len(self.data)

    def end(self, what: str) -> None:
        if not self.done():
            raise NotTLS(f"{what} does not match its declared length")


def server_name(hello: bytes) -> str | None:
    """The ``host_name`` in a ClientHello's server_name extension, lowercase, or ``None``.

    Any length that overruns its enclosing structure, or leaves bytes over inside it,
    raises ``NotTLS``: the proxy and the origin must never parse different names.
    """
    fields = _Fields(hello)
    if not tls_version(fields.take(2)):  # client_version
        raise NotTLS("Not a TLS ClientHello version")
    fields.take(32)  # random
    fields.vector(1)  # session_id
    fields.vector(2)  # cipher_suites
    fields.vector(1)  # compression_methods
    if fields.done():
        return None  # no extensions
    extensions = fields.vector(2)
    fields.end("The ClientHello")
    found = None
    while not extensions.done():
        kind, data = extensions.number(2), extensions.vector(2)
        if kind != 0:
            continue
        if found is not None:
            raise NotTLS("More than one server_name extension")
        listing = data.vector(2)
        data.end("The server_name extension")
        if listing.done():
            raise NotTLS("An empty server_name list")
        while not listing.done():
            name_type, name = listing.number(1), listing.vector(2)
            if name_type != 0 or found is not None:
                raise NotTLS("server_name holds something other than one host name")
            try:
                found = name.take(len(name.data)).decode("ascii").lower().removesuffix(".")
            except UnicodeDecodeError as exc:
                raise NotTLS("A server name that is not ASCII") from exc
            if not found:
                raise NotTLS("An empty server name")
    return found


def parse_target(method: str, target: str):
    """``(scheme, host, port, path)`` of a CONNECT authority or an absolute ``http://`` URL."""
    if method == "CONNECT":
        parts = urlsplit("//" + target)
        if parts.path or parts.query or parts.fragment or parts.username is not None:
            raise ValueError("CONNECT takes host:port")
        scheme, path = "https", None
    else:
        parts = urlsplit(target)
        if parts.scheme.lower() != "http" or not parts.netloc:
            raise ValueError("Send CONNECT for HTTPS, or an absolute http:// URL")
        if parts.username is not None:
            raise ValueError("Credentials in a request URL are not forwarded")
        scheme = "http"
        path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
    try:
        port = parts.port
    except ValueError:
        raise ValueError("Invalid port") from None
    if port is None:
        if method == "CONNECT":
            raise ValueError("CONNECT takes host:port")
        port = PORTS["http"]
    host = (parts.hostname or "").removesuffix(".")  # One root dot, never more.
    if not host:
        raise ValueError("Missing host")
    return scheme, host, port, path


def response(status: int, message: str, headers=()) -> bytes:
    body = (message + "\n").encode()
    lines = [
        f"HTTP/1.1 {status} {HTTPStatus(status).phrase}",
        "Content-Type: text/plain; charset=utf-8",
        f"Content-Length: {len(body)}",
        "Connection: close",
        *(f"{name}: {value}" for name, value in headers),
    ]
    return ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1") + body


async def respond(writer, status: int, message: str, headers=()):
    writer.write(response(status, message, headers))
    await writer.drain()


AT_CAPACITY = response(503, "The egress proxy is at its connection limit")


async def pipe(reader, writer, counts, key, activity) -> bool:
    """Copy until end of stream; True for a clean end, False for a broken connection.

    ``activity[0]`` is the loop time of the last bytes either way, for the idle watch.
    """
    loop = asyncio.get_running_loop()
    try:
        while chunk := await reader.read(65536):
            activity[0] = loop.time()
            counts[key] += len(chunk)
            writer.write(chunk)
            await writer.drain()
        if writer.can_write_eof() and not writer.is_closing():
            writer.write_eof()
        return True
    except OSError:
        if counts.get("reason") is None:
            counts["reason"] = "relay_error"
        return False


async def idle_watch(activity, idle) -> None:
    """Return once no bytes have moved either way for ``idle`` seconds."""
    loop = asyncio.get_running_loop()
    while (remaining := activity[0] + idle - loop.time()) > 0:
        await asyncio.sleep(remaining)


class RequestLog:
    """One JSON line per request; the previous file is kept, so both stay under ``limit``."""

    def __init__(self, path: Path, limit=LOG_LIMIT):
        self.path, self.limit = Path(path), limit
        self.previous = self.path.with_name(self.path.name + ".1")

    def write(self, record: dict) -> None:
        line = (json.dumps(record) + "\n").encode()
        try:
            if self.path.exists() and self.path.stat().st_size + len(line) > self.limit // 2:
                self.path.replace(self.previous)
            fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
            with os.fdopen(fd, "ab") as stream:
                stream.write(line)
        except OSError:
            pass  # Observation failure must not break or refuse a request.


def _bounded_host(host: str) -> str:
    """``host`` as records keep it: a valid name whole, anything else cut to the longest a
    name can be (253) with every character outside visible ASCII masked.

    A request names whatever host it likes, credentials or not; kept whole, a few long
    ones would outgrow every reader of the summary.
    """
    return re.sub(r"[^\x21-\x7e]", "?", host[:253])


def _count(counts: dict, key, change: int) -> None:
    """Add ``change`` to ``counts[key]``, keeping no key at zero."""
    value = counts.get(key, 0) + change
    if value:
        counts[key] = value
    else:
        del counts[key]


class FairTable:
    """At most ``capacity`` rows, shared max-min fairly between partitions; O(1) per call.

    Any partition may fill every free slot. Once full, a new row takes the least recently
    used row of the largest partition in the most expendable tier present (the highest
    ``tier`` number), or its own partition's when that is the largest. A row never
    displaces one in a more important tier; it is refused instead.
    """

    def __init__(self, capacity: int):
        if capacity < 1:
            raise ValueError("A table needs room for at least one row")
        self.capacity = capacity
        self._rows = {}  # key -> value
        self._place = {}  # key -> partition
        self._members = {}  # partition -> {key: None}, least recently used first
        self._tier = {}  # partition -> tier
        self._sizes = {}  # tier -> {size: {partition: None}}
        self._largest = {}  # tier -> the size of its largest partition
        self._tier_rows = {}  # tier -> rows in it

    def __len__(self) -> int:
        return len(self._rows)

    def get(self, key):
        return self._rows.get(key)

    def values(self):
        return self._rows.values()

    def size(self, partition) -> int:
        return len(self._members.get(partition, ()))

    def oldest(self, partition):
        """The partition's least recently used key."""
        return next(iter(self._members[partition]))

    def touch(self, key) -> None:
        """Mark ``key`` as just used."""
        members = self._members[self._place[key]]
        del members[key]
        members[key] = None

    def add(self, key, value, partition, tier=0):
        """Insert a new ``key``: ``(added, displaced)``, ``displaced`` the value given up
        to make room, if any."""
        displaced = None
        if len(self._rows) >= self.capacity:
            victim = self._victim(partition, tier)
            if victim is None:
                return False, None
            displaced = self.remove(victim)
        self._insert(key, value, partition, tier)
        return True, displaced

    def remove(self, key):
        partition, value = self._place.pop(key), self._rows.pop(key)
        members, tier = self._members[partition], self._tier[partition]
        del members[key]
        self._resized(partition, tier, len(members) + 1, len(members))
        self._tier_rows[tier] -= 1
        if not members:
            del self._members[partition], self._tier[partition]
        return value

    def move(self, key, partition, tier=0) -> None:
        """Put ``key`` in another partition, as just used; the table's size is unchanged."""
        self._insert(key, self.remove(key), partition, tier)

    def _insert(self, key, value, partition, tier):
        members = self._members.setdefault(partition, {})
        self._tier[partition] = tier
        members[key] = None
        self._rows[key], self._place[key] = value, partition
        self._resized(partition, tier, len(members) - 1, len(members))
        self._tier_rows[tier] = self._tier_rows.get(tier, 0) + 1

    def _victim(self, partition, tier):
        expendable = max(level for level, rows in self._tier_rows.items() if rows)
        if expendable < tier:
            return None
        largest = self._largest[expendable]
        if expendable == tier and self.size(partition) >= largest:
            return self.oldest(partition)
        return self.oldest(next(iter(self._sizes[expendable][largest])))

    def _resized(self, partition, tier, old, new):
        """Keep each tier's partitions grouped by size; sizes change by one at a time."""
        sizes = self._sizes.setdefault(tier, {})
        if old:
            group = sizes[old]
            del group[partition]
            if not group:
                del sizes[old]
        if new:
            sizes.setdefault(new, {})[partition] = None
        largest = self._largest.get(tier, 0)
        if new > largest or (old == largest and old not in sizes):
            self._largest[tier] = new


class Summary:
    """Requests, denials and bytes by (role, host), within ``capacity`` rows.

    Roles share the rows max-min fairly: one role alone may fill them all, and a role
    with fewer rows takes the least recently seen row of the role with the most. Requests
    without valid credentials share a small lane of their own, so they can never crowd
    the roles out.
    """

    def __init__(self, capacity=SUMMARY_KEYS):
        self.capacity = capacity
        self.unknown_lane = min(32, max(1, capacity // 16))
        self.rows = FairTable(capacity)
        self.overflow = 0
        self.started = time.time()
        self.lock = threading.Lock()

    def request(self, role: str, host: str, allowed: bool, listed: bool) -> None:
        """One request; ``listed`` says whether enforce mode would admit its host, which
        observe mode's ``allowed`` does not."""
        key = (role, _bounded_host(host))
        with self.lock:
            row = self.rows.get(key)
            if row is None:
                if role == UNKNOWN and self.rows.size(UNKNOWN) >= self.unknown_lane:
                    self.overflow += self.rows.remove(self.rows.oldest(UNKNOWN))["requests"]
                row = {
                    "role": role, "host": key[1], "listed": listed, "requests": 0,
                    "denied": 0, "unlisted": 0, "bytes_up": 0, "bytes_down": 0,
                    "last_seen": 0.0,
                }
                _, displaced = self.rows.add(key, row, role)
                if displaced is not None:
                    self.overflow += displaced["requests"]
            else:
                self.rows.touch(key)
            row["requests"] += 1
            row["denied"] += not allowed
            row["unlisted"] += not listed
            row["listed"] = listed
            row["last_seen"] = time.time()

    def transfer(self, role: str, host: str, up: int, down: int) -> None:
        key = (role, _bounded_host(host))
        with self.lock:
            row = self.rows.get(key)
            if row is not None:
                self.rows.touch(key)
                row["bytes_up"] += up
                row["bytes_down"] += down
                row["last_seen"] = time.time()

    def snapshot(self) -> dict:
        with self.lock:
            return {
                "observed_at": time.time(),
                "since": self.started,
                # Requests of (role, host) rows given up to make room: counted, not shown.
                "overflow": self.overflow,
                "entries": [dict(row) for row in self.rows.values()],
            }


class EgressProxy:
    """The proxy of one VM. With ``key`` every request names its role with credentials
    (the Linux VM); with ``role`` every request is that role's (the Mac).

    ``mode`` ``observe`` allows every host and still logs and summarizes; port, address
    and credential checks hold in both modes. ``baseline`` is the shipped list enforce
    mode starts from: ``PROVIDER_BASELINE_HOSTS`` alone for a firm without the tooling
    tranche. ``resolver``, ``acceptable`` and ``opener`` are the network seams tests
    replace. ``reserve`` is the descriptors the rest of the process needs; the
    connection cap is what the descriptor limit holds beside them, fixed at ``start``.
    """

    def __init__(
        self, *, port, log: RequestLog, mode="observe", allow_hosts=(), key=None, role=None,
        hosts_path=None, address="127.0.0.1", resolver=resolve,
        acceptable=public_address, opener=asyncio.open_connection, idle=IDLE_TIMEOUT,
        baseline=BASELINE_HOSTS, reserve=0,
    ):
        if mode not in EGRESS_MODES:
            raise ValueError(f"Unknown egress mode: {mode}")
        if (key is None) == (role is None):
            raise ValueError("The proxy needs a key for role credentials, or one fixed role")
        self.address, self.port, self.mode = address, port, mode
        self.key, self.role, self.log = key, role, log
        self.configured = tuple(baseline) + tuple(allow_hosts)
        self.granted = ()
        self.resolver, self.acceptable, self.opener = resolver, acceptable, opener
        self.idle = idle
        self.summary = Summary()
        self.reserve = reserve
        self.capacity = None  # Set by start(), from the limit then in force.
        self.connections = 0
        # The lookup threads: each role's held and waiting lookups, and the condition a
        # waiting lookup is woken on when either changes (made on the loop).
        self._held, self._waiting, self._turns = {}, {}, None
        self.error = None
        self._loop = self._thread = None
        # Every open relay's task and its record, so a revocation can end it.
        self._relays = {}
        # hosts.json on disk is the authority for the granted hosts.
        self.hosts_path = None if hosts_path is None else Path(hosts_path)
        self._hosts_seen = object()  # the file's (mtime, size, inode) last read
        self.hosts_error = None
        self._hosts_lock = threading.Lock()

    def refresh(self, *, force=False) -> None:
        """Read ``hosts.json`` again if it changed since the last read (one stat).

        A file that cannot be read or validated keeps the previous list; ``hosts_error``
        says why, logged once until the file is good again. The file's version is
        remembered only once it has been read, so the next check retries a failed read.
        Requests and a once-a-second timer both come through here.
        """
        if self.hosts_path is None:
            return
        with self._hosts_lock:
            try:
                info = self.hosts_path.stat()
                seen = (info.st_mtime_ns, info.st_size, info.st_ino)
            except FileNotFoundError:
                seen = None
            except OSError as exc:
                seen = exc  # Never equal to a remembered version: retried next time.
            if seen == self._hosts_seen and not force:
                return
            try:
                hosts = read_hosts(self.hosts_path)
            except (OSError, SandboxUnavailable) as exc:
                if str(exc) != self.hosts_error:
                    LOGGER.warning("Keeping the previous granted hosts: %s", exc)
                self.hosts_error = str(exc)
                return
            self._hosts_seen = seen
            self.hosts_error = None
            if hosts != self.granted:
                self.set_granted(hosts)

    def set_granted(self, hosts) -> None:
        """Replace the granted hosts; open relays to a host no longer allowed are closed."""
        self.granted = tuple(hosts)
        self._close_relays("revoked", lambda record: not self.allowed(record["host"]))

    def close_relays(self) -> None:
        """End every open relay: egress was cut off."""
        self._close_relays("egress_off", lambda record: True)

    def _close_relays(self, reason, condition):
        def close():
            for task, record in list(self._relays.items()):
                if condition(record):
                    record["reason"] = reason
                    task.cancel()

        loop = self._loop
        if loop is not None and loop.is_running():
            try:
                loop.call_soon_threadsafe(close)
            except RuntimeError:
                pass  # The loop closed meanwhile, and its relays with it.

    def listed(self, host: str) -> bool:
        """Whether the host is on the firm's list, as enforce mode decides it."""
        return permitted(host, self.configured + self.granted)

    def allowed(self, host: str) -> bool:
        return self.mode == "observe" or self.listed(host)

    @property
    def alive(self) -> bool:
        return bool(self._thread and self._thread.is_alive() and self.error is None)

    def start(self) -> None:
        self.capacity = connection_cap(self.reserve)
        bound = threading.Event()

        def run():
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            loop.set_default_executor(
                ThreadPoolExecutor(max_workers=RESOLVERS, thread_name_prefix="egress-resolve")
            )
            listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                listener.bind((self.address, self.port))
                listener.listen(socket.SOMAXCONN)
                listener.setblocking(False)
            except BaseException as exc:
                self.error = exc
                listener.close()
                loop.close()
                bound.set()
                return
            self.port = listener.getsockname()[1]
            self._loop = loop
            self._held, self._waiting, self._turns = {}, {}, asyncio.Condition()
            loop.create_task(self._accept(listener))
            # Idle tunnels make no requests: a timer keeps the grants they hold current.
            loop.create_task(self._watch_hosts())
            bound.set()
            try:
                loop.run_forever()
            except BaseException as exc:
                self.error = exc
            finally:
                tasks = asyncio.all_tasks(loop)  # The accept loop's among them.
                for task in tasks:
                    task.cancel()
                loop.run_until_complete(asyncio.gather(*tasks, return_exceptions=True))
                listener.close()
                # Transports the cancelled tasks closed finish closing on the next pass.
                loop.run_until_complete(asyncio.sleep(0))
                loop.close()

        self._thread = threading.Thread(target=run, name="egress-proxy", daemon=True)
        self._thread.start()
        bound.wait()
        if self.error is not None:
            # A host failure (the port is taken) is this start's SandboxUnavailable; a
            # bug in binding passes as itself.
            where = f"{self.address}:{self.port}"
            with failing_as_unavailable(f"Egress proxy cannot listen on {where}"):
                raise self.error

    async def _watch_hosts(self) -> None:
        """Re-check ``hosts.json`` every ``HOSTS_CHECK`` seconds, as each request does."""
        while True:
            await asyncio.sleep(HOSTS_CHECK)
            try:
                self.refresh()
            except Exception:  # A failed check must not end the checks that follow.
                LOGGER.exception("Granted hosts check failed")

    def stop(self) -> None:
        loop, thread = self._loop, self._thread
        if loop is None or thread is None or not thread.is_alive():
            return
        try:
            loop.call_soon_threadsafe(loop.stop)
        except RuntimeError:
            return  # The loop already closed.
        thread.join(timeout=5)

    # ---- one connection --------------------------------------------------------------

    async def _accept(self, listener: socket.socket) -> None:
        """Admit each client the listener queues, for as long as the proxy runs."""
        loop = asyncio.get_running_loop()
        while True:
            try:
                client, _ = await loop.sock_accept(listener)
            except OSError as exc:
                if exc.errno in (errno.EMFILE, errno.ENFILE):
                    # The cap keeps the proxy inside its limit, so only the system's table,
                    # or a limit lowered under the proxy, can be out, and nothing here
                    # frees a descriptor. The client stays queued: take it at the next
                    # hosts check rather than spin on it.
                    LOGGER.warning("Out of descriptors outside the proxy's cap: %s", exc)
                    await asyncio.sleep(HOSTS_CHECK)
                continue  # Otherwise the client went away before its turn came.
            self._admit(client)

    def _admit(self, client: socket.socket) -> asyncio.Task | None:
        """Serve ``client`` within the cap, or answer 503 and close it at once.

        A client is counted from its accept to its socket's close, so the proxy never holds
        more connections than its cap; one turned away is never read or waited on, so it
        holds its descriptor only for this call.
        """
        if self.connections >= self.capacity:
            client.setblocking(False)
            try:
                client.send(AT_CAPACITY)  # A fresh socket's buffer holds it whole.
            except OSError:
                pass
            client.close()
            return None
        self.connections += 1
        return asyncio.get_running_loop().create_task(self._serve(client))

    async def _serve(self, client: socket.socket):
        """One admitted client, until its socket has closed; then its slot is free."""
        try:
            try:
                reader, writer = await asyncio.open_connection(sock=client, limit=HEAD_LIMIT)
            except OSError:
                client.close()
                return
            except BaseException:
                client.close()
                raise
            await self._converse(reader, writer)
        finally:
            self.connections -= 1

    async def _converse(self, reader, writer):
        cancelled = False
        try:
            await self._exchange(reader, writer)
        except OSError:
            pass  # The client went away; its record, if any, was already written.
        except asyncio.CancelledError:
            cancelled = True  # A revocation, a cutoff or the proxy's stop.
            raise
        finally:
            # The connection stays counted until its socket has closed: asyncio closes it
            # only once the client has read what is still buffered, so a client that stops
            # reading would otherwise hold a descriptor the cap no longer sees. A slow
            # reader gets ``idle`` to take the tail of its answer, then the socket goes.
            writer.close()
            if cancelled:
                writer.transport.abort()  # The stop must not wait on any client.
            else:
                try:
                    await asyncio.wait_for(writer.wait_closed(), self.idle)
                except (TimeoutError, OSError):
                    writer.transport.abort()
                except asyncio.CancelledError:
                    writer.transport.abort()
                    raise

    def _identity(self, headers):
        """The role named by valid credentials, or ``None``."""
        if self.role is not None:
            return self.role
        values = [value for name, value in headers if name.lower() == "proxy-authorization"]
        if len(values) != 1:
            return None
        scheme, _, encoded = values[0].partition(" ")
        if scheme.lower() != "basic":
            return None
        try:
            user, separator, secret = (
                base64.b64decode(encoded.strip(), validate=True).decode().partition(":")
            )
        except (binascii.Error, UnicodeDecodeError):
            return None
        if not separator:
            return None
        try:
            identifier(user)
        except ValueError:
            return None
        return user if hmac.compare_digest(secret, token(self.key, user)) else None

    def _finish(self, record):
        self.summary.transfer(record["role"], record["host"], record["bytes_up"],
                              record["bytes_down"])
        self.log.write(record)

    def _refuse(self, record, reason):
        record["reason"] = reason
        self.summary.request(record["role"], record["host"], record["allowed"], record["listed"])
        self.log.write(record)

    async def _resolve(self, role, host, port):
        """``host``'s addresses, looked up on one of the ``RESOLVERS`` lookup threads.

        Roles share the threads max-min fairly, as ``FairTable`` shares rows: a free thread
        goes to the waiting role that holds the fewest, so one role alone may use them all,
        and a role that asks while others hold them all has the next one to come free. A
        thread, unlike a row, cannot be taken back: it is held until the resolver answers,
        not until this request stops waiting, so a request that gave up still occupies one.
        """
        turns = self._turns
        async with turns:
            _count(self._waiting, role, 1)
            try:
                await turns.wait_for(lambda: self._may_start(role))
            finally:
                # Wakes the others: one gone from the waiting may leave another the fewest.
                _count(self._waiting, role, -1)
                turns.notify_all()
            _count(self._held, role, 1)
            lookup = asyncio.ensure_future(self._lookup(role, host, port))
        # Retrieved, so a lookup no request awaits any more stays quiet.
        lookup.add_done_callback(lambda done: done.cancelled() or done.exception())
        return await asyncio.shield(lookup)

    def _may_start(self, role) -> bool:
        """Whether a lookup of ``role`` may take a thread: one is free, and no waiting role
        holds fewer than ``role`` does."""
        held = self._held.get(role, 0)
        return sum(self._held.values()) < RESOLVERS and all(
            self._held.get(other, 0) >= held for other in self._waiting
        )

    async def _lookup(self, role, host, port):
        """One lookup on a thread ``role`` holds, given back when the resolver answers."""
        try:
            return await self.resolver(host, port)
        finally:
            async with self._turns:
                _count(self._held, role, -1)
                self._turns.notify_all()

    async def _deny(self, writer, record, status, reason, message, headers=()):
        self._refuse(record, reason)
        await respond(writer, status, message, headers)

    async def _exchange(self, reader, writer):
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), HEAD_TIMEOUT)
        except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, TimeoutError):
            return  # No request: nothing to attribute or log.
        try:
            method, target, version, headers = parse_head(head)
            scheme, host, port, path = parse_target(method, target)
            length = 0 if method == "CONNECT" else body_length(headers)
        except ValueError as exc:
            await respond(writer, 400, str(exc))
            return
        self.refresh()
        record = {
            "time": datetime.now(UTC).isoformat(), "role": UNKNOWN, "host": _bounded_host(host),
            "port": port, "allowed": False, "listed": self.listed(host), "bytes_up": 0,
            "bytes_down": 0, "reason": None,
        }
        role = self._identity(headers)
        if role is None:
            return await self._deny(
                writer, record, 407, "credentials", "Proxy credentials are missing or wrong",
                [("Proxy-Authenticate", 'Basic realm="firm"')],
            )
        record["role"] = role
        record["listed"] = self.listed(host)
        if port != PORTS[scheme]:
            return await self._deny(
                writer, record, 403, "port", f"Only {scheme} on port {PORTS[scheme]} is allowed"
            )
        if literal(host):
            return await self._deny(
                writer, record, 403, "literal_address", "Use a host name, not an address"
            )
        try:
            hostname(host)
        except ValueError:
            return await self._deny(
                writer, record, 400, "bad_host", f"Invalid host: {record['host']}"
            )
        if not self.allowed(host):
            return await self._deny(
                writer, record, 403, "not_allowed", f"Host not allowed by the firm: {host}"
            )
        record["allowed"] = True
        # Revocation also reaches DNS and connection attempts, before any bytes go out.
        task, counted, logged = asyncio.current_task(), False, False
        upstream_writer = None
        self._relays[task] = record
        try:
            try:
                addresses = await asyncio.wait_for(
                    self._resolve(role, host, port), CONNECT_TIMEOUT
                )
            except (OSError, TimeoutError):
                logged = True
                return await self._deny(writer, record, 502, "unresolved", f"Cannot resolve {host}")
            public = [address for address in addresses if self.acceptable(address)]
            if not public:
                record["allowed"], logged = False, True
                return await self._deny(
                    writer, record, 403, "private_address",
                    f"{host} resolves only to private or host addresses",
                )
            try:
                upstream_reader, upstream_writer = await connect_public(public, port, self.opener)
            except (OSError, TimeoutError):
                logged = True
                return await self._deny(writer, record, 502, "unreachable", f"Cannot reach {host}")
            self.refresh()
            if not self.allowed(host):
                record["allowed"], logged = False, True
                return await self._deny(
                    writer, record, 403, "revoked", f"Host grant revoked: {host}",
                )
            if method == "CONNECT":
                writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
                await writer.drain()
                # The first ClientHello's cleartext SNI must be the CONNECT host. The proxy
                # does not see inside TLS: an Encrypted Client Hello's inner name goes
                # unchecked. It is not refused, since browsers send a GREASE one in every
                # hello; the address dialled is still the one resolved for the host.
                try:
                    first, name = await asyncio.wait_for(client_hello(reader), CONNECT_TIMEOUT)
                except (NotTLS, asyncio.IncompleteReadError, TimeoutError):
                    reason = "not_tls"
                else:
                    reason = None if name == host else "sni_mismatch"
                    # The grant may have gone while the client was sending its hello.
                    if reason is None and not self.allowed(host):
                        reason = "revoked"
                if reason is not None:
                    record["allowed"], logged = False, True
                    return self._refuse(record, reason)
            self.summary.request(role, host, True, record["listed"])
            counted = True
            if method == "CONNECT":
                record["bytes_up"] += len(first)
                upstream_writer.write(first)
                await upstream_writer.drain()
                await self._relay(reader, writer, upstream_reader, upstream_writer, record)
            else:
                await self._forward(
                    reader, writer, upstream_reader, upstream_writer, record,
                    f"{method} {path} {version}", headers, length,
                )
        except OSError:
            # A reset or broken pipe is an interrupted exchange, even when
            # some bytes already reached the client. Never replay the request.
            if record["reason"] is None:
                record["reason"] = "relay_error"
        except asyncio.CancelledError:
            # A revocation or cutoff ends the relay; its record says which. Before any
            # byte was forwarded, it is a refusal.
            if record["reason"] is None:
                record["reason"] = "closed"
            if not counted and not logged:
                record["allowed"], counted = False, True
                self.summary.request(role, host, False, record["listed"])
            raise
        finally:
            self._relays.pop(task, None)
            if upstream_writer is not None:
                # The exchange is over, so bytes the origin never took are dropped: a
                # graceful close would hold the socket open until an origin that stopped
                # reading reads again, which it may never do.
                if upstream_writer.transport.get_write_buffer_size():
                    upstream_writer.transport.abort()
                else:
                    upstream_writer.close()
            if not logged:
                if not counted:
                    self.summary.request(role, host, record["allowed"], record["listed"])
                self._finish(record)

    async def _forward(self, reader, writer, upstream_reader, upstream_writer, record,
                       request_line, headers, length):
        """Exactly one request: its head, then ``length`` body bytes; then only the answer.

        The answer is relayed while the body uploads, so ``100 Continue`` and an early
        refusal reach the client. Nothing the client sends after the body reaches the
        origin, so a pipelined second request, to whatever host it names, is never
        forwarded.
        """
        host, port = record["host"], record["port"]
        authority = host if port == PORTS["http"] else f"{host}:{port}"
        lines = [
            request_line, f"Host: {authority}",
            *(f"{name}: {value}" for name, value in end_to_end(headers)),
            "Connection: close",
        ]
        head = ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1")
        activity = [asyncio.get_running_loop().time()]
        down = asyncio.create_task(pipe(upstream_reader, writer, record, "bytes_down", activity))
        up = asyncio.create_task(
            self._upload(reader, upstream_writer, record, head, length, activity)
        )
        await self._until_done(down, up, activity, record)

    async def _upload(self, reader, upstream_writer, record, head, length, activity) -> bool:
        """The request head and exactly ``length`` body bytes; True once all were sent.

        Every read from the client and every wait for the origin to take bytes is bounded
        by the idle time, so neither side can hold the upload open forever.
        """
        loop = asyncio.get_running_loop()
        try:
            record["bytes_up"] += len(head)
            upstream_writer.write(head)
            await asyncio.wait_for(upstream_writer.drain(), self.idle)
            remaining = length
            while remaining:
                chunk = await asyncio.wait_for(reader.read(min(65536, remaining)), self.idle)
                if not chunk:
                    return False  # The client went away mid-body: no complete request.
                activity[0] = loop.time()
                remaining -= len(chunk)
                record["bytes_up"] += len(chunk)
                upstream_writer.write(chunk)
                await asyncio.wait_for(upstream_writer.drain(), self.idle)
                activity[0] = loop.time()
            return True
        except TimeoutError:
            if record["reason"] is None:  # A revocation or cutoff keeps its own reason.
                record["reason"] = "idle"
            return False
        except OSError:
            if record["reason"] is None:
                record["reason"] = "relay_error"
            return False

    async def _relay(self, reader, writer, upstream_reader, upstream_writer, record):
        activity = [asyncio.get_running_loop().time()]
        up = asyncio.create_task(pipe(reader, upstream_writer, record, "bytes_up", activity))
        down = asyncio.create_task(pipe(upstream_reader, writer, record, "bytes_down", activity))
        await self._until_done(down, up, activity, record)

    async def _until_done(self, down, up, activity, record):
        """Wait for the answer to end, a broken client, or ``idle`` seconds of silence.

        A client that half-closed cleanly still waits for its answer.
        """
        watch = asyncio.create_task(idle_watch(activity, self.idle))
        tasks = {task for task in (up, down, watch) if task is not None}
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            if up is not None and up.done() and not down.done() and up.result():
                await asyncio.wait({down, watch}, return_when=asyncio.FIRST_COMPLETED)
            if watch.done() and not down.done() and record["reason"] is None:
                record["reason"] = "idle"
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
