from __future__ import annotations

import copy
import datetime as dt
import json
import math
import os
import re
import time
from bisect import bisect_left
from collections import Counter
from pathlib import Path
from typing import Any

from .annotation_pipeline import (
    IN_SILICO_EVIDENCE_TIER,
    IN_SILICO_PREPROCESSING_STEPS,
    apply_tiered_lcms_annotation,
    in_silico_evidence_tier,
)
from .library_catalog import catalog_status
from .lipid_rt_check import read_setting as read_lipid_rt_check_setting
from .user_settings import load_user_settings
from .workflow import (
    AUTOMATIC_RT_CORRECTION_DEFAULTS,
    AUTOMATIC_RT_CORRECTION_LOCAL_SUPPORT_RT_WINDOW,
    AUTOMATIC_RT_CORRECTION_MAXIMUM_ANCHORS,
    AUTOMATIC_RT_CORRECTION_NEW_ANALYSIS_MAXIMUM_ANCHORS,
    AUTOMATIC_RT_ANCHOR_METHOD_KEYS,
    AUTOMATIC_RT_CORRECTION_PREVIEW_ONLY,
    FAMILY_FROM_FORMAT_DEFAULT,
    FAMILY_FROM_VENDOR_FORMAT,
    absolute_library_path,
    console_file_type,
    detect_raw_format,
    instrument_family_from_text,
    automatic_rt_correction_value,
    expand_paths_report,
    discover_console_paths,
    lbm_library_problem,
    load_parameter_template,
    parse_method,
    read_adducts,
    read_analysis_csv,
    read_lipid_queries,
    remember_file_digest,
    switch_value,
    validate_workflow,
)
from .automatic_rt_anchors import canonical_anchor_mode
from .worksets import LAB_LIPIDOMICS_WORKSET_KIND, describe_workset_candidate, get_workset


ROOT = Path(__file__).resolve().parent.parent
RESOURCES = ROOT / "resources"
SUPPORTED_PROJECT_TYPES = {"lcms", "gcms"}
SUPPORTED_ANSWER_KEYS = {
    "project_type", "ion_mode", "target_omics", "parameter_strategy",
    "target_peak_count", "target_peak_count_min", "target_peak_count_max",
    "minimum_peak_height", "smoothing_method", "acquisition_type",
    "aif_ms2_amplitude_factor",
    "execute_rt_correction", "rt_correction_anchor_path",
    "rt_correction_selection_path", "rt_correction_peak_selection_mode",
    "rt_correction_peak_selection_rt_weight", "library_strategy", "libraries",
    "execute_automatic_rt_correction", "automatic_rt_correction_reference_file_id",
    "automatic_rt_correction_rt_bin_width", "automatic_rt_correction_match_rt_tolerance",
    "automatic_rt_correction_minimum_anchors", "automatic_rt_correction_maximum_anchors",
    "automatic_rt_correction_minimum_sample_coverage",
    "automatic_rt_correction_intensity_quantile",
    "automatic_rt_correction_maximum_peak_width_quantile",
    "automatic_rt_correction_minimum_signal_to_noise",
    "automatic_rt_correction_minimum_gaussian_similarity",
    "automatic_rt_correction_minimum_ideal_slope",
    "automatic_rt_correction_outlier_mad_threshold",
    "automatic_rt_correction_reference_centrality_weight",
    "automatic_rt_correction_interpolate_blanks_by_analytical_order",
    # MsdialWorkbench#826; written to the method file only when given (Console default 1.5 min).
    "automatic_rt_correction_local_support_rt_window",
    # MsdialWorkbench#845; each written to the method file only when given (workflow.AUTOMATIC_RT_ANCHOR_METHOD_KEYS).
    # Not the user-defined RT correction's rt_correction_* keys: these are the automatic correction's.
    "automatic_rt_correction_anchor_mode", "automatic_rt_correction_anchor_library_path",
    "automatic_rt_correction_anchor_peak_selection_mode",
    "automatic_rt_correction_anchor_peak_selection_rt_weight",
    "library_provenance", "run_qa", "internal_standards",
    "use_retention_time_for_annotation", "retention_time_tolerance", "number_of_threads",
    "stage_inputs", "dilution_factor", "class_assignment_confirmed",
    "generate_materials_methods", "alignment_light_mode", "output_root",
    "export_folder_path", "height_matrix_export", "console_path", "template_path",
    "queries_path", "project_store", "workflow_overrides", "repository_metadata_path",
    "gcms_retention_type",
    "gcms_alignment_index_type", "gcms_ri_compound_type", "gcms_ri_source",
    "gcms_ri_standard_path", "gcms_ri_dictionary_path",
    # The laboratory lipidomics profile (lab_lipidomics, lab_lipidomics_agent).
    "solvent_type", "sample_table", "internal_standard_text_path",
    "internal_standard_rt_tolerance", "export_annotation_candidates",
    "lab_lipidomics_contract_path", "analysis_purpose",
    # The laboratory LC-MS metabolomics profile (lab_lcms_metabolomics, lab_lcms_metabolomics_agent).
    "lab_lcms_metabolomics_contract_path",
    # Minutes; unset, the parameter template's value stands.
    "alignment_rt_tolerance",
    # The project's target omics as a campaign profile fixes it for every unit, whatever target_omics the
    # repository metadata seeded (target_omics_record keeps both).
    "target_omics_pin",
    # The Console's lipid retention-time order check (lipid_rt_check.read_setting); every key is written.
    "lipid_rt_check",
}
TARGET_OMICS_CHOICES = ("Metabolomics", "Lipidomics")
SAMPLE_TABLE_FILE_TYPES = ("Sample", "QC", "Blank", "Standard")
# The LBM score cutoffs a parameter template states, by the state key the method writer reads. Only
# the template's workflow section reached the state, so its 0.1/0.1/0.1 used to be replaced by the
# writer's own defaults.
LBM_TEMPLATE_CUTOFFS = {
    "lbm_weighted_dot_product": "weighted_dot_product_cutoff",
    "lbm_simple_dot_product": "simple_dot_product_cutoff",
    "lbm_reverse_dot_product": "reverse_dot_product_cutoff",
}
# The state keys that name the libraries a run loads and records (sharing._used_library_paths reads them), and
# the tiered profile's id. workflow_overrides reach the state after the tiered profile has set them from the
# libraries answer, so under that profile an override of one is a plan blocker (_tiered_library_problems).
TIERED_LIBRARY_STATE_KEYS = frozenset({
    "lbm_path", "lbm_annotator", "msp_path", "msp_annotators", "text_db_path", "text_annotators",
    "library_provenance", "annotation_pipeline_profile",
})
# The libraries keys the tiered profile reads. Under that profile any other is a plan blocker, text_paths with
# a message of its own (_tiered_library_problems): an LBM2 named under another key, such as lbm_annotator's
# lbm_file_path, left the official LBM2 as the lipid-rule tier while a campaign's records named the given one.
# A key the profile comes to read belongs here too, or every plan that gives it is refused. A change that reads
# one merges with this set without a conflict, so a test holds the set to the libraries keys this module reads.
TIERED_LIBRARY_KEYS = frozenset({
    "msp_paths", "msp_version", "msp_source", "msp_doi", "msp_license",
    "lbm_path", "lbm_version", "lbm_source", "lbm_doi", "lbm_license",
    "in_silico_msp_paths", "in_silico_msp_version", "in_silico_msp_source", "in_silico_msp_license",
    "in_silico_msp_preprocessing",
})


def inspect_analysis_input(input_path: str) -> dict[str, Any]:
    value = str(input_path).strip()
    if not value:
        return {
            "input_path": "",
            "files": [],
            "warnings": [],
            "rejected": [],
            "formats": [],
            "vendors": [],
            "default_output_root": "",
        }
    path = Path(value).expanduser().resolve()
    if path.is_file() and path.suffix.casefold() == ".csv":
        report = read_analysis_csv(path)
        default_output = path.parent
    else:
        report = expand_paths_report([str(path)])
        if path.is_dir() and path.suffix.casefold() not in {".d", ".raw"}:
            default_output = path
        else:
            default_output = path.parent
    files = report.get("files", [])
    return {
        "input_path": str(path),
        "files": files,
        "file_count": len(files),
        "warnings": report.get("warnings", []),
        "rejected": report.get("rejected", []),
        "formats": sorted({str(item.get("format", "Unknown")) for item in files}),
        "vendors": sorted({str(item.get("vendor", "Unknown")) for item in files}),
        "default_output_root": str(default_output),
        "analysis_csv_source": str(path) if path.suffix.casefold() == ".csv" else "",
        # How the proposed grouping was arrived at, and what else it could have been.
        # The grouping is a scientific decision; the file names only suggest it, so the
        # reasoning travels with the proposal for a person to accept or replace.
        "class_proposal": _describe_class_proposal(files),
        "sample_table_proposal": _describe_sample_table(files),
    }


def _describe_sample_table(files: list[dict[str, Any]]) -> dict[str, Any]:
    """How the injection order was arrived at, and what the dilution factor is set to.

    Both are silently consequential: the order is what every drift plot downstream is
    drawn against, and the factor scales every concentration. Neither said where it came
    from, so a value that happened to be right was indistinguishable from one that had
    never been considered.
    """
    from .sample_grouping import propose_injection_order

    names = [str(item.get("file_name", "")) for item in files]
    order = propose_injection_order(names) if names else {"reason": "no files", "alternatives": []}
    factors = sorted({float(item.get("factor", 1) or 1) for item in files})
    return {
        "analytical_order": {
            "derived_from": order.get("chosen", "listing"),
            "reason": order.get("reason", ""),
            "agrees_with_file_listing": order.get("agrees_with_listing"),
            "alternatives": [item.get("label", "") for item in order.get("alternatives", [])],
        },
        "dilution_factor": {
            "values": factors,
            "assumed": factors == [1.0],
            "note": (
                "Every file is set to 1, which is the default rather than a value read "
                "from anywhere. A wrong factor scales every concentration."
                if factors == [1.0]
                else "Dilution factors differ between files; confirm they are right."
            ),
        },
        "confirmation_required": True,
    }


def _describe_class_proposal(files: list[dict[str, Any]]) -> dict[str, Any]:
    from .sample_grouping import propose_grouping

    names = [str(item.get("file_name", "")) for item in files]
    if not names:
        return {"reason": "no files were recognised", "alternatives": [], "groups": {}}
    grouping = propose_grouping(names)
    groups: dict[str, list[str]] = {}
    for item in files:
        groups.setdefault(str(item.get("class_id", "Sample")), []).append(
            str(item.get("file_name", ""))
        )
    chosen = grouping.get("chosen")
    return {
        "reason": grouping.get("reason", ""),
        "groups": {label: len(members) for label, members in sorted(groups.items())},
        "alternatives": [
            {
                "label": " / ".join(candidate["values"]),
                "group_count": candidate["group_count"],
                "smallest_group": candidate["smallest_group"],
                "chosen": chosen is not None and candidate["position"] == chosen["position"],
            }
            for candidate in grouping.get("candidates", [])[:5]
        ],
        "confirmation_required": True,
    }


def _suggested_workset_name(answers: dict[str, Any], inspection: dict[str, Any]) -> str:
    """A name a laboratory would recognise, built from what makes this method distinct."""
    parts = [
        str(answers.get("project_type", "")).upper().replace("LCMS", "LC-MS").replace("GCMS", "GC-MS"),
        str(answers.get("ion_mode", "")),
        _applied_target_omics(answers),
    ]
    library = (answers.get("libraries") or {})
    if isinstance(library, dict) and library.get("lbm_path"):
        parts.append(Path(str(library["lbm_path"])).stem[:24])
    elif inspection.get("vendors"):
        parts.append(str(inspection["vendors"][0]))
    return " ".join(part for part in parts if part).strip()


