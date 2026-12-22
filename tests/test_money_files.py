"""What each line and each set-aside amount counts for, on made-up files with damage of every kind seen or reported.
The same cases run in Shot List Maker and Sync Pitch Kit; Draft Stills and Status Board are asked too when they are checked out
beside this program. Nothing here calls anything that costs money. A fake client stands in for the paid service."""
import json
import subprocess
import sys
import types
from pathlib import Path

import pytest

from shotlist_maker import cli
from shotlist_maker import creditcore as cc

NOW = cc._dt.datetime.now().isoformat(timespec="seconds")
MONTH = NOW[:7]
LAST = (cc._dt.date.today().replace(day=1) - cc._dt.timedelta(days=1)).isoformat() + "T23:59:59"
HUGE, DEEP, NO = 10 ** 400, "[" * 100_000, "refuses"


def row(**more) -> bytes:
    return json.dumps({"time": NOW, "program": "shotlist-maker", "cost_usd": 0.3, **more}, ensure_ascii=False).encode() + b"\n"


def held(**more) -> bytes:
    return json.dumps({"a": {"time": NOW, "usd": 0.5, "program": "x", **more}}, ensure_ascii=False).encode()


def two(usd) -> bytes:
    return json.dumps({k: {"time": NOW, "usd": usd} for k in "ab"}).encode()


