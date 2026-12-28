"""One path held by several archives of a unit, with different bytes in each, and a curated selection naming the archive.

Each archive then unpacks to a folder of its own, every kept file is the one of the archive its selection names, and
nothing else is accepted: a selection that names no archive for such a path, or keeps one content twice, is refused.
Synthetic accessions, archives and names only.
"""

from __future__ import annotations

import csv
import io
import tarfile
import unittest
import zlib
from pathlib import Path
from unittest.mock import patch

from msdial_app import curated_selection as cs
from msdial_app import mcp_server, repository_reanalysis
from msdial_app.archive_placement import relocate
from msdial_app.archives import ArchiveError, ExtractionLimits, _remove_tree
from msdial_app.download_store import MaterializationCollision
from msdial_app.person_acquisition import REQUEST_FIELD as PERSON_ACQUISITION_FIELD
from msdial_app.repository_analysis_rows import build_repository_analysis_rows, order_rows
from msdial_app.repository_reanalysis import create_download_lease, project_from_dict, read_manifest
from msdial_app.sample_grouping import distinct_injection_order
from test_accession_download_store import _Client, _Workspace, _zip
from test_mzml_encoding import dda_spectra, mzml

ACCESSION = "STSYN0900"
UNIT = "AN-SYN-TWO"
CELLS, MEDIUM = "cells.zip", "medium.zip"


def _bytes(spectra: int) -> bytes:
    return mzml(dda_spectra(spectra))


SAME = _bytes(6)
ARCHIVES = {
    CELLS: {"S1.mzML": _bytes(2), "S2.mzML": _bytes(3), "Blank.mzML": SAME, "Only_cells.mzML": _bytes(8)},
    MEDIUM: {"S1.mzML": _bytes(4), "S2.mzML": _bytes(5), "Blank.mzML": SAME},
}
ROWS = [("C1", CELLS, "S1.mzML"), ("C2", CELLS, "S2.mzML"), ("M1", MEDIUM, "S1.mzML"), ("M2", MEDIUM, "S2.mzML")]


def _tar(members: dict[str, bytes]) -> bytes:
    """A tar.gz: an archive whose listing gives no CRC32."""
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w:gz") as archive:
        for name, content in members.items():
            info = tarfile.TarInfo(name)
            info.size = len(content)
            archive.addfile(info, io.BytesIO(content))
    return data.getvalue()


def _item(archive: str | None, member: str, role: str = "sample") -> dict:
    return {"member_path": member, "archive": archive, "role": role, "ion_mode": "positive", "chromatography": "RP",
            "acquisition_mode": "DDA", "basis": "declared", "confidence": "high", "evidence": [], "rationale": "Synthetic."}


def _listing(archives: dict[str, dict[str, bytes]]) -> dict:
    text = io.StringIO()
    writer = csv.writer(text, delimiter="\t", lineterminator="\n")
    writer.writerow(["archive", "path", "size", "crc32"])
    for name, members in archives.items():
        for path, data in members.items():
            writer.writerow([name, path, len(data), f"{zlib.crc32(data):08X}"])
    return cs.parse_archive_listing(text.getvalue().encode("utf-8"))


