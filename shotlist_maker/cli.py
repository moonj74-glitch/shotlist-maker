"""Command line for the shot list maker.

    shotlist make --folder "D:\\Songs to storyboard" --out "D:\\Shot Lists"
    shotlist make "Death Comes Knocking.txt" --audio "Death Comes Knocking.mp3" --notes "paper theatre"
    shotlist usage
"""
from __future__ import annotations

import argparse
import base64
import datetime as _dt
import json
import logging
import math
import os
import re
import tempfile
from pathlib import Path
from typing import Optional

from . import __version__
from . import creditcore as cc
from .pipeline import DEFAULT_PIPELINE, SCHEMA, SYSTEM_PROMPT, build_user_prompt
from .render import (all_shots, check_content, check_timing, counts, shape_problem, to_docx, to_markdown,
                     to_prompt_csv)

PROGRAM = "shotlist-maker"
log = logging.getLogger(PROGRAM)

_LRC = re.compile(r"\s*\[(\d+):(\d{1,2})(?:[.:](\d+))?\]")
_LRC_WORD = re.compile(r"<\d+:\d{1,2}(?:[.:]\d+)?>")
_LRC_OFFSET = re.compile(r"\s*\[offset:\s*([+-]?\d+)\s*\]\s*", re.I)


def lrc_to_lyrics(text: str) -> tuple[str, bool]:
    """Keep timed-lyric stamps as [m:ss], to the nearest second; drop LRC tag lines like [ar:...].

    [offset:ms] moves every stamp (a plus sign means the words come sooner), a line stamped more than
    once ([0:20][1:30]Chorus) is written out at each time, and per-word stamps are removed."""
    offset = 0.0
    stamped = False
    pending: list[str] = []  # unstamped lines stay just before the stamped line that follows them
    order: list[tuple[float, list[str], str]] = []
    for line in text.splitlines():
        m = _LRC_OFFSET.fullmatch(line)
        if m:
            offset = int(m.group(1)) / 1000
            continue
        if re.fullmatch(r"\s*\[[a-zA-Z]+:.*\]\s*", line):
            continue
        times, pos = [], 0
        while m := _LRC.match(line, pos):
            times.append(int(m.group(1)) * 60 + int(m.group(2)) + float("0." + (m.group(3) or "0")))
            pos = m.end()
        words = re.sub(r"\s+", " ", _LRC_WORD.sub(" ", line[pos:])).strip()
        if not times:
            pending.append(words)
            continue
        stamped = True
        for t in times:
            order.append((t, pending, words))
            pending = []
    if not stamped:
        return "\n".join(pending).strip(), False
    out: list[str] = []
    for t, before, words in sorted(order, key=lambda x: x[0]):
        s = math.ceil(max(0.0, t - offset - 0.5))
        out += before + [f"[{s // 60}:{s % 60:02d}] {words}".strip()]
    return "\n".join(out + pending).strip(), True


def find_sidecar(lyrics_path: Path, exts: set[str]) -> Optional[Path]:
    """The file with exactly the same name but another ending ('Song.mp3', not 'Song.demo.mp3')."""
    for p in sorted(lyrics_path.parent.iterdir()):
        if p.suffix.lower() in exts and p != lyrics_path and p.stem.casefold() == lyrics_path.stem.casefold():
            return p
    return None


_IMAGE_EXTS = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp"}


def find_storyboard_images(folder, title: str) -> list:
    """Storyboard stills named '<song title>.<ext>' in the folder, as paths."""
    d = Path(folder)
    if not d.is_dir():
        log.warning("Storyboard folder not found: %s", d)
        return []
    want = cc.safe_name(title, 300).casefold()  # as a file name: "Where Did You Go?" can only be saved without the "?"
    found = [p for p in sorted(d.iterdir())
             if _IMAGE_EXTS.get(p.suffix.lower()) and cc.safe_name(p.stem, 300).casefold() == want]
    if not found:
        log.warning("%s: no picture with this song's name in %s, so none is sent with it.", title, d)
    return found


