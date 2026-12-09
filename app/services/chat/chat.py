"""Application service for workspace-scoped grounded chat."""

import asyncio
import logging
import re
from dataclasses import dataclass
from typing import Any
from uuid import UUID, uuid4

from app.core.config import settings
from app.services.chat.agent import (
    SEARCH_PLAN_TIMEOUT_SECONDS,
    SearchPlan,
    generate_answer,
    plan_searches,
)
from app.services.document_contacts import asks_for_phone
from app.services.rag.chat import (
    _search_collection,
    NO_RELATED_DATA_MESSAGE,
    NoResultsError,
    QuerySearchResults,
    SearchQuery,
    contact_page_matches,
    search_data,
    search_data_many,
)
from app.services.rag.qdrant_client import document_page_chunks

logger = logging.getLogger("memory_rag.chat_service")
RETRIEVAL_ATTEMPTS = 2
RETRY_DELAY_SECONDS = 1
CITATION_RESERVE_SECONDS = 5
RETRIEVAL_MAX_SECONDS = 10
FALLBACK_SEARCH_MAX_SECONDS = 5
SECTION_GENERATION_RESERVE_SECONDS = 60
ANSWER_EVIDENCE_MAX_BYTES = 20_000


class InvalidChatMessageError(ValueError):
    """Raised when a chat message is empty or too short."""


class InvalidChatContextError(RuntimeError):
    """Raised when a search result cannot provide agent context."""


@dataclass(frozen=True, slots=True)
class ChatAnswer:
    """Generated answer and the cited matches used by the endpoint."""

    response: str
    matches: list[dict[str, Any]]


def _stage_timeout(cap_seconds: float, scale: float, deadline: float | None) -> float:
    if deadline is None:
        return cap_seconds
    remaining = deadline - asyncio.get_running_loop().time() - CITATION_RESERVE_SECONDS
    return min(cap_seconds, max(0.05, remaining * scale))


def _match_document_id(match: dict[str, Any]) -> str:
    return str((match.get("payload") or {}).get("document_id") or "")


def _preferred_document(query_results: list[QuerySearchResults]) -> str | None:
    coverage: dict[str, int] = {}
    original_rank: dict[str, int] = {}
    context_rank: dict[str, int] = {}
    for result in query_results:
        seen_in_query: set[str] = set()
        for rank, match in enumerate(result.matches):
            document_id = _match_document_id(match)
            if not document_id:
                continue
            seen_in_query.add(document_id)
            ranks = original_rank if result.purpose == "original" else context_rank
            ranks[document_id] = min(ranks.get(document_id, rank), rank)
        if result.purpose == "requested":
            for document_id in seen_in_query:
                coverage[document_id] = coverage.get(document_id, 0) + 1
    documents = set(original_rank) | set(context_rank) | set(coverage)
    if not documents:
        return None
    return min(
        documents,
        key=lambda document_id: (
            -coverage.get(document_id, 0),
            original_rank.get(document_id, len(original_rank) + 1),
            context_rank.get(document_id, len(context_rank) + 1),
        ),
    )


def _context_matches(
    query_results: list[QuerySearchResults],
    context_limit: int,
    *,
    same_document: bool,
    document_id: str | None,
) -> list[dict[str, Any]]:
    requested = [result for result in query_results if result.purpose == "requested"]
    original = [result for result in query_results if result.purpose == "original"]
    contact = [result for result in query_results if result.purpose == "contact"]
    supporting = [result for result in query_results if result.purpose == "context"]
    prioritized = (
        [*requested, *contact, *original, *supporting]
        if same_document
        else [*original, *requested, *contact, *supporting]
    )
    buckets = [
        [
            match
            for match in result.matches
            if not same_document or _match_document_id(match) == document_id
        ]
        for result in prioritized
    ]

    selected: list[dict[str, Any]] = []
    seen_chunks: set[tuple[str, str, str]] = set()
    for depth in range(max((len(bucket) for bucket in buckets), default=0)):
        for bucket in buckets:
            if depth >= len(bucket):
                continue
            match = bucket[depth]
            payload = match.get("payload") or {}
            identity = (
                str(match.get("id") or ""),
                _match_document_id(match),
                "|".join(
                    (
                        str(payload.get("page_number") or ""),
                        str(payload.get("chunk_index") or ""),
                        " ".join(str(payload.get("text") or "").split()),
                    )
                ),
            )
            if not str(payload.get("text") or "").strip() or identity in seen_chunks:
                continue
            seen_chunks.add(identity)
            selected.append(match)
            if len(selected) >= context_limit:
                return selected
    return selected


