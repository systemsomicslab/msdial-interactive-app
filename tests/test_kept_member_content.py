"""A kept member has the size and CRC32 its approved listing gives it, or the unit is refused.

The selection hash a person approves states them for each kept member, so what the lease unpacks has to agree: a
deposit whose two archives were exchanged after the approval would else give each sample the other's file in silence.
Synthetic accessions, archives and names only.
"""

from __future__ import annotations

import csv
import io
import json
import re
import unittest
import zlib
from pathlib import Path
from unittest.mock import patch

from msdial_app import curated_selection as cs
from msdial_app import kept_member_content, repository_reanalysis
from msdial_app.repository_analysis_rows import build_repository_analysis_rows
from msdial_app.repository_reanalysis import create_download_lease, project_from_dict, read_manifest
from test_accession_download_store import _Client, _zip
from test_mzxml_conversion import dda_32
from test_same_name_in_several_archives import ACCESSION, ARCHIVES, CELLS, MEDIUM, ROWS, _bytes, _Case, _item, _listing, _tar

CODE = cs.CURATED_SELECTION_CONTENT_MISMATCH
FIRST = ROWS[:1]


def _crc(data: bytes) -> str:
    return f"{zlib.crc32(data):08X}"


def _table(rows: list[dict]) -> dict:
    """A listing as a decision record binds it, from rows of any of its columns."""
    text = io.StringIO()
    names = ("archive", "path", "size", "crc32", "type", "depth", "disposition")
    writer = csv.DictWriter(text, fieldnames=names, delimiter="\t", lineterminator="\n", restval="")
    writer.writeheader()
    writer.writerows(rows)
    return cs.parse_archive_listing(text.getvalue().encode("utf-8"))


def _twin(data: bytes) -> bytes:
    """Other bytes of the same size: one character of a number is another."""
    other = data.replace(b"synthetic", b"synthetiC", 1)
    other = other if other != data else bytes([data[0] ^ 1]) + data[1:]
    assert len(other) == len(data) and other != data
    return other


class _Kept(_Case):
    def run_unit(self, *, names, rows, archives, listing, packed=None, store_mode="always") -> dict:
        """The lease of a unit whose approved ``listing`` may say otherwise than what its ``archives`` hold now."""
        handoff, triage = self.triaged(rows=rows, names=names, archives=archives, packed=packed)
        return self.lease(self.project(handoff, triage, listing=listing), store_mode=store_mode)

    def refused(self, **unit) -> dict:
        with self.assertRaises(cs.CuratedSelectionError) as caught:
            self.run_unit(**unit)
        self.assertEqual(CODE, caught.exception.code, caught.exception)
        return caught.exception.download_failure

    def one(self, archive: str, member: str, content: bytes, listing: dict, **more) -> dict:
        return {"names": FIRST, "rows": [(0, _item(archive, member))], "archives": {archive: {member: content}},
                "listing": listing, **more}

    @staticmethod
    def checked(manifest: dict) -> dict | None:
        (stage,) = [entry for entry in manifest["lease_stages"] if entry["stage"] == "extract"]
        return stage.get("kept_member_content")


