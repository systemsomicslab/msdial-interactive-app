"""Synthetic split/evidence regressions; no real reader, answer or campaign runs."""

import copy
import unittest

from person_acquisition_fixture import evidence
from test_raw_metadata_preflight import _header
from test_split_key import _Unit

from msdial_app import person_acquisition as person
from msdial_app.curated_selection import curated_block
from msdial_app.raw_metadata_preflight import decide_disposition, file_key
from msdial_app.repository_reanalysis import (
    _apply_disposition,
    _summarize_raw_metadata,
    _subset_split_curated_selection,
    read_manifest,
    split_unit_by_acquisition,
    update_manifest,
)


class _PersonAcquisitionUnit(_Unit):
    def prepare(self, modes, polarities, *, requested=None, added=False, lineage=True):
        names = ["x/same.mzML", "y/same.mzML"]
        path = self.unit({name: "mzml" for name in names}, ion_mode="Unknown", declared_inputs=True)
        manifest = read_manifest(path)
        inputs = manifest["input_candidates"]
        requested = set(range(2)) if requested is None else requested
        proposals = {
            name: {"member_path": name, "acquisition_type": modes[index]}
            for index, name in enumerate(names) if index in requested
        }
        triage, digest = evidence(self.root / "triage", proposals)
        request = person.resolve_triage_request(triage, digest, self.root / "triage")
        rows = [
            {
                "row_index": 10 + index,
                "sample_id": sample["sample_id"],
                "member_path": name,
                "basis": "declared",
                "ion_mode": polarities[index],
                "acquisition_mode": modes[index],
            }
            for index, (name, sample) in enumerate(zip(names, manifest["project"]["sample_metadata"]))
        ]
        if added:
            for row in rows:
                row.update(row_index=None, added_member=True)
        block = {
            "standing": "accepted_decision",
            "path": str(self.root / "triage" / "unit-synthetic.r1.json"),
            "triage_sha256": digest,
            "sha256": digest,
            "analysis_unit_key": "unit-x",
            "catalog_analysis_unit_id": "unit-x",
            "selection_sha256": "a" * 64,
            "applied_technical": {"acquisition_mode": "Mixed", "ion_mode": "Unknown"},
            "rows_kept": [] if added else rows,
            "rows_kept_count": 0 if added else len(rows),
            "rows_dropped": [{"row_index": 99, "member_path": "FILES/dropped.mzML"}],
            "rows_dropped_count": 1,
            "admitted_from": "added_members_only" if added else "rows",
            "added_members_admitted": rows if added else [],
            "added_members_admitted_count": len(rows) if added else 0,
            person.REQUEST_FIELD: request,
        }
        manifest["project"]["repository_metadata"] = {"curated_selection": block}
        if lineage:
            manifest["input_lineage"] = {
                "rows": [
                    {"path": item, "triage_member_path": row["member_path"],
                     "triage_row_index": row["row_index"], "selected_by": "curated_selection"}
                    for item, row in zip(inputs, rows)
                ]
            }
        manifest["raw_metadata_preflight"] = {
            "summary": _summarize_raw_metadata([
                _header(item, "Unknown" if index in requested else modes[index], polarity=polarities[index])
                for index, item in enumerate(inputs)
            ])
        }
        manifest["raw_metadata_preflight"]["summary"]["coverage"] = {"complete": True, "capped": False}
        disposition = decide_disposition(manifest)
        self.assertEqual("split", disposition["disposition"], disposition)
        _apply_disposition(manifest, disposition, disposition["assignments"])
        manifest["campaign_disposition"] = {**disposition, "applied": True}
        update_manifest(path, lambda current: current.update(manifest))
        return path, copy.deepcopy(block)


