"""The caps hold when a fallback model answers, when calls fail part way, and when two programs share a month.
Everything here uses made-up ledgers in a temporary folder and a fake client."""
import json
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace as NS

import anthropic
try:
    import httpx2 as httpx  # what the installed anthropic library uses
except ModuleNotFoundError:
    import httpx
import pytest

from shotlist_maker import creditcore as cc
from tests.conftest import FakeClient, message

M = "claude-opus-5-5"


@pytest.fixture
def log(tmp_path):
    return cc.UsageLog(tmp_path / "usage.jsonl")


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    naps = []
    monkeypatch.setattr(cc.time, "sleep", naps.append)
    monkeypatch.setattr(cc, "PRICES", dict(cc.PRICES))
    return naps


def call(client, log, budget=None, settings=None, max_tokens=1000, images=None):
    budget = budget or cc.Budget(5, 150, log)
    return cc.generate_json(client, settings=settings or cc.CallSettings(), budget=budget, usage_log=log, program="t",
                            label="Song", system="s", user="u", schema={}, max_tokens=max_tokens, images=images)


def part(model, i, o, kind="message"):
    return NS(type=kind, model=model, input_tokens=i, output_tokens=o, cache_creation_input_tokens=0, cache_read_input_tokens=0)


def status_error(code):
    req = httpx.Request("POST", "https://example.invalid")
    return anthropic.APIStatusError("no", response=httpx.Response(code, request=req), body=None)


# ---- what a call can cost, and did cost

def test_the_fallback_is_named_priced_and_counted_at_full_length(log):
    client = FakeClient([message({"ok": 1})])
    call(client, log)
    sent = client.calls[0]
    assert sent["fallbacks"] == [{"model": "claude-opus-5", "max_tokens": 1000}]
    both = cc.worst_case_cost(M, "", 1_000_000)
    assert both == pytest.approx(20 + 25 + 2000 * (5 + 6.25) / 1e6)
    assert cc.worst_case_cost(M, "", 1_000_000, fallbacks=False) == pytest.approx(20 + 2000 * 5 / 1e6)


def test_every_named_fallback_has_a_price():
    for model, other in cc.FALLBACK_FOR.items():
        assert model in cc.PRICES and other in cc.PRICES


def test_no_fallback_is_sent_when_turned_off_or_not_offered(log):
    for s in (cc.CallSettings(fallbacks=False), cc.CallSettings(model="claude-haiku-5-5")):
        client = FakeClient([message({}, model=s.model)])
        call(client, log, settings=s)
        assert "fallbacks" not in client.calls[0]


def test_a_declined_attempt_is_added_to_the_cost(log):
    m = message({"ok": 1}, model="claude-opus-5", input_tokens=412, output_tokens=264)
    m.usage.iterations = [part(M, 535, 900), part("claude-opus-5", 412, 264, "fallback_message")]
    budget = cc.Budget(5, 150, log)
    call(FakeClient([m]), log, budget)
    real = (535 * 4 + 900 * 20 + 412 * 5 + 264 * 25) / 1e6
    assert log.records()[0]["cost_usd"] == pytest.approx(real, abs=1e-6)
    assert log.records()[0]["output_tokens"] == 1164
    assert budget.spent_this_run == pytest.approx(real)


@pytest.mark.parametrize("text", ["plain words " * 50, "Don’t – “stop” 🎸" * 40, "鼓の音" * 100, "\x00{}[]\n" * 80])
def test_the_estimate_is_never_below_one_token_per_byte(text):
    assert cc.estimate_tokens(text) >= len(text.encode())


def test_images_are_counted_at_their_largest():
    with_two = cc.worst_case_cost(M, "x", 10, images=2) - cc.worst_case_cost(M, "x", 10)
    assert with_two == pytest.approx(2 * 4784 * (5 + 6.25) / 1e6)


def test_a_model_without_a_price_is_refused_and_never_called(log):
    client = FakeClient([])
    with pytest.raises(cc.BudgetExceeded, match="No price is listed"):
        call(client, log, settings=cc.CallSettings(model="claude-next-9"))
    assert client.calls == [] and log.reservations() == {}


def test_a_published_price_can_be_added_in_the_config(log):
    cc.add_prices({"prices": {"claude-next-9": [1, 2, 3, 4]}})
    call(FakeClient([message({}, model="claude-next-9-20270101", input_tokens=1_000_000, output_tokens=0)]), log,
         settings=cc.CallSettings(model="claude-next-9"))
    assert log.month_spend() == 1.0


