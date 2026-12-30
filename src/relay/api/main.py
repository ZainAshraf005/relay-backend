from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy import text
from sqlalchemy.orm import Session

from relay.api.routes import auth, dashboard, issues, linear, sync, whatsapp
from relay.api.routes import settings as settings_routes
from relay.config import get_settings
from relay.db.base import Base
from relay.db.session import SessionLocal, engine, get_db
from relay.logging import configure_logging
from relay.services.seed import seed_defaults


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    cfg = get_settings()
    configure_logging(cfg.log_level)
    if cfg.app_env == "development" and cfg.database_url.startswith("sqlite"):
        Base.metadata.create_all(bind=engine)
    if cfg.app_env != "test":
        with SessionLocal() as db:
            seed_defaults(db)
    yield


def create_app() -> FastAPI:
    cfg = get_settings()
    app = FastAPI(
        title="Relay — WhatsApp Issue Collector",
        version="0.1.0",
        lifespan=lifespan,
    )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=cfg.cors_origin_list,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.get("/health", tags=["health"])
    @app.get("/api/health", tags=["health"])
    def health(db: Session = Depends(get_db)) -> dict[str, str]:
        db.execute(text("SELECT 1"))
        return {"status": "ok", "service": "relay-api"}

    app.include_router(auth.router)
    app.include_router(dashboard.router)
    app.include_router(whatsapp.router)
    app.include_router(issues.router)
    app.include_router(settings_routes.router)
    app.include_router(sync.router)
    app.include_router(linear.router)

    return app


app = create_app()
