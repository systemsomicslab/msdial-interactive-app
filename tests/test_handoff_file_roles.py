"""Whatever word the Catalog gives an mzXML's role, the plan, the lease and the attribution read it alike.

MetaboLights MTBLS5072 (unit a9c9a762953b776baffa, campaign stage7c, 2026-12-30) lists three mzXML and nothing else.
Its handoff gives each the role ``converted_unsupported``, the word of Catalog 0.7.5's MetaboLights adapter for a file
that was ``converted`` before. Interactive read an mzXML as an input only under ``raw`` or ``converted``. The conversion
plan, which reads the sample rows too, named the three files; the lease downloaded them, its convert stage said "No mzXML
found here is one of this unit's inputs", and its attribute stage refused the unit. A packed mzXML, ``raw`` before, has
other words now: ``unknown`` for x.mzXML.lzma, ``archive_unknown`` for x.mzXML.zip.

The role words are read in one place now (repository_reanalysis._translate_file_roles). The handoffs here have the
shape and the words of the Catalog's; the mzXML are the converter's synthetic ones, and nothing uses the network.
"""

from __future__ import annotations

import io
import json
import lzma
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from msdial_app import mcp_server
from msdial_app.repository_analysis_rows import build_repository_analysis_rows
from msdial_app.repository_reanalysis import (
    CONVERSION_REQUIRED_REASON,
    NOT_AN_INPUT_ROLES,
    UNCONVERTIBLE_INPUT_REASON,
    RepositoryProject,
    _file_key,
    project_from_dict,
    read_manifest,
)

from test_mzxml_conversion import dda_32
from test_mzxml_lease_conversion import _Scratch, _rows, _stage

UNSUPPORTED = "converted_unsupported"
RAW = b"thermo raw file"


def _zipped(name: str, data: bytes) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as handle:
        handle.writestr(name, data)
    return buffer.getvalue()


def _handoff(files: dict[str, tuple[str, bytes]], rows: dict[str, str] | None = None) -> dict:
    """A MetaboLights handoff of the live Catalog: ``files`` {name: (role, content)}, ``rows`` {sample id: the file its
    row names}, by default one row for each file. The Catalog declares an input only for a file of role raw, so none
    is declared here, as in MTBLS5072's handoff."""
    rows = {name.split(".")[0]: name for name in files} if rows is None else rows
    return {
        "schema": "msdial-repository-reanalysis-handoff.v1",
        "repository": "metabolights",
        "accession": "MTBLS5072",
        "analysis_unit_id": "mtbls5072-pos",
        "technical_settings": {
            "separation": "LC-MS", "ion_mode": "Positive", "acquisition_mode": "DDA", "untargeted": True,
        },
        "files": [
            {"path": f"FILES/{name}", "role": role, "size_bytes": len(data), "checksum": "", "sample_id": "",
             "download_url": f"https://example.org/{name}"}
            for name, (role, data) in files.items()
        ],
        "sample_metadata": [
            {"sample_id": sample, "raw_file": f"FILES/{name}", "attributes": {}} for sample, name in rows.items()
        ],
        "sample_count": len(rows),
        "analysis_input_model": "one-input-per-sample.v1",
        "analysis_inputs_declared": False,
        "analysis_input_count": 0,
        "analytical_sample_count": 0,
        "analysis_inputs": [],
        "class_proposal": {"proposal_id": "class-1", "assignments": []},
        "blocking_reasons": [],
        "download_scope": {"kind": "unit_files", "file_count": len(files), "analysis_file_count": 0,
                           "bundle_bytes": sum(len(data) for _role, data in files.values())},
    }


def _planned(files: dict[str, tuple[str, bytes]], rows: dict[str, str] | None = None, *, campaign: bool = True) -> dict:
    return mcp_server._project_from_analysis_unit_handoff(_handoff(files, rows), convert_mzxml=campaign)[0]