def build_guided_plan(
    input_path: str,
    answers: dict[str, Any] | None = None,
    workset_id: str = "",
) -> dict[str, Any]:
    supplied = dict(answers or {})
    workset = get_workset(workset_id)
    contract_blockers: list[str] = []
    lab_contract: dict[str, Any] | None = None
    contract_text = str(supplied.get("lab_lipidomics_contract_path") or "").strip()
    metabolomics_text = str(supplied.get("lab_lcms_metabolomics_contract_path") or "").strip()
    # Which laboratory contract the plan is from, by the plan block that reports it.
    lab_kind = "lab_lipidomics" if contract_text else "lab_lcms_metabolomics" if metabolomics_text else ""
    if contract_text and metabolomics_text:
        contract_blockers.append(
            "A plan comes from one laboratory contract; this one names a lipidomics and a metabolomics contract."
        )
    if contract_text:
        # The contract's answers sit under the caller's and a workset's: the caller names the
        # polarity, and may change a method default (a recorded deviation); what the contract
        # fixes for both polarities it fixes here too. A workset's answers are judged with the
        # caller's, since the plan applies them alike.
        from .lab_lipidomics_agent import contract_plan_answers

        given = {**dict((workset or {}).get("answers", {})), **supplied}
        lab_contract = contract_plan_answers(contract_text, given, input_path)
        contract_blockers.extend(lab_contract["blockers"])
        supplied = {**lab_contract["answers"], **given, **lab_contract["fixed"]}
    elif metabolomics_text:
        # As for lipidomics: the contract fixes the libraries, the salt, the standards and the files.
        from .lab_lcms_metabolomics_agent import contract_plan_answers as metabolomics_plan_answers

        given = {**dict((workset or {}).get("answers", {})), **supplied}
        lab_contract = metabolomics_plan_answers(metabolomics_text, given, input_path)
        contract_blockers.extend(lab_contract["blockers"])
        supplied = {**lab_contract["answers"], **given, **lab_contract["fixed"]}
    merged = dict((workset or {}).get("answers", {}))
    # A workset stores answers and workflow_overrides side by side, and only the answers
    # were ever read back: overrides saved into a workset were accepted, written to disk,
    # and then silently ignored by every plan built from it.
    overrides = {
        **dict((workset or {}).get("workflow_overrides", {}) or {}),
        **dict(merged.get("workflow_overrides") or {}),
        **dict(supplied.get("workflow_overrides") or {}),
    }
    merged.update(supplied)
    if lab_kind != "lab_lcms_metabolomics":
        # Reached through a workset, the key would tie this run to a contract nothing here loaded or checked.
        merged.pop("lab_lcms_metabolomics_contract_path", None)
    if overrides:
        merged["workflow_overrides"] = overrides
    merged = name_automatic_rt_maximum_anchors(
        merged,
        saved=_switches_automatic_rt_on(
            {**dict((workset or {}).get("answers", {})), "workflow_overrides": (workset or {}).get("workflow_overrides")}
        ),
    )
    if workset:
        workset = workset_with_maximum_anchors(workset)
    if lab_contract is not None and overrides:
        # Overrides reach the state last, after everything the contract fixed was set.
        if lab_kind == "lab_lipidomics":
            from .lab_lipidomics_agent import contract_override_problems
        else:
            from .lab_lcms_metabolomics_agent import contract_override_problems

        overridden = contract_override_problems(overrides)
        contract_blockers.extend(overridden["blockers"])
        lab_contract["deviations"] = [*lab_contract["deviations"], *overridden["deviations"]]
    unknown_answer_keys = sorted(set(merged) - SUPPORTED_ANSWER_KEYS)
    inspection = inspect_analysis_input(input_path)
    manifest_override = str((merged.get("workflow_overrides") or {}).get("repository_run_manifest") or "")
    if manifest_override:
        inspection["sample_table_proposal"] = adopted_order_proposal(
            manifest_override, inspection.get("files", []), inspection.get("sample_table_proposal")
        )
    questions = _questions(merged)
    if (workset or {}).get("kind") == LAB_LIPIDOMICS_WORKSET_KIND:
        contract_blockers.append(
            f"Workset '{workset.get('id')}' is a laboratory lipidomics workset for both polarities; it fills "
            "msdial_lipidomics_check_inputs, not a guided plan for one."
        )
    if merged.get("sample_table"):
        contract_blockers.extend(sample_table_problems(inspection["files"], merged["sample_table"]))
    blockers: list[str] = list(contract_blockers)
    blockers.extend(_switch_problems(merged))
    blockers.extend(_preview_only_problem(merged))
    if merged.get("alignment_rt_tolerance") not in (None, "") and _alignment_rt_tolerance(merged) is None:
        blockers.append(f"alignment_rt_tolerance '{merged['alignment_rt_tolerance']}' is not a positive number of minutes.")
    official_library: dict[str, Any] | None = None
    if not inspection["files"]:
        blockers.append("No supported analysis files were found at input_path.")
    lab_profile = _is_lab_lipidomics_profile(merged)
    if merged.get("solvent_type") not in (None, ""):
        from .lab_lipidomics import normalize_salt

        salt = normalize_salt(merged["solvent_type"])
        if salt["problem"]:
            blockers.append(f"solvent_type: {salt['problem']}")
    internal_standard_text = str(merged.get("internal_standard_text_path") or "").strip()
    library_standards: list[dict[str, Any]] = []
    if internal_standard_text:
        problems, library_standards = _internal_standard_library_problems(merged, internal_standard_text)
        blockers.extend(problems)
    project_type = str(merged.get("project_type", "")).casefold()
    if project_type and project_type not in SUPPORTED_PROJECT_TYPES:
        blockers.append(
            f"Project type '{project_type}' is not supported by guided execution yet; use LC-MS or GC-MS."
        )
    if merged.get("library_strategy") == "official" and _can_resolve_official(merged):
        catalog_id = _official_catalog_id(merged)
        item = next((entry for entry in catalog_status() if entry["id"] == catalog_id), None)
        official_library = item
        if item and not item.get("downloaded"):
            blockers.append(
                f"Official library '{catalog_id}' is not downloaded. Ask for confirmation, then download it."
            )
    blockers.extend(_target_omics_pin_problems(merged))
    blockers.extend(read_lipid_rt_check_setting(merged.get("lipid_rt_check"))[1])
    if merged.get("lipid_rt_check") is not None and project_type == "gcms":
        blockers.append("lipid_rt_check is an LC-MS setting; a GC-MS run has no lipid RT check. Leave it out.")
    if _path_list((merged.get("libraries") or {}).get("in_silico_msp_paths")) and (
        merged.get("library_strategy") != "tiered_lipid_msp"
    ):
        blockers.append(
            "libraries.in_silico_msp_paths is searched only by library_strategy 'tiered_lipid_msp'; with "
            f"'{merged.get('library_strategy') or 'none'}' it would be left out of the run without a word. Use "
            "'tiered_lipid_msp' for the GLACIER tier. library_strategy 'annotators' searches an in-silico library "
            "with library_kind 'predicted' (and suggestions false, to name nothing from a bare precursor mass), "
            "but under its own label, without the GLACIER evidence tier, citation or preprocessing record."
        )
    annotator_row_problems: list[str] = []
    if merged.get("library_strategy") == "annotators":
        annotator_row_problems = _annotator_row_problems(merged)
        blockers.extend(annotator_row_problems)
        blockers.extend(_predicted_annotator_problems(merged))
    if merged.get("library_strategy") == "tiered_lipid_msp":
        blockers.extend(_tiered_library_problems(merged))
        # The official LBM2 is the lipid-rule tier only when the answers name none of their own.
        if not _tiered_lbm_path(merged):
            item = next(
                (entry for entry in catalog_status() if entry["id"] == "lipidomics"),
                None,
            )
            official_library = item
            if item and not item.get("downloaded"):
                blockers.append(
                    "The official lipidomics LBM library is not downloaded. Ask for confirmation, then download it."
                )
    tuning_strategy = merged.get("parameter_strategy") in {
        "target_peak_count", "auto_peak_range"
    }
    tuning_blocker = "Peak-count tuning requires a diagnostic run and an accepted minimum_peak_height."
    if tuning_strategy and not _has_minimum_peak_height(merged):
        blockers.append(tuning_blocker)

    # An unanswered advisory question leaves a conservative default in place, so the
    # workflow can still be built and shown; only a required one makes it unknowable.
    pending_required = [item for item in questions if item.get("required", True)]
    # A row the annotator table cannot be written from (an unknown threshold preset) leaves the workflow unbuilt:
    # apply_annotators refuses it rather than search the library at settings nobody chose.
    workflow = _workflow(inspection, merged) if not pending_required and not annotator_row_problems else None
    validation: list[dict[str, str]] = []
    if workflow is not None:
        validation = validate_workflow(workflow)
        blockers.extend(
            item["message"] for item in validation if item.get("level") == "error"
        )
    # What stops the one-file diagnostic as well. It runs before a threshold exists, so it cannot
    # wait for ready_to_prepare, yet it starts the Console on input_path and writes beside its
    # files: a plan from a contract may run it only when nothing but the threshold is missing.
    diagnostic_blockers = (
        [item for item in blockers if item != tuning_blocker] if lab_contract is not None else list(contract_blockers)
    )
    return {
        "schema": "msdial-interactive.guided-plan.v1",
        "input": inspection,
        "workset": workset,
        "answers": merged,
        # The first question still to be answered, required or not, so an agent works
        # through them all; readiness below turns only on the required ones.
        "next_question": questions[0] if questions else None,
        "remaining_questions": questions,
        "advisory_questions": [item for item in questions if not item.get("required", True)],
        "workflow": workflow,
        # The second dataset should only have to confirm what changed, which requires
        # that the first one's settings be saved. Nothing here saves them; it says what
        # a workset would hold and what it would deliberately not carry, so the offer
        # can be made with the trade-off visible.
        "workset_suggestion": describe_workset_candidate(
            merged,
            source=workset,
            suggested_name=_suggested_workset_name(merged, inspection),
        ),
        "validation": validation,
        "warnings": [
            *inspection.get("warnings", []),
            *[f"Unknown answers key was not applied: {key}" for key in unknown_answer_keys],
        ],
        "unknown_answer_keys": unknown_answer_keys,
        "blockers": list(dict.fromkeys(blockers)),
        "diagnostic_blockers": list(dict.fromkeys(diagnostic_blockers)),
        "official_library": official_library,
        "ready_to_prepare": not pending_required and not blockers,
        "requires_diagnostic": tuning_strategy and not _has_minimum_peak_height(merged),
        "post_run_actions": {
            "quality_assurance": _as_bool(merged.get("run_qa")),
            # QA checks the standards the run's own library names unless the caller listed others.
            "internal_standards": merged.get("internal_standards") or library_standards,
            "materials_and_methods": _as_bool(
                merged.get("generate_materials_methods")
            ),
        },
        "profile": "lab_lipidomics" if lab_profile else lab_kind,
        **(
            {
                lab_kind: {
                    key: lab_contract[key]
                    for key in ("contract_path", "contract_sha256", "polarity", "deviations", "fixed_keys")
                }
            }
            if lab_contract is not None
            else {}
        ),
    }


def estimate_peak_height(heights: list[float], target_peak_count: int) -> dict[str, Any]:
    values = sorted(float(value) for value in heights if float(value) >= 0)
    target = max(1, int(target_peak_count))
    if not values:
        raise ValueError("The diagnostic result contains no peak heights.")
    index = max(0, len(values) - min(target, len(values)))
    threshold = values[index]
    detected = len(values) - index
    return {
        "minimum_peak_height": threshold,
        "target_peak_count": target,
        "estimated_peak_count": detected,
        "diagnostic_peak_count": len(values),
        "method": "height order statistic",
        "note": "Review this threshold in the Tune parameters view before production use.",
    }


# The finest steps of the user's rule of 2026-10-06. Absolute floors: the search never goes finer.
FINE_THRESHOLD_STEP_QTOF = 10
FINE_THRESHOLD_STEP_FT = 100
# Within the target range, the highest threshold whose estimated count is still at least the lower bound:
# the lower end of 3,000-6,000 (the user's decision of 2026-10-06), for MS/MS of higher quality, since gap
# filling recovers the peaks a threshold leaves out of a file.
SELECTION_RULE = "highest_threshold_keeping_at_least_minimum"


def is_fourier_transform_family(instrument_family: str) -> bool:
    """True for the labels Interactive gives Orbitrap and FT-ICR data ("Fourier-transform MS", "FT-ICR")."""
    family = str(instrument_family or "").casefold()
    return "fourier" in family or "ft-icr" in family or "fticr" in family


# The instrument-family steps of the project contract: the coarse step the range search always starts from.
FAMILY_THRESHOLD_STEP_QTOF = 100
FAMILY_THRESHOLD_STEP_FT = 1000


def family_threshold_step(instrument_family: str) -> int:
    """The coarse step: 1,000 for Fourier-transform data, 100 for every other family (QTOF-type, GC-MS, Unknown)."""
    return FAMILY_THRESHOLD_STEP_FT if is_fourier_transform_family(instrument_family) else FAMILY_THRESHOLD_STEP_QTOF


def fine_threshold_step(coarse_step: int, instrument_family: str = "") -> int:
    """The finest step the range search uses: 10 for QTOF-type data, 100 for Fourier-transform data.

    The user's decision of 2026-10-06. An absolute floor, not a tenth of whatever step a caller passes: a
    caller echoing a fallback's step of 10 back must not get a search in steps of 1, which on the Waters
    MSe demo lands at a threshold of 2, where the median S/N is 2.6. The family decides the floor; without
    one, a step of 1,000 or more is the Fourier-transform family's step. A coarse step at or below the
    floor is its own fine step, so it has no fallback.
    """
    step = max(1, int(coarse_step))
    return min(step, _step_floor(step, instrument_family))


def _step_floor(step: int, instrument_family: str) -> int:
    if is_fourier_transform_family(instrument_family) or int(step) >= 1000:
        return FINE_THRESHOLD_STEP_FT
    return FINE_THRESHOLD_STEP_QTOF


def _count_at_or_above(values: list[float], threshold: float) -> int:
    return len(values) - bisect_left(values, threshold)


def _stepped_threshold(
    values: list[float], step: int, minimum: int, maximum: int
) -> tuple[int, int]:
    """The highest multiple of step whose count is still at least minimum, when its count is in range.

    Counts fall as the threshold rises, so that multiple keeps the fewest peaks of all those keeping at
    least minimum: when its count is above maximum, no multiple of step lands in range, and the result is
    whichever of it and the next multiple is nearer the range (the one keeping more peaks on a tie).
    values are sorted and number more than maximum. Returns (threshold, count at or above it).
    """
    anchor = values[len(values) - minimum]  # the minimum-th largest height
    threshold = int(math.floor(anchor / step)) * step
    while threshold > 0 and _count_at_or_above(values, threshold) < minimum:
        threshold -= step  # a quotient floating point rounded up
    count = _count_at_or_above(values, threshold)
    if count <= maximum:
        return threshold, count
    above = threshold + step
    above_count = _count_at_or_above(values, above)
    if minimum - above_count < count - maximum:
        return above, above_count
    return threshold, count


