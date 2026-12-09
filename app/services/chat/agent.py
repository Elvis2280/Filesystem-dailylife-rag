"""Ollama-backed answer generation for chat requests."""

import asyncio
import logging
import re
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.core.config import settings
from app.core.prompts import CHAT_AGENT_PROMPT, CHAT_SEARCH_PLANNER_PROMPT
from app.services.ai.model_preferences import ModelRole, get_model_name_async
from app.services.ai.ollama_client import (
    OllamaClient,
    OllamaOutputLimitError,
    OllamaTimeoutError,
    OllamaTransientError,
)

logger = logging.getLogger("memory_rag.chat_agent")

GENERATION_ATTEMPTS = 2
ANSWER_CONTEXT_LIMIT = 16384
GENERATION_TIMEOUT_SECONDS = 175
SEARCH_PLAN_TIMEOUT_SECONDS = 20
SEARCH_PLAN_TOKEN_LIMIT = 512
RETRY_DELAY_SECONDS = 1
SOURCE_CITATION = re.compile(r"\[(S\d+(?:\s*,\s*S\d+)*)\]")
SOURCE_ID = re.compile(r"\bS\d+\b")
SOURCE_FOOTER = re.compile(r"(?im)^[ \t]*SOURCE_IDS[ \t]*:[ \t]*([^\r\n]*)[ \t]*$")
NO_EVIDENCE_LINE = re.compile(
    r"(?im)^([ \t]*(?:\d+[.)]|[-*+])[ \t]*)"
    r"(?:\*\*|__|\x60)?NO_EVIDENCE(?:\*\*|__|\x60)?[.!]?[ \t]*$"
)
NO_EVIDENCE_MESSAGE = (
    "The available information is insufficient to answer this question."
)


class EmptyAgentResponseError(RuntimeError):
    """Raised when the agent returns no usable answer."""


@dataclass(frozen=True, slots=True)
class GroundedAnswer:
    answer: str
    source_ids: list[str]


@dataclass(frozen=True, slots=True)
class PlannedSearch:
    query: str
    purpose: Literal["requested", "context"]
    include_full_section: bool


@dataclass(frozen=True, slots=True)
class SearchPlan:
    queries: list[PlannedSearch]
    same_document: bool


class _PlannedSearchPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: str = Field(min_length=2, max_length=240)
    purpose: Literal["requested", "context"]
    include_full_section: bool


class _SearchPlanPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    queries: list[_PlannedSearchPayload] = Field(max_length=5)
    same_document: bool


def _parse_grounded_answer(
    raw_answer: str, allowed_source_ids: set[str]
) -> GroundedAnswer:
    if not isinstance(raw_answer, str):
        raise EmptyAgentResponseError("The chat agent returned no text response")

    answer = raw_answer.strip()
    if not answer:
        raise EmptyAgentResponseError("The chat agent returned an empty response")
    footer_values = SOURCE_FOOTER.findall(answer)
    answer = SOURCE_FOOTER.sub("", answer).strip()
    footer_ids: list[str] = []
    for value in footer_values:
        ids = SOURCE_ID.findall(value)
        if re.sub(r"[\s,]+", "", SOURCE_ID.sub("", value)):
            raise EmptyAgentResponseError(
                "The chat agent returned an invalid source ID footer"
            )
        footer_ids.extend(ids)

    inline_ids = [
        source_id.strip()
        for group in SOURCE_CITATION.findall(answer)
        for source_id in group.split(",")
    ]
    source_ids = list(dict.fromkeys([*footer_ids, *inline_ids]))
    if answer == "NO_EVIDENCE" and not source_ids:
        return GroundedAnswer(
            answer=NO_EVIDENCE_MESSAGE,
            source_ids=[],
        )
    answer = SOURCE_CITATION.sub("", answer)
    nonempty_lines = [line for line in answer.splitlines() if line.strip()]
    markers_only = bool(nonempty_lines) and all(
        NO_EVIDENCE_LINE.fullmatch(line) for line in nonempty_lines
    )
    if (not source_ids and not markers_only) or not allowed_source_ids.issuperset(
        source_ids
    ):
        raise EmptyAgentResponseError(
            "The chat agent returned missing or invalid citations"
        )

    answer = NO_EVIDENCE_LINE.sub(
        lambda match: f"{match[1].rstrip()} {NO_EVIDENCE_MESSAGE}", answer
    )
    answer = re.sub(r"[ \t]+([,.;:!?])", r"\1", answer)
    answer = re.sub(r"(?m)^[ \t]+", "", answer)
    answer = re.sub(r"\n{3,}", "\n\n", answer).strip()
    if not answer:
        raise EmptyAgentResponseError("The chat agent returned no answer text")
    return GroundedAnswer(answer=answer, source_ids=source_ids)


def _parse_search_plan(raw_plan: str) -> SearchPlan:
    if not isinstance(raw_plan, str):
        raise EmptyAgentResponseError("The chat planner returned no text response")

    text = raw_plan.strip()
    if text.startswith(("```json\n", "```\n")) and text.endswith("```"):
        text = text.split("\n", 1)[1][:-3].strip()
    try:
        payload = _SearchPlanPayload.model_validate_json(text)
    except ValidationError as exc:
        raise EmptyAgentResponseError(
            "The chat planner returned an invalid search plan"
        ) from exc

    queries: list[PlannedSearch] = []
    seen_queries: set[str] = set()
    for item in payload.queries:
        query = " ".join(item.query.split())
        if len(query) < 2:
            raise EmptyAgentResponseError(
                "The chat planner returned a search phrase that was too short"
            )
        key = query.casefold()
        if key not in seen_queries:
            seen_queries.add(key)
            queries.append(
                PlannedSearch(
                    query=query,
                    purpose=item.purpose,
                    include_full_section=item.include_full_section,
                )
            )
    return SearchPlan(queries=queries, same_document=payload.same_document)


