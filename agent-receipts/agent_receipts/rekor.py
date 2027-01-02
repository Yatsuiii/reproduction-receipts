"""Anchor a LEGACY Ed25519 receipt (agent-receipts/0) in Sigstore's Rekor v1 transparency log.

Rekor v1 uses Ed25519ph and ECDSA P-256 log signatures: it is CLASSICAL ONLY (NOT post-quantum).
For PQ receipts (`agent-receipts/1`), use an independent PQ-signed checkpoint
(`agent-receipts/checkpoint-v1`) verified via `--checkpoint` and `--witness-trust`.

See ANCHOR.md for the frozen legacy v1 specification.
"""
from __future__ import annotations

import base64
import hashlib
import json
import urllib.request
from pathlib import Path

from . import ed25519, p256
from .canon import body as record_body

DEFAULT_LOG = "https://rekor.sigstore.dev"
BUNDLE_FORMAT = "agent-receipts-anchor/rekor-v1"
_ED25519_SPKI_PREFIX = bytes.fromhex("302a300506032b6570032100")
_NOTE_SIG_PREFIX = "\u2014 "  # C2SP signed-note signature line prefix


def ed25519_pem(pub: bytes) -> bytes:
    return p256.pem_from_der(_ED25519_SPKI_PREFIX + pub)


def ed25519_from_pem(pem: bytes) -> bytes:
    der = p256.der_from_pem(pem)
    if not der.startswith(_ED25519_SPKI_PREFIX) or len(der) != len(_ED25519_SPKI_PREFIX) + 32:
        raise ValueError("not an Ed25519 SubjectPublicKeyInfo")
    return der[len(_ED25519_SPKI_PREFIX):]


def proposed_entry(close_record: dict, signer) -> dict:
    """The hashedrekord entry for a legacy v0 close record, signed with Ed25519ph."""
    if close_record.get("format") != "agent-receipts/0" or signer.algorithm != "Ed25519":
        raise ValueError("Rekor v1 supports legacy Ed25519 only; use an independent PQ checkpoint for PQ receipts")
    artifact = record_body(close_record)
    sig = ed25519.sign_ph(signer._seed, artifact)
    return {"apiVersion": "0.0.1", "kind": "hashedrekord",
            "spec": {"data": {"hash": {"algorithm": "sha512", "value": hashlib.sha512(artifact).hexdigest()}},
                     "signature": {"content": base64.b64encode(sig).decode(),
                                   "publicKey": {"content": base64.b64encode(ed25519_pem(signer.public)).decode()}}}}


def _reject_json_constant(token: str):
    raise ValueError(f"non-standard JSON constant: {token}")


def _unique_pairs(pairs):
    result = {}
    for k, v in pairs:
        if k in result:
            raise ValueError("duplicate JSON member: " + k)
        result[k] = v
    return result


def _close(path) -> dict:
    raw_lines = Path(path).read_text(encoding="utf-8").split("\n")
    lines = [
        json.loads(
            ln[:-1] if ln.endswith("\r") else ln,
            parse_constant=_reject_json_constant,
            object_pairs_hook=_unique_pairs,
        )
        for ln in raw_lines
        if ln.strip(" \t\r")
    ]
    if not lines or not isinstance(lines[-1], dict) or lines[-1].get("type") != "close":
        raise ValueError("receipt has no close record; close() it before anchoring")
    return lines[-1]


def bundle_path(path) -> Path:
    return Path(str(path) + ".anchor.json")


