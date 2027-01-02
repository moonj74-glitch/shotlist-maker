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
import hashlib
import json
import logging
import math
import os
import re
import sys
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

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
# A prompt over this many tokens is billed at every price above times this factor.
# (platform.claude.com, "Pricing", read 2026-12-24)
LONG_PROMPT = {"claude-haiku-5-5": (100_000, 5)}
# Which model may answer when the requested one declines. Named here, not left to the API's "default",
# because the most a call can cost is only known when every model that might run is known and priced.
# (Permitted pairs: platform.claude.com, "Fallback models".)
FALLBACK_FOR = {
    "claude-fable-5-2": "claude-opus-5",
    "claude-fable-5-1": "claude-opus-5",
    "claude-opus-5-5": "claude-opus-5",
    "claude-opus-5": "claude-opus-4-8",
    "claude-sonnet-5-5": "claude-sonnet-5",
}
IMAGE_TOKENS = 4784      # the most one image can use on the high-resolution models
HIDDEN_TOKENS = 2000     # allowance for what the API adds to a structured-output request


class PriceUnknown(Exception):
    """No price is listed for a model, so what a call could cost can't be bounded."""


def default_home() -> Path:
    """Where the shared config and usage log live (override with CLAUDE_CREDIT_TOOLS_HOME)."""
    return Path(os.environ.get("CLAUDE_CREDIT_TOOLS_HOME") or Path.home() / ".claude-credit-tools")


def price_for(model: str) -> tuple[float, float, float, float]:
    """The listed price, also for a dated name like claude-opus-5-5-20260922. Never a guess."""
    name = model if model in PRICES else re.sub(r"-20\d{6}$", "", model or "")
    if name not in PRICES:
        raise PriceUnknown(
            f"No price is listed for the model {model!r}, so there is no way to keep its calls inside your caps. "
            f"Use a listed model ({', '.join(PRICES)}), or add its published prices to config.toml under [common.prices]."
        )
    return PRICES[name]


def _long_prompt_factor(model: str, prompt_tokens: int) -> int:
    limit, factor = LONG_PROMPT.get(re.sub(r"-20\d{6}$", "", model or ""), (math.inf, 1))
    return factor if prompt_tokens > limit else 1


def add_prices(cfg: dict) -> None:
    """[common.prices] in config.toml: "model" = [input, output, cache write, cache read], USD per million tokens."""
    prices = cfg.get("prices") or {}
    if not isinstance(prices, dict):
        raise SystemExit("config.toml: [common.prices] must be a list of models with their prices.")
    for model, row in prices.items():
        good = isinstance(row, list) and len(row) == 4 and all(
            isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x) and x > 0 for x in row)
        if not good:
            raise SystemExit(f'config.toml: the price for "{model}" must be four amounts above zero: '
                             "[input, output, cache write, cache read], USD per million tokens.")
        PRICES[model] = tuple(float(x) for x in row)


def estimate_tokens(text: str) -> int:
    """More tokens than this text can be: a token is at least one byte."""
    return len(text.encode("utf-8", errors="replace")) + HIDDEN_TOKENS


def attempts(model: str, fallbacks: bool = True) -> list[str]:
    """Every model that may run for one call, in order."""
    second = FALLBACK_FOR.get(re.sub(r"-20\d{6}$", "", model)) if fallbacks else None
    return [model] + ([second] if second else [])


def worst_case_cost(model: str, input_text: str, max_tokens: int, fallbacks: bool = True, images: int = 0) -> float:
    """The most one call can cost. Each model that may run is billed separately, at its own price, and a
    model can decline after writing most of its answer: so add up every attempt at its full length."""
    total = 0.0
    for m in attempts(model, fallbacks):
        pin, pout, pcw, _ = price_for(m)
        prompt = estimate_tokens(input_text) + IMAGE_TOKENS * images
        total += (prompt * max(pin, pcw) + max_tokens * pout) * _long_prompt_factor(m, prompt)
    return total / 1_000_000


def cost_from_usage(model: str, usage: Any) -> float:
    """What a call cost, counting every attempt. The top-level numbers cover only the attempt that answered;
    usage.iterations has them all."""
    parts = getattr(usage, "iterations", None) or [usage]
    total = 0.0
    for part in parts:
        name_used = getattr(part, "model", None) or model
        pin, pout, pcw, pcr = price_for(name_used)
        g = lambda name: int(getattr(part, name, 0) or 0)  # noqa: E731,B023
        prompt = g("input_tokens") + g("cache_creation_input_tokens") + g("cache_read_input_tokens")
        total += (g("input_tokens") * pin + g("output_tokens") * pout
                  + g("cache_creation_input_tokens") * pcw + g("cache_read_input_tokens") * pcr
                  ) * _long_prompt_factor(name_used, prompt)
    return total / 1_000_000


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

