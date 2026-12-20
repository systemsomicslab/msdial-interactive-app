"""Recorded synthetic answers and in-memory ZIPs; never a live repository or campaign."""

import copy
import json
from pathlib import Path
from unittest.mock import patch

from msdial_app import curated_selection as cs, mcp_server, person_reassignment as contract, repository_reanalysis as rr
from msdial_app.archives import ExtractionLimits
from msdial_app.raw_metadata_preflight import decide_disposition
from msdial_app.repository_analysis_rows import attribution_coverage, ATTRIBUTION_ADMITTED_ANOTHER_UNITS_INPUTS
import test_curated_selection as fixtures
from test_curated_selection import (
    ARCHIVE, ARCHIVE_BYTES, ARCHIVE_URL, MEMBERS, _Client, _Files, _preflight, _triage,
)


class PersonReassignmentLeaseTests(_Files):
    def test_capability_is_reported_by_the_processing_code(self):
        from msdial_app.agent_bridge import summarize_jobs
        self.assertEqual(contract.CAPABILITY, rr.PERSON_MEMBER_REASSIGNMENT_CAPABILITY)
        self.assertIn(contract.CAPABILITY, summarize_jobs({})["capabilities"])

    def setUp(self):
        super().setUp()
        self.unit = "AN-SYN-POS"
        self.handoff, self.handoff_path, sha = self.handoff_file(unit_id=self.unit, ion_mode="Positive")
        # The original row's declared mode also points to the sibling. The decision
        # changes attribution, not this depositor field or a raw header.
        self.handoff["sample_metadata"][5]["attributes"]["Mode"] = "HILIC Negative"
        self.handoff_path.write_bytes(contract.canonical(self.handoff))
        sha = contract.sha256(self.handoff_path.read_bytes())
        self.directory = self.root / "triage"
        self.directory.mkdir()
        question = _triage(sha, [0, 1, 5], unit_id=self.unit, schema="msdial-unit-triage.v2", status="needs_person")
        question["rows"][-1].update(ion_mode="positive", chromatography="RP")
        self.scope = {"code": "name_token_disputed", "row_indices": [2, 5], "member_paths": []}
        question["flags"] = [dict(self.scope)]
        question["needs_person"] = [{**self.scope, "question": "Synthetic: confirm this exact QC reassignment?"}]
        old = self.save("r1", question)
        answer = dict(seq=1, kind="person_answer", decision_id=old, prev_sha256=None,
                      channel="conversation", by="Synthetic test reviewer", question_code="name_token_disputed",
                      answer="SYNTHETIC TEST ONLY: accept the proposed reassignment.")
        ready = copy.deepcopy(question)
        ready.update(status="ready", needs_person=[])
        ready["rows"][-1]["evidence"].append({"source": "person", "field": "answer to name_token_disputed", "value": "Synthetic answer"})
        self.triage = ready
        self.digest = self.save("r2", ready)
        revision = dict(seq=2, kind="revision", prev_sha256=contract.sha256(contract.canonical(answer)),
                        supersedes=old, new_decision_id=self.digest, cause=dict(kind="person_answer", seq=1))
        (self.directory / "review-log.jsonl").write_bytes(contract.canonical(answer) + b"\n" + contract.canonical(revision) + b"\n")
        sibling = _triage(sha, [3, 4, 2], unit_id="AN-SYN-NEG", ion_mode="negative", schema="msdial-unit-triage.v2")
        for row in sibling["excluded_rows"]:
            row["belongs_to_unit"] = self.unit
        self.write("triage/AN-SYN-NEG.json", sibling)
        self.request = contract.resolve_triage_request(ready, self.digest, self.directory)
        self.path = self.directory / (self.unit + ".r2.json")
        limits = patch.object(rr, "LEASE_EXTRACTION_LIMITS", ExtractionLimits(reserve_bytes=0))
        limits.start()
        self.addCleanup(limits.stop)

    def save(self, suffix, value):
        data = contract.canonical(value)
        (self.directory / (self.unit + "." + suffix + ".json")).write_bytes(data)
        return contract.sha256(data)

    def project(self, *, frozen=True, request=None):
        selection = {"triage_sha256": self.digest}
        if frozen:
            selection[contract.REQUEST_FIELD] = self.request if request is None else request
        approval = fixtures.AnApprovedManifestMustCarryTheTriage.approval(self, {"unit_id": self.unit, "curated_selection": selection})
        context = mcp_server._curated_selection_context(str(self.path), self.handoff, str(self.handoff_path),
                                                      campaign_authorization_path=str(approval))
        project, _ = mcp_server._project_from_analysis_unit_handoff(self.handoff, curated_selection=context)
        typed = rr.project_from_dict(project)
        typed.eligible, typed.selection_status, typed.blocking_reasons = True, "eligible", []
        return typed

    def lease(self):
        lease = rr.create_download_lease(self.project(), self.root / "analysis", 10**9,
                                        client=_Client({ARCHIVE_URL: ARCHIVE_BYTES}))
        return rr.read_manifest(lease["manifest_path"])

    def test_exact_member_passes_lease_but_sibling_does_not_claim_it(self):
        manifest = self.lease()
        self.assertEqual("passed", manifest["attribution_coverage"]["status"])
        self.assertEqual(sorted(Path(MEMBERS[i][0]).name for i in [0, 1, 5]),
                         sorted(Path(p).name for p in manifest["input_candidates"]))
        claims = manifest["attribution_coverage"]["person_member_reassignments"]
        self.assertEqual([MEMBERS[5][0]], [c["member_path"] for c in claims])
        self.assertEqual("Synthetic test reviewer", claims[0]["person_answer"]["entry"]["by"])
        sibling = json.loads((self.directory / "AN-SYN-NEG.json").read_text())
        self.assertNotIn(MEMBERS[5][0], [r["member_path"] for r in sibling["rows"]])
        self.assertIn(MEMBERS[5][0], [r["member_path"] for r in sibling["excluded_rows"]])

    def test_no_frozen_decision_or_a_tampered_one_cannot_gain_the_exception(self):
        for options in [dict(frozen=False), dict(request={**self.request, "unit_id": "another"})]:
            with self.subTest(options=options):
                with self.assertRaises(cs.CuratedSelectionError) as caught:
                    self.project(**options)
                self.assertEqual(cs.CURATED_SELECTION_NOT_APPROVED, caught.exception.code)

    def test_missing_request_restores_original_attribution_refusal(self):
        manifest = self.lease()
        del manifest["project"]["repository_metadata"]["curated_selection"][contract.REQUEST_FIELD]
        coverage = attribution_coverage(manifest)
        self.assertEqual(("refused", ATTRIBUTION_ADMITTED_ANOTHER_UNITS_INPUTS), (coverage["status"], coverage["reason"]))

    def test_an_unreviewed_other_input_remains_refused(self):
        manifest = self.lease()
        project = manifest["project"]
        extra = str(Path(manifest["input_directory"]) / "RPLC_NEGATIVE" / "unreviewed_neg.mzML")
        project["sample_metadata"].append({"sample_id": "unreviewed_neg", "raw_file": "unreviewed_neg.mzML",
                                           "values": {"Mode": "HILIC Negative"}})
        project["analysis_inputs"].append({"path": "RPLC_NEGATIVE/unreviewed_neg.mzML", "archive": ARCHIVE,
                                           "sample_id": "unreviewed_neg", "kind": "file"})
        manifest["input_candidates"].append(extra)
        coverage = attribution_coverage(manifest)
        self.assertEqual("refused", coverage["status"])
        self.assertEqual(ATTRIBUTION_ADMITTED_ANOTHER_UNITS_INPUTS, coverage["reason"])
        self.assertEqual(1, len(coverage["person_member_reassignments"]))

    def test_other_members_and_forged_lineage_do_not_borrow_the_answer(self):
        original = self.lease()
        for case in ("member", "row", "archive", "unit", "mode", "column"):
            with self.subTest(case=case):
                manifest = copy.deepcopy(original)
                project = manifest["project"]
                if case == "member":
                    row = next(r for r in manifest["input_lineage"]["rows"] if r.get("triage_row_index") == 5)
                    row["triage_member_path"] = "other/QC_01_C18neg.mzML"
                elif case == "row":
                    manifest["project"]["repository_metadata"]["curated_selection"]["rows_kept"][-1]["sample_id"] = "other"
                elif case == "archive":
                    project["analysis_inputs"][-1]["archive"] = "other.zip"
                elif case == "unit":
                    project["analysis_unit_id"] = "another"
                elif case == "mode":
                    project["ion_mode"] = "Negative"
                else:
                    project["repository_metadata"]["catalog_handoff"]["technical_settings"]["chromatography"] = "HILIC"
                self.assertNotEqual("passed", attribution_coverage(manifest)["status"])

    def test_missing_original_answer_is_not_a_pass_and_headers_still_disagree(self):
        manifest = self.lease()
        bad = decide_disposition(_preflight(manifest, {Path(MEMBERS[5][0]).name: "Negative"}))
        self.assertEqual("disagree", bad["curated_selection_reconciliation"]["verdict"])
        (self.directory / "review-log.jsonl").unlink()
        self.assertEqual("refused", attribution_coverage(manifest)["status"])
