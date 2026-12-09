"""Coverage regressions using a historical APPI fixture and deterministic model stubs."""

import asyncio
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.services.chat import coverage
from app.services.chat.agent import _parse_grounded_answer
from app.services.rag.chat import QuerySearchResults
from app.api.routes.chat import _resolve_chat_sources


pytestmark = pytest.mark.unit


QUESTION = (
    "When did the APPI originally come into force, and when was it substantially revised? "
    "What is the sole national data protection authority in Japan? Can the APPI apply to "
    "foreign companies that do not have an office in Japan? What types of information "
    "require special care under the APPI? As of October 2019, which jurisdiction did the "
    "PPC recognise as having equivalent standards, and when did this recognition take effect?"
)
EVIDENCE = (
    (9, 1, "The APPI came into force in 2005 and was substantially revised in 2017."),
    (10, 2, "The PPC is Japan's sole national data protection authority."),
    (
        11,
        3,
        "The APPI applies when a foreign company collects personal information from individuals "
        "in Japan in connection with providing them goods or services.",
    ),
    (
        12,
        1,
        "Special care includes race, creed, social status, medical history, criminal record, "
        "and victim status.",
    ),
    (
        13,
        0,
        "The European Union was recognised as equivalent, effective 23 January 2019.",
    ),
)


def _match(page, chunk, text, *, document="appi"):
    return {
        "id": f"{document}:{page}:{chunk}",
        "score": 0.67,
        "payload": {
            "document_id": document,
            "workspace_id": "workspace",
            "page_number": page,
            "chunk_index": chunk,
            "text": text,
        },
    }


def _steady_deadline():
    return asyncio.get_running_loop().time() + 180


def test_appi_missing_planner_spans_and_recovery(monkeypatch):
    """A valid but incomplete five-phrase plan must still resolve EU and its date."""
    spans = coverage._spans(QUESTION)
    targets = {
        "R1": (9, "2005"),
        "R2": (9, "2017"),
        "R3": (10, "PPC"),
        "R4": (
            11,
            "Yes, for collection from individuals in Japan when providing goods or services.",
        ),
        "R5": (
            12,
            "Race, creed, social status, medical history, criminal record and victim status.",
        ),
        "R6": (13, "European Union"),
        "R7": (13, "23 January 2019"),
    }
    queries = []
    reviews = []

    async def fake_model(schema, instructions, data, *, stage, **kwargs):
        if stage == "plan_extract":
            return schema(
                fields=[
                    coverage._FieldPlan(
                        span=index,
                        anchor=span,
                        field=span,
                        query=span,
                        constraints="",
                        same_document_group="",
                        depends_on=[],
                        full_section=False,
                    )
                    for index, span in enumerate(spans[:5], 1)
                ]
            )
        if stage not in {"evidence_initial", "evidence_recovery"}:
            return None
        reviews.append(stage)
        results = {}
        for identity, field in data["requested_fields"].items():
            page, answer = targets[identity]
            if identity == "R7" and stage == "evidence_initial":
                continue
            source = next(
                source
                for sid in field["candidate_sources"]
                if (source := data["sources"][sid])["page_number"] == str(page)
            )
            results[identity] = coverage._Resolution(
                status="supported",
                answer=answer,
                missing="",
                evidence=[
                    coverage._Support(source=source["source_id"], quote=source["text"])
                ],
            )
        return schema(results=results)

    async def fake_search(specs, workspace, **kwargs):
        results = []
        for spec in specs:
            queries.append((spec.purpose, spec.query))
            if spec.purpose == "original":
                rows = [_match(*row) for row in EVIDENCE[:-1]]
                rows += [
                    _match(20 + i, 0, f"General APPI passage {i}.") for i in range(8)
                ]
                rows.append(_match(*EVIDENCE[-1]))
            elif spec.purpose == "R7":
                rows = [_match(99, 0, "Another law came into effect in January.")]
            else:
                page = targets[spec.purpose][0]
                rows = [_match(*row) for row in EVIDENCE if row[0] == page]
            results.append(QuerySearchResults(spec.purpose, spec.query, rows))
        return results

    monkeypatch.setattr(coverage, "_ask", fake_model)
    monkeypatch.setattr(coverage, "search_data_many", fake_search)
    answer, matches = asyncio.run(
        coverage.answer_with_coverage(
            QUESTION, "workspace", top_k=20, deadline=None, trace_id="appi-regression"
        )
    )
    assert all(value in answer for _, value in targets.values())
    assert "could not verify completely" not in answer
    assert sorted(m["payload"]["page_number"] for m in matches) == [9, 10, 11, 12, 13]
    assert {purpose for purpose, _ in queries} >= {"R6", "R7", "original"}
    assert "evidence_recovery" in reviews


