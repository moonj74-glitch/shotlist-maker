"""A line in the shared usage log that nobody can read, price or date stops every paid call, as Draft Stills already does.
Valid lines, old ones included, count as before, and nothing here ever rewrites the log. Made-up logs and a fake client."""
import json
import subprocess
import sys
from pathlib import Path

import pytest

from shotlist_maker import cli
from shotlist_maker import creditcore as cc
from tests.conftest import FakeClient, message
from tests.test_budget import call, status_error
from tests.test_safety import songs  # noqa: F401

NOW = cc._dt.datetime.now().isoformat(timespec="seconds")
MONTH = NOW[:7]
GOOD = {"time": NOW, "program": "shotlist-maker", "cost_usd": 0.3}
OLD_TEXT = "ESTIMATE $0.25 (model price DO NOT KNOW - set the real price)"

VALID = {  # what each line counts for
    "an ordinary call": (GOOD, 0.3),
    "a call that cost nothing": ({**GOOD, "cost_usd": 0.0}, 0.0),
    "a whole number": ({**GOOD, "cost_usd": 1}, 1.0),
    "cost and reserve, the higher counts": ({**GOOD, "cap_charge_usd": 0.5}, 0.5),
    "cost unknown, counted at its reserve": ({**GOOD, "cost_usd": None, "cap_charge_usd": 0.4}, 0.4),
    "only an estimate": ({**GOOD, "cost_usd": None, "estimated_cost_usd": 0.2}, 0.2),
    "an estimate beside a real cost is not added": ({**GOOD, "estimated_cost_usd": 9.0}, 0.3),
    "an unknown program with extra fields": ({**GOOD, "program": "archive", "anything": [1, {"x": None}]}, 0.3),
    "a time with a zone": ({**GOOD, "time": MONTH + "-02T10:00:00-07:00"}, 0.3),
    "an old Draft Stills line without a price": ({**GOOD, "cost_usd": None, "cost_basis": OLD_TEXT}, 0.25),
    "an old Draft Stills $0.00 with its estimate": ({**GOOD, "program": "draft-stills", "cost_usd": 0.0, "cost_basis": OLD_TEXT}, 0.25),
    "last year": ({**GOOD, "time": "2025-01-31T10:00:00"}, 0.0),
}
DAMAGED = {
    "cut short": '{"time": "' + NOW + '", "cost_u',
    "not JSON": "hello",
    "zeros after a power cut": "\x00\x00\x00",
    "a list": "[1]",
    "a bare number": "3",
    "empty object": "{}",
    "no cost": json.dumps({"time": NOW, "program": "x"}),
    "cost is null": json.dumps({"time": NOW, "cost_usd": None}),
    "cost is text": json.dumps({"time": NOW, "cost_usd": "0.30"}),
    "cost is true": json.dumps({"time": NOW, "cost_usd": True}),
    "cost is negative": json.dumps({"time": NOW, "cost_usd": -0.1}),
    "cost is not a number": '{"time": "' + NOW + '", "cost_usd": NaN}',
    "cost is infinite": '{"time": "' + NOW + '", "cost_usd": Infinity}',
    "good cost, bad reserve": json.dumps({**GOOD, "cap_charge_usd": "x"}),
    "bad cost, good reserve": json.dumps({**GOOD, "cost_usd": "x", "cap_charge_usd": 0.5}),
    "good cost, negative reserve": json.dumps({**GOOD, "cap_charge_usd": -1}),
    "bad estimate and nothing else": json.dumps({**GOOD, "cost_usd": None, "estimated_cost_usd": "x"}),
    "an old line nearly in the known format": json.dumps({**GOOD, "cost_usd": None, "cost_basis": "ESTIMATE maybe $0.25"}),
    "damaged long ago": json.dumps({"time": "2025-01-31T10:00:00", "cost_usd": None}),
}
UNDATED = {
    "no time": json.dumps({"cost_usd": 0.3}),
    "time is not a date": json.dumps({"time": "yesterday", "cost_usd": 0.3}),
    "time is a number": json.dumps({"time": 1766300000, "cost_usd": 0.3}),
}


