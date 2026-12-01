"""The firm's GitHub App: its host-wide key, GitHub's API, and manifest registration."""

import html
import json
import logging
import os
import re
import secrets
import stat
import sys
import threading
import time
import webbrowser
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlsplit

import jwt
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey
from cryptography.hazmat.primitives.serialization import load_pem_private_key

from firm_sandbox.host_paths import atomic_write_bytes
from firm_sandbox.strict_json import text

from .accounts import CREDENTIALS_DIR
from .credential_files import credential_directory
from .errors import FirmError
from .provider_contract import ProviderSetupError
from .remote_http import RemoteRefused, RemoteUnavailable, remote_json

LOGGER = logging.getLogger(__name__)
API = "https://api.github.com"
WEB = "https://github.com"
MAX_RESPONSE_BYTES = 1024 * 1024
MAX_KEY_BYTES = 64 * 1024
REGISTRATION_TIMEOUT = 600
INSTALLATION_POLL = 2
PERMISSIONS = {
    access: {"contents": access, "pull_requests": access, "issues": access}
    for access in ("read", "write")
}
LOGIN = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})")


class GitHubUnavailable(Exception):
    """GitHub or the App key could not be used; the message never carries a token."""

    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


def app_files(organization):
    """The host-wide App key and its ID and slug for one organization."""
    base = CREDENTIALS_DIR.expanduser() / f"github-{organization.lower()}"
    return base.with_suffix(".pem"), base.with_suffix(".json")


def saved_app(organization):
    key, description = app_files(organization)
    if not key.is_file() or not description.is_file():
        return None
    try:
        app = json.loads(description.read_text())
        if type(app["app_id"]) is not int or not isinstance(app["slug"], str):
            raise TypeError
    except (OSError, ValueError, KeyError, TypeError):
        raise FirmError(f"{description} is not a saved GitHub App; delete it and the key") from None
    return {"app_id": app["app_id"], "slug": app["slug"]}


