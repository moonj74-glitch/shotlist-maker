"""Offline only: reuse the invented Tin Orbit song and canned replies."""
import datetime
import json

from shotlist_maker import cli, creditcore as cc
from tests.conftest import FakeClient, FakeStream, message
from tests.test_shotlist_attack import ask, plan, song


def test_finished_reply_survives_stream_close_error(tmp_path):
    class BadClose(FakeStream):
        def __exit__(self, *exc):
            raise OSError("connection closed after final message")

    log = cc.UsageLog(tmp_path / "usage.jsonl")
    client = FakeClient([message(plan()), message(plan())])
    client.beta.messages.stream = lambda **kw: BadClose(client._stream(**kw).msg)
    try:
        if ask(client, log) == plan():
            return  # Returning the completed answer immediately is safe too.
    except OSError:
        pass
    client.beta.messages.stream = client._stream
    assert ask(client, log) == plan()
    assert len(client.calls) == 1


def test_conflicting_ledger_cost_cannot_reopen_cap(tmp_path):
    log = cc.UsageLog(tmp_path / "usage.jsonl")
    log.path.write_text('{"time":"%s","cost_usd":50,"cost_usd":0}\n' % datetime.date.today())
    client = FakeClient([message(plan())])
    try:
        ask(client, log)  # monthly cap is 50
    except cc.BudgetExceeded:
        pass
    assert not client.calls


def test_uncertain_charges_stop_at_three(tmp_path, monkeypatch):
    monkeypatch.setattr(cc.time, "sleep", lambda _: None)
    log = cc.UsageLog(tmp_path / "usage.jsonl")
    error = RuntimeError("server error after submission")
    error.status_code = 500
    client = FakeClient([error] * 5)
    try:
        ask(client, log)
    except (RuntimeError, cc.ClaudeCallError, cc.BudgetExceeded):
        pass
    assert len(client.calls) <= 3


def test_export_does_not_clear_wrong_song_warning(tmp_path, capsys):
    data = plan()
    data["song_title"] = "Copper Hive"
    data["sections"][0]["lyrics"] = "Copper bees spin\nWax wings ring"
    for shot, line in zip(data["sections"][0]["shots"], data["sections"][0]["lyrics"].splitlines()):
        shot.update(kind="lip_sync", lyric_line=line, description=line, image_prompt=line)
    paths, warnings, _ = cli.write_outputs(data, song(), tmp_path, "fake")
    assert warnings
    if cli.main(["export", str(paths[0]), "--json"]) == 0:
        assert json.loads(capsys.readouterr().out)["warnings"]


def test_swapped_timed_lip_sync_lines_are_not_clean(tmp_path):
    source, data = song(), plan()
    first, second = source["lyrics"].splitlines()
    source["lyrics"] = f"[0:00] {first}\n[0:04] {second}"
    section = data["sections"][0]
    section["lyrics"] = second + "\n" + first
    for shot, line in zip(section["shots"], [second, first]):
        shot.update(kind="lip_sync", lyric_line=line)
    written, warnings, problems = cli.write_outputs(data, source, tmp_path, "fake")
    assert not written or warnings or problems
