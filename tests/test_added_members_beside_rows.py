"""Added members run beside the kept Catalog rows (0.5.90), with synthetic accessions, archives and names only.

Two defects of one shape (Metabolomics Workbench ST001059): the samples are MS1-only files the Catalog lists, and the
pooled runs that carry the MS/MS, and the blanks, are archive members no Catalog row names.

- The triage kept those members and the approved plan counted them, but beside kept rows they were recorded and never
  read. Each is now one input and one sample row of its own after the kept rows, typed by its role, in the abstention's
  or the single Class, or in a Class that is no side of the contrast. The declared samples keep their Class, and the
  coverage of the declared rows does not count them.
- The triage called the run "mixed", which gave no acquisition, so the unit kept the Catalog's keyword AIF and its
  MS1-only files were left out. Such a run, every kept file DDA or MS1 with at least one DDA, is declared DDA.
"""

from __future__ import annotations

import copy
import unittest
from pathlib import Path

from msdial_app import curated_selection as cs
from msdial_app import repository_reanalysis
from msdial_app.raw_metadata_preflight import MS1_ONLY_IN_DECLARED_DIA_UNIT, decide_disposition
from msdial_app.repository_analysis_rows import (
    ATTRIBUTION_ADMITTED_ANOTHER_UNITS_INPUTS,
    ATTRIBUTION_COVERAGE_BELOW_MINIMUM,
    attribution_coverage,
    build_repository_analysis_rows,
)

import test_same_name_in_several_archives as two
from test_curated_added_only_and_polarity_split import _abstention, _Case, _item, _triage
from test_curated_selection import MZML, _zip

UNIT = "AN-SYN-BESIDE"
ROWS = ["data/S1.mzML", "data/S2.mzML", "data/S3.mzML", "data/S4.mzML"]
POOL, BLANK, EXTRA, OTHER = "ms2/Pool_1.mzML", "ms2/Solvent_1.mzML", "ms2/Liver_9.mzML", "ms2/Mock_MS2.mzML"
ROLES = {POOL: "qc", BLANK: "blank", EXTRA: "sample", OTHER: "other"}


def _contrast(labels: list[str], **definition) -> dict:
    proposal = _abstention(UNIT, [Path(name).stem for name in ROWS])
    proposal["contrast_definition"] = definition
    for item, label in zip(proposal["assignments"], labels):
        item["class_label"] = label
    return proposal


def _classes(project: dict) -> dict[str, str]:
    return {item["sample_id"]: item["class_label"] for item in project["class_proposal"]["assignments"]}


class _Beside(_Case):
    def unit(self, *, added: dict[str, str] | list[dict] = ROLES, keep=(0, 1, 2, 3), rows=ROWS, proposal="abstention",
             acquisition: str = "DDA", catalog: str = "DDA", modes: dict[str, str] | None = None, children=None,
             ion: str = "positive", child_key: str = "") -> dict:
        """The project of a triage that keeps ``keep`` of ``rows`` and adds ``added`` ({member: role}, or items)."""
        if proposal == "abstention":
            proposal = _abstention(UNIT, [Path(name).stem for name in rows])
        members = added if isinstance(added, list) else [_item(name, "positive", role) for name, role in added.items()]
        self.archive = _zip({name: MZML for name in [*rows, *(item["member_path"] for item in members)]})
        handoff, path, _sha = self.handoff(UNIT, "Positive", list(rows), self.archive, class_proposal=proposal)
        handoff["technical_settings"]["acquisition_mode"] = catalog
        path = self.write(f"handoffs/{UNIT}.json", handoff)
        triage = _triage(cs.sha256_file(path), UNIT, list(rows), list(keep), ion=ion, row_ion="positive", added=members)
        triage["unit_technical"]["acquisition_mode"] = acquisition
        for item in [*triage["rows"], *triage["added_members"]]:
            item["acquisition_mode"] = (modes or {}).get(item["member_path"], item["acquisition_mode"])
        if children:
            triage["children"] = children
        self.triage, self.handed, self.handed_path = triage, handoff, path
        return self.project(triage, handoff, path, child_key=child_key)[0]

    def headers(self, manifest: dict, modes: dict[str, str]) -> dict:
        """Made-up header records: DDA with MS1 and MS2, or FullScan with MS1 alone."""
        per_file = []
        for item in manifest["input_candidates"]:
            mode = next(mode for member, mode in modes.items() if Path(member).name == Path(item).name)
            levels = [1] if mode == "FullScan" else [1, 2]
            per_file.append({"file": item, "outcome": "ok", "acquisition_mode": mode, "polarity": "Positive",
                             "ms_levels": levels, "has_ms1": True, "has_ms2": 2 in levels, "has_ion_mobility": False,
                             "format": "mzML", "separation": "LC"})
        project = manifest["project"]
        manifest["raw_metadata_preflight"] = {
            "declared": {"separation": "LC-MS", "ion_mode": project["ion_mode"],
                         "acquisition_mode": project["acquisition_mode"], "untargeted": True},
            "extractor": {"sha256": "ab" * 32, "pinned": True},
            "summary": {"acquisition_mode": "Mixed", "ion_mode": "Positive", "per_file": per_file,
                        "coverage": {"inspected": len(per_file)}},
        }
        return manifest


