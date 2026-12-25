"""Pre-execution verifiable delegation and authority checks for Agent Receipts.

Trust boundaries:
- Verifies Ed25519 mandate signatures against administrator-pinned trusted_issuers,
  subject identity binding, workflow scope, declarative numeric/allowlist/prefix policy
  limits, UTC validity windows, monotonic sub-delegation attenuation, and local revocation.
- Does NOT prove the issuer private key was uncompromised, does NOT enforce limits inside
  an external system if an agent bypasses this gate directly, and does NOT constitute
  regulatory compliance or accredited certification.
"""
from __future__ import annotations

import datetime as dt
import math
import re
from typing import Any

from . import Signer, ed25519, seal, sha256_json
from .canon import body, canonical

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


def issue_mandate(
    *,
    signer: Signer,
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
    """Mint and Ed25519-sign a portable delegation mandate."""
    mandate: dict[str, Any] = {
        "format": DELEGATION_FORMAT,
        "mandate_id": mandate_id,
        "issuer": issuer,
        "subject": subject,
        "workflows": sorted(set(workflows)),
        "constraints": dict(constraints or {}),
        "issued_at": issued_at,
        "not_before": not_before,
        "expires_at": expires_at,
    }
    if subject_key is not None:
        mandate["subject_key"] = subject_key.lower()
    if parent_mandate_sha256 is not None:
        mandate["parent_mandate_sha256"] = parent_mandate_sha256.lower()
    return seal(mandate, signer)


def verify_mandate_signature(mandate: dict[str, Any], expected_key_hex: str) -> bool:
    try:
        if mandate.get("format") != DELEGATION_FORMAT:
            return False
        if not isinstance(expected_key_hex, str) or not HEX_PUBKEY.fullmatch(expected_key_hex):
            return False
        if not isinstance(mandate.get("key"), str) or not isinstance(mandate.get("sig"), str):
            return False
        if not HEX_PUBKEY.fullmatch(mandate["key"]) or not HEX_SIG.fullmatch(mandate["sig"]):
            return False
        if mandate["key"].lower() != expected_key_hex.lower():
            return False
        return ed25519.verify(
            bytes.fromhex(expected_key_hex),
            body(mandate),
            bytes.fromhex(mandate["sig"]),
        )
    except (KeyError, TypeError, ValueError):
        return False


def _validate_mandate_shape(mandate: Any) -> list[str]:
    if not isinstance(mandate, dict):
        return ["mandate_malformed"]
    reasons: list[str] = []
    if mandate.get("format") != DELEGATION_FORMAT:
        reasons.append("mandate_format_invalid")
    for field in ("mandate_id", "issuer", "subject"):
        val = mandate.get(field)
        if not isinstance(val, str) or not SAFE_ID.fullmatch(val):
            reasons.append("mandate_malformed")
    wfs = mandate.get("workflows")
    if not isinstance(wfs, list) or not wfs or not all(isinstance(w, str) and SAFE_ID.fullmatch(w) for w in wfs):
        reasons.append("mandate_malformed")
    constraints = mandate.get("constraints", {})
    if not isinstance(constraints, dict):
        reasons.append("mandate_malformed")
    else:
        allowed_keys = {"max_values", "min_values", "allowed_values", "record_id_prefix"}
        if not set(constraints).issubset(allowed_keys):
            reasons.append("mandate_malformed")
        for bound_key in ("max_values", "min_values"):
            if bound_key in constraints:
                mapping = constraints[bound_key]
                if not isinstance(mapping, dict) or not all(isinstance(k, str) and _is_number(v) for k, v in mapping.items()):
                    reasons.append("mandate_malformed")
        if "allowed_values" in constraints:
            mapping = constraints["allowed_values"]
            if not isinstance(mapping, dict) or not all(isinstance(k, str) and isinstance(v, list) and len(v) > 0 for k, v in mapping.items()):
                reasons.append("mandate_malformed")
            else:
                try:
                    for vals in mapping.values():
                        for item in vals:
                            canonical(item)
                except (TypeError, ValueError):
                    reasons.append("mandate_malformed")
        if "record_id_prefix" in constraints:
            if not isinstance(constraints["record_id_prefix"], str) or not constraints["record_id_prefix"]:
                reasons.append("mandate_malformed")
    if "subject_key" in mandate and (not isinstance(mandate["subject_key"], str) or not HEX_PUBKEY.fullmatch(mandate["subject_key"])):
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
    trusted_issuers: dict[str, str],
    revoked_ids: set[str],
    now: dt.datetime,
) -> dict[str, Any]:
    """Fail-closed pre-execution authorization check returning portable signed-ready evidence."""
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

    # 1. Verify root signature against pinned trusted_issuers
    root = full_chain[0]
    root_key = trusted_issuers.get(root["issuer"])
    if not root_key:
        reasons.append("untrusted_issuer")
    elif not verify_mandate_signature(root, root_key):
        reasons.append("bad_signature")

    # 2. Verify each ancestor link + monotonic attenuation + revocation + validity window
    for idx, parent in enumerate(full_chain[:-1]):
        child = full_chain[idx + 1]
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
