"""Approved acquisition inputs may not disappear through pre-decision exclusions."""

import copy
import tempfile
import unittest
from pathlib import Path

from person_acquisition_fixture import evidence
from test_raw_metadata_preflight import _header, _unit

from msdial_app import person_acquisition as person
from msdial_app.raw_metadata_preflight import decide_disposition, file_key
from msdial_app.repository_reanalysis import _summarize_raw_metadata, read_manifest


class PersonAcquisitionEarlyRefusalTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.unit_count = 0

    def unit(self, names, *, requested=(0,), mobility=(), formats=None):
        self.unit_count += 1
        root = self.root / str(self.unit_count)
        path, _stub, files = _unit(root / "unit", names, acquisition="DDA")
        manifest = read_manifest(path)
        rows = [
            {"row_index": index, "member_path": item.name, "acquisition_mode": "DDA",
             "ion_mode": "Negative", "basis": "declared"}
            for index, item in enumerate(files)
        ]
        proposals = {
            item.name: {"member_path": item.name, "acquisition_type": "DDA"}
            for index, item in enumerate(files) if index in requested
        }
        base = {"schema": "msdial-unit-triage.v2", "accession": "ST-SYNTHETIC",
                "unit_id": "unit-synthetic", "rows": rows, "flags": []}
        triage, digest = evidence(root / "triage", proposals, base)
        request = person.resolve_triage_request(triage, digest, root / "triage")
        manifest["project"]["repository_metadata"] = {"curated_selection": {
            "standing": "accepted_decision", "triage_sha256": digest,
            "rows_kept": rows, "rows_kept_count": len(rows), person.REQUEST_FIELD: request,
        }}
        manifest["input_lineage"] = {
            "rows": [{"path": str(item), "triage_member_path": item.name} for item in files],
        }
        summary = _summarize_raw_metadata([
            _header(str(item), "Unknown" if index in requested else "DDA", mobility=index in mobility)
            for index, item in enumerate(files)
        ])
        summary["coverage"] = {"complete": True, "capped": False}
        for index, entry in enumerate(summary["per_file"]):
            if index in (formats or {}):
                entry["format"] = formats[index]
        manifest["raw_metadata_preflight"] = {"summary": summary}
        return manifest, files

    def assert_held(self, manifest, expected):
        before = copy.deepcopy(manifest)
        result = decide_disposition(manifest)
        self.assertEqual("skip", result["disposition"], result)
        self.assertIs(True, result.get("hold"), result)
        self.assertEqual({}, result["assignments"])
        self.assertIn("person_acquisition_decision_refused", result["reasons"])
        self.assertEqual({}, result[person.RESULT_FIELD]["by_input"])
        refusals = result[person.RESULT_FIELD]["refused"]
        self.assertEqual(len(expected), len(refusals))
        for path, reason in expected:
            refusal = next(item for item in refusals if item["input_key"] == person.relative_key(path.name))
            self.assertEqual("person_acquisition_input_excluded", refusal["reason"])
            self.assertEqual(reason, refusal["exclusion_reason"])
            self.assertEqual(str(path), refusal["path"])
            self.assertIn({"path": str(path), "reason": reason}, [
                {"path": item["path"], "reason": item["reason"]} for item in result["excluded_inputs"]
            ])
        self.assertEqual(before, manifest, "decision must not rewrite headers, inputs or approved evidence")
        self.assertEqual(manifest["project"]["repository_metadata"]["curated_selection"][person.REQUEST_FIELD],
                         result[person.REQUEST_FIELD])
        return result

    def test_requested_header_mobility_holds_the_whole_unit(self):
        manifest, files = self.unit(["A.mzML", "B.mzML"], mobility=(0,))
        self.assert_held(manifest, [(files[0], "ion_mobility_out_of_scope")])

    def test_requested_mobility_format_holds_without_a_mobility_header_flag(self):
        manifest, files = self.unit(["A.mzML", "B.mzML"], formats={0: "bruker_tdf"})
        self.assert_held(manifest, [(files[0], "ion_mobility_out_of_scope")])

    def test_requested_wiff_missing_companion_holds_and_retains_companion_name(self):
        manifest, files = self.unit(["A.wiff", "B.mzML"])
        result = self.assert_held(manifest, [(files[0], "vendor_companion_missing")])
        self.assertEqual("A.wiff.scan", result[person.RESULT_FIELD]["refused"][0]["companion"])

    def test_requested_unconverted_formats_hold_the_whole_unit(self):
        for name in ("A.mzXML", "A.mzdata", "A.mzdata.xml"):
            with self.subTest(name=name):
                manifest, files = self.unit([name, "B.mzML"])
                self.assert_held(manifest, [(files[0], "conversion_required")])

    def test_multiple_early_exclusions_report_every_requested_input(self):
        manifest, files = self.unit(["A.mzML", "B.wiff", "C.mzML"], requested=(0, 1), mobility=(0,))
        self.assert_held(manifest, [(files[0], "ion_mobility_out_of_scope"),
                                    (files[1], "vendor_companion_missing")])

    def test_later_product_ion_only_filter_cannot_shrink_the_accepted_unit(self):
        manifest, files = self.unit(["A.mzML", "B.mzML"])
        manifest["raw_metadata_preflight"]["summary"]["per_file"][0]["has_ms1"] = False
        self.assert_held(manifest, [(files[0], "acquisition_out_of_scope:product_ion_only")])

    def test_later_polarity_filter_cannot_shrink_the_accepted_unit(self):
        manifest, files = self.unit(["A.mzML", "B.mzML"])
        manifest["raw_metadata_preflight"]["summary"]["per_file"][0]["polarity"] = "PolaritySwitching"
        self.assert_held(manifest, [(files[0], "polarity_switching")])

    def test_an_uninspected_co_member_does_not_hide_the_early_refusal(self):
        manifest, files = self.unit(["A.mzML", "B.mzML"], mobility=(0,))
        manifest["raw_metadata_preflight"]["summary"]["per_file"].pop()
        self.assert_held(manifest, [(files[0], "ion_mobility_out_of_scope")])

    def test_without_a_request_early_exclusions_keep_the_existing_baseline(self):
        for name, mobility in (("A.mzML", (0,)), ("A.wiff", ()), ("A.mzXML", ())):
            with self.subTest(name=name):
                manifest, files = self.unit([name, "B.mzML"], mobility=mobility)
                manifest["project"]["repository_metadata"]["curated_selection"].pop(person.REQUEST_FIELD)
                result = decide_disposition(manifest)
                self.assertEqual("run", result["disposition"], result)
                self.assertFalse(result.get("hold"), result)
                self.assertEqual({file_key(str(files[1]))}, set(result["assignments"]))
                self.assertNotIn(person.RESULT_FIELD, result)

    def test_an_unrequested_early_exclusion_does_not_refuse_the_requested_co_member(self):
        manifest, files = self.unit(["A.wiff", "B.mzML"], requested=(1,))
        result = decide_disposition(manifest)
        self.assertEqual("run", result["disposition"], result)
        self.assertFalse(result.get("hold"), result)
        self.assertEqual({file_key(str(files[1]))}, set(result["assignments"]))
        self.assertEqual([], result[person.RESULT_FIELD]["refused"])
        self.assertEqual(person.BASIS, result["assignments"][file_key(str(files[1]))]["basis"])

    def test_restoring_the_companion_releases_the_same_request(self):
        manifest, files = self.unit(["A.wiff", "B.mzML"])
        self.assert_held(manifest, [(files[0], "vendor_companion_missing")])
        files[0].with_suffix(".wiff.scan").write_bytes(b"synthetic companion")
        result = decide_disposition(manifest)
        self.assertEqual("run", result["disposition"], result)
        self.assertFalse(result.get("hold"), result)
        self.assertEqual({file_key(str(item)) for item in files}, set(result["assignments"]))
        self.assertEqual([], result[person.RESULT_FIELD]["refused"])


if __name__ == "__main__":
    unittest.main()
