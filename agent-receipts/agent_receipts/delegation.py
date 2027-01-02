"""Pre-execution verifiable delegation and authority checks for Agent Receipts.

Trust boundaries:
- Verifies ML-DSA-65 / ML-DSA-87 (or explicitly permitted legacy Ed25519) mandate signatures
  against administrator-pinned trusted_issuers or keyring-v1, subject identity binding,
  workflow scope, declarative numeric/allowlist/prefix policy limits, UTC validity windows,
  monotonic sub-delegation attenuation, and local revocation.
- Supports ML-DSA-87 root keys delegating to ML-DSA-65 operational keys while rejecting
  classical/PQ mixing and enforcing exact algorithm match against pinned trust entries.
- Does NOT prove the issuer private key was uncompromised, does NOT enforce limits inside
  an external system if an agent bypasses this gate directly, and does NOT constitute
  regulatory compliance or accredited certification.
"""
from __future__ import annotations

import datetime as dt
import math
import re
from typing import Any

from . import seal, sha256_json
from .canon import canonical
from .pqc import (
    LEGACY_ALGORITHM,
    PQ_ALGORITHMS,
    PQ_DELEGATION_FORMAT,
    SignerBase,
    parse_trust_key,
    resolve_trust,
    signature_valid,
    trust_algorithm,
)

DELEGATION_FORMAT = "agent-receipts/delegation-v1"
MAX_CHAIN_DEPTH = 4
SAFE_ID = re.compile(r"^[A-Za-z0-9_:@./-]{1,128}$")
HEX_PUBKEY = re.compile(r"^[0-9a-fA-F]{64}$")
HEX_SIG = re.compile(r"^[0-9a-fA-F]{128}$")


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def parse_utc(value: Any) -> dt.datetime:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("timestamp must be a non-empty ISO-8601 string")
    raw = value[:-1] + "+00:00" if value.endswith("Z") else value
    parsed = dt.datetime.fromisoformat(raw)
    if parsed.tzinfo is None:
        raise ValueError("timestamp must include timezone offset")
    return parsed.astimezone(dt.timezone.utc)


def _validate_constraints(constraints: Any) -> list[str]:
    if not isinstance(constraints, dict):
        return ["constraints must be a dict"]
    allowed_keys = {"max_values", "min_values", "allowed_values", "record_id_prefix"}
    unknown = sorted(set(constraints) - allowed_keys)
    errors: list[str] = []
    if unknown:
        errors.append(f"unknown constraint key(s): {', '.join(unknown)} (allowed: {', '.join(sorted(allowed_keys))})")
    for bound_key in ("max_values", "min_values"):
        if bound_key in constraints:
            mapping = constraints[bound_key]
            if not isinstance(mapping, dict) or not all(isinstance(k, str) and _is_number(v) for k, v in mapping.items()):
                errors.append(f"{bound_key} must map string field names to finite numbers")
    if "allowed_values" in constraints:
        mapping = constraints["allowed_values"]
        if not isinstance(mapping, dict) or not all(isinstance(k, str) and isinstance(v, list) and len(v) > 0 for k, v in mapping.items()):
            errors.append("allowed_values must map string field names to non-empty lists")
        else:
            try:
                for vals in mapping.values():
                    for item in vals:
                        canonical(item)
            except (TypeError, ValueError):
                errors.append("allowed_values contains non-canonical value")
    if "record_id_prefix" in constraints:
        if not isinstance(constraints["record_id_prefix"], str) or not constraints["record_id_prefix"]:
            errors.append("record_id_prefix must be a non-empty string")
    return errors