@pytest.mark.parametrize("number", [1, 7, 18, 30, 31])
def test_planner_failure_preserves_and_accounts_for_spans(monkeypatch, number):
    async def no_plan(*args, **kwargs):
        return None

    async def run():
        return await coverage._plan(question, _steady_deadline(), "fixture")

    monkeypatch.setattr(coverage, "_ask", no_plan)
    monkeypatch.setattr(coverage.settings, "CHAT_COVERAGE_MAX_REQUIREMENTS", 30)
    question = " ".join(f"What is the requirement for item {i}?" for i in range(number))
    requirements, skipped = asyncio.run(run())
    assert len(requirements) == min(number, 30)
    assert len(skipped) == max(0, number - 30)
    assert [r.id for r in requirements] == [f"R{i + 1}" for i in range(min(number, 30))]


def test_query_budget_and_duplicate_associations(monkeypatch):
    async def search(specs, workspace, **kwargs):
        assert len(specs) == 1
        return [
            QuerySearchResults(specs[0].purpose, specs[0].query, [_match(*EVIDENCE[0])])
        ]

    async def run():
        retrieval = coverage.Retrieval("workspace", 20, "fixture")
        await retrieval.search(
            [
                ("R1", "APPI original date"),
                ("R2", "APPI  original date"),
                ("R3", "authority"),
            ],
            _steady_deadline(),
        )
        return retrieval

    monkeypatch.setattr(coverage.settings, "CHAT_COVERAGE_MAX_SEARCHES", 1)
    monkeypatch.setattr(coverage, "search_data_many", search)
    retrieval = asyncio.run(run())
    assert retrieval.remaining == 0 and len(retrieval.matches) == 1
    assert (
        retrieval.searches["R1", "APPI original date"]
        is retrieval.searches["R2", "APPI  original date"]
    )
    assert ("R3", "authority") not in retrieval.searches


def test_evidence_requires_an_exact_quote_from_an_allowed_source():
    retrieval = coverage.Retrieval("workspace", 20, "fixture")
    key = retrieval.store(_match(*EVIDENCE[-1]))
    assert key
    field = coverage.Requirement("R1", 1, "When?", "Effective date", "date")
    result = coverage._Resolution(
        status="supported",
        answer="23 January 2019",
        evidence=[coverage._Support(source="S1", quote="effective 22 January 2019")],
        missing="",
    )
    coverage._apply_resolution(field, result, {"S1": key}, retrieval)
    assert not field.evidence
    result.evidence[0].quote = "effective 23 January 2019"
    coverage._apply_resolution(field, result, {}, retrieval)
    assert not field.evidence
    coverage._apply_resolution(field, result, {"S1": key}, retrieval)
    assert field.evidence == [(key, "effective 23 January 2019")]


