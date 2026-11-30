Analyze a Doris or StarRocks Query Profile file at `$ARGUMENTS`:

1. Run `lh-doctor profile "$ARGUMENTS" --format ai-json` (or call the `analyze_profile` MCP tool with `compact=true`).
2. Highlight the top bottleneck operators, instance time/row skew ratios, scan selectivity, and peak memory usage (`LP001`–`LP006`).
3. Provide concrete SQL rewrites, join hints (`/*+ [shuffle] */`), index additions, or bucket/colocate recommendations grounded in the extracted profile metrics.
