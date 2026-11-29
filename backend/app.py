"""HTTP server used by OBS Browser Source.

The server exposes a transparent overlay page and streams normalized state from
OOPZ's built-in overlay WebSocket to the browser through Server-Sent Events.
"""

from __future__ import annotations

import json
import mimetypes
import os
import sys
import tempfile
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from state import MockStateProvider, OopzOverlayProvider
from system_fonts import list_system_fonts


ROOT = Path(__file__).resolve().parents[1]
FRONTEND = ROOT / "frontend"
DEFAULT_CONFIG = ROOT / "config.json"
EXAMPLE_CONFIG = ROOT / "config.example.json"


def load_config() -> dict[str, Any]:
    source = DEFAULT_CONFIG if DEFAULT_CONFIG.exists() else EXAMPLE_CONFIG
    with source.open("r", encoding="utf-8") as file:
        return json.load(file)


def ensure_config_file() -> Path:
    if not DEFAULT_CONFIG.exists():
        DEFAULT_CONFIG.write_text(EXAMPLE_CONFIG.read_text(encoding="utf-8"), encoding="utf-8")
    return DEFAULT_CONFIG


def save_overlay_config(config: dict[str, Any], overlay: dict[str, Any], mock_users: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    config_path = ensure_config_file()
    stored = load_config()
    stored["overlay"] = {**stored.get("overlay", {}), **overlay}
    if mock_users is not None:
        stored.setdefault("mock", {})
        stored["mock"]["users"] = mock_users
    with config_path.open("w", encoding="utf-8") as file:
        json.dump(stored, file, ensure_ascii=False, indent=2)
        file.write("\n")
    config["overlay"] = stored["overlay"]
    if mock_users is not None:
        config.setdefault("mock", {})
        config["mock"]["users"] = mock_users
    return {
        "overlay": stored["overlay"],
        "mock": {
            "users": stored.get("mock", {}).get("users", []),
        },
    }


class OverlayServer(ThreadingHTTPServer):
    def __init__(self, address: tuple[str, int], config: dict[str, Any]) -> None:
        super().__init__(address, OverlayRequestHandler)
        self.config = config
        self.provider = build_provider(config)


def build_provider(config: dict[str, Any]) -> MockStateProvider | OopzOverlayProvider:
    mode = str(config.get("oopz", {}).get("mode", "oopz-local")).lower()
    if mode == "mock":
        print("Using mock overlay data.")
        return MockStateProvider(config)

    print("Using OOPZ built-in overlay WebSocket data.")
    return OopzOverlayProvider(config)


class OverlayRequestHandler(BaseHTTPRequestHandler):
    server: OverlayServer

    def log_message(self, format: str, *args: Any) -> None:
        print(f"[{self.log_date_time_string()}] {format % args}")

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        if path in ("/", "/overlay"):
            self.serve_file(FRONTEND / "index.html")
            return
        if path in ("/config", "/editor"):
            self.serve_file(FRONTEND / "config-editor.html")
            return
        if path == "/api/state":
            self.send_json(self.server.provider.snapshot().as_dict())
            return
        if path == "/api/config":
            self.send_json(self.public_config())
            return
        if path == "/api/fonts":
            self.send_json({"families": list_system_fonts()})
            return
        if path == "/events":
            self.serve_events()
            return
        if path == "/api/avatar":
            self.serve_avatar(parse_qs(parsed.query).get("path", [""])[0])
            return
        if path.startswith("/assets/"):
            self.serve_file(FRONTEND / path.lstrip("/"))
            return
        self.send_error(HTTPStatus.NOT_FOUND, "Not found")

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path != "/api/config":
            self.send_error(HTTPStatus.NOT_FOUND, "Not found")
            return

        length = int(self.headers.get("Content-Length", "0"))
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            self.send_error(HTTPStatus.BAD_REQUEST, "Invalid JSON body")
            return

        overlay = payload.get("overlay")
        if not isinstance(overlay, dict):
            self.send_error(HTTPStatus.BAD_REQUEST, "Missing overlay object")
            return

        mock_users = payload.get("mockUsers")
        if mock_users is not None and not isinstance(mock_users, list):
            self.send_error(HTTPStatus.BAD_REQUEST, "mockUsers must be an array")
            return

        saved = save_overlay_config(self.server.config, overlay, mock_users)
        if mock_users is not None and str(self.server.config.get("oopz", {}).get("mode", "oopz-local")).lower() == "mock":
            self.server.provider = build_provider(self.server.config)
        self.send_json({"ok": True, **saved})

    def public_config(self) -> dict[str, Any]:
        config = self.server.config
        return {
            "overlay": config.get("overlay", {}),
            "oopz": {
                "mode": config.get("oopz", {}).get("mode", "oopz-local"),
            },
            "mock": {
                "users": config.get("mock", {}).get("users", []),
            },
        }

    def send_json(self, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def serve_avatar(self, raw_path: str) -> None:
        if not raw_path:
            self.send_error(HTTPStatus.BAD_REQUEST, "Missing avatar path")
            return

        try:
            avatar_path = Path(raw_path).resolve(strict=True)
            if not avatar_path_is_allowed(avatar_path):
                self.send_error(HTTPStatus.FORBIDDEN, "Avatar path is outside OOPZ cache")
                return
            body = avatar_path.read_bytes()
        except FileNotFoundError:
            self.send_error(HTTPStatus.NOT_FOUND, "Avatar not found")
            return

        content_type = mimetypes.guess_type(str(avatar_path))[0] or "image/png"
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def serve_file(self, path: Path) -> None:
        try:
            resolved = path.resolve()
            if FRONTEND.resolve() not in resolved.parents and resolved != FRONTEND.resolve():
                raise FileNotFoundError
            body = resolved.read_bytes()
        except FileNotFoundError:
            self.send_error(HTTPStatus.NOT_FOUND, "File not found")
            return

        content_type = mimetypes.guess_type(str(resolved))[0] or "application/octet-stream"
        if resolved.suffix == ".js":
            content_type = "text/javascript; charset=utf-8"
        elif resolved.suffix in (".html", ".css", ".svg"):
            content_type = f"{content_type}; charset=utf-8"

        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def serve_events(self) -> None:
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.end_headers()

        try:
            while True:
                payload = json.dumps(self.server.provider.snapshot().as_dict(), ensure_ascii=False)
                self.wfile.write(f"event: state\ndata: {payload}\n\n".encode("utf-8"))
                self.wfile.flush()
                time.sleep(0.35)
        except (BrokenPipeError, ConnectionResetError):
            return


def avatar_cache_roots() -> list[Path]:
    """Directories OOPZ uses for overlay avatar files."""
    candidates = [Path(tempfile.gettempdir()) / "oopz"]
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        candidates.append(Path(local_app_data) / "oopz_cache")

    roots: list[Path] = []
    seen: set[str] = set()
    for candidate in candidates:
        resolved = candidate.resolve()
        key = str(resolved).casefold()
        if key in seen:
            continue
        seen.add(key)
        roots.append(resolved)
    return roots


def avatar_path_is_allowed(avatar_path: Path) -> bool:
    for root in avatar_cache_roots():
        if avatar_path == root or root in avatar_path.parents:
            return True
    return False


def port_is_blocked(exc: OSError) -> bool:
    winerror = getattr(exc, "winerror", None)
    if winerror in (10013, 10048, 10049):
        return True
    return exc.errno in (13, 48, 98, 99)


def remember_server_port(config: dict[str, Any], port: int) -> None:
    config_path = ensure_config_file()
    stored = load_config()
    stored.setdefault("server", {})["port"] = port
    config.setdefault("server", {})["port"] = port
    with config_path.open("w", encoding="utf-8") as file:
        json.dump(stored, file, ensure_ascii=False, indent=2)
        file.write("\n")


def explain_port_change(host: str, requested: int, port: int, reason: OSError | None) -> None:
    overlay_url = f"http://{host}:{port}/overlay"
    config_url = f"http://{host}:{port}/config"
    detail = f"{reason}" if reason else ""
    if os.environ.get("OVERLAY_LANG", "").lower() == "zh":
        print(f"端口 {requested} 无法使用。{detail}")
        print("Windows 可能保留了这个端口，或它正被其他程序占用。")
        print(f"已自动改用叠加层地址：{overlay_url}")
        print(f"配置页地址：{config_url}")
        print("请把 OBS 浏览器源改成上面的叠加层地址。")
        return
    print(f"Port {requested} is unavailable. {detail}")
    print("Windows may have reserved this port, or another program is using it.")
    print(f"Using overlay URL instead: {overlay_url}")
    print(f"Config editor: {config_url}")
    print("Update the OBS Browser Source to the overlay URL above.")


def main() -> None:
    config = load_config()
    server_config = config.get("server", {})
    host = str(server_config.get("host", "127.0.0.1"))
    requested_port = int(server_config.get("port", 5173))
    try:
        httpd = OverlayServer((host, requested_port), config)
        port = requested_port
    except OSError as exc:
        if not port_is_blocked(exc):
            raise
        httpd = OverlayServer((host, 0), config)
        port = int(httpd.server_address[1])
        explain_port_change(host, requested_port, port, exc)
        try:
            remember_server_port(config, port)
        except OSError as save_exc:
            print(f"Could not save the new port to config.json: {save_exc}")
    print(f"OOPZ OBS overlay server running at http://{host}:{port}/overlay")
    print(f"Visual config editor available at http://{host}:{port}/config")
    print("Keep OOPZ and its built-in overlay enabled while this server is running.")
    print("Press Ctrl+C to stop.")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping server.")
    finally:
        httpd.server_close()


if __name__ == "__main__":
    try:
        main()
    except OSError as exc:
        print(f"Unable to start server: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
