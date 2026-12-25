# Agent Receipts | customer-hosted pilot release (`0.0.1+pilot.1`)

This adds independent outcome verification and delegation checks to the frozen MIT-licensed Agent Receipts signing SDK (`agent-receipts/0`, `v0.0.1`). It runs inside your own machine or private server. It compares an approved business action with a separately obtained record (a local snapshot or an administrator-configured read-only HTTP endpoint), signs the result with Ed25519, keeps a local SQLite history, and shows exceptions. It never executes or retries the underlying business operation.

**Status and trust boundaries:** pilot software (`0.0.1+pilot.1`). Local HTTP/API, crash-safe concurrency, verifier regression fixes, and persistence are tested locally (`30/30` selfhost tests, `6/6` verifier regression tests, `9/9` frozen SDK files unchanged); the Docker image must be built and smoke-tested on a container-capable host before container rollout. Production vendor adapters, SSO, role-specific per-workflow access, backup/restore automation, retention automation, signed commercial licenses, and high availability are not shipped. This does not claim regulatory compliance or accredited certification.

**Critical enforcement boundary:** In this pilot release, the delegation check gates **verification reads** inside `POST /api/checks` (zero destination read on denial, emitting a signed `denied` receipt). It does **not** stop an AI agent from mutating an external system unless the customer integrates an enforcement hook/proxy in front of the agent's write tool. Similarly, a `match` receipt proves only that the **configured** destination fields matched expected values at check time (in our public 460-run Sierra `tau-bench` replay producing `466` signed receipts across `278` comparable runs, a 4-field order config caught `123/132` full-DB mismatches and missed `9` unconfigured sub-field discrepancies).

## Install from wheel or source (Python 3.10+, 3.12 recommended)

From a built pilot wheel:

```sh
python -m venv .venv
. .venv/bin/activate
pip install 'agent_receipts-0.0.1+pilot.1-py3-none-any.whl[selfhost]'
```

Or from the `agent-receipts` source directory:

```sh
python -m venv .venv
. .venv/bin/activate
pip install '.[selfhost]'
```

## Quick start (synthetic demo or real benchmark states)

Initialize a local service directory and run the synthetic walkthrough:

```sh
python -m agent_receipts.selfhost --home ./receipt-data init --demo
python -m agent_receipts.selfhost --home ./receipt-data serve
```

Or run the short real-benchmark pilot demo against pinned Sierra `tau-bench` trajectories (`sierra-research/tau-bench` commit `59a200c6d575d595120f1cb70fea53cef0632f6b`):

```sh
python examples/pilot_tau_bench_demo.py --tau-bench-dir /path/to/tau-bench
```

That runs in a few seconds against real recorded retail DB states (`Task 74/0`, `Task 79/0`, `Task 83/0`, plus the `Task 66/3` unconfigured `cancel_reason` boundary case) and runs offline CLI verification (`VALID` on authentic receipts, `INVALID` on a deliberate tamper).

Open http://127.0.0.1:8765. Paste the contents of `receipt-data/admin.token`. This demonstration uses synthetic source records solely to exercise the software. They are not production/customer outcomes or the separate public benchmark report.

In a second shell, submit two actions and open the report again:

```sh
SUBMIT=$(cat receipt-data/submit.token)
curl -s http://127.0.0.1:8765/api/checks -H "Authorization: Bearer $SUBMIT" -H 'Content-Type: application/json' -d '{"action_id":"a-001","workflow":"cancel_subscription","record_id":"sub-001","expected":{}}'
curl -s http://127.0.0.1:8765/api/checks -H "Authorization: Bearer $SUBMIT" -H 'Content-Type: application/json' -d '{"action_id":"a-002","workflow":"cancel_subscription","record_id":"sub-002","expected":{}}'
```

The first matches, the second is a shipment mismatch. Also try the `refund` workflow with record `refund-002` and `expected: {"amount_cents":2400}`, or `order_update` with `order-001` and `expected: {"shipping_postcode":"10001"}`. The action ID is an opaque unique identifier supplied by the company's trusted orchestration system. Record IDs support letters, digits, underscore and hyphen. Do not include customer PII in action IDs.

## Docker preview (build required)

```sh
cd deployment
docker compose build
docker compose run --rm agent-receipts init --demo
docker compose up -d
docker compose exec agent-receipts cat /data/admin.token
```

The port is bound to loopback on the host. Docker Compose uses a named persistent volume. Keep the container behind an authenticated TLS reverse proxy or private network; never expose the raw development endpoint to the public internet. Restrict egress at the host/network to approved destination APIs; the app has no vendor telemetry, model API or remote logging. The container image installs dependencies during build, not during each check.

## Configure for a pilot

Initialize without `--demo` for an empty config. Edit `config.json` locally, restart the service. An administrator defines each named workflow and expected fields. Static `equals` values cannot be changed by the submitter. For dynamic values the caller must be the business's trusted request/approval system (e.g. an automation orchestrator or reviewed manifest), **not the untrusted agent generating its own success claims**.

Example config fragment:

