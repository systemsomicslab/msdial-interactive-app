from __future__ import annotations

import argparse
import atexit
import functools
import copy
import datetime as dt
import json
import mimetypes
import os
import re
import socket
import sys
import threading
import time
import traceback
import urllib.parse
import urllib.request
import uuid
import webbrowser
from contextlib import contextmanager
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Iterator

from . import __version__
from .agent_bridge import create_datamining_handoff, summarize_job, summarize_jobs
from .automatic_rt_review import extract_anchor_eic, read_automatic_rt_review
from .automatic_rt_anchors import (
    approve_anchors as approve_automatic_rt_anchors,
    create_timestamped_library,
    mark_preview_job as mark_automatic_rt_preview_job,
    read_anchor_library,
    read_preview_record as read_automatic_rt_preview_record,
)
from .agent_workflow import (
    build_guided_plan,
    estimate_peak_height,
    current_peak_tuning_profile,
    estimate_peak_height_range,
    name_automatic_rt_maximum_anchors,
    select_peak_tuning_representative,
    workset_with_maximum_anchors,
)
from .console_management import (
    build_local_console,
    fetch_and_compare_source,
    fetch_and_compare_source,
    fetch_official_console_releases,
    prepare_local_console_build,
)
from .knowledge import KnowledgeBase, next_parameter_question
from .library_catalog import catalog_status, download_library, library_directory
from .literature import evaluate_literature_evidence
from .mztab_validation import list_mztab_outputs, validate_mztab_files, validate_mztab_outputs
from .mztab_preview import preview_mztab_outputs
from .materials_methods import generate_publication_report, qa_report_for_run
from .quality_assurance import build_lcms_qa_report_from_file, find_qa_files
from .qa_figure_outputs import (
    NOT_WRITTEN_FOR_PATH as QA_FIGURES_NOT_WRITTEN_FOR_PATH,
    QA_FIGURES_FOLDER,
    QaMatrixReader,
    current_run_figures,
    failed_result as qa_figures_failed,
    figures_are_current,
    write_internal_standard_figure,
    write_lipidomics_qa_figures,
    write_run_qa_figures,
)
from .repository_metadata import (
    apply_classes_to_analysis_files,
    metadata_workspace,
    metadata_workspace_from_file,
    project_class_hierarchy,
    save_metadata_review,
)
from .repository_qa import propose_repository_qa_targets
from .repository_reanalysis import (
    CATALOG_ADAPTERS as ADAPTERS,
    EligibilityPolicy,
    evaluate_repository_execution_gate,
    request_download_cleanup,
    create_download_lease,
    declared_instrument,
    evaluate_eligibility,
    finalize_download_lease,
    live_run_attempt,
    load_unit_manifest,
    project_from_dict,
    read_manifest,
    record_campaign_authorization,
    record_run_end,
    record_run_process,
    record_run_start,
    record_split_parent_pending,
    ViewingRestoreStands,
    refresh_retained_artifacts,
    resolve_required_download_bytes,
    split_unit_by_acquisition,
    update_manifest,
    _write_json,
)
from .library_copy_store import (
    CONSOLE_TEMP_DIRECTORY_NAME,
    annotation_settings,
    console_temp_directory,
    describe_error,
    settle_console_temp,
)
from .run_finalisation import _sharing_context, finalise_console_run, record_console_temp
from .campaign_authorization import CampaignAuthorizationError, authorize, unit_identity
from .process_liveness import process_created_at
from .workflow import (
    AUTOMATIC_RT_CORRECTION_PREVIEW_ONLY,
    CONSOLE_WATCHDOG_PREFIX,
    console_version,
    console_capabilities,
    console_watch_seconds,
    discover_console_paths,
    inspect_console_path,
    expand_paths,
    expand_paths_report,
    find_mdpeak,
    find_mdscan,
    load_parameter_template,
    detect_raw_format,
    parse_method,
    parse_mdpeak,
    parse_mdscan,
    parse_rt_correction_result,
    prepare_automatic_rt_preview,
    prepare_run,
    prepare_rt_correction_run,
    prepare_tuning_run,
    read_analysis_csv,
    read_adducts,
    read_lipid_queries,
    read_rt_correction_anchors,
    run_console,
    save_rt_correction_anchors,
    recorded_process_alive,
    save_rt_correction_selections,
    stop_orphaned_console,
    is_supported,
    validate_workflow,
)
from .user_settings import (
    download_store_mode,
    load_user_settings,
    save_download_store_mode,
    save_path_settings,
    settings_path,
    user_data_directory,
)
from .worksets import describe_workset_candidate, list_worksets, save_lab_lipidomics_workset, save_workset
from .lab_lipidomics import NEGATIVE as LAB_NEGATIVE, POSITIVE as LAB_POSITIVE
from .lab_lipidomics_agent import (
    check_inputs as lab_check_inputs,
    check_quant_input as lab_check_quant_input,
    finish_normalize as lab_finish_normalize,
    lab_workset_settings,
    merge_lipidome as lab_merge_lipidome,
    plan_normalize as lab_plan_normalize,
    public_check as lab_public_check,
    public_normalize_plan as lab_public_normalize_plan,
    record_event as lab_record_event,
    resolve_standards_for_contract as lab_resolve_standards,
    write_contract as lab_write_contract,
    write_normalize_inputs as lab_write_normalize_inputs,
)
from .lab_lcms_metabolomics_agent import (
    CONTRACT_KEY as LCMS_CONTRACT_KEY,
    check_inputs as lcms_check_inputs,
    finish_normalize as lcms_finish_normalize,
    merge as lcms_merge,
    plan_normalize as lcms_plan_normalize,
    public_check as lcms_public_check,
    public_normalize_plan as lcms_public_normalize_plan,
    record_event as lcms_record_event,
    resolve_standards_for_contract as lcms_resolve_standards,
    write_contract as lcms_write_contract,
)
from .lab_quant_input import quant_input_template as lab_quant_input_template
from .diagnostic_paths import diagnostic_run_directory, is_diagnostic_artifact


ROOT = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent.parent))
STATIC = ROOT / "static"
RESOURCES = ROOT / "resources"
KNOWLEDGE = ROOT / "knowledge"
JOBS: dict[str, dict[str, Any]] = {}
JOBS_LOCK = threading.Lock()
# The jobs that can be stopped now, by job id, guarded by JOBS_LOCK: the cancel flag the job's worker
# checks, the time limits its Console runs under, and the Console's process id once it has one. In memory
# only; a job an earlier backend process left "running" is not running in this one.
PROCESSES: dict[str, dict[str, Any]] = {}
# automatic_rt_preview: the Console in "Automatic RT correction preview only" mode (MsdialWorkbench#845),
# which chooses the automatic RT correction's anchors, writes its audit and stops before alignment.
AUTOMATIC_RT_PREVIEW_JOB_KIND = "automatic_rt_preview"
CANCELLABLE_JOB_KINDS = frozenset(
    {"run", "tuning", AUTOMATIC_RT_PREVIEW_JOB_KIND, "repository_download", "normalize"}
)
CONSOLE_JOB_KINDS = frozenset({"run", "tuning", AUTOMATIC_RT_PREVIEW_JOB_KIND})
# Every job that starts a Console on a repository unit's raw files: a restore for viewing waits for each.
UNIT_JOB_KINDS = CONSOLE_JOB_KINDS | {"rt_correction"}
# waiting_for_shared_download: a repository download whose lease waits while another lease fetches or extracts
# an object of the accession download store that both need. It is running, and cancellable, as any other.
WAITING_FOR_SHARED_DOWNLOAD = "waiting_for_shared_download"
LIVE_JOB_STATUSES = frozenset({"queued", "running", WAITING_FOR_SHARED_DOWNLOAD})
# Repository units a Console job is being set up for, by unit key, guarded by JOBS_LOCK. Held from before
# the run's preparation writes anything until the job is registered, so that two requests for one unit
# cannot both pass the single-flight check.
CONSOLE_SLOTS: dict[str, str] = {}


def _jobs_file() -> Path:
    """Where this backend keeps its job registry.

    One file per user used to be the only choice, so two backends - an interactive session's and a
    campaign's - wrote the same agent-jobs.json. Each overwrote the other's records, and each, on
    restart, marked the other's running jobs interrupted. MSDIAL_INTERACTIVE_JOBS_FILE gives a backend a
    registry of its own; unset, the per-user file is used as before.
    """
    configured = str(os.environ.get("MSDIAL_INTERACTIVE_JOBS_FILE") or "").strip()
    if configured:
        return Path(configured).expanduser().resolve()
    return user_data_directory() / "agent-jobs.json"


JOBS_FILE = _jobs_file()
DOWNLOADS: dict[str, Path] = {}
KB = KnowledgeBase(KNOWLEDGE)


def _artifact_roots(preparation: dict[str, Any]) -> list[Path]:
    values = [preparation.get("run_directory"), preparation.get("export_folder_path")]
    roots: list[Path] = []
    seen: set[str] = set()
    for value in values:
        if not str(value or "").strip():
            continue
        root = Path(str(value)).expanduser().resolve()
        key = str(root).casefold()
        if key not in seen:
            seen.add(key)
            roots.append(root)
    return roots


def _snapshot_run_artifacts(preparation: dict[str, Any]) -> dict[str, list[int]]:
    snapshot: dict[str, list[int]] = {}
    for root in _artifact_roots(preparation):
        if not root.is_dir():
            continue
        for path in _artifact_files(root):
            try:
                stat = path.stat()
            except OSError:
                continue
            snapshot[str(path.resolve())] = [stat.st_mtime_ns, stat.st_size]
    return snapshot


def _classify_artifact(path: Path) -> str:
    name = path.name.casefold()
    if name.endswith(".qa.tsv"):
        return "qa"
    if path.suffix.casefold() in {".mztab", ".mztabm"} or "mztab" in name:
        return "mztab"
    if path.suffix.casefold() in {".mdalign", ".mdpeak", ".mdscan", ".mdmsp", ".mdproject", ".arf2", ".dcl"}:
        return "msdial"
    return "other"


def _verify_expected_exports(preparation: dict[str, Any]) -> dict[str, Any]:
    """Compare the analysis exports the run planned against the ones on disk.

    Returns the counts and the missing paths rather than raising, so the caller decides what a
    shortfall means and the numbers can be recorded either way.
    """
    expected = [str(item) for item in preparation.get("expected_analysis_exports") or []]
    missing = [item for item in expected if not Path(item).is_file()]
    return {
        "expected": len(expected),
        "produced": len(expected) - len(missing),
        "missing": missing,
    }


def _record_peak_height_diagnostic(
    preparation: dict[str, Any],
    estimate: dict[str, Any],
    representative: dict[str, Any],
    job_id: str,
) -> dict[str, Any]:
    """Put the diagnostic in the unit's manifest, or say plainly that there is no unit.

    A laboratory analysis has no repository manifest and nothing is written, which is correct and
    is reported rather than left to look like a write that succeeded.
    """
    from .repository_reanalysis import record_peak_height_diagnostic

    manifest = str(preparation.get("repository_run_manifest") or "").strip()
    contract = str(preparation.get("lab_lipidomics_contract_path") or "").strip()
    metabolomics = str(preparation.get(LCMS_CONTRACT_KEY) or "").strip()
    if not manifest and metabolomics:
        # A laboratory metabolomics run keeps its decisions beside its contract too.
        try:
            record = lcms_record_event(metabolomics, {
                "event": "peak_height_diagnostic", "polarity": preparation.get("lab_lcms_metabolomics_polarity"),
                "job_id": job_id, "representative": {
                    key: representative.get(key)
                    for key in ("file_name", "selection_reason", "instrument_family", "threshold_step")
                },
                "estimate": estimate,
                "diagnostic_directory": str(preparation.get("diagnostic_run_directory") or ""),
            })
        except OSError as error:
            return {"recorded": False, "reason": f"lab_lcms_metabolomics_record_unwritable: {error}"}
        return {"recorded": True, "lab_lcms_metabolomics_record": record}
    if not manifest and contract:
        # A laboratory lipidomics run keeps its decisions beside its contract instead.
        try:
            record = lab_record_event(contract, {
                "event": "peak_height_diagnostic", "polarity": preparation.get("lab_lipidomics_polarity"),
                "job_id": job_id, "representative": {
                    key: representative.get(key)
                    for key in ("file_name", "selection_reason", "instrument_family", "threshold_step")
                },
                "estimate": estimate,
                "diagnostic_directory": str(preparation.get("diagnostic_run_directory") or ""),
            })
        except OSError as error:
            return {"recorded": False, "reason": f"lab_lipidomics_record_unwritable: {error}"}
        return {"recorded": True, "lab_lipidomics_record": record}
    if not manifest:
        return {"recorded": False, "reason": "no_repository_manifest"}
    return record_peak_height_diagnostic(
        Path(manifest),
        estimate,
        representative,
        job_id=job_id,
        diagnostic_directory=str(preparation.get("diagnostic_run_directory") or ""),
        annotation=preparation.get("diagnostic_annotation"),
    )


def _repository_workspace(state: dict[str, Any]) -> str:
    """The analysis-unit workspace a repository workflow belongs to, or "" for a local analysis.

    Read from the unit's own manifest rather than derived from the output path, so a workflow cannot
    steer a diagnostic outside the unit by pointing output_root somewhere else. The manifest is also
    what states which directory the unit owns.
    """
    manifest_text = str(state.get("repository_run_manifest") or "").strip()
    if not manifest_text:
        return ""
    manifest_path = Path(manifest_text).expanduser()
    if not manifest_path.is_file():
        return ""
    try:
        manifest = read_manifest(manifest_path)
    except (OSError, ValueError):
        return ""
    return str(manifest.get("workspace") or "")


# Written into a diagnostic's own directory when it starts and again when it ends, so the estimate can be
# made from disk after the registry has forgotten the job. The heights themselves stay in the Console's
# result file, which is re-read rather than copied.
DIAGNOSTIC_JOB_RECORD = "diagnostic-job.json"


def _same_path(left: Any, right: Any) -> bool:
    if not str(left or "").strip() or not str(right or "").strip():
        return False
    return os.path.normcase(str(Path(str(left)).expanduser().resolve())) == os.path.normcase(
        str(Path(str(right)).expanduser().resolve())
    )


def _campaign_crossing(
    workflow: dict[str, Any], authorization_path: Any, boundary: Any, entry_point: str
) -> tuple[str, dict[str, Any]] | None:
    """Check a campaign approval against the repository unit a workflow runs.

    None when no approval was passed, and the caller asks for its confirmation as before. An approval
    that does not cover this unit and boundary raises, whatever else the request says.
    """
    if not str(authorization_path or "").strip():
        return None
    manifest_text = str((workflow or {}).get("repository_run_manifest") or "").strip()
    if not manifest_text:
        raise CampaignAuthorizationError(
            ["not_a_repository_unit"],
            [
                "A campaign approval covers repository analysis units, and this workflow names no unit "
                "manifest."
            ],
        )
    unit, parent = unit_identity(read_manifest(manifest_text))
    crossing = authorize(
        authorization_path, unit, boundary, entry_point=entry_point, parent_unit_id=parent
    )
    return manifest_text, crossing or {}


def _require_same_unit(job: dict[str, Any], manifest_text: str) -> None:
    """A registered job and a manifest named together must be about the same unit."""
    recorded = str((job.get("preparation") or {}).get("repository_run_manifest") or "")
    if not _same_path(recorded, manifest_text):
        raise ValueError(
            f"Job {job.get('id')} belongs to {recorded or 'no repository unit'}, not to {manifest_text}."
        )


def _diagnostic_job_from_manifest(manifest_text: str, job_id: str) -> dict[str, Any]:
    """A diagnostic job rebuilt from its own directory, for a unit whose registry entry is gone."""
    manifest = load_unit_manifest(manifest_text)
    if not job_id:
        raise ValueError("Name the diagnostic job_id; a unit may hold several diagnostics.")
    directory = diagnostic_run_directory(
        manifest.get("output_directory") or "", job_id, workspace=manifest.get("workspace") or None
    )
    record_path = directory / DIAGNOSTIC_JOB_RECORD
    if not record_path.is_file():
        raise FileNotFoundError(
            f"Diagnostic {job_id} left no {DIAGNOSTIC_JOB_RECORD} in {directory}; it was started by a "
            "version that did not record one, or never started. Run the diagnostic again."
        )
    record = read_manifest(record_path)
    if str(record.get("job_id") or "") != job_id or not _same_path(
        record.get("repository_run_manifest"), manifest["manifest_path"]
    ):
        raise ValueError(f"{record_path} does not describe diagnostic {job_id} of this unit.")
    job = {
        "id": job_id,
        "kind": "tuning",
        "status": str(record.get("status") or "unknown"),
        "result": None,
        "preparation": {
            "peak_tuning_profile": record.get("peak_tuning_profile") or {},
            "repository_run_manifest": manifest["manifest_path"],
            "diagnostic_run_directory": str(directory),
            **(
                {"diagnostic_annotation": dict(record["annotation"])}
                if isinstance(record.get("annotation"), dict)
                else {}
            ),
        },
        "recovered_from": str(record_path),
    }
    if job["status"] == "completed":
        result_file = str(record.get("diagnostic_result_file") or "")
        if str(record.get("analysis_type") or "lcms").lower() == "gcms":
            job["result"] = parse_mdscan(result_file or find_mdscan(str(directory)))
        else:
            job["result"] = parse_mdpeak(result_file or find_mdpeak(str(directory)))
    return job


def _run_job_from_manifest(manifest_text: str, job_id: str = "") -> dict[str, Any]:
    """The production job a unit's manifest recorded at finalisation, for QA and publication."""
    manifest = load_unit_manifest(manifest_text)
    run = manifest.get("finalized_run")
    if not isinstance(run, dict) or not str(run.get("run_directory") or "").strip():
        raise ValueError(
            "This unit's manifest records no finalised production run - it predates that record, or its "
            "run never finished - so it cannot say which QA matrix the run produced. Pass the job_id while "
            "the job is still registered, or name the QA file explicitly."
        )
    if job_id and str(run.get("job_id") or "") != job_id:
        raise ValueError(f"The unit's finalised run is job {run.get('job_id')}, not {job_id}.")
    return {
        "id": str(run.get("job_id") or ""),
        "kind": "run",
        "status": "completed",
        "preparation": {
            "run_directory": str(run["run_directory"]),
            "repository_run_manifest": manifest["manifest_path"],
        },
        "artifacts": dict(run.get("artifacts") or {}),
        "recovered_from": manifest["manifest_path"],
    }


def _recovered_from(job: dict[str, Any] | None) -> dict[str, Any]:
    """Name the manifest a job was rebuilt from, so a reply says it did not come from the registry."""
    return {"recovered_from": job["recovered_from"]} if (job or {}).get("recovered_from") else {}


def _job_qa_figures(job: dict[str, Any] | None, qa_path: str, reader: QaMatrixReader | None = None) -> dict[str, Any]:
    """The run's QA figures, written into <run directory>/qa_figures; a failure is a warning only.

    reader holds what the QA report's own read of the matrix gave the figures, so it is not read twice.
    """
    if job is None:
        return {"status": "not_written", "reason": QA_FIGURES_NOT_WRITTEN_FOR_PATH}
    run_directory = str((job.get("preparation") or {}).get("run_directory") or "").strip()
    try:
        return write_run_qa_figures(qa_path, run_directory or None, reader=reader)
    except Exception as error:
        return qa_figures_failed("this run", error)


def _scoped_run_job(body: dict[str, Any]) -> dict[str, Any] | None:
    """The production job a QA or publication request is scoped to, from the registry or the manifest.

    A job_id the registry still holds is used as it always was. A manifest_path reaches the same job
    after the registry has forgotten it, through the run the manifest recorded at finalisation. Named
    together, they must agree.
    """
    job_id = str(body.get("job_id", "")).strip()
    manifest_text = str(body.get("manifest_path") or "").strip()
    job = None
    if job_id:
        with JOBS_LOCK:
            job = JOBS.get(job_id)
        if job is None and not manifest_text:
            raise ValueError(f"Job not found: {job_id}")
    if job is not None and manifest_text:
        _require_same_unit(job, manifest_text)
    if job is None and manifest_text:
        job = _run_job_from_manifest(manifest_text, job_id)
    return job


def _artifact_files(root: Path) -> list[Path]:
    files = [path for path in root.glob("*") if path.is_file()]
    for child in root.iterdir():
        if not child.is_dir() or child.suffix.casefold() in {".d", ".raw"}:
            continue
        if is_diagnostic_artifact(child):
            continue
        files.extend(path for path in child.glob("*") if path.is_file())
    return [path for path in files if not is_diagnostic_artifact(path)]


def _changed_run_artifacts(
    preparation: dict[str, Any], baseline: dict[str, list[int]]
) -> dict[str, Any]:
    grouped: dict[str, list[str]] = {"mztab": [], "qa": [], "msdial": [], "other": []}
    records: list[dict[str, Any]] = []
    for root in _artifact_roots(preparation):
        if not root.is_dir():
            continue
        for path in _artifact_files(root):
            try:
                stat = path.stat()
            except OSError:
                continue
            resolved = str(path.resolve())
            signature = [stat.st_mtime_ns, stat.st_size]
            if baseline.get(resolved) == signature:
                continue
            kind = _classify_artifact(path)
            grouped[kind].append(resolved)
            records.append(
                {
                    "path": resolved,
                    "kind": kind,
                    "size_bytes": stat.st_size,
                    "modified_time_ns": stat.st_mtime_ns,
                    "change": "created" if resolved not in baseline else "updated",
                }
            )
    for values in grouped.values():
        values.sort()
    records.sort(key=lambda item: item["path"])
    return {**grouped, "records": records}


def _job_artifact_paths(job: dict[str, Any], kind: str) -> list[str]:
    return [str(path) for path in (job.get("artifacts") or {}).get(kind, [])]


