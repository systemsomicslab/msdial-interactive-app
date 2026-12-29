from __future__ import annotations

import json
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from collections import Counter
from http.server import ThreadingHTTPServer
from pathlib import Path
from functools import wraps
from typing import Annotated, Any

from . import __version__
from .campaign_authorization import CampaignAuthorizationError
from .curated_selection import CuratedSelectionError

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8765
REQUIRED_AGENT_API_VERSION = "0.5"
REPOSITORY_EXECUTION_SCOPE = {
    "project_type": "LC-MS/MS",
    "acquisition_modes": ["DDA", "DIA", "AIF", "SWATH"],
    "untargeted": True,
    "requires_ms1_survey": True,
    "requires_product_ion_spectra": True,
}
_EMBEDDED_SERVERS: dict[tuple[str, int], tuple[ThreadingHTTPServer, threading.Thread]] = {}
# When this process started. A restart relaunches the HTTP listener inside this process, with the code
# this process has already imported, so it can tell a caller whether the source on disk has moved on.
_PROCESS_STARTED_AT = time.time()


def _restart_code_note() -> dict[str, Any]:
    """Say what a restart did not do: load source that changed after this process started.

    The restart used to report restarted=true and describe itself as replacing the process "with the
    current source version". The listener is embedded in this MCP server process, and relaunching it
    re-uses the modules this process imported, so after a merge the restarted backend was the old
    code - a missing endpoint answered 404 behind a report of success. Only a new process loads new
    source; reconnecting the MCP server starts one.
    """
    package = Path(__file__).resolve().parent
    changed = sorted(
        path.name for path in package.glob("*.py") if path.stat().st_mtime > _PROCESS_STARTED_AT
    )
    note: dict[str, Any] = {"code_reloaded": False, "source_changed_since_process_start": changed}
    if changed:
        note["warnings"] = [
            f"{len(changed)} source file(s) changed after this MCP server process started "
            f"({', '.join(changed[:5])}). The restarted backend runs inside this process with the "
            "code it already loaded, so those changes are not in effect. Reconnect the "
            "msdial-interactive MCP server to load them."
        ]
    return note


try:
    from mcp.server import MCPServer

    mcp = MCPServer("MS-DIAL Interactive", version=__version__)
except ImportError as error:
    raise RuntimeError(
        "The MCP Python SDK is required for the MS-DIAL Interactive MCP server. "
        "Install it with: python -m pip install \"mcp[cli]\""
    ) from error

from pydantic import Strict  # noqa: E402  (the MCP SDK's own dependency)

# A confirmation or a switch of the laboratory lipidomics tools is a JSON true or false, and a tolerance a
# JSON number. Declared plainly, the SDK converts "false", "yes", 0 and 1 to a bool, and "0.2" to a
# number, before the tool sees them; the endpoint refuses those values, so the two would disagree.
StrictFlag = Annotated[bool, Strict()]
StrictNumber = Annotated[float, Strict()]


def _base_url(host: str = DEFAULT_HOST, port: int = DEFAULT_PORT) -> str:
    return f"http://{host}:{int(port)}"


class MsdialRequestError(RuntimeError):
    """A backend call that failed, carrying what the backend said about it.

    The backend already answers a rejected call with a specific, actionable sentence -- "Complete the
    guided questions and choose target_peak_count before diagnostic tuning", for one. That sentence
    used to be folded into a formatted string and then dropped at the MCP boundary, so a caller saw
    only "Error executing tool msdial_start_peak_count_diagnostic" with no reason at all. An agent
    cannot correct what it cannot read, and every other guard in this server degrades to halting
    without a reason while this one is missing.
    """

    def __init__(
        self,
        detail: str,
        *,
        status: int | None = None,
        endpoint: str = "",
        trace: str = "",
        payload: dict[str, Any] | None = None,
        timed_out: bool = False,
    ) -> None:
        super().__init__(detail)
        self.detail = detail
        self.status = status
        self.endpoint = endpoint
        self.trace = trace
        # The backend's whole answer, for the refusals that carry more than a sentence: a busy unit
        # names the job that holds it.
        self.payload = dict(payload or {})
        self.timed_out = timed_out

    @property
    def reason(self) -> str:
        if self.timed_out:
            return "backend_timeout"
        if self.status is None:
            return "backend_unavailable"
        if 400 <= self.status < 500:
            return "validation_error"
        return "server_error"


def _request_json(
    method: str,
    path: str,
    *,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    body: dict[str, Any] | None = None,
    timeout: float = 5,
) -> dict[str, Any]:
    url = _base_url(host, port) + path
    data = None
    headers = {"Accept": "application/json"}
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as error:
        raw = error.read().decode("utf-8", errors="replace")
        detail, trace = raw, ""
        try:
            payload = json.loads(raw)
        except ValueError:
            payload = None
        if isinstance(payload, dict):
            # The backend answers a rejected call with {"error": ..., "trace": ...}, and the error is
            # the sentence a caller can act on. Folding it into a formatted string is what lost it.
            detail = str(payload.get("error") or payload.get("detail") or raw).strip() or raw
            trace = str(payload.get("trace") or "")
        raise MsdialRequestError(
            detail,
            status=error.code,
            endpoint=f"{method} {path}",
            trace=trace,
            payload=payload if isinstance(payload, dict) else None,
        ) from error
    except urllib.error.URLError as error:
        if isinstance(error.reason, TimeoutError):
            raise _timed_out(method, path, timeout) from error
        raise MsdialRequestError(
            f"Could not connect to MS-DIAL Interactive at {url}: {error.reason}",
            endpoint=f"{method} {path}",
        ) from error
    except TimeoutError as error:
        # A read that waited past its timeout: before, an OSError that reached the caller as os_error,
        # retryable false, although the backend had carried on (V2: the plan's +1.008 census).
        raise _timed_out(method, path, timeout) from error


def _timed_out(method: str, path: str, timeout: float) -> MsdialRequestError:
    return MsdialRequestError(
        f"MS-DIAL Interactive did not answer {method} {path.split('?')[0]} within {timeout:g} s. It may still be "
        "working on it: nothing was stopped. Check a job with msdial_interactive_job before starting it again.",
        endpoint=f"{method} {path}",
        timed_out=True,
    )


def _status_or_error(
    host: str, port: int, *, limit: int = 5, include_artifacts: bool = False
) -> dict[str, Any]:
    try:
        query = urllib.parse.urlencode(
            {"limit": max(0, int(limit)), "include_artifacts": str(include_artifacts).lower()}
        )
        status = _request_json(
            "GET", f"/api/agent/status?{query}", host=host, port=port, timeout=2
        )
        detected = str(status.get("agent_api_version", "0"))
        return {
            "running": True,
            "compatible": _version_tuple(detected) >= _version_tuple(REQUIRED_AGENT_API_VERSION),
            "required_agent_api_version": REQUIRED_AGENT_API_VERSION,
            "detected_agent_api_version": detected,
            "url": _base_url(host, port),
            "status": status,
        }
    except RuntimeError as error:
        return {
            "running": False,
            "compatible": False,
            "required_agent_api_version": REQUIRED_AGENT_API_VERSION,
            "url": _base_url(host, port),
            "error": str(error),
        }


def _version_tuple(value: str) -> tuple[int, ...]:
    result = []
    for part in str(value).split("."):
        digits = "".join(character for character in part if character.isdigit())
        result.append(int(digits or 0))
    return tuple((result + [0, 0])[:3])


def _optional_bool(value: Any) -> bool | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    normalized = str(value).strip().casefold()
    if normalized in {"true", "1", "yes", "y"}:
        return True
    if normalized in {"false", "0", "no", "n"}:
        return False
    return None


def _validated_workspace_root(value: str) -> str:
    text = str(value or "").strip()
    if not text:
        raise ValueError("Set a non-empty repository workspace root.")
    path = Path(text).expanduser()
    if not path.is_absolute():
        raise ValueError("Repository workspace root must be an absolute path.")
    resolved = path.resolve()
    configured = str(os.environ.get("MSDIAL_REPOSITORY_WORKSPACE_ROOT") or "").strip()
    if configured:
        boundary = Path(configured).expanduser().resolve()
        try:
            resolved.relative_to(boundary)
        except ValueError as error:
            raise ValueError(
                f"Repository workspace root must stay under the configured boundary: {boundary}"
            ) from error
    return str(resolved)


# WHY A REPLY BUDGET. An MCP client gives up on a tool call it has waited about 60 s for ("Request timed out")
# and may then restart the server process. The backend runs inside this process, so the restart ended every job
# it held: in verification run V2 (2026-10-28) msdial_complete_guided_analysis, which polled for up to a day, was
# timed out 60 s into a run, and the restart killed the MS-DIAL Console 75 s in. Every tool now answers within
# TOOL_REPLY_BUDGET_SECONDS: the work runs in a thread of its own, and a call still working when the budget ends
# is answered "still_running"; the same call made again collects it (_PendingCall). The tools that wait for a
# job wait at most JOB_WAIT_LIMIT_SECONDS per call and say "call again" (msdial_interactive_wait_for_completion,
# msdial_complete_guided_analysis).
TOOL_REPLY_BUDGET_SECONDS = 40.0
JOB_WAIT_LIMIT_SECONDS = 25.0
# A call that outlived its reply is kept this long after it ends for a repeat to collect; after that its result is
# dropped and the same call runs anew. Only such a call is kept: one answered in time is never handed to another.
PENDING_CALL_RETENTION_SECONDS = 600.0
# The tools whose repeat is the same call whatever else it passes: one completion per job, so that a repeat with
# another poll interval collects the running completion instead of writing the same QA and report files beside it.
_CALL_KEY_ARGUMENTS: dict[str, tuple[str, ...]] = {
    "msdial_complete_guided_analysis": ("job_id", "host", "port"),
    "msdial_interactive_wait_for_completion": ("job_id", "host", "port"),
}


class _PendingCall:
    """One tool call running in its own thread, and what it returned or raised once it ends."""

    def __init__(self, tool: str, arguments: dict[str, Any]) -> None:
        self.tool = tool
        self.arguments = arguments
        self.started = time.time()
        self.finished: float | None = None
        self.answered_still_running = False
        self.done = threading.Event()
        self.result: Any = None
        self.error: BaseException | None = None

    def run(self, call: Any) -> None:
        _CALL_THREAD.inside = True
        try:
            self.result = call()
        except BaseException as error:  # handed to the caller that collects it, as the call itself raised it
            self.error = error
        finally:
            self.finished = time.time()
            self.done.set()

    def collectable(self, now: float) -> bool:
        """Whether a repeat waits for this call: while it runs, and once it ran past its reply, for a while."""
        if not self.done.is_set():
            return True
        return self.answered_still_running and now - (self.finished or now) <= PENDING_CALL_RETENTION_SECONDS


_PENDING_CALLS: dict[tuple[str, str], _PendingCall] = {}
_PENDING_LOCK = threading.Lock()
# Set in a call's own thread: a tool called from inside another tool's call runs there directly, as it always did,
# rather than waiting on a call that may be waiting on it.
_CALL_THREAD = threading.local()


def _iso(timestamp: float | None) -> str:
    if timestamp is None:
        return ""
    import datetime as dt

    return dt.datetime.fromtimestamp(timestamp).astimezone().isoformat(timespec="seconds")


def _call_arguments(function: Any, args: tuple, kwargs: dict[str, Any]) -> dict[str, Any]:
    import inspect

    try:
        bound = inspect.signature(function).bind(*args, **kwargs)
    except TypeError:
        return {"args": list(args), **kwargs}
    bound.apply_defaults()
    return dict(bound.arguments)


def _call_key(tool: str, arguments: dict[str, Any]) -> tuple[str, str]:
    fields = _CALL_KEY_ARGUMENTS.get(tool)
    keyed = {name: arguments.get(name) for name in fields} if fields else arguments
    return tool, json.dumps(keyed, sort_keys=True, default=str)


def _forget_stale_calls_locked(now: float) -> None:
    for key, call in list(_PENDING_CALLS.items()):
        if not call.collectable(now):
            del _PENDING_CALLS[key]


def _still_running_reply(call: _PendingCall, arguments: dict[str, Any]) -> dict[str, Any]:
    reply: dict[str, Any] = {
        "ok": False,
        "reason": "still_running",
        "retryable": True,
        "finished": False,
        "call_again": True,
        "tool": call.tool,
        "started_at": _iso(call.started),
        "running_seconds": round(time.time() - call.started, 1),
        "reply_budget_seconds": TOOL_REPLY_BUDGET_SECONDS,
        "detail": (
            f"{call.tool} is still working after {TOOL_REPLY_BUDGET_SECONDS:g} s, the longest this server keeps a "
            "client waiting. Nothing was stopped: it carries on, and the same call made again returns its result "
            "once it has one. A started MS-DIAL job is not affected; follow it with msdial_interactive_job."
        ),
    }
    if arguments != call.arguments:
        # A repeat that differs in what does not decide the call: the running one's result is what it collects.
        reply["arguments_differ"] = True
    return reply


def _structured_validation_errors(function):
    """Return a failure a caller can act on instead of raising past the MCP boundary.

    A raised exception reaches the client as "Error executing tool <name>" with the message gone, so
    an unattended caller learns only that something stopped. Every tool that talks to the backend is
    wrapped, not just the two that were, because the reason is equally unreachable from all of them.

    The function returned is the tool as an in-process caller (the campaign runner, a test) calls it: it returns
    when the work is done, as it always did. Its ``mcp_reply`` attribute is what an MCP client is served
    (_mcp_tool registers it): the same call within the reply budget (_within_reply_budget).
    """
    mapped = _mapped_failures(function)
    mapped.mcp_reply = _within_reply_budget(function, mapped)
    return mapped


def _mcp_tool(*args: Any, **kwargs: Any):
    """mcp.tool(), registering a tool's reply-budgeted form with the MCP server and leaving the module's as it is."""
    register = mcp.tool(*args, **kwargs)

    def decorator(function):
        register(getattr(function, "mcp_reply", function))
        return function

    return decorator


def _within_reply_budget(function, mapped):
    """An MCP client's call of a tool, answered within TOOL_REPLY_BUDGET_SECONDS.

    The call runs in a thread of its own and is answered within TOOL_REPLY_BUDGET_SECONDS: one still working then
    is answered with reason "still_running" and goes on, and the same call made again (the same arguments, or for
    the tools in _CALL_KEY_ARGUMENTS the same job) waits for it, another budget, and returns its result: a repeat of
    a call that is still running, or that ran past its reply up to PENDING_CALL_RETENTION_SECONDS before, starts
    nothing new. A call answered in time is never handed to another caller, and a tool called from inside another
    tool's call runs directly in that call's thread.
    """
    tool = function.__name__

    @wraps(function)
    def wrapped(*args, **kwargs):
        if getattr(_CALL_THREAD, "inside", False):
            return mapped(*args, **kwargs)
        arguments = _call_arguments(function, args, kwargs)
        key = _call_key(tool, arguments)
        with _PENDING_LOCK:
            _forget_stale_calls_locked(time.time())
            call = _PENDING_CALLS.get(key)
            if call is None:
                call = _PendingCall(tool, arguments)
                _PENDING_CALLS[key] = call
                threading.Thread(
                    target=call.run, args=(lambda: mapped(*args, **kwargs),), name=f"mcp-{tool}", daemon=True
                ).start()
        if not call.done.wait(TOOL_REPLY_BUDGET_SECONDS):
            with _PENDING_LOCK:
                answered = not call.done.is_set()
                if answered:
                    call.answered_still_running = True
            if answered:
                return _still_running_reply(call, arguments)
        with _PENDING_LOCK:
            if _PENDING_CALLS.get(key) is call:
                del _PENDING_CALLS[key]
        if call.error is not None:
            raise call.error
        result = call.result
        if call.answered_still_running and isinstance(result, dict):
            # Collected by a repeat: say so, and when the work ran, since the caller did not see it start.
            result = {
                **result,
                "collected_from_earlier_call": {
                    "started_at": _iso(call.started),
                    "finished_at": _iso(call.finished),
                    **({"arguments_differ": True} if arguments != call.arguments else {}),
                },
            }
        return result

    return wrapped


def _mapped_failures(function):
    """The tool with every failure it can name returned as {"ok": false, "reason": ...}."""

    @wraps(function)
    def wrapped(*args, **kwargs):
        try:
            return function(*args, **kwargs)
        except MsdialRequestError as error:
            failure = {
                "ok": False,
                "reason": error.reason,
                "detail": error.detail,
                "error_type": type(error).__name__,
                "endpoint": error.endpoint,
            }
            if error.timed_out:
                # Reported as it always was (reason os_error, error_type TimeoutError: the campaign runner pauses on
                # it as a backend fault), and now said to be a timeout: the backend may still be working on it, and
                # a GET can simply be made again.
                failure["reason"] = "os_error"
                failure["error_type"] = "TimeoutError"
                failure["timed_out"] = True
                failure["retryable"] = error.endpoint.startswith("GET ")
            refused = _refused_authorization_codes(error.detail)
            if refused is not None:
                # Refused by the backend, which checks the approval again before it writes anything.
                failure["reason"] = "campaign_authorization_refused"
                failure["codes"] = refused
            if error.status == 409 and error.payload.get("code") == "unit_busy":
                # The unit already has a live Console job. Nothing was started; the job named is the
                # one to wait for or cancel, and a start that timed out on the caller's side is found here.
                failure["reason"] = "unit_busy"
                failure["live_job_id"] = str(error.payload.get("live_job_id") or "")
                failure["repository_run_manifest"] = str(error.payload.get("repository_run_manifest") or "")
            if error.status == 409 and error.payload.get("code") == "viewing_restore_active":
                # The unit is restored for viewing in MS-DIAL: nothing was started, and no Console starts on it
                # until msdial_undo_project_restore takes the restore back.
                failure["reason"] = "viewing_restore_active"
                failure["restore_id"] = str(error.payload.get("restore_id") or "")
                failure["repository_run_manifest"] = str(error.payload.get("repository_run_manifest") or "")
            if error.status is not None:
                failure["http_status"] = error.status
            if error.trace:
                failure["trace"] = error.trace
            return failure
        except CuratedSelectionError as error:
            # A triage the unit was to be held to does not hold (0.5.69): its code, never retried.
            return error.failure()
        except CampaignAuthorizationError as error:
            return {
                "ok": False,
                "reason": "campaign_authorization_refused",
                "codes": list(error.codes),
                "detail": str(error),
                "error_type": type(error).__name__,
            }
        except (ValueError, FileNotFoundError, json.JSONDecodeError) as error:
            refused = _refused_extractor_codes(str(error))
            if refused is not None:
                # A campaign asked for a verified, pinned raw-metadata extractor and the one selected is
                # not. A missing precondition of the campaign, not a failure of the unit.
                return {
                    "ok": False,
                    "reason": "raw_metadata_extractor_refused",
                    "codes": refused,
                    "detail": str(error),
                    "error_type": type(error).__name__,
                }
            if str(error).startswith("viewing_restore_refused:"):
                # A restore for viewing, or its undo, refused before anything was written.
                return {
                    "ok": False,
                    "reason": "viewing_restore_refused",
                    "detail": str(error),
                    "error_type": type(error).__name__,
                }
            return {
                "ok": False,
                "reason": "validation_error",
                "detail": str(error),
                "error_type": type(error).__name__,
            }
        except OSError as error:
            # A unit manifest held by another writer, or kept unreadable by renames, for longer than the
            # manifest layer waits: nothing was changed, and the same call can be repeated. These were
            # unmapped, while the JSONDecodeError a torn read gave before them was mapped.
            from .repository_reanalysis import ManifestBusyError

            busy = isinstance(error, ManifestBusyError)
            return {
                "ok": False,
                "reason": "manifest_busy" if busy else "os_error",
                "retryable": busy,
                "detail": str(error),
                "error_type": type(error).__name__,
            }

    return wrapped


def _refused_codes(detail: str, token: str) -> list[str] | None:
    text = str(detail or "")
    if not text.startswith(token) or "]" not in text:
        return None
    return [item.strip() for item in text[len(token):text.index("]")].split(",") if item.strip()]


def _refused_authorization_codes(detail: str) -> list[str] | None:
    return _refused_codes(detail, "campaign_authorization_refused [")


def _refused_extractor_codes(detail: str) -> list[str] | None:
    return _refused_codes(detail, "raw_metadata_extractor_refused [")


def _campaign_authorization(
    path: str,
    manifest_or_project: dict[str, Any],
    boundary: Any,
    entry_point: str,
    raw_retention_policy: str | None = None,
) -> dict[str, Any] | None:
    """Validate a campaign approval for one unit and boundary; None when none was passed.

    Accepts a unit manifest (which may name a split parent) or a project from a handoff.
    """
    from .campaign_authorization import authorize, unit_identity

    if not str(path or "").strip():
        return None
    if isinstance(manifest_or_project.get("project"), dict):
        unit, parent = unit_identity(manifest_or_project)
    else:
        unit, parent = str(manifest_or_project.get("analysis_unit_id") or ""), ""
    return authorize(
        path,
        unit,
        boundary,
        entry_point=entry_point,
        parent_unit_id=parent,
        raw_retention_policy=raw_retention_policy,
    )


def _campaign_coverage(path: str, unit_id: str, raw_retention_policy: str) -> dict[str, Any] | None:
    """Whether a campaign approval would cover one unit's download, for the plan tools.

    A unit it does not cover is reported, not refused; only a record that cannot be read, or is itself
    invalid, raises.
    """
    from .campaign_authorization import load_campaign_authorization

    authorization = load_campaign_authorization(path)
    if authorization is None:
        return None
    verdict = authorization.check(unit_id, 1, raw_retention_policy=raw_retention_policy)
    return {
        "approval_id": authorization.approval_id,
        "manifest_digest": authorization.manifest_digest,
        "valid": verdict["valid"],
        "codes": verdict["codes"],
        "reasons": verdict["reasons"],
    }


def _campaign_converts_mzxml(path: str, unit_id: str, raw_retention_policy: str | None) -> bool:
    """Whether a unit's mzXML is converted: only where a campaign approval covers its download (boundary 1).

    Only a campaign converts (EligibilityPolicy.convert_mzxml). An approval that does not cover the unit
    converts nothing here, and the tool that crosses the boundary refuses it; only a record that cannot be
    read, or is itself invalid, raises, as it would there.
    """
    if not str(path or "").strip() or not unit_id:
        return False
    coverage = _campaign_coverage(path, unit_id, raw_retention_policy)
    return bool(coverage and coverage["valid"])


