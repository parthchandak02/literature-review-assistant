"""Screening decisions and cohort membership repository."""

from __future__ import annotations

import logging

import aiosqlite

from src.models import (
    CohortMembershipRecord,
    ExclusionReason,
    PrimaryStudyStatus,
    PrismaAutomationStep,
    ReviewerType,
    ScreeningDecision,
    ScreeningDecisionType,
)

_NON_PRIMARY_EXTRACTION_STATUSES = (
    PrimaryStudyStatus.SECONDARY_REVIEW.value,
    PrimaryStudyStatus.PROTOCOL_ONLY.value,
    PrimaryStudyStatus.NON_EMPIRICAL.value,
)

_AUTOMATED_REVIEWER_TYPES = (ReviewerType.KEYWORD_FILTER.value, ReviewerType.BATCH_RANKER.value)
_KEYWORD_RANKING_REASONS = frozenset({ExclusionReason.LOW_RELEVANCE_SCORE.value, ExclusionReason.KEYWORD_FILTER.value})

_logger = logging.getLogger(__name__)


def classify_automation_step(
    reviewer_type: str | None,
    exclusion_reason: str | None,
    reason: str | None,
) -> PrismaAutomationStep:
    """Map one automated title/abstract exclusion row to its PRISMA automation step."""
    code = (exclusion_reason or "").strip().lower()
    if reviewer_type == ReviewerType.BATCH_RANKER.value or code == ExclusionReason.BATCH_SCREENED_LOW.value:
        return PrismaAutomationStep.BATCH_PRERANKER
    if (reason or "").strip().lower().startswith("metadata pre-filter"):
        return PrismaAutomationStep.METADATA_FILTER
    if code in _KEYWORD_RANKING_REASONS:
        return PrismaAutomationStep.KEYWORD_RANKING
    return PrismaAutomationStep.RULE_PREFILTER


