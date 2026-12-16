"""Person-decided acquisition for a read Unknown header, through revised triage only.

This stdlib contract is also used by the independent campaign validators. It does
not record an answer, approve a campaign, inspect raw data or alter a header.
"""

from __future__ import annotations

import hashlib
import json
import posixpath
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

RULE = "header_unknown_decided_by_person_2026_12_11"
CAPABILITY = "campaign_person_decided_acquisition"
BASIS = "person_answer"
QUESTION_CODE = "acquisition_unresolved"
DECISIONS_FIELD = "person_decided_acquisition_by_input"
REQUEST_FIELD = "person_decided_acquisition_request"
RESULT_FIELD = "person_decided_acquisition"
KEY_BASIS = "path_relative_to_input_directory"
TYPES = {"DDA", "SWATH", "AIF"}
ACCEPTANCE_FIELD = "acquisition_acceptance"
ACCEPTANCE_SCHEMA = "msdial-person-acquisition-acceptance.v1"


def canonical(value: Any) -> bytes:
    return json.dumps(
        value, sort_keys=True, ensure_ascii=False, separators=(",", ":")
    ).encode("utf-8")


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def relative_key(value: Any) -> str:
    text = str(value or "").replace("\\", "/").strip()
    if not text or text.startswith("/") or ":" in text or "\x00" in text:
        raise ValueError(
            "Acquisition input keys must be relative to input_directory, never absolute paths"
        )
    key = posixpath.normpath(text)
    if key in {".", ".."}:
        raise ValueError("Acquisition input key names no file")
    return key.casefold()


def _decisions(value: Any, *, references: bool) -> dict[str, dict[str, Any]]:
    if not isinstance(value, dict) or not value:
        raise ValueError(
            "Person acquisition decisions must be a nonempty per-input object"
        )
    found = {}
    for name, item in value.items():
        key = relative_key(name)
        if key in found:
            raise ValueError(
                f"Duplicate case-insensitive acquisition input key: {name}"
            )
        if not isinstance(item, dict) or item.get("acquisition_type") not in TYPES:
            raise ValueError(
                f"{name}: person acquisition type must be DDA, SWATH or AIF"
            )
        if not item.get("member_path") or relative_key(item["member_path"]).startswith(
            "../"
        ):
            raise ValueError(f"{name}: a kept archive member_path is required")
        if references:
            ref = item.get("person_answer")
            if (
                not isinstance(ref, dict)
                or type(ref.get("seq")) is not int
                or ref["seq"] < 1
                or not re.fullmatch(r"[0-9a-f]{64}", str(ref.get("entry_sha256") or ""))
            ):
                raise ValueError(
                    f"{name}: person_answer requires the review-log seq and entry_sha256"
                )
        found[key] = dict(item)
    return found


def _read_evidence(directory: Path, unit_id: str):
    if not re.fullmatch(r"[A-Za-z0-9._-]+", unit_id):
        raise ValueError("Person acquisition evidence requires a valid unit_id")
    lines = [
        line
        for line in (directory / "review-log.jsonl").read_bytes().splitlines()
        if line.strip()
    ]
    entries = []
    previous = None
    for index, line in enumerate(lines, start=1):
        entry = json.loads(line.decode("utf-8"))
        if (
            not isinstance(entry, dict)
            or entry.get("seq") != index
            or entry.get("prev_sha256") != previous
        ):
            raise ValueError("The person-answer review log hash chain does not hold")
        entries.append(entry)
        previous = sha256(line)
    payloads, supersedes = {}, {}
    for path in directory.glob(f"{unit_id}*.json"):
        if path.name.endswith(".record.json"):
            continue
        data = path.read_bytes()
        try:
            payload = json.loads(data.decode("utf-8-sig"))
        except (ValueError, UnicodeDecodeError):
            continue
        if not isinstance(payload, dict) or payload.get("unit_id") != unit_id:
            continue
        digest = sha256(data)
        payloads[digest] = payload
        record_path = path.with_name(path.stem + ".record.json")
        if record_path.is_file():
            record = json.loads(record_path.read_text(encoding="utf-8-sig"))
            if isinstance(record, dict) and isinstance(record.get("supersedes"), str):
                supersedes[digest] = record["supersedes"]
    return lines, entries, payloads, supersedes


