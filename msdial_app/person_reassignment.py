"""Person-scoped exceptions to member attribution, derived from v2 triage evidence.

No external recordsets are required. Evidence comes only from the supplied
triage directory: logged revisions, the original scoped question and answer,
and explicit sibling exclusions. Answer prose is never interpreted.
Compare the freshly resolved, child-narrowed request with the approved request
before using validate_request; shape validation alone does not prove authority.
"""

import json
import re
from pathlib import Path

from .person_acquisition import _read_evidence, canonical, relative_key, sha256

REQUEST_FIELD = "person_member_reassignment_request"
CAPABILITY = "campaign_person_member_reassignment"
RULE = "member_reassigned_by_person_2026_12_20"
_CODE = "name_token_disputed"
_FIELDS = ("archive", "member_path", "sample_id", "role", "ion_mode", "chromatography")
_NAMED = (_CODE, f"answer to {_CODE}")
# Sessions also cite the answer by its review-log entry, in either order.
_CITED = re.compile(rf"{_CODE} \(review log entry ([1-9]\d*)\)|review log entry ([1-9]\d*) \({_CODE}\)")


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def member_key(archive, member_path):
    parts = []
    for value in (archive, member_path):
        if not _text(value) or ".." in value.replace("\\", "/").split("/"):
            raise ValueError("Missing or unsafe archive/member identity")
        parts.append(relative_key(value))
    return "::".join(parts)


def _assignment(row):
    if type(row.get("row_index")) is not int or not all(_text(row.get(k)) for k in _FIELDS):
        raise ValueError("Incomplete person member assignment")
    return {k: row[k] for k in ("row_index", *_FIELDS)}


def _person_basis(row):
    """Whether a row's person evidence names its name dispute, and the review-log entries it cites."""
    named, cited = False, set()
    for item in row.get("evidence") or []:
        field = item.get("field")
        if item.get("source") != "person" or not isinstance(field, str):
            continue
        named = named or field in _NAMED
        match = _CITED.fullmatch(field)
        if match:
            cited.add(int(match.group(1) or match.group(2)))
    return named, cited


def _scoped(items, row):
    return any(
        item.get("code") == _CODE and (
            row["row_index"] in (item.get("row_indices") or [])
            or row["member_path"] in (item.get("member_paths") or [])
        )
        for item in items or []
    )


def _owners(directory, triage, claims):
    """The siblings that give each claimed member to this unit.

    A member that no sibling gives away was settled inside its own unit, however the row words its evidence. It is no
    reassignment and gets no exception: the ordinary attribution rules decide it, and still refuse another unit's file.
    """
    latest = {}
    exclusions = {key: set() for key in claims}
    kept = set()
    for path in directory.glob("*.json"):
        if path.name.endswith(".record.json"):
            continue
        match = re.fullmatch(r"(.+?)(?:\.r(\d+))?\.json", path.name)
        if match:
            unit, number = match.groups()
            rank = int(number or 0)
            if unit not in latest or rank > latest[unit][0]:
                latest[unit] = rank, path
    for unit, (_, path) in latest.items():
        if unit == triage["unit_id"]:
            continue
        sibling = json.loads(path.read_bytes().decode("utf-8-sig"))
        if not isinstance(sibling, dict) or "unit_id" not in sibling:
            continue
        if sibling["unit_id"] != unit or sibling.get("accession") != triage["accession"]:
            raise ValueError("Inconsistent sibling identity")
        for field in ("rows", "added_members"):
            for row in sibling.get(field) or []:
                member = row.get("member_path")
                if not member:
                    continue
                for key, claim in claims.items():
                    if member_key(row.get("archive") or claim["archive"], member) == key:
                        kept.add(key)
        for row in sibling.get("excluded_rows") or []:
            if row.get("reason") != "belongs_to_other_unit":
                continue
            for key, claim in claims.items():
                # v2 excluded_rows may omit archive; never infer a match by basename.
                if (row.get("row_index") != claim["row_index"]
                        or row.get("member_path") != claim["member_path"]
                        or row.get("archive") not in (None, claim["archive"])):
                    continue
                if row.get("belongs_to_unit") != triage["unit_id"]:
                    raise ValueError("Sibling exclusion names another owner")
                exclusions[key].add(unit)
    owners = {key: sorted(units) for key, units in exclusions.items() if units}
    if kept & set(owners):
        raise ValueError("A sibling still keeps the reassigned member")
    return owners, latest.get(triage["unit_id"], (None, None))[1]


def _history(entries, payloads, records, current):
    # Only logged revision edges prove a cause. Sidecars may corroborate, never extend them.
    edges = {}
    for event in entries:
        if event.get("kind") == "revision":
            new = event.get("new_decision_id")
            if new in payloads:
                if new in edges:
                    raise ValueError("Ambiguous reassignment revision")
                edges[new] = event
    history = []
    while current in edges:
        event = edges[current]
        parent = event.get("supersedes")
        if (parent not in payloads or records.get(current, parent) != parent
                or history and event["seq"] >= history[-1]["seq"]):
            raise ValueError("Broken reassignment ancestry")
        history.append(event)
        current = parent
    if not history:
        raise ValueError("No logged reassignment revision")
    return history


