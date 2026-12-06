# Lakehouse Doctor — Repository Guidelines

## North Star
- Aim to be a zero-cluster-first, low-false-positive SQL static auditor worthy of serving as a lakehouse CI gate.
- Accuracy and honesty beat feature breadth: when parsing, schema resolution, or template expansion is uncertain, surface `indeterminate` / `coverage.complete = false` instead of silently guessing or suppressing errors.

## Engineering & Verification
- Keep changes minimal and root-cause focused; prefer structural fixes over fragile one-off regex workarounds.
- Before committing any code change, run and pass:
  - `ruff check src tests`
  - `pytest -q`
- Add or update regression tests for every bug fix, parser change, or rule behavior change.
- Never claim checks, benchmarks, or behaviors that were not directly executed and observed.

## Collaboration & Git Autonomy
- Global collaboration workflows (such as `codex-collab`) govern delegation and review; do not duplicate them here.
- Stay strictly within this repository; do not touch sibling or temporary directories.
- After passing local verification, the lead agent may commit and push directly to `main` (never force-push `main` or commit with failing checks). Delegated implementers (e.g. `codex exec`) should only edit and run local tests, leaving commit/push/release to the lead agent after diff review.

## Release Workflow
- Version must stay in sync in two places: `pyproject.toml` and `src/lakehouse_doctor/__init__.py`.
- When cutting a release (strict order, never skip):
  1. Pass local `ruff check src tests`, `pytest -q`, and `python -m lakehouse_doctor.cli --version`.
  2. Commit and push to `origin/main`.
  3. Wait for GitHub Actions `ci.yml` on the pushed commit SHA to pass all jobs.
  4. Create GitHub Release `vX.Y.Z` targeting `main` (which triggers `publish-pypi.yml` OIDC publish & verify), confirm success, and run `git fetch --tags`.
