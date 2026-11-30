---
name: lakehouse-lineage-and-dqc
description: Trace cross-file column-level lineage impact before schema changes, export interactive HTML lineage graphs, and generate DQC SQL assertions with lh-doctor.
---

# Lakehouse Lineage Impact & DQC Generation

Use this skill before altering/dropping any table column, when onboarding onto a multi-layer SQL repository, or when shipping new ETL tables to production.

## Safe Schema Change Workflow

1. **Trace Downstream Impact First**:
   ```bash
   lh-doctor impact <project_dir> --column <table_name>.<column_name> --direction downstream
   ```
   Or via MCP: call `trace_impact(path="<project_dir>", column="<table>.<col>", direction="downstream")`.
   Review every affected DWD / DWS / ADS table and column transformation before making changes.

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
   Ship the generated freshness (`COUNT(*) > 0`), PK uniqueness, NOT NULL, non-negative, and lineage reconciliation SQL checks alongside the ETL task.
