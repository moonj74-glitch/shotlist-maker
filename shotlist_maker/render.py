"""Turn the shot list JSON into a Markdown file and a Word document, and check the timing."""
from __future__ import annotations

import csv
import re
from collections import Counter
from pathlib import Path
from typing import Optional

from .creditcore import fmt_time, parse_time

KIND_LABEL = {
    "still": "Still",
    "still_with_moves": "Still + move",
    "hero_motion": "Hero motion",
    "lip_sync": "Lip sync",
    "title_card": "Title card",
}


def all_shots(data: dict) -> list[dict]:
    return [s for sec in data.get("sections", []) for s in sec.get("shots", [])]


def shape_problem(data) -> Optional[str]:
    """Why this isn't a shot list, or None if it is one."""
    if not isinstance(data, dict) or not isinstance(data.get("sections"), list):
        return "no sections"
    for i, sec in enumerate(data["sections"], 1):
        if not isinstance(sec, dict) or not isinstance(sec.get("shots"), list):
            return f"section {i} has no list of shots"
        if not all(isinstance(s, dict) for s in sec["shots"]):
            return f"section {i} has something that isn't a shot"
    return None


def _shot_time(value) -> Optional[float]:
    """m:ss with seconds under 60, so 0:75 is reported instead of quietly read as 1:15."""
    m = re.fullmatch(r"\s*\d+:(\d{1,2})(?:\.\d+)?\s*", str(value or ""))
    return parse_time(value) if m and int(m.group(1)) < 60 else None


def check_timing(data: dict, duration: Optional[float]) -> list[str]:
    """Plain-language warnings about gaps, overlaps and shots past the end of the song."""
    warnings: list[str] = []
    small = Counter()

    def boundary(delta, detail):
        delta = round(delta, 9)
        if abs(delta) >= 0.5:
            warnings.append(detail)
        elif delta:
            small["gaps" if delta > 0 else "overlaps"] += 1

    prev_end: Optional[float] = None
    for i, shot in enumerate(all_shots(data)):
        start, end = _shot_time(shot.get("start")), _shot_time(shot.get("end"))
        label = f"Shot {shot.get('shot')}"
        if start is None or end is None:
            warnings.append(f"{label}: time not in m:ss form ({shot.get('start')} to {shot.get('end')}).")
            continue
        if end <= start:
            warnings.append(f"{label}: ends at or before it starts ({shot['start']} to {shot['end']}).")
        elif end - start < 1.0:
            warnings.append(f"{label}: runs only {end - start:.1f}s; too short to cut (stills are 2-6s).")
        if prev_end is None:
            if i == 0 and start > 0:
                boundary(start, f"{label}: is the first shot but starts at {shot['start']}; nothing covers the song before it.")
        else:
            if start > prev_end:
                boundary(start - prev_end, f"{label}: gap of {start - prev_end:g}s before it.")
            elif start < prev_end:
                boundary(start - prev_end, f"{label}: overlaps the shot before by {prev_end - start:g}s.")
        if shot.get("kind") == "hero_motion" and end - start > 10.5:
            warnings.append(f"{label}: hero motion shot runs {end - start:.0f}s; generators make 5-10s clips.")
        prev_end = end
    if prev_end is None and not warnings:
        warnings.append("There are no shots in this list.")
    if duration and prev_end is not None:
        last = fmt_time(prev_end, precise=True)
        if prev_end > duration:
            boundary(duration - prev_end, f"The last shot ends at {last}, {prev_end - duration:g}s after the song ends.")
        elif prev_end < duration:
            boundary(duration - prev_end, f"The last shot ends at {last}; the song runs to {fmt_time(duration, precise=True)}. "
                     f"The last {duration - prev_end:g}s have no picture.")
    if small:
        warnings.append(f"Timing differences under 0.5s: gaps: {small['gaps']}, overlaps: {small['overlaps']}.")
    return warnings


def _words(text: str) -> str:
    """Lowercase words only, so 'Don’t' and "don't," compare equal; [m:ss] stamps dropped."""
    return " ".join(re.sub(r"[\W_]+", " ", re.sub(r"\[\d+:\d{1,2}(?:[.:]\d+)?\]", " ", text or "").lower()).split())