class _Case(_Workspace):
    unit = UNIT

    def setUp(self) -> None:
        super().setUp()
        limits = patch.object(repository_reanalysis, "LEASE_EXTRACTION_LIMITS", ExtractionLimits(reserve_bytes=0))
        limits.start()
        self.addCleanup(limits.stop)

    def tearDown(self) -> None:
        _remove_tree(self.base)
        super().tearDown()

    def triaged(self, *, rows=(), added=(), names=ROWS, archives=None, children=None, packed=None):
        """``packed`` gives each archive's own bytes, where a test needs one archive under two names."""
        if packed is None:
            packed = {name: (_tar if name.endswith(".tar.gz") else _zip)(members)
                      for name, members in (ARCHIVES if archives is None else archives).items()}
        self.payloads = {f"https://repository.invalid/{name}": data for name, data in packed.items()}
        samples = [{"sample_id": sample, "raw_file": f"{sample}.raw", "attributes": {"Group": "All"}}
                   for sample, _archive, _member in names]
        handoff = {
            "schema": "msdial-repository-reanalysis-handoff.v1", "repository": "metabolomics_workbench",
            "accession": ACCESSION, "analysis_unit_id": self.unit, "title": ACCESSION,
            "technical_settings": {"separation": "LC-MS", "ion_mode": "Positive", "acquisition_mode": "DDA",
                                   "untargeted": True, "target_omics": "Metabolomics", "chromatography": "RP"},
            "files": [{"path": url.rsplit("/", 1)[1], "role": "raw", "size_bytes": len(data), "checksum": "",
                       "download_url": url} for url, data in self.payloads.items()],
            "sample_count": len(samples), "sample_metadata": samples, "blocking_reasons": [],
            "class_proposal": {
                "proposal_id": "p1", "unit_id": self.unit, "status": "accepted", "selected_fields": [], "rationale": "None.",
                "contrast_definition": {"kind": "abstention", "class_label": "All", "reason": "no_declared_factor"},
                "assignments": [{"sample_id": row["sample_id"], "class_label": "All"} for row in samples]},
        }
        triage = {
            "schema": "msdial-unit-triage.v2", "repository": "metabolomics_workbench", "accession": ACCESSION,
            "unit_id": self.unit, "catalog_handoff_sha256": "ab" * 32, "catalog_row_count": len(samples),
            "status": "ready", "phase": "pre_download", "decided_by": {}, "decided_at": "", "purpose": None,
            "unit_technical": {"ion_mode": "positive", "chromatography": "RP", "acquisition_mode": "DDA"},
            "rows": [{"row_index": index, "sample_id": samples[index]["sample_id"],
                      "raw_file": samples[index]["raw_file"], **item} for index, item in rows],
            "added_members": list(added), "excluded_rows": [], "excluded_members": [], "flags": [],
            **({"children": children} if children else {}),
        }
        return handoff, triage

    def project(self, handoff: dict, triage: dict, *, listing=None, child_key="") -> dict:
        context = {"triage": triage, "triage_sha256": "cd" * 32, "triage_path": str(self.base / f"{UNIT}.json"),
                   "handoff_file_sha256": "ab" * 32, "listing": listing, "child_key": child_key}
        project, _workspace = mcp_server._project_from_analysis_unit_handoff(handoff, curated_selection=context)
        return project

    def lease(self, project: dict, *, store_mode: str = "always") -> dict:
        typed = project_from_dict(project)
        typed.eligible, typed.selection_status, typed.blocking_reasons = True, "eligible", []
        self.client = _Client(self.payloads)
        lease = create_download_lease(typed, self.root, 10**9, client=self.client, store_mode=store_mode)
        return {**read_manifest(lease["manifest_path"]), "manifest_path": lease["manifest_path"]}

    def all_rows(self):
        return [(index, _item(archive, member)) for index, (_sample, archive, member) in enumerate(ROWS)]


