#!/usr/bin/env python3
"""
Multi-threaded HTTP Server

A production-ready HTTP/1.1 server built from scratch using Python's standard library.
This server demonstrates advanced networking concepts, concurrent programming, and
comprehensive security measures.

Features:
- Multi-threading with bounded thread pools
- HTTP/1.1 persistent connections with keep-alive
- Comprehensive security (path traversal protection, rate limiting, host validation)
- Real-time monitoring and metrics collection
- File serving (HTML, CSS, JS, JSON, images) with conditional GET support
- CORS support for web applications
- Graceful shutdown handling
"""

from __future__ import annotations

# Standard library imports
import argparse
import json
import logging
import os
import signal
import socket
import threading
import time
from dataclasses import dataclass, replace
from datetime import timezone
from email.utils import formatdate, parsedate_to_datetime
from pathlib import Path
from typing import Tuple

# Our custom modules - organized by functionality
from server_lib.logger import setup_logging, get_logger, log_thread_status
from server_lib.metrics import record_request_metrics, get_metrics_collector
from server_lib.metrics_endpoint import handle_metrics_request
from server_lib.rate_limiter import check_rate_limit, get_rate_limiter, configure_rate_limiter
from server_lib.request_limiter import validate_request_size
from server_lib.cors import handle_cors_preflight
from server_lib.security_dashboard import handle_security_dashboard_request, record_security_event

from server_lib.http_parser import (
    receive_http_request,
    parse_http_request,
    parse_content_length,
    BadRequestError,
    HeaderTooLargeError,
    UnsupportedVersionError,
    TransferEncodingNotSupported,
)
from server_lib.response import (
    build_response,
    make_error_response,
    make_method_not_allowed_response,
    make_service_unavailable_response,
    content_type_for,
    ATTACHMENT_EXTENSIONS,
)
from server_lib.security import (
    safe_resolve_path,
    validate_host_header,
    ForbiddenError,
    HostMissingError,
    HostMismatchError,
)
from server_lib.threadpool import ThreadPool


# Limits and defaults
DEFAULT_MAX_BODY_SIZE = 10 * 1024 * 1024      # 10 MiB request bodies
DEFAULT_MAX_HEADER_SIZE = 8192                # 8 KiB header sections
MAX_SERVED_FILE_SIZE = 32 * 1024 * 1024       # 32 MiB static files
MAX_REQUESTS_PER_CONNECTION = 100
IDLE_TIMEOUT = 30.0
ALLOWED_METHODS = ["GET", "HEAD", "POST", "OPTIONS"]
RATE_LIMIT_CLEANUP_INTERVAL = 300.0           # prune idle IPs every 5 minutes

_START_TIME = time.time()

SERVER_VERSION = "1.1.0"


@dataclass(frozen=True)
class ServerConfig:
    """Everything the connection handlers need to know about the running server."""

    host: str = "127.0.0.1"
    port: int = 8080
    thread_pool_size: int = 10
    resources_dir: Path = Path("resources")
    max_body_size: int = DEFAULT_MAX_BODY_SIZE
    max_header_size: int = DEFAULT_MAX_HEADER_SIZE
    queue_max: int = 32


def send_response_chunked(sock: socket.socket, response: bytes, chunk_size: int = 8192) -> None:
    """
    Send HTTP response data in manageable chunks.

    This prevents overwhelming the socket buffer when sending large files.
    We break the response into 8KB chunks and send them one by one.

    Args:
        sock: The client socket to send data to
        response: The complete HTTP response as bytes
        chunk_size: How big each chunk should be (8KB is a good default)
    """
    try:
        # Break the response into chunks and send them one by one
        # This prevents memory issues with large files
        for i in range(0, len(response), chunk_size):
            chunk = response[i:i + chunk_size]
            sock.sendall(chunk)

    except Exception as e:
        # If sending fails, log the error and re-raise it
        logger = get_logger()
        logger.error(f"Failed to send response chunk: {e}")
        raise


# Global shutdown event - when this is set, the server stops accepting new connections
_shutdown_event = threading.Event()


def _handle_sigint(signum, frame):
    """
    Handle SIGINT (Ctrl+C) signal for graceful shutdown.

    When the user presses Ctrl+C, we set the shutdown event instead of
    immediately killing the server. This allows us to finish processing
    current requests before shutting down.
    """
    logging.getLogger("server").info("SIGINT received; initiating graceful shutdown")
    _shutdown_event.set()


