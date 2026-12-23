from __future__ import annotations

import csv
import datetime as dt
import json
import math
import zipfile
from pathlib import Path, PureWindowsPath
from typing import Any, Iterable

from .automatic_rt_evidence import (
    OUTLIER_TEST_LOCAL,
    OUTLIER_TEST_RUN_WIDE_FLOORED,
    automatic_rt_correction_proof,
    unproven,
)
from .quality_assurance import with_qc_minimum, with_recorded_order
from .sharing import PATH_POLICY, SharingContext, SharingError
from .supplementary_excel import write_supplementary_workbook


DEFAULT_QA_CRITERIA: dict[str, float] = {
    "median_qc_rsd_percent_max": 30.0,
    "qc_features_rsd_le_30_fraction_min": 0.70,
    "median_qc_detection_rate_min": 0.80,
    "sample_blank_ratio_ge_3_fraction_min": 0.70,
    "qc_pca_relative_dispersion_max": 0.50,
    "median_blank_carryover_ratio_max": 0.10,
    "run_order_intensity_abs_correlation_max": 0.30,
}


def generate_publication_report(
    workflow: dict[str, Any],
    qa_report: dict[str, Any] | None,
    output_root: str | Path,
    *,
    app_version: str,
    console_version: str,
    qa_criteria: dict[str, Any] | None = None,
    supplementary_files: Iterable[tuple[str | Path, str]] = (),
    job_lipid_rt_check: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Write the Materials and Methods, QA Results, supplementary tables, audit and bundle.

    supplementary_files are (path, name in the bundle) pairs the bundle carries beside the five
    report files: the run's QA figures. Each is scanned as the bundle is; one that still names what
    a shared report may not is left out with a warning, never a refusal of the report.

    job_lipid_rt_check is what the run's job recorded of the lipid RT check (its finalisation's lipid_rt_check,
    or the Console's summary line read from the job's log): the summary a run without a unit manifest - a guided
    or laboratory run - has nowhere else (lipid_rt_check_evidence).
    """
    root = Path(output_root).expanduser().resolve()
    # A unit whose run left an mzTab-M naming a location of this machine, or MS-DIAL's library copy in its
    # output, is held: its outputs are not published until a retry has done what the run could not. So is a
    # unit restored for viewing (project_restore), until its undo.
    manifest_text = str(workflow.get("repository_run_manifest") or "").strip()
    if manifest_text:
        from .run_finalisation import BLOCKS_SHARING, FinalisationHeld, resolve_finalisation_holds

        held = [item for item in resolve_finalisation_holds(manifest_text)
                if BLOCKS_SHARING in (item.get("blocks") or [])]
        if held:
            raise FinalisationHeld(
                BLOCKS_SHARING, "this unit's outputs are held from sharing, so no publication report was written",
                held,
            )
    root.mkdir(parents=True, exist_ok=True)
    # A QA report from before 0.5.3 is read as 0.5.3 would have written it, so that the text, the table
    # and the audit all apply the same QC minimum and carry the same reasons.
    # A run-order criterion is withheld where the unit manifest records the order as the file listing
    # and the analysis files still carry it (decided 2026-09-29).
    from .repository_reanalysis import recorded_order_source

    order_source = recorded_order_source(
        workflow.get("repository_run_manifest"), list(workflow.get("files") or [])
    )
    if qa_report and isinstance(qa_report.get("summary"), dict):
        qa_report = {
            **qa_report,
            "summary": with_recorded_order(with_qc_minimum(qa_report["summary"]), order_source),
        }
    # Everything below is built to be shared. Evidence is read from the local workflow; what is written is
    # redacted: a repository unit's report carries no path of this machine and declares that it does not,
    # and any report names a private library by file name and sha256, never by where it is kept.
    sharing = SharingContext.for_state(workflow, run_directory=root, recorded=_recorded_libraries(root))
    libraries = sharing.identities()
    report_workflow = dict(workflow)
    report_workflow["automatic_rt_correction_evidence"] = (
        _automatic_rt_correction_evidence(root, workflow)
    )
    multi_energy_aif = multi_energy_aif_evidence(workflow)
    if multi_energy_aif:
        report_workflow["multi_energy_aif_evidence"] = multi_energy_aif
    lipid_rt_evidence = lipid_rt_check_evidence(root, workflow, job_lipid_rt_check)
    if lipid_rt_evidence:
        report_workflow["lipid_rt_check_evidence"] = lipid_rt_evidence
    in_silico_codes = in_silico_code_evidence(root, workflow)
    if in_silico_codes:
        report_workflow["in_silico_code_evidence"] = in_silico_codes
    criteria = _criteria(qa_criteria)
    qa_assessment = assess_qa(qa_report, criteria)
    provenance_warnings = _library_warnings(report_workflow, libraries)
    automatic_rt_evidence = report_workflow["automatic_rt_correction_evidence"]
    if automatic_rt_evidence.get("requested") and not automatic_rt_evidence.get("performed"):
        provenance_warnings.append(
            "Automatic alignment RT correction was requested, but the retained Console audit "
            f"does not prove that it was performed ({automatic_rt_evidence.get('reason', 'unknown')})."
        )
    left_uncorrected = int(
        (automatic_rt_evidence.get("model_sources") or {}).get("Uncorrected", 0)
    )
    if automatic_rt_evidence.get("performed") and left_uncorrected:
        provenance_warnings.append(
            f"Automatic alignment RT correction left {left_uncorrected} file(s) uncorrected, so "
            "aligned retention times, mzTab-M included, contain measured retention times wherever "
            "those files contribute a peak."
        )
    reference_check = _automatic_rt_reference_check(root, workflow) if automatic_rt_evidence.get("performed") else None
    if reference_check and reference_check.get("warning"):
        provenance_warnings.append(reference_check["warning"])
    if reference_check:
        # The supplementary CSV and workbook say whether the run mapped onto the approved preview's reference.
        automatic_rt_evidence["approved_reference_check"] = reference_check.get("status", "")
    methods = sharing.text(_methods_text(
        report_workflow, qa_report, qa_assessment, app_version, console_version, libraries
    ))
    results = sharing.text(_results_text(qa_report, qa_assessment))
    provenance_warnings = sharing.view(provenance_warnings)
    qa_assessment = sharing.view(qa_assessment)
    report_workflow = sharing.view(report_workflow)
    qa_report = sharing.view(qa_report) if qa_report is not None else None
    rows = supplementary_rows(
        report_workflow,
        qa_report,
        qa_assessment,
        app_version=app_version,
        console_version=console_version,
        libraries=libraries,
        shared_paths=sharing.full,
    )

    methods_path = root / "MS_DIAL_Materials_and_Methods.txt"
    results_path = root / "MS_DIAL_QA_Results.txt"
    table_path = root / "Supplementary_Table_MS_DIAL.tsv"
    workbook_path = root / "Supplementary_Table_MS_DIAL.xlsx"
    audit_path = root / "MS_DIAL_publication_report.json"
    bundle_path = root / "MS_DIAL_publication_reporting_bundle.zip"

    methods_path.write_text(methods + "\n", encoding="utf-8")
    results_path.write_text(results + "\n", encoding="utf-8")
    with table_path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(
            handle,
            fieldnames=["Section", "Record", "Parameter", "Value", "Unit or note", "Source"],
            delimiter="\t",
            lineterminator="\n",
        )
        writer.writeheader()
        writer.writerows(rows)
    write_supplementary_workbook(
        workbook_path,
        report_workflow,
        qa_report,
        qa_assessment,
        app_version=app_version,
        console_version=console_version,
        libraries=libraries,
    )
    supplementary = [(Path(source), str(name)) for source, name in supplementary_files]
    bundle_extras: list[tuple[str, bytes]] = []
    bundle_warnings: list[str] = []
    for path, name in supplementary:
        try:
            data = path.read_bytes()
        except OSError as error:
            bundle_warnings.append(f"{name} was left out of the bundle: it could not be read ({type(error).__name__}).")
            continue
        findings = sharing.scan(name, data)
        if findings:
            bundle_warnings.append(f"{name} was left out of the bundle: " + "; ".join(findings) + ".")
            continue
        bundle_extras.append((name, data))
    audit = {
        **(
            # Any value binds the artifacts written with this report, as the gate reads it.
            {"shared_path_policy": PATH_POLICY, "shared_paths": sharing.describe()} if sharing.full else {}
        ),
        **(
            {"bundle_supplementary_files": [name for name, _ in bundle_extras], "bundle_warnings": bundle_warnings}
            if supplementary else {}
        ),
        "generated_at": dt.datetime.now().astimezone().isoformat(),
        "software": {
            "msdial_console_version": console_version or "not recorded",
            "msdial_interactive_version": app_version,
        },
        "qa_assessment": qa_assessment,
        # Where the analytical order came from, as the unit manifest records it (None: not recorded).
        "analytical_order_source": order_source,
        "library_provenance_warnings": provenance_warnings,
        # Each library the run loaded, by file name and sha256; never by location.
        "libraries": libraries,
        "workflow": report_workflow,
        "qa_report": qa_report,
    }
    audit_path.write_text(
        json.dumps(audit, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    with zipfile.ZipFile(bundle_path, "w", zipfile.ZIP_DEFLATED) as archive:
        for path in (methods_path, results_path, workbook_path, table_path, audit_path):
            archive.write(path, path.name)
        for name, data in bundle_extras:
            archive.writestr(name, data)
    written = (methods_path, results_path, table_path, workbook_path, audit_path, bundle_path)
    try:
        for path in written:
            sharing.assert_shareable(path)
    except SharingError:
        # A report that failed its own check is not left behind to be shared by hand.
        for path in written:
            path.unlink(missing_ok=True)
        raise
    return {
        "methods_text": methods,
        "qa_results_text": results,
        "qa_assessment": qa_assessment,
        "warnings": provenance_warnings,
        "methods_file": str(methods_path),
        "qa_results_file": str(results_path),
        "supplementary_workbook": str(workbook_path),
        "supplementary_table": str(table_path),
        "audit_file": str(audit_path),
        "bundle": str(bundle_path),
        **(
            {"bundle_supplementary_files": [name for name, _ in bundle_extras], "bundle_warnings": bundle_warnings}
            if supplementary else {}
        ),
    }


def _recorded_libraries(run_directory: Path) -> list[dict[str, Any]]:
    """The run manifest's library records: the checksum of what the run loaded, taken when it was prepared."""
    try:
        manifest = json.loads((run_directory / "run-manifest.json").read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return []
    libraries = manifest.get("libraries") if isinstance(manifest, dict) else None
    return [item for item in libraries if isinstance(item, dict)] if isinstance(libraries, list) else []


def qa_report_for_run(qa_report: dict[str, Any], run_directory: Any) -> dict[str, Any]:
    """A job's live QA report, with the run-order statistics withheld as its publication report would.

    The run's own workflow-settings.json names its unit manifest and files. Without them, or for a
    QA matrix read by path alone, the report is returned unchanged, with no source attached.
    """
    from .repository_reanalysis import recorded_order_source

    settings = Path(str(run_directory or "")).expanduser() / "workflow-settings.json"
    if not str(run_directory or "").strip() or not settings.is_file():
        return qa_report
    try:
        state = json.loads(settings.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return qa_report
    if not isinstance(state, dict):
        return qa_report
    order_source = recorded_order_source(state.get("repository_run_manifest"), list(state.get("files") or []))
    result = dict(qa_report)
    if isinstance(result.get("summary"), dict):
        result["summary"] = with_recorded_order(result["summary"], order_source)
    result["analytical_order_source"] = order_source
    return result


def assess_qa(
    qa_report: dict[str, Any] | None,
    criteria: dict[str, float] | None = None,
) -> dict[str, Any]:
    resolved = _criteria(criteria)
    summary = (qa_report or {}).get("summary", {})
    summary = with_qc_minimum(summary) if qa_report and isinstance(summary, dict) else summary
    reasons = summary.get("not_assessed_reasons") if isinstance(summary, dict) else None
    reasons = reasons if isinstance(reasons, dict) else {}
    checks = [
        _check(summary, "median_qc_rsd_percent", "Median QC feature RSD", "<=", resolved["median_qc_rsd_percent_max"], "%"),
        _check(summary, "qc_features_rsd_le_30_percent", "Fraction of QC features with RSD <=30%", ">=", resolved["qc_features_rsd_le_30_fraction_min"], "fraction"),
        _check(summary, "median_qc_detection_rate", "Median QC detection rate", ">=", resolved["median_qc_detection_rate_min"], "fraction"),
        _check(summary, "sample_blank_ratio_ge_3", "Fraction of features with Sample/Blank >=3", ">=", resolved["sample_blank_ratio_ge_3_fraction_min"], "fraction"),
        _check(summary, "qc_pca_relative_dispersion", "QC PCA relative dispersion", "<=", resolved["qc_pca_relative_dispersion_max"], "ratio"),
        _check(summary, "median_blank_carryover_ratio", "Median blank carryover ratio", "<=", resolved["median_blank_carryover_ratio_max"], "fraction"),
        _check(summary, "run_order_intensity_correlation", "Absolute run-order/intensity correlation", "abs<=", resolved["run_order_intensity_abs_correlation_max"], "correlation"),
    ]
    fallback = "the QA matrix gives no value for it" if qa_report else "no LC-MS QA matrix was supplied"
    for item in checks:
        if item["status"] == "not_assessed":
            item["reason"] = str(reasons.get(item["metric"]) or fallback)
    evaluated = [item for item in checks if item["status"] != "not_assessed"]
    passed = [item for item in evaluated if item["status"] == "pass"]
    return {
        "status": "not_assessed" if not evaluated else ("pass" if len(passed) == len(evaluated) else "review"),
        "passed": len(passed),
        "evaluated": len(evaluated),
        "checks": checks,
        "criteria": resolved,
    }


def supplementary_rows(
    workflow: dict[str, Any],
    qa_report: dict[str, Any] | None,
    qa_assessment: dict[str, Any],
    *,
    app_version: str,
    console_version: str,
    libraries: list[dict[str, Any]] | None = None,
    shared_paths: bool = False,
) -> list[dict[str, str]]:
    rows: list[dict[str, str]] = []

    def add(section: str, record: str, parameter: str, value: Any, note: str = "", source: str = "MS-DIAL Interactive") -> None:
        rows.append(
            {
                "Section": section,
                "Record": record,
                "Parameter": parameter,
                "Value": _value(value),
                "Unit or note": note,
                "Source": source,
            }
        )

    add("Software", "MS-DIAL Console", "Version", console_version or "not recorded")
    add("Software", "MS-DIAL Interactive", "Version", app_version)
    for index, file in enumerate(workflow.get("files", []), start=1):
        record = str(file.get("file_name") or f"Analysis file {index}")
        for key in ("file_path", "file_name", "file_type", "class_id", "raw_format", "vendor", "acquisition_type", "batch_order", "analytical_order", "factor"):
            if key in file:
                note = "" if key != "file_path" else (
                    "Path relative to the analysis unit's workspace (raw/: its raw data directory)"
                    if shared_paths else "Local absolute path; review before publication"
                )
                add("Data", record, key, file.get(key), note)

    annotation_keys = {
        "msp_annotators", "text_annotators", "selected_lipids", "selected_adducts",
        "library_provenance", "lbm_path", "lbm_rt_tolerance", "lbm_ms1_tolerance",
        "lbm_ms2_tolerance", "lbm_weighted_dot_product", "lbm_simple_dot_product",
        "lbm_reverse_dot_product", "lbm_matched_peaks_percentage",
        "lbm_minimum_spectrum_match", "lbm_use_rt_scoring", "lbm_use_rt_filtering",
    }
    excluded = {
        "files",
        "console_path",
        "template_path",
        "output_root",
        "automatic_rt_correction_evidence",
        "multi_energy_aif_evidence",
        "lipid_rt_check_evidence",
        "in_silico_code_evidence",
    } | annotation_keys
    from .supplementary_excel import _unused_anchor_setting

    for key in sorted(workflow):
        if key not in excluded:
            # A #845 setting the method file did not write is said to be unused, as in the workbook (CONF-39).
            unused = _unused_anchor_setting(key, workflow) if workflow.get("execute_automatic_rt_correction") else ""
            add("Guided setup", "Workflow", key, workflow[key], f"not used: {unused}" if unused else "")
    for key in ("console_path", "template_path", "output_root"):
        if key in workflow:
            note = (
                "File name, or path relative to the analysis unit's workspace" if shared_paths
                else "Local path; omit from publication table if required"
            )
            add("Run audit", "Local environment", key, workflow[key], note)

    for index, item in enumerate(workflow.get("msp_annotators", []), start=1):
        _add_mapping(add, "Annotation", str(item.get("annotator_id") or f"MSP annotator {index}"), item)
    for index, item in enumerate(workflow.get("text_annotators", []), start=1):
        _add_mapping(add, "Annotation", str(item.get("annotator_id") or f"Text annotator {index}"), item)
    lbm = {key: workflow.get(key) for key in sorted(annotation_keys) if key.startswith("lbm_") and key in workflow}
    if any(value not in (None, "") for value in lbm.values()):
        _add_mapping(add, "Annotation", "LBM annotator", lbm)
    for index, adduct in enumerate(workflow.get("selected_adducts", []), start=1):
        add("Annotation", f"Adduct {index}", "selected_adduct", adduct)
    for index, lipid in enumerate(workflow.get("selected_lipids", []), start=1):
        _add_mapping(add, "Annotation", f"Lipid query {index}", lipid)
    for index, library in enumerate(workflow.get("library_provenance", []), start=1):
        _add_mapping(add, "Library provenance", str(library.get("label") or f"Library {index}"), library)
    for library in libraries or []:
        for key in (
            "role", "library_kind", "sha256", "bytes", "distribution", "doi", "source", "version", "license",
            "preprocessing",
        ):
            if library.get(key) not in (None, "", []):
                add("Library identity", str(library.get("name") or ""), key, library[key],
                    "Not distributed" if key == "distribution" and library.get("private") else "")

    for key, value in (workflow.get("multi_energy_aif_evidence") or {}).items():
        add("Acquisition", "Multi-energy AIF", key, value, "Campaign disposition (raw headers)")

    lipid_rt_evidence = workflow.get("lipid_rt_check_evidence") or {}
    for key in ("setting", "written_to_method_file", "console_capability", "ran", "review_files", "rule_version",
                "parameter_hash", "summary"):
        if key in lipid_rt_evidence:
            add("Lipid RT check", "MS-DIAL lipid retention-time order check", key, lipid_rt_evidence[key],
                "Derived from the method file and retained Console outputs", "MS-DIAL Console")

    in_silico_codes = workflow.get("in_silico_code_evidence") or {}
    if in_silico_codes:
        add("Annotation", "In-silico matches", "annotation_codes", in_silico_codes.get("codes") or {},
            "MS-DIAL annotation code of each in-silico match (evidence source InSilico) in the mzTab-M; 450 is "
            "MS/MS matched to an in-silico (predicted) reference spectrum", "MS-DIAL Console")

    automatic_rt_evidence = workflow.get("automatic_rt_correction_evidence") or {}
    if automatic_rt_evidence.get("requested"):
        for key in (
            "performed",
            "method_key_applied",
            "reference_file_id",
            "reference_file_name",
            "files_audited",
            "selected_anchor_count",
            "model_sources",
            "outlier_test",
            "local_support_rt_window",
            "local_support_rt_window_source",
            "outlier_mad_threshold",
            "outlier_status_counts",
            # MsdialWorkbench#845.
            "run_kind",
            "anchor_mode",
            "anchor_library",
            "anchor_library_sha256",
            "selected_user_anchor_count",
            "selected_automatic_anchor_count",
            "exclusion_count",
            "excluded_candidate_count",
            "approved_reference_check",
            "reason",
            "summary_file",
            "anchors_file",
            "method_keys_file",
        ):
            add(
                "Automatic alignment RT correction evidence",
                "Retained run evidence",
                key,
                automatic_rt_evidence.get(key),
                "Derived from retained Console outputs",
                "MS-DIAL Console audit",
            )

    if qa_report:
        for key, value in sorted((qa_report.get("summary") or {}).items()):
            if key == "not_assessed_reasons":
                continue  # each criterion's own row carries its reason
            add("Quality assurance", "Observed metric", key, value)
        for item in qa_assessment.get("checks", []):
            add("Quality assurance", item["label"], "Observed", item.get("value"), item.get("unit", ""))
            add("Quality assurance", item["label"], "Criterion", f"{item['operator']} {item['threshold']}", item.get("unit", ""))
            add("Quality assurance", item["label"], "Assessment", item["status"])
            if item.get("status") == "not_assessed" and item.get("reason"):
                add("Quality assurance", item["label"], "Not assessed because", item["reason"])
        for index, standard in enumerate(qa_report.get("internal_standards", []), start=1):
            _add_mapping(add, "Quality assurance", str(standard.get("name") or f"Internal standard {index}"), {key: value for key, value in standard.items() if key != "values"})
    return rows


def _methods_text(
    workflow: dict[str, Any],
    qa_report: dict[str, Any] | None,
    assessment: dict[str, Any],
    app_version: str,
    console_version: str,
    libraries: list[dict[str, Any]] | None = None,
) -> str:
    files = workflow.get("files", [])
    project_type = str(workflow.get("project_type", "lcms")).lower()
    project = {
        "lcms": "LC-MS",
        "gcms": "GC-MS",
        "dims": "DI-MS",
        "lcimms": "LC-IM-MS",
        "imms": "IM-MS",
        "imaging": "imaging MS",
    }.get(project_type, project_type.upper())
    ion = str(workflow.get("ion_mode", "not recorded")).lower()
    omics = str(workflow.get("target_omics", "not recorded")).lower()
    console = console_version if console_version and console_version != "not recorded" else "[VERSION NOT RECORDED]"
    interactive = app_version if app_version and app_version != "not recorded" else "[VERSION NOT RECORDED]"
    paragraphs = [
        "MS-DIAL data processing",
        (
            f"Raw mass spectrometry data ({len(files)} analysis files) were processed using "
            f"MS-DIAL Console version {console} through MS-DIAL Interactive version {interactive}. "
            f"The workflow was configured for {project} {ion}-ion {omics} analysis."
            + _target_omics_sentence(workflow)
            + " Complete sample "
            "metadata, processing parameters, annotation settings, and library provenance are provided "
            "in Supplementary Table S1."
            + _input_integrity_sentence(workflow)
            + _wiff_fallback_sentence(workflow)
        ),
        _processing_sentence(workflow, project_type),
        _annotation_sentence(workflow, libraries),
    ]
    lipid_rt_sentence = _lipid_rt_check_sentence(workflow.get("lipid_rt_check_evidence") or {})
    if lipid_rt_sentence:
        paragraphs.append(lipid_rt_sentence)
    if workflow.get("execute_rt_correction"):
        paragraphs.append(
            "Retention-time correction was applied using the anchor library and reviewed peak selections documented in Supplementary Table S1."
        )
    automatic_rt_evidence = workflow.get("automatic_rt_correction_evidence") or {}
    if automatic_rt_evidence.get("performed"):
        reference = (
            automatic_rt_evidence.get("reference_file_name")
            or automatic_rt_evidence.get("reference_file_id")
        )
        sources = automatic_rt_evidence.get("model_sources") or {}
        # MsdialWorkbench#1051. The tenth is a constant of the Console, not a setting.
        corrected_blanks = int(automatic_rt_evidence.get("corrected_blank_count", 0))
        own_anchor_blanks = (
            f"The files corrected from their own anchors include {corrected_blanks} Blank file(s), corrected from "
            "the named anchors detected in them alone; a named anchor counted in a Blank only when its peak was at "
            "least a tenth as high as its median height in the non-Blank files. "
        ) if corrected_blanks else ""
        blank_models = int(sources.get("InterpolatedBlank", 0)) + int(sources.get("NearestBlank", 0))
        uncorrected = int(sources.get("Uncorrected", 0))
        others = max(int(automatic_rt_evidence.get("files_audited", 0)) - 1, 0)
        # The counts say how much of the run the correction reached: "applied" alone read the
        # same for one corrected file in thirty as for all of them. They partition the files
        # other than the reference, whose model is the identity. The axis sentence describes
        # the Console of MsdialWorkbench#810: alignment keeps the corrected times, so aligned
        # RTs, mzTab-M included, are on the reference file's axis while .mdpeak and annotation
        # keep measured ones, and no Console output says so. A file left uncorrected joins
        # alignment at its measured RTs, so where one exists the axis claim holds only for
        # features it does not contribute to.
        if uncorrected:
            # The spot RT exported as retention_time_in_seconds is the mean of the detected
            # peaks' apex RTs; start and end are the earliest and latest single apex RTs.
            axis = (
                f"Peaks from the {uncorrected} file(s) that kept their original retention times "
                "enter alignment at their measured retention times. An aligned feature "
                "retention time, exported as the mzTab-M retention_time_in_seconds, is the mean "
                "of the contributing peaks' apex retention times: it is on the retention-time "
                f"axis of reference file {reference} only where none of those files contributes, "
                "includes their measured retention times otherwise, and is wholly measured for "
                "a feature detected only in them. Its start and end are the earliest and latest "
                "single apex retention times, either of which can be a measured one"
            )
        else:
            axis = (
                "Aligned feature retention times, including those exported in mzTab-M, are "
                f"therefore on the retention-time axis of reference file {reference}"
            )
        paragraphs.append(
            "After peak detection and annotation on the original retention-time axis, "
            f"{_automatic_rt_anchor_sentence(automatic_rt_evidence, workflow)}"
            f"{_automatic_rt_mode_outlier_sentence(automatic_rt_evidence)} The retained "
            f"Console audit records reference file {reference}, which defines the axis and "
            f"keeps its measured retention times. Of the other {others} audited file(s), "
            f"{automatic_rt_evidence.get('corrected_file_count', 0)} were corrected from their "
            f"own anchors ({automatic_rt_evidence.get('selected_anchor_count', 0)} distinct "
            f"anchor(s) used), {blank_models} Blank file(s) took an interpolated or "
            f"nearest-sample model, and {uncorrected} kept their original retention times. "
            f"{own_anchor_blanks}{axis}; per-file peak lists and annotation retention-time evidence keep the "
            "measured retention times. The per-file models and anchor evidence are documented "
            "in Supplementary Table S1 and the retained automatic RT-correction TSV files."
        )
    paragraphs.extend(["Quality assurance", _qa_methods_sentence(qa_report, assessment)])
    return "\n\n".join(paragraphs)


def _input_integrity_sentence(workflow: dict[str, Any]) -> str:
    """' Of the N analysis inputs, ...' for a repository unit some of whose inputs came out of archives.

    The unit manifest's input lineage says what vouches for each such input; an input extracted from
    an archive whose published MD5 matched was never compared with a checksum of its own, and is not
    called checksum-verified (the gate's SUM-2). Empty for any other run, which reads as it did.
    """
    from .repository_reanalysis import input_integrity_statement, read_manifest

    manifest_path = str(workflow.get("repository_run_manifest") or "").strip()
    if not manifest_path:
        return ""
    try:
        manifest = read_manifest(manifest_path)
    except (OSError, ValueError):
        return ""
    statement = input_integrity_statement(manifest if isinstance(manifest, dict) else None)
    return f" {statement}" if statement else ""


def _wiff_fallback_sentence(workflow: dict[str, Any]) -> str:
    """' The N SCIEX analysis file(s) ... were read from the .wiff' for a repository unit switched from its .wiff2 to
    its .wiff after a Console failure (wiff_fallback, the user's decision of 2026-10-31) or from the start (the second
    rule, 2026-11-04), else ''. It says what was read in place of what, and why, so the report never reads as a run of
    the preferred encoding."""
    from . import wiff_fallback
    from .repository_reanalysis import read_manifest

    manifest_path = str(workflow.get("repository_run_manifest") or "").strip()
    if not manifest_path:
        return ""
    try:
        record = wiff_fallback.fallback_record(read_manifest(manifest_path))
    except (OSError, ValueError):
        return ""
    swaps = [item for item in record.get("swaps") or [] if isinstance(item, dict)]
    if not swaps:
        return ""
    if record.get("rule") == wiff_fallback.WIFF_FIRST_RULE:
        return (
            f" The {len(swaps)} SCIEX analysis file(s) were deposited both as .wiff2 and as .wiff with its .wiff.scan, and "
            "were read from the .wiff: MS-DIAL Interactive prefers the .wiff2, but multi-file MS-DIAL Console runs on "
            ".wiff2 files of data-dependent acquisitions stopped responding in repeated verification runs while the same "
            "samples completed from their .wiff, so each sample's .wiff was read in place of its .wiff2 from the first "
            f"run ({wiff_fallback.WIFF_FIRST_RULE}; each .wiff's own raw header was read and recorded with the switch)."
        )
    stops = sorted({str(item.get("console_job") or item.get("kind") or "Console")
                    for item in record.get("failed_jobs") or [] if isinstance(item, dict)})
    return (
        f" The {len(swaps)} SCIEX analysis file(s) were deposited both as .wiff2 and as .wiff with its .wiff.scan, and "
        "were read from the .wiff: MS-DIAL Interactive prefers the .wiff2, but a "
        + " and ".join(stops)
        + " MS-DIAL Console run on the .wiff2 files failed or timed out, and the .wiff reader is the more stable one "
        "when files are read in parallel, so the next attempt read each sample's .wiff in place of its .wiff2 "
        f"({wiff_fallback.WIFF_FALLBACK_RULE}; each .wiff's own raw header was read and recorded with the switch)."
    )


def _processing_sentence(workflow: dict[str, Any], project_type: str) -> str:
    peak = (
        f"Features were detected after {workflow.get('smoothing_method', 'not recorded')} smoothing "
        f"using a minimum peak height of {_value(workflow.get('minimum_peak_height'))} and a minimum "
        f"peak width of {_value(workflow.get('minimum_peak_width'))} data points."
    )
    if project_type == "gcms":
        retention = workflow.get("gcms_retention_type", "RT")
        alignment = workflow.get("gcms_alignment_index_type", "RT")
        ri = workflow.get("gcms_ri_compound_type", "not recorded")
        return (
            f"{peak} Electron-ionization data were treated as "
            f"{_value(workflow.get('gcms_accuracy_type'))} mass data. The retention coordinate used for "
            f"annotation was {retention}, and alignment used {alignment}; the configured RI compound type "
            f"was {ri}."
        )
    return (
        f"{peak} The mass-slice width was {_value(workflow.get('mass_slice_width'))} Da. MS1 and MS2 "
        f"centroid tolerances were {_value(workflow.get('ms1_tolerance'))} and "
        f"{_value(workflow.get('ms2_tolerance'))} Da, respectively. Features were aligned with "
        f"retention-time and MS1 tolerances of {_value(workflow.get('alignment_rt_tolerance'))} min and "
        f"{_value(workflow.get('alignment_ms1_tolerance'))} Da."
        + _multi_energy_aif_sentence(workflow.get("multi_energy_aif_evidence") or {})
        + _aif_amplitude_sentence(workflow.get('ms2_deconvolution_amplitude_cutoff') or {})
    )


def _aif_amplitude_sentence(record: dict[str, Any]) -> str:
    if not record.get('applied'):
        return ''
    deviation = ' (an explicit deviation from the default factor of 0.5)' if record.get('deviation') else ''
    return (f" For AIF MS2 deconvolution, the amplitude cut-off was {_value(record.get('value'))}, "
            f"calculated as {_value(record.get('factor'))} times the accepted MS1 minimum peak height "
            f"and rounded to the nearest integer (half up; {record.get('rule_id')}){deviation}.")


# What MsdialWorkbench#825 does with a multi-energy AIF file, as the Methods text and Table S1 state it.
MULTI_ENERGY_AIF_REPRESENTATIVE_ENERGY = (
    "the energy of the feature's MS/MS reference-spectrum match; otherwise the energy whose deconvoluted spectrum "
    "has the most product ions (the lowest such energy on a tie)"
)
# Where the inputs of a multi-energy AIF run record different energy sets (run as is, 2026-10-08).
MULTI_ENERGY_AIF_PER_FILE_SCOPE = (
    "each file was processed with its own per-file representative collision energy, so representative energies "
    "could differ between files"
)


def multi_energy_aif_evidence(workflow: dict[str, Any]) -> dict[str, Any]:
    """The multi-energy AIF record of a repository run, or {} for any other run.

    Present only where the unit's applied campaign disposition ran it as AIF with more than one MS2 collision
    energy (aif_multi_ce_run; raw_metadata_preflight.AIF_MULTI_CE_RULE, a Console with MsdialWorkbench#825) and
    the workflow's files run as AIF. Nothing here is a path.
    """
    from .raw_metadata_preflight import AIF_MULTI_CE_RULE
    from .repository_reanalysis import read_manifest

    manifest_path = str(workflow.get("repository_run_manifest") or "").strip()
    files = [item for item in workflow.get("files") or [] if isinstance(item, dict)]
    aif_files = [item for item in files if str(item.get("acquisition_type") or "").strip().upper() == "AIF"]
    if not manifest_path or not aif_files:
        return {}
    try:
        manifest = read_manifest(manifest_path)
    except (OSError, ValueError):
        return {}
    disposition = manifest.get("campaign_disposition") if isinstance(manifest, dict) else None
    if not isinstance(disposition, dict) or disposition.get("applied") is not True or disposition.get("disposition") != "run":
        return {}
    record = disposition.get("aif_multi_ce_run")
    if not isinstance(record, dict) or record.get("rule") != AIF_MULTI_CE_RULE:
        return {}
    energies = []
    for value in record.get("collision_energies") or []:
        try:
            energies.append(float(value))
        except (TypeError, ValueError):
            continue
    if len(energies) < 2:
        return {}
    console = disposition.get("multi_energy_aif_console") if isinstance(disposition.get("multi_energy_aif_console"), dict) else {}
    # Inputs whose energy sets differ run as they are, on record (user decision, 2026-10-08): each distinct set
    # with its file count, never a file name.
    differing = {}
    if record.get("energy_sets_differ") is True:
        sets = []
        for item in record.get("collision_energy_sets") or []:
            if not isinstance(item, dict):
                continue
            values = []
            for value in item.get("collision_energies") or []:
                try:
                    values.append(float(value))
                except (TypeError, ValueError):
                    continue
            count = item.get("file_count")
            sets.append(
                ", ".join(f"{value:g}" for value in values) + " eV"
                + (f" in {count} file{'s' if count != 1 else ''}" if isinstance(count, int) else "")
            )
        differing = {
            "energy_sets_differ": True,
            "collision_energy_sets_ev": "; ".join(sets),
            "representative_energy_scope": MULTI_ENERGY_AIF_PER_FILE_SCOPE,
        }
    return {
        "collision_energies_ev": ", ".join(f"{value:g}" for value in energies),
        "aif_files": len(aif_files),
        "deconvolution": "separately at each collision energy",
        "representative_energy": MULTI_ENERGY_AIF_REPRESENTATIVE_ENERGY,
        **differing,
        "rule": AIF_MULTI_CE_RULE,
        "console_assembly_sha256": str(console.get("assembly_sha256") or ""),
    }


def _multi_energy_aif_sentence(evidence: dict[str, Any]) -> str:
    """' The all-ion fragmentation data ...' for a multi-energy AIF run, else ''."""
    if not evidence.get("collision_energies_ev"):
        return ""
    return (
        " All-ion fragmentation (AIF) MS/MS data were acquired at collision energies of "
        f"{evidence['collision_energies_ev']} eV. Product-ion spectra were deconvoluted separately at each "
        "collision energy, and each feature's representative MS/MS spectrum was taken at "
        f"{MULTI_ENERGY_AIF_REPRESENTATIVE_ENERGY}."
        + (
            f" The input files recorded different sets of collision energies ({evidence['collision_energy_sets_ev']}), "
            f"and {MULTI_ENERGY_AIF_PER_FILE_SCOPE}."
            if evidence.get("energy_sets_differ") is True
            else ""
        )
    )


def _target_omics_sentence(workflow: dict[str, Any]) -> str:
    """' The MS-DIAL target omics was set to X ...' where a campaign pinned it, else ''."""
    record = workflow.get("target_omics_record") if isinstance(workflow.get("target_omics_record"), dict) else {}
    pinned = str(record.get("pinned") or "").strip()
    if not pinned:
        return ""
    seed = str(record.get("repository_seed") or "").strip()
    suggested = (
        f"; the repository metadata suggested {seed}" if seed and seed != pinned
        else "; the repository metadata suggested the same" if seed else ""
    )
    return f" The MS-DIAL target omics was set to {pinned} as a campaign setting{suggested}."


def _annotation_sentence(workflow: dict[str, Any], libraries: list[dict[str, Any]] | None = None) -> str:
    from .annotation_pipeline import (
        GLACIER_CITATION, GLACIER_SCOPE, IN_SILICO_EVIDENCE_TIER, IN_SILICO_PREPROCESSING_STEPS,
    )
    from .workflow import _as_switch, is_predicted_library_kind

    rows = [row for row in workflow.get("msp_annotators", []) if isinstance(row, dict)]
    in_silico_rows = [row for row in rows if is_predicted_library_kind(row.get("library_kind"))]
    msp_count = len(rows) - len(in_silico_rows)
    in_silico_count = len(in_silico_rows)
    text_count = len(workflow.get("text_annotators", []))
    lbm = bool(str(workflow.get("lbm_path", "")).strip())
    types = []
    if msp_count:
        # Acquired and in-silico annotators are counted apart: a match against predicted spectra is not a
        # reference-spectrum match, and a count that joined them would read as one.
        types.append(
            f"{msp_count} MSP annotator{'s' if msp_count != 1 else ''}"
            + (" searching acquired spectra" if in_silico_count else "")
        )
    if in_silico_count:
        types.append(
            f"{in_silico_count} MSP annotator{'s' if in_silico_count != 1 else ''} searching in-silico "
            "(predicted) spectra"
        )
    if text_count:
        types.append(f"{text_count} text-library annotator{'s' if text_count != 1 else ''}")
    if lbm:
        types.append("one LBM annotator")
    description = ", ".join(types) if types else "the annotation resources listed in Supplementary Table S1"
    cited = []
    for path, item in _matched_library_provenance(workflow):
        # A library its record calls private was not downloaded from where its source points: an in-silico
        # build the authors shared names their public project as its source. It is identified below instead.
        if not item or _declared_private(item):
            continue
        identifier = item.get("doi") or item.get("record_url") or item.get("source")
        if identifier:
            name = item.get("label") or item.get("filename") or Path(path).name or "library"
            cited.append(f"{name} ({identifier})")
    cited = list(dict.fromkeys(cited))
    citation = f" Downloaded libraries were {', '.join(cited)}." if cited else ""
    # A private library has no identifier to cite and is not distributed; its file name and digest are what
    # identify it. Worded so that no sentence here reads as a claim about the inputs' integrity.
    private = [
        f"{item['name']} (SHA-256 {item.get('sha256') or 'not recorded'})"
        for item in libraries or [] if item.get("private") and item.get("name")
    ]
    withheld = (
        f" Libraries that are not distributed are identified by file name and SHA-256 digest: {', '.join(private)}."
        if private else ""
    )
    in_silico = ""
    if in_silico_count:
        # As each in-silico row was searched: a laboratory annotator list may search one with retention time
        # (lab_lcms_metabolomics.apply_annotators), and the Console applies it to any row whatever its kind.
        with_rt = [
            row for row in in_silico_rows
            if _as_switch(row.get("use_rt_scoring")) or _as_switch(row.get("use_rt_filtering"))
        ]
        retention = (
            "the in-silico tier carries no retention time" if not with_rt
            else "every in-silico annotator was also searched with retention time"
            if len(with_rt) == len(in_silico_rows)
            else f"{len(with_rt)} of the {len(in_silico_rows)} in-silico annotators were also searched with "
            "retention time"
        )
        in_silico = (
            " A match against in-silico spectra is reported with the evidence source InSilico (the \"Evidence "
            "source\" column of the MS-DIAL exports; opt_global_evidence_source in mzTab-M), never as a "
            f"reference-spectrum match, and {retention}. MS-DIAL ranks an "
            "accepted match against acquired spectra or LBM rules above an accepted in-silico match, so an "
            "in-silico name is reported only where neither is accepted."
        ) + _in_silico_code_sentence(workflow.get("in_silico_code_evidence") or {})
        if any(str(row.get("evidence_tier") or "") == IN_SILICO_EVIDENCE_TIER for row in in_silico_rows):
            in_silico += f" The in-silico library was {GLACIER_CITATION}; it covers {GLACIER_SCOPE}."
        for library in libraries or []:
            for step in library.get("preprocessing") or []:
                if step in IN_SILICO_PREPROCESSING_STEPS and library.get("name"):
                    in_silico += f" For {library['name']}, {IN_SILICO_PREPROCESSING_STEPS[step]}."
    project_omics = str(workflow.get("target_omics") or "").strip()
    row_omics = sorted({str(row.get("target_omics") or "").strip() for row in rows} - {""})
    scored = (
        f" Every MSP annotator was scored as {' or '.join(row_omics)}, as its own row of the annotator table "
        f"states, rather than with the project's target omics ({project_omics})."
        if rows and project_omics and row_omics and all(str(row.get("target_omics") or "").strip() for row in rows)
        and project_omics not in row_omics
        else ""
    )
    return (
        f"Molecular annotation used {description} with the database-specific settings reported in "
        f"Supplementary Table S1.{citation}{withheld}{in_silico}{scored}"
    )


def in_silico_code_evidence(root: Path, workflow: dict[str, Any]) -> dict[str, Any]:
    """The annotation codes the run's mzTab-M gives its in-silico matches, for a run with an in-silico annotator.

    {"codes": {code: count}, "mztab_files": n}; empty for a run without one. Read from the output, since no Console
    capability marker tells a Console that gives such a match 450 from one that gives it 430 (annotation_codes).
    """
    from .mztab_validation import find_mztab_files, validate_mztab_file
    from .workflow import is_predicted_library_kind

    rows = [row for row in workflow.get("msp_annotators", []) if isinstance(row, dict)]
    if not any(is_predicted_library_kind(row.get("library_kind")) for row in rows):
        return {}
    codes: dict[str, int] = {}
    files = find_mztab_files(root)
    for path in files:
        try:
            found = validate_mztab_file(path).get("annotation_codes") or {}
        except OSError:
            continue
        for code, count in (found.get("in_silico_match_codes") or {}).items():
            codes[code] = codes.get(code, 0) + int(count)
    return {"codes": dict(sorted(codes.items())), "mztab_files": len(files)}


def _in_silico_code_sentence(evidence: dict[str, Any]) -> str:
    """What the Methods say of the annotation code an in-silico match carries (annotation_codes)."""
    from .annotation_codes import (
        ACQUIRED_SPECTRUM_ANNOTATION_CODE, IN_SILICO_ANNOTATION_CODE, IN_SILICO_CODE_DESCRIPTION,
    )

    code = f"{IN_SILICO_ANNOTATION_CODE} ({IN_SILICO_CODE_DESCRIPTION})"
    codes = {str(key): value for key, value in (evidence.get("codes") or {}).items() if value and str(key) != "null"}
    other = sorted(key for key in codes if key != str(IN_SILICO_ANNOTATION_CODE))
    if codes and not other:
        return (
            f" Each in-silico match carries the MS-DIAL annotation code {code} (the mzTab-M reliability column and "
            "the exports' annotation tag) and is not counted as an identification."
        )
    if other and str(IN_SILICO_ANNOTATION_CODE) in codes:
        # A Console with the code gives a match it also scored by retention time another one (as 330 for 430).
        return (
            f" Accepted in-silico matches carry the MS-DIAL annotation code {code}, and those also matched by "
            f"retention time or another criterion the code {', '.join(other)}; the evidence source InSilico marks "
            "every one of them, and none is counted as an identification."
        )
    if other:
        return (
            f" The MS-DIAL Console used predates the in-silico annotation code {code}: it gave "
            f"{'these matches' if len(codes) == len(other) else 'some of these matches'} the code "
            f"{', '.join(other)}, which it also gives MS/MS matches against acquired reference spectra, so the "
            "evidence source InSilico, not the code, marks them; they are not counted as identifications."
        )
    # No in-silico match in the output says which code this Console gives: both are stated as conditions.
    return (
        f" An MS-DIAL Console that has the in-silico annotation code gives an accepted in-silico match the code {code}; "
        f"one that predates it gives {ACQUIRED_SPECTRUM_ANNOTATION_CODE}, the code of an MS/MS match against an "
        "acquired reference spectrum, so the evidence source InSilico, not the code, marks an in-silico match, and "
        "none is counted as an identification."
    )


def lipid_rt_check_evidence(
    root: Path, workflow: dict[str, Any], job_record: dict[str, Any] | None = None
) -> dict[str, Any]:
    """What a report says of the lipid RT check: the setting the run asked for, and what the run left.

    The review lists are read from the run directory, written no earlier than its method file; the summary line
    and rule version are the ones the Console stated, as the unit manifest's finalisation of the run recorded
    them, or, for a run without a unit manifest (a guided or laboratory run), as its job recorded them
    (``job_record``: the finalisation's lipid_rt_check, or console_summary of the job's log). Until 0.5.49 only
    the manifest was read, so every guided run's Methods said the summary was not recorded although the Console
    had printed it (V2). Empty for a run that neither set the check nor left a review list: a Lipidomics project
    alone says nothing of it, as a Console from before MsdialWorkbench#832 has no check, and what one with it
    does by default is its own.
    """
    from .lipid_rt_check import run_outcome

    method = workflow.get("lipid_rt_check_method") if isinstance(workflow.get("lipid_rt_check_method"), dict) else {}
    setting = workflow.get("lipid_rt_check") if isinstance(workflow.get("lipid_rt_check"), dict) else None
    if str(workflow.get("project_type", "lcms")).lower() != "lcms":
        return {}
    try:
        since = (root / "method.txt").stat().st_mtime
    except OSError:
        since = None
    export_folder = str(workflow.get("export_folder_path") or "").strip()
    directories = [root, *([export_folder] if export_folder else [])]
    outcome = run_outcome(directories, since)
    if not setting and not outcome["ran"]:
        return {}
    recorded = _finalised_lipid_rt_check(workflow)
    if (
        not str(recorded.get("summary") or "").strip()
        and isinstance(job_record, dict)
        and str(job_record.get("summary") or "").strip()
    ):
        # What the manifest recorded stands; the job adds the summary and what it says, where it has them.
        recorded = {**recorded, **{key: value for key, value in job_record.items() if value not in (None, "")}}
    return {
        "setting": setting,
        "written_to_method_file": bool(method.get("written_to_method_file")),
        "console_capability": method.get("console_capability"),
        "method_reason": str(method.get("reason") or ""),
        "ran": outcome["ran"],
        "review_files": outcome["review_files"],
        "rule_version": str(recorded.get("rule_version") or ""),
        "parameter_hash": str(recorded.get("parameter_hash") or ""),
        "summary": str(recorded.get("summary") or ""),
    }


def _finalised_lipid_rt_check(workflow: dict[str, Any]) -> dict[str, Any]:
    """The unit manifest's record of the run's lipid RT check (run_finalisation), or {}."""
    manifest_path = str(workflow.get("repository_run_manifest") or "").strip()
    if not manifest_path:
        return {}
    try:
        manifest = json.loads(Path(manifest_path).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}
    finalisation = manifest.get("console_run_finalisation") if isinstance(manifest, dict) else None
    record = (finalisation or {}).get("lipid_rt_check") if isinstance(finalisation, dict) else None
    return record if isinstance(record, dict) else {}


def _lipid_rt_check_sentence(evidence: dict[str, Any]) -> str:
    if not evidence:
        return ""
    from .lipid_rt_check import SETTINGS, summary_outcome

    rules =f" (rules {evidence['rule_version']})" if evidence.get("rule_version") else ""
    setting = evidence.get("setting") or {}
    if setting and evidence.get("written_to_method_file"):
        details = "; ".join(
            f"{key[len('Lipid RT check '):] if key != 'Lipid RT check' else 'mode'} {setting.get(answer)}"
            for answer, key, _, _ in SETTINGS
        )
        configured = f"was set to {details}, every setting stated in the method file"
    elif setting:
        # Asked for, but not handed to the Console: what ran was the Console's own, if anything.
        reason = str(evidence.get("method_reason") or "").strip()
        configured = "was asked for, but no setting of it was written to the method file" + (
            f" ({reason})" if reason else ""
        )
    else:
        # Not set and still run (a review list exists): nothing here knows the Console's defaults.
        configured = "was not set by this run and ran at the MS-DIAL Console's own defaults"
    files = evidence.get("review_files") or []
    listed = "Its review list " + ", ".join(
        f"{item['name']} (SHA-256 {item['sha256']}; {item['rows']} row{'s' if item['rows'] != 1 else ''})"
        for item in files
    ) + " is retained with the outputs"
    # The review list alone does not say what the check did: one is written also where the reversed-phase gate
    # was not passed and nothing was evaluated, and none where the check failed. The Console's summary line,
    # as the run's finalisation recorded it, says which.
    ran = summary_outcome(str(evidence.get("summary") or ""))
    if ran == "failed":
        outcome = (
            "The MS-DIAL Console reported that the check failed in this run and withdrew every verdict and "
            "Confirmed tag it had written" + (f". {listed}." if files else "; no review list was written.")
        )
    elif ran == "not_run":
        outcome = "The MS-DIAL Console reported that the check did not run" + (f". {listed}." if files else ".")
    elif ran == "gate_not_passed":
        outcome = (
            f"{listed if files else 'No review list was written'}, but the check's run-level reversed-phase gate "
            "was not passed, so no lipid annotation was evaluated against the retention-time order or tagged "
            "Confirmed."
        )
    elif files and ran == "evaluated":
        outcome = f"{listed}; an empty list means the check found nothing to review."
    elif files:
        outcome = (
            f"{listed}; an empty list means the check listed nothing for review. The Console's summary of the "
            "check was not recorded, so whether its reversed-phase gate was passed is not stated here."
        )
    else:
        outcome = "No review list was written: the check did not run, or failed and withdrew what it had written."
    return (
        f"The lipid retention-time order check of MS-DIAL{rules}, which tags a lipid annotation Confirmed where "
        f"its retention time follows the reversed-phase order of its class, {configured}. {outcome}"
    )


def _qa_methods_sentence(qa_report: dict[str, Any] | None, assessment: dict[str, Any]) -> str:
    if not qa_report:
        return "No LC-MS quality-assurance matrix was supplied when this report was generated; QA claims should be added after assessment."
    summary = qa_report.get("summary", {})
    counts = summary.get("category_counts", {})
    lead = (
        f"Analytical quality was assessed from {summary.get('sample_count', 0)} files "
        f"({counts.get('Sample', 0)} {_plural(counts.get('Sample', 0), 'study sample')}, "
        f"{counts.get('QC', 0)} {_plural(counts.get('QC', 0), 'pooled QC sample')}, and "
        f"{counts.get('Blank', 0)} {_plural(counts.get('Blank', 0), 'blank')})."
    )
    # The battery was recited in full whatever the sample types allowed, so a run with no QC
    # and no Blank read as having had QC precision and blank separation assessed. Name what
    # was evaluated and what could not be, and why.
    return lead + " " + _qa_criteria_sentence(assessment, counts)


def _qa_criteria_sentence(assessment: dict[str, Any], counts: dict[str, Any]) -> str:
    checks = [item for item in assessment.get("checks", []) if isinstance(item, dict)]
    evaluated = [item["label"] for item in checks if item.get("status") != "not_assessed"]
    missing = [item["label"] for item in checks if item.get("status") == "not_assessed"]
    parts = []
    if evaluated:
        parts.append(
            f"Of {len(checks)} prespecified QA criteria, {len(evaluated)} could be evaluated "
            f"({'; '.join(evaluated)}), and {assessment.get('passed', 0)} of them "
            f"{'was' if assessment.get('passed', 0) == 1 else 'were'} met."
        )
    else:
        parts.append(f"None of the {len(checks)} prespecified QA criteria could be evaluated.")
    if missing:
        # Each criterion with the reason it fell to, grouped: "A and B because the run had 0 QC
        # injection(s), and at least three are needed; C because the run had no Blank files". The
        # reasons are fixed phrases, so the public reanalysis gate can compare them with the counts.
        groups: dict[str, list[str]] = {}
        for item in checks:
            if item.get("status") == "not_assessed":
                reason = str(item.get("reason") or "the QA matrix gives no value for it")
                groups.setdefault(reason, []).append(item["label"])
        listing = "; ".join(missing)
        if len(groups) == 1:
            parts.append(f"The other {len(missing)} ({listing}) could not be assessed because {next(iter(groups))}.")
        else:
            clauses = "; ".join(f"{_and_list(labels)} because {reason}" for reason, labels in groups.items())
            parts.append(f"The other {len(missing)} ({listing}) could not be assessed: {clauses}.")
    parts.append("Individual criteria and outcomes are reported in Supplementary Table S1.")
    return " ".join(parts)


def _and_list(items: list[str]) -> str:
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1]


def _results_text(qa_report: dict[str, Any] | None, assessment: dict[str, Any]) -> str:
    if not qa_report:
        return "Quality-assurance results were not generated because no LC-MS QA matrix was supplied."
    summary = qa_report.get("summary", {})
    pieces = [f"Quality assessment included {summary.get('sample_count', 0)} injections and {summary.get('alignment_spot_count', 0)} aligned features."]
    if summary.get("median_qc_rsd_percent") is not None:
        pieces.append(f"The median feature RSD among QC injections was {summary['median_qc_rsd_percent']:.1f}%.")
    if summary.get("median_qc_detection_rate") is not None:
        pieces.append(f"The median QC detection rate was {summary['median_qc_detection_rate'] * 100:.1f}%.")
    if summary.get("qc_pca_relative_dispersion") is not None:
        pieces.append(f"QC relative dispersion in the first two PCA dimensions was {summary['qc_pca_relative_dispersion']:.3f} compared with all displayed samples.")
    pieces.append(_qa_criteria_sentence(assessment, summary.get("category_counts", {})))
    failed = [item["label"] for item in assessment["checks"] if item["status"] == "fail"]
    if failed:
        pieces.append("Criteria requiring review were: " + "; ".join(failed) + ".")
    return " ".join(pieces)


def _library_warnings(workflow: dict[str, Any], libraries: list[dict[str, Any]] | None = None) -> list[str]:
    warnings = []
    # The run manifest's checksum of the file the run loaded is such an identifier too.
    checksummed = {
        str(item.get("name") or "").casefold() for item in libraries or [] if str(item.get("sha256") or "").strip()
    }
    for path, item in _matched_library_provenance(workflow):
        if PureWindowsPath(path).name.casefold() in checksummed:
            continue
        # The warning asks for a version, DOI, repository URL or checksum, so any of them is
        # one; the guided workflow records the repository URL as "source".
        if not item or not any(
            str(item.get(key) or "").strip()
            for key in ("doi", "record_url", "source", "version", "sha256", "md5", "checksum")
        ):
            warnings.append(
                f"No persistent identifier was recorded for {Path(path).name}. Add a database version, DOI, repository URL, or checksum before publication."
            )
    return warnings


def _automatic_rt_reference_check(root: Path, workflow: dict[str, Any]) -> dict[str, Any] | None:
    """The run's RT correction reference file against the preview its approved anchor library came from.

    automatic_rt_review.approved_reference_check, with the approval the workflow recorded for the library the
    run read; None without one, or when the audit cannot be read (the evidence check reports that).
    """
    approval = workflow.get("automatic_rt_correction_anchor_approval")
    if not isinstance(approval, dict) or not approval:
        return None
    from .automatic_rt_review import approved_reference_check, read_automatic_rt_review

    try:
        review = read_automatic_rt_review(root)
    except (OSError, ValueError):
        return None
    return approved_reference_check(review.get("reference"), review.get("anchor_review") or {}, approval)


def _automatic_rt_anchor_sentence(evidence: dict[str, Any], workflow: dict[str, Any]) -> str:
    """How the anchors were chosen, by the anchor mode the audit records (MsdialWorkbench#845).

    Automatic, and every audit written before #845, reads as it always did. UserOnly and Hybrid name the
    anchor library by file name and SHA-256 as the audit records it. When the run's anchor library is
    the one approved from a preview (the approval's library SHA-256 is the audit's), the sentence says
    so; an approval of another version of the library is not claimed.

    The sentence is built from the audit's counts (CONF-11): the named anchors are said to be used only when
    a corrected file used one, the False rows only when they excluded a candidate (exclusion_count above 0),
    and a named anchor is "searched for" in each file, since a file is corrected from those it detected.
    """
    mode = str(evidence.get("anchor_mode") or "Automatic")
    library = str(evidence.get("anchor_library") or "")
    sha256 = str(evidence.get("anchor_library_sha256") or "")
    named = f"anchor library {library} (SHA-256 {sha256})" if library and sha256 else "an anchor library"
    user = _evidence_count(evidence, "selected_user_anchor_count")
    automatic = _evidence_count(evidence, "selected_automatic_anchor_count")
    exclusions = _evidence_count(evidence, "exclusion_count")
    excluded = _evidence_count(evidence, "excluded_candidate_count")
    named_used = f"{user} named anchor(s)" if user is not None else "the named anchors"
    searched = (
        "each searched for in each file's MS1 extracted ion chromatogram within its own m/z and "
        "retention-time window, a file being corrected from the anchors detected in it"
    )
    if mode == "UserOnly":
        text = (
            f"MS-DIAL used {named_used} of the True rows of {named} alone, {searched}; file-specific "
            "piecewise-linear retention-time correction was applied during alignment only, and no anchor was "
            "learned from the detected features."
        )
    elif mode == "Hybrid":
        learned = (f"{automatic} " if automatic is not None else "") + (
            "distributed anchor feature(s) learned from the detected features"
        )
        if user == 0:
            text = (
                f"MS-DIAL searched for the named anchors of the True rows of {named}, but no corrected file used "
                f"one, so the correction used {learned} alone"
            )
        else:
            text = (
                f"MS-DIAL used {named_used} of the True rows of {named}, {searched}, and filled the "
                f"retention-time bins they left empty with {learned}"
            )
        if exclusions and excluded:
            text += (
                f"; the library's {exclusions} False row(s) kept {excluded} automatic candidate(s) within their "
                "m/z and retention-time tolerances out of that selection"
            )
        elif exclusions:
            text += (
                f"; the library's {exclusions} False row(s) matched no automatic candidate of the reference file, "
                "so they excluded none"
            )
        text += ". File-specific piecewise-linear retention-time correction was applied during alignment only."
    else:
        text = (
            "MS-DIAL learned distributed anchor features and applied file-specific "
            "piecewise-linear retention-time correction during alignment only."
        )
    approval = workflow.get("automatic_rt_correction_anchor_approval") or {}
    if (
        mode in {"UserOnly", "Hybrid"}
        and isinstance(approval, dict)
        and sha256
        and str(approval.get("library_sha256") or "").casefold() == sha256.casefold()
    ):
        rows = approval.get("rows") or {}
        accepted = int(rows.get("user_accepted", 0)) + int(rows.get("automatic_accepted", 0))
        rejected = int(rows.get("user_rejected", 0)) + int(rows.get("automatic_rejected", 0))
        text += (
            " The anchors had been reviewed in a preview run, in which MS-DIAL chose the anchors and "
            "stopped before alignment; "
            f"{accepted} anchor(s) were accepted and {rejected} rejected, and the rejected ones were "
            "kept in the library as False rows."
        )
    return text


def _evidence_count(evidence: dict[str, Any], key: str) -> int | None:
    """A count the audit evidence records, or None when it records none."""
    value = evidence.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value:
        return None
    return int(value)


def _automatic_rt_mode_outlier_sentence(evidence: dict[str, Any]) -> str:
    """The outlier test as the anchor mode applied it (MsdialWorkbench#845).

    The test never rejects a user anchor: it flags one it disagrees with and keeps it. In UserOnly every
    anchor is a user anchor, so the rejection sentence would describe something that cannot happen; in
    Hybrid it describes the automatic anchors, and the user anchors are said apart.
    """
    mode = str(evidence.get("anchor_mode") or "Automatic")
    user = (
        " The outlier test does not reject a user anchor; the audit flags each user anchor whose offset "
        "it disagrees with."
    )
    if mode == "UserOnly":
        return user
    if mode == "Hybrid":
        return _automatic_rt_outlier_sentence(evidence) + user
    return _automatic_rt_outlier_sentence(evidence)


def _automatic_rt_outlier_sentence(evidence: dict[str, Any]) -> str:
    """' Each anchor ...' for the outlier test of a Console with MsdialWorkbench#826, else ''.

    Only a #826 audit shows which test judged each anchor and the MS1-cycle floor it used, so a run
    by an older Console is not described as having had either.
    """
    test = evidence.get("outlier_test")
    if test not in (OUTLIER_TEST_LOCAL, OUTLIER_TEST_RUN_WIDE_FLOORED):
        return ""
    threshold = float(evidence.get("outlier_mad_threshold") or 0)
    counts = evidence.get("outlier_status_counts") or {}
    local, run_wide = int(counts.get("LocalOutlier", 0)), int(counts.get("MadOutlier", 0))
    # MsdialWorkbench#1064: said only where it rejected an anchor, as the audit shows the test nowhere else.
    both = int(counts.get("OffBothSides", 0))
    both_sides = (
        " An automatic anchor that passed was also rejected when its offset lay outside the range between the "
        "median offset of the up to three nearest compounds before it and that of those after it by more than "
        f"{threshold:g} times the MS1 cycle time around it; {both} anchor match(es) were rejected by this test."
        if both else ""
    )
    scale = (
        f"by more than {threshold:g} times a robust scale, 1.4826 times the median absolute "
        "deviation but no less than the MS1 cycle time around the anchor"
    )
    if test == OUTLIER_TEST_LOCAL:
        window = float(evidence.get("local_support_rt_window") or 0)
        return (
            " An anchor was rejected when its offset differed from the median of the offsets of the "
            f"other compounds matched in the file within {window:g} min of it (or, where fewer than "
            f"three were found, from the median offset of the file's anchors) {scale}. Reference "
            "candidates whose peak tops lay within two MS1 scans of each other in both the reference "
            "and the judged file (only at identical retention times where a file's scans were "
            "unknown; isotope peaks, adducts) counted as one compound, at their median "
            "offset, and the anchor's own compound was not counted as support for it; "
            f"{local} anchor match(es) were rejected by the local test and {run_wide} by the "
            "file-wide test." + both_sides
        )
    return (
        " An anchor was rejected when its offset differed from the median offset of the file's "
        f"anchors {scale}; {run_wide} anchor match(es) were rejected." + both_sides
    )


def _automatic_rt_correction_evidence(
    root: Path, workflow: dict[str, Any]
) -> dict[str, Any]:
    """Read proof of an executed automatic RT correction from retained run artifacts.

    The judgment is automatic_rt_evidence.automatic_rt_correction_proof, the one the audit
    viewer also shows, so the viewer cannot call a run verified that this report refuses to
    describe. Only the request comes from the workflow.
    """
    if not workflow.get("execute_automatic_rt_correction"):
        return {"requested": False, **unproven(), "reason": "not_requested"}
    return {"requested": True, **automatic_rt_correction_proof(root)}


def _matched_library_provenance(
    workflow: dict[str, Any]
) -> list[tuple[str, dict[str, Any] | None]]:
    # The guided workflow records a library under "path"; the library catalog uses
    # "local_path". Matching only the second made every agent-run library look unrecorded, so
    # the report warned that no identifier existed for libraries whose DOI it held.
    provenance = [item for item in workflow.get("library_provenance", []) if isinstance(item, dict)]

    def recorded_path(item: dict[str, Any]) -> str:
        return str(item.get("local_path") or item.get("path") or "").strip()

    by_path = {
        _library_path_key(recorded_path(item)): item
        for item in provenance
        if recorded_path(item)
    }
    by_name: dict[str, list[dict[str, Any]]] = {}
    for item in provenance:
        name = str(item.get("filename") or Path(recorded_path(item)).name).casefold()
        if name:
            by_name.setdefault(name, []).append(item)

    matches: list[tuple[str, dict[str, Any] | None]] = []
    for path in _used_library_paths(workflow):
        item = by_path.get(_library_path_key(path))
        if item is None:
            same_name = by_name.get(Path(path).name.casefold(), [])
            if len(same_name) == 1:
                item = same_name[0]
        matches.append((path, item))
    return matches


def _declared_private(item: dict[str, Any]) -> bool:
    """Whether a provenance record says its library is private, by its licence or distribution, as sharing reads
    them (sharing.PRIVATE_LICENCE)."""
    from .sharing import PRIVATE_LICENCE

    licence = str(item.get("license") or item.get("licence") or "")
    return (
        item.get("private") is True
        or bool(PRIVATE_LICENCE.search(licence))
        or str(item.get("distribution") or "").strip().casefold() == "private"
    )


def _used_library_paths(workflow: dict[str, Any]) -> list[str]:
    paths = [str(item.get("msp_file_path", "")).strip() for item in workflow.get("msp_annotators", [])]
    paths += [str(item.get("text_db_file_path", "")).strip() for item in workflow.get("text_annotators", [])]
    paths.append(str(workflow.get("lbm_path", "")).strip())
    return list(dict.fromkeys(path for path in paths if path))


def _library_path_key(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        return str(Path(text).expanduser().resolve()).casefold()
    except OSError:
        return text.replace("/", "\\").casefold()


def _criteria(values: dict[str, Any] | None) -> dict[str, float]:
    result = dict(DEFAULT_QA_CRITERIA)
    for key in result:
        if values and values.get(key) not in (None, ""):
            result[key] = float(values[key])
    return result


def _check(summary: dict[str, Any], key: str, label: str, operator: str, threshold: float, unit: str) -> dict[str, Any]:
    value = summary.get(key)
    if value is None or not _finite(value):
        status = "not_assessed"
    elif operator == "<=":
        status = "pass" if float(value) <= threshold else "fail"
    elif operator == ">=":
        status = "pass" if float(value) >= threshold else "fail"
    else:
        status = "pass" if abs(float(value)) <= threshold else "fail"
    return {"metric": key, "label": label, "value": value, "operator": operator, "threshold": threshold, "unit": unit, "status": status}


def _add_mapping(add: Any, section: str, record: str, mapping: dict[str, Any]) -> None:
    for key, value in mapping.items():
        add(section, record, str(key), value)


def _value(value: Any) -> str:
    if value is None:
        return "not recorded"
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, (dict, list, tuple)):
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return str(value)


def _finite(value: Any) -> bool:
    try:
        return math.isfinite(float(value))
    except (TypeError, ValueError):
        return False


def _plural(count: Any, noun: str) -> str:
    return noun if int(count or 0) == 1 else noun + "s"
