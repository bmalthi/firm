"""Offline tests for the egress and owner-request acceptance helpers."""

import json
import shutil
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from firm_runtime.provider_contract import RoleLaunchRequest
from firm_runtime.tool_catalog import TOOL_DESCRIPTIONS
from tools.acceptance import network, requests
from tools.acceptance.egress import acceptance_common as common

ACCEPTANCE = Path(__file__).resolve().parents[1] / "acceptance"


def test_parse_probes_reads_exit_seconds_and_codes():
    output = "\n".join([
        "Unable to find image 'curlimages/curl:8.10.1' locally",
        "PROBE allowed exit=0 start=100.250000 end=101.000000 http=200 connect=000",
        "PROBE unlisted exit=56 start=5,5 end=6,0 http=000 connect=403",
        "PROBE dns_getent exit=2 start=1.0 end=1.004 ",
        "PROBE broken exit=x start=1 end=2",
        "curl: (56) CONNECT tunnel failed, response 403",
    ])
    assert common.parse_probes(output) == {
        "allowed": {"exit": 0, "seconds": 0.75, "http": 200, "connect": None},
        "unlisted": {"exit": 56, "seconds": 0.5, "http": None, "connect": 403},
        "dns_getent": {"exit": 2, "seconds": 0.004},
    }


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash is not installed")
def test_role_probe_script_prints_what_parse_probes_reads():
    script = network.script([
        ("ok", ("printf", "http=200 connect=000")),
        ("noise", ("printf", "203.0.113.1 example.com")),
        ("fails", ("sh", "-c", "exit 7")),
    ])
    output = subprocess.run(["bash", "-c", script], capture_output=True, text=True).stdout
    results = common.parse_probes(output)
    assert results["ok"]["exit"] == 0 and results["ok"]["http"] == 200
    assert results["noise"]["exit"] == 0 and "http" not in results["noise"]
    assert results["fails"]["exit"] == 7
    assert all(row["seconds"] >= 0 for row in results.values())


def test_probe_commands_keep_the_proxy_out_only_where_asked():
    assert network.container(network.curl("https://example.com"))[:4] == (
        "docker", "run", "--rm", network.CURL_IMAGE,
    )
    assert network.container(network.curl("https://example.com"))[4] == "-sS"
    command = network.unproxied(network.curl("http://example.com"))
    for variable in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"):
        assert variable in command
    assert network.covered("example.com", ["*.example.com", "example.com"])
    assert network.covered("api.example.com", ["*.example.com"])
    assert not network.covered("example.com", ["*.example.com", "github.com"])
    assert network.proxy_refused({"exit": 56, "connect": 403})
    assert not network.proxy_refused({"exit": 0, "connect": 403})
    assert network.reached({"exit": 0, "http": 200})


def test_tunnel_events_and_program():
    compile(network.TUNNEL_PROGRAM, "tunnel-program", "exec")
    assert "print(proxy" not in network.TUNNEL_PROGRAM and "secret)" not in network.TUNNEL_PROGRAM
    output = "\n".join([
        json.dumps({"event": "held", "hosts": ["example.com", "api.github.com"]}),
        "Traceback (most recent call last):",
        json.dumps({"event": "closed", "host": "example.com"}),
        json.dumps(["not", "an", "event"]),
    ])
    assert [row["event"] for row in network.tunnel_events(output)] == ["held", "closed"]