def _roles(project: dict) -> dict[str, str]:
    return {Path(item["name"]).name: item["role"] for item in project["files"]}


class _Leases(_Scratch):
    def at(self, name: str) -> None:
        """A workspace root of its own for one case of a test."""
        self.root = Path(self._directory.name).resolve() / name
        self.root.mkdir()

    def run_unit(self, files: dict[str, tuple[str, bytes]], rows: dict[str, str] | None = None, **options) -> dict:
        """The unit as a campaign runs it: planned from its handoff, then leased from the project the request carries."""
        project = _planned(files, rows)
        self.assertTrue(project["eligible"], project["exclusion_reasons"])
        typed = project_from_dict(json.loads(json.dumps(project)))
        return self.lease({name: data for name, (_role, data) in files.items()}, typed, **options)

    def assertInputs(self, expected: list[str], manifest: dict) -> None:
        self.assertEqual(expected, sorted(Path(item).name for item in manifest["input_candidates"]))
        self.assertEqual("completed", _stage(manifest, "attribute")["status"])


class ACampaignConvertsAnMzxmlOfEveryRoleWord(_Leases):
    def test_an_mtbls5072_handoff_is_planned_fetched_converted_and_attributed(self) -> None:
        files = {f"S{index:02d}.mzXML": (UNSUPPORTED, dda_32()) for index in (1, 2, 3)}

        project = _planned(files)
        manifest = self.run_unit(files)

        self.assertEqual({"requires_conversion"}, set(_roles(project).values()))
        self.assertEqual([f"FILES/{name}" for name in files], project["conversion_plan"]["names"])
        self.assertInputs(["S01.mzML", "S02.mzML", "S03.mzML"], manifest)
        convert = _stage(manifest, "convert")
        self.assertEqual(("completed", 3, 3, 0), tuple(convert[k] for k in ("status", "mzxml_found", "converted", "failed")))
        self.assertEqual({"S01", "S02", "S03"}, {row["sample_id"] for row in _rows(manifest).values()})
        built = build_repository_analysis_rows(manifest)
        self.assertEqual(([], 3), (built["failures"], len(built["rows"])))

    def test_the_words_of_a_packed_mzxml_and_a_word_never_seen(self) -> None:
        for case, (role, name, data) in enumerate((
            ("unknown", "S01.mzXML.lzma", lzma.compress(dda_32(), format=lzma.FORMAT_ALONE)),
            ("archive_unknown", "S01.mzXML.zip", _zipped("S01.mzXML", dda_32())),
            ("a_word_of_a_later_catalog", "S01.mzXML", dda_32()),
        )):
            with self.subTest(role=role):
                self.at(str(case))
                manifest = self.run_unit({name: (role, data)})

                self.assertInputs(["S01.mzML"], manifest)
                self.assertEqual("S01", _rows(manifest)["S01.mzML"]["sample_id"])

    def test_the_mzxml_runs_where_the_row_names_a_format_nothing_reads(self) -> None:
        """MTBLS688's rows name x.dat, listed beside x.mzXML.lzma: both are of role unknown by their suffixes."""
        packed = lzma.compress(dda_32(), format=lzma.FORMAT_ALONE)

        manifest = self.run_unit({"S01.dat": ("unknown", b"dat"), "S01.mzXML.lzma": ("unknown", packed)}, {"S01": "S01.dat"})

        self.assertInputs(["S01.mzML"], manifest)
        self.assertEqual([], build_repository_analysis_rows(manifest)["failures"])

    def test_a_unit_planned_with_the_old_role_is_leased_from_its_stored_manifest(self) -> None:
        """What the failed lease of 0.5.82 left: a manifest whose project holds the Catalog's word."""
        files = {f"S{index:02d}.mzXML": (UNSUPPORTED, dda_32()) for index in (1, 2)}
        stored = _planned(files)
        for item in stored["files"]:
            item["role"] = UNSUPPORTED
        path = self.root / "stored-manifest.json"
        path.write_text(json.dumps({"schema": "msdial-repository-run.v1", "project": stored}), encoding="utf-8")

        project = project_from_dict(read_manifest(path)["project"])
        manifest = self.lease({name: data for name, (_role, data) in files.items()}, project)

        self.assertEqual({"requires_conversion"}, {item.role for item in project.files})
        self.assertInputs(["S01.mzML", "S02.mzML"], manifest)