@pytest.mark.parametrize("row", [[1, 2, 3], [1, 2, 3, "4"], [1, 2, 3, 0], [1, 2, 3, float("nan")], [1, 2, 3, -1], "1", [True] * 4])
def test_a_bad_price_in_the_config_is_refused(row):
    with pytest.raises(SystemExit, match="four amounts"):
        cc.add_prices({"prices": {"m": row}})
    assert "m" not in cc.PRICES


def test_an_answer_from_an_unnamed_model_is_kept_counted_in_full_and_stops_the_run(log):
    budget = cc.Budget(5, 150, log)
    client = FakeClient([message({"ok": 1}, model="claude-surprise-1"), message({"ok": 2})])
    assert call(client, log, budget) == {"ok": 1}
    r = log.records()[0]
    assert r["price_unknown"] is True and r["cost_usd"] == pytest.approx(cc.worst_case_cost(M, "su{}", 1000), abs=1e-6)
    with pytest.raises(cc.BudgetExceeded, match="claude-surprise-1"):
        call(client, log, budget)
    assert len(client.calls) == 1


# ---- calls that fail

def test_a_call_that_was_turned_away_costs_nothing_and_is_tried_again(log, no_waiting):
    client = FakeClient([status_error(429), status_error(529), message({"ok": 1})])
    assert call(client, log) == {"ok": 1}
    assert no_waiting == [1, 2] and log.reservations() == {} and len(log.records()) == 1


def test_a_bad_request_is_not_tried_again(log):
    client = FakeClient([status_error(400)])
    with pytest.raises(anthropic.APIStatusError):
        call(client, log)
    assert len(client.calls) == 1 and log.reservations() == {}


@pytest.mark.parametrize("error", [RuntimeError("stream cut"), status_error(200), KeyboardInterrupt(), anthropic.APITimeoutError(request=None)])
def test_a_call_that_broke_off_stays_counted_at_its_most(log, error):
    budget = cc.Budget(5, 150, log)
    with pytest.raises(type(error)):
        call(FakeClient([error]), log, budget)
    most = cc.worst_case_cost(M, "su{}", 1000)
    assert budget.spent_this_run == pytest.approx(most)
    assert log.reserved_spend() == pytest.approx(most, abs=1e-6)
    assert [r["state"] for r in log.reservations().values()] == ["cost unknown"]
    assert "without a known cost" in log.summary()


def test_server_errors_are_tried_again_only_while_the_caps_allow_the_worst(log):
    most = cc.worst_case_cost(M, "su{}", 1000)
    client = FakeClient([status_error(500)] * 9)
    with pytest.raises(cc.ClaudeCallError):
        call(client, log, cc.Budget(most * 2.5, 150, log))
    assert len(client.calls) == 2


def test_no_connection_costs_nothing(log):
    client = FakeClient([])
    client.answers = [e := anthropic.APIConnectionError(request=None)] * 9
    e.__cause__ = httpx.ConnectError("offline")
    with pytest.raises(anthropic.APIConnectionError):
        call(client, log)
    assert len(client.calls) == cc.RETRIES + 1 and log.reservations() == {}


def test_a_paid_answer_is_kept_when_the_log_cannot_be_written(log, monkeypatch):
    monkeypatch.setattr(log, "append", lambda r: (_ for _ in ()).throw(OSError("disk full")))
    assert call(FakeClient([message({"ok": 1})]), log) == {"ok": 1}
    assert log.reserved_spend() > 0 and log.records() == []


# ---- sharing one month