def _positive_int(value: str) -> int:
    try:
        number = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"expected an integer, got {value!r}") from exc
    if number < 1:
        raise argparse.ArgumentTypeError(f"must be at least 1, got {number}")
    return number


def _port_number(value: str) -> int:
    try:
        number = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"expected an integer port, got {value!r}") from exc
    if not 0 <= number <= 65535:
        raise argparse.ArgumentTypeError(f"port must be between 0 and 65535, got {number}")
    return number


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """
    Parse command line arguments for the HTTP server.

    The server accepts three optional positional arguments:
    - port: Which TCP port to listen on (default: 8080, 0 picks a free port)
    - host: Which IP address to bind to (default: 127.0.0.1)
    - thread_pool_size: How many worker threads to use (default: 10)

    Returns:
        Parsed arguments as a namespace object
    """
    parser = argparse.ArgumentParser(
        prog="server.py",
        description="Multi-threaded HTTP server with security and monitoring features",
        epilog=(
            "Examples:\n"
            "  python server.py                    # Default: localhost:8080, 10 threads\n"
            "  python server.py 9090               # Port 9090, localhost, 10 threads\n"
            "  python server.py 9090 0.0.0.0       # Port 9090, all interfaces, 10 threads\n"
            "  python server.py 9090 0.0.0.0 32    # Port 9090, all interfaces, 32 threads\n"
        ),
        formatter_class=argparse.RawTextHelpFormatter,
    )

    # All arguments are optional with sensible defaults
    parser.add_argument("port", nargs="?", type=_port_number, default=8080,
                       help="TCP port to listen on, 0 for an ephemeral port (default: 8080)")
    parser.add_argument("host", nargs="?", default="127.0.0.1",
                       help="IP address to bind to (default: 127.0.0.1)")
    parser.add_argument("thread_pool_size", nargs="?", type=_positive_int, default=10,
                       help="Number of worker threads (default: 10)")
    parser.add_argument("--resources", default=None, metavar="DIR",
                       help="Directory to serve static files from (default: <script>/resources)")
    parser.add_argument("--max-body-size", type=_positive_int, default=DEFAULT_MAX_BODY_SIZE,
                       metavar="BYTES",
                       help=f"Largest accepted request body in bytes (default: {DEFAULT_MAX_BODY_SIZE})")
    parser.add_argument("--rate-limit-per-minute", type=_positive_int, default=120, metavar="N",
                       help="Per-IP request budget per minute (default: 120)")
    parser.add_argument("--rate-limit-burst", type=_positive_int, default=30, metavar="N",
                       help="Per-IP burst budget within the 2 second window (default: 30)")
    parser.add_argument("--disable-rate-limit", action="store_true",
                       help="Serve without any rate limiting (load tests, local demos)")
    parser.add_argument("--version", action="version", version=f"%(prog)s {SERVER_VERSION}")

    return parser.parse_args(argv)


def resolve_resources_dir(override: str | Path | None = None) -> Path:
    """
    Return the static-file directory, creating its uploads subdirectory.

    The default is anchored to the script location rather than the current
    working directory, so `python /path/to/server.py` works from anywhere
    instead of silently serving an empty tree.
    """
    if override is None:
        resources_dir = Path(__file__).resolve().parent / "resources"
    else:
        resources_dir = Path(override).expanduser().resolve()

    (resources_dir / "uploads").mkdir(parents=True, exist_ok=True)
    return resources_dir


def send_503(sock: socket.socket, client_addr: tuple[str, int]) -> None:
    """Send 503 Service Unavailable response when thread pool is saturated.

    Args:
        sock: Client socket to send response to
        client_addr: Client address tuple (ip, port) for logging
    """
    logger = get_logger()
    try:
        # Send standardized 503 response with Retry-After header
        response = make_service_unavailable_response(retry_after=5, close_connection=True)
        sock.sendall(response)
        logger.warning("503 Service Unavailable sent to %s:%d (thread pool saturated)",
                       client_addr[0], client_addr[1])
    except Exception as e:
        logger.error("Error sending 503 to %s:%d: %s", client_addr[0], client_addr[1], e)
    finally:
        sock.close()


