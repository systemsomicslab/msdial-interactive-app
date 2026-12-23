from __future__ import annotations

import csv
import hashlib
import json
import os
import tempfile
import unittest
import zipfile
from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import patch
from xml.etree import ElementTree as ET

from msdial_app.materials_methods import (
    _automatic_rt_correction_evidence,
    assess_qa,
    generate_publication_report,
)
from msdial_app.workflow import console_version


class MaterialsMethodsTests(unittest.TestCase):
    def test_generates_methods_results_supplement_and_audit_bundle(self) -> None:
        workflow = {
            "project_type": "lcms",
            "ion_mode": "Negative",
            "target_omics": "Lipidomics",
            "smoothing_method": "LinearWeightedMovingAverage",
            "minimum_peak_height": 300,
            "mass_slice_width": 0.1,
            "minimum_peak_width": 5,
            "ms1_tolerance": 0.01,
            "ms2_tolerance": 0.025,
            "alignment_rt_tolerance": 0.1,
            "alignment_ms1_tolerance": 0.015,
            "files": [
                {
                    "file_path": "D:/data/sample.raw",
                    "file_name": "sample",
                    "file_type": "Sample",
                    "class_id": "Case",
                    "acquisition_type": "SWATH",
                    "batch_order": 1,
                    "analytical_order": 3,
                    "factor": 1,
                }
            ],
            "msp_annotators": [
                {
                    "annotator_id": "msp_annotator_1",
                    "msp_file_path": "D:/libraries/public.msp",
                    "weighted_dot_product_cutoff": 0.6,
                }
            ],
            "selected_adducts": ["[M-H]-"],
            "selected_lipids": [
                {"lipid_class": "FA", "adduct": "[M-H]-", "ion_mode": "Negative"}
            ],
            "library_provenance": [
                {
                    "label": "Public negative library",
                    "local_path": "D:/libraries/public.msp",
                    "doi": "10.5281/zenodo.21904103",
                    "record_url": "https://zenodo.org/records/21904103",
                    "version": "VS20",
                    "md5": "0123456789abcdef0123456789abcdef",
                    "license": "CC BY 4.0",
                }
            ],
        }
        qa = {
            "summary": {
                "sample_count": 8,
                "alignment_spot_count": 1000,
                "category_counts": {"Sample": 4, "QC": 3, "Blank": 1},
                "median_qc_rsd_percent": 20,
                "qc_features_rsd_le_30_percent": 0.8,
                "median_qc_detection_rate": 0.9,
                "sample_blank_ratio_ge_3": 0.75,
                "qc_pca_relative_dispersion": 0.3,
                "median_blank_carryover_ratio": 0.05,
                "run_order_intensity_correlation": 0.1,
            },
            "internal_standards": [],
        }
        with tempfile.TemporaryDirectory() as temporary:
            result = generate_publication_report(
                workflow,
                qa,
                temporary,
                app_version="0.2.0",
                console_version="5.5.241113",
            )

            self.assertIn("MS-DIAL Console version 5.5.241113", result["methods_text"])
            self.assertIn("Of 7 prespecified QA criteria, 7 could be evaluated", result["methods_text"])
            self.assertIn("and 7 of them were met", result["methods_text"])
            self.assertIn("7 could be evaluated", result["qa_results_text"])
            self.assertNotIn("could not be assessed", result["methods_text"])
            self.assertEqual([], result["warnings"])
            with Path(result["supplementary_table"]).open(encoding="utf-8-sig", newline="") as handle:
                rows = list(csv.DictReader(handle, delimiter="\t"))
            self.assertTrue({"Software", "Data", "Guided setup", "Annotation", "Library provenance", "Quality assurance"}.issubset({row["Section"] for row in rows}))
            self.assertTrue(any(row["Value"] == "10.5281/zenodo.21904103" for row in rows))
            workbook_path = Path(result["supplementary_workbook"])
            self.assertTrue(workbook_path.is_file())
            with zipfile.ZipFile(workbook_path) as workbook:
                workbook_xml = ET.fromstring(workbook.read("xl/workbook.xml"))
                namespace = {"x": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
                self.assertEqual(
                    ["Data", "Guided setup", "Annotation", "Quality assurance"],
                    [item.attrib["name"] for item in workbook_xml.findall("x:sheets/x:sheet", namespace)],
                )
                data_text = workbook.read("xl/worksheets/sheet1.xml").decode("utf-8")
                guided_text = workbook.read("xl/worksheets/sheet2.xml").decode("utf-8")
                annotation_text = workbook.read("xl/worksheets/sheet3.xml").decode("utf-8")
            self.assertIn("file_path", data_text)
            self.assertIn("analytical_order", data_text)
            self.assertIn("D:/data/sample.raw", data_text)
            self.assertIn("Core workflow", guided_text)
            self.assertIn("Project type", guided_text)
            self.assertIn("MSP annotator: msp_annotator_1", annotation_text)
            self.assertIn("Selected lipid queries", annotation_text)
            self.assertIn("10.5281/zenodo.21904103", annotation_text)
            audit = json.loads(Path(result["audit_file"]).read_text(encoding="utf-8"))
            self.assertEqual("pass", audit["qa_assessment"]["status"])
            with zipfile.ZipFile(result["bundle"]) as archive:
                self.assertEqual(
                    {
                        "MS_DIAL_Materials_and_Methods.txt",
                        "MS_DIAL_QA_Results.txt",
                        "Supplementary_Table_MS_DIAL.xlsx",
                        "Supplementary_Table_MS_DIAL.tsv",
                        "MS_DIAL_publication_report.json",
                    },
                    set(archive.namelist()),
                )

    def test_failed_and_missing_qa_checks_are_not_described_as_passed(self) -> None:
        assessment = assess_qa(
            {
                "summary": {
                    "median_qc_rsd_percent": 45,
                    "run_order_intensity_correlation": -0.2,
                }
            }
        )

        self.assertEqual("review", assessment["status"])
        self.assertEqual(1, assessment["passed"])
        self.assertEqual(2, assessment["evaluated"])
        self.assertEqual(5, sum(item["status"] == "not_assessed" for item in assessment["checks"]))

    def test_user_library_without_identifier_is_flagged(self) -> None:
        workflow = {
            "project_type": "lcms",
            "files": [],
            "msp_annotators": [{"msp_file_path": "D:/private/inhouse.msp"}],
        }
        with tempfile.TemporaryDirectory() as temporary:
            result = generate_publication_report(
                workflow,
                None,
                temporary,
                app_version="0.2.0",
                console_version="",
            )
        self.assertIn("No persistent identifier", result["warnings"][0])
        self.assertIn("[VERSION NOT RECORDED]", result["methods_text"])

    def test_guided_workflow_library_records_are_read(self) -> None:
        # The guided workflow records a library under "path" and its repository URL under
        # "source". The report looked only for "local_path" and "doi"/"record_url", so every
        # agent-run library was reported as having no identifier, DOI or not.
        workflow = {
            "project_type": "lcms",
            "files": [],
            "lbm_path": "D:/libraries/21904324/Msp2025_dev.lbm2",
            "msp_annotators": [
                {"msp_file_path": "D:/libraries/21904103/public-neg.msp"},
                {"msp_file_path": "D:/libraries/21904103/public-neg.msp"},
            ],
            "library_provenance": [
                {
                    "path": "D:/libraries/21904324/Msp2025_dev.lbm2",
                    "version": "21904324",
                    "source": "https://zenodo.org/records/21904324",
                    "doi": "10.5281/zenodo.21904324",
                    "license": "CC BY 4.0",
                },
                {
                    "path": "D:/libraries/21904103/public-neg.msp",
                    "version": "21904103",
                    "source": "https://zenodo.org/records/21904103",
                    "doi": "",
                    "license": "CC BY 4.0",
                },
            ],
        }
        with tempfile.TemporaryDirectory() as temporary:
            result = generate_publication_report(
                workflow, None, temporary, app_version="0.5.1", console_version="5.5"
            )

        self.assertEqual([], result["warnings"])
        self.assertIn("Msp2025_dev.lbm2 (10.5281/zenodo.21904324)", result["methods_text"])
        self.assertIn("public-neg.msp (https://zenodo.org/records/21904103)", result["methods_text"])

    def test_qa_prose_names_what_could_not_be_assessed(self) -> None:
        # Six study samples, no QC, no Blank: only the run-order criterion is evaluable. The
        # Methods text recited QC precision and blank separation anyway.
        qa = {
            "summary": {
                "sample_count": 6,
                "alignment_spot_count": 100,
                "category_counts": {"Sample": 6, "QC": 0, "Blank": 0},
                "run_order_intensity_correlation": 0.2,
            }
        }
        with tempfile.TemporaryDirectory() as temporary:
            result = generate_publication_report(
                {"project_type": "lcms", "files": []}, qa, temporary,
                app_version="0.5.1", console_version="5.5",
            )

        methods = result["methods_text"]
        self.assertNotIn("QC precision and detection rate, blank separation", methods)
        self.assertIn("Of 7 prespecified QA criteria, 1 could be evaluated", methods)
        self.assertIn(
            "could not be assessed: Median QC feature RSD, Fraction of QC features with RSD <=30%, "
            "Median QC detection rate and QC PCA relative dispersion because the run had 0 QC "
            "injection(s), and at least three are needed; Fraction of features with Sample/Blank >=3 "
            "and Median blank carryover ratio because the run had no Blank files.",
            methods,
        )
        self.assertIn("could not be assessed", result["qa_results_text"])

    def test_each_unassessed_criterion_is_given_the_reason_it_fell_to(self) -> None:
        # Two QC and two blanks: every QC criterion falls to the QC count, and carryover to the
        # blanks' place in the sequence, not to "no Blank files".
        qa = {
            "summary": {
                "sample_count": 9,
                "alignment_spot_count": 90,
                "category_counts": {"Sample": 5, "QC": 2, "Blank": 2},
                "sample_blank_ratio_ge_3": 0.8,
                "run_order_intensity_correlation": 0.1,
            }
        }
        with tempfile.TemporaryDirectory() as temporary:
            result = generate_publication_report(
                {"project_type": "lcms", "files": []}, qa, temporary,
                app_version="0.5.3", console_version="5.5",
            )
            table = Path(result["supplementary_table"]).read_text(encoding="utf-8-sig")

        checks = {item["metric"]: item for item in result["qa_assessment"]["checks"]}
        self.assertEqual("the run had 2 QC injection(s), and at least three are needed",
                         checks["median_qc_rsd_percent"]["reason"])
        self.assertEqual("no Blank file followed an injection with detected features in its batch",
                         checks["median_blank_carryover_ratio"]["reason"])
        self.assertNotIn("reason", checks["run_order_intensity_correlation"])
        self.assertIn(
            "QC PCA relative dispersion because the run had 2 QC injection(s), and at least three are needed; "
            "Median blank carryover ratio because no Blank file followed an injection with detected features in its batch.",
            result["qa_results_text"],
        )
        self.assertIn("Median blank carryover ratio\tNot assessed because\tno Blank file followed an injection "
                      "with detected features in its batch", table)
        self.assertNotIn("not_assessed_reasons", table)

    def test_a_qa_report_from_before_the_minimum_is_published_with_it(self) -> None:
        # 0.5.2 computed an RSD from two QC. The text, the table and the audit now all withhold it.
        qa = {"summary": {"sample_count": 8, "alignment_spot_count": 10,
                          "category_counts": {"Sample": 6, "QC": 2, "Blank": 0},
                          "median_qc_rsd_percent": 12.0, "median_qc_detection_rate": 0.9,
                          "run_order_intensity_correlation": 0.1}}
        with tempfile.TemporaryDirectory() as temporary:
            result = generate_publication_report(
                {"project_type": "lcms", "files": []}, qa, temporary,
                app_version="0.5.3", console_version="5.5",
            )
            audit = json.loads(Path(result["audit_file"]).read_text(encoding="utf-8"))

        checks = {item["metric"]: item for item in result["qa_assessment"]["checks"]}
        self.assertEqual("not_assessed", checks["median_qc_rsd_percent"]["status"])
        self.assertNotIn("RSD among QC injections was", result["qa_results_text"])
        self.assertIsNone(audit["qa_report"]["summary"]["median_qc_rsd_percent"])
        self.assertEqual(12.0, qa["summary"]["median_qc_rsd_percent"])

    def test_without_a_qa_matrix_every_criterion_says_so(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            result = generate_publication_report(
                {"project_type": "lcms", "files": []}, None, temporary,
                app_version="0.5.3", console_version="5.5",
            )

        reasons = {item.get("reason") for item in result["qa_assessment"]["checks"]}
        self.assertEqual({"no LC-MS QA matrix was supplied"}, reasons)

    def test_official_library_doi_matches_an_identical_filename_at_another_path(self) -> None:
        workflow = {
            "project_type": "lcms",
            "files": [],
            "lbm_path": "D:/demo/Msp2025_dev.lbm2",
            "library_provenance": [
                {
                    "label": "Official lipid library",
                    "filename": "Msp2025_dev.lbm2",
                    "local_path": "C:/cache/21904324/Msp2025_dev.lbm2",
                    "doi": "10.5281/zenodo.21904324",
                }
            ],
        }
        with tempfile.TemporaryDirectory() as temporary:
            result = generate_publication_report(
                workflow, None, temporary, app_version="0.3.1", console_version="5.5"
            )

        self.assertEqual([], result["warnings"])
        self.assertIn("10.5281/zenodo.21904324", result["methods_text"])

    def test_gcms_methods_use_retention_index_settings_without_lcms_tolerances(self) -> None:
        workflow = {
            "project_type": "gcms",
            "ion_mode": "Positive",
            "target_omics": "Metabolomics",
            "files": [],
            "smoothing_method": "LinearWeightedMovingAverage",
            "minimum_peak_height": 1000,
            "minimum_peak_width": 5,
            "gcms_accuracy_type": "IsNominal",
            "gcms_retention_type": "RI",
            "gcms_alignment_index_type": "RI",
            "gcms_ri_compound_type": "Alkanes",
        }
        with tempfile.TemporaryDirectory() as temporary:
            result = generate_publication_report(
                workflow, None, temporary, app_version="0.2.0", console_version="5.5.241113"
            )
        self.assertIn("Electron-ionization", result["methods_text"])
        self.assertIn("configured RI compound type was Alkanes", result["methods_text"])
        self.assertNotIn("MS1 and MS2 centroid tolerances", result["methods_text"])

    def test_automatic_rt_methods_require_retained_console_evidence(self) -> None:
        workflow = {
            "project_type": "lcms",
            "ion_mode": "Negative",
            "target_omics": "Metabolomics",
            "files": [],
            "execute_automatic_rt_correction": True,
        }
        with tempfile.TemporaryDirectory() as temporary:
            result = generate_publication_report(
                workflow,
                None,
                temporary,
                app_version="0.5.0",
                console_version="5.5",
            )

        self.assertNotIn("learned distributed anchor features", result["methods_text"])
        self.assertTrue(
            any("does not prove that it was performed" in item for item in result["warnings"])
        )

    @staticmethod
    def _write_automatic_rt_audit(
        root: Path,
        summary: str = (
            "0\tQC-reference\tReference\n"
            "1\tSample-1\tDetectedAnchors\n"
        ),
        anchors: str = (
            "0\t1\tTrue\n"
            "0\t2\tTrue\n"
            "1\t1\tTrue\n"
            "1\t2\tTrue\n"
        ),
        method_digest: str | None = None,
    ) -> None:
        """Write the three Console records the way a run leaves them: method file, then its key
        record carrying the method file's hash, then the two audit TSVs from alignment."""
        method = root / "method.txt"
        method.write_text("Execute automatic RT correction for alignment: True\n", encoding="utf-8")
        digest = method_digest or hashlib.sha256(method.read_bytes()).hexdigest()
        keys = root / "method.keys.json"
        keys.write_text(
            json.dumps(
                {
                    "schema": "msdial-method-file-keys.v1",
                    "method_file": "method.txt",
                    "method_file_sha256": digest,
                    # As the Console records it: the key as the method file spells it.
                    "applied": ["Execute automatic RT correction for alignment"],
                    "unrecognised": [],
                    "unusable": [],
                }
            ),
            encoding="utf-8",
        )
        summary_path = root / "automatic_alignment_rt_correction_summary.tsv"
        summary_path.write_text("File ID\tFile name\tModel source\n" + summary, encoding="utf-8")
        anchors_path = root / "automatic_alignment_rt_correction_anchors.tsv"
        anchors_path.write_text("File ID\tAnchor ID\tUsed\n" + anchors, encoding="utf-8")
        record_time = keys.stat().st_mtime
        for path in (summary_path, anchors_path):
            os.utime(path, (record_time + 1, record_time + 1))

    def _automatic_rt_report(self, root: Path) -> tuple[dict, dict]:
        workflow = {
            "project_type": "lcms",
            "ion_mode": "Negative",
            "target_omics": "Metabolomics",
            "files": [],
            "execute_automatic_rt_correction": True,
        }
        evidence = _automatic_rt_correction_evidence(root, workflow)
        result = generate_publication_report(
            workflow, None, root, app_version="0.5.0", console_version="5.5"
        )
        return result, evidence

    def test_automatic_rt_evidence_must_come_from_this_method_file(self) -> None:
        # A key record left by an earlier preparation of the same directory names a method file
        # that is no longer the one there.
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self._write_automatic_rt_audit(root, method_digest="0" * 64)

            result, evidence = self._automatic_rt_report(root)

        self.assertFalse(evidence["performed"])
        self.assertEqual("method_key_record_not_from_this_method_file", evidence["reason"])
        self.assertNotIn("learned distributed anchor features", result["methods_text"])

    def test_automatic_rt_audit_older_than_the_key_record_is_not_this_run(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self._write_automatic_rt_audit(root)
            record_time = (root / "method.keys.json").stat().st_mtime
            stale = root / "automatic_alignment_rt_correction_anchors.tsv"
            os.utime(stale, (record_time - 60, record_time - 60))

            result, evidence = self._automatic_rt_report(root)

        self.assertFalse(evidence["performed"])
        self.assertEqual("audit_older_than_method_key_record", evidence["reason"])

    def test_automatic_rt_methods_word_each_anchor_mode_from_the_audit(self) -> None:
        # MsdialWorkbench#845: the anchor mode and library are read from the audit's summary, and the
        # outlier test is not said to reject a user anchor, which it never does.
        summary = (
            "0\tQC-reference\tReference\t{mode}\tRun\tapproved.txt\tabc\n"
            "1\tSample-1\tDetectedAnchors\t{mode}\tRun\tapproved.txt\tabc\n"
        )
        approval = {"library_sha256": "abc", "rows": {"automatic_accepted": 4, "automatic_rejected": 1}}
        for mode, expected, absent in (
            ("UserOnly", "approved.txt (SHA-256 abc) alone", "learned distributed anchor features and applied"),
            # The audit's anchors are all automatic, so no named anchor was used (CONF-11).
            ("Hybrid", "but no corrected file used one", "filled the retention-time bins they left empty"),
            ("Automatic", "learned distributed anchor features", "anchor library approved.txt"),
        ):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                self._write_automatic_rt_audit(root, summary=summary.format(mode=mode))
                summary_path = root / "automatic_alignment_rt_correction_summary.tsv"
                stamp = summary_path.stat().st_mtime
                summary_path.write_text(
                    "File ID\tFile name\tModel source\tAnchor mode\tRun\tAnchor library\tAnchor library SHA-256\n"
                    + summary.format(mode=mode),
                    encoding="utf-8",
                )
                os.utime(summary_path, (stamp, stamp))
                workflow = {
                    "project_type": "lcms",
                    "ion_mode": "Negative",
                    "target_omics": "Metabolomics",
                    "files": [],
                    "execute_automatic_rt_correction": True,
                    "automatic_rt_correction_anchor_approval": approval,
                }
                text = generate_publication_report(
                    workflow, None, root, app_version="0.5.64", console_version="5.5"
                )["methods_text"]
                self.assertIn(expected, text)
                self.assertNotIn(absent, text)
                if mode == "Automatic":
                    self.assertNotIn("preview run", text)
                    self.assertNotIn("does not reject a user anchor", text)
                else:
                    self.assertIn("reviewed in a preview run", text)
                    self.assertIn("4 anchor(s) were accepted and 1 rejected", text)
                    self.assertIn("does not reject a user anchor", text)

    def test_automatic_rt_reference_anchors_alone_are_not_a_correction(self) -> None:
        # The reference file's anchors are always marked used. A run in which every other file
        # kept its original RT, or where a Blank copied the reference's identity map, corrected
        # nothing.
        cases = {
            "every other file uncorrected": (
                "0\tQC-reference\tReference\n1\tSample-1\tUncorrected\n",
                "0\t1\tTrue\n0\t2\tTrue\n1\t1\tFalse\n",
            ),
            "blank copies the reference": (
                "0\tQC-reference\tReference\n1\tBlank-1\tNearestBlank\n",
                "0\t1\tTrue\n0\t2\tTrue\n",
            ),
        }
        for name, (summary, anchors) in cases.items():
            with self.subTest(name), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                self._write_automatic_rt_audit(root, summary=summary, anchors=anchors)

                result, evidence = self._automatic_rt_report(root)

                self.assertFalse(evidence["performed"])
                self.assertEqual("audit_does_not_show_correction", evidence["reason"])
                self.assertTrue(
                    any("does not prove that it was performed" in item for item in result["warnings"])
                )

    def test_automatic_rt_counts_what_the_correction_reached(self) -> None:
        # A Blank interpolated between two corrected samples is part of a real correction, and
        # the Methods text says how much of the run was corrected rather than only "applied".
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self._write_automatic_rt_audit(
                root,
                summary=(
                    "0\tQC-reference\tReference\n"
                    "1\tSample-1\tDetectedAnchors\n"
                    "2\tBlank-1\tInterpolatedBlank\n"
                    "3\tSample-2\tDetectedAnchors\n"
                    "4\tSample-3\tUncorrected\n"
                ),
                anchors=(
                    "0\t1\tTrue\n0\t2\tTrue\n0\t3\tTrue\n"
                    "1\t1\tTrue\n1\t2\tTrue\n"
                    "3\t2\tTrue\n3\t3\tTrue\n"
                    "4\t1\tFalse\n"
                ),
            )

            result, evidence = self._automatic_rt_report(root)

        self.assertTrue(evidence["performed"])
        self.assertEqual(2, evidence["corrected_file_count"])
        self.assertEqual(3, evidence["selected_anchor_count"])
        # The reference is counted on its own, so the three counts partition the other files.
        self.assertIn(
            "Of the other 4 audited file(s), 2 were corrected from their own anchors "
            "(3 distinct anchor(s) used), 1 Blank file(s) took an interpolated or "
            "nearest-sample model, and 1 kept their original retention times",
            result["methods_text"],
        )
        # One file left at its measured RTs means aligned RTs are not all on the reference axis.
        self.assertNotIn("are therefore on the retention-time axis", result["methods_text"])
        self.assertIn("only where none of those files contributes", result["methods_text"])
        # retention_time_in_seconds is a mean of apex RTs; start and end are single apex RTs.
        self.assertIn("is the mean of the contributing peaks' apex retention times", result["methods_text"])
        self.assertIn("earliest and latest single apex retention times", result["methods_text"])
        self.assertNotIn("averages corrected and measured", result["methods_text"])
        self.assertTrue(any("left 1 file(s) uncorrected" in item for item in result["warnings"]))

    def test_automatic_rt_a_value_the_console_discarded_is_not_proof(self) -> None:
        # The Console records "<key>: <value>" under unusable and runs with its default.
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self._write_automatic_rt_audit(root)
            keys = root / "method.keys.json"
            record = json.loads(keys.read_text(encoding="utf-8"))
            record["unusable"] = ["Automatic RT correction maximum anchors: 3000000000"]
            keys.write_text(json.dumps(record), encoding="utf-8")
            for path in root.glob("automatic_alignment_rt_correction_*.tsv"):
                later = keys.stat().st_mtime + 1
                os.utime(path, (later, later))

            result, evidence = self._automatic_rt_report(root)

        self.assertFalse(evidence["performed"])
        self.assertEqual("method_key_value_discarded_by_console", evidence["reason"])
        self.assertEqual(["automatic rt correction maximum anchors"], evidence["discarded_keys"])

    def test_automatic_rt_a_setting_the_console_read_as_blank_is_not_proof(self) -> None:
        # A blank value also leaves the Console on its default.
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self._write_automatic_rt_audit(root)
            keys = root / "method.keys.json"
            record = json.loads(keys.read_text(encoding="utf-8"))
            record["blank"] = ["Automatic RT correction minimum anchors"]
            keys.write_text(json.dumps(record), encoding="utf-8")
            for path in root.glob("automatic_alignment_rt_correction_*.tsv"):
                later = keys.stat().st_mtime + 1
                os.utime(path, (later, later))

            result, evidence = self._automatic_rt_report(root)

        self.assertFalse(evidence["performed"])
        self.assertEqual(["automatic rt correction minimum anchors"], evidence["discarded_keys"])

    def test_automatic_rt_a_key_applied_once_is_not_discarded(self) -> None:
        # A key given twice, once blank and once with a value, was set: the Console keeps the
        # last value it applied.
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self._write_automatic_rt_audit(root)
            keys = root / "method.keys.json"
            record = json.loads(keys.read_text(encoding="utf-8"))
            record["applied"].append("Automatic RT correction minimum anchors")
            record["blank"] = ["Automatic RT correction minimum anchors"]
            keys.write_text(json.dumps(record), encoding="utf-8")
            for path in root.glob("automatic_alignment_rt_correction_*.tsv"):
                later = keys.stat().st_mtime + 1
                os.utime(path, (later, later))

            result, evidence = self._automatic_rt_report(root)

        self.assertTrue(evidence["performed"], evidence)

    # The Console's audit as it writes it, with every column the viewer reads.
    FULL_SUMMARY = (
        "File ID\tFile name\tFile type\tAnalytical order\tCandidate count\tMatched anchors\t"
        "Used anchors\tModel source\tReference score\tMedian absolute offset (min)\t"
        "Maximum absolute offset (min)\tNote\n"
        "0\tQC-reference\tQC\t1\t5\t2\t2\tReference\t0.9\t0\t0\t\n"
        "1\tSample-1\tSample\t2\t5\t2\t2\tDetectedAnchors\t0.8\t0.02\t0.03\t\n"
        "2\tBlank-1\tBlank\t3\t5\t2\t0\tInterpolatedBlank\t0\t0\t0\t"
        "Blank model is estimated from neighboring non-Blank injections.\n"
    )
    FULL_ANCHORS = (
        "File ID\tFile name\tAnchor ID\tm/z\tReference RT (min)\tOriginal RT (min)\t"
        "Offset (min)\tQuality score\tNon-Blank sample coverage\tUsed\tStatus\n"
        "0\tQC-reference\t1\t100\t2\t2\t0\t0.8\t1\tTrue\tReference\n"
        "0\tQC-reference\t2\t200\t4\t4\t0\t0.8\t1\tTrue\tReference\n"
        "1\tSample-1\t1\t100\t2\t2.03\t-0.03\t0.7\t1\tTrue\tUsed\n"
        "1\tSample-1\t2\t200\t4\t4.01\t-0.01\t0.8\t1\tTrue\tUsed\n"
        "2\tBlank-1\t1\t100\t2\t2.05\t-0.05\t0.6\t1\tFalse\tBlankInterpolateByOrder\n"
        "2\tBlank-1\t2\t200\t4\t4.02\t-0.02\t0.6\t1\tFalse\tBlankInterpolateByOrder\n"
    )

    def _write_full_automatic_rt_audit(self, root: Path, **record_changes) -> None:
        self._write_automatic_rt_audit(root)
        keys = root / "method.keys.json"
        record = json.loads(keys.read_text(encoding="utf-8"))
        record.update(record_changes)
        keys.write_text(json.dumps(record), encoding="utf-8")
        later = keys.stat().st_mtime + 1
        for name, content in (
            ("automatic_alignment_rt_correction_summary.tsv", self.FULL_SUMMARY),
            ("automatic_alignment_rt_correction_anchors.tsv", self.FULL_ANCHORS),
        ):
            (root / name).write_text(content, encoding="utf-8")
            os.utime(root / name, (later, later))

    def test_automatic_rt_methods_name_the_blanks_corrected_with_their_own_anchors(self) -> None:
        # MsdialWorkbench#1051.
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self._write_full_automatic_rt_audit(root)
            before, evidence = self._automatic_rt_report(root)
            self.assertEqual(0, evidence["corrected_blank_count"])
            self.assertNotIn("the named anchors detected in them alone", before["methods_text"])

            for name, change in (
                ("summary", lambda text: text.replace("\t0\tInterpolatedBlank\t", "\t2\tDetectedAnchors\t")),
                ("anchors", lambda text: text.replace("\tFalse\tBlankInterpolateByOrder", "\tTrue\tUsed")),
            ):
                path = root / f"automatic_alignment_rt_correction_{name}.tsv"
                stamp = path.stat().st_mtime
                path.write_text(change(path.read_text(encoding="utf-8")), encoding="utf-8")
                os.utime(path, (stamp, stamp))
            after, evidence = self._automatic_rt_report(root)
            # Without the sample, only the Blank is corrected: no correction of the run.
            path = root / "automatic_alignment_rt_correction_summary.tsv"
            path.write_text(path.read_text(encoding="utf-8").replace(
                "\tSample\t2\t5\t2\t2\tDetectedAnchors", "\tSample\t2\t5\t2\t0\tUncorrected"), encoding="utf-8")
            _, blank_only = self._automatic_rt_report(root)

        self.assertEqual((False, "audit_does_not_show_correction", 1),
                         (blank_only["performed"], blank_only["reason"], blank_only["corrected_blank_count"]))
        self.assertTrue(evidence["performed"], evidence)
        self.assertEqual((2, 1), (evidence["corrected_file_count"], evidence["corrected_blank_count"]))
        self.assertIn("include 1 Blank file(s), corrected from the named anchors detected in them alone", after["methods_text"])

    def test_automatic_rt_report_and_audit_viewer_reach_one_verdict(self) -> None:
        # The viewer used to judge the same records with its own rule and call a run verified
        # whose correction the report refused to describe: a key not applied, a discarded
        # setting, or no file but the reference corrected.
        from msdial_app.automatic_rt_review import read_automatic_rt_review

        def mismatch(root: Path) -> None:
            (root / "method.txt").write_text("Different method\n", encoding="utf-8")

        def stale(root: Path) -> None:
            record_time = (root / "method.keys.json").stat().st_mtime
            path = root / "automatic_alignment_rt_correction_summary.tsv"
            os.utime(path, (record_time - 60, record_time - 60))

        def nothing_corrected(root: Path) -> None:
            path = root / "automatic_alignment_rt_correction_summary.tsv"
            path.write_text(
                self.FULL_SUMMARY.replace("\t2\tDetectedAnchors\t", "\t0\tUncorrected\t"),
                encoding="utf-8",
            )

        cases = {
            "performed": ({}, None),
            "method_key_record_not_from_this_method_file": ({}, mismatch),
            "audit_older_than_method_key_record": ({}, stale),
            "method_key_not_applied": ({"applied": []}, None),
            "method_key_value_discarded_by_console": (
                {"unusable": ["Automatic RT correction outlier MAD threshold: -1"]}, None
            ),
            "audit_does_not_show_correction": ({}, nothing_corrected),
        }
        for reason, (record_changes, change) in cases.items():
            with self.subTest(reason), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                self._write_full_automatic_rt_audit(root, **record_changes)
                if change:
                    change(root)

                viewer = read_automatic_rt_review(root)["method_audit"]
                result, evidence = self._automatic_rt_report(root)

                self.assertEqual(reason, evidence["reason"])
                self.assertEqual(reason, viewer["reason"])
                self.assertEqual(evidence["performed"], viewer["status"] == "verified")
                self.assertEqual(
                    evidence["performed"],
                    "learned distributed anchor features" in result["methods_text"],
                )

    def test_automatic_rt_blank_anchors_do_not_stop_a_described_correction(self) -> None:
        # A Blank's anchors are never used; they neither prove nor disprove the correction.
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self._write_full_automatic_rt_audit(root)

            result, evidence = self._automatic_rt_report(root)

        self.assertTrue(evidence["performed"], evidence)
        self.assertEqual(1, evidence["corrected_file_count"])
        self.assertEqual(2, evidence["selected_anchor_count"])
        self.assertIn("1 Blank file(s) took an interpolated or nearest-sample model", result["methods_text"])

    def test_automatic_rt_a_discarded_key_is_read_whatever_its_case_or_value(self) -> None:
        # The Console spells the key as the method file does and appends the value it refused.
        for entry in (
            "AUTOMATIC RT CORRECTION MINIMUM ANCHORS: many",
            "Automatic RT correction minimum anchors :  ",
        ):
            with self.subTest(entry), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                self._write_full_automatic_rt_audit(root, unusable=[entry])

                _, evidence = self._automatic_rt_report(root)

                self.assertEqual("method_key_value_discarded_by_console", evidence["reason"])
                self.assertEqual(["automatic rt correction minimum anchors"], evidence["discarded_keys"])

    def test_automatic_rt_settings_stay_out_of_table_s1_when_off(self) -> None:
        workflow = {
            "project_type": "lcms",
            "ion_mode": "Negative",
            "target_omics": "Metabolomics",
            "files": [],
            "execute_automatic_rt_correction": False,
            "automatic_rt_correction_minimum_anchors": 3,
            "automatic_rt_correction_outlier_mad_threshold": 3.5,
            "sample_table_proposal": {"analytical_order": {"derived_from": "listing"}},
        }
        with tempfile.TemporaryDirectory() as temporary:
            result = generate_publication_report(
                workflow, None, temporary, app_version="0.5.0", console_version="5.5"
            )
            with zipfile.ZipFile(result["supplementary_workbook"]) as workbook:
                guided = workbook.read("xl/worksheets/sheet2.xml").decode("utf-8")
            with Path(result["supplementary_table"]).open(
                encoding="utf-8-sig", newline=""
            ) as handle:
                parameters = {row["Parameter"] for row in csv.DictReader(handle, delimiter="\t")}

        self.assertNotIn("minimum anchors", guided.casefold())
        self.assertNotIn("outlier mad", guided.casefold())
        self.assertNotIn("sample table proposal", guided.casefold())
        # The full record keeps both.
        self.assertIn("sample_table_proposal", parameters)
        self.assertIn("automatic_rt_correction_minimum_anchors", parameters)

    def test_automatic_rt_methods_and_table_use_console_audit_files(self) -> None:
        workflow = {
            "project_type": "lcms",
            "ion_mode": "Negative",
            "target_omics": "Metabolomics",
            "files": [],
            "execute_automatic_rt_correction": True,
        }
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self._write_automatic_rt_audit(root)

            result = generate_publication_report(
                workflow,
                None,
                root,
                app_version="0.5.0",
                console_version="5.5",
            )

            with Path(result["supplementary_table"]).open(
                encoding="utf-8-sig", newline=""
            ) as handle:
                rows = list(csv.DictReader(handle, delimiter="\t"))
            with zipfile.ZipFile(result["supplementary_workbook"]) as workbook:
                guided = workbook.read("xl/worksheets/sheet2.xml").decode("utf-8")

        self.assertIn("reference file QC-reference", result["methods_text"])
        self.assertIn(
            "reference file QC-reference, which defines the axis and keeps its measured "
            "retention times. Of the other 1 audited file(s), 1 were corrected from their own "
            "anchors (2 distinct anchor(s) used)",
            result["methods_text"],
        )
        # Every other file corrected: the unqualified axis statement holds, with no warning.
        self.assertIn(
            "are therefore on the retention-time axis of reference file QC-reference",
            result["methods_text"],
        )
        self.assertFalse(any("uncorrected" in item for item in result["warnings"]))
        self.assertFalse(
            any("does not prove that it was performed" in item for item in result["warnings"])
        )
        self.assertTrue(
            any(
                row["Section"] == "Automatic alignment RT correction evidence"
                and row["Parameter"] == "reference_file_name"
                and row["Value"] == "QC-reference"
                for row in rows
            )
        )
        self.assertIn("Automatic alignment RT correction evidence", guided)
        self.assertIn("QC-reference", guided)

    def test_console_version_prefers_version_option(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            executable = Path(temporary) / "fake-console.exe"
            executable.write_bytes(b"")
            with patch(
                "msdial_app.workflow.subprocess.run",
                return_value=CompletedProcess([], 0, "5.5.260323\n", ""),
            ) as run:
                self.assertEqual("5.5.260323", console_version(str(executable)))
            self.assertEqual("--version", run.call_args.args[0][-1])


if __name__ == "__main__":
    unittest.main()
