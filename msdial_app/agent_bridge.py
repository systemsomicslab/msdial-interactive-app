from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
from typing import Any

from . import __version__
from .annotation_codes import ACQUIRED_SPECTRUM_ANNOTATION_CODE, IN_SILICO_ANNOTATION_CODE, IN_SILICO_CODE_DESCRIPTION
from .mztab_validation import validate_mztab_outputs
from .diagnostic_paths import is_diagnostic_artifact
from .person_acquisition import CAPABILITY as PERSON_DECIDED_ACQUISITION_CAPABILITY
from .campaign_separation import CAPABILITY as PERSON_DECIDED_SEPARATION_CAPABILITY
from .person_reassignment import CAPABILITY as PERSON_MEMBER_REASSIGNMENT_CAPABILITY


HANDOFF_FILENAME = "datamining-handoff.json"


def summarize_jobs(
    jobs: dict[str, dict[str, Any]], limit: int = 5, include_artifacts: bool = False
) -> dict[str, Any]:
    items = [
        summarize_job(job, log_lines=3, include_artifacts=include_artifacts)
        for job in jobs.values()
    ]
    items.sort(key=lambda item: item.get("updated_at") or item.get("created_at") or "", reverse=True)
    latest = items[0] if items else None
    latest_completed = next((item for item in items if item.get("status") == "completed"), None)
    return {
        "service": "MS-DIAL Interactive",
        "app_version": __version__,
        "agent_api_version": "0.5",
        "capabilities": [
            PERSON_DECIDED_ACQUISITION_CAPABILITY,
            PERSON_DECIDED_SEPARATION_CAPABILITY,
            PERSON_MEMBER_REASSIGNMENT_CAPABILITY,
            "guided_analysis_planning",
            "reusable_worksets",
            "single_file_peak_count_tuning",
            # The stepped threshold falls back from the instrument-family step to the fine step (10 for
            # QTOF-type, 100 for FT, an absolute floor), only when no family-step threshold lands in the target
            # range; the estimate and the unit's peak_height_diagnostics record threshold_step (the step used),
            # coarse_threshold_step, fine_threshold_step, step_fallback, fallback_reason and within_target_range.
            # The family step is always the coarse step; a requested step is recorded, never searched.
            "peak_height_fine_step_fallback",
            # Within the range, the highest threshold keeping at least the lower bound (selection_rule).
            "peak_height_lower_end_selection",
            # An mzML's header names its instrument family: Orbitrap-class and FT-ICR are Fourier-transform.
            "mzml_header_instrument_family",
            # A production run's actual per-file peak counts beside the estimate (production_peak_counts).
            "production_peak_counts",
            "console_path_discovery_and_persistence",
            "console_release_channel_inspection",
            "local_source_console_build_with_provenance",
            "local_source_git_remote_comparison",
            "job_scoped_output_provenance",
            "persistent_job_history",
            "restart_incompatible_local_service",
            "start_msdial_console_run",
            "observe_job_status",
            "generate_lcms_quality_assurance",
            "generate_publication_report",
            "complete_guided_pipeline_without_ui",
            "validate_mztab_m_outputs",
            "preview_mztab_m_outputs",
            "create_datamining_handoff",
            "inspect_repository_sample_metadata",
            "project_repository_metadata_to_msdial_class",
            "save_reviewed_repository_metadata",
            "plan_repository_reanalysis",
            "download_and_recognize_repository_raw_data",
            "cross_check_repository_raw_metadata",
            "prepare_repository_reanalysis_without_ui",
            "inspect_repository_internal_standard_evidence",
            "split_repository_unit_by_acquisition",
            "confirmed_repository_raw_cleanup",
            "resumable_repository_raw_download",
            # A campaign runner checks for these before it relies on them.
            "durable_repository_manifests",
            "repository_manifest_reentry",
            "repository_input_lineage",
            # Leases record their stages, open every archive kind through archives.py, verify a study
            # archive's published MD5 as the object it is, and give archive-derived inputs their basis.
            "repository_archive_extraction",
            "campaign_authorization_v1",
            "isolated_job_registry",
            # Outside a campaign an mzXML or mzData still excludes its unit before download. A campaign's lease
            # converts its unit's mzXML to mzML in its convert stage (mzxml_conversion, every inference off),
            # records input_conversions, and runs what converted; mzData is excluded there too. The one
            # inference: a scan recording no polarity is given the unit's declared ion mode, where its Catalog
            # handoff declares exactly one polarity, and the declaration is recorded with the options. A file
            # some of whose scans record the other polarity and some none is excluded unconverted (reason
            # polarity_contradicts_declaration), and the rest of the unit runs.
            "mzxml_requires_conversion_to_mzml",
            "campaign_mzxml_converted_to_mzml",
            "campaign_mzxml_polarity_from_declared_ion_mode",
            # A repository unit's MS1 and MS2 data type are what its inputs deliver to MS-DIAL where every
            # input that runs agrees (data_type_provenance, basis raw_header, delivered_centroid or default),
            # and the gate refuses a run set against a decided level.
            "repository_data_type_as_delivered",
            "automatic_alignment_rt_correction",
            # MsdialWorkbench#845: anchor mode (Automatic, UserOnly, Hybrid) and anchor library answers, the
            # anchor preview job (automatic_rt_preview, /api/agent/automatic-rt/preview), and the approval that
            # writes the production anchor library from a person's accepted and rejected lists.
            "automatic_rt_correction_anchor_modes_preview_approval",
            "console_time_limits",
            "cancel_console_and_download_jobs",
            "repository_run_attempt_records",
            "one_console_per_repository_unit",
            # A unit splits by acquisition mode, ion-mobility regime and polarity, and an ion-mobility part is
            # written excluded. A split parent's raw tree is released once every part has ended, and the raw
            # cleanup and discard take a campaign approval for boundary 5, each recording what it deleted.
            "split_key_acquisition_ion_mobility_polarity",
            "split_parent_raw_release",
            "campaign_authorized_raw_cleanup_and_discard",
            # A campaign disposition takes each file's acquisition from its read raw header first (2026-10-06):
            # declared_vs_header records each declaration a header overrode, with its declaration_source; an
            # Unknown header is excluded; MS1-only files are not folded into DDA in a unit declared DIA or AIF;
            # and the execution gate refuses a row that contradicts the Console type its header gives, and decides
            # an applied disposition from before 0.5.29 again, refusing the rows that decision would not run.
            "campaign_header_first_acquisition",
            # A prepare never writes over a finished run's files: a unit past its run is refused (run_finished)
            # unless new_run=true, which keeps that run's records under superseded_runs and writes the analysis
            # CSV into a new output directory; a pre-0.5.29 disposition is decided again only then.
            "repository_prepare_new_production_run",
            # A campaign's lease (and any other under store_mode "always") fetches each object once per
            # accession into its download store and gives the unit a tree of links; a unit's release releases its
            # claims, and the store collects what no live claim holds under the approval that covered it.
            "accession_download_store",
            "waiting_for_shared_download_job_state",
            "batch_plan_distinct_objects_and_pre_claims",
            # The LC-MS peak-count diagnostic behind /api/agent/tuning/run loads no annotation library: only
            # its peaks and their heights are read, and annotation changes neither. Its records say
            # annotation "skipped_for_peak_count".
            "peak_count_diagnostic_without_annotation",
            # Replicate rows that share a sample id are each their own input and analysis-CSV row (the sample
            # row, not the id, is mapped), and an undeclared unit's archive member that carries a declared raw
            # file name behind a prefix is that file's, one to one, recorded as paired_by prefixed_member_name.
            "repository_replicate_rows_as_inputs",
            "repository_prefixed_member_names",
            # A declared raw file name and an archive member that share their leading identifier (VV_13) are one
            # file where the key is unique on both sides, recorded as paired_by leading_identifier_token with the
            # warning input_names_paired_by_inference; no inferred pairing crosses a polarity token.
            "repository_leading_identifier_names",
            # A declared vendor raw file nothing carries exactly, whose depositor deposited its mzML alone, is that mzML
            # (one sample of the stem on both sides, never across a polarity), recorded as paired_by
            # converted_member_stem with the conversion its mzML header states.
            "repository_converted_member_stem_names",
            # AIF as SWATH (2026-10-07): an AIF unit whose included inputs share one MS2 collision energy (0.1 eV,
            # LockSpray reference excluded) runs as SWATH, recorded as campaign_disposition.aif_run_as_swath and
            # console_acquisition_basis aif_single_ce_as_swath; one with more energies is held (skip, hold true,
            # aif_multi_ce_awaiting_console) with its raw data kept. The gate runs a header's AIF as SWATH only
            # under that record.
            "campaign_single_ce_aif_as_swath",
            # Multi-energy AIF with MsdialWorkbench#825 (0.5.34): where the configured Console's assembly carries
            # #825's multi-energy AIF processing (capability multi_energy_aif_representative_collision_energy), an
            # AIF unit every input of which records the same MS2 collision energies, more than one, runs as AIF
            # (#825 chooses among one file's energies, never across files), recorded as
            # campaign_disposition.aif_multi_ce_run (rule multi_ce_aif_with_console_825) with the probe as
            # multi_energy_aif_console, and console_acquisition_basis aif_multi_ce_console_825. Without #825 it is
            # held as before; preflighting a held unit again with a #825 Console releases it. The gate refuses such
            # a unit with a Console that lacks #825, and a per-file record whose energies are not the recorded ones.
            "campaign_multi_ce_aif_with_console_825",
            # Multi-energy AIF whose inputs record different energy sets (0.5.36, user decision 2026-10-08, "run as
            # is"): with #825 the unit runs as AIF, each file with its own per-file representative collision energy,
            # on record (warning aif_energy_sets_differ_between_inputs; aif_multi_ce_run.energy_sets_differ and
            # collision_energy_sets; aif_collision_energies_by_input, keyed by each input's path relative to the
            # data root, never its basename: aif_collision_energies_by_input_key path_relative_to_input_directory).
            # 0.5.34-0.5.35 held it as aif_collision_energies_differ_between_inputs; a recheck with a #825 Console
            # releases such a unit.
            "campaign_multi_ce_aif_differing_energy_sets",
            # An undeclared unit whose download is its own alone (unit_files, or every bundle URL with
            # shared_unit_count 1) takes the archive members no sample row pairs with as unattributed inputs
            # (name_pairing.paired_by unattributed_member, manifest.unattributed_members, the warning
            # unattributed_members_included); a shared archive takes none and says why. The record's members are
            # basenames, as the lineage's member_name is, and its paths the members' paths under the data root.
            "repository_unattributed_archive_members",
            # Since 0.5.36 (2026-10-08, second round, answer 3): a campaign's lease converts an unpaired mzXML member
            # and takes the mzML unattributed (unattributed_members.converted).
            "repository_unattributed_mzxml",
            # Since 0.5.36 (2026-10-08, second round, answer 3): a unit whose Catalog declared its inputs records the
            # archive members no declaration names, each left out (not_named_by_the_catalog_declaration).
            "repository_members_no_declaration_names",
            # Since 0.5.36, the user's one encoding rule of 2026-10-09 (msdial_app.encoding_rule): where one sample's
            # data arrive in several encodings, copies in other folders included, exactly one readable file is used,
            # vendor -> mzML -> mzXML (converted in a campaign), a tie to the first path without case, an unreadable
            # one (undecodable mzML, failed conversion, a vendor header the lease's extractor cannot read, a listed
            # folder that did not arrive whole) giving way to the next; .cdf/.abf/.ibf rank between vendor and mzML;
            # the file used is the sample's own input whatever its row names, a shared archive's encoding of a named
            # sample and two declared copies of one row included, and every other is on record with its reason
            # (manifest.encoding_choices and each used input's lineage encoding_choice: {rule, used, unused: [{path,
            # reason}], stands_for}).
            "repository_one_encoding_rule",
            # A unit or split part its disposition holds is never discarded, approved or confirmed, unless the
            # discard passes release_disposition_hold=true (the operator's skip), which records
            # disposition_hold_released_by "operator_skip"; a held part keeps its parent's raw data until then.
            "discard_release_disposition_hold",
            # Since 0.5.40 (the user's decision of 2026-10-15): the folders inside one declared per-sample archive
            # are copies; the one encoding rule uses one and the lease names the others
            # (declared_archive_inputs.copies_unused and copy_rule; the warning declared_archive_copies_unused).
            # Two polarities' folders, folders one of which may state a polarity by a mark the rule does not read
            # (Posi/ and Nega/, ESI+/ and ESI-/), and two stems in one such archive are still refused as found more
            # than once.
            "repository_declared_archive_copies",
            # Since 0.5.40: a lease whose every missing declared input is a declared archive seen on disk to hold
            # files of no format MS-DIAL opens ends download_failed with download_failure.retryable false and download_failure.disposition
            # {decision "exclude", reason "declared_inputs_unsupported_format", inputs: [{declared, archive, files,
            # suffixes}]}; the download job carries the record verbatim (download_failure), and the campaign discard
            # takes such a unit.
            "repository_download_exclusion_disposition",
        ],
        "workflow_outline": [
            "Inspect the input path and collect the guided scientific choices.",
            "Review the generated plan and obtain explicit confirmation before execution.",
            "Wait until /api/agent/status reports a completed analysis job.",
            "Call /api/agent/handoff with the completed job_id.",
            "Pass primary_mztab_file or mztab_files to the downstream data-mining MCP server.",
        ],
        "latest_job": latest,
        "latest_completed_job": latest_completed,
        "jobs": items[:limit],
    }


