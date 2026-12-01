"""The egress proxy on loopback: allowlist, credentials, framing, SNI, revocation, records.

Names resolve through a fake resolver and every upstream connection lands on a loopback
server: an echo server for tunnels, or an origin that answers with what it received for
plain HTTP. Nothing leaves this machine.
"""

import asyncio
import base64
import json
import queue
import socket
import socketserver
import threading
import time

import pytest

from firm_sandbox.egress_proxy import (
    BASELINE_HOSTS,
    PROVIDER_BASELINE_HOSTS,
    RESOLVERS,
    TOOLING_BASELINE_HOSTS,
    EgressProxy,
    NotTLS,
    RequestLog,
    Summary,
    client_hello,
    connect_public,
    literal,
    matches,
    permitted,
    pipe,
    public_address,
    token,
)
from firm_sandbox.errors import SandboxUnavailable
from firm_sandbox.firm_paths import FirmDirectory
from firm_sandbox.models import Config

KEY = bytes(range(32))
PUBLIC = "93.184.216.34"
NAMES = {
    "api.anthropic.com": [PUBLIC],
    "pypi.org": [PUBLIC],
    "storage.googleapis.com": [PUBLIC],
    "a.b.example.com": [PUBLIC],
    "example.com": [PUBLIC],
    "unlisted.example": [PUBLIC],
    "private.example": ["10.0.0.5", "127.0.0.1"],
    "mixed.example": ["10.0.0.5", PUBLIC],
}


class Echo(socketserver.BaseRequestHandler):
    def handle(self):
        while data := self.request.recv(65536):
            self.request.sendall(data)


class Origin(socketserver.BaseRequestHandler):
    """An HTTP origin that answers with every byte it received before going quiet."""

    received = []

    def handle(self):
        self.request.settimeout(0.3)
        data = b""
        try:
            while chunk := self.request.recv(65536):
                data += chunk
        except TimeoutError:
            pass
        Origin.received.append(data)
        self.request.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n" % len(data) + data)


class Stall(socketserver.BaseRequestHandler):
    """An origin that takes the request and never answers."""

    def handle(self):
        while self.request.recv(65536):
            pass


class Continue(socketserver.BaseRequestHandler):
    """An origin that says 100 Continue after the head, then answers with the body."""

    def handle(self):
        data = b""
        while b"\r\n\r\n" not in data:
            data += self.request.recv(65536)
        head, body = data.split(b"\r\n\r\n", 1)
        length = int(next(line.split(b":")[1] for line in head.split(b"\r\n")
                          if line.lower().startswith(b"content-length")))
        self.request.sendall(b"HTTP/1.1 100 Continue\r\n\r\n")
        while len(body) < length:
            body += self.request.recv(65536)
        self.request.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n" % len(body) + body)


RELEASE = threading.Event()  # Set once a test is over: lets held origins go.


class Deaf(socketserver.BaseRequestHandler):
    """An origin that accepts the connection and never reads from it."""

    def handle(self):
        RELEASE.wait(10)


def serve(handler):
    server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), handler)
    server.daemon_threads = True
    server.block_on_close = False
    threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
    return server


@pytest.fixture
def servers():
    Origin.received = []
    RELEASE.clear()
    running = {"echo": serve(Echo), "origin": serve(Origin), "stall": serve(Stall),
               "continue": serve(Continue), "deaf": serve(Deaf)}
    yield {name: server.server_address[1] for name, server in running.items()}
    RELEASE.set()
    for server in running.values():
        server.shutdown()
        server.server_close()


@pytest.fixture
def start(tmp_path, servers):
    dialed, proxies = [], []

    async def resolver(host, port):
        if host not in NAMES:
            raise socket.gaierror(socket.EAI_NONAME, "unknown")
        return NAMES[host]

    def launch(upstream=None, **options):
        async def opener(address, port):
            dialed.append((address, port))
            # Tunnels reach the echo server and plain HTTP the origin, unless named.
            name = upstream or ("echo" if port == 443 else "origin")
            return await asyncio.open_connection("127.0.0.1", servers[name])

        proxy = EgressProxy(**{
            "port": 0, "log": RequestLog(tmp_path / "egress.jsonl"), "key": KEY,
            "resolver": resolver, "opener": opener,
            "acceptable": lambda address: public_address(address, local_addresses=set),
            "mode": "enforce",
            **options,
        })
        proxy.start()
        proxy.dialed = dialed
        proxies.append(proxy)
        return proxy

    yield launch
    for proxy in proxies:
        proxy.stop()


def credentials(role, secret=None):
    value = f"{role}:{secret or token(KEY, role)}".encode()
    return b"Proxy-Authorization: Basic " + base64.b64encode(value) + b"\r\n"


def size(data, width=2):
    return len(data).to_bytes(width, "big") + data