def issue_mandate(
    *,
    signer: SignerBase,
    mandate_id: str,
    issuer: str,
    subject: str,
    workflows: list[str],
    issued_at: str,
    not_before: str,
    expires_at: str,
    constraints: dict[str, Any] | None = None,
    subject_key: str | None = None,
    parent_mandate_sha256: str | None = None,
) -> dict[str, Any]:
    """Mint a portable mandate; the signer determines the format version.

    ML-DSA-87 root keys may delegate to ML-DSA-65 or ML-DSA-87 subjects; ML-DSA-65 keys
    may delegate to ML-DSA-65 subjects. Mixing classical Ed25519 and PQ is always rejected.
    """
    is_pq = signer.algorithm in PQ_ALGORITHMS
    fmt = PQ_DELEGATION_FORMAT if is_pq else DELEGATION_FORMAT
    norm_constraints = dict(constraints or {})
    constraint_errors = _validate_constraints(norm_constraints)
    if constraint_errors:
        raise ValueError("invalid mandate constraints: " + "; ".join(constraint_errors))
    mandate: dict[str, Any] = {
        "format": fmt,
        "mandate_id": mandate_id,
        "issuer": issuer,
        "subject": subject,
        "workflows": sorted(set(workflows)),
        "constraints": norm_constraints,
        "issued_at": issued_at,
        "not_before": not_before,
        "expires_at": expires_at,
    }
    if subject_key is not None:
        sub_alg = trust_algorithm(subject_key)
        if is_pq:
            if sub_alg not in PQ_ALGORITHMS:
                raise ValueError("PQ delegation subject key must use a PQ algorithm (ML-DSA-65 or ML-DSA-87)")
            if signer.algorithm == "ML-DSA-65" and sub_alg == "ML-DSA-87":
                raise ValueError("ML-DSA-65 issuer cannot delegate to ML-DSA-87 subject key")
            _, raw_sub, _ = parse_trust_key(subject_key)
            mandate["subject_key"] = f"{sub_alg}:{raw_sub.hex()}"
        else:
            if sub_alg != LEGACY_ALGORITHM:
                raise ValueError("delegation subject key must have the same signing algorithm")
            mandate["subject_key"] = subject_key.lower()
    if parent_mandate_sha256 is not None:
        mandate["parent_mandate_sha256"] = parent_mandate_sha256.lower()
    return seal(mandate, signer)


def verify_mandate_signature(mandate: dict[str, Any], expected_key: str) -> bool:
    """Verify mandate signature. `PQUnavailable` (RuntimeError) propagates loudly."""
    try:
        if not isinstance(mandate, dict) or mandate.get("format") not in (DELEGATION_FORMAT, PQ_DELEGATION_FORMAT):
            return False
        return signature_valid(
            mandate,
            expected_key,
            expected_purpose="delegation" if mandate.get("format") == PQ_DELEGATION_FORMAT else None,
            allowed_formats=(DELEGATION_FORMAT, PQ_DELEGATION_FORMAT),
        )
    except (KeyError, TypeError, ValueError):
        return False


def _validate_mandate_shape(mandate: Any) -> list[str]:
    if not isinstance(mandate, dict):
        return ["mandate_malformed"]
    reasons: list[str] = []
    fmt = mandate.get("format")
    if fmt not in (DELEGATION_FORMAT, PQ_DELEGATION_FORMAT):
        reasons.append("mandate_format_invalid")
    if fmt == PQ_DELEGATION_FORMAT and "key" in mandate:
        reasons.append("mandate_malformed")
    for field in ("mandate_id", "issuer", "subject"):
        val = mandate.get(field)
        if not isinstance(val, str) or not SAFE_ID.fullmatch(val):
            reasons.append("mandate_malformed")
    wfs = mandate.get("workflows")
    if not isinstance(wfs, list) or not wfs or not all(isinstance(w, str) and SAFE_ID.fullmatch(w) for w in wfs):
        reasons.append("mandate_malformed")
    constraints = mandate.get("constraints", {})
    if _validate_constraints(constraints):
        reasons.append("mandate_malformed")
    if "subject_key" in mandate:
        sub_alg = trust_algorithm(mandate["subject_key"])
        if fmt == PQ_DELEGATION_FORMAT:
            if sub_alg not in PQ_ALGORITHMS:
                reasons.append("mandate_malformed")
        elif fmt == DELEGATION_FORMAT:
            if sub_alg != LEGACY_ALGORITHM:
                reasons.append("mandate_malformed")
    if "parent_mandate_sha256" in mandate and (
        not isinstance(mandate["parent_mandate_sha256"], str) or not HEX_PUBKEY.fullmatch(mandate["parent_mandate_sha256"])
    ):
        reasons.append("mandate_malformed")
    return sorted(set(reasons))


def _check_window(mandate: dict[str, Any], now: dt.datetime, prefix: str = "") -> list[str]:
    try:
        nb = parse_utc(mandate.get("not_before"))
        ex = parse_utc(mandate.get("expires_at"))
        parse_utc(mandate.get("issued_at"))
    except ValueError:
        return ["mandate_malformed"]
    if nb > ex:
        return ["invalid_validity_window"]
    reasons: list[str] = []
    if now < nb:
        reasons.append(f"{prefix}mandate_not_active")
    if now > ex:
        reasons.append(f"{prefix}mandate_expired")
    return reasons


