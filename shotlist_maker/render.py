"""Turn the shot list JSON into a Markdown file and a Word document, and check the timing."""
from __future__ import annotations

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


def check_timing(data: dict, duration: Optional[float]) -> list[str]:
    """Plain-language warnings about gaps, overlaps and shots past the end of the song."""
    warnings: list[str] = []
    prev_end: Optional[float] = None
    for shot in all_shots(data):
        start, end = parse_time(shot.get("start")), parse_time(shot.get("end"))
        label = f"Shot {shot.get('shot')}"
        if start is None or end is None:
            warnings.append(f"{label}: time not in m:ss form ({shot.get('start')} to {shot.get('end')}).")
            continue
        if end <= start:
            warnings.append(f"{label}: ends at or before it starts ({shot['start']} to {shot['end']}).")
        elif end - start < 1.0:
            warnings.append(f"{label}: runs only {end - start:.1f}s; too short to cut (stills are 2-6s).")
        if prev_end is not None:
            if start > prev_end + 0.5:
                warnings.append(f"{label}: gap of {start - prev_end:.0f}s before it.")
            elif start < prev_end - 0.5:
                warnings.append(f"{label}: overlaps the shot before by {prev_end - start:.0f}s.")
        if shot.get("kind") == "hero_motion" and end - start > 10.5:
            warnings.append(f"{label}: hero motion shot runs {end - start:.0f}s; generators make 5-10s clips.")
        prev_end = end
    if duration and prev_end is not None:
        if prev_end > duration + 1:
            warnings.append(f"The last shot ends at {fmt_time(prev_end)}, after the song ends ({fmt_time(duration)}).")
        elif prev_end < duration - 3:
            warnings.append(f"The last shot ends at {fmt_time(prev_end)}; the song runs to {fmt_time(duration)}.")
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


def to_docx(data: dict, meta: dict, warnings: list[str], path: Path) -> None:
    import docx
    from docx.enum.section import WD_ORIENT
    from docx.shared import Inches, Pt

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
    doc.save(str(path))
