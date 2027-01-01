"""Reading a unit's raw headers with the extractor, and the one decision a campaign takes from them.

TWO HALVES.

run_extractor runs RawMetadataConsoleApp over a unit's inputs. It used to put every input on one command
line, with no time limit, and keep the whole stdout in the manifest. So one unreadable file failed the unit
(the extractor stops at the first input it cannot read, exit 1, or has no reader for, exit 82); a unit of
more than about 250 files could not be started at all, because Windows refuses a command line over 32,767
characters and subprocess raised OSError past every handler; and a vendor SDK that hung held the campaign
indefinitely. Now:

- inputs go in chunks of at most CHUNK_INPUTS, and no command line reaches COMMAND_LINE_LIMIT;
- each chunk has a time limit, the sum of its inputs' limits (input_timeout_seconds). These are the only
  limits on a preflight. The campaign runner watches for a stall and does not time a preflight out itself,
  because a unit of 165 Waters folders legitimately reads for hours. (The laboratory metabolomics check,
  which must answer within an MCP request, passes shorter limits and a deadline of its own; a campaign never
  does);
- a chunk that fails or times out is run again one input at a time, so every input gets its own outcome;
- OSError and TimeoutExpired become outcomes and are never raised;
- only a tail of stderr is kept;
- an input read before by the same extractor binary, with the same path, size and modification time, is
  not read again.

decide_disposition turns the recorded verdicts into what a campaign does with the unit: run, skip, exclude
or split. It is the only place that mapping lives. The campaign runner reads the record it produces
(campaign_disposition) and never decides eligibility itself.
"""

from __future__ import annotations

import json
import re
import os
import subprocess
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Iterable, Mapping

from .fragmentation import NOT_CID_HCD


CHUNK_INPUTS = 20
# CreateProcess's lpCommandLine holds at most 32,767 characters including its terminating null.
COMMAND_LINE_LIMIT = 32_767
MAX_SPECTRUM_HEADERS = "200"
UNSUPPORTED_FORMAT_EXIT_CODE = 82
STDERR_TAIL_LINES = 20
STDERR_TAIL_CHARACTERS = 4_000
# A failed input keeps fewer lines than a chunk: several hundred of them can land in one manifest.
INPUT_STDERR_TAIL_LINES = 5

OUTCOME_OK = "ok"
OUTCOME_REUSED = "reused"
OUTCOME_UNSUPPORTED = "unsupported_format"
OUTCOME_FAILED = "failed"
OUTCOME_TIMED_OUT = "timed_out"
OUTCOME_OS_ERROR = "os_error"
READ_OUTCOMES = frozenset({OUTCOME_OK, OUTCOME_REUSED})
# A disposition's warning where an input the lease's one encoding rule used for its sample is excluded for its raw
# header while another encoding of that sample, ranked below it, was left unused (decide_disposition).
ENCODING_FALLBACK_NOT_TAKEN_WARNING = "encoding_fallback_not_taken"
# The reasons the rule gives a file it ranked below the one used (encoding_rule, clause 5).
ENCODING_ORDER_REASONS = frozenset({"lower_in_encoding_order", "tie_lexicographic"})
OUTCOMES = (OUTCOME_OK, OUTCOME_REUSED, OUTCOME_UNSUPPORTED, OUTCOME_FAILED, OUTCOME_TIMED_OUT, OUTCOME_OS_ERROR)

# Wall time of one extractor process per input, measured on 2026-09-30 with the pinned build
# (msrawdataworkbench 592b6dbce, MsdialWorkbench f0583493a; --max-spectrum-headers 200, process start
# included, warm file cache):
#   mzML 0.2-0.4 s (22-78 MB)         Thermo .raw 0.5 s (0.37-0.61 GB)        SCIEX .wiff 0.3 s
#   Bruker BAF .d 0.3-0.5 s, and 0.9 s when it writes its analysis.sqlite    Agilent .d 0.5 s
#   Agilent ion-mobility .d 4.0 s (0.65 GB, about 6 s/GB)
#   Waters .raw 1.8-3.7 s (0.09-0.59 GB). Waters has no metadata-only reader, so the full-spectrum
#   fallback runs and the time follows the spectrum count rather than the bytes: up to about 42 s/GB.
# The limits sit far above those, for a cold cache, a network share and vendor SDK start-up, and grow with
# the bytes only where the measured time did: about 40 times the worst Waters rate and 100 times the
# ion-mobility rate. Bruker TDF was not measured; it is held to the ion-mobility rate.
TIMEOUT_POLICY: dict[str, dict[str, float]] = {
    "metadata_reader": {"base_seconds": 300.0, "seconds_per_gb": 0.0},
    "full_spectrum": {"base_seconds": 300.0, "seconds_per_gb": 1800.0},
    "ion_mobility": {"base_seconds": 300.0, "seconds_per_gb": 600.0},
}
INPUT_TIMEOUT_CEILING_SECONDS = 12 * 3600.0
_FORMAT_TIMEOUT_CLASS = {
    "waters_raw": "full_spectrum",
    "abf": "full_spectrum",
    "netcdf": "full_spectrum",
    "ibf": "full_spectrum",
    "waters_raw_im": "ion_mobility",
    "agilent_d_im": "ion_mobility",
    "bruker_tdf": "ion_mobility",
}
# The folder formats whose data carry an ion-mobility dimension, read from the folder itself. The Catalog
# reads bruker_tdf from member names before a download; the folder on disk is what decides here.
ION_MOBILITY_FORMATS = frozenset({"bruker_tdf", "agilent_d_im", "waters_raw_im"})
_FILE_FORMATS = {
    ".mzml": "mzml",
    ".raw": "thermo_raw",
    ".wiff": "sciex_wiff",
    ".wiff2": "sciex_wiff2",
    ".lcd": "shimadzu_lcd",
    ".abf": "abf",
    ".cdf": "netcdf",
    ".ibf": "ibf",
    ".mzxml": "mzxml",
    ".mzdata": "mzdata",
}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def file_key(path: str | Path) -> str:
    try:
        return str(Path(path).resolve()).casefold()
    except (OSError, ValueError):
        return str(path).casefold()


# ------------------------------------------------------------------------------------------------------
# Inputs
# ------------------------------------------------------------------------------------------------------


def _children(path: Path) -> list[Path]:
    try:
        return list(path.iterdir())
    except OSError:
        return []


def input_format(path: str | Path) -> str:
    """What kind of input a path is, from the path and, for a vendor folder, its contents."""
    target = Path(path)
    suffix = target.suffix.casefold()
    if target.is_dir():
        if suffix == ".raw":
            # Waters writes drift-time data as _FUNCnnn.CDT beside the scans of a mobility function.
            mobility = any(
                child.name.casefold().startswith("_func") and child.name.casefold().endswith(".cdt")
                for child in _children(target)
            )
            return "waters_raw_im" if mobility else "waters_raw"
        if suffix == ".d":
            if (target / "analysis.tdf").is_file():
                return "bruker_tdf"
            if (target / "analysis.tsf").is_file():
                return "bruker_tsf"
            if (target / "analysis.baf").is_file():
                return "bruker_baf"
            acquisition = target / "AcqData"
            if acquisition.is_dir():
                return "agilent_d_im" if (acquisition / "IMSFrame.bin").is_file() else "agilent_d"
            return "unrecognised_d"
        return "folder"
    name = target.name.casefold()
    if name.endswith(".mzdata.xml"):
        return "mzdata"
    return _FILE_FORMATS.get(suffix, suffix.lstrip(".") or "file")


def _tree_files(root: Path) -> Iterable[Path]:
    for directory, _folders, files in os.walk(root):
        for name in files:
            yield Path(directory) / name


def input_signature(path: str | Path) -> dict[str, int] | None:
    """Size and modification time of an input; for a vendor folder, of every file in it. None if gone."""
    target = Path(path)
    try:
        if target.is_dir():
            size = count = 0
            latest = target.stat().st_mtime_ns
            for item in _tree_files(target):
                stat = item.stat()
                size += stat.st_size
                count += 1
                latest = max(latest, stat.st_mtime_ns)
            return {"size_bytes": size, "mtime_ns": latest, "file_count": count}
        stat = target.stat()
        return {"size_bytes": stat.st_size, "mtime_ns": stat.st_mtime_ns}
    except OSError:
        return None


def _folder_listing(path: Path) -> set[str] | None:
    if not path.is_dir():
        return None
    try:
        return {item.relative_to(path).as_posix() for item in _tree_files(path)}
    except (OSError, ValueError):
        return None


def input_timeout_seconds(
    path: str | Path,
    fmt: str | None = None,
    size_bytes: int | None = None,
    *,
    policy: Mapping[str, Mapping[str, float]] | None = None,
    ceiling_seconds: float | None = None,
) -> float:
    """The time one extractor read of this input may take, from its format and, where it matters, size.

    policy and ceiling_seconds replace TIMEOUT_POLICY and INPUT_TIMEOUT_CEILING_SECONDS for a caller that must
    answer sooner (the laboratory metabolomics check); a campaign never passes them.
    """
    kind = fmt or input_format(path)
    limits = (policy or TIMEOUT_POLICY)[_FORMAT_TIMEOUT_CLASS.get(kind, "metadata_reader")]
    if size_bytes is None:
        signature = input_signature(path) or {}
        size_bytes = int(signature.get("size_bytes") or 0)
    seconds = limits["base_seconds"] + limits["seconds_per_gb"] * max(int(size_bytes), 0) / 1024**3
    ceiling = INPUT_TIMEOUT_CEILING_SECONDS if ceiling_seconds is None else ceiling_seconds
    return round(min(seconds, ceiling), 1)


# ------------------------------------------------------------------------------------------------------
# Running the extractor
# ------------------------------------------------------------------------------------------------------


def extractor_command(extractor: Path, inputs: Iterable[Path], output: Path) -> list[str]:
    command = [str(extractor)]
    for path in inputs:
        command.extend(["--input", str(path)])
    command.extend(["--output", str(output), "--max-spectrum-headers", MAX_SPECTRUM_HEADERS])
    return command


def command_line_length(command: list[str]) -> int:
    """The length of the command line CreateProcess receives for this argument list."""
    return len(subprocess.list2cmdline(command))


def plan_chunks(
    extractor: Path,
    inputs: list[Path],
    output: Path,
    chunk_inputs: int = CHUNK_INPUTS,
    command_line_limit: int = COMMAND_LINE_LIMIT,
) -> tuple[list[list[Path]], list[Path]]:
    """Inputs in order, grouped so no group exceeds chunk_inputs or the command-line limit.

    The second list holds inputs whose command line would be too long even alone; they are recorded as
    failures and never started. ``output`` stands in for the longest chunk output path.
    """
    chunks: list[list[Path]] = []
    too_long: list[Path] = []
    current: list[Path] = []
    for path in inputs:
        # The terminating null is part of the limit.
        if command_line_length(extractor_command(extractor, [path], output)) >= command_line_limit:
            too_long.append(path)
            continue
        trial = [*current, path]
        if len(trial) > chunk_inputs or (
            command_line_length(extractor_command(extractor, trial, output)) >= command_line_limit
        ):
            chunks.append(current)
            trial = [path]
        current = trial
    if current:
        chunks.append(current)
    return chunks, too_long


def _text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


def stderr_tail(text: Any, lines: int = STDERR_TAIL_LINES) -> list[str]:
    kept = [line.rstrip() for line in _text(text).splitlines() if line.strip()][-lines:]
    total = 0
    tail: list[str] = []
    for line in reversed(kept):
        total += len(line)
        if total > STDERR_TAIL_CHARACTERS:
            break
        tail.append(line)
    return list(reversed(tail))


def _read_records(output: Path) -> list[dict[str, Any]] | None:
    try:
        data = json.loads(output.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, ValueError):
        return None
    if isinstance(data, dict):
        data = [data]
    if not isinstance(data, list):
        return None
    return [item for item in data if isinstance(item, dict)]


def _assign_records(records: list[dict[str, Any]], chunk: list[Path]) -> dict[str, dict[str, Any]]:
    """Each record to the input it describes, by the path the extractor wrote into it."""
    wanted = {file_key(path) for path in chunk}
    assigned: dict[str, dict[str, Any]] = {}
    strays: list[dict[str, Any]] = []
    for record in records:
        source = record.get("source") if isinstance(record.get("source"), dict) else {}
        text = str(source.get("filePath") or "").strip()
        key = file_key(text) if text else ""
        if key in wanted and key not in assigned:
            assigned[key] = record
        else:
            strays.append(record)
    remaining = [path for path in chunk if file_key(path) not in assigned]
    # The extractor writes one record per input, in order. Only when every record is accounted for that
    # way is a record that names its input differently (a short path, another casing) given to it.
    if strays and len(strays) == len(remaining) and len(records) == len(chunk):
        for path, record in zip(remaining, strays):
            source = record.get("source") if isinstance(record.get("source"), dict) else {}
            # Named after the input it was given for, so every later lookup by path finds it; the name the
            # extractor wrote is kept beside it.
            assigned[file_key(path)] = {
                **record,
                "source": {**source, "filePath": str(path), "reportedFilePath": source.get("filePath")},
            }
    return assigned


