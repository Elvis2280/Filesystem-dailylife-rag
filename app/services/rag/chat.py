import asyncio
import logging
from collections.abc import Awaitable
from concurrent.futures import Executor
from dataclasses import dataclass
from functools import partial
from typing import Any

from app.core.config import settings
from app.services.ai.model_preferences import ModelRole, get_model_name_async
from app.services.ai.ollama_client import OllamaClient
from app.services.document_contacts import asks_for_mobile, labeled_phone_fields
from app.services.rag.qdrant_client import document_page_payloads, search_embeddings

logger = logging.getLogger("memory_rag.chat")

NO_RELATED_DATA_MESSAGE = (
    "No data related found, upload the relevant information and try again"
)
RETRIEVAL_PREVIEW_CHARS = 1_000


class NoResultsError(Exception):
    """Raised when a vector search returns no results."""


@dataclass(frozen=True, slots=True)
class SearchQuery:
    purpose: str
    query: str
    include_full_section: bool = False


@dataclass(frozen=True, slots=True)
class QuerySearchResults:
    purpose: str
    query: str
    matches: list[dict[str, Any]]
    include_full_section: bool = False


def _log_query_hits(
    trace_id: str, query_index: int, matches: list[dict[str, Any]]
) -> None:
    for rank, match in enumerate(matches, start=1):
        payload = match.get("payload") or {}
        chunk_text = str(payload.get("text") or "")
        logger.info(
            "Chat retrieval hit trace=%s query_index=%d rank=%d score=%r "
            "document=%r page=%r chunk=%r preview_truncated=%s preview=%r",
            trace_id,
            query_index,
            rank,
            match.get("score"),
            payload.get("document_id"),
            payload.get("page_number"),
            payload.get("chunk_index"),
            len(chunk_text) > RETRIEVAL_PREVIEW_CHARS,
            chunk_text[:RETRIEVAL_PREVIEW_CHARS],
        )


def _search_collection(hybrid: bool) -> str:
    if hybrid:
        return settings.QDRANT_HYBRID_COLLECTION or "documents_v2"
    return settings.QDRANT_COLLECTION or "documents"


async def contact_page_matches(
    question: str, workspace_id: str, anchor: dict[str, Any]
) -> list[dict[str, Any]]:
    """Find explicitly labeled contact evidence from the primary search hit's document."""
    document_id = anchor.get("document_id")
    if not isinstance(document_id, str) or not document_id:
        return []
    try:
        async with asyncio.timeout(4):
            pages = await asyncio.to_thread(
                document_page_payloads,
                workspace_id,
                document_id,
                _search_collection(settings.QDRANT_USE_HYBRID),
            )
    except Exception as exc:
        logger.warning("Contact page lookup failed: %s", type(exc).__name__)
        pages = []

    want_mobile = asks_for_mobile(question)
    anchor_page = anchor.get("page_number")
    best_by_page: dict[int, tuple[int, dict[str, Any]]] = {}
    for payload in [anchor, *pages]:
        page = payload.get("page_number")
        if (
            payload.get("document_id") != document_id
            or payload.get("workspace_id") != workspace_id
            or type(page) is not int
            or page < 1
        ):
            continue
        fields = labeled_phone_fields(str(payload.get("raw_ocr") or ""))
        if not fields:
            fields = labeled_phone_fields(str(payload.get("text") or ""))
        if not fields:
            continue
        priority = int(want_mobile and "mobile" not in fields)
        if page in best_by_page and best_by_page[page][0] <= priority:
            continue
        lines = [
            f"{label}: {number}"
            for kind, label in (("mobile", "Mobile No"), ("phone", "Phone No"))
            for number in fields.get(kind, [])[:2]
        ]
        best_by_page[page] = (
            priority,
            {
                "score": 0.0,
                "payload": {
                    "workspace_id": workspace_id,
                    "document_id": document_id,
                    "page_number": page,
                    "contact_evidence": True,
                    "text": "Labeled contact fields from the page:\n"
                    + "\n".join(lines),
                },
            },
        )
    ranked = sorted(
        best_by_page.items(),
        key=lambda item: (
            item[1][0],
            abs(item[0] - anchor_page) if type(anchor_page) is int else item[0],
            item[0],
        ),
    )
    return [match for _, (_, match) in ranked[:2]]


