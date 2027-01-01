"""The approved member of an input that the lease downloaded as a single file.

MetaboLights serves each raw file by itself, and its paths begin with FILES/. The lease writes FILES/Run_A.mzXML to
raw/data/Run_A.mzXML, so the place on disk is shorter than the approved member and cannot name it; the lease's own
record of the download does. Synthetic files, rows and answers only; no real extractor, answer, Console or campaign
runs. The gate test runs the reanalysis gate's own script where it is on this machine.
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
from test_person_acquisition_converted import GATE
from test_raw_metadata_preflight import _APPROVAL, _Extractor, _PinnedExtractor

from msdial_app import curated_selection as cs
from msdial_app import mcp_server, workflow
from msdial_app import person_acquisition as person
from msdial_app import repository_reanalysis as rr
from msdial_app.raw_metadata_preflight import aif_input_key, decide_disposition

UNIT = "AN-SYN-POS"
SITE = "https://repository.invalid/studies/public/STSYN0001/"
RUNS = ("FILES/Run_A.mzXML", "FILES/Run_B.mzXML")
MISMATCH = "person_acquisition_input_member_mismatch"


class _SingleFileUnit(fixtures._Files):
    """An approved unit whose every member is a download of its own, leased as a campaign leases it."""

    def setUp(self) -> None:
        super().setUp()
        patcher = patch.dict(
            os.environ, {"LOCALAPPDATA": str(self.root / "config"), "APPDATA": str(self.root / "config")}
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.extractor = _PinnedExtractor.make(self.root / "build")

    def lease(self, members=RUNS, types=None, decided=True) -> dict:
        """The manifest of the leased unit. ``types``: each file's Console type, by a person where ``decided``."""
        types = types or ("AIF",) * len(members)
        payloads = {
            SITE + path: dda_32() if path.endswith(".mzXML") else b"synthetic raw " + path.encode()
            for path in members
        }
        listed = [(path, "positive", "sample", f"G{index}") for index, path in enumerate(members)]
        with patch.multiple(fixtures, MEMBERS=listed):
            handoff = fixtures._handoff(unit_id=UNIT, ion_mode="Positive")
            handoff["repository"] = "metabolights"  # which publishes no checksums
            handoff["files"] = [
                {"path": path, "role": "converted_unsupported" if path.endswith(".mzXML") else "raw",
                 "size_bytes": len(payloads[SITE + path]), "checksum": "", "download_url": SITE + path}
                for path in members
            ]
            handoff["download_scope"] = {"kind": "unit_files", "file_count": len(members),
                                         "bundle_bytes": sum(map(len, payloads.values()))}
            handoff["technical_settings"]["acquisition_mode"] = "Unknown"
            for index, (sample, path) in enumerate(zip(handoff["sample_metadata"], members)):
                sample.update(sample_id=f"S{index}", raw_file=path)
            handoff_path = self.write("handoffs/handoff.json", handoff)
            sha = hashlib.sha256(handoff_path.read_bytes()).hexdigest()
            triage = fixtures._triage(sha, range(len(members)), unit_id=UNIT, schema="msdial-unit-triage.v2")
        triage["repository"] = "metabolights"
        triage["unit_technical"]["acquisition_mode"] = types[0]
        for index, (row, path) in enumerate(zip(triage["rows"], members)):
            row.update(sample_id=f"S{index}", raw_file=path, archive="", acquisition_mode=types[index])
        directory = self.root / "triage"
        entry = {"unit_id": UNIT, "curated_selection": {}}
        if decided:
            self.keys = [
                ("../converted/" + path[len("FILES/"):-len("mzXML")] + "mzML" if path.endswith(".mzXML")
                 else path[len("FILES/"):]).casefold()
                for path in members
            ]
            proposals = {
                key: {"member_path": path, "acquisition_type": kind}
                for key, path, kind in zip(self.keys, members, types)
            }
            triage, digest = evidence(directory, proposals, triage)
            triage_path = directory / f"{UNIT}.r1.json"
            self.request = person.resolve_triage_request(triage, digest, directory)
            entry["curated_selection"][person.REQUEST_FIELD] = self.request
        else:
            triage_path = self.write(f"triage/{UNIT}.json", triage)
            digest = hashlib.sha256(triage_path.read_bytes()).hexdigest()
        entry["curated_selection"]["triage_sha256"] = digest
        approval = fixtures.AnApprovedManifestMustCarryTheTriage.approval(self, entry)
        context = mcp_server._curated_selection_context(
            str(triage_path), handoff, str(handoff_path), campaign_authorization_path=str(approval)
        )
        project, _ = mcp_server._project_from_analysis_unit_handoff(
            handoff, curated_selection=context, convert_mzxml=True
        )
        typed = rr.project_from_dict(project)
        typed.eligible, typed.selection_status, typed.blocking_reasons = True, "eligible", []
        lease = rr.create_download_lease(
            typed, self.root / "ws", 10**9, client=fixtures._Client(payloads),
            campaign_authorization={**_APPROVAL, "unit_id": UNIT},
        )
        self.path = Path(lease["manifest_path"])
        manifest = rr.read_manifest(self.path)
        self.assertEqual("prepared", manifest["status"], manifest.get("download_failure"))
        self.assertEqual(len(members), len(manifest["input_candidates"]))
        return manifest

    def preflight(self, path: Path | None = None, **header) -> dict:
        path = path or self.path
        header = {"method": "Unknown", "polarity": "Positive", **header}
        names = {Path(item).name for item in rr.read_manifest(path)["input_candidates"]}
        with patch("msdial_app.repository_reanalysis.subprocess.run",
                   side_effect=_Extractor(dict.fromkeys(names, header))):
            return rr.run_raw_metadata_preflight(path, self.extractor)

    def prepare(self) -> dict:
        with patch.object(mcp_server, "_request_json", side_effect=AssertionError("no backend")):
            prepared = mcp_server.msdial_prepare_repository_reanalysis(
                hierarchy=[], confirmed=True, manifest_path=str(self.path))
        self.assertTrue(prepared["prepared"], prepared)
        return prepared

    def runs_with_every_member_named(self, manifest: dict, members) -> None:
        disposition = manifest["campaign_disposition"]
        self.assertEqual("run", disposition["disposition"], disposition)
        block = disposition["curated_selection_reconciliation"]
        self.assertEqual(("agree", []), (block["verdict"], block["kept_rows_not_inspected"]))
        self.assertEqual(list(members), [item["member_path"] for item in block["files"]])

    @staticmethod
    def untag(manifest: dict) -> None:
        """The lineage rows as a lease before 0.5.97 wrote them."""
        for row in manifest["input_lineage"]["rows"]:
            row["selected_by"] = "curated_selection_unmatched"
            row.pop("triage_member_path", None)
            row.pop("triage_row_index", None)


