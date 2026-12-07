"""Read the Catalog schema-4 consumer projection without migrating or writing a database.

Equivalent to Catalog's read_projected_unit: unit_projection -> source_blob plus
unit_classification and unit_disposition. No scientific classification rules live here.
"""

import gzip
import hashlib
import json
import os
import sqlite3
from pathlib import Path

from .user_settings import load_user_settings


class CatalogReadError(ValueError):
    pass


def configured_catalog_path():
    value = str(
        os.environ.get("MSDIAL_REPOSITORY_CATALOG")
        or load_user_settings().get("catalog_database_path")
        or ""
    ).strip()
    if not value:
        raise CatalogReadError(
            "Configure catalog_database_path (or MSDIAL_REPOSITORY_CATALOG) before inspecting repository units. No text-classification fallback is used."
        )
    path = Path(value).expanduser().resolve()
    if not path.is_file():
        raise CatalogReadError(f"Configured Catalog database was not found: {path}")
    return path


def _open(path=None):
    path = (
        Path(path).expanduser().resolve()
        if path is not None
        else configured_catalog_path()
    )
    if not path.is_file():
        raise CatalogReadError(f"Catalog database was not found: {path}")
    c = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
    c.row_factory = sqlite3.Row
    try:
        c.execute("PRAGMA query_only=ON")
        c.execute("BEGIN")
        version = c.execute("SELECT version FROM schema_info").fetchone()[0]
        if version != 4:
            raise CatalogReadError(
                f"Catalog schema {version} has no schema-4 unit projection; configure the reviewed schema-4 file. No migration is performed."
            )
    except BaseException:
        c.close()
        raise
    return c, path


def read_projected_unit(c, unit_id, evidence_by_field=None):
    row = c.execute(
        "SELECT b.source_hash,b.encoding,b.payload FROM unit_projection p JOIN source_blob b ON b.source_hash=p.source_hash WHERE p.unit_id=?",
        (unit_id,),
    ).fetchone()
    if row is None:
        return None
    if row["encoding"] != "gzip-json-v1":
        raise CatalogReadError("Unsupported Catalog projection encoding")
    data = gzip.decompress(row["payload"])
    if hashlib.sha256(data).hexdigest() != row["source_hash"]:
        raise CatalogReadError("Catalog unit projection checksum mismatch")
    unit = json.loads(data)
    unit["unit_id"] = unit_id
    unit["source_hash"] = row["source_hash"]
    unit["classification"] = {}
    if evidence_by_field is None:
        evidence_by_field = {}
        for e in c.execute(
            "SELECT field,level,source,source_field,raw_value,canonical_value FROM unit_field_evidence WHERE unit_id=?",
            (unit_id,),
        ):
            group = evidence_by_field.setdefault(e["field"], [])
            if len(group) < 12:
                group.append(
                    {
                        key: e[key]
                        for key in (
                            "level",
                            "source",
                            "source_field",
                            "raw_value",
                            "canonical_value",
                        )
                    }
                )
    for field in c.execute(
        "SELECT * FROM unit_classification WHERE unit_id=?", (unit_id,)
    ):
        value = {key: field[key] for key in ("value", "state", "level", "rule_version")}
        value["candidates"] = json.loads(field["candidates_json"])
        value["conflicts"] = json.loads(field["conflicts_json"])
        value["evidence"] = evidence_by_field.get(field["field"], [])
        unit["classification"][field["field"]] = value
    unit["dispositions"] = [
        {
            "code": r["code"],
            "scope": r["scope"],
            "details": json.loads(r["details_json"]),
        }
        for r in c.execute("SELECT * FROM unit_disposition WHERE unit_id=?", (unit_id,))
    ]
    return unit


def unit_plan(unit):
    fields = unit["classification"]
    reasons = []
    for name, value in fields.items():
        if value["state"] == "contested":
            candidates = (
                ", ".join(str(c.get("value")) for c in value["candidates"])
                or "conflicting evidence"
            )
            evidence = json.dumps(
                value.get("conflicts") or value.get("evidence") or [],
                ensure_ascii=False,
            )
            reasons.append(f"{name} contested: {candidates}; evidence: {evidence}")
    for disposition in unit["dispositions"]:
        if disposition["scope"] in {"execution", "review"}:
            details = {
                k: (f"{len(v)} members" if isinstance(v, list) else v)
                for k, v in disposition["details"].items()
            }
            reasons.append(
                f"Catalog disposition {disposition['code']}: {json.dumps(details, ensure_ascii=False)}"
            )
    acquisition = fields.get("acquisition_mode", {})
    if acquisition.get("value") in {
        "FullScan",
        "PRM",
        "Product-ion only",
        "MRM",
        "SRM",
        "SIM",
    }:
        reasons.append(
            "Acquisition outside the LC-MS/MS reanalysis scope: " + acquisition["value"]
        )
    if fields.get("separation", {}).get("value") != "LC-MS":
        reasons.append("Separation is not a decided LC-MS unit")
    if fields.get("ion_mode", {}).get("value") not in {
        "Positive",
        "Negative",
        "Both",
        "Switching",
    }:
        reasons.append("Ion mode is unresolved; review the Catalog evidence")
    if fields.get("untargeted", {}).get("value") in {False, "false", "False", "0"}:
        reasons.append(
            "Catalog classifies this unit as targeted, outside the untargeted reanalysis scope"
        )
    return {
        "unit_id": unit["unit_id"],
        "source_subrecord_id": unit.get("source_subrecord_id"),
        "label": unit.get("label")
        or unit.get("source_subrecord_id")
        or unit["unit_id"],
        "source_hash": unit["source_hash"],
        "classification": fields,
        "dispositions": unit["dispositions"],
        "sample_count": len(unit.get("sample_metadata") or []),
        "file_count": len(unit.get("files") or []),
        "requires_raw_preflight": acquisition.get("state") == "unknown",
        "status": "refused" if reasons else "handoff_required",
        "blocking_reasons": reasons,
        "next_action": "Review the Catalog evidence"
        if reasons
        else "Create a Catalog handoff for this unit, then pass analysis_unit_handoff_path. Class approval and existing download/run confirmations still apply.",
    }