class AnExchangedDepositIsRefused(_Kept):
    KEPT = [(0, _item(CELLS, "S1.mzML")), (1, _item(MEDIUM, "S1.mzML"))]
    NAMES = [("C1", CELLS, "S1.mzML"), ("M1", MEDIUM, "S1.mzML")]
    # Packed once, so the same two objects of the store stand under each other's name.
    PACKED = {name: _zip(ARCHIVES[name]) for name in (CELLS, MEDIUM)}
    EXCHANGED = {CELLS: PACKED[MEDIUM], MEDIUM: PACKED[CELLS]}

    def test_two_archives_whose_contents_were_exchanged_after_the_approval(self) -> None:
        for store_mode in ("always", "never"):
            with self.subTest(store=store_mode):
                self.root = self.base / f"x-{store_mode}"
                self.root.mkdir()
                packed, names, rows = self.EXCHANGED, self.NAMES, self.KEPT
                if store_mode == "never":  # without the store, archives that share a differing path are refused before
                    packed, names, rows = {CELLS: packed[CELLS]}, names[:1], rows[:1]
                failure = self.refused(names=names, rows=rows, archives=None, packed=packed, listing=_listing(ARCHIVES),
                                       store_mode=store_mode)
                self.assertEqual((CODE, False, "extract"),
                                 (failure["reason_code"], failure["retryable"], failure["stage"]))
                first = failure["refusal"]["members"][0]
                approved, found = ARCHIVES[CELLS]["S1.mzML"], ARCHIVES[MEDIUM]["S1.mzML"]
                self.assertEqual(("S1.mzML", CELLS), (first["member_path"], first["archive"]))
                self.assertEqual({"archive": CELLS, "size": len(approved), "crc32": _crc(approved)}, first["approved"])
                self.assertEqual({"archive": CELLS, "size": len(found), "crc32": _crc(found)}, first["found"])
                self.assertEqual(len(rows), failure["refusal"]["member_count"])
                for said in ("S1.mzML", CELLS, str(len(approved)), _crc(approved), str(len(found)), _crc(found)):
                    self.assertIn(said, failure["reason"])
                # A campaign reads this after it may have discarded the raw data: the words hold then too.
                self.assertNotIn("Nothing was deleted", failure["reason"])
                self.assertIn("The comparison itself deleted nothing", failure["reason"])

    def test_a_refusal_deletes_nothing_and_a_retry_gives_it_again(self) -> None:
        unit = {"names": self.NAMES, "rows": self.KEPT, "archives": None, "packed": self.EXCHANGED,
                "listing": _listing(ARCHIVES)}
        first = self.refused(**unit)
        kept = {path.relative_to(self.root).as_posix(): path.stat().st_size
                for path in self.root.rglob("*") if path.is_file() and {"obj", "t"} & set(path.parts)}
        self.assertEqual(2, sum(1 for name in kept if "/obj/" in name))
        self.assertEqual(7, sum(1 for name in kept if "/t/" in name))
        again = self.refused(**unit)
        self.assertEqual(first["refusal"], again["refusal"])
        self.assertEqual([], self.client.calls)  # the store still holds both archives
        for name, size in kept.items():
            self.assertEqual(size, (self.root / name).stat().st_size, name)
        (manifest,) = [path for path in self.root.rglob("run-manifest.json")] or [None]
        self.assertEqual("download_failed", read_manifest(manifest)["status"])

    def test_the_exchange_is_seen_before_and_after_a_unit_that_had_it_right(self) -> None:
        # The store knows each archive by the name under which any unit first fetched its bytes. That name is the other
        # archive's in one of the two deposits, and says nothing of this unit's archives.
        unit = {"names": self.NAMES, "rows": self.KEPT, "archives": None, "listing": _listing(ARCHIVES)}
        for number, order in enumerate(((self.PACKED, self.EXCHANGED), (self.EXCHANGED, self.PACKED, self.EXCHANGED))):
            self.root = self.base / f"order-{number}"
            self.root.mkdir()
            for packed in order:
                with self.subTest(order=number, exchanged=packed is self.EXCHANGED):
                    if packed is self.EXCHANGED:
                        self.assertEqual(2, self.refused(packed=packed, **unit)["refusal"]["member_count"])
                        continue
                    # Also the retry of the refused unit, once the deposit is corrected.
                    manifest = self.run_unit(packed=packed, **unit)
                    self.assertEqual("prepared", manifest["status"], manifest.get("download_failure"))
                    self.assertEqual({"C1": ARCHIVES[CELLS]["S1.mzML"], "M1": ARCHIVES[MEDIUM]["S1.mzML"]},
                                     {row["sample_id"]: Path(row["file_path"]).read_bytes()
                                      for row in build_repository_analysis_rows(manifest)["rows"]})

    def test_the_same_size_with_other_bytes_is_another_file(self) -> None:
        content = _bytes(3)
        failure = self.refused(**self.one(CELLS, "S1.mzML", _twin(content), _listing({CELLS: {"S1.mzML": content}})))
        (member,) = failure["refusal"]["members"]
        self.assertEqual(member["approved"]["size"], member["found"]["size"])
        self.assertNotEqual(member["approved"]["crc32"], member["found"]["crc32"])

    def test_an_added_member_is_held_to_its_listing_too(self) -> None:
        handoff, triage = self.triaged(added=[_item(CELLS, "S1.mzML", "qc")], names=FIRST,
                                       archives={CELLS: {"S1.mzML": _bytes(4)}})
        with self.assertRaises(cs.CuratedSelectionError) as caught:
            self.lease(self.project(handoff, triage, listing=_listing({CELLS: {"S1.mzML": _bytes(2)}})))
        self.assertEqual(CODE, caught.exception.code)

    def test_a_changed_file_the_selection_does_not_keep_refuses_nothing(self) -> None:
        archives = {CELLS: {**ARCHIVES[CELLS], "S2.mzML": _bytes(20)}}
        manifest = self.run_unit(names=FIRST, rows=[(0, _item(CELLS, "S1.mzML"))], archives=archives,
                                 listing=_listing(ARCHIVES))
        self.assertEqual("prepared", manifest["status"])

    def test_a_member_that_moved_below_another_folder_is_still_compared(self) -> None:
        # The lease takes a file less its first folder for the declared one; so does the comparison.
        listing = _listing({CELLS: {"S1.mzML": _bytes(2)}})
        same = self.run_unit(**{**self.one(CELLS, "S1.mzML", b"", listing),
                                "archives": {CELLS: {"data/S1.mzML": _bytes(2)}}})
        self.assertEqual((1, 0), (self.checked(same)["matched"], self.checked(same)["not_found"]))
        self.root = self.base / "moved"
        self.root.mkdir()
        self.refused(**{**self.one(CELLS, "S1.mzML", b"", listing), "archives": {CELLS: {"data/S1.mzML": _bytes(4)}}})

    def test_the_content_of_the_one_archive_the_listing_has_is_what_was_approved(self) -> None:
        # The selection hash holds cells.zip's size and CRC32 for the item that names medium.zip.
        listing = _listing({CELLS: {"S1.mzML": _bytes(2)}})
        failure = self.refused(**self.one(MEDIUM, "S1.mzML", _bytes(4), listing))
        (member,) = failure["refusal"]["members"]
        self.assertEqual((MEDIUM, CELLS, MEDIUM),
                         (member["archive"], member["approved"]["archive"], member["found"]["archive"]))
        self.assertIn("the archive named is not the one listed: the listing has S1.mzML in cells.zip, not in medium.zip",
                      failure["reason"])
        # Not where the item names the listed archive, or none, or the listing writes the same name another way.
        for number, (named, listed_as) in enumerate(((CELLS, CELLS), (None, CELLS), ("a b.zip", "a_b.zip"))):
            with self.subTest(named=named, listed=listed_as):
                self.root = self.base / f"named-{number}"
                self.root.mkdir()
                unit = self.one(named or CELLS, "S1.mzML", _bytes(4), _listing({listed_as: {"S1.mzML": _bytes(2)}}))
                packed = {(named or CELLS).replace(" ", "%20"): _zip({"S1.mzML": _bytes(4)})}
                failure = self.refused(**{**unit, "rows": [(0, _item(named, "S1.mzML"))], "packed": packed})
                self.assertNotIn("not the one listed", failure["reason"])


