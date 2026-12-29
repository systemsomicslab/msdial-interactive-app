"""A repository unit's analysis CSV, built from its durable manifest: one row per analysis input.

WHAT THIS REPLACES. msdial_prepare_repository_reanalysis took its rows from the download job's
``recognized`` list and matched each to a sample row by file name. The job registry keeps only its hundred
newest jobs, so at campaign scale the list was gone by the time a unit was prepared; the match by name
failed for every folder whose sample row named it with a trailing slash; and the acquisition type came
from the unit's one label, 'DIA' being written SWATH for every file, a Waters MSe or Agilent All Ions file
included. The user decided on 2026-09-30 that a Waters .raw or Agilent/Bruker .d folder is one data file
and that the analysis CSV is generated automatically, so the rows come from the record the lease wrote for
exactly that purpose - input_lineage, one row per input, folder or file - and from nothing held in memory.

EACH ROW:

- file_path: the input, or its Console alias (below);
- file_name: the input's stem, unique within the unit;
- file_type: inferred from the sample row (Sample, Blank, QC, Standard), else from the input's name;
- class_id: the sample's Class as projected from the unit's accepted proposal - "All" for every sample
  where the Catalog abstained - folded to ASCII when it has to be, the grouping unchanged;
- acquisition_type: DDA, SWATH or AIF. Under an applied campaign disposition, the type it decided for the
  input (console_acquisition_type, 0.5.17), which the execution gate holds the input to; an input it read
  and decided none for is refused with acquisition_type_not_decided, never given the unit's declaration.
  Otherwise the file's own console_acquisition_type (raw-metadata preflight); where a preflight recorded
  none, the unit's declared DDA, SWATH or AIF. A bare 'DIA' is never written:
  it is SWATH for windowed MS2 and AIF for all-ion MS2, and which one it is is the header's to say, so
  the unit is refused with acquisition_type_ambiguous. The pinned Console reads an unparsable value as
  DDA without a word, so nothing else may reach the column;
- batch_order, analytical_order: declared in the sample row, else 1 and the order the names embed or
  the listing gives (propose_injection_order, as expand_paths_report numbered them); the raw headers'
  acquisition order is applied over both when the CSV is written (order_rows);
- factor: 1.

WHAT THE CONSOLE CAN READ. Its CSV parser (AnalysisFilesParser.cs) reads ASCII and splits on ',' with no
quoting, so a path or a name holding a comma, a quote or a non-ASCII character does not come back as it
was written. Such an input gets an ASCII-safe alias inside the unit's raw tree, raw\\console-aliases: a
directory junction for a folder, a hard link for a file and the sidecars that travel with it. The Console
reads through it and writes its per-file containers beside it, still under the raw directory. Where
neither can be made the unit fails with a record. The alias is recorded on the input's lineage row
(console_alias), with the file_name and the path the CSV gives it.

AN INPUT THE CAMPAIGN DISPOSITION EXCLUDED IS NO ROW. An applied campaign_disposition (written only by
classify_preflight) may run a unit while excluding some of its inputs - ion mobility, an unreadable header,
MS1-only files beside DIA ones - and leaves them among the input candidates. They get no row, their
declared inputs and samples are not counted missing, and the CSV record names them with their reasons
(analysis_csv.excluded_inputs), so the CSV never names an input the disposition keeps out of the run.
Neither does it name one the lease itself excluded: an mzML whose binary arrays RawDataHandler cannot
decode is no input candidate at all (excluded_input_candidates, reason unsupported_mzml_encoding), and is
matched to its declared input and sample, and named with its reason, in the same way.

A UNIT THAT DISAGREES WITH ITSELF FAILS WITH A RECORD. Rows, input candidates, lineage rows, declared
analysis inputs and sample rows must pair one to one; the failures say where they do not, and the caller
records them in the unit's manifest (analysis_csv) instead of raising, so a campaign goes on to the next unit.

AN INPUT IS A SAMPLE ROW'S, NOT A SAMPLE ID'S. A repository lists each injection as a row of its own, and
the rows of one sample share its id: MetaboLights MTBLS291 names its sample Cel in five rows, one per
replicate mzML, and MetaboBank MTBKS64 names S01 in two, one per .RAW. Keyed by sample id, the second
replicate read as a second input of the first one's row and the unit had no CSV (sample_with_two_inputs, as
the code was then named). An input is the row of its sample whose raw_file names it - by its own name, the
names its lineage row was listed under, the name the Catalog declared it at, or the declared raw file the
lease paired a prefixed archive member with (name_pairing) - and each replicate is a CSV row of its own,
carrying its sample's Class. Nothing is merged, averaged or dropped: technical replicates are inputs. What
stays refused is what is ambiguous: one row two inputs name (sample_row_with_two_inputs), an input two rows
name (input_with_two_sample_rows), and an input of a sample several rows describe that none of them names
(sample_row_not_identified). Each row records the sample row it is (sample_row_index, sample_raw_file).
"""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
import unicodedata
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from .repository_metadata import (
    _write_analysis_csv,
    apply_class_proposal,
    class_token,
    infer_analysis_file_type,
    metadata_integer,
    metadata_match_keys,
    metadata_workspace,
    rows_naming_input,
)
from .raw_metadata_preflight import (
    DECLARED_ARCHIVE_COPIES_WARNING,
    INFERRED_PAIRING_WARNING,
    UNATTRIBUTED_CLASS,
    UNATTRIBUTED_MEMBER_PAIRING,
    UNATTRIBUTED_MEMBERS_WARNING,
)
from .repository_reanalysis import (
    SCIEX_SUFFIXES,
    _applied_disposition,
    _campaign_excluded_inputs,
    _decided_acquisition_by_file,
    _file_key,
    acquisition_start_order,
    declared_analysis_inputs,
    declared_archive_containers,
    lineage_stands_for,
    match_declared_inputs,
    project_from_dict,
    travels_with_sciex_file,
    unit_raw_file_names,
    update_manifest,
    with_order_source,
)
from . import wiff_fallback
from .archive_placement import in_own_folders, metadata_entries
from .curated_selection import (
    ANALYSIS_CSV_CANONICAL_FORM,
    CROSS_UNIT_REFUSALS,
    CURATED_SELECTION_REFUSALS,
    TRIAGE_HEADER_DISAGREEMENT,
    added_member_rows,
    canonical_analysis_csv_sha256,
    reassigned_inputs,
)
from .sample_grouping import distinct_injection_order, file_type_for, propose_injection_order
from .workflow import console_safe_text

SCHEMA = "msdial-repository-analysis-csv.v1"
CONSOLE_ACQUISITION_TYPES = ("DDA", "SWATH", "AIF")
# Beside raw\data and raw\downloads, never inside them: the discovery walk and the checksum index read
# raw\data, and both would see an aliased folder twice.
ALIAS_DIRECTORY = "console-aliases"
ORDER_FIELDS = ("analytical order", "injection order", "run order", "acquisition order")
BATCH_FIELDS = ("batch order", "batch number", "batch id")

# Failures a caller may accept with allow_partial_mapping: an input no sample row claims, a row two inputs
# claim, an input two rows claim, or an input of a sample whose rows do not say which it is, keeps the
# default Class, as the name-matching path always allowed. Every other failure - counts that disagree, an
# acquisition type that cannot be written, an alias that cannot be made - is structural.
MAPPING_FAILURES = frozenset(
    {"input_without_sample", "sample_row_with_two_inputs", "input_with_two_sample_rows", "sample_row_not_identified"}
)
# How a sample row's raw file was paired with its input where no rule had to infer it: by its own name, the
# declared input's path, or the archive one sample names. The inferred rules are the lease's name_pairing.
PAIRED_EXACTLY = "exact"
# The warnings a build carries, which stop nothing and are recorded with the CSV: an undeclared unit whose
# sample rows the download did not all deliver (ST001264 runs 3 of its 31 rows), and an input whose raw file
# was paired by inference (the user's decision of 2026-10-06: always left on record).
PARTIAL_SAMPLE_COVERAGE_WARNING = "sample_rows_without_input"


def _failure(code: str, message: str, inputs: list[str] | None = None) -> dict[str, Any]:
    return {"code": code, "message": message, "inputs": list(inputs or [])[:20]}


def _unit_workspace(manifest: dict[str, Any]) -> dict[str, Any]:
    """The sample rows with the Class the unit's accepted proposal gives them, as prepare projects them."""
    project = manifest.get("project") or {}
    workspace = metadata_workspace(project)
    proposal = project.get("class_proposal") or {}
    return apply_class_proposal(workspace, proposal) if proposal.get("assignments") else workspace


def unattributed_class(manifest: dict[str, Any]) -> str:
    """The Class an unattributed input's row takes: the abstention's one Class where the unit's Class is an
    abstention (contrast_definition kind abstention, "All"), else UNATTRIBUTED_CLASS."""
    proposal = (manifest.get("project") or {}).get("class_proposal") or {}
    contrast = proposal.get("contrast_definition") if isinstance(proposal, dict) else None
    if isinstance(contrast, dict) and str(contrast.get("kind") or "") == "abstention":
        return str(contrast.get("class_label") or "").strip() or "All"
    return UNATTRIBUTED_CLASS


def _csv_file_type(row: dict[str, Any] | None, stem: str) -> str:
    """An input's file type: what its sample row says (infer_analysis_file_type), else what its name says."""
    inferred = infer_analysis_file_type(row) if row else ""
    return inferred if inferred and inferred != "Sample" else file_type_for(stem)


def _added_file_type(row: dict[str, Any], read: Callable[[dict[str, Any]], str]) -> str:
    """The file type of an archive member a curated selection adds beside the unit's rows: the QC or Blank its role
    states, else what ``read`` reads of its file's own name. Its sample id is not read, since that may be its path
    (_added_sample_ids), whose folders are no statement of the file: QC/S4.mzML added as a sample is no QC."""
    stated = str((row.get("values") or {}).get("sample_type") or "")
    if stated in {"QC", "Blank"}:
        return stated
    return read({**row, "sample_id": Path(str(row.get("raw_file") or "")).stem})


def _number_by_name(
    rows: list[dict[str, Any]], added: set[int], numbered: Callable[[list[str]], list[int]]
) -> None:
    """Give each row without a declared order its number by name (listing_order, analytical_order).

    The archive members a curated selection adds beside the unit's rows (``added``) are not read with them: they follow
    the highest order of the unit's own rows, by their own names, and have no listing_order. Read together, one
    added name can hide the sequence the unit's names give (ST004039: ..._Pos_Pool1 beside ..._Pos_1 to ..._Pos_18, which
    are then in alphabetical order), and an added file can get the order a row declares or another file's of the same
    name (qc/S1 beside data/S1), which is refused at the run's start (workflow.analytical_order_issues). The headers'
    start times outrank all of these (order_rows).
    """
    own = [row for row in rows if row["sample_row_index"] not in added] or rows
    for row, number in zip(own, numbered([Path(row["input_path"]).stem for row in own])):
        row["listing_order"] = number
        if row["analytical_order"] is None:
            row["analytical_order"] = number
    beside = [row for row in rows if row["listing_order"] is None]
    last = max((row["analytical_order"] for row in own), default=0)
    by_name = distinct_injection_order([Path(row["input_path"]).stem for row in beside])["orders"]
    for row, number in zip(beside, by_name):
        row["analytical_order"] = last + number


