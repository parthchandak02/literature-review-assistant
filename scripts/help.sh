#!/usr/bin/env bash
# LitReview script index — plain-language routing for humans and agents.
# Canonical detail: docs/SCRIPTS.md
set -euo pipefail

cat <<'EOF'
LitReview scripts — what to run when

  Full reference: docs/SCRIPTS.md
  Per-script help: <script> --help  or  ./scripts/ops_pm2.sh help

WHEN YOU NEED TO...                          COMMAND
---------------------------------------------------------------------------
Restart local dev (api + ui)                  make pm2-restart
                                             ./scripts/ops_pm2.sh restart
Restart API only                             ./scripts/ops_pm2.sh restart --backend-only
Restart Vite dev only (5173)                 ./scripts/ops_pm2.sh restart --frontend-only

Ship frontend to production URL              make deploy-prod
                                             ./scripts/ops_pm2.sh restart --prod-ui

Run all tests before commit                  make check-local
Full pre-release gate                        make check-release

Check API docs match routes (one check)      make check-api
                                             uv run python scripts/check.py api

Validate replay test fixture                 uv run python scripts/check.py replay-fixture

Validate a workflow replay DB                uv run python scripts/check.py replay-workflow \\
                                               --workflow-id wf-XXXX --profile local --fail-on-error

Validate review YAML methodology profile     uv run python scripts/check.py config-methodology

Evaluate Jev vs LLM reviewer B (offline)     uv run python scripts/check.py jev-eval \\
                                               --db runs/<...>/runtime.db
  (add --live-sample N --confirm-live for a paid live re-screen)

Start config from a research question        uv run python scripts/review.py start \\
                                               --question "your question"

Monitor workflow stage (cron-friendly)       uv run python scripts/review.py watch \\
                                               --workflow-id wf-XXXX

Show run diagnostics                         uv run python scripts/review.py info \\
                                               --workflow-id wf-XXXX
Show run diagnostics + LLM cost summary      uv run python scripts/review.py info \\
  (offline; reads cost_records only)           --workflow-id wf-XXXX --costs

Fix manuscript sections on an old run        uv run python scripts/repair.py finalize \\
                                               --run-dir runs/<run_id>

Re-run failed extraction                     uv run python scripts/repair.py re-extract \\
                                               --run-dir runs/<run_id>

Patch missing citations                      uv run python scripts/repair.py inject-citations \\
                                               --workflow-id wf-XXXX

Redraw PRISMA figure + counts sidecar        uv run python scripts/regenerate_prisma.py \\
  (no LLM calls; --dry-run shows old vs new)   --run <run-dir | wf-XXXX> [--dry-run]

Rebuild replay test fixture after schema     uv run python scripts/repair.py regen-replay-fixture \\
                                               --workflow-id wf-XXXX

Hermes operator setup                        ./scripts/hermes.sh maintain
Back up reviews to Google Drive               ./scripts/backup.sh run   (status | restore | repair-modes)

Capture UX dashboard screenshots             python3 scripts/ux_screenshots.py <label>
  (Playwright + running UI; see AGENTS.md)     python3 scripts/ux_screening_preview.py <label>

ENTRYPOINTS (user-facing — use these)
  scripts/ops_pm2.sh   servers (PM2 restart, deploy)
  scripts/check.sh     run full test suites (local | release)
  scripts/check.py     individual quality checks (api | replay-fixture | replay-workflow | config-methodology | jev-eval)
  scripts/review.py    start | watch | info
  scripts/repair.py    fix old runs (finalize, re-extract, inject-citations, regen-replay-fixture)
  scripts/regenerate_prisma.py  redraw PRISMA figure + prisma_counts.json from runtime.db
  scripts/hermes.sh    Hermes maintain | link-skill
  scripts/ux_screenshots.py / ux_screening_preview.py  developer UX captures (not a release gate)

DO NOT call scripts/lib/* directly — implementation modules only.

Makefile aliases (old names still work): local-ci, release-check, parity
EOF
