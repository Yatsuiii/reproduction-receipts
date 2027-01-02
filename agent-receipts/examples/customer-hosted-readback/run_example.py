"""Rerunnable customer-hosted readback example for Agent Receipts.

Runs five end-to-end checks against a real local uvicorn + FastAPI
``agent_receipts.selfhost`` server and a local loopback upstream Orders API:

1. ML-DSA-87 root -> ML-DSA-65 delegate mandate chain + unknown constraint rejection.
2. Clean order readback returning a signed ML-DSA-65 ``match`` receipt.
3. Fault detection and strict abstention:
   - ``ord-version-regression`` -> ``mismatch`` (``version_regression``)
   - ``ord-duplicate-refund`` -> ``mismatch`` (``duplicate_side_effect_detected``)
   - ``ord-unconfigured-field`` -> ``inconclusive`` (never false ``match``)
4. Offline CLI verification (``VALID``, exit 0) and 1-field tamper rejection (``INVALID``, exit 1).
5. Live key rotation and revocation causing subsequent ``POST /api/checks`` to fail closed with HTTP 503.

Note: The upstream Orders API in this script is a local loopback emulator on
127.0.0.1 for zero-credential reproducibility. Production deployments use HTTPS
URLs enforced by the SSRF guard in ``agent_receipts.selfhost``.
"""
from __future__ import annotations

import argparse
import datetime as dt
import http.server
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

# Support running directly from a repository checkout without editable install.
_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from agent_receipts import PQ_ROOT_ALGORITHM, PQSigner, sha256_json
from agent_receipts.delegation import evaluate_delegation, issue_mandate
from agent_receipts.pqc import PQ_ALGORITHM
from agent_receipts.selfhost import initialize, validate_rest_source_config


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _http_json(
    method: str,
    url: str,
    headers: dict[str, str] | None = None,
    body: dict | None = None,
) -> tuple[int, dict]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req_headers = {"Content-Type": "application/json", **(headers or {})}
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def _make_orders_handler(records: dict[str, dict]):
    class OrdersHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            order_id = self.path.rsplit("/", 1)[-1]
            if order_id in records:
                payload = json.dumps(records[order_id]).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(payload)
            else:
                self.send_response(404)
                self.end_headers()

        def log_message(self, format: str, *args) -> None:  # noqa: A002
            return

    return OrdersHandler