def _is_unattributed(lineage_row: dict[str, Any] | None) -> bool:
    return ((lineage_row or {}).get("name_pairing") or {}).get("paired_by") == UNATTRIBUTED_MEMBER_PAIRING


def _per_file_verdicts(manifest: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Each inspected file's raw-header record by _file_key: the unit's own preflight, then its parent's."""
    verdicts: dict[str, dict[str, Any]] = {}
    summary = (manifest.get("raw_metadata_preflight") or {}).get("summary") or {}
    for item in [*(summary.get("per_file") or []), *(manifest.get("header_verdicts_from_parent") or [])]:
        if isinstance(item, dict) and str(item.get("file") or "").strip():
            verdicts.setdefault(_file_key(str(item["file"])), item)
    return verdicts


def _inspected_files(manifest: dict[str, Any]) -> set[str]:
    """The _file_key of every input the unit's own raw-metadata preflight recorded, as a disposition read them."""
    summary = (manifest.get("raw_metadata_preflight") or {}).get("summary") or {}
    return {
        _file_key(str(item["file"]))
        for item in summary.get("per_file") or []
        if isinstance(item, dict) and str(item.get("file") or "").strip()
    }


def _acquisition_type(
    verdict: dict[str, Any] | None, declared: str, decided: str | None = None
) -> tuple[str, str, str]:
    """(acquisition_type, source, failure code) for one input; the type is '' when a code is given.

    ``decided`` is the type an applied campaign disposition decided for the input, '' where it decided none
    for an input the preflight read, and None where no disposition was applied or no preflight read the
    input. A decided type is the one the execution gate holds the input to (_decided_acquisition_by_file);
    an input the disposition read and decided none for does not run under it, and is not given the unit's
    declaration instead.
    """
    if decided is not None:
        value = decided.strip().upper()
        if value in CONSOLE_ACQUISITION_TYPES:
            return value, "campaign_disposition", ""
        return "", "", "acquisition_type_not_decided"
    value = str((verdict or {}).get("console_acquisition_type") or "").strip().upper()
    if value in CONSOLE_ACQUISITION_TYPES:
        return value, "raw_header", ""
    unit = str(declared or "").strip().upper()
    if unit in CONSOLE_ACQUISITION_TYPES:
        return unit, "unit_declaration", ""
    if unit == "DIA":
        return "", "", "acquisition_type_ambiguous"
    return "", "", "acquisition_type_unknown"


def ascii_name(value: str, fallback: str = "input") -> str:
    """An ASCII file-name stem for value: accents folded, anything else unsafe replaced by '_'."""
    folded = unicodedata.normalize("NFKD", str(value)).encode("ascii", "ignore").decode("ascii")
    folded = re.sub(r"[^A-Za-z0-9._-]+", "_", folded).strip("._-")
    return (folded or fallback)[:60]


def _digest(path: Path) -> str:
    return hashlib.sha256(str(path.resolve()).casefold().encode("utf-8")).hexdigest()[:8]


def _safe_name(value: str) -> bool:
    return bool(value) and value == value.strip(" .") and console_safe_text(value) and not any(
        character in value for character in '<>:/\\|?*'
    )


def _class_aliases(labels: list[str]) -> dict[str, str]:
    """An ASCII token for each Class label the Console could not read back, keeping the grouping.

    A label is folded to ASCII; one that folds to nothing, or to another label's token, is numbered
    instead (Class1, Class2, ... in label order). Labels that are already safe map to themselves.
    """
    distinct = sorted(set(labels))
    aliases: dict[str, str] = {}
    taken = {label.casefold() for label in distinct if console_safe_text(label)}
    number = 0
    for label in distinct:
        if console_safe_text(label):
            aliases[label] = label
            continue
        folded = class_token(
            unicodedata.normalize("NFKD", label).encode("ascii", "ignore").decode("ascii")
        )
        if not folded or folded.casefold() in taken:
            number += 1
            folded = f"Class{number}"
            while folded.casefold() in taken:
                number += 1
                folded = f"Class{number}"
        taken.add(folded.casefold())
        aliases[label] = folded
    return aliases


def build_repository_analysis_rows(
    manifest: dict[str, Any], workspace: dict[str, Any] | None = None
) -> dict[str, Any]:
    """The analysis CSV rows for one repository unit, from its manifest. Writes nothing.

    ``workspace`` is the unit's sample rows with Class projected (apply_class_proposal, or the default
    hierarchy); without it the manifest's own accepted proposal is applied. Returns the rows in the order
    expand_paths_report lists the same inputs, the failures, the counts they were checked against, and the
    inputs the lease or an applied campaign disposition excluded. A row whose input needs a Console alias
    carries it in ``console_alias`` (path, kind, target); create_console_aliases makes it.
    """
    project = manifest.get("project") or {}
    workspace = workspace if workspace is not None else _unit_workspace(manifest)
    # In the order expand_paths_report listed them, so a unit's rows keep the order they always had.
    candidates = sorted(
        {str(item) for item in manifest.get("input_candidates") or [] if str(item).strip()}, key=str.lower
    )
    lineage = manifest.get("input_lineage") if isinstance(manifest.get("input_lineage"), dict) else {}
    lineage_rows = [row for row in lineage.get("rows") or [] if isinstance(row, dict)]
    lineage_by_key = {_file_key(str(row.get("path") or "")): row for row in lineage_rows}
    # What the lease kept out of the input candidates (_exclude_undecodable_inputs) has no lineage row, only
    # one among the lineage's excluded rows, and is still the declared input and the sample it was fetched for.
    lease_excluded = {
        _file_key(str(item["path"])): (str(item["path"]), str(item.get("reason") or ""))
        for item in manifest.get("excluded_input_candidates") or []
        if isinstance(item, dict) and str(item.get("path") or "").strip()
    }
    excluded_lineage = {
        _file_key(str(row.get("path") or "")): row
        for row in lineage.get("excluded") or []
        if isinstance(row, dict) and str(row.get("path") or "").strip()
    }
    data_root = Path(str(manifest.get("input_directory") or ""))
    raw_directory = Path(str(manifest.get("raw_directory") or data_root.parent))
    typed = project_from_dict(project)
    declared = declared_analysis_inputs(typed)
    verdicts = _per_file_verdicts(manifest)
    unit_mode = str(project.get("acquisition_mode") or "")
    # The execution gate's own readings of an applied campaign disposition: the inputs it excluded, and the
    # type it decided for each input that runs. A disposition only decided (outside a campaign) is neither.
    # The lease's exclusions are the lease's whatever the disposition says.
    excluded = {
        **_campaign_excluded_inputs(manifest),
        **{key: reason for key, (_path, reason) in lease_excluded.items()},
    }
    decided_types = _decided_acquisition_by_file(manifest)
    decided_over = _inspected_files(manifest) if _applied_disposition(manifest) else set()
    # Every input the lease found, whether or not it runs, in the order expand_paths_report would list it.
    considered = sorted({*candidates, *(path for path, _reason in lease_excluded.values())}, key=str.lower)
    # Which declared input each candidate is, answered as the lease's allow-list answered it: by path, at
    # the place its archive put an archived container, else through the sample its lineage row names. An
    # mzML the lease converted from a declared mzXML is matched through that mzXML (lineage_stands_for).
    matched = (
        match_declared_inputs(
            considered,
            data_root,
            declared,
            containers=declared_archive_containers(typed, declared, manifest.get("archive_extractions")),
            samples={
                key: str(row.get("sample_id") or "") for key, row in {**excluded_lineage, **lineage_by_key}.items()
            },
            stands_for=lineage_stands_for(manifest),
        )
        if declared
        else {}
    )
    declared_of = {candidate: form for form, found in matched.items() for candidate in found}
    # The declared inputs the lease's one encoding rule left unused for a sample it ran another file of (a declaration
    # that lists one sample's file in two folders): no input, and not missing either - each is on record in its
    # sample's encoding choice (manifest.encoding_choices).
    # So is the .wiff2 a .wiff runs in place of after a Console failure (the user's decision of 2026-10-31): on record
    # in manifest.encoding_fallback, and in the .wiff's lineage row.
    fallback_sources = wiff_fallback.fallback_sources(manifest)
    unused_forms: set[str] = set()
    if declared:
        unused_paths = [
            str(data_root / str(item["path"]))
            for choice in manifest.get("encoding_choices") or []
            if isinstance(choice, dict) and choice.get("used")
            for item in choice.get("unused") or []
            if isinstance(item, dict) and str(item.get("path") or "").strip()
        ] + list(fallback_sources.values())
        if unused_paths:
            unused_forms = {
                form
                for form, found in match_declared_inputs(
                    unused_paths,
                    data_root,
                    declared,
                    containers=declared_archive_containers(typed, declared, manifest.get("archive_extractions")),
                ).items()
                if found and not matched.get(form)
            }
    stands_for = lineage_stands_for(manifest)
    # An archive member no sample row pairs with, included as an unattributed input (the lease's
    # _unattributed_members, user decision 2026-10-07): no sample row, the abstention's Class or Unattributed.
    unattributed_label = unattributed_class(manifest)
    unattributed: list[dict[str, Any]] = []

    # The sample rows by position (sample_row_index), by id, and by the names they give: their raw file's
    # and their id's, which the name-matching path has always read, and their raw file's alone, which tells
    # the rows of one sample apart.
    samples = [row for row in workspace.get("rows") or [] if isinstance(row, dict)]
    added = added_member_rows(samples)
    rows_of_id: dict[str, list[int]] = {}
    by_key: dict[str, list[int]] = {}
    file_keys: list[set[str]] = []
    for index, row in enumerate(samples):
        rows_of_id.setdefault(str(row.get("sample_id") or ""), []).append(index)
        # The names the row gives for this unit: a joined cell's own (unit_raw_file_names, R1), else its one name.
        names = unit_raw_file_names(row, typed)
        for key in metadata_match_keys(*names, row.get("sample_id", "")):
            by_key.setdefault(key, []).append(index)
        file_keys.append(metadata_match_keys(*names))

    def input_names(candidate: str, entry: dict[str, Any] | None, lineage_row: dict[str, Any] | None) -> set[str]:
        """Every name a sample row may give an input by: its own; the declared input's path and archive; the
        names its lineage row was listed under; the declared raw file the lease paired it with by a prefixed
        member name (name_pairing); and the mzXML it stands for."""
        values: list[Any] = [candidate]
        if entry:
            values.extend((entry.get("path"), entry.get("archive")))
        if lineage_row:
            values.extend(lineage_row.get("declared_names") or [])
            values.append((lineage_row.get("name_pairing") or {}).get("declared_raw_file"))
        values.append(stands_for.get(_file_key(candidate)))
        return metadata_match_keys(*(value for value in values if value))

    def sample_row(
        candidate: str, entry: dict[str, Any] | None, lineage_row: dict[str, Any] | None
    ) -> tuple[int | None, str]:
        """(the position of the sample row the input is, or None; the failure code where it is None).

        The sample: the one the Catalog attributed the input to, else the lineage's, else the one sample row
        whose file name is this input's. Stripped, as the sample rows' own ids are (scalar_text). Where
        several rows carry the sample's id, the input is the one of them whose raw file names it.
        """
        sample_id = (
            str((entry or {}).get("sample_id") or "").strip()
            or str((lineage_row or {}).get("sample_id") or "").strip()
        )
        indexes = rows_of_id.get(sample_id, []) if sample_id else []
        if len(indexes) == 1:
            return indexes[0], ""
        if indexes and entry:
            # A declared input is paired with a row as the handoff check paired it before the download: the
            # row whose raw_file is its path (or its archive's), else the one with its file name. Only an input
            # neither names is looked for by every name it has, below.
            found = rows_naming_input((entry.get("path"), entry.get("archive")), samples, indexes)
            if len(found) == 1:
                return found[0], ""
            if found:
                return None, "input_with_two_sample_rows"
        names = input_names(candidate, entry, lineage_row)
        if indexes:
            named = [index for index in indexes if file_keys[index] & names]
            if len(named) == 1:
                return named[0], ""
            return None, "input_with_two_sample_rows" if named else "sample_row_not_identified"
        if declared:
            return None, "input_without_sample"
        found = sorted({index for key in names for index in by_key.get(key, [])})
        if len(found) == 1:
            return found[0], ""
        return None, "input_with_two_sample_rows" if found else "input_without_sample"

    def described(index: int) -> str:
        """A sample row as a failure names it: its id, and its raw file where other rows share the id."""
        row = samples[index]
        sample_id = str(row.get("sample_id") or "")
        if len(rows_of_id.get(sample_id, [])) > 1:
            return f"{sample_id} ({row.get('raw_file') or 'row ' + str(index + 1)})"
        return sample_id

    failures: list[dict[str, Any]] = []
    missing_lineage: list[str] = []
    undeclared: list[str] = []
    unresolved: dict[str, list[str]] = {}
    doubled: list[str] = []
    acquisition_failures: dict[str, list[str]] = {}
    used: dict[int, str] = {}
    declared_order_files: list[str] = []
    rows: list[dict[str, Any]] = []
    excluded_inputs: list[dict[str, Any]] = []
    excluded_forms: set[str] = set()
    excluded_rows: set[int] = set()
    excluded_samples: set[str] = set()
    kept: list[str] = []
    for candidate in considered:
        key = _file_key(candidate)
        if key not in excluded:
            kept.append(candidate)
            continue
        form = declared_of.get(candidate, "")
        lineage_row = lineage_by_key.get(key) or excluded_lineage.get(key)
        sample_id = str(declared[form].get("sample_id") or "").strip() if form else ""
        sample_id = sample_id or str((lineage_row or {}).get("sample_id") or "").strip()
        index, _code = sample_row(candidate, declared.get(form) if form else None, lineage_row)
        record = {"path": candidate, "reason": excluded[key], "sample_id": sample_id}
        if index is not None:
            record["sample_raw_file"] = str(samples[index].get("raw_file") or "")
            record["sample_row_index"] = index
            excluded_rows.add(index)
        elif sample_id:
            # The row is not known, so every row of the sample is spared, as every one always was.
            excluded_samples.add(sample_id)
        excluded_inputs.append(record)
        if form:
            excluded_forms.add(form)
    # Several archives of the unit hold files of one name (archive_placement.in_own_folders): each its own number.
    own_folders = in_own_folders(metadata_entries((manifest.get("project") or {}).get("repository_metadata") or {}))

    def numbered(stems: list[str]) -> list[int]:
        """Each file's place by its name, among these files in the order listed."""
        if own_folders and len(set(stems)) < len(stems):
            return distinct_injection_order(stems)["orders"]
        listing = propose_injection_order(stems)["orders"]
        return [listing.get(stem, position) for position, stem in enumerate(stems, start=1)]

    for candidate in kept:
        path = Path(candidate)
        key = _file_key(candidate)
        lineage_row = lineage_by_key.get(key)
        if lineage_row is None:
            missing_lineage.append(path.name)
        entry: dict[str, Any] | None = None
        if declared:
            entry = declared.get(declared_of.get(candidate, ""))
            if entry is None:
                undeclared.append(path.name)

        # The sample row: sample_row says how it is found. A row two inputs name is the first one's. An
        # unattributed member has none, and that is on record rather than a failure.
        is_unattributed = _is_unattributed(lineage_row)
        index, code = (None, "") if is_unattributed else sample_row(candidate, entry, lineage_row)
        sample = samples[index] if index is not None else None
        if is_unattributed:
            pairing = (lineage_row or {}).get("name_pairing") or {}
            unattributed.append(
                {
                    "input": path.name,
                    "member_name": str(pairing.get("member_name") or path.name),
                    "sample_id": str((lineage_row or {}).get("sample_id") or "") or path.stem,
                }
            )
        elif index is None:
            unresolved.setdefault(code, []).append(path.name)
        else:
            if index in used:
                doubled.append(f"{path.name} and {Path(used[index]).name} ({described(index)})")
            used.setdefault(index, candidate)

        # A .wiff that runs in place of its .wiff2 is read through the .wiff2's header record (one acquisition).
        in_place_of = _file_key(fallback_sources[key]) if key in fallback_sources else ""
        acquisition, source, code = _acquisition_type(
            verdicts.get(key) or (verdicts.get(in_place_of) if in_place_of else None), unit_mode,
            decided_types.get(key, "" if key in decided_over or in_place_of in decided_over else None)
        )
        if code:
            acquisition_failures.setdefault(code, []).append(path.name)
        # As the Console names its outputs, and as expand_paths_report always named them: the name less its
        # last suffix, so a folder x.raw is x and a file x.mzML is x.
        stem, suffix = path.stem, path.suffix
        batch = metadata_integer(sample, BATCH_FIELDS) if sample else None
        order = metadata_integer(sample, ORDER_FIELDS) if sample and index not in added else None
        if order is not None:
            declared_order_files.append(candidate)
        if is_unattributed:
            file_type, class_id = "Sample", unattributed_label
        else:
            file_type = (_added_file_type(sample, lambda row: _csv_file_type(row, stem)) if index in added
                         else _csv_file_type(sample, stem))
            class_id = str((sample or {}).get("class_id") or "") or "Sample"
        row: dict[str, Any] = {
            "file_path": candidate,
            "file_name": stem,
            "file_type": file_type,
            "class_id": class_id,
            "acquisition_type": acquisition,
            "batch_order": batch if batch is not None else 1,
            # The order the sample row declares; the others' is their number by name (_number_by_name, below).
            "analytical_order": order,
            "factor": 1,
            "sample_id": unattributed[-1]["sample_id"] if is_unattributed else str((sample or {}).get("sample_id") or ""),
            # Which of the sample's rows this input is, by its position in the unit's sample_metadata and its
            # raw file: replicate rows share the id.
            "sample_row_index": index,
            "sample_raw_file": str((sample or {}).get("raw_file") or ""),
            # How the input was paired with that row's raw file: exactly (by its name or its declared path), or
            # by a rule the lease inferred it by (its lineage row's name_pairing). The reviewed sample TSV says it.
            "raw_file_paired_by": (
                str(((lineage_row or {}).get("name_pairing") or {}).get("paired_by") or "") or PAIRED_EXACTLY
            )
            if index is not None or is_unattributed
            else "",
            "input_path": candidate,
            "listing_order": None,
            "acquisition_type_source": source,
            "console_alias": None,
        }
        reasons = [
            reason
            for reason, safe in (("path_not_console_safe", console_safe_text(candidate)), ("name_not_console_safe", _safe_name(stem)))
            if not safe
        ]
        if reasons:
            # The vendor reader is chosen by the suffix, so the alias keeps it (.raw, .d, .mzML, .wiff).
            alias_stem = f"{ascii_name(stem)}-{_digest(path)}"
            alias_suffix = "." + ascii_name(suffix[1:], "") if suffix[1:] else ""
            row["file_name"] = alias_stem
            row["file_path"] = str(raw_directory / ALIAS_DIRECTORY / f"{alias_stem}{alias_suffix}")
            row["console_alias"] = {
                "path": row["file_path"],
                "kind": "junction" if path.is_dir() else "hardlink",
                "target": candidate,
                "reasons": reasons,
            }
        rows.append(row)
    _number_by_name(rows, added, numbered)

    # A file_name the Console writes twice (its .mdpeak and containers are named by it) is made unique by
    # the input's digest; the lineage records which name each input was given.
    names: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        names.setdefault(row["file_name"].casefold(), []).append(row)
    for group in names.values():
        if len(group) > 1:
            for row in group:
                if row["console_alias"] is None:
                    row["file_name"] = f"{row['file_name']}-{_digest(Path(row['input_path']))}"
                    row["file_name_reason"] = "file_name_not_unique"

    labels = _class_aliases([row["class_id"] for row in rows])
    class_aliases = {label: alias for label, alias in labels.items() if label != alias}
    for row in rows:
        row["class_id"] = labels.get(row["class_id"], row["class_id"])

    candidate_keys = {_file_key(item) for item in candidates}
    extra_lineage = [
        Path(str(row.get("path") or "")).name for key, row in lineage_by_key.items() if key not in candidate_keys
    ]
    if missing_lineage:
        failures.append(_failure(
            "input_without_lineage",
            f"{len(missing_lineage)} input candidate(s) have no input_lineage row, so what they are is not recorded.",
            missing_lineage,
        ))
    if extra_lineage:
        failures.append(_failure(
            "lineage_without_input",
            f"{len(extra_lineage)} input_lineage row(s) name no input candidate of this unit.",
            extra_lineage,
        ))
    if undeclared:
        failures.append(_failure(
            "input_not_declared",
            f"{len(undeclared)} input candidate(s) are none of the analysis inputs the Catalog declared.",
            undeclared,
        ))
    if declared:
        found_kept = {
            form: [item for item in found if _file_key(item) not in excluded] for form, found in matched.items()
        }
        absent = [
            str(declared[form].get("path") or form)
            for form, found in found_kept.items()
            if not found and form not in excluded_forms and form not in unused_forms
        ]
        twice = [str(declared[form].get("path") or form) for form, found in found_kept.items() if len(found) > 1]
        if absent:
            failures.append(_failure(
                "analysis_input_not_found",
                f"{len(absent)} of the {len(declared)} declared analysis inputs have no input candidate.",
                absent,
            ))
        if twice:
            failures.append(_failure(
                "analysis_input_found_twice",
                f"{len(twice)} declared analysis input(s) match more than one input candidate.",
                twice,
            ))
    # A sample row no input is, and whose input no exclusion accounts for: by the row the excluded input was
    # found to be, else, where that row is not known, by the sample's id.
    rows_without_input = [
        index
        for index, row in enumerate(samples)
        if index not in used
        and index not in excluded_rows
        and str(row.get("sample_id") or "") not in excluded_samples
    ]
    if declared:
        without_input = sorted(described(index) for index in rows_without_input)
        if without_input:
            failures.append(_failure(
                "sample_without_input",
                f"{len(without_input)} sample row(s) of the unit have no analysis input.",
                without_input,
            ))
    for code, message in (
        ("input_without_sample", "{} input(s) are named by no sample row of the unit."),
        (
            "input_with_two_sample_rows",
            "{} input(s) are named by more than one sample row of the unit, so which row each is is not stated.",
        ),
        (
            "sample_row_not_identified",
            "{} input(s) belong to a sample that several rows of the unit describe, and none of those rows "
            "names the input, so which injection it is is not stated.",
        ),
    ):
        if unresolved.get(code):
            failures.append(_failure(code, message.format(len(unresolved[code])), unresolved[code]))
    if doubled:
        failures.append(_failure(
            "sample_row_with_two_inputs",
            f"{len(doubled)} sample row(s) are named by two inputs.",
            doubled,
        ))
    for code, inputs in sorted(acquisition_failures.items()):
        if code == "acquisition_type_ambiguous":
            message = (
                f"{len(inputs)} input(s) have no acquisition type MS-DIAL can be given: their raw-header "
                "record gives no console_acquisition_type of DDA, SWATH or AIF, and the unit is declared "
                "'DIA', which is SWATH for windowed MS2 and AIF for all-ion MS2. The header has to say which."
            )
        elif code == "acquisition_type_not_decided":
            message = (
                f"{len(inputs)} input(s) have no acquisition type: the unit's applied campaign disposition "
                "read them and decided none of DDA, SWATH or AIF for them, which it does for an input that "
                "does not run, and for every input of a unit it skips or excludes."
            )
        else:
            message = (
                f"{len(inputs)} input(s) have no acquisition type: their raw-header record gives no "
                f"console_acquisition_type of DDA, SWATH or AIF, and the unit's declared mode "
                f"{unit_mode or 'Unknown'!r} is none of them."
            )
        failures.append(_failure(code, message, inputs))

    alias_root = raw_directory / ALIAS_DIRECTORY
    if any(row["console_alias"] for row in rows) and not console_safe_text(str(alias_root)):
        failures.append(_failure(
            "console_alias_unsafe_location",
            "Inputs need an ASCII-safe alias, and the unit's raw directory itself is not one the Console "
            "can read, so no alias inside it can be.",
            [Path(row["input_path"]).name for row in rows if row["console_alias"]],
        ))
    if not rows:
        failures.append(_failure(
            "no_analysis_input",
            "No input of the unit is left to analyse"
            + (f": all {len(excluded_inputs)} were excluded (excluded_inputs)." if excluded_inputs else "."),
            [Path(item["path"]).name for item in excluded_inputs],
        ))
    unused_rows = [] if declared else rows_without_input
    unused_samples = sorted(str(samples[index].get("sample_id") or "") for index in unused_rows)
    # What runs is said beside what does not: how many of the unit's sample rows have an input, and every
    # input whose raw file a rule of the lease inferred. Neither stops the CSV; both travel with it.
    inferred = []
    for row in rows:
        if row["raw_file_paired_by"] in ("", PAIRED_EXACTLY, UNATTRIBUTED_MEMBER_PAIRING):
            continue
        lineage_row = lineage_by_key.get(_file_key(row["input_path"])) or {}
        pairing = lineage_row.get("name_pairing") or {}
        # An input the one encoding rule used for a sample whose row a rule paired through another of its files
        # (2026-10-09, clause 4; its encoding_choice.stands_for is the member the rule paired) is listed with that
        # pairing as it was made, by that member, and with the file the rule used (encoding_used), as the manifest's
        # input_name_pairings.paired lists it: the input itself was paired by no rule (review of PR #69, ia-final).
        choice = lineage_row.get("encoding_choice") if isinstance(lineage_row.get("encoding_choice"), dict) else {}
        member = str(pairing.get("member_name") or "")
        stands_in = bool(member and choice.get("stands_for") and choice.get("used")) and (
            Path(str(choice["stands_for"])).name.casefold() == member.casefold()
        )
        inferred.append(
            {
                "input": Path(row["input_path"]).name,
                "sample_id": row["sample_id"],
                "sample_raw_file": row["sample_raw_file"],
                **{
                    key: pairing[key]
                    for key in ("declared_raw_file", "member_name", "paired_by", "key")
                    if key in pairing
                },
                **({"encoding_used": str(choice["used"])} if stands_in else {}),
            }
        )
    warnings = []
    if unused_rows:
        warnings.append(PARTIAL_SAMPLE_COVERAGE_WARNING)
    if inferred:
        warnings.append(INFERRED_PAIRING_WARNING)
    if unattributed:
        warnings.append(UNATTRIBUTED_MEMBERS_WARNING)
    # Each declared per-sample archive that held its sample in several folders, which are copies: the lease used one
    # and left the others unused (the user's decision of 2026-10-15), always on record with the CSV.
    archive_copies = [
        {
            "declared_path": str(item.get("declared_path") or ""),
            "used": [str(path) for path in item.get("inputs") or []],
            "copies_unused": [str(path) for path in item.get("copies_unused") or []],
            "copy_rule": str(item.get("copy_rule") or ""),
        }
        for item in manifest.get("declared_archive_inputs") or []
        if isinstance(item, dict) and item.get("copies_unused")
    ]
    if archive_copies:
        warnings.append(DECLARED_ARCHIVE_COPIES_WARNING)
    # The .wiff that run in place of their .wiff2 after a Console failure (2026-10-31), always on record with the CSV.
    fallback = wiff_fallback.fallback_record(manifest)
    if fallback:
        warnings.append(wiff_fallback.WIFF_FALLBACK_WARNING)
    applied = _applied_disposition(manifest)
    as_swath = applied.get("aif_run_as_swath") if applied.get("disposition") == "run" else None
    multi_ce = applied.get("aif_multi_ce_run") if applied.get("disposition") == "run" else None
    return {
        "schema": SCHEMA,
        "built_from": "input_lineage",
        "rows": rows,
        "failures": failures,
        "counts": {
            "input_candidates": len(candidates),
            "input_lineage_rows": len(lineage_rows),
            "declared_analysis_inputs": len(declared),
            "sample_rows": len(samples),
            "rows": len(rows),
        },
        "declared_order_files": declared_order_files,
        "class_id_aliases": class_aliases,
        # Where the Catalog declared no inputs (an archive unit), a sample row the download did not deliver
        # is said here rather than failed: its inputs are found after the download, by name.
        "samples_without_input": unused_samples,
        # The same rows, each by its position and raw file, since replicate rows share a sample id.
        "sample_rows_without_input": [
            {
                "sample_row_index": index,
                "sample_id": str(samples[index].get("sample_id") or ""),
                "raw_file": str(samples[index].get("raw_file") or ""),
            }
            for index in unused_rows
        ],
        # The inputs the lease or the applied campaign disposition excluded, with the reasons and their samples.
        "excluded_inputs": excluded_inputs,
        "aliases": [row["console_alias"] for row in rows if row["console_alias"]],
        "acquisition_types": sorted({row["acquisition_type"] for row in rows if row["acquisition_type"]}),
        # The sample rows with an input in this CSV, of all the unit's rows: ST001264's 3 of 31.
        "sample_row_coverage": {
            "sample_rows": len(samples),
            "with_input": len({row["sample_row_index"] for row in rows if row["sample_row_index"] is not None}),
            "without_input": len(rows_without_input),
        },
        "inferred_name_pairings": inferred,
        # Archive members no sample row pairs with, run as unattributed inputs (2026-10-07), and the Class their
        # rows take.
        "unattributed_inputs": unattributed,
        "unattributed_class": unattributed_label if unattributed else "",
        # The applied disposition's AIF-as-SWATH record, where the rows' SWATH is a header's AIF (2026-10-07).
        **({"aif_run_as_swath": dict(as_swath)} if isinstance(as_swath, dict) else {}),
        # The applied disposition's multi-energy AIF record, where the rows' AIF has more than one MS2 collision
        # energy and the Console it was decided for has MsdialWorkbench#825. The Console reads the energies from
        # the data; the column says AIF and nothing more.
        **({"aif_multi_ce_run": dict(multi_ce)} if isinstance(multi_ce, dict) else {}),
        # The declared archives whose copies in other folders the lease left unused (2026-10-15), only where one was.
        **({"declared_archive_copies": archive_copies} if archive_copies else {}),
        # The rule and the swaps of a unit that runs on its .wiff in place of its .wiff2 (wiff_fallback), only where one does.
        **({"encoding_fallback": {"rule": fallback.get("rule"), "swaps": wiff_fallback.swap_summary(fallback)}}
           if fallback else {}),
        "warnings": warnings,
    }


# THE ATTRIBUTION COVERAGE GATE (the author's decision of 2026-11-15). Metabolomics Workbench ST002512's negative unit
# 9d1e8e566ba00ff0be25 declared 110 sample rows. Its rows name both polarities' files in one cell, which no rule then
# read, and the leading-identifier fallback admitted five blank injections, whose cells alone named no positive file.
# The unit ran on those five, was marked done, and its raw data were deleted: a success that analysed 5% of its samples.
#
# The lease's attribute stage now asks how many of the unit's analytical sample rows attribution gave an input
# (attribution_coverage), and refuses the unit before anything runs when:
# - fewer than ATTRIBUTION_COVERAGE_MINIMUM of its analytical rows were admitted (ATTRIBUTION_COVERAGE_BELOW_MINIMUM);
# - it admitted no row of a biological sample where the unit declares some, only blanks, QCs or standards
#   (ATTRIBUTION_ADMITTED_NO_SAMPLE);
# - fewer than the minimum of its biological sample rows were admitted, however many QC rows were
#   (ATTRIBUTION_SAMPLE_COVERAGE_BELOW_MINIMUM: 20 QCs and 1 of 20 samples is no unit);
# - none of its rows is a biological sample's of its own polarity, some are another unit's, it admitted inputs, and
#   either a row of another unit is a biological sample's or it admitted an input no row of its own declares (another
#   unit's row's file, or an unattributed member that is no blank or QC), whatever blank, QC or standard rows it also
#   lists: a Catalog mis-assignment (ATTRIBUTION_NO_ROWS_OF_THE_UNIT_POLARITY: ST004800's positive units carrying the
#   negative archive; a unit whose every sample row is the other polarity's would otherwise run on its blanks);
# - it admitted the file of a row that is another unit's, however many of its own samples it also admitted
#   (ATTRIBUTION_ADMITTED_ANOTHER_UNITS_INPUTS: one positive sample row would otherwise carry ten negative files into
#   the run), the file being that unit's by evidence of its own: its row's attribute, or its own name or folders
#   stating another polarity or chromatography; a row of another unit whose file the unit did not admit, or whose file
#   states nothing of the kind, is only not counted;
# - it admitted blanks only, with no analytical row (ATTRIBUTION_ADMITTED_NO_SAMPLE, as for blanks, QCs or standards);
# - its rows could not be built to be counted (ATTRIBUTION_COVERAGE_NOT_COMPUTED): never a pass for want of a verdict.
# The rows counted are the unit's own polarity's: a row whose names state only another polarity by a token of their own,
# or whose names state none and whose own attribute does (_row_attribute_statement), or a joined cell all of whose names
# are another unit's (sample_raw_file_reading), is another unit's row, each listed with why; a blank row is no analytical row. A row is admitted when an input the analysis CSV would give it, or one the
# lease excluded for what it holds (an undecodable mzML, a fragmentation method other than CID/HCD), is its; the record
# also gives the share actually analysed (analysed_ratio). An unattributed input of a unit-scoped archive (the user's
# decision of 2026-10-07: the unit's own run, with no row) counts as an admitted file, a blank or QC never; where the rows
# alone fall short and such inputs make up the gap, the unit passes with the warning
# ATTRIBUTION_ROWS_BELOW_MINIMUM_WARNING (whether that should refuse is the author's ruling, still open). A unit with no
# sample rows is recorded and not judged: the gate changes nothing for a unit whose declared rows are unknown or zero.
#
# 0.5: conservative. The triage's partial cases that are right to run lose a row or two to repository typos (ST003576
# 18 of 20, ST005105 17 of 18), while the misfire it was written for admitted 5%; on stage3b's done units every pass was
# at 0.9 or more and every refusal a real short run. Below half, the unit's samples are more missing than present, which
# no Class or contrast survives.
ATTRIBUTION_COVERAGE_MINIMUM = 0.5
ATTRIBUTION_COVERAGE_RULE = "attribution_coverage_2026_11_15"
ATTRIBUTION_COVERAGE_BELOW_MINIMUM = "attribution_coverage_below_minimum"
ATTRIBUTION_ADMITTED_NO_SAMPLE = "attribution_admitted_only_blanks_qc_or_standards"
ATTRIBUTION_SAMPLE_COVERAGE_BELOW_MINIMUM = "attribution_sample_coverage_below_minimum"
ATTRIBUTION_NO_ROWS_OF_THE_UNIT_POLARITY = "attribution_no_rows_of_the_unit_polarity"
ATTRIBUTION_ADMITTED_ANOTHER_UNITS_INPUTS = "attribution_admitted_another_units_inputs"
ATTRIBUTION_COVERAGE_NOT_COMPUTED = "attribution_coverage_not_computed"
ATTRIBUTION_COVERAGE_NOT_EVALUATED = "not_evaluated"
# Every reason the gate refuses a unit for (a campaign runner records each as a terminal failure, not a retry).
# 0.5.69 adds the curated selection's refusals before download, its header reconciliation's hold, and the cross-unit
# check's refusals (msdial_app.curated_selection): each is final for the inputs as they are, never a retry.
ATTRIBUTION_COVERAGE_REFUSALS = frozenset(
    {
        ATTRIBUTION_COVERAGE_BELOW_MINIMUM,
        ATTRIBUTION_ADMITTED_NO_SAMPLE,
        ATTRIBUTION_SAMPLE_COVERAGE_BELOW_MINIMUM,
        ATTRIBUTION_NO_ROWS_OF_THE_UNIT_POLARITY,
        ATTRIBUTION_ADMITTED_ANOTHER_UNITS_INPUTS,
        ATTRIBUTION_COVERAGE_NOT_COMPUTED,
        *CURATED_SELECTION_REFUSALS,
        TRIAGE_HEADER_DISAGREEMENT,
        *CROSS_UNIT_REFUSALS,
    }
)
# The warning a passed unit carries where its rows alone are below the minimum and unattributed inputs made up the gap.
ATTRIBUTION_ROWS_BELOW_MINIMUM_WARNING = "attribution_rows_below_minimum_unattributed_inputs_counted"
# How many rows the record lists by name (each list is counted in full beside it).
_COVERAGE_LISTED = 100
# Blank and QC names the gate reads beyond file_type_for's (review of 0.5.67: ST002512's admitted blanks were
# Neg_bk_1.raw and Bk_1(1).raw, typed Sample). Whole tokens of a name, between non-alphanumerics, compared without case.
_COVERAGE_BLANK_TOKEN = re.compile(r"^(?:bk|blk|blnk|blank|blanks)\d*$")
_COVERAGE_QC_TOKEN = re.compile(r"^(?:qc|iqc|pqc|sqc|tqc|pool|pooled|nist|srm|srm1950|nist1950)\d*$")


def _coverage_file_type(text: str) -> str:
    """Blank, QC or Sample for a name or sample id as the gate reads it: file_type_for, and then its whole tokens
    (_COVERAGE_BLANK_TOKEN, _COVERAGE_QC_TOKEN), so Bk_1, BK1, QC01, IQC_Neg_Start, Pool_3 and SRM1950 are no samples."""
    stem = Path(text).stem if Path(text).suffix else text
    found = file_type_for(stem)
    if found != "Sample":
        return found
    tokens = [token for token in re.split(r"[^0-9a-z]+", str(stem).casefold()) if token]
    if any(_COVERAGE_BLANK_TOKEN.match(token) for token in tokens):
        return "Blank"
    if any(_COVERAGE_QC_TOKEN.match(token) for token in tokens):
        return "QC"
    return "Sample"


def _row_file_type(row: dict[str, Any], names: list[str]) -> str:
    """Sample, Blank, QC or Standard for a sample row, as the analysis CSV types its input: the row's own fields
    (infer_analysis_file_type), else its sample id's and its names' tokens (_coverage_file_type)."""
    inferred = infer_analysis_file_type(row)
    if inferred != "Sample":
        return inferred
    for text in (str(row.get("sample_id") or ""), *names):
        found = _coverage_file_type(text)
        if found != "Sample":
            return found
    return "Sample"


# A ROW'S OWN STATEMENT OF ITS MODE (verification of 0.5.67's gate on stage3b). The Catalog attaches a study's whole
# sample table to every analysis that shares its archive, and some tables say each row's chromatography and polarity in
# an attribute of its own: ST004606's "Chromatography ion mode" (HILIC POS, RP NEG, ...), whose file names state
# nothing, so each of its four units ran 56 HILIC and 52 RP files; ST002796's and ST002798's "Mode" (C18 Negative, HILIC
# Positive, ...); MetaboLights' Parameter Value[Scan polarity] and [Column type]. Such an attribute is the depositor's
# statement for that row, read as the row's own where its names state nothing. Only these attribute names are read
# (casefolded, an ISA Parameter Value[...] or Factor Value[...] unwrapped); "both", "alternating", "switching" or "mixed"
# states no polarity.
_ROW_MODE_ATTRIBUTES = frozenset(
    {
        "mode", "polarity", "scan polarity", "ion polarity", "ion mode", "ionization mode", "ionisation mode",
        "ms ionization mode", "ms ion mode", "ms mode", "chromatography ion mode", "chromatography mode",
        "chromatography", "column type",
    }
)
_ROW_ATTRIBUTE_WRAPPER = re.compile(r"^(?:parameter value|factor value|characteristics|comment)\s*\[(?P<name>.*)\]$")
_ROW_MODE_BOTH_TOKENS = frozenset({"both", "alternating", "switching", "mixed"})
# Why a row is another unit's where its own attribute says so (_row_attribute_statement): its inputs are that other
# unit's whatever their names state.
ROW_ATTRIBUTE_STATES_ANOTHER_POLARITY = "row_attribute_states_another_polarity"
ROW_ATTRIBUTE_STATES_ANOTHER_CHROMATOGRAPHY = "row_attribute_states_another_chromatography"
_ROW_ATTRIBUTE_REASONS = frozenset({ROW_ATTRIBUTE_STATES_ANOTHER_POLARITY, ROW_ATTRIBUTE_STATES_ANOTHER_CHROMATOGRAPHY})


def _row_attribute_statement(row: dict[str, Any]) -> tuple[set[str], set[str]]:
    """(the polarities, the chromatographies) a sample row's own attributes state (_ROW_MODE_ATTRIBUTES): "HILIC POS"
    gives ({Positive}, {HILIC}), "C18 Negative" ({Negative}, {RP}), "reverse phase" or "ODS" (set(), {RP})."""
    from .repository_reanalysis import POLARITY_NAME_TOKENS

    polarities: set[str] = set()
    chromatographies: set[str] = set()
    values = row.get("values") if isinstance(row.get("values"), dict) else {}
    for key, value in values.items():
        name = re.sub(r"\s+", " ", str(key or "")).strip().casefold()
        wrapped = _ROW_ATTRIBUTE_WRAPPER.match(name)
        if wrapped:
            name = wrapped.group("name").strip()
        if name not in _ROW_MODE_ATTRIBUTES:
            continue
        text = str(value or "").casefold()
        tokens = {token for token in re.split(r"[^0-9a-z]+", text) if token}
        if not tokens & _ROW_MODE_BOTH_TOKENS:
            polarities.update(POLARITY_NAME_TOKENS[token] for token in tokens if token in POLARITY_NAME_TOKENS)
        if "hilic" in text:
            chromatographies.add("HILIC")
        if "revers" in text or tokens & {"rp", "rplc", "c18", "c8", "ods"}:
            chromatographies.add("RP")
    return polarities, chromatographies


def _path_under(path: str, root: str) -> str:
    """A path below a root, '/'-separated, compared without case; its name alone where it is not below the root."""
    text = str(path or "").replace("\\", "/")
    base = str(root or "").replace("\\", "/").rstrip("/")
    if base and text.casefold().startswith(base.casefold() + "/"):
        return text[len(base) + 1:]
    return text.rsplit("/", 1)[-1]


def _input_statement(path: str, root: str, *, polarity_named: bool, joined: bool) -> tuple[set[str], set[str]]:
    """(the polarities, the chromatographies) an admitted input states of itself: by its own name's tokens, and where
    its name states nothing, by its folders below the data root (_path_under) too. ``joined``: read as a joined cell's
    name is (_joined_name_reading: compounds and a trailing marker), for an input paired with such a row."""
    from .repository_reanalysis import _joined_name_reading, name_chromatographies, name_polarities

    name = Path(str(path)).name
    if joined:
        polarities, chromatographies = _joined_name_reading(name, polarity_named=polarity_named)
    else:
        polarities, chromatographies = set(name_polarities(name, polarity_named=polarity_named)), name_chromatographies(name)
    if not polarities or not chromatographies:
        below = _path_under(path, root)
        if not polarities:
            polarities = set(name_polarities(below, polarity_named=polarity_named))
        if not chromatographies:
            chromatographies = name_chromatographies(below)
    return set(polarities), set(chromatographies)


def split_names(row: dict[str, Any]) -> list[str]:
    """Every name a row's raw_file cell gives, unfiltered (split_joined_raw_file)."""
    from .repository_reanalysis import split_joined_raw_file

    return split_joined_raw_file(row.get("raw_file"))[0]


def attribution_coverage(
    manifest: dict[str, Any], *, minimum: float = ATTRIBUTION_COVERAGE_MINIMUM
) -> dict[str, Any]:
    """How many of a unit's analytical sample rows its attribution gave an input, and whether that is enough.

    ``manifest`` is the unit's manifest, or the lease's view of it at the attribute stage (project, input_candidates,
    input_lineage, excluded_input_candidates, input_directory, raw_directory, archive_extractions, encoding_choices).
    Returns the record the lease writes as manifest.attribution_coverage: status passed, refused or not_evaluated; the
    reason code; the counts (sample_rows, added_member_rows where a curated selection adds members beside its kept rows
    (0.5.90: inputs of the run, in none of the other counts), rows_of_another_unit with why for each,
    inputs_of_another_units_rows (the inputs paired with such a row), blank_rows, declared_rows,
    admitted_rows, ratio, row_ratio, analysed_ratio, sample_rows_declared, sample_rows_admitted, sample_ratio);
    admitted_by, the rule that admitted each input, counted, and inputs, each input with its row and that rule; the
    declared rows left without an input; the joined cells refused; and warnings. See the notes above
    ATTRIBUTION_COVERAGE_MINIMUM.
    """
    from .repository_reanalysis import (
        JOINED_NAMES_ANOTHER_UNIT,
        _sample_id_polarities,
        name_chromatographies,
        names_state_polarity,
        rows_name_files_by_polarity,
        sample_raw_file_reading,
        unit_chromatography,
    )

    project = manifest.get("project") or {}
    typed = project_from_dict(project)
    polarity = str(typed.ion_mode or "").strip().capitalize()
    polarity = polarity if polarity in {"Positive", "Negative"} else ""
    record: dict[str, Any] = {
        "rule": ATTRIBUTION_COVERAGE_RULE,
        "minimum": minimum,
        "status": ATTRIBUTION_COVERAGE_NOT_EVALUATED,
        "reason": "",
        "unit_polarity": polarity or None,
        "unit_chromatography": unit_chromatography(typed) or None,
        "warnings": [],
    }
    if not typed.analysis_unit_id:
        record["reason"] = "not_an_analysis_unit"
        return record
    try:
        built = build_repository_analysis_rows(manifest)
        samples = [row for row in _unit_workspace(manifest).get("rows") or [] if isinstance(row, dict)]
        reassignments = {_file_key(path): claim for path, claim in reassigned_inputs(manifest, built["rows"]).items()}
    except (KeyError, TypeError, AttributeError, ValueError, OSError) as error:
        if not typed.sample_metadata:
            record.update(reason="no_sample_rows", message=str(error) or type(error).__name__)
            return record
        # The unit declares rows, and they could not be counted: a refusal, never a pass for want of a verdict.
        record.update(
            status="refused",
            reason=ATTRIBUTION_COVERAGE_NOT_COMPUTED,
            message=(
                f"The attribution coverage of analysis unit {typed.analysis_unit_id} could not be computed "
                f"({type(error).__name__}: {error}); refusing to run the unit without it "
                f"({ATTRIBUTION_COVERAGE_NOT_COMPUTED})."
            ),
        )
        return record
    covered = {int(row["sample_row_index"]) for row in built["rows"] if row.get("sample_row_index") is not None}
    analysed = set(covered)
    excluded_rows = {
        int(item["sample_row_index"])
        for item in built.get("excluded_inputs") or []
        if item.get("sample_row_index") is not None
    }
    covered |= excluded_rows
    # ADDED MEMBERS BESIDE KEPT ROWS ARE NOT DECLARED ROWS (0.5.90). A curated selection gives each a sample row, always
    # with its input, so counted as declared they would lift the share of a unit that lacks its own samples. Their names
    # do not decide how the unit's own rows are read either. Each is still read itself: a file that states another
    # polarity by name is another unit's, whoever added it.
    added = added_member_rows(samples)
    another_unit: list[dict[str, Any]] = []
    another_by_joined = 0
    blanks: list[int] = []
    declared: list[int] = []
    types: dict[int, str] = {}
    reassigned_reasons: dict[int, str] = {}
    another_types: dict[int, str] = {}
    joined_rows = 0
    joined_refused: list[dict[str, Any]] = []
    # A sample id's pos/neg token beside a control, ctrl, blank or QC token is a polarity only where the ids name
    # polarities elsewhere, as the names' readers read one (name_polarities).
    ids_named = names_state_polarity(
        str(row.get("sample_id") or "") for index, row in enumerate(samples) if index not in added
    )
    # A row whose one name (or its attribute) states another chromatography is another unit's only where the unit's rows
    # state two by the same kind of statement (ST002330's RP unit lists HILIC-RN1-neg.mzXML beside C18-RN1-neg.mzXML),
    # or one that is not the unit's by HILIC or by an attribute (below); elsewhere "RP" may be a sample's code.
    chromatography = unit_chromatography(typed)
    # What each row's own attributes state (_row_attribute_statement). A row's attribute outweighs a name that states
    # only RP, which may be a sample's code (a HILIC unit's RP_1.raw, C8_1.raw or P1_C18_1.raw beside Column type HILIC:
    # verification of 00c3562); a name's HILIC, which no sample code states, is read before it.
    attributes = [_row_attribute_statement(row) for row in samples]
    row_chromatographies: dict[str, tuple[set[str], str]] = {}
    # What the rows state by each kind of statement, every row's counted whichever its own reading takes.
    stated_by_source: dict[str, set[str]] = {
        "raw_file_states_another_chromatography": set(), ROW_ATTRIBUTE_STATES_ANOTHER_CHROMATOGRAPHY: set()
    }
    for index, row in enumerate(samples):
        if index in added:
            continue
        names = split_names(row)
        stated_by_name = name_chromatographies(names[0]) if len(names) == 1 else set()
        stated_by_attribute = attributes[index][1] if len(names) <= 1 else set()
        stated_by_source["raw_file_states_another_chromatography"].update(stated_by_name)
        stated_by_source[ROW_ATTRIBUTE_STATES_ANOTHER_CHROMATOGRAPHY].update(stated_by_attribute)
        if stated_by_name and ("HILIC" in stated_by_name or not stated_by_attribute):
            row_chromatographies[str(index)] = (stated_by_name, "raw_file_states_another_chromatography")
        elif stated_by_attribute:
            row_chromatographies[str(index)] = (stated_by_attribute, ROW_ATTRIBUTE_STATES_ANOTHER_CHROMATOGRAPHY)
    rows_state = {item for stated, _source in row_chromatographies.values() for item in stated}
    # Or where the rows state one chromatography that is not the unit's, by a statement no sample code makes: HILIC, or
    # a row's attribute (ST002796's RP unit's aif-pos part held 3 rows, each named for HILIC positive, and ran them).
    one_not_the_units = (
        bool(rows_state) and chromatography not in rows_state
        and (rows_state == {"HILIC"} or any(
            source == ROW_ATTRIBUTE_STATES_ANOTHER_CHROMATOGRAPHY for _stated, source in row_chromatographies.values()
        ))
    )
    # Two chromatographies are read by the kind of statement that states both: names' two for the rows read by name,
    # attributes' two for those read by attribute. Other rows' HILIC attributes never read a name's RP code.
    read_by_source = {
        source: bool(chromatography) and (len(stated) > 1 or one_not_the_units)
        for source, stated in stated_by_source.items()
    }
    read_chromatography = any(read_by_source.values())

    def file_type(index: int, row: dict[str, Any], reading: dict[str, Any]) -> str:
        names = list(reading["names"]) or split_names(row)
        if index in added:
            return _added_file_type(row, lambda item: _row_file_type(item, names))
        return _row_file_type(row, names)

    for index, row in enumerate(samples):
        reading = sample_raw_file_reading(row, typed)
        sample_id = str(row.get("sample_id") or "")
        why = ""
        if reading["joined"]:
            joined_rows += 1
            if reading["reason"] and reading["reason"] != JOINED_NAMES_ANOTHER_UNIT:
                joined_refused.append(
                    {
                        "sample_row_index": index,
                        "sample_id": sample_id,
                        "raw_file": str(row.get("raw_file") or ""),
                        "reason": reading["reason"],
                        "names": list(reading.get("candidates") or []),
                        **({"read_whole": True} if reading.get("legacy_name") else {}),
                    }
                )
            if reading["reason"] == JOINED_NAMES_ANOTHER_UNIT:
                why = JOINED_NAMES_ANOTHER_UNIT
                another_by_joined += 1
        elif polarity:
            stated = set(reading["polarities"])
            source = "raw_file_states_another_polarity"
            real = [name for name in reading["names"] if not name.startswith(".") and ":" not in name]
            if not stated and attributes[index][0]:
                stated = set(attributes[index][0])
                source = ROW_ATTRIBUTE_STATES_ANOTHER_POLARITY
            if not stated:
                # Glued run numbers (b1_neg1) are read only for a row that names no file of its own (".RAW").
                stated = _sample_id_polarities(sample_id, polarity_named=ids_named, glued=not real)
                source = "sample_id_states_another_polarity"
            if stated and polarity not in stated:
                why = source
        if not why and not reading["joined"] and read_chromatography:
            stated_chromatographies, source = row_chromatographies.get(str(index)) or (set(), "")
            if (
                stated_chromatographies and read_by_source.get(source)
                and chromatography not in stated_chromatographies
            ):
                why = source
        if why:
            if any(r.get("sample_row_index") == index and _file_key(str(r.get("input_path") or "")) in reassignments
                   for r in built["rows"]):
                reassigned_reasons[index] = why
                types[index] = file_type(index, row, reading)
                (blanks if types[index] == "Blank" else declared).append(index)
                continue
            another_unit.append({"sample_row_index": index, "sample_id": sample_id, "reason": why})
            another_types[index] = file_type(index, row, reading)
            continue
        types[index] = file_type(index, row, reading)
        if index not in added:
            (blanks if types[index] == "Blank" else declared).append(index)
    admitted = [index for index in declared if index in covered]
    samples_declared = [index for index in declared if types[index] == "Sample"]
    samples_admitted = [index for index in samples_declared if index in covered]
    # An unattributed input of a unit-scoped archive (the user's decision of 2026-10-07) is an admitted analysis file
    # with no row: counted by its own name's type, a blank or QC never.
    unattributed = [
        _coverage_file_type(Path(str(row["input_path"])).stem)
        for row in built["rows"]
        if row.get("raw_file_paired_by") == UNATTRIBUTED_MEMBER_PAIRING
    ]
    unattributed_counted = [kind for kind in unattributed if kind not in {"Blank", "QC"}]
    # The inputs no row of the unit's own declares: those the analysis CSV pairs with a row of another unit, and those
    # with no row at all but an unattributed blank or QC member of a unit-scoped archive (counted nowhere, as above).
    another_reasons = {**reassigned_reasons,
                       **{int(item["sample_row_index"]): str(item["reason"]) for item in another_unit}}
    own_rows = {*declared, *blanks, *added}
    input_root = str(manifest.get("input_directory") or "")
    inputs_named = rows_name_files_by_polarity(typed)

    def states_another_unit(row: dict[str, Any]) -> bool:
        """Whether an input paired with a row of another unit is that unit's file by evidence of its own: the row's own
        attribute says so, or the input's own name (or, where its name is silent, its folders) states another polarity
        or chromatography. A row read as another unit's only by a token its file does not carry (a sample id's
        HIV_neg_1 beside the file H3.raw) never makes the file another unit's (verification of f0084e2)."""
        reason = another_reasons[int(row["sample_row_index"])]
        if reason in _ROW_ATTRIBUTE_REASONS:
            return True
        joined = reason == JOINED_NAMES_ANOTHER_UNIT
        stated_polarities, stated_chromatographies = _input_statement(
            str(row["input_path"]), input_root, polarity_named=inputs_named, joined=joined
        )
        if polarity and stated_polarities and polarity not in stated_polarities:
            return True
        return bool(
            chromatography and (read_chromatography or joined) and stated_chromatographies
            and chromatography not in stated_chromatographies
        )

    another_inputs = [
        row for row in built["rows"]
        if row.get("sample_row_index") is not None and int(row["sample_row_index"]) in another_reasons
        and _file_key(str(row.get("input_path") or "")) not in reassignments
        and states_another_unit(row)
    ]

    def input_type(row: dict[str, Any]) -> str:
        """An input's type as the gate reads it: its own row's, else its own name's (an unattributed member's)."""
        if row.get("sample_row_index") is not None and int(row["sample_row_index"]) in types:
            return types[int(row["sample_row_index"])]
        if row.get("raw_file_paired_by") == UNATTRIBUTED_MEMBER_PAIRING:
            return _coverage_file_type(Path(str(row["input_path"])).stem)
        return str(row.get("file_type") or "") or _coverage_file_type(Path(str(row["input_path"])).stem)

    undeclared_inputs = [
        row for row in built["rows"]
        if (row.get("sample_row_index") is None
            and not (row.get("raw_file_paired_by") == UNATTRIBUTED_MEMBER_PAIRING
                     and input_type(row) in {"Blank", "QC"}))
        or (row.get("sample_row_index") is not None and int(row["sample_row_index"]) not in own_rows)
    ]
    # Rows of another unit that are biological samples' (typed as the unit's own rows are, _row_file_type).
    another_samples = [index for index, kind in another_types.items() if kind == "Sample"]
    unattributed_samples = len([kind for kind in unattributed_counted if kind == "Sample"])
    admitted_count = len(admitted) + len(unattributed_counted)

    def share(part: int, whole: int) -> float | None:
        return round(min(1.0, part / whole), 4) if whole else None

    ratio = share(admitted_count, len(declared))
    row_ratio = share(len(admitted), len(declared))
    sample_ratio = share(len(samples_admitted) + unattributed_samples, len(samples_declared))
    inputs = [
        {
            "input": Path(str(row["input_path"])).name,
            "sample_id": str(row.get("sample_id") or ""),
            "sample_row_index": row.get("sample_row_index"),
            "file_type": types.get(row["sample_row_index"], str(row.get("file_type") or ""))
            if row.get("sample_row_index") is not None
            else str(row.get("file_type") or ""),
            "admitted_by": str(row.get("raw_file_paired_by") or "") or "no_sample_row",
        }
        for row in built["rows"]
    ]
    without = [
        {
            "sample_row_index": index,
            "sample_id": str(samples[index].get("sample_id") or ""),
            "raw_file": str(samples[index].get("raw_file") or ""),
        }
        for index in declared
        if index not in covered
    ]
    record.update(
        sample_rows=len(samples) - len(added),
        **({"added_member_rows": len(added)} if added else {}),
        rows_of_another_unit=len(another_unit),
        rows_of_another_unit_listed=another_unit[:_COVERAGE_LISTED],
        inputs_of_another_units_rows=len(another_inputs),
        blank_rows=len(blanks),
        declared_rows=len(declared),
        admitted_rows=len(admitted),
        ratio=ratio,
        row_ratio=row_ratio,
        analysed_ratio=share(len([index for index in declared if index in analysed]), len(declared)),
        sample_rows_declared=len(samples_declared),
        sample_rows_admitted=len(samples_admitted),
        sample_ratio=sample_ratio,
        rows_admitted_by_an_excluded_input=len([index for index in admitted if index in excluded_rows]),
        unattributed_inputs=len(unattributed),
        unattributed_inputs_counted=len(unattributed_counted),
        admitted_by=dict(sorted(Counter(item["admitted_by"] for item in inputs).items())),
        inputs=inputs,
        rows_without_input=without[:_COVERAGE_LISTED],
        rows_without_input_count=len(without),
        **({"person_member_reassignments": [
            {"input": Path(path).name, "row_index": claim["row_index"], "member_path": claim["member_path"],
             "archive": claim["archive"], "question_decision_id": claim["question_decision_id"],
             "person_answer": claim["person_answer"]}
            for path, claim in sorted(reassignments.items())
        ]} if reassignments else {}),
    )
    if joined_rows:
        record["joined_raw_files"] = {
            "rows": joined_rows,
            "rows_of_another_unit": another_by_joined,
            "refused": joined_refused[:_COVERAGE_LISTED],
            "refused_count": len(joined_refused),
        }
    if not samples:
        record["reason"] = "no_sample_rows"
        return record
    if another_unit and not samples_declared and built["rows"] and (undeclared_inputs or another_samples):
        # No biological sample row of the unit's own, rows of another unit, inputs admitted, and either a row of another
        # unit is a biological sample's or an input was admitted that no row of the unit's own declares: a Catalog
        # mis-assignment, whatever blank, QC or standard rows the unit also lists (independent check of 0.5.67: one
        # Blank1.raw or QC1.raw row let a positive unit run on its S1_neg.raw rows' files; verification of f0084e2: with
        # those files absent, it ran on its blanks or QCs alone). Only a stray blank or QC row of another unit whose file
        # was not admitted refuses nothing: the unit runs on its own rows' files.
        record.update(
            status="refused",
            reason=ATTRIBUTION_NO_ROWS_OF_THE_UNIT_POLARITY,
            message=(
                f"None of the {record['sample_rows']} sample rows of analysis unit {typed.analysis_unit_id} is a "
                f"biological sample's of its own polarity ({polarity or 'unstated'}): {len(another_unit)} are another "
                f"unit's ({len(another_samples)} of them biological samples'), {len(blanks)} blanks and {len(declared)} QCs "
                f"or standards, and attribution admitted {len(undeclared_inputs)} of its {len(built['rows'])} inputs "
                f"for no row of the unit's own ({ATTRIBUTION_NO_ROWS_OF_THE_UNIT_POLARITY}). Refusing to run the unit "
                "on files its rows do not declare, or on its blanks and QCs without its samples; attribution_coverage "
                "lists each row and why."
            ),
        )
        return record
    if another_inputs:
        # Rows of another unit whose files attribution admitted: one admitted sample row of the unit's own polarity hid
        # any number of another polarity's inputs, each run as the unit's (verification of 0.5.67's fix: one positive
        # and ten negative files passed at 0.5). The unit's own samples never excuse another unit's files.
        names = sorted({Path(str(row["input_path"])).name for row in another_inputs})
        record.update(
            status="refused",
            reason=ATTRIBUTION_ADMITTED_ANOTHER_UNITS_INPUTS,
            message=(
                f"Attribution admitted {len(another_inputs)} of the {len(built['rows'])} inputs of analysis unit "
                f"{typed.analysis_unit_id} for rows that are another unit's ({len(another_unit)} such rows; the unit's "
                f"polarity {polarity or 'unstated'}, chromatography {chromatography or 'unstated'}), for example "
                f"{', '.join(names[:3])} ({ATTRIBUTION_ADMITTED_ANOTHER_UNITS_INPUTS}). The counts are a floor: they "
                "cover only the rows whose own names or attributes state another unit, and the inputs whose own names "
                "or rows' attributes do. Refusing to run the unit on another unit's files; attribution_coverage lists "
                "each row and why, and each input with its row."
            ),
        )
        return record
    if not declared:
        if built["rows"] and all(input_type(row) == "Blank" for row in built["rows"]):
            # Blanks alone, and no row of another unit to blame: what ST002512's unit ran on (verification of f0084e2).
            record.update(
                status="refused",
                reason=ATTRIBUTION_ADMITTED_NO_SAMPLE,
                message=(
                    f"Every one of the {len(built['rows'])} inputs attribution admitted for analysis unit "
                    f"{typed.analysis_unit_id} is a blank, and none of its {record['sample_rows']} sample rows is an "
                    f"analytical sample's ({ATTRIBUTION_ADMITTED_NO_SAMPLE}). Refusing to run the unit on its blanks "
                    "alone."
                ),
            )
            return record
        record["reason"] = "no_analytical_rows_of_the_unit_polarity"
        return record
    if ratio is not None and ratio < minimum:
        record.update(
            status="refused",
            reason=ATTRIBUTION_COVERAGE_BELOW_MINIMUM,
            message=(
                f"Attribution gave an input to {admitted_count} of the {len(declared)} analytical sample rows of "
                f"analysis unit {typed.analysis_unit_id} ({ratio:.0%}), below the minimum of {minimum:.0%} "
                f"({ATTRIBUTION_COVERAGE_BELOW_MINIMUM}). Refusing to run the unit on a fraction of its samples; "
                "attribution_coverage lists the rows left without an input and the rule that admitted each input."
            ),
        )
    elif samples_declared and not samples_admitted and not unattributed_samples:
        record.update(
            status="refused",
            reason=ATTRIBUTION_ADMITTED_NO_SAMPLE,
            message=(
                f"Attribution gave an input to none of the {len(samples_declared)} biological sample rows of analysis "
                f"unit {typed.analysis_unit_id}: the {len(admitted)} rows it admitted are blanks, QCs or standards "
                f"({ATTRIBUTION_ADMITTED_NO_SAMPLE}). Refusing to run the unit without its samples."
            ),
        )
    elif sample_ratio is not None and sample_ratio < minimum:
        record.update(
            status="refused",
            reason=ATTRIBUTION_SAMPLE_COVERAGE_BELOW_MINIMUM,
            message=(
                f"Attribution gave an input to {len(samples_admitted) + unattributed_samples} of the "
                f"{len(samples_declared)} biological sample rows of analysis unit {typed.analysis_unit_id} "
                f"({sample_ratio:.0%}), below the minimum of {minimum:.0%}, however many QC or standard rows it "
                f"admitted ({ATTRIBUTION_SAMPLE_COVERAGE_BELOW_MINIMUM}). Refusing to run the unit on a fraction of "
                "its samples."
            ),
        )
    else:
        record["status"] = "passed"
        if row_ratio is not None and row_ratio < minimum:
            # The 2026-10-07 decision runs unattributed inputs as the unit's own; whether the gate should refuse a unit
            # whose rows alone fall short is the author's to rule. On record until then, never silent.
            record["warnings"].append(ATTRIBUTION_ROWS_BELOW_MINIMUM_WARNING)
    return record


def order_rows(manifest: dict[str, Any], built: dict[str, Any]) -> dict[str, Any]:
    """Decide the rows' analytical order, apply it to them, and return the record of how it was decided.

    As for the CSV matched by name: the acquisition start times the raw headers record outrank the order
    a sample row declares and the one the names embed (acquisition_start_order, with_order_source). Both
    are read against each input's own path. The record then names each file as the CSV does, by its
    file_name, because that is what recorded_order_match and the gate compare it with: an input read
    through an alias, or renamed to be unique, is not named in the CSV by its own stem.
    """
    rows = built["rows"]
    inputs = [{"file_path": row["input_path"], "analytical_order": row["analytical_order"]} for row in rows]
    record = with_order_source(
        acquisition_start_order(
            manifest, [row["input_path"] for row in rows], [row["class_id"] for row in rows]
        ),
        inputs,
        built.get("declared_order_files") or [],
        # The names the unit's own rows were numbered by. An added member's was not read with them (_number_by_name).
        [{"file_path": row["input_path"], "analytical_order": row["listing_order"]} for row in rows
         if row["listing_order"] is not None],
    )
    orders = record.get("orders") or {}
    for row in rows:
        rank = orders.get(_file_key(row["input_path"]))
        if rank is not None:
            row["analytical_order"] = rank

    def csv_name(row: dict[str, Any]) -> str:
        return f"{row['file_name']}{Path(row['file_path']).suffix}"

    files = [dict(item) for item in record.get("files") or [] if isinstance(item, dict)]
    if orders:
        by_rank = {orders.get(_file_key(row["input_path"])): row for row in rows}
        for item in files:
            row = by_rank.get(item.get("analytical_order"))
            if row is not None:
                item["file"] = csv_name(row)
    else:
        for item, row in zip(files, rows):
            item["file"] = csv_name(row)
            item["analytical_order"] = row["analytical_order"]
    if files:
        record["files"] = files
    return record


def write_analysis_csv(built: dict[str, Any], path: str | Path) -> Path:
    """Write the rows as the analysis CSV (repository_metadata's columns and encoding). Returns its path."""
    target = Path(path).expanduser().resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    _write_analysis_csv(target, built["rows"])
    return target


def blocking_failures(built: dict[str, Any], allow_partial_mapping: bool = False) -> list[dict[str, Any]]:
    """The failures that stop the CSV; with allow_partial_mapping, the sample-mapping ones do not."""
    return [
        item
        for item in built.get("failures") or []
        if not (allow_partial_mapping and item["code"] in MAPPING_FAILURES)
    ]


def _create_junction(target: Path, link: Path) -> None:
    if os.name != "nt":
        os.symlink(target, link, target_is_directory=True)
        return
    try:
        import _winapi

        _winapi.CreateJunction(str(target), str(link))
        return
    except (ImportError, AttributeError):
        pass
    completed = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(link), str(target)],
        capture_output=True,
        text=True,
        check=False,
    )
    if completed.returncode != 0:
        raise OSError((completed.stderr or completed.stdout or "mklink /J failed").strip())