def hello(name=None, *, records=1, extensions=None):
    """A minimal TLS ClientHello, an unrelated extension before its server_name; or one
    carrying exactly the ``extensions`` bytes given."""
    if extensions is None:
        extensions = b"\x00\x0b\x00\x02\x01\x00"
        if name is not None:
            names = size(b"\x00" + size(name.encode()))
            extensions += b"\x00\x00" + size(names)
    body = (b"\x03\x03" + bytes(32) + b"\x00" + b"\x00\x02\x13\x01" + b"\x01\x00"
            + size(extensions))
    handshake = b"\x01" + len(body).to_bytes(3, "big") + body
    bounds = [len(handshake) * index // records for index in range(records + 1)]
    return b"".join(
        b"\x16\x03\x01" + size(handshake[start:end])
        for start, end in zip(bounds, bounds[1:], strict=False)
    )


ENTRY = b"\x00" + size(b"api.anthropic.com")  # one host_name entry of a server_name list
MALFORMED = {
    # An extension that declares more bytes than the extensions block holds.
    "extension_overrun": hello(extensions=b"\x00\x00\xff\xff" + size(ENTRY)),
    # A server_name list longer, or shorter, than the extension's contents.
    "list_longer": hello(extensions=b"\x00\x00" + size((len(ENTRY) + 3).to_bytes(2, "big")
                                                       + ENTRY)),
    "list_shorter": hello(extensions=b"\x00\x00" + size((len(ENTRY) - 3).to_bytes(2, "big")
                                                        + ENTRY)),
    # A host name whose declared length runs past the list that holds it.
    "name_truncated": hello(extensions=b"\x00\x00" + size(size(
        b"\x00" + (20).to_bytes(2, "big") + b"api.a"
    ))),
    # Two names in the one list, or two server_name extensions.
    "two_names": hello(extensions=b"\x00\x00" + size(size(ENTRY + ENTRY))),
    "two_extensions": hello(extensions=(b"\x00\x00" + size(size(ENTRY))) * 2),
}


def read_head(connection):
    data = b""
    while b"\r\n\r\n" not in data:
        chunk = connection.recv(1)
        if not chunk:
            break
        data += chunk
    return data


def read_all(connection):
    data = b""
    try:
        while chunk := connection.recv(65536):
            data += chunk
    except ConnectionResetError:
        pass
    return data


def ask(proxy, head, *, body=b""):
    """One request; the whole answer once the proxy closes."""
    with socket.create_connection(("127.0.0.1", proxy.port), timeout=5) as connection:
        connection.sendall(head + b"\r\n" + body)
        connection.shutdown(socket.SHUT_WR)
        return read_all(connection)


def tunnel(proxy, host, role="analyst"):
    """CONNECT ``host`` with the role's credentials; the answer and the client's records."""
    return ask(proxy, f"CONNECT {host}:443 HTTP/1.1\r\n".encode() + credentials(role),
               body=hello(host))


def records(tmp_path, count=1):
    path = tmp_path / "egress.jsonl"
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        lines = path.read_text().splitlines() if path.exists() else []
        if len(lines) >= count:
            return [json.loads(line) for line in lines]
        time.sleep(0.01)
    raise AssertionError("the proxy wrote no log record")


def settle(proxy):
    """Return once the proxy's loop has run every callback scheduled before this call."""
    done = threading.Event()
    proxy._loop.call_soon_threadsafe(done.set)
    assert done.wait(5)


def until(condition, timeout=5):
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "condition never held"
        time.sleep(0.005)


def connect(proxy, target, *extra):
    connection = socket.create_connection(("127.0.0.1", proxy.port), timeout=5)
    connection.sendall(f"CONNECT {target} HTTP/1.1\r\n".encode() + b"".join(extra) + b"\r\n")
    return connection


# ---- allowlist and credentials ----------------------------------------------------------


@pytest.mark.parametrize(("host", "entry", "expected"), [
    ("api.github.com", "*.github.com", True),
    ("a.b.github.com", "*.github.com", True),
    ("github.com", "*.github.com", False),
    ("evilgithub.com", "*.github.com", False),
    ("github.com.evil.example", "*.github.com", False),
    ("github.com", "github.com", True),
    ("api.github.com", "github.com", False),
])
def test_suffix_entries_match_any_subdomain_but_never_the_bare_suffix(host, entry, expected):
    assert matches(host, entry) is expected


def test_baseline_is_sorted_valid_and_carries_the_provider_and_registry_hosts():
    from firm_sandbox.models import host_entries

    assert BASELINE_HOSTS == host_entries(BASELINE_HOSTS)
    for host in ("api.anthropic.com", "api.openai.com", "github.com", "registry.npmjs.org",
                 "pypi.org", "files.pythonhosted.org", "registry-1.docker.io", "ghcr.io",
                 "ports.ubuntu.com", "objects.githubusercontent.com"):
        assert permitted(host, BASELINE_HOSTS), host


def test_the_baseline_is_the_provider_tranche_and_the_tooling_tranche():
    from firm_sandbox.models import host_entries

    for tranche in (PROVIDER_BASELINE_HOSTS, TOOLING_BASELINE_HOSTS):
        assert tranche == host_entries(tranche)
    assert not set(PROVIDER_BASELINE_HOSTS) & set(TOOLING_BASELINE_HOSTS)
    assert BASELINE_HOSTS == tuple(sorted({*PROVIDER_BASELINE_HOSTS, *TOOLING_BASELINE_HOSTS}))
    assert PROVIDER_BASELINE_HOSTS == (
        "*.anthropic.com", "*.chatgpt.com", "*.claude.com", "*.openai.com", "chatgpt.com",
        "daily-cloudcode-pa.googleapis.com", "www.googleapis.com",
    )
    for host in ("github.com", "pypi.org", "registry.npmjs.org", "registry-1.docker.io",
                 "ghcr.io", "deb.debian.org", "nodejs.org", "formulae.brew.sh"):
        assert permitted(host, TOOLING_BASELINE_HOSTS), host
        assert not permitted(host, PROVIDER_BASELINE_HOSTS), host


def test_a_providers_only_baseline_keeps_the_models_and_drops_the_tooling(start):
    proxy = start(baseline=PROVIDER_BASELINE_HOSTS)
    assert tunnel(proxy, "api.anthropic.com").startswith(b"HTTP/1.1 200")
    assert b" 403 " in tunnel(proxy, "pypi.org")
    assert not proxy.listed("github.com") and start().listed("github.com")


def test_uv_installer_redirect_host_is_allowed_without_wildcarding_astral():
    assert permitted("astral.sh", BASELINE_HOSTS)
    assert permitted("releases.astral.sh", BASELINE_HOSTS)
    assert not permitted("download.releases.astral.sh", BASELINE_HOSTS)
    assert not permitted("releases.astral.sh.attacker.example", BASELINE_HOSTS)


def test_agy_hosts_are_exact_and_do_not_include_host_renewal_or_optional_services():
    for host in ("www.googleapis.com", "daily-cloudcode-pa.googleapis.com"):
        assert permitted(host, BASELINE_HOSTS)
        assert not permitted("subdomain." + host, BASELINE_HOSTS)
        assert not permitted(host + ".attacker.example", BASELINE_HOSTS)
    for host in ("oauth2.googleapis.com", "accounts.google.com", "play.googleapis.com",
                 "aicode.googleapis.com",
                 "lh3.googleusercontent.com", "generativelanguage.googleapis.com",
                 "antigravity-cli-auto-updater-974169037036.us-central1.run.app"):
        assert not permitted(host, BASELINE_HOSTS)


def test_host_outside_baseline_obeys_owner_grants_and_observe_mode(start):
    host = "storage.googleapis.com"
    proxy = start()
    proxy.set_granted((host,))
    assert tunnel(proxy, host, "analyst").startswith(b"HTTP/1.1 200")
    proxy.set_granted(())
    assert tunnel(proxy, host, "analyst").startswith(b"HTTP/1.1 403")
    observed = start(mode="observe")
    assert not observed.listed(host)
    assert tunnel(observed, host, "analyst").startswith(b"HTTP/1.1 200")


def test_connect_to_an_allowed_name_tunnels_and_is_logged_and_summarized(start, tmp_path):
    proxy = start()
    first = hello("api.anthropic.com")
    with connect(proxy, "api.anthropic.com:443", credentials("analyst")) as connection:
        assert read_head(connection) == b"HTTP/1.1 200 Connection established\r\n\r\n"
        connection.sendall(first)
        received = b""
        while len(received) < len(first):
            received += connection.recv(65536)
        assert received == first
        connection.sendall(b"application data")
        assert connection.recv(64) == b"application data"
        connection.shutdown(socket.SHUT_WR)
        assert read_all(connection) == b""
    (record,) = records(tmp_path)
    assert set(record) == {"time", "role", "host", "port", "allowed", "listed", "bytes_up",
                           "bytes_down", "reason"}
    total = len(first) + 16
    assert {key: record[key] for key in record if key != "time"} == {
        "role": "analyst", "host": "api.anthropic.com", "port": 443, "allowed": True,
        "listed": True, "bytes_up": total, "bytes_down": total, "reason": None,
    }
    assert proxy.dialed == [(PUBLIC, 443)]
    (row,) = proxy.summary.snapshot()["entries"]
    assert {key: row[key] for key in row if key != "last_seen"} == {
        "role": "analyst", "host": "api.anthropic.com", "listed": True, "requests": 1,
        "denied": 0, "unlisted": 0, "bytes_up": total, "bytes_down": total,
    }


def test_an_unlisted_name_is_refused_with_one_line_and_never_dialed(start, tmp_path):
    proxy = start()
    answer = ask(proxy, b"CONNECT unlisted.example:443 HTTP/1.1\r\n" + credentials("analyst"))
    head, body = answer.split(b"\r\n\r\n", 1)
    assert head.startswith(b"HTTP/1.1 403 Forbidden")
    assert body == b"Host not allowed by the firm: unlisted.example\n"
    (record,) = records(tmp_path)
    assert (record["role"], record["allowed"], record["listed"], record["reason"]) == (
        "analyst", False, False, "not_allowed"
    )
    assert proxy.dialed == []
    assert proxy.summary.snapshot()["entries"][0]["denied"] == 1


def test_a_grant_or_a_configured_suffix_takes_effect_without_a_restart(start):
    proxy = start(allow_hosts=("*.example.com",))
    assert tunnel(proxy, "a.b.example.com").startswith(b"HTTP/1.1 200")
    assert b" 403 " in tunnel(proxy, "example.com")
    assert b" 403 " in tunnel(proxy, "unlisted.example")
    proxy.set_granted(["unlisted.example"])
    assert tunnel(proxy, "unlisted.example").startswith(b"HTTP/1.1 200")


@pytest.mark.parametrize("authorization", [
    b"",
    credentials("analyst", "0" * 64),
    credentials("analyst", token(KEY, "other")),
    credentials("Analyst"),
    credentials("_internal"),
    b"Proxy-Authorization: Bearer abc\r\n",
    b"Proxy-Authorization: Basic not-base64!\r\n",
    credentials("analyst") + credentials("analyst"),
])
def test_missing_or_wrong_credentials_get_407_and_are_logged_as_unknown(
    start, tmp_path, authorization
):
    proxy = start()
    answer = ask(proxy, b"CONNECT api.anthropic.com:443 HTTP/1.1\r\n" + authorization)
    assert answer.startswith(b"HTTP/1.1 407 Proxy Authentication Required")
    assert b'Proxy-Authenticate: Basic realm="firm"' in answer
    (record,) = records(tmp_path)
    assert (record["role"], record["allowed"], record["reason"]) == (
        "unknown", False, "credentials"
    )
    assert proxy.dialed == []


# ---- ports, addresses, framing ----------------------------------------------------------


@pytest.mark.parametrize(("request_line", "reason"), [
    (b"CONNECT api.anthropic.com:22 HTTP/1.1", "port"),
    (b"CONNECT api.anthropic.com:80 HTTP/1.1", "port"),
    (b"GET http://api.anthropic.com:8080/ HTTP/1.1", "port"),
    (b"GET http://api.anthropic.com:443/ HTTP/1.1", "port"),
    (b"CONNECT 93.184.216.34:443 HTTP/1.1", "literal_address"),
    (b"CONNECT 127.1:443 HTTP/1.1", "literal_address"),
    (b"CONNECT [::1]:443 HTTP/1.1", "literal_address"),
    (b"GET http://2130706433/ HTTP/1.1", "literal_address"),
    # Hex and octal spellings the resolver would read as addresses.
    (b"CONNECT 1.1.1.0x1:443 HTTP/1.1", "literal_address"),
    (b"CONNECT 0x7f.0x0.0x0.0x1:443 HTTP/1.1", "literal_address"),
    (b"GET http://0x7f000001/ HTTP/1.1", "literal_address"),
    (b"CONNECT [::ffff:127.0.0.1]:443 HTTP/1.1", "literal_address"),
    (b"CONNECT [64:ff9b::808:808]:443 HTTP/1.1", "literal_address"),
    (b"CONNECT localhost:443 HTTP/1.1", "bad_host"),
    (b"CONNECT api.anthropic.com..:443 HTTP/1.1", "bad_host"),
    (b"CONNECT private.example:443 HTTP/1.1", "private_address"),
])
def test_ports_literals_and_private_names_are_refused_in_either_mode(
    start, tmp_path, request_line, reason
):
    for mode in ("enforce", "observe"):
        (tmp_path / "egress.jsonl").unlink(missing_ok=True)
        proxy = start(mode=mode, allow_hosts=("private.example",))
        answer = ask(proxy, request_line + b"\r\n" + credentials("analyst"))
        assert answer.split(b"\r\n", 1)[0].split(b" ")[1] in (b"403", b"400")
        assert records(tmp_path)[-1]["reason"] == reason
        assert proxy.dialed == []


def test_only_the_public_addresses_of_a_name_are_dialed(start):
    proxy = start(allow_hosts=("mixed.example",))
    assert tunnel(proxy, "mixed.example").startswith(b"HTTP/1.1 200")
    assert proxy.dialed == [(PUBLIC, 443)]


@pytest.mark.parametrize("head", [
    b"GET /relative HTTP/1.1\r\n",
    b"GET https://pypi.org/ HTTP/1.1\r\n",
    b"CONNECT pypi.org HTTP/1.1\r\n",
    b"NONSENSE\r\n",
    b"GET http://user:pw@pypi.org/ HTTP/1.1\r\n",
    # Framing the origin could read differently from the proxy.
    b"POST http://pypi.org/ HTTP/1.1\r\nTransfer-Encoding: chunked\r\n",
    b"POST http://pypi.org/ HTTP/1.1\r\nContent-Length: 0\r\nTransfer-Encoding: identity\r\n",
    b"POST http://pypi.org/ HTTP/1.1\r\nContent-Length: 1\r\nContent-Length: 2\r\n",
    b"POST http://pypi.org/ HTTP/1.1\r\nContent-Length: -1\r\n",
    b"POST http://pypi.org/ HTTP/1.1\r\nContent-Length: \xb2\r\n",
    # A bare LF or CR is never read as a line break.
    b"GET http://pypi.org/ HTTP/1.1\r\nAccept: */*\nHost: evil.example\r\n",
    b"GET http://pypi.org/ HTTP/1.1\r\nAccept: */*\rHost: evil.example\r\n",
    b"GET http://pypi.org/ HTTP/1.1\r\nBad Name: x\r\n",
    # The request line: a method token, a visible target, HTTP/1.0 or HTTP/1.1.
    b" http://pypi.org/ HTTP/1.1\r\n",
    b"G@T http://pypi.org/ HTTP/1.1\r\n",
    b"GET http://pypi.org/ HTTP/1.999\r\n",
    b"GET http://pypi.org/ HTTP/2.0\r\n",
    b"GET http://pypi.org/ http/1.1\r\n",
    b"GET http://pypi.org/\tunlisted.example HTTP/1.1\r\n",
    b"GET http://pypi.org/\x7f HTTP/1.1\r\n",
    b"GET http://pypi.org/\xe9 HTTP/1.1\r\n",
    b"CONNECT api.anthropic.com\t:443 HTTP/1.1\r\n",
    # Header values: only optional whitespace is trimmed, and no control character passes.
    b"GET http://pypi.org/ HTTP/1.1\r\nAccept: a\x00b\r\n",
    b"GET http://pypi.org/ HTTP/1.1\r\nAccept: \x0bx\r\n",
    b"GET http://pypi.org/ HTTP/1.1\r\nAccept: x\x7f\r\n",
    b"POST http://pypi.org/ HTTP/1.1\r\nContent-Length: \x0c5\r\n",
])
def test_malformed_requests_are_refused_without_a_record_or_a_dial(start, tmp_path, head):
    proxy = start()
    assert ask(proxy, head + credentials("analyst")).startswith(b"HTTP/1.1 400")
    assert not (tmp_path / "egress.jsonl").exists()
    assert proxy.dialed == [] and Origin.received == []


def test_plain_http_reaches_the_url_host_without_proxy_headers(start, tmp_path):
    proxy = start()
    answer = ask(
        proxy,
        b"GET http://pypi.org/simple/?q=1 HTTP/1.1\r\nHost: fronted.example\r\n"
        b"Proxy-Connection: keep-alive\r\nAccept: */*\r\n" + credentials("analyst"),
    )
    forwarded = (
        b"GET /simple/?q=1 HTTP/1.1\r\nHost: pypi.org\r\nAccept: */*\r\n"
        b"Connection: close\r\n\r\n"
    )
    assert Origin.received == [forwarded]
    assert answer.endswith(b"\r\n\r\n" + forwarded)
    assert proxy.dialed == [(PUBLIC, 80)]
    (record,) = records(tmp_path)
    assert record["bytes_up"] == len(forwarded) and record["bytes_down"] == len(answer)


def test_exactly_one_request_and_its_body_reach_the_origin(start):
    proxy = start()
    pipelined = b"GET http://unlisted.example/steal HTTP/1.1\r\nHost: unlisted.example\r\n\r\n"
    answer = ask(
        proxy,
        b"POST http://pypi.org/upload HTTP/1.1\r\nContent-Length: 5\r\n" + credentials("analyst"),
        body=b"hello" + pipelined,
    )
    (received,) = Origin.received
    assert received == (b"POST /upload HTTP/1.1\r\nHost: pypi.org\r\nContent-Length: 5\r\n"
                        b"Connection: close\r\n\r\nhello")
    assert b"unlisted.example" not in received and answer.startswith(b"HTTP/1.1 200 OK")


def test_hop_by_hop_headers_and_those_connection_names_stop_at_the_proxy(start):
    proxy = start()
    ask(
        proxy,
        b"POST http://pypi.org/upload HTTP/1.1\r\nConnection: X-Secret , keep-alive,"
        b"content-length\r\nX-Secret: 1\r\nKeep-Alive: timeout=5\r\nTE: trailers\r\n"
        b"Trailer: X-Sum\r\nUpgrade: websocket\r\nProxy-Debug: on\r\nAccept: */*\r\n"
        b"Content-Length: 5\r\nUser-Agent:  \t spaced\tout \r\n" + credentials("analyst"),
        body=b"hello",
    )
    # Content-Length frames the one body forwarded, whatever Connection says of it.
    assert Origin.received == [
        b"POST /upload HTTP/1.1\r\nHost: pypi.org\r\nAccept: */*\r\nContent-Length: 5\r\n"
        b"User-Agent: spaced\tout\r\nConnection: close\r\n\r\nhello"
    ]


# ---- the TLS destination ----------------------------------------------------------------


@pytest.mark.parametrize("first", [hello("API.Anthropic.com"), hello("api.anthropic.com.")])
def test_the_server_name_matches_without_regard_to_case(start, first):
    proxy = start()
    head = b"CONNECT api.anthropic.com:443 HTTP/1.1\r\n" + credentials("analyst")
    assert ask(proxy, head, body=first) == b"HTTP/1.1 200 Connection established\r\n\r\n" + first


@pytest.mark.parametrize("count", [3, 16])
def test_a_client_hello_spread_over_records_is_read_whole(start, count):
    proxy = start()
    first = hello("api.anthropic.com", records=count)
    head = b"CONNECT api.anthropic.com:443 HTTP/1.1\r\n" + credentials("analyst")
    assert ask(proxy, head, body=first).endswith(first)


def altered(data, start, replacement):
    return data[:start] + replacement + data[start + len(replacement):]


@pytest.mark.parametrize(("first", "reason"), [
    (hello("unlisted.example"), "sni_mismatch"),
    (hello("evil.api.anthropic.com"), "sni_mismatch"),
    (hello("api.anthropic.com.."), "sni_mismatch"),
    (hello(None), "sni_mismatch"),
    (hello("api.anthropic.com", records=17), "not_tls"),
    (altered(hello("api.anthropic.com"), 1, b"\x03\x05"), "not_tls"),  # record version
    (altered(hello("api.anthropic.com"), 9, b"\x03\x05"), "not_tls"),  # ClientHello version
    (b"GET / HTTP/1.1\r\nHost: unlisted.example\r\n\r\n", "not_tls"),
    (b"\x16\x03\x01\x00\x05\x02\x00\x00\x01\x00", "not_tls"),
    (hello("api.anthropic.com")[:20], "not_tls"),
    *((malformed, "not_tls") for malformed in MALFORMED.values()),
], ids=lambda value: next((name for name, data in MALFORMED.items() if data == value), None))
def test_a_tunnel_whose_client_hello_names_another_host_forwards_nothing(
    start, tmp_path, first, reason
):
    proxy = start()
    head = b"CONNECT api.anthropic.com:443 HTTP/1.1\r\n" + credentials("analyst")
    # The echo upstream would return anything forwarded; nothing comes back.
    assert ask(proxy, head, body=first) == b"HTTP/1.1 200 Connection established\r\n\r\n"
    (record,) = records(tmp_path)
    assert (record["allowed"], record["reason"], record["bytes_up"]) == (False, reason, 0)
    assert proxy.summary.snapshot()["entries"][0]["denied"] == 1


@pytest.mark.parametrize("name", list(MALFORMED))
def test_the_client_hello_parser_refuses_every_length_that_does_not_fit(name):
    from firm_sandbox.egress_proxy import NotTLS, server_name

    handshake = MALFORMED[name][5:]
    with pytest.raises(NotTLS):
        server_name(handshake[4:])
    assert server_name(hello("api.anthropic.com")[9:]) == "api.anthropic.com"


def test_a_client_hello_in_one_byte_records_costs_sixteen_records_and_no_more():
    # A ClientHello declaring 65,000 bytes, within the limit, sent one byte per record.
    handshake = b"\x01" + (65_000).to_bytes(3, "big") + bytes(65_000)
    stream = b"".join(b"\x16\x03\x01\x00\x01" + bytes([byte]) for byte in handshake)

    async def run():
        reader = asyncio.StreamReader()
        reader.feed_data(stream)
        reader.feed_eof()
        with pytest.raises(NotTLS, match="too many records"):
            await client_hello(reader)
        return len(await reader.read())

    assert asyncio.run(run()) == len(stream) - 16 * 6


@pytest.mark.parametrize(("host", "expected"), [
    ("1.1.1.1", True), ("127.1", True), ("2130706433", True), ("1.1.1.0x1", True),
    ("0x7f.0x0.0x0.0x1", True), ("0x7f000001", True), ("::1", True), ("64:ff9b::808:808", True),
    ("api.anthropic.com", False), ("0x1.example", False), ("a.0x1g", False),
])
def test_every_spelling_of_an_address_is_a_literal(host, expected):
    assert literal(host) is expected


@pytest.mark.parametrize("reason", [None, "revoked", "egress_off"])
def test_the_idle_reason_never_overrides_a_revocation_or_cutoff(tmp_path, reason):
    proxy = EgressProxy(port=0, role="analyst", log=RequestLog(tmp_path / "log"), idle=0.01)

    class Silent:
        async def read(self, size):
            await asyncio.Event().wait()

    class Writer:
        def write(self, chunk):
            pass

        async def drain(self):
            pass

    async def run():
        upload = {"bytes_up": 0, "reason": reason}
        assert await proxy._upload(Silent(), Writer(), upload, b"head", 5, [0]) is False
        relay = {"reason": reason}
        loop = asyncio.get_running_loop()
        down = asyncio.create_task(asyncio.Event().wait())
        await proxy._until_done(down, None, [loop.time()], relay)
        return upload["reason"], relay["reason"]

    assert asyncio.run(run()) == (reason or "idle", reason or "idle")


# ---- revocation ---------------------------------------------------------------------------


@pytest.mark.parametrize("cut", ["revoked", "egress_off"])
def test_an_open_relay_closes_when_its_host_is_revoked_or_egress_is_cut(start, tmp_path, cut):
    proxy = start()
    proxy.set_granted(["unlisted.example", "pypi.org"])
    first = hello("unlisted.example")
    with connect(proxy, "unlisted.example:443", credentials("analyst")) as connection:
        read_head(connection)
        connection.sendall(first)
        received = b""
        while len(received) < len(first):
            received += connection.recv(65536)
        if cut == "revoked":
            proxy.set_granted(["pypi.org"])
        else:
            proxy.close_relays()
        assert read_all(connection) == b""
    (record,) = records(tmp_path)
    assert (record["allowed"], record["reason"]) == (True, cut)


def test_a_tunnel_revoked_before_its_client_hello_forwards_nothing(start, tmp_path):
    proxy = start()
    proxy.set_granted(["unlisted.example"])
    with connect(proxy, "unlisted.example:443", credentials("analyst")) as connection:
        assert read_head(connection) == b"HTTP/1.1 200 Connection established\r\n\r\n"
        proxy.set_granted([])
        # The proxy ends the tunnel while it still waits for the hello.
        assert read_all(connection) == b""
    (record,) = records(tmp_path)
    assert (record["allowed"], record["reason"], record["bytes_up"]) == (False, "revoked", 0)
    assert proxy.summary.snapshot()["entries"][0]["denied"] == 1


def test_a_grant_gone_while_the_client_hello_arrives_is_refused_before_forwarding(
    start, tmp_path
):
    proxy = start()
    proxy.set_granted(["unlisted.example"])
    # Allowed when the CONNECT is decided, gone by the time its hello has been read: the
    # change lands between the two checks, where no revocation could reach the relay.
    answers = iter([True, True, False])
    proxy.allowed = lambda host, identity=None: next(answers)
    answer = tunnel(proxy, "unlisted.example")
    assert answer == b"HTTP/1.1 200 Connection established\r\n\r\n"
    (record,) = records(tmp_path)
    assert (record["allowed"], record["reason"]) == (False, "revoked")


# ---- hosts.json is the authority -------------------------------------------------------------


def test_the_hosts_file_takes_effect_on_the_next_request_without_a_command(start, tmp_path):
    path = tmp_path / "hosts.json"
    proxy = start(hosts_path=path)
    assert b" 403 " in tunnel(proxy, "unlisted.example")
    path.write_text(json.dumps({"hosts": ["unlisted.example"]}))
    assert tunnel(proxy, "unlisted.example").startswith(b"HTTP/1.1 200")
    # An open tunnel to it closes once the file stops granting it and a request notices.
    first = hello("unlisted.example")
    with connect(proxy, "unlisted.example:443", credentials("analyst")) as connection:
        read_head(connection)
        connection.sendall(first)
        received = b""
        while len(received) < len(first):
            received += connection.recv(65536)
        path.write_text(json.dumps({"hosts": []}))
        assert b" 403 " in tunnel(proxy, "unlisted.example")
        assert read_all(connection) == b""
    path.unlink()
    assert proxy.granted == () and b" 403 " in tunnel(proxy, "unlisted.example")


def test_an_idle_tunnel_loses_a_revoked_grant_without_any_new_request(start, tmp_path):
    path = tmp_path / "hosts.json"
    path.write_text(json.dumps({"hosts": ["unlisted.example"]}))
    proxy = start(hosts_path=path)
    first = hello("unlisted.example")
    with connect(proxy, "unlisted.example:443", credentials("analyst")) as connection:
        read_head(connection)
        connection.sendall(first)
        received = b""
        while len(received) < len(first):
            received += connection.recv(65536)
        path.write_text(json.dumps({"hosts": []}))
        started = time.monotonic()
        assert read_all(connection) == b""
        assert time.monotonic() - started < 2.5
    (record,) = records(tmp_path)
    assert record["reason"] == "revoked"


def test_a_failed_read_is_retried_even_when_the_file_did_not_change(tmp_path):
    """The file's version is remembered only once read: a transient failure is retried."""
    path = tmp_path / "hosts.json"
    proxy = EgressProxy(port=0, log=RequestLog(tmp_path / "egress.jsonl"), key=KEY,
                        hosts_path=path)
    path.write_text(json.dumps({"hosts": ["unlisted.example"]}))
    path.chmod(0)
    try:
        proxy.refresh()
        assert proxy.granted == () and proxy.hosts_error
    finally:
        path.chmod(0o600)  # Same mtime, size and inode: only the read changes.
    proxy.refresh()
    assert proxy.granted == ("unlisted.example",) and proxy.hosts_error is None
    # A directory in the file's place is a read error too, and a good file then wins.
    path.unlink()
    path.mkdir()
    proxy.refresh()
    assert proxy.granted == ("unlisted.example",) and proxy.hosts_error
    path.rmdir()
    path.write_text(json.dumps({"hosts": ["pypi.org"]}))
    proxy.refresh()
    assert proxy.granted == ("pypi.org",)


def test_a_corrupt_hosts_file_keeps_the_previous_list_and_is_logged_once(
    start, tmp_path, caplog
):
    path = tmp_path / "hosts.json"
    path.write_text(json.dumps({"hosts": ["unlisted.example"]}))
    proxy = start(hosts_path=path)
    assert tunnel(proxy, "unlisted.example").startswith(b"HTTP/1.1 200")
    for content in ("{not json", "[also not an object"):
        path.write_text(content)
        assert tunnel(proxy, "unlisted.example").startswith(b"HTTP/1.1 200")
        assert tunnel(proxy, "pypi.org").startswith(b"HTTP/1.1 200")
    assert proxy.hosts_error and proxy.granted == ("unlisted.example",)
    assert sum("Keeping the previous granted hosts" in line for line in caplog.messages) == 1
    # A list the sandbox would never write (an address) is refused the same way.
    path.write_text(json.dumps({"hosts": ["1.2.3.4"]}))
    assert tunnel(proxy, "unlisted.example").startswith(b"HTTP/1.1 200")
    assert "1.2.3.4" in proxy.hosts_error
    path.write_text(json.dumps({"hosts": []}))
    assert b" 403 " in tunnel(proxy, "unlisted.example")
    assert proxy.hosts_error is None


def test_revoking_one_host_leaves_a_relay_to_another_open(start):
    proxy = start()
    proxy.set_granted(["unlisted.example"])
    first = hello("api.anthropic.com")
    with connect(proxy, "api.anthropic.com:443", credentials("analyst")) as connection:
        read_head(connection)
        connection.sendall(first)
        received = b""
        while len(received) < len(first):
            received += connection.recv(65536)
        proxy.set_granted([])
        settle(proxy)  # The revocation has looked at every relay.
        connection.sendall(b"still open")
        assert connection.recv(64) == b"still open"


# ---- idle relays ----------------------------------------------------------------------------


def test_the_idle_watch_counts_silence_from_the_last_bytes_either_way():
    from firm_sandbox.egress_proxy import idle_watch

    async def run():
        loop = asyncio.get_running_loop()
        await asyncio.wait_for(idle_watch([loop.time() - 1], 0.2), 0.1)  # Idle already.
        activity = [loop.time()]
        watch = asyncio.create_task(idle_watch(activity, 0.2))
        await asyncio.sleep(0.1)
        activity[0] = moved = loop.time()  # Bytes moved: the watch starts over.
        await watch
        return loop.time() - moved

    assert asyncio.run(run()) >= 0.2


def test_a_silent_tunnel_closes_after_the_idle_time(start, tmp_path):
    proxy = start(idle=0.4)  # Well past the pings' pace below.
    first = hello("api.anthropic.com")
    with connect(proxy, "api.anthropic.com:443", credentials("analyst")) as connection:
        read_head(connection)
        connection.sendall(first)
        received = b""
        while len(received) < len(first):
            received += connection.recv(65536)
        # Traffic either way keeps it open past the idle time...
        for _ in range(3):
            time.sleep(0.15)
            connection.sendall(b"ping")
            assert connection.recv(64) == b"ping"
        # ...and silence closes it.
        started = time.monotonic()
        assert read_all(connection) == b""
        assert time.monotonic() - started < 2
    (record,) = records(tmp_path)
    assert (record["allowed"], record["reason"]) == (True, "idle")


def test_an_origin_that_never_answers_is_closed_after_the_idle_time(start, tmp_path):
    proxy = start(idle=0.3, upstream="stall")
    started = time.monotonic()
    assert ask(proxy, b"GET http://pypi.org/ HTTP/1.1\r\n" + credentials("analyst")) == b""
    assert time.monotonic() - started < 2
    (record,) = records(tmp_path)
    assert record["reason"] == "idle" and record["bytes_down"] == 0


def test_a_body_that_stops_arriving_is_closed_after_the_idle_time(start, tmp_path):
    # The origin waits for the rest of the body and says nothing meanwhile.
    proxy = start(idle=0.3, upstream="stall")
    with socket.create_connection(("127.0.0.1", proxy.port), timeout=5) as connection:
        connection.sendall(b"POST http://pypi.org/ HTTP/1.1\r\nContent-Length: 10\r\n"
                           + credentials("analyst") + b"\r\nabc")
        assert read_all(connection) == b""
    (record,) = records(tmp_path)
    assert record["reason"] == "idle"


def test_100_continue_reaches_the_client_before_it_sends_its_body(start, tmp_path):
    proxy = start(upstream="continue")
    with socket.create_connection(("127.0.0.1", proxy.port), timeout=5) as connection:
        connection.sendall(b"POST http://pypi.org/upload HTTP/1.1\r\nContent-Length: 5\r\n"
                           b"Expect: 100-continue\r\n" + credentials("analyst") + b"\r\n")
        # The client holds its body until the origin says to go on.
        assert read_head(connection) == b"HTTP/1.1 100 Continue\r\n\r\n"
        connection.sendall(b"hello")
        answer = read_all(connection)
    assert answer == b"HTTP/1.1 200 OK\r\nContent-Length: 5\r\n\r\nhello"
    (record,) = records(tmp_path)
    assert record["reason"] is None


def test_an_origin_that_stops_reading_the_upload_is_closed_after_the_idle_time(
    start, tmp_path
):
    proxy = start(idle=0.3, upstream="deaf")
    started = time.monotonic()
    with socket.create_connection(("127.0.0.1", proxy.port), timeout=5) as connection:
        body = 64 * 1024 * 1024
        connection.sendall(b"POST http://pypi.org/ HTTP/1.1\r\nContent-Length: %d\r\n" % body
                           + credentials("analyst") + b"\r\n")
        try:
            # Fills every buffer between here and the deaf origin, then is cut off.
            connection.sendall(bytes(body))
        except OSError:
            pass
        read_all(connection)
    assert time.monotonic() - started < 4
    (record,) = records(tmp_path)
    assert record["reason"] == "idle" and record["bytes_up"] < body


# ---- observe mode, the Mac, lifecycle -----------------------------------------------------


@pytest.mark.parametrize(("setting", "mode", "status"), [
    ("", "observe", b"HTTP/1.1 200"),
    ("[network]\n", "observe", b"HTTP/1.1 200"),
    ('[network]\negress = "enforce"\n', "enforce", b"HTTP/1.1 403"),
])
def test_absent_egress_observes_and_explicit_enforce_still_enforces(
    start, tmp_path, setting, mode, status,
):
    firm = FirmDirectory(tmp_path)
    firm.config.write_text(setting)
    config = Config.load(firm)
    assert config.egress_mode == mode
    proxy = start(mode=config.egress_mode)
    assert tunnel(proxy, "unlisted.example").startswith(status)
    assert tunnel(proxy, "private.example").startswith(b"HTTP/1.1 403")


def test_observe_mode_allows_every_name_and_says_which_enforce_would_refuse(start, tmp_path):
    proxy = start(mode="observe")
    assert tunnel(proxy, "unlisted.example").startswith(b"HTTP/1.1 200")
    assert tunnel(proxy, "pypi.org").startswith(b"HTTP/1.1 200")
    unlisted, listed = records(tmp_path, 2)
    assert (unlisted["host"], unlisted["allowed"], unlisted["listed"]) == (
        "unlisted.example", True, False,
    )
    assert (listed["host"], listed["allowed"], listed["listed"]) == ("pypi.org", True, True)
    rows = {row["host"]: row for row in proxy.summary.snapshot()["entries"]}
    assert (rows["unlisted.example"]["listed"], rows["unlisted.example"]["unlisted"]) == (False, 1)
    assert (rows["pypi.org"]["listed"], rows["pypi.org"]["unlisted"]) == (True, 0)
    assert rows["unlisted.example"]["denied"] == 0


def test_the_mac_proxy_attributes_everything_to_the_mac_without_credentials(start, tmp_path):
    proxy = start(key=None, role="mac")
    ask(proxy, b"GET http://pypi.org/ HTTP/1.1\r\n" + credentials("analyst"))
    assert b"Proxy-Authorization" not in Origin.received[0]
    assert ask(proxy, b"CONNECT unlisted.example:443 HTTP/1.1\r\n").startswith(b"HTTP/1.1 403")
    assert [(record["role"], record["allowed"]) for record in records(tmp_path, 2)] == [
        ("mac", True), ("mac", False),
    ]


def test_the_proxy_needs_exactly_one_way_to_name_roles(tmp_path):
    log = RequestLog(tmp_path / "egress.jsonl")
    for options in ({}, {"key": KEY, "role": "mac"}):
        with pytest.raises(ValueError, match="key for role credentials"):
            EgressProxy(port=0, log=log, **options)
    with pytest.raises(ValueError, match="mode"):
        EgressProxy(port=0, log=log, key=KEY, mode="open")


def test_a_taken_port_fails_the_start(start):
    proxy = start()
    with pytest.raises(SandboxUnavailable, match="cannot listen") as failed:
        start(port=proxy.port)
    assert isinstance(failed.value.__cause__, OSError)


def test_a_bug_in_binding_the_listener_is_raised_as_itself(start):
    with pytest.raises(TypeError):
        start(address=None)


def test_a_descriptor_limit_that_holds_no_connection_is_an_outage(monkeypatch):
    import resource

    from firm_sandbox.egress_proxy import PROXY_DESCRIPTORS, connection_cap

    monkeypatch.setattr(resource, "getrlimit", lambda kind: (PROXY_DESCRIPTORS + 4, 1 << 20))
    with pytest.raises(SandboxUnavailable, match="leaves the egress proxy no connection"):
        connection_cap(0)


def test_the_connection_cap_is_what_the_descriptor_limit_holds_beside_the_reserve(monkeypatch):
    import resource

    from firm_sandbox.egress_proxy import (
        DESCRIPTORS_PER_CONNECTION,
        PROXY_DESCRIPTORS,
        connection_cap,
    )

    monkeypatch.setattr(resource, "getrlimit", lambda kind: (256, 1 << 20))
    assert connection_cap(15) == (256 - 15 - PROXY_DESCRIPTORS) // DESCRIPTORS_PER_CONNECTION
    # Every connection at its most, with the proxy's own and the reserve, fits the limit.
    for reserve in range(0, 256 - PROXY_DESCRIPTORS - DESCRIPTORS_PER_CONNECTION + 1):
        cap = connection_cap(reserve)
        assert cap >= 1
        assert reserve + PROXY_DESCRIPTORS + cap * DESCRIPTORS_PER_CONNECTION <= 256
        assert reserve + PROXY_DESCRIPTORS + (cap + 1) * DESCRIPTORS_PER_CONNECTION > 256
    with pytest.raises(RuntimeError, match="no connection"):
        connection_cap(256 - PROXY_DESCRIPTORS - DESCRIPTORS_PER_CONNECTION + 1)


def test_a_proxy_whose_limit_holds_no_connection_does_not_start(start):
    import resource

    soft, _ = resource.getrlimit(resource.RLIMIT_NOFILE)
    with pytest.raises(RuntimeError, match="no connection"):
        start(reserve=soft)


def test_a_connection_past_the_limit_is_answered_503_and_never_read(start, tmp_path):
    import resource

    from firm_sandbox.egress_proxy import DESCRIPTORS_PER_CONNECTION, PROXY_DESCRIPTORS

    soft, _ = resource.getrlimit(resource.RLIMIT_NOFILE)
    # The reserve that leaves this process's limit room for exactly one connection.
    proxy = start(reserve=soft - PROXY_DESCRIPTORS - DESCRIPTORS_PER_CONNECTION)
    assert proxy.capacity == 1
    with socket.create_connection(("127.0.0.1", proxy.port), timeout=5):
        until(lambda: proxy.connections == 1)
        with socket.create_connection(("127.0.0.1", proxy.port), timeout=5) as refused:
            answer = read_all(refused)
    assert answer.startswith(b"HTTP/1.1 503 Service Unavailable")
    assert b"connection limit" in answer
    until(lambda: proxy.connections == 0)
    assert tunnel(proxy, "api.anthropic.com").startswith(b"HTTP/1.1 200")
    assert [record["host"] for record in records(tmp_path)] == ["api.anthropic.com"]


def test_a_client_that_stops_reading_stays_counted_until_its_close_is_bounded(
    start, tmp_path
):
    proxy = start(idle=0.5)
    with connect(proxy, "pypi.org:443", credentials("analyst")) as connection:
        assert read_head(connection).startswith(b"HTTP/1.1 200")
        connection.settimeout(0.5)
        try:
            # The echo answers everything; this client reads none of it, so every buffer
            # between here and the echo server fills and the relay goes quiet.
            connection.sendall(hello("pypi.org") + bytes(16 * 1024 * 1024))
        except TimeoutError:
            pass
        (record,) = records(tmp_path)  # The exchange ended at the idle bound...
        assert record["reason"] == "idle"
        # ...but its socket did not: answer bytes wait for a client that may yet read.
        assert proxy.connections == 1
        started = time.monotonic()
        until(lambda: proxy.connections == 0)
        assert time.monotonic() - started < 2
        connection.settimeout(5)
        read_all(connection)  # The proxy's end is gone: the stream ends.


@pytest.mark.parametrize("where", ["exchange", "close"])
def test_a_cancelled_connection_aborts_its_socket_and_frees_its_slot(
    tmp_path, monkeypatch, where
):
    proxy = EgressProxy(port=0, role="analyst", log=RequestLog(tmp_path / "log"))
    proxy.capacity = 1
    events, waiting = [], None

    class Transport:
        def abort(self):
            events.append("abort")

    class Writer:
        transport = Transport()

        def close(self):
            events.append("close")

        async def wait_closed(self):
            events.append("wait")
            waiting.set()
            await asyncio.Event().wait()  # A client that never reads.

    async def exchange(reader, writer):
        events.append(("exchange", proxy.connections))
        if where == "exchange":
            waiting.set()
            await asyncio.Event().wait()

    async def streams(*, sock, limit):
        return None, Writer()

    proxy._exchange = exchange
    monkeypatch.setattr("firm_sandbox.egress_proxy.asyncio.open_connection", streams)
    client, peer = socket.socketpair()

    async def main():
        nonlocal waiting
        waiting = asyncio.Event()
        task = proxy._admit(client)
        await asyncio.wait_for(waiting.wait(), 5)
        assert proxy.connections == 1
        assert proxy._admit(peer) is None  # The one slot is taken.
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    try:
        asyncio.run(main())
    finally:
        client.close()
    assert proxy.connections == 0
    # Cancelled mid-exchange, the socket goes at once: a stop never waits on a client.
    expected = ["close", "abort"] if where == "exchange" else ["close", "wait", "abort"]
    assert events == [("exchange", 1), *expected]


def test_a_request_head_that_never_ends_is_dropped_unrecorded(start, tmp_path, monkeypatch):
    monkeypatch.setattr("firm_sandbox.egress_proxy.HEAD_TIMEOUT", 0.2)
    proxy = start()
    with socket.create_connection(("127.0.0.1", proxy.port), timeout=5) as connection:
        connection.sendall(b"CONNECT api.anthropic.com:443 HTTP/1.1\r\nX-Slow: ")
        started = time.monotonic()
        assert read_all(connection) == b""
        assert time.monotonic() - started < 2
    until(lambda: proxy.connections == 0)
    assert not (tmp_path / "egress.jsonl").exists() and proxy.dialed == []


def test_a_request_head_past_its_limit_is_dropped_unrecorded(start, tmp_path):
    proxy = start()
    with socket.create_connection(("127.0.0.1", proxy.port), timeout=5) as connection:
        try:
            connection.sendall(b"GET http://pypi.org/ HTTP/1.1\r\nX-Big: " + b"a" * 70_000)
        except OSError:
            pass  # The proxy may hang up before taking it all.
        assert read_all(connection) == b""
    until(lambda: proxy.connections == 0)
    assert not (tmp_path / "egress.jsonl").exists() and proxy.dialed == []


def test_a_name_that_resolves_only_to_ipv6_is_never_dialed(start, tmp_path):
    async def resolver(host, port):
        return ["64:ff9b::5db8:d822", "::ffff:93.184.216.34", "2606:4700:4700::1111"]

    proxy = start(resolver=resolver, allow_hosts=("nat64.example",))
    assert tunnel(proxy, "nat64.example").startswith(b"HTTP/1.1 403")
    assert records(tmp_path)[-1]["reason"] == "private_address" and proxy.dialed == []


class Lookups:
    """A resolver whose lookups run on the proxy's lookup threads, as the real one's do.

    A ``.slow.example`` name holds its thread until the test answers it, then fails as a
    resolver timeout does; any other name answers from ``NAMES`` at once.
    """

    def __init__(self):
        self.started = queue.Queue()  # each slow name, as its lookup takes a thread
        self.lock = threading.Lock()
        self.gates, self.over = {}, False
        self.running = self.most = 0

    def gate(self, host):
        with self.lock:
            gate = self.gates.setdefault(host, threading.Event())
            if self.over:
                gate.set()
            return gate

    def lookup(self, host):
        if not host.endswith(".slow.example"):
            return NAMES[host]
        gate = self.gate(host)
        with self.lock:
            self.running += 1
            self.most = max(self.most, self.running)
        self.started.put(host)
        try:
            gate.wait(10)
        finally:
            with self.lock:
                self.running -= 1
        raise socket.gaierror(socket.EAI_AGAIN, "timed out")

    async def resolver(self, host, port):
        return await asyncio.get_running_loop().run_in_executor(None, self.lookup, host)

    def next(self):
        """The next slow name to take a thread."""
        return self.started.get(timeout=5)

    def answer(self, host):
        self.gate(host).set()

    def answer_all(self):
        with self.lock:
            self.over = True
            for gate in self.gates.values():
                gate.set()


@pytest.fixture
def lookups():
    resolver = Lookups()
    yield resolver
    resolver.answer_all()


def lookup_counts(proxy):
    """Each role's held and waiting lookups, read on the proxy's loop."""
    seen, done = {}, threading.Event()

    def read():
        seen.update(held=dict(proxy._held), waiting=dict(proxy._waiting))
        done.set()

    proxy._loop.call_soon_threadsafe(read)
    assert done.wait(5)
    return seen


def slow_names(proxy, role, count, batch=0):
    """``count`` CONNECTs of ``role`` to slow names, each waiting for its answer."""
    return [
        connect(proxy, f"{role}-{batch}-{index}.slow.example:443", credentials(role))
        for index in range(count)
    ]


def in_background(work):
    """Run ``work`` on a thread; the returned call waits for its result."""
    result = []
    thread = threading.Thread(target=lambda: result.append(work()), daemon=True)
    thread.start()

    def outcome():
        thread.join(10)
        assert result, "the work never finished"
        return result[0]

    return outcome


def test_one_roles_slow_names_leave_name_lookups_for_every_other_role(
    start, lookups, monkeypatch
):
    """A lookup holds its thread until the resolver answers, even after its request gave
    up; a role alone may hold them all, and the next to come free goes to another role."""
    from firm_sandbox import egress_proxy

    monkeypatch.setattr(egress_proxy, "CONNECT_TIMEOUT", 1.0)
    proxy = start(resolver=lookups.resolver, mode="observe")
    for batch in range(2):
        # More slow names than there are lookup threads, each past its deadline.
        for connection in slow_names(proxy, "crawler", 2 * RESOLVERS, batch):
            with connection:
                assert read_head(connection).startswith(b"HTTP/1.1 502")
        # The lookups that gave up still hold every thread: the second batch started
        # none, and the requests that waited in vain left nothing behind.
        assert lookups.started.qsize() == RESOLVERS
        assert lookup_counts(proxy) == {"held": {"crawler": RESOLVERS}, "waiting": {}}
    # From here on a request waits long enough to see who gets the next thread.
    monkeypatch.setattr(egress_proxy, "CONNECT_TIMEOUT", 10.0)
    analyst = in_background(lambda: tunnel(proxy, "pypi.org"))
    until(lambda: lookup_counts(proxy)["waiting"] == {"analyst": 1})
    lookups.answer(lookups.next())
    assert analyst().startswith(b"HTTP/1.1 200")
    # Once its lookups answer, the role has the threads back.
    lookups.answer_all()
    assert tunnel(proxy, "pypi.org", role="crawler").startswith(b"HTTP/1.1 200")
    assert lookups.most == RESOLVERS


def test_a_role_alone_looks_up_on_every_thread_at_once(start, lookups, monkeypatch):
    """The Mac's one fixed role is never held to a share of the pool."""
    from firm_sandbox import egress_proxy

    monkeypatch.setattr(egress_proxy, "CONNECT_TIMEOUT", 10.0)
    proxy = start(key=None, role="mac", resolver=lookups.resolver, mode="observe")
    waiting = [connect(proxy, f"mac-{index}.slow.example:443") for index in range(RESOLVERS + 1)]
    running = [lookups.next() for _ in range(RESOLVERS)]
    until(lambda: lookup_counts(proxy) == {
        "held": {"mac": RESOLVERS}, "waiting": {"mac": 1},
    })
    # The pool is the bound: the last lookup takes the first thread to come free.
    lookups.answer(running[0])
    lookups.answer(lookups.next())
    lookups.answer_all()
    for connection in waiting:
        with connection:
            assert read_head(connection).startswith(b"HTTP/1.1 502")
    assert lookups.most == RESOLVERS


def test_two_roles_with_slow_names_leave_a_third_its_turn(start, lookups, monkeypatch):
    """Each free thread goes to the waiting role that holds the fewest: a role that asks
    while others hold every thread has the next one, however many they have waiting."""
    from firm_sandbox import egress_proxy

    monkeypatch.setattr(egress_proxy, "CONNECT_TIMEOUT", 10.0)
    proxy = start(resolver=lookups.resolver, mode="observe")
    crawler = slow_names(proxy, "crawler", 2 * RESOLVERS)
    crawling = [lookups.next() for _ in range(RESOLVERS)]
    assert all(host.startswith("crawler-") for host in crawling)
    scraper = slow_names(proxy, "scraper", 2 * RESOLVERS)
    until(lambda: lookup_counts(proxy)["waiting"] == {
        "crawler": RESOLVERS, "scraper": 2 * RESOLVERS,
    })
    # The newcomer takes each thread the crawler gives back until they hold the same.
    for host in crawling[:RESOLVERS // 2]:
        lookups.answer(host)
        assert lookups.next().startswith("scraper-")
    assert lookup_counts(proxy)["held"] == {
        "crawler": RESOLVERS // 2, "scraper": RESOLVERS // 2,
    }
    # A third role, with both holding every thread and asking for more, waits for one
    # lookup to end and no longer.
    analyst = in_background(lambda: tunnel(proxy, "pypi.org"))
    until(lambda: lookup_counts(proxy)["waiting"].get("analyst") == 1)
    lookups.answer(crawling[RESOLVERS // 2])
    assert analyst().startswith(b"HTTP/1.1 200")
    # Its lookup done, the thread goes back to the slow role that now holds the fewest.
    assert lookups.next().startswith("crawler-")
    assert lookups.most == RESOLVERS
    lookups.answer_all()
    for connection in crawler + scraper:
        with connection:
            assert read_head(connection).startswith(b"HTTP/1.1 502")


def test_stop_ends_the_listener(start):
    proxy = start()
    assert proxy.alive
    proxy.stop()
    assert not proxy.alive
    with pytest.raises(OSError):
        socket.create_connection(("127.0.0.1", proxy.port), timeout=1).close()


def summary_rows(summary):
    return {(row["role"], row["host"]): row for row in summary.snapshot()["entries"]}


def test_summary_rows_are_shared_fairly_and_what_they_give_up_is_counted():
    summary = Summary(capacity=4)
    # One role alone may fill every row.
    for host in ("one", "two", "three", "four"):
        summary.request("a", f"{host}.example", True, True)
    summary.request("a", "one.example", True, True)
    summary.request("a", "two.example", False, False)
    assert len(summary_rows(summary)) == 4 and summary.snapshot()["overflow"] == 0
    # Another role takes the least recently seen row of the role with the most...
    summary.request("b", "one.example", True, True)
    summary.request("b", "two.example", True, True)
    assert set(summary_rows(summary)) == {
        ("a", "one.example"), ("a", "two.example"), ("b", "one.example"), ("b", "two.example"),
    }
    # ...until it holds as many, when a new host of its own displaces its own oldest.
    summary.request("b", "three.example", True, True)
    summary.transfer("a", "one.example", 5, 7)
    summary.transfer("b", "one.example", 5, 7)  # Given up already: nothing to add to.
    rows = summary_rows(summary)
    assert set(rows) == {
        ("a", "one.example"), ("a", "two.example"), ("b", "two.example"), ("b", "three.example"),
    }
    assert (rows["a", "one.example"]["requests"], rows["a", "one.example"]["bytes_down"]) == (2, 7)
    assert (rows["a", "two.example"]["denied"], rows["a", "two.example"]["unlisted"]) == (1, 1)
    # Every request is either in a row or counted as given up.
    snapshot = summary.snapshot()
    assert snapshot["overflow"] == 3
    assert sum(row["requests"] for row in snapshot["entries"]) + snapshot["overflow"] == 9


def test_requests_without_credentials_keep_to_a_small_lane_of_their_own():
    assert Summary(capacity=512).unknown_lane == 32
    assert Summary(capacity=8).unknown_lane == 1
    summary = Summary(capacity=64)
    assert summary.unknown_lane == 4
    for index in range(10):
        summary.request("unknown", f"h{index}.example", False, False)
    for index in range(61):
        summary.request("analyst", f"a{index}.example", True, True)
    rows = summary_rows(summary)
    assert len(rows) == 64
    assert {host for role, host in rows if role == "unknown"} == {
        f"h{index}.example" for index in range(6, 10)
    }
    assert sum(role == "analyst" for role, _ in rows) == 60
    assert summary.snapshot()["overflow"] == 7


def test_long_hosts_without_credentials_cannot_outgrow_the_summary(start, tmp_path):
    proxy = start()
    for index in range(9):
        host = f"{index}{'a' * 60_000}.example"
        answer = ask(proxy, f"CONNECT {host}:443 HTTP/1.1\r\n".encode())
        assert answer.startswith(b"HTTP/1.1 407")
    entries = proxy.summary.snapshot()["entries"]
    assert len(entries) == 9 and all(len(row["host"]) == 253 for row in entries)
    # The control socket's readers stop at 512 KiB; one full table stays far below it.
    assert len(json.dumps(proxy.summary.snapshot())) < 16 * 1024
    assert all(len(record["host"]) == 253 for record in records(tmp_path, 9))


def test_a_recorded_host_is_cut_to_a_name_length_and_masked_to_visible_ascii():
    from firm_sandbox.egress_proxy import _bounded_host

    assert _bounded_host("api.anthropic.com") == "api.anthropic.com"
    assert _bounded_host("a\x00b\xa0c" + "d" * 300) == "a?b?c" + "d" * 248


def test_the_fair_table_matches_its_rule_through_any_sequence_of_changes():
    """Against a plain model: capacity, tiers, max-min shares and least-recent victims."""
    import random

    from firm_sandbox.egress_proxy import FairTable

    generator = random.Random(6)
    table, model = FairTable(8), {}  # model: key -> (partition, tier), least recent first

    def size(partition):
        return sum(place == partition for place, _ in model.values())

    for step in range(5000):
        partition = generator.randrange(5)
        tier = partition % 3
        choice = generator.random()
        if choice < 0.6:
            key = step
            full = len(model) >= 8
            expendable = max((level for _, level in model.values()), default=None)
            added, displaced = table.add(key, key, partition, tier)
            if not full:
                assert (added, displaced) == (True, None)
            elif expendable < tier:
                assert (added, displaced) == (False, None)
                continue
            else:
                victim_partition, victim_tier = model[displaced]
                assert victim_tier == expendable
                largest = max(size(place) for place, level in model.values()
                              if level == expendable)
                if expendable == tier and size(partition) == largest:
                    assert victim_partition == partition
                else:
                    assert size(victim_partition) == largest
                assert displaced == next(key for key, (place, _) in model.items()
                                         if place == victim_partition)
                del model[displaced]
            model[key] = (partition, tier)
        elif model and choice < 0.8:
            key = generator.choice(list(model))
            table.touch(key)
            model[key] = model.pop(key)
        elif model and choice < 0.9:
            key = generator.choice(list(model))
            assert table.remove(key) == key
            del model[key]
        elif model:
            key = generator.choice(list(model))
            table.move(key, partition, tier)
            del model[key]
            model[key] = (partition, tier)
        assert len(table) == len(model) <= 8
        assert sorted(table.values()) == sorted(model)
        for place in range(5):
            assert table.size(place) == size(place)


@pytest.mark.parametrize("failure", ["read", "write"])
@pytest.mark.parametrize("reason", [None, "revoked", "egress_off", "closed"])
def test_relay_io_failure_is_visible_without_overriding_policy_reason(failure, reason):
    record = {"bytes_down": 0, "reason": reason}
    sent = []

    class Reader:
        async def read(self, size):
            if sent:
                raise ConnectionResetError("private exception detail")
            return b"partial response"

    class Writer:
        def write(self, chunk):
            sent.append(chunk)

        async def drain(self):
            if failure == "write":
                raise BrokenPipeError("private exception detail")

    async def run():
        return await pipe(Reader(), Writer(), record, "bytes_down", [0])

    assert asyncio.run(run()) is False
    assert sent == [b"partial response"]
    assert record == {"bytes_down": len(sent[0]), "reason": reason or "relay_error"}


def test_upload_io_failure_is_visible(tmp_path):
    proxy = EgressProxy(port=0, role="analyst", log=RequestLog(tmp_path / "log"))
    record = {"bytes_up": 0, "reason": None}

    class Reader:
        async def read(self, size):
            raise ConnectionResetError("private exception detail")

    class Writer:
        def write(self, chunk):
            pass

        async def drain(self):
            pass

    async def run():
        return await proxy._upload(Reader(), Writer(), record, b"head", 5, [0])

    assert asyncio.run(run()) is False
    assert record == {"bytes_up": 4, "reason": "relay_error"}


def test_exchange_io_failure_is_logged_without_raw_exception_or_replay(start, tmp_path):
    proxy = start()
    attempts = []

    async def fail(*args):
        attempts.append(1)
        raise ConnectionResetError("private exception detail")

    proxy._forward = fail
    answer = ask(proxy, b"GET http://pypi.org/ HTTP/1.1\r\n" + credentials("analyst"))
    assert answer == b"" and attempts == [1]
    (record,) = records(tmp_path)
    assert record["reason"] == "relay_error"
    assert "private exception detail" not in json.dumps(record)


class DialWriter:
    def __init__(self):
        self.closed = False

    def close(self):
        self.closed = True


def test_connection_falls_back_before_slow_address_finishes(monkeypatch):
    monkeypatch.setattr("firm_sandbox.egress_proxy.CONNECT_STAGGER", 0.01)
    calls, canceled = [], []
    writer = DialWriter()

    async def opener(address, port):
        calls.append((address, port))
        if address == "slow":
            try:
                await asyncio.Event().wait()
            finally:
                canceled.append(address)
        return object(), writer

    async def run():
        return await asyncio.wait_for(connect_public(["slow", "fast"], 443, opener), 1)

    assert asyncio.run(run())[1] is writer
    assert calls == [("slow", 443), ("fast", 443)]
    assert canceled == ["slow"] and not writer.closed


def test_connection_closes_simultaneous_successes_except_winner(monkeypatch):
    monkeypatch.setattr("firm_sandbox.egress_proxy.CONNECT_STAGGER", 0)
    writers = [DialWriter(), DialWriter()]

    async def run():
        ready = asyncio.Event()

        async def opener(address, port):
            if address == 1:
                ready.set()
            await ready.wait()
            return object(), writers[address]

        return await connect_public([0, 1], 80, opener)

    winner = asyncio.run(run())[1]
    assert not winner.closed
    assert sum(writer.closed for writer in writers) == 1


@pytest.mark.parametrize("cancel", [False, True])
def test_connection_deadline_and_cancellation_reap_bounded_attempts(monkeypatch, cancel):
    monkeypatch.setattr("firm_sandbox.egress_proxy.CONNECT_STAGGER", 0)
    monkeypatch.setattr("firm_sandbox.egress_proxy.CONNECT_TIMEOUT", 0.05)
    writers, ended = [], []

    async def run():
        full = asyncio.Event()

        async def opener(address, port):
            writer = DialWriter()
            writers.append(writer)
            if len(writers) == 4:
                full.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                # A connection completing as cancellation arrives must also close.
                return object(), writer
            finally:
                ended.append(address)

        task = asyncio.create_task(connect_public(range(4), 80, opener))
        await full.wait()
        if cancel:
            task.cancel()
        with pytest.raises(asyncio.CancelledError if cancel else TimeoutError):
            await asyncio.wait_for(task, 1)

    asyncio.run(run())
    assert len(writers) == len(ended) == 4
    assert all(writer.closed for writer in writers)


def test_connection_slow_addresses_do_not_starve_later_candidates(monkeypatch):
    monkeypatch.setattr("firm_sandbox.egress_proxy.CONNECT_STAGGER", 0)
    monkeypatch.setattr("firm_sandbox.egress_proxy.CONNECT_TIMEOUT", 0.2)
    started, active, peak = [], set(), []
    writer = DialWriter()

    async def opener(address, port):
        started.append(address)
        active.add(address)
        peak.append(len(active))
        try:
            if address < 8:
                await asyncio.Event().wait()
            return object(), writer
        finally:
            active.remove(address)

    assert asyncio.run(connect_public(range(9), 80, opener))[1] is writer
    assert started == list(range(9)) and max(peak) == 4 and not active
    assert not writer.closed


def test_connection_empty_addresses_fail_without_dialing():
    async def opener(address, port):
        pytest.fail("No address should be dialed")

    with pytest.raises(OSError, match="No reachable public address"):
        asyncio.run(connect_public([], 80, opener))


def test_connection_immediate_failures_try_each_distinct_address():
    calls = []

    async def opener(address, port):
        calls.append(address)
        raise ConnectionRefusedError("unreachable")

    with pytest.raises(OSError, match="No reachable public address"):
        asyncio.run(connect_public(["first", "first", "second"], 80, opener))
    assert calls == ["first", "second"]


def test_slow_public_address_fallback_forwards_request_once(start, servers, monkeypatch):
    monkeypatch.setattr("firm_sandbox.egress_proxy.CONNECT_STAGGER", 0.01)
    calls = []

    async def resolver(host, port):
        return ["127.0.0.1", "8.8.8.8", PUBLIC]

    async def opener(address, port):
        calls.append(address)
        if address == "8.8.8.8":
            await asyncio.Event().wait()
        return await asyncio.open_connection("127.0.0.1", servers["origin"])

    proxy = start(resolver=resolver, opener=opener)
    answer = ask(proxy, b"GET http://pypi.org/ HTTP/1.1\r\n" + credentials("analyst"))
    assert answer.startswith(b"HTTP/1.1 200")
    assert calls == ["8.8.8.8", PUBLIC]
    assert len(Origin.received) == 1


@pytest.mark.parametrize("reason", ["revoked", "egress_off"])
@pytest.mark.parametrize("stage", ["resolve", "connect"])
def test_policy_cutoff_cancels_pending_connection_without_forwarding(
    start, tmp_path, reason, stage,
):
    entered = threading.Event()
    closed = []

    async def resolver(host, port):
        if stage == "resolve":
            entered.set()
            await asyncio.Event().wait()
        return [PUBLIC]

    class Writer(DialWriter):
        def close(self):
            super().close()
            closed.append(True)

    async def opener(address, port):
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            return object(), Writer()

    proxy = start(resolver=resolver, opener=opener)
    proxy.set_granted(["unlisted.example"])
    with socket.create_connection(("127.0.0.1", proxy.port), timeout=2) as client:
        client.sendall(b"GET http://unlisted.example/ HTTP/1.1\r\n"
                       + credentials("analyst") + b"\r\n")
        assert entered.wait(1)
        proxy.set_granted([]) if reason == "revoked" else proxy.close_relays()
        assert client.recv(1024) == b""
    (record,) = records(tmp_path)
    assert record["reason"] == reason and record["allowed"] is False
    assert record["bytes_up"] == record["bytes_down"] == 0
    assert closed == ([True] if stage == "connect" else [])
    assert not Origin.received


def test_request_log_keeps_one_previous_file_within_its_limit(tmp_path):
    log = RequestLog(tmp_path / "egress.jsonl", limit=400)
    for index in range(20):
        log.write({"index": index, "padding": "x" * 20})
    current = (tmp_path / "egress.jsonl").read_text().splitlines()
    previous = (tmp_path / "egress.jsonl.1").read_text().splitlines()
    assert json.loads(current[-1])["index"] == 19
    assert json.loads(previous[-1])["index"] == json.loads(current[0])["index"] - 1
    total = sum(path.stat().st_size for path in tmp_path.iterdir())
    assert total <= 400
    assert oct((tmp_path / "egress.jsonl").stat().st_mode & 0o777) == "0o600"


def test_public_address_refuses_private_and_host_addresses():
    assert public_address(PUBLIC, local_addresses=set)
    assert not public_address(PUBLIC, local_addresses=lambda: {socket.inet_aton(PUBLIC)})
    for address in ("10.0.0.1", "127.0.0.1", "169.254.169.254", "100.64.0.1", "224.0.0.1",
                    "0.0.0.0", "240.0.0.1", "255.255.255.255", "198.18.0.1", "192.0.2.1",
                    "::1", "not-an-address",
                    # IPv4 only: no IPv6 spelling of any address, public or not.
                    "::ffff:93.184.216.34", "64:ff9b::5db8:d822", "2002:5db8:d822::1",
                    "2001:0:5db8:d822::1", "2606:4700:4700::1111"):
        assert not public_address(address, local_addresses=set), address