def _check_attenuation(parent: dict[str, Any], child: dict[str, Any]) -> list[str]:
    """Verify child mandate strictly narrows or equals parent's authority."""
    reasons: list[str] = []
    if not set(child["workflows"]).issubset(set(parent["workflows"])):
        reasons.append("attenuation_violation")
    try:
        p_nb, p_ex = parse_utc(parent["not_before"]), parse_utc(parent["expires_at"])
        c_nb, c_ex = parse_utc(child["not_before"]), parse_utc(child["expires_at"])
        if c_nb < p_nb or c_ex > p_ex:
            reasons.append("attenuation_violation")
    except ValueError:
        reasons.append("mandate_malformed")

    pc = parent.get("constraints", {})
    cc = child.get("constraints", {})

    for k, p_max in pc.get("max_values", {}).items():
        c_max = cc.get("max_values", {}).get(k)
        if not _is_number(c_max) or c_max > p_max:
            reasons.append("attenuation_violation")
    for k, p_min in pc.get("min_values", {}).items():
        c_min = cc.get("min_values", {}).get(k)
        if not _is_number(c_min) or c_min < p_min:
            reasons.append("attenuation_violation")
    for k, p_allowed in pc.get("allowed_values", {}).items():
        c_allowed = cc.get("allowed_values", {}).get(k)
        if not isinstance(c_allowed, list) or not c_allowed:
            reasons.append("attenuation_violation")
        else:
            p_set = {canonical(v) for v in p_allowed}
            c_set = {canonical(v) for v in c_allowed}
            if not c_set.issubset(p_set):
                reasons.append("attenuation_violation")
    if "record_id_prefix" in pc:
        c_pref = cc.get("record_id_prefix")
        if not isinstance(c_pref, str) or not c_pref.startswith(pc["record_id_prefix"]):
            reasons.append("attenuation_violation")
    return sorted(set(reasons))


def _check_policy_limits(mandate: dict[str, Any], record_id: str, expected: dict[str, Any]) -> list[str]:
    reasons: list[str] = []
    constraints = mandate.get("constraints", {})
    if "record_id_prefix" in constraints and not record_id.startswith(constraints["record_id_prefix"]):
        reasons.append("record_scope_violation")
    for field, bound in constraints.get("max_values", {}).items():
        val = expected.get(field)
        if not _is_number(val):
            reasons.append("constraint_field_invalid")
        elif val > bound:
            reasons.append("limit_exceeded")
    for field, bound in constraints.get("min_values", {}).items():
        val = expected.get(field)
        if not _is_number(val):
            reasons.append("constraint_field_invalid")
        elif val < bound:
            reasons.append("limit_exceeded")
    for field, allowed in constraints.get("allowed_values", {}).items():
        if field not in expected:
            reasons.append("constraint_field_invalid")
        else:
            try:
                allowed_canon = {canonical(v) for v in allowed}
                if canonical(expected[field]) not in allowed_canon:
                    reasons.append("value_not_allowed")
            except (TypeError, ValueError):
                reasons.append("constraint_field_invalid")
    return sorted(set(reasons))