def _load_persisted_jobs() -> dict[str, dict[str, Any]]:
    if not JOBS_FILE.is_file():
        return {}
    try:
        raw = json.loads(JOBS_FILE.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        return {}
    jobs = raw.get("jobs", {}) if isinstance(raw, dict) else {}
    if not isinstance(jobs, dict):
        return {}
    now = dt.datetime.now().astimezone().isoformat()
    from .job_store import read_logs
    for job_id,job in jobs.items():
        if not isinstance(job,dict):
            continue
        if 'logs' not in job:
            job['logs']=read_logs(JOBS_FILE,job_id)
        if job.get("status") in LIVE_JOB_STATUSES:
            job["status"] = "interrupted"
            job["updated_at"] = now
            orphan = _orphaned_console(job)
            if orphan is not None:
                job["orphaned_console"] = {**orphan, "checked_at": now}
            if orphan is not None and orphan["alive"]:
                job["error"] = (
                    "The local backend stopped before this job completed, while its MS-DIAL Console (process "
                    f"{orphan['pid']}) ran, and that Console was still running when the backend started again. "
                    "Nothing supervises it now: its output is not read, its time limits are not applied, and "
                    "its outputs will not be checked or recorded by this job. msdial_cancel_job stops it."
                )
            elif orphan is not None and orphan["alive"] is None:
                job["error"] = (
                    "The local backend stopped before this job completed, while its MS-DIAL Console (process "
                    f"{orphan['pid']}) ran; whether that Console still runs could not be read. Its outputs will "
                    "not be checked or recorded by this job."
                )
            elif orphan is not None:
                job["error"] = (
                    "The local backend stopped before this job completed, and its MS-DIAL Console is no longer "
                    "running. Its outputs were not checked or recorded by this job; start the run again."
                )
            else:
                job["error"] = (
                    "The local backend stopped before this job completed. "
                    "A library download can be started again and will resume from its .part file."
                )
            job.setdefault("logs", []).append(job["error"])
    return jobs


def _orphaned_console(job: dict[str, Any]) -> dict[str, Any] | None:
    """The Console a job recorded as running, read again: {pid, process_created_at, alive}; None without one.

    A backend that stops - its MCP server process restarted, for one - does not itself stop the Console it
    started, so the Console may still run. The record says whether it does: alive True for the very process
    recorded (by id and creation time), False once it has exited, None where that cannot be read, or where no
    creation time was recorded to tell a reused id apart.
    """
    if job.get("kind") not in CONSOLE_JOB_KINDS:
        return None
    process = job.get("console_process") if isinstance(job.get("console_process"), dict) else {}
    pid = process.get("pid")
    if not pid:
        return None
    created = process.get("process_created_at")
    return {"pid": pid, "process_created_at": created, "alive": recorded_process_alive(pid, created)}


def _persist_jobs_locked() -> None:
    global _JOBS_WRITER, _SAVED_TERMINAL_STATES
    from .job_store import JobWriter
    if _JOBS_WRITER is None or _JOBS_WRITER.path!=JOBS_FILE:
        _JOBS_WRITER=JobWriter(JOBS_FILE,_snapshot_jobs)
    terminal={key:job.get('status') for key,job in JOBS.items() if job.get('status') not in LIVE_JOB_STATUSES}
    _JOBS_WRITER.request(urgent=terminal!=_SAVED_TERMINAL_STATES)
    _SAVED_TERMINAL_STATES=terminal


def _snapshot_jobs():
    from .job_store import bounded_log_tail
    with JOBS_LOCK:
        ordered=sorted(JOBS.items(),key=lambda item:str(item[1].get('updated_at') or item[1].get('created_at') or ''),reverse=True)[:100]
        jobs={key:copy.deepcopy({k:v for k,v in job.items() if k!='logs'}) for key,job in ordered}
        logs={key:bounded_log_tail(job.get('logs') or []) for key,job in ordered}
    return jobs,logs


def _flush_jobs():
    if _JOBS_WRITER is not None:
        try:
            _JOBS_WRITER.flush()
        except Exception as error:
            print(f'WARNING: final job-store persistence failed: {error}',file=sys.stderr)


def _flush_terminal_jobs(function):
    @functools.wraps(function)
    def wrapped(*args,**kwargs):
        try:
            return function(*args,**kwargs)
        finally:
            _flush_jobs()
    return wrapped


_JOBS_WRITER=None
_SAVED_TERMINAL_STATES={}
atexit.register(_flush_jobs)


JOBS.update(_load_persisted_jobs())
if JOBS:
    with JOBS_LOCK:
        _persist_jobs_locked()


class UnitBusyError(RuntimeError):
    """A Console job was asked for a repository unit that already has one live. Answered with 409."""

    def __init__(self, manifest_text: str, live_job_id: str, detail: str) -> None:
        super().__init__(detail)
        self.manifest_text = manifest_text
        self.live_job_id = live_job_id

    def payload(self) -> dict[str, Any]:
        return {
            "started": False,
            "error": str(self),
            "code": "unit_busy",
            "live_job_id": self.live_job_id,
            "repository_run_manifest": self.manifest_text,
        }


class UnitRestoredError(UnitBusyError):
    """A Console job was asked for a repository unit restored for viewing in MS-DIAL. Answered with 409.

    The restore put copies of the run's containers beside the raw data and a link to its library copy in the
    output (project_restore), and its undo takes back exactly what it recorded: a Console would write beside
    them, and its finalisation would take the link for its own copy.
    """

    def __init__(self, manifest_text: str, restore_id: str, detail: str) -> None:
        super().__init__(manifest_text, "", detail)
        self.restore_id = restore_id

    def payload(self) -> dict[str, Any]:
        return {**super().payload(), "code": "viewing_restore_active", "restore_id": self.restore_id}


def _refuse_restored_unit(manifest_text: str) -> None:
    """Raise UnitRestoredError while a viewing restore stands on the unit; a manifest that cannot be read is left
    to the checks that read it."""
    try:
        manifest = read_manifest(Path(manifest_text).expanduser())
    except (OSError, ValueError):
        return
    restores = [item for item in manifest.get("finalisation_holds") or []
                if isinstance(item, dict) and item.get("step") == "viewing_restore"]
    if restores:
        raise _restored_unit_error(manifest_text, str(restores[0].get("restore_id") or ""))


def _restored_unit_error(manifest_text: str, restore_id: str) -> UnitRestoredError:
    return UnitRestoredError(
        manifest_text,
        restore_id,
        f"This repository unit is restored for viewing in MS-DIAL (restore {restore_id or 'unrecorded'}). No "
        "Console starts on it until msdial_undo_project_restore takes the restore back.",
    )


class RepositoryDownloadCancelled(Exception):
    """Raised from a repository download's progress callback once its job is cancelled.

    Its text is the reason the unit's lease records as download_failed, so the lease says "cancelled".
    """

    def __init__(self) -> None:
        super().__init__("cancelled")


def _register_process_locked(
    job_id: str,
    kind: str,
    timeout_seconds: float | None = None,
    idle_timeout_seconds: float | None = None,
) -> dict[str, Any]:
    """Make a job cancellable from the moment it exists, queued or not. The caller holds JOBS_LOCK."""
    entry = {
        "kind": kind,
        "cancel": threading.Event(),
        "timeout_seconds": timeout_seconds,
        "idle_timeout_seconds": idle_timeout_seconds,
        "pid": None,
    }
    PROCESSES[job_id] = entry
    return entry


def _console_watch_request(body: dict[str, Any]) -> dict[str, float]:
    """The Console time limits a run request asked for; none unless given, as before they existed."""
    watch = {
        key: console_watch_seconds(body.get(key), key)
        for key in ("timeout_seconds", "idle_timeout_seconds")
    }
    return {key: value for key, value in watch.items() if value is not None}


def _unit_key(manifest_text: str) -> str:
    try:
        return os.path.normcase(str(Path(manifest_text).expanduser().resolve()))
    except OSError:
        return os.path.normcase(os.path.abspath(manifest_text))


def _live_console_job_locked(key: str, kinds: frozenset[str] = CONSOLE_JOB_KINDS) -> str:
    for job_id, job in JOBS.items():
        if job.get("kind") not in kinds or job.get("status") not in LIVE_JOB_STATUSES:
            continue
        recorded = str((job.get("preparation") or {}).get("repository_run_manifest") or "").strip()
        if recorded and _unit_key(recorded) == key:
            return str(job_id)
    return ""


@contextmanager
def _single_console_per_unit(manifest_text: Any, job_id: str) -> Iterator[None]:
    """Hold one repository unit for one new Console job, or raise UnitBusyError naming the live one.

    WHY. Two Consoles on one unit write the same intermediates beside the same raw files and the same unit
    manifest, and nothing stopped a second from starting. The MCP tool's HTTP call gives up after 120 s
    while the backend carries on, so a caller that retried a start it could not see succeed - the campaign
    runner after a timeout, an agent after an error - started another Console on the unit.

    The unit is held from before the preparation writes anything until the job is registered, and the
    registered job then holds it while it is queued or running. The unit manifest's run attempts are read
    as well, which is what finds a Console this registry does not know: one orphaned by a backend that
    stopped, or one started by another backend. A local analysis names no unit and is not held. A unit restored
    for viewing is refused (UnitRestoredError) until the restore is taken back: read once the unit is held, so
    that a restore either finds this job's hold (project_restore._live_job) or is found by this read, and again
    when the job's Console is about to start (_run_console_for_job).
    """
    text = str(manifest_text or "").strip()
    if not text:
        yield
        return
    key = _unit_key(text)
    with JOBS_LOCK:
        live = CONSOLE_SLOTS.get(key) or _live_console_job_locked(key)
        if live:
            raise UnitBusyError(
                text,
                live,
                f"This repository unit already has a live MS-DIAL job, {live}. Wait for it to finish, or "
                "cancel it, before starting another Console on the same unit.",
            )
        CONSOLE_SLOTS[key] = job_id
    try:
        _refuse_restored_unit(text)
        orphan = live_run_attempt(text, ignore_backend_pid=os.getpid())
        if orphan:
            raise UnitBusyError(
                text,
                str(orphan.get("job_id") or ""),
                f"This repository unit's manifest records run attempt {orphan.get('attempt_id')} of job "
                f"{orphan.get('job_id') or 'unrecorded'}, whose MS-DIAL Console "
                + (
                    f"(process {orphan['console_pid']}) is still running"
                    if orphan.get("console_pid")
                    else "is being started by another backend process"
                )
                + ". No second Console is started on the same unit.",
            )
        yield
    finally:
        with JOBS_LOCK:
            if CONSOLE_SLOTS.get(key) == job_id:
                del CONSOLE_SLOTS[key]


@_flush_terminal_jobs
def _cancel_job(job_id: str, reason: str = "") -> tuple[HTTPStatus, dict[str, Any]]:
    """Ask a run, a diagnostic or a repository download to stop.

    Sets the job's cancel flag: a Console job's watch stops the Console's process tree (exit code -4), and
    a download stops at its next progress report, recording its lease as download_failed with reason
    cancelled. A transfer reports at least once a second while bytes arrive, however slowly, and while a
    resume hashes its .part; one whose bytes have stopped still reports at the idle read timeout and
    through each retry's backoff (RepositoryHttpClient.download), so the cancel is not taken for a network
    error. A job that is still queued stops before it starts anything. A download past its last byte
    is extracting and recording, and completes. The job ends as failed and says it was cancelled
    (stop_reason); this call returns at once and does not wait for that.

    An interrupted Console job whose Console a stopped backend left running (orphaned_console, read when the
    backend started again) has that Console's process tree stopped here, after its id and creation time are read
    again, and the job records the stop.
    """
    now = dt.datetime.now().astimezone().isoformat()
    with JOBS_LOCK:
        job = JOBS.get(job_id)
        orphan = dict(job.get("orphaned_console") or {}) if job is not None else {}
        # One already found gone needs nothing stopped: the job answers as any finished job does.
        orphaned = (
            job is not None and job.get("status") == "interrupted" and bool(orphan.get("pid"))
            and orphan.get("alive") is not False
        )
    if orphaned:
        return _stop_orphaned_console_of(job_id, orphan, reason)
    with JOBS_LOCK:
        job = JOBS.get(job_id)
        if job is None:
            return HTTPStatus.NOT_FOUND, {"error": f"Job not found: {job_id}", "code": "job_not_found"}
        kind = str(job.get("kind") or "")
        status = str(job.get("status") or "")
        if kind not in CANCELLABLE_JOB_KINDS:
            return HTTPStatus.BAD_REQUEST, {
                "error": (
                    f"A {kind or 'job of unknown kind'} job cannot be cancelled; only run, tuning, "
                    "automatic_rt_preview, normalize and repository_download jobs can."
                ),
                "code": "not_cancellable",
                "job_id": job_id,
                "kind": kind,
            }
        entry = PROCESSES.get(job_id)
        if status not in LIVE_JOB_STATUSES or entry is None:
            finished = status not in LIVE_JOB_STATUSES
            return HTTPStatus.OK, {
                "job_id": job_id,
                "kind": kind,
                "status": status,
                "cancel_requested": False,
                "reason": "finished" if finished else "console_finished",
                "detail": (
                    f"The job is already {status}; there is nothing to stop."
                    if finished
                    else "The MS-DIAL Console has already exited. The job is checking and recording its "
                    "outputs, which is not interrupted."
                ),
            }
        already = entry["cancel"].is_set()
        entry["cancel"].set()
        if not already:
            job["cancel_requested_at"] = now
            if reason:
                job["cancel_reason"] = reason
            job.setdefault("logs", []).append(
                "Cancellation requested" + (f": {reason}" if reason else "") + "."
            )
            job["updated_at"] = now
            _persist_jobs_locked()
        return HTTPStatus.OK, {
            "job_id": job_id,
            "kind": kind,
            "status": status,
            "cancel_requested": True,
            "already_requested": already,
            "console_pid": entry.get("pid"),
        }


def _job_lipid_rt_check(job: dict[str, Any] | None, run_directory: str = "") -> dict[str, Any] | None:
    """What a run's job recorded of the lipid RT check: its finalisation's record, or the Console's summary line.

    The finalisation (run_finalisation.finalise_console_run) records the Console's summary line from the job's
    Console output, for every run; a job finalised before it did is read for the line itself. Only a production
    run's job, and only for its own run directory: a report written for another directory takes nothing from it.
    """
    if not job or str(job.get("kind") or "run") != "run":
        return None
    own = str((job.get("preparation") or {}).get("run_directory") or "").strip()
    if not own or not _same_path(own, run_directory):
        return None
    finalisation = job.get("console_run_finalisation") if isinstance(job.get("console_run_finalisation"), dict) else {}
    record = finalisation.get("lipid_rt_check") if isinstance(finalisation.get("lipid_rt_check"), dict) else None
    if record is not None and str(record.get("summary") or "").strip():
        return record
    from .lipid_rt_check import console_summary

    said = console_summary(job.get("logs") or [])
    if said["summary"]:
        return {**(record or {}), **said}
    return record


def _stop_orphaned_console_of(job_id: str, orphan: dict[str, Any], reason: str) -> tuple[HTTPStatus, dict[str, Any]]:
    """Stop the Console an interrupted job's stopped backend left running, and record it on the job."""
    stopped = stop_orphaned_console(orphan.get("pid"), orphan.get("process_created_at"))
    now = dt.datetime.now().astimezone().isoformat()
    with JOBS_LOCK:
        job = JOBS.get(job_id)
        if job is not None:
            previous = dict(job.get("orphaned_console") or {})
            job["orphaned_console"] = {
                **previous,
                # Not stopped because it could not be read: what was recorded stands.
                "alive": {"stopped": False, "already_exited": False, "still_running": True}.get(
                    stopped["result"], previous.get("alive")
                ),
                "stop": stopped,
                "checked_at": now,
            }
            if reason:
                job["cancel_reason"] = reason
            job["cancel_requested_at"] = now
            job.setdefault("logs", []).append(
                f"Cancellation requested{': ' + reason if reason else ''}. The MS-DIAL Console the stopped backend "
                f"left running (process {orphan.get('pid')}): {stopped['result'].replace('_', ' ')}."
            )
            job["updated_at"] = now
            _persist_jobs_locked()
        status = str((job or {}).get("status") or "interrupted")
        kind = str((job or {}).get("kind") or "")
    return HTTPStatus.OK, {
        "job_id": job_id,
        "kind": kind,
        "status": status,
        "cancel_requested": stopped["result"] in {"stopped", "still_running"},
        "reason": "orphaned_console",
        "orphaned_console_stop": stopped,
        "detail": {
            "stopped": "The MS-DIAL Console this job's stopped backend left running was stopped.",
            "already_exited": "The MS-DIAL Console this job's stopped backend left running has already exited.",
            "still_running": "The MS-DIAL Console this job's stopped backend left running did not stop.",
            "not_stopped": "The MS-DIAL Console this job's stopped backend left running was not stopped: "
            + str(stopped.get("reason") or ""),
        }[stopped["result"]],
    }


def _console_temp_for(job_id: str, preparation: dict[str, Any]) -> tuple[Path | None, str]:
    """A repository unit's Console TEMP, <workspace root>/_tmp/<job id>, or None and why not.

    A laboratory run names no unit, and its Console keeps the TEMP its user has, as before.
    """
    manifest_text = str(preparation.get("repository_run_manifest") or "").strip()
    if not manifest_text:
        return None, ""
    return console_temp_directory(Path(manifest_text), job_id)


def _settle_console_temp(
    job_id: str, preparation: dict[str, Any], directory: Path | None, why: str, log: Callable[[str], None]
) -> dict[str, Any] | None:
    """What the Console left in its TEMP, settled once it has ended, and logged. Never raises.

    A library copy MS-DIAL wrote there and did not move into place goes to the library-copy store, or is held
    from sharing in the unit manifest; everything else is removed. No log line names an absolute path.
    """
    manifest_text = str(preparation.get("repository_run_manifest") or "").strip()
    if not manifest_text:
        return None
    if directory is None:
        log(f"WARNING: no workspace root could be located for this unit ({why}), so the Console kept its "
            "temporary files in the system TEMP directory.")
        return {"redirected": False, "reason": why}
    label = f"{CONSOLE_TEMP_DIRECTORY_NAME}/{directory.name}"
    run_directory = Path(str(preparation.get("run_directory") or "."))
    try:
        settled = settle_console_temp(
            directory,
            manifest_path=manifest_text,
            job_id=job_id,
            libraries=lambda: _sharing_context(preparation)[0].identities(),
            settings=annotation_settings(run_directory, str(preparation.get("method_file") or "") or None),
        )
    except Exception as error:  # a record of temporary files is not worth the run
        log(f"WARNING: the Console's temporary files in {label} could not be settled: {describe_error(error)}")
        return {"redirected": True, "directory": label, "errors": [describe_error(error)]}
    for item in settled["library_copies"]:
        log(f"A loaded-library copy MS-DIAL left in {label} went to the library-copy store: {item['outcome']} as "
            f"object {item['object_id']}.")
    # Every copy the store took is named in the unit manifest (library_copy_records, action console_temp), and
    # every one it could not take is held there, in one write: no copy of the loaded libraries this settlement
    # found is in the store or left in _tmp with nothing in its unit saying so. It runs once, as the Console call
    # returns: a backend that stops while the Console runs, or a Console that outlives its stop and writes on,
    # leaves what is in _tmp/<job id> unsettled, and nothing settles it later (a known limitation).
    record_error = record_console_temp(
        manifest_text, job_id, settled["library_copies"], settled["held"], settled["errors"],
        "MS-DIAL left a copy of every loaded library in the Console's temporary directory, and the "
        "library-copy store could not take it",
    )[1]
    if record_error:
        log(f"WARNING: what became of the loaded-library copies MS-DIAL left in {label} could not be recorded in the "
            f"unit manifest ({record_error}); the library-copy store's claims name the ones it took.")
    if settled["held"]:
        log(f"WARNING: {len(settled['held'])} loaded-library copy(ies) MS-DIAL left in {label} could not be "
            "stored, and they are held from sharing: " + "; ".join(settled["errors"][:3]))
    if settled["removed_files"]:
        log(f"Console temporary files: {settled['removed_files']} file(s) ({settled['removed_bytes']} bytes) were "
            f"left in {label} and removed.")
    failed = [item for item in settled["errors"] if not any(item.startswith(Path(path).name + ":")
                                                         for path in settled["held"])]
    if failed:
        log(f"WARNING: {len(failed)} Console temporary file(s) could not be removed from {label} (the first is "
            f"{failed[0]})")
    return {"redirected": True, **settled, "held": [Path(path).name for path in settled["held"]]}


def _run_console_for_job(
    job_id: str, kind: str, preparation: dict[str, Any], log: Callable[[str], None]
) -> int:
    """Run one job's Console under its watch, with the unit's run attempt recorded on either side.

    The attempt is opened in the unit manifest before the Console starts, given the Console's process id
    as soon as it has one, and closed with the exit code and the reason when it returns; a local analysis
    names no manifest and records nothing. The job holds the Console's process id and deadline while it
    runs, and a cancel reaches the Console through the job's flag. A repository unit's Console keeps its
    temporary files in <workspace root>/_tmp/<job id>, settled once it has ended (console_temp in the
    outcome and in the attempt).
    """
    with JOBS_LOCK:
        entry = PROCESSES.get(job_id) or _register_process_locked(job_id, kind)
    manifest_text = str(preparation.get("repository_run_manifest") or "").strip()
    if manifest_text:
        # Again, now that the job is registered: a restore recorded while it was being prepared stops it before
        # its Console starts, and a restore recorded from now on finds the job registered and refuses.
        try:
            _refuse_restored_unit(manifest_text)
        except UnitRestoredError:
            with JOBS_LOCK:
                PROCESSES.pop(job_id, None)
            raise
    temp_directory, temp_why = _console_temp_for(job_id, preparation)
    attempt = None
    if manifest_text:
        try:
            # The restore's hold is read once more in the write that opens the attempt, under the manifest's writer
            # lock: a restore made in another backend after the read above is found here, and one made after this
            # write finds the attempt open and refuses.
            attempt = record_run_start(
                Path(manifest_text),
                job_id,
                kind,
                output_directory=str(preparation.get("run_directory") or ""),
                console=preparation.get("software_provenance") or {},
                command=preparation.get("command"),
                timeout_seconds=entry["timeout_seconds"],
                idle_timeout_seconds=entry["idle_timeout_seconds"],
                data_types=preparation.get("data_types") or {},
                ms2_deconvolution_amplitude_cutoff=preparation.get("ms2_deconvolution_amplitude_cutoff") or {},
                refuse_viewing_restore=True,
            )
        except ViewingRestoreStands as error:
            with JOBS_LOCK:
                PROCESSES.pop(job_id, None)
            raise _restored_unit_error(manifest_text, error.restore_id) from error
        if not attempt.get("recorded"):
            log(
                "WARNING: this run attempt could not be recorded in the unit manifest: "
                + str(attempt.get("error"))
            )
    outcome: dict[str, Any] = {}

    def started(pid: int) -> None:
        # Records only, none of them worth the run: run_console stops a Console whose on_start raises.
        created = process_created_at(pid)
        with JOBS_LOCK:
            entry["pid"] = pid
            job = JOBS.get(job_id)
            if job is not None:
                job["console_process"] = {
                    "pid": pid,
                    "process_created_at": created,
                    "started_at": outcome.get("started_at"),
                    "deadline_at": outcome.get("deadline_at"),
                }
                job["updated_at"] = dt.datetime.now().astimezone().isoformat()
                try:
                    _persist_jobs_locked()
                except OSError:
                    pass
        if attempt and attempt.get("recorded"):
            record_run_process(Path(manifest_text), attempt["attempt_id"], pid, created)

    try:
        exit_code = run_console(
            preparation,
            log,
            timeout_seconds=entry["timeout_seconds"],
            idle_timeout_seconds=entry["idle_timeout_seconds"],
            cancel_event=entry["cancel"],
            on_start=started,
            outcome=outcome,
            temp_directory=temp_directory,
        )
    except BaseException as error:
        settled = _settle_console_temp(job_id, preparation, temp_directory, temp_why, log)
        if settled is not None:
            outcome["console_temp"] = settled
        if manifest_text:
            record_run_end(
                Path(manifest_text),
                attempt,
                None,
                "error" if outcome.get("pid") else "start_failed",
                # A Console still running at the error was stopped by run_console; the stop says how.
                {
                    "error": f"{type(error).__name__}: {error}",
                    **({"stop": outcome["stop"]} if "stop" in outcome else {}),
                    **({"console_temp": outcome["console_temp"]} if "console_temp" in outcome else {}),
                },
            )
        raise
    else:
        settled = _settle_console_temp(job_id, preparation, temp_directory, temp_why, log)
        if settled is not None:
            outcome["console_temp"] = settled
    finally:
        with JOBS_LOCK:
            PROCESSES.pop(job_id, None)
            job = JOBS.get(job_id)
            if job is not None and outcome:
                job["console_outcome"] = dict(outcome)
                if outcome.get("reason") not in (None, "exited"):
                    job["stop_reason"] = outcome["reason"]
    if manifest_text:
        stop = {
            key: outcome[key]
            for key in ("stop", "process_exit_code", "idle_seconds", "still_running", "output_left_open",
                        "console_temp")
            if key in outcome
        }
        record_run_end(
            Path(manifest_text),
            attempt,
            exit_code,
            str(outcome.get("reason") or "exited"),
            {"elapsed_seconds": outcome.get("elapsed_seconds"), **stop} if outcome else None,
        )
    return exit_code


def _local_ipv4_addresses() -> list[str]:
    addresses: set[str] = set()
    try:
        host_name = socket.gethostname()
        for info in socket.getaddrinfo(host_name, None, socket.AF_INET):
            address = info[4][0]
            if not address.startswith("127."):
                addresses.add(address)
    except OSError:
        pass
    try:
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        probe.connect(("8.8.8.8", 80))
        address = probe.getsockname()[0]
        if not address.startswith("127."):
            addresses.add(address)
        probe.close()
    except OSError:
        pass
    return sorted(addresses)


def _default_console_path() -> str:
    return str(discover_console_paths().get("selected_path", ""))


def _application_config() -> dict[str, Any]:
    saved = load_user_settings()
    default_queries = str(saved.get("queries_path", "")).strip() or str(
        RESOURCES / "LbmQueries.txt"
    )
    default_template = str(saved.get("template_path", "")).strip() or str(
        RESOURCES / "msdial_console_param4lipidomics.txt"
    )
    default_console = str(saved.get("console_path", "")).strip() or _default_console_path()
    lipid_queries = read_lipid_queries(default_queries)
    peak_picking = {"minimum_peak_height": 300, "mass_slice_width": 0.1}
    try:
        loaded = load_parameter_template(default_template, default_queries)
        peak_picking = {
            "minimum_peak_height": loaded["workflow"]["minimum_peak_height"],
            "mass_slice_width": loaded["workflow"]["mass_slice_width"],
        }
        if loaded["workflow"].get("target_omics", "").casefold() == "lipidomics":
            for item in lipid_queries:
                item["selected"] = True
    except (OSError, ValueError):
        for item in lipid_queries:
            item["selected"] = True
    console_discovery = discover_console_paths()
    return {
        "default_console": default_console,
        "catalog_database_path": os.environ.get("MSDIAL_REPOSITORY_CATALOG") or saved.get("catalog_database_path", ""),
        "default_queries": default_queries,
        "default_template": default_template,
        "default_peak_picking": peak_picking,
        "default_gcms_template": str(RESOURCES / "gcms_console_param_kovats.txt"),
        "settings_file": str(settings_path()),
        "settings_loaded": bool(saved),
        "library_directory": str(library_directory()),
        "library_catalog": catalog_status(),
        "console_discovery": console_discovery,
        "console_source_root": str(saved.get("console_source_root", "")),
        "lipid_queries": lipid_queries,
    }


def _diagnose_console_failure(logs: list[str], fallback: str) -> str:
    # A Console the watch stopped - timed out, gone quiet, or cancelled - failed because it was stopped,
    # whatever else its log holds; what the log suggests beyond that is added, not substituted.
    stopped = next(
        (str(line) for line in reversed(logs) if str(line).startswith(CONSOLE_WATCHDOG_PREFIX)), ""
    )
    if stopped:
        remainder = [line for line in logs if not str(line).startswith(CONSOLE_WATCHDOG_PREFIX)]
        underlying = _diagnose_console_failure(remainder, "")
        sentence = stopped[len(CONSOLE_WATCHDOG_PREFIX):]
        sentence = sentence[:1].upper() + sentence[1:]
        return sentence + (f" The log also suggests: {underlying}" if underlying else "")
    text = "\n".join(logs).lower()
    if "basedataaccess" in text:
        return (
            "Agilent reader could not load BaseDataAccess.dll. Check the MS-DIAL Console "
            "package and its lib/Agilent deployment before checking the VC++ runtime."
        )
    if "rdam_dll" in text or "loading spectral information" in text and "fileloadexception" in text:
        return (
            "The ABF/Reifycs reader dependency could not be loaded. Use the official "
            "MS-DIAL Console package with its lib/Reifycs folder intact, or select a "
            "Console path whose vendor-reader dependencies match this data type."
        )
    vc_runtime_markers = ("msvcp120", "msvcr120", "vcruntime", "0xc000007b")
    if any(marker in text for marker in vc_runtime_markers):
        return (
            "Agilent vendor reader could not load its native runtime. Install Microsoft "
            "Visual C++ 2013 Redistributable Package x64, then retry."
        )
    if "file not found:" in text:
        return (
            "MS-DIAL could not find an input path. Folder-type .raw/.d data require a "
            "Console build containing the vendor-directory CSV parser fix."
        )
    if "required 'scan' file missing" in text or "required 'scan' file is missing" in text:
        return (
            "The SCIEX reader could not find the WIFF.SCAN adjacent to the processed WIFF. "
            "Use Add original files, Add original folder, or Add path so MS-DIAL reads "
            "the WIFF from its original directory."
        )
    reason = console_refusal_reason(logs)
    if not reason:
        return fallback
    if not fallback:
        return reason
    return f"{_signed_exit_code(fallback)} The Console said: {reason}"


# Lines the MS-DIAL Console prints when it refuses or abandons a run, most specific first. A Console that
# exits -1 reports only its exit code (4294967295 as an unsigned status), and the reason is in its log.
_CONSOLE_REFUSAL_PATTERNS = (
    re.compile(r"^Automatic (?:alignment )?RT correction .*(?:failed|could not|cannot|refused)", re.IGNORECASE),
    re.compile(r"\bthe run is refused\b|\bis refused\b|\brefused rather than\b", re.IGNORECASE),
    re.compile(r"^(?:Error|Unhandled exception|System\.[A-Za-z.]*Exception)\b", re.IGNORECASE),
)


def console_refusal_reason(logs: list[str]) -> str:
    """The last line of a Console log that states why the Console refused or stopped, or ""."""
    lines = [
        str(line).strip() for line in logs
        if str(line).strip() and not str(line).startswith(CONSOLE_WATCHDOG_PREFIX)
        and not str(line).lstrip().startswith("Method file ")
    ]
    for pattern in _CONSOLE_REFUSAL_PATTERNS:
        found = next((line for line in reversed(lines) if pattern.search(line)), "")
        if found:
            return found[:1200]
    return ""


def _signed_exit_code(message: str) -> str:
    """'exited with code 4294967295.' as 'exited with code 4294967295 (-1).', the Console's own -1."""
    match = re.search(r"exited with code (\d+)\.", message)
    if not match or int(match.group(1)) < 2**31:
        return message
    signed = int(match.group(1)) - 2**32
    return message.replace(match.group(0), f"exited with code {match.group(1)} ({signed}).")


def _write_guided_answers(preparation: dict, plan: dict) -> str:
    """Keep the answers that produced this run beside the run.

    workflow-settings.json records the resolved workflow: every parameter, with no
    trace of which of them a person decided and which fell out of a default. That is
    what a reproduction needs and not what a workset needs, so the answers are written
    too, and the next dataset can start from a run that already happened.
    """
    run_directory = str(preparation.get("run_directory", "")).strip()
    if not run_directory:
        return ""
    path = Path(run_directory).expanduser() / "guided-answers.json"
    payload = {
        "schema": "msdial-interactive.guided-answers.v1",
        # The answers name libraries and data by their locations here, so a workset can start from them.
        # That makes this file this machine's: it is never a member of a bundle or a shared report.
        "sharing": "local_only",
        "recorded_at": dt.datetime.now().astimezone().isoformat(),
        "input_path": plan.get("input", {}).get("input_path", ""),
        "workset_id": (plan.get("workset") or {}).get("id", ""),
        "answers": plan.get("answers", {}),
        "workset_suggestion": plan.get("workset_suggestion", {}),
        # A laboratory lipidomics run is bound to the contract it was planned from by content: a contract
        # replaced at the same path afterwards is another contract.
        **({"lab_lipidomics": plan["lab_lipidomics"]} if plan.get("lab_lipidomics") else {}),
        **({"lab_lcms_metabolomics": plan["lab_lcms_metabolomics"]} if plan.get("lab_lcms_metabolomics") else {}),
    }
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2, default=str) + chr(10),
            encoding="utf-8",
        )
    except OSError:
        # Losing the record must not lose the run.
        return ""
    return str(path)


