Run a schema-aware static SQL audit using `lh-doctor` on `$ARGUMENTS` (default to `.` if empty):

1. Execute `lh-doctor audit $ARGUMENTS --format json --fail-on none` (or call the `audit_sql` MCP tool).
2. Summarize `CRITICAL`, `WARNING`, and `INFO` findings grouped by file and rule ID (`LH101`–`LH209`).
3. Propose or apply concrete fixes for all `CRITICAL` and `WARNING` issues (e.g., range predicates instead of `DATE_FORMAT(dt, ...)`, explicit `CAST` for mismatched join types, explicit column lists, Merge-on-Write properties).
4. Re-run `lh-doctor audit` after editing to verify 0 remaining `CRITICAL` issues.