def _answers(entries, payloads, history, assignment, accession):
    """The person's answers about this member, oldest first, as (question payload, entry, whether a revision applied it).

    A question scopes the member in `needs_person`, or, on a payload that is ready again, in a dispute flag: an answer
    recorded there is as much the person's word as the first one, so a later answer is never passed over.
    """
    found = []
    for entry in entries:
        if entry.get("kind") != "person_answer" or entry.get("question_code") != _CODE:
            continue
        question = entry.get("decision_id")
        proposal = payloads.get(question)
        if not proposal or proposal.get("accession") != accession:
            continue
        if not _scoped([*(proposal.get("needs_person") or []), *(proposal.get("flags") or [])], assignment):
            continue
        if proposal.get("schema") != "msdial-unit-triage.v2":
            raise ValueError("Expected a v2 reassignment question")
        rows = [r for r in proposal.get("rows") or [] if r.get("row_index") == assignment["row_index"]]
        if len(rows) != 1 or _assignment(rows[0]) != assignment:
            raise ValueError("Answered proposal differs from current member assignment")
        # A pending answer can be applied after unrelated revisions of the same unit.
        ancestors, applied = set(), False
        for revision in reversed(history):
            ancestors.add(revision["supersedes"])
            cause = revision.get("cause") or {}
            applied = applied or (question in ancestors and revision["seq"] > entry["seq"]
                                  and cause.get("kind") == "person_answer" and cause.get("seq") == entry["seq"])
        found.append((question, entry, applied))
    return found


def _claim(entries, lines, payloads, history, assignment, accession, cited):
    """The latest answer settles the member. A row that cites entries cites it, and nothing but answers about the member."""
    answers = _answers(entries, payloads, history, assignment, accession)
    if not answers:
        raise ValueError("No scoped person answer for this unit and member")
    question, entry, applied = answers[-1]
    if not applied:
        raise ValueError("Latest relevant answer did not cause an ancestral revision")
    seq = entry["seq"]
    if cited and (seq not in cited or cited - {item["seq"] for _, item, used in answers if used}):
        raise ValueError("The cited review-log entry is not the answer that settles this member")
    return {
        **assignment,
        "question_decision_id": question,
        "person_answer": {
            "review_log": "review-log.jsonl", "seq": seq,
            "entry_sha256": sha256(lines[seq - 1]), "entry": entry,
        },
    }


def resolve_triage_request(triage, triage_sha256, directory):
    candidates, citations = {}, {}
    for row in triage.get("rows") or []:
        named, cited = _person_basis(row)
        if not named and not cited:
            continue
        assignment = _assignment(row)
        key = member_key(assignment["archive"], assignment["member_path"])
        if key in candidates:
            raise ValueError("Duplicate reassignment")
        candidates[key], citations[key] = assignment, cited
    if not candidates:
        return None
    directory = Path(directory)
    # First, so that a unit whose disputes were settled inside it needs none of the evidence below.
    owners, current = _owners(directory, triage, candidates)
    if not owners:
        return None
    if triage.get("schema") != "msdial-unit-triage.v2":
        raise ValueError("Expected a v2 reassignment payload")
    lines, entries, payloads, records = _read_evidence(directory, triage["unit_id"])
    if payloads.get(triage_sha256) != triage:
        raise ValueError("No exact current reassignment payload")
    if current is None or sha256(current.read_bytes()) != triage_sha256:
        raise ValueError("Stale reassignment payload")
    history = _history(entries, payloads, records, triage_sha256)
    claims = {}
    for key, units in owners.items():
        assignment = candidates[key]
        if not _scoped(triage.get("flags"), assignment):
            raise ValueError("Person member assignment lacks a scoped dispute flag")
        claims[key] = {**_claim(entries, lines, payloads, history, assignment, triage["accession"], citations[key]),
                       "excluded_by_units": units}
    request = {
        "rule": RULE, "unit_id": triage["unit_id"], "accession": triage["accession"],
        "triage_sha256": triage_sha256,
        "review_log_head_sha256": sha256(lines[history[0]["seq"] - 1]),
        "by_member": claims,
    }
    validate_request(request, triage_sha256)
    return request


def request_for_members(request, members):
    if request is None:
        return None
    paths = {relative_key(path) for path in members}
    claims = {k: row for k, row in validate_request(request).items()
              if relative_key(row["member_path"]) in paths}
    return {**request, "by_member": claims} if claims else None


def _digest(value):
    return isinstance(value, str) and re.fullmatch("[0-9a-f]{64}", value)


def validate_request(request, triage_sha256=""):
    """Validate frozen shape; callers must compare against freshly resolved evidence."""
    if (not isinstance(request, dict) or request.get("rule") != RULE
            or not _text(request.get("unit_id")) or not _text(request.get("accession"))
            or not _digest(request.get("triage_sha256"))
            or triage_sha256 and request["triage_sha256"] != triage_sha256
            or not _digest(request.get("review_log_head_sha256"))
            or not isinstance(request.get("by_member"), dict) or not request["by_member"]):
        raise ValueError("Invalid reassignment request")
    for key, claim in request["by_member"].items():
        if not isinstance(claim, dict):
            raise ValueError("Invalid reassignment claim")
        _assignment(claim)
        units = claim.get("excluded_by_units")
        if (not isinstance(units, list) or not units or not all(map(_text, units))
                or units != sorted(set(units)) or request["unit_id"] in units):
            raise ValueError("Invalid sibling exclusions")
        ref = claim.get("person_answer")
        if not isinstance(ref, dict) or not isinstance(ref.get("entry"), dict):
            raise ValueError("Missing reassignment answer")
        entry = ref["entry"]
        if (key != member_key(claim["archive"], claim["member_path"])
                or not _digest(claim.get("question_decision_id"))
                or entry.get("decision_id") != claim["question_decision_id"]
                or ref.get("review_log") != "review-log.jsonl"
                or ref.get("entry_sha256") != sha256(canonical(entry))
                or type(ref.get("seq")) is not int or ref["seq"] < 1
                or entry.get("seq") != ref["seq"] or entry.get("kind") != "person_answer"
                or entry.get("question_code") != _CODE or entry.get("channel") != "conversation"
                or not _text(entry.get("by")) or not _text(entry.get("answer"))):
            raise ValueError("Invalid reassignment provenance")
    return request["by_member"]