@pytest.fixture
def log(tmp_path):
    return cc.UsageLog(tmp_path / "usage.jsonl")


def write(log, *lines):
    log.path.parent.mkdir(parents=True, exist_ok=True)
    log.path.write_text("".join((x if isinstance(x, str) else json.dumps(x)) + "\n" for x in lines), encoding="utf-8")


# ---- what counts

@pytest.mark.parametrize("name", VALID)
def test_valid_lines_count_as_before_and_do_not_stop_a_call(log, name):
    line, counts = VALID[name]
    write(log, line, "", GOOD)
    before = log.path.read_bytes()
    assert log.month_spend() == pytest.approx(counts + 0.3)
    client = FakeClient([message({})])
    call(client, log)
    assert len(client.calls) == 1 and log.path.read_bytes().startswith(before) and log.reservations() == {}


@pytest.mark.parametrize("name", [*DAMAGED, *UNDATED])
@pytest.mark.parametrize("place", ["first", "middle", "last"])
def test_one_damaged_line_stops_the_call_before_anything_is_set_aside(log, name, place):
    bad = {**DAMAGED, **UNDATED}[name]
    lines = {"first": [bad, GOOD], "middle": [GOOD, bad, GOOD], "last": [GOOD, bad]}[place]
    write(log, *lines)
    before = log.path.read_bytes()
    client = FakeClient([message({})])
    with pytest.raises(cc.LedgerUnreadable, match=f"^Line {lines.index(bad) + 1} of "):
        call(client, log)
    assert client.calls == [] and not log.reserved_path.exists() and log.path.read_bytes() == before


def test_putting_the_line_right_lets_calls_through_again(log):
    write(log, GOOD, '{"cut')
    client = FakeClient([message({})])
    with pytest.raises(cc.LedgerUnreadable):
        call(client, log)
    write(log, GOOD, GOOD)
    call(client, log)
    assert len(client.calls) == 1


@pytest.mark.parametrize("text", [None, "", "\n", "\r\n\r\n"])
def test_no_log_or_an_empty_one_is_a_normal_start(log, text):
    if text is not None:
        log.path.write_text(text)
    call(FakeClient([message({})]), log)
    assert log.month_spend() > 0


def test_a_log_that_cannot_be_opened_stops_the_call(log):
    log.path.mkdir()
    client = FakeClient([message({})])
    with pytest.raises(cc.LedgerUnreadable, match="can't be opened"):
        call(client, log)
    assert client.calls == []


def test_the_later_line_of_a_call_still_stands(log):
    first = {**GOOD, "program": "draft-stills", "intent_id": "a", "cost_usd": None, "cap_charge_usd": 0.4}
    write(log, first, {**first, "cost_usd": 0.1, "cap_charge_usd": 0.1}, {**first, "intent_id": "b"})
    assert log.month_spend() == pytest.approx(0.1 + 0.4)
    write(log, first, json.dumps({**first, "cost_usd": "x"}))  # the outcome itself is damaged
    with pytest.raises(cc.LedgerUnreadable):
        log.month_spend()


# ---- during a call

def damage(log):
    with open(log.path, "a") as fh:
        fh.write('{"cut\n')


def test_a_call_already_under_way_is_still_settled(log):
    client = FakeClient([message({"ok": 1})])
    real = client.beta.messages.stream
    client.beta.messages.stream = lambda **k: damage(log) or real(**k)
    budget = cc.Budget(5, 150, log)
    assert call(client, log, budget) == {"ok": 1}, "the paid answer is kept"
    rows = log.records()
    assert len(rows) == 1 and rows[0]["cost_usd"] > 0 and log.reservations() == {}
    with pytest.raises(cc.LedgerUnreadable):
        call(client, log, budget)
    assert budget.month_report()["month_usd"] is None