class WhatTheListingLeavesOutIsNotCompared(_Kept):
    def test_a_tar_whose_listing_has_no_crc32_is_held_to_its_size(self) -> None:
        name, content = "cells.tar.gz", _bytes(3)
        listing = _table([{"archive": name, "path": "S1.mzML", "size": len(content)}])
        manifest = self.run_unit(**self.one(name, "S1.mzML", _twin(content), listing))
        self.assertEqual((1, 1, 0), tuple(self.checked(manifest)[key] for key in
                                          ("matched", "by_size_only", "crc32_bytes_read")))
        self.root = self.base / "longer"
        self.root.mkdir()
        failure = self.refused(**self.one(name, "S1.mzML", _bytes(4), listing))
        self.assertEqual({"archive": name, "size": len(content), "crc32": None}, failure["refusal"]["members"][0]["approved"])

    def test_a_tar_whose_listing_has_a_computed_crc32_is_read(self) -> None:
        name, content = "cells.tar.gz", _bytes(3)
        listing = _listing({name: {"S1.mzML": content}})
        manifest = self.run_unit(**self.one(name, "S1.mzML", content, listing))
        checked = self.checked(manifest)
        self.assertEqual((1, 0, 1, len(content)), tuple(checked[key] for key in (
            "matched", "crc32_from_archive_directory", "crc32_computed", "crc32_bytes_read")))
        self.root = self.base / "other"
        self.root.mkdir()
        failure = self.refused(**self.one(name, "S1.mzML", _twin(content), listing))
        self.assertEqual(_crc(_twin(content)), failure["refusal"]["members"][0]["found"]["crc32"])
        self.root = self.base / "longer"
        self.root.mkdir()
        with patch.object(kept_member_content, "_crc32_of", side_effect=AssertionError("another size needs no reading")):
            self.refused(**self.one(name, "S1.mzML", _bytes(9), listing))

    def test_a_listing_with_no_size_is_compared_by_its_crc32(self) -> None:
        listing = _table([{"archive": CELLS, "path": "S1.mzML", "crc32": _crc(_bytes(2)).lower()}])
        manifest = self.run_unit(**self.one(CELLS, "S1.mzML", _bytes(2), listing))
        self.assertEqual((1, 0), (self.checked(manifest)["matched"], self.checked(manifest)["by_size_only"]))
        self.root = self.base / "other"
        self.root.mkdir()
        failure = self.refused(**self.one(CELLS, "S1.mzML", _bytes(4), listing))
        self.assertIsNone(failure["refusal"]["members"][0]["approved"]["size"])

    def test_a_listing_that_says_nothing_of_the_kept_member_is_recorded_as_that(self) -> None:
        for number, (listing, why) in enumerate((
            (_table([{"archive": CELLS, "path": "S1.mzML"}]), "no_size_or_crc32_listed"),
            (_listing({CELLS: {"S9.mzML": b"other"}}), "not_in_listing"),
            (None, None),
        )):
            with self.subTest(listing=number):
                self.root = self.base / f"none-{number}"
                self.root.mkdir()
                manifest = self.run_unit(**self.one(CELLS, "S1.mzML", _bytes(4), listing))
                self.assertEqual("prepared", manifest["status"])
                (row,) = cs.curated_block(manifest)["rows_kept"]
                self.assertNotIn("listed", row)
                self.assertEqual(why, row.get("not_compared_because"))
                checked = self.checked(manifest)
                if why is None:  # no listing was bound: the unit records what it always did
                    self.assertIsNone(checked)
                    continue
                self.assertEqual((1, 0, 1, {why: 1}), tuple(checked[key] for key in (
                    "members", "matched", "not_compared", "not_compared_because")))

    def test_one_member_the_listing_has_and_one_it_has_not(self) -> None:
        manifest = self.run_unit(names=ROWS[:2], rows=[(0, _item(CELLS, "S1.mzML")), (1, _item(CELLS, "S2.mzML"))],
                                 archives=ARCHIVES, listing=_listing({CELLS: {"S1.mzML": _bytes(2)}}))
        checked = self.checked(manifest)
        self.assertEqual((2, 1, 1, {"not_in_listing": 1}), tuple(checked[key] for key in (
            "members", "matched", "not_compared", "not_compared_because")))

    def test_a_selection_made_before_the_listed_values_says_so_at_its_next_lease(self) -> None:
        handoff, triage = self.triaged(rows=[(0, _item(CELLS, "S1.mzML"))], names=FIRST, archives={CELLS: {"S1.mzML": _bytes(4)}})
        project = self.project(handoff, triage, listing=_listing({CELLS: {"S1.mzML": _bytes(4)}}))
        del project["repository_metadata"]["curated_selection"]["rows_kept"][0]["listed"]  # as 0.5.87 made it
        checked = self.checked(self.lease(project))
        self.assertEqual({"selection_has_no_listed_values": 1}, checked["not_compared_because"])

    def test_a_record_that_binds_an_empty_listing_says_so_too(self) -> None:
        from msdial_app import mcp_server

        handoff, triage = self.triaged(rows=[(0, _item(CELLS, "S1.mzML"))], names=FIRST, archives={CELLS: {"S1.mzML": _bytes(4)}})
        project, _workspace = mcp_server._project_from_analysis_unit_handoff(handoff, curated_selection={
            "triage": triage, "triage_sha256": "cd" * 32, "triage_path": "synthetic.json", "handoff_file_sha256": "ab" * 32,
            "listing": _table([]), "record": {"archive_listings": [{"path": "empty.tsv", "entries": 0}]}, "child_key": ""})
        self.assertEqual({"not_in_listing": 1}, self.checked(self.lease(project))["not_compared_because"])

    def test_a_unit_without_a_curated_selection_is_not_compared(self) -> None:
        handoff, _triage = self.triaged(names=[("S1", CELLS, "S1.mzML")], archives={CELLS: {"S1.mzML": _bytes(4)}})
        handoff["sample_metadata"][0]["raw_file"] = "S1.mzML"
        from msdial_app import mcp_server
        project, _workspace = mcp_server._project_from_analysis_unit_handoff(handoff)
        with patch.object(repository_reanalysis, "_read_members_listing",
                          wraps=repository_reanalysis._read_members_listing) as read:
            manifest = self.lease(project)
        self.assertEqual("prepared", manifest["status"], manifest.get("download_failure"))
        self.assertIsNone(self.checked(manifest))
        self.assertEqual(1, read.call_count)  # the one reading the extraction itself needs


