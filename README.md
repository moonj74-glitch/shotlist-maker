# Shot List Maker

Writes a timed, scene-by-scene music-video shot list from a song's lyrics, using the Claude API
(your monthly API credits). Each shot list fits the illustrated-cut pipeline: still images with
ready-to-paste image prompts, a few start/end-frame **hero motion** shots (Kling or Dreamina), and
**lip sync** shots (Dreamina AI Avatar) with the exact lyric line.

It runs from the command line with no windows, so Windows Task Scheduler can run it in the
background. It never opens a browser and never touches your desktop.

## What you get, per song

In `<output folder>\<Song Title>\`:

- `<Song Title> - Shot List.docx` (landscape Word table: shot, time, kind, what we see, prompts)
- `<Song Title> - Shot List.md` (same thing as plain text)
- `<Song Title> - Shot List.json` (raw data, for GPT or other tools)
- `<Song Title> - Shot List - Prompts.csv` (one row per shot: times, lyric line, image / end-frame /
  motion prompts, and the file name to save each result under, for copying prompts into Dreamina or Kling)

Nothing is overwritten, including a Word file you've edited after its `.json` was moved or deleted. Running a
song again with `--force` writes `... Shot List v2.docx`.

The shot list also flags timing gaps and overlaps, hero shots longer than 10 seconds, and anything an
image or video model is likely to refuse (main-subject toy minifigures, military content). The program
itself also checks that every lip-sync line is word for word in the lyrics, that hero shots have start,
end and motion prompts, and that shots are numbered 1, 2, 3... through the song.

## One-time setup on Windows

1. Install Python 3.11 or newer from python.org (tick "Add python.exe to PATH").
2. Get the code and install it (in a terminal, in the folder you keep programs in):

   ```
   git clone https://github.com/moonj74-glitch/shotlist-maker.git
   cd shotlist-maker
   py -m pip install .
   ```

3. Give it your API key once, in your own terminal (don't paste the key into any chat):

   ```
   setx BACKGROUND_ANTHROPIC_API_KEY "sk-ant-...your key..."
   ```

   Use this exact name, `BACKGROUND_ANTHROPIC_API_KEY`. Don't set `ANTHROPIC_API_KEY` system-wide:
   Claude Code on the same PC would then bill your API credits instead of your Claude plan.

   Close and reopen the terminal afterwards.

4. Optional: copy `config.example.toml` to `C:\Users\jason\.claude-credit-tools\config.toml` and set
   your folders and caps. The sync pitch kit reads the same file.

## Running it

Try a dry run first. It shows what would run and the most it could cost, and sends nothing:

```
shotlist make --folder "C:\Users\jason\Dropbox\AAA - Music Videos\Songs to Storyboard" --dry-run
```

Do every song in a folder (songs already done are skipped):

```
shotlist make --folder "C:\Users\jason\Dropbox\AAA - Music Videos\Songs to Storyboard" --out "C:\Users\jason\Dropbox\AAA - Music Videos\CLAUDE WORK\Shot Lists"
```

In the folder, each song is a lyrics file (`.txt`, `.docx`, `.md`, or a timed `.lrc`). Put the audio
next to it with the same name (`Song.mp3`, `.wav`, `.m4a`, `.flac`) and the exact length is read from
it. If the same song is there twice (`Song.txt` and `Song.lrc`), only the first is used, so it isn't paid for
twice. Put notes in `Song.notes.txt` (style, story idea, characters, what to avoid).

One song with options:

```
shotlist make "Death Comes Knocking.txt" --audio "Death Comes Knocking.mp3" --style "paper theatre" --notes "Death is a polite old neighbor, not scary"
```

See this month's API spend (both programs):

```
shotlist usage
```

Re-check a saved shot list without spending anything (the file is never rewritten):

```
shotlist check "Death Comes Knocking - Shot List.json"
```

Write the prompt spreadsheet for a shot list made before this existed (no API use):

```
shotlist export "Death Comes Knocking - Shot List.json"
```

### From shot list to rough cut

Save each generated image under the name in the `save_image_as` column (`S007.png`) and each clip under
`save_clip_as` (`S007 clip.mp4`), all in one folder. Put hero-shot end frames in its `End Frames`
subfolder, not beside the start frame. The animator's rough cut then matches them by shot number:

```
node music-video.js rough-cut --shotlist "Song - Shot List.json" --media "that folder" --audio "Song.wav" --output "Rough Cut 1.mp4"
```

For scripts and AI agents (Vibe, GPT): add `--json` to `make`, `check`, `export` or `usage`. Standard output is
then one JSON object, also when the command is refused (for `make`: each song's status, files written, warnings
and the spend). A song's status is `planned`, `written`, `partly_written`, `failed`, `held` (a spending cap),
`not_started` or `skipped`; `partly_written` means the `.json` is safe but another file couldn't be made. The log
goes to standard error.

All options: `shotlist make --help`.

## Spending limits

- `--max-usd` (default $5.00): the most one run may spend.
- `--monthly-cap` (default $150.00): stops when this month's spend in the shared usage log would pass it.
  The log counts both this program and the sync pitch kit.
- Before every call it works out the most that call could cost and sets that much aside, or skips the call if a
  cap would be passed. The most is on the high side on purpose (about $1.60 for a song that usually costs well
  under $1): it counts the longest possible answer, twice if a fallback model may answer.
- Afterwards it logs the real tokens and cost to `C:\Users\jason\.claude-credit-tools\usage.jsonl`, counting a
  declined first try as well as the answer.
- An answer that was paid for but could not be saved is kept next to that log and used on the next run for free. A song
  that brings no usable answer (an answer without a single shot is one) is paid for three times at most; after that, change the song or `--max-tokens`, or use `--force`.
- Both programs check and set money aside through the same file, so running them together can't pass the monthly
  cap. Update both together: an older copy of either one doesn't see what the other has set aside.
- If a call breaks off and its cost never comes back, the most it could have cost stays counted for the month
  (`shotlist usage` shows it). The real figure is in the Claude Console.
- `usage --json` gives `null` for an amount that can't be known and lists the reasons under `problems`. A report made
  while another program is finishing a call can count that call twice for a moment. The check before a call can't.
- If a line in the usage log can't be read, priced or dated, no paid call is made and the message names the line. A
  damaged line could be a call nobody has counted. Check the real spend in the Claude Console, keep a copy of the
  file, then correct that line. The programs never change or clear the log themselves. Reports still work.
- A model with no listed price is refused. To use a newer one, add its published prices to `config.toml`.
- Default model is Claude Opus 5.5 (`claude-opus-5-5`) at effort `high`. A typical song costs well
  under a dollar. Raise `--effort xhigh` for richer lists; it uses more credits.
- If Claude declines a song, the API retries it on Claude Opus 5 (`--no-fallbacks` turns that off). A song that is still declined is logged and skipped.

## Running it in the background (Task Scheduler)

`pythonw` runs Python with no window at all. Find it with `where pythonw`, then create a weekly task
(one line, in a normal terminal):

```
schtasks /Create /TN "Shot List Maker" /SC WEEKLY /D SUN /ST 02:00 /TR "\"C:\Path\To\pythonw.exe\" -m shotlist_maker make --folder \"C:\Users\jason\Dropbox\AAA - Music Videos\Songs to Storyboard\" --out \"C:\Users\jason\Dropbox\AAA - Music Videos\CLAUDE WORK\Shot Lists\""
```

Or in Task Scheduler: Create Task, Actions, New: Program = the `pythonw.exe` path, Arguments =
`-m shotlist_maker make --folder "..." --out "..."`. Under General you can choose "Run whether user is
logged on or not". Each run writes `shotlist-run.log` in the output folder. Two runs can't work the same
folder at once.

## Changing the pipeline

The pipeline rules Claude follows are in `shotlist_maker/pipeline.py` (`DEFAULT_PIPELINE`). To change
them without editing code, write your own text file and pass `--pipeline-file`, or set `pipeline_file`
in the config.

## Tests

```
py -m pip install .[test]
py -m pytest
```

The tests use a fake Claude client, so they spend nothing and run anywhere.