def run_extractor(
    extractor: Path,
    inputs: list[Path],
    work_directory: Path,
    *,
    extractor_sha256: str = "",
    previous: Mapping[str, Mapping[str, Any]] | None = None,
    created_before: Mapping[str, Iterable[str]] | None = None,
    chunk_inputs: int = CHUNK_INPUTS,
    command_line_limit: int = COMMAND_LINE_LIMIT,
    runner: Callable[..., Any] | None = None,
    progress: Callable[[dict[str, Any]], None] | None = None,
    timeout_policy: Mapping[str, Mapping[str, float]] | None = None,
    timeout_ceiling_seconds: float | None = None,
    deadline: float | None = None,
) -> dict[str, Any]:
    """Read every input's header. Never raises for anything the extractor or the operating system does.

    ``previous`` maps an input's file_key to an earlier read of it ({"record", "entry", "source"}); it is
    used only when that entry names the same extractor sha256 and the same size and modification time.
    ``created_before`` maps an input's file_key to the files an earlier read recorded the reader creating
    in it; they stay in reader_created_files, because a folder read again is compared only with the state
    the earlier read left it in.
    ``progress`` is told, before each extractor process starts, which attempt it is and its time limit;
    it is how a watcher tells a long read from a stalled one, and nothing it raises stops the reads.
    ``timeout_policy`` and ``timeout_ceiling_seconds`` replace each input's limit (input_timeout_seconds), and
    ``deadline`` (a time.monotonic() value) is when the reads must stop: no extractor process starts after it,
    and none runs past it. An input the deadline left unread is timed_out with deadline true, beside
    not_started true when no process was started for it; its own limit did not expire. A campaign passes
    none of the three, so only the per-input limits bound its reads.
    Returns the records read (input order), one outcome per input keyed by file_key, and the chunk log.
    """
    run = runner or subprocess.run
    work_directory.mkdir(parents=True, exist_ok=True)
    for stale in work_directory.glob("chunk-*.json"):
        # Left by a preflight that did not finish; never read as this one's.
        stale.unlink(missing_ok=True)
    outcomes: dict[str, dict[str, Any]] = {}
    records: dict[str, dict[str, Any]] = {}
    chunk_log: list[dict[str, Any]] = []
    formats = {file_key(path): input_format(path) for path in inputs}
    signatures = {file_key(path): input_signature(path) for path in inputs}

    def created_earlier(key: str, entry: Mapping[str, Any]) -> list[str]:
        # What a reader wrote into an input is a fact about the input from then on: the read that finds the
        # folder as the first one left it sees no difference, and a reused read makes no listing at all.
        found = [*(entry.get("reader_created_files") or []), *((created_before or {}).get(key) or [])]
        return list(dict.fromkeys(str(item) for item in found if str(item).strip()))

    to_read: list[Path] = []
    for path in inputs:
        key = file_key(path)
        earlier = (previous or {}).get(key) or {}
        entry = earlier.get("entry") or {}
        if (
            earlier.get("record")
            and extractor_sha256
            and entry.get("extractor_sha256") == extractor_sha256
            and entry.get("outcome") in READ_OUTCOMES
            and signatures[key] is not None
            and entry.get("input_signature") == signatures[key]
        ):
            records[key] = dict(earlier["record"])
            outcomes[key] = {
                "outcome": OUTCOME_REUSED,
                "exit_code": 0,
                "reused_from": str(earlier.get("source") or ""),
                "input_signature": signatures[key],
                "extractor_sha256": extractor_sha256,
                "format": formats[key],
                "reader_created_files": created_earlier(key, entry),
            }
        else:
            to_read.append(path)

    # Listed once, before the first read: a reader that writes into a folder (Bruker's baf2sql leaves an
    # analysis.sqlite in a .d that had none) is caught even if its chunk failed and the input was read
    # again on its own.
    listings = {file_key(path): _folder_listing(path) for path in to_read}
    sizes = {key: int((signatures[key] or {}).get("size_bytes") or 0) for key in signatures}
    timeouts = {
        file_key(path): input_timeout_seconds(
            path, formats[file_key(path)], sizes[file_key(path)],
            policy=timeout_policy, ceiling_seconds=timeout_ceiling_seconds,
        )
        for path in to_read
    }
    longest_output = work_directory / "chunk-9999-input-9999.json"
    chunks, too_long = plan_chunks(extractor, to_read, longest_output, chunk_inputs, command_line_limit)
    for path in too_long:
        outcomes[file_key(path)] = {
            "outcome": OUTCOME_OS_ERROR,
            "exit_code": None,
            "error": (
                f"The command line for this input alone would exceed {command_line_limit} characters, "
                "so it was not started."
            ),
        }

    def attempt(label: str, group: list[Path], output: Path) -> dict[str, Any]:
        output.unlink(missing_ok=True)
        timeout = round(sum(timeouts[file_key(path)] for path in group), 1)
        capped = False
        if deadline is not None:
            left = round(deadline - time.monotonic(), 1)
            if left <= 0:
                # Past the caller's deadline nothing more starts; the inputs keep no verdict of their own.
                entry = {"chunk": label, "inputs": len(group), "timeout_seconds": 0.0, "result": OUTCOME_TIMED_OUT,
                         "exit_code": None, "not_started": True, "deadline": True, "elapsed_seconds": 0.0,
                         "records": 0}
                chunk_log.append(entry)
                return {"entry": entry, "records": {}}
            if left < timeout:
                timeout, capped = left, True
        command = extractor_command(extractor, group, output)
        if progress is not None:
            try:
                progress(
                    {
                        "attempt": label,
                        "inputs": len(group),
                        "timeout_seconds": timeout,
                        "settled": len(outcomes),
                        "total": len(inputs),
                        "started_at": _now(),
                    }
                )
            except Exception:  # noqa: BLE001 - a progress note must never cost a verdict
                pass
        started = time.monotonic()
        entry: dict[str, Any] = {"chunk": label, "inputs": len(group), "timeout_seconds": timeout}
        if capped:
            entry["deadline"] = True
        try:
            completed = run(
                command,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
            )
        except subprocess.TimeoutExpired as error:
            entry.update(result=OUTCOME_TIMED_OUT, exit_code=None, stderr_tail=stderr_tail(error.stderr))
        except (OSError, ValueError) as error:
            # ValueError: an argument subprocess cannot pass at all, such as an embedded null.
            entry.update(result=OUTCOME_OS_ERROR, exit_code=None, error=f"{type(error).__name__}: {error}")
        else:
            code = completed.returncode
            entry.update(
                result="exited",
                exit_code=code,
                stderr_tail=stderr_tail(completed.stderr),
                stdout_characters=len(_text(completed.stdout)),
            )
        entry["elapsed_seconds"] = round(time.monotonic() - started, 3)
        found = _read_records(output) if entry["result"] == "exited" and entry["exit_code"] == 0 else None
        entry["records"] = len(found or [])
        output.unlink(missing_ok=True)
        chunk_log.append(entry)
        return {"entry": entry, "records": _assign_records(found, group) if found else {}}

    def settle(path: Path, result: dict[str, Any], own: bool) -> None:
        """The outcome of an input from the attempt that last read it (own: it was read alone)."""
        key = file_key(path)
        entry = result["entry"]
        record = result["records"].get(key)
        if record is not None:
            records[key] = record
            outcomes[key] = {"outcome": OUTCOME_OK, "exit_code": 0}
            return
        if entry["result"] == OUTCOME_TIMED_OUT:
            outcome = OUTCOME_TIMED_OUT
        elif entry["result"] == OUTCOME_OS_ERROR:
            outcome = OUTCOME_OS_ERROR
        elif entry.get("exit_code") == UNSUPPORTED_FORMAT_EXIT_CODE:
            outcome = OUTCOME_UNSUPPORTED
        else:
            # Exit 1 (a reader failed), 2 (a missing path), or 0 with no record for this input.
            outcome = OUTCOME_FAILED
        detail: dict[str, Any] = {"outcome": outcome, "exit_code": entry.get("exit_code")}
        if outcome == OUTCOME_TIMED_OUT and entry.get("deadline"):
            # The caller's deadline stopped the read, not the input's own limit.
            detail["deadline"] = True
            if entry.get("not_started"):
                detail["not_started"] = True
        if own:
            detail["elapsed_seconds"] = entry["elapsed_seconds"]
            if entry.get("stderr_tail"):
                detail["stderr_tail"] = entry["stderr_tail"][-INPUT_STDERR_TAIL_LINES:]
            if entry.get("error"):
                detail["error"] = entry["error"]
        outcomes[key] = detail

    for index, chunk in enumerate(chunks):
        label = f"{index:04d}"
        result = attempt(label, chunk, work_directory / f"chunk-{label}.json")
        missing = [path for path in chunk if file_key(path) not in result["records"]]
        if not missing or len(chunk) == 1:
            for path in chunk:
                settle(path, result, own=len(chunk) == 1)
            continue
        for path in chunk:
            if file_key(path) in result["records"]:
                settle(path, result, own=False)
        # One input at a time, each with its own limit, so one bad file, or one that hangs, is the only
        # one without a verdict.
        for position, path in enumerate(missing):
            alone = f"{label}-input-{position:04d}"
            settle(path, attempt(alone, [path], work_directory / f"chunk-{alone}.json"), own=True)

    for path in to_read:
        key = file_key(path)
        outcome = outcomes[key]
        outcome["format"] = formats[key]
        outcome["timeout_seconds"] = timeouts[key]
        outcome["extractor_sha256"] = extractor_sha256
        # After the read: this is the state a later read of the same bytes will be compared with.
        outcome["input_signature"] = input_signature(path)
        before = listings.get(key)
        after = _folder_listing(path) if before is not None else None
        created = [str(path / relative) for relative in sorted(after - before)] if before is not None and after else []
        earlier = ((previous or {}).get(key) or {}).get("entry") or {}
        outcome["reader_created_files"] = list(dict.fromkeys([*created_earlier(key, earlier), *created]))
    try:
        work_directory.rmdir()
    except OSError:
        pass

    ordered = [records[file_key(path)] for path in inputs if file_key(path) in records]
    first_failure = next(
        (outcomes[file_key(path)] for path in inputs if outcomes[file_key(path)]["outcome"] not in READ_OUTCOMES),
        None,
    )
    exit_code = 0
    if first_failure is not None:
        code = first_failure.get("exit_code")
        # A time limit or a start that never happened has no exit code of its own; -1 keeps "not 0".
        exit_code = int(code) if isinstance(code, int) and code != 0 else -1
    return {
        "records": ordered,
        "outcomes": outcomes,
        "chunks": chunk_log,
        "command_template": extractor_command(extractor, [Path("<input>")], work_directory / "chunk-<n>.json"),
        "exit_code": exit_code,
        "counts": {
            name: sum(1 for item in outcomes.values() if item["outcome"] == name) for name in OUTCOMES
        },
    }


# ------------------------------------------------------------------------------------------------------
# What a header verdict means to the Console
# ------------------------------------------------------------------------------------------------------

CONSOLE_ACQUISITION_TYPES = ("DDA", "SWATH", "AIF")
OUT_OF_SCOPE_METHODS = ("PRM", "SRM", "MRM", "SIM")


def header_console_acquisition_type(method: str, isolation_targets: Any) -> tuple[str | None, str]:
    """(Console AcquisitionType, basis) for one file's header verdict, or (None, why not).

    The pinned Console's AcquisitionType is DDA, SWATH, AIF or None, and a value it cannot parse becomes
    DDA without a word (AnalysisFilesParser). The extractor says DIA for windowed and for all-ion data
    alike, so a DIA verdict is resolved by the MS2 isolation it recorded - SWATH when there are isolation
    windows, recorded by the vendor or inferred from recurring windowed MS2, and AIF when MS2 has no
    isolation at all - and never by a default.
    """
    value = str(method or "").strip()
    if value in {"DDA", "AIF", "SWATH"}:
        return value, "header"
    if value != "DIA":
        return None, ""
    if not isinstance(isolation_targets, list):
        return None, "dia_isolation_unrecorded"
    distinct = set()
    for item in isolation_targets:
        try:
            distinct.add(round(float(item), 4))
        except (TypeError, ValueError):
            continue
    if len(distinct) >= 2:
        return "SWATH", "header_isolation_windows"
    if not distinct:
        return "AIF", "header_no_isolation"
    # One recurring target is either one wide window or a single targeted precursor.
    return None, "dia_single_isolation_target"


# ------------------------------------------------------------------------------------------------------
# AIF as SWATH (user decision, 2026-10-07)
# ------------------------------------------------------------------------------------------------------
#
# Until a Console that settles an all-ion spot's representative collision energy exists (MsdialWorkbench #825),
# an AIF unit with ONE distinct MS2 collision energy over its included files runs as SWATH: the pinned Console
# deconvolutes it the same way (ST004304 gave identical results; MTBKS281 matched its 30 eV collection). An AIF
# unit with more than one is HELD: it is not run, its raw data are kept, and the hold is no failure. An AIF unit
# whose collision energies are not recorded is held as well, since one energy cannot be shown.
#
# MULTI-ENERGY AIF WITH #825 (Interactive 0.5.34). The hold was "until the patched Console", and #825 is that
# Console: it deconvolutes a multi-energy AIF file once per energy and represents each peak by the energy of its
# MS/MS reference-spectrum match, or else by the energy whose spectrum has the most product ions. Where the
# configured Console carries #825 (workflow.multi_energy_aif_console, the probe recorded on the disposition as
# multi_energy_aif_console), a unit whose AIF inputs share more than one recorded MS2 collision energy runs as AIF
# under AIF_MULTI_CE_RULE, recorded as aif_multi_ce_run and on each assignment as basis AIF_MULTI_CE_BASIS. The
# Console reads the energies from the raw data itself, so nothing else is written for them. Single-energy AIF still
# runs as SWATH (validated identical), and AIF with an unrecorded energy is still held: the #825 Console stops on an
# AIF file with no MS2 collision energy. Without #825 everything stays as above.
#
# #825 chooses among the energies of one file only: it writes one .dcl per energy of a file that has several, and a
# file with one energy keeps its single .dcl, whose spectrum is taken as it is. Each file is therefore processed
# with its own per-file representative collision energy.
#
# ENERGY SETS THAT DIFFER BETWEEN INPUTS (user decision, 2026-10-08, answer 6 "run as is"; Interactive 0.5.36).
# Inputs whose energies differ from one another (one energy each but not the same one, different sets, or a
# multi-energy file beside a single-energy one) run as AIF with that Console as well, under the same
# AIF_MULTI_CE_RULE, and it is recorded: the warning AIF_CE_SETS_DIFFER_RECORDED, aif_multi_ce_run's
# energy_sets_differ and collision_energy_sets (each distinct set with its file count), and the disposition's
# aif_collision_energies_by_input (each input's own set, keyed by its path under the data root: AIF_CE_BY_INPUT_KEY).
# Representative energies can then differ between files.
# Interactive 0.5.34-0.5.35 held such a unit instead (AIF_CE_DIFFERS_HOLD, kept only to read those records): a
# unit held under it is released by deciding it again (a recheck), which now runs it. Without #825 such a unit is
# held as before (AIF_MULTI_CE_HOLD).
AIF_AS_SWATH_RULE = "single_ce_aif_as_swath_2026_10_07"
AIF_AS_SWATH_BASIS = "aif_single_ce_as_swath"
AIF_MULTI_CE_HOLD = "aif_multi_ce_awaiting_console"
AIF_CE_UNRECORDED_HOLD = "aif_collision_energy_unrecorded"
AIF_MULTI_CE_RULE = "multi_ce_aif_with_console_825"
# Retired in 0.5.36 (answer 6 of 2026-10-08): no disposition is decided under it any more. Records from 0.5.34-0.5.35
# carry it, and a recheck of such a unit decides it again.
AIF_CE_DIFFERS_HOLD = "aif_collision_energies_differ_between_inputs"
# Recorded, not held: a multi-energy AIF unit whose inputs record different MS2 collision-energy sets runs as is.
AIF_CE_SETS_DIFFER_RECORDED = "aif_energy_sets_differ_between_inputs"
AIF_MULTI_CE_BASIS = "aif_multi_ce_console_825"
# The collision energies are compared to 0.1 eV.
COLLISION_ENERGY_DECIMALS = 1
# HOW aif_collision_energies_by_input NAMES AN INPUT (user decision, 2026-10-08, second round, answer 2). By its path
# relative to the unit's raw data root (the manifest's input_directory, its parent's for a split part), '/'-separated,
# as manifest.unattributed_members.paths names a member: two inputs of one basename in two folders (POS/QC_01.mzML,
# NEG/QC_01.mzML) are two keys, each with its own set. An mzML the convert stage wrote beside the data root is
# '../converted/<its path>.mzML'. A manifest that records no input_directory keys the path as its record gives it.
# Keys are compared without case. aif_collision_energies_input_names gives each key's basename, for display only.
AIF_CE_BY_INPUT_KEY = "path_relative_to_input_directory"


def aif_input_key(path: str | Path, input_directory: str | Path | None) -> str:
    """An input's key in aif_collision_energies_by_input: its path relative to the unit's data root (AIF_CE_BY_INPUT_KEY).

    '/'-separated and case as given. Relative to ``input_directory`` where the path is absolute and the directory is
    recorded (os.path.relpath, so a converted mzML beside the data root is '../converted/...'); otherwise the path as
    given, '/'-separated. Never resolved: a store lease links its members in, and the link is the input.
    """
    text = str(path or "")
    root = str(input_directory or "").strip()
    if root and os.path.isabs(text) and os.path.isabs(root):
        try:
            return os.path.relpath(os.path.normpath(text), os.path.normpath(root)).replace("\\", "/")
        except ValueError:
            # Another drive: no relative path exists.
            pass
    return text.replace("\\", "/")


def multi_energy_aif_ready(console: Mapping[str, Any] | None) -> bool:
    """Whether a multi_energy_aif_console record (workflow.multi_energy_aif_console) shows #825 in the Console."""
    from .workflow import MULTI_ENERGY_AIF_CAPABILITY

    return (
        isinstance(console, Mapping)
        and console.get("capability") == MULTI_ENERGY_AIF_CAPABILITY
        and console.get("available") is True
    )


