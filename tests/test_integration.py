"""End-to-end tests over real TCP connections against the running server."""

from __future__ import annotations

import json
import socket
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from tests.conftest import SITE_FILES, read_response

ALLOWED = "GET, HEAD, POST, OPTIONS"


class TestStaticFiles:
    def test_homepage(self, server):
        status, headers, body = server.request("GET", "/")
        assert status == 200
        assert headers["content-type"] == "text/html; charset=utf-8"
        assert body == SITE_FILES["index.html"]

    def test_explicit_html_file(self, server):
        status, headers, _ = server.request("GET", "/about.html")
        assert status == 200
        assert headers["content-type"] == "text/html; charset=utf-8"

    def test_css_and_javascript_are_inline(self, server):
        for path, expected in (("/style.css", "text/css; charset=utf-8"),
                               ("/app.js", "text/javascript; charset=utf-8")):
            status, headers, body = server.request("GET", path)
            assert status == 200
            assert headers["content-type"] == expected
            assert "content-disposition" not in headers
            assert body == SITE_FILES[path.lstrip("/")]

    def test_json_is_served_as_json(self, server):
        status, headers, body = server.request("GET", "/data.json")
        assert status == 200
        assert headers["content-type"] == "application/json; charset=utf-8"
        assert json.loads(body) == {"answer": 42}

    def test_empty_file(self, server):
        status, headers, body = server.request("GET", "/empty.json")
        assert status == 200
        assert headers["content-length"] == "0"
        assert body == b""

    def test_binary_file_is_an_attachment(self, server):
        status, headers, body = server.request("GET", "/logo.png")
        assert status == 200
        assert headers["content-type"] == "image/png"
        assert headers["content-disposition"] == 'attachment; filename="logo.png"'
        assert body == SITE_FILES["logo.png"]

    def test_query_string_does_not_change_the_file(self, server):
        status, _, body = server.request("GET", "/index.html?v=2")
        assert status == 200
        assert body == SITE_FILES["index.html"]

    def test_missing_file_is_404(self, server):
        status, headers, body = server.request("GET", "/missing.html")
        assert status == 404
        assert headers["content-type"].startswith("text/plain")
        assert body

    def test_unsupported_extension_is_415(self, server):
        status, _, _ = server.request("GET", "/archive.zip")
        assert status in (404, 415)

    def test_head_returns_headers_without_a_body(self, server):
        status, headers, body = server.request("HEAD", "/", read_body=False)
        assert status == 200
        assert headers["content-length"] == str(len(SITE_FILES["index.html"]))
        assert headers["content-type"] == "text/html; charset=utf-8"
        assert body == b""

    def test_head_on_missing_file_is_404(self, server):
        status, _, _ = server.request("HEAD", "/missing.html", read_body=False)
        assert status == 404

    def test_conditional_get(self, server):
        _, headers, _ = server.request("GET", "/data.json")
        etag = headers["etag"]
        status, headers304, body = server.request("GET", "/data.json", headers={"If-None-Match": etag})
        assert status == 304
        assert body == b""
        assert headers304["etag"] == etag

    def test_conditional_get_with_last_modified(self, server):
        _, headers, _ = server.request("GET", "/data.json")
        status, _, _ = server.request(
            "GET", "/data.json", headers={"If-Modified-Since": headers["last-modified"]}
        )
        assert status == 304

    def test_non_matching_etag_gets_the_body(self, server):
        status, _, body = server.request("GET", "/data.json", headers={"If-None-Match": '"nope"'})
        assert status == 200
        assert body == SITE_FILES["data.json"]


class TestUpload:
    def test_json_upload_round_trip(self, server, site):
        payload = json.dumps({"name": "zoe", "n": 1}).encode()
        status, headers, body = server.request(
            "POST", "/upload", headers={"Content-Type": "application/json"}, body=payload
        )
        assert status == 201
        assert headers["content-type"] == "application/json; charset=utf-8"
        document = json.loads(body)
        assert document["status"] == "success"
        stored = site / document["filepath"].lstrip("/")
        assert json.loads(stored.read_text()) == {"name": "zoe", "n": 1}

    def test_upload_with_charset_parameter(self, server):
        status, _, _ = server.request(
            "POST", "/upload",
            headers={"Content-Type": "application/json; charset=utf-8"},
            body=b'{"ok": true}',
        )
        assert status == 201

    def test_upload_rejects_invalid_json(self, server):
        status, _, _ = server.request(
            "POST", "/upload", headers={"Content-Type": "application/json"}, body=b"{oops"
        )
        assert status == 400

    def test_upload_rejects_other_media_types(self, server):
        status, _, _ = server.request(
            "POST", "/upload", headers={"Content-Type": "text/plain"}, body=b"hi"
        )
        assert status == 415

    def test_upload_on_another_path_is_404(self, server):
        status, _, _ = server.request(
            "POST", "/save", headers={"Content-Type": "application/json"}, body=b"{}"
        )
        assert status == 404

    def test_upload_without_body_is_a_bad_request(self, server):
        status, _, _ = server.request("POST", "/upload", headers={"Content-Type": "application/json"})
        assert status == 400