# name: (usage log, set-aside file, what the month comes to)
CASES = {
    "no files": (None, None, 0), "one call and one amount set aside": (row(), held(), 0.8), "empty files": (b"", b"", NO), "blank lines": (b"\n\n  \n", None, 0),
    "cost is true": (row(cost_usd=True), None, NO), "cost is negative": (row(cost_usd=-1), None, NO), "cost is not a number": (row(cost_usd=float("nan")), None, NO),
    "cost is infinite": (row(cost_usd=float("inf")), None, NO), "cost is text": (row(cost_usd="1"), None, NO), "cost is a list": (row(cost_usd=[1]), None, NO), "no cost": (row(cost_usd=None), None, NO),
    "only an estimate": (row(cost_usd=None, estimated_cost_usd=0.4), None, 0.4), "good cost, bad reserve": (row(cap_charge_usd="x"), None, NO), "good cost, huge reserve": (row(cap_charge_usd=HUGE), None, NO),
    "cost labelled unknown, higher than its reserve": (row(cost_usd=5, cap_charge_usd=1, cost_status="unknown_actual"), None, 5),
    "huge whole number": (row(cost_usd=HUGE), None, NO), "huge whole number, estimate": (row(cost_usd=None, estimated_cost_usd=HUGE), None, NO), "huge negative whole number": (row(cost_usd=-HUGE), None, NO),
    "two of 1e308": (row(cost_usd=1e308) * 2, None, NO), "two of 10^308": (row(cost_usd=10 ** 308) * 2, None, NO), "log and set aside overflow together": (row(cost_usd=1e308), held(usd=1e308), NO),
    "no time": (b'{"cost_usd": 1}\n', None, NO), "compact time": (row(time="20261221"), None, NO), "time is a number": (row(time=20261221), None, NO), "date only": (row(time=NOW[:10]), None, 0.3),
    "time with Z": (row(time=NOW + "Z"), None, 0.3), "time with a zone": (row(time=NOW + "-07:00"), None, 0.3), "week date": (row(time="2026-W52-1"), None, NO), "year 1": (row(time="0001-01-01T00:00:00"), None, NO), "the PC clock at its default": (row(time="1980-01-01T00:00:00"), None, NO), "set aside: year 1": (row(), held(time="0001-01-01T00:00:00"), NO),
    "title with U+2028": (row(item="Verse\u2028Two") + row(), None, 0.6), "title with U+2029": (row(item="a\u2029b"), None, 0.3), "title with U+0085": (row(item="a\u0085b"), None, 0.3),
    "title with every other separator": (row(item="a\x0b\x0c\x1c\x1d\x1e\r\nb"), None, 0.3), "Windows line ends": ((row() * 2).replace(b"\n", b"\r\n"), None, 0.6), "old Mac line ends": ((row() * 2).replace(b"\n", b"\r"), None, 0.6),
    "a separator does not hide a cut line": (row(item="a\u2028b") + b'{"time":"20', None, NO), "two records on one line": (row().strip() + row(), None, NO), "two records with U+2028 between": (row().strip() + "\u2028".encode() + row(), None, NO),
    "a broken letter in a title": (row(item="caf#").replace(b"#", b"\xe9"), None, 0.3), "a broken letter in a cost": (b'{"time":"' + NOW.encode() + b'","cost_usd":1\xe9}\n', None, NO), "a broken letter in the word cost_usd": (row().replace(b"cost_usd", b"cost_\xe9sd"), None, NO),
    "byte-order mark": (b"\xef\xbb\xbf" + row(), None, NO), "zeros after a power cut": (row() + b"\0\0\0", None, NO), "saved as UTF-16": (row().decode().encode("utf-16"), None, NO),
    "deeply nested line": (row() + DEEP.encode() + b"\n", None, NO), "deeply nested inside a good line": (row()[:-2] + b', "x": ' + DEEP.encode() + b"]" * 100_000 + b"}\n", None, NO),
    "cut line": (row() + b'{"time":"20', None, NO), "a list": (row() + b"[1]\n", None, NO), "a bare number": (row() + b"5\n", None, NO),
    "last month": (row(time=LAST), held(time=LAST), 0), "a later month": (row(time="2099-01-01T00:00:00"), None, 0), "cost nothing": (row(cost_usd=0), None, 0), "a thousand tiny costs": (row(cost_usd=4e-7) * 1000, None, 0.0004),
    "before and after a call": (row(intent_id="i", cost_usd=None, cap_charge_usd=1.0) + row(intent_id="i", cost_usd=0.2, cap_charge_usd=0.2), None, 0.2),
    "before last month, after this month": (row(intent_id="i", time=LAST) + row(intent_id="i"), None, 0.3), "after a call, then damaged": (row(intent_id="i") + row(intent_id="i", cost_usd="x"), None, NO),
    "the same id in two programs": (row(intent_id="i") + row(intent_id="i", program="sync-pitch-kit", cost_usd=0.4), None, 0.7), "the same id, one without a program": (row(intent_id="i") + row(intent_id="i", program=None), None, 0.6),
    "the same id in two programs, each before and after": (b"".join(row(intent_id="i", program=p, cost_usd=c) for c in (1, 0.2) for p in ("a", "b")), None, 0.4),
    "ids that are not text": (row(intent_id=5) * 2, None, 0.6), "blank ids": (row(intent_id=" ") * 2, None, 0.6), "program is a list": (row(program=["x"], intent_id="i") * 2, None, 0.3),
    "set aside: empty": (row(), b"{}", 0.3), "set aside: cut": (row(), b'{"a": {"usd": 1', NO), "set aside: a list": (row(), b"[]", NO), "set aside: null": (row(), b"null", NO), "set aside: entry is a number": (row(), b'{"a": 1}', NO),
    "set aside: true": (row(), held(usd=True), NO), "set aside: text": (row(), held(usd="1"), NO), "set aside: negative": (row(), held(usd=-1), NO), "set aside: not a number": (row(), held(usd=float("nan")), NO), "set aside: no amount": (row(), b'{"a": {"time": "' + NOW.encode() + b'"}}', NO),
    "set aside: huge whole number": (row(), held(usd=HUGE), NO), "set aside: two of 10^308": (row(), two(10 ** 308), NO), "set aside: two of 1e308": (row(), two(1e308), NO),
    "set aside: no time": (row(), b'{"a": {"usd": 1}}', NO), "set aside: compact time": (row(), held(time="20261221"), NO), "set aside: Z": (row(), held(time=NOW + "Z"), 0.8), "set aside: title with U+2028": (row(), held(item="a\u2028b"), 0.8),
    "an old Draft Stills $0.00 with no price": (row(program="draft-stills", cost_usd=0.0, cost_basis="provider dashboard"), None, NO),  # the first Draft Stills: $0.00 meant no price
    "another program's $0.00 is a free call": (row(program="sync-pitch-kit", cost_usd=0.0), None, 0),
    "set aside: a broken letter": (row(), held(item="caf#").replace(b"#", b"\xe9"), NO), "set aside: byte-order mark": (row(), b"\xef\xbb\xbf" + held(), NO), "set aside: deeply nested": (row(), DEEP.encode(), NO),
}


