"""Only synthetic handoffs, authorization files and extractor records; no raw access."""

import hashlib
import json
import unittest

from test_campaign_authorization import _Records, _handoff
from test_raw_metadata_preflight import _header, _manifest
from msdial_app import campaign_separation as scope, mcp_server, person_separation as policy
from msdial_app import raw_metadata_preflight as headers, repository_reanalysis as rr
from msdial_app.campaign_authorization import CampaignAuthorization, CampaignAuthorizationError


class SeparationTests(_Records, unittest.TestCase):
    def prepare(self, index=0):
        repo, acc, uid = policy.UNITS[index]
        self.uid = uid
        self.handoff = _handoff(uid)
        self.handoff["accession"] = acc
        self.handoff["technical_settings"].update(
            acquisition_mode="Unknown", separation="Unknown", chromatography=policy.IC,
            ion_mode="Both" if index >= 6 else "Negative")
        self.handoff["blocking_reasons"] = ["technical_metadata:separation", "technical_metadata:acquisition_mode"]
        self.unit = dict(repository=repo, accession=acc, unit_id=uid, separation="Unknown",
                         acquisition_mode="Unknown", chromatography=policy.IC, selection_basis="acquisition_unknown")
        self.unit.update(policy.binding(self.unit))
        self.plan = self.root / "plan.json"
        self.authorize()

    def authorize(self, **overrides):
        data = json.dumps({"campaign_id": "declared-pool", "units": [self.unit]}).encode()
        self.plan.write_bytes(data)
        self.auth = self.write(manifest_digest="sha256:" + hashlib.sha256(data).hexdigest(),
                               units=[self.uid], campaign_manifest_path=str(self.plan), **overrides)

    def inspect(self):
        project, _ = mcp_server._repository_inspection(
            "mb_post", self.handoff["accession"], self.handoff, "", "", 0,
            campaign_authorization_path=str(self.auth), raw_retention_policy="delete_after_validated_output")
        return project

    def manifest(self, *records):
        project = self.inspect()
        crossing = CampaignAuthorization.load(self.auth).validate(self.uid, 1)
        current = _manifest(list(records), declared=headers.declared_technical(project))
        current.update(project=project, campaign_authorizations=[crossing])
        rr.preflight_campaign(current, self.auth)
        return current

    def test_each_registered_project_and_header_recheck(self):
        self.assertEqual(rr.PERSON_DECIDED_SEPARATION_CAPABILITY, "campaign_person_decided_separation")
        self.assertEqual(len(set(policy.UNITS)), 8)
        for index in range(8):
            with self.subTest(index=index):
                self.prepare(index)
                records = [_header("a.raw", separation="Unknown")]
                if index >= 6:
                    records.append(_header("b.raw", polarity="Positive", separation="Unknown"))
                current = self.manifest(*records)
                project = current["project"]
                self.assertEqual(project["separation"], "LC-MS")
                self.assertEqual(project["acquisition_mode"], "Unknown")
                self.assertEqual(project["selection_status"], "raw_metadata_required")
                source = project["repository_metadata"]["catalog_handoff"]["technical_settings"]
                self.assertEqual((source["separation"], source["acquisition_mode"]), ("Unknown", "Unknown"))
                self.assertFalse(mcp_server._repository_download_blockers(project, {"confirmed": True}, 2048, 4096, True))
                for result in (headers.decide_disposition(current), rr._decide_recorded_preflight(current)):
                    self.assertEqual(result["disposition"], "split" if index >= 6 else "run", result)
                    self.assertEqual(result["declared"]["separation"], "Unknown")
                    self.assertEqual(result["declared"]["acquisition_mode"], "Unknown")
                    self.assertEqual(result[scope.RESULT]["request"], self.unit[policy.FIELD])
                rr._apply_disposition(current, result, result["assignments"])
                self.assertEqual(current["project"]["separation"], "LC-MS")

    def test_headers_can_still_refuse(self):
        self.prepare()
        for method, separation, levels, reason in (
            ("DDA", "GasChromatography", [1, 2], "separation_out_of_scope:GC-MS"),
            ("DDA", "CapillaryElectrophoresis", [1, 2], "separation_out_of_scope:CE-MS"),
            ("FullScan", "Unknown", [1], "acquisition_out_of_scope:FullScan"),
        ):
            with self.subTest(reason=reason):
                current = self.manifest(_header("a.raw", method, separation=separation, levels=levels))
                result = headers.decide_disposition(current)
                self.assertEqual((result["disposition"], result["reasons"]), ("exclude", [reason]))
                self.assertFalse(result["assignments"])

    def test_acquisition_outcomes_are_identical_to_ordinary_lc(self):
        self.prepare()
        for method, levels in (("DDA", [1, 2]), ("FullScan", [1]), ("Unknown", [1, 2]), ("MS2Unknown", [1, 2])):
            with self.subTest(method=method):
                record = _header("a.raw", method, separation="Unknown", levels=levels)
                baseline = headers.decide_disposition(_manifest([record], declared={"ion_mode": "Negative"}))
                result = headers.decide_disposition(self.manifest(record))
                for key in ("disposition", "reasons", "excluded_inputs", "assignments"):
                    self.assertEqual(result[key], baseline[key])
                if method == "Unknown":
                    self.assertEqual((result["disposition"], result["reasons"]), ("skip", ["acquisition_unresolved"]))

    def test_mixed_separation_or_contradiction_only_in_per_file(self):
        self.prepare()
        for bad, reason in (("GasChromatography", "GC-MS"), ("CapillaryElectrophoresis", "CE-MS")):
            current = self.manifest(_header("good.raw"), _header("bad.raw", separation=bad))
            summary = current["raw_metadata_preflight"]["summary"]
            for source in ("both", "summary", "per_file"):
                summary["observed_separations"] = ["LiquidChromatography"] + ([] if source == "per_file" else [bad])
                summary["per_file"][1]["separation"] = "Unknown" if source == "summary" else bad
                result = headers.decide_disposition(current)
                self.assertEqual(result["disposition"], "exclude")
                self.assertIn("separation_out_of_scope:" + reason, result["reasons"])
                self.assertFalse(result["assignments"])

    def test_no_standalone_override_or_injected_identity(self):
        self.prepare()
        self.handoff[policy.FIELD] = self.unit[policy.FIELD]
        self.assertEqual(mcp_server._project_from_analysis_unit_handoff(self.handoff)[0]["separation"], "Unknown")
        self.uid = "unlisted-ce"
        self.handoff["analysis_unit_id"] = self.unit["unit_id"] = self.uid
        self.unit[policy.FIELD]["unit_id"] = self.uid
        self.authorize()
        for label in ("CE-MS", policy.IC):
            self.handoff["technical_settings"]["chromatography"] = label
            with self.assertRaisesRegex(ValueError, "scope_mismatch"):
                self.inspect()

    def test_approval_and_source_are_both_required(self):
        self.prepare()
        self.plan.write_bytes(self.plan.read_bytes() + b" ")
        with self.assertRaises(CampaignAuthorizationError):
            self.inspect()
        for key in ("question", "author", "answer"):
            self.prepare()
            self.unit[policy.FIELD][key] = "changed"
            self.authorize()
            with self.assertRaisesRegex(ValueError, "request_mismatch"):
                self.inspect()
        for key, value in (("separation", "CE-MS"), ("acquisition_mode", "DDA"), ("chromatography", "other")):
            self.prepare()
            self.handoff["technical_settings"][key] = value
            with self.assertRaisesRegex(ValueError, "scope_mismatch"):
                self.inspect()

    def test_recheck_refuses_changed_binding(self):
        self.prepare()
        current = self.manifest(_header("a.raw", separation="Unknown"))
        self.authorize(approval_id="other")
        with self.assertRaises(CampaignAuthorizationError):
            rr.preflight_campaign(current, self.auth)
        current["campaign_authorizations"][0]["manifest_digest"] = "sha256:" + "0" * 64
        refused = rr._decide_recorded_preflight(current)
        self.assertEqual(refused["reasons"], ["person_separation_decision_refused"])
        self.assertTrue(refused["hold"])

    def test_lease_revalidates_the_same_snapshot_and_approval(self):
        self.prepare()
        current = self.manifest(_header("a.raw", separation="Unknown"))
        crossing = current["campaign_authorizations"][0]
        project = current["project"]
        scope.validate_lease(project, crossing, crossing["raw_retention_policy"])
        with self.assertRaisesRegex(ValueError, "authorization_mismatch"):
            scope.validate_lease(project, None, "keep")
        self.authorize(revoked_at="2026-12-20T13:00:00Z")
        with self.assertRaises((CampaignAuthorizationError, ValueError)):
            scope.validate_lease(project, crossing, crossing["raw_retention_policy"])
        self.prepare()
        self.unit.pop(policy.FIELD)
        self.authorize()
        with self.assertRaisesRegex(ValueError, "request_mismatch"):
            self.inspect()

    def test_part_retains_parent_scope_and_rechecks_headers(self):
        self.prepare(6)
        current = self.manifest(_header("a.raw", separation="Unknown"))
        current["project"]["analysis_unit_id"] = rr._split_part_id(self.uid, "DDA", polarity="Negative")
        current["split_from"] = {"analysis_unit_id": self.uid,
                                 "separation_crossing": current.pop("campaign_authorizations")[0]}
        current["project"].update(acquisition_mode="DDA", ion_mode="Negative")
        current["raw_metadata_preflight"]["declared"] = headers.declared_technical(current["project"])
        rr.preflight_campaign(current, self.auth)
        self.assertEqual(rr._decide_recorded_preflight(current)["disposition"], "run")
        current["split_from"]["analysis_unit_id"] = "other"
        self.assertTrue(rr._decide_recorded_preflight(current)["hold"])
