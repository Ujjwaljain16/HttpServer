"""Unit tests for the server's request handlers and configuration."""

from __future__ import annotations

import argparse
import importlib
import json
import pkgutil
from pathlib import Path

import pytest

import server
import server_lib
from server import (
    ServerConfig,
    handle_get,
    handle_health,
    handle_post,
    parse_args,
    resolve_resources_dir,
)
from server_lib.logger import ServerLogger


def split_response(payload: bytes) -> tuple[int, dict[str, str], bytes]:
    head, _, body = payload.partition(b"\r\n\r\n")
    lines = head.decode("latin-1").split("\r\n")
    status = int(lines[0].split(" ")[1])
    headers: dict[str, str] = {}
    for line in lines[1:]:
        name, _, value = line.partition(":")
        headers[name.strip().lower()] = value.strip()
    return status, headers, body


@pytest.fixture()
def webroot(tmp_path: Path) -> Path:
    (tmp_path / "index.html").write_bytes(b"<h1>home</h1>")
    (tmp_path / "data.json").write_bytes(b'{"a": 1}')
    (tmp_path / "pic.png").write_bytes(b"\x89PNG\r\n\x1a\n0000")
    (tmp_path / "archive.zip").write_bytes(b"PK\x03\x04")
    (tmp_path / "uploads").mkdir()
    return tmp_path


class TestHandleGet:
    def test_serves_html_inline(self, webroot):
        status, payload = handle_get("/", {}, webroot, keep_alive=True)
        code, headers, body = split_response(payload)
        assert (status, code) == (200, 200)
        assert headers["content-type"] == "text/html; charset=utf-8"
        assert "content-disposition" not in headers
        assert body == b"<h1>home</h1>"

    def test_serves_json_with_a_json_content_type(self, webroot):
        status, payload = handle_get("/data.json", {}, webroot, keep_alive=False)
        _, headers, body = split_response(payload)
        assert status == 200
        assert headers["content-type"] == "application/json; charset=utf-8"
        assert json.loads(body) == {"a": 1}

    def test_binary_files_are_attachments(self, webroot):
        status, payload = handle_get("/pic.png", {}, webroot, keep_alive=False)
        _, headers, _ = split_response(payload)
        assert status == 200
        assert headers["content-type"] == "image/png"
        assert headers["content-disposition"] == 'attachment; filename="pic.png"'

    def test_unsupported_extension_is_415(self, webroot):
        status, payload = handle_get("/archive.zip", {}, webroot, keep_alive=False)
        assert status == 415
        assert split_response(payload)[0] == 415

    def test_missing_file_is_404(self, webroot):
        status, _ = handle_get("/nope.html", {}, webroot, keep_alive=False)
        assert status == 404

    def test_directory_is_404(self, webroot):
        status, _ = handle_get("/uploads", {}, webroot, keep_alive=False)
        assert status == 404

    def test_traversal_is_403(self, webroot):
        status, _ = handle_get("/../server.py", {}, webroot, keep_alive=False)
        assert status == 403

    def test_head_keeps_content_length_but_drops_the_body(self, webroot):
        status, payload = handle_get("/", {}, webroot, keep_alive=True, head_only=True)
        _, headers, body = split_response(payload)
        assert status == 200
        assert body == b""
        assert headers["content-length"] == str(len(b"<h1>home</h1>"))

    def test_etag_and_last_modified_are_emitted(self, webroot):
        _, payload = handle_get("/", {}, webroot, keep_alive=True)
        _, headers, _ = split_response(payload)
        assert headers["etag"].startswith('"')
        assert "last-modified" in headers
        assert headers["cache-control"] == "no-cache"

    def test_if_none_match_returns_304(self, webroot):
        _, payload = handle_get("/", {}, webroot, keep_alive=True)
        _, headers, _ = split_response(payload)
        status, payload304 = handle_get("/", {"if-none-match": headers["etag"]}, webroot, keep_alive=True)
        code, headers304, body = split_response(payload304)
        assert (status, code) == (304, 304)
        assert body == b""
        assert headers304["etag"] == headers["etag"]

    def test_if_none_match_wildcard_returns_304(self, webroot):
        status, _ = handle_get("/", {"if-none-match": "*"}, webroot, keep_alive=False)
        assert status == 304

    def test_stale_if_none_match_returns_200(self, webroot):
        status, _ = handle_get("/", {"if-none-match": '"deadbeef"'}, webroot, keep_alive=False)
        assert status == 200

    def test_keep_alive_headers_are_added(self, webroot):
        _, payload = handle_get("/", {}, webroot, keep_alive=True)
        _, headers, _ = split_response(payload)
        assert headers["connection"] == "keep-alive"
        assert headers["keep-alive"] == "timeout=30, max=100"

    def test_close_connection_has_no_keep_alive_header(self, webroot):
        status, payload = handle_get("/nope.html", {}, webroot, keep_alive=False)
        _, headers, _ = split_response(payload)
        assert status == 404
        assert headers["connection"] == "close"


