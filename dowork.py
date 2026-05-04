#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = [
#   "claude-agent-sdk>=0.1.0",
#   "pyyaml>=6.0",
# ]
# ///
"""
Drive every open backlog ticket through the Claude Agent SDK for Python.

For each ticket file in `z_tickets/open/`, this runner spawns a Claude Code
sub-agent that invokes the `/dowork` skill with the ticket filename as its
argument. Every event the sub-agent emits — assistant text, tool_use,
tool_result, system init, thinking, and the terminal result with token /
cost usage — is streamed to:

  - the screen, with YYYYMMDDHHMMSS timestamps and per-event tags
  - z_tickets/logs/runner-<start-ts>.log         (everything that hits screen)
  - z_tickets/logs/ticket-<stem>-<run-ts>.log    (human-readable per-ticket)
  - z_tickets/logs/ticket-<stem>-<run-ts>.jsonl  (raw events, one JSON / line)

Loop semantics:
  - Pick the next open ticket and drive it through the dowork skill.
  - When that ticket finishes, check for `STOP` in z_tickets/. If present,
    exit cleanly. Otherwise sleep SLEEP_SECONDS before the next iteration.
  - Exit when no open tickets remain.

Auto-config:
  - If a ticket has no YAML frontmatter and no sidecar `.yaml`, the runner
    asks Claude (Opus 4.7 at effort=max) to recommend a sensible
    `model` / `fallback_model` / `effort` / `chrome` combination based on
    the ticket text and writes the recommendation as a sidecar `.yaml`
    next to the ticket. Subsequent runs of the same ticket pick it up via
    the normal config-loading path, and the recommendation is reviewable
    in `git diff`. Tickets that already carry config are left untouched.

The skill is responsible for moving the ticket out of `open/` (into
`closed/`) once it is genuinely done. If the file is still in `open/` after
the sub-agent returns, the runner notes that and will pick it up again on
the next pass.

Run from anywhere:
    z_tickets/dowork.py
or:
    uv run z_tickets/dowork.py
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import time
from dataclasses import asdict, is_dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

import yaml

from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    ResultMessage,
    SystemMessage,
    UserMessage,
    query,
)
from claude_agent_sdk.types import (
    TextBlock,
    ThinkingBlock,
    ToolResultBlock,
    ToolUseBlock,
)

# --- paths & config -------------------------------------------------------
#
# This script assumes the layout:
#
#   <project-root>/
#     z_tickets/
#       dowork.py             # this file
#       open/                 # one .md per open ticket
#       closed/               # one .md per closed ticket (skill moves them)
#       logs/                 # auto-created
#       STOP                  # touch this file to halt after current ticket
#     .claude/
#       skills/
#         dowork/
#           SKILL.md          # the per-ticket worker skill
#
# The runner spawns Claude Code with cwd=<project-root> so the sub-agent
# operates against your codebase, not against the z_tickets folder.

HERE = Path(__file__).resolve().parent
PROJECT_ROOT = HERE.parent
OPEN_DIR = HERE / "open"
CLOSED_DIR = HERE / "closed"
STOP_FILE = HERE / "STOP"
LOG_DIR = HERE / "logs"
SLEEP_SECONDS = 120
SLEEP_TICK_SECONDS = 30
TEXT_PREVIEW = 600
TOOL_INPUT_PREVIEW = 400
TOOL_RESULT_PREVIEW = 600

# Equivalent of:
#   claude --chrome --permission-mode bypassPermissions \
#          --effort max --model opus --fallback-model sonnet
#
# `bypassPermissions` is appropriate for unattended runs against a
# repo you trust. Drop it (or switch to "default") if you want each
# tool call confirmed interactively.
SDK_OPTIONS_BASE: dict[str, Any] = dict(
    permission_mode="bypassPermissions",
    model="opus",
    fallback_model="sonnet",
    cwd=str(PROJECT_ROOT),
    setting_sources=["user", "project", "local"],
    extra_args={
        "chrome": None,        # --chrome  (Claude in Chrome integration)
        "effort": "max",       # --effort max
    },
)

RUN_TS = datetime.now().strftime("%Y%m%d%H%M%S")
RUNNER_LOG = LOG_DIR / f"runner-{RUN_TS}.log"


# --- logging --------------------------------------------------------------

def now_ts() -> str:
    return datetime.now().strftime("%Y%m%d%H%M%S")


def make_logger(name: str, log_path: Path | None, also_stdout: bool) -> logging.Logger:
    logger = logging.getLogger(name)
    logger.setLevel(logging.INFO)
    logger.propagate = False
    if logger.handlers:
        return logger
    fmt = logging.Formatter(
        "[%(asctime)s] [%(levelname)s] [%(name)s] %(message)s",
        datefmt="%Y%m%d%H%M%S",
    )
    if also_stdout:
        sh = logging.StreamHandler(sys.stdout)
        sh.setFormatter(fmt)
        logger.addHandler(sh)
    if log_path is not None:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        fh = logging.FileHandler(log_path, mode="a", encoding="utf-8")
        fh.setFormatter(fmt)
        logger.addHandler(fh)
    return logger


# --- helpers --------------------------------------------------------------

def list_open_tickets() -> list[Path]:
    if not OPEN_DIR.is_dir():
        return []
    return sorted(
        p for p in OPEN_DIR.glob("*.md")
        if not p.name.startswith("_") and not p.name.startswith(".")
    )


def stop_requested() -> bool:
    return STOP_FILE.exists()


def first_line(path: Path) -> str:
    try:
        with path.open("r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if line:
                    return line[:120]
    except OSError:
        pass
    return ""


def fmt_elapsed(seconds: float) -> str:
    s = int(seconds)
    h, rem = divmod(s, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}h{m:02d}m{s:02d}s"
    if m:
        return f"{m}m{s:02d}s"
    return f"{s}s"


def truncate(s: str, n: int) -> str:
    s = (s or "").replace("\n", " \\n ")
    return s if len(s) <= n else s[:n] + f"…(+{len(s) - n} chars)"


def to_jsonable(obj: Any) -> Any:
    if obj is None or isinstance(obj, (bool, int, float, str)):
        return obj
    if is_dataclass(obj):
        try:
            return asdict(obj)
        except TypeError:
            pass
    if isinstance(obj, (list, tuple)):
        return [to_jsonable(x) for x in obj]
    if isinstance(obj, dict):
        return {str(k): to_jsonable(v) for k, v in obj.items()}
    if hasattr(obj, "__dict__"):
        return {k: to_jsonable(v) for k, v in vars(obj).items()}
    return repr(obj)


# --- per-ticket YAML config ----------------------------------------------
#
# Each ticket may carry optional configuration that overrides
# SDK_OPTIONS_BASE for that ticket only. Two equivalent sources are
# supported, in increasing precedence:
#
#   1. YAML frontmatter at the top of the .md file:
#
#        ---
#        model: sonnet
#        effort: low
#        ---
#        # Ticket title
#        ...
#
#   2. A sibling YAML file with the same stem (`add-foo.yaml` next to
#      `add-foo.md`). Overrides any frontmatter in the .md file.
#
# Supported keys:
#   model, fallback_model, permission_mode, cwd, setting_sources
#       — passed directly into ClaudeAgentOptions.
#   chrome (bool), effort (str)
#       — routed into extra_args (CLI flags). chrome=true sends
#         `--chrome`; chrome=false strips any inherited flag.
#   extra_args (dict)
#       — merged shallowly onto the inherited extra_args.
#   anything else
#       — treated as an extra CLI flag (key → extra_args[key] = value).

FRONTMATTER_RE = re.compile(
    r"\A---\s*\r?\n(.*?)\r?\n---\s*(?:\r?\n|\Z)", re.DOTALL
)

CONFIG_TOP_LEVEL_KEYS: set[str] = {
    "model",
    "fallback_model",
    "permission_mode",
    "cwd",
    "setting_sources",
}
CONFIG_BOOL_FLAG_KEYS: set[str] = {"chrome"}
CONFIG_STRING_FLAG_KEYS: set[str] = {"effort"}


def _parse_yaml_text(text: str, source: str, logger: logging.Logger | None) -> dict[str, Any]:
    try:
        data = yaml.safe_load(text) or {}
    except yaml.YAMLError as e:
        if logger is not None:
            logger.warning(f"failed to parse YAML in {source}: {e!r}")
        return {}
    if not isinstance(data, dict):
        if logger is not None:
            logger.warning(
                f"YAML in {source} did not parse to a mapping "
                f"(got {type(data).__name__}); ignoring."
            )
        return {}
    return data


def load_ticket_config(
    ticket: Path, logger: logging.Logger | None = None
) -> tuple[dict[str, Any], list[str]]:
    """Return (merged_config, sources) for a ticket.

    Sources, in increasing precedence:
      1. YAML frontmatter inside the .md file (if present).
      2. Sibling .yaml or .yml file with the same stem (if present).
    """
    config: dict[str, Any] = {}
    sources: list[str] = []

    try:
        text = ticket.read_text(encoding="utf-8", errors="replace")
    except OSError as e:
        if logger is not None:
            logger.warning(f"could not read ticket {ticket}: {e!r}")
        text = ""

    fm_match = FRONTMATTER_RE.match(text)
    if fm_match:
        fm_data = _parse_yaml_text(
            fm_match.group(1), f"frontmatter of {ticket.name}", logger
        )
        if fm_data:
            config.update(fm_data)
            sources.append(f"frontmatter ({ticket.name})")

    for ext in (".yaml", ".yml"):
        sibling = ticket.with_suffix(ext)
        if sibling.is_file():
            try:
                yaml_text = sibling.read_text(encoding="utf-8", errors="replace")
            except OSError as e:
                if logger is not None:
                    logger.warning(f"could not read {sibling}: {e!r}")
                break
            sib_data = _parse_yaml_text(yaml_text, sibling.name, logger)
            if sib_data:
                config.update(sib_data)
                sources.append(f"sibling ({sibling.name})")
            break

    return config, sources


def apply_ticket_config(
    base: dict[str, Any], ticket_config: dict[str, Any]
) -> dict[str, Any]:
    """Merge a per-ticket config dict onto SDK_OPTIONS_BASE.

    Returns a new dict suitable for `ClaudeAgentOptions(**resolved)`.
    The base dict is not mutated.
    """
    resolved: dict[str, Any] = {**base}
    base_extra = base.get("extra_args") or {}
    extra: dict[str, Any] = {**base_extra}

    for key, value in ticket_config.items():
        if key == "extra_args":
            if isinstance(value, dict):
                extra.update(value)
            continue
        if key in CONFIG_TOP_LEVEL_KEYS:
            resolved[key] = value
            continue
        if key in CONFIG_BOOL_FLAG_KEYS:
            if value:
                extra[key] = None
            else:
                extra.pop(key, None)
            continue
        if key in CONFIG_STRING_FLAG_KEYS:
            if value is None or value is False:
                extra.pop(key, None)
            else:
                extra[key] = str(value)
            continue
        extra[key] = value

    resolved["extra_args"] = extra
    return resolved


# --- auto-detect ticket config -------------------------------------------
#
# When a ticket lands in `open/` with no YAML frontmatter and no sidecar
# `.yaml`, the runner asks Claude to recommend a model / effort / chrome
# combination based on the ticket text, and persists the recommendation as
# a sidecar `<stem>.yaml` next to the ticket. The next call to
# `load_ticket_config` then picks it up via the normal sidecar path, so
# auto-detected and human-authored configs share the same code path.
#
# Why the workbench prompt: it wraps the ticket body in `<ticket>...</ticket>`
# tags, which is Anthropic's recommended way to delimit user-injected
# content from instructions. A ticket whose body contains lines like
# "Output:" or "model: opus" cannot confuse a delimited prompt the way it
# could a plain-text one, and the workbench prompt's explicit "Output:"
# labels on every example tighten the I/O contract for programmatic
# extraction. The two prompts encode identical rules; the workbench
# version is just structurally safer.

AUTO_CONFIG_ENABLED = True
AUTO_CONFIG_PROMPT_PATH = (
    HERE / "prompts" / "platform_claude_com_workbench_-_v0_0_1.md"
)
AUTO_CONFIG_PLACEHOLDER = "{{TICKET}}"
AUTO_CONFIG_MODEL = "opus"
AUTO_CONFIG_FALLBACK_MODEL = "sonnet"
AUTO_CONFIG_EFFORT = "max"
AUTO_CONFIG_VALID_KEYS: set[str] = (
    CONFIG_TOP_LEVEL_KEYS | CONFIG_BOOL_FLAG_KEYS | CONFIG_STRING_FLAG_KEYS
)


def _strip_code_fences(text: str) -> str:
    """Remove a leading ```yaml / ``` and trailing ``` fence, if present."""
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```[A-Za-z0-9_-]*\s*\n?", "", text)
        text = re.sub(r"\n?```\s*\Z", "", text)
    return text.strip()


