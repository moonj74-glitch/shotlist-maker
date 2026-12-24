"""Spending, saved files and song timing: each of these went wrong before 2026-12-20. Fake client only."""
import copy
import json

import pytest

from shotlist_maker import cli, render
from shotlist_maker import creditcore as cc
from tests.conftest import FakeClient, message
from tests.test_shotlist import SAMPLE


@pytest.fixture
def songs(tmp_path, home, monkeypatch):
    class Box:
        folder, out = tmp_path / "songs", tmp_path / "out"
        client = FakeClient([message(SAMPLE) for _ in range(6)])

        def run(self, *args, whole_folder=True):
            pre = ["make", "--out", str(self.out)] + (["--folder", str(self.folder)] if whole_folder else [])
            return cli.main(pre + [str(a) for a in args])

        @property
        def paid(self):
            return len(self.client.calls)

    box = Box()
    box.folder.mkdir()
    monkeypatch.setattr(cc, "make_client", lambda: box.client)
    return box


def statuses(capsys):
    report = json.loads(capsys.readouterr().out)
    return report, [(s["title"], s["status"]) for s in report["songs"]]


# ---- paying only once, and only within the caps

def test_a_title_with_brackets_is_not_paid_for_again(songs):
    (songs.folder / "Song [Live].txt").write_text("words")
    assert songs.run() == 0 and songs.run() == 0
    assert songs.paid == 1


def test_the_same_song_in_two_files_is_paid_for_once(songs, capsys):
    (songs.folder / "Song.txt").write_text("words")
    (songs.folder / "Song.lrc").write_text("[0:01.0]words")
    assert songs.run("--json") == 0
    assert songs.paid == 1
    assert statuses(capsys)[1] == [("Song", "skipped"), ("Song", "written")]


def test_notes_files_are_never_songs(songs):
    (songs.folder / "Song.txt").write_text("words")
    (songs.folder / "Song.notes.md").write_text("notes")
    assert songs.run() == 0 and songs.paid == 1


@pytest.mark.parametrize("args", [("--max-usd", "nan"), ("--monthly-cap", "nan"), ("--max-usd", "inf"), ("--max-usd", "-1"),
                                  ("--max-songs", "0"), ("--max-songs", "-1")])
def test_a_cap_that_is_not_an_amount_is_refused(songs, args):
    (songs.folder / "Song.txt").write_text("words")
    with pytest.raises(SystemExit):
        songs.run(*args)
    assert songs.paid == 0


def test_a_cap_in_the_config_that_is_not_an_amount_is_refused(songs, home):
    home.mkdir()
    (home / "config.toml").write_text("[shotlist]\nmonthly_cap_usd = nan\n")
    (songs.folder / "Song.txt").write_text("words")
    with pytest.raises(SystemExit, match="monthly cap"):
        songs.run()


def test_budget_itself_blocks_on_nan(home):
    with pytest.raises(cc.BudgetExceeded):
        cc.Budget(float("nan"), 150, cc.UsageLog(home / "u.jsonl")).check(0.1, "x")
    with pytest.raises(cc.BudgetExceeded):
        cc.Budget(5, float("nan"), cc.UsageLog(home / "u.jsonl")).check(0.1, "x")


def test_damaged_usage_lines_are_reported_and_the_rest_still_count(home, caplog):
    home.mkdir()
    log = cc.UsageLog(home / "usage.jsonl")
    log.append({"program": "a", "cost_usd": 2.5})
    with open(log.path, "a") as fh:
        fh.write('[1]\n{"time": "x", "cost_usd": NaN}\n{"cost_usd": "lots"}\n{"cut sho\n')
    with caplog.at_level("WARNING"):
        assert [r["cost_usd"] for r in log.records()] == [2.5]
    assert "4 line(s)" in caplog.text
    with pytest.raises(cc.LedgerUnreadable, match="Line 2 and 3 more"):  # a report may go on; spending may not
        log.month_spend()


@pytest.mark.parametrize("flag", ["--title", "--audio", "--duration", "--bpm"])
def test_one_song_options_are_refused_for_a_folder(songs, flag):
    (songs.folder / "Song.txt").write_text("words")
    with pytest.raises(SystemExit, match=flag):
        songs.run(flag, "3")
    assert songs.paid == 0


def test_missing_audio_is_refused_before_paying(songs):
    (songs.folder / "Song.txt").write_text("words")
    with pytest.raises(SystemExit, match="Audio file not found"):
        songs.run(songs.folder / "Song.txt", "--audio", songs.folder / "nope.mp3", whole_folder=False)
    assert songs.paid == 0


# ---- files