class EveryArchivesCopyRuns(_Case):
    def test_each_kept_row_runs_on_the_file_of_its_own_archive(self) -> None:
        handoff, triage = self.triaged(rows=self.all_rows())

        manifest = self.lease(self.project(handoff, triage, listing=_listing(ARCHIVES)))

        self.assertEqual("prepared", manifest["status"], manifest.get("download_failure"))
        self.assertEqual(4, len(manifest["input_candidates"]))
        built = build_repository_analysis_rows(manifest)
        self.assertEqual([], built["failures"])
        by_sample = {row["sample_id"]: row for row in built["rows"]}
        self.assertEqual({sample for sample, _archive, _member in ROWS}, set(by_sample))
        for sample, archive, member in ROWS:
            self.assertEqual(ARCHIVES[archive][member], Path(by_sample[sample]["file_path"]).read_bytes(), sample)
        # MS-DIAL names its outputs by file_name and writes beside the raw file: neither may be shared.
        self.assertEqual(4, len({row["file_name"].casefold() for row in built["rows"]}))
        self.assertEqual(4, len({(str(Path(row["file_path"]).parent), Path(row["file_path"]).stem) for row in built["rows"]}))

        lineage = {row["sample_id"]: row for row in manifest["input_lineage"]["rows"]}
        for index, (sample, archive, member) in enumerate(ROWS):
            row = lineage[sample]
            self.assertEqual((index, member, archive),
                             (row["triage_row_index"], row["triage_member_path"], row["triage_archive"]))
            self.assertEqual(archive, row["basis"]["listing"][0]["archive_name"])
            self.assertEqual(member, row["basis"]["listing"][0]["member"])
        block = manifest["project"]["repository_metadata"]["archive_placements"]
        self.assertEqual({CELLS: "a1", MEDIUM: "a2"}, {item["archive"]: item["placed_path"] for item in block["entries"]})
        self.assertEqual({"same_name_in_several_archives"}, {item["reason"] for item in block["entries"]})
        # Nothing the selection does not name stays in the unit's tree.
        names = {path.relative_to(manifest["input_directory"]).as_posix()
                 for path in Path(manifest["input_directory"]).rglob("*") if path.is_file()}
        self.assertEqual({"a1/S1.mzML", "a1/S2.mzML", "a2/S1.mzML", "a2/S2.mzML"}, names)

    def test_the_headers_and_the_cross_unit_check_read_each_file_as_its_own_row(self) -> None:
        rows = self.all_rows()
        rows[2][1]["ion_mode"] = "unknown"
        handoff, triage = self.triaged(rows=rows)
        manifest = self.lease(self.project(handoff, triage))
        manifest["raw_metadata_preflight"] = {"summary": {"per_file": [
            {"file": path, "outcome": "ok", "polarity": "Positive", "acquisition_mode": "DDA"}
            for path in manifest["input_candidates"]]}}

        result = cs.reconcile_curated_selection(manifest)

        self.assertEqual("agree", result["verdict"], result)
        self.assertEqual([], result["kept_rows_not_inspected"])
        self.assertEqual({(index, archive) for index, (_s, archive, _m) in enumerate(ROWS)},
                         {(item["row_index"], item["archive"]) for item in result["files"]})
        view = cs._unit_view(manifest, 0, "", {})
        self.assertEqual(4, len(view["inputs"]))

    def test_a_retry_gives_the_same_folders(self) -> None:
        handoff, triage = self.triaged(rows=self.all_rows())
        first = self.lease(self.project(handoff, triage))
        again = self.lease(first["project"])
        self.assertEqual("prepared", again["status"], again.get("download_failure"))
        self.assertEqual(first["input_candidates"], again["input_candidates"])
        self.assertEqual(first["project"]["repository_metadata"]["archive_placements"],
                         again["project"]["repository_metadata"]["archive_placements"])

    def test_added_members_of_one_name_are_samples_of_their_own(self) -> None:
        handoff, triage = self.triaged(added=[_item(CELLS, "S1.mzML", "qc"), _item(MEDIUM, "S1.mzML", "qc"),
                                              _item(CELLS, "S2.mzML", "qc")])

        project = self.project(handoff, triage, listing=_listing(ARCHIVES))

        self.assertEqual(["cells.zip/S1", "medium.zip/S1", "S2"], [row["sample_id"] for row in project["sample_metadata"]])
        self.assertEqual({"cells.zip/S1", "medium.zip/S1", "S2"},
                         {item["sample_id"] for item in project["class_proposal"]["assignments"]})
        manifest = self.lease(project)
        self.assertEqual("prepared", manifest["status"], manifest.get("download_failure"))
        built = build_repository_analysis_rows(manifest)
        self.assertEqual([], built["failures"])
        self.assertEqual({"cells.zip/S1": ARCHIVES[CELLS]["S1.mzML"], "medium.zip/S1": ARCHIVES[MEDIUM]["S1.mzML"],
                          "S2": ARCHIVES[CELLS]["S2.mzML"]},
                         {row["sample_id"]: Path(row["file_path"]).read_bytes() for row in built["rows"]})

    def test_the_second_archives_copy_alone_never_reads_as_the_firsts(self) -> None:
        for archive in (CELLS, MEDIUM):
            with self.subTest(archive=archive):
                self.root = self.base / f"only-{archive}"
                self.root.mkdir()
                handoff, triage = self.triaged(rows=[(0, _item(archive, "S1.mzML"))])
                manifest = self.lease(self.project(handoff, triage))
                self.assertEqual("prepared", manifest["status"], manifest.get("download_failure"))
                (only,) = manifest["input_candidates"]
                self.assertEqual(ARCHIVES[archive]["S1.mzML"], Path(only).read_bytes())
                left_out = {item["path"].casefold() for item in manifest["unattributed_members"]["left_out"]}
                self.assertIn("a2/s1.mzml" if archive == CELLS else "a1/s1.mzml", left_out)

    def test_a_path_the_selection_does_not_keep_no_longer_refuses_the_unit(self) -> None:
        handoff, triage = self.triaged(rows=[(0, _item(CELLS, "Only_cells.mzML"))])
        manifest = self.lease(self.project(handoff, triage))
        self.assertEqual("prepared", manifest["status"], manifest.get("download_failure"))
        self.assertEqual(["Only_cells.mzML"], [Path(item).name for item in manifest["input_candidates"]])

    def test_a_folder_named_like_an_archives_own_is_not_read_as_it(self) -> None:
        # medium.zip's own folder a1 would read as the first archive's: another prefix is taken.
        archives = {CELLS: {"S1.mzML": _bytes(2)}, MEDIUM: {"S1.mzML": _bytes(4), "a1/S1.mzML": _bytes(5)}}
        rows = [(0, _item(CELLS, "S1.mzML")), (1, _item(MEDIUM, "S1.mzML"))]
        handoff, triage = self.triaged(rows=rows, names=ROWS[:2], archives=archives)
        manifest = self.lease(self.project(handoff, triage))
        root = Path(manifest["input_directory"])
        self.assertEqual({root / "aa1" / "S1.mzML": _bytes(2), root / "aa2" / "S1.mzML": _bytes(4)},
                         {Path(item): Path(item).read_bytes() for item in manifest["input_candidates"]})

    def test_a_containers_archive_beside_the_bundles_gets_its_own_folder_too(self) -> None:
        # S1.raw.zip is listed in a folder and unpacks there; its S1.raw must not stand for a bundle's.
        archives = {name: {"S1.raw/_FUNC001.DAT": name.encode()} for name in (CELLS, MEDIUM, "S1.raw.zip")}
        rows = [(0, _item(CELLS, "S1.raw")), (1, _item("S1.raw.zip", "S1.raw"))]
        handoff, triage = self.triaged(rows=rows, names=ROWS[:2], archives=archives)
        handoff["files"][2]["path"] = "listed/S1.raw.zip"
        manifest = self.lease(self.project(handoff, triage))
        self.assertEqual("prepared", manifest["status"], manifest.get("download_failure"))
        built = build_repository_analysis_rows(manifest)
        self.assertEqual({"C1": b"cells.zip", "C2": b"S1.raw.zip"},
                         {row["sample_id"]: (Path(row["file_path"]) / "_FUNC001.DAT").read_bytes() for row in built["rows"]})

    def test_a_container_too_long_for_the_console_is_shortened_in_each_archive(self) -> None:
        deep = "/".join(["deposited_directory_" * 2] * 3)
        archives = {name: {f"{deep}/S1.raw/_FUNC001.DAT": name.encode(), f"{deep}/S2.raw/_FUNC001.DAT": b"left out"}
                    for name in (CELLS, MEDIUM)}
        rows = [(index, _item(name, f"{deep}/S1.raw")) for index, name in enumerate(archives)]
        handoff, triage = self.triaged(rows=rows, names=ROWS[:2], archives=archives)
        self.root = self.base / ("r" * 60)
        self.root.mkdir()
        manifest = self.lease(self.project(handoff, triage))
        self.assertEqual("prepared", manifest["status"], manifest.get("download_failure"))
        built = build_repository_analysis_rows(manifest)
        self.assertEqual({"C1": b"cells.zip", "C2": b"medium.zip"},
                         {row["sample_id"]: (Path(row["file_path"]) / "_FUNC001.DAT").read_bytes() for row in built["rows"]})
        self.assertEqual({"x1_1/S1.raw", "x2_1/S1.raw"},
                         {Path(item).relative_to(manifest["input_directory"]).as_posix()
                          for item in manifest["input_candidates"]})
        self.assertEqual({f"{deep}/S1.raw"}, {row["triage_member_path"] for row in manifest["input_lineage"]["rows"]})

    def test_vendor_folders_of_one_name_stay_whole(self) -> None:
        archives = {name: {f"S1.raw/{part}": f"{name} {part}".encode() for part in ("_HEADER.TXT", "_FUNC001.DAT")}
                    for name in (CELLS, MEDIUM)}
        rows = [(0, _item(CELLS, "S1.raw")), (1, _item(MEDIUM, "S1.raw"))]
        handoff, triage = self.triaged(rows=rows, names=ROWS[:2], archives=archives)
        manifest = self.lease(self.project(handoff, triage))
        self.assertEqual("prepared", manifest["status"], manifest.get("download_failure"))
        self.assertEqual({b"cells.zip _FUNC001.DAT", b"medium.zip _FUNC001.DAT"},
                         {(Path(item) / "_FUNC001.DAT").read_bytes() for item in manifest["input_candidates"]})

    def test_archives_that_agree_keep_their_layout(self) -> None:
        archives = {CELLS: {"C.mzML": _bytes(2), "Blank.mzML": SAME}, MEDIUM: {"M.mzML": _bytes(3), "Blank.mzML": SAME}}
        rows = [(0, _item(CELLS, "C.mzML")), (1, _item(MEDIUM, "M.mzML"))]
        handoff, triage = self.triaged(rows=rows, names=ROWS[:2], archives=archives)
        manifest = self.lease(self.project(handoff, triage))
        root = Path(manifest["input_directory"])
        self.assertEqual({root / "C.mzML", root / "M.mzML"}, {Path(item) for item in manifest["input_candidates"]})
        self.assertNotIn("archive_placements", manifest["project"]["repository_metadata"])
        self.assertNotIn("triage_archive", manifest["input_lineage"]["rows"][0])