@contextmanager
def _locked(path: Path, wait: float = 30.0):
    """Hold a lock that every program sharing this usage log respects. The system drops it if a program dies."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path.with_name(path.name + ".lock"), "a+b") as fh:
        end = time.monotonic() + wait
        while True:
            try:
                if os.name == "nt":  # pragma: no cover
                    import msvcrt
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() > end:
                    raise LedgerUnreadable("Another program has held the usage log for too long, so this month's "
                                         "spend can't be checked. Nothing was sent.") from None
                time.sleep(0.05)
        try:
            yield
        finally:
            if os.name == "nt":  # pragma: no cover
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)


def _patiently(step):
    """Windows refuses to swap a file in the instant another program is reading it: try for a second or two."""
    for _ in range(40):
        try:
            return step()
        except PermissionError:
            time.sleep(0.05)
    return step()


# The first Draft Stills wrote a call it had no price for like this, with cost_usd empty or $0.00. Those old lines are valid.
_OLD_ESTIMATE = re.compile(r"ESTIMATE \$([0-9]+(?:\.[0-9]+)?)(?:\s+\(model price DO NOT KNOW[^)]*\))?")


def _charge(row: dict) -> float:
    """What one line counts for. A program that never learned a call's cost leaves cost_usd empty and writes the
    most it could be as cap_charge_usd; that amount counts, not zero. Raises ValueError if any amount given is not a
    real number, or if there is none."""
    keys = ("cost_usd", "cap_charge_usd")
    cost = row.get("cost_usd")
    if _program(row) == "draft-stills" and type(cost) in (int, float) and cost == 0:
        # The first Draft Stills wrote $0.00 for a call it had no price for: that zero is not an amount.
        # Draft Stills and Status Board read it the same way, so all four programs agree on the month.
        keys = ("cap_charge_usd",)
    amounts = [row[k] for k in keys if row.get(k) is not None]
    if not amounts and row.get("estimated_cost_usd") is not None:
        amounts = [row["estimated_cost_usd"]]
    if not amounts and (old := _OLD_ESTIMATE.fullmatch(str(row.get("cost_basis") or ""))):
        amounts = [float(old[1]) or None]
    for a in amounts:
        if isinstance(a, bool) or not isinstance(a, (int, float)) or not math.isfinite(a) or a < 0:
            raise ValueError("not an amount")
    if not amounts:
        raise ValueError("no usable cost")
    return float(max(amounts))


def _check_time(row: dict) -> None:
    """Raises ValueError if nobody can tell which month a line belongs to."""
    if not isinstance(row.get("time"), str):
        raise ValueError("no usable time")
    when = _dt.datetime.fromisoformat(row["time"])
    if when.year < 2000 or f"{when:%Y-%m}" != row["time"][:7]:  # older than any paid call: the date is wrong
        raise ValueError("no usable time")


def _parse(text: str) -> Any:
    """JSON, or ValueError. Text nested thousands deep makes the parser give up with a different error."""
    def unique(pairs):
        fields = dict(pairs)
        if len(fields) != len(pairs):
            raise ValueError("duplicate ledger field")
        return fields

    try:
        return json.loads(text, object_pairs_hook=unique)
    except RecursionError:
        raise ValueError("nested too deeply to read") from None


def _program(row: dict) -> str:
    return str(row.get("program") or "?")


def _total(amounts) -> Optional[float]:
    """The sum, or None when it is too large to write down."""
    total = sum(float(a) for a in amounts)
    return round(total, 6) if math.isfinite(total) else None


class UsageLog:
    """Append-only JSON-lines record of every API call (one shared file for all tools).

    Beside it, '<name>.reserved.json' holds the most that calls still running could cost, and calls whose
    outcome was never learned. Both count against the monthly cap."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.reserved_path = self.path.with_name(self.path.name + ".reserved.json")
        self.damaged: list[int] = []  # line numbers that couldn't be read, from the last look
        self._warned = 0
        self.pending_answers: dict[tuple[str, str], Path] = {}

    def locked(self):
        return _locked(self.path)

    def append(self, record: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        record = {"time": _dt.datetime.now().isoformat(timespec="seconds"), **record}
        with open(self.path, "a+b") as fh:
            lead = b""
            if fh.seek(0, os.SEEK_END):  # after a line that was cut short, start a fresh one
                fh.seek(-1, os.SEEK_END)
                lead = b"" if fh.read(1) == b"\n" else b"\n"
            fh.write(lead + json.dumps(record, ensure_ascii=False).encode("utf-8") + b"\n")

    def reservations(self) -> dict[str, dict]:
        """Raises LedgerUnreadable if the file can't be read or any entry can't be priced or dated:
        then nobody knows what is still running or which month it belongs to."""
        try:
            raw = _patiently(lambda: self.reserved_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except UnicodeDecodeError:  # no program writes this, so something else changed the file: don't trust its amounts
            raw = ""
        except OSError as exc:  # e.g. access denied after the retries: unknown, never zero
            raise LedgerUnreadable(
                f"{self.reserved_path} can't be opened, so this month's spend can't be checked: {exc}") from None
        try:
            data = _parse(raw)
            if not isinstance(data, dict):
                raise ValueError("not a map")
            for r in data.values():
                usd = r.get("usd") if isinstance(r, dict) else None
                if isinstance(usd, bool) or not isinstance(usd, (int, float)) or not math.isfinite(usd) or usd < 0:
                    raise ValueError("usd")
                _check_time(r)  # same strict actual-date contract as log lines: no compact/numeric/ambiguous dates
            return data
        except (ValueError, TypeError, KeyError, AttributeError, OverflowError):
            raise LedgerUnreadable(
                f"{self.reserved_path} can't be read, so this month's spend can't be checked. Check the real spend in "
                "the Claude Console, then move that file away.") from None

    def save_reservations(self, data: dict[str, dict]) -> None:
        part = self.reserved_path.with_name(self.reserved_path.name + ".part")
        part.write_text(json.dumps(data, indent=1), encoding="utf-8")
        _patiently(lambda: os.replace(part, self.reserved_path))

    def reserved_spend(self, month: Optional[str] = None) -> float:
        month = month or _dt.date.today().strftime("%Y-%m")
        total = sum(float(r["usd"]) for r in self.reservations().values() if r["time"].startswith(month))
        if not math.isfinite(total):  # inf would be invalid JSON and a lie; refuse instead
            raise LedgerUnreadable(f"{self.reserved_path} holds more than can be represented as a total, "
                                   "so this month's spend can't be checked")
        return total

    def records(self) -> list[dict]:
        """Each call once, with cost_usd as the amount that counts against the cap (see _charge). Lines that can't be
        read, priced or dated are left out and listed in self.damaged: fine for a report, never for deciding to spend."""
        self.damaged = []
        try:
            lines = _patiently(lambda: self.path.read_text(encoding="utf-8", errors="replace")).split("\n")
        except FileNotFoundError:
            return []
        rows: dict[Any, dict] = {}
        for n, line in enumerate(lines, 1):
            line = line.strip()
            if not line:
                continue
            try:
                r = _parse(line)
                r["cost_usd"] = _charge(r)
                _check_time(r)
            except (ValueError, TypeError, AttributeError, OverflowError):
                self.damaged.append(n)
                continue
            # Draft Stills writes a line before each call and another after: the later one stands. Only the program that
            # made a call writes about it, so the same id under another program is another call, and both count.
            key = (_program(r), r["intent_id"]) if isinstance(r.get("intent_id"), str) and r["intent_id"].strip() else n
            rows.pop(key, None)
            rows[key] = r
        if len(self.damaged) > self._warned:
            self._warned = len(self.damaged)
            log.warning("%d line(s) in the usage log can't be read, so this month's real spend may be higher than shown: %s",
                        len(self.damaged), self.path)
        return list(rows.values())

    def month_spend(self, month: Optional[str] = None) -> float:
        """Raises LedgerUnreadable if any line can't be read, priced or dated: it could be a call nobody has counted."""
        month = month or _dt.date.today().strftime("%Y-%m")
        try:
            rows = self.records()
        except OSError as exc:
            raise LedgerUnreadable(f"{self.path} can't be opened, so this month's spend can't be checked: {exc}") from None
        if self.damaged:
            more = f" and {len(self.damaged) - 1} more" if len(self.damaged) > 1 else ""
            raise LedgerUnreadable(
                f"Line {self.damaged[0]}{more} of {self.path} can't be read, priced or dated, so this month's spend can't "
                "be checked and no paid call will be made. Check the real spend in the Claude Console, keep a copy of the "
                "file, then correct that line. Every other line is fine as it is.")
        total = sum(r["cost_usd"] for r in rows if r["time"].startswith(month))
        if not math.isfinite(total):  # inf would be invalid JSON and a lie; refuse instead
            raise LedgerUnreadable(f"{self.path} holds more than can be represented as a total, "
                                   "so this month's spend can't be checked")
        return total

    def summary(self, month: Optional[str] = None) -> str:
        """Human report: an unreadable log or an unrepresentable total is shown as DO NOT KNOW, never a crash or $inf."""
        month = month or _dt.date.today().strftime("%Y-%m")
        try:  # before the log: see Budget.month_spent
            held, held_error = self.reserved_spend(month), None
        except LedgerUnreadable as exc:
            held, held_error = 0, exc
        try:
            all_rows = self.records()
            open_error = None
        except OSError as exc:  # e.g. the log is denied: the report says so instead of crashing
            all_rows, open_error = [], exc
        rows = [r for r in all_rows if str(r.get("time", "")).startswith(month)]
        by_prog: dict[str, list] = {}
        for r in rows:
            by_prog.setdefault(_program(r), []).append(r)
        lines = [f"Claude API use for {month} (log: {self.path})"]
        if open_error is not None:
            lines.append(f"  {self.path} can't be opened, so the log total is DO NOT KNOW: {open_error}")
        for prog, rs in sorted(by_prog.items()):
            cost = _total(x["cost_usd"] for x in rs)
            tin, tout = _tokens(rs, "input_tokens"), _tokens(rs, "output_tokens")
            cost_text = f"${cost:.2f}" if cost is not None else "DO NOT KNOW (too large to represent)"
            lines.append(f"  {prog}: {len(rs)} calls, {cost_text}, {tin:,} input / {tout:,} output tokens")
        if held_error is not None:
            lines.append(f"  {held_error}")
        if held:
            lines.append(f"  Still running, or ended without a known cost: up to ${held:.2f} (counts against the monthly cap)")
        total = _total(x["cost_usd"] for x in rows)
        if open_error is not None:
            lines.append("  Total: DO NOT KNOW")
        else:
            lines.append(f"  Total: ${total:.2f}" if total is not None else "  Total: DO NOT KNOW (too large to represent)")
        if self.damaged:
            lines.append(f"  The real total may be higher: {len(self.damaged)} line(s) can't be read (the first is line "
                         f"{self.damaged[0]}). Paid runs are refused until that is put right.")
        return "\n".join(lines)

    def report(self, month: Optional[str] = None) -> dict:
        """The same as summary(), for programs. An amount that can't be known is null, with the reason in "problems"."""
        month = month or _dt.date.today().strftime("%Y-%m")
        problems = []
        try:  # before the log: see Budget.month_spent
            held = self.reserved_spend(month)
        except LedgerUnreadable as exc:
            held = None
            problems.append(str(exc))
        opened = True
        try:
            rows = [r for r in self.records() if r["time"].startswith(month)]
        except OSError as exc:
            rows, opened = [], False
            problems.append(f"{self.path} can't be opened: {exc}")
        by_prog: dict[str, list] = {}
        for r in rows:
            by_prog.setdefault(_program(r), []).append(r)
        total = _total(r["cost_usd"] for r in rows) if opened else None
        if self.damaged:
            problems.append(f"{len(self.damaged)} line(s) can't be read, so the real total may be higher than total_usd")
        elif opened and total is None:
            problems.append("the total is too large to represent")
        return {
            "month": month, "calls": len(rows) if opened else None, "total_usd": total, "running_or_unknown_usd": held,
            "unreadable_lines": len(self.damaged), "problems": problems,
            "by_program": {prog: {"calls": len(rs), "usd": _total(x["cost_usd"] for x in rs),
                                  "input_tokens": _tokens(rs, "input_tokens"), "output_tokens": _tokens(rs, "output_tokens")}
                           for prog, rs in sorted(by_prog.items())},
        }


def _tokens(rows: list, name: str) -> int:
    """Token counts are for information only: one that is missing or damaged adds nothing."""
    return sum(int(v) for r in rows if isinstance(v := r.get(name), (int, float)) and not isinstance(v, bool) and 0 <= v < 1e15)


# ---------------------------------------------------------------- budget

class BudgetExceeded(Exception):
    pass


class LedgerUnreadable(BudgetExceeded):
    """The month's spend can't be known, so nothing may be spent. Not the same as reaching a cap."""


@dataclass
class Budget:
    per_run_cap: float
    monthly_cap: float
    usage_log: UsageLog
    spent_this_run: float = 0.0
    stopped: str = ""  # set when a cost can no longer be bounded; no more calls this run

    def month_spent(self) -> float:
        """Read fresh every time: other programs spend from the same month. What is set aside is read before the log: a
        program finishing a call writes the log first and clears its amount second, so a report that takes no lock can for
        a moment count that call twice, never miss it. The check before a call holds the lock and sees neither."""
        held = self.usage_log.reserved_spend()
        total = self.usage_log.month_spend() + held
        if not math.isfinite(total):  # combined log + reserves can overflow even when each is finite
            raise LedgerUnreadable("this month's spend is too large to represent, so it can't be checked")
        return total

    def month_report(self) -> dict:
        """The month for a report. If it can't be known it says so, instead of stopping the report."""
        try:
            return {"month_usd": round(self.month_spent(), 6)}
        except LedgerUnreadable as exc:
            return {"month_usd": None, "month_error": str(exc)}

    def check(self, estimate: float, label: str) -> None:
        if self.stopped:
            raise BudgetExceeded(f"Skipping {label}: {self.stopped}")
        # "not <=" so that a cap that isn't a number (nan) blocks instead of letting everything through
        if not self.spent_this_run + estimate <= self.per_run_cap:
            raise BudgetExceeded(
                f"Skipping {label}: this run has spent ${self.spent_this_run:.2f} and the next call could cost "
                f"up to ${estimate:.2f}, over the per-run cap of ${self.per_run_cap:.2f}."
            )
        month = self.month_spent()
        if not month + estimate <= self.monthly_cap:
            raise BudgetExceeded(
                f"Skipping {label}: this month's spend, with calls still running, is ${month:.2f} and the next call "
                f"could cost up to ${estimate:.2f}, over the monthly cap of ${self.monthly_cap:.2f}."
            )

    def reserve(self, estimate: float, label: str, program: str, *, attempt_stop: str = "") -> str:
        """Check the caps and set the money aside in one step, so two programs can't both use the last of it."""
        if attempt_stop:
            raise ClaudeCallError(attempt_stop)
        with self.usage_log.locked():
            self.check(estimate, label)
            data = self.usage_log.reservations()
            rid = uuid.uuid4().hex
            data[rid] = {"time": _dt.datetime.now().isoformat(timespec="seconds"), "program": program, "item": label,
                         "usd": estimate, "state": "running"}
            self.usage_log.save_reservations(data)
        return rid

    def release(self, rid: str) -> None:
        """The call was never carried out, so nothing was spent."""
        with self.usage_log.locked():
            data = self.usage_log.reservations()
            data.pop(rid, None)
            self.usage_log.save_reservations(data)

    def hold(self, rid: str, estimate: float) -> None:
        """The call may have been paid for but its cost never came back: keep counting the most it could be."""
        self.spent_this_run += estimate
        with self.usage_log.locked():
            data = self.usage_log.reservations()
            if rid in data:
                data[rid]["state"] = "cost unknown"
                self.usage_log.save_reservations(data)

    def settle(self, rid: str, cost: float, record: dict) -> None:
        """Log the real cost, then drop the reservation. If the log can't be written the reservation stays."""
        self.spent_this_run += cost
        with self.usage_log.locked():
            self.usage_log.append(record)
            data = self.usage_log.reservations()
            data.pop(rid, None)
            self.usage_log.save_reservations(data)


# ---------------------------------------------------------------- run lock

class RunLock:
    """Stops two scheduled runs from working the same output folder at once. The system holds the lock, not the
    file's existence, so a closed window or a power cut lets go of it at once."""

    def __init__(self, folder: Path):
        self.path = Path(folder) / ".run.lock"

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.fh = open(self.path, "ab")
        try:
            if os.name == "nt":  # pragma: no cover
                import msvcrt
                self.fh.seek(0)
                msvcrt.locking(self.fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.fh.close()
            raise SystemExit(f"Another run is already working in {self.path.parent} (lock file {self.path.name}).") from None
        return self

    def __exit__(self, *exc):
        if os.name == "nt":  # pragma: no cover
            import msvcrt
            self.fh.seek(0)
            msvcrt.locking(self.fh.fileno(), msvcrt.LK_UNLCK, 1)
        self.fh.close()  # the empty file stays; removing it could take it from the next run


# ---------------------------------------------------------------- Claude call

class ClaudeCallError(RuntimeError):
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
    # No retries inside the library: each try could cost money, so generate_json makes them one at a time,
    # each inside the caps.
    return anthropic.Anthropic(api_key=key, max_retries=0, timeout=900.0)


RETRIES = 4


def _outcome(exc: Exception) -> tuple[bool, bool]:
    """(surely cost nothing, worth another try) for a call that raised."""
    status = getattr(exc, "status_code", None)
    if isinstance(status, int) and status >= 400:
        # Turned away before any work: too many requests, overloaded, or a request the API refused to run.
        return status < 500 or status in (503, 529), status in (408, 409, 429) or status >= 500
    never_sent = type(getattr(exc, "__cause__", None)).__name__ in ("ConnectError", "ConnectTimeout")
    return never_sent, never_sent


# What came back for one paid request is kept beside the usage log until the caller has saved it, so a full
# disk never means paying twice. Tries without a usable answer are counted there too, and stop at MAX_TRIES.
MAX_TRIES = 3


def _answer_path(usage_log: UsageLog, program: str, label: str) -> Path:
    name = hashlib.sha256(f"{program}\0{label}".encode("utf-8", errors="replace")).hexdigest()[:24]
    return usage_log.path.parent / "answers" / f"{name}.json"


def _read_kept(path: Path, request: str) -> dict:
    """What is known about exactly this request; a changed song, model or length starts fresh."""
    try:
        kept = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise ClaudeCallError(f"Cannot read {path}; check the paid answer before paying again: {exc}") from exc
    if not isinstance(kept, dict) or not kept.get("request") or not ("answer" in kept or "tries" in kept):
        raise ClaudeCallError(f"Check the incomplete paid answer in {path} before paying again.")
    return kept if kept["request"] == request else {}


def _keep(path: Path, kept: dict) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        part = path.with_suffix(f".{uuid.uuid4().hex}.part")
        with part.open("x", encoding="utf-8") as fh:
            json.dump(kept, fh, ensure_ascii=False)
            fh.flush()
            os.fsync(fh.fileno())
        _patiently(lambda: os.replace(part, path))
    except (OSError, ValueError) as exc:  # the caller still gets the answer; only the safety copy is missing
        log.error("Could not keep a copy of the paid answer: %s", exc)


def answer_saved(usage_log: UsageLog, program: str, label: str) -> None:
    """Call once the answer is safely in the caller's own file."""
    try:
        path = usage_log.pending_answers.pop((program, label), None)
        if path is None:  # older callers may reopen the ledger before acknowledging
            old = _answer_path(usage_log, program, label)
            matches = list(old.parent.glob(f"{old.stem}.*.json"))
            if old.exists():
                matches.append(old)
            if len(matches) != 1:
                return  # never guess which version was saved
            path = matches[0]
        path.unlink(missing_ok=True)
    except OSError as exc:
        log.warning("Could not remove the kept answer for %s: %s", label, exc)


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
    keep: bool = False,
    fresh: bool = False,
    unusable: Optional[Callable[[dict], Optional[str]]] = None,
) -> dict:
    """One structured-output call. Sets aside the most it could cost first, logs the real cost after.

    keep: hold the answer until answer_saved(). Until then the same request gets it back for free, and a request
    that brings no usable answer is paid for MAX_TRIES times at most.
    fresh: with keep, try again however many tries it took before. An answer that was paid for but never saved is
    still given back first: only a saved one is replaced by a new one.
    unusable: says why a complete answer is of no use, or None. Such an answer counts as a try without a usable answer.
    images: optional list of (media_type, base64_data) attached to the user message
    (vision input such as existing storyboard images).
    """
    try:
        estimate = worst_case_cost(settings.model, system + user + json.dumps(schema), max_tokens, settings.fallbacks,
                                   len(images or []))
    except PriceUnknown as exc:
        raise BudgetExceeded(str(exc)) from None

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
    others = attempts(settings.model, settings.fallbacks)[1:]
    if others:
        kwargs["betas"] = [FALLBACK_BETA]
        kwargs["fallbacks"] = [{"model": m, "max_tokens": max_tokens} for m in others]

    request = hashlib.sha256(json.dumps(kwargs, sort_keys=True).encode("utf-8", errors="replace")).hexdigest()
    old = _answer_path(usage_log, program, label)
    kept_path = old.with_suffix(f".{request}.json")
    kept = _read_kept(kept_path, request) if keep else {}
    if keep:
        if not kept and (legacy := _read_kept(old, request)):
            kept_path, kept = old, legacy
        usage_log.pending_answers[program, label] = kept_path
    if "answer" in kept:
        log.info("%s: using the answer already paid for, which could not be saved last time.", label)
        return kept["answer"]
    tries = 0 if fresh else kept.get("tries", 0)

    def failed(problem: str) -> None:
        nonlocal tries
        tries += 1
        if keep:
            _keep(kept_path, {"request": request, "tries": tries, "problem": problem})

    started = time.time()
    trouble = ""
    close_error = None
    for turn in range(RETRIES + 1):
        try:
            stop = ""
            if tries >= MAX_TRIES:
                history = " ".join(filter(None, (kept.get("problem"), trouble)))
                stop = (f"{label}: tried {tries} times without a usable answer, so it is not paid for again. "
                        f"{history} Change the request (for example --max-tokens), or use --force.")
            rid = budget.reserve(estimate, label, program, attempt_stop=stop)
        except BudgetExceeded as exc:
            if not trouble or isinstance(exc, LedgerUnreadable):
                raise
            # It was the API's trouble that used up the cap, so this is a failed try, not a normal stop at a cap.
            raise ClaudeCallError(f"{label}: {trouble} No room is left under the cap to try again.") from exc
        msg = None
        try:
            with client.beta.messages.stream(**kwargs) as stream:
                msg = stream.get_final_message()
            break
        except BaseException as exc:  # also Ctrl+C: the call may already be under way
            if msg is not None:
                log.warning("%s: stream close failed after the complete reply: %s", label, exc)
                close_error = exc
                break
            free, again = _outcome(exc) if isinstance(exc, Exception) else (False, False)
            try:
                if free:
                    budget.release(rid)
                else:
                    log.warning("%s: the call ended without a cost, so up to $%.2f is counted for it.", label, estimate)
                    budget.hold(rid, estimate)
            except Exception as err:  # what was set aside just stays counted; the first problem is the one to report
                log.error("%s", err)
            if not free:
                trouble = f"{type(exc).__name__}: {exc}."
                failed(trouble)
            if not again or turn == RETRIES:
                if keep and free and trouble:
                    _keep(kept_path, {"request": request, "tries": tries, "problem": f"{trouble} Last retry: {exc}"})
                raise
            if tries >= MAX_TRIES:
                continue
            log.info("%s: trying again (%s)", label, exc)
            time.sleep(min(60, 2 ** turn))

    # Keep the reply before touching billing files. Bad answers still need settling.
    problem = None
    try:
        answer = _answer_from(msg, label, max_tokens)
        if unusable and (why := unusable(answer)):
            raise ClaudeCallError(f"{label}: {why}")
    except ClaudeCallError as exc:
        problem = exc
        failed(str(exc))
    else:
        if keep:
            _keep(kept_path, {"request": request, "answer": answer})

    served_by = getattr(msg, "model", None) or settings.model
    usage = getattr(msg, "usage", None)
    tokens = getattr(usage, "iterations", None) or [usage]
    note = {}
    try:
        for part in tokens:
            for field in ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"):
                value = getattr(part, field, 0 if field.startswith("cache_") else None)
                if value is None and field.startswith("cache_"):
                    continue  # optional counters are null when caching wasn't used
                if type(value) is not int or value < 0:
                    raise ValueError("missing or invalid token count")
        cost = cost_from_usage(served_by, usage)
        if not math.isfinite(cost) or cost <= 0:
            raise ValueError("no usable cost")
    except (ValueError, OverflowError):
        cost, note = estimate, {"usage_unknown": True}
        tokens = []
        budget.stopped = "the last call returned incomplete billing details."
        log.warning("%s: %s Counting the full $%.6f reserve.", label, budget.stopped, estimate)
    except PriceUnknown:  # answered by a model nobody named: count the most that was set aside
        cost, note = estimate, {"price_unknown": True}
        budget.stopped = f"the last call was answered by {served_by}, which has no listed price."
        log.error("%s was answered by %s, which has no listed price. Up to $%.2f is counted for it.", label, served_by, estimate)
    count = lambda name: sum(int(getattr(t, name, 0) or 0) for t in tokens)  # noqa: E731
    try:
        budget.settle(rid, cost, {
            "program": program,
            "item": label,
            "model": served_by,
            "requested_model": settings.model,
            "stop_reason": msg.stop_reason,
            "input_tokens": count("input_tokens"),
            "output_tokens": count("output_tokens"),
            "cache_write_tokens": count("cache_creation_input_tokens"),
            "cache_read_tokens": count("cache_read_input_tokens"),
            "cost_usd": cost,
            "seconds": round(time.time() - started, 1),
            **note,
        })
    except Exception as exc:  # the answer is paid for: keep it, whatever is wrong with the files
        log.error("%s: the call cost $%.4f, but the usage log or the $%.2f set aside for it could not be brought up to date: %s",
                  label, cost, estimate, exc)
    log.info("%s: %s, $%.4f (run total $%.2f)", label, served_by, cost, budget.spent_this_run)

    if close_error is not None and not isinstance(close_error, Exception):
        raise close_error  # honor Ctrl+C after recovery and billing are safe
    if problem is not None:
        raise problem
    return answer


def _answer_from(msg: Any, label: str, max_tokens: int) -> dict:
    if msg.stop_reason == "refusal":
        details = getattr(msg, "stop_details", None)
        raise RefusedError(f"Claude declined {label}: {getattr(details, 'explanation', '') or 'no reason given'}")
    if msg.stop_reason == "max_tokens":
        raise ClaudeCallError(f"{label}: the answer hit the {max_tokens}-token limit before it finished.")
    text = "".join(b.text for b in msg.content if getattr(b, "type", None) == "text")
    try:
        answer = json.loads(text)
        # Half an emoji ("\\ud83c") is valid JSON but can't be written to a file; it becomes a question mark.
        return json.loads(json.dumps(answer, ensure_ascii=False).encode("utf-8", "replace"))
    except json.JSONDecodeError as exc:
        raise ClaudeCallError(f"{label}: Claude's answer was not valid JSON ({exc}).") from exc


# ---------------------------------------------------------------- files

TEXT_EXTS = {".txt", ".md", ".lrc"}
LYRIC_EXTS = TEXT_EXTS | {".docx"}
AUDIO_EXTS = {".mp3", ".wav", ".m4a", ".flac", ".aif", ".aiff", ".ogg"}


def as_it_reads(document) -> None:
    """Changes the opened document, in memory only, to what it says with its tracked changes accepted.

    python-docx passes over text that a tracked insertion, a content control, a smart tag or a simple field holds, and
    over text boxes, without a word: "The harbor was not safe" with "not" just inserted came out as "The harbor was safe"."""
    from docx.oxml.ns import qn

    body = document.element.body
    # Word's second copy of a text box, for old versions. (python-docx does not know this prefix.)
    fallback = "{http://schemas.openxmlformats.org/markup-compatibility/2006}Fallback"
    for gone in list(body.iter(qn("w:del"), qn("w:moveFrom"), fallback)):
        if gone.getparent() is not None:
            gone.getparent().remove(gone)
    settings = {qn(f"w:{name}") for name in ("sdtPr", "sdtEndPr", "smartTagPr", "customXmlPr")}
    for holder in list(body.iter(*(qn(f"w:{name}") for name in ("ins", "moveTo", "sdt", "sdtContent", "smartTag",
                                                                "customXml", "fldSimple")))):
        parent = holder.getparent()
        at = parent.index(holder)
        parent.remove(holder)
        for child in reversed([c for c in holder if c.tag not in settings]):
            parent.insert(at, child)
    for box in reversed(list(body.iter(qn("w:txbxContent")))):  # its paragraphs follow the one it is anchored in
        anchor = box.getparent()
        while anchor is not None and anchor.tag != qn("w:p"):
            anchor = anchor.getparent()
        for child in reversed(list(box)) if anchor is not None else ():
            anchor.addnext(child)


def word_text(path: Path) -> str:
    """Every line of a Word file in reading order, tables included: a lyric sheet is often laid out as one.
    A row of short cells ("Chorus", then its line) stays one line; a row with a whole verse in a cell gives cell after cell."""
    import docx
    from docx.table import Table

    document = docx.Document(str(path))
    as_it_reads(document)

    def lines(container) -> list[str]:
        out: list[str] = []
        for block in container.iter_inner_content():
            if not isinstance(block, Table):
                out.append(block.text)
                continue
            seen = []           # python-docx gives a merged cell once for each place it covers
            for row in block.rows:
                cells = []
                for cell in row.cells:
                    if not any(cell._tc is tc for tc in seen):
                        seen.append(cell._tc)
                        text = "\n".join(lines(cell)).strip()
                        if text:
                            cells.append(text)
                out.append(("\n\n" if any("\n" in text for text in cells) else "\t").join(cells))
        return out

    return "\n".join(lines(document)).strip()


def read_text_any(path: Path) -> str:
    """ValueError for a file that is no text, so that nonsense is never sent or paid for."""
    path = Path(path)
    if path.suffix.lower() == ".docx":
        return word_text(path)
    raw = path.read_bytes()
    if raw.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):  # Notepad's "Unicode"
        return raw.decode("utf-16", errors="replace").strip()
    encodings = ("utf-8-sig", "cp1252", "latin-1")
    # UTF-16 without its mark: every second byte of ordinary text is zero. No readable text in another form has zero bytes.
    first, second = raw[::2].count(0), raw[1::2].count(0)
    if len(raw) % 2 == 0 and max(first, second) > len(raw) / 4 and max(first, second) > 10 * min(first, second):
        encodings = ("utf-16-le" if second > first else "utf-16-be",)
    for enc in encodings:
        try:
            text = raw.decode(enc)
        except UnicodeDecodeError:
            continue
        if "\0" in text or (enc.startswith("utf-16") and re.search(r"[\x01-\x08\x0e-\x1f]", text)):
            break
        return text.strip()
    raise ValueError(f"{path.name} is not a text file this program can read. Save it again as UTF-8 text.")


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


def fmt_time(seconds: Optional[float], *, precise: bool = False) -> str:
    if seconds is None:
        return "unknown"
    if precise:
        minutes, rest = divmod(round(seconds, 9), 60)
        return f"{int(minutes)}:{rest:012.9f}".rstrip("0").rstrip(".")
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
