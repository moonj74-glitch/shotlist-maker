"""The eight faults a full code check found on 2026-12-26. Made-up songs and a fake client only."""
import io
import json
import sys

import pytest

from shotlist_maker import cli
from shotlist_maker import creditcore as cc
from tests.conftest import FakeClient, message


@pytest.mark.parametrize("args", [("--dry-run",), ("--duration", "♪")])
def test_json_goes_through_an_old_windows_pipe(tmp_path, home, monkeypatch, args):
    song = tmp_path / "Łódź ♪.txt"
    song.write_text("words", "utf-8")
    pipe = io.TextIOWrapper(io.BytesIO(), encoding="cp1252")
    monkeypatch.setattr(sys, "stdout", pipe)
    cli.main(["make", str(song), "--json", "--out", str(tmp_path / "out"), *args])
    pipe.flush()
    json.loads(pipe.buffer.getvalue().decode("utf-8"))


def test_a_picture_for_a_title_windows_cannot_write_is_found(tmp_path, caplog):
    for name in "Where Did You Go.png", "Other_Song.jpg":
        (tmp_path / name).write_bytes(b"x")
    assert [p.name for p in cli.find_storyboard_images(tmp_path, "Where Did You Go?")] == ["Where Did You Go.png"]
    assert [p.name for p in cli.find_storyboard_images(tmp_path, "Other Song")] == ["Other_Song.jpg"]
    assert cli.find_storyboard_images(tmp_path, "Nothing") == [] and "no picture" in caplog.text


# ---- the part both programs share

def ask(client, tmp_path, **kw):
    log = cc.UsageLog(tmp_path / "usage.jsonl")
    return cc.generate_json(client, settings=cc.CallSettings(), budget=kw.pop("budget", None) or cc.Budget(50, 150, log), usage_log=log,
                            program="p", label="x", system="s", user="u", schema={}, max_tokens=kw.pop("max_tokens", 1000),
                            keep=True, **kw)


def test_a_forced_answer_that_was_never_saved_is_given_back(tmp_path):
    client = FakeClient([message({"n": 1}), message({"n": 2})])
    assert ask(client, tmp_path, fresh=True) == {"n": 1} == ask(client, tmp_path, fresh=True)
    assert len(client.calls) == 1
    cc.answer_saved(cc.UsageLog(tmp_path / "usage.jsonl"), "p", "x")
    assert ask(client, tmp_path, fresh=True) == {"n": 2}


def test_half_an_emoji_does_not_throw_away_a_paid_answer(tmp_path):
    client = FakeClient([message('{"a": ["\\ud83c", "\\ud83c\\udfb5 é"]}')])
    want = {"a": ["?", "\U0001f3b5 é"]}
    assert ask(client, tmp_path) == want == ask(client, tmp_path) and len(client.calls) == 1


def test_a_price_for_a_dated_name_is_found(monkeypatch):
    monkeypatch.setattr(cc, "PRICES", dict(cc.PRICES))
    cc.add_prices({"prices": {"claude-new-4-5-20251001": [1, 5, 1.25, 0.1]}})
    assert cc.price_for("claude-new-4-5-20251001") == (1.0, 5.0, 1.25, 0.1)
    assert cc.price_for("claude-opus-5-5-20260922") == cc.PRICES["claude-opus-5-5"]


def test_api_trouble_that_uses_up_the_cap_is_a_failure_not_a_normal_stop(tmp_path, monkeypatch):
    monkeypatch.setattr(cc.time, "sleep", lambda s: None)
    down = RuntimeError("server error")
    down.status_code = 500
    client = FakeClient([down] * 20)
    log = cc.UsageLog(tmp_path / "usage.jsonl")
    for _ in range(3):
        with pytest.raises(cc.ClaudeCallError, match="server error"):
            ask(client, tmp_path, max_tokens=32000, budget=cc.Budget(5, 150, log))
    paid = len(client.calls)
    with pytest.raises(cc.ClaudeCallError, match="tried 3 times"):
        ask(client, tmp_path, max_tokens=32000, budget=cc.Budget(5, 150, log))
    assert len(client.calls) == paid


def test_a_try_that_may_have_been_charged_counts_when_the_last_error_was_free(tmp_path, monkeypatch):
    monkeypatch.setattr(cc.time, "sleep", lambda s: None)
    down, busy = RuntimeError("server error"), RuntimeError("busy")
    down.status_code, busy.status_code = 500, 529
    client = FakeClient(([down] + [busy] * cc.RETRIES) * 4)
    for _ in range(3):
        with pytest.raises(RuntimeError, match="busy"):
            ask(client, tmp_path)
    with pytest.raises(cc.ClaudeCallError, match="tried 3 times"):
        ask(client, tmp_path)


def test_a_lock_file_left_by_a_closed_window_does_not_block(tmp_path):
    (tmp_path / ".run.lock").write_text("4242")
    with cc.RunLock(tmp_path):
        with pytest.raises(SystemExit):
            cc.RunLock(tmp_path).__enter__()


def test_a_log_that_cannot_be_opened_is_not_a_total_of_nothing(tmp_path, monkeypatch):
    log = cc.UsageLog(tmp_path / "usage.jsonl")
    monkeypatch.setattr(log, "records", lambda: (_ for _ in ()).throw(PermissionError("denied")))
    assert "Total: DO NOT KNOW" in log.summary() and "$0.00" not in log.summary()


def test_text_boxes_in_one_paragraph_are_read_in_order(tmp_path):
    import docx
    from docx.oxml import parse_xml
    ns = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" xmlns:v="urn:schemas-microsoft-com:vml"'
    d = docx.Document()
    p = d.add_paragraph("Title")._p
    for words in "Verse one", "Verse two":
        p.append(parse_xml(f"<w:r {ns}><w:pict><v:shape><v:textbox><w:txbxContent><w:p><w:r><w:t>{words}</w:t></w:r></w:p>"
                           "</w:txbxContent></v:textbox></v:shape></w:pict></w:r>"))
    d.save(tmp_path / "s.docx")
    assert cc.word_text(tmp_path / "s.docx").split("\n") == ["Title", "Verse one", "Verse two"]


def test_a_charged_try_is_remembered_when_the_spending_log_is_locked_next(tmp_path, monkeypatch):
    monkeypatch.setattr(cc.time, "sleep", lambda s: None)
    down = RuntimeError("server error")
    down.status_code = 500
    real = cc.Budget.reserve
    for _ in range(3):
        asked = []

        def reserve(self, *a, **k):
            asked.append(1)
            if len(asked) > 1:
                raise cc.LedgerUnreadable("in use")
            return real(self, *a, **k)
        monkeypatch.setattr(cc.Budget, "reserve", reserve)
        with pytest.raises(cc.LedgerUnreadable):
            ask(FakeClient([down]), tmp_path)
    monkeypatch.setattr(cc.Budget, "reserve", real)
    with pytest.raises(cc.ClaudeCallError, match="tried 3 times"):
        ask(FakeClient([]), tmp_path)


def test_a_long_title_takes_only_its_own_picture(tmp_path):
    title = ("A Very Long Song Title " * 5)[:80].strip().ljust(80, "x")
    for name in title, title + " - rejected":
        (tmp_path / f"{name}.png").write_bytes(b"x")
    assert [p.stem for p in cli.find_storyboard_images(tmp_path, title)] == [title]
