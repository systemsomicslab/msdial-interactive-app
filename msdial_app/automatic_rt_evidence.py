"""The one rule for whether a run's retained records prove automatic RT correction ran.

The audit viewer and the publication report read the same three Console records: the
method-key record and the two audit TSVs. They used to judge them with separately written
rules, so the viewer could call a run verified while the report refused to describe its
correction. Both now take their verdict from here.
"""

from __future__ import annotations

import csv
import hashlib
import json
import math
from pathlib import Path
from typing import Any, Iterable


SUMMARY = "automatic_alignment_rt_correction_summary.tsv"
ANCHORS = "automatic_alignment_rt_correction_anchors.tsv"
# MsdialWorkbench#845: the anchor library's False rows as a Hybrid run applied them.
EXCLUSIONS = "automatic_alignment_rt_correction_exclusions.tsv"
# MsdialWorkbench#1054: the same audit as a page to read.
REPORT = "automatic_alignment_rt_correction_report.html"
METHOD_KEYS = "method.keys.json"
METHOD = "method.txt"
AUTOMATIC_RT_KEY = "execute automatic rt correction for alignment"
LOCAL_SUPPORT_KEY = "automatic rt correction local support rt window"
OUTLIER_MAD_THRESHOLD_KEY = "automatic rt correction outlier mad threshold"
# The anchor statuses of an anchor the outlier test rejected: MadOutlier against the median of the
# file's anchors (#810, and #826 where an anchor has too few neighbours), LocalOutlier against the
# median of the offsets of the other compounds matched in the file within the local support window
# (#826; co-eluting reference candidates count as one compound, the anchor's own left out).
# OffBothSides (MsdialWorkbench#1064) is an automatic anchor that passed those two and whose shift lies
# outside what the nearest compounds before it and those after it (up to three each) show. The audit names that
# test only where it rejected an anchor ("Outlier test" BothSides), so a run without one does not show
# whether its Console had it.
OUTLIER_STATUSES = ("LocalOutlier", "MadOutlier", "OffBothSides")
# Columns MsdialWorkbench#826 appended after the ones #810 wrote. Every reader here addresses columns
# by name, so a pre-#826 audit, which has none of them, reads as it always did.
LOCAL_SUPPORT_ANCHOR_COLUMNS = (
    "Outlier test",
    "Local support count",
    "Expected offset (min)",
    "Outlier scale (min)",
    "MS1 cycle at anchor (min)",
)
LOCAL_SUPPORT_SUMMARY_COLUMNS = (
    "Estimated scan interval (min)",
    "First used anchor RT (min)",
    "Last used anchor RT (min)",
    "Peaks before first used anchor",
    "Peaks after last used anchor",
)
# What the Console's outlier test was, as the audit shows it (outlier_test_of).
OUTLIER_TEST_LOCAL = "local_support_with_ms1_cycle_floor"
OUTLIER_TEST_RUN_WIDE_FLOORED = "run_wide_with_ms1_cycle_floor"
OUTLIER_TEST_RUN_WIDE_MAD = "run_wide_mad"
OUTLIER_TEST_OFF = "off"

# What each reason means, for a reader who sees the code in a warning.
PROOF_REASON_PHRASES = {
    "retained_evidence_missing": (
        "method.keys.json, method.txt or an audit TSV is missing or unreadable, so the audit "
        "cannot be tied to this run"
    ),
    "method_key_record_not_from_this_method_file": (
        "method.keys.json does not carry the hash of this directory's method.txt, so the "
        "audit may belong to an earlier run"
    ),
    "method_key_not_applied": (
        "the Console did not record the automatic RT correction method key as applied"
    ),
    "method_key_value_discarded_by_console": (
        "the Console discarded the value it was given for {keys} and ran with its default, "
        "so the recorded settings are not the ones the correction used"
    ),
    "method_key_not_recognised_by_console": (
        "the Console did not know {keys}, so it ran without that setting; a Console older than "
        "the setting does not implement it"
    ),
    "audit_older_than_method_key_record": (
        "an audit TSV is older than method.keys.json, so an earlier run wrote it"
    ),
    "retained_evidence_empty": "an audit TSV has no rows",
    "audit_does_not_show_correction": (
        "no non-Blank file other than the reference was corrected from its own detected anchors"
    ),
    "preview_only": (
        "the audit is a preview's (Run = Preview): the Console chose the anchors and stopped before "
        "alignment, so nothing was corrected; it is for reviewing and approving anchors"
    ),
}