def _conditional_headers(target: Path, headers: dict) -> tuple[dict, bool]:
    """Build caching headers for a static file and answer "not modified?".

    Returns (headers_to_send, not_modified). Both ETag (strong, quoting size and
    mtime) and Last-Modified are emitted; a request matching either gets a 304.
    """
    stat = target.stat()
    etag = f'"{stat.st_size:x}-{int(stat.st_mtime):x}"'
    last_modified = formatdate(stat.st_mtime, usegmt=True)

    out = {"ETag": etag, "Last-Modified": last_modified, "Cache-Control": "no-cache"}

    inm = headers.get("if-none-match", "")
    if inm:
        candidates = {token.strip() for token in inm.split(",")}
        if "*" in candidates or etag in candidates:
            return out, True

    ims = headers.get("if-modified-since", "")
    if ims:
        try:
            since = parsedate_to_datetime(ims)
        except (TypeError, ValueError):
            since = None
        if since is not None:
            if since.tzinfo is None:
                since = since.replace(tzinfo=timezone.utc)
            if int(stat.st_mtime) <= int(since.timestamp()):
                return out, True

    return out, False


def handle_get(
    path: str,
    headers: dict,
    resources_dir: Path,
    keep_alive: bool,
    client_addr: str | None = None,
    head_only: bool = False,
) -> tuple[int, bytes]:
    """Serve a static file. Returns (status_code, response_bytes)."""
    # Map / to index.html
    req_path = "index.html" if path == "/" else path.lstrip("/")

    try:
        target = safe_resolve_path(req_path, resources_dir, client_addr)
    except ForbiddenError:
        return 403, make_error_response(403, "Forbidden", "Forbidden", close_connection=not keep_alive)

    if not target.exists() or not target.is_file():
        return 404, make_error_response(404, "Not Found", "Not Found", close_connection=not keep_alive)

    content_type = content_type_for(target.name)
    if content_type is None:
        return 415, make_error_response(
            415, "Unsupported Media Type", "Unsupported file type", close_connection=not keep_alive
        )

    caching_headers, not_modified = _conditional_headers(target, headers)
    if not_modified:
        headers_out = dict(caching_headers)
        if keep_alive:
            headers_out["Connection"] = "keep-alive"
            headers_out["Keep-Alive"] = "timeout=30, max=100"
        else:
            headers_out["Connection"] = "close"
        return 304, build_response(304, None, headers_out, b"")

    file_size = target.stat().st_size
    if file_size > MAX_SERVED_FILE_SIZE:
        logger = get_logger()
        logger.error("Refusing to serve %s: %d bytes exceeds %d byte cap",
                     target.name, file_size, MAX_SERVED_FILE_SIZE)
        return 500, make_error_response(
            500, "Internal Server Error", "File exceeds maximum servable size",
            close_connection=not keep_alive,
        )

    try:
        data = target.read_bytes()
    except OSError as e:
        get_logger().error("Error reading file %s: %s", target.name, e)
        return 500, make_error_response(
            500, "Internal Server Error", "File read error", close_connection=not keep_alive
        )

    headers_out = {"Content-Type": content_type, **caching_headers}
    if target.suffix.lower() in ATTACHMENT_EXTENSIONS:
        safe_name = target.name.replace('"', "")
        headers_out["Content-Disposition"] = f'attachment; filename="{safe_name}"'
    if keep_alive:
        headers_out["Connection"] = "keep-alive"
        headers_out["Keep-Alive"] = "timeout=30, max=100"
    else:
        headers_out["Connection"] = "close"

    logger = get_logger()
    if file_size > 1024 * 1024:
        logger.info("Serving large file: %s (%d bytes)", target.name, file_size)
    else:
        logger.debug("Serving file: %s (%d bytes)", target.name, file_size)

    # HEAD must carry the representation's Content-Length but no body.
    headers_out["Content-Length"] = str(len(data))
    body = b"" if head_only else data
    return 200, build_response(200, "OK", headers_out, body)