def _question_requests_full_section(question: str) -> bool:
    return bool(
        re.search(
            r"\b(?:all|every|complete|entire|list|instructions?|"
            r"considerations?|rules?|requirements?|terms?)\b",
            question,
            flags=re.IGNORECASE,
        )
    )


def _join_page_chunks(chunks: list[dict[str, Any]]) -> str:
    text = ""
    for chunk in sorted(chunks, key=lambda item: int(item.get("chunk_index") or 0)):
        next_text = str(chunk.get("text") or "").strip()
        if not next_text:
            continue
        if not text:
            text = next_text
            continue
        overlap_limit = min(len(text), len(next_text), 400)
        overlap = next(
            (
                size
                for size in range(overlap_limit, 19, -1)
                if text.endswith(next_text[:size])
            ),
            0,
        )
        if overlap:
            text += next_text[overlap:]
        else:
            text += "\n" + next_text
    return text.strip()


def _numbered_item_numbers(text: str) -> list[int]:
    return [int(number) for number in re.findall(r"(?m)^\s{0,8}(\d{1,3})[.)]\s+", text)]


def _truncated_english_list_source(
    section_matches: list[dict[str, Any]],
) -> tuple[int, str] | None:
    english_item = re.compile(r"(?m)^\s*(\d{1,3})[.)]\s+(?=[A-Za-z])")
    incomplete_endings = {
        "a",
        "an",
        "and",
        "at",
        "because",
        "by",
        "for",
        "from",
        "if",
        "in",
        "into",
        "of",
        "on",
        "or",
        "the",
        "to",
        "unless",
        "with",
    }
    for match in section_matches:
        text = str((match.get("payload") or {}).get("text") or "")
        english_items = list(english_item.finditer(text))
        if not english_items:
            continue
        last_item = english_items[-1]
        fragment = text[last_item.start() :]
        arabic_start = re.search(r"[\u0600-\u06ff]", fragment)
        cutoffs = [fragment.find("www.")]
        if arabic_start:
            cutoffs.append(arabic_start.start())
        cutoffs = [position for position in cutoffs if position >= 0]
        if cutoffs:
            fragment = fragment[: min(cutoffs)]
        words = re.findall(r"[A-Za-z]+", fragment.rstrip(" .!?;:()[]{}\"'"))
        if words and words[-1].casefold() in incomplete_endings:
            return int(last_item.group(1)), str(match.get("source_id") or "")
    return None


