import concurrent.futures
import copy
import datetime as dt
import importlib.util
import json
import os
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

HAVE_SELFHOST_HTTP = bool(importlib.util.find_spec("fastapi") and importlib.util.find_spec("httpx"))
if HAVE_SELFHOST_HTTP:
    from fastapi.testclient import TestClient  # noqa: E402

from agent_receipts.selfhost import (  # noqa: E402
    Store, ServiceError, create_app, initialize, signature_ok,
)


@unittest.skipUnless(HAVE_SELFHOST_HTTP, "fastapi and httpx not installed")
class ServiceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name)
        initialize(self.home, demo=True)
        self.store = Store(self.home)
        self.client = TestClient(create_app(self.home))
        self.submit = {"Authorization": "Bearer " + self.store.submit_token}
        self.admin = {"Authorization": "Bearer " + self.store.admin_token}

    def request(self, action="a-1", record="sub-001", workflow="cancel_subscription", expected=None):
        return {"action_id": action, "record_id": record, "workflow": workflow, "expected": expected or {}}

    def check(self, req=None):
        return self.client.post("/api/checks", headers=self.submit, json=req or self.request())

    def config(self, **kwargs):
        file = self.home / "config.json"
        c = json.loads(file.read_text())
        c.update(kwargs)
        file.write_text(json.dumps(c))
        return Store(self.home)

    def test_match_mismatch_inconclusive_and_report(self):
        for action, record, status in [("a", "sub-001", "match"),
                                       ("b", "sub-002", "mismatch"),
                                       ("c", "missing", "inconclusive")]:
            out = self.check(self.request(action, record)).json()["receipt"]
            self.assertEqual(out["status"], status)
            self.assertTrue(signature_ok(out, self.store.signer.trust_key))
        report = self.client.get("/api/report", headers=self.admin).json()
        self.assertEqual(report["counts"], {"match": 1, "mismatch": 1, "inconclusive": 1})
        self.assertEqual(report["total_exceptions"], 2)
        self.assertEqual(len(self.client.get("/api/report?limit=1&offset=1", headers=self.admin).json()["exceptions"]), 1)

    def test_refund_and_order_multiple_workflows(self):
        a = self.check(self.request("refund-a", "refund-001", "refund", {"amount_cents": 2400})).json()
        b = self.check(self.request("refund-b", "refund-002", "refund", {"amount_cents": 2400})).json()
        c = self.check(self.request("ship-a", "order-001", "order_update", {"shipping_postcode": "10002"})).json()
        self.assertEqual([x["receipt"]["status"] for x in (a,b,c)], ["match","mismatch","mismatch"])

    def test_dedupe_conflict_persistence_cap_and_warning(self):
        s = self.config(monthly_limit=2)
        req = self.request()
        a = s.run(req)
        b = Store(self.home).run(req)
        self.assertEqual(a["receipt"], b["receipt"])
        self.assertTrue(b["reused"])
        self.assertEqual(b["usage"]["used"], 1)
        with self.assertRaises(ServiceError) as e:
            s.run(self.request(record="sub-002"))
        self.assertEqual(e.exception.status, 409)
        out = s.run(self.request("a-2", "sub-002"))
        self.assertTrue(out["usage"]["warning"])
        with self.assertRaises(ServiceError) as e:
            s.run(self.request("a-3"))
        self.assertEqual(e.exception.status, 429)
        self.assertTrue(Store(self.home).run(req)["reused"])

    def test_new_calendar_month(self):
        s = self.config(monthly_limit=1)
        s.clock = lambda: dt.datetime(2026,12,31,23,59,tzinfo=dt.timezone.utc)
        s.run(self.request("dec"))
        s.clock = lambda: dt.datetime(2027,1,1,0,0,tzinfo=dt.timezone.utc)
        self.assertEqual(s.run(self.request("jan"))["usage"]["used"],1)
        self.assertTrue(s.run(self.request("dec"))["reused"])
        self.assertEqual(s.usage()["used"],1)

    def test_limit_atomic_concurrency(self):
        s = self.config(monthly_limit=3)
        def attempt(i):
            try:
                s.run(self.request(str(i)))
                return True
            except ServiceError as e:
                self.assertEqual(e.status,429)
                return False
        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(attempt,range(10)))
        self.assertEqual(sum(results),3)
        self.assertEqual(s.usage()["used"],3)

    def test_same_action_concurrent_idempotency(self):
        s = self.config(monthly_limit=1)
        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(lambda _: s.run(self.request("same")), range(10)))
        self.assertEqual(sum(not x["reused"] for x in results),1)
        self.assertEqual(s.usage()["used"],1)

    def test_recheck_retains_original_and_is_bounded(self):
        a = self.store.run(self.request("b","sub-002"))["receipt"]
        source = self.home / "demo-subscriptions.json"
        data = json.loads(source.read_text())
        data["sub-002"]["next_shipment"] = False
        source.write_text(json.dumps(data))
        b = self.store.run(recheck="b")["receipt"]
        self.assertEqual(a["status"],"mismatch")
        self.assertEqual(b["status"],"match")
        self.assertEqual(self.store.history("b")[0],a)
        self.assertEqual(self.store.usage()["used"],1)
        for _ in range(2):
            self.store.run(recheck="b")
        with self.assertRaises(ServiceError) as e:
            self.store.run(recheck="b")
        self.assertEqual(e.exception.status,429)

    def test_auth_and_role_separation(self):
        self.assertEqual(self.client.post("/api/checks",json=self.request()).status_code,401)
        self.assertEqual(self.client.get("/api/report",headers=self.submit).status_code,401)
        self.assertEqual(self.client.post("/api/rechecks",headers=self.submit,json={"action_id":"a"}).status_code,401)
        self.assertEqual(self.client.get("/api/history?action_id=a",headers=self.submit).status_code,401)
        self.assertEqual(self.client.get("/",headers={}).status_code,200)
        self.assertNotIn(self.store.admin_token,self.client.get("/").text)

    def test_oversized_input_wrong_fields_and_record_id(self):
        self.assertEqual(self.client.post("/api/checks",headers=self.submit,content=b"a"*(self.store.max_request_bytes+100)).status_code,413)
        self.assertEqual(self.check(self.request(record="../etc")).status_code,400)
        self.assertEqual(self.check(self.request(expected={"status":"active"})).status_code,400)
        self.assertEqual(self.check(self.request("bad","refund-001","refund",{})).status_code,400)
        self.assertEqual(self.store.usage()["used"],0)

    def test_signed_evidence_tamper_and_wrong_key(self):
        receipt = self.store.run(self.request())["receipt"]
        tampered = copy.deepcopy(receipt)
        tampered["status"]="mismatch"
        self.assertFalse(signature_ok(tampered,self.store.signer.trust_key))
        self.assertFalse(signature_ok(receipt,"0"*64))
        self.assertTrue(signature_ok(receipt,self.store.signer.trust_key))

    def test_snapshot_no_network_and_no_raw_record_in_output(self):
        with patch("urllib.request.build_opener", side_effect=AssertionError("network not expected")):
            out = self.store.run(self.request())
        raw = json.dumps(out["receipt"])
        self.assertNotIn("sub-001", raw)
        self.assertNotIn(self.store.submit_token,raw)
        self.assertNotIn(self.store.admin_token,raw)

    def test_snapshot_missing_field_and_bad_source_inconclusive(self):
        file=self.home/"demo-subscriptions.json"
        file.write_text('{"sub-001":{"status":"cancelled"}}')
        self.assertEqual(self.store.run(self.request())["receipt"]["status"],"inconclusive")
        file.write_text("broken")
        self.assertEqual(self.store.run(self.request("a-2"))["receipt"]["status"],"inconclusive")

    def test_snapshot_path_not_outside_home(self):
        fields=self.store.workflows["cancel_subscription"]["fields"]
        s=self.config(workflows={"cancel_subscription":{"source":{"kind":"snapshot","file":"../secret.json"},"fields":fields}})
        self.assertEqual(s.run(self.request())["receipt"]["status"],"inconclusive")