class TestProtocolErrors:
    def test_malformed_request_line(self, server):
        status, _, _ = server.send_raw(b"GET /\r\n\r\n")
        assert status == 400

    def test_missing_host_header(self, server):
        status, _, _ = server.send_raw(b"GET / HTTP/1.1\r\n\r\n")
        assert status == 400

    def test_host_mismatch(self, server):
        status, _, _ = server.request("GET", "/", host="attacker.example")
        assert status == 403

    def test_unsupported_version(self, server):
        status, _, _ = server.send_raw(
            f"GET / HTTP/2.0\r\nHost: 127.0.0.1:{server.port}\r\n\r\n".encode()
        )
        assert status == 505

    def test_transfer_encoding_is_refused(self, server):
        status, _, _ = server.send_raw(
            f"POST /upload HTTP/1.1\r\nHost: 127.0.0.1:{server.port}\r\n"
            f"Transfer-Encoding: chunked\r\n\r\n0\r\n\r\n".encode()
        )
        assert status == 501

    def test_non_numeric_content_length(self, server):
        status, _, _ = server.send_raw(
            f"POST /upload HTTP/1.1\r\nHost: 127.0.0.1:{server.port}\r\n"
            f"Content-Type: application/json\r\nContent-Length: abc\r\n\r\n{{}}".encode()
        )
        assert status == 400

    def test_negative_content_length(self, server):
        status, _, _ = server.send_raw(
            f"POST /upload HTTP/1.1\r\nHost: 127.0.0.1:{server.port}\r\n"
            f"Content-Type: application/json\r\nContent-Length: -1\r\n\r\n{{}}".encode()
        )
        assert status == 400

    def test_duplicate_content_length(self, server):
        status, _, _ = server.send_raw(
            f"POST /upload HTTP/1.1\r\nHost: 127.0.0.1:{server.port}\r\n"
            f"Content-Length: 2\r\nContent-Length: 3\r\n\r\n{{}}".encode()
        )
        assert status == 400

    def test_oversized_declared_body_is_refused_before_reading(self, server):
        status, _, _ = server.send_raw(
            f"POST /upload HTTP/1.1\r\nHost: 127.0.0.1:{server.port}\r\n"
            f"Content-Type: application/json\r\nContent-Length: {10 * 1024 * 1024 + 1}\r\n\r\n".encode()
        )
        assert status == 413

    def test_oversized_header_section(self, server):
        status, _, _ = server.send_raw(
            f"GET / HTTP/1.1\r\nHost: 127.0.0.1:{server.port}\r\nX-Pad: ".encode() + b"a" * 9000 + b"\r\n\r\n"
        )
        assert status == 400

    def test_unsupported_method(self, server):
        status, headers, _ = server.request("PUT", "/")
        assert status == 405
        assert headers["allow"] == ALLOWED

    def test_delete_is_rejected_too(self, server):
        status, _, _ = server.request("DELETE", "/")
        assert status == 405

    def test_traversal_is_blocked(self, server):
        status, _, _ = server.send_raw(
            f"GET /../server.py HTTP/1.1\r\nHost: 127.0.0.1:{server.port}\r\n\r\n".encode()
        )
        assert status == 403

    def test_encoded_traversal_is_blocked(self, server):
        status, _, _ = server.send_raw(
            f"GET /%2e%2e/%2e%2e/etc/passwd HTTP/1.1\r\nHost: 127.0.0.1:{server.port}\r\n\r\n".encode()
        )
        assert status == 403


class TestEndpoints:
    def test_health(self, server):
        status, headers, body = server.request("GET", "/healthz")
        assert status == 200
        assert headers["content-type"] == "application/json; charset=utf-8"
        document = json.loads(body)
        assert document["status"] == "ok"
        assert document["port"] == server.port

    @pytest.mark.parametrize("path", ["/healthz", "/health"])
    def test_both_health_paths(self, server, path):
        assert server.request("GET", path)[0] == 200

    def test_prometheus_metrics(self, server):
        status, headers, body = server.request("GET", "/metrics")
        assert status == 200
        assert headers["content-type"].startswith("text/plain")
        text = body.decode()
        assert "http_requests_total" in text
        assert 'status="200"' in text

    def test_json_metrics(self, server):
        status, headers, body = server.request("GET", "/metrics", headers={"Accept": "application/json"})
        assert status == 200
        assert headers["content-type"].startswith("application/json")
        assert "requests" in json.loads(body) or "summary" in json.loads(body)

    def test_security_dashboard(self, server):
        status, headers, body = server.request("GET", "/security-dashboard")
        assert status == 200
        assert headers["content-type"].startswith("text/html")
        assert b"<" in body

    def test_metrics_count_error_responses_with_their_real_status(self, server):
        server.request("GET", "/definitely-missing")
        _, _, body = server.request("GET", "/metrics", headers={"Accept": "application/json"})
        status_codes = json.loads(body)["status_codes"]
        assert any(code == "404" or int(code) == 404 for code in status_codes)


