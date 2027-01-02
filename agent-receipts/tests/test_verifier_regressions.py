"""Targeted regression tests for the known 0.0.1 verifier bugs (JSONL line separators,
non-standard JSON/surrogate crashes, small-order Ed25519 keys, and double-close receipts).
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agent_receipts import Recorder, Signer, ed25519, record_hash, replay, seal, verify  # noqa: E402
from agent_receipts import rekor, selfhost  # noqa: E402
from agent_receipts.delegation import evaluate_delegation, issue_mandate  # noqa: E402
import datetime as dt  # noqa: E402

SMALL_ORDER_HEX = [
    "0100000000000000000000000000000000000000000000000000000000000000",  # order 1
    "ecffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff7f",  # order 2
    "0000000000000000000000000000000000000000000000000000000000000000",  # order 4
    "0000000000000000000000000000000000000000000000000000000000000080",  # order 4
    "c7176a703d4dd84fba3c0b760d10670f2a2053fa2c39ccc64ec7fd7792ac037a",  # order 8
    "c7176a703d4dd84fba3c0b760d10670f2a2053fa2c39ccc64ec7fd7792ac03fa",  # order 8
    "26e8958fc2b227b045c3f489f2ef98f0d5dfac05d3c63339b13802886d53fc05",  # order 8
    "26e8958fc2b227b045c3f489f2ef98f0d5dfac05d3c63339b13802886d53fc85",  # order 8
]


class VerifierBugRegressions(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.root = Path(self.td.name)
        self.signer = Signer.from_seed(b"\x11" * 32)
        self.trusted = {"pilot-agent": self.signer.public_hex}

    def tearDown(self):
        self.td.cleanup()

    def test_unicode_line_separators_in_honest_receipt_verify_and_replay(self):
        path = self.root / "unicode_sep.jsonl"
        sample_text = "line1\u2028line2\u2029line3\u0085line4\u000bline5\u000cline6"

        def fetch(query):
            return {"query": query, "text": sample_text}

        with Recorder(path, signer=self.signer, actor="pilot-agent") as rec:
            rec.call("fetch", fetch, {"query": "a\u2028b\u2029c\u0085d"}, replayable=True)

        rep = verify(path, trusted=self.trusted, require_pq=False)
        self.assertTrue(rep.ok, str(rep))
        self.assertEqual(rep.calls, 1)
        self.assertEqual(rep.codes(), {"ok"})

        rr = replay(path, {"fetch": fetch})
        self.assertEqual(rr.codes(), {"replay_match"})

        # rekor._close must also parse the receipt without splitting mid-record.
        close_rec = rekor._close(path)
        self.assertEqual(close_rec["type"], "close")
        self.assertEqual(close_rec["count"], 1)

    def test_nan_infinity_overflow_and_lone_surrogate_report_malformed_not_crash(self):
        close_stub = json.dumps({
            "type": "close", "format": "agent-receipts/0", "session": "s1", "seq": 1,
            "t": 2.0, "key": self.signer.public_hex, "prev": "0" * 64, "sig": "0" * 128, "count": 0,
        })
        cases = {
            "nan": '{"type":"open","format":"agent-receipts/0","session":"s1","seq":0,"t":NaN,"key":"' + self.signer.public_hex + '","prev":null,"sig":"' + "0" * 128 + '","actor":"pilot-agent","meta":{}}\n' + close_stub + "\n",
            "infinity": '{"type":"open","format":"agent-receipts/0","session":"s1","seq":0,"t":Infinity,"key":"' + self.signer.public_hex + '","prev":null,"sig":"' + "0" * 128 + '","actor":"pilot-agent","meta":{}}\n' + close_stub + "\n",
            "overflow_1e400": '{"type":"open","format":"agent-receipts/0","session":"s1","seq":0,"t":1e400,"key":"' + self.signer.public_hex + '","prev":null,"sig":"' + "0" * 128 + '","actor":"pilot-agent","meta":{}}\n' + close_stub + "\n",
            "lone_surrogate": '{"type":"open","format":"agent-receipts/0","session":"s1","seq":0,"t":1.0,"key":"' + self.signer.public_hex + '","prev":null,"sig":"' + "0" * 128 + '","actor":"\\ud800","meta":{}}\n' + close_stub + "\n",
            "bool_timestamp": '{"type":"open","format":"agent-receipts/0","session":"s1","seq":0,"t":true,"key":"' + self.signer.public_hex + '","prev":null,"sig":"' + "0" * 128 + '","actor":"pilot-agent","meta":{}}\n' + close_stub + "\n",
        }
        for name, raw in cases.items():
            p = self.root / f"{name}.jsonl"
            p.write_text(raw, encoding="utf-8")
            rep = verify(p, trusted=self.trusted, require_pq=False)
            self.assertFalse(rep.ok, name)
            self.assertIn("malformed", rep.codes(), (name, rep.codes()))

        # Invalid UTF-8 bytes must also report malformed rather than crashing.
        bad_utf8 = self.root / "bad_utf8.jsonl"
        bad_utf8.write_bytes(b"\xff\xfe\x00invalid")
        rep = verify(bad_utf8, trusted=self.trusted, require_pq=False)
        self.assertFalse(rep.ok)
        self.assertIn("malformed", rep.codes())

        # Unhashable elements inside sources must report malformed rather than crashing stale_calls.
        p_src = self.root / "bad_sources.jsonl"
        with Recorder(p_src, signer=self.signer, actor="pilot-agent") as rec:
            rec.call("x", lambda: {"ok": 1}, {})
        rows = [json.loads(ln) for ln in p_src.read_text(encoding="utf-8").splitlines()]
        rows[1]["sources"] = [{"nested": "dict"}]
        p_src.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
        rep = verify(p_src, trusted=self.trusted, revoked=["src:1"], require_pq=False)
        self.assertFalse(rep.ok)
        self.assertIn("malformed", rep.codes())

    def test_small_order_ed25519_keys_and_nonces_rejected_in_both_backends(self):
        for h in SMALL_ORDER_HEX:
            pt = bytes.fromhex(h)
            self.assertTrue(ed25519.is_weak_public_key(pt), h)
            forged_sig = pt + bytes(32)
            self.assertFalse(ed25519.verify(pt, b"forged message", forged_sig, pure=True), h)
            self.assertFalse(ed25519.verify(pt, b"forged message", forged_sig, pure=False), h)
            self.assertFalse(ed25519.verify_ph(pt, b"forged message", forged_sig), h)

        # End-to-end receipt verification with small-order identity key in trust list must fail.
        ident_hex = SMALL_ORDER_HEX[0]
        p = self.root / "weak_key.jsonl"
        open_rec = {
            "type": "open", "format": "agent-receipts/0", "session": "s1", "seq": 0,
            "t": 1.0, "key": ident_hex, "prev": None, "actor": "evil", "meta": {},
            "sig": ident_hex + "00" * 32,
        }
        close_rec = {
            "type": "close", "format": "agent-receipts/0", "session": "s1", "seq": 1,
            "t": 2.0, "key": ident_hex, "prev": record_hash(open_rec), "count": 0,
            "sig": ident_hex + "00" * 32,
        }
        p.write_text(json.dumps(open_rec) + "\n" + json.dumps(close_rec) + "\n", encoding="utf-8")
        rep = verify(p, trusted={"evil": ident_hex}, require_pq=False)
        self.assertFalse(rep.ok)
        self.assertIn("bad_signature", rep.codes())

        # selfhost.signature_ok and delegation must also reject weak keys.
        outcome_rec = {
            "format": selfhost.FORMAT, "action_id": "a1", "workflow": "w", "status": "match",
            "key": ident_hex, "sig": ident_hex + "00" * 32,
        }
        self.assertFalse(selfhost.signature_ok(outcome_rec, ident_hex))

        # Store config must reject small-order trusted_issuers at startup.
        home = self.root / "sh_weak"
        selfhost.initialize(home, demo=True, algorithm="Ed25519")
        cfg_path = home / "config.json"
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        cfg["trusted_issuers"] = {"bad-issuer": ident_hex}
        cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
        with self.assertRaises(ValueError):
            selfhost.Store(home)

        # Delegation evaluator directly must reject forged mandate signed with small-order key.
        now = dt.datetime(2026, 12, 23, 12, 0, tzinfo=dt.timezone.utc)
        forged_mandate = {
            "format": "agent-receipts/delegation-v1",
            "mandate_id": "m-weak",
            "issuer": "bad-issuer",
            "subject": "agent-1",
            "workflows": ["refund"],
            "constraints": {},
            "issued_at": "2026-12-23T11:00:00Z",
            "not_before": "2026-12-23T11:00:00Z",
            "expires_at": "2026-12-23T13:00:00Z",
            "key": ident_hex,
            "sig": ident_hex + "00" * 32,
        }
        res = evaluate_delegation(
            actor="agent-1", workflow="refund", record_id="r-1", expected={},
            mandate=forged_mandate, chain=None, trusted_issuers={"bad-issuer": ident_hex},
            revoked_ids=set(), now=now, require_pq=False,
        )
        self.assertEqual(res["decision"], "denied")
        self.assertIn("bad_signature", res["reasons"])

    def test_double_close_and_records_after_close_rejected(self):
        p = self.root / "double_close.jsonl"
        with Recorder(p, signer=self.signer, actor="pilot-agent") as rec:
            rec.call("x", lambda: {"ok": 1}, {})
        rows = [json.loads(ln) for ln in p.read_text(encoding="utf-8").splitlines()]
        c2 = dict(rows[-1])
        c2["seq"] = rows[-1]["seq"] + 1
        c2["prev"] = record_hash(rows[-1])
        c2["t"] = rows[-1]["t"] + 1.0
        seal(c2, self.signer)
        rows.append(c2)
        p.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
        rep = verify(p, trusted=self.trusted, require_pq=False)
        self.assertFalse(rep.ok)
        self.assertIn("sequence", rep.codes())

    def test_whitespace_in_hex_sig_rejected(self):
        p = self.root / "space_sig.jsonl"
        with Recorder(p, signer=self.signer, actor="pilot-agent") as rec:
            rec.call("x", lambda: {"ok": 1}, {})
        rows = [json.loads(ln) for ln in p.read_text(encoding="utf-8").splitlines()]
        rows[1]["sig"] = rows[1]["sig"][:64] + " " + rows[1]["sig"][64:]
        p.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
        rep = verify(p, trusted=self.trusted, require_pq=False)
        self.assertFalse(rep.ok)
        self.assertIn("bad_signature", rep.codes())

    def test_anchor_verification_reports_malformed_on_nan_close_record(self):
        from anchor_injections.fakelog import FakeRekor  # noqa: E402

        p = self.root / "anchored_nan.jsonl"
        with Recorder(p, signer=self.signer, actor="pilot-agent") as rec:
            rec.call("x", lambda: {"ok": 1}, {})
        close_rec = rekor._close(p)
        log = FakeRekor()
        entry = rekor.proposed_entry(close_rec, self.signer)
        bundle = log.bundle(log.add(entry, integrated_time=int(close_rec["t"]) + 5))

        # Sanity: honest anchored receipt passes cleanly.
        ok_rep = verify(p, trusted=self.trusted, anchor_bundle=bundle, log_keys=[log.pub_pem], require_pq=False)
        self.assertTrue(ok_rep.ok, str(ok_rep))

        # Mutate close record timestamp to NaN -> must report malformed + anchor_mismatch without crashing.
        lines = p.read_text(encoding="utf-8").splitlines()
        close_obj = json.loads(lines[-1])
        lines[-1] = lines[-1].replace(f'"t":{close_obj["t"]}', '"t":NaN').replace(f'"t": {close_obj["t"]}', '"t":NaN')
        self.assertIn('"t":NaN', lines[-1])
        p.write_text("\n".join(lines) + "\n", encoding="utf-8")

        rep = verify(p, trusted=self.trusted, anchor_bundle=bundle, log_keys=[log.pub_pem], require_pq=False)
        self.assertFalse(rep.ok)
        self.assertIn("malformed", rep.codes())
        self.assertIn("anchor_mismatch", rep.codes())


if __name__ == "__main__":
    unittest.main()