def place(folder: Path, name: str) -> cc.UsageLog:
    folder.mkdir(parents=True, exist_ok=True)
    log = cc.UsageLog(folder / "usage.jsonl")
    for path, data in zip((log.path, log.reserved_path), CASES[name][:2]):
        if data is not None:
            path.write_bytes(data)
    return log


def files(log):
    return [p.read_bytes() if p.exists() else None for p in (log.path, log.reserved_path)]


@pytest.mark.parametrize("name", CASES)
def test_what_the_month_comes_to_and_whether_a_call_may_start(tmp_path, name):
    log, want = place(tmp_path, name), CASES[name][2]
    before, budget = files(log), cc.Budget(5, 150, log)
    if want == NO:
        with pytest.raises(cc.LedgerUnreadable):
            budget.month_spent()
        with pytest.raises(cc.LedgerUnreadable):
            budget.reserve(1.0, "x", "p")
        assert files(log) == before, "nothing is written or repaired"
        assert budget.month_report()["month_usd"] is None and budget.month_report()["month_error"]
    else:
        assert budget.month_spent() == pytest.approx(want, abs=1e-9) and budget.month_report() == {"month_usd": pytest.approx(want, abs=1e-9)}
        budget.release(budget.reserve(1.0, "x", "p"))
        assert files(log)[0] == before[0]


@pytest.mark.parametrize("name", CASES)
def test_the_report_never_crashes_and_never_shows_an_amount_it_cannot_know(tmp_path, home, capsys, name):
    log, want = place(home, name), CASES[name][2]
    before = files(log)
    assert cli.main(["usage", "--json"]) == 0
    report = json.loads(capsys.readouterr().out, parse_constant=lambda c: pytest.fail(f"{c} is not valid JSON"))
    assert cli.main(["usage"]) == 0
    text = capsys.readouterr().out
    assert "inf" not in text and "nan" not in text.lower().replace("finance", "")
    if want == NO:
        both = None if None in (report["total_usd"], report["running_or_unknown_usd"]) else report["total_usd"] + report["running_or_unknown_usd"]
        assert report["problems"] or both is None or both > 1e300
    else:
        assert report["problems"] == [] and report["total_usd"] + report["running_or_unknown_usd"] == pytest.approx(want, abs=1e-6)
    assert files(log) == before


def test_blank_or_damaged_token_counts_do_not_stop_the_report(tmp_path):
    log = cc.UsageLog(tmp_path / "usage.jsonl")
    log.path.write_bytes(b"".join(row(program="draft-stills", input_tokens=t, output_tokens=5) for t in (None, "x", True, float("inf"), float("nan"), -3, HUGE, [1], 7)))
    assert "9 calls, $2.70, 7 input / 45 output" in log.summary()
    assert log.report()["by_program"]["draft-stills"]["input_tokens"] == 7