def read_accession(repository, accession, path=None):
    c, path = _open(path)
    try:
        study = c.execute(
            "SELECT * FROM study WHERE repository=? AND accession=?",
            (repository, accession),
        ).fetchone()
        if study is None:
            raise CatalogReadError(
                f"{repository} {accession} is not in the Catalog; classify it first."
            )
        units = []
        superseded = []
        rows = c.execute(
            "SELECT unit_id FROM analysis_unit WHERE study_id=? ORDER BY source_subrecord_id,unit_id",
            (study["study_id"],),
        ).fetchall()
        evidence = {}
        # The reviewed schema may not index field evidence by unit. Scan it once per study, not once per field.
        for e in c.execute(
            "SELECT e.* FROM unit_field_evidence e JOIN analysis_unit u ON u.unit_id=e.unit_id WHERE u.study_id=?",
            (study["study_id"],),
        ):
            group = evidence.setdefault(e["unit_id"], {}).setdefault(e["field"], [])
            if len(group) < 12:
                group.append(
                    {
                        key: e[key]
                        for key in (
                            "level",
                            "source",
                            "source_field",
                            "raw_value",
                            "canonical_value",
                        )
                    }
                )
        for row in rows:
            unit = read_projected_unit(
                c, row["unit_id"], evidence.get(row["unit_id"], {})
            )
            if unit is None:
                superseded.append(row["unit_id"])
            else:
                units.append(unit_plan(unit))
        return {
            "repository": repository,
            "accession": accession,
            "title": study["title"],
            "catalog_database_path": str(path),
            "catalog_schema": 4,
            "units": units,
            "superseded_unit_ids": superseded,
            "classification_source": "Catalog unit projection (read-only)",
            "next_action": "Choose a unit and create its Catalog handoff; never run the accession as one combined input.",
        }
    finally:
        c.close()


def verify_handoff(handoff):
    """Check a frozen handoff against a configured Catalog; never remap its sample scope.

    Existing self-contained handoffs remain usable when no local Catalog was configured.
    Accession lookup always requires a Catalog; this is not a metadata-classification fallback.
    """
    if not (
        os.environ.get("MSDIAL_REPOSITORY_CATALOG")
        or load_user_settings().get("catalog_database_path")
    ):
        return None
    record = read_accession(handoff["repository"], handoff["accession"])
    unit_id = handoff["analysis_unit_id"]
    unit = next((u for u in record["units"] if u["unit_id"] == unit_id), None)
    if unit is None:
        raise CatalogReadError(
            f"Unit {unit_id} has no current projection for this accession; regenerate its Catalog handoff. No parent scope or approval is inherited."
        )
    if unit["blocking_reasons"]:
        raise CatalogReadError("; ".join(unit["blocking_reasons"]))
    for name in ("separation", "acquisition_mode", "ion_mode"):
        field = unit["classification"].get(name, {})
        previous = handoff.get(name)
        if field.get("state") == "decided" and previous not in (
            None,
            "",
            "Unknown",
            field["value"],
        ):
            raise CatalogReadError(
                f"Catalog {name}={field['value']} differs from the frozen handoff ({previous}); regenerate and review it."
            )
    return unit


class CatalogAdapter:
    def __init__(self, name, client=None):
        self.name = name

    def list_accessions(self):
        c, _ = _open()
        try:
            return [
                r[0]
                for r in c.execute(
                    "SELECT accession FROM study WHERE repository=? ORDER BY accession",
                    (self.name,),
                )
            ]
        finally:
            c.close()

    def inspect(self, accession):
        from .repository_reanalysis import RepositoryProject

        record = read_accession(self.name, accession)
        return RepositoryProject(
            repository=self.name,
            accession=accession,
            title=record["title"],
            catalog_units=record["units"],
            catalog_database_path=record["catalog_database_path"],
            sample_count=sum(u["sample_count"] for u in record["units"]),
            repository_metadata={"catalog": record},
            selection_status="unit_selection_required",
            blocking_reasons=["analysis_unit_handoff_required"],
            warnings=[
                "This accession is not one analysis. Select a Catalog unit and supply analysis_unit_handoff_path."
            ],
        )

    inspect_metadata = inspect
