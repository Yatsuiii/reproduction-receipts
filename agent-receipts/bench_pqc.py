"""Local sign/verify/size benchmark: Ed25519 vs ML-DSA-65 (old embedded-key+hex estimate vs compact) vs ML-DSA-87."""
from __future__ import annotations

import json
import platform
import statistics
import subprocess
import tempfile
import time
from pathlib import Path

import cryptography
from cryptography.hazmat.backends.openssl import backend

from agent_receipts import PQ_ROOT_ALGORITHM, PQSigner, Recorder, Signer, verify
from agent_receipts.pqc import PQ_ALGORITHM


def _git_head() -> str:
    try:
        return subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    except (OSError, subprocess.SubprocessError):
        return "unknown"


def _run_one(label: str, make_signer, *, require_pq: bool, old_hex_overhead_per_record: int = 0) -> dict:
    samples = []
    signer = make_signer()
    calls_per_round = 100
    rounds = 5
    for _ in range(rounds):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "receipt.jsonl"
            t0 = time.perf_counter()
            recorder = Recorder(path, signer=signer, actor="benchmark")
            for i in range(calls_per_round):
                recorder.call("lookup", lambda n: {"n": n}, {"n": i}, replayable=True)
            anchor = recorder.close()
            sign_ms = (time.perf_counter() - t0) * 1000
            t1 = time.perf_counter()
            report = verify(path, trusted={"benchmark": signer.trust_key}, anchor=anchor, require_pq=require_pq)
            verify_ms = (time.perf_counter() - t1) * 1000
            assert report.ok, report
            total_records = calls_per_round + 2  # open + calls + close
            size_bytes = path.stat().st_size
            samples.append((sign_ms, verify_ms, size_bytes, total_records))

    med_sign = statistics.median(s[0] for s in samples)
    med_verify = statistics.median(s[1] for s in samples)
    med_bytes = statistics.median(s[2] for s in samples)
    records = samples[0][3]
    out = {
        "label": label,
        "rounds": rounds,
        "calls_per_round": calls_per_round,
        "records_per_receipt": records,
        "median_sign_and_write_ms": round(med_sign, 3),
        "median_read_and_verify_ms": round(med_verify, 3),
        "sign_records_per_sec": round((records / (med_sign / 1000.0)), 1) if med_sign > 0 else None,
        "verify_records_per_sec": round((records / (med_verify / 1000.0)), 1) if med_verify > 0 else None,
        "median_jsonl_bytes": int(med_bytes),
        "bytes_per_record": round(med_bytes / records, 1),
    }
    if old_hex_overhead_per_record:
        est = int(med_bytes + records * old_hex_overhead_per_record)
        out["estimated_old_hex_embedded_key_bytes"] = est
        out["savings_bytes_vs_old_hex_embedded_key"] = est - int(med_bytes)
        out["savings_pct_vs_old_hex_embedded_key"] = round(100.0 * (est - med_bytes) / est, 1)
    return out


def main() -> None:
    # Old ML-DSA-65 format added 3,904-char hex pubkey + 6,618-char hex sig (+ key field) per record;
    # new compact format stores 37-char key_id + 4,412-char base64url sig (+ key_id & purpose fields).
    # Delta per record: (3904 + 6618 + len('"key":""')) - (37 + 4412 + len('"key_id":"","purpose":"tool_call"'))
    old_mldsa65_delta = (3904 + 6618 + 8) - (37 + 4412 + 33)
    result = {
        "metadata": {
            "os": platform.platform(),
            "machine": platform.machine(),
            "processor": platform.processor(),
            "python": platform.python_version(),
            "cryptography": cryptography.__version__,
            "openssl_backend": backend.openssl_version_text(),
            "git_commit": _git_head(),
        },
        "benchmarks": {
            "Ed25519": _run_one("Ed25519 (legacy v0 hex)", Signer.generate_legacy_ed25519, require_pq=False),
            "ML-DSA-65": _run_one(
                "ML-DSA-65 (compact key_id + b64url + context)",
                lambda: PQSigner.generate(PQ_ALGORITHM),
                require_pq=True,
                old_hex_overhead_per_record=old_mldsa65_delta,
            ),
            "ML-DSA-87": _run_one(
                "ML-DSA-87 (root option, compact key_id + b64url + context)",
                lambda: PQSigner.generate(PQ_ROOT_ALGORITHM),
                require_pq=True,
            ),
        },
    }
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
