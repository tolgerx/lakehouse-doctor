Run a schema-aware static SQL audit using `lh-doctor` on `$ARGUMENTS` (default to `.` if empty):

1. Execute `lh-doctor audit $ARGUMENTS --format json --fail-on none` (or call `audit_sql` via MCP; pass `--dsn ... --explain` / `explain=true` if live read-only FE validation for `LE001` is requested).
2. Report the Audit Health Scorecard (`summary.scorecard`) and group `CRITICAL`, `WARNING`, and `INFO` findings by file and rule ID (`LH001`, `LH101`–`LH106`, `LH201`–`LH212`, `LE001`).
3. Propose or apply concrete fixes for all `CRITICAL` and `WARNING` issues (e.g., range predicates instead of `DATE_FORMAT(dt, ...)`, explicit `CAST` for mismatched join types, explicit column lists, Merge-on-Write properties, fixing unknown columns or positional `INSERT` mismatches). Use inline suppression comments (`-- lh-doctor: disable=LHxxx` or `-- noqa: LHxxx`) only when an intentional exception is required.
4. Re-run `lh-doctor audit` after editing to verify 0 remaining `CRITICAL` issues.