class AReadableEncodingStillWins(_Leases):
    PAIR = {"S01.RAW": ("raw", RAW), "S01.mzXML": (UNSUPPORTED, dda_32()),
            "S02.RAW": ("raw", RAW + b" 2"), "S02.mzXML": (UNSUPPORTED, dda_32())}
    ROWS = {"S01": "S01.RAW", "S02": "S02.RAW"}

    def test_the_raw_files_of_an_mtbls281_unit_run_and_nothing_is_converted(self) -> None:
        project = _planned(self.PAIR, self.ROWS)
        manifest = self.run_unit(self.PAIR, self.ROWS)

        self.assertEqual({"S01.RAW": "raw", "S01.mzXML": UNSUPPORTED, "S02.RAW": "raw", "S02.mzXML": UNSUPPORTED},
                         _roles(project))
        self.assertNotIn("conversion_plan", project)
        self.assertInputs(["S01.RAW", "S02.RAW"], manifest)
        self.assertNotIn("input_conversions", manifest)

    def test_and_outside_a_campaign_the_mzxml_beside_them_excludes_nothing(self) -> None:
        project = _planned(self.PAIR, self.ROWS, campaign=False)

        self.assertTrue(project["eligible"], project["exclusion_reasons"])

    def test_the_mzxml_is_converted_only_where_its_raw_file_cannot_be_read(self) -> None:
        """The encoding rule's third clause reaches the mzXML as another encoding of an admitted sample."""
        manifest = self.run_unit(
            self.PAIR, self.ROWS,
            header_reader=lambda paths, _work: {
                _file_key(str(path)): "raw_header_unreadable" if path.name == "S01.RAW" else "" for path in paths
            },
        )

        self.assertInputs(["S01.mzML", "S02.RAW"], manifest)

    def test_a_vendor_file_or_an_mzml_wins_over_the_mzxml_a_row_names(self) -> None:
        """The Catalog's row names the mzXML where the vendor file is packed (its adapter ranks archive_unknown last)."""
        for case, (name, role, data, expected) in enumerate((
            ("S01.raw", "raw", RAW, "S01.raw"),
            ("S01.raw.zip", "archive_unknown", _zipped("S01.raw", RAW), "S01.raw"),
            ("S01.mzML", "converted", b"<mzML/>", "S01.mzML"),
        )):
            with self.subTest(name=name):
                self.at(str(case))
                manifest = self.run_unit({name: (role, data), "S01.mzXML": (UNSUPPORTED, dda_32())}, {"S01": "S01.mzXML"})

                self.assertInputs([expected], manifest)
                self.assertEqual(0, _stage(manifest, "convert")["converted"])

    def test_a_derived_mzxml_of_another_name_is_no_second_input(self) -> None:
        """A row of two files names its raw one (the adapter's rank); the other is of no sample row's name or stem."""
        files = {"S01.raw": ("raw", RAW), "S01_centroid.mzXML": (UNSUPPORTED, dda_32())}

        manifest = self.run_unit(files, {"S01": "S01.raw"})

        self.assertInputs(["S01.raw"], manifest)
        self.assertTrue(_planned(files, {"S01": "S01.raw"}, campaign=False)["eligible"])


