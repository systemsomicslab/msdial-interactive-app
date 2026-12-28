"""A person's acquisition decision for a file the lease converted from mzXML to mzML.

The decision names the input as it is on disk (../converted/POS/Run_A.mzML) and the approved archive member
(POS/Run_A.mzXML). The recorded conversion ties the two. Synthetic files and answers only; no real extractor,
answer, Console or campaign runs. The gate test runs the reanalysis gate's own script where it is on this machine.
"""

import copy
import csv
import hashlib
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

import test_curated_selection as fixtures
from person_acquisition_fixture import evidence
from test_mzxml_conversion import dda_32
from test_raw_metadata_preflight import _APPROVAL, _Extractor, _PinnedExtractor

from msdial_app import curated_selection as cs
from msdial_app import mcp_server, workflow
from msdial_app import person_acquisition as person
from msdial_app import repository_reanalysis as rr
from msdial_app.archives import ExtractionLimits
from msdial_app.raw_metadata_preflight import decide_disposition, targeted_method_words

UNIT = "AN-SYN-POS"
MEMBERS = [
    ("POS/Run_A.mzXML", "positive", "sample", "A"),
    ("POS/Run_B.mzXML", "positive", "sample", "B"),
    ("NEG/Run_A.mzXML", "negative", "sample", "A2"),
    ("NEG/Run_C.mzXML", "negative", "sample", "C2"),
]
ARCHIVE_BYTES = fixtures._zip({path: dda_32() for path, *_rest in MEMBERS})
KEYS = ["../converted/pos/run_a.mzml", "../converted/pos/run_b.mzml"]
GATE = Path(
    os.environ.get("MSDIAL_REANALYSIS_GATE")
    or "D:\\13_MSDIAL_Public_Reanalysis\\code\\scripts\\verify-run-invariants.py"
)


