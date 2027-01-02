"""Compare what a voice agent told callers with what the calendar or CRM holds. Reads exports, runs locally, sends nothing.

Calls are Retell get-call objects (a JSON list, JSON lines, a folder of .json files, or call-ended webhook bodies). Bookings are a CSV
or a Google Calendar `events.list` JSON. A tool reporting success is never taken as proof that a booking exists.

What the agent said is found with fixed phrases. A promise worded some other way still counts when a booking tool reported success;
with no tool, a call where the agent named a day or time goes on the list to check by hand, and one with neither is missed."""
from __future__ import annotations

import csv
import json
import re
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

# Fixed-offset non-DST fallback used only when the host lacks OS tzdata (e.g. Windows without the tzdata wheel).
# DST-observing zones MUST NOT be approximated here; install `tzdata` for full IANA support.
_FIXED_OFFSET_TZ_FALLBACK = {
    "UTC": timezone.utc,
    "ETC/UTC": timezone.utc,
    "AUSTRALIA/BRISBANE": timezone(timedelta(hours=10), name="Australia/Brisbane"),
    "ASIA/KOLKATA": timezone(timedelta(hours=5, minutes=30), name="Asia/Kolkata"),
    "ASIA/TOKYO": timezone(timedelta(hours=9), name="Asia/Tokyo"),
    "ASIA/SINGAPORE": timezone(timedelta(hours=8), name="Asia/Singapore"),
}


def resolve_tz(name: str):
    """Resolve an IANA timezone name reproducibly across Linux/macOS and Windows.

    Falls back to exact fixed-offset `datetime.timezone` only for non-DST zones when the
    OS lacks `tzdata`. Rejects bogus zone names and DST zones without `tzdata` explicitly.
    """
    if not isinstance(name, str) or not name.strip():
        raise BadInput("timezone name must be a non-empty string")
    clean = name.strip()
    try:
        return ZoneInfo(clean)
    except ZoneInfoNotFoundError as exc:
        fb = _FIXED_OFFSET_TZ_FALLBACK.get(clean.upper())
        if fb is not None:
            return fb
        raise BadInput(
            f"unknown or unavailable timezone {clean!r}; on Windows install tzdata (`pip install tzdata`) for DST zones"
        ) from exc