async def _full_section_matches(
    query_results: list[QuerySearchResults],
    workspace_id: str,
    *,
    document_id: str | None,
    deadline: float | None,
) -> list[dict[str, Any]]:
    """Expand matching section pages to their complete indexed text and continuations."""
    full_results = [
        result
        for result in query_results
        if result.purpose == "requested" and result.include_full_section
    ]
    if not any(
        not document_id or _match_document_id(match) == document_id
        for result in full_results
        for match in result.matches
    ):
        full_results = [
            result for result in query_results if result.purpose == "original"
        ]
    ranked_hits = sorted(
        (
            match
            for result in full_results
            for match in result.matches
            if not document_id or _match_document_id(match) == document_id
        ),
        key=lambda match: float(match.get("score") or 0),
        reverse=True,
    )
    if not ranked_hits:
        return []
    if document_id is None:
        document_id = _match_document_id(ranked_hits[0]) or None
    if not document_id:
        return []

    pages: list[tuple[int, float]] = []
    seen_pages: set[int] = set()
    for result in full_results:
        result_hits = sorted(
            (
                match
                for match in result.matches
                if not document_id or _match_document_id(match) == document_id
            ),
            key=lambda match: float(match.get("score") or 0),
            reverse=True,
        )
        for match in result_hits:
            payload = match.get("payload") or {}
            page_number = payload.get("page_number")
            if (
                payload.get("workspace_id") != workspace_id
                or payload.get("document_id") != document_id
                or type(page_number) is not int
                or page_number < 1
            ):
                continue
            if page_number not in seen_pages:
                seen_pages.add(page_number)
                pages.append((page_number, float(match.get("score") or 0)))
            break

    collection_name = _search_collection(settings.QDRANT_USE_HYBRID)
    if deadline is not None:
        remaining = max(0, deadline - asyncio.get_running_loop().time())
        retrieval_deadline = deadline - min(
            SECTION_GENERATION_RESERVE_SECONDS, remaining / 2
        )
    else:
        retrieval_deadline = None
    expanded: list[dict[str, Any]] = []
    included_pages: set[int] = set()
    failed_pages: set[int] = set()

    async def load_page(
        page_number: int, score: float
    ) -> tuple[str, dict[str, Any]] | None:
        if (
            retrieval_deadline is not None
            and asyncio.get_running_loop().time() >= retrieval_deadline
        ):
            return None
        try:
            if retrieval_deadline is None:
                chunks = await asyncio.to_thread(
                    document_page_chunks,
                    workspace_id,
                    document_id,
                    page_number,
                    collection_name,
                )
            else:
                async with asyncio.timeout_at(retrieval_deadline):
                    chunks = await asyncio.to_thread(
                        document_page_chunks,
                        workspace_id,
                        document_id,
                        page_number,
                        collection_name,
                    )
        except TimeoutError:
            logger.info(
                "Full-section page retrieval reached its budget document=%s page=%d",
                document_id,
                page_number,
            )
            return None
        except Exception as exc:
            failed_pages.add(page_number)
            logger.warning(
                "Full-section page retrieval failed document=%s page=%d error=%s",
                document_id,
                page_number,
                type(exc).__name__,
            )
            return None
        page_text = _join_page_chunks(chunks)
        if not page_text:
            return None
        payload = {
            "workspace_id": workspace_id,
            "document_id": document_id,
            "page_number": page_number,
            "document_title": chunks[0].get("document_title") or "",
            "chunk_index": 0,
            "text": page_text,
            "section_expanded": True,
        }
        return page_text, {
            "id": f"{document_id}:{page_number}:full",
            "score": score,
            "payload": payload,
        }

    for start_page, score in pages:
        if start_page in included_pages:
            continue
        page_result = await load_page(start_page, score)
        if page_result is None:
            continue
        page_text, page_match = page_result
        expanded.append(page_match)
        included_pages.add(start_page)
        numbers = _numbered_item_numbers(page_text)
        if not numbers:
            continue

        last_number = max(numbers)
        page_number = start_page + 1
        while True:
            if page_number in included_pages:
                break
            if (
                retrieval_deadline is not None
                and asyncio.get_running_loop().time() >= retrieval_deadline
            ):
                page_match["payload"]["section_incomplete"] = True
                break
            continuation = await load_page(page_number, score)
            if continuation is None:
                if (
                    retrieval_deadline is not None
                    and asyncio.get_running_loop().time() >= retrieval_deadline
                ):
                    page_match["payload"]["section_incomplete"] = True
                if page_number in failed_pages:
                    page_match["payload"]["section_incomplete"] = True
                break
            continuation_text, continuation_match = continuation
            continuation_numbers = _numbered_item_numbers(continuation_text)
            if not continuation_numbers or continuation_numbers[0] != last_number + 1:
                break
            expanded.append(continuation_match)
            included_pages.add(page_number)
            last_number = max(continuation_numbers)
            page_match = continuation_match
            page_number += 1

    if failed_pages and expanded:
        expanded[-1]["payload"]["section_incomplete"] = True

    logger.info(
        "Expanded full document sections workspace=%s document=%s pages=%s chars=%d",
        workspace_id,
        document_id,
        sorted(included_pages),
        sum(len((match.get("payload") or {}).get("text") or "") for match in expanded),
    )
    return sorted(expanded, key=lambda match: match["payload"]["page_number"])


