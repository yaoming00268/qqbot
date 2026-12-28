"""Warm local loopback RPC bridge for sub-5ms native Rust CLI dispatch."""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
from pathlib import Path
import secrets
import socketserver
import threading
from typing import Optional
import weakref


def rpc_sidecar_path(database_path) -> Path:
    db = Path(database_path).resolve()
    return db.with_name(db.name + ".rpc.json")


def _dispatch_cli_argv(argv: list[str], cwd: str = "") -> tuple[int, str]:
    """Execute console_tools.cli.run_argv(argv) without mutating process-global cwd or sys.stdout."""
    from console_tools import cli as console_cli

    try:
        base_dir = cwd if (cwd and os.path.isdir(cwd)) else None
        return console_cli.run_argv(argv, base_dir=base_dir, isolate_stdout=False)
    except Exception as err:
        line = json.dumps(
            {
                "ok": False,
                "code": "CONSOLE_RPC_ERROR",
                "error": f"{type(err).__name__}: {err}",
            },
            ensure_ascii=False,
        )
        return 1, line


class _ThreadedTCPServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    daemon_threads = True
    allow_reuse_address = True

    def server_bind(self):
        # Avoid slow Windows reverse-DNS lookup in socket.getfqdn("127.0.0.1").
        self.socket.setsockopt(socketserver.socket.SOL_SOCKET, socketserver.socket.SO_REUSEADDR, 1)
        self.socket.bind(self.server_address)
        self.server_address = self.socket.getsockname()
        self.server_name = "127.0.0.1"
        self.server_port = self.server_address[1]


class ConsoleRpcServer:
    """Thread-backed local 127.0.0.1 TCP line-JSON RPC server paired with a ConsoleBroker DB."""

    def __init__(self, database_path, *, on_dispatch=None):
        self.database_path = Path(database_path).resolve()
        self.sidecar = rpc_sidecar_path(self.database_path)
        self.token = secrets.token_urlsafe(32)
        self._on_dispatch = on_dispatch
        self._dispatch_lock = threading.Lock()
        self._server: Optional[_ThreadedTCPServer] = None
        self._thread: Optional[threading.Thread] = None
        self.port: int = 0

    def start(self) -> dict:
        if self._server is not None:
            return {"port": self.port, "sidecar": str(self.sidecar)}
        owner = self

        class Handler(socketserver.StreamRequestHandler):
            def handle(self):
                try:
                    raw = self.rfile.readline(2 * 1024 * 1024)
                    if not raw or not raw.endswith(b"\n"):
                        return
                    req = json.loads(raw.decode("utf-8"))
                    if not isinstance(req, dict) or not secrets.compare_digest(
                        str(req.get("token", "")), owner.token
                    ):
                        resp = {"exit_code": 1, "line": json.dumps({"ok": False, "error": "unauthorized"}, ensure_ascii=False)}
                    else:
                        argv = req.get("argv")
                        if not isinstance(argv, list) or not all(isinstance(x, str) for x in argv):
                            resp = {"exit_code": 2, "line": json.dumps({"ok": False, "error": "invalid_argv"}, ensure_ascii=False)}
                        else:
                            cwd = str(req.get("cwd") or "")
                            code, line = _dispatch_cli_argv(argv, cwd=cwd)
                            if code == 0 and owner._on_dispatch is not None:
                                with contextlib.suppress(Exception):
                                    owner._on_dispatch()
                            resp = {"exit_code": code, "line": line}
                except Exception as err:
                    resp = {
                        "exit_code": 1,
                        "line": json.dumps({"ok": False, "error": str(err)}, ensure_ascii=False),
                    }
                self.wfile.write((json.dumps(resp, ensure_ascii=False) + "\n").encode("utf-8"))
                self.wfile.flush()

        self._server = _ThreadedTCPServer(("127.0.0.1", 0), Handler)
        self.port = int(self._server.server_address[1])
        self.sidecar.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "database": str(self.database_path),
            "port": self.port,
            "token": self.token,
            "pid": os.getpid(),
            "db_hash": hashlib.sha256(str(self.database_path).encode("utf-8")).hexdigest()[:16],
        }
        tmp = self.sidecar.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self.sidecar)
        with contextlib.suppress(OSError):
            os.chmod(self.sidecar, 0o600)
        self._thread = threading.Thread(target=self._server.serve_forever, name="console-rpc", daemon=True)
        self._thread.start()
        self._finalizer = weakref.finalize(self, _shutdown_rpc_server, self._server, self._thread, self.sidecar, self.token)
        return {"port": self.port, "sidecar": str(self.sidecar)}

    def close(self):
        finalizer = getattr(self, "_finalizer", None)
        if finalizer is not None:
            finalizer.detach()
            self._finalizer = None
        server = self._server
        thread = self._thread
        self._server = None
        self._thread = None
        _shutdown_rpc_server(server, thread, self.sidecar, self.token)


def _shutdown_rpc_server(server, thread, sidecar: Path, token: str):
    if server is not None:
        with contextlib.suppress(Exception):
            server.shutdown()
        with contextlib.suppress(Exception):
            server.server_close()
    if thread is not None and thread.is_alive() and thread is not threading.current_thread():
        with contextlib.suppress(Exception):
            thread.join(timeout=2.0)
    try:
        if sidecar.is_file():
            saved = json.loads(sidecar.read_text(encoding="utf-8"))
            if saved.get("token") == token:
                sidecar.unlink()
    except (OSError, ValueError):
        pass