def _read_guided_answers(run_directory: str) -> dict:
    path = Path(run_directory).expanduser() / "guided-answers.json"
    if not path.is_file():
        raise FileNotFoundError(
            f"{path} does not exist, so the answers this run used cannot be recovered. "
            "Pass answers explicitly."
        )
    payload = json.loads(path.read_text(encoding="utf-8-sig"))
    answers = dict(payload.get("answers") or {})
    named = name_automatic_rt_maximum_anchors(answers, saved=True)
    if named is not answers:
        # The answers of an earlier version name no number; the run's own settings have the one it ran with.
        try:
            ran = json.loads((path.parent / "workflow-settings.json").read_text(encoding="utf-8-sig"))
            named.update({key: ran[key] for key in named.keys() - answers.keys() if key in ran})
        except (OSError, ValueError):
            pass
    return named


def _register_download(path: str | Path) -> str:
    token = uuid.uuid4().hex
    DOWNLOADS[token] = Path(path).resolve()
    return f"/api/downloads/{token}"


def _filesystem_roots() -> list[dict[str, str]]:
    if os.name == "nt":
        roots = []
        for code in range(ord("A"), ord("Z") + 1):
            root = f"{chr(code)}:\\"
            if Path(root).exists():
                roots.append({"label": root, "path": root})
        return roots
    return [
        {"label": "Home", "path": str(Path.home())},
        {"label": "/", "path": "/"},
    ]


def _browse_filesystem(path_text: str = "") -> dict[str, Any]:
    roots = _filesystem_roots()
    if path_text:
        current = Path(path_text).expanduser()
    elif os.name == "nt" and roots:
        current = Path(roots[0]["path"])
    else:
        current = Path.home()
    if current.is_file():
        current = current.parent
    current = current.resolve()
    if not current.exists() or not current.is_dir():
        raise FileNotFoundError(f"Directory not found: {current}")

    entries = []
    try:
        children = list(current.iterdir())
    except PermissionError:
        children = []
    for child in sorted(children, key=lambda item: (not item.is_dir(), item.name.lower())):
        try:
            child_is_dir = child.is_dir()
            child_is_file = child.is_file()
        except OSError:
            continue
        suffix = child.suffix.lower()
        is_vendor_folder = child_is_dir and child.name.lower().endswith((".d", ".raw"))
        selectable = is_supported(child)
        entries.append(
            {
                "name": child.name,
                "path": str(child),
                "is_dir": child_is_dir,
                "is_file": child_is_file,
                "is_vendor_folder": is_vendor_folder,
                "is_supported": selectable,
                "suffix": suffix,
                "format": detect_raw_format(child)["format"] if selectable else "",
            }
        )
    parent = current.parent if current.parent != current else None
    return {
        "path": str(current),
        "parent": str(parent) if parent else "",
        "roots": roots,
        "entries": entries,
    }


