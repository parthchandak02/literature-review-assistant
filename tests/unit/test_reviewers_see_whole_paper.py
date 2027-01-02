"""At the full-paper check every reviewer gets the whole text, or a person is asked to look."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from src.db.database import get_db
from src.db.repositories import WorkflowRepository
from src.fulltext.retrieval import FullTextResult
from src.llm.provider import LLMProvider
from src.models import CandidatePaper, ExclusionReason, ReviewConfig, ReviewType, SettingsConfig
from src.models.config import ScreeningConfig
from src.orchestration.runners.extraction_runner import _extraction_text
from src.screening import dual_screener, prompts
from src.screening.dual_screener import DualReviewerScreener
from src.search import pdf_parse
from src.search.pdf_parse import UNREAD_PAGES_MARKER, parse_pdf_bytes, parse_pdf_bytes_async
from src.search.pdf_retrieval import PDFRetriever

_ROLES = ("Reviewer A", "Reviewer B", "Adjudicator")


class _RecordingClient:
    """Fake model: keeps every prompt; A includes, B excludes, so the third reviewer is always asked."""

    def __init__(self) -> None:
        self.prompts: list[tuple[str, str]] = []

    async def complete_json(self, prompt: str, *, agent_name: str, model: str, temperature: float) -> str:
        role = next(role for role in _ROLES if f"Role: {role}" in prompt)
        self.prompts.append((role, prompt))
        answer = {"decision": "exclude" if role == "Reviewer B" else "include", "confidence": 0.9, "reasoning": role}
        if "Allowed paper_ids:" not in prompt:
            return json.dumps(answer)
        ids = prompt.rsplit("Allowed paper_ids:\n", 1)[1].split(", ")
        return json.dumps({"decisions": [{"paper_id": paper_id, **answer} for paper_id in ids]})


def _paper(paper_id: str) -> CandidatePaper:
    return CandidatePaper(
        paper_id=paper_id, title=f"Study {paper_id}", authors=["A"], source_database="openalex", abstract="word " * 400
    )


def _long_text(label: str, length: int) -> str:
    return (
        "".join(f"{label} sentence {number}.\n" for number in range(length // 10))[: length - 8 - len(label)]
        + f"{label} THE END"
    )


async def _screen(tmp_path, texts: dict[str, str], *, batch_size: int = 10, stage: str = "fulltext"):
    agents = {
        f"screening_{name}": {"model": "anthropic:test", "temperature": 0.1}
        for name in ("reviewer_a", "reviewer_b", "adjudicator")
    }
    settings = SettingsConfig(
        agents=agents,
        llm={"flash_rpm": 1000, "flash_lite_rpm": 1000, "pro_rpm": 500},
        screening=ScreeningConfig(
            reviewer_batch_size=batch_size, skip_fulltext_if_no_pdf=True, insufficient_content_min_words=0
        ),
    )
    review = ReviewConfig(
        research_question="rq",
        review_type=ReviewType.SYSTEMATIC,
        pico={"population": "p", "intervention": "i", "comparison": "c", "outcome": "o"},
        keywords=["k"],
        domain="d",
        scope="s",
        inclusion_criteria=["in"],
        exclusion_criteria=["out"],
        date_range_start=2015,
        date_range_end=2026,
        target_databases=["openalex"],
    )
    client = _RecordingClient()
    async with get_db(str(tmp_path / "run.db")) as db:
        repo = WorkflowRepository(db)
        await repo.create_workflow("wf", "topic", "hash")
        screener = DualReviewerScreener(repo, LLMProvider(settings, repo), review, settings, llm_client=client)
        decisions = await screener.screen_batch(
            "wf", stage, [_paper(paper_id) for paper_id in texts], full_text_by_paper=dict(texts)
        )
        cursor = await db.execute(
            "SELECT paper_id, actor, decision, rationale FROM decision_log WHERE decision_type = 'screening_text_seen'"
        )
        seen = {(row[0], row[1]): (int(row[2]), row[3]) for row in await cursor.fetchall()}
        counts = await repo.get_prisma_screening_counts("wf")
    return SimpleNamespace(
        prompts=client.prompts, decisions=decisions, seen=seen, counts=counts, coverage=screener.last_fulltext_coverage
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("batch_size", [0, 10])
async def test_all_three_reviewers_get_the_whole_text_of_each_paper(tmp_path, batch_size: int) -> None:
    texts = {"p1": _long_text("one", 141_575), "p2": _long_text("two", 6_497)}
    result = await _screen(tmp_path, texts, batch_size=batch_size)

    for label, text in texts.items():
        mine = [(role, prompt) for role, prompt in result.prompts if text in prompt]
        assert sorted(role for role, _ in mine) == sorted(_ROLES)
        other = next(other for name, other in texts.items() if name != label)
        assert not any(other in prompt for _, prompt in mine)
        for actor in ("reviewer_a", "reviewer_b", "adjudicator"):
            assert result.seen[(label, actor)] == (len(text), f"Saw the whole text, {len(text)} characters.")
    assert len(result.prompts) == 6


@pytest.mark.asyncio
async def test_a_text_too_long_for_the_model_is_recorded_as_shortened(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(prompts, "REVIEWER_TEXT_MAX_CHARS", 5_000)
    monkeypatch.setattr(dual_screener, "REVIEWER_TEXT_MAX_CHARS", 5_000)
    result = await _screen(tmp_path, {"p1": _long_text("big", 9_000)})

    assert all("shortened: first 5000 of 9000 characters" in prompt for _, prompt in result.prompts)
    assert len(result.seen) == 3
    assert set(result.seen.values()) == {(5_000, "shortened: 4000 of 9000 characters were not shown")}


@pytest.mark.asyncio
async def test_pages_that_could_not_be_read_are_recorded(tmp_path) -> None:
    text = _long_text("slow", 9_000) + f"\n\n{UNREAD_PAGES_MARKER} 11 to 24 in time]"
    result = await _screen(tmp_path, {"p1": text})
    assert {note for _, note in result.seen.values()} == {"shortened: LitReview could not read pages 11 to 24 in time"}


@pytest.mark.asyncio
@pytest.mark.parametrize("batch_size", [0, 10])
@pytest.mark.parametrize("text", ["", "x" * 1_000])
async def test_missing_or_very_short_text_goes_to_a_person(tmp_path, batch_size: int, text: str) -> None:
    result = await _screen(tmp_path, {"p1": text}, batch_size=batch_size)

    assert result.prompts == []
    (decision,) = result.decisions
    assert decision.exclusion_reason == ExclusionReason.NO_FULL_TEXT
    assert decision.reason.startswith("Needs a person to check")
    assert ("only 1000 characters" in decision.reason) is bool(text)
    _, _, _, not_retrieved, assessed, reasons = result.counts
    assert (not_retrieved, assessed, reasons) == (1, 0, {})
    assert result.coverage.failed == 1


@pytest.mark.asyncio
async def test_titles_and_abstracts_are_still_reviewed_ten_at_a_time(tmp_path) -> None:
    result = await _screen(tmp_path, {f"p{number}": "" for number in range(10)}, stage="title_abstract")
    assert [role for role, _ in result.prompts][:2] == ["Reviewer A", "Reviewer B"]
    assert result.seen == {}


def _pdf(pages: int) -> bytes:
    fitz = pytest.importorskip("fitz")
    doc = fitz.open()
    for number in range(pages):
        page = doc.new_page()
        for line in range(30):
            page.insert_text((72, 60 + line * 20), f"page {number} line {line}: fall rates dropped after training.")
    data = doc.tobytes()
    doc.close()
    return data


@pytest.mark.asyncio
async def test_a_long_pdf_is_read_to_its_last_line() -> None:
    body = _pdf(12)
    cut = parse_pdf_bytes(body, max_chars=3_000)
    whole = await parse_pdf_bytes_async(body, max_chars=3_000, whole=True)
    assert whole.startswith(cut)  # the part extraction uses has not changed
    for number in range(12):
        for line in range(30):
            assert whole.count(f"page {number} line {line}:") == 1


def test_a_pdf_too_slow_to_finish_says_which_pages_are_missing(monkeypatch) -> None:
    monkeypatch.setattr(pdf_parse, "WHOLE_PDF_BUDGET_SECONDS", -1.0)
    text = parse_pdf_bytes(_pdf(12), max_chars=3_000, whole=True)
    assert "page 1 line 29" in text
    assert text.endswith("to 12 in time]") and UNREAD_PAGES_MARKER in text


@pytest.mark.asyncio
@pytest.mark.parametrize("as_pdf", [False, True])
async def test_retriever_passes_on_everything(monkeypatch, as_pdf: bool) -> None:
    text = _long_text("source", 90_000)
    pages = _pdf(40)
    found = FullTextResult(text="", source="core_pdf", pdf_bytes=pages) if as_pdf else FullTextResult(text, "pmc")

    async def _fetch(**_kwargs):
        return found

    monkeypatch.setattr("src.fulltext.fetch_full_text", _fetch)
    paper = _paper("p1").model_copy(update={"doi": "10.1/x"})
    result = await PDFRetriever().retrieve(paper)
    if as_pdf:
        assert len(result.full_text) > 50_000 and "page 39 line 29" in result.full_text
    else:
        assert result.full_text == text


def test_extraction_still_uses_the_same_part_of_a_pdf() -> None:
    text = _long_text("pdf", 90_000)
    assert _extraction_text(FullTextResult(text, "pmc_pdf", b"%PDF")) == text[:32_000]
    assert _extraction_text(FullTextResult(text, "pmc")) == text
