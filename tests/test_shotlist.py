import json
from pathlib import Path

import docx
import pytest

from shotlist_maker import cli, render
from shotlist_maker import creditcore as cc
from tests.conftest import FakeClient, message


def shot(n, start, end, kind="still"):
    return {"shot": n, "start": start, "end": end, "kind": kind, "framing": "Wide", "description": "A porch at dusk.",
            "lyric_line": "Death comes knocking" if kind == "lip_sync" else "", "image_prompt": "Painted porch, 16:9",
            "end_frame_prompt": "Door open" if kind == "hero_motion" else "", "motion_prompt": "slow push-in", "notes": ""}


SAMPLE = {
    "song_title": "Test Song",
    "concept": "A man waits on a porch for an old friend.",
    "visual_style": "Paper theatre cutouts",
    "palette": ["ochre", "slate blue"],
    "timing_basis": "From the audio length.",
    "characters": [{"name": "The Singer", "description": "Gray beard, denim jacket.", "consistency_notes": "Same jacket."}],
    "locations": [{"name": "Porch", "description": "Wooden farmhouse porch."}],
    "sections": [
        {"section": "Verse 1", "start": "0:00", "end": "0:10", "lyrics": "line one\nline two",
         "shots": [shot(1, "0:00", "0:05"), shot(2, "0:05", "0:10", "hero_motion")]},
        {"section": "Chorus", "start": "0:10", "end": "0:20", "lyrics": "chorus",
         "shots": [shot(3, "0:10", "0:20", "lip_sync")]},
    ],
    "production_notes": ["Keep the jacket the same."],
    "risk_flags": ["None found."],
}


def songs_folder(tmp_path, n=1):
    folder = tmp_path / "songs"
    folder.mkdir()
    for i in range(n):
        (folder / f"Song {i + 1}.txt").write_text("Verse one\nChorus line\n", encoding="utf-8")
    (folder / "Song 1.notes.txt").write_text("Make it feel like autumn.", encoding="utf-8")
    return folder