class Handler(BaseHTTPRequestHandler):
    server_version = f"MSDIALInteractive/{__version__}"

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/api/config":
            bind_host, bind_port = self.server.server_address[:2]
            shared_server = bind_host in ("0.0.0.0", "::") or not str(bind_host).startswith(
                "127."
            )
            lan_urls = [f"http://{address}:{bind_port}" for address in _local_ipv4_addresses()]
            app_config = _application_config()
            self._json(
                {
                    "platform": os.name,
                    "python": os.sys.version.split()[0],
                    "app_version": __version__,
                    "root": str(ROOT),
                    "server": {
                        "bind_host": bind_host,
                        "port": bind_port,
                        "shared_server": shared_server,
                        "lan_urls": lan_urls,
                    },
                    **app_config,
                    "smoothing_methods": [
                        "SimpleMovingAverage",
                        "LinearWeightedMovingAverage",
                        "SavitzkyGolayFilter",
                        "BinomialFilter",
                        "LowessFilter",
                        "LoessFilter",
                        "TimeBasedLinearWeightedMovingAverage",
                    ],
                    "knowledge_cards": {"ja": KB.count("ja"), "en": KB.count("en")},
                    "adducts": {
                        "Positive": read_adducts(
                            RESOURCES / "AdductIonResource_Positive.txt",
                            "Positive",
                        ),
                        "Negative": read_adducts(
                            RESOURCES / "AdductIonResource_Negative.txt",
                            "Negative",
                        ),
                    },
                    "llm_environment": {
                        "azure_configured": bool(
                            os.environ.get("AZURE_OPENAI_ENDPOINT")
                            and os.environ.get("AZURE_OPENAI_API_KEY")
                            and os.environ.get("AZURE_OPENAI_DEPLOYMENT")
                        ),
                    },
                }
            )
            return
        if parsed.path.startswith("/api/jobs/"):
            job_id = parsed.path.rsplit("/", 1)[-1]
            query = urllib.parse.parse_qs(parsed.query)
            with JOBS_LOCK:
                job = JOBS.get(job_id)
                if job and query.get("detail", ["summary"])[0] == "full":
                    response = dict(job)
                else:
                    response = summarize_job(
                        job,
                        log_lines=int(query.get("log_lines", ["50"])[0]),
                    )
            if response is None:
                self._json({"error": "Job not found."}, HTTPStatus.NOT_FOUND)
            else:
                self._json(response)
            return
        if parsed.path == "/api/agent/status":
            query = urllib.parse.parse_qs(parsed.query)
            limit = max(0, min(100, int(query.get("limit", ["5"])[0])))
            include_artifacts = query.get("include_artifacts", ["false"])[0].casefold() in {
                "1", "true", "yes"
            }
            with JOBS_LOCK:
                response = summarize_jobs(
                    dict(JOBS), limit=limit, include_artifacts=include_artifacts
                )
            self._json(response)
            return
        if parsed.path == "/api/agent/worksets":
            self._json({"worksets": [workset_with_maximum_anchors(item) for item in list_worksets()]})
            return
        if parsed.path == "/api/agent/console":
            self._json(discover_console_paths())
            return
        if parsed.path == "/api/agent/handoff":
            query = urllib.parse.parse_qs(parsed.query)
            with JOBS_LOCK:
                job = JOBS.get(query.get("job_id", [""])[0])
            run_directory = query.get("run_directory", [""])[0]
            if job is None and not run_directory:
                self._json(
                    {"error": "Set job_id or run_directory."},
                    HTTPStatus.BAD_REQUEST,
                )
                return
            self._json(
                {
                    "handoff": create_datamining_handoff(
                        job=job,
                        run_directory=run_directory or None,
                    )
                }
            )
            return
        if parsed.path.startswith("/api/downloads/"):
            token = parsed.path.rsplit("/", 1)[-1]
            target = DOWNLOADS.get(token)
            if target is None or not target.is_file():
                self._json({"error": "Download not found."}, HTTPStatus.NOT_FOUND)
            else:
                self._download(target)
            return
        if parsed.path == "/api/method":
            query = urllib.parse.parse_qs(parsed.query)
            self._json(parse_method(query.get("path", [""])[0]))
            return
        self._static(parsed.path)

    @_flush_terminal_jobs
    def do_POST(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        try:
            body = self._read_json()
            if parsed.path.startswith("/api/jobs/") and parsed.path.endswith("/cancel"):
                job_id = parsed.path[len("/api/jobs/"):-len("/cancel")].strip("/")
                status, payload = _cancel_job(job_id, str(body.get("reason") or "").strip())
                self._json(payload, status)
            elif parsed.path == "/api/files/expand":
                self._json(expand_paths_report(body.get("paths", [])))
            elif parsed.path == "/api/settings/paths":
                saved = save_path_settings(body)
                self._json(
                    {
                        "settings": saved,
                        "settings_file": str(settings_path()),
                    }
                )
            elif parsed.path == "/api/settings/store-mode":
                # Whether a lease outside a campaign uses the accession download store; a campaign's always does.
                self._json(
                    {"store_mode": save_download_store_mode(body.get("store_mode")), "settings_file": str(settings_path())}
                )
            elif parsed.path == "/api/agent/console/check":
                self._json(discover_console_paths(body.get("search_roots", [])))
            elif parsed.path == "/api/agent/console/releases":
                self._json(fetch_official_console_releases())
            elif parsed.path == "/api/agent/console/source-status":
                self._json(fetch_and_compare_source(body.get("source_root", "")))
            elif parsed.path == "/api/agent/console/set":
                path = Path(str(body.get("console_path", ""))).expanduser().resolve()
                if not path.is_file() or path.name.casefold() not in {
                    "msdialcui.exe", "msdialcui.dll"
                }:
                    raise ValueError(
                        "console_path must identify an existing MSDIALCUI.exe or MSDIALCUI.dll."
                    )
                inspected = inspect_console_path(path, "saved setting")
                source_root = str((inspected.get("git") or {}).get("source_root", ""))
                saved = save_path_settings(
                    {
                        "console_path": str(path),
                        "console_source_kind": inspected.get("source_kind", "custom"),
                        "console_source_root": source_root,
                    }
                )
                self._json({**inspected, "console_path": saved["console_path"], "settings_file": str(settings_path())})
            elif parsed.path == "/api/agent/console/build":
                plan = prepare_local_console_build(
                    body.get("source_root", ""),
                    body.get("framework", "net48"),
                    body.get("configuration", "Release"),
                )
                if not bool(body.get("confirmed")):
                    self._json({"confirmation_required": True, "plan": plan})
                else:
                    job_id = uuid.uuid4().hex
                    with JOBS_LOCK:
                        JOBS[job_id] = {
                            "id": job_id,
                            "status": "queued",
                            "kind": "console_build",
                            "logs": [],
                            "preparation": plan,
                            "exit_code": None,
                            "result": None,
                            "created_at": dt.datetime.now().astimezone().isoformat(),
                        }
                        _persist_jobs_locked()
                    threading.Thread(
                        target=_run_console_build_job,
                        args=(job_id, plan, bool(body.get("select_after_build", True))),
                        daemon=True,
                    ).start()
                    self._json({"job_id": job_id, "plan": plan})
            elif parsed.path == "/api/templates/load":
                self._json(
                    load_parameter_template(
                        body.get("path", ""),
                        body.get("queries_path", "") or None,
                    )
                )
            elif parsed.path == "/api/automatic-rt/review":
                job_id = str(body.get("job_id") or "").strip()
                directory = str(body.get("run_directory") or "").strip()
                if job_id:
                    with JOBS_LOCK:
                        job = JOBS.get(job_id)
                    # A production run's audit, or an anchor preview's (MsdialWorkbench#845).
                    if job and job.get("kind") not in {"run", AUTOMATIC_RT_PREVIEW_JOB_KIND}:
                        raise ValueError(
                            "Select a completed analysis job or anchor preview, or provide an output directory."
                        )
                    if job and job.get("status") != "completed":
                        raise ValueError("The selected job has not completed.")
                    if job:
                        job_directory = (job.get("preparation") or {}).get("run_directory", "")
                        _refuse_other_directory(job_id, job_directory, directory)
                        directory = job_directory
                if not directory:
                    raise ValueError("Select a run or enter its output directory to review RT correction.")
                self._json(read_automatic_rt_review(directory))
            elif parsed.path == "/api/automatic-rt/approve":
                self._json(_approve_automatic_rt_anchors_request(body))
            elif parsed.path == "/api/automatic-rt/anchors/load":
                path = str(body.get("path") or "").strip()
                self._json(
                    {
                        "path": str(Path(path).expanduser().resolve()) if path else "",
                        "rows": read_anchor_library(path),
                    }
                )
            elif parsed.path == "/api/automatic-rt/anchors/save":
                output_root = str(body.get("output_root") or "").strip()
                if not output_root:
                    raise ValueError("Set Output root before saving the edited anchor library.")
                source = str(body.get("source_path") or "").strip()
                rows = list(body.get("rows") or [])
                # Claimed exclusively, so two saves in one second never write one file.
                target, _ = create_timestamped_library(
                    output_root, Path(source).stem if source else "automatic_rt_anchors", rows
                )
                self._json({"path": str(target), "rows": read_anchor_library(target)})
            elif parsed.path == "/api/automatic-rt/preview":
                self._json(_start_automatic_rt_preview(body.get("workflow", body)))
            elif parsed.path == "/api/agent/automatic-rt/preview":
                # This endpoint writes the preview switch itself (prepare_automatic_rt_preview); an answer that
                # asks for a preview is what it does, and is not passed on to the plan, which refuses it.
                preview_answers = dict(body.get("answers") or {})
                preview_answers.pop(AUTOMATIC_RT_CORRECTION_PREVIEW_ONLY, None)
                plan = build_guided_plan(
                    body.get("input_path", ""),
                    preview_answers,
                    body.get("workset_id", ""),
                )
                workflow = plan.get("workflow")
                missing = []
                if not workflow or not plan.get("ready_to_prepare"):
                    pending = [str(item) for item in plan.get("blockers") or []] + [
                        f"answer {item.get('id')}" for item in plan.get("remaining_questions") or []
                        if item.get("required", True)
                    ]
                    missing.append(
                        "a complete guided plan (its method is the one previewed)"
                        + (": " + "; ".join(item.rstrip(".") for item in pending) if pending else "")
                    )
                elif str(workflow.get("project_type") or "lcms").lower() != "lcms":
                    missing.append("an LC-MS project")
                elif not workflow.get("execute_automatic_rt_correction"):
                    missing.append("execute_automatic_rt_correction=true in the answers")
                if missing:
                    self._json(
                        {
                            "started": False,
                            "plan": plan,
                            "error": "The anchor preview is refused; it needs " + " and ".join(missing) + ".",
                        },
                        HTTPStatus.BAD_REQUEST,
                    )
                    return
                watch = _console_watch_request(body)
                # The preview starts the Console on the raw files, so it is boundary 4's as a run is.
                authorized = _campaign_crossing(
                    workflow, body.get("campaign_authorization_path"), 4, "automatic_rt_preview"
                )
                if body.get("confirmed") is not True and authorized is None:
                    self._json(
                        {
                            "started": False,
                            "confirmation_required": True,
                            "plan": plan,
                            "message": (
                                "The anchor preview runs MS-DIAL on every file (peak picking and anchor "
                                "selection, no alignment) in a directory of its own. Call again with "
                                "confirmed=true."
                            ),
                        }
                    )
                    return
                started = _start_automatic_rt_preview(workflow, watch=watch, authorized=authorized)
                self._json({**started, "plan": plan})
            elif parsed.path == "/api/automatic-rt/eic":
                self._json(extract_anchor_eic(
                    body.get("run_directory", ""),
                    str(body.get("file_id", "")),
                    str(body.get("anchor_id", "")),
                    float(body.get("tolerance", 0.01)),
                ))
            elif parsed.path == "/api/libraries/download":
                catalog_id = str(body.get("catalog_id", "")).strip()
                if not catalog_id:
                    raise ValueError("Select a library to download.")
                job_id = uuid.uuid4().hex
                with JOBS_LOCK:
                    JOBS[job_id] = {
                        "id": job_id,
                        "status": "queued",
                        "kind": "library_download",
                        "catalog_id": catalog_id,
                        "progress": 0,
                        "received": 0,
                        "total": 0,
                        "logs": [],
                        "result": None,
                        "created_at": dt.datetime.now().astimezone().isoformat(),
                    }
                    _persist_jobs_locked()
                threading.Thread(
                    target=_run_library_download_job,
                    args=(job_id, catalog_id),
                    daemon=True,
                ).start()
                self._json({"job_id": job_id})
            elif parsed.path == "/api/files/import-csv":
                self._json(read_analysis_csv(body.get("path", "")))
            elif parsed.path == "/api/repository/metadata/inspect":
                repository = str(body.get("repository", "")).strip().casefold()
                accession = str(body.get("accession", "")).strip().upper()
                aliases = {
                    "workbench": "metabolomics_workbench",
                    "metabolomicsworkbench": "metabolomics_workbench",
                    "metabolomics_workbench": "metabolomics_workbench",
                    "metabolights": "metabolights",
                    "mb-post": "mb_post",
                    "mbpost": "mb_post",
                    "mb_post": "mb_post",
                    "metabobank": "metabobank",
                    "mtbks": "metabobank",
                }
                adapter_name = aliases.get(repository, repository)
                if adapter_name not in ADAPTERS:
                    raise ValueError("Select Metabolomics Workbench, MetaboLights, MB-POST, or MetaboBank.")
                if not accession:
                    raise ValueError("Enter a repository accession.")
                adapter = ADAPTERS[adapter_name]()
                inspector = getattr(adapter, "inspect_metadata", adapter.inspect)
                repository_label = {
                    "metabolomics_workbench": "Metabolomics Workbench",
                    "metabolights": "MetaboLights",
                    "mb_post": "MB-POST",
                    "metabobank": "MetaboBank",
                }[adapter_name]
                try:
                    project = inspector(accession)
                except ValueError as error:
                    raise ValueError(f"Catalog metadata unavailable: {error}") from error
                except Exception as error:
                    raise RuntimeError(
                        f"Could not retrieve {accession} metadata from {repository_label}. "
                        "This operation reads the configured schema-4 Catalog, read-only; "
                        f"no LLM/API key or text-classification fallback is used. Details: {error}"
                    ) from error
                self._json({"project": project.as_dict(), "workspace": metadata_workspace(project.as_dict())})
            elif parsed.path == "/api/repository/download":
                project = project_from_dict(body.get("project", {}))
                workspace_root = Path(str(body.get("workspace_root", "")).strip()).expanduser()
                if not str(body.get("workspace_root", "")).strip():
                    raise ValueError("Set a repository workspace root before downloading raw data.")
                maximum_gb = float(body.get("maximum_gb", 20) or 20)
                if maximum_gb <= 0:
                    raise ValueError("Maximum download size must be greater than zero.")
                maximum_bytes = int(maximum_gb * 1000**3)
                required_download_bytes = resolve_required_download_bytes(
                    project.download_scope.get("bundle_bytes"),
                    project.total_download_bytes,
                )["required_download_bytes"]
                if required_download_bytes > maximum_bytes:
                    raise ValueError(
                        f"Required repository bundle is {required_download_bytes} bytes; "
                        f"the configured limit is {maximum_bytes} bytes."
                    )
                retention = str(body.get("raw_retention_policy") or "keep").strip()
                # Checked again here although the MCP tool already checked it: this is the process that
                # writes the manifest the crossing is recorded in. The size limit above still applies. It is
                # checked before the project is judged because only a campaign unit's mzXML is converted
                # (EligibilityPolicy.convert_mzxml); without an approval nothing is checked and nothing
                # changes.
                crossing = authorize(
                    body.get("campaign_authorization_path"),
                    project.analysis_unit_id,
                    1,
                    entry_point="repository_download",
                    raw_retention_policy=retention,
                )
                evaluated = evaluate_eligibility(
                    project,
                    EligibilityPolicy(
                        max_download_bytes=maximum_bytes,
                        max_samples=max(project.sample_count or 1, 1),
                        require_known_size=False,
                        require_untargeted=True,
                        convert_mzxml=crossing is not None,
                    ),
                )
                allow_preflight = bool(body.get("allow_preflight"))
                if not evaluated.eligible and not (
                    allow_preflight and evaluated.selection_status == "raw_metadata_required"
                ):
                    reasons = evaluated.exclusion_reasons or evaluated.review_reasons
                    raise ValueError(
                        "This repository project is not ready for the untargeted LC-MS/MS DDA/DIA campaign: "
                        + "; ".join(reasons or ["review repository metadata first"])
                    )
                from .repository_reanalysis import RAW_RETENTION_POLICIES

                if retention not in RAW_RETENTION_POLICIES:
                    raise ValueError("Unknown repository raw-data retention policy.")
                job_id = uuid.uuid4().hex
                with JOBS_LOCK:
                    JOBS[job_id] = {
                        "id": job_id,
                        "status": "queued",
                        "kind": "repository_download",
                        "logs": [],
                        "result": None,
                        "received": 0,
                        "total": required_download_bytes,
                        "progress": 0,
                        "speed_bps": 0,
                        "eta_seconds": None,
                        "repository": evaluated.repository,
                        "accession": evaluated.accession,
                        "raw_retention_policy": retention,
                        "created_at": dt.datetime.now().astimezone().isoformat(),
                    }
                    if crossing:
                        JOBS[job_id]["campaign_authorization"] = {
                            key: crossing.get(key) for key in ("approval_id", "manifest_digest", "boundary")
                        }
                    _register_process_locked(job_id, "repository_download")
                    _persist_jobs_locked()
                threading.Thread(
                    target=_run_repository_download_job,
                    args=(job_id, evaluated, workspace_root, maximum_bytes, allow_preflight, retention),
                    kwargs={"campaign_authorization": crossing},
                    daemon=True,
                ).start()
                self._json(
                    {"job_id": job_id, **({"campaign_authorization": crossing} if crossing else {})}
                )
            elif parsed.path == "/api/repository/split":
                self._json(_split_repository_download(body))
            elif parsed.path == "/api/repository/metadata/load":
                self._json({"workspace": metadata_workspace_from_file(body.get("path", ""))})
            elif parsed.path == "/api/repository/metadata/project":
                projected = project_class_hierarchy(
                    body.get("workspace", {}),
                    body.get("hierarchy", []),
                    str(body.get("separator", "_")),
                    str(body.get("missing_value", "NA")),
                )
                applied = apply_classes_to_analysis_files(projected, body.get("files", []))
                self._json({"workspace": projected, "application": applied})
            elif parsed.path == "/api/repository/metadata/save":
                self._json(
                    {
                        "files": save_metadata_review(
                            body.get("workspace", {}),
                            body.get("destination", ""),
                            body.get("analysis_files", []),
                        )
                    }
                )
            elif parsed.path == "/api/repository/qa-targets":
                self._json(
                    propose_repository_qa_targets(
                        body.get("workspace", {}),
                        body.get("workflow", {}),
                        body.get("llm", {}),
                    )
                )
            elif parsed.path == "/api/files/browse":
                self._json(_browse_filesystem(body.get("path", "")))
            elif parsed.path == "/api/dialog/files":
                self._json(expand_paths_report(_pick_files()))
            elif parsed.path == "/api/dialog/vendor-directory":
                if body.get("dry_run"):
                    self._json({"ok": True, "endpoint": parsed.path})
                    return
                selected = _pick_directory(
                    "Select a vendor folder (.d/.raw) or a parent folder containing vendor folders"
                )
                report = (
                    expand_paths_report([selected])
                    if selected
                    else {"files": [], "warnings": [], "rejected": []}
                )
                self._json({"path": selected, **report})
            elif parsed.path == "/api/dialog/directory":
                selected = _pick_directory()
                report = (
                    expand_paths_report([selected])
                    if selected
                    else {"files": [], "warnings": [], "rejected": []}
                )
                self._json({"path": selected, **report})
            elif parsed.path == "/api/dialog/mztab-file":
                selected = _pick_mztab_file()
                self._json({"path": selected})
            elif parsed.path == "/api/dialog/qa-file":
                selected = _pick_qa_file()
                self._json({"path": selected})
            elif parsed.path == "/api/dialog/reference-file":
                selected = _pick_reference_file(body.get("kind", "reference"))
                self._json({"path": selected})
            elif parsed.path == "/api/rt-correction/anchors/load":
                path = body.get("path", "")
                self._json({"path": str(Path(path).expanduser().resolve()), "rows": read_rt_correction_anchors(path)})
            elif parsed.path == "/api/rt-correction/anchors/save":
                saved = save_rt_correction_anchors(
                    body.get("workflow", {}), body.get("rows", [])
                )
                self._json({"anchor_file": saved})
            elif parsed.path == "/api/knowledge/search":
                self._json(
                    {
                        "cards": KB.search(
                            body.get("query", ""),
                            body.get("language", "ja"),
                            int(body.get("limit", 6)),
                        )
                    }
                )
            elif parsed.path == "/api/assistant":
                self._json(
                    KB.answer(
                        body.get("query", ""),
                        body.get("language", "ja"),
                        body.get("workflow", {}),
                        body.get("llm", {}),
                    )
                )
            elif parsed.path == "/api/literature/evidence":
                self._json(
                    evaluate_literature_evidence(
                        body.get("workflow", {}),
                        body.get("llm", {}),
                        body.get("language", "ja"),
                    )
                )
            elif parsed.path == "/api/next-question":
                self._json(
                    {
                        "question": next_parameter_question(
                            body.get("workflow", {}),
                            body.get("language", "ja"),
                        )
                    }
                )
            elif parsed.path == "/api/agent/plan":
                self._json(
                    build_guided_plan(
                        body.get("input_path", ""),
                        body.get("answers", {}),
                        body.get("workset_id", ""),
                    )
                )
            elif parsed.path == "/api/agent/worksets/save" and str(
                body.get("lab_lipidomics_contract_path") or ""
            ).strip():
                settings = lab_workset_settings(str(body["lab_lipidomics_contract_path"]))
                saved = save_lab_lipidomics_workset(
                    body.get("name", ""), settings, description=body.get("description", "")
                )
                self._json({"workset": saved, "not_reusable": saved["not_carried"]})
            elif parsed.path == "/api/agent/worksets/save":
                answers = dict(body.get("answers") or {})
                source_run = str(body.get("run_directory", "")).strip()
                if source_run and not answers:
                    answers = _read_guided_answers(source_run)
                # Saved with its number, which the start value of the version that reads it cannot change.
                answers = name_automatic_rt_maximum_anchors(
                    {**answers, "workflow_overrides": body.get("workflow_overrides") or answers.get("workflow_overrides")},
                    saved=False,
                )
                saved = save_workset(
                    body.get("name", ""),
                    answers,
                    description=body.get("description", ""),
                    workflow_overrides=body.get("workflow_overrides", {}),
                )
                self._json(
                    {
                        "workset": saved,
                        "from_run_directory": source_run,
                        # What was deliberately not carried, so the next dataset is not
                        # told it inherited a confirmation it never gave.
                        "not_reusable": describe_workset_candidate(answers)["not_reusable"],
                        "caveats": describe_workset_candidate(answers)["caveats"],
                    }
                )
            elif parsed.path == "/api/agent/prepare":
                plan = build_guided_plan(
                    body.get("input_path", ""),
                    body.get("answers", {}),
                    body.get("workset_id", ""),
                )
                if not plan["ready_to_prepare"]:
                    self._json(
                        {"plan": plan, "error": "The guided analysis plan is not ready."},
                        HTTPStatus.BAD_REQUEST,
                    )
                    return
                messages: list[str] = []
                preparation = prepare_run(plan["workflow"], messages.append)
                _write_guided_answers(preparation, plan)
                self._json(
                    {
                        "plan": plan,
                        "preparation": preparation,
                        "messages": messages,
                        "download_url": _register_download(preparation["bundle"]),
                    }
                )
            elif parsed.path == "/api/agent/run":
                plan = build_guided_plan(
                    body.get("input_path", ""),
                    body.get("answers", {}),
                    body.get("workset_id", ""),
                )
                if not plan["ready_to_prepare"]:
                    self._json(
                        {"plan": plan, "error": "The guided analysis plan is not ready."},
                        HTTPStatus.BAD_REQUEST,
                    )
                    return
                # Time limits for the Console, refused here if they cannot be read; none unless given.
                watch = _console_watch_request(body)
                # Checked before the confirmation: an approval that was offered and does not cover this
                # unit's production run is a refusal even when confirmed=true came with it.
                authorized = _campaign_crossing(
                    plan["workflow"], body.get("campaign_authorization_path"), 4, "agent_run"
                )
                if body.get("confirmed") is not True and authorized is None:
                    self._json(
                        {
                            "started": False,
                            "confirmation_required": True,
                            "plan": plan,
                            "message": "Review the plan, then call again with confirmed=true.",
                        }
                    )
                    return
                gate = evaluate_repository_execution_gate(plan["workflow"], production=True)
                if not gate["allowed"]:
                    self._json(
                        {
                            "started": False,
                            "execution_allowed": False,
                            "repository_gate": gate,
                            "plan": plan,
                            "error": "This repository analysis unit is not cleared to run MS-DIAL.",
                        },
                        HTTPStatus.BAD_REQUEST,
                    )
                    return
                job_id = uuid.uuid4().hex
                # One live Console per repository unit, held before the preparation writes anything; a
                # second request for the unit is answered 409 with the live job's id.
                with _single_console_per_unit(plan["workflow"].get("repository_run_manifest"), job_id):
                    preparation = prepare_run(plan["workflow"])
                    _write_guided_answers(preparation, plan)
                    artifact_baseline = _snapshot_run_artifacts(preparation)
                    if authorized:
                        # Before the job exists: a run whose authority cannot be recorded does not start.
                        record_campaign_authorization(authorized[0], {**authorized[1], "job_id": job_id})
                    with JOBS_LOCK:
                        JOBS[job_id] = {
                            "id": job_id,
                            "status": "queued",
                            "kind": "run",
                            "logs": [],
                            "preparation": preparation,
                            "exit_code": None,
                            "created_at": dt.datetime.now().astimezone().isoformat(),
                            "artifact_baseline": artifact_baseline,
                            "artifacts": {},
                            **({"console_watch": watch} if watch else {}),
                        }
                        _register_process_locked(job_id, "run", **watch)
                        _persist_jobs_locked()
                    threading.Thread(
                        target=_run_job,
                        args=(job_id, preparation),
                        daemon=True,
                    ).start()
                _record_laboratory_run_start(plan, job_id, preparation)
                self._json(
                    {
                        "started": True,
                        "job_id": job_id,
                        "plan": plan,
                        "preparation": preparation,
                        "download_url": _register_download(preparation["bundle"]),
                        **({"console_watch": watch} if watch else {}),
                        **({"campaign_authorization": authorized[1]} if authorized else {}),
                    }
                )
            elif parsed.path == "/api/agent/tuning/run":
                plan = build_guided_plan(
                    body.get("input_path", ""),
                    body.get("answers", {}),
                    body.get("workset_id", ""),
                )
                workflow = plan.get("workflow")
                if not workflow or not plan.get("requires_diagnostic"):
                    raise ValueError(
                        "Complete the guided questions and choose target_peak_count before diagnostic tuning."
                    )
                if plan.get("diagnostic_blockers"):
                    # The diagnostic writes beside input_path's raw files: a plan from a laboratory
                    # contract that names another folder, or overrides what the contract fixes, is
                    # refused here as its production run would be.
                    self._json(
                        {
                            "started": False,
                            "plan": plan,
                            "error": "The diagnostic is refused: " + " ".join(plan["diagnostic_blockers"]),
                        },
                        HTTPStatus.BAD_REQUEST,
                    )
                    return
                watch = _console_watch_request(body)
                # The diagnostic starts the Console, so it is boundary 4's as the production run is.
                authorized = _campaign_crossing(
                    workflow, body.get("campaign_authorization_path"), 4, "peak_count_diagnostic"
                )
                if body.get("confirmed") is not True and authorized is None:
                    self._json(
                        {
                            "started": False,
                            "confirmation_required": True,
                            "plan": plan,
                            "message": "The diagnostic runs MS-DIAL on one file. Call again with confirmed=true.",
                        }
                    )
                    return
                gate = evaluate_repository_execution_gate(workflow)
                if not gate["allowed"]:
                    self._json(
                        {
                            "started": False,
                            "execution_allowed": False,
                            "repository_gate": gate,
                            "error": (
                                "This repository analysis unit is not cleared to run MS-DIAL. The "
                                "diagnostic starts the Console too, so it is held by the same gate."
                            ),
                        },
                        HTTPStatus.BAD_REQUEST,
                    )
                    return
                profile = select_peak_tuning_representative(
                    workflow["files"],
                    str(body.get("representative_file", "")),
                    declared_instrument(workflow.get("repository_run_manifest")),
                )
                representative = profile["file_path"]
                # The job id is minted before the preparation, because the diagnostic's own directory
                # is named after it. The preparer writes an analysis CSV, a method file and a run
                # manifest into whatever directory it is given, and it used to be given the production
                # output directory: a reviewed multi-sample CSV came back holding only this
                # representative, and every later stage was self-consistent about the wrong study.
                job_id = uuid.uuid4().hex
                with _single_console_per_unit(workflow.get("repository_run_manifest"), job_id):
                    diagnostic_root = diagnostic_run_directory(
                        workflow["output_root"],
                        job_id,
                        workspace=_repository_workspace(workflow),
                    )
                    # Only the peaks are read from this diagnostic, so it loads no annotation library
                    # (workflow.DIAGNOSTIC_ANNOTATION_SKIPPED_REASON).
                    preparation = prepare_tuning_run(
                        workflow,
                        representative,
                        diagnostic_root,
                        annotate=False,
                    )
                    preparation["peak_tuning_profile"] = {
                        key: value for key, value in profile.items() if key != "file"
                    }
                    preparation["diagnostic_run_directory"] = str(diagnostic_root)
                    if workflow.get("lab_lipidomics_contract_path"):
                        preparation["lab_lipidomics_contract_path"] = workflow["lab_lipidomics_contract_path"]
                        preparation["lab_lipidomics_polarity"] = workflow.get("ion_mode")
                    if workflow.get(LCMS_CONTRACT_KEY):
                        preparation[LCMS_CONTRACT_KEY] = workflow[LCMS_CONTRACT_KEY]
                        preparation["lab_lcms_metabolomics_polarity"] = workflow.get("ion_mode")
                    if authorized:
                        record_campaign_authorization(authorized[0], {**authorized[1], "job_id": job_id})
                    _write_diagnostic_record(job_id, preparation, "queued")
                    with JOBS_LOCK:
                        JOBS[job_id] = {
                            "id": job_id,
                            "status": "queued",
                            "kind": "tuning",
                            "logs": [],
                            "preparation": preparation,
                            "exit_code": None,
                            "result": None,
                            "created_at": dt.datetime.now().astimezone().isoformat(),
                            **({"console_watch": watch} if watch else {}),
                        }
                        _register_process_locked(job_id, "tuning", **watch)
                        _persist_jobs_locked()
                    threading.Thread(
                        target=_run_tuning_job,
                        args=(job_id, preparation),
                        daemon=True,
                    ).start()
                self._json(
                    {
                        "started": True,
                        "job_id": job_id,
                        "preparation": preparation,
                        **({"console_watch": watch} if watch else {}),
                        **({"campaign_authorization": authorized[1]} if authorized else {}),
                    }
                )
            elif parsed.path == "/api/agent/tuning/estimate":
                job_id = str(body.get("job_id", "")).strip()
                manifest_text = str(body.get("manifest_path") or "").strip()
                with JOBS_LOCK:
                    job = dict(JOBS.get(job_id) or {})
                if job and manifest_text:
                    _require_same_unit(job, manifest_text)
                if not job and manifest_text:
                    # The heights used to live only in the registry, so an evicted diagnostic meant
                    # running the Console again. Its directory says what it measured and where.
                    job = _diagnostic_job_from_manifest(manifest_text, job_id)
                if not job:
                    raise ValueError(f"Diagnostic job not found: {job_id}")
                if job.get("status") != "completed" or not job.get("result"):
                    self._json(
                        {
                            "ready": False,
                            "job_id": job_id,
                            "status": job.get("status", "unknown"),
                        }
                    )
                    return
                target = int(body.get("target_peak_count", 0) or 0)
                # The family is read again with this version's classifier: a diagnostic started before
                # 0.5.28 stored every mzML as QTOF, and re-estimating it from its manifest kept that family.
                preparation_record = job.get("preparation") or {}
                profile = current_peak_tuning_profile(
                    preparation_record.get("peak_tuning_profile") or {},
                    declared_instrument(preparation_record.get("repository_run_manifest")),
                )
                if target > 0:
                    estimate = estimate_peak_height(
                        job["result"].get("heights", []), target
                    )
                else:
                    # The family decides the coarse step (100 QTOF-type, 1,000 FT) and the fine step (10,
                    # 100). A requested step is recorded, never searched in the family step's place.
                    estimate = estimate_peak_height_range(
                        job["result"].get("heights", []),
                        int(body.get("target_peak_count_min", 3000) or 3000),
                        int(body.get("target_peak_count_max", 6000) or 6000),
                        int(body.get("threshold_step", 0) or 0),
                        str(profile.get("instrument_family") or ""),
                    )
                # The contract requires the diagnostic's method, representative sample, count,
                # step and accepted threshold in provenance. Until this, all five lived only in
                # the response and the JOBS registry, which is truncated to a hundred entries, so
                # the measurement behind a threshold was evicted while the run it justified stood.
                recorded = _record_peak_height_diagnostic(
                    job.get("preparation") or {}, estimate, profile, job_id
                )
                self._json(
                    {
                        "ready": True,
                        "job_id": job_id,
                        "representative": profile,
                        "estimate": estimate,
                        "provenance": recorded,
                    }
                )
            elif parsed.path == "/api/lcms-metabolomics/check":
                self._json(lcms_public_check(lcms_check_inputs(body)))
            elif parsed.path == "/api/lcms-metabolomics/write-contract":
                self._json(lcms_write_contract(body))
            elif parsed.path == "/api/lcms-metabolomics/resolve":
                self._json(lcms_resolve_standards(str(body.get("contract_path") or ""), _laboratory_runs(body)))
            elif parsed.path == "/api/lcms-metabolomics/normalize":
                self._json(_laboratory_metabolomics_normalize(body))
            elif parsed.path == "/api/lcms-metabolomics/merge":
                confirmed = body.get("confirmed") is True
                report = lcms_merge(
                    str(body.get("contract_path") or ""),
                    # Absent follows the contract; true or false is applied; anything else is refused.
                    reference_matched_only=body.get("reference_matched_only"),
                    preferred_adducts_only=body.get("preferred_adducts_only"),
                    duplicate_rule=body.get("duplicate_rule") or None,
                    inchikey_match=body.get("inchikey_match") or None,
                    output_folder=str(body.get("output_folder") or "metabolome"),
                    write=confirmed,
                )
                self._json(
                    {
                        "written": confirmed,
                        **({} if confirmed else {
                            "confirmation_required": True,
                            "message": "Show the person the options and the counts, then call again with confirmed=true to write.",
                        }),
                        "report": report,
                    }
                )
            elif parsed.path == "/api/lipidomics/check":
                self._json(lab_public_check(lab_check_inputs(body)))
            elif parsed.path == "/api/lipidomics/check-quant-input":
                self._json(lab_check_quant_input(body))
            elif parsed.path == "/api/lipidomics/quant-input-template":
                self._json(lab_quant_input_template(body))
            elif parsed.path == "/api/lipidomics/write-contract":
                self._json(lab_write_contract(body))
            elif parsed.path == "/api/lipidomics/resolve":
                self._json(lab_resolve_standards(str(body.get("contract_path") or ""), _laboratory_runs(body)))
            elif parsed.path == "/api/lipidomics/normalize":
                self._json(_start_laboratory_normalize(body))
            elif parsed.path == "/api/lipidomics/merge":
                confirmed = body.get("confirmed") is True
                report = lab_merge_lipidome(
                    str(body.get("contract_path") or ""),
                    str(body.get("output_name") or "lipid_metabolome.csv"),
                    write=confirmed,
                    # Absent follows the contract (on, 0.1 min); true or false is applied; anything else
                    # (the text "false", say) is refused rather than read as either.
                    reconcile_polarities=body.get("reconcile_polarities"),
                    reconciliation_rt_tolerance=body.get("reconciliation_rt_tolerance"),
                )
                figures: dict[str, Any] = {}
                if confirmed:
                    # Written only with the lipidome; a preview writes nothing. A failure here is a
                    # warning beside a merge that has already been written.
                    try:
                        figures = {"qa_figures": write_lipidomics_qa_figures(str(body.get("contract_path") or ""), report)}
                    except Exception as error:
                        figures = {"qa_figures": qa_figures_failed("the merged batch", error)}
                self._json(
                    {
                        "written": confirmed,
                        **({} if confirmed else {
                            "confirmation_required": True,
                            "message": (
                                "Show the person the counts, the reconciliation and the warnings, then call again "
                                "with confirmed=true to write."
                            ),
                        }),
                        "report": report,
                        **figures,
                    }
                )
            elif parsed.path == "/api/validate":
                state = body.get("workflow", body)
                self._json(
                    {
                        "issues": validate_workflow(state),
                        "console_version": console_version(state.get("console_path", "")),
                    }
                )
            elif parsed.path == "/api/prepare":
                messages: list[str] = []
                result = prepare_run(body.get("workflow", body), messages.append)
                self._json(
                    {
                        "preparation": result,
                        "messages": messages,
                        "download_url": _register_download(result["bundle"]),
                    }
                )
            elif parsed.path == "/api/mztab/validate":
                job_id = str(body.get("job_id", "")).strip()
                job = None
                if job_id:
                    with JOBS_LOCK:
                        job = JOBS.get(job_id)
                    if job is None:
                        raise ValueError(f"Job not found: {job_id}")
                target = body.get("file_path", "") or body.get("run_directory", "")
                self._json(
                    {
                        "validation": (
                            validate_mztab_files(
                                _job_artifact_paths(job, "mztab"),
                                (job.get("preparation") or {}).get("run_directory", ""),
                            )
                            if job is not None
                            else validate_mztab_outputs(target)
                        ),
                        "job_id": job_id,
                    }
                )
            elif parsed.path == "/api/mztab/list":
                self._json(
                    {
                        "mztab": list_mztab_outputs(
                            body.get("run_directory", "")
                        )
                    }
                )
            elif parsed.path == "/api/mztab/preview":
                job_id = str(body.get("job_id", "")).strip()
                file_path = body.get("file_path", "") or None
                run_directory = body.get("run_directory", "")
                if job_id:
                    with JOBS_LOCK:
                        job = JOBS.get(job_id)
                    if job is None:
                        raise ValueError(f"Job not found: {job_id}")
                    files = _job_artifact_paths(job, "mztab")
                    if not files:
                        raise FileNotFoundError(
                            f"Job {job_id} did not create or update an mzTab-M file."
                        )
                    if file_path:
                        requested = str(Path(file_path).expanduser().resolve()).casefold()
                        owned = {str(Path(path).resolve()).casefold(): path for path in files}
                        if requested not in owned:
                            raise ValueError(
                                f"The requested mzTab-M file was not created or updated by job {job_id}."
                            )
                        file_path = owned[requested]
                    else:
                        file_path = files[0]
                    run_directory = (job.get("preparation") or {}).get("run_directory", "")
                preview = preview_mztab_outputs(run_directory, file_path)
                if job_id:
                    preview["files"] = files
                self._json({"preview": preview, "job_id": job_id})
            elif parsed.path == "/api/qa/list":
                files = find_qa_files(body.get("path", ""))
                self._json(
                    {
                        "files": [str(path) for path in files],
                        "default_file": str(files[0]) if files else "",
                    }
                )
            elif parsed.path == "/api/qa/report":
                job_id = str(body.get("job_id", "")).strip()
                qa_path = str(body.get("file_path", "")).strip()
                job = _scoped_run_job(body)
                if job is not None:
                    job_id = job_id or str(job.get("id") or "")
                    qa_files = _job_artifact_paths(job, "qa")
                    if not qa_files:
                        raise FileNotFoundError(
                            f"Job {job_id} did not create or update an LC-MS QA matrix. "
                            "Enable Height matrix export and set Export folder path before running."
                        )
                    qa_path = qa_files[0]
                elif not qa_path:
                    raise ValueError("Set job_id, manifest_path or an explicit QA file_path.")
                # A job's QA also draws its figures, from the same single read of the matrix.
                figure_reader = QaMatrixReader() if job is not None else None
                qa_report = build_lcms_qa_report_from_file(
                    qa_path,
                    body.get("internal_standards", []),
                    spot_observer=figure_reader.add_qa_spot if figure_reader is not None else None,
                )
                if job is not None:
                    # As its publication report will: a run-order statistic computed against the file
                    # names is withheld here too.
                    qa_report = qa_report_for_run(
                        qa_report, ((job.get("preparation") or {}).get("run_directory", ""))
                    )
                self._json(
                    {
                        "report": qa_report,
                        "job_id": job_id,
                        "qa_file": qa_path,
                        # Drawn after the report, which they never change; named by path, never inlined.
                        "qa_figures": _job_qa_figures(job, qa_path, figure_reader),
                        **_recovered_from(job),
                    }
                )
            elif parsed.path == "/api/publication/report":
                state = body.get("workflow", {})
                job_id = str(body.get("job_id", "")).strip()
                job = _scoped_run_job(body)
                if job is not None:
                    job_id = job_id or str(job.get("id") or "")
                run_directory = str(
                    body.get("run_directory", "")
                    or ((job or {}).get("preparation") or {}).get("run_directory", "")
                ).strip()
                settings_file = Path(run_directory).expanduser() / "workflow-settings.json"
                used_saved_settings = body.get("use_saved_run", True) and settings_file.is_file()
                if used_saved_settings:
                    state = json.loads(settings_file.read_text(encoding="utf-8-sig"))
                additional_provenance = body.get("additional_library_provenance", [])
                if additional_provenance:
                    state["library_provenance"] = [
                        *state.get("library_provenance", []),
                        *additional_provenance,
                    ]
                qa_report = body.get("qa_report")
                qa_path = str(body.get("qa_file_path", "")).strip()
                run_qa = bool(body.get("run_qa", True))
                output_root = run_directory or str(state.get("output_root", "")).strip()
                if not output_root:
                    raise ValueError("Set a run/output directory for the publication report.")
                if run_qa and job is not None:
                    # A job-scoped publication must derive QA from that job's own
                    # matrix, never from a client-supplied report object.
                    qa_report = None
                    qa_files = _job_artifact_paths(job, "qa")
                    if qa_path:
                        requested = str(Path(qa_path).expanduser().resolve()).casefold()
                        owned = {str(Path(path).resolve()).casefold() for path in qa_files}
                        if requested not in owned:
                            raise ValueError(
                                f"The requested QA matrix was not created or updated by job {job_id}."
                            )
                    elif qa_files:
                        qa_path = qa_files[0]
                if run_qa and not qa_report and not qa_path:
                    raise FileNotFoundError(
                        "No QA matrix is associated with this publication request. "
                        "Set run_qa=false to generate Materials and Methods without QA."
                    )
                with_figures = bool(run_qa and job is not None and qa_path)
                # Figures that must be drawn again are fed by the QA report's read of the matrix.
                figure_reader = (
                    QaMatrixReader()
                    if with_figures and not qa_report and not figures_are_current(qa_path, run_directory or None)
                    else None
                )
                if run_qa and not qa_report and qa_path:
                    qa_report = build_lcms_qa_report_from_file(
                        qa_path, body.get("internal_standards", []),
                        spot_observer=figure_reader.add_qa_spot if figure_reader is not None else None,
                    )
                publication_figures: dict[str, Any] = {}
                bundle_figures: list[tuple[Path, str]] = []
                if with_figures:
                    # The bundle carries the QA figures this version draws from this same matrix and
                    # anchor audit; they are drawn now when the ones there are not those.
                    try:
                        figure_result, figure_files = current_run_figures(
                            qa_path, run_directory or None, reader=figure_reader
                        )
                        bundle_figures = [(path, f"qa_figures/{path.name}") for path in figure_files]
                        publication_figures = {"qa_figures": figure_result}
                    except Exception as error:
                        publication_figures = {"qa_figures": qa_figures_failed("this run", error)}
                result = generate_publication_report(
                    state,
                    qa_report,
                    output_root,
                    app_version=str(
                        state.get("msdial_interactive_version")
                        or ("not recorded" if used_saved_settings else __version__)
                    ),
                    console_version=str(
                        state.get("msdial_console_version")
                        or (
                            "not recorded"
                            if used_saved_settings
                            else console_version(state.get("console_path", ""))
                        )
                    ),
                    qa_criteria=body.get("qa_criteria"),
                    supplementary_files=bundle_figures,
                    job_lipid_rt_check=_job_lipid_rt_check(job, run_directory),
                )
                # The retained inventory a raw deletion is judged against was taken before this report
                # existed; it now has to list what was just written.
                unit_manifest = str(
                    ((job or {}).get("preparation") or {}).get("repository_run_manifest") or ""
                )
                retained_refresh = refresh_retained_artifacts(Path(unit_manifest)) if unit_manifest else None
                self._json(
                    {
                        "report": result,
                        "downloads": {
                            "methods": _register_download(result["methods_file"]),
                            "qa_results": _register_download(result["qa_results_file"]),
                            "supplementary_workbook": _register_download(result["supplementary_workbook"]),
                            "supplementary_table": _register_download(result["supplementary_table"]),
                            "audit": _register_download(result["audit_file"]),
                            "bundle": _register_download(result["bundle"]),
                        },
                        "used_saved_settings": used_saved_settings,
                        "settings_file": str(settings_file) if settings_file.is_file() else "",
                        "qa_file": qa_path,
                        "job_id": job_id,
                        "qa_included": bool(qa_report),
                        **publication_figures,
                        **({"retained_artifacts_refresh": retained_refresh} if retained_refresh else {}),
                        **_recovered_from(job),
                    }
                )
            elif parsed.path == "/api/agent/handoff":
                job_id = body.get("job_id", "")
                with JOBS_LOCK:
                    job = JOBS.get(job_id)
                run_directory = body.get("run_directory", "")
                if job is None and not run_directory:
                    self._json(
                        {"error": "Set job_id or run_directory."},
                        HTTPStatus.BAD_REQUEST,
                    )
                    return
                self._json(
                    {
                        "handoff": create_datamining_handoff(
                            job=job,
                            run_directory=run_directory or None,
                        )
                    }
                )
            elif parsed.path == "/api/export-workflow":
                result = prepare_run(body.get("workflow", body))
                self._json(
                    {
                        "preparation": result,
                        "download_url": _register_download(result["bundle"]),
                    }
                )
            elif parsed.path == "/api/run":
                state = body.get("workflow", body)
                gate = evaluate_repository_execution_gate(state, production=True)
                if not gate["allowed"]:
                    self._json(
                        {
                            "started": False,
                            "execution_allowed": False,
                            "repository_gate": gate,
                            "error": "This repository analysis unit is not cleared to run MS-DIAL.",
                        },
                        HTTPStatus.BAD_REQUEST,
                    )
                    return
                # prepare_run carries repository_run_manifest and the retention policy through
                # itself now, so this path no longer copies them back by hand -- and the agent path
                # below no longer has to remember to.
                job_id = uuid.uuid4().hex
                with _single_console_per_unit(state.get("repository_run_manifest"), job_id):
                    preparation = prepare_run(state)
                    artifact_baseline = _snapshot_run_artifacts(preparation)
                    with JOBS_LOCK:
                        JOBS[job_id] = {
                            "id": job_id,
                            "status": "queued",
                            "kind": "run",
                            "logs": [],
                            "preparation": preparation,
                            "exit_code": None,
                            "created_at": dt.datetime.now().astimezone().isoformat(),
                            "artifact_baseline": artifact_baseline,
                            "artifacts": {},
                        }
                        _register_process_locked(job_id, "run")
                        _persist_jobs_locked()
                    threading.Thread(
                        target=_run_job,
                        args=(job_id, preparation),
                        daemon=True,
                    ).start()
                self._json(
                    {
                        "job_id": job_id,
                        "preparation": preparation,
                        "download_url": _register_download(preparation["bundle"]),
                    }
                )
            elif parsed.path == "/api/tuning/run":
                state = body.get("workflow", body)
                gate = evaluate_repository_execution_gate(state)
                if not gate["allowed"]:
                    self._json(
                        {
                            "started": False,
                            "execution_allowed": False,
                            "repository_gate": gate,
                            "error": (
                                "This repository analysis unit is not cleared to run MS-DIAL. The "
                                "diagnostic starts the Console too, so it is held by the same gate."
                            ),
                        },
                        HTTPStatus.BAD_REQUEST,
                    )
                    return
                profile = select_peak_tuning_representative(
                    state.get("files", []),
                    body.get("file_path", ""),
                    declared_instrument(state.get("repository_run_manifest")),
                )
                job_id = uuid.uuid4().hex
                with _single_console_per_unit(state.get("repository_run_manifest"), job_id):
                    diagnostic_root = diagnostic_run_directory(
                        state.get("output_root", ""),
                        job_id,
                        workspace=_repository_workspace(state),
                    )
                    # The GUI panel tunes the MSP score cutoffs from this run's match scores as well as
                    # the peak height from its peaks, so this diagnostic annotates.
                    preparation = prepare_tuning_run(
                        state,
                        profile["file_path"],
                        diagnostic_root,
                        annotate=True,
                    )
                    preparation["peak_tuning_profile"] = {
                        key: value for key, value in profile.items() if key != "file"
                    }
                    preparation["diagnostic_run_directory"] = str(diagnostic_root)
                    _write_diagnostic_record(job_id, preparation, "queued")
                    with JOBS_LOCK:
                        JOBS[job_id] = {
                            "id": job_id,
                            "status": "queued",
                            "kind": "tuning",
                            "logs": [],
                            "preparation": preparation,
                            "exit_code": None,
                            "result": None,
                            "created_at": dt.datetime.now().astimezone().isoformat(),
                        }
                        _register_process_locked(job_id, "tuning")
                        _persist_jobs_locked()
                    threading.Thread(
                        target=_run_tuning_job,
                        args=(job_id, preparation),
                        daemon=True,
                    ).start()
                self._json({"job_id": job_id, "preparation": preparation})
            elif parsed.path == "/api/rt-correction/run":
                state = body.get("workflow", body)
                if str(state.get("repository_run_manifest") or "").strip():
                    # Its Console writes beside the unit's raw files too.
                    _refuse_restored_unit(str(state["repository_run_manifest"]))
                preparation = prepare_rt_correction_run(state)
                job_id = uuid.uuid4().hex
                with JOBS_LOCK:
                    JOBS[job_id] = {
                        "id": job_id,
                        "status": "queued",
                        "kind": "rt_correction",
                        "logs": [],
                        "preparation": preparation,
                        "exit_code": None,
                        "result": None,
                        "created_at": dt.datetime.now().astimezone().isoformat(),
                    }
                    _persist_jobs_locked()
                threading.Thread(
                    target=_run_rt_correction_job,
                    args=(job_id, preparation),
                    daemon=True,
                ).start()
                self._json({"job_id": job_id, "preparation": preparation})
            elif parsed.path == "/api/rt-correction/save":
                state = body.get("workflow", {})
                path = save_rt_correction_selections(state, body.get("rows", []))
                self._json({"selection_file": path})
            else:
                self._json(
                    {
                        "error": f"Unknown endpoint: {parsed.path}",
                        "code": "unknown_endpoint",
                        "requested_path": parsed.path,
                        "app_version": __version__,
                        "hint": (
                            "Refresh the browser. If the control exists in the page, an older "
                            "MS-DIAL Interactive process may still be using this port; stop old "
                            "instances and restart the current app."
                        ),
                    },
                    HTTPStatus.NOT_FOUND,
                )
        except UnitBusyError as error:
            self._json(error.payload(), HTTPStatus.CONFLICT)
        except Exception as error:
            self._json(
                {"error": str(error), "trace": traceback.format_exc()},
                HTTPStatus.BAD_REQUEST,
            )

    def log_message(self, format: str, *args: object) -> None:
        print(f"[http] {self.address_string()} {format % args}", file=sys.stderr)

    def _read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0"))
        if length == 0:
            return {}
        return json.loads(self.rfile.read(length).decode("utf-8"))

    def _json(self, payload: Any, status: HTTPStatus = HTTPStatus.OK) -> None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _download(self, target: Path) -> None:
        data = target.read_bytes()
        self.send_response(HTTPStatus.OK)
        content_type = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        if target.suffix.lower() in {".txt", ".tsv", ".csv", ".json"}:
            content_type += "; charset=utf-8"
        self.send_header("Content-Type", content_type)
        self.send_header(
            "Content-Disposition",
            f'attachment; filename="{target.name}"',
        )
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _static(self, request_path: str) -> None:
        relative = (
            "index.html"
            if request_path in ("", "/", "/rt-correction", "/rt-correction/")
            else request_path.lstrip("/")
        )
        target = (STATIC / relative).resolve()
        if target.parent != STATIC.resolve() or not target.is_file():
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        data = target.read_bytes()
        content_type = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)


