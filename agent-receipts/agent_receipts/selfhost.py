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
from .delegation import SAFE_ID, evaluate_delegation, parse_utc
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


VERDICT_CLASS_MAP = {
    "match": "MATCH",
    "mismatch": "MISMATCH",
    "denied": "DENIED",
    "inconclusive": "UNKNOWN",
    "unknown": "UNKNOWN",
}
DEFAULT_REST_TIMEOUT_SECONDS = 5.0
MAX_REST_TIMEOUT_SECONDS = 30.0


class ServiceError(Exception):
    def __init__(self, status, code):
        self.status, self.code = status, code


class ActiveKeyRevokedError(RuntimeError):
    """Raised when the service refuses to sign because its active key is revoked."""

    status = 503
    code = "active_key_revoked"

    def __init__(self, key_id: str | None = None, message: str | None = None):
        self.key_id = key_id
        detail = message or (
            f"active signing key {key_id!r} is revoked; refusing to sign until rotated"
            if key_id
            else "active signing key is revoked; refusing to sign until rotated"
        )
        super().__init__(detail)


def verdict_class_for_status(status: str) -> str:
    return VERDICT_CLASS_MAP.get(status, "UNKNOWN")


def _validate_version_value(value, *, label: str = "expected_min_version"):
    if type(value) is int and value >= 0:
        return ("int", value)
    if isinstance(value, str):
        try:
            return ("ts", parse_utc(value))
        except ValueError as exc:
            raise ValueError(f"{label} string must be an ISO-8601 timestamp with timezone") from exc
    raise ValueError(f"{label} must be a non-negative integer or ISO-8601 timestamp with timezone")


def _is_valid_field_or_pointer(value) -> bool:
    if not isinstance(value, str) or not value:
        return False
    return value.startswith("/") or bool(ID.fullmatch(value))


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
    if "timeout_seconds" in source:
        timeout = source["timeout_seconds"]
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not (0 < timeout <= MAX_REST_TIMEOUT_SECONDS):
            raise ValueError(f"timeout_seconds must be a number in (0, {MAX_REST_TIMEOUT_SECONDS}]")
    bearer_env = source.get("bearer_env")
    if bearer_env is not None:
        if not isinstance(bearer_env, str) or not bearer_env.strip():
            raise ValueError("bearer_env must be a non-empty environment variable name")
        if not os.environ.get(bearer_env, "").strip():
            raise ValueError(f"missing required environment variable for REST connector: {bearer_env}")


class SourceConfigError(ValueError):
    """Raised when a workflow source configuration is invalid or unsupported."""


def read_source(home, source, record_id):
    if not isinstance(source, dict) or "kind" not in source:
        raise SourceConfigError("source config must be a dict containing 'kind'")
    kind = source["kind"]
    if kind == "snapshot":
        if not isinstance(source.get("file"), str) or not source["file"].strip():
            raise SourceConfigError("snapshot source requires non-empty 'file' field")
        target = (home / source["file"]).resolve()
        if not target.is_relative_to(home.resolve()):
            raise SourceConfigError("snapshot must live inside service data directory")
        obj = load_json(target)
        if not isinstance(obj, dict):
            raise ValueError("snapshot must be a JSON object keyed by record ID")
        return obj.get(record_id, MISSING)
    if kind == "rest":
        if not isinstance(source.get("url"), str) or not source["url"].strip():
            raise SourceConfigError("rest source requires non-empty 'url' field")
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
        timeout = float(source.get("timeout_seconds", DEFAULT_REST_TIMEOUT_SECONDS))
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read(MAX_SOURCE_BYTES + 1)
        if len(raw) > MAX_SOURCE_BYTES:
            raise ValueError("response exceeds size limit")
        return pointer(
            json.loads(raw, parse_constant=_reject_json_constant, object_pairs_hook=_unique_pairs),
            source.get("record_pointer", ""),
        )
    raise SourceConfigError(f"unknown source kind: {kind!r}")


def _pointer_covered_keys(workflow: dict) -> set[str]:
    covered: set[str] = set()
    pointers = [rule.get("pointer", "") for rule in workflow["fields"].values()]
    for extra_key in ("version_pointer", "attempt_count_pointer"):
        if isinstance(workflow.get(extra_key), str):
            pointers.append(workflow[extra_key])
    for ptr in pointers:
        if ptr.startswith("/"):
            head = ptr[1:].split("/", 1)[0].replace("~1", "/").replace("~0", "~")
            if head:
                covered.add(head)
    ignored = workflow.get("ignored_fields") or []
    if isinstance(ignored, list):
        covered.update(k for k in ignored if isinstance(k, str))
    return covered


def _safe_digest(value):
    try:
        return sha256_json(value)
    except (TypeError, ValueError):
        return None


_ALLOWED_FIELD_TYPES = frozenset(("str", "int", "float", "bool", "list", "dict", "non_empty"))


def _matches_field_type(value, expected_type: str) -> bool:
    if expected_type == "str":
        return isinstance(value, str)
    if expected_type == "non_empty":
        return isinstance(value, str) and bool(value.strip())
    if expected_type == "int":
        return type(value) is int
    if expected_type == "float":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if expected_type == "bool":
        return type(value) is bool
    if expected_type == "list":
        return isinstance(value, list)
    if expected_type == "dict":
        return isinstance(value, dict)
    return False


def _normalize_artifacts(raw) -> dict[str, str | None] | None:
    if isinstance(raw, dict):
        out: dict[str, str | None] = {}
        for k, v in raw.items():
            if not isinstance(k, str) or not k:
                return None
            if v is None:
                out[k] = None
            elif isinstance(v, str):
                out[k] = v.lower()
            elif isinstance(v, dict) and (v.get("sha256") is None or isinstance(v.get("sha256"), str)):
                out[k] = v.get("sha256").lower() if isinstance(v.get("sha256"), str) else None
            else:
                return None
        return out
    if isinstance(raw, list):
        out = {}
        for item in raw:
            if isinstance(item, str) and item:
                out[item] = None
            elif isinstance(item, dict):
                name = item.get("name") or item.get("path")
                digest = item.get("sha256")
                if not isinstance(name, str) or not name or (digest is not None and not isinstance(digest, str)):
                    return None
                out[name] = digest.lower() if isinstance(digest, str) else None
            else:
                return None
        return out
    return None