class AddedMembersRunBesideTheKeptRows(_Beside):
    def test_each_is_one_input_and_one_sample_row_after_the_kept_rows(self) -> None:
        project = self.unit(keep=(0, 1, 2))

        added = sorted(ROLES)
        self.assertEqual([*ROWS[:3], *added], [item["path"] for item in project["analysis_inputs"]])
        self.assertEqual([0, 1, 2, None, None, None, None],
                         [item["triage_row_index"] for item in project["analysis_inputs"]])
        self.assertEqual(["S1", "S2", "S3", *(Path(name).stem for name in added)],
                         [row["sample_id"] for row in project["sample_metadata"]])
        self.assertEqual({"Liver_9": "Sample", "Mock_MS2": None, "Pool_1": "QC", "Solvent_1": "Blank"},
                         {row["sample_id"]: row["values"].get("sample_type") for row in project["sample_metadata"][3:]})
        self.assertEqual(7, project["sample_count"])
        self.assertEqual(7, project["download_scope"]["analysis_file_count"])
        record = project["repository_metadata"]["curated_selection"]
        self.assertEqual("rows_and_added_members", record["admitted_from"])
        self.assertEqual((3, 4, 1),
                         (record["rows_kept_count"], record["added_members_admitted_count"], record["rows_dropped_count"]))
        self.assertEqual([], record["added_members_not_admitted"])
        self.assertTrue(any("4 archive member(s) no row names admitted beside them" in line
                            for line in project["evidence"]), project["evidence"])

    def test_the_selection_hash_is_the_one_an_approved_plan_already_names(self) -> None:
        project = self.unit(added={POOL: "qc"})
        self.assertEqual(cs.selection_sha256(self.triage),
                         project["repository_metadata"]["curated_selection"]["selection_sha256"])
        self.assertEqual(5, len(cs.selection_canonical(self.triage)))

    def test_the_csv_types_them_by_role_and_the_coverage_counts_the_declared_rows_alone(self) -> None:
        manifest = self.lease(self.unit(), self.archive)

        self.assertEqual("prepared", manifest["status"], manifest.get("download_failure"))
        built = build_repository_analysis_rows(manifest)
        self.assertEqual([], built["failures"])
        self.assertEqual(
            {"S1": "Sample", "S2": "Sample", "S3": "Sample", "S4": "Sample",
             "Pool_1": "QC", "Solvent_1": "Blank", "Liver_9": "Sample", "Mock_MS2": "Sample"},
            {row["sample_id"]: row["file_type"] for row in built["rows"]},
        )
        self.assertEqual({"All"}, {row["class_id"] for row in built["rows"]})
        coverage = manifest["attribution_coverage"]
        self.assertEqual("passed", coverage["status"], coverage)
        self.assertEqual({"sample_rows": 4, "declared_rows": 4, "admitted_rows": 4, "blank_rows": 0,
                          "sample_rows_declared": 4, "sample_rows_admitted": 4, "added_member_rows": 4, "ratio": 1.0},
                         {name: coverage[name] for name in (
                             "sample_rows", "declared_rows", "admitted_rows", "blank_rows", "sample_rows_declared",
                             "sample_rows_admitted", "added_member_rows", "ratio")})
        self.assertEqual(8, len(coverage["inputs"]))

    def test_added_members_do_not_make_up_for_missing_samples(self) -> None:
        manifest = self.lease(self.unit(), self.archive)
        missing = {"S2.mzML", "S3.mzML", "S4.mzML"}
        manifest["input_candidates"] = [item for item in manifest["input_candidates"] if Path(item).name not in missing]
        manifest["input_lineage"]["rows"] = [row for row in manifest["input_lineage"]["rows"]
                                             if Path(row["path"]).name not in missing]

        coverage = attribution_coverage(manifest)

        self.assertEqual("refused", coverage["status"])
        self.assertEqual(ATTRIBUTION_COVERAGE_BELOW_MINIMUM, coverage["reason"])
        self.assertEqual((4, 1, 0.25), (coverage["declared_rows"], coverage["admitted_rows"], coverage["ratio"]))

    def test_an_added_members_name_does_not_change_how_a_declared_name_is_read(self) -> None:
        # A negative control of a positive unit whose own names state no polarity; the added pool's name states one.
        rows = ["Neg_Ctrl_1.mzML", "Treated_1.mzML"]
        manifest = self.lease(self.unit(rows=rows, keep=(0, 1), added={"Pool_pos.mzML": "qc"}), self.archive)
        coverage = manifest["attribution_coverage"]
        self.assertEqual("passed", coverage["status"], coverage)
        self.assertEqual((2, 0), (coverage["declared_rows"], coverage["rows_of_another_unit"]))

    def test_an_added_member_named_for_the_other_polarity_is_still_another_units_file(self) -> None:
        project = self.unit(added={"ms2/Run_neg.mzML": "sample"})
        with self.assertRaises(repository_reanalysis.AttributionCoverageError) as caught:
            self.lease(project, self.archive)
        self.assertIn(ATTRIBUTION_ADMITTED_ANOTHER_UNITS_INPUTS, str(caught.exception))

    def test_an_added_member_stating_the_other_polarity_refuses_the_unit(self) -> None:
        with self.assertRaises(cs.CuratedSelectionError) as caught:
            self.unit(added=[_item(POOL, "negative", "qc")])
        self.assertEqual(cs.CURATED_SELECTION_MIXED_POLARITY, caught.exception.code)
        self.assertIn("rows and members", str(caught.exception))

    def test_a_child_admits_its_own_members_and_records_the_others(self) -> None:
        negative = "ms2/Pool_neg.mzML"
        children = [
            {"child_key": "pos", "ion_mode": "positive", "acquisition_mode": "DDA", "member_paths": [*ROWS, POOL]},
            {"child_key": "neg", "ion_mode": "negative", "acquisition_mode": "DDA", "member_paths": [negative]},
        ]
        added = [_item(POOL, "positive", "qc"), _item(negative, "negative", "qc")]
        positive = self.unit(added=added, children=children, ion="both", child_key="pos")
        self.assertEqual([*ROWS, POOL], [item["path"] for item in positive["analysis_inputs"]])
        record = positive["repository_metadata"]["curated_selection"]
        self.assertEqual("rows_and_added_members", record["admitted_from"])
        self.assertEqual([negative], [item["member_path"] for item in record["added_members_not_admitted"]])

        other = self.unit(added=added, children=children, ion="both", child_key="neg")
        self.assertEqual([negative], [item["path"] for item in other["analysis_inputs"]])
        self.assertEqual("added_members_only",
                         other["repository_metadata"]["curated_selection"]["admitted_from"])