def test_folder_run_writes_docx_md_json_and_logs(tmp_path, home, monkeypatch):
    fake = FakeClient([message(SAMPLE), message(SAMPLE)])
    monkeypatch.setattr(cc, "make_client", lambda: fake)
    out = tmp_path / "out"
    rc = cli.main(["make", "--folder", str(songs_folder(tmp_path, 2)), "--out", str(out)])
    assert rc == 0
    assert len(fake.calls) == 2
    folder = out / "Song 1"
    assert (folder / "Song 1 - Shot List.docx").exists()
    assert (folder / "Song 1 - Shot List.md").exists()
    saved = json.loads((folder / "Song 1 - Shot List.json").read_text(encoding="utf-8"))
    assert saved["shot_list"]["concept"] == SAMPLE["concept"]

    req = fake.calls[0]
    assert req["model"] == "claude-opus-5-5"
    assert req["thinking"] == {"type": "adaptive"}
    assert req["output_config"]["effort"] == "high"
    assert req["output_config"]["format"]["type"] == "json_schema"
    assert req["fallbacks"] == "default"
    assert req["betas"] == ["server-side-fallback-2026-07-01"]
    assert req["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert "Make it feel like autumn." in req["messages"][0]["content"]

    records = cc.UsageLog(home / "usage.jsonl").records()
    assert len(records) == 2 and records[0]["program"] == "shotlist-maker"
    # 2000 in * $4/M + 6000 out * $20/M
    assert records[0]["cost_usd"] == pytest.approx(0.008 + 0.12)

    text = "\n".join(p.text for p in docx.Document(str(folder / "Song 1 - Shot List.docx")).paragraphs)
    assert "Music Video Shot List" in text and "Paper theatre cutouts" in text


def test_second_run_skips_done_and_force_writes_v2(tmp_path, home, monkeypatch):
    folder = songs_folder(tmp_path)
    out = tmp_path / "out"
    fake = FakeClient([message(SAMPLE)])
    monkeypatch.setattr(cc, "make_client", lambda: fake)
    assert cli.main(["make", "--folder", str(folder), "--out", str(out)]) == 0
    assert cli.main(["make", "--folder", str(folder), "--out", str(out)]) == 0
    assert len(fake.calls) == 1
    fake.answers.append(message(SAMPLE))
    assert cli.main(["make", "--folder", str(folder), "--out", str(out), "--force"]) == 0
    assert (out / "Song 1" / "Song 1 - Shot List v2.docx").exists()
    assert (out / "Song 1" / "Song 1 - Shot List.docx").exists()


def test_per_run_cap_stops_before_calling(tmp_path, home, monkeypatch):
    fake = FakeClient([])
    monkeypatch.setattr(cc, "make_client", lambda: fake)
    rc = cli.main(["make", "--folder", str(songs_folder(tmp_path)), "--out", str(tmp_path / "o"), "--max-usd", "0.05"])
    assert rc == 0 and fake.calls == []


def test_monthly_cap_counts_earlier_spend_from_any_program(tmp_path, home, monkeypatch):
    cc.UsageLog(home / "usage.jsonl").append({"program": "sync-pitch-kit", "cost_usd": 149.9})
    fake = FakeClient([])
    monkeypatch.setattr(cc, "make_client", lambda: fake)
    cli.main(["make", "--folder", str(songs_folder(tmp_path)), "--out", str(tmp_path / "o"), "--monthly-cap", "150"])
    assert fake.calls == []


def test_refusal_logs_cost_writes_nothing(tmp_path, home, monkeypatch):
    fake = FakeClient([message("", stop_reason="refusal")])
    monkeypatch.setattr(cc, "make_client", lambda: fake)
    out = tmp_path / "out"
    rc = cli.main(["make", "--folder", str(songs_folder(tmp_path)), "--out", str(out)])
    assert rc == 1
    assert not (out / "Song 1").exists()
    assert len(cc.UsageLog(home / "usage.jsonl").records()) == 1


def test_dry_run_never_builds_a_client(tmp_path, home, monkeypatch):
    def boom():
        raise AssertionError("dry run must not call the API")

    monkeypatch.setattr(cc, "make_client", boom)
    assert cli.main(["make", "--folder", str(songs_folder(tmp_path)), "--out", str(tmp_path / "o"), "--dry-run"]) == 0


def test_auth_error_stops_run(tmp_path, home, monkeypatch):
    import anthropic
    import httpx2

    req = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")
    err = anthropic.AuthenticationError("bad key", response=httpx2.Response(401, request=req), body=None)
    fake = FakeClient([err])
    monkeypatch.setattr(cc, "make_client", lambda: fake)
    assert cli.main(["make", "--folder", str(songs_folder(tmp_path, 2)), "--out", str(tmp_path / "o")]) == 2
    assert len(fake.calls) == 1


def test_single_song_with_duration_and_title(tmp_path, home, monkeypatch):
    lyr = tmp_path / "dck.txt"
    lyr.write_text("Knock knock", encoding="utf-8")
    fake = FakeClient([message(SAMPLE)])
    monkeypatch.setattr(cc, "make_client", lambda: fake)
    out = tmp_path / "out"
    rc = cli.main(["make", str(lyr), "--title", "Death Comes Knocking", "--duration", "0:20", "--bpm", "92",
                   "--style", "paper theatre", "--out", str(out)])
    assert rc == 0
    content = fake.calls[0]["messages"][0]["content"]
    assert "Death Comes Knocking" in content and "0:20" in content and "92 BPM" in content
    assert (out / "Death Comes Knocking" / "Death Comes Knocking - Shot List.md").exists()


def test_lrc_timestamps_kept():
    text, timed = cli.lrc_to_lyrics("[ar:Jason Moon]\n[00:12.50]First line\n[01:05.00]Second line")
    assert timed
    assert text == "[0:12] First line\n[1:05] Second line"


def test_timing_warnings():
    data = json.loads(json.dumps(SAMPLE))
    data["sections"][1]["shots"][0]["start"] = "0:14"
    w = render.check_timing(data, duration=40)
    assert any("gap" in x for x in w)
    assert any("song runs to 0:40" in x for x in w)
    assert render.check_timing(SAMPLE, duration=20) == []


def test_usage_command(tmp_path, home, capsys):
    cc.UsageLog(home / "usage.jsonl").append({"program": "shotlist-maker", "cost_usd": 1.25, "input_tokens": 10, "output_tokens": 20})
    assert cli.main(["usage"]) == 0
    assert "$1.25" in capsys.readouterr().out


def test_lock_blocks_second_run(tmp_path):
    with cc.RunLock(tmp_path):
        with pytest.raises(SystemExit):
            with cc.RunLock(tmp_path):
                pass
    assert not (tmp_path / ".run.lock").exists()


def test_safe_name_and_versions(tmp_path):
    assert cc.safe_name('What: "Now"?') == "What Now"
    (tmp_path / "A.txt").write_text("x")
    assert cc.next_version_path(tmp_path, "A", ".txt").name == "A v2.txt"


def test_schema_is_strict():
    from shotlist_maker.pipeline import SCHEMA

    def walk(node):
        if node.get("type") == "object":
            assert node["additionalProperties"] is False
            assert set(node["required"]) == set(node["properties"])
            for v in node["properties"].values():
                walk(v)
        if node.get("type") == "array":
            walk(node["items"])

    walk(SCHEMA)


def test_key_comes_only_from_background_variable(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-should-not-be-used")
    monkeypatch.delenv("BACKGROUND_ANTHROPIC_API_KEY", raising=False)
    with pytest.raises(cc.MissingKeyError):
        cc.make_client()
    monkeypatch.setenv("BACKGROUND_ANTHROPIC_API_KEY", "sk-background")
    assert cc.make_client().api_key == "sk-background"


def test_missing_key_stops_cleanly_without_spending(tmp_path, home, monkeypatch):
    monkeypatch.delenv("BACKGROUND_ANTHROPIC_API_KEY", raising=False)
    rc = cli.main(["make", "--folder", str(songs_folder(tmp_path, 1)), "--out", str(tmp_path / "out")])
    assert rc == 2
    assert not (home / "usage.jsonl").exists() or (home / "usage.jsonl").read_text() == ""


def test_sub_second_shot_warns():
    data = json.loads(json.dumps(SAMPLE))
    data["sections"][0]["shots"][1]["end"] = "0:05.4"
    w = render.check_timing(data, duration=20)
    assert any("too short to cut" in x and "0.4s" in x for x in w)
    assert render.check_timing(SAMPLE, duration=20) == []


def test_check_command_is_read_only_and_json(tmp_path, capsys):
    data = json.loads(json.dumps(SAMPLE))
    data["sections"][1]["shots"][0]["start"] = "0:14"  # creates a gap warning
    payload = {"meta": {"title": "Test Song", "duration_text": "0:20"}, "warnings": [], "shot_list": data}
    f = tmp_path / "Test Song - Shot List.json"
    before = json.dumps(payload, indent=2)
    f.write_text(before, encoding="utf-8")
    assert cli.main(["check", str(f), "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["song_title"] == "Test Song" and result["shots"] == 3
    assert result["counts"] == {"still": 1, "hero_motion": 1, "lip_sync": 1}
    assert any("gap" in x for x in result["warnings"])
    assert f.read_text(encoding="utf-8") == before  # never rewritten


def test_usage_json_is_machine_readable(home, capsys):
    cc.UsageLog(home / "usage.jsonl").append({"program": "shotlist-maker", "cost_usd": 1.25, "input_tokens": 10, "output_tokens": 20})
    assert cli.main(["usage", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["calls"] == 1 and payload["total_usd"] == 1.25
    assert payload["by_program"]["shotlist-maker"]["output_tokens"] == 20
