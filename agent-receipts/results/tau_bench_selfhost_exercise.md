# Sierra tau-bench GPT-4o Retail Exercise Against `agent_receipts.selfhost`

- **Dataset:** `sierra-research/tau-bench` (`historical_trajectories/gpt-4o-retail.json`), pinned revision `59a200c6d575d595120f1cb70fea53cef0632f6b` (MIT).
- **Scope:** Public recorded model evaluations replayed locally against clean copies of the benchmark retail database (`orders.json`, `products.json`, `users.json`). Not customer production data.
- **Historical hash check:** `0 / 278` replayed reference DB hashes matched the published `gt_data_hash` byte-for-byte (confirming Dot's finding that historical hashes do not reproduce byte-identically on current pinned code/data, so evaluation compares replayed final states and published pass/fail labels).

## 1. Comparability Breakdown (460 Recorded Runs)

| Category | Runs | Comparable in `selfhost.py`? | Why |
|---|---:|---|---|
| Reference writes produce a DB diff | 278 | Yes | Reference and observed final DB records can be compared directly on order/user fields. |
| Read-only / no reference write actions | 36 | No | No destination state mutation to reconcile. |
| Reference writes produced no DB diff | 8 | No | Reference calls left DB identical to initial snapshot (e.g. rejected/no-op in current pinned tools). |
| Missing `reward_info` | 2 | No | Trajectory record omitted `reward_info`. |
| Missing `r_actions` label | 136 | No | Published trajectory lacked `r_actions` label. |

Note: Of the `278` runs where replayed reference writes mutated the DB (`146` full-DB match, `132` full-DB mismatch), replay agreed with the published `r_actions` label on `278 / 278` runs. (Dot's 2-page PDF additionally filtered to the `306` runs with a standalone comparable database label: `172` match, `134` mismatch.)

## 2. Live `agent_receipts.selfhost` Reconciliation Results

- **Runs exercised through `Store.run()` (snapshot workflows `tau_order_reconcile` & `tau_user_reconcile`):** `278` runs -> `466` individual signed receipts.
- **Per-receipt verdicts:** `{'match': 272, 'mismatch': 194}`.
- **Per-run aggregate verdicts (all touched orders + users match):** `{'match': 155, 'mismatch': 123}`.
- **Agreement with full-DB equality (`ref_db == obs_db`):** `269 / 278` (`9` disagreements).
- **Ed25519 signature verification across all `466` receipts:** `100% VALID`.
- **Report endpoint check (`store.report()`):** `usage.used = 469`, `total_exceptions = 197`.

## 3. Pre-Execution Delegation Gate on Real Wrong-Order Failures

Each case below mints an Ed25519 delegation mandate scoped to the user's intended order (`record_id_prefix`) and tests what happens when the agent attempts to mutate the wrong order recorded in the real GPT-4o trajectory:

| Task / Trial | Intended Order | Order Agent Touched | Pre-Execution Decision | Signed Reason | Offline Verify |
|---|---|---|---|---|---|
| `74 / 0` | `#W3189752` | `#W3414433` | `denied` | `record_scope_violation` | `VALID` |
| `79 / 0` | `#W8661412` | `#W9284598` | `denied` | `record_scope_violation` | `VALID` |
| `83 / 0` | `#W9571698` | `#W3069600` | `denied` | `record_scope_violation` | `VALID` |

## 4. Empirical Field-Coverage Finding (The 9 Disagreements)

Inspecting all `9` runs where the 4-field order projection (`status`, `address`, `items_digest`, `payments_digest`) returned `match` while full-DB equality returned `mismatch` revealed exact unconfigured sub-fields:
- **8 exchange runs** (`0/1`, `77/1`, `99/1`, `0/2`, `75/2`, `80/2`, `91/2`, `49/3`): `status` (`exchange requested`) matched, while `exchange_items`, `exchange_new_items`, `exchange_price_difference`, or `exchange_payment_method_id` differed.
- **1 cancellation run** (`66/3`): `status` (`cancelled`) matched, while `cancel_reason` differed (`no longer needed` vs `ordered by mistake`).

This directly validates the core trust boundary: a `match` receipt proves only that the **configured** fields matched expected values at check time. Checking unconfigured fields requires either explicit field pointers (`exchange_*`, `cancel_reason`) or a full-record canonical digest.

## 5. What Remains Not Comparable or Out of Scope

- Read-only / conversational / `r_outputs` text-only checks (`36` no-write runs + runs whose failure was purely conversational wording rather than DB state).
- `136` runs missing `r_actions`, `8` runs whose reference writes produced no DB diff, and `2` runs missing `reward_info`.
- Real external vendor API latency, OAuth/API key rotation, Docker runtime build (Docker absent on this Windows host), and live customer SLA/load testing.
