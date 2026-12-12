from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from app.api.routes import router as api_router
from app.core.config import settings
from app.core.lifecycle import AppContext
from app.core.logger import get_logger
from app.web.routes import router as web_router

logger = get_logger(__name__)

context = AppContext()


@asynccontextmanager
async def lifespan(app: FastAPI):
    await context.startup()
    app.state.context = context

    try:
        yield
    finally:
        await context.shutdown()


# The ASGI app is always created so ``uvicorn app.main:app`` works for every
# identity mode (local UI, bridge-only, or both). In bridge-only mode the
# background worker still needs to run, and the Docker/serve entrypoints still
# expect an importable ``app``. Previously this module called
# ``asyncio.run(...)`` at import time in bridge mode, which blocked forever and
# never defined ``app``.
app = FastAPI(title="Persona Chat", lifespan=lifespan)

if settings.identity_mode in ("local", "both"):
    assets_dir = Path(__file__).resolve().parent.parent / "ui" / "assets"
    app.mount("/assets", StaticFiles(directory=assets_dir), name="assets")
    app.include_router(web_router)
    app.include_router(api_router, prefix="/api")
else:
    logger.info("Running in bridge-only mode: local UI routes are disabled")