@_flush_terminal_jobs
def _run_console_build_job(
    job_id: str, plan: dict[str, Any], select_after_build: bool
) -> None:
    def log(message: str) -> None:
        with JOBS_LOCK:
            JOBS[job_id]["logs"].append(message)
            JOBS[job_id]["logs"] = JOBS[job_id]["logs"][-2000:]
            JOBS[job_id]["updated_at"] = dt.datetime.now().astimezone().isoformat()

    with JOBS_LOCK:
        JOBS[job_id]["status"] = "running"
        JOBS[job_id]["updated_at"] = dt.datetime.now().astimezone().isoformat()
        _persist_jobs_locked()
    try:
        result = build_local_console(plan, log, select_after_build)
        with JOBS_LOCK:
            JOBS[job_id]["result"] = result
            JOBS[job_id]["exit_code"] = 0
            JOBS[job_id]["progress"] = 100
            JOBS[job_id]["status"] = "completed"
            JOBS[job_id]["updated_at"] = dt.datetime.now().astimezone().isoformat()
            _persist_jobs_locked()
    except Exception as error:
        log(traceback.format_exc())
        with JOBS_LOCK:
            JOBS[job_id]["exit_code"] = 1
            JOBS[job_id]["status"] = "failed"
            JOBS[job_id]["error"] = str(error)
            JOBS[job_id]["updated_at"] = dt.datetime.now().astimezone().isoformat()
            _persist_jobs_locked()


