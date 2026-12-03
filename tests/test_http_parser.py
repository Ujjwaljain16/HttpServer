"""Unit tests for the request parser and framing helpers."""

from __future__ import annotations

import socket

import pytest

from server_lib.http_parser import (
    BadRequestError,
    HeaderTooLargeError,
    TransferEncodingNotSupported,
    UnsupportedVersionError,
    parse_content_length,
    parse_http_request,
    receive_http_request,
)


def raw(text: str) -> bytes:
    """Turn a readable request block into CRLF-delimited bytes with a terminator."""
    return text.encode("latin-1")


class TestParseRequestLine:
    def test_basic_request(self):
        method, path, version, headers = parse_http_request(
            raw("GET /index.html HTTP/1.1\r\nHost: example\r\n\r\n")
        )
        assert (method, path, version) == ("GET", "/index.html", "HTTP/1.1")
        assert headers == {"host": "example"}

    def test_query_string_is_kept_in_the_target(self):
        _, path, _, _ = parse_http_request(raw("GET /search?q=a%20b HTTP/1.1\r\nHost: x\r\n\r\n"))
        assert path == "/search?q=a%20b"

    def test_asterisk_form_target(self):
        method, path, _, _ = parse_http_request(raw("OPTIONS * HTTP/1.1\r\nHost: x\r\n\r\n"))
        assert (method, path) == ("OPTIONS", "*")

    @pytest.mark.parametrize(
        "request_line",
        [
            "GET /\r\n",
            "GET  / HTTP/1.1\r\n",
            "GET / HTTP/1.1 extra\r\n",
            " GET / HTTP/1.1\r\n",
        ],
    )
    def test_malformed_request_lines(self, request_line):
        with pytest.raises(BadRequestError, match="request line"):
            parse_http_request(raw(request_line + "Host: x\r\n\r\n"))

    def test_method_must_be_a_token(self):
        with pytest.raises(BadRequestError, match="method"):
            parse_http_request(raw("GE/T / HTTP/1.1\r\nHost: x\r\n\r\n"))

    def test_target_must_start_with_slash(self):
        with pytest.raises(BadRequestError, match="target"):
            parse_http_request(raw("GET index.html HTTP/1.1\r\nHost: x\r\n\r\n"))

    def test_control_character_in_target_is_rejected(self):
        with pytest.raises(BadRequestError, match="Control character"):
            parse_http_request(raw("GET /a\x01b HTTP/1.1\r\nHost: x\r\n\r\n"))

    @pytest.mark.parametrize("version", ["HTTP/2.0", "HTTP/0.9", "HTTP/1.2", "http/1.1"])
    def test_unsupported_versions(self, version):
        with pytest.raises(UnsupportedVersionError):
            parse_http_request(raw(f"GET / {version}\r\nHost: x\r\n\r\n"))

    def test_http_1_0_is_accepted(self):
        method, _, version, _ = parse_http_request(raw("GET / HTTP/1.0\r\n\r\n"))
        assert (method, version) == ("GET", "HTTP/1.0")


class TestHeaderParsing:
    def test_header_names_are_lowercased_and_trimmed(self):
        _, _, _, headers = parse_http_request(
            raw("GET / HTTP/1.1\r\nX-Custom-Header:   value  \r\nHost: x\r\n\r\n")
        )
        assert headers["x-custom-header"] == "value"
        assert headers["host"] == "x"

    def test_duplicate_header_values_keep_last(self):
        _, _, _, headers = parse_http_request(
            raw("GET / HTTP/1.1\r\nAccept: a\r\nAccept: b\r\nHost: x\r\n\r\n")
        )
        assert headers["accept"] == "b"

    def test_obsolete_line_folding_is_unfolded(self):
        _, _, _, headers = parse_http_request(
            raw("GET / HTTP/1.1\r\nX-Long: part one\r\n\tpart two\r\nHost: x\r\n\r\n")
        )
        assert headers["x-long"] == "part one part two"

    def test_header_without_colon_is_rejected(self):
        with pytest.raises(BadRequestError, match="Malformed header"):
            parse_http_request(raw("GET / HTTP/1.1\r\nBrokenHeader\r\n\r\n"))

    def test_header_name_with_space_is_rejected(self):
        with pytest.raises(BadRequestError, match="header name"):
            parse_http_request(raw("GET / HTTP/1.1\r\nBad Name: v\r\n\r\n"))

    def test_missing_terminator_is_rejected(self):
        with pytest.raises(BadRequestError, match="terminated"):
            parse_http_request(b"GET / HTTP/1.1\r\nHost: x\r\n")

    def test_empty_input_is_rejected(self):
        with pytest.raises(BadRequestError):
            parse_http_request(b"\r\n\r\n")

    def test_value_containing_colon_is_kept_whole(self):
        _, _, _, headers = parse_http_request(
            raw("GET / HTTP/1.1\r\nX-Url: http://example.com:8080/a\r\nHost: x\r\n\r\n")
        )
        assert headers["x-url"] == "http://example.com:8080/a"


