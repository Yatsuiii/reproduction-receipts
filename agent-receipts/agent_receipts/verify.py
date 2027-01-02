"""Checking side: verify a receipt, compute stale calls, replay deterministic calls. Needs only the receipt and pinned trust."""
from __future__ import annotations

import inspect
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable

from .canon import canonical, record_hash, sha256_json
from .pqc import (
    PQ_FORMAT,
    PQUnavailable,
    _reject_json_constant,
    _unique_pairs,
    is_valid_key_id,
    key_matches,
    resolve_trust,
    signature_valid,
    verify_checkpoint_doc,
)


def _split_jsonl_lines(text: str) -> list[str]:
    """Split JSONL strictly on LF/CRLF so Unicode line separators (U+2028/U+2029/U+0085) inside strings stay intact."""
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    return [ln[:-1] if ln.endswith("\r") else ln for ln in lines]


FORMAT = "agent-receipts/0"
FAILURES = (
    "malformed", "bad_signature", "untrusted_key", "key_revoked", "chain_broken", "sequence",
    "session_mismatch", "unclosed", "count_mismatch", "clock_backwards", "digest_mismatch",
    "anchor_mismatch", "anchor_missing", "anchor_malformed", "anchor_untrusted_log",
    "anchor_set_invalid", "anchor_inclusion_invalid", "anchor_checkpoint_invalid",
    "anchor_key_mismatch", "anchor_bad_signature", "anchor_late", "unsupported_crypto",
    "legacy_disallowed", "duplicate_call_id",
)
WARNINGS = ("stale",)
UNKNOWN_ONLY_FAILURES = frozenset(("anchor_missing", "unsupported_crypto"))

_COMMON_LEGACY = {"type": str, "format": str, "session": str, "seq": int, "t": (int, float), "key": str, "sig": str}
_COMMON_PQ = {
    "type": str, "format": str, "session": str, "seq": int, "t": (int, float),
    "algorithm": str, "key_id": str, "purpose": str, "sig": str,
}
_BY_TYPE = {
    "open": {"actor": str, "meta": dict},
    "call": {"tool": str, "args_sha256": str, "status": str, "t_start": (int, float), "sources": list,
             "derived_from": list, "replayable": bool},
    "close": {"count": int},
}


@dataclass
class Finding:
    code: str
    line: int          # 1-based line in the file
    seq: int | None
    detail: str

    def __str__(self):
        where = f"line {self.line}" + (f" (seq {self.seq})" if self.seq is not None else "")
        return f"{self.code:16} {where}: {self.detail}"


@dataclass
class Report:
    path: str
    findings: list = field(default_factory=list)
    stale: list = field(default_factory=list)
    actor: str | None = None
    session: str | None = None
    calls: int = 0
    close_hash: str | None = None
    format: str | None = None
    legacy: bool = False
    post_quantum: bool = False

    @property
    def ok(self) -> bool:
        return not any(f.code in FAILURES for f in self.findings)

    @property
    def verdict_class(self) -> str:
        if self.ok:
            return "VALID"
        fail_codes = {f.code for f in self.findings if f.code in FAILURES}
        if fail_codes and fail_codes.issubset(UNKNOWN_ONLY_FAILURES):
            return "UNKNOWN"
        return "INVALID"

    @property
    def abstention(self) -> bool:
        return self.verdict_class == "UNKNOWN"

    def codes(self) -> set:
        return {f.code for f in self.findings} or {"ok"}

    def add(self, code, line, seq, detail):
        self.findings.append(Finding(code, line, seq, detail))

    def to_dict(self) -> dict:
        return {
            "path": self.path, "ok": self.ok, "verdict_class": self.verdict_class,
            "abstention": self.abstention, "codes": sorted(self.codes()),
            "actor": self.actor, "session": self.session, "calls": self.calls,
            "close_hash": self.close_hash, "format": self.format,
            "legacy": self.legacy, "post_quantum": self.post_quantum,
            "stale": self.stale, "findings": [f.__dict__ for f in self.findings],
        }

    def __str__(self):
        head = "VALID" if self.ok else "INVALID"
        lines = [f"{head}: {self.path}  actor={self.actor} session={self.session} calls={self.calls} format={self.format}"]
        lines += [f"  {f}" for f in self.findings]
        if self.close_hash:
            lines.append(f"  close hash (anchor): {self.close_hash}")
        return "\n".join(lines)


