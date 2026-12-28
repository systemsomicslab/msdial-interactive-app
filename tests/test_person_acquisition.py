"""Person-decided Unknown headers; no real extractor, author answer or campaign is run."""

import copy
import csv
import tempfile
import unittest
from pathlib import Path

from person_acquisition_fixture import evidence
from test_raw_metadata_preflight import _header, _unit

from msdial_app import person_acquisition as person
from msdial_app.raw_metadata_preflight import (
    UNTARGETED_FROM_PERSON_ACQUISITION,
    _decide_disposition_from_headers,
    file_key,
)
from msdial_app.repository_reanalysis import (
    _apply_disposition,
    _summarize_raw_metadata,
    read_manifest,
)


class PersonAcquisitionTests(unittest.TestCase):
    def test_person_request_capability_is_advertised_by_the_processing_code(self):
        from msdial_app import repository_reanalysis
        from msdial_app.agent_bridge import summarize_jobs

        self.assertEqual(person.CAPABILITY, repository_reanalysis.PERSON_DECIDED_ACQUISITION_CAPABILITY)
        self.assertIn(person.CAPABILITY, summarize_jobs({})["capabilities"])

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        path, _, self.files = _unit(
            self.root / "unit", ["A.mzML", "B.mzML"], acquisition="DDA"
        )
        self.manifest = read_manifest(path)
        self.manifest["input_lineage"] = {
            "rows": [
                {
                    "path": str(p),
                    "listed_as": [f"FILES/{p.name}"],
                    "triage_member_path": f"FILES/{p.name}",
                }
                for p in self.files
            ]
        }
        summary = _summarize_raw_metadata(
            [
                _header(str(path), method="Unknown" if i == 0 else "DDA")
                for i, path in enumerate(self.files)
            ]
        )
        self.manifest["raw_metadata_preflight"] = {"summary": summary}
        self.directory = self.root / "triage"
        self.proposals = {
            "a.MZML": {"member_path": "FILES/A.mzML", "acquisition_type": "DDA"}
        }
        triage, digest = evidence(self.directory, self.proposals)
        self.request = person.resolve_triage_request(triage, digest, self.directory)
        self.manifest["project"]["repository_metadata"] = {
            "catalog_handoff": {"technical_settings": {"acquisition_mode": "Unknown"}},
            "curated_selection": {
                "standing": "accepted_decision",
                "triage_sha256": digest,
                person.REQUEST_FIELD: self.request,
            }
        }

    def decide(self):
        return _decide_disposition_from_headers(self.manifest)

    def test_without_a_decision_unknown_is_still_excluded(self):
        self.manifest["project"]["repository_metadata"] = {}
        result = self.decide()
        self.assertEqual(1, len(result["assignments"]))
        self.assertEqual(
            "acquisition_unresolved", result["excluded_inputs"][0]["reason"]
        )

    def test_stale_decision_holds_whole_unit_without_silently_dropping_typed_input(self):
        self.manifest["raw_metadata_preflight"]["summary"] = _summarize_raw_metadata(
            [_header(str(path), "DDA") for path in self.files])
        result = self.decide()
        self.assertEqual("skip", result["disposition"])
        self.assertTrue(result["hold"])
        self.assertEqual({}, result["assignments"])
        self.assertEqual([], result["excluded_inputs"])
        self.assertIn("person_acquisition_decision_refused", result["reasons"])
        self.manifest["project"]["repository_metadata"] = {}
        replanned = self.decide()
        self.assertEqual("run", replanned["disposition"])
        self.assertEqual({file_key(str(path)) for path in self.files}, set(replanned["assignments"]))

    def test_case_insensitive_relative_input_is_decided_and_header_is_preserved(self):
        result = self.decide()
        self.assertEqual("run", result["disposition"], result)
        assigned = result["assignments"][file_key(str(self.files[0]))]
        self.assertEqual(
            ("DDA", person.BASIS),
            (assigned["console_acquisition_type"], assigned["basis"]),
        )
        _apply_disposition(self.manifest, result, result["assignments"])
        entry = self.manifest["raw_metadata_preflight"]["summary"]["per_file"][0]
        self.assertEqual("Unknown", entry["acquisition_mode"])
        self.assertEqual("DDA", entry["acquisition_type"])
        self.assertEqual(
            self.request["by_input"], result[person.RESULT_FIELD]["by_input"]
        )

    def test_untargeted_is_inferred_from_the_persons_type_where_the_repository_leaves_it_unset(self):
        self.manifest["project"]["untargeted"] = None
        result = self.decide()
        self.assertEqual("run", result["disposition"], result)
        self.assertIn(UNTARGETED_FROM_PERSON_ACQUISITION, result["warnings"])
        self.assertNotIn("untargeted_inferred_from_headers", result["warnings"])
        self.assertEqual(
            {"basis": "person_decided_acquisition", "person_decided_inputs": 1, "header_typed_inputs": 1,
             "repository_acquisition_mode": "Unknown", "rule": UNTARGETED_FROM_PERSON_ACQUISITION},
            result["untargeted_inference"],
        )
        _apply_disposition(self.manifest, result, result["assignments"])
        self.assertIs(True, self.manifest["project"]["untargeted"])
        self.assertTrue(any("a person decided" in line for line in self.manifest["project"]["evidence"]))

    def test_a_persons_type_does_not_make_a_targeted_or_ms1_unproven_unit_untargeted(self):
        project = self.manifest["project"]
        project["untargeted"] = False
        self.assertEqual(["targeted_out_of_scope"], self.decide()["reasons"])
        project.update(untargeted=None, acquisition_mode="MRM")
        self.assertEqual(["untargeted_unresolved"], self.decide()["reasons"])
        project["acquisition_mode"] = "DDA"
        self.assertEqual("run", self.decide()["disposition"])
        # Without the repository's own record nothing says that it names no targeted acquisition.
        handoff = project["repository_metadata"].pop("catalog_handoff")
        self.assertEqual(["untargeted_unresolved"], self.decide()["reasons"])
        project["repository_metadata"]["catalog_handoff"] = handoff
        for index in (0, 1):
            entry = self.manifest["raw_metadata_preflight"]["summary"]["per_file"][index]
            before = dict(entry)
            entry.update(has_ms1=None, ms_levels=[2])
            self.assertNotEqual("run", self.decide()["disposition"])
            entry.update(before)
        # An MS1-only file run beside them shows no MS2: the headers of all files have to show both.
        entry = self.manifest["raw_metadata_preflight"]["summary"]["per_file"][1]
        entry.update(has_ms2=False, ms_levels=[1], acquisition_mode="FullScan")
        self.assertNotEqual("run", self.decide()["disposition"])

    def test_a_refused_decision_infers_nothing(self):
        self.manifest["project"]["untargeted"] = None
        for row in self.manifest["input_lineage"]["rows"]:
            row["triage_member_path"] = "FILES/other.mzML"
        result = self.decide()
        self.assertEqual(["person_acquisition_decision_refused"], result["reasons"])
        self.assertNotIn("untargeted_inference", result)

    def test_header_typed_and_ms1_only_cannot_be_overridden(self):
        for mode, levels in [
            ("DDA", [1, 2]),
            ("DIA", [1, 2]),
            ("AIF", [1, 2]),
            ("SWATH", [1, 2]),
            ("Unknown", [1]),
        ]:
            with self.subTest(mode=mode, levels=levels):
                self.manifest["raw_metadata_preflight"]["summary"] = (
                    _summarize_raw_metadata(
                        [
                            _header(str(self.files[0]), mode, levels=levels),
                            _header(str(self.files[1])),
                        ]
                    )
                )
                result = self.decide()
                self.assertNotIn(file_key(str(self.files[0])), result["assignments"])
                self.assertTrue(result[person.RESULT_FIELD]["refused"])

    def test_missing_answer_invalid_type_outside_unit_and_unapproved_request_hold(self):
        for case in ("answer", "type", "outside", "approval"):
            with self.subTest(case=case):
                request = copy.deepcopy(self.request)
                curated = self.manifest["project"]["repository_metadata"][
                    "curated_selection"
                ]
                curated.update(standing="accepted_decision")
                if case == "answer":
                    request["by_input"]["a.mzml"].pop("person_answer")
                elif case == "type":
                    request["by_input"]["a.mzml"]["acquisition_type"] = "DIA"
                elif case == "outside":
                    request["by_input"]["outside/a.mzml"] = request["by_input"].pop(
                        "a.mzml"
                    )
                else:
                    curated["standing"] = "model_inference"
                curated[person.REQUEST_FIELD] = request
                result = self.decide()
                self.assertEqual("skip", result["disposition"])
                self.assertIn("person_acquisition_decision_refused", result["reasons"])

    def test_same_basename_in_another_folder_is_not_an_answer(self):
        self.manifest["input_directory"] = str(self.root)
        result = self.decide()
        self.assertEqual("skip", result["disposition"])

    def test_two_equal_basenames_are_kept_distinct(self):
        paths = [str(self.root / folder / "same.mzML") for folder in ("x", "y")]
        self.manifest.update(input_directory=str(self.root), input_candidates=paths)
        self.manifest["input_lineage"] = {
            "rows": [
                {"path": path, "triage_member_path": f"{folder}/same.mzML"}
                for path, folder in zip(paths, ("x", "y"))
            ]
        }
        self.manifest["raw_metadata_preflight"]["summary"] = _summarize_raw_metadata(
            [_header(path, "Unknown") for path in paths]
        )
        proposals = {
            "X/SAME.mzML": {"member_path": "x/same.mzML", "acquisition_type": "DDA"}
        }
        triage, digest = evidence(self.directory, proposals)
        request = person.resolve_triage_request(triage, digest, self.directory)
        curated = self.manifest["project"]["repository_metadata"]["curated_selection"]
        curated.update(triage_sha256=digest, **{person.REQUEST_FIELD: request})
        result = self.decide()
        self.assertEqual({file_key(paths[0])}, set(result["assignments"]))
        self.assertEqual(paths[1], result["excluded_inputs"][0]["path"])

    def test_a_rehashed_revision_cannot_change_the_type_the_question_proposed(self):
        from person_acquisition_fixture import canonical
        from person_acquisition_fixture import digest as sha

        triage, _digest = evidence(self.directory, self.proposals)
        triage[person.DECISIONS_FIELD]["a.MZML"]["acquisition_type"] = "SWATH"
        triage["rows"][0]["acquisition_mode"] = "SWATH"
        data = canonical(triage)
        (self.directory / "unit-synthetic.r1.json").write_bytes(data)
        log = self.directory / "review-log.jsonl"
        import json

        answer, revision = log.read_bytes().splitlines()
        changed = json.loads(revision)
        changed["new_decision_id"] = sha(data)
        log.write_bytes(answer + b"\n" + canonical(changed) + b"\n")
        with self.assertRaisesRegex(ValueError, "exact file and Console type"):
            person.resolve_triage_request(triage, sha(data), self.directory)

    def test_evidence_hash_type_question_and_revision_are_bound(self):
        triage, digest = evidence(self.directory, self.proposals)
        for case in ("log", "type", "cause", "member"):
            evidence(self.directory, self.proposals)
            changed = copy.deepcopy(triage)
            if case == "log":
                log = self.directory / "review-log.jsonl"
                log.write_bytes(
                    log.read_bytes().replace(
                        b"Synthetic test reviewer", b"Another test reviewer"
                    )
                )
            elif case == "cause":
                log = self.directory / "review-log.jsonl"
                log.write_bytes(
                    log.read_bytes().replace(
                        b'"kind":"person_answer","seq":1',
                        b'"kind":"validator_verdict","seq":1',
                    )
                )
            else:
                changed[person.DECISIONS_FIELD]["a.MZML"][
                    "acquisition_type" if case == "type" else "member_path"
                ] = "SWATH" if case == "type" else "FILES/absent.mzML"
            with self.assertRaises((ValueError, StopIteration)):
                person.resolve_triage_request(changed, digest, self.directory)

    def test_other_appended_log_entries_do_not_change_the_frozen_request(self):
        triage, digest = evidence(self.directory, self.proposals)
        first = person.resolve_triage_request(triage, digest, self.directory)
        log = self.directory / "review-log.jsonl"
        from person_acquisition_fixture import canonical
        from person_acquisition_fixture import digest as sha

        last = log.read_bytes().splitlines()[-1]
        entry = {"seq": 3, "kind": "person_answer", "prev_sha256": sha(last)}
        with log.open("ab") as handle:
            handle.write(canonical(entry) + b"\n")
        self.assertEqual(
            first, person.resolve_triage_request(triage, digest, self.directory)
        )

    def test_swath_and_aif_decisions_keep_the_acquisition_evidence_separate_from_processing(self):
        self.manifest["input_candidates"] = [str(self.files[0])]
        self.manifest["raw_metadata_preflight"]["summary"] = _summarize_raw_metadata(
            [_header(str(self.files[0]), "Unknown")]
        )
        for kind in ("SWATH", "AIF"):
            with self.subTest(kind=kind):
                proposals = {
                    "a.mzml": {"member_path": "FILES/A.mzML", "acquisition_type": kind}
                }
                triage, digest = evidence(self.directory, proposals)
                request = person.resolve_triage_request(triage, digest, self.directory)
                curated = self.manifest["project"]["repository_metadata"][
                    "curated_selection"
                ]
                curated.update(triage_sha256=digest, **{person.REQUEST_FIELD: request})
                result = self.decide()
                self.assertEqual("SWATH", result["console_acquisition_type"], result)
                self.assertEqual(
                    person.BASIS, next(iter(result["assignments"].values()))["basis"]
                )
                self.assertEqual(kind, next(iter(result[person.RESULT_FIELD]["by_input"].values()))["acquisition_type"])

    def test_csv_carries_the_person_decided_type(self):
        from msdial_app.repository_analysis_rows import (
            build_repository_analysis_rows,
            write_analysis_csv,
        )

        result = self.decide()
        _apply_disposition(self.manifest, result, result["assignments"])
        self.manifest["campaign_disposition"] = {**result, "applied": True}
        built = build_repository_analysis_rows(self.manifest)
        self.assertFalse(built.get("failures"), built)
        path = self.root / "analysis_files.csv"
        write_analysis_csv(built, path)
        with path.open(encoding="utf-8-sig", newline="") as handle:
            rows = list(csv.DictReader(handle))
        self.assertEqual(["DDA", "DDA"], [r["acquisition_type"] for r in rows])

    def test_person_aif_mapping_survives_apply_csv_and_execution_rule_check(self):
        from msdial_app.repository_analysis_rows import build_repository_analysis_rows
        from msdial_app.repository_reanalysis import _aif_run_as_swath_files
        from msdial_app.raw_metadata_preflight import AIF_AS_SWATH_BASIS

        proposals = {"a.mzml": {"member_path": "FILES/A.mzML", "acquisition_type": "AIF"}}
        triage, digest = evidence(self.directory, proposals)
        request = person.resolve_triage_request(triage, digest, self.directory)
        curated = self.manifest["project"]["repository_metadata"]["curated_selection"]
        curated.update(triage_sha256=digest, **{person.REQUEST_FIELD: request})
        self.manifest["raw_metadata_preflight"]["summary"] = _summarize_raw_metadata([
            _header(str(path), "Unknown" if index == 0 else "AIF", energies=[20.0])
            for index, path in enumerate(self.files)])
        result = self.decide()
        _apply_disposition(self.manifest, result, result["assignments"])
        self.manifest["campaign_disposition"] = {**result, "applied": True}
        entries = self.manifest["raw_metadata_preflight"]["summary"]["per_file"]
        self.assertEqual(("Unknown", person.BASIS, AIF_AS_SWATH_BASIS, "SWATH", "AIF", "AIF"),
                         (entries[0]["acquisition_mode"], entries[0]["console_acquisition_basis"],
                          entries[0]["console_processing_basis"], entries[0]["console_acquisition_type"],
                          entries[0]["person_acquisition_decision"]["acquisition_type"],
                          entries[0]["acquisition_type"]))
        built = build_repository_analysis_rows(self.manifest)
        self.assertFalse(built.get("failures"), built)
        self.assertEqual(["SWATH", "SWATH"], [row["acquisition_type"] for row in built["rows"]])
        accepted, claimed = _aif_run_as_swath_files(self.manifest)
        self.assertEqual({file_key(str(path)) for path in self.files}, accepted)
        self.assertEqual([], claimed)
        self.manifest["campaign_disposition"].pop("aif_run_as_swath")
        accepted, claimed = _aif_run_as_swath_files(self.manifest)
        self.assertFalse(accepted)
        self.assertEqual({file_key(str(path)) for path in self.files}, set(claimed))

    def test_approved_plan_must_freeze_the_exact_resolved_request(self):
        from test_curated_selection import MEMBERS, _handoff, _triage

        from msdial_app import curated_selection as cs

        triage = _triage("a" * 64, [0, 1, 2], unit_id="AN-SYN-POS")
        triage["schema"] = "msdial-unit-triage.v2"
        proposals = {
            MEMBERS[0][0]: {"member_path": MEMBERS[0][0], "acquisition_type": "DDA"}
        }
        ready, digest = evidence(self.directory, proposals, triage)
        request = person.resolve_triage_request(ready, digest, self.directory)
        handoff = _handoff(unit_id="AN-SYN-POS", ion_mode="Positive")
        campaign = {
            "manifest_named": True,
            "approval_id": "synthetic-approval",
            "entry": {
                "curated_selection": {
                    "triage_sha256": digest,
                    person.REQUEST_FIELD: request,
                }
            },
        }
        options = {
            "handoff": handoff,
            "samples": handoff["sample_metadata"],
            "triage": ready,
            "triage_sha256": digest,
            "triage_path": self.directory / "AN-SYN-POS.r1.json",
            "handoff_file_sha256": "a" * 64,
            "campaign": campaign,
        }
        result = cs.apply_curated_selection(**options)
        self.assertEqual(request, result["provenance"][person.REQUEST_FIELD])
        campaign["entry"]["curated_selection"].pop(person.REQUEST_FIELD)
        with self.assertRaises(cs.CuratedSelectionError) as error:
            cs.apply_curated_selection(**options)
        self.assertEqual(cs.CURATED_SELECTION_NOT_APPROVED, error.exception.code)

    def test_multienergy_person_aif_still_requires_a_capable_console(self):
        self.manifest["input_candidates"] = [str(self.files[0])]
        self.manifest["raw_metadata_preflight"]["summary"] = _summarize_raw_metadata(
            [_header(str(self.files[0]), "Unknown", energies=[10.0, 20.0])]
        )
        proposals = {
            "a.mzml": {"member_path": "FILES/A.mzML", "acquisition_type": "AIF"}
        }
        triage, digest = evidence(self.directory, proposals)
        request = person.resolve_triage_request(triage, digest, self.directory)
        curated = self.manifest["project"]["repository_metadata"]["curated_selection"]
        curated.update(triage_sha256=digest, **{person.REQUEST_FIELD: request})
        result = self.decide()
        self.assertEqual("skip", result["disposition"])
        self.assertIn("aif_multi_ce_awaiting_console", result["reasons"])

    def test_input_key_cannot_apply_another_kept_members_evidence(self):
        proposals = {
            "a.mzml": {"member_path": "FILES/B.mzML", "acquisition_type": "DDA"}
        }
        triage, digest = evidence(self.directory, proposals)
        request = person.resolve_triage_request(triage, digest, self.directory)
        curated = self.manifest["project"]["repository_metadata"]["curated_selection"]
        curated.update(triage_sha256=digest, **{person.REQUEST_FIELD: request})
        result = self.decide()
        self.assertNotIn(file_key(str(self.files[0])), result["assignments"])
        self.assertEqual(
            "person_acquisition_input_member_mismatch",
            result[person.RESULT_FIELD]["refused"][0]["reason"],
        )

    def test_polarity_split_assignment_still_records_person_evidence(self):
        self.manifest["input_candidates"] = [str(self.files[0])]
        self.manifest["raw_metadata_preflight"]["summary"] = _summarize_raw_metadata(
            [_header(str(self.files[0]), "Unknown", polarity="PolaritySwitching")]
        )
        curated = self.manifest["project"]["repository_metadata"]["curated_selection"]
        curated["polarity_split"] = {"ion_mode": "Positive"}
        result = self.decide()
        assigned = result["assignments"][file_key(str(self.files[0]))]
        self.assertIn("person_acquisition_decision", assigned)
        self.assertEqual(
            self.request["by_input"], result[person.RESULT_FIELD]["by_input"]
        )

    def test_legacy_ms_levels_proof_is_explicit_in_the_applied_record(self):
        entry = self.manifest["raw_metadata_preflight"]["summary"]["per_file"][0]
        entry.pop("has_ms2")
        result = self.decide()
        self.assertIn(file_key(str(self.files[0])), result["assignments"])
        _apply_disposition(self.manifest, result, result["assignments"])
        self.assertNotIn("has_ms2", entry)
        self.assertEqual("ms_levels", entry["person_acquisition_decision"]["ms2_evidence"])

    def test_two_questions_cannot_silently_share_one_question_code(self):
        import json

        evidence(self.directory, self.proposals)
        question = self.directory / "unit-synthetic.json"
        payload = json.loads(question.read_bytes())
        payload["needs_person"].append(copy.deepcopy(payload["needs_person"][0]))
        with self.assertRaisesRegex(ValueError, "Only one"):
            person.validate_questions(payload)