class TheUnitRuns(_SingleFileUnit):
    def test_converted_files_from_the_lease_to_the_prepared_run(self) -> None:
        rows = self.lease()["input_lineage"]["rows"]
        self.assertEqual([("converted", "curated_selection", index, path) for index, path in enumerate(RUNS)],
                         [(row["kind"], row["selected_by"], row["triage_row_index"], row["triage_member_path"])
                          for row in rows])

        manifest = self.preflight()

        self.runs_with_every_member_named(manifest, RUNS)
        self.assertEqual(self.request["by_input"], manifest["campaign_disposition"][person.RESULT_FIELD]["by_input"])
        self.assertEqual(("preflight_passed", True), (manifest["status"], manifest["execution_allowed"]))

        prepared = self.prepare()

        with open(prepared["input_path"], encoding="utf-8-sig", newline="") as handle:
            written = list(csv.DictReader(handle))
        self.assertEqual(["Run_A.mzML", "Run_B.mzML"], [Path(row["file_path"]).name for row in written])
        manifest = rr.read_manifest(self.path)
        gate = rr.evaluate_repository_execution_gate({
            "repository_run_manifest": str(self.path), "output_root": prepared["output_root"], "ion_mode": "Positive",
            "files": workflow.read_analysis_csv(Path(prepared["input_path"]))["files"],
        })
        self.assertEqual([], gate["blockers"], gate)
        self.assertEqual(list(RUNS), [item["member"] for item in cs.replay_projection(manifest)["inputs"]])

    def test_raw_files_that_need_no_conversion(self) -> None:
        members = ("FILES/Run_A.raw", "FILES/Run_B.raw")
        for decided, header in ((True, {}), (False, {"method": "DDA"})):
            with self.subTest(decided=decided):
                self.root = self.root / f"decided-{decided}"
                manifest = self.lease(members, types=("DDA", "DDA"), decided=decided)
                self.assertEqual(["file", "file"], [row["kind"] for row in manifest["input_lineage"]["rows"]])
                self.runs_with_every_member_named(self.preflight(**header), members)
                self.prepare()

    def test_a_unit_leased_before_the_member_was_named(self) -> None:
        for members in (RUNS, ("FILES/Run_A.raw", "FILES/Run_B.raw")):
            with self.subTest(members=members):
                self.root = self.root / members[0].rpartition(".")[2]
                self.lease(members)
                rr.update_manifest(self.path, self.untag)
                manifest = self.preflight()
                self.runs_with_every_member_named(manifest, members)
                self.assertEqual(list(members), [item["member"] for item in cs.replay_projection(manifest)["inputs"]])

    def test_a_unit_held_before_runs_once_its_recorded_preflight_is_decided_again(self) -> None:
        self.lease()
        rr.update_manifest(self.path, self.untag)
        with patch.object(cs, "_downloaded_member", return_value=""):
            held = self.preflight()
        self.assertEqual(["person_acquisition_decision_refused", "triage_header_disagreement"],
                         held["campaign_disposition"]["reasons"])
        self.assertEqual("disagree", held["curated_selection_reconciliation"]["verdict"])

        rr.classify_preflight(self.path)

        manifest = rr.read_manifest(self.path)
        self.runs_with_every_member_named(manifest, RUNS)
        self.assertEqual("agree", manifest["curated_selection_reconciliation"]["verdict"])
        prepared = self.prepare()
        gate = rr.evaluate_repository_execution_gate({
            "repository_run_manifest": str(self.path), "output_root": prepared["output_root"], "ion_mode": "Positive",
            "files": workflow.read_analysis_csv(Path(prepared["input_path"]))["files"],
        })
        self.assertEqual([], gate["blockers"], gate)

    def test_each_part_of_a_split_unit_keeps_its_own_member(self) -> None:
        self.lease(types=("DDA", "AIF"))
        rr.update_manifest(self.path, self.untag)
        self.assertEqual("split", self.preflight()["campaign_disposition"]["disposition"])
        parts = rr.split_unit_by_acquisition(self.path, confirmed=True)["parts"]
        self.assertEqual(2, len(parts))
        kept = []
        for part in parts:
            manifest = self.preflight(Path(part["manifest_path"]))
            member = cs.curated_block(manifest)["rows_kept"][0]["member_path"]
            self.runs_with_every_member_named(manifest, [member])
            kept.append(member)
        self.assertEqual(sorted(RUNS), sorted(kept))

    @unittest.skipUnless(
        GATE.is_file() and (GATE.parent / "campaign" / "person_acquisition.py").is_file(),
        "no reanalysis gate that reads a person's acquisition decision is on this machine",
    )
    def test_the_gate_accepts_the_prepared_unit(self) -> None:
        self.lease()
        self.preflight()
        self.prepare()
        completed = subprocess.run(
            [sys.executable, str(GATE), rr.read_manifest(self.path)["workspace"], "--stage", "before-production", "--json"],
            capture_output=True, text=True, encoding="utf-8", check=False,
        )
        checks = {check["check_id"]: check for check in json.loads(completed.stdout)["checks"]}
        self.assertEqual("warn", checks["ACQ-1"]["status"], checks["ACQ-1"]["detail"])
        # PKH-1 waits for the peak-count diagnostic, the step after this one.
        self.assertEqual([], [(key, check["detail"]) for key, check in checks.items()
                              if check["status"] == "fail" and key != "PKH-1"])


