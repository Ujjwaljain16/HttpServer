"""Unit tests for the request-size limiter and CORS handling."""

from __future__ import annotations

import pytest

from server_lib.cors import CORSConfig, CORSHandler, add_cors_headers, handle_cors_preflight
from server_lib.request_limiter import RequestLimitConfig, RequestLimiter


def limiter(**overrides) -> RequestLimiter:
    defaults = dict(
        max_header_size=200,
        max_body_size=50,
        max_url_length=30,
        max_headers_count=4,
        max_header_name_length=30,
        max_header_value_length=40,
    )
    defaults.update(overrides)
    return RequestLimiter(RequestLimitConfig(**defaults))


def request(headers: list[str]) -> bytes:
    return ("GET / HTTP/1.1\r\n" + "".join(h + "\r\n" for h in headers) + "\r\n").encode("latin-1")


class TestRequestLimiter:
    def test_valid_request_passes(self):
        assert limiter().validate_request_size(request(["Host: x"]), b"", "/") == (True, "OK")

    def test_oversized_headers(self):
        ok, reason = limiter(max_header_size=20).validate_request_size(request(["Host: x"]), b"", "/")
        assert ok is False
        assert "Header too large" in reason

    def test_oversized_body(self):
        ok, reason = limiter().validate_request_size(request(["Host: x"]), b"a" * 60, "/")
        assert ok is False
        assert "Body too large" in reason

    def test_long_url(self):
        ok, reason = limiter().validate_request_size(request(["Host: x"]), b"", "/" + "a" * 40)
        assert ok is False
        assert "URL too long" in reason

    def test_too_many_headers(self):
        headers = [f"X-{i}: v" for i in range(6)]
        ok, reason = limiter().validate_request_size(request(headers), b"", "/")
        assert ok is False
        assert "Too many headers" in reason

    def test_header_name_too_long(self):
        ok, reason = limiter(max_header_name_length=5).validate_request_size(
            request(["X-Very-Long-Name: v"]), b"", "/"
        )
        assert ok is False
        assert "Header name too long" in reason

    def test_header_value_too_long(self):
        ok, reason = limiter(max_header_value_length=5).validate_request_size(
            request(["X: " + "v" * 20]), b"", "/"
        )
        assert ok is False
        assert "Header value too long" in reason

    def test_stats_track_rejections(self):
        instance = limiter()
        instance.validate_request_size(request(["Host: x"]), b"", "/")
        instance.validate_request_size(request(["Host: x"]), b"a" * 60, "/")
        stats = instance.get_stats()
        assert stats["total_requests"] == 2
        assert stats["rejected_requests"] == 1
        assert stats["rejection_reasons"] == {"body_too_large": 1}
        assert stats["config"]["max_body_size"] == 50

    def test_non_ascii_headers_are_measured_as_bytes(self):
        ok, _ = limiter(max_header_size=30).validate_request_size(
            request(["X: éééééééééééééééé"]), b"", "/"
        )
        assert ok is False


class TestCORS:
    def test_default_config_reflects_any_origin(self):
        handler = CORSHandler()
        headers = handler.get_cors_headers("http://example.com", "GET", [])
        assert headers["Access-Control-Allow-Origin"] == "http://example.com"
        assert "GET" in headers["Access-Control-Allow-Methods"]
        assert headers["Access-Control-Max-Age"] == "86400"

    def test_restricted_origin_allows_only_listed(self):
        handler = CORSHandler(CORSConfig(allowed_origins={"http://ok.test"}))
        assert handler.get_cors_headers("http://ok.test", "GET", [])["Access-Control-Allow-Origin"] == "http://ok.test"
        assert handler.get_cors_headers("http://bad.test", "GET", []) == {}

    def test_credentials_are_not_combined_with_unknown_origin(self):
        handler = CORSHandler(CORSConfig(allow_credentials=True))
        headers = handler.get_cors_headers("http://example.com", "GET", [])
        assert headers["Access-Control-Allow-Credentials"] == "true"

    def test_requested_headers_are_reflected_or_wildcarded(self):
        headers = CORSHandler().get_cors_headers("http://x.test", "POST", ["X-Custom"])
        assert headers["Access-Control-Allow-Headers"] == "*"

    def test_disallowed_request_headers_are_omitted(self):
        handler = CORSHandler(CORSConfig(allowed_headers={"content-type"}))
        headers = handler.get_cors_headers("http://x.test", "POST", ["x-secret"])
        assert "Access-Control-Allow-Headers" not in headers

    def test_preflight_ok(self):
        status, headers = handle_cors_preflight("http://example.com", "POST", [])
        assert status == 200
        assert headers["Access-Control-Allow-Origin"] == "http://example.com"

    def test_preflight_without_origin_is_a_client_error(self):
        status, _ = handle_cors_preflight("", "POST", [])
        assert status == 400

    def test_preflight_for_disallowed_origin(self):
        handler = CORSHandler(CORSConfig(allowed_origins={"http://ok.test"}))
        status, headers = handler.handle_preflight("http://bad.test", "POST", [])
        assert status == 403
        assert headers == {"Content-Type": "text/plain"}

    def test_method_outside_the_allowed_set_gets_no_methods_header(self):
        handler = CORSHandler(CORSConfig(allowed_methods={"GET"}))
        headers = handler.get_cors_headers("http://x.test", "DELETE", [])
        assert "Access-Control-Allow-Methods" not in headers

    def test_add_cors_headers_merges(self):
        merged = add_cors_headers({"Content-Type": "text/plain"}, "http://x.test", "GET")
        assert merged["Content-Type"] == "text/plain"
        assert merged["Access-Control-Allow-Origin"] == "http://x.test"