async def auto_detect_ticket_config(
    ticket: Path,
    logger: logging.Logger,
) -> dict[str, Any] | None:
    """Ask Claude to recommend per-ticket settings; persist as sidecar YAML.

    Spawns a single-turn, no-tools Claude session that runs the chosen
    workbench prompt against the ticket body and expects a YAML reply
    matching the per-ticket override schema. On success, writes the YAML
    (comments and all) to `<ticket-stem>.yaml` and returns the parsed
    mapping. Returns None on any failure — the caller falls back to
    `SDK_OPTIONS_BASE`.
    """
    if not AUTO_CONFIG_PROMPT_PATH.is_file():
        logger.warning(
            f"auto-config: prompt file missing — skipping: "
            f"{AUTO_CONFIG_PROMPT_PATH}"
        )
        return None

    try:
        prompt_template = AUTO_CONFIG_PROMPT_PATH.read_text(encoding="utf-8")
    except OSError as e:
        logger.warning(f"auto-config: failed to read prompt: {e!r}")
        return None

    try:
        ticket_text = ticket.read_text(encoding="utf-8", errors="replace")
    except OSError as e:
        logger.warning(f"auto-config: failed to read ticket: {e!r}")
        return None

    if AUTO_CONFIG_PLACEHOLDER not in prompt_template:
        logger.warning(
            f"auto-config: prompt missing {AUTO_CONFIG_PLACEHOLDER} "
            f"placeholder — skipping."
        )
        return None
    prompt = prompt_template.replace(AUTO_CONFIG_PLACEHOLDER, ticket_text)

    options = ClaudeAgentOptions(
        permission_mode="bypassPermissions",
        model=AUTO_CONFIG_MODEL,
        fallback_model=AUTO_CONFIG_FALLBACK_MODEL,
        cwd=str(PROJECT_ROOT),
        setting_sources=["user", "project", "local"],
        tools=[],            # pure text generation; no built-in tools
        max_turns=1,         # single user→assistant exchange
        extra_args={"effort": AUTO_CONFIG_EFFORT},
    )

    logger.info(
        f"auto-config: model={AUTO_CONFIG_MODEL} "
        f"effort={AUTO_CONFIG_EFFORT} prompt={AUTO_CONFIG_PROMPT_PATH.name} "
        f"ticket={ticket.name}"
    )

    yaml_chunks: list[str] = []
    used_model: str | None = None
    cost: float | None = None
    is_error = False
    started = time.monotonic()
    try:
        async for msg in query(prompt=prompt, options=options):
            if isinstance(msg, AssistantMessage):
                used_model = used_model or getattr(msg, "model", None)
                for blk in (msg.content or []):
                    if isinstance(blk, TextBlock):
                        yaml_chunks.append(blk.text)
            elif isinstance(msg, ResultMessage):
                cost = getattr(msg, "total_cost_usd", None)
                is_error = bool(getattr(msg, "is_error", False))
    except Exception as e:  # noqa: BLE001
        logger.exception(f"auto-config: SDK error: {e!r}")
        return None

    elapsed = time.monotonic() - started
    if is_error:
        logger.warning("auto-config: Claude returned an error result")
        return None

    yaml_text = _strip_code_fences("".join(yaml_chunks))
    if not yaml_text:
        logger.warning("auto-config: empty response from Claude")
        return None

    try:
        parsed = yaml.safe_load(yaml_text)
    except yaml.YAMLError as e:
        logger.warning(f"auto-config: invalid YAML: {e!r}")
        logger.warning(f"auto-config: raw output:\n{yaml_text}")
        return None

    if not isinstance(parsed, dict):
        logger.warning(
            f"auto-config: YAML is not a mapping "
            f"(got {type(parsed).__name__}) — skipping."
        )
        return None

    unknown = sorted(set(parsed) - AUTO_CONFIG_VALID_KEYS - {"extra_args"})
    if unknown:
        # Not fatal — apply_ticket_config passes unknown keys through to
        # extra_args. Just flag them so a misbehaving model is visible.
        logger.warning(
            f"auto-config: response contains unrecognized keys "
            f"{unknown}; they will be forwarded as CLI flags."
        )

    sidecar = ticket.with_suffix(".yaml")
    try:
        sidecar.write_text(yaml_text + "\n", encoding="utf-8")
    except OSError as e:
        logger.warning(f"auto-config: failed to write {sidecar}: {e!r}")
        return parsed

    cost_str = f"${cost:.4f}" if isinstance(cost, (int, float)) else "n/a"
    logger.info(
        f"auto-config: wrote {sidecar.name} "
        f"(used_model={used_model or '?'}, "
        f"elapsed={fmt_elapsed(elapsed)}, cost={cost_str})"
    )
    logger.info(f"auto-config: recommendation = {parsed}")
    return parsed