def _travelling_files(target: Path) -> list[tuple[Path, str]]:
    """(sidecar, the suffix it carries past the stem) for the files that travel with a SCIEX file.

    Which files those are is travels_with_sciex_file's to say (x.wiff2's x.wiff.scan and x.timeseries.data,
    any x.wiff.<n>.scan), the rule the store lease's prune keeps them by. The suffix is what follows the
    input's stem, so the alias's sidecar is the alias's stem plus it: x.wiff2's x.wiff.scan goes with
    alias-1234.wiff2 as alias-1234.wiff.scan, where the reader looks. A file that is no SCIEX file has none.
    """
    found: list[tuple[Path, str]] = []
    if target.suffix.casefold() not in SCIEX_SUFFIXES:
        return found
    try:
        entries = list(os.scandir(target.parent))
    except OSError:
        return found
    for entry in entries:
        if entry.is_file() and travels_with_sciex_file(entry.name, target.name):
            found.append((Path(entry.path), entry.name[len(target.stem):]))
    return sorted(found, key=lambda item: item[0].name.casefold())


def _same_file(left: Path, right: Path) -> bool:
    try:
        return os.path.samefile(left, right)
    except OSError:
        return False


def create_console_aliases(
    built: dict[str, Any], made: list[tuple[str, Path, Path]] | None = None
) -> list[dict[str, Any]]:
    """Make every alias the rows name. Returns the failures; an alias already in place is reused.

    A folder gets a directory junction, a file a hard link, and a file's sidecars (x.wiff.scan) hard links
    of their own beside it, so the vendor reader finds them. An alias path that holds something else is
    never replaced. ``made``, when given, receives (kind, link, target) for each link this call created, and
    for no link it reused, and ("directory", folder, folder) for each alias folder it created, so that a caller
    whose step fails afterwards can take back exactly what it made (remove_console_aliases).
    """
    failures: list[dict[str, Any]] = []
    for row in built.get("rows") or []:
        alias = row.get("console_alias")
        if not alias:
            continue
        link, target = Path(alias["path"]), Path(alias["target"])
        pairs = [(target, link)]
        if alias["kind"] == "hardlink":
            pairs.extend(
                (sidecar, link.with_name(link.stem + rest))
                for sidecar, rest in _travelling_files(target)
            )
        created: list[str] = []
        try:
            if made is not None:
                missing = [folder for folder in (link.parent, *link.parent.parents) if not os.path.lexists(folder)]
            link.parent.mkdir(parents=True, exist_ok=True)
            if made is not None:
                made.extend(("directory", folder, folder) for folder in reversed(missing))
            for source, destination in pairs:
                if os.path.lexists(destination):
                    if not _same_file(destination, source):
                        raise FileExistsError(f"{destination.name} already holds something other than {source.name}")
                    continue
                if alias["kind"] == "junction":
                    _create_junction(source, destination)
                else:
                    os.link(source, destination)
                created.append(destination.name)
                if made is not None:
                    made.append((str(alias["kind"]), destination, source))
        except OSError as error:
            failures.append(_failure(
                "console_alias_failed",
                f"No ASCII-safe alias could be made for {target.name}: {error}",
                [target.name],
            ))
            continue
        alias["created_at"] = datetime.now(timezone.utc).isoformat()
        alias["sidecars"] = [destination.name for _source, destination in pairs[1:]]
        if not created:
            alias["reused"] = True
    return failures