def estimate_peak_height_range(
    heights: list[float],
    minimum_peak_count: int = 3000,
    maximum_peak_count: int = 6000,
    threshold_step: int = 100,
    instrument_family: str = "",
) -> dict[str, Any]:
    """A Minimum peak height on the instrument-family step that keeps minimum-maximum peaks.

    The user's rules of 2026-10-06:
    - 0 when the zero-threshold count is at most the upper bound;
    - otherwise, of the multiples of the family step (100 for QTOF-type, 1,000 for FT), the HIGHEST whose
      estimated count is still at least the lower bound - the lower end of the range;
    - only when no multiple of the family step lands in range, the same choice in the fine step (10 for
      QTOF-type, 100 for FT: fine_threshold_step), and never finer;
    - when even the fine step misses, the candidate nearest the range, marked out of range with a
      warning.

    The family step is ALWAYS the coarse step. instrument_family decides it (family_threshold_step), and
    threshold_step is only a request: one below the fine step is raised to it, and any other that is not
    the family step (one between the fine step and the family step, a fallback's step echoed back, or a
    step of 15) is recorded as requested_threshold_step, with a warning, and never replaces the family
    step. Until 0.5.28's review, a requested step of 100 on FT data was searched as the coarse step, so
    MTBLS2207's DDA unit got 19,700 where the rule gives 19,000, recorded as coarse step 100 with no
    fallback. Only without a family does the request name one: 1,000 or more is the FT family's step,
    anything else the QTOF-type family's. A threshold_step of 0 is no request.

    threshold_step in the result is the step actually used, coarse_threshold_step the family step,
    step_fallback and fallback_reason ("no_coarse_step_in_range" or None) say whether and why the fine
    step was used. coarse_minimum_peak_height and coarse_estimated_peak_count keep what the family step
    alone chose, so a fallback can be read against it. requested_step_disposition says what became of a
    request: None (none made), "family_step", "fine_step" (the fine step, used only on a fallback),
    "raised_to_fine_step" (below it) or "recorded_only".
    """
    values = sorted(float(value) for value in heights if float(value) >= 0)
    minimum = max(1, int(minimum_peak_count))
    maximum = max(minimum, int(maximum_peak_count))
    requested_value = int(threshold_step or 0)
    requested_step = requested_value if requested_value > 0 else None
    if str(instrument_family or "").strip():
        step = family_threshold_step(instrument_family)
    else:
        step = FAMILY_THRESHOLD_STEP_FT if (requested_step or 0) >= 1000 else FAMILY_THRESHOLD_STEP_QTOF
    fine_step = fine_threshold_step(step, instrument_family)
    if requested_step is None:
        disposition = None
    elif requested_step == step:
        disposition = "family_step"
    elif requested_step == fine_step:
        disposition = "fine_step"
    elif requested_step < fine_step:
        disposition = "raised_to_fine_step"
    else:
        disposition = "recorded_only"
    request_warnings: list[str] = []
    if requested_step is not None and requested_step != step:
        request_warnings.append(
            f"A threshold_step of {requested_step} was requested. The instrument-family step "
            f"({step}{', ' + str(instrument_family) if str(instrument_family or '').strip() else ''}) is always "
            f"the coarse step and {fine_step} the finest step, used only when no multiple of {step} lands in "
            "range"
            + (f"; a request below {fine_step} is raised to it" if requested_step < fine_step else "")
            + ". The request is recorded as requested_threshold_step and was not searched."
        )
    if not values:
        raise ValueError("The diagnostic result contains no peak heights.")
    common = {
        "target_peak_count_min": minimum,
        "target_peak_count_max": maximum,
        "diagnostic_peak_count": len(values),
        "requested_threshold_step": requested_step,
        "requested_step_disposition": disposition,
        "coarse_threshold_step": step,
        "fine_threshold_step": fine_step,
        "instrument_family": str(instrument_family or ""),
        "selection_rule": SELECTION_RULE,
        "method": "quantized height-range search",
    }

    if len(values) <= maximum:
        return {
            "minimum_peak_height": 0,
            "estimated_peak_count": len(values),
            "threshold_step": step,
            **common,
            "step_fallback": False,
            "fallback_reason": None,
            "coarse_minimum_peak_height": 0,
            "coarse_estimated_peak_count": len(values),
            "within_target_range": minimum <= len(values) <= maximum,
            "warnings": list(request_warnings),
            "note": (
                "The zero-threshold diagnostic did not exceed the upper peak-count bound; "
                "the threshold is kept at zero."
            ),
        }

    coarse_threshold, coarse_detected = _stepped_threshold(values, step, minimum, maximum)
    threshold, detected, used_step = coarse_threshold, coarse_detected, step
    fallback = not (minimum <= coarse_detected <= maximum) and fine_step < step
    if fallback:
        threshold, detected = _stepped_threshold(values, fine_step, minimum, maximum)
        used_step = fine_step
    within = minimum <= detected <= maximum
    warnings: list[str] = list(request_warnings)
    if not within:
        warnings.append(
            f"No Minimum peak height in steps of {used_step} gives {minimum}-{maximum} peaks: the "
            f"nearest, {threshold}, keeps {detected} of the {len(values)} found at zero threshold. "
            + (
                f"The family step {step} was tried first and a step of {fine_step} is the finest the "
                "search uses. "
                if fallback
                else ""
            )
            + "The threshold is out of the target range; review it before a production run."
        )
    if fallback:
        note = (
            f"No multiple of the instrument-family step {step} gave {minimum}-{maximum} peaks "
            f"(nearest {coarse_threshold}, {coarse_detected} peaks), so the search fell back to "
            f"steps of {fine_step}, the finest it uses."
        )
    else:
        note = (
            "The threshold is the highest multiple of the instrument-family step that still keeps "
            f"at least {minimum} peaks. Review the diagnostic count when no stepped threshold can "
            "enter the requested range."
        )
    return {
        "minimum_peak_height": threshold,
        "estimated_peak_count": detected,
        "threshold_step": used_step,
        **common,
        "step_fallback": fallback,
        "fallback_reason": "no_coarse_step_in_range" if fallback else None,
        "coarse_minimum_peak_height": coarse_threshold,
        "coarse_estimated_peak_count": coarse_detected,
        "within_target_range": within,
        "warnings": warnings,
        "note": note,
    }


def representative_instrument_family(
    selected: dict[str, Any], declared_instrument: str = ""
) -> dict[str, Any]:
    """The instrument family the diagnostic's threshold step is chosen by, and what it rests on.

    The file itself first: its format is read again when it is on disk, so a row made before an mzML's
    header was read (every mzML was QTOF before 0.5.28) cannot keep a Q Exactive on steps of 100. Only when
    the file's family is a format default - an mzML whose header names no instrument, a Bruker or
    unrecognised .d - does a repository's declared instrument (the Catalog handoff's technical_settings.
    instrument) decide, and only to name a Fourier-transform family. A vendor format or an mzML header
    that names a TOF is evidence about the file, and a declaration does not overrule it.
    """
    row = dict(selected or {})
    path_text = str(row.get("file_path") or "").strip()
    if path_text and Path(path_text).exists():
        row.update(detect_raw_format(path_text))
    family = str(row.get("instrument_family") or "Unknown")
    source = str(row.get("instrument_family_source") or "file_row")
    result: dict[str, Any] = {"instrument_family": family, "instrument_family_source": source}
    if row.get("instrument_evidence"):
        result["instrument_evidence"] = str(row["instrument_evidence"])
    declared = str(declared_instrument or "").strip()
    if declared:
        result["declared_instrument"] = declared
        named = instrument_family_from_text([declared])
        if named is not None and source == FAMILY_FROM_FORMAT_DEFAULT and not is_fourier_transform_family(family):
            result.update(
                instrument_family=named[0],
                instrument_family_source="repository_declared_instrument",
                instrument_evidence=named[1],
            )
    return result


# The suffixes whose instrument family a vendor format fixed before 0.5.28 (Thermo .raw FT; Waters .raw, SCIEX
# and Shimadzu QTOF or GC-MS). Every other family then was a format default: an mzML was QTOF unread, and a .d
# was QTOF whatever its vendor.
_LEGACY_VENDOR_SUFFIXES = {".raw", ".wiff", ".wiff2", ".lcd", ".qgd"}


def _legacy_family_source(profile: dict[str, Any]) -> str:
    """What a profile recorded before 0.5.28, which kept no instrument_family_source, rested on."""
    if is_fourier_transform_family(str(profile.get("instrument_family") or "")):
        return FAMILY_FROM_VENDOR_FORMAT
    suffix = Path(str(profile.get("file_path") or "")).suffix.lower()
    return FAMILY_FROM_VENDOR_FORMAT if suffix in _LEGACY_VENDOR_SUFFIXES else FAMILY_FROM_FORMAT_DEFAULT


def current_peak_tuning_profile(
    profile: dict[str, Any], declared_instrument: str = ""
) -> dict[str, Any]:
    """A stored diagnostic's representative, its instrument family worked out again by this version.

    The estimate reads the family and the family step from the diagnostic's peak_tuning_profile, which the
    version that STARTED the diagnostic wrote. Before 0.5.28 every mzML was QTOF, so MTBLS2207's Orbitrap
    ID-X diagnostic, re-estimated from its manifest, kept QTOF and steps of 100 (19,700 where the rule gives
    19,000 in steps of 1,000), and the new peak_height_diagnostics entry said QTOF. The family is read again
    the way a new diagnostic reads it (representative_instrument_family): the representative file's own
    format and mzML header when it is on disk, else the stored family, which for a pre-0.5.28 profile with
    no recorded source is a format default unless a vendor format fixed it (_legacy_family_source), so a
    repository's declared instrument can still name an FT family once the raw data are deleted.

    threshold_step becomes the re-derived family's step, and instrument_family_source says what the family
    now rests on. When the family or the step changes, instrument_family_rederived is true and
    stored_peak_tuning_profile keeps what was stored, so the record shows both. The stored
    diagnostic-job.json is not rewritten: it is the record of what the diagnostic was started with.
    """
    stored = dict(profile or {})
    row: dict[str, Any] = {
        "file_path": stored.get("file_path") or "",
        "instrument_family": stored.get("instrument_family") or "Unknown",
        "instrument_family_source": stored.get("instrument_family_source") or _legacy_family_source(stored),
    }
    if stored.get("instrument_evidence"):
        row["instrument_evidence"] = stored["instrument_evidence"]
    family = representative_instrument_family(row, declared_instrument)
    current = {
        key: value for key, value in stored.items()
        if key not in {"instrument_evidence", "declared_instrument", "stored_peak_tuning_profile",
                       "instrument_family_rederived"}
    }
    current.update(family)
    current["threshold_step"] = family_threshold_step(family["instrument_family"])
    changed = (str(stored.get("instrument_family") or ""), int(stored.get("threshold_step") or 0)) != (
        current["instrument_family"], current["threshold_step"]
    )
    current["instrument_family_rederived"] = changed
    if changed:
        current["stored_peak_tuning_profile"] = {
            "instrument_family": stored.get("instrument_family"),
            "instrument_family_source": stored.get("instrument_family_source"),
            "threshold_step": stored.get("threshold_step"),
        }
    return current


def select_peak_tuning_representative(
    files: list[dict[str, Any]], requested_file: str = "", declared_instrument: str = ""
) -> dict[str, Any]:
    """The diagnostic's representative file, its instrument family and the family's threshold step.

    declared_instrument is a repository unit's declared instrument text, read only when the file's own
    format leaves the family at a default (representative_instrument_family).
    """
    if not files:
        raise ValueError("No analysis file is available for peak-count tuning.")
    requested = str(requested_file or "").strip().casefold()
    if requested:
        selected = next(
            (item for item in files if str(item.get("file_path") or "").casefold() == requested),
            None,
        )
        if selected is None:
            raise ValueError("The requested representative file is not part of this analysis unit.")
        reason = "user-selected"
    else:
        qc = [item for item in files if _is_qc_file(item)]
        # Without a QC, the nearest Sample: a Standard is a chemical mix, not the matrix the
        # threshold is for. Other non-Blank files only when there is no Sample.
        samples = [
            item for item in files
            if console_file_type(item.get("file_type") or "Sample") == "Sample"
            and not _is_blank_file(item)
        ]
        candidates = qc or samples or [item for item in files if not _is_blank_file(item)] or list(files)
        orders = [_order_number(item) for item in files]
        midpoint = (min(orders) + max(orders)) / 2 if orders else 0
        selected = min(
            candidates,
            key=lambda item: (
                abs(_order_number(item) - midpoint),
                str(item.get("file_path") or "").casefold(),
            ),
        )
        reason = (
            "QC-nearest-run-midpoint" if qc
            else "sample-nearest-run-midpoint" if samples
            else "non-blank-nearest-run-midpoint"
        )
    family = representative_instrument_family(selected, declared_instrument)
    threshold_step = family_threshold_step(family["instrument_family"])
    return {
        "file": selected,
        "file_path": str(selected.get("file_path") or ""),
        "file_name": str(selected.get("file_name") or ""),
        "selection_reason": reason,
        **family,
        "threshold_step": threshold_step,
        "target_peak_count_min": 3000,
        "target_peak_count_max": 6000,
    }


def _has_minimum_peak_height(answers: dict[str, Any]) -> bool:
    value = answers.get("minimum_peak_height")
    return value is not None and str(value).strip() != ""


def _is_qc_file(item: dict[str, Any]) -> bool:
    values = (
        item.get("file_type"), item.get("class_id"), item.get("file_name")
    )
    return console_file_type(values[0]) == "QC" or str(values[1] or "").strip().casefold() == "qc" or any(
        token == "qc"
        for token in str(values[2] or "").replace("-", "_").casefold().split("_")
    )