class EveryKindOfMember(_Kept):
    PARTS = {"S1.raw/_HEADER.TXT": b"header", "S1.raw/_FUNC001.DAT": b"function one", "S1.raw/sub/_x.INF": b"info"}

    def test_a_vendor_folder_is_the_files_it_was_approved_with(self) -> None:
        extra = {"S1.raw/.DS_Store": b"dropped", "S1.raw/empty.txt": b"", "S2.raw/_FUNC001.DAT": b"another"}
        for number, archive in enumerate((CELLS, "cells.tar.gz")):
            with self.subTest(archive=archive):
                self.root = self.base / f"whole-{number}"
                self.root.mkdir()
                held = {**self.PARTS, **extra}
                unit = {"names": FIRST, "rows": [(0, _item(archive, "S1.raw"))]}
                listing = _table([
                    # The rows a listing of the download store has for folders, beside those of the files.
                    {"archive": archive, "path": "S1.raw", "size": 0, "type": "dir"},
                    {"archive": archive, "path": "S1.raw/sub", "size": 0, "crc32": "00000000", "type": "dir"},
                    *({"archive": archive, "path": path, "size": len(data), "crc32": _crc(data)}
                      for path, data in held.items())])
                manifest = self.run_unit(archives={archive: held}, listing=listing, **unit)
                self.assertEqual("prepared", manifest["status"], manifest.get("download_failure"))
                checked = self.checked(manifest)
                self.assertEqual((1, 0), (checked["matched"], checked["by_size_only"]))
                self.assertEqual((3, 0) if archive == CELLS else (0, 3),
                                 (checked["crc32_from_archive_directory"], checked["crc32_computed"]))
                listed = cs.curated_block(manifest)["rows_kept"][0]["listed"]
                self.assertEqual((3, sum(map(len, self.PARTS.values()))), (listed["files"], listed["size"]))
                for what, now in {
                    "other bytes": {**held, "S1.raw/_FUNC001.DAT": b"FUNCTION ONE"},
                    "another file": {**held, "S1.raw/_FUNC002.DAT": b"function two"},
                    "a file less": {path: data for path, data in held.items() if "HEADER" not in path},
                }.items():
                    with self.subTest(archive=archive, now=what):
                        self.root = self.base / f"{number}-{what[:7].replace(' ', '')}{len(now)}"
                        self.root.mkdir()
                        failure = self.refused(archives={archive: now}, listing=listing, **unit)
                        (member,) = failure["refusal"]["members"]
                        self.assertNotEqual(member["approved"]["content_sha256"], member["found"]["content_sha256"])
                        self.assertIn("3 files", failure["reason"])

    def test_two_vendor_folders_of_one_name_exchanged(self) -> None:
        archives = {name: {f"S1.raw/{part}": f"{name} {part}".encode() for part in ("_HEADER.TXT", "_FUNC001.DAT")}
                    for name in (CELLS, MEDIUM)}
        unit = {"names": ROWS[:2], "rows": [(0, _item(CELLS, "S1.raw")), (1, _item(MEDIUM, "S1.raw"))],
                "listing": _listing(archives)}
        manifest = self.run_unit(archives=archives, **unit)
        self.assertEqual(2, self.checked(manifest)["matched"])
        self.root = self.base / "exchanged"
        self.root.mkdir()
        failure = self.refused(archives={CELLS: archives[MEDIUM], MEDIUM: archives[CELLS]}, **unit)
        self.assertEqual(2, failure["refusal"]["member_count"])

    def test_a_file_that_is_a_folder_now_is_not_the_approved_member(self) -> None:
        failure = self.refused(names=FIRST, rows=[(0, _item(CELLS, "S1.raw"))], archives={CELLS: self.PARTS},
                               listing=_listing({CELLS: {"S1.raw": b"one file"}}))
        self.assertEqual(3, failure["refusal"]["members"][0]["found"]["files"])

    def test_a_member_of_an_archive_inside_an_archive(self) -> None:
        inner = {"S1.mzML": _bytes(2), "S2.mzML": _bytes(3)}
        outer = {"pos.zip": _zip(inner), "notes.txt": b"synthetic"}
        listing = _table([
            {"archive": CELLS, "path": "pos.zip", "size": len(outer["pos.zip"]), "crc32": _crc(outer["pos.zip"]),
             "type": "file", "depth": 1, "disposition": "expanded_archive"},
            *({"archive": "pos.zip", "path": f"pos/{name}", "size": len(data), "crc32": _crc(data), "type": "file",
               "depth": 2, "disposition": "extracted"} for name, data in inner.items())])
        unit = {"names": FIRST, "rows": [(0, _item(CELLS, "pos/S1.mzML"))], "listing": listing}
        manifest = self.run_unit(archives={CELLS: outer}, **unit)
        self.assertEqual((1, 1), (self.checked(manifest)["matched"], self.checked(manifest)["crc32_from_archive_directory"]))
        self.root = self.base / "changed"
        self.root.mkdir()
        changed = _zip({"S1.mzML": inner["S2.mzML"], "S2.mzML": inner["S1.mzML"]})
        failure = self.refused(archives={CELLS: {**outer, "pos.zip": changed}}, **unit)
        self.assertEqual("pos/S1.mzML", failure["refusal"]["members"][0]["member_path"])

    def test_a_repository_file_outside_any_archive(self) -> None:
        def unit(listed: bytes, now: bytes, **more) -> dict:
            handoff, triage = self.triaged(rows=[(0, _item(None, "raw/S1.mzML"))], names=FIRST, archives={})
            url = f"https://repository.invalid/{ACCESSION}/raw/S1.mzML"
            self.payloads[url] = now
            handoff["files"] = [{"path": "raw/S1.mzML", "role": "raw", "size_bytes": len(now), "checksum": "",
                                 "download_url": url}]
            listing = _table([{"archive": "", "path": "raw/S1.mzML", "size": len(listed), "depth": 0, **more}])
            return self.lease(self.project(handoff, triage, listing=listing))

        content = _bytes(2)
        self.assertEqual((1, 1), tuple(self.checked(unit(content, content))[key] for key in ("matched", "by_size_only")))
        for number, (now, more) in enumerate(((_bytes(4), {}), (_twin(content), {"crc32": _crc(content)}))):
            self.root = self.base / f"loose-{number}"
            self.root.mkdir()
            with self.assertRaises(cs.CuratedSelectionError) as caught:
                unit(content, now, **more)
            self.assertEqual(CODE, caught.exception.code)

    def test_a_listing_of_before_that_writes_the_archives_name_with_underscores(self) -> None:
        name = "cells (batch 1).zip"
        for member, held in (("S1.mzML", {"S1.mzML": _bytes(2)}), ("S1.raw", self.PARTS)):
            with self.subTest(member=member):
                self.root = self.base / f"names-{len(held)}"
                self.root.mkdir()
                manifest = self.run_unit(names=FIRST, rows=[(0, _item(name, member))], packed={name.replace(" ", "%20"): _zip(held)},
                                         archives=None, listing=_listing({"cells__batch_1_.zip": held}))
                self.assertEqual("prepared", manifest["status"], manifest.get("download_failure"))
                self.assertEqual(1, self.checked(manifest)["matched"])