class FixtureHandler(BaseHTTPRequestHandler):
    paths=[]
    def do_GET(self):
        self.__class__.paths.append((self.path,self.headers.get("Authorization")))
        if self.path=="/refund/redirect":
            self.send_response(302)
            self.send_header("Location","/secret")
            self.end_headers()
        else:
            payload=b'{"record":{"status":"posted","amount_cents":2400}}'
            self.send_response(200)
            self.send_header("Content-Type","application/json")
            self.send_header("Content-Length",str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
    def log_message(self,*args):
        pass


class RestTests(unittest.TestCase):
    def test_real_local_get_and_redirect_refusal(self):
        FixtureHandler.paths=[]
        server=ThreadingHTTPServer(("127.0.0.1",0),FixtureHandler)
        thread=threading.Thread(target=server.serve_forever,daemon=True)
        thread.start()
        try:
            with tempfile.TemporaryDirectory() as d, patch.dict(os.environ,{"TEST_READ_TOKEN":"test-read-only"}):
                path=Path(d)
                initialize(path)
                cfg={"monthly_limit":5,"require_pq_delegation":True,"workflows":{"refund":{
                    "source":{"kind":"rest","url":f"http://127.0.0.1:{server.server_port}/refund/{{id}}","bearer_env":"TEST_READ_TOKEN","record_pointer":"/record"},
                    "fields":{"status":{"pointer":"/status","equals":"posted"},"amount":{"pointer":"/amount_cents"}}
                }}}
                (path/"config.json").write_text(json.dumps(cfg))
                s=Store(path)
                good=s.run({"action_id":"a","workflow":"refund","record_id":"good","expected":{"amount":2400}})
                bad=s.run({"action_id":"b","workflow":"refund","record_id":"redirect","expected":{"amount":2400}})
                self.assertEqual(good["receipt"]["status"],"match")
                self.assertEqual(bad["receipt"]["status"],"inconclusive")
                self.assertEqual(FixtureHandler.paths,[("/refund/good","Bearer test-read-only"),("/refund/redirect","Bearer test-read-only")])
                self.assertNotIn("test-read-only",json.dumps(good["receipt"]))
        finally:
            server.shutdown();server.server_close();thread.join(timeout=2)


if __name__=="__main__":
    unittest.main()
