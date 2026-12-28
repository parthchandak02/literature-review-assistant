// @vitest-environment jsdom
import "@/test/dom"
import { describe, expect, it, vi } from "vitest"
import { render, screen } from "@testing-library/react"
import type { ScreenedPaper, ScreeningOverride } from "@/lib/api"
import { ScreeningPaperRow } from "./ScreeningPaperRow"
import type { ScreeningRowData } from "./screeningModel"

function makeRow(overrides: Partial<ScreenedPaper> = {}): ScreeningRowData {
  const paper: ScreenedPaper = {
    paper_id: "p1",
    title: "Pickleball and balance",
    authors: "",
    year: 2024,
    source_database: "pubmed",
    doi: null,
    abstract: null,
    stage: "title_abstract",
    decision: "exclude",
    reason: null,
    confidence: 0.9,
    ...overrides,
  }
  return {
    key: "p1",
    paper,
    title: paper.title ?? "",
    authors: "",
    abstract: "",
    reason: "",
    automationStep: paper.automation_step ?? null,
  }
}

function renderRow(row: ScreeningRowData, override: ScreeningOverride | null = null, expanded = false) {
  const noop = vi.fn()
  render(
    <div role="grid">
      <ScreeningPaperRow
        row={row}
        override={override}
        focused
        expanded={expanded}
        selected={false}
        onDecide={noop}
        onClearOverride={noop}
        onReasonChange={noop}
        onToggleExpanded={noop}
        onToggleSelected={noop}
        onFocusRow={noop}
      />
    </div>,
  )
  return {
    include: screen.getByRole("button", { name: "Include" }),
    exclude: screen.getByRole("button", { name: "Exclude" }),
  }
}

describe("ScreeningPaperRow decision buttons", () => {
  it("marks the AI default as pressed without the solid human fill", () => {
    const { include, exclude } = renderRow(makeRow())
    expect(exclude).toHaveAttribute("aria-pressed", "true")
    expect(exclude).toHaveAttribute("data-decision-source", "ai")
    expect(exclude.className).not.toMatch(/bg-intent-danger-solid/)
    expect(exclude.className).toMatch(/bg-intent-danger-subtle/)
    expect(include).toHaveAttribute("aria-pressed", "false")
    expect(include).not.toHaveAttribute("data-decision-source")
  })

  it("fills the button once a human override sets the final decision", () => {
    const { include, exclude } = renderRow(makeRow(), { paper_id: "p1", decision: "include" })
    expect(include).toHaveAttribute("aria-pressed", "true")
    expect(include).toHaveAttribute("data-decision-source", "human")
    expect(include.className).toMatch(/bg-intent-success-solid/)
    expect(exclude).toHaveAttribute("aria-pressed", "false")
    expect(exclude.className).not.toMatch(/bg-intent-danger/)
  })

  it("treats a saved human decision as human even without a pending override", () => {
    const { exclude } = renderRow(makeRow({ decided_by: "human_override" }))
    expect(exclude).toHaveAttribute("data-decision-source", "human")
    expect(exclude.className).toMatch(/bg-intent-danger-solid/)
  })
})

describe("ScreeningPaperRow automation removals", () => {
  it("labels the automated step instead of an AI decision", () => {
    renderRow(makeRow({ automation_step: "keyword_ranking", decided_by: "keyword_filter", confidence: null }))
    expect(screen.getByText(/Auto-removed · keyword ranking/)).toBeInTheDocument()
    expect(screen.queryByText(/AI: Exclude/)).not.toBeInTheDocument()
  })
})

describe("ScreeningPaperRow paper links", () => {
  it("links the paper URL when expanded without a DOI", () => {
    const url = "https://pubmed.ncbi.nlm.nih.gov/39104215/"
    renderRow(makeRow({ doi: null, url }), null, true)
    const link = screen.getByRole("link", { name: url })
    expect(link).toHaveAttribute("href", url)
    expect(link).toHaveAttribute("target", "_blank")
    expect(link).toHaveAttribute("rel", "noopener noreferrer")
    expect(screen.getByText("URL")).toBeInTheDocument()
  })

  it("links the DOI when a DOI is present even if a URL also exists", () => {
    renderRow(
      makeRow({ doi: "10.1001/jama.2024.1", url: "https://jamanetwork.com/article/1" }),
      null,
      true,
    )
    const link = screen.getByRole("link", { name: "10.1001/jama.2024.1" })
    expect(link).toHaveAttribute("href", "https://doi.org/10.1001/jama.2024.1")
    expect(screen.getByText("DOI")).toBeInTheDocument()
    expect(screen.queryByRole("link", { name: "https://jamanetwork.com/article/1" })).not.toBeInTheDocument()
  })

  it("renders no link when neither DOI nor URL is present and ignores non-http URLs", () => {
    renderRow(makeRow({ doi: null, url: "javascript:alert(1)" }), null, true)
    expect(screen.queryByRole("link")).not.toBeInTheDocument()
  })
})