class _ConvertedUnit(fixtures._Files):
    """An approved unit of two mzXML members of one archive, leased (and so converted) as a campaign leases it."""

    def setUp(self) -> None:
        super().setUp()
        for patcher in (
            patch.multiple(fixtures, MEMBERS=MEMBERS, ARCHIVE_BYTES=ARCHIVE_BYTES),
            patch.object(rr, "LEASE_EXTRACTION_LIMITS", ExtractionLimits(reserve_bytes=0)),
            patch.dict(os.environ, {"LOCALAPPDATA": str(self.root / "config"), "APPDATA": str(self.root / "config")}),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.extractor = _PinnedExtractor.make(self.root / "build")

    def lease(self, types=("DDA", "DDA"), untargeted=True, repository_mode="DDA", handoff_text=None) -> Path:
        handoff = fixtures._handoff(unit_id=UNIT, ion_mode="Positive")
        handoff["technical_settings"].update(untargeted=untargeted, acquisition_mode=repository_mode)
        handoff.update(handoff_text or {})
        handoff["files"][0]["checksum"] = hashlib.md5(ARCHIVE_BYTES).hexdigest()
        handoff_path = self.write("handoffs/handoff.json", handoff)
        sha = hashlib.sha256(handoff_path.read_bytes()).hexdigest()
        base = fixtures._triage(sha, [0, 1], unit_id=UNIT, schema="msdial-unit-triage.v2")
        for row, value in zip(base["rows"], types):
            row["acquisition_mode"] = value
        proposals = {
            key: {"member_path": MEMBERS[index][0], "acquisition_type": types[index]} for index, key in enumerate(KEYS)
        }
        directory = self.root / "triage"
        triage, digest = evidence(directory, proposals, base)
        self.request = person.resolve_triage_request(triage, digest, directory)
        approval = fixtures.AnApprovedManifestMustCarryTheTriage.approval(self, {
            "unit_id": UNIT, "curated_selection": {"triage_sha256": digest, person.REQUEST_FIELD: self.request},
        })
        context = mcp_server._curated_selection_context(
            str(directory / f"{UNIT}.r1.json"), handoff, str(handoff_path), campaign_authorization_path=str(approval)
        )
        project, _ = mcp_server._project_from_analysis_unit_handoff(handoff, curated_selection=context)
        typed = rr.project_from_dict(project)
        typed.eligible, typed.selection_status, typed.blocking_reasons = True, "eligible", []
        lease = rr.create_download_lease(
            typed, self.root / "ws", 10**9, client=fixtures._Client({fixtures.ARCHIVE_URL: ARCHIVE_BYTES}),
            campaign_authorization={**_APPROVAL, "unit_id": UNIT},
        )
        path = Path(lease["manifest_path"])
        manifest = rr.read_manifest(path)
        self.assertEqual("prepared", manifest["status"], manifest.get("download_failure"))
        self.assertEqual(["Run_A.mzML", "Run_B.mzML"], [Path(item).name for item in manifest["input_candidates"]])
        return path

    def preflight(self, path: Path, **header) -> dict:
        header = {"method": "Unknown", "polarity": "Positive", **header}
        fake = _Extractor({"Run_A.mzML": header, "Run_B.mzML": header})
        with patch("msdial_app.repository_reanalysis.subprocess.run", side_effect=fake):
            return rr.run_raw_metadata_preflight(path, self.extractor)

    def prepare(self, path: Path) -> dict:
        with patch.object(mcp_server, "_request_json", side_effect=AssertionError("no backend")):
            prepared = mcp_server.msdial_prepare_repository_reanalysis(hierarchy=[], confirmed=True, manifest_path=str(path))
        self.assertTrue(prepared["prepared"], prepared)
        return prepared


class APersonsDecisionReachesTheConvertedFile(_ConvertedUnit):
    def test_the_lease_names_the_member_each_converted_file_came_from(self) -> None:
        rows = rr.read_manifest(self.lease())["input_lineage"]["rows"]
        self.assertEqual(["converted", "converted"], [row["kind"] for row in rows])
        self.assertEqual([("curated_selection", index, MEMBERS[index][0]) for index in (0, 1)],
                         [(row["selected_by"], row.get("triage_row_index"), row.get("triage_member_path")) for row in rows])

    def test_the_unit_runs_from_preflight_to_the_prepared_run(self) -> None:
        path = self.lease()

        manifest = self.preflight(path)

        disposition = manifest["campaign_disposition"]
        self.assertEqual("run", disposition["disposition"], disposition)
        self.assertEqual([], disposition[person.RESULT_FIELD]["refused"])
        self.assertEqual(self.request["by_input"], disposition[person.RESULT_FIELD]["by_input"])
        self.assertEqual(self.request, disposition[person.REQUEST_FIELD])
        self.assertEqual("agree", disposition["curated_selection_reconciliation"]["verdict"])
        self.assertEqual(("preflight_passed", True), (manifest["status"], manifest["execution_allowed"]))
        for key, entry in zip(KEYS, manifest["raw_metadata_preflight"]["summary"]["per_file"]):
            self.assertEqual(("Unknown", "DDA", person.BASIS), (
                entry["acquisition_mode"], entry["console_acquisition_type"], entry["console_acquisition_basis"]))
            self.assertEqual(key, entry["person_acquisition_decision"]["input_key"])

        prepared = self.prepare(path)

        with open(prepared["input_path"], encoding="utf-8-sig", newline="") as handle:
            written = list(csv.DictReader(handle))
        self.assertEqual(["Run_A", "Run_B"], [Path(row["file_path"]).stem for row in written])
        self.assertEqual({"converted"}, {Path(row["file_path"]).parent.parent.name for row in written})
        self.assertEqual(["DDA", "DDA"], [row["acquisition_type"] for row in written])
        manifest = rr.read_manifest(path)
        self.assertEqual(["DDA", "DDA"], [row["acquisition_type"] for row in manifest["input_lineage"]["rows"]])
        gate = rr.evaluate_repository_execution_gate({
            "repository_run_manifest": str(path), "output_root": prepared["output_root"], "ion_mode": "Positive",
            "files": workflow.read_analysis_csv(Path(prepared["input_path"]))["files"],
        })
        self.assertEqual([], gate["blockers"], gate)
        projection = cs.replay_projection(manifest)
        self.assertEqual([MEMBERS[0][0], MEMBERS[1][0]], [item["member"] for item in projection["inputs"]])

    @unittest.skipUnless(
        GATE.is_file() and (GATE.parent / "campaign" / "person_acquisition.py").is_file(),
        "no reanalysis gate that reads a person's acquisition decision is on this machine",
    )
    def test_the_gate_reads_the_decision_of_each_converted_file(self) -> None:
        path = self.lease()
        self.preflight(path)
        self.prepare(path)
        completed = subprocess.run(
            [sys.executable, str(GATE), rr.read_manifest(path)["workspace"], "--stage", "before-production", "--json"],
            capture_output=True, text=True, encoding="utf-8", check=False,
        )
        checks = {check["check_id"]: check for check in json.loads(completed.stdout)["checks"]}
        # A person's decision is a WARN that names it, never a PASS.
        self.assertEqual("warn", checks["ACQ-1"]["status"], checks["ACQ-1"]["detail"])
        self.assertIn(person.RULE, checks["ACQ-1"]["detail"])
        # PKH-1 waits for the peak-count diagnostic, the step after this one.
        self.assertEqual([], [(key, check["detail"]) for key, check in checks.items()
                              if check["status"] == "fail" and key != "PKH-1"])

    def test_a_unit_leased_before_the_member_was_named_is_read_through_its_conversion(self) -> None:
        path = self.lease()

        def untag(current: dict) -> None:
            for row in current["input_lineage"]["rows"]:
                row["selected_by"] = "curated_selection_unmatched"
                row.pop("triage_member_path", None)
                row.pop("triage_row_index", None)

        rr.update_manifest(path, untag)
        self.assertEqual("run", self.preflight(path)["campaign_disposition"]["disposition"])

    def test_each_part_of_a_split_unit_keeps_the_decision_of_its_converted_file(self) -> None:
        path = self.lease(types=("DDA", "SWATH"))
        self.assertEqual("split", self.preflight(path)["campaign_disposition"]["disposition"])

        split = rr.split_unit_by_acquisition(path, confirmed=True)

        self.assertTrue(split["written"], split)
        parts = {part["acquisition_mode"]: Path(part["manifest_path"]) for part in split["parts"]}
        self.assertEqual({"DDA", "DIA"}, set(parts))
        for index, mode in enumerate(("DDA", "DIA")):
            manifest = self.preflight(parts[mode])
            disposition = manifest["campaign_disposition"]
            self.assertEqual("run", disposition["disposition"], disposition)
            self.assertEqual({KEYS[index]}, set(disposition[person.RESULT_FIELD]["by_input"]))
            self.assertEqual([MEMBERS[index][0]], [row["member_path"] for row in cs.curated_block(manifest)["rows_kept"]])
            self.prepare(parts[mode])


class UntargetedFollowsAPersonsDecisionOnlyWhereTheRepositoryLeavesItOpen(_ConvertedUnit):
    """In a curated unit the triage's acquisition mode replaces the repository's. The repository's own is what counts."""

    def decided(self, **options) -> dict:
        self.root = self.base_root / f"unit-{len(list(self.base_root.glob('unit-*')))}"
        self.root.mkdir()
        manifest = self.preflight(self.lease(**options))
        self.assertEqual("DDA", manifest["campaign_disposition"]["declared"]["acquisition_mode"], "the triage's")
        return manifest

    def setUp(self) -> None:
        super().setUp()
        self.base_root = self.root

    def test_it_is_inferred_and_recorded_where_the_repository_says_nothing_of_a_targeted_method(self) -> None:
        for mode in ("Unknown", "", None, "DDA", "DIA", "AIF", "SWATH", "FullScan"):
            with self.subTest(repository_mode=mode):
                manifest = self.decided(untargeted=None, repository_mode=mode)
                disposition = manifest["campaign_disposition"]
                self.assertEqual("run", disposition["disposition"], disposition)
                self.assertIs(True, manifest["project"]["untargeted"])
                self.assertIn("untargeted_inferred_from_person_decided_acquisition", disposition["warnings"])
                self.assertNotIn("untargeted_inferred_from_headers", disposition["warnings"])
                self.assertEqual(
                    {"basis": "person_decided_acquisition", "person_decided_inputs": 2, "header_typed_inputs": 0,
                     "repository_acquisition_mode": mode or "",
                     "rule": "untargeted_inferred_from_person_decided_acquisition"},
                    disposition["untargeted_inference"],
                )

    def test_it_is_never_inferred_over_a_targeted_or_unknown_name_the_repository_gives(self) -> None:
        for mode in ("PRM", "mrm", "SRM", "SIM", "Targeted", "Pseudo-targeted MRM", "Scheduled MRM / DDA", "sMRM",
                     "Parallel reaction monitoring", "Something else"):
            with self.subTest(repository_mode=mode):
                manifest = self.decided(untargeted=None, repository_mode=mode)
                disposition = manifest["campaign_disposition"]
                self.assertEqual(("skip", ["untargeted_unresolved"]),
                                 (disposition["disposition"], disposition["reasons"]), disposition)
                self.assertTrue(any(mode in line for line in disposition["detail"]), disposition["detail"])
                self.assertNotIn("untargeted_inference", disposition)
                self.assertIsNone(manifest["project"]["untargeted"])
                self.assertFalse(manifest["execution_allowed"])

    def test_it_is_never_inferred_where_the_studys_own_text_names_a_targeted_method(self) -> None:
        """The Catalog gives no PRM study the mode PRM: it writes Unknown, and only the text says what the study is."""
        for text, word in (
            ({"title": "Targeted quantification of eicosanoids by PRM"}, "Targeted"),
            ({"description": "Samples were analysed by parallel-reaction monitoring."}, "parallel-reaction monitoring"),
            ({"unit_attributes": {"ms method": {"type": ["LC-MS/MS (dMRM)"]}}}, "dMRM"),
        ):
            with self.subTest(text=text):
                manifest = self.decided(untargeted=None, repository_mode="Unknown", handoff_text=text)
                disposition = manifest["campaign_disposition"]
                self.assertEqual(("skip", ["untargeted_unresolved"]),
                                 (disposition["disposition"], disposition["reasons"]), disposition)
                self.assertTrue(any(word in line for line in disposition["detail"]), disposition["detail"])
                self.assertNotIn("untargeted_inference", disposition)
        manifest = self.decided(untargeted=None, repository_mode="Unknown",
                                handoff_text={"title": "Untargeted profiling", "description": "NIST SRM 1950 plasma"})
        self.assertEqual("run", manifest["campaign_disposition"]["disposition"])

    def test_the_words_that_name_a_targeted_method(self) -> None:
        def words(text):
            return targeted_method_words({"title": text, "description": None})

        for text in ("Targeted lipidomics", "a semi-targeted assay", "Pseudotargeted metabolomics", "widely targeted",
                     "<p>targeted</p>", "PRM", "LC-MRM/MS", "sMRM", "SRM transitions", "tSIM", "SRMs",
                     "selected ion monitoring", "Multiple\u2010Reaction\u2010Monitoring", "targeted and untargeted"):
            with self.subTest(text=text):
                self.assertTrue(words(text), text)
        for text in ("", "Untargeted metabolomics", "non-targeted LC-MS", "non\u2011targeted", "nontargeted", "NIST SRM 1950",
                     "SRM-1950 plasma", "a similar primary sample", "simultaneous", "the target tissue", "not targeted"):
            with self.subTest(text=text):
                self.assertEqual([], words(text), text)
        self.assertEqual([], targeted_method_words(None))

    def test_what_the_repository_does_say_stands(self) -> None:
        disposition = self.decided(untargeted=False)["campaign_disposition"]
        self.assertEqual(("exclude", ["targeted_out_of_scope"]), (disposition["disposition"], disposition["reasons"]))
        disposition = self.decided(untargeted=True)["campaign_disposition"]
        self.assertEqual("run", disposition["disposition"])
        self.assertNotIn("untargeted_inference", disposition)

    def test_each_part_of_a_split_unit_is_inferred_by_the_same_rule(self) -> None:
        path = self.lease(types=("DDA", "SWATH"), untargeted=None, repository_mode="Unknown")
        self.assertEqual("split", self.preflight(path)["campaign_disposition"]["disposition"])
        for part in rr.split_unit_by_acquisition(path, confirmed=True)["parts"]:
            disposition = self.preflight(Path(part["manifest_path"]))["campaign_disposition"]
            self.assertEqual("run", disposition["disposition"], disposition)
            self.assertEqual("person_decided_acquisition", disposition["untargeted_inference"]["basis"])


class OnlyTheRecordedConversionNamesTheMember(_ConvertedUnit):
    """Every other tie between a converted file and an approved member stays refused, with the whole unit held."""

    def setUp(self) -> None:
        super().setUp()
        path = self.lease()
        self.preflight(path)
        self.manifest = rr.read_manifest(path)

    def refused(self, manifest: dict, reason: str, key: str = KEYS[0]) -> None:
        disposition = decide_disposition(manifest)
        self.assertEqual("skip", disposition["disposition"], disposition)
        self.assertTrue(disposition["hold"])
        self.assertEqual({}, disposition["assignments"])
        self.assertIn("person_acquisition_decision_refused", disposition["reasons"])
        self.assertIn({"input_key": key, "reason": reason}, disposition[person.RESULT_FIELD]["refused"])

    @staticmethod
    def untag(manifest: dict) -> None:
        for row in manifest["input_lineage"]["rows"]:
            row.pop("triage_member_path", None)

    @staticmethod
    def rows_and_records(manifest: dict):
        return zip(manifest["input_lineage"]["rows"], manifest["input_conversions"]["records"])

    def convert_from(self, manifest: dict, index: int, member: str) -> None:
        source = str(Path(manifest["input_directory"]) / member)
        row, record = list(self.rows_and_records(manifest))[index]
        row["source"]["conversion"]["source_path"] = source
        record["source"]["path"] = source

    def test_the_unit_as_leased_is_accepted(self) -> None:
        self.assertEqual("run", decide_disposition(self.manifest)["disposition"])

    def test_without_a_recorded_conversion_the_name_is_not_enough(self) -> None:
        for tagged in (True, False):
            with self.subTest(tagged=tagged):
                manifest = copy.deepcopy(self.manifest)
                for row in manifest["input_lineage"]["rows"]:
                    row["source"] = {}
                manifest.pop("input_conversions")
                if not tagged:
                    self.untag(manifest)
                self.refused(manifest, "person_acquisition_conversion_not_recorded")

    def test_a_failed_conversion_ties_nothing(self) -> None:
        manifest = copy.deepcopy(self.manifest)
        for row, record in self.rows_and_records(manifest):
            row["source"] = {}
            record["status"] = "failed"
        self.refused(manifest, "person_acquisition_conversion_not_recorded")

    def test_a_conversion_recorded_as_failed_or_not_at_all_ties_nothing_whatever_the_lineage_row_says(self) -> None:
        manifest = copy.deepcopy(self.manifest)
        manifest["input_conversions"]["records"][0]["status"] = "failed"
        self.refused(manifest, "person_acquisition_conversion_not_recorded")
        del manifest["input_conversions"]["records"][0]
        self.refused(manifest, "person_acquisition_conversion_not_recorded")
        del manifest["input_conversions"]
        self.refused(manifest, "person_acquisition_conversion_not_recorded")
        # A split part has no records of its own: its parent's lineage rows, which say that the mzML was validated.
        manifest["split_from"] = {"manifest_path": "parent"}
        self.assertEqual("run", decide_disposition(manifest)["disposition"])
        manifest["input_lineage"]["rows"][0]["source"]["conversion"]["validation"]["status"] = "failed"
        self.refused(manifest, "person_acquisition_conversion_not_recorded")

    def test_a_source_that_leaves_the_data_root_by_its_path_is_refused(self) -> None:
        manifest = copy.deepcopy(self.manifest)
        self.convert_from(manifest, 0, "../other/POS/Run_A.mzXML")
        self.refused(manifest, "person_acquisition_input_member_mismatch")
        self.convert_from(manifest, 0, "NEG/../POS/Run_A.mzXML")
        self.assertEqual("run", decide_disposition(manifest)["disposition"], "the same file under another spelling")

    def test_a_converted_file_that_does_not_lie_where_its_source_is_written_is_refused(self) -> None:
        manifest = copy.deepcopy(self.manifest)
        self.convert_from(manifest, 0, "copy1/POS/Run_A.mzXML")
        self.refused(manifest, "person_acquisition_input_member_mismatch")

    def test_a_file_converted_from_another_member_is_refused(self) -> None:
        for member in ("POS/Run_B.mzXML", "NEG/Run_A.mzXML", "Run_A.mzXML"):
            for tagged in (True, False):
                with self.subTest(member=member, tagged=tagged):
                    manifest = copy.deepcopy(self.manifest)
                    self.convert_from(manifest, 0, member)
                    if not tagged:
                        self.untag(manifest)
                    self.refused(manifest, "person_acquisition_input_member_mismatch")

    def test_a_source_outside_the_data_root_is_refused(self) -> None:
        manifest = copy.deepcopy(self.manifest)
        for holder, field in ((manifest["input_lineage"]["rows"][0]["source"]["conversion"], "source_path"),
                              (manifest["input_conversions"]["records"][0]["source"], "path")):
            holder[field] = str(self.root / "elsewhere" / "POS" / "Run_A.mzXML")
        self.refused(manifest, "person_acquisition_input_member_mismatch")

    def test_a_lineage_tag_that_contradicts_the_conversion_is_refused(self) -> None:
        manifest = copy.deepcopy(self.manifest)
        manifest["input_lineage"]["rows"][0]["triage_member_path"] = MEMBERS[1][0]
        self.refused(manifest, "person_acquisition_input_member_mismatch")

    def test_two_recorded_sources_of_one_converted_file_are_ambiguous(self) -> None:
        manifest = copy.deepcopy(self.manifest)
        record = copy.deepcopy(manifest["input_conversions"]["records"][0])
        record["source"]["path"] = str(Path(manifest["input_directory"]) / MEMBERS[2][0])
        manifest["input_conversions"]["records"].append(record)
        self.refused(manifest, "person_acquisition_conversion_ambiguous")

    def test_two_files_that_could_be_the_one_approved_member_are_ambiguous(self) -> None:
        # The archive unpacked into two folders, and the approved member path names neither.
        manifest = copy.deepcopy(self.manifest)
        converted = Path(manifest["raw_directory"]) / "converted"
        path = str(converted / "copy1" / "POS" / "Run_A.mzML")
        self.convert_from(manifest, 0, "copy1/" + MEMBERS[0][0])
        manifest["input_lineage"]["rows"][0]["path"] = path
        manifest["input_conversions"]["records"][0]["output"]["path"] = path
        self.assertEqual(("pos/run_a.mzxml", ""), cs.converted_input_member(manifest, path),
                         "one file below one leading folder is it")
        record = copy.deepcopy(manifest["input_conversions"]["records"][0])
        record["source"]["path"] = str(Path(manifest["input_directory"]) / "copy2" / MEMBERS[0][0])
        record["output"]["path"] = str(converted / "copy2" / "POS" / "Run_A.mzML")
        manifest["input_conversions"]["records"].append(record)
        self.assertEqual(("", "person_acquisition_conversion_ambiguous"), cs.converted_input_member(manifest, path))

    def test_one_member_path_kept_from_two_archives_is_ambiguous(self) -> None:
        manifest = copy.deepcopy(self.manifest)
        block = cs.curated_block(manifest)
        block["rows_kept"].append({**block["rows_kept"][0], "row_index": 7, "archive": "another.zip"})
        self.refused(manifest, "person_acquisition_conversion_ambiguous")


class ATriageRowOfAnMzmlIsNotAConvertedFilesRow(unittest.TestCase):
    """raw/converted/S1.mzML was read from S1.mzXML; a kept member called S1.mzML is another file."""

    def manifest(self) -> dict:
        root = "D:/ws/raw"
        return {
            "input_directory": root + "/data",
            "raw_directory": root,
            "project": {"repository_metadata": {"curated_selection": {
                "rows_kept": [
                    {"member_path": "converted/S1.mzML", "row_index": 0, "ion_mode": "negative", "acquisition_mode": "DDA"},
                    {"member_path": "S1.mzXML", "row_index": 1, "ion_mode": "positive", "acquisition_mode": "DDA"},
                ]}}},
            "input_lineage": {"rows": [{
                "path": root + "/converted/S1.mzML", "kind": "converted",
                "source": {"conversion": {"source_path": root + "/data/S1.mzXML"}},
            }]},
            "raw_metadata_preflight": {"summary": {"per_file": [
                {"file": root + "/converted/S1.mzML", "outcome": "ok", "polarity": "Positive", "acquisition_mode": "DDA"},
            ]}},
        }

    def test_the_lineage_tag_and_the_reconciliation_follow_the_conversion(self) -> None:
        from types import SimpleNamespace

        manifest = self.manifest()
        project = SimpleNamespace(repository_metadata=manifest["project"]["repository_metadata"])
        cs.tag_curated_lineage(manifest["input_lineage"], project, Path(manifest["input_directory"]))
        self.assertEqual(1, manifest["input_lineage"]["rows"][0]["triage_row_index"])
        block = cs.reconcile_curated_selection(manifest)
        self.assertEqual(("agree", "S1.mzXML"), (block["verdict"], block["files"][0]["member_path"]))

    def test_the_cross_unit_check_reads_the_role_of_the_member_a_file_was_converted_from(self) -> None:
        # A blank or QC of a neutral name is not compared, and a sample whose name reads as a QC is.
        for role, name, compared in (("qc", "S1", 0), ("sample", "QC_liver_1", 1)):
            with self.subTest(role=role):
                manifest = json.loads(json.dumps(self.manifest()).replace("S1.", name + "."))
                rows = cs.curated_block(manifest)["rows_kept"]
                rows[0]["role"], rows[1]["role"] = ("sample", role) if role == "qc" else ("", role)
                view = cs.cross_unit_attribution([manifest, manifest])["units"][0]
                self.assertEqual(compared, view["sample_inputs"])


if __name__ == "__main__":
    unittest.main()
