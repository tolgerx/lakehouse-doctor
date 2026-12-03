---
name: lakehouse-lineage-and-dqc
description: Trace cross-file column-level lineage impact before schema changes, export interactive HTML lineage graphs, and generate DQC SQL assertions with lh-doctor.
---

# Lakehouse Lineage Impact & DQC Generation

Use this skill before altering/dropping any table column, when onboarding onto a multi-layer SQL repository, when root-causing downstream metric discrepancies, or when shipping new ETL tables to production.

## Safe Schema Change & Root-Cause Workflow

1. **Trace Downstream or Upstream Impact First**:
   ```bash
   # Downstream impact before altering/dropping a column:
   lh-doctor impact <project_dir> --column <table_name>.<column_name> --direction downstream
   # Upstream root-cause tracing for a downstream metric (tracks CREATE VIEW + DIRECT/DERIVED/FILTER edges):
   lh-doctor impact <project_dir> --column <table_name>.<column_name> --upstream
   ```
   Or via MCP: call `trace_impact(path="<project_dir>", column="<table>.<col>", direction="downstream" | "upstream")`.
   Review every affected ODS / DWD / DIM / DWS / ADS table, view (`is_view`), and transformation classification (`DIRECT`, `DERIVED`, `FILTER`) before making changes.

2. **Generate Visual Lineage Explorer / Mermaid**:
   ```bash
   lh-doctor lineage <project_dir> --format mermaid
   lh-doctor lineage <project_dir> --format html --output lineage.html
   ```

3. **Generate DQC Data Quality Assertions**:
   ```bash
   lh-doctor dqc <project_dir> --table <target_table> --date-var '${biz_date}'
   ```
   Or via MCP: call `generate_dqc(path="<project_dir>", table="<target_table>")`.
   Ship the generated freshness, key uniqueness, NOT NULL, and non-negative checks alongside the ETL task. Row-count reconciliation is generated for single-source full overwrites with matching key grain and partition mapping.