async def search_data(
    message: str,
    workspace_id: str,
    top_k: int = 20,
    *,
    trace_id: str | None = None,
) -> list[dict[str, Any]]:
    """Search the vector store for data relevant to a chat message.

    Generates an embedding for the message with bge-m3 and runs a
    vector search restricted to the given workspace.

    Args:
        message: The user's question.
        workspace_id: Workspace to scope the search to.
        top_k: Maximum dense or hybrid candidates to return.

    Returns:
        A list of raw result dicts from Qdrant.

    Raises:
        ValueError: If the message is empty or shorter than 6 characters.
        RuntimeError: If embedding generation or the Qdrant search fails.
        NoResultsError: If no matching data was found.
    """
    if not message or not message.strip():
        logger.error("Search called with an empty message")
        raise ValueError("Message must not be empty")
    if len(message.strip()) < 6:
        logger.error("Search called with a message shorter than 6 characters")
        raise ValueError("Message must be at least 6 characters long")

    query_results = await search_data_many(
        [SearchQuery(purpose="original", query=message)],
        workspace_id,
        top_k=top_k,
        trace_id=trace_id,
    )
    return query_results[0].matches


async def search_data_many(
    queries: list[SearchQuery],
    workspace_id: str,
    top_k: int = 20,
    *,
    trace_id: str | None = None,
    executor: Executor | None = None,
    allow_empty: bool = False,
) -> list[QuerySearchResults]:
    """Batch query embeddings, then search each phrase independently."""
    if not queries:
        raise ValueError("At least one search phrase is required")
    if any(not item.query.strip() or len(item.query.strip()) < 2 for item in queries):
        raise ValueError("Search phrases must contain at least two characters")

    try:
        client = OllamaClient(base_url=settings.inference_url)
        model = await get_model_name_async(ModelRole.EMBEDDING)
        vectors = await client.embed_many(model, [item.query for item in queries])
    except RuntimeError as exc:
        logger.error("Batch embedding failed for chat retrieval: %s", exc)
        raise

    use_hybrid = settings.QDRANT_USE_HYBRID
    collection_name = _search_collection(use_hybrid)

    def search(
        item: SearchQuery, vector: list[float]
    ) -> Awaitable[list[dict[str, Any]]]:
        call = partial(
            search_embeddings,
            vector,
            workspace_id,
            limit=top_k,
            query_text=item.query if use_hybrid else None,
            collection_name=collection_name,
            hybrid=use_hybrid,
            timeout=4,
        )
        if executor is None:
            return asyncio.to_thread(call)
        return asyncio.get_running_loop().run_in_executor(executor, call)

    results = await asyncio.gather(
        *(search(item, vector) for item, vector in zip(queries, vectors, strict=True)),
        return_exceptions=True,
    )

    query_results: list[QuerySearchResults] = []
    errors = 0
    for query_index, (item, matches) in enumerate(
        zip(queries, results, strict=True), start=1
    ):
        if isinstance(matches, BaseException):
            errors += 1
            logger.warning(
                "Qdrant search phrase failed workspace=%s purpose=%s error=%s",
                workspace_id,
                item.purpose,
                type(matches).__name__,
            )
            if trace_id is not None:
                logger.info(
                    "Chat retrieval query failed trace=%s query_index=%d purpose=%s "
                    "query=%r error=%s",
                    trace_id,
                    query_index,
                    item.purpose,
                    item.query,
                    type(matches).__name__,
                )
            continue
        if trace_id is not None:
            logger.info(
                "Chat retrieval query returned trace=%s query_index=%d purpose=%s "
                "query=%r matches=%d",
                trace_id,
                query_index,
                item.purpose,
                item.query,
                len(matches),
            )
            _log_query_hits(trace_id, query_index, matches)
        query_results.append(
            QuerySearchResults(
                purpose=item.purpose,
                query=item.query,
                matches=matches,
                include_full_section=item.include_full_section,
            )
        )
        logger.info(
            "RAG candidates workspace=%s purpose=%s mode=%s results=%s",
            workspace_id,
            item.purpose,
            "hybrid" if use_hybrid else "dense",
            [
                (
                    (match.get("payload") or {}).get("document_id"),
                    (match.get("payload") or {}).get("page_number"),
                    (match.get("payload") or {}).get("chunk_index"),
                    round(float(match.get("score") or 0), 4),
                )
                for match in matches
            ],
        )
    if not query_results:
        raise RuntimeError("All Qdrant searches failed")
    if not allow_empty and not any(result.matches for result in query_results):
        logger.info("No results found for chat queries in workspace %s", workspace_id)
        raise NoResultsError(NO_RELATED_DATA_MESSAGE)
    if errors:
        logger.info(
            "Chat retrieval retained partial results workspace=%s failed_searches=%d",
            workspace_id,
            errors,
        )
    return query_results
