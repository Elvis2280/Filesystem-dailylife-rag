"""Synchronous Garage persistence helpers used by Celery workers."""

from __future__ import annotations

import logging
import shutil
import subprocess
import tempfile
import uuid
from collections.abc import Callable
from pathlib import Path
from time import perf_counter

import fitz
from PIL import Image
from sqlalchemy import and_, or_, select, update
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.constant import ALLOWED_IMAGE_EXTENSIONS, FilePipelineStage
from app.models.document import Document
from app.models.document_event import DocumentEventModel
from app.models.document_split import DocumentSplitModel
from app.models.translation import TranslationModel
from app.services.ocr.utils import build_libreoffice_command
from app.services.storage.events import (
    DocumentCancellationRequested,
    commit_document_events,
    elapsed_label,
    require_active_document,
)
from app.services.storage.file_metadata import (
    converted_document_key,
    ocr_object_key,
    pipeline_temp_dir,
    sha256_file,
    split_object_key,
)
from app.services.storage.object_storage import (
    delete_object,
    download_file,
    object_exists,
    put_file,
    put_text,
)

logger = logging.getLogger("memory_rag.document_sync")


def _is_pdf(mime_type: str) -> bool:
    return mime_type == "application/pdf"


def _root_document_id(document: Document) -> uuid.UUID:
    return document.parent_document_id or document.id


def _document_splits_query(document_id: str):
    return (
        select(DocumentSplitModel)
        .join(Document, Document.id == DocumentSplitModel.document_id)
        .where(
            or_(
                DocumentSplitModel.document_id == document_id,
                and_(
                    Document.parent_document_id == document_id,
                    Document.file_role == "converted_pdf",
                ),
            )
        )
        .order_by(DocumentSplitModel.page_number)
    )


def _find_processing_document(document_id: str, db_session: Session) -> Document:
    document = db_session.execute(
        select(Document).where(Document.id == uuid.UUID(document_id))
    ).scalar_one_or_none()
    if not document:
        raise ValueError(f"Document with ID {document_id} not found in database.")
    if document.file_role == "converted_pdf":
        return document
    child = db_session.execute(
        select(Document).where(
            Document.parent_document_id == document.id,
            Document.file_role == "converted_pdf",
        )
    ).scalar_one_or_none()
    return child or document


def _count_pdf_pages(path: Path) -> int:
    pdf = fitz.open(str(path))
    try:
        return pdf.page_count
    finally:
        pdf.close()


