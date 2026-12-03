"""Unit tests for path resolution, host validation and violation logging."""

from __future__ import annotations

from pathlib import Path

import pytest

from server_lib.security import (
    ForbiddenError,
    HostMismatchError,
    HostMissingError,
    log_security_violation,
    safe_resolve_path,
    validate_host_header,
)


@pytest.fixture()
def webroot(tmp_path: Path) -> Path:
    (tmp_path / "index.html").write_text("home")
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "page.html").write_text("nested")
    (tmp_path / "..hidden").write_text("dotdot in the name")
    return tmp_path


class TestSafeResolvePath:
    def test_plain_file(self, webroot):
        assert safe_resolve_path("index.html", webroot) == (webroot / "index.html").resolve()

    def test_nested_file(self, webroot):
        assert safe_resolve_path("sub/page.html", webroot) == (webroot / "sub" / "page.html").resolve()

    def test_leading_slash_is_root_relative(self, webroot):
        assert safe_resolve_path("/index.html", webroot) == (webroot / "index.html").resolve()

    def test_query_string_is_stripped(self, webroot):
        assert safe_resolve_path("index.html?x=1", webroot) == (webroot / "index.html").resolve()

    def test_dot_segments_are_ignored(self, webroot):
        assert safe_resolve_path("./sub/./page.html", webroot) == (webroot / "sub" / "page.html").resolve()

    @pytest.mark.parametrize(
        "attack",
        [
            "../etc/passwd",
            "../../etc/passwd",
            "sub/../../etc/passwd",
            "%2e%2e/%2e%2e/etc/passwd",
            "%2E%2E%2F%2E%2E%2Fetc%2Fpasswd",
            "..\\..\\windows\\win.ini",
            "sub/..%2f..%2fetc/passwd",
        ],
    )
    def test_traversal_is_forbidden(self, webroot, attack):
        with pytest.raises(ForbiddenError):
            safe_resolve_path(attack, webroot)

    def test_absolute_posix_path_stays_inside_webroot(self, webroot):
        # A leading slash is treated as root-relative rather than as /etc.
        assert safe_resolve_path("/etc/passwd", webroot) == (webroot / "etc" / "passwd").resolve()

    def test_windows_drive_paths_are_rejected(self, webroot):
        with pytest.raises(ForbiddenError):
            safe_resolve_path("C:\\Windows\\win.ini", webroot)

    def test_symlink_escape_is_rejected(self, webroot, tmp_path_factory):
        outside = tmp_path_factory.mktemp("outside")
        secret = outside / "secret.txt"
        secret.write_text("secret")
        link = webroot / "link.txt"
        link.symlink_to(secret)
        with pytest.raises(ForbiddenError):
            safe_resolve_path("link.txt", webroot)

    def test_dotdot_inside_a_filename_is_allowed(self, webroot):
        assert safe_resolve_path("..hidden", webroot) == (webroot / "..hidden").resolve()

    def test_percent_encoded_space_is_decoded(self, webroot):
        (webroot / "two words.txt").write_text("x")
        assert safe_resolve_path("two%20words.txt", webroot) == (webroot / "two words.txt").resolve()


class TestHostValidation:
    def test_exact_host_and_port(self):
        assert validate_host_header({"host": "127.0.0.1:8080"}, "127.0.0.1", 8080) is True

    def test_localhost_is_accepted(self):
        assert validate_host_header({"host": "localhost:8080"}, "127.0.0.1", 8080) is True

    def test_host_without_port_uses_the_server_port(self):
        assert validate_host_header({"host": "localhost"}, "127.0.0.1", 8080) is True

    def test_case_insensitive(self):
        assert validate_host_header({"host": "LOCALHOST:8080"}, "127.0.0.1", 8080) is True

    def test_wildcard_binding_accepts_local_variants(self):
        assert validate_host_header({"host": "localhost:9000"}, "0.0.0.0", 9000) is True

    def test_ipv6_bracket_form(self):
        assert validate_host_header({"host": "[::1]:8080"}, "::1", 8080) is True

    def test_missing_host_raises(self):
        with pytest.raises(HostMissingError):
            validate_host_header({}, "127.0.0.1", 8080)

    def test_empty_host_raises(self):
        with pytest.raises(HostMissingError):
            validate_host_header({"host": ""}, "127.0.0.1", 8080)

    def test_foreign_host_raises(self):
        with pytest.raises(HostMismatchError):
            validate_host_header({"host": "attacker.example:8080"}, "127.0.0.1", 8080)

    def test_wrong_port_raises(self):
        with pytest.raises(HostMismatchError, match="port"):
            validate_host_header({"host": "127.0.0.1:9999"}, "127.0.0.1", 8080)

    def test_non_numeric_port_raises(self):
        with pytest.raises(HostMismatchError):
            validate_host_header({"host": "127.0.0.1:http"}, "127.0.0.1", 8080)


class TestViolationLogging:
    def test_entry_is_appended_to_the_log_file(self, tmp_path, capsys):
        log_file = tmp_path / "security.log"
        log_security_violation("10.0.0.1:5555", "GET /../x HTTP/1.1", "Path traversal detected", str(log_file))
        content = log_file.read_text()
        assert "10.0.0.1:5555" in content
        assert "Path traversal detected" in content
        assert content.endswith("\n")
        assert "SECURITY VIOLATION" in capsys.readouterr().out

    def test_unwritable_log_file_still_reports_to_stderr(self, tmp_path, capsys):
        log_security_violation(
            "10.0.0.1:5555", "GET / HTTP/1.1", "test", str(tmp_path / "missing" / "security.log")
        )
        captured = capsys.readouterr()
        assert "Failed to write to security log file" in captured.err
        assert "SECURITY VIOLATION" in captured.out