def read_key(path):
    """The App key must be an owner-only regular file."""
    try:
        descriptor = os.open(Path(path).expanduser(), os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        raise GitHubUnavailable("GitHub App private key is not readable") from None
    try:
        details = os.fstat(descriptor)
        if (
            not stat.S_ISREG(details.st_mode)
            or details.st_uid != os.getuid()
            or details.st_mode & 0o077
        ):
            raise GitHubUnavailable("GitHub App private key must be a private file")
        with os.fdopen(os.dup(descriptor), "rb") as handle:
            return handle.read(MAX_KEY_BYTES + 1)
    finally:
        os.close(descriptor)


def _app_directory(organization):
    """The App's credentials directory, held to the one credential-directory policy."""
    key, _description = app_files(organization)
    try:
        credential_directory(key.parent)
    except ProviderSetupError:
        raise FirmError(
            f"{key.parent} must be a real directory of yours that no one else can write to; "
            "fix it before registering the GitHub App"
        ) from None


def save_app(organization, app_id, slug, pem):
    """Save a registered App; the key file is written first, so the description marks it saved."""
    raw = pem.encode() if isinstance(pem, str) else pem
    try:
        if len(raw) > MAX_KEY_BYTES or not isinstance(
            load_pem_private_key(raw, password=None), RSAPrivateKey
        ):
            raise ValueError
    except (ValueError, TypeError, UnsupportedAlgorithm):
        raise FirmError("GitHub returned an App key that is not an RSA key in PEM format") from None
    _app_directory(organization)
    key, description = app_files(organization)
    atomic_write_bytes(key, raw)
    atomic_write_bytes(description, json.dumps({"app_id": app_id, "slug": slug}).encode())


def _app_jwt(organization, now):
    app = saved_app(organization)
    if app is None:
        raise GitHubUnavailable(f"no GitHub App is saved for {organization}")
    # GitHub accepts at most ten minutes of lifetime; backdating absorbs clock drift.
    payload = {"iat": int(now) - 60, "exp": int(now) + 540, "iss": str(app["app_id"])}
    key = read_key(app_files(organization)[0])
    try:
        return jwt.encode(payload, key, algorithm="RS256")
    except (ValueError, TypeError, jwt.PyJWTError, UnsupportedAlgorithm):
        raise GitHubUnavailable("GitHub App private key is not a usable RSA key") from None


def _call(method, path, bearer=None, body=None):
    headers = {
        "Accept": "application/vnd.github+json",
        "Content-Type": "application/json",
        "User-Agent": "firm-runtime",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if bearer is not None:
        headers["Authorization"] = f"Bearer {bearer}"
    # Paths name only public identifiers once a manifest code is redacted.
    shown = "/app-manifests/<code>/conversions" if path.startswith("/app-manifests/") else path
    try:
        return remote_json(
            API + path,
            method=method,
            headers=headers,
            body=body,
            timeout=15,
            limit=MAX_RESPONSE_BYTES,
        )
    except RemoteRefused as refusal:
        raise GitHubUnavailable(
            f"GitHub answered {method} {shown} with {refusal.status}", refusal.status
        ) from None
    except RemoteUnavailable:
        raise GitHubUnavailable(f"GitHub {method} {shown} failed") from None


def _mint(organization, installation_id, repositories, permissions, now):
    body = {"permissions": permissions}
    if repositories is not None:
        body["repositories"] = [repo.split("/", 1)[1] for repo in repositories]
    result = _call(
        "POST",
        f"/app/installations/{installation_id}/access_tokens",
        _app_jwt(organization, now),
        body,
    )
    token, expires = text(result, "token"), text(result, "expires_at")
    try:
        expires_at = datetime.fromisoformat(expires).timestamp() if expires else None
    except (ValueError, OverflowError):
        expires_at = None
    if not token or expires_at is None:
        raise GitHubUnavailable("GitHub returned an unusable installation token")
    return token, expires_at


def _revoke(token):
    try:
        _call("DELETE", "/installation/token", token)
    except GitHubUnavailable:
        LOGGER.warning("Could not revoke a GitHub installation token; it expires within an hour")


def manifest(organization, redirect_url):
    return {
        "name": f"{organization}-roles",
        "url": f"{WEB}/{organization}",
        "hook_attributes": {"url": f"{WEB}/{organization}", "active": False},
        "redirect_url": redirect_url,
        "public": False,
        "default_events": [],
        "default_permissions": {
            "administration": "write",
            "contents": "write",
            "pull_requests": "write",
            "issues": "write",
            "metadata": "read",
        },
    }


def ensure_app(config, interactive):
    """Register the organization's App from a manifest when this host has none saved."""
    settings = config.get("github")
    organization = settings.get("organization") if isinstance(settings, dict) else None
    if not isinstance(organization, str) or not LOGIN.fullmatch(organization):
        return
    if saved_app(organization) is not None:
        return
    if not interactive:
        raise FirmError(
            f"no GitHub App is saved for {organization}; run this command in a terminal to "
            "register one"
        )
    register(organization)


def register(
    organization, *, open_browser=webbrowser.open, clock=time.monotonic, sleep=time.sleep
):
    """GitHub's manifest flow: two owner clicks in the browser, nothing copied by hand.

    The key's directory is checked before the browser opens: the manifest exchange
    creates the App on GitHub once, and a key it could not then save would be lost.
    """
    _app_directory(organization)
    state = secrets.token_urlsafe(32)
    received = {}
    arrived = threading.Event()
    server = _callback_server(organization, state, received, arrived)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        print(
            f"Registering a GitHub App for {organization}. In the browser, choose "
            "Create GitHub App, then install it on the organization.",
            file=sys.stderr,
        )
        open_browser(f"http://127.0.0.1:{server.server_address[1]}/")
        if not arrived.wait(REGISTRATION_TIMEOUT):
            raise FirmError("the GitHub App was not created within ten minutes")
    finally:
        server.shutdown()
        server.server_close()
    app_id, slug, pem = _exchange_code(received)
    save_app(organization, app_id, slug, pem)
    install = f"{WEB}/apps/{slug}/installations/new"
    print(f"Install the App on {organization}: {install}", file=sys.stderr)
    open_browser(install)
    _wait_for_installation(organization, install, clock, sleep)


def _callback_server(organization, state, received, arrived):
    """A loopback server that posts the App manifest and records GitHub's callback code.

    The handler reads ``callback`` at request time, once the server has its port.
    """

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _page(self, status, text):
            raw = f"<!doctype html><meta charset=utf-8><title>Firm</title>{text}".encode()
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            url = urlsplit(self.path)
            if url.path == "/":
                action = f"{WEB}/organizations/{organization}/settings/apps/new?state={state}"
                body = html.escape(json.dumps(manifest(organization, callback)), quote=True)
                return self._page(
                    200,
                    f'<body onload="document.forms[0].submit()"><form method="post" '
                    f'action="{html.escape(action, quote=True)}">'
                    f'<input type="hidden" name="manifest" value="{body}">'
                    '<button type="submit">Register the GitHub App</button></form>',
                )
            query = parse_qs(url.query)
            code = query.get("code", [""])[0]
            if (
                url.path != "/callback"
                or not secrets.compare_digest(query.get("state", [""])[0], state)
                or not re.fullmatch(r"[A-Za-z0-9]{1,100}", code)
            ):
                return self._page(400, "<p>This is not the GitHub App registration.</p>")
            received.setdefault("code", code)
            arrived.set()
            self._page(200, "<p>GitHub App created. Return to the terminal.</p>")

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    callback = f"http://127.0.0.1:{server.server_address[1]}/callback"
    return server


def _exchange_code(received):
    """Trade the callback's one-time code for the new App's ID, slug and key."""
    try:
        created = _call("POST", f"/app-manifests/{received['code']}/conversions")
        app_id, slug, pem = created["id"], created["slug"], created["pem"]
        if type(app_id) is not int or not isinstance(slug, str) or not isinstance(pem, str):
            raise TypeError
    except GitHubUnavailable as exc:
        raise FirmError(f"GitHub did not create the App: {exc}") from None
    except (KeyError, TypeError):
        raise FirmError("GitHub returned an unexpected App description") from None
    return app_id, slug, pem


def _wait_for_installation(organization, install, clock, sleep):
    """Poll until the App is installed on the organization, or give up after the timeout."""
    deadline = clock() + REGISTRATION_TIMEOUT
    while True:
        try:
            _call("GET", f"/orgs/{organization}/installation", _app_jwt(organization, time.time()))
            return
        except GitHubUnavailable:
            if clock() >= deadline:
                raise FirmError(
                    f"the GitHub App is not installed on {organization}; install it at "
                    f"{install} and run the command again"
                ) from None
            sleep(INSTALLATION_POLL)


def connect(github, now=None):
    """Resolve the App's installation and bot identity and prove every grant is reachable.

    Runs when the owner initializes or configures a firm, so a missing installation or an
    ungranted repository is reported then rather than to a role mid-run.
    """
    now = time.time() if now is None else now
    organization = github["organization"]
    app = saved_app(organization)
    if app is None:
        raise FirmError(
            f"no GitHub App is saved for {organization}; run firm init or firm configure in "
            "a terminal to register one"
        )
    try:
        token = _app_jwt(organization, now)
        try:
            installation = _call("GET", f"/orgs/{organization}/installation", token)["id"]
        except GitHubUnavailable:
            raise FirmError(
                f"the GitHub App is not installed on {organization}; install it at "
                f"{WEB}/apps/{app['slug']}/installations/new"
            ) from None
        bot_login = f"{app['slug']}[bot]"
        # A public endpoint; GitHub accepts an App JWT only under /app.
        bot = _call("GET", f"/users/{quote(bot_login)}")
        if type(installation) is not int or type(bot["id"]) is not int:
            raise TypeError
    except (KeyError, TypeError):
        raise FirmError("GitHub returned an unexpected App description") from None
    except GitHubUnavailable as exc:
        raise FirmError(f"GitHub App is not usable: {exc}") from None
    repositories = sorted({grant["repo"].casefold() for grant in github["grants"]})
    if repositories:
        widest = "write" if any(g["access"] == "write" for g in github["grants"]) else "read"
        try:
            probe, _ = _mint(organization, installation, repositories, PERMISSIONS[widest], now)
        except GitHubUnavailable:
            raise FirmError(
                "the GitHub App installation cannot reach every granted repository with "
                f"{widest} access; add them under the installation's repository access and "
                "check the App's contents, pull request and issue permissions"
            ) from None
        _revoke(probe)
    return {
        "app_id": app["app_id"],
        "organization": organization,
        "installation_id": installation,
        "bot_login": bot_login,
        "bot_user_id": bot["id"],
    }
