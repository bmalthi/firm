"""Guest access-token mirror. Refresh credentials never enter the sandbox."""

import os
import runpy
import signal
import subprocess
import tempfile
import threading
from pathlib import Path
from types import SimpleNamespace

if __package__:  # The host imports this module; the sandbox runs it beside its staged helper.
    from . import guest_support
else:
    guest_support = SimpleNamespace(
        **runpy.run_path(str(Path(__file__).with_name("guest-support")))
    )
strict_json = guest_support.strict_json

AGY_TOKEN_FIELDS = frozenset(
    {"access_token", "token_type", "expiry", "expires_in", "refresh_token"}
)


class MirrorUnavailable(Exception):
    """No credential could be fetched; ``code`` is the one safe word a launcher prints."""

    def __init__(self, code="service_unavailable"):
        super().__init__(code)
        self.code = code


class CredentialMirror:
    """Keep a guest access credential current.

    ``env`` receives a refreshed Claude setup token instead of ``os.environ``, so a
    caller building a child environment never mutates its own process. With
    ``start_polling=False`` entering only fetches once; the caller starts polling
    with ``start_polling()`` after it has spawned its child from a single thread.
    """

    def __init__(self, path, *, url=None, token=None, interval=30, env=None, start_polling=True):
        self.path = Path(path)
        self.url = url or os.environ["FIRM_CREDENTIALS_URL"]
        self.token = (
            token or os.environ.get("FIRM_SUMMARY_TOKEN") or os.environ["FIRM_ACTIVATION_TOKEN"]
        )
        self.interval = interval
        self.env = os.environ if env is None else env
        self.poll_on_enter = start_polling
        self.stop = threading.Event()
        self.thread = None

    def refresh(self):
        """Fetch and install the current credential; raises MirrorUnavailable or OSError."""
        status, snapshot = guest_support.call_host(self.url, self.token, timeout=20)
        if status == 403:
            raise MirrorUnavailable("authentication_failed")
        if status != 200 or snapshot is None:
            raise MirrorUnavailable
        kind = strict_json.text(snapshot, "kind")
        if kind == "oauth-token":
            # Explicit long-lived tokens have no renewal credential.
            token = strict_json.text(snapshot, "data")
            if not token:
                raise MirrorUnavailable
            self.env["CLAUDE_CODE_OAUTH_TOKEN"] = token
            return
        document = strict_json.mapping(snapshot, "data")
        if document is None or kind not in ("agy-access", "credentials-json", "codex-json"):
            raise MirrorUnavailable
        if kind == "agy-access":
            # Separate native file delivery, never Claude's environment token path.
            token = strict_json.mapping(document, "token")
            if (set(document) != {"auth_method", "token"} or token is None
                    or set(token) - AGY_TOKEN_FIELDS or token.get("refresh_token") != ""):
                raise MirrorUnavailable
        elif kind == "credentials-json":
            # Claude prefers a setup token in its environment over this file, so one
            # staged before the account switched to renewable login must not stay.
            self.env.pop("CLAUDE_CODE_OAUTH_TOKEN", None)
        raw = strict_json.json_text(document).encode()
        if self.path.exists() and self.path.read_bytes() == raw:
            return
        fd, name = tempfile.mkstemp(dir=self.path.parent, prefix=".auth-")
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(raw)
            os.replace(name, self.path)
        finally:
            if os.path.exists(name):
                os.unlink(name)

    def _poll(self):
        while not self.stop.wait(self.interval):
            try:
                self.refresh()
            except (MirrorUnavailable, OSError):
                # Keep the last access token through temporary network failure.
                # Never print credential responses or exception bodies.
                pass

    def __enter__(self):
        try:
            self.refresh()
        except (MirrorUnavailable, OSError) as exc:
            code = exc.code if isinstance(exc, MirrorUnavailable) else "service_unavailable"
            print(strict_json.json_text({"type": "error", "error": {"code": code}}), flush=True)
            raise MirrorUnavailable(code) from None
        if self.poll_on_enter:
            self.start_polling()
        return self

    def start_polling(self):
        if self.thread is None:
            self.thread = threading.Thread(target=self._poll, daemon=True)
            self.thread.start()

    def __exit__(self, *args):
        self.stop.set()
        if self.thread:
            self.thread.join(timeout=21)


def run_claude(command, path, *, env=None):
    try:
        mirror = CredentialMirror(path, env=env)
        mirror.__enter__()
    except MirrorUnavailable:
        return 72
    try:
        process = subprocess.Popen(command, env=env)

        def forward(signum, _frame):
            if process.poll() is None:
                process.send_signal(signum)

        previous = {sig: signal.signal(sig, forward) for sig in (signal.SIGTERM, signal.SIGINT)}
        try:
            return process.wait()
        finally:
            for sig, handler in previous.items():
                signal.signal(sig, handler)
    finally:
        mirror.__exit__()
