from __future__ import annotations

import argparse
from collections import deque
import errno
import hashlib
import html
import ipaddress
import json
import os
import re
import secrets
import shutil
import socket
import sys
import tempfile
import threading
import time
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Optional
from urllib.parse import parse_qs, quote, unquote, urlparse

APP_NAME = "PhotoBridge"
APP_VERSION = "1.1.0"
DEFAULT_PORT = 8765
MAX_FILENAME_LENGTH = 180
MINIMUM_FREE_SPACE_BYTES = 64 * 1024 * 1024
AUTH_FAILURE_LIMIT = 8
AUTH_FAILURE_WINDOW_SECONDS = 5 * 60
AUTH_LOCKOUT_SECONDS = 5 * 60
PORT_FALLBACK_ATTEMPTS = 20
WINDOWS_RESERVED_NAMES = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    "CONIN$",
    "CONOUT$",
    *(f"COM{number}" for number in range(1, 10)),
    *(f"LPT{number}" for number in range(1, 10)),
}


def resource_path(relative_path: str) -> Path:
    base_path = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
    return base_path / relative_path


def default_output_directory() -> Path:
    pictures = Path.home() / "Pictures"
    return pictures / "iPhone Photos"


def settings_file() -> Path:
    if os.name == "nt":
        base_directory = Path(
            os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local")
        )
    else:
        base_directory = Path(
            os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")
        )
    return base_directory / APP_NAME / "settings.json"


def load_saved_output_directory() -> Optional[Path]:
    try:
        settings = json.loads(settings_file().read_text(encoding="utf-8"))
        saved_path = settings.get("outputDirectory")
    except (OSError, TypeError, ValueError):
        return None

    if not isinstance(saved_path, str) or not saved_path.strip():
        return None
    return Path(os.path.expandvars(saved_path)).expanduser()


def save_output_directory(directory: Path) -> None:
    settings_path = settings_file()
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = settings_path.with_name(
        f".{settings_path.name}.{secrets.token_hex(6)}.tmp"
    )
    try:
        temporary_path.write_text(
            json.dumps(
                {"outputDirectory": str(directory)}, ensure_ascii=False, indent=2
            )
            + "\n",
            encoding="utf-8",
        )
        os.replace(temporary_path, settings_path)
    finally:
        temporary_path.unlink(missing_ok=True)


def prepare_output_directory(directory: Path) -> Path:
    resolved = directory.expanduser().resolve()
    resolved.mkdir(parents=True, exist_ok=True)
    return resolved


def output_directory_name(directory: Path) -> str:
    return directory.name or str(directory)


def root_directories() -> list[Path]:
    if os.name != "nt":
        return [Path("/")]

    import ctypes

    bitmask = ctypes.windll.kernel32.GetLogicalDrives()
    return [
        Path(f"{letter}:\\")
        for index, letter in enumerate("ABCDEFGHIJKLMNOPQRSTUVWXYZ")
        if bitmask & (1 << index)
    ]


def browse_directory(requested_path: str) -> dict[str, object]:
    if not requested_path.strip():
        roots = root_directories()
        return {
            "path": "",
            "parent": None,
            "directories": [
                {"name": f"{path.drive} 磁盘", "path": str(path)} for path in roots
            ],
            "truncated": False,
        }

    directory = Path(os.path.expandvars(requested_path)).expanduser()
    if not directory.is_absolute():
        raise ValueError("请输入完整的文件夹路径")
    resolved = directory.resolve(strict=True)
    if not resolved.is_dir():
        raise ValueError("所选路径不是文件夹")

    directories: list[dict[str, str]] = []
    truncated = False
    for entry in sorted(resolved.iterdir(), key=lambda item: item.name.casefold()):
        try:
            if not entry.is_dir():
                continue
        except OSError:
            continue
        if len(directories) >= 500:
            truncated = True
            break
        directories.append({"name": entry.name, "path": str(entry)})

    parent = resolved.parent
    return {
        "path": str(resolved),
        "parent": str(parent) if parent != resolved else None,
        "directories": directories,
        "truncated": truncated,
    }


def local_ipv4_addresses() -> list[str]:
    default_route_address: Optional[str] = None
    addresses: set[str] = set()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            addresses.add(info[4][0])
    except OSError:
        pass

    try:
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        probe.connect(("8.8.8.8", 80))
        default_route_address = probe.getsockname()[0]
        addresses.add(default_route_address)
        probe.close()
    except OSError:
        pass

    usable = [
        address
        for address in addresses
        if not address.startswith("127.")
        and not address.startswith("169.254.")
    ]

    def sort_key(address: str) -> tuple[int, str]:
        if address == default_route_address:
            return 0, address
        try:
            if ipaddress.ip_address(address).is_private:
                return 1, address
        except ValueError:
            pass
        return 2, address

    return sorted(set(usable), key=sort_key)