# --- post-close cleanup --------------------------------------------------
#
# The /dowork skill is responsible for moving the .md file out of open/
# when the ticket is genuinely complete, but it does not know about the
# sidecar YAML — that's the runner's territory (see auto_detect_ticket_config).
# When the .md leaves open/, move any sibling .yaml/.yml to closed/ so the
# pair stays together. Best-effort: failures are logged but do not affect
# the runner loop.

def _is_git_tracked(path: Path) -> bool:
    try:
        result = subprocess.run(
            ["git", "ls-files", "--error-unmatch", "--", str(path)],
            cwd=str(PROJECT_ROOT),
            capture_output=True,
            check=False,
        )
        return result.returncode == 0
    except (OSError, FileNotFoundError):
        return False


def move_closed_ticket_sidecars(ticket: Path, logger: logging.Logger) -> None:
    CLOSED_DIR.mkdir(parents=True, exist_ok=True)
    for ext in (".yaml", ".yml"):
        sidecar = ticket.with_suffix(ext)
        if not sidecar.is_file():
            continue
        dest = CLOSED_DIR / sidecar.name
        if dest.exists():
            logger.warning(
                f"sidecar destination already exists; leaving "
                f"{sidecar.name} in open/: {dest}"
            )
            continue
        moved = False
        if _is_git_tracked(sidecar):
            try:
                result = subprocess.run(
                    ["git", "mv", "--", str(sidecar), str(dest)],
                    cwd=str(PROJECT_ROOT),
                    capture_output=True,
                    text=True,
                    check=False,
                )
                if result.returncode == 0:
                    logger.info(
                        f"moved sidecar {sidecar.name} → closed/ (git mv)"
                    )
                    moved = True
                else:
                    logger.warning(
                        f"git mv failed for sidecar {sidecar.name}: "
                        f"{(result.stderr or '').strip()}"
                    )
            except OSError as e:
                logger.warning(
                    f"git mv exception for sidecar {sidecar.name}: {e!r}"
                )
        if not moved:
            try:
                shutil.move(str(sidecar), str(dest))
                logger.info(f"moved sidecar {sidecar.name} → closed/ (mv)")
            except OSError as e:
                logger.warning(
                    f"failed to move sidecar {sidecar.name}: {e!r}"
                )