def convert_to_pdf(document_id: str, db_session: Session) -> Document:
    started_at = perf_counter()
    document = db_session.execute(
        select(Document).where(Document.id == uuid.UUID(document_id))
    ).scalar_one_or_none()
    if not document:
        raise ValueError(f"Document with ID {document_id} not found in database.")
    if document.file_role != "original":
        raise ValueError("Only original documents can be converted to PDF.")
    if _is_pdf(document.mime_type):
        return document

    existing = db_session.execute(
        select(Document).where(
            Document.parent_document_id == document.id,
            Document.file_role == "converted_pdf",
        )
    ).scalar_one_or_none()
    if existing and object_exists(existing.storage_key):
        return existing

    converted_id = existing.id if existing else uuid.uuid4()
    object_key = converted_document_key(
        document.workspace_id,
        document.id,
        converted_id,
    )
    Path(settings.TEMP_PATH).mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(
        prefix=f"convert-{document.id}-",
        dir=settings.TEMP_PATH,
    ) as temp_dir:
        output_dir = Path(temp_dir)
        input_path = output_dir / document.stored_filename
        download_file(document.storage_key, input_path)
        process = subprocess.run(
            build_libreoffice_command(str(input_path), str(output_dir)),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
        if process.returncode != 0:
            raise RuntimeError(
                f"LibreOffice conversion failed with return code {process.returncode}. "
                f"stderr: {process.stderr.decode().strip()}"
            )

        expected_pdf = output_dir / input_path.with_suffix(".pdf").name
        if not expected_pdf.exists():
            raise RuntimeError(
                f"Expected converted PDF was not generated. "
                f"stderr: {process.stderr.decode().strip()}"
            )
        converted_size = expected_pdf.stat().st_size
        converted_checksum = sha256_file(expected_pdf)
        converted_pages = _count_pdf_pages(expected_pdf)
        put_file(expected_pdf, object_key, "application/pdf")

    converted = existing or Document(
        id=converted_id,
        workspace_id=document.workspace_id,
        parent_document_id=document.id,
        file_role="converted_pdf",
        original_filename=f"{Path(document.original_filename).stem}.pdf",
        stored_filename=f"{converted_id}.pdf",
        storage_key=object_key,
        storage_area="workspace",
        mime_type="application/pdf",
        file_extension="pdf",
    )
    converted.storage_key = object_key
    converted.size = converted_size
    converted.checksum_sha256 = converted_checksum
    converted.page_count = converted_pages
    converted.status = "completed"
    converted.last_error = None
    document.page_count = converted_pages
    db_session.add(converted)
    db_session.add(
        DocumentEventModel(
            document_id=document.id,
            workspace_id=document.workspace_id,
            status="file_conversion_finished",
            stage=FilePipelineStage.PDF_CONVERSION.value,
            step=FilePipelineStage.PDF_CONVERSION.step,
            message=(
                f"PDF converted and saved · {converted_pages:,} pages "
                f"in {elapsed_label(perf_counter() - started_at)}"
            ),
            total_pages=converted_pages,
        )
    )
    try:
        require_active_document(db_session, document.id)
        commit_document_events(db_session, document.id)
        db_session.refresh(converted)
    except Exception:
        db_session.rollback()
        delete_object(object_key)
        raise
    return converted


def convert_to_images(
    document_id: str,
    db_session: Session,
    *,
    on_render: Callable[[int, int], None] | None = None,
) -> list[DocumentSplitModel]:
    source = _find_processing_document(document_id, db_session)
    if not _is_pdf(source.mime_type):
        raise ValueError(f"Document {document_id} does not resolve to a PDF.")
    root_document_id = _root_document_id(source)
    Path(settings.TEMP_PATH).mkdir(parents=True, exist_ok=True)
    splits: list[DocumentSplitModel] = []
    with tempfile.TemporaryDirectory(
        prefix=f"split-{root_document_id}-",
        dir=settings.TEMP_PATH,
    ) as temp_dir:
        pdf_path = Path(temp_dir) / source.stored_filename
        download_file(source.storage_key, pdf_path)
        pdf_doc = fitz.open(str(pdf_path))
        try:
            for page_index in range(pdf_doc.page_count):
                page_number = page_index + 1
                existing = db_session.execute(
                    select(DocumentSplitModel).where(
                        DocumentSplitModel.document_id == source.id,
                        DocumentSplitModel.page_number == page_number,
                    )
                ).scalar_one_or_none()
                if existing and object_exists(existing.storage_key):
                    splits.append(existing)
                    continue

                if on_render is not None:
                    on_render(page_number, pdf_doc.page_count)
                started_at = perf_counter()
                object_key = split_object_key(
                    source.workspace_id,
                    root_document_id,
                    source.id,
                    page_number,
                )
                image_path = Path(temp_dir) / f"page-{page_number:04d}.png"
                pixmap = pdf_doc[page_index].get_pixmap(dpi=200)
                with Image.frombytes(
                    "RGB", (pixmap.width, pixmap.height), pixmap.samples
                ) as image:
                    image.save(image_path, format="PNG")
                put_file(image_path, object_key, "image/png")
                require_active_document(db_session, root_document_id)
                split = existing or DocumentSplitModel(
                    id=uuid.uuid4(),
                    workspace_id=source.workspace_id,
                    document_id=source.id,
                    page_number=page_number,
                    filename=image_path.name,
                    storage_key=object_key,
                    file_type="image/png",
                    size=image_path.stat().st_size,
                )
                split.filename = image_path.name
                split.storage_key = object_key
                split.file_type = "image/png"
                split.size = image_path.stat().st_size
                split.status = "image_ready"
                split.attempt_count = (split.attempt_count or 0) + 1
                split.last_error = None
                db_session.add(split)
                db_session.flush()
                db_session.add(
                    DocumentEventModel(
                        document_id=root_document_id,
                        workspace_id=source.workspace_id,
                        document_split_id=split.id,
                        status="image_ready",
                        stage=FilePipelineStage.IMAGE_CONVERSION.value,
                        step=FilePipelineStage.IMAGE_CONVERSION.step,
                        message=(
                            f"Page {page_number} of {pdf_doc.page_count} · "
                            f"Rendered {pixmap.width}×{pixmap.height} image "
                            f"in {elapsed_label(perf_counter() - started_at)}"
                        ),
                        page_number=page_number,
                        total_pages=pdf_doc.page_count,
                    )
                )
                splits.append(split)
                commit_document_events(db_session, root_document_id)
            for split in splits:
                db_session.refresh(split)
        except DocumentCancellationRequested:
            db_session.rollback()
            raise
        except Exception as exc:
            db_session.rollback()
            raise RuntimeError(
                f"Failed to convert PDF to images for document {document_id}: {exc}"
            ) from exc
        finally:
            pdf_doc.close()
    return splits


def _ensure_image_split(document: Document, db_session: Session) -> DocumentSplitModel:
    existing = db_session.execute(
        select(DocumentSplitModel).where(
            DocumentSplitModel.document_id == document.id,
            DocumentSplitModel.page_number == 1,
        )
    ).scalar_one_or_none()
    if existing:
        return existing
    split = DocumentSplitModel(
        workspace_id=document.workspace_id,
        document_id=document.id,
        page_number=1,
        filename=document.stored_filename,
        storage_key=document.storage_key,
        file_type=document.mime_type,
        size=document.size,
        status="image_ready",
        attempt_count=1,
    )
    root_document_id = _root_document_id(document)
    require_active_document(db_session, root_document_id)
    db_session.add(split)
    db_session.flush()
    db_session.add(
        DocumentEventModel(
            document_id=root_document_id,
            workspace_id=document.workspace_id,
            document_split_id=split.id,
            status="image_ready",
            stage=FilePipelineStage.IMAGE_CONVERSION.value,
            step=FilePipelineStage.IMAGE_CONVERSION.step,
            message="Page 1 of 1 · Original image is ready for OCR",
            page_number=1,
            total_pages=1,
        )
    )
    commit_document_events(db_session, root_document_id)
    db_session.refresh(split)
    return split


def ensure_pdf_in_workspace(document_id: str, db_session: Session) -> Document:
    """Resolve the physical object used by the pipeline without duplicating PDFs."""
    return _find_processing_document(document_id, db_session)


def processing_splits(
    source: Document, db_session: Session
) -> list[DocumentSplitModel]:
    if f".{source.file_extension}" in ALLOWED_IMAGE_EXTENSIONS:
        _ensure_image_split(source, db_session)
    return list(
        db_session.scalars(
            select(DocumentSplitModel)
            .where(DocumentSplitModel.document_id == source.id)
            .order_by(DocumentSplitModel.page_number)
        )
    )


def return_list_images_path(document_id: str, db_session: Session) -> list[str]:
    source = _find_processing_document(document_id, db_session)
    root_document_id = _root_document_id(source)
    if (
        source.file_extension
        and f".{source.file_extension}" in ALLOWED_IMAGE_EXTENSIONS
    ):
        _ensure_image_split(source, db_session)

    splits = db_session.execute(_document_splits_query(document_id)).scalars().all()
    if not splits:
        raise ValueError(f"No page images found for document {document_id}")

    local_dir = (
        pipeline_temp_dir(
            settings.TEMP_PATH,
            source.workspace_id,
            root_document_id,
        )
        / "ocr-inputs"
    )
    if local_dir.exists():
        shutil.rmtree(local_dir)
    local_dir.mkdir(parents=True, exist_ok=True)

    paths: list[str] = []
    for split in splits:
        suffix = Path(split.filename).suffix or ".png"
        destination = local_dir / f"page-{split.page_number:04d}{suffix}"
        download_file(split.storage_key, destination)
        paths.append(str(destination))
    return paths


def save_ocr_page(
    document_id: str,
    workspace_id: str,
    page_number: int,
    text: str,
    db_session: Session,
    *,
    invalidate_formatted_output: bool = False,
    ocr_started_at: float | None = None,
) -> DocumentSplitModel:
    split = db_session.execute(
        select(DocumentSplitModel).where(
            DocumentSplitModel.document_id == uuid.UUID(document_id),
            DocumentSplitModel.page_number == page_number,
        )
    ).scalar_one_or_none()
    if split is None:
        raise ValueError(
            f"Page split {page_number} for document {document_id} was not found."
        )
    source = db_session.execute(
        select(Document).where(Document.id == split.document_id)
    ).scalar_one()
    root_document_id = _root_document_id(source)
    object_key = ocr_object_key(
        workspace_id,
        root_document_id,
        source.id,
        page_number,
    )
    if invalidate_formatted_output:
        require_active_document(db_session, root_document_id)
        split.ocr_storage_key = None
        split.ocr_size = None
        split.markdown_storage_key = None
        split.markdown_size = None
        db_session.execute(
            update(TranslationModel)
            .where(TranslationModel.document_split_id == split.id)
            .values(status="stale")
        )
        db_session.commit()
    size = put_text(text, object_key)
    require_active_document(db_session, root_document_id)
    split.ocr_storage_key = object_key
    split.ocr_size = size
    split.status = "ocr_completed"
    split.attempt_count = (split.attempt_count or 0) + 1
    split.last_error = None
    page_label = (
        f"Page {page_number} of {source.page_count}"
        if source.page_count
        else f"Page {page_number}"
    )
    db_session.add(
        DocumentEventModel(
            document_id=root_document_id,
            workspace_id=source.workspace_id,
            document_split_id=split.id,
            status="ocr_completed",
            stage=FilePipelineStage.OCR_PROCESSING.value,
            step=FilePipelineStage.OCR_PROCESSING.step,
            message=(
                f"{page_label} · OCR saved · "
                f"{len(text):,} characters"
                + (
                    f" in {elapsed_label(perf_counter() - ocr_started_at)}"
                    if ocr_started_at is not None
                    else ""
                )
            ),
            page_number=page_number,
            total_pages=source.page_count,
        )
    )
    commit_document_events(db_session, root_document_id)
    db_session.refresh(split)
    return split


def cleanup_pipeline_temp(workspace_id: str, root_document_id: str) -> None:
    temp_dir = pipeline_temp_dir(
        settings.TEMP_PATH,
        workspace_id,
        root_document_id,
    )
    if temp_dir.exists():
        shutil.rmtree(temp_dir)


def prepare_excel_splits(
    document: Document,
    db_session: Session,
    *,
    resume: bool = False,
    on_page: Callable[[int, int], None] | None = None,
) -> list[DocumentSplitModel]:
    """Store PNG previews in the ordinary pages path and native JSON separately."""
    from app.services.ocr.excel_extractor import (
        encode_page,
        excel_payload_key,
        extract_excel_pages,
        render_markdown,
        render_preview_png,
    )
    from app.services.storage.object_storage import get_text

    # Older Excel documents can have child PDF splits. Mixing them with native
    # splits would make the current formatting/indexing query ambiguous.
    old_pdf = db_session.scalar(
        select(Document.id).where(
            Document.parent_document_id == document.id,
            Document.file_role == "converted_pdf",
        )
    )
    if old_pdf is not None:
        raise RuntimeError(
            "This XLSX has legacy PDF-derived artifacts. Use the existing "
            "replacement upload workflow to rebuild it with native extraction."
        )

    with tempfile.TemporaryDirectory(prefix="excel-native-") as directory:
        workbook_path = Path(directory) / "source.xlsx"
        download_file(document.storage_key, workbook_path)
        pages = list(extract_excel_pages(workbook_path))

    if not pages:
        raise ValueError("Excel workbook contains no worksheets.")

    existing = {
        split.page_number: split
        for split in db_session.scalars(
            select(DocumentSplitModel).where(
                DocumentSplitModel.document_id == document.id
            )
        )
    }
    if set(existing) - set(range(1, len(pages) + 1)):
        raise RuntimeError("Unexpected existing Excel splits; use replacement upload.")

    document.page_count = len(pages)
    require_active_document(db_session, document.id)
    db_session.commit()
    splits = []
    for index, page in enumerate(pages, 1):
        if on_page:
            on_page(index, len(pages))
        require_active_document(db_session, document.id)
        key = excel_payload_key(document.workspace_id, document.id, index)
        image_key = split_object_key(document.workspace_id, document.id, document.id, index)
        filename = f"page-{index:04d}.png"
        payload = encode_page(page)
        markdown = render_markdown(page)
        split = existing.get(index)

        if split is not None and (
            split.storage_key != image_key or split.file_type != "image/png"
        ):
            raise RuntimeError("Existing Excel split uses the old JSON page format; use replacement upload.")

        same = False
        if resume and split is not None and object_exists(key):
            same = get_text(key) == payload
        reusable = (
            same and object_exists(image_key) and split.ocr_storage_key and object_exists(split.ocr_storage_key)
            and get_text(split.ocr_storage_key) == markdown
        )
        if reusable:
            splits.append(split)
            continue

        put_text(payload, key, "application/json")
        with tempfile.TemporaryDirectory(prefix="excel-preview-") as directory:
            image_path = Path(directory) / filename
            render_preview_png(page, image_path)
            size = image_path.stat().st_size
            put_file(image_path, image_key, "image/png")
        require_active_document(db_session, document.id)
        split = split or DocumentSplitModel(
            workspace_id=document.workspace_id,
            document_id=document.id,
            page_number=index,
            filename=filename,
            storage_key=image_key,
            file_type="image/png",
            size=size,
        )
        split.size = size
        split.status = "image_ready"  # Compatibility with existing page stages.
        db_session.add(split)
        db_session.flush()
        db_session.commit()
        # Existing persistence helper invalidates dependent translations if
        # extraction must be rebuilt. The OCR field now holds native Markdown.
        split = save_ocr_page(
            str(document.id), str(document.workspace_id), index, markdown,
            db_session, invalidate_formatted_output=resume,
        )
        splits.append(split)

    return splits