def has_windows_reserved_name(name: str) -> bool:
    stem = name.rstrip(" .").split(".", 1)[0].casefold()
    return stem.upper() in WINDOWS_RESERVED_NAMES


def safe_filename(encoded_name: str) -> str:
    decoded_name = unquote(encoded_name).replace("\\", "/")
    name = Path(decoded_name).name.strip()
    if not name or name in {".", ".."}:
        raise ValueError("文件名无效")

    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name)
    name = name.rstrip(" .")
    if not name:
        raise ValueError("文件名无效")
    if has_windows_reserved_name(name):
        raise ValueError("文件名不能使用 Windows 保留名称")

    if len(name) > MAX_FILENAME_LENGTH:
        suffix = Path(name).suffix[:20]
        stem_limit = MAX_FILENAME_LENGTH - len(suffix)
        name = name[:stem_limit] + suffix
    return name


def safe_batch_name(value: str) -> str:
    decoded = unquote(value)
    decoded = re.sub(r"[^0-9A-Za-z_-]", "_", decoded)
    return decoded[:80] or f"transfer_{int(time.time())}"


def safe_folder_name(value: str) -> str:
    decoded = unquote(value).strip()
    if not decoded:
        raise ValueError("文件夹名称不能为空")
    if any(character in '<>:"/\\|?*' or ord(character) < 32 for character in decoded):
        raise ValueError('文件夹名称不能包含 < > : " / \\ | ? * 等字符')
    if decoded in {".", ".."}:
        raise ValueError("文件夹名称无效")

    decoded = decoded.rstrip(" .")
    if not decoded:
        raise ValueError("文件夹名称无效")
    if has_windows_reserved_name(decoded):
        raise ValueError("文件夹名称不能使用 Windows 保留名称")
    if len(decoded) > 80:
        raise ValueError("文件夹名称不能超过 80 个字符")
    return decoded


def reserve_unique_path(directory: Path, filename: str) -> Path:
    original = directory / filename
    stem = original.stem
    suffix = original.suffix
    candidate = original
    counter = 1
    while True:
        try:
            descriptor = os.open(
                candidate,
                os.O_CREAT | os.O_EXCL | os.O_WRONLY,
                0o600,
            )
        except FileExistsError:
            candidate = directory / f"{stem}_{counter}{suffix}"
            counter += 1
            continue
        os.close(descriptor)
        return candidate


def bind_transfer_server(
    host: str,
    requested_port: int,
    output_directory: Path,
    access_key: str,
) -> TransferServer:
    if not 0 <= requested_port <= 65535:
        raise ValueError("端口必须在 0 到 65535 之间")

    ports = range(
        requested_port,
        min(requested_port + PORT_FALLBACK_ATTEMPTS, 65536),
    )
    if requested_port == 0:
        ports = [0]

    last_error: Optional[OSError] = None
    for candidate_port in ports:
        try:
            return TransferServer(
                (host, candidate_port),
                PhotoBridgeHandler,
                output_directory,
                access_key,
            )
        except OSError as error:
            if error.errno not in {errno.EADDRINUSE, 10048}:
                raise
            last_error = error

    try:
        return TransferServer(
            (host, 0),
            PhotoBridgeHandler,
            output_directory,
            access_key,
        )
    except OSError:
        if last_error is not None:
            raise last_error
        raise


def format_bytes(size: int) -> str:
    value = float(size)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{size} B"


class TransferServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = os.name != "nt"
    max_connections = 64
    request_timeout_seconds = 60

    def __init__(
        self,
        server_address: tuple[str, int],
        handler_class: type[BaseHTTPRequestHandler],
        output_directory: Path,
        access_key: str,
    ) -> None:
        super().__init__(server_address, handler_class)
        self.output_directory = output_directory.resolve()
        self.access_key = access_key
        self.started_at = datetime.now()
        self.upload_count = 0
        self.upload_bytes = 0
        self.active_upload_bytes = 0
        self.auth_state: dict[str, dict[str, object]] = {}
        self.state_lock = threading.Lock()
        self.connection_slots = threading.BoundedSemaphore(self.max_connections)
        self.allowed_host_names = {
            "localhost",
            socket.gethostname().casefold(),
        }
        self.allowed_ipv4_hosts = {"127.0.0.1"}
        bound_host = str(server_address[0])
        if bound_host not in {"", "0.0.0.0", "::"}:
            self.allowed_host_names.add(bound_host.casefold())
            self.allowed_ipv4_hosts.add(bound_host)
        self.allowed_ipv4_hosts.update(local_ipv4_addresses())

    def process_request(
        self,
        request: socket.socket,
        client_address: tuple[str, int],
    ) -> None:
        if not self.connection_slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            request.settimeout(self.request_timeout_seconds)
            super().process_request(request, client_address)
        except BaseException:
            self.connection_slots.release()
            raise

    def process_request_thread(
        self,
        request: socket.socket,
        client_address: tuple[str, int],
    ) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.connection_slots.release()