class TwoMembersOfOneFileName(_SingleFileUnit):
    def test_each_file_is_the_member_of_its_own_folder(self) -> None:
        for suffix in ("mzXML", "raw"):
            # The third shares its name with both, and lies above their folders.
            members = tuple(f"FILES/{place}Run_A.{suffix}" for place in ("day1/", "day2/", ""))
            with self.subTest(suffix=suffix):
                self.root = self.root / suffix
                manifest = self.lease(members)
                tagged = {Path(row["path"]).parent.name: row["triage_member_path"]
                          for row in manifest["input_lineage"]["rows"]}
                above = "converted" if suffix == "mzXML" else "data"
                self.assertEqual({"day1": members[0], "day2": members[1], above: members[2]}, tagged)
                disposition = self.preflight()["campaign_disposition"]
                self.assertEqual("run", disposition["disposition"], disposition)
                self.assertEqual(
                    {(aif_input_key(item["file"].replace("raw:/", "../"), ""), item["member_path"])
                     for item in disposition["curated_selection_reconciliation"]["files"]},
                    {(key.replace("run_a", "Run_A").replace("mzml", "mzML"), path)
                     for key, path in zip(self.keys, members)},
                )

    def test_a_file_whose_own_member_was_not_kept_takes_no_other_folders(self) -> None:
        kept = {"files/day2/run_a.raw": {"member_path": "FILES/day2/Run_A.raw"}}
        row = {"path": "D:/ws/raw/data/day1/Run_A.raw", "kind": "file", "declared_names": ["FILES/day1/Run_A.raw"],
               "source": {"url": SITE + "FILES/day1/Run_A.raw"}}
        self.assertEqual("", cs._input_member(row["path"], "", "D:/ws/raw/data", kept, row))

    def test_two_files_whose_names_differ_in_case_alone_are_not_one(self) -> None:
        """Both have one place on this disk, where the second overwrites the first in a lease without the store."""
        def named(member: str, url: str, declared: list[str]) -> str:
            row = {"path": "D:/ws/raw/data/Run_A.raw", "kind": "file", "declared_names": declared,
                   "source": {"url": SITE + url}}
            return cs._input_member(row["path"], "", "D:/ws/raw/data", {"files/run_a.raw": {"member_path": member}}, row)

        upper, lower = "FILES/Run_A.raw", "FILES/run_a.raw"
        self.assertEqual("", named(upper, lower, [upper]))
        self.assertEqual("", named(lower, upper, [lower]))
        self.assertEqual("", named(upper, lower, []))
        # The file the URL names is the member itself, or is the one listed file, which the triage wrote otherwise.
        self.assertEqual("files/run_a.raw", named(lower, lower, [upper]))
        self.assertEqual("files/run_a.raw", named(lower, upper, [upper]))

    def test_a_folder_of_its_own_named_files_is_part_of_the_name(self) -> None:
        kept = {"files/run_a.raw": {"member_path": "FILES/Run_A.raw"},
                "files/files/run_a.raw": {"member_path": "FILES/FILES/Run_A.raw"}}
        row = {"path": "D:/ws/raw/data/FILES/Run_A.raw", "kind": "file",
               "declared_names": ["FILES/FILES/Run_A.raw", "FILES/Run_A.raw"],
               "source": {"url": SITE + "FILES/FILES/Run_A.raw"}}
        self.assertEqual("files/files/run_a.raw", cs._input_member(row["path"], "", "D:/ws/raw/data", kept, row))


