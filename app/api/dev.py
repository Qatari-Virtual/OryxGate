"""Development-only Live Verification Web UI route (GET /dev)."""

from functools import lru_cache
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from fastapi import status as http_status
from fastapi.responses import HTMLResponse

from app.config import Settings, get_settings

_DEV_UI_HTML_PATH = Path(__file__).resolve().parent.parent / "static" / "dev_ui.html"
_ALLOWED_DEV_ENVIRONMENTS = frozenset({"development", "dev", "local", "testing"})

router = APIRouter(tags=["Dev UI"])


@lru_cache(maxsize=1)
def _load_dev_ui_html() -> str:
    return _DEV_UI_HTML_PATH.read_text(encoding="utf-8")


@router.get(
    "/dev",
    response_class=HTMLResponse,
    include_in_schema=False,
    summary="Developer Verification Web UI",
)
async def get_dev_verification_ui(
    settings: Annotated[Settings, Depends(get_settings)],
) -> HTMLResponse:
    """Serve the dev-only verification bench, returning 404 outside dev/testing."""
    env = settings.environment.strip().lower()
    if env not in _ALLOWED_DEV_ENVIRONMENTS and not settings.debug:
        raise HTTPException(
            status_code=http_status.HTTP_404_NOT_FOUND,
            detail="Not Found",
        )
    return HTMLResponse(content=_load_dev_ui_html(), status_code=http_status.HTTP_200_OK)