def loopback_certificate(directory, host):
    """A CA file to trust and a key and certificate it signs for `host`."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

    now = datetime.now(UTC)

    def certificate(subject, key, issuer, signer, extensions):
        builder = (x509.CertificateBuilder().subject_name(subject).issuer_name(issuer)
                   .public_key(key.public_key()).serial_number(x509.random_serial_number())
                   .not_valid_before(now - timedelta(minutes=5))
                   .not_valid_after(now + timedelta(hours=1)))
        for extension, critical in extensions:
            builder = builder.add_extension(extension, critical=critical)
        return builder.sign(signer, hashes.SHA256())

    ca_key, key = ec.generate_private_key(ec.SECP256R1()), ec.generate_private_key(ec.SECP256R1())
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "tunnel test CA")])
    ca = certificate(ca_name, ca_key, ca_name, ca_key, [
        (x509.BasicConstraints(ca=True, path_length=None), True),
        (x509.KeyUsage(digital_signature=False, content_commitment=False,
                       key_encipherment=False, data_encipherment=False, key_agreement=False,
                       key_cert_sign=True, crl_sign=True, encipher_only=False,
                       decipher_only=False), True),
        (x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()), False),
    ])
    leaf = certificate(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, host)]), key,
                       ca_name, ca_key, [
        (x509.BasicConstraints(ca=False, path_length=None), True),
        (x509.SubjectAlternativeName([x509.DNSName(host)]), False),
        (x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), False),
        (x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), False),
    ])
    paths = directory / "ca.pem", directory / "leaf.pem", directory / "leaf.key"
    paths[0].write_bytes(ca.public_bytes(serialization.Encoding.PEM))
    paths[1].write_bytes(leaf.public_bytes(serialization.Encoding.PEM))
    paths[2].write_bytes(key.private_bytes(serialization.Encoding.PEM,
                                           serialization.PrivateFormat.PKCS8,
                                           serialization.NoEncryption()))
    return paths


HEAD_REPLY = b"HTTP/1.1 301 Moved Permanently\r\nContent-Length: 0\r\n"
GET_REPLY = b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok"


@pytest.mark.parametrize("server, expected", [
    # The server closes instead of answering the GET.
    ("empty_eof", {"event": "unusable", "host": "kept.test", "error": "ConnectionError"}),
    # The HEAD reply is still owed when the GET goes out, and arrives just before its answer.
    ("late_head_reply", {"event": "usable", "host": "kept.test",
                         "status_line": "HTTP/1.1 200 OK"}),
    # A HEAD reply with more than one 4 KB read of headers, as github.com's are.
    ("large_head_reply", {"event": "usable", "host": "kept.test",
                          "status_line": "HTTP/1.1 200 OK"}),
])
def test_the_tunnel_program_reads_the_answer_to_its_final_get(tmp_path, server, expected):
    """The program runs against a loopback proxy that terminates the tunnel's TLS itself."""
    import socket
    import ssl
    import threading

    host = "kept.test"
    ca, certificate, key = loopback_certificate(tmp_path, host)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(certificate, key)
    done = tmp_path / network.TUNNEL_DONE
    head_reply = HEAD_REPLY + (b"X-Padding: " + b"a" * 5000 + b"\r\n"
                               if server == "large_head_reply" else b"") + b"\r\n"
    listener = socket.create_server(("127.0.0.1", 0))
    failures = []

    def serve():
        try:
            raw, _ = listener.accept()
            head = b""
            while not head.endswith(b"\r\n\r\n"):
                head += raw.recv(1)
            assert head.startswith(f"CONNECT {host}:443 ".encode()), head
            raw.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
            with context.wrap_socket(raw, server_side=True) as tls:
                pending, heads = b"", 0
                while True:
                    while b"\r\n\r\n" not in pending:
                        data = tls.recv(4096)
                        if not data:
                            raise ConnectionError("The program closed before its GET")
                        pending += data
                    request, pending = pending.split(b"\r\n\r\n", 1)
                    if request.startswith(b"HEAD "):
                        heads += 1
                        # The program's loop ends with this reply still in flight.
                        done.touch()
                        if server != "late_head_reply":
                            tls.sendall(head_reply)
                        continue
                    assert request.startswith(b"GET "), request
                    if server == "late_head_reply":
                        tls.sendall(head_reply * heads)
                    if server != "empty_eof":
                        tls.sendall(GET_REPLY)
                    return
        except Exception as error:
            failures.append(error)

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    port = listener.getsockname()[1]
    try:
        result = subprocess.run(
            [sys.executable, "-I", "-c", network.TUNNEL_PROGRAM, host],
            env={"HTTPS_PROXY": f"http://role:secret@127.0.0.1:{port}",
                 "FIRM_CREDENTIALS_DIR": str(tmp_path), "SSL_CERT_FILE": str(ca)},
            capture_output=True, text=True, timeout=60,
        )
    finally:
        thread.join(timeout=10)
        listener.close()
    assert not failures and result.returncode == 0, (failures, result.stderr)
    assert network.tunnel_events(result.stdout) == [
        {"event": "held", "hosts": [host]}, expected, {"event": "done"},
    ]


def verdicts(closed_seen, open_at_revoke=("example.com", "github.com"), usable=True):
    events = [{"event": "usable", "host": "github.com", "status_line": "HTTP/1.1 200 OK"}]
    return network.tunnel_verdicts(
        events if usable else [], closed_seen, set(open_at_revoke), 100.0, 101.0,
        "example.com", "github.com",
    )