def reconcile_orphan_sidecars(logger: logging.Logger) -> None:
    """Sweep open/ for sidecar yaml whose .md is no longer there.

    Catches orphans left behind by older runner versions (which only
    moved the .md). For each unmatched sidecar:
      - if the .md is in closed/, move the sidecar to follow it;
      - otherwise leave it in place and warn (suspicious state).
    """
    if not OPEN_DIR.is_dir():
        return
    stems: set[str] = set()
    for ext in (".yaml", ".yml"):
        for sidecar in OPEN_DIR.glob(f"*{ext}"):
            if sidecar.name.startswith(("_", ".")):
                continue
            stems.add(sidecar.stem)
    for stem in sorted(stems):
        if (OPEN_DIR / f"{stem}.md").is_file():
            continue
        if (CLOSED_DIR / f"{stem}.md").is_file():
            logger.warning(
                f"orphan sidecar for {stem}: .md is in closed/ — "
                "reconciling."
            )
            move_closed_ticket_sidecars(OPEN_DIR / f"{stem}.md", logger)
        else:
            logger.warning(
                f"orphan sidecar for {stem}: no .md in open/ or "
                "closed/ — leaving in place."
            )


# --- event rendering ------------------------------------------------------

def render_block(blk: Any) -> Iterable[tuple[str, str]]:
    bcls = type(blk).__name__
    if isinstance(blk, TextBlock):
        yield ("INFO", f"  └ TEXT       {truncate(blk.text, TEXT_PREVIEW)}")
        return
    if isinstance(blk, ThinkingBlock):
        text = getattr(blk, "thinking", "") or ""
        yield ("INFO", f"  └ THINKING   {truncate(text, TEXT_PREVIEW)}")
        return
    if isinstance(blk, ToolUseBlock):
        name = getattr(blk, "name", "?")
        tid = getattr(blk, "id", "?")
        tool_input = getattr(blk, "input", None)
        try:
            inp = (json.dumps(tool_input, default=str)
                   if tool_input is not None else "")
        except (TypeError, ValueError):
            inp = repr(tool_input)
        yield ("INFO",
               f"  └ TOOL_USE   id={tid} name={name} "
               f"input={truncate(inp, TOOL_INPUT_PREVIEW)}")
        return
    if isinstance(blk, ToolResultBlock):
        tid = getattr(blk, "tool_use_id", "?")
        is_err = getattr(blk, "is_error", False)
        content = getattr(blk, "content", "")
        if isinstance(content, list):
            try:
                content = json.dumps(content, default=str)
            except (TypeError, ValueError):
                content = repr(content)
        yield ("WARN" if is_err else "INFO",
               f"  └ TOOL_RESULT id={tid} is_error={is_err} "
               f"content={truncate(str(content), TOOL_RESULT_PREVIEW)}")
        return
    yield ("INFO", f"  └ {bcls}  {truncate(repr(blk), 200)}")


