"""Queue 16: reservation read denial and nonfinite totals are domain errors, never
raw crashes, $0, or inf. Made-up files only; nothing is rewritten. Signed: Vibe Computer Code."""
import json
import time
from pathlib import Path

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


def _deny(name):
    real_read, real_sleep = Path.read_text, time.sleep

    def fake_read(self, *a, **kw):
        if self.name == name:
            raise PermissionError("synthetic denial")
        return real_read(self, *a, **kw)

    Path.read_text = fake_read
    time.sleep = lambda s: None  # skip the retry delay in tests
    return real_read, real_sleep


def test_reserved_read_denial_is_ledger_unreadable_and_reports_null(log):
    log.path.write_text(json.dumps(GOOD) + "\n", encoding="utf-8")
    log.reserved_path.write_text(json.dumps({"r": {"time": NOW, "usd": 0.7, "program": "x"}}), encoding="utf-8")
    before = log.reserved_path.read_bytes()
    real_read, real_sleep = _deny("usage.jsonl.reserved.json")
    try:
        with pytest.raises(cc.LedgerUnreadable, match="can't be opened"):
            log.reservations()
        report = cc.Budget(5, 150, log).month_report()
        assert report["month_usd"] is None and "can't be opened" in report["month_error"]
        text = log.summary(MONTH)
        assert "reserved.json" in text and "Total: $0.30" in text
        client = FakeClient([message({})])
        with pytest.raises(cc.LedgerUnreadable):
            call(client, log)
        assert client.calls == []
    finally:
        Path.read_text = real_read
        time.sleep = real_sleep
    assert log.reserved_path.read_bytes() == before


def test_missing_reserved_file_is_still_zero(log):
    log.path.write_text(json.dumps(GOOD) + "\n", encoding="utf-8")
    assert log.reservations() == {}
    assert log.reserved_spend(MONTH) == 0.0


def test_huge_log_plus_huge_reserve_is_unknown_not_inf(log):
    log.path.write_text(json.dumps({**GOOD, "cost_usd": 1e308, "cap_charge_usd": 1e308}) + "\n", encoding="utf-8")
    log.reserved_path.write_text(json.dumps({"r": {"time": NOW, "usd": 1e308, "program": "x"}}), encoding="utf-8")
    with pytest.raises(cc.LedgerUnreadable, match="represent"):
        cc.Budget(5, 150, log).month_spent()
    report = cc.Budget(5, 150, log).month_report()
    assert report["month_usd"] is None
    json.dumps(report, allow_nan=False)  # must not raise: no inf/NaN anywhere
    client = FakeClient([message({})])
    with pytest.raises(cc.LedgerUnreadable):
        call(client, log)
    assert client.calls == []


def test_finite_amounts_unaffected(log):
    log.path.write_text(json.dumps(GOOD) + "\n" + json.dumps({**GOOD, "cost_usd": 0.0}) + "\n", encoding="utf-8")
    log.reserved_path.write_text(json.dumps({"r": {"time": NOW, "usd": 0.7, "program": "x"},
                                              "z": {"time": NOW, "usd": 0.0, "program": "y"}}), encoding="utf-8")
    assert cc.Budget(5, 150, log).month_spent() == pytest.approx(0.3 + 0.7)
    report = cc.Budget(5, 150, log).month_report()
    assert report["month_usd"] == pytest.approx(1.0)
    json.dumps(report, allow_nan=False)


def test_summary_with_denied_log_says_do_not_know_not_crash(log):
    log.path.write_text(json.dumps(GOOD) + "\n", encoding="utf-8")
    real_read, real_sleep = _deny("usage.jsonl")
    try:
        text = log.summary(MONTH)
    finally:
        Path.read_text = real_read
        time.sleep = real_sleep
    assert "DO NOT KNOW" in text and "can't be opened" in text
    assert "$inf" not in text


def test_summary_with_overflow_total_says_do_not_know_not_inf(log):
    log.path.write_text(json.dumps({**GOOD, "cost_usd": 1e308, "cap_charge_usd": 1e308}) + "\n"
                        + json.dumps({**GOOD, "cost_usd": 1e308, "cap_charge_usd": 1e308}) + "\n", encoding="utf-8")
    text = log.summary(MONTH)
    assert "DO NOT KNOW (too large to represent)" in text
    assert "$inf" not in text and "inf" not in text.lower().replace("do not know", "")
    # the spend gate itself still refuses
    with pytest.raises(cc.LedgerUnreadable, match="represent"):
        cc.Budget(5, 150, log).month_spent()


def test_summary_normal_total_unaffected(log):
    log.path.write_text(json.dumps(GOOD) + "\n", encoding="utf-8")
    text = log.summary(MONTH)
    assert "Total: $0.30" in text