def _combined_context(
    question: str,
    matches: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, str]], bool]:
    """Pack cited source blocks into one prompt, prioritizing selected evidence."""
    remaining = ANSWER_EVIDENCE_MAX_BYTES - len(question.encode("utf-8"))
    context: list[dict[str, Any]] = []
    references: list[dict[str, str]] = []
    section_incomplete = False
    for match in matches:
        payload = match.get("payload") or {}
        reference = {
            "source_id": f"S{len(references) + 1}",
            "document_id": str(payload.get("document_id") or ""),
            "page_number": str(payload.get("page_number") or ""),
            "document_title": str(payload.get("document_title") or ""),
            "section_title": str(payload.get("section_title") or ""),
        }
        # Include space for the labels and formatting around each source block.
        label_bytes = 64 + sum(
            len(value.encode("utf-8")) for value in reference.values()
        )
        source_text = str(payload.get("text") or "").strip()
        text_bytes = source_text.encode("utf-8")
        if not text_bytes:
            continue
        if label_bytes + len(text_bytes) > remaining:
            if not payload.get("section_expanded"):
                continue
            section_incomplete = True
            available = remaining - label_bytes
            if available < 1000:
                continue
            source_text = text_bytes[:available].decode("utf-8", errors="ignore")
            line_boundary = source_text.rfind("\n")
            if line_boundary > len(source_text) // 2:
                source_text = source_text[:line_boundary]
            source_text = source_text.rstrip()

        reference["text"] = source_text
        remaining -= label_bytes + len(source_text.encode("utf-8"))
        context.append({**match, "source_id": reference["source_id"]})
        references.append(reference)
    return context, references, section_incomplete