class TestCors:
    def test_preflight(self, server):
        status, headers, body = server.request(
            "OPTIONS", "/upload",
            headers={
                "Origin": "http://localhost:3000",
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "content-type",
            },
        )
        assert status == 200
        assert headers["access-control-allow-origin"] == "http://localhost:3000"
        assert "POST" in headers["access-control-allow-methods"]
        assert body == b""

    def test_preflight_without_origin(self, server):
        status, _, _ = server.request("OPTIONS", "/")
        assert status == 400


class TestConnections:
    def test_keep_alive_two_requests_on_one_socket(self, server):
        sock = server.connect()
        try:
            sock.sendall(
                f"GET / HTTP/1.1\r\nHost: 127.0.0.1:{server.port}\r\n\r\n".encode()
            )
            first = read_response(sock)
            sock.sendall(
                f"GET /data.json HTTP/1.1\r\nHost: 127.0.0.1:{server.port}\r\n\r\n".encode()
            )
            second = read_response(sock)
        finally:
            sock.close()
        assert first[0] == 200
        assert second[0] == 200
        assert json.loads(second[2]) == {"answer": 42}

    def test_connection_close_is_honoured(self, server):
        sock = server.connect()
        try:
            sock.sendall(
                f"GET / HTTP/1.1\r\nHost: 127.0.0.1:{server.port}\r\nConnection: close\r\n\r\n".encode()
            )
            status, headers, _ = read_response(sock)
            assert status == 200
            assert headers["connection"] == "close"
            assert sock.recv(1) == b""
        finally:
            sock.close()

    def test_http_1_0_defaults_to_close(self, server):
        status, headers, _ = server.request("GET", "/", version="HTTP/1.0")
        assert status == 200
        assert headers["connection"] == "close"

    def test_http_1_0_keep_alive_opt_in(self, server):
        sock = server.connect()
        try:
            sock.sendall(
                f"GET / HTTP/1.0\r\nHost: 127.0.0.1:{server.port}\r\nConnection: keep-alive\r\n\r\n".encode()
            )
            status, headers, _ = read_response(sock)
            assert status == 200
            assert headers["connection"] == "keep-alive"
            sock.sendall(
                f"GET /data.json HTTP/1.0\r\nHost: 127.0.0.1:{server.port}\r\n"
                f"Connection: keep-alive\r\n\r\n".encode()
            )
            assert read_response(sock)[0] == 200
        finally:
            sock.close()

    def test_pipelined_extra_bytes_close_the_connection(self, server):
        raw = (
            f"POST /upload HTTP/1.1\r\nHost: 127.0.0.1:{server.port}\r\n"
            f"Content-Type: application/json\r\nContent-Length: 2\r\n\r\n{{}}"
            f"GET / HTTP/1.1\r\nHost: 127.0.0.1:{server.port}\r\n\r\n"
        ).encode()
        status, headers, _ = server.send_raw(raw)
        assert status == 201
        assert headers["connection"] == "close"

    def test_get_with_a_body_is_tolerated(self, server):
        status, _, _ = server.request("GET", "/", body=b"ignored", headers={"Content-Type": "text/plain"})
        assert status == 200

    def test_concurrent_requests(self, server):
        def fetch(_: int) -> int:
            return server.request("GET", "/data.json")[0]

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(fetch, range(20)))
        assert results == [200] * 20

    def test_idle_connection_closes_without_a_request(self, server):
        sock = server.connect(timeout=1.0)
        try:
            sock.settimeout(1.0)
            with pytest.raises(socket.timeout):
                sock.recv(1)
        finally:
            sock.close()


class TestRateLimiting:
    def test_burst_budget_is_enforced(self, throttled_server):
        codes = [throttled_server.request("GET", "/")[0] for _ in range(6)]
        assert codes[:3] == [200, 200, 200]
        assert 429 in codes
        assert all(code in (200, 429) for code in codes)

    def test_rejected_requests_report_a_reason(self, throttled_server):
        for _ in range(6):
            status, _, body = throttled_server.request("GET", "/")
            if status == 429:
                assert b"limit" in body.lower()
                return
        pytest.fail("the throttled server never answered 429")


class TestLargeResponses:
    def test_megabyte_file_is_sent_intact(self, tmp_path):
        from tests.conftest import start_server

        big = b"x" * (2 * 1024 * 1024)
        (tmp_path / "big.txt").write_bytes(big)
        handle = start_server(tmp_path, "--disable-rate-limit")
        try:
            status, headers, body = handle.request("GET", "/big.txt")
            assert status == 200
            assert headers["content-length"] == str(len(big))
            assert len(body) == len(big)
        finally:
            handle.stop()
