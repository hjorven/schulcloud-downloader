"""Lokale Webseite: läuft nur auf dem eigenen Rechner (127.0.0.1) und wird im Browser bedient.

Zugangsdaten gehen nur vom eigenen Rechner direkt an die Schul-Cloud, nirgendwo sonst hin.
Die Oberfläche ist dieselbe wie die der Browser-Version (Ordner `web/`).
"""

from __future__ import annotations

import json
import os
import secrets
import subprocess
import sys
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

from .api import ApiError, AuthError, Cancelled, SchulCloudClient, login_local
from .config import DEFAULT_BASE_URL, Config, token_is_expired
from .crawler import Crawler, FileItem
from .download import DownloadProgress, download_all, plan_selected

MAX_BODY = 1 << 20
STATIC_FILES = {
    "/app.js": "text/javascript; charset=utf-8",
    "/ui.js": "text/javascript; charset=utf-8",
    "/style.css": "text/css; charset=utf-8",
}
KEY_PLACEHOLDER = 'name="sc-local-key" content=""'
CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
    "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
)


def ui_dir() -> Path:
    """Ordner mit der Oberfläche: im installierten Paket `sc_dl/webui`, im Quellcode `web/`."""
    here = Path(__file__).resolve().parent
    for candidate in (here / "webui", here.parent / "web"):
        if (candidate / "index.html").is_file():
            return candidate
    raise FileNotFoundError("Die Dateien der Weboberfläche fehlen (web/index.html).")


def open_in_file_manager(path: Path) -> None:
    if sys.platform == "win32":
        os.startfile(str(path))  # type: ignore[attr-defined]  # noqa: S606
    elif sys.platform == "darwin":
        subprocess.Popen(["open", str(path)])  # noqa: S603, S607
    else:
        subprocess.Popen(["xdg-open", str(path)])  # noqa: S603, S607