def collision_energy_fields(record: Mapping[str, Any]) -> dict[str, Any]:
    """The distinct MS2 collision energies one extractor record gives, and the reference functions it names.

    acquisition.collisionEnergies is the extractor's list over the MS2 scan headers it sampled
    (RawMetadataInference: MS level above 1 and an energy above 0), rounded here to 0.1 eV. A Waters LockSpray
    reference function is never among them: WatersMetadataReader marks it as reference (its lock-mass function,
    a REFERENCE descriptor, or a REFERENCE_SCAN item), samples no scan of it, and gives it no MS level, so none
    of its scans reaches the headers the energies are read from. Its function evidence (the experiment's
    vendorFields, role reference) is checked here all the same: a reference function that carries an MS level
    would put its energy among the others, and then the energies are not taken (None, with why).
    """
    acquisition = record.get("acquisition") if isinstance(record.get("acquisition"), Mapping) else {}
    energies = acquisition.get("collisionEnergies")
    reference: list[str] = []
    with_level: list[str] = []
    for experiment in record.get("experiments") or []:
        fields = experiment.get("vendorFields") if isinstance(experiment, Mapping) else None
        if not isinstance(fields, Mapping) or str(fields.get("role") or "").strip().casefold() != "reference":
            continue
        name = str(experiment.get("id") or experiment.get("name") or "")
        reference.append(name)
        if str(fields.get("ms_level") or "").strip():
            with_level.append(name)
    values: list[float] | None = None
    unresolved = ""
    if with_level:
        unresolved = "reference_function_with_ms_level"
    elif isinstance(energies, list):
        found = set()
        for item in energies:
            try:
                value = float(item)
            except (TypeError, ValueError):
                continue
            if value > 0:
                found.add(round(value, COLLISION_ENERGY_DECIMALS))
        values = sorted(found)
    else:
        unresolved = "collision_energies_unrecorded"
    return {
        "ms2_collision_energies": values,
        "ms2_collision_energies_unresolved": unresolved,
        "reference_functions": reference,
    }


def _declared_console_type(mode: str) -> tuple[str | None, str]:
    value = str(mode or "").strip().upper()
    if value in {"DDA", "SWATH", "AIF"}:
        return value, ""
    if value == "DIA":
        # The Catalog folds SWATH into DIA and keeps AIF apart, so its DIA is windowed DIA.
        return "SWATH", "declared_dia_read_as_swath"
    return None, ""


def _declared_agrees(declared: str, header: str, header_console: str | None) -> bool:
    declared = str(declared or "").strip().upper()
    if declared in {"SRM", "MRM"}:
        # One acquisition under two names; the extractor and the repositories use both.
        return header in {"SRM", "MRM"}
    if declared in {"PRM", "SIM"}:
        return header == declared
    if declared == "FULLSCAN":
        return header == "FullScan"
    if declared == "DDA":
        return header == "DDA"
    if declared == "DIA":
        return header in {"DIA", "AIF", "SWATH"}
    if declared == "SWATH":
        return header == "SWATH" or (header == "DIA" and header_console in {"SWATH", None})
    if declared == "AIF":
        return header == "AIF" or (header == "DIA" and header_console in {"AIF", None})
    return False


# ------------------------------------------------------------------------------------------------------
# What MS-DIAL receives: its "MS1 data type" and "MS2 data type"
# ------------------------------------------------------------------------------------------------------

DATA_TYPE_SCHEMA = "msdial-interactive.delivered-data-types.v1"
# The values the pinned Console reads for "MS1 data type" and "MS2 data type" (ConfigParser: centroid or
# profile, any case); anything else leaves its built-in default in place.
DATA_TYPES = ("Centroid", "Profile")
DATA_TYPE_DEFAULT = "Centroid"
DATA_TYPE_LEVELS = (("ms1", 1), ("ms2", 2))
# How many file names a decision lists under each value. The counts are always complete.
DATA_TYPE_EXAMPLE_FILES = 5
# The bases a level can be decided on. raw_header: every input comes through a reader that hands MS-DIAL
# its spectra as the file stores them, and the headers say how. delivered_centroid: every input comes
# through a reader that hands MS-DIAL centroids, whatever the header says. A level whose inputs are of both
# kinds and agree is decided on both. Anything else is the default, which decides nothing.
DECIDED_BASES = ("raw_header", "delivered_centroid", "raw_header_and_delivered_centroid")

# What RawDataHandler hands MS-DIAL, by the extractor reader that recorded the file.
#
# MS1 and MS2 data type tell MS-DIAL whether the spectra it receives still need centroiding. They must
# describe what the raw-data reader delivers, not what the instrument stored: MS-DIAL 5 loads every LC-MS
# input with getProfileData=false (MsdialCore StandardDataProvider.cs:28 and :43, BaseDataProvider.cs:54;
# the Console's LcmsProcess.cs:146), and most vendor readers then return centroids. Read from
# msrawdataworkbench (RawDataHandlerStandard, edcc2e6; WatersMetadataReader from the extractor's eefe5ad):
#
# as_stored - the reader returns the stored points unprocessed, so the header is what MS-DIAL receives:
#   WatersMetadataReader  MasslynxDataReader.cs:396 returns ReadScan as read (its Centroid() is commented
#                         out); the extractor records each function's continuum flag
#                         (WatersMetadataReader.cs:313 and :399).
#   MzmlMetadataReader    RawDataHandler.cs:111 reads mzML with no profile flag and MzmlReader does not
#                         centroid; the header is MS:1000127/MS:1000128 (MzmlMetadataReader.cs:294-295).
#                         A converted mzXML is an mzML by then.
#   RawDataAccess (.cdf)  NetCdfReader.cs:46 labels the spectra from the file's ProcessMethod and returns
#                         them as stored.
# centroid - the reader returns centroids whatever was stored:
#   Wiff1MetadataReader   Wiff1Reader.cs:133-140 runs SCIEX's SpectralPeakFinder unless profile is asked.
#   Wiff2MetadataReader   Wiff2Reader.cs:76 sets ConvertToCentroid = !getProfileMode.
#   BrukerMetadataReader  Bruker BAF: BafReader.cs:186-187 reads the Line (centroid) arrays unless profile is
#                         asked. Bruker TSF: TimsTofDataReader.cs:1980 and :2049 read line spectra.
#   Shimadzu*Reader       ShimadzuIoModuleDataReader.cs:77 takes the CentroidList unless profile is asked.
# depends on the scan - ThermoMetadataReader: ThermoDataReader.cs:228 returns the centroid (label) stream
#   of an FT centroid scan; any other scan goes through Scan.FromFile, which returns the centroid stream
#   where there is one (:241) and the stored points where there is not (:253). A centroid scan therefore
#   arrives as centroids; an FTMS profile scan arrives as its centroid stream; an ITMS profile scan, which
#   has no centroid stream, arrives as profile points. The extractor records one representation per file
#   (ThermoMetadataReader.cs:140), and no analyzer, scan filter or FTMS/ITMS string. An instrument with no
#   ion trap records only FTMS scans, so there a profile file arrives as centroids too; on any other model
#   a profile file is unresolved.
# unresolved - nothing recorded settles it:
#   AgilentMetadataReader AgilentMidacDataReader.cs:106 (and AgilentMhdacDataReader.cs:39, PeakElseProfile)
#                         returns peak spectra where the file has them and profile spectra where it has
#                         only those; the extractor records neither.
#   Bruker TDF, and any reader not named here.
_AS_STORED_READERS = {
    "WatersMetadataReader": "waters_scans_as_stored",
    "MzmlMetadataReader": "mzml_spectra_as_stored",
}
_CENTROID_READERS = {
    "Wiff1MetadataReader": "sciex_wiff_peak_finder",
    "Wiff2MetadataReader": "sciex_wiff2_convert_to_centroid",
    "ShimadzuLcdMetadataReader": "shimadzu_centroid_list",
    "ShimadzuQgdMetadataReader": "shimadzu_centroid_list",
}
# Thermo instruments whose only mass analyzer is an Orbitrap: every scan is FTMS. Matched on the model name
# the file records (Thermo InstrumentData.Model), case-insensitively. Astral and the tribrids (Fusion, Lumos,
# Eclipse, Ascend, ID-X) and LTQ hybrids are not here: they carry a second analyzer.
_THERMO_FTMS_ONLY_MODELS = ("q exactive", "exploris", "exactive")
_THERMO_SECOND_ANALYZER = ("astral", "fusion", "lumos", "eclipse", "ascend", "id-x", "ltq", "velos", "elite")


def spectrum_representation_fields(record: Mapping[str, Any]) -> dict[str, Any]:
    """What one extractor record says about its spectra and its reader, as a per-file summary records it.

    acquisition.spectrumRepresentation is the extractor's verdict over the scan headers it sampled
    (RawMetadataInference.SetRepresentation): Centroid or Profile when they all agree, Mixed when they do
    not, and null when no header said. It is one value for the file and does not say which MS level is
    which. The one place a record does say so is a Waters MassLynx function: the extractor lists each
    function as an experiment whose vendorFields carry its ms_level and continuum, and the functions with
    an MS level are the ones its file-level value was read from. Those give spectrum_representation_by_level;
    every other reader leaves it empty.

    These are what the instrument stored. What MS-DIAL receives also depends on the reader, so the native
    format and the instrument model are kept beside them (delivered_representation reads all of it).
    """
    acquisition = record.get("acquisition") if isinstance(record.get("acquisition"), Mapping) else {}
    item = acquisition.get("spectrumRepresentation")
    value = item.get("value") if isinstance(item, Mapping) else item
    source = str(item.get("source") or "") if isinstance(item, Mapping) else ""
    levels: dict[str, set[str]] = {}
    for experiment in record.get("experiments") or []:
        fields = experiment.get("vendorFields") if isinstance(experiment, Mapping) else None
        if not isinstance(fields, Mapping):
            continue
        level = str(fields.get("ms_level") or "").strip()
        continuum = str(fields.get("continuum") or "").strip().casefold()
        if level.isdigit() and continuum in {"true", "false"}:
            levels.setdefault(level, set()).add("Profile" if continuum == "true" else "Centroid")
    origin = record.get("source") if isinstance(record.get("source"), Mapping) else {}
    instrument = record.get("instrument") if isinstance(record.get("instrument"), Mapping) else {}
    model = instrument.get("model")
    model = model.get("value") if isinstance(model, Mapping) else model
    return {
        "spectrum_representation": str(value or ""),
        "spectrum_representation_source": source,
        "spectrum_representation_by_level": {
            level: next(iter(found)) if len(found) == 1 else "Mixed" for level, found in sorted(levels.items())
        },
        "reader": str(origin.get("readerName") or ""),
        "native_format": str(origin.get("nativeFormat") or ""),
        "instrument_model": str(model or ""),
    }


def _stored_representation(entry: Mapping[str, Any], level: int) -> tuple[str, str]:
    """(state, value) of what one input stored at one MS level: recorded, unresolved or unrecorded."""
    whole = str(entry.get("spectrum_representation") or "")
    by_level = entry.get("spectrum_representation_by_level")
    own = str((by_level if isinstance(by_level, Mapping) else {}).get(str(level)) or "")
    if own in DATA_TYPES:
        # A function's own flag and the file's verdict are read from the same functions; were they ever to
        # contradict each other, neither is believed.
        return ("unresolved", "") if whole in DATA_TYPES and whole != own else ("recorded", own)
    if own == "Mixed":
        return "unresolved", ""
    if whole in DATA_TYPES:
        return "recorded", whole
    if whole:
        # Mixed (or a value this reader does not know): the file holds both, and nothing says which MS
        # level is which.
        return "unresolved", ""
    return "unrecorded", ""


def _thermo_ftms_only(model: str) -> bool:
    name = model.casefold()
    return any(part in name for part in _THERMO_FTMS_ONLY_MODELS) and not any(
        part in name for part in _THERMO_SECOND_ANALYZER
    )


def delivered_representation(entry: Mapping[str, Any], level: int) -> tuple[str, str, str, str]:
    """(state, value, basis, delivery) of what RawDataHandler hands MS-DIAL for one input at one MS level.

    state is recorded, unresolved, unrecorded or not_applicable. A recorded value has basis raw_header (the
    reader delivers the stored points, and the header says what they are) or delivered_centroid (the reader
    delivers centroids). delivery names the reader behaviour the answer rests on; for an unresolved or
    unrecorded input it names what is missing. See the reader table above.
    """
    if _entry_flag(entry, "has_ms1" if level == 1 else "has_ms2", level) is False:
        return "not_applicable", "", "", ""
    reader = str(entry.get("reader") or "")
    native = str(entry.get("native_format") or "")
    if reader in _CENTROID_READERS:
        return "recorded", "Centroid", "delivered_centroid", _CENTROID_READERS[reader]
    if reader == "BrukerMetadataReader":
        if native == "Bruker BAF":
            return "recorded", "Centroid", "delivered_centroid", "bruker_baf_line_spectra"
        if native == "Bruker TSF":
            return "recorded", "Centroid", "delivered_centroid", "bruker_tsf_line_spectra"
        return "unresolved", "", "", "bruker_delivery_unverified"
    as_stored = _AS_STORED_READERS.get(reader)
    if as_stored is None and reader == "RawDataAccess" and native.casefold() == ".cdf":
        as_stored = "netcdf_spectra_as_stored"
    if not reader and not str(entry.get("spectrum_representation") or ""):
        # No extractor record for this input at all (unreadable, or never inspected).
        return "unrecorded", "", "", "no_header_record"
    if as_stored is not None:
        state, value = _stored_representation(entry, level)
        if state == "recorded":
            return state, value, "raw_header", as_stored
        return state, "", "", "header_mixed" if state == "unresolved" else "header_silent"
    if reader == "ThermoMetadataReader":
        state, value = _stored_representation(entry, level)
        if state == "recorded" and value == "Centroid":
            return "recorded", "Centroid", "delivered_centroid", "thermo_centroid_scans"
        if _thermo_ftms_only(str(entry.get("instrument_model") or "")):
            return "recorded", "Centroid", "delivered_centroid", "thermo_ftms_centroid_stream"
        # Profile, Mixed or nothing on an instrument that may also record ion-trap scans: an FTMS profile
        # scan arrives as centroids, an ITMS one as profile points, and the record does not say which.
        return "unresolved", "", "", "thermo_analyzer_unrecorded"
    if reader == "AgilentMetadataReader":
        return "unresolved", "", "", "agilent_peak_spectra_unrecorded"
    return "unresolved", "", "", "reader_delivery_unknown"


