# MCP Tool Reference

## General interactive utilities

- `msdial_interactive_status`: report backend compatibility, application/API
  versions, capabilities, and compact job status.
- `msdial_interactive_launch`: start the local backend when it is not already
  running. Starting a process does not reload an already-running MCP server.
- `msdial_interactive_open`: open the local browser UI.
- `msdial_list_worksets`: list built-in and user-saved reusable scientific
  settings.
- `msdial_save_workset`: save reviewed answers and workflow overrides without
  input or output paths.
- `msdial_prepare_guided_analysis`: write the reviewed CSV, method, manifest,
  command, and reproduction bundle without launching MS-DIAL.
- `msdial_estimate_peak_height`: summarize a completed zero-threshold diagnostic
  and propose a stepped minimum peak height for review.
- `msdial_interactive_job`: retrieve one job's current status and optional full
  details.
- `msdial_cancel_job`: stop a queued or running run, peak-count diagnostic,
  anchor preview, or repository download. A stopped Console fails its job with exit code -4; a
  `timeout_seconds` or `idle_timeout_seconds` passed to the start tools fails it
  with -3. Stopping a wait does not stop the job; this does.
- `msdial_interactive_create_handoff`: create a data-mining handoff from one
  completed production job.

## Automatic RT correction anchors (MsdialWorkbench#845)

- `msdial_start_automatic_rt_anchor_preview`: run the guided plan's method with
  `Automatic RT correction preview only: True` (job kind `automatic_rt_preview`).
  The Console picks peaks on every file, chooses the anchors by the answers'
  anchor mode and library, writes its audit into a directory of its own
  (`<output_root>/.msdial-diagnostics/<job id>`, or the unit's `diagnostics`
  directory) and stops: nothing is aligned and nothing is written beside the raw
  data. `confirmed=false` (the default) returns the plan only; it starts a
  Console, so a campaign approval must cover boundary 4 to stand in for
  `confirmed=true`. It is refused, naming what is missing (the plan's own
  blockers included), without a complete LC-MS plan with
  `execute_automatic_rt_correction: true`. It is the only way to preview:
  `automatic_rt_correction_preview_only` is not an answer, and a guided plan
  given it is refused rather than run as production. The output root must be an
  ASCII path: the approved library is written there, and the LC-MS Console reads
  `method.txt` as ASCII.