def test_tunnel_verdicts_require_a_prompt_close_and_a_surviving_other_tunnel():
    (closes, closed), (keeps, kept) = verdicts({"example.com": 103.5})
    assert closes and closed["seconds_after_revoke"] == 2.5
    assert closed["revoke_command_seconds"] == 1.0
    assert keeps and kept["status_line_after"] == "HTTP/1.1 200 OK"
    # Closed while the revoke command still ran counts as zero seconds.
    (closes, closed), _ = verdicts({"example.com": 100.5})
    assert closes and closed["seconds_after_revoke"] == 0.0
    # Too slow, never closed, or closed before the revoke began (an upstream timeout).
    assert not verdicts({"example.com": 106.5})[0][0]
    assert not verdicts({})[0][0]
    assert not verdicts({"example.com": 99.0})[0][0]
    assert not verdicts({"example.com": 103.0}, open_at_revoke=("github.com",))[0][0]
    # The baseline tunnel must stay open and still answer.
    assert not verdicts({"example.com": 103.0, "github.com": 104.0})[1][0]
    assert not verdicts({"example.com": 103.0}, usable=False)[1][0]


def test_proxy_records_read_both_files_and_filter(tmp_path):
    log = tmp_path / "egress.jsonl"
    rows = [
        {"time": "2026-10-26T10:00:00+00:00", "role": "alpha", "host": "example.com",
         "port": 443, "allowed": False, "reason": "not_allowed"},
        {"time": "2026-10-26T10:00:05+00:00", "role": "alpha", "host": "api.github.com",
         "port": 443, "allowed": True, "reason": None},
        {"time": "2026-10-26T10:00:09+00:00", "role": "beta", "host": "example.com",
         "port": 443, "allowed": False, "reason": "not_allowed"},
    ]
    (tmp_path / "egress.jsonl.1").write_text(json.dumps(rows[0]) + "\n")
    log.write_text("\n".join([json.dumps(rows[2]), '{"time": "cut', json.dumps(rows[1])]) + "\n")
    every = common.proxy_records(log)
    assert [row["host"] for row in every] == ["example.com", "api.github.com", "example.com"]
    since = every[1]["at"]
    assert [row["role"] for row in common.proxy_records(log, since=since)] == ["alpha", "beta"]
    denied = common.proxy_records(log, role="alpha", host="example.com", allowed=False)
    assert len(denied) == 1 and denied[0]["reason"] == "not_allowed"
    assert common.proxy_records(tmp_path / "missing.jsonl") == []


def test_clock_drift_and_destination_bytes():
    assert common.clock_drift(100.0, 103.5, 101.0) == {
        "seconds": 3.0, "uncertainty_seconds": 0.5,
    }
    traffic = {"destinations": [
        {"address": "1.1.1.1", "port": 443, "protocol": "tcp", "allowed_bytes": 0,
         "blocked_bytes": 300},
        {"address": "1.1.1.1", "port": 53, "protocol": "udp", "allowed_bytes": 0,
         "blocked_bytes": 80},
        {"address": "9.9.9.9", "port": 443, "protocol": "tcp", "allowed_bytes": 10,
         "blocked_bytes": 0},
    ]}
    assert common.destination_bytes(traffic, "1.1.1.1", 443)["blocked_bytes"] == 300
    assert common.destination_bytes(traffic, "1.1.1.1", 53, "udp")["blocked_bytes"] == 80
    assert common.destination_bytes(traffic, "8.8.8.8", 443) == {
        "address": "8.8.8.8", "port": 443, "protocol": "tcp", "allowed_bytes": 0,
        "blocked_bytes": 0,
    }


def test_scutil_proxy_reads_top_level_settings_only():
    text = """<dictionary> {
  ExceptionsList : <array> {
    0 : localhost
    1 : 127.0.0.1
  }
  FTPPassive : 1
  HTTPEnable : 1
  HTTPPort : 23456
  HTTPProxy : 192.168.6.2
  HTTPSEnable : 1
  HTTPSPort : 23456
  HTTPSProxy : 192.168.6.2
}
"""
    settings = common.scutil_proxy(text)
    assert settings["HTTPSProxy"] == "192.168.6.2" and settings["HTTPSPort"] == "23456"
    assert settings["HTTPEnable"] == "1"
    assert "0" not in settings and "ExceptionsList" not in settings


