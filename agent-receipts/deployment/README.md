# Agent Receipts | customer-hosted self-hosted verifier (`0.2.0rc1`)

This adds independent outcome verification and pre-execution delegation checks to the Agent Receipts signing SDK (`agent-receipts/1` ML-DSA-65 default, with legacy `agent-receipts/0` Ed25519 read/verify compatibility). It runs inside your own machine or private server. It compares an approved business action with a separately obtained record (a local snapshot or an administrator-configured read-only HTTP endpoint), signs the result with **FIPS 204 ML-DSA-65** by default (or opt-in ML-DSA-87 for root authority keys), keeps a local SQLite history, and shows exceptions. It never executes or retries the underlying business operation.

**Status and trust boundaries:** pilot/self-hosted software (`0.2.0rc1`). Local HTTP/API, crash-safe concurrency, verifier regression fixes, active-key revocation enforcement, and persistence are covered by unit tests; the Docker image must be built and smoke-tested on a container-capable host before container rollout. Production vendor adapters, SSO, role-specific per-workflow access, backup/restore automation, retention automation, signed commercial licenses, and high availability are not shipped. This does not claim regulatory compliance or accredited certification.

**Honest cryptographic and component boundaries:**
- **Formats:** Default operational outputs use `agent-receipts/outcome-v2` and `agent-receipts/revocations-v2` signed with ML-DSA-65 (`ark2_<32-hex>` compact `key_id`, no embedded public keys, canonical unpadded base64url signatures, FIPS 204 context purpose binding). Multi-key rotation and revocation use `agent-receipts/keyring-v1`. Historical legacy `agent-receipts/0`, `outcome-v1`, and `revocations-v1` (Ed25519) remain verifiable only when explicitly allowed.
- **Key serialization:** PQ private keys use tagged 32-byte seeds (`ML-DSA-65:<hex>` / `ML-DSA-87:<hex>`) and RFC 9881 seed-only PKCS#8 DER (54 bytes, `[0] IMPLICIT` inner tag `0x80`). `expandedKey` and `both` forms are rejected.
- **Unanchored key-holder rewrite risk:** An administrator or attacker holding the active signing key and local SQLite DB can rewrite unanchored local history. Export verification keys/keyrings and receipts separately, or pin an independent PQ-signed checkpoint (`agent-receipts/checkpoint-v1`) verified against a separate witness trust key. Do **not** treat unanchored local receipts as tamper-evident against the key holder.
- **Classical-only components (not post-quantum):** Sigstore Rekor v1 (`rekor.py`) uses classical Ed25519ph/P-256 signatures and rejects ML-DSA receipts. The separate browser/Pyodide demo (`agentreceipts-efd77ec`) and `amplify-receipts-workbench` are unmigrated classical components and are not post-quantum.
- **Critical enforcement boundary:** In this service, the delegation check gates **verification reads** inside `POST /api/checks` (zero destination read on denial, emitting a signed `denied` receipt). It does **not** stop an AI agent from mutating an external system unless the customer integrates an enforcement hook/proxy in front of the agent's write tool.

## Install from wheel or source (Python 3.10+, 3.12 recommended)

From a built wheel:

```sh
python -m venv .venv
. .venv/bin/activate
pip install 'agent_receipts-0.2.0rc1-py3-none-any.whl[selfhost]'
```

Or from the `agent-receipts` source directory:

```sh
python -m venv .venv
. .venv/bin/activate
pip install '.[selfhost]'
```

The `selfhost` extra installs `cryptography>=48,<55` for native OpenSSL FIPS 204 ML-DSA-65/87 support. Missing native PQ support raises `PQUnavailable` (`RuntimeError`) loudly and never silently falls back to classical signing.

## Quick start (synthetic demo or real benchmark states)

Initialize a local service directory (ML-DSA-65 default, creating `evidence.key`, `evidence.pub`, `keys/<key_id>.key`, and `keyring.json`):

```sh
python -m agent_receipts.selfhost --home ./receipt-data init --demo
python -m agent_receipts.selfhost --home ./receipt-data serve
```

Use `--algorithm ML-DSA-87` for an ML-DSA-87 root home or `--algorithm Ed25519` only for legacy compatibility testing.

Open http://127.0.0.1:8765. Paste the contents of `receipt-data/admin.token`. The demonstration uses synthetic source records solely to exercise the software.

In a second shell, submit two actions:

