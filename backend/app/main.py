"""FastAPI application exposing the connect, chat list, export job and backup endpoints, with optional basic
auth, security headers and static frontend serving.
"""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import time
from pathlib import Path

from fastapi import Body, FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from starlette.status import HTTP_401_UNAUTHORIZED

from .abacus_client import AbacusService
from .config import get_settings
from .database import Database
from .exporters import create_backup_zip
from .local_settings import (
    has_supported_conversation_scope,
    merge_scope_summaries,
    read_conversation_scopes,
    summary_to_query_scopes,
    write_conversation_scopes,
)
from .models import (
    APP_NAME,
    APP_VERSION,
    BackupListResponse,
    ChatItem,
    ChatListResponse,
    ConnectRequest,
    ConnectionResult,
    ConversationScopes,
    ExportRequest,
    ExportStartResponse,
    StatusResponse,
)
from .security import (
    basic_auth_matches,
    delete_stored_api_key,
    get_api_key_from_env,
    get_api_key_from_file,
    has_stored_api_key,
    safe_error,
    store_api_key_locally,
)
from .utils import ensure_dir


settings = get_settings()
db = Database(settings.db_path)
abacus_service = AbacusService()


logger = logging.getLogger("app")

# Interactive API docs are off: with basic auth disabled they would expose the
# full API surface to anyone who reaches the port.
app = FastAPI(title=APP_NAME, docs_url=None, redoc_url=None, openapi_url=None)
job_manager = None

# Process start reference for uptime reporting on the health endpoint.
_START_TIME = time.monotonic()
# Optional build metadata; never invented — only surfaced if provided by the env.
_APP_COMMIT = os.getenv("APP_COMMIT") or os.getenv("GIT_COMMIT") or None
# Public allow-list: paths that must stay reachable without basic auth
# (HomeLAB_UX health polling, container HEALTHCHECK).
_PUBLIC_PATHS = frozenset({"/api/health"})

# Second line of defence for the self-served React bundle and for anything the
# HTML exporter renders. Everything is same-origin, so 'self' is sufficient;
# 'unsafe-inline' for styles is required by React's inline style attributes.
_CONTENT_SECURITY_POLICY = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; "
    "font-src 'self' data:; "
    "connect-src 'self'; "
    "object-src 'none'; "
    "base-uri 'self'; "
    "form-action 'self'; "
    "frame-ancestors 'none'"
)


@app.middleware("http")
async def optional_basic_auth(request: Request, call_next):
    if settings.basic_auth_enabled and request.url.path not in _PUBLIC_PATHS:
        if not basic_auth_matches(
            request.headers.get("authorization"),
            settings.basic_auth_user or "",
            settings.basic_auth_password or "",
        ):
            return Response(
                status_code=HTTP_401_UNAUTHORIZED,
                headers={"WWW-Authenticate": "Basic"},
                content="Authentication required",
            )
    return await call_next(request)


# Registered after the auth middleware, therefore the outer layer: the headers
# are also set on 401 responses produced above.
@app.middleware("http")
async def security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    response.headers.setdefault("Content-Security-Policy", _CONTENT_SECURITY_POLICY)
    return response


def _check_auth_config() -> None:
    """Fail loudly on half-configured basic auth instead of silently staying open."""
    user_set = bool(settings.basic_auth_user)
    password_set = bool(settings.basic_auth_password)
    if user_set != password_set:
        missing = "APP_BASIC_AUTH_PASSWORD" if user_set else "APP_BASIC_AUTH_USER"
        raise RuntimeError(
            f"Basic auth is only half configured: {missing} is empty. "
            "Set APP_BASIC_AUTH_USER and APP_BASIC_AUTH_PASSWORD together, "
            "or leave both empty to run without authentication."
        )
    if settings.basic_auth_enabled:
        logger.info("Basic auth ACTIVE (public paths: %s).", ", ".join(sorted(_PUBLIC_PATHS)))
    else:
        logger.warning(
            "Basic auth DISABLED - the API is open, including chat backup downloads. "
            "Keep the port bound to 127.0.0.1 or set APP_BASIC_AUTH_USER/APP_BASIC_AUTH_PASSWORD."
        )


@app.on_event("startup")
async def startup() -> None:
    global job_manager
    _check_auth_config()
    ensure_dir(settings.data_dir)
    ensure_dir(settings.backups_dir)
    ensure_dir(settings.secrets_dir)
    ensure_dir(settings.settings_dir)
    db.init()
    from .jobs import JobManager

    job_manager = JobManager(db, settings.data_dir, abacus_service)
    job_manager.startup()


_STATUS_RANK = {"ok": 0, "degraded": 1, "down": 2}


async def _check_database() -> dict[str, object]:
    """Mandatory dependency: local SQLite store. Timeout-guarded, never blocks."""
    start = time.monotonic()
    status = "ok"
    try:
        await asyncio.wait_for(asyncio.to_thread(db.ping), timeout=2.0)
    except Exception:
        status = "down"
    return {
        "name": "database",
        "status": status,
        "latency_ms": round((time.monotonic() - start) * 1000, 1),
    }


