"""One file measured with polarity switching, named for both polarities beside a control or QC word.

QC_Control_pos_neg_01.raw was read as a negative file: its pos stood beside control, where a token may name a sample, and
its neg beside no such word. A positive unit every file of which switches polarity was refused for its own control pools
(attribution_admitted_another_units_inputs), while its samples' names, S1_pos_neg_01.raw, stated both polarities and were
its own.

Every name here is synthetic. No raw data.
"""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

_CONFIG = tempfile.TemporaryDirectory()
with patch.dict(os.environ, {"LOCALAPPDATA": _CONFIG.name}):
    from msdial_app.repository_analysis_rows import ATTRIBUTION_ADMITTED_ANOTHER_UNITS_INPUTS
    from msdial_app.repository_reanalysis import (
        JOINED_NAMES_ANOTHER_UNIT,
        PREFIXED_MEMBER_PAIRING,
        AttributionCoverageError,
        name_polarities,
        names_both_polarities,
        names_state_polarity,
    )

from test_attribution_routes import _Pairings, _reading
from test_replicate_injections import UNIT_SCOPED, _st001264, _Workspace

UNITS = ("Positive", "Negative")
BOTH = ["Negative", "Positive"]


class APolarityPairAfterAControlWordIsOneWord(unittest.TestCase):
    def test_a_name_that_gives_both_right_after_such_a_word_is_neither_units_alone(self) -> None:
        for name in ("QC_Control_pos_neg_01.mzML", "QC_neg_pos_1.raw", "run7_Blank_pos-neg.raw", "Ctrl Positive Negative 2.d",
                     "batch2/QC_pos_neg_1.raw"):
            with self.subTest(name=name):
                self.assertTrue(names_both_polarities(name))
                for polarity_named in (False, True):
                    self.assertEqual(set(), name_polarities(name, polarity_named=polarity_named))
                # A listing that holds one still names its files by polarity, as it did when half of the pair was read.
                self.assertTrue(names_state_polarity([name]))

    def test_a_sample_rows_name_states_both(self) -> None:
        for unit in UNITS:
            self.assertEqual(BOTH, _reading("QC_Control_pos_neg_01.mzML", unit)["polarities"])
            self.assertEqual(BOTH, _reading("S1_pos_neg_01.mzML", unit)["polarities"])

    def test_every_other_name_is_read_as_before(self) -> None:
        """(the reading in a listing that names no polarity, in one that does)."""
        for name, unnamed, named in (
            ("Neg_Ctrl_1_pos.raw", {"Positive"}, {"Positive"}),
            ("pos_ctrl_neg.raw", set(), {"Positive", "Negative"}),
            ("x_neg_QC_pos.raw", set(), {"Positive", "Negative"}),
            ("QC_neg_1.raw", set(), {"Negative"}),
            # The control word follows the pair: a positive control in negative mode, a negative blank in positive mode.
            ("S1_neg_pos_ctrl.raw", {"Negative"}, {"Negative"}),
            ("QC_neg_pos_ctrl.raw", set(), {"Positive", "Negative"}),
            ("x_pos_neg_blank_3.raw", {"Positive"}, {"Positive"}),
            # A number glued to the second word: a sample's code (Positive1), never a polarity token.
            ("neg_Positive1.raw", {"Negative"}, {"Negative"}),
            ("QC_pos_pos_1.raw", {"Positive"}, {"Positive"}),
            # No control word beside the pair, and a folder, state both as they did.
            ("S1_pos_neg_01.raw", {"Positive", "Negative"}, {"Positive", "Negative"}),
            ("QC_pos_neg/S1.raw", {"Positive", "Negative"}, {"Positive", "Negative"}),
        ):
            with self.subTest(name=name):
                self.assertFalse(names_both_polarities(name))
                self.assertEqual((unnamed, named), (name_polarities(name, polarity_named=False),
                                                    name_polarities(name, polarity_named=True)))


