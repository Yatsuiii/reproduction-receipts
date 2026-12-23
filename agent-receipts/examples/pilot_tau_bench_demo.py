"""Short buyer-facing pilot demo using real Sierra tau-bench GPT-4o retail states.

Exercises the installed `agent_receipts` pilot package in <3 seconds on real benchmark trajectories
(sierra-research/tau-bench commit 59a200c6d575d595120f1cb70fea53cef0632f6b, MIT):
  1. Real passing order reconciliation (match + offline CLI verify -> VALID).
  2. Real wrong-order failure reconciliation (Tasks 74/0, 79/0, 83/0 -> mismatch + VALID).
  3. Delegation scope check on those 3 wrong-order cases (denied + record_scope_violation + zero read).
     Note: gates verification reads inside selfhost.py; blocking external agent writes requires a
     customer-side enforcement hook in front of the write tool.
  4. Real field-projection honesty boundary (Task 66/3: 4-field projection matches while unconfigured
     `cancel_reason` differs in full DB).
  5. Deliberate tamper check via offline CLI verify (-> INVALID).

Usage:
  python examples/pilot_tau_bench_demo.py --tau-bench-dir /path/to/tau-bench
"""
from __future__ import annotations

import argparse
import copy
import datetime as dt
import importlib.util
import json
import subprocess
import sys
import tempfile
import types
from pathlib import Path

from agent_receipts import Signer, sha256_json
from agent_receipts.delegation import issue_mandate
from agent_receipts.selfhost import Store, initialize

EXPECTED_COMMIT = "59a200c6d575d595120f1cb70fea53cef0632f6b"

WRITE_TOOLS = {
    "cancel_pending_order": "cancel_pending_order.py",
    "exchange_delivered_order_items": "exchange_delivered_order_items.py",
    "modify_pending_order_address": "modify_pending_order_address.py",
    "modify_pending_order_items": "modify_pending_order_items.py",
    "modify_pending_order_payment": "modify_pending_order_payment.py",
    "modify_user_address": "modify_user_address.py",
    "return_delivered_order_items": "return_delivered_order_items.py",
}


def _load_tau_tools(tau_dir: Path) -> dict:
    """Load Sierra retail write tools directly without needing tau_bench's LLM dependencies."""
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


def _load_base_db(tau_dir: Path) -> dict:
    data_dir = tau_dir / "tau_bench" / "envs" / "retail" / "data"
    return {
        "orders": json.loads((data_dir / "orders.json").read_text(encoding="utf-8")),
        "products": json.loads((data_dir / "products.json").read_text(encoding="utf-8")),
        "users": json.loads((data_dir / "users.json").read_text(encoding="utf-8")),
    }


def _normalize_order(order: dict) -> dict:
    return {
        "status": order.get("status"),
        "address": order.get("address"),
        "items_digest": sha256_json(order.get("items", [])),
        "payments_digest": sha256_json(order.get("payment_history", [])),
    }


def _replay_actions(base_db: dict, tool_map: dict, actions: list[dict]) -> dict:
    data = copy.deepcopy(base_db)
    for act in actions:
        name = act.get("name")
        if name in tool_map:
            try:
                tool_map[name].invoke(data=data, **act.get("kwargs", {}))
            except Exception:
                pass
    return data


def _extract_agent_actions(traj: list[dict]) -> list[dict]:
    out = []
    for msg in traj:
        for tc in msg.get("tool_calls") or []:
            fn = tc.get("function") or {}
            name = fn.get("name")
            if not name:
                continue
            raw_args = fn.get("arguments", "{}")
            kwargs = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
            out.append({"name": name, "kwargs": kwargs})
    return out


def _cli_verify(receipt_path: Path, pub_path: Path) -> tuple[int, str]:
    proc = subprocess.run(
        [sys.executable, "-m", "agent_receipts.selfhost", "verify", str(receipt_path), "--public-key", str(pub_path)],
        capture_output=True,
        text=True,
    )
    return proc.returncode, proc.stdout.strip()