class TheirClassIsNeverASideOfTheContrast(_Beside):
    def test_an_abstention_gives_its_own_label(self) -> None:
        project = self.unit()
        self.assertEqual({"All"}, set(_classes(project).values()))
        self.assertEqual(8, len(project["class_proposal"]["assignments"]))
        cut = project["class_proposal"]["curated_from"]
        self.assertEqual((4, 4, 4, "All"), (cut["assignments_kept"], cut["assignments_in_proposal"],
                                            cut["added_members_assigned"], cut["class_label"]))
        self.assertTrue(any("4 archive member(s) no Catalog row names" in line
                            for line in project["class_proposal"]["warnings"]))

    def test_a_proposal_of_one_label_gives_that_label(self) -> None:
        project = self.unit(proposal=_contrast(["Liver"] * 4, kind="single_group"))
        self.assertEqual({"Liver"}, set(_classes(project).values()))

    def test_a_contrast_keeps_its_groups_and_the_members_stand_outside_it(self) -> None:
        project = self.unit(proposal=_contrast(["A", "A", "B", "B"], kind="two_group", groups=["A", "B"]))
        self.assertEqual(
            {"S1": "A", "S2": "A", "S3": "B", "S4": "B",
             "Pool_1": "Unattributed", "Solvent_1": "Unattributed", "Liver_9": "Unattributed", "Mock_MS2": "Unattributed"},
            _classes(project),
        )
        self.assertEqual("Unattributed", project["class_proposal"]["curated_from"]["class_label"])
        built = build_repository_analysis_rows(self.lease(project, self.archive))
        self.assertEqual({"A": 2, "B": 2, "Unattributed": 4},
                         {label: sum(row["class_id"] == label for row in built["rows"])
                          for label in {row["class_id"] for row in built["rows"]}})

    def test_a_contrast_with_a_side_of_that_name_gets_another(self) -> None:
        proposal = _contrast(["A", "A", "unattributed", "unattributed"], kind="two_group")
        project = self.unit(added={POOL: "qc"}, proposal=proposal)
        self.assertEqual("Unattributed added member", _classes(project)["Pool_1"])

    def test_a_lost_side_is_refused_whatever_is_added(self) -> None:
        with self.assertRaises(cs.CuratedSelectionError) as caught:
            self.unit(keep=(0, 1), proposal=_contrast(["A", "A", "B", "B"], kind="two_group", groups=["A", "B"]))
        self.assertEqual(cs.CURATED_SELECTION_CLASS_CONTRAST_LOST, caught.exception.code)

    def test_a_unit_without_a_proposal_gets_none(self) -> None:
        self.assertFalse(self.unit(proposal=None)["class_proposal"])