class ScreeningRepo:
    def __init__(self, db: aiosqlite.Connection):
        self.db = db

    async def save_screening_decision(
        self,
        workflow_id: str,
        stage: str,
        decision: ScreeningDecision,
    ) -> None:
        await self.db.execute(
            """
            INSERT INTO screening_decisions (
                workflow_id, paper_id, stage, decision, reason, exclusion_reason,
                reviewer_type, confidence
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(workflow_id, paper_id, stage, reviewer_type) DO UPDATE SET
                decision = excluded.decision,
                reason = excluded.reason,
                exclusion_reason = excluded.exclusion_reason,
                confidence = excluded.confidence,
                created_at = CURRENT_TIMESTAMP
            """,
            (
                workflow_id,
                decision.paper_id,
                stage,
                decision.decision.value,
                decision.reason,
                decision.exclusion_reason.value if decision.exclusion_reason else None,
                decision.reviewer_type.value,
                decision.confidence,
            ),
        )
        await self.db.commit()

    async def save_dual_screening_result(
        self,
        workflow_id: str,
        paper_id: str,
        stage: str,
        agreement: bool,
        final_decision: ScreeningDecisionType,
        adjudication_needed: bool,
    ) -> None:
        await self.db.execute(
            """
            INSERT INTO dual_screening_results (
                workflow_id, paper_id, stage, agreement, final_decision, adjudication_needed
            ) VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(workflow_id, paper_id, stage) DO UPDATE SET
                agreement=excluded.agreement,
                final_decision=excluded.final_decision,
                adjudication_needed=excluded.adjudication_needed
            """,
            (
                workflow_id,
                paper_id,
                stage,
                1 if agreement else 0,
                final_decision.value,
                1 if adjudication_needed else 0,
            ),
        )
        await self.db.commit()

    async def get_prisma_screening_counts(self, workflow_id: str) -> tuple[int, int, int, int, int, dict[str, int]]:
        """Return (records_screened, records_excluded_screening, reports_sought,
        reports_not_retrieved, reports_assessed, reports_excluded_with_reasons).

        When skip_fulltext_if_no_pdf=true, papers whose full text could not be
        retrieved are excluded with ExclusionReason.NO_FULL_TEXT at the fulltext
        stage.  PRISMA 2020 item 17 requires these to appear in "Reports not
        retrieved", NOT in "Reports excluded with reasons" (they were never
        assessed for eligibility -- they were simply unreachable).

        ft_assessed and ft_excluded are adjusted to exclude the not-retrieved
        papers so the caller's PRISMA arithmetic remains consistent:
            reports_sought == reports_not_retrieved + reports_assessed
        """
        ta_screened = 0
        ta_excluded = 0
        ft_sought = 0
        ft_assessed = 0
        ft_excluded = 0
        exclusion_reasons: dict[str, int] = {}
        cohort_counts_available = False

        cursor = await self.db.execute(
            """
            SELECT stage, final_decision, COUNT(*)
            FROM dual_screening_results
            WHERE workflow_id = ?
              AND final_decision != 'batch_screened_low'
            GROUP BY stage, final_decision
            """,
            (workflow_id,),
        )
        for stage, decision, cnt in await cursor.fetchall():
            c = int(cnt)
            if stage == "title_abstract":
                ta_screened += c
                if decision == "exclude":
                    ta_excluded += c
                elif decision == "include":
                    ft_sought += c
            elif stage == "fulltext":
                ft_assessed += c
                if decision == "exclude":
                    ft_excluded += c

        # Reasons are tallied only for papers whose FINAL fulltext decision is
        # exclude (dual_screening_results, which human overrides also update),
        # so a reviewer's exclude vote on an ultimately included paper never
        # contributes a reason, and each finally excluded paper contributes
        # exactly one. Keeps sum(reasons) == ft_excluded.
        reason_cursor = await self.db.execute(
            """
            WITH final_excluded AS (
                SELECT paper_id
                FROM dual_screening_results
                WHERE workflow_id = ? AND stage = 'fulltext' AND final_decision = 'exclude'
            ),
            ranked_reasons AS (
                SELECT
                    sd.paper_id,
                    COALESCE(NULLIF(TRIM(sd.exclusion_reason), ''), 'other') AS exclusion_reason,
                    CASE sd.reviewer_type
                        WHEN 'human_override' THEN 0
                        WHEN 'adjudicator' THEN 1
                        WHEN 'reviewer_a' THEN 2
                        WHEN 'reviewer_b' THEN 3
                        ELSE 4
                    END AS reviewer_priority,
                    sd.created_at,
                    sd.id
                FROM screening_decisions sd
                JOIN final_excluded fe ON fe.paper_id = sd.paper_id
                WHERE sd.workflow_id = ? AND sd.stage = 'fulltext' AND sd.decision = 'exclude'
            ),
            primary_reasons AS (
                SELECT paper_id, exclusion_reason
                FROM (
                    SELECT
                        paper_id,
                        exclusion_reason,
                        ROW_NUMBER() OVER (
                            PARTITION BY paper_id
                            ORDER BY reviewer_priority ASC, datetime(created_at) DESC, id DESC
                        ) AS rn
                    FROM ranked_reasons
                )
                WHERE rn = 1
            )
            SELECT COALESCE(pr.exclusion_reason, 'other'), COUNT(*)
            FROM final_excluded fe
            LEFT JOIN primary_reasons pr ON pr.paper_id = fe.paper_id
            GROUP BY COALESCE(pr.exclusion_reason, 'other')
            """,
            (workflow_id, workflow_id),
        )
        for reason, cnt in await reason_cursor.fetchall():
            key = str(reason).strip().lower().replace(" ", "_") if reason else "other"
            exclusion_reasons[key] = exclusion_reasons.get(key, 0) + int(cnt)

        cohort_cursor = await self.db.execute(
            """
            SELECT
                COUNT(DISTINCT CASE
                    WHEN fulltext_status IN ('assessed', 'not_retrieved') THEN paper_id
                    ELSE NULL
                END) AS reports_sought,
                COUNT(DISTINCT CASE
                    WHEN fulltext_status = 'not_retrieved' THEN paper_id
                    ELSE NULL
                END) AS reports_not_retrieved,
                COUNT(DISTINCT CASE
                    WHEN fulltext_status = 'assessed' THEN paper_id
                    ELSE NULL
                END) AS reports_assessed
            FROM study_cohort_membership
            WHERE workflow_id = ?
            """,
            (workflow_id,),
        )
        cohort_row = await cohort_cursor.fetchone()
        if cohort_row and cohort_row[0] is not None and int(cohort_row[0]) > 0:
            cohort_counts_available = True
            ft_sought = int(cohort_row[0])
            reports_not_retrieved = int(cohort_row[1] or 0)
            ft_assessed = int(cohort_row[2] or 0)
        else:
            # Sparse fulltext rows: derive not-retrieved from adjudicator/reviewer
            # decisions (PRISMA item 17), not from the exclusion-reason tally.
            not_retrieved_cursor = await self.db.execute(
                """
                SELECT COUNT(DISTINCT paper_id)
                FROM screening_decisions
                WHERE workflow_id = ? AND stage = 'fulltext'
                  AND decision = 'exclude'
                  AND REPLACE(LOWER(TRIM(COALESCE(exclusion_reason, ''))), ' ', '_') = 'no_full_text'
                """,
                (workflow_id,),
            )
            nr_row = await not_retrieved_cursor.fetchone()
            reports_not_retrieved = int(nr_row[0] or 0) if nr_row else 0
            reports_not_retrieved = max(reports_not_retrieved, exclusion_reasons.pop("no_full_text", 0))
            ft_assessed = max(0, ft_assessed - reports_not_retrieved)
            ft_excluded = max(0, ft_excluded - reports_not_retrieved)
        exclusion_reasons.pop("no_full_text", None)
        expected_assessed = max(0, ft_sought - reports_not_retrieved)
        if not cohort_counts_available and expected_assessed > ft_assessed:
            ft_assessed = expected_assessed

        return ta_screened, ta_excluded, ft_sought, reports_not_retrieved, ft_assessed, exclusion_reasons

    async def get_prisma_automation_steps(self, workflow_id: str) -> dict[str, PrismaAutomationStep]:
        """Map each record removed by automation before reviewer screening to its step.

        A record counts once, under its latest automated title/abstract exclusion,
        when it never received a reviewer, adjudicator or human decision.
        """
        placeholders = ",".join("?" for _ in _AUTOMATED_REVIEWER_TYPES)
        cursor = await self.db.execute(
            f"""
            WITH reviewed AS (
                SELECT DISTINCT paper_id
                FROM screening_decisions
                WHERE workflow_id = ? AND stage = 'title_abstract'
                  AND reviewer_type NOT IN ({placeholders})
            ),
            automated AS (
                SELECT
                    paper_id,
                    reviewer_type,
                    exclusion_reason,
                    reason,
                    ROW_NUMBER() OVER (PARTITION BY paper_id ORDER BY id DESC) AS rn
                FROM screening_decisions
                WHERE workflow_id = ? AND stage = 'title_abstract'
                  AND decision = 'exclude'
                  AND reviewer_type IN ({placeholders})
                  AND paper_id NOT IN (SELECT paper_id FROM reviewed)
            )
            SELECT paper_id, reviewer_type, exclusion_reason, reason
            FROM automated
            WHERE rn = 1
            """,
            (workflow_id, *_AUTOMATED_REVIEWER_TYPES, workflow_id, *_AUTOMATED_REVIEWER_TYPES),
        )
        return {
            str(paper_id): classify_automation_step(reviewer_type, exclusion_reason, reason)
            for paper_id, reviewer_type, exclusion_reason, reason in await cursor.fetchall()
        }

    async def get_prisma_automation_breakdown(self, workflow_id: str) -> dict[PrismaAutomationStep, int]:
        """Per-step counts of records removed by automation tools (PRISMA 2020)."""
        breakdown: dict[PrismaAutomationStep, int] = {}
        for step in (await self.get_prisma_automation_steps(workflow_id)).values():
            breakdown[step] = breakdown.get(step, 0) + 1
        return breakdown

    async def get_processed_paper_ids(self, workflow_id: str, stage: str) -> set[str]:
        cursor = await self.db.execute(
            """
            SELECT DISTINCT paper_id
            FROM screening_decisions
            WHERE workflow_id = ? AND stage = ?
            """,
            (workflow_id, stage),
        )
        rows = await cursor.fetchall()
        return {str(row[0]) for row in rows}

    async def resolve_canonical_included_paper_ids(self, workflow_id: str) -> tuple[set[str], str]:
        """Resolve product-facing synthesis-included paper IDs with documented precedence."""
        cohort_ids = await self.get_synthesis_included_paper_ids(workflow_id)
        if cohort_ids:
            return cohort_ids, "study_cohort_membership_synthesis_included_primary"

        primary_extraction_ids = await self._get_primary_extraction_paper_ids(workflow_id)
        if primary_extraction_ids:
            return primary_extraction_ids, "extraction_records_primary"

        dual_ids = await self._get_dual_fulltext_include_ids(workflow_id)
        if dual_ids:
            return dual_ids, "dual_screening_results_fulltext"

        return set(), "none"

    async def get_included_paper_ids(self, workflow_id: str) -> set[str]:
        """Paper IDs in canonical synthesis cohort (matches PRISMA included count)."""
        ids, _ = await self.resolve_canonical_included_paper_ids(workflow_id)
        return ids

    async def _get_dual_fulltext_include_ids(self, workflow_id: str) -> set[str]:
        cursor = await self.db.execute(
            """
            SELECT paper_id FROM dual_screening_results
            WHERE workflow_id = ? AND stage = 'fulltext' AND final_decision IN ('include', 'uncertain')
            """,
            (workflow_id,),
        )
        rows = await cursor.fetchall()
        return {str(row[0]) for row in rows}

    async def _get_primary_extraction_paper_ids(self, workflow_id: str) -> set[str]:
        """Primary empirical extraction survivors (excludes secondary/protocol/non-empirical)."""
        cursor = await self.db.execute(
            """
            SELECT DISTINCT paper_id
            FROM extraction_records
            WHERE workflow_id = ?
              AND primary_study_status NOT IN (?, ?, ?)
            """,
            (workflow_id, *_NON_PRIMARY_EXTRACTION_STATUSES),
        )
        rows = await cursor.fetchall()
        return {str(row[0]) for row in rows}

    async def upsert_cohort_membership(self, record: CohortMembershipRecord) -> None:
        """Create or update one canonical cohort membership row."""
        await self.db.execute(
            """
            INSERT INTO study_cohort_membership (
                workflow_id,
                paper_id,
                screening_status,
                fulltext_status,
                synthesis_eligibility,
                exclusion_reason_code,
                source_phase
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(workflow_id, paper_id) DO UPDATE SET
                screening_status = excluded.screening_status,
                fulltext_status = excluded.fulltext_status,
                synthesis_eligibility = excluded.synthesis_eligibility,
                exclusion_reason_code = excluded.exclusion_reason_code,
                source_phase = excluded.source_phase,
                updated_at = CURRENT_TIMESTAMP
            """,
            (
                record.workflow_id,
                record.paper_id,
                record.screening_status,
                record.fulltext_status,
                record.synthesis_eligibility,
                record.exclusion_reason_code,
                record.source_phase,
            ),
        )
        await self.db.commit()

    async def bulk_upsert_cohort_memberships(self, records: list[CohortMembershipRecord]) -> None:
        """Batch upsert canonical cohort rows in one transaction."""
        if not records:
            return
        await self.db.executemany(
            """
            INSERT INTO study_cohort_membership (
                workflow_id,
                paper_id,
                screening_status,
                fulltext_status,
                synthesis_eligibility,
                exclusion_reason_code,
                source_phase
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(workflow_id, paper_id) DO UPDATE SET
                screening_status = excluded.screening_status,
                fulltext_status = excluded.fulltext_status,
                synthesis_eligibility = excluded.synthesis_eligibility,
                exclusion_reason_code = excluded.exclusion_reason_code,
                source_phase = excluded.source_phase,
                updated_at = CURRENT_TIMESTAMP
            """,
            [
                (
                    record.workflow_id,
                    record.paper_id,
                    record.screening_status,
                    record.fulltext_status,
                    record.synthesis_eligibility,
                    record.exclusion_reason_code,
                    record.source_phase,
                )
                for record in records
            ],
        )
        await self.db.commit()

    async def get_synthesis_included_paper_ids(self, workflow_id: str) -> set[str]:
        """Return paper_ids that are canonical synthesis-included."""
        cursor = await self.db.execute(
            """
            SELECT paper_id
            FROM study_cohort_membership
            WHERE workflow_id = ? AND synthesis_eligibility = 'included_primary'
            """,
            (workflow_id,),
        )
        rows = await cursor.fetchall()
        return {str(row[0]) for row in rows}

    async def has_automated_fulltext_screening(self, workflow_id: str) -> bool:
        """True when full-text screening produced any non-human decision for this workflow."""
        cursor = await self.db.execute(
            """
            SELECT 1 FROM screening_decisions
            WHERE workflow_id = ? AND stage = 'fulltext' AND reviewer_type != 'human_override'
            LIMIT 1
            """,
            (workflow_id,),
        )
        return await cursor.fetchone() is not None

    async def get_latest_ai_decision(self, workflow_id: str, paper_id: str) -> str | None:
        """Most recent non-human screening decision for a paper, full-text stage first."""
        cursor = await self.db.execute(
            """
            SELECT decision FROM screening_decisions
            WHERE workflow_id = ? AND paper_id = ? AND reviewer_type != 'human_override'
            ORDER BY CASE stage WHEN 'fulltext' THEN 0 ELSE 1 END, datetime(created_at) DESC, id DESC
            LIMIT 1
            """,
            (workflow_id, paper_id),
        )
        row = await cursor.fetchone()
        return str(row[0]) if row else None

    async def apply_human_overrides(
        self,
        workflow_id: str,
        overrides: list[tuple[str, str, str | None]],
    ) -> str:
        """Apply (paper_id, decision, reason) human overrides idempotently; return the stage written.

        Overrides land on the stage the resume cohort is resolved from: full-text
        when automated full-text screening ran, otherwise title/abstract. Writing
        full-text rows for only the overridden papers would make resume treat
        them as the whole cohort and drop every other title/abstract include.
        """
        stage = "fulltext" if await self.has_automated_fulltext_screening(workflow_id) else "title_abstract"
        for paper_id, decision, reason in overrides:
            await self.db.execute(
                """
                DELETE FROM screening_decisions
                WHERE workflow_id = ? AND paper_id = ? AND stage = ? AND reviewer_type = 'human_override'
                """,
                (workflow_id, paper_id, stage),
            )
            await self.db.execute(
                """
                INSERT INTO screening_decisions
                    (workflow_id, paper_id, stage, decision, reason, exclusion_reason, reviewer_type, confidence)
                VALUES (?, ?, ?, ?, ?, NULL, 'human_override', 1.0)
                """,
                (workflow_id, paper_id, stage, decision, reason or "human override"),
            )
            await self.db.execute(
                """
                INSERT INTO dual_screening_results
                    (workflow_id, paper_id, stage, agreement, final_decision, adjudication_needed)
                VALUES (?, ?, ?, 1, ?, 0)
                ON CONFLICT(workflow_id, paper_id, stage) DO UPDATE SET
                    final_decision = excluded.final_decision,
                    agreement = excluded.agreement,
                    adjudication_needed = excluded.adjudication_needed
                """,
                (workflow_id, paper_id, stage, decision),
            )
        return stage

    async def clear_human_overrides(self, workflow_id: str, paper_ids: list[str]) -> None:
        """Delete human overrides and restore each overridden final decision to the best AI decision."""
        args = [(workflow_id, paper_id) for paper_id in paper_ids]
        await self.db.executemany(
            """
            UPDATE dual_screening_results AS d SET final_decision = COALESCE((
                SELECT s.decision FROM screening_decisions s
                WHERE s.workflow_id = d.workflow_id AND s.paper_id = d.paper_id AND s.stage = d.stage
                  AND s.reviewer_type != 'human_override'
                ORDER BY CASE s.reviewer_type WHEN 'adjudicator' THEN 1 WHEN 'reviewer_a' THEN 2
                         WHEN 'reviewer_b' THEN 3 ELSE 4 END, datetime(s.created_at) DESC, s.id DESC
                LIMIT 1), d.final_decision)
            WHERE d.workflow_id = ? AND d.paper_id = ? AND EXISTS (
                SELECT 1 FROM screening_decisions h WHERE h.workflow_id = d.workflow_id
                  AND h.paper_id = d.paper_id AND h.stage = d.stage AND h.reviewer_type = 'human_override')
            """,
            args,
        )
        # A stage the override alone created has no AI decision to fall back on.
        await self.db.executemany(
            """
            DELETE FROM dual_screening_results AS d WHERE d.workflow_id = ? AND d.paper_id = ? AND NOT EXISTS (
                SELECT 1 FROM screening_decisions s WHERE s.workflow_id = d.workflow_id
                  AND s.paper_id = d.paper_id AND s.stage = d.stage AND s.reviewer_type != 'human_override')
              AND EXISTS (
                SELECT 1 FROM screening_decisions h WHERE h.workflow_id = d.workflow_id
                  AND h.paper_id = d.paper_id AND h.stage = d.stage AND h.reviewer_type = 'human_override')
            """,
            args,
        )
        await self.db.executemany(
            "DELETE FROM screening_decisions WHERE workflow_id = ? AND paper_id = ? AND reviewer_type = 'human_override'",
            args,
        )

    async def get_title_abstract_include_ids(self, workflow_id: str) -> set[str]:
        """Paper IDs that passed title/abstract screening (include or uncertain).

        Used on resume to recover pre-crash screening decisions that were persisted
        but not returned by screen_batch (which skips already-processed papers).
        """
        cursor = await self.db.execute(
            """
            SELECT paper_id FROM dual_screening_results
            WHERE workflow_id = ? AND stage = 'title_abstract'
              AND final_decision IN ('include', 'uncertain')
            """,
            (workflow_id,),
        )
        rows = await cursor.fetchall()
        return {str(row[0]) for row in rows}

    async def get_fulltext_final_decisions(self, workflow_id: str) -> dict[str, str]:
        """Return paper_id -> final fulltext decision from dual screening results."""
        cursor = await self.db.execute(
            """
            SELECT paper_id, final_decision
            FROM dual_screening_results
            WHERE workflow_id = ? AND stage = 'fulltext'
            """,
            (workflow_id,),
        )
        rows = await cursor.fetchall()
        return {str(paper_id): str(decision) for paper_id, decision in rows}

    async def get_fulltext_not_retrieved_ids(self, workflow_id: str) -> set[str]:
        """Return paper_ids excluded at fulltext due to no_full_text."""
        cursor = await self.db.execute(
            """
            SELECT DISTINCT paper_id
            FROM screening_decisions
            WHERE workflow_id = ?
              AND stage = 'fulltext'
              AND decision = 'exclude'
              AND lower(COALESCE(exclusion_reason, '')) = 'no_full_text'
            """,
            (workflow_id,),
        )
        rows = await cursor.fetchall()
        return {str(row[0]) for row in rows}

    async def get_screening_summary(self, workflow_id: str) -> list[tuple[str, str, str, str]]:
        """Return (paper_id, stage, final_decision, rationale) for screening summary table."""
        cursor = await self.db.execute(
            """
            SELECT dsr.paper_id, dsr.stage, dsr.final_decision,
                   (SELECT sd.reason FROM screening_decisions sd
                    WHERE sd.workflow_id = dsr.workflow_id
                      AND sd.paper_id = dsr.paper_id
                      AND sd.stage = dsr.stage
                      AND sd.decision = dsr.final_decision
                    LIMIT 1) as rationale
            FROM dual_screening_results dsr
            WHERE dsr.workflow_id = ?
            ORDER BY dsr.stage, dsr.paper_id
            """,
            (workflow_id,),
        )
        rows = await cursor.fetchall()
        return [(str(r[0]), str(r[1]), str(r[2]), (r[3] or "")[:80]) for r in rows]
