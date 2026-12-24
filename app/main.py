# app/main.py

from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from app.api.routes import (
    advisory,
    auth,
    dashboard,
    detections,
    escalations,
    farmers,
    fields,
    portal,
    treatments,
    webhooks,
)
from app.core import errors, health, logs
from app.core.config import Settings, settings


async def health_check():
    """The process is up. This says nothing about Postgres or Redis."""
    return {"status": "ok", "version": "0.1.0"}


async def readiness_check():
    """Postgres and Redis answer. Public, so it never says what is wrong."""
    if await health.is_ready():
        return {"status": "ready"}
    return JSONResponse({"status": "not ready"}, status_code=503)


@asynccontextmanager
async def lifespan(app: FastAPI):
    logs.set_up_api()
    errors.start(settings.SENTRY_DSN, settings.ENVIRONMENT)
    yield


def create_app(config: Settings = settings) -> FastAPI:
    # The docs list every route, so they are only there in development.
    docs = {} if config.is_development else {
        "docs_url": None, "redoc_url": None, "openapi_url": None,
    }
    app = FastAPI(
        title="Agri Advisory API",
        description="AI-powered agricultural advisory for Punjab farmers",
        version="0.1.0",
        lifespan=lifespan,
        **docs,
    )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=config.CORS_ORIGINS,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    app.include_router(auth.router,       prefix="/api/v1/auth",       tags=["Auth"])
    app.include_router(farmers.router,    prefix="/api/v1/farmers",    tags=["Farmers"])
    app.include_router(fields.router,     prefix="/api/v1/fields",     tags=["Fields"])
    app.include_router(advisory.router,   prefix="/api/v1/advisory",   tags=["Advisory"])
    app.include_router(detections.router, prefix="/api/v1/detections", tags=["Detections"])
    app.include_router(escalations.router, prefix="/api/v1/escalations", tags=["Escalations"])
    app.include_router(treatments.router, prefix="/api/v1/treatments", tags=["Treatments"])
    app.include_router(portal.router,     prefix="/api/v1/portal",     tags=["Farmer portal"])
    app.include_router(webhooks.router,   prefix="/api/v1/webhooks",   tags=["Webhooks"])
    app.include_router(dashboard.router,  prefix="/api/v1/dashboard",  tags=["Dashboard"])

    app.get("/health")(health_check)
    app.get("/ready")(readiness_check)
    return app


app = create_app()
