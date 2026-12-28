"""A kept vendor container moves whole; its original archive identity survives every consumer."""

import os
import hashlib
import unittest
from pathlib import Path

from test_accession_download_store import _Client, _Workspace, _zip
from msdial_app import curated_selection as cs
from msdial_app.archives import ArchiveError
from msdial_app.archive_placement import mapped_member, plan_short_containers, relocate
from msdial_app.diagnostic_paths import extended_path
from msdial_app.download_store import MaterializationCollision, materialize_unit_tree
from msdial_app.repository_analysis_rows import build_repository_analysis_rows
from msdial_app.repository_reanalysis import (RepositoryFile, RepositoryProject, create_download_lease,
                                             project_from_dict, recorded_extraction)


class ShortPlacementTests(_Workspace):
    def tearDown(self):
        from msdial_app.archives import _remove_tree
        _remove_tree(self.base)
        super().tearDown()

    def lease(self, *, long=True, added=False, duplicate=False, file=False, explicit=False,
              split=False, reverse=False, declaration="bundle.zip", namespace=False, curated=True):
        prefix = "/".join(["deposited_directory_" * 2] * 3) + "/" if long else ""
        member = prefix + "sample.d"
        ignored = prefix + "other.d"
        method = "AcqData/" + "deposited_method_" * 3 + ".m/MethodMetaData.xml"
        entries = {member + "/" + method: b"whole method", member + "/AcqData/MSScan.bin": b"raw bytes",
                   ignored + "/" + method: b"not selected"}
        if file:
            prefix = "deposited_directory/" * 12
            member = prefix + ("sample.raw" if file == "raw" else "sample.mzML")
            entries = {member: b"raw"}
        if explicit:
            entries[prefix] = b""
        if split:
            data_root = self.root.resolve() / "metabolomics_workbench" / "ST000001" / "unit-a" / "raw" / "data"
            # Keep the scan natural (230), but make the other archive's method overlong.
            prefix = "p" * (230 - len(str(data_root)) - 2 - len("sample.d/AcqData/MSScan.bin")) + "/"
            member = prefix + "sample.d"
            entries = {member + "/AcqData/MSScan.bin": b"raw bytes"}
        payload = _zip(entries)
        url = "https://example.org/bundle.zip"
        row = {"member_path": member, "archive": "bundle.zip", "sample_id": "sample", "row_index": 0,
               "basis": "declared", "role": "sample", "ion_mode": "negative", "acquisition_mode": "DDA"}
        selection = {"rows_kept": [] if added else [row], "added_members_admitted": [row] if added else [],
                     "applied_technical": {"ion_mode": "negative", "acquisition_mode": "DDA"}}
        project = RepositoryProject(
            repository="metabolomics_workbench", accession="ST000001", analysis_unit_id="unit-a",
            separation="LC-MS", acquisition_mode="DDA", ion_mode="Negative", untargeted=True,
            eligible=True, selection_status="eligible",
            files=[RepositoryFile(name="bundle.zip", url=url, role="shared_raw_archive", size_bytes=len(payload),
                                  checksum=hashlib.md5(payload).hexdigest())],
            sample_metadata=[{"sample_id": "sample", "raw_file": member, "values": {}}],
            analysis_inputs=[{"path": member, "archive": "bundle.zip", "kind": "vendor_folder", "sample_id": "sample"}],
            analysis_inputs_declared=True, repository_metadata={"curated_selection": selection} if curated else {},
        )
        self.client = _Client({url: payload})
        if split or namespace:
            other_url = "https://example.org/a.zip"
            other = _zip({member + "/AcqData/" + "m" * 80 + ".m/MethodMetaData.xml": b"whole method"}
                         if split else {( "x2_1" if reverse else "x1_1") + "/sample.d/extra": b"intruder"})
            project.files.append(RepositoryFile(name="a.zip", url=other_url, role="shared_raw_archive",
                                 size_bytes=len(other), checksum=hashlib.md5(other).hexdigest()))
            if reverse:
                project.files.reverse()
            self.client = _Client({url: payload, other_url: other})
        project.analysis_inputs[0]["archive"] = row["archive"] = declaration
        if duplicate:
            other_url = "https://example.org/b.zip"
            other = payload if duplicate == "identical" else _zip({key: b"different bytes" for key in entries})
            project.files.append(RepositoryFile(name="b.zip", url=other_url, role="shared_raw_archive",
                                 size_bytes=len(other), checksum=hashlib.md5(other).hexdigest()))
            self.client = _Client({url: payload, other_url: other})
        manifest = create_download_lease(project, self.root, 10**9, client=self.client, store_mode="always")
        return manifest, member, ignored, method

    def test_omitted_cross_archive_container_is_refused_in_both_orders(self):
        for reverse in (False, True):
            with self.subTest(reverse=reverse):
                self.root = self.base / f"split{reverse}"
                self.root.mkdir()
                with self.assertRaises(MaterializationCollision):
                    self.lease(split=True, reverse=reverse)

    def test_cross_archive_natural_short_namespace_is_refused_in_both_orders(self):
        for reverse in (False, True):
            with self.subTest(reverse=reverse):
                self.root = self.base / f"namespace{reverse}"
                self.root.mkdir()
                with self.assertRaises(MaterializationCollision):
                    self.lease(namespace=True, reverse=reverse)

    def test_listed_or_nested_archive_declarations_keep_path_too_long_refusal(self):
        for declaration in ("listed/bundle.zip", "inner.d.zip"):
            with self.subTest(declaration=declaration):
                with self.assertRaises(ArchiveError) as caught:
                    self.lease(declaration=declaration)
                self.assertIn("path_too_long", [row["reason"] for row in caught.exception.rejected])

    def test_two_archives_different_bytes_same_short_source_are_refused(self):
        with self.assertRaises(MaterializationCollision) as caught:
            self.lease(duplicate=True, curated=False)
        self.assertIn("same_path", str(caught.exception))

    def test_a_selection_naming_the_archive_runs_that_archives_container_and_one_naming_none_is_refused(self):
        with self.assertRaisesRegex(cs.CuratedSelectionError, "no archive"):
            self.lease(duplicate=True, declaration="")
        self.root = self.base / "named"
        self.root.mkdir()
        manifest, member, *_ = self.lease(duplicate=True)
        self.assertEqual("prepared", manifest["status"], manifest.get("download_failure"))
        (path,) = manifest["input_candidates"]
        self.assertEqual(b"raw bytes", (Path(path) / "AcqData/MSScan.bin").read_bytes())
        lineage = manifest["input_lineage"]["rows"][0]
        self.assertEqual((member, "bundle.zip"), (lineage["triage_member_path"], lineage["triage_archive"]))

    def test_explicit_nonvendor_directory_never_omits_kept_mzml(self):
        with self.assertRaises(ArchiveError) as caught:
            self.lease(file="mzml", explicit=True)
        self.assertIn("path_too_long", [row["reason"] for row in caught.exception.rejected])

    def test_single_thermo_raw_file_refuses_instead_of_shortening(self):
        with self.assertRaises(ArchiveError) as caught:
            self.lease(file="raw")
        self.assertIn("path_too_long", [row["reason"] for row in caught.exception.rejected])

    def test_natural_identical_content_still_merges_without_short_maps(self):
        manifest, *_ = self.lease(long=False, duplicate="identical")
        self.assertEqual("prepared", manifest["status"])
        self.assertNotIn("archive_placements", manifest["project"]["repository_metadata"])

    def test_declared_translation_is_archive_bound_and_ambiguous_ties_refuse(self):
        maps = [{"archive": "a.zip", "source_path": "deep/sample.d", "placed_path": "x1/sample.d"},
                {"archive": "b.zip", "source_path": "deep/sample.d", "placed_path": "x2/sample.d"}]
        self.assertEqual("x1/sample.d", relocate("deep/sample.d", maps, archive="a.zip"))
        with self.assertRaisesRegex(ValueError, "Ambiguous"):
            relocate("deep/sample.d", maps)

    def test_kept_container_moves_whole_and_csv_reconciliation_and_attribution_follow(self):
        manifest, member, ignored, method = self.lease()
        self.assertEqual("prepared", manifest["status"], manifest.get("download_failure"))
        metadata = manifest["project"]["repository_metadata"]
        block = metadata["archive_placements"]
        self.assertEqual([member], [entry["member_path"] for entry in block["entries"]])
        self.assertEqual([ignored], [entry["member_path"] for entry in block["omitted"]])
        self.assertEqual("not_kept_overlong", block["omitted"][0]["reason"])
        path = Path(manifest["input_candidates"][0])
        self.assertEqual("sample.d", path.name)
        self.assertEqual(b"whole method", (path / method).read_bytes())
        self.assertEqual(b"raw bytes", (path / "AcqData/MSScan.bin").read_bytes())
        self.assertFalse(any(p.name == "other.d" for p in Path(manifest["input_directory"]).rglob("*")))
        for current, directories, files in os.walk(manifest["input_directory"]):
            self.assertLessEqual(len(current), 247)
            for name in files:
                self.assertLessEqual(len(str(Path(current) / name)), 259)
        lineage = manifest["input_lineage"]["rows"][0]
        self.assertEqual("sample", lineage["sample_id"])
        self.assertEqual("curated_selection", lineage["selected_by"])
        self.assertEqual(member, lineage["triage_member_path"])
        self.assertEqual(member, lineage["basis"]["listing"][0]["container"])
        built = build_repository_analysis_rows(manifest)
        self.assertEqual([], built["failures"], built)
        self.assertEqual(str(path), built["rows"][0]["file_path"])
        manifest["raw_metadata_preflight"] = {"summary": {"per_file": [
            {"file": str(path), "outcome": "ok", "polarity": "Negative", "acquisition_mode": "DDA"}]}}
        reconciliation = cs.reconcile_curated_selection(manifest)
        self.assertEqual("agree", reconciliation["verdict"], reconciliation)
        self.assertEqual(member, reconciliation["files"][0]["member_path"])
        self.assertEqual("bundle.zip", block["entries"][0]["archive"])
        recorded, problem = recorded_extraction(manifest, path / method)
        self.assertEqual("", problem)
        self.assertEqual(member + "/" + method, recorded["listed"]["member"])

    def test_retry_keeps_the_same_short_layout_and_mapping(self):
        manifest, _member, _ignored, _method = self.lease()
        again = create_download_lease(project_from_dict(manifest["project"]), self.root, 10**9,
                                      client=self.client, store_mode="always")
        self.assertEqual("prepared", again["status"], again.get("download_failure"))
        self.assertEqual(manifest["input_candidates"], again["input_candidates"])
        self.assertEqual(manifest["project"]["repository_metadata"]["archive_placements"],
                         again["project"]["repository_metadata"]["archive_placements"])

    def test_added_only_kept_container_is_not_dropped(self):
        manifest, member, _ignored, _method = self.lease(added=True)
        self.assertEqual("prepared", manifest["status"], manifest.get("download_failure"))
        self.assertEqual(member, manifest["input_lineage"]["rows"][0]["triage_member_path"])

    def test_normal_unit_has_unchanged_layout_and_no_placement_provenance(self):
        manifest, _member, _ignored, method = self.lease(long=False)
        self.assertEqual("prepared", manifest["status"], manifest.get("download_failure"))
        self.assertNotIn("archive_placements", manifest["project"]["repository_metadata"])
        self.assertNotIn("placement_map", manifest["archive_extractions"][0])
        self.assertEqual(Path(manifest["input_directory"]) / "sample.d", Path(manifest["input_candidates"][0]))
        self.assertEqual(b"whole method", (Path(manifest["input_candidates"][0]) / method).read_bytes())

    def test_shortening_never_relaxes_remaining_console_limits(self):
        source = self.base / "source"
        file = source / "sample.d" / ("deep" * 35) / ("nested" * 20) / "data"
        file = Path(extended_path(file))
        file.parent.mkdir(parents=True)
        file.write_bytes(b"x")
        with self.assertRaises(MaterializationCollision) as caught:
            materialize_unit_tree(self.root / "data", [(source, "")], member_paths={0: {"sample.d": "x/sample.d"}},
                                  max_path_length=259, max_directory_length=247)
        self.assertTrue(any(row["kind"] == "path_too_long" for row in caught.exception.collisions))
        self.assertFalse((self.root / "data").exists())
        from msdial_app.archives import _remove_tree
        _remove_tree(source)

    def test_map_uses_component_boundaries_and_reserves_natural_names(self):
        entries = [{"source_path": "deposited/sample.d", "placed_path": "x1/sample.d"}]
        self.assertEqual("deposited/sample.d/AcqData", relocate("x1/sample.d/AcqData", entries, reverse=True))
        self.assertEqual("x1/sample.dx", relocate("x1/sample.dx", entries, reverse=True))
        rows = [{"path": "deposited/" * 20 + "sample.d/AcqData/a", "type": "file"}]
        plan = plan_short_containers(rows, "C:/" + "r" * 95, namespace="x", reserved=["x1", "x2"])
        self.assertTrue(plan["entries"][0]["placed_path"].startswith("x3/"))


if __name__ == "__main__":
    unittest.main()