def method_key_name(entry: Any) -> str:
    """The key a method-key record entry names.

    The Console records a value it could not use as "<key>: <value>" and a blank or applied
    key as the key alone, spelled as the method file spells it. Its reader ends a key at the
    first ":" or "=", so a key holds neither.
    """
    return str(entry).split(":", 1)[0].strip().casefold()


def discarded_method_keys(record: dict[str, Any]) -> set[str]:
    """Keys the Console read and did not apply: an unusable value, or a blank one.

    It ran with its default for each. A key listed here can also have been applied from
    another line of the same method file.
    """
    return {
        method_key_name(item)
        for item in [*(record.get("unusable") or []), *(record.get("blank") or [])]
    }


def read_method_key_record(root: Path) -> dict[str, Any] | None:
    try:
        record = json.loads((root / METHOD_KEYS).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    return record if isinstance(record, dict) else None


def _method_values(path: Path) -> dict[str, str]:
    """method.txt's values by case-folded key; the last line wins, as the Console keeps the last."""
    try:
        text = path.read_text(encoding="utf-8-sig")
    except OSError:
        return {}
    values: dict[str, str] = {}
    for line in text.splitlines():
        if line.lstrip().startswith("#"):
            continue
        separators = [index for index in (line.find(":"), line.find("=")) if index >= 0]
        if not separators:
            continue
        cut = min(separators)
        values[line[:cut].strip().casefold()] = line[cut + 1:].strip()
    return values


def _finite(text: Any) -> float | None:
    try:
        value = float(str(text).strip())
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


def has_local_support_columns(anchor_rows: list[dict[str, Any]]) -> bool:
    """True for an anchor audit written by a Console with MsdialWorkbench#826.

    A DictReader row carries every header column as a key, a short row's as None.
    """
    return bool(anchor_rows) and all(column in anchor_rows[0] for column in LOCAL_SUPPORT_ANCHOR_COLUMNS)


def outlier_test_of(
    anchor_rows: list[dict[str, Any]], method_values: dict[str, str]
) -> dict[str, Any]:
    """What outlier test the Console ran on the anchors, read from its audit and the method file.

    A Console with MsdialWorkbench#826 writes the anchor columns in LOCAL_SUPPORT_ANCHOR_COLUMNS. Its
    window is the method file's value, or the Console default of 1.5 min where the file has no line;
    a window of 0 leaves the run-wide test only, still floored at the MS1 cycle. Without those
    columns the Console predates #826: it judged every anchor against the median of the file's
    anchors and skipped the test where that MAD was 0, and no window applies. An outlier threshold of
    0 turns the test off in both.
    """
    from .workflow import (
        AUTOMATIC_RT_CORRECTION_CONSOLE_DEFAULT_LOCAL_SUPPORT_RT_WINDOW,
        AUTOMATIC_RT_CORRECTION_DEFAULTS,
    )

    threshold = _finite(method_values.get(OUTLIER_MAD_THRESHOLD_KEY, ""))
    if threshold is None:
        threshold = float(
            AUTOMATIC_RT_CORRECTION_DEFAULTS["automatic_rt_correction_outlier_mad_threshold"]
        )
    local_support = has_local_support_columns(anchor_rows)
    window: float | None = None
    window_source = ""
    if local_support:
        window = _finite(method_values.get(LOCAL_SUPPORT_KEY, ""))
        window_source = "method_file"
        if window is None:
            window = AUTOMATIC_RT_CORRECTION_CONSOLE_DEFAULT_LOCAL_SUPPORT_RT_WINDOW
            window_source = "console_default"
    if not threshold > 0:
        test = OUTLIER_TEST_OFF
    elif not local_support:
        test = OUTLIER_TEST_RUN_WIDE_MAD
    elif window is not None and window > 0:
        test = OUTLIER_TEST_LOCAL
    else:
        test = OUTLIER_TEST_RUN_WIDE_FLOORED
    tests: dict[str, int] = {}
    statuses: dict[str, int] = {}
    for row in anchor_rows:
        judged = str(row.get("Outlier test") or "").strip()
        if judged:
            tests[judged] = tests.get(judged, 0) + 1
        status = str(row.get("Status") or "").strip()
        if status in OUTLIER_STATUSES:
            statuses[status] = statuses.get(status, 0) + 1
    return {
        "outlier_test": test,
        "local_support_columns": local_support,
        "local_support_rt_window": window,
        "local_support_rt_window_source": window_source,
        "outlier_mad_threshold": threshold,
        "outlier_tests": tests,
        "outlier_status_counts": statuses,
    }


def _rows(path: Path) -> list[dict[str, str]]:
    # The Console writes its audit cells unquoted: a quote is part of the cell (an anchor's name).
    with path.open(encoding="utf-8-sig", newline="") as handle:
        return list(csv.DictReader(handle, delimiter="\t", quoting=csv.QUOTE_NONE))


def report_current(root: str | Path) -> bool:
    """Whether the audit's page (REPORT) beside an audit is this run's own, not one an earlier run left.

    The Console writes it after the two tables, and one before MsdialWorkbench#1054 never removes it.
    """
    root = Path(root)
    try:
        written = (root / REPORT).stat().st_mtime
        return all(written >= path.stat().st_mtime for path in (root / SUMMARY, root / ANCHORS, root / METHOD_KEYS)
                   if path.is_file())
    except OSError:
        return False


def exclusions_current(root: str | Path, summary_rows: Iterable[dict[str, str]] | None = None) -> bool:
    """Whether the exclusions file beside an audit is this run's own (MsdialWorkbench#845).

    The Console writes it only in Hybrid mode, and a Console before #845 never removes one an earlier run
    left. It is this run's when the run's summary says Hybrid and the file is not older than the run's
    method-key record; otherwise it is ignored, and the run applied no exclusion.
    """
    root = Path(root)
    path = root / EXCLUSIONS
    if not path.is_file():
        return False
    try:
        rows = list(summary_rows) if summary_rows is not None else _rows(root / SUMMARY)
    except OSError:
        return False
    if "Hybrid" not in {str(row.get("Anchor mode") or "").strip() for row in rows}:
        return False
    keys = root / METHOD_KEYS
    try:
        return not keys.is_file() or path.stat().st_mtime >= keys.stat().st_mtime
    except OSError:
        return False


def unproven() -> dict[str, Any]:
    """The verdict before any record is read: nothing performed, the evidence missing."""
    return {
        "performed": False,
        "method_key_applied": False,
        "reference_file_id": "",
        "reference_file_name": "",
        "files_audited": 0,
        "selected_anchor_count": 0,
        "corrected_file_count": 0,
        # MsdialWorkbench#1051: the Blanks among them, each corrected with its own user anchors.
        "corrected_blank_count": 0,
        "model_sources": {},
        "reason": "retained_evidence_missing",
        "outlier_test": "",
        "local_support_columns": False,
        "local_support_rt_window": None,
        "local_support_rt_window_source": "",
        "outlier_mad_threshold": None,
        "outlier_tests": {},
        "outlier_status_counts": {},
        # MsdialWorkbench#845, read from the audit: the anchor mode, whether the audit is a run's or a
        # preview's, the anchor library by name and SHA-256, and the anchors by source.
        "run_kind": "",
        "anchor_mode": "",
        "anchor_library": "",
        "anchor_library_sha256": "",
        "selected_user_anchor_count": 0,
        "selected_automatic_anchor_count": 0,
        "exclusion_count": 0,
        "excluded_candidate_count": 0,
        "summary_file": SUMMARY,
        "anchors_file": ANCHORS,
        "method_keys_file": METHOD_KEYS,
    }


def automatic_rt_correction_proof(
    root: str | Path,
    summary_rows: Iterable[dict[str, str]] | None = None,
    anchor_rows: Iterable[dict[str, str]] | None = None,
) -> dict[str, Any]:
    """Judge whether the retained records prove that this run's alignment corrected RT.

    A workflow setting records intent. It is not evidence that the selected Console understood
    the key or that alignment produced a correction, so this requires all three independent
    records: the method-key audit and both Console-generated TSV files.

    The three must also belong to this run. The method-key record carries the hash of the
    method file the Console read, so a record left from an earlier preparation of the same
    directory does not match the method.txt there now; and an audit TSV older than that record
    was written by an earlier run. Only a non-Blank file other than the reference, corrected from its
    own detected anchors, shows a correction: the reference's anchors are always marked used, and a
    run in which every other file, or every one but a Blank (MsdialWorkbench#1051), kept its original RT
    would otherwise have read as performed.

    A preview's audit (MsdialWorkbench#845, Run = Preview in the summary) is judged by the same
    rules and is then never performed, with reason preview_only: the preview stopped before
    alignment, so its maps were never applied. Its counts are still filled in for the reviewer.

    A caller that has already parsed the TSVs passes their rows; they are read otherwise.
    """
    root = Path(root)
    summary_path, anchors_path = root / SUMMARY, root / ANCHORS
    method_keys_path, method_path = root / METHOD_KEYS, root / METHOD
    proof = unproven()

    method_keys = read_method_key_record(root)
    if method_keys is None:
        return proof
    try:
        method_digest = hashlib.sha256(method_path.read_bytes()).hexdigest()
    except OSError:
        return proof
    recorded_digest = str(method_keys.get("method_file_sha256") or "").strip().casefold()
    if not recorded_digest or recorded_digest != method_digest:
        proof["reason"] = "method_key_record_not_from_this_method_file"
        return proof
    applied = {method_key_name(item) for item in method_keys.get("applied") or []}
    proof["method_key_applied"] = AUTOMATIC_RT_KEY in applied
    if not proof["method_key_applied"]:
        proof["reason"] = "method_key_not_applied"
        return proof
    # A discarded setting leaves the Console on its default, so the settings in Table S1
    # would not be the ones the correction used. A key also applied was set after all: the
    # Console keeps the last value it applied.
    from .workflow import AUTOMATIC_RT_CORRECTION_METHOD_KEYS

    discarded = sorted(
        (discarded_method_keys(method_keys) - applied) & AUTOMATIC_RT_CORRECTION_METHOD_KEYS
    )
    if discarded:
        proof["reason"] = "method_key_value_discarded_by_console"
        proof["discarded_keys"] = discarded
        return proof
    # A Console without MsdialWorkbench#826 lists the local support window as unrecognised and runs
    # without the local test, while the method file says the window was set.
    unknown = sorted(
        ({method_key_name(item) for item in method_keys.get("unrecognised") or []} - applied)
        & AUTOMATIC_RT_CORRECTION_METHOD_KEYS
    )
    if unknown:
        proof["reason"] = "method_key_not_recognised_by_console"
        proof["discarded_keys"] = unknown
        return proof

    try:
        record_time = method_keys_path.stat().st_mtime
        if min(summary_path.stat().st_mtime, anchors_path.stat().st_mtime) < record_time:
            proof["reason"] = "audit_older_than_method_key_record"
            return proof
        summary_rows = list(summary_rows) if summary_rows is not None else _rows(summary_path)
        anchor_rows = list(anchor_rows) if anchor_rows is not None else _rows(anchors_path)
    except OSError:
        return proof
    if not summary_rows or not anchor_rows:
        proof["reason"] = "retained_evidence_empty"
        return proof

    reference = next(
        (row for row in summary_rows if row.get("Model source") == "Reference"),
        None,
    )
    reference_id = str((reference or {}).get("File ID") or "").strip()
    model_sources: dict[str, int] = {}
    for row in summary_rows:
        source = str(row.get("Model source") or "Unknown")
        model_sources[source] = model_sources.get(source, 0) + 1
    corrected_ids = {
        str(row.get("File ID") or "").strip()
        for row in summary_rows
        if row.get("Model source") == "DetectedAnchors"
        and str(row.get("File ID") or "").strip() != reference_id
    }
    corrected_blank_ids = corrected_ids & {
        str(row.get("File ID") or "").strip()
        for row in summary_rows
        if str(row.get("File type") or "").strip().casefold() == "blank"
    }
    selected_anchors = {
        (
            str(row.get("Anchor source") or "").strip() or "Automatic",
            str(row.get("Anchor ID") or "").strip(),
        )
        for row in anchor_rows
        if str(row.get("Used") or "").strip().casefold() == "true"
        and str(row.get("Anchor ID") or "").strip()
        and str(row.get("File ID") or "").strip() in corrected_ids
    }
    selected_anchor_ids = {anchor_id for _, anchor_id in selected_anchors}
    # MsdialWorkbench#845 writes the run's kind in every summary row. A preview chooses the anchors,
    # learns the maps and writes this audit, then stops before alignment: nothing it describes was
    # aligned, so however complete its audit looks it is never evidence of a correction. A summary
    # without the column was written by a Console before #845, which had no preview.
    run_kinds = {str(row.get("Run") or "").strip() for row in summary_rows} - {""}
    is_preview = "Preview" in run_kinds
    performed = (
        not is_preview and reference is not None and corrected_ids > corrected_blank_ids and bool(selected_anchor_ids)
    )
    first = summary_rows[0]
    try:
        exclusion_rows = _rows(root / EXCLUSIONS) if exclusions_current(root, summary_rows) else []
    except OSError:
        exclusion_rows = []
    exclusion_count = len(exclusion_rows)
    excluded_candidates = 0
    for row in exclusion_rows:
        try:
            excluded_candidates += max(0, int(float(str(row.get("Excluded automatic candidates") or 0))))
        except ValueError:
            pass
    proof.update(outlier_test_of(anchor_rows, _method_values(method_path)))
    proof.update(
        {
            "performed": performed,
            "reference_file_id": (reference or {}).get("File ID", ""),
            "reference_file_name": (reference or {}).get("File name", ""),
            "files_audited": len(summary_rows),
            "selected_anchor_count": len(selected_anchor_ids),
            "corrected_file_count": len(corrected_ids),
            "corrected_blank_count": len(corrected_blank_ids),
            "model_sources": model_sources,
            "run_kind": "Preview" if is_preview else (next(iter(run_kinds)) if run_kinds else ""),
            "anchor_mode": str(first.get("Anchor mode") or "").strip() or "Automatic",
            "anchor_library": str(first.get("Anchor library") or "").strip(),
            "anchor_library_sha256": str(first.get("Anchor library SHA-256") or "").strip(),
            "selected_user_anchor_count": sum(1 for source, _ in selected_anchors if source == "User"),
            "selected_automatic_anchor_count": sum(
                1 for source, _ in selected_anchors if source == "Automatic"
            ),
            "exclusion_count": exclusion_count,
            "excluded_candidate_count": excluded_candidates,
            "reason": (
                "performed"
                if performed
                else "preview_only" if is_preview else "audit_does_not_show_correction"
            ),
        }
    )
    return proof


def proof_reason_phrase(proof: dict[str, Any]) -> str:
    phrase = PROOF_REASON_PHRASES.get(str(proof.get("reason")), str(proof.get("reason")))
    return phrase.format(keys=", ".join(proof.get("discarded_keys") or []) or "a setting")