class AppState:
    def __init__(
        self,
        client_factory: Callable[[str, str], SchulCloudClient] | None = None,
        login_fn: Callable[[str, str, str], str] = login_local,
        opener: Callable[[Path], None] = open_in_file_manager,
    ):
        self.lock = threading.Lock()
        self.client_factory = client_factory or (lambda url, token: SchulCloudClient(url, token))
        self.login_fn = login_fn
        self.opener = opener
        self.client: SchulCloudClient | None = None
        self.user_name = ""
        self.items: list[FileItem] = []
        self.warnings: list[str] = []
        self.phase = "login"  # login | ready | scanning | scanned | downloading | done | error
        self.log: list[str] = []
        self.scan = {"done": 0, "total": 0, "files": 0}
        self.progress = {"done": 0, "total": 0, "bytesDone": 0, "bytesTotal": 0, "current": ""}
        self.result: dict[str, Any] | None = None
        self.error = ""
        self.cancel_event = threading.Event()

    def add_log(self, msg: str) -> None:
        with self.lock:
            self.log.append(msg)
            del self.log[:-200]

    def _busy(self) -> bool:
        return self.phase in ("scanning", "downloading")

    # ------------------------------------------------------------- Aktionen
    def login(self, url: str, username: str, password: str, use_saved: bool) -> dict[str, Any]:
        url = (url or DEFAULT_BASE_URL).strip().rstrip("/")
        if "://" not in url:
            url = "https://" + url
        with self.lock:
            if self._busy():
                raise RuntimeError("Es läuft bereits ein Vorgang")
        cfg = Config.load()
        if use_saved and cfg.token and not token_is_expired(cfg.token):
            url, token = cfg.base_url, cfg.token
        else:
            token = self.login_fn(url, username, password)
            cfg.base_url, cfg.token = url, token
            cfg.save()
        client = self.client_factory(url, token)
        try:
            me = client.me()
        except BaseException:
            client.close()
            raise
        user = me.get("user") or {}
        with self.lock:
            if self.client:
                self.client.close()
            self.client = client
            self.user_name = f"{user.get('firstName', '')} {user.get('lastName', '')}".strip()
            self.items, self.warnings, self.result, self.error = [], [], None, ""
            self.phase = "ready"
        return {"name": self.user_name, "school": (me.get("school") or {}).get("name", "")}

    def logout(self) -> None:
        with self.lock:
            if self._busy():
                raise RuntimeError("Es läuft bereits ein Vorgang")
            if self.client:
                self.client.close()
            self.client = None
            self.user_name = ""
            self.items, self.warnings, self.result, self.error = [], [], None, ""
            self.phase = "login"
        Config.load().clear_token()

    def start_scan(self, filter_text: str = "") -> None:
        with self.lock:
            client = self.client
            if not client:
                raise RuntimeError("Nicht angemeldet")
            if self._busy():
                raise RuntimeError("Es läuft bereits ein Vorgang")
            self.phase, self.log, self.items, self.warnings, self.error = "scanning", [], [], [], ""
            self.scan = {"done": 0, "total": 0, "files": 0}
            self.cancel_event = cancel = threading.Event()

        def on_progress(done: int, total: int, files: int) -> None:
            with self.lock:
                self.scan = {"done": done, "total": total, "files": files}

        def work() -> None:
            try:
                crawler = Crawler(
                    client,
                    log=self.add_log,
                    container_filter=[filter_text] if filter_text else None,
                    progress=on_progress,
                    cancel=cancel,
                )
                report = crawler.run()
                with self.lock:
                    self.items = report.items
                    self.warnings = list(report.warnings)
                    self.phase = "scanned"
            except Cancelled:
                with self.lock:
                    self.phase = "ready"
            except Exception as err:  # noqa: BLE001
                with self.lock:
                    self.error, self.phase = str(err), "error"

        threading.Thread(target=work, daemon=True).start()

    def start_download(self, ids: list[int], out: str, only: list[int] | None = None) -> None:
        """Lädt die Dateien `ids`, mit `only` (erneuter Versuch) nur diese davon."""
        with self.lock:
            client = self.client
            if not client:
                raise RuntimeError("Nicht angemeldet")
            if self._busy():
                raise RuntimeError("Es läuft bereits ein Vorgang")
            picked = [i for i in sorted(set(ids)) if 0 <= i < len(self.items)]
            if not picked:
                raise ValueError("Keine Dateien ausgewählt")
            if only is not None:
                picked = [i for i in picked if i in set(only)]
            if not picked:
                raise ValueError("Keine Dateien ausgewählt")
            all_items = list(self.items)
            selected = [all_items[i] for i in picked]
            out_dir = Path(out or (Path.home() / "Schulcloud")).expanduser().resolve()
            self.phase, self.log, self.error, self.result = "downloading", [], "", None
            self.progress = {"done": 0, "total": len(selected), "bytesDone": 0, "bytesTotal": 0, "current": ""}
            self.cancel_event = cancel = threading.Event()
        id_of = {id(item): i for i, item in zip(picked, selected)}

        def on_progress(p: DownloadProgress) -> None:
            with self.lock:
                self.progress = {
                    "done": p.done,
                    "total": p.total,
                    "bytesDone": p.bytes_done,
                    "bytesTotal": p.bytes_total,
                    "current": p.current,
                }

        def work() -> None:
            try:
                planned = plan_selected(all_items, selected, out_dir)
                res = download_all(client, planned, out_dir, log=self.add_log, progress=on_progress, cancel=cancel)
                with self.lock:
                    self.result = {
                        "downloaded": res.downloaded,
                        "skipped": res.skipped,
                        "failed": res.failed,
                        "bytes": res.bytes,
                        "cancelled": res.cancelled,
                        "errors": res.errors[:200],
                        "failedIds": [id_of[id(item)] for item in res.failed_items],
                        "out": str(out_dir),
                    }
                    self.phase = "done"
            except Exception as err:  # noqa: BLE001
                with self.lock:
                    self.error, self.phase = str(err), "error"

        threading.Thread(target=work, daemon=True).start()

    def cancel(self) -> None:
        with self.lock:
            if self._busy():
                self.cancel_event.set()

    def open_folder(self) -> None:
        with self.lock:
            out = (self.result or {}).get("out")
        if not out or not Path(out).is_dir():
            raise ValueError("Der Zielordner existiert noch nicht")
        self.opener(Path(out))

    def status(self) -> dict[str, Any]:
        with self.lock:
            return {
                "phase": self.phase,
                "log": self.log[-40:],
                "found": len(self.items),
                "scan": dict(self.scan),
                "progress": dict(self.progress),
                "warnings": self.warnings[:100],
                "result": self.result,
                "error": self.error,
                "user": self.user_name,
            }

    def items_json(self) -> list[dict[str, Any]]:
        with self.lock:
            return [
                {
                    "id": i,
                    "kind": it.container_kind,
                    "container": it.container_name,
                    "folders": it.folders,
                    "name": it.name,
                    "size": it.size,
                    "updated": it.updated or it.created,
                }
                for i, it in enumerate(self.items)
            ]


