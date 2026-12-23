"""Loopback-only HTTP transport for the LifeOS read-only workspace."""

from __future__ import annotations

import base64
import hashlib
import ipaddress
import json
import socket
import subprocess
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, unquote, urlparse

from lifeos_company_time.store import read_records
from lifeos_projects import ProjectCatalog, catalog_for_work, project_records
from lifeos_reports.store import ReportError
from lifeos_work.runtime import read_current_data, read_events

from .projection import build_snapshot, report_detail, resolve_openable_report


FONT_START = resources.files("lifeos_web").joinpath("static", "font-start.js").read_bytes()
FONT_START_HASH = base64.b64encode(hashlib.sha256(FONT_START).digest()).decode("ascii")
CSP = (
    f"default-src 'self'; script-src 'self' 'sha256-{FONT_START_HASH}'; style-src 'self'; "
    "img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; "
    "base-uri 'none'; form-action 'none'"
)
STATIC_FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/assets/app.css": ("app.css", "text/css; charset=utf-8"),
    "/assets/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/assets/lifeos-logo.svg": ("lifeos-logo.svg", "image/svg+xml"),
    "/assets/favicon.svg": ("favicon.svg", "image/svg+xml"),
    "/assets/fonts/LXGWWenKai-Regular.woff2": ("fonts/LXGWWenKai-Regular.woff2", "font/woff2"),
    "/assets/fonts/LXGWWenKai-Medium.woff2": ("fonts/LXGWWenKai-Medium.woff2", "font/woff2"),
}


def _static_bytes(name: str) -> bytes:
    body = resources.files("lifeos_web").joinpath("static", *Path(name).parts).read_bytes()
    if name == "app.css":
        for weight in ("Regular", "Medium"):
            marker = f"__WENKAI_{weight.upper()}_REVISION__".encode("ascii")
            body = body.replace(marker, _static_revision(f"fonts/LXGWWenKai-{weight}.woff2"))
    if name == "index.html":
        return (body.replace(b"__FONT_START__", FONT_START)
                .replace(b"__APP_JS_REVISION__", _static_revision("app.js"))
                .replace(b"__APP_CSS_REVISION__", _static_revision("app.css")))
    return body


def _static_revision(name: str) -> bytes:
    return _content_revision(_static_bytes(name)).encode("ascii")


def _content_revision(body: bytes) -> str:
    return hashlib.sha256(body).hexdigest()[:16]


class LifeOSWebServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        reports_root: Path,
        *,
        catalog_reader: Callable[[], ProjectCatalog] = catalog_for_work,
        current_data_reader: Callable[[ProjectCatalog], tuple[dict[str, Any], ...]] = read_current_data,
        events_reader: Callable[[], list[dict[str, Any]]] = read_events,
        opener: Callable[..., Any] = subprocess.run,
    ) -> None:
        self.reports_root = reports_root
        self.catalog_reader = catalog_reader
        self.current_data_reader = current_data_reader
        self.events_reader = events_reader
        self.opener = opener
        super().__init__(server_address, LifeOSRequestHandler)


class LifeOSIPv6WebServer(LifeOSWebServer):
    address_family = socket.AF_INET6


class LifeOSRequestHandler(BaseHTTPRequestHandler):
    server: LifeOSWebServer

    def log_message(self, format: str, *args: Any) -> None:
        super().log_message(format, *args)

    def _send(
        self,
        status: HTTPStatus,
        body: bytes,
        content_type: str,
        *,
        cache_control: str = "no-store",
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache_control)
        self.send_header("Content-Security-Policy", CSP)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status: HTTPStatus, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send(status, body, "application/json; charset=utf-8")

    def _error(self, status: HTTPStatus, message: str) -> None:
        self._json(status, {"error": message})

    def _valid_host(self) -> bool:
        raw = self.headers.get("Host", "").strip().lower()
        if raw.startswith("[") and "]" in raw:
            host = raw[1:raw.index("]")]
        else:
            host = raw.split(":", 1)[0]
        return host in {"localhost", "127.0.0.1", "::1"}

    def do_GET(self) -> None:
        if not self._valid_host():
            self._error(HTTPStatus.BAD_REQUEST, "只接受本机 Host")
            return
        url = urlparse(self.path)
        path = url.path
        if path in STATIC_FILES:
            name, content_type = STATIC_FILES[path]
            body = _static_bytes(name)
            cache_control = "no-store"
            if path.startswith("/assets/") and parse_qs(url.query).get("v") == [_content_revision(body)]:
                cache_control = "private, max-age=31536000, immutable"
            self._send(HTTPStatus.OK, body, content_type, cache_control=cache_control)
            return
        if path == "/api/snapshot":
            try:
                catalog = self.server.catalog_reader()
                payload = build_snapshot(
                    self.server.current_data_reader(catalog),
                    self.server.reports_root,
                    events=self.server.events_reader(),
                    company_time=read_records(self.server.reports_root.parent),
                    records=project_records(catalog),
                )
            except SystemExit as exc:
                self._error(HTTPStatus.CONFLICT, f"Work Runtime 无法读取（退出码 {exc.code}）")
                return
            except (OSError, ValueError):
                self._error(HTTPStatus.INTERNAL_SERVER_ERROR, "LifeOS Runtime 无法读取")
                return
            self._json(HTTPStatus.OK, payload)
            return
        prefix = "/api/reports/"
        if path.startswith(prefix):
            day_text = unquote(path[len(prefix):])
            if "/" in day_text or not day_text:
                self._error(HTTPStatus.NOT_FOUND, "接口不存在")
                return
            try:
                payload = report_detail(self.server.reports_root, day_text)
            except (ValueError, ReportError):
                self._error(HTTPStatus.NOT_FOUND, "日报不存在或无法读取")
                return
            self._json(HTTPStatus.OK, payload)
            return
        self._error(HTTPStatus.NOT_FOUND, "接口不存在")

    def do_POST(self) -> None:
        if not self._valid_host():
            self._error(HTTPStatus.BAD_REQUEST, "只接受本机 Host")
            return
        path = urlparse(self.path).path
        prefix = "/api/reports/"
        suffix = "/open"
        if not path.startswith(prefix) or not path.endswith(suffix):
            self._error(HTTPStatus.NOT_FOUND, "接口不存在")
            return
        if self.headers.get("X-LifeOS-Intent") != "open-report":
            self._error(HTTPStatus.FORBIDDEN, "缺少打开日报的显式意图")
            return
        day_text = unquote(path[len(prefix):-len(suffix)]).strip("/")
        try:
            report_path = resolve_openable_report(self.server.reports_root, day_text)
            self.server.opener(
                ["open", str(report_path)],
                check=True,
                timeout=5,
            )
        except (ValueError, ReportError):
            self._error(HTTPStatus.NOT_FOUND, "日报不存在或无法打开")
            return
        except (OSError, subprocess.SubprocessError):
            self._error(HTTPStatus.INTERNAL_SERVER_ERROR, "无法使用系统默认应用打开日报")
            return
        self._json(HTTPStatus.OK, {"opened": True, "day": day_text})


def create_server(
    host: str,
    port: int,
    reports_root: Path,
    **dependencies: Any,
) -> LifeOSWebServer:
    server_type = LifeOSWebServer
    if host != "localhost" and ipaddress.ip_address(host).version == 6:
        server_type = LifeOSIPv6WebServer
    return server_type((host, port), reports_root, **dependencies)