def test_firm_runs_the_owner_cli_and_keeps_its_json_or_error(monkeypatch):
    calls = []

    def run(argv, **kwargs):
        calls.append(argv)
        if argv[-1] == "fail":
            return SimpleNamespace(returncode=2, stdout="", stderr="firm: unknown request\n")
        return SimpleNamespace(returncode=0, stdout='{"status": "granted"}', stderr="")

    monkeypatch.setattr(common.subprocess, "run", run)
    granted = common.firm("requests", Path("/firms/one"), "grant", "q1")
    assert calls[0] == [sys.executable, "-m", "firm_runtime.cli", "requests", "/firms/one",
                        "grant", "q1"]
    assert granted == {"command": "firm requests /firms/one grant q1", "returncode": 0,
                       "result": {"status": "granted"}, "error": None}
    failed = common.firm("requests", "/firms/one", "grant", "fail")
    assert failed["result"] is None and failed["error"] == "firm: unknown request"


def test_guest_parsers_read_rendered_tool_results():
    namespace = {}
    exec(requests.PARSERS, namespace)
    refused = ("Status: refused\n\nReason: access_denied\n\nResource: *.example.org\n\n"
               "Owner note: Acceptance check: this host is declined on purpose.")
    assert namespace["result_fields"](refused) == {
        "status": "refused", "reason": "access_denied", "resource": "*.example.org",
        "owner_note": "Acceptance check: this host is declined on purpose.",
    }
    assert namespace["result_fields"]("Status: pending\n\nRequest id: q1") == {
        "status": "pending", "request_id": "q1",
    }
    mail = ("No subject\nWith: Operations\nReading unread messages through m13.\n\n"
            "m12 · Operations · Action · 2026-11-16T14:00:00+00:00\n"
            "Access granted: example.com\n\nPrivate notice text.\n\n"
            "m13 · Operations · FYI · 2026-11-16T14:00:01+00:00\n"
            "Access declined: example.org\n\nOther notice text.\n\n"
            "Marked read: m12, m13\nUnread remaining through m13: 0")
    assert namespace["notice_titles"](mail) == [
        {"message_id": "m12", "sender": "Operations", "title": "Access granted: example.com"},
        {"message_id": "m13", "sender": "Operations", "title": "Access declined: example.org"},
    ]


def test_request_report_helpers():
    logs = b"\n".join([
        b"not json",
        json.dumps({"probe": "complete", "phase": 0, "report": {"request": {}}}).encode(),
        b"{broken",
        json.dumps({"probe": "complete", "phase": 1, "report": {"mail": []}}).encode(),
    ])
    assert requests.program_reports(logs) == {0: {"request": {}}, 1: {"mail": []}}
    assert requests.curl_result({"exit": 56, "codes": "http=000 connect=403"}) == {
        "exit": 56, "http": None, "connect": 403,
    }
    assert requests.curl_result(None) == {"exit": None, "http": None, "connect": None}
    mail = [{"message_id": "m1", "sender": "Operations", "title": "Access granted: example.com"}]
    assert requests.has_title(mail, "Access granted: example.com")
    assert not requests.has_title(mail, "Access declined: example.com")
    assert requests.refused_with_note({"status": "refused", "reason": "access_denied",
                                       "owner_note": requests.REASON})
    assert not requests.refused_with_note({"status": "pending", "request_id": "q3"})
    assert not requests.refused_with_note(None)


@pytest.mark.parametrize("phase", ["check", "shutdown"])
@pytest.mark.parametrize("module", [network, requests], ids=["network", "requests"])
def test_an_interrupted_check_still_saves_a_failing_verdict(tmp_path, monkeypatch, module, phase):
    """Ctrl-C in the check, or in its VM shutdown after every check passed, is never a pass."""
    import firm_sandbox

    root, evidence = tmp_path / "firm", tmp_path / "evidence"
    root.mkdir(mode=0o700)
    if module is network:
        (root / "durable").mkdir(mode=0o700)
        (root / "durable" / "firm.sqlite3").touch()
    stops = []

    def down(force=False):
        stops.append(force)
        if phase == "shutdown":
            raise KeyboardInterrupt

    box = SimpleNamespace(
        mac=None, file_server=SimpleNamespace(database_identity=lambda: None),
        granted_hosts=lambda: [], set_network_enabled=lambda enabled: None,
        down=down, state=lambda: "stopped",
    )
    monkeypatch.setattr(firm_sandbox, "Sandbox", lambda config: box)
    monkeypatch.setattr(firm_sandbox.Config, "load", lambda path: None)

    def passes(report):
        if phase == "check":
            raise KeyboardInterrupt
        for name in module.CHECKS:
            report.check(name, True)

    if module is network:
        monkeypatch.setattr(network.NetworkCheck, "run", lambda self, report: passes(report))
    else:
        monkeypatch.setattr(requests.RequestsCheck, "run", lambda self: passes(self.report))
    monkeypatch.setattr(sys, "argv", ["check", "--root", str(root), "--evidence", str(evidence)])
    with pytest.raises(KeyboardInterrupt):
        module.main()
    saved = json.loads((evidence / "result.json").read_text())
    assert saved["passed"] is False and stops == [True]
    if phase == "check":
        assert saved["error"] == "KeyboardInterrupt: "
    else:
        assert all(row["status"] == "PASS" for row in saved["checks"].values())
        assert saved["cleanup_errors"] == ["stop VMs: KeyboardInterrupt: "]


