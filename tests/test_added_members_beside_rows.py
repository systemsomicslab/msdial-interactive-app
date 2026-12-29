"""Added members run beside the kept Catalog rows (0.5.90), with synthetic accessions, archives and names only.

Two defects of one shape (Metabolomics Workbench ST001059): the samples are MS1-only files the Catalog lists, and the
pooled runs that carry the MS/MS, and the blanks, are archive members no Catalog row names.

- The triage kept those members and the approved plan counted them, but beside kept rows they were recorded and never
  read. Each is now one input and one sample row of its own after the kept rows, typed by its role, in the abstention's
  or the single Class, or in a Class that is no side of the contrast. The declared samples keep their Class, and the
  coverage of the declared rows does not count them.
- The triage called the run "mixed", which gave no acquisition, so the unit kept the Catalog's keyword AIF and its
  MS1-only files were left out. Such a run, every kept file DDA or MS1 with at least one DDA, is declared DDA.

What an added member must not change is held here too: the declared samples' order and Class (with a proposal or without
one), what a split part says of its contrast, and which sample a file is.
"""

from __future__ import annotations

import copy
import json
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
    order_rows,
)
from msdial_app.repository_metadata import metadata_workspace, project_class_hierarchy
from msdial_app.repository_reanalysis import read_manifest, split_unit_by_acquisition
from msdial_app.workflow import analytical_order_issues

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
             ion: str = "positive", child_key: str = "", attributes: dict[str, list[str]] | None = None) -> dict:
        """The project of a triage that keeps ``keep`` of ``rows`` and adds ``added`` ({member: role}, or items).
        ``attributes`` are the Catalog rows' own, one value a row."""
        if proposal == "abstention":
            proposal = _abstention(UNIT, [Path(name).stem for name in rows])
        members = added if isinstance(added, list) else [_item(name, "positive", role) for name, role in added.items()]
        self.archive = _zip({name: MZML for name in [*rows, *(item["member_path"] for item in members)]})
        handoff, path, _sha = self.handoff(UNIT, "Positive", list(rows), self.archive, class_proposal=proposal)
        handoff["technical_settings"]["acquisition_mode"] = catalog
        if attributes is not None:
            for index, row in enumerate(handoff["sample_metadata"]):
                row["attributes"] = {name: values[index] for name, values in attributes.items()}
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


class WithoutAProposalTheDeclaredSamplesKeepTheirClass(_Beside):
    """The default hierarchy is read from the unit's own rows: what the added rows hold is no field to group by."""

    def classes(self, hierarchy: list[str] | None = None, **options) -> tuple[list[str], dict[str, str]]:
        workspace = metadata_workspace(self.unit(proposal=None, **options))
        chosen = workspace["hierarchy"] if hierarchy is None else hierarchy
        return workspace["hierarchy"], {row["sample_id"]: row["class_id"]
                                        for row in project_class_hierarchy(workspace, chosen)["rows"]}

    def test_the_hierarchy_and_the_classes_are_those_of_the_rows_alone(self) -> None:
        treatment = {"Treatment": ["a", "a", "b", "b"]}
        alone, without = self.classes(added={}, attributes=treatment)
        hierarchy, classes = self.classes(added={POOL: "qc", BLANK: "blank"}, attributes=treatment)

        self.assertEqual((["Treatment"], ["Treatment"]), (alone, hierarchy))
        self.assertEqual({"S1": "a", "S2": "a", "S3": "b", "S4": "b"}, without)
        self.assertEqual({**without, "Pool_1": "Unattributed", "Solvent_1": "Unattributed"}, classes)

    def test_a_field_of_one_sample_a_level_is_still_no_hierarchy(self) -> None:
        hierarchy, classes = self.classes(added={POOL: "qc"}, attributes={"Treatment": ["w", "x", "y", "z"]})
        self.assertEqual([], hierarchy)
        self.assertEqual({"Sample"}, set(classes.values()))
        self.assertEqual(5, len(classes))

    def test_a_chosen_hierarchy_does_not_put_them_with_the_samples_that_miss_a_value(self) -> None:
        _default, classes = self.classes(["Treatment"], added={POOL: "qc"},
                                         attributes={"Treatment": ["a", "", "Unattributed", "b"]})
        self.assertEqual({"S1": "a", "S2": "NA", "S3": "Unattributed", "S4": "b",
                          "Pool_1": "Unattributed-added-member"}, classes)

    def test_their_folder_names_no_omics(self) -> None:
        workspace = metadata_workspace(self.unit(proposal=None, added={"lipidomics/Pool_1.mzML": "qc"}))
        self.assertEqual("Metabolomics", workspace["target_omics"])