def handle_post(
    path: str,
    headers: dict,
    body_bytes: bytes,
    resources_dir: Path,
    keep_alive: bool,
) -> tuple[int, bytes]:
    """Accept a JSON document and store it under resources/uploads."""
    content_type = headers.get("content-type", "").split(";")[0].strip().lower()
    if content_type != "application/json":
        return 415, make_error_response(
            415, "Unsupported Media Type", "Only application/json accepted", close_connection=not keep_alive
        )

    # Only allow /upload path in this iteration
    if path.rstrip("/") != "/upload":
        return 404, make_error_response(404, "Not Found", "Not Found", close_connection=not keep_alive)

    # Parse JSON
    try:
        obj = json.loads(body_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return 400, make_error_response(400, "Bad Request", "Invalid JSON", close_connection=not keep_alive)

    from server_lib.utils import generate_upload_filename

    uploads_dir = resources_dir / "uploads"
    uploads_dir.mkdir(parents=True, exist_ok=True)
    final = uploads_dir / generate_upload_filename()
    tmp = final.with_suffix(".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, final)

    resp_body = json.dumps({
        "status": "success",
        "message": "File created successfully",
        "filepath": f"/uploads/{final.name}",
    }, ensure_ascii=False).encode("utf-8")
    headers_out = {"Content-Type": "application/json; charset=utf-8"}
    if keep_alive:
        headers_out["Connection"] = "keep-alive"
        headers_out["Keep-Alive"] = "timeout=30, max=100"
    else:
        headers_out["Connection"] = "close"
    return 201, build_response(201, "Created", headers_out, resp_body)


def handle_health(config: ServerConfig) -> tuple[int, bytes]:
    """Liveness/readiness endpoint with a little runtime context."""
    collector = get_metrics_collector()
    summary = collector.get_summary_stats()
    payload = {
        "status": "ok",
        "server": "multi-threaded-http-server",
        "version": SERVER_VERSION,
        "host": config.host,
        "port": config.port,
        "uptime_seconds": round(time.time() - _START_TIME, 3),
        "requests_total": summary.get("total_requests", 0),
        "errors_total": summary.get("total_errors", 0),
    }
    body = json.dumps(payload).encode("utf-8")
    headers = {"Content-Type": "application/json; charset=utf-8", "Cache-Control": "no-cache"}
    return 200, build_response(200, "OK", headers, body)


def _safe_send(sock: socket.socket, payload: bytes) -> bool:
    """Send a response, tolerating a client that already hung up."""
    try:
        if len(payload) > 1024 * 1024:
            send_response_chunked(sock, payload)
        else:
            sock.sendall(payload)
        return True
    except OSError:
        return False


def _read_exact_body(
    sock: socket.socket,
    leftover: bytes,
    content_length: int,
    max_body_size: int,
) -> tuple[bytes | None, str]:
    """Read a request body of exactly `content_length` bytes.

    Returns (body, problem). body is None when the body could not be read
    completely; problem names the reason to report.
    """
    if content_length > max_body_size:
        return None, "too_large"
    if len(leftover) >= content_length:
        return leftover[:content_length], ""

    buffer = bytearray(leftover)
    try:
        while len(buffer) < content_length:
            chunk = sock.recv(min(65536, content_length - len(buffer)))
            if not chunk:
                return None, "short"
            buffer.extend(chunk)
    except OSError:
        return None, "short"
    return bytes(buffer), ""


def _dispatch(
    method: str,
    path: str,
    headers: dict,
    body: bytes,
    config: ServerConfig,
    keep_alive: bool,
    client_addr: str,
) -> tuple[int, bytes]:
    """Route a parsed request to its handler. Returns (status, response)."""
    # Handle CORS preflight requests
    if method == "OPTIONS":
        origin = headers.get("origin", "")
        request_method = headers.get("access-control-request-method", "")
        raw_requested = headers.get("access-control-request-headers", "")
        request_headers = [h.strip() for h in raw_requested.split(",") if h.strip()]
        status_code, resp_headers = handle_cors_preflight(origin, request_method, request_headers)
        resp_headers = dict(resp_headers)
        if not keep_alive:
            resp_headers["Connection"] = "close"
        return status_code, build_response(status_code, None, resp_headers, b"")

    if path == "/metrics":
        status_code, resp_headers, resp_body = handle_metrics_request(path, headers)
        return status_code, build_response(status_code, None, resp_headers, resp_body)

    if path == "/security-dashboard":
        status_code, resp_headers, resp_body = handle_security_dashboard_request(path, headers)
        return status_code, build_response(status_code, None, resp_headers, resp_body)

    if path in ("/healthz", "/health"):
        return handle_health(config)

    if method in ("GET", "HEAD"):
        return handle_get(
            path, headers, config.resources_dir, keep_alive, client_addr, head_only=(method == "HEAD")
        )

    if method == "POST":
        return handle_post(path, headers, body, config.resources_dir, keep_alive)

    return 405, make_method_not_allowed_response(ALLOWED_METHODS, close_connection=not keep_alive)


def handle_client(sock: socket.socket, addr: Tuple[str, int], config: ServerConfig) -> None:
    """Handle a client connection with persistent connection support.

    Reads, validates and dispatches requests until the client disconnects, the
    request cap is reached, or the server shuts down.
    """
    logger = get_logger()
    client_addr = f"{addr[0]}:{addr[1]}"

    sock.settimeout(IDLE_TIMEOUT)
    requests_handled = 0
    request_started = time.time()

    def reject(status: int, message: str, method: str = "-", path: str = "-") -> None:
        """Send an error response and count it in the metrics.

        Requests refused before routing (framing, host, rate limit) are still
        requests; leaving them out of http_requests_total made the counters
        disagree with reality.
        """
        resp = make_error_response(status, None, message, close_connection=True)
        _safe_send(sock, resp)
        record_request_metrics(
            method, path, status, (time.time() - request_started) * 1000, client_addr, len(resp)
        )

    logger.debug("Handling client %s, max_requests=%d, timeout=%.0fs",
                 client_addr, MAX_REQUESTS_PER_CONNECTION, IDLE_TIMEOUT)

    try:
        while requests_handled < MAX_REQUESTS_PER_CONNECTION and not _shutdown_event.is_set():
            request_started = time.time()
            try:
                raw, leftover = receive_http_request(sock, max_header_size=config.max_header_size)
            except HeaderTooLargeError as e:
                reject(400, str(e))
                break
            except BadRequestError as e:
                reject(400, str(e))
                break
            except socket.timeout:
                logger.debug("Client %s idle timeout after %d requests", client_addr, requests_handled)
                break

            # Parse request (version, framing and duplicate-header checks happen here)
            try:
                method, path, version, headers = parse_http_request(raw)
            except UnsupportedVersionError as e:
                reject(505, str(e))
                break
            except TransferEncodingNotSupported as e:
                reject(501, str(e))
                break
            except BadRequestError as e:
                reject(400, str(e))
                break

            # 1. Rate limiting
            rate_allowed, rate_reason = check_rate_limit(addr[0])
            if not rate_allowed:
                record_security_event("rate_limit", addr[0], {"reason": rate_reason}, "high", True)
                reject(429, rate_reason, method, path)
                break

            # 2. Request framing and size validation
            try:
                content_length = parse_content_length(headers)
            except BadRequestError as e:
                reject(400, str(e), method, path)
                break

            if content_length > config.max_body_size:
                detail = f"Body too large: {content_length} > {config.max_body_size} bytes"
                record_security_event("request_too_large", addr[0], {"reason": detail}, "medium", True)
                reject(413, detail, method, path)
                break

            size_valid, size_reason = validate_request_size(raw, leftover, path)
            if not size_valid:
                record_security_event("request_too_large", addr[0], {"reason": size_reason}, "medium", True)
                reject(413, size_reason, method, path)
                break

            # 3. Validate Host header
            try:
                validate_host_header(headers, config.host, config.port, client_addr)
            except HostMissingError:
                record_security_event("missing_host", addr[0], {"path": path}, "medium", True)
                reject(400, "Missing Host header", method, path)
                break
            except HostMismatchError:
                record_security_event("host_mismatch", addr[0],
                                      {"path": path, "host": headers.get("host", "none")}, "high", True)
                reject(403, "Host mismatch", method, path)
                break

            logger.info("%s %s %s from %s:%d (req #%d)",
                        method, path, version, addr[0], addr[1], requests_handled + 1)

            # Determine keep-alive behavior
            connection_header = headers.get("connection", "").lower()
            if version == "HTTP/1.0":
                keep_alive = connection_header == "keep-alive"
            else:
                keep_alive = connection_header != "close"

            # Read the body for methods that carry one (POST), discard it for the rest.
            body = b""
            if content_length or leftover:
                if method == "POST":
                    body, problem = _read_exact_body(sock, leftover, content_length, config.max_body_size)
                    if body is None:
                        if problem == "too_large":
                            detail = f"Body too large: {content_length} > {config.max_body_size} bytes"
                            reject(413, detail, method, path)
                        else:
                            reject(400, "Incomplete request body", method, path)
                        break
                elif content_length:
                    body, problem = _read_exact_body(sock, leftover, content_length, config.max_body_size)
                    if body is None:
                        reject(400, "Incomplete request body", method, path)
                        break

                # A pipelined request follows this body: we cannot push the extra
                # bytes back onto the socket, so finish the exchange and close.
                if len(leftover) > content_length:
                    keep_alive = False

            status_code, resp = _dispatch(
                method, path, headers, body, config, keep_alive, client_addr
            )
            if not _safe_send(sock, resp):
                break

            requests_handled += 1
            response_time_ms = (time.time() - request_started) * 1000
            record_request_metrics(method, path, status_code, response_time_ms, client_addr, len(resp))

            if not keep_alive:
                break

        logger.debug("Client %s connection closed after %d requests", client_addr, requests_handled)

    except Exception as e:
        logger.error("Error handling client %s: %s", client_addr, e)
    finally:
        # Always close socket
        try:
            sock.close()
        except Exception:
            pass


def main(argv: list[str] | None = None) -> int:
    """
    Main entry point for the HTTP server.

    This function:
    1. Parses command line arguments
    2. Sets up logging and signal handlers
    3. Creates necessary directories
    4. Starts the server with a thread pool
    5. Handles graceful shutdown

    Args:
        argv: Command line arguments (for testing)

    Returns:
        Exit code (0 for success, 1 for error)
    """
    # Parse command line arguments
    args = parse_args(argv)

    # Setup logging - we want INFO level by default
    logger = setup_logging(level=logging.INFO)

    # Register signal handler for graceful shutdown
    try:
        signal.signal(signal.SIGINT, _handle_sigint)
    except Exception:
        # Some environments (like some IDEs) may not allow setting signal handlers
        pass

    # Make sure we have the directories we need
    try:
        resources_dir = resolve_resources_dir(args.resources)
    except OSError as e:
        logger.error("Cannot use resources directory %s: %s", args.resources, e)
        return 1

    config = ServerConfig(
        host=args.host,
        port=args.port,
        thread_pool_size=args.thread_pool_size,
        resources_dir=resources_dir,
        max_body_size=args.max_body_size,
    )

    configure_rate_limiter(
        enabled=not args.disable_rate_limit,
        requests_per_minute=args.rate_limit_per_minute,
        burst_limit=args.rate_limit_burst,
    )

    # Print startup information
    print(f"Starting HTTP Server on {config.host}:{config.port}")
    print(f"Resources directory: {resources_dir}")
    print(f"Thread pool size: {config.thread_pool_size}")

    # Register main thread
    logger.register_thread("MainThread", "main", {"port": config.port, "host": config.host})

    pool = ThreadPool(num_workers=config.thread_pool_size, queue_max=config.queue_max)

    server_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        server_sock.bind((config.host, config.port))
    except OSError as e:
        logger.error("Cannot bind %s:%d: %s", config.host, config.port, e)
        pool.shutdown(wait=False)
        return 1
    server_sock.listen(50)
    server_sock.settimeout(1.0)  # short timeout to allow shutdown polling

    bound_host, bound_port = server_sock.getsockname()[:2]
    # The Host header is validated against the port we actually bound, which
    # differs from the requested one when 0 (ephemeral) was used.
    config = replace(config, port=bound_port)
    # A caller (or a test harness) can read this line to learn the real port
    # when 0 was requested.
    print(f"Server listening on {bound_host}:{bound_port}", flush=True)
    logger.info("HTTP Server started on http://%s:%d", bound_host, bound_port)
    logger.info("Thread pool size: %d", config.thread_pool_size)

    # Periodic thread status logging and rate-limiter housekeeping
    last_status_log = time.time()
    last_cleanup = time.time()
    STATUS_LOG_INTERVAL = 30.0

    try:
        while not _shutdown_event.is_set():
            try:
                conn, addr = server_sock.accept()
            except socket.timeout:
                current_time = time.time()
                if current_time - last_status_log >= STATUS_LOG_INTERVAL:
                    log_thread_status()
                    last_status_log = current_time
                if current_time - last_cleanup >= RATE_LIMIT_CLEANUP_INTERVAL:
                    removed = get_rate_limiter().cleanup_old_data()
                    if removed:
                        logger.debug("Pruned rate-limit state for %d idle IPs", removed)
                    last_cleanup = current_time
                continue
            except OSError:
                # Socket likely closed during shutdown
                break
            if not pool.try_submit(handle_client, conn, addr, config, timeout=0.1):
                logger.warning("Thread pool queue full; rejecting connection from %s:%d", addr[0], addr[1])
                send_503(conn, addr)
    except KeyboardInterrupt:
        logger.info("KeyboardInterrupt; initiating shutdown")
        _shutdown_event.set()
    finally:
        try:
            server_sock.close()
        except Exception:
            pass
        pool.shutdown(wait=True)
        logger.info("Shutdown complete")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