def test_conflicts_are_distinct_from_missing_and_request_budget():
    fields = [
        coverage.Requirement(
            "R1",
            1,
            "When?",
            "Date",
            "date",
            group="report",
            evidence=[(("first", 1, 0), "May 2020")],
            status="supported",
        ),
        coverage.Requirement(
            "R2",
            2,
            "Name?",
            "Name",
            "name",
            group="report",
            evidence=[(("second", 1, 0), "Apples")],
            status="supported",
        ),
        coverage.Requirement("R3", 3, "Where?", "Place", "place", status="no_hits"),
        coverage.Requirement("R4", 4, "Why?", "Reason", "reason", status="budget"),
    ]
    coverage._constrain_groups(fields)
    notes = "\n".join(coverage._unresolved(fields, ["Item 5"]))
    assert "sources for this detail conflict" in notes
    assert "no matching passage" in notes
    assert "request's budget" in notes and "Item 5" in notes


def test_japanese_and_english_discriminating_terms():
    assert coverage._spans("登録番号は何ですか？会社名は何ですか？") == [
        "登録番号は何ですか？",
        "会社名は何ですか？",
    ]
    assert "登録" in coverage._terms("登録番号")
    assert "equivalent" in coverage._terms("Which equivalent standards apply?")


def test_partial_search_batch_keeps_successes_and_retries_failed_phrase(monkeypatch):
    calls = []

    async def search(specs, workspace, **kwargs):
        calls.append([spec.purpose for spec in specs])
        return [
            QuerySearchResults(spec.purpose, spec.query, [_match(*EVIDENCE[0])])
            for spec in specs
            if spec.purpose != "R2" or len(calls) > 1
        ]

    async def run():
        retrieval = coverage.Retrieval("workspace", 20, "fixture")
        await retrieval.search(
            [("R1", "force date"), ("R2", "revision date")], _steady_deadline()
        )
        assert retrieval.searches["R1", "force date"]
        assert retrieval.searches["R2", "revision date"] is None
        await retrieval.search(
            [("R2", "APPI substantial revision")], _steady_deadline(), recovery=True
        )
        return retrieval

    monkeypatch.setattr(coverage, "search_data_many", search)
    retrieval = asyncio.run(run())
    assert retrieval.searches["R2", "APPI substantial revision"]
    assert calls == [["R1", "R2"], ["R2"]]


def test_neighbour_lookup_stays_in_document_and_reuses_page_cache(monkeypatch):
    calls = []

    def chunks(workspace, doc, page, collection):
        calls.append((workspace, doc, page))
        return [_match(page, 0, f"Section page {page}", document=doc)["payload"]]

    async def run():
        retrieval = coverage.Retrieval("workspace", 20, "fixture")
        key = retrieval.store(_match(4, 1, "Section begins", document="one"))
        assert key
        hit = coverage.Hit(key, "section", "dense", 1, 0.7)
        pages = await retrieval.adjacent(hit, _steady_deadline(), section=True)
        await retrieval.adjacent(hit, _steady_deadline(), section=True)
        return pages

    monkeypatch.setattr(coverage, "document_page_chunks", chunks)
    assert {hit.key[:2] for hit in asyncio.run(run())} == {("one", 4), ("one", 5)}
    assert calls == [("workspace", "one", 4), ("workspace", "one", 5)]


def test_evidence_model_is_constrained_to_its_groups_field_ids(monkeypatch):
    class Client:
        async def generate_async(self, **kwargs):
            results = kwargs["response_format"]["properties"]["results"]
            assert set(results["properties"]) == {"R5", "R7"}
            assert results["required"] == ["R5", "R7"]
            assert results["additionalProperties"] is False
            return (
                '{"results":{"R5":{"status":"insufficient","answer":"","evidence":[]},'
                '"R7":{"status":"insufficient","answer":"","evidence":[]}}}'
            )

    async def model(role):
        return "test-model"

    monkeypatch.setattr(coverage, "OllamaClient", Client)
    monkeypatch.setattr(coverage, "get_model_name_async", model)
    resolved = asyncio.run(
        coverage._ask(
            coverage._Resolutions,
            "Check this group.",
            {},
            stage="evidence_initial",
            trace_id="fixture",
            timeout=1,
            required_ids=("R5", "R7"),
        )
    )
    assert resolved and set(resolved.results) == {"R5", "R7"}