class TheRowsKeepTheirOrderAndTheAddedMembersFollow(_Beside):
    """Where the headers give no order. Two files of one order would be refused when the run starts
    (analytical_order_issues), after the download."""

    def orders(self, **options) -> tuple[dict[str, int], dict]:
        manifest = self.lease(self.unit(**options), self.archive)
        built = build_repository_analysis_rows(manifest)
        self.assertEqual([], built["failures"])
        record = order_rows(manifest, built)
        self.assertEqual([], analytical_order_issues(built["rows"], True))
        return {row["sample_id"]: row["analytical_order"] for row in built["rows"]}, record

    def test_they_follow_the_orders_the_rows_declare(self) -> None:
        for declared in (["5", "6", "7", "8"], ["2", "4", "6", "8"]):
            with self.subTest(declared):
                orders, record = self.orders(added={POOL: "qc", BLANK: "blank"},
                                             attributes={"Injection order": declared})
                self.assertEqual({**dict(zip(["S1", "S2", "S3", "S4"], map(int, declared))),
                                  "Pool_1": 9, "Solvent_1": 10}, orders)
                # The added members' order is declared by nobody, so the run-order criterion is withheld.
                self.assertEqual((4, "listing"), (record["declared_files"], record["order_source"]))

    def test_they_follow_the_whole_run_where_the_rows_declare_batches(self) -> None:
        orders, _record = self.orders(added={POOL: "qc"}, attributes={
            "Injection order": ["1", "2", "11", "12"], "Batch number": ["1", "1", "2", "2"]})
        self.assertEqual({"S1": 1, "S2": 2, "S3": 11, "S4": 12, "Pool_1": 13}, orders)

    def test_a_file_name_a_row_already_has_leaves_the_rows_their_orders(self) -> None:
        orders, _record = self.orders(added={"qc/S1.mzML": "qc"})
        self.assertEqual({"S1": 1, "S2": 2, "S3": 3, "S4": 4, "qc/S1": 5}, orders)

    def test_two_added_files_of_one_name(self) -> None:
        orders, _record = self.orders(added={"p1/Pool.mzML": "qc", "p2/Pool.mzML": "qc"})
        self.assertEqual({"S1": 1, "S2": 2, "S3": 3, "S4": 4, "p1/Pool": 5, "p2/Pool": 6}, orders)

    def test_an_added_name_does_not_hide_the_sequence_the_rows_names_give(self) -> None:
        rows = ["data/Lipid_Pos_1.mzML", "data/Lipid_Pos_2.mzML", "data/Lipid_Pos_10.mzML"]
        orders, record = self.orders(rows=rows, keep=(0, 1, 2), added={
            "data/Lipid_Pos_Pool1.mzML": "qc", "data/Lipid_Pos_Pool2.mzML": "qc"})
        self.assertEqual({"Lipid_Pos_1": 1, "Lipid_Pos_2": 2, "Lipid_Pos_10": 3,
                          "Lipid_Pos_Pool1": 4, "Lipid_Pos_Pool2": 5}, orders)
        self.assertEqual("embedded", record["order_source"])
        self.assertEqual(5, len(record["files"]))

    def test_the_headers_start_times_order_them_all(self) -> None:
        manifest = self.headers(self.lease(self.unit(added={POOL: "qc"}), self.archive),
                                {name: "DDA" for name in [*ROWS, POOL]})
        times = {"S1": 5, "S2": 1, "S3": 4, "S4": 3, "Pool_1": 2}
        for item in manifest["raw_metadata_preflight"]["summary"]["per_file"]:
            item["acquisition_start_time"] = f"2020-01-01T0{times[Path(item['file']).stem]}:00:00Z"
        built = build_repository_analysis_rows(manifest)
        self.assertEqual("raw_header_acquisition_start_time", order_rows(manifest, built)["order_source"])
        self.assertEqual(times, {row["sample_id"]: row["analytical_order"] for row in built["rows"]})

    def test_added_members_left_alone_are_numbered_by_name(self) -> None:
        # The lease keeps every declared row's input out; the pools are then the run's own files.
        manifest = self.lease(self.unit(added={"ms2/Mix_2.mzML": "qc", "ms2/Mix_10.mzML": "sample",
                                               "ms2/Mix_1.mzML": "sample"}), self.archive)
        out = [item for item in manifest["input_candidates"] if Path(item).stem.startswith("S")]
        manifest["excluded_input_candidates"] = [{"path": item, "reason": "undecodable"} for item in out]
        manifest["input_candidates"] = [item for item in manifest["input_candidates"] if item not in out]
        built = build_repository_analysis_rows(manifest)
        record = order_rows(manifest, built)
        self.assertEqual({"Mix_1": 1, "Mix_2": 2, "Mix_10": 3},
                         {row["sample_id"]: row["analytical_order"] for row in built["rows"]})
        self.assertEqual("embedded", record["order_source"])