class OnlyAnAgreeingRecordNamesTheMember(_SingleFileUnit):
    """A record that is missing, or that names another file, leaves the whole unit held."""

    def setUp(self) -> None:
        super().setUp()
        self.units = []
        root = self.root
        for members in (RUNS, ("FILES/Run_A.raw", "FILES/Run_B.raw")):
            self.root = root / members[0].rpartition(".")[2]
            self.lease(members)
            self.preflight()
            manifest = rr.read_manifest(self.path)
            self.untag(manifest)
            self.units.append((members, self.keys, manifest))

    def each(self, change):
        """(the members, the input keys, the manifest with its first file's record changed) of both units."""
        for members, keys, manifest in self.units:
            with self.subTest(members=members):
                manifest = copy.deepcopy(manifest)
                row = manifest["input_lineage"]["rows"][0]
                change((row["source"].get("conversion") or {}).get("source_row") or row, members)
                yield members, keys, manifest

    def refused(self, manifest: dict, key: str) -> None:
        disposition = decide_disposition(manifest)
        self.assertEqual(("skip", True, {}),
                         (disposition["disposition"], disposition["hold"], disposition["assignments"]))
        self.assertEqual([{"input_key": key, "reason": MISMATCH}], disposition[person.RESULT_FIELD]["refused"])
        self.assertIn("triage_header_disagreement", disposition["reasons"])

    def accepted(self, manifest: dict) -> None:
        disposition = decide_disposition(manifest)
        self.assertEqual("run", disposition["disposition"], disposition)

    def test_the_units_as_recorded_are_accepted(self) -> None:
        for _members, _keys, manifest in self.each(lambda row, members: None):
            self.accepted(manifest)

    def test_a_url_of_another_file_is_refused(self) -> None:
        for url in ("FILES/Run_B{0}", "FILES/other/Run_A{0}", "Run_A{0}", "FILES/Run_A{0}.zip", "FILES/Run_A.mzML",
                    "FILES/run_a{0}"):
            def change(row, members):
                row["source"]["url"] = SITE + url.format(Path(members[0]).suffix)

            for _members, keys, manifest in self.each(change):
                self.refused(manifest, keys[0])

    def test_a_declared_name_of_another_file_is_refused(self) -> None:
        for _members, keys, manifest in self.each(lambda row, members: row.update(declared_names=[members[1]])):
            self.refused(manifest, keys[0])

    def test_one_of_the_two_names_is_enough_where_the_other_is_not_recorded(self) -> None:
        for _members, _keys, manifest in self.each(lambda row, members: row.update(declared_names=[])):
            self.accepted(manifest)
        for _members, _keys, manifest in self.each(
            lambda row, members: row["source"].update(url="https://repository.invalid/object/81f0?download=1")
        ):
            self.accepted(manifest)

    def test_no_name_at_all_is_refused(self) -> None:
        def unnamed(row, members):
            row["declared_names"] = []
            row["source"]["url"] = "https://repository.invalid/object/81f0"

        for change in (unnamed, lambda row, members: row["source"].pop("url")):
            for _members, keys, manifest in self.each(change):
                self.refused(manifest, keys[0])

    def test_a_record_of_a_file_at_another_place_is_refused(self) -> None:
        _members, keys, manifest = copy.deepcopy(self.units[0])
        origin = manifest["input_lineage"]["rows"][0]["source"]["conversion"]["source_row"]
        origin["path"] = origin["path"].replace("Run_A", "Run_B")
        self.refused(manifest, keys[0])

    def test_a_second_original_that_could_be_the_member_is_ambiguous(self) -> None:
        manifest = copy.deepcopy(self.units[0][2])
        path = manifest["input_candidates"][0]
        self.assertEqual(("files/run_a.mzxml", ""), cs.converted_input_member(manifest, path))
        manifest["input_lineage"]["excluded"] = [
            {"path": str(Path(manifest["input_directory"]) / "unpacked" / RUNS[0]), "kind": "extracted_member"}
        ]
        self.assertEqual(("", "person_acquisition_conversion_ambiguous"), cs.converted_input_member(manifest, path))

    def test_a_member_of_an_archive_is_never_the_file_downloaded_beside_it(self) -> None:
        for members, keys, manifest in self.each(lambda row, members: None):
            cs.curated_block(manifest)["rows_kept"][0]["archive"] = "study.zip"
            self.refused(manifest, keys[0])