def render_event(msg: Any) -> Iterable[tuple[str, str]]:
    """Yield (level, message-line) tuples for one SDK event."""
    cls = type(msg).__name__

    if isinstance(msg, SystemMessage):
        subtype = getattr(msg, "subtype", "?")
        data = getattr(msg, "data", {}) or {}
        if isinstance(data, dict):
            keys = ", ".join(
                f"{k}={truncate(str(v), 80)}" for k, v in data.items()
            )
        else:
            keys = truncate(str(data), 200)
        yield ("INFO", f"SYSTEM/{subtype}  {keys}")
        return

    if isinstance(msg, AssistantMessage):
        model = getattr(msg, "model", "?")
        blocks = getattr(msg, "content", []) or []
        yield ("INFO", f"ASSISTANT  model={model}  blocks={len(blocks)}")
        for blk in blocks:
            yield from render_block(blk)
        return

    if isinstance(msg, UserMessage):
        # In streaming mode, UserMessages from the agent typically carry
        # tool_result blocks coming back from the CLI's tool calls.
        blocks = getattr(msg, "content", []) or []
        yield ("INFO", f"USER       blocks={len(blocks)}")
        for blk in blocks:
            yield from render_block(blk)
        return

    if isinstance(msg, ResultMessage):
        is_error = getattr(msg, "is_error", False)
        duration_ms = getattr(msg, "duration_ms", 0) or 0
        api_ms = getattr(msg, "duration_api_ms", 0) or 0
        turns = getattr(msg, "num_turns", "?")
        cost = getattr(msg, "total_cost_usd", None)
        usage = getattr(msg, "usage", {}) or {}
        if not isinstance(usage, dict):
            usage = to_jsonable(usage) or {}
        in_t = usage.get("input_tokens", "?") if isinstance(usage, dict) else "?"
        out_t = usage.get("output_tokens", "?") if isinstance(usage, dict) else "?"
        cache_r = (usage.get("cache_read_input_tokens", 0)
                   if isinstance(usage, dict) else 0)
        cache_w = (usage.get("cache_creation_input_tokens", 0)
                   if isinstance(usage, dict) else 0)
        cost_str = f"${cost:.4f}" if isinstance(cost, (int, float)) else str(cost)
        yield ("ERROR" if is_error else "INFO",
               f"RESULT     is_error={is_error} turns={turns} "
               f"duration={duration_ms}ms api={api_ms}ms "
               f"tokens_in={in_t} tokens_out={out_t} "
               f"cache_read={cache_r} cache_write={cache_w} cost={cost_str}")
        result = getattr(msg, "result", None)
        if result:
            yield ("INFO", f"RESULT.text  {truncate(str(result), TEXT_PREVIEW)}")
        return

    yield ("INFO", f"{cls}  {truncate(repr(msg), 200)}")