class AnArchiveIsWhatThisUnitsOwnEntryNames(_Case):
    """The download store keeps the name under which bytes were first fetched, by any unit of the accession."""

    PACKED = {name: _zip(ARCHIVES[name]) for name in (CELLS, MEDIUM)}

    def kept_from(self, names: tuple[str, str], packed: dict[str, bytes]) -> dict:
        rows = [(0, _item(names[0], "S1.mzML")), (1, _item(names[1], "S1.mzML"))]
        handoff, triage = self.triaged(rows=rows, names=ROWS[:2], packed=packed)
        manifest = self.lease(self.project(handoff, triage))
        self.assertEqual("prepared", manifest["status"], manifest.get("download_failure"))
        for row, archive in zip(sorted(manifest["input_lineage"]["rows"], key=lambda item: item["sample_id"]), names):
            self.assertEqual(archive, row["triage_archive"])
            self.assertTrue(row["source"]["archive"]["url"].endswith("/" + archive), row["source"]["archive"]["url"])
        built = build_repository_analysis_rows(manifest)
        self.assertEqual([], built["failures"])
        return {row["sample_id"]: Path(row["file_path"]).read_bytes() for row in built["rows"]}

    def test_a_deposit_whose_two_files_were_exchanged_is_read_by_the_names_it_has_now(self) -> None:
        cells, medium = ARCHIVES[CELLS]["S1.mzML"], ARCHIVES[MEDIUM]["S1.mzML"]
        self.unit = "AN-SYN-FIRST"
        self.assertEqual({"C1": cells, "C2": medium}, self.kept_from((CELLS, MEDIUM), self.PACKED))
        self.unit = "AN-SYN-SECOND"
        exchanged = {CELLS: self.PACKED[MEDIUM], MEDIUM: self.PACKED[CELLS]}
        self.assertEqual({"C1": medium, "C2": cells}, self.kept_from((CELLS, MEDIUM), exchanged))

    def test_bytes_another_unit_fetched_under_another_name_are_this_units_archive(self) -> None:
        self.unit = "AN-SYN-FIRST"
        self.kept_from(("pellet.zip", MEDIUM), {"pellet.zip": self.PACKED[CELLS], MEDIUM: self.PACKED[MEDIUM]})
        self.unit = "AN-SYN-SECOND"
        got = self.kept_from((CELLS, MEDIUM), self.PACKED)
        self.assertEqual({"C1": ARCHIVES[CELLS]["S1.mzML"], "C2": ARCHIVES[MEDIUM]["S1.mzML"]}, got)

    def test_a_sample_that_names_its_archive_gets_it_whatever_the_store_calls_it(self) -> None:
        packed = _zip({"Run_7.mzML": _bytes(7)})
        for self.unit, name in (("AN-SYN-FIRST", "pellet.zip"), ("AN-SYN-SECOND", CELLS)):
            handoff, _triage = self.triaged(names=ROWS[:1], packed={name: packed})
            handoff["sample_metadata"][0]["raw_file"] = name
            project, _workspace = mcp_server._project_from_analysis_unit_handoff(handoff)
            manifest = self.lease(project)
            self.assertEqual(["C1"], [row["sample_id"] for row in manifest["input_lineage"]["rows"]], name)
            self.assertEqual("" if name != CELLS else CELLS,
                             manifest["archive_extractions"][0].get("unit_archive_name", ""))

    def test_two_names_of_one_archive_are_two_archives_of_the_unit(self) -> None:
        packed = {CELLS: self.PACKED[CELLS], "copy.zip": self.PACKED[CELLS], MEDIUM: self.PACKED[MEDIUM]}
        for number, name in enumerate((CELLS, "copy.zip")):
            with self.subTest(archive=name):
                self.unit = f"AN-SYN-{number}"
                got = self.kept_from((name, MEDIUM), packed)
                self.assertEqual({"C1": ARCHIVES[CELLS]["S1.mzML"], "C2": ARCHIVES[MEDIUM]["S1.mzML"]}, got)
        self.unit = "AN-SYN-BOTH"
        with self.assertRaisesRegex(cs.CuratedSelectionError, "same content"):
            self.kept_from((CELLS, "copy.zip"), packed)


