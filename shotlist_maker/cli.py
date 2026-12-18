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
import re
from pathlib import Path
from typing import Optional

from . import __version__
from . import creditcore as cc
from .pipeline import DEFAULT_PIPELINE, SCHEMA, SYSTEM_PROMPT, build_user_prompt
from .render import all_shots, check_content, check_timing, counts, to_docx, to_markdown, to_prompt_csv

PROGRAM = "shotlist-maker"
log = logging.getLogger(PROGRAM)

_LRC = re.compile(r"\[(\d+):(\d{1,2})(?:[.:]\d+)?\]")


def lrc_to_lyrics(text: str) -> tuple[str, bool]:
    """Keep timed-lyric stamps as [m:ss]; drop LRC tag lines like [ar:...]."""
    lines, timed = [], False
    for line in text.splitlines():
        if re.fullmatch(r"\s*\[[a-zA-Z]+:.*\]\s*", line):
            continue
        new = _LRC.sub(lambda m: f"[{int(m.group(1))}:{int(m.group(2)):02d}] ", line)
        timed = timed or new != line
        lines.append(new.strip())
    return "\n".join(lines).strip(), timed


def find_sidecar(lyrics_path: Path, exts: set[str]) -> Optional[Path]:
    for p in sorted(lyrics_path.parent.glob(lyrics_path.stem + ".*")):
        if p.suffix.lower() in exts and p != lyrics_path:
            return p
    return None


_IMAGE_EXTS = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp"}


def find_storyboard_images(folder, title: str) -> list:
    """Storyboard stills named '<song title>.<ext>' in the folder, as paths."""
    d = Path(folder)
    if not d.is_dir():
        log.warning("Storyboard folder not found: %s", d)
        return []
    want = re.sub(r"[\s_]+", " ", title).strip().lower()
    return [p for p in sorted(d.iterdir())
            if _IMAGE_EXTS.get(p.suffix.lower())
            and re.sub(r"[\s_]+", " ", p.stem).strip().lower() == want]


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
            if p.suffix.lower() in cc.LYRIC_EXTS and not p.name.lower().endswith(".notes.txt") and not p.name.startswith("~$"):
                paths.append(p)
    missing = [str(p) for p in paths if not p.exists()]
    if missing:
        raise SystemExit("Lyrics file not found: " + ", ".join(missing))
    if not paths:
        raise SystemExit("Give one or more lyrics files, or --folder with .txt/.docx/.md/.lrc lyric files in it.")
    return paths


def already_done(out_dir: Path, title: str) -> bool:
    folder = out_dir / cc.safe_name(title)
    return folder.is_dir() and any(folder.glob(f"{cc.safe_name(title)} - Shot List*.json"))


def write_outputs(data: dict, song: dict, out_dir: Path, model: str) -> tuple[list[Path], list[str]]:
    folder = out_dir / cc.safe_name(song["title"])
    folder.mkdir(parents=True, exist_ok=True)
    stem = f"{cc.safe_name(song['title'])} - Shot List"
    json_path = cc.next_version_path(folder, stem, ".json")
    base = json_path.with_suffix("")
    meta = {
        "title": song["title"],
        "made": _dt.date.today().isoformat(),
        "model": model,
        "duration_text": song["duration"] or "estimated (no audio given)",
    }
    warnings = check_timing(data, song.get("duration_seconds")) + check_content(data, song.get("lyrics"))
    json_path.write_text(json.dumps({"meta": meta, "warnings": warnings, "shot_list": data}, indent=2, ensure_ascii=False), encoding="utf-8")
    md_path = base.with_name(base.name + ".md")
    md_path.write_text(to_markdown(data, meta, warnings), encoding="utf-8")
    docx_path = base.with_name(base.name + ".docx")
    to_docx(data, meta, warnings, docx_path)
    csv_path = base.with_name(base.name + " - Prompts.csv")
    to_prompt_csv(data, csv_path)
    return [docx_path, md_path, json_path, csv_path], warnings