@app.get("/api/health")
async def health() -> JSONResponse:
    checks = await asyncio.gather(_check_database())
    overall = "ok"
    for check in checks:
        if _STATUS_RANK[check["status"]] > _STATUS_RANK[overall]:
            overall = check["status"]
    body: dict[str, object] = {
        "status": overall,
        "version": APP_VERSION,
        "uptime_s": int(time.monotonic() - _START_TIME),
        "checks": list(checks),
    }
    if _APP_COMMIT:
        body["commit"] = _APP_COMMIT
    return JSONResponse(
        status_code=503 if overall == "down" else 200,
        content=body,
        headers={"Cache-Control": "no-store"},
    )


@app.post("/api/connect", response_model=ConnectionResult)
async def connect(payload: ConnectRequest | None = Body(default=None)) -> ConnectionResult:
    payload = payload or ConnectRequest()
    api_key = payload.api_key.strip() if payload.api_key else None
    if api_key and not settings.allow_ui_api_key:
        raise HTTPException(status_code=403, detail="UI API key entry is disabled.")
    if payload.remember_locally and not api_key:
        raise HTTPException(status_code=400, detail="remember_locally can only be used together with a UI API key.")
    if payload.remember_locally and not settings.allow_persistent_api_key:
        raise HTTPException(status_code=403, detail="Persistent API key storage is disabled.")
    try:
        result = abacus_service.connect_with_fallback(
            api_key=api_key,
            fallback_api_key=get_api_key_from_file(settings.api_key_file),
            fallback_source="stored",
        )
        if api_key and payload.remember_locally:
            store_api_key_locally(api_key, settings.api_key_file)
            result.persisted = True
        return result
    except Exception as exc:
        raise HTTPException(status_code=400, detail=safe_error(exc)) from exc


@app.get("/api/status", response_model=StatusResponse)
async def status() -> StatusResponse:
    _try_connect_silently()
    stored_scopes = read_conversation_scopes(settings.conversation_scopes_file).model_dump(mode="json")
    merged_scopes = merge_scope_summaries(settings.conversation_scope_summary, stored_scopes)
    if abacus_service.connected and not has_supported_conversation_scope(merged_scopes):
        try:
            abacus_service.discover_conversation_scopes()
            merged_scopes = merge_scope_summaries(merged_scopes, abacus_service.discovered_conversation_scope_summary())
        except Exception as exc:
            logger.warning("Conversation scope discovery failed: %s", safe_error(exc))
    return StatusResponse(
        has_env_api_key=bool(get_api_key_from_env()),
        has_stored_api_key=has_stored_api_key(settings.api_key_file),
        allow_persistent_api_key=settings.allow_persistent_api_key,
        connected=abacus_service.connected,
        deployment_ids=settings.deployment_ids,
        conversation_scopes=merged_scopes,
        stored_conversation_scopes=stored_scopes,
        data_dir=str(settings.data_dir),
    )


@app.delete("/api/api-key")
async def forget_stored_api_key() -> dict[str, bool]:
    deleted = delete_stored_api_key(settings.api_key_file)
    return {"deleted": deleted}


@app.get("/api/conversation-scopes", response_model=ConversationScopes)
async def get_conversation_scopes() -> ConversationScopes:
    return read_conversation_scopes(settings.conversation_scopes_file)


@app.put("/api/conversation-scopes", response_model=ConversationScopes)
async def put_conversation_scopes(scopes: ConversationScopes) -> ConversationScopes:
    return write_conversation_scopes(settings.conversation_scopes_file, scopes)


@app.get("/api/chats", response_model=ChatListResponse)
async def list_chats(
    include_ai_chat: bool = Query(True),
    include_deployments: bool = Query(True),
    refresh: bool = Query(False),
) -> ChatListResponse:
    cached = [] if refresh else db.get_cached_chats()
    if cached:
        items = [ChatItem(**item) for item in cached]
        items = _filter_items(items, include_ai_chat, include_deployments)
        return ChatListResponse(items=items, counts=_counts(items), warnings=["Loaded from local cache."])

    _ensure_connected()
    try:
        items = abacus_service.list_all_chats(
            include_ai_chat=include_ai_chat,
            include_deployments=include_deployments,
            deployment_ids=settings.deployment_ids or None,
            conversation_scopes=_conversation_query_scopes(),
        )
        db.replace_cached_chats([item.model_dump(mode="json") for item in items])
        return ChatListResponse(items=items, counts=_counts(items), warnings=abacus_service.last_warnings)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=safe_error(exc)) from exc


@app.post("/api/export", response_model=ExportStartResponse)
async def start_export(request: ExportRequest) -> ExportStartResponse:
    if request.mode == "selected" and not request.chat_ids:
        raise HTTPException(status_code=400, detail="For mode=selected, chat_ids must be provided.")
    if not request.formats:
        raise HTTPException(status_code=400, detail="Select at least one export format.")
    _ensure_connected()
    manager = _job_manager()
    job_id = await manager.start_export(request)
    return ExportStartResponse(job_id=job_id)


