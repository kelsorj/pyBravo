"""HTTP routes for looking at recorded runs."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse

from pybravo.runs.compare import compare_runs
from pybravo.runs.dataset import run_dataset
from pybravo.runs.store import RunStore

_MEDIA_TYPES = {".jpg": "image/jpeg", ".json": "application/json", ".jsonl": "application/x-ndjson"}


def build_runs_router(store: Callable[[], RunStore],
                      compare: Callable[[list[dict[str, Any]]], Awaitable[list[dict[str, Any]]]] | None = None) -> APIRouter:
    """Routes under ``/api/runs``.

    ``store`` returns the run store in use. ``compare`` judges pairs of
    pictures (the vision service does this); without it, runs cannot be
    compared.
    """
    router = APIRouter()
    meta = {"tags": ["Runs"]}

    @router.put("/api/runs/{run_id}/reference", summary="Make a run the reference for its workflow", **meta)
    async def set_reference(run_id: str, request: dict[str, Any]) -> dict[str, Any]:
        """Body ``{"reference": true}`` or ``false``. A workflow has one reference per mode; marking a run
        unmarks the others. Only a run that completed can be one."""
        try:
            return await asyncio.to_thread(store().set_reference, run_id, bool(request.get("reference")))
        except KeyError:
            raise _missing(run_id) from None
        except (RuntimeError, ValueError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from None

    @router.get("/api/runs/{run_id}/dataset", summary="A run's pictures with what the software believed", **meta)
    async def run_dataset_manifest(run_id: str) -> dict[str, Any]:
        """Every stored picture of the run with its labels: the step, whether tips were believed on the
        head, what a camera check expected and found, and what the operator chose. The labels are
        beliefs, not verified facts. ``scripts/export_run_dataset.py`` copies the pictures out with them."""
        try:
            return await asyncio.to_thread(run_dataset, store(), run_id)
        except KeyError:
            raise _missing(run_id) from None

    @router.get("/api/runs/{run_id}/compare", summary="Compare a run with a reference run, picture by picture", **meta)
    async def compare_run(run_id: str, reference: str | None = None) -> dict[str, Any]:
        """Each step picture of the run against the picture taken at the same point of the reference.

        ``reference`` names the run to compare with; without it, the reference marked for the run's
        workflow and mode is used. Each picture comes back ``same``, ``different``, ``unclear`` or
        ``unknown``, with the cells of the picture that changed. Pictures differ for reasons that do
        not matter and can look alike when something small does: this is a way to look, not a verdict.
        """
        if compare is None:
            raise HTTPException(status_code=503, detail="Comparing runs needs the vision service")
        try:
            record = await asyncio.to_thread(store().get, run_id)
        except KeyError:
            raise _missing(run_id) from None
        other = reference or await asyncio.to_thread(store().reference_for, record.get("workflow_id"),
                                                     record.get("mode"))
        if not other:
            raise HTTPException(status_code=404, detail="This workflow has no reference run yet")
        if other == run_id:
            raise HTTPException(status_code=400, detail="A run cannot be compared with itself")
        try:
            other_record = await asyncio.to_thread(store().get, other)
            wanted = {"workflow:evidence"}
            run_events = await asyncio.to_thread(store().events, run_id, 0, 200000, wanted)
            reference_events = await asyncio.to_thread(store().events, other, 0, 200000, wanted)
            run_dir, reference_dir = store().run_dir(run_id), store().run_dir(other)
        except KeyError:
            raise _missing(other) from None

        async def read(path) -> bytes:
            return await asyncio.to_thread(path.read_bytes)

        try:
            result = await compare_runs(run_dir, reference_dir, run_events, reference_events, compare, read)
        except Exception as exc:
            raise HTTPException(status_code=503, detail=f"The pictures could not be compared: {exc}") from exc
        notes = []
        if other_record.get("workflow_id") != record.get("workflow_id"):
            notes.append("These are runs of different workflows.")
        if other_record.get("mode") != record.get("mode"):
            notes.append("One of these runs was simulated and the other was not.")
        return {"run_id": run_id, "reference_id": other, "reference_started_at": other_record.get("started_at"),
                "notes": notes, **result}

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