def check_content(data: dict, lyrics: Optional[str] = None, title: Optional[str] = None) -> list[str]:
    """Warnings an editor would hit when generating: lip-sync lines that aren't the real lyric,
    hero shots missing a frame or motion, and shot numbers that skip or repeat.
    lyrics defaults to the sections' own lyrics (all a saved JSON has)."""
    warnings: list[str] = []
    sections = data.get("sections", [])
    source = _words(lyrics if lyrics is not None else "\n".join(s.get("lyrics", "") for s in sections))
    timed = []
    if lyrics:
        covered = " " + _words(" ".join(s.get("lyrics", "") for s in sections if s.get("shots"))) + " "
        for line in lyrics.splitlines():
            words = _words(line)
            if not words or re.fullmatch(r"\s*\[[^]]+\]\s*", line):
                continue
            stamp = re.match(r"\s*\[(\d+:\d{1,2}(?:\.\d+)?)\]", line)
            if stamp and (at := _shot_time(stamp.group(1))) is not None:
                timed.append((at, f" {words} "))
            before, match, after = covered.partition(f" {words} ")
            if not match:
                warnings.append(f'Lyric line missing or out of order in sections with shots: "{line.strip()}".')
            else:
                # A standalone check can supply just an excerpt. On creation we have the full song.
                if title and before.strip() and not warnings:
                    warnings.append("Section lyrics contain extra words or are out of order. Check against the song.")
                covered = " " + after
        if title and covered.strip() and not warnings:
            warnings.append("Section lyrics contain extra words after the last lyric line.")
    if title and data.get("song_title") != title and (not source or warnings):
        warnings.insert(0, f'Possible wrong song: requested "{title}", got "{data.get("song_title")}". '
                           'Check the lyrics before making pictures.')
    shots = all_shots(data)
    for shot in shots:
        label, kind = f"Shot {shot.get('shot')}", shot.get("kind")
        if kind == "lip_sync":
            line = _words(shot.get("lyric_line", ""))
            if not line:
                warnings.append(f"{label}: lip-sync shot has no lyric line.")
            elif source and f" {line} " not in f" {source} ":
                warnings.append(f"{label}: lip-sync line \"{shot['lyric_line']}\" is not word for word in the lyrics.")
            elif timed:
                start, end = _shot_time(shot.get("start")), _shot_time(shot.get("end"))
                matches = [i for i, (_, words) in enumerate(timed) if f" {line} " in words]
                if matches and start is not None and end is not None and not any(
                    timed[i][0] < end and (i + 1 == len(timed) or timed[i + 1][0] > start) for i in matches
                ):
                    warnings.append(f"{label}: lip-sync line is sung at a different time in the timed lyrics.")
        if kind in ("still", "still_with_moves", "title_card") and not (shot.get("image_prompt") or "").strip():
            warnings.append(f"{label}: has no image prompt, so no picture can be made for it.")
        if kind == "hero_motion":
            missing = [n for k, n in (("image_prompt", "start frame"), ("end_frame_prompt", "end frame"),
                                      ("motion_prompt", "motion")) if not (shot.get(k) or "").strip()]
            if missing:
                warnings.append(f"{label}: hero motion shot has no {' or '.join(missing)} prompt.")
    numbers = [s.get("shot") for s in shots]
    if numbers != list(range(1, len(numbers) + 1)):
        warnings.append("Shot numbers skip, repeat or restart; they should run 1, 2, 3... through the song.")
    return warnings


def counts(data: dict) -> Counter:
    return Counter(s.get("kind", "still") for s in all_shots(data))


def _count_line(data: dict) -> str:
    c = counts(data)
    total = sum(c.values())
    bits = [f"{c[k]} {KIND_LABEL[k].lower()}" for k in KIND_LABEL if c.get(k)]
    return f"{total} shots: " + ", ".join(bits) if bits else "0 shots"