def load_storyboard_images(folder, title: str) -> list:
    """Existing storyboard stills named '<song title>.<ext>' become vision input for that song."""
    return [(_IMAGE_EXTS[p.suffix.lower()], base64.b64encode(p.read_bytes()).decode("ascii"))
            for p in find_storyboard_images(folder, title)]


def load_song(path: Path, args: argparse.Namespace, single: bool) -> dict:
    path = Path(path)
    text = cc.read_text_any(path)
    timed = False
    if path.suffix.lower() == ".lrc":
        text, timed = lrc_to_lyrics(text)
    title = (args.title if single and args.title else None) or path.stem.replace("_", " ").strip()

    notes = []
    notes_path = path.parent / f"{path.stem}.notes.txt"
    if notes_path.exists():
        notes.append(cc.read_text_any(notes_path))
    if args.notes:
        notes.append(args.notes)
    if args.notes_file:
        notes.append(cc.read_text_any(Path(args.notes_file)))

    duration = None
    if single and args.audio and not Path(args.audio).is_file():
        raise SystemExit(f"Audio file not found: {args.audio}")
    audio = Path(args.audio) if (single and args.audio) else find_sidecar(path, cc.AUDIO_EXTS)
    if audio and audio.exists():
        duration = cc.audio_duration_seconds(audio)
    if duration is None and single and args.duration:
        duration = cc.parse_time(args.duration)
        if duration is None:
            raise SystemExit(f"--duration must look like 4:12, got {args.duration!r}")
    return {
        "title": title,
        "artist": args.artist,
        "lyrics": text,
        "timed": timed,
        "notes": "\n\n".join(n for n in notes if n),
        "duration": cc.fmt_time(duration) if duration else None,
        "duration_seconds": duration,
        "bpm": args.bpm if single else None,
        "style": args.style,
        "source": str(path),
    }


def collect_inputs(args: argparse.Namespace) -> list[Path]:
    paths: list[Path] = [Path(p) for p in args.songs]
    if args.folder:
        folder = Path(args.folder)
        if not folder.is_dir():
            raise SystemExit(f"Folder not found: {folder}")
        for p in sorted(folder.iterdir()):
            if p.suffix.lower() in cc.LYRIC_EXTS and not p.stem.lower().endswith(".notes") and not p.name.startswith("~$"):
                paths.append(p)
    missing = [str(p) for p in paths if not p.exists()]
    if missing:
        raise SystemExit("Lyrics file not found: " + ", ".join(missing))
    if not paths:
        raise SystemExit("Give one or more lyrics files, or --folder with .txt/.docx/.md/.lrc lyric files in it.")
    return paths


def already_done(out_dir: Path, title: str) -> bool:
    folder = out_dir / cc.safe_name(title)
    start = f"{cc.safe_name(title)} - Shot List".casefold()  # compared as text: a title may hold [ ]
    if not folder.is_dir():
        return False
    for path in folder.iterdir():
        if not re.fullmatch(re.escape(start) + r"(?: v\d+)?\.json", path.name.casefold()):
            continue
        try:
            _, payload, data = _load_saved(str(path))
        except (OSError, ValueError, SystemExit):
            log.warning("%s is unreadable or incomplete; not counting it as finished.", path)
            continue
        meta = payload.get("meta")
        saved_title = (meta.get("title") if isinstance(meta, dict) else None) or data.get("song_title")
        if all_shots(data) and (not saved_title or saved_title == title):
            return True
    return False


def _next_base(folder: Path, stem: str) -> Path:
    """The first 'Stem', 'Stem v2'... that none of the four files is using, so an edited Word file is
    safe even if the .json beside it has gone."""
    n = 1
    while True:
        name = stem if n == 1 else f"{stem} v{n}"
        if not any((folder / (name + tail)).exists() for tail in (".json", ".md", ".docx", " - Prompts.csv")):
            return folder / name
        n += 1


