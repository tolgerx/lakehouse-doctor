Perform a pre-merge impact check and generate DQC assertions for `$ARGUMENTS`:

1. If `$ARGUMENTS` is in `TABLE.COLUMN` format, run `lh-doctor impact . --column "$ARGUMENTS"`; otherwise run `lh-doctor impact . --table "$ARGUMENTS"` (or call `trace_impact` via MCP).
2. List every downstream affected layer (`DWD`, `DWS`, `ADS`) and column mapping path.
3. Run `lh-doctor dqc . --table <target_table>` (or call `generate_dqc`) to produce freshness, PK uniqueness, null-rate, non-negative, and lineage reconciliation SQL checks.