MISMATCH = ("missing", "wrong_time", "duplicate", "booked_after_error", "transfer_not_made", "no_row")
MEANING = {
    "missing": "agent said booked, no booking for this caller",
    "wrong_time": "agent said booked, this caller's booking is at another time",
    "duplicate": "the same caller is booked more than once at that time",
    "booked_after_error": "agent did not confirm a booking, but one exists",
    "transfer_not_made": "agent said it was connecting the caller, no transfer ran",
    "no_row": "no CRM row for this call",
    "cannot_check": "needs a person to look",
}
DAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
HOURS = ["twelve", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten", "eleven"]
MINUTES = {"fifteen": 15, "thirty": 30, "forty five": 45, "forty-five": 45}

_DONE = r"(?:booked|scheduled|confirmed|reserved|locked in|on the (?:calendar|schedule|books))"
BOOKED = re.compile(
    rf"\byou(?:'re| are) (?:all |now |officially )*(?:{_DONE}|set for|down for|in for)"
    rf"|\b(?:i|we)(?:'ve| have)?(?: just| now| got| gone ahead and| went ahead and| you| your| both| that| it| all)* (?:booked|scheduled|reserved|locked)\b"
    r"|\b(?:put|added|got|have) (?:you|that|it) (?:down|in|on|to the)\b"
    rf"|\b(?:that|it|everything|appointment|booking|visit|service|consultation|reservation|slot|job|technician|tech)(?: is|'s| has been)(?: all| now)* (?:{_DONE}|set for)"
    r"|\bsee you (?:on |at |then|today|tomorrow|this |next |mon|tue|wed|thu|fri|sat|sun)", re.I)
MOVING = re.compile(r"\b(?:connecting you|transferring you|putting you through|patching you through|(?:transfer|connect) you (?:now|over))\b", re.I)
NOT_A_CLAIM = re.compile(r"\b(?:not|unable|if|once|before|would you|want me|shall|should|can i|could|let me|fully)\b|n't\b", re.I)
BOOK_TOOL = re.compile(r"book|schedul|appointment|reserv", re.I)
NOT_BOOK_TOOL = re.compile(r"check|avail|get|list|find|look|fetch|cancel|delete", re.I)
CANCEL_TOOL = re.compile(r"cancel|delete|reschedul", re.I)
PHONE = re.compile(r"\+?\d[\d\s().-]{6,}\d")


class BadInput(ValueError):
    """The files cannot be compared. Raised instead of reporting a clean day."""


# -- reading --
def phones(value) -> set:
    """Last nine digits of every phone-like string, so +61 400 000 101 and 0400 000 101 agree."""
    found = (re.sub(r"\D", "", m) for m in PHONE.findall(str(value or "")))
    return {d[-9:] for d in found if len(d) >= 8}


def when(value, tz: ZoneInfo, fmt: str | None = None) -> datetime:
    s = str(value).strip()
    try:
        t = datetime.strptime(s, fmt) if fmt else datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        raise BadInput(f"cannot read the time {s!r}; pass --time-format, for example '%d/%m/%Y %I:%M %p'") from None
    if not fmt and not re.search(r"\d[T ]\d", s):
        raise BadInput(f"{s!r} is a date with no time of day")
    return t.replace(tzinfo=tz) if t.tzinfo is None else t.astimezone(tz)


def load_calls(path) -> list:
    p = Path(path)
    if p.is_dir():
        docs = [json.loads(f.read_text(encoding="utf-8")) for f in sorted(p.glob("*.json"))]
    else:
        text = p.read_text(encoding="utf-8")
        try:
            docs = json.loads(text)
        except json.JSONDecodeError:
            docs = [json.loads(ln) for ln in text.splitlines() if ln.strip()]
    if isinstance(docs, dict):
        docs = docs.get("items") or docs.get("calls") or [docs]
    calls = {}
    for d in docs:
        c = d.get("call", d)
        if "call_id" not in c:
            raise BadInput("found an entry with no call_id; this wants Retell call objects")
        calls[c["call_id"]] = c
    if not calls:
        raise BadInput(f"no calls in {path}")
    return list(calls.values())


COLUMNS = {
    "phone": r"phone|mobile|cell|caller", "start": r"^start|appointment (?:date|time)|booking (?:date|time)|scheduled",
    "created": r"created|added|logged", "status": r"status", "call_id": r"call.?id", "id": r"^(?:event|booking|appointment)?.?(?:id|uid)$",
}


def load_rows(path, tz: ZoneInfo, need: tuple, columns: dict | None = None, time_format: str | None = None) -> list:
    """Rows as {phones, start, created, call_id}. Cancelled rows are dropped."""
    text = Path(path).read_text(encoding="utf-8-sig")
    rows, columns = [], dict(columns or {})
    if text.lstrip()[:1] in "[{" and text.strip():
        doc = json.loads(text)
        for e in doc.get("items", []) if isinstance(doc, dict) else doc:
            if e.get("status") == "cancelled":
                continue
            start = (e.get("start") or {}).get("dateTime")
            if not start:
                continue   # all-day events are not appointments
            who = [e.get(k) for k in ("summary", "description", "location", "extendedProperties", "attendees")]
            rows.append({"phones": phones(json.dumps(who)), "start": when(start, tz), "call_id": None, "id": e.get("id"),
                         "created": when(e["created"], tz) if e.get("created") else None})
        if "created" in need:
            raise BadInput("the CRM file must be a CSV")
    else:
        reader = csv.DictReader(text.splitlines())
        heads = reader.fieldnames or []
        for k, pat in COLUMNS.items():
            columns.setdefault(k, next((h for h in heads if re.search(pat, h.strip().replace("_", " "), re.I)), None))
        for k, h in columns.items():
            if h and h not in heads:
                raise BadInput(f"{path} has no column {h!r}; it has {heads}")
        for k in need:
            if not columns[k] and not (k in ("phone", "created") and need[0] == "created" and columns["call_id"]):
                raise BadInput(f"cannot tell which column of {path} is the {k}; it has {heads}. Pass --column {k}=NAME")
        for r in reader:
            get = lambda k: (r.get(columns[k]) or "").strip() if columns[k] else ""   # noqa: E731
            if re.search(r"cancel|declin|reject", get("status"), re.I):
                continue
            rows.append({"phones": phones(get("phone")), "call_id": get("call_id") or None, "id": get("id") or None,
                         "start": when(get("start"), tz, time_format) if "start" in need else None,
                         "created": when(get("created"), tz, time_format) if get("created") else None})
    seen, out = set(), []
    for r in rows:
        if r["id"] and r["id"] in seen:
            continue
        seen.add(r["id"])
        out.append(r)
    if not out:
        raise BadInput(f"no usable rows in {path}")
    return out


# -- what the agent did and said --
def _failed(result: dict | None) -> bool:
    if result is None or result.get("successful") is False:
        return True
    try:
        body = json.loads(result.get("content") or "null")
    except ValueError:
        return bool(re.search(r"\berror\b|\bfailed\b|timed? ?out", result["content"], re.I))
    return isinstance(body, dict) and (body.get("success") is False or body.get("ok") is False or bool(body.get("error")))


def _find_time(args):
    for k, v in (args.items() if isinstance(args, dict) else ()):
        if isinstance(v, dict) and (t := _find_time(v)):
            return t
        if isinstance(v, str) and re.search(r"start|time|slot|date", k, re.I) and re.match(r"\d{4}-\d\d-\d\d[T ]\d\d:\d\d", v):
            return v
    return None


def _claims(text: str, pattern) -> bool:
    for sentence in re.split(r"(?<=[.!?])\s+", text.replace("\u2019", "'")):
        m = pattern.search(sentence)
        if m and not sentence.rstrip().endswith("?") and not NOT_A_CLAIM.search(sentence[:m.start()]):
            return True
    return False


def _names_a_time(text: str) -> bool:
    """The agent stated a day or clock time. Too loose to call a promise, enough to have a person read the call."""
    return any(spoken_time(x) != (None, None) and not x.rstrip().endswith("?") and not NOT_A_CLAIM.search(x)
               and not re.search(r"\b(?:open|close|closed|hours)\b", x, re.I) for x in re.split(r"(?<=[.!?])\s+", text))


def spoken_time(text: str):
    """(weekday, (hour, minute)) said in one utterance; None for a part that is absent or said more than one way."""
    t = text.lower()
    days = {d for d in DAYS if re.search(rf"\b{d}\b", t)}
    clocks = set()
    if not re.search(r"\bbetween\b|\bwindow\b|\d\s*(?:-|to|and|or)\s*\d", t):
        hours = "|".join(HOURS)
        for h, m, w, ap in re.findall(rf"\b(\d{{1,2}}|{hours})(?::(\d\d))?(?:[ -](thirty|fifteen|forty[ -]five))?\s*([ap])\.?m\b", t):
            hour = HOURS.index(h) if h in HOURS else int(h) % 12
            clocks.add((hour + (12 if ap == "p" else 0), int(m) if m else MINUTES.get(w, 0)))
    return (DAYS.index(days.pop()) if len(days) == 1 else None, clocks.pop() if len(clocks) == 1 else None)


def _disagrees(spoken, t: datetime) -> bool:
    day, clock = spoken
    return (day is not None and day != t.weekday()) or (clock is not None and clock != (t.hour, t.minute))


def read_call(call: dict, tz: ZoneInfo) -> dict:
    turns = call.get("transcript_with_tool_calls") or call.get("transcript_object")
    if turns is None and call.get("transcript"):
        turns = [{"role": "agent", "content": ln[6:]} for ln in call["transcript"].splitlines() if ln.startswith("Agent:")]
    results = {t.get("tool_call_id"): t for t in turns or [] if t.get("role") == "tool_call_result"}
    who = phones(call.get("to_number") if call.get("direction") == "outbound" else call.get("from_number"))
    attempts, cancelled, moved, said, spoken, moving, maybe = \
        [], False, call.get("disconnection_reason") == "call_transfer", False, (None, None), False, False
    for t in turns or []:
        if t.get("role") == "tool_call_invocation":
            name, failed = t.get("name", ""), _failed(results.get(t.get("tool_call_id")))
            if CANCEL_TOOL.search(name):
                cancelled = cancelled or not failed
            if re.search(r"transfer", name + " " + (t.get("type") or ""), re.I) and not re.match(r"get|check|find", name, re.I):
                moved = moved or not failed
            if (BOOK_TOOL.search(name) and not NOT_BOOK_TOOL.search(name)) or re.search(r"reschedul", name, re.I):
                try:
                    args = json.loads(t.get("arguments") or "{}")
                except ValueError:
                    args = {}
                start = _find_time(args)
                attempts.append({"start": when(start, tz) if start else None, "failed": failed})
                who |= phones(" , ".join(str(v) for k, v in args.items() if re.search(r"phone|mobile|cell|number", k, re.I)))
        elif t.get("role") == "agent":
            text = t.get("content") or ""
            moving = moving or _claims(text, MOVING)
            maybe = maybe or _names_a_time(text)
            if _claims(text, BOOKED):
                said = True
                got = spoken_time(text)
                spoken = got if got != (None, None) else spoken
    good = [a for a in attempts if not a["failed"]]
    wanted = [a["start"] for a in (good[-1:] if cancelled else good) or attempts[-1:] if a["start"]]
    return {"has_transcript": bool(turns), "phones": who, "said_booked": said, "tool_ok": bool(good), "attempts": attempts,
            "wanted": sorted(set(wanted)), "spoken": spoken, "not_connected": moving and not moved, "maybe": maybe}


# -- comparing --
def _say(t: datetime) -> str:
    return t.strftime("%a %d %b %H:%M")


def _check_booking(c: dict, began: datetime, bookings: list):
    mine = [b for b in bookings if b["phones"] & c["phones"]]
    claimed = c["said_booked"] or c["tool_ok"]
    if not claimed:
        late = [b for b in mine if b["start"] in c["wanted"] and (not b["created"] or b["created"] >= began)]
        if c["attempts"] and late:
            return "booked_after_error", f"booked for {_say(late[0]['start'])}, the booking tool had reported an error"
        if c["maybe"] and not c["attempts"] and not any(b["created"] and b["created"] >= began for b in mine):
            return "cannot_check", "agent named a day or time, no booking tool ran and no new booking was found"
        return None
    if not c["phones"]:
        return "cannot_check", "agent said booked, but the call has no phone number to look up"
    if not c["wanted"]:
        day_or_hour = c["spoken"] != (None, None)
        fresh = [b for b in mine if b["created"] and b["created"] >= began]
        near = [b for b in mine if day_or_hour and not _disagrees(c["spoken"], b["start"]) and b["start"] >= began]
        if not mine:
            return "missing", "agent said booked, no booking tool ran"
        if near or (fresh and not day_or_hour):
            return "ok", ""
        if day_or_hour:
            return "wrong_time", "said a different day or hour than " + ", ".join(_say(b["start"]) for b in mine)
        return "cannot_check", "no time in the call, and this caller's booking may be an older one"
    for t in c["wanted"]:
        n = sum(b["start"] == t for b in mine)
        if n == 0:
            if mine:
                return "wrong_time", f"asked for {_say(t)}, found " + ", ".join(_say(b["start"]) for b in mine)
            last = max(b["start"] for b in bookings)
            return "missing", f"nothing at {_say(t)}" + (f" (export ends {_say(last)}, check it goes that far)" if t > last else "")
        if n > 1:
            return "duplicate", f"{n} bookings at {_say(t)}"
    if all(_disagrees(c["spoken"], t) for t in c["wanted"]):
        return "wrong_time", f"told the caller a different day or hour than the booking, {_say(c['wanted'][-1])}"
    return "ok", ""


def check(calls: list, bookings: list | None, crm: list | None, tz: ZoneInfo, row_hours: float = 24) -> list:
    """One dict per call: call_id, phone, verdict (the first problem, else ok / no_claim) and every finding."""
    out = []
    for call in sorted(calls, key=lambda c: c.get("start_timestamp") or 0):
        if not call.get("start_timestamp"):
            raise BadInput(f"call {call['call_id']} has no start_timestamp")
        began = datetime.fromtimestamp(call["start_timestamp"] / 1000, tz)
        ended = datetime.fromtimestamp((call.get("end_timestamp") or call["start_timestamp"]) / 1000, tz)
        c, found, fine = read_call(call, tz), [], False
        if not c["has_transcript"]:
            found.append(("cannot_check", "no transcript in the export (Retell's v3 list-calls leaves it out; use get-call)"))
        elif bookings is not None and (r := _check_booking(c, began, bookings)):
            fine = r[0] == "ok"
            found += [] if fine else [r]
        if c["not_connected"]:
            found.append(("transfer_not_made", "said it was connecting the caller"))
        if crm is not None:
            ids = {r["call_id"] for r in crm if r["call_id"]}
            hit = call["call_id"] in ids or any(
                not r["call_id"] and r["phones"] & c["phones"] and r["created"] and began <= r["created"] <= ended + timedelta(hours=row_hours)
                for r in crm)
            if not hit and not c["phones"] and not ids:
                found.append(("cannot_check", "no phone number to look for in the CRM"))
            elif not hit:
                found.append(("no_row", "no row in the CRM file"))
        moved = c["has_transcript"] and not c["not_connected"] and call.get("disconnection_reason") == "call_transfer"
        out.append({"call_id": call["call_id"], "phone": call.get("from_number") or "hidden", "time": began.isoformat(),
                    "verdict": found[0][0] if found else "ok" if fine or moved else "no_claim",
                    "findings": [{"kind": k, "detail": d} for k, d in found]})
    return out


def report(results: list) -> str:
    n = Counter(f["kind"] for r in results for f in r["findings"])
    bad = sum(any(f["kind"] in MISMATCH for f in r["findings"]) for r in results)
    ask = sum(r["verdict"] == "cannot_check" for r in results)
    lines = [f"{len(results)} calls: {bad} with a mismatch, {ask} to check by hand"]
    for kind, meaning in MEANING.items():
        if n[kind]:
            lines += ["", f"{meaning} ({n[kind]})"]
            lines += [f"  {r['time'][11:16]}  {r['phone']:<16} {r['call_id']}  {f['detail']}"
                      for r in results for f in r["findings"] if f["kind"] == kind]
    return "\n".join(lines)