class PhotoBridgeHandler(BaseHTTPRequestHandler):
    server: TransferServer
    protocol_version = "HTTP/1.1"
    server_version = "PhotoBridge"
    sys_version = ""

    def log_message(self, format_string: str, *args: object) -> None:
        timestamp = datetime.now().strftime("%H:%M:%S")
        message = format_string % args
        message = re.sub(r"(key=)[^&\s\"]+", r"\1[REDACTED]", message)
        print(f"[{timestamp}] {self.address_string()} {message}")

    def version_string(self) -> str:
        return self.server_version

    def do_GET(self) -> None:
        if not self._host_is_allowed():
            self.close_connection = True
            self._json_response(
                HTTPStatus.MISDIRECTED_REQUEST,
                {"error": "请求地址无效，请重新扫描电脑上的二维码"},
                headers={"Connection": "close"},
            )
            return
        parsed = urlparse(self.path)
        if parsed.path in {"/", "/index.html"}:
            self._serve_template(
                resource_path("web/index.html"),
                "text/html; charset=utf-8",
                parsed.query,
            )
            return
        if parsed.path == "/styles.css":
            self._serve_file(resource_path("web/styles.css"), "text/css; charset=utf-8")
            return
        if parsed.path == "/app.js":
            self._serve_file(resource_path("web/app.js"), "application/javascript; charset=utf-8")
            return
        if parsed.path == "/manifest.webmanifest":
            self._serve_template(
                resource_path("web/manifest.webmanifest"),
                "application/manifest+json; charset=utf-8",
                parsed.query,
            )
            return
        if parsed.path == "/icon.svg":
            self._serve_file(resource_path("web/icon.svg"), "image/svg+xml")
            return
        if parsed.path == "/api/status":
            if not self._authorize_request():
                return
            with self.server.state_lock:
                payload = {
                    "version": APP_VERSION,
                    "uploadCount": self.server.upload_count,
                    "uploadBytes": self.server.upload_bytes,
                    "outputDirectory": output_directory_name(
                        self.server.output_directory
                    ),
                    "outputDirectoryPath": str(self.server.output_directory),
                }
            self._json_response(HTTPStatus.OK, payload)
            return
        if parsed.path == "/api/folders":
            if not self._authorize_request():
                return
            self._list_folders()
            return
        if parsed.path == "/api/browse":
            if not self._authorize_request():
                return
            requested_path = parse_qs(parsed.query).get("path", [""])[0]
            try:
                self._json_response(
                    HTTPStatus.OK,
                    browse_directory(requested_path),
                )
            except (OSError, ValueError) as error:
                self._json_response(HTTPStatus.BAD_REQUEST, {"error": str(error)})
            return
        self._json_response(HTTPStatus.NOT_FOUND, {"error": "页面不存在"})

    def do_POST(self) -> None:
        if not self._host_is_allowed():
            self.close_connection = True
            self._json_response(
                HTTPStatus.MISDIRECTED_REQUEST,
                {"error": "请求地址无效，请重新扫描电脑上的二维码"},
                headers={"Connection": "close"},
            )
            return
        parsed = urlparse(self.path)
        if parsed.path not in {
            "/api/upload",
            "/api/folders",
            "/api/output-directory",
        }:
            self.close_connection = True
            self._json_response(
                HTTPStatus.NOT_FOUND,
                {"error": "接口不存在"},
                headers={"Connection": "close"},
            )
            return
        if not self._authorize_request():
            return

        if parsed.path == "/api/folders":
            self._create_folder()
            return

        if parsed.path == "/api/output-directory":
            self._set_output_directory()
            return

        try:
            filename = safe_filename(self.headers.get("X-Filename", ""))
            folder_header = self.headers.get("X-Folder", "")
            folder_name = (
                safe_folder_name(folder_header)
                if folder_header
                else safe_batch_name(self.headers.get("X-Batch", ""))
            )
            content_length = int(self.headers.get("Content-Length", "0"))
            if content_length <= 0:
                self.close_connection = True
                self._json_response(
                    HTTPStatus.BAD_REQUEST,
                    {"error": "文件内容为空"},
                    headers={"Connection": "close"},
                )
                return
        except (TypeError, ValueError) as error:
            self.close_connection = True
            self._json_response(
                HTTPStatus.BAD_REQUEST,
                {"error": str(error)},
                headers={"Connection": "close"},
            )
            return

        with self.server.state_lock:
            output_directory = self.server.output_directory
        target_directory = output_directory / folder_name
        try:
            target_directory.mkdir(parents=True, exist_ok=True)
            target_path = reserve_unique_path(target_directory, filename)
        except OSError as error:
            self._json_response(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                {"error": f"无法创建保存文件: {error}"},
            )
            return

        remaining = content_length
        digest = hashlib.sha256()
        written = 0
        temporary_path: Optional[Path] = None
        reserved_upload_bytes = False

        try:
            insufficient_space_message: Optional[str] = None
            with self.server.state_lock:
                free_bytes = shutil.disk_usage(target_directory).free
                available_bytes = (
                    free_bytes
                    - self.server.active_upload_bytes
                    - MINIMUM_FREE_SPACE_BYTES
                )
                if content_length > available_bytes:
                    insufficient_space_message = (
                        "磁盘可用空间不足，"
                        f"当前仅剩 {format_bytes(max(free_bytes, 0))}"
                    )
                else:
                    self.server.active_upload_bytes += content_length
                    reserved_upload_bytes = True

            if insufficient_space_message is not None:
                target_path.unlink(missing_ok=True)
                self._json_response(
                    HTTPStatus.INSUFFICIENT_STORAGE,
                    {"error": insufficient_space_message},
                )
                return

            descriptor, temporary_name = tempfile.mkstemp(
                prefix=".photobridge-",
                suffix=".part",
                dir=target_directory,
            )
            temporary_path = Path(temporary_name)
            with os.fdopen(descriptor, "wb") as output:
                while remaining > 0:
                    chunk = self.rfile.read(min(1024 * 1024, remaining))
                    if not chunk:
                        raise ConnectionError("连接中断")
                    output.write(chunk)
                    digest.update(chunk)
                    written += len(chunk)
                    remaining -= len(chunk)
                output.flush()
                os.fsync(output.fileno())
            os.replace(temporary_path, target_path)
        except Exception as error:
            if temporary_path is not None:
                temporary_path.unlink(missing_ok=True)
            target_path.unlink(missing_ok=True)
            self._json_response(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(error)})
            return
        finally:
            if reserved_upload_bytes:
                with self.server.state_lock:
                    self.server.active_upload_bytes -= content_length

        with self.server.state_lock:
            self.server.upload_count += 1
            self.server.upload_bytes += written

        self._json_response(
            HTTPStatus.CREATED,
            {
                "savedAs": str(target_path.relative_to(output_directory)),
                "bytes": written,
                "sha256": digest.hexdigest(),
            },
        )

    def _authorize_request(self) -> bool:
        client_ip = str(self.client_address[0])
        now = time.monotonic()
        retry_after: Optional[int] = None

        with self.server.state_lock:
            state = self.server.auth_state.setdefault(
                client_ip,
                {"failures": deque(), "locked_until": 0.0},
            )
            failures: deque[float] = state["failures"]  # type: ignore[assignment]
            locked_until = float(state["locked_until"])
            if locked_until > now:
                retry_after = max(1, int(locked_until - now + 0.999))
            elif locked_until:
                state["locked_until"] = 0.0

            if retry_after is None:
                while (
                    failures
                    and failures[0] < now - AUTH_FAILURE_WINDOW_SECONDS
                ):
                    failures.popleft()
                supplied = self.headers.get("X-Transfer-Key", "")
                if secrets.compare_digest(supplied, self.server.access_key):
                    self.server.auth_state.pop(client_ip, None)
                    return True

                failures.append(now)
                if len(failures) >= AUTH_FAILURE_LIMIT:
                    state["locked_until"] = now + AUTH_LOCKOUT_SECONDS
                    failures.clear()
                    retry_after = AUTH_LOCKOUT_SECONDS

        self.close_connection = True
        if retry_after is not None:
            self._json_response(
                HTTPStatus.TOO_MANY_REQUESTS,
                {"error": f"配对码错误次数过多，请 {retry_after} 秒后重试"},
                headers={
                    "Retry-After": str(retry_after),
                    "Connection": "close",
                },
            )
        else:
            self._json_response(
                HTTPStatus.UNAUTHORIZED,
                {"error": "配对码无效"},
                headers={"Connection": "close"},
            )
        return False

    def _host_is_allowed(self) -> bool:
        host_header = self.headers.get("Host", "").strip()
        if not host_header:
            return False

        host_name = host_header
        port_text: Optional[str] = None
        if host_header.startswith("["):
            closing_bracket = host_header.find("]")
            if closing_bracket < 0:
                return False
            host_name = host_header[1:closing_bracket]
            remainder = host_header[closing_bracket + 1 :]
            if remainder:
                if not remainder.startswith(":"):
                    return False
                port_text = remainder[1:]
        elif host_header.count(":") == 1:
            host_name, port_text = host_header.rsplit(":", 1)
        elif ":" in host_header:
            return False

        if port_text is not None:
            try:
                if int(port_text) != self.server.server_port:
                    return False
            except ValueError:
                return False

        normalized_name = host_name.casefold()
        if normalized_name in self.server.allowed_host_names:
            return True
        try:
            return (
                isinstance(ipaddress.ip_address(host_name), ipaddress.IPv4Address)
                and host_name in self.server.allowed_ipv4_hosts
            )
        except ValueError:
            return False

    def _list_folders(self) -> None:
        with self.server.state_lock:
            output_directory = self.server.output_directory
        try:
            folders = sorted(
                (
                    entry.name
                    for entry in output_directory.iterdir()
                    if entry.is_dir()
                ),
                key=str.casefold,
            )
        except OSError as error:
            self._json_response(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                {"error": f"无法读取保存目录: {error}"},
            )
            return
        self._json_response(HTTPStatus.OK, {"folders": folders})

    def _create_folder(self) -> None:
        try:
            content_length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            content_length = 0
        if content_length <= 0 or content_length > 16 * 1024:
            self.close_connection = True
            self._json_response(
                HTTPStatus.BAD_REQUEST,
                {"error": "请求内容无效"},
                headers={"Connection": "close"},
            )
            return

        try:
            payload = json.loads(self.rfile.read(content_length).decode("utf-8"))
            if not isinstance(payload, dict):
                raise ValueError("请求内容无效")
            folder_name = safe_folder_name(str(payload.get("name", "")))
            with self.server.state_lock:
                output_directory = self.server.output_directory
            folder = output_directory / folder_name
            folder.mkdir(parents=True, exist_ok=True)
        except (OSError, TypeError, ValueError) as error:
            self._json_response(HTTPStatus.BAD_REQUEST, {"error": str(error)})
            return

        self._json_response(HTTPStatus.CREATED, {"folder": folder_name})

    def _set_output_directory(self) -> None:
        try:
            content_length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            content_length = 0
        if content_length <= 0 or content_length > 32 * 1024:
            self.close_connection = True
            self._json_response(
                HTTPStatus.BAD_REQUEST,
                {"error": "请求内容无效"},
                headers={"Connection": "close"},
            )
            return

        try:
            payload = json.loads(self.rfile.read(content_length).decode("utf-8"))
            if not isinstance(payload, dict):
                raise ValueError("请求内容无效")
            requested_path = str(payload.get("path", "")).strip()
            if not requested_path:
                raise ValueError("请选择主文件夹")
            requested_directory = Path(os.path.expandvars(requested_path)).expanduser()
            if not requested_directory.is_absolute():
                raise ValueError("请输入完整的文件夹路径")
            resolved = requested_directory.resolve(strict=True)
            if not resolved.is_dir():
                raise ValueError("所选路径不是文件夹")
            output_directory = prepare_output_directory(resolved)
            save_output_directory(output_directory)
        except (OSError, TypeError, ValueError) as error:
            self._json_response(HTTPStatus.BAD_REQUEST, {"error": str(error)})
            return

        with self.server.state_lock:
            self.server.output_directory = output_directory

        self._json_response(
            HTTPStatus.OK,
            {
                "outputDirectory": output_directory_name(output_directory),
                "outputDirectoryPath": str(output_directory),
            },
        )

    def _serve_file(self, path: Path, content_type: str) -> None:
        try:
            data = path.read_bytes()
        except OSError:
            self._json_response(HTTPStatus.NOT_FOUND, {"error": "资源不存在"})
            return

        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self._send_security_headers()
        self.end_headers()
        self.wfile.write(data)

    def _serve_template(self, path: Path, content_type: str, query: str) -> None:
        try:
            key = parse_qs(query).get("key", [""])[0]
            safe_key = re.sub(r"[^0-9A-Za-z_-]", "", key)[:128]
            template = path.read_text(encoding="utf-8")
            data = template.replace("__ACCESS_KEY__", html.escape(safe_key)).encode("utf-8")
        except OSError:
            self._json_response(HTTPStatus.NOT_FOUND, {"error": "资源不存在"})
            return

        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self._send_security_headers()
        self.end_headers()
        self.wfile.write(data)

    def _json_response(
        self,
        status: HTTPStatus,
        payload: dict[str, object],
        headers: Optional[dict[str, str]] = None,
    ) -> None:
        import json

        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        if headers:
            for name, value in headers.items():
                self.send_header(name, value)
        self._send_security_headers()
        self.end_headers()
        self.wfile.write(data)

    def _send_security_headers(self) -> None:
        self.send_header(
            "Cache-Control",
            "no-store, no-cache, must-revalidate, max-age=0",
        )
        self.send_header("Pragma", "no-cache")
        self.send_header("Expires", "0")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("Cross-Origin-Opener-Policy", "same-origin")
        self.send_header(
            "Permissions-Policy",
            "camera=(), microphone=(), geolocation=(), payment=(), "
            "usb=(), serial=(), bluetooth=()",
        )
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self'; "
            "style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
            "connect-src 'self'; manifest-src 'self'; object-src 'none'; "
            "base-uri 'none'; frame-ancestors 'none'; form-action 'self'",
        )