def test_legacy_internal_markers_in_numbered_replies_are_rendered():
    answer = _parse_grounded_answer(
        "1. AirMobility Inc.\n3) **NO_EVIDENCE** [S1]\n10.NO_EVIDENCE\nSOURCE_IDS: S1",
        {"S1"},
    )
    assert answer.source_ids == ["S1"]
    assert "NO_EVIDENCE" not in answer.answer
    assert (
        "1. AirMobility Inc." in answer.answer and "10. The available" in answer.answer
    )
    all_missing = _parse_grounded_answer("1. NO_EVIDENCE\n2. NO_EVIDENCE", set())
    assert all_missing.answer.count("insufficient") == 2


def test_numbered_coverage_preserves_documents_and_readable_status(monkeypatch):
    question = (
        "1. What are the two distribution checks?\n"
        "2. What is the title of the handbook displayed in the image?\n"
        "10.Which partner participated in the tests?"
    )
    snippets = {
        "R1": _match(
            1, 0, "Check exclusivity and product restrictions.", document="rights"
        ),
        "R2": _match(
            1,
            0,
            "See the Handbook for Unmanned Aircraft Registration.",
            document="regulations",
        ),
        "R3": _match(
            1,
            0,
            "Beyond Vision participated through its partner AirMobility.",
            document="tests",
        ),
    }

    async def search(specs, workspace, **kwargs):
        return [
            QuerySearchResults(spec.purpose, spec.query, [snippets[spec.purpose]])
            for spec in specs
            if spec.purpose in snippets
        ]

    async def model(schema, instructions, data, *, stage, **kwargs):
        assert stage == "evidence_initial"
        return schema(
            results={
                identity: coverage._Resolution(
                    status="supported",
                    answer=ref["text"],
                    evidence=[
                        coverage._Support(source=ref["source_id"], quote=ref["text"])
                    ],
                )
                for identity, field in data["requested_fields"].items()
                for ref in [
                    data["sources"][source]
                    for source in field["candidate_sources"]
                    if data["sources"][source]["text"]
                    == snippets[identity]["payload"]["text"]
                ][:1]
            }
        )

    def no_more_chunks(*args):
        return []

    monkeypatch.setattr(coverage, "_ask", model)
    monkeypatch.setattr(coverage, "search_data_many", search)
    monkeypatch.setattr(coverage, "document_page_chunks", no_more_chunks)
    result, matches = asyncio.run(
        coverage.answer_with_coverage(
            question, "workspace", top_k=20, deadline=None, trace_id="numbered"
        )
    )
    assert "**1.** Check exclusivity" in result
    assert "**2.** I couldn't verify what the image shows" in result
    assert "**10.** Beyond Vision participated" in result
    assert {match["payload"]["document_id"] for match in matches} == {"rights", "tests"}


def test_image_title_requires_an_explicit_image_description():
    retrieval = coverage.Retrieval("workspace", 20, "fixture")
    caption = "Book cover: Handbook for Unmanned Aircraft Registration"
    key = retrieval.store(_match(1, 0, caption))
    assert key
    question = "What is the title of the handbook displayed in the image?"
    requirement = coverage.Requirement("R1", 1, question, "Title", question)
    result = coverage._Resolution(
        status="supported",
        answer="Handbook for Unmanned Aircraft Registration",
        evidence=[coverage._Support(source="S1", quote=caption)],
    )
    coverage._apply_resolution(requirement, result, {"S1": key}, retrieval)
    assert requirement.status == "supported"