```sh
SUBMIT=$(cat receipt-data/submit.token)
curl -s http://127.0.0.1:8765/api/checks -H "Authorization: Bearer $SUBMIT" -H 'Content-Type: application/json' -d '{"action_id":"a-001","workflow":"cancel_subscription","record_id":"sub-001","expected":{}}'
curl -s http://127.0.0.1:8765/api/checks -H "Authorization: Bearer $SUBMIT" -H 'Content-Type: application/json' -d '{"action_id":"a-002","workflow":"cancel_subscription","record_id":"sub-002","expected":{}}'
```

The first matches (`status: "match"`, `verdict_class: "MATCH"`), the second is a shipment mismatch (`status: "mismatch"`, `verdict_class: "MISMATCH"`). Record IDs support letters, digits, underscore and hyphen. Do not include customer PII in action IDs.

## Docker preview (build required)

```sh
cd deployment
docker compose build
docker compose run --rm agent-receipts init --demo
docker compose up -d
docker compose exec agent-receipts cat /data/admin.token
```

The port is bound to loopback on the host. Keep the container behind an authenticated TLS reverse proxy or private network; never expose the raw development endpoint to the public internet. Restrict egress at the host/network to approved destination APIs; the app has no vendor telemetry, model API, or remote logging.

## Configure workflows, completeness checks, and `UNKNOWN` abstention

Edit `config.json` locally and restart the service. An administrator defines each named workflow, its read-only source, and expected fields. Static `equals` values cannot be overridden by the submitter (overriding returns `400`).

Example config fragment:

```json
{
  "monthly_limit": 10000,
  "require_pq_delegation": true,
  "workflows": {
    "refund": {
      "source": {
        "kind": "rest",
        "url": "https://payments.example.test/refunds/{id}",
        "bearer_env": "PAYMENT_READ_TOKEN",
        "timeout_seconds": 5
      },
      "strict_fields": true,
      "required_fields": ["status", "amount_cents", "reason"],
      "ignored_fields": ["id", "updated_at"],
      "version_pointer": "/version",
      "attempt_count_pointer": "/attempt_count",
      "fields": {
        "status": {"pointer": "/status", "equals": "posted"},
        "amount_cents": {"pointer": "/amount_cents"},
        "reason": {"pointer": "/reason"}
      }
    }
  }
}
```

Operational fault coverage and explicit abstention (`status: "inconclusive"`, `verdict_class: "UNKNOWN"`, `abstention: true`):
- **Unconfigured expected fields:** Passing a key in `expected` that is not configured in `workflow.fields` never returns a false `match`; it returns `UNKNOWN` with reason `unconfigured_expected_field`.
- **Partial readback and `required_fields`:** Missing or `null` values for any configured field (unless `"allow_null": true` or `"equals": null`) or any `required_fields` entry (workflow-level or request-level) return `UNKNOWN` (`partial_readback_missing_field`, `partial_readback_null_field`, `required_field_missing`, `required_field_null`).
- **`strict_fields: true`:** Also abstains (`UNKNOWN`, `unconfigured_record_field`) if the authoritative destination record contains extra fields not covered by `fields`, `version_pointer`, `attempt_count_pointer`, or `ignored_fields` (closing the unconfigured sub-field blind spot such as `cancel_reason`).
- **Source failures and timeouts:** Timeouts return `UNKNOWN` (`source_timeout`); unreadable sources, redirects, or missing records return `UNKNOWN` (`source_unavailable` / `record_not_found`).
- **Version monotonicity / stale readback:** Supply optional `expected_min_version` (integer or timezone-aware ISO-8601 timestamp) with workflow `version_pointer`. If the authoritative readback returns an older version, the service returns `mismatch` (`version_regression`).
- **Duplicate retries / non-idempotent side effects:** Optional `idempotency_key` rejects reuse across a different `action_id` with HTTP `409` (`idempotency_key_conflict`). Optional workflow `attempt_count_pointer` (with optional request `expected_attempt_count`, default `1`) flags extra side effects as `mismatch` (`duplicate_side_effect_detected`).

The REST reader makes **GET only** requests to the admin-defined destination, refuses redirects, allows plain HTTP only on loopback, limits responses to 4 MiB, and defaults to a 5-second socket timeout (configurable up to 30 seconds).

## Endpoints and key lifecycle

