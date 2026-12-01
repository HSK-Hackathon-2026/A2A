"""Serve a built React (Vite) SPA from FastAPI with client-side routing fallback."""
from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles

API_PREFIXES = ("api/", "v1/", "sandbox/", "webhooks/", "mcp/", "a2a/", "providers/", ".well-known/", "media/", "healthz",
                "docs", "openapi.json", "redoc")


def mount_spa(app: FastAPI, dist: Path, title: str = "App") -> None:
    """Call AFTER registering all API routes."""
    dist = Path(dist)
    if (dist / "assets").is_dir():
        app.mount("/assets", StaticFiles(directory=dist / "assets"), name="spa-assets")

    @app.get("/{full_path:path}", include_in_schema=False)
    async def spa(full_path: str):  # noqa: ANN202
        if full_path.startswith(API_PREFIXES):
            raise HTTPException(status_code=404, detail="Not Found")
        index = dist / "index.html"
        if not index.exists():
            return HTMLResponse(f"<h3>{title}</h3><p>Frontend is not built. Run <code>npm run build</code> in the "
                                f"frontend folder, or use the Vite dev server.</p><p><a href='/docs'>API docs</a></p>")
        candidate = (dist / full_path).resolve()
        if full_path and candidate.is_file() and dist.resolve() in candidate.parents:
            return FileResponse(candidate)
        # index.html names the hashed bundles of the current build: browsers must revalidate it, or a new build stays
        # invisible behind a heuristically cached page
        return FileResponse(index, headers={"Cache-Control": "no-cache"})