def to_markdown(data: dict, meta: dict, warnings: list[str]) -> str:
    out = [f"# {data.get('song_title') or meta['title']} - Music Video Shot List", ""]
    out.append(f"*Draft made {meta['made']} with {meta['model']}. Song length: {meta['duration_text']}. {_count_line(data)}.*")
    out += ["", "## Concept", "", data.get("concept", ""), "", "## Visual style", "", data.get("visual_style", "")]
    if data.get("palette"):
        out += ["", "Palette: " + ", ".join(data["palette"])]
    out += ["", f"Timing: {data.get('timing_basis', '')}"]
    if data.get("characters"):
        out += ["", "## Characters", ""]
        out += [f"- **{c['name']}:** {c['description']} Keep the same: {c['consistency_notes']}" for c in data["characters"]]
    if data.get("locations"):
        out += ["", "## Locations", ""]
        out += [f"- **{loc['name']}:** {loc['description']}" for loc in data["locations"]]
    for sec in data.get("sections", []):
        out += ["", f"## {sec['section']} ({sec['start']}-{sec['end']})", ""]
        if sec.get("lyrics"):
            out += ["> " + line for line in sec["lyrics"].splitlines() if line.strip()] + [""]
        for s in sec.get("shots", []):
            out.append(f"### Shot {s['shot']} - {s['start']}-{s['end']} - {KIND_LABEL.get(s['kind'], s['kind'])} - {s['framing']}")
            out.append("")
            out.append(s["description"])
            if s.get("lyric_line"):
                out.append(f"\nLyric sung: \"{s['lyric_line']}\"")
            if s.get("image_prompt"):
                label = "Start frame prompt" if s["kind"] == "hero_motion" else "Image prompt"
                out.append(f"\n{label}:\n```\n{s['image_prompt']}\n```")
            if s.get("end_frame_prompt"):
                out.append(f"\nEnd frame prompt:\n```\n{s['end_frame_prompt']}\n```")
            if s.get("motion_prompt"):
                out.append(f"\nMotion: {s['motion_prompt']}")
            if s.get("notes"):
                out.append(f"\nNotes: {s['notes']}")
            out.append("")
    if data.get("production_notes"):
        out += ["## Production notes", ""] + [f"- {n}" for n in data["production_notes"]] + [""]
    if data.get("risk_flags"):
        out += ["## Check before generating", ""] + [f"- {n}" for n in data["risk_flags"]] + [""]
    if warnings:
        out += ["## Timing warnings", ""] + [f"- {w}" for w in warnings] + [""]
    return "\n".join(out).rstrip() + "\n"


PROMPT_COLUMNS = [
    "shot", "start", "end", "seconds", "kind", "section", "lyric_line", "image_prompt", "end_frame_prompt",
    "motion_prompt", "save_image_as", "save_clip_as", "save_end_frame_as",
]


def _csv_safe(value) -> str:
    """A cell starting with = + - @ (or tab/CR) runs as a formula in Excel; an apostrophe keeps it plain text."""
    text = "" if value is None else str(value)
    return "'" + text if text.startswith(("=", "+", "-", "@", "\t", "\r")) else text


def to_prompt_csv(data: dict, path: Path) -> None:
    """One row per shot with its prompts and the file names the animator's rough-cut matches
    ("S007.png", "S007 clip.mp4"). End frames go in an "End Frames" subfolder, because a second
    S007 image beside the start frame would be read as part of the same shot."""
    with open(path, "x", newline="", encoding="utf-8-sig") as fh:
        w = csv.DictWriter(fh, fieldnames=PROMPT_COLUMNS)
        w.writeheader()
        seen = Counter()
        for sec in data.get("sections", []):
            for s in sec.get("shots", []):
                start, end = parse_time(s.get("start")), parse_time(s.get("end"))
                tag = f"S{int(s['shot']):03d}" if str(s.get("shot", "")).isdigit() else f"S{s.get('shot')}"
                seen[tag] += 1
                if seen[tag] > 1:
                    tag += f"-duplicate-{seen[tag]}"
                kind = s.get("kind", "")
                row = {
                    "shot": s.get("shot"), "start": s.get("start"), "end": s.get("end"),
                    "seconds": f"{end - start:.1f}" if start is not None and end is not None else "",
                    "kind": kind, "section": sec.get("section", ""), "lyric_line": s.get("lyric_line", ""),
                    "image_prompt": s.get("image_prompt", ""), "end_frame_prompt": s.get("end_frame_prompt", ""),
                    "motion_prompt": s.get("motion_prompt", ""),
                    "save_image_as": f"{tag}.png",
                    "save_clip_as": f"{tag} clip.mp4" if kind in ("hero_motion", "lip_sync") else "",
                    "save_end_frame_as": f"End Frames\\{tag} end.png" if kind == "hero_motion" else "",
                }
                w.writerow({k: _csv_safe(v) for k, v in row.items()})


def _repeat_header(row) -> None:
    """Repeat the table's header row at the top of each page in Word."""
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn

    el = OxmlElement("w:tblHeader")
    el.set(qn("w:val"), "true")
    row._tr.get_or_add_trPr().append(el)


