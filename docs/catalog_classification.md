# Repository plans read the Catalog

Set **Guided setup > Paths > Repository Catalog database**, then **Save paths**.
The schema-4 SQLite file is opened with `mode=ro`, `query_only=ON` and a read
transaction. No database migration, raw download or classification is performed.
`MSDIAL_REPOSITORY_CATALOG` in the backend environment overrides the saved path.
MCP clients can call `msdial_set_catalog_database_path` to save the setting.

Inspect an accession to list its current unit projections, sample counts,
classifications (value, state, deciding level, rule version, candidates and evidence)
and dispositions. Legacy parents without a current projection are not offered as
combined analyses. Download and run require an individual Catalog handoff via
`analysis_unit_handoff_path`, with the existing Class and execution approvals.

Unknown acquisition remains header-first. Contested fields, execution/review
dispositions, targeted or non-LC-MS/MS units refuse with reasons. An accession
absent from the Catalog must be classified there first. There is no text-heuristic
fallback in Interactive, including its legacy network metadata parsers.

A configured Catalog also checks handoffs at the MCP planning/download boundary:
superseded units, contested evidence and changed classifications cannot bypass the
new view by using an old handoff. No scope or approval is inherited by subunits.
Existing self-contained handoffs still work without a configured local Catalog;
their frozen classifications are not inferred again. Configure the Catalog to
require current projection checks.

After deploying a new pin, reconnect the MCP server to load the new code. Existing
campaigns stay pinned and are not restarted or upgraded by this change.

## Acceptance data caveat

The supplied schema-4 ST004501 snapshot has LC-MS / Positive units of 236 FullScan,
48 DDA and 36 DIA samples. Its chromatography is **contested**, not decided HILIC.
Interactive preserves that upstream conflict and its evidence rather than inventing
a HILIC decision. Correct and review the Catalog separately before execution.
