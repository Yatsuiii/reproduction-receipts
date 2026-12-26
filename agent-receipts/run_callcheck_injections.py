"""Run the frozen made-up day through check-calls and two cheap baselines. Writes results/callcheck.json.
Exit 1 on any departure from callcheck_injections/EXPECTED.json."""
import csv
import json
import sys
import tempfile
from pathlib import Path
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE / "callcheck_injections")]

import cases  # noqa: E402
from agent_receipts import callcheck as cc  # noqa: E402

EXPECTED = json.loads((HERE / "callcheck_injections" / "EXPECTED.json").read_text(encoding="utf-8"))


def write_day(td: Path):
    calls, cal, crm = cases.build()
    (td / "calls.json").write_text(json.dumps(calls), encoding="utf-8")
    for name, rows in (("calendar.csv", cal), ("crm.csv", crm)):
        with open(td / name, "w", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, list(rows[0]))
            w.writeheader()
            w.writerows(rows)
    return td / "calls.json", td / "calendar.csv", td / "crm.csv"


def main() -> int:
    tz = ZoneInfo(cases.TZ)
    with tempfile.TemporaryDirectory() as td:
        a, b, c = write_day(Path(td))
        calls, books = cc.load_calls(a), cc.load_rows(b, tz, ("start", "phone"))
        got = {r["call_id"]: r["verdict"] for r in cc.check(calls, books, cc.load_rows(c, tz, ("created", "phone")), tz)}
    read = {x["call_id"]: cc.read_call(x, tz) for x in calls}
    # baselines: believe the booking tool's own result; or only ask whether the caller's number is in the calendar at all
    trust_tool = {i for i, r in read.items() if any(x["failed"] for x in r["attempts"])}
    phone_only = {i for i, r in read.items() if r["said_booked"] and not any(r["phones"] & x["phones"] for x in books)}
    bad = {i for i, v in EXPECTED.items() if v in cc.MISMATCH}
    fine = {i for i, v in EXPECTED.items() if v in ("ok", "no_claim")}
    flagged = {i for i, v in got.items() if v in cc.MISMATCH}
    score = lambda s: {"caught": len(s & bad), "false_alarms": len(s & fine)}   # noqa: E731
    departures = {i: [EXPECTED[i], got.get(i)] for i in EXPECTED if got.get(i) != EXPECTED[i]}
    out = {"format": "agent-receipts-callcheck/1", "data": "made up", "mismatches": len(bad), "fine_calls": len(fine),
           "check_calls": score(flagged), "baseline_trust_the_tool": score(trust_tool), "baseline_phone_in_calendar": score(phone_only),
           "departures": departures}
    (HERE / "results" / "callcheck.json").write_text(json.dumps(out, indent=1) + "\n", encoding="utf-8", newline="\n")
    print(json.dumps(out, indent=1))
    return 1 if departures else 0


if __name__ == "__main__":
    sys.exit(main())