def _write_new(path: Path, text: str) -> None:
    """Write all of a new file or none of it, never over an existing one."""
    with tempfile.NamedTemporaryFile(dir=path.parent, suffix=".part", delete=False) as fh:
        part = Path(fh.name)
    try:
        with part.open("w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        # Both operations fail if another writer claimed the name while we were writing.
        if os.name == "nt":
            part.rename(path)
        else:
            os.link(part, path)
    finally:
        part.unlink(missing_ok=True)


def write_outputs(data: dict, song: dict, out_dir: Path, model: str) -> tuple[list[Path], list[str], list[str]]:
    """Returns the files written, the warnings about the shot list, and any files that couldn't be written.

    The .json (the answer that was paid for) goes first; trouble with one of the others doesn't lose it."""
    folder = out_dir / cc.safe_name(song["title"])
    folder.mkdir(parents=True, exist_ok=True)
    stem = f"{cc.safe_name(song['title'])} - Shot List"
    base = _next_base(folder, stem)
    json_path = base.with_name(base.name + ".json")
    meta = {
        "title": song["title"],
        "made": _dt.date.today().isoformat(),
        "model": model,
        "duration_text": (cc.fmt_time(song["duration_seconds"], precise=True) if song.get("duration_seconds")
                          else song["duration"] or "estimated (no audio given)"),
    }
    warnings = check_timing(data, song.get("duration_seconds")) + check_content(data, song.get("lyrics"), song["title"])
    _write_new(json_path, json.dumps({"meta": meta, "warnings": warnings, "shot_list": data}, indent=2, ensure_ascii=False))
    written, problems = [json_path], []
    for tail, write in (
        (".docx", lambda p: to_docx(data, meta, warnings, p)),
        (".md", lambda p: _write_new(p, to_markdown(data, meta, warnings))),
        (" - Prompts.csv", lambda p: to_prompt_csv(data, p)),
    ):
        path = base.with_name(base.name + tail)
        try:
            write(path)
            written.append(path)
        except Exception as exc:
            problems.append(f"{path.name} could not be written ({exc}). The shot list itself is safe in {json_path.name}.")
    return written, warnings, problems


def _money(value, name: str) -> float:
    try:
        n = float(value)
    except (TypeError, ValueError):
        n = math.nan
    if not math.isfinite(n) or n < 0:
        raise SystemExit(f"{name} must be an amount in dollars like 5.00, not {value!r}.")
    return n


def cmd_make(args: argparse.Namespace) -> int:
    cfg = cc.load_config(args.config, "shotlist")
    cc.add_prices(cfg)
    model = args.model or cfg.get("model", cc.DEFAULT_MODEL)
    effort = args.effort or cfg.get("effort", cc.DEFAULT_EFFORT)
    per_run = _money(args.max_usd if args.max_usd is not None else cfg.get("per_run_cap_usd", 5.0), "The per-run cap")
    monthly = _money(args.monthly_cap if args.monthly_cap is not None else cfg.get("monthly_cap_usd", 150.0), "The monthly cap")
    if args.max_tokens < 1:
        raise SystemExit(f"--max-tokens must be 1 or more, not {args.max_tokens}.")
    try:
        for m in cc.attempts(model, not args.no_fallbacks):
            cc.price_for(m)
    except cc.PriceUnknown as exc:
        raise SystemExit(str(exc))
    if args.max_songs is not None and args.max_songs < 1:
        raise SystemExit(f"--max-songs must be 1 or more, not {args.max_songs}.")
    out_dir = Path(args.out or cfg.get("output_folder") or "Shot Lists")
    usage_log = cc.UsageLog(Path(cfg.get("usage_log") or cc.default_home() / "usage.jsonl"))
    log_file = Path(args.log_file) if args.log_file else out_dir / "shotlist-run.log"
    cc.setup_logging(log_file, args.verbose)
    if args.style is None:
        args.style = cfg.get("style")
    if args.artist is None:
        args.artist = cfg.get("artist", "Jason Moon")

    pipeline_text = DEFAULT_PIPELINE
    pipeline_file = args.pipeline_file or cfg.get("pipeline_file")
    if pipeline_file:
        try:
            pipeline_text = cc.read_text_any(Path(pipeline_file))
        except ValueError as exc:
            raise SystemExit(str(exc))
    system = SYSTEM_PROMPT.format(pipeline=pipeline_text)

    report: dict = {"program": PROGRAM, "dry_run": bool(args.dry_run), "model": model, "songs": []}

    def finish(rc: int) -> int:
        if args.json:
            report["exit_code"] = rc
            print(json.dumps(report, indent=2))  # ASCII: a Windows pipe may not be UTF-8
        return rc

    paths = collect_inputs(args)
    single = len(paths) == 1 and not args.folder
    one_only = [f"--{n}" for n in ("title", "audio", "duration", "bpm") if getattr(args, n) is not None]
    if one_only and not single:
        raise SystemExit(f"{', '.join(one_only)} only work with one lyrics file at a time, not a folder or several songs.")
    songs, failures = [], 0
    using: dict[str, str] = {}
    for p in paths:
        try:
            s = load_song(p, args, single)
        except Exception as exc:  # one damaged file shouldn't stop the others
            log.error("%s can't be read: %s", p, exc)
            report["songs"].append({"title": p.stem, "status": "failed", "error": f"{p.name} can't be read: {exc}"})
            failures += 1
            continue
        key = cc.safe_name(s["title"]).casefold()
        if key in using:  # Song.txt beside Song.lrc: one song, so don't pay for it twice
            log.warning("%s has the same title as %s; only the first is used.", p.name, using[key])
            report["songs"].append({"title": s["title"], "status": "skipped",
                                    "error": f"{p.name} has the same title as {using[key]}, which is used instead"})
            continue
        using[key] = p.name
        songs.append(s)
    todo = [s for s in songs if args.force or not already_done(out_dir, s["title"])]
    skipped = len(songs) - len(todo)
    for s in todo[args.max_songs:] if args.max_songs else []:
        report["songs"].append({"title": s["title"], "status": "not_started", "error": "--max-songs reached"})
    if args.max_songs:
        todo = todo[: args.max_songs]
    for s in todo:
        if not s["lyrics"].strip():
            log.warning("%s has no words in it, so it will be treated as an instrumental.", s["source"])
    report["already_done"] = skipped
    log.info("shotlist-maker %s: %d song(s) to do, %d already done, model %s, effort %s", __version__, len(todo), skipped, model, effort)

    storyboards = Path(args.storyboards) if args.storyboards else None

    if args.dry_run:
        budget = cc.Budget(per_run, monthly, usage_log)
        total = 0.0
        for s in todo:
            n_imgs = len(find_storyboard_images(storyboards, s["title"])) if storyboards else 0
            est = cc.worst_case_cost(model, system + build_user_prompt(s) + json.dumps(SCHEMA), args.max_tokens,
                                     not args.no_fallbacks, n_imgs)
            total += est
            report["songs"].append({"title": s["title"], "status": "planned", "max_usd": round(est, 4)})
            log.info("[dry run] %s: up to $%.2f (length %s%s)", s["title"], est, s["duration"] or "estimate",
                     f", {n_imgs} storyboard image(s)" if n_imgs else "")
        month = budget.month_report()
        spent = month["month_usd"]
        log.info("[dry run] Up to $%.2f for %d song(s). Month so far: %s of $%.2f cap. Per-run cap $%.2f. Nothing was sent.",
                 total, len(todo), "unknown" if spent is None else f"${spent:.2f}", monthly, per_run)
        if spent is None:
            log.warning("[dry run] A real run would be refused. %s", month["month_error"])
            report["may_stop_at_cap"] = True
        elif total > per_run or spent + total > monthly:
            log.warning("[dry run] That could pass a cap, so a real run may stop before the last song.")
            report["may_stop_at_cap"] = True
        report.update(max_usd_total=round(total, 4), **month, monthly_cap_usd=monthly)
        return finish(1 if failures else 0)

    if not todo:
        log.info("Nothing new to do.")
        return finish(1 if failures else 0)

    budget = cc.Budget(per_run, monthly, usage_log)
    settings = cc.CallSettings(model=model, effort=effort, fallbacks=not args.no_fallbacks)
    try:
        client = cc.make_client()
    except cc.MissingKeyError as e:
        log.error(str(e))
        report["error"] = str(e)
        return finish(2)
    with cc.RunLock(out_dir):
        for i, s in enumerate(todo):
            if not args.force and already_done(out_dir, s["title"]):  # another run finished it meanwhile
                report["already_done"] += 1
                continue
            try:
                user = build_user_prompt(s)
                imgs = load_storyboard_images(storyboards, s["title"]) if storyboards else []
                if imgs:
                    user += ("\n\nAttached: the existing storyboard image(s) for this song. Match their look, "
                             "palette, framing and character design in the shot descriptions and image prompts.")
                    log.info("%s: attaching %d storyboard image(s) from %s", s["title"], len(imgs), storyboards)
                data = cc.generate_json(
                    client, settings=settings, budget=budget, usage_log=usage_log, program=PROGRAM,
                    label=s["title"], system=system, user=user, schema=SCHEMA, max_tokens=args.max_tokens,
                    images=imgs or None, keep=True, fresh=args.force,
                    unusable=lambda d: None if all_shots(d) else "the answer came back without a single shot.",
                )
            except cc.BudgetExceeded as exc:
                log.warning("%s", exc)
                report["songs"].append({"title": s["title"], "status": "held", "error": str(exc)})
                unknown = isinstance(exc, cc.LedgerUnreadable)
                failures += unknown  # a cap is a normal stop; a spending record nobody can read needs a person
                for later in todo[i + 1:]:
                    report["songs"].append({"title": later["title"], "status": "not_started",
                                            "error": "this month's spend can't be checked" if unknown else "a spending cap was reached"})
                break
            except cc.ClaudeCallError as exc:
                log.error("%s", exc)
                report["songs"].append({"title": s["title"], "status": "failed", "error": str(exc)})
                failures += 1
                continue
            except Exception as exc:  # API or network trouble: stop cleanly, keep what's done
                report["songs"].append({"title": s["title"], "status": "failed", "error": str(exc)})
                if _fatal(exc):
                    log.error("Stopping: %s", exc)
                    for later in todo[i + 1:]:
                        report["songs"].append({"title": later["title"], "status": "not_started", "error": "the run stopped early"})
                    report.update(spent_usd=round(budget.spent_this_run, 6), **budget.month_report(), monthly_cap_usd=monthly)
                    return finish(2)
                log.error("%s failed: %s", s["title"], exc)
                failures += 1
                continue
            try:
                paths_written, warnings, problems = write_outputs(data, s, out_dir, model)
            except OSError as exc:  # full disk, locked folder: every later song would be paid for and lost too
                log.error("Stopping: the shot list for %s could not be saved: %s", s["title"], exc)
                report["songs"].append({"title": s["title"], "status": "failed", "error": f"could not be saved: {exc}"})
                for later in todo[i + 1:]:
                    report["songs"].append({"title": later["title"], "status": "not_started", "error": "the run stopped early"})
                failures += 1
                break
            cc.answer_saved(usage_log, PROGRAM, s["title"])
            for warning in warnings:
                log.warning("%s: %s", s["title"], warning)
            for p in paths_written:
                log.info("Wrote %s", p)
            for problem in problems:
                log.error("%s: %s", s["title"], problem)
            entry = {"title": s["title"], "status": "partly_written" if problems else "written",
                     "files": [str(p) for p in paths_written], "warnings": warnings}
            if problems:
                entry["error"] = " ".join(problems)
                failures += 1
            report["songs"].append(entry)
    month = budget.month_report()
    report.update(spent_usd=round(budget.spent_this_run, 6), **month, monthly_cap_usd=monthly)
    log.info("Done. This run spent $%.2f; this month %s of the $%.2f cap.", budget.spent_this_run,
             "unknown" if month["month_usd"] is None else f"${month['month_usd']:.2f}", monthly)
    return finish(1 if failures else 0)


def _fatal(exc: Exception) -> bool:
    try:
        import anthropic
    except ImportError:  # pragma: no cover
        return True
    return isinstance(exc, (anthropic.AuthenticationError, anthropic.PermissionDeniedError, anthropic.APIConnectionError))


def _load_saved(json_file: str) -> tuple[Path, dict, dict]:
    path = Path(json_file)
    if not path.is_file():
        raise SystemExit(f"Shot list JSON not found: {path}")
    try:
        payload = json.loads(cc.read_text_any(path))
    except json.JSONDecodeError as exc:
        raise SystemExit(f"{path.name} has a typo or is cut short near line {exc.lineno}: {exc.msg}")
    except ValueError as exc:
        raise SystemExit(str(exc))
    data = payload.get("shot_list", payload) if isinstance(payload, dict) else payload
    problem = shape_problem(data)
    if problem:
        raise SystemExit(f"Not a shot list JSON ({problem}): {path}")
    return path, payload, data


def cmd_check(args: argparse.Namespace) -> int:
    """Re-validate a saved shot-list JSON. Read-only: the file is never rewritten, so saved sections/shots are preserved."""
    path, payload, data = _load_saved(args.json_file)
    meta = payload.get("meta") or {}
    duration = None
    duration_text = meta.get("duration_text") or ""
    if duration_text and duration_text != "estimated (no audio given)":
        duration = cc.parse_time(duration_text)
    warnings = check_timing(data, duration) + check_content(data)
    result = {
        "file": str(path),
        "song_title": data.get("song_title") or meta.get("title"),
        "shots": len(all_shots(data)),
        "counts": dict(counts(data)),
        "warnings": warnings,
        "saved_warnings": payload.get("warnings", []),
    }
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print(f"{result['song_title']}: {result['shots']} shots ({', '.join(f'{v} {k}' for k, v in sorted(result['counts'].items()))})")
        if warnings:
            for w in warnings:
                print(f"WARNING: {w}")
        earlier = [w for w in result["saved_warnings"] if w not in warnings]
        for w in earlier:  # e.g. a lip-sync line checked against the full lyrics, which this file doesn't hold
            print(f"WARNING when it was made: {w}")
        if not warnings and not earlier:
            print("No warnings.")
    return 0


def cmd_export(args: argparse.Namespace) -> int:
    """Write the prompt spreadsheet for a saved shot list (e.g. one made before it existed). No API use;
    never overwrites (a second export gets ' v2')."""
    path, payload, data = _load_saved(args.json_file)
    out = cc.next_version_path(path.parent, path.stem + " - Prompts", ".csv")
    to_prompt_csv(data, out)
    warnings = check_content(data)
    for warning in payload.get("warnings") or []:
        if warning not in warnings:
            warnings.append(warning)
    if args.json:
        print(json.dumps({"file": str(out), "shots": len(all_shots(data)), "warnings": warnings}, indent=2))
    else:
        for warning in warnings:
            print(f"WARNING: {warning}")
        print(f"Wrote {out}")
    return 0


def cmd_usage(args: argparse.Namespace) -> int:
    cfg = cc.load_config(args.config, "shotlist")
    usage_log = cc.UsageLog(Path(cfg.get("usage_log") or cc.default_home() / "usage.jsonl"))
    if not args.json:
        print(usage_log.summary(args.month))
        return 0
    print(json.dumps(usage_log.report(args.month), indent=2, allow_nan=False))
    return 0


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="shotlist", description="Write music-video shot lists from song lyrics with Claude.")
    ap.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = ap.add_subparsers(dest="command", required=True)

    mk = sub.add_parser("make", help="Make shot lists for one or more songs.")
    mk.add_argument("songs", nargs="*", help="Lyrics files (.txt, .docx, .md, or timed .lrc).")
    mk.add_argument("--folder", help="Do every lyrics file in this folder (skips songs already done).")
    mk.add_argument("--out", help="Output folder (default: 'Shot Lists' here, or output_folder in config).")
    mk.add_argument("--title", help="Song title (one song only; default is the file name).")
    mk.add_argument("--artist", default=None)
    mk.add_argument("--audio", help="Audio file to read the song length from (one song only).")
    mk.add_argument("--duration", help="Song length like 4:12 if there's no audio file (one song only).")
    mk.add_argument("--bpm", type=int, help="Tempo (one song only).")
    mk.add_argument("--style", help='Visual style, e.g. "hand-painted paper theatre".')
    mk.add_argument("--notes", help="Your notes for the video.")
    mk.add_argument("--notes-file", help="A file with your notes for the video.")
    mk.add_argument("--storyboards", help="Folder of existing storyboard images; '<song title>.png/.jpg' files are attached so the new shots match the established look.")
    mk.add_argument("--pipeline-file", help="Replace the built-in pipeline description with this text file.")
    mk.add_argument("--model", help=f"Claude model (default {cc.DEFAULT_MODEL}).")
    mk.add_argument("--effort", choices=["low", "medium", "high", "xhigh", "max"], help=f"Default {cc.DEFAULT_EFFORT}.")
    mk.add_argument("--max-tokens", type=int, default=32000)
    mk.add_argument("--max-usd", type=float, help="Most this run may spend (default 5.00).")
    mk.add_argument("--monthly-cap", type=float, help="Stop once this month's logged spend would pass this (default 150.00).")
    mk.add_argument("--max-songs", type=int, help="Do at most this many songs this run.")
    mk.add_argument("--force", action="store_true", help="Redo songs already done (writes a v2, never overwrites).")
    mk.add_argument("--no-fallbacks", action="store_true", help="Don't let the API retry on a fallback model if Claude declines.")
    mk.add_argument("--dry-run", action="store_true", help="Show what would run and the most it could cost; send nothing.")
    mk.add_argument("--json", action="store_true", help="Print a machine-readable summary (files, warnings, spend) for scripts and AI agents.")
    mk.add_argument("--config", help="Config file (default ~/.claude-credit-tools/config.toml).")
    mk.add_argument("--log-file", help="Log file (default <out>/shotlist-run.log).")
    mk.add_argument("-v", "--verbose", action="store_true")
    mk.set_defaults(func=cmd_make)

    ck = sub.add_parser("check", help="Re-validate a saved shot-list JSON (read-only; never rewrites the file).")
    ck.add_argument("json_file", help="A '* - Shot List.json' written by 'make'.")
    ck.add_argument("--json", action="store_true", help="Print machine-readable JSON for scripts and AI agents.")
    ck.set_defaults(func=cmd_check)

    ex = sub.add_parser("export", help="Write the prompt spreadsheet (CSV) for a saved shot-list JSON (no API use).")
    ex.add_argument("json_file", help="A '* - Shot List.json' written by 'make'.")
    ex.add_argument("--json", action="store_true", help="Print machine-readable JSON for scripts and AI agents.")
    ex.set_defaults(func=cmd_export)

    us = sub.add_parser("usage", help="Show this month's Claude API spend from the usage log.")
    us.add_argument("--month", help="YYYY-MM (default this month).")
    us.add_argument("--json", action="store_true", help="Print machine-readable JSON for scripts and AI agents.")
    us.add_argument("--config")
    us.set_defaults(func=cmd_usage)
    return ap


def main(argv: Optional[list[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except SystemExit as exc:
        if getattr(args, "json", False) and isinstance(exc.code, str):  # keep stdout one JSON object
            print(json.dumps({"program": PROGRAM, "error": exc.code, "exit_code": 1}, indent=2))
            logging.getLogger(PROGRAM).error(exc.code)
            return 1
        raise
