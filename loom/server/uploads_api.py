"""Browser uploads and file previews (competitive gap, Nov 2026).

Streaming raw-body uploads (no multipart dependency), a per-session file list,
download and a JSON preview for the viewers (table/VCF/structure/FASTA/text).

The implementation lives in `loom.server.uploads` and `loom.server.preview`;
this module only defines the HTTP surface and maps `UploadError` to a status.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict

from loom.core.config import LoomConfig
from loom.server.preview import preview_file
from loom.server.store import SessionStore
from loom.server.uploads import (
    UploadError,
    complete_upload,
    delete_upload,
    list_uploads,
    promote_uploads,
    receive_chunk,
    receive_upload,
    resolve_upload,
    upload_status,
)

__all__ = ["build_uploads_router"]


def _http_error(exc: UploadError) -> HTTPException:
    return HTTPException(status_code=exc.status, detail=str(exc))


class PromoteUploadsRequest(BaseModel):
    """Body of POST /uploads/promote: which uploads become the session input."""

    model_config = ConfigDict(extra="forbid")

    names: list[str] | None = None
    subdir: str | None = None


def build_uploads_router(
    config: LoomConfig,
    store: SessionStore,
    verify: Any,
) -> APIRouter:
    """Upload/preview routes, mounted behind the shared auth dependency."""
    router = APIRouter(tags=["uploads"], dependencies=[Depends(verify)])

    def _session_or_404(session_id: str) -> dict:
        session = store.get_session(session_id)
        if session is None:
            raise HTTPException(status_code=404, detail=f"unknown session: {session_id}")
        return session

    @router.post("/uploads")
    async def upload(
        request: Request,
        session_id: str = Query(...),
        name: str = Query(...),
        replace: bool = Query(False),
    ) -> dict[str, Any]:
        _session_or_404(session_id)
        try:
            payload = await receive_upload(
                config,
                session_id=session_id,
                name=name,
                stream=request.stream(),
                content_length=request.headers.get("content-length"),
                replace=replace or request.headers.get("x-loom-replace") == "1",
            )
        except UploadError as exc:
            raise _http_error(exc) from exc
        store.add_audit(
            config.actor,
            "upload.write",
            session_id,
            f"name={payload['name']} size={payload['size']} sha256={payload['sha256']}",
        )
        return payload

    @router.get("/uploads/status")
    def status(session_id: str = Query(...), name: str = Query(...)) -> dict[str, Any]:
        """Where an interrupted upload stands: the offset to resume from."""
        _session_or_404(session_id)
        try:
            return upload_status(config, session_id=session_id, name=name)
        except UploadError as exc:
            raise _http_error(exc) from exc

    @router.post("/uploads/chunk")
    async def chunk(
        request: Request,
        session_id: str = Query(...),
        name: str = Query(...),
        offset: int = Query(..., ge=0),
        total: int | None = Query(default=None, ge=0),
    ) -> dict[str, Any]:
        """Append one chunk at the offset the client read from /uploads/status."""
        _session_or_404(session_id)
        try:
            return await receive_chunk(
                config,
                session_id=session_id,
                name=name,
                offset=offset,
                stream=request.stream(),
                total=total,
            )
        except UploadError as exc:
            raise _http_error(exc) from exc

    @router.post("/uploads/complete")
    def complete(
        session_id: str = Query(...),
        name: str = Query(...),
        sha256: str | None = Query(default=None),
        total: int | None = Query(default=None, ge=0),
        replace: bool = Query(False),
    ) -> dict[str, Any]:
        """Finish a chunked upload: verify the digest and rename it into place."""
        _session_or_404(session_id)
        try:
            payload = complete_upload(
                config,
                session_id=session_id,
                name=name,
                sha256=sha256,
                total=total,
                replace=replace,
            )
        except UploadError as exc:
            raise _http_error(exc) from exc
        store.add_audit(
            config.actor,
            "upload.write",
            session_id,
            f"name={payload['name']} size={payload['size']} sha256={payload['sha256']}",
        )
        return payload

    @router.post("/uploads/promote")
    def promote(
        session_id: str = Query(...),
        body: PromoteUploadsRequest | None = None,
    ) -> dict[str, Any]:
        """Make the session's uploads its input directory (data_dir).

        The data directory is created inside the session's own upload folder, so
        it needs no LOOM_DATA_ROOTS entry: it is an app-owned path, contained by
        the same realpath check every upload goes through. Only a session that
        has not started yet can be pointed at new data.
        """
        session = _session_or_404(session_id)
        if str(session.get("status") or "") != "pending":
            raise HTTPException(
                status_code=409,
                detail="the data directory can only be set before the session starts",
            )
        try:
            result = promote_uploads(
                config,
                session_id=session_id,
                names=(body.names if body else None),
                subdir=(body.subdir if body else None),
            )
        except UploadError as exc:
            raise _http_error(exc) from exc
        store.set_data_dir(session_id, result["data_dir"])
        store.add_audit(
            config.actor,
            "upload.promote",
            session_id,
            f"data_dir={result['data_dir']} files={result['files']}",
        )
        return result

    @router.get("/uploads")
    def uploads(session_id: str = Query(...)) -> dict[str, Any]:
        _session_or_404(session_id)
        try:
            return list_uploads(config, session_id=session_id)
        except UploadError as exc:
            raise _http_error(exc) from exc

    @router.get("/uploads/{session_id}/{name}")
    def download(session_id: str, name: str) -> FileResponse:
        _session_or_404(session_id)
        try:
            path = resolve_upload(config, session_id=session_id, name=name)
        except UploadError as exc:
            raise _http_error(exc) from exc
        return FileResponse(path, media_type="application/octet-stream", filename=path.name)

    @router.delete("/uploads")
    def remove(session_id: str = Query(...), name: str = Query(...)) -> dict[str, Any]:
        _session_or_404(session_id)
        try:
            result = delete_upload(config, session_id=session_id, name=name)
        except UploadError as exc:
            raise _http_error(exc) from exc
        store.add_audit(config.actor, "upload.delete", session_id, f"name={result['deleted']}")
        return result

    @router.get("/uploads/{session_id}/{name}/preview")
    def preview(
        session_id: str, name: str, limit: int = Query(default=200, ge=1, le=500)
    ) -> dict[str, Any]:
        _session_or_404(session_id)
        try:
            return preview_file(config, session_id=session_id, name=name, limit=limit)
        except UploadError as exc:
            raise _http_error(exc) from exc

    return router
