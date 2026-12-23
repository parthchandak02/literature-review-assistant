# Scripts

Plain-language index for `scripts/`. Agents: read this before adding or invoking operational scripts.

**Quick terminal index:** `./scripts/help.sh` or `make scripts-help`

## Intent routing

| I need to... | Command |
|--------------|---------|
| Restart local dev (api + ui) | `make pm2-restart` or `./scripts/ops_pm2.sh restart` |
| Restart API only | `./scripts/ops_pm2.sh restart --backend-only` |
| Build frontend + serve on production URL | `make deploy-prod` or `./scripts/ops_pm2.sh restart --prod-ui` |
| Run all tests before commit | `make check-local` |
| Run full pre-release gate | `make check-release` |
| Verify API docs match FastAPI routes | `make check-api` or `uv run python scripts/check.py api` |
| Verify replay test fixture schema | `uv run python scripts/check.py replay-fixture` |
| Validate a workflow `runtime.db` replay | `uv run python scripts/check.py replay-workflow --workflow-id wf-XXXX --profile local --fail-on-error` |
| Compare Jev vs LLM reviewer B on a finished run (offline) | `uv run python scripts/check.py jev-eval --db runs/<...>/runtime.db` |
| Same, plus live re-screen of N papers (external API calls, costs money) | `uv run python scripts/check.py jev-eval --db <runtime.db> --live-sample N --confirm-live` |
| Validate scoping/systematic config YAML + methodology profile | `uv run python scripts/check.py config-methodology` |
| Phase 1 scoping acceptance gate (agents) | `uv run python .cursor/skills/verify-litreview/control_litreview.py phase1-gate --json` |
| Generate `config/review.yaml` from a question | `uv run python scripts/review.py start --question "..."` |
| Monitor workflow progress (low noise) | `uv run python scripts/review.py watch --workflow-id wf-XXXX` |
| Print run diagnostics | `uv run python scripts/review.py info --workflow-id wf-XXXX` |
| Print run diagnostics plus offline LLM cost summary from `cost_records` | `uv run python scripts/review.py info --workflow-id wf-XXXX --costs` (or `--run-dir runs/<run_id> --costs`) |
| Regenerate manuscript appended sections | `uv run python scripts/repair.py finalize --run-dir runs/<run_id>` |
| Redraw a run's PRISMA figure + `prisma_counts.json` from `runtime.db` (no LLM calls) | `uv run python scripts/regenerate_prisma.py --run <run-dir \| runtime.db \| wf-XXXX> [--dry-run]` |
| Re-run failed LLM extraction | `uv run python scripts/repair.py re-extract --run-dir runs/<run_id>` |
| Inject missing citations into manuscript | `uv run python scripts/repair.py inject-citations --workflow-id wf-XXXX` |
| Rebuild `tests/fixtures/replay` after schema change | `uv run python scripts/repair.py regen-replay-fixture --workflow-id wf-XXXX` |
| Hermes host maintenance | `./scripts/hermes.sh maintain` |
| Back up all reviews (`runs/`) to Google Drive now | `./scripts/backup.sh run` |
| Show backup destination / last backup | `./scripts/backup.sh status` |
| Repair backup folder modes so group members can read them | `./scripts/backup.sh repair-modes` |
| Schedule daily backups at 03:00 (PM2) | `pm2 start ecosystem.config.js --only litreview-backup && pm2 save` |
| Restore missing reviews from the Drive backup | `./scripts/backup.sh restore` (prints the rsync command) |
| Capture UX before/after dashboard screenshots | `python3 scripts/ux_screenshots.py <label>` (needs Playwright + running UI) |
| Screenshot the screening review gate as awaiting review | `python3 scripts/ux_screening_preview.py <label> [--workflow wf-0001]` |

## Entrypoints

Only these files are user-facing CLIs. Implementation lives in `scripts/lib/`.