class TheCoverageTakesASwitchingControlInEitherUnit(_Workspace):
    SAMPLES = [f"S{index}_pos_neg_01.raw" for index in range(1, 5)]
    CONTROLS = ["QC_Control_pos_neg_01.raw", "QC_Control_pos_neg_02.raw"]

    def judged(self, unit: str, members: list[str], values: dict | None = None) -> dict:
        project, payloads = _st001264(members, [(name[:-4], name) for name in members])
        project.ion_mode = unit
        for row in project.sample_metadata:
            row["values"] = dict(values or {})
        return self.lease(project, payloads)["attribution_coverage"]

    def test_the_positive_and_the_negative_unit_both_run_it(self) -> None:
        for unit in UNITS:
            with self.subTest(unit=unit):
                coverage = self.judged(unit, [*self.SAMPLES, *self.CONTROLS])
                self.assertEqual(("passed", 6, 6, 0, 0),
                                 (coverage["status"], coverage["declared_rows"], coverage["admitted_rows"],
                                  coverage["rows_of_another_unit"], coverage["inputs_of_another_units_rows"]))

    def test_its_name_outweighs_the_rows_attribute_as_a_samples_does(self) -> None:
        """A study may give the rows of both its units one polarity attribute; a name that states both is read first."""
        for unit, other in (UNITS, UNITS[::-1]):
            with self.subTest(unit=unit):
                coverage = self.judged(unit, [*self.SAMPLES, *self.CONTROLS], {"Scan polarity": other.lower()})
                self.assertEqual(("passed", 0), (coverage["status"], coverage["rows_of_another_unit"]))

    def test_a_control_of_the_other_polarity_alone_still_refuses_the_unit(self) -> None:
        for unit, stray in (("Positive", "QC_Control_neg_03.raw"), ("Negative", "QC_Control_pos_03.raw"),
                            ("Positive", "S9_neg_pos_ctrl.raw")):
            with self.subTest(unit=unit, stray=stray):
                with self.assertRaises(AttributionCoverageError) as raised:
                    self.judged(unit, [*self.SAMPLES, *self.CONTROLS, stray])
                coverage = raised.exception.coverage
                self.assertEqual((ATTRIBUTION_ADMITTED_ANOTHER_UNITS_INPUTS, 1),
                                 (coverage["reason"], coverage["inputs_of_another_units_rows"]))
                self.assertEqual([stray[:-4]], [item["sample_id"] for item in coverage["rows_of_another_unit_listed"]])

    def test_a_unit_scoped_archive_takes_one_no_row_names(self) -> None:
        for unit in UNITS:
            with self.subTest(unit=unit):
                project, payloads = _st001264(["S1.raw", self.CONTROLS[0]], [("S1", "S1.raw")])
                project.ion_mode = unit
                project.download_scope = dict(UNIT_SCOPED)
                manifest = self.lease(project, payloads)
                self.assertEqual([self.CONTROLS[0], "S1.raw"],
                                 sorted(Path(item).name for item in manifest["input_candidates"]))


class AnInferredPairingTakesASwitchingControlInEitherUnit(_Pairings):
    def test_a_prefixed_member_is_paired_in_both_units(self) -> None:
        member, declared = "run12_QC_Control_pos_neg_01.raw", "QC_Control_pos_neg_01.raw"
        for unit in UNITS:
            with self.subTest(unit=unit):
                found = self.pairings([member, "run13_S1.raw"], [("c", declared), ("s", "S1.raw")], ion_mode=unit)
                self.assertEqual((declared, PREFIXED_MEMBER_PAIRING), found["paired"].get(member))
                self.assertEqual([], found["refused"])

    def test_its_folder_still_decides(self) -> None:
        found = self.pairings(["NEG/run12_QC_pos_neg_1.raw"], [("c", "QC_pos_neg_1.raw")], ion_mode="Positive")
        self.assertEqual({}, found["paired"])
        self.assertEqual(["polarity_token_contradicts_ion_mode"], [item["reason"] for item in found["refused"]])

    def test_a_pair_beside_no_control_word_is_refused_in_both_units_as_before(self) -> None:
        for unit in UNITS:
            with self.subTest(unit=unit):
                found = self.pairings(["run14_S1_pos_neg_01.raw"], [("s", "S1_pos_neg_01.raw")], ion_mode=unit)
                self.assertEqual({}, found["paired"])
                self.assertEqual(["polarity_token_contradicts_ion_mode"], [item["reason"] for item in found["refused"]])


class AJoinedCellKeepsASwitchingControlInEitherUnit(unittest.TestCase):
    def test_one_control_in_two_encodings_is_both_units_own(self) -> None:
        for unit in UNITS:
            with self.subTest(unit=unit):
                reading = _reading("QC_Control_pos_neg_01.raw; QC_Control_pos_neg_01.mzML", unit)
                self.assertEqual((["QC_Control_pos_neg_01.raw", "QC_Control_pos_neg_01.mzML"], "", [], BOTH),
                                 (reading["names"], reading["reason"], reading["dropped"], reading["polarities"]))

    def test_beside_another_polaritys_name_it_is_the_units_own(self) -> None:
        cell = "QC_Control_pos_neg_01.raw; S1_{}.raw"
        for unit, other in (("Positive", "neg"), ("Negative", "pos")):
            with self.subTest(unit=unit):
                reading = _reading(cell.format(other), unit)
                self.assertEqual((["QC_Control_pos_neg_01.raw"], ""), (reading["names"], reading["reason"]))

    def test_a_cell_of_the_other_polarity_alone_is_still_another_units(self) -> None:
        reading = _reading("S1_neg_pos_ctrl.raw; S1_neg_pos_ctrl.mzML", "Positive")
        self.assertEqual(([], JOINED_NAMES_ANOTHER_UNIT), (reading["names"], reading["reason"]))


if __name__ == "__main__":
    unittest.main()