def delivered_data_types(
    entries: Iterable[Mapping[str, Any]], defaults: Mapping[str, str] | None = None
) -> dict[str, Any]:
    """MS-DIAL's MS1 and MS2 data type as what the given inputs deliver supports them. Never raises.

    ``entries`` are per-file preflight records, one per input the decision covers; an input with no header
    record is passed as {"file": path}. For each MS level, an input's delivered representation is read by
    delivered_representation, and the level takes it only when every input that has the level delivers one
    and all of them agree. Otherwise the level keeps its default (``defaults``, the template's Centroid
    unless given) and says why:

    - inputs_disagree: the inputs deliver both. The counts and example file names are kept, and a warning
      says so. No input is dropped to make the rest agree;
    - unresolved: an input's delivery cannot be told from its record (a Thermo profile file from an
      instrument that also has an ion trap, an Agilent file, a header that mixes both without saying which
      level is which). unresolved_by counts the cause;
    - unrecorded: an input's header did not record its representation, and its reader delivers it as stored;
    - no_input_at_level: no input has the level (an MS1-only unit's MS2).

    The basis of each level is raw_header, delivered_centroid (or both) or default, and ``decided`` says
    whether it is one of the first. File names only, never paths: the record is copied into
    workflow-settings.json and the run manifest, which travel with the results.
    """
    rows = [entry for entry in entries if isinstance(entry, Mapping)]
    result: dict[str, Any] = {"schema": DATA_TYPE_SCHEMA, "inputs": len(rows), "levels": {}, "warnings": []}
    for name, level in DATA_TYPE_LEVELS:
        default = str((defaults or {}).get(name) or DATA_TYPE_DEFAULT)
        counts = {"recorded": 0, "unresolved": 0, "unrecorded": 0, "not_applicable": 0}
        by_value: dict[str, list[str]] = {}
        bases: set[str] = set()
        delivery: dict[str, int] = {}
        unresolved_by: dict[str, int] = {}
        listed: dict[str, list[str]] = {"unresolved": [], "unrecorded": []}
        for entry in rows:
            state, value, basis, how = delivered_representation(entry, level)
            counts[state] += 1
            label = Path(str(entry.get("file") or "")).name
            if state == "recorded":
                by_value.setdefault(value, []).append(label)
                bases.add(basis)
                delivery[how] = delivery.get(how, 0) + 1
            elif state in listed:
                listed[state].append(label)
                if state == "unresolved":
                    unresolved_by[how] = unresolved_by.get(how, 0) + 1
        applicable = counts["recorded"] + counts["unresolved"] + counts["unrecorded"]
        if len(by_value) > 1:
            reason = "inputs_disagree"
        elif counts["unresolved"]:
            reason = "unresolved"
        elif counts["unrecorded"]:
            reason = "unrecorded"
        elif not applicable:
            reason = "no_input_at_level"
        else:
            reason = "all_inputs_agree"
        decided = next(iter(by_value)) if reason == "all_inputs_agree" else None
        if decided is None:
            basis = "default"
        elif bases == {"raw_header"}:
            basis = "raw_header"
        elif bases == {"delivered_centroid"}:
            basis = "delivered_centroid"
        else:
            basis = "raw_header_and_delivered_centroid"
        result["levels"][name] = {
            "decided_data_type": decided,
            "data_type": decided or default,
            "basis": basis,
            "decided": decided is not None,
            "reason": reason,
            "default": default,
            "inputs_with_level": applicable,
            "recorded": {value: len(files) for value, files in sorted(by_value.items())},
            "delivery": dict(sorted(delivery.items())),
            "unresolved": counts["unresolved"],
            "unrecorded": counts["unrecorded"],
            "unresolved_by": dict(sorted(unresolved_by.items())),
            "not_applicable": counts["not_applicable"],
            "example_files": {
                **{value: sorted(files)[:DATA_TYPE_EXAMPLE_FILES] for value, files in sorted(by_value.items())},
                **{state: sorted(files)[:DATA_TYPE_EXAMPLE_FILES] for state, files in listed.items() if files},
            },
        }
        label = name.upper()
        if reason == "inputs_disagree":
            split = ", ".join(f"{value} {len(files)}" for value, files in sorted(by_value.items()))
            result["warnings"].append(
                f"{label} data type: the inputs deliver different spectra to MS-DIAL ({split} of "
                f"{applicable}); the run keeps the default {default}. Which inputs deliver which is listed "
                f"under levels.{name}."
            )
        elif reason == "unresolved":
            causes = ", ".join(f"{cause} {count}" for cause, count in sorted(unresolved_by.items()))
            result["warnings"].append(
                f"{label} data type: for {counts['unresolved']} of {applicable} inputs the record cannot tell "
                f"whether MS-DIAL receives centroid or profile spectra ({causes}); the run keeps the default "
                f"{default}."
            )
        elif reason == "unrecorded":
            result["warnings"].append(
                f"{label} data type: the raw headers of {counts['unrecorded']} of {applicable} inputs do not "
                f"record whether the spectra are centroid or profile; the run keeps the default {default}."
            )
    for name, _level in DATA_TYPE_LEVELS:
        result[f"{name}_data_type"] = result["levels"][name]["data_type"]
        result[f"{name}_data_type_basis"] = result["levels"][name]["basis"]
    result["disagreement"] = any(item["reason"] == "inputs_disagree" for item in result["levels"].values())
    return result


# ------------------------------------------------------------------------------------------------------
# The disposition
# ------------------------------------------------------------------------------------------------------

DISPOSITION_SCHEMA = "msdial-campaign-disposition.v1"
# The warning a unit carries where the lease inferred which declared raw file an input is (an archive member
# that carries the name behind a prefix, or shares its leading identifier; repository_reanalysis's
# _member_name_pairings). The run manifest's warnings and the attribute stage carry it too.
INFERRED_PAIRING_WARNING = "input_names_paired_by_inference"
# UNATTRIBUTED MEMBERS (user decision, 2026-10-07). In a unit whose Catalog declared no inputs and whose download is
# scoped to it alone (unit_files, or every bundle URL with shared_unit_count 1), an analysable archive member that
# no sample row pairs with, exactly or by a rule, is an input all the same: unattributed, and always on record.
# repository_reanalysis._unattributed_members decides which; the lineage row says so (name_pairing.paired_by), the
# manifest lists them (unattributed_members), and every disposition and CSV of the unit carries the warning.
UNATTRIBUTED_MEMBER_PAIRING = "unattributed_member"
UNATTRIBUTED_MEMBERS_WARNING = "unattributed_members_included"
UNATTRIBUTED_MEMBERS_RULE = "unit_scoped_archive_2026_10_07"
# The Class an unattributed input's CSV row takes where the unit's Class is no abstention (where it is, the
# abstention's one Class, "All").
UNATTRIBUTED_CLASS = "Unattributed"
# COPIES IN A DECLARED ARCHIVE (user decision, 2026-10-15: "1つだけで良いと思っています"). The folders inside one declared
# per-sample archive (MB-POST's per-sample zips) are copies of its sample's one acquisition: the lease's one encoding
# rule uses one and leaves the others unused, on record (manifest.declared_archive_inputs copies_unused and
# copy_rule; repository_reanalysis._another_encoding_beside). Every lease, disposition and CSV record of such a unit
# carries this warning, and the disposition's detail names the archive, the copy used and the copies left.
DECLARED_ARCHIVE_COPIES_WARNING = "declared_archive_copies_unused"
DISPOSITIONS = ("run", "skip", "exclude", "split")
# HEADER FIRST (user decision, 2026-10-06). A file whose header was read, that has MS2, and whose header gives
# one of these runs as its header says, whatever the unit declares and whatever confidence the extractor gave:
# that confidence is a constant per branch of its classifier (0.75 for every DDA read without an isolation
# width), not a measured probability, and a declaration is a keyword match over the repository's text. A header
# that gives none of these nor a targeted method (Unknown) is excluded, declared unit or not.
HEADER_RUN_METHODS = ("DDA", "DIA", "AIF", "SWATH")
_DECLARED_MODES = {"DDA", "DIA", "AIF", "SWATH"}
# Declared acquisitions this campaign does not run, by the name the header uses. They are declarations all
# the same: the Catalog's and Interactive's own inference write them. A header that was read decides over one
# as over any other declaration; where no header could be read, the unit is taken at it and excluded.
_DECLARED_OUT_OF_SCOPE = {"PRM": "PRM", "SRM": "SRM", "MRM": "MRM", "SIM": "SIM", "FULLSCAN": "FullScan"}
# A unit declared DIA or AIF (the Catalog folds SWATH into DIA) does not fold its MS1-only inputs into a DDA run
# its headers make of it: until the extractor recognises all-ion data exported as MS1 scans (bbCID, MSe), an
# MS1-only file there may be exactly that, and DDA processing would take its fragments for MS1 features.
_DECLARED_DIA_FAMILY = {"DIA", "AIF", "SWATH"}
MS1_ONLY_IN_DECLARED_DIA_UNIT = "ms1_only_in_declared_dia_unit"
# An MS1-only input whose header nonetheless gives SWATH or AIF is never folded into DDA, which its header
# contradicts and the execution gate refuses. None of the per-file records on disk on 2026-10-06 is one.
MS1_ONLY_HEADER_CONTRADICTS_DDA = "ms1_only_header_contradicts_dda"
# Where a declared acquisition mode came from, recorded beside every header that decided over it
# (declared_acquisition_source, and declaration_source in each declared_vs_header entry):
# - catalog_keyword_inference: the Catalog handoff's technical_settings.acquisition_mode. The handoff names no
#   source for it, and the Catalog writes it only by keyword matching: adapters/common.py infer_acquisition over
#   the assay's text (the first of MRM, SRM, SIM, AIF, DIA, DDA it finds), or normalize._normalize_acquisition
#   over a sample attribute every row shares. It is no structured repository field;
# - split_part: the mode a split wrote for its part (split_from.acquisition_mode), from its parent's headers;
# - curated_selection_files: DDA for a run the unit's triage calls "mixed" and whose every kept file it gives as DDA or
#   MS1 (0.5.90; applied_technical.acquisition_mode_from_files counts them), whatever the Catalog's keyword is;
# - unattributed: anything else; the record does not say where the mode came from.
DECLARATION_SOURCES = ("catalog_keyword_inference", "split_part", "curated_selection_files", "unattributed")
# A split part declares the mode the split wrote for it, from its parent's headers. What its parent's repository
# record declared is recorded beside it (split_from.parent_declared_acquisition_mode, from 0.5.29; read from the
# parent manifest for a part split before that), and a part whose parent was declared DIA, AIF or SWATH keeps
# its MS1-only inputs out of a DDA run as its parent would: a part split before 0.5.29 may carry such inputs,
# folded into its DDA part by the rule of the time.
SPLIT_PARENT_DECLARED_FIELD = "parent_declared_acquisition_mode"
_POLARITIES = {"Positive", "Negative"}
_SWITCHING = {"PolaritySwitching", "MixedFunctions"}
# A VENDOR COMPANION THE CONSOLE NEEDS (user decision, 2026-10-29). The Console reads a SCIEX .wiff only with its
# x.wiff.scan beside it, and Interactive's run validation refuses the analysis without it ("WIFF.SCAN is not
# accessible next to ..."; workflow.validate_state). MB-POST MPST000063 deposited 20 .wiff and no .wiff.scan: the
# extractor read the .wiff headers and split the unit, and each part then failed at its diagnostic start, retried.
# Such an input is excluded here with reason vendor_companion_missing and the companion's name, and a unit left with
# none is excluded. Only that pair: it is the one the validation, and so the Console, holds an input to.
VENDOR_COMPANION_MISSING = "vendor_companion_missing"
REQUIRED_VENDOR_COMPANIONS = {".wiff": ".wiff.scan"}


def missing_vendor_companion(path: str) -> str:
    """The name of the companion the Console needs beside this input and does not find there; "" for none."""
    text = str(path).rstrip("\\/")
    for suffix, companion in REQUIRED_VENDOR_COMPANIONS.items():
        if text.casefold().endswith(suffix) and Path(text).is_file():
            needed = Path(text[: -len(suffix)] + companion)
            return "" if needed.is_file() else needed.name
    return ""


# A FILE NAME'S POLARITY (user decision, 2026-10-29; FILE_NAME_POLARITY_RULE), held identical in Interactive
# (raw_metadata_preflight.py) and the gate. Read only for an input whose raw header could not be read
# (unsupported_format: the pinned extractor opens no ZenoTOF .wiff2), in a unit whose declaration names no single
# polarity. The base name decides: a whole token pos, positive, neg or negative (between _ - . and spaces), or
# ESI+ / ESI- / (+) / (-) with no letter after the sign (ESI-MS, ESI-QTOF name an ion source, not a polarity). A
# pos/neg token beside a control or ctrl token names a sample (Neg_Ctrl_1), not a polarity; a QC or blank injection
# keeps its polarity (QC_pos_01). A name that states both polarities, or neither, states none. A folder between the
# unit's data root and the file (``root``) that states the opposite polarity makes the name state none, with both
# tokens on record (POS/ER_neg_01.wiff2); one that states the same polarity is recorded beside it.
FILE_NAME_POLARITY_RULE = "unreadable_header_polarity_from_file_name_2026_10_29"
FILE_NAME_POLARITY_TOKENS = {"pos": "Positive", "positive": "Positive", "neg": "Negative", "negative": "Negative"}
FILE_NAME_POLARITY_SIGNS = r"(?<![A-Za-z0-9])ESI\s*([+-])(?![A-Za-z])|\(([+-])\)(?![A-Za-z])"
FILE_NAME_POLARITY_EXEMPTING = frozenset({"control", "ctrl"})
_FILE_NAME_POLARITY_SIGNS = re.compile(FILE_NAME_POLARITY_SIGNS, re.IGNORECASE)
_FILE_NAME_TOKEN_SPLIT = re.compile(r"[_\-. ]+")
_FILE_NAME_SUFFIXES = (".wiff2", ".wiff", ".mzml", ".mzxml", ".raw", ".lcd", ".d", ".abf", ".cdf")


def _polarity_tokens(text: str) -> dict[str, str]:
    """{polarity: the first token that states it} in one name or folder name, by FILE_NAME_POLARITY_RULE's tokens."""
    found: dict[str, str] = {}
    for match in _FILE_NAME_POLARITY_SIGNS.finditer(text):
        sign = match.group(1) or match.group(2)
        found.setdefault("Positive" if sign == "+" else "Negative", match.group(0))
    tokens = [token for token in _FILE_NAME_TOKEN_SPLIT.split(_FILE_NAME_POLARITY_SIGNS.sub(" ", text)) if token]
    folded = [token.casefold() for token in tokens]
    for index, token in enumerate(folded):
        polarity = FILE_NAME_POLARITY_TOKENS.get(token)
        if polarity is None:
            continue
        if any(neighbour in FILE_NAME_POLARITY_EXEMPTING for neighbour in folded[max(index - 1, 0):index + 2]):
            continue
        found.setdefault(polarity, tokens[index])
    return found


def file_name_polarity_reading(path: object, root: object = "") -> dict[str, object]:
    """What FILE_NAME_POLARITY_RULE reads of a path: {"polarity": "Positive", "Negative" or "", "token": the name's
    token, "folder_token": a folder's token stating the same polarity, "conflict": the tokens that leave it unresolved}.
    ``root`` is the unit's data root; only folders below it are read, and none where the path is not under it."""
    text = str(path or "").replace("\\", "/").rstrip("/")
    parts = [part for part in text.split("/") if part]
    name = parts[-1] if parts else ""
    for suffix in _FILE_NAME_SUFFIXES:
        if name.casefold().endswith(suffix):
            name = name[: -len(suffix)]
            break
    folders: list[str] = []
    base = str(root or "").replace("\\", "/").rstrip("/")
    if base and text.casefold().startswith(base.casefold() + "/"):
        folders = [part for part in text[len(base) + 1:].split("/") if part][:-1]
    stated = _polarity_tokens(name)
    reading: dict[str, object] = {"polarity": "", "token": "", "folder_token": "", "conflict": []}
    if len(stated) != 1:
        if len(stated) > 1:
            reading["conflict"] = sorted(stated.values())
        return reading
    ((polarity, token),) = stated.items()
    same = ""
    for folder in folders:
        found = _polarity_tokens(folder)
        opposite = [value for key, value in found.items() if key != polarity]
        if opposite:
            reading["conflict"] = [opposite[0], token]
            return reading
        same = same or found.get(polarity, "")
    reading.update(polarity=polarity, token=token, folder_token=same)
    return reading


def file_name_polarity(path: object, root: object = "") -> tuple[str, str] | None:
    """(polarity, the token that states it) from a path's base name, or None where it states none, both, or a folder
    below ``root`` states the opposite (file_name_polarity_reading)."""
    reading = file_name_polarity_reading(path, root)
    return (str(reading["polarity"]), str(reading["token"])) if reading["polarity"] else None

