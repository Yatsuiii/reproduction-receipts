import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import run_callcheck_injections as day  # noqa: E402
from agent_receipts import Signer, verify  # noqa: E402
from agent_receipts import callcheck as cc  # noqa: E402
from agent_receipts.__main__ import main  # noqa: E402

TZ = ZoneInfo("Australia/Brisbane")

# Wording the phrases were not made for. PROMISES: 6 of 15 were caught before the phrases were widened to cover them.
# UNSEEN was written after that and the phrases were left alone: 4 of 12 read as promises. That is why a call where the agent
# named a day or time, with no booking tool, goes to a person. With that, one of the 12 still slips through.
PROMISES = [
    "Perfect, I've got you booked in for Thursday at ten.", "Awesome, that's all booked for you.", "Okay, you're down for Monday at 9 AM.",
    "Your appointment has been confirmed for the 16th.", "Great news, we have you scheduled for Friday.", "Alright, I have you down for 2 PM Tuesday.",
    "That's locked in for Wednesday morning.", "I've added you to the calendar for Friday at noon.", "Your booking's confirmed, see you then.",
    "All done! We'll see you Tuesday at 3.", "I went ahead and booked that for you.", "You are confirmed for December 17th at 1 PM.",
    "We've got you in for Thursday arvo.", "The technician is scheduled to arrive Friday at 8 AM.", "Okay, that's booked."]
UNSEEN = [
    "You're good to go for Saturday at 11.", "Your spot is saved for Monday at 4 PM.", "That's in the diary for Tuesday at 10.",
    "Booked! You'll get a text shortly.", "I've just popped you in for Friday at 1.", "We have you booked for Wednesday at noon.",
    "Okay, you're scheduled with Dana on Thursday.", "Your cleaning is confirmed for 9 AM on the 17th.", "Great, see you Friday at 2 PM.",
    "I was able to get you that 3 PM slot.", "Consider it done, Tuesday at 5.", "Your reservation is all set for Friday."]
UNSEEN_MISSED = ["Booked! You'll get a text shortly."]
NOT_PROMISES = [
    "Would you like me to book that for you?", "I can't confirm that booking right now.", "Once you're booked we'll send a text.",
    "Is your appointment already booked?", "I'll have someone call you to get that scheduled.", "We're fully booked on Friday.",
    "Let me check if that slot is booked.", "Your booking could not be completed.", "I wasn't able to get you scheduled.",
    "Do you want to be booked in for Monday?"]


def run(*args):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = main(["check-calls", *map(str, args)])
    return code, out.getvalue(), err.getvalue()


class CallCheck(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.td = Path(td.name)
        self.calls, self.cal, self.crm = day.write_day(self.td)

    def file(self, name, text):
        p = self.td / name
        p.write_text(text, encoding="utf-8")
        return p

    def test_frozen_day(self):
        got = {r["call_id"]: r["verdict"] for r in cc.check(
            cc.load_calls(self.calls), cc.load_rows(self.cal, TZ, ("start", "phone")), cc.load_rows(self.crm, TZ, ("created", "phone")), TZ)}
        self.assertEqual(got, day.EXPECTED)

    def test_report_and_exit_code(self):
        code, out, _ = run(self.calls, "--tz", "Australia/Brisbane", "--bookings", self.cal, "--crm", self.crm)
        self.assertEqual(code, 1)
        self.assertIn("24 calls: 11 with a mismatch, 3 to check by hand", out)

    def test_signed_receipt_verifies_and_holds_no_phone_numbers(self):
        (self.td / "k").write_text("07" * 32)
        rp = self.td / "r.jsonl"
        run(self.calls, "--tz", "Australia/Brisbane", "--bookings", self.cal, "--sign", self.td / "k", "--receipt", rp)
        self.assertTrue(verify(rp, trusted={"call-check": Signer.from_file(self.td / "k").public_hex}, require_pq=False).ok)
        self.assertNotIn("400000", rp.read_text())

    def test_google_calendar_json(self):
        g = {"items": [{"id": "x", "status": "confirmed", "created": "2026-12-14T00:00:00Z", "summary": "Job",
                        "description": "Caller 0400 000 101", "start": {"dateTime": "2026-12-15T15:00:00+10:00"}}] * 2}
        rows = cc.load_rows(self.file("g.json", json.dumps(g)), TZ, ("start", "phone"))
        self.assertEqual(len(rows), 1)
        self.assertEqual(cc.check(cc.load_calls(self.calls)[:1], rows, None, TZ)[0]["verdict"], "ok")

    def test_unusable_files_are_errors_not_a_clean_day(self):
        for name, text in [("empty.csv", "Start,Phone\n"), ("nophone.csv", "Start,Name\n2026-12-15T15:00,Al\n"),
                           ("dmy.csv", "Start,Phone\n03/04/2026 10:00,0400000101\n"), ("dateonly.csv", "Start,Phone\n2026-12-15,0400000101\n")]:
            with self.subTest(name):
                code, out, err = run(self.calls, "--tz", "Australia/Brisbane", "--bookings", self.file(name, text))
                self.assertEqual((code, out), (2, ""))
                self.assertIn("cannot compare", err)
        self.assertEqual(run(self.calls, "--tz", "Nowhere/Else", "--bookings", self.cal)[0], 2)
        self.assertEqual(run(self.file("none.json", "[]"), "--tz", "Australia/Brisbane", "--bookings", self.cal)[0], 2)

    def test_day_first_times_with_a_format(self):
        p = self.file("dmy.csv", "Start,Phone\n15/12/2026 03:00 PM,0400000101\n")
        rows = cc.load_rows(p, TZ, ("start", "phone"), time_format="%d/%m/%Y %I:%M %p")
        self.assertEqual(rows[0]["start"].isoformat(), "2026-12-15T15:00:00+10:00")

    def test_folder_of_calls_and_webhook_bodies(self):
        d = self.td / "calls"
        d.mkdir()
        for i, c in enumerate(cc.load_calls(self.calls)):
            (d / f"{i}.json").write_text(json.dumps({"event": "call_ended", "call": c}))
        self.assertEqual(len(cc.load_calls(d)), 24)

    def test_questions_and_refusals_are_not_promises(self):
        self.assertEqual([s for s in NOT_PROMISES if cc._claims(s, cc.BOOKED)], [])

    def test_unseen_promises(self):
        self.assertEqual([s for s in PROMISES if not cc._claims(s, cc.BOOKED)], [])
        self.assertEqual([s for s in UNSEEN if not cc._claims(s, cc.BOOKED) and not cc._names_a_time(s)], UNSEEN_MISSED)
        self.assertEqual(sum(cc._claims(s, cc.BOOKED) for s in UNSEEN), 4)

    def test_named_time_with_no_tool_is_listed_for_a_person(self):
        c = cc.load_calls(self.calls)[0]
        c["transcript_with_tool_calls"] = [{"role": "agent", "content": "Consider it done, Tuesday at 5."}]
        rows = cc.load_rows(self.file("o.csv", "Start,Phone\n2026-12-15T15:00,0499999999\n"), TZ, ("start", "phone"))
        self.assertEqual(cc.check([c], rows, None, TZ)[0]["verdict"], "cannot_check")


if __name__ == "__main__":
    unittest.main()