def test_programs_side_by_side_cannot_both_have_the_last_of_the_month(log):
    gate, won = threading.Barrier(8), []

    def program():
        b = cc.Budget(5, 1.0, cc.UsageLog(log.path))
        gate.wait()
        try:
            won.append(b.reserve(0.6, "x", "p"))
        except cc.BudgetExceeded:
            pass
    threads = [threading.Thread(target=program) for _ in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert len(won) == 1


RACER = """
import sys, time
from pathlib import Path
sys.path.insert(0, {root!r})
from shotlist_maker import creditcore as cc
log = cc.UsageLog(Path({ledger!r}))
b = cc.Budget(100, 10.0, log)
while not Path({go!r}).exists(): time.sleep(0.005)
for _ in range(40):
    try: rid = b.reserve(0.5, "x", "p")
    except cc.BudgetExceeded: break
    b.settle(rid, 0.3, {{"program": "p", "cost_usd": 0.3}})
"""


def test_separate_programs_racing_never_pass_the_cap_or_lose_a_line(log, tmp_path):
    code = RACER.format(root=str(Path(__file__).resolve().parent.parent), ledger=str(log.path), go=str(tmp_path / "go"))
    ps = [subprocess.Popen([sys.executable, "-c", code], stderr=subprocess.PIPE) for _ in range(4)]
    (tmp_path / "go").write_text("")
    for p in ps:
        _, err = p.communicate(timeout=60)
        assert p.returncode == 0, err.decode()
    spent = log.month_spend()
    assert 9.5 - 4 * 0.5 < spent <= 10.0
    assert len(log.path.read_text().splitlines()) == len(log.records()) == round(spent / 0.3)
    assert log.reservations() == {}


def test_a_program_that_died_stays_counted_until_the_month_ends(log):
    cc.Budget(5, 150, log).reserve(1.5, "x", "p")  # never settled
    assert cc.Budget(5, 150, log).month_spent() == 1.5
    data = log.reservations()
    next(iter(data.values()))["time"] = "2020-01-31T23:59:59"
    log.save_reservations(data)
    assert cc.Budget(5, 150, log).month_spent() == 0


def test_spending_seen_by_another_program_is_noticed_at_once(log):
    b = cc.Budget(5, 1.0, log)
    b.check(0.6, "x")
    cc.UsageLog(log.path).append({"program": "other", "cost_usd": 0.7})
    with pytest.raises(cc.BudgetExceeded):
        b.check(0.6, "x")


@pytest.mark.parametrize("text", ["{cut", "[]", '{"a": {}}', '{"a": {"usd": NaN, "time": "x"}}', '{"a": {"usd": -1, "time": "x"}}'])
def test_a_damaged_reservation_file_stops_spending(log, text):
    log.reserved_path.write_text(text)
    with pytest.raises(cc.BudgetExceeded, match="can't be read"):
        cc.Budget(5, 150, log).reserve(0.1, "x", "p")
    assert log.reserved_path.read_text() == text


def test_a_stuck_lock_stops_spending(log, monkeypatch):
    with log.locked():
        ticks = iter(range(0, 1000, 10))
        monkeypatch.setattr(cc.time, "monotonic", lambda: next(ticks))
        with pytest.raises(cc.BudgetExceeded, match="Nothing was sent"):
            cc.Budget(5, 150, cc.UsageLog(log.path)).reserve(0.1, "x", "p")


def test_a_line_cut_short_does_not_swallow_the_next(log):
    log.path.write_text('{"cost_usd": 1')
    log.append({"program": "a", "cost_usd": 2.0})
    assert [r["cost_usd"] for r in log.records()] == [2.0]


def test_the_ledger_keeps_its_old_shape(log):
    call(FakeClient([message({})]), log)
    assert set(json.loads(log.path.read_text())) == {
        "time", "program", "item", "model", "requested_model", "stop_reason", "input_tokens", "output_tokens",
        "cache_write_tokens", "cache_read_tokens", "cost_usd", "seconds"}


def test_a_cost_another_program_never_learned_counts_at_its_reserve(log):
    now = cc._dt.datetime.now().isoformat()
    rows = [
        {"time": now, "program": "draft-stills", "intent_id": "a", "cost_usd": None, "cap_charge_usd": 0.25},   # before
        {"time": now, "program": "draft-stills", "intent_id": "a", "cost_usd": 0.31, "cap_charge_usd": 0.31},   # after
        {"time": now, "program": "draft-stills", "intent_id": "b", "cost_usd": None, "cap_charge_usd": 0.25},   # never finished
        {"time": now, "program": "draft-stills", "cost_usd": 0.10, "cap_charge_usd": 0.25},
        {"time": now, "program": "archive", "cost_usd": 1.0},
    ]
    log.path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    assert log.month_spend() == pytest.approx(0.31 + 0.25 + 0.25 + 1.0)
    assert len(log.records()) == 4


@pytest.mark.parametrize("row", [{}, {"cost_usd": None}, {"cost_usd": None, "cap_charge_usd": "x"}, {"cost_usd": 1, "cap_charge_usd": -1}])
def test_a_line_without_any_usable_cost_is_reported(log, caplog, row):
    log.path.write_text(json.dumps(row) + "\n")
    assert log.records() == [] and "1 line(s)" in caplog.text
