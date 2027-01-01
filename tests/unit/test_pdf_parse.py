"""Unit tests for PDF parsing helpers."""

from __future__ import annotations

import asyncio
import sys

import pytest

from src.search import pdf_parse
from src.search.pdf_parse import (
    is_binary_garbage,
    is_html_bytes,
    is_pdf_bytes,
    parse_pdf_bytes,
    parse_pdf_bytes_async,
    path_is_valid_pdf,
    validated_full_text,
)


def test_is_pdf_bytes_and_html_detection() -> None:
    assert is_pdf_bytes(b"%PDF-1.4\n" + b"x" * 100) is True
    assert is_pdf_bytes(b"x" * 200) is False
    assert is_pdf_bytes(None) is False
    assert is_html_bytes(b"<!DOCTYPE html><html>") is True
    assert is_html_bytes(b"%PDF-1.4") is False


def test_path_is_valid_pdf(tmp_path) -> None:
    good = tmp_path / "paper.pdf"
    good.write_bytes(b"%PDF-1.4 fake")
    bad = tmp_path / "fake.pdf"
    bad.write_text("<!DOCTYPE html>")
    assert path_is_valid_pdf(good) is True
    assert path_is_valid_pdf(bad) is False


def test_parse_pdf_bytes_rejects_tiny_payload() -> None:
    assert parse_pdf_bytes(b"") == ""
    assert parse_pdf_bytes(b"x" * 50) == ""


def test_parse_pdf_bytes_latin1_fallback_on_invalid_pdf() -> None:
    body = b"plain text payload " * 20
    text = parse_pdf_bytes(body, max_chars=500)
    assert text
    assert "plain text payload" in text


def test_is_binary_garbage_rejects_pdf_header() -> None:
    assert is_binary_garbage("%PDF-1.4 binary") is True
    assert is_binary_garbage("Normal academic prose with sufficient printable content.") is False


def test_is_binary_garbage_keeps_non_ascii_prose() -> None:
    """Full text in non-Latin scripts is prose, not a failed PDF decode."""
    chinese = "本研究评估了数字登记系统对疫苗接种覆盖率的影响，共纳入240名参与者。" * 30
    cyrillic = "Исследование показало рост охвата вакцинацией с 61% до 84% среди детей." * 20
    assert is_binary_garbage(chinese) is False
    assert validated_full_text(chinese) == chinese
    assert is_binary_garbage(cyrillic) is False
    assert is_binary_garbage(bytes(range(256)).decode("latin-1") * 20) is True


def test_validated_full_text_rejects_garbage() -> None:
    assert validated_full_text("%PDF-1.4\x00\x01") == ""
    prose = "Coverage increased from 61% to 84% across 240 participants. " * 5
    assert validated_full_text(prose) == prose


def test_parse_pdf_bytes_max_chars_truncation() -> None:
    body = b"readable prose " * 200
    text = parse_pdf_bytes(body, max_chars=100)
    assert len(text) <= 100


def test_parse_pdf_bytes_valid_minimal_pdf() -> None:
    fitz = pytest.importorskip("fitz")
    doc = fitz.open()
    page = doc.new_page()
    page.insert_text((72, 72), "Sample academic paper text for unit testing. " * 30)
    pdf_bytes = doc.tobytes()
    doc.close()
    assert len(pdf_bytes) >= 100
    text = parse_pdf_bytes(pdf_bytes, max_chars=8000)
    assert "Sample academic paper text" in text


@pytest.mark.asyncio
async def test_parse_pdf_bytes_async_returns_text() -> None:
    body = b"async readable payload " * 30
    text = await parse_pdf_bytes_async(body, max_chars=500)
    assert "async readable payload" in text


@pytest.mark.asyncio
async def test_parse_pdf_bytes_async_does_not_block_event_loop() -> None:
    body = b"concurrent payload " * 40

    async def _tick() -> int:
        await asyncio.sleep(0)
        return 1

    results = await asyncio.gather(
        parse_pdf_bytes_async(body, max_chars=400),
        _tick(),
        _tick(),
    )
    assert "concurrent payload" in results[0]


def _table_pdf(label: str, pages: int = 6) -> bytes:
    """A PDF with text and ruled tables, which is what breaks when two are read at once."""
    fitz = pytest.importorskip("fitz")
    doc = fitz.open()
    for number in range(pages):
        page = doc.new_page()
        for line in range(20):
            page.insert_text(
                (72, 60 + line * 14), f"{label} page {number} line {line}: fall rates dropped after training."
            )
        for row in range(8):
            for col in range(4):
                cell = fitz.Rect(72 + col * 100, 380 + row * 24, 172 + col * 100, 404 + row * 24)
                page.draw_rect(cell)
                page.insert_text((cell.x0 + 4, cell.y0 + 15), f"{label}-{row}-{col}")
    data = doc.tobytes()
    doc.close()
    return data


@pytest.mark.asyncio
async def test_pdfs_requested_together_read_the_same_as_one_by_one() -> None:
    bodies = [_table_pdf(f"study{index}") for index in range(8)]
    expected = [parse_pdf_bytes(body) for body in bodies]
    assert all(f"study{index} page 5" in text for index, text in enumerate(expected))

    broken = b"%PDF-1.7\n" + bytes(range(256)) * 20
    results = await asyncio.gather(*(parse_pdf_bytes_async(body) for body in [*bodies[:4], broken, *bodies[4:]]))

    assert results[4] == ""
    assert results[:4] + results[5:] == expected


@pytest.mark.asyncio
async def test_stuck_pdf_is_stopped_and_the_next_one_is_read(monkeypatch: pytest.MonkeyPatch) -> None:
    body = _table_pdf("next", pages=1)
    with monkeypatch.context() as patch:
        patch.setattr(pdf_parse, "_reader_command", [sys.executable, "-c", "import time; time.sleep(60)"])
        patch.setattr(pdf_parse, "PDF_READ_TIMEOUT_SECONDS", 0.5)
        assert await asyncio.wait_for(parse_pdf_bytes_async(body), timeout=10) == ""
    assert "next page 0" in await parse_pdf_bytes_async(body)


@pytest.mark.asyncio
async def test_crashed_reader_returns_no_text(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pdf_parse, "_reader_command", [sys.executable, "-c", "import os; os.abort()"])
    assert await parse_pdf_bytes_async(_table_pdf("crash", pages=1)) == ""


def test_parse_pdf_bytes_stops_at_max_chars_with_the_same_text() -> None:
    body = _table_pdf("long")
    full = parse_pdf_bytes(body, max_chars=10**9)
    assert parse_pdf_bytes(body, max_chars=1500) == full[:1500]
