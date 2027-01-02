"""Post-quantum migration, NIST ACVP FIPS 204, RFC 9881, keyring, checkpoint, and adversarial tests."""
import datetime as dt
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agent_receipts import (
    PQ_CHECKPOINT_FORMAT,
    PQ_FORMAT,
    PQ_ROOT_ALGORITHM,
    PQSigner,
    PQUnavailable,
    Recorder,
    Signer,
    build_keyring,
    create_checkpoint,
    make_keyring_entry,
    record_hash,
    seal,
    sha256_json,
    verify,
)
from agent_receipts import rekor
from agent_receipts.canon import canonical
from agent_receipts.delegation import evaluate_delegation, issue_mandate, verify_mandate_signature
from agent_receipts.pqc import (
    PQ_ALGORITHM,
    _backend,
    b64url_decode_strict,
    b64url_encode,
    load_pkcs8_seed_der,
)

FIXTURE_PATH = ROOT / "tests" / "fixtures" / "fips204_acvp_vectors.json"

try:
    PQSigner.generate()
    PQ_SUPPORTED = True
except PQUnavailable:
    PQ_SUPPORTED = False


class MissingBackend(unittest.TestCase):
    def test_fail_closed_without_native_backend(self):
        self.assertTrue(issubclass(PQUnavailable, RuntimeError))
        self.assertFalse(issubclass(PQUnavailable, ValueError))
        with patch("agent_receipts.pqc._backend", side_effect=PQUnavailable("missing crypto")):
            with self.assertRaises(PQUnavailable):
                PQSigner.generate()
            with self.assertRaises(PQUnavailable):
                Signer.generate()
            with self.assertRaises(PQUnavailable):
                PQSigner.from_seed(b"x" * 32)


@unittest.skipUnless(PQ_SUPPORTED, "native ML-DSA backend unavailable")
class AcvpAndPkcs8Tests(unittest.TestCase):
    def test_nist_fips204_acvp_keygen_and_sigver_with_context(self):
        data = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
        self.assertEqual(data["revision"], "FIPS204")
        self.assertEqual(data["vsId"], 42)
        for vec in data["keyGen"]:
            alg = vec["parameterSet"]
            signer = PQSigner.from_seed(bytes.fromhex(vec["seed"]), algorithm=alg)
            self.assertEqual(signer.public_hex.upper(), vec["pk"].upper())
        for vec in data["sigVer"]:
            alg = vec["parameterSet"]
            _, pub_cls, invalid, _ = _backend(alg)
            pk = pub_cls.from_public_bytes(bytes.fromhex(vec["pk"]))
            sig = bytes.fromhex(vec["signature"])
            msg = bytes.fromhex(vec["message"])
            ctx = bytes.fromhex(vec.get("context", ""))
            self.assertGreater(len(ctx), 0, f"expected non-empty context for tcId={vec['tcId']}")
            if vec["testPassed"]:
                pk.verify(sig, msg, ctx)
                with self.assertRaises(invalid):
                    pk.verify(sig, msg, b"wrong-context")
            else:
                with self.assertRaises(invalid):
                    pk.verify(sig, msg, ctx)

    def test_rfc9881_seed_only_pkcs8_roundtrip_and_rejections(self):
        for alg in (PQ_ALGORITHM, PQ_ROOT_ALGORITHM):
            signer = PQSigner.generate(algorithm=alg)
            der = signer.export_pkcs8_seed_der()
            self.assertEqual(len(der), 54)
            self.assertEqual(der[20], 0x80)  # [0] IMPLICIT inner seed tag
            loaded = load_pkcs8_seed_der(der)
            self.assertEqual(loaded.algorithm, alg)
            self.assertEqual(loaded.public, signer.public)
            self.assertEqual(loaded.key_id, signer.key_id)
            with self.assertRaises(ValueError):
                load_pkcs8_seed_der(der[:-1])
            with self.assertRaises(ValueError):
                load_pkcs8_seed_der(der + b"\x00" * 100)  # expanded/both rejected
            # Flip OID byte
            bad_oid = bytearray(der)
            bad_oid[18] ^= 0x05
            with self.assertRaises(ValueError):
                load_pkcs8_seed_der(bytes(bad_oid))


