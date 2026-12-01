Perform a pre-merge impact check (downstream or `--upstream`) and generate DQC assertions for `$ARGUMENTS`:

1. If `$ARGUMENTS` is in `TABLE.COLUMN` format, run `lh-doctor impact . --column "$ARGUMENTS"` (add `--upstream` when tracing root sources of a downstream metric); otherwise run `lh-doctor impact . --table "$ARGUMENTS"` (or call `trace_impact` via MCP).
2. List every affected layer (`ODS`, `DWD`, `DIM`, `DWS`, `ADS`), marking views (`is_view`) and column edge semantics (`DIRECT`, `DERIVED`, `FILTER`).
3. Run `lh-doctor dqc . --table <target_table>` (or call `generate_dqc`) to produce freshness, PK uniqueness, null-rate, non-negative, and lineage reconciliation SQL checks.
