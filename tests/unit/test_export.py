"""Unit tests for export package."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from src.db.database import get_db
from src.db.repositories import CitationRepository, WorkflowRepository
from src.export.bibtex_builder import build_bibtex, build_citekey_alias_map
from src.export.ieee_latex import _convert_citations, _convert_md_table_to_latex, _escape_latex, markdown_to_latex
from src.export.ieee_validator import validate_ieee
from src.export.markdown_refs import (
    FIGURE_DEFS,
    _normalize_subsection_heading_layout,
    build_acknowledgments_section,
    build_compact_study_table,
    build_credit_section,
    build_markdown_figures_section,
    build_picos_table,
    build_quality_assessment_coverage_table,
    convert_to_numbered_citations,
    generate_mmat_table,
    get_existing_figure_entries,
    get_latex_figure_paths,
)
from src.export.prisma_checklist import validate_prisma
from src.export.submission_packager import (
    _build_number_to_citekey,
    _copy_included_study_pdfs,
    _strict_export_unresolved_tokens,
)
from src.manuscript.contracts import (
    _extract_disclosed_included_counts,
    _hard_failure,
    run_manuscript_contracts,
)
from src.models import DomainExpertConfig, ReviewConfig, ReviewType


def test_build_bibtex_empty():
    assert build_bibtex([]) == "% No citations\n"


def test_build_bibtex_single():
    citations = [
        ("c1", "Paper1", "10.1234/xyz", "Test Title", '["Author A"]', 2024, "Journal X", None),
    ]
    out = build_bibtex(citations)
    assert "@article{Paper1," in out
    # build_bibtex wraps each title word in braces for case-preservation:
    # "Test Title" -> "{Test} {Title}"
    assert "Test" in out
    assert "Title" in out
    assert "2024" in out


def test_build_bibtex_sanitizes_space_citekey() -> None:
    citations = [
        (1, "Engineering Inclusiv", None, "A title", '["Smith A"]', 2024, "J", None),
    ]
    out = build_bibtex(citations)
    assert "@article{Engineering_Inclusiv," in out


def test_build_bibtex_replaces_internal_paper_key() -> None:
    citations = [
        (1, "Paper_709c9b2024", None, "Assistive Device Study", '["Atallah A"]', 2025, "J", None),
    ]
    out = build_bibtex(citations)
    assert "Paper_709c9b2024" not in out
    assert "@article{Atallah2025," in out


def test_build_bibtex_replaces_ref_numeric_placeholder_key() -> None:
    citations = [
        (1, "Ref141", None, "Assistive Device Study", '["Atallah A"]', 2025, "J", None),
    ]
    out = build_bibtex(citations)
    assert "@article{Ref141," not in out
    assert "@article{Atallah2025," in out


def test_build_bibtex_prunes_uncited_entries() -> None:
    citations = [
        ("c1", "KeyA2023", None, "Title A", '["Author A"]', 2023, "J", None),
        ("c2", "KeyB2024", None, "Title B", '["Author B"]', 2024, "J", None),
    ]
    out = build_bibtex(citations, cited_citekeys={"KeyA2023"})
    assert "KeyA2023" in out
    assert "KeyB2024" not in out


def test_build_citekey_alias_map_recovers_author_year_variants() -> None:
    citations = [
        (
            "c1",
            "Olorunsogo2026",
            None,
            "Liberia registry study",
            '[{"last":"Adeoye","first":"Olorunsogo"}]',
            2026,
            "J",
            None,
        ),
        ("c2", "Anas2013", None, "Jeev mobile tracking", '[{"last":"Katib","first":"Anas"}]', 2013, "J", None),
    ]
    alias_map = build_citekey_alias_map(citations)
    assert alias_map["Adeoye2026"] == "Olorunsogo2026"
    assert alias_map["Katib2013"] == "Anas2013"


def test_build_bibtex_includes_background_and_methodology_when_cited_set_contains_them() -> None:
    citations = [
        ("c1", "Inc2024", None, "Included", '["Author A"]', 2024, "J", None),
        ("c2", "Bg2021SR", None, "Background Review", '["Author B"]', 2021, "J", None),
        ("c3", "Page2021", None, "PRISMA 2020", '["Page MJ"]', 2021, "BMJ", None),
    ]
    numbered_refs = {"Inc2024"}
    always_export = {"Bg2021SR", "Page2021"}
    out = build_bibtex(citations, cited_citekeys=numbered_refs | always_export)
    assert "Inc2024" in out
    assert "Bg2021SR" in out
    assert "Page2021" in out


def test_build_bibtex_escapes_backslash_without_double_escaping_braces() -> None:
    citations = [
        (
            "c1",
            "Smith2024",
            None,
            "Path \\ and {braces} & 100%",
            '["Smith, Jane"]',
            2024,
            "Journal\\One",
            None,
        ),
    ]
    out = build_bibtex(citations)
    assert "\\textbackslash{}" in out
    assert "\\textbackslash\\{\\}" not in out
    assert "\\{braces\\}" in out
    assert "\\&" in out
    assert "100\\%" in out
    assert "Journal\\textbackslash{}One" in out


def test_build_bibtex_normalizes_mixed_case_resolver_and_doi_label() -> None:
    citations = [
        (
            "c1",
            "Smith2024",
            "https://DOI.org/10.1186/s12909-025-06913-5",
            "Mixed Case Resolver Study",
            '["Smith, Jane"]',
            2024,
            None,
            None,
        ),
        (
            "c2",
            "Jones2024",
            "DOI: 10.1000/xyz",
            "Labeled DOI Study",
            '["Jones, Alex"]',
            2024,
            None,
            None,
        ),
        (
            "c3",
            "Lee2024",
            "doi.org/10.1000/abc",
            "Host Only DOI Study",
            '["Lee, Sam"]',
            2024,
            "Journal X",
            None,
        ),
    ]
    out = build_bibtex(citations)
    assert "doi = {10.1186/s12909-025-06913-5}," in out
    assert "url = {https://doi.org/10.1186/s12909-025-06913-5}," in out
    assert "https://doi.org/https://" not in out
    assert "doi = {10.1000/xyz}," in out
    assert "url = {https://doi.org/10.1000/xyz}," in out
    assert "doi = {10.1000/abc}," in out


def test_markdown_to_latex_basic():
    md = "**Title:** My Review\n\n**Abstract**\n\nShort abstract.\n\n## Introduction\n\nSome text."
    out = markdown_to_latex(md, citekeys=set())
    assert "\\documentclass" in out
    assert "My Review" in out
    assert "Introduction" in out and ("\\section{" in out or "\\subsection{" in out)


def test_convert_to_numbered_citations_resolves_author_year_aliases() -> None:
    citations = [
        (
            "c1",
            "Olorunsogo2026",
            None,
            "Liberia registry study",
            '[{"last":"Adeoye","first":"Olorunsogo"}]',
            2026,
            "J",
            None,
        ),
        ("c2", "Anas2013", None, "Jeev mobile tracking", '[{"last":"Katib","first":"Anas"}]', 2013, "J", None),
    ]
    numbered, ordered = convert_to_numbered_citations(
        "Evidence improved [Adeoye2026, Katib2013].",
        citations,
    )
    assert numbered == "Evidence improved [1], [2]."
    assert [row[1] for row in ordered] == ["Olorunsogo2026", "Anas2013"]


def test_convert_to_numbered_citations_preserves_appearance_order_across_aliases_and_variants() -> None:
    citations = [
        (
            "c1",
            "Olorunsogo2026",
            None,
            "Liberia registry study",
            '[{"last":"Adeoye","first":"Olorunsogo"}]',
            2026,
            "J",
            None,
        ),
        (
            "c2",
            "Engineering_Inclusiv",
            None,
            "Inclusive engineering",
            '[{"last":"Lee","first":"Sam"}]',
            2024,
            "J",
            None,
        ),
        ("c3", "Smith2021", None, "Baseline cohort", '[{"last":"Smith","first":"Alex"}]', 2021, "J", None),
    ]

    numbered_alias, ordered_alias = convert_to_numbered_citations(
        "Early study [Adeoye2026] preceded [Smith2021].",
        citations,
    )
    assert numbered_alias == "Early study [1] preceded [2]."
    assert [row[1] for row in ordered_alias] == ["Olorunsogo2026", "Smith2021"]

    numbered_variant, ordered_variant = convert_to_numbered_citations(
        "Evidence from [Engineering Inclusiv] and [Smith2021].",
        citations,
    )
    assert numbered_variant == "Evidence from [1] and [2]."
    assert [row[1] for row in ordered_variant] == ["Engineering_Inclusiv", "Smith2021"]

    numbered_mixed, ordered_mixed = convert_to_numbered_citations(
        "First [Adeoye2026], second [Smith2021], again [Olorunsogo2026].",
        citations,
    )
    assert numbered_mixed == "First [1], second [2], again [1]."
    assert [row[1] for row in ordered_mixed] == ["Olorunsogo2026", "Smith2021"]


def test_convert_citations_resolves_author_year_aliases_for_latex() -> None:
    out = _convert_citations(
        "Evidence improved [Adeoye2026, Katib2013].",
        {"Olorunsogo2026", "Anas2013"},
        citekey_aliases={"Adeoye2026": "Olorunsogo2026", "Katib2013": "Anas2013"},
    )
    assert out == "Evidence improved \\cite{Olorunsogo2026,Anas2013}."


def test_build_number_to_citekey_handles_parenthesized_doi() -> None:
    md = (
        "## References\n\n"
        '[8] Yevgenii Grechukha et al., "Can vaccination data in electronic systems be trusted? A comparative analysis of settlement type," 2025. '
        "doi: https://doi.org/10.32345/usmyj.2(154).2025.198-208\n"
    )
    citations = [
        (
            "c8",
            "Grechukha2025",
            "10.32345/usmyj.2(154).2025.198-208",
            "Can vaccination data in electronic systems be trusted?",
            '[{"last":"Grechukha","first":"Yevgenii"}]',
            2025,
            "J",
            None,
            None,
        )
    ]
    mapping = _build_number_to_citekey(md, citations)
    assert mapping["8"] == "Grechukha2025"


def test_build_number_to_citekey_matches_mixed_case_doi_prefixes_and_labels() -> None:
    md = (
        "## References\n\n"
        '[1] Alpha, A., "Study One," 2024. doi: https://doi.org/10.1000/ABC-1\n\n'
        '[2] Beta, B., "Study Two," 2024. doi: https://dx.doi.org/10.1000/def-2\n\n'
        '[3] Gamma, G., "Study Three," 2024. DOI: https://DOI.org/10.1000/ghi(3)-x\n\n'
        '[4] Delta, D., "Study Four," 2024. doi: 10.1000/JKL-4\n'
    )
    citations = [
        (
            "c1",
            "Alpha2024",
            "https://DOI.org/10.1000/abc-1",
            "Unrelated stored title 1",
            '[{"last":"Alpha","first":"A"}]',
            2024,
            "J",
            None,
            None,
        ),
        (
            "c2",
            "Beta2024",
            "doi: 10.1000/DEF-2",
            "Unrelated stored title 2",
            '[{"last":"Beta","first":"B"}]',
            2024,
            "J",
            None,
            None,
        ),
        (
            "c3",
            "Gamma2024",
            "http://dx.doi.org/10.1000/ghi(3)-x.",
            "Unrelated stored title 3",
            '[{"last":"Gamma","first":"G"}]',
            2024,
            "J",
            None,
            None,
        ),
        (
            "c4",
            "Delta2024",
            "doi.org/10.1000/jkl-4",
            "Unrelated stored title 4",
            '[{"last":"Delta","first":"D"}]',
            2024,
            "J",
            None,
            None,
        ),
    ]
    mapping = _build_number_to_citekey(md, citations)
    assert mapping == {
        "1": "Alpha2024",
        "2": "Beta2024",
        "3": "Gamma2024",
        "4": "Delta2024",
    }


def test_get_figure_entries_and_latex_paths_share_manifest(tmp_path) -> None:
    manuscript = tmp_path / "doc_manuscript.md"
    manuscript.write_text("stub", encoding="utf-8")
    png_path = tmp_path / "fig_prisma_flow.png"
    svg_path = tmp_path / "fig_concept_taxonomy.svg"
    png_path.write_bytes(b"x")
    svg_path.write_bytes(b"y")
    artifacts = {
        "prisma_diagram": str(png_path),
        "concept_taxonomy": str(svg_path),
    }
    entries = get_existing_figure_entries(manuscript, artifacts)
    latex_paths = get_latex_figure_paths(manuscript, artifacts)
    assert len(entries) == 2
    assert "fig_prisma_flow.png" in latex_paths
    assert "fig_concept_taxonomy.svg" not in latex_paths


def test_markdown_to_latex_uses_mmat_caption_for_rob_traffic_light() -> None:
    md = (
        "# Test Title\n\n"
        "## Abstract\n\n"
        "**Background:** B\n**Objectives:** O\n**Methods:** M\n**Results:** R\n**Conclusions:** C\n\n"
        "## Methods\n\nMethod text.\n\n"
        "## Results\n\nResult text.\n\n"
        "## Discussion\n\nDiscussion text.\n\n"
        "## Conclusion\n\nConclusion text.\n\n"
        "## MMAT Quality Assessment\n\nTable text.\n"
    )
    out = markdown_to_latex(md, citekeys=set(), figure_paths=["fig_rob_traffic_light.png"])
    assert "mixed-methods studies (MMAT)" in out
    assert "ROBINS-I/CASP" not in out


def test_markdown_to_latex_extracts_structured_abstract_from_background_block() -> None:
    md = (
        "# Test Title\n\n"
        "**Background:** A background sentence.\n"
        "**Objectives:** Objective sentence.\n"
        "**Methods:** Method sentence.\n"
        "**Results:** Results sentence.\n"
        "**Conclusion:** Conclusion sentence.\n"
        "**Keywords:** one, two, three\n\n"
        "## Introduction\n\n"
        "Body text.\n"
    )
    out = markdown_to_latex(md, citekeys=set())
    assert "\\begin{abstract}" in out
    assert "Background" in out


def test_markdown_to_latex_extracts_h2_abstract_without_keywords() -> None:
    md = (
        "# Test Title\n\n"
        "## Abstract\n\n"
        "**Background:** A background sentence. **Objectives:** Objective sentence. "
        "**Methods:** Method sentence. **Results:** Results sentence. **Conclusion:** Conclusion sentence.\n\n"
        "## Introduction\n\n"
        "Body text.\n"
    )
    out = markdown_to_latex(md, citekeys=set())
    assert "\\begin{abstract}" in out
    assert "Objective sentence" in out
    assert "\\section{Introduction}" in out


def test_markdown_to_latex_splits_inline_h3_heading_body() -> None:
    md = (
        "# Title\n\n"
        "**Background:** Background.\n"
        "**Objectives:** Objective.\n"
        "**Methods:** Methods.\n"
        "**Results:** Results.\n"
        "**Conclusion:** Conclusion.\n"
        "**Keywords:** a, b\n\n"
        "## Methods\n\n"
        "### Information Sources The systematic search was conducted in 2026.\n"
    )
    out = markdown_to_latex(md, citekeys=set())
    assert "\\subsection{Information Sources}" in out
    assert "The systematic search was conducted in 2026." in out


def test_markdown_to_latex_splits_inline_h4_heading_body() -> None:
    md = (
        "# Title\n\n"
        "**Background:** Background.\n"
        "**Objectives:** Objective.\n"
        "**Methods:** Methods.\n"
        "**Results:** Results.\n"
        "**Conclusion:** Conclusion.\n"
        "**Keywords:** a, b\n\n"
        "## Methods\n\n"
        "#### Eligibility Details This subsection defines inclusion rules.\n"
    )
    out = markdown_to_latex(md, citekeys=set())
    assert "\\subsubsection{Eligibility Details}" in out
    assert "This subsection defines inclusion rules." in out


def test_markdown_to_latex_preserves_non_inline_joined_heading() -> None:
    md = (
        "# Title\n\n"
        "**Background:** Background.\n"
        "**Objectives:** Objective.\n"
        "**Methods:** Methods.\n"
        "**Results:** Results.\n"
        "**Conclusion:** Conclusion.\n"
        "**Keywords:** a, b\n\n"
        "## Methods\n\n"
        "### Data Collection Process and Data Items\n"
        "Data extraction was standardized.\n"
    )
    out = markdown_to_latex(md, citekeys=set())
    assert "\\subsection{Data Collection Process and Data Items}" in out
    assert "\\subsection{Data Collection Process}" not in out


def test_convert_citations_resolves_mixed_list_with_space_key() -> None:
    text = "[Abdallah2017, Engineering Inclusiv, UnknownKey]"
    citekeys = {"Abdallah2017", "Engineering_Inclusiv"}
    out = _convert_citations(text, citekeys)
    assert out == "\\cite{Abdallah2017,Engineering_Inclusiv}"


def test_convert_citations_resolves_single_space_key() -> None:
    text = "Evidence from [Engineering Inclusiv] supports this."
    citekeys = {"Engineering_Inclusiv"}
    out = _convert_citations(text, citekeys)
    assert "\\cite{Engineering_Inclusiv}" in out


def test_convert_citations_preserves_unresolved_placeholder_tokens() -> None:
    text = "Legacy [Ref141] and [Paper_abc123] remain."
    out = _convert_citations(text, set())
    assert "[Ref141]" in out
    assert "[Paper_abc123]" in out


def test_convert_citations_numeric_single_uses_number_map() -> None:
    text = "Evidence [12] supports this."
    out = _convert_citations(text, {"Smith2021"}, {"12": "Smith2021"})
    assert "\\cite{Smith2021}" in out


def test_convert_citations_numeric_list_uses_number_map() -> None:
    text = "Evidence [2, 3] supports this."
    out = _convert_citations(text, {"A2020", "B2021"}, {"2": "A2020", "3": "B2021"})
    assert "\\cite{A2020,B2021}" in out


def test_convert_citations_numeric_with_spaces_and_punctuation() -> None:
    text = "Selection process reports Cohen's kappa = 0.091 [ 1 ]."
    out = _convert_citations(text, {"Cohen1960"}, {"1": "Cohen1960"})
    assert "\\cite{Cohen1960}" in out
    assert "[ 1 ]" not in out


def test_strict_export_unresolved_tokens_detects_leftover_citations() -> None:
    text = "Body retains [Missing2024] and [12] after conversion."
    assert _strict_export_unresolved_tokens(text) == ["Missing2024", "12"]


def test_markdown_to_latex_strips_section_block_markers() -> None:
    md = (
        "# Title\n\n"
        "**Background:** Background.\n"
        "**Objectives:** Objective.\n"
        "**Methods:** Methods.\n"
        "**Results:** Results.\n"
        "**Conclusion:** Conclusion.\n"
        "**Keywords:** a, b\n\n"
        "## Methods\n\n"
        "<!-- SECTION_BLOCK:eligibility_criteria -->\n"
        "### Eligibility Criteria\n\n"
        "Study details.\n"
    )
    out = markdown_to_latex(md, citekeys=set())
    assert "SECTION_BLOCK" not in out
    assert "<!--" not in out


def test_markdown_to_latex_strips_inline_section_block_markers() -> None:
    md = (
        "# Title\n\n"
        "**Background:** Background.\n"
        "**Objectives:** Objective.\n"
        "**Methods:** Methods.\n"
        "**Results:** Results.\n"
        "**Conclusion:** Conclusion.\n"
        "**Keywords:** a, b\n\n"
        "## Methods\n\n"
        "A paragraph. <!-- SECTION_BLOCK:selection_process -->\n"
        "### Selection Process followed a staged funnel.\n"
    )
    out = markdown_to_latex(md, citekeys=set())
    assert "SECTION_BLOCK" not in out
    assert "<!--" not in out


def test_markdown_to_latex_merges_split_h3_heading_lines() -> None:
    md = (
        "# Title\n\n"
        "**Background:** Background.\n"
        "**Objectives:** Objective.\n"
        "**Methods:** Methods.\n"
        "**Results:** Results.\n"
        "**Conclusion:** Conclusion.\n"
        "**Keywords:** a, b\n\n"
        "## Results\n\n"
        "### Risk of\n"
        "Bias Assessment\n\n"
        "Findings text.\n"
    )
    out = markdown_to_latex(md, citekeys=set())
    assert "\\subsection{Risk of Bias Assessment}" in out


def test_markdown_to_latex_merges_split_heading_with_blank_line() -> None:
    md = (
        "# Title\n\n"
        "**Background:** Background.\n"
        "**Objectives:** Objective.\n"
        "**Methods:** Methods.\n"
        "**Results:** Results.\n"
        "**Conclusion:** Conclusion.\n"
        "**Keywords:** a, b\n\n"
        "## Results\n\n"
        "### Synthesis of\n\n"
        "Findings This section summarizes outcomes.\n"
    )
    out = markdown_to_latex(md, citekeys=set())
    assert "\\subsection{Synthesis of Findings}" in out


def test_compact_study_table_excludes_non_primary_records() -> None:
    papers = [
        SimpleNamespace(paper_id="p1", authors=["A"], year=2024, country="IN"),
        SimpleNamespace(paper_id="p2", authors=["B"], year=2023, country="IN"),
    ]
    extraction_records = [
        SimpleNamespace(
            paper_id="p1",
            outcomes=[],
            study_design=SimpleNamespace(value="mixed_methods"),
            participant_count=42,
            results_summary={"summary": "Primary outcome improved."},
            primary_study_status=SimpleNamespace(value="primary"),
        ),
        SimpleNamespace(
            paper_id="p2",
            outcomes=[],
            study_design=SimpleNamespace(value="narrative_review"),
            participant_count=None,
            results_summary={"summary": "Secondary review summary."},
            primary_study_status=SimpleNamespace(value="secondary_review"),
        ),
    ]
    table = build_compact_study_table(papers, extraction_records)
    assert "A (2024)" in table
    assert "B (2023)" not in table
    assert "Summary of 1 included studies" in table


@pytest.mark.asyncio
async def test_manuscript_contract_detects_included_count_mismatch(tmp_path: Path) -> None:
    db_path = tmp_path / "runtime.db"
    manuscript_md = tmp_path / "doc_manuscript.md"
    manuscript_tex = tmp_path / "doc_manuscript.tex"
    manuscript_md.write_text(
        "\n".join(
            [
                "## Results",
                "### Study Characteristics",
                "| Study (Year) | Country | Design | N | Key Finding |",
                "|---|---|---|---|---|",
                "| A (2024) | IN | Mixed Methods | 42 | Improved |",
                "| B (2023) | IN | Mixed Methods | 17 | Improved |",
                "_Table 1. Summary of 2 included studies. See Appendix B for full characteristics._",
                "## References",
                "[1] Ref",
            ]
        ),
        encoding="utf-8",
    )
    manuscript_tex.write_text("\\section{Results}\n\\subsection{Study Characteristics}\n", encoding="utf-8")

    async with get_db(str(db_path)) as db:
        repo = WorkflowRepository(db)
        cite_repo = CitationRepository(db)
        await db.execute(
            "INSERT INTO papers (paper_id, title, authors, source_database) VALUES (?, ?, ?, ?)",
            ("p1", "Paper 1", '["A"]', "openalex"),
        )
        await db.execute(
            """
            INSERT INTO study_cohort_membership (
                workflow_id, paper_id, screening_status, fulltext_status, synthesis_eligibility, source_phase
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            ("wf-test", "p1", "included", "assessed", "included_primary", "phase_4_extraction_quality"),
        )
        await db.commit()
        result = await run_manuscript_contracts(
            repository=repo,
            citation_repository=cite_repo,
            workflow_id="wf-test",
            manuscript_md_path=str(manuscript_md),
            manuscript_tex_path=str(manuscript_tex),
            mode="soft",
        )
    assert not result.passed
    assert any(v.code == "INCLUDED_COUNT_MISMATCH" for v in result.violations)


