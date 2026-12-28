"""Serve a stored papers/{paper_id}.pdf when the extraction manifest is missing."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest
import pytest_asyncio

from src.web.app import app


@pytest_asyncio.fixture()
async def client():
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


@pytest.mark.asyncio
async def test_paper_file_serves_stored_pdf_without_manifest(
    client: httpx.AsyncClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path = tmp_path / "runtime.db"
    db_path.write_bytes(b"")
    papers_dir = tmp_path / "papers"
    papers_dir.mkdir()
    pdf = b"%PDF-1.4 stored-pdf"
    (papers_dir / "p1.pdf").write_bytes(pdf)

    async def _resolve(_identifier: str, _run_root: str = "runs") -> str:
        return str(db_path)

    monkeypatch.setattr("src.web.routers.artifacts.resolve_runtime_db", _resolve)

    response = await client.get("/api/run/run-1/papers/p1/file")
    assert response.status_code == 200
    assert response.content.startswith(b"%PDF")
    missing = await client.get("/api/run/run-1/papers/p2/file")
    assert missing.status_code == 404