def run_demo(tau_dir: Path) -> int:
    traj_path = tau_dir / "historical_trajectories" / "gpt-4o-retail.json"
    if not traj_path.is_file():
        print(f"ERROR: missing {traj_path}", file=sys.stderr)
        return 2
    runs = json.loads(traj_path.read_text(encoding="utf-8"))
    by_key = {(r["task_id"], r["trial"]): r for r in runs}

    # Find one real passing order-mutating run plus our 3 wrong-order cases and Task 66/3 boundary case.
    tool_map = _load_tau_tools(tau_dir)
    base_db = _load_base_db(tau_dir)
    base_orders = base_db["orders"]

    pass_case = None
    for r in runs:
        ri = (r.get("info") or {}).get("reward_info") or {}
        if (ri.get("info") or {}).get("r_actions") != 1.0:
            continue
        ref_acts = ri.get("actions") or []
        if not ref_acts:
            continue
        ref_db = _replay_actions(base_db, tool_map, ref_acts)
        obs_db = _replay_actions(base_db, tool_map, _extract_agent_actions(r.get("traj") or []))
        changed = [oid for oid, o in ref_db["orders"].items() if o != base_orders.get(oid)]
        if changed and ref_db == obs_db:
            pass_case = (r["task_id"], r["trial"], changed[0], ref_db["orders"][changed[0]], obs_db["orders"][changed[0]])
            break
    if pass_case is None:
        print("ERROR: could not find a passing order-mutation run in dataset", file=sys.stderr)
        return 2

    wrong_order_keys = [(74, 0), (79, 0), (83, 0)]
    boundary_key = (66, 3)

    with tempfile.TemporaryDirectory() as td:
        home = Path(td) / "pilot-home"
        initialize(home, demo=False)
        issuer_signer = Signer.generate()
        snapshot: dict[str, dict] = {}
        cfg = {
            "monthly_limit": 10000,
            "trusted_issuers": {"ops-approver@retail.example": issuer_signer.public_hex},
            "workflows": {
                "order_reconcile": {
                    "source": {"kind": "snapshot", "file": "orders-snapshot.json"},
                    "fields": {
                        "status": {"pointer": "/status"},
                        "address": {"pointer": "/address"},
                        "items_digest": {"pointer": "/items_digest"},
                        "payments_digest": {"pointer": "/payments_digest"},
                    },
                },
                "order_delegated": {
                    "require_delegation": True,
                    "source": {"kind": "snapshot", "file": "orders-snapshot.json"},
                    "fields": {
                        "status": {"pointer": "/status"},
                        "address": {"pointer": "/address"},
                        "items_digest": {"pointer": "/items_digest"},
                        "payments_digest": {"pointer": "/payments_digest"},
                    },
                },
            },
        }
        (home / "config.json").write_text(json.dumps(cfg, indent=2), encoding="utf-8")

        def safe_id(oid: str) -> str:
            return oid.lstrip("#")

        # Populate snapshot with real observed DB states
        pt_id, pt_tr, p_oid, p_ref, p_obs = pass_case
        snapshot[safe_id(p_oid)] = _normalize_order(p_obs)

        wrong_cases = []
        for tk in wrong_order_keys:
            r = by_key[tk]
            ref_db = _replay_actions(base_db, tool_map, r["info"]["reward_info"]["actions"])
            obs_db = _replay_actions(base_db, tool_map, _extract_agent_actions(r["traj"]))
            ref_changed = {oid for oid, o in ref_db["orders"].items() if o != base_orders.get(oid)}
            obs_changed = {oid for oid, o in obs_db["orders"].items() if o != base_orders.get(oid)}
            intended_oid = sorted(ref_changed - obs_changed)[0]
            touched_oid = sorted(obs_changed - ref_changed)[0]
            snapshot[safe_id(intended_oid)] = _normalize_order(obs_db["orders"][intended_oid])
            snapshot[safe_id(touched_oid)] = _normalize_order(obs_db["orders"][touched_oid])
            wrong_cases.append((tk, intended_oid, touched_oid, ref_db["orders"][intended_oid], obs_db["orders"][touched_oid]))

        # Task 66/3 field-projection honesty boundary
        b_run = by_key[boundary_key]
        b_ref_db = _replay_actions(base_db, tool_map, b_run["info"]["reward_info"]["actions"])
        b_obs_db = _replay_actions(base_db, tool_map, _extract_agent_actions(b_run["traj"]))
        b_oid = sorted(oid for oid, o in b_ref_db["orders"].items() if o != b_obs_db["orders"].get(oid))[0]
        snapshot[safe_id(b_oid)] = _normalize_order(b_obs_db["orders"][b_oid])

        (home / "orders-snapshot.json").write_text(json.dumps(snapshot, indent=2), encoding="utf-8")

        fixed_now = dt.datetime(2026, 12, 23, 12, 0, tzinfo=dt.timezone.utc)
        store = Store(home, clock=lambda: fixed_now)
        pub_path = home / "evidence.pub"

        print("Agent Receipts Pilot Demo (Real Sierra tau-bench GPT-4o Retail States)")
        print(f"Dataset revision: {EXPECTED_COMMIT} (public benchmark, not customer production data)")
        print("-" * 76)

        # 1. Passing run
        res_pass = store.run({
            "action_id": f"pass-{pt_id}-{pt_tr}",
            "workflow": "order_reconcile",
            "record_id": safe_id(p_oid),
            "expected": _normalize_order(p_ref),
        })
        rec_pass_path = Path(td) / "pass_receipt.json"
        rec_pass_path.write_text(json.dumps(res_pass["receipt"], indent=2), encoding="utf-8")
        rc, out = _cli_verify(rec_pass_path, pub_path)
        print(f"1) Real passing order (Task {pt_id}/{pt_tr}, {p_oid}): status={res_pass['receipt']['status']} | offline CLI verify={out} (rc={rc})")
        assert res_pass["receipt"]["status"] == "match" and rc == 0

        # 2. Wrong-order reconciliation mismatches + 3. Delegation read-gate denials
        print("\n2) Real wrong-order failures (reconciliation mismatch + delegation verification gate):")
        print("   Boundary: delegation here gates verification reads; external write blocking needs a customer-side hook.")
        for (tid, tr), intended_oid, touched_oid, ref_order, obs_order in wrong_cases:
            r_mis = store.run({
                "action_id": f"reconcile-{tid}-{tr}",
                "workflow": "order_reconcile",
                "record_id": safe_id(intended_oid),
                "expected": _normalize_order(ref_order),
            })
            mandate = issue_mandate(
                signer=issuer_signer,
                mandate_id=f"mandate-{tid}-{tr}",
                issuer="ops-approver@retail.example",
                subject="support-agent",
                workflows=["order_delegated"],
                issued_at="2026-12-23T11:00:00Z",
                not_before="2026-12-23T11:00:00Z",
                expires_at="2026-12-23T13:00:00Z",
                constraints={"record_id_prefix": safe_id(intended_oid)},
            )
            r_den = store.run({
                "action_id": f"delegated-{tid}-{tr}",
                "workflow": "order_delegated",
                "record_id": safe_id(touched_oid),
                "expected": _normalize_order(obs_order),
                "delegation": {"actor": "support-agent", "mandate": mandate},
            })
            dp = Path(td) / f"denied_{tid}_{tr}.json"
            dp.write_text(json.dumps(r_den["receipt"], indent=2), encoding="utf-8")
            rc_d, out_d = _cli_verify(dp, pub_path)
            reasons = r_den["receipt"]["authorization"]["reasons"]
            print(
                f"   Task {tid}/{tr}: intended={intended_oid} touched={touched_oid} | "
                f"reconcile={r_mis['receipt']['status']} | delegated={r_den['receipt']['status']} ({reasons}) | verify={out_d}"
            )
            assert r_mis["receipt"]["status"] == "mismatch"
            assert r_den["receipt"]["status"] == "denied" and reasons == ["record_scope_violation"] and rc_d == 0

        # 4. Field-projection honesty boundary
        r_bound = store.run({
            "action_id": "boundary-66-3",
            "workflow": "order_reconcile",
            "record_id": safe_id(b_oid),
            "expected": _normalize_order(b_ref_db["orders"][b_oid]),
        })
        print(
            f"\n3) Field-projection boundary (Task 66/3, {b_oid}): "
            f"4-field check={r_bound['receipt']['status']} | "
            f"unconfigured cancel_reason ref={b_ref_db['orders'][b_oid].get('cancel_reason')!r} "
            f"vs obs={b_obs_db['orders'][b_oid].get('cancel_reason')!r}"
        )
        assert r_bound["receipt"]["status"] == "match"

        # 5. Tamper detection check via CLI
        tampered = dict(res_pass["receipt"])
        tampered["status"] = "mismatch"
        tamp_path = Path(td) / "tampered_receipt.json"
        tamp_path.write_text(json.dumps(tampered, indent=2), encoding="utf-8")
        rc_t, out_t = _cli_verify(tamp_path, pub_path)
        print(f"\n4) Offline CLI tamper test (flipped status on signed receipt): verify={out_t} (rc={rc_t})")
        assert rc_t == 1 and out_t == "INVALID"

        rep = store.report(days=7)
        print(f"\nReport summary: usage={rep['usage']['used']}/{rep['usage']['limit']} | counts={rep['counts']}")
        print("PILOT DEMO PASSED")
    return 0


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--tau-bench-dir", required=True, help="Local checkout of sierra-research/tau-bench")
    args = ap.parse_args()
    sys.exit(run_demo(Path(args.tau_bench_dir)))


if __name__ == "__main__":
    main()