@pytest.mark.asyncio
async def test_manuscript_contract_does_not_false_flag_large_study_table_count(tmp_path: Path) -> None:
    db_path = tmp_path / "runtime_large_table.db"
    manuscript_md = tmp_path / "doc_manuscript.md"
    manuscript_tex = tmp_path / "doc_manuscript.tex"
    long_intro = "A" * 7005
    table_rows = [f"| Study {i} (2024) | IN | Mixed Methods | {10 + i} | Improved outcome |" for i in range(1, 55)]
    manuscript_md.write_text(
        "\n".join(
            [
                "## Results",
                "### Study Characteristics",
                long_intro,
                "| Study (Year) | Country | Design | N | Key Finding |",
                "|---|---|---|---|---|",
                *table_rows,
                "_Table 1. Summary of 54 included studies. See Appendix B for full characteristics._",
                "## References",
                "[1] Ref",
            ]
        ),
        encoding="utf-8",
    )
    manuscript_tex.write_text("\\section{Results}\n\\subsection{Study Characteristics}\n", encoding="utf-8")

    async with get_db(str(db_path)) as db:
        repo = WorkflowRepository(db)
        cite_repo = CitationRepository(db)
        for i in range(1, 55):
            pid = f"p{i}"
            await db.execute(
                "INSERT INTO papers (paper_id, title, authors, source_database) VALUES (?, ?, ?, ?)",
                (pid, f"Paper {i}", '["A"]', "openalex"),
            )
            await db.execute(
                """
                INSERT INTO study_cohort_membership (
                    workflow_id, paper_id, screening_status, fulltext_status, synthesis_eligibility, source_phase
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                ("wf-large", pid, "included", "assessed", "included_primary", "phase_4_extraction_quality"),
            )
        await db.commit()
        result = await run_manuscript_contracts(
            repository=repo,
            citation_repository=cite_repo,
            workflow_id="wf-large",
            manuscript_md_path=str(manuscript_md),
            manuscript_tex_path=str(manuscript_tex),
            mode="soft",
        )
    assert all(v.code != "INCLUDED_COUNT_MISMATCH" for v in result.violations)


@pytest.mark.asyncio
async def test_manuscript_contract_tolerates_missing_optional_tex_artifact(tmp_path: Path) -> None:
    db_path = tmp_path / "runtime_missing_tex.db"
    manuscript_md = tmp_path / "doc_manuscript.md"
    missing_tex = tmp_path / "doc_manuscript.tex"
    manuscript_md.write_text(
        "# Title\n\n## Abstract\n\nShort abstract.\n\n## Methods\n\nMethod text.\n",
        encoding="utf-8",
    )

    async with get_db(str(db_path)) as db:
        repo = WorkflowRepository(db)
        cite_repo = CitationRepository(db)
        await db.execute(
            "INSERT INTO workflows (workflow_id, topic, config_hash, status) VALUES (?, ?, ?, ?)",
            ("wf-missing-tex", "Topic", "hash", "running"),
        )
        await db.commit()
        result = await run_manuscript_contracts(
            repository=repo,
            citation_repository=cite_repo,
            workflow_id="wf-missing-tex",
            manuscript_md_path=str(manuscript_md),
            manuscript_tex_path=str(missing_tex),
            mode="observe",
        )

    assert isinstance(result.violations, list)


@pytest.mark.asyncio
async def test_manuscript_contract_missing_tex_still_reports_strict_violations(tmp_path: Path) -> None:
    db_path = tmp_path / "runtime_missing_tex_strict.db"
    manuscript_md = tmp_path / "doc_manuscript.md"
    missing_tex = tmp_path / "doc_manuscript.tex"
    manuscript_md.write_text(
        "\n".join(
            [
                "## Methods",
                "### Information Sources The systematic search was conducted in PubMed.",
                "",
                "## Results",
                "We included 2 studies in the final synthesis.",
                "## References",
                "[1] Ref",
            ]
        ),
        encoding="utf-8",
    )

    async with get_db(str(db_path)) as db:
        repo = WorkflowRepository(db)
        cite_repo = CitationRepository(db)
        await db.execute(
            "INSERT INTO papers (paper_id, title, authors, source_database) VALUES (?, ?, ?, ?)",
            ("p1", "Paper 1", '["A"]', "openalex"),
        )
        await db.execute(
            """
            INSERT INTO study_cohort_membership (
                workflow_id, paper_id, screening_status, fulltext_status, synthesis_eligibility, source_phase
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            ("wf-missing-tex-strict", "p1", "included", "assessed", "included_primary", "phase_4_extraction_quality"),
        )
        await db.commit()
        result = await run_manuscript_contracts(
            repository=repo,
            citation_repository=cite_repo,
            workflow_id="wf-missing-tex-strict",
            manuscript_md_path=str(manuscript_md),
            manuscript_tex_path=str(missing_tex),
            mode="strict",
        )

    assert not result.passed
    assert any(v.code == "MALFORMED_SECTION_HEADING" for v in result.violations)


@pytest.mark.asyncio
async def test_manuscript_contract_tolerates_missing_optional_extra_artifacts(tmp_path: Path) -> None:
    db_path = tmp_path / "runtime_missing_optional_extra.db"
    manuscript_md = tmp_path / "doc_manuscript.md"
    manuscript_md.write_text(
        "# Title\n\n## Abstract\n\nShort abstract.\n\n## Methods\n\nMethod text.\n",
        encoding="utf-8",
    )
    missing_protocol = tmp_path / "doc_protocol.md"
    missing_prospero = tmp_path / "doc_prospero_registration.md"

    async with get_db(str(db_path)) as db:
        repo = WorkflowRepository(db)
        cite_repo = CitationRepository(db)
        await db.execute(
            "INSERT INTO workflows (workflow_id, topic, config_hash, status) VALUES (?, ?, ?, ?)",
            ("wf-missing-extra", "Topic", "hash", "running"),
        )
        await db.commit()
        result = await run_manuscript_contracts(
            repository=repo,
            citation_repository=cite_repo,
            workflow_id="wf-missing-extra",
            manuscript_md_path=str(manuscript_md),
            manuscript_tex_path=None,
            extra_artifact_paths=[str(missing_protocol), str(missing_prospero)],
            mode="observe",
        )

    assert isinstance(result.violations, list)
    assert all(v.code != "ARTIFACT_PLACEHOLDER_LEAK" for v in result.violations)


@pytest.mark.asyncio
async def test_manuscript_contract_detects_malformed_heading_and_count_disclosure_mismatch(tmp_path: Path) -> None:
    db_path = tmp_path / "runtime_contracts.db"
    manuscript_md = tmp_path / "doc_manuscript.md"
    manuscript_tex = tmp_path / "doc_manuscript.tex"
    manuscript_md.write_text(
        "\n".join(
            [
                "## Methods",
                "### Information Sources The systematic search was conducted in PubMed.",
                "",
                "## Results",
                "We included 2 studies in the final synthesis.",
                "## References",
                "[1] Ref",
            ]
        ),
        encoding="utf-8",
    )
    manuscript_tex.write_text("\\section{Methods}\n\\section{Results}\n", encoding="utf-8")

    async with get_db(str(db_path)) as db:
        repo = WorkflowRepository(db)
        cite_repo = CitationRepository(db)
        await db.execute(
            "INSERT INTO papers (paper_id, title, authors, source_database) VALUES (?, ?, ?, ?)",
            ("p1", "Paper 1", '["A"]', "openalex"),
        )
        await db.execute(
            """
            INSERT INTO study_cohort_membership (
                workflow_id, paper_id, screening_status, fulltext_status, synthesis_eligibility, source_phase
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            ("wf-test", "p1", "included", "assessed", "included_primary", "phase_4_extraction_quality"),
        )
        await db.commit()
        result = await run_manuscript_contracts(
            repository=repo,
            citation_repository=cite_repo,
            workflow_id="wf-test",
            manuscript_md_path=str(manuscript_md),
            manuscript_tex_path=str(manuscript_tex),
            mode="soft",
        )
    assert not result.passed
    assert any(v.code == "MALFORMED_SECTION_HEADING" for v in result.violations)
    assert any(v.code == "COUNT_DISCLOSURE_MISMATCH" for v in result.violations)


@pytest.mark.asyncio
async def test_manuscript_contract_detects_failed_database_status_mischaracterized(tmp_path: Path) -> None:
    db_path = tmp_path / "runtime_failed_db_wording.db"
    manuscript_md = tmp_path / "doc_manuscript.md"
    manuscript_tex = tmp_path / "doc_manuscript.tex"
    manuscript_md.write_text(
        "\n".join(
            [
                "## Methods",
                "Web of Science yielded no relevant records.",
                "## Results",
                "Narrative summary.",
                "## References",
                "[1] Ref",
            ]
        ),
        encoding="utf-8",
    )
    manuscript_tex.write_text("\\section{Methods}\n\\section{Results}\n", encoding="utf-8")

    async with get_db(str(db_path)) as db:
        repo = WorkflowRepository(db)
        cite_repo = CitationRepository(db)
        await db.execute(
            """
            INSERT INTO decision_log (workflow_id, decision_type, paper_id, decision, rationale, actor, phase)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "wf-failed-db",
                "search_connector_error",
                None,
                "error",
                "web_of_science: RuntimeError: provider 512",
                "search_phase",
                "phase_2_search",
            ),
        )
        await db.commit()
        result = await run_manuscript_contracts(
            repository=repo,
            citation_repository=cite_repo,
            workflow_id="wf-failed-db",
            manuscript_md_path=str(manuscript_md),
            manuscript_tex_path=str(manuscript_tex),
            mode="soft",
        )
    assert any(v.code == "FAILED_DB_STATUS_MISCHARACTERIZED" for v in result.violations)