class WhatIsReadWithASciexFile(_Kept):
    """x.wiff is opened with its x.wiff.scan, x.wiff2 also with its x.timeseries.data: travels_with_sciex_file."""

    WIFF = {"d/S1.wiff": b"synthetic wiff", "d/S1.wiff.scan": b"synthetic scan data", "d/S1.wiff.1.scan": b"synthetic part"}
    WIFF2 = {"d/S1.wiff2": b"synthetic wiff2", "d/S1.wiff.scan": b"synthetic scan data",
             "d/S1.timeseries.data": b"synthetic time series"}

    def pair(self, held: dict[str, bytes], listed: dict[str, bytes] | None = None, archive: str = CELLS, **more) -> dict:
        kept = "d/S1.wiff2" if "d/S1.wiff2" in held else "d/S1.wiff"
        listing = _listing({archive: held if listed is None else listed})
        return {"names": FIRST, "rows": [(0, _item(archive, kept))], "archives": {archive: held}, "listing": listing, **more}

    def again(self, name: str) -> None:
        self.root = self.base / name
        self.root.mkdir()

    def test_each_is_compared_and_a_changed_one_refuses_its_member(self) -> None:
        for kind, approved in (("wiff", self.WIFF), ("wiff2", self.WIFF2)):
            kept, *companions = approved
            self.again(kind)
            manifest = self.run_unit(**self.pair({**approved, "d/S2.wiff.scan": b"another sample's"}))
            self.assertEqual("prepared", manifest["status"], manifest.get("download_failure"))
            checked = self.checked(manifest)
            self.assertEqual({"files": 2, "matched": 2, "by_size_only": 0, "not_compared": 0, "not_found": 0},
                             checked["companions"])
            self.assertEqual((1, 1, 3), tuple(checked[key] for key in ("members", "matched", "crc32_from_archive_directory")))
            for number, companion in enumerate(companions):
                for what, now in (("same size", _twin(approved[companion])), ("longer", approved[companion] + b"+")):
                    with self.subTest(kept=kept, companion=companion, now=what):
                        self.again(f"{kind}-{number}-{len(now)}{what[:1]}")
                        failure = self.refused(**self.pair({**approved, companion: now}, approved))
                        (member,) = failure["refusal"]["members"]
                        self.assertEqual((kept, companion), (member["member_path"], member["companion"]))
                        self.assertEqual({"archive": CELLS, "size": len(approved[companion]),
                                          "crc32": _crc(approved[companion])}, member["approved"])
                        self.assertEqual({"archive": CELLS, "size": len(now), "crc32": _crc(now)}, member["found"])
                        self.assertIn(f"{companion}, which is read with {kept}", failure["reason"])

    def test_the_scans_of_two_archives_exchanged(self) -> None:
        archives = {name: {"S1.wiff": f"wiff of {name}".encode(), "S1.wiff.scan": f"scan of {name}".encode()}
                    for name in (CELLS, MEDIUM)}
        unit = {"names": ROWS[:2], "rows": [(0, _item(CELLS, "S1.wiff")), (1, _item(MEDIUM, "S1.wiff"))],
                "listing": _listing(archives)}
        self.assertEqual(2, self.checked(self.run_unit(archives=archives, **unit))["companions"]["matched"])
        self.again("exchanged")
        exchanged = {name: {"S1.wiff": archives[name]["S1.wiff"], "S1.wiff.scan": archives[other]["S1.wiff.scan"]}
                     for name, other in ((CELLS, MEDIUM), (MEDIUM, CELLS))}
        failure = self.refused(archives=exchanged, **unit)
        self.assertEqual({"S1.wiff.scan"}, {member["companion"] for member in failure["refusal"]["members"]})
        self.assertEqual(2, failure["refusal"]["member_count"])

    def test_they_are_named_as_the_member_is_spelled(self) -> None:
        # A parsed listing has every path in lower case.
        listing = _listing({CELLS: {name: name.encode() for name in (
            "D/S1.POS.wiff2", "D/S1.POS.wiff.scan", "D/S1.POS.timeseries.data", "D/S1.wiff.scan", "D/S1.POS.wiff")}})
        (held_to,) = kept_member_content.approved_contents(listing, [("D/S1.POS.wiff2", CELLS)])
        self.assertEqual(["D/S1.POS.timeseries.data", "D/S1.POS.wiff.scan"],
                         [item["member_path"] for item in held_to["listed"]["companions"]])

    def test_one_the_listing_has_not_is_recorded_and_refuses_nothing(self) -> None:
        listed = {"d/S1.wiff": self.WIFF["d/S1.wiff"], "d/S1.wiff.scan": self.WIFF["d/S1.wiff.scan"]}
        manifest = self.run_unit(**self.pair(self.WIFF, listed))
        self.assertEqual("prepared", manifest["status"], manifest.get("download_failure"))
        self.assertEqual({"files": 2, "matched": 1, "by_size_only": 0, "not_compared": 1, "not_found": 0,
                          "not_compared_because": {"not_in_listing": 1}}, self.checked(manifest)["companions"])

    def test_one_that_is_gone_from_the_members_own_archive_refuses_it(self) -> None:
        held = {"d/S1.wiff": self.WIFF["d/S1.wiff"]}
        failure = self.refused(**self.pair(held, {**held, "d/S1.wiff.scan": self.WIFF["d/S1.wiff.scan"]}))
        (member,) = failure["refusal"]["members"]
        self.assertEqual(("d/S1.wiff.scan", None), (member["companion"], member["found"]))
        self.assertIn("the download holds no such file", failure["reason"])

    def test_repository_files_of_their_own(self) -> None:
        def unit(now: dict[str, bytes]) -> dict:
            handoff, triage = self.triaged(rows=[(0, _item(None, "d/S1.wiff"))], names=FIRST, archives={})
            for path, data in now.items():
                url = f"https://repository.invalid/{ACCESSION}/{path}"
                self.payloads[url] = data
                handoff["files"].append({"path": path, "role": "raw", "size_bytes": len(data), "checksum": "",
                                         "download_url": url})
            listing = _table([{"path": path, "size": len(data), "crc32": _crc(data)} for path, data in self.WIFF.items()])
            return self.lease(self.project(handoff, triage, listing=listing))

        self.assertEqual(2, self.checked(unit(self.WIFF))["companions"]["matched"])
        # The unit's file list may leave one out: the preflight says what a .wiff without its .wiff.scan is.
        self.again("less")
        less = self.checked(unit({path: data for path, data in self.WIFF.items() if ".1." not in path}))
        self.assertEqual((1, 1), (less["companions"]["matched"], less["companions"]["not_found"]))
        self.again("changed")
        with self.assertRaises(cs.CuratedSelectionError) as caught:
            unit({**self.WIFF, "d/S1.wiff.scan": _twin(self.WIFF["d/S1.wiff.scan"])})
        self.assertEqual("d/S1.wiff.scan", caught.exception.detail["members"][0]["companion"])

    def test_one_whose_listed_archive_is_not_told_refuses_nothing(self) -> None:
        # The listing has another content of the scan under the same archive name, so its value is of either.
        rows = [{"archive": CELLS, "path": path, "size": len(data), "crc32": _crc(data)} for path, data in (
            *self.WIFF.items(), ("d/S1.wiff.scan", b"another archive's of the same name"))]
        checked = self.checked(self.run_unit(**{**self.pair(self.WIFF), "listing": _table(rows)}))
        self.assertEqual((1, {"archive_not_told": 1}),
                         tuple(checked["companions"][key] for key in ("matched", "not_compared_because")))

    def test_those_of_an_archive_inside_the_archive(self) -> None:
        inner = {"S1.wiff": b"synthetic wiff", "S1.wiff.scan": b"synthetic scan data"}
        listing = _table([{"archive": "pos.zip", "path": f"pos/{name}", "size": len(data), "crc32": _crc(data)}
                          for name, data in inner.items()])
        unit = {"names": FIRST, "rows": [(0, _item(CELLS, "pos/S1.wiff"))], "listing": listing}
        checked = self.checked(self.run_unit(archives={CELLS: {"pos.zip": _zip(inner)}}, **unit))
        self.assertEqual(1, checked["companions"]["matched"])
        self.again("changed")
        failure = self.refused(archives={CELLS: {"pos.zip": _zip({**inner, "S1.wiff.scan": b"synthetiC scan data"})}}, **unit)
        self.assertEqual("pos/S1.wiff.scan", failure["refusal"]["members"][0]["companion"])
        self.assertIn("(as listed in pos.zip)", failure["reason"])
        self.assertNotIn("not the one listed", failure["reason"])

    def test_one_in_an_archive_of_its_own(self) -> None:
        archives = {"S1.wiff.zip": {"S1.wiff": b"synthetic wiff"},
                    "S1.wiff.scan.zip": {"S1.wiff.scan": b"synthetic scan data"}}
        unit = {"names": FIRST, "rows": [(0, _item("S1.wiff.zip", "S1.wiff"))], "listing": _listing(archives)}
        self.assertEqual(1, self.checked(self.run_unit(archives=archives, **unit))["companions"]["matched"])
        self.again("changed")
        changed = {**archives, "S1.wiff.scan.zip": {"S1.wiff.scan": b"synthetiC scan data"}}
        (member,) = self.refused(archives=changed, **unit)["refusal"]["members"]
        self.assertEqual(("S1.wiff.scan", "S1.wiff.scan.zip"), (member["companion"], member["found"]["archive"]))

    def test_a_tar_is_read_for_it_only_where_the_listing_gives_a_crc32(self) -> None:
        name = "cells.tar.gz"
        checked = self.checked(self.run_unit(**self.pair(self.WIFF, archive=name)))
        self.assertEqual((3, sum(map(len, self.WIFF.values()))), (checked["crc32_computed"], checked["crc32_bytes_read"]))
        self.again("sizes")
        listing = _table([{"archive": name, "path": path, "size": len(data)} for path, data in self.WIFF.items()])
        checked = self.checked(self.run_unit(**{**self.pair(self.WIFF, archive=name), "listing": listing}))
        self.assertEqual((2, 0), (checked["companions"]["by_size_only"], checked["crc32_bytes_read"]))