def test_a_log_that_cannot_be_opened_is_reported_as_unknown(home, capsys):
    (home / "usage.jsonl").mkdir(parents=True)
    assert cli.main(["usage", "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["total_usd"] is None and report["calls"] is None and "can't be opened" in report["problems"][0]


# ---- a paid answer is never lost

class Answer:
    model, stop_reason = "claude-opus-5-5", "end_turn"
    content = [types.SimpleNamespace(type="text", text='{"ok": 1}')]
    usage = types.SimpleNamespace(input_tokens=10, output_tokens=10, iterations=None)


def paid(budget, during):
    class Stream:
        __enter__ = lambda self: self  # noqa: E731
        __exit__ = lambda self, *a: None  # noqa: E731

        def get_final_message(self):
            during()
            return Answer
    calls = []
    client = types.SimpleNamespace(beta=types.SimpleNamespace(messages=types.SimpleNamespace(stream=lambda **k: calls.append(1) or Stream())))
    return calls, lambda: cc.generate_json(client, settings=cc.CallSettings(), budget=budget, usage_log=budget.usage_log, program="p",
                                           label="l", system="s", user="u", schema={}, max_tokens=100)


@pytest.mark.parametrize("name", [n for n in CASES if CASES[n][2] == NO])
def test_files_that_go_bad_during_a_paid_call_do_not_cost_the_answer(tmp_path, name):
    log = cc.UsageLog(tmp_path / "usage.jsonl")
    budget = cc.Budget(500, 1500, log)
    calls, go = paid(budget, lambda: place(tmp_path, name))
    assert go() == {"ok": 1}
    assert b'"program": "p"' in log.path.read_bytes() and budget.spent_this_run > 0, "and its cost is on record"
    with pytest.raises(cc.BudgetExceeded):
        go()
    assert len(calls) == 1, "no further call"


def test_any_other_trouble_with_the_files_does_not_cost_the_answer(tmp_path, monkeypatch):
    log = cc.UsageLog(tmp_path / "usage.jsonl")
    calls, go = paid(cc.Budget(500, 1500, log), lambda: monkeypatch.setattr(log, "append", lambda r: (_ for _ in ()).throw(RuntimeError("odd"))))
    assert go() == {"ok": 1} and len(log.reservations()) == 1, "not logged, so the amount set aside still counts"


# ---- a report while another program finishes a call

def test_a_report_can_count_a_finishing_call_twice_but_never_miss_it(tmp_path):
    log, other = (cc.UsageLog(tmp_path / "usage.jsonl") for _ in "ab")
    rid = cc.Budget(5, 150, other).reserve(1.0, "x", "p")
    real, seen = log.records, []

    def between():  # the other program finishes after the first file is read and before the second
        if not seen:
            seen.append(1)
            cc.Budget(5, 150, other).settle(rid, 0.9, {"program": "p", "cost_usd": 0.9})
        return real()

    log.records = between
    assert cc.Budget(5, 150, log).month_report()["month_usd"] == pytest.approx(1.9)
    assert cc.Budget(5, 150, log).month_report()["month_usd"] == pytest.approx(0.9)


# ---- all four programs, asked the same question

REPOS = Path(__file__).resolve().parents[2]
ASK = """
import importlib, json, sys
from pathlib import Path
repos, folder = Path(sys.argv[1]), Path(sys.argv[2])
for r in ("shotlist-maker", "sync-pitch-kit", "draft-stills", "status-board"): sys.path.insert(0, str(repos / r))
from draft_stills import ledger
from status_board.usage import collect_usage
cores = [importlib.import_module(k + ".creditcore") for k in ("shotlist_maker", "pitchkit")]
def ask(f, refusal=()):
    try: v = f(); return "refuses" if v is None else round(v, 6)
    except refusal: return "refuses"
print(json.dumps({p.name: [ask(cc.Budget(5, 150, cc.UsageLog(p / "usage.jsonl")).month_spent, cc.LedgerUnreadable) for cc in cores]
      + [ask(lambda: ledger.shared_month(p / "usage.jsonl"), ledger.SharedLedgerError), ask(lambda: collect_usage(p / "usage.jsonl")["counted_month_usd"])]
      for p in sorted(folder.iterdir())}))
"""
NEEDS = {"shotlist-maker/shotlist_maker/creditcore.py", "sync-pitch-kit/pitchkit/creditcore.py", "draft-stills/draft_stills/ledger.py", "status-board/status_board/usage.py"}


@pytest.mark.skipif(not all((p := REPOS / n).is_file() and "def _parse(" in p.read_text(encoding="utf-8") for n in NEEDS),
                    reason="the other programs, in versions with these rules, are not checked out beside this one")
def test_all_four_programs_give_the_same_answer(tmp_path):
    for i, name in enumerate(CASES):
        place(tmp_path / f"{i:03}", name)
    out = subprocess.run([sys.executable, "-c", ASK, str(REPOS), str(tmp_path)], capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr[-2000:]
    answers = dict(zip(CASES, json.loads(out.stdout).values()))
    wrong = {n: a for n, a in answers.items() if a != [a[0]] * 4 or (a[0] != NO if CASES[n][2] == NO else a[0] != pytest.approx(CASES[n][2], abs=1e-6))}
    assert wrong == {}