@_flush_terminal_jobs
def _run_library_download_job(job_id: str, catalog_id: str) -> None:
    with JOBS_LOCK:
        JOBS[job_id]["status"] = "running"
        JOBS[job_id]["updated_at"] = dt.datetime.now().astimezone().isoformat()
        JOBS[job_id]["logs"].append("Downloading the selected Zenodo library.")
        _persist_jobs_locked()

    def progress(received: int, total: int) -> None:
        with JOBS_LOCK:
            JOBS[job_id]["received"] = received
            JOBS[job_id]["total"] = total
            JOBS[job_id]["progress"] = round(received / total * 100, 1) if total else 0
            progress_value = float(JOBS[job_id]["progress"] or 0)
            if progress_value - float(JOBS[job_id].get("persisted_progress", -5)) >= 5:
                JOBS[job_id]["persisted_progress"] = progress_value
                JOBS[job_id]["updated_at"] = dt.datetime.now().astimezone().isoformat()
                _persist_jobs_locked()

    try:
        result = download_library(catalog_id, progress)
        with JOBS_LOCK:
            JOBS[job_id]["result"] = result
            JOBS[job_id]["progress"] = 100
            JOBS[job_id]["status"] = "completed"
            JOBS[job_id]["logs"].append(
                "Library ready: " + str(result["local_path"])
            )
            JOBS[job_id]["updated_at"] = dt.datetime.now().astimezone().isoformat()
            _persist_jobs_locked()
    except Exception as error:
        with JOBS_LOCK:
            JOBS[job_id]["status"] = "failed"
            JOBS[job_id]["error"] = str(error)
            JOBS[job_id]["logs"].append(traceback.format_exc())
            JOBS[job_id]["updated_at"] = dt.datetime.now().astimezone().isoformat()
            _persist_jobs_locked()


def _lease_header_reader(campaign: bool, log: Any) -> Any:
    """The reader of vendor headers a lease gives the one encoding rule (repository_reanalysis.lease_header_reader),
    from the extractor a preflight of the same unit would run (select_raw_metadata_extractor): in a campaign only a
    verified, pinned one. None where there is none, or a campaign's is refused: the rule then takes a vendor file as
    readable, and the preflight says so where it cannot read one (encoding_fallback_not_taken)."""
    from .raw_metadata_extractor import select_raw_metadata_extractor
    from .repository_reanalysis import lease_header_reader

    try:
        selected = select_raw_metadata_extractor("", campaign=campaign, checkout_parent=ROOT.parent)
        if not selected.get("path"):
            log("No raw-metadata extractor is configured: the encoding rule takes vendor files as readable.")
            return None
        return lease_header_reader(Path(selected["path"]))
    except Exception as error:  # noqa: BLE001 - no reader is a recorded fallback, never a failed lease
        log(f"The raw-metadata extractor is not used by the encoding rule: {error}")
        return None


@_flush_terminal_jobs
def _run_repository_download_job(
    job_id: str,
    project: Any,
    workspace_root: Path,
    maximum_bytes: int,
    allow_preflight: bool,
    retention: str,
    campaign_authorization: dict[str, Any] | None = None,
) -> None:
    def log(message: str) -> None:
        with JOBS_LOCK:
            JOBS[job_id]["logs"].append(message)
            JOBS[job_id]["logs"] = JOBS[job_id]["logs"][-2000:]

    with JOBS_LOCK:
        JOBS[job_id]["status"] = "running"
        JOBS[job_id]["updated_at"] = dt.datetime.now().astimezone().isoformat()
        cancel = (PROCESSES.get(job_id) or _register_process_locked(job_id, "repository_download"))["cancel"]
        _persist_jobs_locked()
    try:
        if cancel.is_set():
            # Cancelled while queued: no lease was written and nothing was fetched.
            raise RepositoryDownloadCancelled()
        log(
            f"Downloading {project.repository} {project.accession} into {workspace_root}."
        )
        log(
            "Raw data will be kept."
            if retention == "keep"
            else "Raw data will be deleted only after a successful run and validated mzTab-M output."
        )
        started = time.monotonic()
        last_persisted = 0.0

        def progress(
            index: int, total_objects: int, name: str, received: int, total_bytes: int
        ) -> None:
            nonlocal last_persisted
            if cancel.is_set():
                # Raised through the lease, which records itself as download_failed with reason
                # "cancelled" and keeps the partial file, so a later download of the unit resumes it.
                raise RepositoryDownloadCancelled()
            elapsed = max(time.monotonic() - started, 1e-6)
            speed = received / elapsed
            percent = received / total_bytes * 100 if total_bytes else 0.0
            eta = (total_bytes - received) / speed if total_bytes and speed > 0 else None
            now = time.monotonic()
            with JOBS_LOCK:
                job = JOBS[job_id]
                job["received"] = received
                job["total"] = total_bytes
                job["progress"] = round(min(100.0, percent), 1)
                job["speed_bps"] = round(speed)
                job["eta_seconds"] = round(eta) if eta is not None else None
                job["current_file"] = name
                job["download_object"] = index
                job["download_objects"] = total_objects
                if now - last_persisted >= 2 or received == total_bytes:
                    last_persisted = now
                    job["updated_at"] = dt.datetime.now().astimezone().isoformat()
                    _persist_jobs_locked()

        def shared_download(event: str, detail: dict[str, Any]) -> None:
            # The accession download store: another lease is fetching or extracting an object this one needs,
            # and this one waits for it rather than fetch it twice. Still live, and still cancellable.
            with JOBS_LOCK:
                job = JOBS[job_id]
                if event == WAITING_FOR_SHARED_DOWNLOAD:
                    job["status"] = WAITING_FOR_SHARED_DOWNLOAD
                    job["waiting_for"] = {
                        key: detail.get(key)
                        for key in ("object", "url", "object_id", "job_id", "pid", "heartbeat_age_seconds", "reason")
                        if key in detail
                    }
                    job["logs"].append(
                        f"Waiting for another download of {detail.get('object') or 'a shared object'} to finish; "
                        "its bytes will be reused, not fetched again."
                    )
                elif job.get("status") == WAITING_FOR_SHARED_DOWNLOAD:
                    job["status"] = "running"
                    job.pop("waiting_for", None)
                job["updated_at"] = dt.datetime.now().astimezone().isoformat()
                _persist_jobs_locked()

        lease = create_download_lease(
            project,
            workspace_root,
            maximum_bytes,
            allow_preflight=allow_preflight,
            progress_callback=progress,
            raw_retention_policy=retention,
            campaign_authorization=(
                {**campaign_authorization, "job_id": job_id} if campaign_authorization else None
            ),
            job_id=job_id,
            store_mode=download_store_mode(),
            shared_download_callback=shared_download,
            header_reader=_lease_header_reader(bool(campaign_authorization), log),
        )
        recognized = expand_paths_report(lease.get("input_candidates", []))
        result = {
            "manifest_path": lease["manifest_path"],
            "workspace": lease["workspace"],
            "raw_directory": lease["raw_directory"],
            "input_directory": lease["input_directory"],
            "output_directory": lease["output_directory"],
            "analysis_input_path": lease["analysis_input_path"],
            "input_candidates": lease["input_candidates"],
            "recognized": recognized,
            "raw_retention_policy": retention,
        }
        cache = lease.get("download_cache")
        if isinstance(cache, dict):
            # Only where the accession download store was used: what it fetched and what it reused.
            result["download_cache"] = {
                key: cache.get(key)
                for key in ("store", "activated_by", "objects_fetched", "cache_hits", "transferred_bytes")
            }
            result["raw_storage"] = (lease.get("raw_storage") or {}).get("materialization")
            log(
                f"Download store: {cache.get('objects_fetched', 0)} object(s) fetched, {cache.get('cache_hits', 0)} "
                f"reused; the unit's raw tree is a {result['raw_storage']} of the store's files."
            )
        log(f"Recognized {len(recognized.get('files', []))} MS-DIAL analysis file(s).")
        with JOBS_LOCK:
            JOBS[job_id]["result"] = result
            JOBS[job_id]["progress"] = 100
            JOBS[job_id]["status"] = "completed"
            JOBS[job_id]["updated_at"] = dt.datetime.now().astimezone().isoformat()
            _persist_jobs_locked()
    except RepositoryDownloadCancelled:
        message = (
            "The repository download was cancelled on request. A lease already started records itself "
            "as download_failed with reason 'cancelled', and its partial file is kept for a resume."
        )
        log(message)
        with JOBS_LOCK:
            JOBS[job_id]["status"] = "failed"
            JOBS[job_id]["stop_reason"] = "cancelled"
            JOBS[job_id]["error"] = message
            JOBS[job_id]["updated_at"] = dt.datetime.now().astimezone().isoformat()
            _persist_jobs_locked()
    except Exception as error:
        log(traceback.format_exc())
        # The record the lease wrote into the unit manifest as it failed (download_failure), verbatim: its stage,
        # error type and, where the lease says so, retryable and disposition. A unit whose declared inputs hold no
        # format MS-DIAL opens is one to exclude (disposition decision "exclude"), never a failure to retry, and
        # the job's poll says so as the manifest does. Absent where the lease wrote none (refused before it began).
        failure = getattr(error, "download_failure", None)
        with JOBS_LOCK:
            JOBS[job_id]["status"] = "failed"
            JOBS[job_id]["error"] = str(error)
            if isinstance(failure, dict):
                JOBS[job_id]["download_failure"] = dict(failure)
            JOBS[job_id]["updated_at"] = dt.datetime.now().astimezone().isoformat()
            _persist_jobs_locked()
    finally:
        with JOBS_LOCK:
            PROCESSES.pop(job_id, None)


def _register_split_part(parent_job: dict[str, Any], part: dict[str, Any]) -> str:
    """Give one part of a split unit a job record the reanalysis tools can address.

    Every tool after the download -- preparing the analysis CSV, the raw-header preflight, the run --
    finds its unit through a completed job's result. A part has no download of its own, so without
    this it could not be reached at all. The record says what it is: kind repository_split_part, the
    parent job it came from, and no bytes received. The part's manifest remains the durable record;
    the registry is truncated to its hundred most recent jobs, so the job id is written into the
    manifest and a later split call re-registers the same id if the record was evicted.
    """
    part_manifest_path = Path(part["manifest_path"])
    part_manifest = read_manifest(part_manifest_path)
    job_id = str(part_manifest.get("job_id") or "").strip() or uuid.uuid4().hex
    now = dt.datetime.now().astimezone().isoformat()
    recognized = expand_paths_report(part_manifest.get("input_candidates", []))
    with JOBS_LOCK:
        if job_id not in JOBS:
            JOBS[job_id] = {
                "id": job_id,
                "status": "completed",
                "kind": "repository_split_part",
                "logs": [
                    (
                        f"Split from repository download job {parent_job.get('id')}"
                        if parent_job.get("id")
                        else "Split from the unit manifest "
                        + str((part_manifest.get("split_from") or {}).get("manifest_path") or "")
                    )
                    + f" by raw-header acquisition mode ({part['acquisition_mode']}). No data were "
                    "downloaded; the part reads the parent's raw files in place."
                ],
                "result": {
                    "manifest_path": str(part_manifest_path),
                    "workspace": part_manifest.get("workspace"),
                    "raw_directory": part_manifest.get("raw_directory"),
                    "input_directory": part_manifest.get("input_directory"),
                    "output_directory": part_manifest.get("output_directory"),
                    "analysis_input_path": part_manifest.get("analysis_input_path"),
                    "input_candidates": part_manifest.get("input_candidates", []),
                    "recognized": recognized,
                    "raw_retention_policy": part_manifest.get("raw_retention_policy"),
                    "split_from_job_id": parent_job.get("id"),
                },
                "received": 0,
                "total": 0,
                "progress": 100,
                "repository": parent_job.get("repository"),
                "accession": parent_job.get("accession"),
                "raw_retention_policy": part_manifest.get("raw_retention_policy") or "keep",
                "created_at": now,
                "updated_at": now,
            }
            _persist_jobs_locked()
    if part_manifest.get("job_id") != job_id:

        def change(current: dict[str, Any]) -> None:
            current["job_id"] = job_id

        update_manifest(part_manifest_path, change)
    return job_id


def _split_repository_download(body: dict[str, Any]) -> dict[str, Any]:
    job_id = str(body.get("download_job_id") or "").strip()
    manifest_text = str(body.get("manifest_path") or "").strip()
    if manifest_text:
        # By manifest, for a unit whose download job the registry has already forgotten. The parent job
        # the parts are registered against is then described from the manifest, and names no job.
        manifest = load_unit_manifest(manifest_text)
        manifest_path = Path(manifest["manifest_path"])
        project = manifest.get("project") or {}
        parent_job = {
            "id": str(manifest.get("job_id") or ""),
            "repository": project.get("repository"),
            "accession": project.get("accession"),
        }
    else:
        with JOBS_LOCK:
            parent_job = copy.deepcopy(JOBS.get(job_id))
        if not parent_job or parent_job.get("kind") != "repository_download":
            raise ValueError(f"Job {job_id} is not a repository download job.")
        if parent_job.get("status") != "completed":
            raise ValueError(f"Repository download job {job_id} is {parent_job.get('status')}.")
        manifest_path = Path(str((parent_job.get("result") or {}).get("manifest_path") or ""))
        if not manifest_path.is_file():
            raise FileNotFoundError(f"Repository run manifest was not found for job {job_id}: {manifest_path}")
        manifest = None
    crossing = None
    if str(body.get("campaign_authorization_path") or "").strip():
        unit, parent_unit = unit_identity(manifest or read_manifest(manifest_path))
        crossing = authorize(
            body.get("campaign_authorization_path"),
            unit,
            "split",
            entry_point="repository_split",
            parent_unit_id=parent_unit,
        )
    # A covering approval stands in for confirmed=true, and is recorded on the parent before anything is
    # written - but only when there is a split to make, so a preview or a refused plan records nothing.
    confirmed = bool(body.get("confirmed")) or crossing is not None
    if crossing:
        plan = split_unit_by_acquisition(manifest_path, confirmed=False)
        if not plan.get("already_split") and not plan.get("blockers"):
            record_campaign_authorization(manifest_path, crossing)
    result = split_unit_by_acquisition(manifest_path, confirmed=confirmed)
    if result.get("written") or result.get("already_split"):
        for part in result.get("parts") or []:
            part["job_id"] = _register_split_part(parent_job, part)
    if crossing:
        result["campaign_authorization"] = crossing
    return result

def _record_repository_run_failure(
    preparation: dict[str, Any],
    reason: str,
    exit_code: int | None,
    logs: list[str],
    *,
    status: str = "run_failed",
) -> None:
    """Put a failed run into the analysis unit's own manifest, if it belongs to one.

    A failure used to live only in the JOBS registry, which is persisted truncated to the hundred
    most recently updated jobs. At the scale this is for, later work evicted the record and the
    unit's workspace looked exactly like a unit nobody had tried -- while the project contract
    requires a failure record for every attempted unit.

    A local laboratory analysis carries no manifest and gets none of this; there is no unit to
    record against.
    """
    manifest_text = str(preparation.get("repository_run_manifest") or "").strip()
    if not manifest_text:
        return
    from .repository_reanalysis import record_run_failure

    record_run_failure(Path(manifest_text), reason, exit_code, list(logs or []), status=status)


def _unvalidated_run_reason(artifacts: dict[str, Any], summary: dict[str, Any]) -> str:
    """Why a run whose Console exited 0 left no validated mzTab-M: it wrote none, or what it wrote failed."""
    if not artifacts.get("mztab"):
        return "MS-DIAL Console exited with code 0 but wrote no mzTab-M, so the run produced no validated output."
    return (
        f"MS-DIAL Console exited with code 0, but {summary.get('failed', 0)} of {summary.get('file_count', 0)} "
        "mzTab-M file(s) it wrote failed validation, so the run produced no validated output."
    )