def test_probe_provider_runs_the_program_with_the_activation_token_as_a_secret():
    layout = SimpleNamespace(python="/usr/bin/python3", private="/home/probe",
                             credential=lambda name: f"/run/credentials/{name}")
    spec = requests.ProbeProvider().build_spec(
        RoleLaunchRequest(
            invocation=SimpleNamespace(token='activation-secret'),
            role_id='founder',
            run_id='run-1',
            mcp_url='http://127.0.0.1:9000/mcp',
            provider_session_id=None,
            offered_tools=tuple(TOOL_DESCRIPTIONS),
        ),
        layout=layout,
    )
    assert spec.argv == ("/usr/bin/python3", "/run/credentials/probe-program")
    assert spec.env == {"PROBE_MCP": "http://127.0.0.1:9000", "PROBE_HOME": "/home/probe"}
    assert "activation-secret" not in json.dumps(spec.env)
    assert spec.secrets["probe-program"] == requests.PROGRAM.encode()
    compile(requests.PROGRAM, "probe-program", "exec")


def test_network_check_mac_imports_resolve_as_a_package_module(tmp_path, monkeypatch):
    """Both lazy Mac helper imports work under ``python -m tools.acceptance.network``."""
    import firm_sandbox
    from tools.acceptance.mac import acceptance_common as mac_common

    root, evidence = tmp_path / "firm", tmp_path / "evidence"
    root.mkdir(mode=0o700)
    (root / "durable").mkdir(mode=0o700)
    (root / "durable" / "firm.sqlite3").touch()
    monkeypatch.setattr(sys, "path", [entry for entry in sys.path if Path(entry) != ACCEPTANCE])

    mac = SimpleNamespace(
        stations=(1,),
        network=SimpleNamespace(gateway="192.168.6.2", proxy_port=23456,
                                paths={"requests": tmp_path / "egress.jsonl"}),
    )
    box = SimpleNamespace(
        mac=mac, granted_hosts=lambda: [], set_network_enabled=lambda enabled: None,
        down=lambda force=False: None, state=lambda: "stopped",
    )
    monkeypatch.setattr(firm_sandbox, "Sandbox", lambda config: box)
    monkeypatch.setattr(firm_sandbox.Config, "load", lambda path: None)
    monkeypatch.setattr(mac_common, "select_station", lambda b, s: 1)

    class StubProbe:
        def __init__(self, firm, dir_path, station, *, role):
            self.lease = self.run = None
            self.station, self.role = station, role

        def start(self):
            pass

        def acquire(self, name):
            pass

        def command(self, cmd, *, check=True):
            if "scutil" in cmd:
                return {"stdout": "<dictionary> {\n  HTTPEnable : 1\n  HTTPProxy : 192.168.6.2\n"
                                  "  HTTPPort : 23456\n  HTTPSEnable : 1\n"
                                  "  HTTPSProxy : 192.168.6.2\n  HTTPSPort : 23456\n}\n"}
            if "printenv" in cmd:
                return {"stdout": "http://192.168.6.2:23456\n"}
            if "example.com" in cmd:
                return {"returncode": 56, "stdout": "http=000 connect=403"}
            if "api.github.com" in cmd:
                return {"returncode": 0, "stdout": "http=200 connect=000"}
            return {"returncode": 7, "stdout": ""}

        def release(self):
            pass

    monkeypatch.setattr(mac_common, "Probe", StubProbe)
    monkeypatch.setattr(network.NetworkCheck, "denials",
                        lambda self, vm, since, role: [{"reason": "not_allowed"}])

    def run_mac(self, report):
        passed, details = self.mac_station()
        assert passed and details["system_proxy_set"] is True
        for name in network.CHECKS:
            report.check(name, True)

    monkeypatch.setattr(network.NetworkCheck, "run", run_mac)
    monkeypatch.setattr(sys, "argv", ["check", "--root", str(root), "--evidence", str(evidence)])
    network.main()
    assert json.loads((evidence / "result.json").read_text())["passed"] is True
