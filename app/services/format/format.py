import json
import logging
from collections.abc import Callable
from pathlib import PurePosixPath
from time import perf_counter
from uuid import UUID

from lingua import Language, LanguageDetectorBuilder
from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session

from app.core.constant import FilePipelineStage, LanguageOptions
from app.models.document import Document
from app.models.document_event import DocumentEventModel
from app.models.document_split import DocumentSplitModel
from app.models.translation import TranslationModel
from app.services.ai.model_preferences import ModelRole, get_model_names_sync
from app.services.format.format_llm import format_markdown
from app.services.language.translation import translate_content
from app.services.ocr.excel_extractor import (
    excel_payload_key, is_native_excel, render_markdown, translate_excel_payload, translate_page,
)
from app.services.storage.events import (
    DocumentCancellationRequested,
    commit_document_events,
    elapsed_label,
    require_active_document,
)
from app.services.storage.file_metadata import (
    markdown_object_key,
    translation_object_key,
)
from app.services.storage.object_storage import get_text, object_exists, put_text

logger = logging.getLogger("memory_rag.format")

List_Lang: list[LanguageOptions] = [LanguageOptions.ENGLISH, LanguageOptions.JAPANESE]
TRANSLATE_CONFIDENCE_THRESHOLD = 0.95
_detector = None


def _get_detector():
    global _detector
    if _detector is None:
        _detector = LanguageDetectorBuilder.from_languages(
            Language.ENGLISH, Language.JAPANESE
        ).build()
    return _detector


def _should_translate(page_text: str, target_language: LanguageOptions) -> bool:
    if target_language not in (LanguageOptions.ENGLISH, LanguageOptions.JAPANESE):
        return True
    detector = _get_detector()
    language = (
        Language.ENGLISH
        if target_language == LanguageOptions.ENGLISH
        else Language.JAPANESE
    )
    return (
        detector.compute_language_confidence(page_text, language)
        < TRANSLATE_CONFIDENCE_THRESHOLD
    )


def _splits_for_document(
    document_id: str, db_session: Session
) -> list[DocumentSplitModel]:
    root_id = UUID(document_id)
    return (
        db_session.execute(
            select(DocumentSplitModel)
            .join(Document, Document.id == DocumentSplitModel.document_id)
            .where(
                or_(
                    Document.id == root_id,
                    and_(
                        Document.parent_document_id == root_id,
                        Document.file_role == "converted_pdf",
                    ),
                )
            )
            .order_by(DocumentSplitModel.page_number)
        )
        .scalars()
        .all()
    )


