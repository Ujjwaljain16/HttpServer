"""
HTTP Request Parser

This module handles the low-level parsing of HTTP requests from raw socket data.
It's responsible for:
- Reading HTTP headers from a socket until we find the end marker
- Parsing the request line (method, path, version)
- Parsing individual headers into a dictionary
- Handling different character encodings properly

The parser follows HTTP/1.1 specification and includes basic security checks.
"""

from __future__ import annotations

import re
import socket
from typing import Dict, Tuple

# HTTP protocol constants
CRLF = b"\r\n"                    # Carriage return + line feed
HEADER_TERMINATOR = b"\r\n\r\n"   # Marks the end of HTTP headers

# Versions this server implements. Anything else gets 505 HTTP Version Not Supported.
SUPPORTED_VERSIONS = ("HTTP/1.0", "HTTP/1.1")

# RFC 7230 token characters (method names and header names)
_TOKEN_RE = re.compile(rb"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")


class BadRequestError(Exception):
    """Raised when an HTTP request is malformed or invalid."""
    pass


class HeaderTooLargeError(Exception):
    """Raised when HTTP headers exceed the maximum allowed size."""
    pass


class UnsupportedVersionError(BadRequestError):
    """Raised when the request uses an HTTP version this server does not speak (505)."""
    pass


class TransferEncodingNotSupported(BadRequestError):
    """Raised for requests that use Transfer-Encoding, which this server does not decode (501)."""
    pass


def receive_http_request(
    sock: socket.socket,
    max_header_size: int = 8192,
    header_timeout: float | None = None,
    timeout: float | None = 2.0,
) -> Tuple[bytes, bytes]:
    """
    Read HTTP request from socket until we find the header terminator.

    This function reads data from the socket in chunks until it finds the
    double CRLF that marks the end of HTTP headers. It also enforces a
    maximum header size to prevent memory exhaustion attacks.

    Args:
        sock: The socket to read from
        max_header_size: Maximum size of headers in bytes (default: 8KB)
        header_timeout: Deprecated - use 'timeout' instead
        timeout: How long to wait for headers (default: 2 seconds)

    Returns:
        Tuple of (header_bytes, body_bytes) - the raw bytes split at the header boundary

    Raises:
        HeaderTooLargeError: If headers exceed max_header_size
        BadRequestError: If the request is malformed
    """
    effective_timeout = timeout if timeout is not None else header_timeout
    if effective_timeout is None:
        effective_timeout = 2.0

    prev_timeout = sock.gettimeout()
    sock.settimeout(effective_timeout)
    try:
        buffer = bytearray()
        while True:
            chunk = sock.recv(4096)
            if not chunk:
                break
            buffer.extend(chunk)
            if len(buffer) > max_header_size:
                raise HeaderTooLargeError("HTTP header section exceeds limit")
            idx = buffer.find(HEADER_TERMINATOR)
            if idx != -1:
                end = idx + len(HEADER_TERMINATOR)
                return bytes(buffer[:end]), bytes(buffer[end:])
        raise BadRequestError("Connection closed before headers complete")
    except socket.timeout as exc:
        raise BadRequestError("Timed out reading headers") from exc
    finally:
        sock.settimeout(prev_timeout)


def _parse_request_line(raw_line: bytes) -> Tuple[str, str, str]:
    """Split and validate the request line into (method, target, version)."""
    if not raw_line:
        raise BadRequestError("Empty request line")
    parts = raw_line.split(b" ")
    # Exactly three space-separated fields; extra spaces are not allowed.
    if len(parts) != 3 or any(not part for part in parts):
        raise BadRequestError("Malformed request line")

    method_raw, target_raw, version_raw = parts
    if not _TOKEN_RE.match(method_raw):
        raise BadRequestError("Malformed request method")

    method = method_raw.decode("latin-1")
    target = target_raw.decode("latin-1")
    version = version_raw.decode("latin-1")

    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in target):
        raise BadRequestError("Control character in request target")
    if not (target.startswith("/") or target == "*"):
        raise BadRequestError("Unsupported request target form")

    if version not in SUPPORTED_VERSIONS:
        raise UnsupportedVersionError(f"Unsupported HTTP version: {version}")

    return method, target, version


def parse_http_request(raw_headers: bytes) -> Tuple[str, str, str, Dict[str, str]]:
    """Parse the start-line and headers into structures.

    - Returns (method, path, version, headers_dict)
    - Header names are case-insensitive (lower-cased keys)
    - Supports obsolete line folding: continuation lines starting with space or tab
      are appended to the previous header value with a single space
    - Rejects duplicate Content-Length headers (request smuggling) and any
      Transfer-Encoding header, which this server does not implement
    """
    try:
        if HEADER_TERMINATOR not in raw_headers:
            raise BadRequestError("Headers not terminated")
        head = raw_headers.split(HEADER_TERMINATOR, 1)[0]
        raw_lines = head.split(CRLF)
        if not raw_lines:
            raise BadRequestError("Empty request")

        method, path, version = _parse_request_line(raw_lines[0])

        # Unfold headers: join lines starting with SP/HTAB to previous header
        unfolded: list[bytes] = []
        for line in raw_lines[1:]:
            if not line:
                continue
            if line[:1] in (b" ", b"\t") and unfolded:
                unfolded[-1] = unfolded[-1] + b" " + line.lstrip()
            else:
                unfolded.append(line)

        headers: Dict[str, str] = {}
        for line in unfolded:
            if b":" not in line:
                raise BadRequestError("Malformed header line")
            name_raw, value_raw = line.split(b":", 1)
            if not _TOKEN_RE.match(name_raw):
                raise BadRequestError("Malformed header name")
            name = name_raw.decode("latin-1").strip().lower()
            value = value_raw.decode("latin-1").strip()

            if name == "content-length":
                if name in headers and headers[name] != value:
                    raise BadRequestError("Conflicting Content-Length headers")
                if name in headers:
                    raise BadRequestError("Duplicate Content-Length headers")
            if name == "transfer-encoding":
                raise TransferEncodingNotSupported(
                    "Transfer-Encoding is not supported; send a Content-Length instead"
                )
            headers[name] = value

        return method, path, version, headers
    except BadRequestError:
        raise
    except Exception as exc:
        raise BadRequestError("Failed to parse HTTP request") from exc


def parse_content_length(headers: Dict[str, str], default: int = 0, maximum: int | None = None) -> int:
    """Return a validated Content-Length value.

    Raises:
        BadRequestError: if the header is not a non-negative integer, or exceeds
            ``maximum`` when one is given.
    """
    raw = headers.get("content-length")
    if raw is None or raw == "":
        return default
    if not raw.isdigit():
        raise BadRequestError("Invalid Content-Length header")
    value = int(raw)
    if maximum is not None and value > maximum:
        raise BadRequestError(f"Content-Length {value} exceeds limit of {maximum} bytes")
    return value
