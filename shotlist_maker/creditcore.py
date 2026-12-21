"""Shared plumbing for Jason's background Claude API tools.

Everything that touches money lives here: price table, cost estimates,
the usage log, per-run and monthly spend caps, the run lock, and the one
function that calls the Claude API. Both programs (shot list maker and
sync pitch kit) carry an identical copy of this file so each repository
stands on its own.
"""
from __future__ import annotations

import codecs
import datetime as _dt
import json
import logging
import math
import os
import re
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

try:  # Python 3.11+
    import tomllib
except ModuleNotFoundError:  # pragma: no cover
    tomllib = None  # type: ignore

log = logging.getLogger("creditcore")

DEFAULT_MODEL = "claude-opus-5-5"
DEFAULT_EFFORT = "high"
FALLBACK_BETA = "server-side-fallback-2026-07-01"

# USD per million tokens: (input, output, cache write, cache read)
PRICES: dict[str, tuple[float, float, float, float]] = {
    "claude-fable-5-2": (8.00, 40.00, 10.00, 0.20),
    "claude-fable-5-1": (10.00, 50.00, 12.50, 1.00),
    "claude-opus-5-5": (4.00, 20.00, 5.00, 0.20),
    "claude-opus-5": (5.00, 25.00, 6.25, 0.50),
    "claude-opus-4-8": (5.00, 25.00, 6.25, 0.50),
    "claude-opus-4-7": (5.00, 25.00, 6.25, 0.50),
    "claude-sonnet-5-5": (2.00, 10.00, 2.50, 0.10),
    "claude-sonnet-5": (2.00, 10.00, 2.50, 0.20),
    "claude-haiku-5-5": (0.10, 0.50, 0.125, 0.01),
}
# Unknown model: price it at the most expensive rate so caps stay safe.
UNKNOWN_PRICE = (10.00, 50.00, 12.50, 1.00)

def default_home() -> Path:
    """Where the shared config and usage log live (override with CLAUDE_CREDIT_TOOLS_HOME)."""
    return Path(os.environ.get("CLAUDE_CREDIT_TOOLS_HOME") or Path.home() / ".claude-credit-tools")


def price_for(model: str) -> tuple[float, float, float, float]:
    return PRICES.get(model, UNKNOWN_PRICE)


def estimate_tokens(text: str) -> int:
    """Rough token count for budgeting (about 3.5 characters per token, rounded up)."""
    return int(len(text) / 3.5) + 50


def worst_case_cost(model: str, input_text: str, max_tokens: int) -> float:
    """Highest the call can cost: every input token uncached, every output token used."""
    pin, pout, pcw, _ = price_for(model)
    return (estimate_tokens(input_text) * max(pin, pcw) + max_tokens * pout) / 1_000_000


def cost_from_usage(model: str, usage: Any) -> float:
    pin, pout, pcw, pcr = price_for(model)
    g = lambda name: int(getattr(usage, name, 0) or 0)  # noqa: E731
    return (
        g("input_tokens") * pin
        + g("output_tokens") * pout
        + g("cache_creation_input_tokens") * pcw
        + g("cache_read_input_tokens") * pcr
    ) / 1_000_000


# ---------------------------------------------------------------- config

def load_config(path: Optional[str], section: str) -> dict:
    """Read a TOML config. [common] is merged under [<section>]."""
    p = Path(path) if path else default_home() / "config.toml"
    if not p.exists():
        if path:
            raise SystemExit(f"Config file not found: {p}")
        return {}
    if tomllib is None:  # pragma: no cover
        raise SystemExit("Reading config needs Python 3.11 or newer.")
    with open(p, "rb") as fh:
        data = tomllib.load(fh)
    merged = dict(data.get("common", {}))
    merged.update(data.get(section, {}))
    return merged


# ---------------------------------------------------------------- usage log