def test_a_second_try_is_refused_when_the_log_is_damaged_after_the_first(log):
    client = FakeClient([status_error(529), message({})])
    real = client.beta.messages.stream

    def stream(**k):
        damage(log)
        return real(**k)

    client.beta.messages.stream = stream
    with pytest.raises(cc.LedgerUnreadable):
        call(client, log)
    assert len(client.calls) == 1


# ---- the program as a whole

def test_a_run_makes_no_call_says_why_and_ends_as_a_failure(songs, home, capsys):
    [(songs.folder / n).write_text("words") for n in ("A.txt", "B.txt")]
    log = cc.UsageLog(home / "usage.jsonl")
    write(log, GOOD, '{"cut')
    before = log.path.read_bytes()
    assert songs.run("--json") == 1
    report = json.loads(capsys.readouterr().out)
    assert songs.paid == 0 and log.path.read_bytes() == before
    assert [s["status"] for s in report["songs"]] == ["held", "not_started"]
    assert "Line 2 of" in report["songs"][0]["error"] and "can't be checked" in report["songs"][1]["error"]
    assert report["month_usd"] is None and "Line 2 of" in report["month_error"] and report["spent_usd"] == 0


def test_reaching_a_cap_is_still_a_normal_stop(songs, home, capsys):
    [(songs.folder / n).write_text("words") for n in ("A.txt", "B.txt")]
    write(cc.UsageLog(home / "usage.jsonl"), {**GOOD, "cost_usd": 149.99})
    assert songs.run("--json") == 0
    report = json.loads(capsys.readouterr().out)
    assert songs.paid == 0 and report["month_usd"] == 149.99 and "month_error" not in report


def test_a_preview_and_the_usage_report_say_the_total_is_not_known(songs, home, capsys):
    [(songs.folder / n).write_text("words") for n in ("A.txt", "B.txt")]
    log = cc.UsageLog(home / "usage.jsonl")
    write(log, GOOD, '{"cut')
    assert songs.run("--dry-run", "--json") == 0
    report = json.loads(capsys.readouterr().out)
    assert report["month_usd"] is None and report["may_stop_at_cap"] and report["max_usd_total"] > 0
    assert cli.main(["usage", "--json"]) == 0
    usage = json.loads(capsys.readouterr().out)
    assert usage["total_usd"] == 0.3 and usage["unreadable_lines"] == 1
    log.reserved_path.write_text("{cut")
    assert cli.main(["usage"]) == 0
    text = capsys.readouterr().out
    assert "Total: $0.30" in text and "Paid runs are refused" in text and "reserved.json can't be read" in text


# ---- side by side with the other two programs

REPOS = Path(__file__).resolve().parents[2]
OTHERS = {"shotlist-maker": "shotlist_maker", "sync-pitch-kit": "pitchkit"}
beside = pytest.mark.skipif(
    not (REPOS / "draft-stills/draft_stills/ledger.py").is_file()
    or not all("class LedgerUnreadable" in p.read_text(encoding="utf-8") if (p := REPOS / r / k / "creditcore.py").is_file() else False
               for r, k in OTHERS.items()),
    reason="the other two programs, in versions that refuse a damaged line, are not checked out beside this one")
ASK = """
import importlib, json, sys
from pathlib import Path
repos, folder = Path(sys.argv[1]), Path(sys.argv[2])
for r in ("shotlist-maker", "sync-pitch-kit", "draft-stills"): sys.path.insert(0, str(repos / r))
from draft_stills import ledger
cores = [importlib.import_module(k + ".creditcore") for k in ("shotlist_maker", "pitchkit")]
def ask(f, refusal):
    try: return round(f(), 6)
    except refusal: return "refuses"
print(json.dumps({p.name: [ask(cc.Budget(5, 150, cc.UsageLog(p / "usage.jsonl")).month_spent, cc.LedgerUnreadable) for cc in cores]
                          + [ask(lambda: ledger.shared_month(p / "usage.jsonl"), ledger.SharedLedgerError)] for p in sorted(folder.iterdir())}))
"""


