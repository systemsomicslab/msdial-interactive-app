"""Resolve the campaign-only IC exception from an approved manifest, never a handoff override."""

import hashlib
import json
from pathlib import Path

from .campaign_authorization import CampaignAuthorization
from .person_separation import FIELD, UNITS, binding

CAPABILITY = "campaign_person_decided_separation"
RESULT = "person_decided_separation"


def source_request(handoff):
    return binding({
        **(handoff.get("technical_settings") or {}),
        "repository": handoff.get("repository"), "accession": handoff.get("accession"),
        "unit_id": handoff.get("analysis_unit_id"),
    }).get(FIELD)


def resolve(handoff, key, authorization_path, retention):
    if not authorization_path:
        return None
    uid = handoff["analysis_unit_id"]
    if ((handoff.get("technical_settings") or {}).get("separation") != "Unknown"
            and not any(uid == item[2] for item in UNITS)):
        return None
    approval = CampaignAuthorization.load(authorization_path)
    if not approval.check(key, 1, raw_retention_policy=retention)["valid"]:
        return None
    expected = source_request(handoff)
    path = approval.record.get("campaign_manifest_path")
    if not path:
        if expected:
            raise ValueError("person_separation_manifest_required")
        return None
    data = Path(path).expanduser().read_bytes()
    if "sha256:" + hashlib.sha256(data).hexdigest() != approval.manifest_digest:
        raise ValueError("person_separation_manifest_digest_mismatch")
    manifest = json.loads(data.decode("utf-8-sig"))
    matches = [u for u in manifest.get("units", []) if (u.get("unit_key") or u.get("unit_id")) == key]
    if not expected and not any(FIELD in u for u in matches):
        return None
    if not expected or len(matches) != 1:
        raise ValueError("person_separation_scope_mismatch")
    unit = matches[0]
    if (manifest.get("campaign_id") != approval.campaign_id
            or unit.get("selection_basis") != "acquisition_unknown"
            or unit.get(FIELD) != expected or binding(unit).get(FIELD) != expected
            or (unit.get("curated_selection") or {}).get("person_decided_acquisition_request") is not None):
        raise ValueError("person_separation_request_mismatch")
    return {"request": expected, "unit_key": key, "manifest_digest": approval.manifest_digest,
            "authorization_sha256": approval.sha256,
            "approval_id": approval.approval_id, "campaign_id": approval.campaign_id}


def validate(project, crossing, parent=None):
    metadata = project.get("repository_metadata") or {}
    if RESULT not in metadata:
        return None
    record = metadata[RESULT]
    handoff = metadata.get("catalog_handoff") or {}
    expected = source_request(handoff)
    key = parent or project.get("analysis_unit_id")
    if (not isinstance(record, dict) or not expected or record.get("request") != expected
            or project.get("repository") != expected["repository"] or project.get("accession") != expected["accession"]
            or not key or record.get("unit_key") != key
            or (parent and not str(project.get("analysis_unit_id")).startswith(parent + "-"))
            or not crossing or crossing.get("unit_id") != key or crossing.get("boundary") != 1
            or any(not record.get(k) or record[k] != crossing.get(k)
                   for k in ("approval_id", "campaign_id", "manifest_digest", "authorization_sha256"))):
        raise ValueError("person_separation_authorization_mismatch")
    return record


def validate_lease(project, crossing, retention):
    record = validate(project, crossing)
    if record:
        handoff = project["repository_metadata"]["catalog_handoff"]
        if (project.get("separation") != "LC-MS" or project.get("acquisition_mode") != "Unknown"
                or resolve(handoff, record["unit_key"], crossing.get("authorization_path"), retention) != record):
            raise ValueError("person_separation_lease_mismatch")


def download_crossing(manifest):
    return next((c for c in manifest.get("campaign_authorizations") or []
                 if isinstance(c, dict) and c.get("boundary") == 1), None)


def recorded(manifest):
    split = manifest.get("split_from") or {}
    return validate(manifest.get("project") or {},
                    split.get("separation_crossing") if split else download_crossing(manifest),
                    split.get("analysis_unit_id"))
