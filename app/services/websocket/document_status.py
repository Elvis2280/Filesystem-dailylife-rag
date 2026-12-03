"""WebSocket streaming for document processing status.

Subscribes to Redis pub/sub channel `document_updates:{document_id}`
and relays messages to the WebSocket client until the task completes
or fails.
"""

import json
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime
from uuid import UUID

from sqlalchemy import select, tuple_

from app.core.constant import FileStatus, PIPELINE_STEP_TOTAL
from app.core.database import async_session
from app.core.redis_client import get_async_redis_client
from app.models.document import Document
from app.models.document_event import DocumentEventModel
from app.models.workspace import WorkspaceModel
from app.services.document_status import (
    document_failure_message,
    reconcile_replacement_start_failure,
    resolve_document_status,
)

logger = logging.getLogger("memory_rag.ws.document_status")
TERMINAL_STATUSES = {
    FileStatus.COMPLETED.value,
    FileStatus.FAILED.value,
    FileStatus.CANCELLED.value,
}


def _parse_step_number(step: str | int | None) -> int | None:
    """Convert current and legacy persisted step values to a number."""
    if step is None:
        return None

    try:
        return int(str(step).split("/", 1)[0])
    except (TypeError, ValueError):
        logger.warning("Invalid persisted pipeline step: %r", step)
        return None


def _event_payload(
    event: DocumentEventModel, original_filename: str, workspace_name: str
) -> dict:
    return {
        "event_id": str(event.id),
        "status": event.status,
        "stage": event.stage,
        "step": _parse_step_number(event.step),
        "stepTotal": PIPELINE_STEP_TOTAL,
        "message": event.message,
        "document_id": str(event.document_id),
        "original_filename": original_filename,
        "workspace_name": workspace_name,
        "page_number": event.page_number,
        "total_pages": event.total_pages,
        "timestamp": event.created_at.isoformat(),
    }


async def _get_current_state(document_id: str) -> dict | None:
    """Read the document's latest state from the DB (async).

    Returns the most recent ``document_events`` row ordered by
    ``created_at DESC``, or a fallback dict built from the ``documents``
    table if no history exists yet, or ``None`` if the document itself
    is not found.
    """
    doc_uuid = UUID(document_id)
    async with async_session() as db:
        document_result = await db.execute(
            select(Document, WorkspaceModel.name)
            .join(WorkspaceModel, WorkspaceModel.id == Document.workspace_id)
            .where(Document.id == doc_uuid)
        )
        document_row = document_result.one_or_none()
        if document_row is None:
            return None
        document, workspace_name = document_row

        history_result = await db.execute(
            select(DocumentEventModel)
            .where(DocumentEventModel.document_id == doc_uuid)
            .order_by(
                DocumentEventModel.created_at.desc(), DocumentEventModel.id.desc()
            )
            .limit(1)
        )
        history = history_result.scalar_one_or_none()
        failure = await reconcile_replacement_start_failure(db, document, history)
        if failure is not None:
            await db.commit()
            history = failure
        if document.status == FileStatus.CANCELLING.value:
            cancellation_result = await db.execute(
                select(DocumentEventModel)
                .where(
                    DocumentEventModel.document_id == doc_uuid,
                    DocumentEventModel.status == FileStatus.CANCELLING.value,
                )
                .order_by(
                    DocumentEventModel.created_at.desc(),
                    DocumentEventModel.id.desc(),
                )
                .limit(1)
            )
            history = cancellation_result.scalar_one_or_none() or history
        effective_status, worker_stopped = await resolve_document_status(
            db, document, history
        )
        message = (
            history.message
            if history and history.message
            else "Document is being processed"
        )
        if document.status == FileStatus.CANCELLING.value:
            message = document.last_error or (
                history.message
                if history and history.status == FileStatus.CANCELLING.value
                else "Cancellation cleanup is in progress"
            )
        if effective_status == FileStatus.FAILED.value:
            message = document_failure_message(document, history, worker_stopped)

        if history is not None:
            return {
                **_event_payload(history, document.original_filename, workspace_name),
                "type": "current_state",
                "status": effective_status,
                "message": message,
            }

        # No history yet — fall back to document's current status
        return {
            "type": "current_state",
            "status": effective_status or "",
            "stage": None,
            "step": None,
            "stepTotal": PIPELINE_STEP_TOTAL,
            "message": message,
            "document_id": document_id,
            "original_filename": document.original_filename,
            "workspace_name": workspace_name,
            "page_number": None,
            "total_pages": document.page_count,
            "timestamp": (
                document.created_at.isoformat() if document.created_at else None
            ),
        }


def _event_cursor(event: dict) -> tuple[datetime, UUID] | None:
    if event.get("event_id") is None:
        return None
    return datetime.fromisoformat(event["timestamp"]), UUID(event["event_id"])


async def _events_after(
    document_id: UUID, cursor: tuple[datetime, UUID] | None
) -> list[dict]:
    query = (
        select(DocumentEventModel, Document.original_filename, WorkspaceModel.name)
        .join(Document, Document.id == DocumentEventModel.document_id)
        .join(WorkspaceModel, WorkspaceModel.id == Document.workspace_id)
        .where(DocumentEventModel.document_id == document_id)
    )
    if cursor is not None:
        query = query.where(
            tuple_(DocumentEventModel.created_at, DocumentEventModel.id) > cursor
        )
    query = query.order_by(DocumentEventModel.created_at, DocumentEventModel.id).limit(
        100
    )
    async with async_session() as db:
        return [_event_payload(*row) for row in (await db.execute(query)).all()]


async def stream_document_status(
    document_id: str, send: Callable[[dict], Awaitable[None]]
) -> None:
    redis_async = await get_async_redis_client()
    async with redis_async.pubsub() as pubsub:
        # Subscribe first so a fast retry cannot finish between the snapshot and subscription.
        await pubsub.subscribe(f"document_updates:{document_id}")
        current_state = await _get_current_state(document_id)
        if current_state is None:
            return
        await send(current_state)
        if current_state.get("status") in TERMINAL_STATUSES:
            return

        cursor = _event_cursor(current_state)
        while True:
            message = await pubsub.get_message(
                ignore_subscribe_messages=True, timeout=30.0
            )
            if message is not None and message["type"] != "message":
                continue
            if message is not None:
                data = json.loads(message["data"])
                if data.get("status") == FileStatus.CANCELLED.value:
                    await send(data)
                    return

            # Redis only wakes the stream. The database orders and deduplicates
            # events, including when a notification arrives late or is missed.
            while events := await _events_after(UUID(document_id), cursor):
                for event in events:
                    cursor = _event_cursor(event)
                    if event["status"] in TERMINAL_STATUSES:
                        current_state = await _get_current_state(document_id)
                        if current_state and _event_cursor(current_state) == cursor:
                            if current_state["status"] in TERMINAL_STATUSES:
                                await send(current_state)
                                return
                        continue
                    await send(event)
                if len(events) < 100:
                    break

            if message is None:
                current_state = await _get_current_state(document_id)
                if current_state is None:
                    await send(
                        {
                            "type": "current_state",
                            "status": FileStatus.CANCELLED.value,
                            "document_id": document_id,
                            "message": "Document was removed.",
                        }
                    )
                    return
                # Abandoned jobs can resolve as failed without a new event.
                if (
                    current_state.get("status") in TERMINAL_STATUSES
                    and _event_cursor(current_state) == cursor
                ):
                    await send(current_state)
                    return
                await send({"type": "ping"})
