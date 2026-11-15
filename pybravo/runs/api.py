"""HTTP routes for looking at recorded runs."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse

from pybravo.runs.store import RunStore

_MEDIA_TYPES = {".jpg": "image/jpeg", ".json": "application/json", ".jsonl": "application/x-ndjson"}


def build_runs_router(store: Callable[[], RunStore]) -> APIRouter:
    """Routes under ``/api/runs``. ``store`` returns the run store in use."""
    router = APIRouter()
    meta = {"tags": ["Runs"]}

    def _missing(run_id: str) -> HTTPException:
        return HTTPException(status_code=404, detail=f"No run {run_id}")

    @router.get("/api/runs", summary="List recorded runs", **meta)
    async def list_runs(limit: int = 50) -> dict[str, Any]:
        """Runs, newest first, each with what it was, when, how it ended and how much was recorded."""
        runs = await asyncio.to_thread(store().list, max(1, min(int(limit), 500)))
        return {"runs": runs, "root": str(store().root)}

    @router.get("/api/runs/{run_id}", summary="Get one run's record", **meta)
    async def get_run(run_id: str) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(store().get, run_id)
        except KeyError:
            raise _missing(run_id) from None

    @router.get("/api/runs/{run_id}/events", summary="Get a run's events", **meta)
    async def run_events(run_id: str, after: int = 0, limit: int = 5000, types: str = "") -> dict[str, Any]:
        """Events in order. ``after`` skips up to a sequence number; ``types`` is a comma-separated filter."""
        wanted = {name.strip() for name in types.split(",") if name.strip()} or None
        try:
            events = await asyncio.to_thread(store().events, run_id, max(0, int(after)),
                                             max(1, min(int(limit), 50000)), wanted)
        except KeyError:
            raise _missing(run_id) from None
        return {"run_id": run_id, "events": events}

    @router.get("/api/runs/{run_id}/files/{name:path}", summary="Get a picture or clip index from a run", **meta)
    async def run_file(run_id: str, name: str) -> FileResponse:
        try:
            path = store().file(run_id, name)
        except ValueError:
            raise HTTPException(status_code=400, detail="Not a run file") from None
        except KeyError:
            raise HTTPException(status_code=404, detail=f"Run {run_id} has no file {name}") from None
        media_type = _MEDIA_TYPES.get(path.suffix.lower(), "application/octet-stream")
        # A stored file never changes, so a page may keep it.
        return FileResponse(path, media_type=media_type, headers={
            "Cache-Control": "private, max-age=86400, immutable", "X-Content-Type-Options": "nosniff",
        })

    @router.delete("/api/runs/{run_id}", summary="Delete a run and its pictures", **meta)
    async def delete_run(run_id: str) -> dict[str, Any]:
        """Removes the run's folder. This cannot be undone. A run still going is refused."""
        try:
            await asyncio.to_thread(store().delete, run_id)
        except KeyError:
            raise _missing(run_id) from None
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from None
        return {"ok": True, "deleted": run_id}

    return router