def format_all_markdown(
    workspace_id: str,
    document_id: str,
    db_session: Session,
    *,
    resume: bool = False,
    on_page: Callable[[int], None] | None = None,
    on_work: Callable[[int], None] | None = None,
    total_pages: int | None = None,
    on_progress: Callable[[FilePipelineStage, int, str, str], None] | None = None,
    docling_pages: set[int] | None = None,
) -> None:
    splits = _splits_for_document(document_id, db_session)
    if not splits:
        raise ValueError(f"No document splits found for document {document_id}")
    model_names = get_model_names_sync()
    formatting_model = model_names[ModelRole.FORMATTING]
    translation_model = model_names[ModelRole.TRANSLATION]
    root_id = UUID(document_id)
    root_document = db_session.get(Document, root_id)
    native_excel = root_document is not None and is_native_excel(root_document)

    for split in splits:
        page = split.page_number

        def report(stage: FilePipelineStage, message: str, event_status: str) -> None:
            if on_progress is not None:
                on_progress(stage, page, message, event_status)

        if on_page is not None:
            on_page(page)
        if not split.ocr_storage_key:
            raise ValueError(f"Missing OCR output for split {split.id}")

        completed_languages: set[str] = set()
        if resume:
            translations = db_session.scalars(
                select(TranslationModel).where(
                    TranslationModel.document_split_id == split.id,
                    TranslationModel.status == "completed",
                )
            )
            completed_languages = {
                item.language
                for item in translations
                if object_exists(item.storage_key)
            }
        needs_markdown = not (
            resume
            and split.markdown_storage_key
            and object_exists(split.markdown_storage_key)
        )
        pending_languages = [
            lang for lang in List_Lang if lang.value not in completed_languages
        ]
        if not needs_markdown and not pending_languages:
            if split.status != "completed":
                require_active_document(db_session, root_id)
                split.status = "completed"
                split.last_error = None
                db_session.commit()
            report(
                FilePipelineStage.TRANSLATION,
                "Reusing saved Markdown and both language versions",
                "formatted_page_reused",
            )
            continue
        if on_work is not None:
            on_work(split.page_number)
        page_text = get_text(split.ocr_storage_key)
        page_is_docling_markdown = docling_pages is not None and page in docling_pages
        excel_page = None
        if native_excel and split.document_id == root_id:
            payload_key = excel_payload_key(split.workspace_id, root_id, page)
            # Fail explicitly if a native split's source data is missing; never OCR a preview.
            excel_page = json.loads(get_text(payload_key))
        page_label = f"Page {page} of {total_pages}" if total_pages else f"Page {page}"

        if pending_languages:
            report(
                FilePipelineStage.LANGUAGE_DETECTION,
                "Checking which language versions need translation",
                "language_check_started",
            )
        needs_translation = {
            language: excel_page is not None or _should_translate(page_text, language)
            for language in pending_languages
        }
        if needs_markdown:
            report(
                FilePipelineStage.CREATING_MARKDOWN_FILES,
                "Saving native Excel Markdown"
                if excel_page is not None
                else "Saving Docling Markdown"
                if page_is_docling_markdown
                else "Formatting the original text as Markdown",
                "markdown_started",
            )
            started_at = perf_counter()
            original_markdown = (
                render_markdown(excel_page) if excel_page is not None
                else page_text if page_is_docling_markdown
                else format_markdown(page_text, model_name=formatting_model)
            )
            original_key = markdown_object_key(
                workspace_id, document_id, split.page_number
            )
            split.markdown_size = put_text(
                original_markdown, original_key, "text/markdown"
            )
            require_active_document(db_session, root_id)
            split.markdown_storage_key = original_key
            db_session.add(
                DocumentEventModel(
                    document_id=UUID(document_id),
                    workspace_id=split.workspace_id,
                    document_split_id=split.id,
                    status="markdown_created",
                    stage=FilePipelineStage.CREATING_MARKDOWN_FILES.value,
                    step=FilePipelineStage.CREATING_MARKDOWN_FILES.step,
                    message=(
                        f"{page_label} · Original Markdown saved "
                        f"in {elapsed_label(perf_counter() - started_at)}"
                    ),
                    page_number=split.page_number,
                    total_pages=total_pages,
                )
            )
            commit_document_events(db_session, root_id)
        elif resume:
            report(
                FilePipelineStage.CREATING_MARKDOWN_FILES,
                "Reusing saved original Markdown",
                "markdown_reused",
            )

        for language in pending_languages:
            language_label = _language_label(language.value)
            report(
                FilePipelineStage.TRANSLATION,
                f"Translating text to {language_label}"
                if needs_translation[language]
                else f"Formatting existing {language_label} text",
                "translation_started",
            )
            started_at = perf_counter()
            try:
                incomplete_cells: list[str] = []
                if excel_page is not None:
                    translated_markdown = translate_page(
                        excel_page,
                        should_translate=lambda value: _should_translate(value, language),
                        translate=lambda payload: translate_excel_payload(
                            payload, language.value, translation_model
                        ),
                        on_incomplete=incomplete_cells.extend,
                    )
                else:
                    translated_text = (
                        translate_content(page_text, language, model_name=translation_model)
                        if needs_translation[language]
                        else page_text
                    )
                    translated_markdown = (
                        translated_text
                        if page_is_docling_markdown
                        else format_markdown(translated_text, model_name=formatting_model)
                    )
                    # translated_markdown = (
                    #     page_text
                    #     if page_is_docling_markdown and not needs_translation[language]
                    #     else format_markdown(translated_text, model_name=formatting_model)
                    # )
                object_key = translation_object_key(
                    workspace_id,
                    document_id,
                    language.value,
                    split.page_number,
                )
                _save_translation(
                    translated_markdown,
                    object_key,
                    split,
                    language.value,
                    document_id,
                    db_session,
                    total_pages=total_pages,
                    started_at=started_at,
                    incomplete_cells=incomplete_cells,
                )
                if incomplete_cells:
                    logger.warning("Excel page %s language %s: incomplete translation for %s",
                                   page, language.value, ", ".join(incomplete_cells))
            except DocumentCancellationRequested:
                raise
            except Exception as exc:
                split.status = "failed"
                split.last_error = str(exc)
                db_session.commit()
                logger.error(
                    "Failed to format split %s for language %s: %s",
                    split.id,
                    language.value,
                    exc,
                )
                raise RuntimeError(
                    f"Failed to translate page {split.page_number} to {language.value}"
                ) from exc

        if completed_languages:
            report(
                FilePipelineStage.TRANSLATION,
                "Reusing saved output for "
                + " and ".join(
                    _language_label(lang) for lang in sorted(completed_languages)
                ),
                "translation_reused",
            )
        require_active_document(db_session, root_id)
        split.status = "completed"
        split.last_error = None
        db_session.commit()