def build_transfer_url(host: str, port: int, access_key: str) -> str:
    return f"http://{host}:{port}/?key={quote(access_key)}"


def run_console_server(
    host: str,
    port: int,
    output_directory: Path,
    access_key: str,
) -> None:
    server = bind_transfer_server(host, port, output_directory, access_key)
    display_host = host if host != "0.0.0.0" else (local_ipv4_addresses() or ["本机 IP"])[0]
    print(f"{APP_NAME} {APP_VERSION}")
    print(f"保存位置: {server.output_directory}")
    print(
        f"手机打开: "
        f"{build_transfer_url(display_host, server.server_port, access_key)}"
    )
    if server.server_port != port:
        print(f"端口 {port} 已被占用，已自动改用 {server.server_port}。")
    print("保持此窗口开启，按 Ctrl+C 停止。")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n接收端已停止。")
    finally:
        server.server_close()


def run_gui(
    host: str,
    port: int,
    output_directory: Path,
    access_key: str,
) -> None:
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk

    try:
        import qrcode
    except ImportError:
        run_console_server(host, port, output_directory, access_key)
        return

    root = tk.Tk()
    server_holder: dict[str, Optional[TransferServer]] = {"server": None}
    selected_output = tk.StringVar(value=str(output_directory))
    status_text = tk.StringVar(value="启动中…")
    count_text = tk.StringVar(value="已接收 0 个文件")
    url_text = tk.StringVar(value="")
    qr_label_holder: dict[str, Optional[tk.Label]] = {"label": None}
    server_holder_id: dict[str, Optional[str]] = {"after_id": None}

    root.title(f"{APP_NAME} · iPhone 照片直传")
    root.geometry("590x720")
    root.minsize(520, 650)
    root.configure(bg="#f4f1ea")

    style = ttk.Style(root)
    style.theme_use("clam")
    style.configure("TFrame", background="#f4f1ea")
    style.configure("TLabel", background="#f4f1ea", foreground="#1d201c")
    style.configure(
        "Title.TLabel",
        font=("Microsoft YaHei UI", 20, "bold"),
        foreground="#183f2d",
    )
    style.configure(
        "Url.TLabel",
        font=("Consolas", 10),
        foreground="#183f2d",
        background="#ffffff",
        padding=8,
    )

    outer = ttk.Frame(root, padding=(30, 26))
    outer.pack(fill="both", expand=True)

    ttk.Label(outer, text="PhotoBridge", style="Title.TLabel").pack(anchor="w")
    ttk.Label(
        outer,
        text="在同一 Wi-Fi 下，把 iPhone 原片直接传到这台电脑。",
        font=("Microsoft YaHei UI", 10),
    ).pack(anchor="w", pady=(3, 18))

    card = tk.Frame(
        outer,
        bg="#ffffff",
        highlightbackground="#d9d4c8",
        highlightthickness=1,
        padx=20,
        pady=18,
    )
    card.pack(fill="x")

    tk.Label(
        card,
        text="用 iPhone 相机扫描",
        bg="#ffffff",
        fg="#1d201c",
        font=("Microsoft YaHei UI", 12, "bold"),
    ).pack()
    qr_label = tk.Label(card, bg="#ffffff")
    qr_label.pack(pady=(10, 12))
    qr_label_holder["label"] = qr_label
    ttk.Label(card, textvariable=url_text, style="Url.TLabel").pack(fill="x")

    button_row = tk.Frame(card, bg="#ffffff")
    button_row.pack(fill="x", pady=(12, 0))

    def copy_url() -> None:
        root.clipboard_clear()
        root.clipboard_append(url_text.get())
        status_text.set("链接已复制")

    tk.Button(
        button_row,
        text="复制链接",
        command=copy_url,
        bg="#183f2d",
        fg="#ffffff",
        activebackground="#245c43",
        activeforeground="#ffffff",
        relief="flat",
        padx=16,
        pady=8,
        font=("Microsoft YaHei UI", 9, "bold"),
    ).pack(side="left")

    tk.Button(
        button_row,
        text="打开保存文件夹",
        command=lambda: open_directory(Path(selected_output.get())),
        bg="#e9e6dd",
        fg="#1d201c",
        activebackground="#dcd7cb",
        relief="flat",
        padx=16,
        pady=8,
        font=("Microsoft YaHei UI", 9),
    ).pack(side="left", padx=(8, 0))

    settings = tk.Frame(
        outer,
        bg="#f4f1ea",
    )
    settings.pack(fill="x", pady=(18, 8))
    tk.Label(
        settings,
        text="主文件夹（电脑与手机实时同步）",
        bg="#f4f1ea",
        fg="#4f554e",
        font=("Microsoft YaHei UI", 9),
    ).pack(anchor="w")

    path_row = tk.Frame(settings, bg="#f4f1ea")
    path_row.pack(fill="x", pady=(5, 0))
    path_entry = tk.Entry(
        path_row,
        textvariable=selected_output,
        relief="flat",
        bg="#ffffff",
        fg="#1d201c",
        insertbackground="#1d201c",
        font=("Microsoft YaHei UI", 9),
    )
    path_entry.pack(side="left", fill="x", expand=True, ipady=9)

    tk.Button(
        path_row,
        text="选择默认文件夹",
        command=lambda: choose_directory(),
        bg="#e9e6dd",
        fg="#1d201c",
        activebackground="#dcd7cb",
        relief="flat",
        padx=14,
        pady=8,
        font=("Microsoft YaHei UI", 9),
    ).pack(side="left", padx=(8, 0))
    path_entry.bind("<Return>", lambda _event: use_typed_directory())

    footer = tk.Frame(outer, bg="#f4f1ea")
    footer.pack(fill="x", side="bottom", pady=(20, 0))
    tk.Label(
        footer,
        textvariable=status_text,
        bg="#f4f1ea",
        fg="#183f2d",
        font=("Microsoft YaHei UI", 10, "bold"),
    ).pack(anchor="w")
    tk.Label(
        footer,
        textvariable=count_text,
        bg="#f4f1ea",
        fg="#6b7069",
        font=("Microsoft YaHei UI", 9),
    ).pack(anchor="w", pady=(3, 0))
    tk.Label(
        footer,
        text="关闭窗口后接收端停止。请只连接你信任的 Wi-Fi。",
        bg="#f4f1ea",
        fg="#777b75",
        font=("Microsoft YaHei UI", 8),
    ).pack(anchor="w", pady=(10, 0))

    def choose_directory() -> None:
        chosen = filedialog.askdirectory(
            title="选择默认照片保存位置",
            initialdir=selected_output.get(),
        )
        if not chosen:
            return
        apply_output_directory(Path(chosen))

    def use_typed_directory() -> None:
        typed_path = selected_output.get().strip()
        if not typed_path:
            messagebox.showerror("路径为空", "请选择或输入一个保存文件夹。")
            return
        apply_output_directory(Path(os.path.expandvars(typed_path)))

    def apply_output_directory(directory: Path) -> None:
        try:
            output = prepare_output_directory(directory)
            save_output_directory(output)
        except OSError as error:
            messagebox.showerror(
                "无法使用此文件夹",
                f"请选择另一个可写入的文件夹。\n\n{error}",
            )
            return

        selected_output.set(str(output))
        server = server_holder.get("server")
        if server is None:
            restart_server()
            return

        with server.state_lock:
            server.output_directory = output
        status_text.set("主文件夹已更新，手机页面会自动同步")

    def stop_server() -> None:
        server = server_holder.get("server")
        if server is not None:
            server.shutdown()
            server.server_close()
            server_holder["server"] = None

    def restart_server() -> None:
        stop_server()
        try:
            output = prepare_output_directory(Path(selected_output.get()))
            new_server = bind_transfer_server(host, port, output, access_key)
        except (OSError, ValueError) as error:
            messagebox.showerror("无法启动", f"接收端无法启动。\n\n{error}")
            status_text.set("启动失败")
            return

        server_holder["server"] = new_server
        threading.Thread(target=new_server.serve_forever, daemon=True).start()
        display_host = host
        if host == "0.0.0.0":
            addresses = local_ipv4_addresses()
            if not addresses:
                messagebox.showerror(
                    "没有找到局域网地址",
                    "请先确认电脑已连接 Wi-Fi 或网线。",
                )
                stop_server()
                status_text.set("未连接局域网")
                return
            display_host = addresses[0]

        transfer_url = build_transfer_url(
            display_host,
            new_server.server_port,
            access_key,
        )
        url_text.set(transfer_url)
        qr = qrcode.QRCode(border=2, box_size=5)
        qr.add_data(transfer_url)
        qr.make(fit=True)
        qr_image = qr.make_image(fill_color="#183f2d", back_color="#ffffff")
        try:
            from PIL import ImageTk

            photo = ImageTk.PhotoImage(qr_image.get_image())
            label = qr_label_holder.get("label")
            if label is not None:
                label.configure(image=photo)
                label.image = photo
        except Exception:
            if qr_label_holder.get("label") is not None:
                qr_label_holder["label"].configure(
                    text="无法显示二维码，请复制上方链接",
                    fg="#a3482e",
                )
        if new_server.server_port != port:
            status_text.set(
                f"端口 {port} 已占用，已改用 {new_server.server_port}"
            )
        else:
            status_text.set("接收端已启动，等待 iPhone 连接")

    def refresh_stats() -> None:
        server = server_holder.get("server")
        if server is not None:
            with server.state_lock:
                current_output = server.output_directory
                count_text.set(
                    f"已接收 {server.upload_count} 个文件 · "
                    f"{format_bytes(server.upload_bytes)}"
                )
            current_output_text = str(current_output)
            if selected_output.get() != current_output_text:
                selected_output.set(current_output_text)
                status_text.set("主文件夹已同步，保存设置已更新")
        root.after(750, refresh_stats)

    def on_close() -> None:
        stop_server()
        root.destroy()

    root.protocol("WM_DELETE_WINDOW", on_close)
    restart_server()
    refresh_stats()
    root.mainloop()