def create_datamining_handoff(
    *,
    preparation: dict[str, Any] | None = None,
    job: dict[str, Any] | None = None,
    run_directory: str | Path | None = None,
    write_file: bool = True,
) -> dict[str, Any]:
    prep = preparation or (job or {}).get("preparation") or {}
    run_dir = Path(run_directory or prep.get("run_directory", "")).expanduser()
    validation = (job or {}).get("mztab_validation") or validate_mztab_outputs(run_dir)
    mztab_files = [
        {
            "path": item["file"],
            "file_name": item.get("file_name", Path(item["file"]).name),
            "status": item.get("status", "unknown"),
            "warnings": item.get("warnings", []),
            "errors": item.get("errors", []),
            "counts": item.get("counts", {}),
        }
        for item in validation.get("files", [])
    ]
    primary_mztab_file = _select_primary_mztab_file(mztab_files)
    output_files = (
        _collect_output_files_from_artifacts((job or {}).get("artifacts") or {})
        if job and job.get("artifacts")
        else _collect_output_files(run_dir)
    )
    handoff = {
        "schema": "msdial-interactive.datamining-handoff.v1",
        "created_at": dt.datetime.now().astimezone().isoformat(),
        "source_application": "MS-DIAL Interactive",
        "job": summarize_job(job) if job else None,
        "analysis_type": prep.get("analysis_type", ""),
        "run_directory": str(run_dir),
        "input_csv": prep.get("input_csv", ""),
        "method_file": prep.get("method_file", ""),
        "manifest": prep.get("manifest", ""),
        "command": prep.get("command", []),
        "project_file_requested": bool(prep.get("project_file_requested", False)),
        "mztab_validation": validation,
        "primary_mztab_file": primary_mztab_file,
        "primary_mztab_selection": "newest_modified_time",
        "mztab_files": mztab_files,
        "msdial_output_files": output_files,
        "annotation": annotation_block(run_dir),
        "downstream_mcp_hint": {
            "preferred_input": "primary_mztab_file",
            "accepted_inputs": ["mztab_files", "run_directory", "msdial_output_files"],
            "suggested_tasks": [
                "PCA",
                "PLS/OPLS",
                "HCA",
                "analysis summary",
                "chromatogram visualization",
            ],
        },
    }
    if write_file and run_dir.is_dir():
        path = run_dir / HANDOFF_FILENAME
        path.write_text(json.dumps(handoff, ensure_ascii=False, indent=2), encoding="utf-8")
        handoff["handoff_file"] = str(path)
        handoff["msdial_output_files"].setdefault("workflow", [])
        if str(path) not in handoff["msdial_output_files"]["workflow"]:
            handoff["msdial_output_files"]["workflow"].append(str(path))
    else:
        handoff["handoff_file"] = ""
    return handoff