class AMemberOfARowsNameIsNotThatRow(_Beside):
    def test_a_member_in_another_folder(self) -> None:
        project = self.unit(added={"qc/S1.mzML": "qc"},
                            proposal=_contrast(["A", "A", "B", "B"], kind="two_group", groups=["A", "B"]))

        self.assertEqual("Unattributed", _classes(project)["qc/S1"])
        self.assertEqual("A", _classes(project)["S1"])
        manifest = self.lease(project, self.archive)
        built = build_repository_analysis_rows(manifest)
        self.assertEqual([], built["failures"])
        rows = {row["sample_id"]: row for row in built["rows"]}
        self.assertTrue(rows["S1"]["input_path"].replace("\\", "/").endswith("data/S1.mzML"))
        self.assertTrue(rows["qc/S1"]["input_path"].replace("\\", "/").endswith("qc/S1.mzML"))
        self.assertEqual(("Sample", "A"), (rows["S1"]["file_type"], rows["S1"]["class_id"]))
        self.assertEqual(("QC", "Unattributed"), (rows["qc/S1"]["file_type"], rows["qc/S1"]["class_id"]))
        self.assertEqual(5, len({row["file_name"] for row in built["rows"]}))
        self.assertEqual("passed", manifest["attribution_coverage"]["status"])

    def test_a_dropped_rows_sample_does_not_lend_it_a_class(self) -> None:
        # S4 is dropped, and its sample is of side B; the added member has its file's name.
        project = self.unit(keep=(0, 1, 2), added={"qc/S4.mzML": "sample"},
                            proposal=_contrast(["A", "A", "B", "B"], kind="two_group", groups=["A", "B"]))
        self.assertEqual({"S1": "A", "S2": "A", "S3": "B", "qc/S4": "Unattributed"}, _classes(project))


