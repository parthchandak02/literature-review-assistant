from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.models.papers import CandidatePaper
from src.search.pdf_retrieval import PDFRetrievalResult, PDFRetriever


def _paper() -> CandidatePaper:
    return CandidatePaper(
        paper_id="p-1",
        title="Test paper",
        authors=["A Author"],
        year=2024,
        source_database="test",
        doi="10.1000/test",
        url="https://example.org/article",
    )


@pytest.mark.asyncio
async def test_retrieve_maps_403_to_reason_code():
    retriever = PDFRetriever()

    async def _fake_fetch_full_text(**kwargs):  # type: ignore[no-untyped-def]
        diagnostics = kwargs.get("diagnostics")
        if isinstance(diagnostics, list):
            diagnostics.append("PublisherDirect: HTTP 403 for https://example.org/file.pdf")
        from src.extraction.table_extraction import FullTextResult

        return FullTextResult(text="", source="abstract")

    with patch("src.fulltext.fetch_full_text", new=AsyncMock(side_effect=_fake_fetch_full_text)):
        result = await retriever.retrieve(_paper())

    assert result.success is False
    assert result.reason_code == "publisher_403"
    assert any("HTTP 403" in d for d in result.diagnostics)


@pytest.mark.asyncio
async def test_retrieve_batch_timeout_reason_code():
    retriever = PDFRetriever()
    with patch.object(retriever, "retrieve", new=AsyncMock(side_effect=TimeoutError())):
        results, summary = await retriever.retrieve_batch([_paper()], per_paper_timeout=1, concurrency=1)
    assert summary.failed == 1
    assert results["p-1"].reason_code == "timeout"


@pytest.mark.asyncio
async def test_retrieve_batch_normalizes_unexpected_exception():
    retriever = PDFRetriever()
    with patch.object(retriever, "retrieve", new=AsyncMock(side_effect=RuntimeError("boom"))):
        results, summary = await retriever.retrieve_batch([_paper()], per_paper_timeout=1, concurrency=1)
    assert summary.failed == 1
    assert results["p-1"].reason_code == "unexpected_error"
    assert "boom" in (results["p-1"].error or "")


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("https://DOI.org/10.1186/s12909-025-06913-5", "10.1186/s12909-025-06913-5"),
        ("http://Dx.DOI.org/10.1186/s12909-025-06913-5", "10.1186/s12909-025-06913-5"),
        ("doi:10.1186/s12909-025-06913-5", "10.1186/s12909-025-06913-5"),
        ("DOI: 10.1186/s12909-025-06913-5", "10.1186/s12909-025-06913-5"),
        ("https://doi.org/10.1186/s12909-025-06913-5", "10.1186/s12909-025-06913-5"),
        ("10.1186/s12909-025-06913-5", "10.1186/s12909-025-06913-5"),
        ("", ""),
    ],
)
def test_bare_doi_strips_mixed_case_resolver_and_doi_label(raw: str, expected: str) -> None:
    """Unpaywall/S2 need a bare token; mixed-case hosts and doi: labels must not leak."""
    assert PDFRetriever._bare_doi(raw) == expected


def test_infer_reason_code_cookie_wall() -> None:
    reason = PDFRetriever._infer_reason_code(
        "abstract",
        diagnostics=["LandingPage: redirected to /action/cookieAbsent"],
        error=None,
    )
    assert reason == "cookie_wall"


def test_infer_reason_code_metadata_only_endpoint() -> None:
    reason = PDFRetriever._infer_reason_code(
        "abstract",
        diagnostics=["Resolver: metadata-only endpoint for https://api.elsevier.com/content/abstract/scopus_id/1"],
        error=None,
    )
    assert reason == "metadata_only_endpoint"