def run_example() -> dict:
    upstream_records = {
        "ord-clean": {
            "status": "refunded",
            "amount_cents": 1500,
            "version": 4,
            "attempt_count": 1,
        },
        "ord-version-regression": {
            "status": "refunded",
            "amount_cents": 1500,
            "version": 2,
            "attempt_count": 1,
        },
        "ord-duplicate-refund": {
            "status": "refunded",
            "amount_cents": 1500,
            "version": 4,
            "attempt_count": 2,
        },
        "ord-unconfigured-field": {
            "status": "refunded",
            "amount_cents": 1500,
            "cancel_reason": "damaged",
            "version": 4,
            "attempt_count": 1,
        },
    }

    checks: list[dict] = []

    def record(name: str, boundary: str, passed: bool, detail: dict, ms: float) -> None:
        checks.append(
            {
                "name": name,
                "boundary": boundary,
                "passed": bool(passed),
                "detail": detail,
                "latency_ms": round(ms, 3),
            }
        )

    up_port = _free_port()
    upstream_srv = http.server.ThreadingHTTPServer(
        ("127.0.0.1", up_port),
        _make_orders_handler(upstream_records),
    )
    up_thread = threading.Thread(target=upstream_srv.serve_forever, daemon=True)
    up_thread.start()

    svc_proc: subprocess.Popen[bytes] | None = None
    try:
        with tempfile.TemporaryDirectory(prefix="ar-example-") as td:
            home = Path(td)
            initialize(home, demo=False)
            cfg = json.loads((home / "config.json").read_text(encoding="utf-8"))
            cfg["workflows"]["refund_rest"] = {
                "source": {
                    "kind": "rest",
                    "url": f"http://127.0.0.1:{up_port}/orders/{{id}}",
                },
                "strict_fields": True,
                "required_fields": ["status", "amount_cents"],
                "version_pointer": "/version",
                "attempt_count_pointer": "/attempt_count",
                "fields": {
                    "status": {"pointer": "/status", "equals": "refunded"},
                    "amount_cents": {"pointer": "/amount_cents"},
                },
            }

            rest_mode = True
            try:
                validate_rest_source_config(cfg["workflows"]["refund_rest"]["source"])
            except Exception:
                rest_mode = False
                snap_file = home / "orders.json"
                snap_file.write_text(json.dumps(upstream_records), encoding="utf-8")
                cfg["workflows"]["refund_rest"]["source"] = {
                    "kind": "snapshot",
                    "file": "orders.json",
                }
            (home / "config.json").write_text(json.dumps(cfg), encoding="utf-8")

            # 1. ML-DSA-87 root -> ML-DSA-65 delegate mandate chain + fail-fast schema validation.
            t0 = time.perf_counter()
            root = PQSigner.generate(algorithm=PQ_ROOT_ALGORITHM)
            leaf = PQSigner.generate(algorithm=PQ_ALGORITHM)
            now = dt.datetime.now(dt.timezone.utc)
            unknown_constraint_rejected = False
            try:
                issue_mandate(
                    signer=root,
                    mandate_id="m_invalid_constraint",
                    issuer="root@example.test",
                    subject="agent-01",
                    workflows=["refund_rest"],
                    issued_at=(now - dt.timedelta(minutes=1)).isoformat(),
                    not_before=(now - dt.timedelta(minutes=1)).isoformat(),
                    expires_at=(now + dt.timedelta(hours=1)).isoformat(),
                    constraints={"max": {"amount_cents": 2000}},
                )
            except ValueError:
                unknown_constraint_rejected = True

            parent = issue_mandate(
                signer=root,
                mandate_id="m_parent",
                issuer="root@example.test",
                subject="mgr@example.test",
                workflows=["refund_rest"],
                issued_at=(now - dt.timedelta(minutes=1)).isoformat(),
                not_before=(now - dt.timedelta(minutes=1)).isoformat(),
                expires_at=(now + dt.timedelta(hours=1)).isoformat(),
                constraints={"max_values": {"amount_cents": 2000}, "record_id_prefix": "ord-"},
                subject_key=leaf.trust_key,
            )
            child = issue_mandate(
                signer=leaf,
                mandate_id="m_child",
                issuer="mgr@example.test",
                subject="agent-01",
                workflows=["refund_rest"],
                issued_at=(now - dt.timedelta(seconds=30)).isoformat(),
                not_before=(now - dt.timedelta(seconds=30)).isoformat(),
                expires_at=(now + dt.timedelta(minutes=30)).isoformat(),
                constraints={"max_values": {"amount_cents": 1800}, "record_id_prefix": "ord-"},
                parent_mandate_sha256=sha256_json(parent),
            )
            delegation = evaluate_delegation(
                actor="agent-01",
                workflow="refund_rest",
                record_id="ord-clean",
                expected={"amount_cents": 1500},
                mandate=child,
                chain=[parent],
                trusted_issuers={"root@example.test": root.trust_key},
                revoked_ids=set(),
                now=now,
            )
            record(
                "mldsa87_to_65_delegation_and_fail_fast",
                "ACTUAL_LOCAL_RUNTIME",
                unknown_constraint_rejected and delegation["decision"] == "authorized",
                {
                    "unknown_constraint_rejected": unknown_constraint_rejected,
                    "decision": delegation["decision"],
                },
                (time.perf_counter() - t0) * 1000,
            )

            # Start real uvicorn + FastAPI selfhost app on a loopback ephemeral port.
            svc_port = _free_port()
            py_env = {**os.environ, "PYTHONPATH": str(_REPO_ROOT)}
            runner = (
                "import uvicorn; from pathlib import Path; "
                "from agent_receipts.selfhost import create_app; "
                f"uvicorn.run(create_app(Path(r'{home}')), host='127.0.0.1', port={svc_port}, log_level='error')"
            )
            svc_proc = subprocess.Popen(
                [sys.executable, "-c", runner],
                env=py_env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            base_url = f"http://127.0.0.1:{svc_port}"
            ready = False
            for _ in range(50):
                try:
                    sc, _ = _http_json("GET", f"{base_url}/health")
                    if sc == 200:
                        ready = True
                        break
                except Exception:
                    time.sleep(0.15)
            if not ready:
                stderr = svc_proc.stderr.read().decode("utf-8", errors="replace") if svc_proc.stderr else ""
                raise RuntimeError(f"uvicorn selfhost service failed to start: {stderr}")

            admin_tok = (home / "admin.token").read_text(encoding="utf-8").strip()
            submit_tok = (home / "submit.token").read_text(encoding="utf-8").strip()
            admin_hdr = {"Authorization": f"Bearer {admin_tok}"}
            submit_hdr = {"Authorization": f"Bearer {submit_tok}"}
            src_boundary = (
                "ACTUAL_LOCAL_RUNTIME_WITH_LOCAL_EMULATOR_REST"
                if rest_mode
                else "ACTUAL_LOCAL_RUNTIME_SNAPSHOT_SSRF_STRICT"
            )

            # 2. Clean healthy order readback -> signed match receipt.
            t1 = time.perf_counter()
            sc_ok, r_ok = _http_json(
                "POST",
                f"{base_url}/api/checks",
                submit_hdr,
                {
                    "action_id": "act-clean",
                    "workflow": "refund_rest",
                    "record_id": "ord-clean",
                    "expected": {"amount_cents": 1500},
                    "expected_min_version": 4,
                },
            )
            ok_rcpt = r_ok.get("receipt", {})
            record(
                "clean_order_signed_match",
                src_boundary,
                sc_ok == 200 and ok_rcpt.get("status") == "match",
                {
                    "http": sc_ok,
                    "status": ok_rcpt.get("status"),
                    "key_id": ok_rcpt.get("key_id"),
                    "rest_mode": rest_mode,
                },
                (time.perf_counter() - t1) * 1000,
            )

            # 3. Version regression, duplicate side effect, and strict unconfigured-field abstention.
            t2 = time.perf_counter()
            _, r_reg = _http_json(
                "POST",
                f"{base_url}/api/checks",
                submit_hdr,
                {
                    "action_id": "act-reg",
                    "workflow": "refund_rest",
                    "record_id": "ord-version-regression",
                    "expected": {"amount_cents": 1500},
                    "expected_min_version": 4,
                },
            )
            _, r_dup = _http_json(
                "POST",
                f"{base_url}/api/checks",
                submit_hdr,
                {
                    "action_id": "act-dup",
                    "workflow": "refund_rest",
                    "record_id": "ord-duplicate-refund",
                    "expected": {"amount_cents": 1500},
                },
            )
            _, r_ext = _http_json(
                "POST",
                f"{base_url}/api/checks",
                submit_hdr,
                {
                    "action_id": "act-ext",
                    "workflow": "refund_rest",
                    "record_id": "ord-unconfigured-field",
                    "expected": {"amount_cents": 1500},
                },
            )
            reg_reasons = [c.get("reason") for c in r_reg["receipt"].get("checks", [])]
            dup_reasons = [c.get("reason") for c in r_dup["receipt"].get("checks", [])]
            record(
                "faults_and_strict_abstention",
                src_boundary,
                (
                    r_reg["receipt"]["status"] == "mismatch"
                    and "version_regression" in reg_reasons
                    and r_dup["receipt"]["status"] == "mismatch"
                    and "duplicate_side_effect_detected" in dup_reasons
                    and r_ext["receipt"]["status"] == "inconclusive"
                ),
                {
                    "version_regression": {"status": r_reg["receipt"]["status"], "reasons": reg_reasons},
                    "duplicate_refund": {"status": r_dup["receipt"]["status"], "reasons": dup_reasons},
                    "unconfigured_field": {"status": r_ext["receipt"]["status"]},
                },
                (time.perf_counter() - t2) * 1000,
            )

            # 4. Offline CLI verification + 1-field tamper rejection.
            t3 = time.perf_counter()
            rcpt_path = home / "receipt.json"
            rcpt_path.write_text(json.dumps(ok_rcpt), encoding="utf-8")
            _, keyring = _http_json("GET", f"{base_url}/api/keyring", admin_hdr)
            trust_path = home / "trust.json"
            trust_path.write_text(json.dumps(keyring), encoding="utf-8")

            v_ok = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "agent_receipts.selfhost",
                    "verify",
                    str(rcpt_path),
                    "--keyring",
                    str(trust_path),
                ],
                env=py_env,
                capture_output=True,
                text=True,
            )
            tampered = json.loads(json.dumps(ok_rcpt))
            tampered["status"] = "mismatch"
            tampered_path = home / "tampered.json"
            tampered_path.write_text(json.dumps(tampered), encoding="utf-8")
            v_bad = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "agent_receipts.selfhost",
                    "verify",
                    str(tampered_path),
                    "--keyring",
                    str(trust_path),
                ],
                env=py_env,
                capture_output=True,
                text=True,
            )
            record(
                "offline_cli_verify_and_tamper_reject",
                "ACTUAL_LOCAL_RUNTIME",
                v_ok.returncode == 0 and v_bad.returncode != 0,
                {
                    "valid_exit": v_ok.returncode,
                    "valid_output": v_ok.stdout.strip()[:120],
                    "tampered_exit": v_bad.returncode,
                    "tampered_output": (v_bad.stdout + v_bad.stderr).strip()[:120],
                },
                (time.perf_counter() - t3) * 1000,
            )

            # 5. Live key rotation + revocation fail-closed HTTP 503.
            t4 = time.perf_counter()
            old_kid = ok_rcpt["key_id"]
            sc_rot, rot = _http_json(
                "POST",
                f"{base_url}/api/keys/rotate",
                admin_hdr,
                {"reason": "scheduled_rotation"},
            )
            new_kid = rot.get("new_key_id")
            sc_rev, _ = _http_json(
                "POST",
                f"{base_url}/api/keys/revoke",
                admin_hdr,
                {"key_id": new_kid, "reason": "compromised_key_drill"},
            )
            sc_blk, blk = _http_json(
                "POST",
                f"{base_url}/api/checks",
                submit_hdr,
                {
                    "action_id": "act-after-revoke",
                    "workflow": "refund_rest",
                    "record_id": "ord-clean",
                    "expected": {"amount_cents": 1500},
                },
            )
            record(
                "live_key_rotate_revoke_fail_closed_503",
                "ACTUAL_LOCAL_RUNTIME",
                (
                    sc_rot == 200
                    and new_kid != old_kid
                    and sc_rev == 200
                    and sc_blk == 503
                    and blk.get("error") == "active_key_revoked"
                ),
                {
                    "rotate_http": sc_rot,
                    "rotated_key_changed": new_kid != old_kid,
                    "revoke_http": sc_rev,
                    "post_revoke_http": sc_blk,
                    "post_revoke_error": blk.get("error"),
                },
                (time.perf_counter() - t4) * 1000,
            )
    finally:
        if svc_proc is not None:
            svc_proc.terminate()
            try:
                svc_proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                svc_proc.kill()
        upstream_srv.shutdown()
        upstream_srv.server_close()

    passed = sum(1 for c in checks if c["passed"])
    return {
        "example": "customer-hosted-readback",
        "runtime_boundaries": {
            "uvicorn_fastapi_and_cli": "ACTUAL_LOCAL_RUNTIME",
            "upstream_orders_api": "LOCAL_EMULATOR_LOOPBACK",
            "external_customer_backends": "NOT_TESTED_IN_THIS_EXAMPLE",
        },
        "checks_passed": passed,
        "checks_total": len(checks),
        "all_passed": passed == len(checks),
        "checks": checks,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--json-out",
        type=Path,
        default=None,
        help="Optional path to write the JSON result summary.",
    )
    args = parser.parse_args()

    result = run_example()
    rendered = json.dumps(result, indent=2)
    if args.json_out is not None:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(rendered + "\n", encoding="utf-8")
    print(rendered)
    return 0 if result["all_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