class AMemberOfARowsPathInAnotherArchive(two._Case):
    def test_each_is_its_own_archives_file(self) -> None:
        names = [("S1", two.CELLS, "S1.mzML"), ("S2", two.CELLS, "S2.mzML")]
        handoff, triage = self.triaged(names=names, rows=[(0, two._item(two.CELLS, "S1.mzML")),
                                                          (1, two._item(two.CELLS, "S2.mzML"))],
                                       added=[two._item(two.MEDIUM, "S1.mzML", "qc")])
        project = self.project(handoff, triage, listing=two._listing(two.ARCHIVES))

        self.assertEqual(["S1", "S2", f"{two.MEDIUM}/S1"], [row["sample_id"] for row in project["sample_metadata"]])
        manifest = self.lease(project)
        self.assertEqual("prepared", manifest["status"], manifest.get("download_failure"))
        built = build_repository_analysis_rows(manifest)
        self.assertEqual([], built["failures"])
        self.assertEqual(
            {"S1": ("Sample", two.ARCHIVES[two.CELLS]["S1.mzML"]), "S2": ("Sample", two.ARCHIVES[two.CELLS]["S2.mzML"]),
             f"{two.MEDIUM}/S1": ("QC", two.ARCHIVES[two.MEDIUM]["S1.mzML"])},
            {row["sample_id"]: (row["file_type"], Path(row["file_path"]).read_bytes()) for row in built["rows"]},
        )