def _is_blank_file(item: dict[str, Any]) -> bool:
    return console_file_type(item.get("file_type")) == "Blank" or (
        str(item.get("class_id") or "").strip().casefold() == "blank"
    )


def _questions(answers: dict[str, Any]) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []

    def ask(
        identifier: str,
        prompt: str,
        choices: list[str] | None = None,
        required: bool = True,
    ) -> None:
        # A question is required when proceeding without it would mean guessing. Where a
        # conservative default exists and is the honest one, the question is still put --
        # it is the analyst's to answer -- but it does not hold the plan hostage.
        result.append(
            {
                "id": identifier,
                "prompt": prompt,
                "choices": choices or [],
                "required": required,
                "presentation": "neutral",
            }
        )

    project_type = str(answers.get("project_type", "")).casefold()
    if not project_type:
        ask("project_type", "Is this LC-MS or GC-MS data?", ["lcms", "gcms"])
        return result
    if project_type not in SUPPORTED_PROJECT_TYPES:
        return result
    if project_type == "lcms":
        if not answers.get("ion_mode"):
            ask("ion_mode", "Which ion mode was used?", ["Positive", "Negative"])
        if not _applied_target_omics(answers):
            ask("target_omics", "Is the target Metabolomics or Lipidomics?", ["Metabolomics", "Lipidomics"])
    if not answers.get("parameter_strategy"):
        ask(
            "parameter_strategy",
            "Use template defaults, automatically tune to 3,000-6,000 peaks, or choose an exact target?",
            ["default", "auto_peak_range", "target_peak_count"],
        )
    elif answers.get("parameter_strategy") == "target_peak_count" and not answers.get(
        "target_peak_count"
    ):
        ask("target_peak_count", "Approximately how many peaks should one representative sample contain?")
    if project_type == "lcms":
        if "execute_rt_correction" not in answers:
            ask("execute_rt_correction", "Apply retention-time correction?", ["false", "true"])
        elif switch_value(answers.get("execute_rt_correction")):
            if not answers.get("rt_correction_anchor_path"):
                ask("rt_correction_anchor_path", "Provide the RT-correction anchor library path.")
            if not answers.get("rt_correction_peak_selection_mode"):
                ask(
                    "rt_correction_peak_selection_mode",
                    "How should an anchor peak be selected?",
                    ["HighestIntensity", "ClosestToReferenceRt", "Weighted"],
                )
        elif "execute_automatic_rt_correction" not in answers:
            ask(
                "execute_automatic_rt_correction",
                (
                    "Apply automatic RT correction only during alignment, using anchors "
                    "learned from the detected features?"
                ),
                ["false", "true"],
                required=False,
            )
        elif switch_value(answers.get("execute_automatic_rt_correction")) and canonical_anchor_mode(
            answers.get("automatic_rt_correction_anchor_mode")
        ) in {"UserOnly", "Hybrid"} and not str(
            answers.get("automatic_rt_correction_anchor_library_path") or ""
        ).strip():
            ask(
                "automatic_rt_correction_anchor_library_path",
                (
                    "Provide the automatic RT correction anchor library (Name, RT(min), RT tol.(min), m/z, "
                    "m/z tol., Minimum height, T/F); UserOnly and Hybrid read their anchors from it."
                ),
            )
    if project_type == "gcms" and not answers.get("gcms_retention_type"):
        ask("gcms_retention_type", "Use retention time or retention index?", ["RT", "RI"])
    if project_type == "gcms" and answers.get("gcms_retention_type") == "RI":
        if not answers.get("gcms_ri_compound_type"):
            ask("gcms_ri_compound_type", "Use Kovats alkane RI or Fiehn FAME RI?", ["Alkanes", "Fames"])
        if not answers.get("gcms_ri_standard_path") and not answers.get("gcms_ri_dictionary_path"):
            ask("gcms_ri_standard_path", "Provide the alkane/FAME carbon-number and RT file path.")
    # The laboratory lipidomics profile: what the analysis is for, the salt, the laboratory's LBM2,
    # the annotation RT tolerance and where the run writes are decisions only the analyst can make,
    # and each of them changes the result without a word when it is left to a default.
    lab_profile = _is_lab_lipidomics_profile(answers)
    if lab_profile and not str(answers.get("analysis_purpose") or "").strip():
        ask(
            "analysis_purpose",
            "What do you want to learn from this analysis: the question, the biological comparison, "
            "whether annotation or comparative profiling is central, and the outputs you need?",
        )
    if lab_profile and not str(answers.get("solvent_type") or "").strip():
        ask(
            "solvent_type",
            "Which salt is in the mobile phase? It decides which negative-mode LBM records MS-DIAL "
            "searches (acetate or formate adducts), and an unknown value is silently read as CH3COONH4.",
            ["CH3COONH4", "HCOONH4", "NH4HCO3"],
        )
    if not answers.get("library_strategy") or answers.get("library_strategy") == "ask":
        ask(
            "library_strategy",
            "Which annotation libraries should be used?",
            ["official", "existing", "tiered_lipid_msp", "annotators", "none"],
        )
    elif answers.get("library_strategy") == "annotators" and not (answers.get("libraries") or {}).get("annotators"):
        ask(
            "libraries",
            "Provide libraries.annotators: each library's kind (msp or lbm), path, priority, thresholds, "
            "retention_time (none or use) and rt_tolerance, as msdial_lcms_metabolomics_write_contract writes them.",
        )
    elif (
        lab_profile
        and answers.get("library_strategy") == "existing"
        and not str((answers.get("libraries") or {}).get("lbm_path") or "").strip()
    ):
        ask(
            "libraries",
            "Provide libraries.lbm_path, the laboratory's .lbm2 library for this chromatography; "
            "msp_paths and text_paths are optional.",
        )
    elif answers.get("library_strategy") == "existing" and not _has_existing_library(answers):
        ask(
            "libraries",
            "Provide msp_paths and optional text_paths/lbm_path for the existing libraries.",
        )
    elif answers.get("library_strategy") == "tiered_lipid_msp" and not _has_msp_library(answers):
        ask(
            "libraries",
            "Provide one msp_paths entry, searched as both the high- and the low-quality MSP tier, and "
            "libraries.lbm_path, the .lbm2 library of the lipid-rule tier; without lbm_path the official "
            "LBM library is that tier. Optionally, one libraries.in_silico_msp_paths entry, this ion mode's "
            "in-silico MSP, searched as a fourth tier below them (labelled and cited as GLACIER only where its "
            "file name says GLACIER).",
        )
    # Once a library is settled, how its retention times should be used is the next
    # decision, and it belongs to the analyst: a library built for this chromatography
    # is normally scored and filtered on retention time, one built elsewhere must not be,
    # and no property of the file says which this is.
    strategy = str(answers.get("library_strategy") or "")
    library_chosen = strategy in {"official", "existing", "tiered_lipid_msp"} and (
        strategy != "existing" or _has_existing_library(answers)
    )
    if library_chosen and "use_retention_time_for_annotation" not in answers:
        ask(
            "use_retention_time_for_annotation",
            "Does this library carry retention times for this chromatography, so that "
            "annotation should be scored and filtered on them?",
            ["true", "false"],
            required=lab_profile,
        )
    if (
        library_chosen
        and _as_bool(answers.get("use_retention_time_for_annotation"))
        and answers.get("retention_time_tolerance") is None
    ):
        ask(
            "retention_time_tolerance",
            "Within how many minutes of the library retention time should a match be accepted?",
            required=lab_profile,
        )
    if lab_profile and not str(answers.get("output_root") or "").strip():
        # Unasked, the run writes its method, alignment and project into the raw-data folder.
        ask(
            "output_root",
            "Where should this run write its method, alignment and project? Not the raw-data "
            "folder, a code checkout or a temporary folder.",
        )
    if "dilution_factor" not in answers:
        ask(
            "dilution_factor",
            "What dilution factor applies to these samples? It scales every concentration, "
            "and 1 is a default rather than a value read from the data.",
            required=False,
        )
    if "stage_inputs" not in answers:
        ask(
            "stage_inputs",
            "MS-DIAL writes its per-file intermediates beside the files it reads, so "
            "running against the data where it sits will add .dcl, .pai2 and tag files "
            "to that folder. Copy the raw data into the output folder first?",
            ["true", "false"],
            required=False,
        )
    if "number_of_threads" not in answers:
        ask(
            "number_of_threads",
            "How many threads should MS-DIAL use on this machine?",
            required=False,
        )
    # The one question worth blocking on. Every downstream comparison is drawn along
    # this axis, correcting it afterwards means re-running, and answering it costs a
    # word. A repository reanalysis has its own gate and no analyst to ask, so it is
    # raised only where the classes came from reading file names.
    # "false" is not an answer to it: the plan would go ahead with the classes it was just told are
    # wrong. A sample_table is the assignment to use instead.
    if not answers.get("repository_metadata_path") and (
        "class_assignment_confirmed" not in answers
        or (not _as_bool(answers.get("class_assignment_confirmed")) and not answers.get("sample_table"))
    ):
        ask(
            "class_assignment_confirmed",
            "The Class assignment was read from the file names. Confirm it is the "
            "comparison this experiment is about, or give the assignment to use as "
            "sample_table (file_name with class_id, file_type, analytical_order, batch_order, "
            "factor and included).",
            ["true", "false"],
        )
    if project_type == "lcms" and "run_qa" not in answers:
        ask("run_qa", "Generate the LC-MS quality-assurance report after analysis?", ["true", "false"])
    if "generate_materials_methods" not in answers:
        ask(
            "generate_materials_methods",
            "Generate Materials and Methods text and supplementary tables?",
            ["true", "false"],
        )
    return result


def _alignment_rt_tolerance(answers: dict[str, Any]) -> float | None:
    """The alignment_rt_tolerance answer in minutes, or None when it is not given or not a positive number."""
    value = answers.get("alignment_rt_tolerance")
    if value in (None, "") or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) and number > 0 else None


def _switches_automatic_rt_on(answers: dict[str, Any]) -> bool:
    given = {**answers, **dict(answers.get("workflow_overrides") or {})}
    return bool(switch_value(given.get("execute_automatic_rt_correction")))


def name_automatic_rt_maximum_anchors(answers: dict[str, Any], *, saved: bool) -> dict[str, Any]:
    """The answers with the maximum anchors written out where they switch the correction on without a number.

    A plan's answers are recorded beside the run and saved as worksets, so the number a run used must be in
    them, not in the start value of the version, or in the parameter template, that is there when they are read.
    A number in the answers or in workflow_overrides is kept, then the parameter template's. Without one, a
    template that itself switches the correction on means the Console's 6, and answers given now start with 12.
    Saved ones (saved=True) were written when the start value was 6, and still mean 6. When they name no template,
    today's default template counts only if it switches the correction on: a new MS-DIAL writes its start value,
    12, beside a correction it leaves off.
    """
    if (
        str(answers.get("project_type", "")).casefold() == "gcms"
        or not _switches_automatic_rt_on(answers)
        or AUTOMATIC_RT_CORRECTION_MAXIMUM_ANCHORS in {**answers, **dict(answers.get("workflow_overrides") or {})}
    ):
        return answers
    template = parse_method(_lcms_template_path(answers, load_user_settings()))
    template_on = switch_value(template.get("execute automatic rt correction for alignment"))
    number = (
        AUTOMATIC_RT_CORRECTION_DEFAULTS[AUTOMATIC_RT_CORRECTION_MAXIMUM_ANCHORS]
        if saved or template_on
        else AUTOMATIC_RT_CORRECTION_NEW_ANALYSIS_MAXIMUM_ANCHORS
    )
    if template_on or not saved or answers.get("template_path"):
        try:
            number = automatic_rt_correction_value(
                AUTOMATIC_RT_CORRECTION_MAXIMUM_ANCHORS, template.get("automatic rt correction maximum anchors", "")
            )
        except ValueError:
            pass  # No number there.
    return {**answers, AUTOMATIC_RT_CORRECTION_MAXIMUM_ANCHORS: number}


def workset_with_maximum_anchors(workset: dict[str, Any]) -> dict[str, Any]:
    """The workset with the maximum anchors its saved answers mean, so that a copy of them keeps it."""
    answers = dict(workset.get("answers") or {})
    named = name_automatic_rt_maximum_anchors(
        {**answers, "workflow_overrides": workset.get("workflow_overrides") or answers.get("workflow_overrides")},
        saved=True,
    )
    key = AUTOMATIC_RT_CORRECTION_MAXIMUM_ANCHORS
    return {**workset, "answers": {**answers, key: named[key]}} if key in named else workset


def _lcms_template_path(answers: dict[str, Any], settings: dict[str, Any]) -> Path:
    return _existing_path(
        answers.get("template_path") or settings.get("template_path"),
        RESOURCES / "msdial_console_param4lipidomics.txt",
    )