class WhatIsAmbiguousStaysRefused(_Case):
    def test_without_a_curated_selection_the_unit_is_refused_as_before(self) -> None:
        handoff, _triage = self.triaged(names=[("S1", CELLS, "S1.mzML")])
        handoff["sample_metadata"][0]["raw_file"] = "S1.mzML"
        project, _workspace = mcp_server._project_from_analysis_unit_handoff(handoff)
        with self.assertRaises(MaterializationCollision):
            self.lease(project)

    def test_without_the_download_store_the_unit_is_refused_as_before(self) -> None:
        handoff, triage = self.triaged(rows=self.all_rows())
        with self.assertRaises(ArchiveError):
            self.lease(self.project(handoff, triage), store_mode="never")

    def test_a_kept_path_of_two_archives_needs_an_archive_on_every_item(self) -> None:
        handoff, triage = self.triaged(rows=[(0, _item(CELLS, "S1.mzML")), (1, _item(None, "S1.mzML"))])
        with self.assertRaises(cs.CuratedSelectionError) as caught:
            self.project(handoff, triage)
        self.assertEqual(cs.CURATED_SELECTION_MEMBER_UNRESOLVED, caught.exception.code)

    def test_a_kept_item_naming_no_archive_of_the_unit_is_refused_at_the_lease(self) -> None:
        for name in (None, "other.zip"):
            with self.subTest(archive=name):
                self.root = self.base / f"named-{name}"
                self.root.mkdir()
                handoff, triage = self.triaged(rows=[(0, _item(name, "S1.mzML"))])
                with self.assertRaises(cs.CuratedSelectionError) as caught:
                    self.lease(self.project(handoff, triage))
                self.assertEqual(cs.CURATED_SELECTION_MEMBER_UNRESOLVED, caught.exception.code)
                failure = caught.exception.download_failure
                self.assertEqual(cs.CURATED_SELECTION_MEMBER_UNRESOLVED, failure["reason_code"])
                self.assertFalse(failure["retryable"])
                self.assertEqual("extract", failure["stage"])

    def test_one_content_kept_from_two_archives_is_never_analysed_twice(self) -> None:
        handoff, triage = self.triaged(added=[_item(CELLS, "Blank.mzML", "blank"), _item(MEDIUM, "Blank.mzML", "blank")])
        with self.assertRaisesRegex(cs.CuratedSelectionError, "same content"):
            self.project(handoff, triage, listing=_listing(ARCHIVES))
        # Without a listing the decision record binds, the lease finds it.
        with self.assertRaisesRegex(cs.CuratedSelectionError, "same content"):
            self.lease(self.project(handoff, triage))

    def test_one_content_is_found_twice_where_the_listing_has_no_crc32(self) -> None:
        # Two tars, and a tar beside a zip: equal sizes are compared byte by byte.
        other = bytes(reversed(SAME))
        for name, twin in (("cells.tar.gz", "medium.tar.gz"), ("cells.zip", "medium.tar.gz")):
            for notes in ({}, {"notes.txt": b"other"}):
                with self.subTest(archives=(name, twin), differ=bool(notes)):
                    self.root = self.base / f"{name}-{len(notes)}"
                    self.root.mkdir()
                    archives = {name: {"S1.mzML": SAME, "notes.txt": b"one"},
                                twin: {"S1.mzML": SAME, "notes.txt": b"one", **notes}}
                    rows = [(0, _item(name, "S1.mzML")), (1, _item(twin, "S1.mzML"))]
                    handoff, triage = self.triaged(rows=rows, names=ROWS[:2], archives=archives)
                    with self.assertRaisesRegex(cs.CuratedSelectionError, "same content"):
                        self.lease(self.project(handoff, triage))
        self.root = self.base / "differ"
        self.root.mkdir()
        archives = {"cells.tar.gz": {"S1.mzML": SAME}, "medium.tar.gz": {"S1.mzML": other}}
        rows = [(0, _item("cells.tar.gz", "S1.mzML")), (1, _item("medium.tar.gz", "S1.mzML"))]
        handoff, triage = self.triaged(rows=rows, names=ROWS[:2], archives=archives)
        manifest = self.lease(self.project(handoff, triage))
        self.assertEqual({SAME, other}, {Path(item).read_bytes() for item in manifest["input_candidates"]})

    def test_what_the_documents_say_stays_refused(self) -> None:
        # docs/archive_placement.md: members under FILES/, and a loose file beside the archives.
        archives = {name: {"FILES/S1.mzML": ARCHIVES[name]["S1.mzML"]} for name in (CELLS, MEDIUM)}
        rows = [(0, _item(CELLS, "FILES/S1.mzML")), (1, _item(MEDIUM, "FILES/S1.mzML"))]
        handoff, triage = self.triaged(rows=rows, names=ROWS[:2], archives=archives)
        with self.assertRaisesRegex(ValueError, "not in the download"):
            self.lease(self.project(handoff, triage))
        self.root = self.base / "loose"
        self.root.mkdir()
        rows = [(0, _item(CELLS, "S1.mzML")), (1, _item(MEDIUM, "S1.mzML")), (2, _item(None, "S9.mzML"))]
        handoff, triage = self.triaged(rows=rows, names=ROWS[:3])
        url = "https://repository.invalid/S9.mzML"
        self.payloads[url] = _bytes(9)
        handoff["files"].append({"path": "S9.mzML", "role": "raw", "size_bytes": len(_bytes(9)), "checksum": "",
                                 "download_url": url})
        with self.assertRaisesRegex(cs.CuratedSelectionError, "no archive"):
            self.lease(self.project(handoff, triage))

    def test_a_member_its_archive_does_not_hold_is_never_taken_from_another(self) -> None:
        handoff, triage = self.triaged(rows=[(0, _item(CELLS, "S1.mzML")), (1, _item(MEDIUM, "Only_cells.mzML"))])
        with self.assertRaisesRegex(ValueError, "not in the download: Only_cells.mzML"):
            self.lease(self.project(handoff, triage))

    def test_one_content_under_two_names_is_refused_where_the_archives_differ(self) -> None:
        archives = {CELLS: {"S1.mzML": _bytes(2), "S2.mzML": SAME}, MEDIUM: {"S1.mzML": _bytes(4), "S3.mzML": SAME}}
        rows = [(0, _item(CELLS, "S2.mzML")), (1, _item(MEDIUM, "S3.mzML"))]
        handoff, triage = self.triaged(rows=rows, names=ROWS[:2], archives=archives)
        with self.assertRaisesRegex(cs.CuratedSelectionError, "same content"):
            self.lease(self.project(handoff, triage))

    def test_a_persons_acquisition_decision_by_path_is_refused_there(self) -> None:
        handoff, triage = self.triaged(rows=self.all_rows())
        project = self.project(handoff, triage)
        project["repository_metadata"]["curated_selection"][PERSON_ACQUISITION_FIELD] = {"by_input": {}}
        with self.assertRaisesRegex(cs.CuratedSelectionError, "by path alone"):
            self.lease(project)

    def test_a_child_names_its_members_by_path_so_it_cannot_tell_the_archives_apart(self) -> None:
        children = [{"child_key": "one", "ion_mode": "positive", "acquisition_mode": "DDA",
                     "member_paths": ["S1.mzML", "S2.mzML"]}]
        handoff, triage = self.triaged(rows=self.all_rows(), children=children)
        with self.assertRaises(cs.CuratedSelectionError) as caught:
            self.project(handoff, triage, child_key="one")
        self.assertEqual(cs.CURATED_SELECTION_MEMBER_UNRESOLVED, caught.exception.code)


