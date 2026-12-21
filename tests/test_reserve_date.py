"""Queue 14: reservation entries must carry a finite non-bool usd and a strict actual
date (same _check_time contract as log lines) or the shared month is unreadable.
Made-up logs only; the reserved file is never rewritten. Signed: Vibe Computer Code."""
import json

import pytest

from shotlist_maker import creditcore as cc
from tests.conftest import FakeClient, message
from tests.test_budget import call

NOW = cc._dt.datetime.now().isoformat(timespec="seconds")
MONTH = NOW[:7]
GOOD = {"time": NOW, "program": "shotlist_maker", "cost_usd": 0.3}


@pytest.fixture
def log(tmp_path):
    return cc.UsageLog(tmp_path / "usage.jsonl")


def set_reserved(log, entries):
    log.path.parent.mkdir(parents=True, exist_ok=True)
    log.reserved_path.write_text(json.dumps(entries), encoding="utf-8")


def entry(usd=0.7, time=NOW):
    return {"time": time, "program": "sync-pitch-kit", "usd": usd, "state": "running"}


BAD_DATES = ["bad-date", "20261221", 1766300000, "2026-13-40T99:99:99", None, ""]
BAD_USD = [True, "0.70", -0.1, None, float("nan"), float("inf")]


def test_valid_current_and_prior_and_zero_reserves_count(log):
    write = log.path.write_text
    write(json.dumps(GOOD) + "\n", encoding="utf-8")
    set_reserved(log, {"a": entry(0.7), "b": entry(0.2, time="2025-01-31T10:00:00"), "c": entry(0.0)})
    assert log.reserved_spend(MONTH) == pytest.approx(0.7 + 0.0)
    assert log.month_spend(MONTH) == pytest.approx(0.3)  # log lines only; reserves are separate


@pytest.mark.parametrize("bad", BAD_DATES)
def test_reserve_with_unusable_date_is_unreadable_and_stops_a_call(log, bad):
    log.path.write_text(json.dumps(GOOD) + "\n", encoding="utf-8")
    set_reserved(log, {"r": entry(0.7, time=bad)})
    before = log.reserved_path.read_bytes()
    with pytest.raises(cc.LedgerUnreadable, match="reserved.json"):
        log.reserved_spend(MONTH)
    client = FakeClient([message({})])
    with pytest.raises(cc.LedgerUnreadable):
        call(client, log)
    assert client.calls == [] and log.reserved_path.read_bytes() == before


@pytest.mark.parametrize("bad", BAD_USD)
def test_reserve_with_unusable_usd_is_unreadable(log, bad):
    log.path.write_text(json.dumps(GOOD) + "\n", encoding="utf-8")
    set_reserved(log, {"r": entry(bad)})
    with pytest.raises(cc.LedgerUnreadable, match="reserved.json"):
        log.reservations()


def test_read_only_month_report_is_null_not_a_number(log):
    log.path.write_text(json.dumps(GOOD) + "\n", encoding="utf-8")
    set_reserved(log, {"r": entry(0.7, time="bad-date")})
    report = cc.Budget(5, 150, log).month_report()
    assert report["month_usd"] is None and "reserved.json" in report["month_error"]


def test_summary_report_flags_the_unreadable_reserve_without_rewriting_it(log):
    log.path.write_text(json.dumps(GOOD) + "\n", encoding="utf-8")
    set_reserved(log, {"r": entry(0.7, time="20261221")})
    before = log.reserved_path.read_bytes()
    text = log.summary(MONTH)
    assert "Total: $0.30" in text and "reserved.json can't be read" in text
    assert log.reserved_path.read_bytes() == before


def test_settlement_removes_the_reserve_and_spend_drops(log):
    log.path.write_text(json.dumps(GOOD) + "\n", encoding="utf-8")
    set_reserved(log, {"r": entry(0.7)})
    assert log.reserved_spend(MONTH) == pytest.approx(0.7)
    set_reserved(log, {})
    assert log.reserved_spend(MONTH) == pytest.approx(0.0)
    client = FakeClient([message({})])
    call(client, log)
    assert len(client.calls) == 1