class TestRequestFraming:
    def test_duplicate_content_length_is_rejected(self):
        with pytest.raises(BadRequestError, match="Duplicate Content-Length"):
            parse_http_request(
                raw("POST / HTTP/1.1\r\nContent-Length: 2\r\nContent-Length: 2\r\nHost: x\r\n\r\n")
            )

    def test_conflicting_content_length_is_rejected(self):
        with pytest.raises(BadRequestError, match="Conflicting Content-Length"):
            parse_http_request(
                raw("POST / HTTP/1.1\r\nContent-Length: 2\r\nContent-Length: 3\r\nHost: x\r\n\r\n")
            )

    def test_transfer_encoding_is_refused(self):
        with pytest.raises(TransferEncodingNotSupported):
            parse_http_request(
                raw("POST / HTTP/1.1\r\nTransfer-Encoding: chunked\r\nHost: x\r\n\r\n")
            )


class TestParseContentLength:
    def test_default_when_absent(self):
        assert parse_content_length({}) == 0
        assert parse_content_length({}, default=7) == 7

    def test_valid_value(self):
        assert parse_content_length({"content-length": "42"}) == 42

    def test_zero_is_valid(self):
        assert parse_content_length({"content-length": "0"}) == 0

    @pytest.mark.parametrize("value", ["abc", "-5", "+5", "1.5", "1e3", " 5", "0x10"])
    def test_invalid_values_are_rejected(self, value):
        with pytest.raises(BadRequestError, match="Invalid Content-Length"):
            parse_content_length({"content-length": value})

    def test_maximum_is_enforced(self):
        with pytest.raises(BadRequestError, match="exceeds limit"):
            parse_content_length({"content-length": "11"}, maximum=10)


class TestReceiveRequest:
    def test_splits_headers_and_body(self):
        left, right = socket.socketpair()
        try:
            right.sendall(b"POST / HTTP/1.1\r\nHost: x\r\nContent-Length: 5\r\n\r\nhello")
            headers, body = receive_http_request(left)
            assert headers.endswith(b"\r\n\r\n")
            assert body == b"hello"
        finally:
            left.close()
            right.close()

    def test_body_arriving_with_headers_may_be_partial(self):
        left, right = socket.socketpair()
        try:
            right.sendall(b"POST / HTTP/1.1\r\nHost: x\r\nContent-Length: 10\r\n\r\nabc")
            headers, body = receive_http_request(left)
            assert body == b"abc"
        finally:
            left.close()
            right.close()

    def test_header_limit_is_enforced(self):
        left, right = socket.socketpair()
        try:
            right.sendall(b"GET / HTTP/1.1\r\nX-Pad: " + b"a" * 200 + b"\r\n\r\n")
            with pytest.raises(HeaderTooLargeError):
                receive_http_request(left, max_header_size=64)
        finally:
            left.close()
            right.close()

    def test_closed_connection_is_a_bad_request(self):
        left, right = socket.socketpair()
        try:
            right.close()
            with pytest.raises(BadRequestError, match="closed"):
                receive_http_request(left)
        finally:
            left.close()

    def test_timeout_is_a_bad_request(self):
        left, right = socket.socketpair()
        try:
            with pytest.raises(BadRequestError, match="Timed out"):
                receive_http_request(left, timeout=0.05)
        finally:
            left.close()
            right.close()

    def test_socket_timeout_is_restored(self):
        left, right = socket.socketpair()
        try:
            right.sendall(b"GET / HTTP/1.1\r\n\r\n")
            receive_http_request(left, timeout=5.0)
            # gettimeout() returns the previous value (None by default)
            assert left.gettimeout() is None
        finally:
            left.close()
            right.close()