class TheirRoleTypesThemNotTheirFolder(_Beside):
    def test_a_sample_id_that_is_a_path_is_not_read_for_the_type(self) -> None:
        # S4's file name is taken by the dropped row S4, and S1's by the kept one, so each has its path as its id.
        manifest = self.lease(self.unit(keep=(0, 1, 2), added={
            "QC/S4.mzML": "sample", "QC/S9.mzML": "sample", "blank/S1.mzML": "qc", "QC/S2.mzML": "blank",
            "blank/S3.mzML": "other",
        }), self.archive)

        expected = {"S1": "Sample", "S2": "Sample", "S3": "Sample", "QC/S4": "Sample", "S9": "Sample",
                    "blank/S1": "QC", "QC/S2": "Blank", "blank/S3": "Sample"}
        built = build_repository_analysis_rows(manifest)
        self.assertEqual(expected, {row["sample_id"]: row["file_type"] for row in built["rows"]})
        self.assertEqual(expected, {item["sample_id"]: item["file_type"]
                                    for item in manifest["attribution_coverage"]["inputs"]})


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

    def test_a_rows_own_member_or_one_member_twice_refuses_the_unit_before_the_download(self) -> None:
        for added in ([_item(ROWS[0], "positive", "qc")], [_item("DATA/s1.mzML", "positive", "qc")],
                      [_item(POOL, "positive", "qc"), _item(POOL, "positive", "sample")]):
            with self.subTest([item["member_path"] for item in added]):
                with self.assertRaises(cs.CuratedSelectionError) as caught:
                    self.unit(added=added)
                self.assertEqual(cs.CURATED_SELECTION_MEMBER_UNRESOLVED, caught.exception.code)
                self.assertIn("one file is one sample", str(caught.exception))
        # A row the triage drops leaves its file free to be added.
        self.assertEqual([*ROWS[1:], ROWS[0]], [item["path"] for item in
                                                self.unit(keep=(1, 2, 3), added={ROWS[0]: "qc"})["analysis_inputs"]])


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

    def parts(self, dia: set[str], proposal, **options) -> dict[str, dict]:
        """{acquisition: the part's Class proposal} of the unit split by headers that read ``dia`` as DIA."""
        manifest = self.headers(self.lease(self.unit(proposal=proposal, **options), self.archive),
                                {name: "DIA" if name in dia else "DDA" for name in [*ROWS, POOL, BLANK]})
        manifest["raw_metadata_preflight"]["status"] = "mixed"
        manifest["raw_metadata_preflight"]["summary"]["coverage"]["complete"] = True
        path = Path(manifest["manifest_path"])
        stored = json.loads(path.read_text(encoding="utf-8"))
        stored.update(raw_metadata_preflight=manifest["raw_metadata_preflight"], status="raw_metadata_mixed")
        path.write_text(json.dumps(stored), encoding="utf-8")
        split = split_unit_by_acquisition(path, confirmed=True)
        self.assertEqual([], split.get("blockers") or [])
        return {part["acquisition_mode"]: read_manifest(Path(part["workspace"]) / "provenance" / "run-manifest.json")[
            "project"]["class_proposal"] for part in split["parts"]}

    def test_a_part_with_one_side_of_the_contrast_and_a_pool_carries_no_contrast(self) -> None:
        contrast = _contrast(["A", "A", "B", "B"], kind="two_group", groups=["A", "B"])
        parts = self.parts({ROWS[2], ROWS[3], POOL}, contrast, added={POOL: "qc", BLANK: "blank"})

        for mode, side in (("DIA", "B"), ("DDA", "A")):
            with self.subTest(mode):
                text = " ".join(parts[mode]["warnings"])
                self.assertIn(f"this part holds 1 Class level(s) ({side}), so it carries no contrast.", text)
                self.assertIn("This run holds 2 of the 4 samples the proposal assigned", text)
                self.assertIn("This run also holds 1 archive member(s)", text)
                self.assertNotIn("This run also holds 2 archive member(s)", text)
                self.assertEqual((3, 6, 1), tuple(parts[mode]["split_from"][name] for name in (
                    "assignments_kept", "assignments_in_parent", "added_members_kept")))

    def test_a_part_of_both_sides_keeps_its_contrast_and_one_of_pools_has_none(self) -> None:
        contrast = _contrast(["A", "A", "B", "B"], kind="two_group", groups=["A", "B"])
        parts = self.parts({POOL}, contrast, added={POOL: "qc"})

        self.assertNotIn("carries no contrast", " ".join(parts["DDA"]["warnings"]))
        self.assertNotIn("This run also holds", " ".join(parts["DDA"]["warnings"]))
        self.assertIn("holds 1 Class level(s) (Unattributed), so it carries no contrast.",
                      " ".join(parts["DIA"]["warnings"]))
        self.assertIn("This run holds 0 of the 4 samples", " ".join(parts["DIA"]["warnings"]))


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