@app.get("/api/jobs/{job_id}")
async def get_job(job_id: str):
    job = _job_manager().get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found.")
    return job


@app.post("/api/jobs/{job_id}/cancel")
async def cancel_job(job_id: str) -> dict[str, bool]:
    cancelled = _job_manager().cancel_job(job_id)
    if not cancelled:
        raise HTTPException(status_code=404, detail="Job not found.")
    return {"cancelled": True}


@app.get("/api/backups", response_model=BackupListResponse)
async def list_backups() -> BackupListResponse:
    return BackupListResponse(items=db.list_backups())


@app.get("/api/backups/{backup_id}/manifest")
async def get_manifest(backup_id: str):
    backup = _backup_or_404(backup_id)
    manifest_path = Path(backup["path"]) / "manifest.json"
    if manifest_path.exists():
        return JSONResponse(content=_read_json_file(manifest_path))
    return JSONResponse(content=backup["manifest"])


@app.get("/api/backups/{backup_id}/download")
async def download_backup(backup_id: str):
    backup = _backup_or_404(backup_id)
    backup_path = _safe_backup_path(backup["path"])
    zip_path = Path(backup.get("zip_path") or backup_path / "backup.zip")
    if not zip_path.exists():
        zip_path = create_backup_zip(backup_path)
        db.update_backup_zip(backup_id, str(zip_path))
    return FileResponse(
        zip_path,
        media_type="application/zip",
        filename=f"{backup_id}.zip",
    )


@app.delete("/api/backups/{backup_id}")
async def delete_backup(backup_id: str, confirm: bool = Query(False)) -> dict[str, bool]:
    if not confirm:
        raise HTTPException(status_code=400, detail="Delete requires ?confirm=true.")
    backup = _backup_or_404(backup_id)
    backup_path = _safe_backup_path(backup["path"])
    if backup_path.exists():
        shutil.rmtree(backup_path)
    db.delete_backup_record(backup_id)
    return {"deleted": True}


def _ensure_connected() -> None:
    if abacus_service.connected:
        return
    try:
        abacus_service.connect_with_fallback(
            None,
            fallback_api_key=get_api_key_from_file(settings.api_key_file),
            fallback_source="stored",
        )
    except Exception as exc:
        raise HTTPException(status_code=400, detail=safe_error(exc)) from exc


def _try_connect_silently() -> None:
    if abacus_service.connected:
        return
    if not get_api_key_from_env() and not has_stored_api_key(settings.api_key_file):
        return
    try:
        abacus_service.connect_with_fallback(
            None,
            fallback_api_key=get_api_key_from_file(settings.api_key_file),
            fallback_source="stored",
        )
    except Exception as exc:
        logger.warning("Silent reconnect with the configured API key failed: %s", safe_error(exc))
        return


def _conversation_scope_summary() -> dict[str, list[str]]:
    stored = read_conversation_scopes(settings.conversation_scopes_file).model_dump(mode="json")
    return merge_scope_summaries(settings.conversation_scope_summary, stored)


def _conversation_query_scopes() -> list[dict[str, str]]:
    return summary_to_query_scopes(_conversation_scope_summary())


def _job_manager():
    if job_manager is None:
        raise HTTPException(status_code=503, detail="Job manager is not ready yet.")
    return job_manager


def _counts(items: list[ChatItem]) -> dict[str, int]:
    ai = sum(1 for item in items if item.type == "ai_chat")
    deployments = sum(1 for item in items if item.type == "deployment_conversation")
    return {"ai_chat": ai, "deployment_conversation": deployments, "total": len(items)}


def _filter_items(items: list[ChatItem], include_ai_chat: bool, include_deployments: bool) -> list[ChatItem]:
    return [
        item
        for item in items
        if (include_ai_chat and item.type == "ai_chat")
        or (include_deployments and item.type == "deployment_conversation")
    ]


def _backup_or_404(backup_id: str) -> dict:
    backup = db.get_backup(backup_id)
    if not backup:
        raise HTTPException(status_code=404, detail="Backup not found.")
    _safe_backup_path(backup["path"])
    return backup


def _safe_backup_path(path: str | Path) -> Path:
    candidate = Path(path).resolve()
    root = settings.backups_dir.resolve()
    try:
        candidate.relative_to(root)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid backup path.") from exc
    return candidate


def _read_json_file(path: Path) -> dict:
    import json

    with path.open("r", encoding="utf-8") as handle:
        return json.load(handle)


if settings.static_dir.exists():
    assets_dir = settings.static_dir / "assets"
    if assets_dir.exists():
        from fastapi.staticfiles import StaticFiles

        app.mount("/assets", StaticFiles(directory=assets_dir), name="assets")

    @app.get("/{full_path:path}", include_in_schema=False)
    async def serve_frontend(full_path: str):
        requested = (settings.static_dir / full_path).resolve()
        static_root = settings.static_dir.resolve()
        if requested.exists() and requested.is_file():
            try:
                requested.relative_to(static_root)
            except ValueError:
                raise HTTPException(status_code=404, detail="Not found")
            return FileResponse(requested)
        return FileResponse(settings.static_dir / "index.html")