def test_an_edited_word_file_survives_when_its_json_is_gone(songs):
    (songs.folder / "Song.txt").write_text("words")
    songs.run()
    d = songs.out / "Song"
    (d / "Song - Shot List.docx").write_bytes(b"edited")
    (d / "Song - Shot List.json").unlink()
    songs.run()
    assert (d / "Song - Shot List.docx").read_bytes() == b"edited"
    assert (d / "Song - Shot List v2.docx").exists() and (d / "Song - Shot List v2.json").exists()


def test_control_characters_do_not_lose_the_word_file(songs):
    (songs.folder / "Song.txt").write_text("words")
    odd = copy.deepcopy(SAMPLE)
    odd["concept"] = "por\x00ch\x0b"
    songs.client.answers[0] = message(odd)
    assert songs.run() == 0
    assert len(list((songs.out / "Song").iterdir())) == 4


def test_trouble_with_one_file_keeps_the_paid_answer_and_carries_on(songs, monkeypatch, capsys):
    for n in "AB":
        (songs.folder / f"{n}.txt").write_text("words")
    real = cli.to_docx
    monkeypatch.setattr(cli, "to_docx", lambda d, m, w, p: (_ for _ in ()).throw(RuntimeError("odd")) if p.name[0] == "A" else real(d, m, w, p))
    assert songs.run("--json") == 1
    report, st = statuses(capsys)
    assert st == [("A", "partly_written"), ("B", "written")]
    assert "A - Shot List.docx could not be written" in report["songs"][0]["error"]
    assert json.loads((songs.out / "A" / "A - Shot List.json").read_text())["shot_list"] == SAMPLE


def test_a_disk_that_cannot_save_stops_before_paying_for_more(songs, monkeypatch, capsys):
    for n in "ABC":
        (songs.folder / f"{n}.txt").write_text("words")

    def full(path, text):
        raise OSError("disk full")
    monkeypatch.setattr(cli, "_write_new", full)
    assert songs.run("--json") == 1
    assert statuses(capsys)[1] == [("A", "failed"), ("B", "not_started"), ("C", "not_started")]
    assert songs.paid == 1


def test_one_damaged_lyrics_file_does_not_stop_the_rest(songs, capsys):
    (songs.folder / "A.docx").write_bytes(b"not a word file")
    (songs.folder / "B.txt").write_text("words")
    assert songs.run("--json") == 1
    assert statuses(capsys)[1] == [("A", "failed"), ("B", "written")]


# ---- truthful reports

def test_songs_a_cap_stopped_are_all_listed(songs, capsys):
    for n in "ABC":
        (songs.folder / f"{n}.txt").write_text("words")
    songs.run("--json", "--max-usd", "1.6")
    report, st = statuses(capsys)
    assert [s for _, s in st] == ["written", "held", "not_started"]


def test_dry_run_says_when_a_cap_would_stop_it(songs, capsys):
    for n in "ABC":
        (songs.folder / f"{n}.txt").write_text("words")
    assert songs.run("--json", "--dry-run", "--max-usd", "0.8") == 0
    assert json.loads(capsys.readouterr().out)["may_stop_at_cap"] is True
    songs.run("--json", "--dry-run")
    assert "may_stop_at_cap" not in json.loads(capsys.readouterr().out)
    assert songs.paid == 0