def test_single_lookup_uses_one_search_and_one_model_call(monkeypatch):
    calls = []
    evidence = _match(9, 1, "The APPI came into force in 2005.")

    async def search(specs, workspace, **kwargs):
        calls.append(("search", len(specs)))
        return [QuerySearchResults(specs[0].purpose, specs[0].query, [evidence])]

    async def model(schema, instructions, data, *, stage, **kwargs):
        calls.append((stage, len(data["requested_fields"])))
        return schema(
            results={
                "R1": coverage._Resolution(
                    status="supported",
                    answer="The APPI came into force in 2005.",
                    evidence=[
                        coverage._Support(
                            source="E1", quote=evidence["payload"]["text"]
                        )
                    ],
                )
            }
        )

    monkeypatch.setattr(coverage, "_ask", model)
    monkeypatch.setattr(coverage, "search_data_many", search)
    answer, matches = asyncio.run(
        coverage.answer_with_coverage(
            "When did the APPI come into force?",
            "workspace",
            top_k=20,
            deadline=None,
            trace_id="single",
        )
    )
    assert answer == evidence["payload"]["text"] and matches == [evidence]
    assert calls == [("search", 1), ("evidence_initial", 1)]


def test_full_section_recovers_continuation_only_when_needed(monkeypatch):
    start = _match(1, 0, "1. Confirm the workspace.")
    end = _match(2, 0, "2. Register the document.")
    page_calls = []
    stages = []

    async def search(specs, workspace, **kwargs):
        return [QuerySearchResults(specs[0].purpose, specs[0].query, [start])]

    def pages(workspace, doc, page, collection):
        page_calls.append(page)
        return [end["payload"]] if page == 2 else [start["payload"]]

    async def model(schema, instructions, data, *, stage, **kwargs):
        stages.append(stage)
        sources = data["sources"]
        return schema(
            results={
                "R1": coverage._Resolution(
                    status="supported",
                    answer="\n".join(source["text"] for source in sources.values()),
                    continues=stage == "evidence_initial",
                    evidence=[
                        coverage._Support(source=sid, quote=source["text"])
                        for sid, source in sources.items()
                    ],
                )
            }
        )

    monkeypatch.setattr(coverage, "_ask", model)
    monkeypatch.setattr(coverage, "search_data_many", search)
    monkeypatch.setattr(coverage, "document_page_chunks", pages)
    answer, matches = asyncio.run(
        coverage.answer_with_coverage(
            "What are all the steps in the checklist?",
            "workspace",
            top_k=20,
            deadline=None,
            trace_id="section",
        )
    )
    assert "Confirm the workspace" in answer and "Register the document" in answer
    assert page_calls == [1, 2] and stages == ["evidence_initial", "evidence_recovery"]
    assert [match["payload"]["page_number"] for match in matches] == [1, 2]


def test_citations_batch_preserves_order_dedup_and_split_preference():
    workspace, first, second, child = (uuid4() for _ in range(4))
    preferred, fallback, regional = (uuid4() for _ in range(3))
    translation = [uuid4() for _ in range(6)]
    db = AsyncMock()
    db.execute.return_value = [
        (child, first, 4, fallback, "EN", translation[0]),
        (child, first, 4, fallback, "JP", translation[1]),
        (first, None, 4, preferred, "EN", translation[2]),
        (first, None, 4, preferred, "JP", translation[3]),
        (second, None, 8, regional, "EN", translation[4]),
        (second, None, 8, regional, "JP", translation[5]),
    ]
    matches = [
        {
            "payload": {
                "workspace_id": workspace,
                "document_id": document,
                "page_number": page,
            }
        }
        for document, page in [(second, 8), (first, 4), (second, 8)]
    ]
    sources = asyncio.run(_resolve_chat_sources(matches, workspace, db))
    db.execute.assert_awaited_once()
    assert [(s.document_id, s.page_number) for s in sources] == [
        (second, 8),
        (first, 4),
    ]
    assert [s.english_markdown_id for s in sources] == [translation[4], translation[2]]
