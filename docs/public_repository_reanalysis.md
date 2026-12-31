# Public repository reanalysis

Since **0.5.75**, accession inspection and planning read the configured schema-4
Catalog, read-only. Configure its path in Guided setup > Paths or with
`msdial_set_catalog_database_path`. See [Catalog classification](catalog_classification.md).
The accession view lists units/subunits and their Catalog evidence; execute one
reviewed unit through `analysis_unit_handoff_path`, never an accession-wide guess.
The repository APIs described below are upstream metadata sources, not an
Interactive scientific-classification fallback. The old `select` pilot examples
are historical: current accession inspections carry `unit_selection_required`
and do not produce accession-wide automatically selected runs.

This experimental workflow prepares public untargeted LC-MS/MS DDA and
DIA/AIF/SWATH projects for
reproducible MS-DIAL reanalysis. The general Interactive application supports
additional workflows, but the current repository campaign is intentionally
narrow. It reads metadata from:

- Metabolomics Workbench (`metabolomics_workbench`)
- MetaboLights (`metabolights`)
- MB-POST (`mb_post`, `MPST...` accessions)
- MetaboBank (`metabobank`, `MTBKS...` accessions)

These are distinct repositories. MetaboBank metadata and original raw-data
references are read from the DDBJ Search API and its MAGE-TAB SDRF/file list.

The current scope excludes GC-MS, targeted SIM/MRM experiments, proteomics
projects, and LC-MS experiments whose acquisition cannot be resolved as DDA or
DIA/AIF/SWATH with product-ion spectra.
Ambiguous records are placed in `raw_metadata_required`; they are not silently
treated as eligible.

MS-DIAL reads mzML but does not support mzXML or mzData. Those legacy formats
are classified as `requires_conversion` and blocked before download. Convert
them to centroided mzML with a reviewed ProteoWizard `msconvert` workflow and
record the conversion in a new input manifest; changing the role label alone is
not sufficient.

The word a repository or the Catalog gives the file's role does not decide this
(0.5.93). An mzXML or mzData of role `raw` or `converted` is one of these
formats. Under any other word for a spectrum file (`converted_unsupported`,
`unknown`, `archive_unknown`, or one this version does not know) it is an input,
and `requires_conversion`, where a sample row names it; an mzXML also where a row
names another file of its stem and no readable one is listed. Otherwise, and
under a word that means no measurement (`auxiliary`, `sidecar`, `results`,
`documentation`, `raw_alternate`, a folder member), it is no input and excludes
nothing.

In a campaign, and only there, an mzXML is converted by Interactive itself. A
unit a campaign authorization covers (`campaign_authorization_path` on the plan
and download tools, recorded in the manifest's `campaign_authorizations`) is
judged with `EligibilityPolicy.convert_mzxml`: an mzXML (packed or not) only
plans a conversion (`project.conversion_plan`), and the download lease's
`convert` stage, after extraction and before input discovery, writes each of the
unit's mzXML as mzML under `raw\converted\<relative path>.mzML` with
`msdial_app.mzxml_conversion`, with every inference flag off but one: a scan
whose mzXML records no polarity is given the unit's declared ion mode, read from
its Catalog handoff (`project.repository_metadata.catalog_handoff.technical_settings.ion_mode`,
the field the gate's CONV-1 holds an imputation to), and only where that declares
exactly one polarity, Positive or Negative. `project.ion_mode` is never read for
it: the raw-header preflight rewrites it from headers that carry what was
imputed, and a split part's is its part's polarity, while the handoff a part
copies from its parent is the parent's declaration. Both, Unknown or no
declaration imputes nothing, and CONV-1 fails the spectra left without a
polarity. A file some of whose scans record the other polarity and some none
contradicts the declaration: the converter refuses the imputation (its record's
`refused_inference` is `polarity_imputation`), and, as the user decided on
2026-10-03, the lease excludes that file unconverted with reason
`polarity_contradicts_declaration` and the rest of the unit runs. The refusal
is not a conversion record: it is kept in `input_conversions`'
`polarity_contradictions` (the mzXML, the declared polarity and the converter's
record), counted in `counts.polarity_contradicts_declaration`, and the file is
listed as a failed conversion is (below), so the gate's INP-1 accounts for it
and CONV-1 has no conversion of it to hold. A file whose every scan records
the other polarity asks for no imputation: it is converted with the polarity it
records, and the raw-header preflight splits the unit by polarity. The
declaration and its field are recorded in
the options of every conversion record and of `input_conversions`, and in its
`polarity_declaration`; each imputation is an inference with its count
(`counts.imputed_polarity_spectra` sums them). A record made under another
declaration is not reused by a later lease. The converted mzML
are the unit's input candidates. A project with no `analysis_unit_id` converts
nothing. Each conversion is recorded in the manifest's `input_conversions` and
in `provenance\input-conversions.json`; each converted input has an
`input_lineage` row of kind `converted` whose `source.conversion` names the
mzXML it was read from (path, sha256, md5), the output's sha256, the converter
and the validation, and carries the mzXML's own row (`source_row`). A file whose
conversion fails is kept out with reason `conversion_failed` and the rest run:
the unit's `excluded_input_candidates`, `input_lineage.excluded` and analysis-CSV
record name it, and its `campaign_disposition` lists it in `excluded_inputs`,
as it lists an mzML excluded as `unsupported_mzml_encoding` or an mzXML as
`polarity_contradicts_declaration`, so the gate's INP-1 accounts for the
declared input. A unit left with no input is excluded with the reasons, and
its preflight skips it.

CID/HCD only (0.5.52, the user's rule of 2026-10-29). Every reference spectrum
the campaign annotates with is CID/HCD-derived, so a campaign lease also keeps
out, with reason `fragmentation_not_cid_hcd`, an input whose evidence names
another fragmentation method (EAD, OAD, ECD, ETD, EThcD, EID, UVPD, IRMPD and
the like): a whole token of its file name (`..._OAD_NEG_ddMS_10eV_...`), where
the unit's instrument could fragment so or none is recorded
(`fragmentation.METHOD_INSTRUMENTS`), an mzML's activation cvParams, or a
converted mzXML's `activationMethod`. An instrument's model name is no evidence.
Absence of evidence means run. No vendor reader reports the method (the SCIEX
Wiff2Reader writes CID for every spectrum), so the manifest's
`fragmentation_check` records, by format, where the method was read and where
it was not. A unit the rule leaves with no input is excluded by its campaign
disposition. Outside a campaign nothing is kept out for it. A full disk, or a file another process holds
(`EACCES`/`EPERM`, after the converter has waited for it), is not a failed
conversion: the lease stops at its `convert` stage (`download_failed`), keeping
the records written so far, and a retry converts the rest. A re-lease reuses a
conversion whose record still holds. Which mzXML are converted is the one
encoding rule's (0.5.36, the user's rule of 2026-10-09; "One encoding per
sample" below): an mzXML is the last of a sample's encodings, so where the unit's
candidates hold a vendor file or a decodable mzML of the same sample (one file
stem, whatever folders), that one is used and the mzXML is not converted; and
where a sample's first mzXML fails its conversion, its next one is converted. A
study archive's `POS/QC_01.mzML` is no encoding of `NEG/QC_01.mzXML` (two
polarities), and a shared archive's unpaired members are no candidates of the
unit. mzData, which nothing converts, excludes its unit in a campaign too.

A unit whose Catalog declared no analysis inputs admits a file by its listing,
by the file names its samples declare, or through an archive one sample names.
An archive member that carries a declared name only behind a prefix is admitted
too (0.5.25): Metabolomics Workbench ST001264 declares `BioRec1.raw` and its
study archive holds `021518_387057_CSHp_BioRec1.raw`. The member's name (or its
stem, for a name declared without an extension) must end in `_`, `-`, `.` or a
space and then the declared name, compared without case; exact matches are
decided first; and the pairing must be one to one, so `Youn_sa1.raw` never
takes `..._Youn_sa11.raw` and a name two members carry is given to neither. The
input's `input_lineage` row records `name_pairing` (`declared_raw_file`,
`member_name`, `paired_by` `prefixed_member_name`), and the analysis CSV finds
its sample row by it. A declared name no member carries leaves its sample row
in the CSV record's `samples_without_input`, and the rest run; the CSV record
then carries the warning `sample_rows_without_input` and `sample_row_coverage`.