def validate_questions(triage: Mapping[str, Any]) -> None:
    seen = False
    for question in triage.get("needs_person") or []:
        if not isinstance(question, dict):
            continue
        if question.get("code") != QUESTION_CODE and DECISIONS_FIELD not in question:
            continue
        if (
            question.get("code") != QUESTION_CODE
            or triage.get("phase") != "post_preflight"
            or triage.get("schema") != "msdial-unit-triage.v2"
        ):
            raise ValueError(
                "Per-file acquisition questions require acquisition_unresolved in post_preflight v2"
            )
        if seen:
            raise ValueError(
                "Only one acquisition_unresolved question may scope a person's answer"
            )
        seen = True
        _decisions(question.get(DECISIONS_FIELD), references=False)


def question_proposals(triage: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    validate_questions(triage)
    for question in triage.get("needs_person") or []:
        if question.get("code") == QUESTION_CODE:
            return _decisions(question.get(DECISIONS_FIELD), references=False)
    raise ValueError("No exact per-input acquisition question was shown")


def make_acceptance(
    triage: Mapping[str, Any],
    decision_id: str,
    *,
    all_shown: bool = False,
    reject_all: bool = False,
) -> dict[str, Any]:
    """Encode a person's explicitly confirmed scope; never infer acceptance from free text."""
    proposals = question_proposals(triage)
    if sum((all_shown, reject_all)) != 1:
        raise ValueError(
            "Acquisition answers require explicit unit acceptance or rejection"
        )
    keys = set(proposals) if all_shown else set()
    mapping = {
        key: {
            "member_path": proposals[key]["member_path"],
            "acquisition_type": proposals[key]["acquisition_type"],
        }
        for key in sorted(keys)
    }
    return {
        "schema": ACCEPTANCE_SCHEMA,
        "question_decision_id": decision_id,
        "key_basis": KEY_BASIS,
        "mode": "all_shown" if all_shown else "none",
        "accepted_by_input": mapping,
        "mapping_sha256": sha256(canonical(mapping)),
    }


def accepted_inputs(
    answer: Mapping[str, Any],
    question_id: str,
    proposals: Mapping[str, Any] | None = None,
) -> dict[str, dict[str, Any]]:
    acceptance = answer.get(ACCEPTANCE_FIELD)
    if (
        not isinstance(acceptance, dict)
        or acceptance.get("schema") != ACCEPTANCE_SCHEMA
        or acceptance.get("question_decision_id") != question_id
        or acceptance.get("key_basis") != KEY_BASIS
        or acceptance.get("mode") not in {"all_shown", "none"}
        or not isinstance(acceptance.get("accepted_by_input"), dict)
    ):
        raise ValueError(
            "Acquisition answer lacks its explicit structured acceptance scope"
        )
    raw = acceptance["accepted_by_input"]
    if acceptance.get("mapping_sha256") != sha256(canonical(raw)):
        raise ValueError("Accepted acquisition mapping hash does not hold")
    accepted = _decisions(raw, references=False) if raw else {}
    if acceptance["mode"] == "none":
        if accepted:
            raise ValueError("A reject-all answer accepts no inputs")
    elif not accepted:
        raise ValueError("An accepting answer must name at least one input")
    if proposals is not None:
        if acceptance["mode"] == "all_shown" and set(accepted) != set(proposals):
            raise ValueError("Accept-all scope differs from the question shown")
        for key, item in accepted.items():
            proposal = proposals.get(key)
            if (
                not proposal
                or proposal["acquisition_type"] != item["acquisition_type"]
                or relative_key(proposal["member_path"])
                != relative_key(item["member_path"])
            ):
                raise ValueError(
                    "Structured acceptance names a different file or Console type than the question"
                )
    return accepted


def validate_decision_shape(
    triage: Mapping[str, Any],
) -> dict[str, dict[str, Any]] | None:
    """Structural preview only; never proves that a person answered or makes a run ready."""
    if DECISIONS_FIELD not in triage:
        return None
    if (
        triage.get("schema") != "msdial-unit-triage.v2"
        or triage.get("phase") != "post_preflight"
    ):
        raise ValueError(
            "Person acquisition decisions require a post_preflight v2 triage"
        )
    if not any(
        f.get("code") == QUESTION_CODE
        for f in triage.get("flags") or []
        if isinstance(f, dict)
    ):
        raise ValueError(
            "Person acquisition decisions must retain the acquisition_unresolved flag"
        )
    raw = _decisions(triage[DECISIONS_FIELD], references=True)
    kept = {
        relative_key(r["member_path"]): r
        for r in [*(triage.get("rows") or []), *(triage.get("added_members") or [])]
        if isinstance(r, dict) and r.get("member_path")
    }
    for key, item in raw.items():
        member = kept.get(relative_key(item["member_path"]))
        if member is None:
            raise ValueError(
                f"{key}: person decision names no kept member of this unit"
            )
        mode = member.get("acquisition_mode")
        if mode != item["acquisition_type"] and not (
            mode == "DIA" and item["acquisition_type"] in {"SWATH", "AIF"}
        ):
            raise ValueError(
                f"{key}: kept member's acquisition differs from the person-decided type"
            )
    return raw


def resolve_triage_request(
    triage: Mapping[str, Any], triage_sha256: str, directory: Path
) -> dict[str, Any] | None:
    """Bind exact file/type proposals to a real ancestral question and its review-log answer.

    A person's development approval is never accepted as an answer. The normal
    record-person-answer -> revision path must already have produced these bytes.
    """
    raw = validate_decision_shape(triage)
    if raw is None:
        return None
    lines, entries, payloads, supersedes = _read_evidence(
        Path(directory), str(triage.get("unit_id") or "")
    )
    if triage_sha256 not in payloads or payloads[triage_sha256] != dict(triage):
        raise ValueError(
            "The person-answer evidence directory has no exact current triage payload"
        )
    ancestors = set()
    pending = [triage_sha256]
    while pending:
        digest = pending.pop()
        if digest in ancestors:
            continue
        ancestors.add(digest)
        if supersedes.get(digest):
            pending.append(supersedes[digest])
        pending.extend(
            e["supersedes"]
            for e in entries
            if e.get("kind") == "revision"
            and e.get("new_decision_id") == digest
            and isinstance(e.get("supersedes"), str)
        )
    resolved = {}
    for key, item in raw.items():
        ref = item["person_answer"]
        index = ref["seq"] - 1
        if index >= len(entries) or sha256(lines[index]) != ref["entry_sha256"]:
            raise ValueError(
                f"{key}: the referenced person answer is absent or has changed"
            )
        answer = entries[index]
        if (
            answer.get("kind") != "person_answer"
            or answer.get("question_code") != QUESTION_CODE
            or answer.get("channel") != "conversation"
            or not str(answer.get("by") or "").strip()
            or not str(answer.get("answer") or "").strip()
        ):
            raise ValueError(
                f"{key}: the reference is not a named person's answer to acquisition_unresolved"
            )
        question_id = answer.get("decision_id")
        question_payload = payloads.get(question_id)
        if (
            question_id not in ancestors
            or not question_payload
            or question_payload.get("accession") != triage.get("accession")
        ):
            raise ValueError(
                f"{key}: the answer is not about an ancestor of this unit's triage"
            )
        # A newer answer to this unit supersedes old consent, even if the agent keeps
        # an old accepted mapping in a later revision. Other units' answers are unrelated.
        for later in entries[index + 1 :]:
            later_question = payloads.get(later.get("decision_id"))
            if (
                later.get("kind") == "person_answer"
                and later.get("question_code") == QUESTION_CODE
                and isinstance(later_question, dict)
                and later_question.get("unit_id") == triage.get("unit_id")
                and later_question.get("accession") == triage.get("accession")
            ):
                raise ValueError(
                    f"{key}: a newer acquisition answer supersedes the cited unit acceptance"
                )
        proposals = question_proposals(question_payload)
        proposed = proposals.get(key)
        if (
            not proposed
            or proposed["acquisition_type"] != item["acquisition_type"]
            or relative_key(proposed["member_path"])
            != relative_key(item["member_path"])
        ):
            raise ValueError(
                f"{key}: the answered question did not propose this exact file and Console type"
            )
        accepted = accepted_inputs(answer, str(question_id), proposals)
        if set(raw) != set(accepted):
            raise ValueError(
                "Revised acquisition mapping must equal the person's whole-unit acceptance"
            )
        for accepted_key, accepted_item in accepted.items():
            current = raw[accepted_key]
            if current["acquisition_type"] != accepted_item[
                "acquisition_type"
            ] or relative_key(current["member_path"]) != relative_key(
                accepted_item["member_path"]
            ):
                raise ValueError(
                    "Revised acquisition mapping differs from the accepted unit mapping"
                )
        if key not in accepted:
            raise ValueError(f"{key}: the person did not explicitly accept this input")
        if not any(
            e.get("kind") == "revision"
            and e.get("new_decision_id") in ancestors
            and isinstance(e.get("cause"), dict)
            and e["cause"].get("kind") == "person_answer"
            and e["cause"].get("seq") == ref["seq"]
            and e.get("seq", 0) > ref["seq"]
            for e in entries
        ):
            raise ValueError(
                f"{key}: no revised triage is caused by this person answer"
            )
        resolved[key] = {
            "member_path": item["member_path"],
            "acquisition_type": item["acquisition_type"],
            "person_answer": {
                "review_log": "review-log.jsonl",
                "seq": ref["seq"],
                "entry_sha256": ref["entry_sha256"],
                "entry": answer,
            },
            "question_decision_id": question_id,
        }
    revision = next(
        e
        for e in entries
        if e.get("kind") == "revision" and e.get("new_decision_id") == triage_sha256
    )
    if any(d["person_answer"]["seq"] >= revision["seq"] for d in resolved.values()):
        raise ValueError("Person answers must precede the current triage revision")
    return {
        "rule": RULE,
        "key_basis": KEY_BASIS,
        "triage_sha256": triage_sha256,
        "review_log_head_sha256": sha256(lines[revision["seq"] - 1]),
        "by_input": resolved,
    }


def request_for_members(
    request: dict[str, Any] | None, members: list[str]
) -> dict[str, Any] | None:
    """A logical child carries only its kept files, retaining the original question and triage hashes."""
    if request is None:
        return None
    paths = {relative_key(member) for member in members}
    decisions = {
        key: value
        for key, value in request["by_input"].items()
        if relative_key(value["member_path"]) in paths
    }
    return {**request, "by_input": decisions} if decisions else None


def validate_request(
    request: Any, triage_sha256: str = ""
) -> dict[str, dict[str, Any]]:
    """Check the frozen, plan-bound request representation (does not assert who authored it)."""
    if (
        not isinstance(request, dict)
        or request.get("rule") != RULE
        or request.get("key_basis") != KEY_BASIS
    ):
        raise ValueError(
            "Person acquisition request has no supported rule and relative-input key basis"
        )
    if not re.fullmatch(r"[0-9a-f]{64}", str(request.get("triage_sha256") or "")):
        raise ValueError("Person acquisition request has no triage hash")
    if triage_sha256 and request["triage_sha256"] != triage_sha256:
        raise ValueError("Person acquisition request does not bind the current triage")
    decisions = _decisions(request.get("by_input"), references=True)
    for key, decision in decisions.items():
        ref = decision["person_answer"]
        entry = ref.get("entry")
        if (
            not isinstance(entry, dict)
            or sha256(canonical(entry)) != ref["entry_sha256"]
            or entry.get("seq") != ref["seq"]
            or entry.get("kind") != "person_answer"
            or entry.get("question_code") != QUESTION_CODE
            or entry.get("channel") != "conversation"
            or entry.get("decision_id") != decision.get("question_decision_id")
            or not str(entry.get("by") or "").strip()
            or not str(entry.get("answer") or "").strip()
        ):
            raise ValueError(
                f"{key}: frozen request lacks its exact named person-answer entry"
            )
        accepted = accepted_inputs(entry, str(decision["question_decision_id"]))
        item = accepted.get(key)
        if (
            not item
            or item["acquisition_type"] != decision["acquisition_type"]
            or relative_key(item["member_path"])
            != relative_key(decision["member_path"])
        ):
            raise ValueError(
                f"{key}: frozen decision exceeds the person's explicit acceptance"
            )
    return decisions
