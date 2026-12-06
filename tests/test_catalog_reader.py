import gzip
from contextlib import closing
import hashlib
import json
import os
import sqlite3
import tempfile
import unittest
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from msdial_app import catalog_reader as reader
from msdial_app.repository_reanalysis import (
    CATALOG_ADAPTERS as ADAPTERS,
    EligibilityPolicy,
    evaluate_eligibility,
)


class CatalogTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "catalog.sqlite"
        with closing(sqlite3.connect(self.path)) as c, c:
            c.executescript("""
                CREATE TABLE schema_info(version INTEGER); INSERT INTO schema_info VALUES(4);
                CREATE TABLE study(study_id TEXT, repository TEXT, accession TEXT, title TEXT);
                INSERT INTO study VALUES('s','metabolomics_workbench','ST000001','Mixed study');
                CREATE TABLE analysis_unit(unit_id TEXT,study_id TEXT,source_subrecord_id TEXT);
                CREATE TABLE source_blob(source_hash TEXT,encoding TEXT,payload BLOB);
                CREATE TABLE unit_projection(unit_id TEXT,source_hash TEXT);
                CREATE TABLE unit_classification(unit_id TEXT,field TEXT,value TEXT,state TEXT,
                    level TEXT,rule_version TEXT,candidates_json TEXT,conflicts_json TEXT);
                CREATE TABLE unit_field_evidence(unit_id TEXT,field TEXT,level TEXT,source TEXT,
                    source_field TEXT,raw_value TEXT,canonical_value TEXT);
                CREATE TABLE unit_disposition(unit_id TEXT,code TEXT,scope TEXT,details_json TEXT);
            """)
        self.add_unit("dda", "DDA", 48)
        self.env = patch.dict(os.environ, {"MSDIAL_REPOSITORY_CATALOG": str(self.path)})
        self.env.start()
        self.addCleanup(self.env.stop)

    def add_unit(self, name, acquisition, count, *, state="decided", disposition=None):
        unit = {
            "source_subrecord_id": name,
            "sample_metadata": [{} for _ in range(count)],
            "files": [],
        }
        data = json.dumps(unit, sort_keys=True).encode()
        digest = hashlib.sha256(data).hexdigest()
        with closing(sqlite3.connect(self.path)) as c, c:
            c.execute("INSERT INTO analysis_unit VALUES(?,?,?)", (name, "s", name))
            c.execute(
                "INSERT INTO source_blob VALUES(?,?,?)",
                (digest, "gzip-json-v1", gzip.compress(data)),
            )
            c.execute("INSERT INTO unit_projection VALUES(?,?)", (name, digest))
            for key, value in {
                "separation": "LC-MS",
                "ion_mode": "Positive",
                "chromatography": "HILIC",
                "acquisition_mode": acquisition,
            }.items():
                field_state = state if key == "acquisition_mode" else "decided"
                candidates = (
                    [{"value": "DDA"}, {"value": "DIA"}]
                    if field_state == "contested"
                    else []
                )
                c.execute(
                    "INSERT INTO unit_classification VALUES(?,?,?,?,?,?,?,?)",
                    (
                        name,
                        key,
                        value,
                        field_state,
                        "sample_factor",
                        "test-v1",
                        json.dumps(candidates),
                        "[]",
                    ),
                )
            if disposition:
                c.execute(
                    "INSERT INTO unit_disposition VALUES(?,?,?,?)",
                    (
                        name,
                        disposition,
                        "execution",
                        '{"reason":"non-CID fragmentation"}',
                    ),
                )

    def test_decided_units_are_separate_and_never_run_as_an_accession(self):
        from msdial_app.repository_reanalysis import RepositoryProject
        self.assertEqual(list(RepositoryProject.__dataclass_fields__)[12], "ion_mode")
        self.add_unit("ms1", "FullScan", 236)
        self.add_unit("dia", "DIA", 36)
        before = hashlib.sha256(self.path.read_bytes()).hexdigest()
        project = ADAPTERS["metabolomics_workbench"]().inspect("ST000001")
        plans = {u["unit_id"]: u for u in project.catalog_units}
        self.assertEqual(
            {k: v["sample_count"] for k, v in plans.items()},
            {"dda": 48, "dia": 36, "ms1": 236},
        )
        self.assertEqual(
            plans["dda"]["classification"]["chromatography"]["value"], "HILIC"
        )
        self.assertEqual(plans["dda"]["status"], "handoff_required")
        self.assertEqual(plans["ms1"]["status"], "refused")
        self.assertEqual(
            evaluate_eligibility(project, EligibilityPolicy()).selection_status,
            "unit_selection_required",
        )
        self.assertFalse(project.eligible)
        self.assertEqual(hashlib.sha256(self.path.read_bytes()).hexdigest(), before)
        c, _ = reader._open(self.path)
        self.addCleanup(c.close)
        with self.assertRaises(sqlite3.OperationalError):
            c.execute("DELETE FROM study")

    def test_contested_evidence_and_dispositions_refuse_but_unknown_acquisition_allows_preflight(
        self,
    ):
        self.add_unit("conflict", "Unknown", 1, state="contested")
        self.add_unit("unknown", "Unknown", 1, state="unknown")
        self.add_unit("noncid", "DIA", 1, disposition="non_cid")
        plans = {
            u["unit_id"]: u
            for u in reader.read_accession("metabolomics_workbench", "ST000001")[
                "units"
            ]
        }
        self.assertIn("DDA, DIA", plans["conflict"]["blocking_reasons"][0])
        self.assertEqual(plans["noncid"]["status"], "refused")
        self.assertIn("non-CID", " ".join(plans["noncid"]["blocking_reasons"]))
        self.assertEqual(plans["unknown"]["status"], "handoff_required")
        self.assertTrue(plans["unknown"]["requires_raw_preflight"])

    def test_not_in_catalog_and_old_schema_refuse_without_fallback_or_migration(self):
        with self.assertRaisesRegex(
            reader.CatalogReadError, "not in the Catalog; classify it first"
        ):
            reader.read_accession("metabolomics_workbench", "ST404")
        with closing(sqlite3.connect(self.path)) as c, c:
            c.execute("UPDATE schema_info SET version=3")
        before = self.path.read_bytes()
        with self.assertRaisesRegex(reader.CatalogReadError, "No migration"):
            reader.read_accession("metabolomics_workbench", "ST000001")
        self.assertEqual(self.path.read_bytes(), before)

    def test_missing_path_and_projection_corruption_are_explicit_errors(self):
        with (
            patch.dict(os.environ, {"MSDIAL_REPOSITORY_CATALOG": ""}),
            patch.object(reader, "load_user_settings", return_value={}),
        ):
            with self.assertRaisesRegex(
                reader.CatalogReadError, "Configure catalog_database_path"
            ):
                reader.configured_catalog_path()
        with closing(sqlite3.connect(self.path)) as c, c:
            c.execute("UPDATE source_blob SET payload=?", (gzip.compress(b"{}"),))
        with self.assertRaisesRegex(reader.CatalogReadError, "checksum"):
            reader.read_accession("metabolomics_workbench", "ST000001")

    def test_mcp_plan_lists_units_and_stops_before_download_or_class_inference(self):
        from msdial_app import mcp_server

        project = ADAPTERS["metabolomics_workbench"]().inspect("ST000001").as_dict()
        from msdial_app.repository_metadata import metadata_workspace

        with patch.object(
            mcp_server,
            "_repository_inspection",
            return_value=(project, metadata_workspace(project)),
        ):
            result = mcp_server.msdial_repository_reanalysis_plan(
                "metabolomics_workbench",
                "ST000001",
                str(Path(self.directory.name) / "analysis"),
            )
        self.assertEqual(result["status"], "unit_selection_required")
        self.assertFalse(result["download"]["ready"])
        self.assertEqual(result["units"][0]["unit_id"], "dda")

    def test_configured_catalog_does_not_allow_old_handoffs_to_bypass_current_dispositions(
        self,
    ):
        self.add_unit("noncid", "DIA", 1, disposition="non_cid")
        handoff = {
            "repository": "metabolomics_workbench",
            "accession": "ST000001",
            "analysis_unit_id": "noncid",
        }
        with self.assertRaisesRegex(reader.CatalogReadError, "non_cid"):
            reader.verify_handoff(handoff)
        handoff["analysis_unit_id"] = "superseded-parent"
        with self.assertRaisesRegex(reader.CatalogReadError, "No parent scope"):
            reader.verify_handoff(handoff)

    def test_backend_endpoint_reads_catalog_and_reports_missing_accessions_as_a_user_error(
        self,
    ):
        from msdial_app import server

        backend = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        thread = threading.Thread(target=backend.serve_forever, daemon=True)
        thread.start()
        try:

            def request(accession):
                body = json.dumps(
                    {"repository": "workbench", "accession": accession}
                ).encode()
                return urllib.request.urlopen(
                    urllib.request.Request(
                        f"http://127.0.0.1:{backend.server_port}/api/repository/metadata/inspect",
                        data=body,
                        headers={"Content-Type": "application/json"},
                    ),
                    timeout=10,
                )

            with request("ST000001") as response:
                result = json.load(response)
            self.assertEqual(result["workspace"]["catalog_units"][0]["unit_id"], "dda")
            with self.assertRaises(urllib.error.HTTPError) as caught:
                request("ST404")
            with caught.exception as error:
                self.assertEqual(error.code, 400)
                self.assertIn(
                    "not in the Catalog; classify it first", error.read().decode()
                )
        finally:
            backend.shutdown()
            backend.server_close()
            thread.join(timeout=5)


if __name__ == "__main__":
    unittest.main()