# --- ticket runner --------------------------------------------------------

async def run_ticket(
    ticket: Path,
    runner: logging.Logger,
) -> tuple[int, float, dict[str, int]]:
    """Drive one ticket through the SDK. Returns (rc, elapsed_s, counts)."""
    run_ts = now_ts()
    stem = ticket.stem
    text_log = LOG_DIR / f"ticket-{stem}-{run_ts}.log"
    jsonl_log = LOG_DIR / f"ticket-{stem}-{run_ts}.jsonl"
    ticket_logger = make_logger(
        f"ticket.{stem}.{run_ts}", text_log, also_stdout=False
    )

    runner.info(f"per-ticket text log = {text_log}")
    runner.info(f"per-ticket json log = {jsonl_log}")

    ticket_config, config_sources = load_ticket_config(ticket, runner)
    if not ticket_config and AUTO_CONFIG_ENABLED:
        runner.info(
            "ticket config       = (none) — running auto-config"
        )
        if await auto_detect_ticket_config(ticket, runner) is not None:
            # Re-load so auto-detected config goes through the same
            # sidecar code path as a hand-written one.
            ticket_config, config_sources = load_ticket_config(ticket, runner)

    if ticket_config:
        runner.info(
            f"ticket config       = {ticket_config}  "
            f"(sources: {', '.join(config_sources)})"
        )
    else:
        runner.info("ticket config       = (none — using SDK_OPTIONS_BASE)")

    resolved_options = apply_ticket_config(SDK_OPTIONS_BASE, ticket_config)
    options = ClaudeAgentOptions(**resolved_options)
    prompt = f"skill /dowork {ticket.name}"

    runner.info(f"prompt              = {prompt!r}")
    runner.info(
        f"sdk options         = "
        f"model={options.model} fallback={options.fallback_model} "
        f"perm={options.permission_mode} cwd={options.cwd} "
        f"setting_sources={options.setting_sources} "
        f"extra_args={options.extra_args}"
    )
    runner.info(f"claude start        = {now_ts()}")

    started = time.monotonic()
    counts: dict[str, int] = {
        "events": 0, "assistant": 0, "user": 0, "system": 0,
        "tool_use": 0, "tool_result": 0, "tool_error": 0,
        "text_blocks": 0, "thinking_blocks": 0,
    }
    final_rc = 0

    jsonl_log.parent.mkdir(parents=True, exist_ok=True)
    with jsonl_log.open("w", encoding="utf-8") as jf:
        try:
            async for msg in query(prompt=prompt, options=options):
                counts["events"] += 1

                # JSONL: raw event dump (full fidelity, for forensics)
                rec = {
                    "ts": now_ts(),
                    "type": type(msg).__name__,
                    "data": to_jsonable(msg),
                }
                jf.write(json.dumps(rec, default=str, ensure_ascii=False) + "\n")
                jf.flush()

                # Tally counts
                if isinstance(msg, AssistantMessage):
                    counts["assistant"] += 1
                    for blk in (msg.content or []):
                        if isinstance(blk, TextBlock):
                            counts["text_blocks"] += 1
                        elif isinstance(blk, ThinkingBlock):
                            counts["thinking_blocks"] += 1
                        elif isinstance(blk, ToolUseBlock):
                            counts["tool_use"] += 1
                elif isinstance(msg, UserMessage):
                    counts["user"] += 1
                    for blk in (msg.content or []):
                        if isinstance(blk, ToolResultBlock):
                            counts["tool_result"] += 1
                            if getattr(blk, "is_error", False):
                                counts["tool_error"] += 1
                elif isinstance(msg, SystemMessage):
                    counts["system"] += 1
                elif isinstance(msg, ResultMessage):
                    if getattr(msg, "is_error", False):
                        final_rc = 1

                # Render to screen + per-ticket text log
                for level_name, line in render_event(msg):
                    lvl = getattr(logging, level_name, logging.INFO)
                    runner.log(lvl, line)
                    ticket_logger.log(lvl, line)
        except Exception as e:  # noqa: BLE001
            final_rc = 1
            runner.exception(f"SDK error while running ticket: {e!r}")
            ticket_logger.exception(f"SDK error: {e!r}")

    elapsed = time.monotonic() - started
    runner.info(
        f"claude end          = {now_ts()}  "
        f"(elapsed {fmt_elapsed(elapsed)}, rc={final_rc})"
    )
    runner.info(f"event tally         = {counts}")
    return final_rc, elapsed, counts


