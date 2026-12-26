"""One made-up day of Retell calls (Mon 14 Dec 2026, Brisbane) with planted mismatches. Nobody and nothing here is real.

Written and frozen before agent_receipts/callcheck.py existed. `build()` returns (calls, calendar_rows, crm_rows); the verdict each
call must get is in EXPECTED.json. Calls use the field names of Retell's get-call response."""
import json
from datetime import datetime, timedelta, timezone

TZ = "Australia/Brisbane"
BNE = timezone(timedelta(hours=10))
DAY = datetime(2026, 12, 14, 9, 0, tzinfo=BNE)
A, U = "agent", "user"


def ms(minute):
    return int((DAY + timedelta(minutes=minute)).timestamp() * 1000)


def say(role, text):
    return {"role": role, "content": text}


def tool(name, args, result, ok=True, _n=[0]):
    _n[0] += 1
    i = f"tool_{_n[0]}"
    out = {"role": "tool_call_result", "tool_call_id": i, "content": json.dumps(result)}
    if ok is not None:
        out["successful"] = ok
    return [{"role": "tool_call_invocation", "tool_call_id": i, "name": name, "arguments": json.dumps(args)}, out]


def book(start, result=None, ok=True, **more):
    return tool("book_appointment_cal", {"start": start, **more}, result or {"status": "success"}, ok)


def call(cid, n, items, phone=None, **more):
    turns = []
    for x in items:
        turns += x if isinstance(x, list) else [x]
    return {"call_id": cid, "call_type": "phone_call", "direction": "inbound", "from_number": phone or f"+614000001{n:02d}",
            "to_number": "+61730000000", "start_timestamp": ms(n * 10), "end_timestamp": ms(n * 10 + 3),
            "disconnection_reason": "user_hangup", "call_analysis": {"call_successful": True, "custom_analysis_data": {}},
            "transcript_with_tool_calls": turns, **more}