A declared name still unpaired is then paired by its leading identifier
(0.5.25, the user's decision of 2026-10-06): Metabolomics Workbench ST001359
declares `VV_13_HEpG2_C1_pos.raw`, and its archive holds
`VV_13_HEpG2_C1_exp344_pos.raw`. The key is the stem split on `_`, `-`, `.` and
spaces, taken up to and including the first token that contains a digit,
compared without case (`vv_13`); a key of digits only gives none. The key must
be unique among the declared names and among the candidate members. Exact
matches come first, then prefixed ones, then these. No inferred pairing crosses
a polarity: a member whose path, or a declared name, carries `pos`, `neg`,
`positive` or `negative` as a token of its own that is not the unit's ion mode
(or the two disagree) is refused, and the refusal is recorded. A polarity token
beside a `control`, `ctrl`, `blank` or `qc` token in the file name is read as
part of a sample's name (`Neg_Ctrl_1.raw` is a negative control) and refuses
nothing. A folder's token always states its polarity (`QC_NEG/`, `Blank_POS/`,
as `NEG/`). In a file name it is still read as a polarity in two cases: where it is the
name's only polarity token and that side's names (declared, or members) name
their files by polarity elsewhere, as the Catalog's `20200715_004_QC-neg.mzML` is
beside its `_pos` and `_neg` files; and where the name has a polarity token of
its own elsewhere, which is then the one it states. Both polarities right after such
a token (`QC_Control_pos_neg_01.mzML`: one file measured with polarity switching)
are read together and refuse nothing (0.5.94), and the attribution coverage counts
the row in the positive unit and in the negative one; where such a token follows
them (`S1_neg_pos_ctrl.raw`) the second word is the control's, and the first the
file's polarity. A pair beside no such token (`S1_pos_neg_01.raw`) states both: the
coverage counts its row in either unit, and an inferred pairing takes it in neither. Each
inferred pairing is left on record: `name_pairing` on the lineage row
(`paired_by` `leading_identifier_token` and its `key`), `inferred_name_pairings`
and `refused_name_pairings` on the attribute stage, `input_name_pairings` and the
warning `input_names_paired_by_inference` in the run manifest and in every
campaign disposition (a split part's manifest carries them for its own inputs
and sample rows), the same warning on the CSV record, and the column
`raw_file_paired_by` (`exact`, `prefixed_member_name`,
`leading_identifier_token`) in the reviewed sample TSV.

Since 0.5.36, the files of one sample (one file stem, one polarity stated by
the path, whatever folders they lie in) are one candidate for both inferred
rules, not two: where a row declares `VV_13_HEpG2_C1_pos.mzML` and the archive
holds `VV_13_HEpG2_C1_exp344_pos.mzML` and its `.raw`, both are paired with the
row, and which of them runs is the one encoding rule's (below), never the
pairing's. Until 0.5.36 the twin made both refused (`leading_identifier_not_unique`,
`not_one_to_one`), so the sample's data ran as an unattributed member, in the
Class `Unattributed`. Two stems a declared name both claims are still two
samples, and neither is paired.