def _printable(value):
    """Word files can't hold control characters; drop them rather than lose the whole document."""
    if isinstance(value, str):
        return re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]", "", value)
    if isinstance(value, list):
        return [_printable(v) for v in value]
    if isinstance(value, dict):
        return {k: _printable(v) for k, v in value.items()}
    return value


def to_docx(data: dict, meta: dict, warnings: list[str], path: Path) -> None:
    import docx
    from docx.enum.section import WD_ORIENT
    from docx.shared import Inches, Pt

    data, warnings = _printable(data), _printable(warnings)

    doc = docx.Document()
    sec = doc.sections[0]
    sec.orientation = WD_ORIENT.LANDSCAPE
    sec.page_width, sec.page_height = sec.page_height, sec.page_width
    for side in ("left_margin", "right_margin", "top_margin", "bottom_margin"):
        setattr(sec, side, Inches(0.6))
    style = doc.styles["Normal"]
    style.font.name = "Calibri"
    style.font.size = Pt(10)

    doc.add_heading(f"{data.get('song_title') or meta['title']} - Music Video Shot List", 0)
    p = doc.add_paragraph()
    p.add_run(f"Draft made {meta['made']} with {meta['model']}. Song length: {meta['duration_text']}. {_count_line(data)}.").italic = True

    doc.add_heading("Concept", 1)
    doc.add_paragraph(data.get("concept", ""))
    doc.add_heading("Visual style", 1)
    doc.add_paragraph(data.get("visual_style", ""))
    if data.get("palette"):
        doc.add_paragraph("Palette: " + ", ".join(data["palette"]))
    doc.add_paragraph(f"Timing: {data.get('timing_basis', '')}")

    if data.get("characters"):
        doc.add_heading("Characters", 1)
        for c in data["characters"]:
            para = doc.add_paragraph(style="List Bullet")
            para.add_run(c["name"] + ": ").bold = True
            para.add_run(f"{c['description']} Keep the same: {c['consistency_notes']}")
    if data.get("locations"):
        doc.add_heading("Locations", 1)
        for loc in data["locations"]:
            para = doc.add_paragraph(style="List Bullet")
            para.add_run(loc["name"] + ": ").bold = True
            para.add_run(loc["description"])

    widths = [Inches(0.5), Inches(0.9), Inches(1.0), Inches(3.2), Inches(4.2)]
    for section in data.get("sections", []):
        doc.add_heading(f"{section['section']} ({section['start']}-{section['end']})", 1)
        if section.get("lyrics"):
            lp = doc.add_paragraph()
            lp.add_run(section["lyrics"]).italic = True
        table = doc.add_table(rows=1, cols=5)
        table.style = "Table Grid"
        _repeat_header(table.rows[0])
        for cell, head in zip(table.rows[0].cells, ["Shot", "Time", "Kind", "What we see", "Prompts"]):
            cell.text = ""
            cell.paragraphs[0].add_run(head).bold = True
        for s in section.get("shots", []):
            row = table.add_row().cells
            row[0].text = str(s["shot"])
            row[1].text = f"{s['start']}-{s['end']}"
            row[2].text = KIND_LABEL.get(s["kind"], s["kind"])
            what = f"{s['framing']}. {s['description']}"
            if s.get("lyric_line"):
                what += f'\nSung: "{s["lyric_line"]}"'
            if s.get("notes"):
                what += f"\nNotes: {s['notes']}"
            row[3].text = what
            prompts = []
            if s.get("image_prompt"):
                prompts.append(("Start frame: " if s["kind"] == "hero_motion" else "Image: ") + s["image_prompt"])
            if s.get("end_frame_prompt"):
                prompts.append("End frame: " + s["end_frame_prompt"])
            if s.get("motion_prompt"):
                prompts.append("Motion: " + s["motion_prompt"])
            row[4].text = "\n\n".join(prompts)
        for r in table.rows:
            for cell, w in zip(r.cells, widths):
                cell.width = w

    for heading, items in (
        ("Production notes", data.get("production_notes")),
        ("Check before generating", data.get("risk_flags")),
        ("Timing warnings", warnings),
    ):
        if items:
            doc.add_heading(heading, 1)
            for item in items:
                doc.add_paragraph(item, style="List Bullet")
    with path.open("xb") as fh:
        doc.save(fh)