def _repository_unit(
    download_job_id: str, manifest_path: str, host: str, port: int
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """The unit a repository tool acts on: by manifest when one is named, else by its download job.

    The manifest route needs no backend and no registry entry, which is the point: the job registry keeps
    only its hundred newest jobs, and a unit reached weeks after its download would otherwise be lost.
    """
    if str(manifest_path or "").strip():
        from .repository_reanalysis import load_unit_manifest

        return None, load_unit_manifest(manifest_path)
    if not str(download_job_id or "").strip():
        raise ValueError("Provide download_job_id or manifest_path.")
    return _repository_download_job(download_job_id, host, port)


def _analysis_intent(value: str) -> dict[str, Any]:
    purpose = " ".join(str(value or "").split())
    return {
        "purpose": purpose,
        "confirmed": bool(purpose),
        "pending_decisions": [] if purpose else ["analysis_purpose"],
        "prompt": (
            "State the scientific purpose of this reanalysis, including the biological comparison, "
            "whether annotation or comparative profiling is central, and the outputs needed."
            if not purpose
            else "Use this purpose when proposing Class, contrasts, annotation, QA, and outputs."
        ),
    }


def _repository_download_blockers(
    project: dict[str, Any],
    intent: dict[str, Any],
    required_bytes: int,
    maximum_bytes: int,
    allow_preflight: bool,
) -> list[str]:
    blocking = list(project.get("blocking_reasons", []))
    preflight_exception = (
        allow_preflight and project.get("selection_status") == "raw_metadata_required"
    )
    if preflight_exception:
        blocking = [
            item for item in blocking if not str(item).startswith("technical_metadata:")
        ]
    elif not project.get("eligible"):
        blocking.extend(project.get("exclusion_reasons", []))
        blocking.extend(project.get("review_reasons", []))
    if not intent["confirmed"]:
        blocking.append("analysis_purpose:missing")
    if required_bytes > maximum_bytes:
        blocking.append("size_limit:exceeded")
    return list(dict.fromkeys(str(item) for item in blocking if str(item).strip()))


def _load_analysis_unit_handoff(
    handoff: dict[str, Any] | None = None, handoff_path: str = ""
) -> dict[str, Any] | None:
    if handoff is not None and handoff_path:
        raise ValueError("Provide analysis_unit_handoff or analysis_unit_handoff_path, not both.")
    if handoff is not None:
        return handoff
    if not handoff_path:
        return None
    path = Path(handoff_path).expanduser().resolve()
    if not path.is_file():
        raise FileNotFoundError(f"Analysis-unit handoff was not found: {path}")
    loaded = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(loaded, dict):
        raise ValueError("Analysis-unit handoff file must contain one JSON object.")
    return loaded


def _repository_download_job(
    job_id: str, host: str, port: int
) -> tuple[dict[str, Any], dict[str, Any]]:
    job = _request_json(
        "GET",
        f"/api/jobs/{job_id}?detail=full",
        host=host,
        port=port,
        timeout=30,
    )
    # A part of a split unit has no download of its own, and is addressed through a job record the
    # split registered for it; its manifest names the parent whose raw files it reads.
    if job.get("kind") not in {"repository_download", "repository_split_part"}:
        raise RuntimeError(f"Job {job_id} is not a repository download job.")
    if job.get("status") != "completed":
        raise RuntimeError(
            f"Repository download job {job_id} is {job.get('status', 'unknown')}; "
            "wait for completion before preparing the analysis."
        )
    result = job.get("result") or {}
    manifest_path = Path(str(result.get("manifest_path") or "")).expanduser()
    if not manifest_path.is_file():
        raise FileNotFoundError(
            f"Repository run manifest was not found for job {job_id}: {manifest_path}"
        )
    from .repository_reanalysis import read_manifest

    manifest = read_manifest(manifest_path)
    manifest["manifest_path"] = str(manifest_path.resolve())
    return job, manifest


def _repository_project_summary(
    project: dict[str, Any], workspace: dict[str, Any]
) -> dict[str, Any]:
    return {
        "repository": project.get("repository"),
        "accession": project.get("accession"),
        "analysis_unit_id": project.get("analysis_unit_id", ""),
        "title": project.get("title"),
        "public_url": project.get("public_url"),
        "publications": project.get("publications", []),
        "publication_status": project.get("publication_status", "none_recorded"),
        "sample_count": project.get("sample_count") or len(workspace.get("rows", [])),
        "file_count": len(project.get("files", [])),
        "total_download_bytes": project.get("total_download_bytes", 0),
        "download_scope": project.get("download_scope", {}),
        "separation": workspace.get("separation"),
        "acquisition_mode": workspace.get("acquisition_mode"),
        "ion_mode": workspace.get("ion_mode"),
        "target_omics": workspace.get("target_omics"),
        "selection_status": project.get("selection_status"),
        "eligible": bool(project.get("eligible")),
        "exclusion_reasons": project.get("exclusion_reasons", []),
        "review_reasons": project.get("review_reasons", []),
        "warnings": project.get("warnings", []),
        "blocking_reasons": project.get("blocking_reasons", []),
        "pending_decisions": project.get("pending_decisions", []),
    }


def _required_download_size(project: dict[str, Any]) -> dict[str, Any]:
    """Resolve the safety-limit byte count for one project.

    ``CLAUDE.md`` designates the actual required bundle bytes as the download
    approval and safety-limit quantity, so it may never be taken on the handoff's
    word alone; see ``resolve_required_download_bytes``.
    """
    from .repository_reanalysis import resolve_required_download_bytes

    return resolve_required_download_bytes(
        (project.get("download_scope") or {}).get("bundle_bytes"),
        project.get("total_download_bytes"),
    )


# The blocking reason a unit carries when the Catalog's analysis-input counts and its own listing disagree.
ANALYSIS_INPUT_COUNT_MISMATCH = "analysis_input:count_mismatch"
# Catalog issue codes that already block the unit, and under which sample rows and inputs may not pair up.
_CATALOG_BLOCKING_INPUT_ISSUES = frozenset(
    {
        "container_shared_by_samples",
        "sample_without_container",
        "container_without_sample",
        "declared_directory_not_msdial_input",
    }
)


def _inputs_unpaired_with_rows(inputs: list[dict[str, Any]], samples: list[dict[str, Any]]) -> list[str]:
    """Where the Catalog's declared inputs and its sample rows do not pair one to one; [] where they do.

    ONE INPUT PER SAMPLE ROW, NOT PER SAMPLE ID. A repository lists each injection as a row of its own, and
    the rows of one sample share its id: MetaboBank MTBKS64 names S01 in two rows, Assay Names S01_M01 and
    S01_M02, one per .RAW. The Catalog lists one input per row, each with the row's sample_id, and counts
    them alike (analysis_input_count and analytical_sample_count are both the inputs), so this check, which
    read a second input of S01 as a second input of one row, blocked a consistent unit before its download.
    Each input names a sample that has rows; a sample is named by as many inputs as it has rows; and where
    it has more than one, each of its inputs is the row whose raw_file is the input's path (or, for an
    archived container, its archive's) - the path the Catalog's projection writes into the row it attributed
    the input to - else the one of them with the input's file name. Two inputs on one row, or an input none
    of its sample's rows names, is still a disagreement.
    """
    from .repository_metadata import rows_naming_input

    problems: list[str] = []
    claimed = [str(item.get("sample_id") or "") for item in inputs]
    rows_of: dict[str, list[dict[str, Any]]] = {}
    for item in samples:
        rows_of.setdefault(str(item.get("sample_id") or ""), []).append(item)
    if len(samples) != len(inputs):
        problems.append(f"{len(samples)} sample rows are listed for {len(inputs)} analysis inputs")
    if any(not value or value not in rows_of for value in claimed):
        problems.append("an analysis input names no sample row of this unit")
    shared_row = False
    unnamed: list[str] = []
    for sample_id, count in Counter(claimed).items():
        rows = rows_of.get(sample_id) or []
        if not sample_id or not rows:
            continue
        if len(rows) == 1:
            shared_row = shared_row or count > 1
            continue
        if count > len(rows):
            problems.append(f"{count} analysis inputs name the {len(rows)} sample rows of sample {sample_id!r}")
            continue
        taken: set[int] = set()
        for item in inputs:
            if str(item.get("sample_id") or "") != sample_id:
                continue
            # As the analysis-CSV builder pairs it after the download (rows_naming_input): by path, else name.
            found = rows_naming_input((item.get("path"), item.get("archive")), rows, range(len(rows)))
            if len(found) != 1:
                unnamed.append(str(item.get("path") or ""))
            elif found[0] in taken:
                shared_row = True
            else:
                taken.add(found[0])
    if shared_row:
        problems.append("two analysis inputs name the same sample row")
    if unnamed:
        problems.append(
            "analysis inputs of a sample that several rows describe are named by none, or by more than one, of "
            "those rows' raw files: " + ", ".join(sorted(unnamed, key=str.casefold)[:5])
        )
    return problems


def _handoff_analysis_inputs(
    handoff: dict[str, Any],
    unit_id: str,
    files: list[dict[str, Any]],
    samples: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """The Catalog's declared analysis inputs, and whether its counts agree with its own listing.

    Catalog 0.6.0 lists one analysis input per sample row (analysis_input_model one-input-per-sample.v1):
    a Waters .raw or Agilent/Bruker .d folder is one input and its files are members. The list is inline,
    or in analysis_input_manifest_path when the handoff omits it, as files and samples may be. A handoff
    without analysis_input_model predates it and returns ([], {}).

    The check compares the counts the handoff states with the lists it carries: analysis_input_count,
    analytical_sample_count and download_scope.analysis_file_count against the inputs; each vendor folder
    against the members listed for it; and, where no Catalog issue already blocks the unit, the sample rows
    against the inputs, one input per row (_inputs_unpaired_with_rows: rows may share a sample id). A
    disagreement is returned as {"status": "failed", "problems": [...]}, for the caller to record against
    this unit, never raised.
    """
    if "analysis_input_model" not in handoff:
        return [], {}
    payload = handoff.get("analysis_inputs") or []
    if handoff.get("analysis_inputs_omitted") or (
        not payload and handoff.get("analysis_inputs_declared") and handoff.get("analysis_input_manifest_path")
    ):
        path = Path(str(handoff.get("analysis_input_manifest_path") or "")).expanduser().resolve()
        if not path.is_file():
            raise FileNotFoundError(
                f"External analysis-input manifest for analysis unit {unit_id} was not found: {path}"
            )
        payload = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(payload, list):
            raise ValueError("External analysis-unit input manifest must contain a JSON array.")
    inputs = [dict(item) for item in payload if isinstance(item, dict)]
    problems: list[str] = []
    declared = handoff.get("analysis_inputs_declared")
    if declared is not None and bool(declared) != bool(inputs):
        problems.append(
            f"the handoff says analysis_inputs_declared={bool(declared)} but lists {len(inputs)} inputs"
        )
    scope = handoff.get("download_scope") or {}
    for label, value in (
        ("analysis_input_count", handoff.get("analysis_input_count")),
        ("analytical_sample_count", handoff.get("analytical_sample_count")),
        ("download_scope.analysis_file_count", scope.get("analysis_file_count")),
    ):
        if value is not None and int(value or 0) != len(inputs):
            problems.append(f"{label} is {int(value or 0)} but {len(inputs)} analysis inputs are listed")
    paths = [str(item.get("path") or "").replace("\\", "/").strip().rstrip("/").casefold() for item in inputs]
    if "" in paths:
        problems.append("an analysis input names no path")
    doubled = sorted(path for path, count in Counter(paths).items() if path and count > 1)
    if doubled:
        problems.append("analysis inputs listed twice: " + ", ".join(doubled[:5]))
    listed_members: dict[str, int] = {}
    for item in files:
        if item["role"] == "vendor_folder_member":
            key = str(item.get("container") or "").replace("\\", "/").strip().rstrip("/").casefold()
            listed_members[key] = listed_members.get(key, 0) + 1
    folders = {
        path: item for path, item in zip(paths, inputs) if str(item.get("kind") or "") == "vendor_folder"
    }
    for path, item in folders.items():
        count = listed_members.get(path, 0)
        if not count:
            problems.append(f"vendor folder {item.get('path')} has no member in the file listing")
        elif item.get("member_count") is not None and int(item.get("member_count") or 0) != count:
            problems.append(
                f"vendor folder {item.get('path')} declares {int(item.get('member_count') or 0)} members "
                f"but the file listing holds {count}"
            )
    orphans = sorted(key or "(none)" for key in listed_members if key not in folders)
    if orphans:
        problems.append("folder members of a folder no analysis input names: " + ", ".join(orphans[:5]))
    listed_names = {str(item["name"]).replace("\\", "/").casefold() for item in files}
    for item in inputs:
        archive = str(item.get("archive") or "").replace("\\", "/").casefold()
        if str(item.get("kind") or "") == "archived_container" and archive and archive not in listed_names:
            problems.append(f"archived container {item.get('path')} names an archive the file listing lacks")
    blocked = {
        str(item.get("code") or "")
        for item in handoff.get("analysis_input_issues") or []
        if isinstance(item, dict) and item.get("blocking")
    } & _CATALOG_BLOCKING_INPUT_ISSUES
    if inputs and not blocked:
        # One input per sample row, each naming a row that exists. Where the Catalog already blocks the
        # unit for the way rows and folders pair, the pairing is its issue to report, not a count mismatch.
        problems.extend(_inputs_unpaired_with_rows(inputs, samples))
    if not problems:
        return inputs, {"status": "passed", "analysis_inputs": len(inputs), "members": sum(listed_members.values())}
    return inputs, {
        "status": "failed",
        "code": ANALYSIS_INPUT_COUNT_MISMATCH,
        "problems": [
            f"Analysis unit {unit_id}: the Catalog's analysis-input counts disagree with its listing: {problem}."
            for problem in problems
        ],
        "analysis_inputs": len(inputs),
        "sample_rows": len(samples),
        "members": sum(listed_members.values()),
    }


def _project_from_analysis_unit_handoff(
    handoff: dict[str, Any],
    repository: str = "",
    accession: str = "",
    *,
    convert_mzxml: bool = False,
    campaign_authorization_path: str = "",
    raw_retention_policy: str | None = None,
    curated_selection: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """A Catalog handoff as the project the download tools judge.

    ``convert_mzxml`` is set only where a campaign approval covers the unit (_campaign_converts_mzxml): its
    mzXML then plans a conversion the lease makes. Otherwise an mzXML or mzData excludes the unit before
    download, as it always did.

    ``curated_selection`` (0.5.69) is _curated_selection_context's: a triage file the unit is held to. Its kept rows
    and added members replace the handoff's sample rows, one analysis input for each is declared by its archive member
    path, the triage's polarity and acquisition replace the Catalog's, and repository_metadata.curated_selection
    records it (msdial_app.curated_selection). A triage that does not hold raises CuratedSelectionError here, before download.
    Without it nothing changes.
    """
    from .repository_reanalysis import requires_msdial_conversion

    if handoff.get("schema") != "msdial-repository-reanalysis-handoff.v1":
        raise ValueError("Unsupported or missing repository reanalysis handoff schema.")
    handoff_repository = str(handoff.get("repository") or "").strip()
    handoff_accession = str(handoff.get("accession") or "").strip()
    unit_id = str(handoff.get("analysis_unit_id") or "").strip()
    if not handoff_repository or not handoff_accession or not unit_id:
        raise ValueError("Handoff repository, accession, and analysis_unit_id are required.")
    if repository and repository != handoff_repository:
        raise ValueError("Handoff repository does not match the requested repository.")
    if accession and accession != handoff_accession:
        raise ValueError("Handoff accession does not match the requested accession.")
    settings = dict(handoff.get("technical_settings") or {})
    file_payload = handoff.get("files") or []
    if handoff.get("files_omitted"):
        file_path = Path(str(handoff.get("file_manifest_path") or "")).expanduser().resolve()
        if not file_path.is_file():
            raise FileNotFoundError(
                f"External file manifest for analysis unit {unit_id} was not found: {file_path}"
            )
        file_payload = json.loads(file_path.read_text(encoding="utf-8-sig"))
        if not isinstance(file_payload, list):
            raise ValueError("External analysis-unit file manifest must contain a JSON array.")
    files = []
    for item in file_payload:
        path = str(item.get("path") or "").strip()
        url = str(item.get("download_url") or "").strip()
        if not path or not url:
            raise ValueError(f"Analysis unit {unit_id} contains a file without path/download_url.")
        # A vendor_folder_member keeps its role: it is downloaded and checksummed, and is never an input,
        # so neither eligibility nor the allow-list reads it as one (a Waters _FUNC001.DAT is not a .dat
        # file to convert). Its container says which folder it makes up.
        role = str(item.get("role") or "raw")
        if role in {"raw", "converted"} and (
            bool(item.get("requires_conversion")) or requires_msdial_conversion(path)
        ):
            role = "requires_conversion"
        files.append(
            {
                "name": path,
                "size_bytes": int(item.get("size_bytes") or 0),
                "url": url,
                "role": role,
                "checksum": str(item.get("checksum") or ""),
                "container": str(item.get("container") or ""),
            }
        )
    if not files:
        raise ValueError(f"Analysis unit {unit_id} contains no downloadable files.")
    scope = dict(handoff.get("download_scope") or {})
    declared_file_count = scope.get("file_count")
    if declared_file_count is not None and int(declared_file_count) != len(files):
        raise ValueError(
            f"Analysis unit {unit_id} declares {declared_file_count} files but provides {len(files)}."
        )
    manifest_bytes = sum(item["size_bytes"] for item in files)
    declared_bundle_bytes = scope.get("bundle_bytes")
    if (
        declared_bundle_bytes is not None
        and manifest_bytes > 0
        and int(declared_bundle_bytes) < manifest_bytes
    ):
        raise ValueError(
            f"Analysis unit {unit_id} declares a {int(declared_bundle_bytes)}-byte bundle "
            f"but its file manifest totals {manifest_bytes} bytes."
        )
    common_attributes = dict(handoff.get("unit_attributes") or {})
    sample_payload = handoff.get("sample_metadata") or []
    if handoff.get("sample_metadata_omitted"):
        sample_path = Path(str(handoff.get("sample_table_path") or "")).expanduser().resolve()
        if not sample_path.is_file():
            raise FileNotFoundError(
                f"External sample table for analysis unit {unit_id} was not found: {sample_path}"
            )
        sample_payload = json.loads(sample_path.read_text(encoding="utf-8-sig"))
        if not isinstance(sample_payload, list):
            raise ValueError("External analysis-unit sample table must contain a JSON array.")
    samples = [
        {
            "sample_id": str(item.get("sample_id") or ""),
            "raw_file": str(item.get("raw_file") or ""),
            "values": {
                **common_attributes,
                **dict(item.get("attributes") or item.get("values") or {}),
            },
        }
        for item in sample_payload
    ]
    declared_sample_count = handoff.get("sample_count")
    if declared_sample_count is not None and int(declared_sample_count) != len(samples):
        raise ValueError(
            f"Analysis unit {unit_id} declares {declared_sample_count} sample rows but provides {len(samples)}."
        )
    catalog_row_count = len(samples)
    curated: dict[str, Any] | None = None
    if curated_selection is not None:
        from .curated_selection import apply_curated_selection

        curated = apply_curated_selection(handoff=handoff, samples=samples, **curated_selection)
    if curated is None:
        analysis_inputs, input_check = _handoff_analysis_inputs(handoff, unit_id, files, samples)
    else:
        # THE TRIAGE'S ROWS AND INPUTS, NOT THE CATALOG'S. The Catalog's whole-study attribution is what the triage
        # replaces (stage3b, 2026-11-15), so its count check is recorded and judges nothing: the inputs are the kept
        # rows' archive members, declared by path, and the lease's exact path match admits only them.
        try:
            _catalog_inputs, catalog_check = _handoff_analysis_inputs(handoff, unit_id, files, samples)
        except (OSError, ValueError) as error:
            catalog_check = {"status": "unread", "problems": [str(error)]}
        samples = curated["samples"]
        analysis_inputs = curated["analysis_inputs"]
        input_check = {
            "status": "superseded_by_curated_selection",
            "analysis_inputs": len(analysis_inputs),
            "catalog": catalog_check,
        }
        scope = {**scope, "analysis_file_count": len(analysis_inputs)}
        settings = {
            **settings,
            "ion_mode": curated["ion_mode"],
            **({"acquisition_mode": curated["acquisition_mode"]} if curated["acquisition_mode"] else {}),
        }
    untargeted = _optional_bool(settings.get("untargeted"))
    project = {
        "repository": handoff_repository,
        "accession": handoff_accession,
        "analysis_unit_id": unit_id,
        "source_subrecord_id": str(handoff.get("source_subrecord_id") or ""),
        "title": str(handoff.get("title") or handoff_accession),
        "description": str(handoff.get("description") or ""),
        "public_url": str(handoff.get("repository_url") or ""),
        "separation": str(settings.get("separation") or "Unknown"),
        "acquisition_mode": str(settings.get("acquisition_mode") or "Unknown"),
        "ion_mode": str(settings.get("ion_mode") or "Unknown"),
        "untargeted": untargeted,
        # The rows, not the distinct ids, where the Catalog counted no input: replicate rows share an id, and
        # each is an injection (MetaboLights MTBLS291 lists 40 mzML in the rows of 8 samples). A curated selection's
        # count is its kept rows' and added members'.
        "sample_count": (
            len(samples)
            if curated is not None
            else int(
                handoff.get("analytical_sample_count")
                or scope.get("analysis_file_count")
                or sum(1 for item in samples if item["sample_id"])
            )
        ),
        "files": files,
        "publications": list(handoff.get("publications") or []),
        "publication_status": str(handoff.get("publication_status") or "not_retrieved"),
        "sample_metadata": samples,
        "total_download_bytes": sum(item["size_bytes"] for item in files),
        "warnings": list(handoff.get("warnings") or []),
        "selection_status": "unreviewed",
        "review_reasons": [],
        "eligible": False,
        "exclusion_reasons": [],
        "download_scope": scope,
        "class_proposal": curated["class_proposal"] if curated is not None else handoff.get("class_proposal"),
        "blocking_reasons": [],
        "pending_decisions": [],
        "repository_metadata": {"catalog_handoff": handoff},
        "analysis_inputs": analysis_inputs,
        "analysis_inputs_declared": bool(analysis_inputs),
        "analysis_input_issues": [
            dict(item) for item in handoff.get("analysis_input_issues") or [] if isinstance(item, dict)
        ],
        "split_hint": handoff.get("split_hint") if isinstance(handoff.get("split_hint"), dict) else None,
    }
    if input_check:
        project["repository_metadata"]["analysis_input_check"] = input_check
    if curated is not None:
        # A child of a Both unit is a campaign unit of its own, keyed as split parts are (<unit_id>-<child_key>), with
        # a workspace of its own; the Catalog's unit id stays in catalog_handoff and in the record.
        project["analysis_unit_id"] = curated["key"]
        project["repository_metadata"]["curated_selection"] = curated["provenance"]
    from . import campaign_separation

    decision = campaign_separation.resolve(
        handoff, project["analysis_unit_id"], campaign_authorization_path, raw_retention_policy
    )
    if decision:
        project["repository_metadata"][campaign_separation.RESULT] = decision
        project["separation"] = "LC-MS"
        project["acquisition_mode"] = "Unknown"
    from .repository_reanalysis import EligibilityPolicy, evaluate_eligibility, project_from_dict

    typed = evaluate_eligibility(
        project_from_dict(project),
        EligibilityPolicy(
            max_download_bytes=max(int(scope.get("bundle_bytes") or 0), project["total_download_bytes"], 1),
            max_samples=max(project["sample_count"], 1),
            require_known_size=False,
            require_untargeted=True,
            convert_mzxml=convert_mzxml,
        ),
    )
    declared_blocks = [str(item) for item in handoff.get("blocking_reasons") or []]
    technical_blocks = [item for item in declared_blocks if item.startswith("technical_metadata:")]
    decision_blocks = [item for item in declared_blocks if not item.startswith("technical_metadata:")]
    if technical_blocks and not typed.exclusion_reasons:
        typed.review_reasons = list(dict.fromkeys([*typed.review_reasons, *technical_blocks]))
        typed.eligible = False
        typed.selection_status = "raw_metadata_required"
    if input_check.get("status") == "failed":
        # A FAILURE RECORD FOR THIS UNIT, NOT AN EXCEPTION FOR THE BATCH. The Catalog's counts and its own
        # listing disagree, so which folder is which sample cannot be relied on; the unit is excluded with
        # the reason, and a batch or campaign planning it goes on to the next unit.
        decision_blocks.append(ANALYSIS_INPUT_COUNT_MISMATCH)
        typed.exclusion_reasons = list(
            dict.fromkeys([*typed.exclusion_reasons, *input_check["problems"]])
        )
        typed.review_reasons = []
        typed.eligible = False
        typed.selection_status = "excluded"
    typed.blocking_reasons = list(dict.fromkeys(decision_blocks))
    typed.pending_decisions = [
        "class_proposal" for item in decision_blocks if item == "class_proposal:missing"
    ]
    if curated is not None:
        record = curated["provenance"]
        typed.evidence.append(
            f"Inputs fixed by the curated selection {record['triage_sha256']} ({record['standing']}): "
            f"{record['rows_kept_count']} of the Catalog unit's {catalog_row_count} rows kept"
            + (f" and {record['added_members_admitted_count']} archive member(s) no row names admitted "
               + ("beside them" if record["rows_kept_count"] else "in their place")
               if record.get("added_members_admitted_count") else "")
            + ", "
            f"{record['rows_dropped_count']} dropped with reasons; decided by "
            f"{record['decided_by'].get('model') or 'an agent'} with skill {record['decided_by'].get('skill')} "
            f"{record['decided_by'].get('skill_version')}."
        )
    project = typed.as_dict()
    from .repository_metadata import metadata_workspace

    workspace = metadata_workspace(project)
    workspace["target_omics"] = str(settings.get("target_omics") or "Unknown")
    return project, workspace


def _curated_selection_context(
    curated_selection_path: str,
    handoff: dict[str, Any],
    handoff_path: str = "",
    *,
    child_key: str = "",
    original_handoff_sha256: str = "",
    original_handoff_path: str = "",
    validator: dict[str, Any] | None = None,
    campaign_authorization_path: str = "",
    decision_record_path: str = "",
) -> dict[str, Any] | None:
    """What _project_from_analysis_unit_handoff holds a unit to: the triage read and hashed, or None without one.

    THE DECISION RECORD (msdial-llm-decision-record.v1) is ``decision_record_path`` where given, else
    ``<triage file stem>.record.json`` beside the triage (curated_selection.decision_record_candidates). Its
    payload.sha256 must be the triage's, its sha256 is bound, and the archive listing(s) it binds (inputs[] role
    archive_listing, read relative to the record and checked against their sha256) give crc32 and size to
    ``selection_sha256`` (msdial-selection-canonical.v1).

    THE HANDOFF is tied to the triage's catalog_handoff_sha256: the handoff file read here is it; or
    ``original_handoff_path`` names the triaged original; or ``original_handoff_sha256`` is asserted for a copy and the
    decision record's catalog_handoff input holds those bytes. In the last two the original is hashed (it must be the
    triaged sha256) and the copy must hold its every value but the rewritten sidecar paths and what the Class decides
    (curated_selection.verify_handoff_copy, HANDOFF_CLASS_KEYS, WS0 decision F: the triage binds the evidence it read,
    the Class binds through its own ratification; both sides' Class is recorded in original_handoff.class, and the
    copy's own blocking_reasons hold the unit as any handoff's do). An asserted sha256 for a copy whose bytes differ,
    with no original to compare it with, is refused (curated_selection_handoff_mismatch). Where the campaign approval names its manifest,
    the manifest's entry for the unit (``<unit_id>`` or ``<unit_id>-<child_key>``) must carry this triage's sha256,
    the record's where it names one, and the selection_sha256 where it names one.
    """
    if not str(curated_selection_path or "").strip():
        if str(child_key or "").strip():
            raise ValueError("curated_selection_child_key names a child of a triage, and needs curated_selection_path.")
        if str(decision_record_path or "").strip():
            raise ValueError("decision_record_path binds a triage's record, and needs curated_selection_path.")
        return None
    from .curated_selection import (
        CURATED_SELECTION_HANDOFF_MISMATCH,
        CuratedSelectionError,
        campaign_selection,
        load_triage,
        read_decision_record,
        sha256_file,
        verify_handoff_copy,
    )

    triage, triage_sha, triage_location = load_triage(curated_selection_path)
    record, listing, record_handoff = read_decision_record(triage_location, triage, triage_sha, decision_record_path)
    handoff_sha = ""
    if str(handoff_path or "").strip():
        handoff_sha = sha256_file(Path(handoff_path).expanduser())
    asserted = str(original_handoff_sha256 or "").strip().casefold()
    original = None
    if str(original_handoff_path or "").strip():
        original = {**verify_handoff_copy(original_handoff_path, handoff), "source": "original_handoff_path"}
    elif asserted and asserted != handoff_sha and record_handoff is not None:
        # WS0 decision 7: the copy is verified against the triaged bytes the decision record kept.
        named = str(((record or {}).get("catalog_handoff_input") or {}).get("sha256") or "")
        if named != asserted:
            raise CuratedSelectionError(
                CURATED_SELECTION_HANDOFF_MISMATCH,
                f"The decision record's catalog_handoff input is {named or '(no sha256)'}, not the triaged handoff "
                f"{asserted} the caller names.",
            )
        original = {**verify_handoff_copy(record_handoff, handoff), "source": "decision_record_input"}
    from .curated_selection import run_key

    child = str(child_key or "").strip()
    # <unit_id>, <unit_id>-<child_key>, or <unit_id>-pos / -neg for a polarity_split child (0.5.70): the key the
    # approved manifest names the run under. A malformed polarity_split is refused here, before anything is read.
    key = run_key(str(handoff.get("analysis_unit_id") or ""), triage, child)
    return {
        "triage": triage,
        "triage_sha256": triage_sha,
        "triage_path": str(triage_location),
        "handoff_file_sha256": handoff_sha,
        "original_handoff_sha256": asserted,
        "original_handoff": original,
        "child_key": child,
        "validator": dict(validator) if validator else None,
        "campaign": campaign_selection(campaign_authorization_path, key),
        "record": record,
        "listing": listing,
    }


def _apply_workspace_unit_key(project: dict[str, Any], workspace_unit_key: str, catalog_unit_id: str) -> None:
    """Record the workspace folder name a caller chose for this run (WS0 decision 5): a child or a reopened unit gets
    a workspace of its own, so an earlier run's artifacts are never overwritten. Validated by
    repository_reanalysis.validate_workspace_unit_key (safe characters; starts with the Catalog unit id). The unit's
    analysis_unit_id, its campaign coverage and its store claims are unchanged; only the folder differs."""
    text = str(workspace_unit_key or "").strip()
    if not text:
        return
    from .repository_reanalysis import validate_workspace_unit_key

    metadata = dict(project.get("repository_metadata") or {})
    metadata["workspace_unit_key"] = validate_workspace_unit_key(text, catalog_unit_id)
    project["repository_metadata"] = metadata


def _curated_unit_key(handoff: dict[str, Any], curated: dict[str, Any] | None) -> str:
    """The campaign unit key of a handoff's unit: its id, <id>-<child_key> for a triage child, or <id>-pos / <id>-neg
    for a polarity_split child (curated_selection.run_key, 0.5.70)."""
    key = str(handoff.get("analysis_unit_id") or "").strip()
    if curated is None:
        return key
    from .curated_selection import run_key

    return run_key(key, curated.get("triage") or {}, str(curated.get("child_key") or ""))


def _repository_inspection(
    repository: str,
    accession: str,
    analysis_unit_handoff: dict[str, Any] | None,
    analysis_unit_handoff_path: str,
    host: str,
    port: int,
    campaign_authorization_path: str = "",
    raw_retention_policy: str | None = None,
    curated_selection_path: str = "",
    curated_selection_child_key: str = "",
    original_handoff_sha256: str = "",
    curated_selection_validator: dict[str, Any] | None = None,
    original_handoff_path: str = "",
    decision_record_path: str = "",
    workspace_unit_key: str = "",
) -> tuple[dict[str, Any], dict[str, Any]]:
    """The project and sample workspace of one unit's handoff, or of an accession inspected by the backend.

    A unit's mzXML plans a conversion only where ``campaign_authorization_path`` covers its download
    (_campaign_converts_mzxml); an accession inspected without a handoff is no campaign unit.

    ``curated_selection_path`` holds the unit to a triage file (_curated_selection_context); it needs a handoff, as
    does ``workspace_unit_key`` (_apply_workspace_unit_key).
    """
    analysis_unit_handoff = _load_analysis_unit_handoff(
        analysis_unit_handoff, analysis_unit_handoff_path
    )
    if str(curated_selection_path or "").strip() and not analysis_unit_handoff:
        raise ValueError("curated_selection_path holds a Catalog unit to its triage, and needs its handoff.")
    if str(workspace_unit_key or "").strip() and not analysis_unit_handoff:
        raise ValueError("workspace_unit_key names a Catalog unit's workspace, and needs its handoff.")
    if analysis_unit_handoff:
        from .catalog_reader import verify_handoff
        catalog_unit = verify_handoff(analysis_unit_handoff)
        curated = _curated_selection_context(
            curated_selection_path,
            analysis_unit_handoff,
            analysis_unit_handoff_path,
            child_key=curated_selection_child_key,
            original_handoff_sha256=original_handoff_sha256,
            original_handoff_path=original_handoff_path,
            validator=curated_selection_validator,
            campaign_authorization_path=campaign_authorization_path,
            decision_record_path=decision_record_path,
        )
        project, workspace = _project_from_analysis_unit_handoff(
            analysis_unit_handoff,
            repository,
            accession,
            campaign_authorization_path=campaign_authorization_path,
            raw_retention_policy=raw_retention_policy,
            convert_mzxml=_campaign_converts_mzxml(
                campaign_authorization_path, _curated_unit_key(analysis_unit_handoff, curated), raw_retention_policy
            ),
            curated_selection=curated,
        )
        _apply_workspace_unit_key(
            project, workspace_unit_key, str(analysis_unit_handoff.get("analysis_unit_id") or "").strip()
        )
        if catalog_unit:
            project["repository_metadata"]["catalog_classification"] = catalog_unit
        return project, workspace
    response = _request_json(
        "POST",
        "/api/repository/metadata/inspect",
        host=host,
        port=port,
        body={"repository": repository, "accession": accession},
        timeout=180,
    )
    project = response.get("project") or {}
    workspace = response.get("workspace") or {}
    from .repository_reanalysis import (
        EligibilityPolicy,
        evaluate_eligibility,
        project_from_dict,
    )

    typed = project_from_dict(project)
    typed = evaluate_eligibility(
        typed,
        EligibilityPolicy(
            max_download_bytes=max(typed.total_download_bytes, 1),
            max_samples=max(typed.sample_count or 1, 1),
            require_known_size=False,
            require_untargeted=True,
        ),
    )
    project = typed.as_dict()
    conflicts = _repository_technical_conflicts(workspace)
    for field, values in conflicts.items():
        project["eligible"] = False
        reason = f"Mixed {field} values in accession scope: {', '.join(values)}."
        project["review_reasons"].append(reason)
        project["warnings"].append(reason + " Select an analysis unit before reanalysis.")
        if field == "ion mode":
            workspace["ion_mode"] = None
        elif field == "separation":
            workspace["separation"] = None
        elif field == "acquisition mode":
            workspace["acquisition_mode"] = None
    if not project["eligible"] and not (
        project["exclusion_reasons"] or project["review_reasons"]
    ):
        project["review_reasons"] = ["Repository metadata requires review before reanalysis."]
    return project, workspace


def _repository_technical_conflicts(workspace: dict[str, Any]) -> dict[str, list[str]]:
    groups = {
        "ion mode": ("polarity", "ion mode"),
        "separation": ("method type", "separation mode"),
        "acquisition mode": ("acquisition mode", "acquisition type", "scan mode"),
    }
    values: dict[str, set[str]] = {key: set() for key in groups}
    for row in workspace.get("rows") or []:
        row_values = dict(row.get("values") or {})
        for name, value in row_values.items():
            normalized_name = str(name).strip().casefold()
            normalized_value = str(value or "").strip()
            if not normalized_value:
                continue
            for group, aliases in groups.items():
                if any(alias in normalized_name for alias in aliases):
                    values[group].add(normalized_value)
    return {
        key: sorted(items, key=str.casefold)
        for key, items in values.items()
        if len(items) > 1
    }


def _repository_answer_seed(
    workspace: dict[str, Any],
    manifest: dict[str, Any],
    output_root: str,
    raw_retention_policy: str,
) -> dict[str, Any]:
    separation = str(workspace.get("separation") or "").strip().casefold()
    project_type = ""
    if "gas" in separation or separation in {"gc", "gc-ms", "gcms"}:
        project_type = "gcms"
    elif "liquid" in separation or separation in {"lc", "lc-ms", "lcms"}:
        project_type = "lcms"

    raw_ion_mode = str(workspace.get("ion_mode") or "").strip().casefold()
    ion_mode = ""
    if "negative" in raw_ion_mode or raw_ion_mode == "neg":
        ion_mode = "Negative"
    elif "positive" in raw_ion_mode or raw_ion_mode == "pos":
        ion_mode = "Positive"

    raw_acquisition = str(workspace.get("acquisition_mode") or "").strip().casefold()
    acquisition_type = ""
    if "all-ion" in raw_acquisition or "all ion" in raw_acquisition or "aif" in raw_acquisition:
        acquisition_type = "AIF"
    elif "swath" in raw_acquisition or "dia" in raw_acquisition:
        acquisition_type = "SWATH"
    elif "dda" in raw_acquisition or "data-dependent" in raw_acquisition:
        acquisition_type = "DDA"

    answers: dict[str, Any] = {
        "parameter_strategy": "auto_peak_range",
        "target_peak_count_min": 3000,
        "target_peak_count_max": 6000,
        "smoothing_method": "TimeBasedLinearWeightedMovingAverage",
        "output_root": output_root,
        "export_folder_path": output_root,
        "generate_materials_methods": True,
        "workflow_overrides": {
            "repository_run_manifest": manifest["manifest_path"],
            "repository_raw_retention_policy": raw_retention_policy,
        },
    }
    if project_type:
        answers["project_type"] = project_type
        answers["run_qa"] = project_type == "lcms"
    if ion_mode and project_type == "lcms":
        answers["ion_mode"] = ion_mode
    target_omics = str(workspace.get("target_omics") or "").strip()
    if target_omics in {"Metabolomics", "Lipidomics"}:
        answers["target_omics"] = target_omics
    if acquisition_type:
        answers["acquisition_type"] = acquisition_type
    # Carried into the workflow so it reaches workflow-settings.json and, through it, the publication
    # provenance. A Methods section that names a Class grouping should be able to say which approved
    # proposal produced it, under what purpose and contrast, and from which prompt.
    provenance = workspace.get("class_proposal_provenance")
    if provenance:
        answers["workflow_overrides"]["class_proposal_provenance"] = provenance
    return answers


def _raw_metadata_extractor_candidates(configured: str = "") -> list[str]:
    """The extractors that exist, in the order a preflight tries them.

    The argument, then the raw_metadata_extractor_path setting, then MSDIAL_RAW_METADATA_EXTRACTOR, then the
    build in the msrawdataworkbench working checkout beside this one. raw_metadata_extractor_candidates
    labels each with its source; a campaign runs only the first, and never the working-checkout default.
    """
    from .raw_metadata_extractor import raw_metadata_extractor_candidates

    return [
        item["path"]
        for item in raw_metadata_extractor_candidates(configured, checkout_parent=ROOT.parent)
        if item["exists"]
    ]


def _launch_local_app(host: str, port: int, open_browser: bool) -> dict[str, Any]:
    from .server import Handler

    key = (host, int(port))
    existing = _EMBEDDED_SERVERS.get(key)
    if not existing or not existing[1].is_alive():
        server = ThreadingHTTPServer(key, Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        _EMBEDDED_SERVERS[key] = (server, thread)
    if open_browser:
        webbrowser.open(_base_url(host, port))
    deadline = time.time() + 15
    last = _status_or_error(host, port)
    while time.time() < deadline:
        time.sleep(0.5)
        last = _status_or_error(host, port)
        if last["running"]:
            break
    return last


def _local_listener(host: str, port: int) -> dict[str, Any]:
    try:
        import psutil
    except ImportError as error:
        raise RuntimeError(
            "Restart support requires psutil. Reinstall with: python -m pip install -e \".[mcp]\""
        ) from error
    listeners = []
    for connection in psutil.net_connections(kind="inet"):
        if connection.status != psutil.CONN_LISTEN or not connection.laddr:
            continue
        if int(connection.laddr.port) != int(port) or not connection.pid:
            continue
        address = str(connection.laddr.ip)
        if host in {"127.0.0.1", "localhost"} and address not in {"127.0.0.1", "::1"}:
            continue
        listeners.append(connection.pid)
    pids = sorted(set(listeners))
    if len(pids) != 1:
        raise RuntimeError(f"Expected one local listener on port {port}; found {len(pids)}.")
    process = psutil.Process(pids[0])
    command = process.cmdline()
    description = " ".join([process.name(), process.exe(), *command]).casefold()
    markers = ("ms-dial-interactive", "msdial-interactive", "msdial_interactive", "app.py")
    if not any(marker in description for marker in markers):
        raise RuntimeError(
            f"Port {port} is owned by an unrelated process; restart was refused: {process.name()}"
        )
    return {
        "pid": process.pid,
        "name": process.name(),
        "executable": process.exe(),
        "command": command,
        "process": process,
    }


@_mcp_tool()
@_structured_validation_errors
def msdial_interactive_status(
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    limit: int = 5,
    include_artifacts: bool = False,
) -> dict[str, Any]:
    """Return current MS-DIAL Interactive status and recent analysis jobs."""
    return _status_or_error(
        host, port, limit=max(0, int(limit)), include_artifacts=include_artifacts
    )


@_mcp_tool()
@_structured_validation_errors
def msdial_check_console_path(
    search_roots: list[str] | None = None,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
) -> dict[str, Any]:
    """Find configured and discoverable MSDIALCUI.exe/MSDIALCUI.dll paths."""
    return _request_json(
        "POST",
        "/api/agent/console/check",
        host=host,
        port=port,
        body={"search_roots": search_roots or []},
        timeout=120,
    )


@_mcp_tool()
@_structured_validation_errors
def msdial_set_console_path(
    console_path: str,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
) -> dict[str, Any]:
    """Validate and persist the MS-DIAL Console path for later local analyses."""
    return _request_json(
        "POST",
        "/api/agent/console/set",
        host=host,
        port=port,
        body={"console_path": console_path},
        timeout=30,
    )


@_mcp_tool()
@_structured_validation_errors
def msdial_check_official_console_releases(
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
) -> dict[str, Any]:
    """Check official stable and prerelease MS-DIAL Console packages on GitHub."""
    return _request_json(
        "POST",
        "/api/agent/console/releases",
        host=host,
        port=port,
        body={},
        timeout=30,
    )


@_mcp_tool()
@_structured_validation_errors
def msdial_check_local_console_source(
    source_root: str,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
) -> dict[str, Any]:
    """Fetch origin and compare a local MS-DIAL source checkout with origin/master."""
    return _request_json(
        "POST",
        "/api/agent/console/source-status",
        host=host,
        port=port,
        body={"source_root": source_root},
        timeout=210,
    )


@_mcp_tool()
@_structured_validation_errors
def msdial_build_console_from_local_source(
    source_root: str,
    framework: str = "net48",
    confirmed: bool = False,
    select_after_build: bool = True,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
) -> dict[str, Any]:
    """Preview or start a local-source Console build; execution requires confirmed=True."""
    return _request_json(
        "POST",
        "/api/agent/console/build",
        host=host,
        port=port,
        body={
            "source_root": source_root,
            "framework": framework,
            "configuration": "Release",
            "confirmed": confirmed,
            "select_after_build": select_after_build,
        },
        timeout=30,
    )


@_mcp_tool()
@_structured_validation_errors
def msdial_interactive_launch(
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    open_browser: bool = False,
) -> dict[str, Any]:
    """Launch the local backend without opening the browser unless explicitly requested."""
    current = _status_or_error(host, port)
    if current["running"]:
        if open_browser:
            webbrowser.open(current["url"])
        return {"launched": False, **current}
    return {"launched": True, **_launch_local_app(host, port, open_browser)}


@_mcp_tool()
@_structured_validation_errors
def msdial_interactive_restart(
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    confirmed: bool = False,
    open_browser: bool = False,
) -> dict[str, Any]:
    """Stop the local MS-DIAL Interactive listener and start it again inside this MCP server process.

    This clears a hung or incompatible listener. It does not load new source: the listener runs with
    the code this process has already imported. The result says which source files changed after the
    process started; when any did, reconnect the MCP server to load them.
    """
    current = _status_or_error(host, port)
    if not current["running"]:
        return {"restarted": False, "launched": True, **_launch_local_app(host, port, open_browser)}
    listener = _local_listener(host, port)
    process_info = {key: value for key, value in listener.items() if key != "process"}
    if not confirmed:
        return {
            "restarted": False,
            "confirmation_required": True,
            "current": current,
            "process": process_info,
            "message": "Ask the user before stopping this recognized local MS-DIAL Interactive process.",
        }
    process = listener["process"]
    if process.pid == os.getpid():
        embedded = _EMBEDDED_SERVERS.pop((host, int(port)), None)
        if embedded:
            embedded[0].shutdown()
            embedded[0].server_close()
            embedded[1].join(timeout=5)
        else:
            return {"restarted": False, "already_current": True, **_restart_code_note(), **current}
    else:
        process.terminate()
        try:
            process.wait(timeout=10)
        except Exception as error:
            raise RuntimeError(
                f"MS-DIAL Interactive process {process.pid} did not stop cleanly."
            ) from error
    launched = _launch_local_app(host, port, open_browser)
    if not launched.get("compatible"):
        raise RuntimeError(
            "The restarted app is still incompatible with this MCP server: "
            + str(launched)
        )
    return {"restarted": True, "previous_process": process_info, **_restart_code_note(), **launched}


@_mcp_tool()
@_structured_validation_errors
def msdial_interactive_open(host: str = DEFAULT_HOST, port: int = DEFAULT_PORT) -> dict[str, Any]:
    """Open the MS-DIAL Interactive web UI in the user's browser."""
    url = _base_url(host, port)
    webbrowser.open(url)
    return {"opened": True, "url": url, "status": _status_or_error(host, port)}


@_mcp_tool()
@_structured_validation_errors
def msdial_guided_analysis_plan(
    input_path: str,
    answers: dict[str, Any] | None = None,
    workset_id: str = "",
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
) -> dict[str, Any]:
    """Inspect local MS data and return the next guided question and proposed workflow."""
    return _request_json(
        "POST",
        "/api/agent/plan",
        host=host,
        port=port,
        body={
            "input_path": input_path,
            "answers": answers or {},
            "workset_id": workset_id,
        },
        # Long enough for the backend to finish what it started; the reply itself is bounded by the reply budget.
        timeout=300,
    )


@_mcp_tool()
@_structured_validation_errors
def msdial_inspect_repository_metadata(
    repository: str,
    accession: str,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
) -> dict[str, Any]:
    """List the accession's schema-4 Catalog units, classifications and dispositions (read-only)."""
    return _request_json(
        "POST",
        "/api/repository/metadata/inspect",
        host=host,
        port=port,
        body={"repository": repository, "accession": accession},
        timeout=180,
    )


@_mcp_tool()
@_structured_validation_errors
def msdial_set_catalog_database_path(
    catalog_database_path: str,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
) -> dict[str, Any]:
    """Configure the backend's reviewed schema-4 Catalog path; no migration or download occurs.

    MSDIAL_REPOSITORY_CATALOG in the backend environment takes precedence over this saved path.
    """
    return _request_json("POST", "/api/settings/paths", host=host, port=port,
                         body={"catalog_database_path": catalog_database_path})


@_mcp_tool()
@_structured_validation_errors
def msdial_project_repository_classes(
    workspace: dict[str, Any],
    hierarchy: list[str],
    analysis_files: list[dict[str, Any]] | None = None,
    missing_value: str = "NA",
    separator: str = "_",
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
) -> dict[str, Any]:
    """Join an ordered metadata hierarchy into MS-DIAL Class and match it to analysis files."""
    return _request_json(
        "POST",
        "/api/repository/metadata/project",
        host=host,
        port=port,
        body={
            "workspace": workspace,
            "hierarchy": hierarchy,
            "files": analysis_files or [],
            "missing_value": missing_value,
            "separator": separator,
        },
        timeout=30,
    )


@_mcp_tool()
@_structured_validation_errors
def msdial_save_repository_metadata(
    workspace: dict[str, Any],
    destination: str,
    analysis_files: list[dict[str, Any]] | None = None,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
) -> dict[str, Any]:
    """Save reviewed repository metadata as JSON/TSV and an optional MS-DIAL analysis CSV."""
    return _request_json(
        "POST",
        "/api/repository/metadata/save",
        host=host,
        port=port,
        body={
            "workspace": workspace,
            "destination": destination,
            "analysis_files": analysis_files or [],
        },
        timeout=30,
    )


@_mcp_tool()
@_structured_validation_errors
def msdial_repository_reanalysis_plan(
    repository: str,
    accession: str,
    workspace_root: str = "",
    maximum_gb: float = 20,
    raw_retention_policy: str = "keep",
    analysis_unit_handoff: dict[str, Any] | None = None,
    analysis_unit_handoff_path: str = "",
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    analysis_purpose: str = "",
    campaign_authorization_path: str = "",
    curated_selection_path: str = "",
    curated_selection_child_key: str = "",
    original_handoff_sha256: str = "",
    curated_selection_validator: dict[str, Any] | None = None,
    original_handoff_path: str = "",
    decision_record_path: str = "",
    workspace_unit_key: str = "",
) -> dict[str, Any]:
    """Inspect one public accession and return metadata, QA evidence, and download decisions.

    ``maximum_gb`` is decimal GB (1e9 bytes), matching how repositories report size.
    ``campaign_authorization_path`` reports whether a campaign approval covers this unit's download; it
    changes no limit and starts nothing.

    ``curated_selection_path`` (0.5.69) holds the handoff's unit to a triage file (msdial-unit-triage.v1 or v2): its
    kept rows and added members only, declared by archive member path. ``curated_selection_child_key`` names the
    single-polarity child of a Both unit (the unit is then <unit_id>-<child_key>). ``decision_record_path`` names the
    triage's decision record (msdial-llm-decision-record.v1); without it ``<triage file stem>.record.json`` beside the triage is read
    where it exists. The record's archive listing(s) (inputs[] role archive_listing, relative to the record, sha256
    checked) give crc32 and size to selection_sha256 (msdial-selection-canonical.v1, doc #59 section 3.1).
    ``original_handoff_sha256`` is the triaged handoff's sha256 (the triage's catalog_handoff_sha256) where the
    handoff passed is a rewritten copy: the copy is then compared with the triaged bytes, read by
    ``original_handoff_path`` or from the decision record's catalog_handoff input (every value but the rewritten
    sidecar paths and what the Class decides must match, curated_selection.HANDOFF_CLASS_KEYS; recorded as
    original_read_and_copy_compared, both sides' Class in original_handoff.class). A copy whose bytes differ with no
    original to compare is refused. ``curated_selection_validator`` is what the caller's validate-triage.py run said
    ({script_sha256, verdict, ...}), recorded as given. A triage that does not hold returns its refusal code
    (curated_selection_*), retryable false.

    ``workspace_unit_key`` names the unit's workspace folder where it is not the analysis unit id: a reopened unit
    (``<unit key>@<campaign>``) so the earlier run's artifacts are kept. Letters, digits and ``. _ - @ +``, at most
    128 characters, starting with the Catalog unit id followed by one of ``- _ . @ +`` or nothing; recorded as
    repository_metadata.workspace_unit_key. The analysis unit id, campaign coverage and store claims are unchanged.
    """
    workspace_root = _validated_workspace_root(workspace_root)
    project, workspace = _repository_inspection(
        repository,
        accession,
        analysis_unit_handoff,
        analysis_unit_handoff_path,
        host,
        port,
        campaign_authorization_path=campaign_authorization_path,
        raw_retention_policy=raw_retention_policy,
        curated_selection_path=curated_selection_path,
        curated_selection_child_key=curated_selection_child_key,
        original_handoff_sha256=original_handoff_sha256,
        curated_selection_validator=curated_selection_validator,
        original_handoff_path=original_handoff_path,
        decision_record_path=decision_record_path,
        workspace_unit_key=workspace_unit_key,
    )
    from .repository_qa import repository_internal_standard_evidence

    if project.get("catalog_units") or project.get("selection_status") == "unit_selection_required":
        return {
            "status": "unit_selection_required",
            "repository": project["repository"], "accession": project["accession"],
            "catalog_database_path": project.get("catalog_database_path"),
            "units": project.get("catalog_units", []),
            "download": {"ready": False, "confirmation_required": True,
                         "blocking_reasons": ["analysis_unit_handoff_required"]},
            "next_decisions": ["Choose a Catalog unit; create its handoff and pass analysis_unit_handoff_path.",
                               "Unknown acquisition requires raw-header preflight; contested evidence or execution dispositions refuse.",
                               "Existing Class, bounded-download and execution approvals remain required."],
        }

    if float(maximum_gb) <= 0:
        raise ValueError("maximum_gb must be greater than zero.")
    size = _required_download_size(project)
    required_bytes = size["required_download_bytes"]
    maximum_bytes = int(float(maximum_gb) * 1000**3)
    intent = _analysis_intent(analysis_purpose)
    blocking_reasons = _repository_download_blockers(
        project, intent, required_bytes, maximum_bytes, allow_preflight=False
    )
    coverage = _campaign_coverage(
        campaign_authorization_path, str(project.get("analysis_unit_id") or ""), raw_retention_policy
    )
    if coverage and not coverage["valid"]:
        blocking_reasons.extend(f"campaign_authorization:{code}" for code in coverage["codes"])

    return {
        "execution_scope": dict(REPOSITORY_EXECUTION_SCOPE),
        "analysis_intent": intent,
        "project": _repository_project_summary(project, workspace),
        "metadata": {
            "default_class_hierarchy": workspace.get("hierarchy", []),
            "class_hierarchy_note": (
                "No biological grouping field was selected automatically; review sample metadata and define Class explicitly."
                if not workspace.get("hierarchy")
                else "Review the proposed biological grouping fields before saving Class assignments."
            ),
            "fields": workspace.get("fields", []),
            "field_count": len(workspace.get("fields", [])),
            "row_count": len(workspace.get("rows", [])),
        },
        "qa_internal_standard_evidence": repository_internal_standard_evidence(workspace),
        "download": {
            "workspace_root": workspace_root,
            "maximum_gb": maximum_gb,
            "unit_file_bytes": size["unit_file_bytes"],
            "required_download_bytes": required_bytes,
            "declared_bundle_bytes": size["declared_bundle_bytes"],
            "bundle_bytes_verified": size["bundle_bytes_verified"],
            "bundle_bytes_contradicted": size["bundle_bytes_contradicted"],
            "within_size_limit": required_bytes <= maximum_bytes,
            "raw_retention_policy": raw_retention_policy,
            "confirmation_required": True,
            "ready": bool(project.get("eligible")) and not blocking_reasons,
            "blocking_reasons": blocking_reasons,
            **({"campaign_authorization": coverage} if coverage else {}),
        },
        "next_decisions": [
            intent["prompt"],
            "Confirm that the unit is untargeted LC-MS/MS and distinguish DDA from DIA/AIF/SWATH, with one ion mode.",
            "Review and confirm the ordered metadata fields used to build MS-DIAL Class.",
            "Choose whether downloaded raw data are kept or deleted only after validated output.",
            "Confirm the bounded raw-data download before starting it.",
        ],
    }


@_mcp_tool()
@_structured_validation_errors
def msdial_download_repository_raw(
    repository: str,
    accession: str,
    workspace_root: str,
    maximum_gb: float = 20,
    raw_retention_policy: str = "keep",
    allow_preflight: bool = False,
    confirmed: bool = False,
    analysis_unit_handoff: dict[str, Any] | None = None,
    analysis_unit_handoff_path: str = "",
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    analysis_purpose: str = "",
    campaign_authorization_path: str = "",
    curated_selection_path: str = "",
    curated_selection_child_key: str = "",
    original_handoff_sha256: str = "",
    curated_selection_validator: dict[str, Any] | None = None,
    original_handoff_path: str = "",
    decision_record_path: str = "",
    workspace_unit_key: str = "",
) -> dict[str, Any]:
    """Download and recognize repository raw data only after explicit user confirmation.

    ``curated_selection_path`` and its companions (``curated_selection_child_key``, ``decision_record_path``,
    ``original_handoff_sha256``, ``original_handoff_path``, ``curated_selection_validator``) hold the unit to a triage
    file, as msdial_repository_reanalysis_plan describes; the unit's manifest then carries
    project.repository_metadata.curated_selection, and its lease admits the members the triage keeps only.
    ``workspace_unit_key`` puts the unit in <workspace_root>/<repository>/<accession>/<workspace_unit_key> instead
    of its analysis unit id's folder (msdial_repository_reanalysis_plan).

    ``maximum_gb`` is decimal GB (1e9 bytes), matching how repositories report size.

    ``campaign_authorization_path`` names a recorded campaign approval. When it covers boundary 1 for
    this unit, with this retention policy, it stands in for confirmed=true and is written into the unit's
    manifest; when it does not, the download is refused even with confirmed=true. It lifts no limit:
    maximum_gb applies as before. Without it nothing changes.
    """
    workspace_root = _validated_workspace_root(workspace_root)
    project, workspace = _repository_inspection(
        repository,
        accession,
        analysis_unit_handoff,
        analysis_unit_handoff_path,
        host,
        port,
        campaign_authorization_path=campaign_authorization_path,
        raw_retention_policy=raw_retention_policy,
        curated_selection_path=curated_selection_path,
        curated_selection_child_key=curated_selection_child_key,
        original_handoff_sha256=original_handoff_sha256,
        curated_selection_validator=curated_selection_validator,
        original_handoff_path=original_handoff_path,
        decision_record_path=decision_record_path,
        workspace_unit_key=workspace_unit_key,
    )
    if float(maximum_gb) <= 0:
        raise ValueError("maximum_gb must be greater than zero.")
    size = _required_download_size(project)
    required_bytes = size["required_download_bytes"]
    maximum_bytes = int(float(maximum_gb) * 1000**3)
    intent = _analysis_intent(analysis_purpose)
    blocking_reasons = _repository_download_blockers(
        project, intent, required_bytes, maximum_bytes, allow_preflight
    )
    crossing = _campaign_authorization(
        campaign_authorization_path,
        project,
        1,
        "msdial_download_repository_raw",
        raw_retention_policy=raw_retention_policy,
    )
    preview = {
        "execution_scope": dict(REPOSITORY_EXECUTION_SCOPE),
        "analysis_intent": intent,
        "project": _repository_project_summary(project, workspace),
        "workspace_root": workspace_root,
        "maximum_gb": maximum_gb,
        "raw_retention_policy": raw_retention_policy,
        "allow_preflight": allow_preflight,
        "unit_file_bytes": size["unit_file_bytes"],
        "required_download_bytes": required_bytes,
        "declared_bundle_bytes": size["declared_bundle_bytes"],
        "bundle_bytes_verified": size["bundle_bytes_verified"],
        "bundle_bytes_contradicted": size["bundle_bytes_contradicted"],
        "within_size_limit": required_bytes <= maximum_bytes,
        "blocking_reasons": blocking_reasons,
    }
    if crossing:
        preview["campaign_authorization"] = crossing
    from .user_settings import download_store_mode

    if crossing or download_store_mode() == "always":
        # The lease fetches through the accession download store: what it already holds transfers nothing.
        # required_download_bytes stays the approval quantity; this is what the transfer will actually move.
        from .repository_reanalysis import plan_batch_downloads, unit_download_objects

        store_plan = plan_batch_downloads(
            [{
                "analysis_unit_id": project.get("analysis_unit_id"),
                "repository": project.get("repository"),
                "accession": project.get("accession"),
                "objects": unit_download_objects(project),
            }],
            workspace_root,
        )
        preview["download_store"] = {
            key: store_plan[key]
            for key in (
                "object_count", "objects_in_store", "distinct_bytes", "distinct_bytes_lower_bound",
                "unknown_size_objects", "distinct_bytes_to_transfer",
            )
        }
    if blocking_reasons:
        detail = "; ".join(blocking_reasons)
        return {
            "started": False,
            "blocked": True,
            "confirmation_required": False,
            "preview": preview,
            "message": f"Resolve all download blockers before continuing: {detail}",
        }
    if not confirmed and crossing is None:
        return {
            "started": False,
            "confirmation_required": True,
            "preview": preview,
            "message": (
                "This downloads repository raw data to the stated local workspace. "
                "Ask the user to approve the accession, size limit, destination, and retention "
                "policy, then call again with confirmed=true."
            ),
        }
    if required_bytes > maximum_bytes:
        raise ValueError(
            f"Required repository bundle is {required_bytes} bytes; the approved limit is "
            f"{maximum_bytes} bytes. Increase maximum_gb only after reviewing the bundle size."
        )
    repository_metadata = dict(project.get("repository_metadata") or {})
    repository_metadata["analysis_purpose"] = intent["purpose"]
    project["repository_metadata"] = repository_metadata
    started = _request_json(
        "POST",
        "/api/repository/download",
        host=host,
        port=port,
        body={
            "project": project,
            "workspace_root": workspace_root,
            "maximum_gb": maximum_gb,
            "raw_retention_policy": raw_retention_policy,
            "allow_preflight": allow_preflight,
            **(
                {"campaign_authorization_path": campaign_authorization_path}
                if crossing
                else {}
            ),
        },
        timeout=30,
    )
    return {"started": True, **started, "preview": preview}


@_mcp_tool()
@_structured_validation_errors
def msdial_repository_batch_plan(
    analysis_unit_handoffs: list[dict[str, Any]] | None = None,
    workspace_root: str = "",
    analysis_unit_handoff_paths: list[str] | None = None,
    maximum_gb_per_unit: float = 20,
    raw_retention_policy: str = "keep",
    analysis_purpose: str = "",
    campaign_authorization_path: str = "",
    pre_claim: bool = False,
    curated_selection_paths: dict[str, Any] | None = None,
    workspace_unit_keys: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Expand a mixed repository accession into independent analysis-unit run plans.

    ``curated_selection_paths`` (0.5.69) holds units to triage files, keyed by Catalog analysis unit id: a path, or
    {path, child_key, decision_record_path, original_handoff_sha256, original_handoff_path, validator,
    workspace_unit_key}, or a list of those to plan several children of one Both unit from its one handoff (one run
    each, <unit_id>-<child_key>); each key means what the same argument of msdial_repository_reanalysis_plan means. A
    unit whose triage does not hold is planned as refused (blocking reason curated_selection:<code>, refusal), and the
    others are planned as before.

    ``workspace_unit_keys`` maps a run's analysis unit id (``<unit_id>`` or ``<unit_id>-<child_key>``) to its
    workspace folder name, for a unit without a curated selection entry; an entry's own workspace_unit_key wins. The
    run's ``workspace`` is that folder and ``workspace_unit_key`` says so; an invalid name blocks that run
    (``workspace_unit_key:invalid``) and no other.

    ``maximum_gb_per_unit`` is decimal GB (1e9 bytes), matching how repositories
    report size. ``campaign_authorization_path`` reports, per unit, whether a campaign approval covers
    its download; a unit it does not cover is not ready under it.

    ``download_plan`` is what the accession download store makes of the batch: the distinct objects with
    the units that consume each, per-unit and distinct bytes (per_unit_known_bytes against
    distinct_bytes), the sharing groups, and ``run_order``, which keeps each group together. ``pre_claim``
    records, for each ready unit the approval covers, a pending store claim on each of its objects, so a
    shared object is kept for units that have not run yet; it needs ``campaign_authorization_path``.
    """
    from .repository_reanalysis import (
        is_reserved_workspace_name,
        plan_batch_downloads,
        pre_claim_downloads,
        unit_download_objects,
    )

    if pre_claim and not str(campaign_authorization_path or "").strip():
        raise ValueError(
            "pre_claim records store claims for a campaign's approved units, and needs campaign_authorization_path."
        )
    workspace_root = _validated_workspace_root(workspace_root)
    if float(maximum_gb_per_unit) <= 0:
        raise ValueError("maximum_gb_per_unit must be greater than zero.")
    maximum_bytes = int(float(maximum_gb_per_unit) * 1000**3)
    handoffs = list(analysis_unit_handoffs or [])
    for handoff_path in analysis_unit_handoff_paths or []:
        loaded = _load_analysis_unit_handoff(None, handoff_path)
        if loaded is not None:
            handoffs.append(loaded)
    if not handoffs:
        raise ValueError("Provide at least one analysis-unit handoff or handoff path.")
    intent = _analysis_intent(analysis_purpose)
    seen: set[str] = set()
    runs = []
    download_units = []
    handoff_paths = list(analysis_unit_handoff_paths or [])
    inline_count = len(list(analysis_unit_handoffs or []))
    selections = dict(curated_selection_paths or {})
    planned_pairs = []
    for position, handoff in enumerate(handoffs):
        catalog_unit = str(handoff.get("analysis_unit_id") or "").strip()
        chosen = selections.get(catalog_unit)
        # One entry, or a list of them: each child of a Both unit (ST002798's pos and neg) is its own run planned
        # from the one handoff, so the children share the batch's download group (review of 0.5.69).
        entries = chosen if isinstance(chosen, list) else [chosen]
        for entry in entries:
            planned_pairs.append((position, handoff, {"path": entry} if isinstance(entry, str) else entry))
    for position, handoff, chosen in planned_pairs:
        catalog_unit = str(handoff.get("analysis_unit_id") or "").strip()
        try:
            curated = (
                _curated_selection_context(
                    str((chosen or {}).get("path") or ""),
                    handoff,
                    handoff_paths[position - inline_count] if position >= inline_count else "",
                    child_key=str((chosen or {}).get("child_key") or ""),
                    original_handoff_sha256=str((chosen or {}).get("original_handoff_sha256") or ""),
                    original_handoff_path=str((chosen or {}).get("original_handoff_path") or ""),
                    validator=(chosen or {}).get("validator"),
                    campaign_authorization_path=campaign_authorization_path,
                    decision_record_path=str((chosen or {}).get("decision_record_path") or ""),
                )
                if chosen
                else None
            )
            project, workspace = _project_from_analysis_unit_handoff(
                handoff,
                campaign_authorization_path=campaign_authorization_path,
                raw_retention_policy=raw_retention_policy,
                convert_mzxml=_campaign_converts_mzxml(
                    campaign_authorization_path, _curated_unit_key(handoff, curated), raw_retention_policy
                ),
                curated_selection=curated,
            )
        except CuratedSelectionError as error:
            # One unit's triage refused: recorded for that unit, and the batch goes on (a failure in one unit must not
            # touch another's plan).
            child = str((chosen or {}).get("child_key") or "").strip()
            runs.append(
                {
                    "analysis_unit_id": f"{catalog_unit}-{child}" if child else catalog_unit,
                    "catalog_analysis_unit_id": catalog_unit,
                    "repository": str(handoff.get("repository") or ""),
                    "accession": str(handoff.get("accession") or ""),
                    "blocking_reasons": [f"curated_selection:{error.code}"],
                    "refusal": error.failure(),
                    "ready": False,
                    "next_tool": None,
                }
            )
            continue
        unit_id = str(project["analysis_unit_id"])
        if unit_id in seen:
            raise ValueError(f"Duplicate analysis_unit_id in batch: {unit_id}")
        seen.add(unit_id)
        blocking = list(
            dict.fromkeys(
                [
                    *project.get("exclusion_reasons", []),
                    *project.get("review_reasons", []),
                    *project.get("blocking_reasons", []),
                ]
            )
        )
        chosen_key = str((chosen or {}).get("workspace_unit_key") or (workspace_unit_keys or {}).get(unit_id) or "")
        workspace_problem = ""
        try:
            _apply_workspace_unit_key(project, chosen_key, catalog_unit)
        except ValueError as error:
            workspace_problem = str(error)
            blocking.append("workspace_unit_key:invalid")
        workspace_name = str((project.get("repository_metadata") or {}).get("workspace_unit_key") or unit_id)
        if not intent["confirmed"]:
            blocking.append("analysis_purpose:missing")
        if any(is_reserved_workspace_name(project[key]) for key in ("repository", "accession", "analysis_unit_id")):
            # _dl is the accession's download store and _campaigns the runner's; neither is ever a unit.
            blocking.append("workspace_name:reserved")
        size = _required_download_size(project)
        required_bytes = size["required_download_bytes"]
        if required_bytes > maximum_bytes:
            blocking.append("size_limit:exceeded")
        coverage = _campaign_coverage(campaign_authorization_path, unit_id, raw_retention_policy)
        if coverage and not coverage["valid"]:
            blocking.extend(f"campaign_authorization:{code}" for code in coverage["codes"])
        pending_decisions = list(project.get("pending_decisions", []))
        pending_decisions.extend(intent["pending_decisions"])
        runs.append(
            {
                "analysis_unit_id": unit_id,
                "repository": project["repository"],
                "accession": project["accession"],
                "technical_settings": handoff.get("technical_settings") or {},
                "project": _repository_project_summary(project, workspace),
                "workspace": str(
                    Path(workspace_root)
                    / project["repository"]
                    / project["accession"]
                    / workspace_name
                ),
                **({"workspace_unit_key": workspace_name} if workspace_name != unit_id else {}),
                **({"workspace_unit_key_problem": workspace_problem} if workspace_problem else {}),
                "blocking_reasons": list(dict.fromkeys(blocking)),
                "required_download_bytes": required_bytes,
                "unit_file_bytes": size["unit_file_bytes"],
                "bundle_bytes_contradicted": size["bundle_bytes_contradicted"],
                "within_size_limit": required_bytes <= maximum_bytes,
                "pending_decisions": list(dict.fromkeys(pending_decisions)),
                "ready": bool(project.get("eligible")) and not blocking,
                "next_tool": "msdial_download_repository_raw",
                **({"campaign_authorization": coverage} if coverage else {}),
            }
        )
        download_units.append(
            {
                "analysis_unit_id": unit_id,
                "repository": project["repository"],
                "accession": project["accession"],
                "objects": unit_download_objects(project),
            }
        )
    download_plan = plan_batch_downloads(download_units, workspace_root)
    by_unit = {item["analysis_unit_id"]: item for item in download_plan["units"]}
    for run in runs:
        if run.get("refusal"):
            continue
        unit = by_unit[run["analysis_unit_id"]]
        run.update(
            download_object_count=unit["object_count"],
            unit_object_bytes=unit["bytes"],
            unit_object_known_bytes=unit["known_bytes"],
            shared_object_count=unit["shared_object_count"],
            sharing_group=unit["sharing_group"],
            run_position=unit["run_position"],
        )
    plan = {
        "schema": "msdial-repository-batch-plan.v1",
        "execution_scope": dict(REPOSITORY_EXECUTION_SCOPE),
        "analysis_intent": intent,
        "workspace_root": workspace_root,
        "raw_retention_policy": raw_retention_policy,
        "maximum_gb_per_unit": maximum_gb_per_unit,
        "run_count": len(runs),
        "ready_count": sum(bool(item["ready"]) for item in runs),
        "blocked_count": sum(not bool(item["ready"]) for item in runs),
        "execution_model": "sequential-independent-analysis-units",
        "runs": runs,
        "run_order": download_plan["run_order"],
        "download_plan": download_plan,
    }
    if pre_claim:
        covered = {
            run["analysis_unit_id"] for run in runs
            if run["ready"] and (run.get("campaign_authorization") or {}).get("valid")
        }
        plan["pre_claimed"] = pre_claim_downloads(
            workspace_root, [unit for unit in download_units if unit["analysis_unit_id"] in covered]
        )
        plan["not_pre_claimed"] = [
            {
                "analysis_unit_id": run["analysis_unit_id"],
                "reason": "blocked" if not run["ready"] else "not_covered_by_the_campaign_approval",
            }
            for run in runs
            if run["analysis_unit_id"] not in covered
        ]
    return plan


@_mcp_tool()
@_structured_validation_errors
def msdial_repository_cross_unit_check(manifest_paths: list[str], record: bool = True) -> dict[str, Any]:
    """Whether sibling units' Sample inputs are their own, after every one of them was preflighted (0.5.69).

    ``manifest_paths`` are the units' run manifests: the units of one sharing group, or of one accession. Each unit's
    admitted Sample inputs (blanks, QCs and standards left out) are identified by a declared checksum, else by the store
    object and the archive member path, never by a bare name, and four rules are applied in order
    (curated_selection.cross_unit_attribution): P, a header polarity that contradicts the unit's; C, a set shared at
    a containment of 0.5 or more across different chromatographies; S, at one polarity and a chromatography that does
    not tell them apart, a set contained at 0.5 or more in a different one (both refused); D, a set identical to an
    earlier unit's, which keeps it. A curated row's stated role decides (sample is compared whatever its name, any
    other role is not); only a row whose role is unknown, or an input no curated row names, is read by its names: QC,
    reference and blank injections are then left out by the coverage gate's reading and by
    curated_selection.shared_reference_name (LTR, SR, PoolQC, PBQC, Solvent, MeOH and the like).

    With ``record`` each manifest gets cross_unit_attribution (its own verdict, the group and the overlaps), and a
    refused unit execution_allowed false, with reason_code and retryable false: the same manifests give the same
    verdict, so a campaign records a refusal as terminal. The refusal is sticky: the unit's disposition holds it
    (curated_selection.apply_cross_unit_hold), the execution gate blocks it through every recheck, a new lease of the
    same workspace carries it, and a later check lifts it only when it passes the unit over a group holding every unit
    the refusal was against (``refused_against``); a passing check over a group that leaves one out keeps the refusal
    (``prior_refusal_stands``). Reads no raw data and starts nothing. Two or more manifests: a caller with a single
    surviving unit has nothing to compare and does not call this.

    THE RESULT, exactly (a campaign runner reads these keys and no others):
    {ok: true, recorded: bool, schema: "msdial-cross-unit-attribution.v1", rule: "cross_unit_attribution_2026_11_16b",
    containment_minimum: 0.5, verdict: "passed" | "refused" (refused when any unit is), units: [...], overlaps: [...]}.
    Each ``units[i]``, in the order of ``manifest_paths``: {index, manifest_path (as resolved), label, analysis_unit_id,
    accession, polarity, polarity_basis, chromatography, sample_inputs, identity_bases, listed_contents,
    verdict: "passed" | "refused", reason (the first refusal code, "" when passed), reasons (every refusal code, [] when
    passed), refused_against (analysis unit ids), warnings (codes), details (sentences), retryable: false,
    prior_refusal_stands: bool, and with it prior_refusal {rule, reason_code, reasons, refused_against}}. The refusal
    codes are cross_unit_polarity_contradiction, cross_unit_inputs_indistinguishable_chromatography,
    cross_unit_inputs_contained and cross_unit_duplicate_inputs; the warnings cross_unit_inputs_partly_shared and
    cross_unit_header_polarity_overrides_inferred_polarity. Each ``overlaps[j]``: {units: [two names], rule: "P" | "C" |
    "S" | "D", basis: "identity" | "listed_content_crc32_size", shared, containment}. The manifest block
    (cross_unit_unit_record) is {schema, rule, verdict, reason_code, reasons, refused_against, warnings, details,
    retryable, group [{analysis_unit_id, polarity, chromatography, sample_inputs, verdict}], overlaps,
    prior_refusal_stands, and prior_refusal where it stands}; a block a new lease carried also has carried_from.
    """
    from .curated_selection import cross_unit_attribution, cross_unit_unit_record, merge_prior_refusals
    from .repository_reanalysis import load_unit_manifest, update_manifest

    paths = [str(Path(str(item)).expanduser().resolve()) for item in manifest_paths or [] if str(item).strip()]
    if len(paths) < 2:
        raise ValueError("A cross-unit check compares two or more unit manifests.")
    if len(set(path.casefold() for path in paths)) != len(paths):
        raise ValueError("A manifest is named twice.")
    manifests = [load_unit_manifest(path) for path in paths]
    result = merge_prior_refusals(cross_unit_attribution(manifests), manifests)
    for item, path in zip(result["units"], paths):
        item["manifest_path"] = path
    if record:
        for index, path in enumerate(paths):
            block = cross_unit_unit_record(result, index)

            def change(current: dict[str, Any], block: dict[str, Any] = block) -> None:
                current["cross_unit_attribution"] = block
                if block["verdict"] == "refused":
                    current["execution_allowed"] = False

            update_manifest(path, change)
    return {"ok": True, "recorded": bool(record), **result}


@_mcp_tool()
@_structured_validation_errors
def msdial_check_raw_metadata_extractor(extractor_path: str = "") -> dict[str, Any]:
    """List the raw-metadata extractors a preflight would consider, with each one's build identity.

    The order is extractor_path, then the saved raw_metadata_extractor_path setting, then the
    MSDIAL_RAW_METADATA_EXTRACTOR environment variable, then the build in the msrawdataworkbench working
    checkout (labelled working_checkout_default). Each existing candidate is inspected: provenance_status
    (verified, absent, stale_mismatch, unreadable, dirty_source), whether its commits are a pinned build, and
    whether a campaign would accept it. Outside a campaign a preflight runs the first that exists; in a
    campaign it runs the first named, only if that one is verified and pinned. Changes nothing, needs no
    backend.
    """
    from .raw_metadata_extractor import check_raw_metadata_extractors

    return check_raw_metadata_extractors(extractor_path, checkout_parent=ROOT.parent)


@_mcp_tool()
@_structured_validation_errors
def msdial_set_raw_metadata_extractor_path(extractor_path: str, allow_unverified: bool = False) -> dict[str, Any]:
    """Validate a RawMetadataConsoleApp.exe and persist it as the raw_metadata_extractor_path setting.

    Refused unless its build record verifies against the files on disk; allow_unverified=true saves it
    anyway for work outside a campaign. The reply says whether a campaign would accept it, which also
    needs its commits to be a pinned build.
    """
    from .raw_metadata_extractor import set_raw_metadata_extractor_path

    return set_raw_metadata_extractor_path(extractor_path, allow_unverified=allow_unverified)


@_mcp_tool()
@_structured_validation_errors
def msdial_repository_raw_metadata_preflight(
    download_job_id: str = "",
    extractor_path: str = "",
    max_inputs: int = 0,
    confirm_untargeted: bool = False,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    manifest_path: str = "",
    campaign_authorization_path: str = "",
    console_path: str = "",
) -> dict[str, Any]:
    """Read every downloaded input file's header with the local raw-metadata parser.

    max_inputs of 0 inspects every input candidate. A smaller cap is allowed, but MS-DIAL applies an
    acquisition type to each file, so a capped inspection leaves the unit under review. When the
    headers disagree about acquisition mode the unit is reported as Mixed, with its files grouped
    by mode, and cannot be made eligible until it is split.

    The extractor reads at most 20 inputs per process, each process within a time limit set by its
    inputs' formats and sizes, and a failed or timed-out group is read again one input at a time, so an
    unreadable file costs only its own verdict. The reply carries the unit's campaign_disposition (run,
    skip, exclude or split, with reason codes). A unit under a campaign approval - passed here as
    campaign_authorization_path, or recorded for the unit - has the disposition applied, and its extractor
    must inspect as verified and pinned (msdial_check_raw_metadata_extractor). A campaign unit that was
    split, has finished its run or has a run open is not read: completed is false and preflight_held says
    why.

    Give manifest_path instead of download_job_id to reach a unit whose download job the backend no
    longer holds.

    The disposition is decided for the MS-DIAL Console that will run the unit: console_path, else the saved
    console_path setting (msdial_set_console_path), else MSDIAL_CONSOLE_PATH. Its assembly is read, never started,
    for MsdialWorkbench#825's multi-energy AIF processing: with it, an AIF unit every input of which records the
    same MS2 collision energies, more than one, runs as AIF (aif_multi_ce_run) instead of being held
    (aif_multi_ce_awaiting_console), and preflighting a held unit again with such a Console is how its hold is
    released. #825 chooses among one file's energies, never across files, so each file is processed with its own
    per-file representative collision energy. Inputs whose energy sets differ from one another run as AIF as well
    (user decision, 2026-10-08), on record: the warning aif_energy_sets_differ_between_inputs, aif_multi_ce_run's
    energy_sets_differ, and aif_collision_energy_sets here (each distinct set with its file count). A unit held
    earlier for that (aif_collision_energies_differ_between_inputs, 0.5.34-0.5.35) is released by the same recheck.
    Single-energy AIF still runs as SWATH, and AIF with an unrecorded energy is still held.

    A unit held to a curated selection (0.5.69) gets ``curated_selection_reconciliation`` on its manifest and on the
    campaign disposition, exactly (curated_selection.reconcile_curated_selection): {schema
    "msdial-curated-selection-reconciliation.v1", triage_sha256, analysis_unit_key, verdict "agree" | "disagree" |
    "not_evaluated", reason ("triage_header_disagreement" or ""), inspected, agree, disagree, kept_rows_not_inspected
    [member paths], files [...], retryable false}. Each ``files[i]`` of a kept row is {file (portable path),
    member_path, row_index, basis, outcome, ion_mode {triage, triage_basis "row" | "unit", header, result},
    acquisition_mode {triage, triage_basis, header, result}, result "agree" | "disagree", reasons (only when it
    disagrees: "polarity", "acquisition_mode", "header_unread_for_inferred_row")}; each per-field result is "agree",
    "disagree", "unresolved", "not_compared" or "not_read". An input that is no kept row's is {file, member_path null,
    result "disagree", reason "not_in_selection", reasons ["not_in_selection"]}.
    """
    _, manifest = _repository_unit(download_job_id, manifest_path, host, port)
    from .raw_metadata_extractor import select_raw_metadata_extractor
    from .repository_reanalysis import preflight_campaign, run_raw_metadata_preflight

    campaign = preflight_campaign(manifest, campaign_authorization_path)
    selected = select_raw_metadata_extractor(
        extractor_path, campaign=campaign is not None, checkout_parent=ROOT.parent
    )
    if not selected.get("path"):
        return {
            "completed": False,
            "extractor_found": False,
            "manifest_path": manifest["manifest_path"],
            "message": (
                "Set extractor_path, the raw_metadata_extractor_path setting "
                "(msdial_set_raw_metadata_extractor_path) or MSDIAL_RAW_METADATA_EXTRACTOR to a built "
                "RawMetadataConsoleApp executable. Repository metadata remains available."
            ),
        }

    result = run_raw_metadata_preflight(
        Path(manifest["manifest_path"]),
        Path(selected["path"]),
        max_inputs=max(0, max_inputs),
        confirm_untargeted=confirm_untargeted,
        campaign_authorization_path=campaign_authorization_path or None,
        require_pinned_extractor=campaign is not None,
        extractor_source=str(selected.get("source") or ""),
        console_path=console_path or None,
    )
    raw = result.get("raw_metadata_preflight") or {}
    # The per-file verdicts stay in the manifest; a unit of several hundred files would otherwise
    # put every one of them into the reply.
    summary = {key: value for key, value in (raw.get("summary") or {}).items() if key != "per_file"}
    groups = raw.get("acquisition_groups") or {}
    extractor = raw.get("extractor") or {}
    disposition = result.get("campaign_disposition") or {}
    held = result.get("preflight_held") or None
    return {
        # False for a campaign unit that is split, finished or running: nothing was recorded, and everything
        # below is what the unit already carried.
        "completed": held is None,
        "preflight_held": held,
        "extractor_found": True,
        "extractor_path": selected["path"],
        "extractor": {
            key: extractor.get(key)
            for key in (
                "selected_from", "sha256", "inventory_sha256", "provenance_status", "pinned", "pin_state",
                "msrawdataworkbench_commit", "msdialworkbench_commit",
            )
        },
        "manifest_path": result.get("manifest_path"),
        "status": result.get("status"),
        "execution_allowed": result.get("execution_allowed"),
        "exit_code": raw.get("exit_code"),
        "outcomes": raw.get("outcomes") or {},
        "summary": summary,
        "acquisition_groups": {mode: len(files) for mode, files in groups.items()},
        "advisory": raw.get("advisory"),
        "unsupported_formats": raw.get("unsupported_formats") or [],
        "retry_can_help": result.get("status") != "preflight_unsupported_format",
        "confirm_untargeted_applied": confirm_untargeted,
        "campaign_disposition": {
            "disposition": disposition.get("disposition"),
            "applied": disposition.get("applied"),
            "reasons": disposition.get("reasons") or [],
            "warnings": disposition.get("warnings") or [],
            "excluded_inputs": len(disposition.get("excluded_inputs") or []),
            "split_by": (disposition.get("split_key") or {}).get("by") or [],
            "console_acquisition_type": disposition.get("console_acquisition_type"),
            "ion_mode": disposition.get("ion_mode"),
            # AIF units only: the energies, the rule each AIF decision was taken under, and the Console probe.
            **{
                key: disposition[key]
                for key in ("aif_run_as_swath", "aif_multi_ce_run", "aif_collision_energies")
                if key in disposition
            },
            # Energies that differ between inputs (a run on record since 0.5.36, a hold in 0.5.34-0.5.35): each
            # distinct set with its file count, not every file.
            **(
                {
                    "aif_collision_energy_sets": [
                        {"collision_energies": list(values), "file_count": count}
                        for values, count in sorted(
                            Counter(
                                tuple(own) for own in disposition["aif_collision_energies_by_input"].values()
                            ).items()
                        )
                    ]
                }
                if isinstance(disposition.get("aif_collision_energies_by_input"), dict)
                else {}
            ),
            **(
                {
                    "multi_energy_aif_console": {
                        key: (disposition.get("multi_energy_aif_console") or {}).get(key)
                        for key in ("available", "probe", "console_source", "console_assembly", "assembly_sha256")
                    }
                }
                if isinstance(disposition.get("multi_energy_aif_console"), dict)
                else {}
            ),
        },
    }


@_mcp_tool()
@_structured_validation_errors
def msdial_split_repository_unit(
    download_job_id: str = "",
    confirmed: bool = False,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    manifest_path: str = "",
    campaign_authorization_path: str = "",
) -> dict[str, Any]:
    """Split a unit whose raw headers disagree about acquisition mode into one part per mode.

    Requires a completed raw-header preflight that read every input file and reported the unit as
    Mixed. With confirmed=false this previews the parts: which files, samples and Class levels each
    would hold. With confirmed=true it writes one workspace and run manifest per part beside the
    parent, marks the parent split, and returns a job id per part. Pass that job id to the preflight,
    prepare and start tools exactly as a download job id. Raw data are shared with the parent, not
    copied, and each part starts with execution_allowed false until its own preflight passes.

    manifest_path reaches the parent after its download job has left the registry. A campaign approval
    covering "split" for the unit stands in for confirmed=true and is recorded on the parent.
    """
    if not str(download_job_id or "").strip() and not str(manifest_path or "").strip():
        raise ValueError("Provide download_job_id or manifest_path.")
    result = _request_json(
        "POST",
        "/api/repository/split",
        host=host,
        port=port,
        body={
            "download_job_id": download_job_id,
            "manifest_path": manifest_path,
            "confirmed": bool(confirmed),
            "campaign_authorization_path": campaign_authorization_path,
        },
        timeout=120,
    )
    parts = []
    for part in result.get("parts") or []:
        files = part.get("input_candidates") or []
        parts.append(
            {
                "analysis_unit_id": part.get("analysis_unit_id"),
                "job_id": part.get("job_id"),
                "acquisition_mode": part.get("acquisition_mode"),
                # The part's polarity ("" where the split did not divide by it) and its whole split key: a campaign
                # runs a part of a Both unit in its own polarity (2026-10-29), and records it from here.
                "polarity": str(part.get("polarity") or ""),
                "split_key": part.get("split_key") or {},
                "workspace": part.get("workspace"),
                "manifest_path": part.get("manifest_path"),
                "file_count": part.get("file_count", len(files)),
                "files": [Path(str(item)).name for item in files[:20]],
                "sample_ids": part.get("sample_ids") or [],
                "class_levels": part.get("class_levels") or {},
                "higher_ms_levels": part.get("higher_ms_levels") or [],
            }
        )
    authorized = result.get("campaign_authorization")
    return {
        "written": bool(result.get("written")),
        "already_split": bool(result.get("already_split")),
        "confirmation_required": not confirmed and not authorized and not result.get("already_split"),
        "manifest_path": result.get("manifest_path"),
        "analysis_unit_id": result.get("analysis_unit_id"),
        "parts": parts,
        "unclaimed_samples": result.get("unclaimed_samples") or [],
        "blockers": result.get("blockers") or [],
        **({"campaign_authorization": authorized} if authorized else {}),
    }


def _wiff_fallback_extractor(extractor_path: str, campaign: bool) -> tuple[Path, dict[str, Any]]:
    """The raw-metadata extractor that reads the .wiff headers of a switch, and its record: chosen as the preflight
    chooses one (select_raw_metadata_extractor), and in a campaign verified and pinned, or RawMetadataExtractorRefused."""
    from .raw_metadata_extractor import RawMetadataExtractorRefused, campaign_refusal, select_raw_metadata_extractor
    from .repository_reanalysis import _extractor_record, raw_metadata_extractor_identity

    selected = select_raw_metadata_extractor(extractor_path, campaign=campaign, checkout_parent=ROOT.parent)
    if not selected.get("path"):
        raise RawMetadataExtractorRefused(
            ["extractor_absent"],
            ["No raw-metadata extractor is named to read the .wiff headers: pass extractor_path, or set one with "
             "msdial_set_raw_metadata_extractor_path."],
            {},
        )
    path = Path(str(selected["path"])).resolve()
    identity = raw_metadata_extractor_identity(path)
    if campaign:
        codes, reasons = campaign_refusal(identity)
        if codes:
            raise RawMetadataExtractorRefused(codes, reasons, identity)
    return path, _extractor_record(path, identity, str(selected.get("source") or ""))


@_mcp_tool()
@_structured_validation_errors
def msdial_switch_repository_unit_to_wiff(
    manifest_path: str,
    failed_job_ids: list[str] | None = None,
    confirmed: bool = False,
    campaign_authorization_path: str = "",
    extractor_path: str = "",
    rule: str = "",
) -> dict[str, Any]:
    """Switch a SCIEX unit or split part from its .wiff2 to the .wiff beside them, after a Console job failed on them
    or, under the second rule, before its first Console job.

    The user's decision of 2026-10-31 (wiff_fallback.WIFF_FALLBACK_RULE): the .wiff2 stays the preferred encoding, and
    where a peak-count diagnostic or production run of a DDA unit failed or timed out, and every .wiff2 it analyses has
    the same sample's .wiff beside it with that .wiff's .wiff.scan, the unit's next attempt runs on the .wiff. Never for
    a DIA, SWATH or AIF unit (ZT Scan DIA data can only be analysed from the .wiff2), never twice, and never in part.

    rule picks the rule: wiff2_to_wiff_after_console_failure_2026_10_31 (the default, WIFF_FALLBACK_RULE), which
    answers failed_job_ids, or wiff_first_for_dda_2026_11_04 (WIFF_FIRST_RULE, the user's decision of 2026-11-04), which
    runs a DDA unit deposited as both on its .wiff from the start: it answers no failure and takes no failed_job_ids,
    and every other condition, read and record is the same.

    failed_job_ids names the Console job(s) that failed, as the unit's run_attempts record them (kind tuning or run,
    ended timeout, idle_timeout, error or a non-zero exit). With confirmed=false this previews the swaps and reads and
    writes nothing. With confirmed=true, or under a campaign approval covering boundary 4 for the unit (recorded in the
    manifest), it first reads each .wiff's own raw header with the raw-metadata extractor (extractor_path, else the
    configured one; in a campaign it must be verified and pinned, as for the preflight), and switches only where every
    header can be read, holds one sample, gives DDA and states the polarity the unit runs in. It then rewrites
    input_candidates and the swapped inputs' lineage rows (a split part's provenance from its raw owner's download
    records), marks the analysis CSV, the prepared run and the latest diagnostic superseded, and records
    manifest.encoding_fallback with the rule, the failed jobs, every file swapped from and to and the .wiff headers
    (wiff_headers). Then prepare the unit again (msdial_prepare_repository_reanalysis), run its peak-count diagnostic
    again for a threshold measured on the .wiff, and prepare its run: what depends on the input list is made again.

    A unit whose conditions do not hold is refused with ok false, switched false and a reason (already_switched,
    no_console_failure, no_wiff2_input, wiff2_not_a_file, not_dda, wiff_not_beside, wiff_scan_missing,
    wiff_already_an_input, wiff_provenance_unrecorded, wiff_header_refused, unit_not_switchable, run_in_progress,
    rule_mismatch), and nothing is written.
    """
    from . import wiff_fallback
    from .repository_reanalysis import read_manifest

    path = _existing_manifest(manifest_path)
    manifest = read_manifest(path)
    crossing = _campaign_authorization(
        campaign_authorization_path, manifest, wiff_fallback.BOUNDARY, wiff_fallback.ENTRY_POINT
    )
    jobs = [str(item) for item in (failed_job_ids or [])]
    rule = str(rule or "").strip() or wiff_fallback.WIFF_FALLBACK_RULE

    def refused(refusal: "wiff_fallback.WiffFallbackRefused") -> dict[str, Any]:
        return {"ok": False, "switched": False, "reason": refusal.reason, "detail": refusal.detail,
                "rule": rule, **refusal.evidence}

    try:
        plan = wiff_fallback.plan_wiff_fallback(manifest, jobs, rule=rule)
    except wiff_fallback.WiffFallbackRefused as refusal:
        return refused(refusal)
    preview = {
        "rule": rule,
        "manifest_path": str(path),
        "failed_jobs": plan["failed_jobs"],
        "swaps": wiff_fallback.swap_summary({"swaps": plan["swaps"]}),
        "swap_count": len(plan["swaps"]),
    }
    if not confirmed and crossing is None:
        return {
            "ok": True,
            "switched": False,
            "confirmation_required": True,
            "preview": preview,
            "message": (
                "Review the swaps. Call again with confirmed=true to read each .wiff's header and, where every one "
                "supports it, run the unit's next attempt on the .wiff."
            ),
        }
    extractor, extractor_record = _wiff_fallback_extractor(extractor_path, crossing is not None)
    try:
        record = wiff_fallback.switch_to_wiff(
            path, jobs, extractor_path=extractor, crossing=crossing, extractor=extractor_record, rule=rule
        )
    except wiff_fallback.WiffFallbackRefused as refusal:
        return refused(refusal)
    return {
        "ok": True,
        "switched": True,
        "confirmation_required": False,
        "preview": preview,
        "encoding_fallback": record,
        **({"campaign_authorization": crossing} if crossing else {}),
        "next_step": (
            "Prepare the unit again (msdial_prepare_repository_reanalysis), run its peak-count diagnostic again, and "
            "prepare its run: the analysis CSV, the threshold and the run bundle depend on the input list."
        ),
    }


def _unit_manifest_path(download_job_id: str, manifest_path: str, host: str, port: int) -> Path:
    """The unit manifest a raw-data tool acts on: manifest_path when it exists, else its download job's."""
    resolved = Path(str(manifest_path or "")).expanduser()
    if not resolved.is_file():
        if not download_job_id:
            raise ValueError("Provide either download_job_id or a manifest_path that exists.")
        _, manifest = _repository_download_job(download_job_id, host, port)
        resolved = Path(manifest["manifest_path"])
    return resolved


@_mcp_tool()
@_structured_validation_errors
def msdial_cleanup_repository_raw(
    download_job_id: str = "",
    manifest_path: str = "",
    confirmed: bool = False,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    campaign_authorization_path: str = "",
) -> dict[str, Any]:
    """Preview, and only on explicit confirmation perform, deletion of one unit's downloaded raw data.

    With confirmed=false nothing is deleted and the result carries what a deletion would remove and what
    would survive it: the target path, the file count and bytes that would be freed, the retained
    artifact inventory, and any blockers. Only a caller that has shown those to the user and received an
    explicit answer may call again with confirmed=true. A run finishing does not authorise this, whatever
    retention policy was chosen at download time.

    Either identifier works. manifest_path is accepted because the job registry keeps only the most
    recently updated jobs and downgrades running jobs on restart, so a unit whose download job has aged
    out would otherwise have no way back to its own raw data.

    campaign_authorization_path names a recorded campaign approval. It stands in for confirmed=true only
    when it covers boundary 5 for this unit, the approval states delete_after_validated_output, the
    unit's own manifest recorded that same policy at download, and the preview is ready - every guard of
    the preview still applies. The crossing is recorded in the manifest before anything is deleted.

    A split parent's manifest is released here too: its raw tree, which every part reads, goes only once
    every part has ended (validated, failed after its retries, skipped or excluded), and the parent stays
    split_by_acquisition. A part's own preview carries its parent's plan (split_parent_plan).

    Every deletion is recorded in the manifest (raw_deletion, or raw_release for a split parent): the files
    and bytes removed, what was kept, and who authorised it. One a held file stopped is recorded as partial
    and resumes when called again. A multiply-linked file loses only this name; its attributes are untouched.

    A finished run whose MS-DIAL containers could not be moved out of the raw tree holds the deletion
    (finalisation_holds in the manifest). Both calls retry that move first; while it still fails the preview
    lists it as a blocker and the deletion is refused. A project restored for viewing
    (msdial_restore_project_for_viewing) holds it too, until msdial_undo_project_restore takes it back.

    A unit leased through the accession download store releases its store claims with its tree. The
    preview's download_store says how many of the tree's bytes are links to the store's files
    (tree_bytes_kept_by_store), which a person's confirmation does not free: store objects are deleted only
    under a campaign approval covering every unit that released them. Asked again once made, the cleanup
    deletes nothing (already_cleaned) and makes a store release the first one left unmade.
    """
    from .repository_reanalysis import cleanup_download_lease

    resolved = _unit_manifest_path(download_job_id, manifest_path, host, port)
    authorized = bool(str(campaign_authorization_path or "").strip())
    result = cleanup_download_lease(
        resolved,
        confirmed=confirmed,
        campaign_authorization_path=campaign_authorization_path or None,
        entry_point="msdial_cleanup_repository_raw",
    )
    if authorized and not result.get("deleted"):
        result.setdefault("message", "Nothing was deleted: the approval covers this unit, but the deletion is not ready.")
    elif not confirmed and not authorized and not result.get("deleted"):
        result["message"] = (
            "Nothing was deleted. Show the deletion target, the size and the retained artifacts to the "
            "user, and call again with confirmed=true only after an explicit answer."
        )
    return result


@_mcp_tool()
@_structured_validation_errors
def msdial_discard_repository_raw(
    download_job_id: str = "",
    manifest_path: str = "",
    confirmed: bool = False,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    campaign_authorization_path: str = "",
    release_disposition_hold: bool = False,
) -> dict[str, Any]:
    """Preview, and only on explicit confirmation perform, deletion of the raw data of a unit with no validated output.

    For a unit skipped or excluded after its download, one whose download failed, or one whose run failed.
    With confirmed=false and no approval nothing is deleted and the result carries the plan: the target, its
    files and bytes, any mzTab-M in the output, and what refuses the discard. A validated unit is refused here;
    its raw data are deleted by msdial_cleanup_repository_raw.

    campaign_authorization_path names a recorded campaign approval. It stands in for confirmed=true only when
    it covers boundary 5 for this unit (or the unit it was split from) and the approval and the unit both state
    delete_after_validated_output. Under it, and only under it, a failed unit whose output holds an
    unvalidated or invalid mzTab-M is discarded too: the mzTab-M, its validation and the failure record are
    kept under output as failure artifacts and never deleted. A refusal under an approval returns blockers, with
    nothing recorded or deleted.

    A split parent is released as msdial_cleanup_repository_raw releases one. For a split part, an approval
    records that the part has ended, deleting nothing: its raw data are its parent's, released with them.

    release_disposition_hold (default false) is the operator's explicit decision to skip a unit, or split part,
    whose campaign disposition holds it (hold true, e.g. aif_multi_ce_awaiting_console). Without it such a
    unit is never discarded, under an approval or with confirmed=true, and a held part keeps its parent's raw
    data. With it and an approval covering boundary 5 (or confirmed=true) the discard proceeds and records
    disposition_hold_released_by "operator_skip"; on a split parent it lifts its held parts' holds the same way.
    Pass it only on that explicit decision, never because a hold blocks a discard.
    """
    from .repository_reanalysis import discard_download_lease

    resolved = _unit_manifest_path(download_job_id, manifest_path, host, port)
    authorized = bool(str(campaign_authorization_path or "").strip())
    result = discard_download_lease(
        resolved,
        confirmed=confirmed,
        campaign_authorization_path=campaign_authorization_path or None,
        entry_point="msdial_discard_repository_raw",
        release_disposition_hold=bool(release_disposition_hold),
    )
    if not confirmed and not authorized and not result.get("deleted"):
        result["message"] = (
            "Nothing was deleted. Show the deletion target, the size and what refuses it to the user, and call "
            "again with confirmed=true only after an explicit answer."
        )
    return result


@_mcp_tool()
@_structured_validation_errors
def msdial_download_store_status(
    workspace_root: str,
    repository: str = "",
    accession: str = "",
    analysis_unit_id: str = "",
) -> dict[str, Any]:
    """Show the accession download stores under a workspace root. Read-only: nothing is fetched or deleted.

    A store, <workspace_root>\\<repository>\\<accession>\\_dl, holds each object one or more units of the
    accession fetch, once, kept by one claim per unit (pending: claimed before its lease; materialized: its
    raw tree links the object; released). For each store: its objects with the units whose live claims keep
    them, its claims by state and by unit (with each unit's manifest status), partial transfers, lock
    holders, objects no live claim holds (which a collection under a campaign approval deletes once it covers
    every unit that released them) and live claims of units whose raw data are already released.
    ``repository`` and ``accession`` narrow it to one store, ``analysis_unit_id`` to one unit's claims.
    ``store_mode`` is the saved setting: "campaign" (the default) uses the store for campaign units only,
    "always" for every lease.
    """
    from .repository_reanalysis import download_store_status

    return download_store_status(
        _validated_workspace_root(workspace_root), repository=repository, accession=accession, unit_id=analysis_unit_id
    )


@_mcp_tool()
@_structured_validation_errors
def msdial_list_remote_archive(
    url: str,
    max_bytes: int = 512 * 1024,
    timeout_seconds: float = 30.0,
    expected_size_bytes: int | None = None,
    member_limit: int = 1000,
    output_path: str = "",
) -> dict[str, Any]:
    """List a remote zip archive's members from its central directory, over HTTP Range requests. Read-only.

    Nothing is downloaded beyond the archive's tail and its central directory, and nothing is written unless
    ``output_path`` names a new .json file for the full listing. Each member carries its path, size,
    compressed size, CRC32, compression and timestamp; byte-identical files (same CRC32 and size) are
    grouped in ``identical_content_groups``. The provenance records the URL, every request with its range,
    status and bytes, the total fetched, the archive's size, ETag and Last-Modified, and the SHA-256 of the
    central directory bytes.

    Refused, with ``ok: false`` and a ``reason``: a server that does not answer Range requests with 206
    (``range_not_supported``, its body unread), a sign-in, landing or error page answered in the archive's
    place (``not_an_archive_response``: an access problem, not missing range support), a listing that would
    fetch more than ``max_bytes`` (``byte_cap_exceeded``; default 512 KiB, at most 16 MiB), an archive that
    changed between requests (``changed_during_listing``), a file that is not a zip (``not_a_zip``), a split
    zip (``multi_disk``), a malformed directory, a timeout (``timeout_seconds`` per socket operation, and 120 s
    for the whole listing, enforced while headers and bodies arrive), any URL that is not http or https
    (``unsupported_url``), and a redirect to any other scheme (``unsupported_redirect``, not followed). A
    redirect's body is never read; each hop is recorded with its status, target and declared length.
    ``expected_size_bytes`` (a size the repository or the Catalog declared, an integer or a whole-number float)
    adds a warning when the served archive differs. ``member_limit``
    bounds the members in this reply; the counts, groups and ``output_path`` cover all of them.
    """
    from .remote_archive import RemoteArchiveError, identical_content_groups, list_remote_zip

    destination: Path | None = None
    if str(output_path or "").strip():
        destination = Path(str(output_path)).expanduser()
        if not destination.is_absolute() or destination.suffix.lower() != ".json":
            raise ValueError("output_path must be an absolute path to a .json file.")
        if destination.exists():
            raise ValueError(f"output_path already exists and is not overwritten: {destination}")
        if not destination.parent.is_dir():
            raise ValueError(f"The folder of output_path does not exist: {destination.parent}")
    try:
        limit = int(member_limit)
    except (TypeError, ValueError):
        raise ValueError(f"member_limit must be a whole number, not {member_limit!r}.")
    if limit < 0:
        raise ValueError("member_limit must be 0 or more.")
    try:
        listing = list_remote_zip(
            url,
            max_bytes=max_bytes,
            timeout_seconds=timeout_seconds,
            expected_size_bytes=expected_size_bytes,
        )
    except RemoteArchiveError as error:
        return error.as_result()
    listing["identical_content_groups"] = identical_content_groups(listing["members"])
    if destination is not None:
        temporary = destination.with_name(destination.name + ".partial")
        temporary.write_text(json.dumps(listing, indent=1, ensure_ascii=False), encoding="utf-8")
        temporary.replace(destination)
        listing["output_path"] = str(destination)
    members = listing["members"]
    if len(members) > limit:
        listing["members"] = members[:limit]
        listing["members_truncated"] = True
        listing["members_in_reply"] = limit
        listing["members_note"] = (
            f"{len(members):,} members, the first {limit:,} shown. "
            + (
                f"The full listing is in {destination}."
                if destination is not None
                else "Give output_path to keep the full listing, or call list_remote_zip in process."
            )
        )
    return listing


def _existing_manifest(manifest_path: str) -> Path:
    path = Path(str(manifest_path or "")).expanduser()
    if not str(manifest_path or "").strip() or not path.is_absolute() or not path.is_file():
        raise ValueError("Give the absolute path of an existing unit manifest (provenance/run-manifest.json).")
    return path.resolve()


@_mcp_tool()
@_structured_validation_errors
def msdial_restore_project_for_viewing(
    manifest_path: str,
    job_id: str = "",
    confirmed: bool = False,
) -> dict[str, Any]:
    """Preview, and only on explicit confirmation make, a finalised campaign unit's MS-DIAL project openable for viewing.

    Finalisation moves a campaign unit's MS-DIAL containers into output/msdial-intermediates and its
    loaded-library copy into the library-copy store (<workspace_root>/_library_copies), so the project cannot be
    opened as it stands. A restore copies each container back to the path under the raw directory the .mddata
    names - creating the directories it needs, whether the raw files are present or released - links the run's
    store object into the output under the run's own <project>_Loaded.msp2.dbs name (a hard link on the same
    volume, else a verified copy), and backs up the .mdproject, .mddata and _Loaded.msp2 under
    <workspace_root>/_viewing/r-<restore_id>. Containers are copied, never moved or linked.

    While it stands, a viewing_restore hold blocks sharing and raw deletion: no publication report, raw cleanup,
    discard or split-parent release, the campaign's included, until msdial_undo_project_restore takes it back.
    No Console job starts on the unit meanwhile (reason viewing_restore_active), no new production run is
    prepared, and no new download lease or split replaces the record the undo reads. The containers restored are
    those the run's finalisation moved and those a retry of its held move moved later.

    It is refused - nothing written - for a unit with no run finalisation or no campaign approval, a run that
    moved no containers or whose pending containers no retry moved, no store object recorded for the run (a unit
    finalised before 0.5.37 needs `python -m msdial_app.library_copy_store attach` first), a restore already
    standing, any other finalisation hold, a run, retention-time preview or download under way, a raw deletion
    begun and not finished, an output already holding a library copy, any target path that exists, and any path
    it would write outside the workspace root its record names paths against. A confirmed restore holds the
    raw-deletion locks of the unit (and of the unit whose raw tree a split part reads) from before its hold is
    written until its last copy is made, so a cleanup, discard or split-parent release under way refuses it and
    none starts meanwhile; a Console job of the unit still being prepared refuses it too.

    With confirmed=false nothing is written and the result carries the store object and how it was verified,
    the number and bytes of containers, the targets and directories it would create, whether the raw files are
    present (when they are not, MS-DIAL needs a GUI that opens a project without them), every path relative to
    the workspace root, and the hold. Only a caller that has shown those to the user and received an explicit
    answer may call again with confirmed=true. job_id defaults to the unit's finalised run, the only one that
    can be restored. Nothing here launches MS-DIAL.
    """
    from .project_restore import restore_project_for_viewing

    return restore_project_for_viewing(_existing_manifest(manifest_path), job_id=job_id, confirmed=bool(confirmed))


@_mcp_tool()
@_structured_validation_errors
def msdial_undo_project_restore(
    manifest_path: str,
    restore_id: str = "",
    confirmed: bool = False,
) -> dict[str, Any]:
    """Preview, and only on explicit confirmation take back, a restore made by msdial_restore_project_for_viewing.

    It removes exactly what the restore's record lists - the container copies, the directories it made (only
    when empty) and the library-copy link or the restore's own copy of the object - in the output directory the
    restore recorded, puts back a .mdproject, .mddata or _Loaded.msp2 whose sha256 changed since its backup (the
    changed file is kept under _viewing/r-<restore_id>/gui-saved/<utc>, one directory per call), and lifts the
    viewing_restore hold, recording the outcome in viewing_restores. Any other file that appeared in the output
    or in the raw-side directories it copied into is reported, never deleted. A library copy MS-DIAL's GUI wrote
    - over the link on a save, or beside it on a "Save as" - goes through the library-copy store, which removes
    it only where it holds the same content, and is recorded as the GUI's (library_copy_records, action
    undo_gui_copy), never as the run's own; that record is kept in the restore's own record as it is stored, so
    a later call names it if this one cannot write the manifest. The link is removed only as the file the undo
    read: a save MS-DIAL makes on close in between is stored as the GUI's instead. A file still open in MS-DIAL,
    a GUI copy the store could not take, a library copy saved while the undo ran, a directory the restore made
    that now holds files it did not make, or a path it could not name leaves the restore held (state partial);
    close MS-DIAL, settle what is named and call again. Two split parts restored into one released raw tree:
    the other part's copies are never reported as new, and a directory this restore made that holds only them
    keeps it held until that restore is undone (other_restores, shared_directories). If the unit manifest could
    not be written, the restore is recorded lifting_hold and the next call only lifts the hold.

    MS-DIAL holds no file open between saves, so the undo cannot tell that the project is still open, and a save
    MS-DIAL made after it would put a whole library copy back into the output with no hold. A confirmed undo is
    therefore refused while MS-DIAL's GUI (MSDIAL.exe) runs; the preview names it (msdial_gui). It is refused too
    while a restore of the unit is still making its copies. If the unit manifest could not be written by an
    earlier call, a call that finds MS-DIAL has saved since takes the restore back again before lifting the hold.

    With confirmed=false nothing is removed and the result lists what would be removed, put back and reported.
    Only a caller that has shown those to the user, asked them to close MS-DIAL without saving, and received an
    explicit answer may call again with confirmed=true. restore_id defaults to the one restore standing on the
    unit.
    """
    from .project_restore import undo_project_restore

    return undo_project_restore(_existing_manifest(manifest_path), restore_id=restore_id, confirmed=bool(confirmed))


@_mcp_tool()
@_structured_validation_errors
def msdial_prepare_repository_reanalysis(
    download_job_id: str = "",
    hierarchy: list[str] | None = None,
    confirmed: bool = False,
    allow_partial_mapping: bool = False,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    manifest_path: str = "",
    campaign_authorization_path: str = "",
    new_run: bool = False,
) -> dict[str, Any]:
    """Project repository metadata into Class and prepare an analysis CSV after review.

    manifest_path reaches a unit whose download job the backend no longer holds; the recognised files
    are then rebuilt from the manifest's input_candidates, as the download job built them. A campaign
    approval covering boundary 3 for the unit stands in for confirmed=true and is recorded in the manifest.

    A manifest that carries input_lineage (every lease since 0.5.9) is built from it instead, one row per
    analysis input, a vendor folder being one (repository_analysis_rows). Where its inputs, lineage,
    declared inputs and sample rows disagree, or an acquisition type cannot be written, nothing is
    written but the failure, which is recorded in the manifest and returned with ok false, so an
    unattended caller goes on to its next unit.

    A UNIT PAST ITS RUN. A prepare never writes over the files of a run that finished (mztab_validated,
    completed, cleanup_pending_confirmation, or any unit whose production run was finalised, validation_failed
    included): its output_directory holds the analysis CSV that run read, and retained_artifact_inventory
    their checksums. Such a unit is refused (reason run_finished) and nothing is written, unless new_run=true
    asks for a new production run. Then, in the preview in memory only and on disk when the call writes, the
    finished run's records are copied unchanged into superseded_runs, output_directory becomes a new folder
    (<workspace>\\output-run-<n>), and the analysis CSV is written there; the old output directory and its
    files are left as they are. The reply describes it in preview.new_run. A new run is all or nothing: it is
    decided, its rows built, its aliases made and its metadata and CSV written into a hidden staging folder
    first, and only then, in one write under the manifest lock, the staging folder becomes output-run-<n> and
    the manifest records the new run with its CSV (and any campaign crossing). Where anything before that
    fails (rows that disagree, an alias that cannot be made, files that do not map, an error), or the manifest
    was written by another writer meanwhile (reason new_run_conflict), the manifest and every file of the
    finished run are left byte for byte as they were, the staging folder and the aliases the call made are
    removed, no failure record is written into the manifest, and the error is returned. A unit whose raw data were released
    (raw_cleaned, discarded) is refused with or without new_run (raw_released), and so is a new run while a run
    attempt of the unit may still be running (run_in_progress), one a legacy disposition decided again would
    not run (would_not_run), or one while the unit is restored for viewing in MS-DIAL (viewing_restore_active;
    msdial_undo_project_restore first). Each refusal returns ok false and writes nothing.

    A unit whose applied campaign disposition was decided before 0.5.29 (it records no
    declared_acquisition_source) is decided again here under the header-first rule (B2), from its recorded
    preflight, before its rows are built: in the preview in memory only, and on disk when the call writes
    (confirmed=true, or a campaign approval), before the CSV and whether or not the CSV then fails. A unit past
    its run is decided again only as a new run is prepared for it (new_run=true), never in place, and that
    decision is written only with the new run and its CSV, never on its own. The reply
    names what changed in legacy_disposition_redecision. The execution gate refuses such a disposition's rows
    where the new rule would not run them, so this is the step that clears that refusal.
    """
    job, manifest = _repository_unit(download_job_id, manifest_path, host, port)
    crossing = _campaign_authorization(
        campaign_authorization_path, manifest, 3, "msdial_prepare_repository_reanalysis"
    )
    from .repository_reanalysis import (
        NewProductionRunConflict,
        begin_new_production_run,
        finished_production_run,
        redecide_legacy_disposition,
        start_new_production_run,
    )

    writes = confirmed or crossing is not None
    finished = finished_production_run(manifest)
    if finished is not None and (finished["raw_released"] or not new_run):
        # Refused before anything is decided, built or written: the finished run's records stand as they are.
        return {
            "ok": False,
            "prepared": False,
            "confirmation_required": False,
            "reason": "raw_released" if finished["raw_released"] else "run_finished",
            "finished_run": finished,
            "detail": (
                f"This unit's raw data were released (status {finished['status']!r}); it never runs again, and "
                "nothing was written. Download it into a new lease to analyse it again."
                if finished["raw_released"]
                else f"This unit's production run has finished (status {finished['status']!r}), and its output "
                f"directory {finished['output_directory']} holds that run's files, the analysis CSV it read among "
                "them. A prepare never writes over them, and nothing was written."
            ),
            **(
                {}
                if finished["raw_released"]
                else {
                    "next_step": (
                        "To run the unit again, call again with new_run=true: the finished run's records are kept "
                        "under superseded_runs and the analysis CSV is written into a new output directory."
                    )
                }
            ),
        }
    new_run_record: dict[str, Any] | None = None
    redecision: dict[str, Any] | None = None
    pending: Any = None
    if finished is not None:
        if writes:
            # Decided in memory and committed only with its CSV (PendingNewProductionRun).
            new_run_record, manifest, pending = begin_new_production_run(manifest)
        else:
            new_run_record, manifest = start_new_production_run(manifest, write=False)
        if not new_run_record["started"] and new_run_record["reason"] != "no_finished_run":
            return {
                "ok": False,
                "prepared": False,
                "confirmation_required": False,
                "reason": new_run_record["reason"],
                "detail": str(new_run_record.get("detail") or new_run_record.get("error") or ""),
                "new_run": new_run_record,
            }
        redecision = new_run_record.pop("legacy_disposition_redecision", None)
    if new_run_record is None or not new_run_record["started"]:
        redecision, manifest = redecide_legacy_disposition(manifest, write=writes)
    if new_run and new_run_record is None:
        new_run_record = {"started": False, "reason": "no_finished_run", "written": False}
    try:
        result = _prepare_decided_repository_unit(
            job,
            manifest,
            hierarchy=hierarchy,
            download_job_id=download_job_id,
            confirmed=confirmed,
            allow_partial_mapping=allow_partial_mapping,
            crossing=crossing,
            redecision=redecision,
            new_run_record=new_run_record,
            pending=pending,
        )
    except NewProductionRunConflict as error:
        return {
            "ok": False,
            "prepared": False,
            "confirmation_required": False,
            "reason": "new_run_conflict",
            "detail": str(error),
            "new_run": new_run_record,
        }
    finally:
        if pending is not None:
            # Whatever stopped the new run before its commit, the staging folder and its aliases go.
            pending.abandon()
    if pending is not None and pending.committed:
        new_run_record["written"] = True
        if redecision is not None:
            redecision["written"] = True
    return result


def _prepare_decided_repository_unit(
    job: dict[str, Any] | None,
    manifest: dict[str, Any],
    *,
    hierarchy: list[str] | None,
    download_job_id: str,
    confirmed: bool,
    allow_partial_mapping: bool,
    crossing: dict[str, Any] | None,
    redecision: dict[str, Any] | None,
    new_run_record: dict[str, Any] | None,
    pending: Any,
) -> dict[str, Any]:
    """msdial_prepare_repository_reanalysis once the unit, and any new run of it, has been decided.

    ``pending`` is the confirmed new production run (repository_reanalysis.PendingNewProductionRun), else None.
    With it nothing is written but into its staging folder until pending.commit, which writes the manifest once.
    """
    from .repository_metadata import (
        apply_classes_to_analysis_files,
        metadata_workspace,
        project_class_hierarchy,
        save_metadata_review,
    )

    from .repository_metadata import apply_class_proposal

    project = manifest.get("project") or {}
    workspace = metadata_workspace(project)
    # The Catalog owns the scientific decision and records it as one Class label per sample. Saving
    # that proposal is the confirmation, so a proposal reaching here has already been approved; the
    # Catalog does not move its status field afterwards, and gating on a status it never sets would
    # silently turn this whole path off.
    proposal = project.get("class_proposal") or {}
    if proposal.get("assignments"):
        approved_fields = [str(item) for item in proposal.get("selected_fields") or []]
        if hierarchy is not None and list(hierarchy) != approved_fields:
            raise RuntimeError(
                "This unit has an approved Class proposal, so its per-sample assignments are applied "
                f"and a hierarchy argument may only restate the fields it selected ({approved_fields}). "
                f"Requested {list(hierarchy)}. To group the samples differently, create and approve a "
                "new proposal in the Catalog rather than re-deriving Class here."
            )
        projected = apply_class_proposal(workspace, proposal)
        selected_hierarchy = list(projected.get("hierarchy") or [])
    else:
        selected_hierarchy = list(
            hierarchy if hierarchy is not None else workspace.get("hierarchy", [])
        )
        projected = project_class_hierarchy(workspace, selected_hierarchy)
    if isinstance(manifest.get("input_lineage"), dict):
        return _prepare_repository_rows_from_lineage(
            job,
            manifest,
            projected,
            selected_hierarchy,
            download_job_id=download_job_id,
            confirmed=confirmed,
            allow_partial_mapping=allow_partial_mapping,
            crossing=crossing,
            redecision=redecision,
            new_run_record=new_run_record,
            pending=pending,
        )
    if job is not None:
        recognized = ((job.get("result") or {}).get("recognized") or {}).get("files", [])
    else:
        from .workflow import expand_paths_report

        recognized = expand_paths_report(list(manifest.get("input_candidates") or [])).get("files", [])
    application = apply_classes_to_analysis_files(projected, recognized)
    from .repository_reanalysis import (
        acquisition_start_order,
        record_analytical_order,
        with_order_source,
    )

    analytical_order = with_order_source(
        acquisition_start_order(
            manifest,
            [str(item.get("file_path", "")) for item in application["files"]],
            [str(item.get("class_id", "")) for item in application["files"]],
        ),
        application["files"],
        application.get("declared_order_files") or [],
        recognized,
    )
    output_root = str(manifest.get("output_directory") or "")
    raw_retention_policy = str(
        (job or {}).get("raw_retention_policy") or manifest.get("raw_retention_policy") or "keep"
    )
    answer_seed = _repository_answer_seed(
        projected, manifest, output_root, raw_retention_policy
    )
    from .repository_qa import repository_internal_standard_evidence

    # Preparing the analysis CSV is allowed for an ineligible unit -- reviewing its metadata is part of
    # how a unit becomes eligible. Running MS-DIAL is not, and that refusal happens at the run endpoint.
    # Stating the verdict here means a caller finds out before it plans a run, not after it starts one.
    execution_allowed = manifest.get("execution_allowed") is True
    execution_blockers: list[str] = []
    if not execution_allowed:
        execution_blockers.append(
            "execution_allowed is not true for this analysis unit "
            f"(status {manifest.get('status', 'unknown')!r}). MS-DIAL will refuse to start until a "
            "raw-header preflight settles the unit's technical conditions."
        )
    preview = {
        "download_job_id": download_job_id,
        "manifest_path": manifest["manifest_path"],
        "analysis_input_path": manifest.get("analysis_input_path"),
        "output_root": output_root,
        "execution_allowed": execution_allowed,
        "execution_blockers": execution_blockers,
        "class_source": projected.get("class_source", "hierarchy"),
        "class_proposal_provenance": projected.get("class_proposal_provenance"),
        "class_hierarchy": selected_hierarchy,
        "matched_count": application["matched_count"],
        "recognized_count": len(recognized),
        "unmatched": application["unmatched"],
        "ambiguous": application["ambiguous"],
        "answer_seed": answer_seed,
        "qa_internal_standard_evidence": repository_internal_standard_evidence(projected),
        # The record keeps every file with its order; the preview says how many, so that a large unit's
        # manifest does not land in the model context.
        "analytical_order": {
            key: value for key, value in analytical_order.items() if key not in ("orders", "files")
        } | {"files_recorded": len(analytical_order.get("files") or [])},
    }
    if crossing:
        preview["campaign_authorization"] = crossing
    if redecision is not None:
        preview["legacy_disposition_redecision"] = redecision
    if new_run_record is not None:
        preview["new_run"] = new_run_record
    if not confirmed and crossing is None:
        return {
            "prepared": False,
            "confirmation_required": True,
            "preview": preview,
            "message": (
                "Review the Class hierarchy and file matching. Call again with confirmed=true "
                "to write reviewed metadata and analysis_files.csv."
            ),
        }
    if (application["unmatched"] or application["ambiguous"]) and not allow_partial_mapping:
        raise RuntimeError(
            "Repository metadata did not map uniquely to every recognized raw file. "
            "Review unmatched/ambiguous paths, or explicitly set allow_partial_mapping=true."
        )
    if pending is not None:
        from .repository_reanalysis import analytical_order_change, campaign_authorization_change

        saved = save_metadata_review(
            projected,
            pending.staging_directory(),
            application["files"],
            analytical_orders=analytical_order.get("orders"),
        )
        if not saved.get("analysis_files_csv"):
            raise RuntimeError("No analysis_files.csv was generated from the repository download.")
        saved = {key: str(pending.staged(value)) for key, value in saved.items()}
        pending.commit(
            ([campaign_authorization_change(crossing)] if crossing else [])
            + [analytical_order_change(analytical_order)]
        )
        answer_seed["repository_metadata_path"] = saved["metadata_json"]
        return {
            "prepared": True,
            "input_path": saved["analysis_files_csv"],
            "output_root": output_root,
            "files": saved,
            "preview": preview,
            "next_step": (
                "Pass input_path and preview.answer_seed to msdial_guided_analysis_plan, then "
                "collect any remaining scientific decisions before execution."
            ),
        }
    if crossing:
        from .repository_reanalysis import record_campaign_authorization

        record_campaign_authorization(manifest["manifest_path"], crossing)
    saved = save_metadata_review(
        projected,
        output_root,
        application["files"],
        analytical_orders=analytical_order.get("orders"),
    )
    input_path = saved.get("analysis_files_csv")
    if not input_path:
        raise RuntimeError("No analysis_files.csv was generated from the repository download.")
    # Only once the CSV it describes exists, so a failed prepare cannot replace a valid record.
    record_analytical_order(manifest["manifest_path"], analytical_order)
    answer_seed["repository_metadata_path"] = saved["metadata_json"]
    return {
        "prepared": True,
        "input_path": input_path,
        "output_root": output_root,
        "files": saved,
        "preview": preview,
        "next_step": (
            "Pass input_path and preview.answer_seed to msdial_guided_analysis_plan, then "
            "collect any remaining scientific decisions before execution."
        ),
    }


def _prepare_repository_rows_from_lineage(
    job: dict[str, Any] | None,
    manifest: dict[str, Any],
    projected: dict[str, Any],
    selected_hierarchy: list[str],
    *,
    download_job_id: str,
    confirmed: bool,
    allow_partial_mapping: bool,
    crossing: dict[str, Any] | None,
    redecision: dict[str, Any] | None = None,
    new_run_record: dict[str, Any] | None = None,
    pending: Any = None,
) -> dict[str, Any]:
    """msdial_prepare_repository_reanalysis for a manifest with input_lineage: one row per analysis input.

    WHY NOT THE RECOGNISED FILES. They were the download job's, and the registry keeps a hundred jobs; they
    were matched to sample rows by file name, which a folder named raw/x.raw/ in its sample row never
    matched; and the unit's one acquisition label was written on every row. The rows come from the record
    the lease wrote for this, and each row's acquisition type from that file's own header.
    """
    from .repository_analysis_rows import (
        blocking_failures,
        build_repository_analysis_rows,
        create_console_aliases,
        order_rows,
        record_analysis_csv,
        record_analysis_csv_failure,
        write_analysis_csv,
    )
    from .repository_metadata import save_metadata_review
    from .repository_qa import repository_internal_standard_evidence
    from .repository_reanalysis import record_analytical_order, record_campaign_authorization

    built = build_repository_analysis_rows(manifest, projected)
    analytical_order = order_rows(manifest, built)
    output_root = str(manifest.get("output_directory") or "")
    raw_retention_policy = str(
        (job or {}).get("raw_retention_policy") or manifest.get("raw_retention_policy") or "keep"
    )
    answer_seed = _repository_answer_seed(projected, manifest, output_root, raw_retention_policy)
    # THE ROWS' TYPES, NOT THE UNIT'S. The guided plan writes an answered acquisition_type over every file
    # (agent_workflow._workflow), and the seed reads the unit's one label, 'DIA' as SWATH: a Waters MSe
    # unit whose headers say AIF would have run as SWATH. The seed carries the type every row shares, and
    # none where the rows differ, so each file runs as the CSV says.
    row_types = {row["acquisition_type"] for row in built["rows"] if row["acquisition_type"]}
    if len(row_types) == 1:
        answer_seed["acquisition_type"] = next(iter(row_types))
    else:
        answer_seed.pop("acquisition_type", None)
    execution_allowed = manifest.get("execution_allowed") is True
    execution_blockers: list[str] = []
    if not execution_allowed:
        execution_blockers.append(
            "execution_allowed is not true for this analysis unit "
            f"(status {manifest.get('status', 'unknown')!r}). MS-DIAL will refuse to start until a "
            "raw-header preflight settles the unit's technical conditions."
        )
    failures = built["failures"]
    blocking = blocking_failures(built, allow_partial_mapping)
    unmatched = next((item["inputs"] for item in failures if item["code"] == "input_without_sample"), [])
    # A row two inputs name, an input two rows name, or an input of a sample whose rows do not say which.
    ambiguous = [
        name
        for item in failures
        if item["code"] in ("sample_row_with_two_inputs", "input_with_two_sample_rows", "sample_row_not_identified")
        for name in item["inputs"]
    ]
    preview = {
        "download_job_id": download_job_id,
        "manifest_path": manifest["manifest_path"],
        "analysis_input_path": manifest.get("analysis_input_path"),
        "output_root": output_root,
        "execution_allowed": execution_allowed,
        "execution_blockers": execution_blockers,
        "class_source": projected.get("class_source", "hierarchy"),
        "class_proposal_provenance": projected.get("class_proposal_provenance"),
        "class_hierarchy": selected_hierarchy,
        "built_from": built["built_from"],
        "counts": built["counts"],
        "matched_count": sum(1 for row in built["rows"] if row["sample_id"]),
        "recognized_count": len(built["rows"]),
        "unmatched": unmatched,
        "ambiguous": ambiguous,
        "acquisition_types": {
            value: sum(1 for row in built["rows"] if row["acquisition_type"] == value)
            for value in built["acquisition_types"]
        },
        "console_aliases": len(built["aliases"]),
        "class_id_aliases": built["class_id_aliases"],
        "excluded_inputs": built["excluded_inputs"],
        "failures": failures,
        "blocking_failures": [item["code"] for item in blocking],
        # What stops nothing and is recorded with the CSV: sample rows without an input (ST001264 runs 3 of its
        # 31), and inputs whose raw file the lease paired by an inferred rule.
        "warnings": list(built.get("warnings") or []),
        "sample_row_coverage": dict(built.get("sample_row_coverage") or {}),
        "inferred_name_pairings": list(built.get("inferred_name_pairings") or []),
        # Archive members no sample row pairs with, run as unattributed inputs (2026-10-07).
        "unattributed_inputs": list(built.get("unattributed_inputs") or []),
        **({"aif_run_as_swath": dict(built["aif_run_as_swath"])} if built.get("aif_run_as_swath") else {}),
        **({"aif_multi_ce_run": dict(built["aif_multi_ce_run"])} if built.get("aif_multi_ce_run") else {}),
        "answer_seed": answer_seed,
        "qa_internal_standard_evidence": repository_internal_standard_evidence(projected),
        "analytical_order": {
            key: value for key, value in analytical_order.items() if key not in ("orders", "files")
        } | {"files_recorded": len(analytical_order.get("files") or [])},
    }
    if crossing:
        preview["campaign_authorization"] = crossing
    if redecision is not None:
        # A disposition decided before 0.5.29, decided again: the rows above are built from the new decision.
        preview["legacy_disposition_redecision"] = redecision
    if new_run_record is not None:
        # A new production run of a unit past its run: output_root above is the new run's folder.
        preview["new_run"] = new_run_record
    if not confirmed and crossing is None:
        return {
            "prepared": False,
            "confirmation_required": True,
            "preview": preview,
            "message": (
                "Review the Class assignments and the one row per analysis input"
                + (", and the failures that stop the CSV" if blocking else "")
                + ". Call again with confirmed=true to write reviewed metadata and analysis_files.csv."
            ),
        }
    if pending is not None:
        return _commit_new_run_rows(
            pending, built, projected, analytical_order, blocking, crossing, preview, answer_seed, output_root
        )
    if crossing:
        record_campaign_authorization(manifest["manifest_path"], crossing)
    if not blocking:
        blocking = create_console_aliases(built)
    if blocking:
        # A FAILURE RECORD FOR THIS UNIT, NOT AN EXCEPTION. The unit's own records disagree, or a row
        # could not be written as the Console reads it; the manifest says which, and nothing is written
        # that a run could start from.
        record = record_analysis_csv_failure(manifest["manifest_path"], built, blocking)
        return {
            "ok": False,
            "prepared": False,
            "reason": "analysis_csv_failed",
            "codes": sorted({item["code"] for item in blocking}),
            "detail": " ".join(item["message"] for item in blocking),
            "analysis_csv": record,
            "preview": preview,
        }
    saved = save_metadata_review(_with_raw_file_paired_by(projected, built), output_root)
    input_path = write_analysis_csv(built, Path(output_root) / "analysis_files.csv")
    saved["analysis_files_csv"] = str(input_path)
    record_analysis_csv(manifest["manifest_path"], built, input_path)
    # Only once the CSV it describes exists, so a failed prepare cannot replace a valid record.
    record_analytical_order(manifest["manifest_path"], analytical_order)
    answer_seed["repository_metadata_path"] = saved["metadata_json"]
    return {
        "prepared": True,
        "input_path": str(input_path),
        "output_root": output_root,
        "files": saved,
        "preview": preview,
        "next_step": (
            "Pass input_path and preview.answer_seed to msdial_guided_analysis_plan, then "
            "collect any remaining scientific decisions before execution."
        ),
    }


def _with_raw_file_paired_by(projected: dict[str, Any], built: dict[str, Any]) -> dict[str, Any]:
    """The projected sample rows, each saying how its raw file was paired with its input.

    exact, or the inferred rule (prefixed_member_name, leading_identifier_token, converted_member_stem); a row without an input says
    nothing. Both the prepare of a unit's first run and of a new production run write it into the reviewed
    sample TSV, so an inferred pairing is on record in every run's table.

    An archive member no sample row pairs with, included as an unattributed input (user decision, 2026-10-07),
    gets a row of its own after the unit's sample rows: its stem as the sample id, its member name as the raw
    file, raw_file_paired_by unattributed_member, and the Class its CSV row takes.
    """
    paired_by = {
        row["sample_row_index"]: row["raw_file_paired_by"]
        for row in built["rows"]
        if row["sample_row_index"] is not None
    }
    unattributed = [
        {
            "sample_id": str(item.get("sample_id") or ""),
            "source_name": str(item.get("sample_id") or ""),
            "raw_file": str(item.get("member_name") or item.get("input") or ""),
            "values": {},
            "class_id": str(built.get("unattributed_class") or ""),
            "raw_file_paired_by": "unattributed_member",
        }
        for item in built.get("unattributed_inputs") or []
    ]
    return {
        **projected,
        "rows": [
            *(
                {**row, "raw_file_paired_by": paired_by.get(index, "")}
                for index, row in enumerate(projected.get("rows") or [])
            ),
            *unattributed,
        ],
    }


def _commit_new_run_rows(
    pending: Any,
    built: dict[str, Any],
    projected: dict[str, Any],
    analytical_order: dict[str, Any],
    blocking: list[dict[str, Any]],
    crossing: dict[str, Any] | None,
    preview: dict[str, Any],
    answer_seed: dict[str, Any],
    output_root: str,
) -> dict[str, Any]:
    """The confirmed lineage prepare of a new production run: staged, then committed in one manifest write.

    A failure returns analysis_csv_failed as any prepare does, but nothing of it is written into the manifest:
    the unit keeps its finished run, and the caller (msdial_prepare_repository_reanalysis) removes the staging
    folder and the aliases this call made.
    """
    from .repository_analysis_rows import (
        analysis_csv_change,
        analysis_csv_failure_record,
        create_console_aliases,
        write_analysis_csv,
    )
    from .repository_metadata import save_metadata_review
    from .repository_reanalysis import analytical_order_change, campaign_authorization_change

    if not blocking:
        blocking = create_console_aliases(built, made=pending.aliases_made)
    if blocking:
        record = analysis_csv_failure_record(built, blocking)
        return {
            "ok": False,
            "prepared": False,
            "reason": "analysis_csv_failed",
            "codes": sorted({item["code"] for item in blocking}),
            "detail": " ".join(item["message"] for item in blocking)
            + " No new run was prepared: the unit's finished run and its manifest are as they were.",
            "analysis_csv": {**record, "written_to_manifest": False},
            "preview": preview,
        }
    staging = pending.staging_directory()
    saved = save_metadata_review(_with_raw_file_paired_by(projected, built), staging)
    staged_csv = write_analysis_csv(built, staging / "analysis_files.csv")
    saved["analysis_files_csv"] = str(staged_csv)
    saved = {key: str(pending.staged(value)) for key, value in saved.items()}
    input_path = saved["analysis_files_csv"]
    # Every alias the CSV names, made here or reused: the commit refuses if a concurrent prepare that made one
    # has since abandoned it (review r7-62).
    required = [
        path
        for row in built.get("rows") or []
        if row.get("console_alias")
        for path in (
            Path(row["console_alias"]["path"]),
            *(
                Path(row["console_alias"]["path"]).with_name(str(name))
                for name in row["console_alias"].get("sidecars") or []
            ),
        )
    ]
    pending.commit(
        ([campaign_authorization_change(crossing)] if crossing else [])
        + [analysis_csv_change(built, input_path), analytical_order_change(analytical_order)],
        required_paths=required,
    )
    answer_seed["repository_metadata_path"] = saved["metadata_json"]
    return {
        "prepared": True,
        "input_path": input_path,
        "output_root": output_root,
        "files": saved,
        "preview": preview,
        "next_step": (
            "Pass input_path and preview.answer_seed to msdial_guided_analysis_plan, then "
            "collect any remaining scientific decisions before execution."
        ),
    }


@_mcp_tool()
@_structured_validation_errors
def msdial_repository_qa_evidence(
    download_job_id: str = "",
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    manifest_path: str = "",
) -> dict[str, Any]:
    """Return repository declarations that may identify LC-MS internal-standard QA targets."""
    _, manifest = _repository_unit(download_job_id, manifest_path, host, port)
    from .repository_metadata import metadata_workspace
    from .repository_qa import repository_internal_standard_evidence

    workspace = metadata_workspace(manifest.get("project") or {})
    evidence = repository_internal_standard_evidence(workspace)
    return {
        "repository": workspace.get("repository"),
        "accession": workspace.get("accession"),
        "ion_mode": workspace.get("ion_mode"),
        "target_omics": workspace.get("target_omics"),
        "evidence": evidence,
        "review_required": bool(evidence),
        "message": (
            "Use the repository evidence to draft name/adduct/mz/tolerances, but present them "
            "as reviewable candidates. Do not invent RT; leave it null unless recorded."
            if evidence
            else "No internal-standard declaration was found in the repository metadata."
        ),
    }


@_mcp_tool()
@_structured_validation_errors
def msdial_list_worksets(
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
) -> dict[str, Any]:
    """List the five built-in MS-DIAL worksets and user-saved worksets."""
    return _request_json("GET", "/api/agent/worksets", host=host, port=port)


@_mcp_tool()
@_structured_validation_errors
def msdial_save_workset(
    name: str,
    answers: dict[str, Any] | None = None,
    description: str = "",
    workflow_overrides: dict[str, Any] | None = None,
    run_directory: str = "",
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    lab_lipidomics_contract_path: str = "",
) -> dict[str, Any]:
    """Save reusable scientific choices as a named local workset.

    Give run_directory to save the answers a finished run actually used, rather than
    retyping them; the run records them beside its bundle. Dataset-scoped answers --
    the Class confirmation, the dilution factor, the paths -- are left out on purpose
    and the result names them under not_reusable.

    Give lab_lipidomics_contract_path instead to save a laboratory lipidomics workset (kind
    lab-lipidomics) for both polarities: the LBM2, the salt, both RT tolerances, the
    internal-standard libraries and the workbook, each with its sha256, the amount column and the
    method. It fills msdial_lipidomics_check_inputs(workset_id=...) for the next batch; the sample
    table, the analysis purpose, the workbook's sample amount, dilution factors, paths and the
    accepted threshold are not carried.
    """
    return _request_json(
        "POST",
        "/api/agent/worksets/save",
        host=host,
        port=port,
        body={
            "name": name,
            "description": description,
            "answers": answers or {},
            "workflow_overrides": workflow_overrides or {},
            "run_directory": run_directory,
            "lab_lipidomics_contract_path": lab_lipidomics_contract_path,
        },
        timeout=120,
    )


@_mcp_tool()
@_structured_validation_errors
def msdial_lipidomics_check_inputs(
    pos_path: str,
    neg_path: str,
    lbm_path: str = "",
    solvent_type: str = "",
    retention_time_tolerance: float | None = None,
    is_text_pos: str = "",
    is_text_neg: str = "",
    quant_table_path: str = "",
    amount_column: str = "",
    sample_metadata_path: str = "",
    internal_standard_rt_tolerance: float | None = None,
    analysis_root: str = "",
    analysis_purpose: str = "",
    console_path: str = "",
    raw_location: str = "",
    number_of_threads: int | None = None,
    workset_id: str = "",
    merge_selection_accepted: StrictFlag = False,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
) -> dict[str, Any]:
    """Check a laboratory lipidomics batch's inputs; read-only, nothing is written or run.

    Call it first with only the two raw folders: it lists what is there (raw files per polarity,
    MS-DIAL intermediates already beside them, candidate text libraries, workbooks and LBM2 files
    beside the data, which are listed and never proposed, and Excel lock files) and every question
    still open. Then ask the person every open question in one message and call it again with the
    answers.

    quant_table_path is the quantification input, in either form. Format 1
    (docs/lab-lipidomics-quant-input.md: one workbook with Settings, Standards, Class standards and
    Selection, or a folder of the same four tables as .tsv or .csv) holds the standards' amounts and
    peaks itself: give it alone, without is_text_pos, is_text_neg or amount_column; quant_input then
    shows its tables as read. The earlier form is quant_utility_table.xlsx with amount_column (the
    sheet-1 column: F per mg tissue, G per 10^6 cells, H per uL plasma; its sample amount in row 4 and
    any note below the standards are read back) and is_text_pos and is_text_neg (one file holding both
    polarities may be named for both; it is split by the adducts' charge). quant_format says which
    was read. internal_standard_rt_tolerance is 0.5 min unless given or carried by the workset.

    The result says what blocks a contract (blockers), what is still to be asked (questions), the
    salt beside the adducts the negative standards and sheet 3 use (salt_evidence), the classes each
    polarity can only leave NOT QUANTIFIED (expected_resolution), and the sample table proposed for
    both polarities (paired_sample_table), which the person must confirm. merge_selection_warnings
    says where sheet 3 contradicts the merge's positive/negative reconciliation: it selects BMP or
    EtherPE in positive mode, or does not select BMP [M-H]- or EtherPE [M-H]-. While it has any,
    the question merge_selection_accepted stays open: the person changes sheet 3, saves it and you
    check again (the workbook is never edited here), or keeps it as it is, and you pass
    merge_selection_accepted=true, which the contract records. After the contract the workbook
    cannot change without a new contract and new runs of both polarities. check_digest binds what
    was read; pass it to msdial_lipidomics_write_contract. workset_id fills unanswered inputs from a
    laboratory lipidomics workset and warns when one of its files has changed.

    raw_location is the person's answer to where MS-DIAL reads the raw data: in_place (pos_path and
    neg_path are the data as acquired) or copy (a copy made for this analysis). Ask it with the
    sentence the question carries: MS-DIAL writes .dcl, .pai2 and tag files beside the raw files it
    reads, the one-file diagnostic included, and no output setting prevents it. A copy is made only on
    their word, before the contract, and pos_path and neg_path then name the copy.
    """
    body: dict[str, Any] = {
        "pos_path": pos_path, "neg_path": neg_path, "lbm_path": lbm_path, "solvent_type": solvent_type,
        "retention_time_tolerance": retention_time_tolerance, "is_text_pos": is_text_pos,
        "is_text_neg": is_text_neg, "quant_table_path": quant_table_path, "amount_column": amount_column,
        "sample_metadata_path": sample_metadata_path,
        "internal_standard_rt_tolerance": internal_standard_rt_tolerance, "analysis_root": analysis_root,
        "analysis_purpose": analysis_purpose, "console_path": console_path, "raw_location": raw_location,
        "number_of_threads": number_of_threads, "workset_id": workset_id,
        "merge_selection_accepted": merge_selection_accepted is True,
    }
    return _request_json("POST", "/api/lipidomics/check", host=host, port=port, body=body, timeout=600)


@_mcp_tool()
@_structured_validation_errors
def msdial_lipidomics_write_contract(
    pos_path: str,
    neg_path: str,
    lbm_path: str,
    solvent_type: str,
    retention_time_tolerance: float,
    quant_table_path: str,
    analysis_root: str,
    analysis_purpose: str,
    console_path: str,
    raw_location: str,
    check_digest: str,
    is_text_pos: str = "",
    is_text_neg: str = "",
    amount_column: str = "",
    sample_table_confirmed: StrictFlag = False,
    sample_table: list[dict[str, Any]] | None = None,
    confirmed_by: str = "",
    sample_metadata_path: str = "",
    internal_standard_rt_tolerance: float | None = None,
    number_of_threads: int | None = None,
    replace_existing: StrictFlag = False,
    confirmed: StrictFlag = False,
    workset_id: str = "",
    merge_selection_accepted: StrictFlag = False,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
) -> dict[str, Any]:
    """Write the laboratory lipidomics contract under <analysis_root>/inputs, after confirmation.

    The inputs are checked again and must be what check_digest bound: a file changed since the
    person saw the check refuses the write. Give the inputs as the check was given them: a format-1
    quant_table_path alone, or quant_utility_table.xlsx with is_text_pos, is_text_neg and amount_column. A check filled from a workset binds the workset's
    answers too (filled_from_workset): pass the same workset_id here. sample_table_confirmed=true
    says the person confirmed paired_sample_table; sample_table carries their corrections by stem
    (file_type, class_id, analytical_order, batch_order, factor, included, acquisition_type), every
    sample listed. confirmed_by names who confirmed it. raw_location is the answer the check asked
    for (in_place or copy); the preview shows it with the raw folders MS-DIAL will read and write
    beside. confirmed=false (the default) previews the files; with confirmed=true it writes the
    contract, the internal-standard libraries in the layout MS-DIAL reads, standards_template.tsv,
    quant_rules.tsv and the record. merge_selection_accepted is the answer the check asked for when
    sheet 3 contradicts the merge's reconciliation and the person keeps it; the contract records it.

    When a contract already exists there, even the preview is refused until replace_existing=true,
    and the refusal shows existing_contract: when it was written, the diagnostics, runs, normalizes
    and merges recorded under it, and that replacing it leaves them unusable. Show it to the person,
    and preview with replace_existing=true only if they want it replaced; the old one is kept under
    a dated name.

    Then plan each polarity with msdial_guided_analysis_plan(input_path=<its raw folder>, answers=
    {"lab_lipidomics_contract_path": ..., "ion_mode": ...}). The contract fixes the salt, the LBM2,
    the RT tolerances, the internal-standard library, the sample table, the output and export
    folder, the Console, the parameter template and the LBM query list, and states the method (12
    anchors, the 1.5 min local window, annotation candidates, QA) and the merge's (Sample and QC
    columns; the positive/negative reconciliation of BMP and PE P-, on, within 0.1 min).
    """
    body: dict[str, Any] = {
        "pos_path": pos_path, "neg_path": neg_path, "lbm_path": lbm_path, "solvent_type": solvent_type,
        "retention_time_tolerance": retention_time_tolerance, "is_text_pos": is_text_pos,
        "is_text_neg": is_text_neg, "quant_table_path": quant_table_path, "amount_column": amount_column,
        "sample_metadata_path": sample_metadata_path,
        "internal_standard_rt_tolerance": internal_standard_rt_tolerance, "analysis_root": analysis_root,
        "analysis_purpose": analysis_purpose, "console_path": console_path, "raw_location": raw_location,
        "number_of_threads": number_of_threads, "check_digest": check_digest,
        "sample_table_confirmed": sample_table_confirmed is True, "sample_table": sample_table or [],
        "confirmed_by": confirmed_by, "replace_existing": replace_existing is True, "workset_id": workset_id,
        "merge_selection_accepted": merge_selection_accepted is True,
        # The gate is here and again in the backend: only a literal true writes.
        "confirmed": confirmed is True,
    }
    return _request_json("POST", "/api/lipidomics/write-contract", host=host, port=port, body=body, timeout=600)


@_mcp_tool()
@_structured_validation_errors
def msdial_lipidomics_check_quant_input(
    quant_table_path: str,
    amount_column: str = "",
    is_text_pos: str = "",
    is_text_neg: str = "",
    solvent_type: str = "",
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
) -> dict[str, Any]:
    """Check a laboratory lipidomics quantification input on its own; read-only, no raw data needed.

    Use it while a person prepares the input, before any analysis: it reads format 1
    (docs/lab-lipidomics-quant-input.md; a workbook with Settings, Standards, Class standards and
    Selection, or a folder of the same tables as .tsv or .csv) from its path alone, and the earlier
    quant_utility_table.xlsx with amount_column, is_text_pos and is_text_neg. blockers name each
    problem by table, row and column, in words to read to the person as they are: never edit their
    file, and never guess a value for them (a retention time, an amount, an adduct). warnings do not
    stop anything; notes list what was read differently from how it was written (class spellings
    converted, m/z computed from the formula, columns and sheets not read). tables shows what was read:
    each standard with its amount per sample unit and its peaks, the class standards, the classes
    selected per polarity. expected_resolution lists the classes each polarity can only leave NOT
    QUANTIFIED. With solvent_type, salt_evidence sets the salt beside the negative adducts. ready is
    true when nothing blocks.
    """
    body = {
        "quant_table_path": quant_table_path, "amount_column": amount_column, "is_text_pos": is_text_pos,
        "is_text_neg": is_text_neg, "solvent_type": solvent_type,
    }
    return _request_json("POST", "/api/lipidomics/check-quant-input", host=host, port=port, body=body, timeout=120)


@_mcp_tool()
@_structured_validation_errors
def msdial_lipidomics_quant_input_template(
    output_path: str,
    layout: str = "xlsx",
    prefill: str = "lab-defaults",
    salt: str = "",
    from_quant_table_path: str = "",
    amount_column: str = "",
    is_text_pos: str = "",
    is_text_neg: str = "",
    confirmed: StrictFlag = False,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
) -> dict[str, Any]:
    """Write a new laboratory lipidomics quantification input in format 1; previews unless confirmed.

    For a person who has none yet: output_path is the new .xlsx (layout='xlsx', the default) or a new
    or empty folder (layout='tsv'); it never overwrites. The template has Instructions and Class
    names sheets beside the four tables. prefill='lab-defaults' fills Class standards and Selection
    with the laboratory's EquiSPLASH defaults and Standards with its standards' names, classes,
    formulas and adducts, leaving every spiked amount and retention time for the person to fill in
    (the m/z is computed from the formula); prefill='none' writes the Settings rows and the other
    tables' headers only. salt='HCOONH4' (ammonium formate) turns the negative-mode acetate adducts into
    formate adducts, in Standards and Selection. Ask the person their salt and their standard mix first.

    To convert the earlier form instead, give from_quant_table_path (quant_utility_table.xlsx),
    amount_column, is_text_pos and is_text_neg: the same content is written in format 1. Read the
    preview's warnings to the person before confirming: a converted sample amount that differs from
    sheet 1's row 4 (its per-10^6-cells column multiplies by row 4) is theirs to settle.

    confirmed=false (the default) shows what would be written; show it to the person, and call again
    with confirmed=true to write. The written input is then checked: for a template, its blockers are
    the cells still to fill in. Tell the person which, by sheet, and check it again with
    msdial_lipidomics_check_quant_input once they have saved it.
    """
    body = {
        "output_path": output_path, "layout": layout, "prefill": prefill, "salt": salt,
        "from_quant_table_path": from_quant_table_path, "amount_column": amount_column,
        "is_text_pos": is_text_pos, "is_text_neg": is_text_neg,
        # The gate is here and again in the backend: only a literal true writes.
        "confirmed": confirmed is True,
    }
    return _request_json("POST", "/api/lipidomics/quant-input-template", host=host, port=port, body=body, timeout=120)


@_mcp_tool()
@_structured_validation_errors
def msdial_lipidomics_resolve_standards(
    contract_path: str,
    pos_job_id: str = "",
    neg_job_id: str = "",
    read_output_folders: StrictFlag = False,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
) -> dict[str, Any]:
    """Find each internal standard in a production run of the contract; read-only.

    Every candidate sits at the m/z of the adduct the internal-standard library names, so a spot of
    another adduct never competes. Tier A: the LBM library annotated it (within the annotation RT
    tolerance, or the internal-standard tolerance where that is wider); B: its text-library row
    annotated it as a reference match; C: its row matched but
    another annotation won, or matched only below the score cutoff; D: any spot in the window. B, C
    and D lie within the internal-standard RT tolerance. The first tier with a member decides; in A a
    spot inside the internal-standard tolerance comes first; then the most intense spot over the
    sample and QC files. C and D need the person's acceptance, and so does an A spot outside the
    internal-standard tolerance chosen while another spot lies inside it (needs_confirmation).

    Read each standard's tier, alignment ID, m/z and RT error, and zero-height files to the person,
    with the classes that would be NOT QUANTIFIED, and its valid_alternatives: the other listed
    candidates with a height in every sample and QC, any of which the person may take instead
    (msdial_lipidomics_normalize accept_spot). Pass the polarity's resolution_digest to
    msdial_lipidomics_normalize. A run must have completed; one whose log says automatic RT
    correction failed is reported, and running it again uncorrected is the person's decision.
    read_output_folders=true reads a polarity given no job id from its output folder, refusing when
    the folder holds more than one run's exports.
    """
    return _request_json(
        "POST",
        "/api/lipidomics/resolve",
        host=host,
        port=port,
        body={"contract_path": contract_path, "pos_job_id": pos_job_id, "neg_job_id": neg_job_id,
              "read_output_folders": read_output_folders is True},
        timeout=300,
    )


@_mcp_tool()
@_structured_validation_errors
def msdial_lipidomics_normalize(
    contract_path: str,
    job_id: str,
    resolution_digest: str,
    accept_searched: list[str] | None = None,
    accept_unresolved: list[str] | None = None,
    accept_spot: dict[str, int] | None = None,
    confirmed: StrictFlag = False,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
) -> dict[str, Any]:
    """Normalize one polarity's run with MSDIALCUI normalize, only after explicit confirmation.

    job_id is the polarity's production run. The resolution is computed again and must carry
    resolution_digest. accept_searched lists the standards awaiting acceptance (needs_confirmation)
    that the person accepts (a text candidate or search spot is then named as the standard in
    MS-DIAL's exports); accept_spot maps a standard to another of its listed candidates the person
    takes instead ({"LPE 18:1(d7)": 11}), for any standard, an invalid or contested one included:
    the spot must be one the resolver listed for it, with a height in every sample and QC, and a
    tier C or D spot is named as the standard; accept_unresolved lists the standards they accept
    leaving unresolved (not found, invalid, or a search they declined), whose classes are then NOT
    QUANTIFIED. A standard takes one of the three decisions. confirmed=false previews the standards
    table, the exact command, why each flag is there, and a warning when the Console is not the build
    the contract recorded; confirmed=true writes standards_{pos,neg}.tsv and
    is_resolution_{pos,neg}.tsv into <analysis_root>/quant and starts the Console as a job: poll it
    with msdial_interactive_job. The job checks normalize's own report against the table and
    recomputes every quantified cell from the Height matrix the same call wrote; a row that does not
    follow is set aside by the merge. The Console must offer normalize --peak-ids-only.
    confirmed=true also draws figure 04, the response of each standard the table uses across the
    non-Blank injections, into <analysis_root>/quant/qa_figures/04_internal_standards_<polarity>.svg
    (qa_figures in the result: the file and its title); a preview draws nothing.
    """
    return _request_json(
        "POST",
        "/api/lipidomics/normalize",
        host=host,
        port=port,
        body={
            "contract_path": contract_path, "job_id": job_id, "resolution_digest": resolution_digest,
            "accept_searched": list(accept_searched or []), "accept_unresolved": list(accept_unresolved or []),
            "accept_spot": dict(accept_spot or {}),
            "confirmed": confirmed is True,
        },
        timeout=300,
    )


@_mcp_tool()
@_structured_validation_errors
def msdial_lipidomics_merge(
    contract_path: str,
    output_name: str = "lipid_metabolome.csv",
    confirmed: StrictFlag = False,
    reconcile_polarities: StrictFlag | None = None,
    reconciliation_rt_tolerance: StrictNumber | None = None,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
) -> dict[str, Any]:
    """Merge the two normalized polarities into lipid_metabolome.csv, writing only once confirmed.

    Both polarities must have been normalized under this contract, and their matrices must be the
    ones normalize wrote. First the rows that are no lipid of the lipidome are set aside (not
    annotated, an internal standard, not reference matched, excluded by name, or a Comment that
    starts with a lower-case x, as metaboservice tested the cell: case-sensitive, untrimmed).
    Then the positive/negative reconciliation renames, and keeps or drops nothing: a negative PG row
    named as a positive BMP row with BMP -> PG, and a negative PE O- row named as a positive PE P- row
    with P-x:y -> O-x:(y+1), each within reconciliation_rt_tolerance minutes (0.1), becomes BMP or the
    PE P- name, its Comment saying so. Then sheet 3's selected class and adduct pairs are kept; a
    selected row without a valid concentration goes to lipid_metabolome_not_quantified.csv.
    reconcile_polarities and reconciliation_rt_tolerance follow the contract unless given;
    reconcile_polarities=false turns the reconciliation off and is recorded as a deviation. Both,
    and confirmed, are JSON values: true or false, and a number of minutes. Text such as "false",
    or 0 and 1 for a flag, is refused, here as by the endpoint.

    The outputs are the laboratory program's (metaboservice): lipid_metabolome.csv (output_name),
    lipid_metabolome4stat.csv, lipid_metabolome4classsummary.csv, lipid_metabolome4summaryplot.csv
    (always these names, which metabolomics_service.R reads; over the Sample and QC columns, never a
    Blank) and the Summary_Dotplots, category_* and subclass_* folders the R script reads; ASCII,
    CRLF, comma separated and unquoted (text outside ASCII is written as UTF-8 and warned about,
    where metaboservice wrote '?').
    confirmed=false returns the counts, polarity_reconciliation (matched pairs, unmatched positive
    rows with the negative rows that nearly matched, ambiguous cases: several candidates, or a renamed
    negative row whose own name positive mode also annotates; lost claims, settled together so that a
    positive row that loses one candidate takes its next; and positive rows of either class whose name
    names no negative row: not_converted, with any negative row of their very name) and warnings,
    and nothing is written; confirmed=true writes them, the not-quantified file and
    merge-report.json into <analysis_root>/quant/lipidome, the folder to run the R script in. A file
    in the dotplot folders that no earlier merge there recorded refuses the write. confirmed=true then
    draws the batch's QA figures into <analysis_root>/quant/qa_figures (both runs side by side, each
    polarity's internal standards, the lipid class totals) with a self-contained qa_report.html;
    qa_figures in the result names the folder, the page and each figure. Show those paths; do not
    write plotting code for these figures.
    """
    body: dict[str, Any] = {"contract_path": contract_path, "output_name": output_name, "confirmed": confirmed is True}
    if reconcile_polarities is not None:
        # A JSON true or false (StrictFlag); the backend refuses anything else again.
        body["reconcile_polarities"] = reconcile_polarities
    if reconciliation_rt_tolerance is not None:
        body["reconciliation_rt_tolerance"] = reconciliation_rt_tolerance
    return _request_json(
        "POST",
        "/api/lipidomics/merge",
        host=host,
        port=port,
        body=body,
        timeout=300,
    )


@_mcp_tool()
@_structured_validation_errors
def msdial_lcms_metabolomics_check_inputs(
    pos_path: str = "",
    neg_path: str = "",
    annotation: dict[str, Any] | None = None,
    solvent_type: str = "",
    is_text_pos: str = "",
    is_text_neg: str = "",
    normalizing_standard_pos: str = "",
    normalizing_standard_neg: str = "",
    internal_standard_rt_tolerance: float | None = None,
    sample_metadata_path: str = "",
    analysis_root: str = "",
    analysis_purpose: str = "",
    console_path: str = "",
    raw_location: str = "",
    number_of_threads: int | None = None,
    duplicate_rule: str = "",
    inchikey_match: str = "",
    sample_pairs: list[dict[str, Any]] | None = None,
    acquisition_type_pos: str = "",
    acquisition_type_neg: str = "",
    acquisition_type_mixed_pos: str = "",
    acquisition_type_mixed_neg: str = "",
    alignment_rt_tolerance: float | None = None,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
) -> dict[str, Any]:
    """Check a laboratory LC-MS metabolomics batch's inputs; read-only: it writes nothing and runs no analysis.

    For hydrophilic metabolomics (HILIC, or a polar-retaining reversed phase such as HSS T3), one polarity
    or both: give pos_path, neg_path or both. Call it first with only the raw folders: it lists what is
    there (raw files, MS-DIAL intermediates already beside them, candidate text libraries, MSP and LBM2
    files beside the data, which are listed and never proposed) and every question still open. Then ask
    the person every open question in one message and call it again with the answers.

    annotation is an ordered list of libraries, highest priority first, each with its own retention-time
    use and thresholds. Either a preset with its files, {"preset": "lab_rt_tiers", "libraries":
    {"in_house": ..., "predicted_rt": ..., "no_rt": ...}}, or the list itself, {"libraries": [{"kind":
    "msp", "path": ..., "thresholds": "standard", "retention_time": "use", "rt_tolerance": 0.5, "label":
    "...", "library_kind": "acquired"}, ...]}. A path is one file for every polarity or {"Positive": ...,
    "Negative": ...}; a preset slot may also be {"path": ..., "library_kind": "predicted"}. library_kind says
    whether an MSP's spectra were acquired (the default) or computed in silico (predicted); MS-DIAL then
    publishes a predicted library's matches as in-silico evidence. Ask it of every library whose spectra the
    person has not described. Any other key is refused, not ignored. A library searched with RT is read for
    its records' retention times: none refuses it, some missing is a warning. Presets:
    single_msp (slot msp: one MSP, no RT); campaign (slots lbm, msp, optional in_silico: the LBM2, the MSP
    strictly and mildly, an in-silico MSP at in_silico with suggestions off, all without RT); lab_rt_tiers
    (in_house at RT 0.5 min, predicted_rt at RT 2.0 min, no_rt without RT). Thresholds: standard (dot
    products 0.6/0.6/0.8, 3 matched peaks), strict and mild (the repository campaign's MSP tiers), in_silico
    (its in-silico tier: 0.05 Da, dot products 0.5/0.5/0.5, 3 matched peaks). The internal-standard text row
    is searched at priority 1, below every library.

    solvent_type is the salt or acid in the mobile phase (formic acid reads as HCOONH4); it sets the
    negative adduct the merge prefers besides [M-H]-. is_text_pos/is_text_neg are MS-DIAL text libraries
    of the internal standards (Name, MZ, RT, Adduct, Ontology); one file may hold both polarities.
    normalizing_standard_pos/neg name the one standard per polarity every feature is divided by.
    raw_location is in_place or copy, asked with the sentence the question carries: MS-DIAL writes .dcl,
    .pai2 and tag files beside the raw files it reads, and no output setting prevents it.

    duplicate_rule and inchikey_match are asked before anything runs: which row of one compound the merge
    keeps (evidence, recommended: the more reliable library match, your own RT and MS/MS before MS/MS alone,
    then the library's priority, the preferred adduct and the intensity; intensity: the preferred adduct,
    then the intensity; keep_all), and what one compound is (first_block of the InChIKey, or
    first_two_blocks, which keeps stereoisomers apart).

    Two polarities pair by file name (S1_Pos with S1_Neg) where they can; otherwise by the words that set
    each polarity's files apart (A1 in 20230125_SWATH_A1_C_CE20_d1 and 20230208_SWATH_A1_A_CE20_d2), which
    paired_sample_table shows with how it paired (pairing, paired_by) for the person to confirm. When that
    fails or is wrong, give sample_pairs: [{"sample": ..., "positive_file": ..., "negative_file": ...}].
    Where the file names give no Sample pair a class both polarities agree on (case aside) and the shared
    words are letter+number replicates (A1 to D4), each Sample pair's class is proposed from the letters (A),
    and pairing_warnings says so. Where even one pair agrees, every pair keeps its names' class and each pair
    whose classes differ is a warning; letters naming a blank, QC or standard (Blank1, QC2, Std3) make no group.

    Each raw file's header is read with the configured raw-metadata extractor, as the repository preflight
    reads it but with limits of the check's own: every file up to 200 per polarity, past that the first and
    the last; at most 30 s per file (more for a large Waters or ion-mobility folder) and 240 s for the whole
    check, so it returns within this tool's time limit: files go to the extractor in chunks that take at most
    half that time. A file not read in time is asked about, and checking again reads it first, on its own,
    so one that hangs is then kept as a failed read (reads, failed ones included, are kept in the backend
    process). raw_headers shows per
    polarity the methods, isolation targets, MS2 collision energies, instruments, acquisition types and
    start times, and the extractor build by its hashes. Only a DDA or SWATH verdict of a file's own header
    (DIA with isolation windows is SWATH) settles its type. acquisition_type_pos / acquisition_type_neg (DDA,
    SWATH or AIF) is asked for every other file: no extractor, a header not read or giving no type, an AIF
    verdict (DIA without isolation; the campaign runs single-energy AIF as SWATH), or a file between the
    first and the last, whose type those two only suggest. AIF of more than one MS2 collision energy over a
    polarity's AIF files (one file with several, or files with different ones) needs a Console with
    MsdialWorkbench#825, and that Console stops on AIF that records none; either is a blocker.
    Files whose own headers give different types ask acquisition_type_mixed_pos / _neg (as_read); a header
    recording the other polarity, or both, is a blocker. The analytical order follows the acquisition start
    times when every file of every polarity records one. alignment_rt_tolerance (minutes, optional) replaces
    the template's 0.1 min for both polarities: capillary electrophoresis migration times usually need more,
    and the person decides it.

    The result holds the blockers, the questions, the libraries as they will be searched (annotation), the
    salt with its preferred adducts, the normalizing standards, and the sample table proposed
    (paired_sample_table), which the person must confirm. A pair whose two files are of different types is
    proposed with no type (acquisition_type_conflicts names both, acquisition_type_required the rows): the
    person states it in write_contract's sample_table. check_digest binds what was read; pass it to
    msdial_lcms_metabolomics_write_contract.
    """
    body: dict[str, Any] = {
        "pos_path": pos_path, "neg_path": neg_path, "annotation": annotation or {}, "solvent_type": solvent_type,
        "is_text_pos": is_text_pos, "is_text_neg": is_text_neg,
        "normalizing_standard_pos": normalizing_standard_pos, "normalizing_standard_neg": normalizing_standard_neg,
        "internal_standard_rt_tolerance": internal_standard_rt_tolerance, "sample_metadata_path": sample_metadata_path,
        "analysis_root": analysis_root, "analysis_purpose": analysis_purpose, "console_path": console_path,
        "raw_location": raw_location, "number_of_threads": number_of_threads,
        "duplicate_rule": duplicate_rule, "inchikey_match": inchikey_match, "sample_pairs": sample_pairs or [],
        "acquisition_type_pos": acquisition_type_pos, "acquisition_type_neg": acquisition_type_neg,
        "acquisition_type_mixed_pos": acquisition_type_mixed_pos, "acquisition_type_mixed_neg": acquisition_type_mixed_neg,
        "alignment_rt_tolerance": alignment_rt_tolerance,
    }
    return _request_json("POST", "/api/lcms-metabolomics/check", host=host, port=port, body=body, timeout=600)


@_mcp_tool()
@_structured_validation_errors
def msdial_lcms_metabolomics_write_contract(
    annotation: dict[str, Any],
    solvent_type: str,
    analysis_root: str,
    analysis_purpose: str,
    console_path: str,
    raw_location: str,
    check_digest: str,
    pos_path: str = "",
    neg_path: str = "",
    is_text_pos: str = "",
    is_text_neg: str = "",
    normalizing_standard_pos: str = "",
    normalizing_standard_neg: str = "",
    sample_table_confirmed: StrictFlag = False,
    sample_table: list[dict[str, Any]] | None = None,
    confirmed_by: str = "",
    sample_metadata_path: str = "",
    internal_standard_rt_tolerance: float | None = None,
    number_of_threads: int | None = None,
    replace_existing: StrictFlag = False,
    confirmed: StrictFlag = False,
    duplicate_rule: str = "",
    inchikey_match: str = "",
    sample_pairs: list[dict[str, Any]] | None = None,
    acquisition_type_pos: str = "",
    acquisition_type_neg: str = "",
    acquisition_type_mixed_pos: str = "",
    acquisition_type_mixed_neg: str = "",
    alignment_rt_tolerance: float | None = None,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
) -> dict[str, Any]:
    """Write the laboratory LC-MS metabolomics contract under <analysis_root>/inputs, after confirmation.

    The inputs are checked again and must be what check_digest bound. sample_table_confirmed=true says the
    person confirmed paired_sample_table; sample_table carries their corrections by stem (file_type,
    class_id, analytical_order, batch_order, factor, included, acquisition_type), every sample listed.
    confirmed=false (the default) previews; confirmed=true writes the contract, the internal-standard
    libraries in the layout MS-DIAL reads, and the record. An existing contract there refuses even the
    preview until replace_existing=true; show its existing_contract to the person first.

    Then plan each polarity with msdial_guided_analysis_plan(input_path=<its raw folder>, answers=
    {"lab_lcms_metabolomics_contract_path": ..., "ion_mode": ...}). The contract fixes the libraries with
    their RT settings and thresholds, the salt, the internal-standard library, the sample table, the
    output and export folder, the Console and the parameter template, and states the method (peak-height
    diagnostic, TimeBasedLinearWeightedMovingAverage, automatic RT correction with 12 anchors and the
    1.5 min local window, annotation candidates, QA). acquisition_type_pos / acquisition_type_neg,
    acquisition_type_mixed_pos / _neg and alignment_rt_tolerance are the check's answers, passed again. Every
    included row needs an acquisition type: a row proposed without one (acquisition_type_required) is refused
    until sample_table gives it as the person states it, and a table sent back as proposed carries none. The
    contract records the raw headers the acquisition types and the order were proposed from, and fixes the
    alignment RT tolerance for both polarities: the person's, else the template's. The AIF collision-energy
    guards are judged again over the rows the table includes, so a file left out (included false) no longer
    counts; the preview and the result give this call's own check warnings (warnings, a name that appeared
    beside the raw data during its reads included, the check's AIF warnings over every file replaced by the
    table's) and the table's AIF warnings (acquisition_warnings), which the contract records
    (raw_headers.aif_warnings). The contract also records every name a check with this check_digest saw appear
    during its reads in this backend process (appeared_during_read), a preview's included.
    """
    body: dict[str, Any] = {
        "pos_path": pos_path, "neg_path": neg_path, "annotation": annotation or {}, "solvent_type": solvent_type,
        "is_text_pos": is_text_pos, "is_text_neg": is_text_neg,
        "normalizing_standard_pos": normalizing_standard_pos, "normalizing_standard_neg": normalizing_standard_neg,
        "internal_standard_rt_tolerance": internal_standard_rt_tolerance, "sample_metadata_path": sample_metadata_path,
        "analysis_root": analysis_root, "analysis_purpose": analysis_purpose, "console_path": console_path,
        "raw_location": raw_location, "number_of_threads": number_of_threads, "check_digest": check_digest,
        "sample_table_confirmed": sample_table_confirmed is True, "sample_table": sample_table or [],
        "confirmed_by": confirmed_by, "replace_existing": replace_existing is True,
        "duplicate_rule": duplicate_rule, "inchikey_match": inchikey_match, "sample_pairs": sample_pairs or [],
        "acquisition_type_pos": acquisition_type_pos, "acquisition_type_neg": acquisition_type_neg,
        "acquisition_type_mixed_pos": acquisition_type_mixed_pos, "acquisition_type_mixed_neg": acquisition_type_mixed_neg,
        "alignment_rt_tolerance": alignment_rt_tolerance,
        # The gate is here and again in the backend: only a literal true writes.
        "confirmed": confirmed is True,
    }
    return _request_json("POST", "/api/lcms-metabolomics/write-contract", host=host, port=port, body=body, timeout=600)


@_mcp_tool()
@_structured_validation_errors
def msdial_lcms_metabolomics_resolve_standards(
    contract_path: str,
    pos_job_id: str = "",
    neg_job_id: str = "",
    read_output_folders: StrictFlag = False,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
) -> dict[str, Any]:
    """Find each internal standard in a production run of the metabolomics contract; read-only.

    Every candidate sits at the m/z of the adduct the internal-standard library names, within the
    internal-standard RT tolerance. Tier A: one of the contract's libraries annotated it by its name; B:
    its own text row annotated it as a reference match; C: its row matched but another annotation won; D:
    any spot there. C and D need the person's acceptance. Only the normalizing standard must be found:
    read it to the person first (summary.normalizing_standard: tier, alignment ID, MS-DIAL's name, m/z and
    RT error, files without a height, gap_filled_files where MS-DIAL did not detect it, its CVs,
    valid_alternatives), then the others with their CV over the QC injections, and every warning (a
    library that left no candidate, a missing peak-ID matrix). Pass the polarity's resolution_digest to
    msdial_lcms_metabolomics_normalize.
    """
    return _request_json(
        "POST", "/api/lcms-metabolomics/resolve", host=host, port=port,
        body={"contract_path": contract_path, "pos_job_id": pos_job_id, "neg_job_id": neg_job_id,
              "read_output_folders": read_output_folders is True},
        timeout=300,
    )


@_mcp_tool()
@_structured_validation_errors
def msdial_lcms_metabolomics_normalize(
    contract_path: str,
    job_id: str,
    resolution_digest: str,
    accept_searched: list[str] | None = None,
    accept_spot: dict[str, int] | None = None,
    accept_gap_filled: StrictFlag = False,
    confirmed: StrictFlag = False,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
) -> dict[str, Any]:
    """Normalize one polarity's run by its internal standard, writing only after explicit confirmation.

    normalized = height / the normalizing standard's height in that injection x the standard's mean height
    over the Sample and QC injections, x the injection's dilution factor. It is computed here from the
    run's Height export and starts no Console: MS-DIAL's own internal-standard normalization averages over
    every file, Blank included. A Sample or QC without the standard refuses, and so does one in which MS-DIAL
    did not detect it (the run's peak-ID matrix says -1, the height is a gap fill) unless the person accepts
    those heights (accept_gap_filled=true). A Blank or Standard injection without the standard, with it
    undetected, or below 10% of the lowest Sample or QC height keeps its raw height, and the plan says which
    and why (raw_height_reasons); multipliers gives each injection's factor. accept_searched (the normalizing
    standard's name) accepts a tier C or D spot; accept_spot ({name: alignment ID}) takes another listed spot.
    The plan's warnings say, for every other standard's spot, what the merge will do with it: drop it as
    an internal standard (tiers A and B, or annotated by the internal-standard text row), drop it as
    unannotated or not reference matched, or keep it as its own row.
    confirmed=false previews the standard, its mean and the injections; confirmed=true writes
    <analysis_root>/quant/NormalizedHeight_<Pos|Neg>.txt in MS-DIAL's export layout (the per-class Average
    and Stdev columns left empty), a copy of the Height export, is_resolution_<pos|neg>.tsv and the record,
    checks every written cell against the formula, and draws figure 04 (every internal standard's response)
    into <analysis_root>/quant/qa_figures.
    """
    return _request_json(
        "POST", "/api/lcms-metabolomics/normalize", host=host, port=port,
        body={"contract_path": contract_path, "job_id": job_id, "resolution_digest": resolution_digest,
              "accept_searched": list(accept_searched or []), "accept_spot": dict(accept_spot or {}),
              "accept_gap_filled": accept_gap_filled is True, "confirmed": confirmed is True},
        timeout=300,
    )


@_mcp_tool()
@_structured_validation_errors
def msdial_lcms_metabolomics_merge(
    contract_path: str,
    reference_matched_only: StrictFlag | None = None,
    preferred_adducts_only: StrictFlag | None = None,
    duplicate_rule: str = "",
    inchikey_match: str = "",
    output_folder: str = "metabolome",
    confirmed: StrictFlag = False,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
) -> dict[str, Any]:
    """Merge the normalized polarities of the contract into one metabolome, writing only once confirmed.

    Every polarity the contract covers must have been normalized and checked. Dropped first: unannotated
    rows and every internal standard (the spots a library or a standard's own text row annotated as that
    standard, tiers A and B, and every row the internal-standard text row annotated). A spot only searched for
    a standard nobody confirmed (C, D) is kept as its own row, outside the InChIKey groups, and named in
    unconfirmed_standard_spots with any kept row it shares a first block with. possible_isomers lists the
    groups whose rows differ in stereo block or lie more than 0.5 min apart: read them to the person. The
    matrices are the exports the run wrote, so curation in the GUI after the run does not reach them. Then
    the options:
    reference_matched_only (default true: only rows whose representative annotation is a reference match,
    what the GUI calls Ref. matched; an accepted in-silico (predicted-spectrum) match is never one, so its row
    is dropped as "in-silico matched" and counted in counts.in_silico_matched_removed, while an LBM2 match
    stays a reference match) and preferred_adducts_only (default false: only [M+H]+, [M-H]- and the
    salt's negative adduct, [M+HCOO]- for formate or formic acid, [M+CH3COO]- for acetate). Rows of one
    compound (inchikey_match: the InChIKey's first block, or its first two blocks) are one, within and across
    polarities, and duplicate_rule says which row is kept: evidence (RT and MS/MS matched, then MS/MS alone,
    then RT alone, then an in-silico MS/MS match, then a precursor-only suggestion; then the library's
    priority, the preferred adduct and the intensity), intensity (the preferred adduct,
    then MS/MS matched, then the larger mean normalized height over Sample and QC, then the library's
    priority), or keep_all (every row kept, the duplicates counted). Both follow the contract's answers
    unless given; a different one is applied and reported in deviations_from_contract. A row without an
    InChIKey is kept as its own. The two flags are JSON true or false; absent follows the contract. The
    polarities' samples are paired by the contract's sample table, whatever the file names.

    confirmed=false returns the counts and writes nothing; confirmed=true writes metabolome.csv (quoted CSV:
    polarity, alignment ID, InChIKey first block, library, reference matched, in-silico matched, preferred
    adduct, MS-DIAL's
    metadata, the normalized sample columns), metabolome_samples.csv, metabolome_removed.tsv (every removed
    row with its reason and, for a duplicate, the row kept) and merge-report.json into
    <analysis_root>/quant/<output_folder>. Merges with other options can sit side by side under other
    output_folder names.
    """
    body: dict[str, Any] = {"contract_path": contract_path, "output_folder": output_folder, "confirmed": confirmed is True}
    if reference_matched_only is not None:
        body["reference_matched_only"] = reference_matched_only
    if preferred_adducts_only is not None:
        body["preferred_adducts_only"] = preferred_adducts_only
    # Empty follows the contract's answer; another is applied and said as a deviation.
    if duplicate_rule:
        body["duplicate_rule"] = duplicate_rule
    if inchikey_match:
        body["inchikey_match"] = inchikey_match
    return _request_json("POST", "/api/lcms-metabolomics/merge", host=host, port=port, body=body, timeout=300)


@_mcp_tool()
@_structured_validation_errors
def msdial_download_official_library(
    catalog_id: str,
    confirmed: bool = False,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
) -> dict[str, Any]:
    """Download a versioned official library only after explicit user confirmation."""
    config = _request_json("GET", "/api/config", host=host, port=port, timeout=10)
    item = next(
        (entry for entry in config.get("library_catalog", []) if entry.get("id") == catalog_id),
        None,
    )
    if item is None:
        raise RuntimeError(f"Unknown official library catalog id: {catalog_id}")
    if item.get("downloaded"):
        return {"started": False, "already_downloaded": True, "library": item}
    if not confirmed:
        return {
            "started": False,
            "confirmation_required": True,
            "library": item,
            "message": "This downloads a large Zenodo file. Ask the user, then call again with confirmed=true.",
        }
    return _request_json(
        "POST",
        "/api/libraries/download",
        host=host,
        port=port,
        body={"catalog_id": catalog_id},
        timeout=30,
    )


@_mcp_tool()
@_structured_validation_errors
def msdial_prepare_guided_analysis(
    input_path: str,
    answers: dict[str, Any],
    workset_id: str = "",
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
) -> dict[str, Any]:
    """Validate a complete guided plan and write reproducible workflow files without running MS-DIAL."""
    return _request_json(
        "POST",
        "/api/agent/prepare",
        host=host,
        port=port,
        body={"input_path": input_path, "answers": answers, "workset_id": workset_id},
        timeout=120,
    )


@_mcp_tool()
@_structured_validation_errors
def msdial_start_guided_analysis(
    input_path: str,
    answers: dict[str, Any],
    workset_id: str = "",
    confirmed: bool = False,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    campaign_authorization_path: str = "",
    timeout_seconds: float = 0,
    idle_timeout_seconds: float = 0,
) -> dict[str, Any]:
    """Start MS-DIAL only when the complete guided plan has been explicitly confirmed.

    A campaign approval covering boundary 4 for the repository unit the plan names stands in for
    confirmed=true; the backend checks it and records it in the unit manifest before the run starts.

    timeout_seconds stops the Console when it runs longer than that, and idle_timeout_seconds when
    neither its output nor its log grows for that long; the job then fails with exit code -3. Both are 0,
    no limit, unless given; a limit past ten years is refused. A repository unit runs one Console at a
    time: a second start for the same unit is refused with reason unit_busy and the live job's id.
    """
    return _request_json(
        "POST",
        "/api/agent/run",
        host=host,
        port=port,
        body={
            "input_path": input_path,
            "answers": answers,
            "workset_id": workset_id,
            "confirmed": confirmed,
            "campaign_authorization_path": campaign_authorization_path,
            "timeout_seconds": timeout_seconds,
            "idle_timeout_seconds": idle_timeout_seconds,
        },
        timeout=120,
    )


@_mcp_tool()
@_structured_validation_errors
def msdial_start_peak_count_diagnostic(
    input_path: str,
    answers: dict[str, Any],
    representative_file: str = "",
    workset_id: str = "",
    confirmed: bool = False,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    campaign_authorization_path: str = "",
    timeout_seconds: float = 0,
    idle_timeout_seconds: float = 0,
) -> dict[str, Any]:
    """Run the zero-threshold single-file diagnostic after explicit confirmation.

    The diagnostic starts the Console, so a campaign approval must cover boundary 4 to stand in for
    confirmed=true. The diagnostic records itself in its own directory, which is what lets
    msdial_estimate_peak_height find it by manifest_path later. timeout_seconds and
    idle_timeout_seconds limit the Console as they do for msdial_start_guided_analysis; 0 is no limit.
    An LC-MS diagnostic loads no annotation library (no MSP, LBM or text library): only its peaks and
    their heights are read, annotation changes neither, and every peak-spotting setting is the production
    method's. Its .mdpeak's Adduct, Isotope and MS1 isotopes columns are not the production run's. Its
    provenance records annotation "skipped_for_peak_count".
    """
    return _request_json(
        "POST",
        "/api/agent/tuning/run",
        host=host,
        port=port,
        body={
            "input_path": input_path,
            "answers": answers,
            "representative_file": representative_file,
            "workset_id": workset_id,
            "confirmed": confirmed,
            "campaign_authorization_path": campaign_authorization_path,
            "timeout_seconds": timeout_seconds,
            "idle_timeout_seconds": idle_timeout_seconds,
        },
        timeout=120,
    )


@_mcp_tool()
@_structured_validation_errors
def msdial_estimate_peak_height(
    job_id: str,
    target_peak_count: int = 0,
    target_peak_count_min: int = 3000,
    target_peak_count_max: int = 6000,
    threshold_step: int = 0,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    manifest_path: str = "",
) -> dict[str, Any]:
    """Estimate a stepped Minimum peak height from a completed zero-threshold diagnostic.

    The coarse step is ALWAYS the instrument family's (100 QTOF-type, 1,000 FT), read again from the
    diagnostic's representative file, and of its multiples the threshold is the HIGHEST whose estimated
    count is still at least target_peak_count_min: the lower end of the range. Only when no multiple of
    it lands in range does the search make the same choice in the fine step - 10 for QTOF-type, 100 for
    FT, an absolute floor - and the estimate then says step_fallback true, fallback_reason
    "no_coarse_step_in_range", threshold_step the step used and coarse_threshold_step the family step.
    Leave threshold_step at 0: a step passed, including a fallback's step echoed back, is recorded as
    requested_threshold_step with a warning and is never searched in the family step's place. When
    within_target_range is false, show the user the estimate's warnings.

    With manifest_path, a diagnostic the backend no longer holds is found in the unit's diagnostics
    directory by its job_id and its result file is read again, instead of running the Console again.
    """
    return _request_json(
        "POST",
        "/api/agent/tuning/estimate",
        host=host,
        port=port,
        body={
            "job_id": job_id,
            "manifest_path": manifest_path,
            "target_peak_count": target_peak_count,
            "target_peak_count_min": target_peak_count_min,
            "target_peak_count_max": target_peak_count_max,
            "threshold_step": threshold_step,
        },
        timeout=30,
    )


@_mcp_tool()
@_structured_validation_errors
def msdial_start_automatic_rt_anchor_preview(
    input_path: str,
    answers: dict[str, Any],
    workset_id: str = "",
    confirmed: bool = False,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    campaign_authorization_path: str = "",
    timeout_seconds: float = 0,
    idle_timeout_seconds: float = 0,
) -> dict[str, Any]:
    """Preview the automatic RT correction's anchors (MsdialWorkbench#845) after explicit confirmation.

    The preview runs the guided plan's production method with "Automatic RT correction preview only:
    True": the Console picks peaks on every file, chooses the anchors (by the answers'
    automatic_rt_correction_anchor_mode, Automatic unless set, and anchor library), writes its audit into
    a directory of its own and stops. Nothing is aligned, and nothing is written beside the raw data. The
    answers must enable execute_automatic_rt_correction in an LC-MS project; a refusal names what is
    missing. It starts the Console, so confirmed=false (the default) only returns the plan, and a campaign
    approval must cover boundary 4 to stand in for confirmed=true. Wait for the job with
    msdial_interactive_wait_for_completion, then read the anchors with msdial_automatic_rt_anchor_review.
    This tool is the only way to preview: automatic_rt_correction_preview_only is not an answer, and a guided
    plan or run given it is refused rather than run in full. The production output root must be an ASCII
    path, because the approved library is written there and the LC-MS Console reads method files as ASCII.
    """
    return _request_json(
        "POST",
        "/api/agent/automatic-rt/preview",
        host=host,
        port=port,
        body={
            "input_path": input_path,
            "answers": answers,
            "workset_id": workset_id,
            "confirmed": confirmed,
            "campaign_authorization_path": campaign_authorization_path,
            "timeout_seconds": timeout_seconds,
            "idle_timeout_seconds": idle_timeout_seconds,
        },
        timeout=120,
    )


@_mcp_tool()
@_structured_validation_errors
def msdial_automatic_rt_anchor_review(
    job_id: str = "",
    preview_directory: str = "",
    detail: bool = False,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
) -> dict[str, Any]:
    """Read a completed anchor preview's anchors for the person to accept or reject, one by one.

    Name the preview by job_id, or by preview_directory when the backend no longer holds the job. Each
    anchor comes once, under a key such as "Automatic-3" or "User-1", with its source (User from the
    anchor library, Automatic from the detected peaks), name, library RT, reference-file RT, m/z, observed
    m/z, peak height, detection note, status and outlier flag; a Hybrid preview also returns the library's
    False rows as the exclusions it applied. Show every anchor to the person: the decision to accept or
    reject each one is theirs, never the agent's. detail=true adds the per-file audit rows.

    Each anchor also carries flags, shown to the person before they decide (the author's decision 4): an
    automatic anchor rejected by the outlier test in every other file it was matched in, or used only in the
    reference file (likely noise or a baseline; approved, it can move the production run's reference file to
    another file); an anchor missing in the reference file or a Duplicate there; and an anchor within two MS1
    scans of another in the reference file, which the Console counts as one. The same sentences are among the
    warnings. The production reference is never pinned to the preview's.
    """
    review = _request_json(
        "POST",
        "/api/automatic-rt/review",
        host=host,
        port=port,
        body={"job_id": job_id, "run_directory": preview_directory},
        timeout=60,
    )
    if detail or not isinstance(review, dict) or "anchor_review" not in review:
        return review
    return {
        "preview_directory": review.get("run_directory", ""),
        "anchor_review": review.get("anchor_review"),
        "exclusions": review.get("exclusions", []),
        "reference": review.get("reference"),
        "model_counts": review.get("model_counts", {}),
        "method_audit": review.get("method_audit", {}),
        "warnings": review.get("warnings", []),
        "notes": review.get("notes", []),
    }


@_mcp_tool()
@_structured_validation_errors
def msdial_approve_automatic_rt_anchors(
    accepted: list[str],
    rejected: list[str],
    confirmed_by: str = "",
    job_id: str = "",
    preview_directory: str = "",
    output_root: str = "",
    confirmed: bool = False,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
) -> dict[str, Any]:
    """Write the production anchor library from a person's review of an anchor preview.

    accepted and rejected hold the review keys (msdial_automatic_rt_anchor_review) of every anchor of the
    preview, each in exactly one list, exactly as the person decided them; an undecided, unknown or doubly
    listed key is refused by name. An accepted automatic anchor becomes a True row at the reference
    file's RT and m/z, with the match RT tolerance, the MS1 tolerance for alignment and a minimum height
    of 0; a rejected automatic anchor a False row at the same values; an accepted user anchor keeps its
    own row; a rejected user anchor stays as a False row and is never deleted.

    confirmed=false (the default) writes nothing and returns the rows for the person to see. With
    confirmed=true and confirmed_by naming that person, the library is written into the production
    output root with a timestamped name, and an approval record beside it (who, when, the preview job,
    the preview audit's SHA-256, the library's SHA-256). The production run then defaults to anchor mode
    UserOnly with this library: pass automatic_rt_correction_anchor_mode="UserOnly" and
    automatic_rt_correction_anchor_library_path=<library_path> in the answers. A library passed without
    an anchor mode, or with Automatic, is refused by the plan: the person chooses UserOnly or Hybrid.

    UserOnly is counted as the Console counts it: the distinct anchors the preview detected in its reference
    file (distinct_reference_anchors). An accepted anchor the preview showed as missing or a Duplicate there,
    or one within two MS1 scans of an anchor already counted, does not count (not_counted_in_reference says
    why). When that count is below the minimum anchor count, user_only_allowed is false, production_anchor_mode
    is empty and message says "UserOnly is refused ... Choose Hybrid explicitly": ask the person whether to run
    Hybrid instead; never choose it for them. accepted_flagged_anchors lists the accepted anchors the review
    flagged.

    Refused: a job_id and a preview_directory that name two different previews (name the one reviewed); a
    preview that did not complete (failed or cancelled; its directory holds a partial audit with no reference
    file or "Not corrected" notes); a preview whose method-key evidence does not show it ran with its settings;
    and a non-ASCII output root.
    """
    return _request_json(
        "POST",
        "/api/automatic-rt/approve",
        host=host,
        port=port,
        body={
            "job_id": job_id,
            "preview_directory": preview_directory,
            "accepted": list(accepted or []),
            "rejected": list(rejected or []),
            "confirmed_by": confirmed_by,
            "output_root": output_root,
            "confirmed": confirmed,
        },
        timeout=60,
    )


@_mcp_tool()
@_structured_validation_errors
def msdial_interactive_job(
    job_id: str,
    detail: bool = False,
    log_lines: int = 50,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
) -> dict[str, Any]:
    """Return a compact job summary; request detail only for diagnostics."""
    query = urllib.parse.urlencode(
        {"detail": "full" if detail else "summary", "log_lines": max(0, log_lines)}
    )
    return _request_json("GET", f"/api/jobs/{job_id}?{query}", host=host, port=port, timeout=10)


@_mcp_tool()
@_structured_validation_errors
def msdial_cancel_job(
    job_id: str,
    reason: str = "",
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
) -> dict[str, Any]:
    """Stop a running or queued MS-DIAL run, peak-count diagnostic, or repository download.

    A run or diagnostic has its Console's whole process tree stopped and fails with exit code -4; a
    download stops at its next progress report, which a slow transfer makes at least once a second and a
    stalled one within the idle read timeout (120 s), and its unit manifest records download_failed with
    reason cancelled, keeping the partial file for a resume. Returns at once with cancel_requested; poll
    the job to see it end. Stopping polling, as msdial_interactive_wait_for_completion does on its
    timeout, never stopped anything; this does.

    An interrupted run or diagnostic whose Console a stopped backend left running (the job's orphaned_console,
    read when the backend started again) has that Console's process tree stopped, once its process id and
    creation time are read again (reason orphaned_console).
    """
    return _request_json(
        "POST",
        f"/api/jobs/{urllib.parse.quote(str(job_id).strip(), safe='')}/cancel",
        host=host,
        port=port,
        body={"reason": reason},
        timeout=30,
    )


FINISHED_JOB_STATUSES = frozenset({"completed", "failed", "interrupted"})


def _wait_for_job(
    job_id: str, host: str, port: int, timeout_seconds: float, poll_seconds: float, *, request_timeout: float
) -> tuple[dict[str, Any], bool, float]:
    """Poll a job until it has finished or the bounded wait is over: (job, finished, seconds waited)."""
    try:
        wanted = float(timeout_seconds)
    except (TypeError, ValueError):
        wanted = JOB_WAIT_LIMIT_SECONDS
    limit = min(max(0.0, wanted), JOB_WAIT_LIMIT_SECONDS)
    try:
        interval = max(1.0, float(poll_seconds))
    except (TypeError, ValueError):
        interval = 10.0
    started = time.monotonic()
    while True:
        job = _request_json("GET", f"/api/jobs/{job_id}", host=host, port=port, timeout=request_timeout)
        waited = time.monotonic() - started
        if job.get("status") in FINISHED_JOB_STATUSES:
            return job, True, waited
        left = limit - waited
        if left <= 0:
            return job, False, waited
        time.sleep(min(interval, left))


def _job_still_running(job_id: str, job: dict[str, Any], waited: float) -> dict[str, Any]:
    return {
        "finished": False,
        "still_running": True,
        "call_again": True,
        "job_id": job_id,
        "status": job.get("status"),
        "waited_seconds": round(waited, 1),
        "job": job,
        "detail": (
            f"Job {job_id} is {job.get('status') or 'not finished'}. This call waited {waited:.0f} s, as long as "
            "one call waits; call again to go on waiting. Nothing was stopped."
        ),
    }


@_mcp_tool()
@_structured_validation_errors
def msdial_interactive_wait_for_completion(
    job_id: str,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    timeout_seconds: int = 3600,
    poll_seconds: int = 10,
) -> dict[str, Any]:
    """Wait a bounded time for an MS-DIAL job to complete or fail; call again while it runs.

    One call waits at most timeout_seconds or JOB_WAIT_LIMIT_SECONDS (25 s), whichever is less, so that it
    answers before an MCP client gives up on it: a client that times a call out may restart this server, and
    with it the backend and the job's Console (V2). A job still running is answered with finished false,
    still_running and call_again true; call again to go on waiting. Stopping waiting stops nothing.
    """
    job, finished, waited = _wait_for_job(job_id, host, port, timeout_seconds, poll_seconds, request_timeout=5)
    if finished:
        return {"finished": True, "job": job}
    return _job_still_running(job_id, job, waited)


@_mcp_tool()
@_structured_validation_errors
def msdial_interactive_create_handoff(
    job_id: str = "",
    run_directory: str = "",
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
) -> dict[str, Any]:
    """Create a data-mining handoff JSON for a completed MS-DIAL job or output folder."""
    payload = {"job_id": job_id, "run_directory": run_directory}
    return _request_json(
        "POST",
        "/api/agent/handoff",
        host=host,
        port=port,
        body=payload,
        timeout=30,
    )


@_mcp_tool()
@_structured_validation_errors
def msdial_interactive_validate_mztab(
    job_id: str = "",
    run_directory: str = "",
    file_path: str = "",
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
) -> dict[str, Any]:
    """Validate mzTab-M files in an output folder, or one selected mzTab-M file."""
    return _request_json(
        "POST",
        "/api/mztab/validate",
        host=host,
        port=port,
        body={"job_id": job_id, "run_directory": run_directory, "file_path": file_path},
        timeout=30,
    )


@_mcp_tool()
@_structured_validation_errors
def msdial_interactive_preview_mztab(
    job_id: str = "",
    run_directory: str = "",
    file_path: str = "",
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
) -> dict[str, Any]:
    """Preview mzTab-M metadata, sections, first rows, and numeric columns."""
    return _request_json(
        "POST",
        "/api/mztab/preview",
        host=host,
        port=port,
        body={"job_id": job_id, "run_directory": run_directory, "file_path": file_path},
        timeout=30,
    )


@_mcp_tool()
@_structured_validation_errors
def msdial_generate_lcms_qa(
    job_id: str = "",
    internal_standards: list[dict[str, Any]] | None = None,
    file_path: str = "",
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    manifest_path: str = "",
) -> dict[str, Any]:
    """Generate LC-MS QA only from the matrix created or updated by one job.

    manifest_path reaches that job's matrix through the run the unit manifest recorded when it was
    finalised, after the backend has forgotten the job.

    For a job (or manifest) it also draws the QA figures into <run directory>/qa_figures: detected
    features, summed height and height distribution per injection, PCA of the study injections,
    sample-to-Blank ratio and RT-correction anchor offsets, as SVG files and a self-contained
    qa_report.html. The result's qa_figures names the folder, the page and each figure's file and
    title; show those paths to the person rather than writing plotting code. A figure that cannot be
    drawn is listed under skipped with its reason; the QA report itself is unchanged by them.

    A reference match (each injection's reference_matched_count, the PCA's features) is never an in-silico
    match, which is counted apart (in_silico_matched_count); report.reference_matching says where that was
    read from, and a warning says so where it could not be established.
    """
    return _request_json(
        "POST",
        "/api/qa/report",
        host=host,
        port=port,
        body={
            "job_id": job_id,
            "manifest_path": manifest_path,
            "file_path": file_path,
            "internal_standards": internal_standards or [],
        },
        # The figures are fed by the QA's own read of the matrix and add about 40% to it on a large
        # unit; msdial_complete_guided_analysis gives this same request 180 s.
        timeout=180,
    )


@_mcp_tool()
@_structured_validation_errors
def msdial_generate_publication_report(
    job_id: str = "",
    run_qa: bool = True,
    internal_standards: list[dict[str, Any]] | None = None,
    qa_file_path: str = "",
    qa_criteria: dict[str, Any] | None = None,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    manifest_path: str = "",
) -> dict[str, Any]:
    """Generate Materials and Methods, QA Results, and supplementary Excel/TSV artifacts.

    manifest_path reaches the run through the unit manifest's finalised-run record. For a repository
    unit the retained-artifact inventory is refreshed afterwards, so it lists the publication artifacts.
    A unit whose run left an mzTab-M it could not redact, or MS-DIAL's library copy it could not delete, is
    held from sharing: the step is retried first, and while it still fails nothing is written.
    With job-scoped QA the bundle also carries the run's QA figures (qa_figures/), drawn first unless
    the ones in <run directory>/qa_figures were drawn by this version from the same QA matrix and
    RT-correction audit.
    """
    return _request_json(
        "POST",
        "/api/publication/report",
        host=host,
        port=port,
        body={
            "job_id": job_id,
            "manifest_path": manifest_path,
            "use_saved_run": True,
            "run_qa": run_qa,
            "qa_file_path": qa_file_path,
            "internal_standards": internal_standards or [],
            "qa_criteria": qa_criteria or {},
        },
        timeout=180,
    )


@_mcp_tool()
@_structured_validation_errors
def msdial_complete_guided_analysis(
    job_id: str,
    run_qa: bool = True,
    internal_standards: list[dict[str, Any]] | None = None,
    generate_materials_methods: bool = True,
    qa_criteria: dict[str, Any] | None = None,
    timeout_seconds: int = 86400,
    poll_seconds: int = 10,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
) -> dict[str, Any]:
    """Once a run has finished, validate/preview mzTab-M and generate requested QA/publication artifacts.

    It waits for the run a bounded time only: at most timeout_seconds or JOB_WAIT_LIMIT_SECONDS (25 s),
    whichever is less. While the run goes on, the answer is finished false, still_running and call_again true,
    and the same call made later does the rest; it never blocks until a run ends, since an MCP client that
    times the call out may restart this server, and with it the backend and the run's Console (V2, where a
    wait of up to a day did exactly that 75 s into a run). The validation, QA and report that follow can
    outlast one reply as well: the call is then answered still_running and carries on, and calling it again
    for the same job_id collects its result.

    With LC-MS QA the result carries qa_figures: the folder, qa_report.html and each SVG figure's file
    and title (see msdial_generate_lcms_qa). The publication bundle carries the same figures.
    """
    job, finished, waited = _wait_for_job(job_id, host, port, timeout_seconds, poll_seconds, request_timeout=10)
    if not finished:
        return _job_still_running(job_id, job, waited)
    if job.get("status") != "completed":
        return {"finished": True, "success": False, "job": job}

    job = _request_json(
        "GET", f"/api/jobs/{job_id}?detail=full", host=host, port=port, timeout=30
    )

    preparation = job.get("preparation") or {}
    run_directory = str(preparation.get("run_directory", ""))
    result: dict[str, Any] = {
        "finished": True,
        "success": True,
        "job": {
            "id": job.get("id"),
            "status": job.get("status"),
            "exit_code": job.get("exit_code"),
            "artifacts": job.get("artifacts", {}),
        },
        "run_directory": run_directory,
    }
    result["mztab_validation"] = _request_json(
        "POST",
        "/api/mztab/validate",
        host=host,
        port=port,
        body={"job_id": job_id},
        timeout=120,
    ).get("validation")
    result["mztab_preview"] = _request_json(
        "POST",
        "/api/mztab/preview",
        host=host,
        port=port,
        body={"job_id": job_id},
        timeout=120,
    ).get("preview")

    qa_report = None
    if run_qa and str(preparation.get("analysis_type", "lcms")).casefold() == "lcms":
        try:
            qa_response = _request_json(
                "POST",
                "/api/qa/report",
                host=host,
                port=port,
                body={
                    "job_id": job_id,
                    "internal_standards": internal_standards or [],
                },
                timeout=180,
            )
            qa_report = qa_response.get("report")
            result["quality_assurance"] = qa_report
            # The QA figures by path only: the folder, the page and each figure's file and title.
            if qa_response.get("qa_figures") is not None:
                result["qa_figures"] = qa_response.get("qa_figures")
        except RuntimeError as error:
            result["quality_assurance_error"] = str(error)

    if generate_materials_methods:
        try:
            result["publication"] = _request_json(
                "POST",
                "/api/publication/report",
                host=host,
                port=port,
                body={
                    "job_id": job_id,
                    "use_saved_run": True,
                    "run_qa": bool(qa_report),
                    "qa_report": qa_report,
                    "internal_standards": internal_standards or [],
                    "qa_criteria": qa_criteria or {},
                },
                timeout=300,
            )
        except RuntimeError as error:
            result["publication_error"] = str(error)

    result["handoff"] = _request_json(
        "POST",
        "/api/agent/handoff",
        host=host,
        port=port,
        body={"job_id": job_id},
        timeout=120,
    ).get("handoff")
    return result


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