| Script | Subcommands / modes | Purpose |
|--------|---------------------|---------|
| `scripts/ops_pm2.sh` | `restart`, `sync`, `help` | PM2 process control (`litreview-api`, `litreview-ui`, `litreview-tunnel`) |
| `scripts/check.sh` | `local`, `release` | Full test suites (ruff check, ruff format, pytest, frontend, replay) |
| `scripts/check.py` | `api`, `replay-fixture`, `replay-workflow`, `config-methodology`, `jev-eval` | Individual quality checks |
| `scripts/review.py` | `start`, `watch`, `info` (`info --costs` prints model/phase spend via `scripts/lib/diag_costs.py`) | Review workflow operator tools; `--costs` is offline and read-only |
| `scripts/repair.py` | `finalize`, `re-extract`, `inject-citations`, `regen-replay-fixture` | Fix old or broken runs |
| `scripts/regenerate_prisma.py` | `--run`, `--dry-run`, `--run-root` | Recompute PRISMA counts from `runtime.db`, redraw `fig_prisma_flow.png` and write `prisma_counts.json` beside it (also refreshes `submission/figures/` copy if present). `--dry-run` prints old (sidecar) vs new counts and writes nothing |
| `scripts/hermes.sh` | `maintain`, `link-skill`, `help` | Hermes operator setup (see staleness warning in script) |
| `scripts/backup.sh` | `run`, `status`, `restore`, `repair-modes`, `install`, `uninstall` | Copy `runs/` into Google Drive for desktop or `LITREVIEW_BACKUP_DIR`; SQLite `.backup` snapshots; never deletes. Copy uses `mkdir` + `cp` so the VPS unit can run with `RestrictSUIDSGID=yes`. `repair-modes` restores group-readable modes on a backup tree and must run outside that hardened unit. `install` uses launchd, which needs Full Disk Access for `/bin/bash`; prefer the PM2 `litreview-backup` job |
| `scripts/ux_screenshots.py` | `<label>`, `--base` | Developer UX harness: Playwright captures of Setup/Activity/Results/Data/Config/Cost (dark, light, mobile) into `tmp/ux-shots/<label>/`. Not a release gate. See `AGENTS.md` (UX screenshot harness). |
| `scripts/ux_screening_preview.py` | `<label>`, `--base`, `--workflow` | Developer UX harness: open the screening gate as `awaiting_review` without mutating the run (history/attach GET rewrite only). |
| `scripts/help.sh` | (no args) | Print this routing table in the terminal |

## Makefile targets

| Target | Alias | Runs |
|--------|-------|------|
| `check-local` | `local-ci` | `./scripts/check.sh local` |
| `check-release` | `release-check` | `./scripts/check.sh release` |
| `check-api` | `parity` | `scripts/check.py api` |
| `check-replay-fixture` | | `scripts/check.py replay-fixture` |
| `pm2-restart` | | `./scripts/ops_pm2.sh restart` |
| `deploy-prod` | | `./scripts/ops_pm2.sh restart --prod-ui` |
| `scripts-help` | | `./scripts/help.sh` |

## Naming conventions

Use lay-friendly names in new entrypoints:

- **check** — automated tests and quality gates (not `ci`)
- **repair** — fix existing runs or fixtures (not `maint` / maintenance)
- **review** — operator tools around running reviews
- **ops_pm2** — server/process operations

Subcommand names should describe the action (`api`, `replay-workflow`) not internal jargon (`parity`, `replay-validate`).

## Adding or changing scripts

1. Prefer a subcommand on an existing entrypoint over a new top-level script.
2. Put implementation in `scripts/lib/`; keep entrypoints thin.
3. Add argparse `--help` (Python) or `help` subcommand (shell).
4. Update this file and `scripts/help.sh`.
5. Update README utility table if entrypoints change.
6. Wire into `scripts/check.sh` / Makefile if it is a release gate.
7. Update `.pre-commit-config.yaml` if it should run on every commit.

## Related docs

- Verification gates: `docs/TASKS.md`
- API parity contract: `docs/API.md` Section 10.1
- PM2 reminder: `.cursor/rules/core/pm2-restart.mdc`