def _workflow(inspection: dict[str, Any], answers: dict[str, Any]) -> dict[str, Any]:
    project_type = str(answers["project_type"]).casefold()
    settings = load_user_settings()
    queries_path = _existing_path(
        answers.get("queries_path") or settings.get("queries_path"),
        RESOURCES / "LbmQueries.txt",
    )
    if project_type == "gcms":
        template = _existing_path(
            answers.get("template_path"),
            RESOURCES / "gcms_console_param_kovats.txt",
        )
    else:
        template = _lcms_template_path(answers, settings)
    loaded = load_parameter_template(template, queries_path)
    state = dict(loaded["workflow"])
    if project_type == "lcms":
        # The template's LBM score cutoffs, which the method writer used to replace with its own.
        lbm = loaded.get("lbm_annotator") or {}
        for state_key, template_key in LBM_TEMPLATE_CUTOFFS.items():
            if template_key in lbm:
                state[state_key] = lbm[template_key]
    output_root = str(answers.get("output_root") or inspection["default_output_root"])
    run_qa = _as_bool(answers.get("run_qa"))
    state.update(
        {
            "files": copy.deepcopy(inspection["files"]),
            "sample_table_proposal": copy.deepcopy(
                inspection.get("sample_table_proposal", {})
            ),
            "project_type": project_type,
            "ion_mode": answers.get("ion_mode", "Positive"),
            "target_omics": _applied_target_omics(answers) or "Metabolomics",
            "console_path": str(
                answers.get("console_path")
                or settings.get("console_path")
                or _default_console_path()
            ),
            "template_path": str(template.resolve()),
            "output_root": output_root,
            "run_qa": run_qa,
            "generate_materials_methods": _as_bool(answers.get("generate_materials_methods")),
            "height_matrix_export": _as_bool(
                answers.get("height_matrix_export", run_qa)
            ),
            "export_folder_path": str(
                answers.get("export_folder_path") or (output_root if run_qa else "")
            ),
            "project_store": _as_bool(answers.get("project_store", True)),
            "together_with_alignment": True,
            "stage_inputs": False,
            # A template's switches and paths are the defaults an answer overrides: a template that enables a
            # correction keeps it unless the answers say otherwise (CONF-34). A switch is a recognised yes or no
            # (build_guided_plan refuses any other spelling).
            "execute_rt_correction": bool(
                switch_value(answers.get("execute_rt_correction", state.get("execute_rt_correction", False)))
            ),
            "rt_correction_anchor_path": str(
                answers.get("rt_correction_anchor_path", state.get("rt_correction_anchor_path", ""))
            ),
            "rt_correction_selection_path": str(
                answers.get("rt_correction_selection_path", state.get("rt_correction_selection_path", ""))
            ),
            "rt_correction_peak_selection_mode": answers.get(
                "rt_correction_peak_selection_mode",
                state.get("rt_correction_peak_selection_mode", "HighestIntensity"),
            ),
            "rt_correction_peak_selection_rt_weight": float(
                answers.get(
                    "rt_correction_peak_selection_rt_weight",
                    state.get("rt_correction_peak_selection_rt_weight", 0.5),
                )
            ),
            "execute_automatic_rt_correction": bool(
                switch_value(
                    answers.get(
                        "execute_automatic_rt_correction", state.get("execute_automatic_rt_correction", False)
                    )
                )
            ),
            # One table of defaults for every entry point; a fractional anchor count is kept
            # as given so validation refuses it instead of int() truncating it.
            **{
                key: automatic_rt_correction_value(
                    key, answers.get(key, state.get(key, default))
                )
                for key, default in AUTOMATIC_RT_CORRECTION_DEFAULTS.items()
            },
            "alignment_light_mode": _as_bool(answers.get("alignment_light_mode", False)),
            "library_provenance": copy.deepcopy(
                answers.get("library_provenance", [])
            ),
        }
    )
    if _alignment_rt_tolerance(answers) is not None:
        state["alignment_rt_tolerance"] = _alignment_rt_tolerance(answers)
    # Unlike the keys above it has no default here: unset, it is not written, and a Console with
    # MsdialWorkbench#826 uses its own 1.5 min while one without it is never handed a key it does
    # not know. A template line for it reached the state through load_parameter_template.
    # MsdialWorkbench#845's settings, as given; unset, none is written and the Console runs Automatic.
    # The approval of an anchor library is not an answer: it is the record written beside the library,
    # which the run finds there (workflow.automatic_rt_anchor_library_record).
    for key in AUTOMATIC_RT_ANCHOR_METHOD_KEYS:
        if key == AUTOMATIC_RT_CORRECTION_PREVIEW_ONLY or key not in answers:
            continue
        value = answers[key]
        if value is None or (isinstance(value, str) and not value.strip()):
            state.pop(key, None)
        else:
            state[key] = value.strip() if isinstance(value, str) else value
    if AUTOMATIC_RT_CORRECTION_LOCAL_SUPPORT_RT_WINDOW in answers:
        window = answers[AUTOMATIC_RT_CORRECTION_LOCAL_SUPPORT_RT_WINDOW]
        if window is None or (isinstance(window, str) and not window.strip()):
            state.pop(AUTOMATIC_RT_CORRECTION_LOCAL_SUPPORT_RT_WINDOW, None)
        else:
            state[AUTOMATIC_RT_CORRECTION_LOCAL_SUPPORT_RT_WINDOW] = window
    if answers.get("smoothing_method"):
        state["smoothing_method"] = str(answers["smoothing_method"])
    if answers.get("minimum_peak_height") is not None:
        state["minimum_peak_height"] = float(answers["minimum_peak_height"])
    if 'aif_ms2_amplitude_factor' in answers:
        state['aif_ms2_amplitude_factor'] = answers['aif_ms2_amplitude_factor']
    acquisition_type = answers.get("acquisition_type")
    if project_type == "gcms" and not acquisition_type:
        acquisition_type = "None"
    if acquisition_type:
        for item in state["files"]:
            item["acquisition_type"] = acquisition_type
    _apply_libraries(state, loaded, answers)
    _apply_retention_time_use(state, answers)
    if project_type == "lcms":
        _apply_internal_standard_library(state, answers)
        # Every setting of the check, the ones the answer leaves out at the Console's defaults; a setting the
        # plan refused is not applied (build_guided_plan blocks on it). An answer replaces the parameter
        # template's own lines (load_parameter_template), refused ones too.
        lipid_rt_setting, _ = read_lipid_rt_check_setting(answers.get("lipid_rt_check"))
        if lipid_rt_setting:
            state["lipid_rt_check"] = lipid_rt_setting
            state.pop("lipid_rt_check_template_problems", None)
    else:
        state.pop("lipid_rt_check", None)
        state.pop("lipid_rt_check_template_problems", None)
    if answers.get("number_of_threads") is not None:
        state["number_of_threads"] = max(1, int(answers["number_of_threads"]))
    if answers.get("stage_inputs") is not None:
        state["stage_inputs"] = _as_bool(answers.get("stage_inputs"))
    if answers.get("dilution_factor") is not None:
        factor = float(answers["dilution_factor"])
        if factor > 0:
            for item in state["files"]:
                item["factor"] = factor
    if answers.get("sample_table"):
        # The confirmed table is the more specific answer, so it is applied after the run-wide
        # acquisition type and dilution factor; its problems are the plan's blockers.
        state["files"] = apply_sample_table(state["files"], answers["sample_table"])["files"]
    if str(answers.get("solvent_type") or "").strip():
        from .lab_lipidomics import normalize_salt

        # An unknown spelling is kept as given, for validate_workflow to refuse by name.
        state["solvent"] = normalize_salt(answers["solvent_type"])["salt"] or str(answers["solvent_type"]).strip()
    if answers.get("export_annotation_candidates") is not None:
        state["export_annotation_candidates"] = _as_bool(answers.get("export_annotation_candidates"))
    if _is_lab_lipidomics_profile(answers):
        state["lab_lipidomics_profile"] = True
        state["analysis_purpose"] = str(answers.get("analysis_purpose") or "").strip()
        contract_path = str(answers.get("lab_lipidomics_contract_path") or "").strip()
        if contract_path:
            state["lab_lipidomics_contract_path"] = str(Path(contract_path).expanduser().resolve())
    metabolomics_contract = str(answers.get("lab_lcms_metabolomics_contract_path") or "").strip()
    if metabolomics_contract:
        state["lab_lcms_metabolomics_contract_path"] = str(Path(metabolomics_contract).expanduser().resolve())
        state["analysis_purpose"] = str(answers.get("analysis_purpose") or "").strip()
    if project_type == "lcms":
        ion_mode = str(state["ion_mode"])
        state["selected_adducts"] = [
            item["adduct"]
            for item in read_adducts(
                RESOURCES / f"AdductIonResource_{ion_mode}.txt", ion_mode
            )
            if item.get("selected")
        ]
        queries = read_lipid_queries(queries_path)
        state["selected_lipids"] = [
            item
            for item in queries
            if item.get("ion_mode") == ion_mode
            and (state["target_omics"] == "Lipidomics" or state.get("lbm_path"))
        ]
    else:
        state.update(
            {
                "gcms_retention_type": answers.get("gcms_retention_type", "RT"),
                "gcms_alignment_index_type": answers.get(
                    "gcms_alignment_index_type", answers.get("gcms_retention_type", "RT")
                ),
                "gcms_ri_compound_type": answers.get("gcms_ri_compound_type", "Alkanes"),
                "gcms_ri_source": answers.get("gcms_ri_source", "single"),
                "gcms_ri_standard_path": str(answers.get("gcms_ri_standard_path", "")),
                "gcms_ri_dictionary_path": str(answers.get("gcms_ri_dictionary_path", "")),
            }
        )
    overrides = dict(answers.get("workflow_overrides") or {})
    state.update(overrides)
    if str(state.get("repository_run_manifest") or "").strip():
        # A repository unit's MS1 and MS2 data type are what its inputs deliver to MS-DIAL where they all
        # agree (the stored representation for a reader that passes it on, Centroid for one that centroids),
        # not the template's; the decision and its basis are kept as data_type_provenance.
        from .repository_reanalysis import DATA_TYPE_KEYS, apply_delivered_data_types

        apply_delivered_data_types(state, explicit=[key for key in DATA_TYPE_KEYS if key in overrides])
    _adopt_recorded_analytical_order(state)
    repository_metadata_path = str(answers.get("repository_metadata_path") or "").strip()
    if repository_metadata_path:
        from .repository_metadata import metadata_workspace_from_file

        state["repository_metadata"] = metadata_workspace_from_file(repository_metadata_path)
        state["repository_metadata_source_path"] = str(
            Path(repository_metadata_path).expanduser().resolve()
        )
    state["target_omics_record"] = target_omics_record(answers, state)
    return state


def _applied_target_omics(answers: dict[str, Any]) -> str:
    """The project's target omics: target_omics_pin where given, else the target_omics answer, as given.

    A campaign profile pins the target omics of every unit (Lipidomics, the author's decision D7 of
    2026-10-25) without overwriting target_omics, which keeps what Interactive's repository answer seed put
    there. A pin is matched to its choice in any letter case; one that is neither is a plan blocker.
    """
    pin = str(answers.get("target_omics_pin") or "").strip()
    if pin:
        return next((choice for choice in TARGET_OMICS_CHOICES if choice.casefold() == pin.casefold()), pin)
    value = answers.get("target_omics")
    return "" if value is None else str(value)


def _target_omics_pin_problems(answers: dict[str, Any]) -> list[str]:
    pin = str(answers.get("target_omics_pin") or "").strip()
    if pin and _applied_target_omics(answers) not in TARGET_OMICS_CHOICES:
        return [f"target_omics_pin '{pin}' is none of {', '.join(TARGET_OMICS_CHOICES)}."]
    return []