@beside
def test_all_three_programs_agree_on_every_line(tmp_path):
    cases = {**{n: v[0] for n, v in VALID.items()}, **DAMAGED}
    for i, line in enumerate(cases.values()):
        write(cc.UsageLog(tmp_path / f"{i:03}" / "usage.jsonl"), GOOD, line)
    out = subprocess.run([sys.executable, "-c", ASK, str(REPOS), str(tmp_path)], capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    differ = {n: a for n, a in zip(cases, json.loads(out.stdout).values()) if len(set(map(str, a))) > 1}
    # Draft Stills also stops for its own old line, until a person has reconciled it. It is valid, so these two count it.
    assert differ == {"an old Draft Stills line without a price": [0.55, 0.55, "refuses"],
                      "an old Draft Stills $0.00 with its estimate": [0.55, 0.55, "refuses"]}
    assert all(a == ["refuses"] * 3 for n, a in zip(cases, json.loads(out.stdout).values()) if n in DAMAGED)


SPEND = """
import importlib, sys, time, uuid, datetime as dt
from pathlib import Path
repos, name, log, go = Path(sys.argv[1]), sys.argv[2], Path(sys.argv[3]), Path(sys.argv[4])
sys.path.insert(0, str(repos / name))
calls = open(log.with_name(name + ".calls"), "a", buffering=1)
if name == "draft-stills":
    from draft_stills import ledger
    row = lambda c: dict(time=dt.datetime.now().isoformat(), program=name, model="gpt-image-1", intent_id=uuid.uuid4().hex, cost_usd=None, estimated_cost_usd=c, cap_charge_usd=c)
else:
    cc = importlib.import_module({"shotlist-maker": "shotlist_maker", "sync-pitch-kit": "pitchkit"}[name] + ".creditcore")
    b = cc.Budget(1000, 500.0, cc.UsageLog(log))
while not go.exists(): time.sleep(0.005)
for _ in range(4000):
    if name == "draft-stills":
        r = row(0.01)
        if why := ledger.reserve_call(log, r, monthly_cap=1000): print(why); break
        calls.write(f"{time.time()}\\n")
        with ledger.shared_ledger_lock(log):
            ledger.append_ledger_row(log, dict(r, cost_usd=0.01, input_tokens=1250, output_tokens=0, input_price_per_mtok=8.0, output_price_per_mtok=32.0))
    else:
        try: rid = b.reserve(0.01, "x", name)
        except cc.LedgerUnreadable as why: print(why); break
        calls.write(f"{time.time()}\\n")
        b.settle(rid, 0.01, {"program": name, "cost_usd": 0.01})
else: print("NEVER STOPPED")
"""


@beside
def test_all_three_stop_when_a_line_is_damaged_while_they_are_running(log, tmp_path):
    import time
    (log.path.with_name("config.toml")).write_text("[common]\nmonthly_cap_usd = 500.0\n")
    go = tmp_path / "go"
    names = [*OTHERS, "draft-stills"]
    running = {n: subprocess.Popen([sys.executable, "-c", SPEND, str(REPOS), n, str(log.path), str(go)],
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for n in names}
    go.write_text("")
    end = time.monotonic() + 60
    while time.monotonic() < end and not all((f := log.path.with_name(n + ".calls")).exists() and len(f.read_text().splitlines()) > 5 for n in names):
        time.sleep(0.01)
    with log.locked():
        damage(log)
        damaged_at = time.time()
    for n, p in running.items():
        out, err = p.communicate(timeout=60)
        assert p.returncode == 0, err
        assert "NEVER" not in out and "can't be" in out or "reconciliation" in out, (n, out)
        made = [float(x) for x in log.path.with_name(n + ".calls").read_text().splitlines()]
        assert len(made) > 5 and not [x for x in made if x > damaged_at + 0.001], f"{n} made a call after the damage"
    assert log.reservations() == {}, "every call already under way was settled"
    calls = sum(len(log.path.with_name(n + ".calls").read_text().splitlines()) for n in names)
    assert len(log.records()) == calls and len(log.damaged) == 1
