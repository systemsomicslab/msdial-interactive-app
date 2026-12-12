# Read-Unknown acquisition decisions

From 0.5.77 an approved, revised post-preflight triage may carry
`person_decided_acquisition_request` in `project.repository_metadata.curated_selection`.
This is not a free-standing UI/MCP override. The campaign's question -> recorded person's answer ->
revision -> approved manifest path must first bind the exact kept member, relative input path,
Console type (DDA/SWATH/AIF), review-log entry, answerer and verbatim answer.
The person makes one decision per unit: accept the complete displayed file/type mapping or reject it.
The answer command requires its exact question hash and `--accept-unit` (or `--reject-all-shown`), and
records `acquisition_acceptance` including the mapping SHA-256. Free text alone is not consent. A
ready revision must equal the accepted mapping exactly; partial acceptance needs a new question.
Newer acquisition answers for that unit supersede old consent. An old accepted reference cannot
override a later rejection; unrelated answers about other units do not invalidate the decision.

Interactive recomputes the request against the original decision-record directory and requires exact
equality with the frozen campaign selection. The request records a stable log prefix through that
revision, so unrelated subsequent answers do not invalidate it. Child selections carry only their
own members' decisions. Default B2 is unchanged: Unknown inputs without a decision remain excluded.

The rule `header_unknown_decided_by_person_2026_12_11` assigns basis `person_answer` only when the
header was read, explicitly gave Unknown and confirmed MS2. A typed header, missing MS2, unreadable
input, file outside the unit, unapproved triage, unsupported Console type or absent answer is refused.
Any refusal holds the whole unit for review/replanning, never silently removes one input and runs
the remaining sample set. MS2 proof is stored in the decision as `ms2_evidence`, not written back
into the raw-header `has_ms2` field. Mixed/polarity split children subset requests and admitted rows
while retaining original question, triage and log hashes.
Keys are paths relative to `input_directory`, case-insensitive, never basenames. Original headers stay
unchanged; the disposition and per-file record retain the decision and `acquisition_type`, and the
input lineage must match the exact kept archive member. One question code scopes the answer;
duplicate acquisition questions are refused. Polarity-split inputs retain the same evidence. The
CSV carries the decided Console type. All newly prepared AIF-acquired units run as AIF (author decision
2026-12-12, `aif_native_processing_2026_12_12`), single or mixed CE, for header and person-answer bases
alike. Historical single-CE AIF-to-SWATH records remain readable. DDA/SWATH are not reclassified by CE
count. Multi-energy capability/energy checks
still apply, recorded separately as `console_processing_basis`.

The campaign ACQ-1 gate checks the exact per-file and binding-disposition evidence and reports this
exception as WARN, never PASS. Development approval is not a runtime person answer.
The gate also re-resolves the original triage/review log independently, bound to the run's frozen
triage hash. Unavailable original evidence is NOT_EVALUABLE and blocks execution; changed evidence
FAILs. A runner copy refers back to its original decision-record directory.
Synthetic tests must never be copied into live review logs. No campaign, Catalog, raw data or Console pin is changed
by introducing this code.