# Where an input's polarity came from, where it is not its header's or the unit's single declared polarity.
POLARITY_SOURCE_FILE_NAME = "file_name"
# UNTARGETED BY THE DECLARED ACQUISITION (user decision, 2026-10-29). A unit that runs on its declaration because no
# input's header could be read (acquisition_declared_only), and declares DDA, DIA, AIF or SWATH, is untargeted: those
# modes are an MS1 survey with product-ion spectra, untargeted by definition in this campaign's scope (targeted is
# MRM, SRM, SIM or PRM). Recorded as the header path records its inference, never as a declaration; a declared
# untargeted false still excludes, and an undeclared acquisition still skips.
UNTARGETED_FROM_DECLARED_ACQUISITION = "untargeted_inferred_from_declared_acquisition"
UNTARGETED_DECLARED_MODES = frozenset({"DDA", "DIA", "AIF", "SWATH"})
# The same definition where a person decided the acquisition of a file whose header was read and gave Unknown
# (person_acquisition): the header shows MS1 and MS2, and the person's DDA, SWATH or AIF stands for the type the
# header does not give. Recorded under its own name, because the headers alone do not show it. Never where the
# repository's own record names an acquisition outside UNTARGETED_REPOSITORY_MODES, or the study's own text a targeted
# method (targeted_method_words): a person who says that a file holds DDA scans has not said that the study is
# untargeted. That record is the Catalog handoff's, since in a curated unit
# the triage's mode stands in the project's (repository_acquisition_mode).
UNTARGETED_FROM_PERSON_ACQUISITION = "untargeted_inferred_from_person_decided_acquisition"
# The names the Catalog gives an acquisition that say nothing of a targeted method, and no name at all. Any other name
# (PRM, MRM, SRM, SIM, 'Targeted', or one nobody has met) leaves untargeted unresolved.
UNTARGETED_REPOSITORY_MODES = frozenset({"", "unknown", "dda", "dia", "aif", "swath", "fullscan"})
POLARITY_FROM_FILE_NAME_WARNING = "polarity_inferred_from_file_name"
# POLARITY-SPLIT CHILDREN (0.5.70; author's decision of 2026-11-19). A unit whose files were each acquired with polarity
# switching is analysed twice, once per polarity: two curated selections over the same files, each carrying
# polarity_split (curated_selection.polarity_split_of). In such a child a header of both polarities (PolaritySwitching,
# MixedFunctions) is the child's polarity, since MS-DIAL 5 reads only the scans whose polarity is the project's ion
# mode, and a header of the other polarity alone is refused for this child: the file has no scans to read.
POLARITY_SPLIT_NO_SCANS = "polarity_split_no_scans_of_child_polarity"
POLARITY_SOURCE_POLARITY_SPLIT = "polarity_split"
# The extractor records one polarity, one acquisition and one set of MS levels per file
# (RawMetadataInference.SetPolarity says only that both polarities occur), so a switching file's MS1 and product-ion
# scans, and its acquisition, are the whole file's, not its polarity's: recorded on each such assignment.
POLARITY_SPLIT_SCAN_BASIS = "whole_file_header"
_SEPARATION_NAMES = {
    "LiquidChromatography": "LC-MS",
    "GasChromatography": "GC-MS",
    "DirectInfusion": "DI-MS",
    "CapillaryElectrophoresis": "CE-MS",
}
# File-level reasons that mean "out of scope" when every input has one; the others mean "unresolved".
_OUT_OF_SCOPE_FILE_REASONS = (
    "ion_mobility_out_of_scope",
    VENDOR_COMPANION_MISSING,
    "acquisition_out_of_scope:",
    "polarity_switching",
    POLARITY_SPLIT_NO_SCANS,
    "conversion_required",
    "ms1_only_beside_dia",
    MS1_ONLY_IN_DECLARED_DIA_UNIT,
    MS1_ONLY_HEADER_CONTRADICTS_DDA,
)
# File-level reasons that do not stand on their own while an input's acquisition is unresolved: an MS1-only
# input is out of scope only because no runnable MS2 input is beside it, and an unresolved input may be exactly
# that once its header is read.
_DEPENDS_ON_THE_UNIT_FILE_REASONS = (
    "acquisition_out_of_scope:FullScan",
    "ms1_only_beside_dia",
    MS1_ONLY_IN_DECLARED_DIA_UNIT,
    MS1_ONLY_HEADER_CONTRADICTS_DDA,
)
_UNIT_REASON_FOR_FILE_REASON = {
    "polarity_switching": "polarity_switching_out_of_scope",
    "raw_header_unsupported_format": "raw_header_unreadable",
}
# A per-file record written before a preflight recorded formats and flags (Interactive 0.5.16 and earlier,
# one extractor process per unit) has acquisition_mode, polarity and ms_levels, and none of these.
_CURRENT_PER_FILE_FIELD = "header_console_acquisition_type"


def _entry_format(path: str, entry: Mapping[str, Any]) -> str:
    """The input's format as its preflight recorded it, or, for a record that names none, from the disk."""
    return str(entry.get("format") or "") or input_format(path)


def _entry_flag(entry: Mapping[str, Any], name: str, level: int) -> bool | None:
    """has_ms1 or has_ms2 as recorded, or read from ms_levels where the record has only those."""
    value = entry.get(name)
    if isinstance(value, bool):
        return value
    levels = entry.get("ms_levels")
    if isinstance(levels, dict):
        levels = levels.get("value")
    found = {int(item) for item in levels if str(item).isdigit()} if isinstance(levels, list) else set()
    return level in found if found else None


def declared_technical(project: Mapping[str, Any] | None) -> dict[str, Any]:
    """The four technical facts a unit's repository record declares, as the disposition reads them."""
    project = project or {}
    from .campaign_separation import RESULT

    separation = "Unknown" if RESULT in (project.get("repository_metadata") or {}) else project.get("separation")
    untargeted = project.get("untargeted")
    return {
        "acquisition_mode": str(project.get("acquisition_mode") or "Unknown"),
        "ion_mode": str(project.get("ion_mode") or "Unknown"),
        "separation": str(separation or "Unknown"),
        "untargeted": untargeted if isinstance(untargeted, bool) else None,
    }


def _polarity_split(manifest: Mapping[str, Any]) -> dict[str, Any] | None:
    """The curated selection's validated polarity_split the unit was planned with (0.5.70), or None."""
    from .curated_selection import curated_block

    split = (curated_block(manifest) or {}).get("polarity_split")
    return dict(split) if isinstance(split, dict) else None


def _is_out_of_scope(reason: str) -> bool:
    return any(
        reason == item or (item.endswith(":") and reason.startswith(item)) for item in _OUT_OF_SCOPE_FILE_REASONS
    )


def entry_header_console(entry: Mapping[str, Any]) -> str | None:
    """The Console type one input's header alone gives, as its per-file record carries it."""
    if _CURRENT_PER_FILE_FIELD in entry:
        value = entry.get(_CURRENT_PER_FILE_FIELD)
        return str(value) if value else None
    # A record that predates it recorded no isolation either: DIA stays unresolved there.
    return header_console_acquisition_type(str(entry.get("acquisition_mode") or "").strip(), None)[0]


def declaration_source(manifest: Mapping[str, Any], declared: Mapping[str, Any]) -> str:
    """Where the unit's declared acquisition mode came from (DECLARATION_SOURCES), or "" where none is declared."""
    mode = str(declared.get("acquisition_mode") or "").strip().casefold()
    if mode in {"", "unknown"}:
        return ""
    split = manifest.get("split_from")
    if isinstance(split, Mapping) and str(split.get("acquisition_mode") or "").strip().casefold() == mode:
        return "split_part"
    from .curated_selection import ACQUISITION_FROM_FILES, TRIAGE_FILES_DECLARATION, curated_block

    applied = (curated_block(manifest) or {}).get("applied_technical")
    if (isinstance(applied, Mapping) and applied.get(ACQUISITION_FROM_FILES)
            and str(applied.get("acquisition_mode") or "").strip().casefold() == mode):
        return TRIAGE_FILES_DECLARATION
    project = manifest.get("project")
    metadata = project.get("repository_metadata") if isinstance(project, Mapping) else None
    handoff = metadata.get("catalog_handoff") if isinstance(metadata, Mapping) else None
    settings = handoff.get("technical_settings") if isinstance(handoff, Mapping) else None
    if isinstance(settings, Mapping) and str(settings.get("acquisition_mode") or "").strip().casefold() == mode:
        return "catalog_keyword_inference"
    return "unattributed"


def repository_acquisition_mode(manifest: Mapping[str, Any]) -> str | None:
    """The acquisition mode the repository's own record gives the unit (the Catalog handoff's technical_settings), ''
    where it gives none, or None where no such record is on the manifest. A curated selection replaces the project's
    acquisition_mode with its triage's, and leaves this one as it was."""
    project = manifest.get("project")
    metadata = project.get("repository_metadata") if isinstance(project, Mapping) else None
    handoff = metadata.get("catalog_handoff") if isinstance(metadata, Mapping) else None
    settings = handoff.get("technical_settings") if isinstance(handoff, Mapping) else None
    return str(settings.get("acquisition_mode") or "").strip() if isinstance(settings, Mapping) else None


# The Catalog has no name for a targeted method: a PRM study's acquisition is Unknown there, and only the study's text says
# what it is. The campaign gate (ELIG-1) holds the same words.
TARGETED_TEXT_FIELDS = ("title", "description", "unit_attributes")
_TARGETED_METHOD = re.compile(
    r"(?i:(?<!non-)(?<!non )(?<!un-)(?<!not )\b(?:pseudo|semi|quasi)?targeted\b)"
    r"|\b[a-zA-Z]{0,2}(?:PRM|MRM|SIM)s?\b"
    r"|(?<!NIST )\bSRMs?\b(?![\s-]*\d)"
    r"|(?i:\b(?:parallel|multiple|selected|selective|single)[\s-]+(?:reaction|ion)[\s-]+monitoring\b)"
)


def targeted_method_words(handoff: Mapping[str, Any] | None) -> list[str]:
    """The words with which a study's own text (TARGETED_TEXT_FIELDS of its Catalog handoff) names a targeted method.

    Untargeted and non-targeted are not such words, and neither is SRM with a number, the reference materials' name.
    'Targeted' counts whatever it stands beside: a study of both kinds, or one of targeted drugs, needs a person."""
    def texts(value: object) -> list[str]:
        if isinstance(value, Mapping):
            return [text for item in value.values() for text in texts(item)]
        if isinstance(value, (list, tuple)):
            return [text for item in value for text in texts(item)]
        return [value] if isinstance(value, str) else []

    fields = [handoff.get(name) for name in TARGETED_TEXT_FIELDS] if isinstance(handoff, Mapping) else []
    found = (match.group(0) for text in texts(fields)
             for match in _TARGETED_METHOD.finditer(re.sub("[\u2010-\u2015\u2212]", "-", text)))
    return list(dict.fromkeys(found))


def split_parent_declared_mode(manifest: Mapping[str, Any]) -> str:
    """The acquisition mode a split part's parent declared, as its split recorded it; "" where none is recorded."""
    split = manifest.get("split_from")
    if not isinstance(split, Mapping):
        return ""
    return str(split.get(SPLIT_PARENT_DECLARED_FIELD) or "").strip()


