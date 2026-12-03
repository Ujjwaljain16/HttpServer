"""HTTP response helpers."""

from __future__ import annotations

from email.utils import formatdate
from typing import Dict, Optional

SERVER_HEADER = "Multi-threaded HTTP Server"

# Reason phrases for the status codes this server emits. Keeping them in one
# place stops the same string from being typed differently in every call site.
REASON_PHRASES: Dict[int, str] = {
    200: "OK",
    201: "Created",
    204: "No Content",
    304: "Not Modified",
    400: "Bad Request",
    403: "Forbidden",
    404: "Not Found",
    405: "Method Not Allowed",
    413: "Payload Too Large",
    415: "Unsupported Media Type",
    429: "Too Many Requests",
    500: "Internal Server Error",
    501: "Not Implemented",
    503: "Service Unavailable",
    505: "HTTP Version Not Supported",
}

# Type map for the static files the server is willing to serve. Text formats are
# served inline (browsers and fetch() need that for the bundled demo pages);
# binary formats keep the attachment disposition.
CONTENT_TYPES: Dict[str, str] = {
    ".html": "text/html; charset=utf-8",
    ".htm": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".txt": "text/plain; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".ico": "image/x-icon",
    ".pdf": "application/pdf",
}

# Formats sent with Content-Disposition: attachment. Everything else in
# CONTENT_TYPES is served inline.
ATTACHMENT_EXTENSIONS = frozenset(
    {".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".pdf", ".txt"}
)


def content_type_for(filename: str) -> Optional[str]:
    """Return the Content-Type for a file name, or None when it is not served."""
    from pathlib import PurePath

    return CONTENT_TYPES.get(PurePath(filename).suffix.lower())


def _sanitize_header_value(value: object) -> str:
    """Make a header value safe to place on the wire.

    Header values must be single-line latin-1 text. A value carrying CR/LF would
    inject extra headers (or a whole response) and a non-latin-1 character would
    raise while encoding the response head, leaving the client with no reply at
    all. Replace both classes of characters instead.
    """
    text = str(value)
    text = text.replace("\r", " ").replace("\n", " ")
    return text.encode("latin-1", "replace").decode("latin-1")


def build_response(
    status_code: int,
    reason: str | None = None,
    headers: Dict[str, str] | None = None,
    body: bytes = b"",
    cors_headers: Dict[str, str] | None = None,
) -> bytes:
    """Assemble a complete HTTP/1.1 response."""
    if reason is None:
        reason = REASON_PHRASES.get(status_code, "Unknown")
    lines = [f"HTTP/1.1 {status_code} {reason}"]
    # Required headers
    base_headers = {
        "Date": formatdate(usegmt=True),
        "Server": SERVER_HEADER,
        "Content-Length": str(len(body)),
    }
    # Merge headers (caller can override if needed)
    merged = {**base_headers, **(headers or {})}

    # Add CORS headers if provided
    if cors_headers:
        merged.update(cors_headers)

    head = "\r\n".join(f"{k}: {_sanitize_header_value(v)}" for k, v in merged.items())
    return (lines[0] + "\r\n" + head + "\r\n\r\n").encode("latin-1") + body


def make_error_response(
    status_code: int,
    reason: str | None,
    body_text: str,
    close_connection: bool = False,
) -> bytes:
    """Create a standardized HTTP error response.

    Args:
        status_code: HTTP status code (e.g., 400, 403, 404, 405, 500)
        reason: HTTP reason phrase; None derives it from the status code
        body_text: Error message body text
        close_connection: Whether to close the connection (default: False for keep-alive)

    Returns:
        Complete HTTP response as bytes
    """
    # Encode body as UTF-8
    body = body_text.encode("utf-8")

    # Standard error response headers
    headers = {
        "Content-Type": "text/plain; charset=utf-8",
        "Content-Length": str(len(body)),
    }

    # Add Connection header based on close_connection parameter
    if close_connection:
        headers["Connection"] = "close"
    else:
        headers["Connection"] = "keep-alive"
        headers["Keep-Alive"] = "timeout=30, max=100"

    return build_response(status_code, reason, headers, body)


def make_method_not_allowed_response(allowed_methods: list[str], close_connection: bool = False) -> bytes:
    """Create a 405 Method Not Allowed response with Allow header.

    Args:
        allowed_methods: List of allowed HTTP methods (e.g., ["GET", "POST"])
        close_connection: Whether to close the connection (default: False)

    Returns:
        Complete HTTP 405 response as bytes
    """
    methods_str = ", ".join(allowed_methods)
    body_text = f"Method not allowed. Allowed methods: {methods_str}"

    body = body_text.encode("utf-8")

    headers = {
        "Content-Type": "text/plain; charset=utf-8",
        "Content-Length": str(len(body)),
        "Allow": methods_str,  # RFC 7231 requires Allow header for 405
    }

    # Add Connection header based on close_connection parameter
    if close_connection:
        headers["Connection"] = "close"
    else:
        headers["Connection"] = "keep-alive"
        headers["Keep-Alive"] = "timeout=30, max=100"

    return build_response(405, "Method Not Allowed", headers, body)


def make_service_unavailable_response(retry_after: int = 5, close_connection: bool = True) -> bytes:
    """Create a 503 Service Unavailable response with Retry-After header.

    Args:
        retry_after: Number of seconds to wait before retrying (default: 5)
        close_connection: Whether to close the connection (default: True)

    Returns:
        Complete HTTP 503 response as bytes
    """
    body_text = "Service temporarily unavailable. Please try again later."
    body = body_text.encode("utf-8")

    headers = {
        "Content-Type": "text/plain; charset=utf-8",
        "Content-Length": str(len(body)),
        "Retry-After": str(retry_after),  # RFC 7231 requires Retry-After for 503
    }

    # Add Connection header based on close_connection parameter
    if close_connection:
        headers["Connection"] = "close"
    else:
        headers["Connection"] = "keep-alive"
        headers["Keep-Alive"] = "timeout=30, max=100"

    return build_response(503, "Service Unavailable", headers, body)