class WhereNothingSaysWhichArchiveAValueIsOf(_Kept):
    """Parts of one vendor folder in two archives, which unpack to one place: nothing changed, so nothing is refused."""

    FIRST_PART = {"S1.raw/_HEADER.TXT": b"header", "S1.raw/_FUNC001.DAT": b"function one"}
    OTHER_PART = {"S1.raw/_FUNC002.DAT": b"function two"}

    def leased(self, folder: str, item: dict, packed: dict[str, dict[str, bytes]], listing: dict) -> dict:
        """The lease of a unit whose archives are ``packed`` by their paths in the deposit, two of which may share a name."""
        self.root = self.base / folder
        self.root.mkdir()
        handoff, triage = self.triaged(rows=[(0, item)], names=FIRST,
                                       packed={path: _zip(members) for path, members in packed.items()})
        for file, path in zip(handoff["files"], packed):
            file["path"] = path
        return self.lease(self.project(handoff, triage, listing=listing))

    def test_no_archive_named_and_only_one_of_the_two_listed(self) -> None:
        packed, listing = {CELLS: self.FIRST_PART, MEDIUM: self.OTHER_PART}, _listing({CELLS: self.FIRST_PART})
        manifest = self.leased("unnamed", _item(None, "S1.raw"), packed, listing)
        self.assertEqual("prepared", manifest["status"], manifest.get("download_failure"))
        self.assertEqual((0, 1, {"archive_not_told": 1}), tuple(self.checked(manifest)[key] for key in (
            "matched", "not_compared", "not_compared_because")))
        # The listed archive's own part is still held to its listing.
        with self.assertRaises(cs.CuratedSelectionError) as caught:
            self.leased("changed", _item(None, "S1.raw"),
                        {**packed, CELLS: {**self.FIRST_PART, "S1.raw/_FUNC001.DAT": b"FUNCTION ONE"}}, listing)
        self.assertEqual((CODE, CELLS), (caught.exception.code, caught.exception.detail["members"][0]["found"]["archive"]))
        # Named, the item is that archive's folder and nothing else.
        self.assertEqual(1, self.checked(self.leased("named", _item(CELLS, "S1.raw"), packed, listing))["matched"])
        # Naming the archive the listing has nothing of is refused, and said.
        with self.assertRaises(cs.CuratedSelectionError) as caught:
            self.leased("misnamed", _item(MEDIUM, "S1.raw"), packed, listing)
        self.assertIn("the archive named is not the one listed: the listing has S1.raw in cells.zip", str(caught.exception))
        self.assertTrue(caught.exception.detail["members"][0]["listed_in_another_archive"])

    def test_two_archives_of_one_name(self) -> None:
        packed = {"pos/data.zip": self.FIRST_PART, "neg/data.zip": self.OTHER_PART}
        item, both = _item("data.zip", "S1.raw"), {**self.FIRST_PART, **self.OTHER_PART}
        # Together they are what the listing has under their name.
        whole = self.checked(self.leased("both", item, packed, _listing({"data.zip": both})))
        self.assertEqual((1, 0, 3), (whole["matched"], whole["not_compared"], whole["crc32_from_archive_directory"]))
        # Where they are not, nothing says which of the two the listing had, so no change is shown.
        for number, listing in enumerate((_listing({"data.zip": self.FIRST_PART}),
                                          _listing({"data.zip": {**both, "S1.raw/_FUNC003.DAT": b"a third archive's"}}))):
            with self.subTest(listing=number):
                manifest = self.leased(f"one-{number}", item, packed, listing)
                self.assertEqual("prepared", manifest["status"], manifest.get("download_failure"))
                self.assertEqual({"archive_not_told": 1}, self.checked(manifest)["not_compared_because"])

    def test_a_file_that_neither_of_two_archives_of_one_name_holds_is_refused(self) -> None:
        # Whichever of the two the value is of, no archive has it.
        packed = {"pos/data.zip": {"S1.mzML": _bytes(4)}, "neg/data.zip": {"S1.mzML": _bytes(4)}}
        listing = _listing({"data.zip": {"S1.mzML": _bytes(4)}})
        self.assertEqual(1, self.checked(self.leased("same", _item("data.zip", "S1.mzML"), packed, listing))["matched"])
        with self.assertRaises(cs.CuratedSelectionError) as caught:
            self.leased("other", _item("data.zip", "S1.mzML"), packed, _listing({"data.zip": {"S1.mzML": _bytes(2)}}))
        self.assertEqual(CODE, caught.exception.code)

    def test_a_listing_with_two_contents_for_one_path_of_one_archive_name(self) -> None:
        # The rows of pos/data.zip and neg/data.zip; the unit downloads one of the two. The first still counts in the hash.
        rows = [{"archive": "data.zip", "path": path, "size": len(data), "crc32": _crc(data)}
                for path, data in (("S1.mzML", _bytes(2)), ("S1.raw/_FUNC001.DAT", b"function one"),
                                   ("S1.mzML", _bytes(4)), ("S1.raw/_FUNC001.DAT", b"another one"))]
        for number, (member, held) in enumerate((("S1.mzML", {"S1.mzML": _bytes(4)}),
                                                 ("S1.raw", {"S1.raw/_FUNC001.DAT": b"another one"}))):
            with self.subTest(member=member):
                item = _item("data.zip", member)
                manifest = self.leased(f"twice-{number}", item, {"neg/data.zip": held}, _table(rows))
                self.assertEqual({"archive_not_told": 1}, self.checked(manifest)["not_compared_because"])
                triage = {"unit_id": self.unit, "rows": [{"row_index": 0, **item}]}
                self.assertEqual(cs.selection_sha256(triage, _table(rows[:2])), cs.selection_sha256(triage, _table(rows)))
        # The same row twice, or once without its CRC32, says one thing.
        for number, second in enumerate((rows[0], {**rows[0], "crc32": ""}, {**rows[0], "crc32": rows[0]["crc32"].lower()})):
            manifest = self.leased(f"once-{number}", _item("data.zip", "S1.mzML"), {"neg/data.zip": {"S1.mzML": _bytes(2)}},
                                   _table([rows[0], second]))
            self.assertEqual(1, self.checked(manifest)["matched"])

    def test_no_archive_named_for_a_path_the_listing_has_from_several(self) -> None:
        # The unit downloads the second of the study's two archives, and the listing is of both.
        for number, (member, archives) in enumerate((("S1.mzML", ARCHIVES),
                                                     ("S1.raw", {CELLS: self.FIRST_PART, MEDIUM: self.OTHER_PART}))):
            with self.subTest(member=member):
                manifest = self.leased(f"several-{number}", _item(None, member), {MEDIUM: archives[MEDIUM]}, _listing(archives))
                self.assertEqual("prepared", manifest["status"], manifest.get("download_failure"))
                self.assertEqual({"archive_not_told": 1}, self.checked(manifest)["not_compared_because"])


