"""Synthetic songs, local files and canned replies only. No live client."""
import csv
import json

import pytest

from shotlist_maker import cli, creditcore as cc, render
from tests.conftest import FakeClient, message


def song():
    return dict(title="Tin Orbit", lyrics="A tin moon hums\nA glass kite spins",
                duration="0:08", duration_seconds=8)


def plan():
    shots = [dict(shot=n, start=start, end=end, kind="still", framing="wide",
                  description=line, image_prompt=line, lyric_line="", notes="",
                  motion_prompt="", end_frame_prompt="")
             for n, start, end, line in [(1, "0:00", "0:04", "A tin moon hums"),
                                        (2, "0:04", "0:08", "A glass kite spins")]]
    section = dict(section="Verse", start="0:00", end="0:08", lyrics=song()["lyrics"], shots=shots)
    return dict(song_title="Tin Orbit", concept="Sky", visual_style="paper", palette=[],
                timing_basis="clock", characters=[], locations=[], sections=[section],
                production_notes=[], risk_flags=[])


def ask(client, log, words="A tin moon hums"):
    return cc.generate_json(client, settings=cc.CallSettings(fallbacks=False),
                            budget=cc.Budget(5, 50, log), usage_log=log, program=cli.PROGRAM,
                            label="Tin Orbit", system="List shots", user=words,
                            schema=cli.SCHEMA, max_tokens=8000, keep=True)


def test_edited_word_copy_survives_sync(tmp_path, monkeypatch):
    # A second writer restores an edit just after the version was selected.
    choose = cli._next_base
    edited = tmp_path / "Tin Orbit" / "Tin Orbit - Shot List.docx"

    def restore(folder, stem):
        base = choose(folder, stem)
        edited.write_bytes(b"my revised directions")
        return base

    monkeypatch.setattr(cli, "_next_base", restore)
    cli.write_outputs(plan(), song(), tmp_path, "stand-in")
    assert edited.read_bytes() == b"my revised directions"


def test_restart_after_charge_reuses_reply(tmp_path, monkeypatch):
    log = cc.UsageLog(tmp_path / "usage.jsonl")
    client = FakeClient([message(plan()), message(plan())])
    settle = cc.Budget.settle

    def stop(*args, **kwargs):
        settle(*args, **kwargs)
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(cc.Budget, "settle", stop)
        with pytest.raises(KeyboardInterrupt):
            ask(client, log)
    assert len(log.records()) == 1
    assert ask(client, log) == plan()
    assert len(client.calls) == 1


def test_two_unsaved_versions_keep_both_replies(tmp_path):
    log = cc.UsageLog(tmp_path / "usage.jsonl")
    client = FakeClient([message(plan()), message(plan()), message(plan())])
    ask(client, log)  # output folder unavailable: no answer_saved
    ask(client, log, "A copper moon whistles")
    ask(client, log)  # retry the first version
    assert len(client.calls) == 2


def test_missing_usage_does_not_free_the_reserve(tmp_path):
    log = cc.UsageLog(tmp_path / "usage.jsonl")
    reply = message(plan())
    reply.usage = None  # answer arrived, billing counters did not
    client = FakeClient([reply])
    ask(client, log)
    maximum = cc.worst_case_cost(cc.DEFAULT_MODEL, "List shotsA tin moon hums" + json.dumps(cli.SCHEMA),
                                 8000, fallbacks=False)
    assert cc.Budget(5, 50, log).month_spent() >= maximum - 1e-6


def test_wrong_song_not_filed_without_warning(tmp_path):
    data = plan()
    data["song_title"] = "Velvet Staircase"
    data["sections"][0]["lyrics"] = "The velvet stairs rise"
    for shot in render.all_shots(data):
        shot["description"] = shot["image_prompt"] = "Velvet stairs"
    written, warnings, problems = cli.write_outputs(data, song(), tmp_path, "stand-in")
    assert not written or warnings or problems, written


def test_duplicate_shots_cannot_export_the_same_picture_name(tmp_path, capsys):
    data = plan()
    render.all_shots(data)[1]["shot"] = 1
    path = tmp_path / "cut.json"
    path.write_text(json.dumps({"shot_list": data}), encoding="utf-8")
    if cli.main(["export", str(path), "--json"]) != 0:
        return  # refusing a conflicting sheet is safe
    report = json.loads(capsys.readouterr().out)
    with open(report["file"], encoding="utf-8-sig", newline="") as file:
        names = [row["save_image_as"] for row in csv.DictReader(file)]
    assert len(names) == len(set(names)), names


def test_cut_off_json_is_not_a_finished_song(tmp_path):
    folder = tmp_path / "Tin Orbit"
    folder.mkdir()
    (folder / "Tin Orbit - Shot List.json").write_text('{"shot_list":', encoding="utf-8")
    assert not cli.already_done(tmp_path, "Tin Orbit")


def test_missing_verse_line_is_reported():
    data = plan()
    source = "A tin moon hums\nThe amber bell cracks\nA glass kite spins"
    assert render.check_content(data, source), "No section or shot includes the amber bell"


def test_last_three_seconds_need_picture():
    assert render.check_timing(plan(), duration=11), "Last shot ends at 0:08"


def test_half_second_overlap_is_reported():
    data = plan()
    render.all_shots(data)[1]["start"] = "0:03.5"
    assert render.check_timing(data, duration=8), "Both shots cover 0:03.5 to 0:04"
