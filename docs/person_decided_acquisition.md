# Read-Unknown acquisition decisions

From 0.5.77 an approved, revised post-preflight triage may carry
`person_decided_acquisition_request` in `project.repository_metadata.curated_selection`.
This is not a free-standing UI/MCP override. The campaign's question -> recorded person's answer ->
revision -> approved manifest path must first bind the exact kept member, relative input path,
Console type (DDA/SWATH/AIF), review-log entry, answerer and verbatim answer.

Interactive recomputes the request against the original decision-record directory and requires exact
equality with the frozen campaign selection. The request records a stable log prefix through that
revision, so unrelated subsequent answers do not invalidate it. Child selections carry only their
own members' decisions. Default B2 is unchanged: Unknown inputs without a decision remain excluded.

The rule `header_unknown_decided_by_person_2026_12_11` assigns basis `person_answer` only when the
header was read, explicitly gave Unknown and confirmed MS2. A typed header, missing MS2, unreadable
input, file outside the unit, unapproved triage, unsupported Console type or absent answer is refused.
Keys are paths relative to `input_directory`, case-insensitive, never basenames. Original headers stay
unchanged; the disposition and per-file record retain the decision and `acquisition_type`, and the
input lineage must match the exact kept archive member. One question code scopes the answer;
duplicate acquisition questions are refused. Polarity-split inputs retain the same evidence. The
CSV carries the decided Console type. Explicit AIF remains AIF; multi-energy capability/energy checks
still apply, recorded separately as `console_processing_basis`.

The campaign ACQ-1 gate checks the exact per-file and binding-disposition evidence and reports this
exception as WARN, never PASS. Development approval is not a runtime person answer. Synthetic tests
must never be copied into live review logs. No campaign, Catalog, raw data or Console pin is changed
by introducing this code.
