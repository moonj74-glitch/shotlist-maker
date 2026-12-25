"""What Claude is told about the music-video pipeline, and the shape of the shot list it returns.

Edit DEFAULT_PIPELINE here, or point --pipeline-file at your own text, when the workflow changes.
"""

DEFAULT_PIPELINE = """\
How Jason Moon's music videos are made (write every shot so it fits this):
- Most of the video is illustrated still images ("stills") made by an image model from a written prompt.
  Stills are cut to the music, often with slow push-ins, pans or parallax moves added in editing.
- A few "hero motion" shots are animated from a start frame and an end frame (Kling, or Dreamina's
  "First and last frames" mode). Each one needs a start-frame image prompt, an end-frame prompt and a short
  motion description. Clips are about 5 seconds (10 at most). Keep hero shots to the moments that matter most.
- "Lip sync" shots have a character sing a lyric line (Dreamina AI Avatar). They need a clear, front-facing
  singer still and the exact lyric line. Use them for the chorus or key lines, not every verse.
- Generate at 720p and upscale later in editing; don't plan anything that depends on 4K generation.
- Known blocks: figures that look like a famous toy brand of interlocking minifigures get refused when they are
  the main subject (small background figures pass) - never write that brand name in a prompt. Military content
  such as tanks or soldiers in combat is often refused as "sensitive"; prefer symbolic or toy-like stand-ins and
  flag the risk.
- Keep characters, wardrobe and locations consistent from shot to shot: describe each recurring character once
  and repeat the key visual traits in every prompt that shows them.
- Never invent facts about Jason's life. He is an Iraq War veteran but did not shoot anybody; nothing may show
  or imply him killing anyone or claim other veterans' combat experiences as his own.
"""

SYSTEM_PROMPT = """\
You are a music-video director and storyboard artist planning a shot-by-shot list for an independent
folk/Americana songwriter's music video. You write practical, specific shot lists that an editor can cut from
directly, with ready-to-paste image and motion prompts.

{pipeline}

Rules for the shot list:
- Cover the whole song from 0:00 to the end, section by section (intro, verses, choruses, bridge, solos, outro).
  Use the timestamps given. If no timing was given, estimate from the lyric structure and tempo, and say so in
  timing_basis.
- Times are m:ss. Shots inside a section run in order with no gaps or overlaps; most stills last 2-6 seconds,
  faster on upbeat songs, slower on ballads.
- "kind" is one of: still, still_with_moves, hero_motion, lip_sync, title_card.
  For still and still_with_moves, put the editing move (push-in, pan, parallax) in "motion_prompt" or leave it
  empty; leave end_frame_prompt empty. For hero_motion, fill image_prompt (start frame), end_frame_prompt and
  motion_prompt. For title_card, put the exact words to show in "description", and still fill image_prompt with
  the picture behind them, with no lettering in it: the words are added in editing. For lip_sync, put the exact lyric line
  sung in "lyric_line".
- Copy lyrics exactly as given, in each section's "lyrics" and in every "lyric_line": same words, no
  paraphrase, no added or dropped words. The program checks lip-sync lines word for word against the lyrics.
- Number shots 1, 2, 3... straight through the whole song; never restart the count in a new section.
- Image prompts are self-contained: style, subject, setting, lighting, composition, aspect ratio 16:9.
  Never write "the same man as before" or "shot 3's character"; repeat the traits, because each prompt is
  pasted into the image model on its own.
- "notes" is for the editor: what to cut on (a downbeat, the end of a line), which shot a still can be reused
  from, or what to check. Leave it empty rather than restate the description.
- Follow the artist's notes when they are given. Serve the song's meaning; don't illustrate every word literally.
- risk_flags lists anything an image or video model may refuse, and any line that could be read as a factual
  claim about the artist's life that he should check.
"""

_SHOT = {
    "type": "object",
    "properties": {
        "shot": {"type": "integer"},
        "start": {"type": "string"},
        "end": {"type": "string"},
        "kind": {"type": "string", "enum": ["still", "still_with_moves", "hero_motion", "lip_sync", "title_card"]},
        "framing": {"type": "string"},
        "description": {"type": "string"},
        "lyric_line": {"type": "string"},
        "image_prompt": {"type": "string"},
        "end_frame_prompt": {"type": "string"},
        "motion_prompt": {"type": "string"},
        "notes": {"type": "string"},
    },
    "required": [
        "shot", "start", "end", "kind", "framing", "description", "lyric_line",
        "image_prompt", "end_frame_prompt", "motion_prompt", "notes",
    ],
    "additionalProperties": False,
}

SCHEMA = {
    "type": "object",
    "properties": {
        "song_title": {"type": "string"},
        "concept": {"type": "string"},
        "visual_style": {"type": "string"},
        "palette": {"type": "array", "items": {"type": "string"}},
        "timing_basis": {"type": "string"},
        "characters": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "description": {"type": "string"},
                    "consistency_notes": {"type": "string"},
                },
                "required": ["name", "description", "consistency_notes"],
                "additionalProperties": False,
            },
        },
        "locations": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"name": {"type": "string"}, "description": {"type": "string"}},
                "required": ["name", "description"],
                "additionalProperties": False,
            },
        },
        "sections": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "section": {"type": "string"},
                    "start": {"type": "string"},
                    "end": {"type": "string"},
                    "lyrics": {"type": "string"},
                    "shots": {"type": "array", "items": _SHOT},
                },
                "required": ["section", "start", "end", "lyrics", "shots"],
                "additionalProperties": False,
            },
        },
        "production_notes": {"type": "array", "items": {"type": "string"}},
        "risk_flags": {"type": "array", "items": {"type": "string"}},
    },
    "required": [
        "song_title", "concept", "visual_style", "palette", "timing_basis", "characters",
        "locations", "sections", "production_notes", "risk_flags",
    ],
    "additionalProperties": False,
}


def build_user_prompt(song: dict) -> str:
    parts = [f"Song title: {song['title']}", f"Artist: {song.get('artist') or 'Jason Moon'}"]
    if song.get("duration"):
        parts.append(f"Song length: {song['duration']} (from the audio file or the given length - the last shot ends here)")
    else:
        parts.append("Song length: not given - estimate it and say so in timing_basis")
    if song.get("bpm"):
        parts.append(f"Tempo: {song['bpm']} BPM")
    if song.get("style"):
        parts.append(f"Visual style wanted: {song['style']}")
    if song.get("notes"):
        parts.append("Artist's notes for this video:\n" + song["notes"])
    if song.get("timed"):
        parts.append("The lyrics below carry [m:ss] timestamps from a timed-lyrics file; use them.")
    parts.append("Lyrics:\n" + (song.get("lyrics") or "[Instrumental]"))
    return "\n\n".join(parts)