def open_directory(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        os.startfile(str(path))  # type: ignore[attr-defined]
    else:
        import subprocess

        subprocess.Popen(["xdg-open", str(path)])


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="iPhone 照片局域网直传工具")
    parser.add_argument("--host", default="0.0.0.0", help="监听地址，默认 0.0.0.0")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help="监听端口")
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="本次运行的照片保存目录（不会修改已保存的默认目录）",
    )
    parser.add_argument(
        "--key",
        default=secrets.token_urlsafe(12),
        help="访问配对码（16 到 128 位，仅限 A-Z、a-z、0-9、_、-）",
    )
    parser.add_argument("--no-gui", action="store_true", help="使用命令行模式运行")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    if (
        not 16 <= len(args.key) <= 128
        or re.fullmatch(r"[0-9A-Za-z_-]+", args.key) is None
    ):
        raise SystemExit(
            "配对码必须为 16 到 128 位，且仅包含 A-Z、a-z、0-9、_、-。"
        )
    requested_output = args.output
    if requested_output is None:
        requested_output = load_saved_output_directory()
    if requested_output is None:
        requested_output = default_output_directory()

    try:
        output_directory = prepare_output_directory(requested_output)
    except OSError:
        if args.output is not None:
            raise
        output_directory = prepare_output_directory(default_output_directory())

    if args.no_gui:
        run_console_server(args.host, args.port, output_directory, args.key)
        return

    try:
        run_gui(args.host, args.port, output_directory, args.key)
    except Exception as error:
        print(f"GUI 无法启动: {error}", file=sys.stderr)
        print("切换到命令行模式。", file=sys.stderr)
        run_console_server(args.host, args.port, output_directory, args.key)


if __name__ == "__main__":
    main()