- `POST /api/checks`: submit or admin token. Bounded 3-phase crash-safe reservation (short SQLite write tx -> network/delegation evaluation outside DB lock -> fenced finalization tx under shared `RLock` + SQLite `BEGIN IMMEDIATE`). Returns `503 {"error": "active_key_revoked", ...}` if the active service signing key is revoked, persisting **zero** newly signed receipts and rolling back the uncommitted attempt cleanly.
- `POST /api/rechecks`: admin only; up to 3 extra attempts per action (4 total), bounded atomically under concurrency. Also refuses to sign (`503 active_key_revoked`) if the active key is revoked.
- `POST /api/revocations` / `GET /api/revocations`: admin only; revoke a `mandate_id` immediately and export a signed `agent-receipts/revocations-v2` (PQ) or `revocations-v1` (legacy) snapshot. Returns `503 active_key_revoked` if the active key is revoked.
- `POST /api/keys/rotate`: admin only; generates a fresh PQ service key (`ML-DSA-65` default or explicit `ML-DSA-87`), marks previous active service keys `verify_only`, updates `keyring.json`, `evidence.key`, and `evidence.pub` atomically. Does not demote non-service issuer entries.
- `POST /api/keys/revoke`: admin only; marks a PQ service `key_id` as `revoked` in `keyring.json` (rejects non-service actors with `403 cross_actor_key_mutation`). Defaults to `auto_rotate: false`, which fails closed (`503 active_key_revoked`) on all subsequent signing until an operator rotates. When `auto_rotate: true` is passed, revokes the old key, generates a fresh key (current algorithm or requested `algorithm`), updates `evidence.key`/`evidence.pub`, and activates it atomically inside the same lock acquisition.
- `GET /api/keyring`: admin only; returns the live `agent-receipts/keyring-v1` JSON reloaded from disk.
- `GET /api/public-key`: admin only; returns the active tagged public key, algorithm, and `key_id`. Pin `evidence.pub` or `keyring.json` independently out of band.
- `GET /api/report?days=7&limit=100&offset=0`: admin only; latest outcome per action (`match`, `mismatch`, `denied`, `inconclusive`), including `verdict_class` and `abstention`, paginated exceptions, and signature status verified against the live keyring.
- `GET /api/history?action_id=...`: admin only; all signed attempts for an action.
- `GET /health`: no sensitive details.

Optional tenant scoping: configure `"tenant_id"` in `config.json` and/or pass `X-Tenant-ID` / `"tenant_id"`. Cross-tenant mutations, rechecks, history reads, or `action_id`/`idempotency_key` reuse are rejected with HTTP `403`.

## Pre-execution verifiable delegation (`delegation.py`)

Any workflow can set `"require_delegation": true` alongside `"trusted_issuers"` (mapping issuer IDs to tagged `ML-DSA-65:<hex>` / `ML-DSA-87:<hex>` public keys or an `agent-receipts/keyring-v1` document) in `config.json`. On PQ homes, `require_pq_delegation` must be `true`; legacy Ed25519 delegation mandates are rejected. Callers attach `"delegation": {"actor": "...", "mandate": {...}, "chain": [...]}`.

Before touching any destination endpoint, the service verifies:
1. Root issuer signature against `trusted_issuers` (separate key from `evidence.key`).
2. Subject binding (`mandate.subject == actor`), workflow scope, UTC `not_before`/`expires_at`, and local revocation list.
3. Policy limits (`max_values`, `min_values`, `allowed_values`, `record_id_prefix`), rejecting booleans, `NaN`, and `Inf`.
4. Optional sub-delegation chains (up to depth 4) enforcing monotonic attenuation and ancestor revocation.

Denied checks make zero destination network calls and emit a signed portable receipt (`status: "denied"`, `verdict_class: "DENIED"`).

## Evidence verification

Verify an individual `outcome-v2` / `revocations-v2` receipt (or legacy `v1` receipt) against an independently pinned public key or `keyring-v1`:

```sh
python -m agent_receipts.selfhost verify evidence.json --keyring receipt-data/keyring.json --kind outcome
python -m agent_receipts.selfhost verify revocations.json --public-key receipt-data/evidence.pub --kind revocations
```

For `agent-receipts/1` (ML-DSA) or legacy `agent-receipts/0` (Ed25519) JSONL session receipts, use `python -m agent_receipts verify` (passing `--allow-legacy-ed25519` explicitly for historical v0 files). Keep `submit.token`, `admin.token`, `evidence.key`, and `keys/*.key` private; do not publish them.