@pytest.mark.parametrize("args", [["make", "--folder", "nope", "--json"], ["check", "nope.json", "--json"], ["export", "nope.json", "--json"]])
def test_json_mode_answers_in_json_when_refused(home, capsys, args, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert cli.main(args) == 1
    assert "not found" in json.loads(capsys.readouterr().out)["error"]


@pytest.mark.parametrize("text", ["{", "[]", "{}", '{"sections": [1]}', '{"sections": [{"shots": ["x"]}]}', '{"sections": [{}]}'])
def test_check_and_export_refuse_files_that_are_not_shot_lists(tmp_path, text):
    p = tmp_path / "x.json"
    p.write_text(text)
    for cmd in ("check", "export"):
        with pytest.raises(SystemExit):
            cli.main([cmd, str(p)])
    assert [f.name for f in tmp_path.iterdir()] == ["x.json"]


def test_check_repeats_warnings_it_cannot_recheck(tmp_path, capsys):
    p = tmp_path / "x.json"
    p.write_text(json.dumps({"warnings": ["Shot 3: not the lyric."], "shot_list": SAMPLE}))
    cli.main(["check", str(p)])
    out = capsys.readouterr().out
    assert "WARNING when it was made: Shot 3: not the lyric." in out and "No warnings" not in out


# ---- timing

def test_lrc_offset_repeats_word_stamps_and_rounding():
    text, timed = cli.lrc_to_lyrics("[offset:+2000]\n[00:12.90]One\n[00:20.0][01:30.0]Chorus\n[00:25.0]<00:25.00>Two <00:25.50>words")
    assert timed and text == "[0:11] One\n[0:18] Chorus\n[0:23] Two words\n[1:28] Chorus"
    assert cli.lrc_to_lyrics("[00:59.90]Last")[0] == "[1:00] Last"
    assert cli.lrc_to_lyrics("[offset:9000]\n[00:01.00]First")[0] == "[0:00] First"
    assert cli.lrc_to_lyrics("[Verse 1]\n[0:05.0]a\n[Chorus]\n[0:09.0]b\n") == ("[Verse 1]\n[0:05] a\n[Chorus]\n[0:09] b", True)
    assert cli.lrc_to_lyrics("no\nstamps") == ("no\nstamps", False)


def test_only_audio_with_exactly_the_song_name_sets_the_length(tmp_path):
    for n in ("Song [Live].txt", "Song [Live].demo.mp3", "Song [Live].MP3", "Song L.wav"):
        (tmp_path / n).write_text("")
    assert cli.find_sidecar(tmp_path / "Song [Live].txt", cc.AUDIO_EXTS).name == "Song [Live].MP3"


def test_notepad_unicode_lyrics(tmp_path):
    p = tmp_path / "s.txt"
    p.write_text("Don’t stop", "utf-16")
    assert cc.read_text_any(p) == "Don’t stop"


def test_late_start_empty_list_and_impossible_seconds():
    late = copy.deepcopy(SAMPLE)
    late["sections"][0]["shots"][0]["start"] = "0:04"
    assert any("first shot but starts at 0:04" in w for w in render.check_timing(late, 20))
    assert render.check_timing({"sections": []}, 200) == ["There are no shots in this list."]
    bad = copy.deepcopy(SAMPLE)
    bad["sections"][0]["shots"][0]["end"] = "0:75"
    assert render.check_timing(bad, 20) == ["Shot 1: time not in m:ss form (0:00 to 0:75)."]
    assert render.check_timing(SAMPLE, 20) == []


def test_lyrics_with_fine_stamps_still_match_lip_sync_lines():
    assert render.check_content(SAMPLE, "[00:10.25]Death comes knocking, knocking") == []


@pytest.mark.parametrize("args", [("--model", "claude-next-9"), ("--max-tokens", "0"), ("--max-tokens", "-5")])
def test_a_call_that_cannot_be_priced_is_refused_even_as_a_dry_run(songs, args):
    (songs.folder / "Song.txt").write_text("words")
    for extra in ((), ("--dry-run",)):
        with pytest.raises(SystemExit):
            songs.run(*args, *extra)
    assert songs.paid == 0


# ---- an answer is paid for once (2026-12-24)

def test_a_shot_list_that_could_not_be_saved_is_not_paid_for_again(songs, monkeypatch):
    (songs.folder / "Song.txt").write_text("words")
    real = cli.write_outputs
    monkeypatch.setattr(cli, "write_outputs", lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")))
    assert songs.run() == 1 and songs.paid == 1
    monkeypatch.setattr(cli, "write_outputs", real)
    assert songs.run() == 0 and songs.paid == 1
    assert songs.run("--force") == 0 and songs.paid == 2  # asked for a new one, so a new one is bought


@pytest.mark.parametrize("bad", [message(SAMPLE, stop_reason="max_tokens"), message(stop_reason="refusal"),
                                 message("not json"), RuntimeError("the line dropped")])
def test_a_song_that_keeps_failing_is_paid_for_three_times_at_most(songs, bad, capsys):
    (songs.folder / "Song.txt").write_text("words")
    songs.client = FakeClient([bad] * 6)
    for _ in range(5):
        assert songs.run() == 1
    assert songs.paid == 3
    capsys.readouterr()
    assert songs.run("--json") == 1
    assert "--force" in statuses(capsys)[0]["songs"][0]["error"]
    (songs.folder / "Song.txt").write_text("new words")  # a changed song gets a fresh start
    assert songs.run() == 1 and songs.paid == 4
    assert songs.run("--force") == 1 and songs.paid == 5


def test_long_prompts_to_haiku_are_priced_five_times_higher():
    from types import SimpleNamespace as NS
    use = lambda n: NS(input_tokens=n, output_tokens=1_000_000, cache_creation_input_tokens=0, cache_read_input_tokens=0)  # noqa: E731
    assert cc.cost_from_usage("claude-haiku-5-5", use(100_000)) == pytest.approx(0.01 + 0.50)
    assert cc.cost_from_usage("claude-haiku-5-5-20261001", use(200_000)) == pytest.approx(0.10 + 2.50)
    assert cc.cost_from_usage("claude-opus-5-5", use(200_000)) == pytest.approx(0.80 + 20.0)
