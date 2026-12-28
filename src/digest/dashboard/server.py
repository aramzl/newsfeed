"""A small localhost server for the dashboard: static files plus a JSON API.

It opens the database read-only for every request, binds to 127.0.0.1 only,
rejects requests whose Host header is not local (DNS rebinding), and runs until
Ctrl-C. Nothing is served while the command is not running.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import numpy as np

from ..analytics.vectors import VectorIndex, load_index
from ..config import Config
from ..ollama import OllamaClient
from . import attack_queries, queries
from .queries import Filters, QueryError

log = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).parent / "static"
_CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".svg": "image/svg+xml",
}
_LOCAL_HOSTS = {"127.0.0.1", "localhost", "[::1]"}


class DashboardState:
    """Shared across request threads: config and the cached vector index."""

    def __init__(self, config: Config) -> None:
        self.config = config
        self.db_path = config.settings.database_path
        self._lock = threading.Lock()
        self._index: VectorIndex | None = None
        self._index_key: tuple | None = None

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True, timeout=10.0,
                               check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only = 1")
        return conn

    def index(self, conn: sqlite3.Connection) -> VectorIndex:
        """The vector index, reloaded only when the embeddings change."""
        model = self.config.settings.ollama.embedding_model
        key = tuple(conn.execute(
            "SELECT COUNT(*), MAX(created_at) FROM embeddings WHERE model = ?", (model,)
        ).fetchone())
        with self._lock:
            if self._index is None or key != self._index_key:
                self._index = load_index(conn, model)
                self._index_key = key
            return self._index

    def embed_query(self, text: str) -> np.ndarray:
        settings = self.config.settings.ollama
        with OllamaClient(settings) as client:
            vector = client.embed(settings.embedding_model,
                                  f"{settings.embedding_query_prefix}{text}")
        return np.asarray(vector, dtype=np.float32)


def _int(params: dict, key: str, default: int, maximum: int = 500) -> int:
    value = params.get(key, [str(default)])[0]
    if not value.isdigit():
        raise QueryError(f"{key} must be a number")
    return min(int(value), maximum)


def _one(params: dict, key: str, default: str | None = None) -> str | None:
    values = params.get(key)
    return values[0] if values else default


def handle_api(state: DashboardState, path: str, params: dict, body: bytes | None) -> dict:
    """Dispatch one API call. Raises QueryError for bad input."""
    conn = state.connect()
    try:
        if path == "/api/options":
            return queries.options(conn, state.config.taxonomy)
        if path == "/api/sql":
            payload = json.loads(body or b"{}")
            return queries.run_sql(conn, str(payload.get("sql", "")))
        if path == "/api/article":
            return queries.article_detail(conn, _int(params, "id", 0, 10**12))
        if path == "/api/entity-lookup":
            return queries.entity_lookup(conn, _one(params, "q", "") or "")

        flt = Filters.from_params(params)
        if path == "/api/overview":
            return queries.overview(conn, flt)
        if path == "/api/timeseries":
            return queries.timeseries(conn, flt, _one(params, "dim", "total"))
        if path == "/api/breakdown":
            return queries.breakdown(conn, flt, _one(params, "facet", "attack_layers"),
                                     _int(params, "limit", 15, 100))
        if path == "/api/heatmap":
            return queries.heatmap(conn, flt, _one(params, "rows", "attack_layers"),
                                   _one(params, "cols", "actions"))
        if path == "/api/entities":
            return queries.entities(conn, flt, _one(params, "kind", "org"),
                                    _one(params, "role"), _int(params, "limit", 25, 200))
        if path == "/api/cves":
            return queries.cves(conn, flt, _int(params, "limit", 50))
        if path == "/api/critical":
            return queries.critical_feed(conn, flt, _int(params, "limit", 100))
        if path == "/api/articles":
            return queries.articles(conn, flt, _int(params, "limit", 100))
        if path == "/api/stories":
            return queries.stories(conn, flt, _int(params, "limit", 30))
        if path == "/api/health":
            return {**queries.health(conn, flt), "attacks": attack_queries.health(conn)}
        if path == "/api/attacks/overview":
            return attack_queries.overview(conn, flt)
        if path == "/api/attacks/timeseries":
            return attack_queries.timeseries(conn, flt, _one(params, "dim", "attack_type"))
        if path == "/api/attacks/breakdown":
            return attack_queries.breakdown(conn, flt, _one(params, "facet", "country"),
                                            _int(params, "limit", 15, 250))
        if path == "/api/attacks/list":
            return attack_queries.incidents(conn, flt, _int(params, "limit", 100, 1000),
                                            order=_one(params, "order", "recent"))
        if path == "/api/attacks/incident":
            return attack_queries.incident_detail(conn, _int(params, "id", 0, 10**12))
        if path == "/api/search":
            text = (_one(params, "q", "") or "").strip()
            mode = _one(params, "mode", "keyword")
            limit = _int(params, "limit", 50, 200)
            if mode == "keyword":
                return queries.keyword_search(conn, flt, text, limit)
            if mode == "semantic":
                if not text:
                    raise QueryError("empty search")
                try:
                    query = state.embed_query(text)
                except Exception as exc:
                    raise QueryError(f"semantic search needs Ollama running ({exc})") from exc
                ranked = state.index(conn).search(query, k=max(limit * 8, 400))
                return queries.rows_for_ids(conn, flt, ranked, limit)
            raise QueryError("mode must be keyword or semantic")
        if path == "/api/similar":
            article_id = _int(params, "id", 0, 10**12)
            index = state.index(conn)
            positions = np.where(index.ids == article_id)[0]
            if positions.size == 0:
                raise QueryError("that article has no embedding")
            ranked = index.search(index.matrix[positions[0]], k=400)
            ranked = [(aid, sim) for aid, sim in ranked if aid != article_id]
            return queries.rows_for_ids(conn, flt, ranked, _int(params, "limit", 20, 100))
        raise QueryError(f"unknown endpoint {path}")
    finally:
        conn.close()


def make_handler(state: DashboardState):
    class Handler(BaseHTTPRequestHandler):
        server_version = "news-digest-dashboard"

        def log_message(self, fmt, *args):  # route to our logger, not stderr
            log.debug("%s %s", self.address_string(), fmt % args)

        def _host_ok(self) -> bool:
            host = (self.headers.get("Host") or "").rsplit(":", 1)[0]
            return host in _LOCAL_HOSTS

        def _send(self, status: int, body: bytes, content_type: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'",
            )
            self.end_headers()
            self.wfile.write(body)

        def _json(self, status: int, payload: dict) -> None:
            self._send(status, json.dumps(payload, default=str).encode(),
                       "application/json; charset=utf-8")

        def _dispatch(self, body: bytes | None) -> None:
            if not self._host_ok():
                self._json(HTTPStatus.FORBIDDEN, {"error": "dashboard is localhost-only"})
                return
            url = urlsplit(self.path)
            if url.path == "/api/attacks/export":
                self._export(parse_qs(url.query))
                return
            if url.path.startswith("/api/"):
                try:
                    self._json(HTTPStatus.OK,
                               handle_api(state, url.path, parse_qs(url.query), body))
                except QueryError as exc:
                    self._json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                except (json.JSONDecodeError, sqlite3.Error) as exc:
                    log.exception("API %s failed", url.path)
                    self._json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})
                return
            if body is not None:
                self._json(HTTPStatus.METHOD_NOT_ALLOWED, {"error": "POST is API-only"})
                return
            name = "index.html" if url.path in ("/", "") else url.path.lstrip("/")
            target = (STATIC_DIR / name).resolve()
            if STATIC_DIR.resolve() not in target.parents or not target.is_file():
                self._send(HTTPStatus.NOT_FOUND, b"not found", "text/plain")
                return
            self._send(HTTPStatus.OK, target.read_bytes(),
                       _CONTENT_TYPES.get(target.suffix, "application/octet-stream"))

        def _export(self, params: dict) -> None:
            """Incidents matching the filters as a CSV or JSON download."""
            from ..attacks.export import to_csv, to_json

            fmt = _one(params, "format", "csv")
            try:
                if fmt not in ("csv", "json"):
                    raise QueryError("format must be csv or json")
                conn = state.connect()
                try:
                    rows = attack_queries.export(conn, Filters.from_params(params))
                finally:
                    conn.close()
            except QueryError as exc:
                self._json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return
            body = (to_csv(rows) if fmt == "csv" else to_json(rows)).encode()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/csv; charset=utf-8" if fmt == "csv"
                             else "application/json; charset=utf-8")
            self.send_header("Content-Disposition",
                             f'attachment; filename="cyber-incidents.{fmt}"')
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            self._dispatch(None)

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            if length > 100_000:
                self._json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"error": "too large"})
                return
            if self.headers.get("Content-Type", "").split(";")[0] != "application/json":
                self._json(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, {"error": "JSON only"})
                return
            self._dispatch(self.rfile.read(length))

    return Handler


def serve(config: Config, *, host: str, port: int, open_browser: bool = True) -> None:
    if host not in ("127.0.0.1", "localhost", "::1"):
        raise SystemExit("The dashboard only binds to localhost.")
    if not config.settings.database_path.exists():
        raise SystemExit(f"No database at {config.settings.database_path} — run a digest first.")
    state = DashboardState(config)
    httpd = ThreadingHTTPServer((host, port), make_handler(state))
    url = f"http://{'localhost' if host == '127.0.0.1' else host}:{port}/"
    print(f"Dashboard on {url}  (Ctrl-C to stop)", flush=True)
    if open_browser:
        threading.Timer(0.4, lambda: webbrowser.open(url)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
    finally:
        httpd.server_close()