class WhatNothingConvertsAndWhatIsNoMeasurement(_Scratch):
    def test_outside_a_campaign_the_mzxml_excludes_its_unit(self) -> None:
        for role, name in ((UNSUPPORTED, "S01.mzXML"), ("unknown", "S01.mzXML.lzma"), ("archive_unknown", "S01.mzXML.zip")):
            with self.subTest(role=role):
                project = _planned({name: (role, dda_32())}, campaign=False)

                self.assertEqual((False, "excluded"), (project["eligible"], project["selection_status"]))
                self.assertEqual(1, len(project["exclusion_reasons"]))
                self.assertTrue(project["exclusion_reasons"][0].startswith(CONVERSION_REQUIRED_REASON))
                self.assertIn(f"FILES/{name}", project["exclusion_reasons"][0])
                self.assertNotIn("conversion_plan", project)

    def test_and_a_lease_without_an_authorization_converts_nothing(self) -> None:
        files = {"S01.mzXML": (UNSUPPORTED, dda_32())}

        with self.assertRaisesRegex(ValueError, "did not contain an MS-DIAL input"):
            self.lease({"S01.mzXML": dda_32()}, project_from_dict(_planned(files)), campaign_authorization=None)

    def test_mzdata_excludes_its_unit_with_its_reason_everywhere(self) -> None:
        for campaign, reason in ((True, UNCONVERTIBLE_INPUT_REASON), (False, CONVERSION_REQUIRED_REASON)):
            for name in ("S01.mzData", "S01.mzData.xml"):
                with self.subTest(campaign=campaign, name=name):
                    project = _planned({name: (UNSUPPORTED, b"<mzData/>")}, campaign=campaign)

                    self.assertEqual("requires_conversion", _roles(project)[name])
                    self.assertFalse(project["eligible"])
                    self.assertTrue(project["exclusion_reasons"][0].startswith(reason), project["exclusion_reasons"])

    def test_a_role_that_means_no_measurement_is_kept_even_where_a_row_names_the_file(self) -> None:
        for role in sorted({*NOT_AN_INPUT_ROLES, "raw_archive", "shared_raw_archive"}):
            with self.subTest(role=role):
                project = project_from_dict(
                    {"repository": "metabolights", "accession": "MTBLS1",
                     "files": [{"name": "FILES/S01.mzXML", "role": role}],
                     "sample_metadata": [{"sample_id": "S01", "raw_file": "FILES/S01.mzXML"}]}
                )

                self.assertEqual(role, project.files[0].role)

    def test_reading_a_project_twice_changes_nothing_more(self) -> None:
        files = {"S01.mzXML": (UNSUPPORTED, dda_32()), "S02.raw": ("raw", RAW), "S02.mzXML": (UNSUPPORTED, dda_32())}
        project = _planned(files, {"S01": "S01.mzXML", "S02": "S02.raw"})

        again: RepositoryProject = project_from_dict(json.loads(json.dumps(project)))

        self.assertEqual({"S01.mzXML": "requires_conversion", "S02.raw": "raw", "S02.mzXML": UNSUPPORTED}, _roles(project))
        self.assertEqual(project["files"], again.as_dict()["files"])


class AUnitOfManyFilesIsReadInOnePass(unittest.TestCase):
    def test_a_row_of_one_name_does_not_read_the_units_other_rows(self) -> None:
        """MTBLS373 lists 14,670 files, each with its row. Whether the rows name files by polarity was asked again for
        each row, by reading every row: 164 s each time project_from_dict read the unit. Only a joined cell needs it."""
        names = [f"FILES/S{index:03d}.mzXML" for index in range(200)]
        unit = {
            "repository": "metabolights", "accession": "MTBLS373", "analysis_unit_id": "mtbls373",
            "files": [{"name": name, "role": UNSUPPORTED} for name in names],
            "sample_metadata": [{"sample_id": Path(name).stem, "raw_file": name} for name in names],
        }

        with patch(
            "msdial_app.repository_reanalysis.rows_name_files_by_polarity", side_effect=AssertionError("read every row")
        ):
            project = project_from_dict(unit)

        self.assertEqual({"requires_conversion"}, {item.role for item in project.files})


if __name__ == "__main__":
    unittest.main()
