"""FastAPI application exposing the backup registry."""

from __future__ import annotations

import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from .db import Database
from .schemas import (
    BackupCreate,
    BackupOut,
    BillOut,
    BillingStatusOut,
    DeleteOut,
    ProjectCreate,
    ProjectOut,
    UsageOut,
)
from . import service


def create_app(db_path: str | None = None) -> FastAPI:
    database = Database(db_path or os.environ.get("BACKUP_DB_PATH", "data/backups.db"))

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        database.initialize()
        # First boot seeds billing from the usage already in the volume;
        # later boots keep the persisted billing start untouched.
        service.ensure_billing_enabled(database)
        yield

    app = FastAPI(title="Deduplicated Backup Registry", lifespan=lifespan)
    app.state.db = database

    @app.exception_handler(service.ServiceError)
    async def service_error_handler(_: Request, exc: service.ServiceError):
        return JSONResponse(status_code=exc.status_code, content=exc.payload())

    @app.get("/healthz")
    def healthz():
        return {"status": "ok"}

    @app.get("/billing/status", response_model=BillingStatusOut)
    def billing_status():
        return service.get_billing_status(database)

    @app.post("/projects", response_model=ProjectOut, status_code=201)
    def create_project(body: ProjectCreate):
        return service.create_project(database, body.project_id, body.quota_bytes)

    @app.post("/backups", response_model=BackupOut, status_code=201)
    def register_backup(body: BackupCreate):
        backup, replay = service.register_backup(database, body)
        return JSONResponse(
            status_code=200 if replay else 201,
            content=backup.model_dump(),
        )

    @app.get("/backups/{backup_id}", response_model=BackupOut)
    def get_backup(backup_id: str):
        return service.get_backup(database, backup_id)

    @app.delete("/backups/{backup_id}", response_model=DeleteOut)
    def delete_backup(backup_id: str):
        return service.delete_backup(database, backup_id)

    @app.get("/projects/{project_id}/usage", response_model=UsageOut)
    def get_usage(project_id: str):
        return service.get_usage(database, project_id)

    @app.get("/projects/{project_id}/bill", response_model=BillOut)
    def get_bill(project_id: str, start: str, end: str):
        return service.get_bill(database, project_id, start, end)

    return app


app = create_app()
