import datetime as dt
import json
import tempfile
import unittest
from importlib.util import find_spec
from pathlib import Path
from unittest.mock import patch

from agent_receipts import PQ_ROOT_ALGORITHM, PQSigner, PQUnavailable, Signer, sha256_json
from agent_receipts.delegation import issue_mandate
from agent_receipts.pqc import (
    PQ_ALGORITHM,
    PQ_OUTCOME_FORMAT,
    PQ_REVOCATIONS_FORMAT,
    build_keyring,
    make_keyring_entry,
)
from agent_receipts.selfhost import (
    ActiveKeyRevokedError,
    ServiceError,
    Store,
    create_app,
    initialize,
    signature_ok,
)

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
            self.assertEqual(out["verdict_class"], "MATCH")
            self.assertFalse(out["abstention"])
            self.assertTrue(signature_ok(out, s.signer.trust_key))

    def test_active_key_revoked_fails_closed_503_with_zero_receipts(self):
        active_kid = self.s.signer.key_id
        # Initial receipt signed before revocation succeeds
        r0 = self.client.post("/api/checks", headers=self.submit, json=self.req(self.mandate(), action="before-rev"))
        self.assertEqual(r0.status_code, 200, r0.text)
        before_receipt = r0.json()["receipt"]

        # Revoke active key with default auto_rotate=False -> fail closed until operator rotates
        rev = self.client.post(
            "/api/keys/revoke",
            headers=self.admin,
            json={"key_id": active_kid, "reason": "active_compromise"},
        )
        self.assertEqual(rev.status_code, 200, rev.text)
        self.assertFalse(rev.json()["auto_rotated"])

        # New check MUST return 503 active_key_revoked and persist ZERO receipt
        r_new = self.client.post("/api/checks", headers=self.submit, json=self.req(self.mandate(), action="after-rev"))
        self.assertEqual(r_new.status_code, 503, r_new.text)
        self.assertEqual(r_new.json()["error"], "active_key_revoked")
        with self.assertRaises(ServiceError) as e_hist:
            self.s.history("after-rev")
        self.assertEqual(e_hist.exception.status, 404)
        self.assertEqual(self.s.usage()["used"], 1)

        # Recheck MUST return 503 active_key_revoked and leave prior history intact
        r_rc = self.client.post("/api/rechecks", headers=self.admin, json={"action_id": "before-rev"})
        self.assertEqual(r_rc.status_code, 503, r_rc.text)
        self.assertEqual(r_rc.json()["error"], "active_key_revoked")
        self.assertEqual(len(self.s.history("before-rev")), 1)
        self.assertEqual(self.s.history("before-rev")[0], before_receipt)

        # Revocations snapshot MUST also refuse to sign while active key is revoked
        r_snap = self.client.get("/api/revocations", headers=self.admin)
        self.assertEqual(r_snap.status_code, 503, r_snap.text)
        self.assertEqual(r_snap.json()["error"], "active_key_revoked")

        # Direct Store call raises ActiveKeyRevokedError (RuntimeError)
        with self.assertRaises(ActiveKeyRevokedError) as exc_ctx:
            self.s.revocations_snapshot()
        self.assertEqual(exc_ctx.exception.code, "active_key_revoked")

        # After operator rotates, signing resumes and previously refused action_id works cleanly
        rot = self.client.post("/api/keys/rotate", headers=self.admin, json={"reason": "recovery"})
        self.assertEqual(rot.status_code, 200, rot.text)
        r_retry = self.client.post("/api/checks", headers=self.submit, json=self.req(self.mandate(), action="after-rev"))
        self.assertEqual(r_retry.status_code, 200, r_retry.text)
        self.assertEqual(r_retry.json()["receipt"]["key_id"], rot.json()["new_key_id"])
        self.assertEqual(r_retry.json()["receipt"]["status"], "match")

    def test_revoke_active_key_with_auto_rotate_atomic_and_auth_checks(self):
        old_kid = self.s.signer.key_id
        # Non-admin rejected on rotate and revoke
        self.assertEqual(
            self.client.post("/api/keys/rotate", headers=self.submit, json={}).status_code,
            401,
        )
        self.assertEqual(
            self.client.post("/api/keys/revoke", headers=self.submit, json={"key_id": old_kid}).status_code,
            401,
        )
        # Non-bool auto_rotate rejected
        self.assertEqual(
            self.client.post("/api/keys/revoke", headers=self.admin, json={"key_id": old_kid, "auto_rotate": "yes"}).status_code,
            400,
        )
        # Non-service keyring actor cannot be revoked via service key endpoint
        issuer_signer = PQSigner.generate()
        ikid, ientry = make_keyring_entry(actor="external-issuer", trust_key=issuer_signer.trust_key, status="active")
        ring = json.loads((self.home / "keyring.json").read_text())
        ring["keys"][ikid] = ientry
        (self.home / "keyring.json").write_text(json.dumps(build_keyring(ring["keys"])))
        cross = self.client.post("/api/keys/revoke", headers=self.admin, json={"key_id": ikid})
        self.assertEqual(cross.status_code, 403, cross.text)
        self.assertEqual(cross.json()["error"], "cross_actor_key_mutation")

        # auto_rotate=True atomically revokes old key and activates a fresh key in one call
        rev = self.client.post(
            "/api/keys/revoke",
            headers=self.admin,
            json={"key_id": old_kid, "reason": "compromise_rotate", "auto_rotate": True},
        )
        self.assertEqual(rev.status_code, 200, rev.text)
        body = rev.json()
        self.assertTrue(body["auto_rotated"])
        self.assertNotEqual(body["new_key_id"], old_kid)
        live_ring = self.client.get("/api/keyring", headers=self.admin).json()
        self.assertEqual(live_ring["keys"][old_kid]["status"], "revoked")
        self.assertEqual(live_ring["keys"][body["new_key_id"]]["status"], "active")
        # Non-service issuer entry remained untouched (not demoted to verify_only)
        self.assertEqual(live_ring["keys"][ikid]["status"], "active")

        # Signing immediately works under the newly rotated key
        r_post = self.client.post("/api/checks", headers=self.submit, json=self.req(self.mandate(), action="after-auto-rot"))
        self.assertEqual(r_post.status_code, 200, r_post.text)
        self.assertEqual(r_post.json()["receipt"]["key_id"], body["new_key_id"])

    def test_concurrent_revoke_vs_sign_never_persists_revoked_signature(self):
        import concurrent.futures
        revoked_kid = self.s.signer.key_id
        # Pre-seed an alternate Store instance hitting the exact same home directory
        other_store = Store(self.home, clock=lambda: self.now)

        def sign_one(i):
            try:
                out = self.s.run(self.req(self.mandate(), action=f"race-{i}"))
                return ("signed", out["receipt"]["key_id"], f"race-{i}")
            except ActiveKeyRevokedError:
                return ("refused", None, f"race-{i}")

        with concurrent.futures.ThreadPoolExecutor(max_workers=7) as pool:
            futs = [pool.submit(sign_one, i) for i in range(6)]
            rev_fut = pool.submit(other_store.revoke_key, revoked_kid, "race_revoke")
            rev_res = rev_fut.result()
            outcomes = [f.result() for f in futs]

        self.assertEqual(rev_res["status"], "revoked")
        # Every refused action must have ZERO persisted receipts
        for kind, _kid, act in outcomes:
            if kind == "refused":
                with self.assertRaises(ServiceError):
                    self.s.history(act)
        # After revocation completes, NO new signature can ever succeed under revoked_kid
        with self.assertRaises(ActiveKeyRevokedError):
            self.s.run(self.req(self.mandate(), action="post-race-must-fail"))

    def test_tenant_and_actor_boundary_enforcement(self):
        cfg = json.loads((self.home / "config.json").read_text())
        cfg["tenant_id"] = "tenant-alpha"
        (self.home / "config.json").write_text(json.dumps(cfg))
        client = TestClient(create_app(self.home, clock=lambda: self.now))

        # Wrong tenant rejected on rotate/revoke/checks
        bad_hdr = {**self.admin, "X-Tenant-ID": "tenant-beta"}
        self.assertEqual(client.post("/api/keys/rotate", headers=bad_hdr, json={}).status_code, 403)
        self.assertEqual(
            client.post("/api/keys/revoke", headers=bad_hdr, json={"key_id": self.s.signer.key_id}).status_code,
            403,
        )
        ok_req = self.req(self.mandate(), action="t-act-1")
        ok_req["tenant_id"] = "tenant-alpha"
        r1 = client.post("/api/checks", headers={**self.submit, "X-Tenant-ID": "tenant-alpha"}, json=ok_req)
        self.assertEqual(r1.status_code, 200, r1.text)
        # Cross-actor reuse of the same action_id fails cleanly (403 cross_actor_action_id)
        cross_actor = self.req(self.mandate(subject="other-agent"), action="t-act-1")
        cross_actor["delegation"]["actor"] = "other-agent"
        cross_actor["tenant_id"] = "tenant-alpha"
        r2 = client.post("/api/checks", headers={**self.submit, "X-Tenant-ID": "tenant-alpha"}, json=cross_actor)
        self.assertEqual(r2.status_code, 403, r2.text)
        self.assertEqual(r2.json()["error"], "cross_actor_action_id")

    def test_operational_fault_coverage_and_unknown_abstention(self):
        orders_file = self.home / "orders-ext.json"
        orders_file.write_text(json.dumps({
            "ord-clean": {"status": "cancelled", "amount_cents": 1500, "version": 3, "attempt_count": 1},
            "ord-extra": {"status": "cancelled", "amount_cents": 1500, "cancel_reason": "wrong_item", "version": 3, "attempt_count": 1},
            "ord-null": {"status": "cancelled", "amount_cents": None, "version": 3, "attempt_count": 1},
            "ord-stale": {"status": "cancelled", "amount_cents": 1500, "version": 1, "attempt_count": 1},
            "ord-dup": {"status": "cancelled", "amount_cents": 1500, "version": 3, "attempt_count": 2},
            "ord-partial": {"status": "cancelled", "amount_cents": 999, "version": 3, "attempt_count": 1},
        }))
        cfg = json.loads((self.home / "config.json").read_text())
        cfg["workflows"]["order_strict"] = {
            "source": {"kind": "snapshot", "file": "orders-ext.json"},
            "strict_fields": True,
            "required_fields": ["status", "amount_cents"],
            "version_pointer": "/version",
            "attempt_count_pointer": "/attempt_count",
            "fields": {
                "status": {"pointer": "/status", "equals": "cancelled"},
                "amount_cents": {"pointer": "/amount_cents"},
            },
        }
        (self.home / "config.json").write_text(json.dumps(cfg))
        s = Store(self.home, clock=lambda: self.now)

        # Clean multi-field check matches
        ok = s.run({
            "action_id": "op-ok", "workflow": "order_strict", "record_id": "ord-clean",
            "expected": {"amount_cents": 1500}, "expected_min_version": 2, "idempotency_key": "idem-1",
        })["receipt"]
        self.assertEqual(ok["status"], "match")
        self.assertEqual(ok["verdict_class"], "MATCH")
        self.assertFalse(ok["abstention"])

        # Reusing same idempotency_key on a different action_id returns 409
        with self.assertRaises(ServiceError) as e_idem:
            s.run({
                "action_id": "op-ok-dup", "workflow": "order_strict", "record_id": "ord-clean",
                "expected": {"amount_cents": 1500}, "idempotency_key": "idem-1",
            })
        self.assertEqual(e_idem.exception.status, 409)
        self.assertEqual(e_idem.exception.code, "idempotency_key_conflict")

        # Unconfigured expected sub-field (cancel_reason) MUST abstain UNKNOWN, never false match
        unconf_exp = s.run({
            "action_id": "op-unconf-exp", "workflow": "order_strict", "record_id": "ord-clean",
            "expected": {"amount_cents": 1500, "cancel_reason": "buyer_remorse"},
        })["receipt"]
        self.assertEqual(unconf_exp["status"], "inconclusive")
        self.assertEqual(unconf_exp["verdict_class"], "UNKNOWN")
        self.assertTrue(unconf_exp["abstention"])
        self.assertTrue(any(c.get("reason") == "unconfigured_expected_field" for c in unconf_exp["checks"]))

        # strict_fields catches unconfigured cancel_reason in authoritative readback
        unconf_rec = s.run({
            "action_id": "op-unconf-rec", "workflow": "order_strict", "record_id": "ord-extra",
            "expected": {"amount_cents": 1500},
        })["receipt"]
        self.assertEqual(unconf_rec["verdict_class"], "UNKNOWN")
        self.assertTrue(unconf_rec["abstention"])
        self.assertTrue(any(c.get("reason") == "unconfigured_record_field" for c in unconf_rec["checks"]))

        # Partial readback null field abstains UNKNOWN
        null_rec = s.run({
            "action_id": "op-null", "workflow": "order_strict", "record_id": "ord-null",
            "expected": {"amount_cents": 1500},
        })["receipt"]
        self.assertEqual(null_rec["verdict_class"], "UNKNOWN")
        self.assertTrue(any(c.get("reason") == "partial_readback_null_field" for c in null_rec["checks"]))

        # Version regression (version 1 < expected_min_version 2) reports hard mismatch
        stale_rec = s.run({
            "action_id": "op-stale", "workflow": "order_strict", "record_id": "ord-stale",
            "expected": {"amount_cents": 1500}, "expected_min_version": 2,
        })["receipt"]
        self.assertEqual(stale_rec["status"], "mismatch")
        self.assertEqual(stale_rec["verdict_class"], "MISMATCH")
        self.assertTrue(any(c.get("reason") == "version_regression" for c in stale_rec["checks"]))

        # Duplicate non-idempotent side effect (attempt_count 2 != 1) reports mismatch
        dup_rec = s.run({
            "action_id": "op-dup", "workflow": "order_strict", "record_id": "ord-dup",
            "expected": {"amount_cents": 1500},
        })["receipt"]
        self.assertEqual(dup_rec["status"], "mismatch")
        self.assertEqual(dup_rec["verdict_class"], "MISMATCH")
        self.assertTrue(any(c.get("reason") == "duplicate_side_effect_detected" for c in dup_rec["checks"]))

        # Partial side effect on linked field (status matches, amount_cents differs) reports mismatch
        part_rec = s.run({
            "action_id": "op-partial", "workflow": "order_strict", "record_id": "ord-partial",
            "expected": {"amount_cents": 1500},
        })["receipt"]
        self.assertEqual(part_rec["status"], "mismatch")
        self.assertEqual(part_rec["verdict_class"], "MISMATCH")

    def test_v3_operational_guards_durability_causal_and_http_errors(self):
        import urllib.error
        from io import BytesIO

        # 1. PRAGMA synchronous == FULL (2)
        with self.s.connect() as db:
            sync_mode = db.execute("PRAGMA synchronous").fetchone()[0]
        self.assertEqual(sync_mode, 2)

        # 2. Setup workflow with args_pointer, artifacts_pointer, field_types
        good_sha = "a" * 64
        bad_sha = "b" * 64
        data_file = self.home / "v3-ops.json"
        data_file.write_text(json.dumps({
            "rec-ok": {
                "status": "done",
                "count": 2,
                "args": {"tier": "pro", "qty": 1},
                "artifacts": {"report.pdf": good_sha},
            },
            "rec-badtype": {
                "status": "done",
                "count": "2",
                "args": {"tier": "pro", "qty": 1},
                "artifacts": {"report.pdf": good_sha},
            },
            "rec-badart": {
                "status": "done",
                "count": 2,
                "args": {"tier": "pro", "qty": 1},
                "artifacts": {"report.pdf": bad_sha},
            },
        }))
        cfg = json.loads((self.home / "config.json").read_text())
        cfg["workflows"]["v3_wf"] = {
            "source": {"kind": "snapshot", "file": "v3-ops.json"},
            "args_pointer": "/args",
            "artifacts_pointer": "/artifacts",
            "field_types": {"status": "non_empty", "count": "int"},
            "fields": {
                "status": {"pointer": "/status", "equals": "done"},
                "count": {"pointer": "/count"},
            },
        }
        (self.home / "config.json").write_text(json.dumps(cfg))
        s = Store(self.home, clock=lambda: self.now)

        # Clean v3 action with call_id + seq=1
        r_ok = s.run({
            "action_id": "v3-1", "workflow": "v3_wf", "record_id": "rec-ok",
            "expected": {"count": 2},
            "claimed_args": {"tier": "pro", "qty": 1},
            "expected_artifacts": {"report.pdf": good_sha},
            "call_id": "cid-1", "expected_seq": 1,
        })["receipt"]
        self.assertEqual(r_ok["status"], "match")

        # Args divergence caught
        r_args = s.run({
            "action_id": "v3-args", "workflow": "v3_wf", "record_id": "rec-ok",
            "expected": {"count": 2},
            "claimed_args": {"tier": "enterprise", "qty": 1},
        })["receipt"]
        self.assertEqual(r_args["status"], "mismatch")
        self.assertTrue(any(c.get("reason") == "args_divergence" for c in r_args["checks"]))

        # Artifact digest mismatch & missing artifact caught
        r_art = s.run({
            "action_id": "v3-art", "workflow": "v3_wf", "record_id": "rec-badart",
            "expected": {"count": 2},
            "expected_artifacts": {"report.pdf": good_sha, "missing.csv": None},
        })["receipt"]
        self.assertEqual(r_art["status"], "mismatch")
        reasons = {c.get("reason") for c in r_art["checks"]}
        self.assertIn("artifact_digest_mismatch", reasons)
        self.assertIn("artifact_missing", reasons)

        # field_types catches stringified int
        r_ft = s.run({
            "action_id": "v3-ft", "workflow": "v3_wf", "record_id": "rec-badtype",
            "expected": {"count": "2"},
        })["receipt"]
        self.assertEqual(r_ft["status"], "mismatch")
        self.assertTrue(any(c.get("reason") == "schema_type_mismatch" for c in r_ft["checks"]))

        # Malformed invalid_tool_calls rejected with HTTP 400 invalid_tool_call
        client = TestClient(create_app(self.home, clock=lambda: self.now))
        bad_tc = client.post(
            "/api/checks",
            headers=self.submit,
            json={"action_id": "bad-tc", "workflow": "v3_wf", "record_id": "rec-ok", "expected": {"count": 2}, "invalid_tool_calls": ["oops"]},
        )
        self.assertEqual(bad_tc.status_code, 400)
        self.assertEqual(bad_tc.json()["error"], "invalid_tool_call")

        # Duplicate call_id, missing parent, and sequence regression rejected
        with self.assertRaises(ServiceError) as e_dup:
            s.run({"action_id": "v3-dup-cid", "workflow": "v3_wf", "record_id": "rec-ok", "expected": {"count": 2}, "call_id": "cid-1"})
        self.assertEqual(e_dup.exception.code, "duplicate_call_id")

        with self.assertRaises(ServiceError) as e_mp:
            s.run({"action_id": "v3-mp", "workflow": "v3_wf", "record_id": "rec-ok", "expected": {"count": 2}, "causal_parent_id": "no-such-parent"})
        self.assertEqual(e_mp.exception.code, "causal_parent_missing")

        with self.assertRaises(ServiceError) as e_seq:
            s.run({"action_id": "v3-seq", "workflow": "v3_wf", "record_id": "rec-ok", "expected": {"count": 2}, "causal_parent_id": "v3-1", "expected_seq": 1})
        self.assertEqual(e_seq.exception.code, "sequence_regression")

        # Upstream HTTP 429, 502/503/504, 401/403 preserved as honest UNKNOWN without downgrade
        for http_code, expected_reason in [(429, "upstream_rate_limited"), (503, "upstream_transient_5xx"), (403, "source_auth_error")]:
            err = urllib.error.HTTPError("https://example.test/r", http_code, "err", {}, BytesIO(b""))
            with patch("agent_receipts.selfhost.read_source", side_effect=err):
                r_err = s.run({"action_id": f"v3-http-{http_code}", "workflow": "v3_wf", "record_id": "rec-ok", "expected": {"count": 2}})["receipt"]
            self.assertEqual(r_err["status"], "inconclusive")
            self.assertEqual(r_err["verdict_class"], "UNKNOWN")
            self.assertEqual(r_err["checks"][0]["reason"], expected_reason)
            self.assertEqual(r_err["checks"][0]["http_status"], http_code)

    def test_evaluate_retry_policy_hard_veto_dominates(self):
        from agent_receipts.delegation import evaluate_retry_policy

        vetoed = evaluate_retry_policy(
            [
                {"retry": True, "reason": "transient_timeout"},
                {"retry": False, "hard_veto": True, "reason": "non_idempotent_charge_committed"},
            ],
            fallback_retry=True,
            mode="any",
        )
        self.assertFalse(vetoed["allow_retry"])
        self.assertTrue(vetoed["hard_veto"])
        self.assertEqual(vetoed["code"], "RETRY_HARD_VETO")
        self.assertIn("non_idempotent_charge_committed", vetoed["reasons"])

        allowed = evaluate_retry_policy(
            [{"retry": True, "reason": "rate_limit"}, {"retry": False, "reason": "other"}],
            fallback_retry=False,
            mode="any",
        )
        self.assertTrue(allowed["allow_retry"])
        self.assertFalse(allowed["hard_veto"])
        self.assertEqual(allowed["code"], "RETRY_ALLOWED")

        denied_all = evaluate_retry_policy(
            [{"retry": True}, {"retry": False}],
            fallback_retry=True,
            mode="all",
        )
        self.assertFalse(denied_all["allow_retry"])
        self.assertEqual(denied_all["code"], "RETRY_DENIED")

    def test_mandate_constraints_fail_fast_and_invalid_source_config(self):
        from agent_receipts.delegation import issue_mandate
        from agent_receipts.selfhost import compare

        now = self.now
        # Unknown constraint keys like 'max' or 'prefix' MUST raise ValueError before signing
        for bad_c in [
            {"max": {"amount": 500}},
            {"prefix": {"path": "/a"}},
            {"max_values": {"amount": float("nan")}},
            {"allowed_values": {"tier": []}},
            {"record_id_prefix": ""},
        ]:
            with self.assertRaises(ValueError):
                issue_mandate(
                    signer=self.s.signer,
                    mandate_id="m-bad",
                    issuer="root@example.com",
                    subject="agent-01",
                    workflows=["order_ok"],
                    issued_at=(now - dt.timedelta(minutes=1)).isoformat(),
                    not_before=(now - dt.timedelta(minutes=1)).isoformat(),
                    expires_at=(now + dt.timedelta(minutes=5)).isoformat(),
                    constraints=bad_c,
                )

        # Valid constraints pass cleanly
        good_m = issue_mandate(
            signer=self.s.signer,
            mandate_id="m-good",
            issuer="root@example.com",
            subject="agent-01",
            workflows=["order_ok"],
            issued_at=(now - dt.timedelta(minutes=1)).isoformat(),
            not_before=(now - dt.timedelta(minutes=1)).isoformat(),
            expires_at=(now + dt.timedelta(minutes=5)).isoformat(),
            constraints={"max_values": {"amount": 500}, "record_id_prefix": "ord-"},
        )
        self.assertEqual(good_m["constraints"]["record_id_prefix"], "ord-")

        # Unknown source kind returns inconclusive / invalid_source_config (distinct from source_unavailable)
        st, det = compare(self.home, {"source": {"kind": "json_snapshot", "file": "x.json"}, "fields": {}}, "r1", {})
        self.assertEqual(st, "inconclusive")
        self.assertEqual(det[0]["reason"], "invalid_source_config")

        st2, det2 = compare(self.home, {"source": {"kind": "snapshot"}, "fields": {}}, "r1", {})
        self.assertEqual(st2, "inconclusive")
        self.assertEqual(det2[0]["reason"], "invalid_source_config")

        # Real snapshot with bool field_types rejects stringified "true" and accepts True
        snap = self.home / "bool-snap.json"
        snap.write_text(json.dumps({"b-str": {"approved": "true"}, "b-ok": {"approved": True}}))
        wf = {
            "source": {"kind": "snapshot", "file": "bool-snap.json"},
            "fields": {"approved": {"pointer": "/approved"}},
            "field_types": {"approved": "bool"},
        }
        st_bad, det_bad = compare(self.home, wf, "b-str", {"approved": True})
        self.assertEqual(st_bad, "mismatch")
        self.assertTrue(any(d.get("reason") == "schema_type_mismatch" for d in det_bad))
        st_ok, _ = compare(self.home, wf, "b-ok", {"approved": True})
        self.assertEqual(st_ok, "match")


if __name__ == "__main__":
    unittest.main()