An archive member that no sample row pairs with, exactly, behind a prefix or by
its leading identifier, is still an input where the unit's download is its own
alone (0.5.31, the user's decision of 2026-10-07): the Catalog declared no inputs
for the unit, and its download scope is `unit_files` or every bundle URL has
`shared_unit_count` 1. Metabolomics Workbench ST001264 has 31 members and 31
sample rows, and only its three BioRec rows pair; its 28
`021518_387057_CSHp_Youn_saN.raw` members run as unattributed inputs. Each is
preflighted like any input, so its raw header decides its polarity and
acquisition. Its `input_lineage` row has `name_pairing`
`{"paired_by": "unattributed_member", "member_name": ...}`, its stem as
`sample_id`, and `sample_row` null. Its analysis-CSV row is a `Sample` of the
unit's abstention Class (`All`) where the Class is an abstention, and of the
Class `Unattributed` otherwise. The reviewed sample TSV gets a row per member with
`raw_file_paired_by` `unattributed_member`. The run manifest records
`unattributed_members` (`count`, `members`, `paths`, `rule`
`unit_scoped_archive_2026_10_07`, `scope`). `members` names each member by its
basename, as its lineage row's `member_name` does, and `paths` gives the same
members' '/'-separated paths relative to the unit's raw data root (its parent's
for a split part); each `left_out` entry has both `member_name` and `path`. The
warning
`unattributed_members_included` is in its warnings, the attribute stage's, every
campaign disposition's and the CSV record's (a split part carries the record and
the warning for its own members only). A shared archive (`shared_unit_count`
above 1 for any bundle URL) takes none: `unattributed_members` then says
`applied` false with its `reason` (`shared_archive`, or
`download_scope_not_unit_scoped` where the scope says nothing) and lists the
members as `left_out`. Left out on record too: a member whose path names the
other polarity by a token of its own (`polarity_token_contradicts_ion_mode`).
A unit whose Catalog declared its inputs takes none: its inputs are the declared
ones. Since 0.5.36 it records the archive members no declaration names:
`unattributed_members` says `applied` false, `reason` `catalog_declared_inputs`,
and lists each such member in `left_out` with `reason`
`not_named_by_the_catalog_declaration` (only analysable members that reached
nothing of the lease: no input, excluded candidate or conversion source). Such a
member is not run, even where it is a readable encoding of a declared mzML that
cannot be decoded: the declaration names the sample's file, and members it does
not name stay out (the second round's answer 3, kept by the rule below).

Since 0.5.36 (the user's decision of 2026-10-08, second round, answer 3):

- An unpaired mzXML member is converted to mzML in a campaign's lease, like any
  other mzXML input (the rule of 2026-09-30 converts mzXML-only data), and the
  mzML is the unattributed input. Its lineage row is `kind` `converted` with the
  conversion as its source, and its `name_pairing.member_name` is the mzXML's
  basename, so `members` and `paths` name the mzXML; `unattributed_members.converted`
  lists the members converted. Outside a campaign nothing converts, and it stays
  left out as `requires_conversion`.
- `count`, `members` and `paths` list every lineage row (in `rows` and in
  `excluded`) whose `name_pairing` says `unattributed_member`, once per path.
  This is the count the gate's PAIR-1 compares. A member the lease excluded
  after admitting it (an mzXML whose conversion failed or whose scans
  contradict the declared polarity, an mzML it cannot decode) is counted too,
  and is listed in `unattributed_members.excluded` (`member_name`, `path`,
  `reason`). The warning is recorded wherever the lineage holds such a row. A
  split part lists its own members the same way, a converted one by its mzXML
  and in `converted`.

Agent-driven reanalysis also requires a user-reviewed `analysis_purpose` before
download. That purpose anchors Class/contrast selection, annotation strategy,
QA, and requested outputs; it is retained with repository provenance.

## One encoding per sample (0.5.36, the user's rule of 2026-10-09)

A sample's data may arrive more than once: `S1.raw`, `S1.mzML` and `S1.mzXML`,
or one file in two folders. The user settled every such case with one rule ("A:
この一つのルールで統一"), which supersedes the earlier case-by-case answers (the
readable twin of an undecodable mzML, the encoding order between archive
members, an admitted encoding beside an unpaired one, copies nearest the data
root):

1. Of the readable files of the sample, exactly one is used: the highest in the
   order vendor format (a folder or a container) -> mzML -> mzXML. An mzXML is
   converted to mzML in a campaign; outside a campaign it is no input.
2. A tie (the same rank: one format in two folders, or two vendor formats) goes
   to the first by path name: the path relative to the data root,
   `/`-separated, compared without case (`RAW/S1.raw` before `S1.raw`, `S1.d`
   before `S1.raw`).
3. Where the chosen one cannot be read or decoded (an mzML whose arrays
   RawDataHandler cannot decode, a vendor file whose header the raw-metadata
   extractor cannot read, a listed vendor folder that did not arrive whole), or
   its conversion fails, the next in order is taken.
4. The file used is that sample's own input, paired to its sample row and in its
   Class, whatever encoding the row names.
5. Every file not used is recorded with its reason, naming the file used.

`msdial_app.encoding_rule.choose_encoding` is the rule, and the lease asks it
once per sample (`_encoding_groups`, `_choose_encodings`). One sample's
candidates are the files a sample row pairs with (exactly, by its stem, a prefix
or a leading identifier) and every other candidate of the unit of the same file
stem, or, for candidates no row pairs with, those of one stem. Two things keep
files apart: two polarities that paths state by tokens (`POS/S1.raw` and
`NEG/S1.raw` are two acquisitions, and a unit of both polarities is split by
them later), and two sample rows (rows naming `S1.raw` and `S1.mzML` each keep
their own; an unattributed member of that stem is left out on record as
`stem_of_several_sample_rows`). One row that names both (`S1.raw; S1.mzML`) is
one sample, and the rule chooses between them (0.5.91). A path that states no polarity is one sample's
with a path that states the unit's own (`POS/S1.raw` and `S1.raw` in a positive
unit). One row's files are one sample's whatever their stems: a file of the stem
of the name the row gives, in any encoding, and one a prefix or a leading
identifier pairs with the row (`021518_387057_CSHp_S7.mzML` for a row naming
`S7.mzML`, beside `S7.raw`: the `.raw` runs as the row's sample, and the prefixed
mzML is unused). A name a member carries exactly keeps a prefix from pairing
another member with the row only where that member is of the same encoding rank;
one of another rank is the sample's other encoding. A leading identifier is
never paired beside a member that carries the row's name exactly, in any
encoding, and only where it matches uniquely on both sides, the row's own files
counting: the rule does not say whether a file that shares only a leading
identifier is the row's sample, so the token rule keeps its words. Beside a row
naming `VV_13_HEpG2_C1_pos.raw` that is there, `VV_13_HEpG2_C1_rep2_pos.mzML` is
an unattributed input (unit-scoped archive) or left out on record (shared
archive), and the row's `.raw` runs. Where the row's name is not there, a member
of its own stem (`VV_13_HEpG2_C1_pos.mzML`) is paired by the key and runs, and
`VV_13_HEpG2_C1_exp344_pos.raw` beside it is refused as
`leading_identifier_not_unique`.

The candidates are what the unit admits by itself, the members of its own
archive no row pairs with, and every other file found of an admitted file's stem
or, for a file a prefix or a leading identifier pairs, of its row's stem
(`_stem_mates`): a shared archive's `S1.raw` beside the `S1.mzML` a row names is
that sample's encoding, and the rule reaches it. A shared archive's members of
no admitted file's stem stay out (excluded on record, as before). A unit whose
Catalog declared its inputs is matched by path; the rule chooses among the
declared inputs of one sample row and one stem (`_declared_candidates`), so a
declaration listing one sample's file in two folders runs the first by path,
while declared inputs of two rows stay two samples.

The folders inside one declared per-sample archive are copies (0.5.40, the
user's decision of 2026-10-15). A declared input that is itself an archive
(MB-POST's per-sample zips inside a project tar) is one sample, and the rule
chooses among what it held, copies in its other folders included. A file of the
used one's stem is that acquisition's copy or other encoding wherever it lies in
the archive: beside it (`S1/S1.cdf` beside `S1/S1.mzML`, or `S1/S1.wiff` beside
`S1/S1.d`) or in another folder (`S1/A/S1.mzML` beside `S1/B/S1.mzML`,
`S1/RAW/S1.d` beside `S1/mzML/S1.mzML`, `S1/run_a/data.mzML` beside
`S1/run_b/data.mzML`, and, in a positive unit, `S1/POS/S1.mzML` beside
`S1/S1.mzML`). The rule uses one (by rank, then the first by path) and records
the others; the copies left in other folders are named where the nesting is
recorded (below) and warned of. In 0.5.39 such a file made the lease refuse the
unit as that declared input found more than once, because the folders might have
been the sample's runs; that was a stop until the user decided, and the user
decided that one copy is enough. Still refused as one declared input found more
than once: two polarities' folders (`S1/NEG/S1.mzML` beside `S1/POS/S1.mzML`, two
acquisitions by the rule itself; and `S1/POS/S1.mzML` beside `S1/S1.mzML` in a
negative unit), and two stems (`run_1.mzML` beside `run_2.mzML`, two runs), in
one folder or in two. Also still refused: a pair whose folders differ by one
that may state a polarity by a mark the rule does not read (`S1/Posi/` and
`S1/Nega/`, `S1/ESI+/` and `S1/ESI-/`, `S1/ESIpos/` and `S1/ESIneg/`, `S1/P/` and
`S1/N/`, `S1/(+)/` and `S1/(-)/`, and `S1/Posi/S1.mzML` beside `S1/S1.mzML`), in a
unit of either polarity. The rule reads a polarity only from a `pos`,
`positive`, `neg` or `negative` token, and such a mark is not read as one; but
taking the two files as copies would let a positive unit run the `Nega/` file,
first by path, under its positive declaration (review of 0.5.40), so the lease
stops for a person to look, as 0.5.39 did. Folders whose names bear no such
mark (`A/` and `B/`, `RAW/` and `mzML/`, a desktop's `S1 - Copy/`) are copies.

A re-encoding MS-DIAL opens that no instrument writes (`.cdf`, `.abf`, `.ibf`)
is in none of the rule's ranks; it ranks after every vendor format and before
mzML, where it stood before the rule, so it never wins a tie against a `.raw` or
`.d`.

At the lease, readable means what the lease can establish: an mzML is scanned
(`mzml_encoding`), an mzXML is converted, a listed vendor folder is checked whole,
and a vendor file's header is read with the configured raw-metadata extractor (in
a campaign, only a verified, pinned one) where the rule reaches it for a sample
that has another candidate. Without an extractor a vendor file is taken as
readable; a preflight that then cannot read it warns
`encoding_fallback_not_taken`, naming the next encoding. A sample none of whose
files can be used, one of which was refused only for its header, still uses that
vendor file, and the preflight decides it as it decides a sample's only file;
its other files keep the reasons they could not be used for (`undecodable`,
`conversion_failed`, `requires_conversion`), so the preflight never reads one as
a fallback not taken. Readability is asked in the rule's order and only until one file is readable, so
an mzXML is converted only where nothing before it can be read.

The record:

- `manifest.encoding_choices` lists every sample the rule chose for among more
  than one candidate: `{rule: one_encoding_per_sample_2026_10_09, used,
  unused: [{path, reason}]}`, paths relative to the data root. `used` is null
  where no candidate could be read; those candidates keep the exclusions the
  lease always recorded (`unsupported_mzml_encoding`, `conversion_failed`).
- The reasons: `lower_in_encoding_order`, `tie_lexicographic`, `undecodable`,
  `conversion_failed` (or the convert stage's
  `polarity_contradicts_declaration`), `requires_conversion` for an mzXML
  outside a campaign, `incomplete_container`, `raw_header_unreadable` and
  `raw_header_unsupported_format`.
- The lineage row of each input used carries the same choice as
  `encoding_choice`, with `stands_for` (the absolute path of the file its row
  pairs with) where the row names another file of the sample; it takes that
  file's sample, declared names and inferred pairing, and `lineage_stands_for`
  reads it, so the analysis-CSV builder and a split find the same row. A split
  part carries its own samples' choices.
- Where a rule paired the row with that file, the input's `name_pairing` is that
  pairing as it was made (`member_name` is the member paired, not the input), and
  `input_name_pairings.paired` lists it by that member with `encoding_used`, the
  file the rule used for its sample: `021518_387057_CSHp_S7.mzML` paired with
  `S7.mzML`, `encoding_used` `S7.raw`. The analysis-CSV record's
  `inferred_name_pairings` lists the input that runs (`input` `S7.raw`) with the
  same `member_name` and `encoding_used`. The input is never recorded as paired by
  a rule that did not pair it.
- A file left unused is no input and no excluded candidate, and a declared input
  left unused is not missing from the analysis CSV. The attribute stage counts
  `encoding_choices` and `unused_encodings` (and `vendor_headers_read`,
  `vendor_headers_unreadable` where the lease read headers); the convert stage's
  `not_converted_readable_encoding` counts the mzXML a readable encoding was used
  before.
- A declared per-sample archive whose copies in other folders the rule left
  unused (0.5.40) says so in its `manifest.declared_archive_inputs` entry:
  `copies_unused` (their paths under the data root, each with its reason in
  `encoding_choices`) and `copy_rule`
  `per_sample_archive_folders_are_copies_2026_10_15`. The manifest's and the
  attribute stage's warnings carry `declared_archive_copies_unused` (the stage
  also counts `declared_archive_copies_unused`), and `archive_warnings` has one
  entry per such archive (`kind` `declared_archive_copies_unused`) whose message
  names the archive, the copy used and the copies left. The preflight's
  `campaign_disposition` carries the warning with a detail line naming them, and
  the analysis-CSV record carries it with `declared_archive_copies` (`declared_path`,
  `used`, `copies_unused`, `copy_rule`). A split part carries the record and the
  warning only where its inputs include such an archive's. Only where a copy was
  left, so every other lease records what it always did.

## Workspace and retention policy

On Windows, the default workspace is `D:\MSDIAL_Public_Reanalysis`. Each
accession receives separate `raw`, `output`, and `provenance` directories.
Downloaded raw data are a temporary lease:

1. Repository metadata are inspected before download.
2. Declared and transferred bytes are bounded.
3. Repository checksums are verified when available.
4. TAR and ZIP archives are checked for path traversal, links, and excessive
   extracted size.
5. Raw headers are inspected when a compatible metadata reader is available.
6. Cleanup remains locked until at least one retained mzTab-M file passes
   validation.
7. Raw data can then be deleted while provenance and analysis artifacts remain.

The retained set includes repository and publication metadata, reviewed
sample metadata, `analysis_files.csv`, parameter/method files, mzTab-M,
`mdpeak`, `mdscan`, `mdmsp`, and `mdalign`. GUI project artifacts such as
`dcl`, `arf`, and `arf2` in the output are also collected into
`msdial-project-artifacts.zip`. The manifest stores SHA-256 and byte size for
each retained artifact. Original project files are not removed by this archive
step.

MS-DIAL writes its per-file (`<file>_<time>.dcl`, `.pai2`, `_tags.xml`) and
alignment (`AlignResult-<time>.*`) containers beside the raw files it reads.
For a unit a campaign approval has been recorded for (its manifest's
`campaign_authorizations`, or those of the unit it was split from), after the
run and before validation, the finalised run's set moves to
`output\msdial-intermediates\` with its path under the raw directory kept, and
is retained file by file; the job that moved it is in the record. Sets left by
earlier attempts are recorded as superseded and go with the raw data.
`<project>_Loaded.msp2.dbs`, MS-DIAL's copy of every library the run loaded
(with the private VS21 pair, a 0.28 or 0.86 GB copy of the private library),
goes into the library-copy store, `<workspace_root>\_library_copies`, which
keeps one copy per content and is never shared. A copy is found by a key over
its zip entries (names, CRC-32 and sizes) and is removed from the output only
once the store holds one proven equal: the same bytes but for the zip
timestamps, re-read from the stored object, or entries that decompress to the
same content, and only as the file whose identity was read: a file MS-DIAL's
save put at its path in between is left there. An object that cannot be read
at the moment (MS-DIAL loading it through a restore's link) is never taken for
a damaged one. The unit records the object under
`console_run_finalisation.loaded_library_copy` (until 0.5.37 the copy was
deleted and recorded under `loaded_library_copies_deleted`). A copy the store
cannot take stays in the output under the `loaded_library_copy` sharing hold,
and the hold's retry stores it; a held copy gone by the time of the retry is
looked up in the store's own records, and one they do not name keeps the hold
for a person. One that left the output and whose install
stopped before its record was written is recorded as `pending_repair`, and
`python -m msdial_app.library_copy_store status --repair` completes it. Any
other run, including a trial unit whatever its retention policy, keeps its
containers beside its inputs and its library copy in its output, as before.

The saved project cannot be reopened as it stands: its `.mddata` names the
containers by their raw-directory paths and its loader reads the library copy
beside the project. `msdial_restore_project_for_viewing` (preview with
`confirmed=false`) copies each retained container back to the path the
`.mddata` names, creating the directories it needs whether the raw files are
present or released, and links the store object into the output under the
run's own `.dbs` name; it backs up the `.mdproject`, `.mddata` and
`_Loaded.msp2` under `<workspace_root>\_viewing\r-<restore id>`, whose
`restore.local.json` lists every path the restore made. While it stands, a
`viewing_restore` hold blocks sharing and raw deletion, no Console or new
production run starts on the unit (`viewing_restore_active`), and no new
download lease or split replaces the record its undo reads. The restore holds
the raw-deletion locks of the unit, and of the unit whose raw tree a split part
reads, until its copies are made, so no cleanup, discard or split-parent release
runs beside it. With the raw files released, MS-DIAL needs a GUI that opens a
project without them.
`msdial_undo_project_restore` removes exactly what the record lists, puts back
a project file MS-DIAL changed (keeping the changed one under
`_viewing\r-<restore id>\gui-saved\`), sends any library copy MS-DIAL's GUI
wrote through the store as the GUI's, never the run's, and reports, never
deletes, any other file that appeared. Until a directory the restore made holds
none of those files, the restore stays held; one holding only the copies of
another part's restore into the same released tree waits for that restore's
undo. Close MS-DIAL, without saving, before confirming the undo: it holds no
file open between saves, so the undo cannot see an open project, and a confirmed
undo is refused while `MSDIAL.exe` runs. It is refused too while a restore of
the unit is still making its copies. A unit finalised before 0.5.37 has no
stored object; `python -m msdial_app.library_copy_store seed` copies a verified
`.dbs` into the store, and `... attach <manifest> --object <id>` names the
object a unit's deleted copy stands for when its recorded libraries and
annotation settings are the object's.

MS-DIAL writes every stream it saves, the whole library copy included, to a
temporary file before moving it into place. Every Console Interactive starts
for a repository unit, the retention-time preview included, therefore gets TMP,
TEMP and TMPDIR pointed at `<workspace_root>\_tmp\<job id>`; what is left there
afterwards is listed in the run attempt (`console_temp`), a library copy goes
to the store and is named in the unit's `library_copy_records` (action
`console_temp`), and the rest is removed. This happens once, as the Console call
returns: a backend that stops while its Console runs leaves `_tmp\<job id>`
unsettled. A laboratory run keeps the TEMP its
user has.

What a repository unit shares carries no path from this machine: the mzTab-M's
`database[n]-uri` is `null` for a library without a DOI or https source and
the DOI otherwise, `ms_run[n]-location` is workspace-relative (`raw/...`), and
the publication report, tables and workflow bundle name libraries by file name
and SHA-256 and declare `shared_path_policy`. The original locations are kept
only in `provenance\mztab-redaction.local.json`.

A file another process holds open cannot be replaced or deleted on Windows,
and a container's path below the output can pass MAX_PATH (moves use
extended-length paths). Each step is retried for up to a minute. What still
fails is recorded in the unit manifest's `finalisation_holds`: an mzTab-M that
could not be redacted, or a library copy that could not be deleted, holds
sharing, and the publication report refuses the unit; a container that could
not be moved holds the raw deletion, and the raw cleanup and discard refuse it,
a split parent's included. Each of those steps retries what is held first.

This order makes disk cleanup routine without allowing an incomplete or failed
analysis to erase its only input copy.

### The accession download store

A campaign's lease, and any other only when the `store_mode` setting is
`always` (the default, `campaign`, keeps every other lease as it was), fetches
through the accession download store,
`<workspace_root>\<repository>\<accession>\_dl`. Each object is fetched once for
every unit of the accession that lists it, under one claim per unit, with the
download's idle timeouts and retries, and its published MD5 compared before
anything else reads it; each archive is extracted there once. The unit's own
`raw\data` is then a tree of hardlinks to the store's files, placed where the
per-unit lease put them (a bundle at the data root, a per-sample container in
its listed directory, nothing overwritten); a link that fails is a copy. Once
the lease knows the unit's inputs, members and sidecars, the links to anything
else (the other polarity's samples in a shared study archive, say) are pruned.
What the SCIEX reader opens beside a kept `.wiff` or `.wiff2` stays with it
(`x.wiff2`'s `x.wiff.scan` and `x.timeseries.data`, any `x.wiff.<n>.scan`), by
the rule the analysis CSV's aliases carry them by. MS-DIAL's containers are
written beside the links, in the unit's tree, and never reach the store.

The manifest records `download_cache` (the store, each object, whether it was
fetched or reused, the claims), `raw_storage` (`materialization`: hardlink,
copy or mixed; the bytes linked from the store and those the unit holds itself;
what was pruned), and on each `downloads[]` entry `cache_object_path`,
`sha256_origin` (`fetched_by_this_unit` or `inherited_from_cache`) and
`declared_checksum_verified`. A per-file object's `path` is the unit's link; an
archive's is the store's object. A lease that waits for another lease's
transfer or extraction of the same object shows the job state
`waiting_for_shared_download`, and can still be cancelled.

The unit's cleanup, discard, or a split parent's release, once its tree is
gone, releases its claims (`download_store_release`); under the campaign
approval that covered the deletion, the store then deletes each released object
no live claim still holds, leaving its record as a tombstone. A batch
pre-claim (`msdial_repository_batch_plan` with `pre_claim=true`) keeps an
object for units that have not run yet, a split parent's claims stand for its
parts, a person's confirmation releases claims without deleting store objects,
and an approval that keeps raw data deletes nothing. A deletion's preview says
so: its `download_store` gives the bytes of the tree's links to the store's
files, which deleting the tree does not free (`tree_bytes_kept_by_store`), and
what a collection under an approval would delete with the release
(`bytes_collectable_after_release`, an archive's extraction tree included). A
store object is collected only under an approval that covers boundary 5 for
every unit that released it, so what a person's confirmation leaves - under
`store_mode` `always` outside a campaign, every object - stays in `_dl` until a
cleanup or discard is repeated under such an approval.

A cleanup, discard or split-parent release asked for again deletes nothing and
releases what is still unreleased, so one whose release failed or stopped is
finished by its repeat (`already_cleaned`, `already_discarded`,
`already_released`). `download_store_release` stays the record of the release
that last changed something - released a claim, or collected an object or a
partial transfer - with the repeats that changed nothing listed in its
`repeats` and a record it replaced in `earlier`. `_dl` and `_campaigns` are
never taken for units. `msdial_download_store_status` shows every store, read
only.

### Listing an archive before download

A study archive can hold several analysis units' files side by side, and a
unit must not run on the whole study's files. `msdial_list_remote_archive`
(in process, `msdial_app.remote_archive.list_remote_zip`) lists a remote zip's
members from its central directory alone: a suffix range for the end records,
then the directory itself, each request after the first conditional on the
first answer's ETag or Last-Modified. ST002798_rawdata.zip (8.49 GB, ZIP64,
245 entries) lists in two requests and 30,164 bytes. The listing gives each
member's path, size, compressed size, CRC32, compression and timestamp, and
`identical_content_groups` names files filed under two paths with one CRC32
and size; such a pair goes to a person and is not settled by folder names.
Its provenance records the URL and the URL answered, every request (range,
status, bytes), the bytes fetched, the archive's size, ETag and Last-Modified,
and the SHA-256 of the directory bytes. A server that answers a Range request
with the whole file is refused (`range_not_supported`) without reading the
body, as is a listing that would pass `max_bytes` (default 512 KiB, at most
16 MiB) and an archive that changes between requests (a different size,
ETag, or, when the server sends no ETag, Last-Modified). Only http and https
are followed: a redirect to any other scheme is refused as
`unsupported_redirect`, and a redirect's own body is closed unread, with each
hop recorded in the request's provenance. A sign-in, landing or
error page served in the archive's place is refused as
`not_an_archive_response`, because the problem there is access, not range
support, and a full download is no way round it. The whole listing has a
deadline (120 s) that holds while headers and bodies arrive: a server trickling
bytes is cut off and refused as `timeout`. Metabolomics Workbench
`studydownload`, the MetaboLights FTP tree over HTTPS, MetaboBank (DDBJ) and
Zenodo answered Range requests with 206 on 2026-11-15.

## A curated selection (0.5.69)

A unit of a multi-unit accession is held to the file list an agent decided before
download (msdial-unit-triage.v1, checked by `validate-triage.py`, carried by the
approved campaign manifest). Pass the triage as `curated_selection_path` with the
unit's handoff; a Both unit also names its single-polarity child
(`curated_selection_child_key`, unit `<unit_id>-<child_key>`). Interactive then:

1. checks the triage before download: its schema, `status: ready`, the unit and
   accession, the Catalog handoff sha256 it was made from (the handoff file read;
   for a rewritten copy, `original_handoff_sha256` with the triaged bytes to
   compare it with: `original_handoff_path`, or the decision record's
   `catalog_handoff` input; an assertion with nothing to compare is refused), the
   row count, one polarity, a member for every kept row, and, under a campaign
   approval, that the approval names its manifest and the manifest carries this
   triage's sha256 for the unit, its decision record's, and its `selection_sha256`;
2. cuts the sample rows to the kept rows, adds one for each archive member the
   triage adds (below), and declares one input per sample row by its archive
   member path, so the lease of the whole archive admits only those.
   A kept member that has another size or CRC32 in the download than the listing
   it was approved with refuses the unit (`curated_selection_content_mismatch`,
   0.5.88; docs/archive_placement.md), and so does the `.wiff.scan` or another
   file its reader opens with it;
3. records `repository_metadata.curated_selection`: every hash (triage, decision
   record, handoff, and the selection in `msdial-selection-canonical.v1` with the
   crc32 and size of the archive listing the record binds), who decided it, rows
   kept and dropped with reasons, and whether it is a model inference or an
   accepted decision. The record is `decision_record_path`, else
   `<triage file stem>.record.json` beside the triage;
4. compares each input's raw header with the triage after the preflight (the
   row's value, or the unit's where the row's is unknown; a converted mzML by its
   mzXML's row); a disagreement holds the unit for a person
   (`triage_header_disagreement`);
5. lets `msdial_repository_cross_unit_check` compare the units of one group once
   all are preflighted (rules P, C, S and D). A refusal is sticky: the unit's
   disposition holds it, the execution gate blocks it through every recheck, a new
   lease of the workspace and the parts of a split carry it, and only a check that
   passes the unit over a group holding every unit it was refused against
   (`refused_against`) lifts it.

`workspace_unit_key` gives a reopened unit (`<unit key>@<campaign>`) a workspace
folder of its own, so an earlier run's artifacts are never overwritten; it starts
with the Catalog unit id.

A batch plan names both children of a Both unit with a list under its Catalog
unit id in `curated_selection_paths`.

A triage's `added_members` (pooled QCs, blanks, separate MS/MS runs: archive
members no Catalog row names) run too: one input and one sample row each, after
the kept rows, typed QC, Blank or Sample by its `role` (any other role by its
name). `admitted_from` says where the inputs come from: `rows`,
`rows_and_added_members`, or `added_members_only` for a triage that keeps no
Catalog row (0.5.70: pooled DDA runs beside MS1-only sample rows, as in
ST004700-ST004811). From 0.5.69 to 0.5.89 members beside kept rows were recorded
(`added_members_not_admitted`) and not read; that list now holds only the members
of a triage's other children. Beside kept rows:

- an added member takes the run's one Class where the proposal has one (`All` for
  an abstention). Where the proposal has a contrast it takes `Unattributed`, as
  any file no Catalog row names, so it is on no side. The kept rows keep their
  Class, and the check that no side was lost reads them alone. A unit without a
  proposal reads its default Class hierarchy from the kept rows alone, and a split
  part counts the Class levels of its kept rows alone;
- its sample id is its file's stem, or its path where a Catalog row has that id.
  The folders of such a path do not type it;
- where the headers give no order, the kept rows have the orders they have without
  it, declared or read from their names, and it follows the highest;
- it may not be a kept row's own member, nor be added twice
  (`curated_selection_member_unresolved`, before the download);
- `attribution_coverage` counts it as `added_member_rows`, never as a declared
  row.

A triage keeping neither rows nor members is refused (`curated_selection_empty`).

A run whose triage says `mixed` is declared DDA (0.5.90) where every file it keeps
is DDA or MS1 by its own `acquisition_mode` and at least one is DDA: the MS1-only
samples then join the DDA run (`ms1_only_files_folded`), whatever keyword the
Catalog declares. `applied_technical.acquisition_mode_from_files` counts the
files, and each is compared with its header by its own value. Any other mixed run
keeps the Catalog's declaration.

A unit whose files were each acquired with polarity switching is analysed twice
(0.5.70): two triage files over the same files, each with
`"polarity_split": {"ion_mode": "positive" | "negative", "reason":
"polarity_switching", "parent_unit_id": <unit_id>, "sibling_ion_mode": <the
opposite>}` and `unit_technical.ion_mode` equal to its `ion_mode`. Each runs as
its own unit, `<unit_id>-pos` or `<unit_id>-neg` (the key its campaign manifest
entry, coverage and store claims use), with the child's ion mode whatever the
handoff declared. At the preflight a header of both polarities is the child's
polarity (MS-DIAL reads only that polarity's scans), and a header of the other
polarity alone is refused for that child
(`polarity_split_no_scans_of_child_polarity`); without `polarity_split` a
switching file is still excluded. The cross-unit check lets the two siblings hold
the same files. A malformed object is refused as
`curated_selection_polarity_split_invalid`. Interactive deletes no raw data on its
own; each sibling's cleanup removes its own workspace raw tree and releases its
own claims.

Every refusal is final for the triage as written (`retryable: false`): a revised
triage is planned again; nothing reruns on its own.

## Reproducible candidate selection

Run commands from the repository root with the Python used for MS-DIAL
Interactive. The same seed and repository state produce the same shuffled
candidate order.

```powershell
python scripts/repository-reanalysis.py select metabolomics_workbench `
  --count 10 --seed 20260824 --inspection-limit 200 `
  --max-download-gb 5 --max-samples 40 `
  --output D:\MSDIAL_Public_Reanalysis\selection-metabolomics_workbench.json

python scripts/repository-reanalysis.py select metabolights `
  --count 10 --seed 20260824 --inspection-limit 200 `
  --max-download-gb 5 --max-samples 40 `
  --output D:\MSDIAL_Public_Reanalysis\selection-metabolights.json

python scripts/repository-reanalysis.py select mb_post `
  --count 10 --seed 20260824 --inspection-limit 200 `
  --max-download-gb 5 --max-samples 40 `
  --output D:\MSDIAL_Public_Reanalysis\selection-mb_post.json

python scripts/repository-reanalysis.py select metabobank `
  --count 10 --seed 20260824 --inspection-limit 200 `
  --max-download-gb 5 --max-samples 40 `
  --output D:\MSDIAL_Public_Reanalysis\selection-metabobank.json
```

The selection JSON records inspected projects, selected projects, projects that
need raw-header preflight, excluded projects, repository URLs, declared file
sizes, and every review reason. Current inspections carry Catalog unit classifications,
not inferred accession-wide modality, ion mode or acquisition type.

With seed `20260824`, a 5 GiB download limit, and a 40-sample limit, the historical
2026-08-24 repository snapshot produced the following pilot pools:

| Repository | Inspected | Immediately eligible | Raw-metadata review |
| --- | ---: | ---: | ---: |
| Metabolomics Workbench | 200 | 8 | 50 |
| MetaboLights | 80 | 4 | 10 |
| MB-POST | 104 | 2 | 15 |

The requested count is a target, not a quota. Selection does not weaken the
GC/LC, untargeted, scan-acquisition, sample-count, or download-size criteria to
fill ten positions. LC-MS records reported as `Both` require confirmation of
true polarity switching or separation into positive and negative file groups.
In a campaign (0.5.52, the user's decision of 2026-10-29) each file's polarity
is read from its raw header: the unit is split into single-polarity parts, a
file whose scans switch polarity is excluded as `polarity_switching`
(unresolved mixed polarity is outside the campaign's scope), one whose header
gives no polarity as `polarity_unresolved`, and the rest of the unit runs.
Where an input's header cannot be read (`unsupported_format`: the pinned
extractor opens no ZenoTOF .wiff2) and the unit runs on its declared
acquisition, one polarity token of the file name (pos, neg, positive,
negative, ESI+/ESI-, (+)/(-)) gives its polarity, recorded in the disposition's
`polarity_inferences` (0.5.53). A SCIEX .wiff without its .wiff.scan is
excluded as `vendor_companion_missing`; the Console cannot open it.

Inspect one accession without downloading raw data:

```powershell
python scripts/repository-reanalysis.py inspect mb_post MPST000007

python scripts/repository-reanalysis.py inspect metabobank MTBKS47
```

## Repository metadata and MS-DIAL Class

The Data tab contains a **Repository metadata handler**. It can inspect an
accession directly or reopen `run-manifest.json`, `repository-metadata.json`,
or a reviewed metadata JSON. Each repository is normalized to one row per
analysis file while all source values remain available for audit and editing.

Rows may share a sample id: a repository lists each injection of a sample as a
row of its own (MetaboLights MTBLS291's five replicates of `Cel`, MetaboBank
MTBKS64's `S01_M01` and `S01_M02` of `S01`). Each such row is its own analysis
input and analysis-CSV row, with its own raw file and its sample's Class;
nothing is merged, averaged or dropped. A repository unit's CSV row records the
sample row it came from (`sample_row_index`, `sample_raw_file`, and `sample_row`
on its `input_lineage` row). What stays refused is what is ambiguous: one row
two inputs name (`sample_row_with_two_inputs`), one input two rows name
(`input_with_two_sample_rows`), and an input of a sample several rows describe
that none of them names (`sample_row_not_identified`). A declared input is
paired with its row by its path first and its file name second, the same way
before the download (the handoff check) and after it (the analysis CSV). A split
gives each part the rows of its own inputs, so a sample whose replicates differ
in format or acquisition is in each part with only that part's rows
(`sample_row_indexes`).

Select metadata fields in the intended hierarchy, for example `Genotype`,
`Region`, then `Sex`. MS-DIAL Interactive projects these fields into its single
Class value as `KO_North_F`. Spaces and underscores inside values become
hyphens, and missing values use `NA`, so downstream R code can split the Class
on `_` without silently changing the number of levels. Blank, pooled QC, and
standard labels are also used to populate MS-DIAL's File type when the
repository metadata states them.

The same operation is available without the browser:

```powershell
python scripts/repository-reanalysis.py metadata inspect `
  metabolomics_workbench ST002419 `
  --output D:\MSDIAL_Public_Reanalysis\ST002419-metadata.json

python scripts/repository-reanalysis.py metadata project `
  D:\MSDIAL_Public_Reanalysis\ST002419-metadata.json `
  --field treatment --field "sample source" `
  --analysis-csv D:\MSDIAL_Public_Reanalysis\analysis_files.csv `
  --destination D:\MSDIAL_Public_Reanalysis\ST002419\provenance
```

`metadata project` writes reviewed JSON and TSV files plus an updated
`analysis_files.csv`. Field order on the command line is the Class hierarchy
order. These APIs are also exposed by the local service for agent workflows:
`/api/repository/metadata/inspect`, `/load`, `/project`, and `/save`. The Data
tab then exposes **Download and recognize raw data**. This creates a bounded
workspace, reconstructs folder-type vendor data, and fills the analysis-file
table. Raw-data retention is selected per repository run: keep the raw data,
or delete it only after MS-DIAL succeeds and mzTab-M validation passes.
The transfer view reports declared bytes, measured throughput, percentage, and
ETA, including repositories that expose one large archive. Repository metadata
can then populate Class, file type, DDA/SWATH/AIF acquisition, batch, and
analytical order automatically or through **Apply metadata now**.

Internal-standard declarations such as a named commercial mixture are extracted
locally and shown in Quality assurance. If an Azure OpenAI or OpenAI-compatible
endpoint is configured, the user may draft m/z/adduct QA targets from that public
metadata. These remain reviewable drafts; RT is left blank unless the repository
explicitly supports it, and m/z-only QA matching does not report RT error.

## Download and preflight

Download one accession from a saved selection:

```powershell
python scripts/repository-reanalysis.py download `
  D:\MSDIAL_Public_Reanalysis\selection-mb_post.json MPST000007 `
  --workspace-root D:\MSDIAL_Public_Reanalysis --max-download-gb 5
```

For an accession in `raw_metadata_required`, add `--allow-preflight`. Then run
the metadata extractor against representative inputs:

```powershell
python scripts/repository-reanalysis.py preflight `
  D:\MSDIAL_Public_Reanalysis\mb_post\MPST000007\provenance\run-manifest.json `
  --extractor <path to RawMetadataConsoleApp.exe> `
  --max-inputs 3
```

If the proprietary reader is unavailable, preflight is recorded as unavailable.
It does not revoke eligibility that was already explicit in repository metadata,
but it cannot promote an ambiguous project to executable status.

The extractor is chosen in this order: the explicit path, the
`raw_metadata_extractor_path` setting (`msdial_set_raw_metadata_extractor_path`,
which refuses a build whose record does not verify), `MSDIAL_RAW_METADATA_EXTRACTOR`,
and last the build in the sibling `msrawdataworkbench` working checkout, reported
as `working_checkout_default`. `msdial_check_raw_metadata_extractor` lists every
candidate with its provenance status and whether it is a pinned build. The pinned
builds are data (`PINNED_BUILDS` in `raw_metadata_extractor.py`); the current one is
msrawdataworkbench `e8670c78a` with MsdialWorkbench `f0583493a`, and the earlier
built pins (`0a49df2c8`, `7cd4389a2`, `5f604462d`, `a12293c61` and `592b6dbce`, each
with `f0583493a`) are still pinned builds a campaign accepts. A build lives beside the Interactive checkout in
`RawMetadataExtractor-<raw>-<common>`, named by nine characters of each commit,
unless its entry names another folder (`build_folder`): the `5f604462d` build is in
`RawMetadataExtractor-5f60446-f0583493a`. A unit under a
campaign approval is preflighted only by the first extractor named, and only when it
inspects as verified and pinned; anything else is refused before a file is read.

The extractor reads at most 20 inputs per process, with no command line over
32,767 characters, and each process has a time limit made of its inputs' limits:
five minutes for a metadata reader, plus 1,800 s per GB for Waters `.raw` (which
has no metadata-only reader) and 600 s per GB for ion-mobility data. A group that
fails or times out is read again one input at a time, so every input gets its own
outcome (`ok`, `reused`, `unsupported_format`, `failed`, `timed_out` or `os_error`)
in `raw_metadata_preflight.summary.per_file`, with only a tail of stderr. An input
read before by the same extractor binary, at the same size and modification time,
is not read again; a split part reuses its parent's reads.

Every preflight ends with `campaign_disposition` (`msdial-campaign-disposition.v1`):
`run`, `skip`, `exclude` or `split`, with reason and warning codes, the inputs it
excludes and, for a split, the grouping by acquisition and polarity. Outside a
campaign it is advice and changes nothing else. Under a campaign approval it is
applied: it sets `execution_allowed`, the status (`preflight_passed`,
`skipped_by_preflight`, `excluded_by_preflight`) and each input's
`console_acquisition_type` (DDA, SWATH or AIF; none for an input that does not
run), and the execution gate then admits each file only as that type, and never
as one that contradicts the Console type its header settles
(`header_console_acquisition_type`: a DDA or AIF header, or a DIA header whose
isolation targets recur at two or more m/z, which is SWATH). A DIA header with one
recorded isolation target or none binds no type: the extractor records targets
only from MS2 headers that carry a precursor m/z. A disposition applied before
Interactive 0.5.29 (it records no `declared_acquisition_source`) is decided again
at the gate from the same records, and the run is refused where the new decision
would not run the unit, would exclude a row's file, or would give it another type
on its header's word. Preparing the unit again
(`msdial_prepare_repository_reanalysis`) clears it: the unit is decided again from
its recorded preflight before its rows are built (in memory for the preview, on disk
when the call writes), the analysis CSV follows the new decision, and the reply
reports it as `legacy_disposition_redecision`. The old disposition is kept under the
new one's `supersedes`.

A unit past its run is never decided again in place, and a prepare never writes over
that run's files. Past its run means a status of `mztab_validated`, `completed`,
`cleanup_pending_confirmation`, `raw_cleaned` or `discarded`, or a production run
that was finalised (`finalized_at`, `validation_failed` included); its output
directory holds the analysis CSV the run read, and `retained_artifact_inventory`
their checksums. Preparing such a unit returns `ok: false`, `reason: run_finished`,
and writes nothing. To run it again, prepare a new production run with
`new_run=true`:

- the finished run's records are copied unchanged into a new entry of
  `superseded_runs` (its status, `cleanup_allowed`, `output_directory`,
  `finalized_run`, `mztab_validation`, retained artifacts and their inventory,
  `analysis_csv`, `analytical_order`, campaign disposition and project, the
  lineage rows' written names and types as `input_lineage_written`, and the
  preflight's per-file Console types as `preflight_per_file`). The old output
  directory and its files are left as they are;
- the finished run's own records are taken off the top level, `output_directory`
  becomes `<workspace>\output-run-<n>` (n = 2 for the second run), and the analysis
  CSV and the new run's outputs go there;
- `cleanup_allowed` becomes false and the status `preflight_passed` (`prepared`
  where no raw-header preflight is recorded);
- a disposition applied before 0.5.29 is decided again under the header-first rule,
  which then sets the status and `execution_allowed`.

The preview (`confirmed=false`) does this in memory, creates nothing and reports it
as `preview.new_run`. A new run is refused, and nothing written, for a unit whose raw
data were released (`raw_released`, also without `new_run`), while a run attempt of
the unit may still be running (`run_in_progress`), where the legacy disposition
decided again would not run the unit (`would_not_run`, with the decision in
`new_run.legacy_disposition_redecision`), or where that decision fails
(`redecision_failed`). The execution gate holds a workflow to the unit's current
`output_directory`, so the new run cannot write into the finished run's folder.

A confirmed new run is all or nothing. The run is decided in memory, its rows
built, its aliases made, and its reviewed metadata and analysis CSV written into a
hidden staging folder beside the new one. Only then, under the manifest lock, the
staging folder becomes `output-run-<n>` and the manifest is written once, with the
superseded run, the new `output_directory`, the CSV record, the analytical order and
any campaign crossing. If anything before that fails, the manifest and every file of
the finished run are left byte for byte as they were, and the staging folder and the
aliases the call made are removed. That covers rows that disagree or an alias that
cannot be made (`analysis_csv_failed`, with nothing recorded in the manifest), files
that do not map, and errors. If another writer changed the manifest meanwhile, the
call returns `new_run_conflict`. The unit stays finished, and the same call can be
made again.

An alias's path in `raw\console-aliases` is fixed by its input, so two prepares of
one unit share it. An abandoned call removes an alias it made only if no analysis CSV
of the unit's committed manifest names it, so a concurrent prepare that reused the
alias and committed keeps it. A commit whose CSV names an alias that has since been
removed is refused as `new_run_conflict`. Both checks hold the manifest lock.

Raw-data deletion is judged by the unit's current run. Until a new run prepared after
a validated run has validated itself, its raw data are kept for it:
`msdial_cleanup_repository_raw` refuses because the current run is not validated, and
`msdial_discard_repository_raw` refuses because the unit did produce a validated
output. Each preview names the superseded validated run. Once the new run validates,
the cleanup judges it as it judges any other run. A split part is held the same way,
approved or not: its discard under a campaign approval is refused, and its parent's
raw release counts it as not ended, whatever its status and however many runs failed.

Each file's acquisition is its raw header's wherever the header was read (user
decision, 2026-10-06). A file with MS2 whose header gives DDA, DIA, AIF or SWATH
runs as that, whatever the unit declares and whatever confidence the extractor
gave: that confidence is a constant per branch of its classifier, and a
declaration is the Catalog's keyword match over the assay's text. Each
declaration a header overrode is listed in `declared_vs_header` with its
`declaration_source` (`catalog_keyword_inference`, `split_part`,
`curated_selection_files` or `unattributed`; the record's
`declared_acquisition_source`); an override is reported only for a file that
reaches the run, and one excluded afterwards is listed with
`decided: excluded` and its `excluded_reason`. A file whose header
gives Unknown is excluded as `acquisition_unresolved`, declared unit or not, and
one whose header gives PRM, SRM, MRM or SIM as out of scope. A unit left with only
Unknown-header and MS1-only files is skipped as `acquisition_unresolved`, not
excluded. The declaration
decides only a unit none of whose headers could be read
(`acquisition_declared_only`), and SWATH or AIF for a DIA header whose isolation
settles neither. MS1-only files are folded into a DDA run, except in a unit
declared DIA or AIF, where they may be all-ion data exported as MS1 scans and are
excluded as `ms1_only_in_declared_dia_unit`. A split part is held to its parent's
declaration there (`split_from.parent_declared_acquisition_mode`).

AIF runs as SWATH where it has one collision energy (0.5.31, the user's decision
of 2026-10-07). A unit that would run as AIF counts the distinct MS2 collision
energies, to 0.1 eV, over every input that runs (`ms2_collision_energies` on each
per-file record, from the extractor's `acquisition.collisionEnergies`). A Waters
LockSpray reference function contributes none: the extractor marks it as
reference and gives it no MS level, and a record whose reference function does
carry an MS level leaves its energies unresolved. One energy runs the unit as
SWATH, which the pinned Console deconvolutes alike (ST004304 gave identical
results, and MTBKS281 matched its 30 eV collection): the disposition records
`aif_run_as_swath` (`collision_energies`, `rule`
`single_ce_aif_as_swath_2026_10_07`), and each input's per-file record has
`console_acquisition_type` SWATH with `console_acquisition_basis`
`aif_single_ce_as_swath`, its `header_console_acquisition_type` staying AIF. More
than one energy holds the unit until a Console that settles an all-ion spot's
representative energy exists: `disposition` skip, `reasons`
`aif_multi_ce_awaiting_console`, `hold` true. A unit whose inputs record no
energy is held the same way as `aif_collision_energy_unrecorded`. A held unit is
no failure, neither a campaign approval nor `confirmed=true` discards its raw
data, and a held split part has not ended for its parent's raw release, even once
discarded. Only an operator's explicit skip lifts the hold:
`release_disposition_hold=true` (default false) on `msdial_discard_repository_raw`,
`discard_download_lease`, a split part's discard, `cleanup_split_parent`, and the
CLI's `discard --release-disposition-hold`. With it and an approval covering
boundary 5 (or `confirmed=true`) the discard proceeds, and the unit or part
records `disposition_hold_released_by` `operator_skip` (and
`disposition_hold_release`: who, when, the hold's reasons) before anything is
deleted. On a split parent it lifts the hold of each held part, which is then
listed as `hold_released` in `raw_release.parts`. The campaign runner's `skip` of
a `disposition_held` unit passes it; an agent passes it only on that explicit
decision, never because a hold blocks a discard. A unit to be split is split
first, and each part is decided by the rule on its own. The execution gate runs a
header's AIF as SWATH only where the applied disposition records
`aif_run_as_swath`, and refuses it anywhere else. `classify_preflight` reads the
energies of a preflight recorded before 0.5.31 from the extractor records it
left.

Multi-energy AIF runs with a Console that has MsdialWorkbench#825 (0.5.34). #825
deconvolutes an AIF file separately at each collision energy and represents each
peak, in the per-file export and in alignment, by the energy of its MS/MS
reference-spectrum match, or else by the energy whose deconvoluted spectrum has
the most product ions (the lowest such energy on a tie); it reads the energies
from the raw data, so the analysis CSV says `AIF` and nothing more. The
preflight and `classify_preflight` decide for the configured Console
(`console_path`, else the saved `console_path` setting, else
`MSDIAL_CONSOLE_PATH`), whose assembly is read, never started, for two messages
of #825's multi-energy reader (capability
`multi_energy_aif_representative_collision_energy`). Both are required: an
earlier local AIF patch build carries only the one that came with the
per-energy files, and still takes an unannotated peak's spectrum from the first
energy; its probe is `marker_incomplete`, and it holds as a Console without #825
does. Every AIF unit's disposition
records that probe as `multi_energy_aif_console` (`available`, `probe`,
`console_assembly`, `assembly_sha256`). With #825, a unit every AIF input of
which records the same energies, more than one, is decided `run` as AIF:
`aif_multi_ce_run` (`collision_energies`, `rule` `multi_ce_aif_with_console_825`),
each per-file record `console_acquisition_basis` `aif_multi_ce_console_825`.
#825 chooses a representative energy among the energies of one file, never
across files (a file with one energy keeps its single deconvolution result), so
each file is processed with its own per-file representative collision energy.

Inputs whose energy sets differ from one another (one energy each but not the
same one, different sets, or a multi-energy file beside a single-energy one) run
as AIF with #825 as well (0.5.36; the user's decision of 2026-10-08, "run as
is"), on record: the warning `aif_energy_sets_differ_between_inputs`,
`aif_multi_ce_run`'s `energy_sets_differ` true and `collision_energy_sets` (each
distinct set with its file count), and each input's own set in the disposition's
`aif_collision_energies_by_input`. That map is keyed by each input's path relative
to the unit's raw data root (the manifest's `input_directory`), `/`-separated, as
`unattributed_members.paths` names a member, never by its basename: two inputs of
one name in two folders (`POS/QC_01.mzML`, `NEG/QC_01.mzML`) each keep their own
set (the user's decision of 2026-10-08, second round). An mzML the convert stage
wrote beside the data root is `../converted/<its path>.mzML`. Keys are compared
without case; `aif_collision_energies_by_input_key` names the keying
(`path_relative_to_input_directory`) and `aif_collision_energies_input_names`
gives each key's basename for display only. The project evidence, the MCP preflight reply
(`aif_collision_energy_sets`), the analysis-row record and the Materials and
Methods text say that the sets differ and that representative energies can
therefore differ between files. Interactive 0.5.34 and 0.5.35 held such a unit
as `aif_collision_energies_differ_between_inputs`; that reason is no longer
decided, and a unit held under it is released by the same recheck as any
multi-energy AIF hold.

All inputs sharing exactly one energy still run as SWATH, and an input with no
recorded energy still holds the unit, since the #825 Console stops on an AIF
file whose MS2 scans carry no energy. Without #825 nothing changes: more than
one energy over the unit, whether the inputs share it or not, is held as
`aif_multi_ce_awaiting_console`. A unit held earlier as
`aif_multi_ce_awaiting_console` (or `aif_collision_energies_differ_between_inputs`)
is released by the operator's recheck: preflighting it again (or
`classify_preflight`) with the #825 Console configured decides it `run`. The
execution gate refuses an `aif_multi_ce_run` unit when the workflow's Console
lacks #825, a per-file record that claims the basis without the record, and a
per-file record whose own energies are not the recorded ones (the unit's
energies, or, where the sets differ, the input's own recorded set). The
Materials and Methods text and Table S1 state the energies and the
representative-energy rule.

A repository declaration of PRM, SRM, MRM, SIM or full scan is a declaration like
any other, and untargeted status is never inferred over a declared targeted
acquisition. An input that is missing, or that the recorded preflight never read,
skips the unit (`inputs_missing`, `raw_metadata_incomplete`) instead of shrinking
the run; only an input that was read and failed is excluded on its own. Outside a
campaign, an eligible unit with an unreadable input ends as it always did, as
`preflight_unavailable` (or `preflight_unsupported_format`) with
`execution_allowed` kept, since nothing outside a campaign can exclude that input.

No disposition changes a unit that was split, whose run has finished
(`mztab_validated`, `cleanup_pending_confirmation`, `raw_cleaned`) or whose run
attempt is still open: a campaign preflight of such a unit reads nothing and
reports `preflight_held`, and `classify_preflight` returns its decision with
`held` and writes nothing. A finished unit whose applied disposition predates
0.5.29 is decided again only as a new production run is prepared for it (above),
after its finished run's records have moved to `superseded_runs`. A split parent
that is read all the same (outside a
campaign, or split while its headers were being read) records the reads for its
parts and keeps its status and the disposition it carries.
`classify_preflight` decides a summary written before the per-file fields
existed from the extractor records its preflight left.

If raw headers report more than one acquisition mode, the result is `Mixed`.
Preview `msdial_split_repository_unit`, confirm the proposed DDA and
DIA/AIF/SWATH child units, then preflight each child independently. The Mixed
parent must never be passed to an MS-DIAL production run.

The split key has three parts: the acquisition mode, the ion-mobility regime
(the header's `has_ion_mobility`, or an ion-mobility container such as a Bruker
TDF folder) and the polarity. A unit whose inputs differ in any of them is
split along every part in which they differ, and the part id names each of
those parts after the acquisition mode: `<unit>-dda` and `<unit>-dia` as
before, `<unit>-dda-im` for the ion-mobility part of a BAF/TDF unit, and
`<unit>-dda-neg` / `<unit>-dda-pos` for a polarity split. An ion-mobility part
is written excluded (`excluded_by_preflight`, `split_exclusion`
`ion_mobility_out_of_scope`): LC-IM-MS is outside this campaign's scope. A
part split by polarity carries its polarity as its ion mode, and each part
lists only its own entries of the parent's file list, its folders' members
matched by path, and its own samples: those its declared inputs or its lineage
name, and otherwise those whose `raw_file` matches its inputs' paths, a sample's
name being used only where no path accounts for it. An input two samples match
equally well is neither one's, and those samples are reported unclaimed.

### A unit whose declared inputs hold no format MS-DIAL opens (0.5.40)

A lease ends `download_failed` at its attribute stage when a declared input is
not in the download. Where every missing declared input is a declared archive
the extract stage expanded, whose files the lease saw on disk at the place its
extraction record names and none of which is one MS-DIAL opens or a campaign
converts, and no declared input is found more than once, the lease raises
`DeclaredInputsUnsupportedError` (a `ValueError` with the same text), and its
`download_failure` also carries:

```json
"retryable": false,
"disposition": {
  "decision": "exclude",
  "reason": "declared_inputs_unsupported_format",
  "inputs": [{"declared": "<declared path>", "archive": "<archive path under the data root>",
              "files": 5, "suffixes": {".dfa": 2, ".rps": 1, ".rpc": 1, ".xml": 1}}]
}
```

`files` counts what the archive held, and `suffixes` are its ten commonest (the
counts above are a synthetic example). Any other attribute-stage failure (an
input missing for another reason, an input found more than once) has no
`disposition`, as before. A retry of such a unit downloads the same objects and
expands them into the same files, so the campaign runner reads the disposition
and ends the unit as excluded rather than counting a failed download and retrying
it: MB-POST MPST000213, whose three per-sample zips each hold a JEOL msAxel
project, was retried three times. The unit manifest keeps the record, and the
download job carries it verbatim as `download_failure` (the job's poll returns
it), so the runner finds it whether it polls the job or reads the manifest of a
job the backend no longer knows. `msdial_discard_repository_raw` (and
`discard_download_lease`) takes such a unit as it takes any failed download:
under a campaign approval covering boundary 5, or with `confirmed=true`, its raw
data are deleted, the manifest becomes `discarded` with a `discard_reason` that
names `declared_inputs_unsupported_format`, and its `download_failure` stays on
record.

An exclusion is never retried and its raw data are deleted, so it stands only
on what the lease saw (review of 0.5.40). A missing declared archive is no
unsupported format, and its unit keeps the plain failure with no
`disposition`, where it holds anything of a format MS-DIAL opens by MsdialCore's
`SupportFormat.cs` (a raw suffix; a `.d` or `.raw` folder, the place itself
included; and `.ibf`, `.lrp` and `.imzML`, which the lease takes as no input),
an mzXML, or an archive the extract stage left packed, whose contents nobody
saw; where none of its places is on disk (a record at odds with the disk); or
where it held no file. Its message then says which of its files is of such a
format, or that its place is not on disk.

## Finalize and clean up

After MS-DIAL Interactive has produced mzTab-M, QA, and publication artifacts,
validate the retained output and unlock cleanup:

```powershell
python scripts/repository-reanalysis.py finalize `
  D:\MSDIAL_Public_Reanalysis\mb_post\MPST000007\provenance\run-manifest.json

python scripts/repository-reanalysis.py cleanup `
  D:\MSDIAL_Public_Reanalysis\mb_post\MPST000007\provenance\run-manifest.json `
  --confirmed
```

Use `discard --confirmed` only for a downloaded candidate rejected during
preflight. It removes the temporary raw data but preserves the rejection and
download provenance.

For agents, cleanup is a separate confirmation boundary: first preview
`msdial_cleanup_repository_raw`, report the exact raw directory and retained
artifact inventory, and call it with `confirmed=true` only after the user
approves that deletion. Selecting a retention policy earlier in the workflow
does not authorize deletion. `msdial_discard_repository_raw` previews and
performs the discard of a unit that produced no validated output.

In a campaign, `campaign_authorization_path` stands in for `confirmed=true` on
both tools (and on `cleanup_download_lease`, `discard_download_lease` and
`cleanup_split_parent` called in-process) when the approval covers boundary 5
for the unit, or the unit it was split from, and the approval and the unit both
state `delete_after_validated_output`. Under it a failed unit whose output
holds an unvalidated or invalid mzTab-M may be discarded: that mzTab-M, its
validation (`failure-artifacts/output-validation.json`) and the failure record
(`failure-artifacts/run-failure-record.json`) are kept under output and listed
in `failure_artifacts`. Both are written as shared artifacts: they declare
`shared_path_policy`, the raw directory reads `raw/`, a workspace path is
relative, any other location is withheld, and the failure record carries each
failure's reason, exit code and time and each attempt's identifiers, never a
log line, a host or an output directory; the full record stays in the
provenance manifest. Every deletion refuses while a retained artifact lies
under its target, unlinks a multiply-linked file without touching its
attributes, and records what it removed and kept (`raw_deletion`); one that a
held file or a crash stopped is resumed by the next call, keeping the failure
artifacts it wrote first. A discard that has finished, asked for again, returns
its record (`already_discarded`) and writes nothing.

A split parent's raw tree, which every part reads, is released by
`cleanup_split_parent` (also reached through either tool on the parent's
manifest) once every part has ended: validated, failed after its retries
(three recorded run failures), skipped, excluded, or discarded by its own
authorized discard. A part its campaign disposition holds has not ended, skipped
or discarded, until an operator's skip lifts the hold
(`release_disposition_hold`, above). A run is recorded as failed (`run_failures`) when its
Console exits non-zero, and also when it exits 0 without a validated mzTab-M:
it wrote none, what it wrote failed validation, or finalisation found another
mzTab-M in the output that fails (the status `validation_failed` is kept). The
job itself stays `completed`. The release takes a lock, writes `raw_release`
before the first file goes, marks validated parts `raw_cleaned` with
`raw_released_by`, and leaves the parent `split_by_acquisition`. A finished
run's post-run hook only records the parent's pending plan
(`raw_release_pending`); in a campaign the runner is the one trigger of every
deletion. A unit whose raw data were released (`raw_cleaned`, `discarded`, or a
part of a released parent) never passes the execution gate again.

## Pilot record

The first end-to-end validation used one project from each repository:

| Repository | Accession | Scope | Result |
| --- | --- | --- | --- |
| MetaboLights | MTBLS341 | 18 GC-MS CDF files | mzTab-M passed validation; 410 SML and 410 SMF rows |
| Metabolomics Workbench | ST002419 | 24 GC-MS CDF files | mzTab-M passed validation; 823 SML and 823 SMF rows |
| MB-POST | MPST000007 | 30 LC-QTOF/MS LCD files, negative DDA | mzTab-M passed validation; 2448 SML and 2448 SMF rows |

The MetaboLights adapter selects an assay-specific raw-file set, so mixed
studies do not accidentally combine GC-MS and LC-MS assays. MB-POST detailed
analytical presets are inspected to reject targeted SIM records even when the
download is small.

For MPST000007, QA covered 30 injections and 2448 aligned features. The median
MS/MS acquisition rate was 96.6%, and the correlation between analytical order
and total intensity was 0.085. The repository metadata did not designate Blank
or QC injections, so Blank separation and QC topology were correctly reported
as not evaluable. File names such as `QA1_neg` were not reclassified without
metadata evidence.

The MPST000007 pilot also exposed a compatibility defect in the LC-MS
alignment-light long-format QA exporter. Peak picking and light alignment
completed, but QA export raised a dictionary-key error before mzTab-M export.
The same 30 files completed with normal alignment at about 1.1 GB working set.
This is recorded as an alignment-light exporter issue rather than a Shimadzu
LCD reader failure.

Repository APIs and file documentation used by the adapters:

- [Metabolomics Workbench REST API](https://www.metabolomicsworkbench.org/tools/MWRestAPIv1.0.pdf)
- [MetaboLights file guide](https://ebi-metabolights.github.io/guides/Files/)
- [MB-POST repository](https://repository.massbank.jp/)
- [MetaboBank](https://www.ddbj.nig.ac.jp/metabobank/)
