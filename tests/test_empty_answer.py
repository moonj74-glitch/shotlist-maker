"""Claude (claude-opus-5-6), 2027-01-02. Found by Vibe Computer Code in 4ddf6bb. Made-up words and names only."""
import pytest

from shotlist_maker import cli
from shotlist_maker import creditcore as cc
from tests.conftest import FakeClient, message
from tests.test_shotlist import SAMPLE, songs_folder

WORDS = "Made up harbor lights\nna\u00efve caf\u00e9 \u201cdoor\u201d\n"


@pytest.mark.parametrize("encoding", ["utf-16-le", "utf-16-be", "utf-16", "utf-8", "utf-8-sig", "cp1252"])
def test_words_are_read_however_they_were_saved(tmp_path, encoding):
    file = tmp_path / "old.txt"
    file.write_bytes(WORDS.encode(encoding))
    assert cc.read_text_any(file) == WORDS.strip()


@pytest.mark.parametrize("raw", [b"\x01\x00" * 50, bytes(200), b"good text\0here", b"MZ\x90\x00" + bytes(range(256)) * 2])
def test_a_file_that_is_no_text_is_named_and_refused(tmp_path, raw):
    file = tmp_path / "old.txt"
    file.write_bytes(raw)
    with pytest.raises(ValueError, match="old.txt is not a text file"):
        cc.read_text_any(file)


def test_a_damaged_song_file_costs_nothing_and_the_others_go_on(tmp_path, home, monkeypatch):
    fake = FakeClient([message(SAMPLE)])
    monkeypatch.setattr(cc, "make_client", lambda: fake)
    folder = songs_folder(tmp_path)
    (folder / "Bad.txt").write_bytes(b"\x01\x00" * 50)
    assert cli.main(["make", "--folder", str(folder), "--out", str(tmp_path / "out")]) == 1
    assert len(fake.calls) == 1 and "Verse one" in str(fake.calls[0]["messages"])


@pytest.mark.parametrize("sections", [[], [dict(SAMPLE["sections"][0], shots=[])]])
def test_an_answer_without_shots_is_no_finished_list_and_is_paid_for_three_times_at_most(tmp_path, home, monkeypatch, capsys, sections):
    fake = FakeClient([message(dict(SAMPLE, sections=sections))] * 5)
    monkeypatch.setattr(cc, "make_client", lambda: fake)
    folder, out = songs_folder(tmp_path), tmp_path / "out"
    for _ in range(5):
        assert cli.main(["make", "--folder", str(folder), "--out", str(out), "--json"]) == 1
        said = capsys.readouterr().out
        assert '"failed"' in said and "without a single shot" in said
    assert len(fake.calls) == 3
    assert len(cc.UsageLog(home / "usage.jsonl").records()) == 3  # each paid try is in the spending record
    assert not list(out.rglob("*Shot List*"))

    good = FakeClient([message(SAMPLE)])
    monkeypatch.setattr(cc, "make_client", lambda: good)
    assert cli.main(["make", "--folder", str(folder), "--out", str(out), "--force"]) == 0
    assert list(out.rglob("*Shot List.json"))


def test_check_says_plainly_that_a_file_is_no_text(tmp_path):
    file = tmp_path / "list.json"
    file.write_bytes(bytes(200))
    with pytest.raises(SystemExit, match="not a text file"):
        cli.main(["check", str(file)])