def target_omics_record(answers: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
    """The target omics as a source fact and as a decision, kept apart.

    repository_seed is what the repository metadata suggests (repository_metadata: Lipidomics where the title,
    description or first sample rows say lipidome, lipidomics or lipidomic, else Metabolomics), None where the
    run reads no repository metadata. answered is the target_omics answer, which for a repository unit is
    Interactive's answer seed unless a profile changed it; pinned is target_omics_pin; applied is what the
    method file's Target omics says.
    """
    metadata = state.get("repository_metadata") if isinstance(state.get("repository_metadata"), dict) else {}
    seed = str(metadata.get("target_omics") or "").strip()
    answered = answers.get("target_omics")
    pin = str(answers.get("target_omics_pin") or "").strip()
    return {
        "repository_seed": seed or None,
        "answered": None if answered in (None, "") else str(answered),
        "pinned": _applied_target_omics({"target_omics_pin": pin}) if pin else None,
        "applied": str(state.get("target_omics") or ""),
    }


def adopted_order_proposal(
    manifest_path: str, files: list[dict[str, Any]], proposal: dict[str, Any] | None
) -> dict[str, Any]:
    """The sample-table proposal, saying where the analytical order came from.

    The proposal is read from the file names, so for an analysis CSV whose order was ranked
    from the raw headers it said "listing". The manifest's record is adopted only while the
    CSV still carries exactly the recorded order: a CSV re-saved without it, or a record from
    another unit reached through a workset, would otherwise label a guessed order as measured
    and silence the Blank-interpolation warning. A record that does not match is attached as a
    note, and the name-derived source stands.
    """
    adopted = dict(proposal or {})
    if not str(manifest_path or "").strip():
        return adopted
    from .repository_reanalysis import read_manifest, recorded_order_match

    try:
        manifest = read_manifest(manifest_path)
    except (OSError, ValueError):
        return adopted
    record = manifest.get("analytical_order")
    if not isinstance(record, dict):
        return adopted
    if not record.get("derived_from"):
        adopted["recorded_header_order"] = {
            "derived_from": None,
            "reason": str(record.get("reason") or ""),
        }
        return adopted
    same_unit, matches = recorded_order_match(manifest, record, files)
    if not matches:
        adopted["recorded_header_order"] = {
            "derived_from": record["derived_from"],
            "matches_analysis_csv": False,
            "reason": (
                "The analysis CSV does not carry the order the unit manifest records."
                if same_unit
                else "The unit manifest describes other input files than these."
            ),
        }
        # An inherited adoption (the inspection's, before workflow overrides replaced the
        # files) must not survive a mismatch: fall back to the order read from the names.
        if (adopted.get("analytical_order") or {}).get("derived_from") == record["derived_from"]:
            adopted["analytical_order"] = _describe_sample_table(files)["analytical_order"]
        return adopted
    adopted["analytical_order"] = {
        "derived_from": record["derived_from"],
        "reason": str(record.get("reason") or ""),
        "agrees_with_file_listing": record.get("agrees_with_listing"),
        "matches_analysis_csv": True,
        "alternatives": ["file listing order"],
    }
    return adopted


def _adopt_recorded_analytical_order(state: dict[str, Any]) -> None:
    manifest_path = str(state.get("repository_run_manifest") or "").strip()
    if manifest_path:
        state["sample_table_proposal"] = adopted_order_proposal(
            manifest_path, state.get("files", []), state.get("sample_table_proposal")
        )


def _existing_path(configured: Any, fallback: Path) -> Path:
    value = str(configured or "").strip()
    if value:
        candidate = Path(value).expanduser()
        if candidate.is_file():
            return candidate.resolve()
    return fallback.resolve()


def _apply_retention_time_use(state: dict[str, Any], answers: dict[str, Any]) -> None:
    """Apply the analyst's decision about retention time to every library in use.

    Whether retention time helps or hurts annotation is a property of the library and
    the chromatography it was built for, not of the file format, so it is asked once
    and then applies to whichever library kinds this run actually uses.
    """
    if answers.get("use_retention_time_for_annotation") is None:
        return
    use_rt = _as_bool(answers.get("use_retention_time_for_annotation"))
    for kind in ("lbm", "msp", "text"):
        state[f"{kind}_use_rt_scoring"] = use_rt
        state[f"{kind}_use_rt_filtering"] = use_rt
    # The state keys above reach the LBM lines only. Each MSP and Text annotator row carries its own
    # RT settings, and the row wins in msp_annotator_settings.tsv and text_annotator_settings.tsv, so
    # the decision is written into the rows of the analyst's libraries too. Before this, an MSP with
    # retention times was searched without them whatever the analyst answered. The internal-standard
    # row keeps its own tolerance, and a row whose RT use was decided for that library alone
    # (rt_fixed) keeps its own.
    rows = [
        row
        for row in [*state.get("msp_annotators", []), *state.get("text_annotators", [])]
        if not row.get("internal_standards") and not row.get("rt_fixed")
    ]
    for row in rows:
        row["use_rt_scoring"] = use_rt
        row["use_rt_filtering"] = use_rt
    tolerance = answers.get("retention_time_tolerance")
    if not use_rt or tolerance is None:
        return
    value = float(tolerance)
    if value <= 0:
        return
    for kind in ("lbm", "msp", "text"):
        state[f"{kind}_rt_tolerance"] = value
    for row in rows:
        row["rt_tolerance"] = value


def _apply_internal_standard_library(state: dict[str, Any], answers: dict[str, Any]) -> None:
    """The polarity's internal standards as a Text-DB annotator searched in the same run.

    MS-DIAL then names a standard the LBM library did not annotate, in its own exports, the
    GUI and mzTab-M, and keeps it through blank filtering. Retention time is used for both
    scoring and filtering, within the internal-standard tolerance rather than the annotation
    one: a wider window admits a second spot of the same m/z (the 2024 LPE d7 at 7.395 min).
    The annotator ID is what an export's Comment names, which is how the resolver tells a
    text-library annotation from an LBM one.
    """
    path = str(answers.get("internal_standard_text_path") or "").strip()
    if not path:
        return
    from .lab_lipidomics import DEFAULT_INTERNAL_STANDARD_RT_TOLERANCE, INTERNAL_STANDARD_ANNOTATOR_IDS

    tolerance = answers.get("internal_standard_rt_tolerance")
    state["text_annotators"] = [
        row for row in state.get("text_annotators", []) if not row.get("internal_standards")
    ] + [
        {
            "annotator_id": INTERNAL_STANDARD_ANNOTATOR_IDS.get(str(state.get("ion_mode")), "internal_standards"),
            "text_db_file_path": str(Path(path).expanduser().resolve()),
            "priority": 1,
            "rt_tolerance": float(tolerance) if tolerance not in (None, "") else DEFAULT_INTERNAL_STANDARD_RT_TOLERANCE,
            "ms1_tolerance": float(state.get("ms1_tolerance", 0.01) or 0.01),
            "total_score_cutoff": 0.8,
            "use_rt_scoring": True,
            "use_rt_filtering": True,
            "internal_standards": True,
        }
    ]
    state["internal_standard_rt_tolerance"] = state["text_annotators"][-1]["rt_tolerance"]


def _is_lab_lipidomics_profile(answers: dict[str, Any]) -> bool:
    """A laboratory lipidomics run: one planned from a contract, or LC-MS lipidomics with the
    laboratory's own libraries. A repository unit is never one; it has its own contract."""
    if str(answers.get("lab_lipidomics_contract_path") or "").strip():
        return True
    if answers.get("repository_metadata_path") or (answers.get("workflow_overrides") or {}).get(
        "repository_run_manifest"
    ):
        return False
    return (
        str(answers.get("project_type", "")).casefold() == "lcms"
        and _applied_target_omics(answers) == "Lipidomics"
        and answers.get("library_strategy") == "existing"
    )


def _internal_standard_library_problems(
    answers: dict[str, Any], path_text: str
) -> tuple[list[str], list[dict[str, Any]]]:
    """The internal-standard library must be one the Console reads as written.

    The Console reads a text library by column position and drops a row whose RT or CCS field is
    present but does not parse, so only a file already in the canonical layout is run as it is;
    msdial_lipidomics_write_contract writes one from any header order.
    """
    from .lab_lipidomics import (
        canonical_text_db_lines,
        internal_standards_for_qa,
        read_internal_standard_text,
    )

    path = Path(path_text).expanduser()
    if not path.is_file():
        return [f"internal_standard_text_path not found: {path}"], []
    ion_mode = str(answers.get("ion_mode") or "")
    read = read_internal_standard_text(path, ion_mode if ion_mode in {"Positive", "Negative"} else None)
    problems = [f"internal_standard_text_path: {item}" for item in read["blockers"]]
    if problems:
        return problems, []
    written = [line for line in path.read_bytes().decode("ascii", errors="replace").splitlines() if line.strip()]
    if written != canonical_text_db_lines(read["records"]):
        problems.append(
            f"{path.name} is not in the column order MS-DIAL reads a text library in (Name, MZ, RT, Adduct, "
            "InChIKey, Formula, SMILES, Ontology, CCS, no empty RT or CCS); "
            "msdial_lipidomics_write_contract writes a copy that is."
        )
    tolerance = answers.get("internal_standard_rt_tolerance")
    try:
        rt_tolerance = float(tolerance) if tolerance not in (None, "") else 0.5
    except (TypeError, ValueError):
        return [f"internal_standard_rt_tolerance '{tolerance}' is not a number of minutes."], []
    if rt_tolerance <= 0:
        problems.append("internal_standard_rt_tolerance must be greater than 0 minutes.")
    return problems, internal_standards_for_qa(read["records"], rt_tolerance)


def sample_table_problems(files: list[dict[str, Any]], table: Any) -> list[str]:
    return apply_sample_table(files, table)["problems"]


def apply_sample_table(files: list[dict[str, Any]], table: Any) -> dict[str, Any]:
    """Apply the confirmed sample table to the inspected files, by file name.

    Every file needs a row and every row a file: a table written for other files would otherwise
    leave some files with the classes read from their names and say nothing. A row with included
    false leaves its file out of the run.
    """
    problems: list[str] = []
    if not isinstance(table, list) or not all(isinstance(row, dict) for row in table):
        return {"files": list(files), "problems": ["sample_table must be a list of rows, one per file."],
                "excluded": []}
    by_name = {str(item.get("file_name", "")).casefold(): item for item in files}
    rows: dict[str, dict[str, Any]] = {}
    for number, row in enumerate(table, start=1):
        name = str(row.get("file_name") or "").strip()
        if not name:
            problems.append(f"sample_table row {number} names no file_name.")
            continue
        if name.casefold() in rows:
            problems.append(f"sample_table names {name} twice.")
            continue
        if name.casefold() not in by_name:
            problems.append(f"sample_table names {name}, which is not among the files at input_path.")
            continue
        rows[name.casefold()] = row
    for key, item in by_name.items():
        if key not in rows:
            problems.append(f"sample_table has no row for {item.get('file_name')}.")
    result: list[dict[str, Any]] = []
    excluded: list[str] = []
    for item in files:
        row = rows.get(str(item.get("file_name", "")).casefold())
        if row is None:
            result.append(item)
            continue
        name = str(item.get("file_name"))
        included = row.get("included", True)
        if not isinstance(included, bool):
            text = str(included).strip().casefold()
            if text not in {"true", "false", "1", "0", "yes", "no"}:
                problems.append(f"sample_table: included '{included}' for {name} is not true or false.")
            included = text in {"true", "1", "yes"}
        if not included:
            excluded.append(name)
            continue
        updated = dict(item)
        if row.get("file_type") not in (None, ""):
            # Named exactly: the Console reads any other word as Sample, a mistyped Blank included.
            text = str(row["file_type"]).strip()
            file_type = next((kind for kind in SAMPLE_TABLE_FILE_TYPES if kind.casefold() == text.casefold()), None)
            if file_type is None:
                problems.append(f"sample_table: file_type '{row['file_type']}' for {name} is not one of "
                                f"{', '.join(SAMPLE_TABLE_FILE_TYPES)}.")
            else:
                updated["file_type"] = file_type
        if row.get("class_id") not in (None, ""):
            class_id = str(row["class_id"]).strip()
            if not class_id or "," in class_id:
                problems.append(f"sample_table: class_id '{row['class_id']}' for {name} is empty or holds a comma.")
            updated["class_id"] = class_id
        for key in ("analytical_order", "batch_order"):
            if row.get(key) in (None, ""):
                continue
            try:
                number = float(row[key])
            except (TypeError, ValueError):
                number = math.nan
            if not number.is_integer() or number < 1:
                problems.append(f"sample_table: {key} '{row[key]}' for {name} is not a whole number from 1.")
                continue
            updated[key] = int(number)
        if row.get("factor") not in (None, ""):
            try:
                factor = float(row["factor"])
            except (TypeError, ValueError):
                factor = math.nan
            # MS-DIAL multiplies a file's concentrations by its dilution factor.
            if not math.isfinite(factor) or factor <= 0:
                problems.append(f"sample_table: factor '{row['factor']}' for {name} is not a positive number.")
            else:
                updated["factor"] = factor
        if row.get("acquisition_type") not in (None, ""):
            updated["acquisition_type"] = str(row["acquisition_type"]).strip()
        result.append(updated)
    if not result and not problems:
        problems.append("sample_table leaves every file out of the run.")
    orders = Counter(
        (item.get("batch_order", 1), item.get("analytical_order"))
        for item in result
        if item.get("analytical_order") not in (None, "")
    )
    for (batch, order), count in sorted(orders.items(), key=lambda entry: (str(entry[0][0]), str(entry[0][1]))):
        if count > 1:
            problems.append(f"sample_table gives analytical order {order} to {count} files of batch {batch}.")
    return {"files": result, "problems": problems, "excluded": excluded}


def _apply_libraries(
    state: dict[str, Any], loaded: dict[str, Any], answers: dict[str, Any]
) -> None:
    strategy = answers.get("library_strategy")
    state.update({"msp_path": "", "text_db_path": "", "lbm_path": ""})
    state["msp_annotators"] = []
    state["text_annotators"] = []
    if strategy == "none":
        return
    if strategy == "official":
        catalog_id = _official_catalog_id(answers)
        item = next(entry for entry in catalog_status() if entry["id"] == catalog_id)
        path = item.get("local_path", "")
        if item["kind"] == "lbm":
            state["lbm_path"] = path
        else:
            state["msp_annotators"] = [_msp_row(path, 1)]
        state["library_provenance"] = [
            {
                "path": path,
                "version": str(item["record_id"]),
                "source": item["record_url"],
                "doi": item["doi"],
                "license": item["license"],
            }
        ]
        return
    libraries = dict(answers.get("libraries") or {})
    if strategy == "annotators":
        # An ordered list of libraries, each with its own RT use and thresholds (laboratory metabolomics).
        from .lab_lcms_metabolomics import apply_annotators

        apply_annotators(state, libraries.get("annotators") or [])
        return
    msp_paths = _path_list(libraries.get("msp_paths"))
    text_paths = _path_list(libraries.get("text_paths"))
    if strategy == "tiered_lipid_msp":
        # The LBM2 the answers name is the one the method file loads and every record names. Before 0.5.47
        # only the generic branch below read libraries.lbm_path, so this profile ran the official LBM2 while
        # the answers, and a campaign's records built from them, named another. A second MSP and any text
        # library are plan blockers (_tiered_library_problems), so msp_paths holds one and text_paths none.
        lbm_path = _tiered_lbm_path(answers)
        if lbm_path:
            lbm_provenance = _given_lbm_provenance(lbm_path, libraries)
        else:
            lbm_item = next(entry for entry in catalog_status() if entry["id"] == "lipidomics")
            lbm_path = str(lbm_item.get("local_path", ""))
            lbm_provenance = {
                "path": lbm_path,
                "version": str(lbm_item["record_id"]),
                "source": lbm_item["record_url"],
                "doi": lbm_item["doi"],
                "license": lbm_item["license"],
            }
        # The in-silico tier, where the answers name one: one file, the run's ion mode's, as the acquired MSP
        # is (a campaign profile names each by ion mode under by_ion_mode, and the runner resolves the
        # "library:<name>" references of the unit's ion mode). _tiered_library_problems refuses anything else.
        in_silico_paths = [absolute_library_path(path) for path in _path_list(libraries.get("in_silico_msp_paths"))]
        in_silico_path = in_silico_paths[0] if in_silico_paths else None
        apply_tiered_lcms_annotation(state, lbm_path, msp_paths[0], in_silico_path)
        state["library_provenance"] = [
            lbm_provenance,
            {
                "path": str(msp_paths[0]),
                "version": str(libraries.get("msp_version", "")),
                "source": str(libraries.get("msp_source", "")),
                "doi": str(libraries.get("msp_doi", "")),
                "license": str(libraries.get("msp_license", "institutional/private")),
                # Only beside an in-silico tier, so a v1 profile's provenance is as it was.
                **({"library_kind": "acquired"} if in_silico_path else {}),
            },
            *([_in_silico_provenance(in_silico_path, libraries)] if in_silico_path else []),
        ]
        return
    for index, path in enumerate(msp_paths, start=1):
        state["msp_annotators"].append(_msp_row(path, index))
    for index, path in enumerate(text_paths, start=1):
        state["text_annotators"].append(
            {
                "annotator_id": f"text_annotator_{index}",
                "text_db_file_path": str(path),
                "priority": index,
                "rt_tolerance": 0.5,
                "ms1_tolerance": 0.01,
                "total_score_cutoff": 0.8,
                "use_rt_scoring": False,
                "use_rt_filtering": False,
            }
        )
    state["lbm_path"] = str(libraries.get("lbm_path", ""))
    if not state["library_provenance"]:
        state["library_provenance"] = [
            {"path": str(path), "version": "", "source": "", "doi": "", "license": ""}
            for path in [*msp_paths, *text_paths, libraries.get("lbm_path", "")]
            if str(path).strip()
        ]


def _tiered_lbm_path(answers: dict[str, Any]) -> str:
    """The LBM2 the answers name for the tiered profile's lipid-rule tier, absolute, or "" for the official one.

    A relative path is made absolute where the plan checks and hashes it, the backend's working directory, so
    the method file loads the file every record names by its sha256 (workflow.absolute_library_path). Left
    relative, it reached the method file as given, and the Console, reading it against its own folders, found
    nothing and ran without the tier.
    """
    return absolute_library_path((answers.get("libraries") or {}).get("lbm_path"))


def _tiered_library_problems(answers: dict[str, Any]) -> list[str]:
    """What the tiered profile refuses in its answers, before it would run without a word.

    The profile searches one MSP in both of its tiers, so a second msp_paths entry was left out of the run; it
    searches no text library, so text_paths was left out too; and the Console skips an LBM library it cannot
    read. A path that does not exist is validate_workflow's "LBM library not found". workflow_overrides reach
    the state after the profile, so an lbm_path there was the LBM2 the Console loaded, unchecked, while
    lbm_annotator, library_provenance and every record named the one checked here. A libraries key the profile
    does not read was dropped as well: with the LBM2 under any key but lbm_path, the official LBM2 was the tier,
    and the plan ready once it was downloaded, while a campaign pinned and recorded the LBM2 the key named. So
    was an answers key the plan does not apply, which the other strategies only warn of: an LBM2 given beside
    libraries rather than in it, as a profile's by_ion_mode.<mode>.lbm_path is once a campaign merges it into
    the answers and pins it, left the official LBM2 as the tier in the same way. answers.library_provenance is
    refused too, since this profile replaces it with the provenance it measures from libraries.
    """
    libraries = answers.get("libraries") or {}
    problems: list[str] = []
    for key in sorted(set(answers) - SUPPORTED_ANSWER_KEYS):
        problems.append(
            f"tiered_lipid_msp does not read answers.{key}, so it would be left out of the run without a word. A "
            "library goes in libraries, an LBM2 in libraries.lbm_path: without one the lipid-rule tier is the "
            "official LBM library."
        )
    if "library_provenance" in answers:
        problems.append(
            "tiered_lipid_msp records the libraries it loads from libraries, measured from the files, and does not "
            "read answers.library_provenance, so it would be left out of the run without a word. Give "
            "lbm_version, lbm_source, lbm_doi and lbm_license, and their msp_ counterparts, in libraries."
        )
    for key in sorted(set(libraries) - TIERED_LIBRARY_KEYS - {"text_paths"}):
        problems.append(
            f"tiered_lipid_msp does not read libraries.{key}, so it would be left out of the run without a word; "
            f"the profile reads {', '.join(sorted(TIERED_LIBRARY_KEYS))}. An LBM2 goes in lbm_path: without one "
            "the lipid-rule tier is the official LBM library."
        )
    for key in sorted(set(dict(answers.get("workflow_overrides") or {})) & TIERED_LIBRARY_STATE_KEYS):
        problems.append(
            f"workflow_overrides.{key} would replace what the tiered_lipid_msp profile sets from libraries, after "
            "the plan has checked it, so the run could load a library its records do not name. Give the "
            "libraries in libraries."
        )
    msp_paths = _path_list(libraries.get("msp_paths"))
    if len(msp_paths) > 1:
        problems.append(
            f"tiered_lipid_msp searches one MSP in both of its MSP tiers; libraries.msp_paths names "
            f"{len(msp_paths)}. Give one, or list each library with library_strategy 'annotators'."
        )
    text_paths = _path_list(libraries.get("text_paths"))
    if text_paths:
        problems.append(
            f"tiered_lipid_msp searches no text library; libraries.text_paths names {len(text_paths)}. Leave it "
            "out, or search it with library_strategy 'existing'."
        )
    problems.extend(_in_silico_library_problems(answers, msp_paths))
    lbm_path = _tiered_lbm_path(answers)
    problem = lbm_library_problem(lbm_path, "The tiered_lipid_msp profile") if lbm_path else ""
    if not problem and lbm_path and Path(lbm_path).is_file():
        # The plan records the LBM2 by its sha256 (_given_lbm_provenance). One it cannot read through, denied
        # or held by another process, is a blocker here, rather than an exception out of the plan or a record
        # without its checksum.
        identity, reason = _lbm_identity(lbm_path)
        if identity is None:
            problem = (
                f"{Path(lbm_path).name} cannot be read ({reason}), so its sha256 cannot be recorded. Plan again "
                "once it can."
            )
    if problem:
        problems.append(f"libraries.lbm_path: {problem}")
    return problems


def _in_silico_library_problems(answers: dict[str, Any], msp_paths: list[str]) -> list[str]:
    """What the tiered profile refuses in libraries.in_silico_msp_paths, the optional in-silico tier.

    One file, an .msp, not the acquired MSP: one file searched as both would be published as reference spectra
    and as in-silico predictions at once, and the Console keeps the first row's kind for a file. MS-DIAL's MSP
    search has no ion-mode or adduct filter, so a run must load its own polarity's in-silico file; a file whose
    name says the other polarity (a "pos" or "neg", "positive" or "negative" token, as the libraries are named)
    is refused, and one whose name says neither is taken as given. A preprocessing step must be one the
    Materials and Methods can state (annotation_pipeline.IN_SILICO_PREPROCESSING_STEPS), and what it states of
    the run and the file must hold (_in_silico_preprocessing_problems).
    """
    libraries = answers.get("libraries") or {}
    paths = _path_list(libraries.get("in_silico_msp_paths"))
    problems: list[str] = []
    steps = _path_list(libraries.get("in_silico_msp_preprocessing"))
    unknown = [step for step in steps if step not in IN_SILICO_PREPROCESSING_STEPS]
    if unknown:
        problems.append(
            f"libraries.in_silico_msp_preprocessing names {', '.join(unknown)}; the steps a report can state are "
            f"{', '.join(IN_SILICO_PREPROCESSING_STEPS)}."
        )
    if steps and not paths:
        problems.append("libraries.in_silico_msp_preprocessing is given without libraries.in_silico_msp_paths.")
    if not paths:
        return problems
    if len(paths) > 1:
        problems.append(
            f"tiered_lipid_msp searches one in-silico MSP, the run's ion mode's; libraries.in_silico_msp_paths names "
            f"{len(paths)}."
        )
        return problems
    path = Path(absolute_library_path(paths[0]))
    if path.suffix.casefold() != ".msp":
        problems.append(
            f"libraries.in_silico_msp_paths: the in-silico tier reads an .msp library; {path.name} is not one."
        )
    elif path.exists() and not path.is_file():
        problems.append(f"libraries.in_silico_msp_paths: {path.name} is a folder, not an .msp file.")
    elif path.is_file() and path.stat().st_size == 0:
        problems.append(f"libraries.in_silico_msp_paths: {path.name} is empty.")
    for acquired in msp_paths:
        if _same_library_file(path, Path(absolute_library_path(acquired))):
            problems.append(
                f"libraries.in_silico_msp_paths names {path.name}, which libraries.msp_paths names as acquired "
                "spectra; one file is either acquired or predicted."
            )
    ion_mode = str(answers.get("ion_mode") or "").strip()
    said = _name_polarity(path.name)
    if ion_mode in {"Positive", "Negative"} and said and said != ion_mode:
        problems.append(
            f"libraries.in_silico_msp_paths: {path.name} is named for {said.lower()} ion mode and this run is "
            f"{ion_mode.lower()}; MS-DIAL's MSP search does not filter by ion mode, so give the {ion_mode.lower()} "
            "file."
        )
    problems.extend(_in_silico_preprocessing_problems(path, steps, ion_mode or said))
    return problems


def _in_silico_preprocessing_problems(path: Path, steps: list[str], ion_mode: str) -> list[str]:
    """What a declared preprocessing step claims of the in-silico file that the run or the file contradicts.

    The Materials and Methods state each step as done (annotation_pipeline.IN_SILICO_PREPROCESSING_STEPS), so
    it is checked, not taken as given. The +1.008 peak is the negative-mode records' artefact (the author's
    decision of 2026-10-25, Q6): a positive-mode run, by its ion mode or else its file's name, has none to
    remove; and a file still carrying a peak at a record's precursor m/z + 1.008 has not had it removed
    (lab_lcms_metabolomics.precursor_plus_1008_census, read once per file version). The peak must be removed
    (Q6), so a negative-mode run's file is censused also where no step is declared: one that carries the peak is
    refused, never searched with it unrecorded. And as the negative-mode GLACIER file as published carries it, a
    GLACIER file without it was changed before use: it is refused until the step is named, so that the records
    and the Materials and Methods never describe it as published.
    """
    step = "precursor_plus_1008_peak_removed"
    declared = step in steps
    if declared and ion_mode == "Positive":
        return [
            f"libraries.in_silico_msp_preprocessing names {step}, the negative-mode records' artefact, for a "
            "positive-mode run; its file has no such peak to remove. Give the step for the negative-mode run only."
        ]
    if not declared and ion_mode != "Negative":
        return []
    if path.suffix.casefold() != ".msp" or not path.is_file() or path.stat().st_size == 0:
        return []
    try:
        census, reading = _plus_1008_census(path)
    except OSError as error:
        claim = f"libraries.in_silico_msp_preprocessing names {step}, but " if declared else "This negative-mode run's "
        return [
            f"{claim}{path.name} cannot be read ({error.strerror or error}) to check it for the peak at the "
            "precursor m/z + 1.008. Plan again once it can."
        ]
    if census is None:
        return [f"libraries.in_silico_msp_paths: {reading}"]
    carrying = census["with_precursor_plus_1008_peak"]
    if not carrying and not declared and census["records"] and (
        in_silico_evidence_tier(path.name) == IN_SILICO_EVIDENCE_TIER
    ):
        return [
            f"No record in {path.name} carries the peak at the precursor m/z + 1.008 that the negative-mode GLACIER "
            f"records carry as published, so it was removed before use. Name {step} in "
            "libraries.in_silico_msp_preprocessing, so that the records and the Materials and Methods state it."
        ]
    if carrying and declared:
        return [
            f"libraries.in_silico_msp_preprocessing names {step}, but {carrying} of the {census['records']} "
            f"records in {path.name} still carry a peak at the precursor m/z + 1.008. Give the file with the peak "
            "removed."
        ]
    if carrying:
        return [
            f"{carrying} of the {census['records']} records in {path.name} carry a peak at the precursor m/z + "
            "1.008, the negative-mode records' artefact, which is removed before use. Give the file with the peak "
            f"removed, and name {step} in libraries.in_silico_msp_preprocessing."
        ]
    return []


def _annotator_row_problems(answers: dict[str, Any]) -> list[str]:
    """What libraries.annotators asks that the annotator table would otherwise change without a word.

    A row's kind is msp or lbm; any other was searched as an MSP. An MSP row names one of the threshold presets
    (lab_lcms_metabolomics.THRESHOLDS); any other name, or none, was searched at "standard" (apply_annotators),
    while the laboratory contract refused the same row. And a row whose library_kind is predicted (in-silico) never
    suggests: suggestions true would have MS-DIAL keep in-silico candidates below the cut-offs, labelled InSilico
    like accepted ones and written to the mzTab-M (V2, 2026-10-28), and the author decided that in-silico rows do
    not suggest. Left unset, it is written false (apply_annotators).
    """
    from .lab_lcms_metabolomics import THRESHOLDS

    rows = (answers.get("libraries") or {}).get("annotators") or []
    problems: list[str] = []
    for index, row in enumerate(rows, start=1):
        if not isinstance(row, dict):
            problems.append(f"libraries.annotators row {index} is not an object.")
            continue
        where = (
            f"libraries.annotators ({row.get('label') or row.get('annotator_id') or Path(str(row.get('path') or '')).name or index})"
        )
        kind = str(row.get("kind") or "msp").strip().casefold()
        if kind not in {"msp", "lbm"}:
            problems.append(f"{where}: kind '{row.get('kind')}' is neither msp nor lbm.")
            continue
        if kind == "lbm":
            continue
        thresholds = str(row.get("thresholds") or "").strip()
        if thresholds not in THRESHOLDS:
            said = f"thresholds '{row.get('thresholds')}' is none of" if thresholds else "thresholds names none of"
            problems.append(
                f"{where}: {said} {', '.join(THRESHOLDS)}. Name one; a row is not searched at settings nobody "
                "chose."
            )
        from .workflow import is_predicted_library_kind

        # Every spelling the Console reads as predicted (in_silico, InSilico, ...), as it reads them.
        predicted = is_predicted_library_kind(row.get("library_kind"))
        if predicted and row.get("suggestions") is not None and _as_bool(row.get("suggestions")):
            problems.append(
                f"{where}: an in-silico (library_kind predicted) row does not suggest; set suggestions false or leave "
                "it out. With suggestions on, MS-DIAL keeps in-silico candidates below the cut-offs, labelled "
                "InSilico like accepted matches and written to the mzTab-M."
            )
    return problems


def _predicted_annotator_problems(answers: dict[str, Any]) -> list[str]:
    """The +1.008 artefact (Q6) in a predicted MSP of libraries.annotators, as the tiered profile refuses it.

    A laboratory contract's in-silico slot reaches the plan as such a row (lab_lcms_metabolomics.annotator_settings),
    and so does a predicted library given with library_strategy 'annotators'. Its file is censused where the run,
    by its ion mode or else the file's name, is negative-mode, and one whose records carry a peak at the
    precursor m/z + 1.008 is refused: this strategy records no preprocessing step, so the peak is removed before
    the file is given (_in_silico_preprocessing_problems).
    """
    rows = (answers.get("libraries") or {}).get("annotators") or []
    ion_mode = str(answers.get("ion_mode") or "").strip()
    problems: list[str] = []
    checks: list[tuple[str, Path]] = []
    from .workflow import is_predicted_library_kind

    for row in rows:
        if not isinstance(row, dict) or str(row.get("kind") or "msp").strip().casefold() == "lbm":
            continue
        if not is_predicted_library_kind(row.get("library_kind")):
            continue
        path = Path(str(row.get("path") or "").strip()).expanduser()
        if (ion_mode or _name_polarity(path.name)) != "Negative":
            continue
        if path.suffix.casefold() != ".msp" or not path.is_file() or path.stat().st_size == 0:
            continue
        checks.append((f"libraries.annotators ({row.get('label') or row.get('annotator_id') or path.name})", path))
    # Every file's census is started before any is waited for, and all are waited for against one deadline: two
    # large files are read side by side, and the plan waits CENSUS_PLAN_WAIT_SECONDS at most, not that per file.
    deadline = time.monotonic() + CENSUS_PLAN_WAIT_SECONDS
    for _where, path in checks:
        try:
            _plus_1008_census(path, 0.0)
        except OSError:
            pass  # said below, by the wait that collects it
    for where, path in checks:
        try:
            census, reading = _plus_1008_census(path, max(0.0, deadline - time.monotonic()))
        except OSError as error:
            problems.append(
                f"{where}: {path.name} cannot be read ({error.strerror or error}) to check it for the peak at the "
                "precursor m/z + 1.008. Plan again once it can."
            )
            continue
        if census is None:
            problems.append(f"{where}: {reading}")
            continue
        carrying = census["with_precursor_plus_1008_peak"]
        if carrying:
            problems.append(
                f"{where}: {carrying} of the {census['records']} records in {path.name} carry a peak at the "
                "precursor m/z + 1.008, the negative-mode in-silico records' artefact, which is removed before "
                "use. Give the file with the peak removed."
            )
    return problems


# How long one plan waits for a library's +1.008 census before it says the census is still being read. The MCP
# tools answer within 40 s (mcp_server.TOOL_REPLY_BUDGET_SECONDS), and a plan does more than this.
CENSUS_PLAN_WAIT_SECONDS = 15.0


def _plus_1008_census(path: Path, wait_seconds: float | None = None) -> tuple[dict[str, Any] | None, str]:
    """(census, "") once a library's +1.008 census is known; (None, why) while it is still being read.

    The first census of a 2 GB library outlasted the plan's HTTP wait in V2, which answered "timed out" while the
    census went on. It is read in a thread of its own (precursor_plus_1008_census_within): the plan waits for it
    CENSUS_PLAN_WAIT_SECONDS at most and is otherwise refused, never accepted unchecked, with a blocker that says
    how far the read has come; the next plan collects it, and the count is kept for that file version, also
    across a restart. A file that cannot be read raises its OSError. ``wait_seconds`` replaces the wait.
    """
    from .lab_lcms_metabolomics import precursor_plus_1008_census_within

    found = precursor_plus_1008_census_within(path, CENSUS_PLAN_WAIT_SECONDS if wait_seconds is None else wait_seconds)
    if found["state"] == "counted":
        return found["census"], ""
    size = int(found.get("size_bytes") or 0)
    read = int(found.get("bytes_read") or 0)
    share = f"{read / size:.0%} of {size / 1e9:.2f} GB read" if size else "being read"
    started = dt.datetime.fromtimestamp(float(found.get("started_at") or 0)).astimezone().strftime("%H:%M:%S")
    return None, (
        f"{path.name} is still being checked for the peak at the precursor m/z + 1.008 ({share}, since {started}); "
        "it is not searched until that check is done. Plan again in a minute: the check carries on, and its count "
        "is kept for this version of the file."
    )


def _same_library_file(left: Path, right: Path) -> bool:
    """Whether two library paths are one file: by location, or, where both exist, as the file system says."""
    if os.path.normcase(str(left)) == os.path.normcase(str(right)):
        return True
    try:
        return left.is_file() and right.is_file() and left.samefile(right)
    except OSError:
        return False


def _name_polarity(name: str) -> str:
    """The ion mode a library's file name states by a "pos"/"positive" or "neg"/"negative" token, or ""."""
    tokens = {token for token in re.split(r"[_\-.\s]+", name.casefold()) if token}
    positive, negative = bool(tokens & {"pos", "positive"}), bool(tokens & {"neg", "negative"})
    return "Positive" if positive and not negative else "Negative" if negative and not positive else ""


def _in_silico_provenance(path: str, libraries: dict[str, Any]) -> dict[str, Any]:
    """The provenance of the in-silico library the answers name: library_kind predicted, private by default.

    Its name and sha256 are taken from the file where every library's are (sharing.library_records), and only
    they reach a shared record. preprocessing lists what was done to the file before use, by the ids of
    annotation_pipeline.IN_SILICO_PREPROCESSING_STEPS, as libraries.in_silico_msp_preprocessing gives them and
    the plan has checked them against the run and the file (_in_silico_preprocessing_problems).
    """
    steps = _path_list(libraries.get("in_silico_msp_preprocessing"))
    return {
        "path": path,
        "name": Path(path).name,
        "version": str(libraries.get("in_silico_msp_version", "")),
        "source": str(libraries.get("in_silico_msp_source", "")),
        "doi": "",
        "license": str(libraries.get("in_silico_msp_license") or "institutional/private"),
        "library_kind": "predicted",
        **({"preprocessing": steps} if steps else {}),
    }


def _lbm_identity(path: str | Path) -> tuple[dict[str, Any] | None, str]:
    """An LBM2's name, size and sha256 as it reads now, or None and why it does not read.

    It is read through to its end and hashed here, at any size, and never through
    lab_lcms_metabolomics.library_identity: that takes a file of 64 MiB or more, as a campaign LBM2 is, to
    workflow.file_identity, which answers from the digest it cached against path, size and time without
    reading the file. A check that took that digest read the LBM2's first byte only, so one failing past it
    planned as ready, and was recorded by its sha256, once a plan or a prepared run had cached it. A plan reads
    the LBM2 twice, for its check and for its record.

    The digest read here replaces the one file_identity cached for the file (workflow.remember_file_digest).
    The run manifest's libraries and the shared library identities take file_identity's digest, so with one
    cached for content the file held at the same size and time they named that content, while
    library_provenance named what was read here.
    """
    from .lab_lipidomics import file_sha256

    file = Path(path).expanduser()
    try:
        read_from = file.stat()
        sha256 = file_sha256(file)
    except OSError as error:
        return None, str(error.strerror or error)
    remember_file_digest(file, sha256, read_from)
    return {"name": file.name, "size_bytes": read_from.st_size, "sha256": sha256}, ""


def _given_lbm_provenance(path: str, libraries: dict[str, Any]) -> dict[str, Any]:
    """The provenance of an LBM2 the answers name: its name, size and sha256, measured from the file.

    The version, source, DOI and licence are what the answers say (lbm_version, lbm_source, lbm_doi and
    lbm_license, private unless they say otherwise). A path that is not an .lbm2 file, or a file that cannot
    be read through, whatever its size, is recorded by name only; the plan refuses it
    (_tiered_library_problems), which reads it the same way (_lbm_identity).
    """
    entry: dict[str, Any] = {
        "path": path,
        "name": Path(path).name,
        "version": str(libraries.get("lbm_version", "")),
        "source": str(libraries.get("lbm_source", "")),
        "doi": str(libraries.get("lbm_doi", "")),
        "license": str(libraries.get("lbm_license", "institutional/private")),
    }
    file = Path(path).expanduser()
    if file.suffix.casefold() == ".lbm2" and file.is_file():
        identity, _ = _lbm_identity(file)
        if identity is not None:
            entry.update({"size_bytes": identity["size_bytes"], "sha256": identity["sha256"]})
    return entry


def _msp_row(path: str, priority: int) -> dict[str, Any]:
    return {
        "annotator_id": f"msp_annotator_{priority}",
        "msp_file_path": str(path),
        "priority": priority,
        "rt_tolerance": 0.5,
        "use_rt_scoring": False,
        "use_rt_filtering": False,
        "weighted_dot_product_cutoff": 0.6,
        "simple_dot_product_cutoff": 0.6,
        "reverse_dot_product_cutoff": 0.8,
        "matched_peaks_percentage_cutoff": 0.1,
        "minimum_spectrum_match": 3,
    }


def _official_catalog_id(answers: dict[str, Any]) -> str:
    if str(answers.get("project_type", "")).casefold() == "gcms":
        return (
            "gcms-fiehn"
            if answers.get("gcms_ri_compound_type") == "Fames"
            else "gcms-kovats"
        )
    if _applied_target_omics(answers) == "Lipidomics":
        return "lipidomics"
    return (
        "metabolomics-positive"
        if answers.get("ion_mode") == "Positive"
        else "metabolomics-negative"
    )


def _can_resolve_official(answers: dict[str, Any]) -> bool:
    project_type = str(answers.get("project_type", "")).casefold()
    if project_type == "gcms":
        return True
    return project_type == "lcms" and bool(
        answers.get("ion_mode") and _applied_target_omics(answers)
    )


def _has_existing_library(answers: dict[str, Any]) -> bool:
    libraries = answers.get("libraries") or {}
    return bool(
        libraries.get("msp_paths")
        or libraries.get("text_paths")
        or libraries.get("lbm_path")
    )


def _has_msp_library(answers: dict[str, Any]) -> bool:
    libraries = answers.get("libraries") or {}
    return bool(_path_list(libraries.get("msp_paths")))


def _path_list(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value] if value.strip() else []
    return [str(item) for item in (value or []) if str(item).strip()]


def _as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return str(value).strip().casefold() in {"1", "true", "yes", "on"}


def _order_number(item: dict[str, Any]) -> float:
    """A file's analytical order as a number for the run-midpoint choice; validation refuses a bad one."""
    try:
        number = float(item.get("analytical_order") or 0)
    except (TypeError, ValueError):
        return 0.0
    return number if math.isfinite(number) else 0.0


# The RT correction switches, whose unrecognised spellings were read as False and silently turned a
# correction or Blank interpolation off (CONF-38): refused by name instead.
STRICT_SWITCH_ANSWERS = (
    "execute_rt_correction",
    "execute_automatic_rt_correction",
    "automatic_rt_correction_interpolate_blanks_by_analytical_order",
)


def _switch_problems(answers: dict[str, Any]) -> list[str]:
    return [
        f"{key} is {answers[key]!r}, which is neither yes nor no. Give true or false (true/false, t/f, yes/no, "
        "on/off or 1/0); it is not read as false."
        for key in STRICT_SWITCH_ANSWERS
        if key in answers and switch_value(answers[key]) is None
    ]


def _preview_only_problem(answers: dict[str, Any]) -> list[str]:
    """automatic_rt_correction_preview_only is not an answer: refused, never dropped while a run goes ahead."""
    if "automatic_rt_correction_preview_only" not in answers:
        return []
    if switch_value(answers["automatic_rt_correction_preview_only"]) is False:
        return []
    return [
        "automatic_rt_correction_preview_only is not an answer: this plan prepares a production run, which "
        "aligns, and the answer would be dropped. To preview the anchors, call "
        "msdial_start_automatic_rt_anchor_preview (POST /api/agent/automatic-rt/preview) with these answers; "
        "it writes the preview switch itself. Otherwise remove the key."
    ]


def _default_console_path() -> str:
    return str(discover_console_paths().get("selected_path", ""))