def _language_label(language: str) -> str:
    return {"EN": "English", "JP": "Japanese"}.get(language, language)


def _save_translation(
    content: str,
    object_key: str,
    split: DocumentSplitModel,
    language: str,
    root_document_id: str,
    db_session: Session,
    *,
    total_pages: int | None = None,
    started_at: float | None = None,
    incomplete_cells: list[str] | None = None,
) -> TranslationModel:
    translation = db_session.execute(
        select(TranslationModel).where(
            TranslationModel.document_split_id == split.id,
            TranslationModel.language == language,
        )
    ).scalar_one_or_none()
    size = put_text(content, object_key, "text/markdown")
    root_id = UUID(root_document_id)
    require_active_document(db_session, root_id)
    if translation is None:
        translation = TranslationModel(
            workspace_id=split.workspace_id,
            document_split_id=split.id,
            language=language,
            filename=PurePosixPath(object_key).name,
            storage_key=object_key,
            file_type="text/markdown",
            size=size,
        )
    translation.filename = PurePosixPath(object_key).name
    translation.storage_key = object_key
    translation.file_type = "text/markdown"
    translation.size = size
    translation.status = "completed"
    translation.last_error = (("Original text retained for: " + ", ".join(incomplete_cells))[:2000]
                              if incomplete_cells else None)
    translation.attempt_count = (translation.attempt_count or 0) + 1
    db_session.add(translation)
    db_session.flush()
    page_label = (
        f"Page {split.page_number} of {total_pages}"
        if total_pages
        else f"Page {split.page_number}"
    )
    elapsed = (
        f" in {elapsed_label(perf_counter() - started_at)}"
        if started_at is not None
        else ""
    )
    db_session.add(
        DocumentEventModel(
            document_id=root_id,
            workspace_id=split.workspace_id,
            document_split_id=split.id,
            translation_id=translation.id,
            status="translation_partial" if incomplete_cells else "translation_completed",
            stage=FilePipelineStage.TRANSLATION.value,
            step=FilePipelineStage.TRANSLATION.step,
            message=(
                f"{page_label} · {_language_label(language)} output saved{elapsed}"
                + (f" (partial: original text retained for {', '.join(incomplete_cells)})"
                   if incomplete_cells else "")
            ),
            page_number=split.page_number,
            total_pages=total_pages,
        )
    )
    commit_document_events(db_session, root_id)
    db_session.refresh(translation)
    return translation