def _is_link(path: Path) -> bool:
    return path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction())


def _has_entries(folder: Path) -> bool:
    with os.scandir(folder) as entries:
        return any(True for _entry in entries)


def remove_console_aliases(made: list[tuple[str, Path, Path]]) -> list[str]:
    """Take back the links create_console_aliases reported in ``made``, newest first. Returns what stayed.

    Only a link that still names its target is removed, and only the link: a hard link is one name of the raw
    file, whose other name (the input itself) stays; a junction is removed as a reparse point, never descended
    into. A folder it created is removed only when it is empty. A path that now holds something else is left as
    it is and reported.
    """
    kept: list[str] = []
    for kind, link, target in reversed(made):
        link, target = Path(link), Path(target)
        if not os.path.lexists(link):
            continue
        try:
            if kind == "directory":
                if _is_link(link) or not link.is_dir() or _has_entries(link):
                    kept.append(str(link))
                    continue
                os.rmdir(link)
            elif kind == "junction":
                if not _is_link(link) or not _same_file(link, target):
                    kept.append(str(link))
                    continue
                if os.name == "nt":
                    os.rmdir(link)
                else:
                    os.unlink(link)
            else:
                if link.is_symlink() or not link.is_file() or not _same_file(link, target):
                    kept.append(str(link))
                    continue
                os.unlink(link)
        except OSError:
            kept.append(str(link))
    return kept