@_flush_terminal_jobs
def _run_job(job_id: str, preparation: dict[str, Any]) -> None:
    def log(line: str) -> None:
        with JOBS_LOCK:
            JOBS[job_id]["logs"].append(line)
            JOBS[job_id]["logs"] = JOBS[job_id]["logs"][-2000:]

    with JOBS_LOCK:
        JOBS[job_id]["status"] = "running"
        JOBS[job_id]["updated_at"] = dt.datetime.now().astimezone().isoformat()
        _persist_jobs_locked()
    try:
        log("Starting MS-DIAL Console run.")
        log("Command: " + " ".join(preparation["command"]))
        log("Large vendor raw files can take several minutes before the first Console message.")
        exit_code = _run_console_for_job(job_id, "run", preparation, log)
        validation = None
        handoff = None
        repository_retention = None
        with JOBS_LOCK:
            baseline = dict(JOBS[job_id].get("artifact_baseline") or {})
        artifacts = _changed_run_artifacts(preparation, baseline)
        artifact_warnings: list[str] = []
        # The exit code says the Console returned; it does not say the Console produced the study.
        # MS-DIAL exits 0 having skipped an input it could not read -- a corrupt vendor file, a
        # missing vendor dependency -- and expected_analysis_exports was computed for every run and
        # read by nothing, so thirty inputs could become eighteen outputs with no stage anywhere
        # holding the invariant that the published matrix has as many samples as were approved. The
        # tuning job has made exactly this check on its own single expected file all along.
        export_verification = _verify_expected_exports(preparation)
        # Before anything reads the outputs: the mzTab-M loses this machine's locations, and a campaign
        # unit's MS-DIAL containers leave the raw tree and its loaded-library copy goes to the library-copy
        # store. What is validated, inventoried and shared below is what the run keeps.
        with JOBS_LOCK:
            console_lines = list(JOBS[job_id].get("logs") or [])
        finalisation = finalise_console_run(
            job_id, preparation, artifacts, exit_code, export_verification, log, console_lines=console_lines
        )
        # What it could not do is held in the unit manifest; the job says so where a reader looks first.
        artifact_warnings.extend(
            f"Finalisation hold on {hold['step']} (blocks {' and '.join(hold['blocks'])}): {hold['reason']}."
            for hold in finalisation.get("holds") or []
        )
        with JOBS_LOCK:
            JOBS[job_id]["console_run_finalisation"] = finalisation
        if exit_code == 0 and export_verification["missing"]:
            missing = export_verification["missing"]
            raise RuntimeError(
                f"MS-DIAL returned success but produced {export_verification['produced']} of "
                f"{export_verification['expected']} expected analysis exports. Missing: "
                + ", ".join(missing[:5])
                + (f", and {len(missing) - 5} more" if len(missing) > 5 else "")
                + ". A published result from this run would describe more samples than it contains. "
                "Check whether the selected Console build can read every input's raw-data format and "
                "whether its vendor dependencies are installed."
            )
        if exit_code == 0 and preparation.get("qa_matrix_expected") and not artifacts["qa"]:
            warning = (
                "LC-MS QA matrix export was requested, but this job did not create or update "
                "a *.qa.tsv file. Verify that the selected Console contains the "
                "LC-MS QA matrix exporter and that Export folder path is writable."
            )
            artifact_warnings.append(warning)
            log("WARNING: " + warning)
        if exit_code == 0 and ((preparation.get("automatic_rt_correction_anchor_library") or {}).get("approval") or {}).get(
            "matches_library"
        ):
            # A run with an approved anchor library should map onto the preview's reference file, the axis the
            # anchors were reviewed on; a Console before MsdialWorkbench#876 may choose another. Said, not refused.
            reference_check = _approved_reference_check_for_job(preparation, log)
            with JOBS_LOCK:
                JOBS[job_id]["automatic_rt_reference_check"] = reference_check
            if reference_check and reference_check.get("warning"):
                artifact_warnings.append(reference_check["warning"])
                log("WARNING: " + reference_check["warning"])
        if exit_code == 0:
            validation = validate_mztab_files(
                artifacts["mztab"], preparation["run_directory"]
            )
            summary = validation["summary"]
            log(
                "mzTab-M validation: "
                f"{summary['status']} "
                f"({summary['passed']} passed, "
                f"{summary['warnings']} warning, "
                f"{summary['failed']} failed)."
            )
            handoff = create_datamining_handoff(
                preparation=preparation,
                job={
                    "id": job_id,
                    "kind": "run",
                    "status": "completed",
                    "exit_code": exit_code,
                    "preparation": preparation,
                    "mztab_validation": validation,
                    "artifacts": artifacts,
                    "logs": [],
                },
            )
            if handoff.get("handoff_file"):
                log("Data-mining handoff: " + handoff["handoff_file"])
            manifest_text = str(preparation.get("repository_run_manifest") or "").strip()
            retention = str(
                preparation.get("repository_raw_retention_policy") or "keep"
            )
            if manifest_text:
                try:
                    if artifacts["mztab"] and summary.get("failed", 0) == 0:
                        finalized = finalize_download_lease(
                            Path(manifest_text),
                            run={
                                "job_id": job_id,
                                "run_directory": preparation.get("run_directory", ""),
                                "artifacts": artifacts,
                            },
                        )
                        repository_retention = {
                            "policy": retention,
                            "finalization": finalized,
                            "cleanup": None,
                        }
                        if finalized.get("status") == "validation_failed":
                            # This run's own mzTab-M validated, but finalisation validates every mzTab-M in
                            # the output, and another there fails: an earlier attempt's. The unit is not
                            # validated, so the run counts as a failed one, and no deletion is requested.
                            checked = (finalized.get("mztab_validation") or {}).get("summary") or {}
                            failure = (
                                "MS-DIAL Console exited with code 0 and its mzTab-M validated, but "
                                f"{checked.get('failed', 0)} of {checked.get('file_count', 0)} mzTab-M file(s) "
                                "in the output failed validation, so the unit was finalised as validation_failed."
                            )
                            repository_retention["reason"] = failure
                            repository_retention["run_failure_recorded"] = True
                            log("Recorded on the unit as a failed run: " + failure)
                            with JOBS_LOCK:
                                logs = list(JOBS[job_id]["logs"])
                            _record_repository_run_failure(
                                preparation, failure, exit_code, logs, status="validation_failed"
                            )
                        elif retention == "delete_after_validated_output":
                            # The retention policy records a wish, not an approval. Deleting the raw data
                            # is the only irreversible operation in this pipeline, and the confirmation
                            # for it belongs to a person who has seen the retained artifacts, the target
                            # paths and the size that would be freed. A background job supplies none of
                            # those, so it records the request and stops. The server must never generate
                            # confirmed=True on the user's behalf.
                            #
                            # Under a campaign too it only records: the runner is the one trigger of every
                            # deletion, its own cleanup and a split parent's release alike, under the
                            # approval it holds. A hook that deleted as well would race the runner for the
                            # same manifest and the same tree.
                            pending = request_download_cleanup(Path(manifest_text))
                            repository_retention["cleanup"] = pending
                            try:
                                split_parent = record_split_parent_pending(Path(manifest_text))
                            except (OSError, ValueError) as pending_error:
                                # The part's own finalisation stands; only the parent's record is missing.
                                split_parent = None
                                artifact_warnings.append(
                                    f"The split parent's pending raw release could not be recorded: {pending_error}"
                                )
                                log("WARNING: " + artifact_warnings[-1])
                            if split_parent is not None:
                                # A part reads its parent's raw tree, released only once every part has
                                # ended: what is recorded is the parent's plan, on the parent.
                                repository_retention["split_parent"] = {
                                    key: split_parent.get(key)
                                    for key in ("manifest_path", "ready", "kind", "blockers", "deletion_target")
                                }
                                log(
                                    "Validated output retained. This part's raw data are its split parent's; "
                                    "their release was recorded on the parent as pending and NOT performed ("
                                    + ("every part has ended" if split_parent["ready"] else
                                       f"{len(split_parent['blockers'])} blocker(s) remain")
                                    + f"). {split_parent['deletion_file_count']} files, "
                                    f"{split_parent['deletion_bytes'] / 1e9:.2f} GB under "
                                    f"{split_parent['deletion_target']} would be released."
                                )
                            else:
                                log(
                                    "Validated output retained. Raw-data deletion was REQUESTED by the "
                                    "retention policy and NOT performed; it needs a separate confirmation. "
                                    f"{pending['deletion_file_count']} files, "
                                    f"{pending['deletion_bytes'] / 1e9:.2f} GB under "
                                    f"{pending['deletion_target']} would be removed, and "
                                    f"{pending['retained_artifact_count']} artifacts would be retained."
                                )
                        else:
                            log("Validated output retained; downloaded repository raw data were kept.")
                    else:
                        repository_retention = {
                            "policy": retention,
                            "cleanup": None,
                            "reason": "Raw data were kept because this run did not produce a validated mzTab-M output.",
                        }
                        log(repository_retention["reason"])
                        # A Console that exits 0 without a validated mzTab-M has failed, and the unit records
                        # it as it records one that exits non-zero: its run failures are what count its
                        # attempts, and a split part ends after CAMPAIGN_RUN_ATTEMPTS of them. The job itself
                        # stays completed, as it always was.
                        failure = _unvalidated_run_reason(artifacts, summary)
                        repository_retention["run_failure_recorded"] = True
                        log("Recorded on the unit as a failed run: " + failure)
                        with JOBS_LOCK:
                            logs = list(JOBS[job_id]["logs"])
                        _record_repository_run_failure(preparation, failure, exit_code, logs)
                except Exception as retention_error:
                    repository_retention = {
                        "policy": retention,
                        "cleanup": None,
                        "reason": f"Raw data were kept because retention finalization failed: {retention_error}",
                    }
                    artifact_warnings.append(repository_retention["reason"])
                    log("WARNING: " + repository_retention["reason"])
        with JOBS_LOCK:
            JOBS[job_id]["exit_code"] = exit_code
            JOBS[job_id]["mztab_validation"] = validation
            JOBS[job_id]["datamining_handoff"] = handoff
            JOBS[job_id]["artifacts"] = artifacts
            JOBS[job_id]["warnings"] = artifact_warnings
            # Recorded whether or not it held, so a reader can see the produced-versus-expected count
            # rather than inferring it from the absence of a failure.
            JOBS[job_id]["expected_export_verification"] = export_verification
            JOBS[job_id]["repository_retention"] = repository_retention
            JOBS[job_id]["updated_at"] = dt.datetime.now().astimezone().isoformat()
            if exit_code == 0:
                JOBS[job_id]["status"] = "completed"
            else:
                JOBS[job_id]["status"] = "failed"
                JOBS[job_id]["error"] = _diagnose_console_failure(
                    JOBS[job_id]["logs"],
                    f"MS-DIAL Console exited with code {exit_code}.",
                )
                _record_repository_run_failure(
                    preparation, JOBS[job_id]["error"], exit_code, JOBS[job_id]["logs"]
                )
            JOBS[job_id].pop("artifact_baseline", None)
            _persist_jobs_locked()
    except Exception as error:
        with JOBS_LOCK:
            message = _diagnose_console_failure(JOBS[job_id]["logs"], str(error))
        log(traceback.format_exc())
        with JOBS_LOCK:
            JOBS[job_id]["status"] = "failed"
            JOBS[job_id]["error"] = message
            JOBS[job_id]["updated_at"] = dt.datetime.now().astimezone().isoformat()
            if not isinstance(error, UnitRestoredError):
                # A start refused because the unit is restored for viewing is no failed run of it.
                _record_repository_run_failure(preparation, message, None, JOBS[job_id]["logs"])
            JOBS[job_id].pop("artifact_baseline", None)
            _persist_jobs_locked()
    finally:
        if preparation.get("preserve_temporary_input_folder"):
            folder = preparation.get("temporary_input_folder")
            if folder:
                log(
                    "Keeping folder-type input links for the saved MS-DIAL project: "
                    + str(folder)
                )
        else:
            _cleanup_temporary_input_folder(preparation.get("temporary_input_folder"), log)


def _write_diagnostic_record(
    job_id: str, preparation: dict[str, Any], status: str, **details: Any
) -> None:
    """Keep a diagnostic's identity and state in its own directory. Never raises.

    The registry held the only record of which file a diagnostic measured and where its result lies,
    and it forgets jobs. The record is how the estimate is made again from disk; losing it costs that,
    not the diagnostic, so a failure to write it is not a failure of the run.
    """
    directory = str(preparation.get("diagnostic_run_directory") or "").strip()
    if not directory:
        return
    path = Path(directory) / DIAGNOSTIC_JOB_RECORD
    now = dt.datetime.now().astimezone().isoformat()
    try:
        record = read_manifest(path) if path.is_file() else {}
    except (OSError, ValueError):
        record = {}
    record.update(
        {
            "schema": "msdial-peak-count-diagnostic-job.v1",
            "job_id": job_id,
            "status": status,
            "repository_run_manifest": str(preparation.get("repository_run_manifest") or ""),
            "analysis_type": str(preparation.get("analysis_type") or "lcms"),
            "diagnostic_result_file": str(
                record.get("diagnostic_result_file") or preparation.get("diagnostic_result_file") or ""
            ),
            "peak_tuning_profile": dict(preparation.get("peak_tuning_profile") or {}),
            # Whether this diagnostic annotated, and why: a count measured without the libraries is
            # a different run from one measured with them, and only the record can say which.
            **(
                {"annotation": dict(preparation["diagnostic_annotation"])}
                if isinstance(preparation.get("diagnostic_annotation"), dict)
                else {}
            ),
            "updated_at": now,
            **details,
        }
    )
    record.setdefault("requested_at", now)
    try:
        _write_json(path, record)
    except (OSError, ValueError, TypeError):
        pass


@_flush_terminal_jobs
def _run_tuning_job(job_id: str, preparation: dict[str, Any]) -> None:
    def log(line: str) -> None:
        with JOBS_LOCK:
            JOBS[job_id]["logs"].append(line)
            JOBS[job_id]["logs"] = JOBS[job_id]["logs"][-2000:]

    with JOBS_LOCK:
        JOBS[job_id]["status"] = "running"
        JOBS[job_id]["updated_at"] = dt.datetime.now().astimezone().isoformat()
        _persist_jobs_locked()
    try:
        _write_diagnostic_record(job_id, preparation, "running")
        exit_code = _run_console_for_job(job_id, "tuning", preparation, log)
        result = None
        result_file = ""
        if exit_code == 0:
            analysis_type = str(preparation.get("analysis_type", "lcms")).lower()
            diagnostic_result = preparation.get("diagnostic_result_file")
            try:
                if analysis_type == "gcms":
                    result_file = str(diagnostic_result or find_mdscan(preparation["run_directory"]))
                    result = parse_mdscan(result_file)
                else:
                    result_file = str(diagnostic_result or find_mdpeak(preparation["run_directory"]))
                    result = parse_mdpeak(result_file)
            except FileNotFoundError as missing:
                raise RuntimeError(
                    "MS-DIAL finished without generating the expected diagnostic result file. "
                    "Check whether the selected Console build can read this raw-data format and "
                    f"whether vendor dependencies are installed. Missing: {missing}"
                ) from missing
        with JOBS_LOCK:
            JOBS[job_id]["exit_code"] = exit_code
            JOBS[job_id]["result"] = result
            JOBS[job_id]["status"] = "completed" if exit_code == 0 else "failed"
            if exit_code != 0:
                JOBS[job_id]["error"] = _diagnose_console_failure(
                    JOBS[job_id]["logs"],
                    f"MS-DIAL Console exited with code {exit_code}.",
                )
            JOBS[job_id]["updated_at"] = dt.datetime.now().astimezone().isoformat()
            _persist_jobs_locked()
            error_text = str(JOBS[job_id].get("error") or "")
        _write_diagnostic_record(
            job_id,
            preparation,
            "completed" if exit_code == 0 else "failed",
            exit_code=exit_code,
            ended_at=dt.datetime.now().astimezone().isoformat(),
            **({"diagnostic_result_file": result_file} if result_file else {}),
            **({"error": error_text} if error_text else {}),
        )
    except Exception as error:
        with JOBS_LOCK:
            message = _diagnose_console_failure(JOBS[job_id]["logs"], str(error))
        log(traceback.format_exc())
        with JOBS_LOCK:
            JOBS[job_id]["status"] = "failed"
            JOBS[job_id]["error"] = message
            JOBS[job_id]["updated_at"] = dt.datetime.now().astimezone().isoformat()
            _persist_jobs_locked()
        _write_diagnostic_record(
            job_id,
            preparation,
            "failed",
            ended_at=dt.datetime.now().astimezone().isoformat(),
            error=message,
        )
    finally:
        _cleanup_temporary_input_folder(
            preparation.get("diagnostic_input_folder") or preparation.get("temporary_input_folder"),
            log,
        )


def _record_laboratory_run_start(plan: dict[str, Any], job_id: str, preparation: dict[str, Any]) -> None:
    """A laboratory lipidomics or metabolomics production run, in its contract's record. Never stops the run."""
    workflow = plan.get("workflow") or {}
    contract = str(workflow.get("lab_lipidomics_contract_path") or "").strip()
    block, record = "lab_lipidomics", lab_record_event
    if not contract:
        contract = str(workflow.get(LCMS_CONTRACT_KEY) or "").strip()
        block, record = "lab_lcms_metabolomics", lcms_record_event
    if not contract:
        return
    try:
        record(contract, {
            "event": "production_run_started", "polarity": workflow.get("ion_mode"), "job_id": job_id,
            "minimum_peak_height": workflow.get("minimum_peak_height"),
            "deviations": (plan.get(block) or {}).get("deviations", []),
            "method_file": preparation.get("method_file"), "command": preparation.get("command"),
        })
    except OSError:
        pass


def _laboratory_metabolomics_normalize(body: dict[str, Any]) -> dict[str, Any]:
    """Preview, or once confirmed write, one polarity's matrix normalized by its internal standard.

    It runs here, in Python, and starts no Console: MS-DIAL's own normalization averages the standard over
    every file, Blank included.
    """
    job_id = str(body.get("job_id") or "").strip()
    with JOBS_LOCK:
        run = copy.deepcopy(JOBS.get(job_id))
    if run is None:
        raise ValueError(f"Run job {job_id} is not known to this backend.")
    plan = lcms_plan_normalize(
        str(body.get("contract_path") or ""), run, str(body.get("resolution_digest") or ""),
        body.get("accept_searched") or [], body.get("accept_spot") or None,
        accept_gap_filled=body.get("accept_gap_filled") is True,
    )
    shown = lcms_public_normalize_plan(plan)
    if body.get("confirmed") is not True:
        return {
            "written": False,
            "confirmation_required": True,
            "plan": shown,
            "message": "Show the person the normalizing standard, its mean and the injections it leaves raw, then call "
                       "again with confirmed=true.",
        }
    record = lcms_finish_normalize(plan)
    # Figure 04 from the run's Height export, every standard the resolution found; a figure that fails is a
    # warning, never a refusal.
    try:
        # Every standard at the spot it was found at, the normalizing standard at the one taken: the figure is the
        # standards' response across the run, whatever the merge decides of them.
        figure = write_internal_standard_figure(
            plan["polarity"], plan["outputs"]["height_export"], plan["figure_rows"],
            Path(plan["paths"]["normalized"]).parent / QA_FIGURES_FOLDER,
            resolution_rows=plan["resolution"]["standards"],
        )
    except Exception as error:
        figure = qa_figures_failed(f"the {plan['polarity'].lower()} internal standards", error)
    return {"written": True, "plan": shown, "record": record, "qa_figures": figure}


def _laboratory_runs(body: dict[str, Any]) -> dict[str, dict[str, Any] | None]:
    """The runs to resolve, by polarity: each named job, or each output folder when asked to read them.

    A job this backend does not know is refused rather than replaced by its folder, which may hold
    another run's exports.
    """
    runs: dict[str, dict[str, Any] | None] = {}
    for polarity, key in ((LAB_POSITIVE, "pos_job_id"), (LAB_NEGATIVE, "neg_job_id")):
        job_id = str(body.get(key) or "").strip()
        if job_id:
            with JOBS_LOCK:
                job = copy.deepcopy(JOBS.get(job_id))
            if job is None:
                raise ValueError(
                    f"Job {job_id} is not known to this backend. Pass read_output_folders=true without a job id for "
                    "that polarity to read its output folder instead."
                )
            runs[polarity] = job
        elif body.get("read_output_folders") is True:
            runs[polarity] = None
    if not runs:
        raise ValueError("Name pos_job_id and/or neg_job_id, the production runs to resolve.")
    return runs


def _start_laboratory_normalize(body: dict[str, Any]) -> dict[str, Any]:
    """Preview, or once confirmed start, MSDIALCUI normalize for one polarity of a contract."""
    job_id = str(body.get("job_id") or "").strip()
    with JOBS_LOCK:
        run = copy.deepcopy(JOBS.get(job_id))
    if run is None:
        raise ValueError(f"Run job {job_id} is not known to this backend.")
    plan = lab_plan_normalize(
        str(body.get("contract_path") or ""),
        run,
        str(body.get("resolution_digest") or ""),
        body.get("accept_searched") or [],
        body.get("accept_unresolved") or [],
        body.get("accept_spot") or None,
    )
    shown = lab_public_normalize_plan(plan)
    if body.get("confirmed") is not True:
        return {
            "started": False,
            "confirmation_required": True,
            "plan": shown,
            "message": "Show the person the standards table and the exact command, then call again with confirmed=true.",
        }
    with JOBS_LOCK:
        # One normalize per polarity at a time: a second writes the same quant files under the first.
        live = next(
            (
                job_id for job_id, job in JOBS.items()
                if job.get("kind") == "normalize" and job.get("status") in LIVE_JOB_STATUSES
                and (job.get("preparation") or {}).get("lab_lipidomics_contract_path") == plan["contract_path"]
                and (job.get("preparation") or {}).get("lab_lipidomics_polarity") == plan["polarity"]
            ),
            "",
        )
    if live:
        raise ValueError(
            f"Normalize job {live} for the {plan['polarity'].lower()} polarity of this contract is still running; "
            "wait for it or cancel it."
        )
    written = lab_write_normalize_inputs(plan)
    # Figure 04 from the run's Height export and the standards just written for normalize; the
    # resolve step stays read-only, and a figure that fails is a warning, never a refusal.
    try:
        standard_figure = write_internal_standard_figure(
            plan["polarity"], plan["outputs"]["height_export"], plan["rows"],
            Path(plan["paths"]["standards"]).parent / QA_FIGURES_FOLDER,
            resolution_rows=(plan.get("resolution") or {}).get("standards") or [],
        )
    except Exception as error:
        standard_figure = qa_figures_failed(f"the {plan['polarity'].lower()} internal standards", error)
    normalize_id = uuid.uuid4().hex
    preparation = {
        "command": plan["command"],
        "run_directory": plan["paths"]["output_folder"],
        "export_folder_path": plan["paths"]["output_folder"],
        "lab_lipidomics_contract_path": plan["contract_path"],
        "lab_lipidomics_polarity": plan["polarity"],
    }
    with JOBS_LOCK:
        JOBS[normalize_id] = {
            "id": normalize_id,
            "status": "queued",
            "kind": "normalize",
            "logs": [],
            "preparation": preparation,
            "exit_code": None,
            "result": None,
            "created_at": dt.datetime.now().astimezone().isoformat(),
        }
        _register_process_locked(normalize_id, "normalize")
        _persist_jobs_locked()
    threading.Thread(target=_run_normalize_job, args=(normalize_id, plan), daemon=True).start()
    return {"started": True, "job_id": normalize_id, "plan": shown, "inputs_written": written,
            "qa_figures": standard_figure}


