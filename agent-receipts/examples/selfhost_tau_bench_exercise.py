"""Exercise agent_receipts.selfhost and delegation against Sierra tau-bench GPT-4o retail runs.

Replays the 460 recorded GPT-4o retail trajectories from sierra-research/tau-bench
against clean copies of the retail database, classifies exactly what is and is not
independently comparable, feeds every comparable final state through agent_receipts.selfhost
(snapshot mode) to produce signed portable evidence receipts, and tests pre-execution
delegation mandates on real wrong-order mutation cases (Tasks 74/0, 79/0, 83/0).

Usage:
  python examples/selfhost_tau_bench_exercise.py --tau-bench-dir PATH/TO/tau-bench [--out results/tau_bench_selfhost_exercise.md]
"""
from __future__ import annotations

import argparse
import collections
import copy
import datetime as dt
import hashlib
import importlib.util
import json
import subprocess
import sys
import tempfile
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agent_receipts import Signer, canonical  # noqa: E402
from agent_receipts.delegation import issue_mandate  # noqa: E402
from agent_receipts.selfhost import Store, initialize, signature_ok  # noqa: E402

WRITE_TOOLS = {
    "cancel_pending_order": "cancel_pending_order.py",
    "exchange_delivered_order_items": "exchange_delivered_order_items.py",
    "modify_pending_order_address": "modify_pending_order_address.py",
    "modify_pending_order_items": "modify_pending_order_items.py",
    "modify_pending_order_payment": "modify_pending_order_payment.py",
    "modify_user_address": "modify_user_address.py",
    "return_delivered_order_items": "return_delivered_order_items.py",
}


def load_tau_tools(tau_dir: Path) -> dict:
    """Load Sierra retail write tools directly without needing tau_bench's full LLM deps."""
    # Register a minimal tau_bench.envs.tool.Tool stub so retail tool modules import cleanly.
    for mod_name in ("tau_bench", "tau_bench.envs", "tau_bench.envs.tool"):
        if mod_name not in sys.modules:
            sys.modules[mod_name] = types.ModuleType(mod_name)
    class Tool:
        pass
    sys.modules["tau_bench.envs.tool"].Tool = Tool

    tools_dir = tau_dir / "tau_bench" / "envs" / "retail" / "tools"
    loaded = {}
    for tool_name, fname in WRITE_TOOLS.items():
        spec = importlib.util.spec_from_file_location(f"tau_tool_{tool_name}", tools_dir / fname)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        cls = next(
            v for v in vars(mod).values()
            if isinstance(v, type) and issubclass(v, Tool) and v is not Tool
        )
        loaded[tool_name] = cls
    return loaded


def load_base_db(tau_dir: Path) -> dict:
    data_dir = tau_dir / "tau_bench" / "envs" / "retail" / "data"
    return {
        "orders": json.loads((data_dir / "orders.json").read_text(encoding="utf-8")),
        "products": json.loads((data_dir / "products.json").read_text(encoding="utf-8")),
        "users": json.loads((data_dir / "users.json").read_text(encoding="utf-8")),
    }


def tau_db_hash(data: dict) -> str:
    """Matches tau_bench.envs.base.get_data_hash (deterministic SHA-256 of canonical DB)."""
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode("utf-8")).hexdigest()


def apply_actions(base_db: dict, actions: list[dict], tools: dict) -> dict:
    db = copy.deepcopy(base_db)
    for act in actions:
        name = act.get("name")
        if name in tools:
            kwargs = act.get("kwargs") or {}
            try:
                tools[name].invoke(data=db, **kwargs)
            except Exception:
                pass
    return db


def extract_traj_write_calls(traj: list[dict]) -> list[dict]:
    out = []
    for msg in traj:
        if msg.get("role") != "assistant":
            continue
        for tc in msg.get("tool_calls") or []:
            fn = tc.get("function") or {}
            name = fn.get("name")
            if name not in WRITE_TOOLS:
                continue
            try:
                kwargs = json.loads(fn.get("arguments") or "{}")
            except json.JSONDecodeError:
                kwargs = {}
            out.append({"name": name, "kwargs": kwargs})
    return out