def cmd_make(args: argparse.Namespace) -> int:
    cfg = cc.load_config(args.config, "shotlist")
    model = args.model or cfg.get("model", cc.DEFAULT_MODEL)
    effort = args.effort or cfg.get("effort", cc.DEFAULT_EFFORT)
    per_run = float(args.max_usd if args.max_usd is not None else cfg.get("per_run_cap_usd", 5.0))
    monthly = float(args.monthly_cap if args.monthly_cap is not None else cfg.get("monthly_cap_usd", 150.0))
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
        pipeline_text = cc.read_text_any(Path(pipeline_file))
    system = SYSTEM_PROMPT.format(pipeline=pipeline_text)

    report: dict = {"program": PROGRAM, "dry_run": bool(args.dry_run), "model": model, "songs": []}

    def finish(rc: int) -> int:
        if args.json:
            report["exit_code"] = rc
            print(json.dumps(report, indent=2, ensure_ascii=False))
        return rc

    paths = collect_inputs(args)
    single = len(paths) == 1 and not args.folder
    songs = [load_song(p, args, single) for p in paths]
    todo = [s for s in songs if args.force or not already_done(out_dir, s["title"])]
    skipped = len(songs) - len(todo)
    if args.max_songs:
        todo = todo[: args.max_songs]
    report["already_done"] = skipped
    log.info("shotlist-maker %s: %d song(s) to do, %d already done, model %s, effort %s", __version__, len(todo), skipped, model, effort)

    storyboards = Path(args.storyboards) if args.storyboards else None

    if args.dry_run:
        budget = cc.Budget(per_run, monthly, usage_log)
        total = 0.0
        for s in todo:
            n_imgs = len(find_storyboard_images(storyboards, s["title"])) if storyboards else 0
            est = cc.worst_case_cost(model, system + build_user_prompt(s) + json.dumps(SCHEMA), args.max_tokens)
            if n_imgs:
                est += 1500 * n_imgs * cc.price_for(model)[0] / 1_000_000
            total += est
            report["songs"].append({"title": s["title"], "status": "planned", "max_usd": round(est, 4)})
            log.info("[dry run] %s: up to $%.2f (length %s%s)", s["title"], est, s["duration"] or "estimate",
                     f", {n_imgs} storyboard image(s)" if n_imgs else "")
        log.info("[dry run] Up to $%.2f for %d song(s). Month so far: $%.2f of $%.2f cap. Per-run cap $%.2f. Nothing was sent.",
                 total, len(todo), budget.month_spent(), monthly, per_run)
        report.update(max_usd_total=round(total, 4), month_usd=round(budget.month_spent(), 6), monthly_cap_usd=monthly)
        return finish(0)

    if not todo:
        log.info("Nothing new to do.")
        return finish(0)

    budget = cc.Budget(per_run, monthly, usage_log)
    settings = cc.CallSettings(model=model, effort=effort, fallbacks=not args.no_fallbacks)
    try:
        client = cc.make_client()
    except cc.MissingKeyError as e:
        log.error(str(e))
        report["error"] = str(e)
        return finish(2)
    failures = 0
    with cc.RunLock(out_dir):
        for s in todo:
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
                    images=imgs or None,
                )
            except cc.BudgetExceeded as exc:
                log.warning("%s", exc)
                report["songs"].append({"title": s["title"], "status": "held", "error": str(exc)})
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
                    return finish(2)
                log.error("%s failed: %s", s["title"], exc)
                failures += 1
                continue
            paths_written, warnings = write_outputs(data, s, out_dir, model)
            for p in paths_written:
                log.info("Wrote %s", p)
            report["songs"].append({"title": s["title"], "status": "written",
                                    "files": [str(p) for p in paths_written], "warnings": warnings})
    report.update(spent_usd=round(budget.spent_this_run, 6), month_usd=round(budget.month_spent(), 6), monthly_cap_usd=monthly)
    log.info("Done. This run spent $%.2f; this month $%.2f of the $%.2f cap.", budget.spent_this_run, budget.month_spent(), monthly)
    return finish(1 if failures else 0)


def _fatal(exc: Exception) -> bool:
    try:
        import anthropic
    except ImportError:  # pragma: no cover
        return True
    return isinstance(exc, (anthropic.AuthenticationError, anthropic.PermissionDeniedError, anthropic.APIConnectionError))


def cmd_check(args: argparse.Namespace) -> int:
    """Re-validate a saved shot-list JSON. Read-only: the file is never rewritten, so saved sections/shots are preserved."""
    path = Path(args.json_file)
    if not path.exists():
        raise SystemExit(f"Shot list JSON not found: {path}")
    payload = json.loads(path.read_text(encoding="utf-8"))
    data = payload.get("shot_list", payload)
    meta = payload.get("meta", {})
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
        else:
            print("No timing warnings.")
    return 0


def cmd_export(args: argparse.Namespace) -> int:
    """Write the prompt spreadsheet for a saved shot list (e.g. one made before it existed). No API use;
    never overwrites (a second export gets ' v2')."""
    path = Path(args.json_file)
    if not path.exists():
        raise SystemExit(f"Shot list JSON not found: {path}")
    payload = json.loads(path.read_text(encoding="utf-8"))
    data = payload.get("shot_list", payload)
    if not isinstance(data, dict) or not isinstance(data.get("sections"), list):
        raise SystemExit(f"Not a shot list JSON (no sections): {path}")
    out = cc.next_version_path(path.parent, path.stem + " - Prompts", ".csv")
    to_prompt_csv(data, out)
    if args.json:
        print(json.dumps({"file": str(out), "shots": len(all_shots(data))}, indent=2))
    else:
        print(f"Wrote {out}")
    return 0


def cmd_usage(args: argparse.Namespace) -> int:
    cfg = cc.load_config(args.config, "shotlist")
    usage_log = cc.UsageLog(Path(cfg.get("usage_log") or cc.default_home() / "usage.jsonl"))
    if not args.json:
        print(usage_log.summary(args.month))
        return 0
    month = args.month or _dt.date.today().strftime("%Y-%m")
    rows = [r for r in usage_log.records() if str(r.get("time", "")).startswith(month)]
    by_prog: dict[str, list[dict]] = {}
    for r in rows:
        by_prog.setdefault(r.get("program", "?"), []).append(r)
    payload = {
        "month": month,
        "calls": len(rows),
        "total_usd": round(sum(r.get("cost_usd", 0.0) for r in rows), 6),
        "by_program": {
            prog: {
                "calls": len(rs),
                "usd": round(sum(x.get("cost_usd", 0.0) for x in rs), 6),
                "input_tokens": sum(int(x.get("input_tokens", 0) or 0) for x in rs),
                "output_tokens": sum(int(x.get("output_tokens", 0) or 0) for x in rs),
            }
            for prog, rs in sorted(by_prog.items())
        },
    }
    print(json.dumps(payload, indent=2))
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
    return args.func(args)
