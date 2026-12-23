"""A second dataset should only have to confirm what changed.

That premise has two halves, and only one of them is safe on its own. Settings must
carry from one analysis to the next, and confirmations must not: a Class assignment
agreed for one set of file names is not an agreement about another set, and a workset
that carried it would answer a question nobody was asked.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from msdial_app.agent_workflow import build_guided_plan
from msdial_app.worksets import describe_workset_candidate, get_workset, save_workset

ROOT = Path(__file__).resolve().parent.parent
TEMPLATE = ROOT / "resources" / "msdial_console_param4lipidomics.txt"


class WorksetCandidateTests(unittest.TestCase):
    def test_the_method_settings_carry(self) -> None:
        candidate = describe_workset_candidate(
            {
                "project_type": "lcms",
                "target_omics": "Lipidomics",
                "use_retention_time_for_annotation": True,
                "retention_time_tolerance": 2,
                "number_of_threads": 8,
            }
        )
        self.assertEqual(2, candidate["reusable_answers"]["retention_time_tolerance"])
        self.assertEqual(8, candidate["reusable_answers"]["number_of_threads"])
        self.assertTrue(candidate["worth_saving"])

    def test_a_confirmation_is_not_inherited(self) -> None:
        candidate = describe_workset_candidate(
            {"number_of_threads": 8, "class_assignment_confirmed": True}
        )
        self.assertNotIn("class_assignment_confirmed", candidate["reusable_answers"])
        self.assertIn("class_assignment_confirmed", candidate["not_reusable"])
        self.assertIn(
            "the next dataset has its own",
            candidate["not_reusable"]["class_assignment_confirmed"],
        )

    def test_the_dilution_factor_stays_with_the_batch_that_was_prepared(self) -> None:
        candidate = describe_workset_candidate({"dilution_factor": 10})
        self.assertNotIn("dilution_factor", candidate["reusable_answers"])
        self.assertIn("scales every concentration", candidate["not_reusable"]["dilution_factor"])

    def test_paths_to_this_dataset_do_not_travel(self) -> None:
        candidate = describe_workset_candidate(
            {
                "input_path": "D:/data/run1",
                "output_root": "D:/out/run1",
                "repository_metadata_path": "D:/meta/MTBLS1.json",
                "number_of_threads": 8,
            }
        )
        self.assertEqual({"number_of_threads": 8}, candidate["reusable_answers"])

    def test_a_measured_threshold_says_it_was_measured(self) -> None:
        # It is a legitimate laboratory setting and it carries, but saving a number that
        # a diagnostic produced from these files, as though it had been chosen, is how a
        # threshold nobody measured ends up in somebody else's run.
        candidate = describe_workset_candidate(
            {"parameter_strategy": "target_peak_count", "minimum_peak_height": 500}
        )
        self.assertEqual(500, candidate["reusable_answers"]["minimum_peak_height"])
        self.assertTrue(candidate["caveats"])
        self.assertIn("measured by a", candidate["caveats"][0])

    def test_a_chosen_threshold_needs_no_caveat(self) -> None:
        candidate = describe_workset_candidate(
            {"parameter_strategy": "default", "minimum_peak_height": 1000}
        )
        self.assertEqual([], candidate["caveats"])

    def test_a_workset_already_in_use_and_unchanged_is_not_offered_again(self) -> None:
        source = {"id": "lab", "answers": {"number_of_threads": 8}}
        unchanged = describe_workset_candidate({"number_of_threads": 8}, source=source)
        self.assertFalse(unchanged["worth_saving"])
        self.assertEqual({}, unchanged["changed_from_source"])

        changed = describe_workset_candidate({"number_of_threads": 16}, source=source)
        self.assertTrue(changed["worth_saving"])
        self.assertEqual({"was": 8, "now": 16}, changed["changed_from_source"]["number_of_threads"])


class WorksetRoundTripTests(unittest.TestCase):
    """What is saved must be what comes back, and no more than that."""

    def setUp(self) -> None:
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)
        for name in ("run_1_ctrl.mzML", "run_2_ctrl.mzML", "run_3_dosed.mzML", "run_4_dosed.mzML"):
            (self.root / name).write_text("", encoding="ascii")
        self.console = self.root / "MSDIALCUI.exe"
        self.console.write_text("", encoding="ascii")
        self.lbm = self.root / "lab_library.lbm2"
        self.lbm.write_bytes(b"laboratory library")
        self.saved: list[Path] = []

    def tearDown(self) -> None:
        for path in self.saved:
            if path.exists():
                path.unlink()
        self.directory.cleanup()

    def _answers(self, **extra) -> dict:
        answers = {
            "project_type": "lcms",
            "ion_mode": "Negative",
            "target_omics": "Lipidomics",
            "parameter_strategy": "default",
            "execute_rt_correction": False,
            "library_strategy": "existing",
            "libraries": {"lbm_path": str(self.lbm)},
            "use_retention_time_for_annotation": True,
            "retention_time_tolerance": 2,
            "number_of_threads": 8,
            "run_qa": False,
            "generate_materials_methods": False,
            "console_path": str(self.console),
            "template_path": str(TEMPLATE),
            "class_assignment_confirmed": True,
            # The laboratory lipidomics profile's own answers.
            "solvent_type": "CH3COONH4",
            "analysis_purpose": "reuse test",
            "output_root": str(self.root / "out"),
        }
        answers.update(extra)
        return answers

    def _save(self, name: str, answers: dict) -> dict:
        item = save_workset(name, answers, description="round trip test")
        self.saved.append(Path(item["file"]))
        return item

    def test_the_plan_offers_a_workset_and_names_it_after_the_method(self) -> None:
        plan = build_guided_plan(str(self.root), self._answers())
        suggestion = plan["workset_suggestion"]
        self.assertTrue(suggestion["worth_saving"])
        self.assertIn("LC-MS", suggestion["suggested_name"])
        self.assertIn("Lipidomics", suggestion["suggested_name"])
        self.assertIn("lab_library", suggestion["suggested_name"])

    def test_the_second_dataset_inherits_the_settings(self) -> None:
        item = self._save("lab lipidomics reuse test", self._answers())
        # The study's question and where it writes belong to the dataset, and are asked again.
        second = build_guided_plan(
            str(self.root),
            {"class_assignment_confirmed": True, "analysis_purpose": "second batch",
             "output_root": str(self.root / "second")},
            item["id"],
        )
        self.assertTrue(second["ready_to_prepare"], second["blockers"])
        self.assertEqual("CH3COONH4", second["workflow"]["solvent"])
        workflow = second["workflow"]
        self.assertEqual(8, workflow["number_of_threads"])
        self.assertEqual(str(self.lbm), workflow["lbm_path"])

    def test_the_second_dataset_is_still_asked_to_confirm_its_own_classes(self) -> None:
        # This is the whole point of separating the two halves: inheriting the library
        # and the tolerance must not also inherit somebody's agreement about a different
        # set of file names.
        item = self._save("lab lipidomics confirmation test", self._answers())
        stored = get_workset(item["id"])
        self.assertNotIn("class_assignment_confirmed", stored["answers"])

        second = build_guided_plan(str(self.root), {}, item["id"])
        ids = [question["id"] for question in second["remaining_questions"]]
        self.assertIn("class_assignment_confirmed", ids)
        self.assertFalse(second["ready_to_prepare"])

    def test_a_run_records_the_answers_it_used(self) -> None:
        # workflow-settings.json holds the resolved parameters and cannot say which of
        # them anyone decided, so a workset cannot be rebuilt from it.
        from msdial_app.server import _read_guided_answers, _write_guided_answers

        run_directory = self.root / "run"
        run_directory.mkdir()
        plan = build_guided_plan(str(self.root), self._answers())
        written = _write_guided_answers({"run_directory": str(run_directory)}, plan)
        self.assertTrue(Path(written).is_file())

        payload = json.loads(Path(written).read_text(encoding="utf-8"))
        self.assertEqual(self.root.resolve(), Path(payload["input_path"]).resolve())
        self.assertEqual(8, payload["answers"]["number_of_threads"])

        recovered = _read_guided_answers(str(run_directory))
        self.assertEqual(2, recovered["retention_time_tolerance"])

    def _maximum_anchors(self, plan: dict) -> tuple:
        """The number in the plan's answers, in its workflow and in the method file it would write."""
        from msdial_app.workflow import _write_method

        method = self.root / "written.txt"
        _write_method(method, plan["workflow"])
        written = [line.split(":", 1)[1].strip() for line in method.read_text(encoding="utf-8").splitlines()
                   if line.casefold().startswith("automatic rt correction maximum anchors:")]
        key = "automatic_rt_correction_maximum_anchors"
        return plan["answers"].get(key), plan["workflow"][key], *written

    def _plan(self, answers: dict, workset_id: str = "") -> dict:
        plan = build_guided_plan(str(self.root), answers, workset_id)
        self.assertIsNotNone(plan["workflow"], plan["remaining_questions"])
        return plan

    def test_a_new_plan_starts_with_twelve_automatic_anchors_and_names_them(self) -> None:
        number = "automatic_rt_correction_maximum_anchors"
        on = {"execute_automatic_rt_correction": True}
        template = self.root / "method.txt"
        for text, answers, expected in (
            ("", on, (12, 12, "12")),
            ("", {"workflow_overrides": on}, (12, 12, "12")),
            ("", {**on, number: 7}, (7, 7, "7")),
            # The number of the parameter template is kept; one that itself switches the correction on
            # without a number means the Console's 6.
            ("Automatic RT correction maximum anchors: 9\n", on, (9, 9, "9")),
            ("Execute automatic RT correction for alignment: True\n", on, (6, 6, "6")),
            # Off: no number is recorded as a decision, and none is written.
            ("", {}, (None, 12)),
        ):
            with self.subTest(text=text, answers=answers):
                template.write_text(TEMPLATE.read_text(encoding="utf-8-sig") + "\n" + text, encoding="utf-8")
                plan = self._plan(self._answers(template_path=str(template), **answers))
                self.assertEqual(expected, self._maximum_anchors(plan))

    def test_a_saved_workset_repeats_its_maximum_anchors(self) -> None:
        second = {"class_assignment_confirmed": True, "analysis_purpose": "second batch",
                  "output_root": str(self.root / "second")}
        on = self._answers(execute_automatic_rt_correction=True)
        # As a workset of an earlier version has it: the correction on, and no number.
        silent = self._save("silent rt anchors reuse test", on)
        repeated = self._plan(second, silent["id"])
        self.assertEqual((6, 6, "6"), self._maximum_anchors(repeated))
        self.assertEqual({}, repeated["workset_suggestion"]["changed_from_source"])
        self.assertFalse(repeated["workset_suggestion"]["worth_saving"])
        # Switched on by the new analysis itself, not by the workset.
        off = self._save("rt correction off reuse test", self._answers())
        self.assertEqual((12, 12, "12"), self._maximum_anchors(
            self._plan({**second, "execute_automatic_rt_correction": True}, off["id"])))
        # Saved from a plan of this version, the number travels with it.
        suggested = self._plan(on)["workset_suggestion"]["reusable_answers"]
        self.assertEqual(12, suggested["automatic_rt_correction_maximum_anchors"])

    def test_a_default_template_that_leaves_the_correction_off_does_not_change_a_saved_workset(self) -> None:
        # A new MS-DIAL writes its start value, 12, beside a correction it leaves off.
        second = {"class_assignment_confirmed": True, "analysis_purpose": "second batch",
                  "output_root": str(self.root / "second")}
        on = self._answers(execute_automatic_rt_correction=True)
        template = self.root / "default.txt"
        named = self._save("rt anchors with a template reuse test", {**on, "template_path": str(template)})
        del on["template_path"]
        silent = self._save("rt anchors without a template reuse test", on)
        with patch("msdial_app.agent_workflow.load_user_settings", return_value={"template_path": str(template)}):
            for switch, expected in (("False", 6), ("True", 12)):
                with self.subTest(switch=switch):
                    template.write_text(
                        TEMPLATE.read_text(encoding="utf-8-sig")
                        + f"\nExecute automatic RT correction for alignment: {switch}\n"
                        + "Automatic RT correction maximum anchors: 12\n", encoding="utf-8")
                    self.assertEqual((expected, expected, str(expected)),
                                     self._maximum_anchors(self._plan(second, silent["id"])))
                    # The number of a template the answers name is theirs.
                    self.assertEqual((12, 12, "12"), self._maximum_anchors(self._plan(second, named["id"])))

    def test_the_backend_saves_and_recovers_a_named_number(self) -> None:
        import threading
        import urllib.request
        from http.server import ThreadingHTTPServer

        from msdial_app import server

        key = "automatic_rt_correction_maximum_anchors"
        on = self._answers(execute_automatic_rt_correction=True)
        # The record of a run of an earlier version: the correction on, and no number.
        (self.root / "guided-answers.json").write_text(json.dumps({"answers": on}), encoding="utf-8")
        self.assertEqual(6, server._read_guided_answers(str(self.root))[key])
        # Its settings have the number it ran with, here a template's that is gone since.
        settings = self.root / "workflow-settings.json"
        settings.write_text(json.dumps({key: 9, "number_of_threads": 1}), encoding="utf-8")
        self.assertEqual({**on, key: 9}, server._read_guided_answers(str(self.root)))
        settings.unlink()
        silent = self._save("listed rt anchors reuse test", on)

        backend = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        threading.Thread(target=backend.serve_forever, daemon=True).start()
        try:
            # A listed workset names the number it means, so a copy of its answers keeps it.
            with urllib.request.urlopen(f"http://127.0.0.1:{backend.server_port}/api/agent/worksets", timeout=30) as response:
                listed = next(item for item in json.load(response)["worksets"] if item["id"] == silent["id"])
            for body, expected in (({"answers": on}, 12), ({"run_directory": str(self.root)}, 6),
                                   ({"answers": listed["answers"]}, 6)):
                with self.subTest(expected=expected):
                    request = urllib.request.Request(
                        f"http://127.0.0.1:{backend.server_port}/api/agent/worksets/save",
                        json.dumps({"name": "named rt anchors reuse test", **body}).encode("utf-8"),
                        {"Content-Type": "application/json"},
                    )
                    with urllib.request.urlopen(request, timeout=30) as response:
                        saved = json.load(response)["workset"]
                    self.saved.append(Path(saved["file"]))
                    self.assertEqual(expected, saved["answers"][key])
        finally:
            backend.shutdown()
            backend.server_close()

    def test_recovering_answers_from_a_run_that_recorded_none_says_so(self) -> None:
        from msdial_app.server import _read_guided_answers

        with self.assertRaises(FileNotFoundError) as raised:
            _read_guided_answers(str(self.root))
        self.assertIn("cannot be recovered", str(raised.exception))


if __name__ == "__main__":
    unittest.main()