def upload(path, signer, *, log_url: str = DEFAULT_LOG, timeout: float = 30.0) -> dict:
    """POST the legacy anchor entry to Rekor v1 and save the bundle next to the receipt."""
    entry = proposed_entry(_close(path), signer)
    req = urllib.request.Request(log_url.rstrip("/") + "/api/v1/log/entries", data=json.dumps(entry).encode(),
                                 headers={"Content-Type": "application/json", "Accept": "application/json"},
                                 method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        (uuid, logged), = json.loads(resp.read()).items()
    bundle = {"format": BUNDLE_FORMAT, "log_url": log_url, "uuid": uuid, "entry": logged}
    bundle_path(path).write_text(json.dumps(bundle, indent=1) + "\n", encoding="utf-8")
    return bundle


# ---- offline verification ----

def _jcs(obj) -> bytes:
    # RFC 8785 coincides with sorted, compact json.dumps for objects holding only strings and integers, as here.
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def _node(left: bytes, right: bytes) -> bytes:
    return hashlib.sha256(b"\x01" + left + right).digest()


def inclusion_root(index: int, size: int, leaf: bytes, hashes: list) -> bytes | None:
    """RFC 9162 section 2.1.3.2: the root an inclusion proof leads to, or None if the proof has the wrong shape."""
    if not 0 <= index < size:
        return None
    fn, sn, r = index, size - 1, leaf
    for p in hashes:
        if sn == 0:
            return None
        if fn & 1 or fn == sn:
            r = _node(p, r)
            if not fn & 1:
                while fn and not fn & 1:
                    fn >>= 1
                    sn >>= 1
        else:
            r = _node(r, p)
        fn >>= 1
        sn >>= 1
    return r if sn == 0 else None


def parse_checkpoint(text: str):
    """Signed note: 'origin\\nsize\\nb64root\\n[other lines]\\n\\n<sig-line>\\n...'. Returns (note, size, root, sigs)."""
    if "\n\n" not in text:
        raise ValueError("checkpoint has no signature block")
    note, sigblock = text.split("\n\n", 1)
    note += "\n"
    lines = note.split("\n")
    size, root = int(lines[1]), base64.b64decode(lines[2])
    sigs = []
    for ln in sigblock.strip("\n").split("\n"):
        if not ln.startswith(_NOTE_SIG_PREFIX):
            raise ValueError("bad signature line")
        _, name, b64 = ln.split(" ", 2)
        sigs.append((name, base64.b64decode(b64)))
    return note, size, root, sigs


def verify_checkpoint(text: str, log_pem: bytes) -> bool:
    try:
        note, _, _, sigs = parse_checkpoint(text)
    except (ValueError, IndexError):
        return False
    hint = hashlib.sha256(p256.der_from_pem(log_pem)).digest()[:4]
    return any(raw[:4] == hint and p256.verify(log_pem, note.encode("utf-8"), raw[4:]) for _, raw in sigs)


def log_id(log_pem: bytes) -> str:
    return hashlib.sha256(p256.der_from_pem(log_pem)).hexdigest()


def verify_entry(entry: dict, log_keys) -> list:
    """Log-side checks only (no receipt): which pinned key, SET, inclusion proof, checkpoint. Returns [(code, detail)]."""
    out = []
    keys = {log_id(k): k for k in log_keys}
    key = keys.get(entry.get("logID"))
    if key is None:
        return [("anchor_untrusted_log", f"logID {str(entry.get('logID'))[:16]}... is not a pinned log key")]
    ver = entry.get("verification") or {}
    payload = {k: entry[k] for k in ("body", "integratedTime", "logID", "logIndex")}
    try:
        set_ok = p256.verify(key, _jcs(payload), base64.b64decode(ver["signedEntryTimestamp"]))
    except (KeyError, ValueError):
        set_ok = False
    if not set_ok:
        out.append(("anchor_set_invalid", "signed entry timestamp does not verify"))
    proof = ver.get("inclusionProof") or {}
    try:
        leaf = hashlib.sha256(b"\x00" + base64.b64decode(entry["body"])).digest()
        root = inclusion_root(int(proof["logIndex"]), int(proof["treeSize"]), leaf,
                              [bytes.fromhex(h) for h in proof["hashes"]])
        _, cp_size, cp_root, _ = parse_checkpoint(proof["checkpoint"])
        if root is None or root.hex() != proof["rootHash"]:
            out.append(("anchor_inclusion_invalid", "inclusion proof does not lead to rootHash"))
        elif cp_root.hex() != proof["rootHash"] or cp_size != int(proof["treeSize"]):
            out.append(("anchor_inclusion_invalid", "rootHash or treeSize differs from the checkpoint"))
        if not verify_checkpoint(proof["checkpoint"], key):
            out.append(("anchor_checkpoint_invalid", "checkpoint signature does not verify against the log key"))
    except (KeyError, ValueError, IndexError) as e:
        out.append(("anchor_inclusion_invalid", f"inclusion proof unreadable: {e}"))
    return out


def verify_anchor(path, bundle: dict | None, *, log_keys, max_delay: float = 3600, require: bool = False) -> list:
    """All classical Rekor v1 anchor checks for one legacy v0 receipt.

    Explicitly rejects non-`agent-receipts/0` receipts so classical Rekor v1 anchors
    are never accepted for post-quantum `agent-receipts/1` receipts.
    """
    if bundle is None:
        return [("anchor_missing", "no anchor bundle")] if require else []
    try:
        close = _close(path)
    except (ValueError, UnicodeDecodeError, TypeError) as e:
        return [("anchor_mismatch", str(e))]
    if close.get("format") != "agent-receipts/0":
        return [("anchor_mismatch", "Rekor v1 classical anchor is not supported for PQ receipts; use a PQ checkpoint")]

    try:
        if bundle.get("format") != BUNDLE_FORMAT:
            raise ValueError(f"bundle format {bundle.get('format')!r}")
        entry = bundle["entry"]
        body = json.loads(
            base64.b64decode(entry["body"]),
            parse_constant=_reject_json_constant,
            object_pairs_hook=_unique_pairs,
        )
        if body.get("kind") != "hashedrekord" or body["spec"]["data"]["hash"]["algorithm"] != "sha512":
            raise ValueError("entry is not a sha512 hashedrekord")
        logged_hash = body["spec"]["data"]["hash"]["value"]
        entry_key = ed25519_from_pem(base64.b64decode(body["spec"]["signature"]["publicKey"]["content"]))
        entry_sig = base64.b64decode(body["spec"]["signature"]["content"])
    except (KeyError, ValueError, TypeError) as e:
        return [("anchor_malformed", str(e))]

    out = verify_entry(entry, log_keys)
    try:
        artifact = record_body(close)
    except (ValueError, TypeError) as e:
        return out + [("anchor_mismatch", str(e))]
    close_key = close.get("key")
    if not isinstance(close_key, str) or entry_key.hex() != close_key.lower():
        out.append(("anchor_key_mismatch", "the log entry was made with a different key from the receipt's"))
    elif not ed25519.verify_ph(entry_key, artifact, entry_sig):
        out.append(("anchor_bad_signature", "the entry's Ed25519ph signature does not cover this close record"))
    if logged_hash != hashlib.sha512(artifact).hexdigest():
        out.append(("anchor_mismatch", "the logged hash is not this receipt's close record"))
    t = entry.get("integratedTime")
    close_t = close.get("t")
    if isinstance(t, int) and not isinstance(t, bool):
        if not isinstance(close_t, (int, float)) or isinstance(close_t, bool):
            out.append(("anchor_mismatch", "close record has invalid timestamp"))
        elif t - close_t > max_delay:
            out.append(("anchor_late", f"anchored {int(t - close_t)} s after the receipt closed (max {int(max_delay)})"))
        elif close_t - t > 300:
            out.append(("anchor_late", f"anchored {int(close_t - t)} s before the receipt says it closed"))
    return out
