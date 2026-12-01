"""A guest LLM CLI harness: fake provider CLIs, a loopback broker and an installed guest.

The broker serves the runtime's real ``/llm`` HTTP app on a loopback port, so the
installed ``claude``, ``codex`` and ``agy`` shims run as separate processes against it
exactly as they would inside the Linux guest.
"""

from __future__ import annotations

import asyncio
import os
import queue
import shutil
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

import httpx
import pytest
from runtime_test_support import agy_account, make_runtime

from firm_runtime.guest import credential_mirror, llm_cli, support_files
from firm_runtime.mcp_http import build_http_app
from firm_runtime.prompt_resources import prompt
from firm_runtime.runtime import Runtime
from firm_runtime.store import Store


def write_fake_exe(directory: Path, name: str, body: str) -> Path:
    """An executable Python script standing in for a provider's real CLI."""
    path = directory / name
    path.write_text(f"#!{sys.executable}\n{body}", encoding="utf-8")
    path.chmod(0o755)
    return path


class LoopbackBroker:
    """Thread-safe HTTP loopback frontend forwarding requests into build_http_app."""

    def __init__(self, runtime: Runtime):
        self.runtime = runtime
        self._ready_q: queue.Queue[BaseException | None] = queue.Queue()
        self._stop_q: queue.Queue[None] = queue.Queue()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._client: httpx.AsyncClient | None = None
        self._http_server: ThreadingHTTPServer | None = None
        self._loop_thread: threading.Thread | None = None
        self._http_thread: threading.Thread | None = None
        self.llm_url = ""

    def __enter__(self):
        broker = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def _forward(self, method: str):
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
                headers = {
                    k: v for k, v in self.headers.items() if k.lower() != "content-length"
                }

                async def call():
                    assert broker._client is not None
                    return await broker._client.request(
                        method, self.path, content=body, headers=headers
                    )

                assert broker._loop is not None
                future = asyncio.run_coroutine_threadsafe(call(), broker._loop)
                resp = future.result(timeout=20)
                self.send_response(resp.status_code)
                for key, val in resp.headers.items():
                    if key.lower() in {"content-length", "transfer-encoding", "connection"}:
                        continue
                    self.send_header(key, val)
                self.send_header("Content-Length", str(len(resp.content)))
                self.end_headers()
                self.wfile.write(resp.content)

            def do_GET(self):
                self._forward("GET")

            def do_POST(self):
                self._forward("POST")

        self._http_server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        port = self._http_server.server_address[1]
        app = build_http_app(
            self.runtime,
            allowed_hosts=[f"127.0.0.1:{port}"],
            allowed_origins=[f"http://127.0.0.1:{port}"],
        )

        def run_loop():
            async def runner():
                self._loop = asyncio.get_running_loop()
                async with app.router.lifespan_context(app):
                    async with httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=app),
                        base_url=f"http://127.0.0.1:{port}",
                    ) as client:
                        self._client = client
                        self._ready_q.put(None)
                        while True:
                            try:
                                self._stop_q.get_nowait()
                                break
                            except queue.Empty:
                                await asyncio.sleep(0.05)

            try:
                asyncio.run(runner())
            except BaseException as exc:
                self._ready_q.put(exc)

        self._loop_thread = threading.Thread(target=run_loop, daemon=True)
        self._loop_thread.start()
        err = self._ready_q.get(timeout=5)
        if err is not None:
            raise err

        self._http_thread = threading.Thread(target=self._http_server.serve_forever, daemon=True)
        self._http_thread.start()
        self.llm_url = f"http://127.0.0.1:{port}/llm"
        return self

    def __exit__(self, *_args):
        if self._http_server is not None:
            self._http_server.shutdown()
            self._http_server.server_close()
        if self._http_thread is not None:
            self._http_thread.join(timeout=5)
        self._stop_q.put(None)
        if self._loop_thread is not None:
            self._loop_thread.join(timeout=5)