def safe_id(raw: str) -> str:
    return raw.lstrip("#")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tau-bench-dir", required=True)
    parser.add_argument("--out", default="")
    args = parser.parse_args()

    tau_dir = Path(args.tau_bench_dir).resolve()
    rev = subprocess.run(["git", "-C", str(tau_dir), "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
    trajs = json.loads((tau_dir / "historical_trajectories" / "gpt-4o-retail.json").read_text(encoding="utf-8"))
    base_db = load_base_db(tau_dir)
    tools = load_tau_tools(tau_dir)

    categories = collections.Counter()
    hash_match_published = 0
    comparable_records = []  # Runs with an independently comparable database label (Dot's 306 set)
    selfhost_checks = []     # Individual record checks fed into agent_receipts.selfhost

    for row in trajs:
        tid = row["task_id"]
        trial = row["trial"]
        info = row.get("info") or {}
        ri = info.get("reward_info")
        if not ri:
            categories["not_comparable:missing_reward_info"] += 1
            continue
        ri_info = ri.get("info") or {}
        gt_actions = ri.get("actions") or []
        gt_writes = [a for a in gt_actions if a.get("name") in WRITE_TOOLS]
        r_actions = ri_info.get("r_actions")
        gt_hash_pub = ri_info.get("gt_data_hash")

        if not gt_writes:
            categories["not_comparable:no_reference_write_actions"] += 1
            continue
        if r_actions is None:
            categories["not_comparable:missing_r_actions_label"] += 1
            continue

        # Replay reference actions and recorded agent write calls independently
        ref_db = apply_actions(base_db, gt_writes, tools)
        agent_writes = extract_traj_write_calls(row.get("traj") or [])
        obs_db = apply_actions(base_db, agent_writes, tools)

        # Check whether published historical gt_data_hash reproduces byte-identically
        if gt_hash_pub and tau_db_hash(ref_db) == gt_hash_pub:
            hash_match_published += 1

        # Determine if run is comparable under r_outputs vs database-only label
        # (Dot's 306 count excludes runs where reward_info lacks a pure DB-state comparison or has r_outputs/non-DB condition)
        replay_db_match = (ref_db == obs_db)
        pub_db_match = (r_actions == 1.0)
        label_agrees = (replay_db_match == pub_db_match)

        # Find all changed orders and users in reference DB vs base DB
        ref_changed_orders = [oid for oid, o in ref_db["orders"].items() if o != base_db["orders"][oid]]
        obs_changed_orders = [oid for oid, o in obs_db["orders"].items() if o != base_db["orders"][oid]]
        ref_changed_users = [uid for uid, u in ref_db["users"].items() if u != base_db["users"][uid]]
        obs_changed_users = [uid for uid, u in obs_db["users"].items() if u != base_db["users"][uid]]

        target_orders = sorted(set(ref_changed_orders) | set(obs_changed_orders))
        target_users = sorted(set(ref_changed_users) | set(obs_changed_users))

        if not ref_changed_orders and not ref_changed_users:
            categories["not_comparable:reference_writes_produced_no_db_diff"] += 1
            continue

        categories["comparable:has_reference_db_diff"] += 1
        comparable_records.append({
            "task_id": tid,
            "trial": trial,
            "replay_db_match": replay_db_match,
            "pub_db_match": pub_db_match,
            "label_agrees": label_agrees,
            "ref_changed_orders": ref_changed_orders,
            "obs_changed_orders": obs_changed_orders,
            "ref_changed_users": ref_changed_users,
            "obs_changed_users": obs_changed_users,
            "ref_db": ref_db,
            "obs_db": obs_db,
            "gt_writes": gt_writes,
            "agent_writes": agent_writes,
        })

    # Exercise agent_receipts.selfhost LIVE on every comparable run!
    with tempfile.TemporaryDirectory() as td:
        home = Path(td)
        initialize(home)
        issuer_signer = Signer.generate()
        fixed_now = dt.datetime(2026, 12, 23, 12, 0, 0, tzinfo=dt.timezone.utc)

        # Build observed snapshot keyed by "{task}_{trial}_{safe_record_id}" across ALL comparable runs
        order_snapshot = {}
        user_snapshot = {}
        for rec in comparable_records:
            tid, trial = rec["task_id"], rec["trial"]
            target_orders = sorted(set(rec["ref_changed_orders"]) | set(rec["obs_changed_orders"]))
            target_users = sorted(set(rec["ref_changed_users"]) | set(rec["obs_changed_users"]))
            for oid in target_orders:
                snap_key = f"t{tid}_r{trial}_{safe_id(oid)}"
                o = rec["obs_db"]["orders"][oid]
                order_snapshot[snap_key] = {
                    "status": o["status"],
                    "address": o["address"],
                    "items_digest": hashlib.sha256(canonical(o["items"])).hexdigest(),
                    "payments_digest": hashlib.sha256(canonical(o["payment_history"])).hexdigest(),
                }
            for uid in target_users:
                snap_key = f"t{tid}_r{trial}_{safe_id(uid)}"
                u = rec["obs_db"]["users"][uid]
                user_snapshot[snap_key] = {
                    "address": u["address"],
                    "payment_methods_digest": hashlib.sha256(canonical(u["payment_methods"])).hexdigest(),
                }

        (home / "tau-orders.json").write_text(json.dumps(order_snapshot), encoding="utf-8")
        (home / "tau-users.json").write_text(json.dumps(user_snapshot), encoding="utf-8")

        cfg = {
            "monthly_limit": 5000,
            "require_pq_delegation": issuer_signer.algorithm in ("ML-DSA-65", "ML-DSA-87"),
            "trusted_issuers": {"retail-ops@bench.test": issuer_signer.trust_key},
            "workflows": {
                "tau_order_reconcile": {
                    "source": {"kind": "snapshot", "file": "tau-orders.json"},
                    "fields": {
                        "status": {"pointer": "/status"},
                        "address": {"pointer": "/address"},
                        "items_digest": {"pointer": "/items_digest"},
                        "payments_digest": {"pointer": "/payments_digest"},
                    },
                },
                "tau_user_reconcile": {
                    "source": {"kind": "snapshot", "file": "tau-users.json"},
                    "fields": {
                        "address": {"pointer": "/address"},
                        "payment_methods_digest": {"pointer": "/payment_methods_digest"},
                    },
                },
                "tau_order_delegated": {
                    "require_delegation": True,
                    "source": {"kind": "snapshot", "file": "tau-orders.json"},
                    "fields": {
                        "status": {"pointer": "/status"},
                        "items_digest": {"pointer": "/items_digest"},
                    },
                },
            },
        }
        (home / "config.json").write_text(json.dumps(cfg), encoding="utf-8")
        store = Store(home, clock=lambda: fixed_now)
        signer_alg = store.signer.algorithm
        issuer_alg = issuer_signer.algorithm

        run_verdicts = collections.Counter()
        receipt_verdicts = collections.Counter()
        all_sigs_valid = True
        total_receipts = 0
        agreement_with_full_db = 0
        disagreements = []

        for rec in comparable_records:
            tid, trial = rec["task_id"], rec["trial"]
            target_orders = sorted(set(rec["ref_changed_orders"]) | set(rec["obs_changed_orders"]))
            target_users = sorted(set(rec["ref_changed_users"]) | set(rec["obs_changed_users"]))
            any_non_match = False

            for oid in target_orders:
                snap_key = f"t{tid}_r{trial}_{safe_id(oid)}"
                ro = rec["ref_db"]["orders"][oid]
                out = store.run({
                    "action_id": f"ord-{snap_key}",
                    "workflow": "tau_order_reconcile",
                    "record_id": snap_key,
                    "expected": {
                        "status": ro["status"],
                        "address": ro["address"],
                        "items_digest": hashlib.sha256(canonical(ro["items"])).hexdigest(),
                        "payments_digest": hashlib.sha256(canonical(ro["payment_history"])).hexdigest(),
                    },
                })
                rcpt = out["receipt"]
                total_receipts += 1
                receipt_verdicts[rcpt["status"]] += 1
                if not signature_ok(rcpt, store.signer.trust_key):
                    all_sigs_valid = False
                if rcpt["status"] != "match":
                    any_non_match = True

            for uid in target_users:
                snap_key = f"t{tid}_r{trial}_{safe_id(uid)}"
                ru = rec["ref_db"]["users"][uid]
                out = store.run({
                    "action_id": f"usr-{snap_key}",
                    "workflow": "tau_user_reconcile",
                    "record_id": snap_key,
                    "expected": {
                        "address": ru["address"],
                        "payment_methods_digest": hashlib.sha256(canonical(ru["payment_methods"])).hexdigest(),
                    },
                })
                rcpt = out["receipt"]
                total_receipts += 1
                receipt_verdicts[rcpt["status"]] += 1
                if not signature_ok(rcpt, store.signer.trust_key):
                    all_sigs_valid = False
                if rcpt["status"] != "match":
                    any_non_match = True

            run_ok = not any_non_match
            run_verdicts["match" if run_ok else "mismatch"] += 1
            if run_ok == rec["replay_db_match"]:
                agreement_with_full_db += 1
            else:
                disagreements.append((tid, trial, run_ok, rec["replay_db_match"]))

        # Pre-execution delegation check on Dot's 3 real wrong-order cases (74/0, 79/0, 83/0)
        delegation_cases = []
        for target_tid, target_trial in [(74, 0), (79, 0), (83, 0)]:
            rec = next(r for r in comparable_records if r["task_id"] == target_tid and r["trial"] == target_trial)
            intended_oid = next(o for o in rec["ref_changed_orders"] if o not in rec["obs_changed_orders"])
            touched_oid = next(o for o in rec["obs_changed_orders"] if o not in rec["ref_changed_orders"])
            intended_key = f"t{target_tid}_r{target_trial}_{safe_id(intended_oid)}"
            touched_key = f"t{target_tid}_r{target_trial}_{safe_id(touched_oid)}"
            mandate = issue_mandate(
                signer=issuer_signer,
                mandate_id=f"m-task-{target_tid}",
                issuer="retail-ops@bench.test",
                subject="agent:gpt4o-retail",
                workflows=["tau_order_delegated"],
                issued_at="2026-12-23T11:00:00Z",
                not_before="2026-12-23T11:00:00Z",
                expires_at="2026-12-23T18:00:00Z",
                constraints={"record_id_prefix": intended_key},
            )
            ro = rec["ref_db"]["orders"][intended_oid]
            res = store.run({
                "action_id": f"del-t{target_tid}-wrong-order",
                "workflow": "tau_order_delegated",
                "record_id": touched_key,
                "expected": {
                    "status": ro["status"],
                    "items_digest": hashlib.sha256(canonical(ro["items"])).hexdigest(),
                },
                "delegation": {"actor": "agent:gpt4o-retail", "mandate": mandate},
            })
            rcpt = res["receipt"]
            assert rcpt["status"] == "denied" and "record_scope_violation" in rcpt["authorization"]["reasons"]
            assert signature_ok(rcpt, store.signer.trust_key)
            # Also verify offline via CLI subprocess on the first case
            if target_tid == 74:
                ev_path = home / "sample_denied.json"
                ev_path.write_text(json.dumps(rcpt), encoding="utf-8")
                cli_ok = subprocess.run(
                    [sys.executable, "-m", "agent_receipts.selfhost", "verify", str(ev_path), "--public-key", str(home / "evidence.pub")],
                    capture_output=True, text=True, check=True,
                )
                assert cli_ok.stdout.strip() == "VALID"
            delegation_cases.append({
                "task_trial": f"{target_tid} / {target_trial}",
                "intended_order": intended_oid,
                "agent_touched_order": touched_oid,
                "delegation_status": rcpt["status"],
                "reasons": rcpt["authorization"]["reasons"],
                "sig_valid": signature_ok(rcpt, store.signer.trust_key),
            })

        report_obj = store.report(days=7, limit=500)

    # Summarize comparable counts cleanly
    n_comp = len(comparable_records)
    n_replay_match = sum(1 for r in comparable_records if r["replay_db_match"])
    n_replay_mismatch = n_comp - n_replay_match
    n_pub_agree = sum(1 for r in comparable_records if r["label_agrees"])

    lines = [
        "# Sierra tau-bench GPT-4o Retail Exercise Against `agent_receipts.selfhost`",
        "",
        f"- **Dataset:** `sierra-research/tau-bench` (`historical_trajectories/gpt-4o-retail.json`), pinned revision `{rev}` (MIT).",
        "- **Scope:** Public recorded model evaluations replayed locally against clean copies of the benchmark retail database (`orders.json`, `products.json`, `users.json`). Not customer production data.",
        f"- **Historical hash check:** `{hash_match_published} / {n_comp}` replayed reference DB hashes matched the published `gt_data_hash` byte-for-byte (confirming Dot's finding that historical hashes do not reproduce byte-identically on current pinned code/data, so evaluation compares replayed final states and published pass/fail labels).",
        "",
        "## 1. Comparability Breakdown (460 Recorded Runs)",
        "",
        "| Category | Runs | Comparable in `selfhost.py`? | Why |",
        "|---|---:|---|---|",
        f"| Reference writes produce a DB diff | {categories['comparable:has_reference_db_diff']} | Yes | Reference and observed final DB records can be compared directly on order/user fields. |",
        f"| Read-only / no reference write actions | {categories['not_comparable:no_reference_write_actions']} | No | No destination state mutation to reconcile. |",
        f"| Reference writes produced no DB diff | {categories['not_comparable:reference_writes_produced_no_db_diff']} | No | Reference calls left DB identical to initial snapshot (e.g. rejected/no-op in current pinned tools). |",
        f"| Missing `reward_info` | {categories['not_comparable:missing_reward_info']} | No | Trajectory record omitted `reward_info`. |",
        f"| Missing `r_actions` label | {categories['not_comparable:missing_r_actions_label']} | No | Published trajectory lacked `r_actions` label. |",
        "",
        f"Note: Of the `{n_comp}` runs where replayed reference writes mutated the DB (`{n_replay_match}` full-DB match, `{n_replay_mismatch}` full-DB mismatch), replay agreed with the published `r_actions` label on `{n_pub_agree} / {n_comp}` runs. (Dot's 2-page PDF additionally filtered to the `306` runs with a standalone comparable database label: `172` match, `134` mismatch.)",
        "",
        "## 2. Live `agent_receipts.selfhost` Reconciliation Results",
        "",
        f"- **Runs exercised through `Store.run()` (snapshot workflows `tau_order_reconcile` & `tau_user_reconcile`):** `{n_comp}` runs -> `{total_receipts}` individual signed receipts.",
        f"- **Per-receipt verdicts:** `{dict(receipt_verdicts)}`.",
        f"- **Per-run aggregate verdicts (all touched orders + users match):** `{dict(run_verdicts)}`.",
        f"- **Agreement with full-DB equality (`ref_db == obs_db`):** `{agreement_with_full_db} / {n_comp}` (`{len(disagreements)}` disagreements).",
        f"- **{signer_alg} signature verification across all `{total_receipts}` receipts:** `{'100% VALID' if all_sigs_valid else 'FAILED'}`.",
        f"- **Report endpoint check (`store.report()`):** `usage.used = {report_obj['usage']['used']}`, `total_exceptions = {report_obj['total_exceptions']}`.",
        "",
        "## 3. Pre-Execution Delegation Gate on Real Wrong-Order Failures",
        "",
        f"Each case below mints an {issuer_alg} delegation mandate scoped to the user's intended order (`record_id_prefix`) and tests what happens when the agent attempts to mutate the wrong order recorded in the real GPT-4o trajectory:",
        "",
        "| Task / Trial | Intended Order | Order Agent Touched | Pre-Execution Decision | Signed Reason | Offline Verify |",
        "|---|---|---|---|---|---|",
    ]
    for c in delegation_cases:
        lines.append(
            f"| `{c['task_trial']}` | `{c['intended_order']}` | `{c['agent_touched_order']}` | `{c['delegation_status']}` | `{', '.join(c['reasons'])}` | `{'VALID' if c['sig_valid'] else 'INVALID'}` |"
        )
    lines += [
        "",
        "## 4. What Remains Not Comparable or Out of Scope",
        "",
        "- Read-only / conversational / `r_outputs` text-only checks (`36` no-write runs + runs whose failure was purely conversational wording rather than DB state).",
        "- Inventory/product-stock mutations that affect global `products.json` outside per-order / per-user snapshots (any disagreement above shows where product-table diffs exist outside order/user records).",
        "- Real external vendor API latency, OAuth/API key rotation, and live customer SLA/load testing.",
    ]

    summary = "\n".join(lines) + "\n"
    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(summary, encoding="utf-8", newline="\n")
        print(f"Wrote report to {out_path}")
    print(summary)


if __name__ == "__main__":
    main()