async def answer_chat(
    message: str,
    workspace_id: str,
    candidate_limit: int = 20,
    context_limit: int = 12,
    *,
    deadline: float | None = None,
    job_id: UUID | None = None,
) -> ChatAnswer:
    """Retrieve workspace matches and generate a grounded chat answer."""
    normalized_message = message.strip()
    if len(normalized_message) < 6:
        raise InvalidChatMessageError("Message must be at least 6 characters long")

    chat_trace_id = str(job_id or uuid4())
    use_coverage = settings.CHAT_COVERAGE_ENABLED
    logger.info(
        "Chat retrieval path trace=%s path=%s",
        chat_trace_id,
        "coverage" if use_coverage else "legacy",
    )
    if use_coverage:
        from app.services.chat.coverage import answer_with_coverage

        response, matches = await answer_with_coverage(
            normalized_message,
            workspace_id,
            top_k=candidate_limit,
            deadline=deadline,
            trace_id=chat_trace_id,
        )
        return ChatAnswer(response=response, matches=matches)

    loop = asyncio.get_running_loop()
    retrieval_started = loop.time()
    trace_id = chat_trace_id if settings.CHAT_RETRIEVAL_DEBUG else None
    plan: SearchPlan | None = None
    try:
        plan_timeout = _stage_timeout(SEARCH_PLAN_TIMEOUT_SECONDS, 0.2, deadline)
        plan = await plan_searches(normalized_message, timeout_seconds=plan_timeout)
    except Exception as exc:
        logger.info(
            "Using original chat query workspace=%s planner_error=%s",
            workspace_id,
            type(exc).__name__,
        )

    query_by_key = {
        normalized_message.casefold(): SearchQuery(
            purpose="original",
            query=normalized_message,
        )
    }
    if plan is not None:
        for item in plan.queries:
            normalized_query = " ".join(item.query.split())
            query_key = normalized_query.casefold()
            existing_query = query_by_key.get(query_key)
            if existing_query is not None:
                if (
                    item.include_full_section
                    and not existing_query.include_full_section
                ):
                    query_by_key[query_key] = SearchQuery(
                        purpose=existing_query.purpose,
                        query=existing_query.query,
                        include_full_section=True,
                    )
                continue
            query_by_key[query_key] = SearchQuery(
                purpose=item.purpose,
                query=normalized_query,
                include_full_section=item.include_full_section,
            )
    query_specs = list(query_by_key.values())
    full_section_requested = any(
        item.include_full_section and item.purpose != "context" for item in query_specs
    ) or _question_requests_full_section(normalized_message)
    if trace_id is not None:
        logger.info(
            "Chat retrieval plan trace=%s workspace=%s original_only=%s "
            "planner_fallback=%s full_section=%s queries=%r",
            trace_id,
            workspace_id,
            len(query_specs) == 1,
            plan is None,
            full_section_requested,
            query_specs,
        )

    query_results: list[QuerySearchResults] | None = None
    retrieval_deadline = loop.time() + _stage_timeout(
        RETRIEVAL_MAX_SECONDS, 0.15, deadline
    )
    try:
        async with asyncio.timeout_at(retrieval_deadline):
            query_results = await search_data_many(
                query_specs, workspace_id, top_k=candidate_limit, trace_id=trace_id
            )
    except (RuntimeError, TimeoutError) as exc:
        logger.warning(
            "Expanded chat retrieval failed workspace=%s query_count=%d error=%s; "
            "falling back to the original question",
            workspace_id,
            len(query_specs),
            type(exc).__name__,
        )
        for attempt in range(1, RETRIEVAL_ATTEMPTS + 1):
            if trace_id is not None:
                logger.info(
                    "Chat retrieval original-query fallback trace=%s attempt=%d",
                    trace_id,
                    attempt,
                )
            try:
                async with asyncio.timeout(
                    _stage_timeout(FALLBACK_SEARCH_MAX_SECONDS, 0.1, deadline)
                ):
                    original_matches = await search_data(
                        normalized_message,
                        workspace_id,
                        candidate_limit,
                        trace_id=trace_id,
                    )
                query_results = [
                    QuerySearchResults(
                        purpose="original",
                        query=normalized_message,
                        matches=original_matches,
                        include_full_section=full_section_requested,
                    )
                ]
                break
            except (RuntimeError, TimeoutError) as fallback_error:
                if trace_id is not None:
                    logger.info(
                        "Chat retrieval original-query fallback failed trace=%s "
                        "attempt=%d error=%s",
                        trace_id,
                        attempt,
                        type(fallback_error).__name__,
                    )
                if attempt >= RETRIEVAL_ATTEMPTS:
                    raise
                await asyncio.sleep(RETRY_DELAY_SECONDS)
    if not query_results:
        raise NoResultsError(NO_RELATED_DATA_MESSAGE)

    context_limit = max(context_limit, 1)
    same_document = bool(plan and plan.same_document) or full_section_requested
    preferred_document = _preferred_document(query_results) if same_document else None
    if context_limit > 1 and asks_for_phone(normalized_message):
        anchor = next(
            (
                match
                for result in query_results
                if result.purpose == "original"
                for match in result.matches
                if not preferred_document
                or _match_document_id(match) == preferred_document
            ),
            None,
        )
        if anchor is None:
            anchor = next(
                (
                    match
                    for result in query_results
                    for match in result.matches
                    if not preferred_document
                    or _match_document_id(match) == preferred_document
                ),
                None,
            )
        if anchor is not None:
            supplemental: list[dict[str, Any]] = []
            try:
                async with asyncio.timeout(_stage_timeout(4, 0.1, deadline)):
                    supplemental = await contact_page_matches(
                        normalized_message, workspace_id, anchor["payload"]
                    )
            except TimeoutError:
                logger.info(
                    "Contact page lookup exceeded retrieval budget workspace=%s",
                    workspace_id,
                )
            if supplemental:
                query_results.append(
                    QuerySearchResults(
                        purpose="contact",
                        query="labeled contact fields",
                        matches=supplemental,
                    )
                )

    context_matches = _context_matches(
        query_results,
        context_limit,
        same_document=same_document and preferred_document is not None,
        document_id=preferred_document,
    )
    section_matches: list[dict[str, Any]] = []
    if full_section_requested:
        section_matches = await _full_section_matches(
            query_results,
            workspace_id,
            document_id=preferred_document if same_document else None,
            deadline=deadline,
        )
    expanded_page_keys = {
        (_match_document_id(match), match["payload"]["page_number"])
        for match in section_matches
    }
    context_matches = [
        match
        for match in context_matches
        if (match.get("payload") or {}).get("contact_evidence")
        or (
            _match_document_id(match),
            (match.get("payload") or {}).get("page_number"),
        )
        not in expanded_page_keys
    ]
    requested_count = sum(result.purpose == "requested" for result in query_results)
    fact_count = max(requested_count, 1) + 1
    context_matches, references, context_clipped = _combined_context(
        normalized_message,
        [
            *context_matches[:fact_count],
            *section_matches,
            *context_matches[fact_count:],
        ],
    )
    if trace_id is not None:
        logger.info(
            "Chat retrieval answer context trace=%s preferred_document=%r "
            "section_clipped=%s sources=%r",
            trace_id,
            preferred_document,
            context_clipped,
            [
                (
                    match["source_id"],
                    payload.get("document_id"),
                    payload.get("page_number"),
                    payload.get("chunk_index"),
                    "contact"
                    if payload.get("contact_evidence")
                    else "full_section"
                    if payload.get("section_expanded")
                    else "search",
                )
                for match in context_matches
                for payload in [match["payload"]]
            ],
        )
    if not references:
        raise InvalidChatContextError(
            "The matching results do not contain searchable text that fits the answer context"
        )

    coverage: list[str] = []
    if full_section_requested and (
        context_clipped
        or not section_matches
        or any(match["payload"].get("section_incomplete") for match in section_matches)
    ):
        coverage.append(
            "The retrieved evidence may cover only part of the requested section. "
            "Answer with what is supported and explain that coverage is incomplete."
        )
    elif full_section_requested:
        included_sections = [
            match
            for match in context_matches
            if match["payload"].get("section_expanded")
        ]
        if source_cutoff := _truncated_english_list_source(included_sections[-1:]):
            item_number, source_id = source_cutoff
            coverage.append(
                f"Source [{source_id}] appears to cut off during item {item_number}. "
                "If you include the item, note that the remaining text is missing."
            )

    generated = await generate_answer(
        normalized_message,
        references,
        coverage="\n".join(coverage),
        timeout_seconds=_stage_timeout(
            settings.CHAT_REQUEST_TIMEOUT_SECONDS, 1, deadline
        ),
    )
    context_by_id = {str(match["source_id"]): match for match in context_matches}
    cited_matches = [
        context_by_id[source_id]
        for source_id in generated.source_ids
        if source_id in context_by_id
    ]
    cited_matches.sort(key=lambda match: float(match.get("score") or 0), reverse=True)

    logger.info(
        "RAG context workspace=%s queries=%d candidates=%d selected=%s selected_pages=%s cited=%s cited_pages=%s hybrid=%s total_chat_seconds=%.2f",
        workspace_id,
        len(query_specs),
        sum(len(result.matches) for result in query_results),
        [match["source_id"] for match in context_matches],
        [
            (
                _match_document_id(match),
                (match.get("payload") or {}).get("page_number"),
            )
            for match in context_matches
        ],
        [match["source_id"] for match in cited_matches],
        [
            (
                _match_document_id(match),
                (match.get("payload") or {}).get("page_number"),
            )
            for match in cited_matches
        ],
        settings.QDRANT_USE_HYBRID,
        loop.time() - retrieval_started,
    )
    return ChatAnswer(response=generated.answer, matches=cited_matches)


__all__ = [
    "ChatAnswer",
    "InvalidChatContextError",
    "InvalidChatMessageError",
    "NoResultsError",
    "answer_chat",
]
