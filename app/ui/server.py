"""The web screen's server: serves the built React app (web/dist) and forwards /api/* to the
FastAPI service. The browser only talks to /api/*, so only the endpoints the screen uses are reachable.

    cd web && npm ci && npm run build
    uvicorn app.ui.server:app --port 8080
"""

from __future__ import annotations

import mimetypes
import os
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
from starlette.applications import Starlette
from starlette.background import BackgroundTask
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, PlainTextResponse, Response, StreamingResponse
from starlette.routing import Route

API = os.environ.get("API_URL", "http://localhost:8014").rstrip("/")
DIST = Path(os.environ.get("WEB_DIST", Path(__file__).resolve().parents[2] / "web" / "dist")).resolve()

mimetypes.add_type("font/woff2", ".woff2")  # not in Python's default table: fonts would go out as text/plain
mimetypes.add_type("font/woff", ".woff")

ALLOWED_PREFIXES = {"batches", "packs", "exports", "outbox", "stats"}
FORWARD_REQUEST = {"accept", "content-type", "content-length", "x-user", "x-role"}
FORWARD_RESPONSE = {"content-type", "content-disposition", "x-export-rows"}

client = httpx.AsyncClient(timeout=httpx.Timeout(300.0, connect=10.0))


async def proxy(request: Request) -> Response:
    path = request.path_params["path"]
    if path.split("/", 1)[0] not in ALLOWED_PREFIXES:
        return JSONResponse({"detail": "Not found"}, status_code=404)
    url = f"{API}/{path}" + (f"?{request.url.query}" if request.url.query else "")
    headers = {k: v for k, v in request.headers.items() if k.lower() in FORWARD_REQUEST}
    body = request.stream() if request.method in ("POST", "PUT", "PATCH") else None
    try:
        upstream = await client.send(client.build_request(request.method, url, headers=headers, content=body), stream=True)
    except httpx.HTTPError as exc:
        return JSONResponse({"detail": f"The API is unreachable ({exc.__class__.__name__})."}, status_code=502)
    return StreamingResponse(
        upstream.aiter_bytes(),
        status_code=upstream.status_code,
        headers={k: v for k, v in upstream.headers.items() if k.lower() in FORWARD_RESPONSE},
        background=BackgroundTask(upstream.aclose),
    )


async def spa(request: Request) -> Response:
    """Built files as they are; any other path gets index.html so the router can handle it."""
    rel = request.path_params.get("path", "")
    target = (DIST / rel).resolve()
    if rel and target.is_file() and DIST in target.parents:
        immutable = rel.startswith("assets/")  # hashed names: safe to cache forever
        return FileResponse(target, headers={"Cache-Control": "public, max-age=31536000, immutable" if immutable
                                             else "no-cache"})
    if rel.startswith("assets/"):
        return PlainTextResponse("Not found", status_code=404)
    index = DIST / "index.html"
    if not index.is_file():
        return PlainTextResponse("The web screen is not built yet: run `npm ci && npm run build` in web/.",
                                 status_code=503)
    return FileResponse(index, headers={"Cache-Control": "no-cache"})


async def healthz(_request: Request) -> Response:
    return JSONResponse({"ok": True})


@asynccontextmanager
async def lifespan(_app: Starlette):
    yield
    await client.aclose()


app = Starlette(
    routes=[
        Route("/healthz", healthz),
        Route("/api/{path:path}", proxy, methods=["GET", "POST", "PUT", "PATCH", "DELETE"]),
        Route("/{path:path}", spa),
    ],
    lifespan=lifespan,
)
