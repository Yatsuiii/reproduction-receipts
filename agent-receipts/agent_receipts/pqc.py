"""Versioned ML-DSA-65 / ML-DSA-87 signatures via cryptography/OpenSSL, with no fallback.

Contract:
- Default operational algorithm is ML-DSA-65; opt-in ML-DSA-87 is supported for long-lived
  root authority keys issuing ML-DSA-65 operational mandates or keyring entries.
- PQ records do NOT embed full raw public keys. They carry a compact `key_id`
  (`ark2_<32 lowercase hex of SHA-256(raw_pk)>`), `algorithm`, `format`, `purpose`, and
  canonical unpadded base64url `sig`. Verification always decodes the externally pinned
  public key bytes from the caller's trust store or keyring, never from the record.
- Every PQ signature binds an explicit `purpose` both inside the canonical signed JSON body
  and as the FIPS 204 `context` parameter (`agent-receipts:v1:<purpose>`).
- RFC 9881 `seed-only` PKCS#8 (54 bytes, `[0] IMPLICIT` inner tag `0x80`) and raw 32-byte
  seed formats are supported; `expandedKey` and `both` forms are rejected.
- `PQUnavailable` inherits from `RuntimeError` so callers catching `ValueError` never
  silently swallow missing native crypto as a plain invalid signature.
"""
from __future__ import annotations

import base64
import datetime as dt
import hashlib
import json
import re
from pathlib import Path
from typing import Any

from . import ed25519
from .canon import body

PQ_ALGORITHM = "ML-DSA-65"
PQ_ROOT_ALGORITHM = "ML-DSA-87"
PQ_ALGORITHMS = frozenset((PQ_ALGORITHM, PQ_ROOT_ALGORITHM))
LEGACY_ALGORITHM = "Ed25519"

PQ_FORMAT = "agent-receipts/1"
PQ_DELEGATION_FORMAT = "agent-receipts/delegation-v2"
PQ_OUTCOME_FORMAT = "agent-receipts/outcome-v2"
PQ_REVOCATIONS_FORMAT = "agent-receipts/revocations-v2"
PQ_CHECKPOINT_FORMAT = "agent-receipts/checkpoint-v1"
KEYRING_FORMAT = "agent-receipts/keyring-v1"

PQ_FORMATS = frozenset((
    PQ_FORMAT,
    PQ_DELEGATION_FORMAT,
    PQ_OUTCOME_FORMAT,
    PQ_REVOCATIONS_FORMAT,
    PQ_CHECKPOINT_FORMAT,
))
LEGACY_FORMATS = frozenset((
    "agent-receipts/0",
    "agent-receipts/delegation-v1",
    "agent-receipts/outcome-v1",
    "agent-receipts/revocations-v1",
))

KEY_ID_PREFIX = "ark2_"
_KEY_ID_RE = re.compile(r"^ark2_[0-9a-f]{32}$")
_HEX64 = re.compile(r"^[0-9a-fA-F]{64}$")
_HEX64_LOWER = re.compile(r"^[0-9a-f]{64}$")
_LEGACY_SIGNATURE_HEX = re.compile(r"^[0-9a-fA-F]{128}$")
_B64URL_UNPADDED = re.compile(r"^[A-Za-z0-9_-]+$")
_SAFE_STATUSES = frozenset(("active", "verify_only", "revoked"))

_ALG_SPECS: dict[str, dict[str, Any]] = {
    PQ_ALGORITHM: {
        "pk_bytes": 1952,
        "pk_hex_len": 3904,
        "sig_bytes": 3309,
        "sig_b64_len": 4412,
        "seed_prefix": "ML-DSA-65:",
        "pkcs8_oid_prefix": bytes.fromhex("3034020100300b060960864801650304031204228020"),
    },
    PQ_ROOT_ALGORITHM: {
        "pk_bytes": 2592,
        "pk_hex_len": 5184,
        "sig_bytes": 4627,
        "sig_b64_len": 6170,
        "seed_prefix": "ML-DSA-87:",
        "pkcs8_oid_prefix": bytes.fromhex("3034020100300b060960864801650304031304228020"),
    },
}

TYPE_TO_PURPOSE = {
    "open": "session_open",
    "call": "tool_call",
    "close": "session_close",
}