@pytest.mark.asyncio
async def test_retrieve_pdf_parse_failed_on_corrupt_pdf_bytes():
    retriever = PDFRetriever()

    async def _fake_fetch_full_text(**kwargs):  # type: ignore[no-untyped-def]
        from src.extraction.table_extraction import FullTextResult

        return FullTextResult(
            text="",
            source="unpaywall",
            pdf_bytes=b"%PDF-1.4\x00\x01 corrupt binary payload " * 80,
        )

    with patch("src.fulltext.fetch_full_text", new=AsyncMock(side_effect=_fake_fetch_full_text)):
        result = await retriever.retrieve(_paper())

    assert result.success is False
    assert result.reason_code == "pdf_parse_failed"


@pytest.mark.asyncio
async def test_retrieve_parses_pdf_bytes_successfully():
    fitz = pytest.importorskip("fitz")
    doc = fitz.open()
    page = doc.new_page()
    page.insert_text((72, 72), "Recovered full text from PDF bytes. " * 40)
    pdf_bytes = doc.tobytes()
    doc.close()
    retriever = PDFRetriever()
    prose = "Recovered full text from PDF bytes. " * 40

    async def _fake_fetch_full_text(**kwargs):  # type: ignore[no-untyped-def]
        from src.extraction.table_extraction import FullTextResult

        return FullTextResult(text=prose, source="unpaywall", pdf_bytes=pdf_bytes)

    with patch("src.fulltext.fetch_full_text", new=AsyncMock(side_effect=_fake_fetch_full_text)):
        result = await retriever.retrieve(_paper())

    assert result.success is True
    assert "Recovered full text" in result.full_text


@pytest.mark.asyncio
async def test_retrieve_batch_stall_watchdog_marks_pending_as_timeout():
    retriever = PDFRetriever()
    paper = _paper()
    monotonic_values = iter([0.0, 0.0, 120.0, 120.0])

    async def _never_complete(_paper: CandidatePaper) -> PDFRetrievalResult:
        await asyncio.sleep(3600)
        return PDFRetrievalResult(paper_id=_paper.paper_id, success=True)

    async def _wait_no_progress(pending, **kwargs):  # type: ignore[no-untyped-def]
        return set(), set(pending)

    with (
        patch.object(retriever, "retrieve", new=AsyncMock(side_effect=_never_complete)),
        patch("src.search.pdf_retrieval.asyncio.wait", side_effect=_wait_no_progress),
        patch("src.search.pdf_retrieval.time.monotonic", side_effect=lambda: next(monotonic_values)),
    ):
        results, summary = await retriever.retrieve_batch(
            [paper],
            per_paper_timeout=5,
            concurrency=1,
        )

    assert summary.failed == 1
    assert results[paper.paper_id].reason_code == "timeout"
    assert "stall watchdog" in (results[paper.paper_id].error or "")


def _build_long_pdf_bytes() -> tuple[bytes, str]:
    """Create a multi-page PDF with >2,500 chars and a marker well past 1,000 chars."""
    fitz = pytest.importorskip("fitz")
    marker = "RESULTS_SECTION_MARKER_BEYOND_1000_CHARS"
    doc = fitz.open()
    page1 = doc.new_page()
    intro = "Introduction paragraph with background clinical context and study design details. " * 25
    page1.insert_textbox(fitz.Rect(50, 50, 545, 790), intro)
    page2 = doc.new_page()
    results_body = f"{marker} " + ("Outcome data and statistical findings across cohorts. " * 20)
    page2.insert_textbox(fitz.Rect(50, 50, 545, 790), results_body)
    pdf_bytes = doc.tobytes()
    doc.close()
    return pdf_bytes, marker


def _mock_aiohttp_session(responses: list[tuple[int, bytes, dict | None]]):
    """Build an aiohttp.ClientSession mock returning sequential (status, body, json_payload) responses."""
    queue = list(responses)

    def _get_side_effect(*_args, **_kwargs):
        status, body, json_payload = queue.pop(0)
        resp = MagicMock()
        resp.status = status
        resp.headers = {"Content-Type": "application/pdf" if json_payload is None else "application/json"}
        resp.read = AsyncMock(return_value=body)
        if json_payload is not None:
            resp.json = AsyncMock(return_value=json_payload)
        cm = MagicMock()
        cm.__aenter__ = AsyncMock(return_value=resp)
        cm.__aexit__ = AsyncMock(return_value=None)
        return cm

    session = MagicMock()
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=None)
    session.get = MagicMock(side_effect=_get_side_effect)
    return session


