"""Synthetic review log and v2 payloads only."""

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from msdial_app import person_reassignment as contract

CODE = "name_token_disputed"


class ReassignmentTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.log = self.root / "review-log.jsonl"
        self.row = dict(row_index=7, archive="bundle.zip", sample_id="pool",
                        member_path="folder/negative.raw", role="QC",
                        ion_mode="Positive", chromatography="RP")
        self.scope = dict(code=CODE, row_indices=[7, 8])

    def save(self, name, payload):
        data = contract.canonical(payload)
        (self.root / (name + ".json")).write_bytes(data)
        return contract.sha256(data)

    def append(self, kind, **fields):
        lines = self.log.read_bytes().splitlines() if self.log.exists() else []
        entry = dict(kind=kind, seq=len(lines) + 1, **fields,
                     prev_sha256=contract.sha256(lines[-1]) if lines else None)
        with self.log.open("ab") as stream:
            stream.write(contract.canonical(entry) + b"\n")

    def build(self, *, proposal=None, answer=None, scope=None, cause_seq=1,
              intervening=False, detached=False, field="answer to name_token_disputed"):
        if self.log.exists():
            self.log.unlink()
        base = dict(schema="msdial-unit-triage.v2", accession="synthetic", unit_id="u",
                    unit_technical=dict(ion_mode="Positive", chromatography="RP", acquisition_mode="DDA"))
        old = self.save("u.r1" if intervening else "u.r2",
                        dict(base, status="needs_person", needs_person=[scope or self.scope],
                                    rows=[{**self.row, **(proposal or {})}]))
        self.answer = dict(decision_id=old, channel="conversation", by="Synthetic",
                           question_code=CODE, answer="Synthetic only")
        self.append("person_answer", **{**self.answer, **(answer or {})})
        if intervening:
            parent = self.save("u.r2", dict(base, rows=[self.row], status="pending"))
            if detached:
                old = self.save("u", dict(base, rows=[self.row]))
            self.append("person_answer", decision_id=old, question_code="unrelated")
            self.append("revision", supersedes=old, new_decision_id=parent,
                        cause=dict(kind="person_answer", seq=2))
            old = parent
        row = dict(self.row, evidence=[dict(source="person", field=field)])
        self.exclusion = dict(self.row, reason="belongs_to_other_unit", belongs_to_unit="u")
        self.save("v", dict(unit_id="v", accession="synthetic", excluded_rows=[self.exclusion]))
        doc = dict(base, flags=[self.scope], rows=[row, dict(self.row, row_index=9, member_path="other.raw")],
                   children=[dict(child_key=str(i), member_paths=[m]) for i, m in
                             enumerate([row["member_path"], "other.raw"])])
        mid = self.save("u.r3", doc)
        self.append("revision", supersedes=old, new_decision_id=mid, cause=dict(kind="person_answer", seq=cause_seq))
        self.append("person_answer", decision_id=mid, question_code="mixed_acquisition")
        self.doc = dict(doc, status="ready")
        self.digest = self.save("u.r4", self.doc)
        self.append("revision", supersedes=mid, new_decision_id=self.digest,
                    cause=dict(kind="person_answer", seq=5 if intervening else 3))

    def resolve(self):
        return contract.resolve_triage_request(self.doc, self.digest, self.root)

    def test_older_question_and_explicit_sibling_drop(self):
        scope = dict(code=CODE, question="Confirm reassignment?", row_indices=[7, 8], member_paths=[])
        for field in ("answer to name_token_disputed", "name_token_disputed"):
            with self.subTest(field=field):
                self.build(intervening=True, scope=scope, field=field)
                self.save("v.r1", dict(unit_id="v", accession="synthetic", rows=[self.row]))
                self.save("v.r4", dict(unit_id="v", accession="synthetic", excluded_rows=[self.exclusion]))
                claim, = contract.validate_request(self.resolve(), self.digest).values()
                self.assertEqual(claim["excluded_by_units"], ["v"])
                self.assertEqual(claim["question_decision_id"], self.answer["decision_id"])
                self.assertEqual(claim["person_answer"]["seq"], 1)
        self.build(intervening=True, detached=True)
        with self.assertRaisesRegex(ValueError, "ancestral revision"):
            self.resolve()
        self.build(intervening=True, field="answer to name_token_disputed extra")
        self.assertIsNone(self.resolve())

    def test_an_answer_cited_by_its_review_log_entry(self):
        for field in (f"{CODE} (review log entry 1)", f"review log entry 1 ({CODE})"):
            with self.subTest(field=field):
                self.build(field=field)
                claim, = contract.validate_request(self.resolve(), self.digest).values()
                self.assertEqual(claim["person_answer"]["seq"], 1)
                # No sibling gives the member away: settled inside its own unit, so no exception is asked for.
                self.save("v", dict(unit_id="v", accession="synthetic"))
                self.assertIsNone(self.resolve())
                self.save("v", dict(unit_id="v", accession="synthetic", rows=[self.row]))
                self.assertIsNone(self.resolve())
                self.save("v", dict(unit_id="v", accession="synthetic", rows=[self.row],
                                    excluded_rows=[self.exclusion]))
                with self.assertRaisesRegex(ValueError, "still keeps"):
                    self.resolve()
        self.build(field=f"{CODE} (review log entry 2)")
        with self.assertRaisesRegex(ValueError, "cited review-log entry"):
            self.resolve()
        self.scope = dict(code=CODE, row_indices=[8])
        self.build(scope=dict(code=CODE, row_indices=[7]), field=f"{CODE} (review log entry 1)")
        with self.assertRaisesRegex(ValueError, "scoped dispute flag"):
            self.resolve()

    def revise_again(self, seq, field="answer to name_token_disputed"):
        old = self.digest
        self.doc = dict(self.doc, note="revised", rows=[dict(self.row, evidence=[dict(source="person", field=f) for f in
                                                               ([field] if isinstance(field, str) else field)]),
                                        self.doc["rows"][1]])
        self.digest = self.save("u.r5", self.doc)
        self.append("revision", supersedes=old, new_decision_id=self.digest, cause=dict(kind="person_answer", seq=seq))

    def test_a_later_answer_on_the_ready_payload_is_never_passed_over(self):
        cite = lambda *numbers: [f"{CODE} (review log entry {n})" for n in numbers]
        self.build()
        again = len(self.log.read_text(encoding="utf-8").splitlines()) + 1
        # The dispute is a flag on a ready payload, not a question, and the person may still answer it there.
        self.append("person_answer", decision_id=self.digest, question_code=CODE, channel="conversation",
                    by="Synthetic", answer="Synthetic second answer")
        with self.assertRaisesRegex(ValueError, "did not cause"):
            self.resolve()
        for field, passes in (("answer to name_token_disputed", True), (cite(again), True), (cite(1, again), True),
                              (cite(1), False), (cite(again, 2), False)):
            with self.subTest(field=field):
                if self.log.exists():
                    self.build()
                    self.append("person_answer", decision_id=self.digest, question_code=CODE, channel="conversation",
                                by="Synthetic", answer="Synthetic second answer")
                self.revise_again(again, field)
                if passes:
                    claim, = contract.validate_request(self.resolve(), self.digest).values()
                    self.assertEqual(claim["person_answer"]["seq"], again)
                else:
                    with self.assertRaisesRegex(ValueError, "cited review-log entry"):
                        self.resolve()
                (self.root / "u.r5.json").unlink()

    def test_prefix_and_scope(self):
        self.build(scope=dict(code=CODE, member_paths=[self.row["member_path"]]))
        request = self.resolve()
        self.append("person_answer", **dict(self.answer, question_code="other"))
        self.assertEqual(request, self.resolve())
        self.assertIsNone(contract.request_for_members(request, ["other.raw"]))
        claim, = contract.validate_request(request, self.digest).values()
        self.assertEqual(claim["excluded_by_units"], ["v"])
        claim["person_answer"]["entry"]["answer"] = "changed"
        with self.assertRaises(ValueError):
            contract.validate_request(request)
        self.append("person_answer", **self.answer)
        with self.assertRaises(ValueError):
            self.resolve()

    def test_refusals(self):
        for case in ([dict(proposal={k: "wrong"}) for k in self.row] +
                     [dict(answer={k: v}) for k, v in dict(by="", channel="agent", answer=" ",
                         decision_id="other-unit", question_code="other").items()] +
                     [dict(scope=dict(code=CODE, row_indices=[8]))]):
            with self.subTest(case=case):
                self.build(**case)
                with self.assertRaises(ValueError):
                    self.resolve()

    def test_tamper_and_blanket(self):
        self.build(cause_seq=3)
        with self.assertRaises(ValueError):
            self.resolve()
        self.scope = dict(code=CODE)
        self.build()
        with self.assertRaisesRegex(ValueError, "scoped dispute flag"):
            self.resolve()
        self.scope = dict(code=CODE, row_indices=[7])
        self.build()
        self.log.write_bytes(self.log.read_bytes().replace(b"Synthetic", b"changed"))
        with self.assertRaises(ValueError):
            self.resolve()
        self.doc["rows"][0]["evidence"] = []
        self.assertIsNone(self.resolve())

    def test_latest_sibling(self):
        self.build()
        sibling = dict(unit_id="v", accession="synthetic")
        for field in ("rows", "added_members"):
            self.save("v", {**sibling, field: [self.row], "excluded_rows": [self.exclusion]})
            with self.assertRaisesRegex(ValueError, "still keeps"):
                self.resolve()
        self.save("v.r1", sibling)
        self.save("v.r1", dict(sibling, excluded_rows=[{**self.exclusion, "belongs_to_unit": "w"}]))
        with self.assertRaisesRegex(ValueError, "another owner"):
            self.resolve()
        # A row no sibling gives away is no reassignment: no exception is asked for, whatever the evidence's wording.
        for override in (dict(archive="other.zip"), dict(member_path="negative.raw"), dict(row_index=8), dict(reason="other")):
            self.save("v.r1", dict(sibling, excluded_rows=[{**self.exclusion, **override}]))
            self.assertIsNone(self.resolve())
        # Nor does it need the payload's own evidence: a polarity-split child's derived payload is not in the folder.
        self.save("v.r1", sibling)
        self.assertIsNone(contract.resolve_triage_request(dict(self.doc, status="derived"), "0" * 64, self.root))
        del self.exclusion["archive"]
        self.save("v.r1", dict(sibling, excluded_rows=[self.exclusion]))
        self.assertTrue(self.resolve())