@unittest.skipUnless(PQ_SUPPORTED, "native ML-DSA backend unavailable")
class ReceiptTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.path = self.root / "receipt.jsonl"
        self.signer = Signer.generate()
        self.assertIsInstance(self.signer, PQSigner)
        self.assertEqual(self.signer.algorithm, PQ_ALGORITHM)
        self.trust = {"agent": self.signer.trust_key}
        self.anchor = self.create(self.path, self.signer)

    def create(self, path, signer):
        rec = Recorder(path, signer=signer, actor="agent")
        rec.call("lookup", lambda n: {"n": n}, {"n": 42}, replayable=True)
        return rec.close()

    def records(self, path=None):
        return [json.loads(line) for line in (path or self.path).read_text(encoding="utf-8").splitlines()]

    def mutation(self, f):
        records = self.records()
        f(records)
        altered = self.root / "altered.jsonl"
        altered.write_bytes(b"\n".join(canonical(r) for r in records) + b"\n")
        return verify(altered, trusted=self.trust)

    def cli(self, *args):
        return subprocess.run([sys.executable, "-m", "agent_receipts", *args], cwd=ROOT,
                              capture_output=True, text=True)

    def test_roundtrip_compact_format_and_sha256(self):
        rep = verify(self.path, trusted=self.trust, anchor=self.anchor)
        self.assertTrue(rep.ok, str(rep))
        self.assertTrue(rep.post_quantum)
        self.assertFalse(rep.legacy)
        self.assertEqual(len(self.anchor), 64)  # SHA-256
        expected_purposes = ["session_open", "tool_call", "session_close"]
        for r, want_p in zip(self.records(), expected_purposes):
            self.assertEqual(r["format"], PQ_FORMAT)
            self.assertEqual(r["algorithm"], PQ_ALGORITHM)
            self.assertEqual(r["purpose"], want_p)
            self.assertEqual(r["key_id"], self.signer.key_id)
            self.assertTrue(r["key_id"].startswith("ark2_"))
            self.assertNotIn("key", r)
            raw_sig = b64url_decode_strict(r["sig"], expected_bytes=3309)
            self.assertEqual(len(raw_sig), 3309)
            self.assertNotIn("=", r["sig"])
        # record_hash covers sig for agent-receipts/1
        r0 = self.records()[0]
        r0_flip = dict(r0, sig=b64url_encode(b"\x00" * 3309))
        self.assertNotEqual(record_hash(r0), record_hash(r0_flip))

    def test_adversarial_tamper_every_field(self):
        mutations = [
            lambda rs: rs[0].update(actor="evil"),
            lambda rs: rs[1].update(result={"n": 999}),
            lambda rs: rs[1].update(args={"n": 999}),
            lambda rs: rs[2].update(count=99),
            lambda rs: rs[1].update(prev="0" * 64),
            lambda rs: rs[1].update(seq=9),
            lambda rs: rs[1].update(t=rs[1]["t"] + 5),
            lambda rs: rs[1].update(key_id="ark2_" + "0" * 32),
            lambda rs: rs[1].update(purpose="session_close"),
        ]
        for mut in mutations:
            rep = self.mutation(mut)
            self.assertFalse(rep.ok)

        # Single-bit flip in decoded base64url signature
        def flip_bit(rs):
            raw = bytearray(b64url_decode_strict(rs[1]["sig"], expected_bytes=3309))
            raw[10] ^= 0x01
            rs[1]["sig"] = b64url_encode(bytes(raw))

        rep_flip = self.mutation(flip_bit)
        self.assertFalse(rep_flip.ok)
        self.assertIn("bad_signature", rep_flip.codes())
        self.assertIn("chain_broken", rep_flip.codes())

    def test_non_canonical_and_malformed_base64url_sigs(self):
        rs = self.records()
        raw_sig = b64url_decode_strict(rs[1]["sig"], expected_bytes=3309)
        assert len(raw_sig) == 3309  # 3309 % 3 == 0, so canonical b64url has no '=' padding
        with_space = rs[1]["sig"][:100] + " " + rs[1]["sig"][100:]
        for bad_sig in (rs[1]["sig"] + "=", rs[1]["sig"] + "==", with_space, rs[1]["sig"][:-1], "A" * 4412, "not!b64", ""):
            self.assertFalse(self.mutation(lambda recs, s=bad_sig: recs[1].update(sig=s)).ok)
        # Direct strict decoder test for non-canonical trailing bits on non-multiple-of-3 input
        good = b64url_encode(b"\x00\x00")
        self.assertEqual(b64url_decode_strict(good), b"\x00\x00")
        with self.assertRaises(ValueError):
            b64url_decode_strict("AAB")  # sets unused trailing bits

    def test_signature_removal_embedded_key_and_replay_truncation(self):
        self.assertFalse(self.mutation(lambda rs: rs[1].pop("sig")).ok)
        self.assertFalse(self.mutation(lambda rs: rs[1].update(sig=rs[0]["sig"])).ok)
        # Injecting embedded key into PQ record must fail closed
        self.assertFalse(self.mutation(lambda rs: rs[1].update(key=self.signer.public_hex)).ok)
        # Duplicate & reordered records
        self.assertFalse(self.mutation(lambda rs: rs.insert(1, dict(rs[1]))).ok)
        self.assertFalse(self.mutation(lambda rs: rs.__setitem__(slice(1, 3), [rs[2], rs[1]])).ok)
        # Truncations: dropped close, dropped middle, prefix drop
        self.assertFalse(self.mutation(lambda rs: rs.pop()).ok)
        self.assertFalse(self.mutation(lambda rs: rs.pop(1)).ok)
        self.assertFalse(self.mutation(lambda rs: rs.pop(0)).ok)

    def test_partial_writes_empty_and_duplicate_json_keys(self):
        empty = self.root / "empty.jsonl"
        empty.write_text("", encoding="utf-8")
        self.assertFalse(verify(empty, trusted=self.trust).ok)

        raw = self.path.read_text(encoding="utf-8")
        partial = self.root / "partial.jsonl"
        partial.write_text(raw[:-40], encoding="utf-8")
        rep_p = verify(partial, trusted=self.trust)
        self.assertFalse(rep_p.ok)
        self.assertIn("malformed", rep_p.codes())

        garbage = self.root / "garbage.jsonl"
        garbage.write_text(raw + "not-json\n", encoding="utf-8")
        self.assertFalse(verify(garbage, trusted=self.trust).ok)

        # Duplicate JSON key inside record
        dup = self.root / "dup.jsonl"
        lines = raw.splitlines()
        lines[1] = lines[1].replace('"seq":1,', '"seq":1,"seq":1,')
        dup.write_text("\n".join(lines) + "\n", encoding="utf-8")
        rep_d = verify(dup, trusted=self.trust)
        self.assertFalse(rep_d.ok)
        self.assertIn("malformed", rep_d.codes())

    def test_algorithm_confusion_and_mid_chain_key_substitution(self):
        other = PQSigner.generate()
        other_path = self.root / "other.jsonl"
        self.create(other_path, other)
        other_call = self.records(other_path)[1]
        self.assertFalse(self.mutation(lambda rs: rs.__setitem__(1, other_call)).ok)
        for mut in (
            lambda rs: rs[1].update(algorithm="Ed25519"),
            lambda rs: rs[1].update(algorithm="ML-DSA-44"),
            lambda rs: rs[1].update(algorithm=PQ_ROOT_ALGORITHM),
            lambda rs: rs[1].pop("algorithm"),
            lambda rs: rs[1].update(format="agent-receipts/0"),
        ):
            self.assertFalse(self.mutation(mut).ok)

    def test_attacker_key_untrusted_and_default_require_pq(self):
        rogue = PQSigner.generate()
        path = self.root / "rogue.jsonl"
        self.create(path, rogue)
        self.assertFalse(verify(path, trusted=self.trust).ok)
        self.assertFalse(verify(self.path, trusted={"agent": self.signer.public_hex}).ok)
        self.assertFalse(verify(self.path).ok)
        self.assertFalse(verify(self.path, trusted=self.trust, check_signatures=False).ok)

    def test_legacy_compat_and_no_downgrade(self):
        legacy = Signer.generate_legacy_ed25519()
        path = self.root / "legacy.jsonl"
        anchor = self.create(path, legacy)
        trust = {"agent": legacy.trust_key}
        # Default verify() rejects legacy v0
        default_rep = verify(path, trusted=trust, anchor=anchor)
        self.assertFalse(default_rep.ok)
        self.assertIn("legacy_disallowed", default_rep.codes())
        # Explicit opt-in verifies legacy v0
        ok_rep = verify(path, trusted=trust, anchor=anchor, require_pq=False)
        self.assertTrue(ok_rep.ok, str(ok_rep))
        self.assertTrue(ok_rep.legacy)
        self.assertFalse(ok_rep.post_quantum)
        self.assertFalse(verify(path, trusted=self.trust, require_pq=False).ok)
        self.assertRaises(ValueError, seal, {"format": PQ_FORMAT, "type": "open"}, legacy)

    def test_pq_unavailable_not_swallowed_by_mandate_verify(self):
        m = issue_mandate(
            signer=self.signer, mandate_id="m1", issuer="root", subject="agent",
            workflows=["refund"], issued_at="2027-01-01T00:00:00Z",
            not_before="2027-01-01T00:00:00Z", expires_at="2027-01-03T00:00:00Z",
        )
        with patch("agent_receipts.pqc._backend", side_effect=PQUnavailable("unsupported")):
            rep = verify(self.path, trusted=self.trust)
            self.assertFalse(rep.ok)
            self.assertIn("unsupported_crypto", rep.codes())
            with self.assertRaises(PQUnavailable):
                verify_mandate_signature(m, self.signer.trust_key)

    def test_rekor_v1_rejects_pq_receipt_both_upload_and_verify(self):
        with patch("urllib.request.urlopen") as network:
            with self.assertRaisesRegex(ValueError, "legacy Ed25519"):
                rekor.upload(self.path, self.signer)
            network.assert_not_called()
        issues = rekor.verify_anchor(self.path, {"format": rekor.BUNDLE_FORMAT}, log_keys=[], require=True)
        self.assertTrue(any(c == "anchor_mismatch" for c, _ in issues))
        self.assertFalse(verify(self.path, trusted=self.trust, require_anchor=True).ok)

    def test_keyring_rotation_verify_only_and_key_revoked(self):
        old_kid, old_entry = make_keyring_entry(actor="agent", trust_key=self.signer.trust_key, status="verify_only")
        new_signer = PQSigner.generate()
        new_kid, new_entry = make_keyring_entry(actor="agent", trust_key=new_signer.trust_key, status="active")
        ring = build_keyring({old_kid: old_entry, new_kid: new_entry})
        # Historical receipt stays valid under verify_only key
        self.assertTrue(verify(self.path, trusted=ring).ok)
        # New receipt under active key also verifies
        p2 = self.root / "new.jsonl"
        self.create(p2, new_signer)
        self.assertTrue(verify(p2, trusted=ring).ok)
        # Revoked key reports explicit key_revoked
        rev_kid, rev_entry = make_keyring_entry(actor="agent", trust_key=self.signer.trust_key, status="revoked", revoked_at="2027-01-02T00:00:00Z")
        rev_ring = build_keyring({rev_kid: rev_entry, new_kid: new_entry})
        rev_rep = verify(self.path, trusted=rev_ring)
        self.assertFalse(rev_rep.ok)
        self.assertIn("key_revoked", rev_rep.codes())

    def test_independent_pq_checkpoint_and_cli(self):
        witness = PQSigner.generate(algorithm=PQ_ROOT_ALGORITHM)
        cp = create_checkpoint(
            witness_signer=witness,
            session_id=self.records()[0]["session"],
            close_hash=self.anchor,
            record_count=len(self.records()),
        )
        self.assertEqual(cp["format"], PQ_CHECKPOINT_FORMAT)
        self.assertEqual(cp["purpose"], "checkpoint")
        self.assertEqual(cp["algorithm"], PQ_ROOT_ALGORITHM)
        ok_rep = verify(self.path, trusted=self.trust, checkpoint=cp, witness_trust=witness.trust_key, require_anchor=True)
        self.assertTrue(ok_rep.ok, str(ok_rep))
        # Wrong witness rejected
        wrong_w = PQSigner.generate()
        bad_w = verify(self.path, trusted=self.trust, checkpoint=cp, witness_trust=wrong_w.trust_key, require_anchor=True)
        self.assertFalse(bad_w.ok)
        self.assertIn("anchor_untrusted_log", bad_w.codes())
        # Self-signed checkpoint rejected
        self_cp = create_checkpoint(
            witness_signer=self.signer,
            session_id=self.records()[0]["session"],
            close_hash=self.anchor,
            record_count=len(self.records()),
        )
        bad_self = verify(self.path, trusted=self.trust, checkpoint=self_cp, witness_trust=self.signer.trust_key, require_anchor=True)
        self.assertFalse(bad_self.ok)
        self.assertIn("anchor_key_mismatch", bad_self.codes())
        # Truncated receipt vs valid checkpoint rejected
        trunc = self.root / "trunc.jsonl"
        trunc.write_bytes(b"\n".join(canonical(r) for r in self.records()[:-1]) + b"\n")
        bad_tr = verify(trunc, trusted=self.trust, checkpoint=cp, witness_trust=witness.trust_key, require_anchor=True)
        self.assertFalse(bad_tr.ok)
        self.assertIn("anchor_checkpoint_invalid", bad_tr.codes())
        # Tampered checkpoint rejected
        bad_cp = dict(cp, record_count=99)
        self.assertFalse(verify(self.path, trusted=self.trust, checkpoint=bad_cp, witness_trust=witness.trust_key, require_anchor=True).ok)
        # Revoked witness key rejected
        wk, we = make_keyring_entry(actor="witness", trust_key=witness.trust_key, status="revoked")
        bad_rev_w = verify(self.path, trusted=self.trust, checkpoint=cp, witness_trust=build_keyring({wk: we}), require_anchor=True)
        self.assertFalse(bad_rev_w.ok)
        self.assertIn("key_revoked", bad_rev_w.codes())

        # CLI end-to-end: no auto-trust of adjacent files, checkpoint works
        wkey_path = self.root / "witness.key"
        wpub_path = self.root / "witness.pub"
        cp_path = self.root / "cp.json"
        wkey_path.write_text(witness.key_file_text() + "\n", encoding="ascii")
        wpub_path.write_text(witness.trust_key + "\n", encoding="ascii")
        p_cp = self.cli("checkpoint", str(self.path), "--witness-key", str(wkey_path), "--out", str(cp_path))
        self.assertEqual(p_cp.returncode, 0, p_cp.stderr)
        (self.root / "public_key.txt").write_text("agent=" + self.signer.trust_key, encoding="ascii")
        (self.root / "anchor.txt").write_text(self.anchor, encoding="ascii")
        # Adjacent public_key.txt must NOT be auto-trusted
        self.assertEqual(self.cli("verify", str(self.path)).returncode, 1)
        ok_cli = self.cli(
            "verify", str(self.path),
            "--trust", "agent=" + self.signer.trust_key,
            "--checkpoint", str(cp_path),
            "--witness-trust", str(wpub_path),
            "--require-anchor",
        )
        self.assertEqual(ok_cli.returncode, 0, ok_cli.stderr + ok_cli.stdout)

    def test_ml_dsa87_root_delegates_to_ml_dsa65_and_rejects_mixing(self):
        root87 = PQSigner.generate(algorithm=PQ_ROOT_ALGORITHM)
        op65 = PQSigner.generate(algorithm=PQ_ALGORITHM)
        legacy = Signer.generate_legacy_ed25519()
        now = dt.datetime(2027, 1, 2, 0, 0, tzinfo=dt.timezone.utc)
        m_root = issue_mandate(
            signer=root87, mandate_id="r87", issuer="root", subject="ops",
            subject_key=op65.trust_key, workflows=["refund"],
            issued_at="2027-01-01T00:00:00Z", not_before="2027-01-01T00:00:00Z", expires_at="2027-01-03T00:00:00Z",
        )
        m_leaf = issue_mandate(
            signer=op65, mandate_id="l65", issuer="ops", subject="agent",
            workflows=["refund"], parent_mandate_sha256=sha256_json(m_root),
            issued_at="2027-01-01T00:00:00Z", not_before="2027-01-01T00:00:00Z", expires_at="2027-01-03T00:00:00Z",
        )
        res = evaluate_delegation(
            actor="agent", workflow="refund", record_id="r1", expected={},
            mandate=m_leaf, chain=[m_root],
            trusted_issuers={"root": root87.trust_key}, revoked_ids=set(), now=now,
        )
        self.assertEqual(res["decision"], "authorized", res)
        # Algorithm mismatch against pinned root key fails
        bad_alg = evaluate_delegation(
            actor="agent", workflow="refund", record_id="r1", expected={},
            mandate=m_leaf, chain=[m_root],
            trusted_issuers={"root": op65.trust_key}, revoked_ids=set(), now=now,
        )
        self.assertEqual(bad_alg["decision"], "denied")
        # ML-DSA-65 cannot delegate upward to ML-DSA-87
        with self.assertRaises(ValueError):
            issue_mandate(
                signer=op65, mandate_id="bad", issuer="ops", subject="root",
                subject_key=root87.trust_key, workflows=["refund"],
                issued_at="2027-01-01T00:00:00Z", not_before="2027-01-01T00:00:00Z", expires_at="2027-01-03T00:00:00Z",
            )
        # Legacy Ed25519 mandate rejected by default evaluate_delegation(require_pq=True)
        m_legacy = issue_mandate(
            signer=legacy, mandate_id="leg", issuer="root", subject="agent",
            workflows=["refund"], issued_at="2027-01-01T00:00:00Z",
            not_before="2027-01-01T00:00:00Z", expires_at="2027-01-03T00:00:00Z",
        )
        leg_res = evaluate_delegation(
            actor="agent", workflow="refund", record_id="r1", expected={},
            mandate=m_legacy, chain=None, trusted_issuers={"root": legacy.trust_key},
            revoked_ids=set(), now=now,
        )
        self.assertEqual(leg_res["decision"], "denied")
        self.assertIn("legacy_delegation_disallowed", leg_res["reasons"])

    def test_cli_default_keygen_and_permissions(self):
        path = self.root / "key"
        p = self.cli("keygen", str(path))
        self.assertEqual(p.returncode, 0, p.stderr)
        pub = p.stdout.strip()
        self.assertTrue(pub.startswith(PQ_ALGORITHM + ":"))
        if os.name != "nt":
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.cli("pubkey", str(path)).stdout.strip(), pub)
        self.assertEqual(self.cli("keygen", str(path)).returncode, 2)
        rp = self.root / "cli.jsonl"
        anchor = self.create(rp, Signer.from_file(path))
        ok = self.cli("verify", str(rp), "--trust", "agent=" + pub, "--anchor", anchor)
        self.assertEqual(ok.returncode, 0, ok.stderr + ok.stdout)
        self.assertEqual(self.cli("anchor", str(rp), "--key", str(path)).returncode, 2)

        # ML-DSA-87 keygen
        rpath = self.root / "root.key"
        pr = self.cli("keygen", str(rpath), "--algorithm", PQ_ROOT_ALGORITHM)
        self.assertEqual(pr.returncode, 0, pr.stderr)
        self.assertTrue(pr.stdout.strip().startswith(PQ_ROOT_ALGORITHM + ":"))

    def test_holder_rewrite_needs_independent_anchor(self):
        path = self.root / "rewrite.jsonl"
        self.create(path, self.signer)
        self.assertTrue(verify(path, trusted=self.trust).ok)
        self.assertFalse(verify(path, trusted=self.trust, anchor=self.anchor).ok)


if __name__ == "__main__":
    unittest.main()
