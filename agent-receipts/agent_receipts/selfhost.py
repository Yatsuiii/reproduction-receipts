"""Private outcome verification and pre-execution delegation service. No model API or telemetry is used."""
from __future__ import annotations

import argparse
import datetime as dt
import hmac
import json
import os
import re
import secrets
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import contextmanager
from pathlib import Path

from . import Signer, ed25519, seal, sha256_json
from .canon import canonical
from .delegation import SAFE_ID, evaluate_delegation
from .pqc import (
    LEGACY_ALGORITHM,
    PQ_ALGORITHMS,
    PQ_ALGORITHM,
    PQ_OUTCOME_FORMAT,
    PQ_REVOCATIONS_FORMAT,
    PQ_ROOT_ALGORITHM,
    PQSigner,
    PQUnavailable,
    _reject_json_constant,
    _unique_pairs,
    build_keyring,
    is_keyring,
    is_valid_key_id,
    load_keyring,
    make_keyring_entry,
    resolve_trust,
    signature_valid,
    trust_algorithm,
)

FORMAT = "agent-receipts/outcome-v1"
REVOCATIONS_FORMAT = "agent-receipts/revocations-v1"
VERIFIABLE_FORMATS = frozenset((FORMAT, REVOCATIONS_FORMAT, PQ_OUTCOME_FORMAT, PQ_REVOCATIONS_FORMAT))
ID = re.compile(r"^[A-Za-z0-9_:/.-]{1,128}$")
MAX_SOURCE_BYTES = 4 * 1024 * 1024
MAX_REQUEST_BYTES = 64 * 1024
PQ_MAX_REQUEST_BYTES = 128 * 1024  # accommodates bounded five-record PQ delegation chains
MAX_ATTEMPTS = 4
SAFE_RECORD_ID = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
PENDING_TTL_SECONDS = 30.0
INFLIGHT_WAIT_SECONDS = 8.0
MISSING = object()


class ServiceError(Exception):
    def __init__(self, status, code):
        self.status, self.code = status, code


def now():
    return dt.datetime.now(dt.timezone.utc)


def iso_utc(ts: dt.datetime) -> str:
    return ts.astimezone(dt.timezone.utc).isoformat(timespec="microseconds")


def load_json(path, max_bytes=MAX_SOURCE_BYTES):
    with Path(path).open("rb") as f:
        raw = f.read(max_bytes + 1)
    if len(raw) > max_bytes:
        raise ValueError("source exceeds size limit")
    return json.loads(raw, parse_constant=_reject_json_constant, object_pairs_hook=_unique_pairs)


def private_file(path, text):
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text + "\n")


def _atomic_private_write(path: Path, text: str) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp." + secrets.token_hex(4))
    fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text + "\n")
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def initialize(home: Path, demo=False, *, algorithm=PQ_ALGORITHM):
    if algorithm not in (PQ_ALGORITHM, PQ_ROOT_ALGORITHM, LEGACY_ALGORITHM):
        raise ValueError("unknown signing algorithm")
    signer = PQSigner.generate(algorithm=algorithm) if algorithm in PQ_ALGORITHMS else Signer.generate_legacy_ed25519()
    home.mkdir(parents=True, exist_ok=True, mode=0o700)
    if (home / "config.json").exists():
        raise FileExistsError("existing configuration; refusing to overwrite")
    for name in ("submit.token", "admin.token"):
        private_file(home / name, secrets.token_urlsafe(32))
    private_file(home / "evidence.key", signer.key_file_text())
    private_file(home / "evidence.pub", signer.trust_key)
    if algorithm in PQ_ALGORITHMS:
        keys_dir = home / "keys"
        keys_dir.mkdir(exist_ok=True, mode=0o700)
        private_file(keys_dir / f"{signer.key_id}.key", signer.key_file_text())
        kid, entry = make_keyring_entry(actor="service", trust_key=signer.trust_key, status="active")
        private_file(home / "keyring.json", json.dumps(build_keyring({kid: entry}), indent=2))
    cfg = {"monthly_limit": 10000, "workflows": {}, "require_pq_delegation": algorithm in PQ_ALGORITHMS}
    if demo:
        cfg["workflows"] = {
            "cancel_subscription": {
                "source": {"kind": "snapshot", "file": "demo-subscriptions.json"},
                "fields": {
                    "status": {"pointer": "/status", "equals": "cancelled"},
                    "next_shipment": {"pointer": "/next_shipment", "equals": False},
                },
            },
            "refund": {
                "source": {"kind": "snapshot", "file": "demo-refunds.json"},
                "fields": {
                    "status": {"pointer": "/status", "equals": "posted"},
                    "amount_cents": {"pointer": "/amount_cents"},
                },
            },
            "order_update": {
                "source": {"kind": "snapshot", "file": "demo-orders.json"},
                "fields": {"shipping_postcode": {"pointer": "/shipping_postcode"}},
            },
        }
        for name, value in {
            "demo-subscriptions.json": {
                "sub-001": {"status": "cancelled", "next_shipment": False},
                "sub-002": {"status": "cancelled", "next_shipment": True},
            },
            "demo-refunds.json": {
                "refund-001": {"status": "posted", "amount_cents": 2400},
                "refund-002": {"status": "pending", "amount_cents": 2400},
            },
            "demo-orders.json": {"order-001": {"shipping_postcode": "10001"}},
        }.items():
            private_file(home / name, json.dumps(value, indent=2))
    private_file(home / "config.json", json.dumps(cfg, indent=2))


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, "redirect refused", headers, fp)


def pointer(value, path):
    if path == "":
        return value
    if not isinstance(path, str) or not path.startswith("/"):
        return MISSING
    for part in path[1:].split("/"):
        part = part.replace("~1", "/").replace("~0", "~")
        if isinstance(value, dict):
            if part not in value:
                return MISSING
            value = value[part]
        elif isinstance(value, list) and part.isdecimal() and int(part) < len(value):
            value = value[int(part)]
        else:
            return MISSING
    return value