FORMAT_PURPOSES: dict[str, frozenset[str]] = {
    PQ_FORMAT: frozenset(("session_open", "tool_call", "session_close")),
    PQ_DELEGATION_FORMAT: frozenset(("delegation",)),
    PQ_OUTCOME_FORMAT: frozenset(("outcome",)),
    PQ_REVOCATIONS_FORMAT: frozenset(("revocations",)),
    PQ_CHECKPOINT_FORMAT: frozenset(("checkpoint",)),
}
ALL_PURPOSES = frozenset().union(*FORMAT_PURPOSES.values())

# Kept for existing callers importing SEED_PREFIX.
SEED_PREFIX = PQ_ALGORITHM + ":"


class PQUnavailable(RuntimeError):
    """ML-DSA cannot be performed on this runtime; never substitute another signature."""


class SignerBase:
    """Common interface for PQ and legacy Ed25519 signers."""

    algorithm: str
    public: bytes
    public_hex: str
    key_id: str
    trust_key: str

    def key_file_text(self) -> str:
        raise NotImplementedError

    def sign(self, msg: bytes, *, context: bytes | None = None) -> bytes:
        raise NotImplementedError


def _unique_pairs(pairs):
    result = {}
    for k, v in pairs:
        if k in result:
            raise ValueError("duplicate JSON member: " + k)
        result[k] = v
    return result


def _reject_json_constant(token: str):
    raise ValueError(f"non-standard JSON constant: {token}")


def pq_context(purpose: str) -> bytes:
    if purpose not in ALL_PURPOSES:
        raise ValueError(f"unknown PQ signing purpose: {purpose!r}")
    return f"agent-receipts:v1:{purpose}".encode("ascii")


def resolve_purpose(record: dict) -> str:
    """Return the required signing purpose for a PQ record, failing closed on mismatch."""
    fmt = record.get("format")
    if fmt not in FORMAT_PURPOSES:
        raise ValueError(f"format is not a PQ format: {fmt!r}")
    allowed = FORMAT_PURPOSES[fmt]
    if fmt == PQ_FORMAT:
        rec_type = record.get("type")
        expected = TYPE_TO_PURPOSE.get(rec_type)
        if expected is None:
            raise ValueError(f"unknown receipt record type: {rec_type!r}")
        if "purpose" in record and record["purpose"] != expected:
            raise ValueError(f"purpose {record['purpose']!r} does not match record type {rec_type!r}")
        return expected
    (expected,) = tuple(allowed)
    if "purpose" in record and record["purpose"] != expected:
        raise ValueError(f"purpose {record['purpose']!r} does not match format {fmt!r}")
    return expected


def key_id_from_public_bytes(raw_pk: bytes) -> str:
    return KEY_ID_PREFIX + hashlib.sha256(raw_pk).hexdigest()[:32]


def is_valid_key_id(value: Any) -> bool:
    return isinstance(value, str) and bool(_KEY_ID_RE.fullmatch(value))


def b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def b64url_decode_strict(text: str, *, expected_bytes: int | None = None) -> bytes:
    """Decode canonical unpadded base64url, rejecting padding, whitespace, and trailing-bit malleability."""
    if not isinstance(text, str) or not text or not _B64URL_UNPADDED.fullmatch(text):
        raise ValueError("invalid base64url encoding")
    pad = "=" * ((4 - len(text) % 4) % 4)
    if len(pad) == 3:
        raise ValueError("invalid base64url length")
    raw = base64.urlsafe_b64decode(text + pad)
    if b64url_encode(raw) != text:
        raise ValueError("non-canonical base64url encoding")
    if expected_bytes is not None and len(raw) != expected_bytes:
        raise ValueError(f"expected {expected_bytes} bytes, got {len(raw)}")
    return raw


def _backend(algorithm: str = PQ_ALGORITHM):
    if algorithm not in PQ_ALGORITHMS:
        raise ValueError(f"unsupported PQ algorithm: {algorithm!r}")
    try:
        from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
        from cryptography.hazmat.primitives.asymmetric import mldsa
    except ImportError as exc:
        raise PQUnavailable(f"{algorithm} requires agent-receipts[pq] and a supported native crypto backend") from exc
    if algorithm == PQ_ALGORITHM:
        return mldsa.MLDSA65PrivateKey, mldsa.MLDSA65PublicKey, InvalidSignature, UnsupportedAlgorithm
    return mldsa.MLDSA87PrivateKey, mldsa.MLDSA87PublicKey, InvalidSignature, UnsupportedAlgorithm