```json
{
  "monthly_limit": 10000,
  "workflows": {
    "refund": {
      "source": {
        "kind": "rest",
        "url": "https://payments.example.test/refunds/{id}",
        "bearer_env": "PAYMENT_READ_TOKEN"
      },
      "fields": {
        "status": {"pointer": "/status", "equals": "posted"},
        "amount_cents": {"pointer": "/amount_cents"}
      }
    }
  }
}
```

This is a placeholder adapter contract, not a tested vendor integration. Replace endpoint and pointers with the actual provider API. The REST reader makes **GET only** requests to the admin-defined destination, refuses redirects, allows plain HTTP only on loopback, limits responses to 4 MiB, and uses a 5-second socket timeout. A normal response, even from a trusted endpoint, is not proof of authorization; configure field comparisons from business intent. Supply read-only tokens via environment secret injection. Other credential formats require adapters. For CSV/export workflows, an independent trusted process can generate a JSON object keyed by record ID in the local state directory; publish updates atomically. Snapshot freshness is owned by that process; a stale snapshot can yield a stale answer. Treat missing or unavailable data as inconclusive, not success.

## Endpoints and commercial limits

- `POST /api/checks`: submit or admin token. Bounded 3-phase crash-safe reservation (short SQLite write tx -> network/delegation evaluation outside any DB lock -> fenced finalization tx). An idempotent action ID with identical input returns the existing receipt; reusing it with different input is a `409` conflict. Each new ID counts once toward the month in UTC, even if inconclusive or denied. Returns usage and an 80% warning.
- `POST /api/rechecks`: admin only; up to three extra attempts per action (bounded atomically under concurrency), with retained evidence and no additional monthly charge. Re-evaluates live revocations and expiry on delegated workflows.
- `POST /api/revocations` / `GET /api/revocations`: admin only; revoke a `mandate_id` immediately (blocks future checks and rechecks for that mandate and any sub-delegated children) and export an Ed25519-signed revocation snapshot.
- `GET /api/report?days=7&limit=100&offset=0`: admin only; latest outcome per action in the interval (`match`, `mismatch`, `denied`, `inconclusive`), paginated exceptions with download-receipt and recheck actions in the dashboard.
- `GET /api/history?action_id=...`: admin only; all signed attempts.
- `GET /api/public-key`: admin only. Pin the independently obtained `evidence.pub`.
- `GET /health`: no sensitive details.

## Pre-execution verifiable delegation (`delegation.py`)

Any workflow can set `"require_delegation": true` alongside `"trusted_issuers": {"issuer-id": "<64-hex-ed25519-pubkey>"}` in `config.json`. Callers attach `"delegation": {"actor": "...", "mandate": {...}, "chain": [...]}`. Before touching any destination endpoint, the service verifies:

1. Root issuer signature against `trusted_issuers` (separate key from `evidence.key`).
2. Subject binding (`mandate.subject == actor`), workflow scope, UTC `not_before`/`expires_at`, and local revocation list.
3. Policy limits (`max_values`, `min_values`, `allowed_values`, `record_id_prefix`), rejecting booleans masquerading as numbers.
4. Optional sub-delegation chains (up to depth 4) enforcing monotonic attenuation (children cannot widen workflows, expiry, or limits) and ancestor revocation.

Denied checks make zero destination network calls inside the verification service and emit a signed portable receipt (`status: "denied"`) binding the denial reasons. **Boundary:** this gates verification reads inside `selfhost.py`; it does not prevent an external agent write unless the customer wires an enforcement point in front of the agent's write tool. Neither a valid mandate nor a matching destination state alone proves full authorization or regulatory compliance: if a mandate passes while the destination disagrees, the receipt records `mismatch`.

The quota (`monthly_limit`, default `10000` for the `$299/month` multi-workflow pilot with onboarding and support) is local and persists after restart; a database administrator can alter the database or config. This is a usage guard, not a tamper-proof licensing system. No automatic overage charge, payment processing, or vendor usage reporting: any overage above 10,000 actions/month requires explicit pre-approval before updating config and restarting.

## Evidence and privacy

Only the targeted fields are checked. Evidence includes hashes of expected and observed values, the checked workflow, source configuration hash, action ID, record-ID hash, time, outcome and Ed25519 signature. The local SQLite database retains the original submitted expected values for replay, so restrict access and back it up securely. No full remote record or authentication token is written to reports. Hashes of low-entropy values may be guessed; treat receipts as sensitive. Source records, secrets and DB stay in the configured local directory. No external transparency log is called. A customer admin with the key can rewrite history; pin/export verification keys and receipts separately for independent evidence. The signature is a record of this verifier's output, not proof the business outcome is true beyond the configured source and checks.

Verify an individual receipt or signed revocation snapshot (extract `receipt` or `GET /api/revocations` JSON into its own file; note that `python -m agent_receipts verify` verifies `agent-receipts/0` JSONL files, whereas `python -m agent_receipts.selfhost verify` verifies `agent-receipts/outcome-v1` and `agent-receipts/revocations-v1` JSON files):

```sh
python -m agent_receipts.selfhost verify evidence.json --public-key receipt-data/evidence.pub
```

Use the `cryptography` fast signing implementation in the release package; the SDK's pure Python fallback is not constant-time. Keep `submit.token`, `admin.token`, `evidence.key` and the SQLite volume private; do not publish them.