class AMixedRunOfDdaAndMs1FilesIsDda(_Beside):
    """The Catalog declares AIF, by a keyword; the triage says "mixed" and gives each file DDA or MS1."""

    MODES = {**{name: "MS1" for name in ROWS}, POOL: "DDA", BLANK: "MS1"}
    HEADERS = {**{name: "FullScan" for name in ROWS}, POOL: "DDA", BLANK: "FullScan"}
    CHILD = [{"child_key": "pos_DDA", "ion_mode": "positive", "acquisition_mode": "mixed",
              "member_paths": [*ROWS, POOL, BLANK]}]

    def mixed(self, **options) -> dict:
        return self.unit(**{"added": {POOL: "qc", BLANK: "blank"}, "catalog": "AIF", "modes": self.MODES,
                            "children": self.CHILD, "child_key": "pos_DDA", "ion": "both", **options})

    def test_the_run_is_declared_dda_and_its_ms1_only_files_are_folded_into_it(self) -> None:
        project = self.mixed()
        self.assertEqual("DDA", project["acquisition_mode"])
        self.assertEqual("AIF", project["repository_metadata"]["catalog_handoff"]["technical_settings"]["acquisition_mode"])
        record = project["repository_metadata"]["curated_selection"]
        self.assertEqual({"ion_mode": "positive", "acquisition_mode": "DDA",
                          "acquisition_mode_from_files": {"DDA": 1, "MS1": 5}}, record["applied_technical"])
        self.assertEqual({"MS1"}, {row["acquisition_mode"] for row in record["rows_kept"]})
        self.assertEqual({POOL: "DDA", BLANK: "MS1"},
                         {row["member_path"]: row["acquisition_mode"] for row in record["added_members_admitted"]})

        disposition = decide_disposition(self.headers(self.lease(project, self.archive), self.HEADERS))

        self.assertEqual("run", disposition["disposition"], disposition)
        self.assertEqual([], disposition["excluded_inputs"])
        self.assertEqual(6, len(disposition["assignments"]))
        self.assertEqual({"DDA"}, {item["console_acquisition_type"] for item in disposition["assignments"].values()})
        self.assertIn("ms1_only_files_folded", disposition["warnings"])
        self.assertEqual("curated_selection_files", disposition["declared_acquisition_source"])
        self.assertEqual("agree", disposition["curated_selection_reconciliation"]["verdict"])
        self.assertEqual(6, disposition["curated_selection_reconciliation"]["agree"])

    def test_the_unit_itself_and_a_child_of_added_members_alone_are_read_so_too(self) -> None:
        unsplit = self.mixed(children=None, child_key="", ion="positive", acquisition="mixed")
        self.assertEqual("DDA", unsplit["acquisition_mode"])

        members = {**{name: "sample" for name in ROWS[1:]}, POOL: "qc"}
        child = [{**self.CHILD[0], "member_paths": list(members)}]
        alone = self.mixed(rows=ROWS[:1], keep=(), added=members, children=child)
        self.assertEqual("DDA", alone["acquisition_mode"])
        self.assertEqual("added_members_only", alone["repository_metadata"]["curated_selection"]["admitted_from"])
        disposition = decide_disposition(self.headers(self.lease(alone, self.archive), self.HEADERS))
        self.assertEqual(("run", 4), (disposition["disposition"], len(disposition["assignments"])), disposition)

    def test_a_header_with_ms2_still_decides_its_file_and_holds_the_unit_against_the_triage(self) -> None:
        manifest = self.headers(self.lease(self.mixed(), self.archive), {**self.HEADERS, ROWS[0]: "DDA"})
        disposition = decide_disposition(manifest)
        self.assertEqual((True, ["triage_header_disagreement"]), (disposition["hold"], disposition["reasons"]))
        self.assertEqual([ROWS[0]], [item["member_path"] for item in
                                     disposition["curated_selection_reconciliation"]["files"]
                                     if item["result"] == "disagree"])

    def test_a_mixed_run_with_any_other_file_stays_as_the_catalog_declares_it(self) -> None:
        for name, mode in ((ROWS[0], "AIF"), (POOL, "DIA"), (BLANK, "unknown"), (POOL, "MS1")):
            with self.subTest(f"{name} {mode}"):
                project = self.mixed(modes={**self.MODES, name: mode})
                self.assertEqual("AIF", project["acquisition_mode"])
                record = project["repository_metadata"]["curated_selection"]
                self.assertEqual({"ion_mode": "positive", "acquisition_mode": "mixed"}, record["applied_technical"])
                self.assertEqual({"mixed"}, {row["acquisition_mode"] for row in
                                             [*record["rows_kept"], *record["added_members_admitted"]]})

        manifest = self.headers(self.lease(self.mixed(modes={**self.MODES, ROWS[0]: "AIF"}), self.archive), self.HEADERS)
        disposition = decide_disposition(manifest)
        self.assertEqual({MS1_ONLY_IN_DECLARED_DIA_UNIT: 5},
                         {reason: sum(item["reason"] == reason for item in disposition["excluded_inputs"])
                          for reason in {item["reason"] for item in disposition["excluded_inputs"]}})
        self.assertEqual("catalog_keyword_inference", disposition["declared_acquisition_source"])

    def test_a_run_of_one_stated_acquisition_is_not_touched(self) -> None:
        project = self.mixed(children=[{**self.CHILD[0], "acquisition_mode": "AIF"}])
        self.assertEqual("AIF", project["acquisition_mode"])
        self.assertNotIn("acquisition_mode_from_files",
                         project["repository_metadata"]["curated_selection"]["applied_technical"])


class ASplitPartSaysWhatItHolds(_Beside):
    def test_a_part_of_added_members_alone_and_its_own_acquisition(self) -> None:
        project = self.unit(added={POOL: "qc", BLANK: "blank"}, acquisition="mixed",
                            modes={**{name: "MS1" for name in ROWS}, BLANK: "MS1"})
        parent = self.lease(project, self.archive)
        for names, held in ((["Pool_1.mzML", "Solvent_1.mzML"], "added_members_only"), (["S1.mzML", "S2.mzML"], "rows"),
                            (["S1.mzML", "Pool_1.mzML"], "rows_and_added_members")):
            with self.subTest(held):
                part = copy.deepcopy(parent)
                part["input_candidates"] = [item for item in part["input_candidates"] if Path(item).name in names]
                part["project"].update(analysis_unit_id=f"{UNIT}-dia", acquisition_mode="DIA")
                repository_reanalysis._subset_split_curated_selection(part, {})
                block = part["project"]["repository_metadata"]["curated_selection"]
                self.assertEqual(held, block["admitted_from"])
                self.assertEqual(2, block["rows_kept_count"] + block["added_members_admitted_count"])
                self.assertEqual({"ion_mode": "Positive", "acquisition_mode": "DIA"}, block["applied_technical"])


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