def validate_rest_source_config(source: dict) -> None:
    """Validate REST connector config at startup (fail fast on bad template or missing bearer_env)."""
    template = source.get("url")
    if not isinstance(template, str) or template.count("{id}") != 1:
        raise ValueError("REST endpoint needs exactly one {id} placeholder")
    prefix = urllib.parse.urlsplit(template)
    if (
        "{id}" in prefix.netloc
        or not prefix.hostname
        or prefix.username
        or prefix.password
        or prefix.fragment
        or prefix.scheme not in ("https", "http")
    ):
        raise ValueError("invalid REST destination")
    if prefix.scheme == "http" and prefix.hostname not in ("localhost", "127.0.0.1", "::1"):
        raise ValueError("non-loopback REST connectors require HTTPS")
    if "record_pointer" in source and not isinstance(source["record_pointer"], str):
        raise ValueError("record_pointer must be a string")
    bearer_env = source.get("bearer_env")
    if bearer_env is not None:
        if not isinstance(bearer_env, str) or not bearer_env.strip():
            raise ValueError("bearer_env must be a non-empty environment variable name")
        if not os.environ.get(bearer_env, "").strip():
            raise ValueError(f"missing required environment variable for REST connector: {bearer_env}")


def read_source(home, source, record_id):
    kind = source["kind"]
    if kind == "snapshot":
        target = (home / source["file"]).resolve()
        if not target.is_relative_to(home.resolve()):
            raise ValueError("snapshot must live inside service data directory")
        obj = load_json(target)
        if not isinstance(obj, dict):
            raise ValueError("snapshot must be a JSON object keyed by record ID")
        return obj.get(record_id, MISSING)
    if kind == "rest":
        # The customer administrator chooses the endpoint; callers cannot pass URLs.
        validate_rest_source_config(source)
        template = source["url"]
        prefix = urllib.parse.urlsplit(template)
        url = template.replace("{id}", urllib.parse.quote(record_id, safe=""))
        dest = urllib.parse.urlsplit(url)
        if (prefix.scheme, prefix.netloc) != (dest.scheme, dest.netloc):
            raise ValueError("record id must not change destination")
        headers = {"Accept": "application/json"}
        if source.get("bearer_env"):
            headers["Authorization"] = "Bearer " + os.environ[source["bearer_env"]]
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
        req = urllib.request.Request(url, headers=headers, method="GET")
        with opener.open(req, timeout=5) as resp:
            raw = resp.read(MAX_SOURCE_BYTES + 1)
        if len(raw) > MAX_SOURCE_BYTES:
            raise ValueError("response exceeds size limit")
        return pointer(
            json.loads(raw, parse_constant=_reject_json_constant, object_pairs_hook=_unique_pairs),
            source.get("record_pointer", ""),
        )
    raise ValueError("unknown source kind")


def compare(home, workflow, record_id, expected):
    try:
        record = read_source(home, workflow["source"], record_id)
    except (OSError, ValueError, KeyError, TypeError, urllib.error.URLError):
        return "inconclusive", [{"reason": "source_unavailable"}]
    if record is MISSING:
        return "inconclusive", [{"reason": "record_not_found"}]
    details = []
    for key, rule in sorted(workflow["fields"].items()):
        wanted = rule["equals"] if "equals" in rule else expected[key]
        actual = pointer(record, rule["pointer"])
        if actual is MISSING:
            status, actual_digest = "inconclusive", None
        else:
            try:
                actual_digest = sha256_json(actual)
                status = "match" if canonical(actual) == canonical(wanted) else "mismatch"
            except (TypeError, ValueError):
                status, actual_digest = "inconclusive", None
        details.append({"field": key, "status": status, "expected_sha256": sha256_json(wanted),
                        "observed_sha256": actual_digest})
    status = "mismatch" if any(x["status"] == "mismatch" for x in details) else (
        "inconclusive" if any(x["status"] == "inconclusive" for x in details) else "match")
    return status, details


def _purpose_for_format(fmt: str | None) -> str | None:
    if fmt == PQ_OUTCOME_FORMAT:
        return "outcome"
    if fmt == PQ_REVOCATIONS_FORMAT:
        return "revocations"
    return None


def signature_ok(receipt, pinned_public_key, *, allowed_formats=VERIFIABLE_FORMATS, expected_purpose=None):
    """Verify an outcome or revocations receipt against a pinned key string or keyring-v1.

    Strictly enforces `allowed_formats` so `outcome-v2` cannot cross-verify as `revocations-v2`
    or vice versa. `PQUnavailable` (RuntimeError) propagates loudly rather than returning False.
    """
    try:
        if not isinstance(receipt, dict):
            return False
        fmt = receipt.get("format")
        if fmt not in allowed_formats or fmt not in VERIFIABLE_FORMATS:
            return False
        if is_keyring(pinned_public_key):
            pub_key, status = resolve_trust(pinned_public_key, actor="service", record=receipt)
            if pub_key is None or status == "revoked":
                return False
        else:
            pub_key = pinned_public_key
        purpose = expected_purpose if expected_purpose is not None else _purpose_for_format(fmt)
        return signature_valid(
            receipt,
            pub_key,
            expected_purpose=purpose,
            allowed_formats=allowed_formats,
        )
    except (KeyError, TypeError, ValueError):
        return False


def _validate_trusted_issuer_entry(issuer_id: str, value, require_pq: bool) -> bool:
    if not isinstance(issuer_id, str) or not SAFE_ID.fullmatch(issuer_id):
        return False
    if isinstance(value, str):
        alg = trust_algorithm(value)
        if alg is None:
            return False
        if require_pq and alg not in PQ_ALGORITHMS:
            return False
        if alg == LEGACY_ALGORITHM and ed25519.is_weak_public_key(bytes.fromhex(value)):
            return False
        return True
    return False


