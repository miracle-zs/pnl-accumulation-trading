"""FastAPI application for the 15-minute Periodic Review Trader Dashboard."""

from __future__ import annotations

from pathlib import Path
import hashlib
import re
import subprocess
import threading
import time
from typing import Literal

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .service import DashboardQueryService

_UPTIME_CACHE_TTL_SECONDS = 60.0
_uptime_cache_lock = threading.Lock()
_uptime_cache: tuple[float, int | None] | None = None

_HTML_ASSET_RE = re.compile(r'((?:href|src)=")(tailwind\.css|js/[A-Za-z0-9_-]+\.js)(")')
_JS_IMPORT_RE = re.compile(r"""(['"])(\./[A-Za-z0-9_-]+\.js)\1""")
_asset_cache_lock = threading.Lock()
_asset_version_cache: tuple[tuple[tuple[str, int, int], ...], str] | None = None
_rewritten_js_cache: dict[tuple[str, int, int, str], bytes] = {}


def _compute_asset_version(static_dir: Path) -> str:
    """Compute a short content hash across CSS and JS assets, cached by file mtime/size."""
    global _asset_version_cache
    asset_paths = [static_dir / "tailwind.css", *sorted((static_dir / "js").glob("*.js"))]
    signature = tuple(
        (str(path), stat.st_mtime_ns, stat.st_size)
        for path in asset_paths
        if path.is_file()
        for stat in (path.stat(),)
    )
    with _asset_cache_lock:
        if _asset_version_cache is not None and _asset_version_cache[0] == signature:
            return _asset_version_cache[1]

    digest = hashlib.sha256()
    for path_str, _, _ in signature:
        digest.update(Path(path_str).name.encode("utf-8"))
        digest.update(b"\0")
        digest.update(Path(path_str).read_bytes())
        digest.update(b"\0")
    version = digest.hexdigest()[:10]
    with _asset_cache_lock:
        _asset_version_cache = (signature, version)
        _rewritten_js_cache.clear()
    return version


def _render_versioned_html(html_path: Path, version: str) -> tuple[bytes, str]:
    raw_html = html_path.read_text(encoding="utf-8")
    rewritten = _HTML_ASSET_RE.sub(rf"\1\2?v={version}\3", raw_html)
    body = rewritten.encode("utf-8")
    etag = f'"{hashlib.sha256(body).hexdigest()[:16]}"'
    return body, etag


def _render_versioned_js(js_path: Path, version: str) -> bytes:
    stat = js_path.stat()
    cache_key = (str(js_path), stat.st_mtime_ns, stat.st_size, version)
    with _asset_cache_lock:
        cached = _rewritten_js_cache.get(cache_key)
        if cached is not None:
            return cached
    raw_js = js_path.read_text(encoding="utf-8")
    body = _JS_IMPORT_RE.sub(rf"\1\2?v={version}\1", raw_js).encode("utf-8")
    with _asset_cache_lock:
        _rewritten_js_cache[cache_key] = body
    return body

_CONTENT_SECURITY_POLICY = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self' 'unsafe-inline'; "
    "font-src 'self'; "
    "img-src 'self' data:; "
    "connect-src 'self'; "
    "frame-ancestors 'none'; "
    "base-uri 'self'; "
    "form-action 'self'"
)

_SECURITY_HEADERS: tuple[tuple[str, str], ...] = (
    ("X-Content-Type-Options", "nosniff"),
    ("X-Frame-Options", "DENY"),
    ("Referrer-Policy", "strict-origin-when-cross-origin"),
    ("Content-Security-Policy", _CONTENT_SECURITY_POLICY),
)


