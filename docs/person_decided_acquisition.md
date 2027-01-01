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
An input converted from mzXML has a key beside the data root (`../converted/...`), and its member is the mzXML. Only
the recorded conversion ties the two (from 0.5.85): one source, under the data root, that is the approved member, in
a record that says `converted`, with the mzML at the source's own relative path. No completed conversion
(`person_acquisition_conversion_not_recorded`), two possible files (`person_acquisition_conversion_ambiguous`) or
another member or place (`person_acquisition_input_member_mismatch`) holds the unit; a similar name never does
instead. A split part has no conversion records of its own: its lineage rows, copied from its parent, say it.
A file that the repository serves by itself, converted or not, can lie at a shorter path than its member: the lease
writes `FILES/S1.mzXML` to `raw/data/S1.mzXML`. From 0.5.97 its member is the one kept member of no archive that the
lease writes to that place, where the declared name and the URL of the file's lineage row, as far as they are recorded,
give that member's full path. A record that names another file, or names none, holds the unit as before, and so does a
URL that differs in case from both the member and the declared name (two files of a repository can share one place on a
Windows disk).
Where the repository leaves untargeted unset (from 0.5.87), the person's DDA, SWATH or AIF counts as a header's type
would, if every header that was read shows MS1 and MS2, those of files that do not run too. The disposition then records
`untargeted_inferred_from_person_decided_acquisition`, with the numbers of person-decided and header-typed inputs and
the repository's acquisition in `untargeted_inference`. The repository's own acquisition
(`catalog_handoff.technical_settings`, not the triage's, which replaces it in the project) has to be unset, `Unknown`,
`DDA`, `DIA`, `AIF`, `SWATH` or `FullScan`; any other name, such as `PRM`, `MRM`, `SRM`, `SIM` or `Targeted`, leaves
the unit at `untargeted_unresolved`. So does a study whose title, description or unit attributes name a targeted method:
the word "targeted" (not "untargeted" or "non-targeted"), PRM, MRM, SRM (not the reference material SRM 1950) or SIM, or
their full names. The word counts whatever it stands beside, so a study of targeted drugs stays unresolved too; the
detail names the words found.
Keys are paths relative to `input_directory`, case-insensitive, never basenames. Original headers stay
unchanged; the disposition and per-file record retain the acquired type in `acquisition_type`, and the
input lineage must match the exact kept archive member. One question code scopes the answer;
duplicate acquisition questions are refused. Polarity-split inputs retain the same evidence. The
CSV carries the processing Console type. One distinct MS2 collision energy across run inputs keeps
the existing `single_ce_aif_as_swath_2026_10_07` rule: both header-typed and person-decided AIF run as
SWATH, with `Amplitude cut off: 0`. A person's acquisition remains AIF in the decision and its basis
remains `person_answer`; `console_processing_basis` is `aif_single_ce_as_swath`. Header co-members
keep their baseline mapping. More than one CE, including mixed single/multi-CE files, retains #825,
per-file CE sets and the unchanged `aif_ms2dec_amplitude_cutoff_v1` rule (default factor 0.5).
DDA/SWATH are not reclassified by CE count. The agent capability
`campaign_person_decided_acquisition` identifies code that applies these bound requests; a version
number alone is not proof of support.

The campaign ACQ-1 gate checks the exact per-file and binding-disposition evidence and reports this
exception as WARN, never PASS. Development approval is not a runtime person answer.
The gate also re-resolves the original triage/review log independently, bound to the run's frozen
triage hash. Unavailable original evidence is NOT_EVALUABLE and blocks execution; changed evidence
FAILs. A runner copy refers back to its original decision-record directory.
Synthetic tests must never be copied into live review logs. No campaign, Catalog, raw data or Console pin is changed
by introducing this code.