class UsageLog:
    """Append-only JSON-lines record of every API call (one shared file for all tools)."""

    def __init__(self, path: Path):
        self.path = Path(path)

    def append(self, record: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        record = {"time": _dt.datetime.now().isoformat(timespec="seconds"), **record}
        with open(self.path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")

    def records(self) -> list[dict]:
        if not self.path.exists():
            return []
        out, unreadable = [], 0
        with open(self.path, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    r = json.loads(line)
                    cost = float(r.get("cost_usd") or 0.0)
                    if not math.isfinite(cost) or cost < 0:
                        raise ValueError("cost")
                except (ValueError, TypeError, AttributeError):
                    unreadable += 1
                    continue
                r["cost_usd"] = cost
                out.append(r)
        if unreadable:
            log.warning("%d line(s) in the usage log can't be read, so this month's real spend may be higher than shown: %s",
                        unreadable, self.path)
        return out

    def month_spend(self, month: Optional[str] = None) -> float:
        month = month or _dt.date.today().strftime("%Y-%m")
        return round(sum(r.get("cost_usd", 0.0) for r in self.records() if str(r.get("time", "")).startswith(month)), 6)

    def summary(self, month: Optional[str] = None) -> str:
        month = month or _dt.date.today().strftime("%Y-%m")
        rows = [r for r in self.records() if str(r.get("time", "")).startswith(month)]
        by_prog: dict[str, list] = {}
        for r in rows:
            by_prog.setdefault(r.get("program", "?"), []).append(r)
        lines = [f"Claude API use for {month} (log: {self.path})"]
        for prog, rs in sorted(by_prog.items()):
            cost = sum(x.get("cost_usd", 0.0) for x in rs)
            tin = sum(x.get("input_tokens", 0) for x in rs)
            tout = sum(x.get("output_tokens", 0) for x in rs)
            lines.append(f"  {prog}: {len(rs)} calls, ${cost:.2f}, {tin:,} input / {tout:,} output tokens")
        lines.append(f"  Total: ${sum(x.get('cost_usd', 0.0) for x in rows):.2f}")
        return "\n".join(lines)


# ---------------------------------------------------------------- budget

class BudgetExceeded(Exception):
    pass


@dataclass
class Budget:
    per_run_cap: float
    monthly_cap: float
    usage_log: UsageLog
    spent_this_run: float = 0.0
    _month_start: float = field(default=-1.0)

    def month_spent(self) -> float:
        if self._month_start < 0:
            self._month_start = self.usage_log.month_spend()
        return self._month_start + self.spent_this_run

    def check(self, estimate: float, label: str) -> None:
        # "not <=" so that a cap that isn't a number (nan) blocks instead of letting everything through
        if not self.spent_this_run + estimate <= self.per_run_cap:
            raise BudgetExceeded(
                f"Skipping {label}: this run has spent ${self.spent_this_run:.2f} and the next call could cost "
                f"up to ${estimate:.2f}, over the per-run cap of ${self.per_run_cap:.2f}."
            )
        if not self.month_spent() + estimate <= self.monthly_cap:
            raise BudgetExceeded(
                f"Skipping {label}: this month's logged spend is ${self.month_spent():.2f} and the next call could "
                f"cost up to ${estimate:.2f}, over the monthly cap of ${self.monthly_cap:.2f}."
            )

    def add(self, cost: float) -> None:
        self.spent_this_run += cost


# ---------------------------------------------------------------- run lock

class RunLock:
    """Stops two scheduled runs from working the same output folder at once."""

    def __init__(self, folder: Path, stale_hours: float = 6.0):
        self.path = Path(folder) / ".run.lock"
        self.stale = stale_hours * 3600
        self.held = False

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.path.exists() and time.time() - self.path.stat().st_mtime > self.stale:
            self.path.unlink(missing_ok=True)
        try:
            fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            raise SystemExit(f"Another run is already working in {self.path.parent} (lock file {self.path.name}).")
        with os.fdopen(fd, "w") as fh:
            fh.write(str(os.getpid()))
        self.held = True
        return self

    def __exit__(self, *exc):
        if self.held:
            self.path.unlink(missing_ok=True)


# ---------------------------------------------------------------- Claude call

class ClaudeCallError(Exception):
    pass


class RefusedError(ClaudeCallError):
    pass


@dataclass
class CallSettings:
    model: str = DEFAULT_MODEL
    effort: str = DEFAULT_EFFORT
    fallbacks: bool = True


KEY_ENV = "BACKGROUND_ANTHROPIC_API_KEY"


class MissingKeyError(Exception):
    pass


def make_client():
    import anthropic

    # The key comes only from BACKGROUND_ANTHROPIC_API_KEY, never from a file in the repo.
    # It deliberately does NOT use ANTHROPIC_API_KEY: a system-wide ANTHROPIC_API_KEY would make
    # Claude Code on the same PC bill API credits instead of the Claude plan.
    key = os.environ.get(KEY_ENV, "").strip()
    if not key:
        raise MissingKeyError(
            f"{KEY_ENV} is not set. Run:  setx {KEY_ENV} \"your-key\"  in your own terminal, then open a new one."
        )
    return anthropic.Anthropic(api_key=key, max_retries=4, timeout=900.0)


def generate_json(
    client: Any,
    *,
    settings: CallSettings,
    budget: Budget,
    usage_log: UsageLog,
    program: str,
    label: str,
    system: str,
    user: str,
    schema: dict,
    max_tokens: int,
    images: Optional[list] = None,
) -> dict:
    """One structured-output call. Checks the caps first, logs the real cost after.

    images: optional list of (media_type, base64_data) attached to the user message
    (vision input such as existing storyboard images); budgeted at ~1500 tokens each.
    """
    estimate = worst_case_cost(settings.model, system + user + json.dumps(schema), max_tokens)
    if images:
        estimate += 1500 * len(images) * price_for(settings.model)[0] / 1_000_000
    budget.check(estimate, label)

    kwargs: dict[str, Any] = dict(
        model=settings.model,
        max_tokens=max_tokens,
        system=[{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
        messages=[{"role": "user", "content": ([{"type": "text", "text": user}] + [
            {"type": "image", "source": {"type": "base64", "media_type": mt, "data": data}}
            for mt, data in (images or [])]) if images else user}],
        thinking={"type": "adaptive"},
        output_config={"effort": settings.effort, "format": {"type": "json_schema", "schema": schema}},
    )
    if settings.fallbacks:
        kwargs["betas"] = [FALLBACK_BETA]
        kwargs["fallbacks"] = "default"

    started = time.time()
    with client.beta.messages.stream(**kwargs) as stream:
        msg = stream.get_final_message()

    served_by = getattr(msg, "model", None) or settings.model
    usage = msg.usage
    cost = cost_from_usage(served_by, usage)
    budget.add(cost)
    usage_log.append(
        {
            "program": program,
            "item": label,
            "model": served_by,
            "requested_model": settings.model,
            "stop_reason": msg.stop_reason,
            "input_tokens": int(getattr(usage, "input_tokens", 0) or 0),
            "output_tokens": int(getattr(usage, "output_tokens", 0) or 0),
            "cache_write_tokens": int(getattr(usage, "cache_creation_input_tokens", 0) or 0),
            "cache_read_tokens": int(getattr(usage, "cache_read_input_tokens", 0) or 0),
            "cost_usd": round(cost, 6),
            "seconds": round(time.time() - started, 1),
        }
    )
    log.info("%s: %s, $%.4f (run total $%.2f)", label, served_by, cost, budget.spent_this_run)

    if msg.stop_reason == "refusal":
        details = getattr(msg, "stop_details", None)
        raise RefusedError(f"Claude declined {label}: {getattr(details, 'explanation', '') or 'no reason given'}")
    if msg.stop_reason == "max_tokens":
        raise ClaudeCallError(f"{label}: the answer hit the {max_tokens}-token limit before it finished.")
    text = "".join(b.text for b in msg.content if getattr(b, "type", None) == "text")
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise ClaudeCallError(f"{label}: Claude's answer was not valid JSON ({exc}).") from exc


# ---------------------------------------------------------------- files

TEXT_EXTS = {".txt", ".md", ".lrc"}
LYRIC_EXTS = TEXT_EXTS | {".docx"}
AUDIO_EXTS = {".mp3", ".wav", ".m4a", ".flac", ".aif", ".aiff", ".ogg"}


def read_text_any(path: Path) -> str:
    path = Path(path)
    if path.suffix.lower() == ".docx":
        import docx

        return "\n".join(p.text for p in docx.Document(str(path)).paragraphs).strip()
    raw = path.read_bytes()
    if raw.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):  # Notepad's "Unicode"
        return raw.decode("utf-16", errors="replace").strip()
    for enc in ("utf-8-sig", "cp1252", "latin-1"):
        try:
            return raw.decode(enc).strip()
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace").strip()  # pragma: no cover


def audio_duration_seconds(path: Path) -> Optional[float]:
    try:
        import mutagen

        f = mutagen.File(str(path))
        if f is not None and getattr(f, "info", None) is not None:
            return float(f.info.length)
    except Exception as exc:  # unreadable or unsupported audio
        log.warning("Could not read audio length from %s: %s", path, exc)
    return None


_BAD = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def safe_name(name: str, limit: int = 80) -> str:
    name = _BAD.sub("", name).replace("_", " ")
    name = re.sub(r"\s+", " ", name).strip(" .")
    return (name or "Untitled")[:limit].rstrip(" .")


def next_version_path(folder: Path, stem: str, ext: str) -> Path:
    """Never overwrite: 'Stem.ext', then 'Stem v2.ext', 'Stem v3.ext' ..."""
    p = folder / f"{stem}{ext}"
    n = 2
    while p.exists():
        p = folder / f"{stem} v{n}{ext}"
        n += 1
    return p


def fmt_time(seconds: Optional[float]) -> str:
    if seconds is None:
        return "unknown"
    s = int(round(seconds))
    return f"{s // 60}:{s % 60:02d}"


def parse_time(text: str) -> Optional[float]:
    m = re.fullmatch(r"\s*(\d+):(\d{1,2}(?:\.\d+)?)\s*", str(text or ""))
    if not m:
        return None
    return int(m.group(1)) * 60 + float(m.group(2))


def setup_logging(log_file: Optional[Path], verbose: bool = False) -> None:
    handlers: list[logging.Handler] = []
    if sys.stderr is not None:  # pythonw has no console
        handlers.append(logging.StreamHandler())
    if log_file:
        Path(log_file).parent.mkdir(parents=True, exist_ok=True)
        handlers.append(logging.FileHandler(log_file, encoding="utf-8"))
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=handlers or [logging.NullHandler()],
        force=True,
    )
    for noisy in ("httpx", "httpx2", "anthropic", "httpcore"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