def annotation_block(run_directory: str | Path) -> dict[str, Any] | None:
    """Which annotators named the features, for a data-mining step to weigh a name by what supports it.

    The run's workflow-settings.json and run-manifest.json: the pipeline profile, and per tier its annotator id,
    evidence tier, priority, library kind and the library by file name and sha256, never by location. A name
    from a library_kind "predicted" tier is an in-silico prediction, reported with the evidence source InSilico,
    not an identification. None where the run directory holds no workflow-settings.json.
    """
    from .lab_lcms_metabolomics import console_lbm_annotator_id
    from .sharing import library_records
    from .workflow import library_kind_of

    directory = Path(str(run_directory or "")).expanduser()
    try:
        state = json.loads((directory / "workflow-settings.json").read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    if not isinstance(state, dict):
        return None
    try:
        manifest = json.loads((directory / "run-manifest.json").read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        manifest = {}
    recorded = manifest.get("libraries") if isinstance(manifest, dict) else None
    libraries = library_records(state, recorded if isinstance(recorded, list) else None)

    def identity(path: Any) -> dict[str, Any]:
        name = Path(str(path or "")).name.casefold()
        return next((library.identity for library in libraries if library.name.casefold() == name), {})

    tiers: list[dict[str, Any]] = []
    lbm = state.get("lbm_annotator") if isinstance(state.get("lbm_annotator"), dict) else {}
    lbm_path = str(state.get("lbm_path") or lbm.get("lbm_file_path") or "").strip()
    if lbm_path:
        found = identity(lbm_path)
        tiers.append({
            "annotator_id": console_lbm_annotator_id(lbm_path),
            "evidence_tier": str(lbm.get("evidence_tier") or "LBM rule-based lipid annotation"),
            "priority": lbm.get("priority", state.get("lbm_priority")),
            "role": "lbm",
            "library_kind": None,
            "library_name": found.get("name") or Path(lbm_path).name,
            "sha256": found.get("sha256") or "",
        })
    for row in state.get("msp_annotators") or []:
        if not isinstance(row, dict) or not str(row.get("msp_file_path") or "").strip():
            continue
        found = identity(row["msp_file_path"])
        tiers.append({
            "annotator_id": str(row.get("annotator_id") or ""),
            "evidence_tier": str(row.get("evidence_tier") or ""),
            "priority": row.get("priority"),
            "role": "msp",
            "library_kind": library_kind_of(row.get("library_kind")),
            "library_name": found.get("name") or Path(str(row["msp_file_path"])).name,
            "sha256": found.get("sha256") or "",
        })
    for row in state.get("text_annotators") or []:
        if not isinstance(row, dict) or not str(row.get("text_db_file_path") or "").strip():
            continue
        found = identity(row["text_db_file_path"])
        tiers.append({
            "annotator_id": str(row.get("annotator_id") or ""),
            "evidence_tier": str(row.get("evidence_tier") or ""),
            "priority": row.get("priority"),
            "role": "text",
            "library_kind": None,
            "library_name": found.get("name") or Path(str(row["text_db_file_path"])).name,
            "sha256": found.get("sha256") or "",
        })
    return {
        "pipeline_profile": str(state.get("annotation_pipeline_profile") or ""),
        "target_omics": state.get("target_omics_record") or {"applied": state.get("target_omics")},
        "tiers": tiers,
        "evidence_column": "Evidence source (exports); opt_global_evidence_source (mzTab-M)",
        "note": (
            "A name from a tier whose library_kind is predicted is an in-silico prediction (Evidence source "
            f"InSilico; MS-DIAL annotation code {IN_SILICO_ANNOTATION_CODE}, {IN_SILICO_CODE_DESCRIPTION}, or "
            f"{ACQUIRED_SPECTRUM_ANNOTATION_CODE} from a Console that predates that code), not an identification: "
            "select by the evidence source, not the code. Join compounds by the first block of the InChIKey, since "
            "predicted libraries may carry non-standard keys."
            if any(tier["library_kind"] == "predicted" for tier in tiers) else ""
        ),
        **(
            {"in_silico_annotation_code": {"code": IN_SILICO_ANNOTATION_CODE, "meaning": IN_SILICO_CODE_DESCRIPTION}}
            if any(tier["library_kind"] == "predicted" for tier in tiers) else {}
        ),
    }


def summarize_job(
    job: dict[str, Any] | None, *, log_lines: int = 10, include_artifacts: bool = True
) -> dict[str, Any] | None:
    if not job:
        return None
    preparation = job.get("preparation") or {}
    validation = job.get("mztab_validation") or {}
    handoff = job.get("datamining_handoff") or {}
    artifacts = job.get("artifacts") or {}
    summary = {
        "id": job.get("id", ""),
        "kind": job.get("kind", "run"),
        "status": job.get("status", ""),
        "exit_code": job.get("exit_code"),
        "run_directory": preparation.get("run_directory", ""),
        "analysis_type": preparation.get("analysis_type", ""),
        "mztab_status": validation.get("summary", {}).get("status", ""),
        "mztab_file_count": validation.get("summary", {}).get("file_count", 0),
        "handoff_file": handoff.get("handoff_file", ""),
        "artifact_counts": {
            key: len(artifacts.get(key, [])) for key in ("mztab", "qa", "msdial")
        },
        "created_at": job.get("created_at", ""),
        "updated_at": job.get("updated_at", ""),
        "error": job.get("error", ""),
        # Set when the job was stopped rather than ending on its own: timeout, idle_timeout, cancelled.
        "stop_reason": job.get("stop_reason", ""),
        "warnings": list(job.get("warnings") or []),
        "progress": job.get("progress"),
        "log_tail": (job.get("logs") or [])[-max(0, log_lines):],
    }
    if include_artifacts:
        summary["artifacts"] = {
            key: list(artifacts.get(key, [])) for key in ("mztab", "qa", "msdial")
        }
    if isinstance(job.get("download_failure"), dict):
        # A failed repository download: the record its lease wrote into the unit manifest, verbatim, where
        # retryable false and disposition {decision "exclude", ...} say the unit is to be excluded, not retried.
        summary["download_failure"] = dict(job["download_failure"])
    if job.get("kind") == "automatic_rt_preview" and isinstance(job.get("result"), dict):
        # A finished anchor preview: how many anchors of which source it chose, and where its audit is.
        summary["automatic_rt_preview"] = dict(job["result"])
    if isinstance(job.get("automatic_rt_reference_check"), dict):
        # A run with an approved anchor library: its reference file against the preview's (MsdialWorkbench#876).
        summary["automatic_rt_reference_check"] = dict(job["automatic_rt_reference_check"])
    return summary


def _collect_output_files(run_directory: Path) -> dict[str, list[str]]:
    patterns = {
        "mztab": ["*.mzTab", "*.mztab", "*.mzTabM", "*.mztabm"],
        "alignment": ["*.mdalign"],
        "peak": ["*.mdpeak", "*.mdscan"],
        "spectra": ["*.mdmsp"],
        "project": ["*.mdproject"],
        "workflow": [
            "analysis_files.csv",
            "method.txt",
            "run-manifest.json",
            "workflow-settings.json",
            "command.txt",
            HANDOFF_FILENAME,
        ],
    }
    if not run_directory.is_dir():
        return {key: [] for key in patterns}
    collected: dict[str, list[str]] = {}
    for key, globs in patterns.items():
        paths: list[Path] = []
        for pattern in globs:
            paths.extend(run_directory.glob(pattern))
        collected[key] = [
            str(path) for path in sorted(set(paths)) if not is_diagnostic_artifact(path)
        ]
    return collected


def _collect_output_files_from_artifacts(
    artifacts: dict[str, Any]
) -> dict[str, list[str]]:
    result = {
        "mztab": list(artifacts.get("mztab", [])),
        "alignment": [],
        "peak": [],
        "spectra": [],
        "project": [],
        "workflow": [],
        "qa": list(artifacts.get("qa", [])),
    }
    for raw in artifacts.get("msdial", []):
        path = Path(raw)
        suffix = path.suffix.casefold()
        if suffix == ".mdalign":
            result["alignment"].append(str(path))
        elif suffix in {".mdpeak", ".mdscan"}:
            result["peak"].append(str(path))
        elif suffix == ".mdmsp":
            result["spectra"].append(str(path))
        elif suffix in {".mdproject", ".arf2", ".dcl"}:
            result["project"].append(str(path))
    return result


def _select_primary_mztab_file(mztab_files: list[dict[str, Any]]) -> str:
    if not mztab_files:
        return ""
    paths = [Path(item["path"]) for item in mztab_files]
    existing = [
        path for path in paths if path.is_file() and not is_diagnostic_artifact(path)
    ]
    if not existing:
        return mztab_files[0]["path"]
    return str(max(existing, key=lambda path: path.stat().st_mtime))
