"""Shared fixtures and a minimal HTTP client for the integration tests.

The server is started as a real subprocess on an ephemeral port (``server.py 0``
prints the port it bound), so the tests exercise the actual socket path instead
of calling handlers directly.
"""

from __future__ import annotations

import select
import socket
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SERVER_SCRIPT = REPO_ROOT / "server.py"

# Small but representative static site, created per test session in a temp dir.
SITE_FILES = {
    "index.html": b"<html><body>home</body></html>",
    "about.html": b"<html><body>about</body></html>",
    "style.css": b"body { color: #333; }",
    "app.js": b"console.log('hi');",
    "data.json": b'{"answer": 42}',
    "notes.txt": b"plain text file",
    "logo.png": b"\x89PNG\r\n\x1a\n" + b"\x00" * 24,
    "empty.json": b"",
}


def read_response(sock: socket.socket, read_body: bool = True) -> tuple[int, dict[str, str], bytes]:
    """Parse one HTTP response off the socket."""
    buffer = b""
    while b"\r\n\r\n" not in buffer:
        chunk = sock.recv(65536)
        if not chunk:
            raise ConnectionError("connection closed before the headers were complete")
        buffer += chunk

    head, rest = buffer.split(b"\r\n\r\n", 1)
    lines = head.split(b"\r\n")
    status_line = lines[0].decode("latin-1")
    parts = status_line.split(" ", 2)
    if len(parts) < 2:
        raise AssertionError(f"malformed status line: {status_line!r}")
    status = int(parts[1])

    headers: dict[str, str] = {}
    for line in lines[1:]:
        if not line:
            continue
        name, _, value = line.partition(b":")
        headers[name.decode("latin-1").strip().lower()] = value.decode("latin-1").strip()

    if not read_body:
        return status, headers, rest

    length = int(headers.get("content-length", "0"))
    while len(rest) < length:
        chunk = sock.recv(65536)
        if not chunk:
            break
        rest += chunk
    return status, headers, rest[:length]


@dataclass
class Server:
    """Handle to a running server subprocess."""

    proc: subprocess.Popen
    port: int
    host: str = "127.0.0.1"

    def connect(self, timeout: float = 5.0) -> socket.socket:
        sock = socket.create_connection((self.host, self.port), timeout=timeout)
        sock.settimeout(timeout)
        return sock

    def request(
        self,
        method: str = "GET",
        path: str = "/",
        headers: dict[str, str] | None = None,
        body: bytes = b"",
        version: str = "HTTP/1.1",
        host: str | None = None,
        read_body: bool = True,
    ) -> tuple[int, dict[str, str], bytes]:
        lines = [f"{method} {path} {version}"]
        send_host = host if host is not None else f"127.0.0.1:{self.port}"
        if send_host:
            lines.append(f"Host: {send_host}")
        supplied = {name.lower() for name in (headers or {})}
        for name, value in (headers or {}).items():
            lines.append(f"{name}: {value}")
        if body and "content-length" not in supplied:
            lines.append(f"Content-Length: {len(body)}")
        raw = ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1") + body

        sock = self.connect()
        try:
            sock.sendall(raw)
            return read_response(sock, read_body=read_body)
        finally:
            sock.close()

    def send_raw(self, raw: bytes, read_body: bool = True) -> tuple[int, dict[str, str], bytes]:
        sock = self.connect()
        try:
            sock.sendall(raw)
            return read_response(sock, read_body=read_body)
        finally:
            sock.close()

    def stop(self) -> None:
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:  # pragma: no cover - last resort
                self.proc.kill()
                self.proc.wait(timeout=5)


def _drain(stream) -> None:
    """Keep the child's stdout pipe from filling up and blocking the server."""
    for _ in stream:
        pass


def start_server(resources_dir: Path, *extra_args: str, timeout: float = 20.0) -> Server:
    """Launch server.py on an ephemeral port and wait until it is listening."""
    cmd = [
        sys.executable,
        str(SERVER_SCRIPT),
        "0",  # ephemeral port, printed once bound
        "127.0.0.1",
        "4",
        "--resources",
        str(resources_dir),
        *extra_args,
    ]
    proc = subprocess.Popen(
        cmd,
        cwd=str(REPO_ROOT),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
    )
    assert proc.stdout is not None
    deadline = time.time() + timeout
    port: int | None = None
    while time.time() < deadline:
        ready, _, _ = select.select([proc.stdout], [], [], 0.5)
        if not ready:
            if proc.poll() is not None:
                break
            continue
        line = proc.stdout.readline()
        if "Server listening on" in line:
            port = int(line.rsplit(":", 1)[1].strip())
            break

    if port is None:
        proc.kill()
        raise RuntimeError("server did not start listening in time")

    threading.Thread(target=_drain, args=(proc.stdout,), daemon=True).start()
    return Server(proc=proc, port=port)


@pytest.fixture(scope="session")
def site(tmp_path_factory) -> Path:
    root = tmp_path_factory.mktemp("site")
    for name, content in SITE_FILES.items():
        (root / name).write_bytes(content)
    return root


@pytest.fixture(scope="session")
def server(site: Path):
    """A server with rate limiting disabled so test volume cannot trip 429s."""
    handle = start_server(site, "--disable-rate-limit")
    try:
        yield handle
    finally:
        handle.stop()


@pytest.fixture(scope="session")
def throttled_server(site: Path):
    """A server with a tiny burst budget, for the 429 path."""
    handle = start_server(site, "--rate-limit-burst", "3", "--rate-limit-per-minute", "1000")
    try:
        yield handle
    finally:
        handle.stop()
