Run a schema-aware static SQL audit using `lh-doctor` on `$ARGUMENTS` (default to `.` if empty):

1. Execute `lh-doctor audit $ARGUMENTS --format json --fail-on none` (or call `audit_sql` via MCP; set `LH_DOCTOR_DSN` and pass `--explain` / `explain=true` if live read-only FE validation for `LE001` is requested).
2. Report the Audit Health Scorecard (`summary.scorecard`) and group `CRITICAL`, `WARNING`, and `INFO` findings by file and rule ID (`LH001`, `LH101`–`LH106`, `LH201`–`LH212`, `LE001`).
3. Verify each finding against the query's actual engine and intent first; apply concrete fixes for confirmed issues (e.g., range predicates instead of `DATE_FORMAT(dt, ...)`, explicit `CAST` for mismatched join types, explicit column lists, Merge-on-Write properties, fixing unknown columns or positional `INSERT` mismatches). When a construct is an intentional exception or engine-specific false positive, suppress it explicitly (`-- lh-doctor: disable=LHxxx` or `-- noqa: LHxxx`) instead of rewriting valid SQL.
4. Re-run `lh-doctor audit` after editing to verify remaining findings match expectations.