class TestHandlePost:
    def test_valid_upload_creates_a_file(self, webroot):
        headers = {"content-type": "application/json; charset=utf-8"}
        status, payload = handle_post("/upload", headers, b'{"hello": "world"}', webroot, keep_alive=True)
        code, resp_headers, body = split_response(payload)
        assert (status, code) == (201, 201)
        assert resp_headers["content-type"] == "application/json; charset=utf-8"
        document = json.loads(body)
        assert document["status"] == "success"
        stored = webroot / document["filepath"].lstrip("/")
        assert stored.is_file()
        assert json.loads(stored.read_text()) == {"hello": "world"}

    def test_upload_requires_json_content_type(self, webroot):
        status, _ = handle_post("/upload", {"content-type": "text/plain"}, b"{}", webroot, keep_alive=False)
        assert status == 415

    def test_upload_rejects_invalid_json(self, webroot):
        headers = {"content-type": "application/json"}
        status, _ = handle_post("/upload", headers, b"not json", webroot, keep_alive=False)
        assert status == 400

    def test_upload_rejects_non_utf8(self, webroot):
        headers = {"content-type": "application/json"}
        status, _ = handle_post("/upload", headers, b"\xff\xfe\x00", webroot, keep_alive=False)
        assert status == 400

    def test_upload_is_only_available_on_upload_path(self, webroot):
        headers = {"content-type": "application/json"}
        status, _ = handle_post("/other", headers, b"{}", webroot, keep_alive=False)
        assert status == 404

    def test_upload_path_with_trailing_slash_is_accepted(self, webroot):
        headers = {"content-type": "application/json"}
        status, _ = handle_post("/upload/", headers, b'{"x": 1}', webroot, keep_alive=False)
        assert status == 201

    def test_no_temporary_files_are_left_behind(self, webroot):
        headers = {"content-type": "application/json"}
        handle_post("/upload", headers, b'{"x": 1}', webroot, keep_alive=False)
        assert not list((webroot / "uploads").glob("*.tmp"))


class TestHealth:
    def test_health_payload(self):
        config = ServerConfig(host="127.0.0.1", port=8080, resources_dir=Path("resources"))
        status, payload = handle_health(config)
        _, headers, body = split_response(payload)
        assert status == 200
        assert headers["content-type"] == "application/json; charset=utf-8"
        document = json.loads(body)
        assert document["status"] == "ok"
        assert document["port"] == 8080
        assert "uptime_seconds" in document
        assert isinstance(document["requests_total"], int)


class TestConfiguration:
    def test_defaults(self):
        args = parse_args([])
        assert (args.port, args.host, args.thread_pool_size) == (8080, "127.0.0.1", 10)
        assert args.max_body_size == server.DEFAULT_MAX_BODY_SIZE
        assert args.disable_rate_limit is False

    def test_positional_arguments(self):
        args = parse_args(["9090", "0.0.0.0", "32"])
        assert (args.port, args.host, args.thread_pool_size) == (9090, "0.0.0.0", 32)

    def test_ephemeral_port_is_allowed(self):
        assert parse_args(["0"]).port == 0

    @pytest.mark.parametrize("value", ["-1", "70000", "http", "8080.5"])
    def test_invalid_ports_are_rejected(self, value):
        with pytest.raises(SystemExit):
            parse_args([value])

    @pytest.mark.parametrize("value", ["0", "-3", "many"])
    def test_invalid_thread_counts_are_rejected(self, value):
        with pytest.raises(SystemExit):
            parse_args(["8080", "127.0.0.1", value])

    def test_optional_flags(self):
        args = parse_args(["--resources", "/srv/site", "--max-body-size", "1024",
                           "--rate-limit-burst", "5", "--disable-rate-limit"])
        assert Path(args.resources) == Path("/srv/site")
        assert args.max_body_size == 1024
        assert args.rate_limit_burst == 5
        assert args.disable_rate_limit is True

    def test_version_flag_exits_zero(self, capsys):
        with pytest.raises(SystemExit) as excinfo:
            parse_args(["--version"])
        assert excinfo.value.code == 0
        assert server.SERVER_VERSION in capsys.readouterr().out

    def test_resources_dir_defaults_next_to_the_script(self):
        resolved = resolve_resources_dir(None)
        assert resolved == Path(server.__file__).resolve().parent / "resources"
        assert (resolved / "uploads").is_dir()

    def test_resources_dir_override_is_created(self, tmp_path):
        target = tmp_path / "custom" / "site"
        assert resolve_resources_dir(target) == target.resolve()
        assert (target / "uploads").is_dir()


class TestLogger:
    def test_arguments_are_formatted_even_with_extra_data(self, capfd):
        logger = ServerLogger(name="test-logger", level=10)
        logger.info("client %s sent %d bytes", "1.2.3.4", 42, extra_data={"k": "v"})
        captured = capfd.readouterr()
        assert "client 1.2.3.4 sent 42 bytes" in captured.err

    def test_plain_message_is_untouched(self, capfd):
        logger = ServerLogger(name="test-logger-2", level=10)
        logger.warning("no placeholders here")
        assert "no placeholders here" in capfd.readouterr().err


def test_every_module_imports_and_resolves_its_type_hints():
    """A bad annotation only explodes when something asks for it; ask now."""
    import typing

    modules = [server]
    for info in pkgutil.iter_modules(server_lib.__path__):
        modules.append(importlib.import_module(f"server_lib.{info.name}"))

    for module in modules:
        for name in dir(module):
            obj = getattr(module, name)
            if callable(obj) and getattr(obj, "__module__", None) == module.__name__:
                typing.get_type_hints(obj, globalns=vars(module))


def test_argparse_namespace_is_not_required_by_handlers():
    """Handlers take explicit values; parsing lives only in main()."""
    with pytest.raises(TypeError):
        handle_get(  # type: ignore[call-arg]
            path="/", headers={}, resources_dir=None, keep_alive=True, bogus=True
        )
