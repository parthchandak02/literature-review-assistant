"""Gate overrides saved before approval land as human_override rows and come back in the summary."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from src.db.database import get_db
from src.web.app import _active_runs, app
from src.web.state import _RunRecord

_SEED = [
    "INSERT INTO workflows (workflow_id, topic, config_hash, status) VALUES (:wf, 'Topic', 'hash', 'awaiting_review')",
    "INSERT INTO papers (paper_id, title, authors, source_database) VALUES ('p1', 'Paper 1', '[]', 'openalex')",
    "INSERT INTO screening_decisions (workflow_id, paper_id, stage, decision, reason, reviewer_type, confidence)"
    " VALUES (:wf, 'p1', 'title_abstract', 'include', 'AI says relevant', 'reviewer_a', 0.9)",
    "INSERT INTO dual_screening_results (workflow_id, paper_id, stage, agreement, final_decision)"
    " VALUES (:wf, 'p1', 'title_abstract', 1, 'include')",
]
_HUMAN_ROWS = "SELECT COUNT(*) FROM screening_decisions WHERE reviewer_type = 'human_override'"


@pytest.mark.asyncio
async def test_saved_override_shows_in_summary_and_clears(tmp_path: Path) -> None:
    run_id, db_path = "run-save-overrides", str(tmp_path / "runtime.db")
    async with get_db(db_path) as db:
        for sql in _SEED:
            await db.execute(sql, {"wf": "wf-save"})
        await db.commit()
    record = _RunRecord(run_id=run_id, topic="Topic")
    record.db_path, record.workflow_id, record.run_root = db_path, "wf-save", str(tmp_path)
    _active_runs[run_id] = record
    url = f"/api/run/{run_id}"
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            with (
                patch("src.web.routers.screening_review._lifecycle_coordinator.start_resume", AsyncMock()) as resume,
                patch("src.screening.criteria_refinement.refine_criteria_from_corrections", AsyncMock()) as refine,
            ):
                body = {"overrides": [{"paper_id": "p1", "decision": "exclude", "reason": "wrong population"}]}
                assert (await client.put(f"{url}/screening-overrides", json=body)).status_code == 200
                resume.assert_not_awaited()
                refine.assert_not_awaited()

            paper = (await client.get(f"{url}/screening-summary")).json()["papers"][0]
            assert (paper["decision"], paper["reason"], paper["decided_by"]) == (
                "exclude",
                "wrong population",
                "human_override",
            )
            assert (paper["ai_decision"], paper["ai_reason"]) == ("include", "AI says relevant")

            assert (await client.put(f"{url}/screening-overrides", json={"cleared": ["p1"]})).status_code == 200
            async with get_db(db_path) as db, db.execute(_HUMAN_ROWS) as cur:
                assert (await cur.fetchone())[0] == 0
            paper = (await client.get(f"{url}/screening-summary")).json()["papers"][0]
            assert (paper["decision"], paper["decided_by"]) == ("include", "reviewer_a")
    finally:
        _active_runs.pop(run_id, None)