def _read(path: Path, report: Report) -> list:
    """Return [(line_no, record_or_None)]."""
    try:
        text = path.read_bytes().decode("utf-8")
    except UnicodeDecodeError as e:
        report.add("malformed", 1, None, f"not UTF-8: {e.reason}")
        return [(1, None)]
    out = []
    for i, raw in enumerate(_split_jsonl_lines(text), 1):
        if not raw.strip(" \t\r"):
            continue
        try:
            rec = json.loads(raw, parse_constant=_reject_json_constant, object_pairs_hook=_unique_pairs)
        except (json.JSONDecodeError, ValueError) as e:
            report.add("malformed", i, None, f"not JSON: {getattr(e, 'msg', str(e))}")
            out.append((i, None))
            continue
        if not isinstance(rec, dict):
            report.add("malformed", i, None, "record is not an object")
            out.append((i, None))
            continue
        try:
            canonical(rec)
        except (TypeError, ValueError) as e:
            seq = rec.get("seq") if type(rec.get("seq")) is int else None
            report.add("malformed", i, seq, f"non-canonical JSON value: {e}")
            out.append((i, None))
            continue
        rec_kind = rec.get("type")
        if not isinstance(rec_kind, str):
            rec_kind = None
        fmt = rec.get("format")
        common = _COMMON_PQ if fmt == PQ_FORMAT else _COMMON_LEGACY
        need = dict(common, **_BY_TYPE.get(rec_kind, {}))
        bad = [k for k, t in need.items() if not isinstance(rec.get(k), t) or (isinstance(rec.get(k), bool) and t is not bool)]
        if fmt == PQ_FORMAT and "key" in rec:
            bad.append("key")
        if fmt == PQ_FORMAT and not is_valid_key_id(rec.get("key_id")):
            bad.append("key_id")
        if rec_kind not in _BY_TYPE:
            bad.append("type")
        if "prev" not in rec or not (rec["prev"] is None or isinstance(rec["prev"], str)):
            bad.append("prev")
        if rec.get("type") == "call":
            if isinstance(rec.get("sources"), list) and not all(isinstance(s, str) for s in rec["sources"]):
                bad.append("sources")
            if isinstance(rec.get("derived_from"), list) and not all(type(s) is int for s in rec["derived_from"]):
                bad.append("derived_from")
        if bad:
            report.add("malformed", i, rec.get("seq") if type(rec.get("seq")) is int else None,
                       "missing or wrong type: " + ", ".join(sorted(set(bad))))
            out.append((i, None))
            continue
        out.append((i, rec))
    return out


def _sig_ok(rec: dict, pinned_key: str) -> bool:
    return signature_valid(rec, pinned_key)


