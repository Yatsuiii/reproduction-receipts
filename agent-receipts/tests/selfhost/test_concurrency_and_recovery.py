"""DDIA concurrency, non-blocking HTTP, crash recovery, migration, and startup validation tests."""
import concurrent.futures
import datetime as dt
import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agent_receipts.selfhost import MAX_ATTEMPTS, ServiceError, Store, initialize, signature_ok  # noqa: E402


class SlowFastHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if "/slow" in self.path:
            time.sleep(0.55)
        body = b'{"status":"posted","amount_cents":2400}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class ConcurrencyAndRecoveryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), SlowFastHandler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=2)

    def _make_rest_store(self, path: Path, monthly_limit=20, clock=None, lease_ttl_seconds=30.0):
        initialize(path)
        cfg = {
            "monthly_limit": monthly_limit,
            "require_pq_delegation": True,
            "workflows": {
                "refund": {
                    "source": {"kind": "rest", "url": f"http://127.0.0.1:{self.server.server_port}/{{id}}"},
                    "fields": {"status": {"pointer": "/status", "equals": "posted"}},
                }
            },
        }
        (path / "config.json").write_text(json.dumps(cfg))
        kwargs = {"lease_ttl_seconds": lease_ttl_seconds}
        if clock is not None:
            kwargs["clock"] = clock
        return Store(path, **kwargs)

    def test_fast_request_not_blocked_by_concurrent_slow_http_checks(self):
        """P0 regression test: SQLite write lock must NOT be held across slow network I/O."""
        with tempfile.TemporaryDirectory() as d:
            s = self._make_rest_store(Path(d), monthly_limit=20)
            with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
                slows = [
                    pool.submit(s.run, {"action_id": f"slow-{i}", "workflow": "refund", "record_id": f"slow{i}", "expected": {}})
                    for i in range(4)
                ]
                time.sleep(0.08)
                t0 = time.perf_counter()
                fast = pool.submit(s.run, {"action_id": "fast-1", "workflow": "refund", "record_id": "fast1", "expected": {}})
                fast_res = fast.result()
                fast_dt = time.perf_counter() - t0
                slow_res = [f.result() for f in slows]
            self.assertEqual(fast_res["receipt"]["status"], "match")
            self.assertTrue(all(r["receipt"]["status"] == "match" for r in slow_res))
            self.assertLess(fast_dt, 0.30, f"fast check took {fast_dt:.3f}s; DB lock was held during slow HTTP!")
            self.assertEqual(s.usage()["used"], 5)

    def test_concurrent_slow_http_respects_monthly_limit(self):
        with tempfile.TemporaryDirectory() as d:
            s = self._make_rest_store(Path(d), monthly_limit=3)

            def attempt(i):
                try:
                    out = s.run({"action_id": f"a-{i}", "workflow": "refund", "record_id": f"slow{i}", "expected": {}})
                    return out["receipt"]["status"] == "match"
                except ServiceError as e:
                    self.assertEqual(e.status, 429)
                    return False

            with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
                ok = list(pool.map(attempt, range(8)))
            self.assertEqual(sum(ok), 3)
            self.assertEqual(s.usage()["used"], 3)

    def test_concurrent_rechecks_bounded_by_max_attempts(self):
        with tempfile.TemporaryDirectory() as d:
            s = self._make_rest_store(Path(d), monthly_limit=5)
            s.run({"action_id": "act-1", "workflow": "refund", "record_id": "fast1", "expected": {}})

            def do_recheck(_):
                try:
                    s.run(recheck="act-1")
                    return "ok"
                except ServiceError as e:
                    return e.code

            # Run sequential + concurrent rechecks; never exceed MAX_ATTEMPTS total receipts
            for _ in range(MAX_ATTEMPTS + 2):
                with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
                    list(pool.map(do_recheck, range(4)))
            hist = s.history("act-1")
            self.assertEqual(len(hist), MAX_ATTEMPTS)
            self.assertEqual([r["attempt"] for r in hist], list(range(1, MAX_ATTEMPTS + 1)))

    def test_crash_recovery_reclaim_and_fencing_token(self):
        """Simulate crash between Phase 2 and Phase 3; verify bounded recovery, no double charge, and zombie fencing."""
        with tempfile.TemporaryDirectory() as d:
            now_box = [dt.datetime(2026, 12, 23, 12, 0, 0, tzinfo=dt.timezone.utc)]
            s = self._make_rest_store(Path(d), monthly_limit=1, clock=lambda: now_box[0], lease_ttl_seconds=10.0)
            req = {"action_id": "crash-1", "workflow": "refund", "record_id": "fast1", "expected": {}}
            captured = {}

            def simulate_crash(action_id, lease_token):
                captured["lease_token"] = lease_token
                raise RuntimeError("simulated worker crash before finalize")

            with self.assertRaises(RuntimeError):
                s.run(req, _before_finalize=simulate_crash)

            # Action is reserved (counts once toward quota) and has no receipt yet
            self.assertEqual(s.usage()["used"], 1)
            with self.assertRaises(ServiceError) as e_hist:
                s.history("crash-1")
            self.assertEqual(e_hist.exception.status, 404)

            # Conflict with different fingerprint still rejected while pending
            with self.assertRaises(ServiceError) as e_conf:
                s.run({"action_id": "crash-1", "workflow": "refund", "record_id": "fast2", "expected": {}})
            self.assertEqual(e_conf.exception.status, 409)

            # Advance clock past lease TTL -> retry reclaims cleanly without exceeding monthly_limit=1
            now_box[0] = now_box[0] + dt.timedelta(seconds=15)
            recovered = s.run(req)
            self.assertFalse(recovered["reused"])
            self.assertEqual(recovered["receipt"]["attempt"], 1)
            self.assertEqual(recovered["receipt"]["status"], "match")
            self.assertTrue(signature_ok(recovered["receipt"], s.signer.trust_key))
            self.assertEqual(s.usage()["used"], 1)

            # Zombied worker attempting to finalize with old fencing lease_token is rejected
            with self.assertRaises(ServiceError) as e_fence:
                s._finalize(req, s.workflows["refund"], captured["lease_token"], "mismatch", [], None)
            self.assertEqual(e_fence.exception.code, "reservation_superseded")

            # Subsequent identical call reuses finalized receipt
            reused = s.run(req)
            self.assertTrue(reused["reused"])
            self.assertEqual(reused["receipt"], recovered["receipt"])

    def test_startup_validates_bearer_env_and_rest_template(self):
        """P1 regression test: fail fast in Store.__init__ on missing bearer_env or invalid REST URL."""
        with tempfile.TemporaryDirectory() as d:
            p = Path(d)
            initialize(p)
            cfg = {
                "monthly_limit": 10,
                "workflows": {
                    "refund": {
                        "source": {
                            "kind": "rest",
                            "url": "https://payments.example.test/refunds/{id}",
                            "bearer_env": "MISSING_SECRET_ENV_VAR_XYZ",
                        },
                        "fields": {"status": {"pointer": "/status", "equals": "posted"}},
                    }
                },
            }
            (p / "config.json").write_text(json.dumps(cfg))
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("MISSING_SECRET_ENV_VAR_XYZ", None)
                with self.assertRaisesRegex(ValueError, "MISSING_SECRET_ENV_VAR_XYZ"):
                    Store(p)

            # Plain HTTP on non-loopback fails fast at startup
            cfg["workflows"]["refund"]["source"] = {
                "kind": "rest",
                "url": "http://payments.example.test/refunds/{id}",
            }
            (p / "config.json").write_text(json.dumps(cfg))
            with self.assertRaisesRegex(ValueError, "HTTPS"):
                Store(p)

            # Empty hostname fails fast at startup
            cfg["workflows"]["refund"]["source"] = {
                "kind": "rest",
                "url": "https:///refunds/{id}",
            }
            (p / "config.json").write_text(json.dumps(cfg))
            with self.assertRaisesRegex(ValueError, "invalid REST destination"):
                Store(p)

    def test_crashed_admin_recheck_not_reclaimed_by_submit_check(self):
        """Role-separation regression: POST /api/checks must return committed attempt 1 instead of reclaiming an admin recheck."""
        with tempfile.TemporaryDirectory() as d:
            now_box = [dt.datetime(2026, 12, 23, 12, 0, 0, tzinfo=dt.timezone.utc)]
            s = self._make_rest_store(Path(d), monthly_limit=5, clock=lambda: now_box[0], lease_ttl_seconds=10.0)
            req = {"action_id": "role-sep-1", "workflow": "refund", "record_id": "fast1", "expected": {}}
            first = s.run(req)
            self.assertEqual(first["receipt"]["attempt"], 1)
            self.assertFalse(first["reused"])

            def crash_recheck(action_id, lease_token):
                raise RuntimeError("simulated crash during admin recheck")

            with self.assertRaises(RuntimeError):
                s.run(recheck="role-sep-1", _before_finalize=crash_recheck)

            # While recheck is pending (unexpired lease), idempotent submit returns attempt 1 immediately without 409.
            during = s.run(req)
            self.assertTrue(during["reused"])
            self.assertEqual(during["receipt"]["attempt"], 1)

            # After recheck lease expires, submit path MUST STILL return attempt 1 and NEVER run attempt 2.
            now_box[0] = now_box[0] + dt.timedelta(seconds=15)
            after_exp = s.run(req)
            self.assertTrue(after_exp["reused"])
            self.assertEqual(after_exp["receipt"]["attempt"], 1)
            self.assertEqual(len(s.history("role-sep-1")), 1)

            # Admin recheck cleanly recovers the expired lease and commits attempt 2.
            recovered = s.run(recheck="role-sep-1")
            self.assertFalse(recovered["reused"])
            self.assertEqual(recovered["receipt"]["attempt"], 2)
            self.assertEqual(len(s.history("role-sep-1")), 2)

    def test_preview1_database_migrates_cleanly(self):
        """Verify existing preview-1 SQLite DB without state/lease columns migrates without losing receipts."""
        with tempfile.TemporaryDirectory() as d:
            p = Path(d)
            initialize(p, demo=True)
            # Create a legacy preview-1 schema DB before opening Store
            db_path = p / "receipts.sqlite"
            con = sqlite3.connect(db_path)
            con.executescript("""
                CREATE TABLE actions (
                    action_id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, request TEXT NOT NULL,
                    month TEXT NOT NULL, created TEXT NOT NULL
                );
                CREATE TABLE receipts (
                    action_id TEXT NOT NULL REFERENCES actions(action_id), attempt INTEGER NOT NULL,
                    created TEXT NOT NULL, status TEXT NOT NULL, evidence TEXT NOT NULL,
                    PRIMARY KEY (action_id, attempt)
                );
            """)
            req = {"action_id": "legacy-1", "workflow": "cancel_subscription", "record_id": "sub-001", "expected": {}}
            from agent_receipts import canonical, sha256_json
            con.execute(
                "INSERT INTO actions VALUES (?, ?, ?, ?, ?)",
                ("legacy-1", sha256_json(req), canonical(req).decode(), "2026-12", "2026-12-20T00:00:00+00:00"),
            )
            con.execute(
                "INSERT INTO receipts VALUES (?, ?, ?, ?, ?)",
                ("legacy-1", 1, "2026-12-20T00:00:00+00:00", "match", json.dumps({"attempt": 1, "status": "match"})),
            )
            con.commit()
            con.close()

            s = Store(p)
            reused = s.run(req)
            self.assertTrue(reused["reused"])
            self.assertEqual(reused["receipt"]["attempt"], 1)
            rec = s.run(recheck="legacy-1")
            self.assertEqual(rec["receipt"]["attempt"], 2)
            self.assertEqual(rec["receipt"]["status"], "match")


if __name__ == "__main__":
    unittest.main()