class TheIdentityCarriesTheArchive(_Case):
    def test_the_selection_hash_takes_each_archives_own_content(self) -> None:
        listing = _listing(ARCHIVES)
        _handoff, triage = self.triaged(rows=self.all_rows())
        entries = {entry["sample_row_index"]: entry for entry in cs.selection_canonical(triage, listing)}
        for index, (_sample, archive, member) in enumerate(ROWS):
            self.assertEqual((archive, len(ARCHIVES[archive][member])),
                             (entries[index]["archive_name"], entries[index]["size"]))
        self.assertEqual(4, len({entry["crc32"] for entry in entries.values()}))
        # A path is still one entry of the listing, and an item without an archive still reads the first archive's.
        self.assertEqual(4, len(listing))
        triage["rows"] = triage["rows"][:1]
        triage["rows"][0]["archive"] = None
        self.assertEqual(CELLS, cs.selection_canonical(triage, listing)[0]["archive_name"])

    def test_an_archive_the_listing_does_not_have_gets_no_other_archives_content(self) -> None:
        def entry(archive: str, member: str) -> tuple:
            _handoff, triage = self.triaged(rows=[(0, _item(archive, member))])
            (one,) = cs.selection_canonical(triage, _listing(ARCHIVES))
            return one["archive_name"], one["crc32"], one["size"]

        self.assertEqual(("my_medium.zip", None, None), entry("my_medium.zip", "S1.mzML"))
        # Where every archive holds the same content, or only one holds the path, there is nothing to confuse.
        self.assertEqual(("my_medium.zip", f"{zlib.crc32(SAME):08X}", len(SAME)), entry("my_medium.zip", "Blank.mzML"))
        self.assertEqual(len(ARCHIVES[CELLS]["Only_cells.mzML"]), entry("my_cells.zip", "Only_cells.mzML")[2])
        # Two such names are not said to hold one content: the lease, which knows the archives, refuses them.
        cs._refuse_ambiguous_archives([_item("x.zip", "S1.mzML"), _item("y.zip", "S1.mzML")], "U", None,
                                      _listing(ARCHIVES))

    def test_a_whole_archive_entry_moves_only_its_own_archives_paths(self) -> None:
        entries = [{"archive": CELLS, "source_path": "", "placed_path": "a1"},
                   {"archive": MEDIUM, "source_path": "", "placed_path": "a2"},
                   {"archive": MEDIUM, "source_path": "deep/S1.d", "placed_path": "x2_1/S1.d"}]
        self.assertEqual("a1/deep/S1.d", relocate("deep/S1.d", entries, archive=CELLS))
        self.assertEqual("x2_1/S1.d/AcqData", relocate("deep/S1.d/AcqData", entries, archive=MEDIUM))
        self.assertEqual("deep/S1.d", relocate("x2_1/S1.d", entries, reverse=True))
        self.assertEqual("deep/S1.d", relocate("a1/deep/S1.d", entries, reverse=True))
        self.assertEqual("S1.mzML", relocate("S1.mzML", entries, archive="third.zip"))
        with self.assertRaisesRegex(ValueError, "Ambiguous"):
            relocate("S1.mzML", entries)

    def test_the_split_of_a_unit_keeps_only_its_own_archives_row(self) -> None:
        handoff, triage = self.triaged(rows=self.all_rows())
        manifest = self.lease(self.project(handoff, triage))
        manifest["input_candidates"] = [item for item in manifest["input_candidates"]
                                        if Path(item).read_bytes() == ARCHIVES[MEDIUM]["S1.mzML"]]
        repository_reanalysis._subset_split_curated_selection(manifest, {})
        block = manifest["project"]["repository_metadata"]["curated_selection"]
        self.assertEqual([(2, MEDIUM, "S1.mzML")],
                         [(row["row_index"], row["archive"], row["member_path"]) for row in block["rows_kept"]])

    def test_the_split_of_a_unit_keeps_every_row_that_names_one_of_its_files(self) -> None:
        archives = {CELLS: {"S1.mzML": _bytes(2), "S2.mzML": _bytes(3)}}
        rows = [(0, _item(CELLS, "S1.mzML")), (1, _item(CELLS, "S1.mzML")), (2, _item(CELLS, "S2.mzML"))]
        handoff, triage = self.triaged(rows=rows, names=ROWS[:3], archives=archives)
        manifest = {"project": self.project(handoff, triage), "input_directory": str(self.base / "data"),
                    "input_candidates": [str(self.base / "data" / "S1.mzML")]}
        repository_reanalysis._subset_split_curated_selection(manifest, {})
        block = manifest["project"]["repository_metadata"]["curated_selection"]
        self.assertEqual([0, 1], [row["row_index"] for row in block["rows_kept"]])