class NoArchiveIsReadAgainForIt(_Kept):
    def test_a_second_unit_takes_the_crc32_from_the_archives_own_directory(self) -> None:
        unit = {"names": [("C1", CELLS, "S1.mzML"), ("M1", MEDIUM, "S1.mzML")],
                "rows": [(0, _item(CELLS, "S1.mzML")), (1, _item(MEDIUM, "S1.mzML"))],
                "archives": ARCHIVES, "listing": _listing(ARCHIVES)}
        self.unit = "AN-SYN-FIRST"
        self.run_unit(**unit)
        self.unit = "AN-SYN-SECOND"
        with patch.object(kept_member_content, "_crc32_of", side_effect=AssertionError("no file is read for its CRC32")):
            manifest = self.run_unit(**unit)
        self.assertEqual([], self.client.calls)
        extract = next(entry for entry in manifest["lease_stages"] if entry["stage"] == "extract")
        self.assertEqual(2, extract["store_extractions_reused"])
        self.assertEqual({"members": 2, "matched": 2, "by_size_only": 0, "not_compared": 0, "not_found": 0,
                          "crc32_from_archive_directory": 2, "crc32_computed": 0, "crc32_bytes_read": 0},
                         extract["kept_member_content"])

    def test_the_lease_stays_alive_while_a_large_file_is_read(self) -> None:
        name, content = "cells.tar.gz", _bytes(3)
        beats = []
        with patch.object(kept_member_content, "_BLOCK", 1000):
            handoff, triage = self.triaged(rows=[(0, _item(name, "S1.mzML"))], names=FIRST, archives={name: {"S1.mzML": content}})
            typed = project_from_dict(self.project(handoff, triage, listing=_listing({name: {"S1.mzML": content}})))
            typed.eligible, typed.selection_status, typed.blocking_reasons = True, "eligible", []
            create_download_lease(typed, self.root, 10**9, client=_Client(self.payloads), store_mode="always",
                                  progress_callback=lambda *said: beats.append(said[2]))
        self.assertGreaterEqual(beats.count("S1.mzML"), len(content) // 1000)


class TheRestOfTheLeaseIsAsBefore(_Kept):
    def test_an_ordinary_unit_differs_only_by_the_record_of_the_comparison(self) -> None:
        packed = {name: _zip(members) for name, members in ARCHIVES.items()}  # once: a zip holds the time it was made

        def told(manifest: dict) -> dict:
            text = json.dumps(manifest).replace(self.root.name, "ROOT")
            text = re.sub(r"\d{4}-\d\d-\d\dT[\d:.]+(?:\+00:00|Z)", "TIME", text)
            text = re.sub(r'"(?:lease_id|pid|process_started_at|elapsed_seconds|created_at_unix|mtime_ns)": [^,}]+', '"X": 0', text)
            return json.loads(text)

        made = []
        for listing in (None, _listing(ARCHIVES)):
            self.root = self.base / f"same{len(made)}"
            self.root.mkdir()
            handoff, triage = self.triaged(rows=self.all_rows(), packed=packed)
            made.append(told(self.lease(self.project(handoff, triage, listing=listing))))
        before, after = made
        block = after["project"]["repository_metadata"]["curated_selection"]
        self.assertEqual(4, sum(1 for row in block["rows_kept"] if row.pop("listed", None)))
        for key in ("selection_sha256", "selection_listing_entries"):  # what a listing always changed
            block[key] = before["project"]["repository_metadata"]["curated_selection"][key]
        self.assertEqual(4, next(entry for entry in after["lease_stages"] if entry["stage"] == "extract")
                         .pop("kept_member_content")["matched"])
        self.maxDiff = 4000
        self.assertEqual(before, after)

    def test_a_split_part_keeps_what_was_approved_of_its_own_members(self) -> None:
        handoff, triage = self.triaged(rows=self.all_rows())
        manifest = self.lease(self.project(handoff, triage, listing=_listing(ARCHIVES)))
        manifest["input_candidates"] = [item for item in manifest["input_candidates"]
                                        if Path(item).read_bytes() == ARCHIVES[MEDIUM]["S1.mzML"]]
        repository_reanalysis._subset_split_curated_selection(manifest, {})
        (row,) = cs.curated_block(manifest)["rows_kept"]
        self.assertEqual(_crc(ARCHIVES[MEDIUM]["S1.mzML"]), row["listed"]["crc32"])

    def test_the_selection_hash_and_its_form_are_untouched(self) -> None:
        listing = _listing(ARCHIVES)
        handoff, triage = self.triaged(rows=self.all_rows())
        block = self.project(handoff, triage, listing=listing)["repository_metadata"]["curated_selection"]
        self.assertEqual(cs.selection_sha256(triage, listing), block["selection_sha256"])
        for row, entry in zip(block["rows_kept"], sorted(cs.selection_canonical(triage, listing),
                                                         key=lambda item: item["sample_row_index"])):
            self.assertEqual((entry["size"], entry["crc32"]), (row["listed"]["size"], row["listed"]["crc32"]))


class AConvertedInputIsItsSource(_Kept):
    def lease_mzxml(self, listed: bytes, now: bytes) -> dict:
        from test_raw_metadata_preflight import _APPROVAL

        handoff, triage = self.triaged(rows=[(0, _item(CELLS, "S1.mzXML"))], names=FIRST,
                                       archives={CELLS: {"S1.mzXML": now}})
        typed = project_from_dict(self.project(handoff, triage, listing=_listing({CELLS: {"S1.mzXML": listed}})))
        typed.eligible, typed.selection_status, typed.blocking_reasons = True, "eligible", []
        lease = create_download_lease(typed, self.root, 10**9, client=_Client(self.payloads), store_mode="always",
                                      campaign_authorization={**_APPROVAL, "unit_id": self.unit})
        return read_manifest(lease["manifest_path"])

    def test_the_mzxml_is_compared_and_not_the_mzml_written_from_it(self) -> None:
        manifest = self.lease_mzxml(dda_32(), dda_32())
        self.assertEqual("prepared", manifest["status"], manifest.get("download_failure"))
        (path,) = manifest["input_candidates"]
        self.assertEqual("S1.mzML", Path(path).name)
        self.assertNotEqual(len(dda_32()), Path(path).stat().st_size)
        self.assertEqual(1, self.checked(manifest)["matched"])
        self.root = self.base / "changed"
        self.root.mkdir()
        with self.assertRaises(cs.CuratedSelectionError) as caught:
            self.lease_mzxml(dda_32(), dda_32() + b"\n")
        self.assertEqual(CODE, caught.exception.code)


if __name__ == "__main__":
    unittest.main()