def evaluate_delegation(
    *,
    actor: str | None,
    workflow: str,
    record_id: str,
    expected: dict[str, Any],
    mandate: dict[str, Any] | None,
    chain: list[dict[str, Any]] | None,
    trusted_issuers: dict[str, Any],
    revoked_ids: set[str],
    now: dt.datetime,
    require_pq: bool = True,
) -> dict[str, Any]:
    """Fail-closed pre-execution authorization check returning portable signed-ready evidence.

    Defaults to `require_pq=True`. Both ML-DSA-65 and ML-DSA-87 (root -> ML-DSA-65 operational)
    are accepted in PQ delegation chains; classical/PQ mixing is rejected.
    """
    evaluated_at = now.astimezone(dt.timezone.utc).isoformat(timespec="microseconds")
    base = {
        "decision": "denied",
        "reasons": [],
        "actor": actor if isinstance(actor, str) else None,
        "mandate_id": None,
        "mandate_sha256": None,
        "issuer": None,
        "root_issuer": None,
        "chain_mandate_ids": [],
        "chain_sha256s": [],
        "evaluated_at": evaluated_at,
    }
    if not isinstance(actor, str) or not SAFE_ID.fullmatch(actor):
        base["reasons"] = ["actor_missing_or_invalid"]
        return base
    if mandate is None:
        base["reasons"] = ["mandate_missing"]
        return base

    shape_err = _validate_mandate_shape(mandate)
    if shape_err:
        base["reasons"] = shape_err
        return base

    base["mandate_id"] = mandate["mandate_id"]
    base["mandate_sha256"] = sha256_json(mandate)
    base["issuer"] = mandate["issuer"]

    reasons: list[str] = []
    ancestors = list(chain or [])
    has_parent_ref = "parent_mandate_sha256" in mandate

    if has_parent_ref and not ancestors:
        reasons.append("chain_missing")
    elif not has_parent_ref and ancestors:
        reasons.append("unexpected_chain")
    elif len(ancestors) > MAX_CHAIN_DEPTH:
        reasons.append("chain_depth_exceeded")

    full_chain = ancestors + [mandate]
    if require_pq and any(not isinstance(m, dict) or m.get("format") != PQ_DELEGATION_FORMAT for m in full_chain):
        reasons.append("legacy_delegation_disallowed")
    for item in ancestors:
        if _validate_mandate_shape(item):
            reasons.append("ancestor_malformed")
    if isinstance(full_chain[0], dict) and "parent_mandate_sha256" in full_chain[0]:
        reasons.append("chain_missing")
    if reasons:
        base["reasons"] = sorted(set(reasons))
        return base

    base["root_issuer"] = full_chain[0]["issuer"]
    base["chain_mandate_ids"] = [m["mandate_id"] for m in full_chain]
    base["chain_sha256s"] = [sha256_json(m) for m in full_chain]

    # 1. Verify root signature against pinned trusted_issuers (flat map or keyring-v1)
    root = full_chain[0]
    root_key, root_key_status = resolve_trust(trusted_issuers, actor=root["issuer"], record=root)
    if not root_key:
        reasons.append("untrusted_issuer")
    else:
        if root_key_status == "revoked":
            reasons.append("key_revoked")
        if not verify_mandate_signature(root, root_key):
            reasons.append("bad_signature")

    # 2. Verify each ancestor link + monotonic attenuation + revocation + validity window
    for idx, parent in enumerate(full_chain[:-1]):
        child = full_chain[idx + 1]
        if parent.get("format") != child.get("format"):
            reasons.append("mixed_delegation_algorithm")
        if parent.get("format") == PQ_DELEGATION_FORMAT and child.get("format") == PQ_DELEGATION_FORMAT:
            if parent.get("algorithm") == "ML-DSA-65" and child.get("algorithm") == "ML-DSA-87":
                reasons.append("mixed_delegation_algorithm")
        reasons.extend(_check_window(parent, now, prefix="ancestor_"))
        if parent["mandate_id"] in revoked_ids:
            reasons.append("ancestor_revoked")
        if child.get("parent_mandate_sha256") != sha256_json(parent):
            reasons.append("chain_broken")
        expected_child_key = parent.get("subject_key")
        if child["issuer"] != parent["subject"] or not expected_child_key:
            reasons.append("issuer_subject_mismatch")
        elif not verify_mandate_signature(child, expected_child_key):
            reasons.append("bad_signature")
        reasons.extend(_check_attenuation(parent, child))

    # 3. Verify leaf mandate time window, revocation, subject binding, workflow, and policy constraints
    reasons.extend(_check_window(mandate, now))
    if mandate["mandate_id"] in revoked_ids:
        reasons.append("mandate_revoked")
    if mandate["subject"] != actor:
        reasons.append("subject_mismatch")
    if workflow not in mandate["workflows"]:
        reasons.append("workflow_not_allowed")
    reasons.extend(_check_policy_limits(mandate, record_id, expected))

    deduped = sorted(set(reasons))
    base["reasons"] = deduped
    base["decision"] = "authorized" if not deduped else "denied"
    return base


def evaluate_retry_policy(checks: list[dict], *, fallback_retry: bool = False, mode: str = "any") -> dict:
    """Evaluate a composed retry policy while preserving hard_veto dominance.

    Even when composed with OR/any or fallback_retry=True, any participating check
    with hard_veto=True unconditionally blocks retry (e.g. non-idempotent charge committed).
    """
    if not isinstance(checks, list) or not all(isinstance(c, dict) for c in checks):
        return {"allow_retry": False, "code": "INVALID_RETRY_POLICY", "reasons": ["checks must be a list of dicts"]}
    vetoes = [
        str(c.get("reason") or "hard_veto")
        for c in checks
        if c.get("hard_veto") is True
    ]
    if vetoes:
        return {"allow_retry": False, "code": "RETRY_HARD_VETO", "hard_veto": True, "reasons": vetoes}
    flags = [bool(c.get("retry", False)) for c in checks]
    if mode == "all":
        allowed = all(flags) if flags else bool(fallback_retry)
    else:
        allowed = any(flags) or bool(fallback_retry)
    return {
        "allow_retry": allowed,
        "code": "RETRY_ALLOWED" if allowed else "RETRY_DENIED",
        "hard_veto": False,
        "reasons": [] if allowed else ["no_policy_authorized_retry"],
    }
