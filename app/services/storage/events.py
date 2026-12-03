from __future__ import annotations

import logging
import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.constant import FilePipelineStage, FileStatus
from app.core.redis_client import redis_client
from app.models.document import Document
from app.models.document_event import DocumentEventModel

logger = logging.getLogger("memory_rag.document_events")


class DocumentCancellationRequested(RuntimeError):
    """A worker reached a checkpoint after the document was cancelled."""


def require_active_document(db_session: Session, document_id: uuid.UUID) -> None:
    """Serialize an artifact checkpoint with the cancellation transition."""
    with db_session.no_autoflush:
        status = db_session.scalar(
            select(Document.status).where(Document.id == document_id).with_for_update()
        )
    if status is None or status == FileStatus.CANCELLING.value:
        raise DocumentCancellationRequested(str(document_id))


def notify_document_events(document_id: uuid.UUID | str) -> None:
    """Wake live readers after a transaction has committed its timeline events."""
    try:
        redis_client.publish(f"document_updates:{document_id}", "{}")
    except Exception:
        logger.warning(
            "Could not notify timeline readers for %s", document_id, exc_info=True
        )


def commit_document_events(db_session: Session, document_id: uuid.UUID | str) -> None:
    db_session.commit()
    notify_document_events(document_id)


def elapsed_label(seconds: float) -> str:
    if seconds < 60:
        return f"{seconds:.1f}s"
    minutes, remainder = divmod(int(seconds), 60)
    return f"{minutes}m {remainder:02d}s"


def add_document_event(
    db_session: Session,
    *,
    document_id: uuid.UUID | str,
    workspace_id: uuid.UUID | str,
    status: str,
    stage: FilePipelineStage | str | None = None,
    step: str | None = None,
    message: str | None = None,
    page_number: int | None = None,
    total_pages: int | None = None,
    document_split_id: uuid.UUID | str | None = None,
    translation_id: uuid.UUID | str | None = None,
) -> DocumentEventModel:
    event = DocumentEventModel(
        document_id=document_id,
        workspace_id=workspace_id,
        document_split_id=document_split_id,
        translation_id=translation_id,
        status=status,
        stage=stage.value if isinstance(stage, FilePipelineStage) else stage,
        step=step,
        message=message,
        page_number=page_number,
        total_pages=total_pages,
    )
    db_session.add(event)
    return event