async def plan_searches(
    question: str,
    client: OllamaClient | None = None,
    *,
    timeout_seconds: float = SEARCH_PLAN_TIMEOUT_SECONDS,
) -> SearchPlan:
    """Turn a chat question into a few validated, focused retrieval queries."""
    prompt = CHAT_SEARCH_PLANNER_PROMPT.format(question=question)
    ollama_client = client or OllamaClient(base_url=settings.inference_url)
    started = asyncio.get_running_loop().time()
    async with asyncio.timeout(timeout_seconds):
        model_name = await get_model_name_async(ModelRole.ANSWER)
        raw_plan = await ollama_client.generate_async(
            model=model_name,
            prompt=prompt,
            num_ctx=4096,
            num_predict=SEARCH_PLAN_TOKEN_LIMIT,
            response_format=_SearchPlanPayload.model_json_schema(),
        )
    plan = _parse_search_plan(raw_plan)
    logger.info(
        "Chat search plan completed model=%s requested=%d context=%d same_document=%s elapsed_seconds=%.2f",
        model_name,
        sum(item.purpose == "requested" for item in plan.queries),
        sum(item.purpose == "context" for item in plan.queries),
        plan.same_document,
        asyncio.get_running_loop().time() - started,
    )
    return plan


async def generate_answer(
    question: str,
    references: list[dict[str, str]],
    client: OllamaClient | None = None,
    *,
    coverage: str = "",
    timeout_seconds: float = GENERATION_TIMEOUT_SECONDS,
    trace_id: str | None = None,
    attempts: int = GENERATION_ATTEMPTS,
) -> GroundedAnswer:
    """Use all selected evidence to write a single cited Markdown answer."""
    blocks: list[str] = []
    for item in references:
        label = f"[{item['source_id']}]"
        if title := item.get("document_title"):
            label += f" {title}"
        if document_id := item.get("document_id"):
            label += f" | Document {document_id}"
        if page_number := item.get("page_number"):
            label += f" | Page {page_number}"
        if section := item.get("section_title"):
            label += f" | Section: {section}"
        blocks.append(f"{label}\n{item['text']}")
    reference = "\n\n".join(blocks)
    allowed_source_ids = {item["source_id"] for item in references}
    prompt = CHAT_AGENT_PROMPT.format(
        question=question,
        reference=reference,
        coverage=coverage,
    )

    # Estimate input conservatively for multilingual OCR, including source labels.
    input_token_estimate = (len(prompt.encode("utf-8")) + 1) // 2
    output_capacity = max(256, ANSWER_CONTEXT_LIMIT - input_token_estimate - 512)
    source_bytes = len(reference.encode("utf-8"))
    output_budget = min(output_capacity, max(768, source_bytes // 2 + 512))
    ollama_client = client or OllamaClient(base_url=settings.inference_url)
    try:
        async with asyncio.timeout(timeout_seconds):
            model_name = await get_model_name_async(ModelRole.ANSWER)
            for attempt in range(1, attempts + 1):
                logger.info(
                    "Generating chat answer model=%s attempt=%d references=%d "
                    "source_bytes=%d num_predict=%d",
                    model_name,
                    attempt,
                    len(references),
                    source_bytes,
                    output_budget,
                )
                try:
                    raw_answer = await ollama_client.generate_async(
                        model=model_name,
                        prompt=prompt,
                        num_ctx=ANSWER_CONTEXT_LIMIT,
                        num_predict=output_budget,
                        require_complete=True,
                        trace_id=trace_id,
                        stage="final_answer" if trace_id else None,
                    )
                    answer = _parse_grounded_answer(raw_answer, allowed_source_ids)
                except (
                    EmptyAgentResponseError,
                    OllamaOutputLimitError,
                    OllamaTransientError,
                ) as exc:
                    if attempt == attempts:
                        raise
                    if isinstance(exc, OllamaOutputLimitError):
                        if output_budget == output_capacity:
                            raise
                        output_budget = output_capacity
                    elif isinstance(exc, EmptyAgentResponseError):
                        prompt += (
                            "\n\nReply in Markdown with citations using the exact "
                            "source labels above. If there is no evidence, reply NO_EVIDENCE."
                        )
                    logger.warning(
                        "Retrying chat answer model=%s attempt=%d error=%s: %s",
                        model_name,
                        attempt,
                        type(exc).__name__,
                        exc,
                    )
                    await asyncio.sleep(RETRY_DELAY_SECONDS)
                else:
                    logger.info(
                        "Chat answer generation completed model=%s attempt=%d output_chars=%d",
                        model_name,
                        attempt,
                        len(answer.answer),
                    )
                    return answer
    except TimeoutError as exc:
        raise OllamaTimeoutError(
            "Chat answer generation exceeded its time budget"
        ) from exc
    raise EmptyAgentResponseError("The chat agent did not complete an answer")
