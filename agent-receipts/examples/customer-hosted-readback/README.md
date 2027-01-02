# Customer-hosted readback example

This example runs a self-hosted `agent_receipts.selfhost` FastAPI service (via `uvicorn`) against a local loopback Orders API emulator, issues ML-DSA-87 to ML-DSA-65 delegated mandates, checks clean and faulty order states, verifies a signed receipt offline, and exercises live key rotation and revocation.

No cloud account, API key, or paid model call is required.

## Dependencies

- Python 3.10 or newer
- `fastapi>=0.115,<1`
- `uvicorn>=0.30,<1`
- `cryptography>=48,<55` (native ML-DSA-65 / ML-DSA-87 support)
- Windows only: `tzdata>=2024.1`

Install from the `agent-receipts/` directory:

```sh
pip install -e ".[selfhost]"
```

## Run

From the `agent-receipts/` directory:

```sh
python examples/customer-hosted-readback/run_example.py
```

Optional JSON output:

```sh
python examples/customer-hosted-readback/run_example.py --json-out out/example-result.json
```

Exit code is `0` when all 5 checks pass and `1` otherwise.

## Source provenance and boundaries

- `uvicorn` FastAPI service and offline CLI (`python -m agent_receipts.selfhost verify`): actual local runtime.
- Upstream Orders API (`http://127.0.0.1:<ephemeral-port>/orders/{id}`): local loopback emulator representing four order states (`ord-clean`, `ord-version-regression`, `ord-duplicate-refund`, `ord-unconfigured-field`).
- Failure scenarios are recreated operational patterns (version regression, duplicate refund side effect, unconfigured extra field abstention). This example does not claim live customer deployment or external SaaS integration.
- The script creates a temporary home directory with fresh keys and tokens, shuts down both servers in a `finally` block, and leaves no background processes running.

## Expected checks (5/5)

1. `mldsa87_to_65_delegation_and_fail_fast`: rejects an unknown mandate constraint key (`max`), then authorizes a valid attenuated ML-DSA-87 root to ML-DSA-65 delegate chain.
2. `clean_order_signed_match`: returns HTTP `200` and signed `status: "match"` for `ord-clean`.
3. `faults_and_strict_abstention`: returns `mismatch` with `version_regression` for `ord-version-regression`, `mismatch` with `duplicate_side_effect_detected` for `ord-duplicate-refund`, and `inconclusive` (not false `match`) for `ord-unconfigured-field`.
4. `offline_cli_verify_and_tamper_reject`: offline CLI verifies the unmodified receipt (`exit 0`, `VALID`) and rejects a 1-field edit (`exit 1`, `INVALID`).
5. `live_key_rotate_revoke_fail_closed_503`: rotates the active signing key, revokes the new key, and confirms subsequent `POST /api/checks` calls fail closed with HTTP `503` (`active_key_revoked`).

## Comparison to a strong conventional validation script

| Capability | Conventional readback script | Agent Receipts (`selfhost`) |
| --- | --- | --- |
| Expected field and version regression check | Ties (straightforward HTTP GET + assert) | Same check, persisted as signed receipt |
| Duplicate side-effect detection via `attempt_count` | Possible with custom logic per workflow | Built-in via `attempt_count_pointer` |
| Unconfigured extra field abstention (`strict_fields`) | Possible with explicit schema guard | Built-in `inconclusive` outcome instead of silent pass |
| Offline third-party signature verification (ML-DSA-65) | Requires separate signing, canonicalization, and CLI | Built-in `python -m agent_receipts.selfhost verify` |
| ML-DSA-87 to ML-DSA-65 mandate delegation chain | Not included | Built-in attenuation and constraint checks |
| Atomic live key rotation and revocation (`503` fail-closed) | Requires custom key store and lock handling | Built-in endpoints and atomic check in `Store.run()` |

If a team only needs synchronous readback inside its own trusted backend without third-party verification, delegated mandates, or key lifecycle governance, a small conventional script is simpler and has less overhead.

## Known limitations

- Non-loopback REST sources enforce HTTPS via `validate_rest_source_config`; `http://` is permitted only for loopback hosts (`localhost`, `127.0.0.1`, `::1`).
- A valid signature confirms receipt integrity relative to a trusted public key; it does not guarantee the upstream API itself is truthful.
- Without an independent witness checkpoint, a single signing-key holder can still rewrite and re-sign an entire history.
- Legacy Ed25519 Rekor anchoring and the separate Pyodide browser demo are classical components and are not post-quantum.
- Windows installs require `cryptography>=48` wheel availability for the target Python version.