@_flush_terminal_jobs
def _run_normalize_job(job_id: str, plan: dict[str, Any]) -> None:
    def log(line: str) -> None:
        with JOBS_LOCK:
            JOBS[job_id]["logs"].append(line)
            JOBS[job_id]["logs"] = JOBS[job_id]["logs"][-2000:]

    with JOBS_LOCK:
        JOBS[job_id]["status"] = "running"
        JOBS[job_id]["updated_at"] = dt.datetime.now().astimezone().isoformat()
        preparation = dict(JOBS[job_id]["preparation"])
        _persist_jobs_locked()
    try:
        exit_code = _run_console_for_job(job_id, "normalize", preparation, log)
        with JOBS_LOCK:
            lines = list(JOBS[job_id]["logs"])
        record = lab_finish_normalize(plan, exit_code, lines)
        verification = record.get("verification") or {}
        result = {
            "record": record["record"],
            "completed": record["completed"],
            "verified": record["verified"],
            "problems": record["problems"],
            "failed_rows": len(verification.get("failed_rows", [])),
            "quantified_rows": verification.get("quantified_rows"),
            "outputs": record.get("outputs", {}),
        }
        with JOBS_LOCK:
            JOBS[job_id]["exit_code"] = exit_code
            JOBS[job_id]["result"] = result
            # Not verified is a failure of the step, as the person must hear; the record still lets the
            # merge set the failed rows aside when normalize itself completed as planned.
            JOBS[job_id]["status"] = "completed" if record["verified"] else "failed"
            if not record["verified"]:
                JOBS[job_id]["error"] = (
                    " ".join(record["problems"])
                    or f"{result['failed_rows']} row(s) failed verification; the merge sets them aside as not quantified."
                )
            JOBS[job_id]["updated_at"] = dt.datetime.now().astimezone().isoformat()
            _persist_jobs_locked()
    except Exception as error:
        log(traceback.format_exc())
        with JOBS_LOCK:
            JOBS[job_id]["status"] = "failed"
            JOBS[job_id]["error"] = str(error)
            JOBS[job_id]["updated_at"] = dt.datetime.now().astimezone().isoformat()
            _persist_jobs_locked()


def _start_automatic_rt_preview(
    workflow: dict[str, Any],
    watch: dict[str, float] | None = None,
    authorized: tuple[Any, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Start an anchor preview job (MsdialWorkbench#845) in a directory of its own.

    The directory is a diagnostic one (diagnostic_paths.diagnostic_run_directory), as the zero-threshold
    diagnostic's is, so the preview never touches the production output root's method file or audit. A
    repository unit is held by the execution gate and runs one Console at a time, as a run does.
    """
    watch = watch or {}
    gate = evaluate_repository_execution_gate(workflow)
    if not gate["allowed"]:
        raise ValueError(
            "This repository analysis unit is not cleared to run MS-DIAL. The anchor preview starts the "
            "Console too, so it is held by the same gate."
        )
    job_id = uuid.uuid4().hex
    with _single_console_per_unit(workflow.get("repository_run_manifest"), job_id):
        preview_root = diagnostic_run_directory(
            workflow.get("output_root", ""),
            job_id,
            workspace=_repository_workspace(workflow),
        )
        preparation = prepare_automatic_rt_preview(workflow, preview_root, job_id)
        preparation["diagnostic_run_directory"] = str(preview_root)
        if authorized:
            record_campaign_authorization(authorized[0], {**authorized[1], "job_id": job_id})
        with JOBS_LOCK:
            JOBS[job_id] = {
                "id": job_id,
                "status": "queued",
                "kind": AUTOMATIC_RT_PREVIEW_JOB_KIND,
                "logs": [],
                "preparation": preparation,
                "exit_code": None,
                "result": None,
                "created_at": dt.datetime.now().astimezone().isoformat(),
                **({"console_watch": watch} if watch else {}),
            }
            _register_process_locked(job_id, AUTOMATIC_RT_PREVIEW_JOB_KIND, **watch)
            _persist_jobs_locked()
        threading.Thread(
            target=_run_automatic_rt_preview_job,
            args=(job_id, preparation),
            daemon=True,
        ).start()
    return {
        "started": True,
        "job_id": job_id,
        "preview_directory": preparation["run_directory"],
        "preparation": preparation,
        **({"console_watch": watch} if watch else {}),
        **({"campaign_authorization": authorized[1]} if authorized else {}),
    }


def _preview_summary(review: dict[str, Any]) -> dict[str, Any]:
    """What a finished preview job reports: its anchors as a person reviews them, and what to look at."""
    anchor_review = review.get("anchor_review") or {}
    return {
        "preview_directory": review.get("run_directory", ""),
        "run": anchor_review.get("run", ""),
        "anchor_mode": anchor_review.get("anchor_mode", ""),
        "anchor_library": anchor_review.get("anchor_library", ""),
        "anchor_library_sha256": anchor_review.get("anchor_library_sha256", ""),
        "reference_file_id": anchor_review.get("reference_file_id"),
        "anchor_count": len(anchor_review.get("anchors") or []),
        "user_anchor_count": anchor_review.get("user_anchor_count", 0),
        "automatic_anchor_count": anchor_review.get("automatic_anchor_count", 0),
        "exclusion_count": anchor_review.get("exclusion_count", 0),
        "model_counts": review.get("model_counts", {}),
        "warnings": review.get("warnings", []),
        "notes": review.get("notes", []),
    }


@_flush_terminal_jobs
def _run_automatic_rt_preview_job(job_id: str, preparation: dict[str, Any]) -> None:
    def log(line: str) -> None:
        with JOBS_LOCK:
            JOBS[job_id]["logs"].append(line)
            JOBS[job_id]["logs"] = JOBS[job_id]["logs"][-2000:]

    with JOBS_LOCK:
        JOBS[job_id]["status"] = "running"
        JOBS[job_id]["updated_at"] = dt.datetime.now().astimezone().isoformat()
        _persist_jobs_locked()
    try:
        exit_code = _run_console_for_job(job_id, AUTOMATIC_RT_PREVIEW_JOB_KIND, preparation, log)
        result = None
        if exit_code == 0:
            review = read_automatic_rt_review(preparation["run_directory"])
            if (review.get("anchor_review") or {}).get("run") != "Preview":
                raise RuntimeError(
                    "The Console finished, but its audit does not say Run = Preview; it did not run as a "
                    "preview. Check that the Console has MsdialWorkbench#845."
                )
            result = _preview_summary(review)
        with JOBS_LOCK:
            JOBS[job_id]["exit_code"] = exit_code
            JOBS[job_id]["result"] = result
            JOBS[job_id]["status"] = "completed" if exit_code == 0 else "failed"
            if exit_code != 0:
                JOBS[job_id]["error"] = _diagnose_console_failure(
                    JOBS[job_id]["logs"],
                    f"MS-DIAL Console exited with code {exit_code}.",
                )
            JOBS[job_id]["updated_at"] = dt.datetime.now().astimezone().isoformat()
            _persist_jobs_locked()
    except Exception as error:
        with JOBS_LOCK:
            message = _diagnose_console_failure(JOBS[job_id]["logs"], str(error))
        log(traceback.format_exc())
        with JOBS_LOCK:
            JOBS[job_id]["status"] = "failed"
            JOBS[job_id]["error"] = message
            JOBS[job_id]["updated_at"] = dt.datetime.now().astimezone().isoformat()
            _persist_jobs_locked()
    finally:
        with JOBS_LOCK:
            ended = dict(JOBS.get(job_id) or {})
        mark_automatic_rt_preview_job(
            preparation["run_directory"],
            str(ended.get("status") or "failed"),
            ended.get("exit_code"),
            str(ended.get("error") or ended.get("stop_reason") or ""),
        )
        _cleanup_temporary_input_folder(preparation.get("temporary_input_folder"), log)


def _approved_reference_check_for_job(preparation: dict[str, Any], log: Callable[[str], None]) -> dict[str, Any] | None:
    """The run's reference file against its approved library's preview (automatic_rt_review.approved_reference_check).

    Read from the run's own audit and workflow-settings.json, as the review page reads them, so the job, the
    review and the report say the same. An audit that cannot be read is logged and checks nothing: the
    correction's own evidence check reports a missing or broken audit.
    """
    try:
        return read_automatic_rt_review(preparation["run_directory"]).get("reference_check")
    except (OSError, ValueError) as error:
        log(f"The RT correction reference file was not compared with the approved preview's: {error}")
        return None


def _approve_automatic_rt_anchors_request(body: dict[str, Any]) -> dict[str, Any]:
    """Write (confirmed true) or show (confirmed false) the anchor library a person approved from a preview.

    The preview is named by its job id or its directory. accepted and rejected are the review keys of
    every anchor the preview shows; confirmed_by names the person who decided. The approval is that
    person's: a call without confirmed=true writes nothing.
    """
    job_id = str(body.get("job_id") or "").strip()
    directory = str(body.get("preview_directory") or body.get("run_directory") or "").strip()
    if job_id:
        with JOBS_LOCK:
            job = JOBS.get(job_id)
        if job is not None:
            if job.get("kind") != AUTOMATIC_RT_PREVIEW_JOB_KIND:
                raise ValueError(f"Job {job_id} is a {job.get('kind')} job, not an anchor preview.")
            if job.get("status") != "completed":
                raise ValueError(f"The anchor preview {job_id} has not completed ({job.get('status')}).")
            job_directory = str((job.get("preparation") or {}).get("run_directory") or "")
            # The person's decisions are about the preview they reviewed: a directory that names another
            # preview than the job is refused, never resolved in the job's favour (CONF-6, CONF-10).
            _refuse_other_directory(job_id, job_directory, directory)
            directory = job_directory or directory
    if not directory:
        raise ValueError("Name the anchor preview: its job_id, or its preview_directory.")
    # Named by directory, the preview's own record says which job it was; while this backend holds that job,
    # it must have completed (a failed or cancelled preview leaves a partial audit marked Run = Preview).
    try:
        recorded_job = str(read_automatic_rt_preview_record(directory).get("job_id") or "").strip()
    except (OSError, ValueError):
        recorded_job = ""
    if recorded_job and job_id and recorded_job != job_id:
        raise ValueError(
            f"The preview directory {directory} is the preview of job {recorded_job}, not of job {job_id}. "
            "Approve the anchors of the preview you reviewed: name it by its own job or directory alone."
        )
    if recorded_job and not job_id:
        with JOBS_LOCK:
            recorded = JOBS.get(recorded_job)
        if recorded is not None and recorded.get("status") != "completed":
            raise ValueError(
                f"The anchor preview {recorded_job} in {directory} has not completed ({recorded.get('status')}); "
                "its audit is a partial one. Run the preview again."
            )
    confirmed = body.get("confirmed") is True
    result = approve_automatic_rt_anchors(
        directory,
        body.get("accepted") or [],
        body.get("rejected") or [],
        str(body.get("confirmed_by") or ""),
        write=confirmed,
        output_root=str(body.get("output_root") or "").strip() or None,
        preview_job_id=recorded_job or job_id,
    )
    if not confirmed:
        result["confirmation_required"] = True
        # The refusal of UserOnly stays in front: the person has to be asked whether to run Hybrid.
        refusal = str(result.get("message") or "").strip()
        result["message"] = (
            (refusal + " " if refusal else "")
            + "Nothing was written. Show these rows to the person who reviewed the anchors; when they approve "
            "them, call again with confirmed=true and confirmed_by naming them."
        )
    return result


def _refuse_other_directory(job_id: str, job_directory: str, directory: str) -> None:
    """Refuse a request whose job and directory name two different runs (CONF-6, CONF-10)."""
    if not directory or not job_directory:
        return

    def key(value: str) -> str:
        return os.path.normcase(str(Path(value).expanduser().resolve()))

    if key(directory) != key(job_directory):
        raise ValueError(
            f"Job {job_id} ran in {job_directory}, not in {directory}. The request names two different runs; "
            "name the one on screen by its own job or directory alone."
        )


@_flush_terminal_jobs
def _run_rt_correction_job(job_id: str, preparation: dict[str, Any]) -> None:
    def log(line: str) -> None:
        with JOBS_LOCK:
            JOBS[job_id]["logs"].append(line)
            JOBS[job_id]["logs"] = JOBS[job_id]["logs"][-2000:]

    with JOBS_LOCK:
        JOBS[job_id]["status"] = "running"
        JOBS[job_id]["updated_at"] = dt.datetime.now().astimezone().isoformat()
        _persist_jobs_locked()
    try:
        log("Starting RT correction EIC audit.")
        log("Command: " + " ".join(preparation["command"]))
        manifest_text = str(preparation.get("repository_run_manifest") or "").strip()
        if manifest_text:
            # Its Console writes beside the unit's raw files too. Read again now that the job is registered: a
            # restore recorded from here on finds it live and refuses.
            _refuse_restored_unit(manifest_text)
        preparation["run_started_ns"] = time.time_ns()
        temp_directory, temp_why = _console_temp_for(job_id, preparation)
        try:
            exit_code = run_console(preparation, log, temp_directory=temp_directory)
        finally:
            settled = _settle_console_temp(job_id, preparation, temp_directory, temp_why, log)
            if settled is not None:
                with JOBS_LOCK:
                    JOBS[job_id]["console_temp"] = settled
        result = parse_rt_correction_result(preparation) if exit_code == 0 else None
        with JOBS_LOCK:
            JOBS[job_id]["exit_code"] = exit_code
            JOBS[job_id]["result"] = result
            JOBS[job_id]["status"] = "completed" if exit_code == 0 else "failed"
            if exit_code != 0:
                JOBS[job_id]["error"] = _diagnose_console_failure(
                    JOBS[job_id]["logs"],
                    f"MS-DIAL Console exited with code {exit_code}.",
                )
            JOBS[job_id]["updated_at"] = dt.datetime.now().astimezone().isoformat()
            _persist_jobs_locked()
    except Exception as error:
        with JOBS_LOCK:
            message = _diagnose_console_failure(JOBS[job_id]["logs"], str(error))
        log(traceback.format_exc())
        with JOBS_LOCK:
            JOBS[job_id]["status"] = "failed"
            JOBS[job_id]["error"] = message
            JOBS[job_id]["updated_at"] = dt.datetime.now().astimezone().isoformat()
            _persist_jobs_locked()


def _cleanup_temporary_input_folder(path: str | None, log: Any) -> None:
    if not path:
        return
    staging = Path(path).resolve()
    base = (ROOT / "work" / "console_inputs").resolve()
    if staging.parent != base or not staging.name.startswith(".msdial_interactive_input_"):
        log(f"Skipped cleanup for unexpected temporary input folder: {staging}")
        return
    try:
        for child in staging.iterdir():
            child.rmdir()
        staging.rmdir()
    except OSError as error:
        log(f"Could not clean up temporary input folder {staging}: {error}")


def _pick_files() -> list[str]:
    try:
        import tkinter as tk
        from tkinter import filedialog

        root = tk.Tk()
        root.withdraw()
        root.attributes("-topmost", True)
        root.update()
        paths = filedialog.askopenfilenames(
            title="Select MS-DIAL analysis files",
            filetypes=[
                ("MS-DIAL raw data", "*.wiff *.wiff2 *.raw *.mzML *.cdf *.abf *.ibf"),
                ("All files", "*.*"),
            ],
        )
        root.destroy()
        return list(paths)
    except Exception:
        return []


def _pick_directory(title: str = "Select directory") -> str:
    try:
        import tkinter as tk
        from tkinter import filedialog

        root = tk.Tk()
        root.withdraw()
        root.attributes("-topmost", True)
        root.update()
        path = filedialog.askdirectory(title=title)
        root.destroy()
        return path
    except Exception:
        return ""


def _pick_mztab_file() -> str:
    try:
        import tkinter as tk
        from tkinter import filedialog

        root = tk.Tk()
        root.withdraw()
        root.attributes("-topmost", True)
        root.update()
        path = filedialog.askopenfilename(
            title="Select mzTab-M output",
            filetypes=[
                ("mzTab-M files", "*.mzTab *.mztab *.mzTabM *.mztabm *.txt"),
                ("All files", "*.*"),
            ],
        )
        root.destroy()
        return path
    except Exception:
        return ""


def _pick_qa_file() -> str:
    try:
        import tkinter as tk
        from tkinter import filedialog

        root = tk.Tk()
        root.withdraw()
        root.attributes("-topmost", True)
        root.update()
        path = filedialog.askopenfilename(
            title="Select MS-DIAL LC-MS quality-assurance matrix",
            filetypes=[
                ("MS-DIAL QA matrix", "*.qa.tsv"),
                ("Tab-separated files", "*.tsv"),
                ("All files", "*.*"),
            ],
        )
        root.destroy()
        return path
    except Exception:
        return ""


def _pick_reference_file(kind: str) -> str:
    try:
        import tkinter as tk
        from tkinter import filedialog

        root = tk.Tk()
        root.withdraw()
        root.attributes("-topmost", True)
        root.update()
        if kind == "rt-selection":
            title = "Select RT correction peak selections"
            filetypes = [("RT correction selection", "*.tsv *.txt"), ("All files", "*.*")]
        elif kind == "analysis-csv":
            title = "Select MS-DIAL analysis metadata CSV"
            filetypes = [("Analysis metadata CSV", "*.csv"), ("All files", "*.*")]
        elif kind == "repository-metadata":
            title = "Select repository metadata or run manifest"
            filetypes = [("Repository metadata JSON", "*.json"), ("All files", "*.*")]
        elif kind == "automatic-rt-anchors":
            title = "Select automatic RT correction anchor library"
            filetypes = [("Anchor library (7-column text)", "*.txt *.tsv"), ("All files", "*.*")]
        else:
            title = "Select RT correction anchor library"
            filetypes = [("MS-DIAL text library", "*.txt *.tsv"), ("All files", "*.*")]
        path = filedialog.askopenfilename(title=title, filetypes=filetypes)
        root.destroy()
        return path
    except Exception:
        return ""


class ExclusiveThreadingHTTPServer(ThreadingHTTPServer):
    """Prevent stale and current local app versions from sharing one port on Windows."""

    allow_reuse_address = False
    allow_reuse_port = False

    def server_bind(self) -> None:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


def _loopback(host: str) -> str:
    """The address a client on this machine reaches a server bound to `host` at, bracketed for a URL."""
    address = "127.0.0.1" if host in ("", "0.0.0.0") else "::1" if host == "::" else host
    return f"[{address}]" if ":" in address else address


def _running_instance(host: str, port: int, timeout: float = 2.0) -> dict[str, Any] | None:
    """What answers on host:port, when it is an MS-DIAL Interactive: its agent status, else None.

    Proxies are bypassed: the question is about this machine's port, and a proxy configured for the
    web would answer for a server that is not there.
    """
    url = f"http://{_loopback(host)}:{port}/api/agent/status?limit=0"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(url, timeout=timeout) as response:
            status = json.load(response)
    except (OSError, ValueError):
        return None
    if isinstance(status, dict) and status.get("service") == "MS-DIAL Interactive":
        return status
    return None


def _port_unavailable(args: argparse.Namespace, start_path: str, error: OSError) -> int | str:
    """The exit for a port this process could not bind: open the instance already there, or explain.

    A second start on a port an MS-DIAL Interactive already serves (most often the one Claude's MCP
    server started) opens that instance in the browser and exits 0, so a double-click shows the app
    instead of a window that closes on an error. It exits 1 when the running instance is another
    version or cannot serve this start (lab mode), and returns the message for any other holder.
    """
    running = _running_instance(args.host, args.port)
    if running is None:
        hint = (
            f" To see which program holds it: Get-NetTCPConnection -LocalPort {args.port} -State Listen."
            if os.name == "nt"
            else ""
        )
        return (
            f"Could not start MS-DIAL Interactive on {args.host}:{args.port}, and no MS-DIAL Interactive "
            "answers there: another program is using this port, or the address is not available. Close it "
            f"or choose another port (--port; the Windows launcher takes -Port).{hint} Details: {error}"
        )
    version = str(running.get("app_version") or "unknown")
    url = f"http://{_loopback(args.host)}:{args.port}{start_path}"
    if args.lab:
        print(
            f"MS-DIAL Interactive {version} already runs on port {args.port} of this PC, so the lab "
            "server cannot start there. Close that instance first, or choose another --port.",
            file=sys.stderr,
        )
        return 1
    print(f"MS-DIAL Interactive {version} is already running: {url}")
    if not args.no_browser:
        webbrowser.open(url)
        print("Opened it in the browser.")
    print(
        "It belongs to the program that started it (for example Claude's MCP server) and stops when that "
        "program stops; this window is not needed for it."
    )
    if version != __version__:
        print(
            f"It is version {version}; this folder holds {__version__}. To use this folder's version, close "
            "the running instance first, then start again.",
            file=sys.stderr,
        )
        return 1
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description="MS-DIAL Interactive local web app")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", default=8765, type=int)
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument(
        "--rt-correction",
        action="store_true",
        help="Open the focused RT correction review workspace.",
    )
    parser.add_argument(
        "--lab",
        action="store_true",
        help="Serve on all network interfaces for lab-internal use.",
    )
    args = parser.parse_args()
    if args.lab:
        args.host = "0.0.0.0"
        args.no_browser = True
    start_path = "/rt-correction" if args.rt_correction else "/"
    try:
        server = ExclusiveThreadingHTTPServer((args.host, args.port), Handler)
    except OSError as error:
        raise SystemExit(_port_unavailable(args, start_path, error)) from error
    url = f"http://{args.host}:{args.port}{start_path}"
    print(f"MS-DIAL Interactive: {url}")
    if args.host in ("0.0.0.0", "::"):
        print("Lab server mode: use only on a trusted lab network.")
        print("Raw-data paths must be visible from this server, not only from a client PC.")
        lan_urls = _local_ipv4_addresses()
        if lan_urls:
            print("Candidate lab URLs:")
            for address in lan_urls:
                print(f"  http://{address}:{args.port}")
    if not args.no_browser:
        threading.Timer(0.5, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