def verify(
    path,
    *,
    trusted: dict | None = None,
    anchor: str | None = None,
    revoked: Iterable[str] = (),
    check_signatures: bool = True,
    anchor_bundle: dict | None = None,
    log_keys: Iterable[bytes] = (),
    checkpoint: dict | None = None,
    witness_trust=None,
    require_anchor: bool = False,
    max_delay: float = 3600,
    require_pq: bool = True,
) -> Report:
    """Verify a receipt file strictly against externally pinned trust keys or a keyring.

    `trusted` maps actor -> tagged trust key string (or legacy 64-hex Ed25519 key), OR is an
    `agent-receipts/keyring-v1` multi-key trust store dict supporting `active`, `verify_only`,
    and `revoked` key statuses. Verification never trusts keys embedded inside a record.

    Defaults to `require_pq=True`. Pass `require_pq=False` explicitly to verify historical
    legacy `agent-receipts/0` (Ed25519) receipts; the returned Report sets
    `legacy=True, post_quantum=False`.

    For PQ receipts, `require_anchor=True` requires either an out-of-band `anchor` close hash
    or an independent PQ-signed `checkpoint` verified against `witness_trust`. Classical
    Rekor v1 `anchor_bundle` values are rejected for PQ receipts.

    `check_signatures=False` turns this into the unsigned-hash-chain baseline (legacy v0
    only; rejected for PQ receipts).
    """
    path = Path(path)
    report = Report(str(path))
    rows = _read(path, report)
    recs = [(ln, r) for ln, r in rows if r is not None]
    if not recs:
        report.add("malformed", 1, None, "no records")
        return report

    first_ln, first = recs[0]
    if first["type"] != "open":
        report.add("sequence", first_ln, first["seq"], "first record is not open")
    report.session = first["session"]
    report.actor = first.get("actor")
    report.format = first["format"]
    is_pq = report.format == PQ_FORMAT
    report.post_quantum = is_pq
    report.legacy = report.format == FORMAT

    open_key_ref = first.get("key_id") if is_pq else first.get("key")
    if require_pq and not is_pq:
        report.add("legacy_disallowed", first_ln, first["seq"], "ML-DSA receipt required (pass require_pq=False for legacy v0)")
    if is_pq and not check_signatures:
        report.add("unsupported_crypto", first_ln, first["seq"], "signature checking cannot be disabled for PQ receipts")

    want, key_status = resolve_trust(trusted, actor=report.actor, record=first)
    if check_signatures:
        if want is None:
            report.add("untrusted_key", first_ln, first["seq"], f"actor {report.actor!r} key is not in the trust list")
        else:
            if key_status == "revoked":
                report.add("key_revoked", first_ln, first["seq"], "signing key is revoked in the trust store")
            if not key_matches(first, want):
                report.add("untrusted_key", first_ln, first["seq"], "pinned key, key_id, purpose, or algorithm does not match")

    prev_rec, prev_ln, prev_t = None, None, None
    seen_call_ids: set[str] = set()
    for idx, (ln, r) in enumerate(rows):
        if r is None:                       # a malformed line breaks the chain for the next record
            prev_rec = None
            continue
        seq = r["seq"]
        if r.get("format") not in (FORMAT, PQ_FORMAT) or r.get("format") != report.format:
            report.add("malformed", ln, seq, "unknown or mixed receipt format")
        if check_signatures:
            if want is not None:
                try:
                    if not _sig_ok(r, want):
                        report.add("bad_signature", ln, seq, "signature, purpose, or algorithm does not verify")
                except PQUnavailable as exc:
                    report.add("unsupported_crypto", ln, seq, str(exc))
            cur_ref = r.get("key_id") if is_pq else (r.get("key") or "").lower()
            expected_ref = open_key_ref if is_pq else (open_key_ref or "").lower()
            if cur_ref != expected_ref:
                report.add("untrusted_key", ln, seq, "signed by a different key from the open record")
        if r["session"] != report.session:
            report.add("session_mismatch", ln, seq, f"session {r['session'][:12]}... is not this receipt's")
        if seq != idx:
            report.add("sequence", ln, seq, f"seq {seq} at position {idx}")
        if r["type"] == "open" and idx > 0:
            report.add("sequence", ln, seq, "open record after the start")
        if r["type"] == "close" and idx != len(rows) - 1:
            report.add("sequence", ln, seq, "close record before the end")
        if idx == 0:
            if r["prev"] is not None:
                report.add("chain_broken", ln, seq, "first record has a prev")
        elif prev_rec is None:
            report.add("chain_broken", ln, seq, "record before it is unreadable")
        elif r["prev"] != record_hash(prev_rec):
            report.add("chain_broken", ln, seq, f"prev does not match the hash of line {prev_ln}")
        if prev_t is not None and r["t"] < prev_t:
            report.add("clock_backwards", ln, seq, f"t {r['t']} is earlier than the record before ({prev_t})")
        if r["type"] == "call":
            report.calls += 1
            cid = r.get("call_id")
            if isinstance(cid, str) and cid:
                if cid in seen_call_ids:
                    report.add("duplicate_call_id", ln, seq, f"duplicate call_id {cid!r}")
                else:
                    seen_call_ids.add(cid)
            if r["t_start"] > r["t"]:
                report.add("clock_backwards", ln, seq, "t_start is after t")
            if r.get("args") is not None and sha256_json(r["args"]) != r["args_sha256"]:
                report.add("digest_mismatch", ln, seq, "inline args do not hash to args_sha256")
            if r.get("result") is not None and sha256_json(r["result"]) != r["result_sha256"]:
                report.add("digest_mismatch", ln, seq, "inline result does not hash to result_sha256")
        prev_rec, prev_ln, prev_t = r, ln, r["t"]

    last_ln, last = recs[-1]
    if rows[-1][1] is None or last["type"] != "close":
        report.add("unclosed", rows[-1][0], None, "last record is not a close: the receipt may be truncated")
    else:
        report.close_hash = record_hash(last)
        if last["count"] != report.calls:
            report.add("count_mismatch", last_ln, last["seq"], f"close says {last['count']} calls, file has {report.calls}")
    if anchor is not None and report.close_hash != anchor.lower():
        report.add("anchor_mismatch", last_ln, last["seq"],
                   f"close hash {str(report.close_hash)[:16]}... is not the published anchor {anchor[:16]}...")

    # Independent PQ signed checkpoint verification
    if checkpoint is not None:
        cp_issues = verify_checkpoint_doc(
            checkpoint,
            trusted_witnesses=witness_trust,
            session_id=report.session,
            close_hash=report.close_hash,
            record_count=len(rows),
            self_key_id=open_key_ref if is_pq else None,
        )
        for code, detail in cp_issues:
            report.add(code, last_ln, last["seq"], detail)

    if anchor_bundle is not None:
        from .rekor import verify_anchor
        for code, detail in verify_anchor(path, anchor_bundle, log_keys=list(log_keys), max_delay=max_delay,
                                          require=require_anchor):
            report.add(code, last_ln, last["seq"], detail)
    elif require_anchor:
        if is_pq:
            if checkpoint is None and anchor is None:
                report.add("anchor_missing", last_ln, last["seq"], "PQ receipt requires an independent checkpoint or anchor")
        else:
            from .rekor import verify_anchor
            for code, detail in verify_anchor(path, None, log_keys=list(log_keys), max_delay=max_delay, require=True):
                report.add(code, last_ln, last["seq"], detail)

    report.stale = stale_calls([r for _, r in recs], revoked)
    for ln, r in recs:
        if r["seq"] in report.stale and r["type"] == "call":
            report.add("stale", ln, r["seq"], "uses a revoked source, directly or through derived_from")
    return report