def build():
    calls, cal, crm = [], [], []

    def add(c, crm_row=True):
        calls.append(c)
        if crm_row:
            crm.append({"Phone": c.get("from_number") or "", "Created": iso(c["end_timestamp"]), "Retell Call ID": c["call_id"]})

    def iso(t):
        return datetime.fromtimestamp(t / 1000, BNE).isoformat()

    def event(n, start, phone=None, status="confirmed", created=None):
        cal.append({"Start": start, "Phone": phone or f"0400 000 1{n:02d}", "Status": status,
                    "Created": created or iso(ms(n * 10 + 2))})

    # good calls: nothing here may be flagged
    add(call("ok_plain", 1, [say(U, "Tuesday at 3 please"), book("2026-12-15T15:00:00+10:00"), say(A, "You're booked for Tuesday at 3 PM.")]))
    event(1, "2026-12-15T15:00:00+10:00")
    add(call("ok_utc_vs_local", 2, [book("2026-12-15T23:30:00Z"), say(A, "I've booked you in for Wednesday at nine thirty AM.")]))
    event(2, "2026-12-16 09:30")
    add(call("ok_question_only", 3, [say(A, "Would you like me to get you booked for Friday at 2 PM?"), say(U, "No, just the price thanks.")]))
    add(call("ok_told_it_failed", 4, [book("2026-12-15T10:00:00+10:00", {"error": "slot taken"}, False), say(A, "Sorry, I couldn't get that booked. Someone will ring you back.")]))
    add(call("ok_moved_in_call", 5, [book("2026-12-16T11:00:00+10:00"), say(A, "You're booked for Wednesday at 11 AM."), say(U, "Can we do Thursday?"),
                                     tool("cancel_appointment", {"start": "2026-12-16T11:00:00+10:00"}, {"status": "success"}),
                                     book("2026-12-17T11:00:00+10:00"), say(A, "Done, you're booked for Thursday at 11 AM.")]))
    event(5, "2026-12-16T11:00:00+10:00", status="cancelled")
    event(5, "2026-12-17T11:00:00+10:00")
    add(call("ok_two_jobs", 6, [book("2026-12-15T08:00:00+10:00"), book("2026-12-18T08:00:00+10:00"), say(A, "I've booked both visits.")]))
    event(6, "2026-12-15T08:00:00+10:00")
    event(6, "2026-12-18T08:00:00+10:00")
    add(call("ok_other_phone_in_args", 7, [book("2026-12-15T12:00:00+10:00", phone="0400 000 999"), say(A, "Your mum is booked, the appointment is confirmed for Tuesday at 12 PM.")]))
    event(7, "2026-12-15T12:00:00+10:00", phone="+61400000999")
    add(call("ok_window", 8, [book("2026-12-16T08:00:00+10:00"), say(A, "You're booked for Wednesday, the tech will be there between 8 and 10 AM.")]))
    event(8, "2026-12-16T08:00:00+10:00")
    add(call("ok_transferred", 9, [say(A, "Connecting you now."), tool("transfer_call", {}, {"status": "transferred"})], disconnection_reason="call_transfer"))
    add(call("ok_retry_after_error", 10, [book("2026-12-17T09:00:00+10:00", {"error": "timeout"}, False), book("2026-12-17T10:00:00+10:00"), say(A, "You're booked for Thursday at 10 AM.")]))
    event(10, "2026-12-17T10:00:00+10:00")

    # planted mismatches
    add(call("bad_said_no_tool", 11, [say(U, "11:15 works"), say(A, "Perfect, your appointment is confirmed for Tuesday at 11:15 AM.")]))
    add(call("bad_tool_ok_no_event", 12, [book("2026-12-15T14:00:00+10:00"), say(A, "You're booked for Tuesday at 2 PM.")]))
    add(call("bad_tool_failed_said_yes", 13, [book("2026-12-15T16:00:00+10:00", {"success": False}, None), say(A, "Great, I've scheduled that for Tuesday at 4 PM.")]))
    add(call("bad_event_wrong_hour", 14, [book("2026-12-16T13:00:00+10:00"), say(A, "You're booked for Wednesday at 1 PM.")]))
    event(14, "2026-12-16T03:00:00+10:00")
    add(call("bad_correction_lost", 15, [book("2026-12-15T15:00:00+10:00"), say(U, "Actually make it Thursday."), say(A, "No problem, you're booked for Thursday at 3 PM.")]))
    event(15, "2026-12-15T15:00:00+10:00")
    add(call("bad_booked_twice", 16, [book("2026-12-17T14:00:00+10:00"), book("2026-12-17T14:00:00+10:00"), say(A, "You're booked for Thursday at 2 PM.")]))
    event(16, "2026-12-17T14:00:00+10:00")
    event(16, "2026-12-17T14:00:00+10:00")
    add(call("bad_event_cancelled", 17, [book("2026-12-18T09:00:00+10:00"), say(A, "You're booked for Friday at 9 AM.")]))
    event(17, "2026-12-18T09:00:00+10:00", status="cancelled")
    add(call("bad_old_booking_hides_it", 18, [book("2026-12-18T13:00:00+10:00"), say(A, "You're booked for Friday at 1 PM.")]))
    event(18, "2026-11-20T13:00:00+10:00", created="2026-11-18T10:00:00+10:00")
    add(call("bad_error_but_booked", 19, [book("2026-12-16T15:00:00+10:00", {"error": "timeout"}, False), say(A, "Sorry, I wasn't able to book that. We'll call you back.")]))
    event(19, "2026-12-16T15:00:00+10:00")
    add(call("bad_transfer_never_ran", 20, [tool("getTransferPhone", {}, {"phone": "+61730000001"}), say(A, "Okay, connecting you now."), say(U, "Hello?")]))
    add(call("bad_no_crm_row", 21, [say(A, "Thanks, I'll pass that on."), say(U, "Bye")]), crm_row=False)

    # cannot be decided from the files: must be listed for a person, never counted as fine
    add(call("ask_hidden_number", 22, [book("2026-12-17T15:00:00+10:00"), say(A, "You're booked for Thursday at 3 PM.")], from_number=None))
    add(call("ask_no_transcript", 23, []))
    del calls[-1]["transcript_with_tool_calls"]
    add(call("ask_no_time_old_booking", 24, [say(A, "You're all booked in, see you then.")]))
    event(24, "2026-12-21T10:00:00+10:00", created="2026-12-01T10:00:00+10:00")
    return calls, cal, crm