def make_handler(state: AppState, key: str, static: dict[str, tuple[bytes, str]]):
    class Handler(BaseHTTPRequestHandler):
        server_version = "sc-dl"

        def log_message(self, *args: Any) -> None:  # keine Zugriffs-Logs im Terminal
            pass

        def _host_ok(self) -> bool:
            host = (self.headers.get("Host") or "").split(":")[0]
            return host in ("127.0.0.1", "localhost")

        def _send(self, status: int, body: bytes, ctype: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Security-Policy", CSP)
            self.end_headers()
            self.wfile.write(body)

        def _json(self, status: int, data: Any) -> None:
            self._send(status, json.dumps(data, ensure_ascii=False).encode(), "application/json; charset=utf-8")

        def _authorized(self) -> bool:
            # Schützt vor Zugriffen anderer Webseiten auf diesen lokalen Server.
            given = self.headers.get("X-SC-Key", "").encode("utf-8", "replace")
            return self._host_ok() and secrets.compare_digest(given, key.encode())

        def do_GET(self) -> None:  # noqa: N802
            if not self._host_ok():
                return self._send(403, b"forbidden", "text/plain")
            path = self.path.split("?")[0]
            if path in static:
                body, ctype = static[path]
                return self._send(200, body, ctype)
            if not self._authorized():
                return self._json(403, {"error": "forbidden"})
            if path == "/api/status":
                return self._json(200, state.status())
            if path == "/api/items":
                return self._json(200, state.items_json())
            if path == "/api/defaults":
                cfg = Config.load()
                saved = bool(cfg.token and not token_is_expired(cfg.token))
                return self._json(
                    200,
                    {"url": cfg.base_url, "saved": saved, "out": str(Path.home() / "Schulcloud")},
                )
            return self._json(404, {"error": "not found"})

        def do_POST(self) -> None:  # noqa: N802
            if not self._authorized():
                return self._json(403, {"error": "forbidden"})
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                return self._json(400, {"error": "ungültige Länge"})
            if length < 0 or length > MAX_BODY:
                return self._json(413, {"error": "zu groß"})
            try:
                body = json.loads(self.rfile.read(length) or b"{}")
            except (json.JSONDecodeError, UnicodeDecodeError):
                return self._json(400, {"error": "ungültiges JSON"})
            if not isinstance(body, dict):
                return self._json(400, {"error": "ungültiges JSON"})
            path = self.path.split("?")[0]
            try:
                if path == "/api/login":
                    info = state.login(
                        str(body.get("url") or ""),
                        str(body.get("username") or ""),
                        str(body.get("password") or ""),
                        bool(body.get("useSaved")),
                    )
                    return self._json(200, info)
                if path == "/api/logout":
                    state.logout()
                    return self._json(200, {"ok": True})
                if path == "/api/scan":
                    state.start_scan(str(body.get("filter") or "").strip())
                    return self._json(202, {"ok": True})
                if path == "/api/download":
                    only = body.get("only")
                    state.start_download(
                        [int(i) for i in body.get("ids", [])],
                        str(body.get("out") or ""),
                        [int(i) for i in only] if isinstance(only, list) else None,
                    )
                    return self._json(202, {"ok": True})
                if path == "/api/cancel":
                    state.cancel()
                    return self._json(200, {"ok": True})
                if path == "/api/open":
                    state.open_folder()
                    return self._json(200, {"ok": True})
            except AuthError:
                return self._json(401, {"error": "E-Mail oder Passwort falsch bzw. Anmeldung abgelaufen."})
            except ApiError as err:
                return self._json(502, {"error": f"Schul-Cloud antwortet mit Fehler: HTTP {err.status}"})
            except (RuntimeError, ValueError, TypeError) as err:
                return self._json(409, {"error": str(err)})
            except Exception as err:  # noqa: BLE001
                return self._json(500, {"error": f"{type(err).__name__}: {err}"})
            return self._json(404, {"error": "not found"})

    return Handler


def load_static(key: str) -> dict[str, tuple[bytes, str]]:
    root = ui_dir()
    html = (root / "index.html").read_text(encoding="utf-8")
    if KEY_PLACEHOLDER not in html:
        raise RuntimeError("web/index.html enthält den Platzhalter für den lokalen Schlüssel nicht.")
    page = html.replace(KEY_PLACEHOLDER, f'name="sc-local-key" content="{key}"').encode("utf-8")
    static = {"/": (page, "text/html; charset=utf-8")}
    for name, ctype in STATIC_FILES.items():
        static[name] = ((root / name.lstrip("/")).read_bytes(), ctype)
    return static


def create_server(state: AppState, port: int = 0) -> tuple[ThreadingHTTPServer, str]:
    key = secrets.token_urlsafe(24)
    server = ThreadingHTTPServer(("127.0.0.1", port), make_handler(state, key, load_static(key)))
    server.daemon_threads = True
    return server, key


def serve(port: int = 8765, open_browser: bool = True) -> int:
    state = AppState()
    try:
        server, _ = create_server(state, port)
    except OSError:
        server, _ = create_server(state, 0)
    url = f"http://127.0.0.1:{server.server_address[1]}/"
    print(f"Webseite läuft auf {url}")
    print("Nur auf diesem Rechner erreichbar. Beenden mit Strg+C.")
    if open_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nBeendet.")
    finally:
        state.cancel()
        server.server_close()
        if state.client:
            state.client.close()
    return 0
