"""Synthetic scratch evidence only; never records an author's real answer."""

import copy
import hashlib
import json
import posixpath

FIELD = "person_decided_acquisition_by_input"


def canonical(value):
    return json.dumps(
        value, sort_keys=True, ensure_ascii=False, separators=(",", ":")
    ).encode("utf-8")


def digest(data):
    return hashlib.sha256(data).hexdigest()


def evidence(directory, proposals, base=None, *, selected=None):
    directory.mkdir(parents=True, exist_ok=True)
    question = copy.deepcopy(
        base
        or {
            "schema": "msdial-unit-triage.v2",
            "accession": "ST-SYNTHETIC",
            "unit_id": "unit-synthetic",
            "rows": [
                {
                    "member_path": item["member_path"],
                    "acquisition_mode": item["acquisition_type"],
                }
                for item in proposals.values()
            ],
            "flags": [],
        }
    )
    question.update(phase="post_preflight", status="needs_person")
    question["flags"].append(
        {
            "code": "acquisition_unresolved",
            "certainty": "confirmed",
            "detail": "SYNTHETIC TEST ONLY: read Unknown headers with MS2",
        }
    )
    question["needs_person"] = [
        {
            "code": "acquisition_unresolved",
            "question": "SYNTHETIC TEST ONLY: accept these exact files and types?",
            FIELD: copy.deepcopy(proposals),
        }
    ]
    unit = question["unit_id"]
    old_bytes = canonical(question)
    old_id = digest(old_bytes)
    (directory / f"{unit}.json").write_bytes(old_bytes)
    answer = {
        "seq": 1,
        "at": "2026-12-11T00:00:00Z",
        "kind": "person_answer",
        "decision_id": old_id,
        "prev_sha256": None,
        "by": "Synthetic test reviewer (not the author)",
        "question_code": "acquisition_unresolved",
        "channel": "conversation",
        "answer": "SYNTHETIC TEST ONLY: accept the listed per-input types; not a real person's answer.",
    }
    chosen = set(proposals) if selected is None else set(selected)
    answer["acquisition_acceptance"] = {
        "schema": "msdial-person-acquisition-acceptance.v1",
        "question_decision_id": old_id,
        "key_basis": "path_relative_to_input_directory",
        "mode": "all_shown"
        if selected is None
        else "selected_inputs"
        if selected
        else "none",
        "accepted_by_input": {
            posixpath.normpath(key.replace("\\", "/")).casefold(): dict(item)
            for key, item in proposals.items()
            if key in chosen
        },
    }
    acceptance = answer["acquisition_acceptance"]
    acceptance["mapping_sha256"] = digest(canonical(acceptance["accepted_by_input"]))
    answer_bytes = canonical(answer)
    ready = copy.deepcopy(question)
    ready.update(status="ready", needs_person=[])
    ready[FIELD] = {
        key: {**item, "person_answer": {"seq": 1, "entry_sha256": digest(answer_bytes)}}
        for key, item in proposals.items()
    }
    ready_bytes = canonical(ready)
    ready_id = digest(ready_bytes)
    (directory / f"{unit}.r1.json").write_bytes(ready_bytes)
    revision = {
        "seq": 2,
        "at": "2026-12-11T00:00:01Z",
        "kind": "revision",
        "decision_id": old_id,
        "prev_sha256": digest(answer_bytes),
        "supersedes": old_id,
        "new_decision_id": ready_id,
        "cause": {"kind": "person_answer", "seq": 1},
    }
    (directory / "review-log.jsonl").write_bytes(
        answer_bytes + b"\n" + canonical(revision) + b"\n"
    )
    return ready, ready_id
