"""``/`` - hand back the built SPA entry point (it fetches ``/api/config`` on load)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter
from fastapi.responses import FileResponse, HTMLResponse

from foray.api.paths import DIST

router = APIRouter()


@router.get("/", response_class=HTMLResponse)
def index() -> Any:
    # The SPA fetches /api/config on load, so no server-side templating is needed -
    # just hand back the built entry point.
    """Serve the built single-page client (``index.html``), or a short hint if the bundle has not been built."""
    if (DIST / "index.html").is_file():
        # The page names hashed asset files that each deploy replaces, so a browser must revalidate
        # it: without this it may reuse an old copy that points at files which now return 404.
        return FileResponse(DIST / "index.html", headers={"Cache-Control": "no-cache"})
    return HTMLResponse(
        "<h1>Foray Planner</h1><p>Frontend not built. Run "
        "<code>cd frontend &amp;&amp; npm ci &amp;&amp; npm run build</code>.</p>",
        status_code=503,
    )
