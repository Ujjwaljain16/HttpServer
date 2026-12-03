"""Unit tests for response construction and content-type selection."""

from __future__ import annotations

import pytest

from server_lib.response import (
    ATTACHMENT_EXTENSIONS,
    REASON_PHRASES,
    build_response,
    content_type_for,
    make_error_response,
    make_method_not_allowed_response,
    make_service_unavailable_response,
)


def split_response(payload: bytes) -> tuple[list[str], dict[str, str], bytes]:
    head, _, body = payload.partition(b"\r\n\r\n")
    lines = head.decode("latin-1").split("\r\n")
    headers: dict[str, str] = {}
    for line in lines[1:]:
        name, _, value = line.partition(":")
        headers[name.strip().lower()] = value.strip()
    return lines, headers, body


class TestBuildResponse:
    def test_status_line_and_core_headers(self):
        lines, headers, body = split_response(build_response(200, None, {"Content-Type": "text/plain"}, b"hi"))
        assert lines[0] == "HTTP/1.1 200 OK"
        assert headers["server"] == "Multi-threaded HTTP Server"
        assert headers["content-length"] == "2"
        assert "date" in headers
        assert body == b"hi"

    def test_reason_defaults_from_status_code(self):
        lines, _, _ = split_response(build_response(404, None, {}, b""))
        assert lines[0] == "HTTP/1.1 404 Not Found"

    def test_explicit_reason_wins(self):
        lines, _, _ = split_response(build_response(418, "Short and stout", {}, b""))
        assert lines[0] == "HTTP/1.1 418 Short and stout"

    def test_unknown_status_code_gets_a_reason(self):
        lines, _, _ = split_response(build_response(599, None, {}, b""))
        assert lines[0] == "HTTP/1.1 599 Unknown"

    def test_caller_can_override_content_length_for_head(self):
        _, headers, body = split_response(
            build_response(200, None, {"Content-Length": "1024"}, b"")
        )
        assert headers["content-length"] == "1024"
        assert body == b""

    def test_cors_headers_are_merged_last(self):
        _, headers, _ = split_response(
            build_response(200, None, {"Access-Control-Allow-Origin": "a"}, b"", {"Access-Control-Allow-Origin": "*"})
        )
        assert headers["access-control-allow-origin"] == "*"

    def test_crlf_in_header_values_cannot_inject_headers(self):
        payload = build_response(200, None, {"X-Test": "value\r\nX-Injected: yes"}, b"")
        head = payload.split(b"\r\n\r\n", 1)[0].decode("latin-1")
        lines = head.split("\r\n")
        assert not any(line.lower().startswith("x-injected") for line in lines)
        # status line + Date + Server + Content-Length + X-Test
        assert len(lines) == 5
        assert lines[-1] == "X-Test: value  X-Injected: yes"

    def test_non_latin1_header_value_is_replaced_not_fatal(self):
        payload = build_response(200, None, {"X-Name": "naïve ☃"}, b"")
        assert b"HTTP/1.1 200 OK" in payload
        assert "?" in payload.decode("latin-1")

    def test_empty_body_has_zero_content_length(self):
        _, headers, body = split_response(build_response(204, None, {}, b""))
        assert headers["content-length"] == "0"
        assert body == b""


class TestErrorResponses:
    def test_error_response_defaults_to_keep_alive(self):
        _, headers, body = split_response(make_error_response(400, None, "bad"))
        assert headers["connection"] == "keep-alive"
        assert headers["keep-alive"] == "timeout=30, max=100"
        assert body == b"bad"

    def test_error_response_can_close_the_connection(self):
        _, headers, _ = split_response(make_error_response(400, None, "bad", close_connection=True))
        assert headers["connection"] == "close"
        assert "keep-alive" not in headers

    def test_method_not_allowed_lists_methods(self):
        payload = make_method_not_allowed_response(["GET", "HEAD", "POST", "OPTIONS"])
        lines, headers, body = split_response(payload)
        assert lines[0] == "HTTP/1.1 405 Method Not Allowed"
        assert headers["allow"] == "GET, HEAD, POST, OPTIONS"
        assert b"GET, HEAD, POST, OPTIONS" in body

    def test_service_unavailable_has_retry_after(self):
        lines, headers, _ = split_response(make_service_unavailable_response(retry_after=7))
        assert lines[0] == "HTTP/1.1 503 Service Unavailable"
        assert headers["retry-after"] == "7"


class TestContentTypes:
    @pytest.mark.parametrize(
        "name,expected",
        [
            ("index.html", "text/html; charset=utf-8"),
            ("style.css", "text/css; charset=utf-8"),
            ("app.js", "text/javascript; charset=utf-8"),
            ("data.json", "application/json; charset=utf-8"),
            ("notes.txt", "text/plain; charset=utf-8"),
            ("logo.png", "image/png"),
            ("photo.JPG", "image/jpeg"),
            ("icon.svg", "image/svg+xml"),
        ],
    )
    def test_known_extensions(self, name, expected):
        assert content_type_for(name) == expected

    def test_extension_is_case_insensitive(self):
        assert content_type_for("DATA.JSON") == "application/json; charset=utf-8"

    @pytest.mark.parametrize("name", ["archive.zip", "binary.exe", "noextension", "script.py"])
    def test_unknown_extensions_are_not_served(self, name):
        assert content_type_for(name) is None

    def test_binary_formats_are_attachments(self):
        assert ".png" in ATTACHMENT_EXTENSIONS
        assert ".txt" in ATTACHMENT_EXTENSIONS
        assert ".html" not in ATTACHMENT_EXTENSIONS
        assert ".json" not in ATTACHMENT_EXTENSIONS


def test_reason_phrases_cover_every_status_the_server_emits():
    for status in (200, 201, 304, 400, 403, 404, 405, 413, 415, 429, 500, 501, 503, 505):
        assert status in REASON_PHRASES