- `msdial_automatic_rt_anchor_review`: read a completed preview by `job_id` or
  `preview_directory`. Every anchor comes once under a key such as
  `Automatic-3` or `User-1`, with its source, name, library RT, reference-file
  RT, m/z, observed m/z, peak height, status, detection note and outlier flag;
  a Hybrid preview also returns the exclusions (the library's False rows) it
  applied. Show every anchor to the user. The audit of a preview is never
  evidence of a correction (`method_audit.status: preview_only`). Each anchor
  also carries `flags`, also among the warnings, to read to the user before they
  decide: an automatic anchor rejected by the outlier test in every other file
  it was matched in (`rejected_in_every_other_file`) or used only in the
  reference file (`used_only_in_reference`), likely noise that can move the
  production run's reference to another file; an anchor missing in the
  reference (`missing_in_reference`) or a `Duplicate` there
  (`duplicate_in_reference`); and one within two MS1 scans of another
  (`same_scan_as`), which the Console counts as one. The reference is chosen
  again in the production run, never pinned to the preview's.
- `msdial_approve_automatic_rt_anchors`: from the user's explicit `accepted`
  and `rejected` lists (every key once), write the production anchor library.
  `confirmed=false` writes nothing and returns the rows; `confirmed=true` with
  `confirmed_by` naming the person writes
  `automatic_rt_anchors_approved_<timestamp>.txt` into the output root and
  `<library>.approval.json` beside it: who, when, the preview job, the SHA-256
  of each preview audit file, and the library's SHA-256. What it writes:
  - an accepted automatic anchor: a True row at the reference file's RT and m/z,
    RT tolerance = `automatic_rt_correction_match_rt_tolerance`, m/z tolerance =
    `alignment_ms1_tolerance`, minimum height 0;
  - a rejected automatic anchor: a False row at the same values (UserOnly ignores
    it; in Hybrid it keeps that candidate out of the automatic selection);
  - an accepted user anchor: its own library row, unchanged;
  - a rejected user anchor: its row as a False row, never deleted; the library's
    existing False rows are kept.
  The result's `production_anchor_mode` is `UserOnly`, the default for the
  production run, unless the distinct anchors detected in the preview's
  reference file (`distinct_reference_anchors`; an accepted anchor missing or a
  `Duplicate` there, or within two MS1 scans of one already counted, does not
  count, and `not_counted_in_reference` says why) are fewer than
  `automatic_rt_correction_minimum_anchors`: then `user_only_allowed` is false,
  `production_anchor_mode` is empty, the `message` (dry run included) says
  "UserOnly is refused ... Choose Hybrid explicitly", and the user decides
  whether to run `Hybrid`. Pass the chosen mode explicitly: a library with the
  mode unset or `Automatic` is refused. The approval is the user's decision,
  never the agent's. Refused: a `job_id` and a `preview_directory` naming two
  different previews; a preview that did not complete (its partial audit has no
  reference file, or `Not corrected:` notes); a preview whose method-key
  evidence does not show it ran with its settings; a non-ASCII output root.
  The result and the approval record also carry `preview_reference_file`
  (`file_id`, `name`, `selection`): the file whose RTs the accepted automatic
  anchors carry. After a production run with the approved library, the job's
  `automatic_rt_reference_check` and the review's `reference_check` compare
  the run's reference file with it. The status is `matches`, `differs` or
  `unknown`. A difference is a warning in the job, the review and the
  publication report, and never a refusal. Without the audit's
  `Reference selection` column, the Console may predate the library-RT
  reference rule (MsdialWorkbench#876), which prefers the file closest to the
  library's RTs. That rule brings back the preview's reference only when every
  True row was written from the preview and that file detects as many anchors
  as any other; a hand-written row, or an approved anchor the preview flagged,
  can move it. Tell the user which file each run used.

## Guided answers

Common keys:

```json
{
  "project_type": "lcms",
  "ion_mode": "Negative",
  "target_omics": "Lipidomics",
  "parameter_strategy": "auto_peak_range",
  "target_peak_count_min": 3000,
  "target_peak_count_max": 6000,
  "smoothing_method": "TimeBasedLinearWeightedMovingAverage",
  "acquisition_type": "DDA",
  "execute_rt_correction": false,
  "execute_automatic_rt_correction": true,
  "automatic_rt_correction_reference_file_id": -1,
  "automatic_rt_correction_minimum_anchors": 3,
  "automatic_rt_correction_maximum_anchors": 12,
  "automatic_rt_correction_minimum_sample_coverage": 0.5,
  "rt_correction_anchor_path": "D:/anchors.txt",
  "rt_correction_peak_selection_mode": "HighestIntensity",
  "library_strategy": "official",
  "run_qa": true,
  "internal_standards": [],
  "generate_materials_methods": true,
  "alignment_light_mode": false,
  "console_path": "D:/path/to/MSDIALCUI.exe",
  "export_folder_path": "D:/analysis-output",
  "output_root": "D:/analysis-output"
}
```

`execute_rt_correction` and `execute_automatic_rt_correction` are mutually
exclusive. The former warps the data-point RT axis before peak detection using
reviewed user anchors. The latter selects anchors after peak detection and
annotation and applies a piecewise-linear map only during alignment. `-1`
selects the reference file automatically. The Console retains
`automatic_alignment_rt_correction_summary.tsv` and
`automatic_alignment_rt_correction_anchors.tsv` as audit evidence.

`automatic_rt_correction_maximum_anchors` is 12 when the answers switch the
correction on without it. To repeat an earlier run, give the number it used
(its `workflow-settings.json` has it): before 0.5.83 the start value was 6. A
parameter template or a workset that switches the correction on without a number
still means 6, as the Console does. The plan's `answers` show the number.

The anchor answers of MsdialWorkbench#845 are the automatic correction's own,
not the legacy `rt_correction_*` keys, and each is written to the method file
only when given:

- `automatic_rt_correction_anchor_mode`: `Automatic` (detected peaks, the
  Console default), `UserOnly` (only the library's True rows) or `Hybrid` (the
  True rows, with automatic anchors filling the RT bins they leave empty and the
  False rows excluding automatic candidates within their tolerances).
- `automatic_rt_correction_anchor_library_path`: the anchor library, read as
  strictly as the Console reads it: the header line
  `Name, RT(min), RT tol.(min), m/z, m/z tol., Minimum height, T/F` first, seven
  tab-separated columns, a decimal point, and True, False, T or F; UTF-8, or
  UTF-16/UTF-32 with a byte order mark. UserOnly needs at least the minimum
  anchor count of True rows (and, for an approved library, of distinct anchors
  detected in its preview's reference file), Hybrid at least one row; m/z, both
  tolerances must be positive and a True row's minimum height 0 or more. The
  path must be printable ASCII. It is written only for UserOnly and Hybrid, and
  a library given with the mode unset or `Automatic` is refused. A library
  approved from a preview carries its approval record beside it, which the run,
  its bundle and the Methods text pick up while the library's SHA-256 still
  matches.
- `automatic_rt_correction_anchor_peak_selection_mode`: `HighestIntensity`
  (Console default), `ClosestToReferenceRt` or `Weighted`, for the one peak taken
  in each library anchor's window.
- `automatic_rt_correction_anchor_peak_selection_rt_weight`: 0 to 1, written
  only for `Weighted`.

Any of them with a Console that predates #845 (before 5.5.261105) is refused.

`automatic_rt_correction_local_support_rt_window` (minutes, 0 or more) is the
window of the local anchor outlier test of MsdialWorkbench#826: each anchor is
judged against the median offsets of the other compounds matched in the file
within that window, co-eluting reference candidates (isotope peaks, adducts)
counting as one compound and the anchor's own compound left out, and falls
back to the run-wide test where fewer than three compounds are found. The
scale is floored at the MS1 cycle around the anchor. 0 keeps the run-wide test
only. It is written to the method file only when given; left
out, a Console with #826 uses its default of 1.5 min and an older Console is
never handed the key. Setting it with a Console that predates #826 is refused.
Interactive's defaults do not turn automatic RT correction on; a campaign
profile enables it with `execute_automatic_rt_correction`
and `automatic_rt_correction_maximum_anchors`. A public-repository reanalysis
that turns it on is refused with a Console that predates #826, also when the
window is left unset. The zero-threshold diagnostic
never runs it.

`console_path` accepts an absolute path to `MSDIALCUI.exe` or `MSDIALCUI.dll`.
Use `msdial_check_console_path` before asking the user to locate it manually, and
`msdial_set_console_path` to persist an accepted path. Unknown answer keys are
reported in `warnings` and `unknown_answer_keys`; they are never silently applied.

Use `msdial_check_official_console_releases` when release recency matters. For a
developer source tree, use `msdial_check_local_console_source` to fetch and
compare the current checkout with `origin/master` without changing the working
tree. Call `msdial_build_console_from_local_source` first with
`confirmed=false` to show the Git commit, dirty status, command, and output.
Call it again with `confirmed=true` only after explicit approval.

Use `parameter_strategy: "auto_peak_range"` for the 3,000-6,000 stepped
repository workflow, or `"target_peak_count"` with an exact
`target_peak_count`. Add `minimum_peak_height` after diagnostic review; zero is
a valid accepted result.

When `run_qa` is true, the planner enables `Height matrix export` and sets
`Export folder path` to `output_root` unless `export_folder_path` is supplied.
The production job records only files created or updated during that run.

For existing libraries:

```json
{
  "library_strategy": "existing",
  "libraries": {
    "msp_paths": ["D:/libraries/public.msp"],
    "text_paths": ["D:/libraries/standards.txt"],
    "lbm_path": "D:/libraries/lipids.lbm2"
  },
  "library_provenance": [
    {
      "path": "D:/libraries/public.msp",
      "version": "2026-08",
      "doi": "10.xxxx/example",
      "source": "https://example.org/library",
      "license": "CC BY 4.0"
    }
  ]
}
```

For the tiered LC-MS pipeline, provide exactly one MSP path and no text library; a
second `msp_paths` entry or any `text_paths` entry is a blocker, never silently
dropped. So is a `workflow_overrides` key that names or records a library
(`lbm_path`, `lbm_annotator`, `msp_path`, `msp_annotators`, `text_db_path`,
`text_annotators`, `library_provenance` or `annotation_pipeline_profile`): overrides
reach the run after the profile, so one would load a library the records do not name.
A `libraries` key the profile does not read is a blocker too: it reads `msp_paths` and
`lbm_path`, with `msp_version`, `msp_source`, `msp_doi`, `msp_license` and their `lbm_`
counterparts, so an LBM2 given under another key, such as `lbm_file_path`, cannot leave
the official LBM as the tier while the records name the given one. So is an answers key
the plan does not apply, which the other strategies only warn of (an `lbm_path` beside
`libraries` rather than in it, for one), and a `library_provenance` answer, which the
profile replaces with the provenance it measures from `libraries`.
The lipid-rule tier loads `libraries.lbm_path` when it is given, and the
official versioned LBM catalog entry only when it is not:

```json
{
  "library_strategy": "tiered_lipid_msp",
  "libraries": {
    "lbm_path": "D:/libraries/lab-lipids.lbm2",
    "lbm_version": "2026-10",
    "lbm_license": "institutional/private",
    "msp_paths": ["D:/libraries/private-neg-vs20.msp"],
    "msp_version": "VS20",
    "msp_source": "institutional library",
    "msp_license": "institutional/private"
  }
}
```

A given `lbm_path` must be a non-empty `.lbm2` file that reads through to its end; a
missing, empty, unreadable or other file is a blocker, because the Console skips an
LBM it cannot read without a word, and the planner records one it cannot read through
by `name` only, at any size. Every plan reads it through and hashes it, never taking
a digest cached for it, and the digest it reads replaces any cached for the file, so the
run manifest and the shared library identities name the content `library_provenance`
names. A relative path is made absolute against the backend's working
directory, where the planner checks and hashes it. It is written, absolute, to the
method file's `Lbm file path`, and `library_provenance` records it by
`name`, `size_bytes` and `sha256`, with `lbm_version`, `lbm_source`, `lbm_doi` and
`lbm_license` (default `institutional/private`) as given. The planner consults the
library catalog, and blocks on an official LBM that is not downloaded, only when no
`lbm_path` is given.

The generated cascade is:

| Tier | Annotator ID | Priority | Mode | MS/MS tol. | Weighted/simple/reverse | Matched peaks |
|---|---|---:|---|---:|---|---:|
| Lipid rules | LBM path | 3 | Lipidomics | LBM setting | LBM setting | LBM setting |
| MSP high | `msp_high_quality` | 2 | Metabolomics | 0.05 Da | 0.6 / 0.6 / 0.8 | >= 3 |
| MSP low candidate | `msp_low_quality` | 1 | Metabolomics | 0.25 Da | 0.5 / 0.5 / 0.5 | >= 1 |

A lower-priority MS/MS reference match outranks a higher-priority precursor-m/z-only
suggestion. If no tier yields an MS/MS match, MS-DIAL retains the highest-priority
suggestion. Both MSP rows set matched-peak percentage to 0 and disable RT scoring/filtering.
MS-DIAL loads the shared MSP once and evaluates both settings. The low tier is
an intentionally broad candidate search and requires downstream evidence review.

An optional fourth tier searches an in-silico MSP library (GLACIER in the public-repository
campaign): give exactly one `libraries.in_silico_msp_paths` entry, the run's own ion mode's
file, with `in_silico_msp_version`, `in_silico_msp_source`, `in_silico_msp_license` (default
`institutional/private`) and, for the negative-mode file only, `in_silico_msp_preprocessing:
["precursor_plus_1008_peak_removed"]`. The plan checks that step: it is a blocker on a
positive-mode run, and on a file in which any record still carries a peak at its precursor m/z
+ 1.008. A negative-mode run's file is checked for that peak also without the step, and is a
blocker while any record carries it; a negative-mode GLACIER file that carries no such peak
was changed before use, and is a blocker until the step is named. The in-silico row keeps no
retention time whatever `use_retention_time_for_annotation` answers for the acquired tiers.
A predicted MSP row given with `library_strategy: "annotators"` is checked for the peak on a
negative-mode run too, and is a blocker while any record carries it; that strategy records no
preprocessing step. The tier is labelled and cited as GLACIER only where the
file's name says `GLACIER`; any other in-silico library is labelled `In-silico MSP`. The
profile is then
`lipid-rule-msp-high-low-insilico-v1`:

| Tier | Annotator ID | Priority | Kind | MS/MS tol. | Weighted/simple/reverse | Matched peaks | Suggestions |
|---|---|---:|---|---:|---|---:|---|
| Lipid rules | LBM path | 4 | | LBM setting | LBM setting | LBM setting | |
| MSP high | `msp_high_quality` | 3 | acquired | 0.05 Da | 0.6 / 0.6 / 0.8 | >= 3 | |
| MSP low candidate | `msp_low_quality` | 2 | acquired | 0.25 Da | 0.5 / 0.5 / 0.5 | >= 1 | |
| In-silico MSP (GLACIER), or In-silico MSP | `msp_in_silico` | 1 | predicted | 0.05 Da | 0.5 / 0.5 / 0.5 | >= 3 | false |

Every MSP row is scored as Metabolomics, without RT, at MS1 0.01 Da. MS-DIAL reports an in-silico
match with the evidence source `InSilico`, never as a reference spectrum, and the row's
`suggestions: false` keeps it from naming a feature by precursor m/z alone. A plan with this
tier is blocked on a Console that does not read `library_kind` or has no per-annotator
`suggestions` switch. A second entry, a non-`.msp` file, the acquired MSP named again, a file
named for the other ion mode (`pos`/`neg` token), or an in-silico path under another
`library_strategy` is a blocker, and so is a predicted row scored as Lipidomics (its own
`target_omics`, or a blank one in a Lipidomics project), whose matches MS-DIAL would label
RuleBased. In a Lipidomics project, where the lipid RT check runs unless its mode is False, a
predicted row is also a blocker on a Console that has the check but not the per-annotator
`suggestions` switch: that Console's check predates rules 1.1, which leave in-silico matches out.

`target_omics_pin` fixes the project's target omics whatever `target_omics` the repository
metadata seeded; `target_omics_record` keeps the seed, the answer, the pin and the applied
value. `lipid_rt_check` (an object of `mode`, `operating_point`, `chromatography`,
`plausibility_profile`, `class_level_matches`, `minor_duplicates`, `secondary_only_features`,
each defaulting to the Console's Auto, HighPrecision, Auto, None, Corroborated, Allow,
Evaluate) writes all seven `Lipid RT check` keys to the method file; it is blocked on a Console
without the check. The run records the setting, the review list
(`<alignment>_lipidrt_review.tsv`, none meaning the check did not run or failed) by name and
sha256, and the Console's summary line with the rule version it states; the Materials and
Methods read the summary for a failed check and an unpassed reversed-phase gate. A parameter
template's `Lipid RT check` lines are read as the Console reads them (a blank value is skipped),
also for a workflow the web page posts.

For GC-MS RI analysis, add `gcms_retention_type: "RI"`, `gcms_ri_compound_type: "Alkanes"` or `"Fames"`, and an RI standard/dictionary path.

## Internal standards

LC-MS internal standards use objects such as:

```json
{
  "name": "FA 16:0",
  "adduct": "[M-H]-",
  "mz": 255.2330,
  "rt": 2.107,
  "mz_tolerance": 0.01,
  "rt_tolerance": 0.05
}
```

If no true internal standard is present, label any endogenous substitute as a pseudo internal standard in the report.

## Job-scoped post-processing

Pass the production `job_id` to:

- `msdial_interactive_wait_for_completion`
- `msdial_interactive_validate_mztab`
- `msdial_interactive_preview_mztab`
- `msdial_generate_lcms_qa`
- `msdial_generate_publication_report`
- `msdial_complete_guided_analysis`

Job-scoped QA also writes the QA figures into `<run directory>/qa_figures/` and
returns them by path (`qa_figures`: folder, `qa_report.html`, each figure's file
and title, skipped figures with their reasons). Show those paths; never write
plotting code for these figures.

Do not substitute `run_directory` for `job_id` in an automated workflow. A
directory can contain outputs from unrelated runs. Set `run_qa: false` on
`msdial_generate_publication_report` when Materials and Methods and supplementary
tables are needed without a QA matrix.

## Repository metadata

Repository identifiers accepted by `msdial_inspect_repository_metadata`:

- `metabolomics_workbench` with `ST...`
- `metabolights` with `MTBLS...`
- `mb_post` with `MPST...`

Its `workspace.fields` entries contain `name`, `non_missing`, `missing`,
`unique_count`, and `examples`. Its `workspace.rows` entries preserve
`sample_id`, `source_name`, `raw_file`, and the original `values` object.

Pass the complete workspace and an ordered field-name list to
`msdial_project_repository_classes`. Example:

```json
{
  "hierarchy": ["Genotype", "Region", "Sex"],
  "missing_value": "NA",
  "separator": "_"
}
```

The returned `application` reports `matched_count`, `unmatched`, and
`ambiguous`, and contains analysis-file rows with projected `class_id` values.
Use `msdial_save_repository_metadata` to persist the projected workspace and
those rows before preparing the production analysis.

For an accession-to-mzTab-M workflow, prefer the higher-level repository tools:

- `msdial_repository_batch_plan`: validate Catalog `handoff_path` values and
  expand mixed accessions into independent analysis-unit workspaces. Prefer
  `analysis_unit_handoff_paths` over inlining file/sample manifests. It never
  downloads or executes data. Pass the reviewed `analysis_purpose`; omission is
  reported as a pending decision. Its `download_plan` lists the distinct
  objects with the units that consume each, per-unit against distinct bytes,
  and a `run_order` that keeps units sharing an object together; with a
  campaign approval, `pre_claim=true` records a store claim for each covered
  unit so a shared object is kept until it has run.
- `curated_selection_path` (0.5.69) on the plan and download tools, and
  `curated_selection_paths` on the batch plan, hold a Catalog unit to its triage file
  (msdial-unit-triage.v1): its kept rows and added members only, declared by archive
  member path. A Both unit needs `curated_selection_child_key` (a list of entries in the
  batch plan plans both children). A rewritten handoff copy is tied to the triaged original by
  `original_handoff_sha256` with the bytes to compare it with (`original_handoff_path`,
  or the decision record's `catalog_handoff` input); `decision_record_path` names the
  record (else `<triage file stem>.record.json` beside the triage), whose archive listing
  gives `selection_sha256` (msdial-selection-canonical.v1) its crc32 and size.
  `workspace_unit_key` gives a reopened unit a folder of its own. A triage that does not
  hold returns its `curated_selection_*` code with `retryable: false`, before any download.
  0.5.88: a kept member whose size or CRC32 in the download is not the approved listing's, or
  whose `.wiff.scan` is not, refuses the unit at the lease (`curated_selection_content_mismatch`).
  The comparison deletes nothing. What it could not compare is in the extract stage's
  `kept_member_content`, with the reason.
  0.5.90: the triage's `added_members` (QCs, blanks, MS/MS runs no Catalog row names) run
  beside its kept rows, typed by role, in the run's one Class, or `Unattributed` beside a
  contrast. A `mixed` run whose kept files are all DDA or MS1 is declared DDA.
  0.5.70: a triage keeping no Catalog row runs on its `added_members` alone; one with
  `polarity_split` ({ion_mode, reason
  polarity_switching, parent_unit_id, sibling_ion_mode}) runs as `<unit_id>-pos` or
  `<unit_id>-neg`, reading the switching files' scans of its own polarity.
- `msdial_repository_cross_unit_check`: after every sibling unit's preflight, compare
  their Sample inputs and refuse a polarity contradiction, a set shared across
  chromatographies, a set mostly inside another at one polarity and chromatography,
  or an identical set (recorded as `cross_unit_attribution`). A refusal holds the
  unit through every recheck and a new lease until a check passes it over a group
  holding every unit it was refused against.
- `msdial_download_store_status`: read-only view of the accession download
  stores (`<workspace_root>\<repository>\<accession>\_dl`): each object and the
  units whose claims keep it, partial transfers, lock holders, unclaimed
  objects, and live claims of units whose raw data are already released.
- `msdial_list_remote_archive`: read-only listing of a remote zip archive's
  members (path, size, CRC32, compression) from its central directory alone,
  over HTTP Range requests, before anything is downloaded. It groups
  byte-identical files (same CRC32 and size), records the URL, each request,
  the bytes fetched, ETag, Last-Modified and the directory's SHA-256, and
  refuses a server without Range support (`range_not_supported`) or a listing
  beyond `max_bytes` (default 512 KiB) without reading more. A sign-in or
  landing page served instead is `not_an_archive_response` (an access problem;
  do not fall back to a full download), a listing past its 120 s deadline
  is `timeout`, and a redirect to anything but http or https is
  `unsupported_redirect` (not followed; a redirect's body is never read).
- `msdial_restore_project_for_viewing`: preview with `confirmed=false`, then,
  after the user approves, make a finalised campaign unit's MS-DIAL project
  openable for viewing: its retained containers are copied back to the paths
  the `.mddata` names and its loaded-library copy is linked from the
  library-copy store (`<workspace_root>\_library_copies`). A `viewing_restore`
  hold blocks sharing and raw deletion, and no Console or new production run
  starts on the unit (`viewing_restore_active`), until
  `msdial_undo_project_restore` (also preview first) takes it back. No new
  download lease or split is taken on the unit meanwhile. Ask the user to close
  MS-DIAL without saving before confirming the undo; a confirmed undo is refused
  while `MSDIAL.exe` runs. Nothing launches MS-DIAL.
- `msdial_repository_reanalysis_plan`: inspect metadata, eligibility, the
  default Class hierarchy, and internal-standard declarations without
  downloading raw data. Pass `analysis_unit_handoff_path` for Catalog-driven
  runs and `analysis_purpose` so later choices share one stated goal.
- `msdial_download_repository_raw`: preview with `confirmed=false`, then start a
  bounded download with `confirmed=true` after the user approves destination,
  accession, analysis unit, actual bundle size, size limit, and retention policy.
  Reuse the exact handoff path passed to the planner. Download remains blocked
  until both the Class proposal and `analysis_purpose` are present.
- `msdial_repository_raw_metadata_preflight`: run the local RawMetadataConsoleApp
  against every downloaded analysis input by default. A caller may request a cap,
  but capped coverage remains partial and cannot establish production readiness.
  Inputs are read 20 per process within per-format time limits; an unreadable
  input is recorded on its own. The reply carries `campaign_disposition`. A
  campaign unit that was split, has finished its run or has a run open is not
  read: `completed` is false and `preflight_held` says why.
- `msdial_check_raw_metadata_extractor` / `msdial_set_raw_metadata_extractor_path`:
  list the candidate extractors with their provenance and pin status, and save a
  verified one as the `raw_metadata_extractor_path` setting.
- `msdial_split_repository_unit`: preview and, after explicit confirmation,
  split a raw-preflight result whose acquisition mode is `Mixed`. Never execute
  the parent unit; preflight and approve each generated child independently.
- `msdial_switch_repository_unit_to_wiff`: preview and, after explicit
  confirmation (or under a campaign approval covering boundary 4), switch a DDA
  SCIEX unit or split part whose diagnostic or production run failed or timed
  out on its `.wiff2` to the same samples' `.wiff` beside them, each with its
  `.wiff.scan` (rule `wiff2_to_wiff_after_console_failure_2026_10_31`, once per
  unit, never for DIA, SWATH or AIF). Each `.wiff` header is read first with
  the raw-metadata extractor (`extractor_path`), and the switch is refused
  unless every header reads as one DDA sample in the unit's polarity. The
  switch is recorded in `encoding_fallback` (with `wiff_headers`); then prepare
  the unit, run its diagnostic and prepare its run again.
- `msdial_prepare_repository_reanalysis`: preview Class matching first, then
  write reviewed metadata and `analysis_files.csv` after confirmation. A unit
  whose run has finished is refused (`run_finished`) and nothing is written;
  `new_run=true` prepares a new production run instead, keeping the finished
  run's records under `superseded_runs` and writing into a new output directory
  (`preview.new_run`). A confirmed new run is committed in one manifest write
  only once its CSV is written. If it fails (`analysis_csv_failed`,
  `new_run_conflict` or an error), the finished run and its manifest are
  unchanged. Until the new run validates, neither raw cleanup nor discard
  deletes the unit's raw data. Its
  `preview.answer_seed` is passed unchanged to `msdial_guided_analysis_plan`.
  The seed points to the complete reviewed metadata JSON locally rather than
  carrying every sample row through the model context.
- `msdial_repository_qa_evidence`: return internal-standard declarations for a
  desktop-agent draft. It does not claim that a name, adduct, m/z, or RT has
  been experimentally confirmed.
- `msdial_cleanup_repository_raw`: preview the exact deletion and retained
  artifacts first, then delete leased raw data only after mzTab-M validation,
  artifact inventory, and a separate explicit confirmation. A retention policy
  is not deletion approval. On a split parent's manifest it releases the raw
  tree its parts read, only once every part has ended. For a unit leased
  through the download store, show the preview's `download_store` too: a
  person's confirmation frees none of the bytes its tree links from the store
  (`tree_bytes_kept_by_store`), which only a collection under a campaign
  approval deletes.
- `msdial_discard_repository_raw`: preview, then on a separate explicit
  confirmation delete the raw data of a unit that produced no validated output
  (skipped, excluded, download or run failed). In a campaign only, a recorded
  approval covering boundary 5 stands in for the confirmation, and a failed
  unit's unvalidated mzTab-M is then kept as a failure artifact.

MS-DIAL accepts mzML, not mzXML or mzData. Files reported as
`requires_conversion` must be converted to mzML outside the run and entered
through a new reviewed manifest; do not relabel them as `converted`. In a
campaign only, an mzXML of a unit the campaign authorization covers is
converted by the download lease itself (its `convert` stage, recorded in
`input_conversions`); an mzData unit stays excluded there too.

`allow_partial_mapping=true` and raw-data cleanup are explicit user decisions;
do not infer either from the absence of an error.

## Worksets

Built-in IDs:

- `gcms-metabolomics`
- `lcms-positive-metabolomics`
- `lcms-negative-metabolomics`
- `lcms-positive-lipidomics`
- `lcms-negative-lipidomics`

User worksets retain scientific `answers`, including an accepted diagnostic threshold, and optional `workflow_overrides`. They intentionally omit `input_path` and `output_root`.

## Confirmation boundaries

These tools return a preview when `confirmed=false`:

- `msdial_interactive_restart`
- `msdial_download_official_library`
- `msdial_start_peak_count_diagnostic`
- `msdial_start_guided_analysis`
- `msdial_download_repository_raw`
- `msdial_prepare_repository_reanalysis`
- `msdial_split_repository_unit`
- `msdial_switch_repository_unit_to_wiff`
- `msdial_cleanup_repository_raw`
- `msdial_discard_repository_raw`

Do not set `confirmed=true` until the user approves the corresponding action in the current conversation.
