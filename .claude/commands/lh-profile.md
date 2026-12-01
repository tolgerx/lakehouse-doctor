Analyze a Doris or StarRocks Query Profile file (or compare before/after profiles) at `$ARGUMENTS`:

1. For single-profile diagnosis, run `lh-doctor profile "$ARGUMENTS" --format ai-json` (or call `analyze_profile` via MCP with `compact=true`). If a baseline and tuned pair is supplied, run `lh-doctor profile <before> --diff <after>` (or call `compare_profiles`).
2. Highlight the top bottleneck operators, instance time/row skew ratios, scan selectivity, memory/spill pressure, pipeline dependency stalls, inverted hash join build/probe sides, and low pre-aggregation reduction (`LP001`–`LP009`).
3. Provide concrete SQL rewrites, join hints (`/*+ [shuffle] */`, `LEADING`), index additions, or bucket/colocate recommendations grounded in the extracted profile metrics.
