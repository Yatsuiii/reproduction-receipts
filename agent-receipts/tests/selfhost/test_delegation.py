"""Pre-execution delegation, policy limits, expiry, revocation, and sub-delegation attenuation tests."""
import copy
import datetime as dt
import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

HAVE_SELFHOST_HTTP = bool(importlib.util.find_spec("fastapi") and importlib.util.find_spec("httpx"))
if HAVE_SELFHOST_HTTP:
    from fastapi.testclient import TestClient  # noqa: E402

from agent_receipts import Signer, sha256_json  # noqa: E402
from agent_receipts.delegation import evaluate_delegation, issue_mandate  # noqa: E402
from agent_receipts.pqc import PQ_REVOCATIONS_FORMAT  # noqa: E402
from agent_receipts.selfhost import Store, create_app, initialize, signature_ok  # noqa: E402


@unittest.skipUnless(HAVE_SELFHOST_HTTP, "fastapi and httpx not installed")
class DelegationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name)
        initialize(self.home, demo=True)
        self.root_signer = Signer.generate()
        self.mid_signer = Signer.generate()
        self.rogue_signer = Signer.generate()
        self.clock_now = dt.datetime(2026, 12, 23, 12, 0, 0, tzinfo=dt.timezone.utc)

        cfg = json.loads((self.home / "config.json").read_text())
        cfg["trusted_issuers"] = {"ops-admin@acme.test": self.root_signer.trust_key}
        cfg["workflows"]["refund"]["require_delegation"] = True
        (self.home / "config.json").write_text(json.dumps(cfg))

        self.store = Store(self.home, clock=lambda: self.clock_now)
        self.client = TestClient(create_app(self.home, clock=lambda: self.clock_now))
        self.submit = {"Authorization": "Bearer " + self.store.submit_token}
        self.admin = {"Authorization": "Bearer " + self.store.admin_token}

    def _mandate(self, **overrides):
        params = {
            "signer": self.root_signer,
            "mandate_id": "m-root-001",
            "issuer": "ops-admin@acme.test",
            "subject": "agent:refund-bot",
            "workflows": ["refund"],
            "issued_at": "2026-12-23T11:00:00Z",
            "not_before": "2026-12-23T11:00:00Z",
            "expires_at": "2026-12-23T18:00:00Z",
            "constraints": {"max_values": {"amount_cents": 5000}, "record_id_prefix": "refund-"},
        }
        params.update(overrides)
        return issue_mandate(**params)

    def _req(self, action_id="a-1", record_id="refund-001", amount_cents=2400, mandate=None, actor="agent:refund-bot", chain=None):
        req = {
            "action_id": action_id,
            "workflow": "refund",
            "record_id": record_id,
            "expected": {"amount_cents": amount_cents},
        }
        if mandate is not None or actor is not None or chain is not None:
            del_env = {}
            if actor is not None:
                del_env["actor"] = actor
            if mandate is not None:
                del_env["mandate"] = mandate
            if chain is not None:
                del_env["chain"] = chain
            req["delegation"] = del_env
        return req

    def test_valid_mandate_reconciles_match_and_still_catches_destination_mismatch(self):
        m = self._mandate()
        # refund-001 is posted/2400 -> authorized + match
        ok = self.store.run(self._req("ok-1", "refund-001", 2400, mandate=m))["receipt"]
        self.assertEqual(ok["status"], "match")
        self.assertEqual(ok["authorization"]["decision"], "authorized")
        self.assertEqual(ok["authorization"]["reasons"], [])
        self.assertTrue(signature_ok(ok, self.store.signer.trust_key))

        # refund-002 is pending/2400 -> authorized does NOT mask destination mismatch
        mm = self.store.run(self._req("mm-1", "refund-002", 2400, mandate=m))["receipt"]
        self.assertEqual(mm["status"], "mismatch")
        self.assertEqual(mm["authorization"]["decision"], "authorized")
        self.assertTrue(signature_ok(mm, self.store.signer.trust_key))

    def test_missing_mandate_denied_with_zero_source_read(self):
        with patch("agent_receipts.selfhost.read_source", side_effect=AssertionError("destination read must not run on denial")):
            rec = self.store.run({
                "action_id": "no-del",
                "workflow": "refund",
                "record_id": "refund-001",
                "expected": {"amount_cents": 2400},
            })["receipt"]
        self.assertEqual(rec["status"], "denied")
        self.assertEqual(rec["authorization"]["decision"], "denied")
        self.assertIn("actor_missing_or_invalid", rec["authorization"]["reasons"])
        self.assertTrue(signature_ok(rec, self.store.signer.trust_key))

    def test_untrusted_issuer_and_tampered_mandate_denied(self):
        bad_issuer = self._mandate(signer=self.rogue_signer, issuer="rogue@evil.test")
        r1 = self.store.run(self._req("bad-iss", mandate=bad_issuer))["receipt"]
        self.assertEqual(r1["status"], "denied")
        self.assertIn("untrusted_issuer", r1["authorization"]["reasons"])

        tampered = copy.deepcopy(self._mandate())
        tampered["constraints"]["max_values"]["amount_cents"] = 999999
        r2 = self.store.run(self._req("tamp", amount_cents=9000, mandate=tampered))["receipt"]
        self.assertEqual(r2["status"], "denied")
        self.assertIn("bad_signature", r2["authorization"]["reasons"])

    def test_subject_workflow_prefix_and_policy_limits(self):
        # Subject mismatch
        r_subj = self.store.run(self._req("s1", actor="agent:other-bot", mandate=self._mandate()))["receipt"]
        self.assertEqual(r_subj["status"], "denied")
        self.assertIn("subject_mismatch", r_subj["authorization"]["reasons"])

        # Workflow not allowed
        r_wf = self.store.run(self._req("s2", mandate=self._mandate(workflows=["order_update"])))["receipt"]
        self.assertEqual(r_wf["status"], "denied")
        self.assertIn("workflow_not_allowed", r_wf["authorization"]["reasons"])

        # Record ID prefix violation
        r_pref = self.store.run(self._req("s3", record_id="other-001", mandate=self._mandate()))["receipt"]
        self.assertEqual(r_pref["status"], "denied")
        self.assertIn("record_scope_violation", r_pref["authorization"]["reasons"])

        # Numeric cap exceeded
        r_lim = self.store.run(self._req("s4", amount_cents=5001, mandate=self._mandate()))["receipt"]
        self.assertEqual(r_lim["status"], "denied")
        self.assertIn("limit_exceeded", r_lim["authorization"]["reasons"])

        # Boolean masquerading as int must be rejected
        r_bool = self.store.run(self._req("s5", amount_cents=True, mandate=self._mandate()))["receipt"]
        self.assertEqual(r_bool["status"], "denied")
        self.assertIn("constraint_field_invalid", r_bool["authorization"]["reasons"])

    def test_not_before_and_expiry_enforced(self):
        m = self._mandate(not_before="2026-12-23T13:00:00Z", expires_at="2026-12-23T14:00:00Z")
        # Before not_before (12:00 < 13:00)
        r_early = self.store.run(self._req("early", mandate=m))["receipt"]
        self.assertEqual(r_early["status"], "denied")
        self.assertIn("mandate_not_active", r_early["authorization"]["reasons"])

        # Inside window (13:30)
        self.clock_now = dt.datetime(2026, 12, 23, 13, 30, 0, tzinfo=dt.timezone.utc)
        r_ok = self.store.run(self._req("active", mandate=m))["receipt"]
        self.assertEqual(r_ok["status"], "match")

        # After expires_at (14:01)
        self.clock_now = dt.datetime(2026, 12, 23, 14, 1, 0, tzinfo=dt.timezone.utc)
        r_exp = self.store.run(self._req("expired", mandate=m))["receipt"]
        self.assertEqual(r_exp["status"], "denied")
        self.assertIn("mandate_expired", r_exp["authorization"]["reasons"])

    def test_revocation_api_denies_checks_and_rechecks_and_signs_snapshot(self):
        m = self._mandate(mandate_id="m-rev-001")
        # Initially authorized via HTTP API
        res1 = self.client.post("/api/checks", headers=self.submit, json=self._req("rev-act-1", mandate=m))
        self.assertEqual(res1.status_code, 200)
        self.assertEqual(res1.json()["receipt"]["status"], "match")

        # Submit token cannot revoke (admin only)
        self.assertEqual(
            self.client.post("/api/revocations", headers=self.submit, json={"mandate_id": "m-rev-001"}).status_code,
            401,
        )

        # Admin revokes mandate
        rv = self.client.post("/api/revocations", headers=self.admin, json={"mandate_id": "m-rev-001", "reason": "key_rotated"})
        self.assertEqual(rv.status_code, 200)
        self.assertFalse(rv.json()["already_revoked"])

        # New check with revoked mandate is denied
        res2 = self.client.post("/api/checks", headers=self.submit, json=self._req("rev-act-2", mandate=m))
        self.assertEqual(res2.status_code, 200)
        r2 = res2.json()["receipt"]
        self.assertEqual(r2["status"], "denied")
        self.assertIn("mandate_revoked", r2["authorization"]["reasons"])

        # Recheck of previously matched action now records attempt 2 as denied
        rc = self.client.post("/api/rechecks", headers=self.admin, json={"action_id": "rev-act-1"})
        self.assertEqual(rc.status_code, 200)
        self.assertEqual(rc.json()["receipt"]["attempt"], 2)
        self.assertEqual(rc.json()["receipt"]["status"], "denied")

        # Signed revocation snapshot and report include denied exceptions
        snap = self.client.get("/api/revocations", headers=self.admin).json()
        self.assertEqual(snap["format"], PQ_REVOCATIONS_FORMAT)
        self.assertEqual(snap["revocations"][0]["mandate_id"], "m-rev-001")
        self.assertTrue(signature_ok(snap, self.store.signer.trust_key))
        snap_path = self.home / "revocations_snapshot.json"
        snap_path.write_text(json.dumps(snap), encoding="utf-8")
        cli_ok = subprocess.run(
            [sys.executable, "-m", "agent_receipts.selfhost", "verify", str(snap_path), "--public-key", str(self.home / "evidence.pub")],
            cwd=ROOT, capture_output=True, text=True,
        )
        self.assertEqual(cli_ok.returncode, 0, cli_ok.stderr)
        self.assertEqual(cli_ok.stdout.strip(), "VALID")
        tampered_snap = copy.deepcopy(snap)
        tampered_snap["revocations"] = []
        snap_path.write_text(json.dumps(tampered_snap), encoding="utf-8")
        cli_bad = subprocess.run(
            [sys.executable, "-m", "agent_receipts.selfhost", "verify", str(snap_path), "--public-key", str(self.home / "evidence.pub")],
            cwd=ROOT, capture_output=True, text=True,
        )
        self.assertEqual(cli_bad.returncode, 1)
        self.assertEqual(cli_bad.stdout.strip(), "INVALID")
        rep = self.client.get("/api/report", headers=self.admin).json()
        self.assertEqual(rep["counts"].get("denied"), 2)
        self.assertEqual(rep["total_exceptions"], 2)

    def test_sub_delegation_attenuation_and_ancestor_revocation(self):
        parent = self._mandate(
            mandate_id="m-parent",
            subject="svc:refund-orchestrator",
            subject_key=self.mid_signer.trust_key,
            workflows=["refund", "order_update"],
            constraints={"max_values": {"amount_cents": 5000}, "record_id_prefix": "refund-"},
        )
        # Valid narrowed child mandate
        child_ok = issue_mandate(
            signer=self.mid_signer,
            mandate_id="m-child-ok",
            issuer="svc:refund-orchestrator",
            subject="agent:refund-bot",
            workflows=["refund"],
            issued_at="2026-12-23T11:30:00Z",
            not_before="2026-12-23T11:30:00Z",
            expires_at="2026-12-23T16:00:00Z",
            constraints={"max_values": {"amount_cents": 3000}, "record_id_prefix": "refund-0"},
            parent_mandate_sha256=sha256_json(parent),
        )
        ok = self.store.run(self._req("ch-ok", amount_cents=2400, mandate=child_ok, chain=[parent]))["receipt"]
        self.assertEqual(ok["status"], "match")
        self.assertEqual(ok["authorization"]["chain_mandate_ids"], ["m-parent", "m-child-ok"])

        # Escalation attempt 1: child raises max_values above parent (8000 > 5000)
        child_wide_cap = issue_mandate(
            signer=self.mid_signer,
            mandate_id="m-child-wide",
            issuer="svc:refund-orchestrator",
            subject="agent:refund-bot",
            workflows=["refund"],
            issued_at="2026-12-23T11:30:00Z",
            not_before="2026-12-23T11:30:00Z",
            expires_at="2026-12-23T16:00:00Z",
            constraints={"max_values": {"amount_cents": 8000}, "record_id_prefix": "refund-"},
            parent_mandate_sha256=sha256_json(parent),
        )
        r_wide = self.store.run(self._req("ch-wide", amount_cents=2400, mandate=child_wide_cap, chain=[parent]))["receipt"]
        self.assertEqual(r_wide["status"], "denied")
        self.assertIn("attenuation_violation", r_wide["authorization"]["reasons"])

        # Escalation attempt 2: child extends expiry past parent (20:00 > 18:00)
        child_late = issue_mandate(
            signer=self.mid_signer,
            mandate_id="m-child-late",
            issuer="svc:refund-orchestrator",
            subject="agent:refund-bot",
            workflows=["refund"],
            issued_at="2026-12-23T11:30:00Z",
            not_before="2026-12-23T11:30:00Z",
            expires_at="2026-12-23T20:00:00Z",
            constraints={"max_values": {"amount_cents": 3000}, "record_id_prefix": "refund-"},
            parent_mandate_sha256=sha256_json(parent),
        )
        r_late = self.store.run(self._req("ch-late", amount_cents=2400, mandate=child_late, chain=[parent]))["receipt"]
        self.assertEqual(r_late["status"], "denied")
        self.assertIn("attenuation_violation", r_late["authorization"]["reasons"])

        # Revoking parent immediately denies valid child
        self.store.revoke_mandate("m-parent", "orchestrator_compromised")
        r_anc = self.store.run(self._req("ch-anc-rev", amount_cents=2400, mandate=child_ok, chain=[parent]))["receipt"]
        self.assertEqual(r_anc["status"], "denied")
        self.assertIn("ancestor_revoked", r_anc["authorization"]["reasons"])

    def test_multi_trusted_issuer_chain_truncation_denied(self):
        carol_signer = Signer.generate()
        trusted = {
            "ops-admin@acme.test": self.root_signer.trust_key,
            "svc:mid": self.mid_signer.trust_key,
        }
        m_parent = self._mandate(
            mandate_id="m-root-trunc",
            subject="svc:mid",
            subject_key=self.mid_signer.trust_key,
        )
        m_mid = issue_mandate(
            signer=self.mid_signer,
            mandate_id="m-mid-trunc",
            issuer="svc:mid",
            subject="svc:carol",
            subject_key=carol_signer.trust_key,
            workflows=["refund"],
            issued_at="2026-12-23T11:15:00Z",
            not_before="2026-12-23T11:15:00Z",
            expires_at="2026-12-23T17:00:00Z",
            constraints={"max_values": {"amount_cents": 4000}, "record_id_prefix": "refund-"},
            parent_mandate_sha256=sha256_json(m_parent),
        )
        m_leaf = issue_mandate(
            signer=carol_signer,
            mandate_id="m-leaf-trunc",
            issuer="svc:carol",
            subject="agent:refund-bot",
            workflows=["refund"],
            issued_at="2026-12-23T11:30:00Z",
            not_before="2026-12-23T11:30:00Z",
            expires_at="2026-12-23T16:00:00Z",
            constraints={"max_values": {"amount_cents": 3000}, "record_id_prefix": "refund-"},
            parent_mandate_sha256=sha256_json(m_mid),
        )
        # Full 3-link chain authorizes before revocation, and denies after parent revocation.
        ok = evaluate_delegation(
            actor="agent:refund-bot", workflow="refund", record_id="refund-001",
            expected={"amount_cents": 2400}, mandate=m_leaf, chain=[m_parent, m_mid],
            trusted_issuers=trusted, revoked_ids=set(), now=self.clock_now,
        )
        self.assertEqual(ok["decision"], "authorized")
        rev = evaluate_delegation(
            actor="agent:refund-bot", workflow="refund", record_id="refund-001",
            expected={"amount_cents": 2400}, mandate=m_leaf, chain=[m_parent, m_mid],
            trusted_issuers=trusted, revoked_ids={"m-root-trunc"}, now=self.clock_now,
        )
        self.assertEqual(rev["decision"], "denied")
        self.assertIn("ancestor_revoked", rev["reasons"])
        # Dropping the revoked root must NEVER bypass revocation even though svc:mid is in trusted_issuers.
        truncated = evaluate_delegation(
            actor="agent:refund-bot", workflow="refund", record_id="refund-001",
            expected={"amount_cents": 2400}, mandate=m_leaf, chain=[m_mid],
            trusted_issuers=trusted, revoked_ids={"m-root-trunc"}, now=self.clock_now,
        )
        self.assertEqual(truncated["decision"], "denied")
        self.assertIn("chain_missing", truncated["reasons"])

    def test_direct_evaluate_delegation_rejects_nan_and_inf(self):
        m = self._mandate(
            constraints={
                "max_values": {"amount_cents": 5000},
                "min_values": {"amount_cents": 100},
                "allowed_values": {"currency": ["USD"]},
                "record_id_prefix": "refund-",
            }
        )
        trusted = {"ops-admin@acme.test": self.root_signer.trust_key}
        for bad_num in (float("nan"), float("inf"), float("-inf")):
            res = evaluate_delegation(
                actor="agent:refund-bot", workflow="refund", record_id="refund-001",
                expected={"amount_cents": bad_num, "currency": "USD"},
                mandate=m, chain=None, trusted_issuers=trusted, revoked_ids=set(), now=self.clock_now,
            )
            self.assertEqual(res["decision"], "denied", bad_num)
            self.assertIn("constraint_field_invalid", res["reasons"], bad_num)
        res_allow = evaluate_delegation(
            actor="agent:refund-bot", workflow="refund", record_id="refund-001",
            expected={"amount_cents": 500, "currency": float("nan")},
            mandate=m, chain=None, trusted_issuers=trusted, revoked_ids=set(), now=self.clock_now,
        )
        self.assertEqual(res_allow["decision"], "denied")
        self.assertIn("constraint_field_invalid", res_allow["reasons"])


if __name__ == "__main__":
    unittest.main()