class _SecurityAndCacheHeadersMiddleware:
    """Attach HTTP security headers and explicit Cache-Control policies."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path: str = scope["path"]

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                for header, value in _SECURITY_HEADERS:
                    headers[header] = value
                if path.startswith("/api/"):
                    headers["Cache-Control"] = "no-store"
                elif message["status"] < 400:
                    if path == "/tailwind.css" or path.startswith("/js/"):
                        headers["Cache-Control"] = "public, max-age=3600"
                    elif path.startswith("/fonts/"):
                        headers["Cache-Control"] = "public, max-age=604800"
            await send(message)

        await self.app(scope, receive, send_with_headers)


def _query_service_start_monotonic_us() -> int | None:
    try:
        result = subprocess.run(
            (
                "systemctl",
                "show",
                "pnl-trader.service",
                "--property=ActiveState",
                "--property=ExecMainStartTimestampMonotonic",
            ),
            check=True,
            capture_output=True,
            text=True,
            timeout=1,
        )
        properties = dict(
            line.split("=", 1)
            for line in result.stdout.splitlines()
            if "=" in line
        )
        if properties["ActiveState"] != "active":
            return None
        started_at_monotonic_us = int(properties["ExecMainStartTimestampMonotonic"])
    except (subprocess.SubprocessError, OSError, KeyError, ValueError):
        return None

    if started_at_monotonic_us <= 0:
        return None
    return started_at_monotonic_us


def _trading_service_uptime_seconds() -> int | None:
    """Read the trading service start time from systemd, cached across dashboard polls."""
    global _uptime_cache
    now = time.monotonic()
    with _uptime_cache_lock:
        if _uptime_cache is not None and now - _uptime_cache[0] < _UPTIME_CACHE_TTL_SECONDS:
            started_at_monotonic_us = _uptime_cache[1]
        else:
            started_at_monotonic_us = _query_service_start_monotonic_us()
            _uptime_cache = (now, started_at_monotonic_us)
    if started_at_monotonic_us is None:
        return None
    elapsed_seconds = int(now - started_at_monotonic_us / 1_000_000)
    if elapsed_seconds < 0:
        return None
    return elapsed_seconds


def create_app(data_dir: Path | str) -> FastAPI:
    data_dir = Path(data_dir).expanduser().resolve()
    db_path = data_dir / "state.sqlite3"
    service = DashboardQueryService(db_path)

    app = FastAPI(
        title="PNL Accumulation Trading Dashboard",
        description="Read-only local dashboard for the 15-minute periodic review trading ledger",
        version="1.0.0",
    )
    app.add_middleware(GZipMiddleware, minimum_size=1000, compresslevel=5)
    app.add_middleware(_SecurityAndCacheHeadersMiddleware)

    @app.get("/api/dashboard")
    def get_dashboard_snapshot(
        period: Literal["24h", "7d", "30d"] = "7d",
        fills_limit: int = Query(default=12, ge=1, le=500),
    ) -> dict[str, object]:
        snapshot = service.get_dashboard_snapshot(period=period, fills_limit=fills_limit)
        overview = snapshot["overview"]
        assert isinstance(overview, dict)
        overview["trading_uptime_seconds"] = _trading_service_uptime_seconds()
        return snapshot

    @app.get("/api/overview")
    def get_overview() -> dict[str, object]:
        overview = service.get_overview()
        overview["trading_uptime_seconds"] = _trading_service_uptime_seconds()
        return overview

    @app.get("/api/equity")
    def get_equity(
        period: Literal["24h", "7d", "30d"] = "7d",
    ) -> dict[str, object]:
        return service.get_equity_history(period)

    @app.get("/api/analytics")
    def get_analytics() -> dict[str, object]:
        return service.get_analytics()

    @app.get("/api/tier-distribution")
    def get_tier_distribution() -> dict[str, object]:
        return service.get_tier_distribution()

    @app.get("/api/positions")
    def get_positions() -> list[dict[str, object]]:
        return service.get_positions()

    @app.get("/api/fills")
    def get_fills(
        limit: int = Query(default=50, ge=1, le=500),
        side: Literal["BUY", "SELL"] | None = None,
    ) -> list[dict[str, object]]:
        return service.get_recent_fills(limit=limit, side=side)

    static_dir = Path(__file__).parent / "static"
    js_dir = (static_dir / "js").resolve()

    @app.get("/")
    def get_dashboard(request: Request) -> Response:
        html_path = static_dir / "index.html"
        version = _compute_asset_version(static_dir)
        body, etag = _render_versioned_html(html_path, version)
        if_none_match = request.headers.get("if-none-match")
        if if_none_match and (
            if_none_match.strip() == "*"
            or etag in [tag.strip().removeprefix("W/") for tag in if_none_match.split(",")]
        ):
            return Response(
                status_code=304,
                headers={
                    "ETag": etag,
                    "Cache-Control": "no-cache",
                },
            )
        return Response(
            content=body,
            media_type="text/html; charset=utf-8",
            headers={
                "ETag": etag,
                "Cache-Control": "no-cache",
            },
        )

    @app.get("/tailwind.css")
    def get_dashboard_stylesheet() -> FileResponse:
        css_path = static_dir / "tailwind.css"
        return FileResponse(css_path, media_type="text/css")

    @app.get("/js/{filename:path}")
    def get_dashboard_script(filename: str) -> Response:
        candidate = (js_dir / filename).resolve()
        if candidate.parent != js_dir or candidate.suffix != ".js" or not candidate.is_file():
            raise HTTPException(status_code=404, detail="Not Found")
        version = _compute_asset_version(static_dir)
        return Response(
            content=_render_versioned_js(candidate, version),
            media_type="text/javascript; charset=utf-8",
        )

    fonts_dir = static_dir / "fonts"
    app.mount("/fonts", StaticFiles(directory=fonts_dir), name="fonts")

    return app