def stale_calls(records: list, revoked: Iterable[str]) -> list:
    """Custody's rule: a call is stale if any source is revoked, or it was derived from a stale call."""
    revoked = set(revoked)
    if not revoked:
        return []
    stale = set()
    for r in sorted((r for r in records if r.get("type") == "call"), key=lambda r: r["seq"]):
        if revoked.intersection(r.get("sources", [])) or stale.intersection(r.get("derived_from", [])):
            stale.add(r["seq"])
    return sorted(stale)


@dataclass
class ReplayReport:
    results: dict = field(default_factory=dict)    # seq -> (code, detail)

    def codes(self) -> set:
        return {c for c, _ in self.results.values()}

    def by_seq(self) -> dict:
        return {str(k): v[0] for k, v in sorted(self.results.items())}

    def __str__(self):
        return "\n".join(f"  seq {k:>3} {c:16} {d}" for k, (c, d) in sorted(self.results.items()))


def _replay_plan(path, tools):
    """Yield (seq, record, fn) for calls to re-run; record skipped calls in the report."""
    rr = ReplayReport()
    todo = []
    for line in _split_jsonl_lines(Path(path).read_text(encoding="utf-8")):
        if not line.strip(" \t\r"):
            continue
        r = json.loads(line, parse_constant=_reject_json_constant, object_pairs_hook=_unique_pairs)
        if r.get("type") != "call":
            continue
        seq = r["seq"]
        if not r.get("replayable") or r["status"] == "fenced":
            rr.results[seq] = ("not_replayable", "not declared replayable" if not r.get("replayable") else "fenced")
        elif r.get("args") is None:
            rr.results[seq] = ("not_replayable", "args were redacted")
        elif tools.get(r["tool"]) is None:
            rr.results[seq] = ("not_replayable", f"no implementation given for {r['tool']}")
        else:
            todo.append((seq, r, tools[r["tool"]]))
    return rr, todo


def _judge(rr, seq, r, got):
    want = ("ok", r["result_sha256"]) if r["status"] == "ok" else ("error", r["error"])
    if got == want:
        rr.results[seq] = ("replay_match", "same result" if got[0] == "ok" else "same error")
    else:
        rr.results[seq] = ("replay_mismatch", f"recorded {want[0]} {str(want[1])[:24]}, re-run gave {got[0]} "
                                               f"{str(got[1])[:24]}")


def replay(path, tools: dict, *, encode: Callable | None = None) -> ReplayReport:
    """Re-run every call marked replayable with its recorded args and compare. Run `verify` first: replay trusts the file.
    Never re-runs a call that was not declared replayable, or that was fenced, or whose args were redacted.
    Use areplay() for async tools."""
    from .recorder import to_json
    encode = encode or to_json
    rr, todo = _replay_plan(path, tools)
    for seq, r, fn in todo:
        try:
            out = fn(**r["args"])
            if inspect.isawaitable(out):
                raise TypeError("async tool: use areplay()")
            got = ("ok", sha256_json(encode(out)))
        except Exception as e:
            got = ("error", f"{type(e).__name__}: {e}")
        _judge(rr, seq, r, got)
    return rr


async def areplay(path, tools: dict, *, encode: Callable | None = None) -> ReplayReport:
    """replay() for async tools (for example an MCP session's call_tool)."""
    from .recorder import to_json
    encode = encode or to_json
    rr, todo = _replay_plan(path, tools)
    for seq, r, fn in todo:
        try:
            out = fn(**r["args"])
            if inspect.isawaitable(out):
                out = await out
            got = ("ok", sha256_json(encode(out)))
        except Exception as e:
            got = ("error", f"{type(e).__name__}: {e}")
        _judge(rr, seq, r, got)
    return rr