# --- loop -----------------------------------------------------------------

def banner(logger: logging.Logger, title: str) -> None:
    bar = "=" * 72
    logger.info(bar)
    logger.info(f"=== {title}")
    logger.info(bar)


async def amain() -> int:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    runner = make_logger("dowork", RUNNER_LOG, also_stdout=True)

    banner(runner, "ticket runner starting")
    runner.info(f"timestamp     = {now_ts()} (YYYYMMDDHHMMSS, local)")
    runner.info(f"hostname      = {socket.gethostname()}")
    runner.info(f"pid           = {os.getpid()}")
    runner.info(f"python        = {sys.version.split()[0]}")
    runner.info(f"script        = {Path(__file__).resolve()}")
    runner.info(f"project root  = {PROJECT_ROOT}")
    runner.info(f"open dir      = {OPEN_DIR}")
    runner.info(f"closed dir    = {CLOSED_DIR}")
    runner.info(f"stop file     = {STOP_FILE} (exists={STOP_FILE.exists()})")
    runner.info(f"log dir       = {LOG_DIR}")
    runner.info(f"runner log    = {RUNNER_LOG}")
    runner.info(
        f"sleep between = {SLEEP_SECONDS}s "
        f"(heartbeat every {SLEEP_TICK_SECONDS}s)"
    )
    runner.info(f"sdk base opts = {SDK_OPTIONS_BASE}")

    if not OPEN_DIR.is_dir():
        runner.error(f"open dir does not exist: {OPEN_DIR}")
        return 1

    initial = list_open_tickets()
    runner.info(f"discovered {len(initial)} open ticket(s):")
    for i, p in enumerate(initial, 1):
        runner.info(f"  {i:>2}. {p.name}  —  {first_line(p)!r}")

    reconcile_orphan_sidecars(runner)

    iteration = 0
    processed = 0
    started_at = time.monotonic()
    while True:
        if stop_requested():
            runner.warning(
                f"STOP file present at {STOP_FILE} — exiting before next ticket."
            )
            break

        tickets = list_open_tickets()
        if not tickets:
            runner.info("no open tickets remain — done.")
            break

        ticket = tickets[0]
        iteration += 1
        banner(
            runner,
            f"iter {iteration}: {ticket.name}  ({len(tickets)} open total)",
        )
        runner.info(f"selected ticket = {ticket}")
        runner.info(f"first line      = {first_line(ticket)!r}")
        runner.info(f"size            = {ticket.stat().st_size} bytes")

        rc, elapsed, counts = await run_ticket(ticket, runner)
        processed += 1
        runner.info(
            f"iter {iteration} done. rc={rc}, "
            f"elapsed={fmt_elapsed(elapsed)}, counts={counts}"
        )

        if stop_requested():
            runner.warning(
                "STOP file present — finished current ticket, exiting."
            )
            break

        if ticket.exists():
            runner.warning(
                f"NOTE: {ticket.name} still in open/ — skill did not "
                "mark complete. It will be retried on the next pass."
            )
        else:
            runner.info(
                f"OK: {ticket.name} no longer in open/ — skill closed it."
            )
            move_closed_ticket_sidecars(ticket, runner)

        remaining = list_open_tickets()
        if not remaining:
            runner.info("no more open tickets — done.")
            break

        runner.info(f"open dir now has {len(remaining)} ticket(s) remaining:")
        for i, p in enumerate(remaining, 1):
            runner.info(f"  {i:>2}. {p.name}")

        runner.info(
            f"sleeping {SLEEP_SECONDS}s before next ticket. "
            f"heartbeat every {SLEEP_TICK_SECONDS}s."
        )
        waited = 0
        while waited < SLEEP_SECONDS:
            chunk = min(SLEEP_TICK_SECONDS, SLEEP_SECONDS - waited)
            try:
                await asyncio.sleep(chunk)
            except asyncio.CancelledError:
                runner.warning("sleep cancelled — exiting.")
                return 130
            waited += chunk
            if stop_requested():
                runner.warning(
                    f"STOP file detected during sleep at {waited}s — "
                    "breaking sleep."
                )
                break
            if waited < SLEEP_SECONDS:
                runner.info(
                    f"...still sleeping. elapsed={waited}s, "
                    f"remaining={SLEEP_SECONDS - waited}s"
                )
        runner.info("sleep complete — proceeding to next iteration.")

    elapsed_total = time.monotonic() - started_at
    banner(runner, f"ticket runner exiting (processed={processed})")
    runner.info(f"total elapsed wall time = {fmt_elapsed(elapsed_total)}")
    runner.info(f"end timestamp           = {now_ts()}")
    return 0


def _handle_sigterm(signum: int, _frame) -> None:
    print(
        f"[{now_ts()}] [WARNING] [dowork] received signal {signum} — "
        "exiting.",
        flush=True,
    )
    sys.exit(143)


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, _handle_sigterm)
    try:
        sys.exit(asyncio.run(amain()))
    except KeyboardInterrupt:
        print(
            f"[{now_ts()}] [WARNING] [dowork] interrupted — exiting.",
            flush=True,
        )
        sys.exit(130)