class OnlyOneRecordedConversionNamesTheMember(_SingleFileUnit):
    """Without a person's decision the reconciliation alone holds a converted file to the selection."""

    def setUp(self) -> None:
        super().setUp()
        self.lease(types=("DIA", "DIA"), decided=False)
        self.manifest = self.preflight(method="DIA")
        self.untag(self.manifest)
        self.rows = self.manifest["input_lineage"]["rows"]
        self.records = self.manifest["input_conversions"]["records"]

    def unnamed(self, *names: str) -> None:
        disposition = decide_disposition(self.manifest)
        self.assertEqual(("skip", ["triage_header_disagreement"]), (disposition["disposition"], disposition["reasons"]))
        self.assertEqual(list(names), [Path(item["file"]).name for item in
                                       disposition["curated_selection_reconciliation"]["files"]
                                       if item["member_path"] is None])

    def test_the_unit_as_recorded_runs(self) -> None:
        self.runs_with_every_member_named({"campaign_disposition": decide_disposition(self.manifest)}, RUNS)

    def test_a_record_of_another_source(self) -> None:
        self.records[0]["source"]["path"] = self.records[1]["source"]["path"]
        self.unnamed("Run_A.mzML")

    def test_two_lineage_rows_of_one_file(self) -> None:
        for place in (0, 2):
            with self.subTest(place=place):
                other = {**copy.deepcopy(self.rows[-1 if place == 0 else 1]), "path": self.rows[0]["path"]}
                self.rows.insert(place, other)
                self.unnamed("Run_A.mzML")
                self.rows.remove(other)

    def test_conversions_exchanged_in_every_record(self) -> None:
        for first, second in (self.rows, self.records):
            first["source"], second["source"] = second["source"], first["source"]
        self.unnamed("Run_A.mzML", "Run_B.mzML")

    def test_a_second_converted_file_of_one_source(self) -> None:
        path = str(Path(self.rows[0]["path"]).parent / "copy" / "Run_A.mzML")
        self.rows.append({**copy.deepcopy(self.rows[0]), "path": path})
        record = copy.deepcopy(self.records[0])
        record["output"]["path"] = path
        self.records.append(record)
        inspected = self.manifest["raw_metadata_preflight"]["summary"]["per_file"]
        inspected.append({**inspected[0], "file": path})
        self.manifest["input_candidates"].append(path)
        self.unnamed("Run_A.mzML")
        files = decide_disposition(self.manifest)["curated_selection_reconciliation"]["files"]
        self.assertEqual([*RUNS, None], [item["member_path"] for item in files])


class AnArchiveMemberIsNamedAsBefore(unittest.TestCase):
    ROOT = "D:/ws/raw/data"

    def member(self, path: str, members: dict, **row) -> str:
        kept = {key.casefold(): {"member_path": key, "archive": archive} for key, archive in members.items()}
        return cs._input_member(f"{self.ROOT}/{path}", "", self.ROOT, kept, {"path": f"{self.ROOT}/{path}", **row})

    def test_by_its_place_and_not_by_the_archives_url(self) -> None:
        source = {"archive": {"url": SITE + "FILES/POS.zip"}}
        for kept, path, found in (
            ("POS/Run_A.raw", "POS/Run_A.raw", "pos/run_a.raw"),
            ("POS/Run_A.raw", "unpacked/POS/Run_A.raw", "pos/run_a.raw"),
            ("FILES/POS/Run_A.raw", "POS/Run_A.raw", ""),
        ):
            with self.subTest(kept=kept, path=path):
                self.assertEqual(found, self.member(path, {kept: "POS.zip"}, kind="extracted_member", source=source,
                                                    declared_names=[kept]))


if __name__ == "__main__":
    unittest.main()