def decide_disposition(
    manifest: Mapping[str, Any],
    declared: Mapping[str, Any] | None = None,
    extractor: Mapping[str, Any] | None = None,
    decided_at: str | None = None,
    parent_declared: str | None = None,
    multi_energy_aif_console: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """_decide_disposition_from_headers, and then the curated selection's header reconciliation (0.5.69).

    A unit held to a triage (project.repository_metadata.curated_selection) records on its disposition how each
    inspected input's header compares with what the triage said of it (curated_selection_reconciliation). Where any
    disagrees, the disposition is a skip that holds, with the reason triage_header_disagreement and no assignments
    (curated_selection.apply_reconciliation): neither the triage nor the header wins silently, and every caller that
    decides a disposition - the preflight, a recheck, a split - decides it so. Without a curated selection the
    disposition is exactly the header decision's.

    A unit the cross-unit check refused (cross_unit_attribution verdict refused) is held the same way, with the
    refusal's codes (curated_selection.apply_cross_unit_hold), until a fresh cross-unit check passes it. Never raises;
    changes nothing.
    """
    from .curated_selection import apply_cross_unit_hold, apply_reconciliation

    disposition = _decide_disposition_from_headers(
        manifest,
        declared=declared,
        extractor=extractor,
        decided_at=decided_at,
        parent_declared=parent_declared,
        multi_energy_aif_console=multi_energy_aif_console,
    )
    return apply_cross_unit_hold(manifest, apply_reconciliation(manifest, disposition))


def _decide_disposition_from_headers(
    manifest: Mapping[str, Any],
    declared: Mapping[str, Any] | None = None,
    extractor: Mapping[str, Any] | None = None,
    decided_at: str | None = None,
    parent_declared: str | None = None,
    multi_energy_aif_console: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """What a campaign does with a unit, from its recorded preflight. Never raises; changes nothing.

    Returns the campaign_disposition record (msdial-campaign-disposition.v1), plus ``assignments``: for
    each input that would run, its Console acquisition type, polarity and the basis of the type. The
    caller strips ``assignments`` before persisting and applies them to the per-file records.

    WHAT THE LEASE ITSELF KEPT OUT of the input candidates (excluded_input_candidates: an mzXML whose
    conversion failed, or whose scans contradict the polarity the unit declares, an mzML whose arrays
    RawDataHandler cannot decode) is listed first among the excluded inputs of every disposition, with the
    lease's reason. The Catalog declared it, and a declared input that is no candidate is accounted for only
    through the binding disposition's excluded_inputs (the gate's INP-1): without it, one file that failed
    its conversion would stop the rest of a declared unit. It decides nothing about the unit; what remains
    is decided below as before.

    CID/HCD ONLY (user decision, 2026-10-29). A campaign lease keeps out an input whose file name or header names
    another fragmentation method (fragmentation_not_cid_hcd, fragmentation.py), as one of those. Where that leaves no
    input, the unit is excluded for it, or skipped where another input was kept out for a reason that is not out
    of scope.

    ONE POLARITY PER ANALYSIS (user decision, 2026-10-29: a unit whose repository record says Both is admitted). Each
    input's polarity is its header's, and inputs that differ in it split the unit; an input whose scans switch
    polarity is excluded (polarity_switching: unresolved mixed polarity is outside the campaign's scope), and one
    whose header gives none, in a unit that declares no single polarity, as polarity_unresolved; the rest runs.

    THE ACQUISITION OF EACH FILE (user decision, 2026-10-06) is its header's wherever its header was read:
    one with MS2 whose header gives DDA, DIA, AIF or SWATH runs as that, over any declaration and at any
    extractor confidence, and declared_vs_header records each declaration it contradicted with its source
    (declaration_source); one whose header gives Unknown is excluded as acquisition_unresolved, declared
    unit or not. The declaration decides only a unit none of whose headers could be read
    (acquisition_declared_only), and SWATH or AIF for a DIA header whose isolation settles neither. MS1-only
    files are folded into a DDA run as before, except in a unit declared DIA or AIF, where they are
    excluded as ms1_only_in_declared_dia_unit; a split part is held to its parent's declaration there
    (``parent_declared``, else split_parent_declared_mode), since its own is the mode its split wrote.

    A header that contradicted the declaration is reported as having overridden it (the warning
    acquisition_header_overrides_declaration, and the detail) only for a file that reaches the run; one
    excluded after its header was taken (dia_scheme_unresolved, product_ion_only, polarity) is recorded in
    declared_vs_header as excluded, with its reason. A unit nothing of which runs, with an input whose
    acquisition is unresolved, is skipped as acquisition_unresolved, not excluded, where every other input is
    out of scope only for want of a runnable MS2 input beside it (MS1-only inputs).

    AIF AS SWATH (user decision, 2026-10-07; AIF_AS_SWATH_RULE). A single distinct MS2 energy over the run
    inputs runs the unit as SWATH, whether typed by headers or a person's answer. Multiple
    energies require #825; missing energies or an incapable Console still hold the unit, with no assignment.
    A split unit's parts are decided separately, and each input uses only its own energy set.

    MULTI-ENERGY AIF WITH #825 (AIF_MULTI_CE_RULE). ``multi_energy_aif_console`` is the probe of the configured
    Console (workflow.multi_energy_aif_console); every AIF unit's disposition records it as given. Where it shows
    #825 (multi_energy_aif_ready), more than one energy runs the unit as AIF instead of holding it, recorded as
    aif_multi_ce_run (the energies and the rule) beside the probe, and on each assignment as basis AIF_MULTI_CE_BASIS.
    #825 chooses among the energies of one file, never across files, so each file is processed with its own
    per-file representative collision energy. Inputs whose energies differ from one another run so as well (user
    decision, 2026-10-08), on record: the warning AIF_CE_SETS_DIFFER_RECORDED, aif_multi_ce_run's
    energy_sets_differ and collision_energy_sets, and aif_collision_energies_by_input. One energy shared by every
    input runs as SWATH and an unrecorded energy holds, with that Console as without it. None, or a probe without
    the marker, decides as before #825.
    """
    def mapping(value: Any) -> dict[str, Any]:
        return value if isinstance(value, dict) else {}

    preflight = mapping(manifest.get("raw_metadata_preflight"))
    summary = mapping(preflight.get("summary"))
    coverage = mapping(summary.get("coverage"))
    declared = dict(declared or preflight.get("declared") or declared_technical(manifest.get("project")))
    from . import campaign_separation

    separation_record = None
    separation_refused = False
    try:
        separation_record = campaign_separation.recorded(manifest)
    except (ValueError, TypeError, AttributeError):
        separation_refused = True
    declared_source = declaration_source(manifest, declared)
    parent_mode = str(parent_declared if parent_declared is not None else split_parent_declared_mode(manifest)).strip()
    identity = dict(extractor or preflight.get("extractor") or {})
    reasons: list[str] = []
    warnings: list[str] = []
    excluded: list[dict[str, str]] = []
    lease_excluded = [
        {"path": str(item["path"]), "reason": str(item.get("reason") or "")}
        for item in manifest.get("excluded_input_candidates") or []
        if isinstance(item, dict) and str(item.get("path") or "").strip()
    ]
    detail: list[str] = []
    disagreements: list[dict[str, Any]] = []
    assignments: dict[str, dict[str, Any]] = {}
    from .person_acquisition import (
        BASIS as PERSON_BASIS, KEY_BASIS as PERSON_KEY_BASIS, REQUEST_FIELD as PERSON_REQUEST_FIELD,
        RESULT_FIELD as PERSON_RESULT_FIELD, RULE as PERSON_RULE, relative_key, validate_request,
    )

    curated = mapping(mapping(mapping(manifest.get("project")).get("repository_metadata")).get("curated_selection"))
    person_request = curated.get(PERSON_REQUEST_FIELD)
    person_decisions: dict[str, dict[str, Any]] = {}
    person_applied: dict[str, dict[str, Any]] = {}
    person_refused: list[dict[str, str]] = []
    person_error = ""
    if person_request is not None:
        try:
            if curated.get("standing") != "accepted_decision":
                raise ValueError("Person acquisition decisions require the approved revised triage")
            person_decisions = validate_request(person_request, str(curated.get("triage_sha256") or ""))
        except (ValueError, TypeError) as error:
            person_error = str(error)
    # Each input whose polarity was read from its file name (FILE_NAME_POLARITY_RULE): recorded in the disposition,
    # on its assignment, and, for a split part, carried from its parent's split (manifest polarity_inferences).
    polarity_inferences: list[dict[str, Any]] = []
    # The untargeted inference a unit that runs on its declaration alone carries (UNTARGETED_FROM_DECLARED_ACQUISITION).
    untargeted_inference: dict[str, Any] = {}

    def warn(code: str) -> None:
        if code and code not in warnings:
            warnings.append(code)

    # Which declared raw file an input is was inferred for some input (a prefixed member name, or a leading
    # identifier: the lease's name_pairing). The user decided on 2026-10-06 that this is always left on record,
    # so every disposition of such a unit carries it, whatever else it decides.
    lineage = mapping(manifest.get("input_lineage"))
    lineage_rows = [
        row for row in [*(lineage.get("rows") or []), *(lineage.get("excluded") or [])] if isinstance(row, dict)
    ]
    if INFERRED_PAIRING_WARNING in (manifest.get("warnings") or []) or any(
        row.get("name_pairing") and mapping(row.get("name_pairing")).get("paired_by") != UNATTRIBUTED_MEMBER_PAIRING
        for row in lineage_rows
    ):
        warn(INFERRED_PAIRING_WARNING)
    # Archive members no sample row pairs with, included as unattributed inputs (2026-10-07): always on record.
    if UNATTRIBUTED_MEMBERS_WARNING in (manifest.get("warnings") or []) or any(
        mapping(row.get("name_pairing")).get("paired_by") == UNATTRIBUTED_MEMBER_PAIRING for row in lineage_rows
    ):
        warn(UNATTRIBUTED_MEMBERS_WARNING)
    # A declared per-sample archive that held its sample in several folders, which are copies: the lease used one and
    # left the others unused (2026-10-15). Always on record, by name, whatever the disposition decides.
    copied = [
        item for item in manifest.get("declared_archive_inputs") or []
        if isinstance(item, dict) and item.get("copies_unused")
    ]
    if copied or DECLARED_ARCHIVE_COPIES_WARNING in (manifest.get("warnings") or []):
        warn(DECLARED_ARCHIVE_COPIES_WARNING)
    for item in copied[:5]:
        detail.append(
            f"The declared archive {item.get('declared_path')} held its sample's file in more than one folder; the "
            "folders inside one per-sample archive are copies (user decision 2026-10-15), so "
            + (", ".join(str(path) for path in item.get("inputs") or []) or "one of them")
            + " is used and "
            + ", ".join(str(path) for path in item.get("copies_unused") or [])
            + " left unused."
        )
    if len(copied) > 5:
        detail.append(f"{len(copied) - 5} more declared archive(s) had copies left unused (declared_archive_inputs).")

    def polarity_split_record() -> dict[str, Any]:
        """What a polarity_split child's disposition records: the split, its inputs of both polarities run as the
        child's, those refused for it, and the basis of their scan levels (POLARITY_SPLIT_SCAN_BASIS)."""
        return {
            **(_polarity_split(manifest) or {}),
            "switching_inputs": sorted(
                str(item["path"]) for item in assignments.values()
                if item.get("polarity_source") == POLARITY_SOURCE_POLARITY_SPLIT
            ),
            "refused_inputs": sorted(str(item["path"]) for item in excluded if item["reason"] == POLARITY_SPLIT_NO_SCANS),
            "scan_basis": POLARITY_SPLIT_SCAN_BASIS,
        }

    def result(disposition: str, split_key: dict[str, Any] | None = None, **extra: Any) -> dict[str, Any]:
        settle_overrides(disposition)
        note_fallbacks_not_taken()
        return {
            "schema": DISPOSITION_SCHEMA,
            "disposition": disposition,
            "reasons": list(dict.fromkeys(reasons)),
            "warnings": warnings,
            "excluded_inputs": [*lease_excluded, *excluded],
            "split_key": split_key,
            "decided_at": decided_at or _now(),
            "extractor": {
                "sha256": str(identity.get("sha256") or identity.get("binary_sha256") or ""),
                "inventory_sha256": str(identity.get("inventory_sha256") or ""),
                "provenance_status": str(identity.get("provenance_status") or ""),
                "pinned": bool(identity.get("pinned")),
            },
            "declared": declared,
            "declared_acquisition_source": declared_source,
            **({campaign_separation.RESULT: separation_record} if separation_record else {}),
            **({"split_parent_declared_acquisition_mode": parent_mode} if parent_mode else {}),
            "declared_vs_header": disagreements[:50],
            "detail": detail,
            **({"polarity_inferences": polarity_inferences} if polarity_inferences else {}),
            **({"polarity_split": polarity_split_record()} if _polarity_split(manifest) else {}),
            **({"untargeted_inference": dict(untargeted_inference)} if untargeted_inference else {}),
            **({PERSON_REQUEST_FIELD: person_request, PERSON_RESULT_FIELD: {
                "rule": PERSON_RULE, "key_basis": PERSON_KEY_BASIS,
                "by_input": dict(person_applied), "refused": list(person_refused),
            }} if person_request is not None else {}),
            **extra,
            "assignments": assignments,
        }

    def note_fallbacks_not_taken() -> None:
        # The lease's one encoding rule took a vendor file as readable where it read no header (no extractor at the
        # lease), and its sample has another encoding the rule ranked below it. A header this preflight cannot read
        # excludes the file, and the sample's next encoding was not taken: said here, never left for the record of
        # the choice (used: that file) to misstate.
        unused_after: dict[str, list[str]] = {}
        for row in lineage_rows:
            choice = mapping(row.get("encoding_choice"))
            later = [
                str(item.get("path") or "")
                for item in choice.get("unused") or []
                if isinstance(item, dict) and item.get("reason") in ENCODING_ORDER_REASONS
            ]
            if later:
                unused_after[file_key(str(row.get("path") or ""))] = later
        missed = [
            (item["path"], unused_after[file_key(item["path"])])
            for item in excluded
            if item["reason"] in ("raw_header_unreadable", "raw_header_unsupported_format")
            and file_key(item["path"]) in unused_after
        ]
        if not missed:
            return
        warn(ENCODING_FALLBACK_NOT_TAKEN_WARNING)
        detail.append(
            f"{len(missed)} input(s) the encoding rule used for their samples are excluded for a raw header this "
            "preflight could not read, and the next encoding of each was not taken ("
            + "; ".join(f"{Path(path).name}: next {later[0]}" for path, later in missed[:5])
            + "): the lease read no vendor header for the rule. Lease the unit again with the raw-metadata extractor "
            "configured, and the rule takes the next encoding (encoding_rule, clause 3)."
        )

    def settle_overrides(disposition: str) -> None:
        # A header decided each file it contradicted the declaration for, but the declaration was overridden
        # in what runs only where that file reaches the run: one excluded after its header was taken is
        # recorded as excluded, with its reason, and is not said to run.
        reasons_of = {file_key(item["path"]): item["reason"] for item in excluded}
        kept = 0
        dropped: dict[str, int] = {}
        for item in disagreements:
            if item.get("basis") != "header":
                continue
            reason = reasons_of.get(file_key(str(item.get("file") or "")))
            if reason is not None:
                item.update(decided="excluded", basis="excluded", excluded_reason=reason)
                dropped[reason] = dropped.get(reason, 0) + 1
            elif item.get("header") in HEADER_RUN_METHODS:
                kept += 1
        if kept:
            warn("acquisition_header_overrides_declaration")
            detail.append(
                (
                    f"{kept} input(s) run as their raw headers give, over the declared {declared_mode} "
                    if disposition in {"run", "split"}
                    else f"{kept} input(s) are taken as their raw headers give, over the declared {declared_mode}, "
                    f"though the unit does not run ({disposition}) "
                )
                + f"({declared_source}): a header that gives DDA, DIA, AIF or SWATH with MS2 decides whatever the "
                "declaration and whatever the extractor's confidence (user decision, 2026-10-06)."
            )
        if dropped:
            detail.append(
                f"{sum(dropped.values())} input(s) whose raw header contradicts the declared {declared_mode} "
                f"({declared_source}) are excluded ("
                + ", ".join(f"{reason} {count}" for reason, count in sorted(dropped.items()))
                + "); the declaration decides none of them."
            )

    carried = [
        dict(item) for item in manifest.get("polarity_inferences") or []
        if isinstance(item, dict) and item.get("polarity_source") == POLARITY_SOURCE_FILE_NAME
        and file_key(str(item.get("path") or "")) in {file_key(str(path)) for path in manifest.get("input_candidates") or []}
    ]
    if carried:
        # A part split by the polarities its parent read from file names: its declared polarity is that inference,
        # and it stays on record in every disposition of the part.
        polarity_inferences.extend(carried)
        warn(POLARITY_FROM_FILE_NAME_WARNING)
    if not preflight or not summary:
        reasons.append("raw_metadata_preflight_missing")
        detail.append("No raw-header preflight is recorded, so nothing is known from the data.")
        return result("skip")
    candidates = [str(item) for item in manifest.get("input_candidates") or [] if str(item).strip()]
    if not candidates:
        reasons.append("no_inputs")
        failed = [item for item in lease_excluded if item["reason"] == "conversion_failed"]
        contradicting = [item for item in lease_excluded if item["reason"] == "polarity_contradicts_declaration"]
        not_cid_hcd = [item for item in lease_excluded if item["reason"] == NOT_CID_HCD]
        if not_cid_hcd:
            # CID/HCD ONLY (user decision, 2026-10-29). The lease kept out every input whose file name or header
            # named another fragmentation method; where that was every input, the unit lies outside the campaign's
            # scope and is excluded, as one of ion-mobility files only is. Where another input was kept out for a
            # reason that is not out of scope, the unit is skipped with both reasons.
            reasons.append(NOT_CID_HCD)
            detail.append(
                f"{len(not_cid_hcd)} of its input(s) were kept out by its lease because their file name or header "
                "names a fragmentation method other than CID/HCD; every reference spectrum is CID/HCD-derived (user "
                "decision, 2026-10-29)."
            )
        if failed or contradicting:
            # The lease's convert stage was to write the unit's mzXML as mzML, and none is left: each conversion
            # failed, or the file's scans record the polarity opposite to the unit's declared ion mode beside
            # scans that record none, and it was excluded unconverted. Each is recorded with its error in
            # input_conversions.
            lost = []
            if failed:
                reasons.append("conversion_failed")
                lost.append(f"the conversion of its {len(failed)} mzXML file(s) to mzML failed")
            if contradicting:
                reasons.append("polarity_contradicts_declaration")
                lost.append(
                    f"{len(contradicting)} of its mzXML file(s) record the polarity opposite to its declared ion "
                    "mode in some scans and none in others, and were excluded"
                )
            detail.append(f"The unit has no input files: {'; '.join(lost)}, and no other input remains.")
        elif not not_cid_hcd:
            detail.append("The unit has no input files.")
        if not_cid_hcd and len(not_cid_hcd) == len(lease_excluded):
            detail.append("No other input remains, so the unit is excluded.")
            return result("exclude")
        return result("skip")
    if coverage.get("capped"):
        reasons.append("raw_metadata_incomplete")
        detail.append("The preflight was capped and did not attempt every input; run it over all of them.")
        return result("skip")

    # Scope that the repository record decides for the whole unit.
    if separation_refused or (separation_record and (
            declared.get("separation") != "Unknown" or person_request is not None
            or (not manifest.get("split_from") and declared.get("acquisition_mode") != "Unknown"))):
        reasons.append("person_separation_decision_refused")
        return result("skip", hold=True)
    separation = str(declared.get("separation") or "Unknown")
    observed = {
        _SEPARATION_NAMES.get(str(item), "Unknown") for item in summary.get("observed_separations") or []
    }
    if separation_record:
        # A partial summary must not conceal a contradictory individual header.
        values = [*(summary.get("observed_separations") or []), summary.get("separation")]
        values.extend(mapping(entry).get("separation") for entry in summary.get("per_file") or [])
        for value in values:
            name = str(value.get("value") if isinstance(value, Mapping) else value)
            if name in _SEPARATION_NAMES or name in _SEPARATION_NAMES.values():
                observed.add(_SEPARATION_NAMES.get(name, name))
    observed.discard("Unknown")
    if separation not in {"LC-MS", "Unknown", ""}:
        reasons.append(f"separation_out_of_scope:{separation}")
    elif separation in {"Unknown", ""}:
        # The header reports Unknown for Waters, Agilent DIA and SCIEX, so it can only add evidence where the
        # repository said nothing; it never takes LC away from a unit whose repository says LC-MS.
        if observed == {"LC-MS"}:
            warn("separation_inferred_from_headers")
        elif observed - {"LC-MS"}:
            reasons.extend(f"separation_out_of_scope:{item}" for item in sorted(observed - {"LC-MS"}))
    if declared.get("untargeted") is False:
        reasons.append("targeted_out_of_scope")
    if reasons:
        detail.append("The unit lies outside this campaign's untargeted LC-MS/MS scope.")
        return result("exclude")
    if separation_record:
        warn("separation_decided_by_person")
    elif separation in {"Unknown", ""} and not observed:
        reasons.append("separation_unresolved")
        detail.append("Neither the repository record nor any header says how the samples were separated.")
        return result("skip")

    per_file = {
        file_key(str(item.get("file") or "")): item
        for item in summary.get("per_file") or []
        if isinstance(item, dict) and str(item.get("file") or "").strip()
    }
    declared_mode = str(declared.get("acquisition_mode") or "").strip()
    declared_out_of_scope = _DECLARED_OUT_OF_SCOPE.get(declared_mode.upper())
    declared_known = declared_mode.upper() in _DECLARED_MODES or declared_out_of_scope is not None
    # The mode a file takes on the declaration's word, named as the header names it.
    declared_as = declared_out_of_scope or declared_mode
    declared_polarity = str(declared.get("ion_mode") or "").strip()
    if any(_CURRENT_PER_FILE_FIELD not in entry for entry in per_file.values()):
        warn("raw_metadata_preflight_legacy")
        detail.append(
            "Some per-file records predate recorded formats and MS-level flags: their formats were read from the "
            "inputs on disk and their MS levels from ms_levels, and a DIA verdict among them records no "
            "isolation, so only the declaration can make it SWATH or AIF."
        )

    def exclude(path: str, reason: str) -> None:
        excluded.append({"path": path, "reason": reason})

    readable: list[tuple[str, dict[str, Any]]] = []
    unreadable: list[tuple[str, dict[str, Any]]] = []
    missing: list[str] = []
    uninspected: list[str] = []
    for path in candidates:
        entry = per_file.get(file_key(path)) or {}
        companion = missing_vendor_companion(path)
        if path.casefold().endswith((".mzxml", ".mzdata", ".mzdata.xml")):
            exclude(path, "conversion_required")
        elif companion:
            # The Console cannot open it without its companion, whatever its header says (MPST000063).
            excluded.append({"path": path, "reason": VENDOR_COMPANION_MISSING, "companion": companion})
        elif entry.get("has_ion_mobility") is True or _entry_format(path, entry) in ION_MOBILITY_FORMATS:
            exclude(path, "ion_mobility_out_of_scope")
        elif not entry:
            (missing if not Path(path).exists() else uninspected).append(path)
        elif entry.get("outcome", OUTCOME_OK) in READ_OUTCOMES:
            readable.append((path, entry))
        else:
            unreadable.append((path, entry))
    # Early exclusions never enter person_decision's readable/unreadable checks.
    if person_decisions:
        for item in excluded:
            try:
                key = relative_key(aif_input_key(item["path"], manifest.get("input_directory")))
            except ValueError:
                # The request-scope check below refuses invalid candidate keys.
                continue
            if key in person_decisions:
                person_refused.append({
                    **item, "input_key": key, "reason": "person_acquisition_input_excluded",
                    "exclusion_reason": item["reason"],
                })
        if person_refused:
            reasons.append("person_acquisition_decision_refused")
            detail.append("An approved acquisition input was excluded before decision; review and replan the complete unit.")
            return result("skip", hold=True)
    if missing or uninspected:
        # Only an input that was read and failed is excluded on its own. One that is gone, or that this
        # preflight never read - a partial download, candidates that changed after it - would shrink the run
        # without a word, so the unit waits for its inputs and a preflight of all of them.
        if missing:
            reasons.append("inputs_missing")
            detail.append(
                f"{len(missing)} input(s) are not on disk: " + ", ".join(Path(item).name for item in missing[:5]) + "."
            )
        if uninspected:
            reasons.append("raw_metadata_incomplete")
            detail.append(
                f"{len(uninspected)} input(s) have no header record from this preflight: "
                + ", ".join(Path(item).name for item in uninspected[:5])
                + ". Preflight every input again."
            )
        return result("skip", **({"hold": True} if person_request is not None else {}))

    if person_request is not None:
        try:
            candidate_keys = {relative_key(aif_input_key(path, manifest.get("input_directory"))) for path in candidates}
            unknown_keys = sorted(set(person_decisions) - candidate_keys)
            if unknown_keys:
                person_error = "Person acquisition decision names input(s) outside this unit: " + ", ".join(unknown_keys)
        except ValueError as error:
            person_error = str(error)
        if person_error:
            reasons.append("person_acquisition_decision_refused")
            detail.append(person_error)
            person_refused.append({"input_key": "", "reason": person_error})
            return result("skip", hold=True)

    def person_decision(path: str, entry: Mapping[str, Any]) -> dict[str, Any] | None:
        if not person_decisions:
            return None
        key = relative_key(aif_input_key(path, manifest.get("input_directory")))
        decision = person_decisions.get(key)
        if decision is None:
            return None
        from .curated_selection import _admitted_by_member, _input_member, converted_input_member

        own_rows = [row for row in lineage_rows if file_key(str(row.get("path") or "")) == file_key(path)]
        tagged = next((str(row["triage_member_path"]) for row in own_rows if row.get("triage_member_path")), "")
        why = ""
        if key.startswith("../") or any(row.get("kind") == "converted" for row in own_rows):
            # A converted input: the lease writes one beside the data root only by converting it. The recorded
            # conversion names its member, and the lineage row's tag may only repeat that.
            member, why = converted_input_member(manifest, path)
            if tagged and member and relative_key(tagged) != relative_key(member):
                member = ""
        else:
            member = tagged or _input_member(
                path, "", str(manifest.get("input_directory") or ""), _admitted_by_member(curated),
                next(iter(own_rows), None),
            )
        if why:
            pass
        elif not member or relative_key(member) != relative_key(decision["member_path"]):
            why = "person_acquisition_input_member_mismatch"
        elif entry.get("outcome", OUTCOME_OK) not in READ_OUTCOMES:
            why = "person_acquisition_header_not_read"
        elif str(entry.get("acquisition_mode") or "").strip() != "Unknown" or entry_header_console(entry) is not None:
            why = "person_acquisition_header_already_resolved"
        elif _entry_flag(entry, "has_ms2", 2) is not True:
            why = "person_acquisition_ms2_not_confirmed"
        if why:
            person_refused.append({"input_key": key, "reason": why})
            return {"refused": True}
        return decision

    # The approved file set is indivisible: a stale/refused decision needs review, not a smaller run.
    for path, entry in [*readable, *unreadable]:
        person_decision(path, entry)
    if person_refused:
        reasons.append("person_acquisition_decision_refused")
        detail.append("A person acquisition decision no longer applies; review and replan the complete unit.")
        return result("skip", hold=True)

    header_based: set[str] = set()
    decided: list[tuple[str, dict[str, Any], str, str | None, str]] = []
    if readable:
        for path, entry in unreadable:
            exclude(
                path,
                "raw_header_unsupported_format"
                if entry.get("outcome") == OUTCOME_UNSUPPORTED
                else "raw_header_unreadable",
            )
    elif unreadable:
        if not declared_known:
            for path, entry in unreadable:
                exclude(path, "raw_header_unreadable")
        else:
            # Nothing could be read, but the repository says what the data are: they are taken at its word,
            # which for an acquisition this campaign does not run excludes them.
            warn("acquisition_declared_only")
            detail.append(
                "No input's header could be read, so the unit is taken at its repository declaration "
                f"({declared_as})."
            )
            for path, entry in unreadable:
                decided.append((path, entry, declared_as, None, "declaration"))

    # HEADER FIRST (HEADER_RUN_METHODS). A read header decides each file, declared unit or not: what it gives
    # runs, out of scope or not, and an Unknown is excluded below as acquisition_unresolved. A declaration it
    # contradicts is recorded with where it came from, and decides nothing; whether the file then runs is
    # settled with the rest of the unit (settle_overrides).
    unresolved_declared = 0
    for path, entry in readable:
        person = person_decision(path, entry)
        if person is not None:
            if not person.get("refused"):
                decided.append((path, entry, person["acquisition_type"], person["acquisition_type"], PERSON_BASIS))
            continue
        header = str(entry.get("acquisition_mode") or "").strip()
        confidence = entry.get("confidence")
        confidence = float(confidence) if isinstance(confidence, (int, float)) else 0.0
        header_console = entry_header_console(entry)
        if header == "FullScan" or _entry_flag(entry, "has_ms2", 2) is False:
            # MS1 only: whatever the declaration says, there is no MS2 to deconvolute.
            decided.append((path, entry, "FullScan", None, "header"))
            header_based.add(path)
            continue
        if header not in HEADER_RUN_METHODS and header not in OUT_OF_SCOPE_METHODS:
            # Unknown, or no verdict at all: the declaration is not taken for a file whose header was read.
            if declared_known:
                unresolved_declared += 1
            decided.append((path, entry, "Unknown", None, "header"))
            continue
        if declared_known and not _declared_agrees(declared_mode, header, header_console):
            disagreements.append(
                {"file": path, "declared": declared_mode, "header": header, "confidence": confidence,
                 "decided": header, "basis": "header", "declaration_source": declared_source}
            )
        decided.append((path, entry, header, header_console, "header"))
        header_based.add(path)
    if unresolved_declared:
        detail.append(
            f"{unresolved_declared} input(s) whose raw header gives no acquisition mode are excluded "
            f"(acquisition_unresolved); the declared {declared_as} is not taken for a file whose header was read."
        )

    included: list[tuple[str, dict[str, Any], str, str]] = []
    ms1_only: list[tuple[str, dict[str, Any]]] = []
    for path, entry, mode, header_console, basis in decided:
        if mode in {"", "Unknown"}:
            exclude(path, "acquisition_unresolved")
            continue
        if mode in OUT_OF_SCOPE_METHODS:
            exclude(path, f"acquisition_out_of_scope:{mode}")
            continue
        if mode == "FullScan":
            ms1_only.append((path, entry))
            continue
        if _entry_flag(entry, "has_ms1", 1) is False:
            # Product-ion-only data have no MS1 survey to find features in.
            exclude(path, "acquisition_out_of_scope:product_ion_only")
            continue
        if basis == PERSON_BASIS:
            console, console_basis = header_console, PERSON_BASIS
        elif basis == "declaration":
            console, why = _declared_console_type(mode)
            warn(why)
            console_basis = "declaration"
        elif mode == "DDA":
            console, console_basis = "DDA", "header"
        else:
            console = header_console if header_console in CONSOLE_ACQUISITION_TYPES else None
            console_basis = str(entry.get("header_console_acquisition_basis") or "header")
            if console is None:
                fallback, why = _declared_console_type(declared_mode) if declared_known else (None, "")
                if fallback in {"SWATH", "AIF"}:
                    console, console_basis = fallback, "declaration"
                    warn(why)
        if console is None:
            exclude(path, "dia_scheme_unresolved")
            continue
        included.append((path, entry, console, console_basis))

    if ms1_only:
        dda_run = any(console == "DDA" for _path, _entry, console, _basis in included)
        dia_declared = (
            f"declared {declared_mode}" if declared_mode.upper() in _DECLARED_DIA_FAMILY
            else f"split from a unit declared {parent_mode}" if parent_mode.upper() in _DECLARED_DIA_FAMILY
            else ""
        )
        if dda_run and dia_declared:
            detail.append(
                f"The unit is {dia_declared}, so its {len(ms1_only)} MS1-only input(s) are not folded "
                "into the DDA run its headers make: they may be all-ion data exported as MS1 scans "
                f"({MS1_ONLY_IN_DECLARED_DIA_UNIT})."
            )
            for path, _entry in ms1_only:
                exclude(path, MS1_ONLY_IN_DECLARED_DIA_UNIT)
        elif dda_run:
            # MS1-only survey files beside DDA files are aligned with them; DDA processing of a file with no
            # MS2 finds its MS1 features and nothing else.
            for path, entry in ms1_only:
                if entry_header_console(entry) not in {None, "DDA"}:
                    exclude(path, MS1_ONLY_HEADER_CONTRADICTS_DDA)
                    continue
                warn("ms1_only_files_folded")
                included.append((path, entry, "DDA", "folded_ms1_only"))
        elif included:
            for path, _entry in ms1_only:
                exclude(path, "ms1_only_beside_dia")
        else:
            for path, _entry in ms1_only:
                exclude(path, "acquisition_out_of_scope:FullScan")

    groups: dict[tuple[str, str], list[str]] = {}
    polarity_warned = False
    split = _polarity_split(manifest)
    split_polarity = str((split or {}).get("ion_mode") or "").capitalize()
    split_switching: list[str] = []
    for path, entry, console, basis in included:
        header_polarity = str(entry.get("polarity") or "").strip()
        if header_polarity in _SWITCHING and split_polarity in _POLARITIES:
            # A polarity_split child: the file's scans of the child's polarity are what MS-DIAL reads.
            polarity = split_polarity
            split_switching.append(path)
            groups.setdefault((console, polarity), []).append(path)
            assignments[file_key(path)] = {
                "path": path, "console_acquisition_type": console, "polarity": polarity, "basis": basis,
                "polarity_source": POLARITY_SOURCE_POLARITY_SPLIT, "header_polarity": header_polarity,
                "polarity_scan_basis": POLARITY_SPLIT_SCAN_BASIS,
            }
            continue
        if header_polarity in _SWITCHING:
            exclude(path, "polarity_switching")
            continue
        if split_polarity in _POLARITIES and header_polarity in _POLARITIES and header_polarity != split_polarity:
            exclude(path, POLARITY_SPLIT_NO_SCANS)
            continue
        if header_polarity in _POLARITIES:
            polarity = header_polarity
            if declared_polarity in _POLARITIES and declared_polarity != polarity and not polarity_warned:
                warn("polarity_header_overrides_declaration")
                polarity_warned = True
        elif declared_polarity in _POLARITIES:
            polarity = declared_polarity
        elif basis == "declaration" and entry.get("outcome") == OUTCOME_UNSUPPORTED:
            # FILE_NAME_POLARITY_RULE (2026-10-29): the header could not be read (the pinned extractor opens no
            # ZenoTOF .wiff2), the unit runs on its declared acquisition, and declares no single polarity: the
            # name's one polarity token decides, on record, unless a folder below the data root states the other.
            reading = file_name_polarity_reading(path, manifest.get("input_directory") or "")
            if not reading["polarity"]:
                excluded.append({"path": path, "reason": "polarity_unresolved",
                                 **({"tokens": list(reading["conflict"])} if reading["conflict"] else {})})
                continue
            polarity = str(reading["polarity"])
            warn(POLARITY_FROM_FILE_NAME_WARNING)
            polarity_inferences.append({
                "path": path, "polarity": polarity, "polarity_source": POLARITY_SOURCE_FILE_NAME,
                "token": str(reading["token"]), "rule": FILE_NAME_POLARITY_RULE,
                **({"folder_token": str(reading["folder_token"])} if reading["folder_token"] else {}),
            })
        else:
            exclude(path, "polarity_unresolved")
            continue
        if console == "AIF" and entry.get("collision_energy_count") == 0:
            # The pinned Console skips every AIF deconvolution target with CE <= 0, and with none at all the
            # file gets no MS2Dec result and no log line. Recorded, not refused.
            warn("aif_collision_energy_targets_empty")
        groups.setdefault((console, polarity), []).append(path)
        assignments[file_key(path)] = {
            "path": path, "console_acquisition_type": console, "polarity": polarity, "basis": basis,
        }
        inferred = next((item for item in polarity_inferences if file_key(item["path"]) == file_key(path)), None)
        if inferred is not None:
            assignments[file_key(path)].update(polarity_source=POLARITY_SOURCE_FILE_NAME, polarity_token=inferred["token"])
    # Later MS1/polarity filters must not shrink an explicitly accepted input mapping either.
    assigned_keys = ({relative_key(aif_input_key(item["path"], manifest.get("input_directory")))
                      for item in assignments.values()} if person_decisions else set())
    lost_decisions = set(person_decisions) - assigned_keys
    if lost_decisions:
        for path in candidates:
            key = relative_key(aif_input_key(path, manifest.get("input_directory")))
            if key not in lost_decisions:
                continue
            exclusion = next((item for item in excluded if file_key(item["path"]) == file_key(path)), {})
            person_refused.append({**exclusion, "path": path, "input_key": key,
                                   "reason": "person_acquisition_input_excluded",
                                   "exclusion_reason": exclusion.get("reason", "input_not_assigned")})
        assignments.clear()
        reasons.append("person_acquisition_decision_refused")
        detail.append("An approved acquisition input did not survive the run filters; review and replan the complete unit.")
        return result("skip", hold=True)
    # Both ordinary inputs and a polarity-split child's scan selection retain the same person evidence.
    for assigned in assignments.values():
        if assigned["basis"] == PERSON_BASIS:
            input_key = relative_key(aif_input_key(assigned["path"], manifest.get("input_directory")))
            person_applied[input_key] = dict(person_decisions[input_key])
            assigned["person_acquisition_decision"] = {
                "rule": PERSON_RULE, "input_key": input_key, **person_decisions[input_key],
            }
            warn(PERSON_RULE)
    if polarity_inferences:
        detail.append(
            f"{len(polarity_inferences)} input(s) whose raw header could not be read (unsupported_format) take their "
            "polarity from one polarity token in their file name ("
            + "; ".join(f"{Path(item['path']).name}: {item['token']} -> {item['polarity']}" for item in polarity_inferences[:4])
            + f"), the unit declaring no single polarity: an inference, on record ({FILE_NAME_POLARITY_RULE})."
        )

    split_refused = sum(1 for item in excluded if item["reason"] == POLARITY_SPLIT_NO_SCANS)
    if split is not None:
        detail.append(
            f"A polarity_split child ({split_polarity}) of {split.get('parent_unit_id') or 'its Catalog unit'}: "
            f"{len(split_switching)} input(s) record scans of both polarities and run as {split_polarity}, MS-DIAL "
            "reading only that polarity's scans; their MS levels and acquisition are the whole file's header's "
            f"({POLARITY_SPLIT_SCAN_BASIS})"
            + (f"; {split_refused} input(s) record only the other polarity and are refused for this child "
               f"({POLARITY_SPLIT_NO_SCANS})" if split_refused else "")
            + "."
        )
    switching = sum(1 for item in excluded if item["reason"] == "polarity_switching")
    unresolved_polarity = sum(1 for item in excluded if item["reason"] == "polarity_unresolved")
    if switching:
        # One polarity per analysis (user decision, 2026-10-29): a file whose scans switch polarity is unresolved
        # mixed polarity, outside the campaign's scope; the rest of the unit runs, split by polarity where its
        # files differ in it.
        detail.append(
            f"{switching} input(s) record scans of both polarities in the one file (polarity_switching): unresolved "
            "mixed polarity is outside this campaign's scope, so they are excluded"
            + (" and the rest of the unit runs." if groups else ".")
        )
    if unresolved_polarity:
        detail.append(
            f"{unresolved_polarity} input(s) have a raw header that gives no polarity, and the unit declares "
            f"{declared_polarity or 'none'} rather than one polarity, so they are excluded (polarity_unresolved)"
            + (" and the rest of the unit runs." if groups else ".")
        )

    if not groups:
        file_reasons = [item["reason"] for item in excluded]
        out_of_scope = [reason for reason in file_reasons if _is_out_of_scope(reason)]
        if out_of_scope and "acquisition_unresolved" in file_reasons and all(
            reason in _DEPENDS_ON_THE_UNIT_FILE_REASONS for reason in out_of_scope
        ):
            # What its MS1-only inputs are depends on the inputs whose header gave no acquisition: one of those
            # read as DDA would take them into its run. The unit waits for headers that settle them.
            reasons.append("acquisition_unresolved")
            reasons.extend(
                _UNIT_REASON_FOR_FILE_REASON.get(reason, reason) for reason in file_reasons
                if not _is_out_of_scope(reason)
            )
            detail.append(
                "No input remains that this campaign can run: "
                f"{file_reasons.count('acquisition_unresolved')} input(s) have a raw header that gives no "
                f"acquisition mode, and {len(out_of_scope)} MS1-only input(s) are out of scope only for want of a "
                "runnable MS2 input beside them. The unit is skipped, not excluded: a header that settles the "
                "unresolved inputs may make it runnable."
            )
            return result("skip")
        chosen = out_of_scope or file_reasons or ["acquisition_unresolved"]
        reasons.extend(_UNIT_REASON_FOR_FILE_REASON.get(reason, reason) for reason in chosen)
        detail.append("No input remains that this campaign can run.")
        return result("exclude" if out_of_scope else "skip")

    if declared.get("untargeted") is None:
        runnable = [path for path, _entry, _console, basis in included if basis != "folded_ms1_only"]
        # A repository that names a targeted acquisition has said how the study was designed, even where a
        # confident header says the files were acquired otherwise; untargeted is never inferred over it.
        declared_targeted = declared_out_of_scope in OUT_OF_SCOPE_METHODS
        by_person = {path for path, _entry, _console, basis in included if basis == PERSON_BASIS}
        repository_mode = repository_acquisition_mode(manifest)
        if by_person and (repository_mode is None or repository_mode.casefold() not in UNTARGETED_REPOSITORY_MODES):
            reasons.append("untargeted_unresolved")
            detail.append(
                "The repository does not say whether the study is untargeted, and "
                + (f"names {repository_mode} as its acquisition" if repository_mode is not None
                   else "no record of what it names as its acquisition is on the manifest")
                + ", so it is not inferred from the acquisition a person decided."
            )
            return result("skip")
        metadata = manifest["project"].get("repository_metadata") if by_person else None
        words = targeted_method_words(metadata["catalog_handoff"]) if by_person else []
        if words:
            reasons.append("untargeted_unresolved")
            detail.append(
                "The repository does not say whether the study is untargeted, and the study's own text names a targeted "
                f"method ({', '.join(words[:5])}), so it is not inferred from the acquisition a person decided."
            )
            return result("skip")
        # Where a person's type counts, every header that was read is asked for MS1 and MS2, those of files that do not
        # run or that run as MS1 beside the others (folded_ms1_only) too: a product-ion-only file is a sign of a
        # targeted method.
        inferred = not declared_targeted and all(path in header_based or path in by_person for path in runnable) and all(
            _entry_flag(per_file.get(file_key(path), {}), "has_ms1", 1) is True
            and _entry_flag(per_file.get(file_key(path), {}), "has_ms2", 2) is True
            for path in ([path for path, _entry in readable] if by_person else runnable)
        )
        if inferred and by_person:
            warn(UNTARGETED_FROM_PERSON_ACQUISITION)
            untargeted_inference.update(
                basis="person_decided_acquisition", person_decided_inputs=len(by_person),
                header_typed_inputs=len(runnable) - len(by_person),
                repository_acquisition_mode=repository_mode, rule=UNTARGETED_FROM_PERSON_ACQUISITION,
            )
        on_declaration = bool(included) and all(basis == "declaration" for _p, _e, _c, basis in included)
        if not inferred and not declared_targeted and on_declaration and declared_mode.upper() in UNTARGETED_DECLARED_MODES:
            # UNTARGETED_FROM_DECLARED_ACQUISITION (2026-10-29): no header could be read, and the unit runs on its
            # declared acquisition, which is untargeted by definition in this campaign's scope.
            warn(UNTARGETED_FROM_DECLARED_ACQUISITION)
            untargeted_inference.update(
                basis="declared_acquisition", declared_acquisition_mode=declared_mode.upper(),
                declaration_source=declared_source, rule=UNTARGETED_FROM_DECLARED_ACQUISITION,
            )
            detail.append(
                f"The repository does not say whether the study is untargeted, no input's header could be read, and the "
                f"unit runs on its declared {declared_mode.upper()} acquisition: an MS1 survey with product-ion spectra, "
                f"untargeted in this campaign's scope, recorded as an inference ({UNTARGETED_FROM_DECLARED_ACQUISITION})."
            )
            inferred = True
        elif not inferred:
            reasons.append("untargeted_unresolved")
            detail.append(
                f"The repository does not say whether the study is untargeted, and declares {declared_as} "
                "acquisition, so it is not inferred from the headers."
                if declared_targeted
                else "The repository does not say whether the study is untargeted, and the headers do not show "
                "DDA, DIA or AIF acquisition with MS1 and MS2 for every input, so it cannot be inferred."
            )
            return result("skip")
        # An inference from how the data were acquired, recorded as one; never as a confirmation.
        if not untargeted_inference:
            warn("untargeted_inferred_from_headers")

    if len(groups) > 1:
        acquisitions = {console for console, _polarity in groups}
        polarities = {polarity for _console, polarity in groups}
        by = [name for name, values in (("acquisition", acquisitions), ("polarity", polarities)) if len(values) > 1]
        split_key = {
            "by": by,
            "groups": [
                {
                    "console_acquisition_type": console,
                    "polarity": polarity,
                    "part_key": "-".join(
                        [*([console.casefold()] if "acquisition" in by else []),
                         *([polarity.casefold()[:3]] if "polarity" in by else [])]
                    ),
                    "file_count": len(paths),
                    "inputs": sorted(paths),
                }
                for (console, polarity), paths in sorted(groups.items())
            ],
        }
        detail.append(
            "MS-DIAL runs one acquisition type and one ion mode per analysis; the unit splits by "
            + " and ".join(by) + "."
        )
        return result("split", split_key)
    ((console, polarity),) = groups
    if console == "AIF":
        # One distinct energy runs as SWATH under the 2026-10-07 rule, for either acquisition basis.
        # Multi-CE still requires #825, and each input retains its own recorded energy set.
        energies: set[float] = set()
        unrecorded: list[str] = []
        # Each recorded input's own energies: #825 chooses among the energies of one file, never across files.
        by_input: dict[str, list[float]] = {}
        recorded_sets: set[tuple[float, ...]] = set()
        for assignment in assignments.values():
            entry = per_file.get(file_key(assignment["path"])) or {}
            values = entry.get("ms2_collision_energies")
            if not isinstance(values, list) or not values:
                unrecorded.append(assignment["path"])
                continue
            own: set[float] = set()
            for value in values:
                try:
                    own.add(round(float(value), COLLISION_ENERGY_DECIMALS))
                except (TypeError, ValueError):
                    continue
            if not own:
                unrecorded.append(assignment["path"])
                continue
            energies |= own
            # By its path under the data root, never its basename: two inputs of one name in two folders each keep
            # their own set (AIF_CE_BY_INPUT_KEY).
            by_input[aif_input_key(assignment["path"], manifest.get("input_directory"))] = sorted(own)
            recorded_sets.add(tuple(sorted(own)))
        listed = sorted(energies)
        differ = len(recorded_sets) > 1
        # The configured Console's #825 probe, recorded as given on every AIF unit's disposition, so the gate and
        # the reports can see what the hold or the run was decided for.
        probe = (
            {"multi_energy_aif_console": dict(multi_energy_aif_console)}
            if isinstance(multi_energy_aif_console, Mapping)
            else {}
        )
        ready = multi_energy_aif_ready(multi_energy_aif_console)
        if unrecorded or (len(listed) > 1 and not ready):
            assignments.clear()
            if len(listed) > 1 and not ready:
                reasons.append(AIF_MULTI_CE_HOLD)
                detail.append(
                    f"The unit runs as AIF with {len(listed)} distinct MS2 collision energies ("
                    + ", ".join(f"{value:g} eV" for value in listed)
                    + "). Multi-energy AIF is held, not run, and its raw data are kept until a Console that settles "
                    f"an all-ion spot's representative collision energy exists ({AIF_AS_SWATH_RULE}); "
                    "the configured Console has no multi-energy AIF processing (MsdialWorkbench#825; probe "
                    f"{str((multi_energy_aif_console or {}).get('probe') or 'not_probed')}). Preflight the unit again "
                    "with a Console that has it."
                )
            if unrecorded:
                reasons.append(AIF_CE_UNRECORDED_HOLD)
                detail.append(
                    f"The unit runs as AIF, and the raw headers of {len(unrecorded)} of its inputs record no MS2 "
                    "collision energy, so one energy cannot be shown for the unit. It is held, not run, and its raw "
                    + (
                        "data are kept: the configured Console has multi-energy AIF processing (MsdialWorkbench#825), "
                        "but which energies it would deconvolute is not shown, and it stops on an AIF file whose MS2 "
                        "scans carry no collision energy."
                        if ready
                        else "data are kept until a Console that settles an all-ion spot's collision energy exists "
                        f"({AIF_AS_SWATH_RULE})."
                    )
                )
            return result("skip", hold=True, aif_collision_energies=listed, **probe)
        if len(listed) > 1:
            # MULTI-ENERGY AIF WITH #825 (AIF_MULTI_CE_RULE): run as AIF. The Console reads the energies from the
            # data and processes each file with its own per-file representative collision energy.
            for assignment in assignments.values():
                if assignment.get("basis") == PERSON_BASIS:
                    assignment["processing_basis"] = AIF_MULTI_CE_BASIS
                else:
                    assignment.update(basis=AIF_MULTI_CE_BASIS)
            processing = (
                "the configured Console has multi-energy AIF processing (MsdialWorkbench#825): it deconvolutes each "
                "energy separately and represents each peak by the energy of its MS/MS reference-spectrum match, or "
                "else by the energy whose spectrum has the most product ions."
            )
            record: dict[str, Any] = {"collision_energies": listed, "rule": AIF_MULTI_CE_RULE}
            extra: dict[str, Any] = {}
            if differ:
                # ENERGY SETS THAT DIFFER BETWEEN INPUTS (user decision, 2026-10-08): run as is, on record.
                warn(AIF_CE_SETS_DIFFER_RECORDED)
                sets = Counter(tuple(own) for own in by_input.values())
                record.update(
                    energy_sets_differ=True,
                    collision_energy_sets=[
                        {"collision_energies": list(values), "file_count": count}
                        for values, count in sorted(sets.items())
                    ],
                )
                extra["aif_collision_energies_by_input"] = dict(sorted(by_input.items()))
                extra["aif_collision_energies_by_input_key"] = AIF_CE_BY_INPUT_KEY
                # Each key's basename, for display only: two keys may share one.
                extra["aif_collision_energies_input_names"] = {key: PurePosixPath(key).name for key in sorted(by_input)}
                parts = []
                for values in sorted(sets):
                    names = sorted(name for name, own in by_input.items() if tuple(own) == values)
                    parts.append(
                        ", ".join(f"{value:g}" for value in values) + " eV in " + ", ".join(names[:3])
                        + (f" and {len(names) - 3} more" if len(names) > 3 else "")
                    )
                detail.append(
                    f"The unit's {len(assignments)} AIF inputs record {len(sets)} different sets of MS2 collision "
                    "energies (" + "; ".join(parts) + "), and " + processing + " #825 chooses among the energies of "
                    "one file only, so each file is processed with its own per-file representative collision energy "
                    "and representative energies can differ between files. The unit runs as AIF as it is (user "
                    f"decision, 2026-10-08; {AIF_MULTI_CE_RULE}), and that the sets differ is recorded "
                    f"({AIF_CE_SETS_DIFFER_RECORDED})."
                )
            else:
                detail.append(
                    f"Each of the unit's {len(assignments)} AIF input(s) records the same {len(listed)} MS2 collision "
                    "energies ("
                    + ", ".join(f"{value:g} eV" for value in listed)
                    + "), and " + processing + f" The unit runs as AIF ({AIF_MULTI_CE_RULE})."
                )
            return result(
                "run",
                console_acquisition_type="AIF",
                ion_mode=polarity,
                aif_multi_ce_run=record,
                **extra,
                **probe,
            )
        for assignment in assignments.values():
            assignment["console_acquisition_type"] = "SWATH"
            if assignment.get("basis") == PERSON_BASIS:
                assignment["processing_basis"] = AIF_AS_SWATH_BASIS
            else:
                assignment["basis"] = AIF_AS_SWATH_BASIS
        detail.append(
            f"The unit's {len(assignments)} AIF input(s) share one MS2 collision energy ({listed[0]:g} eV), so they "
            f"run as SWATH, which the pinned Console deconvolutes alike ({AIF_AS_SWATH_RULE}); each input's "
            "header or person-decided acquisition stays AIF in its evidence, separately from the processing type."
        )
        return result(
            "run",
            console_acquisition_type="SWATH",
            ion_mode=polarity,
            aif_run_as_swath={"collision_energies": listed, "rule": AIF_AS_SWATH_RULE},
            **probe,
        )
    return result("run", console_acquisition_type=console, ion_mode=polarity)