def record_analysis_csv(
    manifest_path: str | Path, built: dict[str, Any], csv_path: str | Path
) -> dict[str, Any]:
    """Record the CSV and every input's name in it on the unit's lineage rows (file_name, console_path)."""
    return update_manifest(Path(manifest_path), analysis_csv_change(built, csv_path))


def analysis_csv_change(built: dict[str, Any], csv_path: str | Path) -> Any:
    """The change record_analysis_csv makes, as a function of a manifest edited in place.

    Apart from its writer so that a new production run (repository_reanalysis.PendingNewProductionRun) records
    its CSV in the one write that commits the run.
    """
    by_key = {_file_key(row["input_path"]): row for row in built["rows"]}
    summary = {
        "schema": SCHEMA,
        "status": "written",
        "built_from": built["built_from"],
        "path": str(csv_path),
        "rows": len(built["rows"]),
        "counts": dict(built["counts"]),
        "acquisition_types": {
            value: sum(1 for row in built["rows"] if row["acquisition_type"] == value)
            for value in built["acquisition_types"]
        },
        "acquisition_type_sources": sorted({row["acquisition_type_source"] for row in built["rows"]}),
        "aliases": len(built["aliases"]),
        "class_id_aliases": dict(built["class_id_aliases"]),
        "samples_without_input": list(built["samples_without_input"]),
        "sample_rows_without_input": [dict(item) for item in built.get("sample_rows_without_input") or []],
        "excluded_inputs": [dict(item) for item in built.get("excluded_inputs") or []],
        "recorded_at": datetime.now(timezone.utc).isoformat(),
    }
    # Only where there is something to say, so a unit whose every row has an exactly paired input records
    # what it always did.
    if built.get("warnings"):
        summary["warnings"] = list(built["warnings"])
    if built.get("sample_rows_without_input"):
        summary["sample_row_coverage"] = dict(built.get("sample_row_coverage") or {})
    if built.get("inferred_name_pairings"):
        summary["inferred_name_pairings"] = [dict(item) for item in built["inferred_name_pairings"]]
    if built.get("unattributed_inputs"):
        summary["unattributed_inputs"] = [dict(item) for item in built["unattributed_inputs"]]
        summary["unattributed_class"] = built.get("unattributed_class") or ""
    if built.get("aif_run_as_swath"):
        summary["aif_run_as_swath"] = dict(built["aif_run_as_swath"])
    if built.get("aif_multi_ce_run"):
        summary["aif_multi_ce_run"] = dict(built["aif_multi_ce_run"])
    if built.get("declared_archive_copies"):
        summary["declared_archive_copies"] = [dict(item) for item in built["declared_archive_copies"]]

    def change(manifest: dict[str, Any]) -> None:
        lineage = manifest.get("input_lineage")
        for item in (lineage or {}).get("rows") or []:
            row = by_key.get(_file_key(str(item.get("path") or "")))
            if row is None:
                # No row in this CSV (the disposition excluded it): nothing an earlier CSV said of it stands.
                item["file_name"] = ""
                for stale in ("console_path", "console_alias", "acquisition_type", "file_name_reason", "sample_row"):
                    item.pop(stale, None)
                continue
            item["file_name"] = row["file_name"]
            item["console_path"] = row["file_path"]
            # The sample row the CSV row was written from. sample_id stays the lease's attribution; this is the
            # CSV writer's, and says which of a sample's rows the input is where replicate rows share the id.
            if row.get("sample_row_index") is not None:
                item["sample_row"] = {
                    "index": row["sample_row_index"],
                    "sample_id": row["sample_id"],
                    "raw_file": row["sample_raw_file"],
                }
            elif row.get("raw_file_paired_by") == UNATTRIBUTED_MEMBER_PAIRING:
                # No sample row, on record as none.
                item["sample_row"] = None
            else:
                item.pop("sample_row", None)
            # What the execution gate holds the workflow to: the type written from this input's own header.
            item["acquisition_type"] = row["acquisition_type"]
            if row.get("file_name_reason"):
                item["file_name_reason"] = row["file_name_reason"]
            else:
                item.pop("file_name_reason", None)
            if row["console_alias"]:
                item["console_alias"] = dict(row["console_alias"])
            else:
                item.pop("console_alias", None)
        # The CSV in the form a replay hashes on another machine (0.5.69): paths relative to the raw directory, LF,
        # UTF-8 without a byte-order mark (curated_selection.canonical_analysis_csv). Absent where it cannot be read.
        try:
            summary["canonical_sha256"] = canonical_analysis_csv_sha256(
                csv_path, str(manifest.get("raw_directory") or "")
            )
            summary["canonical_form"] = ANALYSIS_CSV_CANONICAL_FORM
        except (OSError, UnicodeDecodeError):
            summary.pop("canonical_sha256", None)
        manifest["analysis_csv"] = summary

    return change


def record_analysis_csv_failure(
    manifest_path: str | Path, built: dict[str, Any], failures: list[dict[str, Any]]
) -> dict[str, Any]:
    """Record why a unit's analysis CSV was not written. Never raises: the caller is reporting a failure."""
    record = analysis_csv_failure_record(built, failures)

    def change(manifest: dict[str, Any]) -> None:
        manifest["analysis_csv"] = record
        manifest["analysis_csv_failures"] = [*(manifest.get("analysis_csv_failures") or []), record]

    try:
        update_manifest(Path(manifest_path), change)
    except (OSError, ValueError) as error:
        return {**record, "manifest_error": str(error)}
    return record


def analysis_csv_failure_record(built: dict[str, Any], failures: list[dict[str, Any]]) -> dict[str, Any]:
    """What record_analysis_csv_failure writes; a new production run that fails returns it unwritten."""
    return {
        "schema": SCHEMA,
        "status": "failed",
        "built_from": built.get("built_from", "input_lineage"),
        "failures": [dict(item) for item in failures],
        "counts": dict(built.get("counts") or {}),
        "recorded_at": datetime.now(timezone.utc).isoformat(),
    }