@pytest.mark.asyncio
async def test_arxiv_pdf_retrieval_does_not_truncate_at_1000_chars():
    """arXiv PDF fetch + PDFRetriever must preserve full text beyond 1000 chars."""
    pdf_bytes, marker = _build_long_pdf_bytes()
    paper = CandidatePaper(
        paper_id="arxiv-1",
        title="Long arXiv Preprint",
        authors=["A Author"],
        year=2025,
        source_database="arxiv",
        url="https://arxiv.org/abs/2501.00001",
    )

    with (
        patch(
            "src.fulltext.retrieval.aiohttp.ClientSession", return_value=_mock_aiohttp_session([(200, pdf_bytes, None)])
        ),
        patch("src.fulltext.retrieval._quick_citation_pdf_url", new=AsyncMock(return_value=None)),
        patch("src.fulltext.retrieval._resolve_doi_from_url_crossref", new=AsyncMock(return_value="")),
        patch("src.fulltext.retrieval._resolve_landing_page", new=AsyncMock(return_value=None)),
    ):
        result = await PDFRetriever().retrieve(paper)

    assert result.success is True
    assert result.source == "arxiv_pdf"
    assert len(result.full_text) > 1500
    assert marker in result.full_text


@pytest.mark.asyncio
async def test_biorxiv_pdf_does_not_truncate_at_1000_chars():
    """bioRxiv/medRxiv PDF tier must parse full text beyond 1000 chars."""
    from src.fulltext.retrieval import _fetch_biorxiv_medrxiv

    pdf_bytes, marker = _build_long_pdf_bytes()
    with patch(
        "src.fulltext.retrieval.aiohttp.ClientSession",
        return_value=_mock_aiohttp_session([(200, pdf_bytes, None)]),
    ):
        result = await _fetch_biorxiv_medrxiv("10.1101/2025.01.01.123456")

    assert result is not None
    assert result.source == "biorxiv_medrxiv_pdf"
    assert len(result.text) > 1500
    assert marker in result.text


@pytest.mark.asyncio
async def test_openalex_content_pdf_does_not_truncate_at_1000_chars(monkeypatch: pytest.MonkeyPatch):
    """OpenAlex Content PDF tier must parse full text beyond 1000 chars."""
    from src.fulltext.retrieval import _fetch_openalex_content

    monkeypatch.setenv("OPENALEX_API_KEY", "test-oa-key")
    pdf_bytes, marker = _build_long_pdf_bytes()
    work_json = {"content_urls": {"pdf": "https://content.openalex.org/works/W123.pdf"}}
    session = _mock_aiohttp_session([(200, b"", work_json), (200, pdf_bytes, None)])
    with patch("src.fulltext.retrieval.aiohttp.ClientSession", return_value=session):
        result = await _fetch_openalex_content("10.1000/oa-paper")

    assert result is not None
    assert result.source == "openalex_content"
    assert len(result.text) > 1500
    assert marker in result.text


@pytest.mark.asyncio
async def test_crossref_links_pdf_does_not_truncate_at_1000_chars():
    """Crossref links PDF tier must parse full text beyond 1000 chars."""
    from src.fulltext.retrieval import _fetch_crossref_links

    pdf_bytes, marker = _build_long_pdf_bytes()
    cr_json = {
        "message": {
            "link": [
                {
                    "URL": "https://publisher.example.org/paper.pdf",
                    "content-type": "application/pdf",
                    "intended-application": "text-mining",
                }
            ]
        }
    }
    session = _mock_aiohttp_session([(200, b"", cr_json), (200, pdf_bytes, None)])
    with patch("src.fulltext.retrieval.aiohttp.ClientSession", return_value=session):
        result = await _fetch_crossref_links("10.1000/cr-paper")

    assert result is not None
    assert result.source == "crossref_link"
    assert len(result.text) > 1500
    assert marker in result.text
