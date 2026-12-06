import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from msdial_app.deconvolution import amplitude_cutoff_record
from msdial_app.materials_methods import _aif_amplitude_sentence
from msdial_app.workflow import _write_method, prepare_run, prepare_tuning_run


class AifAmplitudeTests(unittest.TestCase):
    def state(self, root, mode="AIF"):
        raw = root / "sample.mzML"
        raw.touch()
        console = root / "console.exe"
        console.touch()
        template = root / "template.txt"
        template.write_text("# Deconvolution\nAmplitude cut off: 999\n")
        return {
            "project_type": "lcms",
            "template_path": str(template),
            "console_path": str(console),
            "output_root": str(root / "out"),
            "target_omics": "Metabolomics",
            "minimum_peak_height": 5900,
            "files": [
                {
                    "file_path": str(raw),
                    "file_name": "sample",
                    "file_type": "QC",
                    "class_id": "QC",
                    "analytical_order": 1,
                    "batch": 1,
                    "acquisition_type": mode,
                }
            ],
        }

    def test_aif_and_other_modes_and_method_hash_bound_rule(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for mode, value in [("AIF", 2950), ("DDA", 0), ("SWATH", 0)]:
                state = self.state(root, mode)
                path = root / "method.txt"
                _write_method(path, state)
                self.assertIn(f"Amplitude cut off: {value}", path.read_text())
                record = json.loads(path.with_suffix(".rules.json").read_text())
                self.assertEqual(
                    record["method_sha256"],
                    hashlib.sha256(path.read_bytes()).hexdigest(),
                )
                self.assertEqual(record["rules"][0]["value"], value)
                self.assertEqual(
                    record["rules"][0]["rule_id"], "aif_ms2dec_amplitude_cutoff_v1"
                )

    def test_explicit_factor_and_deviation_are_reported(self):
        record = amplitude_cutoff_record(
            {
                "minimum_peak_height": 5900,
                "acquisition_type": "AIF",
                "aif_ms2_amplitude_factor": 0.2,
            }
        )
        self.assertEqual(record["value"], 1180)
        self.assertTrue(record["deviation"])
        self.assertIn("explicit deviation", _aif_amplitude_sentence(record))
        self.assertEqual(
            amplitude_cutoff_record(
                {"minimum_peak_height": 5901, "acquisition_type": "AIF"}
            )["value"],
            2951,
        )

    def test_invalid_factors_and_mixed_modes_refuse(self):
        for factor in ("nan", float("inf"), -1, True, None):
            with self.subTest(factor=factor), self.assertRaises(ValueError):
                amplitude_cutoff_record({"aif_ms2_amplitude_factor": factor})
        with self.assertRaisesRegex(ValueError, "separate runs"):
            amplitude_cutoff_record(
                {"files": [{"acquisition_type": "AIF"}, {"acquisition_type": "DDA"}]}
            )

    def test_prepare_run_manifest_and_zero_threshold_diagnostic(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state = self.state(root)
            with (
                patch("msdial_app.workflow.validate_workflow", return_value=[]),
                patch("msdial_app.workflow.console_version", return_value="test"),
                patch("msdial_app.workflow.inspect_console_path", return_value={}),
            ):
                prepared = prepare_run(state)
                manifest = json.loads(Path(prepared["manifest"]).read_text())
                self.assertEqual(
                    manifest["ms2_deconvolution_amplitude_cutoff"]["value"], 2950
                )
                self.assertEqual(
                    prepared["ms2_deconvolution_amplitude_cutoff"]["factor"], 0.5
                )
                diagnostic = prepare_tuning_run(
                    state, state["files"][0]["file_path"], root / "diagnostic"
                )
                self.assertIn(
                    "Amplitude cut off: 0", Path(diagnostic["method_file"]).read_text()
                )
                self.assertEqual(
                    diagnostic["ms2_deconvolution_amplitude_cutoff"]["value"], 0
                )
            self.assertNotIn("ms2_deconvolution_amplitude_cutoff", state)