class EveryFileHasAnOrderOfItsOwn(_Case):
    def ordered(self, names: list[str]) -> tuple[list[tuple[str, int]], str]:
        archives = {archive: {f"{name}.mzML": _bytes(2 + index + 20 * number) for index, name in enumerate(names)}
                    for number, archive in enumerate((CELLS, MEDIUM))}
        kept = [(f"{archive[0]}{index}", archive, member) for archive in archives
                for index, member in enumerate(archives[archive])]
        rows = [(index, _item(archive, member)) for index, (_sample, archive, member) in enumerate(kept)]
        handoff, triage = self.triaged(rows=rows, names=kept, archives=archives)
        manifest = self.lease(self.project(handoff, triage))
        built = build_repository_analysis_rows(manifest)
        record = order_rows(manifest, built)
        found = [(Path(row["file_path"]).relative_to(manifest["input_directory"]).as_posix(), row["analytical_order"])
                 for row in built["rows"]]
        self.assertEqual([order for _path, order in found], [item["analytical_order"] for item in record["files"]])
        return found, record["order_source"]

    def test_two_files_of_one_name_never_share_a_number(self) -> None:
        self.assertEqual(
            ([("a1/S1.mzML", 1), ("a1/S2.mzML", 2), ("a2/S1.mzML", 3), ("a2/S2.mzML", 4)], "listing"),
            self.ordered(["S1", "S2"]),
        )

    def test_an_order_the_names_give_stays_where_only_the_blanks_share_theirs(self) -> None:
        names = ["Run_1", "Run_2", "Run_3", "Run_4", "Blank", "Blank"]
        order = distinct_injection_order(names[::-1])
        self.assertEqual(("embedded", [5, 6, 4, 3, 2, 1]), (order["chosen"], order["orders"]))

    def test_an_ordinary_unit_keeps_the_numbers_it_had(self) -> None:
        archives = {CELLS: {f"{folder}/{name}.mzML": _bytes(number + 2)
                            for number, (folder, name) in enumerate((f, n) for f in "xy" for n in ("S1", "S2"))}}
        rows = [(index, _item(CELLS, member)) for index, member in enumerate(archives[CELLS])]
        handoff, triage = self.triaged(rows=rows, archives=archives)
        manifest = self.lease(self.project(handoff, triage))
        built = build_repository_analysis_rows(manifest)
        self.assertEqual([3, 4, 3, 4], [row["analytical_order"] for row in built["rows"]])
        self.assertEqual("listing", order_rows(manifest, built)["order_source"])


if __name__ == "__main__":
    unittest.main()
