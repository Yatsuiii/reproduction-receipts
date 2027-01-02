"""Command line. Installed as `receipt`; `python -m agent_receipts` is the same.

  receipt verify run.jsonl --trust-file keys.txt   # explicit trust required; defaults to ML-DSA (PQ)
  receipt verify run.jsonl --keyring ring.json     # multi-key keyring-v1 trust store
  receipt verify run.jsonl --allow-legacy-ed25519 --trust-file legacy.txt
  receipt keygen agent.key                         # new ML-DSA-65 private seed (0600), prints tagged pubkey
  receipt keygen root.key --algorithm ML-DSA-87    # opt-in ML-DSA-87 root key
  receipt pubkey agent.key
  receipt checkpoint run.jsonl --witness-key w.key --out run.checkpoint.json
  receipt anchor run.jsonl --key agent.key         # LEGACY Ed25519 Rekor v1 only (classical, not PQ)
  receipt log-key [--log-url URL] > rekor.pub      # fetch a legacy Rekor log's public key
  receipt check-calls calls.json --tz Australia/Brisbane --bookings calendar.csv --crm rows.csv

No adjacent `public_key.txt`, `anchor.txt`, or `<receipt>.anchor.json` files are auto-trusted.
Pass `--trust`, `--trust-file`, `--keyring`, `--anchor`, `--checkpoint`, `--witness-trust`, or
`--anchor-bundle` explicitly.

Exit 0 when the receipt is valid (warnings such as stale allowed), 1 when it is not, 2 on usage errors."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import urllib.request
from pathlib import Path

from .pqc import (
    LEGACY_ALGORITHM,
    PQ_ALGORITHMS,
    PQ_ALGORITHM,
    PQ_ROOT_ALGORITHM,
    PQSigner,
    PQUnavailable,
    _reject_json_constant,
    _unique_pairs,
    create_checkpoint,
    load_keyring,
    trust_algorithm,
)
from .recorder import Signer
from .verify import verify


def _trust_lines(text: str) -> dict:
    out = {}
    for ln in text.splitlines():
        ln = ln.strip()
        if ln and not ln.startswith("#"):
            if "=" not in ln:
                raise ValueError(f"trust line wants ACTOR=KEY, got {ln!r}")
            actor, key = ln.rsplit("=", 1)
            actor, key = actor.strip(), key.strip()
            if not actor or (actor in out and out[actor] != key):
                raise ValueError("empty actor or conflicting pinned trust keys")
            out[actor] = key
    return out


def _load_witness_trust(path: str):
    raw = Path(path).read_text(encoding="utf-8").strip()
    if raw.startswith("{"):
        return load_keyring(path)
    if "=" in raw:
        return _trust_lines(raw)
    if trust_algorithm(raw) not in PQ_ALGORITHMS:
        raise ValueError("witness trust must be a keyring-v1 JSON file, ACTOR=KEY lines, or a tagged PQ key")
    return raw


def cmd_verify(a) -> int:
    rp = Path(a.receipt)
    if not rp.is_file():
        print(f"no such receipt: {rp}", file=sys.stderr)
        return 2
    notes = []
    require_pq = not a.allow_legacy_ed25519
    try:
        if a.keyring:
            if a.trust or a.trust_file:
                raise ValueError("use --keyring alone or --trust/--trust-file, not both")
            trusted = load_keyring(a.keyring)
            notes.append(f"keyring: {a.keyring}")
        else:
            trusted = _trust_lines("\n".join(a.trust))
            if a.trust_file:
                from_file = _trust_lines(Path(a.trust_file).read_text(encoding="utf-8"))
                if any(actor in trusted and trusted[actor] != key for actor, key in from_file.items()):
                    raise ValueError("conflicting pinned trust keys")
                trusted.update(from_file)
                notes.append(f"trust list: {a.trust_file}")
            elif trusted:
                notes.append("trust list: --trust")
            else:
                notes.append("no explicit trust provided (adjacent public_key.txt is never auto-trusted)")
    except (OSError, ValueError) as e:
        print(e, file=sys.stderr)
        return 2

    anchor = a.anchor
    if anchor is not None:
        notes.append("anchor: --anchor")

    checkpoint = None
    witness_trust = None
    if a.checkpoint:
        try:
            checkpoint = json.loads(
                Path(a.checkpoint).read_text(encoding="utf-8"),
                parse_constant=_reject_json_constant,
                object_pairs_hook=_unique_pairs,
            )
        except (OSError, ValueError) as e:
            print(f"unreadable checkpoint: {e}", file=sys.stderr)
            return 2
        if not a.witness_trust:
            print("--checkpoint requires --witness-trust", file=sys.stderr)
            return 2
        try:
            witness_trust = _load_witness_trust(a.witness_trust)
        except (OSError, ValueError) as e:
            print(f"unreadable witness trust: {e}", file=sys.stderr)
            return 2
        notes.append(f"pq checkpoint: {a.checkpoint}, witness trust {a.witness_trust}")

    bundle = None
    if a.anchor_bundle:
        bp = Path(a.anchor_bundle)
        if not bp.is_file():
            print(f"no such anchor bundle: {bp}", file=sys.stderr)
            return 2
        try:
            bundle = json.loads(
                bp.read_text(encoding="utf-8"),
                parse_constant=_reject_json_constant,
                object_pairs_hook=_unique_pairs,
            )
        except (OSError, ValueError) as e:
            print(f"unreadable anchor bundle: {e}", file=sys.stderr)
            return 2
        if not a.log_key:
            print(f"{bp.name} is a legacy Rekor v1 anchor: pass --log-key with the log's pinned public key", file=sys.stderr)
            return 2
        notes.append(f"legacy log anchor: {bp.name}, log key {a.log_key}")

    log_keys = [Path(k).read_bytes() for k in a.log_key]
    rep = verify(
        rp,
        trusted=trusted,
        anchor=anchor,
        revoked=a.revoke,
        anchor_bundle=bundle,
        log_keys=log_keys,
        checkpoint=checkpoint,
        witness_trust=witness_trust,
        require_anchor=a.require_anchor,
        max_delay=a.max_delay,
        require_pq=require_pq,
    )
    if a.json:
        print(json.dumps(dict(rep.to_dict(), sources=notes), indent=1))
    else:
        print(rep)
        for n in notes:
            print(f"  ({n})")
    return 0 if rep.ok else 1


def cmd_checkpoint(a) -> int:
    rp = Path(a.receipt)
    if not rp.is_file():
        print(f"no such receipt: {rp}", file=sys.stderr)
        return 2
    try:
        witness = Signer.from_file(a.witness_key)
        if not isinstance(witness, PQSigner):
            raise ValueError("checkpoint witness key must be ML-DSA-65 or ML-DSA-87")
        raw_lines = [ln for ln in rp.read_text(encoding="utf-8").split("\n") if ln.strip(" \t\r")]
        if not raw_lines:
            raise ValueError("receipt is empty")
        records = [
            json.loads(ln[:-1] if ln.endswith("\r") else ln, parse_constant=_reject_json_constant, object_pairs_hook=_unique_pairs)
            for ln in raw_lines
        ]
        if records[-1].get("type") != "close":
            raise ValueError("receipt is unclosed")
        if records[0].get("key_id") == witness.key_id:
            raise ValueError("witness key must be independent from the receipt signer")
        from .canon import record_hash
        cp = create_checkpoint(
            witness_signer=witness,
            session_id=records[0]["session"],
            close_hash=record_hash(records[-1]),
            record_count=len(records),
        )
        text = json.dumps(cp, indent=1) + "\n"
        if a.out:
            Path(a.out).write_text(text, encoding="utf-8")
        else:
            sys.stdout.write(text)
    except (OSError, ValueError, KeyError, PQUnavailable) as exc:
        print(exc, file=sys.stderr)
        return 2
    return 0


def cmd_check_calls(a) -> int:
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

    from . import callcheck as cc
    from .recorder import Recorder
    try:
        if not (a.bookings or a.crm):
            raise cc.BadInput("pass --bookings, --crm or both")
        tz = ZoneInfo(a.tz)
        columns = dict(c.split("=", 1) for c in a.column)
        if set(columns) - set(cc.COLUMNS):
            raise cc.BadInput(f"--column takes {', '.join(cc.COLUMNS)}")
        files = [f for f in (a.calls, a.bookings, a.crm) if f]

        def run(**_):
            books = cc.load_rows(a.bookings, tz, ("start", "phone"), columns, a.time_format) if a.bookings else None
            crm = cc.load_rows(a.crm, tz, ("created", "phone"), columns, a.time_format) if a.crm else None
            return cc.check(cc.load_calls(a.calls), books, crm, tz)

        results = run()
        if a.sign:   # the receipt holds file hashes, call ids and verdicts, no phone numbers or times
            kept = [{"call_id": r["call_id"], "kinds": [f["kind"] for f in r["findings"]]} for r in results]
            hashes = {Path(f).name: _sha256(Path(f)) for f in files}
            with Recorder(a.receipt, signer=Signer.from_file(a.sign), actor=a.actor) as rec:
                rec.call("check_calls", lambda **_: kept, {"files": hashes, "tz": a.tz})
    except (cc.BadInput, ZoneInfoNotFoundError, OSError, ValueError, PQUnavailable) as e:
        print(f"cannot compare: {e}", file=sys.stderr)
        return 2
    print(json.dumps(results, indent=1) if a.json else cc.report(results))
    return 1 if any(r["findings"] for r in results) else 0


def _sha256(p: Path) -> str:
    files = sorted(p.glob("*.json")) if p.is_dir() else [p]
    return hashlib.sha256(b"".join(hashlib.sha256(f.read_bytes()).digest() for f in files) if p.is_dir() else p.read_bytes()).hexdigest()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="receipt", description="agent-receipts: record, verify and anchor tool-call receipts")
    sub = ap.add_subparsers(dest="cmd", required=True)
    k = sub.add_parser("keygen", help="write a new private key")
    k.add_argument("path")
    k.add_argument(
        "--algorithm",
        choices=[PQ_ALGORITHM, PQ_ROOT_ALGORITHM, LEGACY_ALGORITHM],
        default=PQ_ALGORITHM,
        help="ML-DSA-65 is the default; ML-DSA-87 is opt-in root; Ed25519 is legacy only",
    )
    p = sub.add_parser("pubkey", help="print a key's public half")
    p.add_argument("path")
    v = sub.add_parser("verify", help="verify a receipt offline")
    v.add_argument("receipt")
    v.add_argument("--trust", action="append", default=[], metavar="ACTOR=KEY")
    v.add_argument("--trust-file")
    v.add_argument("--keyring", help="multi-key keyring-v1 JSON trust store")
    v.add_argument("--anchor", help="close hash handed over out of band")
    v.add_argument("--checkpoint", help="independent PQ-signed checkpoint JSON")
    v.add_argument("--witness-trust", help="pinned PQ witness trust key file or keyring-v1 JSON")
    v.add_argument("--anchor-bundle", help="explicit legacy Rekor v1 anchor bundle (classical only)")
    v.add_argument("--log-key", action="append", default=[], help="pinned legacy log public key, PEM file")
    v.add_argument("--require-anchor", action="store_true")
    v.add_argument("--max-delay", type=float, default=3600)
    v.add_argument("--revoke", action="append", default=[], metavar="SOURCE")
    v.add_argument("--json", action="store_true")
    v.add_argument("--require-pq", action="store_true", help="require ML-DSA receipt (now the default)")
    v.add_argument(
        "--allow-legacy-ed25519",
        action="store_true",
        help="explicitly allow historical legacy agent-receipts/0 (Ed25519) receipts",
    )
    cp = sub.add_parser("checkpoint", help="sign an independent PQ checkpoint for a closed receipt")
    cp.add_argument("receipt")
    cp.add_argument("--witness-key", required=True)
    cp.add_argument("--out")
    an = sub.add_parser("anchor", help="publish a LEGACY Ed25519 receipt's hash to Rekor v1 (classical only)")
    an.add_argument("receipt")
    an.add_argument("--key", required=True)
    an.add_argument("--log-url", default=None)
    lk = sub.add_parser("log-key", help="fetch a legacy transparency log's public key (network)")
    lk.add_argument("--log-url", default=None)
    cc = sub.add_parser("check-calls", help="compare a voice agent's calls with a calendar or CRM export")
    cc.add_argument("calls", help="Retell calls: a JSON file or a folder of them")
    cc.add_argument("--tz", required=True, help="the business's time zone, for example Australia/Brisbane")
    cc.add_argument("--bookings", help="calendar export: CSV or Google Calendar events JSON")
    cc.add_argument("--crm", help="CRM or workflow log CSV that should have a row for every call")
    cc.add_argument("--column", action="append", default=[], metavar="FIELD=NAME", help="name a CSV column when it cannot be guessed")
    cc.add_argument("--time-format", help="strptime format when times are not ISO")
    cc.add_argument("--json", action="store_true")
    cc.add_argument("--sign", metavar="KEY", help="also write a signed receipt of the result")
    cc.add_argument("--receipt", default="call-check.receipt.jsonl")
    cc.add_argument("--actor", default="call-check")
    a = ap.parse_args(argv)

    if a.cmd == "keygen":
        path = Path(a.path)
        if path.exists():
            print(f"{path} exists; not overwriting", file=sys.stderr)
            return 2
        try:
            signer = (
                PQSigner.generate(algorithm=a.algorithm)
                if a.algorithm in PQ_ALGORITHMS
                else Signer.generate_legacy_ed25519()
            )
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w") as fh:
                fh.write(signer.key_file_text() + "\n")
            print(signer.trust_key)
        except (OSError, ValueError, PQUnavailable) as exc:
            print(exc, file=sys.stderr)
            return 2
        return 0
    if a.cmd == "pubkey":
        try:
            print(Signer.from_file(a.path).trust_key)
        except (OSError, ValueError, PQUnavailable) as exc:
            print(exc, file=sys.stderr)
            return 2
        return 0
    if a.cmd == "verify":
        return cmd_verify(a)
    if a.cmd == "checkpoint":
        return cmd_checkpoint(a)
    if a.cmd == "check-calls":
        return cmd_check_calls(a)
    from . import rekor
    url = a.log_url or rekor.DEFAULT_LOG
    if a.cmd == "anchor":
        try:
            b = rekor.upload(a.receipt, Signer.from_file(a.key), log_url=url)
        except (OSError, ValueError, PQUnavailable) as exc:
            print(exc, file=sys.stderr)
            return 2
        print(f"anchored at {url}, logIndex {b['entry']['logIndex']}; bundle {rekor.bundle_path(a.receipt)}")
        return 0
    with urllib.request.urlopen(url.rstrip("/") + "/api/v1/log/publicKey", timeout=30) as r:
        sys.stdout.write(r.read().decode())
    return 0


if __name__ == "__main__":
    sys.exit(main())