def _pkcs8_serialization():
    try:
        from cryptography.hazmat.primitives import serialization
    except ImportError as exc:
        raise PQUnavailable("RFC 9881 PKCS#8 requires agent-receipts[pq]") from exc
    return serialization


class PQSigner(SignerBase):
    """ML-DSA-65 (default) or ML-DSA-87 (opt-in root) signer backed by cryptography/OpenSSL."""

    def __init__(self, seed: bytes, *, algorithm: str = PQ_ALGORITHM):
        if algorithm not in PQ_ALGORITHMS:
            raise ValueError(f"unsupported PQ algorithm: {algorithm!r}")
        if not isinstance(seed, bytes) or len(seed) != 32:
            raise ValueError(f"{algorithm} seed must be 32 bytes")
        priv, _, _, unsupported = _backend(algorithm)
        try:
            self._key = priv.from_seed_bytes(seed)
            self.public = self._key.public_key().public_bytes_raw()
        except unsupported as exc:
            raise PQUnavailable(f"native {algorithm} backend is unavailable") from exc
        self.algorithm = algorithm
        self.public_hex = self.public.hex()
        self.key_id = key_id_from_public_bytes(self.public)
        self.trust_key = f"{algorithm}:{self.public_hex}"

    @classmethod
    def generate(cls, algorithm: str = PQ_ALGORITHM) -> "PQSigner":
        priv, _, _, unsupported = _backend(algorithm)
        try:
            return cls(priv.generate().private_bytes_raw(), algorithm=algorithm)
        except unsupported as exc:
            raise PQUnavailable(f"native {algorithm} backend is unavailable") from exc

    @classmethod
    def from_seed(cls, seed: bytes, algorithm: str = PQ_ALGORITHM) -> "PQSigner":
        return cls(seed, algorithm=algorithm)

    def key_file_text(self) -> str:
        return f"{self.algorithm}:{self._key.private_bytes_raw().hex()}"

    def export_pkcs8_seed_der(self) -> bytes:
        """Export RFC 9881 seed-only PKCS#8 DER (54 bytes, `[0] IMPLICIT` inner tag `0x80`)."""
        serialization = _pkcs8_serialization()
        der = self._key.private_bytes(
            serialization.Encoding.DER,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        prefix = _ALG_SPECS[self.algorithm]["pkcs8_oid_prefix"]
        if len(der) != 54 or not der.startswith(prefix):
            raise PQUnavailable(f"backend did not emit 54-byte RFC 9881 seed-only PKCS#8 for {self.algorithm}")
        return der

    def sign(self, msg: bytes, *, context: bytes | None = None) -> bytes:
        _, _, _, unsupported = _backend(self.algorithm)
        try:
            return self._key.sign(msg, context)
        except unsupported as exc:
            raise PQUnavailable(f"native {self.algorithm} backend is unavailable") from exc

    def __repr__(self):
        return f"PQSigner({self.algorithm}, key_id={self.key_id})"


def load_pkcs8_seed_der(data: bytes) -> PQSigner:
    """Load a 54-byte RFC 9881 seed-only PKCS#8 DER key (ML-DSA-65 or ML-DSA-87).

    Rejects `expandedKey`, `both`, and any non-54-byte DER encoding.
    """
    if not isinstance(data, (bytes, bytearray)) or len(data) != 54:
        raise ValueError("RFC 9881 seed-only PKCS#8 for ML-DSA must be exactly 54 bytes")
    raw = bytes(data)
    for alg, spec in _ALG_SPECS.items():
        prefix = spec["pkcs8_oid_prefix"]
        if raw.startswith(prefix):
            seed = raw[len(prefix):]
            if len(seed) != 32:
                raise ValueError("invalid RFC 9881 seed length")
            serialization = _pkcs8_serialization()
            # Validate through cryptography as well so malformed encodings fail consistently.
            loaded = serialization.load_der_private_key(raw, password=None)
            return PQSigner.from_seed(loaded.private_bytes_raw(), algorithm=alg)
    raise ValueError("unsupported or non-seed-only ML-DSA PKCS#8 DER key")


def load_pq_key(text: str) -> PQSigner:
    if not isinstance(text, str):
        raise ValueError("invalid tagged PQ seed")
    for alg, spec in _ALG_SPECS.items():
        prefix = spec["seed_prefix"]
        if text.startswith(prefix):
            seed_hex = text[len(prefix):]
            if not _HEX64.fullmatch(seed_hex):
                raise ValueError(f"invalid tagged {alg} seed")
            return PQSigner.from_seed(bytes.fromhex(seed_hex), algorithm=alg)
    raise ValueError("invalid tagged ML-DSA seed (expected ML-DSA-65: or ML-DSA-87:)")


def trust_algorithm(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    for alg, spec in _ALG_SPECS.items():
        prefix = spec["seed_prefix"]
        if value.startswith(prefix):
            hex_part = value[len(prefix):]
            if len(hex_part) == spec["pk_hex_len"] and all(c in "0123456789abcdefABCDEF" for c in hex_part):
                return alg
            return None
    if _HEX64.fullmatch(value):
        return LEGACY_ALGORITHM
    return None


def parse_trust_key(value: str) -> tuple[str, bytes, str]:
    """Return (algorithm, raw_public_bytes, key_id_or_empty) for a validated trust key string."""
    alg = trust_algorithm(value)
    if alg is None:
        raise ValueError("invalid trust key format")
    if alg in PQ_ALGORITHMS:
        raw = bytes.fromhex(value[len(_ALG_SPECS[alg]["seed_prefix"]):])
        return alg, raw, key_id_from_public_bytes(raw)
    raw = bytes.fromhex(value)
    return alg, raw, ""


def make_keyring_entry(
    *,
    actor: str,
    trust_key: str,
    status: str = "active",
    not_before: str | None = None,
    not_after: str | None = None,
    revoked_at: str | None = None,
    reason: str | None = None,
) -> tuple[str, dict[str, Any]]:
    """Build one validated keyring entry keyed by `key_id`."""
    if not isinstance(actor, str) or not actor:
        raise ValueError("actor must be a non-empty string")
    if status not in _SAFE_STATUSES:
        raise ValueError(f"invalid keyring status: {status!r}")
    alg, raw, key_id = parse_trust_key(trust_key)
    if alg not in PQ_ALGORITHMS:
        raise ValueError("keyring entries require PQ trust keys (ML-DSA-65 or ML-DSA-87)")
    entry: dict[str, Any] = {
        "actor": actor,
        "algorithm": alg,
        "public_key": f"{alg}:{raw.hex()}",
        "status": status,
        "not_before": not_before,
        "not_after": not_after,
        "revoked_at": revoked_at,
    }
    if reason is not None:
        entry["reason"] = reason
    return key_id, entry


def build_keyring(entries: dict[str, dict[str, Any]]) -> dict[str, Any]:
    return {"format": KEYRING_FORMAT, "keys": dict(entries)}


def is_keyring(obj: Any) -> bool:
    return isinstance(obj, dict) and obj.get("format") == KEYRING_FORMAT and isinstance(obj.get("keys"), dict)


def validate_keyring(obj: Any) -> dict[str, Any]:
    if not is_keyring(obj):
        raise ValueError("invalid keyring format")
    out: dict[str, Any] = {}
    for key_id, entry in obj["keys"].items():
        if not is_valid_key_id(key_id) or not isinstance(entry, dict):
            raise ValueError(f"invalid keyring entry for {key_id!r}")
        actor = entry.get("actor")
        alg = entry.get("algorithm")
        pub = entry.get("public_key")
        status = entry.get("status")
        if not isinstance(actor, str) or not actor:
            raise ValueError(f"invalid actor for keyring entry {key_id!r}")
        if alg not in PQ_ALGORITHMS or trust_algorithm(pub) != alg:
            raise ValueError(f"algorithm mismatch for keyring entry {key_id!r}")
        if status not in _SAFE_STATUSES:
            raise ValueError(f"invalid status for keyring entry {key_id!r}")
        _, raw, computed_id = parse_trust_key(pub)
        if computed_id != key_id:
            raise ValueError(f"key_id {key_id!r} does not match public_key digest {computed_id!r}")
        if alg == PQ_ALGORITHM and len(raw) != _ALG_SPECS[PQ_ALGORITHM]["pk_bytes"]:
            raise ValueError("invalid ML-DSA-65 public key length")
        if alg == PQ_ROOT_ALGORITHM and len(raw) != _ALG_SPECS[PQ_ROOT_ALGORITHM]["pk_bytes"]:
            raise ValueError("invalid ML-DSA-87 public key length")
        out[key_id] = dict(entry)
    return build_keyring(out)


def load_keyring(source: str | Path | dict[str, Any]) -> dict[str, Any]:
    if isinstance(source, dict):
        return validate_keyring(source)
    raw = Path(source).read_text(encoding="utf-8")
    obj = json.loads(raw, parse_constant=_reject_json_constant, object_pairs_hook=_unique_pairs)
    return validate_keyring(obj)


def _lookup_entry_in_keyring(keyring: dict[str, Any], *, actor: str | None, key_id: str | None) -> dict[str, Any] | None:
    keys = keyring.get("keys")
    if not isinstance(keys, dict) or not is_valid_key_id(key_id):
        return None
    entry = keys.get(key_id)
    if not isinstance(entry, dict):
        return None
    if actor is not None and entry.get("actor") != actor:
        return None
    return entry


def resolve_trust(trusted: Any, *, actor: str | None, record: dict | None = None) -> tuple[str | None, str | None]:
    """Resolve a record's pinned trust key and status from either a flat actor->key dict or keyring-v1.

    Returns `(trust_key_or_None, status_or_None)` where status is one of
    `'active'`, `'verify_only'`, `'revoked'`, or `None` if not found.
    """
    if trusted is None:
        return None, None
    key_id = record.get("key_id") if isinstance(record, dict) else None
    if is_keyring(trusted):
        entry = _lookup_entry_in_keyring(trusted, actor=actor, key_id=key_id)
        if entry is None:
            return None, None
        return entry.get("public_key"), entry.get("status")
    if not isinstance(trusted, dict) or actor is None:
        return None, None
    val = trusted.get(actor)
    if isinstance(val, str):
        return val, "active"
    if isinstance(val, dict):
        # Support actor -> {algorithm, public_key, status} single entry form too.
        pub = val.get("public_key")
        status = val.get("status", "active")
        if isinstance(pub, str) and status in _SAFE_STATUSES:
            return pub, status
    if isinstance(val, list):
        for item in val:
            if isinstance(item, str) and trust_algorithm(item) in PQ_ALGORITHMS:
                _, _, item_kid = parse_trust_key(item)
                if key_id and item_kid == key_id:
                    return item, "active"
            elif isinstance(item, dict):
                pub = item.get("public_key")
                status = item.get("status", "active")
                if isinstance(pub, str) and status in _SAFE_STATUSES and trust_algorithm(pub) in PQ_ALGORITHMS:
                    _, _, item_kid = parse_trust_key(pub)
                    if key_id and item_kid == key_id:
                        return pub, status
    return None, None


def key_matches(record: dict, trusted: Any) -> bool:
    """Require algorithm-bound and key_id-bound trust configured outside the signed record."""
    if not isinstance(record, dict) or not isinstance(trusted, str):
        return False
    fmt = record.get("format")
    if not isinstance(fmt, str):
        return False
    if fmt in PQ_FORMATS:
        # PQ records must never carry an embedded public key.
        if "key" in record:
            return False
        alg = record.get("algorithm")
        t_alg = trust_algorithm(trusted)
        if alg not in PQ_ALGORITHMS or t_alg != alg:
            return False
        kid = record.get("key_id")
        if not is_valid_key_id(kid):
            return False
        _, _, expected_kid = parse_trust_key(trusted)
        if kid != expected_kid:
            return False
        try:
            resolve_purpose(record)
        except ValueError:
            return False
        return "purpose" in record
    if fmt in LEGACY_FORMATS:
        key = record.get("key")
        if not isinstance(key, str):
            return False
        return (
            "algorithm" not in record
            and "key_id" not in record
            and "purpose" not in record
            and trust_algorithm(trusted) == LEGACY_ALGORITHM
            and key.lower() == trusted.lower()
        )
    return False


def signature_valid(
    record: Any,
    pinned_key: Any,
    *,
    expected_purpose: str | None = None,
    allowed_formats: frozenset[str] | tuple[str, ...] | None = None,
) -> bool:
    """Verify a known format against an externally pinned key, never an embedded key.

    `PQUnavailable` is raised loudly and is NOT swallowed.
    """
    if not isinstance(record, dict) or not isinstance(pinned_key, str):
        return False
    fmt = record.get("format")
    if not isinstance(fmt, str):
        return False
    if allowed_formats is not None and fmt not in allowed_formats:
        return False
    if not key_matches(record, pinned_key):
        return False
    sig = record.get("sig")
    if not isinstance(sig, str):
        return False

    if fmt in PQ_FORMATS:
        try:
            purpose = resolve_purpose(record)
        except ValueError:
            return False
        if expected_purpose is not None and purpose != expected_purpose:
            return False
        alg, raw_pk, _ = parse_trust_key(pinned_key)
        spec = _ALG_SPECS[alg]
        if len(sig) != spec["sig_b64_len"]:
            return False
        try:
            sig_bytes = b64url_decode_strict(sig, expected_bytes=spec["sig_bytes"])
        except ValueError:
            return False
        _, pub_cls, invalid, unsupported = _backend(alg)
        try:
            pub_cls.from_public_bytes(raw_pk).verify(sig_bytes, body(record), pq_context(purpose))
            return True
        except unsupported as exc:
            raise PQUnavailable(f"native {alg} backend is unavailable") from exc
        except (invalid, ValueError, TypeError):
            return False

    # Legacy Ed25519 path (no context, hex key & hex sig).
    if expected_purpose is not None:
        return False
    key = record.get("key")
    if not isinstance(key, str) or trust_algorithm(pinned_key) != LEGACY_ALGORITHM:
        return False
    if not _HEX64.fullmatch(key) or not _LEGACY_SIGNATURE_HEX.fullmatch(sig):
        return False
    try:
        return ed25519.verify(bytes.fromhex(pinned_key), body(record), bytes.fromhex(sig))
    except (ValueError, TypeError):
        return False


def create_checkpoint(
    *,
    witness_signer: PQSigner,
    session_id: str,
    close_hash: str,
    record_count: int,
    timestamp: str | None = None,
) -> dict[str, Any]:
    """Create an independent PQ-signed checkpoint binding session_id, close_hash, and record_count."""
    if not isinstance(witness_signer, PQSigner) or witness_signer.algorithm not in PQ_ALGORITHMS:
        raise ValueError("checkpoint requires a PQ witness signer (ML-DSA-65 or ML-DSA-87)")
    if not isinstance(session_id, str) or not session_id:
        raise ValueError("session_id must be a non-empty string")
    if not isinstance(close_hash, str) or not _HEX64_LOWER.fullmatch(close_hash):
        raise ValueError("close_hash must be a 64-character lowercase SHA-256 hex digest")
    if type(record_count) is not int or record_count < 2:
        raise ValueError("record_count must be an integer >= 2")
    ts = timestamp or dt.datetime.now(dt.timezone.utc).isoformat(timespec="microseconds")
    if not isinstance(ts, str) or not ts.strip():
        raise ValueError("timestamp must be a non-empty ISO-8601 UTC string")
    raw_ts = ts[:-1] + "+00:00" if ts.endswith("Z") else ts
    parsed_ts = dt.datetime.fromisoformat(raw_ts)
    if parsed_ts.tzinfo is None:
        raise ValueError("timestamp must include timezone offset")
    cp: dict[str, Any] = {
        "format": PQ_CHECKPOINT_FORMAT,
        "purpose": "checkpoint",
        "session_id": session_id,
        "close_hash": close_hash,
        "record_count": record_count,
        "timestamp": ts,
        "algorithm": witness_signer.algorithm,
        "key_id": witness_signer.key_id,
    }
    cp["sig"] = b64url_encode(witness_signer.sign(body(cp), context=pq_context("checkpoint")))
    return cp


_CHECKPOINT_FIELDS = frozenset((
    "format",
    "purpose",
    "session_id",
    "close_hash",
    "record_count",
    "timestamp",
    "algorithm",
    "key_id",
    "sig",
))


def verify_checkpoint_doc(
    checkpoint: Any,
    *,
    trusted_witnesses: Any,
    session_id: str | None,
    close_hash: str | None,
    record_count: int,
    self_key_id: str | None = None,
) -> list[tuple[str, str]]:
    """Verify an independent PQ signed checkpoint against pinned witness trust keys/keyring."""
    if not isinstance(checkpoint, dict):
        return [("anchor_malformed", "checkpoint is not a JSON object")]
    if set(checkpoint) != _CHECKPOINT_FIELDS:
        return [("anchor_malformed", "checkpoint has missing or unexpected fields")]
    if checkpoint.get("format") != PQ_CHECKPOINT_FORMAT or checkpoint.get("purpose") != "checkpoint":
        return [("anchor_malformed", "checkpoint format or purpose is invalid")]
    if not isinstance(checkpoint.get("session_id"), str) or not checkpoint["session_id"]:
        return [("anchor_malformed", "checkpoint session_id invalid")]
    if not isinstance(checkpoint.get("close_hash"), str) or not _HEX64_LOWER.fullmatch(checkpoint["close_hash"]):
        return [("anchor_malformed", "checkpoint close_hash invalid")]
    if type(checkpoint.get("record_count")) is not int or checkpoint["record_count"] < 2:
        return [("anchor_malformed", "checkpoint record_count invalid")]
    if not isinstance(checkpoint.get("timestamp"), str) or not checkpoint["timestamp"].strip():
        return [("anchor_malformed", "checkpoint timestamp invalid")]
    try:
        raw_ts = checkpoint["timestamp"][:-1] + "+00:00" if checkpoint["timestamp"].endswith("Z") else checkpoint["timestamp"]
        if dt.datetime.fromisoformat(raw_ts).tzinfo is None:
            raise ValueError("missing tz")
    except ValueError:
        return [("anchor_malformed", "checkpoint timestamp is not valid ISO-8601 UTC")]
    if not is_valid_key_id(checkpoint.get("key_id")):
        return [("anchor_malformed", "checkpoint key_id invalid")]

    if self_key_id is not None and checkpoint["key_id"] == self_key_id:
        return [("anchor_key_mismatch", "checkpoint witness key must be independent from the receipt signer")]

    # Resolve witness key from keyring-v1, single trust key string, or dict mapping name -> trust key.
    witness_key: str | None = None
    witness_status: str | None = None
    kid = checkpoint["key_id"]
    if isinstance(trusted_witnesses, str):
        if trust_algorithm(trusted_witnesses) in PQ_ALGORITHMS:
            _, _, tw_kid = parse_trust_key(trusted_witnesses)
            if tw_kid == kid:
                witness_key, witness_status = trusted_witnesses, "active"
    elif is_keyring(trusted_witnesses):
        entry = trusted_witnesses["keys"].get(kid)
        if isinstance(entry, dict):
            witness_key = entry.get("public_key")
            witness_status = entry.get("status")
    elif isinstance(trusted_witnesses, dict):
        for val in trusted_witnesses.values():
            if isinstance(val, str) and trust_algorithm(val) in PQ_ALGORITHMS:
                _, _, tw_kid = parse_trust_key(val)
                if tw_kid == kid:
                    witness_key, witness_status = val, "active"
                    break
            elif isinstance(val, dict):
                pub = val.get("public_key")
                status = val.get("status", "active")
                if isinstance(pub, str) and status in _SAFE_STATUSES and trust_algorithm(pub) in PQ_ALGORITHMS:
                    _, _, tw_kid = parse_trust_key(pub)
                    if tw_kid == kid:
                        witness_key, witness_status = pub, status
                        break

    out: list[tuple[str, str]] = []
    if witness_key is None:
        return [("anchor_untrusted_log", f"checkpoint witness key_id {kid} is not pinned")]
    if witness_status == "revoked":
        out.append(("key_revoked", f"checkpoint witness key_id {kid} is revoked"))

    try:
        sig_ok = signature_valid(
            checkpoint,
            witness_key,
            expected_purpose="checkpoint",
            allowed_formats=(PQ_CHECKPOINT_FORMAT,),
        )
    except PQUnavailable as exc:
        return [("unsupported_crypto", str(exc))]
    if not sig_ok:
        out.append(("anchor_bad_signature", "checkpoint signature does not verify against witness key"))

    if session_id is None or checkpoint["session_id"] != session_id:
        out.append(("anchor_checkpoint_invalid", "checkpoint session_id does not match receipt"))
    if close_hash is None or checkpoint["close_hash"] != close_hash:
        out.append(("anchor_mismatch", "checkpoint close_hash does not match receipt"))
    if checkpoint["record_count"] != record_count:
        out.append(("anchor_checkpoint_invalid", f"checkpoint record_count {checkpoint['record_count']} != {record_count}"))
    return out
