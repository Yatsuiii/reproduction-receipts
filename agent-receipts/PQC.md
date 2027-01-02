# Post-quantum receipt migration (ML-DSA-65 / ML-DSA-87)

The native ML-DSA-65 and ML-DSA-87 implementations are provided by Python `cryptography`
(backed by OpenSSL 4.x), not by this package. The algorithms are specified in NIST FIPS 204.
This adds post-quantum digital signing; it does not prevent host compromise, stolen private
keys, malicious tool outputs, false source data, or policy mistakes. A valid signature only
shows that the holder of the matching key signed the bytes; it does not by itself prove an
external action happened.

## Defaults and key hierarchy

- Default operational algorithm: `ML-DSA-65` (`Signer.generate()`, `receipt keygen`,
  `selfhost init`).
- Opt-in root algorithm: `ML-DSA-87` (`PQSigner.generate("ML-DSA-87")`,
  `receipt keygen --algorithm ML-DSA-87`) for long-lived root authority keys issuing
  `ML-DSA-65` operational mandates or keyring entries.
- Explicit legacy mode: `Signer.generate_legacy_ed25519()` and
  `receipt keygen --algorithm Ed25519` exist solely for historical `agent-receipts/0`
  compatibility and pure-Python tests.
- No silent fallback: missing native ML-DSA support raises `PQUnavailable` (a subclass of
  `RuntimeError`, never `ValueError`) so callers cannot swallow unavailable crypto as a
  plain verification failure.

## Key storage and RFC 9881 interoperability

- Tagged raw seed files (`ML-DSA-65:<64-hex>` or `ML-DSA-87:<64-hex>`) store the 32-byte
  FIPS 204 seed.
- `PQSigner.export_pkcs8_seed_der()` and `load_pkcs8_seed_der()` support RFC 9881
  `seed-only` PKCS#8 DER (exact 54 bytes, `[0] IMPLICIT` inner tag `0x80`).
  `expandedKey` and `both` forms are rejected.
- `receipt pubkey agent.key` prints the tagged public trust key (`ML-DSA-65:<hex>` or
  `ML-DSA-87:<hex>`). Distribute trust keys or keyrings through an independent channel.

## Compact wire format and quadruple binding (`agent-receipts/1`)

To avoid duplicating 3,904-char (ML-DSA-65) or 5,184-char (ML-DSA-87) hex public keys on
every record:

- PQ records omit `"key"` completely and fail closed if an embedded `"key"` field is
  present.
- Each PQ record carries a compact `"key_id"` (`ark2_` plus the first 32 lowercase hex
  chars of `SHA-256(raw_public_key_bytes)`), `"algorithm"`, `"format"`, `"purpose"`, and
  canonical unpadded base64url `"sig"` (strict round-trip validation rejects padding,
  whitespace, and non-canonical trailing bits).
- Verification always decodes public key bytes directly from the caller's pinned trust
  store or keyring, never from the receipt.
- Every PQ signature binds an explicit `"purpose"` (`session_open`, `tool_call`,
  `session_close`, `delegation`, `outcome`, `revocations`, or `checkpoint`) both inside
  the canonical signed JSON body and as the FIPS 204 `context` byte string
  `agent-receipts:v1:<purpose>`.
- Record chaining uses **SHA-256** over the full canonical JSON record including `"sig"`
  for `agent-receipts/1` (fixing v0's excluded-signature omission while keeping SHA-256
  consistent across digests and `parent_mandate_sha256`).

## Multi-key keyring, rotation, and revocation

`agent-receipts/keyring-v1` maps `key_id` to:

```json
{
  "format": "agent-receipts/keyring-v1",
  "keys": {
    "ark2_...": {
      "actor": "agent",
      "algorithm": "ML-DSA-65",
      "public_key": "ML-DSA-65:<hex>",
      "status": "active",
      "not_before": null,
      "not_after": null,
      "revoked_at": null
    }
  }
}
```

- `active`: accepted for signing and verification.
- `verify_only`: rotated out of signing; historical receipts signed with this key still
  verify cleanly.
- `revoked`: verifier fails with explicit `key_revoked`.

## Verification, downgrade protection, and checkpoints

- `verify()`, `receipt verify`, and `evaluate_delegation()` all default to
  `require_pq=True`. Legacy `agent-receipts/0` verification requires explicit
  `require_pq=False` or `--allow-legacy-ed25519` (returning `legacy=True`,
  `post_quantum=False`).
- `receipt verify` never auto-trusts adjacent `public_key.txt`, `anchor.txt`, or
  `<receipt>.anchor.json` files. Pass `--trust`, `--trust-file`, or `--keyring`
  explicitly.
- Duplicate JSON object keys are rejected across receipts, replay plans, Rekor close
  reads, checkpoints, HTTP requests, and service configs.
- `rekor.py` (Rekor v1) uses classical Ed25519ph and ECDSA P-256 signatures. It is
  **not** post-quantum and rejects `agent-receipts/1` receipts on both upload and
  verification.
- Independent PQ anchoring uses `agent-receipts/checkpoint-v1` (`purpose: "checkpoint"`),
  signed by an independent witness key (not the receipt signer's `key_id`) binding
  `session_id`, `close_hash`, `record_count`, and UTC `timestamp`:

```sh
receipt checkpoint run.jsonl --witness-key witness.key --out run.checkpoint.json
receipt verify run.jsonl \
  --trust-file trusted-keys.txt \
  --checkpoint run.checkpoint.json \
  --witness-trust witness.pub \
  --require-anchor
```

## Self-hosted service

- Fresh `init` defaults to `ML-DSA-65` and creates `keyring.json` plus `keys/<key_id>.key`.
- `Store` rejects `require_pq_delegation=False` on PQ homes.
- `ML-DSA-87` root issuer keys may delegate to `ML-DSA-65` operational keys; mixing PQ
  and classical Ed25519 keys is always rejected.
- `POST /api/keys/rotate` rotates the active key while marking the prior key `verify_only`.
- `POST /api/keys/revoke` marks a key `revoked` so historical receipts signed by a
  compromised key return `key_revoked`.
- `GET /api/keyring` returns the current `keyring-v1` document (admin auth required).
- `signature_ok()` strictly enforces `allowed_formats` and format-specific `purpose` so
  `outcome-v2` cannot cross-verify as `revocations-v2` or vice versa.
- Note on unmigrated components: the browser/Pyodide site demo (`agentreceipts-efd77ec`)
  and `amplify-receipts-workbench` are separate classical components and are not migrated
  to ML-DSA.

## Frozen legacy specifications

`FORMAT.md` and `ANCHOR.md` are pinned by SHA-256 in `FROZEN.json` as the frozen v0
classical specs and are intentionally left unmodified. All v1 PQ format, keyring, and
checkpoint changes are documented here and in `README.md`.

References: [NIST FIPS 204](https://csrc.nist.gov/pubs/fips/204/final),
[RFC 9881](https://datatracker.ietf.org/doc/rfc9881/),
[cryptography ML-DSA API](https://cryptography.io/en/stable/hazmat/primitives/asymmetric/mldsa/).