def llm_runtime(tmp_path: Path, *, max_active: int = 2, llm_config: dict | None = None):
    """A started firm with one account per provider and its founder's work period begun."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    claude_auth = tmp_path / "claude-auth"
    claude_auth.write_text("claude-oauth-token", encoding="utf-8")
    claude_auth.chmod(0o600)

    codex_auth = tmp_path / "codex-auth.json"
    codex_auth.write_text('{"tokens":{"access_token":"codex-access"}}', encoding="utf-8")
    codex_auth.chmod(0o600)

    agy_auth = agy_account(tmp_path, expiry=4102444800)

    config: dict = {
        "max_active": 4,
        "staffing": False,
        "founder_profile": "main",
        "profiles": {
            "main": {
                "provider": "claude",
                "model": "sonnet",
                "effort": "medium",
                "accounts": ["claude_main"],
            },
        },
        "accounts": {
            "claude_main": {
                "provider": "claude",
                "auth_file": str(claude_auth),
                "max_active": max_active,
            },
            "codex_main": {
                "provider": "codex",
                "auth_file": str(codex_auth),
                "max_active": max_active,
            },
            "agy_main": {
                "provider": "agy",
                "auth_file": str(agy_auth),
                "max_active": max_active,
            },
        },
    }
    if llm_config is not None:
        config["llm"] = llm_config

    store = Store.scratch(tmp_path / "firm.sqlite3")
    runtime = make_runtime(tmp_path, config, mandate="Build reliable software.", store=store)
    runtime.start()
    founder = runtime.admit()
    assert founder is not None
    runtime.mark_started(founder.activation_id)
    return runtime, founder


def prepare_guest(
    tmp_path: Path,
    activation_token: str,
    llm_url: str,
    *,
    fake_bin: Path,
    base_env: dict[str, str] | None = None,
):
    """Install the guest launcher and shims; return their directories and a role's env.

    The env carries secrets the shims must scrub before running a provider CLI.
    """
    tmp_path.mkdir(parents=True, exist_ok=True)
    state_dir = tmp_path / "guest-state"
    creds_dir = tmp_path / "guest-creds"
    sessions_dir = tmp_path / "guest-sessions"
    state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    creds_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    sessions_dir.mkdir(mode=0o700, parents=True, exist_ok=True)

    shutil.copy(llm_cli.__file__, creds_dir / "llm-cli")
    shutil.copy(credential_mirror.__file__, creds_dir / "credential-mirror")
    for name, data in support_files().items():
        (creds_dir / name).write_bytes(data)
    (creds_dir / "llm-instructions").write_text(prompt("runtime_llm.md") + "\n", encoding="utf-8")
    (creds_dir / "activation-token").write_text(activation_token + "\n", encoding="utf-8")

    # install_shims prepends its bin directory to PATH; keep that to the guest's env.
    guest_base = f"{fake_bin}{os.pathsep}{os.path.dirname(sys.executable)}"
    with mock.patch.dict(os.environ, {"PATH": guest_base}):
        bin_dir = llm_cli.install_shims(state_dir, creds_dir, sessions_dir, llm_url)
        guest_path = os.environ["PATH"]

    role_home = tmp_path / "role-home"
    role_home.mkdir(parents=True, exist_ok=True)
    env = {
        "PATH": guest_path,
        "HOME": str(role_home),
        "USER": "role",
        "LOGNAME": "role",
        "LANG": "C.UTF-8",
        # Scrubbing targets that must NOT survive into real CLI child processes:
        "FIRM_ACTIVATION_TOKEN": activation_token,
        "FIRM_GITHUB_URL": "http://127.0.0.1:9999/github/token",
        "GH_TOKEN": "ghs_secret_should_be_scrubbed",
        "GITHUB_TOKEN": "ghs_secret_should_be_scrubbed_too",
        "ANTHROPIC_API_KEY": "sk-ant-should-be-scrubbed",
        "OPENAI_API_KEY": "sk-openai-should-be-scrubbed",
    }
    if base_env:
        env.update(base_env)
    return state_dir, creds_dir, sessions_dir, bin_dir, env


def run_shim(bin_dir: Path, provider: str, args: list[str], env: dict[str, str], **kwargs):
    return subprocess.run(
        [str(bin_dir / provider), *args],
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
        **kwargs,
    )


def run_main(fake_bin: Path, *argv: str) -> int:
    """``llm_cli.main`` in this process, finding the fake CLIs first and reading no stdin."""
    path = f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}"
    with (
        open(os.devnull, encoding="utf-8") as stdin,
        pytest.MonkeyPatch.context() as patch,
    ):
        patch.setenv("PATH", path)
        patch.setattr(sys, "stdin", stdin)
        return llm_cli.main(list(argv))