class Store:
    def __init__(self, home, clock=now, lease_ttl_seconds=PENDING_TTL_SECONDS):
        self.home, self.clock = Path(home).resolve(), clock
        self.lease_ttl_seconds = float(lease_ttl_seconds)
        self._inflight_lock = threading.Lock()
        self._key_lock = threading.Lock()
        self._inflight: dict[str, threading.Event] = {}
        cfg = load_json(self.home / "config.json")
        self.limit = cfg["monthly_limit"]
        self.workflows = cfg["workflows"]
        self.trusted_issuers = cfg.get("trusted_issuers", {})
        self.require_pq_delegation = cfg.get("require_pq_delegation", False)
        if type(self.require_pq_delegation) is not bool:
            raise ValueError("require_pq_delegation must be boolean")
        if type(self.limit) is not int or not 1 <= self.limit <= 10_000_000:
            raise ValueError("monthly_limit must be a positive integer up to 10 million")
        if not isinstance(self.workflows, dict):
            raise ValueError("workflows must be an object")
        if is_keyring(self.trusted_issuers):
            load_keyring(self.trusted_issuers)
        elif isinstance(self.trusted_issuers, dict):
            for issuer_id, pubhex in self.trusted_issuers.items():
                if not _validate_trusted_issuer_entry(issuer_id, pubhex, self.require_pq_delegation):
                    raise ValueError(f"invalid trusted_issuer entry: {issuer_id!r}")
        else:
            raise ValueError("trusted_issuers must be an object mapping issuer id to trust key or keyring-v1")
        for key, wf in self.workflows.items():
            if not ID.fullmatch(key) or not isinstance(wf, dict) or not isinstance(wf.get("fields"), dict) or not wf["fields"]:
                raise ValueError("invalid workflow configuration")
            source = wf.get("source")
            if not isinstance(source, dict) or source.get("kind") not in ("snapshot", "rest"):
                raise ValueError(f"invalid source configuration for workflow {key!r}")
            if source["kind"] == "snapshot":
                if not isinstance(source.get("file"), str) or not source["file"].strip():
                    raise ValueError(f"snapshot workflow {key!r} requires a file name")
            else:
                validate_rest_source_config(source)
            req_del = wf.get("require_delegation", False)
            if not isinstance(req_del, bool):
                raise ValueError(f"require_delegation must be a boolean for workflow {key!r}")
            has_issuers = bool(self.trusted_issuers.get("keys")) if is_keyring(self.trusted_issuers) else bool(self.trusted_issuers)
            if req_del and not has_issuers:
                raise ValueError(f"workflow {key!r} requires delegation but trusted_issuers is empty")
            for name, rule in wf["fields"].items():
                if not ID.fullmatch(name) or not isinstance(rule, dict) or not isinstance(rule.get("pointer"), str):
                    raise ValueError("invalid field configuration")
        self.signer = Signer.from_file(self.home / "evidence.key")
        is_pq = self.signer.algorithm in PQ_ALGORITHMS
        self.max_request_bytes = PQ_MAX_REQUEST_BYTES if is_pq else MAX_REQUEST_BYTES
        self.outcome_format = PQ_OUTCOME_FORMAT if is_pq else FORMAT
        self.revocations_format = PQ_REVOCATIONS_FORMAT if is_pq else REVOCATIONS_FORMAT
        # Existing legacy homes retain their key; PQ homes cannot opt into legacy delegation.
        if is_pq and not self.require_pq_delegation:
            raise ValueError("PQ evidence home requires PQ delegation policy")
        if (self.home / "evidence.pub").read_text().strip() != self.signer.trust_key:
            raise ValueError("evidence key mismatch")
        self.keyring_path = self.home / "keyring.json"
        if is_pq:
            if self.keyring_path.exists():
                self.keyring = load_keyring(self.keyring_path)
            else:
                kid, entry = make_keyring_entry(actor="service", trust_key=self.signer.trust_key, status="active")
                self.keyring = build_keyring({kid: entry})
                _atomic_private_write(self.keyring_path, json.dumps(self.keyring, indent=2))
            if self.signer.key_id not in self.keyring["keys"]:
                raise ValueError("active evidence key is missing from keyring")
        else:
            self.keyring = None
        self.submit_token = (self.home / "submit.token").read_text().strip()
        self.admin_token = (self.home / "admin.token").read_text().strip()
        if min(len(self.submit_token), len(self.admin_token)) < 32 or self.submit_token == self.admin_token:
            raise ValueError("invalid service tokens")
        self.db = self.home / "receipts.sqlite"
        with self.connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
            CREATE TABLE IF NOT EXISTS actions (
                action_id TEXT PRIMARY KEY,
                fingerprint TEXT NOT NULL,
                request TEXT NOT NULL,
                month TEXT NOT NULL,
                created TEXT NOT NULL,
                state TEXT NOT NULL DEFAULT 'finalized',
                reserved_attempts INTEGER NOT NULL DEFAULT 1,
                lease_token TEXT,
                lease_expires TEXT
            );
            CREATE INDEX IF NOT EXISTS actions_month ON actions(month);
            CREATE TABLE IF NOT EXISTS receipts (
                action_id TEXT NOT NULL REFERENCES actions(action_id),
                attempt INTEGER NOT NULL,
                created TEXT NOT NULL,
                status TEXT NOT NULL,
                evidence TEXT NOT NULL,
                PRIMARY KEY (action_id, attempt)
            );
            CREATE INDEX IF NOT EXISTS receipts_status ON receipts(status, created);
            CREATE TABLE IF NOT EXISTS revocations (
                mandate_id TEXT PRIMARY KEY,
                revoked_at TEXT NOT NULL,
                reason TEXT NOT NULL
            );
            """)
            # Migrate preview-1 SQLite databases idempotently without losing existing rows.
            cols = {r["name"] for r in db.execute("PRAGMA table_info(actions)")}
            if "state" not in cols:
                db.execute("ALTER TABLE actions ADD COLUMN state TEXT NOT NULL DEFAULT 'finalized'")
            if "reserved_attempts" not in cols:
                db.execute("ALTER TABLE actions ADD COLUMN reserved_attempts INTEGER NOT NULL DEFAULT 1")
                db.execute("""
                    UPDATE actions SET reserved_attempts = MAX(
                        1,
                        COALESCE((SELECT MAX(attempt) FROM receipts WHERE receipts.action_id = actions.action_id), 1)
                    )
                """)
            if "lease_token" not in cols:
                db.execute("ALTER TABLE actions ADD COLUMN lease_token TEXT")
            if "lease_expires" not in cols:
                db.execute("ALTER TABLE actions ADD COLUMN lease_expires TEXT")
        try:
            os.chmod(self.db, 0o600)
        except OSError:
            pass

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.db, timeout=15)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA busy_timeout=15000")
        try:
            with db:
                yield db
        finally:
            db.close()

    def rotate_key(self, *, algorithm: str = PQ_ALGORITHM, reason: str = "scheduled_rotation") -> dict:
        """Rotate the active PQ signing key while marking the previous key `verify_only`.

        Historical receipts signed under prior `verify_only` keys continue verifying cleanly.
        """
        if self.signer.algorithm not in PQ_ALGORITHMS:
            raise ServiceError(400, "key_rotation_requires_pq_home")
        if algorithm not in PQ_ALGORITHMS:
            raise ServiceError(400, "unsupported_algorithm")
        if not isinstance(reason, str) or not 1 <= len(reason.strip()) <= 256:
            raise ServiceError(400, "invalid_reason")
        with self._key_lock:
            new_signer = PQSigner.generate(algorithm=algorithm)
            ts = iso_utc(self.clock())
            old_kid = self.signer.key_id
            keys_dir = self.home / "keys"
            keys_dir.mkdir(exist_ok=True, mode=0o700)
            key_path = keys_dir / f"{new_signer.key_id}.key"
            if not key_path.exists():
                private_file(key_path, new_signer.key_file_text())
            new_keys = {k: dict(v) for k, v in self.keyring["keys"].items()}
            for kid, entry in new_keys.items():
                if entry.get("status") == "active":
                    entry["status"] = "verify_only"
                    entry["not_after"] = ts
                    entry["reason"] = reason.strip()
            new_kid, new_entry = make_keyring_entry(
                actor="service",
                trust_key=new_signer.trust_key,
                status="active",
                not_before=ts,
            )
            new_keys[new_kid] = new_entry
            new_ring = build_keyring(new_keys)
            _atomic_private_write(self.keyring_path, json.dumps(new_ring, indent=2))
            _atomic_private_write(self.home / "evidence.key", new_signer.key_file_text())
            _atomic_private_write(self.home / "evidence.pub", new_signer.trust_key)
            self.keyring = new_ring
            self.signer = new_signer
            return {
                "old_key_id": old_kid,
                "new_key_id": new_kid,
                "algorithm": new_signer.algorithm,
                "public_key": new_signer.trust_key,
                "rotated_at": ts,
                "reason": reason.strip(),
            }

    def revoke_key(self, key_id: str, reason: str = "key_compromised") -> dict:
        """Mark a PQ signing key as `revoked` in the service keyring."""
        if self.keyring is None:
            raise ServiceError(400, "key_revocation_requires_pq_home")
        if not is_valid_key_id(key_id):
            raise ServiceError(400, "invalid_key_id")
        if not isinstance(reason, str) or not 1 <= len(reason.strip()) <= 256:
            raise ServiceError(400, "invalid_reason")
        with self._key_lock:
            if key_id not in self.keyring["keys"]:
                raise ServiceError(404, "unknown_key_id")
            ts = iso_utc(self.clock())
            new_keys = {k: dict(v) for k, v in self.keyring["keys"].items()}
            entry = new_keys[key_id]
            already = entry.get("status") == "revoked"
            if not already:
                entry["status"] = "revoked"
                entry["revoked_at"] = ts
                entry["reason"] = reason.strip()
                new_ring = build_keyring(new_keys)
                _atomic_private_write(self.keyring_path, json.dumps(new_ring, indent=2))
                self.keyring = new_ring
            return {
                "key_id": key_id,
                "status": "revoked",
                "revoked_at": entry["revoked_at"],
                "reason": entry.get("reason"),
                "already_revoked": already,
            }

    def verify_evidence(self, receipt: dict, *, allowed_formats=None) -> dict:
        """Verify an outcome/revocations receipt against the service keyring (or legacy pubkey)."""
        allowed = allowed_formats if allowed_formats is not None else (self.outcome_format,)
        if self.keyring is not None:
            pub_key, status = resolve_trust(self.keyring, actor="service", record=receipt)
            if pub_key is None:
                return {"valid": False, "code": "untrusted_key", "key_status": None}
            if status == "revoked":
                return {"valid": False, "code": "key_revoked", "key_status": "revoked"}
            ok = signature_ok(receipt, pub_key, allowed_formats=allowed)
            return {"valid": ok, "code": "ok" if ok else "bad_signature", "key_status": status}
        ok = signature_ok(receipt, self.signer.trust_key, allowed_formats=allowed)
        return {"valid": ok, "code": "ok" if ok else "bad_signature", "key_status": "active"}

    def _register_inflight(self, action_id: str) -> threading.Event:
        with self._inflight_lock:
            ev = threading.Event()
            self._inflight[action_id] = ev
            return ev

    def _release_inflight(self, action_id: str, ev: threading.Event | None) -> None:
        if ev is None:
            return
        with self._inflight_lock:
            if self._inflight.get(action_id) is ev:
                self._inflight.pop(action_id, None)
            ev.set()

    def _wait_inflight(self, action_id: str, deadline: float) -> None:
        with self._inflight_lock:
            ev = self._inflight.get(action_id)
        remaining = max(0.0, deadline - time.monotonic())
        if remaining <= 0:
            return
        if ev is not None:
            ev.wait(timeout=min(remaining, 0.5))
        else:
            time.sleep(min(remaining, 0.05))

    def validate(self, req):
        required = {"action_id", "workflow", "record_id", "expected"}
        optional = {"delegation"}
        if not isinstance(req, dict) or not required.issubset(req) or not set(req).issubset(required | optional):
            raise ServiceError(400, "invalid_request")
        for key in ("action_id", "workflow", "record_id"):
            if not isinstance(req[key], str) or not ID.fullmatch(req[key]):
                raise ServiceError(400, "invalid_identifier")
        if not SAFE_RECORD_ID.fullmatch(req["record_id"]):
            raise ServiceError(400, "invalid_record_identifier")
        if req["workflow"] not in self.workflows:
            raise ServiceError(400, "unknown_workflow")
        wf = self.workflows[req["workflow"]]
        dynamic = {key for key, rule in wf["fields"].items() if "equals" not in rule}
        if not isinstance(req["expected"], dict) or set(req["expected"]) != dynamic:
            raise ServiceError(400, "expected_fields_do_not_match_workflow")
        if "delegation" in req:
            del_obj = req["delegation"]
            if not isinstance(del_obj, dict) or not set(del_obj).issubset({"actor", "mandate", "chain"}):
                raise ServiceError(400, "invalid_delegation_envelope")
            if "chain" in del_obj and not isinstance(del_obj["chain"], list):
                raise ServiceError(400, "invalid_delegation_envelope")
        try:
            if len(canonical(req)) > self.max_request_bytes:
                raise ServiceError(413, "request_too_large")
        except (TypeError, ValueError):
            raise ServiceError(400, "invalid_json_values")
        return wf

    def usage(self, db=None):
        if db is None:
            with self.connect() as conn:
                return self.usage(conn)
        month = self.clock().strftime("%Y-%m")
        used = db.execute("SELECT count(*) FROM actions WHERE month=?", (month,)).fetchone()[0]
        return {"month_utc": month, "used": used, "limit": self.limit,
                "remaining": max(0, self.limit - used),
                "warning": used * 5 >= self.limit * 4, "limit_reached": used >= self.limit}

    def revoke_mandate(self, mandate_id: str, reason: str = "revoked_by_admin") -> dict:
        if not isinstance(mandate_id, str) or not SAFE_ID.fullmatch(mandate_id):
            raise ServiceError(400, "invalid_identifier")
        if not isinstance(reason, str) or not 1 <= len(reason.strip()) <= 256:
            raise ServiceError(400, "invalid_reason")
        revoked_at = iso_utc(self.clock())
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute("SELECT mandate_id, revoked_at, reason FROM revocations WHERE mandate_id=?", (mandate_id,)).fetchone()
            if existing:
                return {"mandate_id": existing["mandate_id"], "revoked_at": existing["revoked_at"],
                        "reason": existing["reason"], "already_revoked": True}
            db.execute("INSERT INTO revocations VALUES (?, ?, ?)", (mandate_id, revoked_at, reason.strip()))
            return {"mandate_id": mandate_id, "revoked_at": revoked_at, "reason": reason.strip(), "already_revoked": False}

    def revocations_snapshot(self) -> dict:
        with self.connect() as db:
            rows = db.execute("SELECT mandate_id, revoked_at, reason FROM revocations ORDER BY revoked_at, mandate_id").fetchall()
        items = [{"mandate_id": r["mandate_id"], "revoked_at": r["revoked_at"], "reason": r["reason"]} for r in rows]
        with self._key_lock:
            return seal(
                {"format": self.revocations_format, "as_of": iso_utc(self.clock()), "revocations": items},
                self.signer,
            )

    def _revoked_id_set(self) -> set[str]:
        with self.connect() as db:
            return {r["mandate_id"] for r in db.execute("SELECT mandate_id FROM revocations")}

    def _reserve_check(self, req: dict):
        """Phase 1 (short write tx, zero network I/O): reserve new action, reclaim expired lease, or return cached receipt."""
        wf = self.validate(req)
        fingerprint = sha256_json(req)
        wait_deadline = time.monotonic() + INFLIGHT_WAIT_SECONDS

        while True:
            ts = self.clock()
            ts_iso = iso_utc(ts)
            lease_exp = iso_utc(ts + dt.timedelta(seconds=self.lease_ttl_seconds))
            with self.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                row = db.execute("SELECT * FROM actions WHERE action_id=?", (req["action_id"],)).fetchone()
                if row:
                    if row["fingerprint"] != fingerprint:
                        raise ServiceError(409, "action_id_conflict")
                    previous = db.execute(
                        "SELECT evidence FROM receipts WHERE action_id=? ORDER BY attempt DESC LIMIT 1",
                        (req["action_id"],),
                    ).fetchone()
                    if previous is not None:
                        return {
                            "done": True,
                            "result": {
                                "receipt": json.loads(previous["evidence"], parse_constant=_reject_json_constant, object_pairs_hook=_unique_pairs),
                                "reused": True,
                                "usage": self.usage(db),
                            },
                        }
                    if row["state"] == "finalized":
                        raise ServiceError(500, "missing_finalized_receipt")
                    # Initial attempt is pending (no committed receipt yet): reclaim if lease expired, else wait briefly.
                    if not row["lease_expires"] or row["lease_expires"] <= ts_iso:
                        lease_token = secrets.token_hex(16)
                        db.execute(
                            "UPDATE actions SET lease_token=?, lease_expires=? WHERE action_id=?",
                            (lease_token, lease_exp, req["action_id"]),
                        )
                        return {"done": False, "req": req, "wf": wf, "lease_token": lease_token}
                    should_wait = time.monotonic() < wait_deadline
                else:
                    usage = self.usage(db)
                    if usage["limit_reached"]:
                        raise ServiceError(429, "monthly_action_limit_reached")
                    lease_token = secrets.token_hex(16)
                    db.execute(
                        "INSERT INTO actions (action_id, fingerprint, request, month, created, state, reserved_attempts, lease_token, lease_expires) "
                        "VALUES (?, ?, ?, ?, ?, 'pending', 1, ?, ?)",
                        (req["action_id"], fingerprint, canonical(req).decode(), usage["month_utc"], ts_iso, lease_token, lease_exp),
                    )
                    return {"done": False, "req": req, "wf": wf, "lease_token": lease_token}

            if not should_wait:
                raise ServiceError(409, "action_in_progress")
            self._wait_inflight(req["action_id"], wait_deadline)

    def _reserve_recheck(self, action_id: str):
        """Phase 1 for recheck (short write tx, zero network I/O): atomically bound attempts <= MAX_ATTEMPTS."""
        if not isinstance(action_id, str) or not ID.fullmatch(action_id):
            raise ServiceError(400, "invalid_identifier")
        ts = self.clock()
        ts_iso = iso_utc(ts)
        lease_exp = iso_utc(ts + dt.timedelta(seconds=self.lease_ttl_seconds))
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM actions WHERE action_id=?", (action_id,)).fetchone()
            if not row:
                raise ServiceError(404, "unknown_action")
            req = json.loads(row["request"], parse_constant=_reject_json_constant, object_pairs_hook=_unique_pairs)
            wf = self.validate(req)
            if row["state"] == "pending":
                if row["lease_expires"] and row["lease_expires"] > ts_iso:
                    raise ServiceError(409, "action_in_progress")
                # Recover crashed pending attempt without consuming an additional attempt slot.
                lease_token = secrets.token_hex(16)
                db.execute("UPDATE actions SET lease_token=?, lease_expires=? WHERE action_id=?",
                           (lease_token, lease_exp, action_id))
                return {"done": False, "req": req, "wf": wf, "lease_token": lease_token}
            committed = db.execute("SELECT COALESCE(max(attempt), 0) FROM receipts WHERE action_id=?", (action_id,)).fetchone()[0]
            current_reserved = max(row["reserved_attempts"], committed)
            if current_reserved >= MAX_ATTEMPTS:
                raise ServiceError(429, "recheck_limit_reached")
            lease_token = secrets.token_hex(16)
            db.execute(
                "UPDATE actions SET state='pending', reserved_attempts=?, lease_token=?, lease_expires=? WHERE action_id=?",
                (current_reserved + 1, lease_token, lease_exp, action_id),
            )
            return {"done": False, "req": req, "wf": wf, "lease_token": lease_token}

    def _finalize(self, req: dict, wf: dict, lease_token: str, status: str, details: list, auth_evidence: dict | None):
        """Phase 3 (short write tx): verify fencing lease_token, seal receipt, commit atomically."""
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT state, lease_token FROM actions WHERE action_id=?", (req["action_id"],)).fetchone()
            if not row or row["state"] != "pending" or row["lease_token"] != lease_token:
                raise ServiceError(409, "reservation_superseded")
            prev = db.execute(
                "SELECT attempt, evidence FROM receipts WHERE action_id=? ORDER BY attempt DESC LIMIT 1",
                (req["action_id"],),
            ).fetchone()
            attempt = (prev["attempt"] if prev else 0) + 1
            prev_obj = (
                json.loads(prev["evidence"], parse_constant=_reject_json_constant, object_pairs_hook=_unique_pairs)
                if prev else None
            )
            payload = {
                "format": self.outcome_format,
                "action_id": req["action_id"],
                "workflow": req["workflow"],
                "record_id_sha256": sha256_json(req["record_id"]),
                "request_sha256": sha256_json(req),
                "workflow_sha256": sha256_json(wf),
                "attempt": attempt,
                "previous_receipt_sha256": sha256_json(prev_obj) if prev_obj is not None else None,
                "checked_at": iso_utc(self.clock()),
                "status": status,
                "checks": details,
            }
            if auth_evidence is not None:
                payload["authorization"] = auth_evidence
            with self._key_lock:
                receipt = seal(payload, self.signer)
            db.execute(
                "INSERT INTO receipts VALUES (?, ?, ?, ?, ?)",
                (req["action_id"], attempt, receipt["checked_at"], status, canonical(receipt).decode()),
            )
            db.execute(
                "UPDATE actions SET state='finalized', reserved_attempts=?, lease_token=NULL, lease_expires=NULL WHERE action_id=?",
                (attempt, req["action_id"]),
            )
            return {"receipt": receipt, "reused": False, "usage": self.usage(db)}

    def run(self, req=None, recheck=None, _before_finalize=None):
        """Bounded, crash-safe 3-phase execution:
        1. Reserve/check quota in SQLite (short write tx, zero network I/O).
        2. Evaluate pre-execution delegation gate and (if allowed) reconcile destination state outside any DB lock.
        3. Finalize and sign portable evidence in SQLite guarded by fencing lease_token.
        """
        reserved = self._reserve_recheck(recheck) if recheck is not None else self._reserve_check(req)
        if reserved["done"]:
            return reserved["result"]

        active_req = reserved["req"]
        wf = reserved["wf"]
        lease_token = reserved["lease_token"]
        ev = self._register_inflight(active_req["action_id"])
        try:
            # Phase 2a: Pre-execution delegation / authorization check (outside DB write lock).
            auth_evidence = None
            requires_del = bool(wf.get("require_delegation", False))
            has_del = "delegation" in active_req
            if requires_del or has_del:
                del_env = active_req.get("delegation") or {}
                auth_evidence = evaluate_delegation(
                    actor=del_env.get("actor"),
                    workflow=active_req["workflow"],
                    record_id=active_req["record_id"],
                    expected=active_req["expected"],
                    mandate=del_env.get("mandate"),
                    chain=del_env.get("chain"),
                    trusted_issuers=self.trusted_issuers,
                    revoked_ids=self._revoked_id_set(),
                    now=self.clock(),
                    require_pq=self.require_pq_delegation,
                )
            # Phase 2b: Destination-system reconciliation ONLY if authorized (zero external I/O on denial).
            if auth_evidence is not None and auth_evidence["decision"] != "authorized":
                status, details = "denied", [{"reason": "authorization_denied", "codes": auth_evidence["reasons"]}]
            else:
                status, details = compare(self.home, wf, active_req["record_id"], active_req["expected"])

            if _before_finalize is not None:
                _before_finalize(active_req["action_id"], lease_token)

            return self._finalize(active_req, wf, lease_token, status, details, auth_evidence)
        finally:
            self._release_inflight(active_req["action_id"], ev)

    def report(self, days=7, limit=100, offset=0):
        cutoff = iso_utc(self.clock() - dt.timedelta(days=days))
        with self.connect() as db:
            query = """
                SELECT r.action_id,r.status,r.created,r.evidence FROM receipts r
                JOIN (SELECT action_id,max(attempt) AS latest FROM receipts GROUP BY action_id) m
                ON r.action_id=m.action_id AND r.attempt=m.latest WHERE r.created>=?
            """
            counts = {row["status"]: row["n"] for row in db.execute(
                f"SELECT status,count(*) AS n FROM ({query}) GROUP BY status", (cutoff,))}
            exceptions = []
            for row in db.execute(query + " AND r.status<>'match' ORDER BY r.created DESC,r.action_id LIMIT ? OFFSET ?",
                                  (cutoff, limit, offset)):
                receipt = json.loads(row["evidence"], parse_constant=_reject_json_constant, object_pairs_hook=_unique_pairs)
                ver = self.verify_evidence(receipt, allowed_formats=(self.outcome_format,))
                item = {
                    "action_id": row["action_id"],
                    "checked_at": row["created"],
                    "status": row["status"],
                    "workflow": receipt["workflow"],
                    "checks": receipt["checks"],
                    "signature_valid": ver["valid"],
                    "signature_code": ver["code"],
                }
                if "authorization" in receipt:
                    item["authorization"] = {
                        "decision": receipt["authorization"]["decision"],
                        "reasons": receipt["authorization"]["reasons"],
                        "actor": receipt["authorization"]["actor"],
                        "issuer": receipt["authorization"]["issuer"],
                        "mandate_id": receipt["authorization"]["mandate_id"],
                    }
                exceptions.append(item)
            total_exc = sum(v for k, v in counts.items() if k != "match")
            return {"days": days, "usage": self.usage(db), "counts": counts,
                    "exceptions": exceptions, "total_exceptions": total_exc,
                    "offset": offset, "limit": limit}

    def history(self, action_id):
        with self.connect() as db:
            rows = db.execute("SELECT evidence FROM receipts WHERE action_id=? ORDER BY attempt", (action_id,)).fetchall()
            if not rows:
                raise ServiceError(404, "unknown_action")
            return [json.loads(row["evidence"], parse_constant=_reject_json_constant, object_pairs_hook=_unique_pairs) for row in rows]


def create_app(home=None, clock=now):
    from fastapi import FastAPI, Query, Request
    from fastapi.responses import HTMLResponse, JSONResponse
    # With postponed annotations, FastAPI needs Request in module globals.
    globals()["Request"] = Request
    app = FastAPI(title="Agent Receipts", docs_url=None, redoc_url=None, openapi_url=None)
    store = Store(Path(home or os.environ.get("AR_HOME", "./receipt-data")), clock=clock)

    @app.exception_handler(ServiceError)
    async def handle_error(request, exc):
        return JSONResponse({"error": exc.code}, status_code=exc.status)

    def auth(request, admin=False):
        raw = request.headers.get("authorization", "")
        token = raw[7:] if raw.startswith("Bearer ") else ""
        ok = hmac.compare_digest(token.encode(), store.admin_token.encode())
        if not admin:
            ok |= hmac.compare_digest(token.encode(), store.submit_token.encode())
        if not ok:
            raise ServiceError(401, "unauthorized")

    async def parse(request):
        data = bytearray()
        async for chunk in request.stream():
            data.extend(chunk)
            if len(data) > store.max_request_bytes:
                raise ServiceError(413, "request_too_large")
        try:
            return json.loads(data, parse_constant=_reject_json_constant, object_pairs_hook=_unique_pairs)
        except (ValueError, UnicodeError):
            raise ServiceError(400, "invalid_json")

    @app.get("/health")
    def health():
        return {"status": "ok"}

    @app.post("/api/checks")
    async def check(request: Request):
        from starlette.concurrency import run_in_threadpool
        auth(request)
        req = await parse(request)
        return await run_in_threadpool(store.run, req)

    @app.post("/api/rechecks")
    async def recheck(request: Request):
        from starlette.concurrency import run_in_threadpool
        auth(request, admin=True)
        req = await parse(request)
        if not isinstance(req, dict) or set(req) != {"action_id"}:
            raise ServiceError(400, "invalid_request")
        return await run_in_threadpool(store.run, recheck=req["action_id"])

    @app.post("/api/revocations")
    async def revoke(request: Request):
        from starlette.concurrency import run_in_threadpool
        auth(request, admin=True)
        req = await parse(request)
        if not isinstance(req, dict) or "mandate_id" not in req or not set(req).issubset({"mandate_id", "reason"}):
            raise ServiceError(400, "invalid_request")
        return await run_in_threadpool(store.revoke_mandate, req["mandate_id"], req.get("reason", "revoked_by_admin"))

    @app.get("/api/revocations")
    def list_revocations(request: Request):
        auth(request, admin=True)
        return store.revocations_snapshot()

    @app.get("/api/report")
    def report(request: Request, days: int = Query(7, ge=1, le=365),
               limit: int = Query(100, ge=1, le=500), offset: int = Query(0, ge=0)):
        auth(request, admin=True)
        return store.report(days, limit, offset)

    @app.get("/api/history")
    def history(request: Request, action_id: str):
        auth(request, admin=True)
        return {"receipts": store.history(action_id)}

    @app.get("/api/public-key")
    def key(request: Request):
        auth(request, admin=True)
        out = {"public_key": store.signer.trust_key, "algorithm": store.signer.algorithm}
        if store.signer.key_id:
            out["key_id"] = store.signer.key_id
        return out

    @app.get("/api/keyring")
    def keyring(request: Request):
        auth(request, admin=True)
        if store.keyring is None:
            raise ServiceError(400, "keyring_requires_pq_home")
        return store.keyring

    @app.post("/api/keys/rotate")
    async def rotate(request: Request):
        from starlette.concurrency import run_in_threadpool
        auth(request, admin=True)
        req = await parse(request)
        if not isinstance(req, dict) or not set(req).issubset({"algorithm", "reason"}):
            raise ServiceError(400, "invalid_request")
        return await run_in_threadpool(
            store.rotate_key,
            algorithm=req.get("algorithm", PQ_ALGORITHM),
            reason=req.get("reason", "scheduled_rotation"),
        )

    @app.post("/api/keys/revoke")
    async def revoke_key_route(request: Request):
        from starlette.concurrency import run_in_threadpool
        auth(request, admin=True)
        req = await parse(request)
        if not isinstance(req, dict) or "key_id" not in req or not set(req).issubset({"key_id", "reason"}):
            raise ServiceError(400, "invalid_request")
        return await run_in_threadpool(
            store.revoke_key,
            req["key_id"],
            req.get("reason", "key_compromised"),
        )

    @app.get("/", response_class=HTMLResponse)
    def dashboard():
        return HTMLResponse(DASHBOARD, headers={"Cache-Control": "no-store", "Content-Security-Policy":
            "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; connect-src 'self'; base-uri 'none'; frame-ancestors 'none'"})

    return app


DASHBOARD = """<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Agent Receipts</title>
<style>body{font:16px system-ui;color:#151515;background:#f3f3f3;margin:0}main{max-width:980px;margin:5vh auto;padding:24px}
h1{font-size:2rem;font-weight:650}h2{font-size:1.25rem}section{background:white;border:1px solid #ddd;border-radius:8px;padding:20px;margin:20px 0}
input,button{font:inherit;padding:8px 10px;border:1px solid #aaa;border-radius:4px}button{background:#222;color:white;cursor:pointer}button.sm{font-size:.82rem;padding:4px 8px;margin-right:4px}input{max-width:60%;vertical-align:middle}
.summary{font-size:1.15rem}table{width:100%;border-collapse:collapse;table-layout:fixed;overflow-wrap:anywhere}td,th{text-align:left;padding:10px;border-bottom:1px solid #ddd}th{font-size:.85rem;color:#555}.muted{color:#555}</style>
<main><h1>Agent Receipts</h1><p class="muted">Private verification report · data stays in this deployment</p>
<section><label for="token">Admin token</label><br><input id="token" type="password" autocomplete="off"> <button id="load">Load report</button><p id="message" role="status"></p></section>
<section><h2>Last 7 days</h2><p class="summary" id="usage">No report loaded.</p><p id="counts"></p></section>
<section><h2>Exceptions</h2><p id="range"></p><table><thead><tr><th>Action</th><th>Workflow</th><th>Status</th><th>Fields / reasons</th><th>Checked (UTC)</th><th>Tools</th></tr></thead><tbody id="rows"></tbody></table>
<button id="prev" disabled>Previous</button> <button id="next" disabled>Next</button></section></main>
<script>let offset=0;const get=id=>document.getElementById(id);
function hdr(){return {Authorization:'Bearer '+get('token').value};}
async function downloadReceipt(actionId){const res=await fetch('/api/history?action_id='+encodeURIComponent(actionId),{headers:hdr(),cache:'no-store'});if(!res.ok)throw Error('History unavailable ('+res.status+')');const d=await res.json();const latest=d.receipts[d.receipts.length-1];const blob=new Blob([JSON.stringify(latest,null,2)],{type:'application/json'});const a=document.createElement('a');a.href=URL.createObjectURL(blob);a.download=actionId+'.receipt.json';a.click();URL.revokeObjectURL(a.href);}
async function triggerRecheck(actionId){get('message').textContent='Rechecking '+actionId+'...';const res=await fetch('/api/rechecks',{method:'POST',headers:Object.assign({'Content-Type':'application/json'},hdr()),body:JSON.stringify({action_id:actionId})});if(!res.ok)throw Error('Recheck failed ('+res.status+')');await load(false);}
async function load(reset){if(reset)offset=0;get('message').textContent='Loading...';try{
const res=await fetch('/api/report?offset='+offset,{headers:hdr(),cache:'no-store'});
if(!res.ok)throw Error('Report unavailable ('+res.status+')');const d=await res.json();
get('usage').textContent=d.usage.used+' / '+d.usage.limit+' monthly actions'+(d.usage.warning?' · approaching or at limit':'');
get('counts').textContent='Matched: '+(d.counts.match||0)+' · Mismatched: '+(d.counts.mismatch||0)+' · Denied: '+(d.counts.denied||0)+' · Inconclusive: '+(d.counts.inconclusive||0);
get('rows').replaceChildren();for(const item of d.exceptions){const tr=document.createElement('tr');const detail=item.checks.filter(c=>c.status!=='match').map(c=>c.field||(c.codes?c.codes.join(', '):c.reason)).join(', ');for(const v of [item.action_id,item.workflow,item.status+(item.signature_valid?'':' (invalid signature)'),detail,item.checked_at]){const td=document.createElement('td');td.textContent=v;tr.append(td);}const act=document.createElement('td');const dl=document.createElement('button');dl.className='sm';dl.textContent='Receipt';dl.onclick=()=>downloadReceipt(item.action_id).catch(e=>get('message').textContent=e.message);const rc=document.createElement('button');rc.className='sm';rc.textContent='Recheck';rc.onclick=()=>triggerRecheck(item.action_id).catch(e=>get('message').textContent=e.message);act.append(dl,rc);tr.append(act);get('rows').append(tr);}
get('range').textContent=d.total_exceptions?'Showing '+(offset+1)+'-'+Math.min(offset+d.limit,d.total_exceptions)+' of '+d.total_exceptions:'No exceptions in this period.';
get('prev').disabled=offset===0;get('next').disabled=offset+d.limit>=d.total_exceptions;get('message').textContent='Report updated.';
}catch(e){get('message').textContent=e.message;}}
get('load').onclick=()=>load(true);get('prev').onclick=()=>{offset=Math.max(0,offset-100);load(false);};get('next').onclick=()=>{offset+=100;load(false);};
</script></html>"""


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--home", default=os.environ.get("AR_HOME", "./receipt-data"))
    sub = parser.add_subparsers(dest="command", required=True)
    init = sub.add_parser("init")
    init.add_argument("--demo", action="store_true")
    init.add_argument("--algorithm", choices=[PQ_ALGORITHM, PQ_ROOT_ALGORITHM, LEGACY_ALGORITHM], default=PQ_ALGORITHM)
    serve = sub.add_parser("serve")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8765)
    verify = sub.add_parser("verify")
    verify.add_argument("receipt")
    verify.add_argument("--public-key")
    verify.add_argument("--keyring")
    verify.add_argument("--kind", choices=["any", "outcome", "revocations"], default="any")
    args = parser.parse_args()
    home = Path(args.home)
    if args.command == "init":
        initialize(home, args.demo, algorithm=args.algorithm)
        print("Initialized. Keep the tokens and signing key private.")
    elif args.command == "serve":
        import uvicorn
        uvicorn.run(create_app(home), host=args.host, port=args.port, access_log=False)
    elif args.command == "verify":
        try:
            if bool(args.public_key) == bool(args.keyring):
                raise ValueError("pass exactly one of --public-key or --keyring")
            record = load_json(args.receipt)
            pinned = load_keyring(args.keyring) if args.keyring else Path(args.public_key).read_text().strip()
            if args.kind == "outcome":
                allowed = frozenset((FORMAT, PQ_OUTCOME_FORMAT))
            elif args.kind == "revocations":
                allowed = frozenset((REVOCATIONS_FORMAT, PQ_REVOCATIONS_FORMAT))
            else:
                allowed = VERIFIABLE_FORMATS
            valid = signature_ok(record, pinned, allowed_formats=allowed)
        except (OSError, ValueError, PQUnavailable):
            valid = False
        print("VALID" if valid else "INVALID")
        sys.exit(0 if valid else 1)


if __name__ == "__main__":
    main()
