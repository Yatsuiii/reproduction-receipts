"""Canonical JSON bytes and digests, as defined in FORMAT.md and PQC.md."""
from __future__ import annotations

import hashlib
import json


def canonical(x) -> bytes:
    return json.dumps(x, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")


def sha256_json(x) -> str:
    return hashlib.sha256(canonical(x)).hexdigest()


def body(record: dict) -> bytes:
    """A record's canonical bytes: everything except `sig`."""
    return canonical({k: v for k, v in record.items() if k != "sig"})


def record_hash(record: dict) -> str:
    """Hash a record for chaining and anchors.

    For v1 PQ receipts (`agent-receipts/1`), SHA-256 covers the full canonical record
    including `sig` (fixing v0's excluded-signature omission while keeping SHA-256
    consistent across digests and delegation hashes). Legacy v0 keeps SHA-256 over body().
    """
    if record.get("format") == "agent-receipts/1":
        return hashlib.sha256(canonical(record)).hexdigest()
    return hashlib.sha256(body(record)).hexdigest()