class PersonAcquisitionSplitTests(_PersonAcquisitionUnit, unittest.TestCase):
    def check_children(self, path, original, *, added=False):
        split = split_unit_by_acquisition(path, confirmed=True)
        self.assertTrue(split["written"], split)
        self.assertEqual(2, len(split["parts"]))
        for part in split["parts"]:
            child = read_manifest(part["manifest_path"])
            block = curated_block(child)
            self.assertEqual(block, read_manifest(child["repository_metadata_file"])["repository_metadata"]["curated_selection"])
            inputs = child["input_candidates"]
            self.assertEqual(1, len(inputs))
            own_key = person.relative_key(
                inputs[0][len(child["input_directory"]) + 1:]
            )
            own_member = own_key
            rows = block["added_members_admitted" if added else "rows_kept"]
            self.assertEqual([own_member], [person.relative_key(row["member_path"]) for row in rows])
            self.assertEqual(len(block["rows_kept"]), block["rows_kept_count"])
            self.assertEqual(len(block["added_members_admitted"]), block["added_members_admitted_count"])
            self.assertEqual(child["project"]["analysis_unit_id"], block["analysis_unit_key"])
            self.assertEqual(
                {"ion_mode": child["project"]["ion_mode"], "acquisition_mode": child["project"]["acquisition_mode"]},
                block["applied_technical"],
            )
            for field in ("standing", "triage_sha256", "sha256", "path", "selection_sha256",
                          "catalog_analysis_unit_id", "rows_dropped", "rows_dropped_count"):
                self.assertEqual(original[field], block[field], field)
            expected = person.request_for_members(original[person.REQUEST_FIELD], [rows[0]["member_path"]])
            self.assertEqual(expected, block.get(person.REQUEST_FIELD))
            if expected:
                self.assertEqual({own_key}, set(expected["by_input"]))
            else:
                self.assertNotIn(person.REQUEST_FIELD, block)
            if not added:
                self.assertIn(rows[0]["row_index"], (10, 11))
            if child.get("input_lineage"):
                self.assertEqual(rows[0]["row_index"], child["input_lineage"]["rows"][0]["triage_row_index"])
            child["raw_metadata_preflight"] = {
                "summary": {**read_manifest(path)["raw_metadata_preflight"]["summary"],
                            "per_file": copy.deepcopy(child["header_verdicts_from_parent"])}
            }
            disposition = decide_disposition(child)
            self.assertEqual("run", disposition["disposition"], disposition)
            self.assertFalse(disposition.get("hold"), disposition)
            self.assertEqual({file_key(inputs[0])}, set(disposition["assignments"]))
            self.assertEqual("agree", disposition["curated_selection_reconciliation"]["verdict"])
            self.assertEqual([], disposition["curated_selection_reconciliation"]["kept_rows_not_inspected"])
        self.assertEqual(original, curated_block(read_manifest(path)), "parent evidence must not change")

    def test_mixed_acquisition_children_keep_only_their_own_decisions(self):
        self.check_children(*self.prepare(["DDA", "SWATH"], ["Negative", "Negative"]))

    def test_polarity_file_children_keep_only_their_own_decisions(self):
        self.check_children(*self.prepare(["DDA", "DDA"], ["Positive", "Negative"]))

    def test_header_typed_sibling_has_no_inherited_request(self):
        self.check_children(*self.prepare(["DDA", "DDA"], ["Positive", "Negative"], requested={0}))

    def test_added_member_children_keep_only_their_admitted_members(self):
        self.check_children(*self.prepare(["DDA", "SWATH"], ["Negative", "Negative"], added=True), added=True)

    def test_child_members_are_matched_without_lineage(self):
        self.check_children(*self.prepare(["DDA", "DDA"], ["Positive", "Negative"], lineage=False))

    def test_request_is_filtered_by_input_key_as_well_as_member(self):
        path, original = self.prepare(["DDA", "DDA"], ["Positive", "Negative"])
        child = read_manifest(path)
        child["input_candidates"] = child["input_candidates"][:1]
        block = curated_block(child)
        block[person.REQUEST_FIELD]["by_input"]["y/same.mzml"]["member_path"] = "x/same.mzML"
        _subset_split_curated_selection(child, {})
        self.assertEqual({"x/same.mzml"}, set(block[person.REQUEST_FIELD]["by_input"]))
        self.assertEqual(original[person.REQUEST_FIELD]["by_input"]["x/same.mzml"],
                         block[person.REQUEST_FIELD]["by_input"]["x/same.mzml"])

    def test_converted_member_uses_its_original_selection_row(self):
        path, _ = self.prepare(["DDA", "DDA"], ["Positive", "Negative"], requested={1}, lineage=False)
        child = read_manifest(path)
        source = child["input_candidates"][0]
        converted = str(self.root / "unit" / "raw" / "converted" / "same.mzML")
        child["input_candidates"] = [converted]
        _subset_split_curated_selection(child, {file_key(converted): source})
        block = curated_block(child)
        self.assertEqual(["x/same.mzML"], [row["member_path"] for row in block["rows_kept"]])
        self.assertNotIn(person.REQUEST_FIELD, block)


class PersonAcquisitionMs2EvidenceTests(_PersonAcquisitionUnit, unittest.TestCase):
    def check_evidence(self, flag, levels, expected):
        path, _ = self.prepare(["DDA", "DDA"], ["Positive", "Negative"])
        manifest = read_manifest(path)
        entry = manifest["raw_metadata_preflight"]["summary"]["per_file"][0]
        if flag == "missing":
            entry.pop("has_ms2", None)
        else:
            entry["has_ms2"] = flag
        entry["ms_levels"] = levels
        before = copy.deepcopy(entry)
        disposition = decide_disposition(manifest)
        if expected is None:
            self.assertEqual("skip", disposition["disposition"], disposition)
            self.assertTrue(disposition["hold"])
        _apply_disposition(manifest, disposition, disposition["assignments"])
        mutable = {"console_acquisition_type", "console_acquisition_basis", "person_acquisition_decision",
                   "acquisition_type", "console_processing_basis"}
        self.assertEqual({key: value for key, value in before.items() if key not in mutable},
                         {key: value for key, value in entry.items() if key not in mutable})
        if expected is None:
            self.assertNotIn("person_acquisition_decision", entry)
        else:
            self.assertEqual(expected, entry["person_acquisition_decision"]["ms2_evidence"])
            self.assertEqual("Unknown", entry["acquisition_mode"])
            self.assertIsNone(entry["header_console_acquisition_type"])

    def test_bool_ms2_proof_takes_precedence_over_levels(self):
        self.check_evidence(True, [1], "has_ms2")

    def test_absent_ms2_flag_uses_levels_without_writing_flag(self):
        self.check_evidence("missing", [1, 2], "ms_levels")

    def test_non_bool_ms2_flag_uses_wrapped_levels_without_overwriting_it(self):
        self.check_evidence("legacy", {"value": ["1", "2"]}, "ms_levels")

    def test_false_ms2_flag_cannot_be_overridden_by_levels(self):
        self.check_evidence(False, [1, 2], None)