def compare(
    home,
    workflow,
    record_id,
    expected,
    *,
    required_fields: list[str] | None = None,
    expected_min_version=None,
    expected_attempt_count: int | None = None,
    claimed_args: dict | None = None,
    expected_artifacts=None,
):
    try:
        record = read_source(home, workflow["source"], record_id)
    except SourceConfigError as exc:
        return "inconclusive", [{"reason": "invalid_source_config", "detail": str(exc)}]
    except TimeoutError:
        return "inconclusive", [{"reason": "source_timeout"}]
    except urllib.error.HTTPError as exc:
        code = getattr(exc, "code", None)
        if code == 429:
            return "inconclusive", [{"reason": "upstream_rate_limited", "http_status": 429}]
        if code in (502, 503, 504):
            return "inconclusive", [{"reason": "upstream_transient_5xx", "http_status": code}]
        if code in (401, 403):
            return "inconclusive", [{"reason": "source_auth_error", "http_status": code}]
        return "inconclusive", [{"reason": "source_unavailable", "http_status": code}]
    except urllib.error.URLError as exc:
        if isinstance(getattr(exc, "reason", None), TimeoutError):
            return "inconclusive", [{"reason": "source_timeout"}]
        return "inconclusive", [{"reason": "source_unavailable"}]
    except (OSError, ValueError, KeyError, TypeError):
        return "inconclusive", [{"reason": "source_unavailable"}]
    if record is MISSING:
        return "inconclusive", [{"reason": "record_not_found"}]
    details = []
    strict_fields = bool(workflow.get("strict_fields", False))

    # 1. Reconcile all configured destination fields without short-circuiting on top-level status.
    for key, rule in sorted(workflow["fields"].items()):
        wanted = rule["equals"] if "equals" in rule else expected[key]
        allow_null = bool(rule.get("allow_null", False)) or ("equals" in rule and rule["equals"] is None)
        actual = pointer(record, rule["pointer"])
        reason = None
        if actual is MISSING:
            status, actual_digest, reason = "inconclusive", None, "partial_readback_missing_field"
        elif actual is None and not allow_null and wanted is not None:
            status, actual_digest, reason = "inconclusive", sha256_json(None), "partial_readback_null_field"
        else:
            try:
                actual_digest = sha256_json(actual)
                status = "match" if canonical(actual) == canonical(wanted) else "mismatch"
            except (TypeError, ValueError):
                status, actual_digest, reason = "inconclusive", None, "observed_value_invalid"
        item = {
            "field": key,
            "status": status,
            "expected_sha256": _safe_digest(wanted),
            "observed_sha256": actual_digest,
        }
        if reason is not None:
            item["reason"] = reason
        details.append(item)

    # 2. Flag any expected field that is not configured in workflow readback (never false match).
    for extra_key in sorted(k for k in expected if k not in workflow["fields"]):
        details.append({
            "field": extra_key,
            "status": "inconclusive",
            "reason": "unconfigured_expected_field",
            "expected_sha256": _safe_digest(expected[extra_key]),
            "observed_sha256": None,
        })

    # 3. Enforce required_fields completeness (workflow profile + per-request requirements).
    req_fields: list[str] = []
    for src in (workflow.get("required_fields") or [], required_fields or []):
        for entry in src:
            if entry not in req_fields:
                req_fields.append(entry)
    for req_field in req_fields:
        if req_field.startswith("/"):
            ptr = req_field
            label = req_field
        elif req_field in workflow["fields"]:
            ptr = workflow["fields"][req_field]["pointer"]
            label = req_field
        else:
            ptr = "/" + req_field.replace("~", "~0").replace("/", "~1")
            label = req_field
        actual = pointer(record, ptr)
        if actual is MISSING:
            details.append({
                "field": label,
                "status": "inconclusive",
                "reason": "required_field_missing",
                "expected_sha256": None,
                "observed_sha256": None,
            })
        elif actual is None:
            details.append({
                "field": label,
                "status": "inconclusive",
                "reason": "required_field_null",
                "expected_sha256": None,
                "observed_sha256": sha256_json(None),
            })

    # 4. In strict_fields mode, abstain when authoritative record exposes unconfigured fields.
    if strict_fields and isinstance(record, dict):
        covered = _pointer_covered_keys(workflow)
        for rec_key in sorted(record):
            if rec_key not in covered:
                details.append({
                    "field": rec_key,
                    "status": "inconclusive",
                    "reason": "unconfigured_record_field",
                    "expected_sha256": None,
                    "observed_sha256": _safe_digest(record[rec_key]),
                })

    # 5. Version / timestamp monotonicity check (stale readback detection).
    if expected_min_version is not None:
        v_ptr = workflow.get("version_pointer")
        if not isinstance(v_ptr, str) or not v_ptr:
            details.append({
                "field": "_version",
                "status": "inconclusive",
                "reason": "version_pointer_unconfigured",
                "expected_sha256": _safe_digest(expected_min_version),
                "observed_sha256": None,
            })
        else:
            obs_ver = pointer(record, v_ptr)
            if obs_ver is MISSING or obs_ver is None:
                details.append({
                    "field": "_version",
                    "status": "inconclusive",
                    "reason": "version_unavailable",
                    "expected_sha256": _safe_digest(expected_min_version),
                    "observed_sha256": None if obs_ver is MISSING else sha256_json(None),
                })
            else:
                try:
                    exp_kind, exp_val = _validate_version_value(expected_min_version, label="expected_min_version")
                    obs_kind, obs_val = _validate_version_value(obs_ver, label="observed_version")
                except ValueError:
                    details.append({
                        "field": "_version",
                        "status": "inconclusive",
                        "reason": "version_invalid",
                        "expected_sha256": _safe_digest(expected_min_version),
                        "observed_sha256": _safe_digest(obs_ver),
                    })
                else:
                    if exp_kind != obs_kind:
                        details.append({
                            "field": "_version",
                            "status": "inconclusive",
                            "reason": "version_invalid",
                            "expected_sha256": _safe_digest(expected_min_version),
                            "observed_sha256": _safe_digest(obs_ver),
                        })
                    elif obs_val < exp_val:
                        details.append({
                            "field": "_version",
                            "status": "mismatch",
                            "reason": "version_regression",
                            "expected_sha256": _safe_digest(expected_min_version),
                            "observed_sha256": _safe_digest(obs_ver),
                        })
                    else:
                        details.append({
                            "field": "_version",
                            "status": "match",
                            "expected_sha256": _safe_digest(expected_min_version),
                            "observed_sha256": _safe_digest(obs_ver),
                        })

    # 6. Duplicate retry / non-idempotent side-effect count reconciliation.
    count_ptr = workflow.get("attempt_count_pointer")
    if count_ptr is not None or expected_attempt_count is not None:
        want_count = 1 if expected_attempt_count is None else expected_attempt_count
        if not isinstance(count_ptr, str) or not count_ptr:
            details.append({
                "field": "_attempt_count",
                "status": "inconclusive",
                "reason": "attempt_count_unconfigured",
                "expected_sha256": _safe_digest(want_count),
                "observed_sha256": None,
            })
        else:
            obs_count = pointer(record, count_ptr)
            if obs_count is MISSING or type(obs_count) is not int or obs_count < 0:
                details.append({
                    "field": "_attempt_count",
                    "status": "inconclusive",
                    "reason": "attempt_count_unavailable",
                    "expected_sha256": _safe_digest(want_count),
                    "observed_sha256": None if obs_count is MISSING else _safe_digest(obs_count),
                })
            elif obs_count != want_count:
                details.append({
                    "field": "_attempt_count",
                    "status": "mismatch",
                    "reason": "duplicate_side_effect_detected" if obs_count > want_count else "attempt_count_mismatch",
                    "expected_sha256": _safe_digest(want_count),
                    "observed_sha256": _safe_digest(obs_count),
                })
            else:
                details.append({
                    "field": "_attempt_count",
                    "status": "match",
                    "expected_sha256": _safe_digest(want_count),
                    "observed_sha256": _safe_digest(obs_count),
                })

    # 7. Uniform field_types enforcement across workflows (rejects wrong types, e.g. stringified int or empty required string).
    field_types = workflow.get("field_types")
    if isinstance(field_types, dict):
        for fname, ftype in sorted(field_types.items()):
            if fname.startswith("/"):
                ptr = fname
            elif fname in workflow["fields"]:
                ptr = workflow["fields"][fname]["pointer"]
            else:
                ptr = "/" + fname.replace("~", "~0").replace("/", "~1")
            obs_val = pointer(record, ptr)
            if obs_val is MISSING:
                continue
            if not _matches_field_type(obs_val, ftype):
                details.append({
                    "field": fname,
                    "status": "mismatch",
                    "reason": "schema_type_mismatch",
                    "expected_type": ftype,
                    "expected_sha256": _safe_digest(ftype),
                    "observed_sha256": _safe_digest(obs_val),
                })

    # 8. Intent-vs-execution claimed_args divergence detection.
    if claimed_args is not None:
        args_ptr = workflow.get("args_pointer")
        if not isinstance(args_ptr, str) or not args_ptr:
            details.append({
                "field": "_claimed_args",
                "status": "inconclusive",
                "reason": "args_evidence_missing",
                "expected_sha256": _safe_digest(claimed_args),
                "observed_sha256": None,
            })
        else:
            obs_args = pointer(record, args_ptr)
            if obs_args is MISSING or not isinstance(obs_args, dict):
                details.append({
                    "field": "_claimed_args",
                    "status": "inconclusive",
                    "reason": "args_evidence_missing",
                    "expected_sha256": _safe_digest(claimed_args),
                    "observed_sha256": None if obs_args is MISSING else _safe_digest(obs_args),
                })
            elif canonical(obs_args) != canonical(claimed_args):
                details.append({
                    "field": "_claimed_args",
                    "status": "mismatch",
                    "reason": "args_divergence",
                    "expected_sha256": _safe_digest(claimed_args),
                    "observed_sha256": _safe_digest(obs_args),
                })
            else:
                details.append({
                    "field": "_claimed_args",
                    "status": "match",
                    "expected_sha256": _safe_digest(claimed_args),
                    "observed_sha256": _safe_digest(obs_args),
                })

    # 9. Expected artifact manifest / digest verification.
    if expected_artifacts is not None:
        exp_map = _normalize_artifacts(expected_artifacts)
        art_ptr = workflow.get("artifacts_pointer")
        if exp_map is None:
            details.append({
                "field": "_artifacts",
                "status": "inconclusive",
                "reason": "artifact_evidence_missing",
                "expected_sha256": _safe_digest(expected_artifacts),
                "observed_sha256": None,
            })
        elif not isinstance(art_ptr, str) or not art_ptr:
            details.append({
                "field": "_artifacts",
                "status": "inconclusive",
                "reason": "artifact_evidence_missing",
                "expected_sha256": _safe_digest(exp_map),
                "observed_sha256": None,
            })
        else:
            obs_raw = pointer(record, art_ptr)
            obs_map = _normalize_artifacts(obs_raw) if obs_raw is not MISSING else None
            if obs_map is None:
                details.append({
                    "field": "_artifacts",
                    "status": "inconclusive",
                    "reason": "artifact_evidence_missing",
                    "expected_sha256": _safe_digest(exp_map),
                    "observed_sha256": None,
                })
            else:
                for art_name, exp_sha in sorted(exp_map.items()):
                    if art_name not in obs_map:
                        details.append({
                            "field": f"_artifact:{art_name}",
                            "status": "mismatch",
                            "reason": "artifact_missing",
                            "expected_sha256": exp_sha,
                            "observed_sha256": None,
                        })
                    elif exp_sha is not None and obs_map[art_name] != exp_sha:
                        details.append({
                            "field": f"_artifact:{art_name}",
                            "status": "mismatch",
                            "reason": "artifact_digest_mismatch",
                            "expected_sha256": exp_sha,
                            "observed_sha256": obs_map[art_name],
                        })
                    else:
                        details.append({
                            "field": f"_artifact:{art_name}",
                            "status": "match",
                            "expected_sha256": exp_sha,
                            "observed_sha256": obs_map[art_name],
                        })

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
        self._key_lock = threading.RLock()
        self._inflight: dict[str, threading.Event] = {}
        cfg = load_json(self.home / "config.json")
        self.limit = cfg["monthly_limit"]
        self.workflows = cfg["workflows"]
        self.trusted_issuers = cfg.get("trusted_issuers", {})
        self.require_pq_delegation = cfg.get("require_pq_delegation", False)
        self.tenant_id = cfg.get("tenant_id")
        if self.tenant_id is not None and (not isinstance(self.tenant_id, str) or not SAFE_ID.fullmatch(self.tenant_id)):
            raise ValueError("tenant_id must be a valid identifier string")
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
                if "allow_null" in rule and type(rule["allow_null"]) is not bool:
                    raise ValueError(f"allow_null must be boolean for field {name!r} in workflow {key!r}")
            if "required_fields" in wf:
                rf = wf["required_fields"]
                if not isinstance(rf, list) or not all(_is_valid_field_or_pointer(item) for item in rf):
                    raise ValueError(f"invalid required_fields for workflow {key!r}")
            if "ignored_fields" in wf:
                ig = wf["ignored_fields"]
                if not isinstance(ig, list) or not all(isinstance(item, str) and item for item in ig):
                    raise ValueError(f"invalid ignored_fields for workflow {key!r}")
            if "strict_fields" in wf and type(wf["strict_fields"]) is not bool:
                raise ValueError(f"strict_fields must be boolean for workflow {key!r}")
            for opt_ptr in ("version_pointer", "attempt_count_pointer", "args_pointer", "artifacts_pointer"):
                if opt_ptr in wf and (not isinstance(wf[opt_ptr], str) or not wf[opt_ptr].startswith("/")):
                    raise ValueError(f"{opt_ptr} must be a JSON pointer starting with '/' in workflow {key!r}")
            if "field_types" in wf:
                ft = wf["field_types"]
                if not isinstance(ft, dict) or not all(
                    _is_valid_field_or_pointer(fn) and isinstance(ftype, str) and ftype in _ALLOWED_FIELD_TYPES
                    for fn, ftype in ft.items()
                ):
                    raise ValueError(f"invalid field_types in workflow {key!r}")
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
                lease_expires TEXT,
                tenant_id TEXT,
                actor TEXT,
                idempotency_key TEXT,
                call_id TEXT,
                causal_parent_id TEXT,
                seq INTEGER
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
            if "tenant_id" not in cols:
                db.execute("ALTER TABLE actions ADD COLUMN tenant_id TEXT")
            if "actor" not in cols:
                db.execute("ALTER TABLE actions ADD COLUMN actor TEXT")
            if "idempotency_key" not in cols:
                db.execute("ALTER TABLE actions ADD COLUMN idempotency_key TEXT")
            if "call_id" not in cols:
                db.execute("ALTER TABLE actions ADD COLUMN call_id TEXT")
            if "causal_parent_id" not in cols:
                db.execute("ALTER TABLE actions ADD COLUMN causal_parent_id TEXT")
            if "seq" not in cols:
                db.execute("ALTER TABLE actions ADD COLUMN seq INTEGER")
            db.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS actions_idempotency_key ON actions(idempotency_key) "
                "WHERE idempotency_key IS NOT NULL"
            )
            db.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS actions_call_id ON actions(call_id) "
                "WHERE call_id IS NOT NULL"
            )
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
        db.execute("PRAGMA synchronous=FULL")
        try:
            with db:
                yield db
        finally:
            db.close()

    def _reload_keyring_locked(self) -> dict | None:
        """Reload keyring.json from disk while holding self._key_lock so cross-process changes are visible."""
        if self.signer.algorithm in PQ_ALGORITHMS and self.keyring_path.exists():
            self.keyring = load_keyring(self.keyring_path)
        return self.keyring

    def _assert_active_key_usable_locked(self) -> None:
        """Fail closed if the active signing key has been revoked or removed from keyring.json."""
        if self.signer.algorithm not in PQ_ALGORITHMS:
            return
        ring = self._reload_keyring_locked()
        if ring is None:
            raise ServiceError(503, "active_key_missing")
        entry = ring["keys"].get(self.signer.key_id)
        if not isinstance(entry, dict) or entry.get("actor") != "service":
            raise ServiceError(503, "active_key_missing")
        if entry.get("status") == "revoked":
            raise ActiveKeyRevokedError(
                key_id=self.signer.key_id,
                message=f"active signing key {self.signer.key_id} is revoked; rotate before signing",
            )

    def _check_tenant(self, tenant_id: str | None) -> None:
        if tenant_id is not None and self.tenant_id is not None and tenant_id != self.tenant_id:
            raise ServiceError(403, "tenant_mismatch")

    def _generate_and_activate_locked(self, *, algorithm: str, reason: str, ts: str, new_keys: dict) -> PQSigner:
        new_signer = PQSigner.generate(algorithm=algorithm)
        keys_dir = self.home / "keys"
        keys_dir.mkdir(exist_ok=True, mode=0o700)
        key_path = keys_dir / f"{new_signer.key_id}.key"
        if not key_path.exists():
            private_file(key_path, new_signer.key_file_text())
        for kid, entry in new_keys.items():
            if entry.get("actor") == "service" and entry.get("status") == "active":
                entry["status"] = "verify_only"
                entry["not_after"] = ts
                entry["reason"] = reason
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
        return new_signer

    def get_keyring_snapshot(self) -> dict:
        if self.keyring is None:
            raise ServiceError(400, "keyring_requires_pq_home")
        with self._key_lock:
            ring = self._reload_keyring_locked()
            return json.loads(json.dumps(ring))

    def rotate_key(
        self,
        *,
        algorithm: str = PQ_ALGORITHM,
        reason: str = "scheduled_rotation",
        tenant_id: str | None = None,
    ) -> dict:
        """Rotate the active PQ signing key while marking the previous service key `verify_only`.

        Historical receipts signed under prior `verify_only` keys continue verifying cleanly.
        Lock order is always `self._key_lock` -> SQLite `BEGIN IMMEDIATE`.
        """
        self._check_tenant(tenant_id)
        if self.signer.algorithm not in PQ_ALGORITHMS:
            raise ServiceError(400, "key_rotation_requires_pq_home")
        if algorithm not in PQ_ALGORITHMS:
            raise ServiceError(400, "unsupported_algorithm")
        if not isinstance(reason, str) or not 1 <= len(reason.strip()) <= 256:
            raise ServiceError(400, "invalid_reason")
        clean_reason = reason.strip()
        with self._key_lock:
            with self.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                ring = self._reload_keyring_locked()
                ts = iso_utc(self.clock())
                old_kid = self.signer.key_id
                new_keys = {k: dict(v) for k, v in ring["keys"].items()}
                new_signer = self._generate_and_activate_locked(
                    algorithm=algorithm,
                    reason=clean_reason,
                    ts=ts,
                    new_keys=new_keys,
                )
                return {
                    "old_key_id": old_kid,
                    "new_key_id": new_signer.key_id,
                    "algorithm": new_signer.algorithm,
                    "public_key": new_signer.trust_key,
                    "rotated_at": ts,
                    "reason": clean_reason,
                }

    def revoke_key(
        self,
        key_id: str,
        reason: str = "key_compromised",
        *,
        auto_rotate: bool = False,
        algorithm: str | None = None,
        tenant_id: str | None = None,
    ) -> dict:
        """Mark a PQ service signing key as `revoked` in the service keyring.

        When `auto_rotate=False` (default), revoking the active key causes all subsequent
        signing operations to fail closed with `ActiveKeyRevokedError` (HTTP 503) until
        an operator rotates. When `auto_rotate=True`, a fresh key is generated and
        activated atomically under the same lock acquisition.
        """
        self._check_tenant(tenant_id)
        if self.keyring is None:
            raise ServiceError(400, "key_revocation_requires_pq_home")
        if not is_valid_key_id(key_id):
            raise ServiceError(400, "invalid_key_id")
        if not isinstance(reason, str) or not 1 <= len(reason.strip()) <= 256:
            raise ServiceError(400, "invalid_reason")
        if type(auto_rotate) is not bool:
            raise ServiceError(400, "invalid_auto_rotate")
        clean_reason = reason.strip()
        target_alg = self.signer.algorithm if algorithm is None else algorithm
        if target_alg not in PQ_ALGORITHMS:
            raise ServiceError(400, "unsupported_algorithm")
        with self._key_lock:
            with self.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                ring = self._reload_keyring_locked()
                if key_id not in ring["keys"]:
                    raise ServiceError(404, "unknown_key_id")
                entry = dict(ring["keys"][key_id])
                if entry.get("actor") != "service":
                    raise ServiceError(403, "cross_actor_key_mutation")
                ts = iso_utc(self.clock())
                new_keys = {k: dict(v) for k, v in ring["keys"].items()}
                entry = new_keys[key_id]
                already = entry.get("status") == "revoked"
                if not already:
                    entry["status"] = "revoked"
                    entry["revoked_at"] = ts
                    entry["reason"] = clean_reason
                has_other_active = any(
                    e.get("actor") == "service" and e.get("status") == "active"
                    for e in new_keys.values()
                )
                result = {
                    "key_id": key_id,
                    "status": "revoked",
                    "revoked_at": entry["revoked_at"],
                    "reason": entry.get("reason"),
                    "already_revoked": already,
                    "auto_rotated": False,
                }
                if auto_rotate and (key_id == self.signer.key_id or not has_other_active):
                    new_signer = self._generate_and_activate_locked(
                        algorithm=target_alg,
                        reason=clean_reason,
                        ts=ts,
                        new_keys=new_keys,
                    )
                    result["auto_rotated"] = True
                    result["new_key_id"] = new_signer.key_id
                    result["algorithm"] = new_signer.algorithm
                    result["public_key"] = new_signer.trust_key
                    result["rotated_at"] = ts
                elif not already:
                    new_ring = build_keyring(new_keys)
                    _atomic_private_write(self.keyring_path, json.dumps(new_ring, indent=2))
                    self.keyring = new_ring
                return result

    def verify_evidence(self, receipt: dict, *, allowed_formats=None) -> dict:
        """Verify an outcome/revocations receipt against the service keyring (or legacy pubkey)."""
        allowed = allowed_formats if allowed_formats is not None else (self.outcome_format,)
        if self.signer.algorithm in PQ_ALGORITHMS:
            with self._key_lock:
                ring = self._reload_keyring_locked()
            pub_key, status = resolve_trust(ring, actor="service", record=receipt)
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
        if isinstance(req, dict) and ("invalid_tool_calls" in req or "parse_error" in req):
            raise ServiceError(400, "invalid_tool_call")
        required = {"action_id", "workflow", "record_id", "expected"}
        optional = {
            "delegation",
            "tenant_id",
            "idempotency_key",
            "required_fields",
            "expected_min_version",
            "expected_attempt_count",
            "claimed_args",
            "expected_artifacts",
            "call_id",
            "causal_parent_id",
            "expected_seq",
        }
        if not isinstance(req, dict) or not required.issubset(req) or not set(req).issubset(required | optional):
            raise ServiceError(400, "invalid_request")
        for key in ("action_id", "workflow", "record_id"):
            if not isinstance(req[key], str) or not ID.fullmatch(req[key]):
                raise ServiceError(400, "invalid_identifier")
        if not SAFE_RECORD_ID.fullmatch(req["record_id"]):
            raise ServiceError(400, "invalid_record_identifier")
        if "tenant_id" in req:
            tid = req["tenant_id"]
            if not isinstance(tid, str) or not SAFE_ID.fullmatch(tid):
                raise ServiceError(400, "invalid_tenant_id")
            self._check_tenant(tid)
        if "idempotency_key" in req:
            ikey = req["idempotency_key"]
            if not isinstance(ikey, str) or not ID.fullmatch(ikey):
                raise ServiceError(400, "invalid_idempotency_key")
        if "call_id" in req:
            cid = req["call_id"]
            if not isinstance(cid, str) or not ID.fullmatch(cid):
                raise ServiceError(400, "invalid_call_id")
        if "causal_parent_id" in req:
            pid = req["causal_parent_id"]
            if not isinstance(pid, str) or not ID.fullmatch(pid):
                raise ServiceError(400, "invalid_causal_parent_id")
        if "expected_seq" in req:
            es = req["expected_seq"]
            if type(es) is not int or es < 0:
                raise ServiceError(400, "invalid_expected_seq")
        if "claimed_args" in req and not isinstance(req["claimed_args"], dict):
            raise ServiceError(400, "invalid_claimed_args")
        if "expected_artifacts" in req and _normalize_artifacts(req["expected_artifacts"]) is None:
            raise ServiceError(400, "invalid_expected_artifacts")
        if "required_fields" in req:
            rf = req["required_fields"]
            if not isinstance(rf, list) or not all(_is_valid_field_or_pointer(item) for item in rf):
                raise ServiceError(400, "invalid_required_fields")
        if "expected_min_version" in req:
            try:
                _validate_version_value(req["expected_min_version"], label="expected_min_version")
            except ValueError:
                raise ServiceError(400, "invalid_expected_min_version")
        if "expected_attempt_count" in req:
            eac = req["expected_attempt_count"]
            if type(eac) is not int or eac < 0:
                raise ServiceError(400, "invalid_expected_attempt_count")
        if req["workflow"] not in self.workflows:
            raise ServiceError(400, "unknown_workflow")
        wf = self.workflows[req["workflow"]]
        static = {key for key, rule in wf["fields"].items() if "equals" in rule}
        dynamic = {key for key, rule in wf["fields"].items() if "equals" not in rule}
        if not isinstance(req["expected"], dict):
            raise ServiceError(400, "expected_fields_do_not_match_workflow")
        expected_keys = set(req["expected"])
        # Reject missing dynamic fields or attempts to override admin-pinned static `equals` fields.
        if not dynamic.issubset(expected_keys) or (expected_keys & static):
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
        with self._key_lock:
            with self.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                self._assert_active_key_usable_locked()
                rows = db.execute("SELECT mandate_id, revoked_at, reason FROM revocations ORDER BY revoked_at, mandate_id").fetchall()
                items = [{"mandate_id": r["mandate_id"], "revoked_at": r["revoked_at"], "reason": r["reason"]} for r in rows]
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
        req_tenant = req.get("tenant_id", self.tenant_id)
        del_env = req.get("delegation") if isinstance(req.get("delegation"), dict) else None
        req_actor = del_env.get("actor") if del_env and isinstance(del_env.get("actor"), str) else None
        req_ikey = req.get("idempotency_key")
        req_call_id = req.get("call_id")
        req_parent_id = req.get("causal_parent_id")
        req_seq = req.get("expected_seq")
        wait_deadline = time.monotonic() + INFLIGHT_WAIT_SECONDS

        while True:
            ts = self.clock()
            ts_iso = iso_utc(ts)
            lease_exp = iso_utc(ts + dt.timedelta(seconds=self.lease_ttl_seconds))
            with self._key_lock:
                with self.connect() as db:
                    db.execute("BEGIN IMMEDIATE")
                    row = db.execute("SELECT * FROM actions WHERE action_id=?", (req["action_id"],)).fetchone()
                    if row:
                        if row["tenant_id"] is not None and row["tenant_id"] != req_tenant:
                            raise ServiceError(403, "cross_tenant_action_id")
                        if row["actor"] is not None and req_actor is not None and row["actor"] != req_actor:
                            raise ServiceError(403, "cross_actor_action_id")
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
                            self._assert_active_key_usable_locked()
                            lease_token = secrets.token_hex(16)
                            db.execute(
                                "UPDATE actions SET lease_token=?, lease_expires=? WHERE action_id=?",
                                (lease_token, lease_exp, req["action_id"]),
                            )
                            return {"done": False, "req": req, "wf": wf, "lease_token": lease_token}
                        should_wait = time.monotonic() < wait_deadline
                    else:
                        if req_ikey is not None:
                            dup_key = db.execute(
                                "SELECT action_id, tenant_id FROM actions WHERE idempotency_key=?",
                                (req_ikey,),
                            ).fetchone()
                            if dup_key is not None:
                                if dup_key["tenant_id"] is not None and dup_key["tenant_id"] != req_tenant:
                                    raise ServiceError(403, "cross_tenant_idempotency_key")
                                raise ServiceError(409, "idempotency_key_conflict")
                        if req_call_id is not None:
                            dup_call = db.execute(
                                "SELECT action_id, tenant_id FROM actions WHERE call_id=?",
                                (req_call_id,),
                            ).fetchone()
                            if dup_call is not None:
                                if dup_call["tenant_id"] is not None and dup_call["tenant_id"] != req_tenant:
                                    raise ServiceError(403, "cross_tenant_call_id")
                                raise ServiceError(409, "duplicate_call_id")
                        if req_parent_id is not None:
                            parent_row = db.execute(
                                "SELECT action_id, tenant_id, seq FROM actions WHERE action_id=?",
                                (req_parent_id,),
                            ).fetchone()
                            if parent_row is None:
                                raise ServiceError(409, "causal_parent_missing")
                            if parent_row["tenant_id"] is not None and parent_row["tenant_id"] != req_tenant:
                                raise ServiceError(403, "cross_tenant_causal_parent")
                            if req_seq is not None and parent_row["seq"] is not None and req_seq <= parent_row["seq"]:
                                raise ServiceError(409, "sequence_regression")
                        elif req_seq is not None:
                            if req_tenant is not None:
                                max_row = db.execute(
                                    "SELECT MAX(seq) AS max_seq FROM actions WHERE tenant_id=?",
                                    (req_tenant,),
                                ).fetchone()
                            else:
                                max_row = db.execute(
                                    "SELECT MAX(seq) AS max_seq FROM actions WHERE tenant_id IS NULL"
                                ).fetchone()
                            max_seq = max_row["max_seq"] if max_row else None
                            if max_seq is not None and req_seq < max_seq:
                                raise ServiceError(409, "sequence_regression")
                        usage = self.usage(db)
                        if usage["limit_reached"]:
                            raise ServiceError(429, "monthly_action_limit_reached")
                        self._assert_active_key_usable_locked()
                        lease_token = secrets.token_hex(16)
                        db.execute(
                            "INSERT INTO actions (action_id, fingerprint, request, month, created, state, reserved_attempts, lease_token, lease_expires, tenant_id, actor, idempotency_key, call_id, causal_parent_id, seq) "
                            "VALUES (?, ?, ?, ?, ?, 'pending', 1, ?, ?, ?, ?, ?, ?, ?, ?)",
                            (req["action_id"], fingerprint, canonical(req).decode(), usage["month_utc"], ts_iso, lease_token, lease_exp, req_tenant, req_actor, req_ikey, req_call_id, req_parent_id, req_seq),
                        )
                        return {"done": False, "req": req, "wf": wf, "lease_token": lease_token}

            if not should_wait:
                raise ServiceError(409, "action_in_progress")
            self._wait_inflight(req["action_id"], wait_deadline)

    def _reserve_recheck(self, action_id: str, *, tenant_id: str | None = None):
        """Phase 1 for recheck (short write tx, zero network I/O): atomically bound attempts <= MAX_ATTEMPTS."""
        self._check_tenant(tenant_id)
        if not isinstance(action_id, str) or not ID.fullmatch(action_id):
            raise ServiceError(400, "invalid_identifier")
        ts = self.clock()
        ts_iso = iso_utc(ts)
        lease_exp = iso_utc(ts + dt.timedelta(seconds=self.lease_ttl_seconds))
        with self._key_lock:
            with self.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                row = db.execute("SELECT * FROM actions WHERE action_id=?", (action_id,)).fetchone()
                if not row:
                    raise ServiceError(404, "unknown_action")
                expected_tenant = tenant_id if tenant_id is not None else self.tenant_id
                if row["tenant_id"] is not None and expected_tenant is not None and row["tenant_id"] != expected_tenant:
                    raise ServiceError(403, "cross_tenant_action_id")
                req = json.loads(row["request"], parse_constant=_reject_json_constant, object_pairs_hook=_unique_pairs)
                wf = self.validate(req)
                if row["state"] == "pending":
                    if row["lease_expires"] and row["lease_expires"] > ts_iso:
                        raise ServiceError(409, "action_in_progress")
                    self._assert_active_key_usable_locked()
                    # Recover crashed pending attempt without consuming an additional attempt slot.
                    lease_token = secrets.token_hex(16)
                    db.execute("UPDATE actions SET lease_token=?, lease_expires=? WHERE action_id=?",
                               (lease_token, lease_exp, action_id))
                    return {"done": False, "req": req, "wf": wf, "lease_token": lease_token}
                committed = db.execute("SELECT COALESCE(max(attempt), 0) FROM receipts WHERE action_id=?", (action_id,)).fetchone()[0]
                current_reserved = max(row["reserved_attempts"], committed)
                if current_reserved >= MAX_ATTEMPTS:
                    raise ServiceError(429, "recheck_limit_reached")
                self._assert_active_key_usable_locked()
                lease_token = secrets.token_hex(16)
                db.execute(
                    "UPDATE actions SET state='pending', reserved_attempts=?, lease_token=?, lease_expires=? WHERE action_id=?",
                    (current_reserved + 1, lease_token, lease_exp, action_id),
                )
                return {"done": False, "req": req, "wf": wf, "lease_token": lease_token}

    def _finalize(self, req: dict, wf: dict, lease_token: str, status: str, details: list, auth_evidence: dict | None):
        """Phase 3 (short write tx): verify fencing lease_token and active key status, seal receipt, commit atomically.

        Lock order is always `self._key_lock` -> SQLite `BEGIN IMMEDIATE`.
        If the active signing key is revoked, rolls back reservation cleanly so ZERO receipts are persisted.
        """
        v_class = verdict_class_for_status(status)
        with self._key_lock:
            with self.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                row = db.execute("SELECT state, lease_token FROM actions WHERE action_id=?", (req["action_id"],)).fetchone()
                if not row or row["state"] != "pending" or row["lease_token"] != lease_token:
                    raise ServiceError(409, "reservation_superseded")
                prev = db.execute(
                    "SELECT attempt, evidence FROM receipts WHERE action_id=? ORDER BY attempt DESC LIMIT 1",
                    (req["action_id"],),
                ).fetchone()
                try:
                    self._assert_active_key_usable_locked()
                except ActiveKeyRevokedError:
                    if prev is None:
                        db.execute("DELETE FROM actions WHERE action_id=? AND lease_token=?", (req["action_id"], lease_token))
                    else:
                        db.execute(
                            "UPDATE actions SET state='finalized', reserved_attempts=?, lease_token=NULL, lease_expires=NULL "
                            "WHERE action_id=? AND lease_token=?",
                            (prev["attempt"], req["action_id"], lease_token),
                        )
                    # Commit cleanup explicitly before re-raising so `with self.connect()` does not roll it back.
                    db.commit()
                    raise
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
                    "verdict_class": v_class,
                    "abstention": v_class == "UNKNOWN",
                    "checks": details,
                }
                if auth_evidence is not None:
                    payload["authorization"] = auth_evidence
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

    def run(self, req=None, recheck=None, _before_finalize=None, *, tenant_id: str | None = None):
        """Bounded, crash-safe 3-phase execution:
        1. Reserve/check quota in SQLite (short write tx, zero network I/O).
        2. Evaluate pre-execution delegation gate and (if allowed) reconcile destination state outside any DB lock.
        3. Finalize and sign portable evidence in SQLite guarded by fencing lease_token and active-key revocation check.
        """
        reserved = self._reserve_recheck(recheck, tenant_id=tenant_id) if recheck is not None else self._reserve_check(req)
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
                status, details = compare(
                    self.home,
                    wf,
                    active_req["record_id"],
                    active_req["expected"],
                    required_fields=active_req.get("required_fields"),
                    expected_min_version=active_req.get("expected_min_version"),
                    expected_attempt_count=active_req.get("expected_attempt_count"),
                    claimed_args=active_req.get("claimed_args"),
                    expected_artifacts=active_req.get("expected_artifacts"),
                )

            if _before_finalize is not None:
                _before_finalize(active_req["action_id"], lease_token)

            return self._finalize(active_req, wf, lease_token, status, details, auth_evidence)
        except ActiveKeyRevokedError:
            raise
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
                v_class = receipt.get("verdict_class") or verdict_class_for_status(row["status"])
                item = {
                    "action_id": row["action_id"],
                    "checked_at": row["created"],
                    "status": row["status"],
                    "verdict_class": v_class,
                    "abstention": bool(receipt.get("abstention", v_class == "UNKNOWN")),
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

    def history(self, action_id, *, tenant_id: str | None = None):
        self._check_tenant(tenant_id)
        with self.connect() as db:
            act = db.execute("SELECT tenant_id FROM actions WHERE action_id=?", (action_id,)).fetchone()
            if act is not None and act["tenant_id"] is not None and tenant_id is not None and act["tenant_id"] != tenant_id:
                raise ServiceError(403, "cross_tenant_action_id")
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

    @app.exception_handler(ActiveKeyRevokedError)
    async def handle_active_key_revoked(request, exc):
        return JSONResponse(
            {"error": exc.code, "key_id": exc.key_id, "detail": str(exc)},
            status_code=exc.status,
        )

    def tenant_from_header(request) -> str | None:
        raw = request.headers.get("x-tenant-id")
        if raw is None or raw == "":
            return None
        if not SAFE_ID.fullmatch(raw):
            raise ServiceError(400, "invalid_tenant_id")
        store._check_tenant(raw)
        return raw

    def auth(request, admin=False):
        raw = request.headers.get("authorization", "")
        token = raw[7:] if raw.startswith("Bearer ") else ""
        ok = hmac.compare_digest(token.encode(), store.admin_token.encode())
        if not admin:
            ok |= hmac.compare_digest(token.encode(), store.submit_token.encode())
        if not ok:
            raise ServiceError(401, "unauthorized")
        return tenant_from_header(request)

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
        hdr_tenant = auth(request)
        req = await parse(request)
        if hdr_tenant is not None and isinstance(req, dict):
            if "tenant_id" in req and req["tenant_id"] != hdr_tenant:
                raise ServiceError(403, "tenant_mismatch")
            req.setdefault("tenant_id", hdr_tenant)
        return await run_in_threadpool(store.run, req)

    @app.post("/api/rechecks")
    async def recheck(request: Request):
        from starlette.concurrency import run_in_threadpool
        hdr_tenant = auth(request, admin=True)
        req = await parse(request)
        if not isinstance(req, dict) or "action_id" not in req or not set(req).issubset({"action_id", "tenant_id"}):
            raise ServiceError(400, "invalid_request")
        tid = req.get("tenant_id", hdr_tenant)
        if hdr_tenant is not None and tid != hdr_tenant:
            raise ServiceError(403, "tenant_mismatch")
        return await run_in_threadpool(store.run, recheck=req["action_id"], tenant_id=tid)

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
        hdr_tenant = auth(request, admin=True)
        return {"receipts": store.history(action_id, tenant_id=hdr_tenant)}

    @app.get("/api/public-key")
    def key(request: Request):
        auth(request, admin=True)
        with store._key_lock:
            out = {"public_key": store.signer.trust_key, "algorithm": store.signer.algorithm}
            if store.signer.key_id:
                out["key_id"] = store.signer.key_id
            return out

    @app.get("/api/keyring")
    def keyring(request: Request):
        auth(request, admin=True)
        return store.get_keyring_snapshot()

    @app.post("/api/keys/rotate")
    async def rotate(request: Request):
        from starlette.concurrency import run_in_threadpool
        hdr_tenant = auth(request, admin=True)
        req = await parse(request)
        if not isinstance(req, dict) or not set(req).issubset({"algorithm", "reason", "tenant_id"}):
            raise ServiceError(400, "invalid_request")
        tid = req.get("tenant_id", hdr_tenant)
        if hdr_tenant is not None and tid != hdr_tenant:
            raise ServiceError(403, "tenant_mismatch")
        return await run_in_threadpool(
            store.rotate_key,
            algorithm=req.get("algorithm", PQ_ALGORITHM),
            reason=req.get("reason", "scheduled_rotation"),
            tenant_id=tid,
        )

    @app.post("/api/keys/revoke")
    async def revoke_key_route(request: Request):
        from starlette.concurrency import run_in_threadpool
        hdr_tenant = auth(request, admin=True)
        req = await parse(request)
        if not isinstance(req, dict) or "key_id" not in req or not set(req).issubset({"key_id", "reason", "auto_rotate", "algorithm", "tenant_id"}):
            raise ServiceError(400, "invalid_request")
        tid = req.get("tenant_id", hdr_tenant)
        if hdr_tenant is not None and tid != hdr_tenant:
            raise ServiceError(403, "tenant_mismatch")
        return await run_in_threadpool(
            store.revoke_key,
            req["key_id"],
            req.get("reason", "key_compromised"),
            auto_rotate=req.get("auto_rotate", False),
            algorithm=req.get("algorithm"),
            tenant_id=tid,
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