@pytest.mark.asyncio
async def test_manuscript_contract_allows_optional_markdown_headings_when_tex_headings_order_matches(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "runtime_contracts_headings.db"
    manuscript_md = tmp_path / "doc_manuscript.md"
    manuscript_tex = tmp_path / "doc_manuscript.tex"
    manuscript_md.write_text(
        "\n".join(
            [
                "## Introduction",
                "Text.",
                "## Figures",
                "Figure notes.",
                "## Appendix A: Eligibility Criteria (PICOS)",
            ]
        ),
        encoding="utf-8",
    )
    manuscript_tex.write_text(
        "\\section{Introduction}\n\\section{Appendix A: Eligibility Criteria (PICOS)}\n",
        encoding="utf-8",
    )
    async with get_db(str(db_path)) as db:
        repo = WorkflowRepository(db)
        cite_repo = CitationRepository(db)
        await db.commit()
        result = await run_manuscript_contracts(
            repository=repo,
            citation_repository=cite_repo,
            workflow_id="wf-test",
            manuscript_md_path=str(manuscript_md),
            manuscript_tex_path=str(manuscript_tex),
            mode="soft",
        )
    assert all(v.code != "HEADING_PARITY_MISMATCH" for v in result.violations)


@pytest.mark.asyncio
async def test_manuscript_contract_skips_numbered_reference_requirement_for_citekey_markdown(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "runtime_contracts_refs.db"
    manuscript_md = tmp_path / "doc_manuscript.md"
    manuscript_tex = tmp_path / "doc_manuscript.tex"
    manuscript_md.write_text(
        "\n".join(
            [
                "## Results",
                "Evidence supports this [Smith2021].",
                "## References",
                "[Smith2021] Smith A. Example reference.",
            ]
        ),
        encoding="utf-8",
    )
    manuscript_tex.write_text("\\section{Results}\n", encoding="utf-8")
    async with get_db(str(db_path)) as db:
        repo = WorkflowRepository(db)
        cite_repo = CitationRepository(db)
        await db.execute(
            """
            INSERT INTO citations (citekey, title, authors, year, source_type)
            VALUES (?, ?, ?, ?, ?)
            """,
            ("Smith2021", "Example reference", "Smith A", 2021, "included"),
        )
        await db.commit()
        result = await run_manuscript_contracts(
            repository=repo,
            citation_repository=cite_repo,
            workflow_id="wf-test",
            manuscript_md_path=str(manuscript_md),
            manuscript_tex_path=str(manuscript_tex),
            mode="soft",
        )
    assert all(v.code != "UNRESOLVED_CITATIONS" for v in result.violations)


@pytest.mark.asyncio
async def test_manuscript_contract_detects_required_section_missing(tmp_path: Path) -> None:
    db_path = tmp_path / "runtime_contracts_structure.db"
    manuscript_md = tmp_path / "doc_manuscript.md"
    manuscript_tex = tmp_path / "doc_manuscript.tex"
    manuscript_md.write_text(
        "\n".join(
            [
                "## Methods",
                "Independent reviewer screening was used.",
                "## Abstract",
                "**Background:** text",
                "## References",
                "[1] Ref",
            ]
        ),
        encoding="utf-8",
    )
    manuscript_tex.write_text("\\section{Methods}\n\\section{Abstract}\n", encoding="utf-8")
    async with get_db(str(db_path)) as db:
        repo = WorkflowRepository(db)
        cite_repo = CitationRepository(db)
        await db.commit()
        result = await run_manuscript_contracts(
            repository=repo,
            citation_repository=cite_repo,
            workflow_id="wf-test",
            manuscript_md_path=str(manuscript_md),
            manuscript_tex_path=str(manuscript_tex),
            mode="soft",
        )
    assert any(v.code == "REQUIRED_SECTION_MISSING" for v in result.violations)


@pytest.mark.asyncio
async def test_manuscript_contract_detects_section_order_invalid(tmp_path: Path) -> None:
    db_path = tmp_path / "runtime_contracts_section_order.db"
    manuscript_md = tmp_path / "doc_manuscript.md"
    manuscript_tex = tmp_path / "doc_manuscript.tex"
    manuscript_md.write_text(
        "\n".join(
            [
                "## Abstract",
                "**Background:** text",
                "## Introduction",
                "Intro.",
                "## Results",
                "Of the 10 reports sought for retrieval, 2 reports were not retrieved and 8 were assessed for eligibility, with 3 studies included.",
                "Risk of bias was assessed.",
                "## Methods",
                "Protocol registration: NOT PROSPECTIVELY REGISTERED.",
                "Independent reviewer screening was used.",
                "## Discussion",
                "Discussion.",
                "## Conclusion",
                "Conclusion.",
                "## Acknowledgments",
                "The author acknowledges tool support.",
                "## References",
                "[1] Ref",
            ]
        ),
        encoding="utf-8",
    )
    manuscript_tex.write_text(
        "\\section{Abstract}\n\\section{Introduction}\n\\section{Results}\n\\section{Methods}\n\\section{Discussion}\n\\section{Conclusion}\n\\section{Acknowledgments}\n\\section{References}\n",
        encoding="utf-8",
    )
    async with get_db(str(db_path)) as db:
        repo = WorkflowRepository(db)
        cite_repo = CitationRepository(db)
        await db.commit()
        result = await run_manuscript_contracts(
            repository=repo,
            citation_repository=cite_repo,
            workflow_id="wf-test",
            manuscript_md_path=str(manuscript_md),
            manuscript_tex_path=str(manuscript_tex),
            mode="soft",
        )
    assert any(v.code == "SECTION_ORDER_INVALID" for v in result.violations)


@pytest.mark.asyncio
async def test_manuscript_contract_requires_acknowledgments_section(tmp_path: Path) -> None:
    db_path = tmp_path / "runtime_contracts_ack_missing.db"
    manuscript_md = tmp_path / "doc_manuscript.md"
    manuscript_tex = tmp_path / "doc_manuscript.tex"
    manuscript_md.write_text(
        "\n".join(
            [
                "## Abstract",
                "**Background:** text",
                "**Objectives:** obj",
                "**Methods:** meth",
                "**Results:** res",
                "**Conclusions:** conc",
                "## Introduction",
                "Intro.",
                "## Methods",
                "Method text.",
                "## Results",
                "Results text.",
                "## Discussion",
                "Discussion.",
                "## Conclusion",
                "Conclusion.",
                "## References",
                "[1] Ref",
            ]
        ),
        encoding="utf-8",
    )
    manuscript_tex.write_text(
        "\\section{Abstract}\n\\section{Introduction}\n\\section{Methods}\n\\section{Results}\n\\section{Discussion}\n\\section{Conclusion}\n\\section{References}\n",
        encoding="utf-8",
    )
    async with get_db(str(db_path)) as db:
        repo = WorkflowRepository(db)
        cite_repo = CitationRepository(db)
        await db.commit()
        result = await run_manuscript_contracts(
            repository=repo,
            citation_repository=cite_repo,
            workflow_id="wf-test",
            manuscript_md_path=str(manuscript_md),
            manuscript_tex_path=str(manuscript_tex),
            mode="soft",
        )
    assert any(
        v.code == "REQUIRED_SECTION_MISSING" and "acknowledgments" in (v.actual or "") for v in result.violations
    )


@pytest.mark.asyncio
async def test_manuscript_contract_flags_acknowledgments_after_references(tmp_path: Path) -> None:
    db_path = tmp_path / "runtime_contracts_ack_order.db"
    manuscript_md = tmp_path / "doc_manuscript.md"
    manuscript_tex = tmp_path / "doc_manuscript.tex"
    manuscript_md.write_text(
        "\n".join(
            [
                "## Abstract",
                "**Background:** text",
                "**Objectives:** obj",
                "**Methods:** meth",
                "**Results:** res",
                "**Conclusions:** conc",
                "## Introduction",
                "Intro.",
                "## Methods",
                "Method text.",
                "## Results",
                "Results text.",
                "## Discussion",
                "Discussion.",
                "## Conclusion",
                "Conclusion.",
                "## References",
                "[1] Ref",
                "## Acknowledgments",
                "The author acknowledges tool support.",
            ]
        ),
        encoding="utf-8",
    )
    manuscript_tex.write_text(
        "\\section{Abstract}\n\\section{Introduction}\n\\section{Methods}\n\\section{Results}\n\\section{Discussion}\n\\section{Conclusion}\n\\section{References}\n\\section{Acknowledgments}\n",
        encoding="utf-8",
    )
    async with get_db(str(db_path)) as db:
        repo = WorkflowRepository(db)
        cite_repo = CitationRepository(db)
        await db.commit()
        result = await run_manuscript_contracts(
            repository=repo,
            citation_repository=cite_repo,
            workflow_id="wf-test",
            manuscript_md_path=str(manuscript_md),
            manuscript_tex_path=str(manuscript_tex),
            mode="soft",
        )
    assert any(v.code == "SECTION_ORDER_INVALID" for v in result.violations)


@pytest.mark.asyncio
async def test_manuscript_contract_flags_abstract_below_minimum(tmp_path: Path) -> None:
    db_path = tmp_path / "runtime_contracts_abstract_min.db"
    manuscript_md = tmp_path / "doc_manuscript.md"
    manuscript_tex = tmp_path / "doc_manuscript.tex"
    manuscript_md.write_text(
        "\n".join(
            [
                "## Abstract",
                "**Background:** brief text",
                "**Objectives:** brief text",
                "**Methods:** brief text",
                "**Results:** brief text",
                "**Conclusions:** brief text",
                "## Introduction",
                "Intro.",
                "## Methods",
                "Method text.",
                "## Results",
                "Results text.",
                "## Discussion",
                "Discussion.",
                "## Conclusion",
                "Conclusion.",
                "## Acknowledgments",
                "The author acknowledges tool support.",
                "## References",
                "[1] Ref",
            ]
        ),
        encoding="utf-8",
    )
    manuscript_tex.write_text(
        "\\section{Abstract}\n\\section{Introduction}\n\\section{Methods}\n\\section{Results}\n\\section{Discussion}\n\\section{Conclusion}\n\\section{Acknowledgments}\n\\section{References}\n",
        encoding="utf-8",
    )
    async with get_db(str(db_path)) as db:
        repo = WorkflowRepository(db)
        cite_repo = CitationRepository(db)
        await db.commit()
        result = await run_manuscript_contracts(
            repository=repo,
            citation_repository=cite_repo,
            workflow_id="wf-test",
            manuscript_md_path=str(manuscript_md),
            manuscript_tex_path=str(manuscript_tex),
            mode="soft",
            abstract_minimum_words=40,
        )
    assert any(v.code == "ABSTRACT_UNDER_MINIMUM" for v in result.violations)


@pytest.mark.asyncio
async def test_manuscript_contract_detects_prisma_statement_missing(tmp_path: Path) -> None:
    db_path = tmp_path / "runtime_contracts_prisma_missing.db"
    manuscript_md = tmp_path / "doc_manuscript.md"
    manuscript_tex = tmp_path / "doc_manuscript.tex"
    manuscript_md.write_text(
        "\n".join(
            [
                "## Abstract",
                "**Background:** text",
                "## Introduction",
                "Topic background.",
                "## Methods",
                "Methods are described briefly.",
                "## Results",
                "Findings are described briefly.",
                "## Discussion",
                "Interpretation.",
                "## Conclusion",
                "Conclusions.",
                "## References",
                "[1] Ref",
            ]
        ),
        encoding="utf-8",
    )
    manuscript_tex.write_text(
        "\\section{Abstract}\n\\section{Introduction}\n\\section{Methods}\n\\section{Results}\n\\section{Discussion}\n\\section{Conclusion}\n",
        encoding="utf-8",
    )
    async with get_db(str(db_path)) as db:
        repo = WorkflowRepository(db)
        cite_repo = CitationRepository(db)
        await db.commit()
        result = await run_manuscript_contracts(
            repository=repo,
            citation_repository=cite_repo,
            workflow_id="wf-test",
            manuscript_md_path=str(manuscript_md),
            manuscript_tex_path=str(manuscript_tex),
            mode="soft",
        )
    assert any(v.code == "PRISMA_STATEMENT_MISSING" for v in result.violations)


@pytest.mark.asyncio
async def test_manuscript_contract_allows_prisma_statement_presence(tmp_path: Path) -> None:
    db_path = tmp_path / "runtime_contracts_prisma_present.db"
    manuscript_md = tmp_path / "doc_manuscript.md"
    manuscript_tex = tmp_path / "doc_manuscript.tex"
    manuscript_md.write_text(
        "\n".join(
            [
                "## Abstract",
                "**Background:** text",
                "**Methods:** Independent reviewer screening and risk of bias assessment were used.",
                "**Results:** Of the 10 reports sought for retrieval, 2 reports were not retrieved and 8 were assessed for eligibility, with 3 studies included.",
                "## Introduction",
                "Topic background.",
                "## Methods",
                "Protocol registration: NOT PROSPECTIVELY REGISTERED.",
                "Independent reviewer screening was applied.",
                "## Results",
                "Of the 10 reports sought for retrieval, 2 reports were not retrieved and 8 were assessed for eligibility, with 3 studies included.",
                "Risk of bias was assessed with RoB 2.",
                "## Discussion",
                "Interpretation.",
                "## Conclusion",
                "Conclusions.",
                "## References",
                "[1] Ref",
            ]
        ),
        encoding="utf-8",
    )
    manuscript_tex.write_text(
        "\\section{Abstract}\n\\section{Introduction}\n\\section{Methods}\n\\section{Results}\n\\section{Discussion}\n\\section{Conclusion}\n\\section{References}\n",
        encoding="utf-8",
    )
    async with get_db(str(db_path)) as db:
        repo = WorkflowRepository(db)
        cite_repo = CitationRepository(db)
        await db.commit()
        result = await run_manuscript_contracts(
            repository=repo,
            citation_repository=cite_repo,
            workflow_id="wf-test",
            manuscript_md_path=str(manuscript_md),
            manuscript_tex_path=str(manuscript_tex),
            mode="soft",
        )
    assert all(v.code != "PRISMA_STATEMENT_MISSING" for v in result.violations)


@pytest.mark.asyncio
async def test_manuscript_contract_detects_protocol_registration_contradiction(tmp_path: Path) -> None:
    db_path = tmp_path / "runtime_contracts_protocol_contradiction.db"
    manuscript_md = tmp_path / "doc_manuscript.md"
    manuscript_tex = tmp_path / "doc_manuscript.tex"
    manuscript_md.write_text(
        "\n".join(
            [
                "## Abstract",
                "**Background:** text",
                "## Introduction",
                "Topic background.",
                "## Methods",
                "Protocol registration was not prospectively registered and was post-hoc registration.",
                "It was also registered prospectively before screening.",
                "Independent reviewer screening was used.",
                "## Results",
                "Of the 5 reports sought for retrieval, 1 report was not retrieved and 4 were assessed for eligibility, with 2 studies included.",
                "Risk of bias was assessed.",
                "## Discussion",
                "Discussion.",
                "## Conclusion",
                "Conclusion.",
                "## References",
                "[1] Ref",
            ]
        ),
        encoding="utf-8",
    )
    manuscript_tex.write_text(
        "\\section{Abstract}\n\\section{Introduction}\n\\section{Methods}\n\\section{Results}\n\\section{Discussion}\n\\section{Conclusion}\n\\section{References}\n",
        encoding="utf-8",
    )
    async with get_db(str(db_path)) as db:
        repo = WorkflowRepository(db)
        cite_repo = CitationRepository(db)
        await db.commit()
        result = await run_manuscript_contracts(
            repository=repo,
            citation_repository=cite_repo,
            workflow_id="wf-test",
            manuscript_md_path=str(manuscript_md),
            manuscript_tex_path=str(manuscript_tex),
            mode="soft",
        )
    assert any(v.code == "PROTOCOL_REGISTRATION_CONTRADICTION" for v in result.violations)


@pytest.mark.asyncio
async def test_manuscript_contract_does_not_flag_negated_prospective_as_contradiction(tmp_path: Path) -> None:
    db_path = tmp_path / "runtime_contracts_protocol_no_false_positive.db"
    manuscript_md = tmp_path / "doc_manuscript.md"
    manuscript_tex = tmp_path / "doc_manuscript.tex"
    manuscript_md.write_text(
        "\n".join(
            [
                "## Abstract",
                "**Background:** text",
                "**Objectives:** obj",
                "**Methods:** meth",
                "**Results:** res",
                "**Conclusions:** conc",
                "## Introduction",
                "Topic background.",
                "## Methods",
                "Protocol registration: not prospectively registered.",
                "Independent dual review with adjudication was used.",
                "## Results",
                "Of the 5 reports being sought for full-text retrieval, 1 report was not retrieved and 4 were assessed for eligibility, with 2 studies included.",
                "Risk of bias was assessed.",
                "## Discussion",
                "Discussion.",
                "## Conclusion",
                "Conclusion.",
                "## References",
                "[1] Ref",
            ]
        ),
        encoding="utf-8",
    )
    manuscript_tex.write_text(
        "\\section{Abstract}\n\\section{Introduction}\n\\section{Methods}\n\\section{Results}\n\\section{Discussion}\n\\section{Conclusion}\n\\section{References}\n",
        encoding="utf-8",
    )
    async with get_db(str(db_path)) as db:
        repo = WorkflowRepository(db)
        cite_repo = CitationRepository(db)
        await db.commit()
        result = await run_manuscript_contracts(
            repository=repo,
            citation_repository=cite_repo,
            workflow_id="wf-test",
            manuscript_md_path=str(manuscript_md),
            manuscript_tex_path=str(manuscript_tex),
            mode="soft",
        )
    assert all(v.code != "PROTOCOL_REGISTRATION_CONTRADICTION" for v in result.violations)
    assert all(v.code != "PRISMA_STATEMENT_MISSING" for v in result.violations)


@pytest.mark.asyncio
async def test_manuscript_contract_ignores_chatgpt_in_table_for_ai_leakage(tmp_path: Path) -> None:
    db_path = tmp_path / "runtime_contracts_ai_table.db"
    manuscript_md = tmp_path / "doc_manuscript.md"
    manuscript_tex = tmp_path / "doc_manuscript.tex"
    manuscript_md.write_text(
        "\n".join(
            [
                "## Abstract",
                "**Background:** text",
                "**Objectives:** obj",
                "**Methods:** meth",
                "**Results:** res",
                "**Conclusions:** conc",
                "## Introduction",
                "Topic background.",
                "## Methods",
                "Protocol registration: not prospectively registered.",
                "Independent reviewer screening was used.",
                "## Results",
                "Of the 5 reports sought for retrieval, 1 report was not retrieved and 4 were assessed for eligibility, with 2 studies included.",
                "| Study | Intervention |",
                "|---|---|",
                "| A | ChatGPT tutoring |",
                "Risk of bias was assessed.",
                "## Discussion",
                "Discussion.",
                "## Conclusion",
                "Conclusion.",
                "## References",
                "[1] Ref",
            ]
        ),
        encoding="utf-8",
    )
    manuscript_tex.write_text(
        "\\section{Abstract}\n\\section{Introduction}\n\\section{Methods}\n\\section{Results}\n\\section{Discussion}\n\\section{Conclusion}\n\\section{References}\n",
        encoding="utf-8",
    )
    async with get_db(str(db_path)) as db:
        repo = WorkflowRepository(db)
        cite_repo = CitationRepository(db)
        await db.commit()
        result = await run_manuscript_contracts(
            repository=repo,
            citation_repository=cite_repo,
            workflow_id="wf-test",
            manuscript_md_path=str(manuscript_md),
            manuscript_tex_path=str(manuscript_tex),
            mode="soft",
        )
    assert all(v.code != "AI_LEAKAGE" for v in result.violations)


@pytest.mark.asyncio
async def test_manuscript_contract_detects_protocol_registration_future_tense(tmp_path: Path) -> None:
    db_path = tmp_path / "runtime_contracts_protocol_future_tense.db"
    manuscript_md = tmp_path / "doc_manuscript.md"
    manuscript_tex = tmp_path / "doc_manuscript.tex"
    manuscript_md.write_text(
        "\n".join(
            [
                "## Abstract",
                "**Background:** text",
                "**Objectives:** obj",
                "**Methods:** meth",
                "**Results:** res",
                "**Conclusions:** conc",
                "## Introduction",
                "Topic background.",
                "## Methods",
                "Protocol registration will be registered prospectively after screening.",
                "Independent reviewer screening was used.",
                "## Results",
                "Of the 5 reports sought for retrieval, 1 report was not retrieved and 4 were assessed for eligibility, with 2 studies included.",
                "Risk of bias was assessed.",
                "## Discussion",
                "Discussion.",
                "## Conclusion",
                "Conclusion.",
                "## References",
                "[1] Ref",
            ]
        ),
        encoding="utf-8",
    )
    manuscript_tex.write_text(
        "\\section{Abstract}\n\\section{Introduction}\n\\section{Methods}\n\\section{Results}\n\\section{Discussion}\n\\section{Conclusion}\n\\section{References}\n",
        encoding="utf-8",
    )
    async with get_db(str(db_path)) as db:
        repo = WorkflowRepository(db)
        cite_repo = CitationRepository(db)
        await db.commit()
        result = await run_manuscript_contracts(
            repository=repo,
            citation_repository=cite_repo,
            workflow_id="wf-test",
            manuscript_md_path=str(manuscript_md),
            manuscript_tex_path=str(manuscript_tex),
            mode="soft",
        )
    assert any(v.code == "PROTOCOL_REGISTRATION_FUTURE_TENSE" for v in result.violations)


@pytest.mark.asyncio
async def test_manuscript_contract_detects_missing_abstract_fields(tmp_path: Path) -> None:
    db_path = tmp_path / "runtime_contracts_abstract_fields.db"
    manuscript_md = tmp_path / "doc_manuscript.md"
    manuscript_tex = tmp_path / "doc_manuscript.tex"
    manuscript_md.write_text(
        "\n".join(
            [
                "## Abstract",
                "**Background:** text",
                "**Methods:** method only",
                "## Introduction",
                "Intro.",
                "## Methods",
                "Protocol registration: not prospectively registered.",
                "Independent reviewer screening was used.",
                "## Results",
                "Of the 5 reports sought for retrieval, 1 report was not retrieved and 4 were assessed for eligibility, with 2 studies included.",
                "Risk of bias was assessed.",
                "## Discussion",
                "Discussion.",
                "## Conclusion",
                "Conclusion.",
                "## References",
                "[1] Ref",
            ]
        ),
        encoding="utf-8",
    )
    manuscript_tex.write_text(
        "\\section{Abstract}\n\\section{Introduction}\n\\section{Methods}\n\\section{Results}\n\\section{Discussion}\n\\section{Conclusion}\n\\section{References}\n",
        encoding="utf-8",
    )
    async with get_db(str(db_path)) as db:
        repo = WorkflowRepository(db)
        cite_repo = CitationRepository(db)
        await db.commit()
        result = await run_manuscript_contracts(
            repository=repo,
            citation_repository=cite_repo,
            workflow_id="wf-test",
            manuscript_md_path=str(manuscript_md),
            manuscript_tex_path=str(manuscript_tex),
            mode="soft",
        )
    assert any(v.code == "ABSTRACT_STRUCTURE_MISSING_FIELDS" for v in result.violations)


@pytest.mark.asyncio
async def test_manuscript_contract_detects_unused_bib_entries(tmp_path: Path) -> None:
    db_path = tmp_path / "runtime_contracts_unused_bib.db"
    manuscript_md = tmp_path / "doc_manuscript.md"
    manuscript_tex = tmp_path / "doc_manuscript.tex"
    references_bib = tmp_path / "references.bib"
    manuscript_md.write_text(
        "\n".join(
            [
                "## Abstract",
                "**Background:** text",
                "**Objectives:** obj",
                "**Methods:** meth",
                "**Results:** res",
                "**Conclusions:** conc",
                "## Introduction",
                "Intro.",
                "## Methods",
                "Protocol registration: not prospectively registered.",
                "Independent reviewer screening was used.",
                "## Results",
                "Of the 5 reports sought for retrieval, 1 report was not retrieved and 4 were assessed for eligibility, with 2 studies included.",
                "Risk of bias was assessed.",
                "## Discussion",
                "Discussion citing [1].",
                "## Conclusion",
                "Conclusion.",
                "## References",
                "[1] Ref",
            ]
        ),
        encoding="utf-8",
    )
    manuscript_tex.write_text(
        "\\section{Abstract}\n\\section{Introduction}\n\\section{Methods}\n\\section{Results}\n\\section{Discussion}\\cite{Used2020}\n\\section{Conclusion}\n\\section{References}\n",
        encoding="utf-8",
    )
    references_bib.write_text(
        "@article{Used2020,\n  title={Used}\n}\n\n@article{Unused2021,\n  title={Unused}\n}\n",
        encoding="utf-8",
    )
    async with get_db(str(db_path)) as db:
        repo = WorkflowRepository(db)
        cite_repo = CitationRepository(db)
        await db.commit()
        result = await run_manuscript_contracts(
            repository=repo,
            citation_repository=cite_repo,
            workflow_id="wf-test",
            manuscript_md_path=str(manuscript_md),
            manuscript_tex_path=str(manuscript_tex),
            mode="soft",
        )
    assert any(v.code == "UNUSED_BIB_ENTRY" for v in result.violations)


@pytest.mark.asyncio
async def test_manuscript_contract_detects_banned_placeholders_in_protocol_artifacts(tmp_path: Path) -> None:
    db_path = tmp_path / "runtime_contracts_placeholder_artifacts.db"
    manuscript_md = tmp_path / "doc_manuscript.md"
    manuscript_tex = tmp_path / "doc_manuscript.tex"
    protocol_md = tmp_path / "doc_protocol.md"
    manuscript_md.write_text(
        "\n".join(
            [
                "## Abstract",
                "**Background:** text",
                "**Objectives:** obj",
                "**Methods:** meth",
                "**Results:** res",
                "**Conclusions:** conc",
                "## Introduction",
                "Intro.",
                "## Methods",
                "Protocol registration: not prospectively registered.",
                "Independent reviewer screening was used.",
                "## Results",
                "Of the 5 reports sought for retrieval, 1 report was not retrieved and 4 were assessed for eligibility, with 2 studies included.",
                "Risk of bias was assessed.",
                "## Discussion",
                "Discussion.",
                "## Conclusion",
                "Conclusion.",
                "## References",
                "[1] Ref",
            ]
        ),
        encoding="utf-8",
    )
    manuscript_tex.write_text(
        "\\section{Abstract}\n\\section{Introduction}\n\\section{Methods}\n\\section{Results}\n\\section{Discussion}\n\\section{Conclusion}\n\\section{References}\n",
        encoding="utf-8",
    )
    protocol_md.write_text("Country: [TO BE ASSIGNED]\n", encoding="utf-8")
    async with get_db(str(db_path)) as db:
        repo = WorkflowRepository(db)
        cite_repo = CitationRepository(db)
        await db.commit()
        result = await run_manuscript_contracts(
            repository=repo,
            citation_repository=cite_repo,
            workflow_id="wf-test",
            manuscript_md_path=str(manuscript_md),
            manuscript_tex_path=str(manuscript_tex),
            extra_artifact_paths=[str(protocol_md)],
            mode="soft",
        )
    assert any(v.code == "ARTIFACT_PLACEHOLDER_LEAK" for v in result.violations)


def test_build_picos_table_removes_dangling_placeholder_fragments() -> None:
    cfg = SimpleNamespace(
        pico=SimpleNamespace(
            population="Adults",
            intervention="Automation",
            comparison="Manual workflow",
            outcome="Dispensing accuracy",
            study_design="RCT",
        ),
        review_type="systematic",
        date_range_start=2010,
        date_range_end=2026,
        inclusion_criteria=[
            "Research published between January 2010 and December 2026 is included to ensure technological relevance",
            "Outpatient pharmacy settings",
        ],
        exclusion_criteria=["Non-English reports"],
    )
    table = build_picos_table(cfg)
    assert "will be considered" not in table.lower()
    assert "to ensure technological relevance" not in table.lower()
    assert "Outpatient pharmacy settings" in table


def test_markdown_to_latex_splits_lowercase_run_on_heading_body() -> None:
    md = (
        "# Title\n\n"
        "**Background:** Background.\n"
        "**Objectives:** Objective.\n"
        "**Methods:** Methods.\n"
        "**Results:** Results.\n"
        "**Conclusion:** Conclusion.\n"
        "**Keywords:** a, b\n\n"
        "## Methods\n\n"
        "### Eligibility Criteria for this systematic review were predefined.\n"
    )
    out = markdown_to_latex(md, citekeys=set())
    assert "\\subsection{Eligibility Criteria}" in out
    assert "for this systematic review were predefined." in out


def test_markdown_to_latex_preserves_compound_heading_after_connector() -> None:
    md = (
        "# Title\n\n"
        "**Background:** Background.\n"
        "**Objectives:** Objective.\n"
        "**Methods:** Methods.\n"
        "**Results:** Results.\n"
        "**Conclusion:** Conclusion.\n"
        "**Keywords:** a, b\n\n"
        "## Methods\n\n"
        "### Risk of Bias and Critical Appraisal\n"
    )
    out = markdown_to_latex(md, citekeys=set())
    assert "\\subsection{Risk of Bias and Critical Appraisal}" in out
    assert "\\subsection{Risk of Bias}" not in out


def test_manuscript_contract_soft_mode_blocks_critical_zero_slip_codes() -> None:
    critical_codes = {
        "REQUIRED_SECTION_MISSING",
        "SECTION_ORDER_INVALID",
        "PRISMA_STATEMENT_MISSING",
        "SECTION_CONTENT_INCOMPLETE",
        "IMPLICATIONS_MISPLACED",
        "ROB_FIGURE_CAPTION_MISMATCH",
        "PROTOCOL_REGISTRATION_CONTRADICTION",
        "PROTOCOL_REGISTRATION_FUTURE_TENSE",
        "MODEL_ID_LEAKAGE",
        "META_FEASIBILITY_CONTRADICTION",
        "ABSTRACT_OVER_LIMIT",
        "ABSTRACT_STRUCTURE_MISSING_FIELDS",
        "UNUSED_BIB_ENTRY",
        "ARTIFACT_PLACEHOLDER_LEAK",
    }
    for code in critical_codes:
        assert _hard_failure("soft", code) is True


def test_build_markdown_figures_section_applies_run_aware_caption_override(tmp_path: Path) -> None:
    manuscript = tmp_path / "doc_manuscript.md"
    manuscript.write_text("stub", encoding="utf-8")
    fig = tmp_path / "fig_rob_traffic_light.png"
    fig.write_bytes(b"x")
    artifacts = {"rob_traffic_light": str(fig)}
    section = build_markdown_figures_section(
        manuscript,
        artifacts,
        caption_overrides={
            "rob_traffic_light": "Risk of bias traffic-light plot for included mixed-methods studies (MMAT)."
        },
    )
    assert "MMAT" in section
    assert "ROBINS-I/CASP" not in section


def test_prisma_figure_caption_uses_neutral_screening_terms() -> None:
    prisma_caption = dict(FIGURE_DEFS)["prisma_diagram"].lower()
    assert "relevance selection process" in prisma_caption
    assert "bm25" not in prisma_caption
    assert "llm" not in prisma_caption
    assert "ai-assisted" not in prisma_caption


def test_credit_and_acknowledgments_avoid_automation_language() -> None:
    credit = build_credit_section("Author Name").lower()
    acknowledgments = build_acknowledgments_section("Author Name").lower()
    for text in (credit, acknowledgments):
        assert "automated pipeline" not in text
        assert "ai-assisted" not in text
        assert "llm" not in text
        assert "bm25" not in text


def test_generate_mmat_table_sanitizes_pipe_newline_without_forced_truncation() -> None:
    assessment = SimpleNamespace(
        paper_id="p1",
        study_category=SimpleNamespace(value="mixed_methods"),
        screening_questions={"S1_clear_questions": True, "S2_data_adequate": True},
        criteria={
            "C1_rationale": True,
            "C2_integration": True,
            "C3_interpretation": True,
            "C4_divergence_addressed": False,
            "C5_quality_consistency": False,
        },
        overall_score=3,
        overall_summary=(
            "This summary includes newline\nand a pipe | character and should be clipped "
            + "without splitting words at the end " * 20
        ),
    )
    table = generate_mmat_table([assessment], paper_id_to_label={"p1": "Smith2024"})
    assert "\nand a pipe" not in table
    assert "|" in table
    assert "should be clipped" in table


@pytest.mark.asyncio
async def test_manuscript_contract_detects_incomplete_results_and_discussion_sections(tmp_path: Path) -> None:
    db_path = tmp_path / "runtime_contracts_incomplete_sections.db"
    manuscript_md = tmp_path / "doc_manuscript.md"
    manuscript_tex = tmp_path / "doc_manuscript.tex"
    manuscript_md.write_text(
        "\n".join(
            [
                "## Abstract",
                "**Background:** text",
                "**Objectives:** obj",
                "**Methods:** meth",
                "**Results:** res",
                "**Conclusions:** conc",
                "## Introduction",
                "Topic background.",
                "## Methods",
                "Two independent reviewers screened records.",
                "Protocol registration: not prospectively registered.",
                "## Results",
                "### Study Selection",
                "The review included studies and",
                "## Discussion",
                "### Principal Findings",
                "Interpretation remained limited",
                "## Conclusion",
                "Conclusion.",
                "## References",
                "[1] Ref",
            ]
        ),
        encoding="utf-8",
    )
    manuscript_tex.write_text(
        "\\section{Abstract}\n\\section{Introduction}\n\\section{Methods}\n\\section{Results}\n\\section{Discussion}\n\\section{Conclusion}\n\\section{References}\n",
        encoding="utf-8",
    )
    async with get_db(str(db_path)) as db:
        repo = WorkflowRepository(db)
        cite_repo = CitationRepository(db)
        await db.commit()
        result = await run_manuscript_contracts(
            repository=repo,
            citation_repository=cite_repo,
            workflow_id="wf-test",
            manuscript_md_path=str(manuscript_md),
            manuscript_tex_path=str(manuscript_tex),
            mode="soft",
        )
    assert any(v.code == "SECTION_CONTENT_INCOMPLETE" for v in result.violations)


@pytest.mark.asyncio
async def test_manuscript_contract_detects_implications_misplaced_under_conclusion(tmp_path: Path) -> None:
    db_path = tmp_path / "runtime_contracts_implications_misplaced.db"
    manuscript_md = tmp_path / "doc_manuscript.md"
    manuscript_tex = tmp_path / "doc_manuscript.tex"
    manuscript_md.write_text(
        "\n".join(
            [
                "## Abstract",
                "**Background:** text",
                "**Objectives:** obj",
                "**Methods:** meth",
                "**Results:** res",
                "**Conclusions:** conc",
                "## Introduction",
                "Topic background.",
                "## Methods",
                "Two independent reviewers screened records.",
                "Protocol registration: not prospectively registered.",
                "## Results",
                "Of the 10 reports sought for full-text retrieval, 2 reports were not retrieved and 8 were assessed for eligibility, with 3 studies included.",
                "Risk of bias was assessed.",
                "## Discussion",
                "### Principal Findings",
                "This paragraph provides detailed interpretation with clear limitations and contextual caveats for synthesis quality and external validity.",
                "## Conclusion",
                "### Implications for Practice",
                "Practice implication text.",
                "### Implications for Research",
                "Research implication text.",
                "## References",
                "[1] Ref",
            ]
        ),
        encoding="utf-8",
    )
    manuscript_tex.write_text(
        "\\section{Abstract}\n\\section{Introduction}\n\\section{Methods}\n\\section{Results}\n\\section{Discussion}\n\\section{Conclusion}\n\\section{References}\n",
        encoding="utf-8",
    )
    async with get_db(str(db_path)) as db:
        repo = WorkflowRepository(db)
        cite_repo = CitationRepository(db)
        await db.commit()
        result = await run_manuscript_contracts(
            repository=repo,
            citation_repository=cite_repo,
            workflow_id="wf-test",
            manuscript_md_path=str(manuscript_md),
            manuscript_tex_path=str(manuscript_tex),
            mode="soft",
        )
    assert any(v.code == "IMPLICATIONS_MISPLACED" for v in result.violations)


@pytest.mark.asyncio
async def test_manuscript_contract_grade_ungrounded_is_error_severity(tmp_path: Path) -> None:
    db_path = tmp_path / "runtime_contracts_grade_ungrounded.db"
    manuscript_md = tmp_path / "doc_manuscript.md"
    manuscript_tex = tmp_path / "doc_manuscript.tex"
    manuscript_md.write_text(
        "\n".join(
            [
                "## Abstract",
                "**Background:** text",
                "**Objectives:** obj",
                "**Methods:** meth",
                "**Results:** res",
                "**Conclusions:** conc",
                "## Introduction",
                "Topic background.",
                "## Methods",
                "Two independent reviewers screened records.",
                "Protocol registration: not prospectively registered.",
                "## Results",
                "Of the 10 reports sought for full-text retrieval, 2 reports were not retrieved and 8 were assessed for eligibility, with 3 studies included.",
                "Risk of bias was assessed and GRADE certainty was considered.",
                "## Discussion",
                "Interpretation with caveats and conservative framing.",
                "## Conclusion",
                "Conclusion.",
                "## References",
                "[1] Ref",
            ]
        ),
        encoding="utf-8",
    )
    manuscript_tex.write_text(
        "\\section{Abstract}\n\\section{Introduction}\n\\section{Methods}\n\\section{Results}\n\\section{Discussion}\n\\section{Conclusion}\n\\section{References}\n",
        encoding="utf-8",
    )
    async with get_db(str(db_path)) as db:
        repo = WorkflowRepository(db)
        cite_repo = CitationRepository(db)
        await db.commit()
        result = await run_manuscript_contracts(
            repository=repo,
            citation_repository=cite_repo,
            workflow_id="wf-test",
            manuscript_md_path=str(manuscript_md),
            manuscript_tex_path=str(manuscript_tex),
            mode="soft",
        )
    violations = [v for v in result.violations if v.code == "GRADE_UNGROUNDED"]
    assert violations
    assert violations[0].severity == "error"


@pytest.mark.asyncio
async def test_manuscript_contract_detects_rob_figure_caption_mismatch_for_mmat(tmp_path: Path) -> None:
    db_path = tmp_path / "runtime_contracts_rob_caption_mismatch.db"
    manuscript_md = tmp_path / "doc_manuscript.md"
    manuscript_tex = tmp_path / "doc_manuscript.tex"
    manuscript_md.write_text(
        "\n".join(
            [
                "## Abstract",
                "**Background:** text",
                "**Objectives:** obj",
                "**Methods:** meth",
                "**Results:** res",
                "**Conclusions:** conc",
                "## Introduction",
                "Topic background.",
                "## Methods",
                "Two independent reviewers screened records.",
                "Protocol registration: not prospectively registered.",
                "## Results",
                "Of the 10 reports sought for full-text retrieval, 2 reports were not retrieved and 8 were assessed for eligibility, with 3 studies included.",
                "Risk of bias was assessed.",
                "## Discussion",
                "Interpretation with caveats and conservative framing.",
                "## Conclusion",
                "Conclusion.",
                "## MMAT Quality Assessment",
                "MMAT rows are present for mixed-methods studies.",
                "## Figures",
                "**Fig. 2.** Risk of bias traffic-light plot for included non-randomized studies and reviews (ROBINS-I/CASP).",
                "## References",
                "[1] Ref",
            ]
        ),
        encoding="utf-8",
    )
    manuscript_tex.write_text(
        "\\section{Abstract}\n\\section{Introduction}\n\\section{Methods}\n\\section{Results}\n\\section{Discussion}\n\\section{Conclusion}\n\\section{Figures}\n\\section{References}\n",
        encoding="utf-8",
    )
    async with get_db(str(db_path)) as db:
        repo = WorkflowRepository(db)
        cite_repo = CitationRepository(db)
        await db.commit()
        result = await run_manuscript_contracts(
            repository=repo,
            citation_repository=cite_repo,
            workflow_id="wf-test",
            manuscript_md_path=str(manuscript_md),
            manuscript_tex_path=str(manuscript_tex),
            mode="soft",
        )
    assert any(v.code == "ROB_FIGURE_CAPTION_MISMATCH" for v in result.violations)


@pytest.mark.asyncio
async def test_manuscript_contract_allows_advanced_to_full_text_retrieval_phrase(tmp_path: Path) -> None:
    db_path = tmp_path / "runtime_contracts_prisma_advanced_phrase.db"
    manuscript_md = tmp_path / "doc_manuscript.md"
    manuscript_tex = tmp_path / "doc_manuscript.tex"
    manuscript_md.write_text(
        "\n".join(
            [
                "## Abstract",
                "**Background:** text",
                "**Objectives:** obj",
                "**Methods:** meth",
                "**Results:** res",
                "**Conclusions:** conc",
                "## Introduction",
                "Topic background.",
                "## Methods",
                "Two independent reviewers screened records.",
                "Protocol registration: not prospectively registered.",
                "## Results",
                "After title and abstract screening, 46 potentially relevant reports advanced to full-text retrieval.",
                "Of these, 32 reports could not be retrieved and 14 were assessed for eligibility, with 1 study included.",
                "Risk of bias was assessed.",
                "## Discussion",
                "Interpretation with caveats and conservative framing.",
                "## Conclusion",
                "Conclusion.",
                "## References",
                "[1] Ref",
            ]
        ),
        encoding="utf-8",
    )
    manuscript_tex.write_text(
        "\\section{Abstract}\n\\section{Introduction}\n\\section{Methods}\n\\section{Results}\n\\section{Discussion}\n\\section{Conclusion}\n\\section{References}\n",
        encoding="utf-8",
    )
    async with get_db(str(db_path)) as db:
        repo = WorkflowRepository(db)
        cite_repo = CitationRepository(db)
        await db.commit()
        result = await run_manuscript_contracts(
            repository=repo,
            citation_repository=cite_repo,
            workflow_id="wf-test",
            manuscript_md_path=str(manuscript_md),
            manuscript_tex_path=str(manuscript_tex),
            mode="soft",
        )
    assert all(v.code != "PRISMA_STATEMENT_MISSING" for v in result.violations)


@pytest.mark.asyncio
async def test_manuscript_contract_does_not_flag_grade_when_explicitly_not_performed(tmp_path: Path) -> None:
    db_path = tmp_path / "runtime_contracts_no_grade_phrase.db"
    manuscript_md = tmp_path / "doc_manuscript.md"
    manuscript_tex = tmp_path / "doc_manuscript.tex"
    manuscript_md.write_text(
        "\n".join(
            [
                "## Abstract",
                "**Background:** text",
                "**Objectives:** obj",
                "**Methods:** meth",
                "**Results:** res",
                "**Conclusions:** conc",
                "## Introduction",
                "Topic background.",
                "## Methods",
                "Two independent reviewers screened records.",
                "Protocol registration: not prospectively registered.",
                "## Results",
                "Of the 10 reports sought for full-text retrieval, 2 reports were not retrieved and 8 were assessed for eligibility, with 3 studies included.",
                "No GRADE certainty assessment was performed for this run.",
                "Risk of bias was assessed.",
                "## Discussion",
                "Interpretation with caveats and conservative framing.",
                "## Conclusion",
                "Conclusion.",
                "## References",
                "[1] Ref",
            ]
        ),
        encoding="utf-8",
    )
    manuscript_tex.write_text(
        "\\section{Abstract}\n\\section{Introduction}\n\\section{Methods}\n\\section{Results}\n\\section{Discussion}\n\\section{Conclusion}\n\\section{References}\n",
        encoding="utf-8",
    )
    async with get_db(str(db_path)) as db:
        repo = WorkflowRepository(db)
        cite_repo = CitationRepository(db)
        await db.commit()
        result = await run_manuscript_contracts(
            repository=repo,
            citation_repository=cite_repo,
            workflow_id="wf-test",
            manuscript_md_path=str(manuscript_md),
            manuscript_tex_path=str(manuscript_tex),
            mode="soft",
        )
    assert all(v.code != "GRADE_UNGROUNDED" for v in result.violations)


@pytest.mark.asyncio
async def test_manuscript_contract_does_not_flag_grade_from_reference_entry(tmp_path: Path) -> None:
    db_path = tmp_path / "runtime_contracts_grade_reference_only.db"
    manuscript_md = tmp_path / "doc_manuscript.md"
    manuscript_tex = tmp_path / "doc_manuscript.tex"
    manuscript_md.write_text(
        "\n".join(
            [
                "## Abstract",
                "**Background:** text",
                "**Objectives:** obj",
                "**Methods:** meth",
                "**Results:** res",
                "**Conclusions:** conc",
                "## Introduction",
                "Topic background.",
                "## Methods",
                "Two independent reviewers screened records.",
                "Protocol registration: not prospectively registered.",
                "## Results",
                "Of the 10 reports sought for full-text retrieval, 2 reports were not retrieved and 8 were assessed for eligibility, with 3 studies included.",
                "Risk of bias was assessed.",
                "Two studies were later upgraded to the highest reviewer confidence band.",
                "## Discussion",
                "Interpretation with caveats and conservative framing.",
                "## Conclusion",
                "Conclusion.",
                "## References",
                "[1] Guyatt G, Oxman AD, Akl EA. GRADE guidelines: 1. Introduction-GRADE evidence profiles and summary of findings tables. J Clin Epidemiol. 2011.",
            ]
        ),
        encoding="utf-8",
    )
    manuscript_tex.write_text(
        "\\section{Abstract}\n\\section{Introduction}\n\\section{Methods}\n\\section{Results}\n\\section{Discussion}\n\\section{Conclusion}\n\\section{References}\n",
        encoding="utf-8",
    )
    async with get_db(str(db_path)) as db:
        repo = WorkflowRepository(db)
        cite_repo = CitationRepository(db)
        await db.commit()
        result = await run_manuscript_contracts(
            repository=repo,
            citation_repository=cite_repo,
            workflow_id="wf-test",
            manuscript_md_path=str(manuscript_md),
            manuscript_tex_path=str(manuscript_tex),
            mode="soft",
        )
    assert all(v.code != "GRADE_UNGROUNDED" for v in result.violations)


def test_validate_ieee_no_abstract():
    tex = "\\begin{document}\\end{document}"
    bib = ""
    r = validate_ieee(tex, bib)
    assert not r.passed
    assert any("abstract" in e.lower() for e in r.errors)


def test_validate_ieee_accepts_comma_separated_cite_groups() -> None:
    tex = (
        "\\begin{abstract} " + "word " * 170 + "\\end{abstract}\n"
        "Evidence \\cite{Smith2020,Jones2021} and \\cite{Brown2022}."
    )
    bib = "@article{Smith2020,title={A}}\n@article{Jones2021,title={B}}\n@article{Brown2022,title={C}}\n"
    result = validate_ieee(tex, bib)
    assert result.passed, result.errors
    assert all("Unresolved citations" not in err for err in result.errors)


def test_validate_ieee_word_count_ignores_latex_command_tokens() -> None:
    tex = "\\begin{abstract} " + ("alpha " * 240) + "\\cite{Smith2020,Jones2021} " + ("beta " * 8) + "\\end{abstract}\n"
    bib = "@article{Smith2020,title={A}}\n@article{Jones2021,title={B}}\n"
    result = validate_ieee(tex, bib)
    assert result.passed, result.errors
    assert all("Abstract too long" not in err for err in result.errors)


def test_validate_prisma_basic():
    md = "This systematic review examines objectives and methods. We searched PubMed and MEDLINE."
    r = validate_prisma(None, md)
    assert r.source_state == "validated_md"
    assert r.primary_total == 27
    assert len(r.items) >= 40
    assert (r.reported_count + r.partial_count) >= 1
    assert r.items


# ---------------------------------------------------------------------------
# _escape_latex: property-based sustainability tests
#
# These tests use Hypothesis to generate arbitrary Unicode text rather than
# maintaining a hand-picked list of example characters.  The invariant being
# tested is structural ("the output is always ASCII-clean") not example-based
# ("these specific characters map to these specific commands"), which means
# the tests never need updating as new Unicode chars appear in LLM output.
# ---------------------------------------------------------------------------

# Characters the LLM writing model (Gemini) realistically produces:
# - BMP text (most common: Latin, Greek, accented letters, common symbols)
# - Typographic punctuation (smart quotes, dashes)
# Surrogate code points (U+D800-U+DFFF) are excluded because Python strings
# should never contain them -- they are encoding artefacts.
_LLM_TEXT = st.text(
    alphabet=st.characters(
        exclude_categories=("Cs",),  # exclude surrogates
    ),
    min_size=0,
    max_size=200,
)


@given(_LLM_TEXT)
@settings(max_examples=500)
def test_escape_latex_always_ascii_output(text: str) -> None:
    """PROPERTY: _escape_latex(any_unicode) must always produce ASCII-only output.

    This is the key regression guard.  If a new Unicode character appears in
    LLM output that has no LaTeX mapping, the last-resort guard in _escape_latex
    replaces it with [?] and logs a warning rather than silently passing a
    non-ASCII char through to pdflatex.
    """
    result = _escape_latex(text)
    non_ascii = [c for c in result if ord(c) > 126]
    assert non_ascii == [], f"Non-ASCII chars remain in _escape_latex output: {non_ascii!r} (input was: {text!r})"


# ---------------------------------------------------------------------------
# Specific behavioural assertions (NOT example-based, but spec assertions):
# these test the CONTRACT of the function, not specific Unicode codepoints.
# ---------------------------------------------------------------------------


@given(st.just("\u2014"))
def test_escape_latex_emdash_uses_triple_dash(dash: str) -> None:
    """CONTRACT: em-dash must become --- (IEEEtran convention), not \\textemdash."""
    result = _escape_latex(f"word{dash}word")
    assert "---" in result
    assert "\\textemdash" not in result


@given(st.just("\u2013"))
def test_escape_latex_endash_uses_double_dash(dash: str) -> None:
    """CONTRACT: en-dash must become -- (IEEEtran convention), not \\textendash."""
    result = _escape_latex(f"word{dash}word")
    assert "--" in result
    assert "\\textendash" not in result


def test_escape_latex_smart_quotes_use_standard_ligatures() -> None:
    """CONTRACT: smart quotes must become standard LaTeX ligatures, not \\text* commands."""
    assert "``" in _escape_latex("\u201chello\u201d")
    assert "''" in _escape_latex("\u201chello\u201d")
    assert "\\textquotedblleft" not in _escape_latex("\u201c")
    assert "\\textquotedblright" not in _escape_latex("\u201d")


@given(st.from_regex(r"\\(?:cite|textbf|textit|emph)\{[A-Za-z0-9_:]+\}", fullmatch=True))
def test_escape_latex_preserves_latex_commands(cmd: str) -> None:
    """PROPERTY: any \\cite{...} / \\textbf{...} command must survive unchanged.

    Hypothesis generates arbitrary valid LaTeX command strings so we test the
    protect/restore mechanism against a wide variety of citekeys and arguments,
    not just the specific example we happened to encounter in real manuscripts.
    """
    result = _escape_latex(f"prefix {cmd} suffix_word")
    assert cmd in result, f"LaTeX command {cmd!r} was corrupted by _escape_latex.\nOutput: {result!r}"


def test_escape_latex_special_chars_are_escaped() -> None:
    """CONTRACT: the five LaTeX special chars must always be escaped."""
    s = "50% cost & benefit #1 x_y $10"
    result = _escape_latex(s)
    assert "\\%" in result
    assert "\\&" in result
    assert "\\#" in result
    assert "\\_" in result
    assert "\\$" in result


# ---------------------------------------------------------------------------
# Table generation -- tabularx invariants
# ---------------------------------------------------------------------------


def test_md_table_uses_tabularx() -> None:
    """_convert_md_table_to_latex must emit tabularx, never bare tabular."""
    lines = ["| A | B | C |", "|---|---|---|", "| x | y | z |"]
    out = "\n".join(_convert_md_table_to_latex(lines, set(), {}))
    assert "tabularx" in out
    # \end{tabular} (without the 'x') must not appear -- would be malformed
    assert "\\end{tabular}" not in out
    # Table must always fill the full page width
    assert "\\textwidth" in out


def test_md_table_wide_cols_uses_tabcolsep() -> None:
    """Tables with more than 5 columns emit a tabcolsep override."""
    header = "| " + " | ".join(f"H{i}" for i in range(9)) + " |"
    sep = "| " + " | ".join(["---"] * 9) + " |"
    row = "| " + " | ".join(f"v{i}" for i in range(9)) + " |"
    out = "\n".join(_convert_md_table_to_latex([header, sep, row], set(), {}))
    assert "tabcolsep" in out


def test_md_table_narrow_no_tabcolsep() -> None:
    """Tables with 5 or fewer columns do NOT inject a tabcolsep override."""
    lines = ["| A | B | C |", "|---|---|---|", "| x | y | z |"]
    out = "\n".join(_convert_md_table_to_latex(lines, set(), {}))
    assert "tabcolsep" not in out


def test_md_table_arraystretch_always_present() -> None:
    """arraystretch is emitted for all tables regardless of column count."""
    lines = ["| A | B |", "|---|---|", "| 1 | 2 |"]
    out = "\n".join(_convert_md_table_to_latex(lines, set(), {}))
    assert "arraystretch" in out


def test_md_table_empty_returns_empty() -> None:
    """An empty input produces no output without raising."""
    assert _convert_md_table_to_latex([], set(), {}) == []


def test_markdown_to_latex_splits_known_run_on_methods_heading() -> None:
    md = (
        "# Title\n\n"
        "**Background:** Background.\n"
        "**Objectives:** Objective.\n"
        "**Methods:** Methods.\n"
        "**Results:** Results.\n"
        "**Conclusion:** Conclusion.\n"
        "**Keywords:** a, b\n\n"
        "## Methods\n\n"
        "### Eligibility Criteria Studies were included between 2000 and 2026.\n"
    )
    out = markdown_to_latex(md, citekeys=set())
    assert "\\subsection{Eligibility Criteria}" in out
    assert "Studies were included between 2000 and 2026." in out


def test_markdown_to_latex_strips_numeric_citations_from_headings() -> None:
    md = (
        "# Title\n\n"
        "**Background:** Background.\n"
        "**Objectives:** Objective.\n"
        "**Methods:** Methods.\n"
        "**Results:** Results.\n"
        "**Conclusion:** Conclusion.\n"
        "**Keywords:** a, b\n\n"
        "## Results\n\n"
        "### Synthesis of Findings [6] [8]\n"
    )
    out = markdown_to_latex(md, citekeys={"RefA", "RefB"}, num_to_citekey={"6": "RefA", "8": "RefB"})
    assert "\\subsection{Synthesis of Findings}" in out
    assert "[6]" not in out
    assert "[8]" not in out


def test_markdown_to_latex_trims_oversized_heading_spillover() -> None:
    md = (
        "# Title\n\n"
        "**Background:** Background.\n"
        "**Objectives:** Objective.\n"
        "**Methods:** Methods.\n"
        "**Results:** Results.\n"
        "**Conclusion:** Conclusion.\n"
        "**Keywords:** a, b\n\n"
        "## Results\n\n"
        "### Synthesis of Findings Due to heterogeneity and methodological differences across included studies\n"
    )
    out = markdown_to_latex(md, citekeys=set())
    assert "\\subsection{Synthesis of Findings}" in out


def test_markdown_to_latex_strips_numeric_citation_list_from_heading() -> None:
    md = (
        "# Title\n\n"
        "**Background:** Background.\n"
        "**Objectives:** Objective.\n"
        "**Methods:** Methods.\n"
        "**Results:** Results.\n"
        "**Conclusion:** Conclusion.\n"
        "**Keywords:** a, b\n\n"
        "## Results\n\n"
        "### Synthesis of Findings [6, 8]\n"
    )
    out = markdown_to_latex(md, citekeys={"RefA", "RefB"}, num_to_citekey={"6": "RefA", "8": "RefB"})
    assert "\\subsection{Synthesis of Findings}" in out
    assert "[6, 8]" not in out


def test_markdown_to_latex_trims_heading_spillover_after_because_clause() -> None:
    md = (
        "# Title\n\n"
        "**Background:** Background.\n"
        "**Objectives:** Objective.\n"
        "**Methods:** Methods.\n"
        "**Results:** Results.\n"
        "**Conclusion:** Conclusion.\n"
        "**Keywords:** a, b\n\n"
        "## Results\n\n"
        "### Synthesis of Findings because heterogeneity was high across studies\n"
    )
    out = markdown_to_latex(md, citekeys=set())
    assert "\\subsection{Synthesis of Findings}" in out


def test_normalize_subsection_heading_layout_joins_connector_with_next_title_line() -> None:
    text = "### Data Collection Process and\n\nData Items\nData extraction was standardized."
    out = _normalize_subsection_heading_layout(text)
    assert "### Data Collection Process and Data Items" in out
    assert "Data extraction was standardized." in out


def test_normalize_subsection_heading_layout_moves_spill_token_into_body() -> None:
    text = "### Synthesis of Findings Due\n\nto heterogeneity, meta-analysis was not feasible."
    out = _normalize_subsection_heading_layout(text)
    assert "### Synthesis of Findings" in out
    assert "Due to heterogeneity, meta-analysis was not feasible." in out


def test_normalize_subsection_heading_layout_splits_such_as_run_on_heading() -> None:
    text = "#### Other Outcomes such as feasibility and utility considerations."
    out = _normalize_subsection_heading_layout(text)
    assert "#### Other Outcomes" in out
    assert "such as feasibility and utility considerations." in out


def test_normalize_subsection_heading_layout_preserves_joined_title_fragment() -> None:
    text = "### Data Collection Process and Data Items"
    out = _normalize_subsection_heading_layout(text)
    assert "### Data Collection Process and Data Items" in out
    assert "\n\nData Items\n" not in out


def test_normalize_subsection_heading_layout_keeps_comparison_with_prior_work_heading() -> None:
    text = "### Comparison with Prior Work"
    out = _normalize_subsection_heading_layout(text)
    assert "### Comparison with Prior Work" in out
    assert "\n\nWork\n" not in out


def test_normalize_subsection_heading_layout_splits_search_strategy_run_on_heading() -> None:
    text = "### Search Strategy combined keywords related to simulation and AI. Boolean operators were used."
    out = _normalize_subsection_heading_layout(text)
    assert "### Search Strategy" in out
    assert "combined keywords related to simulation and AI." in out


def test_quality_assessment_coverage_table_includes_all_included_studies() -> None:
    papers = [
        SimpleNamespace(paper_id="p1", authors=["Smith A"], year=2023),
        SimpleNamespace(paper_id="p2", authors=["Jones B"], year=2022),
        SimpleNamespace(paper_id="p3", authors=["Lee C"], year=2021),
    ]
    rob2 = [SimpleNamespace(paper_id="p1", overall_judgment=SimpleNamespace(value="low"))]
    robins = [SimpleNamespace(paper_id="p2", overall_judgment=SimpleNamespace(value="serious"))]
    mmat = [SimpleNamespace(paper_id="p3", overall_score=4)]

    out = build_quality_assessment_coverage_table(
        papers,
        rob2_assessments=rob2,
        robins_i_assessments=robins,
        mmat_assessments=mmat,
    )
    assert "## Quality Assessment Coverage" in out
    assert "| RoB 2 | Low |" in out
    assert "| ROBINS-I | Serious |" in out
    assert "| MMAT | score 4/5 |" in out


@pytest.mark.asyncio
async def test_copy_included_study_pdfs_copies_only_included_pdf_files(tmp_path: Path) -> None:
    run_dir = tmp_path / "run"
    run_dir.mkdir(parents=True, exist_ok=True)
    db_path = run_dir / "runtime.db"
    papers_dir = run_dir / "papers"
    papers_dir.mkdir(parents=True, exist_ok=True)

    (papers_dir / "paper-1.pdf").write_bytes(b"%PDF-1.4 minimal test pdf bytes for copy test\n")
    (papers_dir / "paper-2.txt").write_text("text-2", encoding="utf-8")
    (papers_dir / "paper-3.pdf").write_bytes(b"%PDF-1.4 excluded study pdf\n")

    manifest = {
        "paper-1": {"file_path": str(papers_dir / "paper-1.pdf"), "file_type": "pdf"},
        "paper-2": {"file_path": str(papers_dir / "paper-2.txt"), "file_type": "txt"},
        "paper-3": {"file_path": str(papers_dir / "paper-3.pdf"), "file_type": "pdf"},
    }
    (run_dir / "data_papers_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    workflow_id = "wf-copy-pdfs"
    async with get_db(str(db_path)) as db:
        await db.execute(
            "INSERT INTO workflows (workflow_id, topic, config_hash, status) VALUES (?, ?, ?, ?)",
            (workflow_id, "Topic", "hash", "completed"),
        )
        for paper_id in ("paper-1", "paper-2", "paper-3"):
            await db.execute(
                """
                INSERT INTO papers (paper_id, title, authors, year, source_database, doi, url)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (paper_id, paper_id, "Author", 2024, "testdb", None, None),
            )
        await db.execute(
            """
            INSERT INTO dual_screening_results
                (workflow_id, paper_id, stage, agreement, final_decision, adjudication_needed)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (workflow_id, "paper-1", "fulltext", 1, "include", 0),
        )
        await db.execute(
            """
            INSERT INTO dual_screening_results
                (workflow_id, paper_id, stage, agreement, final_decision, adjudication_needed)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (workflow_id, "paper-2", "fulltext", 1, "include", 0),
        )
        await db.execute(
            """
            INSERT INTO dual_screening_results
                (workflow_id, paper_id, stage, agreement, final_decision, adjudication_needed)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (workflow_id, "paper-3", "fulltext", 1, "exclude", 0),
        )
        await db.commit()

    dst_dir = run_dir / "submission" / "study_pdfs"
    copied = await _copy_included_study_pdfs(str(db_path), workflow_id, run_dir, dst_dir)
    assert copied == 1
    assert (dst_dir / "paper-1.pdf").exists()
    assert not (dst_dir / "paper-2.pdf").exists()
    assert not (dst_dir / "paper-3.pdf").exists()


@pytest.mark.asyncio
async def test_copy_included_study_pdfs_missing_manifest_returns_zero(tmp_path: Path) -> None:
    run_dir = tmp_path / "run"
    run_dir.mkdir(parents=True, exist_ok=True)
    db_path = run_dir / "runtime.db"
    workflow_id = "wf-no-manifest"
    async with get_db(str(db_path)) as db:
        await db.execute(
            "INSERT INTO workflows (workflow_id, topic, config_hash, status) VALUES (?, ?, ?, ?)",
            (workflow_id, "Topic", "hash", "completed"),
        )
        await db.commit()
    dst_dir = run_dir / "submission" / "study_pdfs"
    copied = await _copy_included_study_pdfs(str(db_path), workflow_id, run_dir, dst_dir)
    assert copied == 0
    assert dst_dir.exists()


def test_normalize_subsection_heading_layout_splits_inline_h2_sections() -> None:
    text = "## Abstract **Background:** A. **Results:** B. ## Introduction Intro line."
    out = _normalize_subsection_heading_layout(text)
    assert "## Abstract **Background:** A. **Results:** B." in out
    assert "## Introduction Intro line." in out
    assert "\n\n## Introduction" in out


def test_extract_disclosed_included_counts_accepts_ultimately_included_phrase() -> None:
    md = (
        "## Results\n"
        "Of the 12 reports sought for full-text retrieval, 2 could not be retrieved, "
        "with 10 studies ultimately included.\n"
    )
    counts = _extract_disclosed_included_counts(md)
    assert 10 in counts


@pytest.mark.asyncio
async def test_manuscript_contract_allows_prisma_variants_full_text_and_could_not(tmp_path: Path) -> None:
    db_path = tmp_path / "runtime_contracts_prisma_variants.db"
    manuscript_md = tmp_path / "doc_manuscript.md"
    manuscript_tex = tmp_path / "doc_manuscript.tex"
    manuscript_md.write_text(
        "\n".join(
            [
                "## Abstract",
                "**Background:** text",
                "**Objectives:** obj",
                "**Methods:** meth",
                "**Results:** res",
                "**Conclusions:** conc",
                "## Introduction",
                "Topic background.",
                "## Methods",
                "Two independent reviewers screened records.",
                "Protocol registration: not prospectively registered.",
                "## Results",
                (
                    "Of the 12 reports sought for full-text retrieval, 2 reports could not be retrieved "
                    "and 10 were assessed for eligibility, with 10 studies ultimately included."
                ),
                "Risk of bias was assessed with RoB 2.",
                "## Discussion",
                "Discussion.",
                "## Conclusion",
                "Conclusion.",
                "## References",
                "[1] Ref",
            ]
        ),
        encoding="utf-8",
    )
    manuscript_tex.write_text(
        "\\section{Abstract}\n\\section{Introduction}\n\\section{Methods}\n\\section{Results}\n\\section{Discussion}\n\\section{Conclusion}\n\\section{References}\n",
        encoding="utf-8",
    )
    async with get_db(str(db_path)) as db:
        repo = WorkflowRepository(db)
        cite_repo = CitationRepository(db)
        await db.commit()
        result = await run_manuscript_contracts(
            repository=repo,
            citation_repository=cite_repo,
            workflow_id="wf-test",
            manuscript_md_path=str(manuscript_md),
            manuscript_tex_path=str(manuscript_tex),
            mode="soft",
        )
    assert all(v.code != "PRISMA_STATEMENT_MISSING" for v in result.violations)


@pytest.mark.asyncio
async def test_manuscript_contract_allows_prisma_variants_irretrievable_phrase(tmp_path: Path) -> None:
    db_path = tmp_path / "runtime_contracts_prisma_variants_irretrievable.db"
    manuscript_md = tmp_path / "doc_manuscript.md"
    manuscript_tex = tmp_path / "doc_manuscript.tex"
    manuscript_md.write_text(
        "\n".join(
            [
                "## Abstract",
                "**Background:** text",
                "**Objectives:** obj",
                "**Methods:** meth",
                "**Results:** res",
                "**Conclusions:** conc",
                "## Introduction",
                "Topic background.",
                "## Methods",
                "Two independent reviewers screened records.",
                "Protocol registration: not prospectively registered.",
                "## Results",
                (
                    "After title and abstract screening, 66 reports for full-text retrieval remained. "
                    "Despite retrieval attempts, 33 reports remained irretrievable and 33 were assessed "
                    "for eligibility, with 10 studies ultimately included."
                ),
                "Risk of bias was assessed with RoB 2.",
                "## Discussion",
                "Discussion.",
                "## Conclusion",
                "Conclusion.",
                "## References",
                "[1] Ref",
            ]
        ),
        encoding="utf-8",
    )
    manuscript_tex.write_text(
        "\\section{Abstract}\n\\section{Introduction}\n\\section{Methods}\n\\section{Results}\n\\section{Discussion}\n\\section{Conclusion}\n\\section{References}\n",
        encoding="utf-8",
    )
    async with get_db(str(db_path)) as db:
        repo = WorkflowRepository(db)
        cite_repo = CitationRepository(db)
        await db.commit()
        result = await run_manuscript_contracts(
            repository=repo,
            citation_repository=cite_repo,
            workflow_id="wf-test",
            manuscript_md_path=str(manuscript_md),
            manuscript_tex_path=str(manuscript_tex),
            mode="soft",
        )
    assert all(v.code != "PRISMA_STATEMENT_MISSING" for v in result.violations)


@pytest.mark.asyncio
async def test_manuscript_contract_allows_prisma_variants_subsequently_sought_phrase(tmp_path: Path) -> None:
    db_path = tmp_path / "runtime_contracts_prisma_variants_subsequently.db"
    manuscript_md = tmp_path / "doc_manuscript.md"
    manuscript_tex = tmp_path / "doc_manuscript.tex"
    manuscript_md.write_text(
        "\n".join(
            [
                "## Abstract",
                "**Background:** text",
                "**Objectives:** obj",
                "**Methods:** meth",
                "**Results:** res",
                "**Conclusions:** conc",
                "## Introduction",
                "Topic background.",
                "## Methods",
                "Two independent reviewers screened records.",
                "Protocol registration: not prospectively registered.",
                "## Results",
                (
                    "After title and abstract screening, 66 reports were subsequently sought for full\u2011text retrieval. "
                    "Despite retrieval attempts, 33 reports remained irretrievable and 33 were assessed for eligibility, "
                    "with 10 studies ultimately included."
                ),
                "Risk of bias was assessed with RoB 2.",
                "## Discussion",
                "Discussion.",
                "## Conclusion",
                "Conclusion.",
                "## References",
                "[1] Ref",
            ]
        ),
        encoding="utf-8",
    )
    manuscript_tex.write_text(
        "\\section{Abstract}\n\\section{Introduction}\n\\section{Methods}\n\\section{Results}\n\\section{Discussion}\n\\section{Conclusion}\n\\section{References}\n",
        encoding="utf-8",
    )
    async with get_db(str(db_path)) as db:
        repo = WorkflowRepository(db)
        cite_repo = CitationRepository(db)
        await db.commit()
        result = await run_manuscript_contracts(
            repository=repo,
            citation_repository=cite_repo,
            workflow_id="wf-test",
            manuscript_md_path=str(manuscript_md),
            manuscript_tex_path=str(manuscript_tex),
            mode="soft",
        )
    assert all(v.code != "PRISMA_STATEMENT_MISSING" for v in result.violations)


@pytest.mark.asyncio
async def test_manuscript_contract_allows_prisma_variants_sought_for_remaining_reports(tmp_path: Path) -> None:
    db_path = tmp_path / "runtime_contracts_prisma_variants_remaining_reports.db"
    manuscript_md = tmp_path / "doc_manuscript.md"
    manuscript_tex = tmp_path / "doc_manuscript.tex"
    manuscript_md.write_text(
        "\n".join(
            [
                "## Abstract",
                "**Background:** text",
                "**Objectives:** obj",
                "**Methods:** meth",
                "**Results:** res",
                "**Conclusions:** conc",
                "## Introduction",
                "Topic background.",
                "## Methods",
                "Two independent reviewers screened records.",
                "Protocol registration: not prospectively registered.",
                "## Results",
                (
                    "After title and abstract screening, we sought full-text retrieval for the remaining 66 reports. "
                    "33 reports could not be retrieved and 33 were assessed for eligibility, with 10 studies included."
                ),
                "Risk of bias was assessed with RoB 2.",
                "## Discussion",
                "Discussion.",
                "## Conclusion",
                "Conclusion.",
                "## References",
                "[1] Ref",
            ]
        ),
        encoding="utf-8",
    )
    manuscript_tex.write_text(
        "\\section{Abstract}\n\\section{Introduction}\n\\section{Methods}\n\\section{Results}\n\\section{Discussion}\n\\section{Conclusion}\n\\section{References}\n",
        encoding="utf-8",
    )
    async with get_db(str(db_path)) as db:
        repo = WorkflowRepository(db)
        cite_repo = CitationRepository(db)
        await db.commit()
        result = await run_manuscript_contracts(
            repository=repo,
            citation_repository=cite_repo,
            workflow_id="wf-test",
            manuscript_md_path=str(manuscript_md),
            manuscript_tex_path=str(manuscript_tex),
            mode="soft",
        )
    assert all(v.code != "PRISMA_STATEMENT_MISSING" for v in result.violations)


@pytest.mark.asyncio
async def test_manuscript_contract_ignores_snake_case_in_markdown_image_paths(tmp_path: Path) -> None:
    db_path = tmp_path / "runtime_contracts_snake_image_paths.db"
    manuscript_md = tmp_path / "doc_manuscript.md"
    manuscript_tex = tmp_path / "doc_manuscript.tex"
    manuscript_md.write_text(
        "\n".join(
            [
                "## Abstract",
                "**Background:** text",
                "**Objectives:** obj",
                "**Methods:** meth",
                "**Results:** res",
                "**Conclusions:** conc",
                "## Introduction",
                "Topic background.",
                "## Methods",
                "Two independent reviewers screened records.",
                "## Results",
                "Of the 10 reports sought for full-text retrieval, 2 reports were not retrieved and 8 were assessed for eligibility, with 8 studies included.",
                "Risk of bias was assessed.",
                "![Fig. 1: PRISMA flow](fig_prisma_flow.png)",
                "## Discussion",
                "Discussion.",
                "## Conclusion",
                "Conclusion.",
                "## References",
                "[1] Ref",
            ]
        ),
        encoding="utf-8",
    )
    manuscript_tex.write_text(
        "\\section{Abstract}\n\\section{Introduction}\n\\section{Methods}\n\\section{Results}\n\\section{Discussion}\n\\section{Conclusion}\n\\section{References}\n",
        encoding="utf-8",
    )
    async with get_db(str(db_path)) as db:
        repo = WorkflowRepository(db)
        cite_repo = CitationRepository(db)
        await db.commit()
        result = await run_manuscript_contracts(
            repository=repo,
            citation_repository=cite_repo,
            workflow_id="wf-test",
            manuscript_md_path=str(manuscript_md),
            manuscript_tex_path=str(manuscript_tex),
            mode="soft",
        )
    assert all(v.code != "SNAKE_CASE_LEAKAGE" for v in result.violations)


def test_markdown_to_latex_does_not_emit_h1_as_section() -> None:
    md = (
        "# A Systematic Review: Sample Title\n\n"
        "## Abstract\n\n"
        "**Background:** Background text.\n"
        "**Objectives:** Objective text.\n"
        "**Methods:** Method text.\n"
        "**Results:** Result text.\n"
        "**Conclusions:** Conclusion text.\n\n"
        "## Introduction\n\n"
        "Intro body.\n"
    )
    out = markdown_to_latex(md, citekeys=set())
    assert "\\section{A Systematic Review" not in out
    assert "\\section{Introduction}" in out


@pytest.mark.asyncio
async def test_manuscript_contract_does_not_flag_large_language_model_phrase(tmp_path: Path) -> None:
    db_path = tmp_path / "runtime_contracts_llm_phrase.db"
    manuscript_md = tmp_path / "doc_manuscript.md"
    manuscript_tex = tmp_path / "doc_manuscript.tex"
    manuscript_md.write_text(
        "\n".join(
            [
                "## Abstract",
                "**Background:** text",
                "**Objectives:** obj",
                "**Methods:** meth",
                "**Results:** res",
                "**Conclusions:** conc",
                "## Introduction",
                "Large language model tutoring systems were evaluated in health education.",
                "## Methods",
                "Two independent reviewers screened records.",
                "## Results",
                "Of the 6 reports sought for full-text retrieval, 1 report was not retrieved and 5 were assessed for eligibility, with 5 studies included.",
                "Risk of bias was assessed.",
                "## Discussion",
                "Discussion.",
                "## Conclusion",
                "Conclusion.",
                "## References",
                "[1] Ref",
            ]
        ),
        encoding="utf-8",
    )
    manuscript_tex.write_text(
        "\\section{Abstract}\n\\section{Introduction}\n\\section{Methods}\n\\section{Results}\n\\section{Discussion}\n\\section{Conclusion}\n\\section{References}\n",
        encoding="utf-8",
    )
    async with get_db(str(db_path)) as db:
        repo = WorkflowRepository(db)
        cite_repo = CitationRepository(db)
        await db.commit()
        result = await run_manuscript_contracts(
            repository=repo,
            citation_repository=cite_repo,
            workflow_id="wf-test",
            manuscript_md_path=str(manuscript_md),
            manuscript_tex_path=str(manuscript_tex),
            mode="soft",
        )
    assert all(v.code != "AI_LEAKAGE" for v in result.violations)


@pytest.mark.asyncio
async def test_manuscript_contract_detects_degenerate_discussion_repetition(tmp_path: Path) -> None:
    db_path = tmp_path / "runtime_contracts_degenerate.db"
    manuscript_md = tmp_path / "doc_manuscript.md"
    manuscript_tex = tmp_path / "doc_manuscript.tex"
    manuscript_md.write_text(
        "\n".join(
            [
                "## Abstract",
                "**Background:** text",
                "**Objectives:** obj",
                "**Methods:** meth",
                "**Results:** res",
                "**Conclusions:** conc",
                "## Introduction",
                "Topic background.",
                "## Methods",
                "Two independent reviewers screened records.",
                "Protocol registration: not prospectively registered.",
                "Web of Science was searched but could not be queried due to an API error and returned no records.",
                "## Results",
                "Of the 12 reports sought for full-text retrieval, 2 reports could not be retrieved and 10 were assessed for eligibility, with 10 studies ultimately included.",
                "Risk of bias was assessed with RoB 2.",
                "## Discussion",
                "### Principal Findings",
                "The review indicates mixed evidence with substantial heterogeneity across settings and interventions.",
                "### Comparison with Prior Work",
                "Work",
                "",
                "Work",
                "",
                "Work",
                "### Strengths and Limitations",
                "Strengths and limitations were considered in interpretation.",
                "## Conclusion",
                "Conclusion with cautious interpretation.",
                "## References",
                "[1] Ref",
            ]
        ),
        encoding="utf-8",
    )
    manuscript_tex.write_text(
        "\\section{Abstract}\n\\section{Introduction}\n\\section{Methods}\n\\section{Results}\n\\section{Discussion}\n\\section{Conclusion}\n\\section{References}\n",
        encoding="utf-8",
    )
    async with get_db(str(db_path)) as db:
        await db.execute(
            "INSERT INTO workflows (workflow_id, topic, config_hash, status) VALUES (?, ?, ?, ?)",
            ("wf-degenerate", "Topic", "hash", "completed"),
        )
        for pid in ("p1", "p2", "p3"):
            await db.execute(
                """
                INSERT INTO papers (paper_id, title, authors, year, source_database, doi, url)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (pid, f"Title {pid}", "Author", 2024, "testdb", None, None),
            )
            await db.execute(
                """
                INSERT INTO study_cohort_membership (workflow_id, paper_id, synthesis_eligibility)
                VALUES (?, ?, ?)
                """,
                ("wf-degenerate", pid, "included_primary"),
            )
        await db.commit()

    async with get_db(str(db_path)) as db:
        repo = WorkflowRepository(db)
        cite_repo = CitationRepository(db)
        result = await run_manuscript_contracts(
            repository=repo,
            citation_repository=cite_repo,
            workflow_id="wf-degenerate",
            manuscript_md_path=str(manuscript_md),
            manuscript_tex_path=str(manuscript_tex),
            mode="strict",
        )
    section_violations = [v for v in result.violations if v.code == "SECTION_CONTENT_INCOMPLETE"]
    assert section_violations
    assert "degenerate_repetition" in (section_violations[0].actual or "")


@pytest.mark.asyncio
async def test_manuscript_contract_detects_missing_figure_asset(tmp_path: Path) -> None:
    db_path = tmp_path / "runtime_missing_figure.db"
    manuscript_md = tmp_path / "doc_manuscript.md"
    manuscript_tex = tmp_path / "doc_manuscript.tex"
    manuscript_md.write_text(
        "\n".join(
            [
                "## Figures",
                "**Fig. 1.** Test figure",
                "![Fig. 1: Test figure](fig_missing.png)",
                "## References",
                "[1] Ref",
            ]
        ),
        encoding="utf-8",
    )
    manuscript_tex.write_text(
        "\\begin{figure}\n\\includegraphics{fig_missing.png}\n\\end{figure}\n",
        encoding="utf-8",
    )
    async with get_db(str(db_path)) as db:
        repo = WorkflowRepository(db)
        cite_repo = CitationRepository(db)
        await db.commit()
        result = await run_manuscript_contracts(
            repository=repo,
            citation_repository=cite_repo,
            workflow_id="wf-fig",
            manuscript_md_path=str(manuscript_md),
            manuscript_tex_path=str(manuscript_tex),
            mode="soft",
        )
    assert any(v.code == "FIGURE_ASSET_MISSING" for v in result.violations)


@pytest.mark.asyncio
async def test_manuscript_contract_detects_latex_markdown_figure_mismatch(tmp_path: Path) -> None:
    db_path = tmp_path / "runtime_figure_parity.db"
    manuscript_md = tmp_path / "doc_manuscript.md"
    manuscript_tex = tmp_path / "doc_manuscript.tex"
    (tmp_path / "fig_a.png").write_bytes(b"png-a")
    (tmp_path / "fig_b.png").write_bytes(b"png-b")
    manuscript_md.write_text(
        "\n".join(
            [
                "## Figures",
                "**Fig. 1.** A",
                "![Fig. 1: A](fig_a.png)",
                "## References",
                "[1] Ref",
            ]
        ),
        encoding="utf-8",
    )
    manuscript_tex.write_text(
        "\\begin{figure}\n\\includegraphics{fig_b.png}\n\\end{figure}\n",
        encoding="utf-8",
    )
    async with get_db(str(db_path)) as db:
        repo = WorkflowRepository(db)
        cite_repo = CitationRepository(db)
        await db.commit()
        result = await run_manuscript_contracts(
            repository=repo,
            citation_repository=cite_repo,
            workflow_id="wf-fig-mismatch",
            manuscript_md_path=str(manuscript_md),
            manuscript_tex_path=str(manuscript_tex),
            mode="soft",
        )
    assert any(v.code == "FIGURE_LATEX_MISMATCH" for v in result.violations)


@pytest.mark.asyncio
async def test_domain_term_floor_relaxes_for_small_included_cohort(tmp_path: Path) -> None:
    db_path = tmp_path / "runtime_contract_domain_floor.db"
    manuscript_md = tmp_path / "doc_manuscript.md"
    manuscript_tex = tmp_path / "doc_manuscript.tex"
    manuscript_md.write_text(
        "\n".join(
            [
                "## Abstract",
                "**Background:** text",
                "**Objectives:** obj",
                "**Methods:** meth",
                "**Results:** results mention digital vaccine record and SMART Health Cards.",
                "**Conclusions:** conc",
                "## Introduction",
                "This review focuses on digital vaccine record systems in rural care.",
                "## Methods",
                "Methods text.",
                "## Results",
                "Results text with SMART Health Cards evidence.",
                "## Discussion",
                "Discussion text.",
                "## Conclusion",
                "Conclusion text.",
                "## Acknowledgments",
                "Thanks.",
                "## References",
                "[1] Ref",
            ]
        ),
        encoding="utf-8",
    )
    manuscript_tex.write_text(
        "\\section{Abstract}\n\\section{Introduction}\n\\section{Methods}\n\\section{Results}\n"
        "\\section{Discussion}\n\\section{Conclusion}\n\\section{References}\n",
        encoding="utf-8",
    )
    review = ReviewConfig(
        research_question="What is the impact of QR-code-enabled vaccine records?",
        review_type=ReviewType.SYSTEMATIC,
        pico={
            "population": "rural communities",
            "intervention": "digital vaccine record systems",
            "comparison": "paper records",
            "outcome": "coverage and tracking efficiency",
        },
        keywords=["digital vaccine record", "SMART Health Cards"],
        domain="public health",
        scope="Digital immunization records in underserved settings.",
        domain_expert=DomainExpertConfig(
            canonical_terms=[
                "QR code vaccine record",
                "digital vaccine record",
                "SMART Health Cards",
                "vaccination certificate",
            ]
        ),
        inclusion_criteria=["Empirical studies."],
        exclusion_criteria=["Opinion pieces."],
        date_range_start=2015,
        date_range_end=2026,
        target_databases=["openalex"],
    )
    async with get_db(str(db_path)) as db:
        repo = WorkflowRepository(db)
        cite_repo = CitationRepository(db)
        await repo.create_workflow("wf-domain-floor", "topic", "hash")
        result = await run_manuscript_contracts(
            repository=repo,
            citation_repository=cite_repo,
            workflow_id="wf-domain-floor",
            manuscript_md_path=str(manuscript_md),
            manuscript_tex_path=str(manuscript_tex),
            mode="observe",
            review_config=review,
        )
    assert all(v.code != "DOMAIN_TERM_FIDELITY_WEAK" for v in result.violations)


def test_convert_to_numbered_citations_handles_long_groups_but_not_long_prose() -> None:
    keys = [f"Longsurnamestudy{n}Author2020" for n in range(1, 9)]
    citations = [(f"c{n}", key, None, f"Study {n}", "[]", 2020, "J", None) for n, key in enumerate(keys, 1)]

    numbered, ordered = convert_to_numbered_citations(f"Many studies agree [{', '.join(keys)}].", citations)
    assert numbered == "Many studies agree " + ", ".join(f"[{n}]" for n in range(1, 9)) + "."
    assert [row[1] for row in ordered] == keys

    prose = f"[this long aside explains the choice of outcome in a full sentence that nobody would call a citation, as in {keys[0]}, {keys[0]}]"
    kept, _ = convert_to_numbered_citations(prose, citations)
    assert kept == prose
