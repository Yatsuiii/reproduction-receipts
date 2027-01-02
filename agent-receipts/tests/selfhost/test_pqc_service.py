import datetime as dt
import json
import tempfile
import unittest
from importlib.util import find_spec
from pathlib import Path
from unittest.mock import patch

from agent_receipts import PQ_ROOT_ALGORITHM, PQSigner, PQUnavailable, Signer, sha256_json
from agent_receipts.delegation import issue_mandate
from agent_receipts.pqc import PQ_ALGORITHM, PQ_OUTCOME_FORMAT, PQ_REVOCATIONS_FORMAT
from agent_receipts.selfhost import Store, create_app, initialize, signature_ok

try:
    PQSigner.generate()
    HAVE_PQ = bool(find_spec("fastapi") and find_spec("httpx"))
except PQUnavailable:
    HAVE_PQ = False
if HAVE_PQ:
    from fastapi.testclient import TestClient


@unittest.skipUnless(HAVE_PQ, "native PQ and HTTP test extras required")
class PQServiceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        initialize(self.home, demo=True)
        self.root = PQSigner.generate(algorithm=PQ_ROOT_ALGORITHM)
        cfg = json.loads((self.home / "config.json").read_text())
        cfg["trusted_issuers"] = {"root": self.root.trust_key}
        cfg["workflows"]["refund"]["require_delegation"] = True
        (self.home / "config.json").write_text(json.dumps(cfg))
        self.now = dt.datetime(2027, 1, 2, 0, 0, tzinfo=dt.timezone.utc)
        self.s = Store(self.home, clock=lambda: self.now)
        self.client = TestClient(create_app(self.home, clock=lambda: self.now))
        self.submit = {"Authorization": "Bearer " + self.s.submit_token}
        self.admin = {"Authorization": "Bearer " + self.s.admin_token}

    def mandate(self, signer=None, issuer="root", subject="agent", ident="m", **kw):
        return issue_mandate(
            signer=signer or self.root, issuer=issuer, subject=subject,
            mandate_id=ident, workflows=["refund"],
            issued_at="2027-01-01T00:00:00Z", not_before="2027-01-01T00:00:00Z",
            expires_at="2027-01-03T00:00:00Z", **kw,
        )

    def req(self, m, chain=None, action="a"):
        return dict(action_id=action, workflow="refund", record_id="refund-001",
                    expected={"amount_cents": 2400}, delegation={"actor": "agent", "mandate": m, "chain": chain or []})

    def test_http_outcome_revocations_cross_purpose_and_persistence(self):
        m = self.mandate()
        r = self.client.post("/api/checks", headers=self.submit, json=self.req(m))
        self.assertEqual(r.status_code, 200, r.text)
        out = r.json()["receipt"]
        self.assertEqual(out["format"], PQ_OUTCOME_FORMAT)
        self.assertEqual(out["purpose"], "outcome")
        self.assertNotIn("key", out)
        self.assertEqual(out["status"], "match")
        self.assertTrue(signature_ok(out, self.s.signer.trust_key, allowed_formats=(PQ_OUTCOME_FORMAT,)))
        # Cross-purpose / cross-format check strictly rejected
        self.assertFalse(signature_ok(out, self.s.signer.trust_key, allowed_formats=(PQ_REVOCATIONS_FORMAT,)))
        self.assertFalse(signature_ok({**out, "purpose": "revocations"}, self.s.signer.trust_key))
        self.assertFalse(signature_ok({**out, "status": "denied"}, self.s.signer.trust_key))
        self.assertFalse(signature_ok(out, self.s.signer.public_hex))
        self.assertEqual(
            Store(self.home, clock=lambda: self.now).run(self.req(self.mandate(), action="b"))["receipt"]["algorithm"],
            PQ_ALGORITHM,
        )
        # Duplicate HTTP action_id replays identically
        dup = self.client.post("/api/checks", headers=self.submit, json=self.req(m))
        self.assertEqual(dup.status_code, 200)
        self.assertTrue(dup.json()["reused"])
        self.assertEqual(dup.json()["receipt"], out)

        snap = self.client.get("/api/revocations", headers=self.admin).json()
        self.assertEqual(snap["format"], PQ_REVOCATIONS_FORMAT)
        self.assertEqual(snap["purpose"], "revocations")
        self.assertNotIn("key", snap)
        self.assertTrue(signature_ok(snap, self.s.signer.trust_key, allowed_formats=(PQ_REVOCATIONS_FORMAT,)))
        self.assertFalse(signature_ok(snap, self.s.signer.trust_key, allowed_formats=(PQ_OUTCOME_FORMAT,)))
        public = self.client.get("/api/public-key", headers=self.admin).json()
        self.assertEqual(public["public_key"], self.s.signer.trust_key)
        self.assertEqual(public["key_id"], self.s.signer.key_id)

        # PQUnavailable must NOT be swallowed by selfhost.signature_ok
        with patch("agent_receipts.pqc._backend", side_effect=PQUnavailable("missing")):
            with self.assertRaises(PQUnavailable):
                signature_ok(out, self.s.signer.trust_key)

    def test_key_rotation_and_revocation_preserve_history_and_flag_compromised(self):
        old_kid = self.s.signer.key_id
        r1 = self.client.post("/api/checks", headers=self.submit, json=self.req(self.mandate(), action="rot-1"))
        self.assertEqual(r1.status_code, 200)
        old_receipt = r1.json()["receipt"]

        rot = self.client.post("/api/keys/rotate", headers=self.admin, json={"reason": "routine"})
        self.assertEqual(rot.status_code, 200, rot.text)
        new_kid = rot.json()["new_key_id"]
        self.assertNotEqual(old_kid, new_kid)

        # Old receipt remains valid under verify_only key in keyring
        ring = self.client.get("/api/keyring", headers=self.admin).json()
        self.assertEqual(ring["keys"][old_kid]["status"], "verify_only")
        self.assertEqual(ring["keys"][new_kid]["status"], "active")
        self.assertTrue(signature_ok(old_receipt, ring, allowed_formats=(PQ_OUTCOME_FORMAT,)))

        # Revoke old key -> verify_evidence reports key_revoked and signature_ok returns False
        rev = self.client.post("/api/keys/revoke", headers=self.admin, json={"key_id": old_kid, "reason": "compromised"})
        self.assertEqual(rev.status_code, 200, rev.text)
        s_reloaded = Store(self.home, clock=lambda: self.now)
        ver = s_reloaded.verify_evidence(old_receipt)
        self.assertFalse(ver["valid"])
        self.assertEqual(ver["code"], "key_revoked")
        self.assertFalse(signature_ok(old_receipt, s_reloaded.keyring, allowed_formats=(PQ_OUTCOME_FORMAT,)))

    def test_duplicate_json_keys_and_downgrade_rejected(self):
        raw_dup = '{"action_id":"x","action_id":"y","workflow":"refund","record_id":"refund-001","expected":{"amount_cents":2400}}'
        resp = self.client.post(
            "/api/checks",
            headers={**self.submit, "Content-Type": "application/json"},
            content=raw_dup.encode("utf-8"),
        )
        self.assertEqual(resp.status_code, 400)

        # Store rejects require_pq_delegation=False on PQ home
        cfg_path = self.home / "config.json"
        cfg = json.loads(cfg_path.read_text())
        cfg["require_pq_delegation"] = False
        cfg_path.write_text(json.dumps(cfg))
        with self.assertRaisesRegex(ValueError, "PQ delegation"):
            Store(self.home)

    def test_legacy_and_rogue_denied_before_source_access(self):
        with patch("agent_receipts.selfhost.read_source", side_effect=AssertionError("destination must not be read")):
            for i, m in enumerate([
                self.mandate(Signer.generate_legacy_ed25519()),
                self.mandate(PQSigner.generate()),
                {**self.mandate(), "algorithm": "Ed25519"},
            ]):
                out = self.s.run(self.req(m, action="deny" + str(i)))["receipt"]
                self.assertEqual(out["status"], "denied")
                self.assertTrue(signature_ok(out, self.s.signer.trust_key))

    def test_max_chain_on_http_with_mldsa87_root(self):
        chain, key, issuer, parent = [], self.root, "root", None
        for i in range(4):
            next_key = PQSigner.generate(algorithm=PQ_ALGORITHM)
            m = self.mandate(
                key, issuer, "mid" + str(i), "m" + str(i),
                subject_key=next_key.trust_key, parent_mandate_sha256=parent,
            )
            chain.append(m)
            key, issuer, parent = next_key, "mid" + str(i), sha256_json(m)
        leaf = self.mandate(key, issuer, "agent", "leaf", parent_mandate_sha256=parent)
        response = self.client.post("/api/checks", headers=self.submit, json=self.req(leaf, chain))
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["receipt"]["authorization"]["decision"], "authorized")
        self.assertEqual(response.json()["receipt"]["status"], "match")

    def test_cross_algorithm_subject_key_rejected(self):
        with self.assertRaises(ValueError):
            self.mandate(subject="mid", subject_key=Signer.generate_legacy_ed25519().trust_key)

    def test_pre_patch_legacy_config_without_require_pq_flag(self):
        with tempfile.TemporaryDirectory() as td:
            h = Path(td)
            initialize(h, demo=True, algorithm="Ed25519")
            cfg = json.loads((h / "config.json").read_text())
            cfg.pop("require_pq_delegation", None)
            (h / "config.json").write_text(json.dumps(cfg))
            s = Store(h, clock=lambda: self.now)
            out = s.run({"action_id": "leg", "workflow": "cancel_subscription", "record_id": "sub-001", "expected": {}})["receipt"]
            self.assertEqual(out["status"], "match")
            self.assertTrue(signature_ok(out, s.signer.trust_key))


if __name__ == "__main__":
    unittest.main()
